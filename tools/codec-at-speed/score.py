"""How much each storage format loses when a book is played fast, judged by Whisper.

    .venv/bin/python score.py CLIP.wav [--speeds 1,2,4,6,8,12] [--model mlx-community/whisper-large-v3-turbo]

CLIP.wav is a minute of a book as the phone decodes it (phone test "clip", downloaded with sw get). Each format is
made with Apple's encoder (afconvert, the same encoder the iPhone uses), decoded, sped up with the Libation app's own
time-stretcher (stretch/), and transcribed. Every transcript is scored against Whisper's transcript of the original at
1x: the share of words it gets right (1 - word error rate). The original's own row shows how well Whisper copes with
the speed alone; a format's loss is how far its row falls below that.
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import time

import jiwer
import numpy as np
import mlx_whisper

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("DOTNET_ROOT", os.path.expanduser("~/.dotnet"))
STRETCH = os.path.join(HERE, "stretch", "bin", "Release", "net10.0", "stretch")

FORMATS = [  # (name, afconvert codec, bit rate); None is the original
    ("original", None, None),
    ("AAC 96k", "aac", 96000),
    ("AAC 64k", "aac", 64000),
    ("AAC 48k", "aac", 48000),
    ("AAC 32k", "aac", 32000),
    ("HE-AAC 32k", "aach", 32000),
    ("HE-AAC 24k", "aach", 24000),
    ("HE-AAC 16k", "aach", 16000),
]


def run(*args):
    subprocess.run(args, check=True, capture_output=True)


def encode_decode(clip, codec, bitrate, work):
    """The clip after a round trip through the format, as 16-bit mono WAV."""
    encoded = os.path.join(work, f"{codec}-{bitrate}.m4a")
    decoded = os.path.join(work, f"{codec}-{bitrate}.wav")
    run("afconvert", "-f", "m4af", "-d", codec, "-b", str(bitrate), "-c", "1", clip, encoded)
    run("afconvert", "-f", "WAVE", "-d", "LEI16", "-c", "1", encoded, decoded)
    return decoded, os.path.getsize(encoded)


def load_16k(path):
    """Mono 16 kHz float samples, made by afconvert (Homebrew's ffmpeg, Whisper's own loader, is not needed)."""
    out = path + ".16k.wav"
    run("afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1", path, out)
    data = open(out, "rb").read()
    at = 12
    while data[at:at + 4] != b"data":
        at += 8 + int.from_bytes(data[at + 4:at + 8], "little")
    length = int.from_bytes(data[at + 4:at + 8], "little")
    os.remove(out)
    return np.frombuffer(data[at + 8:at + 8 + length], dtype="<i2").astype(np.float32) / 32768


def transcribe(path, model):
    result = mlx_whisper.transcribe(load_16k(path), path_or_hf_repo=model, language="en", condition_on_previous_text=False)
    return result["text"].strip()


def score(reference, heard):
    normalize = jiwer.Compose([jiwer.ToLowerCase(), jiwer.RemovePunctuation(), jiwer.RemoveMultipleSpaces(),
                               jiwer.Strip(), jiwer.ReduceToListOfListOfWords()])
    error = jiwer.wer(reference, heard, reference_transform=normalize, hypothesis_transform=normalize)
    return max(0.0, 1 - error)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("clip")
    parser.add_argument("--speeds", default="1,2,3,4,6,8,12")
    parser.add_argument("--model", default="mlx-community/whisper-large-v3-turbo")
    parser.add_argument("--out", help="write every transcript and score as JSON here")
    args = parser.parse_args()
    speeds = [float(s) for s in args.speeds.split(",")]

    work = tempfile.mkdtemp(prefix="codec-at-speed-")
    clip = os.path.join(work, "original.wav")
    run("afconvert", "-f", "WAVE", "-d", "LEI16", "-c", "1", args.clip, clip)
    seconds = os.path.getsize(clip) / 2 / int(subprocess.run(["afinfo", clip], capture_output=True, text=True)
                                                .stdout.split("Hz")[0].split()[-1])

    started = time.time()
    reference = transcribe(clip, args.model)
    print(f"Reference ({seconds:.0f} s at 1x): {len(reference.split())} words\n")

    results = []
    header = f"{'format':<12}{'MB/hour':>9}" + "".join(f"{f'{s:g}x':>7}" for s in speeds)
    print(header)
    print("-" * len(header))
    for name, codec, bitrate in FORMATS:
        if codec is None:
            source, size = clip, None
        else:
            try:
                source, size = encode_decode(clip, codec, bitrate, work)
            except subprocess.CalledProcessError:
                print(f"{name:<12}  not possible at this sample rate")
                continue
        row = {"format": name, "mb_per_hour": None if size is None else size / seconds * 3600 / 1e6, "speeds": {}}
        stretched = []
        for speed in speeds:
            out = os.path.join(work, f"{name.replace(' ', '_')}-{speed:g}x.wav")
            stretched += [out, f"{speed:g}"]
        run(STRETCH, source, *stretched)
        cells = []
        for speed in speeds:
            out = os.path.join(work, f"{name.replace(' ', '_')}-{speed:g}x.wav")
            heard = transcribe(out, args.model)
            right = score(reference, heard)
            row["speeds"][f"{speed:g}"] = {"words_right": right, "text": heard}
            cells.append(f"{right:7.0%}")
        results.append(row)
        size_text = "" if row["mb_per_hour"] is None else f"{row['mb_per_hour']:.1f}"
        print(f"{name:<12}{size_text:>9}" + "".join(cells), flush=True)

    print(f"\nWords right vs the original at 1x, by Whisper ({args.model.split('/')[-1]}); {time.time() - started:.0f} s.")
    if args.out:
        with open(args.out, "w") as f:
            json.dump({"clip": args.clip, "reference": reference, "results": results}, f, indent=1)


if __name__ == "__main__":
    sys.exit(main())
