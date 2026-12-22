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
import re
import shutil
import time
from collections import Counter, defaultdict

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

# "Zoom": for fast speech, log-mel features with a hop k times shorter (and a 30/k s input), so k-times-faster speech
# fills the encoder like speech k times slower; the encoder's 20 ms step is otherwise coarser than 12x speech sounds.
# ZOOM_AT lists (lowest speed, zoom, window in samples); set from zoom_eval.py results. The app knows its speed, so
# it picks the same zoom when it runs the model.
ZOOM_AT = [(0, 1, 400)]
_extractors = {}


def parse_zoom(spec):
    """ "5:2:200,10:3:266/400" -> ZOOM_AT. Each step is lowest speed:zoom:window, where window may be
    "window/fft": a shorter window inside a full-size FFT, so no mel band goes empty (plain "266" ties the FFT
    to the window as WhisperFeatureExtractor does: 11 of 128 bands empty for large-v3 at 266)."""
    steps = [(0, 1, 400, 400)]
    if spec.startswith("cont:"):
        # Continuous zoom: from `reference` speed up, zoom = speed / reference, so every piece of 100/speed s fills
        # the 3000-frame input and the encoder always hears speech as if at `reference`x (window 400/zoom in a
        # `fft`-point FFT). Below `reference`, Whisper's own features.
        # "cont:REF:FFT:SLOW" also zooms OUT below SLOWx (zoom = speed / SLOW < 1: longer hop and window), so
        # slowed-down speech reaches the encoder at about SLOWx. Without SLOW, speeds below 1x use Whisper's features.
        # "cont:REF:FFT:SLOW:KMAX" (SLOW may be empty) caps the zoom at KMAX: past speed REF*KMAX the encoder hears
        # speech faster than REF instead of the STFT window shrinking below 400/KMAX samples (the 1-32x sweep found the
        # best zoom ~6-7 at every speed: the zoom follows the speed, the reference rises).
        parts = spec.split(":")
        slow = float(parts[3]) if len(parts) > 3 and parts[3] else None
        kmax = float(parts[4]) if len(parts) > 4 and parts[4] else None
        return [("cont", float(parts[1]), int(parts[2]), slow, kmax)]
    for step in filter(None, spec.split(",")):
        speed, zoom, window = step.split(":")
        window, _, fft = window.partition("/")
        steps.append((float(speed), int(zoom), int(window), int(fft or window)))
    return steps


WINDOW_MULT = 1.0   # --window-mult: zoomed window = (400 / zoom) x this, at the same hop (grid experiments)
SPEEDUP_OPTS = {}   # --transient-hold/--transient-tension: extra speechwarp options for the training speed-up


def zoom_for(speed):
    zoom, window, fft = _zoom_for(speed)
    if zoom > 1 and WINDOW_MULT != 1.0:
        window = int(round(window * WINDOW_MULT))
        fft = max(fft, window)
    return zoom, window, fft


def _zoom_for(speed):
    if ZOOM_AT and ZOOM_AT[0][0] == "cont":
        _, reference, fft, slow, *rest = ZOOM_AT[0]
        kmax = rest[0] if rest else None
        if slow and speed < slow:
            zoom = speed / slow                       # < 1: zoom out
            window = int(round(400 / zoom))
            return zoom, window, max(fft, window)     # the FFT must hold the longer window
        if speed <= reference:
            return 1, 400, 400
        zoom = speed / reference
        if kmax:
            zoom = min(zoom, kmax)
        return zoom, int(round(400 / zoom)), fft
    step = [z for z in ZOOM_AT if speed >= z[0]][-1]
    return step[1], step[2], (step[3] if len(step) > 3 else step[2])


class WindowedFeatureExtractor:
    """Whisper log-mel features for zoom k (may be fractional): hop round(160/k), a Hann window of `window` samples
    in a `fft`-point FFT (mel filters for that FFT), input 3000 hops long. Whisper's own normalisation."""

    def __init__(self, base, zoom, window, fft):
        from transformers import WhisperFeatureExtractor
        self.hop = int(round(160 / zoom))
        self.window, self.fft = window, fft
        self.n_samples = 3000 * self.hop
        self.mel_filters = WhisperFeatureExtractor(feature_size=base.feature_size, sampling_rate=RATE, hop_length=self.hop,
                                                   n_fft=fft).mel_filters

    def __call__(self, audios, sampling_rate, return_tensors="np"):
        from transformers import BatchFeature
        waves = torch.from_numpy(np.stack([self._pad(a) for a in audios])).float()
        stft = torch.stft(waves, self.fft, self.hop, win_length=self.window, window=torch.hann_window(self.window),
                          return_complex=True)
        power = stft[..., :-1].abs() ** 2
        log = torch.clamp(torch.from_numpy(self.mel_filters).float().T @ power, min=1e-10).log10()
        log = torch.maximum(log, log.amax(dim=(1, 2), keepdim=True) - 8.0)
        log = (log + 4.0) / 4.0
        return BatchFeature({"input_features": log.numpy() if return_tensors == "np" else log})

    def _pad(self, audio):
        audio = np.asarray(audio, dtype=np.float32)[: self.n_samples]
        return np.pad(audio, (0, self.n_samples - len(audio)))


LENGTH_AT = None  # --length-as-zoom: piece lengths from this zoom spec, features from ZOOM_AT (control experiment)


def max_seconds(speed):
    if LENGTH_AT is not None:
        global ZOOM_AT
        saved, ZOOM_AT = ZOOM_AT, LENGTH_AT
        try:
            zoom = zoom_for(speed)[0]
        finally:
            ZOOM_AT = saved
        return MAX_SECONDS * round(160 / zoom) / 160 if zoom != 1 else MAX_SECONDS
    zoom = zoom_for(speed)[0]
    return MAX_SECONDS * round(160 / zoom) / 160 if zoom != 1 else MAX_SECONDS


def features_for(audios, speed, processor, tensors="np"):
    zoom, window, fft = zoom_for(speed)
    if zoom == 1 and window == 400 and fft == 400:
        fx = processor.feature_extractor
    else:
        key = (round(zoom, 4), window, fft, processor.feature_extractor.feature_size)  # 80 bands (small) or 128 (large-v3, turbo)
        if key not in _extractors:
            if fft == window and float(zoom).is_integer():
                from transformers import WhisperFeatureExtractor
                _extractors[key] = WhisperFeatureExtractor(feature_size=key[3], sampling_rate=RATE, hop_length=160 // int(zoom),
                                                           n_fft=window, chunk_length=30 // int(zoom))
            else:
                _extractors[key] = WindowedFeatureExtractor(processor.feature_extractor, zoom, window, fft)
        fx = _extractors[key]
    features = fx(audios, sampling_rate=RATE, return_tensors=tensors).input_features
    if features.shape[-1] != 3000:  # hop rounding: exactly 3000 frames
        pad = 3000 - features.shape[-1]
        features = np.pad(features, [(0, 0)] * (features.ndim - 1) + [(0, max(0, pad))])[..., :3000] if tensors == "np" \
            else torch.nn.functional.pad(features, (0, max(0, pad)))[..., :3000]
    return features
MAX_WORDS = 200             # and writes at most 448 tokens
# Training speeds are continuous: a span is drawn by weight, then a speed anywhere inside it, so every speed a
# listener might pick (4.5x, 3.7x...) is trained, not just round numbers. Spans per unit of speed are weighted
# by how much listening happens there: most at 3-6x.
SPANS = [(1, 2, 1), (2, 3, 1.5), (3, 4, 2), (4, 5, 3), (5, 6, 3), (6, 8, 2), (8, 10, 2), (10, 12, 2)]  # round 2: far more 8-12x
EVAL_SPEEDS = [1, 1.5, 2, 2.5, 3, 3.5, 4, 4.5, 5, 6, 7, 8, 10, 12]


def draw_speed(rng):
    low, high, _ = rng.choices(SPANS, [(b - a) * w for a, b, w in SPANS])[0]
    return round(rng.uniform(low, high), 2)

normalize = jiwer.Compose([jiwer.ToLowerCase(), jiwer.RemovePunctuation(), jiwer.RemoveMultipleSpaces(), jiwer.Strip()])


def load_chapters(folder):
    """Utterances grouped by chapter, in order: [(audio bytes, text), ...] per chapter."""
    chapters = defaultdict(list)
    for path in sorted(glob.glob(os.path.join(folder, "*.parquet"))):
        table = pq.read_table(path, columns=["audio", "text", "speaker_id", "chapter_id", "id"]).to_pylist()
        for row in table:
            chapters[(row["speaker_id"], row["chapter_id"])].append((row["id"], row["audio"]["bytes"], row["text"]))
    return [[(audio, text) for _, audio, text in sorted(rows)] for rows in chapters.values()]


def load_mls(paths):
    """Multilingual LibriSpeech English (public LibriVox audiobooks): utterances grouped by speaker and book, in
    reading order, so consecutive sentences join into passages as LibriSpeech chapters do."""
    chapters = defaultdict(list)
    for path in paths:
        if path.endswith(".idx.json"):  # packed by pack_mls.py: audio memory-mapped, shared by all workers
            audio = np.memmap(path[: -len(".idx.json")] + ".bin", dtype=np.uint8, mode="r")
            for offset, length, text, speaker, book, original, begin in json.load(open(path)):
                chapters[(speaker, book)].append(((original, begin), audio[offset: offset + length], text))
            continue
        for row in pq.read_table(path, columns=["audio", "transcript", "speaker_id", "book_id", "original_path", "begin_time"]).to_pylist():
            chapters[(row["speaker_id"], row["book_id"])].append(((row["original_path"], row["begin_time"]), row["audio"]["bytes"], row["transcript"]))
    return [[(audio, text) for _, audio, text in sorted(rows, key=lambda r: r[0])] for rows in chapters.values()]


def mls_shards(folder, split):
    """A split's shards in folder: packed ones (pack_mls.py) if there are any, else the parquet files."""
    packed = sorted(glob.glob(os.path.join(folder, f"{split}-*.idx.json")))
    return packed or sorted(glob.glob(os.path.join(folder, f"{split}-*.parquet")))


def decode(audio_bytes):
    samples, rate = soundfile.read(io.BytesIO(audio_bytes), dtype="float32")
    assert rate == RATE
    return samples


def make_example(chapter, speed, rng):
    """Consecutive sentences from a random place in the chapter, sped up: (samples, text)."""
    limit = max_seconds(speed)
    start = rng.randrange(len(chapter))
    pieces, words, seconds = [], [], 0.0
    gap = np.zeros(int(0.25 * RATE), dtype=np.float32)
    for audio_bytes, text in chapter[start:]:
        samples = decode(audio_bytes)
        more = len(samples) / RATE / speed
        if pieces and (seconds + more > limit or len(words) + len(text.split()) > MAX_WORDS):
            break
        pieces += [samples, gap]
        words += text.split()
        seconds += more + 0.25 / speed
        if seconds > limit or len(words) > MAX_WORDS:
            break
    audio = np.concatenate(pieces)
    if speed != 1:
        audio = speechwarp.speed_up(audio, RATE, speed=speed, **SPEEDUP_OPTS)
    audio = audio[: int(limit * RATE)]
    return audio, " ".join(words).lower()


def load_books(folder, skip=()):
    """Books made by prep_books.py: [(audio int16 memmap, [[word, start, end], ...] per stretch), ...]."""
    books = []
    for path in sorted(glob.glob(os.path.join(folder, "*.json"))):
        info = json.load(open(path))
        if info["id"] in skip:
            continue
        audio = np.load(path[:-5] + ".npy", mmap_mode="r")
        books.append((info["id"], audio, [words for _, words in info["stretches"] if len(words) > 20]))
    return books


def make_book_example(book, speed, rng):
    """Consecutive words from a random place in a book, as long as fit 28 s once sped up: (samples, text).
    The words' times come from the 1x transcript, so the cut falls in the gaps between words."""
    _, audio, stretches = book
    words = rng.choice(stretches)
    first = rng.randrange(len(words) - 1)
    last = first
    while (last + 1 < len(words) and last + 1 - first < MAX_WORDS
           and (words[last + 1][2] - words[first][1] + 0.3) / speed <= max_seconds(speed)):
        last += 1
    start = max(0.0, words[first][1] - 0.15)
    end = words[last][2] + 0.15
    samples = np.asarray(audio[int(start * RATE): int(end * RATE)], dtype=np.float32) / 32767
    if speed != 1:
        samples = speechwarp.speed_up(samples, RATE, speed=speed, **SPEEDUP_OPTS)
    return samples[: int(max_seconds(speed) * RATE)], " ".join(w for w, _, _ in words[first:last + 1]).lower()


def chapter_vocabulary(chapters, limit=60):
    """Each chapter's distinctive words (names, places, unusual words): words used by few chapters, most frequent
    first. The same idea as paper_eval's #vocab prompts, so training matches how prompts are used at test time."""
    spread = Counter(w for chapter in chapters for w in {w for _, t in chapter for w in t.lower().split()})
    rare = max(2, len(chapters) // 50)
    out = []
    for chapter in chapters:
        counts = Counter(w for _, t in chapter for w in t.lower().split())
        out.append([w for w, _ in counts.most_common() if spread[w] <= rare and len(w) > 2][:limit])
    return out


class SpedUp(IterableDataset):
    def __init__(self, chapters, processor, seed, books=(), book_share=0.0, prompt_share=0.0):
        self.chapters, self.processor, self.seed = chapters, processor, seed
        self.books, self.book_share = books, book_share
        self.prompt_share = prompt_share
        self.vocab = chapter_vocabulary(chapters) if prompt_share else None

    def __iter__(self):
        info = torch.utils.data.get_worker_info()
        # Seeded by run seed and worker only (no clock), so a run can be repeated exactly.
        rng = random.Random(self.seed * 100003 + (info.id if info else 0) * 7919)
        while True:
            speed = draw_speed(rng)
            index = None
            if self.books and rng.random() < self.book_share:
                audio, text = make_book_example(rng.choice(self.books), speed, rng)
            else:
                index = rng.randrange(len(self.chapters))
                audio, text = make_example(self.chapters[index], speed, rng)
            features = features_for([audio], speed, self.processor)[0]
            labels = self.processor.tokenizer(text).input_ids
            if len(labels) > 448:  # Whisper's decoder limit: dense text at high speed without zoom can exceed it
                continue           # (draw another example; runs that never hit this keep the same sample stream)
            if not self.prompt_share:
                yield features, labels
                continue
            prompt = []
            if index is not None and rng.random() < self.prompt_share:
                # A book's names as an app would know them: about half kept, shuffled, and one time in five a
                # different chapter's words, so the model learns to use a prompt without trusting it blindly.
                source = self.vocab[rng.randrange(len(self.vocab))] if rng.random() < 0.2 else self.vocab[index]
                words = [w for w in source if rng.random() < 0.5]
                rng.shuffle(words)
                if words:
                    prompt = self.processor.get_prompt_ids(" ".join(words[:40])).tolist()
                    prompt = prompt[: max(0, 448 - len(labels) - 1)]
            yield features, prompt, labels


def collate(batch, pad_id):
    if len(batch[0]) == 3:
        return collate_prompted(batch, pad_id)
    features = torch.tensor(np.stack([f for f, _ in batch]))
    longest = max(len(l) for _, l in batch)
    labels = torch.full((len(batch), longest), -100, dtype=torch.long)
    for i, (_, l) in enumerate(batch):
        labels[i, : len(l)] = torch.tensor(l)
    return features, labels


def collate_prompted(batch, pad_id):
    """With previous-text prompts: decoder inputs are prompt + transcript tokens; the loss covers only what comes
    after the start-of-transcript token (the prompt and the start token itself are given, not predicted)."""
    features = torch.tensor(np.stack([f for f, _, _ in batch]))
    sequences = [(p + l, len(p)) for _, p, l in batch]          # l starts with <|startoftranscript|>
    longest = max(len(seq) for seq, _ in sequences) - 1
    inputs = torch.full((len(batch), longest), pad_id, dtype=torch.long)
    labels = torch.full((len(batch), longest), -100, dtype=torch.long)
    for i, (seq, given) in enumerate(sequences):
        seq = torch.tensor(seq)
        inputs[i, : len(seq) - 1] = seq[:-1]
        labels[i, given: len(seq) - 1] = seq[given + 1:]
    return features, inputs, labels


def make_eval_set(chapters, per_speed, seed, book=None):
    """LibriSpeech validation examples, or (with `book`) examples from a book held out of training: a narrator
    the model never heard."""
    rng = random.Random(seed)
    if book is not None:
        return [(speed, *make_book_example(book, speed, rng)) for speed in EVAL_SPEEDS for _ in range(per_speed)]
    return [(speed, *make_example(rng.choice(chapters), speed, rng)) for speed in EVAL_SPEEDS for _ in range(per_speed)]


@torch.no_grad()
def evaluate(model, processor, eval_set, device, batch=8):
    model.eval()
    heard = defaultdict(list)
    for i in range(0, len(eval_set), batch):
        part = eval_set[i:i + batch]
        features = torch.cat([features_for([a], speed, processor, tensors="pt") for speed, a, _ in part])
        with torch.autocast("cuda" if torch.cuda.is_available() else "cpu", dtype=torch.bfloat16):
            ids = model.generate(features.to(device), language="en", task="transcribe", max_new_tokens=440)
        for (speed, _, text), out in zip(part, processor.batch_decode(ids, skip_special_tokens=True)):
            heard[speed].append((text, out))
    model.train()
    scores = {}
    for speed, pairs in heard.items():
        error = jiwer.wer([normalize(t) for t, _ in pairs], [normalize(o) or "x" for _, o in pairs])
        scores[speed] = max(0.0, 1 - error)
    return scores


def write_manifest(args):
    """Everything needed to repeat this run: arguments, code, libraries, hardware and the exact data files."""
    import hashlib, platform, subprocess, sys
    import transformers

    def sha(path):
        return hashlib.sha256(open(path, "rb").read()).hexdigest()[:16]

    here = os.path.dirname(os.path.abspath(__file__))
    code = {name: sha(os.path.join(here, name)) for name in sorted(os.listdir(here)) if name.endswith(".py")}
    data = {}
    for folder in [os.path.join(args.data, "train.clean.100"), os.path.join(args.data, "validation.clean"), args.mls, args.books]:
        if folder and os.path.isdir(folder):
            data[folder] = sorted((f, os.path.getsize(os.path.join(folder, f))) for f in os.listdir(folder)
                                  if f.endswith((".parquet", ".json")))
    manifest = {
        "args": vars(args), "argv": sys.argv, "code_sha256": code,
        "python": sys.version.split()[0], "torch": torch.__version__, "transformers": transformers.__version__,
        "speechwarp": getattr(speechwarp, "__version__", "source"), "gpu": torch.cuda.get_device_name(0) if torch.cuda.is_available() else None,
        "host": platform.node(), "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "data": data,
        "pip_freeze": subprocess.run([sys.executable, "-m", "pip", "freeze"], capture_output=True, text=True).stdout.splitlines(),
    }
    with open(os.path.join(args.out, "manifest.json"), "w") as f:
        json.dump(manifest, f, indent=1)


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
    parser.add_argument("--books", help="folder made by prep_books.py: audiobooks mixed in with LibriSpeech")
    parser.add_argument("--book-share", type=float, default=0.6, help="share of training examples from the books")
    parser.add_argument("--holdout", help="book ID kept out of training and scored separately")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--max-words", type=int, default=200, help="words per example (paper_eval pieces hold ~280)")
    parser.add_argument("--floor-1x", type=float, default=0.948, help="original Whisper-small's 1x words right on the validation set")
    parser.add_argument("--floor-2x", type=float, default=0.939)
    parser.add_argument("--zoom", default="", help='zoom steps "speed:zoom:window,...", e.g. "6:2:400,10:3:266"; empty = none')
    parser.add_argument("--prompt-share", type=float, default=0.0,
                        help="share of examples whose decoder is prompted with the chapter's distinctive words")
    parser.add_argument("--train-encoder-layers", type=int, default=0,
                        help="train only the encoder front end and its first N layers; the rest is frozen and kept in "
                             "bfloat16 (weight_diff.py: speed adaptation lives in the early encoder layers). 0 = train all")
    parser.add_argument("--decoder-layers", type=int, default=0,
                        help="keep only N decoder layers, evenly spaced, first and last always (distil-whisper style "
                             "shallow decoder: the decoder is most of the GPU time); 0 = keep all")
    parser.add_argument("--freeze-encoder", action="store_true", help="train the decoder only (encoder kept as loaded)")
    parser.add_argument("--teacher", help="distil from this model's decoder (same encoder: needs --freeze-encoder and "
                                          "--model with the teacher's encoder); loss = (1-w) CE + w T^2 KL")
    parser.add_argument("--kd-weight", type=float, default=0.8)
    parser.add_argument("--kd-temp", type=float, default=2.0)
    parser.add_argument("--length-as-zoom", default="",
                        help="control: cut training pieces to the length this zoom spec would allow (e.g. cont:3.33:400) "
                             "while computing features with --zoom (e.g. none), so zoom and no-zoom see the same seconds")
    parser.add_argument("--mls", help="folder of parler-tts/mls_eng parquet (data/): train shards join training, test is scored")
    parser.add_argument("--window-mult", type=float, default=1.0, help="zoomed STFT window x this at the same hop")
    parser.add_argument("--spans", default="", help='training speed spans "low:high:weight,...", replacing SPANS, '
                                                    'e.g. to train past the top test speed')
    parser.add_argument("--transient-hold", type=float, default=0.0, help="speechwarp transient hold, seconds (needs the transient-hold build)")
    parser.add_argument("--transient-tension", type=float, default=0.5)
    parser.add_argument("--stop-at", type=int, default=0,
                        help="pause after this many steps (checkpoint saved, no DONE): rerun with a larger value to continue the same run")
    parser.add_argument("--checkpoint-minutes", type=float, default=15,
                        help="save a resumable checkpoint (trained weights, optimizer, LR schedule, step, best score) this "
                             "often; rerunning the same command resumes from it (preemption, crash, reboot). 0 = never")
    args = parser.parse_args()
    os.makedirs(args.out, exist_ok=True)
    if os.path.exists(os.path.join(args.out, "DONE")):
        print(f"{args.out} already finished (DONE); nothing to do", flush=True)
        return
    random.seed(args.seed)
    np.random.seed(args.seed)
    torch.manual_seed(args.seed)
    write_manifest(args)
    global ZOOM_AT, MAX_WORDS, LENGTH_AT, WINDOW_MULT, SPEEDUP_OPTS
    ZOOM_AT = parse_zoom(args.zoom)
    WINDOW_MULT = args.window_mult
    if args.spans:
        SPANS[:] = [tuple(float(x) for x in span.split(":")) for span in args.spans.split(",")]
    if args.transient_hold > 0:
        SPEEDUP_OPTS = {"transient_hold": args.transient_hold, "transient_tension": args.transient_tension}
    LENGTH_AT = parse_zoom(args.length_as_zoom) if args.length_as_zoom else None
    MAX_WORDS = args.max_words
    log = open(os.path.join(args.out, "log.jsonl"), "a")

    def note(**fields):
        fields["time"] = time.strftime("%H:%M:%S")
        print(json.dumps(fields), flush=True)
        log.write(json.dumps(fields) + "\n")
        log.flush()

    train = load_chapters(os.path.join(args.data, "train.clean.100"))
    valid = load_chapters(os.path.join(args.data, "validation.clean"))
    mls_test = []
    if args.mls:
        mls_train = load_mls(mls_shards(args.mls, "train"))
        # Monitored on MLS dev; MLS test is kept for the final evaluation (paper_eval.py), never looked at here.
        mls_test = load_mls(mls_shards(args.mls, "dev"))
        train += mls_train
        note(event="mls", train_chapters=len(mls_train), dev_chapters=len(mls_test))
    note(event="data", train_chapters=len(train), valid_chapters=len(valid))

    device = "cuda" if torch.cuda.is_available() else "cpu"  # cpu: only for tests (CUDA_VISIBLE_DEVICES=)
    processor = WhisperProcessor.from_pretrained(args.model, language="en", task="transcribe")
    # Weights kept in float32 (small updates are not lost); the sums run in bfloat16 under autocast.
    model = WhisperForConditionalGeneration.from_pretrained(args.model, dtype=torch.float32).to(device)  # turbo is stored in float16
    model.config.forced_decoder_ids = None
    model.generation_config.forced_decoder_ids = None
    if args.decoder_layers:
        n = len(model.model.decoder.layers)
        keep = [n - 1] if args.decoder_layers == 1 else sorted({round(i * (n - 1) / (args.decoder_layers - 1))
                                                                 for i in range(args.decoder_layers)})
        model.model.decoder.layers = torch.nn.ModuleList([model.model.decoder.layers[i] for i in keep])
        for j, layer in enumerate(model.model.decoder.layers):   # cache slots are indexed by layer
            for att in (layer.self_attn, layer.encoder_attn):
                if hasattr(att, "layer_idx"):
                    att.layer_idx = j
        model.config.decoder_layers = len(keep)
        note(event="decoder-layers", kept=keep, of=n)
    model.gradient_checkpointing_enable()
    model.config.use_cache = False
    if args.train_encoder_layers or args.freeze_encoder:
        def trained(name):
            if args.freeze_encoder:
                return not name.startswith("model.encoder.")
            m = re.match(r"model\.encoder\.layers\.(\d+)\.", name)
            return name.startswith("model.encoder.conv") or bool(m and int(m.group(1)) < args.train_encoder_layers)
        for name, p in model.named_parameters():
            p.requires_grad = trained(name)
            if not p.requires_grad:
                p.data = p.data.to(torch.bfloat16)  # frozen: half the memory, and autocast runs in bfloat16 anyway
        model.model.encoder.embed_positions.weight.data = model.model.encoder.embed_positions.weight.data.float()
        note(event="frozen", trained_params=sum(p.numel() for p in model.parameters() if p.requires_grad),
             all_params=sum(p.numel() for p in model.parameters()))

    teacher = None
    if args.teacher:
        assert args.freeze_encoder, "--teacher shares the frozen encoder's output"
        teacher = WhisperForConditionalGeneration.from_pretrained(args.teacher, dtype=torch.bfloat16).to(device).eval()
        for p in teacher.parameters():
            p.requires_grad = False
        note(event="teacher", path=args.teacher, weight=args.kd_weight, temp=args.kd_temp)

    books = load_books(args.books, skip={args.holdout}) if args.books else []
    held = None
    if args.books and args.holdout:
        held = next((b for b in load_books(args.books) if b[0] == args.holdout), None)
    note(event="books", training=[b[0] for b in books], holdout=held[0] if held else None)

    eval_set = make_eval_set(valid, args.eval_per_speed, seed=1)
    book_eval = make_eval_set(None, args.eval_per_speed, seed=2, book=held) if held else None
    mls_eval = make_eval_set(mls_test, args.eval_per_speed, seed=3) if mls_test else None

    # Normal-speed accuracy must not be traded for fast speeds: "best" is kept only if 1x and 2x stay within half a
    # point of original Whisper-small on this set (94.8%, 93.9% in round 1), and then by the mean over 4-12x.
    floor = {1: args.floor_1x, 2: args.floor_2x}
    best = {"score": -1.0}

    def save(path):  # always float32 on disk, also when frozen layers are held in bfloat16
        model.save_pretrained(path, state_dict={k: v.float() for k, v in model.state_dict().items()})

    def score_all(step):
        scores = evaluate(model, processor, eval_set, device)
        note(event="eval", step=step, words_right={str(k): round(v, 3) for k, v in scores.items()})
        keeps = all(scores.get(k, 1) >= v - 0.005 for k, v in floor.items())
        fast = float(np.mean([v for k, v in scores.items() if k >= 4]))
        if step > 0 and keeps and fast > best["score"]:
            best["score"] = fast
            save(os.path.join(args.out, "best"))
            processor.save_pretrained(os.path.join(args.out, "best"))
            note(event="best", step=step, fast_mean=round(fast, 3))
        elif step > 0 and not keeps:
            note(event="rejected", step=step, reason="1x or 2x below the original model's accuracy")
        if book_eval:
            note(event="eval_book", step=step, words_right={str(k): round(v, 3) for k, v in evaluate(model, processor, book_eval, device).items()})
        if mls_eval:
            note(event="eval_mls_dev", step=step, words_right={str(k): round(v, 3) for k, v in evaluate(model, processor, mls_eval, device).items()})

    trained = [p for p in model.parameters() if p.requires_grad]
    optimizer = torch.optim.AdamW(trained, lr=args.lr, weight_decay=0.01)
    warmup = 300

    def rate_at(step):
        if step < warmup:
            return step / warmup
        return 0.5 * (1 + math.cos(math.pi * (step - warmup) / max(1, args.steps - warmup)))

    scheduler = torch.optim.lr_scheduler.LambdaLR(optimizer, rate_at)
    ckpt_dir = os.path.join(args.out, "checkpoint")
    step, minutes_before = 0, 0.0
    if os.path.exists(os.path.join(ckpt_dir, "state.pt")):
        state = torch.load(os.path.join(ckpt_dir, "state.pt"), map_location=device, weights_only=False)
        missing = set(state["weights"]) - {n for n, _ in model.named_parameters()}
        assert not missing, f"checkpoint has unknown weights: {sorted(missing)[:3]}"
        with torch.no_grad():
            for name, p in model.named_parameters():
                if name in state["weights"]:
                    p.copy_(state["weights"][name])
        optimizer.load_state_dict(state["optimizer"])
        scheduler.load_state_dict(state["scheduler"])
        step, best["score"], minutes_before = state["step"], state["best"], state["minutes"]
        for mod, s in (("random", state["rng"][0]), ("numpy", state["rng"][1])):
            (random.setstate if mod == "random" else np.random.set_state)(s)
        torch.set_rng_state(state["rng"][2].cpu())
        if state["rng"][3] is not None and torch.cuda.is_available():
            torch.cuda.set_rng_state(state["rng"][3].cpu())
        del state
        note(event="resumed", step=step, best=round(best["score"], 4))
    else:
        score_all(0)

    def checkpoint():
        """Only the trained weights (frozen ones are the pretrained model's), written to a temp dir then renamed, so a
        kill mid-save leaves the previous checkpoint intact."""
        tmp = ckpt_dir + ".tmp"
        shutil.rmtree(tmp, ignore_errors=True)
        os.makedirs(tmp)
        torch.save({"weights": {n: p.detach() for n, p in model.named_parameters() if p.requires_grad},
                    "optimizer": optimizer.state_dict(), "scheduler": scheduler.state_dict(), "step": step,
                    "best": best["score"], "minutes": minutes_before + (time.time() - started) / 60,
                    "rng": (random.getstate(), np.random.get_state(), torch.get_rng_state(),
                            torch.cuda.get_rng_state() if torch.cuda.is_available() else None)},
                   os.path.join(tmp, "state.pt"))
        shutil.rmtree(ckpt_dir, ignore_errors=True)
        os.rename(tmp, ckpt_dir)
        note(event="checkpoint", step=step)

    # A resumed run draws a fresh data stream (seed shifted by the step reached), so it does not replay the batches
    # it already trained on; the stream is still determined by seed and resume step alone.
    loader = DataLoader(SpedUp(train, processor, seed=args.seed + 1000003 * step, books=books, book_share=args.book_share if books else 0,
                               prompt_share=args.prompt_share),
                        batch_size=args.batch, num_workers=args.workers,
                        collate_fn=lambda b: collate(b, processor.tokenizer.pad_token_id), prefetch_factor=4,
                        multiprocessing_context="fork")  # Linux's default; also lets the Mac run it (spawn can't pickle)
    model.train()
    started, losses, last_ckpt = time.time(), [], time.time()
    batches = iter(loader)
    while step < args.steps:
        for _ in range(args.accumulate):
            batch = next(batches)
            if len(batch) == 3:  # prompted: decoder inputs given explicitly
                features, inputs, labels = batch
                with torch.autocast("cuda" if torch.cuda.is_available() else "cpu", dtype=torch.bfloat16):
                    loss = model(input_features=features.to(device), decoder_input_ids=inputs.to(device),
                                 labels=labels.to(device)).loss / args.accumulate
            else:
                features, labels = batch
                labels = labels.to(device)
                # The model puts the start-of-transcript token in front itself: drop the tokenizer's copy.
                if (labels[:, 0] == model.config.decoder_start_token_id).all():
                    labels = labels[:, 1:]
                with torch.autocast("cuda" if torch.cuda.is_available() else "cpu", dtype=torch.bfloat16):
                    if teacher is None:
                        loss = model(input_features=features.to(device), labels=labels).loss / args.accumulate
                    else:   # one encoder pass (frozen, shared), student and teacher decoders on the same labels
                        with torch.no_grad():
                            enc = model.model.encoder(features.to(device)).last_hidden_state
                            t_logits = teacher(encoder_outputs=(enc,), labels=labels).logits
                        out = model(encoder_outputs=(enc,), labels=labels)
                        T, mask = args.kd_temp, labels != -100
                        s_rows, t_rows = out.logits[mask], t_logits[mask]       # valid positions only: [N, vocab]
                        del t_logits
                        kl = 0.0
                        for c in range(0, s_rows.shape[0], 256):               # chunks: full-vocab fp32 is large
                            kl = kl + torch.nn.functional.kl_div(
                                torch.log_softmax(s_rows[c:c + 256].float() / T, -1),
                                torch.log_softmax(t_rows[c:c + 256].float() / T, -1), log_target=True,
                                reduction="sum")
                        kl = kl / max(1, s_rows.shape[0]) * T * T
                        loss = ((1 - args.kd_weight) * out.loss + args.kd_weight * kl) / args.accumulate
            loss.backward()
            losses.append(loss.item() * args.accumulate)
        torch.nn.utils.clip_grad_norm_([p for p in model.parameters() if p.requires_grad], 1.0)
        optimizer.step()
        scheduler.step()
        optimizer.zero_grad(set_to_none=True)
        step += 1
        if step % 50 == 0:
            note(event="train", step=step, loss=round(float(np.mean(losses[-100:])), 4), lr=scheduler.get_last_lr()[0],
                 minutes=round(minutes_before + (time.time() - started) / 60, 1))
        if step % args.eval_every == 0 or step == args.steps:
            score_all(step)
            save(os.path.join(args.out, "latest"))
            processor.save_pretrained(os.path.join(args.out, "latest"))
        if args.checkpoint_minutes and step < args.steps and time.time() - last_ckpt >= 60 * args.checkpoint_minutes:
            model.eval()  # no-op for the weights; keeps the checkpoint's view identical to eval-time saves
            checkpoint()
            model.train()
            last_ckpt = time.time()
        if args.stop_at and step >= args.stop_at and step < args.steps:
            model.eval()
            checkpoint()
            note(event="paused", step=step)
            return
    open(os.path.join(args.out, "DONE"), "w").write(time.strftime("%Y-%m-%d %H:%M:%S\n"))
    shutil.rmtree(ckpt_dir, ignore_errors=True)  # finished: latest/ and best/ hold everything still needed


if __name__ == "__main__":
    main()
