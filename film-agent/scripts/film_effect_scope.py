"""Prevent an optical detail insert from exposing a protected actor or costume region."""
import json
import math
import subprocess

import numpy as np


def validate_detail_crop(width, height, crop, protected):
    if not protected:
        raise ValueError('道具特写须绑定必须避开的实际画面范围。')
    rectangles = [crop, *protected]
    for rect in rectangles:
        if (not isinstance(rect, (tuple, list)) or len(rect)!=4
                or any(type(value) is not int for value in rect)):
            raise ValueError('合成范围须使用已量测的源像素矩形。')
        x,y,w,h=rect
        if x<0 or y<0 or w<=0 or h<=0 or x+w>width or y+h>height:
            raise ValueError('合成范围超过底片。')
    x,y,w,h=crop
    if any(x<px+pw and px<x+w and y<py+ph and py<y+h for px,py,pw,ph in protected):
        raise ValueError('道具特写覆盖了必须保留的人体或服装区域。请换构图或使用隔离画层。')
    if any(value%2 for value in crop):
        raise ValueError('YUV 道具特写使用偶数像素边界。')
    return crop


def extract_detail(source, destination, *, size, crop, protected, first_frame, last_frame, fps=24):
    """A verified, isolated crop changes only framing, with zero diffusion of any pixel."""
    width,height=size
    x,y,w,h=validate_detail_crop(width,height,crop,protected)
    if (type(first_frame) is not int or type(last_frame) is not int
            or not 0 <= first_frame < last_frame or not math.isfinite(fps) or fps <= 0):
        raise ValueError('素材须有完整的真实帧范围。')
    picture=f'trim=start_frame={first_frame}:end_frame={last_frame},setpts=PTS-STARTPTS,crop={w}:{h}:{x}:{y},'
    picture+=f'scale={width}:{height}:flags=lanczos,setsar=1'
    subprocess.run(['ffmpeg','-nostdin','-v','error','-xerror','-y','-threads','2','-i',str(source),
        '-map','0:v:0','-an','-vf',picture,'-r',str(fps),'-c:v','libx264','-preset','fast',
        '-crf','17','-pix_fmt','yuv420p','-threads','3',str(destination)],
        check=True,capture_output=True,timeout=140)



def composite_protected_plate(plate, rgba, change_mask, protected_mask):
    if (plate.ndim!=3 or plate.shape[-1]!=3 or rgba.shape!=(*plate.shape[:-1],4)
            or plate.dtype!=np.uint8 or rgba.dtype!=np.uint8
            or change_mask.shape!=plate.shape[:2] or protected_mask.shape!=plate.shape[:2]
            or change_mask.dtype!=np.bool_ or protected_mask.dtype!=np.bool_
            or not protected_mask.any()):
        raise ValueError('合成须绑定同一画幅、同一帧的底片、效果和保护遮罩。')
    affected=rgba[:,:,3]>0
    if np.any(affected & (~change_mask | protected_mask)):
        raise ValueError('效果越过可变范围或盖住人体、服装、手部等受保护像素。')
    output=plate.copy()
    alpha=rgba[affected,3:4].astype(np.float32)/255
    output[affected]=np.rint(plate[affected]*(1-alpha)+rgba[affected,:3]*alpha).astype(np.uint8)
    return output


def overlay_frames(path):
    """Matroska does not generally publish nb_frames as stream metadata."""
    probe=subprocess.run(['ffprobe','-v','error','-select_streams','v:0','-count_frames',
        '-show_entries','stream=nb_read_frames','-of','json',str(path)],
        check=True,capture_output=True,timeout=35)
    return int(json.loads(probe.stdout)['streams'][0]['nb_read_frames'])


def render_overlay(agent, inputs, out):
    """Composite synchronized RGBA and label videos on an immutable, moving cut."""
    from contextlib import ExitStack
    from media_segments import fingerprint
    from film_edges import write_receipt

    plate,effect,labels = (agent.personal_file(inputs[key]) for key in ('plate','rgba','labels'))
    for key,path in zip(('plate','rgba','labels'),(plate,effect,labels),strict=True):
        if fingerprint(path) != inputs['versions'][key]:
            raise ValueError(f'合成输入 {key} 已变化。')
    width,height,frames = inputs['geometry']
    rate='24'
    destination=out/'protected-effect.mkv'
    temporary=out/'protected-effect.in-progress.mkv'
    filters={'plate':('rgb24',3), 'rgba':('rgba',4), 'labels':('gray',1)}
    paths={'plate':plate,'rgba':effect,'labels':labels}
    ffmpeg=['ffmpeg','-nostdin','-v','error','-xerror','-threads','2']
    unchanged=affected=0
    with ExitStack() as stack:
        readers={}
        for key,(fmt,_) in filters.items():
            process=stack.enter_context(subprocess.Popen([*ffmpeg,'-i',str(paths[key]),'-an',
                '-map','0:v:0','-pix_fmt',fmt,'-threads','2','-f','rawvideo','pipe:1'],stdout=subprocess.PIPE))
            stack.callback(process.kill)
            readers[key]=process
        writer=stack.enter_context(subprocess.Popen([*ffmpeg,'-y','-f','rawvideo','-pix_fmt','rgb24',
            '-s',f'{width}x{height}','-r',rate,'-i','pipe:0','-i',str(plate),
            '-map','0:v:0','-map','1:a:0?','-c:a','copy','-c:v','ffv1','-pix_fmt','bgr0','-threads','2',str(temporary)],
            stdin=subprocess.PIPE))
        stack.callback(writer.kill)
        try:
            for frame in range(frames):
                decoded={}
                for key,(_,channels) in filters.items():
                    count=width*height*channels
                    raw=readers[key].stdout.read(count)
                    if len(raw)!=count:
                        raise ValueError(f'{key} 缺少第 {frame} 帧。')
                    decoded[key]=np.frombuffer(raw,dtype=np.uint8).reshape(height,width,channels)
                base,fx,mask=(decoded[key] for key in ('plate','rgba','labels'))
                mask=mask[:,:,0]
                if not np.isin(mask,(0,128,255)).all() or not (mask==255).any():
                    raise ValueError(f'第 {frame} 帧保护图无效。标签只允许 0、128、255。')
                result=composite_protected_plate(base,fx,mask==128,mask==255)
                unchanged += int((mask!=128).sum())
                affected += int((fx[:,:,3]>0).sum())
                writer.stdin.write(result.tobytes())
            if any(source.stdout.read(1) for source in readers.values()):
                raise ValueError('素材数量或帧跨度超出登记范围。')
            for source in readers.values():
                if source.wait(timeout=15)!=0:
                    raise ValueError('合成素材不能完整解码。')
            writer.stdin.close()
            if writer.wait(timeout=30)!=0:
                raise ValueError('无损保护底片编码失败。')
        except BaseException:
            for process in [writer,*readers.values()]:
                process.kill()
            raise
    if not affected:
        raise ValueError('效果层为空，尚未实现声明的画面变化。')
    if overlay_frames(temporary)!=frames:
        raise ValueError('合成底片的输出帧数改变。')
    temporary.replace(destination)
    proof=out/'protected-effect.json'
    evidence={'artifact':str(destination),'artifact_sha256':fingerprint(destination),
              'frames':frames,'approved_mask_pixels_written':affected,'unchanged_pixels_outside_allowed':unchanged,
              'inputs':inputs['versions']}
    write_receipt(proof,evidence)
    return {**evidence,'proof':str(proof),'proof_sha256':fingerprint(proof)}


def bind_overlay(agent, inputs):
    from fractions import Fraction
    from media_segments import fingerprint

    keys=('plate','rgba','labels')
    if set(inputs)!=set(keys):
        raise ValueError('保护层合成需要同帧的干净底片、RGBA 效果和标签视频。')
    geometry=[]
    bound={}
    for key in keys:
        path=agent.personal_file(inputs[key])
        stream=next(x for x in agent.probe(path)['streams'] if x['codec_type']=='video')
        frames=overlay_frames(path)
        if Fraction(stream['avg_frame_rate'])!=24 or not 1 <= frames <= 288:
            raise ValueError('保护层合成仅处理同时长的连续 24 fps 素材，单段最多 12 秒。')
        geometry.append((stream['width'],stream['height'],frames))
        bound[key]=str(path)
        pixel_format=stream['pix_fmt']
        if key=='rgba' and not pixel_format.startswith(('rgba','argb','bgra','abgr','yuva','gbrap')):
            raise ValueError('特效视频必须实际携带 alpha。')
        if key=='labels' and pixel_format!='gray':
            raise ValueError('保护标签视频需要无损灰度像素，不能用 YUV 彩色遮罩代替。')
    if len(set(geometry))!=1:
        raise ValueError('底片、效果和追踪标签应对齐逐帧构图。')
    return {**bound,'geometry':list(geometry[0]),
            'versions':{key:fingerprint(agent.personal_file(bound[key])) for key in bound}}
