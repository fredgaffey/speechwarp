"""Speed neurons: are there encoder MLP neurons that track playback speed, and does the speed model depend on them?

    cd ~/speedwhisper && python /path/neurons.py --model runs/rt-turbo/best --zoom cont:3.33:400 --out results/neurons.jsonl

1. Statistics. Validation stretches are sped up to each of --stat-speeds and cut into pieces as diagnose.py cuts
   them. For every encoder layer, a hook on fc1 records each neuron's mean pre-activation over the frames that hold
   audio, per piece. Per neuron: Spearman correlation of its piece means with log(speed) ("speed tuning").
   Reported per layer: how many neurons have |r| > 0.8 and > 0.9, and the top neurons.
2. Causal test. While the model hears 12x audio (and, as a check, 1x), the top-k speed-tuned neurons are clamped to
   the mean they take at 1x (as if the model believed the audio were normal speed), and words right is measured
   (greedy). Controls: k random neurons from the same layers, clamped the same way. If clamping speed neurons costs
   far more than clamping random ones, the speed handling is localised in them.
Validation only.
"""
import argparse
import json
import os
import random
import sys

sys.path.insert(0, os.getcwd())
if os.environ.get("SW_TRAIN"):
    import importlib
    sys.modules["train"] = importlib.import_module(os.environ["SW_TRAIN"])

import jiwer
import numpy as np
import torch
from scipy.stats import spearmanr
from transformers import WhisperForConditionalGeneration, WhisperProcessor

import paper_eval
import train


def pieces_for(items, speed):
    fast = [paper_eval.speed_up(a, speed, "nonlinear") if speed != 1 else a for a, _, _ in items]
    piece = min(100.0 / speed, train.max_seconds(speed)) if train.zoom_for(speed)[0] != 1 else min(100.0 / speed, 28.0)
    step = int(piece * train.RATE)
    return [[a[i:i + step] for i in range(0, len(a), step)] for a in fast]


def valid_frames(n_samples, speed):
    z = train.zoom_for(speed)[0]
    hop = int(round(160 / z)) if z != 1 else 160
    return max(1, min(1500, int(np.ceil(n_samples / hop / 2))))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True)
    ap.add_argument("--zoom", required=True)
    ap.add_argument("--out", default="results/neurons.jsonl")
    ap.add_argument("--stat-speeds", default="1,2,4,6,8,10,12")
    ap.add_argument("--stat-chapters", type=int, default=8)
    ap.add_argument("--eval-chapters", type=int, default=10)
    ap.add_argument("--ks", default="16,64,256,1024")
    args = ap.parse_args()
    device = "cuda"
    train.ZOOM_AT = train.parse_zoom(args.zoom)
    train._extractors.clear()
    proc = WhisperProcessor.from_pretrained(args.model)
    model = WhisperForConditionalGeneration.from_pretrained(args.model, torch_dtype=torch.float16).to(device).eval()
    layers = model.model.encoder.layers
    L, N = len(layers), layers[0].fc1.out_features
    print(f"{args.model}: {L} encoder layers x {N} neurons", flush=True)

    # ---- hooks: record per-piece means, or clamp chosen neurons -------------------------------------------------
    state = {"record": None, "valid": None, "clamp": {}}

    def hook(li):
        def f(module, inp, out):
            if state["record"] is not None:
                v = state["valid"]
                means = torch.stack([out[b, :v[b]].float().mean(0) for b in range(out.shape[0])])
                state["record"][li].append(means.cpu().numpy())
            if li in state["clamp"]:
                idx, val = state["clamp"][li]
                out[..., idx] = val.to(out.dtype)
            return out
        return f
    for li, layer in enumerate(layers):
        layer.fc1.register_forward_hook(hook(li))

    stats_items = paper_eval.stretches(paper_eval.load_set("librispeech-validation"), args.stat_chapters, 0)
    speeds = [float(s) for s in args.stat_speeds.split(",")]
    means, speed_of = [[] for _ in range(L)], []
    for speed in speeds:
        flat = [p for cs in pieces_for(stats_items, speed) for p in cs]
        for b in range(0, len(flat), 8):
            part = flat[b:b + 8]
            feats = train.features_for(part, speed, proc, tensors="pt").to(device, torch.float16)
            state["record"] = [[] for _ in range(L)]
            state["valid"] = [valid_frames(len(a), speed) for a in part]
            with torch.no_grad():
                model.model.encoder(feats)
            for li in range(L):
                means[li].append(state["record"][li][0])
            speed_of += [speed] * len(part)
        print(f"stats {speed}x: {len(flat)} pieces", flush=True)
    state["record"] = None
    speed_of = np.log(np.array(speed_of))
    A = [np.concatenate(m) for m in means]                            # per layer [pieces, N]
    one = speed_of == 0
    rho = np.zeros((L, N))
    for li in range(L):
        r = spearmanr(A[li], speed_of[:, None], axis=0).correlation   # (N+1)x(N+1); last row = speed
        rho[li] = np.nan_to_num(r[-1, :-1])
    per_layer = [dict(layer=li, n_r08=int((np.abs(rho[li]) > 0.8).sum()), n_r09=int((np.abs(rho[li]) > 0.9).sum()),
                      top=[[int(n), round(float(rho[li, n]), 3)] for n in np.argsort(-np.abs(rho[li]))[:5]])
                 for li in range(L)]
    for p in per_layer:
        print(json.dumps(p), flush=True)
    with open(args.out, "a") as f:
        f.write(json.dumps(dict(model=args.model, zoom=args.zoom, kind="tuning", layers=L, neurons=N,
                                per_layer=per_layer)) + "\n")

    # ---- causal test -------------------------------------------------------------------------------------------
    eval_items = paper_eval.stretches(paper_eval.load_set("librispeech-validation"), args.eval_chapters, 0)
    refs = [paper_eval.NORMALIZE(r) for _, r, _ in eval_items]
    cuts = {s: pieces_for(eval_items, s) for s in (1.0, 12.0)}
    mean_1x = [torch.tensor(A[li][one].mean(0), device=device) for li in range(L)]

    def words_right(speed):
        cs = cuts[speed]
        flat = [p for c in cs for p in c]
        texts = []
        for b in range(0, len(flat), 16):
            feats = train.features_for(flat[b:b + 16], speed, proc, tensors="pt").to(device, torch.float16)
            with torch.no_grad():
                ids = model.generate(feats, language="en", task="transcribe", max_new_tokens=440)
            texts += proc.batch_decode(ids, skip_special_tokens=True)
        hyps, k = [], 0
        for c in cs:
            hyps.append(paper_eval.NORMALIZE(" ".join(texts[k:k + len(c)])) or "x"); k += len(c)
        m = jiwer.process_words(refs, hyps)
        return round(1 - (m.substitutions + m.deletions + m.insertions) / (m.hits + m.substitutions + m.deletions), 4)

    order = np.dstack(np.unravel_index(np.argsort(-np.abs(rho), axis=None), rho.shape))[0]   # (layer, neuron) by |r|
    rng = np.random.default_rng(0)

    def clamp_set(pairs):
        by = {}
        for li, n in pairs:
            by.setdefault(int(li), []).append(int(n))
        return {li: (torch.tensor(ns, device=device), mean_1x[li][ns]) for li, ns in by.items()}

    def run(name, pairs):
        state["clamp"] = clamp_set(pairs) if pairs is not None else {}
        row = dict(model=args.model, zoom=args.zoom, kind="ablation", condition=name, k=0 if pairs is None else len(pairs),
                   layers_hit=sorted({int(l) for l, _ in pairs}) if pairs is not None else [],
                   wr12=words_right(12.0), wr1=words_right(1.0))
        state["clamp"] = {}
        print(json.dumps(row), flush=True)
        with open(args.out, "a") as f:
            f.write(json.dumps(row) + "\n")

    run("none", None)
    for k in [int(x) for x in args.ks.split(",")]:
        top = order[:k]
        run(f"top{k}-speed", top)
        layer_counts = np.bincount(top[:, 0], minlength=L)          # random neurons drawn from the same layers
        rand = [(li, n) for li in range(L) for n in rng.choice(N, layer_counts[li], replace=False)]
        run(f"random{k}", rand)


if __name__ == "__main__":
    main()
