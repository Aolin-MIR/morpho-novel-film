"""Apply an evidence-bound film edit and export an editable, versioned branch."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET
from zipfile import ZIP_STORED, ZipFile

from film_edges import write_receipt
from film_project import job, result, verified
from film_timeline_access import FPS, align, interval, validate_index
from media_segments import fingerprint

PICTURE_METHODS = frozenset({'reaction', 'occlusion', 'pickup'})
PROTECTED_PICTURE = frozenset({'native_dialogue', 'subtitle_and_dialogue'})
PROTECTED_SOUND = PROTECTED_PICTURE | {'voiceover'}


def scoped_job(db, project, identifier, kinds):
    row = job(db, identifier)
    if row['project'] != project or row['kind'] not in kinds:
        raise ValueError('修改必须绑定同一项目中对应类型的任务。')
    return row


def evidence_row(agent, row):
    if row['state'] != 'completed':
        raise ValueError('剪辑证据还没有完成。')
    return json.loads(verified(agent, result(row)).read_text())


def edition_context(agent, db, project, request):
    from film_direct_cut import open_cut

    edition,index=open_cut(agent,db,project,request)
    base=agent.personal_file(edition['media'])
    if fingerprint(base)!=edition['sha256']:
        raise ValueError('剪辑源版本已经变化。')
    return base,edition,index


def bind(agent, db, project, kind, inputs):
    if kind == 'verify-timeline-patch':
        if set(inputs) != {'patch_job'}:
            raise ValueError('复验须绑定一份确切的剪辑修改。')
        return {**inputs,'verification_policy':'timeline-av/v3'},[scoped_job(db,project,inputs['patch_job'],{'timeline-patch'})['id']]
    if 'review_job' in inputs:
        if set(inputs) != {'review_job'}:
            raise ValueError('采用的画面范围和版本须由候选复验回执确定。')
        row=scoped_job(db,project,inputs['review_job'],{'review-registered-join'})
        return inputs,[row['id']]
    common={'edition_id','mix_id','method','asset_job','timeline_frames','source_frames','objective'}
    method=inputs.get('method')
    if (method not in PICTURE_METHODS|{'sound-bridge'}
            or not common-{'edition_id','mix_id'}<=inputs.keys()
            or inputs.keys()-(common|({'gain_db'} if method=='sound-bridge' else set()))
            or {'edition_id','mix_id'}<=inputs.keys()
            or not isinstance(inputs['objective'],str) or not 0<len(inputs['objective'].strip())<=360):
        raise ValueError('剪辑操作需要范围、已登记素材和需保住的剧情事实。')
    asset=scoped_job(db,project,inputs['asset_job'],{'render','continuous-cut','editorial-asset'})
    _,edition,index=edition_context(agent,db,project,inputs)
    target=inputs['timeline_frames']
    source=inputs['source_frames']
    if not all(isinstance(span,list) and len(span)==2 and all(type(n) is int for n in span)
               for span in (target,source)):
        raise ValueError('请提供两个真实的左闭右开帧区间。')
    interval(*target,index['frames'])
    if not 0<=source[0]<source[1] or target[1]-target[0]!=source[1]-source[0] or target[1]-target[0]>144:
        raise ValueError('局部替换需等长，且范围最多六秒。')
    if method=='sound-bridge' and (type(inputs.get('gain_db')) not in (int,float)
                                   or not -40<=inputs['gain_db']<=-12):
        raise ValueError('声桥须指定可控的相对增益。')
    return {**inputs,'base_hash':edition['sha256'],'index_hash':index['index_sha256'],
            'recipe_version':'bounded-pcm/v2' if method=='sound-bridge' else 'picture-patch/v1'},[asset['id']]


def intersects(first,last,spans,kinds):
    return [entry for entry in spans if entry['kind'] in kinds
            and entry['timeline_frames'][0]<last and first<entry['timeline_frames'][1]]


def profile(agent,path):
    data=agent.probe(path)
    v=next(item for item in data['streams'] if item['codec_type']=='video')
    if v['avg_frame_rate']!=f'{FPS}/1' or not str(v.get('nb_frames','')).isdigit():
        raise ValueError('剪辑素材须有准确的24fps帧数。')
    return v,data['streams']


def candidate_spec(agent,db,project,inputs):
    review=scoped_job(db,project,inputs['review_job'],{'review-registered-join'})
    review_proof=evidence_row(agent,review)
    finding=review_proof['review']
    if finding['motion']!='coherent' or finding['medium']!='clear':
        raise ValueError('候选须已独立确认运动和媒介变化。')
    row=scoped_job(db,project,json.loads(review['inputs'])['candidate_job'],{'registered-join','same-plate-join'})
    candidate=evidence_row(agent,row)
    if row['kind']=='same-plate-join':
        row=scoped_job(db,project,candidate['registration_job'],{'registered-join'})
    original=json.loads(row['inputs'])
    media=agent.personal_file(candidate['candidate'])
    if fingerprint(media)!=candidate['verification']['sha256'] or review_proof['candidate_sha256']!=fingerprint(media):
        raise ValueError('合成候选与其独立复验的媒体不同。')
    first,last=candidate['replacement_frames']
    offset=candidate['preview_frames'][0]
    return {**{key:original[key] for key in ('edition_id','mix_id') if key in original},
            'method':'reviewed-composite','base_hash':original['edition_sha256'],
            'index_hash':original['index_sha256'],'timeline_frames':[first,last],
            'source_frames':[first-offset,last-offset],'source':str(media),
            'source_sha256':fingerprint(media),'objective':candidate['objective'],
            'previous_review':review['id']}


def direct_spec(agent,db,project,inputs):
    row=scoped_job(db,project,inputs['asset_job'],{'render','continuous-cut','editorial-asset'})
    output=result(row)
    if row['state']!='completed':
        raise ValueError('待剪素材尚未完成。')
    if row['kind']=='editorial-asset' and output['role']!=inputs['method']:
        raise ValueError('素材登记的角色与这次剪辑用途不符。')
    media=verified(agent,output,digest='sha256')
    return {**inputs,'source':str(media),'source_sha256':output['sha256']}


def encode_picture(base,source,spec,frames,out):
    from film_registered_join import command

    first,last=spec['timeline_frames']
    q0,q1=spec['source_frames']
    guides=[('0:v',0,first,'a'),('1:v',q0,q1,'p'),('0:v',last,frames,'b')]
    clips=[x for x in guides if x[1]<x[2]]
    filters=[f'[{source}]trim=start_frame={left}:end_frame={right},setpts=PTS-STARTPTS[{tag}]'
             for source,left,right,tag in clips]
    filters.append(''.join(f'[{part[3]}]' for part in clips)+f'concat=n={len(clips)}:v=1:a=0[v]')
    command(['ffmpeg','-v','error','-xerror','-nostdin','-i',str(base),'-i',str(source),
             '-filter_complex_threads','2','-filter_complex',';'.join(filters),'-map','[v]',
             '-map','0:a','-map','0:s?','-c:v','libx264','-preset','fast','-crf','17','-threads','2',
             '-c:a','copy','-c:s','copy','-movflags','+faststart',str(out)])


def sound_layer(source,spec,destination):
    from film_registered_join import audio,command

    start,stop=spec['source_frames']
    if not any(audio(source,start,stop)):
        raise ValueError('拟采用的声桥源区间没有可闻信号。')
    fade=max(1,min(6,(stop-start)//3))/FPS
    end=(stop-start)/FPS-fade
    graph=(f'volume={spec["gain_db"]}dB,afade=t=in:st=0:d={fade:.8f},'
           f'afade=t=out:st={end:.8f}:d={fade:.8f}')
    command(['ffmpeg','-v','error','-nostdin','-ss',f'{start/FPS:.9f}','-i',str(source),
             '-t',f'{(stop-start)/FPS:.9f}','-map','0:a:0','-af',graph,'-ar','48000',
             '-c:a','pcm_s16le',str(destination)])


def encode_sound(base,layer,first,count,channels,out):
    import numpy as np
    from film_registered_join import command

    sample_width=2*channels
    audio_format=['-c:a','pcm_s16le','-ar','48000','-ac',str(channels),'-f','s16le']
    with TemporaryDirectory(prefix='mix-',dir=out.parent) as directory:
        raw=Path(directory)/'mix.pcm'
        command(['ffmpeg','-v','error','-nostdin','-i',str(base),'-map','0:a:0',*audio_format,str(raw)])
        overlay=command(['ffmpeg','-v','error','-nostdin','-i',str(layer),'-map','0:a:0',*audio_format,'-'])
        needed=count*2000*sample_width
        if len(overlay)!=needed:
            raise ValueError('声桥源的样本数量与指定帧区间不一致。')
        position=first*2000*sample_width
        with raw.open('r+b') as mix:
            mix.seek(position)
            dry=mix.read(needed)
            if len(dry)!=needed:
                raise ValueError('声桥超过原音轨实际可听区间。')
            changed=np.frombuffer(dry,dtype='<i2').astype(np.int32)+np.frombuffer(overlay,dtype='<i2')
            if np.any(np.abs(changed)>32766):
                raise ValueError('声桥叠加超过原混音峰值余量。')
            mix.seek(position)
            mix.write(changed.astype('<i2').tobytes())
        command(['ffmpeg','-v','error','-xerror','-nostdin','-i',str(base),'-f','s16le','-ar','48000',
                 '-ac',str(channels),'-i',str(raw),'-map','0:v','-map','1:a:0','-map','0:s?',
                 '-c:v','copy','-c:a','alac','-c:s','copy','-movflags','+faststart',str(out)])


def write_project(base,patch,spec,dimensions,frames,destination):
    width,height=dimensions
    first,last=spec['timeline_frames']
    src0,src1=spec['source_frames']
    root=ET.Element('mlt',producer='film')
    ET.SubElement(root,'profile',{'width':str(width),'height':str(height),'frame_rate_num':'24',
                                  'frame_rate_den':'1','sample_aspect_num':'1','sample_aspect_den':'1',
                                  'display_aspect_num':str(width),'display_aspect_den':str(height),'progressive':'1'})
    for ident,path in (('base',base),('patch',patch)):
        chain=ET.SubElement(root,'chain',id=ident)
        ET.SubElement(chain,'property',name='resource').text=str(path)
    picture=ET.SubElement(root,'playlist',id='picture')
    audio=ET.SubElement(root,'playlist',id='audio')
    sound=spec['method']=='sound-bridge'

    def entry(playlist,producer,lo,hi):
        if lo<hi:
            ET.SubElement(playlist,'entry',{'producer':producer,'in':str(lo),'out':str(hi-1)})

    if sound:
        entry(picture,'base',0,frames)
    else:
        for producer,lo,hi in (('base',0,first),('patch',src0,src1),('base',last,frames)):
            entry(picture,producer,lo,hi)
    entry(audio,'base',0,frames)
    if sound:
        bridges=ET.SubElement(root,'playlist',id='bridge')
        if first:
            ET.SubElement(bridges,'blank',length=str(first))
        entry(bridges,'patch',0,last-first)
    tractor=ET.SubElement(root,'tractor',id='film')
    ET.SubElement(tractor,'track',producer='audio',hide='video')
    if sound:
        ET.SubElement(tractor,'track',producer='bridge',hide='video')
        transition=ET.SubElement(tractor,'transition')
        for key,value in {'mlt_service':'mix','a_track':'0','b_track':'1','always_active':'1','sum':'1'}.items():
            ET.SubElement(transition,'property',name=key).text=value
    ET.SubElement(tractor,'track',producer='picture',hide='audio')
    ET.ElementTree(root).write(destination,encoding='utf-8',xml_declaration=True)


def prepare(agent,db,row,inputs,out):
    project=row['project']
    spec=candidate_spec(agent,db,project,inputs) if 'review_job' in inputs else direct_spec(agent,db,project,inputs)
    base,edition,index=edition_context(agent,db,project,spec)
    if (edition['sha256'],index['index_sha256'])!=(spec['base_hash'],spec['index_hash']):
        raise ValueError('大剪版本已更换，须重新核对原切口。')
    start,stop=spec['timeline_frames']
    source=agent.personal_file(spec['source'])
    if fingerprint(source)!=spec['source_sha256']:
        raise ValueError('剪辑素材已经变化。')
    b,streams=profile(agent,base)
    v,_=profile(agent,source)
    total=int(b['nb_frames'])
    if (total!=index['frames'] or not stop<=total or spec['source_frames'][1]>int(v['nb_frames'])
            or stop-start!=spec['source_frames'][1]-spec['source_frames'][0]):
        raise ValueError('成片、原片和帧索引不一致。')
    stream_keys=('width','height')
    sound=spec['method']=='sound-bridge'
    protected=intersects(start,stop,index['protected'],PROTECTED_SOUND if sound else PROTECTED_PICTURE)
    if protected:
        write_receipt(out/'patch.json',{'state':'protected','request':spec,
            'protected':[{key:p[key] for key in ('kind','timeline_frames')} for p in protected]})
        raise ValueError('局部操作会覆盖受保护的原生对白、字幕或旁白区间。')
    if not sound and any(v[key]!=b[key] for key in stream_keys):
        raise ValueError('局部画面尺寸须与实际成片一致。')
    if not any(item['codec_type']=='audio' for item in streams):
        raise ValueError('成片缺少可核对的混音。')
    if not sound and spec['method'] in PICTURE_METHODS:
        source_first,source_last=spec['source_frames']
        for old in index['picture']:
            a,z=old['source_frames']
            before,after=old['timeline_frames']
            for first,last in ((before,min(after,start)),(max(before,stop),after)):
                if (first<last and old['source_sha256']==spec['source_sha256']
                        and a+first-before<source_last and source_first<a+last-before):
                    raise ValueError('新段会重复成片已经使用的同一源帧。')

    media=out/'revised.mp4'
    asset=out/'bridge.wav' if sound else source
    draft=out/'edit.mlt'
    receipt=out/'patch.json'
    if not receipt.is_file():
        pending=out/'revised.part.mp4'
        if sound:
            sound_layer(source,spec,asset)
            channels=next(x['channels'] for x in streams if x['codec_type']=='audio')
            encode_sound(base,asset,start,stop-start,channels,pending)
        else:
            encode_picture(base,asset,spec,total,pending)
        pending.replace(media)
        if int(profile(agent,media)[0]['nb_frames'])!=total:
            raise ValueError('导出帧数不同，无法保证改动之外的时间线。')
        write_project(base,asset,spec,(b['width'],b['height']),total,draft)
        if sound:
            new_picture=index['picture']
            layers=[{'kind':'sound_bridge','timeline_frames':[start,stop],'source_frames':[0,stop-start],
                     'source_locator':str(asset),'source_sha256':fingerprint(asset),'channel':'bridge',
                     'source_provenance':spec['source_sha256']}]
        else:
            new_picture=[*align(index['picture'],0,start,0),{
                'timeline_frames':[start,stop],'source_frames':spec['source_frames'],
                'source_locator':str(source),'source_sha256':spec['source_sha256'],
                'method':spec['method']},*align(index['picture'],stop,total,stop)]
            layers=[]
        refined={**index,'picture':new_picture,'protected':[*index['protected'],*layers],
                 'media_sha256':fingerprint(media),'project_sha256':fingerprint(draft),
                 'engine':'mlt-patch','parent_media_sha256':edition['sha256']}
        refined.pop('index_sha256',None)
        validate_index(refined,total)
        timeline=out/'timeline.json'
        write_receipt(timeline,refined)
        data={'state':'prepared','request':spec,'media':str(media),'media_sha256':fingerprint(media),
              'base':str(base),'timeline':str(timeline),'timeline_sha256':fingerprint(timeline),
              'project':str(draft),'project_sha256':fingerprint(draft),
              'layer':str(asset) if sound else None,'frames':total}
        write_receipt(receipt,data)
    child=agent.submit(db,{'kind':'verify-timeline-patch','project':project,'inputs':{'patch_job':row['id']}})
    return {'state':'prepared','artifact':str(receipt),'artifact_sha256':fingerprint(receipt),'next_job':child}


def audio_digest(path, frames=None):
    from film_registered_join import command

    args=['ffmpeg','-v','error','-nostdin','-i',str(path),'-map','0:a:0']
    if frames is None:
        args.extend(['-c:a','copy'])
    else:
        start,stop=frames
        args.extend(['-af',f'aresample=48000,atrim=start_sample={start*2000}:end_sample={stop*2000}',
                     '-c:a','pcm_s16le','-ar','48000'])
    return command([*args,'-f','hash','-hash','sha256','-']).decode().strip()


def package(base,asset,spec,dims,frames,out,timeline,parent=None):
    portable=out/'portable.mlt'
    suffix='.wav' if spec['method']=='sound-bridge' else asset.suffix
    base_name='assets/base'+base.suffix
    asset_name='assets/edit'+suffix
    write_project(Path(base_name),Path(asset_name),spec,dims,frames,portable)
    archive=out/'edit-project.zip'
    with ZipFile(archive,'w',compression=ZIP_STORED) as zipped:
        zipped.write(portable,'edit.mlt')
        zipped.write(base,base_name)
        zipped.write(asset,asset_name)
        zipped.write(timeline,'timeline.provenance.json')
        if parent:
            zipped.write(parent,'original-project.zip')
        if zipped.testzip() is not None:
            raise ValueError('剪辑工程压缩包内容损坏。')
    return archive


def picture_digest(path):
    from film_registered_join import command
    return command(['ffmpeg','-v','error','-nostdin','-i',str(path),'-map','0:v:0','-c:v','copy',
                    '-f','hash','-hash','sha256','-']).decode().strip()


def inspect_occlusion(agent,media,frames,question,out):
    from film_edge_repair import sample
    from film_event_review import validate_assessment
    from local_story_gateway import active_model,generate_json

    first,last=frames
    points=sorted({first+round((last-first-1)*i/7) for i in range(8)})
    raw=generate_json(
        '仅核对局部视觉遮挡。素材均来自最终导出的实际连续区间，并按帧号排列。'
        '可验证窗框、遮挡位置、人物手和身体的运动。没有足够证据时标不确定。'
        '音轨由程序验证与原版一致。是否听清或逐音口型不在这个视觉检查范围。'
        '输出 {"finding":"supported|uncertain|contradicted","observations":[{"frame":真实帧号,'
        '"visible":"具体画面"}],"uncertain":"不确定处或无","misread":"可能的误读或无","next":"后续"}。'
        +agent.json_text({'question':question,'frame_numbers':points}),2200,
        images=[sample(media,i/FPS) for i in points])
    checked=validate_assessment(raw,points)
    evidence={'mode':'scoped-picture-and-identical-audio','provider':{'model':active_model(visual=True)},
              'source_sha256':fingerprint(media),'frames':frames,
              'review':{**checked,'sync':'not_assessed','readability':'not_assessed'}}
    write_receipt(out/'occlusion-review.json',evidence)
    return evidence


def verify(agent,db,row,inputs,out):
    from film_av_review import inspect
    from film_registered_join import command
    from film_timeline_access import mlt_index

    project=row['project']
    patch=scoped_job(db,project,inputs['patch_job'],{'timeline-patch'})
    prepared=evidence_row(agent,patch)
    spec=prepared['request']
    base,edition,index=edition_context(agent,db,project,spec)
    media=verified(agent,prepared,'media','media_sha256')
    editable=verified(agent,prepared,'project','project_sha256')
    timeline=verified(agent,prepared,'timeline','timeline_sha256')
    source=agent.personal_file(spec['source'])
    if fingerprint(source)!=spec['source_sha256'] or edition['sha256']!=spec['base_hash']:
        raise ValueError('工程或原始底片重新版本化，须再次验收。')
    total=prepared['frames']
    picture,_=profile(agent,media)
    if int(picture['nb_frames'])!=total:
        raise ValueError('最终成片帧数与工程不符。')
    validate_index(mlt_index(editable),total)
    refined=json.loads(timeline.read_text())
    validate_index(refined,total)
    if refined['media_sha256']!=prepared['media_sha256'] or refined['project_sha256']!=fingerprint(editable):
        raise ValueError('时间线指纹未绑定当前成片和工程。')
    start,stop=spec['timeline_frames']
    sound=spec['method']=='sound-bridge'
    proof={'frames':total,'affected_frames':[start,stop],'exact_base_audio':None}
    if sound:
        if picture_digest(base)!=picture_digest(media):
            raise ValueError('声桥修改改变了原画面轨。')
        for first,last in [(0,start),(stop,total)]:
            if first<last and audio_digest(base,(first,last))!=audio_digest(media,(first,last)):
                raise ValueError('声桥影响到所选音轨区间以外。')
        if audio_digest(base,(start,stop))==audio_digest(media,(start,stop)):
            raise ValueError('声桥没有改变所选时间内的真实音频。')
        proof.update(exact_base_picture=True,bounded_audio_delta=True)
    else:
        if audio_digest(base)!=audio_digest(media):
            raise ValueError('画面替换未保留实际原音频。')
        proof['exact_base_audio']=True
    command(['ffmpeg','-v','error','-xerror','-nostdin','-i',str(media),'-map','0:v:0','-map','0:a:0',
             '-f','null','-'])
    agent.configure_text()
    first=max(0,start-24)
    last=min(total,stop+24)
    expectations={'reaction':'确认这个反应是对前一动作的回应，能认出人物和他看向什么。',
                  'occlusion':'确认遮挡来自画内实物、在切换时掩住应隐藏的变化，且方向合理。',
                  'pickup':'确认新增的局部动作满足剧情因果，并检查和邻镜的动作接点。',
                  'sound-bridge':'实际听切点前后，确认声桥对准声源，没有盖住人声。',
                  'reviewed-composite':'确认变化与所见人物、道具位置和两侧动作相符。'}
    question='最终版局部复验。'+spec['objective']+'。'+expectations[spec['method']]
    if spec['method']=='occlusion':
        evidence=inspect_occlusion(agent,media,[first,last],question,out)
    else:
        evidence=inspect(agent,media,[first,last],question,out/'av')
    target=out/'verification.json'
    joint=evidence['review']
    verdict=joint['finding']=='supported' and joint['sync']!='mismatch' and joint['readability']!='masked'
    result_data={'state':'revised-edit-verified' if verdict else 'hold-for-evidence',
                 'technical':proof,'prepared':prepared,'final_evidence':evidence,
                 'patch_job':patch['id']}
    if verdict:
        parent=None
        if edition.get('edit_project'):
            parent=verified(agent,edition,'edit_project','edit_project_sha256')
        asset=agent.personal_file(prepared['layer']) if sound else source
        archive=package(base,asset,spec,(picture['width'],picture['height']),total,out,timeline,parent)
        identifier=row['id']
        registered={'id':identifier,'media':str(media),'sha256':fingerprint(media),'frames':total,
                    'fps':'24/1','format':edition.get('format','reviewed-revision'),
                    'parent_sha256':edition['sha256'],'timeline':str(timeline),
                    'timeline_sha256':fingerprint(timeline),'edit_project':str(archive),
                    'edit_project_sha256':fingerprint(archive)}
        refined['index_sha256']=fingerprint(timeline)
        path=agent.edition_registration_path(project,identifier)
        path.parent.mkdir(parents=True,exist_ok=True)
        if path.is_file():
            if json.loads(path.read_text())!={'edition':registered,'index':refined}:
                raise ValueError('版本登记与当前复验工程冲突。')
        else:
            write_receipt(path,{'edition':registered,'index':refined})
        result_data['edition']=registered
        from film_director_notes import collect
        notes=collect(agent,db,project,refined)
        if notes:
            note_file=out/'director-effects.json'
            write_receipt(note_file,{'media_sha256':registered['sha256'],'cues':notes})
            result_data['director_effects']=str(note_file)
            result_data['director_effects_sha256']=fingerprint(note_file)
    write_receipt(target,result_data)
    return {'state':result_data['state'],'artifact':str(target),'artifact_sha256':fingerprint(target),
            **{key:result_data[key] for key in ('edition','director_effects','director_effects_sha256')
               if key in result_data}}


def asset_inputs(agent,db,project,inputs):
    if (not {'source','role','description'}<=inputs.keys() or inputs.keys()-{'source','role','description'}
            or inputs['role'] not in {'reaction','occlusion','pickup','sound-bridge'}
            or not isinstance(inputs['description'],str) or not 0<len(inputs['description'].strip())<=240):
        raise ValueError('剪辑资产须从当前项目登记的一个完成镜头或连续片段中取。')
    parent=scoped_job(db,project,inputs['source'],{'render','continuous-cut','film-art-transition','direct-creative-tool'})
    return inputs,[parent['id']]


def register_asset(agent,db,row,inputs,out):
    source=scoped_job(db,row['project'],inputs['source'],{'render','continuous-cut','film-art-transition','direct-creative-tool'})
    output=result(source)
    if source['state']!='completed':
        raise ValueError('剪辑资产来源还未完成。')
    path=verified(agent,output,digest='sha256')
    v,streams=profile(agent,path)
    if inputs['role']=='sound-bridge' and not any(s['codec_type']=='audio' for s in streams):
        raise ValueError('声桥必须有实际原声轨。')
    return {'artifact':str(path),'sha256':fingerprint(path),'frames':int(v['nb_frames']),
            'role':inputs['role'],'description':inputs['description'],'source_job':source['id']}
