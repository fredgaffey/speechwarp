"""Inside the encoder: does fast speech end up represented like the same speech at normal speed, and at which layer?

    .venv/bin/python interp.py --out results/interp.json [--clips 48]

For each clip (24 s of LibriSpeech validation, sped up evenly so time maps linearly) and each model, the encoder's
hidden states after every layer are cut to the frames that hold speech and averaged into 12 time bins (2 s of the
original each). A fast-speech bin is compared with the 1x bins of the SAME model:

  Before comparing, each bin position's mean over clips is removed (Whisper's position code; see main()).
  retrieval: among all 1x bins of all clips, is the nearest one (cosine, after centring) the same moment of the same
             clip? Chance is 1 / (clips x 12). "Can the layer tell what is being said, regardless of speed?"
  cka:       linear CKA between the fast and 1x bin matrices (1 = same geometry up to rotation and scale).

Conditions: 4x, 8x, 12x, each with zoom (cont:3.33) and without. Models: untrained whisper-small, rb-zoom (trained
with zoom), ra-nozoom (trained without). Also the attention span: mean distance (in original-speech seconds) between
a frame and the frames it attends to, per layer, which shows whether layers widen their view to cope with speed.
"""
import argparse
import json

import numpy as np
import torch
from transformers import WhisperForConditionalGeneration, WhisperProcessor

import paper_eval
import train

RATE = train.RATE
CLIP_SECONDS = 24.0
BINS = 12


def clips(count):
    out = []
    for audio, _, _ in paper_eval.stretches(paper_eval.load_set("librispeech-validation"), count, 7):
        n = int(CLIP_SECONDS * RATE)
        if len(audio) >= n:
            start = (len(audio) - n) // 2
            out.append(audio[start:start + n])
    return out


def encode(model, processor, audio, speed, zoom, device):
    """Hidden states [layers+1, frames-with-speech, dim] and attention maps, plus seconds of original speech per frame."""
    train.ZOOM_AT = train.parse_zoom("cont:3.33:400" if zoom else "")
    fast = paper_eval.speed_up(audio, speed, "even") if speed != 1 else audio
    k = train.zoom_for(speed)[0]
    features = torch.tensor(train.features_for([fast], speed, processor)).to(device)
    with torch.no_grad():
        out = model.model.encoder(features, output_hidden_states=True, output_attentions=True)
    frame_samples = 320 / k                       # one encoder frame = 2 feature hops of round(160/k) samples
    valid = min(1500, int(len(fast) / frame_samples))
    hidden = torch.stack(out.hidden_states)[:, 0, :valid].float().cpu().numpy()
    original_seconds_per_frame = (len(audio) / len(fast)) * frame_samples / RATE
    spans = []
    for attn in out.attentions:                    # [1, heads, 1500, 1500]
        a = attn[0, :, :valid, :valid].float()
        a = a / a.sum(-1, keepdim=True).clamp(min=1e-9)
        pos = torch.arange(valid, device=a.device, dtype=torch.float32)
        dist = (pos[None, :] - pos[:, None]).abs()
        spans.append(float((a * dist).sum(-1).mean()) * original_seconds_per_frame)
    return hidden, spans


def pool(hidden):
    edges = np.linspace(0, hidden.shape[1], BINS + 1).astype(int)
    return np.stack([hidden[:, a:b].mean(1) for a, b in zip(edges[:-1], edges[1:])], axis=1)  # [layers, BINS, dim]


def cka(x, y):
    x = x - x.mean(0); y = y - y.mean(0)
    return float(np.linalg.norm(x.T @ y) ** 2 / (np.linalg.norm(x.T @ x) * np.linalg.norm(y.T @ y)))


def retrieval(fast, slow):
    mean = slow.mean(0)
    f = fast - mean; s = slow - mean
    f /= np.linalg.norm(f, axis=1, keepdims=True); s /= np.linalg.norm(s, axis=1, keepdims=True)
    return float(np.mean((f @ s.T).argmax(1) == np.arange(len(f))))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="results/interp.json")
    parser.add_argument("--clips", type=int, default=48)
    parser.add_argument("--device", default="mps")
    parser.add_argument("--standardize", action="store_true",
                        help="scale every hidden dimension to unit variance (over all clips and bins, per layer) before "
                             "comparing: tests whether a few outlier dimensions drive a layer's score")
    parser.add_argument("--conditions", default="4,8,12", help="speeds to compare with 1x")
    parser.add_argument("--models", default="small=openai/whisper-small,rb-zoom=runs/rb-zoom/best,ra-nozoom=runs/ra-nozoom/best")
    args = parser.parse_args()
    audios = clips(args.clips)
    print(f"{len(audios)} clips of {CLIP_SECONDS:.0f} s", flush=True)
    conditions = [(1, False)] + [(float(s) if "." in s else int(s), z) for s in args.conditions.split(",") for z in (True, False)]
    report = {"clips": len(audios), "bins": BINS, "models": {}}
    for spec in args.models.split(","):
        name, path = spec.split("=")
        processor = WhisperProcessor.from_pretrained(path)
        model = WhisperForConditionalGeneration.from_pretrained(path, attn_implementation="eager").to(args.device).eval()
        pooled, spans = {}, {}
        for speed, zoom in conditions:
            key = f"{speed}x" + ("+zoom" if zoom else "")
            reps, sp = [], []
            for audio in audios:
                hidden, s = encode(model, processor, audio, speed, zoom, args.device)
                reps.append(pool(hidden)); sp.append(s)
            pooled[key] = np.stack(reps, axis=1)          # [layers, clips, BINS, dim]
            spans[key] = np.mean(sp, axis=0).round(3).tolist()
        layers = pooled["1x"].shape[0]
        # Whisper adds a sinusoidal position code to every frame, and fast speech fills fewer frames, so raw states
        # match by frame position, not content. Remove what all clips share at each bin (position, and the speed
        # condition's overall offset) so only what differs between clips - what is being said - is compared.
        flat = {k: (v - v.mean(1, keepdims=True)).astype(np.float64).reshape(layers, -1, v.shape[-1])
                for k, v in pooled.items()}
        if args.standardize:
            scale = {l: flat["1x"][l].std(0) + 1e-6 for l in range(layers)}
            flat = {k: np.stack([v[l] / scale[l] for l in range(layers)]) for k, v in flat.items()}
        result = {"attention_span_seconds": spans}
        for key in flat:
            if key == "1x":
                continue
            result[key] = {"retrieval": [retrieval(flat[key][l], flat["1x"][l]) for l in range(layers)],
                           "cka": [cka(flat[key][l], flat["1x"][l]) for l in range(layers)]}
            print(f"{name:<10}{key:<10} retrieval by layer: " +
                  " ".join(f"{100 * r:3.0f}" for r in result[key]["retrieval"]), flush=True)
        report["models"][name] = result
        print(f"{name:<10}attention span (s of original speech), last layer: " +
              ", ".join(f"{k} {v[-1]:.2f}" for k, v in spans.items()), flush=True)
    report["chance"] = 1 / (len(audios) * BINS)
    json.dump(report, open(args.out, "w"), indent=1)


if __name__ == "__main__":
    main()
