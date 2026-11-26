"""Versioned preventive filmmaking guidance, backed by actual before/after evidence."""
from hashlib import sha256
import json
from pathlib import Path
import re

from media_segments import fingerprint

CATALOG = Path(__file__).resolve().parents[2] / 'skills/film-art-direction/references/continuity-cases.json'
SCHEMA = """
CREATE TABLE IF NOT EXISTS film_continuity_lessons(
    id TEXT PRIMARY KEY, project TEXT NOT NULL, proposal TEXT NOT NULL,
    evidence TEXT NOT NULL, created_at TEXT NOT NULL
)
"""
TITLE_LIMIT = 100


def library():
    raw = CATALOG.read_bytes()
    return {**json.loads(raw), 'sha256': sha256(raw).hexdigest()}


def directions():
    return ('优先在拍摄前选小范围、因果清楚的防穿帮方案。计划只改变贴身道具时，'
            '拍清触发，锁同一人物和穿着，独立拍摄或合成物件结果，再回人物反应。'
            '同底片局部效果使用 protected-effect，输入 plate、rgba 和逐帧 labels，保护人物与服装像素。'
            '需要认人时用近景身份板。事件、有意变化、承载对象与镜头内触发一起指定。'
            '可用 film-continuity-skill 查规则。新问题从退件证据自动记录，'
            '纯画面用 review-av 的 focus=picture；有口型或发声疑点才用音画。'
            '新经验的修后 review-av 加 continuity_trial（lesson、before），通过即自动登记修前修后。'
            '跨作品验证后才进入通用拍摄。')


def proposal(value):
    fields = {'issue', 'triggers', 'prevention', 'capture'}
    if not isinstance(value, dict) or value.keys() != fields:
        raise ValueError('经验须提供现象、适用条件、预防方法和可拍摄的具体动作。')
    limits = {'issue': TITLE_LIMIT, 'prevention': 320, 'capture': 140}
    normalized = {}
    for key, length in limits.items():
        item = value[key]
        if not isinstance(item, str) or not 3 <= len(item.strip()) <= length or any(ord(c)<32 for c in item):
            raise ValueError(f'经验字段 {key} 需要一条简洁的纯文本。')
        normalized[key] = item.strip()
    triggers = value['triggers']
    if (not isinstance(triggers, list) or not 2 <= len(triggers) <= 5
            or any(not isinstance(x, str) or not 2 <= len(x.strip()) <= 32
                   or not re.fullmatch(r'[\w -]+', x.strip()) for x in triggers)):
        raise ValueError('新规则须有 2–5 个与该类失误具体相关的检索词。')
    normalized['triggers'] = sorted({item.strip().casefold() for item in triggers})
    if len(normalized['triggers']) < 2:
        raise ValueError('至少需要两个不同的具体检索词。')
    return normalized


def learn(db, project, identifier, value, evidence, created_at):
    clean = proposal(value)
    db.execute('INSERT OR IGNORE INTO film_continuity_lessons VALUES (?,?,?,?,?)',
               (identifier, project, json.dumps(clean, ensure_ascii=False),
                json.dumps([evidence], ensure_ascii=False), created_at))
    return identifier


def learned(db, project, *, include_observed=False):
    rows = db.execute('SELECT * FROM film_continuity_lessons ORDER BY rowid DESC').fetchall()
    result = []
    for row in rows:
        evidence = json.loads(row['evidence'])
        compared = [item for item in evidence if item.get('comparison')]
        global_rule = any(item['project'] != row['project'] for item in compared) and any(
            item['project'] == row['project'] for item in compared)
        retired = any(item.get('retired') for item in evidence)
        scope = 'retired' if retired else 'cross-project' if global_rule else 'project' if compared else 'observed'
        if (not include_observed and (retired or not compared)) or (not global_rule and project!=row['project']):
            continue
        result.append({'id':row['id'], 'scope':scope, **json.loads(row['proposal']), 'evidence':evidence})
    return result


def select(shot, learned_rules=()):
    current = library()
    content = '\n'.join(str(shot.get(key,'')) for key in ('opening','action','outcome','camera','soundscape')).casefold()
    priority = {'unmotivated-transformation':4,'intentional-effect-legibility':2,'graphic-evidence':2}
    ranked = []
    for rule in [*current['rules'], *learned_rules]:
        hits = [term for term in rule['triggers'] if term.casefold() in content]
        learned_rule = 'scope' in rule
        if hits and (not learned_rule or len(hits) >= 2):
            ranked.append((len(hits)+priority.get(rule['id'],0) + (4 if learned_rule else 0),
                           rule['id'], rule['capture']))
    chosen = [{'id':identifier, 'instruction':instruction} for _, identifier, instruction
              in sorted(ranked, reverse=True)[:3]]
    return {'version':current['version'], 'catalog_sha256':current['sha256'], 'rules':chosen}


def apply(prompt, plan):
    """Keep H3's native six sections and record only rules actually sent."""
    header = '\n\noverall_soundscape:\n'
    index = prompt.index(header) if header in prompt else len(prompt)
    additions = []
    applied = []
    for rule in plan['rules']:
        line = '\n' + rule['instruction']
        if len(prompt) + sum(map(len,additions)) + len(line) <= 5000:
            additions.append(line)
            applied.append(rule)
    applied_sha256 = sha256(json.dumps(applied, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    return prompt[:index] + ''.join(additions) + prompt[index:], {**plan, 'rules':applied,
                                                                  'applied_sha256':applied_sha256}


def av_evidence(agent, db, project, identifier, finding):
    row = db.execute("SELECT * FROM jobs WHERE id=? AND project=? AND kind='review-av' AND state='completed'",
                     (identifier, project)).fetchone()
    if row is None:
        raise ValueError('经验须引用本项目已完成的连续音画审片。')
    result = json.loads(row['result'])
    receipt = agent.personal_file(result['artifact'])
    if fingerprint(receipt) != result['artifact_sha256']:
        raise ValueError('音画审片回执已变化。')
    report = json.loads(receipt.read_text())
    if report['review']['finding'] != finding or not report['review']['observations']:
        raise ValueError('审片未给出与该阶段相符的可见或可听证据。')
    clip = agent.personal_file(report['clip'])
    if fingerprint(clip) != report['clip_sha256']:
        raise ValueError('经验所引的实际连续片段已变化。')
    request = json.loads(row['inputs'])
    return {'job':identifier,'source_sha256':report['source_sha256'],'clip_sha256':report['clip_sha256'],
            'focus':report.get('focus','av'),
            'frames':report['frames'],'question':request['question'],'receipt_sha256':result['artifact_sha256']}


def revise(agent, db, project, identifier, request):
    action = request.get('action')
    if action == 'replay-capture' and set(request) == {'action','case'}:
        document=agent.personal_file(request['case'])
        case=json.loads(document.read_text())
        if case['project']!=project:
            raise ValueError('跨片复验要绑定对应作品的实际素材。')
        before,after=(agent.personal_file(case[key]['path']) for key in ('before','after'))
        for role,media in (('before',before),('after',after)):
            track=next(item for item in agent.probe(media)['streams'] if item['codec_type']=='video')
            if (fingerprint(media)!=case[role]['sha256'] or int(track['nb_frames'])!=case['frames']
                    or track['avg_frame_rate']!='24/1'):
                raise ValueError('复验采用的修前修后素材与已审记录不同。')
        if fingerprint(before)==fingerprint(after):
            raise ValueError('复验需要实际不同的修前修后版本。')
        from h3_prompt import compile_reference_prompt
        shot=case['shot']
        duration=float(case['duration'])
        plan=select(shot,learned(db,project))
        prompt=compile_reference_prompt(shot,duration,len(shot['pictures']),0,False)
        compiled,applied=apply(prompt,plan)
        if not set(case['expected']) <= {item['id'] for item in applied['rules']}:
            raise ValueError('实际拍摄输入没有自动命中对应的防穿帮规则。')
        if any(rule['instruction'] not in compiled for rule in applied['rules']):
            raise ValueError('命中规则没有进入实际 H3 拍摄文案。')
        return {'status':'passed','project':project,'case_sha256':fingerprint(document),
                'continuity_skill':applied,'compiled_prompt_sha256':sha256(compiled.encode()).hexdigest(),
                'actual_comparison':{key:case[key] for key in ('before','after','original_frames')},
                'new_render':False}
    if action == 'list' and set(request) == {'action'}:
        return {**library(),'learned':learned(db,project,include_observed=True)}
    if action == 'propose' and set(request) == {'action','review','lesson'}:
        evidence = av_evidence(agent,db,project,request['review'],'contradicted')
        with db:
            learn(db,project,identifier,request['lesson'],evidence,agent.timestamp())
        return {'lesson':identifier,'scope':'observed','evidence':evidence}
    if action == 'retire' and set(request) == {'action','lesson','review','reason'}:
        return retire(agent,db,project,request)
    if action != 'verify' or set(request) != {'action','lesson','before','after'}:
        raise ValueError('用 list 查询，propose 登记问题，verify 对照，retire 停用已证实退步的规则。')
    before = av_evidence(agent,db,project,request['before'],'contradicted')
    after = av_evidence(agent,db,project,request['after'],'supported')
    if (before['question'].strip() != after['question'].strip() or before['focus']!=after['focus']
            or before['source_sha256'] == after['source_sha256']
            or before['clip_sha256'] == after['clip_sha256']):
        raise ValueError('对照须用同一审片问题和实际不同的修前修后媒体。')
    comparison = {'project':project,'comparison':True,'before':before,'after':after}
    with db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT * FROM film_continuity_lessons WHERE id=?',(request['lesson'],)).fetchone()
        if row is None:
            raise ValueError('先登记可以核对的新问题。')
        evidence = json.loads(row['evidence'])
        if any(item.get('retired') for item in evidence):
            raise ValueError('这条旧规则已停用。请登记有实质变化的做法。')
        if row['project'] != project and not any(e.get('comparison') and e['project']==row['project'] for e in evidence):
            raise ValueError('先验证规则在案例原项目中确实有效。')
        origin=evidence[0]
        if row['project'] == project and (origin['source_sha256'] != before['source_sha256']
                or (origin.get('job') and origin['job'] != before['job'])
                or (not origin.get('job') and
                    max(origin['frames'][0],before['frames'][0])>=min(origin['frames'][1],before['frames'][1]))):
            raise ValueError('原项目对照须针对提炼该规则的素材和实际问题区间。')
        for item in evidence:
            if item.get('comparison') and item['before']['job']==before['job'] and item['after']['job']==after['job']:
                break
            if item.get('comparison') and (item['before']['clip_sha256']==before['clip_sha256']
                                           or item['after']['clip_sha256']==after['clip_sha256']):
                raise ValueError('已有样片不能作为新的独立对照。')
        else:
            db.execute('UPDATE film_continuity_lessons SET evidence=? WHERE id=?',
                       (json.dumps([*evidence,comparison],ensure_ascii=False),request['lesson']))
    return next(item for item in learned(db,project) if item['id']==request['lesson'])


def retire(agent, db, project, request):
    reason=request['reason']
    if not isinstance(reason,str) or not 6 <= len(reason.strip()) <= 360:
        raise ValueError('退步回执要说明这条规则如何导致具体问题。')
    evidence=av_evidence(agent,db,project,request['review'],'contradicted')
    with db:
        db.execute('BEGIN IMMEDIATE')
        active=next((item for item in learned(db,project) if item['id']==request['lesson']),None)
        if active is None:
            raise ValueError('只能停用已在本项目生效的规则。')
        known=set()
        for item in active['evidence']:
            if item.get('comparison'):
                known.update((item['before']['source_sha256'],item['after']['source_sha256']))
        if evidence['source_sha256'] in known:
            raise ValueError('停用需要一份过去对照中未使用过的实际素材。')
        db.execute('UPDATE film_continuity_lessons SET evidence=? WHERE id=?',
            (json.dumps([*active['evidence'],{'retired':True,'project':project,'reason':reason,'review':evidence}],
                        ensure_ascii=False),request['lesson']))
    return {'lesson':request['lesson'],'scope':'retired','evidence':evidence}
