"""Compare one real production shot against its version-bound art reference."""

from base64 import b64encode
from io import BytesIO
import json
import subprocess

from PIL import Image

from film_edges import write_receipt
from media_segments import fingerprint


def reference_sample(path):
    with Image.open(path) as source:
        picture=source.convert('RGB')
    picture.thumbnail((640,640))
    data=BytesIO()
    picture.save(data,'JPEG',quality=84)
    return b64encode(data.getvalue()).decode('ascii')


def shot_sample(path, seconds, width=640):
    data=subprocess.check_output(['ffmpeg','-v','error','-nostdin','-ss',str(seconds),'-i',str(path),
                                  '-map','0:v:0','-vf',f'scale={width}:-2','-frames:v','1',
                                  '-f','image2pipe','-c:v','mjpeg','-threads','1','pipe:1'],timeout=15)
    if not data:
        raise ValueError('首镜没有返回实际抽样画面。')
    return b64encode(data).decode('ascii')


def inspect(agent, db, row, inputs, out):
    from film_project import job, production_bible, result, verified
    from local_story_gateway import generate_json

    source=job(db,inputs['render_id'])
    media=verified(agent,result(source),digest='sha256')
    profile=production_bible(agent,row['project'],{'visual_medium':''})
    if profile.get('profile_sha256')!=inputs['profile_sha256']:
        raise ValueError('首镜所对应的原画或身份版本已变化。')
    review_path=out/'visual-look.json'
    duration=float(agent.probe(media)['format']['duration'])
    if not 0.5 <= duration <= 30:
        raise ValueError('风格抽查只接受一条已渲染完成的镜头。')
    render_inputs=json.loads(source['inputs'])
    medium=profile['visual_medium']
    if name:=render_inputs.get('shot_contract'):
        path=agent.personal_file(name)
        if scoped_medium:=json.loads(path.read_text()).get('film_visual_medium'):
            verified(agent,{'path':name,'sha256':render_inputs['source_versions'][name]},'path','sha256')
            medium=scoped_medium
    reference_paths={agent.reference_source(ref) for ref in render_inputs.get('references',[])}
    references=[entry for entry in profile['approved_references'].values() if entry['path'] in reference_paths]
    # A previous take can be used as a comparison even when it used none of the approved plates.
    if not references:
        references=list(profile['approved_references'].values())
    references=references[:2]
    frames=[round(duration*fraction,3) for fraction in (.12,.44,.80)]
    diagrams=[reference_sample(entry['path']) for entry in references]
    diagrams.extend(shot_sample(media,second) for second in frames)
    agent.configure_text()
    answer=generate_json(
        '只校准首镜的美术媒介与身份。先给原画/身份参考，随后是实际回片抽帧。'
        '写清画面是否符合本版媒介，引用具体笔触、材质边缘、光泽或光线证据。'
        '脸在画面里不够清楚时用 not_visible。只有实际可见的人物脸部结构与本镜使用的身份参考冲突才评 drift。'
        '图样只用来判断画风和可见身份。禁止据此判动作时序、口型或成片质量。'
        '返回 JSON {"medium":"matches|drift|uncertain","identity":"matches|drift|not_visible",'
        '"evidence":"具体图号和实际所见","adjustment":"明确漂移时提供一条具体拍摄约束，其他情况填空"}。'
        +agent.json_text({'medium':medium,'reference_roles':[entry['kind'] for entry in references],
                         'time_seconds':frames}),2000,images=diagrams)
    if (answer.get('medium') not in {'matches','drift','uncertain'}
            or answer.get('identity') not in {'matches','drift','not_visible'}
            or any(not isinstance(answer.get(key),str) or len(answer[key])>350 for key in ('evidence','adjustment'))
            or not answer['evidence'].strip()):
        raise ValueError('首镜风格抽查没有返回可观察的证据。')
    if not any(entry['kind']=='character' and entry['path'] in reference_paths for entry in references):
        answer['identity']='not_visible'
    write_receipt(review_path,{'render':source['id'],'media_sha256':fingerprint(media),
                               'profile_sha256':profile['profile_sha256'],'review':answer,'times':frames})
    return {'artifact':str(review_path),'artifact_sha256':fingerprint(review_path),
            'profile_sha256':profile['profile_sha256'],'render':source['id'],
            'medium':answer['medium'],'identity':answer['identity']}


METHODS = ('paint-opening', 'change-camera')


def redesign_dependencies(agent, db, project, inputs):
    from film_project import job, production_bible

    if set(inputs) != {'profile_sha256', 'reviews', 'prior'}:
        raise ValueError('拍法改造须提供画风版本、回片审看和此前的改法。')
    reviews, prior = inputs['reviews'], inputs['prior']
    if (not isinstance(reviews, list) or not 1 <= len(reviews) <= 4
            or not isinstance(prior, list) or len(prior) > len(METHODS)
            or any(not isinstance(item, str) for item in [*reviews, *prior])
            or len(set([*reviews, *prior])) != len(reviews) + len(prior)):
        raise ValueError('拍法改造需要同一项目、未重复的有限证据。')
    profile = inputs['profile_sha256']
    if profile != production_bible(agent, project, {'visual_medium': ''}).get('profile_sha256'):
        raise ValueError('拍法改造的美术版本已变化。')
    for ids, kind, states in ((reviews, 'film-look-review', {'completed'}),
                               (prior, 'film-look-redesign', {'completed', 'failed', 'blocked'})):
        for ident in ids:
            row = job(db, ident)
            if (row['project'] != project or row['kind'] != kind or row['state'] not in states
                    or json.loads(row['inputs']).get('profile_sha256') != profile):
                raise ValueError('拍法改造证据须属于同一项目及美术版本。')
    return reviews


def redesign(agent, db, row, inputs, out):
    """Choose an untried production change using the signed reviews and actual images."""
    from film_project import generate_reference_image, job, production_bible, result, verified
    from film_reference_checks import check_reference
    from local_story_gateway import generate_json

    project = row['project']
    redesign_dependencies(agent, db, project, inputs)
    profile = production_bible(agent, project, {'visual_medium': ''})
    reviews = [json.loads(verified(agent, result(job(db, ident))).read_text()) for ident in inputs['reviews']]
    previous = []
    for identifier in inputs['prior']:
        prior = job(db, identifier)
        if prior['state'] == 'completed':
            previous.append(json.loads(verified(agent, result(prior)).read_text()))
        else:
            work = out.parent / identifier / 'look-route.json'
            attempted = json.loads(agent.personal_file(work).read_text()) if work.is_file() else {}
            previous.append({'method': attempted.get('method'), 'error': prior['error']})
    current = reviews[-1]
    source = job(db, current['render'])
    media = verified(agent, result(source), digest='sha256')
    render_inputs = json.loads(source['inputs'])
    contract_path = agent.personal_file(render_inputs['shot_contract'])
    if (fingerprint(media) != current['media_sha256']
            or fingerprint(contract_path) != render_inputs['source_versions'][str(contract_path)]):
        raise ValueError('回片或其拍摄规格与审片证据不一致。')
    contract = json.loads(contract_path.read_text())
    medium = contract.get('film_visual_medium', profile['visual_medium'])
    original_paths = [agent.reference_source(item) for item in render_inputs['references']]
    references = [entry for entry in profile['approved_references'].values() if entry['path'] in original_paths]
    methods = [name for name in METHODS if name not in {item.get('method') for item in previous}]
    if len(original_paths) >= 5 or (current['review']['identity'] == 'drift'
                                     and not any(entry['kind'] == 'character' for entry in references)):
        methods = [name for name in methods if name != 'paint-opening']
    review_data = [dict(review=entry['review'], times=entry['times'], render=entry['render']) for entry in reviews]
    finding_is_actionable = any('drift' in (entry['review']['medium'], entry['review']['identity']) for entry in reviews)
    filenames = out / 'look-redesign.json'

    def finish(data):
        write_receipt(filenames, {**data, 'render': source['id'], 'reviews': inputs['reviews']})
        return {'artifact': str(filenames), 'artifact_sha256': fingerprint(filenames)}

    identity_at_risk = any(entry['review']['identity'] == 'drift' for entry in reviews)
    identity_seen = current['review']['identity'] == 'matches'
    allowed = list(methods) if finding_is_actionable else []
    if current['review']['identity'] != 'drift' and (not identity_at_risk or identity_seen):
        allowed.append('continue-with-note')
    if not allowed:
        return finish({'method': 'hold', 'usable': False, 'evidence': '缺乏足以继续使用的可见身份或画面证据。',
                       'prior': previous, 'findings': review_data})

    agent.configure_text()
    start = shot_sample(media, 0, width=1152)
    diagrams = [reference_sample(entry['path']) for entry in references[:2]]
    diagrams.extend([start, shot_sample(media, current['times'][1])])
    route_path = out / 'look-route.json'
    if route_path.is_file():
        answer = json.loads(route_path.read_text())
    else:
        answer = generate_json(
            '你负责让同一场戏换拍法。你看到已批准参考和回片的起始画面、动作中段。'
            '依据时码和实际画面判断原方案为何漂移。保住身份、衣着、持物、动作与结果、对白和视轴。'
            'paint-opening 使用 H3 Image 重画回片的起始画面并送回 H3 Video，'
            '若身份偏离则以批准人物图为生图底图。它适合画面媒介与参考没有统一的时候。'
            'change-camera 只能提供具体不同的机位、景别、相机运动或取景方案，'
            '例如让相机固定且有明确的侧光面来读出材质和受力。'
            '只改油画关键词或色彩形容词不算换拍法。跳过历史已试路径。'
            'continue-with-note 只适用于最新回片画风或材质轻微偏差但主体、动作证据及可读性成立。'
            '具体描述偏差、可读的依据和适用范围。明显错误或导致关键误读的内容不选它。'
            '确实无法保持关键动作、身份或对白时选 hold，并说明缺什么证据。'
            '返回 JSON {"method":"paint-opening|change-camera|continue-with-note|hold",'
            '"evidence":"时码、画面依据和换法或留用的理由",'
            '"instruction":"可直接执行的改法，或在交付记录写明的问题和复验范围"}。'
            + agent.json_text({'available': allowed, 'media': medium,
                               'shots': review_data, 'prior': previous, 'current': contract}), 2400,
            images=diagrams)
        if (not isinstance(answer, dict) or answer.get('method') not in {*allowed, 'hold'}
                or not isinstance(answer.get('evidence'), str) or not 0 < len(answer['evidence'].strip()) <= 900
                or not isinstance(answer.get('instruction'), str) or len(answer['instruction']) > 1300
                or (answer['method'] != 'hold' and not answer['instruction'].strip())):
            raise ValueError('拍法改造未给出有证据且可执行的不同路径。')
        write_receipt(route_path, answer)
    method = answer['method']
    if method == 'hold':
        return finish({**answer, 'usable': False})
    if method == 'continue-with-note':
        return finish({**answer, 'usable': True, 'review': inputs['reviews'][-1],
                       'source_sha256': current['media_sha256']})
    if method == 'change-camera':
        if answer['instruction'].strip() == contract['camera'].strip():
            return finish({**answer, 'usable': False, 'verification': '仍使用原机位。'})
        return finish({**answer, 'usable': True})

    anchor = start
    if current['review']['identity'] == 'drift':
        character = next(entry for entry in references if entry['kind'] == 'character')
        anchor = b64encode(agent.personal_file(character['path']).read_bytes()).decode('ascii')
    plate_path = out / 'opening-look.png'
    prompt = ('Create one 16:9 film opening keyframe. Keep the actual shot’s opening cast, posture, wardrobe, '
              'props, composition, physical support and geography. Apply the production medium over the entire frame, '
              'including skin, wardrobe, background and objects. Depict the exact opening instant before '
              'the performance changes posture, contact, gaze or prop ownership. '
              'No labels, graphic border or overlays. '
              + agent.json_text({'look': medium, 'opening': contract['opening']}))
    write_receipt(out / 'opening-brief.json', {'prompt': prompt, 'source_media': current['media_sha256'],
                                               'opening_at_seconds': 0, 'identity_reanchored': anchor != start})
    generate_reference_image(agent, plate_path, prompt, 1152, 640, source_image=anchor)
    check = generate_json(
        '检查新首帧。输入顺序为已批准参考、原回片首帧与动作中段、新首帧。'
        '新首帧须保留开场姿态、主体身份、地标、衣着、道具和主光，且真实体现批准的绘制材质。'
        '不要把中段动作搬到开场。需写实际看到的证据。'
        'people 只允许 none、distant、readable。须辨认脸时给原图 1152x640 的像素脸框。'
        '返回 JSON {\"usable\":true或false,\"evidence\":\"可见依据\",\"people\":\"none|distant|readable\",'
        '\"face_boxes\":[[左,上,右,下]]}。'
        + agent.json_text({'medium': medium, 'opening': contract['opening']}),
        1900, images=[*diagrams, reference_sample(plate_path)])
    if (not isinstance(check, dict) or type(check.get('usable')) is not bool
            or not isinstance(check.get('evidence'), str) or not check['evidence'].strip()):
        raise ValueError('首帧审片没有返回实际依据。')
    picture = {'role': 'composition', 'scope': 'opening-look', 'people': check.get('people'),
               'use': 'Approved opening framing, brushwork, light and material across the frame'}
    if check.get('face_boxes'):
        picture['face_boxes'] = check['face_boxes']
    if check['usable']:
        try:
            check_reference(picture, plate_path)
        except ValueError as exc:
            check = {**check, 'usable': False, 'technical_evidence': str(exc)}
    return finish({**answer, 'usable': check['usable'], 'verification': check,
                   'plate': str(plate_path), 'plate_sha256': fingerprint(plate_path), 'picture': picture})
