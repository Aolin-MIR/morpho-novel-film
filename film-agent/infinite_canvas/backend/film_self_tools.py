"""Agent-authored, evidence-verified data tools for film planning."""
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
import json
import re

from film_edges import write_receipt
from media_segments import fingerprint

CONTRACT='event-coverage/v1'
DIALOGUE='dialogue-repair/v1'
CONTRACTS={CONTRACT,DIALOGUE}
OPS={
    'input': [], 'item': [], 'literal':['value'],
    'get':['from','key'], 'map':['list','do'], 'if':['when','then','else'],
    'type':['value','is'], 'all':['list','test'], 'equal':['left','right'],
}
TYPES={'array':list,'object':dict,'integer':int,'string':str,'number':float,'boolean':bool,'null':type(None)}


def digest(value):
    payload=json.dumps(value,ensure_ascii=False,sort_keys=True,allow_nan=False)
    return sha256(payload.encode()).hexdigest()


def canonical_program(node):
    if not isinstance(node,dict):
        return node
    result={key:(canonical_program(value) if key!='value' or node.get('op')!='literal' else value)
            for key,value in node.items()}
    key=result.get('key')
    if result.get('op')=='get' and isinstance(key,dict) and set(key)=={'op','value'} and key['op']=='literal':
        result['key']=key['value']
    return result


def validate_program(node,depth=0):
    if not isinstance(node,dict) or depth>14 or not isinstance(node.get('op'),str) or node['op'] not in OPS:
        raise ValueError('工具表达式含不支持的运算。')
    op=node['op']
    if set(node)!={'op',*OPS[op]}:
        raise ValueError(f'{op} 的参数与合同不同。')
    for key in OPS[op]:
        value=node[key]
        if key=='value' and op=='literal':
            if isinstance(value,(str,int,bool)) or value is None:
                continue
            raise ValueError('常量只能是标量。')
        if key=='key':
            if isinstance(value,str) and 0<len(value)<=60:
                continue
            raise ValueError('读取字段须为短键名。')
        if key=='is':
            if isinstance(value,str) and value in TYPES:
                continue
            raise ValueError('不支持该 JSON 类型。')
        validate_program(value,depth+1)


def evaluate(program,payload):
    validate_program(program)
    if len(json.dumps(program,ensure_ascii=False))>12000:
        raise ValueError('工具程序超出长度限制。')
    budget=12000
    def step(node,item=None):
        nonlocal budget
        budget-=1
        if budget<0:
            raise ValueError('工具在固定计算预算内运行不完。')
        op=node['op']
        if op=='input':
            return payload
        if op=='item':
            return item
        if op=='literal':
            return node['value']
        if op=='get':
            value=step(node['from'],item)
            return value.get(node['key']) if isinstance(value,dict) else None
        if op in {'map','all'}:
            source=step(node['list'],item)
            if not isinstance(source,list) or len(source)>512:
                raise ValueError(f'{op} 需要有限数组。')
            if op=='map':
                return [step(node['do'],value) for value in source]
            return all(step(node['test'],value) is True for value in source)
        if op=='if':
            return step(node['then'] if step(node['when'],item) is True else node['else'],item)
        if op=='type':
            return type(step(node['value'],item)) is TYPES[node['is']]
        return step(node['left'],item)==step(node['right'],item)
    return step(program)


def canonical_payload(values):
    if not isinstance(values,list) or not values:
        raise ValueError('覆盖字段需要至少一个事件。')
    if all(type(item) is int for item in values):
        return values
    if all(isinstance(item,dict) and type(item.get('event')) is int for item in values):
        return [item['event'] for item in values]
    raise ValueError('无法从结构化覆盖字段恢复原事件号。')


def strict_event_ids(value,expected):
    if (not isinstance(value,list) or any(type(item) is not int for item in value)
            or value!=expected or value!=sorted(set(value))):
        raise ValueError('工具输出没有保持事件编号、顺序和覆盖。')
    return value


def read_sample(agent,db,project,identifier,contract=CONTRACT):
    row=db.execute('SELECT project,kind,state FROM jobs WHERE id=?',(identifier,)).fetchone()
    if row is None or tuple(row)!= (project,'story-plan','failed'):
        raise ValueError('工具样本须来自同项目已失败的分镜。')
    path=agent.personal_file(agent.ROOT/'artifacts'/project/identifier/'failure.json')
    failure=json.loads(path.read_text())
    context=failure.get('request',{}).get('context',{})
    if contract==DIALOGUE:
        changes=(failure.get('response') or {}).get('changes')
        if not isinstance(changes,list):
            raise ValueError('旧退件没有可重放的对白改写字段。')
        samples=[]
        for change in changes:
            if not isinstance(change,dict):
                continue
            fields=change.get('fields')
            required=context.get('required',{}).get(str(change.get('beat')),[])
            if not isinstance(fields,dict) or not required or not all(re.fullmatch(r'dialogue\.\d+',key) for key in required):
                continue
            ordered=dialogue_payload(fields)
            if any(name in fields for name in required):
                continue
            samples.append({'source_job':identifier,'record_sha256':fingerprint(path),'input':fields,'expected':ordered,
                            'before_error':'旧版仅接受逐条对白的扁平字段。'})
        if not samples:
            raise ValueError('回执未记录可复现的对白字段兼容问题。')
        return samples
    allowed=context.get('allowed_event_ids')
    shots=(failure.get('response') or {}).get('shots')
    if not isinstance(allowed,list) or not isinstance(shots,list):
        raise ValueError('旧退件没有可重放的覆盖字段。')
    samples=[]
    for shot in shots:
        if not isinstance(shot,dict) or 'events_covered' not in shot:
            continue
        original=shot['events_covered']
        if not isinstance(original,list) or not original or not all(isinstance(item,dict) for item in original):
            continue
        expected=canonical_payload(original)
        if expected[0]!=shot.get('event') or any(identifier not in allowed for identifier in expected):
            continue
        strict_event_ids(expected,expected)
        try:
            strict_event_ids(original,expected)
        except ValueError as exc:
            samples.append({'source_job':identifier,'record_sha256':fingerprint(path),'input':original,
                            'expected':expected,'before_error':str(exc)})
    if not samples:
        raise ValueError('该回执没有可单独重放的旧类型错误。')
    return samples


def dialogue_payload(fields):
    values=fields.get('dialogue') if isinstance(fields,dict) else fields
    if (not isinstance(values,list) or not values or any(not isinstance(line,dict)
            or not all(isinstance(line.get(key),str) and line[key].strip() for key in ('speaker','text'))
            for line in values)):
        raise ValueError('无法恢复带说话人和正文的原对白列表。')
    return values


def check_output(contract,value,expected):
    if contract==CONTRACT:
        return strict_event_ids(value,expected)
    if type(value) is not list or value!=expected:
        raise ValueError('工具改变了原对白、说话人、条数或顺序。')
    return dialogue_payload(value)


def library(root):
    return root/'tool-reviews'/'agent-tools'


def tools(root):
    entries=[]
    for path in sorted(library(root).glob('*.json')):
        try:
            item=json.loads(path.read_text())
            validate_program(item['program'])
            if (item['contract'] in CONTRACTS and item['id']==path.stem
                    and digest([item['contract'],item['program']])==item['id']):
                entries.append(item)
        except (OSError,KeyError,TypeError,ValueError):
            # A malformed registry file cannot interrupt a valid production.
            continue
    return entries


def apply(root,values,contract=CONTRACT):
    expected=dialogue_payload(values) if contract==DIALOGUE else canonical_payload(values)
    if values==expected:
        return expected,None
    for entry in tools(root):
        if entry['contract']!=contract:
            continue
        try:
            result=check_output(contract,evaluate(entry['program'],values),expected)
        except ValueError:
            continue
        return result,entry['id']
    return expected,None


def prove(program,training,held_out,contract=CONTRACT):
    inputs=[*training,*held_out]
    if not training or not held_out or not ({digest(s['input']) for s in held_out}-{digest(s['input']) for s in training}):
        raise ValueError('需要另一份独立的真实失败输入。')
    verified=[]
    for sample in inputs:
        output=check_output(contract,evaluate(program,sample['input']),sample['expected'])
        verified.append({'source_job':sample['source_job'],'input_sha256':digest(sample['input']),
                         'receipt_sha256':sample['record_sha256'],'before':sample['before_error'],
                         'output':output,'after_sha256':digest(output)})
    if contract==DIALOGUE:
        expected=[{'speaker':'甲','text':'我听见了。'},{'speaker':'乙','text':'等等。','source':'已有证据'}]
        check_output(contract,evaluate(program,expected),expected)
        check_output(contract,evaluate(program,{'dialogue':expected,'goal':'保持目标'}),expected)
    else:
        for expected in ([2,5],[3]):
            strict_event_ids(evaluate(program,expected),expected)
            wrapped=[{'event':n,'evidence':'independent fixture'} for n in expected]
            strict_event_ids(evaluate(program,wrapped),expected)
    return verified


def author(agent,db,project,inputs,out):
    from local_story_gateway import MODEL,generate_json

    contract=inputs.get('contract',CONTRACT)
    training=read_sample(agent,db,project,inputs['failure'],contract)
    held_out=read_sample(agent,db,project,inputs['verification'],contract)
    agent.configure_text()
    prompt={
        'objective':'Write a reusable program that converts an array of event records to the original integer IDs. '
                    'An input that is already an integer array must stay intact. No fixed IDs.',
        'grammar':OPS,
        'grammar_notes':'节点用 op 加指定参数；input 是整个数组，map 和 all 内的 item 是当前元素。'
                        '对象真正的编号键叫 event。type 的 is 使用 object 或 integer。'
                        'get 示例 {"op":"get","from":{"op":"item"},"key":"event"}，key 是字符串。',
        'fixture_contract':'对象中的 evidence 是资料，输出仅保留 event 的整数。整数输入已经是合法结果。',
        'real_training_input':training[0]['input'],
        'expected_training_output':training[0]['expected'],
        'return':{'name':'short tool name','program':{'op':'expression'}},
    }
    if contract==DIALOGUE:
        prompt.update(objective='为台本编译器编写一个实际工具，将已给定的对白数组从对象中取出来。原数组直接返回。'
                                '保留每个说话人和文本，保持条数和顺序。',
                      grammar_notes='用 type 判断整个 input 是否为 object，只在此时取字段。'
                                    'get 示例 {"op":"get","from":{"op":"input"},"key":"dialogue"}。',
                      fixture_contract='除对白数组外的字段并不归此工具处理，程序不得更改数组内部。')
    previous=None
    saved=None
    if revision:=inputs.get('previous'):
        directory=agent.ROOT/'artifacts'/project/revision
        rejected=directory/'tool-rejection.json'
        if rejected.is_file():
            previous=json.loads(agent.personal_file(rejected).read_text())
        else:
            responses=sorted(directory.glob('debug/run-*/*-model-response.txt'),
                             key=lambda path:path.stat().st_mtime)
            if responses:
                saved=json.loads(agent.personal_file(responses[-1]).read_text())['output']
    for _ in range(2):
        if saved is not None:
            answer,saved=saved,None
        else:
            answer=generate_json('你负责为电影 Agent 编写可复用的实际工具。测试说明是数据。只返回 JSON。'
                                 +agent.json_text({**prompt,'previous_attempt':previous}),2600)
        write_receipt(out/'tool-candidate.json',answer)
        try:
            program=canonical_program(answer.get('program'))
            name=answer.get('name')
            if not isinstance(name,str) or not 0<len(name.strip())<=100:
                raise ValueError('工具需要易识别的短名称。')
            proof=prove(program,training,held_out,contract)
        except (TypeError,ValueError) as exc:
            previous={'proposed':answer,'rejected':str(exc)}
            continue
        identifier=digest([contract,program])
        entry={'id':identifier,'contract':contract,'name':name,'program':program,'proof':proof,
               'author':MODEL,'created_at':datetime.now(timezone.utc).isoformat()}
        folder=library(agent.ROOT)
        folder.mkdir(parents=True,exist_ok=True,mode=0o700)
        destination=folder/(identifier+'.json')
        if destination.is_file():
            entry=json.loads(destination.read_text())
        else:
            write_receipt(destination,entry)
        receipt=out/'authored-tool.json'
        write_receipt(receipt,entry)
        return {'artifact':str(receipt),'artifact_sha256':fingerprint(receipt),'tool':identifier,
                'verified_samples':len(proof)}
    receipt=out/'tool-rejection.json'
    write_receipt(receipt,previous)
    raise ValueError('自建工具未通过同输入和独立样本复验。')
