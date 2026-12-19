"""GPU half of book preparation, on the Mac (Apple silicon, mlx-whisper): transcribe what cut_books.py cut on deb.

    ../codec-at-speed/.venv/bin/python mac_prep.py [--host deb] [--remote speedwhisper/data]

Loops: fetches each ID.npy + ID.plan.json from deb's bookcut/, transcribes every 10-minute stretch with
whisper-large-v3-turbo (the same model prep_books.py uses on deb) with word timestamps, and puts ID.npy then
ID.json into deb's bookprep/ (json last: train.py treats a book as ready when its json exists).
"""
import argparse
import json
import os
import subprocess
import tempfile
import time

import mlx_whisper
import numpy as np

RATE = 16000
MODEL = "mlx-community/whisper-large-v3-turbo"


def ssh(host, command):
    return subprocess.run(["ssh", host, command], capture_output=True, text=True, check=True).stdout


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="deb")
    parser.add_argument("--remote", default="speedwhisper/data")
    args = parser.parse_args()
    work = tempfile.mkdtemp(prefix="mac-prep-")
    idle = 0
    while idle < 120:  # stop after 2 hours with nothing to do
        waiting = ssh(args.host, f"cd {args.remote} && for p in bookcut/*.plan.json; do [ -e \"$p\" ] || continue; "
                                 f"id=$(basename $p .plan.json); [ -e bookprep/$id.json ] || echo $id; done").split()
        if not waiting:
            idle += 1
            time.sleep(60)
            continue
        idle = 0
        book = waiting[0]
        started = time.time()
        subprocess.run(["scp", "-q", f"{args.host}:{args.remote}/bookcut/{book}.npy", f"{args.host}:{args.remote}/bookcut/{book}.plan.json", work], check=True)
        plan = json.load(open(os.path.join(work, book + ".plan.json")))
        audio = np.load(os.path.join(work, book + ".npy")).astype(np.float32) / 32767
        stretches, offset = [], 0
        for start, length in zip(plan["starts"], plan["lengths"]):
            piece = audio[offset: offset + length]
            result = mlx_whisper.transcribe(piece, path_or_hf_repo=MODEL, language="en", word_timestamps=True,
                                            condition_on_previous_text=False, verbose=None)
            words = [[w["word"].strip(), round(w["start"] + offset / RATE, 2), round(w["end"] + offset / RATE, 2)]
                     for s in result["segments"] for w in s.get("words", []) if w["word"].strip()]
            stretches.append([start, words])
            offset += length
        out = os.path.join(work, book + ".json")
        with open(out, "w") as f:
            json.dump({"id": book, "title": plan.get("title"), "author": plan.get("author"), "stretches": stretches,
                       "transcribed_by": f"{MODEL} (mlx, Mac)"}, f)
        ssh(args.host, f"cd {args.remote} && mv bookcut/{book}.npy bookprep/{book}.npy")
        subprocess.run(["scp", "-q", out, f"{args.host}:{args.remote}/bookprep/{book}.json"], check=True)
        ssh(args.host, f"rm -f {args.remote}/bookcut/{book}.plan.json")
        for name in (book + ".npy", book + ".plan.json", book + ".json"):
            os.remove(os.path.join(work, name))
        print(f"{time.strftime('%H:%M:%S')} {book} {str(plan.get('title'))[:40]}: {sum(len(w) for _, w in stretches)} words, "
              f"{(time.time() - started) / 60:.1f} min", flush=True)


if __name__ == "__main__":
    main()
