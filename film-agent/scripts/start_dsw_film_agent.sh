#!/usr/bin/env bash
set -euo pipefail
umask 077

root=/mnt/AIRSSD/user_workspace/liaolin2/morpho-personal/film-agent
agent="$root/code/scripts/dsw_film_agent.py"
launcher="$root/code/scripts/dsw_h3_start.sh"
test "$(id -un)" = liaolin2
test "$(realpath -e "$root")" = "$root"
test -f "$agent"
test -f "$launcher"

gpu_slots=(1)
case "$#:${1:-}" in
    0:) unset MORPHO_FILM_APPROVED_H3_GPU4 ;;
    1:--use-approved-h3-gpu4)
        export MORPHO_FILM_APPROVED_H3_GPU4=1
        gpu_slots+=(4)
        ;;
    *) printf '用法: %s [--use-approved-h3-gpu4]\n' "$0" >&2; exit 2 ;;
esac
if [[ -f "$root/manual-queue-pause.json" ]]; then
    printf '电影工作队列处于手动暂停状态。\n' >&2
    exit 1
fi

# Workers import these lazily. Check the deployed modules together before accepting work.
PYTHONPATH="$root/code/scripts:$root/code/infinite_canvas/backend" /usr/bin/python3 - <<'PYCODE'
import dsw_film_agent
import film_case_learning
import film_continuation
import film_project_delivery
from inspect import signature
import film_story_bridge
import local_story_gateway
import novel_film
import render_h3_pilot
import sceneweave_film
from verify_dsw_film_dialogue import verify

assert callable(novel_film.generate)
assert callable(render_h3_pilot.main)
assert callable(film_story_bridge.adapt)
assert callable(film_continuation.start)
assert "expect_no_dialogue" in signature(verify).parameters
PYCODE

# Those sessions belong to the previous single-worker layout.
for old in morpho-agent-video morpho-agent-video-alt; do
    if tmux has-session -t "=$old" 2>/dev/null; then
        printf 'Drain the legacy worker before starting the shared queue. Session %s\n' "$old" >&2
        exit 1
    fi
done

image_session=morpho-film-image-gpu0
if ! tmux has-session -t "=$image_session" 2>/dev/null; then
    image_home="$(dirname -- "$(dirname -- "$root")")/book-video"
    image_launcher="$image_home/workflow/start-local-image.sh"
    tmux new-session -d -s "$image_session" -c "$image_home" bash -c \
        'log=$1; shift; exec "$@" >> "$log" 2>&1' film-h3 "$root/h3/gpu-0-image-service.log" \
        env BOOK_VIDEO_H3_VRAM_MIB=65536 BOOK_VIDEO_IMAGE_PORT=8797 \
        "BOOK_VIDEO_H3_PID_FILE=$image_home/.cache/local-image/film-gpu0.pid" bash "$image_launcher" 0
fi

for lane in cpu research text text-repair planning planning-parallel planning-third planning-independent planning-redesign planning-redesign-alt picture project production-control assets mix narration case-learning; do
    session="morpho-agent-$lane"
    if ! tmux has-session -t "=$session" 2>/dev/null; then
        tmux new-session -d -s "$session" -c "$root" /usr/bin/python3 "$agent" work "$lane"
    fi
done

for gpu in "${gpu_slots[@]}"; do
    port="$(bash "$launcher" "$gpu" --port)"
    session="morpho-h3-gpu$gpu"
    if curl --noproxy '*' -fsS -m 3 "http://127.0.0.1:$port/queue" >/dev/null 2>&1; then
        if ! /usr/bin/python3 - "$gpu" "$port" <<'PY'
import os
from pathlib import Path
import sys

gpu, port = sys.argv[1:]
for candidate in Path('/proc').glob('[0-9]*'):
    try:
        if candidate.stat().st_uid != os.getuid():
            continue
        args = (candidate / 'cmdline').read_bytes().split(b'\0')
        if len(args) < 2 or not args[1].endswith(b'/morpho-h3/ComfyUI/main.py'):
            continue
        chosen_port = args[args.index(b'--port') + 1] if b'--port' in args else b''
        if chosen_port == port.encode() and f'CUDA_VISIBLE_DEVICES={gpu}'.encode() in (
                candidate / 'environ').read_bytes().split(b'\0'):
            break
    except (OSError, IndexError):
        continue
else:
    sys.exit('The listener does not match the personal H3 service on this GPU.')
PY
        then
            exit 1
        fi
    elif ! tmux has-session -t "=$session" 2>/dev/null; then
        tmux new-session -d -s "$session" -c "$root" bash "$launcher" "$gpu"
    fi
    worker="morpho-agent-video-gpu$gpu"
    if ! tmux has-session -t "=$worker" 2>/dev/null; then
        tmux new-session -d -s "$worker" -c "$root" \
            env "MORPHO_FILM_APPROVED_H3_GPU4=${MORPHO_FILM_APPROVED_H3_GPU4:-0}" \
            /usr/bin/python3 "$agent" work video --gpu "$gpu"
    fi
done
/usr/bin/python3 "$agent" gpu-status
