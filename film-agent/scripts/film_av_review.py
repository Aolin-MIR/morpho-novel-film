"""Inspect a definite timeline interval with synchronized video and original audio."""
from base64 import b64encode
import json
from pathlib import Path
import os
import re
from uuid import uuid4
import httpx

from film_edges import write_receipt
from film_job_debug import record, run_command
from film_timeline_access import FPS
from film_event_review import cut_frame_count, review_source
from media_segments import fingerprint

MODEL='gemini-2.5-flash'
DIMENSIONS={
    'speaker': {'clear','wrong','uncertain','not_applicable'},
    'sync': {'consistent','mismatch','uncertain','not_visible'},
    'readability': {'clear','masked','uncertain','not_applicable'},
    'delivery': {'fits','too_slow','rushed','unconvincing','uncertain','not_applicable'},
}


def validation(agent,inputs):
    required={'source','frames','question'}
    labels={'expected_speaker','expected_line'}
    if inputs.keys()-(required|labels|{'reference','continuity_trial','focus','review_model'}) or not required<=inputs.keys():
        raise ValueError('同步审片须指定同一版的连续画面和一个实际问题。')
    if inputs.get('focus','av') not in {'av','picture'} or inputs.get('review_model','configured') not in {
            'configured','gpt-6-luna','native-av'}:
        raise ValueError('审片范围须为连续画面或同步音画。请使用本机配置、Luna 或原生音画。')
    frames=inputs['frames']
    if (not isinstance(frames,list) or len(frames)!=2 or any(type(n) is not int for n in frames)
            or not 0<=frames[0]<frames[1]<=frames[0]+12*FPS
            or not isinstance(inputs['question'],str) or not 0<len(inputs['question'].strip())<=450
            or any(not isinstance(inputs[key],str) or len(inputs[key])>300 for key in inputs.keys()&labels)):
        raise ValueError('同步审片每次最多十二秒，角色和对白提示须简短。')
    if (trial:=inputs.get('continuity_trial')) is not None and (
            not isinstance(trial,dict) or trial.keys()!={'lesson','before'}
            or any(not isinstance(v,str) or not v.strip() for v in trial.values())):
        raise ValueError('复验需指定已登记的防穿帮经验和同题的修前审片。')
    path=review_source(agent,inputs['source'])
    if frames[1]>cut_frame_count(agent,path):
        raise ValueError('指定区间超出成片实际范围。')
    reference={}
    if name:=inputs.get('reference'):
        if not isinstance(name,str):
            raise ValueError('同步参考应来自已知的同画面校准版。')
        reference_path=review_source(agent,name)
        if frames[1]>cut_frame_count(agent,reference_path):
            raise ValueError('参考片段没有实际覆盖这一段。')
        reference={'reference':str(reference_path),'reference_sha256':fingerprint(reference_path)}
    return {**inputs,'source':str(path),'source_sha256':fingerprint(path),**reference,
            'review_policy':'av-observations/v3'}


def compact(source,start,stop,clip,soundtrack):
    count=stop-start
    duration=f'{count/FPS:.9f}'
    run_command(['ffmpeg','-v','error','-xerror','-nostdin','-y','-ss',f'{start/FPS:.9f}',
                 '-i',str(source),'-t',duration,'-map','0:v:0','-map','0:a:0',
                 '-vf','scale=640:-2','-c:v','libx264','-crf','22','-preset','veryfast','-threads','2',
                 '-c:a','aac','-b:a','112k','-ar','48000','-movflags','+faststart',str(clip)],
                check=True,capture_output=True,timeout=55)
    extract_soundtrack(source, soundtrack, start=start/FPS, duration=duration)


def extract_soundtrack(clip, soundtrack, *, start=0, duration=None):
    window=['-t',str(duration)] if duration is not None else []
    run_command(['ffmpeg','-v','error','-nostdin','-y','-ss',f'{start:.9f}','-i',str(clip),*window,
                 '-map','0:a:0','-ar','24000',
                 '-ac','1','-c:a','pcm_s16le',str(soundtrack)],check=True,capture_output=True,timeout=25)


def measurements(soundtrack):
    command=['ffmpeg','-hide_banner','-nostdin','-i',str(soundtrack),'-af',
             'ebur128=peak=true,silencedetect=n=-38dB:d=0.16','-f','null','-']
    log=run_command(command,check=True,capture_output=True,text=True,timeout=25).stderr
    summary=log.split('Summary:')[-1]
    level=re.search(r'I:\s+(-?\d+(?:\.\d+)?)\s+LUFS',summary)
    peak=re.search(r'Peak:\s+(-?\d+(?:\.\d+)?)\s+dBFS',summary)
    return {'integrated_lufs':float(level[1]) if level else None,
            'true_peak_dbfs':float(peak[1]) if peak else None,
            'silence_markers':[{'edge':side,'at_seconds':float(at)}
                               for side,at in re.findall(r'silence_(start|end):\s+([\d.]+)',log)]}


def gateway(prompt,clip,soundtrack,*,images=()):
    from film_job_debug import run_model_request
    from local_story_gateway import DSW_URL, model_request_sha256, on_dsw, raise_model_timeout, StoryTransportError
    from media_harness_shared.model_policy import ProviderFailure
    from media_harness_shared.model_routing import dsw_settings

    workspace = Path('/mnt/AIRSSD/user_workspace/liaolin2')
    if not on_dsw() and not Path(__file__).resolve().is_relative_to(workspace):
        raise ValueError('连续音画证据只走已验证的 DSW 公司网关。')
    key = os.environ.get('LITELLM_API_KEY')
    if not key:
        _, key = dsw_settings()
    trace_id=uuid4().hex
    headers={'Authorization':'Bearer '+key,'X-Trace-Id':trace_id}
    video='data:video/mp4;base64,'+b64encode(clip.read_bytes()).decode('ascii')
    audio=b64encode(soundtrack.read_bytes()).decode('ascii')
    body={'model':MODEL,'max_tokens':1300,'reasoning_effort':'none','stream':False,
          'messages':[{'role':'user','content':[{'type':'text','text':prompt},*images,
                     {'type':'file','file':{'file_data':video,'filename':'review.mp4'}},
                     {'type':'input_audio','input_audio':{'data':audio,'format':'wav'}}]}]}
    request_hash=model_request_sha256(MODEL,body['messages'],body['max_tokens'])

    def request():
        record('av-review-request',provider='company-gateway',model=MODEL,trace=trace_id,
               video=fingerprint(clip),audio=fingerprint(soundtrack),prompt=prompt)
        try:
            with httpx.Client(timeout=httpx.Timeout(70,connect=8),trust_env=False,follow_redirects=False) as client:
                response=client.post(DSW_URL,json=body,headers=headers)
        except httpx.TransportError as exc:
            record('av-review-transport',trace=trace_id,error_type=type(exc).__name__)
            raise_model_timeout(exc,trace_id,MODEL,request_hash)
            raise StoryTransportError(trace_id) from exc
        if not response.is_success:
            failure=ProviderFailure(response.status_code,response.text[:4096])
            raise_model_timeout(failure,trace_id,MODEL,request_hash)
            detail=response.json()
            error=detail.get('error',{})
            record('av-review-rejected',trace=trace_id,status=response.status_code,
                   error_type=error.get('type'),message=str(error.get('message',''))[:300])
            raise RuntimeError(f'连续音画证据请求未完成。追踪号 {trace_id}')
        payload=response.json()
        response_text=payload['choices'][0]['message']['content']
        usage=payload.get('usage') or {}
        record('av-review-response',trace=trace_id,model=payload.get('model'),usage=usage,response=response_text)
        if not isinstance(response_text,str):
            raise ValueError('音画工具没有返回观察。')
        if int((usage.get('prompt_tokens_details') or {}).get('audio_tokens') or 0)<=0:
            raise ValueError('网关没有确认收到可计量的原声。')
        match=re.fullmatch(r'\s*\x60{3}(?:json)?\s*(.*?)\s*\x60{3}\s*',response_text,flags=re.S|re.I)
        return json.loads(match[1] if match else response_text),{
            'request_id':payload.get('id'),'trace':trace_id,'model':payload.get('model') or MODEL,
            'usage':usage,'native_audio_input':True}
    return run_model_request(request_hash,request)


def check_report(answer,frames):
    if (not isinstance(answer,dict) or answer.get('finding') not in {'supported','contradicted','uncertain'}
            or any(answer.get(name) not in choices for name,choices in DIMENSIONS.items())):
        raise ValueError('音画模型须分别输出发声人、同步、清晰度和语速观察。')
    rows=answer.get('observations')
    if not isinstance(rows,list) or not rows:
        raise ValueError('音画观察须附明确的证据时码。')
    if answer.get('uncertain') is None:
        answer['uncertain']=''
    elif not isinstance(answer['uncertain'],str):
        raise ValueError('不确定项如有内容须为文字。')
    start,stop=frames
    for row in rows:
        t=row.get('seconds') if isinstance(row,dict) else None
        if (type(t) not in (int,float) or not 0<=t<=(stop-start)/FPS
                or any(not isinstance(row.get(key),str) for key in ('seen','heard'))
                or not any(row[key].strip() for key in ('seen','heard'))):
            raise ValueError('观察超出实际短片或缺少音画证据。')
        if t==(stop-start)/FPS:
            row['at_clip_end']=True
        row['timeline_frame']=min(stop-1,start+round(t*FPS))
    return answer


def reconcile_timing(answer, evidence):
    compared=evidence.get('same_picture_reference')
    if not compared or compared['state']!='measured' or abs(compared['offset_ms'])<125:
        return answer
    raw={key:answer[key] for key in ('finding','sync')}
    direction='延后' if compared['offset_ms']>0 else '提前'
    offset=abs(compared['offset_ms'])
    return {**answer,'finding':'contradicted','sync':'mismatch','model_before_timing_check':raw,
            'timing_evidence':f'与同画面参考的原声相比，音频{direction} {offset:g} 毫秒。'}


def inspect(agent,source,frames,question,out,*,expected=None,reference=None,focus="av",review_model="configured"):
    folder=Path(out)
    folder.mkdir(parents=True,exist_ok=True)
    clip=folder/'clip.mp4'
    audio=folder/'soundtrack.wav'
    compact(source,*frames,clip,audio)
    if cut_frame_count(agent,clip)!=frames[1]-frames[0]:
        raise ValueError('音画证据帧数与真实时间线不一致。')
    evidence={'source':str(source),'source_sha256':fingerprint(source),'frames':frames,
              'clip':str(clip),'clip_sha256':fingerprint(clip),'clip_role':'preview',
              'audio_sha256':fingerprint(audio),'focus':focus,
              'audio':str(audio),'measurements':measurements(audio),'expected':expected or {}}
    if reference is not None:
        evidence['same_picture_reference']=reference_offset(source,reference,frames)
    target=folder/'av-review.json'
    write_receipt(target,{'state':'inputs-ready',**evidence})
    start,stop=frames
    from media_harness_shared.frames import STABLE_OCCLUSION_REVIEW

    prompt=(STABLE_OCCLUSION_REVIEW + '\n你是短段审片工具。MP4 和 WAV 来自母片的同一时段，WAV 直接从母片原声提取。'
            '按片内秒数列出直接看见听见的证据，分开判断。轻微口形、多人同声或无法确定来源要标不确定。'
            '只拦与问题明确相关的矛盾。不用对白预期猜音画。如果没有对白，相关字段选 not_applicable 或 not_visible。'
            '返回 JSON {\"finding\":\"supported|contradicted|uncertain\",'
            '\"speaker\":\"clear|wrong|uncertain|not_applicable\",\"sync\":\"consistent|mismatch|uncertain|not_visible\",'
            '\"readability\":\"clear|masked|uncertain|not_applicable\",'
            '\"delivery\":\"fits|too_slow|rushed|unconvincing|uncertain|not_applicable\",'
            '\"observations\":[{\"seconds\":0.2,\"seen\":\"…\",\"heard\":\"…\"}],\"uncertain\":\"…\"}。'
            '如果素材明确揭示可预防的质量问题，可加 prevention 字段，包含 issue、'
            'triggers（2–5 个具体适用词）、prevention（可迁移的拍前措施）、capture（可执行的拍摄动作）。'
            '剥离本片专名和情节，证据不确定时不加。'
            +json.dumps({'question':question,'clip_seconds':(stop-start)/FPS,
                         'expected_labels':expected or {},'measurements':evidence['measurements'],
                         'same_picture_reference':evidence.get('same_picture_reference')},ensure_ascii=False))
    if focus=='picture':
        prompt='只判断连续画面中的证据。声音、对白、发声人和口型同步不在本次结论范围。'+prompt
    from local_story_gateway import dsw_local
    frame_review = review_model == 'gpt-6-luna' or (review_model == 'configured' and dsw_local())
    if frame_review and focus=='picture':
        from film_local_inference import ask
        answer,provider=ask(prompt,1300,video=clip)
        provider.update(audio_evidence='not reviewed',native_audio_input=False)
    elif frame_review:
        from film_local_inference import ask
        from verify_dsw_film_dialogue import verify
        expected_line=(expected or {}).get('expected_line','')
        speech=verify(clip,expected_line,0,None,None,on_dsw=True,expect_no_dialogue=not expected_line)
        evidence['speech_recognition']=speech
        answer,provider=ask(
            '本机只收到连续画面。声音证据下方来自独立 SenseVoice 转写和电平测量。'
            '禁止声称听见原声。口型同步和发声人没有直接声学证据，填 uncertain；'
            'heard 字段仅能引用实际转写或写未能核实。\n'+prompt
            +'\n本地声音证据：'+json.dumps(speech,ensure_ascii=False),1300,video=clip)
        for name in ('speaker','sync','readability','delivery'):
            if answer[name] not in {'not_applicable','not_visible'}:
                answer[name]='uncertain'
        if answer.get('finding')=='supported':
            answer['finding']='uncertain'
        provider.update(audio_evidence='SenseVoice and signal measurements',native_audio_input=False)
    else:
        answer,provider=gateway(prompt,clip,audio)
    if focus=='picture':
        for name in DIMENSIONS:
            answer[name]='not_visible' if name=='sync' else 'not_applicable'
        for observation in answer.get('observations',[]):
            if isinstance(observation,dict):
                observation['heard']=''
    checked=reconcile_timing(check_report(answer,frames),evidence)
    result={'state':'av-evidence',**evidence,'provider':provider,'review':checked}
    write_receipt(target,result)
    return result


def reference_offset(source,reference,frames):
    import numpy as np
    from film_timeline_patch import picture_digest

    if picture_digest(source)!=picture_digest(reference):
        raise ValueError('可靠的音频相对偏移只针对逐包相同的画面。')
    start,stop=frames

    def samples(path):
        packet=run_command(['ffmpeg','-v','error','-nostdin','-ss',f'{start/FPS:.9f}',
             '-i',str(path),'-t',f'{(stop-start)/FPS:.9f}','-map','0:a:0',
             '-ar','4000','-ac','1','-c:a','pcm_s16le','-f','s16le','-'],
             check=True,capture_output=True,timeout=20).stdout
        return np.frombuffer(packet,'<i2').astype(np.float64)

    current,expected=[samples(path) for path in (source,reference)]
    if min(len(current),len(expected))<2000 or min(current.std(),expected.std())<15:
        return {'state':'insufficient-signal'}
    size=1 << (len(current)+len(expected)-2).bit_length()
    a=current-current.mean()
    b=expected-expected.mean()
    matched=np.fft.irfft(np.fft.rfft(a,size)*np.fft.rfft(b,size).conj(),size)
    radius=min(6000, min(len(a),len(b))//3)
    candidates=np.r_[matched[-radius:],matched[:radius+1]]
    offset=int(np.argmax(candidates))-radius
    confidence=float(candidates[offset+radius]/(np.linalg.norm(a)*np.linalg.norm(b)))
    return {'state':'measured' if confidence>=.58 else 'uncertain','offset_ms':round(offset/4,1),
            'correlation':round(confidence,4),'reference_sha256':fingerprint(reference)}


def resume_native_observations(source, frames, expected, out):
    """Revalidate the complete provider response already saved for this original audio and video."""
    target=out/'av-review.json'
    if not target.is_file():
        return None
    evidence=json.loads(target.read_text())
    if (evidence.get('source')!=str(source) or evidence.get('source_sha256')!=fingerprint(source)
            or evidence.get('frames')!=frames or evidence.get('expected')!=expected or evidence.get('focus')!='av'):
        return None
    clip,audio=(out/'clip.mp4',out/'soundtrack.wav')
    if (not clip.is_file() or not audio.is_file() or fingerprint(clip)!=evidence['clip_sha256']
            or fingerprint(audio)!=evidence['audio_sha256']):
        return None
    provider=evidence.get('provider') or {}
    if evidence.get('state')=='av-evidence' and provider.get('native_audio_input'):
        return {**evidence,'review':check_report(evidence['review'],frames)}
    for log in sorted((out/'debug').glob('run-*/events.jsonl'),reverse=True):
        requests=set()
        for line in log.read_text().splitlines():
            entry=json.loads(line)
            if (entry.get('event')=='av-review-request' and entry.get('model')==MODEL
                    and entry.get('video')==evidence['clip_sha256'] and entry.get('audio')==evidence['audio_sha256']):
                requests.add(entry['trace'])
            if entry.get('event')!='av-review-response' or entry.get('trace') not in requests:
                continue
            usage=entry.get('usage') or {}
            if not (usage.get('prompt_tokens_details') or {}).get('audio_tokens'):
                continue
            raw=entry['response']
            match=re.fullmatch(r'\s*\x60{3}(?:json)?\s*(.*?)\s*\x60{3}\s*',raw,flags=re.S|re.I)
            checked=reconcile_timing(check_report(json.loads(match[1] if match else raw),frames),evidence)
            return {**evidence,'state':'av-evidence','review':checked,
                    'provider':{'model':entry['model'],'trace':entry['trace'],'usage':usage,
                                'native_audio_input':True,'replayed_original_response':True}}
    return None


def execute(agent,inputs,out):
    source=review_source(agent,inputs['source'])
    if fingerprint(source)!=inputs['source_sha256']:
        raise ValueError('音画证据所属剪辑已更换。')
    reference=None
    if name:=inputs.get('reference'):
        reference=review_source(agent,name)
        if fingerprint(reference)!=inputs['reference_sha256']:
            raise ValueError('音画相对时钟的基线已变更。')
    expected={key:inputs[key] for key in ('expected_speaker','expected_line') if key in inputs}
    replay=(resume_native_observations(source,inputs['frames'],expected,out)
            if inputs.get('review_model')=='native-av' and reference is None else None)
    path=out/'av-review.json'
    if replay is None:
        agent.configure_text()
        result=inspect(agent,source,inputs['frames'],inputs['question'],out,reference=reference,
                       focus=inputs.get('focus','av'),review_model=inputs.get('review_model','configured'),expected=expected)
    else:
        result=replay
        write_receipt(path,result)
    return {'artifact':str(path),'artifact_sha256':fingerprint(path),'finding':result['review']['finding'],
            'model':result['provider']['model']}
