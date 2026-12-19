"""Final evaluation on public test sets: the only script that touches test data.

    .venv/bin/python paper_eval.py --out results/eval.jsonl \\
        --system small=openai/whisper-small \\
        --system small+zoom=openai/whisper-small@5:2:200,10:3:266 \\
        --system round2=runs/public/best@5:2:200,10:3:266 \\
        [--sets librispeech-test-clean,mls-test] [--speeds 1,1.5,...] [--chapters 40] [--seed 0]

Protocol (fixed before looking at any test result):
- Test sets: LibriSpeech test-clean (data/librispeech/all/test.clean) and MLS English test (data/mls/data/test-*):
  public, speakers disjoint from all training data.
- Per set, `--chapters` speaker-chapters are drawn with a fixed seed; from each, one continuous stretch of
  consecutive utterances of about 2 minutes (at 1x) is taken: long-form audio, as a listener hears a book.
- Each stretch is sped up (speechwarp nonlinear, the app's method, by default; --methods compares even
  speechwarp, WSOLA, phase vocoder and pitch-raising resampling) and cut into consecutive pieces of
  min(28, 100 / speed) seconds -- the same pieces for every system, short enough that no piece needs more words
  than Whisper can write (448 tokens) at any speed. A system with zoom k needs pieces of at most 30/k s; the rule
  above respects that for the zoom settings used (k=2 from 5x, k=3 from 10x).
- Transcripts are joined per stretch and scored against the reference with Whisper's EnglishTextNormalizer
  (as in the Whisper paper). Reported: corpus WER per (set, speed, system) with a 95% bootstrap interval that
  resamples stretches (so speakers, not single words, are the unit of variation).
Each result is one JSON line; existing lines are skipped, so the script can be stopped and resumed.
"""
import argparse
import glob
import json
import os
import random
import time

import jiwer
import numpy as np
import speechwarp
import torch
from transformers import WhisperForConditionalGeneration, WhisperProcessor

import train

# Dense where accuracy changes fastest (5-12x); coarse below, where every system is near its 1x accuracy.
_normalizer = None


def NORMALIZE(text):
    """Whisper's EnglishTextNormalizer, from the original openai/whisper-small tokenizer for every system: saved
    fine-tuned models lack its spelling table, and all systems must be scored by the same rules."""
    global _normalizer
    if _normalizer is None:
        from transformers import WhisperTokenizer
        _normalizer = WhisperTokenizer.from_pretrained("openai/whisper-small").normalize
    return _normalizer(text)


SPEEDS = [1, 1.5, 2, 2.5, 3, 3.5, 4, 4.5, 5, 5.5, 6, 6.5, 7, 7.5, 8, 9, 10, 11, 12]
FAST_FROM = 6  # from here, twice the stretches: errors vary most at high speed, and fast audio is cheap to run
METHODS = ["nonlinear", "even", "wsola", "phasevocoder", "resample"]


def speed_up(audio, speed, method):
    """Speech `speed` times faster by one of the compared algorithms (pitch kept, except "resample")."""
    if speed == 1:
        return audio
    if method == "nonlinear":   # speechwarp as the app plays it: pauses and steady sounds compressed most
        return speechwarp.speed_up(audio, train.RATE, speed=speed)
    if method == "even":        # speechwarp with the same rate everywhere
        return speechwarp.speed_up(audio, train.RATE, speed=speed, nonlinear=0.0)
    if method == "resample":    # faster playback, pitch raised by the same factor
        from scipy.signal import resample_poly
        from fractions import Fraction
        f = Fraction(speed).limit_denominator(100)
        return resample_poly(audio, f.denominator, f.numerator).astype(np.float32)
    import audiotsm
    import audiotsm.io.array as tsm_io

    def stretch(x, rate):
        reader, writer = tsm_io.ArrayReader(x[np.newaxis]), tsm_io.ArrayWriter(1)
        getattr(audiotsm, method)(1, speed=rate).run(reader, writer)
        return writer.data[0].astype(np.float32)
    if method == "phasevocoder":
        return stretch(audio, speed)
    if method == "wsola":
        # audiotsm's WSOLA overshoots above 2x (asked 4x, gives 6x): stages of at most 2x, measured exact.
        stages = int(np.ceil(np.log(speed) / np.log(2)))
        for _ in range(stages):
            audio = stretch(audio, speed ** (1 / stages))
        return audio
    raise SystemExit(f"unknown method {method}")
STRETCH_SECONDS = 120


def stretches(chapters, count, seed):
    """`count` stretches of consecutive utterances, ~2 min each, from distinct chapters: [(audio 16 kHz, text)]."""
    rng = random.Random(seed)
    picked = rng.sample(chapters, min(count, len(chapters)))
    out = []
    for chapter in picked:
        start = rng.randrange(max(1, len(chapter) - 10))
        audio, words, seconds = [], [], 0.0
        for audio_bytes, text in chapter[start:]:
            samples = train.decode(audio_bytes)
            audio += [samples, np.zeros(int(0.25 * train.RATE), dtype=np.float32)]
            words.append(text)
            seconds += len(samples) / train.RATE + 0.25
            if seconds >= STRETCH_SECONDS:
                break
        out.append((np.concatenate(audio), " ".join(words)))
    return out


def syllables(text):
    """English syllables in a transcript: vowel groups per word, a silent final e dropped, at least one a word."""
    import re
    total = 0
    for word in re.findall(r"[a-z']+", text.lower()):
        groups = len(re.findall(r"[aeiouy]+", word))
        if word.endswith("e") and not word.endswith(("le", "ee")) and groups > 1:
            groups -= 1
        total += max(1, groups)
    return total


def speech_seconds(audio, rate=train.RATE):
    """Seconds that hold speech: 20 ms frames within 35 dB of the loudest tenth of frames (pauses excluded)."""
    frame = int(0.02 * rate)
    frames = audio[: len(audio) // frame * frame].reshape(-1, frame)
    level = 10 * np.log10(np.mean(frames ** 2, axis=1) + 1e-12)
    return float(np.sum(level > np.percentile(level, 90) - 35) * 0.02)


def load_set(name):
    if name == "librispeech-validation":   # for choosing methods (context, zoom settings): never the test sets
        return train.load_chapters("data/librispeech/all/validation.clean")
    if name == "librispeech-test-clean":
        return train.load_chapters("data/librispeech/all/test.clean")
    if name == "librispeech-test-other":
        return train.load_chapters("data/librispeech/all/test.other")
    if name == "mls-test":
        return train.load_mls(glob.glob("data/mls/data/test-*.parquet"))
    raise SystemExit(f"unknown set {name}")


def bootstrap(errors, words, rounds=2000, seed=0):
    errors, words = np.array(errors), np.array(words)
    rng = np.random.default_rng(seed)
    picks = rng.integers(0, len(errors), (rounds, len(errors)))
    wer = errors[picks].sum(1) / words[picks].sum(1)
    return float(np.percentile(wer, 2.5)), float(np.percentile(wer, 97.5))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--system", action="append", required=True, help="name=model[@zoom spec]")
    parser.add_argument("--sets", default="librispeech-test-clean,mls-test")
    parser.add_argument("--speeds", default=",".join(map(str, SPEEDS)))
    parser.add_argument("--chapters", type=int, default=40)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--batch", type=int, default=32, help="pieces per GPU call (from all stretches)")
    parser.add_argument("--device", default="cuda" if torch.cuda.is_available() else "mps")
    parser.add_argument("--methods", default="nonlinear", help=",".join(METHODS))
    args = parser.parse_args()
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    done = set()
    if os.path.exists(args.out):
        done = {(r["set"], r["system"], r["speed"], r.get("method", "nonlinear")) for r in map(json.loads, open(args.out))}  # system labels include "#ctx" variants
    speeds = [float(s) for s in args.speeds.split(",")]

    # One draw of 2 x chapters per set: speeds below FAST_FROM use the first half, faster speeds all of it.
    data = {name: stretches(load_set(name), 2 * args.chapters, args.seed) for name in args.sets.split(",")}
    for name, items in data.items():
        print(f"{name}: {len(items)} stretches, {sum(len(a) for a, _ in items) / train.RATE / 60:.0f} min", flush=True)

    for system in args.system:
        label, _, spec = system.partition("=")
        spec, _, flags = spec.partition("#")   # "#ctx": each piece is prompted with the transcript so far
        context = "ctx" in flags.split(",")
        path, _, zoom = spec.partition("@")
        train.ZOOM_AT = train.parse_zoom(zoom)
        processor = WhisperProcessor.from_pretrained(path)
        model = WhisperForConditionalGeneration.from_pretrained(path, torch_dtype=torch.float16).to(args.device).eval()
        normalize = NORMALIZE  # the same for every system
        for set_name, items in data.items():
            for method, speed in [(m, sp) for m in args.methods.split(",") for sp in speeds]:
                if (set_name, label, speed, method) in done or (speed == 1 and method != args.methods.split(",")[0]):
                    continue  # 1x is the same audio whatever the method
                piece = min(28.0, 100.0 / speed)
                chosen = items if speed >= FAST_FROM else items[: args.chapters]
                started = time.time()
                errors, words, generated, before, after = [], [], 0, 0, 0
                syll, talk = 0, 0.0
                # Speed up and cut every stretch first, then recognise pieces from all stretches together in
                # length-sorted batches (one stretch alone gives ~2 pieces at 12x: the GPU sat mostly idle).
                cut, references = [], []
                for audio, reference in chosen:
                    fast = speed_up(audio, speed, method)
                    before, after = before + len(audio), after + len(fast)
                    syll, talk = syll + syllables(reference), talk + speech_seconds(fast)
                    step = int(piece * train.RATE)
                    cut.append([fast[i:i + step] for i in range(0, len(fast), step)])
                    references.append(reference)
                heard = [[""] * len(pieces) for pieces in cut]
                if context:
                    # One piece at a time per stretch, each prompted with the last ~200 characters already heard:
                    # the decoder can use the story so far, as a listener does. Same audio, no extra pieces.
                    for n, pieces in enumerate(cut):
                        for i, one in enumerate(pieces):
                            features = train.features_for([one], speed, processor, tensors="pt").to(args.device, torch.float16)
                            so_far = " ".join(heard[n][:i])[-200:].strip()
                            prompt = processor.get_prompt_ids(so_far) if so_far else []
                            extra = {"prompt_ids": torch.tensor(prompt, device=args.device)} if so_far else {}
                            # The prompt shares the decoder's 448 positions: give the transcript all that is left.
                            room = 448 - len(prompt) - 8
                            with torch.no_grad():
                                ids = model.generate(features, language="en", task="transcribe", max_new_tokens=room, **extra)
                            generated += int((ids != processor.tokenizer.pad_token_id).sum())
                            text = processor.batch_decode(ids, skip_special_tokens=True)[0]
                            if so_far and text.strip().startswith(so_far[:40]):
                                text = text.strip()[len(so_far):]  # some versions echo the prompt
                            heard[n][i] = text
                else:
                    order = sorted(((n, i) for n, pieces in enumerate(cut) for i in range(len(pieces))),
                                   key=lambda ni: len(cut[ni[0]][ni[1]]))
                    for b in range(0, len(order), args.batch):
                        group = order[b:b + args.batch]
                        features = train.features_for([cut[n][i] for n, i in group], speed, processor, tensors="pt").to(args.device, torch.float16)
                        with torch.no_grad():
                            ids = model.generate(features, language="en", task="transcribe", max_new_tokens=440)
                        generated += int((ids != processor.tokenizer.pad_token_id).sum())
                        for (n, i), text in zip(group, processor.batch_decode(ids, skip_special_tokens=True)):
                            heard[n][i] = text
                for n, reference in enumerate(references):
                    ref, hyp = normalize(reference), normalize(" ".join(heard[n])) or "x"
                    m = jiwer.process_words(ref, hyp)
                    errors.append(m.substitutions + m.deletions + m.insertions)
                    words.append(m.hits + m.substitutions + m.deletions)
                low, high = bootstrap(errors, words, seed=args.seed)
                row = dict(set=set_name, system=label, model=path, zoom=zoom or None, speed=speed, method=method, measured_speed=round(before / after, 3),
                           syllables_per_second=round(syll / (after / train.RATE), 2), articulation_rate=round(syll / max(talk, 1e-6), 2),
                           context=context,
                           wer=round(sum(errors) / sum(words), 4), wer_low=round(low, 4), wer_high=round(high, 4),
                           words=int(sum(words)), stretches=len(chosen), piece_seconds=round(piece, 2),
                           gpu_seconds=round(time.time() - started, 1), tokens=generated, seed=args.seed)
                print(json.dumps(row), flush=True)
                with open(args.out, "a") as f:
                    f.write(json.dumps(row) + "\n")
        del model
        torch.cuda.empty_cache()


if __name__ == "__main__":
    main()
