"""Fine-tune Whisper to hear speech sped up 1-12x, as the Libation app plays it.

    .venv/bin/python train.py --data data/librispeech/all --out runs/small [--model openai/whisper-small] [--steps 6000]

Training examples are LibriSpeech chapters (read audiobooks with exact transcripts): consecutive sentences joined,
then sped up with speechwarp (nonlinear, as the app does) at a speed drawn fresh for every example, so the model never
hears the same thing twice. A fixed validation set at 1, 2, 3, 4, 6, 8 and 12x is scored before training and at every
checkpoint: words right (1 - word error rate), by speed.
"""
import argparse
import glob
import io
import json
import math
import os
import random
import time
from collections import defaultdict

import jiwer
import numpy as np
import pyarrow.parquet as pq
import soundfile
import speechwarp
import torch
from torch.utils.data import DataLoader, IterableDataset
from transformers import WhisperForConditionalGeneration, WhisperProcessor

RATE = 16000
MAX_SECONDS = 28.0          # Whisper hears 30 s at most
MAX_WORDS = 200             # and writes at most 448 tokens
SPEEDS = [1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10, 12]
WEIGHTS = [1, 1, 2, 2, 3, 3, 3, 3, 2, 2, 1]
EVAL_SPEEDS = [1, 2, 3, 4, 6, 8, 12]

normalize = jiwer.Compose([jiwer.ToLowerCase(), jiwer.RemovePunctuation(), jiwer.RemoveMultipleSpaces(), jiwer.Strip()])


def load_chapters(folder):
    """Utterances grouped by chapter, in order: [(audio bytes, text), ...] per chapter."""
    chapters = defaultdict(list)
    for path in sorted(glob.glob(os.path.join(folder, "*.parquet"))):
        table = pq.read_table(path, columns=["audio", "text", "speaker_id", "chapter_id", "id"]).to_pylist()
        for row in table:
            chapters[(row["speaker_id"], row["chapter_id"])].append((row["id"], row["audio"]["bytes"], row["text"]))
    return [[(audio, text) for _, audio, text in sorted(rows)] for rows in chapters.values()]


def decode(audio_bytes):
    samples, rate = soundfile.read(io.BytesIO(audio_bytes), dtype="float32")
    assert rate == RATE
    return samples


def make_example(chapter, speed, rng):
    """Consecutive sentences from a random place in the chapter, sped up: (samples, text)."""
    start = rng.randrange(len(chapter))
    pieces, words, seconds = [], [], 0.0
    gap = np.zeros(int(0.25 * RATE), dtype=np.float32)
    for audio_bytes, text in chapter[start:]:
        samples = decode(audio_bytes)
        more = len(samples) / RATE / speed
        if pieces and (seconds + more > MAX_SECONDS or len(words) + len(text.split()) > MAX_WORDS):
            break
        pieces += [samples, gap]
        words += text.split()
        seconds += more + 0.25 / speed
        if seconds > MAX_SECONDS or len(words) > MAX_WORDS:
            break
    audio = np.concatenate(pieces)
    if speed != 1:
        audio = speechwarp.speed_up(audio, RATE, speed=speed)
    audio = audio[: int(MAX_SECONDS * RATE)]
    return audio, " ".join(words).lower()


class SpedUp(IterableDataset):
    def __init__(self, chapters, processor, seed):
        self.chapters, self.processor, self.seed = chapters, processor, seed

    def __iter__(self):
        info = torch.utils.data.get_worker_info()
        rng = random.Random(self.seed + (info.id if info else 0) * 7919 + int(time.time()))
        while True:
            speed = rng.choices(SPEEDS, WEIGHTS)[0]
            audio, text = make_example(rng.choice(self.chapters), speed, rng)
            features = self.processor.feature_extractor(audio, sampling_rate=RATE, return_tensors="np").input_features[0]
            labels = self.processor.tokenizer(text).input_ids
            yield features, labels


def collate(batch, pad_id):
    features = torch.tensor(np.stack([f for f, _ in batch]))
    longest = max(len(l) for _, l in batch)
    labels = torch.full((len(batch), longest), -100, dtype=torch.long)
    for i, (_, l) in enumerate(batch):
        labels[i, : len(l)] = torch.tensor(l)
    return features, labels


def make_eval_set(chapters, per_speed, seed):
    rng = random.Random(seed)
    return [(speed, *make_example(rng.choice(chapters), speed, rng)) for speed in EVAL_SPEEDS for _ in range(per_speed)]


@torch.no_grad()
def evaluate(model, processor, eval_set, device, batch=8):
    model.eval()
    heard = defaultdict(list)
    for i in range(0, len(eval_set), batch):
        part = eval_set[i:i + batch]
        features = processor.feature_extractor([a for _, a, _ in part], sampling_rate=RATE, return_tensors="pt").input_features
        with torch.autocast("cuda", dtype=torch.bfloat16):
            ids = model.generate(features.to(device), language="en", task="transcribe", max_new_tokens=440)
        for (speed, _, text), out in zip(part, processor.batch_decode(ids, skip_special_tokens=True)):
            heard[speed].append((text, out))
    model.train()
    scores = {}
    for speed, pairs in heard.items():
        error = jiwer.wer([normalize(t) for t, _ in pairs], [normalize(o) or "x" for _, o in pairs])
        scores[speed] = max(0.0, 1 - error)
    return scores


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--model", default="openai/whisper-small")
    parser.add_argument("--steps", type=int, default=6000)
    parser.add_argument("--batch", type=int, default=8)
    parser.add_argument("--accumulate", type=int, default=2)
    parser.add_argument("--lr", type=float, default=1e-5)
    parser.add_argument("--eval-every", type=int, default=1000)
    parser.add_argument("--eval-per-speed", type=int, default=24)
    parser.add_argument("--workers", type=int, default=12)
    args = parser.parse_args()
    os.makedirs(args.out, exist_ok=True)
    log = open(os.path.join(args.out, "log.jsonl"), "a")

    def note(**fields):
        fields["time"] = time.strftime("%H:%M:%S")
        print(json.dumps(fields), flush=True)
        log.write(json.dumps(fields) + "\n")
        log.flush()

    train = load_chapters(os.path.join(args.data, "train.clean.100"))
    valid = load_chapters(os.path.join(args.data, "validation.clean"))
    note(event="data", train_chapters=len(train), valid_chapters=len(valid))

    device = "cuda"
    processor = WhisperProcessor.from_pretrained(args.model, language="en", task="transcribe")
    # Weights kept in float32 (small updates are not lost); the sums run in bfloat16 under autocast.
    model = WhisperForConditionalGeneration.from_pretrained(args.model).to(device)
    model.config.forced_decoder_ids = None
    model.generation_config.forced_decoder_ids = None
    model.gradient_checkpointing_enable()
    model.config.use_cache = False

    eval_set = make_eval_set(valid, args.eval_per_speed, seed=1)
    note(event="eval", step=0, words_right={str(k): round(v, 3) for k, v in evaluate(model, processor, eval_set, device).items()})

    loader = DataLoader(SpedUp(train, processor, seed=0), batch_size=args.batch, num_workers=args.workers,
                        collate_fn=lambda b: collate(b, processor.tokenizer.pad_token_id), prefetch_factor=4)
    optimizer = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=0.01)
    warmup = 300

    def rate_at(step):
        if step < warmup:
            return step / warmup
        return 0.5 * (1 + math.cos(math.pi * (step - warmup) / max(1, args.steps - warmup)))

    scheduler = torch.optim.lr_scheduler.LambdaLR(optimizer, rate_at)
    model.train()
    step, started, losses = 0, time.time(), []
    batches = iter(loader)
    while step < args.steps:
        for _ in range(args.accumulate):
            features, labels = next(batches)
            labels = labels.to(device)
            # The model puts the start-of-transcript token in front itself: drop the tokenizer's copy.
            if (labels[:, 0] == model.config.decoder_start_token_id).all():
                labels = labels[:, 1:]
            with torch.autocast("cuda", dtype=torch.bfloat16):
                loss = model(input_features=features.to(device), labels=labels).loss / args.accumulate
            loss.backward()
            losses.append(loss.item() * args.accumulate)
        torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
        optimizer.step()
        scheduler.step()
        optimizer.zero_grad(set_to_none=True)
        step += 1
        if step % 50 == 0:
            note(event="train", step=step, loss=round(float(np.mean(losses[-100:])), 4), lr=scheduler.get_last_lr()[0],
                 minutes=round((time.time() - started) / 60, 1))
        if step % args.eval_every == 0 or step == args.steps:
            note(event="eval", step=step, words_right={str(k): round(v, 3) for k, v in evaluate(model, processor, eval_set, device).items()})
            model.save_pretrained(os.path.join(args.out, "latest"))
            processor.save_pretrained(os.path.join(args.out, "latest"))


if __name__ == "__main__":
    main()
