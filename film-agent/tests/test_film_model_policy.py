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
