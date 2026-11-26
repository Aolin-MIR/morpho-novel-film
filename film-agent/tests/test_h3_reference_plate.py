from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import sys
import tarfile
from unittest.mock import patch

import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import dispatch_dsw_film_batch as batch
from h3_reference_plate import derive_plate


def test_partial_ref_is_in_camera_order_and_the_staged_bytes_match_the_receipt(tmp_path):
    source = tmp_path / 'actual-scene.png'
    image = Image.new('RGB', (12, 6), 'white')
    image.putpixel((7, 4), (45, 80, 130))
    image.save(source)
    spec = {'source': str(source), 'sha256': sha256(source.read_bytes()).hexdigest(), 'crop_xywh': [6, 3, 3, 2]}
    slate, manifest = tmp_path / 'slate.json', tmp_path / 'readback.json'
    contract = {'pictures': [{'role': 'character', 'use': 'coat'}, {'role': 'location', 'use': 'brick'}],
                'style': 'soft cold light', 'opening': 'she waits', 'action': 'she walks', 'camera': 'wide',
                'outcome': 'she is outside', 'soundscape': 'the sound of shoes'}
    slate.write_text(json.dumps([{'shot': 'SHOT-01', 'contract': contract,
                                  'references': [str(source), spec], 'project': 'sample-test', 'lane': 'video',
                                  'duration': 6, 'output': '/mnt/e/speed/book-previews/test-only.mp4'}]))
    def record_bundle(command, *, stdin, **_):
        with tarfile.open(fileobj=stdin) as archive:
            return {member.name: archive.extractfile(member).read() for member in archive}
    staged = {}
    def stage(*args, **kwargs):
        staged.update(record_bundle(*args, **kwargs))
    job_id = 'a' * 24
    with patch.object(batch.subprocess, 'run', side_effect=stage),          patch.object(batch.subprocess, 'check_output', return_value=job_id.encode()) as submit,          patch.object(batch, 'publish_records') as published:
        batch.dispatch(slate, manifest)
    paths = json.loads(submit.call_args.kwargs['input'])['inputs']['references']
    history = published.call_args.args[0][job_id]['reference_lineage']
    assert paths[0].endswith(spec['sha256'] + '.png')
    assert history == [{'picture': 2, 'source': source.name, 'source_sha256': spec['sha256'],
                        'crop_xywh': spec['crop_xywh'], 'plate_sha256': Path(paths[1]).stem}]
    data = staged[Path(paths[1]).name]
    assert sha256(data).hexdigest() == history[0]['plate_sha256']
    with Image.open(BytesIO(data)) as plate:
        assert plate.size == (3, 2)
        assert plate.getpixel((1, 1)) == (45, 80, 130)
    with pytest.raises(ValueError, match='版本'):
        derive_plate({**spec, 'sha256': '0' * 64})
    with pytest.raises(ValueError, match='画面'):
        derive_plate({**spec, 'crop_xywh': [10, 4, 3, 2]})


def test_video_handoff_frame_stays_in_the_approved_half_open_interval(tmp_path):
    source = tmp_path / 'reviewed.mp4'
    source.write_bytes(b'test provenance')
    spec = {'source': str(source), 'sha256': sha256(source.read_bytes()).hexdigest(),
            'crop_xywh': [0, 0, 8, 6], 'frame': 11, 'approved_frames': [8, 12]}
    data = BytesIO()
    Image.new('RGB', (8, 6)).save(data, format='PNG')
    with patch('h3_reference_plate.subprocess.check_output', return_value=data.getvalue()) as decode:
        _, source_record = derive_plate(spec)
        assert source_record['frame'] == 11
        assert source_record['approved_frames'] == [8, 12]
        assert 'trim=start_frame=11:end_frame=12' in decode.call_args.args[0]
        with pytest.raises(ValueError, match='已确认的可用帧'):
            derive_plate({**spec, 'frame': 12})
        with pytest.raises(ValueError, match='已确认的可用帧'):
            derive_plate({**spec, 'frame': 7})
        assert decode.call_count == 1
