"""Is phonetic information lost by the short STFT window or by the sped-up audio itself? A probe on log-mel features
alone (no Whisper), so window and hop can be set freely without any train/test mismatch.

    cd ~/speedwhisper && .venv/bin/python /path/featprobe.py --cmudict /path/cmudict.dict --out results/featprobe.json

Same phoneme timing as probe.py (wav2vec2 forced alignment, CMUdict, even speed-up so time maps linearly). Each
condition is speed@hop:window (samples of the sped-up audio, 16 kHz). For each STFT frame we take the 80 log-mel
bands of the frames within +-40 ms of original speech around it, pooled into 5 time bins (400 numbers, the same for
every condition), and probe the phoneme at the centre with softmax regression, 5 folds by utterance.

If a longer window at the same hop gives back most of the 12x loss, the loss is the window (frequency resolution) and
a better input representation can fix it; if not, the speed-up has removed the information from the audio itself.
"""
import argparse
import json
import os
import random
import sys

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import numpy as np
import torch
from transformers import Wav2Vec2ForCTC, Wav2Vec2Processor, WhisperFeatureExtractor

import paper_eval
import train
from probe import MANNER, PHONES, phone_timeline


def logmel(audio, hop, window, fft, mel):
    x = torch.from_numpy(np.asarray(audio, np.float32))
    spec = torch.stft(x, fft, hop, win_length=window, window=torch.hann_window(window), return_complex=True)
    power = spec[:, :-1].abs() ** 2
    log = torch.clamp(mel @ power, min=1e-10).log10()
    log = torch.maximum(log, log.max() - 8.0)
    return ((log + 4.0) / 4.0).numpy().T                  # [frames, 80]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cmudict", required=True)
    ap.add_argument("--out", default="results/featprobe.json")
    ap.add_argument("--utterances", type=int, default=300)
    ap.add_argument("--per-utt", type=int, default=60)
    ap.add_argument("--conditions", default="1@160:400,4@133:333,4@133:400,8@67:167,8@67:400,12@44:111,12@44:222,"
                                            "12@44:400,12@33:83,12@33:400,12@22:400")
    args = ap.parse_args()
    device = "cuda" if torch.cuda.is_available() else "cpu"
    cmu = {}
    for line in open(args.cmudict):
        w, *ph = line.split("#")[0].split()
        if ph and "(" not in w:
            cmu[w] = [p.rstrip("012") for p in ph]
    utts = [u for c in train.load_chapters("data/librispeech/all/validation.clean") for u in c]
    random.Random(1).shuffle(utts)
    aligner = (Wav2Vec2Processor.from_pretrained("facebook/wav2vec2-base-960h"),
               Wav2Vec2ForCTC.from_pretrained("facebook/wav2vec2-base-960h").to(device).eval())
    data = []
    for audio_bytes, text in utts[: args.utterances]:
        audio = train.decode(audio_bytes)
        tl = phone_timeline(audio, text, aligner, cmu, device)
        if tl:
            data.append((audio, tl))
    del aligner
    print(f"{len(data)} utterances aligned", flush=True)
    fast_cache = {}
    results = {}
    for cond in args.conditions.split(","):
        speed_s, _, hw = cond.partition("@")
        speed = float(speed_s)
        hop, window = map(int, hw.split(":"))
        fft = max(400, window)
        mel = torch.from_numpy(WhisperFeatureExtractor(feature_size=80, sampling_rate=16000, hop_length=hop,
                                                       n_fft=fft).mel_filters).float().T
        orig_per_frame = hop * speed / 16000              # seconds of original speech per STFT frame
        half = max(1, int(round(0.04 / orig_per_frame)))  # frames within +-40 ms of original speech
        X, y, uid = [], [], []
        for u, (audio, tl) in enumerate(data):
            if speed not in fast_cache:
                fast_cache[speed] = {}
            if u not in fast_cache[speed]:
                fast_cache[speed][u] = paper_eval.speed_up(audio, speed, "even") if speed != 1 else audio
            feats = logmel(fast_cache[speed][u], hop, window, fft, mel)
            starts = np.array([a for a, _, _ in tl]); ends = np.array([b for _, b, _ in tl])
            cand = []
            for f in range(half, len(feats) - half):
                c = f * orig_per_frame
                hit = np.where((starts <= c) & (ends > c))[0]
                if len(hit):
                    cand.append((f, PHONES.index(tl[hit[0]][2])))
            for f, lab in random.Random(u).sample(cand, min(args.per_utt, len(cand))):
                ctx = feats[f - half: f + half + 1]                       # [2*half+1, 80]
                if len(ctx) >= 5:
                    X.append(np.concatenate([ctx[b].mean(0) for b in np.array_split(np.arange(len(ctx)), 5)]))
                else:   # fewer frames than bins: sample them evenly (repeats), so every condition gives 400 numbers
                    X.append(np.concatenate([ctx[i] for i in np.linspace(0, len(ctx) - 1, 5).round().astype(int)]))
                y.append(lab); uid.append(u)
        X = np.array(X, np.float32); y = np.array(y); uid = np.array(uid)
        pred = np.zeros_like(y)
        for k in range(5):
            tr, te = uid % 5 != k, uid % 5 == k
            mu, sd = X[tr].mean(0), X[tr].std(0) + 1e-5
            Xt = torch.tensor((X[tr] - mu) / sd, device=device); yt = torch.tensor(y[tr], device=device)
            W = torch.zeros(X.shape[1], len(PHONES), device=device, requires_grad=True)
            b = torch.zeros(len(PHONES), device=device, requires_grad=True)
            opt = torch.optim.Adam([W, b], lr=0.01, weight_decay=1e-3)
            for _ in range(300):
                opt.zero_grad(); torch.nn.functional.cross_entropy(Xt @ W + b, yt).backward(); opt.step()
            pred[te] = (torch.tensor((X[te] - mu) / sd, device=device) @ W + b).argmax(1).cpu().numpy()
        by = {}
        for m in sorted(set(MANNER.values())):
            mask = np.isin(y, [PHONES.index(p) for p in PHONES if MANNER[p] == m])
            by[m] = round(float((pred[mask] == y[mask]).mean()), 3)
        results[cond] = {"speed": speed, "hop": hop, "window": window, "window_ms_fast": round(1000 * window / 16000, 1),
                         "frame_ms_original": round(1000 * orig_per_frame, 1), "context_frames": 2 * half + 1,
                         "phone_acc": round(float((pred == y).mean()), 3), "by_manner": by, "n": int(len(y))}
        print(cond, json.dumps(results[cond]), flush=True)
    json.dump(results, open(args.out, "w"), indent=1)


if __name__ == "__main__":
    main()
