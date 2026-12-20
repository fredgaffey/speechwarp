"""Pack parler-tts/mls_eng parquet shards into memory-mappable files, so training can use 100 shards (48 GB of audio)
on a 32 GB machine: the audio stays on disk and the page cache, shared by every data-loader worker.

    .venv/bin/python pack_mls.py data/mls/data data/mls-extra/data --out data/mls-packed

Per shard NAME.parquet it writes NAME.bin (the audio files' bytes, back to back) and NAME.idx.json
([[offset, length, transcript, speaker_id, book_id, original_path, begin_time], ...]). Test and dev shards are
packed too, under their own names, and train.load_mls picks shards by name exactly as before.
Skips shards already packed, so it can be rerun as downloads finish. --delete-from removes packed downloads.
"""
import argparse
import glob
import json
import os

import pyarrow.parquet as pq


def pack(path, out):
    name = os.path.basename(path)[: -len(".parquet")]
    index_path = os.path.join(out, name + ".idx.json")
    if os.path.exists(index_path):
        return False
    index, offset = [], 0
    with open(os.path.join(out, name + ".bin.part"), "wb") as f:
        table = pq.ParquetFile(path)
        for group in range(table.num_row_groups):
            rows = table.read_row_group(group, columns=["audio", "transcript", "speaker_id", "book_id", "original_path",
                                                        "begin_time"]).to_pylist()
            for row in rows:
                data = row["audio"]["bytes"]
                f.write(data)
                index.append([offset, len(data), row["transcript"], row["speaker_id"], row["book_id"],
                              row["original_path"], row["begin_time"]])
                offset += len(data)
    os.replace(os.path.join(out, name + ".bin.part"), os.path.join(out, name + ".bin"))
    with open(index_path + ".part", "w") as f:
        json.dump(index, f)
    os.replace(index_path + ".part", index_path)  # index last: a shard counts as packed when its index exists
    return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("folders", nargs="+")
    parser.add_argument("--out", required=True)
    parser.add_argument("--delete-from", help="delete each parquet shard from this folder once it is packed (saves disk)")
    args = parser.parse_args()
    os.makedirs(args.out, exist_ok=True)
    paths = sorted(p for folder in args.folders for p in glob.glob(os.path.join(folder, "*.parquet")))
    for n, path in enumerate(paths, 1):
        if pack(path, args.out):
            print(f"{n}/{len(paths)} {os.path.basename(path)}", flush=True)
        if args.delete_from and os.path.samefile(os.path.dirname(path), args.delete_from):
            os.remove(path)  # pack() returned only after the index was written, so the packed copy is complete


if __name__ == "__main__":
    main()
