"""The paper's main table: words right on LibriSpeech test-clean, by model, speed-up method and speed.

    .venv/bin/python paper_grid.py --data data/librispeech/all --models openai/whisper-small,openai/whisper-large-v3-turbo,runs/small/latest --out results/grid.jsonl

Examples are made exactly as in training (consecutive sentences of a chapter, up to 28 s after speeding up) but from
test-clean, which training never saw. The same examples (same seed) are used for every model and method, so the
differences between cells are paired. Each cell gets a 95% bootstrap interval over examples.
"""
import argparse
import json
import os
import random

import jiwer
import numpy as np
import speechwarp
import torch
from transformers import WhisperForConditionalGeneration, WhisperProcessor

from train import RATE, load_chapters, make_example, normalize

SPEEDS = [1, 2, 3, 4, 6, 8, 12]
METHODS = {"nonlinear": 1.0, "even": 0.0}


def make_example_raw(chapter, speed, rng):
    """As train.make_example, but returns the audio before speeding up, so each method speeds the same speech."""
    import train
    saved = train.speechwarp.speed_up
    train.speechwarp.speed_up = lambda audio, rate, speed: audio
    try:
        audio, text = make_example(chapter, speed, rng)
    finally:
        train.speechwarp.speed_up = saved
    return audio, text


def transcribe(model, processor, audios, batch=8):
    heard = []
    for i in range(0, len(audios), batch):
        features = processor.feature_extractor(audios[i:i + batch], sampling_rate=RATE, return_tensors="pt").input_features
        with torch.no_grad(), torch.autocast("cuda", dtype=torch.bfloat16):
            ids = model.generate(features.to("cuda", model.dtype), language="en", task="transcribe", max_new_tokens=440)
        heard += processor.batch_decode(ids, skip_special_tokens=True)
    return heard


def score(pairs, rounds=1000, seed=0):
    """Words right over all pairs, and a 95% bootstrap interval resampling examples."""
    errors, words = [], []
    for text, out in pairs:
        m = jiwer.process_words(normalize(text), normalize(out) or "x")
        errors.append(m.substitutions + m.deletions + m.insertions)
        words.append(m.hits + m.substitutions + m.deletions)
    errors, words = np.array(errors), np.array(words)
    rng = np.random.default_rng(seed)
    picks = rng.integers(0, len(errors), (rounds, len(errors)))
    boot = np.maximum(0, 1 - errors[picks].sum(1) / words[picks].sum(1))
    return max(0.0, 1 - errors.sum() / words.sum()), float(np.percentile(boot, 2.5)), float(np.percentile(boot, 97.5))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", required=True)
    parser.add_argument("--models", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--per-speed", type=int, default=60)
    args = parser.parse_args()
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    done = set()
    if os.path.exists(args.out):
        done = {(r["model"], r["method"], r["speed"]) for r in map(json.loads, open(args.out))}

    chapters = load_chapters(os.path.join(args.data, "test.clean"))
    sets = {}
    rng = random.Random(7)
    for speed in SPEEDS:
        sets[speed] = [make_example_raw(rng.choice(chapters), speed, rng) for _ in range(args.per_speed)]
    print(f"{len(chapters)} test chapters, {args.per_speed} examples per speed", flush=True)

    sped = {}  # (method, speed) -> audios, made once and reused by every model
    for name in args.models.split(","):
        processor = WhisperProcessor.from_pretrained(name)
        model = WhisperForConditionalGeneration.from_pretrained(name, torch_dtype=torch.float16 if "large" in name else torch.float32).to("cuda").eval()
        for method, nonlinear in METHODS.items():
            for speed in SPEEDS:
                if (name, method, speed) in done or (method == "even" and speed == 1):  # 1x is the same either way
                    continue
                if (method, speed) not in sped:
                    sped[(method, speed)] = [audio if speed == 1 else speechwarp.speed_up(audio, RATE, speed=speed, nonlinear=nonlinear)[: 28 * RATE]
                                             for audio, _ in sets[speed]]
                texts = [t for _, t in sets[speed]]
                heard = transcribe(model, processor, sped[(method, speed)])
                right, low, high = score(list(zip(texts, heard)))
                row = dict(model=name, method=method, speed=speed, words_right=round(right, 4), low=round(low, 4), high=round(high, 4),
                           examples=len(texts), words=sum(len(normalize(t).split()) for t in texts),
                           sample=[(t[:120], h[:120]) for t, h in list(zip(texts, heard))[:2]])
                print(json.dumps({k: v for k, v in row.items() if k != "sample"}), flush=True)
                with open(args.out, "a") as f:
                    f.write(json.dumps(row) + "\n")
        del model
        torch.cuda.empty_cache()


if __name__ == "__main__":
    main()
