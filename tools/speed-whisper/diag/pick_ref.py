"""Print the zoom reference with the best greedy 12x words right among the zref probes in a diagnose.py results file."""
import json, sys
best = (-9, "3.33")
for r in map(json.loads, open(sys.argv[1])):
    p = r["probe"]
    if r["speed"] == 12 and p.startswith("zref") and "+" not in p and not p.endswith("long"):
        best = max(best, (r["words_right"], p[4:]))
print(best[1])
