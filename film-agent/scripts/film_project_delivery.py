"""Mix, check and publish the exact version produced by the film supervisor."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path

from film_edges import write_receipt
from film_job_debug import run_command
from film_brand_package import masters
from media_segments import fingerprint, last_video_frame_boundary
from publish_film_screening import STORY_REVIEWS, promote
from film_project import (ACTIVE, STOPPED, defer, enqueue, explain, job, report,
                          result, stop, verified)

CUT_TYPES = {'feature':'full-book','story':'story','trailer':'trailer','scene':'scene'}


def narration_sources(agent, spec, plan, out):
    cues = plan['film']['narration']['cues']
    if not cues:
        return {}
    sources = {key:agent.personal_file(path) for key,path in spec.get('narration',{}).items()}
    pending = [cue for cue in cues if cue['shot_id'] not in sources]
    if pending:
        command = agent.WORKSPACE/'audio_drama/.venv/bin/python'
        tool = agent.ROOT/'code/scripts/dsw_film_narration.py'
        target = out/'voice'
        target.mkdir(exist_ok=True,mode=0o700)
        manifest = out/'narration-input.json'
        write_receipt(manifest, {'direction':plan['film']['narration']['voice'],
                     'cues':[{**cue,'id':cue['shot_id']} for cue in pending]})
        run_command([str(command),str(tool),str(manifest),'--output',str(target)],check=True,
                       capture_output=True,timeout=2400)
        sources.update({cue['shot_id']:agent.personal_file(target/(cue['shot_id']+'.wav'))
                        for cue in pending})
    return sources


def fit_recorded_pace(agent, path, length, limit, text, destination):
    from film_speech import speech_units

    if length<=limit:
        return path,length
    target=limit-.025
    ratio=length/target
    if ratio>1.18 or speech_units(text)/target>4.6:
        return path,length
    run_command(['ffmpeg','-v','error','-nostdin','-y','-i',str(path),'-vn','-af',f'atempo={ratio:.6f}',
                 '-c:a','pcm_s16le',str(destination)],check=True,capture_output=True,timeout=30)
    fitted=float(agent.probe(destination)['format']['duration'])
    return (destination,fitted) if fitted<=limit else (path,length)


def prepare_narration(agent, inputs, out):
    """Record and fit the approved lines while the H3 queue is still filming."""
    from local_story_gateway import generate_json
    from film_speech import speech_units
    from film_recovery_actions import feedback

    request=agent.personal_file(inputs['request'])
    if fingerprint(request)!=inputs['request_sha256']:
        raise ValueError('旁白录制请求的版本已变化。')
    data=json.loads(request.read_text())
    previous = feedback(agent, inputs, inputs['request_sha256'])
    cues=deepcopy(data['narration']['cues'])
    plan={'film':{'narration':{**data['narration'],'cues':cues}}}
    spec=data['spec']
    if directory:=inputs.get('prior_recording_directory'):
        original=agent.personal_file(Path(directory)/'narration-input.json')
        prior=json.loads(original.read_text())
        if prior['direction']!=data['narration']['voice']:
            raise ValueError('只能复用同一选角、同一台本的旁白录音。')
        written={cue['id']:cue for cue in prior['cues']}
        reusable=dict(spec.get('narration',{}))
        for cue in cues:
            name=cue['shot_id']
            file=original.parent/'voice'/f'{name}.wav'
            if (name not in reusable and file.is_file()
                    and all(cue.get(key)==written.get(name,{}).get(key) for key in ('text','delivery'))):
                reusable[name]=str(agent.personal_file(file))
        spec={**spec,'narration':reusable}
    if previous and previous.get('accepted'):
        reusable=dict(spec.get('narration',{}))
        for cue in cues:
            if entry:=previous['accepted'].get(cue['shot_id']):
                path=verified(agent,entry['recording'],key='path',digest='sha256')
                cue.update(entry['cue'])
                reusable[cue['shot_id']]=str(path)
        spec={**spec,'narration':reusable}
    sources=narration_sources(agent,spec,plan,out)
    overlong=[]
    recordings={}
    for cue in cues:
        name=cue['shot_id']
        path=sources[name]
        length=float(agent.probe(path)['format']['duration'])
        limit=data['windows'][name]
        path,length=fit_recorded_pace(agent,path,length,limit,cue['text'],out/f'{name}-spoken-pace.wav')
        if length>limit:
            overlong.append((cue,length,limit))
        elif cue['start']+length>cue['end']:
            cue['start']=round(min(cue['start'],max(0,limit-length-.04)),3)
            cue['end']=limit
        recordings[name]={'path':str(path),'sha256':fingerprint(path),'duration':length,
                          'original_sha256':fingerprint(sources[name]),'paced':path!=sources[name]}
    if overlong:
        agent.configure_text()
        alternatives={}
        accepted={}
        measured = {cue['shot_id']:{'original':cue['text'], 'recorded_seconds':round(length,3),
                                    'available_seconds':limit, 'alternatives':[]}
                    for cue,length,limit in overlong}

        def save_failure(shots):
            issue = {'shots':{ident:measured[ident] for ident in sorted(shots)},
                     'accepted':{ident:{'cue':accepted[ident], 'recording':recordings[ident]}
                                 for ident in accepted}}
            signature = {ident: {'original':detail['original'], 'available_seconds':detail['available_seconds'],
                                  'attempted_lines':sorted(item['text'] for item in detail['alternatives'])}
                         for ident,detail in issue['shots'].items()}
            key = sha256(agent.json_text(signature).encode()).hexdigest()
            write_receipt(out/'narration-repair-evidence.json',
                          {'input_sha256':inputs['request_sha256'], 'case_sha256':key, **issue})

        for cue,length,limit in overlong:
            original_units=speech_units(cue['text'])
            target=max(1,int(original_units*limit/length*.88))
            context={'original':cue['text'],'recorded_seconds':length,'available_seconds':limit,
                     'target_units':target}
            if previous and cue['shot_id'] in previous['shots']:
                context['failed_actual_cuts']=previous['shots'][cue['shot_id']]
            answer=generate_json('为同一句长旁白设计两种明显更精练的读法，保持原句的角色、主体、否定、'
                '可能性和观众需要理解的事实。删修饰和重复句式。每项尽量贴近 target_units，最短的一项先写。'
                '若提供上次失败的实录，避开已测量仍超时的句子，并据其时长重新估算。'
                '返回 {"alternatives":[{"text":"可直接录制的白话","preserves":"保住的核心事实"}]}。'
                +agent.json_text(context),650)
            proposals=answer.get('alternatives')
            candidates=[]
            if isinstance(proposals,list):
                seen=set()
                for proposal in proposals:
                    if not isinstance(proposal,dict):
                        continue
                    words=proposal.get('text')
                    preserves=proposal.get('preserves')
                    if (isinstance(words,str) and isinstance(preserves,str) and preserves.strip()
                            and 0<speech_units(words)<original_units and words.strip() not in seen):
                        seen.add(words.strip())
                        candidates.append({**cue,'text':words.strip(),'start':0,'end':limit})
            if not candidates:
                save_failure([cue['shot_id']])
                raise ValueError(f"{cue['shot_id']} 的旁白修订未提供保留原意的可录方案。")
            # Unit counts are an estimate. The original slot and real audio decide acceptance.
            candidates.sort(key=lambda item:speech_units(item['text']))
            alternatives[cue['shot_id']]=candidates[:2]
        for index in range(2):
            pending=[choices[index] for name,choices in alternatives.items()
                     if name not in accepted and index<len(choices)]
            if not pending:
                break
            revised=out/f'shortened-{index+1}'
            revised.mkdir(exist_ok=True,mode=0o700)
            actual=narration_sources(agent,{}, {'film':{'narration':{**data['narration'],'cues':pending}}},revised)
            for cue in pending:
                name=cue['shot_id']
                path=actual[name]
                length=float(agent.probe(path)['format']['duration'])
                path,length=fit_recorded_pace(agent,path,length,cue['end'],cue['text'],revised/f'{name}-spoken-pace.wav')
                measured[name]['alternatives'].append({'text':cue['text'],'recorded_seconds':round(length,3)})
                if length<=cue['end']:
                    accepted[name]=cue
                    recordings[name]={'path':str(path),'sha256':fingerprint(path),'duration':length,
                                      'original_sha256':fingerprint(sources[name]),'method':'recorded-alternative'}
        missing=alternatives.keys()-accepted.keys()
        if missing:
            save_failure(missing)
            raise ValueError(f'以下旁白的实录备选仍需新的录音窗口：{sorted(missing)}。')
        cues=[accepted.get(cue['shot_id'],cue) for cue in cues]
    receipt=out/'narration-ready.json'
    write_receipt(receipt,{'request_sha256':inputs['request_sha256'],'cues':cues,'recordings':recordings})
    return {'artifact':str(receipt),'artifact_sha256':fingerprint(receipt),'cues':len(cues)}


def sound_sources(agent,spec,plan,out):
    sources={}
    missing=[]
    for scene in plan['scenes']:
        for cue in scene.get('sound_effects',[]):
            key=(cue['source'],cue['duration'])
            if key in sources:
                continue
            if name:=spec.get('effects',{}).get(cue['source']):
                sources[key]=agent.personal_file(name)
            elif asset:=cue.get('asset'):
                from film_shared_foley import PREFIX, materialize
                from render_film_foley import materialize_stem

                if asset.startswith(PREFIX):
                    sources[key]=materialize(asset,cue['duration'],cue['source'],out)
                else:
                    sources[key]=materialize_stem(asset,cue['duration'],cue['source'],out)
            else:
                missing.append(key)
    if missing:
        from local_story_gateway import dsw_local
        if dsw_local():
            raise ValueError('本地成片需要显式提供拟音素材或程序声源规格：'+', '.join(sorted({s for s,_ in missing})))
        from dotenv import dotenv_values
        from hashlib import sha256
        from remote_media import generate_sound
        config=Path.home()/'.config/nest-labyrinth/film-foley.env'
        if not config.is_file() or config.stat().st_mode & 0o077:
            raise ValueError('缺少计划内拟音的真实素材或个人拟音服务配置：'+', '.join(sorted({s for s,_ in missing})))
        keys=dotenv_values(config)
        for source,duration in dict.fromkeys(missing):
            prompt=f'Clean isolated diegetic sound: {source}. About {duration} seconds. No speech or music.'
            path=out/f'foley-{sha256(prompt.encode()).hexdigest()[:24]}.wav'
            if not path.is_file():
                partial=path.with_suffix('.part')
                try:
                    partial.write_bytes(generate_sound(prompt,key=keys['QWEN_API_KEY'],workspace=keys['QWEN_WORKSPACE_ID']))
                    run_command(['ffmpeg','-nostdin','-v','error','-xerror','-i',str(partial),
                                    '-map','0:a:0','-f','null','-'],check=True,capture_output=True,timeout=30)
                    partial.replace(path)
                finally:
                    partial.unlink(missing_ok=True)
            sources[source,duration]=path
    return sources


def edit_omissions(plan, omissions):
    if not omissions:
        return plan
    revised = deepcopy(plan)
    for scene in revised['scenes']:
        original = scene['shots']
        kept = [number for number, shot in enumerate(original, 1) if shot['id'] not in omissions]
        if len(kept) == len(original):
            continue
        if not kept:
            raise ValueError('剪辑省略会丢失整个场次。')
        score = []
        for cue in scene.get('music', []):
            retained = [index for index, number in enumerate(kept, 1)
                        if cue['first'] <= number <= cue['last']]
            if retained:
                amended = {**cue, 'first': retained[0], 'last': retained[-1]}
                if accent := cue.get('accent_shot'):
                    amended['accent_shot'] = min(retained, key=lambda i: abs(kept[i - 1] - accent))
                score.append(amended)
        scene['music'] = score
        scene['shots'] = [original[index - 1] for index in kept]
    return revised


def recover_optional_shots(agent, db, project, plan, spec, state, out):
    """Verify that existing footage carries a failed insert's facts before dropping it."""
    candidates = state.setdefault('omission_reviews', {})
    notes = state.setdefault('editorial_omissions', {})
    threshold = {'feature': 601, 'story': 300}.get(spec['format'], 0)
    headroom = sum(shot['clip_seconds'] for scene in plan['scenes'] for shot in scene['shots']) - threshold
    narration = {cue['shot_id'] for cue in plan['film']['narration']['cues']}
    witnesses = {entry['replaced_by'] for entry in notes.values()}
    active = False
    changed = False
    for scene in plan['scenes']:
        shots = scene['shots']
        protected = narration | {cue['shot_id'] for cue in scene.get('sound_effects', [])}
        for index, shot in enumerate(shots):
            ident = shot['id']
            failed = state['issues'].get(ident)
            missing_plates = [key for key in shot['reference_ids'] if 'reference/' + key in state['issues']]
            if ((not failed and (ident in state['renders'] or not missing_plates))
                    or ident in protected or ident in witnesses or ident in spec.get('reuse', {}) or shot['dialogue']
                    or shot['clip_seconds'] > headroom):
                continue
            events = set(shot.get('events_covered') or ([shot['event']] if 'event' in shot else []))
            if not events:
                continue
            neighbors = [item for item in shots[max(0, index - 1):index + 2]
                         if item['id'] != ident and item['id'] in state['renders']
                         and item['id'] not in state['issues']
                         and events <= set(item.get('events_covered') or ([item['event']] if 'event' in item else []))]
            # The review is scoped to an actual, already usable neighboring take.
            for other in neighbors:
                render = job(db, state['renders'][other['id']])
                if render['state'] != 'completed':
                    continue
                request = candidates.setdefault(ident, {})
                if render['id'] not in request:
                    path = verified(agent, result(render), digest='sha256')
                    frames = agent.frame_count(path)
                    if not 0 < frames <= 720:
                        continue
                    question = (
                        '这条实拍独立呈现以下关键行为和结果，让前后场面能理解吗？'
                        '只在实际能看到证据时判 supported。若删去另一条辅助镜仍会造成关键误读，判 contradicted。'
                        + ' 行为：' + shot['screen_action'] + ' 结果：' + shot['last_frame']
                    )[:500]
                    request[render['id']] = enqueue(agent, db, project, 'review-event',
                        {'source': str(path), 'frames': [0, frames], 'question': question}, [render['id']])
                    active = True
                    break
                checked = job(db, request[render['id']])
                if checked['state'] in ACTIVE:
                    active = True
                    break
                if checked['state'] != 'completed':
                    continue
                proof = json.loads(verified(agent, result(checked)).read_text())
                if proof['finding'] != 'supported' or proof['source_sha256'] != result(render)['sha256']:
                    continue
                notes[ident] = {'shot': ident, 'replaced_by': other['id'], 'review': checked['id'],
                                'media_sha256': proof['source_sha256'], 'evidence': proof['observations'],
                                'reason': failed or {'missing_references': missing_plates}}
                state.setdefault('quality_notes', {})['edit/' + ident] = notes[ident]
                witnesses.add(other['id'])
                state['issues'].pop(ident, None)
                state['renders'].pop(ident, None)
                state['speech'].pop(ident, None)
                headroom -= shot['clip_seconds']
                changed = True
                break
    if active or changed:
        defer(out, state, '正在复用已证明关键行动的镜头，继续剪接')


def start_narration(agent,db,project,spec,plan,shots,state,out):
    narration=plan['film'].get('narration')
    if not narration or not narration['cues']:
        return
    if ident:=state.get('narration_job'):
        previous=job(db,ident)
        if (previous['state']=='failed' and not state.get('narration_recorded_alternatives')
                and any(text in (previous['error'] or '') for text in
                        ('旁白缩句不符合实际录音时窗','缩句实录仍超出窗口'))):
            original=json.loads(previous['inputs'])
            origin=Path(original.get('prior_recording_directory') or agent.ROOT/'artifacts'/project/ident)
            if (origin/'narration-input.json').is_file():
                state['narration_job']=enqueue(agent,db,project,'film-narration',
                    {**original,'prior_recording_directory':str(origin),'repair_method':'recorded-alternatives'})
                state['narration_recorded_alternatives']={'from':ident,'to':state['narration_job']}
        return
    from rented_h3 import native_frames

    windows={}
    for cue in narration['cues']:
        duration=shots[cue['shot_id']]['clip_seconds']
        windows[cue['shot_id']]=round(min(duration,native_frames(duration)/24)-.5,6)
    request=out/'prepare-narration-input.json'
    write_receipt(request,{'narration':narration,'windows':windows,
                           'spec':{'narration':spec.get('narration',{})}})
    state['narration_job']=enqueue(agent,db,project,'film-narration',
                                  {'request':str(request),'request_sha256':fingerprint(request)})


def make_assembly(agent,db,project,spec,plan,out,state):
    spec={k:spec[k] for k in ('music_dir','effects','narration') if k in spec}
    if ident:=state.get('narration_job'):
        receipt=json.loads(verified(agent,result(job(db,ident))).read_text())
        plan=deepcopy(plan)
        from film_project import apply_runtime_extension
        plan['film']['narration']['cues']=receipt['cues']
        apply_runtime_extension(plan,{})
        spec['narration']={key:str(verified(agent,item,key='path',digest='sha256'))
                           for key,item in receipt['recordings'].items()}
    request=out/'assembly-input.json'
    write_receipt(request,{'spec':spec,'plan':plan,'renders':state['renders'],'speech':state['speech']})
    return enqueue(agent,db,project,'film-mix',
                   {'request':str(request),'request_sha256':fingerprint(request)},
                   [*state['renders'].values(),*state['speech'].values()])


def recover_mix(agent,db,project,failed,state):
    from film_cut_methods import rounded_dialogue_end
    from media_segments import rounded_last_frame

    history=state.setdefault('mix_recovery',[])
    if history and history[-1]['child']==failed['id']:
        history[-1]['returned']=explain(agent,failed)
    methods={'ValueError: 剪辑时间超出镜头范围。':'exact-video-end',
             'ValueError: 此剪切会截断已确认的原生对白。':'exact-dialogue-clock'}
    method=methods.get(failed['error'])
    if failed['state']!='failed' or not method or any(entry['method']==method for entry in history):
        return False
    inputs=json.loads(failed['inputs'])
    request=json.loads(verified(agent,inputs,'request','request_sha256').read_text())
    evidence=[]
    for shot,render_id in request['renders'].items():
        if method=='exact-dialogue-clock' and shot not in request['speech']:
            continue
        media=verified(agent,result(job(db,render_id)),digest='sha256')
        info=agent.probe(media)
        end=last_video_frame_boundary(info['streams'])
        duration=float(info['format']['duration'])
        if method=='exact-dialogue-clock':
            receipt=json.loads(verified(agent,result(job(db,request['speech'][shot]))).read_text())
            matched=any(rounded_dialogue_end(0,end,line['start_seconds'],line['end_seconds'],duration)
                        for line in receipt['lines'])
        else:
            matched=rounded_last_frame(info['streams'],duration,end)
        if matched:
            evidence.append({'shot':shot,'container_seconds':duration,'video_end':end,'render':render_id})
    if not evidence:
        return False
    child=enqueue(agent,db,project,'film-mix',{**inputs,'repair_basis':method,'previous_mix':failed['id']},
                  json.loads(failed['dependencies']))
    history.append({'method':method,'parent':failed['id'],'child':child,'evidence':evidence})
    state['assembly']=child
    state.pop('hold',None)
    return True


def mix(agent,db,inputs,out):
    from film_score import music_timeline, sound_timeline
    request=verified(agent,inputs,'request','request_sha256')
    data=json.loads(request.read_text())
    spec,plan=data['spec'],data['plan']
    shots=[shot for scene in plan['scenes'] for shot in scene['shots']]
    cuts,segments=[],[]
    for shot in shots:
        ident=shot['id']
        item=result(job(db,data['renders'][ident]))
        media=verified(agent,item,digest='sha256')
        streams=agent.probe(media)['streams']
        v=next(x for x in streams if x['codec_type']=='video')
        if (v['width'],v['height'],v['avg_frame_rate'])!=(1536,864,'24/1'):
            raise ValueError(f'{ident} 的回片须为 1536×864、24fps。')
        length=last_video_frame_boundary(streams)
        clip={'source':str(media),'cut':[0,length],'sha256':item['sha256'],
              'native_dialogue':bool(shot['dialogue']),'intent':shot['beat'],'shot_id':ident}
        if shot['dialogue']:
            receipt=result(job(db,data['speech'][ident]))
            path=verified(agent,receipt)
            clip['dialogue_receipt']=str(path)
        cuts.append((0,length))
        segments.append(clip)
    cues={c['shot_id']:c for c in plan['film']['narration']['cues']}
    narration=narration_sources(agent,spec,plan,out)
    for clip in segments:
        if cue:=cues.get(clip['shot_id']):
            voice=narration[clip['shot_id']]
            length=float(agent.probe(voice)['format']['duration'])
            if cue['start']+length>min(cue['end'],clip['cut'][1]):
                raise ValueError(f'{clip["shot_id"]} 的旁白不能在实际留白内自然念完。')
            clip['voiceover']={'source':str(voice),'delay_ms':round(cue['start']*1000),'duration':length}
    music_dir=Path(spec.get('music_dir',str(agent.ROOT/'inputs/film-music'))).resolve(strict=True)
    if not music_dir.is_relative_to(agent.WORKSPACE):
        raise ValueError('乐库须位于个人工作区。')
    music=music_timeline(plan['scenes'],shots,cuts,music_dir,trailer=plan['film']['kind']=='trailer')
    for path,_,_,_ in music:
        agent.personal_file(path)
    effects=sound_timeline(plan['scenes'],shots,cuts,sound_sources(agent,spec,plan,out))
    audio={'music':[{'source':str(path),'start':at,'duration':d,'source_in':start} for path,at,d,start in music],
           'effects':[{'source':str(path),'start':at,'duration':d,'cue':cue} for path,at,d,cue in effects]}
    r=agent.assemble({'segments':segments,'mix':audio},out)
    media=agent.personal_file(r['artifact'])
    run_command(['ffmpeg','-nostdin','-v','error','-xerror','-i',str(media),
                    '-map','0:v:0','-map','0:a:0','-f','null','-'],check=True,capture_output=True,timeout=480)
    credits=[]
    for path in sorted({Path(item[0]) for item in effects}):
        proof=path.with_suffix('.generation.json')
        if proof.is_file():
            record=json.loads(proof.read_text())
            if record.get('origin')=='audio_drama.sound_library' and record['sha256']==fingerprint(path):
                credits.append({key:record.get(key) for key in
                                ('source','source_url','license','license_url','attribution','recording_sha256')})
    return {**r,'artifact_sha256':fingerprint(media),'timeline_sha256':fingerprint(agent.personal_file(r['timeline'])),
            'sound_credits':credits}


def key_questions(agent,plan,timeline,cut_type,out):
    from local_story_gateway import generate_json
    obligations=list(STORY_REVIEWS.get(cut_type,('本场关键变化',)))
    scenes=plan['scenes']
    shots=lambda selected:[{'id':s['id'],'beat':s['beat'],'shows':s['screen_action'],
                            'end':s['last_frame'],'dialogue':s['dialogue']}
                           for scene in selected for s in scene['shots']]
    available={clip['shot_id'] for clip in timeline['segments']}
    scopes=[(role,role,scenes) for role in obligations]
    if cut_type=='full-book':
        scopes.extend((f'主线段落 {i}',scene['coverage_note'],[scene]) for i,scene in enumerate(scenes,1)
                       if len(scene['shots'])>0)
    agent.configure_text()
    if cut_type=='story':
        candidates=[x for x in shots(scenes) if x['id'] in available]
        query={'roles':obligations,'shots':candidates}
        instruction=(
            '为单故事的各项关键因果分别选一条真实入剪镜头。用 shots 内的 id 和 roles 内的原名。'
            '问观众能否从实际画面和声音理解对应事实，允许包含前后切点。'
            '避免把局部物件或地域细节当作剧情硬条件。'
            '输出 {"checks":[{"role":"原名","shot":"真实 id","question":"可据声画回答的问题"}]}。')
        for attempt in range(2):
            answer=generate_json(instruction+agent.json_text(query),2800,
                                 routing={'stage':'单故事关键因果抽检'})
            write_receipt(out/'review-selection.json',{'step':'select-causal-review','input':query,'actual':answer})
            rows=answer.get('checks')
            if isinstance(rows,list) and len(rows)==len(obligations) and all(
                    isinstance(item,dict) and isinstance(item.get('role'),str) and item['role'] in obligations
                    and isinstance(item.get('shot'),str) and item['shot'] in available
                    and isinstance(item.get('question'),str) and 0<len(item['question'].strip())<=500
                    for item in rows) and {item['role'] for item in rows}==set(obligations):
                by_role={item['role']:item for item in rows}
                return [by_role[role] for role in obligations]
            query={**query,'previous':answer,'validation_error':'每种角色恰好一个规范镜号和具体问题。'}
        raise ValueError('单故事关键因果审看未能对应当前实剪时间线。')
    checks=[]
    for role, intended, selected in scopes:
        candidates=shots(selected)
        allowed={s['id'] for s in candidates}&available
        query={'required_fact':intended,'shots':candidates}
        instruction=(
            '只为这一个叙事要求选一条需要核对的镜头。从 shots 逐字复制实际镜头 id，不要给中文标题。'
            '问题核对观众能否看懂关键因果。不要把可改编的局部物件、地点或动作细节当作必保事实，除非后文依赖它。'
            '只返回 JSON {"shot":"实际镜头编号","question":"看片问题"}。')
        previous=None
        for attempt in range(2):
            if attempt:
                query={**query,'invalid_response':previous,
                       'validation_error':'shot 必须是 shots 中原有 id；question 必须为非空、最多500字的字符串。'}
            answer=generate_json(instruction+agent.json_text(query),2600)
            write_receipt(out/'review-selection.json',{'step':'select-causal-review','expected':role,
                                                      'input':query,'actual':answer})
            if (isinstance(answer.get('shot'),str) and answer['shot'] in allowed
                    and isinstance(answer.get('question'),str) and 0<len(answer['question'].strip())<=500):
                checks.append({'role':role,'shot':answer['shot'],'question':answer['question']})
                break
            previous=answer
        else:
            raise ValueError(f'无法为「{role}」选出实际剪辑镜头，见 review-selection.json。')
    return checks


def second_look(agent,proof,original_frames):
    from local_story_gateway import generate_json
    agent.configure_text()
    answer=generate_json(
        '你已读过一段实剪的关键因果回执。仅在有明确疑点且缩小范围能看到之前没看到的新帧时，选直接相关的短区间。'
        '不能因为抽帧意见派拍。返回 {"frames":[开始帧,结束帧],"question":"精准疑点"}，或 {"frames":null}。'
        +agent.json_text({'proof':proof,'allowed_frames':original_frames})[:10000],2000)
    frames=answer.get('frames')
    question=answer.get('question')
    if (not isinstance(frames,list) or len(frames)!=2 or any(type(v) is not int for v in frames)
            or not original_frames[0]<=frames[0]<frames[1]<=original_frames[1]
            or frames==original_frames or not isinstance(question,str) or not 0<len(question.strip())<=500):
        return None
    proposed={frames[0]+round((frames[1]-frames[0]-1)*n/7) for n in range(8)}
    known=set(proof.get('sampled_source_frames',[]))
    return {'frames':frames,'question':question} if proposed-known else None


def adjacent_dialogue_evidence(plan,timeline,shot_id,question,clip_frames,known):
    """Review a picture cue together with a nearby actual line in the same scene."""
    scene=next(sc for sc in plan['scenes'] if any(s['id']==shot_id for s in sc['shots']))
    shots={s['id']:s for s in scene['shots']}
    segments=timeline['segments']
    index=next(i for i,clip in enumerate(segments) if clip['shot_id']==shot_id)
    target=segments[index]
    if target['native_dialogue']:
        return None
    for i in (index-1,index+1):
        if not 0<=i<len(segments):
            continue
        speaker=segments[i]
        if not speaker['native_dialogue'] or speaker['shot_id'] not in shots:
            continue
        start,stop=[round(speaker[key]*24) for key in ('timeline_in','timeline_out')]
        first=max(0,min(start,round(target['timeline_in']*24)))
        end=min(clip_frames,max(stop,round(target['timeline_out']*24)))
        if not first<=start<stop<=end or end-first>720:
            continue
        if any(old.get('frames')==[first,end] and old.get('audio') for old in known):
            continue
        return {'frames':[first,end],'dialogue':{'source_frames':[start,stop],
                   'text':shots[speaker['shot_id']]['dialogue']},
                'question':question+' 请用实际同期对白及其说完以后接上的画面判断。'
                   '区分片中真实可理解的结果、需要看见的关系，以及可以合理省略的过程。'}
    return None


def propose_editorial_reframe(agent,plan,check,proof):
    from local_story_gateway import generate_json

    scenes=plan['scenes']
    index=next(i for i,scene in enumerate(scenes) if any(s['id']==check['shot'] for s in scene['shots']))
    context={'review_role':check['role'],'film_purpose':plan['film'].get('hook'),
             'verified_cut_issue':proof,'old_check':check['question'],
             'acts':[{'part':i+1,'purpose':scene['coverage_note']} for i,scene in enumerate(scenes)],
             'local_action':[{key:s.get(key) for key in ('id','beat','screen_action','dialogue')}
                             for s in scenes[index]['shots']],
             'tradeoff':'Keep the edit if its available sound and picture tell a coherent story. A pickup needs additional production.'}
    agent.configure_text()
    answer=generate_json(
        '你是这版影片的改编导演，有权为了成片改写原书的局部处理。判断上一轮看片问题里缺失的细节，'
        '是否真被后面的决定、动作、反转或结局依赖。原书或分镜写过某个细节，不能单凭这一点判定它必保。'
        '观众能理解谁做了什么、局面如何改变，且前后因果完整时，可以让时间、地点、道具、动作或信息的呈现更适合现有成片。'
        '结合实现难度判断。已有画面和可核同期对白能让另一种合理改编成立时，优先选 adapt_cut。'
        '不能把原来的问题改成跟该段功能无关的轻松问题；给出原来为下文服务的作用、删改后要保住的具体事实。'
        '关键对白内容、声源、身份和需要看见的关键因果仍须审查。'
        '若必须靠它交代后文，选 keep 并写具体依赖和最小可执行下一步。'
        '返回 JSON {"decision":"adapt_cut 或 keep","reason":"为什么代价值得或不值得","dependency":"具体下文依赖或为什么没有",'
        '"retained_fact":"观众仍须从成片读到的因果","retired_detail":"撤掉哪个细节",'
        '"revised_aim":"实际放映和剪辑工程应采用的一句剧情说明","question":"新版本的独立看片问题"}。'
        +agent.json_text(context),3400)
    return index,answer


def recover_review_context(agent,plan,timeline,entry,revised,max_frames):
    from local_story_gateway import generate_json

    clips=timeline['segments']
    catch=next(i for i,x in enumerate(clips) if x['shot_id']==entry['shot'])
    beats={shot['id']:shot['beat'] for scene in plan['scenes'] for shot in scene['shots']}
    candidates={c['shot_id']:{'story_event':beats[c['shot_id']],
                'frames':[round(c['timeline_in']*24),round(c['timeline_out']*24)]}
                for c in clips[max(0,catch-4):catch+5] if c['shot_id'] in beats}
    agent.configure_text()
    answer=generate_json(
        '独立审片没有看到所需前因或后果。只选实际时间线候选镜号，补给它之前没看到的连续画面。'
        '若此前把先后动作误写成了直接导致，只查影片实际承诺的可见前因与后果。'
        '不许捏造未拍的事实，不需重新查其他段。最多选两个共同说明因果的镜头，'
        '返回 {"shots":["原镜号"],"question":"能被实际声画证明的确切问题"}。'
        +agent.json_text({'missing':revised.get('uncertain'),'next':revised.get('next'),
                'edited_aim':entry['decision']['revised_aim'],'last_range':revised.get('frames'),
                'candidates':candidates}),1150,
        routing={'stage':'对真实切点补取缺失的前因与后果'})
    use=answer.get('shots')
    question=answer.get('question')
    if (not isinstance(use,list) or not 1<=len(use)<=2
            or any(not isinstance(key,str) or key not in candidates for key in use)
            or not isinstance(question,str) or not 0<len(question.strip())<=480):
        return None
    first=max(0,min(candidates[key]['frames'][0] for key in use)-12)
    last=min(max_frames,max(candidates[key]['frames'][1] for key in use)+12)
    old=revised.get('frames') or []
    if last-first>720 or last<=first or (len(old)==2 and old[0]<=first<last<=old[1]):
        return None
    return {'frames':[first,last],'question':question}


def editorial_review(agent,db,project,plan,check,proof,prior,reviewed,media,digest,state,out,*,timeline=None):
    if (proof.get('source_sha256')!=digest or proof.get('finding') not in {'uncertain','contradicted'}
            or any('audio' in item and not item['audio']['exact'] for item in (prior,proof))):
        return None
    adaptations=state.setdefault('editorial_adaptations',{})
    role=check['role']
    entry=adaptations.get(role)
    if entry is None:
        index,answer=propose_editorial_reframe(agent,plan,check,proof)
        entry={'decision':answer,'scene':index,'shot':check['shot'],'before_question':check['question'],
               'source_sha256':digest,'before_review':reviewed['id'],'state':'needs_other_material'}
        adaptations[role]=entry
        fields=('reason','dependency','retained_fact','retired_detail','revised_aim','question')
        if (answer.get('decision')!='adapt_cut' or not all(isinstance(answer.get(key),str)
                and 0<len(answer[key].strip())<=500 for key in fields)
                or answer['question'].strip()==check['question'].strip()):
            return None
        request=json.loads(reviewed['inputs'])
        keep={k:request[k] for k in ('frames','dialogue') if k in request}
        entry['review']=enqueue(agent,db,project,'review-event',
                                {'source':str(media),**keep,'question':answer['question']})
        entry['state']='reviewing'
        defer(out,state,'正在复验 Agent 选定的改编剪法')
    if entry['source_sha256']!=digest or 'review' not in entry:
        return None
    tested=job(db,entry['review'])
    if tested['state'] in ACTIVE:
        defer(out,state,'正在复验 Agent 选定的改编剪法')
    if tested['state']=='completed':
        revised=json.loads(verified(agent,result(tested)).read_text())
        if (revised['source_sha256']==digest and revised['finding']=='supported'
                and ('audio' not in revised or revised['audio']['exact'])):
            entry['state']='accepted'
            return revised
        entry['outcome']=revised
        if (timeline is not None and 'additional_context' not in entry and revised['source_sha256']==digest
                and revised['finding']=='uncertain'):
            context=recover_review_context(agent,plan,timeline,entry,revised,agent.frame_count(media))
            entry['additional_context']=context
            if context:
                previous=entry['review']
                entry['review']=enqueue(agent,db,project,'review-event',{'source':str(media),**context})
                entry['initial_reframe_review']=previous
                entry['state']='reviewing'
                defer(out,state,'正在复验切点两侧缺失的实际叙事证据')
    else:
        entry['outcome']=explain(agent,tested)
    entry['state']='needs_other_material'
    return None


def revised_edition(plan,timeline,timeline_path,out,state):
    accepted=[entry for entry in state.get('editorial_adaptations',{}).values() if entry['state']=='accepted']
    if not accepted:
        return plan,timeline_path
    revised=deepcopy(plan)
    amended=deepcopy(timeline)
    clips={clip['shot_id']:clip for clip in amended['segments']}
    for entry in accepted:
        aim=entry['decision']['revised_aim']
        scene=revised['scenes'][entry['scene']]
        scene['coverage_note']=aim
        clips[entry['shot']]['intent']=aim
    if len(revised['scenes'])==1:
        revised['film']['hook']=revised['scenes'][0]['coverage_note']
    amended['editorial_adaptations']=accepted
    path=out/'adapted-timeline.json'
    write_receipt(path,amended)
    write_receipt(out/'adapted-story-plan.json',revised)
    return revised,path


def edition_plan(spec,plan,timeline,media,duration,slug,evidence,*,sound_credits=(),director_notes=()):
    digest=fingerprint(media)
    segments={clip['shot_id']:clip for clip in timeline['segments']}
    titles=[]
    script=[]
    origin=[{'id':'book','kind':'原著','use':'实际使用','name':spec['title'],'role':'剧情与人物。'},
            {'id':'h3','kind':'模型','use':'实际使用','name':'MiniMax H3','role':'本版画面与同期声。'}]
    screenplay=plan['film'].get('screenplay') or {}
    if screenplay.get('engine'):
        origin.append({'id':'screenplay','kind':'SceneWeave','use':'实际使用','name':screenplay['engine'],
                       'role':'依据原著编写场次、人物行动和对白。'})
    adaptations=timeline.get('editorial_adaptations',[])
    if adaptations:
        origin.append({'id':'adaptation','kind':'制作记录','use':'实际使用','name':'电影 Agent 的剪辑改编',
                       'role':'根据入剪镜头及同期声调整场次表达，并复审实际画面。'})
    cues={cue['shot_id']:cue for cue in plan['film'].get('narration',{}).get('cues',[])}
    mixing=timeline.get('mix',{})
    brand=timeline['brand']
    if abs(brand['frames']/brand['fps']-duration)>0.001:
        raise ValueError('放映时轴须与最终视频的逐帧验证长度一致。')
    origin.append({'id':'readify','kind':'制作记录','use':'实际使用','name':'Readify 翻页光迹',
                   'role':'沿用已确认的片头和片尾。'})
    def add_brand_scene(clip):
        label=clip['intent']
        info={'start':clip['timeline_in'],'end':clip['timeline_out'],'title':label}
        titles.append({**info,'aim':label,'craft':{'剪辑':'使用已确认的 Readify 影片母版。'},
                       'reviewed_caption':label})
        script.append({**info,'action':label,'sources':['readify'],'lines':[]})

    add_brand_scene(timeline['segments'][0])
    for index,scene in enumerate(plan['scenes']):
        first,last=(segments[scene['shots'][k]['id']] for k in (0,-1))
        start,end=first['timeline_in'],last['timeline_out']
        aim=scene['coverage_note']
        info={'start':start,'end':end,'title':scene['title']}
        craft={'AI制作':'MiniMax H3 回片入剪。'}
        eligible=[entry for entry in adaptations if entry['scene']==index]
        if eligible:
            craft['剪辑']='；'.join(entry['decision']['revised_aim'] for entry in eligible)[:450]
        elif len(scene['shots'])>1:
            craft['剪辑']=f'本段使用 {len(scene["shots"])} 条实际入剪镜头，按时间线相接。'
        lines=[]
        for shot in scene['shots']:
            clip=segments[shot['id']]
            if shot['dialogue'] and clip.get('dialogue_receipt'):
                speaker=shot.get('dialogue_speaker')
                lines.append({'start':clip['timeline_in'],'end':min(end,clip['timeline_out']),
                              'kind':'对白','text':shot['dialogue'],'evidence':'入剪镜头的原声转写',
                              **({'speaker':speaker} if speaker else {})})
            if shot['id'] in cues and (voice:=clip.get('voiceover')) and 'duration' in voice:
                onset=clip['timeline_in']+voice['delay_ms']/1000
                stop=min(end,onset+voice['duration'])
                if stop>onset:
                    lines.append({'start':onset,'end':stop,'kind':'旁白','text':cues[shot['id']]['text'],
                                  'evidence':'旁白轨道入点与实际录音长度'})
        music=any(item['start']<end and item['start']+item['duration']>start for item in mixing.get('music',[]))
        effects=any(item['start']<end and item['start']+item['duration']>start for item in mixing.get('effects',[]))
        tracks=[label for label,used in (('同期对白',any(line['kind']=='对白' for line in lines)),
                                         ('旁白',any(line['kind']=='旁白' for line in lines)),
                                         ('配乐',music),('后期拟音',effects)) if used]
        if tracks:
            craft['声音']='实际入剪的声部包括'+'、'.join(tracks)+'。'
        titles.append({**info,'aim':aim,'craft':craft})
        sources=['book','h3']+(['screenplay'] if screenplay.get('engine') else [])+(['adaptation'] if eligible else [])
        script.append({**info,'action':aim[:900],'sources':sources,'lines':sorted(lines,key=lambda line:line['start'])})
    add_brand_scene(timeline['segments'][-1])
    from film_director_notes import interleave
    titles,original_indices=interleave(titles,director_notes)
    evidence={role:{**row,'scene':original_indices[row['scene']+1]} for role,row in evidence.items()}
    return {'slug':slug,'title':spec['title'],'book':spec['title'],'edition':{'feature':'全书宣传片',
            'story':'单故事','trailer':'预告片','scene':'场景'}[spec['format']],
            'summary':plan['film']['hook'],'sha256':digest,'scenes':titles,
            'story_review':{'sha256':digest,'body_sha256':brand['body_sha256'],
                            'decision':'approved','blocking_issues':[],'evidence':evidence},
            'music_credits':plan['film'].get('music_credits',[]),'sound_credits':list(sound_credits),
            'script':{'sha256':digest,'edition':'实剪台本','note':'按最终剪辑工程整理。对白时码使用已核原声所在的镜头区间。',
                      'sources':origin,'scenes':script}}


def schedule_director_trials(agent,db,project,mix_id,plan,timeline,state):
    planned={shot['id']:shot['direction']['cut_trial'] for scene in plan['scenes']
             for shot in scene['shots'] if shot.get('direction',{}).get('cut_trial')}
    if not planned:
        return
    tasks=state.setdefault('cut_trials',{})
    for clip in timeline['segments'][1:]:
        shot=clip['shot_id']
        if shot not in planned or shot in tasks:
            continue
        frame=round(clip['timeline_in']*24)
        try:
            tasks[shot]=enqueue(agent,db,project,'direct-cut',{'mix_id':mix_id,
                'cut_frame':frame,'objective':planned[shot]})
        except ValueError as exc:
            tasks[shot]={'state':'input-invalid','mix_id':mix_id,'cut_frame':frame,'error':str(exc)}


def deliver(agent,db,project,ident,spec,plan,assembly,out,state):
    assembled=result(assembly)
    media=verified(agent,assembled)
    timeline_path=verified(agent,assembled,'timeline','timeline_sha256')
    timeline=json.loads(timeline_path.read_text())
    duration=float(agent.probe(media)['format']['duration'])
    cut_type=CUT_TYPES[spec['format']]
    if (spec['format']=='feature' and duration<=600) or (spec['format']=='story' and duration<300):
        stop(out,state,'实际剪辑时长未达要求',{'actual':duration,'min_seconds':600 if spec['format']=='feature' else 300,
                                                    'media':str(media),'sha256':assembled['artifact_sha256']})
    schedule_director_trials(agent,db,project,assembly['id'],plan,timeline,state)
    if 'checks' not in state:
        state['checks']=key_questions(agent,plan,timeline,cut_type,out)
    by_id={c['shot_id']:(i,c) for i,c in enumerate(timeline['segments'])}
    checks=state.setdefault('review_jobs',{})
    digest=assembled['artifact_sha256']
    for check in state['checks']:
        role=check['role']
        if role in checks:
            continue
        index,clip=by_id[check['shot']]
        start=max(0,round(clip['timeline_in']*24)-36)
        stop_at=min(agent.frame_count(media),round(clip['timeline_out']*24)+36)
        request={'source':str(media),'frames':[start,stop_at],'question':check['question']}
        if clip['native_dialogue']:
            expected=next(s['dialogue'] for scene in plan['scenes'] for s in scene['shots'] if s['id']==clip['shot_id'])
            request['dialogue']={'source_frames':[round(clip['timeline_in']*24),round(clip['timeline_out']*24)],
                                 'text':expected}
        checks[role]=enqueue(agent,db,project,'review-event',request)
    followups=state.setdefault('review_followups',{})
    paired=state.setdefault('review_paired_evidence',{})
    additional=[x for x in [*followups.values(),*paired.values()] if isinstance(x,str)]
    if any(job(db,k)['state'] in ACTIVE for k in [*checks.values(),*additional]):
        defer(out,state,'正在核对正片关键因果')
    issues={}
    evidence={}
    scene_by_shot={s['id']:i for i,scene in enumerate(plan['scenes']) for s in scene['shots']}
    for check in state['checks']:
        role=check['role']
        reviewed=job(db,checks[role])
        if reviewed['state']!='completed':
            issues[role]=explain(agent,reviewed)
            continue
        proof=json.loads(verified(agent,result(reviewed)).read_text())
        source_inputs=json.loads(reviewed['inputs'])
        if (proof['finding']=='uncertain' and proof['source_sha256']==digest and role not in followups):
            request=second_look(agent,proof,source_inputs['frames'])
            followups[role]=(enqueue(agent,db,project,'review-event',{'source':str(media),**request}) if request else None)
            if request:
                defer(out,state,'正在提取疑点的实际连续音画')
        prior=proof
        final_review=reviewed
        if child:=followups.get(role):
            revised=job(db,child)
            if revised['state']!='completed':
                issues[role]=explain(agent,revised)
                continue
            proof=json.loads(verified(agent,result(revised)).read_text())
            final_review=revised
        if proof['finding']=='uncertain' and proof['source_sha256']==digest and role not in paired:
            extra=adjacent_dialogue_evidence(plan,timeline,check['shot'],check['question'],
                                              agent.frame_count(media),[prior,proof])
            if extra and len(extra['question'])<=500:
                paired[role]=enqueue(agent,db,project,'review-event',{'source':str(media),**extra})
                defer(out,state,'正在合看切点上下的实拍动作与同期对白')
            paired[role]=None
        if identifier:=paired.get(role):
            together=job(db,identifier)
            if together['state']!='completed':
                issues[role]=explain(agent,together)
                continue
            proof=json.loads(verified(agent,result(together)).read_text())
            final_review=together
        if (proof['source_sha256']!=digest or proof['finding']!='supported'
                or any('audio' in reviewed and not reviewed['audio']['exact'] for reviewed in (prior,proof))):
            adapted=editorial_review(agent,db,project,plan,check,proof,prior,final_review,media,digest,state,out,timeline=timeline)
            if adapted is None:
                issues[role]={'actual':proof,'adaptation':state.get('editorial_adaptations',{}).get(role)}
                continue
            proof=adapted
        evidence[role]={'scene':scene_by_shot[check['shot']],
                        'visible_or_audible':'；'.join(p['visible'] for p in proof['observations'])}
    if issues:
        stop(out,state,'关键成片证据待核对',{'media':str(media),'sha256':digest,'issues':issues})
    plan,body_timeline=revised_edition(plan,timeline,timeline_path,out,state)
    from film_captions import caption_rows

    mix_request=json.loads(verified(agent,json.loads(assembly['inputs']),'request','request_sha256').read_text())
    rows=list(caption_rows(agent,{'timeline':timeline,'plan':mix_request['plan']}))
    if rows:
        body_with_captions=json.loads(body_timeline.read_text())
        body_with_captions['viewer_captions']=rows
        body_timeline=out/'body-timeline-with-captions.json'
        write_receipt(body_timeline,body_with_captions)
    if 'packaged' not in state:
        state['packaged']=enqueue(agent,db,project,'film-package',{
            'media':str(media),'media_sha256':digest,'timeline':str(body_timeline),
            'timeline_sha256':fingerprint(body_timeline),'brand':masters(agent.WORKSPACE)}, [assembly['id']])
    packaged=job(db,state['packaged'])
    if packaged['state'] in ACTIVE:
        defer(out,state,'正在添加 Readify 片头片尾并逐帧核对成片')
    if packaged['state']!='completed':
        stop(out,state,'Readify 成片封装未通过',explain(agent,packaged))
    package=result(packaged)
    media=verified(agent,package)
    timeline_path=verified(agent,package,'timeline','timeline_sha256')
    proof=verified(agent,package,'verification','verification_sha256')
    timeline=json.loads(timeline_path.read_text())
    verified_brand=json.loads(proof.read_text())
    if (timeline['brand']!=verified_brand or verified_brand['body_sha256']!=digest
            or verified_brand['film_sha256']!=package['artifact_sha256']
            or verified_brand['body_timeline_sha256']!=fingerprint(body_timeline)):
        raise ValueError('最终封装回执与已审正片、成片时轴或成片指纹不一致。')
    body_duration=duration
    duration,digest=package['duration'],package['artifact_sha256']
    if 'packaged_edit' not in state:
        state['packaged_edit']=enqueue(agent,db,project,'openfilm',{'timeline':str(timeline_path),
            'timeline_sha256':package['timeline_sha256'],'title':spec['title']}, [state['packaged']])
    edit=job(db,state['packaged_edit'])
    if edit['state'] in ACTIVE:
        defer(out,state,'正在输出最终成片的可编辑工程')
    if edit['state']!='completed':
        stop(out,state,'最终成片工程未能导出',explain(agent,edit))
    archive=verified(agent,result(edit),digest='sha256')
    for filename,src in (('film.mp4',media),('openfilm.zip',archive)):
        link=out/filename
        if not link.exists():
            link.hardlink_to(src)
        if fingerprint(link)!=fingerprint(src):
            raise ValueError('已归档成片或工程与验收版本不同。')
    registered=agent.register_production_edition(db,project,ident,spec['format'],out/'film.mp4',
        timeline_path,out/'openfilm.zip')
    if spec.get('publish',True):
        slug=f'{project[:51]}-{ident[:16]}'
        folder=agent.ROOT/'studio-data/screenings'/slug
        folder.mkdir(parents=True,exist_ok=True)
        target=folder/'film.mp4'
        if not target.exists():
            target.hardlink_to(media)
        if fingerprint(target)!=digest:
            raise ValueError('待发布成片与审核版本不同。')
        edition=folder/'edition.json'
        if not edition.exists():
            from film_director_notes import collect
            notes=collect(agent,db,project,timeline)
            write_receipt(edition,edition_plan(spec,plan,timeline,media,duration,slug,evidence,
                                               sound_credits=assembled.get('sound_credits',[]),director_notes=notes))
        poster=folder/'poster.jpg'
        if not poster.is_file():
            staged=poster.with_name('poster.part.jpg')
            run_command(['ffmpeg','-nostdin','-v','error','-y','-ss',str(timeline['segments'][0]['timeline_out']+min(2,body_duration/3)),
                            '-i',str(media),'-frames:v','1','-threads','1',str(staged)],check=True,
                           capture_output=True,timeout=40)
            staged.replace(poster)
        if 'publish' not in state:
            state['publish']=enqueue(agent,db,project,'publish-screening',{'edition':str(edition)})
            defer(out,state,'正在生成放映页与导演字幕')
        release=job(db,state['publish'])
        if release['state'] in ACTIVE:
            defer(out,state,'正在生成放映页与导演字幕')
        if release['state']!='completed':
            stop(out,state,'放映资料未通过',explain(agent,release))
        promote(edition,project,cut_type,digest)
        state['screening']=slug
    state.pop('hold',None)
    quality_report = out/'quality-notes.json'
    clips_by_id = {clip['shot_id']: clip for clip in timeline['segments']}
    notes = []
    for entry in state.get('quality_notes', {}).values():
        clip = clips_by_id.get(entry.get('replaced_by', entry['shot']))
        if clip and clip['sha256'] == entry['media_sha256']:
            notes.append({**entry, 'interval_seconds': [clip['timeline_in'], clip['timeline_out']]})
    write_receipt(quality_report, {'film_sha256': digest, 'notes': notes})
    state['delivery']={'media':str(out/'film.mp4'),'media_sha256':digest,
                       'quality_report':str(quality_report),'quality_report_sha256':fingerprint(quality_report),
                       'edit_project':str(out/'openfilm.zip'),'edit_project_sha256':fingerprint(archive),
                       'duration':duration,'edition_id':registered['id'],'timeline':str(timeline_path),
                       'readify_package':str(proof),'readify_version':verified_brand['version']}
    if package.get('captions'):
        captions=verified(agent,package,'captions','captions_sha256')
        target=out/'captions.srt'
        if not target.is_file():
            target.hardlink_to(captions)
        if fingerprint(target)!=package['captions_sha256']:
            raise ValueError('正式字幕与影片时码版本不一致。')
        state['delivery'].update(captions=str(target),captions_sha256=package['captions_sha256'])
    return {**report(out,state,'交付完成'),**state['delivery'],
            **({'screening':state['screening']} if 'screening' in state else {})}
