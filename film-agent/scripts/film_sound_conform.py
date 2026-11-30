"""Conform recorded voiceover to the actual scene and remove proven duplicate speech."""
import json
from pathlib import Path
import subprocess
import wave

import numpy as np

from film_edges import write_receipt
from film_project import job, result, verified
from film_speech import normalized_words
from media_segments import fingerprint

RATE=48000
FPS=24


def bind(db,project,inputs):
    if set(inputs)!={'production','mix','captioned','overlap'}:
        raise ValueError('声音返修须绑定影片、实剪母板、字幕版及已定位的声音疑点。')
    for field,kind in (('production','film-project'),('mix','film-mix'),('captioned','film-captions')):
        row=job(db,inputs[field])
        if row['kind']!=kind or row['project']!=project or (field!='production' and row['state']!='completed'):
            raise ValueError('声音返修的源文件须属于同一个已剪辑版本。')
    scope=inputs['overlap']
    if (not isinstance(scope,dict) or set(scope)!={'shot','ambience','window'}
            or not all(isinstance(scope[key],str) and scope[key] for key in ('shot','ambience'))
            or scope['shot']==scope['ambience'] or not isinstance(scope['window'],list)
            or len(scope['window'])!=2 or any(type(x) not in (float,int) for x in scope['window'])
            or not 0<=scope['window'][0]<scope['window'][1]):
        raise ValueError('声音疑点与同场环境参考须有明确的镜头和取声时窗。')
    return inputs


def read_audio(source,first=0,last=None, *, narration=False):
    filters=['aresample=48000']
    if narration:
        filters.extend(('highpass=f=85','lowpass=f=7800'))
    cmd=['ffmpeg','-nostdin','-v','error','-ss',str(first),'-i',str(source),'-vn','-ar',str(RATE)]
    if last is not None:
        cmd.extend(('-t',str(last-first)))
    cmd.extend(('-af',','.join(filters),'-ac','1' if narration else '2','-f','f32le','-'))
    raw=subprocess.check_output(cmd,timeout=90)
    samples=np.frombuffer(raw,dtype='<f4')
    return samples if narration else samples.reshape(-1,2)


def rms(samples):
    return float(np.sqrt(np.mean(samples*samples))) if samples.size else 0.


def fitted(samples,length):
    missing=length-len(samples)
    return np.pad(samples,((0,missing),(0,0))) if missing>0 else samples[:length]


def loop_tone(raw,length):
    seam=min(round(.09*RATE),len(raw)//4)
    if seam<1:
        raise ValueError('同场环境声短于可自然接缝的范围。')
    target=np.zeros((length+len(raw),2),dtype=np.float32)
    target[:len(raw)]=raw
    at=len(raw)
    ramp=np.linspace(0.,1.,seam,dtype=np.float32)[:,None]
    while at<length:
        target[at-seam:at]=target[at-seam:at]*(1-ramp)+raw[:seam]*ramp
        finish=at+len(raw)-seam
        target[at:finish]=raw[seam:]
        at=finish
    return target[:length]


def prepare_bed(agent, segments, filename, out):
    proof=agent.personal_file(filename)
    data=json.loads(proof.read_text())
    reports=data['repairs'] if 'repairs' in data else [data]
    if not reports or len({row['target_shot'] for row in reports})!=len(reports):
        raise ValueError('同一镜头只能登记一次可验证的底声修订。')
    clips={s['shot_id']:s for s in segments}
    for report in reports:
        prepare_shot_bed(agent,clips,report,proof,out)


def prepare_shot_bed(agent,clips,report,proof,out):
    target=clips[report['target_shot']]
    chosen=report['choice']
    donor=clips[chosen['shot']]
    if (target['native_dialogue'] or donor['native_dialogue']
            or target['sound_scene']!=donor['sound_scene'] or not target.get('voiceover')):
        raise ValueError('环境声修订只用于同场且无画内对白的旁白镜头。')
    raw=report['raw']
    evidence=chosen['evidence']
    if (raw['sha256']!=target['sha256'] or target['sha256']!=report['target_sha256']
            or len(normalized_words(raw['transcript']))<8 or not raw.get('expect_no_dialogue')
            or evidence['sha256']!=donor['sha256'] or not evidence.get('exact')
            or not evidence.get('expect_no_dialogue')
            or normalized_words(evidence['transcript'])):
        raise ValueError('环境声修订的实际原声证据与本版时间线不一致。')
    source=verified(agent, donor, 'source', 'sha256')
    first,last=chosen['window']
    if not donor['cut'][0]<=first<last<=donor['cut'][1]:
        raise ValueError('环境声音窗超出已登记素材。')
    length=round((target['cut'][1]-target['cut'][0])*RATE)
    audio=loop_tone(read_audio(source,first,last),length)
    fade=min(round(.03*RATE),len(audio)//4)
    if fade:
        envelope=np.linspace(0.,1.,fade,dtype=np.float32)[:,None]
        audio[:fade]*=envelope
        audio[-fade:]*=envelope[::-1]
    result=out/f"repaired-bed-{target['shot_id']}.wav"
    with wave.open(str(result),'wb') as wav:
        wav.setnchannels(2)
        wav.setsampwidth(2)
        wav.setframerate(RATE)
        wav.writeframes(np.rint(np.clip(audio,-1.,1.)*32767.).astype('<i2').tobytes())
    target['narration_bed']={'source':str(result),'sha256':fingerprint(result),
                             'decision':str(proof),'decision_sha256':fingerprint(proof)}


def bed_and_voice(bed,voice,offset,level):
    length=len(bed)
    direct=np.zeros((length,2),dtype=np.float32)
    # The close narration stays centered. Short side reflections place it in the scene
    # without drawing attention to a separate tail across the next picture cut.
    used=voice*min(2.,level/max(rms(voice),.0001))
    for delay,left,right in ((0,.707,.707),(.024,.062,.031),(.047,.028,.054)):
        at=offset+round(delay*RATE)
        n=min(len(used),length-at)
        if n>0:
            direct[at:at+n]+=used[:n,None]*np.array([left,right],dtype=np.float32)
    indices=np.arange(length)
    ramp=round(.14*RATE)
    envelope=np.clip(np.minimum((indices-offset+ramp)/ramp,
                          (offset+len(used)+2*ramp-indices)/(2*ramp)),0.,1.)[:,None]
    mixed=bed*(1-.57*envelope)+direct
    peak=float(np.max(np.abs(mixed)))
    return mixed*min(1.,.85/max(peak,.0001))


def run(agent,db,row,inputs,out):
    from verify_dsw_film_dialogue import verify

    root=agent.ROOT/'artifacts'/row['project']/inputs['production']
    state=json.loads((root/'project-state.json').read_text())
    if state.get('assembly')!=inputs['mix']:
        raise ValueError('正式时间线已经更新，需重读实际混音。')
    body=result(job(db,inputs['mix']))
    captions=result(job(db,inputs['captioned']))
    source=verified(agent,captions)
    original=verified(agent,body)
    proof=json.loads(agent.personal_file(captions['proof']).read_text())
    if proof['original_sha256']!=body['artifact_sha256'] or proof['output_sha256']!=captions['artifact_sha256']:
        raise ValueError('字幕版与受审基础混音不同。')
    timeline=json.loads(verified(agent,body,'timeline','timeline_sha256').read_text())
    clips={clip['shot_id']:clip for clip in timeline['segments']}
    scope=inputs['overlap']
    target=clips[scope['shot']]
    donor=clips[scope['ambience']]
    if target['native_dialogue'] or donor['native_dialogue'] or not target.get('voiceover'):
        raise ValueError('环境替换不可盖过已经确认的画内对白。')
    raw=verified(agent,target,'source','sha256')
    bed=verified(agent,donor,'source','sha256')
    t=target['voiceover']
    start=target['cut'][0]+t['delay_ms']/1000
    observed=verify(raw,'',start,min(target['cut'][1],start+t['duration']),None,on_dsw=True,expect_no_dialogue=True)
    bed_first,bed_last=scope['window']
    checked=verify(bed,'',bed_first,bed_last,None,on_dsw=True,expect_no_dialogue=True)
    if len(normalized_words(observed['transcript']))<8 or not checked['exact']:
        raise ValueError('该原声冲突或候选环境底声未获实际取证，须单独审听。')
    room=read_audio(bed,bed_first,bed_last)
    original_audio=read_audio(original)
    new=original_audio.copy()
    references=[rms(read_audio(verified(agent,clip,'source','sha256'),*clip['cut']))
                for clip in clips.values() if clip['native_dialogue']]
    level=float(np.clip(np.median(references)*1.0,.055,.10)) if references else .072
    changes=[]
    for ident,clip in clips.items():
        if not (vo:=clip.get('voiceover')):
            continue
        timeline_first=round(clip['timeline_in']*FPS)*2000
        timeline_last=round(clip['timeline_out']*FPS)*2000
        n=timeline_last-timeline_first
        voice=read_audio(agent.personal_file(vo['source']),narration=True)
        capture=verified(agent,clip,'source','sha256')
        background=fitted(read_audio(capture,*clip['cut']),n)
        if ident==scope['shot']:
            background=loop_tone(room,n)
        adapted=bed_and_voice(background,voice,round(vo['delay_ms']*RATE/1000),level)
        length=min(n,len(new)-timeline_first)
        dest=new[timeline_first:timeline_first+length]
        fade=min(round((.006 if ident==scope['shot'] else .115)*RATE),length//2)
        if fade:
            envelope=np.ones((length,1),dtype=np.float32)
            envelope[:fade,0]=np.linspace(0.,1.,fade)
            envelope[-fade:,0]=np.linspace(1.,0.,fade)
            dest[:]=dest*(1-envelope)+adapted[:length]*envelope
        else:
            dest[:]=adapted[:length]
        changes.append({'shot':ident,'samples':[timeline_first,timeline_first+length],
                        'ambience':donor['shot_id'] if ident==scope['shot'] else ident})
    sound=out/'remixed.wav'
    with wave.open(str(sound),'wb') as audio:
        audio.setnchannels(2); audio.setsampwidth(2); audio.setframerate(RATE)
        audio.writeframes(np.rint(np.clip(new,-1.,1.)*32767.).astype('<i2').tobytes())
    final=out/'sound-revision.mp4'
    pending=out/'sound-revision.part.mp4'
    subprocess.run(['ffmpeg','-nostdin','-v','error','-y','-i',str(source),'-i',str(sound),
                    '-map','0:v:0','-map','1:a:0','-c:v','copy','-c:a','aac','-b:a','256k',
                    '-movflags','+faststart',str(pending)],check=True,capture_output=True,timeout=180)
    def visual_packets(path):
        return subprocess.check_output(['ffmpeg','-nostdin','-v','error','-i',str(path),
            '-map','0:v:0','-c:v','copy','-f','hash','-hash','sha256','-'],timeout=90)
    if visual_packets(source)!=visual_packets(pending) or agent.frame_count(source)!=agent.frame_count(pending):
        raise ValueError('声音返修改变了原字幕画面或总帧数。')
    pending.replace(final)
    receipt=out/'sound-conform.json'
    write_receipt(receipt,{'source_sha256':captions['artifact_sha256'],'changes':changes,
        'double_voice':observed,'same_scene_ambience':checked,'narrator_target_rms':level,
        'visual_packets_unchanged':True,'sound_pcm_sha256':fingerprint(sound),
        'media_sha256':fingerprint(final)})
    return {'artifact':str(final),'artifact_sha256':fingerprint(final),
            'sound_receipt':str(receipt),'sound_receipt_sha256':fingerprint(receipt)}
