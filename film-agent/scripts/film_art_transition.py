"""Frame-registered graphic-to-motion transitions for the film Agent."""
import json
import subprocess
from contextlib import ExitStack

import cv2
import numpy as np

from film_edges import write_receipt
from film_project import job, result, verified
from media_segments import fingerprint

FPS = 24
STYLES = {'oil', 'comic', 'retro'}
SOURCE_KINDS = {'render', 'film-prop-insert', 'film-sound-conform', 'film-mix'}


def points(values, count):
    if (not isinstance(values, list) or len(values) != count or any(
            not isinstance(pair, list) or len(pair) != 2 or any(
                type(n) not in (int, float) or not 0 <= n <= 1 for n in pair) for pair in values)):
        raise ValueError('构图、遮挡和光迹坐标须用成对的画面比例。')
    return np.asarray(values, np.float32)


def bind(agent, db, project, spec):
    required = {'source_job','range','style','hold','release','purpose'}
    allowed = required | {'still','registration','trace'}
    if not required <= spec.keys() or spec.keys() - allowed or spec['style'] not in STYLES:
        raise ValueError('定格过渡须指定录制片段、油画／漫画／复古风格和剧情用途。')
    row = job(db, spec['source_job'])
    if row['project'] != project or row['kind'] not in SOURCE_KINDS or row['state'] != 'completed':
        raise ValueError('先登记当前作品已完成的镜头或剪辑版本。')
    output = result(row)
    source = verified(agent, output, digest='sha256' if row['kind']=='render' else 'artifact_sha256')
    stream = next(item for item in agent.probe(source)['streams'] if item['codec_type']=='video')
    span=spec['range']
    if (not isinstance(span,list) or len(span)!=2 or any(type(n) is not int for n in span)
            or not 0<=span[0]<span[1]<=int(stream['nb_frames']) or not 18<=span[1]-span[0]<=192
            or stream['avg_frame_rate']!='24/1'
            or any(type(spec[k]) is not int for k in ('hold','release'))
            or not 0<=spec['hold']<=24
            or not spec['hold']+max(5,spec['hold'])<=spec['release']<=span[1]-span[0]-5):
        raise ValueError('需 18 至 192 个连续 24fps 帧，并留足渐变和纯实拍收镜。')
    if not isinstance(spec['purpose'],str) or not 4<=len(spec['purpose'].strip())<=240:
        raise ValueError('请写明观众在这个节拍发现什么。')
    if 'timeline' in output:
        timeline=verified(agent,output,'timeline','timeline_sha256')
        view=json.loads(timeline.read_text())
        slices=(view['picture'] if 'picture' in view else [
            {'timeline_frames':[round(item['timeline_in']*FPS),round(item['timeline_out']*FPS)]}
            for item in view['segments']])
        if not any(first<=span[0]<span[1]<=last for first,last in (i['timeline_frames'] for i in slices)):
            raise ValueError('定格复动需要同一镜头连续底片，请先选好原切点。')
    known={**spec,'media':str(source),'media_sha256':fingerprint(source)}
    if {'still','registration'} & spec.keys():
        cfg=spec.get('registration')
        if 'still' not in spec or not isinstance(cfg,dict) or cfg.keys()!={'still','video'}:
            raise ValueError('外部定格图须有四个与视频首帧对应的构图锚点。')
        points(cfg['still'],4)
        points(cfg['video'],4)
        picture=agent.personal_file(spec['still'])
        if picture.suffix.lower() not in {'.jpg','.jpeg','.png','.webp'}:
            raise ValueError('外部定格图需是已登记的图像。')
        known.update(still=str(picture),still_sha256=fingerprint(picture))
    known['render_revision']='single-frame-geometry/v2'
    if 'trace' in spec:
        trace=spec['trace']
        if (not isinstance(trace,dict) or not {'frame','frames','from','to'}<=trace.keys()
                or trace.keys()-{'frame','frames','from','to','occlusion'}
                or type(trace['frame']) is not int or type(trace['frames']) is not int
                or not 2<=trace['frames']<=7 or trace['frame']<spec['release']
                or trace['frame']+trace['frames']>span[1]-span[0]-5):
            raise ValueError('光迹须限于动作触发后短短几帧，并在纯实拍收镜前消退。')
        endpoints=points([trace['from'],trace['to']],2)
        if not .025<=float(np.linalg.norm(endpoints[0]-endpoints[1]))<=1.:
            raise ValueError('光迹需要两个可辨且位于画幅内的图形锚点。')
        if 'occlusion' in trace:
            points(trace['occlusion'],4)
    return known,[row['id']]


def texture(size, seed):
    w,h=size
    rng=np.random.default_rng(seed)
    noise=rng.normal(0,.35,(h,w)).astype(np.float32)
    coarse=cv2.resize(rng.normal(0,1,(max(2,h//42),max(2,w//42))).astype(np.float32),(w,h),
                      interpolation=cv2.INTER_CUBIC)
    y,x=np.ogrid[:h,:w]
    wash=cv2.GaussianBlur(coarse,(0,0),6)
    weave=(np.sin(x*2.67+y*.44)+np.sin(y*2.39-x*.52))*.37
    return noise,weave.astype(np.float32),wash


def stylize(frame, style, textures):
    grain,weave,wash=textures
    h,w=frame.shape[:2]
    small=cv2.resize(frame,(max(1,w//2),max(1,h//2)),interpolation=cv2.INTER_AREA)
    soft=cv2.bilateralFilter(small,7,33,6)
    grey=cv2.cvtColor(soft,cv2.COLOR_BGR2GRAY)
    if style=='oil':
        broad=cv2.pyrMeanShiftFiltering(soft,8,19,maxLevel=1)
        body=cv2.resize(cv2.addWeighted(soft,.45,broad,.55,0),(w,h),interpolation=cv2.INTER_CUBIC)
        result=body.astype(np.float32)*.95 + frame*.05
        result += (grain*1.7+weave*1.4+wash*.7)[:,:,None]
    elif style=='comic':
        ink=cv2.adaptiveThreshold(grey,255,cv2.ADAPTIVE_THRESH_GAUSSIAN_C,cv2.THRESH_BINARY,15,5)
        ink=cv2.resize(ink,(w,h),interpolation=cv2.INTER_LINEAR).astype(np.float32)/255
        body=cv2.resize(soft,(w,h),interpolation=cv2.INTER_CUBIC).astype(np.float32)
        bands=np.floor(body/15+.45)*15
        y,x=np.ogrid[:h,:w]
        lattice=np.cos(x*1.03+y*.78)*np.cos(y*1.03-x*.78)
        shade=(1-cv2.cvtColor(frame,cv2.COLOR_BGR2GRAY).astype(np.float32)/255)
        stipple=np.clip((lattice-.37)*11*shade,0,10)
        result=(bands*.89+body*.11)*(.39+.61*ink[:,:,None])-stipple[:,:,None]
        result+=grain[:,:,None]*1.6
    else:
        lab=cv2.cvtColor(frame,cv2.COLOR_BGR2LAB).astype(np.float32)
        lab[:,:,0]=lab[:,:,0]*.82+25
        lab[:,:,1]=128+(lab[:,:,1]-128)*.69+1.2
        lab[:,:,2]=128+(lab[:,:,2]-128)*.68+8.3
        body=cv2.cvtColor(np.uint8(np.clip(lab,0,255)),cv2.COLOR_LAB2BGR).astype(np.float32)
        flare=cv2.GaussianBlur(np.maximum(body[:,:,2]-182,0),(0,0),5)
        result=body+(grain*5.3+wash*2.9)[:,:,None]+flare[:,:,None]*np.array([.08,.11,.23],np.float32)
    return np.uint8(np.clip(result,0,255))


def perspective(reference, raw, registration):
    h,w=raw.shape[:2]
    source=points(registration['still'],4)*[reference.shape[1]-1,reference.shape[0]-1]
    target=points(registration['video'],4)*[w-1,h-1]
    source,target=(np.asarray(item,np.float32) for item in (source,target))
    if any(not cv2.isContourConvex(x) or cv2.contourArea(x)<.04*w*h for x in (source,target)):
        raise ValueError('四个构图锚点应按同一环绕顺序围出实质区域。')
    matrix=cv2.getPerspectiveTransform(source,target)
    if not np.isfinite(matrix).all() or abs(np.linalg.det(matrix))<1e-5:
        raise ValueError('图像和真实画面无法注册。')
    coverage=cv2.warpPerspective(np.full(reference.shape[:2],255,np.uint8),matrix,(w,h))
    if np.count_nonzero(coverage)<w*h*.955:
        raise ValueError('构图对位后边缘露空。需留出更多画面余量。')
    return cv2.warpPerspective(reference,matrix,(w,h),flags=cv2.INTER_CUBIC,
                               borderMode=cv2.BORDER_REFLECT_101)


def registered_to_motion(anchor, current, still, flow, grid):
    h,w=current.shape[:2]
    fw,fh=grid.shape[1],grid.shape[0]
    grey=lambda p: cv2.resize(cv2.cvtColor(p,cv2.COLOR_BGR2GRAY),(fw,fh),interpolation=cv2.INTER_AREA)
    backward=flow.calc(grey(current),grey(anchor),None)
    scale=np.array([w/fw,h/fh],np.float32)
    dense=cv2.resize(grid+backward,(w,h),interpolation=cv2.INTER_LINEAR)*scale
    return cv2.remap(still,dense,None,cv2.INTER_LINEAR,borderMode=cv2.BORDER_REFLECT_101)


def trace_layer(image, spec, index):
    phase=(index-spec['frame'])/spec['frames']
    if not 0<=phase<1:
        return image
    h,w=image.shape[:2]
    start,final=points([spec['from'],spec['to']],2)*[w-1,h-1]
    end=min(1.,.32+phase*.91)
    tail=max(0.,end-.33)
    core=np.zeros((h,w),np.float32)
    delta=final-start
    for n in range(9):
        a=start+delta*(tail+(end-tail)*n/9)
        b=start+delta*(tail+(end-tail)*(n+1)/9)
        cv2.line(core,tuple(np.rint(a).astype(int)),tuple(np.rint(b).astype(int)),
                 .12+n*.087,1+(n>5),cv2.LINE_AA)
    halo=cv2.GaussianBlur(core,(0,0),3.4)
    fine=cv2.GaussianBlur(core,(0,0),.69)
    alpha=max(0.,1.-phase**1.4)
    intensity=(fine*.51+halo*2.7)*alpha
    if 'occlusion' in spec:
        blocked=np.int32(points(spec['occlusion'],4)*[w-1,h-1])
        cv2.fillPoly(intensity,[blocked],0.)
    tinted=np.array([145,199,231],np.float32)
    return np.uint8(np.clip(image+(255-image.astype(np.float32))*(intensity[:,:,None]*tinted/255),0,255))


def smooth(value):
    value=np.clip(value,0.,1.)
    return value*value*(3-2*value)


def source_index(index, hold, release):
    if index<=hold:
        return 0
    if index>=release:
        return index
    t=(index-hold)/(release-hold)
    # Zero velocity at the held picture, exactly the original picture clock at release.
    return round((3*t*t-2*t*t*t)*release+(t*t*t-t*t)*(release-hold))


def render(source, request, out, width, height):
    cv2.setNumThreads(2)
    lo,hi=request['range']
    count=hi-lo
    seek=f'{lo/FPS:.9f}'
    size=f'{width}x{height}'
    start=out/'still.png'
    destination=out/'transition.mp4'
    rawsize=width*height*3
    state=texture((width,height),903)
    grid=np.dstack(np.meshgrid(np.arange(width//4,dtype=np.float32),np.arange(height//4,dtype=np.float32)))
    motion=cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_FAST)
    rr=['ffmpeg','-nostdin','-v','error','-xerror','-threads','2']
    duration=f'{count/FPS:.9f}'
    staging=out/'transition.part.mp4'
    origin=illustration=None
    raw_tail=0
    hold,release=request['hold'],request['release']
    buffered={}
    lowest=0
    with ExitStack() as stack:
        read=stack.enter_context(subprocess.Popen([*rr,'-ss',seek,'-i',str(source),'-an','-frames:v',str(count),
                    '-f','rawvideo','-pix_fmt','bgr24','-threads','2','pipe:1'],stdout=subprocess.PIPE))
        write=stack.enter_context(subprocess.Popen([*rr,'-y','-f','rawvideo','-pix_fmt','bgr24','-s',size,
                    '-r',str(FPS),'-i','pipe:0','-ss',seek,'-i',str(source),'-map','0:v:0','-map','1:a:0?',
                    '-t',duration,'-c:v','libx264','-crf','16','-preset','fast','-pix_fmt','yuv420p','-threads','2',
                    '-c:a','aac','-b:a','256k','-movflags','+faststart',str(staging)],stdin=subprocess.PIPE))
        stack.callback(read.kill)
        stack.callback(write.kill)
        for index in range(count):
            data=read.stdout.read(rawsize)
            if len(data)!=rawsize:
                raise ValueError(f'原片在目标的第 {index} 帧没有输出。')
            actual=np.frombuffer(data,np.uint8).reshape(height,width,3)
            if index==0:
                origin=actual.copy()
                if 'still' in request:
                    incoming=cv2.imread(str(request['still']))
                    if incoming is None:
                        raise ValueError('静态素材不能解码。')
                    illustration=perspective(incoming,origin,request['registration'])
                else:
                    illustration=stylize(origin,request['style'],state)
                if not cv2.imwrite(str(start),illustration):
                    raise ValueError('静态画层保存失败。')
            buffered[index]=actual
            native=source_index(index,hold,release)
            pose=buffered[native]
            while lowest<native:
                del buffered[lowest]
                lowest+=1
            if index<=hold:
                frame=illustration
            elif index<release:
                blend=(index-hold)/(release-hold)
                art=stylize(pose,request['style'],state)
                if 'still' in request and blend<.32:
                    paired=registered_to_motion(origin,pose,illustration,motion,grid)
                    art=cv2.addWeighted(paired,1-smooth(blend/.32),art,smooth(blend/.32),0)
                alpha=smooth(blend*1.28-.12+state[2]*.14)[:,:,None]
                frame=np.uint8(np.clip(art*(1-alpha)+pose*alpha,0,255))
            else:
                frame=pose
            if 'trace' in request:
                frame=trace_layer(frame,request['trace'],index)
            if index>=release and np.array_equal(frame,actual):
                raw_tail+=1
            write.stdin.write(frame.tobytes())
        write.stdin.close()
        if read.wait(timeout=15) or write.wait(timeout=60):
            raise RuntimeError('画层过渡导出失败。')
    if raw_tail<5:
        raise ValueError('出点没有足够的干净原始视频帧。')
    staging.replace(destination)
    return destination,start,raw_tail


def execute(agent, db, row, inputs, out):
    source=agent.personal_file(inputs['media'])
    if fingerprint(source)!=inputs['media_sha256']:
        raise ValueError('送入合成的原视频版本已改变。')
    if 'still' in inputs and fingerprint(agent.personal_file(inputs['still']))!=inputs['still_sha256']:
        raise ValueError('送入合成的静态图版本已改变。')
    stream=next(i for i in agent.probe(source)['streams'] if i['codec_type']=='video')
    video,image,tail=render(source,inputs,out,stream['width'],stream['height'])
    delivered=[i for i in agent.probe(video)['streams'] if i['codec_type']=='video'][0]
    if int(delivered['nb_frames'])!=inputs['range'][1]-inputs['range'][0]:
        raise ValueError('过渡改变镜头帧数。')
    receipt=out/'art-transition.json'
    evidence={'artifact':str(video),'artifact_sha256':fingerprint(video),'sha256':fingerprint(video),
              'still':str(image),'still_sha256':fingerprint(image),'input':inputs,'native_tail_frames':tail,
              'frames':int(delivered['nb_frames']),'effect':'illustration-to-motion','compute':'cpu'}
    write_receipt(receipt,evidence)
    return {**evidence,'proof':str(receipt),'proof_sha256':fingerprint(receipt)}
