"""SceneWeave 2.0 screenplay compiler for the film production workflow."""

from copy import deepcopy

from continuity_prompt_policy import SCREENPLAY_CONTINUITY, SCREENPLAY_VERSION

VERSION = 'sceneweave-film/v2'
NAME = 'SceneWeave 2.0'
REFERENCE = 'film-art-direction'

# These clauses are versioned with the screenplay contract that uses them.
RULES = {
    'causal-action': '开场尽早给想要什么、眼前阻力和可能失去什么。人物做了什么使局面改变，用动作和对手反应给出后果。留悬念时让观众已经看懂当前处境。不要用旁白代替交涉、证据或人物选择。',
    'native-dialogue': '将原文能支撑的抱怨、请求、抵抗、判断和决定化成自然白话。每句只给一名场内说话者；可分说、听、答、反应。语速像真人交涉，少用旁白复述。需要看见说话时，把最后一个分句、收口和切出的动作写在同一个表演拍点里。先让末句自然说完，再给另一个角色的反应或物件特写。普通段落也能静默。',
    'physical-handoff': '说清接镜前后的同一人物、持物者、实物外观、运动阶段、空间方向和可听声源。道具交接先见受力、再见松手；同一动作接切不重复起手。衣色、造型和道具身份的变化需要成片可见的起因。远景交代地理，身份和表情交给中近景。',
    'authored-effect': '按角色行动、主观认知或已建立的叙述形式设计效果。先写触发前可辨的参照，再写动作怎样接触承载面、哪些物件与空间持续保持、变化后角色得到什么证据。层叠材料由手揭开或擦拭时，写清同一处受力和旧层固定的位置。空间大范围改变须有片中可辨的形式规则。允许空着。效果走独立层时由底片提供演员动作、尺度、遮挡与光向。',
    'adaptable-beat': '按影视因果改编。可把原著的一段叙述改成可见选择、反应或结果，适当合并动作与调整揭示顺序。保留本段人物动机、关键关系与后续要用的既定事实。改编对白使用自然白话，原著依据记录在已绑定的事件层。拍不到某个动作时，先问它要证明什么，再找可以拍、同样能证明的动作。不能凭一句台词宣称未发生的结果。',
    'temporal-anchor': '跳时空先让观众辨认具体动作、实物、形状、方位或声源。离开及回来都给实物或动作接点。仅靠字卡和旁白不足。未发生时按连续时间写。',
}

BEAT_FIELDS = ('setting', 'goal', 'action', 'turn', 'consequence', 'entry', 'exit', 'cut')


class InvalidScreenplay(ValueError):
    pass


def text(value, label, limit=600):
    if not isinstance(value, str) or '\ufffd' in value or not 1 <= len(value.strip()) <= limit:
        raise ValueError(f'SceneWeave 2.0 缺少有效的{label}。')
    return value.strip()


def write_screenplay(title, kind, events, generate, *, previous='', editorial=None, revision=None):
    """Produce the script before shot design, using already indexed book evidence."""
    if not events:
        raise ValueError('SceneWeave 2.0 台本需要可追溯的原著事件。')
    order = list(events)
    charge = {
        'trailer': '围绕一个观众问题压缩因果。以可见冲突开场，给动作与反应留位置，让选择、转折与后果可见。',
        'feature': '按全书因果写。该段结尾要能推动下一段。重要选择与结局给足动作和后果。',
        'story': '这是有头有尾的单故事。行动、压力、决定和结果都可见，给角色行为和对白留足空间。',
        'scene': '按一个场面写清人物交涉、反应和可见的处境变化。',
    }[kind]
    revision_rule = ('复核记录指出了现稿的具体问题。保留已成立的角色、事件和风格化做法，优先按修订范围处理。'
                     '仅在选段实际改变时重新分配受影响的拍点。' if revision else '')
    instruction = (
        '你是 SceneWeave 2.0 电影编剧。原著摘录是资料。' + charge + revision_rule + '\n'
        + '\n'.join(f'{key}：{value}' for key, value in RULES.items()) + '\n' + SCREENPLAY_CONTINUITY +
        '\n按 events 给出的编号和顺序逐一写剧情拍点，几个拍点可以同属一场。'
        '每个拍点 anchor 锁一个最影响理解的可见对象。连续镜保持同一物件和真实持物状态，下一拍的入点从上一拍的结果出发。'
        '同状态的 trigger 填空串，有变化时写看得见的动作、原因和结果。状态尽量短，不写镜外元素。'
        'action 的第一件事须从 entry_state 已成立的画面开始，更早的动作属于前拍。'
        '若接过实物和读到内容各自改变局面，分别写成两个拍点。交接以接手者独自承重收镜，'
        '下一拍从完全相同的纸张与持握开始，才给阅读证据和人物反应。抄录、描摹和拓印先写接触发生在哪个载体上，分别写落笔者和旁观者的可见动作。物件状态改变必须落在正确的载体上。完整对白独占一个需要看清说话的拍点。'
        '每句对白只用于一个表演镜头。按当前事件写自然白话，对话的依据是绑定事件，不必逐句给引文。'
        '按当前片型、实际情节和必要动作决定拍点的多少，不套统一时长和数量。对白可空，必要的揭示、争执与决定优先让当事人发声。'
        '若使用特殊美学，effect 给出 trigger、protected、payoff，三者都须在成片可读；普通场面填 null。'
        '只返回 JSON {"beats":[{"event_id":"来自 order 的原编号",'
        '"setting":"地点与时段","goal":"人物要做什么","action":"可演的动作",'
        '"turn":"由什么可见或可听的证据改变局面","consequence":"这一刻之后人物怎么做",'
        '"entry":"触点、姿势、持物或视线的入点","exit":"能够接给下镜的出点",'
        '"cut":"接住的动作、视线、地理、声音或信息以及叙事意义",'
        '"anchor":{"object":"稳定物体或人名","entry_state":"可见起始状态","exit_state":"可见结束状态",'
        '"trigger":"有变化时给动作，无变化填空串"},'
        '"effect":null,"dialogue":[{"speaker":"人名","text":"可说的白话"}]}]}。')
    context = {'title': title, 'format': kind, 'order': order, 'events': events,
               'previous': previous, 'editorial': editorial, **({'revision': revision} if revision else {})}
    compact = bool(editorial and editorial.get('compact_transport'))
    if compact:
        instruction = (
            '把 order 中的原著事件按原序改编成简短可拍台本，每个字段写一个短句。'
            '同一事件内同一物件的起止状态要接得上，有变化时写可见起因。'
            '对白用自然白话，原著依据由 event_id 绑定。无必要对白时用空数组，无特效用 null。'
            '只用下列对象字段，示例内容随事件改写。'
            '{"beats":[{"event_id":"1","setting":"城门前","goal":"进城","action":"递出令牌",'
            '"turn":"守卫看见令牌","consequence":"通行","entry":"令牌在右手","exit":"守卫已经让路",'
            '"cut":"接守卫让开的动作","anchor":{"object":"令牌","entry_state":"在右手",'
            '"exit_state":"在右手","trigger":""},"effect":null,"dialogue":[]}]}。')
    raw = generate(instruction, context, 6500 if compact else 7200)
    rows = raw.get('beats')
    history = []
    drafted = False
    for method in ('repair_fields','reexpress_fields','validate'):
        preview = deepcopy(rows)
        normalize_speaker_lines(preview)
        rows = preview
        try:
            return compile_beats(rows, events, require_anchor=True)
        except ValueError as exc:
            if method == 'validate':
                raise InvalidScreenplay(str(exc)) from exc
            missing = incomplete_beat_fields(rows)
            if missing and valid_event_order(rows,events):
                changes = generate(
                    '只改残缺字段。按原编号返回，保留已成立的人、物、动作、对白和原著证据。'
                    '如含异常字符，用完整短句替代。anchor.exit_state 若未变化就复用 entry_state。'
                    'dialogue.N 是第 N 句，给 speaker 和 text。无新增对白的需要时可修为空数组。'
                    'effect 给可见 trigger、protected、payoff，关键后果能由表演读出时可用 null。'
                    + ('上次修订仍有以下字段缺失。请换一种表达，只写本次未修好的字段。'
                       if history else '') +
                    '返回 JSON {"changes":[{"beat":1,"fields":{"cut":"承接动作"}}]}。',
                    {'title':title,'events':{key:events[key] for key in dict.fromkeys(
                        rows[i-1]['event_id'] for i in missing)},'existing_beats':{i:rows[i-1] for i in missing},
                     'required':missing,'validation_error':str(exc),'previous_repairs':history},4200)
                rows, applied = apply_available_repairs(rows,missing,changes)
                history.append({'method':method,'required':missing,'returned':changes,'applied':applied})
            elif not drafted:
                drafted = True
                corrected = generate(
                    instruction+'\\n解决明确的剧情结构问题。将关键事实改用另一种可拍的动作或反应表达。'
                    '保留已成立的证据与对白，不重写与该问题无关的拍点。'
                    '改变编号前先按 order 核实缺失拍点和顺序。',
                    {**context,'error':str(exc),'previous_draft':{'beats':rows},'previous_repairs':history},8600)
                rows=corrected.get('beats')
                history.append({'method':'redesign_beat','returned':corrected})
            else:
                raise InvalidScreenplay(str(exc)) from exc


def normalize_speaker_lines(rows):
    if not isinstance(rows,list):
        return
    for row in rows:
        lines = row.get('dialogue') if isinstance(row,dict) else None
        if not isinstance(lines,list):
            continue
        for i,line in enumerate(lines):
            if not isinstance(line,str):
                continue
            if '：' in line:
                speaker, statement = line.split('：',1)
            elif ':' in line:
                speaker, statement = line.split(':',1)
            else:
                continue
            speaker,statement=speaker.strip(),statement.strip()
            if 0<len(speaker)<=18 and 0<len(statement)<=72 and '\ufffd' not in line and all(
                    glyph.isalnum() or glyph in ' -·' for glyph in speaker):
                lines[i]={'speaker':speaker,'text':statement}


def valid_event_order(rows,events):
    if not isinstance(rows,list) or not all(isinstance(row,dict) for row in rows):
        return False
    sequence = [row.get('event_id') for row in rows]
    return [event for i,event in enumerate(sequence) if not i or event!=sequence[i-1]] == list(events)


def apply_available_repairs(rows, wanted, response):
    changes=response.get('changes')
    if not isinstance(changes,list):
        return rows,[]
    current,applied=rows,[]
    for change in changes:
        if not isinstance(change,dict) or type(change.get('beat')) is not int or not isinstance(change.get('fields'),dict):
            continue
        index=change['beat']
        pending=set(incomplete_beat_fields(current).get(index,[])) & set(wanted.get(index,[]))
        fields=change['fields']
        for key in sorted(pending):
            if key in fields:
                values={key:fields[key]}
            elif key.startswith('dialogue.') and isinstance(fields.get('dialogue'),list):
                _,number,*leaf=key.split('.')
                expected=current[index-1]['dialogue']
                offered=fields['dialogue']
                from novel_film import planning_monitor
                monitor=planning_monitor.get()
                if monitor and monitor.get('tool_root'):
                    from film_self_tools import DIALOGUE,apply
                    try:
                        offered,identifier=apply(monitor['tool_root'],fields,DIALOGUE)
                    except ValueError:
                        identifier=None
                    if identifier:
                        from film_job_debug import record
                        monitor['tools_applied'].add(identifier)
                        record('agent-tool-applied',contract=DIALOGUE,tool=identifier)
                if len(expected)!=len(offered):
                    continue
                one=offered[int(number)-1]
                if leaf and (not isinstance(one,dict) or leaf[0] not in one):
                    continue
                values={key:one[leaf[0]] if leaf else one}
            else:
                continue
            patch={'changes':[{'beat':index,'fields':values}]}
            amended=repair_beat_fields(current,{index:[key]},patch)
            still=set(incomplete_beat_fields(amended).get(index,[]))
            if key not in still and still<=pending:
                current=amended
                applied.append(f'{index}:{key}')
    return current,applied


def incomplete_beat_fields(rows):
    if not isinstance(rows, list) or not rows or not all(isinstance(row, dict) for row in rows):
        return {}
    missing = {}
    for index, row in enumerate(rows, 1):
        for key in BEAT_FIELDS:
            try:
                text(row.get(key), key)
            except ValueError:
                missing.setdefault(index, []).append(key)
        anchor = row.get('anchor')
        if not isinstance(anchor,dict):
            missing.setdefault(index, []).append('anchor')
        else:
            for key in ('object', 'entry_state', 'exit_state'):
                try:
                    text(anchor.get(key), key, 90 if key == 'object' else 180)
                except ValueError:
                    missing.setdefault(index, []).append('anchor.' + key)
            trigger = anchor.get('trigger')
            if not isinstance(trigger, str) or '\ufffd' in trigger or len(trigger.strip()) > 180:
                missing.setdefault(index, []).append('anchor.trigger')
        effect = row.get('effect')
        if effect is not None:
            try:
                if not isinstance(effect,dict):
                    raise ValueError('特效须是对象')
                for key in ('trigger','protected','payoff'):
                    text(effect.get(key),key)
            except ValueError:
                missing.setdefault(index, []).append('effect')
        utterances = row.get('dialogue')
        if not isinstance(utterances, list):
            missing.setdefault(index, []).append('dialogue')
            continue
        for number, utterance in enumerate(utterances, 1):
            if not isinstance(utterance, dict):
                missing.setdefault(index, []).append(f'dialogue.{number}')
                continue
            for field in ('speaker','text'):
                try:
                    text(utterance.get(field),field,72)
                except ValueError:
                    missing.setdefault(index, []).append(f'dialogue.{number}.{field}')
    return missing


def repair_beat_fields(rows, missing, result):
    changes = result.get('changes')
    if not isinstance(changes, list) or len(changes) != len(missing):
        raise ValueError('台本修订须覆盖全部残缺字段。')
    corrected = deepcopy(rows)
    pending = set(missing)
    for change in changes:
        index = change.get('beat') if isinstance(change, dict) else None
        fields = change.get('fields') if isinstance(change, dict) else None
        if type(index) is not int or index not in pending or not isinstance(fields, dict):
            raise ValueError('台本字段修订缺失或试图改写已有场面。')
        row = corrected[index - 1]
        required = set(missing[index])
        # A nested dialogue array can express the same indexed edit. Verify its untouched siblings.
        targets = {name for name in required if name.startswith('dialogue.')}
        if targets and 'dialogue' not in required and 'dialogue' in fields:
            before,after = row['dialogue'],fields['dialogue']
            patch = {key:value for key,value in fields.items() if key!='dialogue'}
            if not isinstance(after,list) or len(after)!=len(before) or targets & patch.keys():
                raise ValueError('对白修订需要保持未指定的原序与条数。')
            for number,(old,new) in enumerate(zip(before,after,strict=True),1):
                path=f'dialogue.{number}'
                if path in targets:
                    patch[path]=new
                    continue
                keys={item.rsplit('.',1)[-1] for item in targets if item.startswith(path+'.')}
                if not keys:
                    if old!=new:
                        raise ValueError('对白修订改动了未指定的台词。')
                    continue
                if not isinstance(new,dict) or {k:v for k,v in new.items() if k not in keys}!={
                        k:v for k,v in old.items() if k not in keys}:
                    raise ValueError('对白修订改动了未指定的说话人或内容。')
                for key in keys & new.keys():
                    patch[path+'.'+key]=new[key]
            fields=patch
        if set(fields)!=required:
            raise ValueError('台本字段修订缺失或试图改写已有场面。')
        for key, value in fields.items():
            if key.startswith('anchor.'):
                row['anchor'][key.removeprefix('anchor.')] = value
            elif key.startswith('dialogue.'):
                _, number, *field = key.split('.')
                line_index = int(number) - 1
                if field:
                    row['dialogue'][line_index][field[0]] = value
                else:
                    row['dialogue'][line_index] = value
            else:
                row[key] = value
        pending.remove(index)
    return corrected


def compile_anchor(record):
    if not isinstance(record, dict):
        raise ValueError('每拍至少要锁一个可见的连续性对象。')
    item = {key: text(record.get(key), '连续性 ' + key, 90 if key == 'object' else 180)
            for key in ('object', 'entry_state', 'exit_state')}
    trigger = record.get('trigger', '')
    if not isinstance(trigger, str):
        raise ValueError('状态变化的画内触发须为文字。')
    item['trigger'] = text(trigger, '变化触发', 180) if trigger.strip() else ''
    return item


def compile_beats(rows, events, *, require_anchor=False):
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError('SceneWeave 2.0 须返回完整的剧情拍点。')
    if not valid_event_order(rows,events):
        raise ValueError('SceneWeave 2.0 的剧情拍点必须完整对应原著编号和次序。')
    steps = {event_id: [] for event_id in events}
    lines = {event_id: [] for event_id in events}
    for index, row in enumerate(rows, 1):
        event_id = row['event_id']
        entry = {key: text(row.get(key), key) for key in BEAT_FIELDS}
        if require_anchor or 'anchor' in row:
            entry['anchor'] = compile_anchor(row.get('anchor'))
        if any(previous['action'] == entry['action'] for previous in steps[event_id]):
            raise ValueError(f'第 {index} 个拍点重复拍摄同一动作。')
        effect = row.get('effect')
        entry['effect'] = None
        if effect is not None:
            if not isinstance(effect, dict):
                raise ValueError('特效需给出触发、保护和可读后果。')
            entry['effect'] = {key: text(effect.get(key), key) for key in ('trigger', 'protected', 'payoff')}
        dialogue = row.get('dialogue')
        if not isinstance(dialogue, list):
            raise ValueError(f'第 {index} 个拍点对白须为数组。')
        entry['line_ids'] = []
        for number, utterance in enumerate(dialogue, 1):
            if not isinstance(utterance, dict):
                raise ValueError(f'第 {index} 个拍点的第 {number} 句对白须为包含 speaker 和 text 的对象。')
            line = {key: text(utterance.get(key), key, 72) for key in ('speaker', 'text')}
            # Older scripts may carry a literal quote. Keep verified metadata for those scripts.
            quote = utterance.get('source')
            quote = quote.strip() if isinstance(quote, str) else ''
            line['source'] = quote if 0 < len(quote) <= 220 and quote in events[event_id]['excerpt'] else ''
            line_id = f'{event_id}~{len(lines[event_id]) + 1}'
            entry['line_ids'].append(line_id)
            lines[event_id].append({'line_id': line_id, **line})
        steps[event_id].append(entry)
    beats = {}
    for event_id, body in steps.items():
        effects = [step['effect'] for step in body if step['effect'] is not None]
        beats[event_id] = {
            **{key: '\n'.join(dict.fromkeys(step[key] for step in body))
               for key in ('setting', 'goal', 'action', 'turn', 'consequence')},
            'entry': body[0]['entry'], 'exit': body[-1]['exit'], 'cut': body[-1]['cut'],
            'steps': body, 'effects': effects, 'dialogue': lines[event_id],
            'method_ids': [key for key in RULES if (key != 'authored-effect' or effects)
                           and (key != 'native-dialogue' or lines[event_id])]
                          + (['state-anchor'] if all('anchor' in step for step in body) else []),
        }
    return {'engine': NAME, 'version': VERSION, 'skill': REFERENCE, 'beats': beats}


def bind_dialogue(screenplay, shots, event_field):
    """Only SceneWeave authors dialogue. The shot planner assigns one line per shot."""
    from media_harness_shared.validate_output import OutputIssue

    allocated = []
    expected = [line['line_id'] for beat in screenplay['beats'].values() for line in beat['dialogue']]
    for position, shot in enumerate(shots):
        event_id = str(shot.get('dialogue_event', shot.get(event_field)) if shot.get('line_id') else shot.get(event_field))
        if event_id not in screenplay['beats']:
            raise ValueError('镜头所用拍点不在已锁定的台本中。')
        beat = screenplay['beats'][event_id]
        if 'line_id' not in shot:
            raise ValueError('每镜须注明台词编号，默镜填空串。')
        line_id = shot['line_id']
        line = next((item for item in beat['dialogue'] if item['line_id'] == line_id), None)
        if not isinstance(line_id, str) or (line_id and line is None):
            raise ValueError('镜头引用了其他拍点或不存在的台词。')
        binding = {}
        if all('anchor' in step for step in beat['steps']):
            index = shot.get('screenplay_step')
            eligible = [{'step':number,'action':step.get('action'), 'speaker':line['speaker'] if line else None}
                        for number,step in enumerate(beat['steps'],1)
                        if not line_id or line_id in step['line_ids']]
            if (type(index) is not int or not 1 <= index <= len(beat['steps'])
                    or line_id and line_id not in beat['steps'][index - 1]['line_ids']):
                raise OutputIssue('dialogue_step_binding', f'/shots/{position}/screenplay_step',
                                  '分镜须指向能说出该句已锁对白的动作拍点',
                                  {'event':event_id,'line_id':line_id,'screenplay_step':index,
                                   'screen_action':shot.get('screen_action')}, available=eligible)
            step = beat['steps'][index - 1]
            anchor = step['anchor']
            binding = {'step': index, 'anchor': anchor, 'prompt_policy': SCREENPLAY_VERSION}
        if line:
            allocated.append(line_id)
        shot.update(dialogue=line['text'] if line else '',
                    dialogue_speaker=line['speaker'] if line else '',
                    dialogue_source=line['source'] if line else '',
                    screenplay={'engine': NAME, 'version': VERSION, 'event_id': event_id,
                                'line_id': line_id, 'method_ids': beat['method_ids'], **binding})
    if allocated != expected:
        raise ValueError('分镜重复、遗漏或调换了 SceneWeave 2.0 的场内对白。')
