"""Time one Whisper decoder step (fastdec, CUDA graph) against batch size and encoder frames, to see whether the
decoder is bound by memory traffic (cross-attention keys/values = layers x batch x frames x d_model, read every step).

    cd ~/speedwhisper && .venv/bin/python stepbench.py --model runs/grid-s4-to20/latest >> results/stepbench.jsonl
"""
import argparse, json, sys, os, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import torch
from transformers import WhisperForConditionalGeneration
from fastdec import FastDecoder

ap = argparse.ArgumentParser()
ap.add_argument("--model", default="openai/whisper-small")
ap.add_argument("--steps", type=int, default=200)
args = ap.parse_args()
model = WhisperForConditionalGeneration.from_pretrained(args.model, torch_dtype=torch.float16).cuda().eval()
C, L = model.config.d_model, model.config.decoder_layers
for graphs in (True, False):
    for B in (8, 32, 64):
        for S in (375, 750, 1500):
            dec = FastDecoder(model, batch=B, graphs=graphs)
            enc = torch.randn(B, S, C, device="cuda", dtype=torch.float16)
            dec.decode_encoded(enc, fixed_steps=20)              # warm-up + capture
            torch.cuda.synchronize(); t0 = time.perf_counter()
            dec.decode_encoded(enc, fixed_steps=args.steps)
            torch.cuda.synchronize(); ms = (time.perf_counter() - t0) / args.steps * 1000
            cross_gb = 2 * L * B * S * C * 2 / 1e9
            self_gb = 2 * L * B * dec.T * C * 2 / 1e9
            print(json.dumps(dict(model=args.model, graphs=graphs, batch=B, frames=S, ms_per_step=round(ms, 2),
                                  cross_kv_gb=round(cross_gb, 3), self_kv_gb=round(self_gb, 3),
                                  implied_gb_s=round((cross_gb + self_gb) / ms * 1000, 1))), flush=True)
            del dec, enc; torch.cuda.empty_cache()
