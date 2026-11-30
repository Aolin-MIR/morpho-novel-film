"""Run Morpho film work and persist its receipts inside the personal DSW workspace."""
import argparse
from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from datetime import datetime, timezone
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'infinite_canvas' / 'backend'))
from dotenv import dotenv_values

from film_cut_methods import editorial_candidates, protect_native_dialogue
from film_edges import extract_cut, write_receipt
import film_experience
import film_continuity_skill
import film_review_sampling as sampling
from film_source_windows import require_clean_source_window, require_time_window
from h3_reference_plate import derive_plate
from media_segments import concat_segments, fingerprint, prepare_segment

WORKSPACE = Path('/mnt/AIRSSD/user_workspace/liaolin2')
sys.path.append(str(WORKSPACE))
ROOT = WORKSPACE / 'morpho-personal' / 'film-agent'
LANES = {
    'research': 'research', 'repair-plan': 'text-repair', 'story-plan': 'planning',
    'record-case': 'cpu', 'film-continuity-skill':'cpu', 'protected-effect':'cpu', 'film-prop-insert':'cpu', 'film-prop-reframe':'cpu', 'film-art-transition':'cpu', 'assemble': 'cpu', 'cut-evidence': 'cpu', 'openfilm': 'cpu',
    'film-coverage-edit':'production-control',
    'film-sound-conform':'cpu', 'film-captions':'cpu', 'film-delivery-cut': 'production-control', 'film-project': 'project', 'film-reference': 'assets', 'film-mix': 'mix', 'film-package': 'mix', 'film-debug': 'text-repair', 'film-tool-build':'text-repair',
    'film-shot-reframe':'text-repair', 'film-checklist-brief':'production-control', 'film-checklist-repair':'production-control', 'film-narration':'narration', 'film-runtime-extension':'text-repair',
    'dialogue-evidence': 'cpu', 'dialogue-equivalence': 'text-repair', 'dialogue-local-repair': 'picture', 'publish-screening': 'text',
    'timeline-context': 'cpu', 'continuous-cut': 'cpu',
    'direct-cut': 'picture', 'registered-join': 'cpu', 'review-registered-join': 'picture',
    'revise-registered-join': 'picture', 'same-plate-join': 'cpu',
    'review-av': 'picture', 'timeline-patch': 'mix', 'verify-timeline-patch': 'picture',
    'editorial-asset': 'cpu', 'direct-creative-tool':'text-repair', 'film-director-captions':'text-repair', 'media-tool-build': 'text-repair', 'media-tool-apply': 'cpu',
    'render': 'video', 'review-shot': 'picture', 'review-event': 'picture', 'expert-shot-review': 'picture',
    'repair-edge': 'picture', 'adapt-edge': 'picture', 'film-local-advice': 'local-advice', 'film-look-review': 'picture',
    'film-look-redesign': 'picture',
}
H3_SLOTS = {0: 28188, 1: 28191}
if os.environ.get('MORPHO_FILM_APPROVED_H3_GPU4') == '1':
    H3_SLOTS[4] = 28194
STORY_RETRY_DELAYS = (30, 120)
VIDEO_LANE = 'video'
PLANNING_LANES = ('planning', 'planning-parallel', 'planning-third')
INDEPENDENT_PLANNING = 'planning-independent'
REDESIGN_PLANNING = 'planning-redesign'
REDESIGN_LANES = (REDESIGN_PLANNING,'planning-redesign-alt')
LOCAL_ADVICE_POLL = 25
LEARNING_LANE = 'case-learning'
LOCAL_ADVICE_ROWS = """SELECT advice.* FROM jobs advice JOIN jobs production
    ON production.id=json_extract(advice.inputs,'$.production')
    WHERE advice.kind='film-local-advice' AND advice.state IN ('queued','running')
      AND production.state='blocked' AND json_extract(production.result,'$.local_advice_pending')=advice.id
    ORDER BY advice.state='running' DESC, advice.rowid"""


class LocalAdviceCapacityLost(RuntimeError):
    def __init__(self, evidence):
        super().__init__('本地模型接单时显卡已被占用。')
        self.evidence = evidence
CONTINUATION_STEPS = {'continue-edit':'decide', 'prepare-edit':'prepare', 'verify-edit':'verify'}
LANES.update({'continue-edit':'picture', 'prepare-edit':'cpu', 'verify-edit':'picture', 'route-rejection':'picture'})
COMFY_HTTP = build_opener(ProxyHandler({}))
DB_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, project TEXT NOT NULL, kind TEXT NOT NULL, lane TEXT NOT NULL,
    inputs TEXT NOT NULL, dependencies TEXT NOT NULL,
    state TEXT NOT NULL, result TEXT, error TEXT, updated_at TEXT NOT NULL, assigned_gpu INTEGER
);
CREATE TABLE IF NOT EXISTS story_transport_retry (
    job_id TEXT PRIMARY KEY REFERENCES jobs(id),
    count INTEGER NOT NULL, retry_at REAL NOT NULL, trace_id TEXT
);
CREATE TABLE IF NOT EXISTS project_poll (
    job_id TEXT PRIMARY KEY REFERENCES jobs(id),
    retry_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS render_resume (
    job_id TEXT PRIMARY KEY REFERENCES jobs(id),
    count INTEGER NOT NULL, retry_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS cases (
    job_id TEXT PRIMARY KEY REFERENCES jobs(id), project TEXT NOT NULL,
    observed TEXT NOT NULL, decision TEXT NOT NULL, evidence TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS case_failure_modes (
    job_id TEXT NOT NULL REFERENCES cases(job_id), mode TEXT NOT NULL,
    PRIMARY KEY(job_id, mode)
);
CREATE INDEX IF NOT EXISTS cases_by_failure_mode ON case_failure_modes(mode, job_id);
CREATE TABLE IF NOT EXISTS film_case_learning (
    job_id TEXT PRIMARY KEY REFERENCES jobs(id),
    scan TEXT NOT NULL, method TEXT, outcome TEXT, source_sha256 TEXT, evidence TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS film_lessons_by_method ON film_case_learning(method, outcome)
    WHERE scan='collected';
"""


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def json_text(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def connection():
    db = sqlite3.connect(ROOT / 'queue.sqlite3', timeout=30)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('PRAGMA foreign_keys=ON')
    db.executescript(DB_SCHEMA + film_continuity_skill.SCHEMA)
    with db:
        db.execute('BEGIN IMMEDIATE')
        columns = {row['name'] for row in db.execute('PRAGMA table_info(jobs)')}
        if 'assigned_gpu' not in columns:
            db.execute('ALTER TABLE jobs ADD COLUMN assigned_gpu INTEGER')
            db.execute("UPDATE jobs SET lane='video' WHERE kind='render' AND lane='video-alt' AND state='queued'")
        # A running legacy text job keeps its worker and checkpoint until it exits.
        db.execute("UPDATE jobs SET lane=? WHERE kind='story-plan' AND lane='text' AND state='queued'",
                   (LANES['story-plan'],))
        db.execute("UPDATE jobs SET lane=? WHERE kind='repair-plan' AND lane='text' AND state='queued'",
                   (LANES['repair-plan'],))
        db.execute("""UPDATE jobs SET lane=? WHERE kind='story-plan' AND state='queued'
                    AND json_array_length(inputs,'$.gateway_redesign_parts')>0 AND lane NOT IN (?,?)""",
                   (REDESIGN_PLANNING,*REDESIGN_LANES))
        db.execute("""UPDATE jobs SET lane='cpu' WHERE kind='film-reference' AND lane='assets'
                       AND state='queued' AND json_type(inputs,'$.reference_recovery.image')='object'""")
        db.execute('''CREATE UNIQUE INDEX IF NOT EXISTS active_job_per_gpu ON jobs(assigned_gpu)
                      WHERE lane='video' AND state='running' AND assigned_gpu IS NOT NULL''')
    return db


def state_fields(row):
    return {key: json.loads(row[key]) if row[key] and key in {'dependencies', 'result'} else row[key]
            for key in ('id', 'project', 'kind', 'lane', 'state', 'dependencies', 'result', 'error', 'updated_at', 'assigned_gpu')}


def planning_lane(db, project):
    lanes=(*PLANNING_LANES,INDEPENDENT_PLANNING)
    placeholders = ','.join('?' for _ in lanes)
    active = db.execute(f"""SELECT project,lane,count(*) AS load FROM jobs
        WHERE kind='story-plan' AND lane IN ({placeholders}) AND state IN ('queued','running')
        GROUP BY project,lane""", lanes).fetchall()
    if not all(any(row['lane']==lane for row in active) for lane in PLANNING_LANES) and not any(
            row['project']==project and row['lane']==INDEPENDENT_PLANNING for row in active):
        lanes=PLANNING_LANES
    return min(lanes, key=lambda lane: (
        not any(row['project']==project and row['lane']==lane for row in active),
        sum(row['load'] for row in active if row['lane']==lane)))


def wake_local_advice(db):
    """A terminal side job wakes only the production version that requested it."""
    with db:
        db.execute("""UPDATE jobs AS production SET state='queued',error=NULL,updated_at=?
            WHERE production.kind='film-project' AND production.state='blocked' AND EXISTS (
                SELECT 1 FROM jobs advice
                WHERE advice.id=json_extract(production.result,'$.local_advice_pending')
                  AND advice.kind='film-local-advice' AND advice.project=production.project
                  AND json_extract(advice.inputs,'$.production')=production.id
                  AND advice.state IN ('completed','failed','withdrawn'))""", (timestamp(),))
        db.execute("""UPDATE jobs AS advice SET state='withdrawn',updated_at=?
            WHERE advice.kind='film-local-advice' AND advice.state='queued' AND EXISTS (
                SELECT 1 FROM jobs production WHERE production.id=json_extract(advice.inputs,'$.production')
                AND (production.state IN ('completed','failed','withdrawn')
                     OR (production.state='blocked'
                         AND json_extract(production.result,'$.local_advice_pending') IS NOT advice.id)))""",
                   (timestamp(),))


def local_advice_ready(db):
    from film_local_model_mcp import status

    wake_local_advice(db)
    return db.execute(LOCAL_ADVICE_ROWS).fetchone() is not None and status(ROOT).get('status') == 'available'


def check_planning_scope(db, project, inputs):
    artifact_names={'outline_recovery_from':'scene-planning.json',
                    'planning_previous_failure':'failure.json'}
    for key,name in artifact_names.items():
        if key not in inputs:
            continue
        path=personal_file(inputs[key])
        if path.name!=name or path.parent.parent!=ROOT/'artifacts'/project:
            raise ValueError('台本断点和退件只能来自当前项目。')
        origin=db.execute('SELECT inputs FROM jobs WHERE id=? AND project=? AND kind=?',
                          (path.parent.name,project,'story-plan')).fetchone()
        prior=json.loads(origin['inputs']) if origin is not None else None
        if prior is None or personal_file(prior['source'])!=personal_file(inputs['source']):
            raise ValueError('台本断点或退件与当前原著来源不同。')
        if prior.get('options',{}).get('visual_direction','')!=inputs.get('options',{}).get('visual_direction',''):
            raise ValueError('台本断点或退件的全片画风与当前任务不同。')


def submit(db, spec, *, own_transaction=True):
    project, kind, inputs = spec['project'], spec['kind'], spec['inputs']
    if not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,62}', project):
        raise ValueError('项目标识格式无效。')
    if kind not in LANES or not isinstance(inputs, dict):
        raise ValueError('任务类型或输入无效。')
    if kind == 'story-plan':
        if inputs.get('gateway_redesign_parts'):
            allowed_lanes = REDESIGN_LANES
            load=dict(db.execute("SELECT lane,count(*) FROM jobs WHERE state IN ('queued','running')"
                                 " AND lane IN (?,?) GROUP BY lane",REDESIGN_LANES))
            lane = spec.get('lane') or min(REDESIGN_LANES,key=lambda item:load.get(item,0))
        elif inputs.get('independent_screenplays'):
            allowed_lanes = (INDEPENDENT_PLANNING,)
            lane = spec.get('lane',INDEPENDENT_PLANNING)
        else:
            allowed_lanes = (*PLANNING_LANES,INDEPENDENT_PLANNING)
            lane = spec['lane'] if 'lane' in spec else planning_lane(db, project)
    else:
        default_lane = ('cpu' if kind == 'film-reference' and inputs.get('reference_recovery',{}).get('image')
                        else LANES[kind])
        lane = spec.get('lane', default_lane)
        allowed_lanes = (default_lane,)
    if kind == 'render' and lane == 'video-alt':
        lane = VIDEO_LANE
    if lane not in allowed_lanes:
        raise ValueError('任务须使用其对应队列。H3 镜头统一提交至视频队列。')
    dependencies = spec.get('dependencies', [])
    if not isinstance(dependencies, list) or not all(isinstance(item, str) for item in dependencies):
        raise ValueError('依赖须提供队列任务 ID。')
    dependencies = sorted(set(dependencies))
    if kind == 'film-coverage-edit':
        from film_coverage_edit import scope
        scope(sys.modules[__name__],db,project,inputs)
    if kind == 'film-project':
        from film_project import bind
        inputs = bind(sys.modules[__name__], db, project, inputs)
    if kind=='film-tool-build':
        required={'failure','verification'}
        if set(inputs)-required-{'previous','contract'} or not required<=set(inputs) or inputs['failure']==inputs['verification']:
            raise ValueError('请登记两个互相独立的实际失败回执。')
        from film_self_tools import CONTRACT,CONTRACTS,read_sample
        contract=inputs.get('contract',CONTRACT)
        if not isinstance(contract,str) or contract not in CONTRACTS:
            raise ValueError('工具构建须绑定有独立验证器的任务合同。')
        for key in required:
            read_sample(sys.modules[__name__],db,project,inputs[key],contract)
        if previous:=inputs.get('previous'):
            row=db.execute('SELECT kind,state,inputs FROM jobs WHERE project=? AND id=?',(project,previous)).fetchone()
            if (row is None or tuple(row)[:2]!=('film-tool-build','failed')
                    or json.loads(row['inputs']).get('contract',CONTRACT)!=contract
                    or any(json.loads(row['inputs'])[key]!=inputs[key] for key in required)):
                raise ValueError('工具复修须绑定本任务同一批回归样本。')
    if kind=='film-shot-reframe':
        from film_project import bind_shot_reframe
        inputs=bind_shot_reframe(sys.modules[__name__],db,project,inputs)
    if kind=='film-debug':
        target=db.execute('SELECT * FROM jobs WHERE id=? AND project=?',(inputs.get('failed'),project)).fetchone()
        if (target is None or target['state'] not in {'failed','blocked'} or 'history' not in inputs
                or not isinstance(inputs['history'],list)):
            raise ValueError('应先登记同项目实际遇到的故障和修订历史。')
        if advice_id:=inputs.get('local_advice'):
            advice=db.execute('SELECT * FROM jobs WHERE id=? AND project=?',(advice_id,project)).fetchone()
            if (advice is None or advice['kind']!='film-local-advice' or advice['state']!='completed'
                    or json.loads(advice['inputs'])['failed']!=target['id']
                    or json.loads(advice['result']).get('status')!='completed'):
                raise ValueError('本地建议必须绑定同一故障的实际回执。')
    if kind == 'film-art-transition':
        from film_art_transition import bind as bind_art_transition
        inputs,required=bind_art_transition(sys.modules[__name__],db,project,inputs)
        dependencies=sorted(set(dependencies)|set(required))
    if kind == 'film-prop-reframe':
        from film_prop_insert import bind_reframe
        inputs,required=bind_reframe(sys.modules[__name__],db,project,inputs)
        dependencies=sorted(set(dependencies)|set(required))
    if kind == 'film-prop-insert':
        from film_prop_insert import submit_inputs as bind_prop_insert
        inputs,required=bind_prop_insert(sys.modules[__name__],db,project,inputs)
        dependencies=sorted(set(dependencies)|set(required))
    if kind == 'protected-effect':
        from film_effect_scope import bind_overlay
        inputs=bind_overlay(sys.modules[__name__],inputs)
    if kind == 'film-sound-conform':
        from film_sound_conform import bind
        inputs=bind(db,project,inputs)
    if kind == 'dialogue-equivalence':
        from film_dialogue_equivalence import bind
        dependencies=sorted(set(dependencies)|set(bind(db,project,inputs)))
    if kind == 'dialogue-local-repair':
        from film_dialogue_local_repair import bind
        dependencies=sorted(set(dependencies)|set(bind(sys.modules[__name__],db,project,inputs)))
    if kind == 'film-captions':
        from film_captions import bind
        inputs=bind(db,project,inputs)
    if kind == 'film-delivery-cut':
        from film_delivery_cut import bind
        inputs=bind(db,project,inputs)
    if kind == 'film-local-advice':
        from film_project import job
        if inputs.keys() != {'diagnostic','failed','production'}:
            raise ValueError('本地制作建议需要原退件、调查和影片任务。')
        production, failed, diagnostic=(job(db,inputs[key]) for key in ('production','failed','diagnostic'))
        if (any(row['project']!=project for row in (production,failed,diagnostic))
                or production['kind']!='film-project' or failed['kind']!='story-plan'
                or failed['state']!='blocked' or diagnostic['kind']!='film-debug'
                or diagnostic['state']!='completed' or json.loads(diagnostic['inputs'])['failed']!=failed['id']):
            raise ValueError('本地制作建议须绑定同项目的已完成调查和实际台本退件。')
    if kind == 'route-rejection':
        from film_rejection import bound_inputs
        inputs, required = bound_inputs(sys.modules[__name__], db, project, inputs)
        dependencies = sorted(set(dependencies) | set(required))
    if kind in CONTINUATION_STEPS:
        from film_continuation import queue_inputs
        inputs, required_dependencies = queue_inputs(sys.modules[__name__], db, project, kind, inputs)
        dependencies = sorted(set(dependencies) | set(required_dependencies))
    if kind == 'review-event':
        from film_event_review import bind
        inputs = bind(sys.modules[__name__], inputs)
    if kind == 'film-look-review':
        from film_project import production_bible
        if set(inputs)!={'render_id','profile_sha256'}:
            raise ValueError('首镜画风检查须绑定本项目的实拍和参考规格。')
        production=production_bible(sys.modules[__name__],project,{'visual_medium':''})
        render=db.execute('SELECT project,kind FROM jobs WHERE id=?',(inputs['render_id'],)).fetchone()
        if (not render or tuple(render)!=(project,'render')
                or inputs['profile_sha256']!=production.get('profile_sha256')):
            raise ValueError('首镜画风检查须绑定本项目的实拍和参考规格。')
        dependencies=sorted(set(dependencies)|{inputs['render_id']})
    if kind == 'film-look-redesign':
        from film_style_review import redesign_dependencies
        required = redesign_dependencies(sys.modules[__name__], db, project, inputs)
        dependencies = sorted(set(dependencies) | set(required))
    if kind == 'review-shot':
        if (not {'render_id','question'} <= inputs.keys()
                or inputs.keys() - {'render_id','question','comparison_evidence'}
                or not isinstance(inputs['question'],str) or not 0 < len(inputs['question']) <= 300):
            raise ValueError('画面审查须提供一条可观察问题和一个渲染任务。')
        render_row = db.execute("SELECT project,kind FROM jobs WHERE id=?", (inputs['render_id'],)).fetchone()
        if render_row is None or tuple(render_row) != (project, 'render'):
            raise ValueError('只能审同一个项目的已登记渲染任务。')
        dependencies = sorted(set(dependencies) | {inputs['render_id']})
        if evidence := inputs.get('comparison_evidence'):
            path = personal_file(evidence)
            inputs = {**inputs,'comparison_sha256':fingerprint(path)}
    if kind == 'review-av':
        from film_av_review import validation
        inputs=validation(sys.modules[__name__],inputs)
    if kind in {'timeline-patch','verify-timeline-patch'}:
        from film_timeline_patch import bind
        inputs, required=bind(sys.modules[__name__],db,project,kind,inputs)
        dependencies=sorted(set(dependencies)|set(required))
    if kind=='film-director-captions':
        from film_director_notes import KINDS
        if set(inputs)!={'source_job','media_sha256'} or not re.fullmatch(r'[a-f0-9]{64}',inputs['media_sha256']):
            raise ValueError('导演字幕须绑定试剪任务和成品指纹。')
        note_source=db.execute('SELECT project,kind FROM jobs WHERE id=?',(inputs['source_job'],)).fetchone()
        if note_source is None or note_source['project']!=project or note_source['kind'] not in KINDS:
            raise ValueError('导演字幕必须和试剪属于同一作品。')
        dependencies=sorted(set(dependencies)|{inputs['source_job']})
    if kind == 'direct-creative-tool':
        from film_creative_tools import bind as bind_creative_tool
        inputs, required=bind_creative_tool(sys.modules[__name__],db,project,inputs)
        dependencies=sorted(set(dependencies)|set(required))
    if kind in {'media-tool-build','media-tool-apply'}:
        from film_media_tools import binder
        dependencies=sorted(set(dependencies)|set(binder(db,project,kind,inputs)))
    if kind == 'editorial-asset':
        from film_timeline_patch import asset_inputs
        inputs,required=asset_inputs(sys.modules[__name__],db,project,inputs)
        dependencies=sorted(set(dependencies)|set(required))
    if kind in {'revise-registered-join','same-plate-join'}:
        from film_direct_cut import revision_inputs
        dependencies = sorted(set(dependencies) | set(revision_inputs(db,project,kind,inputs)))
    if kind == 'review-registered-join':
        from film_direct_cut import review_inputs
        dependencies = sorted(set(dependencies) | set(review_inputs(db,project,inputs)))
    if kind in {'direct-cut','registered-join'}:
        from film_direct_cut import bind
        inputs=bind(sys.modules[__name__],db,project,kind,inputs)
    if kind in {'timeline-context', 'continuous-cut'}:
        required={'cut_frame','before_frames','after_frames'} if kind=='continuous-cut' else set()
        permitted={'edition_id','cut_frame',*required}
        if set(inputs)-permitted or not required<=set(inputs):
            raise ValueError('请选择时间线或指定一个切点及前后帧范围。')
        edition, indexed = load_timeline(project,inputs.get('edition_id')) if inputs.get('edition_id') else load_timeline(project)
        inputs = {**inputs, 'edition_sha256': edition['sha256'], 'index_sha256': indexed['index_sha256'],
                  'material_inventory': sha256(json_text(timeline_sources(db, project, indexed)).encode()).hexdigest()}
    if kind == 'adapt-edge':
        if set(inputs) != {'held_review','options','contract'}:
            raise ValueError('剧情改编须绑定实际失败接点、可复用镜头和不可改动的叙事事实。')
        if (not isinstance(inputs['contract'],str) or not 0<len(inputs['contract'].strip())<=700
                or not isinstance(inputs['options'],list) or not 1<=len(inputs['options'])<=2
                or any(not isinstance(i,str) for i in inputs['options']) or len(set(inputs['options'])) != len(inputs['options'])):
            raise ValueError('剧情改编素材或叙事事实无效。')
        edition, timeline = load_timeline(project)
        for identifier, expected in [(inputs['held_review'],'repair-edge'),
                                      *((i,'render') for i in inputs['options'])]:
            evidence = db.execute('SELECT project,kind,state FROM jobs WHERE id=?',(identifier,)).fetchone()
            if evidence is None or tuple(evidence)!=(project,expected,'completed'):
                raise ValueError('剧情改编只能使用本项目可核对的现有素材。')
        dependencies = sorted(set(dependencies) | {inputs['held_review'], *inputs['options']})
        inputs = {**inputs,'edition_sha256':edition['sha256'],'timeline_index_sha256':timeline['index_sha256'],
                  'adaptation_policy':'story-bridge/v3'}
    if kind == 'repair-edge':
        required = {'right_render', 'reference_render', 'requirements'}
        if (not required <= set(inputs) or set(inputs) - (required | {'autonomous','pickup_for','continuous_review','refine_from'})
                or any(key in inputs and type(inputs[key]) is not bool for key in ('autonomous','continuous_review'))):
            raise ValueError('接点返修须绑定右镜、已入剪参考镜和叙事约束。')
        if (not isinstance(inputs['requirements'], str) or not 0 < len(inputs['requirements'].strip()) <= 600
                or inputs['right_render'] == inputs['reference_render']):
            raise ValueError('接点返修缺少可核对的前史或叙事约束。')
        current = edit_state_path(project)
        if not current.is_file():
            raise ValueError('当前工作剪尚未登记。')
        inputs = {**inputs, 'left_edit_sha256': json.loads(current.read_text())['sha256'],
                  'review_policy': 'edge-repair/v3.4'}
        if 'refine_from' in inputs:
            previous = db.execute("SELECT project,kind,state FROM jobs WHERE id=?", (inputs['refine_from'],)).fetchone()
            if (previous is None or tuple(previous) != (project,'repair-edge','completed')
                    or inputs.get('continuous_review') is not True or inputs.get('autonomous')):
                raise ValueError('只能用已审计的连续接点候选做一次定点复修。')
        if inputs.get('continuous_review'):
            _, timeline = load_timeline(project)
            inputs['timeline_index_sha256'] = timeline['index_sha256']
        for identifier in (inputs['right_render'], inputs['reference_render']):
            render_row = db.execute('SELECT project,kind FROM jobs WHERE id=?', (identifier,)).fetchone()
            if render_row is None or tuple(render_row) != (project, 'render'):
                raise ValueError('接点证据须来自同项目已登记的实际渲染。')
        dependencies = sorted(set(dependencies) | {inputs['right_render'], inputs['reference_render']})
    if kind == 'expert-shot-review':
        inputs = expert_inputs(db, project, inputs)
        dependencies = [inputs['render_id'], inputs['luna_review_id']]
    if kind == 'story-plan':
        check_planning_scope(db, project, inputs)
    if kind=='render':
        from film_identity_lock import bind as bind_identity
        inputs=bind_identity(sys.modules[__name__],project,inputs)
    if kind in {'render', 'story-plan', 'publish-screening'}:
        versions = source_versions(kind, inputs)
        if kind == 'render':
            validate_render_sources(inputs, versions)
        inputs = {**inputs, 'source_versions': versions}
    payload = json_text([project, kind, inputs, dependencies])
    identifier = sha256(payload.encode()).hexdigest()[:24]
    with db if own_transaction else nullcontext():
        if kind == 'expert-shot-review' and own_transaction:
            db.execute('BEGIN IMMEDIATE')
        for dep in dependencies:
            row = db.execute('SELECT project FROM jobs WHERE id=?', (dep,)).fetchone()
            if row is None or row['project'] != project:
                raise ValueError('任务依赖必须已经以同一项目提交。')
        if kind == 'expert-shot-review':
            previous = db.execute('''SELECT id FROM jobs WHERE project=? AND kind=? AND
                                      json_extract(inputs,'$.source_sha256')=? AND json_extract(inputs,'$.question')=?''',
                                  (project, kind, inputs['source_sha256'], inputs['question'])).fetchone()
            if previous:
                return previous['id']
        db.execute("""INSERT OR IGNORE INTO jobs
                      (id,project,kind,lane,inputs,dependencies,state,updated_at)
                      VALUES (?,?,?,?,?,?,'queued',?)""",
                   (identifier, project, kind, lane, json_text(inputs), json_text(dependencies), timestamp()))
    return identifier


def claim(db, lane, gpu=None, *, accept_queued=True):
    """Take a job atomically and resume an interrupted render on its original GPU."""
    if (lane == VIDEO_LANE and gpu not in H3_SLOTS) or (lane != VIDEO_LANE and gpu is not None):
        raise ValueError('视频 worker 须绑定已获授权的 H3 显卡。')
    with db:
        db.execute('BEGIN IMMEDIATE')
        if lane == VIDEO_LANE:
            focus = ROOT/'video-focus.json'
            order = json.loads(focus.read_text())['productions'] if focus.is_file() else []
            rows = db.execute("""SELECT jobs.* FROM jobs
                                 LEFT JOIN json_each(?) priority ON instr(
                                     json_extract(jobs.inputs,'$.shot_contract'), '/' || priority.value || '/')>0
                                 WHERE lane=? AND ((state='running' AND assigned_gpu=?) OR
                                     (state='queued' AND assigned_gpu IS NULL AND ?))
                                 ORDER BY state='running' DESC, priority.key IS NULL, priority.key, jobs.rowid""",
                              (json_text(order), lane, gpu, accept_queued)).fetchall()
            if rows and rows[0]['state'] == 'running':
                resume = db.execute('SELECT retry_at FROM render_resume WHERE job_id=?',
                                    (rows[0]['id'],)).fetchone()
                if resume and resume['retry_at'] > time.time():
                    return None
                rows = rows[:1]
        elif lane == 'local-advice':
            rows = db.execute(LOCAL_ADVICE_ROWS).fetchall() if accept_queued else []
        else:
            rows = db.execute("""SELECT jobs.* FROM jobs
                                 LEFT JOIN story_transport_retry retry ON retry.job_id=jobs.id
                                 LEFT JOIN project_poll poll ON poll.job_id=jobs.id
                                 WHERE lane=? AND state IN ('running','queued')
                                 AND (state='running' OR (coalesce(retry.retry_at,0)<=? AND coalesce(poll.retry_at,0)<=?))
                                 ORDER BY state='running' DESC, jobs.rowid""", (lane, time.time(), time.time())).fetchall()
        if not rows and lane in REDESIGN_LANES:
            rows=db.execute("""
                SELECT candidate.* FROM jobs AS candidate
                JOIN jobs AS current ON current.lane=candidate.lane AND current.state='running'
                LEFT JOIN story_transport_retry retry ON retry.job_id=candidate.id
                LEFT JOIN project_poll poll ON poll.job_id=candidate.id
                WHERE candidate.kind='story-plan' AND candidate.state='queued'
                  AND candidate.lane IN (?,?) AND candidate.project<>current.project
                  AND coalesce(retry.retry_at,0)<=? AND coalesce(poll.retry_at,0)<=?
                ORDER BY candidate.rowid
                """,(*REDESIGN_LANES,time.time(),time.time())).fetchall()
        if not rows and lane in (*PLANNING_LANES, INDEPENDENT_PLANNING):
            # Separate edits of a book have distinct checkpoints and prompt-cache scopes.
            # An idle worker can adopt the other format while preserving the job identity.
            rows=db.execute("""
                SELECT candidate.* FROM jobs AS candidate
                JOIN jobs AS incumbent ON incumbent.lane=candidate.lane
                  AND incumbent.kind='story-plan' AND incumbent.state='running'
                LEFT JOIN story_transport_retry retry ON retry.job_id=candidate.id
                LEFT JOIN project_poll poll ON poll.job_id=candidate.id
                WHERE candidate.kind='story-plan' AND candidate.state='queued'
                  AND candidate.lane IN (?, ?, ?)
                  AND candidate.project=incumbent.project
                  AND json_extract(candidate.inputs,'$.format') IN ('story','feature','trailer')
                  AND json_extract(incumbent.inputs,'$.format')<>json_extract(candidate.inputs,'$.format')
                  AND json_extract(candidate.inputs,'$.independent_screenplays') IS NULL
                  AND coalesce(retry.retry_at,0)<=? AND coalesce(poll.retry_at,0)<=?
                ORDER BY candidate.rowid
                """,(*PLANNING_LANES,time.time(),time.time())).fetchall()
        for row in rows:
            dependencies = json.loads(row['dependencies'])
            states = {dep: db.execute('SELECT state FROM jobs WHERE id=?', (dep,)).fetchone()[0]
                      for dep in dependencies}
            rejected = [dep for dep, state in states.items() if state in {'failed', 'blocked', 'withdrawn'}]
            if rejected:
                db.execute("UPDATE jobs SET state='blocked',error=?,updated_at=? WHERE id=?",
                           ('依赖未通过 ' + ', '.join(rejected), timestamp(), row['id']))
            elif all(state == 'completed' for state in states.values()):
                if row['state'] != 'running':
                    db.execute("UPDATE jobs SET state='running',lane=?,assigned_gpu=?,updated_at=? WHERE id=?",
                               (lane, gpu, timestamp(), row['id']))
                return db.execute('SELECT * FROM jobs WHERE id=?', (row['id'],)).fetchone()
    return None


def h3_queue_state(gpu):
    port = H3_SLOTS[gpu]
    try:
        with COMFY_HTTP.open(f'http://127.0.0.1:{port}/queue', timeout=3) as response:
            data = json.load(response)
    except (OSError, URLError, ValueError):
        return 'offline'
    keys = ('queue_running', 'queue_pending')
    if not isinstance(data, dict) or not all(isinstance(data.get(key), list) for key in keys):
        return 'offline'
    return 'busy' if any(data[key] for key in keys) else 'idle'


def personal_file(path):
    source = (WORKSPACE / path).resolve(strict=True)
    if not source.is_relative_to(WORKSPACE) or not source.is_file():
        raise ValueError('输入须位于 DSW 个人工作区。')
    return source


def prompt_argument(inputs):
    present = [key for key in ('prompt', 'shot_contract') if key in inputs]
    if len(present) != 1:
        raise ValueError('H3 任务须明确提供一份渲染提示或结构化拍摄规格。')
    return present[0]


def reference_source(reference):
    if isinstance(reference, str):
        return reference
    if isinstance(reference, dict) and isinstance(reference.get('source'), str):
        return reference['source']
    raise ValueError('参考素材须提供工作区路径或派生参考规格。')


def source_versions(kind, inputs):
    if kind == 'story-plan':
        paths = [inputs['source']]
        paths.extend(inputs[key] for key in ('outline_recovery_from','planning_previous_failure') if key in inputs)
    elif kind == 'publish-screening':
        paths = [inputs['edition']]
    else:
        paths = [inputs[prompt_argument(inputs)], *(reference_source(ref) for ref in inputs['references']),
                 *inputs.get('voices', [])]
        paths.extend(inputs[key] for key in ('motion', 'direction') if key in inputs)
    return {path: fingerprint(personal_file(path)) for path in paths}


def validate_render_sources(inputs, versions):
    references = inputs['references']
    for item in references:
        if not isinstance(item, dict):
            continue
        digest = versions[reference_source(item)]
        if item.get('sha256') != digest:
            raise ValueError('派生参考的原片指纹与当前文件不一致。')
        if 'frame' in item:
            frame = item['frame']
            if type(frame) is not int or frame < 0:
                raise ValueError('派生参考需要有效的视频源帧号。')
            require_clean_source_window(ROOT, digest, frame, frame + 1)
    seen = set()
    for entry in inputs.get('reference_lineage', []):
        if not isinstance(entry, dict):
            raise ValueError('参考图来源记录无效。')
        index = entry.get('picture')
        digest = entry.get('source_sha256')
        if (type(index) is not int or not 1 <= index <= len(references) or index in seen
                or not isinstance(references[index - 1], str)
                or versions[references[index - 1]] != entry.get('plate_sha256')
                or not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest)):
            raise ValueError('参考图来源记录与实际上传文件不一致。')
        seen.add(index)
        if 'frame' in entry:
            frame = entry['frame']
            if type(frame) is not int or frame < 0:
                raise ValueError('参考图记录需要有效的视频源帧号。')
            require_clean_source_window(ROOT, digest, frame, frame + 1)
    if motion := inputs.get('motion'):
        require_time_window(ROOT, versions[motion], None, lambda: probe(personal_file(motion))['streams'])


def render_reference(item, out):
    if not isinstance(item, dict):
        return personal_file(item)
    contents, receipt = derive_plate({**item, 'source': str(personal_file(reference_source(item)))},
                                     review_archive=ROOT)
    target = out / (receipt['plate_sha256'] + '.png')
    if not target.is_file():
        temporary = target.with_suffix('.part')
        temporary.write_bytes(contents)
        temporary.replace(target)
    if fingerprint(target) != receipt['plate_sha256']:
        raise ValueError('派生参考成品与确认的指纹不一致。')
    return target


def runtime(lane='video', gpu=None):
    os.environ['PATH'] = str(WORKSPACE / 'morpho-h3' / 'cpu-edit' / 'bin') + ':' + os.environ['PATH']
    os.environ['MORPHO_LOCAL_STORY_GATEWAY'] = '1'
    os.environ['MORPHO_STORY_RUNTIME'] = 'dsw-local'
    os.environ['ARSENAL_URL'] = 'http://38.98.112.91:8888/comprehensive/search'
    if gpu is not None:
        os.environ['MORPHO_H3_SSH_PORT'] = str(H3_SLOTS[gpu])
        os.environ.pop('MORPHO_H3_SSH_HOST', None)


def configure_text():
    from local_story_gateway import dsw_local
    if dsw_local():
        return
    secrets = WORKSPACE / '.cli-persist' / 'config' / 'nest-labyrinth' / 'litellm.env'
    metadata = secrets.stat()
    if metadata.st_uid != os.getuid() or metadata.st_mode & 0o077:
        raise PermissionError('DSW 的文本凭据须归个人账号所有且仅个人可读。')
    key = dotenv_values(secrets).get('LITELLM_API_KEY')
    if not key:
        raise ValueError('DSW 缺少 Luna 离线网关凭据。')
    os.environ['LITELLM_API_KEY'] = key


def research(inputs, out):
    from web_research import run_live_web_research

    queries = inputs['queries']
    if (not isinstance(queries, list) or not 1 <= len(queries) <= 4
            or not all(isinstance(q, str) and q.strip() for q in queries)):
        raise ValueError('需显式提供一至四条公开检索词。')
    result = run_live_web_research([{'id': str(i), 'query': q} for i, q in enumerate(queries)],
                                   max_results_per_query=6)
    if result['provider'] != 'company_arsenal':
        raise RuntimeError('公司检索失败 ' + result.get('error', '没有收到有效响应'))
    destination = out / 'research.json'
    write_receipt(destination, result)
    return {'provider': result['provider'], 'records': sum(len(q['results']) for q in result['results']),
            'artifact': str(destination)}


# A case can inform another work only when its observed failure is explicitly shared.
FAILURE_MODES = frozenset({
    'prop-custody', 'lost-action-phase', 'repeated-action-phase', 'body-scale',
    'spatial-axis', 'identity-drift', 'unmotivated-transformation', 'contact-timing',
    'unclear-speaker', 'speech-pacing', 'effect-obscures-action',
    'undersized-face-reference', 'ambient-effect-leakage', 'unmotivated-costume-change',
    'speech-window-truncation', 'duplicated-sound-source', 'unexpected-source-speech',
})


def failure_modes(inputs):
    modes = inputs.get('failure_modes', [])
    if not isinstance(modes, list) or any(not isinstance(mode, str) or mode not in FAILURE_MODES for mode in modes):
        raise ValueError('案例须使用已登记的具体失误类别。')
    return sorted(set(modes))


def relevant_cases(db, project, modes):
    local = db.execute('SELECT job_id,project,observed,decision FROM cases WHERE project=? ORDER BY rowid DESC LIMIT 6',
                       (project,)).fetchall()
    if not modes:
        return [dict(row) for row in local]
    placeholders = ','.join('?' for mode in modes)
    transferable = db.execute(f"""SELECT c.job_id,group_concat(f.mode) AS matches
        FROM cases c JOIN case_failure_modes f ON f.job_id=c.job_id
        WHERE c.project<>? AND f.mode IN ({placeholders}) GROUP BY c.job_id
        ORDER BY count(*) DESC,c.rowid DESC LIMIT 3""", (project, *modes)).fetchall()
    return [*(dict(row) for row in local),
            *({'job_id':row['job_id'],'failure_modes':sorted(row['matches'].split(','))} for row in transferable)]


def case_evidence_path(db,name):
    """Resolve an old queue locator from its immutable job ID after a project rename."""
    source=WORKSPACE/name
    try:
        return personal_file(source)
    except FileNotFoundError:
        relative=source.relative_to(ROOT/'artifacts') if source.is_relative_to(ROOT/'artifacts') else None
        if relative is None or len(relative.parts)!=3:
            raise
        _,identifier,filename=relative.parts
        if not re.fullmatch('[a-f0-9]{24}',identifier):
            raise
        row=db.execute('SELECT project,result FROM jobs WHERE id=? AND state=?',(identifier,'completed')).fetchone()
        if row is None or not row['result']:
            raise
        result=json.loads(row['result'])
        artifact=Path(result['artifact'])
        if artifact.parent!=ROOT/'artifacts'/row['project']/identifier or artifact.name!=filename:
            raise
        canonical=personal_file(artifact)
        if fingerprint(canonical)!=(result.get('artifact_sha256') or result.get('sha256')):
            raise ValueError('经验记录引用的资料与队列指纹不符。')
        return canonical


def record_case(db, row, inputs):
    observed, decision = (inputs[field].strip() for field in ('observed', 'decision'))
    media=[case_evidence_path(db,item) for item in inputs['evidence']]
    if not observed or not decision or not media:
        raise ValueError('经验记录需有实际观察、编辑决定和素材证据。')
    modes = failure_modes(inputs)
    evidence = [{'path': str(path), 'sha256': fingerprint(path)} for path in media]
    with db:
        db.execute('INSERT OR IGNORE INTO cases VALUES (?,?,?,?,?,?)',
                   (row['id'], row['project'], observed, decision, json_text(evidence), timestamp()))
        db.executemany('INSERT OR IGNORE INTO case_failure_modes VALUES (?,?)',
                       [(row['id'], mode) for mode in modes])
    return {'evidence': evidence, 'case_id': row['id'], 'failure_modes': modes}


def repair_plan(db, row, inputs, out):
    from film_case_learning import lessons
    from local_story_gateway import active_model, generate_json

    configure_text()
    observed = inputs['observed'].strip()
    if not observed:
        raise ValueError('须提供实际观察到的问题。')
    modes = failure_modes(inputs)
    history = relevant_cases(db, row['project'], modes)
    learned, examples = film_experience.case_guidance(history)
    condensed = lessons(db,row['project'],modes)
    local = [{key:item[key] for key in ('observed','decision')} for item in history if item.get('project')==row['project']]
    request = json_text({'当前影片': row['project'], '实际问题': observed, '必须保留': inputs['keep'],
                         '失误类别': modes, '本片编辑记录': local, '跨项目通用修法': learned,
                         '可迁移实拍案例': list(examples.values()), '近期制作归纳':condensed})
    redesign = inputs.get('route') == 'Redesign'
    with film_experience.applying("review", needs=inputs.get("experience_needs", []),
                                  conditions=inputs.get("experience_conditions", [])) as experience:
        if redesign:
            instruction = (
                '给出一条可执行的局部重设计，沿用必须保留的剧情事实。'
                '只输出 JSON {"action":"一句明确的画面或调度","verification":"一句验收所需的关键因果证据"}。'
                '每项用短句。按本次证据处理，只有明确的跨镜疑点才要求查切点，不追加全场或全片检查。'
                '只提出后续方案，不声称已渲染或审片。')
        else:
            instruction = ('从给定证据提出最低影响的定点返修。'
                '输出三个非空字符串 action、keep、verification。')
        result = generate_json(instruction + '\\n' + request, 4000)
    required = ('action','verification') if redesign else ('action','keep','verification')
    if not all(isinstance(result.get(field), str) and result[field].strip() and '\ufffd' not in result[field]
               for field in required):
        raise ValueError('导演模型没有返回可审核的完整返修方案。')
    if redesign:
        result = {**{k:result[k] for k in required}, 'keep':inputs['keep'],
                  'evidence_sha256':inputs.get('evidence_sha256')}
    destination = out / 'repair-plan.json'
    write_receipt(destination, result)
    return {'model':active_model(),'artifact':str(destination),'artifact_sha256':fingerprint(destination),
            'consulted_cases':[item['job_id'] for item in history],
            'shared_rule_ids':[item['id'] for item in learned],'shared_example_cases':list(examples),
            'learned_methods':[item['方法'] for item in condensed], 'experience_sha256':experience['sha256']}


def story_plan(inputs, out):
    from novel_adaptation import read_novel
    from novel_film import generate, planning_monitor

    configure_text()
    source = personal_file(inputs['source'])
    body, _ = read_novel(source.read_bytes(), source.name)
    previous = inputs.get('planning_previous_failure')
    monitor = {'repair':inputs.get('planning_repair'),'native_foley':inputs.get('native_foley',False),
               'tool_root':ROOT,'tools_applied':set(),'continued_shooting_hold':inputs.get('continued_shooting_hold'),
               'independent_screenplays':inputs.get('independent_screenplays'),
               'gateway_redesign_parts':inputs.get('gateway_redesign_parts'), 'project':out.parent.name}
    if previous:
        receipt = personal_file(previous)
        if receipt.parent.parent != out.parent:
            raise ValueError('台本退件只能来自当前电影项目。')
        monitor['previous_failure'] = json.loads(receipt.read_text())
    own_failure = out/'failure.json'
    if own_failure.is_file():
        saved = json.loads(own_failure.read_text())
        if saved.get('shot_text_rejection'):
            monitor['own_shot_text_failure'] = saved
    def progress(message, completed, total):
        monitor['step'] = {'message':message,'completed':completed,'total':total}
        write_receipt(out / 'progress.json', monitor['step'])
    source_sha256 = fingerprint(source)
    monitor['cache_scope']=sha256(json_text([str(source),source_sha256,inputs['format']]).encode()).hexdigest()

    checkpoint_path = out / 'scene-planning.json'
    origin = checkpoint_path
    if not origin.is_file() and inputs.get('outline_recovery_from'):
        origin = personal_file(inputs['outline_recovery_from'])
    cached = json.loads(origin.read_text(encoding='utf-8')) if origin.is_file() else None
    if cached and cached['source_sha256'] != source_sha256:
        raise ValueError('续跑分场与当前原著版本不一致。')

    def save_scene_planning(checkpoint):
        write_receipt(checkpoint_path, {**checkpoint, 'source_sha256': source_sha256})

    token = planning_monitor.set(monitor)
    try:
        with film_experience.applying('planning', needs=inputs.get('experience_needs', []),
                                      conditions=inputs.get('experience_conditions', [])) as experience:
            package = generate({}, body, inputs['title'], inputs['format'], inputs['options'], progress,
                               feature_editorial=inputs.get('feature_editorial'), story_selection=inputs.get('story_selection'),
                               on_scene_planning=save_scene_planning, known_output_limit=inputs.get('known_output_limit'),
                               cached_scene_planning=cached)
    except Exception as exc:
        evidence = {k:v for k,v in getattr(exc,'film_evidence',monitor).items() if k not in {'previous_failure','own_shot_text_failure','tool_root','tools_applied'}}
        if issue := getattr(exc, 'issue', None):
            evidence = {**evidence,'contract_issue':issue}
        write_receipt(out/'failure.json',{**evidence,'actual':str(exc),'error_type':type(exc).__name__,
            'trace':getattr(exc,'trace_id',None),'checkpoint':str(checkpoint_path) if checkpoint_path.exists() else None})
        raise
    finally:
        planning_monitor.reset(token)
    package['production_experience'] = {**experience,'agent_tools':sorted(monitor['tools_applied'])}
    if monitor.get('audio_adjustments'):
        write_receipt(out/'audio-adjustments.json',monitor['audio_adjustments'])
    destination = out / 'story-plan.json'
    write_receipt(destination, package)
    return {'artifact': str(destination), 'artifact_sha256': fingerprint(destination), 'source_sha256': source_sha256,
            'experience_sha256': experience['sha256']}


def probe(path):
    from film_job_debug import run_command
    from media_harness_shared.media_io import probe_json

    return probe_json(path, run=run_command)


def picture_crop(clip):
    if 'crop' not in clip:
        return ''
    width, height, x, y = clip['crop']
    if (any(type(value) is not int or value % 2 for value in (width, height, x, y))
            or not (0 <= x < x + width <= 1536 and 0 <= y < y + height <= 864)
            or width * 9 != height * 16):
        raise ValueError('剪辑裁切须为输出画幅内的偶数像素坐标及 16:9 窗口。')
    return f'crop={width}:{height}:{x}:{y},scale=1536:864:flags=lanczos,setsar=1'


def mix_assets(mix):
    music = [(personal_file(item['source']), item['start'], item['duration'], item['source_in'])
             for item in mix['music']]
    effects = [(personal_file(item['source']), item['start'], item['duration'], item['cue'])
               for item in mix['effects']]
    return music, effects


def assemble(inputs, out):
    from film_score import mix_score, voice_windows

    segments = inputs['segments']
    mix_plan = inputs.get('mix')
    if len(segments) < 2:
        raise ValueError('剪接至少需要两个经指定的镜头。')
    if any(clip.get('source_role','source')=='preview' for clip in segments):
        raise ValueError('审片预览仅供取证，剪辑须绑定原生产回片。')
    paths = [personal_file(clip['source']) for clip in segments]
    hashes = [fingerprint(path) for path in paths]
    if len(set(hashes)) != len(hashes):
        raise ValueError('同一素材重复使用。')
    if hashes != [clip['sha256'] for clip in segments]:
        raise ValueError('剪接素材与指定版本不一致。')
    voice = []
    for clip, digest, path in zip(segments, hashes, paths, strict=True):
        require_time_window(ROOT, digest, clip['cut'], lambda: probe(path)['streams'])
        if mix_plan is not None and type(clip.get('native_dialogue')) is not bool:
            raise ValueError('新版剪辑每镜须声明是否含画内实录对白。')
        cue = clip.get('voiceover')
        if mix_plan is not None and clip['native_dialogue'] != ('dialogue_receipt' in clip):
            raise ValueError('新版剪辑的同期对白须与该镜的原音证据对应。')
        if cue and (mix_plan is None or clip['native_dialogue']):
            raise ValueError('画外音需明确混音计划且不得与同期对白叠放。')
        voice.append((personal_file(cue['source']), cue['delay_ms'], 1) if cue else None)
        if 'dialogue_receipt' in clip:
            receipt = personal_file(clip['dialogue_receipt'])
            lines = json.loads(receipt.read_text())['lines']
            duration=float(probe(path)['format']['duration'])
            try:
                protect_native_dialogue(clip['cut'], digest, lines, source_duration=duration)
            except ValueError:
                from film_job_debug import record as debug_event
                debug_event('native-dialogue-cut-conflict',shot=clip.get('shot_id'),
                            cut=clip['cut'],container_seconds=duration,source_sha256=digest,
                            receipt=str(receipt),protected_windows=[
                                [line.get('start_seconds'),line.get('end_seconds')] for line in lines])
                raise
    if mix_plan is not None and any(voice):
        from film_voice_mix import narration_profiles

        narration_profiles(segments,paths,voice)
    destination = out / 'draft.mp4'
    durations = []
    with TemporaryDirectory(dir=out) as temporary:
        def encode_segment(index):
            source,clip=paths[index],segments[index]
            target=Path(temporary)/f'{index:04d}.mp4'
            preparation=prepare_segment(source,target,1536,864,clip['cut'],narration=voice[index],
                            picture_filter=picture_crop(clip),threads=2,normalize_clip=mix_plan is None,
                            narration_mix=clip.get('narration_mix'),
                            narration_bed=clip.get('narration_bed',{}).get('source'),working_audio=mix_plan is not None)
            info=probe(target)
            video=next(x for x in info['streams'] if x['codec_type']=='video')
            if mix_plan is not None:
                frames=int(video['nb_frames'])
                if frames!=round((clip['cut'][1]-clip['cut'][0])*24):
                    raise ValueError(f"{clip.get('shot_id',index)} 的实际准备帧数与剪辑区间不一致。")
                length=frames/24
            else:
                length=float(info['format']['duration'])
            return target,length,preparation

        with ThreadPoolExecutor(max_workers=min(4,len(segments))) as pool:
            prepared=list(pool.map(encode_segment,range(len(segments))))
        encoded,durations,preparations=map(list,zip(*prepared,strict=True))
        unmixed = Path(temporary) / 'original.mp4' if mix_plan is not None else destination
        concat_segments(encoded, unmixed, durations=durations)
        if mix_plan is not None:
            protected = voice_windows(
                [{'id': index, 'dialogue': '同期声' if clip['native_dialogue'] else ''}
                 for index, clip in enumerate(segments)],
                [(0., length) for length in durations], voice)
            music, effects = mix_assets(mix_plan)
            pending = Path(temporary) / 'mixed.mp4'
            mix_score(unmixed, pending, music, effects, speech_windows=protected, lossless=True)
            pending.replace(destination)
    at = 0.0
    segments_receipt = []
    for clip, duration, preparation in zip(segments, durations, preparations, strict=True):
        segments_receipt.append({**clip, 'timeline_in': at, 'timeline_out': at + duration,
                                 'preparation': preparation})
        at += duration
    timeline = out / 'timeline.json'
    record = {'media': str(destination), 'segments': segments_receipt}
    if mix_plan is not None:
        record.update(mix=mix_plan, speech_windows=protected)
    write_receipt(timeline, record)
    return {'artifact': str(destination), 'timeline': str(timeline), 'duration': at}


def openfilm(inputs, out):
    from openfilm_export import make_project

    timeline = personal_file(inputs['timeline'])
    if 'timeline_sha256' in inputs and fingerprint(timeline) != inputs['timeline_sha256']:
        raise ValueError('剪辑工程使用的时间线与已验收版本不同。')
    data = json.loads(timeline.read_text(encoding='utf-8'))
    media = personal_file(data['media'])
    segments = data['segments']
    choices = [(personal_file(clip['source']), tuple(clip['cut'])) for clip in segments]
    if [fingerprint(path) for path, _ in choices] != [clip['sha256'] for clip in segments]:
        raise ValueError('剪辑工程的原片与审看版本不一致。')
    for (path, cut), clip in zip(choices, segments, strict=True):
        require_time_window(ROOT, clip['sha256'], cut, lambda: probe(path)['streams'])
    shots = [{'id': f'shot-{index:03d}', **({'source_type': 'brand'} if clip.get('brand_role') else {})}
             for index, clip in enumerate(segments, 1)]
    package = {'film': {'source_title': inputs['title']}, 'bible': {}}
    archive = out / 'openfilm.zip'
    with TemporaryDirectory(dir=out) as temporary:
        work = Path(temporary)
        project, duration = make_project(
            package, shots, choices, media, work, picture_filters=[picture_crop(clip) for clip in segments],
            title_card=False, audio_tracks=(
                ([(personal_file(v['source']), v['delay_ms'], 1) if (v := clip.get('voiceover')) else None
                  for clip in segments], *mix_assets(data['mix']))
                if 'mix' in data else ([None] * len(choices), [], [])))
        write_receipt(project / 'editorial-choices.json', {
            'shots': [{'shot_id': shot['id'], 'intent': clip['intent'], 'source_sha256': clip['sha256'],
                       'crop': clip.get('crop')} for shot, clip in zip(shots, segments, strict=True)],
            'review_sha256': fingerprint(media),
        })
        if rows:=data.get('viewer_captions'):
            from film_captions import write_srt
            write_srt(rows,project/'captions.srt')
        built = Path(shutil.make_archive(str(work / 'edit'), 'zip', project))
        built.replace(archive)
    return {'artifact': str(archive), 'sha256': fingerprint(archive), 'duration': duration}


def cut_evidence(inputs, out):
    source = personal_file(inputs['source'])
    duration = float(probe(source)['format']['duration'])
    cuts = inputs['cuts']
    points = [float(item['at']) for item in cuts]
    if not points or sorted(set(points)) != points or not 0 < points[0] <= points[-1] < duration:
        raise ValueError('实剪切点须在片内且按时间排序。')
    limits = [0.0, *points, duration]
    items = []
    for index, (cut, at) in enumerate(zip(cuts, points), 1):
        path = out / f'cut-{index:03d}.mp4'
        before = extract_cut(source, at, at - limits[index - 1], limits[index + 1] - at, path)
        item = {**cut, 'file': str(path), 'cut_in_sample': before}
        if selection := cut.get('selection'):
            item['eligible_methods'] = editorial_candidates(selection['purpose'], selection['visible_evidence'])
        items.append(item)
    receipt = out / 'cut-evidence.json'
    write_receipt(receipt, {'source': str(source), 'sha256': fingerprint(source),
                           'state': 'pending_review', 'cuts': items})
    return {'artifact': str(receipt), 'clips': len(items), 'review': 'pending_review'}


def dialogue_evidence(inputs, out):
    from film_event_review import review_source
    from verify_dsw_film_dialogue import verify

    source=review_source(sys.modules[__name__],inputs['source'])
    if inputs.get('source_sha256') and fingerprint(source)!=inputs['source_sha256']:
        raise ValueError('转写输入不是已登记的成片版本。')
    results = [verify(source, cue['text'], cue['in'], cue['out'], None, on_dsw=True, approved_terms=cue.get('approved_terms', ()))
               for cue in inputs['lines']]
    if not results:
        raise ValueError('须提供存在的原声对白窗口。')
    receipt = out / 'dialogue-evidence.json'
    summary = {'transcripts_exact': all(line['exact'] for line in results),
               'spoken_words_match': all(line['word_match'] in
                                         {'exact','pronoun_homophone','approved_term_homophone','no_dialogue_detected'} for line in results),
               'picture_review': 'pending_review'}
    write_receipt(receipt, {'lines': results, **summary})
    return {'artifact': str(receipt), 'artifact_sha256': fingerprint(receipt), 'lines': len(results), **summary}


def render(inputs, out, continuity_plan=None):
    from film_identity_lock import verify as verify_identity
    from render_h3_pilot import main as render_pilot

    verify_identity(sys.modules[__name__],inputs)

    destination = out / 'shot.mp4'
    receipt = destination.with_suffix('.job.json')
    if not destination.exists():
        validate_render_sources(inputs, source_versions('render', inputs))
        kind = prompt_argument(inputs)
        flag = '--shot-contract' if kind == 'shot_contract' else '--prompt-file'
        arguments = [flag, str(personal_file(inputs[kind])),
                     '--duration', str(inputs['duration']), '--size', inputs['size']]
        if continuity_plan is not None and not receipt.is_file():
            plan_file = out/'continuity-preflight.json'
            write_receipt(plan_file, continuity_plan)
            arguments += ['--continuity-plan', str(plan_file)]
        for item in inputs['references']:
            arguments += ['--reference', str(render_reference(item, out))]
        for item in inputs.get('voices', []):
            arguments += ['--voice-reference', str(personal_file(item))]
        if 'motion' in inputs:
            arguments += ['--motion', str(personal_file(inputs['motion']))]
        if 'direction' in inputs:
            arguments += ['--direction-plan', str(personal_file(inputs['direction'])),
                          '--direction-shot', str(inputs['direction_shot'])]
        if inputs['quality'] == 'final':
            arguments += ['--final-quality']
        elif inputs['quality'] != 'preview':
            raise ValueError('H3 档位须指定 final 或 preview。')
        render_pilot([*arguments, str(destination)])
    streams = probe(destination)['streams']
    video = next(stream for stream in streams if stream['codec_type'] == 'video')
    if not any(stream['codec_type'] == 'audio' for stream in streams):
        raise ValueError('H3 产物未包含同期声轨道。')
    capture = json.loads(receipt.read_text())
    return {'artifact': str(destination), 'sha256': fingerprint(destination),
            'width': video['width'], 'height': video['height'], 'comfy_id':capture['id'],
            'review':'pending_review','continuity_skill':capture.get('continuity_skill'),
            **({'identity_lock':inputs['identity_lock']} if 'identity_lock' in inputs else {})}


def expert_inputs(db, project, inputs):
    if set(inputs) != {'luna_review_id', 'focus', 'impact'}:
        raise ValueError('Sol 复查须明确提供 Luna 回执、关键时间范围和交付影响。')
    if inputs['impact'] not in {'identity', 'plot_turn', 'critical_continuity'}:
        raise ValueError('仅影响身份、剧情转折或关键连续性的困难问题可升级。')
    prior = db.execute("SELECT result FROM jobs WHERE id=? AND project=? AND kind='review-shot' AND state='completed'",
                       (inputs['luna_review_id'], project)).fetchone()
    if prior is None:
        raise ValueError('缺少已完成的同项目 Luna 审查。')
    result = json.loads(prior['result'])
    if result['finding'] != 'uncertain':
        raise ValueError('只有证据仍不明确的 Luna 结论才可提交 Sol。')
    current = edit_state_path(project)
    if not current.is_file() or not any(
            item['source_sha256'] == result['sha256'] for item in json.loads(current.read_text())['inserts']):
        raise ValueError('Sol 复查只用于当前工作剪的关键镜头。')
    focus = inputs['focus']
    if (not isinstance(focus, list) or len(focus) != 2 or not all(type(t) in {int, float} for t in focus)
            or not 0 <= focus[0] < focus[1] <= 60 or not 0.25 <= focus[1] - focus[0] <= 2):
        raise ValueError('Sol 须明确指向包含额外可见证据的短时间范围。')
    receipt = json.loads(personal_file(result['artifact']).read_text())
    return {**inputs, 'render_id': result['render_id'], 'question': receipt['question'],
            'source_sha256': result['sha256']}


def review_shot(db, inputs, out):
    from local_story_gateway import MODEL, SOL_MODEL, active_model, generate_json

    row = db.execute('SELECT result FROM jobs WHERE id=?', (inputs['render_id'],)).fetchone()
    rendered = json.loads(row['result'])
    source = personal_file(rendered['artifact'])
    digest = fingerprint(source)
    if digest != rendered['sha256']:
        raise ValueError('回片与队列登记的版本不一致。')
    metadata = probe(source)
    duration = float(metadata['format']['duration'])
    if not 0.5 <= duration <= 60:
        raise ValueError('此审查工具仅接受单镜回片。')
    method = sampling.active_method(review_tool_profile(), metadata)
    expert = 'luna_review_id' in inputs
    configure_text()
    comparison = None
    if located := inputs.get('comparison_evidence'):
        receipt_path = personal_file(located)
        comparison = json.loads(receipt_path.read_text())
        if (fingerprint(receipt_path)!=inputs['comparison_sha256'] or comparison['sha256']!=digest
                or not isinstance(comparison.get('findings'),list) or len(comparison['findings'])!=2
                or any(type(item.get('frame')) is not int or not 0<=item['frame']<frame_count(source)
                       for item in comparison['findings'])):
            raise ValueError('点位测量须绑定本版源片的两张实际帧。')
    model = SOL_MODEL if expert else MODEL
    if expert and (out / 'sol-dispatch.json').is_file():
        previous_report = json.loads((out / 'shot-review.json').read_text())
        if previous_report['state'] == 'sampled_review' and previous_report['sha256'] == digest:
            report = out / 'shot-review.json'
            return {'artifact': str(report), 'artifact_sha256': fingerprint(report), 'sha256': digest,
                    'render_id': inputs['render_id'], 'review': 'sampled_review', 'finding': previous_report['finding']}
        raise RuntimeError('已有一次 Sol 请求登记。结果待核对，未再次请求。')
    if expert:
        start, end = inputs['focus']
        current = edit_state_path(db.execute('SELECT project FROM jobs WHERE id=?', (inputs['render_id'],)).fetchone()[0])
        if (digest != inputs['source_sha256'] or end >= duration or not current.is_file()
                or not any(item['source_sha256'] == digest for item in json.loads(current.read_text())['inserts'])):
            raise ValueError('Sol 复查所需的关键源片或剪辑版本已变化。')
        previous = db.execute('SELECT result FROM jobs WHERE id=?', (inputs['luna_review_id'],)).fetchone()
        earlier = json.loads(personal_file(json.loads(previous['result'])['artifact']).read_text())['samples']
        previous_times = [sample['seconds'] for sample in earlier]
        times = [round(start + (end - start) * step / 5, 3) for step in range(6)]
        if not any(all(abs(timecode - existing) > 0.045 for existing in previous_times) for timecode in times):
            raise ValueError('Sol 复查区间没有新增可见证据。')
        captures = []
        for number, timecode in enumerate(times, 1):
            target = out / f'frame-{number:02d}.jpg'
            subprocess.run(['ffmpeg','-nostdin','-v','error','-threads','1','-ss',str(timecode),'-i',str(source),
                            '-map','0:v:0','-vf',sampling.FILTER,'-frames:v','1','-threads','1','-q:v','3','-y',str(target)],
                           capture_output=True, check=True, timeout=12)
            captures.append((timecode, target.read_bytes()))
        method = 'focused_seek'
    elif comparison:
        frames = [item['frame'] for item in comparison['findings']]
        points = sorted(set(frames) | {round((frame_count(source)-1)*i/6) for i in range(7)})
        captures = []
        for n, frame in enumerate(points):
            target = out / f'precise-{n:02d}.jpg'
            subprocess.run(['ffmpeg','-nostdin','-v','error','-threads','1','-ss',str(frame/24),
                            '-i',str(source),'-frames:v','1','-threads','1','-q:v','2','-y',str(target)],
                           check=True,capture_output=True,timeout=15)
            captures.append((frame/24,target.read_bytes()))
        method = 'source_frames_with_point_measurement'
    else:
        captures = sampling.samples(source, duration, out, method)
    sample_times = [timecode for timecode, _ in captures]
    samples = [{'frame': number, 'seconds': timecode, 'sha256': sha256(payload).hexdigest()}
               for number, (timecode, payload) in enumerate(captures, 1)]
    encoded = [b64encode(payload).decode('ascii') for _, payload in captures]
    receipt = out / 'shot-review.json'
    evidence = {'render_id': inputs['render_id'], 'sha256': digest, 'model': active_model(model, visual=True),
                'samples': samples, 'question': inputs['question'], 'state': 'samples_ready', 'sampling_method': method}
    write_receipt(receipt, evidence)
    if expert:
        dispatch_log = out / 'sol-dispatch.json'
        with dispatch_log.open('x', encoding='utf-8') as handle:
            json.dump({'source_sha256': digest, 'requested_at': timestamp()}, handle)
            handle.flush()
            os.fsync(handle.fileno())
    with film_experience.applying('review'):
        result = generate_json(
            '只针对给定的关键因果疑问审实际回片。编号从1开始。'
            '报告与问题直接相关的画面事实和可能误读。必要时指出具体时点仍缺哪一种连续音画证据。'
            '结论只选 supported、contradicted、uncertain。抽帧仅用于定位，不能单独决定入剪或重生成。'
            '身份、动作承接、持物、空间或情绪仅在对观众理解有具体影响时记录。'
            '输出 {"observations":[{"frame":1,"visible":"实际画面"}],'
            '"finding":"supported|contradicted|uncertain","next_check":"动作与需验证的现象"}。'
            + json_text({'question':inputs['question'],'timestamps_seconds':sample_times,
                         'source_measurements':comparison}),
            3600, images=encoded, model=model)
    seen = result.get('observations')
    if (not isinstance(seen, list) or not 1 <= len(seen) <= len(samples)
            or any(not isinstance(item, dict) or type(item.get('frame')) is not int
                   or not 1 <= item['frame'] <= len(samples) or not isinstance(item.get('visible'), str)
                   or not item['visible'].strip() or len(item['visible']) > 400 for item in seen)
            or len({item['frame'] for item in seen}) != len(seen)
            or result.get('finding') not in {'supported', 'contradicted', 'uncertain'}
            or not isinstance(result.get('next_check'), str) or not 0 < len(result['next_check'].strip()) <= 500):
        raise ValueError('画面审查没有返回可核对的取样证据。')
    observations = [{**item, 'seconds': sample_times[item['frame'] - 1]} for item in seen]
    write_receipt(receipt, {**evidence, 'state': 'sampled_review', 'observations': observations,
                           'finding': result['finding'], 'next_check': result['next_check']})
    return {'artifact': str(receipt), 'artifact_sha256': fingerprint(receipt), 'sha256': digest,
            'render_id': inputs['render_id'], 'review': 'sampled_review', 'finding': result['finding']}


def protected_edge_evidence(db, project, left, right, inputs, out):
    from film_timeline_access import cut_context, extract_continuous
    from verify_dsw_film_dialogue import verify

    _, timeline = load_timeline(project)
    if timeline['index_sha256'] != inputs['timeline_index_sha256']:
        raise ValueError('连续取证时间线在排队后已变化。')
    last = timeline['picture'][-1]
    start, end = last['timeline_frames']
    # Include the complete native line when it is the last picture's protected track.
    voice = next((span for span in timeline['protected'] if span['kind'] == 'native_dialogue'
                  and span['timeline_frames'] == [start,end]), None)
    if voice is None or not 1 <= end-start <= 144:
        raise ValueError('出点需要已登记且可完整取证的原声区间。')
    expected = None
    for original_inputs, result in db.execute(
            "SELECT inputs,result FROM jobs WHERE project=? AND kind='render' AND state='completed'", (project,)):
        if json.loads(result).get('sha256') != last['source_sha256']:
            continue
        spec = json.loads(original_inputs)
        if 'shot_contract' in spec:
            props = json.loads(personal_file(spec['shot_contract']).read_text())
            words = [line['text'] for line in props.get('speech', [])]
            if words:
                expected = ' '.join(words)
                break
    if not expected:
        raise ValueError('出点暂无可核对的原声对白拍摄规格。')
    source_boundary = cut_context(timeline, start) if start else None
    left_clip = out / 'outgoing-continuous.mp4'
    right_clip = out / 'incoming-continuous.mp4'
    extract_continuous(left['path'], max(0, start-24), end, left_clip)
    extract_continuous(right['path'], 0, right['frames'], right_clip)
    expected_frames = end - max(0, start - 24)
    picture = next(item for item in probe(left_clip)['streams'] if item['codec_type'] == 'video')
    if int(picture['nb_frames']) != expected_frames:
        raise ValueError('出点实际证据未覆盖完整的原声画面。')
    audio = verify(left_clip, expected, (start-max(0, start-24))/24, None, None, on_dsw=True)
    evidence = {'left_clip':str(left_clip), 'left_sha256':fingerprint(left_clip),
                'right_clip':str(right_clip), 'right_sha256':fingerprint(right_clip),
                'protected_tail_frames':end-start, 'outgoing_audio':audio,
                'native_interval': [start,end], 'prior_cut':source_boundary,
                'index_sha256':timeline['index_sha256']}
    write_receipt(out / 'av-evidence.json', evidence)

    def check(candidate, tail):
        return verify(candidate, expected, (tail - (end - start))/24, tail/24, None, on_dsw=True)
    return evidence, check


def adapt_edge(db, row, inputs, out):
    from film_story_bridge import adapt
    from local_story_gateway import StoryOutputLimit, generate_json
    from verify_dsw_film_dialogue import verify

    edition, timeline = load_timeline(row['project'])
    left = personal_file(edition['media'])
    if (fingerprint(left) != inputs['edition_sha256'] or edition['sha256'] != inputs['edition_sha256']
            or timeline['index_sha256'] != inputs['timeline_index_sha256']):
        raise ValueError('剧情改编的当前工作剪或时间线已变化。')
    previous = json.loads(db.execute('SELECT result FROM jobs WHERE id=?',(inputs['held_review'],)).fetchone()[0])
    proof = json.loads(personal_file(previous['artifact']).read_text())
    audio = proof['av_evidence']['outgoing_audio']
    start, end = proof['av_evidence']['native_interval']
    if proof['left_sha256'] != edition['sha256'] or proof['state'] != 'held' or not audio['exact']:
        raise ValueError('剧情改编须从同版失败接点和实际保留的对白出发。')
    if end != edition['frames'] or start != timeline['picture'][-1]['timeline_frames'][0]:
        raise ValueError('替代方案须保持当前片尾对白的完整边界。')
    used = {item['source_sha256'] for item in timeline['picture']}
    options = []
    for ident in inputs['options']:
        result = json.loads(db.execute('SELECT result FROM jobs WHERE id=?',(ident,)).fetchone()[0])
        source = personal_file(result['artifact'])
        if fingerprint(source) != result['sha256'] or result['sha256'] in used:
            raise ValueError('候选原片已用于当前剪辑，或字节版本已变化。')
        option = {'path':source,'frames':frame_count(source),'sha256':result['sha256']}
        if (result['sha256'] == proof['right_sha256']
                and proof.get('verification',{}).get('objects') == 'clear_offscreen'
                and proof['proposal']['action'].get('crop')):
            applied = proof.get('alternative',proof['proposal']['action'])
            option.update(safe_crop=applied['crop'],safe_window=applied['frames'])
        options.append(option)
    contract = {'preserve':inputs['contract'],'current_line':audio['expected'],
                'failed_method':proof.get('proposal'),'failure':proof.get('verification'),
                'available_actions':['prepare_then_line','line_then_result','hold']}
    configure_text()

    def decide(prompt, pictures):
        try:
            return generate_json(prompt + '各说明字段简洁，直接给结论。', 5300, images=pictures)
        except StoryOutputLimit:
            return generate_json(prompt + '只给所需 JSON。', 7100, images=pictures)

    def verify_line(clip, begin, finish):
        actual = float(probe(clip)['format']['duration'])
        if finish > actual and finish-actual < 1/24:
            finish = actual
        return verify(clip,audio['expected'],begin,finish,None,on_dsw=True)

    with film_experience.applying('review'):
        result = adapt(left,start,end,options,contract,out,decide,verify_line,frame_count,
                       reference=proof['reference']['timeline_frames'])
    return {key:result[key] for key in ('state','candidate','candidate_sha256') if key in result} | {
        'artifact':str(out/'story-bridge.json')}


def frame_count(path):
    picture = next(item for item in probe(path)['streams'] if item['codec_type']=='video')
    if picture['avg_frame_rate'] != '24/1' or (picture['width'],picture['height']) != (1536,864):
        raise ValueError('可复用的改编素材需要原生864p和24帧。')
    return int(picture['nb_frames'])


def repair_edge(db, row, inputs, out):
    from film_case_learning import lessons
    from film_edge_repair import assess
    from h3_prompt import compile_reference_prompt
    from local_story_gateway import StoryOutputLimit, generate_json

    edit = json.loads(edit_state_path(row['project']).read_text())
    left_path = personal_file(edit['media'])
    if edit['sha256'] != inputs['left_edit_sha256'] or fingerprint(left_path) != edit['sha256']:
        raise ValueError('工作剪已变化，须对实际最新版核查接点。')

    def rendered(identifier):
        data = db.execute('SELECT result FROM jobs WHERE id=?', (identifier,)).fetchone()
        result = json.loads(data['result'])
        path = personal_file(result['artifact'])
        if fingerprint(path) != result['sha256']:
            raise ValueError('渲染素材的实际指纹不一致。')
        return {**result, 'path': path}

    def inspect(path):
        stream = next(item for item in probe(path)['streams'] if item['codec_type'] == 'video')
        if stream['avg_frame_rate'] != '24/1' or (stream['width'], stream['height']) != (1536, 864):
            raise ValueError('本版实剪操作需要固定24帧且原生864p的视频。')
        return {'frames': int(stream['nb_frames'])}

    reference = rendered(inputs['reference_render'])
    matches = [item for item in edit['inserts'] if item['source_sha256'] == reference['sha256']]
    if len(matches) != 1:
        raise ValueError('参考镜须在当前工作剪实际使用一次。')
    reference_cut, = matches
    first, last = reference_cut['source_frames']
    at = reference_cut['timeline_frame']
    earlier = {'sha256': reference['sha256'], 'timeline_frames': [at, at + last - first]}
    right = rendered(inputs['right_render'])
    if right['sha256'] in {item['source_sha256'] for item in edit['inserts']}:
        raise ValueError('同一源片已在当前工作剪使用。')
    right.update(inspect(right['path']), requirements=inputs['requirements'])
    left = {'path': left_path, 'frames': edit['frames'], 'sha256': edit['sha256']}
    if inspect(left_path)['frames'] != left['frames']:
        raise ValueError('登记工作剪帧数与实际文件不一致。')
    configure_text()
    def decision(prompt, pictures):
        try:
            return generate_json(prompt + '\\n观察与理由字段合计不超过150字。', 5600, images=pictures)
        except StoryOutputLimit:
            return generate_json(prompt + '\\n仅返回所需的最小 JSON；证据只写一个句子。', 7200,
                                 images=pictures)

    with film_experience.applying('review'):
        receipt = out / 'edge-repair.json'
        pickup = out / 'pickup-contract.json'
        saved = json.loads(receipt.read_text()) if receipt.is_file() and pickup.is_file() else None
        if saved is not None and saved['left_sha256'] == left['sha256'] and saved['right_sha256'] == right['sha256']:
            verdict = saved
        else:
            av, audio_check = (protected_edge_evidence(db, row['project'], left, right, inputs, out)
                               if inputs.get('continuous_review') else (None, None))
            refinement = None
            if previous := inputs.get('refine_from'):
                directory = ROOT / 'artifacts' / row['project'] / previous
                prior = json.loads(personal_file(directory/'edge-repair.json').read_text())
                audit = json.loads(personal_file(directory/'early-objects-audit.json').read_text())
                if (prior['left_sha256'] != left['sha256'] or prior['right_sha256'] != right['sha256']
                        or audit['candidate_sha256'] != prior['candidate_sha256'] or audit['state'] != 'held'
                        or audit['objects'] != 'partial_uncertain'):
                    raise ValueError('定点复修只接受同一对素材且确实因画面局部露出而待审的案例。')
                refinement = {'applied_action':prior.get('alternative',prior['proposal']['action']), 'audit':audit}
            experience = lessons(db,row['project'],['lost-action-phase']) if av is not None else []
            verdict = assess(left, earlier, right, out, decision, inspect,
                             try_alternative=(inputs.get('autonomous') is True or av is not None) and not refinement,
                             av=av, recheck_audio=audio_check, refinement=refinement, experience=experience)
        if verdict['state'] == 'held' and inputs.get('autonomous') is True:
            parent = db.execute("SELECT inputs FROM jobs WHERE id=?", (inputs['right_render'],)).fetchone()
            render_inputs = json.loads(parent['inputs'])
            if 'shot_contract' not in render_inputs:
                return {'state':'held','artifact': str(receipt)}
            original = personal_file(render_inputs['shot_contract'])
            contract = json.loads((pickup if pickup.is_file() else original).read_text())
            if not contract.get('speech'):
                if not pickup.is_file():
                    revised = generate_json(
                        '为不可用的接点提出一条非对白补镜。同一次表演，保留人物、动作目的、光线、时段及场地。'
                        '只决定拍摄角度和构图范围。开拍前说明已知物件实际在画内还是画外。'
                        '一镜一个角度，保留可见动作阶段和稳定落点。输出 JSON，只有英语短句字段 opening 和 camera。'
                        + json_text({'failure': verdict['proposal']['observed'], 'existing': {
                            key: contract[key] for key in ('opening','action','camera','outcome')},
                            'verification': verdict.get('verification'), 'requirements': inputs['requirements']}), 3500)
                    if (set(revised) != {'opening','camera'} or any(
                        not isinstance(value, str) or not 0 < len(value.strip()) <= 500 or '\ufffd' in value
                        for value in revised.values())):
                        raise ValueError('补拍只接受短小的开拍状态和摄影机规格。')
                    contract.update(revised)
                    compile_reference_prompt(contract, render_inputs['duration'], len(render_inputs['references']),
                                             len(render_inputs.get('voices', [])), 'motion' in render_inputs)
                    write_receipt(pickup, contract)
                render_inputs['shot_contract'] = str(pickup)
                next_render = submit(db, {'project':row['project'], 'kind':'render', 'inputs':render_inputs})
                next_review = submit(db, {'project':row['project'], 'kind':'repair-edge',
                    'inputs':{'right_render':next_render, 'reference_render':inputs['reference_render'],
                              'requirements':inputs['requirements'], 'pickup_for':row['id']}})
                verdict.update(state='pickup_queued', pickup_render=next_render, pickup_review=next_review)
                write_receipt(out / 'edge-repair.json', verdict)
    result = {key: verdict[key] for key in ('state', 'candidate', 'candidate_sha256',
              'pickup_render', 'pickup_review') if key in verdict} | {'artifact':str(receipt),'artifact_sha256':fingerprint(receipt)}
    if learning := verdict.get('comparison',{}).get('related_repair_evidence'):
        result['learned_methods']=[item['方法'] for item in learning]
    if evidence := verdict.get('av_evidence'):
        result['continuous_evidence'] = {key:evidence[key] for key in ('left_clip','left_sha256','right_clip','right_sha256')}
    return result


def review_tool_profile():
    return ROOT / 'tool-reviews' / 'active-review-sampling.json'


def tune_review_tool(db, identifiers):
    from local_story_gateway import active_model, generate_json

    if not 3 <= len(set(identifiers)) == len(identifiers) <= 6:
        raise ValueError('工具改进需要三至六个不同的实片任务。')
    examples = []
    for identifier in identifiers:
        row = db.execute("SELECT project,result FROM jobs WHERE id=? AND kind='render' AND state='completed'",
                         (identifier,)).fetchone()
        if row is None:
            raise ValueError('工具回归须使用已回传的真实镜头。')
        result = json.loads(row['result'])
        source = personal_file(result['artifact'])
        metadata = probe(source)
        if fingerprint(source) != result['sha256'] or not sampling.scope(metadata):
            raise ValueError('样例版本或媒体范围不匹配。')
        examples.append((row['project'], source, result['sha256'], float(metadata['format']['duration'])))
    if len({project for project, *_ in examples}) < 2:
        raise ValueError('工具改进须用不同项目检验。')
    active = review_tool_profile()
    active.parent.mkdir(parents=True, exist_ok=True)
    with active.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        configure_text()
        with film_experience.applying('review'):
            decision = generate_json(
                '你可以提出版本化的实片抽帧工具修改。当前 individual_seek 会为每个时点启动一个 FFmpeg。'
                '候选 select_in_one_decode 读取画面时间戳、按原时点选帧，再用单次解码输出。'
                '选择是否实测候选。必须保留12帧、同一时点、同一分辨率和同一编码。'
                '发布前需跨作品CPU计时并逐张比较字节。输出 JSON 字段 method 与 reason。'
                + json_text({'allowed_methods':[sampling.BASELINE,sampling.CANDIDATE],
                             'examples':[{'project':p,'duration_seconds':d} for p,_,_,d in examples]}), 1500)
        proposed = decision.get('method')
        reason = decision.get('reason')
        if (proposed not in {sampling.BASELINE, sampling.CANDIDATE}
                or not isinstance(reason, str) or not reason.strip()):
            raise ValueError('没有得到可执行的抽帧工具修改。')
        results = []
        if proposed == sampling.CANDIDATE:
            for project, source, digest, duration in examples:
                results.append({'project':project, 'source_sha256':digest,
                                **sampling.compare(source, duration, active.parent)})
        promoted = sampling.qualified(results)
        receipt = {'model':active_model(), 'method':proposed, 'signature':sampling.profile_signature(),
                   'reason':reason, 'state':'promoted' if promoted else 'retained',
                   'cases':results, 'updated_at':timestamp()}
        write_receipt(active.with_name('last-review-sampling-trial.json'), receipt)
        if promoted:
            write_receipt(active, receipt)
        return receipt


def edit_state_path(project):
    if not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,62}', project):
        raise ValueError('项目标识格式无效。')
    return ROOT / 'active-edits' / project / 'working-edit.json'


def register_edit(db, project, media, manifest):
    destination = edit_state_path(project)
    if db.execute('SELECT 1 FROM jobs WHERE project=? LIMIT 1', (project,)).fetchone() is None:
        raise ValueError('项目未在制作队列登记。')
    video = personal_file(media)
    manifest = personal_file(manifest)
    edit = json.loads(manifest.read_text(encoding='utf-8'))
    if fingerprint(video) != edit['sha256']:
        raise ValueError('剪辑说明与成片文件版本不一致。')
    streams = probe(video)['streams']
    picture = next(stream for stream in streams if stream['codec_type'] == 'video')
    frames = int(picture['nb_frames'])
    if edit['frames'] != frames:
        raise ValueError('剪辑说明与实际成片帧数不一致。')
    cuts = []
    for cut in edit['cuts']:
        start, end = cut['source_frames']
        at = cut['timeline_frame']
        if (not all(type(n) is int for n in (start, end, at)) or not 0 <= start < end
                or not 0 <= at < at + end - start <= frames
                or not re.fullmatch(r'[a-f0-9]{64}', cut['source_sha256'])
                or (cuts and cuts[-1]['timeline_frame'] + cuts[-1]['source_frames'][1]
                    - cuts[-1]['source_frames'][0] > at)):
            raise ValueError('剪辑说明有重叠、越界或未确认的源片段。')
        cuts.append({key: cut[key] for key in
                     ('source_sha256', 'timeline_frame', 'source_frames', 'reason')})
    record = {'state': 'working_cut', 'media': str(video), 'sha256': edit['sha256'],
              'frames': frames, 'fps': picture['avg_frame_rate'],
              'base_sha256': edit['base_sha256'], 'inserts': cuts,
              'updated_at': timestamp()}
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        write_receipt(destination, record)
    return record


def timeline_path(project):
    return edit_state_path(project).with_name('accessible-timeline.json')


def register_timeline(project, manifest, edit_project=None):
    from film_timeline_access import native_index, validate_index

    edition = json.loads(edit_state_path(project).read_text())
    source = personal_file(manifest)
    original = json.loads(source.read_text())
    data = native_index(original, personal_file) if 'segments' in original else original
    if 'segments' in original:
        expected = fingerprint(personal_file(original['media']))
    else:
        expected = original['media_sha256']
        if edit_project is None or data['project_sha256'] != fingerprint(personal_file(edit_project)):
            raise ValueError('索引必须绑定实际 MLT 工程文件。')
    if expected != edition['sha256'] or fingerprint(personal_file(edition['media'])) != expected:
        raise ValueError('编排数据与当前工作剪的实际版本不一致。')
    validate_index(data, edition['frames'])
    entry = {**data, 'media_sha256': expected, 'index_sha256': fingerprint(source)}
    with timeline_path(project).with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        write_receipt(timeline_path(project), entry)
    return {'picture_segments': len(data['picture']), 'protected_spans': len(data['protected']),
            'media_sha256': expected, 'index_sha256': entry['index_sha256'], 'frames': data['frames']}


def edition_registration_path(project,edition_id):
    if not isinstance(edition_id,str) or not re.fullmatch(r'[a-f0-9]{24}',edition_id):
        raise ValueError('成片版本编号无效。')
    return edit_state_path(project).parent/'editions'/(edition_id+'.json')


def register_production_edition(db,project,edition_id,cut_type,media,timeline,archive):
    from film_timeline_access import native_index,validate_index

    run=db.execute("SELECT kind,project FROM jobs WHERE id=?",(edition_id,)).fetchone()
    if run is None or tuple(run)!=('film-project',project):
        raise ValueError('成片须来自本项目的一键制作任务。')
    media,timeline,archive=(personal_file(path) for path in (media,timeline,archive))
    source=json.loads(timeline.read_text())
    digest=fingerprint(media)
    frames=frame_count(media)
    if fingerprint(personal_file(source['media']))!=digest:
        raise ValueError('成片与待登记时间线不一致。')
    index=native_index(source,personal_file)
    validate_index(index,frames)
    entry={'media':str(media),'sha256':digest,'frames':frames,'fps':'24/1','format':cut_type,
           'id':edition_id,'timeline':str(timeline),'timeline_sha256':fingerprint(timeline),
           'edit_project':str(archive),'edit_project_sha256':fingerprint(archive)}
    index.update(media_sha256=digest,index_sha256=entry['timeline_sha256'])
    target=edition_registration_path(project,edition_id)
    target.parent.mkdir(parents=True,exist_ok=True)
    if target.is_file():
        saved=json.loads(target.read_text())
        if saved!={'edition':entry,'index':index}:
            raise ValueError('同一成片编号已有不同的制作版本。')
    else:
        write_receipt(target,{'edition':entry,'index':index})
    return entry


def load_timeline(project,edition_id=None):
    if edition_id:
        path=edition_registration_path(project,edition_id)
        if not path.is_file():
            raise ValueError('这个成片版本尚未登记时间线。')
        bundle=json.loads(path.read_text())
        return bundle['edition'],bundle['index']
    edition_file = edit_state_path(project)
    path = timeline_path(project)
    if not path.is_file() or not edition_file.is_file():
        raise ValueError('项目当前工作剪和可编辑时间线还未登记。')
    edition = json.loads(edition_file.read_text())
    data = json.loads(path.read_text())
    if data['media_sha256'] != edition['sha256'] or data['frames'] != edition['frames']:
        raise ValueError('已登记的时间线属于旧工作剪。')
    return edition, data


def indexed_sources(data):
    sources = {}
    for entry in (*data['picture'], *data['protected']):
        for digest_key, locator_key in (('source_sha256','source_locator'), ('prepared_sha256','prepared_locator')):
            if entry.get(digest_key) and entry.get(locator_key):
                sources[entry[digest_key]] = entry[locator_key]
    return sources


def timeline_sources(db, project, data):
    expected = indexed_sources(data)
    found = {}
    archive = timeline_path(project).parent / 'sources'
    for item, in db.execute("SELECT result FROM jobs WHERE project=? AND kind='render' AND state='completed'",
                            (project,)):
        result = json.loads(item)
        digest = result.get('sha256')
        if digest in expected and result.get('artifact') and Path(result['artifact']).is_file():
            found[digest] = str(personal_file(result['artifact']))
    for digest, locator in expected.items():
        if digest in found:
            continue
        if not re.fullmatch(r'[0-9a-f]{64}', digest):
            raise ValueError('素材指纹格式无效。')
        path = Path(locator)
        if path.is_absolute() and path.is_relative_to(WORKSPACE) and path.is_file():
            found[digest] = str(personal_file(path))
            continue
        staged = archive / (digest + path.suffix.lower())
        if staged.is_file():
            found[digest] = str(personal_file(staged))
    return found


def find_timeline_source(db, project, digest):
    edition, data = load_timeline(project)
    source = timeline_sources(db, project, data).get(digest)
    if source is None:
        raise ValueError('此文件并未在当前工程登记，或尚未从剪辑归档同步。')
    if fingerprint(Path(source)) != digest:
        raise ValueError('实际素材指纹与时间线不一致。')
    return {'media':source, 'sha256':digest, 'edition_sha256':edition['sha256']}


def timeline_evidence(db, row, inputs, out):
    from film_timeline_access import FPS, cut_context, extract_continuous, interval

    edition, data=load_timeline(row['project'],inputs['edition_id']) if 'edition_id' in inputs else load_timeline(row['project'])
    if (inputs['edition_sha256'] != edition['sha256'] or inputs['index_sha256'] != data['index_sha256']):
        raise ValueError('排队后工作剪或时间线已变化。')
    media = personal_file(edition['media'])
    if fingerprint(media) != edition['sha256']:
        raise ValueError('实际工作剪与时间线记录不一致。')
    sources = timeline_sources(db, row['project'], data)
    picture = [{**entry, 'dsw_source': sources.get(entry['source_sha256']),
                'dsw_prepared': sources.get(entry.get('prepared_sha256'))} for entry in data['picture']]
    protections = [{**entry, 'dsw_source': sources.get(entry.get('source_sha256'))} for entry in data['protected']]
    data = {**data, 'picture': picture, 'protected': protections}
    question = cut_context(data, inputs['cut_frame']) if 'cut_frame' in inputs else None
    receipt = out / 'timeline-context.json'
    if row['kind'] == 'timeline-context':
        write_receipt(receipt, {**data, 'cut': question,
                               'source_availability': {'dsw': sum(bool(item['dsw_source']) for item in picture),
                                                       'archive': sum(not item['dsw_source'] for item in picture)}})
        return {'artifact':str(receipt), 'frames':data['frames'], 'picture_segments':len(picture),
                'protected_spans':len(data['protected']), 'edition_sha256':edition['sha256']}

    at = question['frame']
    left, right = inputs['before_frames'], inputs['after_frames']
    if any(type(value) is not int or not 1 <= value <= 96 for value in (left, right)):
        raise ValueError('前后各取1至96帧的连续证据。')
    start, stop = interval(at-left, at+right, data['frames'])
    protected = [{**entry, 'fully_included': start <= entry['timeline_frames'][0] and entry['timeline_frames'][1] <= stop}
                 for entry in data['protected'] if entry['timeline_frames'][0] < stop and entry['timeline_frames'][1] > start]
    clip = out / 'continuous-cut.mp4'
    extract_continuous(media, start, stop, clip)
    streams = probe(clip)['streams']
    video = next(item for item in streams if item['codec_type'] == 'video')
    if int(video['nb_frames']) != stop - start or not any(item['codec_type'] == 'audio' for item in streams):
        raise ValueError('连续证据帧数或原声轨校验失败。')
    digest = fingerprint(clip)
    write_receipt(receipt, {'edition_sha256':edition['sha256'], 'index_sha256':data['index_sha256'],
                            'cut':question, 'timeline_frames':[start,stop], 'cut_frame_in_clip':left,
                            'cut_seconds_in_clip':left/FPS, 'protected':protected, 'sha256':digest,
                            'audio':'from_active_edit', 'sampled_frames':False})
    return {'artifact':str(clip), 'context':str(receipt), 'sha256':digest,
            'context_sha256':fingerprint(receipt), 'cut_frame_in_clip':left, 'frames':stop-start}


def project_state(db, project):
    from film_media_tools import catalog
    from film_creative_tools import catalog as creative_catalog
    current_path = edit_state_path(project)
    active = json.loads(current_path.read_text(encoding='utf-8')) if current_path.is_file() else None
    used = {cut['source_sha256']: cut for cut in active['inserts']} if active else {}
    rows = db.execute('SELECT * FROM jobs WHERE project=? ORDER BY rowid DESC', (project,)).fetchall()
    counts = {}
    shot_reviews = {}
    for row in rows:
        counts[row['state']] = counts.get(row['state'], 0) + 1
        if row['kind'] in {'review-shot', 'expert-shot-review'}:
            target = json.loads(row['inputs'])['render_id']
            shot_reviews.setdefault(target, []).append(state_fields(row))
    shots = []
    for row in rows:
        if row['kind'] == 'render':
            item = state_fields(row)
            result = item['result'] or {}
            item['shot_reviews'] = [review for review in shot_reviews.get(row['id'], [])
                                    if review['state'] == 'completed' and result.get('sha256')
                                    and (review['result'] or {}).get('sha256') == result['sha256']]
            item['used_in_current_edit'] = used.get(result.get('sha256'))
            shots.append(item)
    timeline = timeline_path(project)
    index = json.loads(timeline.read_text()) if active and timeline.is_file() else None
    return {'project': project, 'job_counts': counts, 'current_edit': active, 'shots': shots,
            'timeline_ready': bool(index and index['media_sha256'] == active['sha256']),
            'agent_video_tools':[{'id':item['id'],'name':item['name'],'scope':item['contract']}
                                 for item in [*catalog(ROOT),*creative_catalog(ROOT).values()]],
            'timeline_tools': [
                {'kind':'film-checklist-brief','inputs':{'production':'film project ID',
                    'plan':'locked plan path','plan_sha256':'locked plan fingerprint'},
                 'purpose':'只在需要调整时决定尚未派单的镜头优先级。'},
                {'kind':'direct-creative-tool','inputs':{'source':{'job':'completed take','frames':'[first,last)'},
                   'intent':'one director intention','holdout':'optional separate take for initial registration'},
                 'purpose':'通过实片自行判断编写、试剪或发现及复用已审创作工具。'},
                {'kind':'timeline-context', 'inputs':{'cut_frame':'integer, optional'},
                 'purpose':'读取整条工程或某个实际切点的源帧、素材、音轨保护区间。'},
                {'command':'timeline-source', 'arguments':['project','sha256'],
                 'purpose':'打开当前工程关联的原素材，读取时核验指纹。'},
                {'kind':'review-event', 'inputs':{'source':'cut path','frames':'[start, stop) at 24fps',
                    'question':'one narrative question','dialogue':'optional source frame window and line'},
                 'purpose':'对绑定的实际成片按需审一个关键事件，保存连续音画和逐项证据。'},
                {'kind':'continuous-cut', 'inputs':{'cut_frame':'integer','before_frames':'1–96','after_frames':'1–96'},
                 'purpose':'提取实际工作剪的连续原声画面，标明保护项是否完整覆盖。'},
                {'kind':'review-av','inputs':{'source':'registered film media','frames':'real frame range',
                    'question':'one question about picture and synchronized audio'},
                 'purpose':'用同一段实际视频与原声检查说话者、口型、语气和遮蔽。'},
                {'kind':'dialogue-local-repair','inputs':{'production':'film project ID','shot':'shot ID',
                    'rejection':'semantic repair verdict ID','window_evidence':'asr receipts for this shot or an alternate'},
                 'purpose':'读实际画面和原声区间，选用同镜旧拍或同步裁掉问题时段，核对台词后接回制作。'},
                {'kind':'timeline-patch','inputs':{'review_job':'approved cut candidate review or explicit edit/asset'},
                 'purpose':'对指定版进行等长画面或局部声桥修改，经复验登记新的可编辑工程。'},
                {'kind':'direct-cut','inputs':{'cut_frame':'integer','objective':'viewer goal',
                    'edition_id':'optional current edition','mix_id':'optional valid production draft'},
                 'purpose':'查看实际接点，选择保持、动作、声音、遮挡、同底板或执行双底片对位。'},
                {'kind':'registered-join','inputs':{'cut_frame':'integer','objective':'viewer goal',
                    'regions':'optional normalized regions in the two shots'},
                 'purpose':'测量局部对位并生成保留原混音的复核候选。'},
                {'kind':'adapt-edge', 'inputs':{'held_review':'job_id','options':'one or two render IDs','contract':'story facts'},
                 'purpose':'实体返修失败时，用已有画面重写动作或信息顺序，再剪接和验收。'},
            ],
            'recent_tasks': [state_fields(row) for row in rows[:20]]}


def publish_screening(inputs, out):
    from local_story_gateway import generate_json
    from publish_film_screening import publish

    configure_text()
    edition = personal_file(inputs['edition'])
    folder = ROOT / 'studio-data' / 'screenings'
    if edition.name != 'edition.json' or edition.parent.parent != folder:
        raise ValueError('成片发布只接受制作台的核定成片记录。')
    data = publish(edition.parent, json.loads(edition.read_text(encoding='utf-8')), generate_json)
    receipt = out / 'screening.json'
    write_receipt(receipt, data)
    return {'artifact': str(receipt), 'slug': data['slug'], 'duration': data['duration']}


def execute(db, row, inputs, out):
    if 'source_versions' in inputs and inputs['source_versions'] != source_versions(row['kind'], inputs):
        raise ValueError('任务输入在排队后改变。请按最新素材提交明确的新版本。')
    if row['kind'] in {'film-project','film-reference','film-mix'}:
        service = sys.modules[__name__]
        if row['kind'] == 'film-project':
            from film_production_checklist import refresh
            from film_project import advance
            try:
                return advance(sys.modules[__name__],db,row,inputs,out)
            finally:
                ledger=out/'project-state.json'
                if ledger.is_file():
                    try:
                        refresh(db,row,inputs,out,json.loads(ledger.read_text()))
                    except (OSError,ValueError,KeyError,TypeError) as error:
                        from film_job_debug import record
                        record('checklist-sync-error',detail=str(error))
        if row['kind'] == 'film-reference':
            from film_project import reference
            return reference(service, inputs, out)
        from film_project_delivery import mix
        return mix(service, db, row['project'], inputs, out)
    if row['kind'] == 'film-package':
        from film_brand_package import package
        from film_project import job, result

        mix_picture=None
        dependencies=json.loads(row['dependencies'])
        if len(dependencies)==1:
            parent=job(db,dependencies[0])
            if (parent['project'],parent['kind'],parent['state'])==(row['project'],'film-mix','completed'):
                mix_result=result(parent)
                mix_picture=mix_result.get('decoded_picture')
                if (mix_picture is not None and (mix_result['artifact_sha256']!=inputs['media_sha256']
                        or personal_file(mix_result['artifact'])!=personal_file(inputs['media']))):
                    raise ValueError('源片须与混音阶段已解码的产物是同一版本。')
        return package(sys.modules[__name__], inputs, out, mix_picture=mix_picture)
    if row['kind']=='film-tool-build':
        from film_self_tools import author
        return author(sys.modules[__name__],db,row['project'],inputs,out)
    if row['kind']=='film-local-advice':
        from film_local_model_mcp import invoke
        from film_project import job, result, verified
        diagnostic=job(db,inputs['diagnostic'])
        evidence=json.loads(verified(sys.modules[__name__],result(diagnostic)).read_text())
        if evidence.get('request_local_advice') is not True:
            raise ValueError('现有调查未选择本地制作建议。')
        advice=invoke(ROOT,'film_hold_advice',evidence['diagnosis']['metadata'])
        if (advice.get('reason') == 'local_model_in_use'
                or 'no_idle_gpu' in advice.get('reasons',[])):
            raise LocalAdviceCapacityLost(advice)
        return advice
    if row['kind']=='film-runtime-extension':
        from film_project import plan_runtime_extension
        return plan_runtime_extension(sys.modules[__name__],inputs,out)
    if row['kind']=='film-narration':
        from film_project_delivery import prepare_narration
        return prepare_narration(sys.modules[__name__],inputs,out)
    if row['kind']=='film-art-transition':
        from film_art_transition import execute as art_transition
        selected=art_transition(sys.modules[__name__],db,row,inputs,out)
        selected['director_captions_job']=submit(db,{'project':row['project'],'kind':'film-director-captions',
            'inputs':{'source_job':row['id'],'media_sha256':selected['artifact_sha256']}})
        return selected
    if row['kind']=='film-prop-reframe':
        from film_prop_insert import execute_reframe
        return execute_reframe(sys.modules[__name__],db,row,inputs,out)
    if row['kind']=='film-prop-insert':
        from film_prop_insert import execute as prop_insert
        return prop_insert(sys.modules[__name__],db,row,inputs,out)
    if row['kind']=='protected-effect':
        from film_effect_scope import render_overlay
        return render_overlay(sys.modules[__name__],inputs,out)
    if row['kind']=='film-continuity-skill':
        return film_continuity_skill.revise(sys.modules[__name__],db,row['project'],row['id'],inputs)
    if row['kind']=='film-sound-conform':
        from film_sound_conform import run
        return run(sys.modules[__name__],db,row,inputs,out)
    if row['kind']=='film-coverage-edit':
        from film_coverage_edit import execute as coverage_edit
        return coverage_edit(sys.modules[__name__],db,row,inputs,out)
    if row['kind']=='dialogue-equivalence':
        from film_dialogue_equivalence import execute as check_dialogue
        return check_dialogue(sys.modules[__name__],db,row,inputs,out)
    if row['kind']=='dialogue-local-repair':
        from film_dialogue_local_repair import execute as repair_dialogue
        return repair_dialogue(sys.modules[__name__],db,row,inputs,out)
    if row['kind']=='film-captions':
        from film_captions import run
        return run(sys.modules[__name__],db,row,inputs,out)
    if row['kind']=='film-delivery-cut':
        from film_delivery_cut import run
        return run(sys.modules[__name__],db,row,inputs,out)
    if row['kind']=='film-checklist-repair':
        from film_production_checklist import run_performance_repair
        return run_performance_repair(sys.modules[__name__],db,row,inputs,out)
    if row['kind']=='film-checklist-brief':
        from film_production_checklist import run_brief
        return run_brief(sys.modules[__name__],db,row,inputs,out)
    if row['kind']=='film-shot-reframe':
        from film_project import run_shot_reframe
        return run_shot_reframe(sys.modules[__name__],db,row,inputs,out)
    if row['kind']=='film-debug':
        from film_job_debug import investigate
        from film_project import job, result
        advice=result(job(db,inputs['local_advice'])) if 'local_advice' in inputs else None
        failed=job(db,inputs['failed'])
        if recorded:=inputs.get('failure_version'):
            evidence=ROOT/'artifacts'/row['project']/failed['id']/'failure.json'
            actual=sha256(json_text([failed['state'],failed['error'],failed['result'],fingerprint(evidence)]).encode()).hexdigest()
            if actual!=recorded:
                raise ValueError('原任务已产生新的退件版本，需调取最新证据。')
        diagnosis=investigate(sys.modules[__name__],db,row['project'],failed,inputs['history'],advice=advice)
        receipt=out/'investigation.json'
        write_receipt(receipt,diagnosis)
        return {'artifact':str(receipt),'artifact_sha256':fingerprint(receipt)}
    if row['kind']=='film-look-redesign':
        from film_style_review import redesign
        return redesign(sys.modules[__name__], db, row, inputs, out)
    if row['kind']=='film-look-review':
        from film_style_review import inspect
        return inspect(sys.modules[__name__],db,row,inputs,out)
    if row['kind'] == 'review-event':
        from film_event_review import run
        return run(sys.modules[__name__], inputs, out)
    if row['kind'] == 'route-rejection':
        from film_rejection import run
        return run(sys.modules[__name__], db, row, inputs, out)
    if row['kind'] in CONTINUATION_STEPS:
        import film_continuation
        action = getattr(film_continuation, CONTINUATION_STEPS[row['kind']])
        return action(sys.modules[__name__], db, row, inputs, out)
    if row['kind'] == 'record-case':
        return record_case(db, row, inputs)
    if row['kind'] == 'repair-plan':
        return repair_plan(db, row, inputs, out)
    if row['kind']=='film-director-captions':
        from film_director_notes import preview as director_preview
        return director_preview(sys.modules[__name__],db,row,inputs,out)
    if row['kind']=='direct-creative-tool':
        from film_creative_tools import execute as creative_tool
        selected=creative_tool(sys.modules[__name__],db,row,inputs,out)
        if selected['status']=='verified':
            selected['director_captions_job']=submit(db,{'project':row['project'],'kind':'film-director-captions',
                'inputs':{'source_job':row['id'],'media_sha256':selected['artifact_sha256']}})
        return selected
    if row['kind'] in {'media-tool-build','media-tool-apply'}:
        from film_media_tools import author,apply
        function=author if row['kind']=='media-tool-build' else apply
        return function(sys.modules[__name__],db,row,inputs,out)
    if row['kind'] == 'review-av':
        from film_av_review import execute as review_av
        result=review_av(sys.modules[__name__],inputs,out)
        if result['finding']=='contradicted':
            report=json.loads(personal_file(result['artifact']).read_text())
            if suggested:=report['review'].get('prevention'):
                try:
                    lesson=film_continuity_skill.proposal(suggested)
                except ValueError as error:
                    result['learning_diagnostic']=str(error)
                else:
                    with db:
                        result['continuity_lesson']=film_continuity_skill.learn(db,row['project'],row['id'],lesson,
                            {'job':row['id'],'source_sha256':report['source_sha256'],
                             'clip_sha256':report['clip_sha256'],'frames':report['frames'],
                             'receipt_sha256':result['artifact_sha256']},timestamp())
        if result['finding']=='supported' and (trial:=inputs.get('continuity_trial')):
            result['continuity_verification']=submit(db,{'project':row['project'],'kind':'film-continuity-skill',
                'inputs':{'action':'verify',**trial,'after':row['id']},'dependencies':[row['id']]})
        return result
    if row['kind'] in {'timeline-patch','verify-timeline-patch','editorial-asset'}:
        from film_timeline_patch import prepare,verify,register_asset
        actions={'timeline-patch':prepare,'verify-timeline-patch':verify,'editorial-asset':register_asset}
        return actions[row['kind']](sys.modules[__name__],db,row,inputs,out)
    if row['kind'] in {'revise-registered-join','same-plate-join'}:
        from film_direct_cut import revise, same_plate
        function=revise if row['kind']=='revise-registered-join' else same_plate
        return function(sys.modules[__name__],db,row['project'],inputs,out)
    if row['kind'] == 'review-registered-join':
        from film_direct_cut import inspect_candidate
        return inspect_candidate(sys.modules[__name__],db,row['project'],inputs,out)
    if row['kind'] in {'direct-cut','registered-join'}:
        from film_direct_cut import plan, render as register
        tool=plan if row['kind']=='direct-cut' else register
        return tool(sys.modules[__name__],db,row['project'],inputs,out)
    if row['kind'] in {'timeline-context', 'continuous-cut'}:
        return timeline_evidence(db, row, inputs, out)
    if row['kind'] == 'adapt-edge':
        return adapt_edge(db, row, inputs, out)
    if row['kind'] == 'repair-edge':
        return repair_edge(db, row, inputs, out)
    if row['kind'] in {'review-shot', 'expert-shot-review'}:
        return review_shot(db, inputs, out)
    if row['kind'] == 'story-plan':
        check_planning_scope(db, row['project'], inputs)
        return story_plan(inputs, out)
    if row['kind']=='render':
        plan=None
        if not (out/'shot.job.json').exists() and 'shot_contract' in inputs:
            shot=json.loads(personal_file(inputs['shot_contract']).read_text(encoding='utf-8'))
            plan=film_continuity_skill.select(shot,film_continuity_skill.learned(db,row['project']))
        return render(inputs,out,plan)
    actions = {'research': research, 'assemble': assemble,
               'cut-evidence': cut_evidence, 'dialogue-evidence': dialogue_evidence,
               'openfilm': openfilm, 'publish-screening': publish_screening}
    return actions[row['kind']](inputs, out)


def record_model_timeout(db,row,out,error):
    result = dict(error.receipt)
    result['job_id'] = row['id']
    result['actions'] = {
        'check_original_receipt': ['status',row['id']],
        'read_failure_evidence': ['job-debug',row['id']],
        'continue_original_model': ['resume-model-timeout',row['id']],
    }
    if result['qwen_supported']:
        result['actions']['choose_qwen'] = ['resume-model-timeout',row['id']]
    result['resume_request']={'action':'continue_original_model','trace_id':result['trace_id'],
                              'decision':'说明核对原回执后的实际选择依据'}
    checkpoint = next((out/name for name in ('scene-planning.json','project-state.json')
                       if (out/name).is_file()),None)
    if checkpoint:
        result['artifact'] = str(checkpoint)
    with db:
        db.execute("UPDATE jobs SET state='waiting_model_decision',result=?,error=?,updated_at=? WHERE id=?",
                   (json_text(result),str(error),timestamp(),row['id']))


def resume_model_timeout(db, identifier, decision):
    if not isinstance(decision,dict) or set(decision)!={'action','trace_id','decision'}:
        raise ValueError('提交 action、原 trace_id 和具体选择依据。')
    action=decision['action']
    reason=decision['decision']
    if action not in ('continue_original_model','choose_qwen') or not isinstance(reason,str) or not reason.strip():
        raise ValueError('请选择原模型或可用的共享 Qwen，并说明具体原因。')
    with db:
        db.execute('BEGIN IMMEDIATE')
        row=db.execute('SELECT state,result FROM jobs WHERE id=?',(identifier,)).fetchone()
        if row is None or row['state']!='waiting_model_decision' or not row['result']:
            raise ValueError('原任务未处于模型超时决策状态。')
        original=json.loads(row['result'])
        if not isinstance(decision['trace_id'],str) or original['trace_id']!=decision['trace_id']:
            raise ValueError('必须核对当前等待原请求的追踪号。')
        if action=='choose_qwen' and not original['qwen_supported']:
            raise ValueError('该请求含真实图像或音画证据，须沿原模型续跑。')
        authorization=uuid4().hex
        retry={'action':action,'decision':reason.strip(),'authorization':authorization,
               'request_sha256':original['request_sha256'],'original':original}
        result={'signal':'model_retry_approved','model_retry':retry}
        db.execute("UPDATE jobs SET state='queued',result=?,error=NULL,updated_at=? WHERE id=?",
                   (json_text(result),timestamp(),identifier))
    return {'job_id':identifier,'action':action,'original_trace_id':decision['trace_id'],
            'request_sha256':retry['request_sha256'],'state':'queued'}


def defer_story_transport(db, row, out, error):
    # Stay on the same task so dependencies and verified checkpoints keep their identity.
    checkpoint = out / 'scene-planning.json'
    result = {'signal': 'transport', 'trace_id': error.trace_id}
    if checkpoint.is_file():
        result['artifact'] = str(checkpoint)
    with db:
        db.execute('BEGIN IMMEDIATE')
        prior = db.execute('SELECT count FROM story_transport_retry WHERE job_id=?',
                           (row['id'],)).fetchone()
        count = prior['count'] if prior else 0
        state = 'failed'
        synchronous_image_call = row['kind']=='film-reference' and error.trace_id.startswith('h3-image-')
        if not synchronous_image_call and count < len(STORY_RETRY_DELAYS):
            retry_at = time.time() + STORY_RETRY_DELAYS[count]
            db.execute('''INSERT INTO story_transport_retry(job_id,count,retry_at,trace_id)
                          VALUES (?,?,?,?) ON CONFLICT(job_id) DO UPDATE SET
                          count=excluded.count,retry_at=excluded.retry_at,trace_id=excluded.trace_id''',
                       (row['id'], count + 1, retry_at, error.trace_id))
            result.update(retry_at=retry_at, retry_count=count + 1)
            state = 'queued'
        db.execute('UPDATE jobs SET state=?,result=?,error=?,updated_at=? WHERE id=?',
                   (state, json_text(result), str(error), timestamp(), row['id']))


def defer_render(db, row, error):
    with db:
        db.execute('BEGIN IMMEDIATE')
        saved = db.execute('SELECT count FROM render_resume WHERE job_id=?', (row['id'],)).fetchone()
        count = saved['count'] if saved else 0
        result = {'signal':'h3_status_pending', 'comfy_id':error.identifier, 'gpu':row['assigned_gpu']}
        state = 'failed'
        if count < len(STORY_RETRY_DELAYS):
            retry_at = time.time() + STORY_RETRY_DELAYS[count]
            db.execute('''INSERT INTO render_resume(job_id,count,retry_at) VALUES (?,?,?)
                          ON CONFLICT(job_id) DO UPDATE SET count=excluded.count,retry_at=excluded.retry_at''',
                       (row['id'],count+1,retry_at))
            result.update(retry_at=retry_at, retry_count=count+1)
            state = 'running'
        db.execute('UPDATE jobs SET state=?,result=?,error=?,updated_at=? WHERE id=?',
                   (state,json_text(result),str(error),timestamp(),row['id']))


def production_revision():
    code=ROOT/'code'
    modules=(
        'scripts/dsw_film_agent.py','scripts/film_project.py','scripts/film_project_delivery.py',
        'scripts/film_coverage_edit.py',
        'scripts/film_production_checklist.py','scripts/film_delivery_cut.py','skills/film-production-checklist/SKILL.md',
        'scripts/film_style_review.py','scripts/render_film_foley.py','infinite_canvas/backend/novel_film.py',
        'infinite_canvas/backend/video_prompts.py',
        'infinite_canvas/backend/film_score.py','infinite_canvas/backend/rented_h3.py',
        'infinite_canvas/backend/film_speech.py','infinite_canvas/backend/film_cut_methods.py',
        'infinite_canvas/backend/media_segments.py','infinite_canvas/backend/film_voice_mix.py',
        'scripts/dsw_film_narration.py','scripts/film_sound_conform.py',
        'scripts/verify_dsw_film_dialogue.py','scripts/film_dialogue_equivalence.py',
        'scripts/film_captions.py','scripts/film_event_review.py','scripts/film_dialogue_local_repair.py',
        'infinite_canvas/backend/film_job_debug.py','infinite_canvas/backend/local_story_gateway.py',
        'infinite_canvas/backend/film_local_inference.py','infinite_canvas/backend/film_continuity_skill.py',
        'scripts/film_identity_lock.py','infinite_canvas/backend/h3_prompt.py',
        'scripts/film_creative_tools.py','scripts/film_art_transition.py','scripts/film_timeline_patch.py',
        'scripts/film_prop_insert.py','scripts/film_av_review.py',
        'infinite_canvas/backend/film_picture_splice.py','infinite_canvas/backend/film_brand_package.py',
        'scripts/film_director_notes.py','scripts/publish_film_screening.py',
        'infinite_canvas/backend/film_experience.json','skills/film-art-direction/references/verified-methods.json',
        'skills/film-art-direction/references/continuity-cases.json',
    )
    return sha256(json_text([*(fingerprint(code/name) for name in modules),
                            fingerprint(WORKSPACE/'media_harness_shared/model_routing.py'),
                            fingerprint(WORKSPACE/'media_harness_shared/media_io.py'),
                            fingerprint(WORKSPACE/'media_harness_shared/frames.py')]).encode()).hexdigest()


def work(db, lane, once, *, gpu=None):
    if lane == LEARNING_LANE:
        from film_case_learning import watch
        return watch(db,ROOT,personal_file,once=once)
    from local_story_gateway import StoryModelTimeout, StoryOutputFormat, StoryOutputLimit, StoryPolicyBlocked, StoryTransportError
    from render_h3_pilot import H3ExecutionFailed, H3ResumeRequired
    from film_project import Pending, Hold, wake_reference_dependencies
    from film_job_debug import capture

    runtime(lane, gpu)
    lock_name = f'{lane}-gpu{gpu}.lock' if gpu is not None else f'{lane}.lock'
    with (ROOT / lock_name).open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if lane == 'project':
            write_receipt(ROOT/'.project-worker.json',{'revision':production_revision(),'pid':os.getpid()})
        while True:
            if lane == 'project':
                wake_reference_dependencies(sys.modules[__name__],db)
            service = h3_queue_state(gpu) if gpu is not None else 'idle'
            ready = local_advice_ready(db) if lane == 'local-advice' else service != 'offline'
            row = claim(db, lane, gpu, accept_queued=service == 'idle') if ready else None
            if row is not None:
                out = ROOT / 'artifacts' / row['project'] / row['id']
                try:
                    out.mkdir(parents=True, exist_ok=True)
                    job_inputs=json.loads(row['inputs'])
                    prior=json.loads(row['result']) if row['result'] else {}
                    model_retry=prior.get('model_retry')
                    with capture(out,model_retry=model_retry) as trace:
                        if row['kind']!='film-project':
                            trace.record('start',step=row['kind'],inputs=job_inputs,
                                         dependencies=json.loads(row['dependencies']))
                        try:
                            result=execute(db,row,job_inputs,out)
                            if model_retry and not trace.model_retry_consumed:
                                raise StoryModelTimeout({**model_retry['original'],'attempt_state':'request_changed'})
                        except Hold as exc:
                            trace.record('confirmation',reason=str(exc),checkpoint=exc.result)
                            raise
                        except Pending:
                            raise
                        except (Exception,SystemExit) as exc:
                            trace.failure(exc)
                            raise
                        trace.record('complete',step=row['kind'],result=result)
                    if gpu is not None:
                        result['gpu'] = gpu
                    with db:
                        db.execute("UPDATE jobs SET state='completed',result=?,error=NULL,updated_at=? WHERE id=?",
                                   (json_text(result), timestamp(), row['id']))
                except Hold as exc:
                    with db:
                        db.execute("UPDATE jobs SET state='blocked',result=?,error=?,updated_at=? WHERE id=?",
                                   (json_text(exc.result),str(exc),timestamp(),row['id']))
                except Pending as exc:
                    with db:
                        db.execute("INSERT OR REPLACE INTO project_poll(job_id,retry_at) VALUES (?,?)",
                                   (row['id'],time.time()+4))
                        db.execute("UPDATE jobs SET state='queued',result=?,error=NULL,updated_at=? WHERE id=?",
                                   (json_text(exc.result),timestamp(),row['id']))
                except LocalAdviceCapacityLost as exc:
                    with db:
                        db.execute("UPDATE jobs SET state='queued',result=?,error=NULL,updated_at=? WHERE id=?",
                                   (json_text(exc.evidence),timestamp(),row['id']))
                    if not once:
                        time.sleep(LOCAL_ADVICE_POLL)
                except H3ResumeRequired as exc:
                    defer_render(db, row, exc)
                except H3ExecutionFailed as exc:
                    evidence = {'signal':'h3_execution_failed','comfy_id':exc.identifier,'error_type':exc.error_type}
                    with db:
                        db.execute("UPDATE jobs SET state='failed',result=?,error=?,updated_at=? WHERE id=?",
                                   (json_text(evidence),str(exc),timestamp(),row['id']))
                    follow = db.execute('''SELECT continuation.inputs FROM jobs review JOIN jobs continuation
                        ON json_extract(continuation.inputs,'$.review_id')=review.id
                        WHERE review.kind='review-shot' AND continuation.kind='continue-edit'
                        AND json_extract(review.inputs,'$.render_id')=? ORDER BY continuation.rowid LIMIT 1''',
                        (row['id'],)).fetchone()
                    if follow:
                        request=json.loads(follow['inputs'])
                        submit(db,{'kind':'route-rejection','project':row['project'],
                                   'inputs':{'rejected_id':row['id'],'fact':request['objective']}})

                except StoryModelTimeout as exc:
                    record_model_timeout(db,row,out,exc)
                except StoryTransportError as exc:
                    if row['kind'] in {'story-plan', 'repair-plan', 'review-shot', 'review-event', 'continue-edit', 'verify-edit', 'route-rejection', 'film-project', 'film-reference', 'film-checklist-brief', 'film-checklist-repair', 'film-narration', 'film-runtime-extension', 'film-debug', 'film-shot-reframe', 'film-tool-build', 'film-look-review', 'film-look-redesign', 'direct-cut', 'review-registered-join', 'revise-registered-join', 'media-tool-build', 'direct-creative-tool', 'film-director-captions', 'review-av', 'verify-timeline-patch', 'dialogue-equivalence', 'dialogue-local-repair'}:
                        defer_story_transport(db, row, out, exc)
                    else:
                        with db:
                            db.execute("UPDATE jobs SET state='failed',error=?,updated_at=? WHERE id=?",
                                       (str(exc), timestamp(), row['id']))
                except (StoryOutputFormat, StoryOutputLimit) as exc:
                    checkpoint = out / 'scene-planning.json'
                    signal = 'length' if isinstance(exc, StoryOutputLimit) else 'invalid_json'
                    result = {'trace_id': exc.trace_id, 'signal': signal, 'output_budget': exc.max_tokens}
                    if checkpoint.is_file():
                        result['artifact'] = str(checkpoint)
                    with db:
                        db.execute("UPDATE jobs SET state='failed',result=?,error=?,updated_at=? WHERE id=?",
                                   (json_text(result), str(exc), timestamp(), row['id']))
                except StoryPolicyBlocked as exc:
                    checkpoint = out / 'scene-planning.json'
                    result = {'trace_id': exc.trace_id, 'signal': exc.signal, 'planning': exc.checkpoint}
                    if checkpoint.is_file():
                        result['artifact'] = str(checkpoint)
                    with db:
                        db.execute("UPDATE jobs SET state='blocked',result=?,error=?,updated_at=? WHERE id=?",
                                   (json_text(result), str(exc), timestamp(), row['id']))
                except (Exception, SystemExit) as exc:
                    detail = f'{type(exc).__name__}: {exc}'[:600]
                    if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
                        log = exc.stderr.decode(errors='replace') if isinstance(exc.stderr, bytes) else exc.stderr
                        detail = log.strip()[-600:]
                    if row['kind'] in {'film-project','film-reference','film-mix','film-narration','film-runtime-extension','film-package','film-look-redesign'}:
                        from film_project import explain
                        receipt = out/'failure.json'
                        write_receipt(receipt, {**explain(sys.modules[__name__],row),'actual':detail,
                            'checkpoint':str(out/'project-state.json') if (out/'project-state.json').is_file() else None})
                    with db:
                        db.execute("UPDATE jobs SET state='failed',error=?,updated_at=? WHERE id=?",
                                   (detail, timestamp(), row['id']))
            if once:
                return
            if row is None:
                time.sleep(LOCAL_ADVICE_POLL if lane=='local-advice' else 2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('submit', help='Read a task JSON object from stdin.')
    commands.add_parser('start-film', help='Run a complete film project from one JSON submission.')
    commands.add_parser('start-shot-flow', help='Read one shot-to-edit request and register its dependent tasks.')
    decision = commands.add_parser('confirm-shot-route', help='Record a director decision from stdin.')
    decision.add_argument('id')
    recover = commands.add_parser('recover-story', help='Resume a story plan interrupted by output length.')
    recover.add_argument('id')
    tune = commands.add_parser('tune-review-tool')
    tune.add_argument('render_ids', nargs='+')
    source = commands.add_parser('timeline-source')
    source.add_argument('project')
    source.add_argument('sha256')
    availability = commands.add_parser('timeline-sources')
    availability.add_argument('project')
    editions=commands.add_parser('film-editions')
    editions.add_argument('project')
    attach = commands.add_parser('register-timeline')
    attach.add_argument('project')
    attach.add_argument('manifest')
    attach.add_argument('--edit-project')
    ingest = commands.add_parser('register-edit')
    ingest.add_argument('project')
    ingest.add_argument('media')
    ingest.add_argument('manifest')
    project = commands.add_parser('project-state')
    project.add_argument('project')
    checklist=commands.add_parser('film-checklist',help='Inspect the current production checklist and evidence links.')
    checklist.add_argument('id')
    reopen = commands.add_parser('resume-film-after-update')
    reopen.add_argument('id')
    resume = commands.add_parser('resume-story-outline')
    resume.add_argument('id')
    model_resume = commands.add_parser('resume-model-timeout',
        help='Resume the original task using an explicit choice bound to its timed-out request.')
    model_resume.add_argument('id')
    commands.add_parser('film-tools')
    commands.add_parser('film-mcp', help='List the MCP model and shared media tools and their stdio entry point.')
    diagnostics=commands.add_parser('job-debug')
    diagnostics.add_argument('id')
    diagnostics.add_argument('--job')
    diagnostics.add_argument('--path')
    diagnostics.add_argument('--offset',type=int,default=0)
    status = commands.add_parser('status')
    status.add_argument('id', nargs='?')
    commands.add_parser('gpu-status', help='Show the configured H3 queue slots.')
    focus = commands.add_parser('focus-film', help='Prioritize pending reels by original production ID.')
    focus.add_argument('ids', nargs='*')
    compact = commands.add_parser('compact-feature', help='Select a shorter cut within the original full-book production.')
    compact.add_argument('id')
    memory = commands.add_parser('experience', help='Read active experience and select reviewed methods.')
    memory.add_argument('stage', choices=sorted(film_experience.STAGES))
    memory.add_argument('--need', action='append', default=[])
    memory.add_argument('--condition', action='append', default=[])
    memory.add_argument('--project')
    memory.add_argument('--failure-mode', action='append', default=[])
    worker = commands.add_parser('work')
    worker.add_argument('lane', choices=sorted(set(LANES.values()) | set(PLANNING_LANES) | {LEARNING_LANE,INDEPENDENT_PLANNING,*REDESIGN_LANES}))
    worker.add_argument('--gpu', type=int, choices=sorted(H3_SLOTS))
    worker.add_argument('--once', action='store_true')
    args = parser.parse_args()
    if args.command == 'work' and (args.lane == VIDEO_LANE) != (args.gpu is not None):
        parser.error('视频 worker 需要指定已登记的 --gpu，其他 worker 不接受此参数。')
    if ROOT.resolve(strict=True) != ROOT or ROOT.stat().st_uid != os.getuid():
        raise PermissionError('Agent 须由 DSW 个人账号在其实际工作区启动。')
    os.umask(0o077)
    with closing(connection()) as db:
        if args.command in {'submit','start-film'}:
            runtime()
            request=json.load(sys.stdin)
            if args.command=='start-film':
                request={'project':request['project'],'kind':'film-project',
                         'inputs':{k:v for k,v in request.items() if k!='project'}}
            print(submit(db,request))
        elif args.command == 'confirm-shot-route':
            from film_rejection import confirm
            print(json_text(confirm(sys.modules[__name__], db, args.id, json.load(sys.stdin))))
        elif args.command == 'start-shot-flow':
            from film_continuation import start
            runtime()
            print(json_text(start(sys.modules[__name__], db, json.load(sys.stdin))))
        elif args.command == 'film-checklist':
            from film_project import job
            from film_production_checklist import snapshot
            production=job(db,args.id)
            if production['kind']!='film-project':
                parser.error('制作清单必须属于一版电影任务。')
            spec=json.loads(production['inputs'])
            output=ROOT/'artifacts'/production['project']/args.id
            ledger=output/'project-state.json'
            state=json.loads(ledger.read_text()) if ledger.is_file() else {}
            print(json_text(snapshot(db,production,spec,output,state)))
        elif args.command == 'compact-feature':
            from film_coverage_edit import request_cut
            print(request_cut(sys.modules[__name__],db,args.id))
        elif args.command == 'focus-film':
            from film_project import job
            if len(set(args.ids)) != len(args.ids) or any(
                    job(db, ident)['kind'] != 'film-project' for ident in args.ids):
                parser.error('排拍优先顺序须使用不同的原电影制作编号。')
            receipt={'productions':args.ids,'updated_at':timestamp()}
            write_receipt(ROOT/'video-focus.json',receipt)
            print(json_text(receipt))
        elif args.command == 'resume-model-timeout':
            print(json_text(resume_model_timeout(db,args.id,json.load(sys.stdin))))
        elif args.command == 'resume-film-after-update':
            from film_project import job
            with db:
                db.execute('BEGIN IMMEDIATE')
                row=job(db,args.id)
                if row['kind']!='film-project' or row['state'] not in {'blocked','failed'}:
                    parser.error('只接受有明确待修原因的电影项目。')
                out=ROOT/'artifacts'/row['project']/row['id']
                path=personal_file(out/'project-state.json')
                state=json.loads(path.read_text())
                revision=production_revision()
                receipt=ROOT/'.project-worker.json'
                worker=json.loads(receipt.read_text()) if receipt.is_file() else {}
                if worker.get('revision')!=revision or not Path(f"/proc/{worker.get('pid',0)}").exists():
                    parser.error('项目 worker 还没有加载本次已验证的版本。')
                markers=state.setdefault('deployment_resume',[])
                if revision in markers:
                    parser.error('本版处理程序已经复查过这个项目。')
                markers.append(revision)
                write_receipt(path,state)
                db.execute("UPDATE jobs SET state='queued',error=NULL,updated_at=? WHERE id=?",
                           (timestamp(),row['id']))
                db.execute('DELETE FROM project_poll WHERE job_id=?',(row['id'],))
            print(args.id)
        elif args.command == 'resume-story-outline':
            row = db.execute('SELECT * FROM jobs WHERE id=?', (args.id,)).fetchone()
            if (row is None or row['kind'] != 'story-plan' or row['state'] != 'failed'
                    or 'SceneWeave 2.0' not in (row['error'] or '')):
                parser.error('须使用已有原著提取结果、且在台本校验阶段失败的任务。')
            inputs = json.loads(row['inputs'])
            if inputs.get('outline_recovery_from'):
                parser.error('该任务已使用过一次台本校验恢复。')
            origin = ROOT / 'artifacts' / row['project'] / row['id'] / 'scene-planning.json'
            saved = json.loads(personal_file(origin).read_text())
            if not saved.get('source_outlines') or saved['source_sha256'] != fingerprint(personal_file(inputs['source'])):
                parser.error('已提取原著与当前输入不是同一份。')
            print(submit(db, {'project':row['project'], 'kind':'story-plan',
                             'inputs':{**inputs,'outline_recovery_from':str(origin)}}))
        elif args.command == 'recover-story':
            row = db.execute('SELECT * FROM jobs WHERE id=?', (args.id,)).fetchone()
            if not row or row['kind'] != 'story-plan' or row['state'] != 'failed' or '（length）' not in (row['error'] or ''):
                parser.error('只接受已确认因文本输出过长而失败的台本任务。')
            inputs = json.loads(row['inputs'])
            if inputs.get('recovery_of'):
                parser.error('台本已用过整单恢复，应查看分场回执。')
            if source_versions('story-plan', inputs) != inputs.get('source_versions'):
                parser.error('原著版本已变化。')
            checkpoint = json.loads((ROOT / 'artifacts' / row['project'] / row['id'] / 'progress.json').read_text())
            if checkpoint.get('message') != '正在梳理全书情节' or type(checkpoint.get('completed')) is not int:
                parser.error('旧任务没有可核对的原文提取断点。')
            start = {'stage': f"source_events:{checkpoint['completed'] + 1}",
                     'trace_id': 'historical-job:' + row['id'], 'output_budget': 5500}
            source = dict(inputs, recovery_of=row['id'], known_output_limit=start)
            print(submit(db, {'project': row['project'], 'kind': 'story-plan', 'inputs': source,
                              'dependencies': json.loads(row['dependencies'])}))
        elif args.command == 'tune-review-tool':
            runtime('picture')
            print(json.dumps(tune_review_tool(db, args.render_ids), ensure_ascii=False, indent=2))
        elif args.command == 'timeline-source':
            print(json.dumps(find_timeline_source(db, args.project, args.sha256), ensure_ascii=False))
        elif args.command == 'timeline-sources':
            _, manifest = load_timeline(args.project)
            print(json.dumps(timeline_sources(db, args.project, manifest), ensure_ascii=False))
        elif args.command == 'film-editions':
            folder=edit_state_path(args.project).parent/'editions'
            print(json_text([json.loads(path.read_text())['edition'] for path in sorted(folder.glob('*.json'))]))
        elif args.command == 'register-timeline':
            print(json.dumps(register_timeline(args.project, args.manifest, args.edit_project),
                             ensure_ascii=False, indent=2))
        elif args.command == 'register-edit':
            print(json.dumps(register_edit(db, args.project, args.media, args.manifest),
                             ensure_ascii=False, indent=2))
        elif args.command == 'project-state':
            print(json.dumps(project_state(db, args.project), ensure_ascii=False, indent=2))
        elif args.command == 'film-tools':
            from film_self_tools import tools
            print(json_text(tools(ROOT)))
        elif args.command == 'film-mcp':
            import film_local_model_mcp
            print(json_text({'command':sys.executable,
                             'args':['-E',str(Path(film_local_model_mcp.__file__).resolve()),'--root',str(ROOT)],
                             'tools':list(film_local_model_mcp.TOOLS.values())}))
        elif args.command == 'job-debug':
            from film_job_debug import index, read
            from film_project import job
            row=job(db,args.id)
            scope=(sys.modules[__name__],db,row['project'],row['id'],args.job or row['id'])
            print(json_text(read(*scope,args.path,args.offset) if args.path else index(*scope)))
        elif args.command == 'status':
            rows = (db.execute('SELECT * FROM jobs WHERE id=?', (args.id,)) if args.id else
                    db.execute('SELECT * FROM jobs ORDER BY rowid'))
            print(json.dumps([state_fields(row) for row in rows], ensure_ascii=False, indent=2))
        elif args.command == 'experience':
            with film_experience.applying(args.stage, needs=args.need, conditions=args.condition) as data:
                result = {**data, **film_experience.inventory(),
                          'production_cases': db.execute('SELECT count(*) FROM cases').fetchone()[0]}
                if args.project:
                    modes = failure_modes({'failure_modes':args.failure_mode})
                    from film_case_learning import lessons
                    result['related_cases'] = relevant_cases(db,args.project,modes)
                    result['learned_methods'] = lessons(db,args.project,modes)
                result['learning_status'] = dict(db.execute('SELECT scan,count(*) FROM film_case_learning GROUP BY scan'))
                print(json.dumps(result,ensure_ascii=False,indent=2))
        elif args.command == 'gpu-status':
            rows = db.execute("SELECT id, assigned_gpu FROM jobs WHERE lane='video' AND state='running'").fetchall()
            active = {row['assigned_gpu']: row['id'] for row in rows}
            queued = db.execute("SELECT count(*) FROM jobs WHERE lane='video' AND state='queued'").fetchone()[0]
            slots = [{'gpu': gpu, 'port': port, 'comfy': h3_queue_state(gpu), 'job': active.get(gpu)}
                     for gpu, port in H3_SLOTS.items()]
            print(json.dumps({'queued': queued, 'slots': slots}, indent=2))
        else:
            work(db, args.lane, args.once, gpu=args.gpu)


if __name__ == '__main__':
    main()
