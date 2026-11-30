"""Let a film agent finish an independent story from its actually usable coverage."""
from copy import deepcopy
import json
from pathlib import Path
import re

from film_edges import write_receipt
from film_project import Pending, enqueue, job, result, verified
from film_speech import speech_units
from media_segments import fingerprint


def bind(db,project,inputs):
    if 'production' not in inputs or inputs.keys()-{'production','alternates','prior_cut'}:
        raise ValueError('缩剪需要绑定现有单故事制作单。')
    row=job(db,inputs['production'])
    if (row['kind'],row['project'],json.loads(row['inputs']).get('format'))!=('film-project',project,'story'):
        raise ValueError('缩剪必须使用同一本书的单故事分镜与拍摄。')
    if previous:=inputs.get('prior_cut'):
        old=job(db,previous)
        if (old['kind'],old['project'],old['state'])!=('film-delivery-cut',project,'failed') or json.loads(old['inputs'])['production']!=row['id']:
            raise ValueError('缩剪复跑只能使用同一制作的失败回执。')
    alternate=inputs.get('alternates',[])
    if (not isinstance(alternate,list) or len(alternate)>8
            or any(not isinstance(ident,str) or not re.fullmatch('[a-f0-9]{24}',ident) for ident in alternate)
            or len(set(alternate))!=len(alternate)):
        raise ValueError('候选旧拍需要唯一的本片镜头回执。')
    for identifier in alternate:
        take=job(db,identifier)
        if (take['kind'],take['project'],take['state'])!=('render',project,'completed'):
            raise ValueError('只有同书已经回片的素材可作为替补。')
    return inputs


def current_shot(agent,db,plan_digest,shot,state):
    patch=state.get('applied_performance_reframes',{}).get(shot['id'])
    if not patch:
        return shot
    decision=json.loads(verified(agent,result(job(db,patch))).read_text())
    if decision['shot']!=shot['id'] or decision['plan_sha256']!=plan_digest:
        raise ValueError('原音返修回执与当前镜头计划不同。')
    return {**shot,**decision['patch']}


def terms_for_retry(agent,db,project,shot,raw,receipt):
    from verify_dsw_film_dialogue import verify
    from film_speech import normalized_words

    line=receipt['lines'][0]
    expected=shot['dialogue']
    if not normalized_words(expected) or len(normalized_words(expected))!=len(normalized_words(line['transcript'])):
        return []
    script,heard=map(normalized_words,(expected,line['transcript']))
    terms=[]
    span=None
    for i,(a,b) in enumerate(zip(script,heard,strict=True)):
        if a!=b and a not in '他她它':
            if span and span[-1]==i-1:
                span.append(i)
            else:
                span=[i]
                terms.append(span)
    options=[]
    for positions in terms:
        a,b=positions[0],positions[-1]+1
        if b-a==1:
            a=max(0,a-1) if b==len(script) or b<len(script) and script[b] in '的地得' else a
            b=a+2
        phrase=script[a:b]
        if re.fullmatch('[\u3400-\u9fff]{2,12}',phrase):
            options.append(phrase)
    if not options:
        return []
    check=verify(raw,expected,0,None,None,on_dsw=True,approved_terms=options)
    if check['word_match']!='approved_term_homophone':
        return []
    return options


def run(agent,db,row,inputs,out):
    from film_dialogue_equivalence import queue_if_needed
    from film_project_delivery import edit_omissions
    from film_speech import speech_usable
    from local_story_gateway import generate_json

    parent=job(db,inputs['production'])
    spec=json.loads(parent['inputs'])
    ledger=agent.ROOT/'artifacts'/row['project']/parent['id']/'project-state.json'
    state=json.loads(ledger.read_text())
    if not state.get('plan') or job(db,state['plan'])['state']!='completed':
        raise Pending({'stage':'等待本版已批准的台本'})
    source=result(job(db,state['plan']))
    plan=json.loads(verified(agent,source).read_text())
    known=out/'cut-inventory.json'
    previous=inputs.get('prior_cut')
    inherited=out.parent/previous/'cut-inventory.json' if previous else known
    inventory=known if known.is_file() else inherited
    history=json.loads(inventory.read_text()) if inventory.is_file() else {}
    renders={}
    shots={}
    catalog=[]
    for scene in plan['scenes']:
        for original in scene['shots']:
            key=original['id']
            shot=current_shot(agent,db,source['artifact_sha256'],original,state)
            shots[key]=shot
            ident=state['renders'].get(key)
            fields={k:shot.get(k) for k in ('id','beat','dialogue','screen_action','last_frame')}
            line=fields['dialogue']
            facts={'scene':scene['id'] if 'id' in scene else scene.get('scene_id'),
                   'beat':fields['beat'],'line':line,'ready':False}
            catalog.append({'unit':key,**facts})
            if not ident or (child:=job(db,ident))['state']!='completed':
                continue
            raw=result(child)
            prior=history.get(key)
            if not prior or prior.get('take')!=ident:
                path=verified(agent,raw,digest='sha256')
                frames=agent.frame_count(path)
                prior={'take':ident,'frames':frames,'sha256':raw['sha256']}
                history[key]=prior
            if line:
                if not (proof:=state['speech'].get(key)) or (speech:=job(db,proof))['state']!='completed':
                    continue
                readback=json.loads(verified(agent,result(speech)).read_text())
                if not readback.get('lines') or not all(
                    item['sha256']==raw['sha256'] and item.get('expected')==line for item in readback['lines']):
                    continue
                judged=queue_if_needed(agent,db,row['project'],shot,child,speech)
                if judged['state']!='completed':
                    continue
                if not speech_usable(result(judged)):
                    if 'terms' not in prior:
                        path=verified(agent,raw,digest='sha256')
                        prior['terms']=terms_for_retry(agent,db,row['project'],shot,path,readback)
                    if not prior['terms']:
                        continue
                    shot['verified_native_terms']=prior['terms']
            renders[key]=ident
            catalog[-1].update(ready=True,seconds=round(prior['frames']/24,3),
                               action=str(fields['screen_action'])[:195],end=str(fields['last_frame'])[:110])
    alternate={}
    for ident in inputs.get('alternates',[]):
        child=job(db,ident)
        render=json.loads(child['inputs'])
        if 'shot_contract' not in render or ident in renders.values():
            continue
        contract=agent.personal_file(render['shot_contract'])
        if fingerprint(contract)!=render['source_versions'].get(render['shot_contract']):
            continue
        action=json.loads(contract.read_text())
        if action.get('speech') or not all(action.get(field) for field in ('opening','action','outcome','camera')):
            continue
        source_media=result(child)
        raw=verified(agent,source_media,digest='sha256')
        frames=agent.frame_count(raw)
        alternate[ident]={'contract':action,'frames':frames,'sha256':source_media['sha256'],'path':str(raw)}
    write_receipt(known,history)
    measured=sum(history[key]['frames'] for key in renders)
    if measured+sum(item['frames'] for item in alternate.values())<300*24:
        raise Pending({'stage':'正在实时核对可用实拍和同期声','available_seconds':round(measured/24,3)})
    agent.configure_text()
    alt_evidence={}
    if alternate:
        from film_edge_repair import sample
        from local_story_gateway import StoryOutputLimit
        for ident,item in alternate.items():
            action=item['contract']
            lookup={'filename':ident,'action':action['action'][:580],'outcome':action['outcome'][:240]}
            images=[sample(Path(item['path']),int((item['frames']-1)*u)/24) for u in (.25,.75)]
            try:
                appearance=generate_json('只看两张同一实拍的前后图。核对动作和结果是否可辨、人物及物件是否连贯。'
                    '只返回 {"usable":true或false,"visible":"实见的动作和造型，不超80字"}。'
                    +agent.json_text(lookup),650,images=images)
            except StoryOutputLimit:
                # A smaller individual image checks the visible result on the same source.
                appearance=generate_json('只看这张候选镜头的实际结束画面，判断能否提供所述事件结果。'
                    '返回 {"usable":true或false,"visible":"画面实际看见什么"}。'+agent.json_text(lookup),
                    500,images=images[-1:])
            if appearance.get('usable') is True and isinstance(appearance.get('visible'),str):
                alt_evidence[ident]={'seconds':round(item['frames']/24,3),'action':lookup['action'],
                                    'visible':appearance['visible'][:180]}
    outline=[{'summary':item['summary'],'missing_or_present_facts':[
        str(event.get('beat',''))[:120] for event in item.get('events',[])]}
             for item in plan['film']['coverage']]
    reserved={cue['shot_id'] for cue in plan['film']['narration']['cues']}
    summary=[{**{key:item[key] for key in ('unit','beat','ready','line','seconds') if key in item},
        **({'max_units':max(1,int(4.1*(history[item['unit']]['frames']/24-.75)))}
           if item['ready'] and not item['line'] and item['unit'] not in reserved else {})} for item in catalog]
    old_draft=inherited.with_name('draft-cut.json')
    if previous and old_draft.is_file():
        answer=json.loads(old_draft.read_text())
    else:
        answer=generate_json(
            '担任当前单故事的剪辑导演。基于实际可用素材给出完整的紧凑长版，正文实际长度至少300秒。'
            '保留足够动作和反应。镜序默认原时间线顺序。只保留 ready:true 镜头，不得重复，不以试片或空画凑时长。'
            '不要凭缺失镜头假装观众看到了行为。若关键动作在不可用镜头，只根据原著事件用叙述者简短说明曾发生的事，'
            '最多写两条短过场。优先接可用片段之间最大的剧情跳跃，例如努力脱身之后越过若干未拍动作直接醒来。'
            '少解释已能看懂的镜头。每条最多按对应窗 max_units 写字。'
            '放在真实没对白的镜头，并让下一镜提供结果。不要顶掉已有对白或已录旁白。'
            '编出简明、有因果的段落说明和片名。默认采用所有经验证镜头，可给受影响的删镜列表。'
            'alternates 是本书原生实拍，visible 是独立看实片写下的实证。若其现有动作能交代当前缺口，'
            '可把它接在实际已有的一镜之后；说明前后动作及视线如何承接。确认角色、道具、画风和叙事均吻合。'
            'use_alternates 的每项包含 take、after（有效镜号）和 reason。不适合则留空。'
            '返回 {"title":"中文标题","hook":"最后可见的完整故事","omit":["真正重复的镜号"],'
            '"scene_purposes":["第一场实际剧情","第二场实际剧情"],"use_alternates":[],'
            '"bridges":[{"unit":"无白且未录旁白的真实镜号","text":"第一人称有原著依据的短旁白","reason":"解释的实际缺口"}]}。'
             +agent.json_text({'title':spec['title'],'story':outline,'shots':summary,
                            'recorded_narration_ids':[cue['shot_id'] for cue in plan['film']['narration']['cues']],
                            'available_seconds':round(measured/24,3),'alternates':alt_evidence}),1800,
            routing={'stage':'实际成片缩剪','evidence':{'production':parent['id'],'usable_frames':measured}})
    write_receipt(out/'draft-cut.json',answer)
    drops=answer.get('omit',[])
    purposes=[scene.get('coverage_note') or scene.get('title','') for scene in plan['scenes']]
    chosen=answer.get('use_alternates',[])
    if (not isinstance(drops,list) or any(not isinstance(key,str) or key not in shots for key in drops)
            or not isinstance(chosen,list) or not isinstance(purposes,list) or len(purposes)!=len(plan['scenes'])
            or any(not isinstance(p,str) or not p.strip() for p in purposes)
            or any(not isinstance(answer.get(key),str) or not answer[key].strip() for key in ('title','hook'))):
        raise ValueError('Agent 的缩剪决定没有有效引用当前可用素材。')
    selected={key:ident for key,ident in renders.items() if key not in drops}
    revised=edit_omissions(plan,set(shots)-selected.keys())
    insertions={}
    for choice in chosen:
        if (not isinstance(choice,dict) or not all(isinstance(choice.get(key),str) and choice[key].strip()
                for key in ('after','take','reason')) or choice['after'] not in selected
                or choice['take'] not in alt_evidence or choice['take'] in selected.values()
                or choice['after'] in insertions):
            raise ValueError('替补回片需绑定唯一已拍动作和真实相邻镜头。')
        capture=alternate[choice['take']]
        evidence=capture['contract']
        ident='archive-'+choice['take'][:14]
        anchor=shots[choice['after']]
        new={**anchor,'id':ident,'beat':choice['reason'],'screen_action':evidence['action'],
             'first_frame':evidence['opening'],'last_frame':evidence['outcome'],'camera':evidence['camera'],
             'sound':evidence.get('soundscape',''),'dialogue':'','dialogue_speaker':'','dialogue_source':'',
             'clip_seconds':capture['frames']/24,'reference_ids':[],'location_handoff':'same event'}
        new.pop('direction',None)
        # Archive clip's actual picture and native sound are retained as recorded.
        insertions[choice['after']]=ident
        shots[ident]=new
        selected[ident]=choice['take']
        history[ident]={'take':choice['take'],'frames':capture['frames'],'sha256':capture['sha256']}
    if sum(history[key]['frames'] for key in selected)<300*24:
        raise Pending({'stage':'审过的实拍尚不足五分钟，等下一条关键镜头','available_seconds':round(measured/24,3)})

    original_cues=revised['film']['narration']['cues']
    revised['film']['narration']['cues']=cues=[cue for cue in original_cues if cue['shot_id'] in selected]
    recorded={cue['shot_id'] for cue in cues}
    windows={key:max(1,int(4.1*(history[key]['frames']/24-.75))) for key in selected
             if key not in recorded and not shots[key]['dialogue'] and key not in insertions.values()}
    gaps=[]
    previous_shot=None
    missing=[]
    for ident,shot in shots.items():
        if ident in insertions.values():
            continue
        if ident not in selected:
            if previous_shot:
                missing.append({'unit':ident,'action':shot['beat']})
            continue
        if previous_shot and missing:
            gaps.append({'previous':previous_shot,'next':ident,'missing':missing})
        previous_shot=ident
        missing=[]
    bridges=[]
    if windows and gaps:
        gap=max(gaps,key=lambda item:len(item['missing']))
        sequence=list(shots)
        lo,hi=sequence.index(gap['previous']),sequence.index(gap['next'])
        around=sequence[max(0,lo-3):hi+4]
        choices={key:{'max_units':windows[key],'beat':shots[key]['beat']} for key in around if key in windows}
        if choices:
            bridge=generate_json(
                '剪辑已锁。只修这个真实跳剪，让观众知道两个画面之间发生了什么。'
                'phase_gap 是本书台本里无法入剪的连续行动。选择并只说能接回下一镜的一项事实。'
                'strict 小于候选镜的 max_units，写超短自然中文，建议12至16个字。'
                '保持素材中已有角色和时序。返回 {"unit":"候选镜号","text":"一句旁白","reason":"因果目的"}。'
                +agent.json_text({'phase_gap':gap,'from':shots[gap['previous']]['beat'],
                    'to':shots[gap['next']]['beat'],'candidates':choices}),800,
                routing={'stage':'过场缺口的原著白话和实测声窗'})
            bridges=[bridge]
    validated=[]
    for bridge in bridges:
        if not isinstance(bridge,dict):
            raise ValueError('过场旁白缺少制作字段。')
        attempted=bridge
        for index in range(2):
            k,text,why=(attempted.get(field) for field in ('unit','text','reason'))
            if (isinstance(k,str) and k in windows and isinstance(text,str) and text.strip()
                    and speech_units(text)<=windows[k] and isinstance(why,str) and why.strip()):
                break
            if index:
                raise ValueError('Agent 缩句后仍未找到能录制的真实旁白窗口。')
            nearby={key:{'max_units':budget,'beat':shots[key]['beat']} for key,budget in windows.items()}
            choices={k:nearby[k]} if isinstance(k,str) and k in nearby else nearby
            attempted=generate_json(
                '修复这一条过场旁白。只修声窗或缩句，不改剪辑、说话人及关键因果。'
                '选给定的真实 unit，严格写在它的 max_units 内，最多十七字更稳。'
                '只返回 {"unit":"镜号","text":"可录白话","reason":"原目的"}。'
                +agent.json_text({'draft':bridge,'window_options':choices}),750,
                routing={'stage':'定点修复过场旁白字数与声窗'})
        cues.append({'shot_id':k,'start':.25,'end':round(history[k]['frames']/24-.45,3),
                     'text':text.strip(),'delivery':'短句连贯，平静而切近的第一人称回忆。','sound_bridge':why})
        validated.append({'unit':k,'text':text.strip(),'reason':why})
        windows.pop(k)
    answer['bridges']=validated
    answer['scene_purposes']=purposes
    sequence={key:i for i,key in enumerate(shots)}
    cues.sort(key=lambda cue: sequence[cue['shot_id']])
    for scene,purpose in zip(revised['scenes'],purposes,strict=True):
        scene['coverage_note']=purpose
        ordered=[]
        inserted=[]
        for shot in scene['shots']:
            ordered.append(shots[shot['id']])
            if identifier:=insertions.get(shot['id']):
                inserted.append(len(ordered))
                ordered.append(shots[identifier])
        for cue in scene.get('music',[]):
            for name in ('first','last','accent_shot'):
                if name in cue:
                    for at in inserted:
                        if cue[name]>at:
                            cue[name]+=1
        scene['shots']=ordered
        if 'sound_effects' in scene:
            scene['sound_effects']=[item for item in scene['sound_effects'] if item['shot_id'] in selected]
    reused_voice={}
    if (voice:=state.get('narration_job')) and (spoken:=job(db,voice))['state']=='completed':
        receipt=json.loads(verified(agent,result(spoken)).read_text())
        for cue in cues:
            k=cue['shot_id']
            if k in receipt.get('recordings',{}) and any(
                line['shot_id']==k and line['text']==cue['text'] for line in receipt['cues']):
                item=receipt['recordings'][k]
                reused_voice[k]=str(verified(agent,item,'path','sha256'))
    revised['film']['hook']=answer['hook']
    destination=out/'delivery-story-plan.json'
    write_receipt(destination,revised)
    proof=out/'delivery-cut.json'
    write_receipt(proof,{'decision':answer,'source_plan_sha256':source['artifact_sha256'],
                        'selected':selected,'available_frames':sum(history[key]['frames'] for key in selected)})
    production=enqueue(agent,db,row['project'],'film-project',
        {'title':answer['title'],'format':'story','plan_file':str(destination),'reuse':selected,
         'narration':reused_voice,'publish':False})
    return {'artifact':str(proof),'artifact_sha256':fingerprint(proof),'production':production}
