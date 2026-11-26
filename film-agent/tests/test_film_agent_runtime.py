import base64
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'infinite_canvas/backend'))
import film_edges
import film_experience
import film_render


def test_definitive_shot_failure_does_not_block_ready_scenes(tmp_path):
    def shot(name, method=None):
        row = {'id': name, 'reference_ids': ['loc'], 'video_prompt': name}
        if method:
            row['direction'] = {'editorial_join': {'method': method}}
        return row

    job = {
        'id': 'scene-progress', 'phase': 'film', 'ratio': '16:9', 'config': {'provider': 'minimax'},
        'reviews': [], 'accepted_art': ['loc'], 'film_snapshot': {
            'bible': {'assets': [{'id': 'loc', 'name': '室内', 'kind': 'location'}], 'visual_style': '暖光'},
            'options': {'aspect_ratio': '16:9'}, 'film': {'kind': 'story'},
            'scenes': [{'shots': [shot('a'), shot('b')]},
                       {'shots': [shot('c', 'action-match'), shot('d')]},
                       {'shots': [shot('e'), shot('f')]}],
        },
    }
    served = []
    library = tmp_path / 'reference-library'
    library.mkdir()
    (library / 'reference.jpg').write_bytes(b'approved reference')

    def render(current, shot, path, *args):
        served.append(shot['id'])
        if shot['id'] == 'a':
            current.setdefault('failed_render_files', []).append(path.name)
            raise film_render.TakeFailed('生成失败')
        path.write_bytes(shot['id'].encode())

    verdict = {'accepted': True, 'score': 90, 'in_seconds': 0, 'out_seconds': 6, 'note': '通过'}
    with patch.object(film_render.workflow, 'ROOT', tmp_path), \
         patch.object(film_render.workflow, 'put'), \
         patch.object(film_render, 'reference_library', return_value=library), \
         patch.object(film_render, 'art', return_value=tmp_path / 'reference.jpg'), \
         patch.object(film_render, 'image_data', return_value='reference'), \
         patch.object(film_render, 'outgoing_frame', return_value='outgoing'), \
         patch.object(film_render, 'render_take', side_effect=render), \
         patch.object(film_render, 'review', return_value=verdict), \
         patch.object(film_render.openfilm_export, 'generate_plan'):
        with pytest.raises(film_render.ReviewExhausted):
            film_render.produce(job, {'video': 'test', 'judge': 'test'})
        assert served == ['a', 'a', 'e', 'f']
        assert list(job['blocked_shots']) == ['a']
        assert job['waiting_on_shots'] == {'b': 'a', 'c': 'a', 'd': 'a'}
        assert list(job['selections']) == ['e', 'f']
        assert job['selections']['e']['previous_file'] is None
        assert job['selections']['f']['previous_file'] == 'film-05-1.mp4'
        served.clear()
        with pytest.raises(film_render.ReviewExhausted):
            film_render.produce(job, {'video': 'test', 'judge': 'test'})
    assert served == []


def test_repair_evidence_requires_other_projects_and_rolls_back():
    db = sqlite3.connect(':memory:')
    trial = {'mode': 'paired', 'baseline_sha256': 'old-sha'}
    verdict = {'method': 'omni', 'accepted': True, 'note': '林地外观已隔离'}
    film_experience.record(db, 'one', 'first', '1', trial, verdict, 'new-a')
    assert not film_experience.approved(db, 'one', 'new')
    film_experience.record(db, 'one', 'second', '2', trial, verdict, 'new-b')
    assert film_experience.approved(db, 'one', 'new')
    assert not film_experience.approved(db, 'one', 'second')
    assert not film_experience.approved(db, 'two', 'new')
    failure = {'method': 'omni', 'accepted': False, 'failure_kind': film_experience.FAILURE, 'note': '背景再次串入'}
    film_experience.record(db, 'one', 'new', '3', {'mode': 'adopted'}, failure, 'new-c')
    assert not film_experience.approved(db, 'one', 'fourth')


@pytest.mark.skipif(not shutil.which('ffmpeg'), reason='FFmpeg required')
def test_actual_cut_clip_retains_audio_and_failed_judgment_evidence(tmp_path):
    media = tmp_path / 'export.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=red:s=320x180:r=24:d=2',
                    '-f', 'lavfi', '-i', 'color=blue:s=320x180:r=24:d=2',
                    '-f', 'lavfi', '-i', 'sine=frequency=330:duration=4',
                    '-filter_complex', '[0:v][1:v]concat=n=2:v=1:a=0[v]', '-map', '[v]', '-map', '2:a',
                    '-c:v', 'libx264', '-c:a', 'aac', str(media)], check=True, timeout=20)
    plan = {'method': 'reaction', 'before': '红衣人转身', 'after': '蓝衣人回应', 'reason': '将转身交给回应'}
    shots = [{'id': 'a'}, {'id': 'b', 'direction': {'editorial_join': plan}}]
    windows = [(media, (0, 2)), (media, (2, 4))]

    def judgment(content):
        assert json.loads(content[1]['text'])['film_seconds'] == 2
        assert json.loads(content[1]['text'])['cut_in_clip'] == 0.75
        assert base64.b64decode(content[2]['video_url']['url'].split(',', 1)[1])
        return {'cuts': [{'index': 1, 'accepted': False, 'evidence': '两侧只显示色块', 'fix': '重拍人物动作'}]}

    with pytest.raises(film_edges.CutRejected):
        film_edges.check_exported_cuts(media, shots, windows, tmp_path, judgment)
    receipt = json.loads((tmp_path / '逐切实剪回执.json').read_text())
    assert receipt['cuts'][0]['accepted'] is False
    clip = tmp_path / receipt['cuts'][0]['clip']
    streams = subprocess.check_output(['ffprobe', '-v', 'error', '-show_entries', 'stream=codec_type',
                                       '-of', 'csv=p=0', str(clip)], text=True, timeout=10)
    assert {'video', 'audio'} == set(streams.split())
    with pytest.raises(ValueError, match='复制'):
        film_edges.validate_distinct_cut_plans([*shots, {'id': 'c', 'direction': {'editorial_join': plan}}])


def test_worker_requeries_original_receipt_on_transport_error():
    job = {'id': 'film', 'status': 'queued', 'phase': 'film'}
    stored = MagicMock()
    stored.__enter__.return_value.execute.return_value = ('{"video":"v","judge":"j"}', None)
    redis = MagicMock()
    redis.pipeline.return_value = stored
    received = []

    def produce(current, keys):
        assert keys == {'video': 'v', 'judge': 'j'}
        if not received:
            current.update(status='running', active_take={'provider_task_id': 'same-id', 'status': 'running'})
            received.append('interrupted')
            raise film_render.ReceiptTransportError('transport')
        received.append(current['active_take']['provider_task_id'])
        current.update(status='completed')

    with patch.object(film_render.workflow, 'get', return_value=job), \
         patch.object(film_render.workflow, 'put'), \
         patch.object(film_render, 'get_redis_connection', return_value=redis), \
         patch.object(film_render, 'produce', side_effect=produce), \
         patch.object(film_render.time, 'sleep'):
        film_render.run('user', 'project', 'film')
    assert received == ['interrupted', 'same-id']
    assert job['status'] == 'completed'


def test_editorial_candidates_require_matching_evidence_and_unbroken_speech():
    from film_cut_methods import editorial_candidates, protect_native_dialogue

    assert not editorial_candidates('medium-change', ['matched_shapes', 'preserved_direction'])
    assert editorial_candidates('medium-change', ['registered_anchors', 'picture_handles'])[0]['method'] == (
        'registered-restyle')
    assert [item['method'] for item in editorial_candidates(
        'reveal', ['same_eyeline', 'visible_evidence', 'identified_source'])] == ['eyeline-inference']
    digest = 'example-source'
    proof = {'sha256': digest, 'exact': True, 'start_seconds': 5.75, 'end_seconds': 9.0}
    protect_native_dialogue((5.75, 9), digest, [proof])
    with pytest.raises(ValueError, match='截断'):
        protect_native_dialogue((6, 9), digest, [proof])
    with pytest.raises(ValueError, match='底片'):
        protect_native_dialogue((5.75, 9), 'other-source', [proof])


def test_native_h3_prompt_binds_exact_speech_to_picture_and_voice():
    from h3_prompt import compile_reference_prompt

    shot = {
        'pictures': [{'role': 'location', 'use': 'The table and linen wall'},
                     {'role': 'character', 'use': 'The elderly captain'}],
        'style': 'Dry grain and soft window light.', 'opening': 'The captain sits at the table.',
        'action': 'A token lands and settles.', 'camera': 'Focus travels from the token to his eye.',
        'outcome': 'The token stops against the table grain.',
        'soundscape': 'The wood taps once.',
        'speech': [{'picture': 2, 'at': 2.5, 'delivery': 'raises his eyes', 'text': '何不用火？'}],
        'voices': [2],
    }
    prompt = compile_reference_prompt(shot, 6, 2, 1, False)
    assert prompt.count('<d>[Chinese] 何不用火？</d>') == 1
    assert '<Audio 1> is the voice-timbre reference for <Subject 2> (S1).' in prompt
    assert 'The token stops against the table grain.' in prompt
    with pytest.raises(ValueError, match='标签'):
        compile_reference_prompt({**shot, 'camera': 'reads <d>additional line</d>'}, 6, 2, 1, False)
    with pytest.raises(ValueError, match='说话者|对白'):
        compile_reference_prompt({**shot, 'voices': [1]}, 6, 2, 1, False)


def test_edge_action_checks_geometry_before_execution():
    import film_edge_repair as edge

    choice = {'tool':'crop', 'frames':[24,96], 'crop':[100,120,832,468], 'reason':'椅子反应'}
    assert edge.validate_action(choice, 150) == ([24,96], [100,120,832,468])
    with pytest.raises(ValueError, match='连续帧'):
        edge.validate_action({**choice, 'frames':[24,152]}, 150)
    with pytest.raises(ValueError, match='构图返修'):
        edge.validate_action({**choice, 'crop':[100,120,640,360]}, 150)
    assert edge.validate_action({'tool':'hold','reason':'没有可读的接触'},150) is None


@pytest.mark.skipif(not shutil.which('ffmpeg'), reason='FFmpeg required')
def test_edge_preview_exports_the_exact_two_source_windows(tmp_path):
    import film_edge_repair as edge

    left = tmp_path/'left.mp4'
    right = tmp_path/'right.mp4'
    output = tmp_path/'preview.mp4'
    for path, color in ((left, 'red'), (right, 'blue')):
        subprocess.run(['ffmpeg','-v','error','-nostdin',
                        '-f','lavfi','-i',f'color={color}:s=1536x864:r=24:d=3',
                        '-f','lavfi','-i','sine=frequency=660:duration=3',
                        '-threads','2','-c:v','libx264','-preset','ultrafast','-c:a','aac', str(path)],
                        check=True, capture_output=True, timeout=20)
    edge.preview(left, right, 30, 72, [18,54], [100,120,832,468], output)
    result = subprocess.check_output(['ffprobe', '-v','error','-select_streams','v:0','-show_entries',
                                      'stream=nb_frames,avg_frame_rate','-of','json',str(output)], text=True, timeout=5)
    video, = json.loads(result)['streams']
    assert int(video['nb_frames']) == 66 and video['avg_frame_rate'] == '24/1'


def test_held_cut_can_select_an_alternative_without_an_operator(tmp_path):
    from unittest.mock import Mock, patch
    import film_edge_repair as edge

    left = {'path': tmp_path/'left.mp4', 'sha256': 'left', 'frames': 120}
    right = {'path': tmp_path/'right.mp4', 'sha256': 'right', 'frames': 174, 'requirements': '椅子位置'}
    reference = {'sha256': 'reference', 'timeline_frames': [5, 20]}
    decisions = Mock(side_effect=[
        {'observed': '桌面道具变化', 'action': {'tool':'hold','reason':'当前构图错误'}},
        {'tool': 'crop', 'option': 1, 'reason': '可看见椅背与手的接触'},
        {'continuity':'pass','action':'pass','evidence':'实际导出看见扶与放'},
    ])
    rendered = Mock(side_effect=lambda *args: args[-1].write_bytes(b'preview'))
    with patch.object(edge, 'sample', return_value='encoded'), patch.object(edge, 'preview', rendered):
        result = edge.assess(left, reference, right, tmp_path, decisions, lambda path: {'frames': 123},
                             try_alternative=True)
    assert decisions.call_count == 3
    assert result['state'] == 'verified_candidate'
    assert result['alternative']['crop'] == [0, 0, 832, 468]
    rendered.assert_called_once()


def test_timeline_source_handles_and_protected_music(tmp_path):
    from film_timeline_access import native_index, validate_index, cut_context, align

    music = tmp_path/'score.wav'
    music.write_bytes(b'example')
    data = {'segments':[
        {'source':'left','sha256':'1'*64,'cut':[0.5,2.5],'timeline_in':0,'timeline_out':2,'native_dialogue':True},
        {'source':'right','sha256':'2'*64,'cut':[1,3],'timeline_in':2,'timeline_out':4},
    ],'mix':{'music':[{'source':str(music),'start':1.5,'duration':2,'source_in':2.0}]}}
    indexed = native_index(data, Path)
    validate_index(indexed, 96)
    context = cut_context(indexed, 48)
    assert context['outgoing']['source_frames'] == [12,60]
    assert context['incoming']['source_frames'] == [24,72]
    assert indexed['protected'][1]['timeline_frames'] == [36,84]
    assert indexed['protected'][1]['source_locator'] == str(music)
    clipped, = align([context['outgoing']], 36, 48, 24)
    assert clipped['source_frames'] == [48,60] and clipped['timeline_frames'] == [24,36]
    with pytest.raises(ValueError, match='实际切点'):
        cut_context(indexed, 45)


def test_cross_cut_rejects_candidate_if_native_audio_or_motion_fails(tmp_path):
    from unittest.mock import Mock, patch
    import film_edge_repair as edge

    left = {'path':tmp_path/'left.mp4','sha256':'left','frames':120}
    right = {'path':tmp_path/'right.mp4','sha256':'right','frames':174,'requirements':'完整动作'}
    reference = {'sha256':'reference','timeline_frames':[5,20]}
    av = {'protected_tail_frames':80,'outgoing_audio':{'exact':True,'transcript':'原声完整'}}
    decisions = Mock(side_effect=[
        {'observed':'合格候选','action':{'tool':'trim','frames':[24,72],'reason':'动作完整'}},
        {'motion':'pass','evidence':'在实际导出帧内移动并停稳'},
        {'continuity':'pass','action':'pass','objects':'retained','evidence':'画面可接'},
    ])
    with patch.object(edge,'sample',return_value='encoded'), patch.object(
            edge,'preview',side_effect=lambda *args: args[-1].write_bytes(b'preview')):
        result = edge.assess(left,reference,right,tmp_path,decisions,lambda path:{'frames':128},
                             av=av,recheck_audio=lambda *args: {'exact':False})
    assert result['state']=='held'
    assert result['temporal_verification']['motion']=='pass'
    assert not result['candidate_audio']['exact']


def test_story_bridge_keeps_complete_original_dialogue_when_reordering(tmp_path):
    from unittest.mock import Mock, patch
    import film_story_bridge as bridge
    left = tmp_path/'left.mp4'
    left.write_bytes(b'original')
    source = tmp_path/'source.mp4'
    responses = Mock(side_effect=[
        {'mode':'prepare_then_line','id':1,'frames':[50,100],'crop':None,
         'observable':'收手后拨电话','change':'先写决定再说','reason':'反应让后面的对白有起因'},
        {'causality':'pass','continuity':'pass','objects':'partial_uncertain','evidence':'角落仍有物证'},
    ])
    check = Mock(return_value={'exact':True})
    with patch.object(bridge,'sample',return_value='frame'), patch.object(
            bridge,'bridge_video',side_effect=lambda *args: args[-1].write_bytes(b'preview')):
        result = bridge.adapt(left,100,160,[{'path':source,'frames':180,'sha256':'pin'}],'原声',tmp_path,
                              responses,check,lambda _:110,reference=[0,40])
    assert result['state']=='held'
    assert result['insert_boundary']==100
    assert check.call_args.args[1:] == (50/24,110/24)
