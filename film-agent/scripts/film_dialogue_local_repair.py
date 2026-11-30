"""Offer existing native performances to the film agent before spending another render."""
import json
from pathlib import Path

from film_edge_repair import sample
from film_edges import write_receipt
from film_project import job, result, verified
from film_source_windows import require_clean_source_window
from film_speech import speech_line_usable
from film_timeline_access import FPS, extract_continuous
from media_segments import fingerprint
from verify_dsw_film_dialogue import verify


KIND = 'dialogue-local-repair'


def bind(agent, db, project, inputs):
    if (set(inputs) != {'production','shot','rejection','window_evidence'}
            or not isinstance(inputs['window_evidence'],list)):
        raise ValueError('定点对白返修须登记制作、镜号、语义退件和候选原声证据。')
    identifiers=[inputs['production'],inputs['rejection'],*inputs['window_evidence']]
    if (len(inputs['window_evidence'])>8 or not all(isinstance(k,str) and k for k in identifiers)
            or len(set(identifiers))!=len(identifiers)):
        raise ValueError('请使用这个项目的明确且不重复的取证任务。')
    production,rejected,*windows=(job(db,k) for k in identifiers)
    if (production['kind']!='film-project' or rejected['kind']!='dialogue-equivalence'
            or any(r['project']!=project for r in [production,rejected,*windows])
            or rejected['state']!='completed' or result(rejected).get('semantic_decision')!='repair'
            or any(r['kind']!='dialogue-evidence' for r in windows)):
        raise ValueError('定点返修只使用同项目已确认的对白缺陷与原声证据。')
    scope=json.loads(rejected['inputs'])
    take=job(db,scope['take'])
    contract=agent.personal_file(json.loads(take['inputs'])['shot_contract'])
    if contract.parent.name!=production['id'] or not contract.name.startswith(inputs['shot']+'-'):
        raise ValueError('退件底片须对应这一制作的同一镜。')
    for row in windows:
        dependencies=json.loads(row['dependencies'])
        if len(dependencies)!=1:
            raise ValueError('每份语音证据须绑定唯一被取证的实拍。')
        source=job(db, dependencies[0])
        source_contract=agent.personal_file(json.loads(source['inputs'])['shot_contract'])
        if (source['kind']!='render' or source['state']!='completed' or source['project']!=project
                or source_contract.parent!=contract.parent
                or not source_contract.name.startswith(inputs['shot']+'-')):
            raise ValueError('替代录制须为同一镜号的真实表演。')
    return [rejected['id'],*(r['id'] for r in windows)]


def candidates(agent,db,inputs,rejection):
    scope=json.loads(rejection['inputs'])
    for identifier in inputs['window_evidence']:
        row=job(db,identifier)
        evidence=json.loads(verified(agent,result(row)).read_text())
        target=job(db,json.loads(row['dependencies'])[0])
        data=result(target)
        media=verified(agent,data,digest='sha256')
        count=agent.frame_count(media)
        windows=[]
        for proof in evidence['lines']:
            if (not speech_line_usable(proof) or proof['expected']!=scope['line']
                    or proof['sha256']!=data['sha256']):
                continue
            first=round(proof['start_seconds']*FPS)
            last=min(count,round(proof['end_seconds']*FPS))
            if last-first<18:
                continue
            require_clean_source_window(agent.ROOT,data['sha256'],first,last)
            windows.append((first,last,proof))
        if not windows:
            continue
        # The earliest clean in-point and a later clean in-point give the editor a breathing choice.
        windows.sort(key=lambda entry:(entry[0],-entry[1]))
        selected=windows[:1]
        latest=next((item for item in reversed(windows)
                     if item[0]-windows[0][0]>=3 and item[1]-item[0]>=24),None)
        if latest:
            selected.append(latest)
        for begin,end,proof in selected:
            yield {'take':target['id'],'source':str(media),'source_sha256':data['sha256'],
                   'frames':[begin,end],'full_take':begin==0 and end==count,
                   'transcript':proof['transcript'],'asr_evidence':identifier}


def select(agent,scope,failed,options):
    from local_story_gateway import generate_json

    agent.configure_text()
    evidence=[]
    pictures=[]
    for index,item in enumerate(options):
        start,stop=item['frames']
        points=sorted({start+(stop-start-1)*i//7 for i in range(8)})
        pictures.extend(sample(Path(item['source']),frame/FPS) for frame in points)
        evidence.append({'id':index,'frames':points,'candidate':item})
    answer=generate_json(
        '你负责这一个镜头的原声定点修复。所有备选都来自同一镜的原生表演。'
        '每组画面按实际帧号排列，给出了每组的完整转写。判断说话者可辨、表演没有突兀跳步，'
        '镜头内的关键人物行动和答复能否保留，并检查起收是否有可剪余地。'
        '保留原生嘴部表演及同帧同步声音。若一条旧拍干净且表演一致，可直接复用。'
        '如果去掉坏开头仍有完整答复与反应，可仅留余下的连续音画。'
        '这些是画面与转写证据，不宣称听过音频或验证过逐音素。'
        '没有可靠候选就返回 choice:null，说明缺的证据。'
        '返回 {"choice":数字或null,"reason":"可见动作和听录依据","speaker_visible":true或false}。\n'
        +agent.json_text({'brief':scope,'fault':failed,'evidence':evidence}),1900,images=pictures)
    k=answer.get('choice')
    if (set(answer)!={'choice','reason','speaker_visible'}
            or not isinstance(answer['reason'],str) or not answer['reason'].strip()
            or type(answer['speaker_visible']) is not bool
            or (k is not None and (type(k) is not int or not 0<=k<len(options)))):
        raise ValueError('原声返修裁决缺少实际素材编号或理由。')
    return answer


def execute(agent,db,row,inputs,out):
    bind(agent,db,row['project'],inputs)
    rejection=job(db,inputs['rejection'])
    scope=json.loads(rejection['inputs'])
    rejected=json.loads(verified(agent,result(rejection)).read_text())
    options=list(candidates(agent,db,inputs,rejection))
    decision=(select(agent,scope,rejected['lines'][0],options) if options else
              {'choice':None,'reason':'没有一段复用音画通过完整对白核对。','speaker_visible':False})
    proof={'decision':decision,'options':options,'production':inputs['production'],'shot':inputs['shot'],
           'line':scope['line'],'rejected_take':scope['take']}
    note=out/'dialogue-repair.json'
    if decision['choice'] is None:
        write_receipt(note,proof)
        return {'state':'no_reusable_take','artifact':str(note),'artifact_sha256':fingerprint(note)}
    choice=options[decision['choice']]
    source=agent.personal_file(choice['source'])
    first,last=choice['frames']
    if choice['full_take']:
        clip=source
    else:
        clip=out/'shot.mp4'
        extract_continuous(source,first,last,clip)
        if agent.frame_count(clip)!=last-first:
            raise ValueError('修后视频与选定的连续帧区间不一致。')
    if fingerprint(source)!=choice['source_sha256']:
        raise ValueError('定点返修期间原片发生改变。')
    audio=verify(clip,scope['line'],0,None,None,on_dsw=True)
    proof.update({'selected':choice,'audio':audio,'av_timing':'same_native_window',
                  'caption':audio['transcript'],'frame_count':last-first})
    write_receipt(note,proof)
    if not speech_line_usable(audio):
        return {'state':'needs_audio_review','artifact':str(note),'artifact_sha256':fingerprint(note)}
    return {'state':'usable','artifact':str(clip),'sha256':audio['sha256'],
            'repair_receipt':str(note),'repair_sha256':fingerprint(note),'width':1536,'height':864,
            'native_audio_verified':True,'original_render':choice['take']}


def adopt(agent,db,project,production,shots,state):
    rows=db.execute("""SELECT * FROM jobs WHERE project=? AND kind=? AND state='completed'
                       AND json_extract(inputs,'$.production')=? ORDER BY rowid DESC""",
                    (project,KIND,production)).fetchall()
    applied=state.setdefault('native_dialogue_repairs',{})
    for row in rows:
        data=result(row)
        if data.get('state')!='usable':
            continue
        inputs=json.loads(row['inputs'])
        name=inputs['shot']
        if name not in shots or name in applied:
            continue
        receipt=json.loads(verified(agent,data,'repair_receipt','repair_sha256').read_text())
        if receipt['line']!=shots[name]['dialogue'] or receipt['production']!=production:
            continue
        prior_id=state['renders'].get(name)
        if prior_id is None:
            continue
        prior=job(db,prior_id)
        if prior['state']=='running':
            continue
        if old_issue:=state['issues'].get(name):
            if old_issue.get('step') not in ('dialogue-evidence','dialogue-equivalence'):
                continue
        replacement=data['original_render'] if receipt['selected']['full_take'] else row['id']
        if prior['state']=='queued':
            with db:
                removed=db.execute("UPDATE jobs SET state='withdrawn',error=?,updated_at=?"
                                   " WHERE id=? AND state='queued'",
                                   ('同镜原生音画已通过定点返修。',agent.timestamp(),prior_id))
                if not removed.rowcount:
                    continue
        if replacement!=prior_id:
            state['renders'][name]=replacement
            state['speech'].pop(name,None)
        state['issues'].pop(name,None)
        applied[name]=row['id']
