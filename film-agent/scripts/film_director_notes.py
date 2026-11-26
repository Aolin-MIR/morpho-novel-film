"""Build time-aligned director captions from the media actually used in the cut."""
import json
from pathlib import Path

from film_edges import write_receipt
from film_project import job, result, verified
from media_segments import fingerprint

FPS = 24
KINDS = ('direct-creative-tool','film-art-transition')
STYLE = {'oil':'油画','comic':'漫画','retro':'复古印刷'}
OPS = {'print':'限色印刷','wash':'色调压缩','paper':'纸纹','saturation':'饱和度变化',
       'glow':'亮部柔光','ink':'轮廓线描','frame-edge':'边缘着色','soft':'柔化细节'}


def source_note(agent, kind, output):
    if kind not in KINDS or 'proof' not in output or not output.get('artifact_sha256'):
        return None
    path=verified(agent,output,'proof','proof_sha256')
    proof=json.loads(path.read_text())
    if kind=='direct-creative-tool':
        if output['status']!='verified' or proof['media_sha256']!=output['artifact_sha256']:
            raise ValueError('导演字幕须来自通过复验的实剪版本。')
        if proof['route']=='author':
            name=proof['decision']['name']
            label='Agent 自编'
        else:
            name=next(x['name'] for x in proof['registry_seen'] if x['id']==proof['tool_id'])
            label='Agent 复用'
        method='、'.join(dict.fromkeys(OPS[i['op']] for i in proof['program']['layers']))
        end=min(output.get('frames',proof['validation'][0]['frames']),
                proof['validation'][0]['frames']-proof['validation'][0]['unchanged_native_tail'])
        decision=proof['decision']
        return {'source_end':end,'label':f'{label}「{name}」',
                'aim':decision['reason'],'craft':{'AI制作':f'{label}「{name}」。',
                 '美术':method+'逐渐退去，收镜回到原片画面。',
                 '剪辑':decision['why_this_timing']}}
    if proof['artifact_sha256']!=output['artifact_sha256']:
        raise ValueError('插画过渡记录和实际片段不一致。')
    inp=proof['input']
    art=STYLE[inp['style']]
    end=inp['release']
    craft={'美术':art+'静帧在同一构图上过渡到原片。',
           '剪辑':'人物动作复动时逐帧撤去画风，恢复原来的画面时钟。'}
    if trace:=inp.get('trace'):
        end=max(end,trace['frame']+trace['frames'])
        craft['美学方法']='现场动作恢复后短光迹掠过画面，随后消退。'
    return {'source_end':end,'label':'插画定格转场','aim':inp['purpose'],'craft':craft}


def collect(agent, db, project, timeline):
    bindings={}
    for row in db.execute('SELECT * FROM jobs WHERE project=? AND state=? AND kind IN (?,?)',
                          (project,'completed',*KINDS)):
        values=result(row)
        if values.get('artifact_sha256'):
            bindings[values['artifact_sha256']]=(row['kind'],values)
    active=[]
    if 'segments' in timeline:
        clips=((clip['sha256'],round(clip['cut'][0]*FPS),clip['timeline_in'],clip['timeline_out'])
               for clip in timeline['segments'])
    else:
        clips=((clip['source_sha256'],clip['source_frames'][0],
                clip['timeline_frames'][0]/FPS,clip['timeline_frames'][1]/FPS) for clip in timeline['picture'])
    for digest,first,start,end in clips:
        if digest not in bindings:
            continue
        note=source_note(agent,*bindings[digest])
        if note and first<note['source_end']:
            active.append({**note,'start':start,'end':end})
    return active


def interleave(scenes, notes):
    cues=[]
    original_indices=[]
    for scene in scenes:
        original_indices.append(len(cues))
        start,end=scene['start'],scene['end']
        selected=[item for item in notes if start<=item['start']<item['end']<=end]
        at=start
        for item in sorted(selected,key=lambda x:x['start']):
            if item['start']<at:
                raise ValueError('两条导演工具记录覆盖了同一个剪辑区间。')
            if at<item['start']:
                cues.append({**scene,'start':at,'end':item['start']})
            cues.append({'start':item['start'],'end':item['end'],'title':scene['title'],
                         'aim':item['aim'],'craft':{**scene['craft'],**item['craft']},
                         'caption_prefix':item['label']})
            at=item['end']
        if at<end:
            cues.append({**scene,'start':at,'end':end})
    return cues,original_indices


def preview(agent, db, row, inputs, out):
    from film_creative_tools import director_gateway
    from local_story_gateway import generate_json
    from publish_film_screening import atomic_text, generate_captions, vtt_text

    source=job(db,inputs['source_job'])
    if source['project']!=row['project'] or source['kind'] not in KINDS or source['state']!='completed':
        raise ValueError('试剪字幕只能用同项目已完成的导演工具。')
    value=result(source)
    media=verified(agent,value)
    if value['artifact_sha256']!=inputs['media_sha256']:
        raise ValueError('字幕和当前回片版本不同。')
    note=source_note(agent,source['kind'],value)
    duration=float(next(i for i in agent.probe(media)['streams'] if i['codec_type']=='video')['duration'])
    cue={'start':0.,'end':duration,'aim':note['aim'],'title':note['label'],
         'craft':note['craft'],'caption_prefix':note['label']}
    with director_gateway(agent):
        line,=generate_captions([cue],generate_json)
    subtitle=out/'director.vtt'
    atomic_text(subtitle,vtt_text([{**cue,'line':line}]))
    receipt=out/'director.json'
    write_receipt(receipt,{'source_job':source['id'],'sha256':value['artifact_sha256'],
                          'cues':[{**cue,'line':line}]})
    return {'artifact':str(subtitle),'artifact_sha256':fingerprint(subtitle),
            'director_notes':str(receipt),'director_notes_sha256':fingerprint(receipt),'line':line}
