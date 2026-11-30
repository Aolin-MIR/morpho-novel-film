"""Decide whether a real native take can keep its spoken wording."""
import json
from pathlib import Path

from film_edges import write_receipt
from film_project import enqueue, job, result, verified
from film_speech import mandarin_word_match, normalized_words, speech_line_usable, speech_usable
from media_segments import fingerprint


PROMPT = (
    '你是本片的同期对白编辑。根据这一个已登记声音窗口的完整转写，判断能否原样保留这段表演。'
    '证据是自动转写。不要声称听过音频、看过口型或验证了声线。'
    '逐字相同不是要求。自然的换词、语序、口语省略、语气词或数字写法可以通过，'
    '前提是角色、对象、事实、否定、数值、承诺或拒绝，以及前后剧情需要的因果都不变。'
    '核对整段，从第一处发声到末尾。不能只因最后一句正确就忽略多出的无意义人声、句子或明显机械复读。'
    '如果多出像乱码的话、完整分句机械重复、关键内容变化或关键台词缺失，给 repair。'
    '如果无法区分识别错字与实说错词，且可能改变专名、事实或说话人，给 uncertain。'
    '把这几类与自然改述明确区分。根据证据决定可接受的差异，不能为了匹配参考擅自改写听录。'
    '返回 JSON {"decision":"accept|repair|uncertain","reason":"具体差异及是否影响剧情、为什么"}。\n'
)


def assess(agent, line, context):
    """Run the production text model only for a real lexical discrepancy."""
    if speech_line_usable(line):
        return line
    if line.get('expect_no_dialogue'):
        return line
    expected, transcript = line['expected'], line['transcript']
    if not normalized_words(expected):
        raise ValueError('语义判断需要台本登记的对白。')
    if not normalized_words(transcript):
        return {**line, 'semantic_review':{'decision':'uncertain','reason':'实际窗口没有可辨的转写。'}}
    from local_story_gateway import MODEL, generate_json

    agent.configure_text()
    answer = generate_json(PROMPT + agent.json_text({
        'expected':expected, 'transcript':transcript,
        'seconds':[line['start_seconds'],line['end_seconds']], 'context':context,
    }), 1100, model=MODEL)
    if (not isinstance(answer,dict) or set(answer)!={'decision','reason'}
            or answer['decision'] not in ('accept','repair','uncertain')
            or not isinstance(answer['reason'],str) or not answer['reason'].strip()):
        raise ValueError('Agent 的原声裁决缺少有效决定或理由。')
    return {**line, 'semantic_review':{**answer,'model':MODEL}}


def bind(db, project, inputs):
    required={'source_evidence','take','line','speaker','story'}
    if (not required<=inputs.keys() or inputs.keys()-required-{'native_evidence'}
            or any(not isinstance(inputs[key], str) for key in inputs)
            or not inputs['line'].strip() or len(inputs['line'])>600
            or len(inputs['speaker'])>160 or len(inputs['story'])>1200):
        raise ValueError('对白语义核对需要已登记镜头、原声证据、台词和剧情上下文。')
    take, evidence = (job(db, inputs[key]) for key in ('take','source_evidence'))
    if (take['project']!=project or take['state']!='completed'
            or (take['kind']!='render' and not (take['kind']=='dialogue-local-repair'
                                                and result(take).get('state')=='usable'))
            or (evidence['project'],evidence['kind'],evidence['state'])!=(project,'dialogue-evidence','completed')):
        raise ValueError('同期对白裁决须绑定同项目的已完成回片及转写。')
    if take['id'] not in json.loads(evidence['dependencies']):
        raise ValueError('原声转写须依赖当前拍摄任务。')
    dependency=[take['id'],evidence['id']]
    if identifier:=inputs.get('native_evidence'):
        audio=job(db,identifier)
        logged=json.loads(audio['inputs'])
        if ((audio['project'],audio['kind'],audio['state'])!=(project,'review-av','completed')
                or take['id'] not in json.loads(audio['dependencies'])
                or logged.get('review_model')!='native-av' or logged.get('source_sha256')!=result(take)['sha256']):
            raise ValueError('原声复核须对应当前镜头的真实音画。')
        dependency.append(identifier)
    return dependency


def execute(agent, db, row, inputs, out):
    bind(db, row['project'], inputs)
    take, evidence = (result(job(db,inputs[key])) for key in ('take','source_evidence'))
    media = verified(agent,take,digest='sha256')
    proof = json.loads(verified(agent,evidence).read_text())
    declared = json.loads(job(db,inputs['source_evidence'])['inputs'])
    if (agent.personal_file(declared['source'])!=media or len(proof['lines'])!=1
            or proof['lines'][0]['sha256']!=take['sha256']
            or proof['lines'][0]['expected']!=inputs['line']
            or proof['lines'][0].get('expect_no_dialogue')):
        raise ValueError('实际转写与当前镜头、台词或底片版本不符。')
    context={'speaker':inputs['speaker'],'story':inputs['story']}
    line=proof['lines'][0]
    if identifier:=inputs.get('native_evidence'):
        native=json.loads(verified(agent,result(job(db,identifier))).read_text())
        line=assess_native(agent,line,context,native,media)
    else:
        line=assess(agent,line,context)
    summary = {key:proof[key] for key in ('transcripts_exact','spoken_words_match','picture_review')}
    summary['semantic_decision'] = line.get('semantic_review',{}).get('decision')
    receipt = out/'dialogue-equivalence.json'
    write_receipt(receipt, {
        'lines':[line], **summary, 'take':inputs['take'],
        'source_evidence':inputs['source_evidence'], 'source_evidence_sha256':evidence['artifact_sha256'],
        'context':context, **({'native_evidence':identifier} if identifier else {}),
    })
    return {'artifact':str(receipt),'artifact_sha256':fingerprint(receipt),**summary}


def assess_native(agent, line, context, native, media):
    review=native['review']
    if (native['frames']!=[0,agent.frame_count(media)] or not native['provider'].get('native_audio_input')
            or native['source_sha256']!=line['sha256']):
        raise ValueError('原声复核必须覆盖同一底片的完整发声区间。')
    observation=review['observations'][0]
    heard=observation['heard'].strip()
    proof={'source_sha256':native['source_sha256'],'frames':native['frames'],
           'observations':review['observations'],'model':native['provider']['model']}
    faults={
        ('speaker','wrong'):'可辨的发声人不是指定角色。',
        ('sync','mismatch'):'可见口型与同段原声不一致。',
        ('readability','masked'):'可辨的遮蔽使这句关键信息听不清。',
    }
    failures=[reason for (field,value),reason in faults.items() if review[field]==value]
    if failures:
        return {**line,'native_review':proof,'semantic_review':{
            'decision':'repair','reason':' '.join([*failures,f"{observation['seconds']:.2f} 秒 {observation['seen']}",heard]).strip()}}
    if (not normalized_words(heard) or review['readability']!='clear'
            or review['speaker']!='clear' or review['sync'] not in {'consistent','not_visible'}):
        decision={'decision':'uncertain','reason':review['uncertain'] or '听录、发声人或同步仍缺有把握的证据。'}
        return {**line,'native_review':proof,'semantic_review':decision}
    match=mandarin_word_match(line['expected'],heard)
    candidate={**line,'native_review':proof,'asr_transcript':line['transcript'],'transcript':heard,
               'exact':match=='exact','word_match':match}
    if speech_line_usable(candidate):
        return {**candidate,'semantic_review':{'decision':'accept','reason':'完整原声词义与台本一致。'}}
    return assess(agent,candidate,{**context,'native_observations':review['observations']})


def queue_if_needed(agent, db, project, shot, take, speech, *, allow_native=True):
    if speech['kind']!='dialogue-evidence' or speech['state']!='completed' or speech_usable(result(speech)):
        return speech
    story = [shot.get('beat',''),shot.get('screen_action',''),shot.get('handoff','')]
    params={
        'source_evidence':speech['id'], 'take':take['id'], 'line':shot['dialogue'],
        'speaker':str(shot.get('dialogue_speaker') or '')[:160],
        'story':'\n'.join(value for value in story if isinstance(value,str))[:1200],
    }
    judged=job(db,enqueue(agent,db,project,'dialogue-equivalence',params))
    if judged['state']!='completed' or result(judged).get('semantic_decision')!='uncertain':
        return judged
    media=verified(agent,result(take),digest='sha256')
    frames=agent.frame_count(media)
    if not 0<frames<=288:
        return judged
    question=('核验整段实际原声。请把完整原语逐字写入第一条 observations 的 heard，包括多余发声、结巴、重复或漏词；'
              '任何词听不清就将第一条 heard 留空。用画面确认指定说话人和可见嘴部。如果同音词只能听出读音，按全句语境记录，同时说明不确定处。')
    checked=db.execute("""
        SELECT * FROM jobs
        WHERE project=? AND kind='review-av' AND json_extract(inputs,'$.source_sha256')=?
          AND json_extract(inputs,'$.review_model')='native-av'
          AND json_extract(inputs,'$.frames[0]')=0 AND json_extract(inputs,'$.frames[1]')=?
          AND json_extract(inputs,'$.expected_speaker')=? AND json_extract(inputs,'$.question')=?
          AND EXISTS (SELECT 1 FROM json_each(dependencies) WHERE value=?)
        ORDER BY state='completed' DESC, rowid LIMIT 1
    """,(project,result(take)['sha256'],frames,params['speaker'],question,take['id'])).fetchone()
    if checked is None and not allow_native:
        return judged
    if checked is None:
        checked=job(db,enqueue(agent,db,project,'review-av',{'source':str(media),'frames':[0,frames],
            'expected_speaker':params['speaker'],'review_model':'native-av','question':question},[take['id']]))
    review=checked['id']
    if checked['state']!='completed':
        return checked
    return job(db,enqueue(agent,db,project,'dialogue-equivalence',{**params,'native_evidence':review}))


def queue_local_repair(agent, db, production, shot, take, rejected):
    """Offer verified existing performances before ordering a replacement take."""
    contract=json.loads(take['inputs']).get('shot_contract')
    if take['kind']!='render' or not contract or Path(contract).parent.name!=production['id']:
        return None
    review_id=rejected['id']
    rows=db.execute("""
        SELECT e.id, e.inputs, e.result FROM jobs e JOIN jobs t ON t.id=json_extract(e.dependencies,'$[0]')
        WHERE e.project=? AND e.kind='dialogue-evidence' AND e.state='completed'
          AND json_array_length(e.dependencies)=1 AND t.kind='render' AND t.state='completed'
          AND t.id<>? AND instr(json_extract(t.inputs,'$.shot_contract'),?)>0
        ORDER BY e.rowid DESC
    """,(production['project'],take['id'],f"/{production['id']}/{shot['id']}-"))
    windows=[]
    for row in rows:
        if not speech_usable(result(row)):
            continue
        lines=json.loads(row['inputs'])['lines']
        if any(line['text']==shot['dialogue'] for line in lines):
            windows.append(row['id'])
            if len(windows)==8:
                break
    if not windows:
        return None
    return job(db,enqueue(agent,db,production['project'],'dialogue-local-repair',
                          {'production':production['id'],'shot':shot['id'],'rejection':review_id,
                           'window_evidence':windows}))
