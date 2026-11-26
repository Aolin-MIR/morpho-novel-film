"""Preserve the sound file that already worked on an exact Foley cue."""

from hashlib import sha256
import json
from pathlib import Path

from film_edges import fingerprint, write_receipt


def case_path(root, cue, shot):
    if root is None:
        return None
    payload = [cue, {key:shot.get(key) for key in ('sound','screen_action','clip_seconds')}]
    digest = sha256(json.dumps(payload,ensure_ascii=False,sort_keys=True).encode()).hexdigest()
    directory = Path(root) / 'foley-recovery'
    directory.mkdir(exist_ok=True)
    return directory / f'{digest}.json'


def approved(path):
    if path is None or not path.is_file():
        return None
    record = json.loads(path.read_text())
    asset = path.parent / record['clip']
    if (not asset.is_file() or not asset.resolve().is_relative_to(path.parent.resolve())
            or fingerprint(asset) != record['sha256']):
        return None
    return record


def materialized(path, cue):
    if path is None:
        return None
    from film_shared_foley import PREFIX, materialize
    from render_film_foley import materialize_stem

    renderer = materialize if cue['asset'].startswith(PREFIX) else materialize_stem
    audio = renderer(cue['asset'], cue['duration'], cue['source'], path.parent)
    record = {'source':cue['source'], 'asset':cue['asset'], 'duration':cue['duration'],
              'clip':audio.name, 'sha256':fingerprint(audio)}
    write_receipt(path,record)
    return record
