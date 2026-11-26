"""Turn a completed shot review into a checked, editable working branch."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
import subprocess
from xml.etree import ElementTree as ET
from zipfile import ZIP_STORED, ZipFile

from film_edge_repair import sample, validate_action
from film_edges import write_receipt
from film_timeline_access import FPS, validate_index
from media_segments import fingerprint


def completed(agent, db, project, identifier, kind):
    row = db.execute('SELECT * FROM jobs WHERE id=?', (identifier,)).fetchone()
    if row is None or (row['project'], row['kind'], row['state']) != (project, kind, 'completed'):
        raise ValueError('续剪证据必须来自同项目已完成的对应任务。')
    return json.loads(row['result'])


def queue_inputs(agent, db, project, kind, inputs):
    if kind == 'continue-edit':
        if (not {'review_id','objective'} <= inputs.keys()
                or inputs.keys() - {'review_id','objective','preview_boundary','protected_line','previous_verification','repair_route','edition_id'}
                or not isinstance(inputs['objective'],str) or not 0 < len(inputs['objective'].strip()) <= 500):
            raise ValueError('续剪须提供本项目的回片审核和叙事目标。')
        review = db.execute('SELECT project,kind FROM jobs WHERE id=?', (inputs['review_id'],)).fetchone()
        if review is None or tuple(review) != (project,'review-shot'):
            raise ValueError('续剪只接受本项目的普通镜头审核。')
        edition,timeline=agent.load_timeline(project,inputs['edition_id']) if 'edition_id' in inputs else agent.load_timeline(project)
        at = inputs.get('preview_boundary', edition['frames'])
        if type(at) is not int or at < 48 or at not in {p['timeline_frames'][1] for p in timeline['picture']}:
            raise ValueError('续剪须接在已登记的实际画面边界。')
        if any(p['timeline_frames'][0] < at < p['timeline_frames'][1] for p in timeline['protected']):
            raise ValueError('切点跨过受保护的同期、字幕或混音区间。')
        if line := inputs.get('protected_line'):
            if (not isinstance(line,dict) or set(line) != {'text','frames'} or
                    not isinstance(line['text'],str) or not line['text'].strip() or
                    not isinstance(line['frames'],list) or len(line['frames']) != 2 or
                    any(type(n) is not int for n in line['frames']) or not 0 <= line['frames'][0] < line['frames'][1] <= at):
                raise ValueError('需复验的原对白须有文字和准确的原片帧区间。')
        dependencies = [inputs['review_id']]
        if prior := inputs.get('previous_verification'):
            row = db.execute('SELECT project,kind FROM jobs WHERE id=?', (prior,)).fetchone()
            if row is None or tuple(row) != (project,'verify-edit'):
                raise ValueError('第二次选段必须绑定同项目的首次复验。')
            dependencies.append(prior)
        if repair := inputs.get('repair_route'):
            record=db.execute('SELECT project,kind,inputs FROM jobs WHERE id=?',(repair,)).fetchone()
            if (not record or (record['project'],record['kind'])!=(project,'route-rejection')
                    or not prior or json.loads(record['inputs'])['rejected_id']!=prior):
                raise ValueError('局部返修须绑定同项目对本次退件的分流。')
            dependencies.append(repair)
        return {**inputs,'boundary':at,'edition_sha256':edition['sha256'],
                'timeline_sha256':timeline['index_sha256'],'policy':'shot-continuation/v3'}, dependencies
    parent_key, parent_kind = (('decision_id','continue-edit') if kind == 'prepare-edit'
                               else ('prepare_id','prepare-edit'))
    if set(inputs) != {parent_key}:
        raise ValueError('下游阶段须绑定唯一的上游回执。')
    parent = db.execute('SELECT project,kind FROM jobs WHERE id=?', (inputs[parent_key],)).fetchone()
    if parent is None or tuple(parent) != (project,parent_kind):
        raise ValueError('上下游任务不属于同一个剪辑项目。')
    return inputs, [inputs[parent_key]]


def start(agent, db, request):
    if set(request) - {'project','render_id','render','question','objective','preview_boundary','protected_line','edition_id'}:
        raise ValueError('镜头续剪入口含未知字段。')
    if ('render_id' in request) == ('render' in request):
        raise ValueError('须指定现成回片或一份新的拍摄任务。')
    project = request['project']
    # Verify the current edit and user-facing inputs before scheduling GPU work.
    if 'edition_id' in request:
        agent.load_timeline(project,request['edition_id'])
    else:
        agent.load_timeline(project)
    question = request.get('question')
    objective = request.get('objective')
    if any(not isinstance(value,str) or not 0<len(value.strip())<=limit
           for value,limit in ((question,300),(objective,500))):
        raise ValueError('须给审核问题和清楚的叙事目标。')
    with db:
        db.execute('BEGIN IMMEDIATE')
        render = request.get('render_id')
        if render is None:
            render = agent.submit(db,{'project':project,'kind':'render','inputs':request['render']},own_transaction=False)
        review = agent.submit(db,{'project':project,'kind':'review-shot','inputs':{
            'render_id':render,'question':question}},own_transaction=False)
        options = {k:request[k] for k in ('preview_boundary','protected_line','edition_id') if k in request}
        continuation = agent.submit(db,{'project':project,'kind':'continue-edit','inputs':{
            'review_id':review,'objective':objective,**options}},own_transaction=False)
    return {'render_id':render,'review_id':review,'continuation_id':continuation}


def active(agent, project, spec):
    edition,index=agent.load_timeline(project,spec['edition_id']) if 'edition_id' in spec else agent.load_timeline(project)
    base = agent.personal_file(edition['media'])
    if (edition['sha256'] != spec['edition_sha256'] or index['index_sha256'] != spec['timeline_sha256']
            or fingerprint(base) != edition['sha256']):
        raise ValueError('当前剪辑或时间线已更换，本分支须重新读证据。')
    return base,index


def resample_no_dialogue(agent, path, length, rejected):
    from verify_dsw_film_dialogue import verify

    limit = min(length/FPS,float(agent.probe(path)['format']['duration']))
    span = min(54,length)
    starts = sorted({max(0,length-span-12),max(0,length-span),max(0,length//4-span//2)}, reverse=True)
    windows = [[first,first+span] for first in starts if span >= 30
               and (first+span <= rejected[0] or first >= rejected[1])]

    def assess(window):
        audio = verify(path,'',window[0]/FPS,min(window[1]/FPS,limit),None,
                       on_dsw=True,expect_no_dialogue=True)
        return {'frames':window,'audio':audio['word_match']}

    with ThreadPoolExecutor(max_workers=2) as pool:
        return list(pool.map(assess,windows))


def decide(agent, db, job, spec, out):
    from film_case_learning import lessons
    from local_story_gateway import generate_json
    project = job['project']
    base,index = active(agent,project,spec)
    at = spec['boundary']
    review = completed(agent,db,project,spec['review_id'],'review-shot')
    rendered = completed(agent,db,project,review['render_id'],'render')
    path = agent.personal_file(rendered['artifact'])
    report = agent.personal_file(review['artifact'])
    observed = json.loads(report.read_text())
    if (fingerprint(path) != rendered['sha256'] or review['sha256'] != rendered['sha256']
            or observed['sha256'] != rendered['sha256'] or observed['state'] != 'sampled_review'
            or (review.get('artifact_sha256') and fingerprint(report) != review['artifact_sha256'])):
        raise ValueError('审核报告与实际原片不匹配。')
    if review['finding'] in {'contradicted','uncertain'} and not spec.get('repair_route'):
        child=agent.submit(db,{'kind':'route-rejection','project':project,
                               'inputs':{'rejected_id':spec['review_id'],'fact':spec['objective']}})
        receipt=out/'decision.json'
        write_receipt(receipt,{'state':'evidence_pending','required_fact':spec['objective'],
                              'review_id':spec['review_id'],'next_job':child,
                              'reason':'抽帧只提供疑点，按原剧情事实进入按需取证。'})
        return {'state':'evidence_pending','artifact':str(receipt),'artifact_sha256':fingerprint(receipt),
                'next_job':child}
    if repair := spec.get('repair_route'):
        approved = completed(agent,db,project,repair,'route-rejection')
        route_path = agent.personal_file(approved['artifact'])
        decision = json.loads(route_path.read_text())
        if (approved['route'] != 'Repair' or fingerprint(route_path) != approved['artifact_sha256']
                or decision['fact'] != spec['objective'] or decision['rejected_id'] != spec['previous_verification']):
            raise ValueError('返修须沿用有据分流的同一剧情事实与退件。')
    n = agent.frame_count(path)
    before = [p for p in index['picture'] if p['timeline_frames'][0] < at]
    if any(p['source_sha256'] == rendered['sha256'] for p in before):
        raise ValueError('同一原片已经用于该分支，不能重复入剪。')
    earlier = None
    if prior := spec.get('previous_verification'):
        previous = completed(agent,db,project,prior,'verify-edit')
        saved = agent.personal_file(previous['artifact'])
        if previous['state'] != 'held' or fingerprint(saved) != previous['artifact_sha256']:
            raise ValueError('仅允许复验未通过的分支进入一次定点复修。')
        failed = json.loads(saved.read_text())
        old = failed['branch']['plan']
        if (old['source_sha256'] != rendered['sha256'] or old['spec'].get('previous_verification') or
                any(old['spec'][key] != spec[key] for key in ('edition_sha256','boundary','review_id'))):
            raise ValueError('第二轮不能更换题目、工作剪或重复迭代。')
        earlier = {'rejected_window':old['frames'],'cut_evidence':failed['cut_evidence'],
                   'audio':failed['audio']['word_match']}
    receipt = out/'decision.json'
    if receipt.is_file():
        record = json.loads(receipt.read_text())
    else:
        choices = None
        experience = []
        if earlier and earlier['audio']=='unexpected_speech':
            experience = lessons(db,project,['unexpected-source-speech'])
            checked = resample_no_dialogue(agent,path,n,earlier['rejected_window'])
            write_receipt(out/'audio-windows.json',{'source_sha256':rendered['sha256'],'samples':checked})
            choices = [row['frames'] for row in checked if row['audio']=='no_dialogue_detected']
            if not choices:
                decision = {'route':'hold','frames':None,'crop':None,'visible':'原片改变待复核',
                            'gain':'优先保留此前已核验的工作剪',
                            'next':'当前素材复查不到可用的无对白区间，改用另一条有实际动作的候选。'}
                write_receipt(receipt,{'state':'held','model':'source audio preflight','spec':spec,
                    'source':str(path),'source_sha256':rendered['sha256'],'review_id':spec['review_id'],
                    'decision':decision})
                return {'state':'held','artifact':str(receipt),'artifact_sha256':fingerprint(receipt)}
        agent.configure_text()
        frames = (sorted({n for first,stop in choices for n in (first,(first+stop)//2,stop-1)})
                  if choices else sorted({round((n-1)*i/8) for i in range(9)}))
        with agent.film_experience.applying('edit'):
            answer = generate_json(
                '作为影片导演审查实际画面。前两图是已登记的上镜尾部，其余为待处理原片。'
                '把目标拆成必须成立的剧情事实与现有画面能承载的动作。原剧情职责必须完整保留。可以换表达方式与揭示时序；缺证时填 hold。'
                '只有确实看得到行为、完成结果且画内无人发言时才选最小连续窗口，保留同期声由后续工具核验。'
                '如果必须补拍或没有可复用的画面，填 hold，提一个具体可验证的下一动作。'
                '输出 JSON {"route":"use|hold","frames":[起帧,止帧],"crop":null或[x,y,w,h],'
                '"visible":"画中动作和结果","gain":"观众能理解的新事实","next":"下一拍应验证的动作"}。'
                'use 窗口 30 至120 帧，尾帧不含。crop 用真实1536x864坐标，保持16:9，最小832x468。'
                '提供 dialogue_free_windows 时，frames 只能逐字选这份已转写核验清单中的一对。'
                '画面没有从动作起点发展到收束时，不能写该动作已完成。'
                + agent.json_text({'objective':spec['objective'],'frames_seen':frames,'source_frames':n,
                    'dialogue_free_windows':choices,
                    'question':observed['question'],'finding':review['finding'],
                    'observations':observed['observations'][-5:],
                    'previous_verification':earlier,'related_repair_evidence':experience}), 5300,
                images=[sample(base,(at-20)/FPS),sample(base,(at-3)/FPS),
                        *(sample(path,frame/FPS) for frame in frames)])
        route = answer.get('route')
        if route not in {'use','hold'} or any(not isinstance(answer.get(k),str) or not 0<len(answer[k].strip())<=400
                                              for k in ('visible','gain','next')):
            raise ValueError('续剪决定缺少可核实的动作、后果或下一拍。')
        record = {'state':'held','model':'gpt-6-luna','spec':spec,'source':str(path),
                  'source_sha256':rendered['sha256'],'review_id':spec['review_id'],'decision':answer}
        if experience:
            record['learned_methods'] = [item['方法'] for item in experience]
        if route == 'use':
            crop = answer.get('crop')
            first, crop = validate_action({'tool':'crop' if crop else 'trim','frames':answer.get('frames'),
                                           'crop':crop,'reason':answer['gain']},n)
            agent.require_clean_source_window(agent.ROOT, rendered['sha256'], *first)
            if choices is not None and first not in choices:
                raise ValueError('复修选段没有绑定工具确认的无对白区间。')
            if not earlier or (first != earlier['rejected_window']
                               and abs(first[0]-earlier['rejected_window'][0]) + abs(first[1]-earlier['rejected_window'][1]) >= 12):
                record.update(state='planned',frames=first,crop=crop)
            else:
                record['reason'] = '复修未提出有实质变化的新选段。'
        write_receipt(receipt,record)
    result = {'state':record['state'],'artifact':str(receipt),'artifact_sha256':fingerprint(receipt)}
    if record['state'] == 'planned':
        child = agent.submit(db,{'project':project,'kind':'prepare-edit',
                                 'inputs':{'decision_id':job['id']}})
        result['next_job'] = child
    return result


def create_branch(base, source, at, frames, crop, output, has_subtitles):
    first,last = frames
    n = last-first
    geom = ''
    if crop:
        x,y,w,h = crop
        geom = f'crop={w}:{h}:{x}:{y},scale=1536:864:flags=lanczos,'
    sound = 'aformat=sample_rates=48000:channel_layouts=stereo'
    command = ['ffmpeg','-nostdin','-v','error','-xerror','-y','-filter_complex_threads','2',
               '-threads','2','-i',str(base),'-threads','2','-i',str(source),'-filter_complex',
               f'[0:v]trim=end_frame={at},setsar=1,setpts=PTS-STARTPTS[lv];'
               f'[0:a]{sound},atrim=end_sample={at*2000},asetpts=PTS-STARTPTS[la];'
               f'[1:v]trim=start_frame={first}:end_frame={last},{geom}setsar=1,setpts=PTS-STARTPTS[rv];'
               f'[1:a]{sound},atrim=start_sample={first*2000}:end_sample={last*2000},asetpts=PTS-STARTPTS[ra];'
               '[lv][la][rv][ra]concat=n=2:v=1:a=1[v][a]',
               '-map','[v]','-map','[a]']
    if has_subtitles:
        command += ['-map','0:s','-c:s','copy']
    command += ['-c:v','libx264','-preset','veryfast','-crf','19','-pix_fmt','yuv420p',
                '-threads','2','-c:a','aac','-b:a','256k','-t',str((at+n)/FPS),
                '-movflags','+faststart',str(output)]
    subprocess.run(command,check=True,capture_output=True,timeout=240)


def write_project(base, source, at, frames, out):
    first,last = frames
    mlt = ET.Element('mlt',{'producer':'timeline'})
    ET.SubElement(mlt,'profile',{'frame_rate_num':'24','frame_rate_den':'1','width':'1536','height':'864',
                               'progressive':'1','sample_aspect_num':'1','sample_aspect_den':'1',
                               'display_aspect_num':'16','display_aspect_den':'9','colorspace':'709'})
    for key,path in [('base',base),('take',source)]:
        node = ET.SubElement(mlt,'chain',{'id':key})
        ET.SubElement(node,'property',{'name':'resource'}).text = str(path)
    seq = ET.SubElement(mlt,'playlist',{'id':'timeline'})
    ET.SubElement(seq,'entry',{'producer':'base','in':'0','out':str(at-1)})
    ET.SubElement(seq,'entry',{'producer':'take','in':str(first),'out':str(last-1)})
    pending = out.with_suffix('.part')
    ET.ElementTree(mlt).write(pending,encoding='utf-8',xml_declaration=True)
    pending.replace(out)


def prepare(agent, db, job, inputs, out):
    project = job['project']
    parent = completed(agent,db,project,inputs['decision_id'],'continue-edit')
    path = agent.personal_file(parent['artifact'])
    if parent['state'] != 'planned' or fingerprint(path) != parent['artifact_sha256']:
        raise ValueError('仅可执行完整且未改变的续剪决定。')
    plan = json.loads(path.read_text())
    base,index = active(agent,project,plan['spec'])
    take = agent.personal_file(plan['source'])
    if fingerprint(take) != plan['source_sha256']:
        raise ValueError('续剪原片已改变。')
    at = plan['spec']['boundary']
    first,last = plan['frames']
    media = out/'working-cut.mp4'
    receipt = out/'branch.json'
    if not receipt.is_file():
        for item in (base,take):
            streams = agent.probe(item)['streams']
            v = next(s for s in streams if s['codec_type']=='video')
            if (v['width'],v['height'],v['avg_frame_rate']) != (1536,864,'24/1') or not any(
                    s['codec_type']=='audio' for s in streams):
                raise ValueError('续剪要求同规格的原生864p、24帧视频及原声。')
        with_subtitles = any(s['codec_type']=='subtitle' for s in agent.probe(base)['streams'])
        pending = out/'pending.mp4'
        create_branch(base,take,at,(first,last),plan['crop'],pending,with_subtitles)
        if agent.frame_count(pending) != at+last-first:
            raise ValueError('实际导出帧数与剪辑计划不一致。')
        pending.replace(media)
        segment = take
        segment_frames = (first,last)
        if plan['crop']:
            # MLT uses the exact prepared crop as the replacement clip.
            from film_timeline_access import extract_continuous
            segment = out/'prepared-take.mp4'
            extract_continuous(media,at,at+last-first,segment)
            segment_frames = (0,last-first)
        project_path = out/'edit.mlt'
        write_project(base,segment,at,segment_frames,project_path)
        delta = {'timeline_frames':[at,at+last-first],'source_frames':[first,last],
                 'source_locator':str(take),'source_sha256':plan['source_sha256'],'transform':plan['crop']}
        protected = [s for s in index['protected'] if s['timeline_frames'][1]<=at]
        branch = {'fps':FPS,'frames':at+last-first,'picture':[
            *[s for s in index['picture'] if s['timeline_frames'][1]<=at],delta],'protected':protected}
        validate_index(branch,branch['frames'])
        write_receipt(receipt,{'media':str(media),'media_sha256':fingerprint(media),'project':str(project_path),
            'project_sha256':fingerprint(project_path),'timeline':branch,'plan':plan})
    child = agent.submit(db,{'project':project,'kind':'verify-edit','inputs':{'prepare_id':job['id']}})
    return {'state':'prepared','artifact':str(receipt),'artifact_sha256':fingerprint(receipt),'next_job':child}


def verify(agent,db,job,inputs,out):
    from film_rejection import review_scope
    from local_story_gateway import generate_json
    from verify_dsw_film_dialogue import verify as transcribe

    project = job['project']
    stage = completed(agent,db,project,inputs['prepare_id'],'prepare-edit')
    prepared = agent.personal_file(stage['artifact'])
    if fingerprint(prepared) != stage['artifact_sha256']:
        raise ValueError('待复验分支回执已变化。')
    branch = json.loads(prepared.read_text())
    media = agent.personal_file(branch['media'])
    edit = agent.personal_file(branch['project'])
    if fingerprint(media) != branch['media_sha256'] or fingerprint(edit) != branch['project_sha256']:
        raise ValueError('待复验的导出或工程已变化。')
    plan = branch['plan']
    active(agent,project,plan['spec'])
    at,total = plan['spec']['boundary'],branch['timeline']['frames']
    actual = float(agent.probe(media)['format']['duration'])
    audio = transcribe(media,'',at/FPS,min(total/FPS,actual),None,on_dsw=True,expect_no_dialogue=True)
    line = plan['spec'].get('protected_line')
    original = (transcribe(media,line['text'],line['frames'][0]/FPS,line['frames'][1]/FPS,None,on_dsw=True)
                if line else None)
    state = 'held'
    evidence = {'reason':'新增区间检出对白，或原句复验不同。'}
    if audio['exact'] and (original is None or original['exact']):
        agent.configure_text()
        times = [at-17,at-4,at,at+(total-at)//2,total-1]
        evidence = generate_json(
            '只核实际成片是否交代了 objective 中不可变的关键因果。前两图为上镜，后三张为新镜头。'
            '写清观众会看到谁做了什么以及它能否引出下一步。visible_claim 和 intended_gain 只帮助定位，不能降低 objective。'
            '自行选择与关键事实相关的检查。可放过轻微画面细节、非关键表演、形式选择或环境声，写进 tolerated，解释为何不会误读。'
            '身份、动作、空间、情绪或关键对白确有疑点时，才在 concern 加一项连续音画取证并写明具体误读；其余填 null。'
            '抽帧不足时用 uncertain。tolerated 不覆盖关键事实、受保护对白与音画技术要求。'
            '输出 JSON {"story":"pass|fail|uncertain","reason":"实际所见及误读",'
            '"concern":null或{"kind":"identity|action|space|emotion|dialogue","question":"具体疑点"},'
            '"tolerated":[{"kind":"visual_detail|performance_detail|editorial_style|ambient_detail",'
            '"observation":"实际小瑕疵","impact":"为什么不改变关键理解"}]}。'
            + agent.json_text({'visible_claim':plan['decision']['visible'],'intended_gain':plan['decision']['gain'],
                               'objective':plan['spec']['objective'],'frame_times':times}),4600,
            images=[sample(media,f/FPS) for f in times])
        evidence = review_scope(evidence)
        if evidence['story']=='pass' and evidence['concern'] is None:
            state = 'verified_working_branch'
    receipt = out/'verification.json'
    # The compact branch is kept for operator review. It does not replace the production master.
    write_receipt(receipt,{'state':state,'branch':branch,'audio':audio,'protected_line':original,
                           'cut_evidence':evidence})
    result = {'state':state,'artifact':str(receipt),'artifact_sha256':fingerprint(receipt)}
    if state == 'verified_working_branch':
        for dest,src in ((out/'working-cut.mp4',media),(out/'edit.mlt',edit)):
            if not dest.exists():
                os.link(src,dest)
            if fingerprint(dest) != fingerprint(src):
                raise ValueError('回传绑定的分支文件与已复验版本不同。')
        bundle = out/'edit-project.zip'
        if not bundle.exists():
            archive = out/'portable.mlt'
            project_xml = ET.parse(edit)
            temporary = out/'edit-project.part'
            with ZipFile(temporary,'w',compression=ZIP_STORED) as z:
                names = {'base':'media/base.mp4','take':'media/take.mp4'}
                for chain in project_xml.getroot().findall('chain'):
                    prop = chain.find('./property[@name="resource"]')
                    source = agent.personal_file(prop.text)
                    target = names[chain.get('id')]
                    z.write(source,target)
                    prop.text = target
                project_xml.write(archive,encoding='utf-8',xml_declaration=True)
                z.write(archive,'edit.mlt')
                z.write(receipt,'verification.json')
            temporary.replace(bundle)
            archive.unlink()
        result.update(media=str(out/'working-cut.mp4'),media_sha256=branch['media_sha256'],
                      edit_project=str(bundle),edit_project_sha256=fingerprint(bundle))
    else:
        result['next_job'] = agent.submit(db,{'project':project,'kind':'route-rejection',
                        'inputs':{'rejected_id':job['id'],'fact':plan['spec']['objective']}})
    return result
