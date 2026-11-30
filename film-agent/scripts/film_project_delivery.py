"""Mix, check and publish the exact version produced by the film supervisor."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path

from film_edges import write_receipt
from film_speech import speech_line_usable, speech_usable, spoken_dialogue
from film_job_debug import run_command
from film_brand_package import masters, picture_proof
from media_segments import fingerprint, last_video_frame_boundary
from publish_film_screening import promote
from film_project import (ACTIVE, STOPPED, defer, enqueue, explain, job, report,
                          result, stop, verified)

NARRATION_POLICY = 'approved-audiobook-reference/v1'


CUT_TYPES = {'feature':'full-book','story':'story','trailer':'trailer','scene':'scene'}


def recorded_narration_matches(path, text, voice):
    direct=path.parent/'voice-reference.json'
    if direct.is_file():
        data=json.loads(direct.read_text())
        entry=data.get('files',{}).get(path.name,{})
        if data.get('voice')==voice and entry.get('text')==text and entry.get('sha256')==fingerprint(path):
            return True
    for directory in (path.parent,path.parent.parent):
        proof=directory/'narration-ready.json'
        if not proof.is_file():
            continue
        data=json.loads(proof.read_text())
        if data.get('voice_reference')==voice and any(
            data['recordings'].get(cue['shot_id'],{}).get('sha256')==fingerprint(path)
            and data['recordings'][cue['shot_id']]['path']==str(path) and cue['text']==text
            for cue in data['cues']):
            return True
    return False


def narration_sources(agent, spec, plan, out):
    narration=plan['film']['narration']
    cues=narration['cues']
    if not cues:
        return {}
    voice=narration['voice_reference']
    sources={}
    for cue in cues:
        key=cue['shot_id']
        if path:=spec.get('narration',{}).get(key):
            path=agent.personal_file(path)
            if recorded_narration_matches(path,cue['text'],voice):
                sources[key]=path
    pending=[cue for cue in cues if cue['shot_id'] not in sources]
    if pending:
        import sys
        tool=agent.ROOT/'code/scripts/dsw_film_narration.py'
        target=out/'voice'
        target.mkdir(exist_ok=True,mode=0o700)
        manifest=out/'narration-input.json'
        write_receipt(manifest,{'voice_reference':voice,'rate':narration['voice_rate'],
                                'direction':narration['voice'],
                                'cues':[{**cue,'id':cue['shot_id']} for cue in pending]})
        run_command([sys.executable,str(tool),str(manifest),'--output',str(target)],
                    check=True,capture_output=True,timeout=2400)
        sources.update({cue['shot_id']:agent.personal_file(target/(cue['shot_id']+'.wav')) for cue in pending})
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
    write_receipt(receipt,{'request_sha256':inputs['request_sha256'],'cues':cues,'recordings':recordings,
                          'voice_reference':data['narration']['voice_reference'],
                          'voice_rate':data['narration']['voice_rate']})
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
        if json.loads(previous['inputs']).get('voice_policy') != NARRATION_POLICY:
            state['retired_narration_job']=state.pop('narration_job')
            state.pop('narration_recorded_alternatives',None)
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
        if previous['state']=='completed' and state.get('post_narration_routes'):
            add_post_narration(agent,db,project,narration,shots,state,out,previous)
        return
    from rented_h3 import native_frames

    windows={}
    for cue in narration['cues']:
        duration=shots[cue['shot_id']]['clip_seconds']
        windows[cue['shot_id']]=round(min(duration,native_frames(duration)/24)-.5,6)
    request=out/'prepare-narration-approved-reference.json'
    voice={'voice_reference':'RAW_R114_T4' if project=='the-three-body-problem' else 'RAW_R190_T1',
           'voice_rate':'+1%'}
    write_receipt(request,{'narration':{**narration,**voice},'windows':windows,
                           'spec':{'narration':spec.get('narration',{})}})
    state['narration_job']=enqueue(agent,db,project,'film-narration',
        {'request':str(request),'request_sha256':fingerprint(request),'voice_policy':NARRATION_POLICY})


def add_post_narration(agent,db,project,narration,shots,state,out,previous):
    """Extend the exact completed recording request and reuse its verified takes."""
    from rented_h3 import native_frames

    inputs=json.loads(previous['inputs'])
    prior=json.loads(verified(agent,inputs,'request','request_sha256').read_text())
    known={cue['shot_id']:cue for cue in prior['narration']['cues']}
    added=[cue for cue in narration['cues'] if cue['shot_id'] in state['post_narration_routes']
           and cue['shot_id'] not in known]
    if not added:
        return
    current={cue['shot_id']:cue for cue in narration['cues']}
    scripts=prior.get('retains',{}).get('cues',{})
    if any(ident not in current or current[ident]['text']!=scripts.get(ident,cue['text'])
           for ident,cue in known.items()):
        raise ValueError('旧旁白请求与当前台本不能逐条绑定。')
    completed=json.loads(verified(agent,result(previous)).read_text())
    recorded={cue['shot_id']:cue for cue in completed['cues']}
    windows=dict(prior['windows'])
    for cue in added:
        key=cue['shot_id']
        duration=shots[key]['clip_seconds']
        windows[key]=round(min(duration,native_frames(duration)/24)-.5,6)
    reuse={key:str(verified(agent,value,'path','sha256')) for key,value in completed['recordings'].items()}
    recording={**prior['narration'],'cues':[recorded.get(cue['shot_id'],cue) for cue in current.values()]}
    revised={'narration':recording,'windows':windows,
             'spec':{'narration':{**prior['spec'].get('narration',{}),**reuse}},
             'retains':{'job':previous['id'],'cues':{k:v['text'] for k,v in current.items()}}}
    tag=sha256(agent.json_text(revised).encode()).hexdigest()
    request=out/f'prepare-narration-{tag}.json'
    write_receipt(request,revised)
    state['narration_job']=enqueue(agent,db,project,'film-narration',
        {'request':str(request),'request_sha256':fingerprint(request),'voice_policy':NARRATION_POLICY},
        [previous['id']])


def make_assembly(agent,db,project,spec,plan,out,state):
    spec={k:spec[k] for k in ('music_dir','effects','narration','narration_bed') if k in spec}
    if ident:=state.get('narration_job'):
        receipt=json.loads(verified(agent,result(job(db,ident))).read_text())
        plan=deepcopy(plan)
        from film_project import apply_runtime_extension
        used={cue['shot_id'] for cue in plan['film']['narration']['cues']}
        plan['film']['narration'].update({key:receipt[key] for key in ('voice_reference','voice_rate')})
        plan['film']['narration']['cues']=[cue for cue in receipt['cues'] if cue['shot_id'] in used]
        apply_runtime_extension(plan,{})
        spec['narration']={key:str(verified(agent,item,key='path',digest='sha256'))
                           for key,item in receipt['recordings'].items() if key in used}
    request=out/('assembly-input-frame-clock.json' if state.get('dialogue_frame_readback')
                 else 'assembly-input.json')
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
    if failed['state']!='failed' or not method:
        return False
    inputs=json.loads(failed['inputs'])
    request=json.loads(verified(agent,inputs,'request','request_sha256').read_text())
    evidence=[]
    readback={}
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
            if (not matched and shot not in state.get('dialogue_frame_readback',{})
                    and any(line['end_seconds'] is not None
                            and line['start_seconds']<end<line['end_seconds']<=duration
                            for line in receipt['lines'])):
                cues=[{'text':line['expected'],'in':line['start_seconds'],'out':end}
                      for line in receipt['lines']]
                readback[shot]=enqueue(agent,db,project,'dialogue-evidence',
                    {'source':str(media),'source_sha256':fingerprint(media),'lines':cues},[render_id])
        else:
            matched=rounded_last_frame(info['streams'],duration,end)
        if matched:
            evidence.append({'shot':shot,'container_seconds':duration,'video_end':end,'render':render_id})
    if readback:
        state.setdefault('dialogue_frame_readback',{}).update(readback)
        state['speech'].update(readback)
        state.pop('assembly',None)
        state.pop('hold',None)
        return True
    if not evidence or any(entry['method']==method for entry in history):
        return False
    child=enqueue(agent,db,project,'film-mix',{**inputs,'repair_basis':method,'previous_mix':failed['id']},
                  json.loads(failed['dependencies']))
    history.append({'method':method,'parent':failed['id'],'child':child,'evidence':evidence})
    state['assembly']=child
    state.pop('hold',None)
    return True


def conform_frame_clock(agent, db, inputs, out):
    upstream=job(db,inputs['frame_clock_from'])
    if upstream['kind']!='film-mix' or upstream['state']!='completed':
        raise ValueError('帧时钟修订需要已完成的同一混音。')
    mixed=json.loads(upstream['inputs'])
    if any(inputs[key]!=mixed[key] for key in ('request','request_sha256')):
        raise ValueError('混音时钟修订必须使用同一剪辑工程。')
    data=result(upstream)
    media=verified(agent,data)
    timeline=json.loads(verified(agent,data,'timeline','timeline_sha256').read_text())
    frames=round(timeline['segments'][-1]['timeline_out']*24)
    picture=next(v for v in agent.probe(media)['streams'] if v['codec_type']=='video')
    if ((picture['width'],picture['height'],picture['r_frame_rate'])!=(1536,864,'24/1')
            or int(picture['nb_frames'])!=frames
            or abs(float(picture['duration'])*24-frames)>.5):
        raise ValueError('不能把缺帧或变帧率素材当作毫秒级时钟误差修复。')
    draft=out/'draft.mp4'
    pending=out/'draft.part.mp4'
    # Snap packet clocks on the frame grid without changing encoded pictures or samples.
    clock=('setts=pts=round((PTS-STARTPTS)*24*TB)/(24*TB):'
           'dts=round((DTS-STARTPTS)*24*TB)/(24*TB):duration=1/(24*TB)')
    run_command(['ffmpeg','-nostdin','-v','error','-xerror','-y','-i',str(media),
                 '-map','0:v:0','-map','0:a:0','-c','copy','-bsf:v',clock,
                 '-movflags','+faststart',str(pending)],check=True,capture_output=True,timeout=120)
    from media_harness_shared.media_io import encoded_stream_sha256
    original_streams=encoded_stream_sha256(media)
    if agent.frame_count(pending)!=frames or encoded_stream_sha256(pending)!=original_streams:
        raise ValueError('帧时钟修订改变了实际帧数或音画编码流。')
    pending.replace(draft)
    timeline.update(media=str(draft), frame_clock={'parent':upstream['id'],'frames':frames,
                                                  'fps':24,'encoded_stream_sha256':original_streams})
    path=out/'timeline.json'
    write_receipt(path,timeline)
    return {**data,'artifact':str(draft),'artifact_sha256':fingerprint(draft),
            'timeline':str(path),'timeline_sha256':fingerprint(path),
            'frame_clock_from':upstream['id']}


def mix(agent,db,project,inputs,out):
    from film_project import production_take
    from film_score import music_timeline, sound_timeline
    if 'frame_clock_from' in inputs:
        return conform_frame_clock(agent,db,inputs,out)
    request=verified(agent,inputs,'request','request_sha256')
    data=json.loads(request.read_text())
    spec,plan=data['spec'],data['plan']
    shots=[shot for scene in plan['scenes'] for shot in scene['shots']]
    scene_by_shot={shot['id']:index for index,scene in enumerate(plan['scenes']) for shot in scene['shots']}
    cuts,segments=[],[]
    for shot in shots:
        ident=shot['id']
        take=production_take(db,project,data['renders'][ident])
        item=result(take)
        media=verified(agent,item,digest='sha256')
        streams=agent.probe(media)['streams']
        v=next(x for x in streams if x['codec_type']=='video')
        if (v['width'],v['height'],v['avg_frame_rate'])!=(1536,864,'24/1'):
            raise ValueError(f'{ident} 的回片须为 1536×864、24fps。')
        length=last_video_frame_boundary(streams)
        room=shot.get('narration_space')
        if room is None:
            scene=plan['scenes'][scene_by_shot[ident]]
            setting=str(shot.get('location') or scene.get('location') or scene.get('title',''))
            room='room' if any(word in setting for word in ('室内','办公室','舱内','室里','厅堂')) else 'open'
        clip={'source':str(media),'cut':[0,length],'sha256':item['sha256'],
              'native_dialogue':bool(shot['dialogue']),'intent':shot['beat'],'shot_id':ident,
              'sound_scene':scene_by_shot[ident],'narration_space':room,'source_job':take['id'],
              'source_role':'source'}
        if shot['dialogue']:
            receipt=result(job(db,data['speech'][ident]))
            path=verified(agent,receipt)
            proof=json.loads(path.read_text())
            if not speech_usable(proof) or not all(speech_line_usable(line) and
                    line.get('sha256')==item['sha256'] and line.get('expected')==shot['dialogue']
                    for line in proof['lines']) or len(proof['lines'])!=1:
                raise ValueError(f'{ident} 的同期对白缺少当前底片的获准实录。')
            clip['dialogue_receipt']=str(path)
            clip['spoken_dialogue']=spoken_dialogue(proof['lines'][0])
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
    if file:=spec.get('narration_bed'):
        from film_sound_conform import prepare_bed
        prepare_bed(agent,segments,file,out)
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
    digest=fingerprint(media)
    from media_harness_shared.frames import decoded_frame_hashes

    picture=picture_proof(decoded_frame_hashes(media))
    if picture['frames']!=round(r['duration']*24):
        raise ValueError('混音产物的实际解码帧数与剪辑时间线不一致。')
    run_command(['ffmpeg','-nostdin','-v','error','-xerror','-i',str(media),
                    '-map','0:a:0','-vn','-f','null','-'],check=True,capture_output=True,timeout=480)
    if fingerprint(media)!=digest:
        raise ValueError('混音产物在核对音画期间发生变化。')
    credits=[]
    for path in sorted({Path(item[0]) for item in effects}):
        proof=path.with_suffix('.generation.json')
        if proof.is_file():
            record=json.loads(proof.read_text())
            if record.get('origin')=='audio_drama.sound_library' and record['sha256']==fingerprint(path):
                credits.append({key:record.get(key) for key in
                                ('source','source_url','license','license_url','attribution','recording_sha256')})
    return {**r,'artifact_sha256':digest,'timeline_sha256':fingerprint(agent.personal_file(r['timeline'])),
            'sound_credits':credits,'decoded_picture':picture}


def review_cut_context(plan,timeline,cut_type,review_direction):
    scenes=plan['scenes']
    coverage=plan['film'].get('coverage_edit')
    shots={shot['id']:shot for scene in scenes for shot in scene['shots']}
    clips=timeline['segments']
    actual=[]
    for index,clip in enumerate(clips):
        shot=shots[clip['shot_id']]
        actual.append({'id':shot['id'],'beat':shot['beat'],'shows':shot['screen_action'],
                       'end':shot['last_frame'],'dialogue':clip.get('spoken_dialogue',shot['dialogue']),
                       'previous':clips[index-1]['shot_id'] if index else None,
                       'next':clips[index+1]['shot_id'] if index+1<len(clips) else None,
                       'clip':{key:clip[key] for key in ('timeline_in','timeline_out','source_in','source_out','sha256',
                                                        'cut','native_dialogue') if key in clip}})
    return {'film_type':cut_type,'review_direction':review_direction,
            'required_cause_and_effect':coverage['sections'] if coverage else
                  [scene.get('coverage_note') or scene.get('title') for scene in scenes],
            'actual_edit':actual}


def key_questions(agent,query,out):
    from media_harness_shared.repair import case_digest
    from media_harness_shared.validate_output import OutputIssue, accept_output

    scope=case_digest('film-cut-causal-questions',query)
    receipt=out/'review-selection.json'
    saved=json.loads(receipt.read_text()) if receipt.is_file() else {}
    prior=saved.get('baseline',saved)
    prior_query=prior.get('query',{})
    actual={clip['id']:clip for clip in query['actual_edit']}
    targets=set(actual)
    retained=[]
    if ({k:v for k,v in prior_query.items() if k!='actual_edit'}==
            {k:v for k,v in query.items() if k!='actual_edit'}):
        old={clip['id']:clip for clip in prior_query['actual_edit']}
        targets={shot for shot,clip in actual.items() if old.get(shot)!=clip}
        retained=[row for row in prior['accepted']['checks'] if row['shot'] in actual.keys()-targets]
        # A removed shot can leave a causal question without evidence. Its surviving
        # neighbors are included above because their actual cut links changed.

    def validate(answer, *, allowed=actual, keep=()):
        rows=answer.get('checks') if isinstance(answer,dict) else None
        if (not isinstance(rows,list) or any(
                not isinstance(row,dict) or not isinstance(row.get('shot'),str) or row['shot'] not in allowed
                or not isinstance(row.get('question'),str) or not 0<len(row['question'].strip())<=500
                or not isinstance(row.get('role'),str) or not row['role'].strip() for row in rows)):
            raise OutputIssue('causal_checks','/checks','逐个关键疑问绑定唯一实际镜号',rows)
        combined=[*keep,*rows]
        if (not combined or len({row['role'] for row in combined})!=len(combined)
                or len({row['shot'] for row in combined})!=len(combined)):
            raise OutputIssue('causal_checks','/checks','保留原题并为实剪疑问分配不重复的主题和镜号',combined)
        return combined

    if saved.get('scope')==scope and saved.get('accepted'):
        return validate(saved['accepted'])
    if retained and not targets:
        write_receipt(receipt,{'scope':scope,'query':query,'accepted':{'checks':retained}})
        return retained

    from local_story_gateway import generate_json

    agent.configure_text()
    def request(previous):
        return generate_json(
            '为这次实剪选最少、能辨别主要因果是否成立的审看问题。'
            '重点看人物选择、后果和陌生观众容易误解的跳转。按实剪覆盖开场、主要选择、后果和结尾。'
            '同一切点的问题合写。美学手法只有造成实质误读时才提问。'
            '按 review_direction 调整该看什么和检查强度，维持关键因果、信息可理解和真实同期的验收。'
            '只从 candidate_shots 选补查镜号。retained 已覆盖的主题与镜号不重复；没有新增疑点可给空列表。'
            '输出 JSON {"checks":[{"role":"具体的观众疑问主题","shot":"实际镜号","question":"音画核对问题"}]}。'
            +agent.json_text({**query,'candidate_shots':[clip['id'] for clip in query['actual_edit']
                                                       if clip['id'] in targets],
                              'retained':retained,'previous':previous}),3500,routing={'stage':'正片关键因果抽查'})
    def record(failure):
        write_receipt(receipt,{'scope':scope,'failure':failure,'baseline':prior if prior.get('accepted') else {}})
    _,rows=accept_output('film-cut-causal-questions',request,
                         lambda value:validate(value,allowed=targets,keep=retained),record,
                         previous=saved.get('failure') if saved.get('scope')==scope else None)
    write_receipt(receipt,{'scope':scope,'query':query,'accepted':{'checks':rows}})
    return rows


def review_window_reuse(agent, row, request, media, digest, out):
    """Compare the original reviewed continuous event against the current master."""
    from tempfile import TemporaryDirectory
    from film_event_review import film_timeline_access, extract_continuous
    from media_harness_shared.media_io import source_signature

    previous=json.loads(row['inputs'])
    if any(previous.get(key)!=request.get(key) for key in ('frames','question','dialogue','recorded_line')):
        return None
    if row['state']!='completed':
        return None
    proof=json.loads(verified(agent,result(row)).read_text())
    if (proof.get('finding')!='supported' or ('audio' in proof and not speech_line_usable(proof['audio']))
            or proof.get('frames')!=request['frames'] or proof.get('question')!=request['question']
            or proof.get('source_sha256')!=previous['source_sha256']
            or proof.get('extractor_sha256')!=fingerprint(Path(film_timeline_access.__file__))
            or not proof.get('clip_sha256')):
        return None
    signature=source_signature(media)
    with TemporaryDirectory(dir=out) as temp:
        clip=Path(temp)/'event.mp4'
        extract_continuous(media,*request['frames'],clip)
        if source_signature(media)!=signature:
            raise ValueError('提取连续音画期间成片发生变化。')
        if fingerprint(clip)!=proof['clip_sha256']:
            return None
    return {'review_job':row['id'],'source_sha256':proof['source_sha256'],
            'current_sha256':digest,'clip_sha256':proof['clip_sha256']}


def second_look(agent,proof,original_frames,*,dialogue=None):
    from local_story_gateway import generate_json
    agent.configure_text()
    answer=generate_json(
        '你已读过一段实剪的关键因果回执。仅在有明确疑点且缩小范围能看到之前没看到的新帧时，选直接相关的短区间。'
        '不能因为抽帧意见派拍。返回 {"frames":[开始帧,结束帧],"question":"精准疑点"}，或 {"frames":null}。'
        '有已核源声且当前结果确实依赖成片里能否听清时，返回 {"hear":true,"question":"具体要核的混音问题"}。'
        +agent.json_text({'proof':proof,'allowed_frames':original_frames,'has_recorded_dialogue':bool(dialogue)})[:10000],2000)
    frames=answer.get('frames')
    question=answer.get('question')
    if (answer.get('hear') is True and dialogue and isinstance(question,str)
            and 0<len(question.strip())<=500):
        return {'frames':original_frames,'question':question,'dialogue':dialogue}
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
                   'text':speaker.get('spoken_dialogue') or shots[speaker['shot_id']]['dialogue']},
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
    if len(old)==2:
        first,last=min(first,old[0]),max(last,old[1])
        if [first,last]==old:
            return None
    original=entry['decision']['question']
    question=f'{original} 补看时同时保留先前可见的反例。{question}'
    if last-first>720 or last<=first or len(question)>500:
        return None
    return {'frames':[first,last],'question':question}


def editorial_review(agent,db,project,plan,check,proof,reviewed,media,digest,state,out,*,timeline=None):
    if (proof.get('source_sha256')!=digest or proof.get('finding') not in {'uncertain','contradicted'}
            or ('audio' in proof and not speech_line_usable(proof['audio']))):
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
        keep={k:request[k] for k in ('frames','dialogue','recorded_line') if k in request}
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
                and ('audio' not in revised or speech_line_usable(revised['audio']))):
            entry['state']='accepted'
            return revised
        entry['outcome']=revised
        if (timeline is not None and 'additional_context' not in entry and revised['source_sha256']==digest
                and revised['finding'] in {'uncertain','contradicted'}
                and str(revised.get('uncertain','')).strip() not in {'','无','无。'}):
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
                              'kind':'对白','text':clip.get('spoken_dialogue') or shot['dialogue'],'evidence':'入剪镜头的原声转写',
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
                            'decision':'approved','blocking_issues':[],'evidence':evidence,
                            'scope':'actual-cut-causality/v1'},
            'music_credits':plan['film'].get('music_credits',[]),'sound_credits':list(sound_credits),
            'script':{'sha256':digest,'edition':'实剪台本','note':'按最终剪辑工程整理。对白时码使用已核原声所在的镜头区间。',
                      'sources':origin,'scenes':script}}


def deliver(agent,db,project,ident,spec,plan,assembly,out,state):
    assembled=result(assembly)
    media=verified(agent,assembled)
    timeline_path=verified(agent,assembled,'timeline','timeline_sha256')
    timeline=json.loads(timeline_path.read_text())
    metadata=agent.probe(media)
    picture=next(v for v in metadata['streams'] if v['codec_type']=='video')
    if picture['avg_frame_rate']!='24/1' and 'frame_clock_from' not in assembled:
        source=json.loads(assembly['inputs'])
        state['assembly']=enqueue(agent,db,project,'film-mix',{
            'request':source['request'],'request_sha256':source['request_sha256'],
            'frame_clock_from':assembly['id']},[assembly['id']])
        defer(out,state,'正在校正成片的音画时间线')
    duration=float(metadata['format']['duration'])
    cut_type=CUT_TYPES[spec['format']]
    if (spec['format']=='feature' and duration<=600) or (spec['format']=='story' and duration<300):
        stop(out,state,'实际剪辑时长未达要求',{'actual':duration,'min_seconds':600 if spec['format']=='feature' else 300,
                                                    'media':str(media),'sha256':assembled['artifact_sha256']})
    query=review_cut_context(plan,timeline,cut_type,spec.get('options',{}).get('review_direction',''))
    state['checks']=key_questions(agent,query,out)
    by_id={c['shot_id']:c for c in timeline['segments']}
    checks=state.setdefault('review_jobs',{})
    followups=state.setdefault('review_followups',{})
    paired=state.setdefault('review_paired_evidence',{})
    adaptations=state.setdefault('editorial_adaptations',{})
    reused=state.setdefault('review_window_reuse',{})
    digest=assembled['artifact_sha256']
    frames=agent.frame_count(media)
    roles={check['role'] for check in state['checks']}
    for entries in (checks,followups,paired,adaptations,reused):
        for role in entries.keys()-roles:
            del entries[role]
    for check in state['checks']:
        role=check['role']
        clip=by_id[check['shot']]
        start=max(0,round(clip['timeline_in']*24)-36)
        stop_at=min(frames,round(clip['timeline_out']*24)+36)
        request={'source':str(media),'frames':[start,stop_at],'question':check['question']}
        if clip.get('dialogue_receipt') and clip.get('spoken_dialogue'):
            request['recorded_line']=clip['spoken_dialogue']
        elif clip['native_dialogue']:
            expected=clip.get('spoken_dialogue') or next(s['dialogue'] for scene in plan['scenes']
                                                         for s in scene['shots'] if s['id']==clip['shot_id'])
            request['dialogue']={'source_frames':[round(clip['timeline_in']*24),round(clip['timeline_out']*24)],
                                 'text':expected}
        if role in checks:
            previous=job(db,checks[role])
            inputs=json.loads(previous['inputs'])
            if all(inputs.get(key)==request.get(key) for key in ('frames','question','recorded_line','dialogue')):
                if inputs.get('source_sha256')==digest:
                    reused.pop(role,None)
                    continue
                binding=reused.get(role,{})
                if binding.get('review_job')==previous['id'] and binding.get('current_sha256')==digest:
                    continue
                if not (followups.get(role) or paired.get(role) or adaptations.get(role)):
                    binding=review_window_reuse(agent,previous,request,media,digest,out)
                    if binding:
                        reused[role]=binding
                        continue
        for entries in (followups,paired,adaptations,reused):
            entries.pop(role,None)
        checks[role]=enqueue(agent,db,project,'review-event',request)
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
        if (proof['finding']=='uncertain' and proof['source_sha256']==digest
                and role not in followups and role not in paired):
            request=adjacent_dialogue_evidence(plan,timeline,check['shot'],check['question'],
                                                frames,[proof])
            if not request or len(request['question'])>500:
                clip=by_id[check['shot']]
                line=source_inputs.get('recorded_line')
                dialogue=({'source_frames':[round(clip['timeline_in']*24),round(clip['timeline_out']*24)],
                           'text':line} if line else None)
                request=second_look(agent,proof,source_inputs['frames'],dialogue=dialogue)
                if request and line and 'dialogue' not in request:
                    request['recorded_line']=line
            followups[role]=(enqueue(agent,db,project,'review-event',{'source':str(media),**request}) if request else None)
            if request:
                defer(out,state,'正在提取疑点的实际连续音画')
        final_review=reviewed
        if identifier:=paired.get(role) or followups.get(role):
            final_review=job(db,identifier)
            if final_review['state']!='completed':
                issues[role]=explain(agent,final_review)
                continue
            proof=json.loads(verified(agent,result(final_review)).read_text())
        binding=reused.get(role,{})
        same_window=(binding.get('review_job')==final_review['id']
                     and binding.get('current_sha256')==digest
                     and binding.get('source_sha256')==proof['source_sha256']
                     and binding.get('clip_sha256')==proof.get('clip_sha256'))
        if ((proof['source_sha256']!=digest and not same_window) or proof['finding']!='supported'
                or ('audio' in proof and not speech_line_usable(proof['audio']))):
            adapted=editorial_review(agent,db,project,plan,check,proof,final_review,media,digest,state,out,timeline=timeline)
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
    package_request={'media':str(media),'media_sha256':digest,'timeline':str(body_timeline),
                     'timeline_sha256':fingerprint(body_timeline),'brand':masters(agent.WORKSPACE)}
    previous_package=job(db,state['packaged']) if 'packaged' in state else None
    if not previous_package or json.loads(previous_package['inputs'])!=package_request:
        state['packaged']=enqueue(agent,db,project,'film-package',package_request,[assembly['id']])
        state.pop('packaged_edit',None)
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
        if not link.samefile(src) and fingerprint(link)!=fingerprint(src):
            raise ValueError('已归档成片或工程与验收版本不同。')
    registered=agent.register_production_edition(db,project,ident,spec['format'],out/'film.mp4',
        timeline_path,out/'openfilm.zip')
    state.pop('hold',None)
    quality_report = out/'quality-notes.json'
    clips_by_id = {clip['shot_id']: clip for clip in timeline['segments']}
    notes = []
    for entry in state.get('quality_notes', {}).values():
        clip = clips_by_id.get(entry.get('replaced_by', entry['shot']))
        if clip and clip['sha256'] == entry['media_sha256']:
            notes.append({**entry, 'interval_seconds': [clip['timeline_in'], clip['timeline_out']]})
    write_receipt(quality_report, {'film_sha256': digest, 'notes': notes})
    delivery={'media':str(out/'film.mp4'),'media_sha256':digest,
                       'quality_report':str(quality_report),'quality_report_sha256':fingerprint(quality_report),
                       'edit_project':str(out/'openfilm.zip'),'edit_project_sha256':result(edit)['sha256'],
                       'duration':duration,'edition_id':registered['id'],'timeline':str(timeline_path),
                       'readify_package':str(proof),'readify_version':verified_brand['version']}
    if package.get('captions'):
        captions=verified(agent,package,'captions','captions_sha256')
        target=out/'captions.srt'
        if not target.is_file():
            target.hardlink_to(captions)
        if fingerprint(target)!=package['captions_sha256']:
            raise ValueError('正式字幕与影片时码版本不一致。')
        delivery.update(captions=str(target),captions_sha256=package['captions_sha256'])
    state['delivery']=delivery
    if spec.get('publish',True):
        report(out,state,'成片和工程已验收，正在准备放映')
        slug=f'{project[:51]}-{ident[:16]}'
        folder=agent.ROOT/'studio-data/screenings'/slug
        folder.mkdir(parents=True,exist_ok=True)
        target=folder/'film.mp4'
        if not target.exists():
            target.hardlink_to(media)
        if not target.samefile(media) and fingerprint(target)!=digest:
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
    return {**report(out,state,'交付完成'),
            **({'screening':state['screening']} if 'screening' in state else {})}
