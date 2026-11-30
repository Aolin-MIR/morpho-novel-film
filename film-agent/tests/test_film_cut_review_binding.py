"""Regression tests for same-task review after the edit changes."""
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

project = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(project / 'scripts'), str(project / 'infinite_canvas/backend')]

import film_project_delivery as delivery
import film_event_review as event
from media_segments import fingerprint


def test_recut_keeps_questions_on_unchanged_windows(tmp_path):
    ids = ('intro', 'choice', 'pause', 'bridge', 'ending')
    plan = {'film': {}, 'scenes': [{'title': 'Story', 'shots': [
        {'id': shot, 'beat': shot, 'screen_action': shot, 'last_frame': shot, 'dialogue': ''}
        for shot in ids]}]}
    segments = [
        {'shot_id': shot, 'timeline_in': i * 5, 'timeline_out': (i + 1) * 5, 'sha256': shot}
        for i, shot in enumerate(ids)]
    agent = SimpleNamespace(configure_text=Mock(), json_text=json.dumps)
    original = [{'role': 'cause', 'shot': 'choice', 'question': 'Why did she leave?'},
                {'role': 'end', 'shot': 'ending', 'question': 'Who came back?'}]
    changed = {'role': 'end', 'shot': 'ending', 'question': 'When did he come back?'}
    amended = [*segments[:3], {**segments[4], 'timeline_in': 15, 'timeline_out': 20},
               {**segments[3], 'timeline_in': 20, 'timeline_out': 25}]
    with patch('local_story_gateway.generate_json', side_effect=[
        {'checks': original}, {'checks': [changed]},
    ]) as request:
        first = delivery.review_cut_context(plan, {'segments': segments}, 'scene', '')
        assert delivery.key_questions(agent, first, tmp_path) == original
        assert delivery.key_questions(agent, first, tmp_path) == original
        after = delivery.review_cut_context(plan, {'segments': amended}, 'scene', '')
        assert [clip['id'] for clip in after['actual_edit']] == ['intro', 'choice', 'pause', 'ending', 'bridge']
        assert delivery.key_questions(agent, after, tmp_path) == [original[0], changed]
        assert request.call_count == 2
        assert json.loads(request.call_args.args[0][request.call_args.args[0].index('{"film_type"'):])[
            'candidate_shots'] == ['pause', 'ending', 'bridge']
        assert delivery.key_questions(agent, after, tmp_path) == [original[0], changed]
        assert request.call_count == 2


def test_review_receipt_requires_exact_audio_and_video_of_existing_window(tmp_path):
    current = tmp_path / 'master.mp4'
    current.write_bytes(b'new master')
    review = tmp_path / 'review.json'
    old = tmp_path / 'event.mp4'
    old.write_bytes(b'verified source window')
    proof = {'frames': [24, 71], 'question': 'Review the original cue', 'finding': 'supported',
             'extractor_sha256': fingerprint(Path(event.film_timeline_access.__file__)),
             'source_sha256': 'old-master', 'clip_sha256': fingerprint(old)}
    review.write_text(json.dumps(proof))
    row = {'id': 'original-review', 'state': 'completed',
           'inputs': json.dumps({k: proof[k] for k in ('frames', 'question', 'source_sha256')})}
    request = {k: proof[k] for k in ('frames', 'question')}
    with patch.object(delivery, 'result'), patch.object(delivery, 'verified', return_value=review), \
            patch.object(event, 'extract_continuous') as extract:
        extract.side_effect = lambda _, start, stop, file: file.write_bytes(old.read_bytes())
        binding = delivery.review_window_reuse(None, row, request, current, 'current-master', tmp_path)
        assert binding == {'review_job': 'original-review', 'source_sha256': 'old-master',
                           'current_sha256': 'current-master', 'clip_sha256': fingerprint(old)}
        extract.side_effect = lambda _, start, stop, file: file.write_bytes(b'changed audio or picture')
        assert delivery.review_window_reuse(None, row, request, current, 'current-master', tmp_path) is None


def test_delivery_only_enqueues_the_review_whose_actual_window_changed(tmp_path):
    import pytest
    from film_project import Pending

    media = tmp_path / 'body.mp4'
    timeline_path = tmp_path / 'timeline.json'
    timeline_path.write_text(json.dumps({'segments':[
        {'shot_id':'a','timeline_in':2,'timeline_out':4,'native_dialogue':False},
        {'shot_id':'b','timeline_in':8,'timeline_out':12,'native_dialogue':False},
    ]}))
    selected = [{'role':'first','shot':'a','question':'What changes?'},
                {'role':'second','shot':'b','question':'What follows?'}]
    rows = {
        'unchanged': {'id':'unchanged','state':'completed','inputs':json.dumps({
            'source_sha256':'same-source','frames':[12,132],'question':'What changes?'})},
        'retimed': {'id':'retimed','state':'completed','inputs':json.dumps({
            'source_sha256':'same-source','frames':[108,276],'question':'What follows?'})},
        'new-review': {'id':'new-review','state':'queued'},
    }
    state = {'renders':{},'reused':[],'review_jobs':{'first':'unchanged','second':'retimed'},
             'review_followups':{'second':'old-second-look'}}
    prepare = Mock(return_value='new-review')
    agent = SimpleNamespace(
        probe=lambda _: {'streams':[{'codec_type':'video','avg_frame_rate':'24/1'}],
                         'format':{'duration':'15'}},
        frame_count=lambda _: 360,
    )
    with patch.object(delivery,'result',return_value={'artifact_sha256':'same-source'}), \
            patch.object(delivery,'verified',side_effect=[media,timeline_path]), \
            patch.object(delivery,'review_cut_context'), \
            patch.object(delivery,'key_questions',return_value=selected), \
            patch.object(delivery,'enqueue',prepare), \
            patch.object(delivery,'job',side_effect=lambda _db,key: rows[key]), \
            pytest.raises(Pending,match='核对正片关键因果'):
        delivery.deliver(agent,None,'project','id',{'format':'scene'},{},{},tmp_path,state)
    prepare.assert_called_once_with(agent,None,'project','review-event',{
        'source':str(media),'frames':[156,324],'question':'What follows?',
    })
    assert state['review_jobs']=={'first':'unchanged','second':'new-review'}
    assert state['review_followups']=={}
