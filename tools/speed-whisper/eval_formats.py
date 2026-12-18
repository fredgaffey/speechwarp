"""Score storage formats at speed with the speed-trained Whisper.

    .venv/bin/python eval_formats.py --model runs/small/latest --formats formats/ [--speeds 1,2,3,4,6,8,12]

formats/ holds original.wav and one decoded WAV per format (made on the Mac with Apple's encoder, which the iPhone
uses). Each is sped up with speechwarp as in training, cut into pieces Whisper can hear (30 s after speeding up), and
transcribed. Words right are scored against the model's own transcript of the original at 1x.
"""
import argparse
import glob
import os

import jiwer
import numpy as np
import soundfile
import speechwarp
import torch
from scipy.signal import resample_poly
from transformers import WhisperForConditionalGeneration, WhisperProcessor

RATE = 16000
normalize = jiwer.Compose([jiwer.ToLowerCase(), jiwer.RemovePunctuation(), jiwer.RemoveMultipleSpaces(), jiwer.Strip()])


def load(path):
    samples, rate = soundfile.read(path, dtype="float32")
    if samples.ndim > 1:
        samples = samples.mean(axis=1)
    return samples, rate


def transcribe(model, processor, samples, rate, speed):
    fast = speechwarp.speed_up(samples, rate, speed=speed) if speed != 1 else samples
    fast = resample_poly(fast, RATE, rate).astype(np.float32)
    pieces = [fast[i:i + 28 * RATE] for i in range(0, len(fast), 28 * RATE)]
    features = processor.feature_extractor(pieces, sampling_rate=RATE, return_tensors="pt").input_features.to("cuda")
    with torch.no_grad(), torch.autocast("cuda", dtype=torch.bfloat16):
        ids = model.generate(features, language="en", task="transcribe", max_new_tokens=440)
    return " ".join(processor.batch_decode(ids, skip_special_tokens=True))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", required=True)
    parser.add_argument("--formats", required=True)
    parser.add_argument("--speeds", default="1,2,3,4,6,8,12")
    args = parser.parse_args()
    speeds = [float(s) for s in args.speeds.split(",")]
    processor = WhisperProcessor.from_pretrained(args.model)
    model = WhisperForConditionalGeneration.from_pretrained(args.model).to("cuda").eval()

    original, rate = load(os.path.join(args.formats, "original.wav"))
    reference = normalize(transcribe(model, processor, original, rate, 1))
    print(f"Reference: {len(reference.split())} words, {len(original) / rate:.0f} s\n")
    names = ["original"] + sorted(os.path.basename(p)[:-4] for p in glob.glob(os.path.join(args.formats, "*.wav"))
                                  if not p.endswith("original.wav"))
    print(f"{'format':<12}" + "".join(f"{f'{s:g}x':>7}" for s in speeds))
    for name in names:
        samples, rate = load(os.path.join(args.formats, name + ".wav"))
        cells = []
        for speed in speeds:
            heard = normalize(transcribe(model, processor, samples, rate, speed)) or "x"
            cells.append(f"{max(0.0, 1 - jiwer.wer(reference, heard)):7.0%}")
        print(f"{name:<12}" + "".join(cells), flush=True)


if __name__ == "__main__":
    main()
