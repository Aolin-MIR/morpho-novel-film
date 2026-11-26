"""Independently transcribe the actual H3 audio on DSW."""
import argparse
import base64
import json
import math
import os
from pathlib import Path
import shlex
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'infinite_canvas' / 'backend'))
from film_speech import mandarin_word_match, normalized_words
from media_segments import rounded_last_frame

REMOTE = '/mnt/AIRSSD/user_workspace/liaolin2'
REVIEW_ARCHIVE=Path('/mnt/AIRHDD/user_workspace/liaolin2/morpho-film-screenings')
# Use the shared package in the canonical DSW workspace or the adjacent WSL source.
_DSW_PERSONAL = Path(REMOTE)
_SHARED_SOURCE = _DSW_PERSONAL if _DSW_PERSONAL.is_dir() else Path(__file__).resolve().parents[3] / 'book-video-agent'
sys.path.insert(0, str(_SHARED_SOURCE))

from media_harness_shared.media_io import file_sha256, local_media_input, media_tool, probe_json, source_signature


def verify(media, expected, start, end, control_socket, *, on_dsw=False, expect_no_dialogue=False, approved_terms=(), gpu=None):
    if gpu is not None and (not on_dsw or type(gpu) is not int or gpu not in (0, 1)):
        raise ValueError('只能在 DSW 本地明确指定物理 GPU 0 或 1。')
    if bool(normalized_words(expected)) == expect_no_dialogue:
        raise ValueError('请选择核查具体台词或核查无对白。')
    media = media.resolve(strict=True)
    if not media.is_file():
        raise ValueError('转写须使用实际媒体文件。')
    if on_dsw:
        base = Path(REMOTE)
        own_archive = media.is_relative_to(REVIEW_ARCHIVE) and media.stat().st_uid == os.getuid()
        if base.resolve(strict=True) != base or not (media.is_relative_to(base) or own_archive):
            raise ValueError('转写输入须来自个人工作区或个人展映归档。')
    signature = source_signature(media)
    source_options = local_media_input(media)
    info = probe_json(media, text=True, timeout=15, executable=media_tool('ffprobe'),
                      input_options=source_options)
    duration=float(info['format']['duration'])
    # Whole-source receipts conservatively protect all the original pauses.
    if end is None:
        end = duration
    if (not all(math.isfinite(t) for t in (start, end, duration))
            or not 0<=start<end or end-start>30
            or end>duration and not rounded_last_frame(info['streams'],duration,end)):
        raise ValueError('对白审看须在原片范围内，并且不超过 30 秒。')
    # Decode before seeking so AAC edit boundaries use decoded sample timestamps.
    args = [media_tool('ffmpeg'), '-v', 'error', '-nostdin', '-xerror', *source_options, '-i', str(media),
            '-ss', str(start), '-t', str(end - start)]
    wav = subprocess.run(args + ['-map', '0:a:0', '-vn', '-ac', '1', '-ar', '16000', '-f', 'wav', '-'],
                         check=True, capture_output=True, timeout=45).stdout
    if not 0 < len(wav) <= 31 * 16000 * 2:
        raise ValueError('音频为空或超过30秒。请给出实际对白镜范围。')

    digest = file_sha256(media)
    if signature != source_signature(media):
        raise ValueError('音频源在探测和解码期间已变化。')
    glossary = json.dumps([list(approved_terms), expected], ensure_ascii=True)
    encoded = base64.b64encode(wav)
    if on_dsw:
        from media_harness_shared.sensevoice_dsw import request, worker_command, worker_environment

        if gpu is not None:
            entry = request(gpu, {'audio': encoded.decode('ascii'), 'expected': expected,
                                  'terms': list(approved_terms)})
        else:
            env = {**os.environ, **worker_environment()}
            command = worker_command('once', glossary)
            entry = read_worker(command, env, encoded)
    else:
        base = shlex.quote(REMOTE)
        args = shlex.join(['-m', 'media_harness_shared.sensevoice_dsw', 'launch-cpu', glossary])
        remote = f'test "$(realpath {base})" = {base} && PYTHONPATH={base} python3 {args}'
        command = ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=7', '-o', 'StrictHostKeyChecking=yes']
        if control_socket:
            command.extend(['-S', control_socket])
        command.extend(['work_personal', remote])
        entry = read_worker(command, None, encoded)
    if signature != source_signature(media):
        raise ValueError('音频源在转写期间已变化。')
    transcript = entry['text']
    term_observations = entry.get('approved_term_evidence') or []
    if expect_no_dialogue:
        match = 'no_dialogue_detected' if not normalized_words(transcript) else 'unexpected_speech'
    else:
        match = mandarin_word_match(expected, transcript)
        if match=='mismatch' and term_observations:
            match='approved_term_homophone'
    return {'file': media.name, 'sha256': digest, 'model': 'SenseVoice',
            'start_seconds': start, 'end_seconds': end, 'expected': expected, 'transcript': transcript,
            'exact': match in {'exact','no_dialogue_detected'}, 'word_match': match,
            'expect_no_dialogue': expect_no_dialogue,'approved_term_evidence':term_observations}


def read_worker(command, env, audio):
    worker = subprocess.run(command, env=env, input=audio, capture_output=True, timeout=80)
    if worker.returncode:
        details = worker.stderr.decode('utf-8', errors='replace').strip()
        raise RuntimeError('SenseVoice 转写失败\n' + details[-1600:])
    marker = 'FILM_TRANSCRIPT '
    lines = [line[len(marker):] for line in worker.stdout.decode('utf-8').splitlines()
             if line.startswith(marker)]
    if len(lines) != 1:
        raise ValueError('SenseVoice 转写未返回唯一结果。')
    return json.loads(lines[0])

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('media', type=Path)
    parser.add_argument('expected')
    parser.add_argument('receipt', type=Path, nargs='?')
    parser.add_argument('--start', type=float, default=0)
    parser.add_argument('--end', type=float)
    parser.add_argument('--control-socket')
    parser.add_argument('--on-dsw', action='store_true')
    parser.add_argument('--gpu', type=int, choices=(0, 1))
    parser.add_argument('--expect-no-dialogue', action='store_true')
    args = parser.parse_args()
    proof = verify(args.media, args.expected, args.start, args.end, args.control_socket,
                   on_dsw=args.on_dsw, expect_no_dialogue=args.expect_no_dialogue, gpu=args.gpu)
    result = json.dumps(proof, ensure_ascii=False, indent=2) + '\n'
    if args.receipt is not None:
        temporary = args.receipt.with_suffix('.part')
        temporary.write_text(result, encoding='utf-8')
        temporary.replace(args.receipt)
    print(result, end='')
