"""Turn audiobooks into training material: audio plus a word-timed transcript made at 1x by a large model.

    .venv/bin/python prep_books.py --books data/books --out data/bookprep [--hours 3]

For each book, `--hours` of audio taken as 10-minute stretches spread through it (skipping the first and last few
minutes, which are credits) is decoded to 16 kHz mono, transcribed by faster-whisper large-v3-turbo with word
timestamps, and saved as ID.npy (int16) and ID.json ({"stretches": [[start_s, [[word, start, end], ...]], ...]}).
The audiobook has no exact text, so this transcript is the target: at 1x the large model gets ~97% of words right
on clean narration, which is what the sped-up model is taught to match.
"""
import argparse
import glob
import json
import os
import time

import ctypes
import site

import av
import numpy as np

# faster-whisper's engine is built for CUDA 12, while torch here uses CUDA 13: load the CUDA 12 libraries (pip
# packages nvidia-cublas-cu12, nvidia-cudnn-cu12) by full path first, so its dlopen finds them already loaded.
for _lib in ["cublas/lib/libcublasLt.so.12", "cublas/lib/libcublas.so.12", "cudnn/lib/libcudnn.so.9"]:
    for _root in site.getsitepackages():
        if os.path.exists(os.path.join(_root, "nvidia", _lib)):
            ctypes.CDLL(os.path.join(_root, "nvidia", _lib), mode=ctypes.RTLD_GLOBAL)
            break

from faster_whisper import WhisperModel  # noqa: E402

RATE = 16000
STRETCH = 600  # seconds


def decode_stretch(path, start, seconds):
    """16 kHz mono float32 from `start` for `seconds` (seeks, so a 20 h book is not decoded whole)."""
    with av.open(path) as container:
        stream = container.streams.audio[0]
        container.seek(int(start / stream.time_base), stream=stream)
        resampler = av.AudioResampler(format="flt", layout="mono", rate=RATE)
        pieces, have, first = [], 0, None
        for frame in container.decode(stream):
            if first is None:
                first = float(frame.pts * stream.time_base)
            for out in resampler.resample(frame):
                pieces.append(out.to_ndarray().reshape(-1))
                have += pieces[-1].size
            if have >= (seconds + (start - (first or start)) + 1) * RATE:
                break
    audio = np.concatenate(pieces)
    skip = max(0, int((start - first) * RATE))  # the seek lands on the packet before `start`
    return audio[skip: skip + int(seconds * RATE)]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--books", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--hours", type=float, default=3)
    args = parser.parse_args()
    os.makedirs(args.out, exist_ok=True)
    # books.json: whole books copied from the phone's book server; pieces.json: books it uploaded in pieces.
    listing = {}
    for name in ("pieces.json", "books.json"):
        if os.path.exists(os.path.join(args.books, name)):
            listing.update({b["id"]: b for b in json.load(open(os.path.join(args.books, name)))})
    model = WhisperModel("mobiuslabsgmbh/faster-whisper-large-v3-turbo", device="cuda", compute_type="float16")

    for book_id, book in listing.items():
        done = os.path.join(args.out, book_id + ".json")
        if os.path.exists(done):
            continue
        whole = os.path.join(args.books, book_id + ".m4b")
        count = int(args.hours * 3600 / STRETCH)
        if book.get("pieces"):
            # Uploaded by the phone as 30-minute pieces (folder ID/NNN-of-MMM.m4a): the middle 10 minutes of evenly
            # spread pieces, leaving out the first (credits) and the last (short).
            total = book["pieces"]
            usable = list(range(1, total - 1)) or [0]
            chosen = sorted({usable[int(i)] for i in np.linspace(0, len(usable) - 1, min(count, len(usable)))})
            plan = [(os.path.join(args.books, book_id, f"{n:03d}-of-{total:03d}.m4a"), 600, n * 1800 + 600) for n in chosen]
        elif os.path.exists(whole) and os.path.getsize(whole) == book.get("bytes"):
            length = book["hours"] * 3600
            count = max(1, min(count, int((length - 600) / STRETCH)))
            plan = [(whole, s, s) for s in np.linspace(300, length - 300 - STRETCH, count).astype(int).tolist()]
        else:
            continue  # still downloading
        if not all(os.path.exists(p) for p, _, _ in plan):
            continue
        started = time.time()
        audio_parts, stretches, offset = [], [], 0
        for path, at, start in plan:
            audio = decode_stretch(path, at, STRETCH)
            segments, _ = model.transcribe(audio, language="en", word_timestamps=True, vad_filter=True,
                                           condition_on_previous_text=False, beam_size=5)
            words = [[w.word.strip(), round(w.start + offset / RATE, 2), round(w.end + offset / RATE, 2)]
                     for s in segments for w in s.words if w.word.strip()]
            stretches.append([start, words])
            audio_parts.append((np.clip(audio, -1, 1) * 32767).astype(np.int16))
            offset += audio.size
        np.save(os.path.join(args.out, book_id + ".npy"), np.concatenate(audio_parts))
        with open(done, "w") as f:
            json.dump({"id": book_id, "title": book["title"], "author": book["author"], "stretches": stretches}, f)
        words = sum(len(w) for _, w in stretches)
        print(f"{book_id} {book['title'][:40]}: {len(plan) * STRETCH / 3600:.1f} h, {words} words, "
              f"{(time.time() - started) / 60:.1f} min", flush=True)


if __name__ == "__main__":
    main()
