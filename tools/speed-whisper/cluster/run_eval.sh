#!/bin/bash
# Machine-agnostic speed-asr evaluation for lb-sched (Linux CPU laptops, the Mac with MPS, or a CUDA box).
# Inputs come from deb's share (Tailscale only) and are cached per machine in ~/work/speedasr-cache.
# Usage: run_eval.sh MODEL_TAR NAME ZOOM|none SETS SPEEDS [CHAPTERS]   (model tar holds one folder, "latest")
# Results: lines starting "@@RESULT " on stdout (one paper_eval jsonl row each).
set -euo pipefail
export PATH="/opt/homebrew/bin:$HOME/.local/bin:$PATH"
MODEL_TAR=$1 NAME=$2 ZOOM=$3 SETS=$4 SPEEDS=$5 CHAPTERS=${6:-40}
[ "$ZOOM" = none ] && ZOOM=""
SRC=http://100.114.229.124:8765
C=$HOME/work/speedasr-cache; mkdir -p "$C/data/librispeech/all" "$C/data/mls/data" "$C/models"
HERE=$PWD
# one setup at a time per machine (mkdir lock; a dead holder's lock is taken over)
until mkdir "$C/lock" 2>/dev/null; do
  holder=$(cat "$C/lock/pid" 2>/dev/null || true)
  if [ -n "$holder" ] && ! kill -0 "$holder" 2>/dev/null; then rm -rf "$C/lock"; else sleep 5; fi
done
echo $$ > "$C/lock/pid"; trap 'rm -rf "$C/lock"' EXIT
curl -fsS -m 30 -o "$C/SHA256SUMS" "$SRC/SHA256SUMS"
fetch() {  # fetch FILE -> $C/FILE, verified, resumable; echo 1 if it changed
  local f=$1 want; want=$(awk -v f="$f" '$2==f{print $1}' "$C/SHA256SUMS")
  [ -n "$want" ] || { echo "no $f on the share" >&2; exit 1; }
  if [ -f "$C/$f" ] && [ "$(cat "$C/$f.sha" 2>/dev/null)" = "$want" ]; then return 0; fi
  for i in 1 2 3 4 5; do curl -fsS -C - --retry 3 -o "$C/$f.part" "$SRC/$f" && break || sleep 10; done
  [ "$(shasum -a 256 "$C/$f.part" | cut -d' ' -f1)" = "$want" ] || { rm -f "$C/$f.part"; echo "bad checksum $f" >&2; exit 1; }
  mv "$C/$f.part" "$C/$f"; echo "$want" > "$C/$f.sha"; echo "fetched $f" >&2; touch "$C/$f.new"
}
fetch speechwarp-0.3.7.tar.gz
fetch librispeech-test-clean.tar
fetch mls-test.parquet
fetch "$MODEL_TAR"
if [ -e "$C/librispeech-test-clean.tar.new" ] || [ ! -d "$C/data/librispeech/all/test.clean" ]; then
  rm -rf "$C/data/librispeech/all/test.clean"; tar -C "$C/data/librispeech/all" -xf "$C/librispeech-test-clean.tar"; rm -f "$C/librispeech-test-clean.tar.new"; fi
ln -sf "$C/mls-test.parquet" "$C/data/mls/data/test-00000-of-00001.parquet"
M="$C/models/${MODEL_TAR%.tar}"
if [ -e "$C/$MODEL_TAR.new" ] || [ ! -d "$M/latest" ]; then
  rm -rf "$M"; mkdir -p "$M"; tar -C "$M" -xf "$C/$MODEL_TAR"; rm -f "$C/$MODEL_TAR.new"; fi
V="$C/venv-$(uname -s)-$(uname -m)"
if [ ! -f "$V/ready" ] || ! "$V/bin/python" -c "import torch, speechwarp" 2>/dev/null; then
  rm -rf "$V"
  if [ "$(uname -s)" = Linux ]; then   # reuse the laptops' shared CPU torch
    B=/opt/lb/venv/bin/python3; [ -x "$B" ] || B=python3
    "$B" -m venv "$V"
    sp=$("$V/bin/python" -c "import sysconfig; print(sysconfig.get_paths()['purelib'])")
    shared=$("$B" -c "import sysconfig; print(sysconfig.get_paths()['purelib'])")
    [ "$shared" != "$sp" ] && echo "$shared" > "$sp/lb-shared.pth"   # after our own packages on sys.path
    "$V/bin/python" -c "import torch" 2>/dev/null ||   # no shared torch here (e.g. deb): CPU build
      "$V/bin/pip" install -q torch --index-url https://download.pytorch.org/whl/cpu
    "$V/bin/pip" install -q "transformers==5.27.1" jiwer pyarrow soundfile "$C/speechwarp-0.3.7.tar.gz"
  else
    uv venv -q -p 3.12 "$V"
    uv pip install -q -p "$V/bin/python" torch "transformers==5.27.1" jiwer pyarrow soundfile scipy numpy "$C/speechwarp-0.3.7.tar.gz"
  fi
  "$V/bin/python" -c "import torch, transformers, jiwer, pyarrow, soundfile, speechwarp" >&2
  touch "$V/ready"
fi
rm -rf "$C/lock"; trap - EXIT
ln -sfn "$C/data" "$HERE/data"
THREADS=${THREADS:-4}; export OMP_NUM_THREADS=$THREADS MKL_NUM_THREADS=$THREADS PYTORCH_ENABLE_MPS_FALLBACK=1
echo "host $(hostname) $(uname -sm) threads $THREADS"
"$V/bin/python" -c "import torch; print('device', 'cuda' if torch.cuda.is_available() else 'mps' if torch.backends.mps.is_available() else 'cpu', torch.__version__)"
"$V/bin/python" paper_eval.py --out out.jsonl --chapters "$CHAPTERS" --sets "$SETS" --speeds "$SPEEDS" \
  --batch "${BATCH:-32}" --system "$NAME=$M/latest${ZOOM:+@$ZOOM}"
sed 's/^/@@RESULT /' out.jsonl
