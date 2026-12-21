"""Successive-halving helper: read each grid run's validation curve and predict where it ends up.

    python3 grid_predict.py LOGDIR [--horizon 3000]

For every runs/grid-NAME/log.jsonl copied into LOGDIR as NAME.jsonl: the quick validation words right at 8x and 12x
(and 1x, which must not fall) per eval step. Each fast curve is fitted with a saturating power law
    y(step) = a - b * (step + 100) ** -c,   c in [0.3, 1.5] by grid search, a and b by least squares,
on the evals from step 250 on (step 0 is the starting model, before the representation change is learned). With two
points the fit is underdetermined, so c is held at 0.5 until there are at least 3 points. Prints, per config, the last
values, the predicted value at --horizon, and a rough interval from refitting with each point left out.
"""
import argparse
import glob
import json
import os

import numpy as np


def curve(path, speed):
    pts = []
    for line in open(path):
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get("event") == "eval" and speed in r.get("words_right", {}):
            pts.append((r["step"], r["words_right"][speed]))
    return sorted(dict(pts).items())


def fit(steps, ys, horizon):
    steps, ys = np.asarray(steps, float), np.asarray(ys, float)
    cs = [0.5] if len(steps) < 3 else np.linspace(0.3, 1.5, 25)
    best = None
    for c in cs:
        x = (steps + 100) ** -c
        A = np.c_[np.ones_like(x), -x]
        coef, res, *_ = np.linalg.lstsq(A, ys, rcond=None)
        err = float(np.sum((A @ coef - ys) ** 2))
        if best is None or err < best[0]:
            best = (err, coef, c)
    _, (a, b), c = best
    return float(a - b * (horizon + 100) ** -c)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("logdir")
    ap.add_argument("--horizon", type=int, default=3000)
    args = ap.parse_args()
    rows = []
    for path in sorted(glob.glob(os.path.join(args.logdir, "*.jsonl"))):
        name = os.path.basename(path)[:-6]
        out = {"name": name}
        for sp in ("12", "8"):
            pts = curve(path, sp)
            out[f"start{sp}"] = pts[0][1] if pts and pts[0][0] == 0 else None
            pts = [(s, y) for s, y in pts if s >= 250]
            if not pts:
                continue
            out[f"last{sp}"] = pts[-1][1]
            out[f"step"] = pts[-1][0]
            if len(pts) >= 2:
                s, y = zip(*pts)
                pred = fit(s, y, args.horizon)
                loo = [fit([a for j, a in enumerate(s) if j != i], [b for j, b in enumerate(y) if j != i], args.horizon)
                       for i in range(len(s))] if len(s) >= 3 else [pred]
                out[f"pred{sp}"], out[f"lo{sp}"], out[f"hi{sp}"] = pred, min(loo + [pred]), max(loo + [pred])
        one = curve(path, "1")
        out["last1"] = one[-1][1] if one else None
        rows.append(out)
    rows.sort(key=lambda r: -(r.get("pred12") or r.get("last12") or 0))
    print(f"{'config':10s} {'step':>5s} {'1x':>6s} {'8x now':>7s} {'12x start':>9s} {'12x now':>8s} "
          f"{'12x pred@' + str(args.horizon):>14s} {'8x pred':>8s}")
    f = lambda v: f"{100 * v:.1f}" if v is not None else "-"
    for r in rows:
        rng = f"({f(r.get('lo12'))}-{f(r.get('hi12'))})" if r.get("lo12") is not None and r.get("lo12") != r.get("hi12") else ""
        print(f"{r['name']:10s} {r.get('step', 0):5d} {f(r.get('last1')):>6s} {f(r.get('last8')):>7s} {f(r.get('start12')):>9s} "
              f"{f(r.get('last12')):>8s} {f(r.get('pred12')):>7s} {rng:>12s} {f(r.get('pred8')):>8s}")


if __name__ == "__main__":
    main()
