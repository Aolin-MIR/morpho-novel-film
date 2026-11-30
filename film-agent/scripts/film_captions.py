"""Build viewer captions from verified native dialogue and the recorded narration."""
from pathlib import Path
import json
import re
import subprocess

from film_edges import write_receipt
from film_speech import speech_line_usable, speech_usable, spoken_dialogue
from film_project import job, result, verified
from media_segments import fingerprint


FONT='KingHwa_OldSong'
FONT_FILE='KingHwa_OldSong-v2.002.ttf'


def bind(db,project,inputs):
    if set(inputs)!={'production','mix'}:
        raise ValueError('字幕须绑定单一制作版本及实际音画。')
    producer,mix=(job(db,inputs[key]) for key in ('production','mix'))
    if (producer['project'],producer['kind'],mix['project'],mix['kind'],mix['state'])!=(
            project,'film-project',project,'film-mix','completed'):
        raise ValueError('字幕须使用同版通过封装的实际剪辑。')
    return inputs


def timecode(value, ass=False):
    factor=100 if ass else 1000
    sec, part=divmod(max(0,round(value*factor)),factor)
    if ass:
        return f'{sec//3600}:{sec//60%60:02d}:{sec%60:02d}.{part:02d}'
    return f'{sec//3600:02d}:{sec//60%60:02d}:{sec%60:02d},{part:03d}'


def wrap(text):
    text=re.sub(r'\s+','',text)
    if len(text)<=20:
        return [text]
    # Let punctuation be kept with what precedes it.
    points=[i+1 for i,p in enumerate(text) if p in '，。！？；、' and 8<=i+1<=23
            and len(text)-i-1>=6]
    at=min(points,key=lambda p:abs(p-len(text)/2)) if points else min(22,len(text)//2)
    if text[at:at+1] in '，。！？；、':
        at+=1
    return [text[:at],*wrap(text[at:])]


def caption_rows(agent,data):
    narration={cue['shot_id']:cue for cue in data['plan']['film']['narration']['cues']}
    for clip in data['timeline']['segments']:
        start,end=clip['timeline_in'],clip['timeline_out']
        clip_start=clip['cut'][0]
        if clip.get('native_dialogue'):
            evidence=agent.personal_file(clip['dialogue_receipt'])
            review=json.loads(evidence.read_text())
            if not speech_usable(review):
                raise ValueError('一条同期对白尚无可发布的语音依据。')
            for line in review['lines']:
                if line['sha256']!=clip['sha256'] or not speech_line_usable(line):
                    raise ValueError('原生对白字幕属于不同底片。')
                first=max(start,start+line['start_seconds']-clip_start)
                last=min(end,start+(line['end_seconds'] or clip['cut'][1])-clip_start)
                if first+.25<last:
                    yield first,last,spoken_dialogue(line),'dialogue'
        if voice:=clip.get('voiceover'):
            actual=narration[clip['shot_id']]
            first=start+voice['delay_ms']/1000
            last=min(end,first+voice['duration'])
            if first+.25<last:
                yield first,last,actual['text'],'voiceover'


def write_srt(rows,destination):
    blocks=[]
    for index,(start,end,text,style) in enumerate(rows,1):
        blocks.append(f'{index}\n{timecode(start)} --> {timecode(end)}\n'+'\n'.join(wrap(text)))
    destination.write_text('\n\n'.join(blocks)+'\n',encoding='utf-8')


def write_captions(rows,srt,ass):
    write_srt(rows,srt)
    raster=[]
    for start,end,text,style in rows:
        lines=wrap(text)
        safe=[part.replace('\\','／').replace('{','｛').replace('}','｝') for part in lines]
        raster.append(f'Dialogue: 0,{timecode(start,True)},{timecode(end,True)},Default,,0,0,0,,'+r'\N'.join(safe))
    ass.write_text('[Script Info]\nScriptType: v4.00+\nPlayResX: 1536\nPlayResY: 864\nWrapStyle: 2\n'
        '[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour,'
        ' Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow,'
        ' Alignment, MarginL, MarginR, MarginV, Encoding\n'
        f'Style: Default,{FONT},48,&H00EDECF4,&H00FFFFFF,&H00231A15,&H80231A15,0,0,0,0,100,100,1,0,1,2.5,1,2,85,85,55,1\n'
        '[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n'
        +'\n'.join(raster)+'\n',encoding='utf-8')


def run(agent,db,row,inputs,out):
    producer,mix=(job(db,inputs[key]) for key in ('production','mix'))
    state=json.loads((agent.ROOT/'artifacts'/row['project']/producer['id']/'project-state.json').read_text())
    if state.get('assembly')!=mix['id']:
        raise ValueError('字幕制作期间影片剪辑母版已变化。')
    master=result(mix)
    source=verified(agent,master)
    timeline=json.loads(verified(agent,master,'timeline','timeline_sha256').read_text())
    edit_request=json.loads(verified(agent,json.loads(mix['inputs']),'request','request_sha256').read_text())
    rows=list(caption_rows(agent,{'timeline':timeline,'plan':edit_request['plan']}))
    if not rows:
        raise ValueError('实际成片没有可导出的观众对白或旁白。')
    captions=out/'captions.srt'
    overlay=out/'captions.ass'
    write_captions(rows,captions,overlay)
    fonts=agent.personal_file(agent.ROOT/'inputs'/'film-fonts'/FONT_FILE).parent
    output=out/'captioned.mp4'
    pending=out/'captioned.part.mp4'
    subprocess.run(['ffmpeg','-nostdin','-v','error','-xerror','-y','-filter_threads','2',
        '-threads','3','-i',str(source),'-vf',f'ass=captions.ass:fontsdir={fonts}',
        '-map','0:v:0','-map','0:a:0','-c:v','libx264','-preset','veryfast','-crf','18',
        '-pix_fmt','yuv420p','-threads','4','-c:a','copy','-movflags','+faststart',str(pending)],
        check=True,cwd=out,capture_output=True,timeout=500)
    if agent.frame_count(source)!=agent.frame_count(pending):
        raise ValueError('字幕画面与实剪母版帧数不同。')
    pending.replace(output)
    proof=out/'caption-check.json'
    write_receipt(proof,{'original_sha256':master['artifact_sha256'],'output_sha256':fingerprint(output),
                        'timed_lines':len(rows),'srt_sha256':fingerprint(captions),
                        'native_dialogue_lines':sum(row[3]=='dialogue' for row in rows)})
    return {'artifact':str(output),'artifact_sha256':fingerprint(output),'captions':str(captions),
            'captions_sha256':fingerprint(captions),'proof':str(proof),'lines':len(rows)}
