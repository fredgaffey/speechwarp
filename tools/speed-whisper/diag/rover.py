"""ROVER-style word voting across several systems' transcripts of the same stretches (diag6 texts)."""
import json, sys, itertools
from collections import Counter
sys.path.insert(0, __import__("os").path.dirname(__import__("os").path.abspath(__file__)))
from ana_lib import lev_align

def load(path, tag):
    out = {}
    for l in open(path):
        r = json.loads(l)
        out[(f"{tag}:{r['probe']}", r["speed"], r["stretch"])] = (r["ref"].split(), " ".join(r["pieces"]).split())
    return out

def errors(ref, hyp):
    return sum(1 for a, b in lev_align(ref, hyp) if a != b)

def rover(hyps):
    # network: list of slots, each a list of len(sys so far) words ("" = no word)
    net = [[w] for w in hyps[0]]
    for k, h in enumerate(hyps[1:], 1):
        best = [Counter(s).most_common(1)[0][0] for s in net]
        # align against slot keys; use a sentinel for empty-majority slots so they still align
        pairs = lev_align([b or "<eps>" for b in best], h)
        new, i = [], 0
        for a, b in pairs:
            if a is None:              # insertion: new slot
                new.append([""] * k + [b])
            else:
                slot = net[i]; i += 1
                new.append(slot + [b if b is not None else ""])
        net = new
    return [w for s in net for w in [Counter(s).most_common(1)[0][0]] if w]

def main_diag6():
    d = {}
    d.update(load("diag6-z25-texts.jsonl", "z25")); d.update(load("diag6-z2-texts.jsonl", "z2"))
    systems = sorted({k[0] for k in d})
    for speed in (8.0, 10.0, 12.0):
        stretches = sorted({k[2] for k in d if k[1] == speed})
        N = sum(len(d[(systems[0], speed, s)][0]) for s in stretches)
        single = {}
        for sy in systems:
            single[sy] = 1 - sum(errors(*d[(sy, speed, s)]) for s in stretches) / N
        print(f"\n{speed}x  N={N}")
        for sy, v in sorted(single.items(), key=lambda x: -x[1])[:4]:
            print(f"  {sy:28s} {100*v:.1f}")
        ranked = sorted(systems, key=lambda s: -single[s])
        combos = {"top3": ranked[:3], "top5": ranked[:5], "all10": ranked,
                  "beam4": [s for s in ranked if "beam" in s],
                  "z25b+z2b+z25g": ["z25:zref2.5+beam5+snap", "z2:zref2+beam5+snap", "z25:zref2.5"]}
        for name, cs in combos.items():
            err = 0
            for s in stretches:
                ref = d[(cs[0], speed, s)][0]
                err += errors(ref, rover([d[(c, speed, s)][1] for c in cs]))
            print(f"  ROVER {name:22s} {100*(1-err/N):.1f}")


def main(argv):
    """rover.py TAG=texts.jsonl ...: per speed, every system's score and ROVER over the top-n and over all
    systems in a fixed random order (no selection on the scored data)."""
    import random
    d = {}
    for a in argv:
        tag, p = a.split("=", 1)
        d.update(load(p, tag))
    systems = sorted({k[0] for k in d})
    for speed in sorted({k[1] for k in d}):
        sysx = [s for s in systems if (s, speed, 0) in d]
        st = sorted({k[2] for k in d if k[1] == speed})
        N = sum(len(d[(sysx[0], speed, s)][0]) for s in st)
        sc = {sy: 1 - sum(errors(*d[(sy, speed, s)]) for s in st) / N for sy in sysx}
        r = sorted(sysx, key=lambda s: -sc[s])
        print(f"{speed}x {len(sysx)} systems, {N} words; best single {r[0]} {100*sc[r[0]]:.1f}")
        ev = lambda cs: 100 * (1 - sum(errors(d[(cs[0], speed, s)][0], rover([d[(c, speed, s)][1] for c in cs]))
                                       for s in st) / N)
        for n in sorted({3, 5, 9, 13, len(r)}):
            if n <= len(r):
                print(f"  ROVER top{n:<3d} {ev(r[:n]):.1f}")
        print(f"  ROVER all, fixed random order: {ev(random.Random(0).sample(r, len(r))):.1f}", flush=True)


if __name__ == "__main__":
    main(sys.argv[1:]) if len(sys.argv) > 1 else main_diag6()
