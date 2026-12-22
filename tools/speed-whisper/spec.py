"""Speculative decoding with a CTC draft: the seq2seq model's own answer (greedy), for fewer sequential decoder steps.

One encoder pass per piece feeds both a CTC head (trained on the frozen encoder: ctc.py train --freeze-encoder) and
the decoder. The CTC head writes a whole draft transcript at once. The decoder then checks the draft in parallel:
one forward pass over [prompt + accepted tokens + rest of the draft] gives its own greedy choice at every position;
the draft is accepted up to the first disagreement, the decoder's own token is taken there, and the rest of the
draft is re-attached after the last accepted word (word alignment, so a misspelt word of a different token length
does not throw the rest out of step). Every accepted token equals the decoder's argmax given the exact prefix, so the
output is the model's greedy transcript (up to fp16 ties); the draft only decides how many rounds it takes.

Batched: each round re-runs every unfinished sequence from the shortest accepted prefix in the batch (the KV cache
is cropped there), so a round costs one parallel pass, not one per token.

    SW_TRAIN=train_grid python spec.py --model runs/ctc-s4h2/latest --zoom cont:2:400::6.5 --speeds 1,8,10,12 \
        --out results/spec.jsonl
Reports, per speed: words right for spec and for plain greedy (generate), how many texts are identical, rounds and
tokens, and GPU seconds per hour of original speech for encoder, CTC head, decoder (spec) and greedy generate.
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
if os.environ.get("SW_TRAIN"):
    import importlib
    sys.modules["train"] = importlib.import_module(os.environ["SW_TRAIN"])

import jiwer
import numpy as np
import torch
from transformers.cache_utils import DynamicCache, EncoderDecoderCache

import ctc
import paper_eval
import train



def sync():
    torch.cuda.synchronize()


def word_starts(tok, ids):
    """For a token list, the index where each word starts (a token whose text begins with a space, or the first)."""
    starts = []
    for i, t in enumerate(ids):
        s = tok.convert_ids_to_tokens(t)
        if i == 0 or s.startswith("Ġ"):
            starts.append(i)
    return starts


def _similar(a, b):
    """Is word a a misspelling of word b (rather than a different word)?"""
    import difflib
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.5


class Draft:
    """One sequence: accepted tokens (after the prompt) and the CTC draft's words.

    Anchor: `cur` is the draft index of the word the decoder is writing now (its last accepted word, which may be
    unfinished) and `nxt` the draft index offered after it. Each round the last accepted word is looked for near
    where the proposal put it; if the decoder wrote something else there, it is a substitution when it resembles
    the draft word (continue after that word) and an insertion when it does not (offer that draft word again)."""

    def __init__(self, tok, text, eot):
        self.tok, self.eot = tok, eot
        self.words = text.split()
        self.acc = []
        self.done = False
        self.n_prev, self.cur, self.nxt = 0, -1, 0

    def proposal(self):
        W = self.words
        if not self.acc:
            text = " ".join(W)
        else:
            hw = self.tok.decode(self.acc).split()
            n, last = len(hw), (hw[-1] if hw else "")
            # where the proposal put this word: same word as before, or the (k-1)th word after the offered one
            expect = self.cur if n == self.n_prev else self.nxt + (n - self.n_prev - 1)
            found = None
            for j in sorted(range(max(0, expect - 1), min(len(W), expect + 4)), key=lambda j: (abs(j - expect), j)):
                if last and W[j].startswith(last):
                    found = j
                    break
            if found is not None:
                self.cur, self.nxt = found, found + 1
                tail = W[found][len(last):]
            elif 0 <= expect < len(W) and _similar(last, W[expect]):
                self.cur, self.nxt, tail = expect, expect + 1, ""      # misspelt / substituted draft word
            else:
                self.cur, self.nxt, tail = expect - 1, expect, ""      # a word the draft lacks: draft resumes here
            self.n_prev = n
            text = tail + "".join(" " + w for w in W[self.nxt:])
        ids = self.tok(text, add_special_tokens=False).input_ids if text else []
        return self.acc + ids + [self.eot]


@torch.no_grad()
def spec_decode(model, tok, enc, drafts, max_len=440):
    """Greedy transcripts for a batch, checking CTC drafts in parallel. Returns token lists, rounds, tokens run."""
    device = enc.device
    prompt = tok.convert_tokens_to_ids(["<|startoftranscript|>", "<|en|>", "<|transcribe|>", "<|notimestamps|>"])
    eot = tok.convert_tokens_to_ids("<|endoftext|>")
    pad = eot
    P = len(prompt)
    seqs = [Draft(tok, d, eot) for d in drafts]
    cache = EncoderDecoderCache(DynamicCache(), DynamicCache())
    cached = 0                        # positions (incl. prompt) held in the cache, valid for every sequence
    rounds = run_tokens = 0
    while not all(s.done for s in seqs) and rounds < max_len:
        rounds += 1
        for s in seqs:
            s.active = getattr(s, "active", 0) + (not s.done)
        props = [prompt + (s.proposal() if not s.done else s.acc + [eot]) for s in seqs]
        props = [p[:P + max_len] for p in props]
        L = max(len(p) for p in props)
        ids = torch.full((len(seqs), L), pad, dtype=torch.long)
        for i, p in enumerate(props):
            ids[i, :len(p)] = torch.tensor(p)
        ids = ids.to(device)
        new = ids[:, cached:]
        run_tokens += new.numel()
        out = model.model.decoder(input_ids=new, encoder_hidden_states=enc, past_key_values=cache, use_cache=True,
                                  cache_position=torch.arange(cached, L, device=device))
        cache = out.past_key_values
        pred = model.proj_out(out.last_hidden_state).argmax(-1).cpu().numpy()   # pred[j] = choice after position cached+j
        lowest = None
        for i, s in enumerate(seqs):
            if s.done:
                continue
            p = props[i]
            k = P + len(s.acc)                     # position being decided; its token is predicted at position k - 1
            while k - 1 - cached < pred.shape[1]:
                choice = int(pred[i, k - 1 - cached])
                if choice == eot or len(s.acc) + 1 >= max_len:
                    s.done = True
                    if choice != eot:
                        s.acc.append(choice)
                    break
                s.acc.append(choice)
                if k < len(p) and p[k] == choice:  # the proposal had it: position k's input was right, go on
                    k += 1
                    continue
                break
            if not s.done:                         # its newest token was not the input at that position: re-run it
                lowest = P + len(s.acc) - 1 if lowest is None else min(lowest, P + len(s.acc) - 1)
        if lowest is None:
            break
        # keep in the cache only positions every unfinished sequence has accepted (its last token is not run yet)
        keep = min(lowest, L)
        if keep < L:
            cache.self_attention_cache.crop(keep - L)          # transformers 5: negative = drop that many from the end
        cached = keep
    spec_decode.last = [getattr(s, "active", 0) for s in seqs]       # rounds each sequence was unfinished
    return [s.acc for s in seqs], rounds, run_tokens


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True)
    ap.add_argument("--zoom", default="cont:2:400::6.5")
    ap.add_argument("--speeds", default="1,8,10,12")
    ap.add_argument("--chapters", type=int, default=20)
    ap.add_argument("--set", default="librispeech-validation")
    ap.add_argument("--batch", type=int, default=32)
    ap.add_argument("--no-greedy", action="store_true", help="skip the plain generate() comparison")
    ap.add_argument("--out", default="results/spec.jsonl")
    ap.add_argument("--dump", help="jsonl of every piece: draft, spec and greedy text, rounds it was active")
    args = ap.parse_args()
    device = "cuda"
    train.ZOOM_AT = train.parse_zoom(args.zoom)
    train._extractors.clear()
    proc, cm = ctc.load(args.model, device)
    base = cm.base[0].half().to(device).eval()
    cm = cm.half().eval()
    tok = proc.tokenizer
    items = paper_eval.stretches(paper_eval.load_set(args.set), args.chapters, 0)
    hours = sum(len(a) for a, _, _ in items) / train.RATE / 3600
    refs = [paper_eval.NORMALIZE(r) for _, r, _ in items]

    def score(texts, cuts):
        hyps, k = [], 0
        for cs in cuts:
            hyps.append(paper_eval.NORMALIZE(" ".join(texts[k:k + len(cs)])) or "x"); k += len(cs)
        m = jiwer.process_words(refs, hyps)
        return round(1 - (m.substitutions + m.deletions + m.insertions) / (m.hits + m.substitutions + m.deletions), 4)

    for speed in [float(s) for s in args.speeds.split(",")]:
        fast = [paper_eval.speed_up(a, speed, "nonlinear") if speed != 1 else a for a, _, _ in items]
        zoomed = train.zoom_for(speed)[0] != 1
        piece = min(100.0 / speed, train.max_seconds(speed)) if zoomed else min(100.0 / speed, 28.0)
        step = int(piece * train.RATE)
        cuts = [[a[i:i + step] for i in range(0, len(a), step)] for a in fast]
        flat = [c for cs in cuts for c in cs]
        order = sorted(range(len(flat)), key=lambda i: len(flat[i]))
        t = dict(encoder=0.0, ctc=0.0, spec=0.0, greedy=0.0)
        spec_txt, ctc_txt, greedy_txt = [None] * len(flat), [None] * len(flat), [None] * len(flat)
        rounds = tokens_run = tokens_out = 0
        for warm in (True, False):
            groups = [order[:args.batch]] if warm else [order[b:b + args.batch] for b in range(0, len(order), args.batch)]
            for g in groups:
                part = [flat[i] for i in g]
                feats = train.features_for(part, speed, proc, tensors="pt").to(device, torch.float16)
                sync(); t0 = time.perf_counter()
                with torch.no_grad():
                    enc = base.model.encoder(feats).last_hidden_state
                sync(); t1 = time.perf_counter()
                with torch.no_grad():
                    best = cm.head(enc).argmax(-1).cpu().numpy()
                drafts = [ctc.ids_text(row[: ctc.frames_for(len(a), speed)].tolist()) for a, row in zip(part, best)]
                sync(); t2 = time.perf_counter()
                toks, r, n = spec_decode(base, tok, enc, drafts)
                sync(); t3 = time.perf_counter()
                if not args.no_greedy:
                    with torch.no_grad():
                        ids = base.generate(feats, language="en", task="transcribe", max_new_tokens=440)
                    sync()
                t4 = time.perf_counter()
                if warm:
                    continue
                t["encoder"] += t1 - t0; t["ctc"] += t2 - t1; t["spec"] += t3 - t2; t["greedy"] += t4 - t3
                rounds += r; tokens_run += n; tokens_out += sum(len(x) for x in toks)
                for j, i in enumerate(g):
                    if args.dump:
                        with open(args.dump, "a") as f:
                            f.write(json.dumps(dict(speed=speed, piece=i, rounds=spec_decode.last[j], tokens=len(toks[j]),
                                                    draft=drafts[j], spec=tok.decode(toks[j], skip_special_tokens=True),
                                                    greedy=None if args.no_greedy else tok.decode(ids[j], skip_special_tokens=True),
                                                    acc_ids=[int(x) for x in toks[j][:12]])) + "\n")
                    spec_txt[i] = tok.decode(toks[j], skip_special_tokens=True)
                    ctc_txt[i] = drafts[j]
                    if not args.no_greedy:
                        greedy_txt[i] = tok.decode(ids[j], skip_special_tokens=True)
        per_h = {k: round(v / hours, 2) for k, v in t.items()}
        row = dict(model=args.model, zoom=args.zoom, set=args.set, speed=speed, pieces=len(flat), batch=args.batch,
                   words_right=dict(spec=score(spec_txt, cuts), ctc=score(ctc_txt, cuts)),
                   rounds=rounds, tokens_out=tokens_out, tokens_run=tokens_run,
                   tokens_per_round_per_piece=round(tokens_out / max(1, rounds * args.batch), 2),
                   gpu_s_per_hour=per_h,
                   spec_total=round(per_h["encoder"] + per_h["ctc"] + per_h["spec"], 2))
        if not args.no_greedy:
            row["words_right"]["greedy"] = score(greedy_txt, cuts)
            row["identical_to_greedy"] = round(np.mean([a.strip() == b.strip() for a, b in zip(spec_txt, greedy_txt)]), 3)
            row["greedy_total"] = per_h["greedy"]      # generate() runs its own encoder pass, so this is the whole bill
            row["speedup_vs_greedy"] = round(per_h["greedy"] / max(1e-9, row["spec_total"]), 2)
        row["speedup_vs_stock_small"] = round(8.4 / max(1e-9, row["spec_total"]), 2)
        print(json.dumps(row), flush=True)
        with open(args.out, "a") as f:
            f.write(json.dumps(row) + "\n")


if __name__ == "__main__":
    main()
