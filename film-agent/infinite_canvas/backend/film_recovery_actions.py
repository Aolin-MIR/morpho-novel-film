"""Bind an agent's repair selection to the exact rejected film input."""

import json
from pathlib import Path

from film_edges import fingerprint


NATIVE_REPAIRS = {
    'film-narration': ('narration-repair-evidence.json', 'request_sha256',
                       '按实录拒收的字句和时间窗精炼，保留已录好内容，重新录制并检查时窗。'),
    'film-runtime-extension': ('runtime-repair-evidence.json', 'plan_sha256',
                               '按实际可播帧数及不通过的补镜重算缺口，用原片的因果和风格补镜。'),
}


def options(agent, failed):
    native = NATIVE_REPAIRS.get(failed['kind'])
    if not native or failed['state'] != 'failed':
        return []
    name, request_hash, purpose = native
    original = json.loads(failed['inputs'])
    path = agent.ROOT / 'artifacts' / failed['project'] / failed['id'] / name
    if not path.is_file():
        return []
    path = agent.personal_file(path)
    evidence = json.loads(path.read_text())
    if evidence['input_sha256'] != original[request_hash]:
        return []
    previous = original.get('repair_feedback', {}).get('case_sha256')
    if not evidence.get('case_sha256') or evidence['case_sha256'] == previous:
        return []
    return [{'id':'replay-native-stage', 'job':failed['id'], 'kind':failed['kind'],
             'evidence':str(path), 'sha256':fingerprint(path), 'case_sha256':evidence['case_sha256'],
             'purpose':purpose}]


def selected_inputs(agent, failed, decision):
    if decision.get('action') != 'replay-native-stage':
        return None
    available = options(agent, failed)
    if not available or decision.get('action_sha256') != available[0]['sha256']:
        raise ValueError('电影返修的输入或失败证据已变化，须重新调查。')
    action = available[0]
    original = json.loads(failed['inputs'])
    payload = {**original, 'repair_feedback':action}
    if failed['kind'] == 'film-narration':
        directory = Path(action['evidence']).parent
        if (directory / 'narration-input.json').is_file():
            payload['prior_recording_directory'] = str(directory)
    return action, payload


def feedback(agent, inputs, input_sha256):
    action = inputs.get('repair_feedback')
    if not action:
        return None
    path = agent.personal_file(action['evidence'])
    if fingerprint(path) != action['sha256']:
        raise ValueError('电影返修的实测证据已变动。')
    proof = json.loads(path.read_text())
    if proof['input_sha256'] != input_sha256 or proof['case_sha256'] != action['case_sha256']:
        raise ValueError('电影返修必须复验原来的台本或录音请求。')
    return proof
