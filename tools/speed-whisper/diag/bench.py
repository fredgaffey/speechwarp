"""Throughput benchmark: compute per hour of ORIGINAL speech, split into speed-up (CPU), features (CPU), encoder and
decoder (GPU), for stock Whisper at 1x and the speed models at each speed. Validation audio, same stretches as
diagnose.py.

    cd ~/speedwhisper && .venv/bin/python /path/bench.py --out results/bench.jsonl

Each config: model, speed, zoom reference (or none), beams, snap. Pieces are cut as diagnose.py cuts them. Every
piece is padded to Whisper's 30 s input (3000 frames), so the encoder costs the same per piece whatever it holds:
the encoder bill falls only by fitting more original speech into each piece. The decoder writes one token per
word piece whatever the speed, so its bill per hour of speech does not fall with speed.
GPU parts are timed with cuda synchronize; a warm-up batch runs first and is not counted.
"""
import argparse

import jiwer
import json
import os
import sys
import time

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import numpy as np
import torch
from transformers import WhisperForConditionalGeneration, WhisperProcessor

import paper_eval
import train
from diagnose import snap_cut

CONFIGS = [  # name, model, speed, zoom reference ("" = none), beams, snap
    ("stock-small 1x", "openai/whisper-small", 1, "", 1, False),
    ("z25 1x", "runs/grid-z25/latest", 1, "2.5", 1, False),
    ("z25 4x", "runs/grid-z25/latest", 4, "2.5", 1, False),
    ("z25 8x", "runs/grid-z25/latest", 8, "2.5", 1, False),
    ("z25 12x", "runs/grid-z25/latest", 12, "2.5", 1, False),
    ("z25 12x beam5+snap ref2.25", "runs/grid-z25/latest", 12, "2.25", 5, True),
]


def sync():
    if torch.cuda.is_available():
        torch.cuda.synchronize()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="results/bench.jsonl")
    ap.add_argument("--chapters", type=int, default=20)
    ap.add_argument("--config", action="append", default=[],
                    help='"name|model path|speed|zoom ref or spec (cont:...)|beams|snap(0/1)", repeatable; replaces CONFIGS')
    ap.add_argument("--decode", default="eager", choices=["eager", "static", "compile", "fast", "graph", "compact"],
                    help="eager: dynamic KV cache (the default so far); static: preallocated cache, no compile; "
                         "compile: static cache + transformers' auto torch.compile (CUDA graphs) of the decoder step; "
                         "fast: fastdec.py's minimal greedy loop (same tokens, no generate()); graph: fast + one CUDA graph per step; compact: fast, dropping finished rows and reading only the filled self cache")
    args = ap.parse_args()
    custom = args.decode in ("fast", "graph", "compact")
    gen_extra = {} if args.decode == "eager" or custom else dict(cache_implementation="static", disable_compile=args.decode == "static")
    configs = [(n, m, float(sp), r, int(b), sn == "1") for n, m, sp, r, b, sn in (c.split("|") for c in args.config)] \
        or CONFIGS
    device = "cuda" if torch.cuda.is_available() else "cpu"
    dtype = torch.float16 if device == "cuda" else torch.float32
    items = paper_eval.stretches(paper_eval.load_set("librispeech-validation"), args.chapters, 0)
    hours = sum(len(a) for a, _, _ in items) / train.RATE / 3600
    print(f"{len(items)} stretches, {hours * 60:.1f} min of original speech; {torch.cuda.get_device_name(0)}", flush=True)
    loaded = {}
    for name, path, speed, ref, beams, snap in configs:
        if path not in loaded:
            for _, m_old in loaded.values():
                m_old._fastdec = None
            model = m_old = None
            loaded.clear(); torch.cuda.empty_cache()
            loaded[path] = (WhisperProcessor.from_pretrained(path),
                            WhisperForConditionalGeneration.from_pretrained(path, torch_dtype=dtype).to(device).eval())
        proc, model = loaded[path]
        if custom:
            assert beams == 1, "fastdec is greedy only"
            if getattr(model, "_fastdec", None) is None:
                from fastdec import FastDecoder
                model._fastdec = FastDecoder(model, batch=32, graphs=args.decode == "graph", compact=args.decode == "compact")
        t0 = time.perf_counter()
        fast = [paper_eval.speed_up(a, speed, "nonlinear") if speed != 1 else a for a, _, _ in items]
        t_speedup = time.perf_counter() - t0
        train.ZOOM_AT = train.parse_zoom(ref if str(ref).startswith("cont:") else f"cont:{ref}:400" if ref else "")
        train._extractors.clear()
        zoomed = bool(ref) and train.zoom_for(speed)[0] != 1
        piece = min(100.0 / speed, train.max_seconds(speed)) if zoomed else min(100.0 / speed, 28.0)
        step = int(piece * train.RATE)
        cuts = [(n, c) for n, a in enumerate(fast)
                for c in (snap_cut(a, step) if snap else [a[i:i + step] for i in range(0, len(a), step)])]
        order = sorted(range(len(cuts)), key=lambda i: len(cuts[i][1]))   # length-sorted batches; texts put back after
        texts = [None] * len(cuts)
        batch = 32 if beams == 1 else 8
        t_feat = t_enc = t_gen = 0.0
        tokens = 0
        for warm in (True, False):
            groups = [order[:batch]] if warm else [order[b:b + batch] for b in range(0, len(order), batch)]
            for gi in groups:
                real = len(gi)
                gi = gi + [gi[-1]] * (batch - real)   # always full batches: a compiled step sees one shape
                g = [cuts[i][1] for i in gi]
                t0 = time.perf_counter()
                feats = train.features_for(g, speed, proc, tensors="pt").to(device, dtype)
                sync(); t1 = time.perf_counter()
                with torch.no_grad():
                    model.model.encoder(feats)
                sync(); t2 = time.perf_counter()
                with torch.no_grad():
                    if custom:
                        ids = model._fastdec(feats, max_new_tokens=440)
                    else:
                        ids = model.generate(feats, language="en", task="transcribe", max_new_tokens=440,
                                             num_beams=beams, **gen_extra)
                sync(); t3 = time.perf_counter()
                if not warm:
                    t_feat += t1 - t0; t_enc += t2 - t1; t_gen += t3 - t2
                    ids = ids[:real]
                    tokens += int((ids != proc.tokenizer.pad_token_id).sum())
                    for i, t in zip(gi, proc.batch_decode(ids, skip_special_tokens=True)):
                        texts[i] = t
        t_dec = max(0.0, t_gen - t_enc)
        gpu = t_gen
        hyps = [paper_eval.NORMALIZE(" ".join(t for (n, _), t in zip(cuts, texts) if n == k)) or "x"
                for k in range(len(items))]
        m = jiwer.process_words([paper_eval.NORMALIZE(r) for _, r, _ in items], hyps)
        wr = 1 - (m.substitutions + m.deletions + m.insertions) / (m.hits + m.substitutions + m.deletions)
        row = dict(config=name, decode=args.decode, words_right=round(wr, 4), model=path, speed=speed, zoom_ref=ref or None, beams=beams, snap=snap,
                   piece_fast_s=round(piece, 2), piece_original_s=round(piece * speed, 1), pieces=len(cuts),
                   pieces_per_hour=round(len(cuts) / hours, 1), tokens_per_hour=round(tokens / hours),
                   per_hour_s={k: round(v / hours, 1) for k, v in
                               dict(speedup_cpu=t_speedup, features_cpu=t_feat, encoder_gpu=t_enc, decoder_gpu=t_dec,
                                    gpu_total=gpu, all=t_speedup + t_feat + gpu).items()},
                   realtime_x_gpu=round(hours * 3600 / gpu, 1), device=torch.cuda.get_device_name(0))
        print(json.dumps(row), flush=True)
        with open(args.out, "a") as f:
            f.write(json.dumps(row) + "\n")


if __name__ == "__main__":
    main()
