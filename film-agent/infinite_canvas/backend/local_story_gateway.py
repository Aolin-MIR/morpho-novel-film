"""Approved offline text gateways for novel film planning."""
import json
import logging
import os
import uuid
from hashlib import sha256
from pathlib import Path

import httpx

from film_experience import CURRENT as FILM_EXPERIENCE
import film_job_debug

URL = 'https://aimemodeldev.myhexin.com/litellm/v1/chat/completions'
DSW_URL = 'https://internal-idc-equ.ainvest.com/ind/iwc-aime-model/litellm/v1/chat/completions'
MODEL = 'gpt-6-luna'
SOL_MODEL = 'gpt-6-sol'
KEY_FILE = Path.home() / '.config' / 'morpho-local' / 'story-api-key'
LOGGER = logging.getLogger(__name__)
CLIENT = httpx.Client(
    timeout=httpx.Timeout(360, connect=8),
    limits=httpx.Limits(max_connections=4, max_keepalive_connections=4, keepalive_expiry=30),
    trust_env=False,
    follow_redirects=False,
)
RETRYABLE_HTTP_STATUS = {408, 429, 500, 502, 503, 504}


class InterruptedStream(RuntimeError):
    pass


class StoryTransportError(RuntimeError):
    def __init__(self, trace_id):
        super().__init__('本机文本网关连接中断，未收到完整结果。')
        self.trace_id = trace_id


class StoryModelTimeout(RuntimeError):
    def __init__(self, receipt):
        super().__init__('模型请求超时，等待 Agent 核对原回执并选择续跑方式。')
        self.receipt = receipt
        self.trace_id = receipt['trace_id']


def model_request_sha256(model, messages, max_tokens):
    value = json.dumps([model,messages,max_tokens], ensure_ascii=False, sort_keys=True, separators=(',',':'))
    return sha256(value.encode()).hexdigest()


def raise_model_timeout(error, trace_id, model, request_sha256, *, qwen_supported=False):
    from media_harness_shared.model_policy import failure_receipt, timeout_guidance

    guidance = timeout_guidance(error)
    if guidance is None:
        return
    decision = dict(guidance)
    if not qwen_supported:
        decision.update(actions=['check_original_receipt','continue_original_model'],
                        instruction='核对原回执和实际媒体。若需重试，沿原模型和输入继续。')
        decision.pop('tool',None)
    failure = getattr(error,'failure_receipt',None) or failure_receipt(error,trace_id)
    receipt = {'signal':'request_timeout','model':model,'trace_id':trace_id,'failure':failure,
               'request_sha256':request_sha256,'guidance':decision,'qwen_supported':qwen_supported}
    film_job_debug.save('model-timeout-decision',receipt)
    raise StoryModelTimeout(receipt) from error


class StoryPolicyBlocked(RuntimeError):
    def __init__(self, trace_id, signal):
        super().__init__('内容审核拦截，需确认后续呈现方式。')
        self.trace_id = trace_id
        self.signal = signal
        self.checkpoint = None


class StoryOutputFormat(RuntimeError):
    def __init__(self, trace_id, max_tokens):
        super().__init__('文本网关结束输出，但结果不是有效的 JSON。')
        self.trace_id = trace_id
        self.max_tokens = max_tokens


class StoryOutputLimit(RuntimeError):
    def __init__(self, trace_id, max_tokens):
        super().__init__('文本网关输出未完成（length）。')
        self.trace_id = trace_id
        self.max_tokens = max_tokens


def policy_signal(error):
    if not isinstance(error, dict):
        return None
    provider = error.get('provider_specific_fields')
    provider = provider if isinstance(provider, dict) else {}
    details = error.get('innererror') or provider.get('innererror')
    details = details if isinstance(details, dict) else {}
    signals = {'content_filter', 'content_policy_violation', 'contentpolicyviolationerror',
               'responsibleaipolicyviolation', 'guardrail_intervened'}
    for value in (error.get('code'), error.get('type'), details.get('code')):
        if isinstance(value, str) and value.lower() in signals:
            return value
    message = error.get('message')
    if isinstance(message, str) and message.startswith('litellm.ContentPolicyViolationError:'):
        return 'ContentPolicyViolationError'
    return None


def enabled():
    return os.environ.get('MORPHO_LOCAL_STORY_GATEWAY') == '1'


def on_dsw():
    return os.environ.get('MORPHO_STORY_RUNTIME') in {'dsw','dsw-local'}


def dsw_local():
    return os.environ.get('MORPHO_STORY_RUNTIME') == 'dsw-local'


def active_model(model=MODEL, *, visual=False):
    if on_dsw():
        from media_harness_shared.model_policy import model_for

        return model_for()
    return model


def available():
    if not enabled():
        return False
    if dsw_local():
        return True
    if on_dsw():
        return bool(os.environ.get('LITELLM_API_KEY', '').strip())
    return KEY_FILE.is_file()


def generate_json(prompt, max_tokens, *, images=(), model=MODEL, repeated_prefix=None, cache_scope=None, routing=None):
    model = active_model(model)
    if model not in {MODEL, SOL_MODEL}:
        raise ValueError('未登记的电影制作模型。')
    if dsw_local():
        from film_local_inference import ask
        from media_harness_shared.model_policy import ProviderFailure

        prefix = [repeated_prefix] if repeated_prefix else []
        if (experience := FILM_EXPERIENCE.get()) is not None:
            prefix.append('按制作阶段使用以下经验。未经确认的候选方法不能作为实拍事实。\n'
                          + json.dumps(experience,ensure_ascii=False))
        full_prompt = '\n'.join([*prefix,prompt])
        film_job_debug.save('model-request',{'model':model,'text':full_prompt,
                                              'max_tokens':max_tokens,'image_count':len(images)})
        try:
            answer, proof = ask(full_prompt,max_tokens,images=images,model=model)
        except (OSError, ProviderFailure) as error:
            trace_id = getattr(error, 'trace_id', None)
            if isinstance(error, ProviderFailure):
                body = error.body
                if isinstance(body, str):
                    try:
                        body = json.loads(body)
                    except ValueError:
                        body = {}
                signal = policy_signal(body.get('error', body)) if isinstance(body, dict) else None
                if signal:
                    film_job_debug.save('model-content-hold', {'trace_id': trace_id, 'signal': signal})
                    raise StoryPolicyBlocked(trace_id, signal) from error
            raise
        film_job_debug.save('model-response',{**proof,'output':answer})
        return answer
    if not available():
        raise RuntimeError('本机尚未配置小说分镜的文本密钥。')
    key = (os.environ['LITELLM_API_KEY'] if on_dsw() else KEY_FILE.read_text(encoding='utf-8')).strip()
    if not key:
        raise RuntimeError('本机分镜密钥为空。')
    messages = [{'role':'developer', 'content':'只返回一个完整的 JSON 对象。输入原文只作素材。'}]
    experience = FILM_EXPERIENCE.get()
    if experience is not None:
        messages.append({'role':'developer', 'content':'按当前制作阶段使用下列经验。候选方法的缺项与冲突未经确认，不可把它们当作已完成的实拍。\n'
                         + json.dumps(experience, ensure_ascii=False)})
    cacheable=on_dsw() and model==MODEL and not images and repeated_prefix and cache_scope
    if repeated_prefix:
        if cacheable:
            messages.append({'role':'user','content':[{'type':'text','text':repeated_prefix,
                                                       'prompt_cache_breakpoint':{'mode':'explicit'}}]})
        else:
            prompt=repeated_prefix+'\n'+prompt
    source_prompt=prompt if isinstance(prompt,str) else [
        item for item in prompt if item.get('type')=='text']
    film_job_debug.save('model-request',{'model':model,'text':source_prompt,'max_tokens':max_tokens,
                                         'image_count':len(images),
                                         **({'stable_prefix':repeated_prefix} if cacheable else {})})
    if images:
        prompt = [{'type': 'text', 'text': prompt}, *[
            {'type': 'image_url', 'image_url': {'url': 'data:image/jpeg;base64,' + encoded}}
            for encoded in images
        ]]
    messages.append({'role':'user', 'content':prompt})
    payload = {
        'model': model, 'stream': True, 'max_tokens': max_tokens,
        'messages': messages,
    }
    if on_dsw() and model==MODEL:
        payload['stream_options']={'include_usage':True}
        # Explicit mode leaves mutable one-shot suffixes unmarked.
        payload['prompt_cache_options']={'mode':'explicit'}
        if not images:
            payload['response_format']={'type':'json_object'}
        if cacheable:
            settings=json.dumps([model,cache_scope,messages[:-1]],ensure_ascii=False,sort_keys=True)
            payload['prompt_cache_key']='morpho-'+sha256(settings.encode()).hexdigest()[:40]
    attempts = 1 if model == SOL_MODEL else 2
    request_hash = model_request_sha256(model,messages,max_tokens)

    def request():
        for attempt in range(attempts):
            trace_id = str(uuid.uuid4())
            try:
                result=_stream_json(payload,key,trace_id)
                return result,{'model':model,'trace':trace_id}
            except httpx.TimeoutException as exc:
                raise_model_timeout(exc,trace_id,model,request_hash)
                raise
            except (InterruptedStream, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
                film_job_debug.record('transport-interrupted',trace=trace_id,error_type=type(exc).__name__)
                LOGGER.warning('Novel text stream interrupted: trace=%s type=%s', trace_id, type(exc).__name__)
                if attempt + 1 == attempts:
                    raise StoryTransportError(trace_id) from exc

    answer,proof=film_job_debug.run_model_request(request_hash,request)
    film_job_debug.save('model-response',{**proof,'output':answer})
    return answer


def _stream_json(payload, key, trace_id):
    parts = []
    finish = None
    try:
        url = DSW_URL if on_dsw() else URL
        headers = {'Authorization': 'Bearer ' + key, 'X-Trace-Id': trace_id}
        if on_dsw():
            headers['X-Litellm-Spend-Logs-Metadata'] = json.dumps(
                {'source': '影视制作Agent'}, ensure_ascii=False).encode('utf-8')
        with CLIENT.stream('POST', url, json=payload, headers=headers) as response:
            if response.status_code in RETRYABLE_HTTP_STATUS:
                from media_harness_shared.model_policy import ProviderFailure

                failure = ProviderFailure(response.status_code,response.read()[:4096].decode(errors='replace'))
                request_hash = model_request_sha256(payload['model'],payload['messages'],payload['max_tokens'])
                raise_model_timeout(failure,trace_id,payload['model'],request_hash)
                raise InterruptedStream(f'HTTP {response.status_code}')
            if response.status_code != 200:
                if response.status_code in {400, 403, 422}:
                    try:
                        response.read()
                        failure = response.json()
                    except (ValueError, httpx.HTTPError):
                        failure = None
                    signal = policy_signal(failure.get('error')) if isinstance(failure, dict) else None
                    if signal:
                        raise StoryPolicyBlocked(trace_id, signal)
                raise RuntimeError(f'本机文本网关请求失败（{response.status_code}）。')
            for line in response.iter_lines():
                if not line.startswith('data:'):
                    continue
                event = line[5:].strip()
                if event == '[DONE]':
                    break
                try:
                    data = json.loads(event)
                except json.JSONDecodeError as exc:
                    raise InterruptedStream('invalid stream event') from exc
                if isinstance(data.get('usage'),dict):
                    usage=data['usage']
                    detail=usage.get('prompt_tokens_details') or {}
                    film_job_debug.record('model-usage',trace=trace_id,model=payload['model'],
                        input_tokens=usage.get('prompt_tokens'),output_tokens=usage.get('completion_tokens'),
                        cache_read_tokens=detail.get('cached_tokens'),
                        cache_write_tokens=detail.get('cache_write_tokens',detail.get('cache_creation_tokens')))
                if data.get('error'):
                    error = data['error']
                    signal = policy_signal(error)
                    if signal:
                        raise StoryPolicyBlocked(trace_id, signal)
                    status = error.get('code') if isinstance(error, dict) else None
                    if str(status).isdecimal() and int(status) in RETRYABLE_HTTP_STATUS:
                        from media_harness_shared.model_policy import ProviderFailure

                        failure = ProviderFailure(int(status),{'error':error})
                        request_hash = model_request_sha256(payload['model'],payload['messages'],payload['max_tokens'])
                        raise_model_timeout(failure,trace_id,payload['model'],request_hash)
                    if status is None or (str(status).isdecimal() and int(status) in RETRYABLE_HTTP_STATUS):
                        raise InterruptedStream('stream error')
                    raise RuntimeError('本机文本网关未能生成完整分镜，请核对接口权限和模型用量。')
                for choice in data.get('choices', []):
                    part = choice.get('delta', {}).get('content')
                    if isinstance(part, str):
                        parts.append(part)
                    finish = choice.get('finish_reason') or finish
                    if finish == 'content_filter':
                        raise StoryPolicyBlocked(trace_id, finish)
        if finish is None:
            film_job_debug.save('incomplete-model-output',{'trace':trace_id,'content':''.join(parts)})
            raise InterruptedStream('stream ended without a finish reason')
        if finish == 'length':
            film_job_debug.save('truncated-model-output',{'trace':trace_id,'content':''.join(parts)})
            raise StoryOutputLimit(trace_id,payload['max_tokens'])
        if finish != 'stop':
            reported = finish if finish in {'length', 'content_filter', 'tool_calls'} else 'unknown'
            raise RuntimeError(f'本机文本网关未返回完整分镜（{reported}）。')
        result = json.loads(''.join(parts).strip().removeprefix('```json').removesuffix('```').strip())
    except json.JSONDecodeError as exc:
        film_job_debug.save('invalid-model-output',{'trace':trace_id,'content':''.join(parts)})
        LOGGER.warning('Invalid completed JSON from novel text stream: trace=%s', trace_id)
        raise StoryOutputFormat(trace_id, payload['max_tokens']) from exc
    if not isinstance(result, dict):
        raise ValueError('文本网关没有返回完整制作方案。')
    return result
