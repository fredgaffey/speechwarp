"""Which sounds fail at high speed? Word alignment (ana.py), then phoneme alignment inside substituted words, using
CMUdict. Prints per-phoneme and per-manner-class error rates by speed, top confusions, and a logistic regression
predicting whether a word right at 1x is missed at speed from its phonological make-up."""
import json, collections, sys, math
import numpy as np
from ana_lib import align, lev_align
CMU = {}
for line in open(sys.argv[2]):
    w, *ph = line.split('#')[0].split()
    w = w.split('(')[0]
    CMU.setdefault(w, [p.rstrip('012') for p in ph])
STRESS = {}
for line in open(sys.argv[2]):
    w, *ph = line.split('#')[0].split()
    if '(' not in w: STRESS[w] = sum(p.endswith('1') for p in ph)
MANNER = {}
for p in "P B T D K G".split(): MANNER[p] = 'stop'
for p in "F V TH DH S Z SH ZH HH".split(): MANNER[p] = 'fricative'
for p in "CH JH".split(): MANNER[p] = 'affricate'
for p in "M N NG".split(): MANNER[p] = 'nasal'
for p in "L R".split(): MANNER[p] = 'liquid'
for p in "W Y".split(): MANNER[p] = 'glide'
for p in "AA AE AH AO AW AY EH ER EY IH IY OW OY UH UW".split(): MANNER[p] = 'vowel'
VOICED = set("B D G V DH Z ZH JH M N NG L R W Y".split())
rows = [json.loads(l) for l in open(sys.argv[1])]
probe = sys.argv[3] if len(sys.argv) > 3 else 'base'
st = {}
for r in rows:
    if r['probe'] not in (probe, 'base'): continue
    key = (r['probe'], r['speed'], r['stretch'])
    ref = r['ref'].split(); hyp = ' '.join(r['pieces']).split()
    st[key] = (ref, align(ref, hyp))
speeds = sorted({k[1] for k in st if k[0] == probe and k[1] > 1})
nstretch = max(k[2] for k in st) + 1
freq = collections.Counter(w for k, (ref, _) in st.items() if k[1] == 1.0 for w in ref)
print(f"probe {probe}; {nstretch} stretches; dictionary coverage {sum(w in CMU for w in freq)/len(freq):.0%} of word types")
for sp in [1.0] + speeds:
    pk = 'base' if sp == 1.0 else probe
    if (pk, sp, 0) not in st: continue
    ph_err = collections.Counter(); ph_tot = collections.Counter(); conf = collections.Counter()
    for n in range(nstretch):
        if (pk, sp, n) not in st: continue
        ref, a = st[(pk, sp, n)]
        for w, (status, h) in zip(ref, a):
            if w not in CMU: continue
            P = CMU[w]
            for p in P: ph_tot[p] += 1
            if status == 'del':
                for p in P: ph_err[p] += 1
            elif status == 'sub':
                Q = CMU.get(h)
                if Q is None:
                    for p in P: ph_err[p] += 1
                    continue
                for p, q in lev_align(P, Q):
                    if p is not None and p != q:
                        ph_err[p] += 1
                        conf[(p, q or '-')] += 1
    tot = sum(ph_tot.values()); err = sum(ph_err.values())
    print(f"\n== {sp}x phoneme error {err/tot:.1%} of {tot}")
    cls = collections.defaultdict(lambda: [0, 0])
    for p in ph_tot:
        c = MANNER.get(p, '?'); cls[c][0] += ph_err[p]; cls[c][1] += ph_tot[p]
        v = 'voiced' if p in VOICED else ('vowel' if c == 'vowel' else 'voiceless')
        cls['~' + v][0] += ph_err[p]; cls['~' + v][1] += ph_tot[p]
    print("   by class:", "  ".join(f"{c} {e/t:.1%}" for c, (e, t) in sorted(cls.items(), key=lambda x: -x[1][0]/x[1][1])))
    worst = sorted((ph_err[p]/ph_tot[p], p, ph_tot[p]) for p in ph_tot if ph_tot[p] >= 100)[::-1]
    print("   worst phonemes:", " ".join(f"{p}:{r:.0%}" for r, p, _ in worst[:12]))
    print("   best phonemes:", " ".join(f"{p}:{r:.0%}" for r, p, _ in worst[-8:]))
    print("   top confusions:", " ".join(f"{p}>{q}:{c}" for (p, q), c in conf.most_common(18)))

# Logistic regression: words right at 1x; outcome missed at the top speed
sp = speeds[-1]
X, y, names = [], [], ["log_freq", "syllables", "stops", "fricatives", "affricates", "nasals", "liquids",
                       "glides", "voiceless_share", "stressed", "function_word", "proper_like"]
from ana_lib import FUNCTION
for n in range(nstretch):
    if (probe, sp, n) not in st or ('base', 1.0, n) not in st: continue
    ref, a = st[(probe, sp, n)]; _, a1 = st[('base', 1.0, n)]
    for w, x, x1 in zip(ref, a, a1):
        if x1[0] != 'hit' or w not in CMU: continue
        P = CMU[w]; m = collections.Counter(MANNER.get(p) for p in P)
        cons = [p for p in P if MANNER.get(p) != 'vowel']
        X.append([math.log(freq[w]), m["vowel"], m['stop'], m['fricative'], m['affricate'], m['nasal'],
                  m['liquid'], m['glide'], (sum(p not in VOICED for p in cons) / len(cons)) if cons else 0,
                  STRESS.get(w, 0), w in FUNCTION, freq[w] <= 2 and w not in FUNCTION])
        y.append(x[0] != 'hit')
X = np.array(X, float); y = np.array(y, float)
mu, sd = X.mean(0), X.std(0) + 1e-9; Z = np.c_[np.ones(len(X)), (X - mu) / sd]
wt = np.zeros(Z.shape[1])
for _ in range(500):  # Newton-Raphson
    p = 1 / (1 + np.exp(-Z @ wt)); g = Z.T @ (y - p); H = (Z * (p * (1 - p))[:, None]).T @ Z + 1e-3 * np.eye(len(wt))
    wt += np.linalg.solve(H, g)
p = 1 / (1 + np.exp(-Z @ wt)); se = np.sqrt(np.diag(np.linalg.inv((Z * (p * (1 - p))[:, None]).T @ Z)))
order = np.argsort(p); ranks = np.empty(len(p)); ranks[order] = np.arange(len(p))
auc = (ranks[y == 1].mean() - (y.sum() - 1) / 2) / (len(y) - y.sum())
print(f"\n== logistic regression at {sp}x: {int(y.sum())} missed of {len(y)} words right at 1x; AUC {auc:.3f}")
print("   standardized coefficients (log-odds per SD; z):")
for nm, b, s in sorted(zip(names, wt[1:], se[1:]), key=lambda t: -abs(t[1] / t[2])):
    print(f"   {nm:16s} {b:+.3f}  z={b/s:+.1f}")
