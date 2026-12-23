"""CTC head on a speed-trained Whisper encoder: no autoregressive decoder at all.

The decoder is most of the GPU bill and does not get cheaper with speed (diag/stepbench.py: every decoder step reads
each row's cross-attention keys and values for all 1500 encoder frames). A CTC head is one linear layer over the
encoder's frames, decoded by argmax: its cost is the encoder's alone. Characters (a-z, apostrophe, space) rather than
BPE tokens: at 12x with continuous zoom a 30 s window holds ~57 s of original speech, ~850 characters, against 1500
frames, so characters fit with room for CTC's blanks.

Same data, speeds, zoom and validation set as train_grid.py (imported), so words right compare with its runs.

    cd ~/speedwhisper && .venv/bin/python train_ctc.py --init runs/rn-small-zoom/latest --out runs/ctc-small-zoom \\
        --data data/librispeech/all --mls data/mls-packed --zoom cont:2:400::6.5 --spans ... --max-words 320
    .venv/bin/python train_ctc.py --eval-only --out runs/ctc-small-zoom       # score latest/ on the validation set

Resumable: a checkpoint every 15 minutes; rerunning the same command continues from it.
"""
import argparse
import json
import math
import os
import random
import shutil
import time
from collections import defaultdict

import jiwer
import numpy as np
import torch
from torch.utils.data import DataLoader, IterableDataset
from transformers import WhisperForConditionalGeneration, WhisperProcessor

import train_grid as tg

ALPHABET = " abcdefghijklmnopqrstuvwxyz'"          # index 0 is the CTC blank, so characters are 1..28
CHAR = {c: i + 1 for i, c in enumerate(ALPHABET)}


def encode(text):
    return [CHAR[c] for c in " ".join(tg.normalize(text).split()) if c in CHAR]


def greedy(logits):
    """(B, T, V) -> texts: argmax per frame, repeats merged, blanks dropped."""
    best = logits.argmax(-1).cpu().numpy()
    out = []
    for row in best:
        keep = row[np.r_[True, row[1:] != row[:-1]]]
        out.append(" ".join("".join(ALPHABET[i - 1] for i in keep if i > 0).split()))
    return out


class CTCModel(torch.nn.Module):
    def __init__(self, encoder, d_model):
        super().__init__()
        self.encoder = encoder
        self.head = torch.nn.Linear(d_model, len(ALPHABET) + 1)

    def forward(self, features):
        return self.head(self.encoder(features).last_hidden_state)


def build(init, device):
    whisper = WhisperForConditionalGeneration.from_pretrained(init, dtype=torch.float32)
    whisper.gradient_checkpointing_enable()
    model = CTCModel(whisper.model.encoder, whisper.config.d_model).to(device)
    del whisper
    return model


class SpedUpChars(IterableDataset):
    def __init__(self, chapters, processor, seed):
        self.chapters, self.processor, self.seed = chapters, processor, seed

    def __iter__(self):
        info = torch.utils.data.get_worker_info()
        rng = random.Random(self.seed * 100003 + (info.id if info else 0) * 7919)
        while True:
            speed = tg.draw_speed(rng)
            audio, text = tg.make_example(self.chapters[rng.randrange(len(self.chapters))], speed, rng)
            labels = encode(text)
            if not labels or len(labels) > 1400:   # CTC needs at least as many frames as characters (+ repeats)
                continue
            yield tg.features_for([audio], speed, self.processor)[0], labels


def collate(batch):
    features = torch.tensor(np.stack([f for f, _ in batch]))
    lengths = torch.tensor([len(l) for _, l in batch])
    return features, torch.tensor([c for _, l in batch for c in l]), lengths


@torch.no_grad()
def evaluate(model, processor, eval_set, device, batch=16):
    model.eval()
    heard = defaultdict(list)
    for i in range(0, len(eval_set), batch):
        part = eval_set[i:i + batch]
        features = torch.cat([tg.features_for([a], speed, processor, tensors="pt") for speed, a, _ in part])
        with torch.autocast("cuda" if torch.cuda.is_available() else "cpu", dtype=torch.bfloat16):
            logits = model(features.to(device))
        for (speed, _, text), out in zip(part, greedy(logits.float())):
            heard[speed].append((text, out))
    model.train()
    return {speed: max(0.0, 1 - jiwer.wer([tg.normalize(t) for t, _ in pairs], [o or "x" for _, o in pairs]))
            for speed, pairs in heard.items()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--init", help="Whisper model whose encoder starts the run (public-data chain for the paper)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--data", default="data/librispeech/all")
    ap.add_argument("--mls")
    ap.add_argument("--zoom", default="cont:2:400::6.5")
    ap.add_argument("--spans", default="")
    ap.add_argument("--max-words", type=int, default=320)
    ap.add_argument("--steps", type=int, default=8000)
    ap.add_argument("--batch", type=int, default=8)
    ap.add_argument("--accumulate", type=int, default=2)
    ap.add_argument("--lr", type=float, default=3e-5, help="encoder")
    ap.add_argument("--head-lr", type=float, default=1e-3)
    ap.add_argument("--warmup", type=int, default=500)
    ap.add_argument("--eval-every", type=int, default=1000)
    ap.add_argument("--eval-per-speed", type=int, default=24)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--checkpoint-minutes", type=float, default=15)
    ap.add_argument("--eval-only", action="store_true")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)
    if args.eval_only:
        saved = json.load(open(os.path.join(args.out, "latest", "ctc.json")))
        for k in ("zoom", "spans", "max_words"):
            setattr(args, k, saved["args"][k])
        args.init = saved["args"]["init"]
    tg.ZOOM_AT = tg.parse_zoom(args.zoom)
    tg.MAX_WORDS = args.max_words
    if args.spans:
        tg.SPANS[:] = [tuple(float(x) for x in s.split(":")) for s in args.spans.split(",")]
    random.seed(args.seed); np.random.seed(args.seed); torch.manual_seed(args.seed)
    log = open(os.path.join(args.out, "log.jsonl"), "a")

    def note(**fields):
        fields["time"] = time.strftime("%H:%M:%S")
        print(json.dumps(fields), flush=True)
        log.write(json.dumps(fields) + "\n"); log.flush()

    device = "cuda" if torch.cuda.is_available() else "cpu"
    processor = WhisperProcessor.from_pretrained(args.init)
    model = build(args.init, device)
    valid = tg.load_chapters(os.path.join(args.data, "validation.clean"))
    eval_set = tg.make_eval_set(valid, args.eval_per_speed, seed=1)       # the same set as train_grid.py's runs

    def save(path):
        os.makedirs(path, exist_ok=True)
        torch.save({k: v.half() for k, v in model.state_dict().items()}, os.path.join(path, "ctc.pt"))
        json.dump({"args": vars(args), "alphabet": ALPHABET}, open(os.path.join(path, "ctc.json"), "w"), indent=1)

    if args.eval_only:
        state = torch.load(os.path.join(args.out, "latest", "ctc.pt"), map_location=device)
        model.load_state_dict({k: v.float() for k, v in state.items()})
        note(event="eval", step="latest", words_right={str(k): round(v, 3) for k, v in evaluate(model, processor, eval_set, device).items()})
        return
    if os.path.exists(os.path.join(args.out, "DONE")):
        print("already finished"); return
    json.dump({"args": vars(args)}, open(os.path.join(args.out, "manifest.json"), "w"), indent=1)

    train = tg.load_chapters(os.path.join(args.data, "train.clean.100"))
    mls_eval = None
    if args.mls:
        train += tg.load_mls(tg.mls_shards(args.mls, "train"))
        mls_eval = tg.make_eval_set(tg.load_mls(tg.mls_shards(args.mls, "dev")), args.eval_per_speed, seed=3)
    note(event="data", train_chapters=len(train))

    optimizer = torch.optim.AdamW([{"params": model.encoder.parameters(), "lr": args.lr},
                                   {"params": model.head.parameters(), "lr": args.head_lr}], weight_decay=0.01)

    def rate_at(step):
        if step < args.warmup:
            return step / args.warmup
        return 0.5 * (1 + math.cos(math.pi * (step - args.warmup) / max(1, args.steps - args.warmup)))

    scheduler = torch.optim.lr_scheduler.LambdaLR(optimizer, rate_at)
    ctc = torch.nn.CTCLoss(blank=0, zero_infinity=True)
    ckpt = os.path.join(args.out, "checkpoint")
    step, minutes_before = 0, 0.0
    if os.path.exists(os.path.join(ckpt, "state.pt")):
        state = torch.load(os.path.join(ckpt, "state.pt"), map_location=device, weights_only=False)
        model.load_state_dict(state["weights"]); optimizer.load_state_dict(state["optimizer"])
        scheduler.load_state_dict(state["scheduler"]); step, minutes_before = state["step"], state["minutes"]
        del state
        note(event="resumed", step=step)

    def score(step):
        note(event="eval", step=step, words_right={str(k): round(v, 3) for k, v in evaluate(model, processor, eval_set, device).items()})
        if mls_eval:
            note(event="eval_mls_dev", step=step, words_right={str(k): round(v, 3) for k, v in evaluate(model, processor, mls_eval, device).items()})

    def checkpoint():
        tmp = ckpt + ".tmp"
        shutil.rmtree(tmp, ignore_errors=True); os.makedirs(tmp)
        torch.save({"weights": model.state_dict(), "optimizer": optimizer.state_dict(), "scheduler": scheduler.state_dict(),
                    "step": step, "minutes": minutes_before + (time.time() - started) / 60}, os.path.join(tmp, "state.pt"))
        shutil.rmtree(ckpt, ignore_errors=True); os.rename(tmp, ckpt)
        note(event="checkpoint", step=step)

    loader = DataLoader(SpedUpChars(train, processor, seed=args.seed + 1000003 * step), batch_size=args.batch,
                        num_workers=args.workers, collate_fn=collate, prefetch_factor=4, multiprocessing_context="fork")
    model.train()
    started, losses, last = time.time(), [], time.time()
    batches = iter(loader)
    while step < args.steps:
        for _ in range(args.accumulate):
            features, targets, lengths = next(batches)
            with torch.autocast("cuda" if torch.cuda.is_available() else "cpu", dtype=torch.bfloat16):
                logits = model(features.to(device))
            logp = torch.log_softmax(logits.float(), -1).transpose(0, 1)        # (T, B, V)
            frames = torch.full((logp.shape[1],), logp.shape[0], dtype=torch.long)
            loss = ctc(logp, targets, frames, lengths) / args.accumulate
            loss.backward()
            losses.append(loss.item() * args.accumulate)
        torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
        optimizer.step(); scheduler.step(); optimizer.zero_grad(set_to_none=True)
        step += 1
        if step % 50 == 0:
            note(event="train", step=step, loss=round(float(np.mean(losses[-100:])), 4),
                 minutes=round(minutes_before + (time.time() - started) / 60, 1))
        if step % args.eval_every == 0 or step == args.steps:
            score(step)
            save(os.path.join(args.out, "latest"))
        if args.checkpoint_minutes and step < args.steps and time.time() - last >= 60 * args.checkpoint_minutes:
            checkpoint(); last = time.time()
    open(os.path.join(args.out, "DONE"), "w").write(time.strftime("%Y-%m-%d %H:%M:%S\n"))
    shutil.rmtree(ckpt, ignore_errors=True)


if __name__ == "__main__":
    main()
