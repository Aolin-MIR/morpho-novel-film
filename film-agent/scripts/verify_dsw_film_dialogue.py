"""Independently transcribe the actual H3 audio on the DSW CPU."""
import argparse
import base64
from hashlib import sha256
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
TRANSCRIBE = r"""
import base64
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from funasr import AutoModel
from funasr.utils.postprocess_utils import rich_transcription_postprocess

base = Path(sys.argv[1])
workspace = base / 'morpho-personal/projects'
if workspace.resolve(strict=True) != workspace:
    raise ValueError('Unexpected personal workspace')
recording = base64.b64decode(sys.stdin.buffer.read(), validate=True)
model = AutoModel(model=str(base / 'voice_lab/out/models/sensevoice'),
                  device='cpu', ncpu=4, disable_update=True)
with TemporaryDirectory(prefix='film-transcribe-', dir=workspace) as directory:
    wav = Path(directory) / 'sample.wav'
    wav.write_bytes(recording)
    rows = model.generate(input=str(wav), language='zh', use_itn=True, cache={}, batch_size_s=30)
    text = rich_transcription_postprocess(rows[0]['text'])
terms, expected = json.loads(sys.argv[2])
entry = {'text':text}
if terms:
    sys.path.insert(0,str(base/'morpho-personal/film-agent/code/infinite_canvas/backend'))
    from film_speech import approved_term_evidence
    from pypinyin import lazy_pinyin, Style
    entry['approved_term_evidence'] = approved_term_evidence(
        expected,text,terms,lambda words:lazy_pinyin(words,style=Style.TONE3,neutral_tone_with_five=True))
print('FILM_TRANSCRIPT ' + json.dumps(entry, ensure_ascii=True), flush=True)
"""


def verify(media, expected, start, end, control_socket, *, on_dsw=False, expect_no_dialogue=False, approved_terms=()):
    if bool(normalized_words(expected)) == expect_no_dialogue:
        raise ValueError('请选择核查具体台词或核查无对白。')
    media = media.resolve(strict=True)
    info=json.loads(subprocess.check_output(
        ['ffprobe','-v','error','-show_streams','-show_format','-of','json',str(media)],text=True,timeout=15))
    duration=float(info['format']['duration'])
    # Whole-source receipts conservatively protect all the original pauses.
    if end is None:
        end = duration
    if (not all(math.isfinite(t) for t in (start, end, duration))
            or not 0<=start<end or end-start>30
            or end>duration and not rounded_last_frame(info['streams'],duration,end)):
        raise ValueError('对白审看须在原片范围内，并且不超过 30 秒。')
    # Decode before seeking so AAC edit boundaries use decoded sample timestamps.
    args = ['ffmpeg', '-v', 'error', '-nostdin', '-xerror', '-i', str(media),
            '-ss', str(start), '-t', str(end - start)]
    wav = subprocess.run(args + ['-map', '0:a:0', '-vn', '-ac', '1', '-ar', '16000', '-f', 'wav', '-'],
                         check=True, capture_output=True, timeout=45).stdout
    if not 0 < len(wav) <= 31 * 16000 * 2:
        raise ValueError('音频为空或超过30秒。请给出实际对白镜范围。')

    runtime = ':'.join(f'{REMOTE}/{part}' for part in (
        'voice_lab/out/runtime/sensevoice', 'audio_drama/.venv/lib/python3.12/site-packages',
        'morpho-h3/tools/image-deps'))
    settings = {'CUDA_VISIBLE_DEVICES': '', 'OMP_NUM_THREADS': '4', 'HF_HUB_OFFLINE': '1',
                'TRANSFORMERS_OFFLINE': '1', 'PYTHONPATH': runtime}
    glossary=json.dumps([list(approved_terms),expected],ensure_ascii=True)
    if on_dsw:
        base = Path(REMOTE)
        own_archive=media.is_relative_to(REVIEW_ARCHIVE) and media.stat().st_uid==os.getuid()
        if base.resolve(strict=True)!=base or not (media.is_relative_to(base) or own_archive):
            raise ValueError('转写输入须来自个人工作区或个人展映归档。')
        interpreter = (base / 'morpho-h3/tools/h3-image-python').read_text().strip()
        command = ['nice', '-n', '10', interpreter, '-c', TRANSCRIBE, REMOTE, glossary]
        env = {**os.environ, **settings}
    else:
        base = shlex.quote(REMOTE)
        run = shlex.join(['-c', TRANSCRIBE, REMOTE, glossary])
        assignments = ' '.join(f'{key}={shlex.quote(value)}' for key, value in settings.items())
        remote = (f'test "$(realpath {base})" = {base} && export {assignments} && '
                  f'nice -n 10 "$(cat {base}/morpho-h3/tools/h3-image-python)" {run}')
        command = ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=7', '-o', 'StrictHostKeyChecking=yes']
        if control_socket:
            command.extend(['-S', control_socket])
        command.extend(['work_personal', remote])
        env = None
    worker = subprocess.run(command, env=env, input=base64.b64encode(wav),
                            check=True, capture_output=True, timeout=80)
    marker = 'FILM_TRANSCRIPT '
    lines = [line[len(marker):] for line in worker.stdout.decode('utf-8').splitlines() if line.startswith(marker)]
    if len(lines) != 1:
        raise ValueError('CPU转写未返回唯一结果。')
    entry = json.loads(lines[0])
    transcript = entry['text']
    term_observations = entry.get('approved_term_evidence') or []
    digest = sha256()
    with media.open('rb') as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(chunk)
    if expect_no_dialogue:
        match = 'no_dialogue_detected' if not normalized_words(transcript) else 'unexpected_speech'
    else:
        match = mandarin_word_match(expected, transcript)
        if match=='mismatch' and term_observations:
            match='approved_term_homophone'
    return {'file': media.name, 'sha256': digest.hexdigest(), 'model': 'SenseVoice',
            'start_seconds': start, 'end_seconds': end, 'expected': expected, 'transcript': transcript,
            'exact': match in {'exact','no_dialogue_detected'}, 'word_match': match,
            'expect_no_dialogue': expect_no_dialogue,'approved_term_evidence':term_observations}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('media', type=Path)
    parser.add_argument('expected')
    parser.add_argument('receipt', type=Path)
    parser.add_argument('--start', type=float, default=0)
    parser.add_argument('--end', type=float)
    parser.add_argument('--control-socket')
    parser.add_argument('--expect-no-dialogue', action='store_true')
    args = parser.parse_args()
    proof = verify(args.media, args.expected, args.start, args.end, args.control_socket,
                   expect_no_dialogue=args.expect_no_dialogue)
    result = json.dumps(proof, ensure_ascii=False, indent=2) + '\n'
    temporary = args.receipt.with_suffix('.part')
    temporary.write_text(result, encoding='utf-8')
    temporary.replace(args.receipt)
    print(result, end='')
