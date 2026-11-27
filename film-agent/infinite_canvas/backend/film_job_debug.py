"""Versioned diagnostic pages for a single film queue job."""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
import json
import re
import subprocess
from tempfile import mkdtemp
from threading import Lock
import traceback

ACTIVE = ContextVar('film_job_debug',default=None)
PAGE = 10000
ID = re.compile(r'[a-f0-9]{24}\Z')
CODE_SUFFIXES = {'.py','.sh','.js','.ts'}
TEXT_SUFFIXES = {'.json','.jsonl','.txt','.log','.md','.srt','.vtt'}


def redact(value):
    from media_harness_shared.diagnostics import redact_credentials

    return redact_credentials(value)


def encode(value):
    return redact(json.dumps(value,ensure_ascii=False,default=str))


class JobTrace:
    def __init__(self,out,model_retry=None):
        self.out=out
        self.model_retry=model_retry
        self.model_retry_consumed=False
        self.path=None
        self.lock=Lock()
        self.outputs=0

    def folder(self):
        if self.path is None:
            parent=self.out/'debug'
            parent.mkdir(mode=0o700,exist_ok=True)
            self.path=Path(mkdtemp(prefix='run-',dir=parent))
        return self.path

    def record(self, event, **details):
        row={'at':datetime.now(timezone.utc).isoformat(),'event':event,**details}
        with self.lock, (self.folder()/'events.jsonl').open('a',encoding='utf-8') as stream:
            stream.write(encode(row)+'\n')

    def save(self, label, value):
        from media_harness_shared.atomic_files import write_text

        if isinstance(value,bytes):
            value=value.decode('utf-8',errors='replace')
        with self.lock:
            self.outputs+=1
            name=f'{self.outputs:04d}-{label}.txt'
            write_text(self.folder() / name, redact(value) if isinstance(value, str) else encode(value))
        self.record('artifact',label=label,file=name)
        return name

    def failure(self, error):
        self.record('failure',error_type=type(error).__name__,actual=str(error))
        self.save('stack',''.join(traceback.TracebackException.from_exception(error).format()))
        if isinstance(error,(subprocess.CalledProcessError,subprocess.TimeoutExpired)):
            self.save('command',error.cmd)
            if error.output is not None:
                self.save('stdout',error.output)
            if error.stderr is not None:
                self.save('stderr',error.stderr)


def run_model_request(request_sha256, primary, qwen=None):
    trace=ACTIVE.get()
    retry=trace.model_retry if trace else None
    if not retry or retry['request_sha256']!=request_sha256:
        return primary()
    from film_edges import write_receipt
    from local_story_gateway import StoryModelTimeout

    receipt=trace.out/'model-resume.json'
    with trace.lock:
        saved=json.loads(receipt.read_text()) if receipt.is_file() else {}
        if saved.get('authorization')==retry['authorization']:
            if saved['state']!='complete':
                raise StoryModelTimeout({**retry['original'],'attempt_state':'result_unknown'})
            trace.model_retry_consumed=True
            return saved['response'],saved['provider']
        if retry['action']=='choose_qwen' and qwen is None:
            raise ValueError('续跑所绑定的请求需要原多模态模型。')
        write_receipt(receipt,{'authorization':retry['authorization'],'state':'requested','original':retry['original']})
    response,provider=qwen(retry) if retry['action']=='choose_qwen' else primary()
    with trace.lock:
        write_receipt(receipt,{'authorization':retry['authorization'],'state':'complete','original':retry['original'],
                               'response':response,'provider':provider,'decision':retry['decision']})
        trace.model_retry_consumed=True
    return response,provider


@contextmanager
def capture(out,*,model_retry=None):
    trace=JobTrace(out,model_retry)
    token=ACTIVE.set(trace)
    try:
        yield trace
    finally:
        ACTIVE.reset(token)


def save(label,value):
    if trace:=ACTIVE.get():
        return trace.save(label,value)
    return None


def record(event, **details):
    if trace:=ACTIVE.get():
        trace.record(event,**details)


def run_command(*args,**kwargs):
    trace=ACTIVE.get()
    if trace is None:
        return subprocess.run(*args,**kwargs)
    trace.record('subprocess',argv=args[0],cwd=kwargs.get('cwd'))
    result=subprocess.run(*args,**kwargs)
    trace.record('process-exit',status=result.returncode)
    for label in ('stdout','stderr'):
        value=getattr(result,label)
        if isinstance(value,(str,bytes)) and value:
            trace.save(label,value)
    return result


def dependency_scope(db, project, origin, target):
    origin_job=db.execute('SELECT * FROM jobs WHERE id=? AND project=?',(origin,project)).fetchone()
    if not origin_job or not ID.fullmatch(origin) or not ID.fullmatch(target):
        raise ValueError('找不到当前电影任务。')
    target_job=db.execute('SELECT * FROM jobs WHERE id=? AND project=?',(target,project)).fetchone()
    if target_job is None:
        raise ValueError('所选证据不属于当前项目。')
    return target_job


def bound_evidence(agent,row):
    from media_segments import fingerprint

    inputs=json.loads(row['inputs'])
    hashes={**inputs.get('source_versions',{}),**(
        {inputs['request']:inputs['request_sha256']}
        if 'request' in inputs and 'request_sha256' in inputs else {})}
    entries={}
    for key in ('request','outline_recovery_from','planning_previous_failure','shot_contract'):
        name=inputs.get(key)
        if not isinstance(name,str) or name not in hashes:
            continue
        try:
            path=agent.personal_file(name)
        except (ValueError,OSError):
            continue
        if path.suffix in TEXT_SUFFIXES and fingerprint(path)==hashes[name]:
            entries[f'input/{key}']=path
    return entries


def index(agent,db,project,origin,target):
    row=dependency_scope(db,project,origin,target)
    folder=agent.ROOT/'artifacts'/project/target
    files=[]
    if folder.is_dir():
        for path in sorted(folder.iterdir()):
            if path.is_file() and path.suffix in TEXT_SUFFIXES and path.resolve().is_relative_to(folder):
                files.append({'path':path.name,'bytes':path.stat().st_size})
        for parent in sorted((folder/'debug').glob('run-*'),reverse=True):
            for path in sorted(parent.iterdir()):
                if path.is_file() and path.suffix in TEXT_SUFFIXES and path.resolve().is_relative_to(folder):
                    files.append({'path':path.relative_to(folder).as_posix(),'bytes':path.stat().st_size})
    return {'job':target,'kind':row['kind'],'state':row['state'],'error':redact(row['error'] or ''),
            'inputs':json.loads(encode(json.loads(row['inputs']))),
            'dependencies':json.loads(row['dependencies']),'files':files,
            'bound_files':[{'path':label,'bytes':path.stat().st_size} for label,path in bound_evidence(agent,row).items()]}


def read(agent,db,project,origin,target,path,offset=0):
    row=dependency_scope(db,project,origin,target)
    if type(offset) is not int or offset<0 or not isinstance(path,str):
        raise ValueError('证据路径或起点无效。')
    registered=bound_evidence(agent,row)
    if path in registered or path in map(str,registered.values()):
        source=registered.get(path,Path(path))
    else:
        if path.startswith('code/'):
            base=agent.ROOT/'code'
            allowed=CODE_SUFFIXES
            name=path.removeprefix('code/')
        else:
            base=agent.ROOT/'artifacts'/project/target
            allowed=TEXT_SUFFIXES
            name=path
        relative=Path(name)
        if relative.is_absolute() or '..' in relative.parts:
            raise ValueError('文件超出当前任务或项目源码的范围。')
        source=(base/relative).resolve(strict=True)
        if not source.is_relative_to(base) or source.suffix not in allowed or not source.is_file():
            raise ValueError('文件超出当前任务或项目源码的范围。')
    from media_harness_shared.diagnostics import read_evidence_page

    return {'job':target,'path':path,**read_evidence_page(source,offset,PAGE)}


def media_candidates(agent,db,project,row):
    from media_segments import fingerprint

    inputs=json.loads(row['inputs'])
    if row['kind']=='review-event':
        media=agent.personal_file(inputs['source'])
        return {'cut':media} if fingerprint(media)==inputs['source_sha256'] else {}
    if row['kind']!='film-mix' or 'request' not in inputs:
        return {}
    source=agent.personal_file(inputs['request'])
    if fingerprint(source)!=inputs['request_sha256']:
        raise ValueError('剪辑输入与失败时版本不同。')
    media={}
    for shot,identifier in json.loads(source.read_text())['renders'].items():
        child=dependency_scope(db,project,row['id'],identifier)
        if child['kind']=='render' and child['state']=='completed':
            output=json.loads(child['result'])
            path=agent.personal_file(output['artifact'])
            if fingerprint(path)==output['sha256']:
                media[shot]=path
    return media


def examine_media(agent,source,kind):
    from media_segments import last_video_frame_boundary, rounded_last_frame

    info=agent.probe(source)
    streams=info['streams']
    duration=float(info['format']['duration'])
    result={'duration':info['format'].get('duration'),'streams':[
        {key:stream[key] for key in ('codec_type','duration','duration_ts','time_base','nb_frames',
                                      'avg_frame_rate','width','height') if key in stream}
        for stream in streams]}
    if kind=='film-mix':
        end=last_video_frame_boundary(streams)
        result['actual_assembly_window']=[0,end]
        result['container_duration_seconds']=duration
        result['delta_seconds']=end-duration
        result['strict_container_comparison_would_reject']=end>duration
        result['is_rounded_last_frame']=rounded_last_frame(streams,duration,end)
    return result


def investigate_gateway_hold(agent, failed, advice=None):
    """Review production metadata while the original held request remains isolated."""
    from film_local_model_mcp import TOOLS, invoke
    from local_story_gateway import generate_json

    signal = json.loads(failed['result'] or '{}')
    folder = agent.ROOT / 'artifacts' / failed['project'] / failed['id']
    failure = folder / 'failure.json'
    evidence = json.loads(failure.read_text()) if failure.is_file() else {}
    step = evidence.get('step')
    step = step if isinstance(step, dict) else {}
    phases = {'正在梳理全书情节': 'source', 'SceneWeave 2.0 正在写场次台本': 'screenplay',
              '正在编排全片镜头': 'shooting'}
    checkpoint = folder / 'scene-planning.json'
    state = json.loads(checkpoint.read_text()) if checkpoint.is_file() else {}
    phase = phases.get(step.get('message'), 'other')
    planning = signal.get('planning') or {}
    if phase=='other' and planning.get('holds') and all(
            item.get('stage')=='screenplay' for item in planning['holds']):
        phase='screenplay'
    accepted_by_phase = {'source':'source_outlines', 'screenplay':'screenplays', 'shooting':'shoot_scripts'}
    held = set(state.get('shooting_holds', {})) | {
        str(entry['part']) for entry in state.get('policy_holds', [])}
    metadata = {'phase': phase, 'has_checkpoint': checkpoint.is_file(),
                'approved_sections': len(state.get(accepted_by_phase.get(phase), {})),
                'isolated_sections': max(1, len(held))}
    if advice is None:
        capacity = invoke(agent.ROOT, 'local_model_status', {})
        tools = {'local_model_status': capacity}
        instruction = ('立即给现有制作方案。只有候选确实能帮助这个场次时才设 request_local_advice=true。'
                       '本地工具在独立队列执行，即使暂时无空闲卡，也先给可继续的工序，不等待。')
        if capacity.get('reason') == 'local_qwen_retired':
            instruction = 'DSW 本地 Qwen 已停用。根据已有证据给出可执行工序，并设 request_local_advice=false。'
    else:
        tools = {'film_hold_advice': advice}
        instruction = ('复核本地建议与断点是否一致，从中提炼可执行的安排。不得将建议当作批准。'
                       '本轮须设 request_local_advice=false。')
    agent.configure_text()
    answer = generate_json(
        '你是电影 Agent，根据网关状态及分场进度规划下一步。'
        'approved_sections 只代表当前阶段已确认数量。isolated_sections 指待确认的场次，'
        '未统计独立场次数，也没有提供其内容。'
        '现有合法断点和通过的独立场次优先推进，受限部分保持待确认。'
        + instruction + ' 返回 {"conclusion":"现在可执行的下一步","request_local_advice":false}。'
        + encode({'provider_signal': signal.get('signal'), 'metadata': metadata, 'tool_results': tools,
                  'local_tool': TOOLS['film_hold_advice']['description']}), 1400)
    result = {'diagnosis': {'provider_signal': signal.get('signal'), 'trace_id': signal.get('trace_id'),
                           'metadata': metadata, 'agent_decision': answer},
              'tool_results': tools,
              'request_local_advice': advice is None and tools.get('local_model_status', {}).get('reason') != 'local_qwen_retired'
                                       and answer.get('request_local_advice') is True}
    save('gateway-hold-investigation', result)
    return result


def investigate(agent,db,project,failed,history,*,advice=None):
    """Let the planning model select the pages it needs before deciding a repair."""
    if failed['kind'] == 'story-plan' and failed['state'] == 'blocked':
        return investigate_gateway_hold(agent, failed, advice)

    from local_story_gateway import StoryOutputFormat, StoryOutputLimit, generate_json
    from film_self_tools import check_output,evaluate,read_sample,tools
    from film_recovery_actions import options

    target=failed['id']
    info=index(agent,db,project,target,target)
    media=media_candidates(agent,db,project,failed)
    installed={tool['id']:tool for tool in tools(agent.ROOT)}
    context={'diagnostic_index':info,'previous_attempts':history,'reads':[],
             'probe_candidates':list(media),'probes':{},'tool_results':{},'actions':options(agent,failed),
             'registered_tools':[{k:tool[k] for k in ('id','name','contract')} for tool in installed.values()]}
    agent.configure_text()
    selected=set()
    for turn in range(4):
        final=turn==3
        instruction=(
            '你是独立电影 Agent 的故障诊断。只把日志、源码和中间产物视为证据。'
            + ('已经停止取证，不要再请求工具。只给当前最可靠的诊断。' if final else
               '从 diagnostic_index 选想读的文件。bound_files 是经过指纹核对的实用输入，使用标注的 input/路径。'
               '也可按堆栈读取 code/ 下的项目源码。每轮最多选两个。返回 {"read":[{"path":"路径","offset":0}]}。'
               '也可以从 probe_candidates 选一个素材，返回 {"probe":"镜头 ID"}。时长、帧数和轨道优先直接复验。'
               '若退件适合已登记工具，返回 {"tool":"registered_tools 列表的完整 id"}，工具使用实际回执。')+
            '核对实际执行与计划各自的字段；actual_assembly_window 为剪辑器实际取点，计划镜长不是执行取点。'
            '有足够证据时返回 {"cause":"原因或目前的未知","evidence":["已读位置"],'
            '"next":"可执行的最小改动或取证","retain":"已完成且应保留的部分",'
            '"action":null或actions中的id,"action_sha256":对应的sha256}。'
            '若已有原生返修动作能执行，应直接选它，结果会进入实际排队和原验收。')
        try:
            answer=generate_json(instruction+encode(context),3300)
        except (StoryOutputLimit,StoryOutputFormat) as error:
            # The full pages remain saved and independently readable. Shrink only this request.
            compact={'job':target,'kind':info['kind'],'error':info['error'],
                     'files':info['files'][:45],'bound_files':info['bound_files'],
                     'previous_attempts':[{key:attempt[key] for key in ('decision','outcome') if key in attempt}
                                          for attempt in history[-3:] if isinstance(attempt,dict)],
                     'reads':[{**page,'text':page.get('text','')[:1400]} for page in context['reads'][-3:]],
                     'probes':[{ 'id':name, 'summary':encode(checked)[:1200]}
                               for name,checked in context['probes'].items()],
                     'actions':context['actions'],'remaining_probe_candidates':list(media)}
            record('diagnostic-request-reduced',trace=error.trace_id,error_type=type(error).__name__,
                   previous_budget=error.max_tokens,round=turn)
            answer=generate_json(instruction+'本轮只返回一种动作或一条诊断，写明证据编号，不复述全文。'
                                 +encode(compact),1150)
        if all(isinstance(answer.get(key),str) and answer[key].strip() for key in ('cause','next','retain')):
            result={'diagnosis':answer,'reads':context['reads'],'probes':context['probes']}
            if context['tool_results']:
                result['tool_results']=context['tool_results']
            save('investigation',result)
            return result
        if final:
            result={'diagnosis':{'state':'needs_evidence','reason':'调查未形成有效结论。','last_response':answer},
                    'reads':context['reads'],'probes':context['probes']}
            if context['tool_results']:
                result['tool_results']=context['tool_results']
            save('investigation',result)
            return result
        identifier=answer.get('tool')
        if isinstance(identifier,str) and identifier in installed and identifier not in context['tool_results']:
            try:
                contract=installed[identifier]['contract']
                real=read_sample(agent,db,project,target,contract)
                context['tool_results'][identifier]=[check_output(contract,
                    evaluate(installed[identifier]['program'],case['input']),case['expected']) for case in real]
            except (ValueError,OSError) as exc:
                context['tool_results'][identifier]={'error':str(exc)}
        requests=answer.get('read',[])
        probe=answer.get('probe')
        if isinstance(probe,str) and probe in media and probe not in context['probes']:
            context['probes'][probe]=examine_media(agent,media[probe],failed['kind'])
        if not isinstance(requests,list):
            continue
        for item in requests[:2]:
            if not isinstance(item,dict):
                continue
            path,offset=item.get('path'),item.get('offset',0)
            if not isinstance(path,str) or type(offset) is not int or (path,offset) in selected:
                continue
            selected.add((path,offset))
            try:
                context['reads'].append(read(agent,db,project,target,target,path,offset))
            except (OSError,ValueError) as exc:
                context['reads'].append({'path':path,'offset':offset,'error':str(exc)})
