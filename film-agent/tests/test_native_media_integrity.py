"""Regression for picture/audio transformations in the production film path."""
from pathlib import Path
from subprocess import run
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
sys.path.insert(0, str(ROOT / 'infinite_canvas' / 'backend'))

import dsw_film_agent as agent
from film_picture_splice import stream_hash
from film_timeline_patch import encode_picture
from media_harness_shared.frames import decoded_frame_hashes
from media_segments import fingerprint, probe_json


def render(path, *, hue=0, frames=24):
    run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=1536x864:r=24:d=1',
         '-f', 'lavfi', '-i', 'sine=r=32000:d=1', '-vf', f'hue=h={hue}',
         '-t', f'{frames/24:.9f}', '-c:v', 'libx264', '-threads', '2', '-g', '4', '-sc_threshold', '0',
         '-pix_fmt', 'yuv420p', '-c:a', 'aac', str(path)], check=True, capture_output=True)


def test_assembly_preserves_native_pictures_and_uses_lossless_working_audio(tmp_path, monkeypatch):
    paths = [tmp_path / 'a.mp4', tmp_path / 'b.mp4']
    for index, path in enumerate(paths):
        render(path, hue=index * 90)
    monkeypatch.setattr(agent, 'ROOT', tmp_path)
    monkeypatch.setattr(agent, 'personal_file', lambda path: Path(path).resolve(strict=True))
    clips = [{'source': str(path), 'cut': [0, 1], 'sha256': fingerprint(path),
              'source_role': 'source', 'native_dialogue': False}
             for path in paths]
    assembly = agent.assemble({'segments': clips, 'mix': {'music': [], 'effects': []}}, tmp_path)
    assert assembly['duration'] == 2
    assert decoded_frame_hashes(assembly['artifact']) == sum(
        (decoded_frame_hashes(path) for path in paths), [])
    streams = probe_json(assembly['artifact'])['streams']
    assert [(s['codec_name'], s['duration']) for s in streams] == [('h264', '2.000000'), ('alac', '2.000000')]
    clips[0]['source_role'] = 'preview'
    with pytest.raises(ValueError, match='预览仅供取证'):
        agent.assemble({'segments': clips, 'mix': {'music': [], 'effects': []}}, tmp_path)


def test_four_frame_patch_preserves_unaffected_frames_audio_and_rejects_unsafe_boundary(tmp_path):
    base, insert, target = [tmp_path / f'{name}.mp4' for name in ('base', 'insert', 'target')]
    render(base)
    render(insert, hue=90)
    proof = encode_picture(base, insert, {'timeline_frames': [8, 12], 'source_frames': [5, 9]}, 24, target)
    before, after = map(decoded_frame_hashes, (base, target))
    assert proof['exact_outside_frames'] == 20
    assert after[:8] == before[:8] and after[12:] == before[12:]
    assert all(a != b for a, b in zip(before[8:12], after[8:12], strict=True))
    assert stream_hash(target, '0:a:0') == stream_hash(base, '0:a:0')
    never_written = tmp_path / 'out-of-boundary.mp4'
    with pytest.raises(ValueError, match=r'相邻边界为 \[8, 16\)'):
        encode_picture(base, insert, {'timeline_frames': [10, 14], 'source_frames': [5, 9]}, 24, never_written)
    assert not never_written.exists()


def test_production_take_rejects_an_h3_preview_even_at_delivery_dimensions():
    import sqlite3
    from film_project import production_take

    with sqlite3.connect(':memory:') as db:
        db.row_factory = sqlite3.Row
        db.execute('create table jobs (id, project, state, kind, inputs, result)')
        rows = [('preview', 'fixture', 'completed', 'render',
                 '{"quality":"preview","size":"1536x864"}', None),
                ('master', 'fixture', 'completed', 'render',
                 '{"quality":"final","size":"1536x864"}', None)]
        db.executemany('insert into jobs values (?,?,?,?,?,?)', rows)
        with pytest.raises(ValueError, match='正式档位回片'):
            production_take(db, 'fixture', 'preview')
        assert production_take(db, 'fixture', 'master')['id'] == 'master'
