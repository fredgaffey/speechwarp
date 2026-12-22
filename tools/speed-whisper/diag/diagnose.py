"""Why does the speed model fail at 12x? Inference-only probes on LibriSpeech validation.clean (never test data).

    cd ~/speedwhisper && .venv/bin/python /path/to/diagnose.py --model runs/rc-zoom-big/best --out results/diag.jsonl

Each probe changes one thing about how the same sped-up audio reaches the model and reports words right. The
question behind each:
  base          the normal setup (continuous zoom cont:3.33:400, pieces of 100/speed s, greedy)
  piece50/25    shorter pieces (less text per decoder pass): is the long decoder output the bottleneck?
  beam5         beam search: is greedy decoding throwing away right answers the model ranks second?
  win2x, win0.5 window x2 / x0.5 at the same hop: is the short 400/k window losing frequency detail?
  noref         no zoom (Whisper's own features): how much zoom is doing at inference
  slow-wsola    sped-up audio slowed back to 1x (WSOLA), plain features: is the information still in the audio?
  slow-pv       the same with a phase vocoder
  slow-ref      slowed back only to 3.33x, where the model needs no zoom: audio-domain vs feature-domain zoom
Plus, for "base": error rate by position inside a piece (deciles), decoder loops, per-stretch rate vs error.
"""
import argparse
import json
import os
import re
import sys
import time

sys.path.insert(0, os.getcwd())   # train.py, paper_eval.py and speechwarp live in the working directory

import jiwer
import numpy as np
import torch
from transformers import WhisperForConditionalGeneration, WhisperProcessor

if os.environ.get("SW_TRAIN"):   # e.g. SW_TRAIN=train_grid: a newer trainer module (zoom cap) stands in for train
    import importlib
    sys.modules["train"] = importlib.import_module(os.environ["SW_TRAIN"])
import paper_eval
import train


def slow_down(audio, factor, kind):
    import audiotsm
    import audiotsm.io.array as tsm_io
    stages = int(np.ceil(np.log(factor) / np.log(2)))
    for _ in range(stages):
        reader, writer = tsm_io.ArrayReader(audio[np.newaxis]), tsm_io.ArrayWriter(1)
        getattr(audiotsm, kind)(1, speed=factor ** (-1 / stages)).run(reader, writer)
        audio = writer.data[0].astype(np.float32)
    return audio


def loops(text):
    """Word 3-grams repeated 3+ times in a row (a decoder stuck in a loop)."""
    w = text.split()
    count = 0
    i = 0
    while i + 9 <= len(w):
        if w[i:i + 3] == w[i + 3:i + 6] == w[i + 6:i + 9]:
            count += 1
            i += 9
        else:
            i += 1
    return count


def position_errors(ref, hyp_words, piece_of, piece_len):
    """Per hyp-side position decile within its piece: (errors, words). Deletions are placed at the next hyp word."""
    out = jiwer.process_words(ref, " ".join(hyp_words) or "x")
    err, tot = np.zeros(10), np.zeros(10)

    def decile(h):
        h = min(max(h, 0), len(hyp_words) - 1)
        p = piece_of[h]
        return min(9, int(10 * piece_len[h] / max(1, sum(1 for x in piece_of if x == p))))
    for c in out.alignments[0]:
        if c.type == "equal":
            for h in range(c.hyp_start_idx, c.hyp_end_idx):
                tot[decile(h)] += 1
        elif c.type == "delete":
            d = decile(c.hyp_start_idx)
            err[d] += c.ref_end_idx - c.ref_start_idx
            tot[d] += c.ref_end_idx - c.ref_start_idx
        elif c.type == "substitute":
            for h in range(c.hyp_start_idx, c.hyp_end_idx):
                err[decile(h)] += 1
                tot[decile(h)] += 1
        else:  # insert
            for h in range(c.hyp_start_idx, c.hyp_end_idx):
                err[decile(h)] += 1
    return err, tot


def held(audio, target_len, speed, hold, tension):
    """speechwarp nonlinear with transient hold, requested speed bisected so the output has target_len samples."""
    import speechwarp
    lo, hi = speed * 0.7, speed * 2.5
    best = None
    for _ in range(14):
        mid = (lo + hi) / 2
        out = speechwarp.speed_up(audio, train.RATE, speed=min(mid, 20.0), transient_hold=hold, transient_tension=tension)
        if best is None or abs(len(out) - target_len) < abs(len(best) - target_len):
            best = out
        if abs(len(out) - target_len) <= target_len * 0.003:
            break
        if len(out) > target_len:
            lo = mid
        else:
            hi = mid
    return best


def matched(audio, target_len, speed, **options):
    """speechwarp nonlinear with `options`, requested speed bisected so the output has target_len samples."""
    import speechwarp
    lo, hi = speed * 0.5, speed * 2.0
    best = None
    for _ in range(14):
        mid = (lo + hi) / 2
        out = speechwarp.speed_up(audio, train.RATE, speed=min(mid, 20.0), **options)
        if best is None or abs(len(out) - target_len) < abs(len(best) - target_len):
            best = out
        if abs(len(out) - target_len) <= target_len * 0.003:
            break
        if len(out) > target_len:
            lo = mid
        else:
            hi = mid
    return best


def snap_cut(audio, step, search=0.25, frame=160):
    """Pieces of at most `step` samples, each ending at the quietest 10 ms frame in its last `search` share, so cuts
    fall in gaps between sounds rather than through words."""
    out, start = [], 0
    while len(audio) - start > step:
        lo = start + int(step * (1 - search))
        seg = audio[lo:start + step]
        n = len(seg) // frame
        energy = (seg[: n * frame].reshape(n, frame) ** 2).mean(1)
        end = lo + int(np.argmin(energy)) * frame + frame // 2
        out.append(audio[start:end]); start = end
    out.append(audio[start:])
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="runs/rc-zoom-big/best")
    ap.add_argument("--base", default="openai/whisper-small", help="stock model for the slowed-audio ceiling")
    ap.add_argument("--out", default="results/diag.jsonl")
    ap.add_argument("--speeds", default="12,8")
    ap.add_argument("--chapters", type=int, default=40, help="stretches drawn from validation.clean")
    ap.add_argument("--set", default="librispeech-validation",
                    help="paper_eval set; a test set only for a final, already-chosen setup (e.g. the ROVER voters)")
    ap.add_argument("--probes", default="base,piece50,piece25,beam5,win2x,win0.5,noref,slow-wsola,slow-pv,slow-ref")
    ap.add_argument("--zoom", default="cont:3.33:400")
    ap.add_argument("--texts", help="write every stretch's reference and transcript here (jsonl)")
    args = ap.parse_args()
    device = "cuda" if torch.cuda.is_available() else "cpu"
    dtype = torch.float16 if device == "cuda" else torch.float32
    done = set()
    if os.path.exists(args.out):
        done = {(r["model"], r["probe"], r["speed"]) for r in map(json.loads, open(args.out))}

    items = paper_eval.stretches(paper_eval.load_set(args.set), args.chapters, 0)
    print(f"{len(items)} {args.set} stretches", flush=True)
    models = {}

    def get(path):
        if path not in models:
            models.clear(); torch.cuda.empty_cache()
            models[path] = (WhisperProcessor.from_pretrained(path),
                            WhisperForConditionalGeneration.from_pretrained(path, torch_dtype=dtype).to(device).eval())
        return models[path]

    for speed in [float(s) for s in args.speeds.split(",")]:
        if speed <= 20:
            fast = [paper_eval.speed_up(a, speed, "nonlinear") for a, _, _ in items]
        else:   # speechwarp stops at 20x: two passes of sqrt(speed) each (marked "chained" in the results)
            fast = [paper_eval.speed_up(paper_eval.speed_up(a, speed ** 0.5, "nonlinear"), speed ** 0.5, "nonlinear")
                    for a, _, _ in items]
        measured = sum(len(a) for a, _, _ in items) / max(1, sum(len(f) for f in fast))
        print(f"{speed}x: measured {measured:.2f}x", flush=True)
        refs = [paper_eval.NORMALIZE(r) for _, r, _ in items]
        for probe in args.probes.split(","):
            path = args.base if probe in ("slow-wsola", "slow-pv") else args.model
            if (path, probe, speed) in done:
                continue
            started = time.time()
            proc, model = get(path)
            zoom, feat_speed, piece, beams = args.zoom, speed, 100.0 / speed, 1
            audio = fast
            # A probe is "+"-joined parts, e.g. "zref3+beam5+snap": the first part is the main probe, "beam5" and
            # "snap" (cuts at the quietest 10 ms near each boundary) may be added to any of them.
            parts = probe.split("+")
            snap = "snap" in parts
            probe_core = parts[0]
            long_piece = False
            if "beam5" in parts[1:]:
                beams = 5
            if probe_core.startswith("zref"):
                # "zref4" = continuous zoom with reference 4 (zoom k = speed/4); "zref4long" also lifts the
                # 100/speed piece cap so the piece fills the zoomed input window
                long_piece = probe_core.endswith("long")
                # "zref2cap6.5": reference 2, zoom capped at 6.5 (cont:2:400::6.5; needs SW_TRAIN=train_grid)
                ref_part, _, cap = probe_core[4:].replace('long', '').partition("cap")
                zoom = f"cont:{ref_part}:400" + (f"::{cap}" if cap else "")
            if probe_core.startswith("hold"):
                # "hold2.5t0.5": speechwarp transient hold, tense blocks last >= 2.5 ms, tension threshold 0.5;
                # the requested speed is calibrated per stretch so the output is as long as plain nonlinear's
                ms, _, ten = probe_core[4:].partition("t")
                audio = [held(a, len(f), speed, float(ms) / 1000, float(ten or 0.5)) for (a, _, _), f in zip(items, fast)]
            if probe_core.startswith("pcap"):
                # "pcap0.15": speechwarp pause cap (pauses cut to 0.15 s before speed-up, keep_speed so the speech
                # slows to fill the time saved); requested speed calibrated so the output is as long as plain's
                cap_s = float(probe_core[4:])
                audio = [matched(a, len(f), speed, pause_cap=cap_s, keep_speed=True) for (a, _, _), f in zip(items, fast)]
            if probe_core.startswith("piece"):
                piece = float(probe_core[5:]) / speed
            elif probe_core == "beam5":
                beams = 5
            elif probe_core == "noref":
                zoom = ""
            elif probe_core in ("slow-wsola", "slow-pv"):
                kind = "wsola" if probe == "slow-wsola" else "phasevocoder"
                audio = [slow_down(a, speed, kind) for a in fast]
                zoom, feat_speed, piece = "", 1.0, 28.0
            elif probe_core == "slow-ref":
                ref_speed = 3.33
                audio = [slow_down(a, speed / ref_speed, "wsola") for a in fast]
                feat_speed, piece = ref_speed, 28.0
            train.ZOOM_AT = train.parse_zoom(zoom)
            original_zoom_for = train.zoom_for
            if probe in ("win2x", "win0.5"):
                mult = 2.0 if probe == "win2x" else 0.5

                def zoom_for(s, _o=original_zoom_for, _m=mult):
                    z, w, f = _o(s)
                    if z == 1:
                        return z, w, f
                    w2 = int(round(w * _m))
                    return z, w2, max(f, w2)
                train.zoom_for = zoom_for
            train._extractors.clear()
            piece = (train.max_seconds(feat_speed) if long_piece else min(piece, train.max_seconds(feat_speed))) if zoom else min(piece, 28.0)
            step = int(piece * train.RATE)
            cut = [snap_cut(a, step) if snap else [a[i:i + step] for i in range(0, len(a), step)] for a in audio]
            heard = [[""] * len(c) for c in cut]
            conf = [[None] * len(c) for c in cut]    # per piece: mean token log-prob and [(word, min token log-prob)]
            order = sorted(((n, i) for n, c in enumerate(cut) for i in range(len(c))), key=lambda t: len(cut[t[0]][t[1]]))
            batch = 16 if beams == 1 else 8
            for b in range(0, len(order), batch):
                group = order[b:b + batch]
                feats = train.features_for([cut[n][i] for n, i in group], feat_speed, proc, tensors="pt").to(device, dtype)
                with torch.no_grad():
                    out = model.generate(feats, language="en", task="transcribe", max_new_tokens=440, num_beams=beams,
                                         return_dict_in_generate=True, output_scores=beams == 1)
                ids = out.sequences
                if beams == 1:
                    # log-prob of each chosen token, one step at a time (stacking all steps' vocab scores runs out of
                    # GPU memory on an 8 GB card)
                    start = ids.shape[1] - len(out.scores)
                    lp = torch.stack([torch.log_softmax(sc.float(), -1).gather(1, ids[:, start + t, None])[:, 0]
                                      for t, sc in enumerate(out.scores)], 1).cpu().numpy()
                    gen = ids[:, start:].cpu().numpy()
                    del out
                for k, ((n, i), t) in enumerate(zip(group, proc.batch_decode(ids, skip_special_tokens=True))):
                    heard[n][i] = t
                    if beams == 1:
                        words, toks = [], []
                        for tok, l in zip(gen[k], lp[k]):
                            if tok >= proc.tokenizer.eos_token_id:       # end of text, specials, timestamps
                                continue
                            piece_txt = proc.tokenizer.decode([int(tok)])
                            if piece_txt.startswith(" ") or not words:
                                words.append([piece_txt, float(l)])
                            else:
                                words[-1][0] += piece_txt; words[-1][1] = min(words[-1][1], float(l))
                            toks.append(float(l))
                        words = [[w, round(l, 3)] for raw, l in words for w in paper_eval.NORMALIZE(raw).split()]
                        conf[n][i] = dict(lp=round(float(np.mean(toks)), 4) if toks else 0.0, words=words)
            train.zoom_for = original_zoom_for
            errors, words, loop_count = [], [], 0
            pos_err, pos_tot = np.zeros(10), np.zeros(10)
            per_stretch = []
            for n, ref in enumerate(refs):
                piece_texts = [paper_eval.NORMALIZE(t) for t in heard[n]]
                hyp_words, piece_of, piece_len = [], [], []
                for p, t in enumerate(piece_texts):
                    ws = t.split()
                    hyp_words += ws; piece_of += [p] * len(ws); piece_len += list(range(len(ws)))
                hyp = " ".join(hyp_words) or "x"
                m = jiwer.process_words(ref, hyp)
                e, w = m.substitutions + m.deletions + m.insertions, m.hits + m.substitutions + m.deletions
                errors.append(e); words.append(w)
                loop_count += sum(loops(t) for t in piece_texts)
                if probe == "base" and hyp_words:
                    pe, pt = position_errors(ref, hyp_words, piece_of, piece_len)
                    pos_err += pe; pos_tot += pt
                rate = paper_eval.syllables(items[n][1]) / max(paper_eval.speech_seconds(items[n][0]), 1e-6)
                per_stretch.append((rate, e / max(w, 1), m.deletions / max(w, 1), m.insertions / max(w, 1)))
            row = dict(model=path, probe=probe, speed=speed, measured_speed=round(measured, 2), chained=speed > 20, zoom=zoom or None, piece_seconds=round(piece, 2), beams=beams,
                       words_right=round(1 - sum(errors) / sum(words), 4), words=int(sum(words)), loops=loop_count,
                       seconds=round(time.time() - started, 1))
            arr = np.array(per_stretch)
            row["del_share"] = round(float(arr[:, 2].mean() / max(arr[:, 1].mean(), 1e-9)), 3)
            row["ins_share"] = round(float(arr[:, 3].mean() / max(arr[:, 1].mean(), 1e-9)), 3)
            if probe == "base":
                row["error_by_decile"] = [round(float(x), 3) for x in pos_err / np.maximum(pos_tot, 1)]
                from scipy.stats import spearmanr
                row["rate_vs_error_spearman"] = round(float(spearmanr(arr[:, 0], arr[:, 1]).correlation), 3)
                row["stretch_rate_error"] = [[round(float(r), 2), round(float(x), 3)] for r, x, _, _ in per_stretch]
                row["samples"] = [{"ref": refs[n][:400], "hyp": " ".join(heard[n])[:400]} for n in range(3)]
            if args.texts:
                with open(args.texts, "a") as f:
                    for n, ref in enumerate(refs):
                        f.write(json.dumps(dict(probe=probe, speed=speed, stretch=n, ref=ref,
                                                pieces=[paper_eval.NORMALIZE(t) for t in heard[n]],
                                                conf=conf[n])) + "\n")
            print(json.dumps(row), flush=True)
            with open(args.out, "a") as f:
                f.write(json.dumps(row) + "\n")


if __name__ == "__main__":
    main()
