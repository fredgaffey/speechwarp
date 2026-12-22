"""Fast path: the zoom-trained Whisper encoder with a CTC head, no autoregressive decoder.

The benchmark (diag/bench.py) showed the decoder is ~90% of the GPU time at 12x and does not shrink with speed,
while the zoomed encoder already costs ~10x less than stock Whisper on 1x audio. A CTC head reads every encoder frame
at once, so the whole transcription costs about one encoder pass.

Head: each encoder frame (20 ms x zoom-reference of original speech... i.e. 2 mel frames) is split into 2 output
frames (Linear 768 -> 2x768, GELU, Linear -> 29 characters + blank), so the output runs at the mel frame rate and
there is room for the characters (~15 per second of original speech) and CTC's blanks.

    # train (on deb, through lb-sched), from a zoom-trained seq2seq model:
    SW_TRAIN=train_grid python ctc.py train --init runs/grid-s3-to14/latest --out runs/ctc-a --zoom cont:2.5:400 \
        --data data/librispeech/all --mls data/mls-packed --steps 6000
    # evaluate (validation stretches, as diagnose.py) with timing:
    SW_TRAIN=train_grid python ctc.py eval --model runs/ctc-a/latest --zoom cont:2.5:400 --speeds 1,8,12 --out results/ctc.jsonl

Checkpoints every 15 minutes to OUT/checkpoint.pt (resumed automatically), so a paused or moved job loses little.
"""
import argparse
import importlib
import json
import os
import random
import sys
import time

sys.path.insert(0, os.getcwd())
if os.environ.get("SW_TRAIN"):
    sys.modules["train"] = importlib.import_module(os.environ["SW_TRAIN"])

import jiwer
import numpy as np
import torch
import torch.nn.functional as F
from transformers import WhisperForConditionalGeneration, WhisperProcessor

import paper_eval
import train

CHARS = list(" abcdefghijklmnopqrstuvwxyz'")       # index + 1; 0 is the CTC blank
CHAR_ID = {c: i + 1 for i, c in enumerate(CHARS)}


def text_ids(text):
    text = " ".join(paper_eval.NORMALIZE(text).split())
    return [CHAR_ID[c] for c in text if c in CHAR_ID]


def ids_text(ids):
    out, prev = [], 0
    for i in ids:
        if i != prev and i != 0:
            out.append(CHARS[i - 1])
        prev = i
    return " ".join("".join(out).split())


class CTCModel(torch.nn.Module):
    """layers > 0 adds that many transformer blocks on the encoder frames before the 2x split (a stronger head);
    frozen = the encoder is not trained (the head reads a seq2seq model's own encoder, so one encoder pass serves both
    the CTC draft and the decoder, as spec.py needs)."""

    def __init__(self, encoder, up=2, layers=0, frozen=False):
        super().__init__()
        self.encoder = encoder
        d = encoder.config.d_model
        self.up, self.layers, self.frozen = up, layers, frozen
        if layers:
            block = torch.nn.TransformerEncoderLayer(d, nhead=d // 64, dim_feedforward=2 * d, dropout=0.1,
                                                     activation="gelu", batch_first=True, norm_first=True)
            self.blocks = torch.nn.TransformerEncoder(block, layers, enable_nested_tensor=False)
        self.norm = torch.nn.LayerNorm(d)
        self.expand = torch.nn.Linear(d, up * d)
        self.out = torch.nn.Linear(d, len(CHARS) + 1)

    def head(self, h):
        if self.layers:
            h = self.blocks(h)
        h = self.expand(self.norm(h))                                 # [B, 1500, up*d]
        B, T, _ = h.shape
        h = F.gelu(h.view(B, T * self.up, -1))
        return self.out(h)                                            # [B, 3000, classes]

    def forward(self, features):
        if self.frozen:
            with torch.no_grad():
                h = self.encoder(features).last_hidden_state
        else:
            h = self.encoder(features).last_hidden_state              # [B, 1500, d]
        return self.head(h)


def frames_for(n_samples, speed):
    """Output frames (= mel frames) holding real audio in a piece of n_samples."""
    hop = int(round(160 / train.zoom_for(speed)[0])) if train.zoom_for(speed)[0] != 1 else 160
    return min(3000, int(np.ceil(n_samples / hop)))


def load(path, device, training=False, layers=0, frozen=False):
    proc = WhisperProcessor.from_pretrained(os.path.join(path, "whisper") if os.path.isdir(os.path.join(path, "whisper")) else path)
    base = WhisperForConditionalGeneration.from_pretrained(
        os.path.join(path, "whisper") if os.path.isdir(os.path.join(path, "whisper")) else path, dtype=torch.float32)
    if training:
        base.gradient_checkpointing_enable()          # set up on the full model, so the encoder layers checkpoint
        base.config.use_cache = False
    cfg = os.path.join(path, "ctc_config.json")
    if os.path.exists(cfg):
        c = json.load(open(cfg)); layers, frozen = c.get("layers", 0), c.get("frozen", False)
    model = CTCModel(base.model.encoder, layers=layers, frozen=frozen)
    model.base = [base]                                               # (list: not a registered submodule) full model
    head = os.path.join(path, "ctc_head.pt")
    if os.path.exists(head):
        model.load_state_dict(torch.load(head, map_location="cpu"), strict=False)
    return proc, model.to(device)


def save(model, proc, init, path):
    os.makedirs(path, exist_ok=True)
    base = WhisperForConditionalGeneration.from_pretrained(init, dtype=torch.float32)
    base.model.encoder.load_state_dict(model.encoder.state_dict())
    base.save_pretrained(os.path.join(path, "whisper"))
    proc.save_pretrained(os.path.join(path, "whisper"))
    torch.save({k: v for k, v in model.state_dict().items() if not k.startswith("encoder.")}, os.path.join(path, "ctc_head.pt"))
    json.dump(dict(layers=model.layers, frozen=model.frozen), open(os.path.join(path, "ctc_config.json"), "w"))


class Examples(torch.utils.data.IterableDataset):
    """Sped-up examples with character targets; each loader worker draws its own seeded stream."""

    def __init__(self, chapters, proc, seed):
        self.chapters, self.proc, self.seed = chapters, proc, seed

    def __iter__(self):
        info = torch.utils.data.get_worker_info()
        rng = random.Random(self.seed * 100003 + (info.id if info else 0) * 7919)
        while True:
            speed = train.draw_speed(rng)
            audio, text = train.make_example(rng.choice(self.chapters), speed, rng)
            ids = text_ids(text)
            n = frames_for(len(audio), speed)
            if not ids or len(ids) * 1.2 + 4 > n:      # CTC needs at least one frame per character (and repeats)
                continue
            yield train.features_for([audio], speed, self.proc)[0], ids, n


def collate(batch):
    return torch.tensor(np.stack([f for f, _, _ in batch])), [t for _, t, _ in batch], [n for _, _, n in batch]


@torch.no_grad()
def transcribe(model, proc, audios, speed, device, batch=16):
    """Greedy CTC over pieces; returns texts and GPU seconds (encoder + head, synchronised)."""
    out, gpu = [], 0.0
    for b in range(0, len(audios), batch):
        part = audios[b:b + batch]
        feats = train.features_for(part, speed, proc, tensors="pt").to(device)
        torch.cuda.synchronize(); t = time.perf_counter()
        with torch.autocast("cuda", dtype=torch.float16):
            logits = model(feats)
        best = logits.argmax(-1).cpu().numpy()
        torch.cuda.synchronize(); gpu += time.perf_counter() - t
        for a, row in zip(part, best):
            out.append(ids_text(row[: frames_for(len(a), speed)].tolist()))
    return out, gpu


def evaluate(model, proc, items, speeds, device):
    """Validation stretches cut into pieces as diagnose.py cuts them; words right and GPU seconds per hour."""
    model.eval()
    hours = sum(len(a) for a, _, _ in items) / train.RATE / 3600
    rows = {}
    for speed in speeds:
        fast = [paper_eval.speed_up(a, speed, "nonlinear") if speed != 1 else a for a, _, _ in items]
        piece = min(100.0 / speed, train.max_seconds(speed)) if train.zoom_for(speed)[0] != 1 else min(100.0 / speed, 28.0)
        step = int(piece * train.RATE)
        cuts = [[a[i:i + step] for i in range(0, len(a), step)] for a in fast]
        flat = [c for cs in cuts for c in cs]
        texts, gpu = transcribe(model, proc, flat, speed, device)
        hyps, k = [], 0
        for cs in cuts:
            hyps.append(" ".join(texts[k:k + len(cs)]) or "x"); k += len(cs)
        refs = [paper_eval.NORMALIZE(r) for _, r, _ in items]
        m = jiwer.process_words(refs, hyps)
        wr = 1 - (m.substitutions + m.deletions + m.insertions) / (m.hits + m.substitutions + m.deletions)
        rows[speed] = dict(words_right=round(wr, 4), gpu_s_per_hour=round(gpu / hours, 2),
                           speedup_vs_stock_whisper=round(8.4 / max(gpu / hours, 1e-9), 1), pieces=len(flat))
    model.train()
    return rows


def cmd_train(args):
    device = "cuda"
    rng = random.Random(args.seed)
    torch.manual_seed(args.seed)
    train.ZOOM_AT = train.parse_zoom(args.zoom)
    if args.spans:
        train.SPANS[:] = [tuple(float(x) for x in s.split(":")) for s in args.spans.split(",")]
    train.MAX_WORDS = args.max_words
    os.makedirs(args.out, exist_ok=True)
    log = open(os.path.join(args.out, "log.jsonl"), "a")

    def note(**f):
        f["time"] = time.strftime("%H:%M:%S"); print(json.dumps(f), flush=True); log.write(json.dumps(f) + "\n"); log.flush()

    chapters = train.load_chapters(os.path.join(args.data, "train.clean.100"))
    if args.mls:
        chapters += train.load_mls(train.mls_shards(args.mls, "train"))
    valid = paper_eval.stretches(paper_eval.load_set("librispeech-validation"), args.eval_chapters, 0)
    note(event="data", chapters=len(chapters), eval_stretches=len(valid))

    proc, model = load(args.init, device, training=not args.freeze_encoder, layers=args.head_layers, frozen=args.freeze_encoder)
    head = [p for n, p in model.named_parameters() if not n.startswith("encoder.")]
    enc = [p for n, p in model.named_parameters() if n.startswith("encoder.")]
    opt = torch.optim.AdamW([{"params": enc, "lr": args.lr_encoder}, {"params": head, "lr": args.lr_head}], weight_decay=0.01)
    warm = args.warmup

    def lr_scale(step):
        if step < warm:
            return (step + 1) / warm
        return 0.5 * (1 + np.cos(np.pi * min(1.0, (step - warm) / max(1, args.steps - warm))))
    sched = torch.optim.lr_scheduler.LambdaLR(opt, lr_scale)

    step = 0
    ck = os.path.join(args.out, "checkpoint.pt")
    if os.path.exists(ck):
        state = torch.load(ck, map_location="cpu")
        model.load_state_dict(state["model"]); opt.load_state_dict(state["opt"]); sched.load_state_dict(state["sched"])
        step = state["step"]; rng.setstate(state["rng"])
        note(event="resumed", step=step)
    elif args.head_only_steps:
        note(event="head-warmup", steps=args.head_only_steps)
    data = iter(torch.utils.data.DataLoader(Examples(chapters, proc, args.seed * 1000 + step), batch_size=args.batch,
                                            collate_fn=collate, num_workers=args.workers, multiprocessing_context="fork"))
    last_ck = time.time()
    model.train()
    if step == 0:
        note(event="eval", step=0, **{str(k): v for k, v in evaluate(model, proc, valid, args.eval_speeds, device).items()})
    while step < args.steps:
        for p in enc:
            p.requires_grad = step >= args.head_only_steps and not args.freeze_encoder
        opt.zero_grad(set_to_none=True)
        total = 0.0
        for _ in range(args.accumulate):
            feats, targets, n_in = next(data)
            with torch.autocast("cuda", dtype=torch.bfloat16):
                logits = model(feats.to(device))
            logp = logits.float().log_softmax(-1).transpose(0, 1)            # [T, B, C]
            loss = F.ctc_loss(logp, torch.tensor([i for t in targets for i in t]),
                              torch.tensor(n_in), torch.tensor([len(t) for t in targets]),
                              blank=0, zero_infinity=True) / args.accumulate
            loss.backward(); total += float(loss)
        torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
        opt.step(); sched.step(); step += 1
        if step % 50 == 0:
            note(event="train", step=step, loss=round(total, 4), lr=sched.get_last_lr()[0])
        if step % args.eval_every == 0 or step == args.steps:
            note(event="eval", step=step, **{str(k): v for k, v in evaluate(model, proc, valid, args.eval_speeds, device).items()})
            save(model, proc, args.init, os.path.join(args.out, "latest"))
        if time.time() - last_ck > 900 or step == args.steps:
            torch.save({"model": model.state_dict(), "opt": opt.state_dict(), "sched": sched.state_dict(),
                        "step": step, "rng": rng.getstate()}, ck + ".tmp")
            os.replace(ck + ".tmp", ck); last_ck = time.time()
            note(event="checkpoint", step=step)
        if args.stop_at and step >= args.stop_at:
            note(event="paused", step=step); return
    open(os.path.join(args.out, "DONE"), "w").close()


def cmd_eval(args):
    device = "cuda"
    train.ZOOM_AT = train.parse_zoom(args.zoom)
    proc, model = load(args.model, device)
    model = model.half().eval()
    items = paper_eval.stretches(paper_eval.load_set(args.set), args.chapters, 0)
    rows = evaluate(model, proc, items, [float(s) for s in args.speeds.split(",")], device)
    for speed, r in rows.items():
        r.update(model=args.model, zoom=args.zoom, set=args.set, speed=speed)
        print(json.dumps(r), flush=True)
        with open(args.out, "a") as f:
            f.write(json.dumps(r) + "\n")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("train")
    t.add_argument("--init", required=True); t.add_argument("--out", required=True)
    t.add_argument("--data", default="data/librispeech/all"); t.add_argument("--mls")
    t.add_argument("--zoom", default="cont:2.5:400"); t.add_argument("--spans", default="")
    t.add_argument("--steps", type=int, default=6000); t.add_argument("--stop-at", type=int, default=0)
    t.add_argument("--batch", type=int, default=8); t.add_argument("--accumulate", type=int, default=2)
    t.add_argument("--lr-encoder", type=float, default=2e-5); t.add_argument("--lr-head", type=float, default=1e-3)
    t.add_argument("--warmup", type=int, default=300); t.add_argument("--head-only-steps", type=int, default=300)
    t.add_argument("--max-words", type=int, default=320); t.add_argument("--seed", type=int, default=0)
    t.add_argument("--workers", type=int, default=4)
    t.add_argument("--head-layers", type=int, default=0); t.add_argument("--freeze-encoder", action="store_true")
    t.add_argument("--eval-every", type=int, default=500); t.add_argument("--eval-chapters", type=int, default=12)
    t.add_argument("--eval-speeds", default="1,8,12", type=lambda s: [float(x) for x in s.split(",")])
    e = sub.add_parser("eval")
    e.add_argument("--model", required=True); e.add_argument("--zoom", default="cont:2.5:400")
    e.add_argument("--speeds", default="1,4,8,10,12"); e.add_argument("--chapters", type=int, default=40)
    e.add_argument("--set", default="librispeech-validation"); e.add_argument("--out", default="results/ctc.jsonl")
    args = ap.parse_args()
    cmd_train(args) if args.cmd == "train" else cmd_eval(args)


if __name__ == "__main__":
    main()
