"""CPU half of book preparation (runs on deb): cut each book's sample to 16 kHz audio for transcription elsewhere.

    .venv/bin/python cut_books.py --books data/books --out data/bookcut --prepared data/bookprep [--hours 3]

Same stretches as prep_books.py (10-minute stretches spread through the book), written as ID.npy (int16) plus
ID.plan.json (where each stretch starts in the book, and its length in samples). mac_prep.py transcribes them on
the Mac's GPU and writes ID.json beside the audio in data/bookprep, which is what train.py reads.
"""
import argparse
import json
import os

import numpy as np

from prep_books import RATE, STRETCH, decode_stretch


def plan(book_id, book, books_dir, hours):
    count = int(hours * 3600 / STRETCH)
    whole = os.path.join(books_dir, book_id + ".m4b")
    if book.get("pieces"):
        total = book["pieces"]
        usable = list(range(1, total - 1)) or [0]
        chosen = sorted({usable[int(i)] for i in np.linspace(0, len(usable) - 1, min(count, len(usable)))})
        return [(os.path.join(books_dir, book_id, f"{n:03d}-of-{total:03d}.m4a"), 600, n * 1800 + 600) for n in chosen]
    if os.path.exists(whole) and os.path.getsize(whole) == book.get("bytes"):
        length = book["hours"] * 3600
        count = max(1, min(count, int((length - 600) / STRETCH)))
        return [(whole, s, s) for s in np.linspace(300, length - 300 - STRETCH, count).astype(int).tolist()]
    return None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--books", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--prepared", required=True)
    parser.add_argument("--hours", type=float, default=3)
    args = parser.parse_args()
    os.makedirs(args.out, exist_ok=True)
    listing = {}
    for name in ("pieces.json", "books.json"):
        if os.path.exists(os.path.join(args.books, name)):
            listing.update({b["id"]: b for b in json.load(open(os.path.join(args.books, name)))})
    for book_id, book in listing.items():
        if os.path.exists(os.path.join(args.prepared, book_id + ".json")) or os.path.exists(os.path.join(args.out, book_id + ".plan.json")):
            continue
        stretches = plan(book_id, book, args.books, args.hours)
        if not stretches or not all(os.path.exists(p) for p, _, _ in stretches):
            continue
        parts = [decode_stretch(path, at, STRETCH) for path, at, _ in stretches]
        np.save(os.path.join(args.out, book_id + ".npy"), np.concatenate([(np.clip(p, -1, 1) * 32767).astype(np.int16) for p in parts]))
        with open(os.path.join(args.out, book_id + ".plan.json"), "w") as f:
            json.dump({"id": book_id, "title": book.get("title"), "author": book.get("author"),
                       "starts": [s for _, _, s in stretches], "lengths": [len(p) for p in parts]}, f)
        print(f"cut {book_id} {str(book.get('title'))[:40]}: {len(parts)} stretches", flush=True)


if __name__ == "__main__":
    main()
