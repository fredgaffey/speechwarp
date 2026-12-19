"""Final evaluation on public test sets: the only script that touches test data.

    .venv/bin/python paper_eval.py --out results/eval.jsonl \\
        --system small=openai/whisper-small \\
        --system small+zoom=openai/whisper-small@5:2:200,10:3:266 \\
        --system round2=runs/public/best@5:2:200,10:3:266 \\
        [--sets librispeech-test-clean,mls-test] [--speeds 1,1.5,...] [--chapters 40] [--seed 0]

Protocol (fixed before looking at any test result):
- Test sets: LibriSpeech test-clean (data/librispeech/all/test.clean) and MLS English test (data/mls/data/test-*):
  public, speakers disjoint from all training data.
- Per set, `--chapters` speaker-chapters are drawn with a fixed seed; from each, one continuous stretch of
  consecutive utterances of about 2 minutes (at 1x) is taken: long-form audio, as a listener hears a book.
- Each stretch is sped up with speechwarp (nonlinear, the app's method) and cut into consecutive pieces of
  min(28, 100 / speed) seconds -- the same pieces for every system, short enough that no piece needs more words
  than Whisper can write (448 tokens) at any speed. A system with zoom k needs pieces of at most 30/k s; the rule
  above respects that for the zoom settings used (k=2 from 5x, k=3 from 10x).
- Transcripts are joined per stretch and scored against the reference with Whisper's EnglishTextNormalizer
  (as in the Whisper paper). Reported: corpus WER per (set, speed, system) with a 95% bootstrap interval that
  resamples stretches (so speakers, not single words, are the unit of variation).
Each result is one JSON line; existing lines are skipped, so the script can be stopped and resumed.
"""
import argparse
import glob
import json
import os
import random
import time

import jiwer
import numpy as np
import speechwarp
import torch
from transformers import WhisperForConditionalGeneration, WhisperProcessor

import train

SPEEDS = [1, 1.5, 2, 2.5, 3, 3.5, 4, 4.5, 5, 6, 7, 8, 10, 12]
STRETCH_SECONDS = 120


def stretches(chapters, count, seed):
    """`count` stretches of consecutive utterances, ~2 min each, from distinct chapters: [(audio 16 kHz, text)]."""
    rng = random.Random(seed)
    picked = rng.sample(chapters, min(count, len(chapters)))
    out = []
    for chapter in picked:
        start = rng.randrange(max(1, len(chapter) - 10))
        audio, words, seconds = [], [], 0.0
        for audio_bytes, text in chapter[start:]:
            samples = train.decode(audio_bytes)
            audio += [samples, np.zeros(int(0.25 * train.RATE), dtype=np.float32)]
            words.append(text)
            seconds += len(samples) / train.RATE + 0.25
            if seconds >= STRETCH_SECONDS:
                break
        out.append((np.concatenate(audio), " ".join(words)))
    return out


def load_set(name):
    if name == "librispeech-test-clean":
        return train.load_chapters("data/librispeech/all/test.clean")
    if name == "librispeech-test-other":
        return train.load_chapters("data/librispeech/all/test.other")
    if name == "mls-test":
        return train.load_mls(glob.glob("data/mls/data/test-*.parquet"))
    raise SystemExit(f"unknown set {name}")


def bootstrap(errors, words, rounds=2000, seed=0):
    errors, words = np.array(errors), np.array(words)
    rng = np.random.default_rng(seed)
    picks = rng.integers(0, len(errors), (rounds, len(errors)))
    wer = errors[picks].sum(1) / words[picks].sum(1)
    return float(np.percentile(wer, 2.5)), float(np.percentile(wer, 97.5))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--system", action="append", required=True, help="name=model[@zoom spec]")
    parser.add_argument("--sets", default="librispeech-test-clean,mls-test")
    parser.add_argument("--speeds", default=",".join(map(str, SPEEDS)))
    parser.add_argument("--chapters", type=int, default=40)
    parser.add_argument("--seed", type=int, default=0)
    args = parser.parse_args()
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    done = set()
    if os.path.exists(args.out):
        done = {(r["set"], r["system"], r["speed"]) for r in map(json.loads, open(args.out))}
    speeds = [float(s) for s in args.speeds.split(",")]

    data = {name: stretches(load_set(name), args.chapters, args.seed) for name in args.sets.split(",")}
    for name, items in data.items():
        print(f"{name}: {len(items)} stretches, {sum(len(a) for a, _ in items) / train.RATE / 60:.0f} min", flush=True)

    for system in args.system:
        label, _, spec = system.partition("=")
        path, _, zoom = spec.partition("@")
        train.ZOOM_AT = [(0, 1, 400)] + [tuple(float(x) if i == 0 else int(x) for i, x in enumerate(step.split(":")))
                                         for step in zoom.split(",") if step]
        processor = WhisperProcessor.from_pretrained(path)
        model = WhisperForConditionalGeneration.from_pretrained(path, torch_dtype=torch.float16).to("cuda").eval()
        normalize = processor.tokenizer.normalize  # Whisper's EnglishTextNormalizer
        for set_name, items in data.items():
            for speed in speeds:
                if (set_name, label, speed) in done:
                    continue
                piece = min(28.0, 100.0 / speed)
                started = time.time()
                errors, words, generated = [], [], 0
                for audio, reference in items:
                    fast = speechwarp.speed_up(audio, train.RATE, speed=speed) if speed != 1 else audio
                    pieces = [fast[i:i + int(piece * train.RATE)] for i in range(0, len(fast), int(piece * train.RATE))]
                    heard = []
                    for i in range(0, len(pieces), 8):
                        features = train.features_for(pieces[i:i + 8], speed, processor, tensors="pt").to("cuda", torch.float16)
                        with torch.no_grad():
                            ids = model.generate(features, language="en", task="transcribe", max_new_tokens=440)
                        generated += int((ids != processor.tokenizer.pad_token_id).sum())
                        heard += processor.batch_decode(ids, skip_special_tokens=True)
                    ref, hyp = normalize(reference), normalize(" ".join(heard)) or "x"
                    m = jiwer.process_words(ref, hyp)
                    errors.append(m.substitutions + m.deletions + m.insertions)
                    words.append(m.hits + m.substitutions + m.deletions)
                low, high = bootstrap(errors, words, seed=args.seed)
                row = dict(set=set_name, system=label, model=path, zoom=zoom or None, speed=speed,
                           wer=round(sum(errors) / sum(words), 4), wer_low=round(low, 4), wer_high=round(high, 4),
                           words=int(sum(words)), stretches=len(items), piece_seconds=round(piece, 2),
                           gpu_seconds=round(time.time() - started, 1), tokens=generated, seed=args.seed)
                print(json.dumps(row), flush=True)
                with open(args.out, "a") as f:
                    f.write(json.dumps(row) + "\n")
        del model
        torch.cuda.empty_cache()


if __name__ == "__main__":
    main()
