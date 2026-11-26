"""Let the director author and reuse version-bound short-form compositing programs."""
from contextlib import contextmanager
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import subprocess

from film_edges import write_receipt
from film_project import job, result, verified
from film_edge_repair import sample
from film_media_tools import canonical
from media_segments import fingerprint

FPS = 24
CONTRACT = 'creative-composite/v2'
OPS = {
    'wash': '纸面式双色压缩，参数 rgb 为暗部着色，局部亮暗仍由底片决定。',
    'print': '明显的限色印刷：保持原轮廓，用纸色和暗墨产生简洁的明暗色阶。rgb 为纸色。',
    'soft': '减少微细纹理，保留可辨人脸、手和物件外轮廓；rgb 是扩散染色。',
    'ink': '原帧边缘的柔和线描，参数 rgb 为线色。有力度时用细线区分轮廓。',
    'paper': '低反差纤维和细颗粒，参数 rgb 为纸材颜色。',
    'glow': '原帧亮部的扩散，参数 rgb 为光晕色。',
    'saturation': '普通颜色逐渐偏向参数 rgb 的色相邻域，保留本来亮暗。',
    'frame-edge': '从画幅边缘进入画面的低调色层，参数 rgb 为边缘颜色。',
}
KINDS = {'render','film-prop-insert','film-art-transition','film-mix'}


class CreativeTrialRejected(ValueError):
    pass


def media(agent, db, project, request):
    if not isinstance(request,dict) or set(request)!={'job','frames'}:
        raise ValueError('导演试剪须绑定本片的一段真实素材。')
    row=job(db,request['job'])
    if (row['project']!=project or row['kind'] not in KINDS or row['state']!='completed'):
        raise ValueError('只可使用当前项目已完成的画面。')
    value=result(row)
    source=verified(agent,value,digest='sha256' if row['kind']=='render' else 'artifact_sha256')
    if frame_count:=value.get('frames'):
        expected=frame_count
    else:
        expected=None
    stream=next(x for x in agent.probe(source)['streams'] if x['codec_type']=='video')
    first,last=request['frames']
    if (type(first) is not int or type(last) is not int or not 0<=first<last<=int(stream['nb_frames'])
            or not 42<=last-first<=108 or stream['avg_frame_rate']!=f'{FPS}/1'
            or expected is not None and expected!=int(stream['nb_frames'])):
        raise ValueError('选一段 42 至 108 帧的真实 24fps 素材。')
    if 'timeline' in value:
        timeline=verified(agent,value,'timeline','timeline_sha256')
        index=json.loads(timeline.read_text())
        spans=([part['timeline_frames'] for part in index['picture']] if 'picture' in index else
               [[round(part['timeline_in']*FPS),round(part['timeline_out']*FPS)] for part in index['segments']])
        if not any(lo<=first and last<=hi for lo,hi in spans):
            raise ValueError('创作试剪须落在同一连续底片内。')
    return {'source_job':row['id'],'path':str(source),'sha256':fingerprint(source),'frames':[first,last],
            'width':stream['width'],'height':stream['height']}


def bind(agent, db, project, inputs):
    if (inputs.keys()-{'source','intent','holdout'} or not {'source','intent'}<=inputs.keys()
            or not isinstance(inputs['intent'],str) or not 6<=len(inputs['intent'].strip())<=220):
        raise ValueError('输入是一句导演意图与源镜。初次登记还可提供一段独立的复验素材。')
    source=media(agent,db,project,inputs['source'])
    bound={'source':source,'intent':inputs['intent'].strip(),'version':CONTRACT}
    if 'holdout' in inputs:
        held=media(agent,db,project,inputs['holdout'])
        if source['sha256']==held['sha256']:
            raise ValueError('复验底片需来自另一条实拍。')
        bound['holdout']=held
    return bound,[item['source_job'] for item in (bound['source'],bound.get('holdout')) if item]


def check_program(program):
    if not isinstance(program,dict) or set(program)!={'layers'} or not isinstance(program['layers'],list) or not 1<=len(program['layers'])<=5:
        raise ValueError('工具程序须有一至五个明确的画层。')
    for layer in program['layers']:
        if (not isinstance(layer,dict) or set(layer)!={'op','rgb','envelope'}
                or not isinstance(layer['op'],str) or layer['op'] not in OPS
                or not isinstance(layer['rgb'],list) or len(layer['rgb'])!=3
                or any(type(x) is not int or not 0<=x<=255 for x in layer['rgb'])):
            raise ValueError('图层需使用已登记算子及三个合法的 RGB 值。')
        envelope=layer['envelope']
        if (not isinstance(envelope,list) or not 2<=len(envelope)<=6 or any(
                not isinstance(pair,list) or len(pair)!=2 or any(
                    type(x) not in (int,float) or not math.isfinite(x) or not 0<=x<=1 for x in pair)
                for pair in envelope)):
            raise ValueError('每层的时间曲线需要多组合法的时间和强度值。')
        times=[pair[0] for pair in envelope]
        if (times[0]!=0 or any(a>=b for a,b in zip(times,times[1:])) or times[-1]>.83 or envelope[-1][1]!=0
                or not any(pair[1]>0 for pair in envelope)):
            raise ValueError('时间曲线须递增，从零时刻起，以清楚的纯底片收镜。')
    return program


def tool_hash(program):
    return sha256(canonical([CONTRACT,program]).encode()).hexdigest()[:28]


def registry(root):
    return root/'tool-reviews'/'creative-tools'


def catalog(root):
    entries={}
    for path in sorted(registry(root).glob('*.json')):
        data=json.loads(path.read_text())
        if data['contract']!=CONTRACT or tool_hash(check_program(data['program']))!=path.stem:
            raise ValueError(f'创作工具登记无法校验 {path.stem}')
        if len({v['source_sha256'] for v in data['validation']})<2 or not all(r['passed'] for r in data['review']):
            raise ValueError(f'创作工具缺少双素材复验 {path.stem}')
        entries[path.stem]=data
    return entries


@contextmanager
def director_gateway(agent):
    old=os.environ['MORPHO_STORY_RUNTIME']
    os.environ['MORPHO_STORY_RUNTIME']='dsw'
    try:
        agent.configure_text()
        yield
    finally:
        os.environ['MORPHO_STORY_RUNTIME']=old


def effect(original, layer, strength, fibres, edge_mask):
    import cv2
    import numpy as np

    rgb=np.asarray(layer['rgb'][::-1],np.float32)/255
    y=cv2.cvtColor(original,cv2.COLOR_BGR2GRAY)
    colour=original
    op=layer['op']
    if op=='wash':
        grain=y[...,None]
        colour=(grain*.82+.085)*(rgb*.58+.42) + (1-grain)*(rgb*.12)
        colour=original*.34+colour*.66
    elif op=='print':
        adapted=np.clip((y-.045)*1.23,0,1)
        values=np.floor(adapted*7+.38)/7
        adapted=(values*.65+adapted*.35)[...,None]
        dark=.11+rgb*.12
        colour=(dark+(rgb*.86+.13-dark)*adapted)*.95+original*.05
    elif op=='soft':
        low=cv2.bilateralFilter(original,9,.15,6.)
        colour=low*.91+rgb*.09
    elif op=='ink':
        blurred=cv2.GaussianBlur(y,(0,0),1.05)
        high=np.clip(np.abs(y-blurred)*8,0,.5)
        colour=original*(1-high[...,None]) + rgb*high[...,None]
    elif op=='paper':
        colour=original*.91+rgb*.09+fibres[...,None]*.10
    elif op=='glow':
        soft=cv2.GaussianBlur(np.maximum(y-.53,0),(0,0),5)
        colour=original+soft[...,None]*rgb*.65
    elif op=='saturation':
        colour=original*.14+y[...,None]*.72+rgb*.14
    elif op=='frame-edge':
        colour=original*(1-edge_mask[...,None]*.45)+rgb*edge_mask[...,None]*.45
    return original*(1-strength)+colour*strength


def command(args):
    return subprocess.check_output(args,stderr=subprocess.STDOUT,timeout=75)


def render(agent, source, program, folder):
    from contextlib import ExitStack
    import cv2
    import numpy as np

    path=agent.personal_file(source['path'])
    if fingerprint(path)!=source['sha256']:
        raise ValueError('实剪底片已改变。')
    first,last=source['frames']
    frames=last-first
    w,h=source['width'],source['height']
    span=f'{first/FPS:.9f}'
    cv2.setNumThreads(2)
    folder.mkdir(parents=True,exist_ok=True)
    video=folder/'preview.mp4'
    staging=folder/'preview.part.mp4'
    y,x=np.ogrid[-1:1:complex(h),-1:1:complex(w)]
    fibres=(np.sin((x*.18+y)*h*1.01)+np.sin((x-y*.11)*w*.57))*.10
    edge_mask=np.clip((np.sqrt(x*x+y*y)-.45)*1.1,0,1)
    curves=[np.interp(np.linspace(0,1,frames), *np.asarray(layer['envelope']).T) for layer in program['layers']]
    ff=['ffmpeg','-nostdin','-v','error','-xerror','-threads','2']
    unchanged=0
    effect_max=0.
    with ExitStack() as stack:
        reader=stack.enter_context(subprocess.Popen([*ff,'-ss',span,'-i',str(path),'-an','-frames:v',
            str(frames),'-f','rawvideo','-pix_fmt','bgr24','-threads','2','pipe:1'],stdout=subprocess.PIPE))
        writer=stack.enter_context(subprocess.Popen([*ff,'-y','-f','rawvideo','-pix_fmt','bgr24',
            '-s',f'{w}x{h}','-r',str(FPS),'-i','pipe:0','-ss',span,'-i',str(path),'-map','0:v:0',
            '-map','1:a:0','-t',f'{frames/FPS:.9f}','-c:v','libx264','-pix_fmt','yuv420p','-preset','veryfast',
            '-crf','16','-threads','2','-c:a','aac','-b:a','192k',str(staging)],stdin=subprocess.PIPE))
        stack.callback(reader.kill)
        stack.callback(writer.kill)
        for i in range(frames):
            data=reader.stdout.read(w*h*3)
            if len(data)!=w*h*3:
                raise ValueError(f'实剪底片无法读取到第 {i} 帧。')
            raw=np.frombuffer(data,np.uint8).reshape(h,w,3)
            if not any(c[i]>0 for c in curves):
                composed=raw
                unchanged+=1
            else:
                unchanged=0
                plan=raw.astype(np.float32)/255
                for layer,curve in zip(program['layers'],curves,strict=True):
                    if curve[i]>0:
                        plan=effect(plan,layer,float(curve[i]),fibres,edge_mask).astype(np.float32)
                composed=np.uint8(np.clip(np.rint(plan*255),0,255))
                effect_max=max(effect_max,float(np.abs(raw.astype(np.float32)-composed).mean()))
            writer.stdin.write(composed.tobytes())
        writer.stdin.close()
        if reader.wait(timeout=15) or writer.wait(timeout=60):
            raise RuntimeError('导演创作效果未能渲染。')
    tracks=agent.probe(staging)['streams']
    video_stream=next(x for x in tracks if x['codec_type']=='video')
    if int(video_stream['nb_frames'])!=frames or unchanged<7 or not any(x['codec_type']=='audio' for x in tracks):
        raise ValueError('渲染缺少现场收镜、原时长或音轨。')
    if effect_max<4:
        raise CreativeTrialRejected(f'全段最大平均像素变化 {effect_max:.2f}，需要更可辨的变化。')
    staging.replace(video)
    return {'media':str(video),'sha256':fingerprint(video),'source_sha256':source['sha256'],
            'source_frames':source['frames'],'frames':frames,'unchanged_native_tail':unchanged,
            'max_recipe_pixel_change':round(effect_max,2),'frame_clock':'one-to-one source; no time remap'}


def shots(source, frames):
    first=source['frames'][0]
    return [sample(source['path'],(first+i)/FPS) for i in frames]


def ask_director(agent, source, intent, inventory, previous=None):
    from local_story_gateway import MODEL, generate_json

    count=source['frames'][1]-source['frames'][0]
    points=[0,count//3,2*count//3,count-1]
    prompt=('你是电影剪辑导演。依据真实顺序画面读懂这句导演意图，自行决定是否需要设计新的小工具。'
            '可以 author 编写新程序；若登记库中已有适用工具则 reuse 并给工具标识；不适合任何处理可 plain 并指出条件。'
            '只写一种选择。不要把画面未提供的情节或动作当成事实。不能凭空增加人物、物件、文字或改变动作时间。'
            '程序由你安排算子顺序和每层的持续时序。envelope 是 [区间比例, 强度] 对。末点不迟于 0.83 且强度为 0。'
            '如意图要求观众立即感觉明显的画面状态，主导画层要在首段产生足以一眼辨别的变化，保住表情、手势、道具和光源层次。'
            '返回 JSON，包含 route、observation（看见的动作）、reason（导演理由）、why_this_timing（变化对应的表演）。'
            'author 加 name、use_when、avoid_when、program:{layers:[{op,rgb:[r,g,b],envelope:[[时间,强度],…]}]}；'
            'reuse 加 tool_id。'
            +canonical({'意图':intent,'帧在镜头中的位置':points, '可编程操作':OPS,'已登记工具':inventory,
                        '上次试剪的证据':previous}))
    with director_gateway(agent):
        return generate_json(prompt,2000,images=shots(source,points),model=MODEL)


def review(agent, cases, intent):
    from local_story_gateway import MODEL, generate_json

    pictures=[]
    labels=[]
    for source,rendered in cases:
        frames=rendered['frames']
        points=[0,frames//3,frames-2]
        labels.append(points)
        candidate={'frames':[0,frames],'path':rendered['media']}
        for point in points:
            pictures.extend(shots(source,[point])+shots(candidate,[point]))
    prompt=('独立审片。输入每两张是一对，先原片再试剪。依据画面判定，先说能看见的变化和保持的动作。'
            '如果只是变黄或画面变脏，或者遮住重要动作，道具和脸难辨，不算实现创作意图。'
            '检查片尾是否回到原来画面。静帧不足以证明声音听感；帧和音轨由程序另核。'
            '返回 JSON {"results":[{"passed":true或false,"visible":"具体画面证据与时点",'
            '"intent":"是否以及为何读得到意图","limit":"该方法何时不适用"}]}，每组素材一条。'
            +canonical({'原导演意图':intent,'逐素材原片/试剪帧时点':labels}))
    with director_gateway(agent):
        answer=generate_json(prompt,1600,images=pictures,model=MODEL)
    rows=answer.get('results')
    if (not isinstance(rows,list) or len(rows)!=len(cases) or any(
            type(r.get('passed')) is not bool or any(not isinstance(r.get(k),str) or not r[k].strip()
            for k in ('visible','intent','limit')) for r in rows)):
        raise ValueError('独立审片须逐底片提交可核对的画面判断。')
    return rows


def execute(agent, db, row, inputs, out):
    available=catalog(agent.ROOT)
    inventory=[{key:value[key] for key in ('id','name','intent','use_when','avoid_when')}
               for value in available.values()]
    source,intent=inputs['source'],inputs['intent']
    feedback=None
    for trial in range(2):
        stage=out/f'trial-{trial+1}'
        stage.mkdir(parents=True,exist_ok=True)
        decision_path=stage/'decision.json'
        if decision_path.is_file():
            answer=json.loads(decision_path.read_text())
        else:
            answer=ask_director(agent,source,intent,inventory,feedback)
            write_receipt(decision_path,answer)
        route=answer.get('route')
        for key in ('observation','reason','why_this_timing'):
            if not isinstance(answer.get(key),str) or not 0<len(answer[key].strip())<=800:
                raise ValueError(f'导演决定缺少 {key}。')
        if route=='plain':
            return {'status':'plain','decision':answer,'proof':str(decision_path),
                    'proof_sha256':fingerprint(decision_path)}
        if route=='author':
            if 'holdout' not in inputs:
                raise ValueError('导演决定创作新工具，但尚无独立复验素材。')
            if any(not isinstance(answer.get(key),str) or not 0<len(answer[key].strip())<=320
                   for key in ('name','use_when','avoid_when')):
                raise ValueError('须说明自编工具的名称、适合和不适合的情况。')
            program=check_program(answer.get('program'))
            identifier=tool_hash(program)
            test_sources=[source,inputs['holdout']]
        elif route=='reuse':
            identifier=answer.get('tool_id')
            if not isinstance(identifier,str) or identifier not in available:
                raise ValueError('导演所选工具没有通过登记。')
            program=available[identifier]['program']
            test_sources=[source]
        else:
            raise ValueError('导演须决定自编、复用或保持原镜。')
        if feedback and feedback['rejected_tool']==identifier:
            raise ValueError('上一轮同一程序已退件，需要一处有证据的实质修改。')
        validations=[]
        for index,current in enumerate(test_sources):
            folder=stage/f'case-{index+1}'
            proof=folder/'render.json'
            if proof.is_file():
                rendered=json.loads(proof.read_text())
                if rendered['source_sha256']!=current['sha256'] or fingerprint(Path(rendered['media']))!=rendered['sha256']:
                    raise ValueError('试剪缓存与同版素材不一致。')
            else:
                try:
                    rendered=render(agent,current,program,folder)
                except CreativeTrialRejected as issue:
                    feedback={'rejected_tool':identifier,'observations':str(issue),'do_not_repeat':program}
                    write_receipt(stage/'render-rejected.json',feedback)
                    break
                write_receipt(proof,rendered)
            validations.append(rendered)
        if len(validations)!=len(test_sources):
            continue
        report_path=stage/'review.json'
        if report_path.is_file():
            observations=json.loads(report_path.read_text())
        else:
            observations=review(agent,list(zip(test_sources,validations,strict=True)),intent)
            write_receipt(report_path,observations)
        if not all(record['passed'] for record in observations):
            feedback={'rejected_tool':identifier,'observations':observations,'do_not_repeat':program}
            continue
        if route=='author':
            manifest={'contract':CONTRACT,'id':identifier,'intent':intent,'name':answer['name'],
                      'use_when':answer['use_when'],'avoid_when':answer['avoid_when'],'program':program,
                      'validation':validations,'review':observations,'author_job':row['id'],
                      'author_project':row['project'],'author_model':'gpt-6-luna'}
            library=registry(agent.ROOT)
            library.mkdir(parents=True,exist_ok=True)
            path=library/f'{identifier}.json'
            if not path.exists():
                write_receipt(path,manifest)
            if catalog(agent.ROOT)[identifier]['program']!=program:
                raise ValueError('工具库内容与实际试剪不同。')
        candidate=Path(validations[0]['media'])
        target=out/'creative-cut.mp4'
        if not target.exists():
            os.link(candidate,target)
        if fingerprint(target)!=validations[0]['sha256']:
            raise ValueError('可交付试剪不属于已审版本。')
        receipt=out/'creative-decision.json'
        final={'route':route,'tool_id':identifier,'decision':answer,'program':program,
               'validation':validations,'review':observations,'registry_seen':inventory,
               'media_sha256':fingerprint(target),'model':'gpt-6-luna','author_project':
               row['project'] if route=='author' else available[identifier]['author_project']}
        write_receipt(receipt,final)
        return {'status':'verified','artifact':str(target),'artifact_sha256':fingerprint(target),
                'sha256':fingerprint(target),'tool_id':identifier,'route':route,'decision':answer,
                'proof':str(receipt),'proof_sha256':fingerprint(receipt)}
    raise ValueError('独立审片两次未通过。真实素材和具体退件已保留。')
