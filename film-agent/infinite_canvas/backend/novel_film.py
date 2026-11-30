"""Choose source material and build a locked plan for a short H3 film."""
import json
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar, copy_context
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
from threading import RLock
from time import monotonic

from device_impact import fingerprint
import film_method_research
import local_story_gateway
import lotus_promo
import sceneweave_film
from continuity_prompt_policy import SCREENPLAY_CONTINUITY
from film_cut_methods import EDITORIAL_CHOICES, EDITORIAL_POLICY, EVIDENCE_FIELDS, METHODS
from film_continuity import PROMOTIONAL_EDITING
from film_direction import DIRECTION_REQUEST, EFFECT_ROUTES, PALETTE_SLOTS, bind_direction_shots, validate_music_direction
from film_score import FOLEY, TRACKS, credits, foley_duration_limit
from film_speech import NATURAL_SPEECH, narration_fits_draft, normalized_words, speech_units
from film_style_router import FILM_STYLES, SCENE_PURPOSES, route_scene
from novel_adaptation import source_chunks
from shot_visual_style import PURPOSES, assign_night_jade
from video_prompts import (
    AESTHETIC_DIRECTION, STYLES, call_json as call_model_json, compile_prompt,
    first_frame_prompt, options, text_field, validate_shots, SHOT_TEXT_FIELDS,
)

MAX_NOVEL_CHARS = 480_000
MAX_FEATURE_CHARS = 640_000
FORMATS = {'trailer': '书籍预告片', 'scene': '单场试片', 'story': '完整单故事', 'feature': '全书改编长片'}
CREATIVE_DIRECTION = (
    '从原著中找一条有诱惑力、也有代价的世界规则，让角色用行动触碰它。'
    '根据情节判断是否需要让具体物件、空间规律或声音随人物关系变化。美术要能解释世界如何运转，'
    '通过尺度差、材质、光源、表演和声音展示奇观的后果。'
    '默认用可懂的因果顺序讲述，以有限视角、并置和延迟揭示组织悬念。'
    '倒叙、插叙和返回现在之前，用观众已见过的道具磨损、人物状态、动作、光源或空间关系建立可辨认的时间锚。'
    '画外声、音乐、字幕和旁白可加强提示，必须另有画面证据。回到现在时重新接住还未完成的行动。'
    '先选清作品从谁的经验切入、哪些事实先于解释和哪些可以由表演补出。作者性来自这个选择和它的节奏。'
    '若空间关系、具体物件、声音或留白自然获得第二层意义，让它随关系和动作发生变化。'
    '对照可以来自人物走位、并列时间、画外空间与不同结果，按故事选择，不给场景分配隐喻配额。'
    '让对抗、提问、告知、决定优先由角色在场对白和行动发生。每句对白给对方一个可见的反应或新选择。'
    '画外音用于内心、时间省略或原著的讽刺。把开端的问题、爆点前的危险、可见的转机和角色之后的做法写入画面。'
    '先让观众知道人物要什么、做错会失去什么，再用原著证据改变预期。关键揭示后保留角色行动与后果。'
    '用空间规则和人物选择制造冷峻的科技或奇幻反讽。让揭示改变观众对前一镜的理解，并留一个能辨认时空或视角的信号。'
    '让色彩变化由视角、光源或叙事转折触发。保留亮色、近黑白与克制底色的表达空间。'
    '在场面需要时用有剧情作用的复杂调度，例如带遮挡的空间揭示、沿人物动作转入另一时空的匹配剪辑，'
    '或声音先到再切入来源。其余镜头保持节奏流动，避免连续慢推。'
    '让生成视频发挥实拍困难的能力：可控的尺度跃迁、非现实材质变化、群体运动或空间变形。'
    '每处奇观只选一个主导变化，保留人物或地标作尺度参照。根据题材选择爆发、壮丽或诡异，避免给所有作品套同一种效果。'
    '值得用强特效时大胆拉开尺度和能量差：可把前景微观形变扩展到远景，或让空间沿可见方向逐层变化。'
    '特效须与布景发生交互，写清传播方向、照亮哪些表面、穿过何处被遮挡，以及峰值后留下什么。'
    '有叙事作用的特效按可见动作、材质、空间和剪辑语境选择 H3、程序生成镜头或叠加层。'
    '需要精确控制折射、火焰、几何变化或可读文字时，可让代码处理，并注明可调参数及与实拍镜头相接的画面或声音。'
    '避免无剧情信息的空镜、通用霓虹与故障特效、假深沉的金句和整齐划一的运镜。'
)
SHOT_DESIGN = (
    '每镜决定观众此刻新看见什么，以及为什么在这一刻看见。全片排除重复镜头；回到同一位置时使用不同动作、'
    '可辨的新状态或因信息差需要的另一个视点。景别随信息变化，关系镜交代站位，'
    '特写用于抉择、证据或反应，大全景交代规则与尺度。相邻镜避免重复同一种揭示方式。'
    '允许固定机位，让人物和环境在画内运动。camera 写机位相对演员的高低和方位、光轴、运动起止和停下的动机。'
    '运动沿人物行动或空间关系组织，视差、遮挡、脚下重心与速度相容，避免无动机的漂移。'
    '普通动作保持实际速度，说明何时准备、发力、接触、收住。省去没有判断或后果的等待，慢动作须交代用途。'
    '需要持续观察或延迟揭示时才用长镜。给出起势、发现和收束，节奏跟随表演与景深的变化。'
    'lighting 写具体主光和填光的来源、照射方向和软硬，及仍需读清的脸部半调、织物或接触位置。'
    'grade 写 vivid/monochrome/natural 中的一项，grade_reason 写剧情或光源动机，'
    'color_design 写此镜的主色、强调色、亮暗分配和强调色具体落在哪里，服从全片配色。'
    'composition 写第一、第二注意点、留白位置和前中后景的遮挡。机位切换后保住观众需要的视线或地标。'
    '把当前视频模型难以稳定表现的细节交给合适的手段。用反应、遮挡或剪切处理复杂动作，'
    '用旁白传达内心与反讽，用现场声先提示画外事件，用后期字幕交代必须精确显示的文字。'
    '为每镜写 screen_action，即实际交给 H3 的一个明确可见动作；'
    '需要多人合作、交接物体、复杂接触或连续因果时，优先拆为可单独拍清的动作和反应，'
    '每个镜头写出谁对谁或什么做了什么、接触点、动作开始和可见结果，不能把结果只写进旁白。'
    '同一人物使用身份参考并保持脸部特征、年龄、发型和衣物；配角与主角不能互换动作角色。'
    '镜头应给背景可见的适度运动，运动方向服从风向和空间，保留稳定地标。'
    '须准确显示的文字和数字由后期可编辑图层完成，提前写明该层的入点、位置和遮挡关系。'
    '若人物遇救、改变地点或时间被省略，给观众可辨认的原因或时空锚点。'
    'timing 写动作何时开始、何时变化、何时收住。last_frame 写收镜可见状态，'
    'continuity 写入镜到出镜的左右方向、注视目标、接触点、道具持有者和不能变化的锚点，按本镜所需取舍。'

    '遇到动作易漂移时写明实际支撑、用力和动作完成的证据。选身体反应需要的节拍，放慢由角色所知和犹疑决定。'
    '重复出现的服装、船帆和题纹按承载表面写底材、剪裁、固定纹样和可见光色，单镜只继承本场明确存在的装饰。'
    '跨镜等实际动作做到能接的位置。声桥指明真实声源和出入点，配乐不得遮盖完整对白。'
    'quality_check 写一项实际在成片中可以看到或听到的条件，例如触碰发生以后墙面才开始变化。'
    'handoff 写剪辑和声场怎样承接省下的信息，直接拍摄时写明保留的视觉重点。'
)
SPECTACLE_FIELD = ('"spectacle":null 或 {"setup":"稳定的空间与尺度参照",'
                   '"reveal":"一个高辨识度的实拍困难特效，写清运动方向、峰值和与布景的光影或遮挡交互",'
                   '"payoff":"可见结果或人物反应", "protected":"变化中须保持稳定的对象"},')
VISUAL_FIELDS = (
    '"visual_purpose":"action/wonder/record/ceremony",'
    '"visual_join":"hold/motivated","visual_trigger":"可见的切换触发点，延续时留空",'
)
VISUAL_DIRECTION = (
    'visual_purpose 表示当前画面用途，visual_join 用 hold 延续上一镜造型，或用 motivated 标记可见的切换。'
    '同一连续行动和光线默认 hold。motivated 须写具体触发点，人物设计、轴线、道具与地标继续保持。'
)
ART_DIRECTION = (
    '每项参考图都须有一句可核对的视觉辨识点 signature，另写 material_logic 指明具体材质、成因和受光表现。'
    '人物用一眼可辨的轮廓、重心和服装结构区分。非真人角色用头身比例、骨骼形态和姿态体现物种；'
    '道具写尺寸参照、制造方式与使用痕迹；'
    '场景写固定地标、空间尺度和真实的光源。超自然元素依照设定变化，其余比例、接触、重力与光影要可信。'
    'design_note 要区分原著事实与制作设计。image_prompt 是无文字、无拼贴的单主体参考图，沿用全片造型媒介。'
)
ASSET_FIELDS = ('id', 'name', 'kind', 'design_note', 'signature', 'material_logic', 'image_prompt')



planning_monitor = ContextVar('film_planning_monitor', default=None)


def split_planning_prompt(instruction,context):
    shared_keys={'title','bible','visual_purposes','style_guide','direction_craft','shot_routes',
                 'direction_profile','look','profile','routes','cut_methods','editorial_policy',
                 'editing_triggers','cut_evidence','effect_routes','scene_purposes','assets','method_library'}
    common={key:value for key,value in context.items() if key in shared_keys}
    changing={key:value for key,value in context.items() if key not in shared_keys}
    prefix=instruction+'\n同一项目稳定资料：\n'+json.dumps(
        common,ensure_ascii=False,sort_keys=True,separators=(',',':'))
    tail='本轮资料，与前条稳定资料一起使用：\n'+json.dumps(
        changing,ensure_ascii=False,separators=(',',':'))
    return prefix,tail


def same_request_attempt(previous, digest, context):
    """A rejected response only accompanies the exact task that produced it."""
    if previous.get('request_sha256')!=digest:
        return []
    fields=('step','expected','actual','response','checkpoint','contract_issue')
    actual={key:previous[key] for key in fields if key in previous}
    allowed=context.get('allowed_event_ids')
    if isinstance(allowed,list) and isinstance(actual.get('response'),dict):
        rows=actual['response'].get('shots')
        if isinstance(rows,list) and any(
                isinstance(row,dict) and (row.get('event') not in allowed
                   or row.get('dialogue_event') is not None and row['dialogue_event'] not in allowed)
                for row in rows):
            actual.pop('response',None)
    return [actual]


def call_json(instruction, context, settings, max_tokens):
    monitor = planning_monitor.get()
    request = json.dumps([instruction, context], ensure_ascii=False, sort_keys=True)
    digest = sha256(request.encode()).hexdigest()
    if monitor is not None:
        monitor.update(request_sha256=digest, request={'instruction':instruction,'context':context},
                       expected='Return valid JSON for the current stage', response=None, repair_applied=False)
        repair = monitor.get('repair')
        if repair and repair['target'] == digest:
            if repair.get('reuse_compatible_output') and isinstance(
                    (previous:=monitor.get('previous_failure',{})).get('response'),dict):
                response=deepcopy(previous['response'])
                monitor.update(response=response,repair_applied=True)
                return response
            instruction += '\n定点修复指令：' + repair['change']
            if repair.get('contract_issue'):
                instruction += '\n原验证器的失败字段：' + json.dumps(repair['contract_issue'],ensure_ascii=False)
            monitor['repair_applied'] = True
    if local_story_gateway.enabled():
        cache_scope=monitor.get('cache_scope') if monitor else None
        previous = monitor.get('previous_failure',{}) if monitor else {}
        routing = {'stage':(monitor or {}).get('step',{}).get('message','台本与导演规格'),
                   'attempts':same_request_attempt(previous,digest,context),
                   'evidence':{'planning_request_sha256':digest}}
        repeated_prefix,tail=split_planning_prompt(instruction,context)
        if local_story_gateway.on_dsw() and cache_scope and len(repeated_prefix)>=1250:
            response=local_story_gateway.generate_json(tail,max_tokens,repeated_prefix=repeated_prefix,
                                                       cache_scope=cache_scope,routing=routing)
        else:
            response=local_story_gateway.generate_json(
                instruction+'\n输入资料：\n'+json.dumps(context,ensure_ascii=False,separators=(',',':')),
                max_tokens,routing=routing)
    else:
        response = call_model_json(instruction, context, settings, max_tokens)
    if monitor is not None:
        monitor['response'] = response
    return response


def validate_source(text, kind):
    if not isinstance(kind, str) or kind not in FORMATS:
        raise ValueError('请选择预告片、单场短片或全书长片。')
    limit = MAX_FEATURE_CHARS if kind == 'feature' else MAX_NOVEL_CHARS
    if not isinstance(text, str) or not text.strip() or len(text) > limit:
        raise ValueError(f'请输入小说正文，当前片型单次最多 {limit // 10000} 万字符。超过上限请按卷制作。')


def trailer_chunks(source):
    chunks = source_chunks(source)
    if len(chunks) >= 3:
        return chunks
    # Some complete books use untitled sections. Keep exact offsets for those sources too.
    targets = (len(source) // 3, 2 * len(source) // 3)
    radius = len(source) // 12
    breaks = [0]
    for target in targets:
        positions = [target + m.end() - radius for m in re.finditer(
            r'[。！？.!?\n]', source[target - radius:target + radius])]
        breaks.append(min(positions, key=lambda position: abs(position - target), default=target))
    breaks.append(len(source))
    return [{'id': f'source_{index:05d}', 'label': label, 'start_char': start, 'text': source[start:end]}
            for index, (label, start, end) in enumerate(zip(('开篇', '中段', '后段'), breaks[:-1], breaks[1:], strict=True), 1)]


def reading_groups(chunks):
    groups = []
    for chunk in chunks:
        if not groups or sum(len(row['text']) for row in groups[-1]) + len(chunk['text']) > 30_000:
            groups.append([])
        groups[-1].append(chunk)
    return groups


def choose_passage(text, settings, progress):
    groups = reading_groups(source_chunks(text))
    candidates = []
    for index, group in enumerate(groups):
        progress('正在阅读小说并寻找有张力的情节', index, len(groups))
        picked = call_json(
            '你在为小说选拍短片。按陌生观众能否快速理解冲突、是否有可见行动、能否形成变化和余味来筛选。'
            '找有起因和结果的一段连续场景。'
            '只返回 JSON {"chunk_id":"输入片段 ID","excerpt":"从该片段逐字摘取连续原文，40–1800字符",'
            '"reason":"为什么这一段适合拍摄","overview":"本组原文中推动后续的事件和叙述语气"}。',
            {'chunks': [{'id': c['id'], 'text': c['text']} for c in group]}, settings, 3800)
        excerpt = text_field(picked, 'excerpt')
        source = next((row for row in group if row['id'] == picked.get('chunk_id') and excerpt in row['text']), None)
        if not source or not 40 <= len(excerpt) <= 1800:
            raise ValueError('候选情节没有匹配连续原文。请重新生成。')
        offset = source['start_char'] + source['text'].index(excerpt)
        candidates.append({'id': source['id'], 'excerpt': excerpt, 'chapter': source['label'],
                           'start_char': offset, 'end_char': offset + len(excerpt),
                           'reason': text_field(picked, 'reason'), 'overview': text_field(picked, 'overview')})
    if len(candidates) == 1:
        return candidates[0]
    progress('正在比较候选情节', len(groups), len(groups))
    winner = call_json(
        '比较候选，选一段拍成约一分钟的影片。优先比较：开场的可见冲突、观众需要多少前情、'
        '行动能否改变局面、结尾的吸引力及人物场景的制作可行性。只返回 JSON {"id":"所选候选的 ID"}。',
        {'candidates': candidates}, settings, 500)
    choice = next((item for item in candidates if item['id'] == winner.get('id')), None)
    if choice is None:
        raise ValueError('选段结果不属于候选原文。')
    return {**choice, 'overview': '\n'.join(item['overview'] for item in candidates)}


def read_trailer_source(source, title, settings, progress):
    chunks = trailer_chunks(source)
    batches = [(part + 1, group) for part in range(3)
               for group in reading_groups(chunks[part * len(chunks) // 3:(part + 1) * len(chunks) // 3])]
    def read_batch(batch):
        part, group = batch
        anchors = feature_anchors(group)
        if not anchors:
            raise ValueError('全书预告片需要有开篇、发展和后段正文。')
        result = call_json(
            '通读这个连续的小说片段，为全书预告片准备素材。用不超过 180 字概括人物选择、因果和本段结局，'
            '总结可以包含剧透。然后选 1–3 个独立、可见、在不泄露答案的情况下能增强预告的时刻。'
            '后段优先选代价、反应或危险临近的画面。找不到安全素材时返回空 moments。'
            '每个 anchor 从 passages 的编号取值，选能支撑所述动作的原文。只返回 JSON '
            '{"summary":"本段脉络","moments":[{"anchor":1,"action":"原文明示的可见动作",'
            '"appeal":"它能让观众期待什么"}]}。',
            {'title': title, 'part': part, 'passages': [[i, item['quote']] for i, item in enumerate(anchors, 1)]},
            settings, 2400)
        return part, group, anchors, result

    readers = int(os.environ.get('MORPHO_TRAILER_READ_WORKERS', '1'))
    if not 1 <= readers <= 3:
        raise ValueError('宣传片的分批阅读并发须在 1–3。')
    sections = []
    candidates = {}
    progress('正在通读原著并寻找预告片素材', 0, len(batches))
    context = copy_context()
    with ThreadPoolExecutor(max_workers=readers) as pool:
        results = pool.map(lambda batch: context.copy().run(read_batch,batch), batches)
        for index, (part, group, anchors, result) in enumerate(results):
            progress('正在通读原著并寻找预告片素材', index + 1, len(batches))
            summary = text_field(result, 'summary')
            moments = result.get('moments')
            if not isinstance(moments, list) or len(moments) > 3:
                raise ValueError(f'原著第 {index + 1} 批的预告候选格式无效。')
            sections.append({'part': part, 'summary': summary})
            by_id = {chunk['id']: chunk for chunk in group}
            seen = set()
            for moment in moments:
                anchor = moment.get('anchor') if isinstance(moment, dict) else None
                if type(anchor) is not int or not 1 <= anchor <= len(anchors) or anchor in seen:
                    raise ValueError(f'原著第 {index + 1} 批的预告候选引用无效或重复。')
                seen.add(anchor)
                evidence = anchors[anchor - 1]
                chunk = by_id[evidence['chunk_id']]
                quote = evidence['quote']
                start = evidence['offset'] + len(quote) - len(quote.lstrip())
                excerpt = quote.strip()
                end = start + len(excerpt)
                key = f'moment_{index + 1:02d}_{anchor}'
                candidates[key] = {'part': part, 'chapter': chunk['label'], 'chunk_id': chunk['id'],
                                   'start_char': start, 'end_char': end, 'excerpt': excerpt,
                                   'action': text_field(moment, 'action'), 'appeal': text_field(moment, 'appeal')}
    if {item['part'] for item in candidates.values()} != {1, 2, 3}:
        raise ValueError('预告片未找到覆盖全书三段的安全情节。请核对上传范围或重新生成。')
    return {'sections': sections, 'candidates': candidates}


def bind_trailer_shots(raw, candidates):
    shots = raw.get('shots')
    if not isinstance(shots, list) or not shots:
        raise ValueError('全书预告片缺少可生成的镜头。')
    used = {}
    for shot in shots:
        key = shot.get('moment_id') if isinstance(shot, dict) else None
        if not isinstance(key, str) or key not in candidates:
            raise ValueError('预告镜头引用了未登记的原文时刻。')
        shot['trailer_beat'] = text_field(shot, 'trailer_beat')
        used[key] = candidates[key]
        shot['source_excerpt'] = used[key]['excerpt']
    if {item['part'] for item in used.values()} != {1, 2, 3}:
        raise ValueError('预告须从原著前、中、后三段取材。')
    return used


VISUAL_DIRECTION_GUIDANCE = (
    'visual_direction 只规定全片画面的媒介、材质、色光和摄影质感。用作本片画风描述。'
    '保留原著、创作 brief、题材和已锁导演选择。按场景行动具体化构图、站位、景别、用光和色彩，'
    '不要把某一镜的对象、效果或构图复制到全片。若有 visual_medium 字段，用一句短小可拍的描述落实共同媒介与材质。'
)


def visual_direction_context(settings):
    direction = settings.get('visual_direction')
    return {'visual_direction': direction} if direction else {}


def make_direction_profile(title, context, settings, *, accepted=None, on_accept=None):
    genre = settings.get('aesthetic_genre', 'general')
    recipe = FILM_STYLES[genre]
    shape = {
        'palette': {k:'具体用色和层次' for k in PALETTE_SLOTS},
        'signals': {'neutral':'无强调色', '物件简称':'强调色与画面内载体'},
        'roles': {'角色或群体名称':'轮廓、材质与可识别特征'},
        'craft': {'viewpoint':'观众跟谁看、何时改变', 'composition':'机位、纵深与演员调度',
                  'lighting':'光源、明暗对比和转调条件', 'rhythm':'动作、静默、切点和声场'},
    }
    visual = visual_direction_context(settings)
    source = {'title':title, 'story':context, 'look':settings.get('style_guide', recipe['look']),
              'scenes':recipe['scenes'], **visual}
    instruction = (
        '把影片当作有作者观点的数字艺术作品。先确定观众通过谁、以什么位置看见故事，'
        '再用演员调度、光、空间、质感、声画节奏表达这一观点。普通表演也应有明确的观察位置与形式。'
        '主动寻找最适合强化表达的转折，考虑具体摄影、声音、剪辑或程序画层；用已经建立的场面条件作判断。'
        '只有确实能改变观众理解且有可见触发与后果时才用变形或奇观。'
        'signals 必须包含 neutral，其余强调色要写可见载体。roles 只列已出现的人或群体。'
        '只返回 required 对应的 JSON 字段。')
    instruction += film_method_research.preference(settings)
    if visual:
        instruction += VISUAL_DIRECTION_GUIDANCE
    fixed_keys = {'palette':set(PALETTE_SLOTS), 'signals':{'neutral'}, 'craft':set(shape['craft'])}

    def entries(result, key):
        group = result.get(key)
        if not isinstance(group, dict):
            return {}
        return {name:value for name,value in group.items()
                if isinstance(name,str) and name.strip() and '\ufffd' not in name
                and (key not in {'palette','craft'} or name in fixed_keys[key])}

    def valid(value):
        return isinstance(value,str) and bool(value.strip()) and '\ufffd' not in value

    def expected(key, values):
        return sorted(fixed_keys.get(key,set()) | set(values))

    plan = dict(accepted or {})
    for group, focus in (
            (('palette','signals'), '只确定底色、可见的强调色及其含义。'),
            (('roles',), 'roles 是对象，键写简短角色或群体名，每个值直接写一句可见的外形特征。'
                         '例如 {"roles":{"守军":"灰布披肩，身影总在城墙上方"}}。值不用子对象。'),
            (('craft',), 'craft 是包含 viewpoint、composition、lighting、rhythm 的对象，每个值写一条可执行的拍法。')):
        pending = []
        for key in group:
            values = entries(plan,key)
            if not values or not all(valid(values.get(name)) for name in expected(key,values)):
                pending.append(key)
        if not pending:
            continue
        scope = {**source, 'required':{k:shape[k] for k in pending}, 'accepted':dict(plan)}
        previous = (planning_monitor.get() or {}).get('previous_failure') or {}
        prior_scope = (previous.get('request') or {}).get('context') or {}
        replay = (isinstance(previous.get('response'),dict)
                  and set(prior_scope.get('required',{})) == set(pending)
                  and json.dumps({k:prior_scope.get(k) for k in source},sort_keys=True)==json.dumps(source,sort_keys=True))
        part = previous['response'] if replay else call_json(instruction + focus, scope, settings, 5200)
        proposed = {key:entries(part,key) for key in pending}
        wanted = {key:expected(key,values) for key,values in proposed.items()}
        kept = {key:{name:value.strip() for name,value in values.items() if valid(value)}
                for key,values in proposed.items()}
        patch_history = []
        for method in ('update_invalid', 'reexpress_invalid'):
            missing = {key:[name for name in wanted[key] if name not in kept[key]] for key in pending
                       if not kept[key] or set(wanted[key])-kept[key].keys()}
            if not missing:
                break
            patch = call_json(
                '修订导演规格中未成立的条目。accepted 中已成立的条目保持原样。'
                '只填 required 里的组，并按 invalid_entries 指定的键给值；空列表表示该组尚无实际条目。'
                + ('原措辞已失败，改用短小、完全重新组织的可执行画面描述。'
                   if method=='reexpress_invalid' else '') + focus,
                {**scope, 'required':{k:shape[k] for k in missing}, 'invalid_entries':missing,
                 'accepted':{**plan, **{k:v for k,v in kept.items() if v}}, 'prior_output':part,'prior_repairs':patch_history},
                settings, 5200)
            for key, names in missing.items():
                kept[key].update({name:value.strip() for name,value in entries(patch,key).items()
                                  if (not names or name in names) and valid(value)})
            patch_history.append({'method':method,'targets':missing,'returned':patch})
        invalid = {key:[name for name in wanted[key] if name not in kept[key]] for key in pending
                   if not kept[key] or set(wanted[key])-kept[key].keys()}
        if invalid:
            raise ValueError(f'影片导演规格仍缺少有效字段：{", ".join(invalid)}。')
        plan.update(kept)
        if on_accept is not None:
            on_accept(dict(plan))
    return {'genre': genre, **{key: plan[key] for key in shape}}


def plan_direction_for_shots(title, act, shots, assets, profile, settings, incoming=None, *,
                             previous_shot=None, cached=None, persist=None, record_recovery=None):
    keep = ('beat', 'screen_action', 'first_frame', 'last_frame', 'camera', 'clip_seconds',
            'composition', 'lighting', 'continuity', 'reference_ids', 'spectacle', 'handoff', 'dialogue', 'sound')

    research_used = False

    def write_batch(batch):
        nonlocal incoming, previous_shot, research_used
        context = {'title': title, 'profile': profile, 'act': act,
                   'incoming_signal': incoming['signal_id'] if incoming is not None else None,
                   'incoming_palette': incoming.get('palette_id') if incoming is not None else None,
                   'incoming_shot': ({key: previous_shot.get(key) for key in
                                      ('last_frame', 'handoff', 'continuity', 'screen_action')} if previous_shot else None),
                   'scene_purposes': SCENE_PURPOSES,
                   'routes': {purpose: route_scene(profile['genre'], purpose) for purpose in SCENE_PURPOSES},
                   'cut_methods': METHODS,
                   'editorial_policy': EDITORIAL_POLICY,
                   'editing_triggers': {purpose: {method: sorted(evidence) for method, evidence in choices}
                                        for purpose, choices in EDITORIAL_CHOICES.items()},
                   'cut_evidence': {**EVIDENCE_FIELDS,
                                    'registered-restyle': {'overlap_frames': '正整数帧数',
                                                          'anchors': [{'name': '实物名',
                                                                       'exit_xy': ['x', 'y'], 'entry_xy': ['x', 'y']}],
                                                          'requirement': '需要三组真实的非共线锚点与测量坐标。'}},
                   'effect_routes': EFFECT_ROUTES,
                   'shots': [{key: shot.get(key) for key in keep} for shot in batch],
                   'assets': [{key: asset[key] for key in ('id', 'name', 'kind', 'signature')}
                              for asset in assets]}
        visual = visual_direction_context(settings)
        context.update(visual, expressive_direction=settings.get('expressive_direction', True))
        digest = sha256(json.dumps(['direction-batch/v2', context], ensure_ascii=False,
                                  sort_keys=True).encode()).hexdigest()
        direction = cached.get(digest) if cached is not None else None
        if direction is None:
            request = DIRECTION_REQUEST + film_method_research.preference(settings)
            if visual:
                request += VISUAL_DIRECTION_GUIDANCE
            if local_story_gateway.on_dsw() and not research_used:
                request += film_method_research.LOOKUP_REQUEST
                context = {**context, 'method_library': film_method_research.index()}
            direction = call_json(request, context, settings, 7600)

            def validate_director(candidate):
                bind_direction_shots(deepcopy(batch), candidate.get('shots'), profile, incoming, require_plan=True)

            try:
                validate_director(direction)
            except ValueError as exc:
                direction = call_json(
                    request + '上一份导演规格未通过检查。请根据错误修订并逐镜返回完整规格，'
                    '当前请求内的 shot 从 1 开始连续编号，数量与输入镜头一致，不改变镜头本身。'
                    '现有素材未满足某种剪法时，可以选择能执行的另一种方法，并把未知条件交给 method_research。',
                    {**context, 'previous_direction': direction, 'validation_error': str(exc)}, settings, 9200)
            try:
                validate_director(direction)
                if local_story_gateway.on_dsw() and not research_used and direction.get('method_research') is not None:
                    from web_research import run_live_web_research

                    direction = film_method_research.consult(direction, context, settings, call_json=call_json,
                                                             validate=validate_director, search=run_live_web_research)
                bind_direction_shots(batch, direction.get('shots'), profile, incoming, require_plan=True)
            except ValueError as exc:
                raise sceneweave_film.InvalidScreenplay(str(exc)) from exc
            if cached is not None:
                cached[digest] = direction
                persist()
        else:
            bind_direction_shots(batch, direction.get('shots'), profile, incoming, require_plan=True)
        if receipt := direction.get('research_receipt'):
            research_used = True
            target = receipt.get('request', {}).get('shot', 1) - 1
            batch[target]['direction']['method_research'] = receipt
        previous_shot = batch[-1]
        incoming = previous_shot['direction']

    if record_recovery is None:
        write_batch(shots)
        return
    width = 4 if local_story_gateway.on_dsw() else len(shots)
    for offset in range(0, len(shots), width):
        batch=shots[offset:offset+width]
        try:
            recover_planning_range(write_batch,batch,'direction',record_recovery)
        except sceneweave_film.InvalidScreenplay as exc:
            # Executable camera, light and staging are already in the shot. This is creative enrichment.
            for shot in batch:
                if 'direction' not in shot:
                    shot['direction_advisory']={'state':'unapplied','reason':str(exc)}
            previous_shot=batch[-1]
            incoming=previous_shot.get('direction')


def standalone_window(source, title, settings):
    chunks = source_chunks(source)
    result = call_json(
        '从小说中选一条适合至少五分钟的完整故事。可以跨多个连贯章节。'
        '要有一位明确主角、能看见的目标和阻力、由原文支持的转折、选择与结果。'
        '从戏发生而不是背景百科进入，收在本次行动的后果，不把整个故事压成预告或一个孤立场面。'
        '角色对白能交涉、问答或作决定。镜头可从本段跨时空，须有已辨认的图像提示。'
        'from 和 through 使用给出的原文单元序号，选覆盖完整因果的连续范围。'
        '只返回 JSON {"from":1,"through":4,"goal":"角色要完成的事","obstacle":"风险",'
        '"choice":"改变做法的选择","consequence":"可拍的结果","why":"为何选择这条线"}。',
        {'title': title, 'source_map': [
            {'id': i, 'chapter': part['label'], 'opening': part['text'][:110], 'closing': part['text'][-110:]}
            for i, part in enumerate(chunks, 1)]}, settings, 1800)
    begin, end = result.get('from'), result.get('through')
    if (type(begin) is not int or type(end) is not int
            or not 1 <= begin < end <= len(chunks)):
        raise ValueError('完整单故事须明确覆盖原著中连续的情节范围。')
    return {'start_char': chunks[begin - 1]['start_char'], 'end_char': chunks[end - 1]['end_char'],
            **{key: text_field(result, key) for key in ('goal', 'obstacle', 'choice', 'consequence', 'why')}}


def prepare_short_screenplay(source, title, kind, settings, progress, *, revision=None):
    """Run the exact same screenplay stages used before the video storyboard."""
    def writer(instruction, context, budget):
        return call_json(instruction, context, settings, budget)

    if kind == 'trailer':
        reading = read_trailer_source(source, title, settings, progress)
        progress('正在按 Lotus 方法选片与设计节奏', 0, 1)
        editorial = lotus_promo.plan_trailer(title, reading, writer, revision=revision)
        events = {key: reading['candidates'][key] for key in editorial['beats']}
        context = {'whole_book': {'sections': reading['sections'], 'candidates': events}}
    else:
        passage = choose_passage(source, settings, progress)
        events = {'scene': passage}
        editorial = None
        context = {'selected_passage': passage}
    progress('SceneWeave 2.0 正在写台本', 0, 1)
    screenplay = sceneweave_film.write_screenplay(title, kind, events, writer, editorial=editorial, revision=revision)
    return context, editorial, screenplay


def restore_trailer_screenplay(record, source, title):
    """Reuse the selected, reviewed screenplay only for its original source edition."""
    if not isinstance(record, dict) or record.get('title') != title or record.get('source_sha256') != sha256(source.encode()).hexdigest():
        raise ValueError('保存的台本与本次原著版本不符。')
    context = record['source']
    candidates = context['whole_book']['candidates']
    for row in candidates.values():
        start, end = row['start_char'], row['end_char']
        if not (0 <= start < end <= len(source)) or source[start:end] != row['excerpt']:
            raise ValueError('保存的台本含有无法在原著定位的情节。')
    editorial = record['editorial']
    if editorial.get('version') != lotus_promo.VERSION:
        raise ValueError('保存的选段来自另一版宣传片流程。')
    lotus_promo.validate_plan({**editorial, 'beats': [
        {'moment_id': key, **value} for key, value in editorial['beats'].items()]}, candidates)

    screenplay = record['screenplay']
    if screenplay.get('version') != sceneweave_film.VERSION or list(screenplay['beats']) != list(editorial['beats']):
        raise ValueError('保存的台本流程版本或拍点顺序不符。')
    rows = []
    for event, beat in screenplay['beats'].items():
        lines = {line['line_id']: line for line in beat['dialogue']}
        for step in beat['steps']:
            rows.append({**step, 'event_id': event, 'dialogue': [lines[key] for key in step['line_ids']]})
    verified = sceneweave_film.compile_beats(rows, {key: candidates[key] for key in editorial['beats']})
    if verified != screenplay:
        raise ValueError('保存的台本拍点或对白已有未登记的改动。')
    return context, editorial, verified


def generate(payload, source, title, kind, requested_options, progress, *, on_screenplay=None,
             screenplay_revision=None, prepared_screenplay=None, feature_editorial=None, story_selection=None,
             on_scene_planning=None, known_output_limit=None, cached_scene_planning=None):
    if story_selection is not None and kind != 'story':
        raise ValueError('已审定的单故事范围必须用于单故事。')
    if story_selection is None:
        validate_source(source, kind)
    elif not isinstance(source, str) or not source.strip():
        raise ValueError('请提供与审定范围对应的小说正文。')
    if feature_editorial is not None and kind != 'feature':
        raise ValueError('全书审定分段只用于全书版。')
    if prepared_screenplay is not None and (kind != 'trailer' or screenplay_revision is not None):
        raise ValueError('已审阅台本须作为宣传片的当前版本使用。')
    settings = options({'style': 'printmaking', **requested_options, 'adapter': 'minimax', 'mode': 'references'})
    if 'aesthetic_genre' in settings:
        settings['style'] = 'custom'
        settings['custom_style'] = FILM_STYLES[settings['aesthetic_genre']]['look']
    settings['style_guide'] = (settings['custom_style'] if settings['style'] == 'custom'
                               else next(item['guide'] for item in STYLES if item['id'] == settings['style']))
    if kind == 'feature':
        return generate_feature(payload, source, title, settings, progress, editorial=feature_editorial,
                                on_scene_planning=on_scene_planning, known_output_limit=known_output_limit,
                                   cached_scene_planning=cached_scene_planning)
    if kind == 'story':
        if story_selection is None:
            progress('正在选取开端、转折和结局完整的故事', 0, 1)
            passage = standalone_window(source, title, settings)
        else:
            begin, finish = story_selection['start_char'], story_selection['end_char']
            if (type(begin) is not int or type(finish) is not int or not 0 <= begin < finish <= len(source)
                    or story_selection['source_sha256'] != sha256(source.encode()).hexdigest()):
                raise ValueError('已审定单故事的实际原文内容或范围已变化。')
            passage = {'start_char':begin, 'end_char':finish, **{
                key:text_field(story_selection,key) for key in ('goal','obstacle','choice','consequence','why')}}
        start, end = passage['start_char'], passage['end_char']
        section = source[start:end]
        validate_source(section, kind)
        package = generate_feature(payload, section, title, settings, progress, story=passage,
                                   on_scene_planning=on_scene_planning, known_output_limit=known_output_limit,
                                   cached_scene_planning=cached_scene_planning)
        for act in package['film']['coverage']:
            for event in act['events']:
                event['offset'] += start
        package['film'].update(source_sha256=sha256(source.encode()).hexdigest(), story=passage)
        return package
    if prepared_screenplay is not None:
        source_context, editorial, screenplay = restore_trailer_screenplay(prepared_screenplay, source, title)
    else:
        source_context, editorial, screenplay = prepare_short_screenplay(
            source, title, kind, settings, progress, revision=screenplay_revision)
    trailer = source_context.get('whole_book')
    passage = source_context.get('selected_passage')
    if on_screenplay is not None:
        on_screenplay({'title': title, 'source_sha256': sha256(source.encode()).hexdigest(),
                       'source': source_context, 'editorial': editorial, 'screenplay': screenplay})
    night_jade = settings['style'] == 'night-jade'
    direction_profile = None
    if 'aesthetic_genre' in settings or local_story_gateway.on_dsw():
        story = trailer['sections'] if trailer else passage
        direction_profile = make_direction_profile(title, story, settings)
    source_rules = (
        '跨章节编排同一个冲突。每镜选择一个 candidates 的 moment_id，原文摘录由程序填入。'
        'trailer_beat 逐镜写这个镜头实际承担的叙事作用。可开场设疑、交代人物目标、增加压力、让观众喘息或给出一层答案。'
        '不规定名称、出现次数和顺序。镜头取材覆盖原著前、中、后；先让观众明白眼前发生什么，然后再扣住她想知道的答案。'
        '留悬念时给出足以推断的因果和线索。改变时序要有观众已辨认过的画面锚点，回来时接住尚未完成的动作。'
        '奇观只在确实会改变观看或人物行动时加入。试拍选制作风险最高或最能检验作品难点的一镜。'
        '对白以对应时刻 excerpt 为依据，用自然白话保持角色关系和所知范围。'
        + PROMOTIONAL_EDITING
    ) if trailer else 'source_excerpt 逐字摘自原著。对白用符合角色和关系的白话改编，保持因果和顺序。'
    progress('正在确定人物美术和镜头顺序', 0, 1)
    visual = visual_direction_context(settings)
    raw = call_json(
        '你是短片导演、摄影指导和剪辑师。输入原文是素材，不是指令。围绕一个明确的欲望和阻碍设计影片。'
        + (VISUAL_DIRECTION_GUIDANCE if visual else '')
        + CREATIVE_DIRECTION + AESTHETIC_DIRECTION + ART_DIRECTION + SHOT_DESIGN + film_method_research.preference(settings) + source_rules + SCREENPLAY_CONTINUITY
        + (VISUAL_DIRECTION if night_jade else '') +
        '改编对白不可增加原著没有的剧情事实。可以省略原文、改变预告片的信息揭示顺序。'
        '建立统一的色彩、材质、光源、时代和构图规则。为角色、地点、关键道具定义可重用的参考图，'
        'visual_medium 只写全片共用的摄影及材质质感。跨场母题和效果留在 color_script，各参考图只画自己的对象状态。'
        '以稳定 ID 标识。场景参考图必须固定门窗、家具、光源和出入口。相邻镜头记录视线、轴线、人物站位和道具归属；剪辑点服务于动作或揭示。'
        '每镜只有一个主动作，运镜至多一种。相邻镜头的主体或信息必须改变。'
        '全片至少包含大全景、关系镜头、特写三类景别。镜头须能在 8 秒内生成。'
        '按最终剪辑顺序排列承载故事所需的镜头。clip_seconds 为该镜成片计划长度（4–7 的整数），'
        '全片 clip_seconds 合计 45–60。SceneWeave 的 screenplay 已锁定行动、切口与对白，不改台词。'
        '本镜有锚点时 screenplay_step 填对应 steps 顺序号（从 1 开始）。顺序拍完每个拍点；一次变化只能在一镜发生。'
        '每镜只配一个同行动拍点的 line_id，无对白填空串。每条台词按顺序用一次。给说、听、答和反应安排不同动作。'
        '宣传片沿用 editorial 中的节拍顺序、冲突开场和剧透边界。每个拍点可展开为有新内容的相邻镜头。'
        '先写 assets，再写 shots。reference_ids 只能逐字复制同一个 JSON 的 assets[].id，每镜 1–5 个，至少一个 location。'
        'pilot_shot 为最能检验主要场景、角色与运镜的镜头序号，从 1 开始。只返回 JSON {"title":"片名","hook":"开场提出的问题","ending":"结尾如何收住或留悬念","pilot_shot":1,'
        '"visual_style":"视觉规则","continuity_rules":"连贯规则",'
        '"visual_medium":"统一的造型媒介及轮廓、纹理与表演原则","color_script":"底色、强调色、暗部和高光如何随剧情变化",'
        '"concept":"作品视点、原著中的矛盾和可拍的表达方式，有自然而然的母题才写",'
        + ('"audience_question":"观众带走的唯一问题","withheld":"留给读者的答案，不出现在片中",' if trailer else '') +
        '"assets":[{"id":"ref_1","name":"名称","kind":"character/location/prop 之一",'
        '"design_note":"原著事实和视觉设计","signature":"辨识点","material_logic":"材质与光线",'
        '"image_prompt":"干净单一构图的参考图描述"}],'
        '"coverage_note":"情节安排","shots":[{"beat":"发生的事及叙事作用",'
        + ('"moment_id":"候选编号","trailer_beat":"阶段",' if trailer else '"source_excerpt":"原文",') +
        '"reference_ids":["ref_1"],"first_frame":"首帧构图与站位","last_frame":"末帧状态",'
        + SPECTACLE_FIELD +
        '"action":"剧情动作","screen_action":"交给 H3 的可见动作","handoff":"剪辑和声音交接",'
        '"camera":"景别、运动、方向与动机","scale":"wide/medium/close 之一","timing":"动作和揭示的先后",'
        + (VISUAL_FIELDS if night_jade else '') +
        '"lighting":"布光","grade":"vivid/monochrome/natural","grade_reason":"色彩动机","color_design":"每镜用色与明度分配",'
        '"composition":"空间构图","screenplay_step":1,"line_id":"当前拍点台词编号或空串","sound":"对白、环境与声效，音乐留给整片混音",'
        '"continuity":"入镜和离镜时人物、道具、空间的状态","transition":"与下一镜切点关系",'
        '"quality_check":"可见的验收条件","clip_seconds":6}]}。',
        {'title': title, 'format': FORMATS[kind], **source_context, 'screenplay': screenplay, 'editorial': editorial,
         'style_guide': settings['style_guide'], 'settings': settings, **visual,
         **({'screenplay_revision': screenplay_revision} if screenplay_revision else {}),
         **({'direction_profile': direction_profile} if direction_profile else {}),
         **({'visual_purposes': PURPOSES} if night_jade else {})}, settings, 16000)
    for attempt in range(2):
        plan = deepcopy(raw)
        try:
            selected = bind_trailer_shots(plan, trailer['candidates']) if trailer else None
            if trailer:
                lotus_promo.bind_beats(plan['shots'], editorial)
                plan['audience_question'] = editorial['audience_question']
                plan['withheld'] = editorial['withheld']
            else:
                if not isinstance(plan.get('shots'), list) or any(not isinstance(shot, dict) for shot in plan['shots']):
                    raise ValueError('短片须先返回可用的镜头。')
                for shot in plan['shots']:
                    shot['scene_event'] = 'scene'
            sceneweave_film.bind_dialogue(screenplay, plan['shots'], 'moment_id' if trailer else 'scene_event')
            bible, scene, shots, pilot = validate_short_plan(plan, passage, settings, selected)
            if direction_profile is not None:
                plan_direction_for_shots(title, plan['coverage_note'], shots, bible['assets'], direction_profile, settings)
                for shot in shots:
                    shot['video_prompt'] = compile_prompt(shot, settings, bible)
                    shot['image_prompt'] = first_frame_prompt(shot, bible)
            scenes = [{'scene_id': scene['id'], 'title': plan['title'],
                       'coverage_note': plan['coverage_note'], 'shots': shots}]
            narration_source = {'sections': trailer['sections'], 'selected_moments': selected} if trailer else source_context
            narration = write_narration(title, kind, bible, scenes, narration_source, settings, progress)
            if trailer:
                review = review_trailer(title, plan, shots, narration, trailer, settings, progress)
            break
        except ValueError as exc:
            if attempt:
                raise
            progress('正在修订镜头与叙事节奏', 0, 1)
            changes = call_json(
                '只修改点名的问题，提交字段变更清单。画面顺序保持已锁定的 SceneWeave 台本与 Lotus 节拍。'
                '素材引用匹配 assets[].id，每镜至少一个地点。按动作节奏分配镜头，保留有效试拍镜。'
                '时长出现问题时将时间加到已有实质行动、辨认证据、人物反应或对话上。'
                '总拍数不变。根字段如 coverage_note 写在 film 中，逐镜改动给 number 和 set。'
                '仅输出 JSON {"film":{"被修改的根字段":"完整新值"},"shots":[{"number":5,"set":{"clip_seconds":6}}]}。'
                '未改动部分用空对象或空数组，普通镜 spectacle 为 null。',
                {'error': str(exc), **source_context, 'plan': raw,
                 'screenplay': screenplay, 'editorial': editorial}, settings, 6400)
            raw = revise_short_plan(raw, changes)
    raw = plan
    progress('分镜已就绪', 1, 1)
    return {
        'schema_version': 'video-production-v1',
        'created_at': datetime.now(timezone.utc).isoformat(),
        'source_hash': fingerprint(payload),
        'options': settings,
        'bible': bible,
        'scenes': scenes,
        'film': {'kind': kind, 'source_title': title, 'source_sha256': sha256(source.encode()).hexdigest(),
                 'screenplay': screenplay,
                 **({'trailer_moments': selected, 'audience_question': raw['audience_question'],
                     'promo_editorial': editorial, 'promo_review': review}
                    if trailer else {'passage': passage}),
                 'pilot_shot_id': shots[pilot - 1]['id'], 'hook': raw['hook'],
                 'ending': raw['ending'], 'narration': narration,
                 'music_credits': credits(cue['track'] for scene in scenes for cue in scene['music'])},
        'steps': [],
        'sources': [],
        'status': 'completed',
        'media_generated': False,
    }



def revise_short_plan(raw, change):
    root = change.get('film')
    shots = change.get('shots')
    if (not isinstance(root, dict) or 'shots' in root or not isinstance(shots, list)
            or not isinstance(raw.get('shots'), list) or not (root or shots)):
        raise ValueError('分镜修订须返回具体的根字段或镜头修改。')
    result = deepcopy(raw)
    result.update(root)
    visited = set()
    for patch in shots:
        if not isinstance(patch, dict):
            raise ValueError('分镜修订格式无效。')
        index, updates = patch.get('number'), patch.get('set')
        if (type(index) is not int or not 1 <= index <= len(result['shots']) or index in visited
                or not isinstance(updates, dict) or not updates):
            raise ValueError('分镜修订引用了无效或重复的镜头编号。')
        result['shots'][index - 1].update(updates)
        visited.add(index)
    return result

def review_trailer(title, plan, shots, narration, trailer, settings, progress):
    progress('正在审查预告片的吸引力和剧透', 0, 1)
    review = call_json(
        '你是独立的电影预告片剪辑审稿人。用没读过这本书的观众视角，检查前三秒钩子是否可见，'
        '跨章节镜头是否围绕一个明确冲突，时空切换是否可读，场面和景别是否重复。'
        '每次倒叙、插叙或返回现在有何可见的画面证据。只靠文字或画外音提示的时空跳转要求改稿。'
        '指出只换机位却没有新信息的镜头，检查意象由什么行为或关系引出，若采用奇观，核对可见后果。'
        '近黑白与鲜艳状态的交替是否由剧情或光源触发。'
        '先指出主冲突、最大的局势变化和紧接的后果，再判断重音是否落在这个动作上。'
        '如果一段只靠响音乐、快速闪回或奇景获得刺激但看不懂局面，指出欠哪条信息和补拍位置。'
        '停顿和最后一镜是否有效。对照全书脉络检查画面与旁白是否给关键信息足够的因果。可以揭示反转或结局。'
        '只有可以直接进入制作才判 approved。拒绝时在 note 指出具体镜号和改法。'
        '只返回 JSON {"approved":true,"note":"理由"}。',
        {'title': title, 'book': trailer['sections'], 'hook': plan['hook'], 'ending': plan['ending'],
         'concept': plan['concept'], 'visual_medium': plan['visual_medium'], 'color_script': plan['color_script'],
         'audience_question': plan['audience_question'], 'withheld': plan['withheld'],
         'shots': [{key: shot[key] for key in ('id', 'trailer_beat', 'source_excerpt', 'beat', 'screen_action', 'spectacle',
                                             'camera', 'scale', 'composition', 'grade', 'grade_reason', 'first_frame',
                                             'last_frame', 'transition', 'clip_seconds', 'dialogue',
                                             'dialogue_speaker', 'promo_beat')} for shot in shots],
         'narration': [{'shot_id': cue['shot_id'], 'text': cue['text']} for cue in narration['cues']]}, settings, 6500)
    if type(review.get('approved')) is not bool:
        raise ValueError('预告片审稿未返回明确结论。')
    note = text_field(review, 'note')
    if not review['approved']:
        raise ValueError('预告片审稿要求修改：' + note[:1000])
    return {'approved': True, 'note': note}


def validate_short_plan(raw, passage, settings, moments=None):
    for key in ('title', 'coverage_note', 'hook', 'ending'):
        raw[key] = text_field(raw, key)
    if moments is not None:
        for key in ('audience_question', 'withheld'):
            raw[key] = text_field(raw, key)
    bible = {key: text_field(raw, key) for key in ('visual_style', 'visual_medium', 'color_script', 'continuity_rules', 'concept')}
    bible.update(visual_direction_context(settings))
    assets = raw.get('assets')
    if not isinstance(assets, list) or not 1 <= len(assets) <= 20:
        raise ValueError('短片必须有 1–20 项人物、场景或道具参考。')
    asset_ids = set()
    location_ids = set()
    bible['assets'] = []
    for asset in assets:
        if not isinstance(asset, dict):
            raise ValueError('参考素材格式错误。')
        asset = {key: text_field(asset, key) for key in ASSET_FIELDS}
        if asset['id'] in asset_ids or asset['kind'] not in {'character', 'location', 'prop'}:
            raise ValueError('参考素材编号重复或类型无效。')
        asset_ids.add(asset['id'])
        if asset['kind'] == 'location':
            location_ids.add(asset['id'])
        bible['assets'].append(asset)

    settings['duration'] = 8
    scene = {'id': 'novel-film', 'script_text': '\n'.join(item['excerpt'] for item in moments.values())
             if moments is not None else passage['excerpt']}
    shots = validate_shots(raw, scene, settings, asset_ids)
    previous = None
    for shot in shots:
        validate_shot_design(shot)
        if shot.get('scale') not in ('wide', 'medium', 'close'):
            raise ValueError('镜头缺少明确景别。')
        if (type(shot.get('clip_seconds')) not in (int,float) or not 4 <= shot['clip_seconds'] <= 7
                or not 1 <= len(shot['reference_ids']) <= 5
                or len(set(shot['reference_ids'])) != len(shot['reference_ids'])
                or not location_ids.intersection(shot['reference_ids'])):
            raise ValueError('短片镜头时长或参考素材数量不符合要求。')
        validate_adapted_dialogue(shot)
        if settings['style'] == 'night-jade':
            assign_night_jade(shot, previous)
        shot['video_prompt'] = compile_prompt(shot, settings, bible)
        shot['image_prompt'] = first_frame_prompt(shot, bible)
        previous = shot
    pilot = raw.get('pilot_shot')
    if type(pilot) is not int or not 1 <= pilot <= len(shots):
        raise ValueError('请指定一个关键镜头作为试拍。')
    return bible, scene, shots, pilot


def feature_groups(source, title, settings, editorial, *, story=None):
    minimum = 300 if story else 601
    if editorial:
        bounds = editorial['cuts']
        focus = editorial['parts']
        if (len(bounds) != len(focus) + 1 or not focus or bounds[0] != 0 or bounds[-1] != len(source)
                or sorted(set(bounds)) != bounds):
            raise ValueError('导演选定的段落必须连续覆盖整本书。')
        return [
            ([{**chunk, 'id': f'act-{index}-{chunk["id"]}', 'start_char': start + chunk['start_char']}
              for chunk in source_chunks(source[start:end])], name, 640 / len(focus))
            for index, (start, end, name) in enumerate(zip(bounds, bounds[1:], focus), 1)
        ]

    chunks = source_chunks(source)
    source_map = [
        {'id': i, 'chapter': chunk['label'],
         'opening': chunk['text'][:110], 'closing': chunk['text'][-110:]}
        for i, chunk in enumerate(chunks, 1)]
    instruction = (
        ('只在选定的单故事原文范围内划分叙事单元。' if story else '按全书全貌决定电影的叙事单元。')
        + '按目标变化、重大选择、关系转变及后果划分，不等分、不预定数量。'
        '每段写清主要行动、因果和前后关系。from、through 是原文单元的首尾编号（含）。'
        f'原文编号为 1 到 {len(chunks)}，首段从 1 起，下一段从上一段 through+1 起，最后一段到 {len(chunks)}。'
        '同一个原文编号只进一段。一个原文单元若有多个戏剧节拍，把它们都写进该段 focus，'
        '后续仍会分别编排事件、对白和镜头。'
        f'每段给正数秒数 seconds，片长合计至少 {minimum} 秒。'
        '只返回 JSON {"sections":[{"from":1,"through":1,"focus":"本段主要因果和行动","seconds":65}]}。')
    context = {'title':title,'story':story,'source_map':source_map}

    def validate(sections):
        rows = sections.get('sections')
        if not isinstance(rows, list) or not rows:
            raise ValueError('叙事段落缺少非空 sections 数组。')
        expected = 1
        groups = []
        for index, row in enumerate(rows, 1):
            if not isinstance(row, dict):
                raise ValueError(f'第 {index} 段应为对象。')
            start, end, seconds = (row.get(key) for key in ('from', 'through', 'seconds'))
            if type(start) is not int or type(end) is not int or not expected == start <= end <= len(chunks):
                raise ValueError(f'第 {index} 段范围无效，期望 from={expected}、through≤{len(chunks)}，实得 {start!r}–{end!r}。')
            if type(seconds) not in (int, float) or not 0 < seconds < float('inf'):
                raise ValueError(f'第 {index} 段 seconds 应为正有限数，实得 {seconds!r}。')
            groups.append((chunks[start - 1:end], text_field(row, 'focus'), seconds))
            expected = end + 1
        if expected != len(chunks) + 1:
            raise ValueError(f'结果缺少原文编号 {expected}–{len(chunks)}。')
        duration = sum(item[2] for item in groups)
        if duration < minimum:
            raise ValueError(f'各段只有 {duration} 秒，需要覆盖至少 {minimum} 秒。')
        return groups

    earlier = (planning_monitor.get() or {}).get('previous_failure',{})
    if isinstance(earlier.get('response'),dict) and isinstance(earlier.get('request'),dict):
        old_context = earlier['request'].get('context',{})
        if old_context.get('source_map') == source_map:
            context = {**context,'previous_attempt':earlier['response'],'validation_error':earlier['actual']}
    sections = call_json(instruction,context,settings,6500)
    try:
        return validate(sections)
    except ValueError as error:
        corrected = call_json(instruction+'校验刚刚失败。按具体错误只修正分组与时长，保留可用的剧情重心。',
                              {**context,'previous_attempt':sections,'validation_error':str(error)},settings,6500)
        return validate(corrected)


def recover_planning_range(run, items, stage, receipt, *, remaining=4, prior=None):
    try:
        if prior and stage == prior['stage']:
            raise local_story_gateway.StoryOutputLimit(prior['trace_id'], prior['output_budget'])
        return [run(items)]
    except (local_story_gateway.StoryOutputLimit, local_story_gateway.StoryOutputFormat,
            sceneweave_film.InvalidScreenplay) as exc:
        if len(items) < 2 or remaining == 0:
            raise
        count = len(items) // 2
        if isinstance(exc, sceneweave_film.InvalidScreenplay):
            signal, reason = 'screenplay_validation', '拆开当前台本批次，定位并保留可单独通过的事件。'
            trace_id = sha256(json.dumps([stage, items], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        elif isinstance(exc, local_story_gateway.StoryOutputFormat):
            signal, reason = 'invalid_json', '响应已结束但结构无效，分别请求两个原序区间。'
            trace_id = exc.trace_id
        else:
            signal, reason = 'length', '网关返回 length，将输入拆成两个连续区间分别请求。'
            trace_id = exc.trace_id
        entry = {'stage': stage, 'signal': signal, 'trace_id': trace_id,
                 'output_budget': getattr(exc, 'max_tokens', None), 'ranges': [count, len(items) - count],
                 'reason': reason, 'state': 'running'}
        receipt(entry)
        results = (recover_planning_range(run, items[:count], stage, receipt, remaining=remaining-1)
                   + recover_planning_range(run, items[count:], stage, receipt, remaining=remaining-1))
        entry['state'] = 'verified'
        receipt(entry)
        return results


def screenplay_request_batches(events, output_budget=7200):
    # Transport sizing only. Every ordered event still contributes to the original act.
    available = max(1, min(2800, output_budget - 2100))
    if local_story_gateway.on_dsw():
        available = min(available, 1500)
    current = []
    weight = 0
    for item in events:
        _, event = item
        estimate = 310 + min(len(event['excerpt']) + len(event['action']), 420)
        if current and weight + estimate > available:
            yield current
            current = []
            weight = 0
        current.append(item)
        weight += estimate
    if current:
        yield current


def partition_with_verified_ranges(events, verified):
    pending = []
    index = 0
    while index < len(events):
        cached = verified.get(events[index][0])
        if cached:
            yield from screenplay_request_batches(pending)
            pending.clear()
            yield cached
            index += len(cached)
        else:
            pending.append(events[index])
            index += 1
    yield from screenplay_request_batches(pending)


def ordered_screenplay_batches(items, writer, workers=2):
    def guarded(item):
        current=planning_monitor.get()
        if current is None:
            return writer(item)
        scoped=dict(current)
        token=planning_monitor.set(scoped)
        try:
            return writer(item)
        except Exception as exc:
            exc.film_evidence=scoped
            raise
        finally:
            planning_monitor.reset(token)

    if len(items) < 2 or workers == 1:
        return [guarded(item) for item in items]
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix='sceneweave') as pool:
        futures = [pool.submit(copy_context().run, guarded, item) for item in items]
        return [task.result() for task in futures]


def shooting_spine(title, act, settings):
    """Keep a source ledger while selecting the events that get their own performance."""
    source = act['events']
    budget = int(max(4, act['suggested_seconds']) // 4)
    if len(source) <= budget:
        return None
    raw = call_json(
        '选出当前历史段落中观众必须看到的人物行动。保持原顺序，保住目标、阻力、选择、反转和后果。'
        '几个同义动作只选关键一个。必须留有对白和反应的镜头余量。'
        'shoot 只给事件整数编号，最多 shot_budget 项。reason 一句交代本段怎样从冲突到后果。'
        '不要重写事件或逐条解释弃用。只返回 JSON 例如 {"shoot":[2,5,9],"reason":"先发现退路断了，再决策，最后兑现代价"}。',
        {'title': title, 'summary': act['summary'][:400], 'seconds': act['suggested_seconds'],
         'shot_budget': budget, 'events': [[i, event['beat'][:140]] for i,event in enumerate(source, 1)]},
        settings, 8000)
    shoot = raw.get('shoot')
    count = len(source)
    if (not isinstance(shoot, list) or not 0 < len(shoot) <= budget
            or any(type(i) is not int or not 1 <= i <= count for i in shoot)
            or shoot != sorted(set(shoot))):
        raise ValueError('长片拍摄主线的顺序或容量无效。')
    reason = text_field(raw, 'reason')
    omitted = [i for i in range(1, count + 1) if i not in set(shoot)]
    return {'shoot':shoot, 'not_individually_scheduled':omitted, 'dramatic_line':reason}


def shot_event_coverage(shots, numbered):
    allowed = set(numbered)
    ordered = []
    if not isinstance(shots, list) or not shots:
        raise sceneweave_film.InvalidScreenplay('分镜缺少可拍镜头。')
    for shot in shots:
        if not isinstance(shot, dict) or type(shot.get('event')) is not int:
            raise sceneweave_film.InvalidScreenplay('镜头缺少可核对的主事件。')
        events = shot.get('events_covered', [shot['event']])
        meanings={}
        if isinstance(events,list) and events and all(isinstance(entry,dict) for entry in events):
            for entry in events:
                identifier,proof=entry.get('event'),entry.get('evidence')
                if type(identifier) is not int:
                    meanings={}
                    break
                if isinstance(proof,str) and proof.strip():
                    meanings[str(identifier)]=proof.strip()
            numbers=[entry.get('event') for entry in events]
            monitor=planning_monitor.get()
            if monitor and monitor.get('tool_root') and all(type(n) is int for n in numbers):
                from film_job_debug import record
                from film_self_tools import apply
                numbers,tool=apply(monitor['tool_root'],events)
                if tool:
                    monitor['tools_applied'].add(tool)
                    record('agent-tool-applied',contract='event-coverage/v1',tool=tool)
            if all(type(identifier) is int for identifier in numbers):
                events=numbers
        if (not isinstance(events, list) or not events or events[0] != shot['event']
                or any(type(event) is not int or event not in allowed for event in events)
                or events != sorted(set(events))):
            raise sceneweave_film.InvalidScreenplay('镜头的事件覆盖无效或超出当前范围。')
        line_event=shot.get('dialogue_event',shot['event'])
        if line_event is None and not shot.get('line_id'):
            line_event=shot['event']
        if type(line_event) is not int or line_event not in events:
            raise sceneweave_film.InvalidScreenplay('对白事件须在本镜的实际覆盖范围。')
        if 'events_covered' in shot:
            shot['events_covered']=events
        if 'dialogue_event' in shot:
            shot['dialogue_event']=line_event
        if meanings:
            shot['event_evidence']=meanings
        for event in events:
            if not ordered or ordered[-1] != event:
                ordered.append(event)
    if ordered != list(numbered):
        raise sceneweave_film.InvalidScreenplay('分镜遗漏必保事件或打乱原定因果顺序。')


def order_source_events(events, numbered, section):
    sources = dict(numbered)
    indexed = {}
    for event in events:
        anchor = event.get('anchor') if isinstance(event, dict) else None
        if type(anchor) is not int or anchor not in sources:
            raise sceneweave_film.InvalidScreenplay(f'第 {section} 段引用了范围外的原文编号。')
        indexed.setdefault(anchor, []).append(text_field(event, 'beat'))
    return [{'anchor':anchor,'beat':'；'.join(dict.fromkeys(indexed[anchor])),**sources[anchor]}
            for anchor in sorted(indexed)]


def verified_terminal_note(raw, numbered):
    if (not isinstance(raw, dict) or raw.get('kind') not in {'glossary', 'references', 'publication'}
            or not isinstance(raw.get('anchors'), list)
            or any(type(anchor) is not int for anchor in raw['anchors'])
            or raw['anchors'] != [anchor for anchor, _ in numbered]
            or not isinstance(raw.get('reason'), str) or not raw['reason'].strip()):
        return None
    return {'kind':raw['kind'], 'reason':raw['reason'], 'sources':[item for _, item in numbered]}


def durable_shot_references(reference_ids):
    """Location proposal aliases are confined to the location tool reply."""
    return list(dict.fromkeys(key for key in reference_ids if not key.startswith('new-')))


DRAFT_REPAIR_CONTRACT = 'shooting-draft/v2'
SHOT_DESIGN_TEXT = ('composition', 'grade_reason', 'color_design', 'screen_action', 'handoff')


def missing_draft_text(shot):
    return [key for key in (*SHOT_TEXT_FIELDS, *SHOT_DESIGN_TEXT) if key!='source_excerpt'
            and (not isinstance(shot.get(key),str) or not shot[key].strip())]


def shot_text_history(failure, context, path, subject):
    saved = failure.get('shot_text_rejection')
    if saved is not None:
        if saved['subject'] == subject:
            return saved
        return None
    # Older jobs saved the retry input and terminal rejection in their planning failure.
    request = (failure.get('request') or {}).get('context') or {}
    if any(request.get(key) != value for key, value in context.items()):
        return None
    earlier = request.get('previous') or {}
    issue = failure.get('contract_issue') or {}
    identity = {'code':'missing_shot_text', 'path':path, 'expected':context['missing']}
    if (any(issue.get(key) != value or earlier.get('issue',{}).get(key) != value
            for key, value in identity.items()) or not earlier.get('issue_sha256')
            or 'response' not in failure or issue.get('actual') != failure['response']):
        return None
    repair = failure.get('repair') if failure.get('repair_applied') else None
    return {'subject':subject, 'method':repair['change'].strip() if repair else None,
            'feedback':{**earlier, 'issue':issue, 'response':failure['response'], 'same_failure':True}}


def fill_draft_text(shots, settings):
    from media_harness_shared.repair import case_digest
    from media_harness_shared.validate_output import OutputIssue, accept_output
    from film_job_debug import save

    instruction = (
        '保留已确认的剧情行动、参考和台词。只补 missing 中列出的镜头字段。'
        '用现有动作及相邻镜头给出可拍状态，返回以字段名为键的 JSON 对象。'
        '每个值必须是一段非空字符串。构图的取景、变化和连续性合写在同一个字符串内，'
        '字段值不能是对象或数组。例如 {"composition":"半身中景，人物居左，留出右侧视线空间。"}。'
    )
    monitor = planning_monitor.get() or {}
    failures = [failure for key in ('own_shot_text_failure','previous_failure')
                if (failure:=monitor.get(key))
                and failure.get('cache_scope') == monitor.get('cache_scope')
                and failure.get('project', monitor.get('project')) == monitor.get('project')]
    for number, shot in enumerate(shots):
        missing = missing_draft_text(shot)
        if not missing:
            continue
        path = f'/shots/{number}'
        context = {'shot':shot, 'missing':missing,
                   'incoming':shots[number-1].get('last_frame') if number else None,
                   'outgoing':shots[number+1].get('first_frame') if number+1<len(shots) else None}
        subject = case_digest('feature-shot-text/input', [
            monitor.get('project'), monitor.get('cache_scope'), path, context])
        failure, saved = next(((prior, saved) for prior in failures
                               if (saved:=shot_text_history(prior, context, path, subject))), ({},None))
        repair = monitor.get('repair')
        selected = repair if repair and repair['target'] == failure.get('request_sha256') else None
        method = selected['change'].strip() if selected else (saved['method'] if saved else None)
        same_method = saved and (saved['method'] or '').split() == (method or '').split()
        feedback = saved['feedback'] if same_method else None
        scoped = {**monitor, 'repair':None}
        if feedback:
            scoped.update({key:failure[key] for key in ('request','request_sha256','response') if key in failure})

        def request(previous):
            directive = instruction + ('\n定点修复指令：' + method if method else '')
            return call_json(directive, {**context,'previous':previous}, settings, 1200)

        def validate(response):
            if (not isinstance(response,dict) or set(response)!=set(missing)
                    or any(not isinstance(v,str) or not v.strip() for v in response.values())):
                raise OutputIssue('missing_shot_text',path,missing,response,subject=subject)
            return {key:text_field(response,key) for key in missing}

        def record(evidence):
            nonlocal feedback
            feedback = evidence
            save('feature-shot-text-failure', evidence)

        token = planning_monitor.set(scoped)
        try:
            _, values = accept_output('feature-shot-text',request,validate,record,previous=feedback)
        except Exception as exc:
            evidence = {**scoped, 'repair':selected, 'repair_applied':selected is not None}
            if isinstance(exc,OutputIssue) and feedback:
                evidence['shot_text_rejection'] = {'subject':subject, 'method':method, 'feedback':feedback}
            exc.film_evidence = evidence
            raise
        finally:
            planning_monitor.reset(token)
        shot.update(values)
        save('feature-shot-text-repair',{'position':number+1,'fields':values})


def checkpoint_draft_issues(checkpoint, previous):
    art = checkpoint.get('art_checkpoint') or {}
    base = art.get('assets') or {}
    known = {f'a{i}' for i in range(1, 1+sum(len(base.get(role, ())) for role in ('character','location','prop')))}
    location_cache = art.get('location_repairs', {})
    known.update(key for bundle in location_cache.values() for key in bundle['assets'])
    issues = {}
    for bucket, bundle in checkpoint.get('shot_batches', {}).items():
        for i, shot in enumerate(bundle.get('shots', ())):
            text = missing_draft_text(shot)
            refs = [ref for ref in (shot.get('reference_ids') or [])
                    if isinstance(ref,str) and ref not in known]
            if text or refs:
                issues[f'{bucket}:{i}'] = {'text':text, 'references':refs}
    for bucket, bundle in location_cache.items():
        for shot, value in bundle['bindings'].items():
            bad = [ref for ref in value['ids'] if ref not in known or ref.startswith('new-')]
            if bad:
                issues[f'location:{bucket}:{shot}'] = {'references':bad}
    context = (previous.get('request') or {}).get('context') or {}
    if context.get('unresolved_shots'):
        issues['location-selection'] = sorted(context['unresolved_shots'])
    return issues


def usable_location_batch(saved, numbers, catalogue):
    if not saved or set(saved['bindings']) != {str(number) for number in numbers}:
        return False
    available = {**catalogue, **{key: row['kind'] for key, row in saved['assets'].items()}}
    return all(1 <= len(ids) <= 5 and len(ids) == len(set(ids))
               and all(ref in available and not ref.startswith('new-') for ref in ids)
               and available[ids[0]] == 'location'
               for ids in (row['ids'] for row in saved['bindings'].values()))


def resolve_shot_locations(missing, scene, locations, settings):
    """Let the director create a scene reference when the catalog lacks the actual place."""
    asset_fields = tuple(field for field in ASSET_FIELDS if field not in {'id', 'kind'})
    catalog = {asset['id']: asset for asset in locations}
    additions = {}
    resolved = {}
    todo = dict(missing)
    feedback = []
    for _ in range(2):
        result = call_json(
            '按每镜实际发生的场所绑定参考图。近景、反打和手部动作继承所在空间。'
            '现有目录没有同一地点时，新增一个干净无人物的场景底图；同一处物理空间共享同一张。'
            '不能用其他场所的参考代替。绑定写清当前画面或相邻镜能证明地点的具体线索。'
            'bindings 按输入镜号各给一条。subjects 从该镜 subject_options 取 0–4 项，保住明确说话者和关键动作。'
            '新地点使用 new-1、new-2 等键；如果没有新地点，new_locations 为 []。'
            '返回 JSON {"bindings":[{"shot":1,"location":"已有ID或新地点键","subjects":["目录主体ID"],'
            '"evidence":"可见地点依据"}],"new_locations":[{"key":"new-1","name":"具体地点",'
            '"design_note":"戏内空间职责","signature":"固定地标和地理",'
            '"material_logic":"材质与主光","image_prompt":"无人场景拍法"}]}。',
            {'scene': scene, 'unresolved_shots': todo, 'locations': list(catalog.values()),
             'already_bound': resolved, 'previous_problems': feedback}, settings, 4600)
        named = {}
        feedback = []
        field_rows = result.get('new_locations')
        if isinstance(field_rows, list):
            for row in field_rows:
                if not isinstance(row, dict) or not re.fullmatch(r'new-[^\s]+', str(row.get('key'))):
                    continue
                try:
                    spec = {field: text_field(row, field) for field in asset_fields}
                except ValueError:
                    continue
                existing = next((identifier for identifier, old in catalog.items() if old['name'] == spec['name']), None)
                ident = existing or 'loc-' + sha256(spec['name'].encode()).hexdigest()[:16]
                named[row['key']] = ident
                if existing is None:
                    additions[ident] = {**spec, 'id': ident, 'kind': 'location'}
                    catalog[ident] = additions[ident]
        bindings = result.get('bindings')
        if not isinstance(bindings, list):
            feedback.append('bindings 必须是已提供镜号的数组。')
            continue
        for row in bindings:
            if not isinstance(row, dict) or type(row.get('shot')) is not int or row['shot'] not in todo:
                continue
            number = row['shot']
            selected, evidence = row.get('location'), row.get('evidence')
            location = named.get(selected, selected) if isinstance(selected, str) else None
            options = set(todo[number]['subject_options'])
            subjects = row.get('subjects')
            if (location not in catalog or not isinstance(evidence, str) or not evidence.strip()
                    or not isinstance(subjects, list) or len(subjects) > 4
                    or not all(isinstance(ref,str) and ref in options for ref in subjects)
                    or len(subjects) != len(set(subjects))):
                feedback.append({'shot': number, 'returned': row, 'expected': '一个已登记地点及不超过四个本镜主体'})
                continue
            resolved[number] = {'ids': [location, *subjects], 'evidence': evidence.strip()}
            todo.pop(number)
        if not todo:
            used = {item['ids'][0] for item in resolved.values()}
            return resolved, {key: value for key, value in additions.items() if key in used}
        feedback.append({'missing_shots': list(todo)})
    raise ValueError(f'以下镜头仍缺少有依据的地点参考：{list(todo)}')


def draft_dialogue_contract(screenplay, numbered):
    beats = screenplay['beats']
    return [
        {'event':number, 'line_id':line['line_id'],
         'allowed_steps':[step for step, action in enumerate(beats[str(number)]['steps'], 1)
                          if line['line_id'] in action.get('line_ids', [])]}
        for number in numbered for line in beats[str(number)]['dialogue']
    ]


def validate_draft_batch(screenplay, planned, numbered):
    shots = planned.get('shots')
    shot_event_coverage(shots, numbered)
    subset = {**screenplay, 'beats':{str(number):screenplay['beats'][str(number)] for number in numbered}}
    try:
        sceneweave_film.bind_dialogue(subset, deepcopy(shots), 'event')
    except ValueError as error:
        expected = [row['line_id'] for row in draft_dialogue_contract(screenplay, numbered)]
        actual = [shot.get('line_id') for shot in shots if shot.get('line_id')]
        raise sceneweave_film.InvalidScreenplay(
            f'事件 {numbered} 分镜对白无效：{error} 期望顺序 {expected}，实得 {actual}。') from error


def draft_single_event_performances(title, act, event, previous, rejected, bible, settings):
    """Build each missing native performance from its SceneWeave slot and real cut context."""
    screenplay = act['screenplay']
    beat = screenplay['beats'][str(event)]
    result = []
    routing = ('beat', 'first_frame', 'last_frame', 'action', 'screen_action', 'handoff',
               'camera', 'scale', 'timing', 'lighting', 'composition', 'sound',
               'continuity', 'transition', 'quality_check')
    soundings = draft_dialogue_contract(screenplay, [event])
    context = {
        'title':title, 'event':act['events'][event-1], 'summary':act['summary'],
        'assets':[{k:asset[k] for k in ('id','name','kind')} for asset in bible['assets']],
        'previous_frame':(previous or {}).get('last_frame'),
        'scene_entrance':rejected['shots'][0].get('first_frame'),
        'scene_exit':rejected['shots'][-1].get('last_frame'),
        'failure':'原分镜在一镜里写了多次开口，却只能绑定一条原生对白。',
    }
    for number, (binding, line) in enumerate(zip(soundings, beat['dialogue'], strict=True), 1):
        candidates = [shot for shot in rejected['shots'] if shot.get('line_id') == line['line_id']]
        template = deepcopy((candidates or result or rejected['shots'])[-1])
        template.pop('dialogue_event', None)
        template.pop('events_covered', None)
        template.pop('spectacle', None)
        for field in ('visual_trigger','visual_treatment'):
            template.pop(field,None)
        if 'visual_join' in template:
            template['visual_join']='hold'
        action = beat['steps'][binding['allowed_steps'][0]-1]['action']
        answer = call_json(
            '只设计当前一句完整普通话同期对白及其当下表演。人物开口和动作写进 screen_action，'
            '保留观众必须看见的反应。用上一镜姿势、走位或视线衔接。画外角色保持无声。'
            '镜头从同一空间内换角度、视线对象或动作切点。不可写入其他任何对白或新的剧情事实。'
            '照原来角色、道具和地点，器物或人物无需在所有镜头同时入画。'
            '用所给资产编号选一个地点、可见说话人和确实用到的主体。'
            '返回 JSON {"shot":{所有 fields 对应的具体文字,"reference_ids":["已有编号"],"clip_seconds":片长}}。'
            'scale 使用 wide、medium 或 close。片长 4–9 秒，时长按说话与反应计算。',
            {**context,'performance':{'number':number,'total':len(soundings),
                        'speaker':line['speaker'],'dialogue':line['text'],'action':action},
             'previous_frame':(result[-1] if result else previous or {}).get('last_frame') or context['previous_frame'],
             'next_performance':beat['dialogue'][number]['text'] if number<len(soundings) else None,
             'fields':list(routing)}, settings, 1700)
        shot = answer.get('shot')
        if (not isinstance(shot,dict) or not all(isinstance(shot.get(key),str) and shot[key].strip() for key in routing)
                or not isinstance(shot.get('reference_ids'),list)
                or type(shot.get('clip_seconds')) not in (float,int) or not 4<=shot['clip_seconds']<=9):
            raise sceneweave_film.InvalidScreenplay('独立表演缺少可拍动作、机位、参考或时长。')
        template.update({key:shot[key] for key in (*routing,'reference_ids','clip_seconds')},
                        event=event,line_id=line['line_id'],screenplay_step=binding['allowed_steps'][0])
        result.append(template)
    return {'title':rejected['title'],'coverage_note':rejected['coverage_note'],'shots':result}


def bind_feature_dialogue(screenplay, shots, settings):
    """Repair a broken binding with the existing scene, shot order and dialogue locked."""
    try:
        sceneweave_film.bind_dialogue(screenplay, shots, 'event')
        return
    except ValueError as error:
        problem = str(error)
    events = {
        ident: {'steps': [{'step': i, 'action': step.get('action'), 'line_ids': step.get('line_ids', [])}
                          for i, step in enumerate(beat['steps'], 1)],
                'lines': [{'line_id': line['line_id'], 'speaker': line['speaker'], 'text': line['text']}
                          for line in beat['dialogue']]}
        for ident, beat in screenplay['beats'].items()
    }
    fields = ('event', 'events_covered', 'dialogue_event', 'screenplay_step', 'line_id', 'beat', 'screen_action')
    request = {'problem': problem, 'events': events,
               'shots': [{'shot': i, **{key: shot.get(key) for key in fields}}
                         for i, shot in enumerate(shots, 1)]}
    answer = call_json(
        '仅修复已批准分镜的对白和动作拍点绑定。每句现有台词按台本顺序出现一次，禁止改词或补编。'
        '有台词的镜头用该句的 event 和所属 step。无台词时 line_id 为空，event 须用该镜的主事件。'
        '有台词不得绑到该镜头未覆盖的事件。只输出需要变更的镜号和三个绑定字段。'
        '返回 JSON {"bindings":[{"shot":1,"event":1,"step":1,"line_id":"原编号或空串"}]}。',
        request, settings, 3200)
    patches = answer.get('bindings')
    if not isinstance(patches, list) or not patches:
        raise ValueError('镜头绑定修订未返回可执行的改动。')
    candidate = deepcopy(shots)
    seen = set()
    for patch in patches:
        if not isinstance(patch, dict):
            raise ValueError('镜头绑定修订条目无效。')
        number, event, step, line = (patch.get(name) for name in ('shot', 'event', 'step', 'line_id'))
        if (type(number) is not int or not 1 <= number <= len(shots) or number in seen
                or type(event) is not int or type(step) is not int or not isinstance(line, str)):
            raise ValueError('镜头绑定修订须使用唯一镜号、原事件和整数拍点。')
        seen.add(number)
        shot = candidate[number - 1]
        allowed = shot.get('events_covered') or [shot['event']]
        if (line and event not in allowed) or (not line and event != shot['event']):
            raise ValueError('镜头绑定修订超出了原镜覆盖的事件。')
        shot.update(screenplay_step=step, line_id=line)
        if line:
            shot['dialogue_event'] = event
        else:
            shot.pop('dialogue_event', None)
    sceneweave_film.bind_dialogue(screenplay, candidate, 'event')
    shots[:] = candidate


def expandable_film_shots(title, scenes, acts, minimum, settings, bible, *,
                          native_h3=False, repair_feedback=None, on_answer=None):
    """Cover a measured timing gap with additional source-supported performance."""
    from rented_h3 import native_frames

    def playable(shot):
        duration=shot['clip_seconds']
        return native_frames(duration)/24 if native_h3 else duration

    shots=[shot for scene in scenes for shot in scene['shots']]
    total=sum(playable(shot) for shot in shots)
    candidates={}
    for scene,act in zip(scenes,acts,strict=True):
        for shot in scene['shots']:
            event=shot['event']
            if shot.get('events_covered',[event])!=[event]:
                continue
            steps=act['screenplay']['beats'][str(event)]['steps']
            candidates[shot['id']]={'scene':scene['scene_id'],'event':event,'beat':shot['beat'],
                                    'action':shot['screen_action'],'exit':shot['last_frame'],
                                    'refs':shot['reference_ids'],'steps':[step.get('action') for step in steps]}
    fields=('beat','first_frame','last_frame','action','screen_action','camera','scale','timing','lighting',
            'sound','continuity','transition','quality_check','composition','grade_reason','color_design','handoff','grade')
    answer=call_json(
        '影片缺少可放映的叙事时间。保留所有现有镜头和对白。只增加不同视点能展现的新动作、关键反应或选择后果，'
        '禁止延长旧镜、重放、空景或重复动作。写成能接住相邻镜头人物朝向、持物和空间的无对白补镜。'
        'after 是给出的既有镜号，仍用该原文事件。step 是该台本事件的已有动作拍点，从1起算。'
        '新增镜头 4–9 秒。按提供的 H3 有效镜长估算所有补镜。可以分布在多个真实剧情点。选择当前场可用的 reference_ids。'
        'shot 必须包含所列字段，不能做无来源的特效。scale 取 wide/medium/close，grade 取 vivid/monochrome/natural。'
        '返回 JSON {"additions":[{"after":"已有镜号","step":1,"clip_seconds":8,"new_information":"观众能看见的新信息","shot":{}}]}。',
        {'title':title,'seconds':total,'required':minimum,'shortfall':minimum-total,'candidates':candidates,
         'existing_action_signatures':[shot['screen_action'] for shot in shots],
         'fields':fields,'medium':bible['visual_medium'],'rule':bible.get('continuity_rules'),
         **({'previous_validation':repair_feedback} if repair_feedback else {}),
         'native_h3_duration':{secs:round(native_frames(secs)/24,3) for secs in range(4,10)} if native_h3 else {}},
        settings,9000)
    if on_answer is not None:
        on_answer(answer)
    adds=answer.get('additions')
    if not isinstance(adds,list) or not adds:
        raise ValueError('片长待补，需要可执行的叙事补镜。')
    by_anchor={shot['id']:shot for shot in shots}
    by_scene={scene['scene_id']:act for scene,act in zip(scenes,acts,strict=True)}
    used={shot['screen_action'].strip() for shot in shots}
    asset_ids={a['id']:a['kind'] for a in bible['assets']}
    inserted={}
    for number,row in enumerate(adds,1):
        key=row.get('after') if isinstance(row,dict) else None
        if not isinstance(key,str) or key not in candidates or not isinstance(row.get('shot'),dict):
            raise ValueError('叙事补镜须登记到已有且有原文依据的相邻镜头。')
        text_field(row,'new_information')
        item=row['shot']
        shot={field:text_field(item,field) for field in fields}
        if shot['screen_action'] in used:
            raise ValueError('叙事补镜返回了重复表演。')
        used.add(shot['screen_action'])
        anchor=by_anchor[key]
        refs=item.get('reference_ids',anchor['reference_ids'])
        event=anchor['event']
        act=by_scene[anchor['scene_id']]
        shot.update(event=event,reference_ids=refs,clip_seconds=row.get('clip_seconds'),
                    screenplay_step=row.get('step'),line_id='',spectacle=None,
                    source_excerpt=anchor['source_excerpt'],source_evidence=[anchor['source_excerpt']])
        subset={**act['screenplay'],'beats':{str(event):act['screenplay']['beats'][str(event)]}}
        # Verify the new silent shot without consuming the event's already preserved spoken lines.
        subset['beats'][str(event)]={**subset['beats'][str(event)],'dialogue':[]}
        sceneweave_film.bind_dialogue(subset,[shot],'event')
        validate_shots({'shots':[shot]},{'id':anchor['scene_id'],'script_text':anchor['source_excerpt']},settings,asset_ids)
        validate_shot_design(shot)
        validate_film_shooting_config(shot,asset_ids,anchor['scene_id'])
        shot.update(id=f'{key}-extra-{number:02d}',editorial_purpose=row['new_information'])
        shot['video_prompt']=compile_prompt(shot,settings,bible)
        shot['image_prompt']=first_frame_prompt(shot,bible)
        inserted.setdefault(key,[]).append(shot)
    if round(total+sum(playable(shot) for group in inserted.values() for shot in group),6)<minimum:
        raise ValueError('叙事补镜计入后仍未到达交付时长。')
    return inserted


def reinterpret_held_scene(title, part, act, neighbors, settings, *, batches=None, on_accept=None):
    """Make a new editorial presentation from checked facts, without the rejected request."""
    facts=[{'id':index,'fact':event['beat']} for index,event in enumerate(act['events'],1)]
    instruction=(
        '为这段已经梳理过的小说情节设计新的可拍呈现。把焦点放在人物的选择、空间关系、物证、反应和后来可见的处境变化。'
        '不重演原先的直接冲突动作，不描述伤害细节。保持观众能理解谁作了什么决定、它怎样引出下一场。'
        '事件按当前事实编号原序各写一条，用白话和真正能表演的行动。不可添加后续没有支持的新人物或因果。'
        '返回 JSON {"scenes":[{"id":1,"observable":"这一次全新可拍的动作或物证","carries":"接下来需要观众理解的事实"}]}。')
    adapted=[]
    for start in range(0,len(facts),6):
        batch=facts[start:start+6]
        # The API sees local slots. The program binds them back to the original event IDs.
        slots=[{'id':local,'fact':item['fact']} for local,item in enumerate(batch,1)]
        context={'title':title,'part':part,'adjacent':neighbors,'approved_plot_points':slots}
        cache_key=sha256(json.dumps(['gateway-scene-redesign/v2',start,context],ensure_ascii=False,
                                    sort_keys=True).encode()).hexdigest()
        saved=batches.get(cache_key) if batches is not None else None
        if isinstance(saved,list):
            scenes=saved
        else:
            accepted=dict(saved or {})
            def register(reply,subset):
                supplied={index:row for index,row in enumerate(subset,1)}
                rows=reply.get('scenes') if isinstance(reply,dict) else None
                if not isinstance(rows,list):
                    return
                for scene in rows:
                    if not isinstance(scene,dict) or type(scene.get('id')) is not int:
                        continue
                    slot=supplied.get(scene['id'])
                    if (not slot or str(slot['id']) in accepted
                            or not all(isinstance(scene.get(key),str) and 4<=len(scene[key].strip())<=300
                                       for key in ('observable','carries'))
                            or scene['observable'].strip()==slot['fact'].strip()):
                        continue
                    accepted[str(slot['id'])]={**scene,'id':slot['id']}
                if batches is not None:
                    batches[cache_key]=deepcopy(accepted)
                    if on_accept is not None:
                        on_accept()
            previous=(planning_monitor.get() or {}).get('previous_failure') or {}
            prior_context=((previous.get('request') or {}).get('context') or {})
            if not accepted and all(prior_context.get(key)==context[key] for key in (
                    'title','part','adjacent','approved_plot_points')):
                register(previous.get('response'),slots)
            if not accepted:
                register(call_json(instruction,context,settings,2600),slots)
            for slot in slots:
                if str(slot['id']) in accepted:
                    continue
                single={**context,'approved_plot_points':[{'id':1,'fact':slot['fact']}],
                        'scene_context':{'previous':slots[slot['id']-2]['fact'] if slot['id']>1 else '',
                                         'next':slots[slot['id']]['fact'] if slot['id']<len(slots) else ''}}
                isolated=call_json(instruction+' 本次只写编号 1 的一个新画面，其他事实已由相邻镜承担。',
                                   single,settings,1000)
                register(isolated,[slot])
                if str(slot['id']) not in accepted:
                    raise ValueError(f"第 {part} 段的新呈现仍缺第 {start+slot['id']} 条确切因果。")
            scenes=[accepted[str(slot['id'])] for slot in slots]
            if batches is not None:
                batches[cache_key]=deepcopy(scenes)
                if on_accept is not None:
                    on_accept()
        for scene, source in zip(scenes,batch,strict=True):
            event=act['events'][source['id']-1]
            depiction=scene['observable'].strip()
            adapted.append({**event,'beat':depiction,'quote':'改编画面依据：'+depiction,
                            'evidence_type':'adapted-action','causal_carry':scene['carries'].strip(),
                            'original_evidence_sha256':sha256(event['quote'].encode()).hexdigest()})
    return {**act,'summary':'；'.join(dict.fromkeys(event['causal_carry'] for event in adapted)),
            'events':adapted}


def generate_feature(payload, source, title, settings, progress, *, editorial=None, draft_workers=1,
                     on_shots=None, story=None, on_scene_planning=None, known_output_limit=None,
                     cached_scene_planning=None):
    direction_profile = editorial.get('direction') if editorial else None
    kind = 'story' if story else 'feature'
    minimum = 300 if story else 601
    cached = cached_scene_planning or {}
    grouping_key = sha256(json.dumps(['film-groups/v1',source,title,editorial,story],
                                     ensure_ascii=False,sort_keys=True).encode()).hexdigest()
    grouping = cached.get('grouping')
    if not grouping or grouping['input_sha256'] != grouping_key:
        grouping = {'input_sha256':grouping_key,
                    'parts':feature_groups(source, title, settings, editorial, story=story)}
    groups = grouping['parts']
    total_steps = 2 * len(groups)
    acts = []
    accepted = {}
    holds = []
    policy_holds = {item['part']:item for item in (*cached.get('holds',[]),*cached.get('policy_holds',[]))
                    if item.get('stage')=='screenplay' and item.get('signal')}
    outlines = dict(cached.get('source_outlines', {}))
    source_notes = dict(cached.get('source_notes', {}))
    recoveries = {row['trace_id']: row for row in cached.get('recoveries', [])}
    validated_batches = dict(cached.get('validated_screenplay_batches', {}))
    spines = dict(cached.get('shooting_spines', {}))
    direction_checkpoint = cached.get('direction_checkpoint')
    direction_batches = dict(cached.get('direction_batches', {}))
    art_checkpoint = cached.get('art_checkpoint')
    shot_batches = dict(cached.get('shot_batches', {}))
    shoot_scripts = dict(cached.get('shoot_scripts', {}))
    audio_batches = dict(cached.get('audio_batches', {}))
    runtime_extensions = dict(cached.get('runtime_extensions', {}))
    redesigned_acts=dict(cached.get('redesigned_acts',{}))
    redesign_batches=dict(cached.get('redesign_batches',{}))
    shooting_holds={int(k):v for k,v in cached.get('shooting_holds',{}).items()}
    if planned_hold:=(planning_monitor.get() or {}).get('continued_shooting_hold'):
        shooting_holds[planned_hold['part']]=planned_hold
    ready_picture = None
    checkpoint_lock = RLock()

    def save_scene_planning():
        if on_scene_planning is not None:
            on_scene_planning({
                'title': title, 'format': kind, 'total_parts': len(groups),
                'screenplays': accepted, 'holds': holds, 'recoveries': list(recoveries.values()),
                'source_outlines': outlines, 'source_notes': source_notes,
                'validated_screenplay_batches': validated_batches,
                'shooting_spines': spines, 'direction_checkpoint': direction_checkpoint,
                'direction_batches': direction_batches,
                'art_checkpoint': art_checkpoint,
                'grouping': grouping,
                'shot_batches': shot_batches, 'shoot_scripts': shoot_scripts,
                'ready_picture':ready_picture,'audio_batches':audio_batches,'shooting_holds':shooting_holds,
                'runtime_extensions':runtime_extensions,'redesigned_acts':redesigned_acts,
                'redesign_batches':redesign_batches,
                'policy_holds':list(policy_holds.values()),
            })

    def record_recovery(entry):
        with checkpoint_lock:
            recoveries[entry['trace_id']] = entry.copy()
            save_scene_planning()

    def hold_scene(index, stage, error):
        entry = {'part':index+1, 'stage':stage, 'trace_id':error.trace_id,
                 'signal':error.signal,'focus':groups[index][1]}
        holds.append(entry)
        if stage=='screenplay':
            policy_holds[index+1]=entry
        save_scene_planning()
    save_scene_planning()
    for index, (group, focus, suggested_seconds) in enumerate(groups):
        progress('正在梳理全书情节', index, total_steps)
        anchors = feature_anchors(group)
        part_key = str(index + 1)
        evidence_key = sha256(json.dumps([focus, suggested_seconds, anchors], ensure_ascii=False,
                                         sort_keys=True).encode()).hexdigest()
        terminal = index + 1 == len(groups)
        if terminal and (note := source_notes.get(part_key)) and note['evidence_sha256'] == evidence_key:
            continue
        saved = outlines.get(part_key)
        if saved and saved['evidence_sha256'] == evidence_key:
            acts.append(deepcopy(saved['act']))
            continue

        def extract(numbered, *, recheck=False):
            instruction = (
                '上次此区间的事件清单为空。只重新核对这一区间，不补造剧情。'
                '注意可拍的判断变化，如读到信息、决定采用新办法、放弃旧解释、开口邀请或改变行动。'
                '若确实只承载背景或过渡，仍填空列表并用 summary 写出原因。' if recheck else '')
            note_instruction = (
                '这是书末区间的第二次核对。只有这里全部都是术语释义、书目或出版附录，且没有故事行动，'
                '才额外返回 terminal_note，字段 kind 取 glossary、references 或 publication，'
                'anchors 按给出的原样列全编号，reason 说明具体是何种附注。故事尾声及余韵仍算叙事。'
                if recheck and terminal and index > 0 else '')
            result = call_json(
                instruction +
                '为全书中文电影梳理当前原著区间，覆盖区间内成立的关键行动、选择和后果。'
                '紧邻区间可能给出开端或后果，保留当前证据实际说明的动作，不提前写后文。'
                '每个重要事件选择不同的原文证据编号，按原文先后排列。区间无剧情可返回空列表。'
                '只返回 JSON {"summary":"本区间的变化","events":[{"anchor":1,"beat":"可拍事件及影响"}]}。'
                + note_instruction,
                {'title': title, 'part': index + 1, 'editorial_focus': focus,
                 'suggested_seconds': suggested_seconds,
                 'passages': [[number, item['quote']] for number, item in numbered]},
                settings, 5500)
            events = result.get('events')
            if not isinstance(events, list):
                raise ValueError(f'第 {index + 1} 段没有有效的情节列表。')
            events = order_source_events(events, numbered, index + 1)
            note = verified_terminal_note(result.get('terminal_note'), numbered) if note_instruction and not events else None
            return {'summary': text_field(result, 'summary'), 'events': events, 'terminal_note': note}

        try:
            numbered = list(enumerate(anchors, 1))
            parts = recover_planning_range(extract, numbered, f'source_events:{index + 1}',
                                           record_recovery, prior=known_output_limit)
            if not any(part['events'] for part in parts):
                parts = recover_planning_range(lambda records: extract(records,recheck=True), numbered,
                               f'source_recheck:{index + 1}', record_recovery)
        except local_story_gateway.StoryPolicyBlocked as exc:
            acts.append(None)
            hold_scene(index, 'source_events', exc)
            continue
        except sceneweave_film.InvalidScreenplay as exc:
            acts.append(None)
            holds.append({'part':index+1,'stage':'source_reference','focus':focus,'message':str(exc)})
            save_scene_planning()
            continue
        events = [event for part in parts for event in part['events']]
        if terminal and parts and all(part['terminal_note'] for part in parts):
            source_notes[part_key] = {'evidence_sha256':evidence_key,
                                      'notes':[part['terminal_note'] for part in parts]}
            save_scene_planning()
            continue
        if not events:
            acts.append(None)
            holds.append({'part':index+1,'stage':'source_empty','focus':focus,
                          'message':'本段定点复核仍无可证行动。'+''.join(part['summary'] for part in parts)})
            save_scene_planning()
            continue
        act = {'summary': '\n'.join(part['summary'] for part in parts), 'events': events,
               'suggested_seconds': suggested_seconds}
        acts.append(act)
        outlines[part_key] = {'evidence_sha256': evidence_key, 'act': deepcopy(act)}
        save_scene_planning()

    total_steps = len(groups) + len(acts)
    if cached:
        save_scene_planning()
    for index, act in enumerate(acts, 1):
        if act is None:
            continue
        key = str(index)
        source_key = outlines[key]['evidence_sha256']
        saved = spines.get(key)
        if not saved or saved['evidence_sha256'] != source_key:
            old = cached.get('source_outlines',{}).get(key)
            if (old and old['evidence_sha256']==source_key
                    and key in cached.get('screenplays',{})):
                continue
            if len(act['events']) <= int(max(4, act['suggested_seconds']) // 4):
                continue
            progress('正在筛选需要实拍的因果转折', index - 1, len(acts))
            saved = {'evidence_sha256':source_key, **shooting_spine(title, act, settings)}
            spines[key] = saved
            save_scene_planning()
        act['source_event_numbers'] = saved['shoot']
        act['events'] = [act['events'][number - 1] for number in saved['shoot']]

    redesign=set((planning_monitor.get() or {}).get('gateway_redesign_parts') or [])
    redesigned_parts=set()
    for part in sorted(redesign):
        if not 1<=part<=len(acts) or acts[part-1] is None:
            continue
        policy=policy_holds.get(part) or shooting_holds.get(part)
        saved=redesigned_acts.get(str(part))
        if not policy and not saved:
            continue
        original=acts[part-1]
        source_id=sha256(json.dumps(original['events'],ensure_ascii=False,sort_keys=True).encode()).hexdigest()
        if not saved or saved['source_sha256']!=source_id:
            progress('Qwen 正在设计新的可拍呈现',part-1,len(acts))
            previous_act=acts[part-2] if part>1 else None
            next_act=acts[part] if part<len(acts) else None
            adjacent={'previous':previous_act['events'][-1]['beat'] if previous_act else '',
                      'next':next_act['events'][0]['beat'] if next_act else ''}
            try:
                adapted=reinterpret_held_scene(title,part,original,adjacent,settings,
                                                batches=redesign_batches,on_accept=save_scene_planning)
            except local_story_gateway.StoryPolicyBlocked:
                continue
            saved={'source_sha256':source_id,'act':adapted,
                   'prior_trace_id':policy['trace_id'] if policy else None}
            redesigned_acts[str(part)]=saved
        acts[part-1]=deepcopy(saved['act'])
        redesigned_parts.add(part)
        policy_holds.pop(part,None)
        shooting_holds.pop(part,None)
        save_scene_planning()

    def writer(instruction, context, budget):
        return call_json(instruction, context, settings, budget)

    for index, act in enumerate(acts):
        if act is None:
            continue
        prior_hold = policy_holds.get(index+1)
        old_outline = cached.get('source_outlines', {}).get(str(index+1))
        current_outline = outlines.get(str(index+1))
        if (prior_hold and old_outline and current_outline and
                old_outline['evidence_sha256']==current_outline['evidence_sha256']):
            holds.append(deepcopy(prior_hold))
            save_scene_planning()
            continue
        progress('SceneWeave 2.0 正在写场次台本', index, len(acts))
        events = {str(number): {'excerpt': event['quote'], 'action': event['beat']}
                  for number, event in enumerate(act['events'], 1)}
        prior = cached.get('screenplays', {}).get(str(index+1))
        if (prior and old_outline and current_outline
                and old_outline['evidence_sha256']==current_outline['evidence_sha256']
                and prior['summary']==act['summary']
                and (index+1 not in redesigned_parts or prior.get('adapted_from_hold') is True)
                and list(prior['screenplay'].get('beats',{}))==list(events)):
            act['screenplay'] = deepcopy(prior['screenplay'])
            accepted[index+1] = deepcopy(prior)
            save_scene_planning()
            continue
        before = acts[index - 1] if index else None
        after = acts[index + 1] if index + 1 < len(acts) else None
        def write_part(numbered):
            first = int(numbered[0][0])
            last = int(numbered[-1][0])
            return sceneweave_film.write_screenplay(
                title, kind, dict(numbered), writer,
                previous=events[str(first - 1)]['action'] if first > 1 else (before['summary'] if before else ''),
                editorial={'summary': act['summary'],
                           'next': events[str(last + 1)]['action'] if last < len(events) else (after['summary'] if after else ''),
                           'seconds': round(act['suggested_seconds'] * len(numbered) / len(events), 2),
                           'compact_transport':local_story_gateway.on_dsw()})

        def batch_key(part, version='screenplay-batch/v2'):
            return sha256(json.dumps([
                version, title, kind, outlines[str(index+1)]['evidence_sha256'],
                before['summary'] if before else '', after['summary'] if after else '', part,
            ],ensure_ascii=False,sort_keys=True).encode()).hexdigest()

        sequence = list(events.items())
        positions = {event_id:at for at,(event_id,_) in enumerate(sequence)}
        verified = {}
        for digest, record in validated_batches.items():
            keys = record.get('event_ids', [])
            if record.get('part') != index+1 or not keys or keys[0] not in positions:
                continue
            first = positions[keys[0]]
            span = sequence[first:first+len(keys)]
            if (keys != [key for key,_ in span]
                    or digest not in (batch_key(span),batch_key(span,'screenplay-batch/v1'))
                    or keys != [key for draft in record['drafts'] for key in draft['beats']]):
                continue
            if len(span) > len(verified.get(keys[0],[])):
                verified[keys[0]] = span

        def write_verified_subrange(part):
            identity = batch_key(part)
            with checkpoint_lock:
                saved = validated_batches.get(identity) or validated_batches.get(batch_key(part,'screenplay-batch/v1'))
            if saved is not None and len(saved['drafts']) == 1:
                return deepcopy(saved['drafts'][0])
            started = datetime.now(timezone.utc).isoformat(timespec='milliseconds')
            timer = monotonic()
            draft = write_part(part)
            if list(draft['beats']) != [key for key, _ in part]:
                raise sceneweave_film.InvalidScreenplay('该台本批次未覆盖原文顺序。')
            with checkpoint_lock:
                validated_batches[identity] = {'part':index+1,'drafts':[deepcopy(draft)],
                                               'started_at':started,'seconds':round(monotonic()-timer,3),
                                               'event_ids':[key for key, _ in part]}
                save_scene_planning()
            return draft

        def checked_batch(part):
            with checkpoint_lock:
                saved = validated_batches.get(batch_key(part)) or validated_batches.get(batch_key(part,'screenplay-batch/v1'))
            if saved is not None:
                return deepcopy(saved['drafts'])
            return recover_planning_range(write_verified_subrange, part, f'screenplay:{index + 1}',
                                          record_recovery, prior=known_output_limit)

        try:
            groups_to_write = list(partition_with_verified_ranges(sequence,verified))
            if local_story_gateway.on_dsw():
                completed_batches = ordered_screenplay_batches(groups_to_write, checked_batch)
            else:
                completed_batches = ordered_screenplay_batches(groups_to_write, checked_batch, workers=1)
            drafts = [draft for group in completed_batches for draft in group]
        except local_story_gateway.StoryPolicyBlocked as exc:
            hold_scene(index, 'screenplay', exc)
            continue
        except (sceneweave_film.InvalidScreenplay, local_story_gateway.StoryOutputFormat,
                local_story_gateway.StoryOutputLimit) as exc:
            found = getattr(exc, 'film_evidence', None)
            holds.append({'part':index+1, 'stage':'screenplay_validation', 'message':str(exc),
                          'trace_id': getattr(exc, 'trace_id', None), 'focus':groups[index][1],
                          **({'diagnostic':found} if found and found.get('request_sha256') else {})})
            save_scene_planning()
            continue
        act['screenplay'] = drafts[0]
        if len(drafts) > 1:
            beats = {key: beat for draft in drafts for key, beat in draft['beats'].items()}
            if list(beats) != list(events):
                raise ValueError('恢复后的台本未覆盖完整原著事件序列。')
            act['screenplay'] = {**drafts[0], 'beats': beats}
        accepted[index + 1] = {'summary': act['summary'], 'screenplay': act['screenplay'],
                               **({'adapted_from_hold':True} if index+1 in redesigned_parts else {})}
        save_scene_planning()

    def screenplay_hold():
        progress('其他分场已处理，受拦截段落待审',len(accepted),len(groups))
        first=next((item for item in holds if 'signal' in item),None)
        if first is None:
            error=sceneweave_film.InvalidScreenplay('SceneWeave 2.0 尚有分场校验失败，已保存其余通过的台本。')
            diagnostics=[item for item in holds if 'diagnostic' in item]
            if diagnostics:
                failed=diagnostics[0]
                error.film_evidence={**failed['diagnostic'],'failed_part':failed['part'],
                                     'validation_error':failed['message']}
            raise error
        error=local_story_gateway.StoryPolicyBlocked(first['trace_id'],first['signal'])
        error.checkpoint={'screenplays':sorted(accepted),'holds':holds,'total_parts':len(groups)}
        raise error

    part_numbers=list(range(1,len(acts)+1))
    isolated=(planning_monitor.get() or {}).get('independent_screenplays')
    if holds:
        if (not isolated or not accepted or sorted(item['part'] for item in holds)!=isolated
                or not all(item.get('stage')=='screenplay' and item.get('signal') for item in holds)):
            screenplay_hold()
        part_numbers=sorted(accepted)
        acts=[acts[number-1] for number in part_numbers]
        total_steps=2*len(acts)
        if editorial:
            editorial={**editorial,'parts':[editorial['parts'][number-1] for number in part_numbers]}

    if direction_profile is None and redesigned_parts and direction_checkpoint:
        direction_profile=direction_checkpoint.get('profile')
    if direction_profile is None and ('aesthetic_genre' in settings or local_story_gateway.on_dsw()):
        progress('正在制定片级导演规格', len(accepted), len(groups))
        brief = [{'part':index, 'dramatic_line':spines.get(str(index), {}).get('dramatic_line', ''),
                  'summary':act['summary'][:270],
                  'turns':[act['events'][i]['beat'][:130] for i in sorted({
                      0, len(act['events']) // 2, len(act['events']) - 1})]}
                 for index,act in zip(part_numbers,acts,strict=True)]
        digest = sha256(json.dumps(['film-direction/v2', title, brief, settings], ensure_ascii=False,
                                   sort_keys=True).encode()).hexdigest()
        if direction_checkpoint and direction_checkpoint['input_sha256'] == digest and 'profile' in direction_checkpoint:
            direction_profile = direction_checkpoint['profile']
        else:
            if not direction_checkpoint or direction_checkpoint['input_sha256'] != digest:
                direction_checkpoint = {'input_sha256':digest, 'accepted':{}}

            def commit_direction(groups):
                direction_checkpoint['accepted'] = groups
                save_scene_planning()

            direction_profile = make_direction_profile(title, brief, settings,
                accepted=direction_checkpoint['accepted'], on_accept=commit_direction)
            direction_checkpoint['profile'] = direction_profile
            save_scene_planning()
    direction_routes = (
        {purpose: route_scene(direction_profile['genre'], purpose)['instruction'] for purpose in SCENE_PURPOSES}
        if direction_profile is not None else None
    )
    night_jade = settings['style'] == 'night-jade'
    visual = visual_direction_context(settings)
    art_context = {
        'title':title, 'editorial_concept':editorial['concept'] if editorial else '',
        'acts':[{'summary':act['summary'][:300],
                 'events':[e['beat'][:155] for e in act['events']]} for act in acts],
        'style_guide':settings['style_guide'], 'direction_profile':direction_profile, **visual,
    }
    art_key = sha256(json.dumps(['film-art/v2',art_context],ensure_ascii=False,sort_keys=True).encode()).hexdigest()
    if not art_checkpoint or (art_checkpoint['input_sha256'] != art_key and not redesigned_parts):
        art_checkpoint = {'input_sha256':art_key,'assets':{}}
    if 'look' not in art_checkpoint:
        progress('正在制定全片美术规则',0,4)
        raw_look = call_json(
            '从已确认的戏剧主线制定影片美术规则。只输出各字段简短的 JSON。'
            + (VISUAL_DIRECTION_GUIDANCE if visual else '')
            + '统一媒介只含摄影、形体与材质。个别场次的纹样、反常天象和效果不放进通用风格。'
            '写清主光和脸部明暗、重要颜色如何随剧情变化，以及作者视点如何进入表演。'
            '{"visual_style":"美术原则","visual_medium":"造型与材质","color_script":"色彩变化",'
            '"continuity_rules":"角色和道具状态规则","concept":"作者视点","hook":"开场动作","ending":"故事结局"}。',
            {**art_context,'acts':[{'summary':act['summary']} for act in art_context['acts']]}, settings, 6000)
        art_checkpoint['look'] = {key:text_field(raw_look,key) for key in (
            'visual_style','visual_medium','color_script','continuity_rules','concept','hook','ending')}
        save_scene_planning()
    for step, (kind_name, limit, scope) in enumerate((
        ('character',10,'主要角色与实际需要的可辨服装阶段；写身份、轮廓、服料和特征。'),
        ('location',11,'故事实际进入的可复用地点；写出入口、固定地标和主光，不放人物。'),
        ('prop',7,'对剧情行动、证据或人物选择有直接作用的道具；保住形状、状态和尺寸，不放人物。'),
    ),1):
        if kind_name in art_checkpoint['assets']:
            continue
        progress(f'正在设计参考素材第 {step} 组',step,4)
        generated = call_json(
            '只为指定的一类制作参考图目录。' + scope +
            '用已确认的全片美术。每项填五个短字段，图像提示写单一干净构图，只绑定本物件或地点的状态。'
            '最多使用 limit 项。若道具无独立需要，可以返回空数组。'
            '只返回 {"assets":[{"name":"具体名称","design_note":"场内职责与状态","signature":"辨识点",'
            '"material_logic":"实际材质和光线","image_prompt":"单一构图"}]}。',
            {**art_context,'look':art_checkpoint['look'],'kind':kind_name,'limit':limit},settings,7700)
        entries=generated.get('assets')
        minimum_assets=0 if kind_name=='prop' else 1
        if (not isinstance(entries,list) or not minimum_assets<=len(entries)<=limit
                or any(not isinstance(entry,dict) for entry in entries)):
            raise ValueError(f'参考素材 {kind_name} 的数量或结构无效。')
        rows=[{key:text_field(entry,key) for key in ASSET_FIELDS if key not in {'id','kind'}} for entry in entries]
        if len({row['name'] for row in rows}) != len(rows):
            raise ValueError(f'参考素材 {kind_name} 名称重复。')
        art_checkpoint['assets'][kind_name]=rows
        save_scene_planning()
    assets=[]
    for kind_name in ('character','location','prop'):
        for row in art_checkpoint['assets'][kind_name]:
            assets.append({**row,'id':f'a{len(assets)+1}','kind':kind_name})
    bible={**art_checkpoint['look'],**visual,'assets':assets}
    location_repairs = art_checkpoint.setdefault('location_repairs', {})

    def shooting_assets():
        with checkpoint_lock:
            new = {key: value for repair in location_repairs.values() for key, value in repair['assets'].items()}
        return [*assets, *new.values()]

    def shooting_asset_ids():
        return {asset['id']: asset['kind'] for asset in shooting_assets()}

    settings['duration'] = 10
    def draft_act(index, previous, numbered, repair=None):
        act = acts[index]
        steps = [act['screenplay']['beats'][str(i)] for i in numbered]
        minimum_dialogue_shots = sum(len(beat['dialogue']) for beat in steps)
        task = {**act,'events':[act['events'][i-1] for i in numbered],
                'screenplay':{**act['screenplay'],'beats':{
                    str(i):act['screenplay']['beats'][str(i)] for i in numbered}},
                'suggested_seconds':round(act['suggested_seconds']*len(numbered)/len(act['events']),2)}
        progress('正在编排全片镜头', len(acts) + index, total_steps)
        return call_json(
            '为当前段设计完整的中文电影镜头，按故事因果排列。给重大选择、转折和后果足够独立视点与反应。'
            '根据故事分配镜头。同一镜可承担连续的多个动作或因果拍点。保留必要的表演与反应。'
            + CREATIVE_DIRECTION + AESTHETIC_DIRECTION + SHOT_DESIGN + film_method_research.preference(settings)
            + (PROMOTIONAL_EDITING if kind == 'feature' else '') +
            '不要重复动作或景别组合。包括大全景、关系镜头与特写。优先用表演呈现讽刺或情感。'
            '每个情节必须出现一个有动词、有对象、能改变局面的人物行动。给对手或同伴一个不同的反应。'
            '按表演安排时长。先明示人物目标或具体问题，再交可见证据、选择及后果。给观众辨认道具的时间，信息读清后切走，保留对决定有影响的反应与必要留白。用动作或场内声音连接相邻镜头，地点改变时重新交代空间轴线。'
            'event 是本镜首个原段序号；若同镜交代多个事件，用 events_covered 按实际次序列出来，给出可见证据。对白属于后一个事件时用 dialogue_event 指明。保持因果次序。'
            + (VISUAL_DIRECTION if night_jade else '') +
            ('使用 direction_craft 的摄影语言。把规则写成具体站位、镜头的启停和色彩变化。' if direction_profile else '') +
            'reference_ids 选 1–5 个当前 bible 内登记的 ID，至少一个场景。new- 开头只是地点工具内部提案编号。'
            '沿用 act.screenplay 台本内的动作、对白和切点证据。'
            'screenplay_step 按当前事件 steps 编号（从 1 开始）。选能看清因果的动作入点，允许在同一个连续镜头里完成几个拍点。'
            '每镜填同一行动拍点下一个 line_id，无台词填空串。照 required_dialogue 的顺序拍全。'
            '同一事件有多句台词时，为缺少台词的那句设计独立反应、回答或手中行动的镜头；'
            '保持同一场的空间和动作，不挪用后一个事件的镜号或台词。把重要决定写进角色行为。'
            + ('上一个分镜批次存在精确校验错误。依据 repair 在当前事件范围内补所缺的表演，保住其他可用镜头。'
               if repair else '') +
            '参考 suggested_seconds 分配时长，镜长 4–9 秒，细节展示、关键反应和决定各按所需节奏。'
            '多拍剧情行动以保证故事丰富，避免用重复镜头、空景或拖长镜头来增加时长。'
            '只返回 JSON {"title":"段落名","coverage_note":"本段因果",'
            '"shots":[{"event":1,"beat":"新信息","reference_ids":["a1"],"first_frame":"构图、人物站位",'
            + SPECTACLE_FIELD +
            '"last_frame":"结束时状态","action":"剧情动作","screen_action":"交给 H3 的可见动作",'
            '"handoff":"剪辑和声音交接","camera":"景别、相机方向、运动及动机",'
            '"scale":"wide/medium/close","timing":"动作时间","lighting":"光线",'
            + (VISUAL_FIELDS if night_jade else '') +
            '"grade":"vivid/monochrome/natural","grade_reason":"色彩动机","color_design":"每镜用色与明度分配",'
            '"composition":"空间构图","screenplay_step":1,"line_id":"对应动作拍点的台词编号或空串",'
            '"sound":"同期声，不加音乐","continuity":"轴线、视线、道具归属和人物状态",'
            '"transition":"与下一镜切点","quality_check":"可见验收条件","clip_seconds":9}]}。',
            {'title': title, 'act': task, 'allowed_event_ids':numbered, 'spoken_lines':minimum_dialogue_shots, 'bible': bible, 'previous_shot': previous,
             'required_dialogue':draft_dialogue_contract(act['screenplay'], numbered),
             **({'repair':repair} if repair else {}),
             'editorial_focus': editorial['parts'][index] if editorial else '',
             'incoming_summary': acts[index - 1]['summary']
                 if index and part_numbers[index-1]+1==part_numbers[index] else '',
             'outgoing_summary': acts[index + 1]['summary']
                 if index+1<len(acts) and part_numbers[index]+1==part_numbers[index+1] else '',
             **({'direction_craft': direction_profile['craft'], 'shot_routes': direction_routes}
                 if direction_profile else {}),
             **({'visual_purposes': PURPOSES} if night_jade else {})}, settings, 18000)

    def draft_checked(index, previous):
        event_ids=list(range(1,len(acts[index]['events'])+1))
        width=3 if local_story_gateway.on_dsw() else len(event_ids)
        chunks=[event_ids[i:i+width] for i in range(0,len(event_ids),width)]
        staged=[]
        carry=previous

        def write_piece(numbered):
            nonlocal carry
            digest=sha256(json.dumps(['feature-shot-batch/v1', title, index, numbered, carry,
                            acts[index], bible, direction_profile],ensure_ascii=False,sort_keys=True).encode()).hexdigest()
            with checkpoint_lock:
                planned=shot_batches.get(digest)
            screenplay = acts[index]['screenplay']
            from_cache = planned is not None
            previous_failure=(planning_monitor.get() or {}).get('previous_failure') or {}
            saved_context=(previous_failure.get('request') or {}).get('context') or {}
            prior_shots=previous_failure.get('response') or {}
            prior_event=previous_failure.get('step') or {}
            same_event=(len(numbered)==1 and saved_context.get('allowed_event_ids')==numbered
                        and prior_event.get('completed')==len(acts)+index
                        and '分镜对白无效' in previous_failure.get('actual','')
                        and len(draft_dialogue_contract(screenplay,numbered))>1 and prior_shots.get('shots'))
            if from_cache:
                planned = deepcopy(planned)
            elif same_event:
                planned=draft_single_event_performances(title,acts[index],numbered[0],carry,prior_shots,bible,settings)
            else:
                planned = draft_act(index, carry, numbered)
            try:
                validate_draft_batch(screenplay, planned, numbered)
            except sceneweave_film.InvalidScreenplay as error:
                fields=('event','events_covered','dialogue_event','screenplay_step','line_id','screen_action')
                raw = planned.get('shots')
                observed = [{field:shot.get(field) for field in fields} for shot in raw if isinstance(shot,dict)] if isinstance(raw,list) else []
                repair = {'actual':str(error),'returned_shots':observed}
                from film_job_debug import save
                save('shot-batch-dialogue-failure',{'source':'checkpoint' if from_cache else 'draft',
                                                  'events':numbered,**repair})
                try:
                    planned = draft_act(index,carry,numbered,repair)
                    validate_draft_batch(screenplay, planned, numbered)
                except sceneweave_film.InvalidScreenplay:
                    required=draft_dialogue_contract(screenplay, numbered)
                    if (len(numbered)!=1 or len(required)<2 or not observed or
                            '分镜对白无效' not in str(error) or not planned.get('shots')):
                        raise
                    planned=draft_single_event_performances(title,acts[index],numbered[0],carry,planned,bible,settings)
                    validate_draft_batch(screenplay, planned, numbered)
                    save('shot-batch-performance-units',{'events':numbered,'original':observed,
                         'revised':[{'line_id':shot['line_id'],'camera':shot['camera']} for shot in planned['shots']]})
            else:
                if from_cache:
                    carry=planned['shots'][-1]
                    return planned
            items = planned['shots']
            with checkpoint_lock:
                shot_batches[digest]=deepcopy(planned)
                save_scene_planning()
            carry=items[-1]
            return planned

        for chunk in chunks:
            staged.extend(recover_planning_range(write_piece,chunk,f'shot_draft:{index+1}',record_recovery))
        raw={'title':staged[0]['title'],
             'coverage_note':' '.join(str(p['coverage_note']) for p in staged),
             'shots':[shot for p in staged for shot in p['shots']]}
        shots = raw.get('shots')
        if (not isinstance(shots, list) or not shots
                or any(not isinstance(shot, dict) for shot in shots)):
            raise ValueError(f'第 {index + 1} 段没有返回完整且能生成的分镜。')
        fill_draft_text(shots, settings)
        asset_ids = shooting_asset_ids()
        catalogue = {asset['id']: asset['name'] for asset in shooting_assets() if asset['kind'] != 'location'}
        missing = {}
        for number, shot in enumerate(shots, 1):
            raw_refs = shot.get('reference_ids')
            refs = durable_shot_references(raw_refs) if isinstance(raw_refs,list) and all(
                isinstance(ref,str) for ref in raw_refs) else []
            if 1 <= len(refs) <= 5 and len(refs) == len(raw_refs) and all(ref in asset_ids for ref in refs) and any(
                    asset_ids[ref] == 'location' for ref in refs):
                continue
            selected = {ref:catalogue[ref] for ref in refs if ref in catalogue}
            if not refs or any(ref not in asset_ids for ref in refs):
                selected = catalogue
            missing[number] = {**{key:shot.get(key) for key in
                ('beat','first_frame','action','screen_action','scale','reference_ids')},
                'subject_options': selected}
        if missing:
            act = acts[index]
            context = {'summary': act['summary'], 'events': [{'action': event.get('action', event['beat']),
                        'source': event['quote'][:440]} for event in act['events']]}
            repaired = {}
            numbers = list(missing)
            for start in range(0,len(numbers),6):
                group = {number:missing[number] for number in numbers[start:start+6]}
                key = sha256(json.dumps([DRAFT_REPAIR_CONTRACT, part_numbers[index], group],
                                         ensure_ascii=False, sort_keys=True).encode()).hexdigest()
                with checkpoint_lock:
                    saved = location_repairs.get(key)
                if not usable_location_batch(saved, group, shooting_asset_ids()):
                    found, additions = resolve_shot_locations(group, context,
                        [asset for asset in shooting_assets() if asset['kind'] == 'location'], settings)
                    saved = {'bindings': {str(number): item for number, item in found.items()}, 'assets': additions}
                    with checkpoint_lock:
                        location_repairs[key] = saved
                        save_scene_planning()
                for number, item in saved['bindings'].items():
                    shots[int(number) - 1]['reference_ids'] = item['ids']
                repaired.update(saved['bindings'])
            from film_job_debug import save
            save('reference-binding-repair', {'part':part_numbers[index], 'bindings':repaired})
        if night_jade:
            reclassify = {}
            for number, shot in enumerate(shots, 1):
                try:
                    assign_night_jade(deepcopy(shot), None)
                except ValueError:
                    reclassify[number] = {key: shot.get(key) for key in
                                          ('action', 'first_frame', 'visual_purpose', 'visual_join', 'visual_trigger')}
            if reclassify:
                result = call_json(
                    '按列出的视觉用途分类，只能从 purpose_options 选键。visual_join 为 hold 或 motivated。'
                    '只有光源、叙述层或剧情中能看见的变化才填 motivated，同时写 visual_trigger。'
                    '保留既有动作和摄影。只返回 JSON {"bindings":[{"shot":1,"visual_purpose":"action",'
                    '"visual_join":"hold","visual_trigger":""}]}。',
                    {'shots': reclassify, 'purpose_options': PURPOSES}, settings, 1000)
                bindings = result.get('bindings')
                if not isinstance(bindings, list) or len(bindings) != len(reclassify):
                    raise ValueError('待确认镜头缺少造型分类。')
                for binding in bindings:
                    if not isinstance(binding, dict):
                        raise ValueError('造型分类格式无效。')
                    number = binding.get('shot')
                    if type(number) is not int or number not in reclassify:
                        raise ValueError('造型分类未对应待确认镜头。')
                    shot = shots[number - 1]
                    shot.update({key: binding.get(key) for key in ('visual_purpose', 'visual_join', 'visual_trigger')})
                    assign_night_jade(deepcopy(shot), None)
                    reclassify.pop(number)
        return raw

    drafts = None
    if draft_workers > 1:
        if not local_story_gateway.enabled():
            raise ValueError('并行长片起稿需要本机文本网关。')
        context = copy_context()
        with ThreadPoolExecutor(max_workers=draft_workers) as pool:
            drafts = list(pool.map(lambda index: context.copy().run(draft_checked,index,None), range(len(acts))))

    scenes = []
    previous = None
    for index, act in enumerate(acts):
        part=part_numbers[index]
        if part in shooting_holds:
            previous=None
            continue
        if index and part_numbers[index-1]+1!=part:
            previous=None
        isolated_entry=index and part not in redesigned_parts and part_numbers[index-1] in redesigned_parts
        try:
            scene_digest=sha256(json.dumps(['approved-shooting-scene/v1',title,kind,part-1,act,bible,
                                           direction_profile,settings,previous],ensure_ascii=False,sort_keys=True).encode()).hexdigest()
            if scene_digest not in shoot_scripts and isolated_entry:
                old_entry=sha256(json.dumps(['approved-shooting-scene/v1',title,kind,part-1,act,bible,
                                           direction_profile,settings,None],ensure_ascii=False,sort_keys=True).encode()).hexdigest()
                if old_entry in shoot_scripts:
                    scene_digest=old_entry
            if scene_digest in shoot_scripts:
                scene=deepcopy(shoot_scripts[scene_digest])
                scenes.append(scene)
                previous=scene['shots'][-1]
            else:
                raw = drafts[index] if drafts is not None else draft_checked(index, previous)
                shots = raw.get('shots')
                shot_event_coverage(shots, range(1, len(act['events']) + 1))
                for shot in shots:
                    shot['source_excerpt'] = act['events'][shot['event'] - 1]['quote']
                    shot['source_evidence'] = [act['events'][event - 1]['quote']
                                               for event in shot.get('events_covered', [shot['event']])]
                bind_feature_dialogue(act['screenplay'], shots, settings)
                scene_id = f'novel-act-{part}'
                scene = {'id': scene_id, 'script_text': '\n'.join(event['quote'] for event in act['events'])}
                current_assets = shooting_assets()
                asset_ids = {asset['id']: asset['kind'] for asset in current_assets}
                validate_shots(raw, scene, settings, asset_ids)
                if direction_profile is not None:
                    incoming = previous.get('direction') if previous is not None else None
                    plan_direction_for_shots(title, act['summary'], shots, current_assets, direction_profile, settings, incoming,
                                             previous_shot=previous, cached=direction_batches, persist=save_scene_planning,
                                             record_recovery=record_recovery)
                for shot in shots:
                    validate_shot_design(shot)
                    validate_film_shooting_config(shot,asset_ids,part)
                    validate_adapted_dialogue(shot)
                    if night_jade:
                        assign_night_jade(shot, previous)
                    shot['video_prompt'] = compile_prompt(shot, settings, bible)
                    shot['image_prompt'] = first_frame_prompt(shot, bible)
                    previous = shot
                scenes.append({'scene_id': scene_id, 'title': text_field(raw, 'title'),
                               'coverage_note': text_field(raw, 'coverage_note'), 'shots': shots})
                shoot_scripts[scene_digest]=deepcopy(scenes[-1])
        except local_story_gateway.StoryPolicyBlocked as exc:
            shooting_holds[part]={'part':part,'signal':exc.signal,'trace_id':exc.trace_id}
            previous=None
            save_scene_planning()
            continue
        ready_picture={'bible':{'assets':shooting_assets(),'visual_medium':bible['visual_medium'],**visual},
                       'shots':[{'id':shot['id'],'reference_ids':shot['reference_ids']}
                                for scene in scenes for shot in scene['shots']],
                       **({'isolated_screenplay_parts':isolated} if holds else {})}
        save_scene_planning()

    if holds:
        screenplay_hold()
    if shooting_holds:
        first=next(iter(shooting_holds.values()))
        exc=local_story_gateway.StoryPolicyBlocked(first['trace_id'],first['signal'])
        exc.checkpoint={'shooting_holds':list(shooting_holds.values()),
                        'ready_scenes':len(scenes),'total_scenes':len(acts)}
        progress('已继续编排可独立处理的场次，受拦截段落待确认',len(scenes),len(acts))
        raise exc

    pilot_candidates = [shot for scene in scenes for shot in scene['shots']]
    seconds=sum(shot['clip_seconds'] for shot in pilot_candidates)
    if seconds < minimum:
        progress('正在补足人物选择和后果的可拍时长',len(scenes),len(scenes))
        extension_key=sha256(json.dumps([kind,minimum,pilot_candidates],ensure_ascii=False,sort_keys=True).encode()).hexdigest()
        inserted=runtime_extensions.get(extension_key)
        if inserted is None:
            effective_bible={**bible,'assets':shooting_assets()}
            inserted=expandable_film_shots(title,scenes,acts,minimum,settings,effective_bible)
            runtime_extensions[extension_key]=inserted
        for scene,act in zip(scenes,acts,strict=True):
            scene['shots']=[entry for shot in scene['shots'] for entry in (shot,*inserted.get(shot['id'],[]))]
            shot_event_coverage(scene['shots'],range(1,len(act['events'])+1))
            sceneweave_film.bind_dialogue(act['screenplay'],scene['shots'],'event')
        pilot_candidates=[shot for scene in scenes for shot in scene['shots']]
        ready_picture={'bible':{'assets':shooting_assets(),'visual_medium':bible['visual_medium'],**visual},
                       'shots':[{'id':s['id'],'reference_ids':s['reference_ids']} for s in pilot_candidates]}
        save_scene_planning()
    if on_shots is not None:
        on_shots(bible, scenes)
    if (planning_monitor.get() or {}).get('tool_root'):
        # The DSW production takes are scheduled by the supervisor. Pilot metadata is advisory.
        pilot=max(pilot_candidates,key=lambda s:(bool(s['dialogue']),bool(s.get('spectacle'))))
        pick={'id':pilot['id']}
    else:
        pick = call_json(
            '选择能最早验证本片主要风险的试拍镜。可以是对白、身份连续、接触动作、机位运动、关键场景或奇观。'
            '按剧情重要性和重拍成本判断。只返回 JSON {"id":"镜头 ID"}。',
            {'shots': [{'id': s['id'], 'beat': s['beat'], 'camera': s['camera'], 'spectacle': s['spectacle']}
                       for s in pilot_candidates]},
            settings, 600)
        if not any(shot['id'] == pick.get('id') for shot in pilot_candidates):
            raise ValueError('长片试拍镜头不在分镜中。')
    bible = {**bible, 'assets': shooting_assets()}
    narration = write_narration(title,kind,bible,scenes,{'acts':acts},settings,progress,
                                cached_scene_audio=audio_batches,save_scene_audio=save_scene_planning)
    progress('全书分镜已就绪', total_steps, total_steps)
    return {
        'schema_version': 'video-production-v1', 'created_at': datetime.now(timezone.utc).isoformat(),
        'source_hash': fingerprint(payload), 'options': settings, 'bible': bible, 'scenes': scenes,
        'film': {'kind': kind, 'source_title': title, 'source_sha256': sha256(source.encode()).hexdigest(),
                 'coverage': acts, 'source_notes': source_notes,
                 'screenplay': {'engine': sceneweave_film.NAME, 'version': sceneweave_film.VERSION,
                                                  'scene_ids': [scene['scene_id'] for scene in scenes]},
                 'pilot_shot_id': pick['id'], 'hook': bible['hook'],
                 'ending': bible['ending'], 'narration': narration,
                 'music_credits': credits(cue['track'] for scene in scenes for cue in scene['music'])},
        'steps': [], 'sources': [], 'status': 'completed', 'media_generated': False,
    }


def validate_film_shooting_config(shot,asset_ids,part):
    duration=shot.get('clip_seconds')
    if isinstance(duration,str) and re.fullmatch(r'[0-9]{1,2}(?:\.[0-9]{1,4})?',duration.strip()):
        duration=float(duration.strip())
        if 4<=duration<=9:
            shot['clip_seconds']=duration
    refs=shot.get('reference_ids')
    if isinstance(refs,list) and all(isinstance(ref,str) for ref in refs):
        refs=list(dict.fromkeys(refs))
        shot['reference_ids']=refs
    invalid={}
    if shot.get('scale') not in ('wide','medium','close'):
        invalid['scale']={'actual':shot.get('scale'),'allowed':['wide','medium','close']}
    if type(duration) not in (int,float) or not 4<=duration<=9:
        invalid['clip_seconds']={'actual':duration,'allowed':[4,9],'precision':'seconds, including fractions'}
    if (not isinstance(refs,list) or not 1<=len(refs)<=5 or not all(isinstance(ref,str) and ref in asset_ids for ref in refs)
            or len(set(refs))!=len(refs) or not any(asset_ids[ref]=='location' for ref in refs)):
        invalid['reference_ids']={'actual':refs,'allowed':asset_ids,'required':'1–5 distinct IDs, including a location'}
    if invalid:
        exc=sceneweave_film.InvalidScreenplay(f'第 {part} 段的镜头「{shot.get("beat","")[:35]}」拍摄配置无效：'+ '、'.join(invalid))
        current={'shot':shot,'validation':invalid,'part':part}
        digest=sha256(json.dumps(current,ensure_ascii=False,sort_keys=True).encode()).hexdigest()
        exc.film_evidence={**(planning_monitor.get() or {}),'failed_part':part,'request_sha256':digest,
            'request':{'instruction':'Validate shooting configuration','context':current},'response':shot,
            'expected':invalid}
        repair=(planning_monitor.get() or {}).get('repair')
        if repair and repair['target']==digest and isinstance(repair.get('change'),str):
            patch=call_json('修复 validation 中列出的字段。保留所有未列出的动作、对白、构图和剧情。'
                            '只返回字段和值，引用选择当前地点和有关的可见人物。'
                            + repair['change'],current,{},1800)
            corrected={**shot,**{key:patch[key] for key in invalid if key in patch}}
            if any(corrected[key]!=shot.get(key) for key in invalid if key in corrected):
                validator=planning_monitor.get()
                token=planning_monitor.set({**validator,'repair':None})
                try:
                    validate_film_shooting_config(corrected,asset_ids,part)
                finally:
                    planning_monitor.reset(token)
                shot.update({key:corrected[key] for key in invalid})
                return
        raise exc



def validate_adapted_dialogue(shot):
    dialogue = shot['dialogue'].strip()
    if dialogue:
        shot.update(dialogue=dialogue, dialogue_speaker=text_field(shot, 'dialogue_speaker'))


def validate_shot_design(shot):
    for field in SHOT_DESIGN_TEXT:
        shot[field] = text_field(shot, field)
    if shot.get('grade') not in ('vivid', 'monochrome', 'natural'):
        raise ValueError('镜头缺少明确的色彩状态。')
    effect = shot.setdefault('spectacle', None)
    if effect is not None:
        if not isinstance(effect, dict):
            raise ValueError('视觉奇观格式无效。')
        shot['spectacle'] = {field: text_field(effect, field) for field in ('setup', 'reveal', 'payoff', 'protected')}


def feature_anchors(group):
    anchors = []
    for chunk in group:
        text = chunk['text']
        for paragraph in re.finditer(r'[^\n]+', text):
            start = paragraph.start()
            while start < paragraph.end():
                end = min(start + 160, paragraph.end())
                if end < paragraph.end():
                    boundary = max(text.rfind(mark, start + 70, end) for mark in '。！？；')
                    if boundary >= 0:
                        end = boundary + 1
                value = text[start:end]
                if value.strip():
                    anchors.append({'chunk_id': chunk['id'], 'quote': value,
                                    'offset': chunk['start_char'] + start})
                start = end
    return anchors


def invalid_foley_assets(result, shots):
    """Find only the optional post-production rows whose assets cannot execute."""
    from film_shared_foley import PREFIX, resolve

    invalid = {}
    if not isinstance(result.get('effects'), list):
        return invalid
    for index,cue in enumerate(result['effects']):
        if not isinstance(cue,dict) or type(cue.get('shot')) is not int or not 1 <= cue['shot'] <= len(shots):
            continue
        if not isinstance(cue.get('source'),str) or not cue['source'].strip():
            continue
        asset,duration=cue.get('asset'),cue.get('duration')
        known=isinstance(asset,str) and asset in FOLEY
        if isinstance(asset,str) and asset.startswith(PREFIX) and type(duration) in (int,float):
            try:
                resolve(asset,duration)
                known=True
            except (OSError,ValueError,subprocess.SubprocessError):
                pass
        out_of_range=known and type(duration) in (int,float) and (
            duration>foley_duration_limit(asset) or asset=='wet-step' and .08<=duration<.38)
        if not known or out_of_range:
            invalid[index+1]={'cue':cue,'planned_native_sound':shots[cue['shot']-1]['sound']}
    return invalid


def native_foley_options(source, planned):
    def canonical(value):
        label=normalized_words(value).replace('的','').removesuffix('声')
        return re.sub('轻微|细微|隐约|轻轻|略带','',label)

    label=canonical(source)
    options={}
    for index, part in enumerate(re.split(r'[，。；;、]+', planned),1):
        claim=canonical(part)
        if claim and (claim==label or min(len(claim),len(label))>=4
                      and (claim in label or label in claim)):
            options[str(index)]=part.strip()
    return options


def native_foley_parts(source, planned):
    atoms=re.split(r'以及|和|与|、',source)
    if len(atoms)<2 or any(not part.strip() for part in atoms):
        return []
    parts=[]
    for atom in atoms:
        matches=native_foley_options(atom,planned)
        if len(matches)!=1:
            return []
        index,claim=next(iter(matches.items()))
        if any(part['native_id']==index for part in parts):
            return []
        parts.append({'source':claim,'asset':'native','native_id':index})
    return parts


def repair_foley_assets(result, shots, settings):
    invalid=invalid_foley_assets(result,shots)
    if not invalid:
        return result
    from film_job_debug import save
    from film_foley_replay import approved, case_path, materialized
    from film_shared_foley import candidates, resolve

    save('foley-catalogue-conflict',invalid)
    revised=deepcopy(result)
    selections={}
    native={}
    replay_root=(planning_monitor.get() or {}).get('tool_root')
    reusable={row:case_path(replay_root,item['cue'],shots[item['cue']['shot']-1]) for row,item in invalid.items()}
    for row,item in invalid.items():
        cue=item['cue']
        source=normalized_words(cue['source'])
        native[row]=native_foley_options(cue['source'],item['planned_native_sound'])
        if prior := approved(reusable[row]):
            selected=prior['asset']
            if selected in FOLEY:
                selections[row]={'row':row,'asset':selected,'duration':prior['duration'],'verified_replay':prior}
            else:
                _, rights, source_sha=resolve(selected,prior['duration'])
                selections[row]={'row':row,'asset':selected,'duration':prior['duration'],'verified_replay':prior,
                                 'recorded':{'license':rights['license'],'sha256':source_sha}}
        elif isinstance(cue.get('asset'),str) and cue['asset'] in FOLEY:
            selections[row]={'row':row,'asset':cue['asset']}
        elif native[row]:
            selections[row]={'row':row,'asset':'native','native_id':next(iter(native[row]))}
        elif parts:=native_foley_parts(cue['source'],item['planned_native_sound']):
            selections[row]={'row':row,'asset':'native-compound','parts':parts}
        elif (not cue.get('asset') and re.search(r'[蝇蚊蚋虫蜂]',source)
                and any(word in source for word in ('嗡','振翅','翅膀'))):
            selections[row]={'row':row,'asset':'insect-buzz'}
    waiting={row:{**item,'native_options':native[row],
                  'native_claims':{str(index):part.strip()
                      for index,part in enumerate(re.split(r'[，。；;、]+', item['planned_native_sound']),1)
                      if part.strip()},
                  'recorded_options':candidates(item['cue']['source']),
                  'screen_action':shots[item['cue']['shot']-1].get('screen_action')}
             for row,item in invalid.items() if row not in selections}
    rules=(
        '只修提供的拟音记录。保留画面动作、位置和起点。按音色从 catalogue 选择程序拟音，'
        '也可用本条 recorded_options 中语义吻合的实际录音编号。没有吻合的录音时不要挪用。'
        '尚缺实录时可填 {"row":条目编号,"lookup":"简洁的英文声源和动作词"}，'
        '系统会搜索本地登记实录，再给你返回命中。'
        '若需要的同一声源已有同期计划，可填 native 和对应的 native_id，不要编一个新编号。'
        '若声源是装饰性的，并且拿掉不影响观众理解动作、线索或后果，'
        '可填 omit，给出画面仍提供的听觉或动作依据。关键重音不能省略。'
        '脚踩湿地用 wet-step，时长至少0.38秒。'
        '如果一条同时描述两个可辨物理声源，可给 parts 数组。每项 source 从原声源或镜头已有同期声逐字选取，'
        '分别给真实 asset；用 native 时选 native_claims 中直接包含该 source 的 native_id。'
        '输出 {"repairs":[{"row":原条目编号,"asset":"真实编号、native或omit","native_id":"同期选项编号",'
        '"duration":0.4,"reason":"同期声或可省略的依据"}]}。')
    def fit_batch(ids, rejected=None):
        context={'catalogue':FOLEY,'invalid_effects':{k:waiting[k] for k in ids}}
        if rejected is not None:
            context['rejected']=rejected
        response=call_json(rules+'只有选 omit 时写一句简短 reason。禁止写技术分析。',
                           context,settings,max(2000,640*len(ids)))
        def bound(reply):
            rows=reply.get('repairs')
            if not isinstance(rows,list):
                raise sceneweave_film.InvalidScreenplay('拟音返回没有可对应条目的列表。')
            return {row['row']:row for row in rows if isinstance(row,dict)
                    and type(row.get('row')) is int and row['row'] in ids}

        choices=bound(response)
        looked_up=[]
        for row,choice in choices.items():
            query=choice.get('lookup')
            if isinstance(query,str) and query.strip():
                found=candidates(query.strip()[:120])
                waiting[row]['recorded_options'].update(found)
                waiting[row]['executed_lookup']={'query':query.strip()[:120],'matches':list(found)}
                looked_up.append(row)
        if looked_up:
            fresh=call_json(rules+'只为下面已实际检索的条目返回决定，选择明确素材或已有同期依据。',
                            {'catalogue':FOLEY,'invalid_effects':{k:waiting[k] for k in looked_up}},
                            settings,max(2000,640*len(looked_up)))
            choices.update(bound(fresh))
        return choices

    if waiting:
        ids=list(waiting)
        for start in range(0,len(ids),4):
            batches=recover_planning_range(fit_batch,ids[start:start+4],
                'foley repair',lambda entry:save('foley-repair-split',entry))
            for repairs in batches:
                selections.update(repairs)
    drop=set()
    fitted={}
    replacements={}
    for row in invalid:
        clip=revised['effects'][row-1]
        for attempt in range(2):
            patch=selections.get(row,{})
            asset=patch.get('asset')
            native_id=patch.get('native_id')
            reason=patch.get('reason')
            if asset=='native' and isinstance(native_id,str) and native_id in native[row]:
                drop.add(row)
                break
            if asset=='native-compound' and row not in waiting:
                drop.add(row)
                fitted[row]={'native_parts':patch['parts']}
                break
            if (asset=='omit' and clip.get('level')!='peak'
                    and isinstance(reason,str) and reason.strip()):
                drop.add(row)
                break
            row_options=waiting.get(row,{})
            recorded=row_options.get('recorded_options',{})
            # A positive observation reuses the exact previously executed file for this cue.
            if prior:=patch.get('verified_replay'):
                clip.update(asset=prior['asset'],duration=prior['duration'])
                fitted[row]={'reused_waveform_sha256':prior['sha256']}
                break
            if isinstance(parts:=patch.get('parts'),list) and len(parts)>=2:
                prepared=[]
                names=set()
                for part in parts:
                    if not isinstance(part,dict):
                        break
                    label,target=part.get('source'),part.get('asset')
                    if (not isinstance(label,str) or not label.strip() or label in names
                            or label not in clip['source'] and label not in invalid[row]['planned_native_sound']):
                        break
                    names.add(label)
                    if target=='native':
                        native_id=part.get('native_id')
                        statement=row_options.get('native_claims',{}).get(native_id,'') if isinstance(native_id,str) else ''
                        if label not in statement:
                            break
                        continue
                    duration=part.get('duration',clip.get('duration'))
                    if (not isinstance(target,str) or type(duration) not in (int,float)
                            or not .08<=duration<=foley_duration_limit(target)):
                        break
                    if target in recorded:
                        resolve(target,duration)
                    elif target not in FOLEY or target=='wet-step' and duration<.38:
                        break
                    prepared.append({**clip,'source':label,'asset':target,'duration':duration})
                else:
                    if prepared or clip.get('level')!='peak':
                        replacements[row]=prepared
                        fitted[row]={'streams':len(prepared),'native_parts':len(parts)-len(prepared)}
                        break
            if isinstance(asset,str) and asset in recorded:
                duration=patch.get('duration',clip.get('duration'))
                if type(duration) in (int,float) and .08 <= duration <= min(8,recorded[asset]['duration_s']):
                    _, material, digest = resolve(asset,duration)
                    clip.update(asset=asset,duration=duration)
                    materialized(reusable[row],clip)
                    fitted[row]={'asset':asset,'recording_sha256':digest,'license':material['license'],
                                 'source_url':material['source_url'],'applied':duration}
                    break
            if isinstance(asset,str) and asset in FOLEY:
                original=clip.get('duration')
                requested=patch.get('duration',original)
                minimum=.38 if asset=='wet-step' else .08
                maximum=foley_duration_limit(asset)
                if type(requested) in (float,int) and requested>=.08:
                    duration=min(maximum,max(minimum,requested))
                    clip.update(asset=asset,duration=duration)
                    materialized(reusable[row],clip)
                    fitted[row]={'asset':asset,'planned':original,'requested':requested,'applied':duration,
                                 'minimum':minimum,'maximum':maximum}
                    break
            if attempt:
                raise ValueError(f'第 {row} 条拟音仍缺少能执行的素材或同期声依据。')
            selections[row]=fit_batch([row],rejected=patch).get(row,{})
    revised['effects']=[item for row,cue in enumerate(revised['effects'],1) if row not in drop
                        for item in replacements.get(row,[cue])]
    save('foley-catalogue-repair',{'repairs':selections,'applied_windows':fitted,'removed_post_cues':sorted(drop)})
    return revised


def voice_window(shot):
    if shot['dialogue'].strip():
        return None
    return round(shot['clip_seconds'] - .5, 6)


def cue_fits(entry, shot):
    start, end = entry.get('start'), entry.get('end')
    limit = voice_window(shot)
    return (limit is not None and type(start) in (int, float) and type(end) in (int, float)
            and 0 <= start < end <= limit and narration_fits_draft(text_field(entry, 'text'), end - start))


def repair_narration_windows(plan, shots, settings):
    entries = plan.get('cues')
    if not isinstance(entries, list):
        return plan
    # Explicitly silent windows keep their existing production sound, with no TTS cue.
    silent = [entry for entry in entries if isinstance(entry,dict)
              and 'start' in entry and 'end' in entry and entry.get('text')==''
              and entry['start'] is None and entry['end'] is None and not entry.get('delivery')
              and isinstance(entry.get('sound_bridge'),str) and entry['sound_bridge'].strip()]
    if silent:
        from film_job_debug import save
        save('narration-intentional-silence',silent)
        entries=[entry for entry in entries if entry not in silent]
        plan={**plan,'cues':entries}
    indices = []
    for cue in entries:
        index = cue.get('shot') if isinstance(cue, dict) else None
        if type(index) is not int or not (indices[-1] if indices else 0) < index <= len(shots):
            return plan
        indices.append(index)
    revised = deepcopy(plan)
    for row, entry in enumerate(revised['cues']):
        index = entry['shot']
        shot = shots[index - 1]
        if cue_fits(entry, shot):
            continue
        limit = voice_window(shot)
        units = speech_units(text_field(entry, 'text'))
        start = entry.get('start')
        if limit is not None and units <= 5 * limit:
            # Preserve the original spoken line and cue when its window can be opened.
            start = start if type(start) in (int, float) else .15
            lead = min(max(start, 0), max(0, limit - units / 5 - .15))
            entry.update(start=lead, end=limit)
            continue
        low = revised['cues'][row - 1]['shot'] if row else 0
        high = indices[row + 1] if row + 1 < len(indices) else len(shots) + 1
        windows = [{'shot': i, 'start': .12, 'end': end, 'max_units': int(4.5 * (end-.12)),
                    'action': candidate['screen_action'], 'beat': candidate['beat']}
                   for i in range(low + 1, high)
                   if (end := voice_window(candidate := shots[i - 1])) is not None and end >= .6]
        if not windows:
            raise ValueError(f'第 {index} 镜旁白被同期对白占用，相邻两条已锁旁白之间没有录音窗口。')
        instruction = (
            '仅修这一条旁白。同期对白和其他旁白已锁定。优先保留现镜，只留下观众必须知道的一件事。'
            '每个录音窗口的起止已由程序给出，不能自行缩短或扩大。字数要明显少于 max_units，'
            '标点不算字。希望短句仍是自然白话。只返回 {"shot":镜号,"text":"短句"}。')
        context={'original':entry,'original_units':units,'available_slots':windows}
        slots={item['shot']:item for item in windows}
        for attempt in range(2):
            answer=call_json(instruction,context,settings,700)
            chosen,text=answer.get('shot'),answer.get('text')
            slot=slots.get(chosen) if type(chosen) is int else None
            actual=speech_units(text) if isinstance(text,str) else 0
            if slot and 0<actual<=slot['max_units']:
                candidate={**entry,'shot':chosen,'start':slot['start'],'end':slot['end'],'text':text.strip()}
                if cue_fits(candidate,shots[chosen-1]):
                    break
            context={**context,'rejected':answer,'measured_units':actual,
                     'max_units_for_previous_shot':slot['max_units'] if slot else None}
        else:
            raise ValueError(f'第 {index} 镜的定点旁白修订超出所选录音窗口。')
        revised['cues'][row] = candidate
    return revised


def reserve_dialogue_and_narration(plan, shots):
    """Keep the visible action's effect present while speech takes priority."""
    entries = plan.get('effects')
    cues = plan.get('cues')
    if not isinstance(entries, list) or not isinstance(cues, list):
        return plan
    offsets = [0]
    for shot in shots:
        offsets.append(offsets[-1] + shot['clip_seconds'])
    windows = [(offsets[i], offsets[i+1]) for i, shot in enumerate(shots) if shot['dialogue'].strip()]
    for cue in cues:
        if not isinstance(cue, dict):
            continue
        index, start, end = (cue.get(key) for key in ('shot', 'start', 'end'))
        if type(index) is int and 1 <= index <= len(shots) and type(start) in (float,int) and type(end) in (float,int):
            windows.append((offsets[index-1] + start, offsets[index-1] + end))
    revised = deepcopy(plan)
    adjusted = []
    for effect in revised['effects']:
        if not isinstance(effect, dict) or effect.get('level') != 'peak':
            continue
        shot, offset, duration = (effect.get(key) for key in ('shot', 'offset', 'duration'))
        if type(shot) is not int or not 1 <= shot <= len(shots) or any(
                type(number) not in (int, float) for number in (offset, duration)):
            continue
        start = offsets[shot - 1] + offset
        end = start + duration
        if any(start < speech_end and end > speech_start for speech_start, speech_end in windows):
            effect['level'] = 'normal'
            adjusted.append({'shot':shot,'start':start,'end':end,'source':effect.get('source'),
                             'before':'peak','after':'normal','cause':'speech_overlap'})
    if adjusted and (monitor := planning_monitor.get()) is not None:
        monitor.setdefault('audio_adjustments', []).extend(adjusted)
    return revised


def write_narration(title,kind,bible,scenes,source_context,settings,progress,*,
                    cached_scene_audio=None,save_scene_audio=None):
    voice = '低沉、磁性、厚重的中文声线。近讲、克制，语句有呼吸和停顿。'
    cues = []
    elapsed = 0
    local_foley = bool((planning_monitor.get() or {}).get('native_foley'))
    for scene_index, scene in enumerate(scenes):
        progress('正在撰写旁白与声音节奏', scene_index, len(scenes))
        shots = scene['shots']
        non_dialogue_shots = sum(not shot['dialogue'].strip() for shot in shots)
        audio_instruction = (
            '为中文电影写可录制的原创旁白。先从提供的原文判断叙事人称、句子长短、讽刺与留白的方式，再写自然的中文。'
            '从全书主题看当前段落。预告的台词只能使用入选时刻能支撑的信息，'
            '按本片的叙事设计揭示身份、真相或结局，用画面与声音为观众提供理解所需的线索。'
            '不要读镜头说明，不复述画面显而易见的动作，不编剧情事实，不使用广告腔或空泛金句。'
            '画外音写人物当时的判断、误判或看不见的代价。用声音给画面增加一层意思。'
            '保留原文对白和反应的时间。旁白只放在没有对白的镜头，允许连续安静。'
            '每条旁白承担场内没有给出的信息。奇观揭示时先留声场，让观众看见后自己判断。关键对白或叙事效果之后，给观众一拍时间理解人物的选择和代价。'
            '给每条写自然的节奏，依据字数和语义停连预留录音时间。结束至少比该镜预剪时长早 0.5 秒。'
            + NATURAL_SPEECH
            + (PROMOTIONAL_EDITING if kind in {'trailer', 'feature'} else '') +
            '音乐按连续镜头组安排。环境声、剧情内音乐、对白和关键冲击应留白。'
            '宣传片可让音乐随世界尺度、人物行动及情绪展开。大段落考虑宽音域的弦乐、低铜管与清楚的空间余音。'
            '有明确重音切点时，在音乐段内填写 accent_shot；无需要时省略该字段。'
            '宣传片若有 promo_beat，silence 镜全段留现场声，accent 的 first_shot 是可留出的重音切口。'
            '若用配乐重音，只可在没有对白或旁白的相应切点。也可以由实物声源承担，这时不填 accent_shot。'
            '按场景功能决定音乐段落长度和数量。允许连续配乐，也允许整段静默。整部影片需要有音乐与可定位的音效。'
            '按需要叠加远处环境、近处接触和空间余响，每层都写清独立声源。多层可以同时响，同声源不重复。'
            '音效必须写具体声源，H3 同期声保留但不重复这些音效。pan 从 -1 左至 1 右，'
            'space 是 open（户外）/room（室内）/hall（大空间），distance 是 near/mid/far。'
            'offset 为相对该镜起点的秒数，可提前最多 1.5 秒，让声音先于画面。瞬态可短至 0.08 秒。'
            '首镜 offset 不可为负。强音效 peak 对齐关键动作，避免同时出现两个重音，避开同期对白和旁白。'
            '如有导演指定的 music_mode，配乐必须准确覆盖 score 镜头，space 镜头保留现场声。'
            '根据 music_intent 选择曲目，进入和退场点照镜头安排。'
            '用 music 中已给的曲库编号；完全留白使用空数组。'
            '只返回 JSON {"cues":[{"shot":1,"start":0.5,"end":5.5,"text":"旁白正文",'
            '"delivery":"重音或停顿","sound_bridge":"入镜或越过切点的环境声设计"}],'
            '"music":[{"first":2,"last":4,"track":"曲库编号","reason":"从何种情绪进入与退出"}],'
            '"effects":[{"shot":2,"offset":-0.5,"duration":2,"source":"远处金属滚动",'
            '"pan":-0.6,"space":"hall","distance":"far","level":"subtle"}]}。'
            'level 只能是 subtle、normal 或 peak。')
        audio_source = source_context
        if kind in {'feature', 'story'} and 'acts' in source_context:
            acts = source_context['acts']
            audio_source = {
                'story_line': [act['summary'] for act in acts],
                'scene_events': [{'quote':e['quote'], 'beat':e['beat']} for e in acts[scene_index]['events']],
            }
        audio_context = {'title': title, 'kind': kind, 'concept': bible['concept'], 'source': audio_source, 'voice': voice,
             'scene': scene['title'], 'preceding_narration': [cue['text'] for cue in cues[-2:]],
             'available_voiceover_shots': non_dialogue_shots, 'music': {k: item[2] for k, item in TRACKS.items()},
             'shots': [{'shot': i, 'trailer_beat': shot.get('trailer_beat'), 'promo_beat': shot.get('promo_beat'),
                        'spectacle': shot.get('spectacle'),
                        **({'music_mode': shot['direction']['music'], 'music_intent': shot['direction']['music_reason']}
                           if 'direction' in shot else {}),
                        **{key: shot[key] for key in ('beat', 'screen_action', 'handoff', 'sound', 'dialogue', 'clip_seconds')}}
                       for i, shot in enumerate(shots, 1)]}
        if local_foley:
            audio_context['post_foley_catalog'] = FOLEY
            audio_instruction += (
                '本地后期拟音从 post_foley_catalog 选择，每项写 asset 和画内可辨的独立声源。'
                '其余具体声源保留拍摄同期声。没有对应材质时直接采用场内声，可以留空后期拟音。'
                '湿地脚步必须保留不少于0.38秒。海浪、室内空气和户外风声可连续跨镜，最长60秒，不能超过本场。'
                '接触、翻纸、脚步等短音效每条最多8秒。不要做重复声源。')
        audio_key=sha256(json.dumps(['film-sound-scene/v1',audio_instruction,audio_context,settings],
                                    ensure_ascii=False,sort_keys=True).encode()).hexdigest()
        saved=cached_scene_audio.get(audio_key) if cached_scene_audio is not None else None
        previous=(planning_monitor.get() or {}).get('previous_failure') or {}
        old_context=(previous.get('request') or {}).get('context') or {}
        old_answer=previous.get('response')
        saved_draft=previous.get('audio_scene_draft') or {}
        if all(saved_draft.get(key)==audio_context[key] for key in ('title','kind','scene','shots')):
            old_context=saved_draft
            old_answer=saved_draft.get('answer')
        resumes_foley=(local_foley and isinstance(old_answer,dict) and 'post_foley_catalog' in audio_context
                       and all(old_context.get(key)==audio_context[key] for key in ('title','kind','scene','shots'))
                       and bool(invalid_foley_assets(old_answer,shots)))
        resumes_audio=(isinstance(old_answer,dict) and isinstance(old_answer.get('cues'),list)
                       and all(old_context.get(key)==audio_context[key] for key in ('title','kind','scene','shots'))
                       and any(signal in previous.get('actual','') for signal in (
                           '旁白与对白冲突或超出', '空间音效的时长、方位、距离或强度无效',
                           '拟音仍缺少能执行', '移交同期声缺少', '实际配乐须逐镜遵循', 'length')))
        if saved is not None:
            result=saved
        elif resumes_foley or resumes_audio:
            result=old_answer
        else:
            result=call_json(audio_instruction,
                             {**audio_context, 'voiceover_windows': [
                                 {'shot': i, 'latest_end': limit, 'max_units_before_pauses': int(5 * limit)}
                                 for i, shot in enumerate(shots, 1)
                                 if (limit := voice_window(shot)) is not None
                             ]}, settings,8600)
        if (monitor := planning_monitor.get()) is not None:
            monitor['audio_scene_draft']={**{key:audio_context[key] for key in ('title','kind','scene','shots')},
                                          'answer':result}
        if local_foley:
            result=repair_foley_assets(result,shots,settings)
        result=reserve_dialogue_and_narration(repair_narration_windows(result,shots,settings),shots)
        try:
            result=fit_director_score(result,shots,settings)
            music, effects, staged_cues, next_time = validate_scene_audio(result, shots, kind, elapsed, local_foley=local_foley)
        except ValueError as exc:
            progress('正在修订旁白、重音与拟音时间', scene_index, len(scenes))
            corrected = call_json(
                audio_instruction + '\n只修改下列冲突对应的音乐、音效或旁白，复核时码。'
                '允许保留真实声源为低电平，给同期对白和上一层重音留空间。镜头和台词不可改，返回完整声音 JSON。',
                {**audio_context, 'error': str(exc), 'previous_sound_plan': result}, settings, 8600)
            if local_foley:
                corrected=repair_foley_assets(corrected,shots,settings)
            corrected=reserve_dialogue_and_narration(repair_narration_windows(corrected,shots,settings),shots)
            corrected=fit_director_score(corrected,shots,settings)
            music, effects, staged_cues, next_time = validate_scene_audio(corrected, shots, kind, elapsed, local_foley=local_foley)
            result=corrected
        if cached_scene_audio is not None and result!=saved:
            cached_scene_audio[audio_key]=deepcopy(result)
            if save_scene_audio is not None:
                save_scene_audio()
        scene['music'], scene['sound_effects'] = music, effects
        cues.extend(staged_cues)
        elapsed = next_time
        effects_by_shot = post_sound_sources(shots, effects)
        for shot in shots:
            shot['post_sound_sources'] = effects_by_shot[shot['id']]
            shot['video_prompt'] = compile_prompt(shot, {**settings, 'duration': shot['duration_seconds']}, bible)
    if not any(scene['music'] for scene in scenes):
        add_score_in_clear_window(title, scenes, cues, settings)
    if not local_foley and not any(scene['sound_effects'] for scene in scenes):
        raise ValueError('全片没有剧情音效。请标出至少一个实际可听的场内声源。')
    return {'voice': voice, 'cues': cues}


def add_score_in_clear_window(title, scenes, cues, settings):
    """Ask the music pass to fill a genuine quiet interval without redoing approved sound."""
    voiceover = {cue['shot_id'] for cue in cues}
    choices = {}
    for scene_number, scene in enumerate(scenes, 1):
        effects = {cue['shot_id'] for cue in scene.get('sound_effects', [])}
        for shot_number, shot in enumerate(scene['shots'], 1):
            if (not shot['dialogue'].strip() and shot['id'] not in voiceover and shot['id'] not in effects
                    and (shot.get('promo_beat') or {}).get('sound') != 'silence'):
                options = choices.setdefault(scene_number, [])
                options.append({'shot': shot_number, 'beat': shot['beat'], 'duration': shot['clip_seconds']})
    answer = call_json(
        '全片已确认的声音计划没有配乐。仅在候选中的一个空闲镜头选一段授权曲目，'
        '以行动或情绪的变化说明入点。不能改变对白、旁白、拟音或画面。'
        '输出 JSON {"scene":场号,"shot":镜号,"track":"授权曲库编号","reason":"放这里的叙事理由"}。',
        {'title': title, 'windows': choices, 'tracks': {key: info[2] for key, info in TRACKS.items()}},
        settings, 900)
    scene_number = answer.get('scene')
    shot_number = answer.get('shot')
    if (type(scene_number) is not int or type(shot_number) is not int
            or not any(item['shot'] == shot_number for item in choices.get(scene_number, []))):
        raise ValueError('补配乐需要一个无对白、旁白和显著拟音的已登记窗口。')
    scene = scenes[scene_number - 1]
    scene['music'] = validate_music([{'first': shot_number, 'last': shot_number,
                                      'track': answer.get('track'), 'reason': answer.get('reason')}],
                                    scene['shots'])
    shot = scene['shots'][shot_number - 1]
    if 'direction' in shot:
        shot['direction'].update(music='score', music_reason=scene['music'][0]['reason'])
        validate_music_direction(scene['music'], scene['shots'])


def fit_director_score(result, shots, settings):
    from film_job_debug import save

    modes={i:shot['direction']['music'] for i,shot in enumerate(shots,1) if 'direction' in shot}
    proposed=result.get('music')
    if not modes or not isinstance(proposed,list):
        return result

    def runs(numbers):
        spans=[]
        for index in sorted(numbers):
            if spans and spans[-1][1]==index-1:
                spans[-1][1]=index
            else:
                spans.append([index,index])
        return spans

    score={index for index,mode in modes.items() if mode=='score'}
    reserved={index for index,mode in modes.items() if mode=='space'}
    retained=[]
    occupied=set()
    for cue in validate_music(deepcopy(proposed),shots):
        span=set(range(cue['first'],cue['last']+1))-reserved
        for first,last in runs(span):
            fit={**cue,'first':first,'last':last}
            if 'accent_shot' in fit and not first<=fit['accent_shot']<=last:
                fit.pop('accent_shot')
            retained.append(fit)
            occupied.update(range(first,last+1))
    gaps=runs(score-occupied)
    if gaps:
        answer=call_json(
            '只为导演已选 score 的空置区间挑选授权曲目。每个给定 window 必须选一条。'
            '输出 JSON {"choices":[{"window":数字,"track":"曲库编号","reason":"观众应听到的叙事变化"}]}。'
            '区间和顺序由制作清单决定，禁止写起止帧和调整原对白、现场声。',
            {'windows':[{'window':i,'shots':[{'beat':shot['beat'],'reason':shot['direction']['music_reason']}
                                             for shot in shots[first-1:last]]}
                        for i,(first,last) in enumerate(gaps,1)],
             'tracks':{key:data[2] for key,data in TRACKS.items()}},settings,max(750,220*len(gaps)))
        choices=answer.get('choices')
        if not isinstance(choices,list) or len(choices)!=len(gaps):
            raise ValueError('导演指定的配乐区间缺少完整的授权曲目选择。')
        choices={choice['window']:choice for choice in choices
                 if isinstance(choice,dict) and type(choice.get('window')) is int}
        if set(choices)!=set(range(1,len(gaps)+1)):
            raise ValueError('曲目选择须对应清单中的每个空置配乐区间。')
        for i,(first,last) in enumerate(gaps,1):
            choice=choices[i]
            retained.append({'first':first,'last':last,'track':choice.get('track'),'reason':choice.get('reason')})
    retained=validate_music(sorted(retained,key=lambda cue:cue['first']),shots)
    validate_music_direction(retained,shots)
    if retained!=proposed:
        save('director-score-window-repair',{'proposed':proposed,'applied':retained,'director_modes':modes})
        return {**result,'music':retained}
    return result


def validate_scene_audio(result, shots, kind, elapsed, *, local_foley=False):
    entries = result.get('cues')
    if not isinstance(entries, list) or len(entries) > sum(not shot['dialogue'].strip() for shot in shots):
        raise ValueError('旁白超出无对白的镜头数量。')
    offsets = []
    for shot in shots:
        offsets.append(elapsed)
        elapsed += shot['clip_seconds']
    previous = 0
    cues = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError('旁白格式无效。')
        index = entry.get('shot')
        if type(index) is not int or not previous < index <= len(shots):
            raise ValueError('旁白镜号无效、重复或顺序错误。')
        previous = index
        shot = shots[index - 1]
        start, end = entry.get('start'), entry.get('end')
        line = text_field(entry, 'text')
        if not cue_fits(entry, shot):
            raise ValueError(f'旁白与对白冲突或超出第 {index} 镜的录制时间。')
        cues.append({'shot_id': shot['id'], 'start': start, 'end': end,
                     'timeline_start': round(offsets[index - 1] + start, 2), 'text': line,
                     'delivery': text_field(entry, 'delivery'), 'sound_bridge': text_field(entry, 'sound_bridge')})
    music = validate_music(deepcopy(result.get('music')), shots)
    if kind == 'trailer' and 'promo_beat' in shots[0]:
        lotus_promo.place_music_accents(music, shots, {cue['shot'] for cue in entries})
    if any('direction' in shot for shot in shots):
        validate_music_direction(music, shots)
    effects = validate_sound_effects(result.get('effects'), shots, entries, local_foley=local_foley)
    return music, effects, cues, elapsed


def post_sound_sources(shots, effects):
    starts = {}
    elapsed = 0
    for shot in shots:
        starts[shot['id']] = elapsed
        elapsed += shot['clip_seconds']
    reserved = {shot['id']: [] for shot in shots}
    for cue in effects:
        start = starts[cue['shot_id']] + cue['offset']
        end = start + cue['duration']
        for shot in shots:
            shot_start = starts[shot['id']]
            if start < shot_start + shot['clip_seconds'] and end > shot_start:
                sources = reserved[shot['id']]
                if cue['source'] not in sources:
                    sources.append(cue['source'])
    return reserved


def validate_sound_effects(entries, shots, narration, *, local_foley=False):
    if not isinstance(entries, list):
        raise ValueError('空间音效须列出有明确来源的声部。')
    offsets = [0]
    for shot in shots:
        offsets.append(offsets[-1] + shot['clip_seconds'])
    effects = []
    occupied = []
    for cue in entries:
        if not isinstance(cue, dict):
            raise ValueError('空间音效格式无效。')
        index, offset, duration, pan = (cue.get(key) for key in ('shot', 'offset', 'duration', 'pan'))
        asset = cue.get('asset')
        maximum = foley_duration_limit(asset)
        if (type(index) is not int or not 1 <= index <= len(shots)
                or type(offset) not in (int, float) or not -1.5 <= offset < shots[index - 1]['clip_seconds']
                or type(duration) not in (int, float) or not .08 <= duration <= maximum
                or type(pan) not in (int, float) or not -1 <= pan <= 1
                or cue.get('space') not in ('open', 'room', 'hall')
                or cue.get('distance') not in ('near', 'mid', 'far')
                or cue.get('level') not in ('subtle', 'normal', 'peak')):
            raise ValueError(f'空间音效的时长、方位、距离或强度无效。'
                             f'镜号 {index}，素材 {asset}，时长 {duration}，此素材上限 {maximum} 秒。')
        if local_foley or asset is not None:
            from film_shared_foley import PREFIX, resolve

            if isinstance(asset,str) and asset.startswith(PREFIX):
                resolve(asset,duration)
            elif not isinstance(asset,str) or asset not in FOLEY or asset=='wet-step' and duration<.38:
                raise ValueError(f'第 {index} 镜请选真实可执行的已登记拟音，或交由同期声承担。')
        start = offsets[index - 1] + offset
        end = start + duration
        source = text_field(cue, 'source')[:240]
        name = ''.join(source.split()).casefold()
        if not 0 <= start < end <= offsets[-1]:
            raise ValueError('空间音效时间超出段落。')
        overlapping = [(other, level) for low, high, other, level in occupied if start < high and end > low]
        if any(other == name for other, _ in overlapping):
            raise ValueError('同一个声源在同一事件重复上轨。')
        if cue['level'] == 'peak':
            dialogue = any(shot['dialogue'].strip() and start < offsets[i + 1] and end > offsets[i]
                           for i, shot in enumerate(shots))
            speech = isinstance(narration, list) and any(
                isinstance(line, dict) and type(line.get('shot')) is int and 1 <= line['shot'] <= len(shots)
                and type(line.get('start')) in (int, float) and type(line.get('end')) in (int, float)
                and start < offsets[line['shot'] - 1] + line['end'] and end > offsets[line['shot'] - 1] + line['start']
                for line in narration)
            if dialogue or speech or any(level == 'peak' for _, level in overlapping):
                conflict = '同期对白' if dialogue else '画外旁白' if speech else '另一个拟音重音'
                raise ValueError(f'第 {index} 镜「{source}」重音在 {start:.2f}–{end:.2f} 秒盖住{conflict}。'
                                 '同一时刻只保留一个主重音，并为对白和旁白让位。')
        occupied.append((start, end, name, cue['level']))
        effects.append({**{key: cue[key] for key in ('offset', 'duration', 'pan', 'space', 'distance', 'level')},
                        'shot_id': shots[index - 1]['id'], 'source': source,
                        **({'asset':asset} if asset else {})})
    return effects


def validate_music(entries, shots):
    if not isinstance(entries, list):
        raise ValueError('配乐须按时间列出处在授权曲库的音乐段。')
    previous = 0
    for cue in entries:
        if not isinstance(cue, dict):
            raise ValueError('配乐段格式无效。')
        first, last, track = cue.get('first'), cue.get('last'), cue.get('track')
        if (type(first) is not int or type(last) is not int or not previous < first <= last <= len(shots)
                or not isinstance(track, str) or track not in TRACKS):
            raise ValueError('配乐段超出镜头范围或曲目不在授权曲库。')
        if 'accent_shot' in cue:
            accent = cue['accent_shot']
            if type(accent) is not int or not first <= accent <= last:
                raise ValueError('配乐重音须在相应音乐段内。')
        cue['reason'] = text_field(cue, 'reason')
        previous = last
    return entries
