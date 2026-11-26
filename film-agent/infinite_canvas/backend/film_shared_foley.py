"""Search and materialize recorded effects from the authorized audiobook catalogue."""

from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from film_edges import write_receipt
from film_job_debug import run_command, save

PREFIX = 'readify-foley:'


def library_request(**query):
    configured = os.environ.get('FILM_AUDIO_DRAMA_ROOT')
    if configured:
        root = Path(configured).resolve(strict=True)
    else:
        from local_story_gateway import on_dsw
        if not on_dsw():
            return None
        root = Path(__file__).resolve().parents[5] / 'audio_drama'
    python = root / '.venv/bin/python'
    if not python.is_file():
        return None
    result = run_command([str(python), '-m', 'audio_drama.media_resources'],
                         cwd=root, env={**os.environ,'PYTHONPATH':str(root)},
                         input=json.dumps(dict(kind='sound', licensed=True, **query)),
                         text=True, capture_output=True, check=True, timeout=12)
    return json.loads(result.stdout)


def candidates(source):
    try:
        reply = library_request(query=source, limit=8)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        save('foley-library-search-failure', {'query':source,'reason':str(error)})
        return {}
    if reply is None:
        return {}
    return {PREFIX+row['id']:{key:row.get(key) for key in
                              ('tags','duration_s','license','source_url','verified_semantics')}
            for row in reply['assets']}


def resolve(ident, duration):
    if not isinstance(ident,str) or not ident.startswith(PREFIX):
        raise ValueError('录音必须引用原有的有声剧素材编号。')
    reply = library_request(asset_id=ident.removeprefix(PREFIX))
    if not reply:
        raise ValueError('有声剧持证素材来源当前不可用。')
    asset = reply['asset']
    if type(asset.get('duration_s')) not in (float,int) or not .08 <= duration <= asset['duration_s']:
        raise ValueError('实录素材长度不足，需另选录音或调整可执行长度。')
    path = Path(asset['path']).resolve(strict=True)
    payload = path.read_bytes()
    digest = sha256(payload).hexdigest()
    if asset.get('sha256') not in (None,digest):
        raise ValueError('拟音实录和登记版本不同。')
    return path, asset, digest


def materialize(ident, duration, source, out):
    recording, asset, digest = resolve(ident, duration)
    key = sha256(json.dumps([ident,duration,digest],ensure_ascii=False).encode()).hexdigest()[:24]
    target = out / f'recorded-foley-{key}.wav'
    with TemporaryDirectory(dir=out) as work:
        wav = Path(work) / target.name
        run_command(['ffmpeg','-v','error','-nostdin','-i',str(recording),'-t',str(duration),
                     '-ac','1','-ar','48000','-c:a','pcm_s16le',str(wav)],check=True,timeout=30)
        if wav.stat().st_size <= 44:
            raise ValueError('拟音截取没有产生有效音频。')
        wav.replace(target)
    write_receipt(target.with_suffix('.generation.json'), {
        'origin':'audio_drama.sound_library','asset':ident,'source':source,
        'recording_sha256':digest,'sha256':sha256(target.read_bytes()).hexdigest(),
        **{key:asset.get(key) for key in ('license','license_url','source_url','attribution')},
    })
    return target
