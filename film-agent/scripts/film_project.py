"""Run a versioned production and its downstream work from one submission."""
import base64
from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
from urllib.error import HTTPError, URLError
from urllib.request import Request

from film_edges import write_receipt
from film_reference_checks import check_reference
from h3_prompt import compile_reference_prompt
from media_segments import fingerprint

STOPPED = {'blocked', 'withdrawn', 'failed'}
ACTIVE = {'queued', 'running', 'waiting_model_decision'}
FORMATS = {'feature', 'story', 'trailer', 'scene'}


class Pending(RuntimeError):
    def __init__(self, result):
        super().__init__(result['stage'])
        self.result = result


class Hold(Pending):
    pass


def job(db, identifier):
    row = db.execute('SELECT * FROM jobs WHERE id=?', (identifier,)).fetchone()
    if row is None:
        raise ValueError(f'找不到项目任务 {identifier}。')
    return row


def result(row):
    return json.loads(row['result'] or '{}')


def verified(agent, output, key='artifact', digest='artifact_sha256'):
    from media_harness_shared.artifact_receipts import ArtifactMismatch, verify_artifact

    path = agent.personal_file(output[key])
    try:
        return verify_artifact(path, output[digest])
    except ArtifactMismatch as error:
        raise ValueError(f'项目产物已变化：{path.name}。') from error


def bind(agent, db, project, spec):
    fields = {'source','plan_id','plan_file','resume_plan','title','format','options','references','voices','reuse','music_dir',
              'effects','narration','narration_bed','publish','story_selection','feature_editorial'}
    if (set(spec)-fields or len(spec.keys() & {'source','plan_id','plan_file'})!=1
            or not isinstance(spec.get('title'),str) or not spec['title'].strip()
            or spec.get('format') not in FORMATS or type(spec.get('publish',True)) is not bool):
        raise ValueError('请提供原著文件或本项目已完成的台本、书名和片型。')
    options = spec.get('options', {})
    if (not isinstance(options, dict) or type(options.get('expressive_direction', True)) is not bool
            or ('expressive_direction' in options and 'source' not in spec)):
        raise ValueError('导演表现力开关须用于从原著开始的制作，并提供开或关。')
    if 'visual_direction' in options:
        from video_prompts import normalize_visual_direction

        direction=normalize_visual_direction(options['visual_direction'])
        options={key:value for key,value in options.items() if key!='visual_direction'}
        if direction:
            if 'source' not in spec:
                raise ValueError('新的全片画风须从原著开始。现成台本继续使用其中已定的画风。')
            options['visual_direction']=direction
    if 'review_direction' in options:
        directive=options['review_direction']
        if not isinstance(directive,str) or len(directive.strip())>1200:
            raise ValueError('审看片要求须为最多 1200 字的文字。')
        options={key:value for key,value in options.items() if key!='review_direction'}
        if directive:=directive.strip():
            options['review_direction']=directive
    paths = [spec[k] for k in ('source','plan_file','narration_bed') if k in spec]
    for field in ('references','voices','reuse','effects','narration'):
        if not isinstance(spec.get(field,{}),dict):
            raise ValueError(f'{field} 须按项目资产编号登记。')
    paths.extend(item['path'] for item in spec.get('references',{}).values())
    for field in ('voices','effects','narration'):
        paths.extend(spec.get(field,{}).values())
    if 'plan_id' in spec:
        row=job(db,spec['plan_id'])
        if (row['project'],row['kind'],row['state']) != (project,'story-plan','completed'):
            raise ValueError('只能复用本项目已完成的台本。')
        paths.append(result(row)['artifact'])
    locked=dict(spec)
    if spec.get('options',{}).keys() & {'review_direction','visual_direction'}:
        locked['options']=options
    plan_parameters={'story_selection':'story','feature_editorial':'feature'}
    for field, format_name in plan_parameters.items():
        if field in spec and ('source' not in spec or spec['format']!=format_name or not isinstance(spec[field],dict)):
            raise ValueError(f'{field} 须绑定片型对应的原著输入。')
    if 'resume_plan' in spec:
        old=job(db,spec['resume_plan'])
        if ('source' not in spec or (old['project'],old['kind'])!=(project,'story-plan')
                or old['state'] not in STOPPED):
            raise ValueError('只可从本项目已停止的台本断点恢复。')
        prior=json.loads(old['inputs'])
        if (agent.personal_file(prior['source'])!=agent.personal_file(spec['source'])
                or prior['format']!=spec['format']):
            raise ValueError('断点与本次原著或片型不同。')
        checkpoint=agent.ROOT/'artifacts'/project/old['id']/'scene-planning.json'
        saved=json.loads(agent.personal_file(checkpoint).read_text())
        if saved['source_sha256']!=fingerprint(agent.personal_file(spec['source'])):
            raise ValueError('断点与当前原著字节版本不同。')
        if any(field in spec and spec[field]!=prior.get(field) for field in plan_parameters):
            raise ValueError('改编范围有变，不能复用不同范围的台本断点。')
        prior_options = prior.get('options', {})
        prior_expression = prior_options.get('expressive_direction', True)
        if options.get('expressive_direction', prior_expression) != prior_expression:
            raise ValueError('导演表现力已变更，请从原著创建新版本。旧分镜可继续按原设置制作。')
        if 'options' in spec and 'expressive_direction' not in options and not prior_expression:
            locked['options'] = {**options, 'expressive_direction': False}
        prior_visual=prior_options.get('visual_direction','')
        if options.get('visual_direction',prior_visual)!=prior_visual:
            raise ValueError('全片画风已变更，请从原著开始新版本。')
        if prior_visual and 'options' in locked:
            locked['options']={**locked['options'],'visual_direction':prior_visual}
        scoped=('independent_screenplays','gateway_redesign_parts','continued_shooting_hold')
        locked['planning_inputs']={k:prior[k] for k in (*plan_parameters,'options',*scoped) if k in prior}
        locked['planning_inputs']['outline_recovery_from']=str(checkpoint)
        paths.append(str(checkpoint))
    else:
        locked['planning_inputs']={field:spec[field] for field in plan_parameters if field in spec}
    for ident in spec.get('reuse',{}).values():
        row=production_take(db,project,ident)
        paths.append(str(verified(agent,result(row),digest='sha256')))
    return {**locked, 'input_versions':{p:fingerprint(agent.personal_file(p)) for p in paths}}


def production_take(db, project, identifier):
    row=job(db,identifier)
    if row['project']!=project or row['state']!='completed':
        raise ValueError('生产镜头须来自同一项目已完成的回片。')
    source=row
    if row['kind']=='dialogue-local-repair' and result(row).get('state')=='usable':
        source=job(db,result(row)['original_render'])
    if (source['kind']!='render' or source['project']!=project or source['state']!='completed'
            or json.loads(source['inputs']).get('quality')!='final'):
        raise ValueError('审片试拍与生成预览仅供取证，成片须使用正式档位回片。')
    return row


def enqueue(agent, db, project, kind, inputs, dependencies=()):
    return agent.submit(db,{'project':project,'kind':kind,'inputs':inputs,'dependencies':list(dependencies)})


def awaited_references(state):
    return sorted({identifier for key, identifier in state['references'].items()
                   if isinstance(identifier,str)
                   and state['issues'].get('reference/'+key,{}).get('job')==identifier})


def wake_reference_dependencies(agent, db):
    from media_harness_shared.repair import automatic_recovery, case_digest, recovery_proof

    if (agent.ROOT/'manual-queue-pause.json').exists():
        return
    rows=db.execute("""
        SELECT p.id AS production, p.project, r.id AS dependency, r.result
        FROM jobs p JOIN json_each(p.result,'$.awaited_references') waiting
        JOIN jobs r ON r.id=waiting.value AND r.project=p.project
        WHERE p.kind='film-project' AND p.state='blocked'
          AND r.kind='film-reference' AND r.state='completed'
        """).fetchall()
    for row in rows:
        with db:
            db.execute('BEGIN IMMEDIATE')
            production=job(db,row['production'])
            prior=result(production)
            if production['state']!='blocked' or row['dependency'] not in prior.get('awaited_references',()):
                continue
            evidence_result=result(row)
            try:
                verified(agent,evidence_result)
            except (KeyError,OSError,ValueError):
                continue
            native_id=production['id']
            failure=case_digest('film-reference-dependencies',[native_id,prior])
            evidence=[{'kind':'completed_dependency','native_id':native_id,
                       'dependency':row['dependency'],'sha256':evidence_result['artifact_sha256']}]
            decision=automatic_recovery(native_id=native_id,state=production['state'],
                                        action='resume-film',failure=failure,evidence=evidence)
            if decision['state']!='ready':
                continue
            proof=recovery_proof(native_id=native_id,failure=failure,evidence=evidence)
            path=agent.ROOT/'artifacts'/row['project']/native_id/'reference-dependency-resume.json'
            write_receipt(path,{**proof,'waiting':prior['awaited_references']})
            db.execute("UPDATE jobs SET state='queued',error=NULL,updated_at=? WHERE id=?",
                       (agent.timestamp(),native_id))
            db.execute('DELETE FROM project_poll WHERE job_id=?',(native_id,))


def report(out, state, stage):
    state['stage']=stage
    path=out/'project-state.json'
    write_receipt(path,state)
    early={('early-'+name if name in state['renders'] else name):entry['job']
           for name,entry in state.get('early_renders',{}).items()
           if state['renders'].get(name)!=entry['job']}
    return {'stage':stage,'artifact':str(path),'artifact_sha256':fingerprint(path),
            'shots':len(state['renders']),
            **state.get('delivery',{}),
            **({'awaited_references':awaited_references(state)} if state.get('hold') else {}),
            **({'quality_notes':state['quality_notes']} if state.get('quality_notes') else {}),
            'render_jobs':{**state.get('prior_early_renders',{}),**early,**{k:v for k,v in state['renders'].items() if k not in state['reused']}},
            **({'local_advice_pending':state['hold']['local_advice_pending']}
               if state.get('hold',{}).get('local_advice_pending') else {})}


def defer(out,state,stage):
    raise Pending(report(out,state,stage))


def stop(out,state,stage,evidence,*,local_advice_pending=None):
    state['hold']={'reason':stage,'evidence':evidence}
    if local_advice_pending:
        state['hold']['local_advice_pending']=local_advice_pending
    raise Hold(report(out,state,stage))


def explain(agent,row):
    data=result(row)
    old=agent.ROOT/'artifacts'/row['project']/row['id']
    receipt=old/'failure.json'
    if receipt.is_file():
        return json.loads(receipt.read_text())
    evidence={'job':row['id'],'step':row['kind'],'expected':'产物满足任务合同',
              'actual':row['error'] or row['state'],'input':json.loads(row['inputs']),'result':data}
    if row['kind']=='dialogue-evidence' and data.get('artifact_sha256'):
        entry=verified(agent,data)
        evidence['actual']=json.loads(entry.read_text())['lines']
    return evidence


def diagnose(agent,db,project,state,row,out,history):
    checks=state.setdefault('diagnostics',{})
    versions=state.setdefault('diagnostic_versions',{})
    failure=agent.ROOT/'artifacts'/project/row['id']/'failure.json'
    inputs={'failed':row['id'],'history':history}
    if failure.is_file():
        inputs['failure_version']=sha256(agent.json_text(
            [row['state'],row['error'],row['result'],fingerprint(failure)]).encode()).hexdigest()
    version=inputs.get('failure_version')
    if row['id'] not in checks or versions.get(row['id'])!=version:
        checks[row['id']]=enqueue(agent,db,project,'film-debug',inputs)
        versions[row['id']]=version
    inquiry=job(db,checks[row['id']])
    if inquiry['state'] in ACTIVE:
        defer(out,state,'Agent 正在选取调试证据')
    if inquiry['state']=='completed':
        return json.loads(verified(agent,result(inquiry)).read_text())
    return {'diagnostic_error':explain(agent,inquiry)}


def resume_diagnosed_stage(agent,db,project,state,key,failed,diagnosis,out):
    from film_recovery_actions import selected_inputs

    decision = diagnosis.get('diagnosis', {})
    selected = selected_inputs(agent,failed,decision)
    if selected is None:
        return
    action, inputs = selected
    history = state.setdefault('native_stage_repairs', {}).setdefault(key, [])
    if any(entry['case_sha256'] == action['case_sha256'] for entry in history):
        return
    child = enqueue(agent,db,project,failed['kind'],inputs,json.loads(failed['dependencies']))
    history.append({'origin':failed['id'],'child':child,'case_sha256':action['case_sha256'],
                    'evidence':action['evidence'],'decision':decision,'status':'queued'})
    state[key] = child
    state.pop('hold',None)
    defer(out,state,'正在按实测退件执行定点返修')


def verify_resumed_stage(agent,state,key,row):
    for entry in state.get('native_stage_repairs', {}).get(key, []):
        if entry['child'] == row['id'] and entry['status'] == 'queued':
            artifact = verified(agent,result(row))
            entry.update(status='verified', artifact=str(artifact), sha256=fingerprint(artifact))


def gateway_investigation(agent,db,project,state,row,out):
    diagnosis=diagnose(agent,db,project,state,row,out,state.get('planning_recovery',[]))
    if (agent.ROOT / 'vision-service' / 'local-qwen-retired').exists():
        return {**diagnosis, 'request_local_advice': False, 'local_advice_outcome': 'retired'}, None
    if diagnosis.get('request_local_advice') is not True:
        return diagnosis,None
    planning_id=row['id']
    checks=state.setdefault('local_advice',{})
    if planning_id not in checks:
        checks[planning_id]={'job':enqueue(agent,db,project,'film-local-advice',
            {'diagnostic':state['diagnostics'][planning_id],'failed':planning_id,'production':out.name})}
    check=checks[planning_id]
    local=job(db,check['job'])
    if local['state'] in ACTIVE:
        return diagnosis,local['id']
    if local['state']!='completed' or result(local).get('status')!='completed':
        return {**diagnosis,'local_advice_outcome':result(local) or local['error']},None
    if 'review' not in check:
        check['review']=enqueue(agent,db,project,'film-debug',{'failed':planning_id,
            'history':[],'local_advice':local['id']},dependencies=[local['id']])
    review=job(db,check['review'])
    if review['state'] in ACTIVE:
        state.pop('hold',None)
        defer(out,state,'Agent 正在复核本地制作建议')
    return {**diagnosis,'local_advice':result(local),
            'local_advice_review':(json.loads(verified(agent,result(review)).read_text())
                                   if review['state']=='completed' else explain(agent,review))},None


def legacy_fractional_shot(agent,evidence):
    actual=evidence.get('actual','')
    match=re.fullmatch(r'第 (\d+) 段的镜头「(.+)」景别、时长或参考图配置无效。',actual)
    if not match:
        return None
    from novel_film import validate_film_shooting_config

    part=int(match[1])
    prefix=match[2]
    saved=json.loads(agent.personal_file(evidence['checkpoint']).read_text())
    catalog=saved.get('art_checkpoint',{}).get('assets',{})
    kinds=[kind for kind in ('character','location','prop') for _ in catalog.get(kind,[])]
    asset_ids={f'a{i}':kind for i,kind in enumerate(kinds,1)}
    matching=[shot for batch in saved.get('shot_batches',{}).values() for shot in batch.get('shots',[])
              if shot.get('beat','')[:35]==prefix]
    # Copies from retries must be identical with respect to the configuration.
    configs={agent.json_text({k:shot.get(k) for k in ('scale','clip_seconds','reference_ids')})
             for shot in matching}
    if len(configs)!=1 or type(matching[0].get('clip_seconds')) is not float:
        return None
    try:
        validate_film_shooting_config(matching[0],asset_ids,part)
    except ValueError:
        return None
    return {'part':part,'shot':prefix,'clip_seconds':matching[0]['clip_seconds']}


def schedule_tool_authoring(agent,db,project,row,state):
    from film_self_tools import CONTRACTS,read_sample,tools

    jobs=state.setdefault('authoring_jobs',{})
    installed={entry['contract'] for entry in tools(agent.ROOT)}
    available=CONTRACTS-installed-jobs.keys()
    if not available:
        return
    for contract in sorted(available):
        try:
            first=read_sample(agent,db,project,row['id'],contract)
        except (ValueError,OSError):
            continue
        candidates=db.execute("SELECT id FROM jobs WHERE project=? AND kind='story-plan' AND state='failed' AND id<>? ORDER BY rowid DESC",
                              (project,row['id'])).fetchall()
        for candidate in candidates:
            try:
                second=read_sample(agent,db,project,candidate['id'],contract)
            except (ValueError,OSError):
                continue
            if second[0]['input']!=first[0]['input']:
                jobs[contract]=enqueue(agent,db,project,'film-tool-build',
                    {'failure':row['id'],'verification':candidate['id'],'contract':contract})
                return


def held_redesign_parts(checkpoint):
    """Find held sections that have independently approved narrative evidence."""
    outlines=checkpoint.get('source_outlines',{})
    holds=[*checkpoint.get('policy_holds',[]),*checkpoint.get('shooting_holds',{}).values()]
    parts={hold.get('part') for hold in holds if hold.get('signal') and hold.get('trace_id')}
    return sorted(part for part in parts if type(part) is int and part>0
                  and outlines.get(str(part),{}).get('act',{}).get('events'))


def recover_plan(agent,db,project,state,row,out):
    from local_story_gateway import generate_json
    evidence=explain(agent,row)
    old=json.loads(row['inputs'])
    if row['state']=='blocked':
        response=result(row)
        step=evidence.get('step')
        step=step if isinstance(step,dict) else {}
        work=step.get('completed')
        total=step.get('total')
        if (not old.get('continued_shooting_hold') and not state.get('independent_shooting')
                and response.get('signal') and response.get('trace_id') and evidence.get('checkpoint')
                and step.get('message')=='正在编排全片镜头' and type(work) is int and type(total) is int
                and total%2==0 and total//2<=work<total):
            hold={'part':work-total//2+1,'signal':response['signal'],'trace_id':response['trace_id'],
                  'failed_job':row['id']}
            old.pop('source_versions',None)
            old.pop('planning_repair',None)
            old.update(outline_recovery_from=evidence['checkpoint'],continued_shooting_hold=hold)
            state['plan']=enqueue(agent,db,project,'story-plan',old)
            state['independent_shooting']=hold
            state.pop('hold',None)
            defer(out,state,'网关待确认段落已隔离，继续编排独立场次')
        partial=response.get('planning') or {}
        holds=partial.get('holds',[])
        if (not state.get('independent_screenplays') and evidence.get('checkpoint')
                and partial.get('screenplays') and holds
                and all(hold.get('stage')=='screenplay' and hold.get('signal') and hold.get('trace_id') for hold in holds)):
            parts=sorted(hold['part'] for hold in holds)
            old.pop('source_versions',None)
            old.pop('planning_repair',None)
            old.update(outline_recovery_from=evidence['checkpoint'],independent_screenplays=parts)
            state['plan']=enqueue(agent,db,project,'story-plan',old)
            state['independent_screenplays']=parts
            state.pop('hold',None)
            defer(out,state,'保留待审场，继续制作其余已通过台本')
        from local_story_gateway import dsw_local
        if (dsw_local() and evidence.get('checkpoint') and response.get('signal')
                and not old.get('gateway_redesign_parts')):
            checkpoint=agent.personal_file(evidence['checkpoint'])
            saved=json.loads(checkpoint.read_text())
            parts=held_redesign_parts(saved)
            if parts:
                old.pop('source_versions',None)
                old.pop('planning_repair',None)
                old.pop('planning_previous_failure',None)
                old.pop('continued_shooting_hold',None)
                old.update(outline_recovery_from=str(checkpoint),gateway_redesign_parts=parts)
                state['plan']=enqueue(agent,db,project,'story-plan',old)
                state.setdefault('gateway_redesigns',{})[row['id']]={'parts':parts,'child':state['plan']}
                state.pop('hold',None)
                defer(out,state,'Qwen 正在把待审场次改写为新的可拍呈现')
        diagnosis,pending=gateway_investigation(agent,db,project,state,row,out)
        stop(out,state,'网关要求确认呈现方式',{'current':evidence,'investigation':diagnosis},
             local_advice_pending=pending)
    failure=agent.ROOT/'artifacts'/project/row['id']/'failure.json'
    if not evidence.get('checkpoint') and failure.is_file() and not old.get('planning_previous_failure'):
        first = json.loads(agent.personal_file(failure).read_text())
        request = first.get('request') or {}
        context = request.get('context') or {}
        if (first.get('error_type')=='ValueError' and isinstance(first.get('response'),dict)
                and isinstance(context.get('source_map'),list) and isinstance(first['response'].get('sections'),list)):
            old.pop('source_versions',None)
            old['planning_previous_failure']=str(failure)
            state['plan']=enqueue(agent,db,project,'story-plan',old)
            state.setdefault('story_recovery',[]).append({
                'failed':row['id'],'failure':str(failure),'child':state['plan'],
                'decision':{'method':'revise_grouping','reason':first['actual'],
                            'change':'按原文编号修正重复与缺失，保留可用戏剧节拍'}})
            defer(out,state,'根据分组校验修正台本入口')
    request_context=(evidence.get('request') or {}).get('context') or {}
    response=evidence.get('response')
    response=response if isinstance(response,dict) else {}
    shot_return=response.get('shots')
    event_ids=request_context.get('allowed_event_ids')
    if (isinstance(event_ids,list) and len(event_ids)==1 and isinstance(shot_return,list)
            and len(request_context.get('required_dialogue') or [])>1
            and '分镜对白无效' in evidence.get('actual','')):
        step=evidence.get('step') or {}
        scope=agent.json_text([step.get('completed'), event_ids])
        recoveries=state.setdefault('scoped_dialogue_replays',{})
        if scope in recoveries and evidence.get('checkpoint'):
            from media_harness_shared.repair import case_digest
            from media_harness_shared.validate_output import OutputIssue
            from novel_film import validate_draft_batch
            from sceneweave_film import InvalidScreenplay

            outline=json.loads(agent.personal_file(evidence['checkpoint']).read_text())
            part=step.get('completed') or 0
            act=outline.get('screenplays',{}).get(str(part-outline.get('total_parts',0)+1),{})
            screenplay=act.get('screenplay')
            if screenplay:
                try:
                    from copy import deepcopy
                    validate_draft_batch(screenplay,deepcopy(response),event_ids)
                except InvalidScreenplay as exc:
                    if isinstance(exc.__cause__,OutputIssue):
                        issue=exc.__cause__.issue
                        scope=case_digest('film-scoped-dialogue', [scope,issue['code'],issue['path'],
                                                                 issue.get('available')])
        if scope not in recoveries and failure.is_file() and evidence.get('checkpoint'):
            old.pop('source_versions',None)
            old.pop('planning_repair',None)
            old.update(outline_recovery_from=evidence['checkpoint'], planning_previous_failure=str(failure),
                       planning_replay_basis='single-event-performance-units')
            state['plan']=enqueue(agent,db,project,'story-plan',old)
            recoveries[scope]={'failed':row['id'],'child':state['plan']}
            state.pop('hold',None)
            defer(out,state,'把退件事件拆成可独立表演的对白镜头')

    if (isinstance(event_ids,list) and event_ids and '事件覆盖无效或超出当前范围' in evidence.get('actual','')
            and isinstance(shot_return,list)
            and any(isinstance(shot,dict) and shot.get('event') not in event_ids for shot in shot_return) and evidence.get('checkpoint') and failure.is_file()):
        step=evidence.get('step') or {}
        scope=agent.json_text([step.get('completed'),event_ids])
        scoped=state.setdefault('isolated_event_replays',{})
        if scope not in scoped:
            old.pop('source_versions',None)
            old.pop('planning_repair',None)
            old.update(outline_recovery_from=evidence['checkpoint'],planning_previous_failure=str(failure),
                       planning_replay_basis='isolate-prior-shot-batch')
            state['plan']=enqueue(agent,db,project,'story-plan',old)
            scoped[scope]={'failed':row['id'],'child':state['plan']}
            state.pop('hold',None)
            defer(out,state,'保留已通过分镜，隔离上一事件的失败输出后继续')
    from film_score import FOLEY

    past_catalogue=request_context.get('catalogue')
    if (request_context.get('invalid_effects') and evidence.get('audio_scene_draft')
            and evidence.get('checkpoint') and failure.is_file()
            and (old.get('planning_replay_basis')!='measured-foley-window'
                 or isinstance(past_catalogue,dict) and FOLEY.keys()-past_catalogue.keys())):
        old.pop('source_versions',None)
        old.pop('planning_repair',None)
        old.update(outline_recovery_from=evidence['checkpoint'], planning_previous_failure=str(failure),
                   planning_replay_basis='measured-foley-window')
        state['plan']=enqueue(agent,db,project,'story-plan',old)
        state.pop('hold',None)
        defer(out,state,'按实际素材的可用时长修复拟音窗口')
    if ('实际配乐须逐镜遵循' in evidence.get('actual','') and evidence.get('audio_scene_draft')
            and evidence.get('checkpoint') and failure.is_file()
            and old.get('planning_replay_basis')!='director-score-windows'):
        old.pop('source_versions',None)
        old.pop('planning_repair',None)
        old.update(outline_recovery_from=evidence['checkpoint'],planning_previous_failure=str(failure),
                   planning_replay_basis='director-score-windows')
        state['plan']=enqueue(agent,db,project,'story-plan',old)
        state.pop('hold',None)
        defer(out,state,'保留已通过的声音，重接导演指定的配乐与留白窗口')
    if ('length' in evidence.get('actual','') and request_context.get('invalid_effects')
            and evidence.get('audio_scene_draft') and evidence.get('checkpoint')
            and failure.is_file() and old.get('planning_replay_basis')!='split-foley-requests'):
        old.pop('source_versions',None)
        old.pop('planning_repair',None)
        old.update(outline_recovery_from=evidence['checkpoint'],planning_previous_failure=str(failure),
                   planning_replay_basis='split-foley-requests')
        state['plan']=enqueue(agent,db,project,'story-plan',old)
        state.pop('hold',None)
        defer(out,state,'按拟音条目拆开请求，保留同场已通过的声音资料')
    binding_errors=('镜头绑定修订','SceneWeave 2.0 的场内对白','镜头引用了其他拍点',
                    '分镜须指向当前事件的有效动作拍点')
    if (any(signal in evidence.get('actual','') for signal in binding_errors)
            and evidence.get('checkpoint') and failure.is_file() and not state.get('dialogue_batch_recovery')):
        # The earlier binding tool could only relabel existing shots. The batch drafter
        # can add the missing performance while preserving every valid cached batch.
        old.pop('source_versions',None)
        old.pop('known_output_limit',None)
        old.pop('planning_repair',None)
        old.update(outline_recovery_from=evidence['checkpoint'], planning_previous_failure=str(failure))
        state['plan']=enqueue(agent,db,project,'story-plan',old)
        state['dialogue_batch_recovery']={'failed':row['id'],'child':state['plan'],'failure':str(failure)}
        state.pop('hold',None)
        defer(out,state,'保留已通过的台本与镜头，只补缺失的对白表演')
    if ('分镜未达' in evidence.get('actual','') and evidence.get('checkpoint') and failure.is_file()
            and not state.get('runtime_story_recovery')):
        old.pop('source_versions',None)
        old.pop('planning_repair',None)
        old.update(outline_recovery_from=evidence['checkpoint'],planning_previous_failure=str(failure))
        state['plan']=enqueue(agent,db,project,'story-plan',old)
        state['runtime_story_recovery']={'failed':row['id'],'child':state['plan'],'failure':str(failure)}
        state.pop('hold',None)
        defer(out,state,'保留已通过镜头，补足缺失的剧情动作与反应')
    audio_issues=('旁白与对白冲突或超出','空间音效的时长、方位、距离或强度无效',
                  '拟音仍缺少能执行','移交同期声缺少')
    audio_issue=next((issue for issue in audio_issues if issue in evidence.get('actual','')),None)
    audio_key=agent.json_text([audio_issue,(evidence.get('step') or {}).get('completed')]) if audio_issue else None
    if (audio_key and evidence.get('checkpoint') and failure.is_file()
            and audio_key not in state.setdefault('audio_recovery_attempts', {})):
        old.pop('source_versions',None)
        old.pop('planning_repair',None)
        old.update(outline_recovery_from=evidence['checkpoint'],planning_previous_failure=str(failure),
                   audio_window_recovery=row['id'])
        state['plan']=enqueue(agent,db,project,'story-plan',old)
        state['audio_recovery_attempts'][audio_key]=state['plan']
        state.pop('hold',None)
        defer(out,state,'保留已完成的画面与声音，只修需要的录音或拟音窗口')
    if ('引用了未定义的参考素材' in evidence.get('actual','') and evidence.get('checkpoint')
            and not old.get('canonical_reference_recovery')):
        old.pop('source_versions',None)
        old.pop('planning_repair',None)
        old.update(outline_recovery_from=evidence['checkpoint'],canonical_reference_recovery=row['id'])
        state['plan']=enqueue(agent,db,project,'story-plan',old)
        state.pop('hold',None)
        defer(out,state,'将地点临时编号解析为实际参考并复用已通过场次')
    if (old.get('gateway_redesign_parts') and not old.get('gateway_local_slot_recovery')
            and evidence.get('checkpoint') and '新呈现没有完整承担已确认的关键因果' in evidence.get('actual','')):
        old.pop('source_versions',None)
        old.update(outline_recovery_from=evidence['checkpoint'],gateway_local_slot_recovery=row['id'])
        state['plan']=enqueue(agent,db,project,'story-plan',old)
        state.pop('hold',None)
        defer(out,state,'已修正分批事件编号，Qwen 从改写断点继续')
    if (old.get('gateway_redesign_parts') and not old.get('gateway_partial_recovery')
            and evidence.get('checkpoint') and failure.is_file()
            and '新呈现没有完整承担第' in evidence.get('actual','')):
        old.pop('source_versions',None)
        old.pop('planning_repair',None)
        old.update(outline_recovery_from=evidence['checkpoint'],planning_previous_failure=str(failure),
                   gateway_partial_recovery=row['id'])
        state['plan']=enqueue(agent,db,project,'story-plan',old)
        state.pop('hold',None)
        defer(out,state,'复用已经成立的呈现，只补漏写的因果镜头')
    if evidence.get('checkpoint') and failure.is_file():
        from novel_film import DRAFT_REPAIR_CONTRACT, checkpoint_draft_issues
        from media_harness_shared.repair import case_digest

        checkpoint=agent.personal_file(evidence['checkpoint'])
        issue=checkpoint_draft_issues(json.loads(checkpoint.read_text()),evidence)
        key=case_digest(DRAFT_REPAIR_CONTRACT,issue)
        if issue and old.get('draft_checkpoint_repair')!=key and key not in state.get('draft_recovery',{}):
            old.pop('source_versions',None)
            old.pop('planning_repair',None)
            old.update(outline_recovery_from=str(checkpoint),planning_previous_failure=str(failure),
                       draft_checkpoint_repair=key)
            state['plan']=enqueue(agent,db,project,'story-plan',old)
            state.setdefault('draft_recovery',{})[key]={'from':row['id'],'to':state['plan'],'issues':issue}
            state.pop('hold',None)
            defer(out,state,'保留获准分镜，只补缺字段或重接未登记的参考')
    if not (evidence.get('checkpoint') and evidence.get('request_sha256') and failure.is_file()):
        diagnosis=diagnose(agent,db,project,state,row,out,[])
        stop(out,state,'台本缺少可安全恢复的断点',{'current':evidence,'investigation':diagnosis})

    schedule_tool_authoring(agent,db,project,row,state)
    step=evidence.get('step') or {}
    stage=step.get('message') if isinstance(step,dict) else step
    # Changes in wording or transport IDs cannot reset the budget for the same failed work.
    part=evidence.get('failed_part')
    if part is None and stage=='正在编排全片镜头' and isinstance(step,dict):
        part=step.get('completed')
    problem=[stage,part,evidence.get('error_type')]
    history=state.setdefault('planning_recovery',[])
    for attempt in history:
        if attempt['problem'][:2]==['正在编排全片镜头',None]:
            previous=json.loads(agent.personal_file(attempt['failure']).read_text())
            attempt['problem'][1]=(previous.get('step') or {}).get('completed')
        if attempt.get('child')==row['id']:
            attempt['returned']=str(failure)
            attempt['outcome']=evidence.get('actual')
    prior=[item for item in history if item['problem']==problem]
    context=evidence.get('request',{}).get('context',{})
    if ('post_foley_catalog' in context and isinstance((evidence.get('response') or {}).get('effects'),list)
            and '已登记拟音' in evidence['actual'] and not state.get('foley_catalogue_recovery')):
        old.pop('source_versions',None)
        old.pop('known_output_limit',None)
        old.pop('planning_repair',None)
        old.update(outline_recovery_from=evidence['checkpoint'], planning_previous_failure=str(failure))
        state['plan']=enqueue(agent,db,project,'story-plan',old)
        state['foley_catalogue_recovery']={'failed':row['id'],'child':state['plan'],'failure':str(failure)}
        state.pop('hold',None)
        defer(out,state,'保留已通过的镜头和音轨，只补可执行的拟音绑定')
    compatible=False
    if (stage=='正在编排全片镜头' and type(context.get('allowed_event_ids')) is list
            and not any(item['decision']['method']=='project_compatible_output' for item in prior)):
        from copy import deepcopy
        from novel_film import shot_event_coverage

        original=(evidence.get('response') or {}).get('shots')
        revised=deepcopy(original)
        try:
            shot_event_coverage(revised,context['allowed_event_ids'])
            compatible=revised!=original
        except ValueError:
            pass
    normalized=legacy_fractional_shot(agent,evidence) if not any(
        item['decision']['method']=='accept_fractional_shot' for item in prior) else None
    if normalized:
        answer={'decision':'repair','method':'accept_fractional_shot','reason':evidence['actual'],
                'change':'按实际 H3 小数秒合同读取已保存的分镜。','evidence':normalized}
    elif compatible:
        answer={'decision':'repair','method':'project_compatible_output','reason':evidence['actual'],
                'change':'原返回的事件编号有效。提取对象数组中的事件号，并保留每镜已有的覆盖证据。'}
    elif len(prior)>=2 and (len(prior)>=3 or not any(
            token in str(stage) for token in ('编排全片镜头','片级导演规格','旁白','声音节奏'))):
        stop(out,state,'本段已提交不同修法，仍需新增制作证据',{'current':evidence,'attempts':prior})
    elif not prior and stage=='正在制定片级导演规格' and isinstance(evidence.get('response'),dict) and context.get('required'):
        answer={'decision':'repair','method':'retain_valid_entries','reason':evidence['actual'],
                'change':'直接复用上次返回中成立的条目。只为无效条目补可拍描述，保留有效条目。'}
    else:
        agent.configure_text()
        earlier=[]
        for item in prior:
            earlier.append({'decision':item['decision'],'before':item['failure'],
                            'outcome':item.get('outcome'),
                            'response':json.loads(agent.personal_file(item['returned']).read_text()).get('response')
                            if item.get('returned') else None})
        route='redesign' if prior else 'repair'
        investigation=diagnose(agent,db,project,state,row,out,earlier)
        answer=generate_json(
            '你负责把故事写完。阅读本次实际返回、错误和历史解决办法。'
            '只改未通过的分场或字段，保持已通过部分。首次优先局部改正。'
            '若上一种方法失败，换一种实现同一剧情事实的方式，例如改成能拍的行为、给因果不同的可见证据，或缩小写作范围。'
            '不得仅重述上次做法。确实要改变核心事实或缺少关键输入才选 hold，并说明具体需要。'
            '如已查到关键剧情证据出现实质冲突，且上一次返修错在相同假设，主动审定是否需要一次独立专家。'
            '返回 {"decision":"'+route+'或hold","method":"具体办法","reason":"依据","change":"可执行指令"}。'
            +agent.json_text({'stage':stage,'failure':evidence.get('actual'),'response':evidence.get('response'),
                'expected':evidence.get('expected'),'exact_field':evidence.get('contract_issue'),
                'scope':evidence.get('failed_part'),
                'previous_attempts':earlier,'investigation':investigation.get('diagnosis'),'request':context})[:35000],2600,
            routing={'stage':str(stage),'evidence':{'actual':evidence.get('actual'),'checkpoint':evidence.get('checkpoint'),
                     'investigation':investigation.get('diagnosis')},'attempts':earlier})
        if (answer.get('decision')!=route or not all(isinstance(answer.get(k),str) and answer[k].strip()
                for k in ('method','reason','change'))
                or any(answer[k].strip()==item['decision'][k].strip() for item in prior for k in ('method','change'))):
            stop(out,state,'需要确认新的台本修法',{'current':evidence,'proposal':answer,'attempts':prior})
    old.pop('source_versions',None)
    old.pop('known_output_limit',None)
    old.update(outline_recovery_from=evidence['checkpoint'],planning_previous_failure=str(failure))
    if normalized:
        old.pop('planning_repair',None)
        old['planning_replay_basis']=answer['method']
    else:
        old['planning_repair']={'target':evidence['request_sha256'],'change':answer['change'],
                                'reuse_compatible_output':compatible,
                                **({'contract_issue':evidence['contract_issue']} if evidence.get('contract_issue') else {})}
    child=enqueue(agent,db,project,'story-plan',old)
    history.append({'problem':problem,'failed':row['id'],'failure':str(failure),'decision':answer,'child':child})
    state['plan']=child
    state.pop('hold',None)
    defer(out,state,'正在按故障回执修改台本')


FILM_IMAGE_URL = 'http://127.0.0.1:8797'


def film_image_epoch(agent):
    """Identify the existing image process across restarts of the same configuration."""
    pidfile=agent.WORKSPACE/'book-video/.cache/local-image/film-gpu0.pid'
    try:
        pid=int(pidfile.read_text())
        proc=Path('/proc')/str(pid)
        args=(proc/'cmdline').read_bytes().rstrip(bytes(1)).split(bytes(1))
        launcher=agent.WORKSPACE/'book-video/workflow/h3_image_server.py'
        if proc.stat().st_uid!=os.getuid() or str(launcher).encode() not in args or b'8797' not in args:
            return {}
        ticks=int((proc/'stat').read_text().rpartition(')')[2].split()[19])
        boot=next(int(row.split()[1]) for row in Path('/proc/stat').read_text().splitlines() if row.startswith('btime '))
        started=datetime.fromtimestamp(boot+ticks/os.sysconf('SC_CLK_TCK'),timezone.utc)
    except (OSError,ValueError,IndexError,StopIteration):
        return {}
    return {'service_epoch':f'{boot}/{pid}/{ticks}','service_started':started.isoformat(timespec='seconds')}


def film_image_health(agent):
    try:
        with agent.COMFY_HTTP.open(FILM_IMAGE_URL+'/health', timeout=3) as response:
            health=json.load(response)
    except (OSError,ValueError):
        return None
    if health.get('ready') is True and health.get('physical_gpu') == 0:
        return {'endpoint':FILM_IMAGE_URL,'physical_gpu':0,'status':'ready',
                'execution_profile':health.get('execution_profile'),**film_image_epoch(agent)}
    return None


def generate_reference_image(agent, path, prompt, width, height, *, source_image=None):
    from PIL import Image

    if path.is_file():
        return
    payload = {'prompt': prompt, 'width': width, 'height': height,
               'seed': int.from_bytes(sha256(prompt.encode()).digest()[:4], 'big'), 'num_inference_steps': 6}
    if source_image:
        payload['reference_image_base64'] = source_image
    from local_story_gateway import StoryTransportError
    health=film_image_health(agent)
    if not health:
        raise StoryTransportError(f'h3-image-transport-{path.parent.name}')
    request = Request(FILM_IMAGE_URL+'/generate', data=agent.json_text(payload).encode(),
                      headers={'Content-Type': 'application/json'})
    write_receipt(path.parent/'reference-image-route.json',health)
    try:
        with agent.COMFY_HTTP.open(request, timeout=14400) as reply:
            raw = reply.read(16 * 1024 * 1024 + 1)
    except HTTPError as error:
        body=error.read(8192)
        try:
            provider=json.loads(body)
        except (ValueError,UnicodeError):
            provider={}
        write_receipt(path.parent/'reference-image-failure.json',{
            'route':health, 'http_status':error.code, 'request_sha256':sha256(request.data).hexdigest(),
            'provider':provider if isinstance(provider,dict) else {}, 'observed_body':body.decode(errors='replace')})
        if error.code not in {429,502,503,504}:
            raise
        raise StoryTransportError(f'h3-image-{error.code}-{path.parent.name}') from error
    except (URLError, TimeoutError) as error:
        raise StoryTransportError(f'h3-image-transport-{path.parent.name}') from error
    with Image.open(BytesIO(raw)) as image:
        if image.format != 'PNG' or image.size != (width, height):
            raise ValueError('参考图分辨率或编码不符。')
        image.verify()
    temporary = path.with_suffix('.part')
    temporary.write_bytes(raw)
    temporary.replace(path)


def reference(agent, inputs, out):
    from local_story_gateway import generate_json
    asset=inputs['asset']
    character=asset['kind']=='character'
    width,height=(832,832) if character else (1152,640)
    constraint='Single recognizable adult, readable eyes and face, neutral background.' if character else (
        'Unoccupied reference, no visible person or shadow of a person.')
    prompt='。'.join((inputs['style'],asset['image_prompt'],asset['signature'],constraint))
    path=out/'reference.png'
    recovery=inputs.get('reference_recovery')
    if recovery:
        write_receipt(out/'reference-recovery.json',recovery)
        if saved:=recovery.get('image'):
            source=agent.personal_file(saved['path'])
            data=source.read_bytes()
            if sha256(data).hexdigest()!=saved['sha256']:
                raise ValueError('原参考图与生图结果的存档指纹不一致。')
            staged=path.with_suffix('.part')
            staged.write_bytes(data)
            staged.replace(path)
    if not path.is_file() and inputs.get('strategy')=='native-portrait':
        previous=agent.personal_file(inputs['replaces'])
        if fingerprint(previous)!=inputs['previous_review_sha256']:
            raise ValueError('参考图的退件回执与原记录不同。')
        observed=json.loads(previous.read_text())
        write_receipt(out/'reference-redesign.json',{'previous':str(previous),'observed':observed,
                      'change':'保留原身份与服装，改拍单人正面头肩肖像，双眼和鼻梁清楚，空背景。'})
        prompt='。'.join((inputs['style'],asset['signature'],
            'One adult in frontal head-and-shoulders view, full face toward camera, eyes and nose sharp and unobstructed,'
            ' neutral empty backdrop, no full-length figure, no inset, no split panel.'))
    elif not path.is_file() and 'replaces' in inputs:
        previous=agent.personal_file(inputs['replaces'])
        if fingerprint(previous)!=inputs['previous_review_sha256']:
            raise ValueError('参考图的退件回执与原记录不同。')
        review=json.loads(previous.read_text())
        strategy=inputs.get('strategy')
        context={'asset':asset,'actual_review':review}
        task='只改变导致退件的构图、距离、主体边界或背景。'
        if character:
            task+='这张是身份板，必须保留一个人的清晰正脸、可见双眼与空背景。不得改成背身、遮脸或远景。'
        if strategy=='isolated-reference':
            receipt=json.loads(previous.with_name('reference-redesign.json').read_text())
            context['previous_change']=receipt['change']
            task=(
                '上一种局部修改后，实图仍出现人物。改用新的素材拍摄方式。'
                '道具使用静物台承托，写明可见承托面和物体如何摆放，移除手、人体与穿戴动作。'
                '地点使用空场勘景，锁定原地标，把曾出现人物的区域变成可辨的无人物空间。'
                '分开写稳定的美术媒介、清晰的空间或物体几何，以及实际光源。'
                '只写空场或物件本身，排除故事人物动作、剪影和穿戴过程。'
            )
        redesign=out/'reference-redesign.json'
        saved=json.loads(redesign.read_text()) if redesign.is_file() else {}
        if saved.get('previous')==str(previous) and saved.get('observed')==review:
            change=saved.get('change')
        else:
            agent.configure_text()
            version=generate_json(
                '你负责修复这张参考图。看实际的上一版拒收原因。保留角色身份或原地点地标、道具形状和整体绘画媒介。'
                +task+'输出 JSON {"change":"可用于生图的具体改法"}。'
                +agent.json_text(context),1700)
            change=version.get('change')
        if not isinstance(change,str) or not 0<len(change.strip())<=700 or '\ufffd' in change:
            raise ValueError('参考图修订没有返回可执行的新构图。')
        if strategy=='isolated-reference':
            if change.strip()==context['previous_change'].strip():
                raise ValueError('新构图复用了已经失败的拍摄方式。')
            prompt='。'.join((inputs['style'],asset['signature'],change.strip(),constraint))
        else:
            prompt+='。'+change.strip()+'。'+constraint
        write_receipt(redesign,{'previous':str(previous),'observed':review,'change':change})
    generate_reference_image(agent, path, prompt, width, height)
    digest=fingerprint(path)
    review_path=out/'reference-review.json'
    binding={'image_sha256':digest,'kind':asset['kind'],'review_contract':'reference-purpose/v1'}
    review=json.loads(review_path.read_text()) if review_path.is_file() else {}
    if review.get('binding')!=binding:
        agent.configure_text()
        review=generate_json(
            '审这张参考图是否符合实际职责。地点、道具图必须无人。人物身份板必须只有一个清楚主体且脸部可辨。面孔不可见时返回 valid:false 与 box:null。给出原尺寸脸框。'
            '返回 {\"valid\":true或false,\"reason\":\"实际所见\",\"box\":[左,上,右,下]或null}。'
            +agent.json_text({'use':asset['kind'],'width':width,'height':height}),1600,
            images=[base64.b64encode(path.read_bytes()).decode()])
        write_receipt(review_path,{**review,'binding':binding})
    if review.get('valid') is not True:
        raise ValueError('参考图未通过实际用途检查：'+str(review.get('reason')))
    picture={'role':asset['kind'],'use':asset['name']+'。'+asset['signature'],
             'people':'single' if character else 'none'}
    if character:
        picture['face_boxes']=[review['box']]
    check_reference(picture,path)
    return {'artifact':str(path),'artifact_sha256':digest,'picture':picture}


def visible_speaker(reference_rows, speaker, action, line):
    """Resolve an alias only when the actual shot directions identify the performer."""
    from film_identity_lock import character_name, matches
    roles={number:ref['name'] for number,ref in enumerate(reference_rows,1)
           if ref['picture']['role']=='character'}
    names={number:character_name(name) for number,name in roles.items()}
    exact=[number for number,name in roles.items() if speaker in (name,names[number])]
    if len(exact)==1:
        return exact[0],names[exact[0]]
    staged=[number for number,name in roles.items() if matches(name,speaker)]
    if not exact and len(staged)==1:
        return staged[0],speaker
    from film_speech import normalized_words
    words=normalized_words(line)
    if not exact and words and words in normalized_words(action):
        short=[number for number,name in names.items() if len(speaker)>=2 and name.endswith(speaker)]
        if len(short)==1 and speaker in action and re.search(r'说|喊|问|答|叫',action):
            return short[0],names[short[0]]
        stated=[number for number,name in names.items() if name and action.lstrip().startswith(name)]
        if len(stated)==1 and speaker in {'我','叙述者','第一人称叙述者'}:
            number=stated[0]
            before_line=action.split(line,1)[0]
            if (before_line!=action and re.search(r'说|喊|问|答|叫',before_line)
                    and not re.search(r'画外(?:说|喊)|(?:听见|听完|听到).{0,14}(?:说|喊|问|答)',before_line)
                    and not any(re.search(re.escape(other)+r'(?:先|低声|开口)?(?:说|喊|问|答|叫)',before_line)
                                for key,other in names.items() if key!=number and other)):
                return number,names[number]
    raise ValueError(f'说话人 {speaker} 未绑定唯一同名角色参考。')


def bind_existing_speaker(shot, assets):
    speaker=shot.get('dialogue_speaker')
    if not shot.get('dialogue') or not speaker:
        return False
    from film_identity_lock import matches

    refs=shot['reference_ids']
    cast=[asset for asset in assets if asset['kind']=='character']
    known=[asset for asset in cast if matches(asset['name'],speaker)]
    action=shot['screen_action']
    # Some planning responses put the reporting verb in the speaker field.
    if not known and len(speaker)>2 and speaker[-1] in '说问答喊' and action.lstrip().startswith(speaker[:-1]):
        speaker=speaker[:-1]
        known=[asset for asset in cast if matches(asset['name'],speaker)]
    bound=[asset for asset in known if asset['id'] in refs]
    if not bound and len(known)==1 and len(refs)<5 and speaker in action:
        shot['reference_ids']=[*refs,known[0]['id']]
        bound=known
    if len(bound)!=1:
        return False
    shot['dialogue_speaker']=speaker
    return True


SPEAKER_PATCH = ('first_frame','last_frame','screen_action','handoff','camera','sound')
CHARACTER_FIELDS = ('design_note','signature','material_logic','image_prompt')


def bind_shot_reframe(agent,db,project,inputs):
    required={'plan_job','shot','problem'}
    if not required<=set(inputs) or set(inputs)-required-{'previous_reframe'}:
        raise ValueError('说话者修订须绑定完成的台本、镜号和实际退件原因。')
    if previous:=inputs.get('previous_reframe'):
        row=job(db,previous)
        old=json.loads(row['inputs'])
        if (row['project'],row['kind'],row['state'])!=(project,'film-shot-reframe','failed') or old!={
                key:inputs[key] for key in required}:
            raise ValueError('只接受同镜同台本的首次失败回执。')
    plan=job(db,inputs['plan_job'])
    if (plan['project'],plan['kind'],plan['state'])!=(project,'story-plan','completed'):
        raise ValueError('只接受本项目已完成的台本。')
    entry=verified(agent,result(plan))
    data=json.loads(entry.read_text())
    matching=[s for sc in data['scenes'] for s in sc['shots'] if s['id']==inputs['shot'] and s.get('dialogue')]
    if len(matching)!=1 or not isinstance(inputs['problem'],str) or '说话人' not in inputs['problem']:
        raise ValueError('所指镜头缺少真实对白或说话者退件。')
    return inputs


def speaker_reframe_patch(proposal,shot,assets):
    if not isinstance(proposal,dict) or not all(isinstance(proposal.get(key),str)
            and proposal[key].strip() and (key=='reason' or len(proposal[key].strip())<=900)
            for key in (*SPEAKER_PATCH,'reason')):
        raise ValueError('说话者修订须给完整的可拍动作、开结镜及接点。')
    known={asset['id']:asset for asset in assets}
    casting=proposal.get('performer_id')
    actor=known.get(casting) if isinstance(casting,str) else None
    new=None
    if actor is None and casting=='new':
        sheet=proposal.get('character')
        if not isinstance(sheet,dict) or not all(isinstance(sheet.get(key),str) and 2<=len(sheet[key].strip())<=550
                                                 for key in CHARACTER_FIELDS):
            raise ValueError('新增说话者须提供实际可生成的独立角色身份板。')
        casting='voice-role-'+sha256(shot['dialogue_speaker'].encode()).hexdigest()[:10]
        new={'id':casting,'kind':'character','name':shot['dialogue_speaker'],
             **{key:sheet[key].strip() for key in CHARACTER_FIELDS}}
        known[casting]=actor=new
    if not actor or actor['kind']!='character':
        raise ValueError('修订没有绑定已经存在或本次可生成的说话者。')
    from film_identity_lock import character_name, matches
    from film_speech import normalized_words
    original_speaker=shot['dialogue_speaker']
    speaker=character_name(actor['name'])
    if not new and not matches(actor['name'], original_speaker) and original_speaker not in actor['signature']:
        source=proposal.get('source_marker')
        if not (casting in shot['reference_ids'] and
                isinstance(source,str) and original_speaker in source and source in shot.get('source_excerpt','')
                and speaker in shot['screen_action'] and any(ch in source for ch in ('“','「','"'))
                and normalized_words(shot['dialogue']) in normalized_words(source)):
            raise ValueError('选中的身份板未说明该角色是实际说话人。')
    reference_ids=proposal.get('reference_ids')
    if (not isinstance(reference_ids,list) or not all(isinstance(key,str) and key in known for key in reference_ids)
            or len(reference_ids)!=len(set(reference_ids)) or not 1<=len(reference_ids)<=5 or casting not in reference_ids):
        raise ValueError('修订镜头须明确绑定说话者和实际可用参考图。')
    text=normalized_words(shot['dialogue'])
    action=proposal['screen_action'].strip()
    if not text:
        raise ValueError('修订缺少原镜锁定的对白。')
    if text not in normalized_words(action):
        action=f'{speaker}开口说「{shot["dialogue"]}」。{action}'
    patch={**{key:proposal[key].strip() for key in SPEAKER_PATCH},
           'screen_action':action,'dialogue_speaker':speaker,'reference_ids':reference_ids}
    return {'patch':patch,'character':new,'reason':proposal['reason'].strip()}


def run_shot_reframe(agent,db,row,inputs,out):
    from local_story_gateway import generate_json
    bind_shot_reframe(agent,db,row['project'],inputs)
    source=verified(agent,result(job(db,inputs['plan_job'])))
    package=json.loads(source.read_text())
    shots=[shot for scene in package['scenes'] for shot in scene['shots']]
    index=next(i for i,shot in enumerate(shots) if shot['id']==inputs['shot'])
    shot=shots[index]
    assets=package['bible']['assets']
    fields=('id','beat','screen_action','first_frame','last_frame','handoff','dialogue','dialogue_speaker','clip_seconds','reference_ids')
    scope={'current':{key:shot.get(key) for key in fields},
           'source_excerpt':shot.get('source_excerpt',''),
           'original_sound':shot.get('sound'),'reserved_post_sources':shot.get('post_sound_sources',[]),
           'previous':{key:shots[index-1].get(key) for key in fields} if index else None,
           'next':{key:shots[index+1].get(key) for key in fields} if index+1<len(shots) else None,
           'references':[{key:a[key] for key in ('id','kind','name','signature')} for a in assets],
           'failure':inputs['problem']}
    if previous_id:=inputs.get('previous_reframe'):
        previous_row=job(db,previous_id)
        scope['previous_reframe']=explain(agent,previous_row)
        scope['previous_approach']='曾让模型同时改整个动作和声源。改从原动作里定位一个能承担本句的人，再把对白和动作拆开编写。'
    choices=('给这一镜换可执行拍法，原台词、事件结果和镜长保持不变。'
             '精确绑定谁说这句话。电话或画外声若缺角色画面，改拍实际发声人、保留电话和前后反应的接点。'
             '用已有身份板保住身份。若原文用称谓而镜头动作已用本名，选择原镜已绑定的对应身份板，'
             '另返回 source_marker，逐字引用 source_excerpt 中同时包含该称谓与带引号台词的完整短段。'
             '只有实际角色无板才建立新角色板。保留还能接续的声音触点。'
             'screen_action 写说话人如何出声、开口方向和出声后做什么。原台词由锁定字段供给，禁止另写台词。'
             '返回 JSON {"performer_id":"参考编号或new","reference_ids":["参考编号"],'
             '"character":{"design_note":"设计依据","signature":"稳定身份","material_logic":"形体材质",'
             '"image_prompt":"单成人净背景正脸"},"first_frame":"开镜","last_frame":"出镜","screen_action":"表演",'
             '"handoff":"与两侧连接","camera":"机位","sound":"可听的原生场内声音",'
             '"source_marker":"称谓与本名不同时所用原句","reason":"如何保住因果"}。'
             '新角色在 reference_ids 写 new，旧角色省略 character。')
    agent.configure_text()
    previous=None
    for turn in range(2):
        proposal=generate_json(choices+agent.json_text({**scope,**({'previous_attempt':previous} if previous else {})}),2000,
                               routing={'stage':'实拍说话人修订','evidence':{'failure':inputs['problem']},
                                        'attempts':[previous] if previous else []})
        if proposal.get('performer_id')=='new' and isinstance(proposal.get('reference_ids'),list):
            ident='voice-role-'+sha256(shot['dialogue_speaker'].encode()).hexdigest()[:10]
            proposal={**proposal,'reference_ids':[ident if key=='new' else key for key in proposal['reference_ids']]}
        try:
            selected=speaker_reframe_patch(proposal,shot,assets)
            break
        except ValueError as error:
            if turn:
                raise
            previous={'response':proposal,'actual':str(error)}
    destination=out/'speaker-reframe.json'
    write_receipt(destination,{**selected,'shot':shot['id'],'plan_sha256':fingerprint(source)})
    return {'artifact':str(destination),'artifact_sha256':fingerprint(destination)}


def route_post_narration(plan, state):
    """Keep an explicitly planned voiceover out of the H3 actor contract."""
    narration=plan['film'].get('narration')
    if not narration:
        return
    cues={cue['shot_id']:cue for cue in narration['cues']}
    routes=state.setdefault('post_narration_routes',{})
    for scene in plan['scenes']:
        for shot in scene['shots']:
            ident=shot['id']
            speaker=shot.get('dialogue_speaker')
            text=shot.get('dialogue')
            sound=shot.get('sound','')
            if (speaker not in {'旁白','画外旁白'} or not text or '旁白' not in sound
                    or (ident not in routes and (ident in state['renders'] or ident in state.get('early_renders',{})))
                    or (ident in cues and cues[ident]['text']!=text)):
                continue
            if ident not in cues:
                narration['cues'].append({'shot_id':ident,'text':text,'start':0.15,
                    'end':round(shot['clip_seconds']-.5,6),
                    'delivery':'承接同一位片级旁白，在表演间自然进入。',
                    'sound_bridge':'保留现场环境声和听者的反应。'})
            routes[ident]=True
            shot['dialogue']=''
            shot['dialogue_speaker']=''
            shot['post_narration']=True
            issue=state['issues'].get(ident,{})
            if issue.get('step')=='shot-contract' and '说话人' in issue.get('actual',''):
                state['issues'].pop(ident)


def shot_contract(spec,shot,assets):
    from continuity_prompt_policy import VERSION
    refs=[assets[key] for key in shot['reference_ids']]
    duration=shot['clip_seconds']
    before,after={'picture':shot['first_frame']},{'picture':shot['last_frame']}
    changes={'picture':{'action':shot['screen_action'],'window':[0,duration]}} if before!=after else {}
    value={'style':spec['style'],'opening':shot['first_frame'],'action':shot['screen_action'],
           'outcome':shot['last_frame'],'camera':shot['camera'],'soundscape':shot['sound'],
           'pictures':[ref['picture'] for ref in refs],
           'continuity':{'scene':shot['scene_id'],'prompt_policy':VERSION,'before':before,'after':after,
                         'changes':changes,'beat':{'question':shot['beat'],'gain':shot['quality_check'],
                                                   'window':[0,duration]}}}
    if statement:=shot.get('lighting'):
        value['style'] += '。'+statement
    if statement:=shot.get('composition'):
        value['opening'] += '。'+statement
    if direction:=shot.get('direction'):
        from film_direction import picture_direction
        value['style'] += '。'+picture_direction(direction)
    if shot.get('post_narration'):
        value['soundscape']='只拍现场环境声。后期另录旁白，镜内没有角色开口，画面聚焦静听、手势和听者反应。'
        value['action']+='。保留手势与听者视线；人物保持闭口，不生成对白。'
        if changes:
            changes['picture']['action']=value['action']
    if reserved:=shot.get('post_sound_sources'):
        value['soundscape'] += ' Keep the remaining real on-set sound. Postproduction already supplies: ' + ', '.join(reserved) + '.'
    files=[]
    if shot['dialogue']:
        speaker=shot['dialogue_speaker']
        index,performer=visible_speaker(refs,speaker,shot['screen_action'],shot['dialogue'])
        value['speech']=[{'picture':index,'at':.35,'window':[.3,duration-.15],'text':shot['dialogue'],
                          'delivery':'speaks from established position with a natural pace'}]
        voice = spec['voices'].get(speaker) or spec['voices'].get(performer)
        if voice:
            files.append(voice)
            value['voices']=[index]
    compile_reference_prompt(value,shot['clip_seconds'],len(refs),len(files),False)
    return value,[ref['path'] for ref in refs],files


def repair_shot(agent,db,project,shot_id,shot,bad,state,out,*,dialogue_decision=None):
    from film_case_learning import lessons, truncated_line
    from film_rejection import execution_decision
    from local_story_gateway import generate_json

    evidence=explain(agent,bad)
    if dialogue_decision is not None:
        evidence['dialogue_decision']=dialogue_decision
    if result(bad).get('signal')=='h3_status_pending':
        # Query exhaustion is not evidence that a take failed or that its prompt should change.
        return {**evidence,'next':'查询原 H3 任务号并核对服务历史。','decision':'needs_provider_evidence'}
    render=job(db,state['renders'][shot_id])
    original=json.loads(render['inputs'])
    history=state.setdefault('shot_recovery',{}).setdefault(shot_id,[])
    if history and history[-1]['render']==render['id']:
        history[-1]['returned']=evidence
    if bad['state']=='blocked' or result(bad).get('signal') in {'content_filter','ResponsibleAIPolicyViolation'}:
        return {**evidence,'attempts':history,'next':'确认可制作的表达方式。'}

    contract=original.get('shot_contract')
    if not contract:
        return {**evidence,'attempts':history,'next':'复用素材缺原拍摄合同。保留原片并定位替换区间。'}
    prior=json.loads(agent.personal_file(contract).read_text())
    routes={step['route'] for step in history}
    execution=execution_decision(bad,result(bad))
    if bad['kind']=='render' and execution.get('route')=='Retry' and not routes:
        used = original.get('execution_retry', 0)
        if used == 0 and agent.source_versions('render',original)==original.get('source_versions'):
            original.update(execution_retry=used+1,retry_source=bad['id'])
            route='Retry'
            decision={'reason':execution['reason']}
        else:
            return {**evidence,'attempts':history,'next':'核对执行回执和已绑定的原规格。'}
    else:
        if 'Redesign' in routes:
            return {**evidence,'attempts':history,'next':'两种镜头表达均失败，需要确认另一个可见叙事证据。'}
        route='Redesign' if 'Repair' in routes else 'Repair'
        agent.configure_text()
        allowed=('opening','action','camera','outcome','soundscape','speech_delivery') if route=='Repair' else (
                 'action','camera','opening','outcome','speech_delivery')
        current={k:prior[k] for k in allowed if k in prior}
        if 'speech' in prior:
            current['speech_delivery']=prior['speech'][0]['delivery']
        prior_changes={entry.get('field') for entry in history if entry['route']!='Retry'}
        actual=evidence.get('actual')
        experience=(lessons(db,project,['speech-window-truncation']) if bad['kind']=='dialogue-evidence'
                    and isinstance(actual,list) and any(truncated_line(line) for line in actual) else [])
        decision=generate_json(
            '根据本次真实失败、之前采用的办法及返回内容继续制作。保留同一关键事件、对白原句、说话人和参考。'
            + ('换机位或调度，使同一事实由另一种可见动作或表演承载，别重复之前方法。'
               if route=='Redesign' else '选择对故障最直接的一项局部修改。') +
            '同期对白缺字时可改 speech_delivery，要求说完整后再反应或收镜。'
            '选择 current 里现有且之前未试过的字段。只返回 {"field":"字段","value":"新规格","reason":"依据"}。'
            '若确实无法在既定事实下修，返回 {"reason":"还需什么证据或确认"}。'
            +agent.json_text({'expected':shot['quality_check'],'current':current,
                              'related_repair_evidence':experience,'failure':evidence,'attempts':history})[:20000],2700,
            routing={'stage':'镜头定点返修','evidence':evidence,'attempts':history})
        field,value=decision.get('field'),decision.get('value')
        if (field not in current or field in prior_changes or not isinstance(value,str) or not value.strip()
                or value.strip()==current[field].strip() or not isinstance(decision.get('reason'),str)
                or not decision['reason'].strip()):
            return {**evidence,'attempts':history,'proposal':decision,'next':'需要一种不同且可执行的镜头表达。'}
        if experience:
            decision['learned_methods']=[item['方法'] for item in experience]
        if field=='speech_delivery':
            prior['speech'][0]['delivery']=value.strip()
        else:
            prior[field]=value.strip()
        continuity=prior['continuity']
        if field=='opening':
            continuity['before']['picture']=prior[field]
        if field=='outcome':
            continuity['after']['picture']=prior[field]
        if field in {'opening','action','outcome'}:
            continuity['changes']=({'picture':{'action':prior['action'],'window':[0,original['duration']]}}
                                   if continuity['before']!=continuity['after'] else {})
        try:
            compile_reference_prompt(prior,original['duration'],len(original['references']),len(original.get('voices',[])),False)
        except (KeyError,ValueError) as exc:
            return {**evidence,'attempts':history,'proposal':decision,'validation':str(exc),
                    'next':'修订需能编译为完整拍摄合同。'}
        filename=out/f'{shot_id}-{route.lower()}.json'
        write_receipt(filename,prior)
        original.pop('source_versions',None)
        original['shot_contract']=str(filename)
    new=enqueue(agent,db,project,'render',original)
    history.append({'route':route,'before':render['id'],'render':new,'failure':evidence,**decision})
    state['renders'][shot_id]=new
    state['speech'].pop(shot_id,None)
    return None


def production_bible(agent,project,bible):
    profile_dir=agent.ROOT/'inputs'/'approved-visual-profile'/project
    path=profile_dir/'profile.json'
    if not path.is_file():
        return bible
    profile=json.loads(agent.personal_file(path).read_text())
    if profile.get('project')!=project or not profile.get('medium'):
        raise ValueError('已批准美术规格与项目不符。')
    refs={}
    for row in profile.get('references',[]):
        ref=agent.personal_file(profile_dir/row['file'])
        if ref.parent!=profile_dir or fingerprint(ref)!=row['sha256']:
            raise ValueError('已批准的身份板或场景板指纹已改变。')
        refs[(row['kind'],row['name'])]={**row,'path':str(ref)}
    medium=bible['visual_medium'] if bible.get('visual_direction') else profile['medium']
    return {**bible,'visual_medium':medium,'approved_references':refs,'profile_sha256':fingerprint(path)}


def reference_image_receipts(agent, project, row):
    folder=agent.ROOT/'artifacts'/project/row['id']
    route=folder/'reference-image-route.json'
    review=folder/'reference-review.json'
    failure=folder/'reference-image-failure.json'
    return (folder/'reference.png', review, json.loads(route.read_text()) if route.is_file() else {},
            json.loads(failure.read_text()) if failure.is_file() else {})


def recovered_reference(agent, db, project, row, route):
    """Continue at the incomplete stage, with evidence that the prerequisite finished."""
    from media_harness_shared.repair import automatic_recovery, case_digest, recovery_proof

    prior=json.loads(row['inputs'])
    raw, review, previous_route, provider_failure=reference_image_receipts(agent,project,row)
    previous_recovery=prior.get('reference_recovery',{})
    media_waiting_for_review=raw.is_file() and not review.is_file()
    if media_waiting_for_review:
        from PIL import Image

        expected=(832,832) if prior['asset']['kind']=='character' else (1152,640)
        try:
            with Image.open(agent.personal_file(raw)) as image:
                if image.format!='PNG' or image.size!=expected:
                    return None
                image.verify()
            digest=fingerprint(raw)
        except (OSError,ValueError):
            return None
        if previous_recovery.get('image',{}).get('sha256')==digest:
            return None
        dependency=row['id']+':reference-image'
        recovery={'image':{'path':str(raw),'sha256':digest}}
    else:
        if not route or not route.get('execution_profile'):
            return None
        epoch=route.get('service_epoch')
        if not epoch or previous_recovery.get('service_epoch')==epoch:
            return None
        transport=(result(row).get('signal')=='transport' and
                   str(result(row).get('trace_id','')).startswith('h3-image-'))
        changed_profile=(previous_route.get('endpoint')==route['endpoint']
                         and previous_route.get('physical_gpu')==route['physical_gpu']
                         and previous_route.get('execution_profile')!=route['execution_profile'])
        capacity_failed=provider_failure.get('provider',{}).get('error_type')=='OutOfMemoryError'
        if raw.is_file() or not (transport or changed_profile or capacity_failed):
            return None
        witnesses=db.execute("""
            SELECT id,project,result FROM jobs
            WHERE kind='film-reference' AND state='completed' AND updated_at>?
              AND json_extract(inputs,'$.asset.kind')=?
              AND json_extract(result,'$.artifact_sha256') IS NOT NULL
            ORDER BY updated_at DESC LIMIT 8
            """,(max(row['updated_at'],route['service_started']),prior['asset']['kind']))
        for witness in witnesses:
            proof=result(witness)
            try:
                image=verified(agent,proof)
                used=json.loads((image.parent/'reference-image-route.json').read_text())
                if (any(used.get(key)!=route[key] for key in ('endpoint','physical_gpu','execution_profile'))
                        or used.get('service_epoch',epoch)!=epoch):
                    continue
            except (OSError,ValueError):
                continue
            break
        else:
            # A confirmed disconnected request has no active backend to duplicate.
            # One original requirement per kind verifies the new instance.
            probe=db.execute("""
                SELECT 1 FROM jobs WHERE kind='film-reference'
                  AND json_extract(inputs,'$.asset.kind')=?
                  AND json_extract(inputs,'$.reference_recovery.probe_epoch')=? LIMIT 1
            """,(prior['asset']['kind'],epoch)).fetchone()
            if not transport or probe or row['updated_at']>=route['service_started']:
                return None
            return {**prior,'reference_recovery':{'failed':row['id'],'service_epoch':epoch,
                'execution_profile':route['execution_profile'],'probe_epoch':epoch,
                'terminal_transport':result(row),'service':route,'request_sha256':sha256(row['inputs'].encode()).hexdigest()}}
        dependency,digest=witness['id'],proof['artifact_sha256']
        recovery={'service_witness':dependency,'witness_sha256':digest,
                  'execution_profile':route['execution_profile'],'service_epoch':epoch}

    native_id=row['id']
    error=row['error'] or ''
    failure=case_digest('film-reference-failure',[native_id,prior,result(row),previous_route,provider_failure,error])
    evidence=[{'kind':'completed_dependency','native_id':native_id,'dependency':dependency,'sha256':digest}]
    decision=automatic_recovery(native_id=native_id,state=row['state'],
                                action='film-reference',failure=failure,evidence=evidence)
    if decision['state']!='ready':
        return None
    return {**prior,'reference_recovery':{**recovery,'failed':native_id,'failure':error,
        'observed_failure':provider_failure,
        'proof':recovery_proof(native_id=native_id,failure=failure,evidence=evidence)}}


def ready_references(agent,db,project,spec,bible,needed,state):
    catalog={asset['id']:asset for asset in bible['assets']}
    refs={}
    route=None
    recovering=set()
    for key in needed.keys() & state['references'].keys():
        identifier=state['references'][key]
        if isinstance(identifier,str):
            pending=job(db,identifier)
            if pending['state'] in ACTIVE:
                recovery=json.loads(pending['inputs']).get('reference_recovery')
                if recovery:
                    recovering.add((catalog[key]['kind'],bool(recovery.get('image'))))
    for key in sorted(needed,key=lambda key: (-needed[key],key)):
        asset=catalog[key]
        approved=bible.get('approved_references',{}).get((asset['kind'],asset['name']))
        supplied=spec.get('references',{}).get(key,approved)
        material=[asset,bible['visual_medium']]
        if approved:
            material.append(approved)
        signature=sha256(agent.json_text(material).encode()).hexdigest()
        bindings=state.setdefault('reference_bindings',{})
        if key in bindings and bindings[key]!=signature:
            state['references'].pop(key,None)
            state['issues'].pop('reference/'+key,None)
            state.get('reference_repairs',{}).pop(key,None)
        bindings[key]=signature
        if key not in state['references']:
            if entry:=supplied:
                path=agent.personal_file(entry['path'])
                picture={'role':asset['kind'],'use':asset['name'],
                         'people':'single' if asset['kind']=='character' else 'none'}
                if 'face_boxes' in entry:
                    picture['face_boxes']=entry['face_boxes']
                check_reference(picture,path)
                state['references'][key]={'path':str(path),'picture':picture,'name':asset['name']}
            else:
                state['references'][key]=enqueue(agent,db,project,'film-reference',
                    {'asset':asset,'style':bible['visual_medium']})
        entry=state['references'][key]
        if isinstance(entry,dict):
            refs[key]=entry
            state['issues'].pop('reference/'+key,None)
            continue
        r=job(db,entry)
        if r['state']=='completed':
            data=result(r)
            refs[key]={'path':str(verified(agent,data)),'picture':data['picture'],'name':asset['name']}
            state['issues'].pop('reference/'+key,None)
        elif r['state'] in STOPPED:
            reviews=state.setdefault('reference_repairs',{})
            receipt=agent.ROOT/'artifacts'/project/r['id']/'reference-review.json'
            previous_input=json.loads(r['inputs'])
            error=r['error'] or ''
            portrait=(asset['kind']=='character' and previous_input.get('replaces')
                      and previous_input.get('strategy')!='native-portrait'
                      and receipt.is_file()
                      and (json.loads(receipt.read_text()).get('valid') is not True
                           or any(s in error for s in ('脸部源像素短边不足','脸部中心细节不足','脸框超出原始图像'))))
            isolated=(asset['kind'] in {'location','prop'} and previous_input.get('replaces')
                      and previous_input.get('strategy')!='isolated-reference'
                      and '参考图未通过实际用途检查' in error
                      and receipt.with_name('reference-redesign.json').is_file())
            if route is None:
                route=film_image_health(agent) or {}
            recovery=None
            reuse_image=(receipt.with_name('reference.png').is_file() and not receipt.is_file())
            recovery_slot=(asset['kind'],reuse_image)
            if r['state']=='failed' and recovery_slot not in recovering:
                recovery=recovered_reference(agent,db,project,r,route)
            if recovery:
                state['references'][key]=enqueue(agent,db,project,'film-reference',recovery)
                recovering.add(recovery_slot)
                state['issues'].pop('reference/'+key,None)
            elif r['state']=='failed' and receipt.is_file() and (key not in reviews or portrait or isolated):
                reviews[key]=r['id']
                strategy='native-portrait' if portrait else 'isolated-reference' if isolated else None
                revision={'strategy':strategy} if strategy else {}
                state['references'][key]=enqueue(agent,db,project,'film-reference',
                    {'asset':asset,'style':bible['visual_medium'],'replaces':str(receipt),
                     'previous_review_sha256':fingerprint(receipt),**revision})
                state['issues'].pop('reference/'+key,None)
            else:
                state['issues']['reference/'+key]=explain(agent,r)
    return refs


def capture_checkpoint(agent,spec,project,planning):
    inputs=json.loads(planning['inputs'])
    own=agent.ROOT/'artifacts'/project/planning['id']/'scene-planning.json'
    paths=[own]
    if inherited:=inputs.get('outline_recovery_from'):
        previous=agent.personal_file(inherited)
        if (previous.parent.parent==own.parent.parent
                and fingerprint(previous)==inputs.get('source_versions',{}).get(inherited)):
            paths.append(previous)
    for path in paths:
        if path.is_file():
            checkpoint=json.loads(path.read_text())
            if (checkpoint.get('source_sha256')==spec['input_versions'].get(spec['source'])
                    and checkpoint.get('format')==spec['format'] and checkpoint.get('ready_picture')
                    and checkpoint['ready_picture']['bible'].get('visual_direction','')==
                    inputs.get('options',{}).get('visual_direction','')):
                return checkpoint
    return None


def checkpoint_shots(agent,checkpoint):
    picture=checkpoint['ready_picture']
    listed={item['id']:item['reference_ids'] for item in picture['shots']}
    stop_at=min((int(key) for key in checkpoint.get('shooting_holds',{})),default=float('inf'))
    independent=bool(picture.get('isolated_screenplay_parts'))
    candidates={}
    for scene in checkpoint.get('shoot_scripts',{}).values():
        scene_id = scene.get('scene_id')
        # Older checkpoints also stored script drafts here. Only completed shooting records can stage footage.
        if not isinstance(scene_id, str) or not isinstance(scene.get('shots'), list):
            continue
        match=re.fullmatch('novel-act-([0-9]+)',scene_id)
        if not match or int(match[1])>=stop_at:
            continue
        in_scene=scene['shots'][1:-1] if independent else scene['shots']
        for shot in in_scene:
            ident=shot['id']
            if (ident in listed and listed[ident] == shot['reference_ids']
                    and re.fullmatch('[a-zA-Z0-9_-]+', ident) and shot.get('scene_id', scene_id) == scene_id):
                shot = {**shot, 'scene_id': scene_id}
                candidates.setdefault(ident, {})[agent.json_text(shot)] = shot
    return {ident:next(iter(candidates[ident].values())) for ident in listed
            if ident in candidates and len(candidates[ident])==1}


def capture_recipe(agent,spec,shot,refs,style,*,visual_direction=None):
    contract,pictures,voices=shot_contract({'style':style,'voices':spec.get('voices',{})},shot,refs)
    if visual_direction:
        contract['film_visual_medium']=style
    receipt={'contract':contract,'references':pictures,'voices':voices,
             'duration':shot['clip_seconds'],'quality':'final','size':'1536x864'}
    return capture_signature(agent, receipt), receipt


def capture_signature(agent, receipt):
    paths = [*receipt['references'], *receipt['voices']]
    versions = {path: fingerprint(agent.personal_file(path)) for path in paths}
    return sha256(agent.json_text([receipt, versions]).encode()).hexdigest()


def enqueue_capture(agent,db,project,ident,signature,receipt,out):
    path=out/f'{ident}-{signature}.json'
    write_receipt(path,receipt['contract'])
    return enqueue(agent,db,project,'render',{'shot_contract':str(path),
                    **{key:value for key,value in receipt.items() if key!='contract'}})


def apply_look_redesign(agent, receipt, route):
    if route['method'] == 'change-camera':
        receipt['contract']['camera'] = route['instruction'].strip()
    elif route['method'] == 'paint-opening':
        path = agent.personal_file(route['plate'])
        if fingerprint(path) != route['plate_sha256']:
            raise ValueError('批准的首帧已变化。')
        receipt['references'].append(str(path))
        shot = receipt['contract']
        shot['pictures'].append(route['picture'])
        shot['opening'] += ('。以最后一张构图参考呈现开镜。此镜沿用其笔触、表面质感与光线，'
                            '随后执行以下动作和结尾，人物身份和道具继续以各自参考为准。')
        shot['continuity']['before']['picture'] = shot['opening']
    else:
        raise ValueError('未实现的首镜拍法。')
    compile_reference_prompt(receipt['contract'], receipt['duration'], len(receipt['references']),
                             len(receipt['voices']), False)
    return capture_signature(agent, receipt)


def approved_capture_medium(agent, db, project, spec, bible, shots, refs, state, out):
    if not (profile := bible.get('profile_sha256')):
        return bible['visual_medium']
    stages = state.setdefault('style_calibration', {})
    guard = stages.setdefault(profile, {'samples': [], 'medium': bible['visual_medium']})
    if guard.get('approved'):
        return guard['medium']
    guard['medium'] = bible['visual_medium']
    if guard.get('issue'):
        return None
    rounds = guard['samples']
    if rounds:
        previous = rounds[-1]
        filmed = job(db, previous['render'])
        if filmed['state'] in ACTIVE:
            return None
        if filmed['state'] == 'completed':
            if 'review' not in previous:
                previous['review'] = enqueue(agent, db, project, 'film-look-review',
                    {'render_id': filmed['id'], 'profile_sha256': profile}, [filmed['id']])
            checked = job(db, previous['review'])
            if checked['state'] in ACTIVE:
                return None
            if checked['state'] == 'completed':
                answer = json.loads(verified(agent, result(checked)).read_text())['review']
                previous['finding'] = answer
                identity_needed = any(item.get('finding', {}).get('identity') == 'drift' for item in rounds[:-1])
                if answer['medium'] == 'matches' and (
                        answer['identity'] == 'matches' or (answer['identity'] == 'not_visible' and not identity_needed)):
                    guard['approved'] = checked['id']
                    guard.pop('issue', None)
                    take = state.get('early_renders', {}).get(previous['shot'])
                    if take and previous.get('base_signature') and take['job'] == filmed['id']:
                        take['approved_base'] = previous['base_signature']
                    if state.get('hold', {}).get('reason') == '两条首镜样本仍需美术复核':
                        state.pop('hold')
                    return guard['medium']
            else:
                previous['finding'] = explain(agent, checked)
        else:
            previous['finding'] = explain(agent, filmed)

    route = None
    if rounds:
        from film_style_review import METHODS
        reviews = [sample['review'] for sample in rounds
                   if sample.get('review') and 'medium' in sample.get('finding', {})]
        if not reviews:
            guard['issue'] = '当前没有已完成的美术审片可供选择新拍法。'
            return None
        redesigns = guard.setdefault('redesigns', [])
        if not redesigns or redesigns[-1].get('used'):
            if len(redesigns) > len(METHODS):
                guard['issue'] = '已经评估可执行的拍法与留用条件，现有回片缺少采用依据。'
                return None
            task = enqueue(agent, db, project, 'film-look-redesign',
                {'profile_sha256': profile, 'reviews': reviews, 'prior': [item['job'] for item in redesigns]})
            redesigns.append({'job': task})
        attempt = redesigns[-1]
        designer = job(db, attempt['job'])
        if designer['state'] in ACTIVE:
            return None
        if designer['state'] != 'completed':
            attempt.update(used=True, finding=explain(agent, designer))
            return None
        route = json.loads(verified(agent, result(designer)).read_text())
        if not route['usable']:
            attempt.update(used=True, finding=route)
            if route['method'] == 'hold':
                guard['issue'] = route['evidence']
            return None

    early = state.setdefault('early_renders', {})
    candidates = {rounds[-1]['shot']: shots[rounds[-1]['shot']]} if rounds and rounds[-1]['shot'] in shots else shots
    for ident, shot in candidates.items():
        if ident in spec.get('reuse', {}) or not all(key in refs for key in shot['reference_ids']):
            continue
        try:
            signature, rule = capture_recipe(agent, spec, shot, refs, guard['medium'],
                                             visual_direction=bible.get('visual_direction'))
        except (KeyError, ValueError):
            continue
        base = signature
        if route and route['method'] == 'continue-with-note':
            candidate = next(sample for sample in rounds if sample['render'] == route['render'])
            if candidate['shot'] != ident:
                guard['issue'] = '留用建议涉及已换场或不在当前分镜的镜头。'
                return None
            captured = job(db, candidate['render'])
            if result(captured).get('sha256') != route['source_sha256']:
                raise ValueError('留用说明与实际回片版本不同。')
            if candidate.get('base_signature', base) != base:
                guard['issue'] = '留用回片的拍摄条件和当前分镜不同。'
                return None
            previous_input = json.loads(captured['inputs'])
            previous_contract = json.loads(agent.personal_file(previous_input['shot_contract']).read_text())
            if any(previous_contract.get(key) != rule['contract'].get(key) for key in ('action','outcome','speech')):
                guard['issue'] = '留用回片的动作、结果或对白已被改编。'
                return None
            early[ident] = {'signature': candidate['signature'], 'approved_base': base, 'job': candidate['render']}
            guard['approved'] = route['review']
            state.setdefault('quality_notes', {})['look/' + ident] = {
                'shot': ident, 'render': candidate['render'], 'media_sha256': route['source_sha256'],
                'reason': route['evidence'], 'note': route['instruction'], 'decision': attempt['job']}
            attempt['used'] = True
            if state.get('hold', {}).get('reason') == '两条首镜样本仍需美术复核':
                state.pop('hold')
            return guard['medium']
        if route:
            try:
                signature = apply_look_redesign(agent, rule, route)
            except (KeyError, ValueError) as exc:
                attempt.update(used=True, finding={'method': route['method'], 'evidence': str(exc)})
                return None
            if signature in {sample['signature'] for sample in rounds}:
                attempt.update(used=True, finding={'method': route['method'], 'evidence': '新规格与已试版本一致。'})
                return None
        known = early.get(ident)
        if known and known['signature'] == signature:
            render = known['job']
        else:
            if known:
                state.setdefault('prior_early_renders', {})[f'prior-{ident}-{known["job"][:8]}'] = known['job']
            render = enqueue_capture(agent, db, project, ident, signature, rule, out)
            early[ident] = {'signature': signature, 'job': render}
        sample = {'shot': ident, 'render': render, 'signature': signature, 'base_signature': base}
        if route:
            sample['redesign'] = attempt['job']
            attempt.update(used=True, render=render)
        rounds.append(sample)
        break
    return None


def independent_capture_ids(bible, shots, state):
    """Keep a specific problem scene out of the queue while other scenes can shoot."""
    guard = state.get('style_calibration', {}).get(bible.get('profile_sha256'), {})
    sample_ids = {sample['shot'] for sample in guard.get('samples', [])}
    held_scenes = {shots[ident]['scene_id'] for ident in sample_ids if ident in shots}
    if not held_scenes:
        return set()
    return {ident for ident, shot in shots.items() if shot['scene_id'] not in held_scenes}


def stage_planned_references(agent,db,project,spec,planning,state,out):
    checkpoint=capture_checkpoint(agent,spec,project,planning)
    if not checkpoint:
        return
    picture=checkpoint['ready_picture']
    bible=production_bible(agent,project,picture['bible'])
    assets={item['id'] for item in bible['assets']}
    needed=Counter(key for shot in picture['shots'] if shot['id'] not in spec.get('reuse',{})
                   for key in shot['reference_ids'] if key in assets)
    refs=ready_references(agent,db,project,spec,bible,needed,state)
    shots=checkpoint_shots(agent,checkpoint)
    if shots:
        from film_production_checklist import plan_units

        scenes={}
        for shot in shots.values():
            scene=scenes.setdefault(shot['scene_id'], {'scene_id':shot['scene_id'],'shots':[]})
            scene['shots'].append(shot)
        for source_scene in checkpoint['shoot_scripts'].values():
            if (scene_id:=source_scene.get('scene_id')) in scenes:
                scenes[scene_id].update({field:source_scene[field] for field in ('title','coverage_note')
                                         if field in source_scene})
        for scene_id,scene in scenes.items():
            scene.setdefault('title', f"第 {scene_id.rsplit('-',1)[-1]} 场")
        projection={'scenes':list(scenes.values())}
        plan_units(out,projection,sha256(agent.json_text(projection).encode()).hexdigest(),partial=True)
    medium=approved_capture_medium(agent,db,project,spec,bible,shots,refs,state,out)
    if medium is None:
        independent = independent_capture_ids(bible, shots, state)
        shots = {ident: shot for ident, shot in shots.items() if ident in independent}
        medium = bible['visual_medium']
    early=state.setdefault('early_renders',{})
    in_flight=sum(job(db,item['job'])['state'] in ACTIVE for item in early.values())
    video_load=db.execute("SELECT count(*) FROM jobs WHERE kind='render' AND state IN ('queued','running')").fetchone()[0]
    budget=min(2-in_flight,6-video_load,8-len(early))
    if budget<=0:
        return
    for ident,shot in shots.items():
        if ident in spec.get('reuse',{}) or not all(key in refs for key in shot['reference_ids']):
            continue
        known=early.get(ident)
        if known and (job(db,known['job'])['state'] in ACTIVE or not bible.get('approved_references')):
            continue
        try:
            signature,rule=capture_recipe(agent,spec,shot,refs,medium,
                                          visual_direction=bible.get('visual_direction'))
        except (KeyError,ValueError):
            continue
        if known and signature in (known['signature'], known.get('approved_base')):
            continue
        if known:
            state.setdefault('prior_early_renders',{})[f'prior-{ident}-{known["job"][:8]}']=known['job']
        early[ident]={'signature':signature,'job':enqueue_capture(agent,db,project,ident,signature,rule,out)}
        budget-=1
        if budget==0:
            return


def runtime_floor(format):
    return {'story':300,'feature':601}.get(format,0)


def playable_frames(plan):
    from rented_h3 import native_frames

    return sum(native_frames(shot['clip_seconds']) for scene in plan['scenes'] for shot in scene['shots'])


def select_runtime_additions(plan, candidates):
    """Use the director's ordering until the actual frame shortfall is covered."""
    from rented_h3 import native_frames

    missing=runtime_floor(plan['film']['kind'])*24-playable_frames(plan)
    existing={shot['id'] for scene in plan['scenes'] for shot in scene['shots']}
    selected={}
    for anchor, shots in candidates.items():
        if anchor not in existing:
            raise ValueError('补镜的上游接点不在这版台本。')
        for shot in shots:
            if missing<=0:
                return selected
            digest=sha256(json.dumps([anchor,shot['screen_action']],ensure_ascii=False).encode()).hexdigest()[:24]
            ident='native-extension-'+digest
            if ident in existing:
                raise ValueError('补镜动作重复或身份冲突。')
            existing.add(ident)
            selected.setdefault(anchor,[]).append({**shot,'id':ident})
            missing-=native_frames(shot['clip_seconds'])
    if missing>0:
        raise ValueError('可用叙事补镜无法覆盖当前真实帧数差额。')
    return selected


def apply_runtime_extension(plan, additions):
    cursor=0
    times={}
    for scene in plan['scenes']:
        previous=scene['shots']
        expanded=[]
        left={}
        right={}
        for index,shot in enumerate(previous,1):
            left[index]=len(expanded)+1
            expanded.extend((shot,*additions.get(shot['id'],[])))
            right[index]=len(expanded)
        for segment in scene['music']:
            segment['first']=left[segment['first']]
            segment['last']=right[segment['last']]
            if 'accent_shot' in segment:
                segment['accent_shot']=left[segment['accent_shot']]
        scene['shots']=expanded
        for shot in expanded:
            times[shot['id']]=cursor
            cursor+=shot['clip_seconds']
    for cue in plan['film']['narration']['cues']:
        cue['timeline_start']=round(times[cue['shot_id']]+cue['start'],2)


def plan_runtime_extension(agent,inputs,out):
    from novel_film import expandable_film_shots
    from film_recovery_actions import feedback

    path=agent.personal_file(inputs['plan'])
    checksum=fingerprint(path)
    if checksum!=inputs['plan_sha256']:
        raise ValueError('片长补镜必须使用同一版已锁台本。')
    plan=json.loads(path.read_text())
    minimum=runtime_floor(plan['film']['kind'])
    if not minimum or playable_frames(plan)>=minimum*24:
        raise ValueError('当前成片规格无需新增叙事动作。')
    agent.configure_text()
    previous = feedback(agent,inputs,checksum)
    before=playable_frames(plan)
    candidates=[]
    after=before
    try:
        additions=expandable_film_shots(plan['film']['source_title'],plan['scenes'],plan['film']['coverage'],
                                    minimum,plan['options'],plan['bible'],native_h3=True,
                                    repair_feedback=previous,on_answer=candidates.append)
        apply_runtime_extension(plan,additions)
        after=playable_frames(plan)
        if after<minimum*24 or after<=before:
            raise ValueError('新增剧情镜头的 H3 实际帧格仍未达到最低时长。')
    except ValueError as error:
        if candidates:
            issue = {'before_frames':before, 'attempted_frames':after, 'required_frames':minimum*24,
                     'failed_check':str(error), 'rejected_proposal':candidates[0]}
            key = sha256(agent.json_text(issue).encode()).hexdigest()
            write_receipt(out/'runtime-repair-evidence.json',
                          {'input_sha256':checksum,'case_sha256':key,**issue})
        raise
    receipt=out/'runtime-extension.json'
    write_receipt(receipt,{'plan_sha256':checksum,'additions':additions,'before_frames':before,'after_frames':after})
    return {'artifact':str(receipt),'artifact_sha256':fingerprint(receipt),
            'before_frames':before,'after_frames':after}


def check_early_speech(agent,db,project,state):
    for take in state.get('early_renders',{}).values():
        if 'speech' in take:
            continue
        render=job(db,take['job'])
        if render['state']!='completed':
            continue
        inputs=json.loads(render['inputs'])
        contract=agent.personal_file(inputs['shot_contract'])
        if fingerprint(contract)!=inputs.get('source_versions',{}).get(inputs['shot_contract']):
            continue
        lines=json.loads(contract.read_text()).get('speech',[])
        if not lines:
            take['speech']=None
            continue
        source=verified(agent,result(render),digest='sha256')
        take['speech']=enqueue(agent,db,project,'dialogue-evidence',
            {'source':str(source),'source_sha256':result(render)['sha256'],
             'lines':[{'text':lines[0]['text'],'in':0,'out':None}]},[render['id']])


def advance(agent,db,row,spec,out):
    from film_project_delivery import deliver, edit_omissions, make_assembly, recover_mix, recover_optional_shots, start_narration
    project=row['project']
    ledger=out/'project-state.json'
    state=json.loads(ledger.read_text()) if ledger.is_file() else {
        'references':{},'renders':{},'speech':{},'repairs':{},'issues':{},'reused':[]}
    for name,digest in spec['input_versions'].items():
        if fingerprint(agent.personal_file(name))!=digest:
            stop(out,state,'提交的输入版本已经变化',{'input':name,'expected':digest})
    check_early_speech(agent,db,project,state)
    if 'plan_file' in spec:
        plan_file=agent.personal_file(spec['plan_file'])
    else:
        if 'plan_id' in spec:
            state['plan']=spec['plan_id']
        if 'plan' not in state:
            inputs={'options':{},'native_foley':True,**spec.get('planning_inputs',{}),
                    **{k:spec[k] for k in ('source','title','format','options') if k in spec}}
            inputs['options']={key:value for key,value in inputs['options'].items() if key!='review_direction'}
            state['plan']=enqueue(agent,db,project,'story-plan',inputs)
            defer(out,state,'正在改编小说')
        planning=job(db,state['plan'])
        if planning['state']!='completed' and 'source' in spec:
            stage_planned_references(agent,db,project,spec,planning,state,out)
        if planning['state'] in STOPPED:
            recover_plan(agent,db,project,state,planning,out)
        if planning['state']!='completed':
            defer(out,state,'已锁定的分镜先拍，其余继续改编' if state.get('early_renders') else '正在改编小说')
        plan_file=verified(agent,result(planning))
    plan=json.loads(plan_file.read_text())
    if plan['film']['kind']!=spec['format']:
        stop(out,state,'台本片型与提交不一致',{'expected':spec['format'],'actual':plan['film']['kind']})
    from film_coverage_edit import apply_cut
    plan = apply_cut(agent,db,row,plan,plan_file,state,out)
    plan = edit_omissions(plan, state.get('editorial_omissions', {}))
    route_post_narration(plan, state)
    for shot in (shot for scene in plan['scenes'] for shot in scene['shots']):
        if (shot['id'] not in state['renders'] and shot['id'] not in spec.get('reuse',{})
                and bind_existing_speaker(shot,plan['bible']['assets'])):
            issue=state['issues'].get(shot['id'],{})
            if issue.get('step')=='shot-contract' and '说话人' in issue.get('actual',''):
                state['issues'].pop(shot['id'])
            state.get('speaker_reframes',{}).pop(shot['id'],None)
            continue
        if shot.get('post_narration') or not (revision:=state.get('speaker_reframes',{}).get(shot['id'])):
            continue
        reframe=job(db,revision)
        if reframe['state']!='completed':
            continue
        data=json.loads(verified(agent,result(reframe)).read_text())
        if data['shot']!=shot['id'] or data['plan_sha256']!=fingerprint(plan_file):
            continue
        shot.update(data['patch'])
        character=data.get('character')
        if character and not any(a['id']==character['id'] for a in plan['bible']['assets']):
            plan['bible']['assets'].append(character)
        state['issues'].pop(shot['id'],None)
    from film_production_checklist import apply_performance_repairs, dispatch_performance_repair
    apply_performance_repairs(agent,db,plan_file,plan,state)
    if (runtime_floor(spec['format']) and plan.get('film',{}).get('coverage')
            and playable_frames(plan)<runtime_floor(spec['format'])*24):
        if 'runtime_extension' not in state:
            state['runtime_extension']=enqueue(agent,db,project,'film-runtime-extension',
                {'plan':str(plan_file),'plan_sha256':fingerprint(plan_file)})
        extension=job(db,state['runtime_extension'])
        if extension['state']=='completed':
            supplement=json.loads(verified(agent,result(extension)).read_text())
            if supplement['plan_sha256']!=fingerprint(plan_file):
                raise ValueError('叙事补镜与当前台本版本不同。')
            before=playable_frames(plan)
            selected=select_runtime_additions(plan,supplement['additions'])
            apply_runtime_extension(plan,selected)
            if state.get('runtime_cut_decision')!=extension['id']:
                write_receipt(out/'runtime-cut-decision.json',{'based_on':extension['id'],'before_frames':before,
                             'after_frames':playable_frames(plan),'selected':selected})
                state['runtime_cut_decision']=extension['id']
            if state.get('hold',{}).get('reason')=='台本的镜头编号不完整':
                state.pop('hold')
    rows=[shot for scene in plan['scenes'] for shot in scene['shots']]
    shots={shot['id']:shot for shot in rows}
    if not rows or len(rows)!=len(shots) or any(not re.fullmatch('[a-zA-Z0-9_-]+',key) for key in shots):
        stop(out,state,'台本的镜头编号不完整',{'input':str(plan_file)})
    if set(spec.get('reuse',{}))-shots.keys():
        stop(out,state,'复用镜头未在台本中登记',{'input':list(spec['reuse'])})
    from film_dialogue_local_repair import adopt
    if 'assembly' not in state:
        adopt(agent,db,project,row['id'],shots,state)
    from film_production_checklist import production_order
    capture_order=production_order(agent,db,project,row['id'],state,out,plan,plan_file,shots)
    start_narration(agent,db,project,spec,plan,shots,state,out)
    shooting={ident:shot for ident,shot in shots.items()
              if ident not in state['renders'] and ident not in spec.get('reuse',{})}
    needed=Counter(key for shot in shooting.values() for key in shot['reference_ids'])
    bible=production_bible(agent,project,plan['bible'])
    refs=ready_references(agent,db,project,spec,bible,needed,state)
    for key in list(state['issues']):
        if key.startswith('reference/') and key.removeprefix('reference/') not in needed:
            state['issues'].pop(key)
    medium=(approved_capture_medium(agent,db,project,spec,bible,shooting,refs,state,out)
            if shooting else bible['visual_medium'])
    independent = set()
    parallel = 0
    if medium is None:
        independent = independent_capture_ids(bible, shots, state)
        parallel = max(0, 2 - sum(job(db, take)['state'] in ACTIVE for take in state['renders'].values()))
    for ident in capture_order:
        shot=shots[ident]
        stale=state['issues'].get(ident,{})
        if (stale.get('step')=='shot-contract' and '说话人' in stale.get('actual','')
                and all(key in refs for key in shot['reference_ids'])):
            try:
                visible_speaker([refs[key] for key in shot['reference_ids']],shot['dialogue_speaker'],
                                shot['screen_action'],shot['dialogue'])
            except ValueError:
                if state.get('plan'):
                    repairs=state.setdefault('speaker_reframes',{})
                    request={'plan_job':state['plan'],'shot':ident,'problem':stale['actual']}
                    if ident not in repairs:
                        repairs[ident]=enqueue(agent,db,project,'film-shot-reframe',request)
                    else:
                        attempt=job(db,repairs[ident])
                        if attempt['state']=='failed' and json.loads(attempt['inputs'])==request:
                            repairs[ident]=enqueue(agent,db,project,'film-shot-reframe',
                                {**request,'previous_reframe':attempt['id']})
            else:
                state['issues'].pop(ident)
                state.get('speaker_reframes',{}).pop(ident,None)
        if ident in state['renders'] or ident in state['issues']:
            continue
        if take:=spec.get('reuse',{}).get(ident):
            state['renders'][ident]=take
            state['reused'].append(ident)
        elif (medium is not None or (ident in independent and parallel > 0)) and all(
                key in refs for key in shot['reference_ids']):
            try:
                signature,rule=capture_recipe(agent,spec,shot,refs,medium or bible['visual_medium'],
                                              visual_direction=bible.get('visual_direction'))
            except (KeyError,ValueError) as exc:
                state['issues'][ident]={'step':'shot-contract','expected':shot['quality_check'],
                                         'actual':str(exc),'input':shot}
                continue
            preflight=state.get('early_renders',{}).get(ident,{})
            if signature in (preflight.get('signature'), preflight.get('approved_base')):
                state['renders'][ident]=preflight['job']
                if speech:=preflight.get('speech'):
                    state['speech'][ident]=speech
            else:
                state['renders'][ident]=enqueue_capture(agent,db,project,ident,signature,rule,out)
            if medium is None:
                parallel -= int(job(db, state['renders'][ident])['state'] in ACTIVE)
    approved_terms={re.split('[|｜]',asset['name'],maxsplit=1)[0].strip() for asset in plan['bible']['assets']
                    if asset['kind'] in {'character','prop'}}
    from film_dialogue_equivalence import queue_if_needed, queue_local_repair
    from film_speech import speech_usable

    spoken_checks=state.setdefault('speech_equivalence',{})
    native_pending=any(proof['kind']=='review-av' and proof['state'] in ACTIVE
                       for identifier in spoken_checks.values() if (proof:=job(db,identifier)))
    for ident,render_id in list(state['renders'].items()):
        shot=shots[ident]
        child=job(db,render_id)
        if child['state']=='completed' and shot['dialogue']:
            terms=sorted(term for term in approved_terms if term in shot['dialogue']
                         and re.fullmatch('[\u3400-\u9fff]{2,12}',term))
            terms=sorted(set(terms)|{word for word in shot.get('verified_native_terms',())
                if isinstance(word,str) and word in shot['dialogue'] and re.fullmatch('[\u3400-\u9fff]{2,12}',word)})
            old_issue=state['issues'].get(ident,{})
            recheck=(ident in state['speech'] and terms and old_issue.get('step')=='dialogue-evidence'
                     and ident not in state.setdefault('glossary_rechecks',{}))
            if ident not in state['speech'] or recheck:
                source=verified(agent,result(child),digest='sha256')
                info=agent.probe(source)
                duration=float(info['format']['duration'])
                if child['kind']=='dialogue-local-repair':
                    from media_segments import last_video_frame_boundary
                    duration=last_video_frame_boundary(info['streams'])
                cue={'text':shot['dialogue'],'in':0,'out':duration}
                if terms:
                    cue['approved_terms']=terms
                state['speech'][ident]=enqueue(agent,db,project,'dialogue-evidence',
                    {'source':str(source),'lines':[cue]},[render_id])
                if recheck:
                    state['glossary_rechecks'][ident]=state['speech'][ident]
        speech=job(db,state['speech'][ident]) if ident in state['speech'] else None
        dialogue_decision=None
        if speech and speech['state']=='completed' and child['state']=='completed' and shot['dialogue']:
            judged=queue_if_needed(agent,db,project,shot,child,speech,allow_native=not native_pending)
            native_pending=native_pending or (judged['kind']=='review-av' and judged['state'] in ACTIVE)
            if judged['id']!=speech['id']:
                spoken_checks[ident]=judged['id']
                if judged['state'] in ACTIVE:
                    continue
                if judged['state']!='completed':
                    state['issues'][ident]=explain(agent,judged)
                    continue
                verdict=result(judged)
                proof=json.loads(verified(agent,verdict).read_text())
                dialogue_decision=proof['lines'][0].get('semantic_review')
                if verdict['semantic_decision']=='uncertain':
                    state['issues'][ident]={**explain(agent,judged),
                                             'actual':dialogue_decision['reason'],
                                             'next':'对照回片的这段原声，核实关键台词或说话人。'}
                    continue
                if speech_usable(verdict):
                    speech=judged
                    state['speech'][ident]=judged['id']
                elif verdict['semantic_decision']=='repair':
                    old_issue=state['issues'].get(ident,{})
                    if (old_issue.get('step') in {'dialogue-evidence','dialogue-equivalence','review-av'}
                            and old_issue.get('job')!=judged['id']):
                        state['issues'].pop(ident)
                    if local:=queue_local_repair(agent,db,row,shot,child,judged):
                        if local['state'] in ACTIVE or result(local).get('state')=='usable':
                            spoken_checks[ident]=local['id']
                            continue
                    speech=judged
            if (speech_usable(result(speech)) and
                    state['issues'].get(ident,{}).get('step') in {'dialogue-evidence','dialogue-equivalence','review-av'}):
                proof=json.loads(verified(agent,result(speech)).read_text())
                if proof['lines'] and all(line.get('sha256')==result(child).get('sha256')
                                          and line.get('expected')==shot['dialogue'] for line in proof['lines']):
                    state['issues'].pop(ident)
        sound_ready=bool(speech and speech['state']=='completed' and speech_usable(result(speech)))
        bad=child if child['state'] in STOPPED else (speech if speech and (speech['state'] in STOPPED or
            speech['state']=='completed' and not sound_ready) else None)
        if bad is not None and ident not in state['issues']:
            issue=repair_shot(agent,db,project,ident,shot,bad,state,out,dialogue_decision=dialogue_decision)
            if issue:
                state['issues'][ident]=issue
        if (bad is speech and speech is not None and speech['state']=='completed'
                and child['state']=='completed' and not sound_ready):
            dispatch_performance_repair(agent,db,row,plan_file,shot,state,child,speech,out)
    tracked=[*state['renders'].values(),*state['speech'].values(),*spoken_checks.values(),
             *state.get('speaker_reframes',{}).values(),
             *state.get('performance_reframes',{}).values(),
             *(r for key,r in state['references'].items() if key in needed and isinstance(r,str))]
    if any(job(db,ident)['state'] in ACTIVE for ident in tracked):
        defer(out,state,'正在制作参考、拍摄和核对原声')
    if state['issues']:
        recover_optional_shots(agent, db, project, plan, spec, state, out)
    if medium is None:
        calibration = state['style_calibration'][bible['profile_sha256']]
        if calibration.get('issue'):
            stop(out, state, '受美术约束的镜头需要制作决策', calibration)
        if not calibration['samples']:
            stop(out, state, '缺少用于锁定画风的可拍参考', state['issues'])
        defer(out, state, '正在按回片调整拍法并复验画面')
    if state['issues'] or state['renders'].keys()!=shots.keys():
        stop(out,state,'必要的实拍素材仍缺少可复用证据',state['issues'])
    if ident:=state.get('runtime_extension'):
        extension=job(db,ident)
        if extension['state'] in ACTIVE:
            defer(out,state,'正在补足按 H3 真实帧数计算的有效片长')
        if extension['state']!='completed':
            diagnosis=diagnose(agent,db,project,state,extension,out,
                               state.get('native_stage_repairs',{}).get('runtime_extension',[]))
            resume_diagnosed_stage(agent,db,project,state,'runtime_extension',extension,diagnosis,out)
            stop(out,state,'实际片长仍缺少可拍的叙事动作',{'failure':explain(agent,extension),'investigation':diagnosis})
        verify_resumed_stage(agent,state,'runtime_extension',extension)
    if ident:=state.get('narration_job'):
        narrator=job(db,ident)
        if narrator['state'] in ACTIVE:
            defer(out,state,'正在录制和校准旁白')
        if narrator['state']!='completed':
            diagnosis=diagnose(agent,db,project,state,narrator,out,
                               state.get('native_stage_repairs',{}).get('narration_job',[]))
            resume_diagnosed_stage(agent,db,project,state,'narration_job',narrator,diagnosis,out)
            stop(out,state,'旁白仍缺少可落入剪辑的实录',{'failure':explain(agent,narrator),'investigation':diagnosis})
        verify_resumed_stage(agent,state,'narration_job',narrator)
    if 'assembly' not in state:
        state['assembly']=make_assembly(agent,db,project,spec,plan,out,state)
        defer(out,state,'正在剪辑和混音')
    assembly=job(db,state['assembly'])
    if assembly['state'] in STOPPED:
        recovered=recover_mix(agent,db,project,assembly,state)
        if recovered:
            defer(out,state,'正在沿用原镜修复剪辑边界')
        history=state.get('mix_recovery',[])
        diagnosis=diagnose(agent,db,project,state,assembly,out,history)
        stop(out,state,'剪辑或混音需要新的可执行修法',{'current':explain(agent,assembly),
                                                     'attempts':history,'investigation':diagnosis})
    if assembly['state']!='completed':
        defer(out,state,'正在剪辑和混音')
    return deliver(agent,db,project,row['id'],spec,plan,assembly,out,state)
