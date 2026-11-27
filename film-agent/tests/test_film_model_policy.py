"""Exercise model selection through the normal film tools without model costs."""
from base64 import b64encode
import json
from pathlib import Path
import sys

from media_harness_shared import model_policy, model_routing, qwen_mcp

FILM = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(FILM / 'scripts'), str(FILM / 'infinite_canvas' / 'backend')]

import film_local_inference
import film_local_model_mcp


def call(root, name, arguments):
    return film_local_model_mcp.rpc(root, {
        'id': 1, 'method': 'tools/call', 'params': {'name': name, 'arguments': arguments},
    })['result']


def test_qwen_uses_shared_receipt_and_requires_reason(tmp_path, monkeypatch):
    calls = []

    def request(model, messages, max_tokens, *, reason, on_route, **kwargs):
        calls.append((model, reason))
        on_route({'event': 'completed', 'model': model, 'reason': reason, 'response_id': 'synthetic'})
        return {'ok': True}

    monkeypatch.setattr(qwen_mcp, '_request_json', request)
    messages = [{'role': 'user', 'content': '只返回 JSON 对象。'}]
    failure = {'status': 504, 'body': {'error': {'code': 'upstream_timeout', 'message': 'timed out'}}}
    assert call(tmp_path, 'qwen_request', {'messages': messages})['isError']
    assert call(tmp_path, 'qwen_request', {'messages': messages, 'failure': failure})['isError']
    assert call(tmp_path, 'qwen_request', {'messages': messages, 'failure': {'status': 429}})['isError']
    assert not calls
    selected = call(tmp_path, 'qwen_request', {'messages': messages, 'failure': failure,
                    'decision': '上游已返回结束错误；按诊断需求选择文本模型继续。'})
    assert selected['isError'] is False
    assert selected['structuredContent']['result'] == {'ok': True}
    assert selected['structuredContent']['receipt']['reason'] == 'request_timeout'
    assert calls == [(model_routing.QWEN, 'request_timeout')]


def test_film_mcp_timeout_preserves_original_failure(tmp_path, monkeypatch):
    timeout = model_policy.ProviderFailure(504, {'error': {'code': 'upstream_timeout'}})

    def fail(model, messages, max_tokens, **kwargs):
        assert model == model_routing.LUNA
        raise timeout

    monkeypatch.setattr(model_routing, 'chat', fail)
    output = call(tmp_path, 'film_segment_draft', {'brief': '已确认范围', 'approved_material': '一把雨伞。'})
    assert output['isError']
    failure = output['structuredContent']['failure']
    assert failure['status'] == 504
    assert json.loads(failure['body']) == timeout.body
    assert output['structuredContent']['decision_guidance']['auto_dispatch'] is False


def test_safety_gate_preserves_modality(monkeypatch):
    production = []
    gates = []

    def luna(model, messages, max_tokens, *, on_route, **kwargs):
        production.append(messages)
        on_route({'model': model, 'reason': 'production'})
        return {'visible': True}

    def qwen(messages, max_tokens, *, purpose, on_route, **kwargs):
        gates.append(messages)
        assert purpose == 'safety_gate'
        on_route({'model': model_routing.QWEN, 'reason': purpose})
        return {'allowed': True}

    monkeypatch.setattr(model_routing, 'chat', luna)
    monkeypatch.setattr(qwen_mcp, 'qwen_request', qwen)
    image = b64encode(b'sample-jpeg').decode('ascii')
    result, receipt = film_local_inference.ask_safety('查看图片', 400, images=[image])
    assert result == {'visible': True}
    assert receipt['model'] == model_routing.LUNA
    assert production[0][-1]['content'][1]['image_url']['url'].endswith(image)
    assert not gates
    result, receipt = film_local_inference.ask_safety('做专项文本安全判断', 400)
    assert result == {'allowed': True}
    assert receipt['reason'] == 'safety_gate'
    assert len(gates) == 1


def test_dsw_content_rejection_remains_isolated(monkeypatch):
    import pytest
    from local_story_gateway import StoryPolicyBlocked, generate_json

    def failure(model, messages, max_tokens, *, on_route):
        on_route({'event': 'failed', 'model': model, 'trace_id': 'upstream-request'})
        raise model_policy.ProviderFailure(400, '{"error":{"code":"content_filter"}}')

    monkeypatch.setenv('MORPHO_STORY_RUNTIME', 'dsw-local')
    monkeypatch.setattr(model_routing, 'chat', failure)
    with pytest.raises(StoryPolicyBlocked) as error:
        generate_json('保留该已拒绝的请求', 1000)
    assert error.value.trace_id == 'upstream-request'
    assert error.value.signal == 'content_filter'


def test_timed_out_step_uses_approved_qwen_output_in_same_job(tmp_path, monkeypatch):
    import sqlite3

    import pytest
    import dsw_film_agent as agent
    from film_job_debug import capture
    from local_story_gateway import StoryModelTimeout, generate_json

    prompt = '返回 JSON {"plan":"镜号一"}。'
    original = 'c' * 24
    approval = {'action': 'choose_qwen', 'trace_id': 'original-trace', 'decision': '上游结束，改用共享的文本模型。'}
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    db.executescript(agent.DB_SCHEMA)
    with db:
        db.execute("INSERT INTO jobs(id,project,kind,lane,state,inputs,dependencies,updated_at) "
                   "VALUES(?,'sample','story-plan','planning','running','{}','[]','t')",(original,))
    monkeypatch.setenv('MORPHO_STORY_RUNTIME','dsw-local')
    primaries, choices = [], []

    def primary(model, messages, max_tokens, *, on_route):
        held = messages[-1]['content'] == prompt
        primaries.append(held)
        if held:
            on_route({'event':'failed','trace_id':'original-trace'})
            raise model_policy.ProviderFailure(504,{'error':{'code':'upstream_timeout'}})
        return {'plan':'other'}

    def qwen(messages, max_tokens, **kwargs):
        choices.append((messages,kwargs))
        kwargs['on_route']({'event':'completed','model':model_routing.QWEN,'trace_id':'qwen-trace'})
        return {'plan':'镜号一'}

    monkeypatch.setattr(model_routing,'chat',primary)
    monkeypatch.setattr(qwen_mcp,'qwen_request',qwen)
    with capture(tmp_path):
        with pytest.raises(StoryModelTimeout) as caught:
            generate_json(prompt,1000)
    row=db.execute('SELECT * FROM jobs').fetchone()
    agent.record_model_timeout(db,row,tmp_path,caught.value)
    assert agent.claim(db,'planning') is None
    assert db.execute('SELECT count(*) FROM story_transport_retry').fetchone()[0] == 0
    assert not choices and primaries == [True]
    with pytest.raises(ValueError):
        agent.resume_model_timeout(db,original,{**approval,'trace_id':'different-trace'})
    assert agent.resume_model_timeout(db,original,approval)['job_id'] == original
    row=agent.claim(db,'planning')
    assert row['id'] == original
    retry=json.loads(row['result'])['model_retry']
    with capture(tmp_path,model_retry=retry) as trace:
        assert generate_json('另外一个请求。',1000) == {'plan':'other'}
        assert not trace.model_retry_consumed and not choices
        assert generate_json(prompt,1000) == {'plan':'镜号一'}
        assert trace.model_retry_consumed
    assert choices[0][0][-1]['content'] == prompt
    assert choices[0][1]['failure']['trace_id'] == 'original-trace'
    assert choices[0][1]['decision'] == approval['decision']
    assert primaries == [True,False]
    with capture(tmp_path,model_retry=retry):
        assert generate_json(prompt,1000) == {'plan':'镜号一'}
    assert len(choices) == 1


def test_visual_timeout_retains_original_model_only(tmp_path, monkeypatch):
    import pytest
    from local_story_gateway import StoryModelTimeout

    def primary(model, messages, max_tokens, *, on_route):
        on_route({'event':'failed','trace_id':'visual-timeout'})
        raise TimeoutError('read timed out')

    monkeypatch.setattr(model_routing,'chat',primary)
    with pytest.raises(StoryModelTimeout) as caught:
        film_local_inference.ask('核对视觉证据。',1000,images=[b64encode(b'jpeg').decode()])
    assert caught.value.receipt['qwen_supported'] is False
    assert caught.value.receipt['guidance']['actions'] == ['check_original_receipt','continue_original_model']


def test_legacy_stream_timeout_never_silently_resends(monkeypatch):
    import httpx
    import pytest
    import local_story_gateway as gateway

    attempts = []

    def expire(payload, key, trace_id):
        attempts.append(trace_id)
        raise httpx.ReadTimeout('The streaming reply did not finish.')

    monkeypatch.setenv('MORPHO_STORY_RUNTIME','dsw')
    monkeypatch.setenv('LITELLM_API_KEY','synthetic-credential')
    monkeypatch.setenv('MORPHO_LOCAL_STORY_GATEWAY','1')
    monkeypatch.setattr(gateway,'_stream_json',expire)
    with pytest.raises(gateway.StoryModelTimeout) as caught:
        gateway.generate_json('原提示。',500)
    assert attempts == [caught.value.trace_id]
    assert caught.value.receipt['failure']['type'] == 'TimeoutError'


def test_started_job_can_finish_while_lazy_inference_import_uses_new_release(monkeypatch):
    from film_job_debug import ACTIVE

    old_trace = object()
    seen = []

    def primary(model, messages, max_tokens, *, on_route):
        seen.append(model)
        return {'valid': True}

    monkeypatch.setattr(model_routing,'chat',primary)
    token = ACTIVE.set(old_trace)
    try:
        answer,_ = film_local_inference.ask('核对参考图。',1000,images=[b64encode(b'jpeg').decode()])
    finally:
        ACTIVE.reset(token)
    assert answer == {'valid': True} and seen == [model_routing.LUNA]
