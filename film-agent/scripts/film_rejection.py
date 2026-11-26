"""Evidence-scoped routing for rejected film work."""
import json
from pathlib import Path

from film_continuity_skill import learn, proposal
from film_edge_repair import sample
from film_edges import write_receipt
from film_timeline_access import FPS, cut_context, extract_continuous
from media_segments import fingerprint

KINDS = {'identity', 'action', 'space', 'emotion'}
BRANCH_CONCERNS = KINDS | {'dialogue'}
TOLERABLE = {'visual_detail','performance_detail','editorial_style','ambient_detail'}


def review_scope(report):
    story = report.get('story')
    reason = report.get('reason')
    concern = report.get('concern')
    tolerated = report.get('tolerated', [])
    if (story not in {'pass','fail','uncertain'} or not isinstance(reason,str) or not reason.strip()
            or 'concern' not in report or not isinstance(tolerated,list) or len(tolerated)>3):
        raise ValueError('关键因果复验须给出结论、可见理由和实际追加检查。')
    if concern is not None and (not isinstance(concern,dict) or set(concern)!={'kind','question'}
            or concern['kind'] not in BRANCH_CONCERNS or not isinstance(concern['question'],str)
            or not 0<len(concern['question'].strip())<=300):
        raise ValueError('追加检查必须定位到会改变关键理解的具体疑点。')
    for item in tolerated:
        if (not isinstance(item,dict) or set(item)!={'kind','observation','impact'}
                or item['kind'] not in TOLERABLE or any(not isinstance(item[k],str)
                    or not 0<len(item[k].strip())<=300 for k in ('observation','impact'))):
            raise ValueError('只允许说明与关键因果无关的可容忍表现。')
    return {'story':story,'reason':reason,'concern':concern,'tolerated':tolerated}



def bound_inputs(agent, db, project, value):
    if (not {'rejected_id', 'fact'} <= value.keys()
            or value.keys() - {'rejected_id', 'fact', 'concern', 'cut_frame'}
            or not isinstance(value['fact'], str) or not 0 < len(value['fact'].strip()) <= 500):
        raise ValueError('退件分流须绑定实际任务与必须保留的剧情事实。')
    row = db.execute('SELECT project,kind,state FROM jobs WHERE id=?', (value['rejected_id'],)).fetchone()
    if row is None or row['project'] != project or row['kind'] not in {'review-shot','verify-edit','render'}:
        raise ValueError('退件证据须来自同项目的审核、复验或渲染。')
    if row['kind'] == 'render' and row['state'] != 'failed':
        raise ValueError('Retry 路径只受理已结束的执行失败。')
    if ('cut_frame' in value) != ('concern' in value):
        raise ValueError('跨镜取证须同时指定已登记切点和具体疑点。')
    if 'cut_frame' in value:
        concern = value['concern']
        if (not isinstance(concern,dict) or set(concern) != {'kind','question'}
                or concern['kind'] not in KINDS or not isinstance(concern['question'],str)
                or not 0 < len(concern['question'].strip()) <= 300):
            raise ValueError('只对身份、动作、空间或情绪的具体疑点提取连续切点。')
        edition,index = agent.load_timeline(project)
        cut_context(index,value['cut_frame'])
        value = {**value,'edition_sha256':edition['sha256'],'timeline_sha256':index['index_sha256']}
    # A terminal render failure is evidence, not a success dependency.
    return value, [] if row['kind']=='render' else [value['rejected_id']]


def next_task(agent, db, project, kind, inputs):
    return agent.submit(db, {'project':project,'kind':kind,'inputs':inputs})


def audio_decision(report):
    audio, prior = report.get('audio'), report.get('protected_line')
    if (audio and audio.get('word_match') == 'unexpected_speech'
            and (prior is None or prior.get('exact'))):
        return {'route':'Repair','reason':'指定插镜的实际导出检出意外语音，可在保留剧情事实的前提下重选源片区间。',
                'evidence':{'kind':'native_audio','start':audio['start_seconds'],'end':audio['end_seconds'],
                            'source_sha256':audio['sha256'],'detail':audio['word_match']},
                'next':'在同一原片寻找无对白、仍能承载必保事实的区间，再复验改动处。'}
    return None


def execution_decision(row, result):
    if (result.get('signal') == 'h3_execution_failed'
            and result.get('error_type') in {'TimeoutError','ConnectionResetError','BrokenPipeError'}
            and result.get('comfy_id')):
        return {'route':'Retry','reason':'同一锁定拍摄规格已提交，H3 历史回执确认是暂时的执行故障。',
                'evidence':{'kind':'execution_error','code':result['error_type'],'comfy_id':result['comfy_id'],
                            'job':row['id']},'next':'沿用原规格与现有重试预算。'}
    return {'route':None,'reason':'执行记录不足以证明原规格成立且可以重试。',
            'evidence':{'kind':'execution_error','detail':row['error']},'next':'核对运行回执与原规格。'}


def continuous(agent, project, spec, out, source, window):
    start,stop = window
    media = out/'source-evidence.mp4'
    extract_continuous(source,start,stop,media)
    if agent.frame_count(media) != stop-start:
        raise ValueError('续剪证据未覆盖完整源帧。')
    evidence = {'kind':'continuous_source','frames':window,'sha256':fingerprint(media),'clip':str(media)}
    if 'cut_frame' in spec:
        edition,index = agent.load_timeline(project)
        base = agent.personal_file(edition['media'])
        if (edition['sha256'] != spec['edition_sha256'] or index['index_sha256'] != spec['timeline_sha256']
                or fingerprint(base) != edition['sha256']):
            raise ValueError('切点复查须重新绑定新版时间线。')
        cut = cut_context(index,spec['cut_frame'])
        at=cut['frame']
        bounds=[max(0,at-36),min(index['frames'],at+36)]
        path=out/'cut-evidence.mp4'
        extract_continuous(base,*bounds,path)
        if agent.frame_count(path) != bounds[1]-bounds[0]:
            raise ValueError('切点证据未覆盖实际帧。')
        evidence['cut'] = {'clip':str(path),'frames':bounds,'sha256':fingerprint(path),'frame':at,
                           'outgoing_sha256':cut['outgoing']['source_sha256'],
                           'incoming_sha256':cut['incoming']['source_sha256'],
                           'index_sha256':index['index_sha256'],'concern':spec['concern']}
    return evidence


def review_route(agent, project, spec, report, source, out):
    from local_story_gateway import generate_json
    n=agent.frame_count(source)
    timecodes=[r['seconds'] for r in report.get('observations',[]) if isinstance(r.get('seconds'),(int,float))]
    center=round(timecodes[-1]*FPS) if timecodes else n//2
    start=max(0,min(n-1,center-96))
    stop=min(n,max(start+1,center+24))
    proof=continuous(agent,project,spec,out,source,[start,stop])
    points=[start+round((stop-start-1)*i/5) for i in range(6)]
    pictures=[sample(source,f/FPS) for f in points]
    cut_frames=[]
    if cut := proof.get('cut'):
        first,last=cut['frames']
        at=cut['frame']
        cut_frames=sorted({max(first,at-12),at-1,at,min(last-1,at+12)})
        clip=Path(cut['clip'])
        pictures.extend(sample(clip,(f-first)/FPS) for f in cut_frames)
    agent.configure_text()
    with agent.film_experience.applying('review'):
        assessment=generate_json(
            '核查一项关键成片因果。把实际可见的静态事实与动态、关系和声音上尚未证实的地方分开。'
            '给一个具体误读。对实际看得见的静态证物冲突，若可用新的机位、调度或可执行的画面设计保住同一剧情事实，选 Redesign。'
            '只有解决必须改变核心剧情事实或导演意图时才选 Escalate，并给出改变后的事实供导演决定。'
            '证据不足填 unconfirmed。抽帧仅能提供可见事实，不能据此批准入剪或发起渲染。'
            '图片先按 shown_frames 是退件原片，若有 cut_frames，后面才是已登记切点两侧。frame 填退件原片实帧。'
            '返回 JSON {"choice":"Redesign|Escalate|unconfirmed","frame":整帧号,"visible":"看见的事",'
            '"uncertain":"仍不确定的事","misread":"观众可能产生的误读","reason":"原因",'
            '"next":"具体取证、设计或决定","new_fact":null或"必须改变时的新事实",'
            '"prevention":null或{"issue":"实见失误","triggers":["具体适用词","具体适用词"],'
            '"prevention":"可迁移的拍前规避","capture":"简明可执行的摄影或表演动作"}}。'
            '只有实见到可预防的质量问题才写 prevention。将本片人名和情节剥离。'
            '运动和声音没有可靠证据时不凭抽帧归因。'
            +agent.json_text({'must_keep':spec['fact'],'shown_frames':points,'original_question':report['question'],
                              'cut_frames':cut_frames,'cut_concern':spec.get('concern'),
                              'initial_observations':report.get('observations',[])[-6:]}),
            4600,images=pictures)
    if (assessment.get('choice') not in {'Redesign','Escalate','unconfirmed'} or type(assessment.get('frame')) is not int
            or assessment['frame'] not in points or any(not isinstance(assessment.get(k),str)
            or not 0<len(assessment[k].strip())<=500 for k in ('visible','uncertain','misread','reason','next'))):
        raise ValueError('退件判断须绑定实际所见和仍待核的证据。')
    selected=assessment['choice']
    changed=assessment.get('new_fact')
    if selected=='Escalate' and (not isinstance(changed,str) or not changed.strip() or changed.strip()==spec['fact'].strip()):
        selected='unconfirmed'
    if selected=='Redesign' and changed is not None:
        selected='unconfirmed'
    return {'route':selected if selected!='unconfirmed' else None,'reason':assessment['reason'],
            'evidence':{**proof,'source_sha256':fingerprint(source),'observed_frame':assessment['frame'],
                        'visible':assessment['visible'],'uncertain':assessment['uncertain']},
            'misread':assessment['misread'],'next':assessment['next'],
            'new_fact':changed if selected=='Escalate' else None,
            'prevention':assessment.get('prevention') if selected=='Redesign' else None}


def run(agent,db,job,spec,out):
    project=job['project']
    prior=db.execute('SELECT * FROM jobs WHERE id=?',(spec['rejected_id'],)).fetchone()
    result=json.loads(prior['result']) if prior['result'] else {}
    receipt=out/'rejection-route.json'
    continuation=None
    if prior['kind']=='render':
        decision=execution_decision(prior,result)
        submitted=json.loads(prior['inputs'])
        if decision['route']=='Retry' and ('shot_contract' not in submitted
                or not submitted.get('source_versions')
                or agent.source_versions('render',submitted)!=submitted['source_versions']):
            decision.update(route=None,reason='缺少可确认、未触动的结构化原拍摄规格。',
                            next='核对原设计与参考资产，暂不发起渲染。')
    else:
        report=agent.personal_file(result['artifact'])
        if result.get('artifact_sha256') and fingerprint(report)!=result['artifact_sha256']:
            raise ValueError('退件回执指纹已变。')
        data=json.loads(report.read_text())
        if prior['kind']=='verify-edit':
            if data['state']!='held':
                raise ValueError('只有复验退件进入分流。')
            decision=audio_decision(data)
            if decision:
                plan=data['branch']['plan']
                locked=plan['spec']
                if plan['spec'].get('previous_verification'):
                    decision={**decision,'route':None,'next':'本轮局部修复预算已用完，保留退件证据。'}
                else:
                    continuation={k:locked[k] for k in ('review_id','preview_boundary','protected_line','edition_id') if k in locked}
                    continuation.update(objective=spec['fact'],previous_verification=prior['id'],
                                        repair_route=job['id'])
            else:
                review=data['cut_evidence']
                evidence={'kind':'export_review','report_sha256':fingerprint(report),'detail':review}
                concern=review.get('concern')
                branch=data['branch']
                if (isinstance(concern,dict) and concern.get('kind') in BRANCH_CONCERNS
                        and isinstance(concern.get('question'),str) and concern['question'].strip()):
                    index=branch['timeline']
                    cut=cut_context(index,branch['plan']['spec']['boundary'])
                    at=cut['frame']
                    media=agent.personal_file(branch['media'])
                    if fingerprint(media)!=branch['media_sha256']:
                        raise ValueError('待确认切点对应的实际导出已变。')
                    bounds=[max(0,at-36),min(index['frames'],at+36)]
                    clip=out/'cut-evidence.mp4'
                    extract_continuous(media,*bounds,clip)
                    if agent.frame_count(clip)!=bounds[1]-bounds[0]:
                        raise ValueError('切点连续证据帧数不符。')
                    evidence['cut']={'clip':str(clip),'sha256':fingerprint(clip),'frames':bounds,'frame':at,
                                     'outgoing_sha256':cut['outgoing']['source_sha256'],
                                     'incoming_sha256':cut['incoming']['source_sha256'],
                                     'index_sha256':branch['project_sha256'],'concern':concern}
                decision={'route':None,'reason':'关键事实、切点或原对白仍待确认。',
                          'evidence':evidence,'next':'用实际切点和改动区间核定误读原因。'}
        else:
            if data['finding']=='supported' and 'concern' not in spec:
                raise ValueError('没有退件或明确切点疑点。')
            shot=db.execute("SELECT result FROM jobs WHERE id=? AND project=? AND kind='render' AND state='completed'",
                            (result['render_id'],project)).fetchone()
            rendered=json.loads(shot['result'])
            source=agent.personal_file(rendered['artifact'])
            if fingerprint(source)!=data['sha256'] or data['sha256']!=rendered['sha256']:
                raise ValueError('审核对应的原片已变化。')
            decision=review_route(agent,project,spec,data,source,out)

    decision.update(fact=spec['fact'],rejected_id=prior['id'])
    if suggested := decision.pop('prevention',None):
        try:
            lesson = proposal(suggested)
        except ValueError as error:
            decision['learning_diagnostic']=str(error)
        else:
            item=decision['evidence']
            with db:
                decision['continuity_lesson']=learn(db,project,job['id'],lesson,
                    {'route_job':job['id'],'source_sha256':item['source_sha256'],
                     'clip_sha256':item['sha256'],'frames':item['frames'],'frame':item['observed_frame'],
                     'visible':item['visible'],'reason':decision['reason']},agent.timestamp())
    write_receipt(receipt,decision)
    reply={'artifact':str(receipt),'artifact_sha256':fingerprint(receipt),'route':decision['route'],
           'state':'needs_evidence'}
    route=decision['route']
    if route=='Repair' and continuation:
        reply.update(state='repair_queued',next_job=next_task(agent,db,project,'continue-edit',continuation))
    elif route=='Redesign':
        proposal={'observed':agent.json_text(decision),'keep':spec['fact'],
                  'route':'Redesign','evidence_sha256':fingerprint(receipt)}
        reply.update(state='redesign_queued',next_job=next_task(agent,db,project,'repair-plan',proposal))
    elif route=='Retry':
        inputs=json.loads(prior['inputs'])
        attempt=inputs.get('execution_retry',0)
        prior_queries=db.execute('SELECT count FROM render_resume WHERE job_id=?',(prior['id'],)).fetchone()
        used=attempt+(prior_queries['count'] if prior_queries else 0)
        if used >= len(agent.STORY_RETRY_DELAYS):
            decision.update(next='原素材发生变化或现有重试预算已用完，等待核查。')
            write_receipt(receipt,decision)
            reply.update(artifact_sha256=fingerprint(receipt),state='retry_unavailable')
        else:
            inputs.update(execution_retry=used+1,retry_source=prior['id'])
            bound=db.execute('''SELECT review.inputs AS review_inputs, continuation.inputs AS request
                FROM jobs review JOIN jobs continuation ON json_extract(continuation.inputs,'$.review_id')=review.id
                WHERE review.project=? AND review.kind='review-shot' AND continuation.kind='continue-edit'
                AND json_extract(review.inputs,'$.render_id')=? ORDER BY continuation.rowid LIMIT 1''',
                (project,prior['id'])).fetchone()
            if bound:
                from film_continuation import active, start
                old=json.loads(bound['request'])
                active(agent,project,old)
                options={k:old[k] for k in ('preview_boundary','protected_line','edition_id') if k in old}
                queued=start(agent,db,{'project':project,'render':inputs,'objective':spec['fact'],
                                       'question':json.loads(bound['review_inputs'])['question'],**options})
                reply.update(state='retry_queued',next_job=queued['render_id'],resume=queued)
            else:
                reply.update(state='retry_queued',next_job=next_task(agent,db,project,'render',inputs))
    elif route=='Escalate':
        reply['state']='director_confirmation'
    clips = {}
    if 'clip' in decision['evidence']:
        item=decision['evidence']
        clips['source']={'clip':item['clip'],'sha256':item['sha256']}
    if cut := decision['evidence'].get('cut'):
        clips['cut']={'clip':cut['clip'],'sha256':cut['sha256']}
    if clips:
        reply['evidence_clips']=clips
    return reply


def confirm(agent,db,identifier,request):
    row=db.execute("SELECT * FROM jobs WHERE id=? AND kind='route-rejection' AND state='completed'",(identifier,)).fetchone()
    if row is None or set(request)!={'accept','reason'} or type(request['accept']) is not bool or not isinstance(
            request['reason'],str) or not 0<len(request['reason'].strip())<=500:
        raise ValueError('须明确接受或拒绝此导演决定，并说明理由。')
    result=json.loads(row['result'])
    report=agent.personal_file(result['artifact'])
    if result['state']!='director_confirmation' or fingerprint(report)!=result['artifact_sha256']:
        raise ValueError('本回执没有待确认且内容一致的导演决定。')
    data=json.loads(report.read_text())
    path=report.with_name('director-confirmation.json')
    if path.is_file() and json.loads(path.read_text())['request']!=request:
        raise ValueError('此提案已有不同的导演决定。')
    record={'request':request,'route':identifier,'old_fact':data['fact'],'new_fact':data['new_fact']}
    if request['accept']:
        record['next_job']=next_task(agent,db,row['project'],'repair-plan',{
                'observed':agent.json_text(data),'keep':data['new_fact'],'route':'Redesign',
                'evidence_sha256':fingerprint(report)})
    write_receipt(path,record)
    return record
