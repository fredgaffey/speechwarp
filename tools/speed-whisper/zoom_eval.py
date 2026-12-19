"""Does slicing the spectrogram finer rescue very fast speech?

    .venv/bin/python zoom_eval.py --model runs/small/latest --data data/librispeech/all [--speeds 4,6,8,10,12] [--zooms 1,2,3]

Whisper's features are 10 ms frames (25 ms windows) and its encoder steps every 20 ms: at 12x, speech sounds come
every ~7 ms, finer than the encoder can follow. "Zoom" k computes the same log-mel features with hop and window k
times shorter (and a 30/k s input), so k x faster speech fills the encoder like speech k times slower. No resampling,
no pitch change; the model is unchanged. Scored on LibriSpeech validation passages, as in training.
"""
import argparse
import os
import random

import torch
from transformers import WhisperFeatureExtractor, WhisperForConditionalGeneration, WhisperProcessor

import time

import numpy as np

import paper_eval
import train


def slow_wsola(audio, k):
    """WSOLA slow-down by k in stages of at most 2x (audiotsm is exact there)."""
    import audiotsm
    import audiotsm.io.array as tsm_io
    stages = int(np.ceil(np.log(k) / np.log(2)))
    for _ in range(stages):
        reader, writer = tsm_io.ArrayReader(audio[np.newaxis]), tsm_io.ArrayWriter(1)
        audiotsm.wsola(1, speed=k ** (-1 / stages)).run(reader, writer)
        audio = writer.data[0].astype(np.float32)
    return audio


def extractor(zoom, window=None):
    """Hop 10/zoom ms over a 30/zoom s input (3000 frames, as Whisper expects); window in samples (default 400/zoom)."""
    if zoom == 1 and window is None:
        return None
    return WhisperFeatureExtractor(feature_size=80, sampling_rate=train.RATE, hop_length=160 // zoom,
                                   n_fft=window or 400 // zoom, chunk_length=30 // zoom)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", required=True)
    parser.add_argument("--data", required=True)
    parser.add_argument("--speeds", default="4,6,8,10,12")
    parser.add_argument("--zooms", default="1,2,3")
    parser.add_argument("--per-speed", type=int, default=24)
    parser.add_argument("--device", default="cuda" if torch.cuda.is_available() else "mps")
    args = parser.parse_args()
    processor = WhisperProcessor.from_pretrained(args.model)
    model = WhisperForConditionalGeneration.from_pretrained(args.model).to(args.device).eval()
    chapters = train.load_chapters(os.path.join(args.data, "validation.clean"))
    # Every zoom must hear the same passages, and zoom 3 holds 10 s: passages of at most 9 s for all.
    train.MAX_SECONDS = 9.0
    for speed in [float(s) for s in args.speeds.split(",")]:
        rng = random.Random(1)
        examples = [train.make_example(rng.choice(chapters), speed, rng) for _ in range(args.per_speed)]
        cells = []
        for setting in args.zooms.split(","):
            started = time.time()
            fitted = examples
            if setting.startswith("slow"):
                # The alternative to zoom: time-stretch the fast audio k times slower before recognising it
                # ("slow3-wsola", "slow3-phasevocoder"), then normal features. Costs k times more audio.
                k, method = setting[4:].split("-")
                fitted = [(paper_eval.speed_up(a, 1 / float(k), method) if method != "wsola" else slow_wsola(a, float(k)), t)
                          for a, t in examples]
                fx = processor.feature_extractor
            else:
                zoom, _, window = setting.partition("/")   # "3/200": zoom 3 with a 200-sample (12.5 ms) window
                zoom, window = int(zoom), int(window) if window else None
                fx = extractor(zoom, window) or processor.feature_extractor
            heard = []
            for i in range(0, len(fitted), 8):
                part = fitted[i:i + 8]
                features = fx([a for a, _ in part], sampling_rate=train.RATE, return_tensors="pt").input_features
                if features.shape[-1] != 3000:
                    features = torch.nn.functional.pad(features, (0, 3000 - features.shape[-1]))[..., :3000]
                with torch.no_grad(), torch.autocast("cuda", dtype=torch.bfloat16, enabled=args.device == "cuda"):
                    ids = model.generate(features.to(args.device), language="en", task="transcribe", max_new_tokens=440)
                heard += processor.batch_decode(ids, skip_special_tokens=True)
            import jiwer
            error = jiwer.wer([train.normalize(t) for _, t in fitted], [train.normalize(h) or "x" for h in heard])
            cells.append(f"{setting}: {max(0, 1 - error):5.1%} ({time.time() - started:.0f}s)")
        print(f"{speed:g}x   " + "   ".join(cells), flush=True)


if __name__ == "__main__":
    main()
