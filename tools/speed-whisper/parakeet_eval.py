"""Off-the-shelf NVIDIA Parakeet on sped-up speech, with and without zoom: the same stretches, speed-ups and scoring
as paper_eval.py, so the numbers compare directly with Whisper's.

Two virtual environments, because parakeet-mlx and the training stack don't share one:
    .venv/bin/python parakeet_eval.py prepare --out results/parakeet      # main venv: stretches -> sped-up WAVs
    .venv-parakeet/bin/python parakeet_eval.py transcribe --out results/parakeet [--zoom cont:3.33]
    .venv/bin/python parakeet_eval.py score --out results/parakeet        # main venv: Whisper normaliser, CIs

Zoom for Parakeet: its 10 ms hop and 25 ms window are divided by k = speed / reference (as Whisper's), keeping the
512-point FFT. Parakeet has no fixed input window, so zoom just yields k times more frames.
"""
import argparse
import json
import os
import sys
import time

import numpy as np

RATE = 16000
SPEEDS = [1, 2, 3, 4, 6, 8, 10, 12]


def prepare(args):
    import soundfile
    import paper_eval
    # The first 40 of paper_eval's 80 (seed 0): exactly the stretches Whisper was scored on at 1-4x.
    items = paper_eval.stretches(paper_eval.load_set("librispeech-test-clean"), 2 * args.stretches, 0)[: args.stretches]
    os.makedirs(args.out, exist_ok=True)
    refs = {}
    for speed in SPEEDS:
        for n, (audio, text, _) in enumerate(items):
            fast = paper_eval.speed_up(audio, speed, "nonlinear")
            soundfile.write(os.path.join(args.out, f"{speed}x-{n:03d}.wav"), fast, RATE, subtype="PCM_16")
            refs[n] = text
    json.dump(refs, open(os.path.join(args.out, "refs.json"), "w"))
    print(f"{len(items)} stretches x {len(SPEEDS)} speeds in {args.out}")


def transcribe(args):
    from parakeet_mlx import from_pretrained
    from parakeet_mlx.audio import get_logmel
    import mlx.core as mx
    import wave

    def read_wav(path):  # parakeet-mlx reads files through ffmpeg; plain PCM WAVs don't need it
        with wave.open(path) as w:
            data = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
        return mx.array(data.astype(np.float32) / 32768)

    model = from_pretrained(args.model)
    config = model.preprocessor_config
    config.dither = 0.0  # no random input noise: repeatable results
    stride, size = config.window_stride, config.window_size
    label = args.model.split("/")[-1] + (f"+zoom{args.zoom}" if args.zoom else "")
    out = open(os.path.join(args.out, "hyps.jsonl"), "a")
    for speed in SPEEDS:
        zoom = max(1.0, speed / float(args.zoom.split(":")[1])) if args.zoom else 1.0
        config.window_stride, config.window_size = stride / zoom, size / zoom
        started = time.time()
        files = sorted(f for f in os.listdir(args.out) if f.startswith(f"{speed}x-") and f.endswith(".wav"))
        for f in files:
            text = model.generate(get_logmel(read_wav(os.path.join(args.out, f)), config))[0].text
            out.write(json.dumps(dict(system=label, speed=speed, stretch=int(f[-7:-4]), hyp=text)) + "\n")
        out.flush()
        print(f"{label} {speed}x: {len(files)} stretches in {time.time() - started:.1f} s", flush=True)


def score(args):
    import jiwer
    import paper_eval
    refs = json.load(open(os.path.join(args.out, "refs.json")))
    cells = {}
    for line in open(os.path.join(args.out, "hyps.jsonl")):
        r = json.loads(line)
        ref, hyp = paper_eval.NORMALIZE(refs[str(r["stretch"])]), paper_eval.NORMALIZE(r["hyp"]) or "x"
        m = jiwer.process_words(ref, hyp)
        cell = cells.setdefault((r["system"], r["speed"]), ([], []))
        cell[0].append(m.substitutions + m.deletions + m.insertions)
        cell[1].append(m.hits + m.substitutions + m.deletions)
    with open(os.path.join(args.out, "scores.jsonl"), "w") as f:
        for (system, speed), (errors, words) in sorted(cells.items()):
            low, high = paper_eval.bootstrap(errors, words, seed=0)
            wer = sum(errors) / sum(words)
            row = dict(set="librispeech-test-clean", system=system, speed=speed, wer=round(wer, 4),
                       wer_low=round(low, 4), wer_high=round(high, 4), stretches=len(words))
            f.write(json.dumps(row) + "\n")
            print(f"{system:<36}{speed:>4}x  {100 * (1 - wer):6.1f}%  ({100 * (1 - high):.1f}-{100 * (1 - low):.1f})")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["prepare", "transcribe", "score"])
    parser.add_argument("--out", default="results/parakeet")
    parser.add_argument("--stretches", type=int, default=40)
    parser.add_argument("--model", default="mlx-community/parakeet-tdt-0.6b-v2")
    parser.add_argument("--zoom", help="cont:REFERENCE, e.g. cont:3.33")
    args = parser.parse_args()
    {"prepare": prepare, "transcribe": transcribe, "score": score}[args.mode](args)
