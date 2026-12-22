"""Phonetic awareness inside the encoder: can a linear probe read which phoneme is playing from each encoder frame, at
1x and at high speed, layer by layer? Validation data only.

    cd ~/speedwhisper && .venv/bin/python /path/probe.py --cmudict /path/cmudict.dict --out results/probe.json

1. Phoneme timing at 1x: wav2vec2-base-960h (letters, CTC) force-aligns each utterance's transcript; each word's
   CMUdict phonemes share its span evenly (an approximation inside words; word edges are aligned).
2. Each utterance is sped up evenly (speechwarp, nonlinear=0), so original time maps linearly onto fast time, and
   run through the encoder with continuous zoom. One encoder frame covers 20 ms x speed / zoom of original speech.
3. For each kept frame: label = phoneme at the frame's centre; purity = share of the frame's original span that
   phoneme fills (how many sounds one frame has to hold).
4. Per condition and layer: softmax regression on the frame states, 5-fold split by utterance. Reported: phoneme
   accuracy, accuracy per manner class, and transfer (probe trained on 1x frames, tested on fast frames).
"""
import argparse
import json
import os
import random
import sys

sys.path.insert(0, os.getcwd())

import numpy as np
import torch
from transformers import Wav2Vec2ForCTC, Wav2Vec2Processor, WhisperForConditionalGeneration, WhisperProcessor

import paper_eval
import train

MANNER = {}
for p in "P B T D K G".split(): MANNER[p] = "stop"
for p in "F V TH DH S Z SH ZH HH".split(): MANNER[p] = "fricative"
for p in "CH JH".split(): MANNER[p] = "affricate"
for p in "M N NG".split(): MANNER[p] = "nasal"
for p in "L R".split(): MANNER[p] = "liquid"
for p in "W Y".split(): MANNER[p] = "glide"
for p in "AA AE AH AO AW AY EH ER EY IH IY OW OY UH UW".split(): MANNER[p] = "vowel"
PHONES = sorted(MANNER)
LAYERS = [0, 2, 4, 6, 8, 10, 12]


def ctc_align(logp, tokens, blank):
    """Viterbi CTC forced alignment. logp [T, V] log-probs; returns per token (start_frame, end_frame)."""
    T = logp.shape[0]
    ext = [blank]
    for t in tokens:
        ext += [t, blank]
    S = len(ext)
    ext = np.array(ext)
    neg = -1e30
    dp = np.full((T, S), neg)
    bp = np.zeros((T, S), dtype=np.int8)
    dp[0, 0] = logp[0, ext[0]]
    if S > 1:
        dp[0, 1] = logp[0, ext[1]]
    allow2 = np.zeros(S, bool)
    allow2[2:] = (ext[2:] != blank) & (ext[2:] != ext[:-2])
    for t in range(1, T):
        prev = dp[t - 1]
        c0 = prev
        c1 = np.r_[neg, prev[:-1]]
        c2 = np.where(allow2, np.r_[neg, neg, prev[:-2]], neg)
        stack = np.stack([c0, c1, c2])
        bp[t] = stack.argmax(0)
        dp[t] = stack.max(0) + logp[t, ext]
    s = S - 1 if S == 1 or dp[T - 1, S - 1] >= dp[T - 1, S - 2] else S - 2
    path = np.zeros(T, int)
    for t in range(T - 1, -1, -1):
        path[t] = s
        s -= int(bp[t, s])
    spans = {}
    for t, s in enumerate(path):
        if ext[s] != blank:
            k = (s - 1) // 2
            a, b = spans.get(k, (t, t))
            spans[k] = (min(a, t), max(b, t) + 1)
    return [spans.get(k) for k in range(len(tokens))]


def phone_timeline(audio, text, aligner, cmu, device):
    """[(start_s, end_s, phone)] for words found in CMUdict; None if alignment fails."""
    proc, model = aligner
    inputs = proc(audio, sampling_rate=16000, return_tensors="pt").input_values.to(device)
    with torch.no_grad():
        logp = torch.log_softmax(model(inputs).logits[0].float(), -1).cpu().numpy()
    vocab = proc.tokenizer.get_vocab()
    words = text.upper().split()
    tokens, owner = [], []
    for i, w in enumerate(words):
        if i:
            tokens.append(vocab["|"]); owner.append(-1)
        for ch in w:
            if ch in vocab:
                tokens.append(vocab[ch]); owner.append(i)
    if len(tokens) > logp.shape[0]:
        return None
    spans = ctc_align(logp, tokens, proc.tokenizer.pad_token_id)
    frame = len(audio) / 16000 / logp.shape[0]
    out = []
    for i, w in enumerate(words):
        idx = [k for k, o in enumerate(owner) if o == i and spans[k]]
        phones = cmu.get(w.lower())
        if not idx or not phones:
            continue
        a, b = spans[idx[0]][0] * frame, spans[idx[-1]][1] * frame
        step = (b - a) / len(phones)
        out += [(a + j * step, a + (j + 1) * step, p) for j, p in enumerate(phones)]
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="runs/rc-zoom-big/best")
    ap.add_argument("--cmudict", required=True)
    ap.add_argument("--out", default="results/probe.json")
    ap.add_argument("--utterances", type=int, default=400)
    ap.add_argument("--per-utt", type=int, default=40, help="frames kept per utterance and condition")
    ap.add_argument("--conditions", default="1@cont:3.33:400,4@cont:3.33:400,8@cont:3.33:400,12@cont:3.33:400,"
                                            "8@cont:2.5:400,12@cont:2.5:400,12@")
    args = ap.parse_args()
    device = "cuda" if torch.cuda.is_available() else "cpu"
    rng = random.Random(0)

    cmu = {}
    for line in open(args.cmudict):
        w, *ph = line.split("#")[0].split()
        if ph and "(" not in w:
            cmu[w] = [p.rstrip("012") for p in ph]
    chapters = train.load_chapters("data/librispeech/all/validation.clean")
    utts = [u for c in chapters for u in c]
    rng.shuffle(utts)
    utts = utts[: args.utterances]

    aligner = (Wav2Vec2Processor.from_pretrained("facebook/wav2vec2-base-960h"),
               Wav2Vec2ForCTC.from_pretrained("facebook/wav2vec2-base-960h").to(device).eval())
    data = []
    for audio_bytes, text in utts:
        audio = train.decode(audio_bytes)
        tl = phone_timeline(audio, text, aligner, cmu, device)
        if tl:
            data.append((audio, tl))
    del aligner
    torch.cuda.empty_cache()
    print(f"{len(data)} utterances aligned, {sum(len(t) for _, t in data)} phones", flush=True)

    processor = WhisperProcessor.from_pretrained(args.model)
    model = WhisperForConditionalGeneration.from_pretrained(args.model, torch_dtype=torch.float16).to(device).eval()
    global LAYERS
    depth = model.config.encoder_layers                      # 12 for small, 32 for large-v3/turbo
    LAYERS = sorted({round(i * depth / 6) for i in range(7)})
    results = {"conditions": {}, "phones": PHONES}
    feats_by_cond = {}
    for cond in args.conditions.split(","):
        speed_s, _, zoom = cond.partition("@")
        speed = float(speed_s)
        train.ZOOM_AT = train.parse_zoom(zoom)
        train._extractors.clear()
        k = train.zoom_for(speed)[0]
        frame_orig = 0.02 * speed / k             # seconds of original speech per encoder frame
        X = {l: [] for l in LAYERS}
        y, purity, utt_id = [], [], []
        for u, (audio, tl) in enumerate(data):
            fast = paper_eval.speed_up(audio, speed, "even") if speed != 1 else audio
            fast = fast[: int(train.max_seconds(speed) * train.RATE)]
            feats = torch.tensor(train.features_for([fast], speed, processor)).to(device, torch.float16)
            with torch.no_grad():
                hs = model.model.encoder(feats, output_hidden_states=True).hidden_states
            frames = min(1500, int(len(fast) / train.RATE * speed / frame_orig))
            starts = np.array([a for a, _, _ in tl]); ends = np.array([b for _, b, _ in tl])
            cand = []
            for f in range(frames):
                a, b = f * frame_orig, (f + 1) * frame_orig
                c = (a + b) / 2
                hit = np.where((starts <= c) & (ends > c))[0]
                if len(hit) == 0:
                    continue
                i = hit[0]
                cover = max(0.0, min(b, ends[i]) - max(a, starts[i])) / (b - a)
                cand.append((f, PHONES.index(tl[i][2]), cover))
            for f, lab, cover in random.Random(u).sample(cand, min(args.per_utt, len(cand))):
                for l in LAYERS:
                    X[l].append(hs[l][0, f].float().cpu().numpy())
                y.append(lab); purity.append(cover); utt_id.append(u)
        y = np.array(y); utt_id = np.array(utt_id)
        feats_by_cond[cond] = ({l: np.array(X[l], np.float32) for l in LAYERS}, y, utt_id)
        results["conditions"][cond] = {"speed": speed, "zoom": zoom or None, "zoom_k": k,
                                       "original_ms_per_frame": round(1000 * frame_orig, 1),
                                       "frames": int(len(y)), "mean_purity": round(float(np.mean(purity)), 3)}
        print(cond, results["conditions"][cond], flush=True)
    del model
    torch.cuda.empty_cache()

    def fit(Xtr, ytr, epochs=300):
        mu, sd = Xtr.mean(0), Xtr.std(0) + 1e-5
        Xt = torch.tensor((Xtr - mu) / sd, device=device)
        yt = torch.tensor(ytr, device=device)
        W = torch.zeros(Xt.shape[1], len(PHONES), device=device, requires_grad=True)
        b = torch.zeros(len(PHONES), device=device, requires_grad=True)
        opt = torch.optim.Adam([W, b], lr=0.01, weight_decay=1e-3)
        for _ in range(epochs):
            opt.zero_grad()
            torch.nn.functional.cross_entropy(Xt @ W + b, yt).backward()
            opt.step()
        return lambda Xe: ((torch.tensor((Xe - mu) / sd, device=device) @ W + b).argmax(1).cpu().numpy())

    manners = sorted(set(MANNER.values()))
    for cond, (X, y, uid) in feats_by_cond.items():
        r = results["conditions"][cond]
        r["layers"] = {}
        folds = uid % 5
        for l in LAYERS:
            pred = np.zeros_like(y)
            for k in range(5):
                tr, te = folds != k, folds == k
                pred[te] = fit(X[l][tr], y[tr])(X[l][te])
            acc = float((pred == y).mean())
            by = {m: round(float((pred[np.isin(y, [PHONES.index(p) for p in PHONES if MANNER[p] == m])] ==
                                  y[np.isin(y, [PHONES.index(p) for p in PHONES if MANNER[p] == m])]).mean()), 3)
                  for m in manners}
            manner_acc = float(np.mean([MANNER[PHONES[a]] == MANNER[PHONES[b]] for a, b in zip(pred, y)]))
            r["layers"][l] = {"phone_acc": round(acc, 3), "manner_acc": round(manner_acc, 3), "by_manner": by}
        # transfer: probe trained on 1x frames at this layer, tested here (different utterance folds avoided by
        # training on all 1x frames: the 1x and fast frames come from the same utterances, so this is optimistic)
        base = "1@cont:3.33:400"
        if cond != base and base in feats_by_cond:
            Xb, yb, _ = feats_by_cond[base]
            r["transfer_from_1x"] = {l: round(float((fit(Xb[l], yb)(X[l]) == y).mean()), 3) for l in (LAYERS[2], LAYERS[4], LAYERS[6])}
        print(cond, json.dumps({l: v["phone_acc"] for l, v in r["layers"].items()}),
              "manner@last", r["layers"][LAYERS[-1]]["by_manner"], "transfer", r.get("transfer_from_1x"), flush=True)
    results["chance_majority"] = round(float(np.bincount(feats_by_cond[next(iter(feats_by_cond))][1]).max() /
                                             len(feats_by_cond[next(iter(feats_by_cond))][1])), 3)
    json.dump(results, open(args.out, "w"), indent=1)


if __name__ == "__main__":
    main()
