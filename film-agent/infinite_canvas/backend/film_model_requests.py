"""Bind a film model retry to the original request and persist the chosen result."""
from hashlib import sha256
import json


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
    from film_job_debug import save

    save('model-timeout-decision',receipt)
    raise StoryModelTimeout(receipt) from error


def run_model_request(request_sha256, primary, qwen=None):
    from film_job_debug import ACTIVE

    trace=ACTIVE.get()
    retry=getattr(trace,'model_retry',None)
    if not retry or retry['request_sha256']!=request_sha256:
        return primary()
    from film_edges import write_receipt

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
