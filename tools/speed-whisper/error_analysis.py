"""Which words does the recognizer lose at high speed? Splits reference words into classes and reports, per system and
speed, how often each class is missed (deleted or substituted). Also cuts aligned segments for the meaning test.

    .venv/bin/python error_analysis.py results/errors/texts.jsonl [--segments results/errors/segments]

Classes:
  function  - closed-class words (the, of, and, he, was...): carry grammar, little meaning, easy to infer from context
  content   - everything else (nouns, verbs, adjectives, adverbs)
  rare      - content words used at most twice in the test text (names, unusual words):
              the hardest to recover from context, so the ones that decide whether meaning survives
"""
import argparse
import collections
import json
import os
import random

import jiwer

FUNCTION = set("""a an the and or but nor so yet for of in on at to from by with about as into onto upon over under
above below between through during before after since until than then that this these those there here which who whom
whose what when where why how whether if though although because while i me my mine we us our ours you your yours he
him his she her hers it its they them their theirs myself yourself himself herself itself ourselves themselves one
is am are was were be been being have has had having do does did doing will would shall should can could may might
must not no nor any some all each every both either neither such only own same other another more most very too just
also even still again ever never now oh well up down out off s t d ll re ve m""".split())


def classify(words, common):
    return ["function" if w in FUNCTION else "content" if w in common else "rare" for w in words]


def align(ref, hyp):
    """Per reference word: hit, sub or del (insertions counted separately)."""
    out = jiwer.process_words(ref, hyp)
    status, inserted = [], 0
    for chunk in out.alignments[0]:
        n = chunk.ref_end_idx - chunk.ref_start_idx
        if chunk.type == "equal":
            status += ["hit"] * n
        elif chunk.type == "substitute":
            status += ["sub"] * n
        elif chunk.type == "delete":
            status += ["del"] * n
        else:
            inserted += chunk.hyp_end_idx - chunk.hyp_start_idx
    return status, inserted, out


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("texts")
    parser.add_argument("--segments", help="write blinded ~40-word segments for the meaning test here")
    parser.add_argument("--speeds", default="8,10,12", help="speeds to cut segments at")
    parser.add_argument("--per-cell", type=int, default=12, help="segments per system and speed")
    args = parser.parse_args()
    rows = [json.loads(line) for line in open(args.texts)]

    counts = collections.Counter(w for r in rows for w in r["ref"].split())
    common = {w for w, c in counts.items() if c > 2 * len({(r["system"], r["speed"]) for r in rows})}  # seen 3+ times in the text

    table = collections.defaultdict(lambda: collections.Counter())
    for r in rows:
        ref = r["ref"].split()
        status, inserted, _ = align(r["ref"], r["hyp"])
        key = (r["system"], r["speed"])
        for cls, st in zip(classify(ref, common), status):
            table[key][cls, st] += 1
            table[key][cls, "n"] += 1
        table[key]["inserted"] += inserted

    print(f"{'system':<11}{'speed':>6}  {'function':>9}{'content':>9}{'rare':>9}   share of misses that are function words")
    for (system, speed) in sorted(table):
        t = table[system, speed]
        missed = {c: (t[c, "sub"] + t[c, "del"]) / max(t[c, "n"], 1) for c in ("function", "content", "rare")}
        total = sum(t[c, "sub"] + t[c, "del"] for c in ("function", "content", "rare"))
        share = (t["function", "sub"] + t["function", "del"]) / max(total, 1)
        print(f"{system:<11}{speed:>5}x  " + "".join(f"{100 * missed[c]:8.1f}%" for c in ("function", "content", "rare"))
              + f"   {100 * share:.0f}%  (inserted {t['inserted']})")
    print("\nmissed = substituted or deleted, as a share of that class's reference words")

    if args.segments:
        cut_segments(rows, args)


def cut_segments(rows, args):
    """~40-word reference windows with the matching transcript words, shuffled across systems so a reader can't
    tell which system wrote which. key.json (kept apart from the reader's files) maps ids back."""
    rng = random.Random(0)
    speeds = {float(s) for s in args.speeds.split(",")}
    by_cell = collections.defaultdict(list)
    for r in rows:
        if r["speed"] in speeds:
            by_cell[r["system"], r["speed"]].append(r)
    # Same stretches and offsets for every system, so both are judged on identical passages.
    picks = {}
    segments = []
    for (system, speed), cell in sorted(by_cell.items()):
        for r in cell:
            ref = r["ref"].split()
            status, _, out = align(r["ref"], r["hyp"])
            if (r["stretch"], speed) not in picks:
                picks[r["stretch"], speed] = rng.randrange(max(1, len(ref) - 40))
            start = picks[r["stretch"], speed]
            hyp_words = r["hyp"].split()
            # map the ref window onto hyp positions through the alignment
            lo = hi = None
            for chunk in out.alignments[0]:
                if chunk.ref_end_idx > start and chunk.ref_start_idx < start + 40 and chunk.type != "insert":
                    lo = chunk.hyp_start_idx if lo is None else lo
                    hi = chunk.hyp_end_idx
            segments.append(dict(system=system, speed=speed, stretch=r["stretch"],
                                 ref=" ".join(ref[start:start + 40]),
                                 hyp=" ".join(hyp_words[lo:hi]) if lo is not None else ""))
    chosen = []
    for (system, speed), cell in sorted(by_cell.items()):
        mine = [s for s in segments if s["system"] == system and s["speed"] == speed]
        chosen += sorted(mine, key=lambda s: s["stretch"])[: args.per_cell]
    rng.shuffle(chosen)
    os.makedirs(args.segments, exist_ok=True)
    key = {}
    with open(os.path.join(args.segments, "transcripts.txt"), "w") as f:
        for i, s in enumerate(chosen):
            sid = f"S{i:03d}"
            key[sid] = s
            f.write(f"{sid}: {s['hyp'] or '(nothing)'}\n")
    json.dump(key, open(os.path.join(args.segments, "key.json"), "w"), indent=1)
    print(f"\n{len(chosen)} blinded segments in {args.segments}/transcripts.txt")


if __name__ == "__main__":
    main()
