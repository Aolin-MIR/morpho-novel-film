"""The durable production checklist shared by film orchestration and its agent."""
import json
from pathlib import Path

from film_edges import write_receipt
from film_speech import speech_usable
from media_segments import fingerprint

SCHEMA = 'film-production-checklist/v1'
SKILL = Path(__file__).resolve().parents[1] / 'skills/film-production-checklist/SKILL.md'
STAGES = (
    ('source', '原著与目标', (), ('EPUB',)),
    ('writing', '台本与导演规格', ('source',), ('story-plan',)),
    ('assets', '人物、场景与道具', ('writing',), ('film-reference', 'editorial-asset')),
    ('shoot', '拍摄与程序画面', ('assets',), ('render', 'film-checklist-brief', 'media-tool-build', 'media-tool-apply')),
    ('sound', '对白、旁白、环境与配乐', ('writing',), ('dialogue-evidence', 'dialogue-equivalence', 'film-narration', 'film-mix')),
    ('edit', '剪辑、转场与合成', ('shoot', 'sound'), ('film-mix', 'direct-cut', 'timeline-patch')),
    ('review', '关键因果与声画验收', ('edit',), ('review-event', 'review-av', 'verify-timeline-patch')),
    ('delivery', '成片、可编辑工程与放映', ('review',), ('film-package', 'openfilm', 'publish-screening')),
    ('readback', '逐镜及成片回传', (), ('readback_dsw_film',)),
)

ACTIVE = {'queued', 'running'}
FAILED = {'failed', 'blocked', 'withdrawn'}


def skill():
    return SKILL.read_text(encoding='utf-8').split('---', 2)[-1].strip()


def _metadata(data):
    return {key:data[key] for key in (
        'artifact','artifact_sha256','sha256','timeline','timeline_sha256','spoken_words_match',
        'transcripts_exact','semantic_decision','verification_sha256','duration','finding') if key in data}


def _job_map(db, project, identifiers):
    if not identifiers:
        return {}
    known={}
    names=sorted(set(identifiers))
    for i in range(0,len(names),150):
        ids=names[i:i+150]
        marks=','.join('?' for _ in ids)
        for row in db.execute(f'''SELECT id,kind,state,result,error FROM jobs
                                 WHERE project=? AND id IN ({marks})''',(project,*ids)):
            known[row['id']]={'id':row['id'],'tool':row['kind'],'state':row['state'],
                              **_metadata(json.loads(row['result'] or '{}')),
                              **({'issue':row['error'][:280]} if row['error'] else {})}
    return known


def _select(state, fields):
    names=[]
    for field in fields:
        current=state.get(field)
        if isinstance(current,str):
            names.append(current)
        elif isinstance(current,dict):
            names.extend(v for v in current.values() if isinstance(v,str))
    return list(dict.fromkeys(names))


def _stage_status(evidence):
    if not evidence:
        return '待排'
    states={entry['state'] for entry in evidence}
    if states & ACTIVE:
        return '进行中'
    if (states & FAILED or any((row.get('spoken_words_match') is False and not speech_usable(row))
                               or row.get('finding') in {'contradicted','uncertain'} for row in evidence)):
        return '有待处理项'
    return '产物已登记'


def _scene_units(plan, state, jobs):
    result=[]
    for scene in plan.get('scenes',[]):
        units=[]
        for shot in scene.get('shots',[]):
            ident=shot['id']
            capture=jobs.get(state.get('renders',{}).get(ident))
            speech=jobs.get(state.get('speech',{}).get(ident))
            early=state.get('early_renders',{}).get(ident,{})
            if not capture and early:
                capture=jobs.get(early.get('job'))
                speech=jobs.get(early.get('speech'))
            issue=state.get('issues',{}).get(ident)
            voice=bool(shot.get('dialogue'))
            status='待拍摄'
            if issue:
                status='待处理'
            elif capture:
                if capture['state']=='completed':
                    status='回片待核原声' if voice and not (speech and speech_usable(speech)
                                                          and speech['state']=='completed') else '已回片'
                else:
                    status='拍摄中' if capture['state'] in ACTIVE else '待处理'
            direction=shot.get('direction') or {}
            units.append({
                'id':ident,'action':shot.get('screen_action',shot.get('beat','')),
                'observation':shot.get('quality_check',''),'cut_to_next':shot.get('handoff',''),
                'duration_seconds':shot.get('clip_seconds'),'media':'H3',
                'title':shot.get('beat',ident),'status':status,'reference_ids':shot.get('reference_ids',[]),
                'native_dialogue':voice,'capture':capture,'speech':speech,
                'optional_cut_method':direction.get('cut_trial'),'issue':str(issue.get('actual',''))[:350]
                if isinstance(issue,dict) else None,
            })
        result.append({'id':scene.get('scene_id') or scene.get('id'),'title':scene.get('title'),
                       'purpose':scene.get('coverage_note'),'units':units})
    return result


def snapshot(db, row, spec, out, state):
    stage_fields={
        'writing':('plan','runtime_extension','production_brief'),
        'assets':('references',),
        'shoot':('renders','speaker_reframes','performance_reframes'),
        'sound':('speech','speech_equivalence','narration_job'),
        'edit':('assembly','cut_trials','cut_actions'),
        'review':('review_jobs','review_followups','review_paired_evidence'),
        'delivery':('packaged','packaged_edit','publish'),
    }
    stages={key:_select(state,fields) for key,fields in stage_fields.items()}
    early=list(state.get('early_renders',{}).values())
    stages['shoot'].extend(item['job'] for item in early)
    stages['sound'].extend(item['speech'] for item in early if item.get('speech'))
    all_ids={ident for names in stages.values() for ident in names}
    jobs=_job_map(db,row['project'],all_ids)
    plan_path=out/'checklist-shot-plan.json'
    plan=json.loads(plan_path.read_text()) if plan_path.is_file() else {}
    phase_list=[]
    for key,title,depends,tools in STAGES:
        evidence=[jobs[ident] for ident in dict.fromkeys(stages.get(key,[])) if ident in jobs]
        phase_list.append({'id':key,'title':title,'depends':list(depends),'tools':list(tools),
                           'state':_stage_status(evidence),'evidence':evidence})
    if state.get('stage'):
        phase_list[0]['state']='原著版本已登记'
    if state.get('delivery'):
        phase_list[-2]['state']='交付版本已登记'
    receipt_dir=out.parents[2]/'studio-data/received'
    receipts={}
    for ident in [row['id'],*dict.fromkeys(stages['shoot'])]:
        item=receipt_dir/f'{ident}.json'
        if not item.is_file():
            continue
        evidence=json.loads(item.read_text())
        expected=(fingerprint(out/'project-state.json') if ident==row['id'] and state.get('delivery')
                  else jobs.get(ident,{}).get('sha256'))
        if expected and expected==evidence.get('sha256'):
            receipts[ident]=evidence
    if row['id'] in receipts:
        phase_list[-1]['state']='成片与工程已回传'
    elif receipts:
        phase_list[-1]['state']='镜头逐条回传'
    return {'schema':SCHEMA,'title':spec['title'],'format':spec['format'],
            'partial_plan':plan.get('partial',False),
            'project':row['project'],'edition':row['id'],'current_step':state.get('stage','等待开始'),
            'input':{'source':spec.get('source'),'versions':spec.get('input_versions',{}),
                     'minimum_seconds':{'story':300,'feature':601}.get(spec['format']),
                     'director_expression':spec.get('options',{}).get('expressive_direction',True)},
            'stages':phase_list,'scenes':_scene_units(plan,state,jobs),
            'attention':{'hold':state.get('hold'),'issues':state.get('issues',{})},
            'decisions':state.get('checklist_decisions',{}), 'delivery':state.get('delivery'),
            'readback':receipts, 'skill_sha256':fingerprint(SKILL)}


def refresh(db,row,spec,out,state):
    path=out/'production-checklist.json'
    view=snapshot(db,row,spec,out,state)
    if not path.is_file() or json.loads(path.read_text())!=view:
        write_receipt(path,view)
    return path


def plan_units(out, plan, source_sha256, *, partial=False):
    """Keep the scopes the planner actually produced, including repair/adaptation revisions."""
    path=out/'checklist-shot-plan.json'
    fields=('id','beat','screen_action','quality_check','handoff','clip_seconds','reference_ids','direction')
    document={'plan_sha256':source_sha256,'partial':partial,'scenes':[
        {'id':scene.get('scene_id',scene.get('id')),'title':scene.get('title'),
         'coverage_note':scene.get('coverage_note'),'shots':[
             {**{key:shot[key] for key in fields if key in shot},'dialogue':bool(shot.get('dialogue'))}
             for shot in scene['shots']]}
        for scene in plan['scenes']]}
    if not path.is_file() or json.loads(path.read_text())!=document:
        write_receipt(path,document)


def run_brief(agent, db, row, inputs, out):
    from film_project import job, verified
    from local_story_gateway import generate_json

    production=job(db,inputs['production'])
    if production['kind']!='film-project' or production['project']!=row['project']:
        raise ValueError('制作决策必须属于当前影片版本。')
    path=verified(agent,inputs,'plan','plan_sha256')
    package=json.loads(path.read_text())
    spec=json.loads(production['inputs'])
    if package['film']['kind']!=spec['format']:
        raise ValueError('制作决策与所选台本片型不同。')
    candidates={}
    for scene in package['scenes']:
        shots=scene.get('shots',[])
        if not shots:
            continue
        selected=[shots[0],next((s for s in shots if s.get('dialogue') or s.get('spectacle')),shots[0]),shots[-1]]
        for shot in selected:
            candidates[shot['id']]={'scene':scene.get('title'),'beat':shot.get('beat'),
                                     'action':shot.get('screen_action'),'handoff':shot.get('handoff'),
                                     'native_dialogue':bool(shot.get('dialogue')),
                                     'reference_ids':shot.get('reference_ids',[]),
                                     'check':shot.get('quality_check')}
    if not candidates:
        raise ValueError('台本没有可排的镜头。')
    context={'title':spec['title'],'format':spec['format'],'choices':candidates,
             'workflow':[{'id':key,'tools':list(tools)} for key,_,_,tools in STAGES]}
    agent.configure_text()
    answer=generate_json(skill()+'\n只给本版下一批应优先推进的关键镜头。'
        '按 choices 中已经成立的戏剧功能决定先拿哪些证据，允许多个独立场次同时推进。'
        '优先开篇、人物选择或对后文有用的实物，按当前实际需要选。'
        '填实际镜头编号和该镜在工具执行后应该能看到或听到什么。'
        '返回 {"priorities":[{"unit":"镜头编号","why":"本片当前最要解决的事实","check":"怎样看实际产物"}]}。'
        +agent.json_text(context),1800,
        routing={'stage':'电影生产清单','evidence':{'plan_sha256':inputs['plan_sha256']}})
    choices=answer.get('priorities')
    if not isinstance(choices,list) or not choices:
        raise ValueError('Agent 尚未给出可落实的拍摄优先顺序。')
    decision={}
    for item in choices:
        if not isinstance(item,dict):
            continue
        unit=item.get('unit')
        if (isinstance(unit,str) and unit in candidates and unit not in decision
                and all(isinstance(item.get(k),str) and item[k].strip() for k in ('why','check'))):
            decision[unit]={'why':item['why'].strip(),'check':item['check'].strip()}
    if not decision:
        raise ValueError('制作顺序没有引用本版的真实镜头。')
    receipt=out/'checklist-decision.json'
    write_receipt(receipt,{'production':production['id'],'plan_sha256':inputs['plan_sha256'],
                           'priorities':list(decision),'items':decision,'skill_sha256':fingerprint(SKILL)})
    return {'artifact':str(receipt),'artifact_sha256':fingerprint(receipt)}


def production_order(agent, db, project, production, state, out, plan, plan_file, shots):
    from film_project import job, result, verified

    source_sha256=fingerprint(plan_file)
    plan_units(out,plan,source_sha256)
    if state.get('brief_scope') != source_sha256:
        state.pop('production_brief', None)
        state.get('checklist_decisions', {}).pop('priority', None)
        state['brief_scope'] = source_sha256
    if not state.get('production_brief'):
        # A locked shooting list already has an order. Consume a separate brief only if requested.
        brief=db.execute("""SELECT id FROM jobs
            WHERE project=? AND kind='film-checklist-brief' AND state='completed'
              AND json_extract(inputs,'$.production')=? AND json_extract(inputs,'$.plan_sha256')=?
            ORDER BY rowid DESC LIMIT 1""",(project,production,source_sha256)).fetchone()
        if brief is None:
            return list(shots)
        state['production_brief']=brief['id']
    child=job(db,state['production_brief'])
    if child['state']!='completed':
        return list(shots)
    document=json.loads(verified(agent,result(child)).read_text())
    if document['production']!=production or document['plan_sha256']!=source_sha256:
        raise ValueError('制作清单决策属于不同影片或台本版本。')
    order=[ident for ident in document['priorities'] if ident in shots]
    decisions=state.setdefault('checklist_decisions',{})
    decisions['priority']={'job':child['id'],'scope':source_sha256,'units':order,
                           'evidence':document['items']}
    return [*order,*(ident for ident in shots if ident not in order)]


def run_performance_repair(agent, db, row, inputs, out):
    """Stage an executable replacement from the current take's actual audio evidence."""
    from film_project import job, result, speaker_reframe_patch, verified
    from film_speech import speech_units
    from film_job_debug import index, read
    from local_story_gateway import generate_json

    production=job(db,inputs['production'])
    take=job(db,inputs['take'])
    review=job(db,inputs['review'])
    if (any(r['project']!=row['project'] for r in (production,take,review)) or
            (production['kind'],take['kind'],review['kind'])!=('film-project','render','dialogue-evidence') or
            take['state']!='completed' or review['state']!='completed'):
        raise ValueError('同期声修订必须绑定当前版本的真实回片和转写。')
    media=verified(agent,result(take),digest='sha256')
    proof=json.loads(verified(agent,result(review)).read_text())
    path=verified(agent,inputs,'plan','plan_sha256')
    package=json.loads(path.read_text())
    shots=[shot for scene in package['scenes'] for shot in scene['shots']]
    i=next(number for number,shot in enumerate(shots) if shot['id']==inputs['shot'])
    shot=shots[i]
    facts=proof['lines']
    if (not facts or any(item['sha256']!=result(take)['sha256'] for item in facts)
            or not any(item['expected']==shot['dialogue'] and item.get('word_match')=='mismatch' for item in facts)):
        raise ValueError('该实拍没有存档中所指的同期声差异。')
    info=agent.probe(media)
    take_inputs=json.loads(take['inputs'])
    contract=take_inputs.get('shot_contract')
    prior_capture={}
    if contract and take_inputs.get('source_versions',{}).get(contract):
        capture=verified(agent,take_inputs|{'digest':take_inputs['source_versions'][contract]},'shot_contract','digest')
        prior_capture=json.loads(capture.read_text())
    assets=package['bible']['assets']
    relevant=[{key:asset[key] for key in ('id','name','kind','signature')} for asset in assets
              if asset['id'] in shot['reference_ids']]
    fields=('id','beat','screen_action','first_frame','last_frame','handoff','dialogue','dialogue_speaker','clip_seconds')
    original={key:shot.get(key) for key in fields}
    safe_scope={'current':original,'neighbors':[{key:near.get(key) for key in fields}
                                               for near in shots[max(0,i-1):i]+shots[i+1:i+2]],
                'observed_audio':[{key:item.get(key) for key in ('expected','transcript','word_match',
                                   'start_seconds','end_seconds')} for item in facts],
                'recorded_duration':info['format']['duration'],'current_reference_assets':relevant,
                'failed_staging':{k:prior_capture.get(k) for k in ('action','camera')},
                'prior_changes':inputs.get('attempts',[]),'available_evidence':[
                    item['path'] for item in index(agent,db,row['project'],row['id'],review['id'])['files']
                    if item['path'].endswith(('dialogue-evidence.json','failure.json'))]}
    guidance=skill()+'\n这镜已有真实同期，但之前的说法或表演多次没通过。选择换表演或保留原意的可拍白话。'
    guidance+=('保住人物身份、因果、否定、物件方位、前后接点和镜长。用当前已有的角色与场景引用。'
        '真实生成原生普通话，把完整对白作为表演重点。在原镜前后给自然收口。'
        '若要先读一份回执，返回 {"read":"available_evidence 中的路径"}。'
        '可执行决定只返回 {"route":"restage 或 rewrite","dialogue":"选择的完整对白",'
        '"performer_id":"已有角色参考编号","reference_ids":["已有编号"],"first_frame":"开镜",'
        '"last_frame":"出镜","screen_action":"以发声角色开头，写完整对白和动作",'
        '"handoff":"切点","camera":"机位","sound":"同期","reason":"本处的新可见或可听依据"}。')
    previous=None
    agent.configure_text()
    for _ in range(3):
        decision=generate_json(guidance+agent.json_text({**safe_scope,'previous':previous}),2200,
            routing={'stage':'制作清单｜同期声返修','evidence':{'review':review['id'],'take':take['id']},
                     'attempts':inputs.get('attempts',[])})
        lookup=decision.get('read')
        if isinstance(lookup,str) and lookup in safe_scope['available_evidence'] and 'evidence_page' not in safe_scope:
            safe_scope['evidence_page']=read(agent,db,row['project'],row['id'],review['id'],lookup)['text'][:2500]
            continue
        route=decision.get('route')
        spoken=decision.get('dialogue')
        if route=='restage' and spoken==shot['dialogue']:
            pass
        elif (route=='rewrite' and isinstance(spoken,str) and spoken.strip()!=shot['dialogue']
              and 0<speech_units(spoken)<=int(shot['clip_seconds']*4.8)):
            spoken=spoken.strip()
        else:
            previous={'actual':'改拍应保留完整原句，改编需保留含义且长度适合本镜。','response':decision}
            continue
        if (route=='restage' and decision.get('camera') in (shot['camera'],prior_capture.get('camera'))
                and decision.get('screen_action') in (shot['screen_action'],prior_capture.get('action'))):
            previous={'actual':'需要不同于退回实拍的表演方式或机位。','response':decision}
            continue
        if (not isinstance(decision.get('performer_id'),str)
                or decision['performer_id'] not in {asset['id'] for asset in relevant if asset['kind']=='character'}
                or not isinstance(decision.get('reference_ids'),list)
                or not all(isinstance(key,str) and key in shot['reference_ids'] for key in decision['reference_ids'])
                or not any(asset['id'] in decision['reference_ids'] for asset in relevant if asset['kind']=='location')):
            previous={'actual':'本次只可用当前实际参考，且必须绑定其中的角色。','response':decision}
            continue
        try:
            selected=speaker_reframe_patch(decision,{**shot,'dialogue':spoken},assets)
            break
        except ValueError as error:
            previous={'actual':str(error),'response':decision}
    else:
        raise ValueError('同期声返修没有给出保持原意并可拍的候选。')
    selected['patch']['dialogue']=spoken
    receipt=out/'performance-reframe.json'
    write_receipt(receipt,{**selected,'route':route,'shot':shot['id'],'plan_sha256':inputs['plan_sha256'],
                           'source_sha256':result(take)['sha256'],'review':review['id'],
                           'original_dialogue':shot['dialogue'],'skill_sha256':fingerprint(SKILL)})
    return {'artifact':str(receipt),'artifact_sha256':fingerprint(receipt)}


def dispatch_performance_repair(agent, db, row, plan_file, shot, state, take, speech, out):
    from film_project import enqueue

    ident=shot['id']
    repairs=state.setdefault('performance_reframes',{})
    if ident in repairs or not state.get('issues',{}).get(ident) or not shot.get('dialogue'):
        return
    history=state.get('shot_recovery',{}).get(ident,[])
    if not any(item.get('route') in {'Repair','Redesign'} for item in history):
        return
    compact=[{key:item[key] for key in ('route','field','reason') if key in item} for item in history]
    repairs[ident]=enqueue(agent,db,row['project'],'film-checklist-repair',
        {'production':row['id'],'shot':ident,'plan':str(plan_file),'plan_sha256':fingerprint(plan_file),
         'take':take['id'],'review':speech['id'],'attempts':compact})
    state.setdefault('checklist_decisions',{}).setdefault('performance',{})[ident]={
        'job':repairs[ident],'status':'正在用实录退件选择新拍法','prior_take':take['id'],'review':speech['id']}


def apply_performance_repairs(agent, db, plan_file, plan, state):
    from film_project import job,result,verified

    applied=state.setdefault('applied_performance_reframes',{})
    decisions=state.setdefault('checklist_decisions',{}).setdefault('performance',{})
    for shot in (shot for scene in plan['scenes'] for shot in scene['shots']):
        ident=shot['id']
        child=state.get('performance_reframes',{}).get(ident)
        if not child:
            continue
        row=job(db,child)
        if row['state'] in FAILED:
            decisions[ident].update(status='需要新的可拍依据',outcome=row['error'])
            continue
        if row['state']!='completed':
            continue
        details=json.loads(verified(agent,result(row)).read_text())
        if details['shot']!=ident or details['plan_sha256']!=fingerprint(plan_file):
            raise ValueError('表演修订与当前镜头或台本版本不同。')
        shot.update(details['patch'])
        if applied.get(ident)!=child:
            applied[ident]=child
            state['renders'].pop(ident,None)
            state['speech'].pop(ident,None)
            state['issues'].pop(ident,None)
            decisions[ident].update(status='新拍法已写入拍摄单',outcome=details['reason'],
                                    method=details['route'],receipt=result(row)['artifact'])
