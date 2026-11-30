"""Choose the necessary beats for a full-book edit on the original production timeline."""
import json
from copy import deepcopy

from film_edges import write_receipt
from film_project import ACTIVE, enqueue, job, production_take, result, verified, playable_frames
from media_segments import fingerprint


METHOD='causal-spine-native-frames/v3'


def scope(agent, db, project, inputs):
    required={'production','plan','plan_sha256','available'}
    if not required<=inputs.keys() or inputs.keys()-required-{'method','previous','ready_refs','clear_dialogue'}:
        raise ValueError('全书收剪须绑定原制作、原台本和已回片清单。')
    production=job(db,inputs['production'])
    if production['project']!=project or production['kind']!='film-project' or json.loads(production['inputs'])['format']!='feature':
        raise ValueError('收剪须绑定同一全书制作。')
    path=verified(agent,inputs,'plan','plan_sha256')
    if path.parent.parent!=agent.ROOT/'artifacts'/project:
        raise ValueError('台本不属于当前作品。')
    return path


def select_plan(plan, answer):
    from film_project_delivery import edit_omissions
    from media_harness_shared.validate_output import OutputIssue

    scenes={scene['scene_id']:scene for scene in plan['scenes']}
    rows=answer.get('sections') if isinstance(answer,dict) else None
    if not isinstance(rows,list) or not rows:
        raise OutputIssue('coverage_sections','/sections','非空的全书主线分段',rows)
    ordered=list(scenes)
    selected=[]; included=set()
    for index,row in enumerate(rows):
        path=f'/sections/{index}'
        if (not isinstance(row,dict) or row.get('scene') not in scenes
                or not all(isinstance(row.get(k),str) and row[k].strip() for k in ('cause','effect'))):
            raise OutputIssue('coverage_section',path,'原场 ID、明确的原因和后果',row)
        scene=scenes[row['scene']]
        available={shot['id']:shot for shot in scene['shots']}
        identifiers=row.get('shots')
        events=row.get('events')
        if (not isinstance(identifiers,list) or not identifiers or any(
                not isinstance(s,str) or s not in available or s in included for s in identifiers)
                or len(set(identifiers))!=len(identifiers)
                or not isinstance(events,list) or not events or any(type(event) is not int for event in events)):
            raise OutputIssue('coverage_shots',path,'本场提供的不同镜头 ID 和事件号',row)
        carried={event for ident in identifiers for event in
                 (available[ident].get('events_covered') or [available[ident]['event']])}
        if not set(events)<=carried:
            raise OutputIssue('coverage_events',path,'必保事件由入选镜头承载',sorted(set(events)-carried))
        included.update(identifiers)
        selected.append(row)
    order=[ordered.index(r['scene']) for r in selected]
    if order!=sorted(set(order)) or order[0]!=0 or order[-1]!=len(ordered)-1:
        raise OutputIssue('coverage_order','/sections','按原先后选择主线，保留开端与结局',order)
    revised=deepcopy(plan)
    revised['scenes']=[scenes[row['scene']] for row in selected]
    revised=edit_omissions(revised,{shot['id']:True for scene in revised['scenes'] for shot in scene['shots']
                                    if shot['id'] not in included})
    for scene,row in zip(revised['scenes'],selected,strict=True):
        scene['coverage_note']=row['cause']+'。'+row['effect']
        scene['sound_effects']=[cue for cue in scene.get('sound_effects',[]) if cue['shot_id'] in included]
    film=revised['film']
    film['narration']['cues']=[cue for cue in film['narration']['cues'] if cue['shot_id'] in included]
    film['coverage_edit']={'sections':selected}
    seconds=playable_frames(revised)/24
    if not 615<=seconds<=1050:
        raise OutputIssue('coverage_duration','/sections',
                          '按可用帧计需 615–1050 秒，覆盖全书主要因果并留导出余量',
                          {'seconds':seconds,'shots':len(included)})
    return revised, included, seconds


def causal_sections(answer, scenes, event_lists):
    from media_harness_shared.validate_output import OutputIssue

    rows=answer.get('sections') if isinstance(answer,dict) else None
    if not isinstance(rows,list) or not rows:
        raise OutputIssue('coverage_sections','/sections','非空的全书主线分段',rows)
    order=[]
    for item in rows:
        ident=item.get('scene') if isinstance(item,dict) else None
        if (ident not in scenes
                or any(not isinstance(item.get(k),str) or not item[k].strip() for k in ('cause','effect'))
                or not isinstance(item.get('events'),list) or not item['events']
                or any(type(i) is not int or not 1<=i<=len(event_lists[ident]) for i in item['events'])):
            raise OutputIssue('coverage_events','/sections','有来源事件的因果段落',item)
        order.append(list(scenes).index(ident))
    if order!=sorted(set(order)) or order[0]!=0 or order[-1]!=len(scenes)-1:
        raise OutputIssue('coverage_order','/sections','按顺序保留原开端和结局',order)
    return rows


def select_from_spine(original, sections, inputs):
    """Join authored causal beats to exact source shot IDs and count real provider frames."""
    from rented_h3 import native_frames
    from media_harness_shared.validate_output import OutputIssue

    scenes={s['scene_id']:s for s in original['scenes']}
    filmed=set(inputs['available'])
    ready=set(inputs.get('ready_refs',[]))
    verified_dialogue=set(inputs.get('clear_dialogue',[]))
    duration=lambda shot:native_frames(shot['clip_seconds'])
    events=lambda shot:set(shot.get('events_covered') or [shot['event']])
    selected={section['scene']:set() for section in sections}
    total=0
    used_action=set()

    def rank(shot):
        ident=shot['id']
        return (ident in filmed and (not shot['dialogue'] or ident in verified_dialogue),
                ident in filmed, -len(set(shot['reference_ids'])-ready), not bool(shot.get('spectacle')),
                bool(shot['dialogue']), duration(shot))

    def add(ident, shot):
        selected[ident].add(shot['id'])
        used_action.add(shot['screen_action'])
        return duration(shot)

    for section in sections:
        ident=section['scene']
        needed=set(section['events'])
        while needed:
            options=[shot for shot in scenes[ident]['shots'] if needed&events(shot)]
            if not options:
                raise OutputIssue('coverage_events','/sections','每项必保事件有可拍原镜',
                                  {'scene':ident,'events':sorted(needed)})
            shot=max(options,key=lambda candidate:(len(events(candidate)&needed),*rank(candidate)))
            total+=add(ident,shot)
            needed-=events(shot)
    # Use distinct authored actions that help establish or join the selected causal moments.
    while total<690*24:
        options=[]
        for section in sections:
            ident=section['scene']
            pool=scenes[ident]['shots']
            kept=selected[ident]
            local=sum(duration(shot) for shot in pool if shot['id'] in kept)
            required=set(section['events'])
            weight=max(len(required),1)
            for index,shot in enumerate(pool):
                if shot['id'] in kept or shot['screen_action'] in used_action:
                    continue
                adjacent=any(item['id'] in kept for item in pool[max(0,index-1):index+2])
                if adjacent or events(shot)&required:
                    options.append(((adjacent,*rank(shot),-local/weight),ident,shot))
        if not options:
            break
        _,ident,shot=max(options,key=lambda item:item[0])
        total+=add(ident,shot)
    return {'sections':[{**section,'shots':[s['id'] for s in scenes[section['scene']]['shots']
                                           if s['id'] in selected[section['scene']]]} for section in sections]}


def execute(agent, db, row, inputs, out):
    from local_story_gateway import generate_json
    from media_harness_shared.validate_output import accept_output

    source=scope(agent,db,row['project'],inputs)
    original=json.loads(source.read_text())
    scenes={s['scene_id']:s for s in original['scenes']}
    event_lists={scene:act['events'] for scene,act in zip(scenes,original['film']['coverage'],strict=True)}
    validate=lambda answer:causal_sections(answer,scenes,event_lists)
    macro=out/'coverage-spine.json'
    if macro.is_file():
        sections=validate(json.loads(macro.read_text()))
    elif prior:=inputs.get('previous'):
        old=job(db,prior)
        if old['project']!=row['project'] or old['kind']!='film-coverage-edit' or json.loads(old['inputs'])['plan_sha256']!=inputs['plan_sha256']:
            raise ValueError('只能复验同一作品和同一台本的收剪退件。')
        saved=json.loads(agent.personal_file(out.parent/prior/'coverage-spine-rejection.json').read_text())
        sections=validate(saved['response'])
        write_receipt(macro,{'sections':sections,'reused_from':prior})
    else:
        agent.configure_text()
        query={'title':original['film']['source_title'],'ending':original['film']['ending'],
               'scenes':[{'id':scene,'events':[[i,event['beat'][:72]] for i,event in enumerate(events,1)]}
                         for scene,events in event_lists.items()]}
        def request(previous):
            return generate_json(
                '从全书定出约12分钟影片必保的因果。只选决定整体走向的人物选择、转折和结果。'
                '压缩单道具、重复反应和枝线。每段写清原因与后果，从提供的原事件号选证据。'
                '沿原顺序保留可理解的开端与结局，给时空和身份变化可读依据。'
                '返回 JSON {"sections":[{"scene":"原场ID","cause":"可懂的起因","effect":"改变后续的结果","events":[1]}]}。'
                +agent.json_text({**query,'previous':previous}),6500,routing={'stage':'全书必保因果'})
        drafted,sections=accept_output('film-coverage-spine',request,validate,
                                       lambda failure:write_receipt(out/'coverage-spine-rejection.json',failure))
        write_receipt(macro,drafted)
    answer=select_from_spine(original,sections,inputs)
    revised,selected,seconds=select_plan(original,answer)
    target=out/'compact-plan.json'
    write_receipt(target,revised)
    return {'artifact':str(target),'artifact_sha256':fingerprint(target),'source_sha256':inputs['plan_sha256'],
            'production':inputs['production'],'seconds':seconds,'shots':len(selected),
            'existing_selected':len(selected&set(inputs['available']))}


def request_cut(agent, db, production):
    row=job(db,production)
    out=agent.ROOT/'artifacts'/row['project']/production
    marker=out/'coverage-request.json'
    previous=None
    if marker.is_file():
        origin=job(db,json.loads(marker.read_text())['job'])
        if origin['state']!='failed' or json.loads(origin['inputs']).get('method')==METHOD:
            return origin['id']
        previous=origin['id']
    state=json.loads((out/'project-state.json').read_text())
    if state.get('assembly'):
        raise ValueError('已入剪工程须从实际时间线发起版本修订。')
    path=verified(agent,result(job(db,state['plan'])))
    available=[]
    for shot,ident in state['renders'].items():
        take=job(db,ident)
        if take['state']=='completed':
            production_take(db,row['project'],ident)
            verified(agent,result(take),digest='sha256')
            available.append(shot)
    from film_speech import speech_usable
    ready=[key for key,ident in state['references'].items()
           if isinstance(ident,dict) or job(db,ident)['state']=='completed']
    clear=[key for key,ident in state['speech'].items()
           if job(db,ident)['state']=='completed' and speech_usable(result(job(db,ident)))]
    request={'production':production,'plan':str(path),'plan_sha256':fingerprint(path),
             'available':sorted(available),'ready_refs':sorted(ready),'clear_dialogue':sorted(clear),
             'method':METHOD,**({'previous':previous} if previous else {})}
    scope(agent,db,row['project'],request)
    child=enqueue(agent,db,row['project'],'film-coverage-edit',request)
    write_receipt(marker,{'job':child,'source_sha256':request['plan_sha256']})
    return child


def apply_cut(agent, db, production, plan, plan_file, state, out):
    from film_project import defer

    marker=out/'coverage-request.json'
    if not marker.is_file():
        return plan
    requested=json.loads(marker.read_text())
    child=job(db,requested['job'])
    if child['state'] in ACTIVE:
        defer(out,state,'正在确定全书主线的必拍镜头，保留在途回片')
    if child['state']!='completed':
        state['coverage_edit_failure']={'job':child['id'],'error':child['error']}
        return plan
    proof=result(child)
    if (child['project']!=production['project'] or proof['production']!=production['id']
            or proof['source_sha256']!=requested['source_sha256'] or proof['source_sha256']!=fingerprint(plan_file)):
        raise ValueError('收剪结果与正在制作的全书台本不符。')
    revised=json.loads(verified(agent,proof).read_text())
    if state.get('coverage_edit',{}).get('job')!=child['id']:
        included={shot['id'] for scene in revised['scenes'] for shot in scene['shots']}
        keep_refs={ref for scene in revised['scenes'] for shot in scene['shots'] for ref in shot['reference_ids']}
        unused={shot:take for shot,take in state['renders'].items() if shot not in included}
        for shot,entry in state.get('early_renders',{}).items():
            if shot not in included:
                unused.setdefault(shot,entry['job'])
        reserved=[]
        with db:
            db.execute('BEGIN IMMEDIATE')
            for take in set(unused.values())-set(state['renders'].get(shot) for shot in included):
                changed=db.execute("""
                    UPDATE jobs SET state='withdrawn',error=?,updated_at=?
                    WHERE id=? AND project=? AND kind='render' AND state='queued' AND assigned_gpu IS NULL
                      AND instr(json_extract(inputs,'$.shot_contract'),?)>0
                      AND NOT EXISTS (SELECT 1 FROM jobs as consumer, json_each(consumer.dependencies)
                          WHERE json_each.value=jobs.id AND consumer.state IN ('queued','running'))
                """,('已收剪，原镜头保留为备选。',agent.timestamp(),take,production['project'],'/'+production['id']+'/'))
                if changed.rowcount:
                    reserved.append(take)
        write_receipt(out/'coverage-reserve.json',{'edit':child['id'],'takes':unused,'unneeded_queued':reserved})
        for field in ('renders','speech','early_renders','speech_equivalence','speaker_reframes','performance_reframes',
                      'glossary_rechecks','post_narration_routes','editorial_omissions','omission_reviews'):
            if field in state:
                state[field]={key:value for key,value in state[field].items() if key in included}
        state['reused']=[shot for shot in state['reused'] if shot in included]
        state['issues']={key:value for key,value in state['issues'].items()
                         if key in included or key.startswith('reference/') and key.removeprefix('reference/') in keep_refs}
        state['coverage_edit']={'job':child['id'],'shots':proof['shots'],'seconds':proof['seconds'],
                                'existing_selected':proof['existing_selected'],'reserved':len(unused)}
        state.pop('brief_scope',None)
        state.pop('hold',None)
    return revised
