"""Author, prove and run bounded video tools against real, versioned footage."""
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path

from film_edges import write_receipt
from film_project import job, result, verified
from media_segments import fingerprint

GRAMMAR={
    'palette':{'shadow':'RGB ints[3]','light':'RGB ints[3]','gamma':[.65,1.6]},
    'contour':{'strength':[.08,.7],'sigma':[.5,3.]},
    'hatch':{'strength':[.05,.30],'spacing':[4.,16.],'angle':[15.,75.]},
    'source-mix':{'amount':[.05,.4]},
}
METHOD='pixel-layer/v1'


def canonical(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False)


def tool_id(program):
    return sha256(canonical([METHOD,program]).encode()).hexdigest()[:28]


def check_program(program):
    if (not isinstance(program,dict) or set(program)!={'steps','transition_frames'}
            or type(program['transition_frames']) is not int or not 6<=program['transition_frames']<=24):
        raise ValueError('自建视频工具须有镜头帧范围内的渐变长度。')
    steps=program['steps']
    if not isinstance(steps,list) or not 2<=len(steps)<=4:
        raise ValueError('请组合至少两项、至多四项已登记的像素操作。')
    allowed=[]
    for step in steps:
        if not isinstance(step,dict) or not isinstance(step.get('op'),str) or step['op'] not in GRAMMAR:
            raise ValueError('程序使用了未登记的像素算子。')
        name=step['op']
        spec=GRAMMAR[name]
        if set(step)!=(set(spec)|{'op'}) or name in allowed:
            raise ValueError('不能重复使用像素算子，参数须完全符合工具合同。')
        for key,test in spec.items():
            value=step[key]
            if isinstance(test,str):
                if not isinstance(value,list) or len(value)!=3 or any(type(n) is not int or not 0<=n<=255 for n in value):
                    raise ValueError('调色需要三个可复验的像素值。')
            elif type(value) not in (float,int) or not isfinite(value) or not test[0]<=value<=test[1]:
                raise ValueError('参数不在已知可执行范围。')
        allowed.append(name)
    if allowed[0]!='palette' or not {'contour','hatch'} & set(allowed):
        raise ValueError('跨媒介画层要有明确轮廓或线条变化。')
    return program


def catalog(root):
    registry=root/'tool-reviews'/'video-tools'
    entries=[]
    for item in sorted(registry.glob('*.json')):
        try:
            data=json.loads(item.read_text())
            if (data['contract']==METHOD and item.stem==tool_id(check_program(data['program']))
                    and len(data['validation'])>=2 and data['validation'][0]['source_sha256']!=data['validation'][1]['source_sha256']):
                entries.append(data)
        except (OSError,KeyError,TypeError,ValueError):
            continue
    return entries


def lookup(root,identifier):
    for entry in catalog(root):
        if entry['id']==identifier:
            return entry
    raise ValueError('该 Agent 工具尚无双素材复验登记。')


def shaded(frames,program):
    import cv2
    import numpy as np

    check_program(program)
    height,width=frames[0].shape[:2]
    y,x=np.mgrid[0:height,0:width].astype(np.float32)
    coords=[]
    for step in program['steps']:
        if step['op']=='hatch':
            angle=np.deg2rad(step['angle'])
            sinogram=(x*np.cos(angle)+y*np.sin(angle))*2*np.pi/step['spacing']
            coords.append(np.maximum(0,np.cos(sinogram))**12)
    transition=program['transition_frames']
    if len(frames)<transition+1:
        raise ValueError('实际源片无法承载程序验证范围。')
    for i,frame in enumerate(frames):
        if i==0:
            yield frame
            continue
        original=frame.astype(np.float32)/255
        luma=cv2.cvtColor(frame,cv2.COLOR_BGR2GRAY).astype(np.float32)/255
        for step in program['steps']:
            op=step['op']
            if op=='palette':
                shadow,light=[np.float32(step[key][::-1])/255 for key in ('shadow','light')]
                y_level=np.clip((luma-.025)*1.18,0,1)**step['gamma']
                canvas=shadow+(light-shadow)*y_level[...,None]
            elif op=='contour':
                fine=cv2.GaussianBlur(luma,(0,0),step['sigma'])
                edge=np.clip(np.abs(luma-fine)*5,0,1)*step['strength']
                canvas-=edge[...,None]
            elif op=='hatch':
                canvas-=coords[0][...,None]*(1-luma[...,None])**1.45*step['strength']
            elif op=='source-mix':
                canvas=canvas*(1-step['amount'])+original*step['amount']
        p=min(i/(transition-1),1.)
        p=p*p*(3-2*p)
        yield np.rint(np.clip(original*(1-p)+canvas*p,0,1)*255).astype(np.uint8)


def media_of(agent,db,project,identifier):
    row=job(db,identifier)
    if row['project']!=project or row['kind'] not in {'registered-join','review-registered-join'}:
        raise ValueError('研制工具须绑定同项目的真实失败或美学退件。')
    if row['state']!='completed':
        raise ValueError('真实失败回执尚未入库。')
    review=result(row)
    receipt=json.loads(verified(agent,review).read_text())
    if row['kind']=='review-registered-join':
        if review.get('medium') not in {'subtle','jarring'} and review.get('motion')!='break':
            raise ValueError('只用实际退件作为工具研制案例。')
        row=job(db,json.loads(row['inputs'])['candidate_job'])
        if row['kind']!='registered-join' or row['project']!=project:
            raise ValueError('工具案例需要关联双底片原始试剪。')
    elif receipt['state']!='unsuitable':
        raise ValueError('训练样本必须确有未解决的切口问题。')
    from film_direct_cut import plate_context
    base,cut,span,ability=plate_context(agent,db,project,row)
    if span is None:
        raise ValueError('这类工具需要有原始底片可以复验其运动。')
    desc={'case':identifier,'source_sha256':fingerprint(span.path),
          'source_frames':[span.start,span.start+min(30,ability['required'])],
          'objective':json.loads(row['inputs'])['objective'],
          'failure':receipt.get('review') or receipt.get('attempts')}
    return span,desc


def binder(db,project,kind,inputs):
    if kind=='media-tool-build':
        if set(inputs)!={'failure','holdout'} or inputs['failure']==inputs['holdout']:
            raise ValueError('研制视频工具需要两个不同的真实切点退件。')
        fields=('failure','holdout')
        types={'registered-join','review-registered-join'}
    else:
        if set(inputs)!={'tool_id','failure'} or not isinstance(inputs['tool_id'],str):
            raise ValueError('应用须提供已登记工具和真实退件。')
        fields=('failure',)
        types={'registered-join','review-registered-join'}
    dependencies=[]
    for field in fields:
        row=job(db,inputs[field])
        if row['project']!=project or row['kind'] not in types:
            raise ValueError('证据须来自同项目的剪辑失败。')
        dependencies.append(row['id'])
    return dependencies


def render_case(agent,case,program,out):
    import numpy as np
    from film_registered_join import read, command

    span,record=case
    out.mkdir(parents=True,exist_ok=True)
    v=next(s for s in agent.probe(span.path)['streams'] if s['codec_type']=='video')
    w,h=v['width'],v['height']
    count=record['source_frames'][1]-record['source_frames'][0]
    source=read(span,count,w,h)
    frames=np.asarray(list(shaded(source,program)))
    amplitude=float(np.abs(frames[-1].astype(np.float32)-source[-1]).mean())
    if frames.shape!=source.shape or not np.array_equal(frames[0],source[0]) or amplitude<12:
        raise ValueError('程序没有建立明确的画层变化，或改变了帧契约。')
    target=out/'render.mp4'
    audio_args=['-ss',f'{span.start/24:.9f}','-i',str(span.path),
                '-map','0:v:0','-map','1:a:0','-c:a','aac','-b:a','112k']
    command(['ffmpeg','-v','error','-nostdin','-y','-f','rawvideo','-pix_fmt','bgr24',
             '-s',f'{w}x{h}','-r','24','-i','-',*audio_args,'-t',str(count/24),
             '-c:v','libx264','-threads','2','-preset','fast','-crf','19','-pix_fmt','yuv420p',str(target)],
            data=frames.tobytes())
    decoded=next(s for s in agent.probe(target)['streams'] if s['codec_type']=='video')
    if int(decoded['nb_frames'])!=count:
        raise ValueError('媒体工具导出丢帧。')
    return {**record,'result':str(target),'sha256':fingerprint(target),
            'frames':count,'unchanged_first_input_frame':True,'final_pixel_delta':round(amplitude,3)}


def author(agent,db,row,inputs,out):
    from film_edge_repair import sample
    from local_story_gateway import generate_json

    project=row['project']
    training=media_of(agent,db,project,inputs['failure'])
    held=media_of(agent,db,project,inputs['holdout'])
    if training[1]['source_sha256']==held[1]['source_sha256']:
        raise ValueError('跨案例回归需要不同的真实底片。')
    span,report=training
    agent.configure_text()
    answer=generate_json(
        '你在编写可复用的视频像素工具。根据真实退件，编排能使材质发生可见变化且保留人物、道具与运动的程序。'
        '只允许所给算子，palette先建立颜色；轮廓或排线以原片为依据。保持所有时间信息。'
        '返回 JSON {\"name\":\"显示名\",\"why\":\"解决什么\",\"program\":{\"transition_frames\":整帧数,'
        '\"steps\":[{\"op\":\"算子名\",\"参数\":\"实际值\"}]}}。'
        +canonical({'grammar':GRAMMAR,'actual_failure':report}),2500,
        images=[sample(span.path,span.start/24)])
    if any(not isinstance(answer.get(k),str) or not 0<len(answer[k].strip())<=300 for k in ('name','why')):
        raise ValueError('自建工具须说明作品任务和可见修复目标。')
    program=check_program(answer.get('program'))
    write_receipt(out/'authored-draft.json',{'program':program,'training':report})
    validations=[render_case(agent,case,program,out/label)
                 for label,case in (('training',training),('holdout',held))]
    identifier=tool_id(program)
    item={'id':identifier,'contract':METHOD,'name':answer['name'],'why':answer['why'],
          'program':program,'validation':validations,'author_job':row['id']}
    registry=agent.ROOT/'tool-reviews'/'video-tools'
    registry.mkdir(parents=True,exist_ok=True)
    path=registry/(identifier+'.json')
    if not path.is_file():
        write_receipt(path,item)
    elif lookup(agent.ROOT,identifier)['program']!=program:
        raise ValueError('同一个工具签名出现不同实现。')
    target=out/'authored-media-tool.json'
    write_receipt(target,item)
    return {'artifact':str(target),'artifact_sha256':fingerprint(target),'tool_id':identifier,
            'validation_count':len(validations)}


def apply(agent,db,row,inputs,out):
    entry=lookup(agent.ROOT,inputs['tool_id'])
    case=media_of(agent,db,row['project'],inputs['failure'])
    proof=render_case(agent,case,entry['program'],out)
    target=out/'media-tool-result.json'
    write_receipt(target,{**proof,'tool_id':entry['id']})
    return {'artifact':str(target),'artifact_sha256':fingerprint(target),
            'candidate':proof['result'],'tool_id':entry['id']}
