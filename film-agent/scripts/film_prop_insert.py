"""Render an isolated object transformation from the outgoing take's actual surface."""
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

import cv2
import numpy as np

from film_continuity_skill import learned, select
from film_edges import write_receipt
from media_segments import fingerprint

FPS = 24


def command(args, **kwargs):
    return subprocess.run(args, check=True, capture_output=True, timeout=90, **kwargs).stdout


def load_frame(source, index):
    encoded = command(['ffmpeg','-nostdin','-v','error','-ss',f'{index/FPS:.9f}','-i',str(source),
        '-map','0:v:0','-frames:v','1','-threads','2','-c:v','png','-f','image2pipe','pipe:1'])
    frame = cv2.imdecode(np.frombuffer(encoded, np.uint8), cv2.IMREAD_COLOR)
    if frame is None:
        raise ValueError('无法取得已登记的原镜帧。')
    return frame


def mask_polygon(shape, points):
    result = np.zeros(shape, np.uint8)
    cv2.fillPoly(result, [np.asarray(points,np.int32)], 255, lineType=cv2.LINE_AA)
    return result


def take(frame, box):
    x, y, w, h = box
    if min(x,y) < 0 or min(w,h) < 96 or x+w > frame.shape[1] or y+h > frame.shape[0]:
        raise ValueError('微距裁取超出已登记底片。')
    return frame[y:y+h, x:x+w].copy()


def ease(x):
    y=np.clip(x,0.,1.)
    return y*y*(3.-2.*y)


def detail(frame, zoom=1., shift=(0.,0.)):
    h,w = frame.shape[:2]
    matrix=cv2.getRotationMatrix2D((w*.5,h*.5),0,zoom)
    matrix[:,2]+=shift
    image=cv2.warpAffine(frame,matrix,(w,h),flags=cv2.INTER_CUBIC,borderMode=cv2.BORDER_REFLECT_101)
    return cv2.resize(image,(1536,864),interpolation=cv2.INTER_CUBIC)


def heat_field(original, mask, position, seed):
    rows,cols=np.indices(mask.shape,dtype=np.float32)
    rng=np.random.default_rng(seed)
    variation=rng.normal(0,1,mask.shape).astype(np.float32)
    mottling=cv2.GaussianBlur(variation,(0,0),1.25)
    grit=variation*3.+mottling*7.
    ax,ay=position
    distance=np.hypot(cols-ax,(rows-ay)*1.16) + mottling*49.
    light=cv2.cvtColor(original,cv2.COLOR_BGR2GRAY).astype(np.float32)
    oxidized=np.clip(light*.68+94.+grit,0,223)
    white=np.stack((oxidized*.94,oxidized*.985,oxidized*1.015),axis=-1)
    # Fine fissures form on the object only. Edge wear follows the actual material matte.
    specks=np.where(rng.random(mask.shape)>.988,0,255).astype(np.uint8)
    _,regions=cv2.distanceTransformWithLabels(specks,cv2.DIST_L2,5,labelType=cv2.DIST_LABEL_PIXEL)
    seams=(regions!=np.roll(regions,1,axis=0))|(regions!=np.roll(regions,1,axis=1))
    seams=cv2.GaussianBlur(seams.astype(np.float32),(3,3),.32)
    return rows,cols,variation,distance,white,seams


def burning(original, mask, fields, t):
    from film_effect_scope import composite_protected_plate

    rows,cols,grain,distance,white,seams=fields
    oxidation=ease((t*94.-distance-9.)/29.)*.96
    warmed=white - (seams*27*ease((t-.56)/.54))[:,:,None]
    glint=np.exp(-((distance-t*104)/23.)**2)*ease(t/.15)*(1-ease((t-1.45)/.48))
    warmed+=glint[:,:,None]*np.array([5.,14.,27.],np.float32)
    fx=np.empty((*mask.shape,4),np.uint8)
    fx[:,:,:3]=np.uint8(np.clip(warmed,0,254))
    fx[:,:,3]=np.uint8(np.round(mask*oxidation))
    # The dry lighting pulse is inside the metal. The photographed body stays exact.
    return composite_protected_plate(original,fx,mask>0,mask==0)


def powder_assets(floor, seed):
    rng=np.random.default_rng(seed+1)
    h,w=floor.shape[:2]
    count=1350
    landing=np.column_stack((rng.normal(w*.52,w*.095,count),rng.normal(h*.68,h*.048,count)))
    born=rng.uniform(-.20,.98,count)
    height=landing[:,1]+rng.uniform(-.12*h,.2*h,count)
    flight=np.sqrt(height)*rng.uniform(.051,.074,count)
    offset=rng.normal(.02*w,w*.12,count)
    radius=rng.uniform(.10,.90,count)**1.25
    pigment=rng.uniform(114,199,count)
    paths=list(zip(landing,born,height,flight,offset,radius,pigment,strict=True))
    pile=np.zeros((h,w),np.float32)
    for (x,y),_,_,_,_,size,_ in paths:
        cv2.ellipse(pile,(round(x*8),round(y*8)),(max(1,round(size*10)),max(1,round(size*5))),
                    0,0,360,.44,-1,cv2.LINE_AA,shift=3)
    rough=cv2.GaussianBlur(pile,(0,0),1.8)
    pile=np.clip(.68*pile+2.1*rough,0,.76)
    return paths,pile


def dust(floor, assets, t):
    paths,pile=assets
    h,w=floor.shape[:2]
    progress=ease((t-.15)/1.26)
    shadow=cv2.GaussianBlur(pile,(0,0),1.3)*progress*.17
    base=floor.astype(np.float32)*(1.-shadow[:,:,None])
    deposit=np.minimum(pile*progress*.97,.86)[:,:,None]
    base=base*(1.-deposit)+np.array([153,165,177],np.float32)*deposit
    result=np.uint8(np.clip(base,0,255))
    for (end_x,end_y),born,height,flight,offset,size,pigment in paths:
        local=t-born
        if local < 0:
            continue
        z=min(1.,local/flight)
        x=end_x-offset*(1.-z)
        if z<1.:
            y=end_y-height*(1.-z*z)
            tail=max(.32, .7+1.3*z*z)
        elif local-flight<.27:
            bump=(local-flight)/.27
            y=end_y-(1-bump)**2*min(3.,size*z)
            tail=.54
        else:
            continue
        color=tuple(float(v) for v in (pigment*.94,pigment*.98,pigment))
        cv2.ellipse(result,(round(x*8),round(y*8)),(max(1,round(size*8)),max(1,round(size*8*tail))),
                    21 if z<1 else -7,0,360,color,-1,cv2.LINE_AA,shift=3)
    return result


def render(source, recipe, output):
    cv2.setNumThreads(2)
    frame=load_frame(source,recipe['anchor_frame'])
    material=take(frame,recipe['material_box'])
    floor=take(frame,recipe['ground_box'])
    mx,my,*_=recipe['material_box']
    matte=mask_polygon(material.shape[:2],[(x-mx,y-my) for x,y in recipe['metal']])
    if np.count_nonzero(matte)<1000 or np.count_nonzero(matte)>matte.size*.42:
        raise ValueError('金属保护范围需要精确贴合镣圈。')
    gx,gy=recipe['ignition']
    fields=heat_field(material,matte,(gx-mx,gy-my),recipe['seed'])
    ash=powder_assets(floor,recipe['seed'])
    cut=recipe['material_frames']
    fps=FPS
    partial=output.with_suffix('.part.mp4')
    with subprocess.Popen(['ffmpeg','-nostdin','-v','error','-y','-f','rawvideo','-pix_fmt','bgr24',
          '-s','1536x864','-r',str(fps),'-i','pipe:0','-c:v','libx264','-threads','2',
          '-preset','fast','-crf','16','-pix_fmt','yuv420p',
          '-colorspace','bt709','-color_trc','iec61966-2-1','-color_primaries','bt709','-color_range','tv',str(partial)],stdin=subprocess.PIPE) as encoder:
        for i in range(recipe['frames']):
            if i<cut:
                t=i/fps
                layer=burning(material,matte,fields,t)
                image=detail(layer,1.018+.06*ease(t/2.1),(-3*ease(t/2.),1.5*t))
            else:
                t=(i-cut)/fps
                layer=dust(floor,ash,t)
                settle=ease(t/1.1)
                image=detail(layer,1.08+.027*settle,(-2.8*settle,-1.4+1.7*settle))
            encoder.stdin.write(image.tobytes())
        encoder.stdin.close()
        if encoder.wait(timeout=90):
            raise RuntimeError('局部效果编码失败。')
    partial.replace(output)
    return int(np.count_nonzero(matte))


def submit_inputs(agent, db, project, inputs):
    from film_project import job, result, verified

    keys={'sound_revision','source_take','recipe'}
    if inputs.keys()!=keys:
        raise ValueError('需要声音修订版、上镜原片和物件变化的画面规格。')
    take=job(db,inputs['source_take'])
    audio=job(db,inputs['sound_revision'])
    if any(x['project']!=project or x['state']!='completed' for x in (take,audio)) or (
            take['kind'],audio['kind'])!=('render','film-sound-conform'):
        raise ValueError('只可复用同项目已经完成的镜头与混音。')
    source=verified(agent,result(audio))
    anchor=verified(agent,result(take),digest='sha256')
    recipe=agent.personal_file(inputs['recipe'])
    spec=json.loads(recipe.read_text())
    if (spec['frames']!=spec['target'][1]-spec['target'][0]
            or not 0<spec['material_frames']<spec['frames']<=144
            or spec['anchor_frame']!=spec['target'][0]-1):
        raise ValueError('微距插镜须紧接已选的上一帧，并覆盖等长的修复范围。')
    return {**inputs,'revision_sha256':fingerprint(source),'recipe_sha256':fingerprint(recipe),
            'take_sha256':fingerprint(anchor)},[take['id'],audio['id']]


def replace_at_shot_boundaries(agent, base, insert, target, total, output):
    first,last=target
    cmd=['ffmpeg','-nostdin','-v','error','-xerror']
    ffprobe=['ffprobe','-v','error','-select_streams','v:0']
    info=json.loads(command([*ffprobe,'-skip_frame','nokey','-show_entries',
        'frame=best_effort_timestamp_time','-of','json',str(base)]))
    keypoints={round(float(item['best_effort_timestamp_time'])*FPS) for item in info['frames']
               if 'best_effort_timestamp_time' in item}
    if not 0<first<last<total or not {first,last}<=keypoints:
        raise ValueError('定点免转码替换需要两个现成的原镜关键帧。')
    with TemporaryDirectory(dir=output.parent) as temp:
        folder=Path(temp)
        pattern=folder/'source-%d.mp4'
        a,b,c=(folder/f'source-{i}.mp4' for i in range(3))
        command([*cmd,'-i',str(base),'-map','0:v:0','-c:v','copy','-f','segment',
                 '-segment_times',f'{first/FPS:.9f},{last/FPS:.9f}','-segment_time_delta','0.00005',
                 '-reset_timestamps','1',str(pattern)])
        if [agent.frame_count(piece) for piece in (a,b,c,insert)]!=[first,last-first,total-last,last-first]:
            raise ValueError('分段包数量与实际剪辑点不一致。')
        concat=folder/'pieces.ffconcat'
        manifest=[(a,first),(insert,last-first),(c,total-last)]
        concat.write_text('ffconcat version 1.0\n'+''.join(
            f"file '{str(piece)}'\nduration {length/FPS:.9f}\n" for piece,length in manifest))
        command([*cmd,'-f','concat','-safe','0','-i',str(concat),'-i',str(base),
                 '-map','0:v:0','-map','1:a:0','-map','1:s?','-c','copy','-movflags','+faststart',str(output)])
    for edge in (first,last):
        def frame_hashes(path, start, count):
            data=command([*cmd,'-ss',f'{start/FPS:.9f}','-i',str(path),'-an','-frames:v',str(count),
                          '-threads','2','-f','framemd5','-']).decode()
            return [item.rsplit(',',1)[-1].strip() for item in data.splitlines() if not item.startswith('#')]
        start=edge-12 if edge==first else edge
        reference=frame_hashes(base,start,12)
        if len(reference)!=12 or reference!=frame_hashes(output,start,12):
            raise ValueError('换剪改变了相邻原镜的实际解码画格。')
    streams=lambda path: json.loads(command([*ffprobe,'-show_entries',
        'stream=duration,time_base,nb_frames','-of','json',str(path)]))['streams'][0]
    if streams(base)!=streams(output):
        raise ValueError('换剪改变了画面的时钟。')


def execute(agent, db, row, inputs, out):
    from film_project import job, result, verified

    base=verified(agent,result(job(db,inputs['sound_revision'])))
    recipe=agent.personal_file(inputs['recipe'])
    take=verified(agent,result(job(db,inputs['source_take'])),digest='sha256')
    if [fingerprint(x) for x in (base,recipe,take)]!=[inputs[x] for x in (
            'revision_sha256','recipe_sha256','take_sha256')]:
        raise ValueError('防漂移效果所绑定的原镜、混音或掩膜已改变。')
    spec=json.loads(recipe.read_text())
    skill=select(spec['capture'], learned_rules=learned(db,row['project']))
    if 'unmotivated-transformation' not in {x['id'] for x in skill['rules']}:
        raise ValueError('当前拍摄单没有触发已登记的物理变化规则。')
    from film_project import job
    from film_timeline_patch import package
    from film_timeline_access import align, native_index, validate_index

    sound=job(db,inputs['sound_revision'])
    mix=result(job(db,json.loads(sound['inputs'])['mix']))
    manifest=verified(agent,mix,'timeline','timeline_sha256')
    old_mix=json.loads(manifest.read_text())
    index=native_index(old_mix,agent.personal_file)
    total=index['frames']
    first,last=spec['target']
    outgoing=next((x for x in index['picture'] if x['timeline_frames'][1]==first),None)
    rejected=next((x for x in index['picture'] if x['timeline_frames']==[first,last]),None)
    if outgoing is None or rejected is None or outgoing['source_sha256']!=inputs['take_sha256']:
        raise ValueError('修复位置与实际原镜交界不符。')
    for span in index['protected']:
        if ('native_dialogue'==span['kind'] and span['timeline_frames'][0]<last
                and first<span['timeline_frames'][1]):
            raise ValueError('这个只改画面的插镜不能覆盖画内说话。')
    if agent.frame_count(base)!=total:
        raise ValueError('修订声音与原剪辑工程的帧数不同。')
    video=out/'prop-insert.mp4'
    area=render(base,spec,video)
    if agent.frame_count(video)!=spec['frames']:
        raise ValueError('效果插镜未能产生全部帧。')
    proof=out/'prop-insert.json'
    write_receipt(proof,{'routing':skill,'kind':'protected-object-detail',
                         'composition':'同一底片的镣圈微距与实景地面，用重力和灰粒接镜',
                         'preserve':spec['preserve'],'target':spec['target'],'source':inputs,
                         'effect_mask_pixels':area,'frames':spec['frames'],'sha256':fingerprint(video)})
    specification={'method':'pickup','timeline_frames':spec['target'],'source_frames':[0,spec['frames']]}
    final=out/'revised.mp4'
    staging=out/'revised.part.mp4'
    replace_at_shot_boundaries(agent,base,video,spec['target'],total,staging)

    def audio_packets(path):
        return command(['ffmpeg','-nostdin','-v','error','-i',str(path),'-map','0:a:0',
                        '-c:a','copy','-f','hash','-hash','sha256','-']).decode().strip()

    if audio_packets(base)!=audio_packets(staging) or agent.frame_count(staging)!=total:
        raise ValueError('定点换剪改变了整片帧数或已经验收的音轨。')
    staging.replace(final)
    picture=[*align(index['picture'],0,first,0),{'timeline_frames':[first,last],
             'source_frames':[0,spec['frames']],'source_locator':str(video),
             'source_sha256':fingerprint(video),'method':'protected-object-detail'},
             *align(index['picture'],last,total,last)]
    revised={**index,'picture':picture,'media_sha256':fingerprint(final),
             'parent_media_sha256':fingerprint(base),'audio_packets':audio_packets(base)}
    validate_index(revised,total)
    timeline=out/'timeline.json'
    write_receipt(timeline,revised)
    archive=package(base,video,specification,(1536,864),total,out,timeline)
    return {'artifact':str(final),'artifact_sha256':fingerprint(final),'frames':total,
            'insert':str(video),'insert_sha256':fingerprint(video),'replaced_frames':spec['target'],
            'proof':str(proof),'proof_sha256':fingerprint(proof),'preserved_audio_packets':True,
            'timeline':str(timeline),'timeline_sha256':fingerprint(timeline),
            'unchanged_decoded_boundary_frames':24,
            'edit_project':str(archive),'edit_project_sha256':fingerprint(archive),
            'continuity_skill':skill}


def bind_reframe(agent,db,project,inputs):
    from film_project import job, result, verified

    if inputs.keys()!={'prior','views'}:
        raise ValueError('接镜取景需要已剪入的物件效果与连续视图。')
    old=job(db,inputs['prior'])
    if (old['project']!=project or old['state']!='completed'
            or old['kind'] not in {'film-prop-insert','film-prop-reframe'}):
        raise ValueError('取景须接续同一影片的已完成换剪。')
    before=result(old)
    source=verified(agent,before)
    views=inputs['views']
    cursor=0
    for view in views:
        first,last=view['frames']
        x,y,w,h=view['crop']
        if (not all(type(v) is int for v in (first,last,x,y,w,h)) or first!=cursor
                or not first<last<=144 or not all(v%2==0 for v in (x,y,w,h))
                or min(x,y)<0 or min(w,h)<300 or w*9!=h*16 or x+w>1536 or y+h>864):
            raise ValueError('视图需要完整覆盖原镜，裁区须为偶数像素的原画幅。')
        cursor=last
    if not views or all(view['crop']==[0,0,1536,864] for view in views):
        raise ValueError('需要至少一个避开错误足部的局部视图。')
    return {**inputs,'base_sha256':fingerprint(source),'reframe_frames':cursor},[old['id']]


def execute_reframe(agent,db,row,inputs,out):
    from film_captions import caption_rows, write_captions, FONT_FILE
    from film_project import job, result, verified
    from film_timeline_access import align, validate_index
    from film_timeline_patch import package

    old=job(db,inputs['prior'])
    prior=result(old)
    edited=verified(agent,prior)
    if fingerprint(edited)!=inputs['base_sha256']:
        raise ValueError('上一版成片已经变化。')
    source_job=old
    while source_job['kind']=='film-prop-reframe':
        source_job=job(db,result(source_job)['basis'])
    previous_inputs=json.loads(source_job['inputs'])
    sound=job(db,previous_inputs['sound_revision'])
    body=job(db,json.loads(sound['inputs'])['mix'])
    original=verified(agent,result(body))
    timeline=json.loads(verified(agent,result(body),'timeline','timeline_sha256').read_text())
    req=json.loads(verified(agent,json.loads(body['inputs']),'request','request_sha256').read_text())
    start=prior['replaced_frames'][1]
    stop=start+inputs['reframe_frames']
    continued=[seg for seg in timeline['segments'] if round(seg['timeline_in']*24)==start]
    if (len(continued)!=1 or round(continued[0]['timeline_out']*24)!=stop
            or continued[0].get('native_dialogue')):
        raise ValueError('接镜的原始单镜时间范围或对白状态不符。')
    captioned=job(db,json.loads(sound['inputs'])['captioned'])
    captions=verified(agent,result(captioned),'captions','captions_sha256')
    begin,end=start/24,stop/24
    dialogue=[(max(lo,begin)-begin,min(hi,end)-begin,text,style)
              for lo,hi,text,style in caption_rows(agent,{'timeline':timeline,'plan':req['plan']})
              if lo<end and hi>begin]
    write_captions(dialogue,out/'pickup.srt',out/'pickup.ass')
    fonts=agent.personal_file(agent.ROOT/'inputs'/'film-fonts'/FONT_FILE).parent
    count=len(inputs['views'])
    split=f'[0:v]split={count}'+''.join(f'[in{i}]' for i in range(count))
    filters=[split] if count>1 else []
    for i,s in enumerate(inputs['views']):
        lo,hi=s['frames']
        x,y,w,h=s['crop']
        head=f'[in{i}]' if count>1 else '[0:v]'
        filters.append(f'{head}trim=start_frame={lo}:end_frame={hi},setpts=PTS-STARTPTS,'
                       f'crop={w}:{h}:{x}:{y},scale=1536:864:flags=lanczos,setsar=1[v{i}]')
    labels=''.join(f'[v{i}]' for i in range(count))
    joined=f'{labels}concat=n={count}:v=1:a=0,' if count>1 else labels
    filters.append(f'{joined}ass=pickup.ass:fontsdir={fonts}[v]')
    pickup=out/'pickup.mp4'
    command(['ffmpeg','-v','error','-xerror','-nostdin','-filter_complex_threads','2','-threads','2',
        '-ss',f'{begin:.9f}','-t',f'{end-begin:.9f}','-i',str(original),'-filter_complex',';'.join(filters),
        '-map','[v]','-an','-r','24','-pix_fmt','yuv420p','-c:v','libx264','-preset','fast','-crf','16',
        '-colorspace','bt709','-color_trc','iec61966-2-1','-color_primaries','bt709','-color_range','tv',
        '-threads','3',str(pickup)],cwd=out)
    final=out/'revised.mp4'
    pending=out/'revised.part.mp4'
    total=prior['frames']
    replace_at_shot_boundaries(agent,edited,pickup,[start,stop],total,pending)

    def audio(path):
        return command(['ffmpeg','-v','error','-nostdin','-i',str(path),'-map','0:a:0',
                        '-c:a','copy','-f','hash','-hash','sha256','-']).decode().strip()

    if audio(pending)!=audio(edited) or agent.frame_count(pending)!=total:
        raise ValueError('接镜取景改变了音轨或整片时钟。')
    pending.replace(final)
    parent_index=json.loads(verified(agent,prior,'timeline','timeline_sha256').read_text())
    published_srt=out/'captions.srt'
    published_srt.write_bytes(captions.read_bytes())
    data={**parent_index,'media_sha256':fingerprint(final),'parent_media_sha256':fingerprint(edited),
          'picture':[*align(parent_index['picture'],0,start,0),{'timeline_frames':[start,stop],
             'source_frames':[0,stop-start],'source_locator':str(pickup),'source_sha256':fingerprint(pickup),
             'method':'pickup-detail-retain-contact'},*align(parent_index['picture'],stop,total,stop)]}
    validate_index(data,total)
    index=out/'timeline.json'
    write_receipt(index,data)
    prev_package=verified(agent,prior,'edit_project','edit_project_sha256')
    specification={'method':'pickup','timeline_frames':[start,stop],'source_frames':[0,stop-start]}
    archive=package(edited,pickup,specification,(1536,864),total,out,index,prev_package)
    proof=out/'reframe.json'
    write_receipt(proof,{'parent':old['id'],'actual_pickup_window':[start,stop],
        'views':inputs['views'],'preserve':'用原镜素材保留触点、持物与动作结果',
        'subtitle_line_count':len(dialogue),'audio_packets':audio(final),'new_h3':False})
    return {'artifact':str(final),'artifact_sha256':fingerprint(final),'frames':total,
            'proof':str(proof),'proof_sha256':fingerprint(proof),
            'timeline':str(index),'timeline_sha256':fingerprint(index),
            'edit_project':str(archive),'edit_project_sha256':fingerprint(archive),
            'captions':str(published_srt),'captions_sha256':fingerprint(published_srt),
            'basis':old['id'],'insert_job':source_job['id'],'replaced_frames':[prior['replaced_frames'][0],stop],
            'preserved_audio_packets':True,'continuity_skill':prior['continuity_skill']}
