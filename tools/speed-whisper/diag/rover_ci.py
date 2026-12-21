"""Bootstrap CI (over stretches) for ROVER over all systems in a fixed random order vs the best single system.
    python3 rover_ci.py TAG=texts.jsonl ...   (12x only)"""
import random, sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import numpy as np
from rover import load, errors, rover
d = {}
for a in sys.argv[1:]:
    t, p = a.split("=", 1); d.update(load(p, t))
speed = 12.0
sysx = sorted({k[0] for k in d if k[1] == speed})
st = sorted({k[2] for k in d if k[1] == speed})
words = np.array([len(d[(sysx[0], speed, s)][0]) for s in st])
per = {sy: np.array([errors(*d[(sy, speed, s)]) for s in st]) for sy in sysx}
best = min(sysx, key=lambda s: per[s].sum())
order = random.Random(0).sample(sorted(sysx, key=lambda s: per[s].sum()), len(sysx))
rv = np.array([errors(d[(order[0], speed, s)][0], rover([d[(c, speed, s)][1] for c in order])) for s in st])
rng = np.random.default_rng(0)
pick = rng.integers(0, len(st), (5000, len(st)))
def ci(e):
    b = 1 - e[pick].sum(1) / words[pick].sum(1)
    return 100 * (1 - e.sum() / words.sum()), 100 * np.percentile(b, 2.5), 100 * np.percentile(b, 97.5)
print("best single %s: %.1f (%.1f-%.1f)" % ((best,) + ci(per[best])))
print("ROVER all: %.1f (%.1f-%.1f)" % ci(rv))
g = (per[best] - rv)[pick].sum(1) / words[pick].sum(1)
print("gain: %.1f points (%.1f-%.1f); P(ROVER >= 90) = %.2f" % (100 * (per[best] - rv).sum() / words.sum(),
      100 * np.percentile(g, 2.5), 100 * np.percentile(g, 97.5), np.mean(1 - rv[pick].sum(1) / words[pick].sum(1) >= 0.9)))
