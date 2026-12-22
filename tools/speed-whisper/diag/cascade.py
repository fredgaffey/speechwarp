"""Confidence-gated cascade, simulated from saved decodes: a cheap pass (one greedy decode with per-piece confidence,
diagnose.py --texts) is kept where the model is sure; pieces it is unsure of are replaced by the expensive answer
(ROVER over many decodes) for the same span. Prints words right against compute for a sweep of thresholds.

    python3 cascade.py --cheap results/diag9-z25-texts.jsonl --probe zref2.5 --speed 12 \
        --voters z25=results/diag7-z25-texts.jsonl ... [--cost-expensive 150]

Cost is in units of the cheap pass (1 = one greedy decode of everything); re-decoding a share f of the pieces with
the expensive method costs f * cost_expensive more. The expensive answer for a piece is taken from the full-audio
ROVER transcript by word alignment (their piece cuts differ), which approximates re-decoding just that piece.
Gates: "mean" (piece mean token log-prob below t) and "min" (any word's min token log-prob below t).
"oracle" flags exactly the pieces the cheap pass got wrong: the best any gate could do at that cost.
"""
import argparse
import json
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import numpy as np

from ana_lib import lev_align
from rover import errors, load, rover


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cheap", required=True)
    ap.add_argument("--probe", default="zref2.5")
    ap.add_argument("--speed", type=float, default=12.0)
    ap.add_argument("--voters", nargs="+", required=True)
    ap.add_argument("--cost-expensive", type=float, default=150.0,
                    help="expensive method's cost in cheap-pass units (26 decodes, 20 of them beam 5)")
    ap.add_argument("--cache", help="json file caching the ROVER transcripts")
    ap.add_argument("--context", type=int, default=2, help="word mode: words re-decoded either side of a flagged word")
    args = ap.parse_args()

    cheap = {}
    for line in open(args.cheap):
        r = json.loads(line)
        if r["probe"] == args.probe and r["speed"] == args.speed:
            cheap[r["stretch"]] = r
    d = {}
    for a in args.voters:
        tag, p = a.split("=", 1)
        d.update(load(p, tag))
    systems = sorted({k[0] for k in d if k[1] == args.speed})
    order = random.Random(0).sample(sorted(systems), len(systems))
    stretches = sorted(cheap)
    rov = json.load(open(args.cache)) if args.cache and os.path.exists(args.cache) else {}
    for s in stretches:
        if str(s) not in rov:
            rov[str(s)] = rover([d[(c, args.speed, s)][1] for c in order])
    if args.cache:
        json.dump(rov, open(args.cache, "w"))

    # per stretch: cheap words with (piece, word log-prob), piece stats, ROVER words assigned to each piece
    data = []
    for s in stretches:
        r = cheap[s]
        ref = r["ref"].split()
        words, piece_of, wlp = [], [], []
        stats = []
        for p, c in enumerate(r["conf"]):
            ws = [w for w, _ in c["words"]]
            words += ws; piece_of += [p] * len(ws); wlp += [l for _, l in c["words"]]
            stats.append((c["lp"], min([l for _, l in c["words"]], default=0.0), len(ws)))
        assigned = [[] for _ in r["conf"]]
        i = 0
        for a, b in lev_align(words, rov[str(s)]):
            if a is not None:
                if b is not None:
                    assigned[piece_of[i]].append(b)
                i += 1
            elif b is not None:
                assigned[piece_of[min(i, len(words) - 1)] if words else 0].append(b)
        cheap_by_piece = [[w for w, q in zip(words, piece_of) if q == p] for p in range(len(r["conf"]))]
        wrong = [errors(ref, sum([assigned[q] if q == p else cheap_by_piece[q] for q in range(len(stats))], [])) <
                 errors(ref, words) for p in range(len(stats))]
        data.append((ref, cheap_by_piece, assigned, stats, wrong))

    N = sum(len(ref) for ref, *_ in data)
    pieces = sum(len(st) for *_, st, _ in data)

    def score(flag):
        e = 0
        for k, (ref, cbp, asg, st, _) in enumerate(data):
            hyp = sum([asg[p] if flag[k][p] else cbp[p] for p in range(len(st))], [])
            e += errors(ref, hyp)
        f = sum(sum(x) for x in flag) / pieces
        return 100 * (1 - e / N), f

    base, _ = score([[False] * len(st) for *_, st, _ in data])
    full, _ = score([[True] * len(st) for *_, st, _ in data])
    print(f"{args.probe} {args.speed}x: {len(data)} stretches, {pieces} pieces, {N} words; "
          f"cheap alone {base:.1f}, expensive everywhere {full:.1f} (cost 1 + {args.cost_expensive:.0f})")
    print(f"{'gate':8s} {'threshold':>9s} {'flagged':>8s} {'cost':>6s} {'words right':>11s}")
    for gate, col in (("mean", 0), ("min", 1)):
        vals = np.array([x[col] for *_, st, _ in data for x in st])
        for q in (5, 10, 20, 30, 40, 50, 70):
            t = float(np.percentile(vals, q))
            acc, f = score([[x[col] < t for x in st] for *_, st, _ in data])
            print(f"{gate:8s} {t:9.3f} {100 * f:7.0f}% {1 + f * args.cost_expensive:6.1f} {acc:11.1f}")
    acc, f = score([list(w) for *_, w in data])
    print(f"{'oracle':8s} {'':9s} {100 * f:7.0f}% {1 + f * args.cost_expensive:6.1f} {acc:11.1f}")

    # Word mode: flag words whose min token log-prob is below t, plus `context` words either side; the expensive
    # answer replaces just those spans (ROVER words aligned to them, with insertions inside a span). Cost: share of
    # words in spans x cost_expensive (re-decoding short windows; ignores per-window overhead).
    wdata = []
    for s_ in stretches:
        r = cheap[s_]
        ref = r["ref"].split()
        words = [w for c in r["conf"] for w, _ in c["words"]]
        lps = [l for c in r["conf"] for _, l in c["words"]]
        al = lev_align(words, rov[str(s_)])
        wdata.append((ref, words, lps, al))
    W = sum(len(x[1]) for x in wdata)

    def wscore(t, oracle=False):
        e = n_in = 0
        for ref, words, lps, al in wdata:
            if oracle:
                bad = set(i for i, (a, b) in enumerate(p for p in lev_align(words, ref) if p[0] is not None) if a != b)
            flag = [(i in bad) if oracle else (l < t) for i, l in enumerate(lps)]
            span = [any(flag[max(0, i - args.context): i + args.context + 1]) for i in range(len(words))]
            n_in += sum(span)
            hyp, i = [], 0
            for a, b in al:
                if a is not None:
                    if span[i]:
                        if b is not None:
                            hyp.append(b)
                    else:
                        hyp.append(a)
                    i += 1
                elif b is not None and (span[i] if i < len(span) else span[-1] if span else False):
                    hyp.append(b)
            e += errors(ref, hyp)
        f = n_in / W
        return 100 * (1 - e / N), f
    print(f"word gate (+-{args.context} words)")
    all_lps = np.array([l for x in wdata for l in x[2]])
    for q in (2, 5, 10, 15, 20, 30):
        t = float(np.percentile(all_lps, q))
        acc, f = wscore(t)
        print(f"{'word':8s} {t:9.3f} {100 * f:7.0f}% {1 + f * args.cost_expensive:6.1f} {acc:11.1f}")
    acc, f = wscore(0, oracle=True)
    print(f"{'oracle':8s} {'':9s} {100 * f:7.0f}% {1 + f * args.cost_expensive:6.1f} {acc:11.1f}")
    # how well does word confidence spot wrong words? AUC over cheap words (wrong = not a hit in alignment to ref)
    lab, sc = [], []
    for ref, words, lps, _ in wdata:
        hyp_side = [p for p in lev_align(words, ref) if p[0] is not None]
        lab += [a != b for a, b in hyp_side]; sc += [-l for l in lps]
    lab, sc = np.array(lab), np.array(sc)
    order = np.argsort(sc); ranks = np.empty(len(sc)); ranks[order] = np.arange(1, len(sc) + 1)
    pos = lab.sum(); auc = (ranks[lab].sum() - pos * (pos + 1) / 2) / max(1, pos * (len(lab) - pos))
    print(f"word confidence vs word wrong: AUC {auc:.3f} ({100 * lab.mean():.1f}% of cheap words wrong)")


if __name__ == "__main__":
    main()
