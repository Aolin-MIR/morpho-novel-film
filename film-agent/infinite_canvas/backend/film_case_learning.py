"""Learn scoped repair lessons from existing, version-bound production checks."""

import fcntl
import json
from pathlib import Path
import time

from film_speech import normalized_words
from media_segments import fingerprint

SOURCES = ('repair-edge', 'verify-edit', 'dialogue-evidence')
METHODS = {
    'crop-action-window': {
        'mode': 'lost-action-phase',
        '适用': '同一源镜有可利用的完整动作，且可以通过保留正确的取点和局部裁切避开误导。',
        '做法': '先在原速素材中确认起手、接触、实际变化和停稳，再定入出点和裁切。用连续画面复核这些阶段是否仍存在。',
        '边界': '画外省略只有在当前戏允许时成立。裁切不能补回源片缺失的动作。',
    },
    'trim-action-window': {
        'mode': 'lost-action-phase',
        '适用': '问题来自入出点，原镜含有完整动作，构图可以保持。',
        '做法': '选择能看见动作起因、执行和结果的连贯窗口，复查实际剪接的连续运动。',
        '边界': '缺失的动作阶段不能靠改时长补足。',
    },
    'native-line-window': {
        'mode': 'speech-window-truncation',
        '适用': '当前镜头需要完整的原生对白，原声转写已听到同一句的开头但没听到尾句。',
        '做法': '在原片完整声轨先核对尾句是否被取点截掉。确实没说完时，拍摄明确留出完整说完和收口的时间，再独立转写验证。',
        '边界': '保留字句只证明原声文本范围，不证明嘴型、语速或说话者形象正确。',
    },
    'silent-source-window': {
        'mode': 'unexpected-source-speech',
        '适用': '切入段应当无对白，切出段有必须保留的原句。',
        '做法': '分开核原句和新入段的实际声轨。只选经转写核实无额外发声的窗口，再在真实导出上复验两个区间。',
        '边界': '转写只证明检查窗口的发声结果，口型和声源归属仍由实际音画复核。',
    },
}


def read_receipt(root, row, personal_file, filename):
    result = json.loads(row['result'])
    actual = personal_file(result['artifact'])
    expected = root / 'artifacts' / row['project'] / row['id'] / filename
    if actual != expected:
        raise ValueError('经验回执不属于该制作任务。')
    digest = fingerprint(actual)
    if 'artifact_sha256' in result and result['artifact_sha256'] != digest:
        raise ValueError('经验回执的实际指纹已变化。')
    return result, json.loads(actual.read_text()), {'path':str(actual),'sha256':digest}


def media_path(personal_file, locator, expected):
    path = personal_file(locator)
    if fingerprint(path) != expected:
        raise ValueError('经验引用的媒体指纹与原验收回执不同。')
    return {'path':str(path),'sha256':expected}


def edge_trial(root, row, personal_file):
    result, receipt, report = read_receipt(root, row, personal_file, 'edge-repair.json')
    motion = receipt.get('temporal_verification', {}).get('motion')
    av = result.get('continuous_evidence')
    if motion not in {'pass', 'fail'} or not av or not result.get('candidate_sha256'):
        return None
    if receipt['candidate_sha256'] != result['candidate_sha256'] or receipt['state'] != result['state']:
        raise ValueError('实剪结果与回执不同。')
    if any(receipt['av_evidence'].get(key) != value for key, value in av.items()):
        raise ValueError('实剪连续音画与回执不同。')
    verify = receipt.get('verification', {})
    if motion == 'fail' and verify.get('action') == 'fail':
        outcome = 'failed'
    elif motion == 'pass' and result['state'] == 'verified_candidate' and verify.get('action') == 'pass':
        outcome = 'passed'
    else:
        return None
    change = receipt.get('alternative') or receipt['proposal']['action']
    if change.get('tool') not in {'trim', 'crop'}:
        return None
    method = 'crop-action-window' if change['tool'] == 'crop' else 'trim-action-window'
    original = [media_path(personal_file, av[part+'_clip'], av[part+'_sha256']) for part in ('left', 'right')]
    candidate = media_path(personal_file, result['candidate'], result['candidate_sha256'])
    return {'method':method, 'outcome':outcome,
            'source_id':receipt['right_sha256'], 'output_id':candidate['sha256'],
            'evidence':[report, *original, candidate],
            'frames':{'cut':receipt['cut_frame'],'source':change['frames']}}


def audio_trial(root, row, personal_file):
    result, receipt, report = read_receipt(root, row, personal_file, 'verification.json')
    original, incoming = receipt.get('protected_line'), receipt['audio']
    if not original or original.get('exact') is not True:
        return None
    if incoming.get('exact') is False and incoming.get('word_match') == 'unexpected_speech':
        outcome = 'failed'
    elif (incoming.get('exact') is True and incoming.get('word_match') == 'no_dialogue_detected'
          and result['state'] == receipt['state'] == 'verified_working_branch'):
        outcome = 'passed'
    else:
        return None
    branch = receipt['branch']
    plan = branch['plan']
    source = media_path(personal_file, plan['source'], plan['source_sha256'])
    candidate = media_path(personal_file, branch['media'], branch['media_sha256'])
    return {'method':'silent-source-window', 'outcome':outcome, 'source_id':source['sha256'],
            'output_id':candidate['sha256'],'evidence':[report, source, candidate],
            'frames':{'cut':plan['spec']['boundary'],'source':plan['frames'],
                      'protected':plan['spec']['protected_line']['frames']}}


def truncated_line(line):
    if not isinstance(line,dict) or any(not isinstance(line.get(key),str) for key in ('expected','transcript')):
        return False
    expected = normalized_words(line['expected'])
    heard = normalized_words(line['transcript'])
    return len(heard)>=2 and len(heard)<len(expected) and expected.startswith(heard)


def dialogue_trial(root, row, personal_file):
    result, receipt, report = read_receipt(root,row,personal_file,'dialogue-evidence.json')
    lines = receipt['lines']
    inputs = json.loads(row['inputs'])
    if len(lines)!=1 or len(inputs['lines'])!=1:
        return None
    line, = lines
    cue, = inputs['lines']
    if line['expected']!=cue['text'] or line['start_seconds']!=cue['in']:
        raise ValueError('原声转写与已绑定台词或时间不一致。')
    if line.get('exact') is True and result.get('transcripts_exact') is True:
        outcome = 'passed'
    elif line.get('word_match')=='mismatch' and truncated_line(line):
        outcome = 'failed'
    else:
        return None
    if inputs.get('source_sha256',line['sha256'])!=line['sha256']:
        raise ValueError('转写结果与原声来源版本不同。')
    source = media_path(personal_file,inputs['source'],line['sha256'])
    return {'method':'native-line-window', 'outcome':outcome,
            'source_id':source['sha256'],'output_id':report['sha256'],'evidence':[report, source],
            'seconds':[line['start_seconds'],line['end_seconds']]}


def collect(db, root, personal_file, limit=20):
    rows = db.execute('''SELECT jobs.* FROM jobs LEFT JOIN film_case_learning learned ON learned.job_id=jobs.id
        WHERE jobs.kind IN (?,?,?) AND jobs.state='completed' AND learned.job_id IS NULL
        ORDER BY jobs.rowid LIMIT ?''', (*SOURCES,limit)).fetchall()
    extractors = {'repair-edge':edge_trial,'verify-edit':audio_trial,'dialogue-evidence':dialogue_trial}
    for row in rows:
        extract = extractors[row['kind']]
        try:
            evidence = extract(root,row,personal_file)
            scan = 'collected' if evidence else 'insufficient'
        except (OSError, ValueError, KeyError, AttributeError, TypeError) as exc:
            evidence = {'issue':type(exc).__name__+': '+str(exc)}
            scan = 'evidence_unavailable'
        with db:
            material = evidence if scan == 'collected' else {}
            db.execute('''INSERT OR IGNORE INTO film_case_learning
                (job_id,scan,method,outcome,source_sha256,evidence) VALUES (?,?,?,?,?,?)''',
                (row['id'],scan,material.get('method'),material.get('outcome'),material.get('source_id'),
                 json.dumps(evidence,ensure_ascii=False)))
    return len(rows)


def lessons(db, project, modes):
    active = {name:method for name,method in METHODS.items() if method['mode'] in modes}
    if not active:
        return []
    names = ','.join('?' for _ in active)
    statistics = db.execute(f'''SELECT learned.method,
        count(DISTINCT CASE WHEN learned.outcome='passed' AND jobs.project<>? THEN jobs.project END) AS books,
        count(DISTINCT CASE WHEN learned.outcome='passed' AND jobs.project<>? THEN learned.source_sha256 END) AS sources,
        count(DISTINCT CASE WHEN learned.outcome='passed' AND jobs.project=? THEN learned.source_sha256 END) AS local,
        count(DISTINCT CASE WHEN learned.outcome='failed' THEN learned.source_sha256 END) AS failures
        FROM film_case_learning learned JOIN jobs ON jobs.id=learned.job_id
        WHERE learned.scan='collected' AND learned.method IN ({names}) GROUP BY learned.method''',
        (project,project,project,*active)).fetchall()
    summaries = []
    for name,books,sources,local,failures in statistics:
        if failures:
            confidence = '有反例，使用前复核条件'
        elif books >= 2 and sources >= 2:
            confidence = '不同作品重复实测通过'
        else:
            confidence = '少量实测，作为候选'
        summaries.append({'方法':name, **{k:v for k,v in active[name].items() if k != 'mode'},
                          '证据等级':confidence, '通过的外部作品数':books,
                          '本片通过来源数':local, '失败来源数':failures})
    return summaries[:3]


def watch(db, root, personal_file, once=False):
    with (root/'case-learning.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        while True:
            count = collect(db,root,personal_file)
            if once:
                return
            if not count:
                time.sleep(25)
