"""Give the director measured cut candidates and retain their receipts by edit version."""
import json

from film_edges import write_receipt
from film_project import job, result, verified
from film_timeline_access import FPS, cut_context, extract_continuous, native_index, validate_index
from media_segments import fingerprint


def open_cut(agent, db, project, inputs):
    if mix_id := inputs.get('mix_id'):
        row = job(db,mix_id)
        if (row['project'],row['kind'],row['state']) != (project,'film-mix','completed'):
            raise ValueError('剪法候选须绑定同项目已完成的原始剪辑。')
        receipt=result(row)
        media=verified(agent,receipt)
        timeline=verified(agent,receipt,'timeline','timeline_sha256')
        data=native_index(json.loads(timeline.read_text()),agent.personal_file)
        data['index_sha256']=receipt['timeline_sha256']
        edition={'media':str(media),'sha256':receipt['artifact_sha256'],'frames':data['frames']}
    else:
        edition,data=agent.load_timeline(project,inputs.get('edition_id'))
    validate_index(data,edition['frames'])
    return edition,data


def bind(agent, db, project, kind, inputs):
    shared={'cut_frame','objective','edition_id','mix_id'}
    allowed=shared | ({'regions'} if kind=='registered-join' else set())
    if (inputs.keys()-allowed or not {'cut_frame','objective'}<=inputs.keys()
            or {'edition_id','mix_id'}<=inputs.keys()
            or not isinstance(inputs['objective'],str) or not 0<len(inputs['objective'].strip())<=400):
        raise ValueError('请提供实际切点、导演目标，以及至多一个剪辑版本。')
    if 'regions' in inputs:
        regions=inputs['regions']
        if (not isinstance(regions,list) or len(regions)!=2
                or any(not isinstance(r,list) or len(r)!=4
                       or any(type(x) not in (int,float) or not 0<=x<=1 for x in r)
                       or r[2]-r[0]<.15 or r[3]-r[1]<.15 for r in regions)):
            raise ValueError('须分别给出切点两侧共同对象的归一化取景区。')
    edition,data=open_cut(agent,db,project,inputs)
    cut_context(data,inputs['cut_frame'])
    return {**inputs,'edition_sha256':edition['sha256'],'index_sha256':data['index_sha256']}


def verified_cut(agent,db,project,inputs):
    edition,data=open_cut(agent,db,project,inputs)
    media=agent.personal_file(edition['media'])
    if (edition['sha256']!=inputs['edition_sha256'] or data['index_sha256']!=inputs['index_sha256']
            or fingerprint(media)!=edition['sha256']):
        raise ValueError('剪辑或时间线版本已经变化，须根据实际版本重新选切点。')
    return media,data,cut_context(data,inputs['cut_frame'])


def render(agent,db,project,inputs,out):
    from film_registered_join import (EDGES, FRAMES, Span, Unsuitable, check_handle, encode,
                                      protects, read, registered_frames)

    base,data,cut=verified_cut(agent,db,project,inputs)
    boundary=cut['frame']
    outgoing,incoming=cut['outgoing'],cut['incoming']
    streams=agent.probe(base)['streams']
    video=next(s for s in streams if s['codec_type']=='video')
    if video['avg_frame_rate']!=f'{FPS}/1' or not any(s['codec_type']=='audio' for s in streams):
        raise ValueError('对位的工作剪必须是24fps，并含已批准的连续混音。')
    width,height=video['width'],video['height']
    source_map=agent.timeline_sources(db,project,data)
    regions=inputs.get('regions',[[0,0,1,1],[0,0,1,1]])
    attempts=[]
    record={'state':'unsuitable','cut':cut,'objective':inputs['objective'],'regions':regions,
            'edition_sha256':inputs['edition_sha256'],'index_sha256':inputs['index_sha256'],
            'attempts':attempts}
    target=out/'registered-cut.json'
    for edge in EDGES:
        post=edge=='postroll'
        first,last=(boundary,boundary+FRAMES) if post else (boundary-FRAMES,boundary)
        extended=outgoing if post else incoming
        attempt={'edge':edge,'timeline_frames':[first,last],'source_sha256':extended['source_sha256']}
        attempts.append(attempt)
        try:
            if not outgoing['timeline_frames'][0]<=first<last<=incoming['timeline_frames'][1]:
                raise Unsuitable('transition-crosses-another-cut')
            if guarded:=protects(first,last,data['protected']):
                raise Unsuitable('overlaps-protected-picture',
                                     guarded=[{k:p[k] for k in ('kind','timeline_frames')} for p in guarded])
            if extended.get('transform'):
                raise Unsuitable('requires-source-transform', transform=extended['transform'])
            source_name=source_map.get(extended['source_sha256'])
            if not source_name:
                raise Unsuitable('source-not-staged')
            source=agent.personal_file(source_name)
            if fingerprint(source)!=extended['source_sha256']:
                raise ValueError('出入镜底片指纹与时间线不一致。')
            raw=next(s for s in agent.probe(source)['streams'] if s['codec_type']=='video')
            if (raw['width'],raw['height'],raw['avg_frame_rate'])!=(width,height,f'{FPS}/1'):
                raise Unsuitable('source-profile-differs',size=[raw['width'],raw['height']],fps=raw['avg_frame_rate'])
            source_first=extended['source_frames'][1] if post else extended['source_frames'][0]-FRAMES
            source_span=Span(source,source_first)
            if not str(raw.get('nb_frames','')).isdigit():
                raise Unsuitable('source-frame-count-unavailable')
            if source_first<0 or source_first+FRAMES>int(raw['nb_frames']):
                raise Unsuitable('no-source-handles', requested=[source_first,source_first+FRAMES],
                                 decoded_frames=int(raw['nb_frames']))
            attempt['source_frames']=[source_first,source_first+FRAMES]
            attempt['reference_delta']=check_handle(base,edge,boundary,source_span,width,height)
            handle=read(source_span,FRAMES,width,height)
            current=read(Span(base,first),FRAMES,width,height)
            left,right=(handle,current) if post else (current,handle)
            frames,measurements=registered_frames(left,right,regions)
            preview_start=max(outgoing['timeline_frames'][0],first-36)
            preview_stop=min(incoming['timeline_frames'][1],last+36)
            candidate=out/'registered-candidate.mov'
            verification=encode(base,frames,first,last,preview_start,preview_stop,candidate,width,height)
        except Unsuitable as exc:
            attempt.update(status=str(exc),evidence=exc.evidence)
            write_receipt(target,record)
            continue
        attempt.update(status='registered',measurements=measurements)
        record.update(state='candidate',candidate=str(candidate),verification=verification,
                      preview_frames=[preview_start,preview_stop],replacement_frames=[first,last],
                      audio='unchanged-base-pcm',review_state='pending')
        break
    write_receipt(target,record)
    if record['state']=='candidate':
        record['review_job']=agent.submit(db,{'kind':'review-registered-join','project':project,
                                            'inputs':{'candidate_job':out.name}})
        write_receipt(target,record)
    elif any(attempt['status']!='overlaps-protected-picture' for attempt in attempts):
        record['revision_job']=agent.submit(db,{'kind':'revise-registered-join','project':project,
                                               'inputs':{'candidate_job':out.name}})
        write_receipt(target,record)
    return {'artifact':str(target),'artifact_sha256':fingerprint(target),'state':record['state'],
            **{key:record[key] for key in ('candidate','review_job','revision_job') if key in record}}


def plan(agent,db,project,inputs,out):
    from film_edge_repair import sample
    from local_story_gateway import generate_json

    base,data,cut=verified_cut(agent,db,project,inputs)
    at=cut['frame']
    start=max(cut['outgoing']['timeline_frames'][0],at-24)
    stop=min(cut['incoming']['timeline_frames'][1],at+24)
    clip=out/'original-cut.mp4'
    extract_continuous(base,start,stop,clip)
    frames=sorted({start,(start+at)//2,at-1,at,(at+stop-1)//2,stop-1})
    assets={}
    for row in db.execute("SELECT id,result FROM jobs WHERE project=? AND kind='editorial-asset'"
                          " AND state='completed' ORDER BY rowid DESC LIMIT 12",(project,)):
        item=json.loads(row['result'])
        assets[row['id']]={key:item[key] for key in ('role','description','frames')}
    evidence={'clip':str(clip),'clip_sha256':fingerprint(clip),'frame_numbers':frames,'cut':cut,
              'assets':assets,
              'protected':[r for r in data['protected'] if r['timeline_frames'][0]<stop
                           and start<r['timeline_frames'][1]],'objective':inputs['objective']}
    target=out/'direct-cut.json'
    write_receipt(target,{'status':'awaiting-decision','evidence':evidence})
    agent.configure_text()
    answer=generate_json(
        '你是剪辑导演。连续证据文件与取样帧来自实际剪辑切点。判断哪里值得做手法，普通切点可保留。'
        '如果媒介变化有同一可辨物件穿过切口、值得保住位置和运动，可选择 registered-join，工具会测实际源片并保留原混音。'
        '如 assets 中有对应角色的已登记素材，可以选 sound-bridge（只有合适的现场声）、reaction（反应镜）、'
        'occlusion（真实遮挡镜）或 pickup（补拍）。要提交两段相同帧数的实际范围。缺素材时选 keep 或 needs-material。'
        '不要因为要展示技巧而改变叙事关键、动作顺序、对白或视点。'
        '输出 {\"route\":\"...\",\"reason\":\"具体观众读法\",\"evidence\":\"画中可见依据\",'
        '\"regions\":null 或 [[左素材归一化x1,y1,x2,y2],[右素材归一化x1,y1,x2,y2]],'
        '\"patch\":null 或 {\"asset_job\":\"确切键\",\"timeline_frames\":[a,b],\"source_frames\":[c,d],'
        '\"gain_db\":-18}}。gain_db只在sound-bridge提供。'
        '用 regions 指定足够大的共同主体区域。没有共同对象就不要选 registered-join。'
        +agent.json_text({k:v for k,v in evidence.items() if k not in ('clip','clip_sha256')}),2300,
        images=[sample(clip,(i-start)/FPS) for i in frames])
    route=answer.get('route')
    if (route not in {'registered-join','sound-bridge','reaction','occlusion','pickup','keep','needs-material'}
            or any(not isinstance(answer.get(k),str) or not answer[k].strip() for k in ('reason','evidence'))):
        write_receipt(target,{'status':'invalid-decision','evidence':evidence,'answer':answer})
        raise ValueError('剪辑决策须说明实际证据与观众需要读到什么。')
    record={'status':'decision','evidence':evidence,'answer':answer}
    write_receipt(target,record)
    if route=='registered-join':
        child={k:inputs[k] for k in ('cut_frame','objective','edition_id','mix_id') if k in inputs}
        if answer.get('regions') is not None:
            child['regions']=answer['regions']
        record['next_job']=agent.submit(db,{'project':project,'kind':route,'inputs':child})
        write_receipt(target,record)
    elif route in {'sound-bridge','reaction','occlusion','pickup'}:
        edit=answer.get('patch')
        required={'asset_job','timeline_frames','source_frames'}|({'gain_db'} if route=='sound-bridge' else set())
        if (not isinstance(edit,dict) or edit.keys()!=required
                or not isinstance(edit['asset_job'],str) or edit['asset_job'] not in assets
                or assets[edit['asset_job']]['role']!=route):
            raise ValueError('可执行剪法需要当前项目的对应资产及实际改动区间。')
        payload={**{k:inputs[k] for k in ('edition_id','mix_id','objective') if k in inputs},
                 'method':route,**edit}
        record['next_job']=agent.submit(db,{'project':project,'kind':'timeline-patch','inputs':payload})
        write_receipt(target,record)
    return {'artifact':str(target),'artifact_sha256':fingerprint(target),'route':route,
            **({'next_job':record['next_job']} if 'next_job' in record else {})}


def review_inputs(db,project,inputs):
    if (set(inputs)!={'candidate_job'} or not isinstance(inputs['candidate_job'],str)):
        raise ValueError('请指定同项目已登记的跨媒介对位任务。')
    row=job(db,inputs['candidate_job'])
    if row['project']!=project or row['kind'] not in {'registered-join','same-plate-join'}:
        raise ValueError('只能复验同项目的对位候选。')
    return [row['id']]


def inspect_candidate(agent,db,project,inputs,out):
    """Inspect all successive frames in the actual transition and surrounding handles."""
    import base64
    import cv2
    import numpy as np

    from film_registered_join import Span, read
    from local_story_gateway import generate_json

    dependencies=review_inputs(db,project,inputs)
    origin=job(db,dependencies[0])
    summary=result(origin)
    if origin['state']!='completed' or summary.get('state')!='candidate':
        raise ValueError('该切点未产生有效的对位候选。')
    receipt=json.loads(verified(agent,summary).read_text())
    media=agent.personal_file(receipt['candidate'])
    digest=receipt['verification']['sha256']
    if fingerprint(media)!=digest:
        raise ValueError('候选视频与对位回执不一致。')
    offset,limit=receipt['preview_frames']
    first,last=receipt.get('transition_frames',receipt['replacement_frames'])
    start,stop=max(offset,first-6),min(limit,last+6)
    v=next(s for s in agent.probe(media)['streams'] if s['codec_type']=='video')
    frames=read(Span(media,start-offset),stop-start,v['width'],v['height'])
    parent=origin if origin['kind']=='registered-join' else job(db,receipt['registration_job'])
    base,_,_=verified_cut(agent,db,project,json.loads(parent['inputs']))
    initial=read(Span(base,start),stop-start,v['width'],v['height'])
    tiles=[]
    for previous,proposed in zip(initial,frames,strict=True):
        tiles.append(np.hstack([cv2.resize(frame,(320,180),interpolation=cv2.INTER_AREA)
                                for frame in (previous,proposed)]))
    groups=[]
    for i in range(0,len(tiles),4):
        images=[]
        for n,tile in enumerate(tiles[i:i+4],start=start+i):
            cv2.rectangle(tile,(0,0),(106,24),(14,14,14),-1)
            cv2.putText(tile,f'frame {n:04d}',(6,17),cv2.FONT_HERSHEY_SIMPLEX,.48,(242,242,242),1,cv2.LINE_AA)
            images.append(tile)
        sheet=np.vstack(images)
        success, encoded=cv2.imencode('.jpg',sheet,[cv2.IMWRITE_JPEG_QUALITY,89])
        if not success:
            raise RuntimeError('切点逐帧图册编码失败。')
        (out/f'frames-{start+i:04d}.jpg').write_bytes(encoded.tobytes())
        groups.append(base64.b64encode(encoded).decode('ascii'))
    target=out/'registration-review.json'
    evidence={'candidate':str(media),'candidate_sha256':digest,'timeline_frames':[start,stop],
              'changed_frames':[first,last],'audio':'unchanged-base-pcm','objective':receipt['objective'],
              'all_frames_in_range':True}
    write_receipt(target,{'state':'images-ready',**evidence})
    agent.configure_text()
    answer=generate_json(
        '盲审同一切点两个版本。每行左图和右图是同一时刻的两个版本，帧号从上到下连续。'
        '右图是当前候选。比较两版在切点附近的动作、形状和媒介变化，不从技术名称推断好坏。'
        '分别判断运动几何与观众能否认出媒介变化。轻微的冷暖或对比变化可以判 subtle。'
        '检查人物、船身或目标轮廓有没有跳位、重影、反向、突然变速，比较中段及边缘。'
        '每个结论引用帧号和物体。若只靠图册仍不能判断就选 uncertain，勿声称已听完或批准母版。'
        '输出 JSON {"motion":"coherent|break|uncertain","medium":"clear|subtle|jarring|uncertain",'
        '"evidence":"具体帧号和可见事实","next":"具体采用或改进建议"}。'+agent.json_text(evidence),
        2200,images=groups)
    if (answer.get('motion') not in {'coherent','break','uncertain'}
            or answer.get('medium') not in {'clear','subtle','jarring','uncertain'}
            or any(not isinstance(answer.get(key),str) or not answer[key].strip() for key in ('evidence','next'))):
        write_receipt(target,{'state':'invalid-decision',**evidence,'answer':answer})
        raise ValueError('对位复验须分别判断运动与媒介变化，并提供可见证据。')
    report={'state':'scoped-visual-review',**evidence,'review':answer}
    write_receipt(target,report)
    if (origin['kind']=='registered-join' and (answer['motion']=='break'
            or answer['medium'] in {'subtle','jarring'})):
        report['revision_job']=agent.submit(db,{'kind':'revise-registered-join','project':project,
            'inputs':{'candidate_job':origin['id'],'review_job':out.name}})
        write_receipt(target,report)
    if answer['motion']=='coherent' and answer['medium']=='clear':
        report['patch_job']=agent.submit(db,{'kind':'timeline-patch','project':project,
                                            'inputs':{'review_job':out.name}})
        write_receipt(target,report)
    return {'artifact':str(target),'artifact_sha256':fingerprint(target),
            'motion':answer['motion'],'medium':answer['medium'],
            **{key:report[key] for key in ('revision_job','patch_job') if key in report}}


def revision_inputs(db,project,kind,inputs):
    if kind=='same-plate-join':
        if not {'revision_job'}<=inputs.keys() or inputs.keys()-{'revision_job','tool_build'}:
            raise ValueError('同底板试剪须绑定独立的返修决策。')
        row=job(db,inputs['revision_job'])
        if (row['project'],row['kind'])!=(project,'revise-registered-join'):
            raise ValueError('只能执行同项目的返修决策。')
        deps=[row['id']]
        if built:=inputs.get('tool_build'):
            construction=job(db,built)
            if (construction['project'],construction['kind'])!=(project,'media-tool-build'):
                raise ValueError('同底板工具须由本项目的工具研制任务提供。')
            deps.append(built)
        return deps
    if (not {'candidate_job'}<=inputs.keys() or inputs.keys()-{'candidate_job','review_job'}):
        raise ValueError('须绑定本项目实剪候选及可选复验。')
    origin=job(db,inputs['candidate_job'])
    if (origin['project'],origin['kind'])!=(project,'registered-join'):
        raise ValueError('返修须从同项目的原始对位任务出发。')
    if review:=inputs.get('review_job'):
        row=job(db,review)
        if ((row['project'],row['kind'])!=(project,'review-registered-join')
                or json.loads(row['inputs'])['candidate_job']!=origin['id']):
            raise ValueError('须使用该候选的同版复验结果。')
    return [origin['id'],*([review] if review else [])]


def plate_context(agent,db,project,origin):
    from film_registered_join import Span, protects
    previous=json.loads(origin['inputs'])
    base,index,cut=verified_cut(agent,db,project,previous)
    start,stop=cut['incoming']['timeline_frames']
    outgoing=cut['outgoing']
    evidence={'checked_frames':[start,stop],'available':False}
    source_path=agent.timeline_sources(db,project,index).get(outgoing['source_sha256'])
    blocked=protects(start,stop,index['protected'])
    if (not source_path or outgoing.get('transform') or blocked
            or stop-start>96 or stop-start<12):
        return base,cut,None,{**evidence,'protected':bool(blocked),'staged':bool(source_path),
                              'source_transform':outgoing.get('transform')}
    raw=agent.personal_file(source_path)
    if fingerprint(raw)!=outgoing['source_sha256']:
        raise ValueError('延伸底板的文件与实际剪辑指纹不同。')
    source=next(v for v in agent.probe(raw)['streams'] if v['codec_type']=='video')
    picture=next(v for v in agent.probe(base)['streams'] if v['codec_type']=='video')
    origin_start=outgoing['source_frames'][1]
    count=str(source.get('nb_frames',''))
    remaining=(int(count) if count.isdigit() else 0)-origin_start
    same_profile=all(source[key]==picture[key] for key in ('width','height','avg_frame_rate'))
    evidence.update(outgoing_frames_after_cut=remaining,required=stop-start,profile_matches=same_profile)
    if remaining<stop-start or not same_profile:
        return base,cut,None,evidence
    return base,cut,Span(raw,origin_start),{**evidence,'available':True}


def revise(agent,db,project,inputs,out):
    from film_edge_repair import sample
    from local_story_gateway import generate_json
    origin=job(db,inputs['candidate_job'])
    report=json.loads(verified(agent,result(origin)).read_text())
    if report['state']=='candidate' and not inputs.get('review_job'):
        raise ValueError('候选已经完成，须绑定该候选的正式复验结论。')
    review=job(db,inputs['review_job']) if inputs.get('review_job') else None
    previous=json.loads(verified(agent,result(review)).read_text()).get('review') if review else None
    if review and (not previous or (previous['motion']!='break' and previous['medium'] not in {'subtle','jarring'})):
        raise ValueError('现版复验没有给出需换修法的具体证据。')
    base,cut,span,ability=plate_context(agent,db,project,origin)
    at=cut['frame']
    first=max(at-8,cut['outgoing']['timeline_frames'][0])
    last=min(at+13,cut['incoming']['timeline_frames'][1]-1)
    from film_media_tools import catalog
    library={item['id']:{'name':item['name'],'use':item['why']} for item in catalog(agent.ROOT)}
    holdouts={}
    if span and report['state']=='unsuitable':
        current=fingerprint(span.path)
        for potential in db.execute("SELECT id,result FROM jobs WHERE project=? AND kind='registered-join'"
                                    " AND state='completed' AND id<>? ORDER BY rowid DESC LIMIT 8",
                                    (project,origin['id'])):
            if result(potential).get('state')!='unsuitable':
                continue
            other=job(db,potential['id'])
            _,_,holdout,_=plate_context(agent,db,project,other)
            if holdout is not None and fingerprint(holdout.path)!=current:
                holdouts[other['id']]=json.loads(other['inputs'])['objective']
    choices=['same-plate-etching','use-media-tool','keep','needs-other-material']
    if holdouts:
        choices.append('author-media-tool')
    evidence={'objective':report['objective'],'observations':previous,'attempts':report['attempts'],
              'same_plate':ability,'registered_pixel_tools':library,'independent_failures':holdouts,
              'tools':{'same-plate-etching':'继续原底板实帧，将全入镜等长制成线刻，保住动作及原混音'},
              'choices':choices}
    points=[(base,first),(base,at-1),(base,at),(base,last)]
    if span:
        points.extend([(span.path,span.start),
                       (span.path,span.start+ability['required']-1)])
    preview=[sample(path,frame/FPS) for path,frame in points]
    agent.configure_text()
    prompt=('你正在解决上一轮真实试剪的退件。先根据图与测量区分素材不可对位、运动问题、媒介太弱或该剪口本身不需要特效。'
            '前四张图是旧剪的出入点；如有末两张图，它们是同一出镜原底板继续运动的首末帧。'
            '目标需要线刻且 same_plate.available 为 true，并且继续底板不会丢失入镜必须提供的动作、人物信息或道具时，'
            '可以实际选 same-plate-etching；若有适用的 registered_pixel_tools，可选 use-media-tool 并填写 tool_id。'
            '确需编排新的像素操作且有 independent_failures 中不同底片的退件时，可选 author-media-tool 并填写 holdout。'
            '选择 keep 或 needs-other-material 时要说出观察与缺少的材料。'
            '禁止重复原对位。返回 {\"route\":\"...\",\"cause\":\"具体失败证据\",\"why\":\"选择依据\",'
            '\"expected\":\"改好后观众看到什么\"}。')
    answer=generate_json(prompt+agent.json_text(evidence),2500,images=preview)
    if (answer.get('route') not in evidence['choices']
            or any(not isinstance(answer.get(key),str) or not answer[key].strip() for key in ('cause','why','expected'))
            or (answer['route'] in {'same-plate-etching','use-media-tool'} and not ability['available'])
            or (answer['route']=='use-media-tool' and (not isinstance(answer.get('tool_id'),str)
                                                       or answer['tool_id'] not in library))
            or (answer['route']=='author-media-tool' and (not isinstance(answer.get('holdout'),str)
                                                          or answer['holdout'] not in holdouts))):
        raise ValueError('需要一个有证据、在工具能力范围内的换修法决定。')
    target=out/'revision.json'
    data={'decision':answer,'origin':origin['id'],'evidence':evidence}
    write_receipt(target,data)
    if answer['route'] in {'same-plate-etching','use-media-tool','author-media-tool'}:
        chosen={'revision_job':out.name}
        if answer['route']=='author-media-tool':
            chosen['tool_build']=agent.submit(db,{'kind':'media-tool-build','project':project,
                'inputs':{'failure':origin['id'],'holdout':answer['holdout']}})
            data['tool_build']=chosen['tool_build']
        data['next_job']=agent.submit(db,{'kind':'same-plate-join','project':project,'inputs':chosen})
        write_receipt(target,data)
    return {'artifact':str(target),'artifact_sha256':fingerprint(target),'route':answer['route'],
            **({'next_job':data['next_job']} if 'next_job' in data else {})}


def same_plate(agent,db,project,inputs,out):
    from film_plate_etching import etched_transition
    from film_registered_join import FRAMES, check_handle, encode, read
    changed=job(db,inputs['revision_job'])
    plan=json.loads(verified(agent,result(changed)).read_text())
    route=plan['decision']['route']
    if route not in {'same-plate-etching','use-media-tool','author-media-tool'}:
        raise ValueError('该导演决策未选择同底板画层。')
    origin=job(db,plan['origin'])
    base,cut,span,ability=plate_context(agent,db,project,origin)
    if span is None:
        raise ValueError('同底板依据已经变化。')
    start,stop=ability['checked_frames']
    picture=next(v for v in agent.probe(base)['streams'] if v['codec_type']=='video')
    width,height=picture['width'],picture['height']
    delta=check_handle(base,'postroll',start,span,width,height)
    frames=read(span,stop-start,width,height)
    preview_start=max(cut['outgoing']['timeline_frames'][0],start-36)
    candidate=out/'same-plate-candidate.mov'
    if route in {'use-media-tool','author-media-tool'}:
        from film_media_tools import lookup,shaded
        if route=='author-media-tool':
            if inputs.get('tool_build')!=plan.get('tool_build'):
                raise ValueError('自建工具须来自本次返修发出的真实研制路线。')
            identifier=result(job(db,inputs['tool_build']))['tool_id']
        else:
            identifier=plan['decision']['tool_id']
        tool=lookup(agent.ROOT,identifier)
        count=tool['program']['transition_frames']
        rendered=shaded(frames,tool['program'])
    else:
        count=FRAMES
        rendered=etched_transition(frames,count)
    verification=encode(base,list(rendered),start,stop,preview_start,stop,candidate,width,height)
    target=out/'same-plate-cut.json'
    receipt={'state':'candidate','candidate':str(candidate),'verification':verification,
             'registration_job':origin['id'],'objective':json.loads(origin['inputs'])['objective'],
             'preview_frames':[preview_start,stop],'replacement_frames':[start,stop],
             'transition_frames':[start,start+count],
             'evidence':{**ability,'base_match':delta,'source':str(span.path),'source_sha256':fingerprint(span.path),
                         'source_frames':[span.start,span.start+len(frames)]}}
    write_receipt(target,receipt)
    receipt['review_job']=agent.submit(db,{'kind':'review-registered-join','project':project,
                                         'inputs':{'candidate_job':out.name}})
    write_receipt(target,receipt)
    return {'artifact':str(target),'artifact_sha256':fingerprint(target),'state':'candidate',
            'candidate':str(candidate),'review_job':receipt['review_job']}
