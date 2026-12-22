#!/bin/bash
# On deb: put a trained run's model on the Tailscale-only eval share, half precision, for cluster/run_eval.sh.
# Usage (from ~/speedwhisper): ./publish_model.sh RUN_DIR NAME     e.g. ./publish_model.sh runs/s4-dec4kd/best s4-dec4kd
# Public-data models only: refuses any run whose manifest mentions books.
set -euo pipefail
RUN=$1 NAME=$2 SHARE=$HOME/speedasr-share
# Walk the chain of runs (each manifest's --model) and refuse if any trained on books or has no manifest.
.venv/bin/python - "$RUN" <<'PY' || exit 1
import json, os, sys
path = sys.argv[1]
while True:
    run = os.path.dirname(os.path.realpath(path))
    if path.startswith("openai/"):
        break
    man = os.path.join(run, "manifest.json")
    if not os.path.exists(man):
        sys.exit(f"refusing: no manifest for {path}")
    a = json.load(open(man))["args"]
    if a.get("books"):
        sys.exit(f"refusing: {run} trained on books ({a['books']})")
    path = a["model"]
print("public-data chain ok")
PY
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
.venv/bin/python - "$RUN" "$T/latest" <<'PY'
import sys, torch
from transformers import WhisperForConditionalGeneration as W, WhisperProcessor as P
W.from_pretrained(sys.argv[1], dtype=torch.float16).save_pretrained(sys.argv[2])
P.from_pretrained(sys.argv[1]).save_pretrained(sys.argv[2])
PY
tar -C "$T" -cf "$SHARE/model-$NAME.tar.tmp" latest
mv "$SHARE/model-$NAME.tar.tmp" "$SHARE/model-$NAME.tar"
cd "$SHARE" && sha256sum *.tar *.parquet *.tar.gz > SHA256SUMS.tmp && mv SHA256SUMS.tmp SHA256SUMS
grep " model-$NAME.tar" SHA256SUMS
