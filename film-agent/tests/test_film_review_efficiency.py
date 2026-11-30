import io
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import pytest

project = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(project / 'scripts'), str(project / 'infinite_canvas/backend')]
import dsw_film_agent as agent
import film_event_review as review
from film_edge_repair import sample
from film_project import Pending, job
from film_production_checklist import production_order
from media_segments import fingerprint


def submit_film(monkeypatch, tmp_path, count):
    monkeypatch.setattr(agent, 'WORKSPACE', tmp_path)
    monkeypatch.setattr(agent, 'ROOT', tmp_path)
    path = tmp_path / 'plan.json'
    plan = {'film': {'kind': 'scene'}, 'bible': {'visual_medium': 'film',
            'assets': [{'id': 'door', 'kind': 'prop', 'name': 'Door'}]}, 'scenes': [
            {'shots': [{'id': f's{i}', 'reference_ids': ['door'], 'dialogue': ''}
                       for i in range(count)]}]}
    path.write_text(json.dumps(plan))
    request = {'project': 'example', 'format': 'scene', 'title': 'Door', 'plan_file': str(path)}
    monkeypatch.setattr(sys, 'argv', ['dsw_film_agent.py', 'start-film'])
    identifiers = []
    for _ in range(2):
        output = io.StringIO()
        with patch('sys.stdin', io.StringIO(json.dumps(request))), patch('sys.stdout', output):
            agent.main()
        identifiers.append(output.getvalue().strip())
    assert len(set(identifiers)) == 1
    return path, plan, identifiers[0]


@pytest.mark.parametrize('count', [1, 2])
def test_start_film_reuses_references_and_explicit_rank(tmp_path, monkeypatch, count):
    path, plan, ident = submit_film(monkeypatch, tmp_path, count)
    out = tmp_path / 'artifacts' / 'example' / ident
    out.mkdir(parents=True)
    db = agent.connection()
    try:
        row = job(db, ident)
        for _ in range(2):
            with pytest.raises(Pending, match='正在制作参考'):
                agent.execute(db, row, json.loads(row['inputs']), out)
        kinds = [r[0] for r in db.execute('select kind from jobs')]
        assert 'film-checklist-brief' not in kinds
        assert kinds.count('film-reference') == 1
        if count == 2:
            shots = {s['id']:s for s in plan['scenes'][0]['shots']}
            state = json.loads((out/'project-state.json').read_text())
            child = agent.submit(db, {'kind':'film-checklist-brief','project':'example',
                'inputs':{'production':ident,'plan':str(path),'plan_sha256':fingerprint(path)}})
            proof = out/'brief.json'
            proof.write_text(json.dumps({'production': ident,'plan_sha256':fingerprint(path),
                                  'priorities':['s1'],'items':{'s1':{'why':'door','check':'opens'}}}))
            with db:
                db.execute("update jobs set state='completed', result=? where id=?",
                    (json.dumps({'artifact': str(proof),'artifact_sha256':fingerprint(proof)}),child))
            ranked = production_order(agent,db,'example',ident,state,out,plan,path,shots)
            assert ranked == ['s1','s0'] and state['checklist_decisions']['priority']['job'] == child
            path.write_text(path.read_text()+'\n')
            ranked = production_order(agent,db,'example',ident,state,out,plan,path,shots)
            assert ranked == list(shots) and 'production_brief' not in state
            assert 'priority' not in state['checklist_decisions']
            production_order(agent,db,'example',ident,state,out,plan,path,shots)
            assert 'production_brief' not in state
    finally:
        db.close()


def media(path, clock=None):
    command = ['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=s=384x216:r=24:d=2',
               '-f','lavfi','-i','sine=frequency=800:duration=2']
    if clock == 'offset':
        command += ['-output_ts_offset','2']
    if clock == 'variable':
        command += ['-vf',r'select=not(eq(mod(n\,5)\,0))','-vsync','vfr']
    subprocess.run([*command,'-c:v','libx264','-threads','2','-pix_fmt','yuv420p',
                    '-c:a','aac',str(path)],check=True)


@pytest.mark.parametrize('clock,batch', [(None,True),('variable',False),('offset',False)])
def test_review_uses_the_same_eight_jpegs(tmp_path, clock, batch):
    clip = tmp_path/'motion.mp4'
    media(clip, clock)
    points = [0,4,9,13,18,22,27,31]
    originals = [sample(clip, p/24) for p in points]
    from media_harness_shared import frames
    with patch.object(frames,'extract_indexed_frames',wraps=frames.extract_indexed_frames) as extract:
        actual = review.review_images(clip, [3 + p for p in points], 3, tmp_path)
    assert actual == originals and extract.call_count == int(batch)
    assert all(actual) and len(set(actual)) == len(points)


def test_interrupted_review_reuses_only_bound_clip(tmp_path):
    source = tmp_path/'source.mp4'
    media(source)
    out = tmp_path/'review'
    out.mkdir()
    digest = fingerprint(source)
    with patch.object(review,'extract_continuous',wraps=review.extract_continuous) as extract:
        first = review.continuous_evidence(agent,source,digest,6,37,out)
        (out/'event-review.json').write_text(json.dumps({**first,'state':'continuous_clip_ready'}))
        assert first == review.continuous_evidence(agent,source,digest,6,37,out)
        assert extract.call_count == 1
        (out/'event.mp4').write_bytes(b'interrupted clip')
        rebuilt = review.continuous_evidence(agent,source,digest,6,37,out)
        assert rebuilt['clip_sha256'] == first['clip_sha256']
        assert extract.call_count == 2
        later = review.continuous_evidence(agent,source,digest,7,38,out)
        assert later['clip_sha256'] != first['clip_sha256']
        assert extract.call_count == 3
