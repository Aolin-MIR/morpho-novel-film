"""Shape narration against the actual dialogue and room beds of a film."""
from math import isfinite
from pathlib import Path
import re
from statistics import median
import subprocess


def loudness(path, start=0, end=None):
    args=['ffmpeg','-hide_banner','-nostdin','-ss',str(start),'-i',str(path)]
    if end is not None:
        args+=['-t',str(end-start)]
    args+=['-vn','-map','0:a:0','-af','ebur128=peak=true','-f','null','-']
    text=subprocess.run(args,check=True,capture_output=True,text=True,timeout=25).stderr
    summary=text.rsplit('Summary:',1)[-1]
    values=re.search(r'I:\s+([-\d.]+)\s+LUFS',summary)
    if values and isfinite(value:=float(values[1])) and value>-60:
        return value
    return None


def narration_profiles(clips, paths, voice):
    anchors={}
    for index,(clip,path) in enumerate(zip(clips,paths,strict=True)):
        if clip.get('native_dialogue'):
            value=loudness(path,*clip['cut'])
            if value is not None:
                anchors[index]=value
    for index,cue in enumerate(voice):
        if not cue:
            continue
        scene=clips[index].get('sound_scene')
        nearby=[value for key,value in anchors.items() if clips[key].get('sound_scene')==scene]
        if not nearby:
            nearby=[anchors[key] for key in sorted(anchors,key=lambda key:abs(key-index))[:4]]
        # A measured nearby foreground supplies the anchor, with bounded gain for dynamics.
        anchor=max(-27.,min(-19.,median(nearby))) if nearby else -23.
        measured=loudness(Path(cue[0]))
        if measured is None:
            raise ValueError('不能将无有效发声的录音入剪。')
        clips[index]['narration_mix']={'policy':'foreground-room/v1',
            'nearby_dialogue_lufs':round(median(nearby),1) if nearby else None,
            'narration_lufs':round(measured,1),'target_lufs':round(anchor-.8,1),
            'gain_db':round(max(-14.,min(12.,anchor-.8-measured)),2),
            'space':clips[index].get('narration_space','open')}


def filter_voice(profile):
    gain=profile['gain_db']
    if profile['space'] not in {'open','room'} or not -14<=gain<=12:
        raise ValueError('旁白声场规格超出允许范围。')
    early=',aecho=1:0.96:21|38:0.035|0.018' if profile['space']=='room' else ''
    return (f'highpass=f=72,lowpass=f=8500,equalizer=f=230:t=q:w=0.9:g=-1.3'
            f'{early},volume={gain:.2f}dB,afade=t=in:d=0.012,')
