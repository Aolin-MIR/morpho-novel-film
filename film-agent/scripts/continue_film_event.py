"""Let the DSW film Agent continue from a reviewed event using locked existing references."""
from contextlib import closing
import fcntl
from hashlib import sha256
import json
import os
import sys

import dsw_film_agent as agent
from film_edge_repair import sample
from film_edges import write_receipt
from h3_prompt import compile_reference_prompt

FIELDS = ('opening', 'action', 'camera', 'outcome', 'soundscape')


def complete_job(db, identifier, project, kind):
    row = db.execute("SELECT inputs,result FROM jobs WHERE id=? AND project=? AND kind=? AND state='completed'",
                     (identifier, project, kind)).fetchone()
    if row is None:
        raise ValueError('续拍需要同一项目已完成的源片与关键事件实审记录。')
    return json.loads(row['inputs']), json.loads(row['result'])


def linked_evidence(artifact, expected):
    source = agent.personal_file(artifact)
    if agent.fingerprint(source) != expected:
        raise ValueError('续拍依赖的证据已变化。')
    return source


def choose(db, spec, out):
    from local_story_gateway import MODEL, generate_json

    project = spec['project']
    _, event_result = complete_job(db, spec['review_id'], project, 'review-event')
    event_path = linked_evidence(event_result['artifact'], event_result['artifact_sha256'])
    event = json.loads(event_path.read_text())
    clip = linked_evidence(event['clip'], event['clip_sha256'])
    cut_frames = event['frames'][1] - event['frames'][0]
    original, prior = complete_job(db, spec['reference_render'], project, 'render')
    source = linked_evidence(prior['artifact'], prior['sha256'])
    predecessor = json.loads(linked_evidence(original['shot_contract'],
                             original['source_versions'][original['shot_contract']]).read_text())
    if original.get('voices') and not predecessor.get('speech'):
        raise ValueError('前镜人声参考没有相应对白规格。')
    duration = spec['seconds']
    if type(duration) is not int or not 4 <= duration <= 8 or not spec['objective'].strip():
        raise ValueError('只为明确的待补事件分配一条4至8秒续拍。')
    if not original['references'] or agent.source_versions('render', original) != original['source_versions']:
        raise ValueError('续镜需要可核对的既有造型和空间参考。')
    decision_path = out / 'decision.json'
    if decision_path.is_file():
        saved = json.loads(decision_path.read_text())
        if (saved['cut_sha256'], saved['reference_sha256']) != (event['source_sha256'], prior['sha256']):
            raise ValueError('续拍判断对应的成片或参考镜已变化。')
        plan = saved['plan']
    else:
        old_frames = agent.frame_count(source)
        endings = [sample(clip, (cut_frames - 1) * i / 72) for i in (1, 2, 3)]
        endings.extend(sample(source, (old_frames - 1) * i / 72) for i in (1, 2, 3))
        brief = {'objective': spec['objective'], 'decision_window': event['frames'], 'last_review': {
            k: event[k] for k in ('observations','finding','uncertain','misread','next')},
            'previous_shot': {key: predecessor[key] for key in FIELDS}, 'existing_style': predecessor['style'],
            'seconds': duration}
        agent.configure_text()
        with agent.film_experience.applying('planning'):
            plan = generate_json(
                '你是运行在 DSW 的电影 Agent。看片尾真实画面和相邻源片后，决定指定结果已经能用、必须续拍，'
                '还是仍缺决定所需的信息。前3张是最终剪辑区间，后3张是已拍的相邻原镜。'
                '已入剪但未看到某动作时，不用抽帧结论否定它。如果需要另一个独立的剧情结果，才选 pickup；'
                '拍清由哪个可见变化让观众理解这一结果，可以使用可见的人、物或空间，不靠对白、字幕和换装。'
                '不要复拍之前的动作。按交接、可靠参考和既有空间设计一镜。没有匹配的镜头条件时选 hold。'
                '返回 JSON，decision 取 reuse、pickup 或 hold，reason 和 verify 用中文，'
                '只有 pickup 时另填英文非空 opening、action、camera、outcome、soundscape。'
                'verify 写观众能实际分辨的事实。'
                + agent.json_text(brief), 3600, images=endings)
    if (plan.get('decision') not in {'reuse','pickup','hold'}
            or any(not isinstance(plan.get(k),str) or not 0 < len(plan[k].strip()) <= limit
                   for k, limit in (('reason',500), ('verify',300)))):
        raise ValueError('Agent 需要给出能对应实剪证据的续镜决定。')
    if plan['decision']=='pickup' and any(not isinstance(plan.get(k),str) or not plan[k].strip() for k in FIELDS):
        raise ValueError('续拍设计缺少机位、动作或结果。')
    if not decision_path.is_file():
        write_receipt(decision_path, {'plan':plan, 'cut_sha256':event['source_sha256'],
                                     'reference_sha256':prior['sha256']})
    record = {'project': project, 'model': MODEL, 'review':spec['review_id'],
              'reference_render':spec['reference_render'], 'plan':plan,
              'objective':spec['objective'], 'cut_sha256':event['source_sha256']}
    if plan['decision'] != 'pickup':
        write_receipt(out / 'continuation.json', record)
        return record
    shot = {key: plan[key] for key in FIELDS}
    shot.update(style=predecessor['style'], pictures=predecessor['pictures'])
    compile_reference_prompt(shot, duration, len(original['references']), 0, False)
    path = out / 'shot-contract.json'
    write_receipt(path, shot)
    inputs = {'shot_contract':str(path), 'references':original['references'], 'duration':duration,
              'size':'1536x864', 'quality':'final', 'voices':[]}
    if 'reference_lineage' in original:
        inputs['reference_lineage'] = original['reference_lineage']
    with db:
        db.execute('BEGIN IMMEDIATE')
        take = agent.submit(db, {'project':project, 'kind':'render', 'inputs':inputs}, own_transaction=False)
        review = agent.submit(db, {'project':project, 'kind':'review-shot', 'inputs': {
            'render_id': take, 'question':plan['verify']}}, own_transaction=False)
    record.update(render_id=take, review_id=review)
    write_receipt(out / 'continuation.json', record)
    return record


def attach_to_edit(db, result, editing):
    if (not isinstance(editing, dict) or not {'objective', 'preview_boundary'} <= editing.keys()
            or editing.keys() - {'objective', 'preview_boundary', 'protected_line'}):
        raise ValueError('续剪选项须指定剧情目的和真实切点。')
    if result['plan']['decision'] != 'pickup':
        return result
    edition, _ = agent.load_timeline(result['project'])
    if edition['sha256'] != result['cut_sha256']:
        raise ValueError('Agent 选镜后工作剪已更换，需重新核对接点。')
    continuation = agent.submit(db, {'project':result['project'], 'kind':'continue-edit',
                               'inputs':{'review_id':result['review_id'],**editing}})
    return {**result, 'continuation_id':continuation}


def main():
    spec = json.load(sys.stdin)
    editing = spec.pop('edit', None)
    if set(spec) != {'project', 'review_id', 'reference_render', 'objective', 'seconds'}:
        raise ValueError('只接受项目、事件实审、参考镜头、待补因果与镜长。')
    if agent.ROOT.resolve(strict=True) != agent.ROOT or agent.ROOT.stat().st_uid != os.getuid():
        raise PermissionError('须在 DSW 个人工作区运行。')
    key = sha256(agent.json_text(spec).encode()).hexdigest()[:24]
    out = agent.ROOT / 'inputs' / 'agent-event-continuation' / key
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    receipt = out / 'continuation.json'
    agent.runtime('picture')
    with (out / 'continuation.lock').open('a') as lock, closing(agent.connection()) as db:
        fcntl.flock(lock, fcntl.LOCK_EX)
        result = json.loads(receipt.read_text()) if receipt.is_file() else choose(db, spec, out)
        if editing is not None:
            result = attach_to_edit(db, result, editing)
            write_receipt(out / 'editorial-handoff.json', result)
    print(agent.json_text(result), flush=True)


if __name__ == '__main__':
    main()
