#!/usr/bin/env bash
set -euo pipefail
umask 077

root=/mnt/AIRSSD/user_workspace/liaolin2/morpho-personal/film-agent
python=/mnt/AIRSSD/user_workspace/liaolin2/morpho-h3/tools/python/cpython-3.12.12-linux-x86_64-gnu/bin/python3.12
test "$(id -un)" = liaolin2
test "$(realpath -e "$root")" = "$root"
runtime="$root/local-model"
mkdir -p "$runtime/cache" "$runtime/weights"
exec 9>"$runtime/prepare.lock"
flock -n 9
export CUDA_VISIBLE_DEVICES="" VLLM_NO_USAGE_STATS=1
export HF_HOME="$runtime/cache/hf" UV_CACHE_DIR="$runtime/cache/uv" XDG_CACHE_HOME="$runtime/cache"
"$python" -m venv "$runtime/venv"
"$runtime/venv/bin/python" -m pip install --no-cache-dir 'uv==0.13.9' 'huggingface_hub>=1,<2'

(
    "$runtime/venv/bin/uv" pip install --python "$runtime/venv/bin/python" --torch-backend=cu130 \
        'vllm==0.33.0' 'cuda-toolkit[nvcc]==13.0.3' 'nvidia-nvjitlink==13.0.88'
    "$runtime/venv/lib/python3.12/site-packages/nvidia/cu13/bin/nvcc" --version
    "$runtime/venv/bin/vllm" --version
) >"$runtime/prepare-engine.log" 2>&1 9>&- &
engine_pid=$!

(
    "$runtime/venv/bin/python" - "$runtime/weights" <<'PYCODE'
from pathlib import Path
import sys

from huggingface_hub import snapshot_download

root = Path(sys.argv[1])
for repo, revision, workers, patterns in (
    ('Qwen/Qwen3.8-27B-FP8', 'c3a462cc3d38cf351f3b26cbd763469eeb74ef81',
     4, ['*.safetensors', '*.json', '*.jinja', '*.model', '*.txt']),
    ('incoai/Qwen3.8-27B-DFlash2', '015e795645c74b1a0eeef3b570031fb62e769bc5',
     2, ['config.json', 'model.safetensors']),
):
    snapshot_download(repo, revision=revision, max_workers=workers, allow_patterns=patterns,
                      local_dir=root / repo.split('/')[1])
PYCODE
) >"$runtime/prepare-weights.log" 2>&1 9>&- &
weights_pid=$!

engine_rc=0
weights_rc=0
wait "$engine_pid" || engine_rc=$?
wait "$weights_pid" || weights_rc=$?
printf 'runtime=%s weights=%s\n' "$engine_rc" "$weights_rc"
test "$engine_rc:$weights_rc" = '0:0'
