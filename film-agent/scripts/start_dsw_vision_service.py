"""Serve Qwen's image and video inputs on a genuinely idle personal DSW GPU."""

import argparse
import base64
import fcntl
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
from tempfile import TemporaryDirectory
import time

from film_local_model_mcp import (
    MODEL, ToolUnavailable, child_environment, inventory, lease, request,
    stop_child, wait_for_engine,
)

ROOT = Path('/mnt/AIRSSD/user_workspace/liaolin2/morpho-personal/film-agent')
PORT = 18932
SHARED_CARD = 2
SHARED_START_LIMIT_MIB = 8192
MEDIA_LIMITS = {
    'image': {'count': 4, 'width': 768, 'height': 448},
    'video': {'count': 1, 'num_frames': 12, 'width': 768, 'height': 448},
}


def verify_snapshot():
    runtime = ROOT / 'local-model'
    engine = runtime / 'venv/bin/vllm'
    weights = runtime / 'weights' / MODEL.split('/')[-1]
    config = json.loads((weights / 'config.json').read_text())
    mapping = json.loads((weights / 'model.safetensors.index.json').read_text())['weight_map']
    shards = {weights / filename for filename in mapping.values()}
    if (not os.access(engine, os.X_OK) or not config.get('vision_config')
            or not config.get('quantization_config')
            or not any(name.startswith('visual.') or '.visual.' in name for name in mapping)
            or not shards or any(not shard.is_file() or shard.stat().st_size == 0 for shard in shards)
            or not all((weights / filename).is_file() for filename in (
                'tokenizer.json', 'preprocessor_config.json', 'video_preprocessor_config.json'))):
        raise ValueError('本机视觉权重、预处理配置或 vLLM 运行时不完整。')
    return engine, weights


def write_status(folder, state, **fields):
    data = {'state': state, 'model': MODEL, **fields}
    temporary = folder / 'status.tmp'
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n')
    temporary.replace(folder / 'status.json')
    print(json.dumps(data, ensure_ascii=False), flush=True)


def make_media(folder, ffmpeg):
    picture = folder / 'blue.png'
    video = folder / 'red-then-green.mp4'
    common = [ffmpeg, '-v', 'error', '-nostdin', '-y', '-filter_threads', '1']
    subprocess.run([*common, '-f', 'lavfi', '-i', 'color=blue:s=320x256',
                    '-frames:v', '1', '-threads', '1', str(picture)], check=True, timeout=20)
    subprocess.run([*common, '-filter_complex_threads', '1',
                    '-f', 'lavfi', '-i', 'color=red:s=320x256:r=12:d=2',
                    '-f', 'lavfi', '-i', 'color=green:s=320x256:r=12:d=2',
                    '-filter_complex', '[0:v][1:v]concat=n=2:v=1:a=0',
                    '-threads', '1', '-c:v', 'libx264', '-pix_fmt', 'yuv420p',
                    str(video)], check=True, timeout=20)
    return picture, video


def smoke_test(folder, key, ffmpeg):
    tests = (
        ('image', 'image/png', 'Identify the main color. Return only a JSON object with one field, color, in English.',
         {'color': 'blue'}),
        ('video', 'video/mp4', 'Identify the color in the first second and the color in the last second in order. '
         'Return only a JSON object with two fields, first and last, in English.',
         {'first': 'red', 'last': 'green'}),
    )
    proof = {}
    with TemporaryDirectory(prefix='vision-smoke-', dir=folder) as temp:
        media = make_media(Path(temp), ffmpeg)
        for (kind, mime, question, expected), path in zip(tests, media, strict=True):
            resource = f'data:{mime};base64,' + base64.b64encode(path.read_bytes()).decode('ascii')
            url = f'{kind}_url'
            payload = {
                'model': MODEL, 'temperature': 0, 'max_tokens': 256,
                'response_format': {'type': 'json_object'},
                'chat_template_kwargs': {'enable_thinking': False},
                'messages': [{'role': 'user', 'content': [
                    {'type': 'text', 'text': question},
                    {'type': url, url: {'url': resource}},
                ]}],
            }
            started = time.monotonic()
            answer = request(PORT, key, '/v1/chat/completions', payload=payload, timeout=300)
            reply = answer['choices'][0]
            actual = json.loads(reply['message']['content'])
            if reply['finish_reason'] != 'stop' or actual != expected:
                raise ValueError(f'{kind} 输出与可见证据不符：{actual!r}')
            proof[kind] = {'actual': actual, 'usage': answer.get('usage', {}),
                           'seconds': round(time.monotonic() - started, 2)}
    return proof


def start_on_available_gpu(engine, weights, folder, key, requested_gpu):
    with lease(ROOT):
        devices = inventory() if requested_gpu is None else inventory({requested_gpu})
        if requested_gpu == SHARED_CARD:
            card = next((item for item in devices
                         if 'H100' in item['name'] and item['used_mib'] <= SHARED_START_LIMIT_MIB), None)
        else:
            card = next((item for item in devices if item['idle']), None)
        utilization = '0.72' if requested_gpu is None else '0.60'
        if card is None:
            return None
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', PORT))
        args = [
            str(engine), 'serve', str(weights), '--served-model-name', MODEL,
            '--host', '127.0.0.1', '--port', str(PORT), '--max-model-len', '8192',
            '--max-num-seqs', '2', '--gpu-memory-utilization', utilization,
            '--enforce-eager', '--disable-log-requests', '--gdn-prefill-backend', 'triton',
            '--limit-mm-per-prompt', json.dumps(MEDIA_LIMITS),
            '--media-io-kwargs', json.dumps({'video': {'num_frames': 12}}),
        ]
        log = folder / 'vllm.log'
        env = {**child_environment(ROOT, card), 'VLLM_API_KEY': key,
               'VLLM_USE_FLASHINFER_SAMPLER': '0', 'VLLM_DEEP_GEMM_WARMUP': 'skip',
               'FLASHINFER_WORKSPACE_BASE': str(folder),
               'TRITON_CACHE_DIR': str(folder / 'triton-cache')}
        env['LD_LIBRARY_PATH'] = str(Path(env['CUDA_HOME']) / 'lib64')
        with log.open('a') as stream:
            process = subprocess.Popen(args, cwd=ROOT, env=env, start_new_session=True,
                                       stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT)
        try:
            write_status(folder, 'loading', gpu=card['index'], memory_fraction=float(utilization),
                         previous_used_mib=card['used_mib'])
            wait_for_engine(process, PORT, key, log, timeout=660)
        except BaseException:
            stop_child(process)
            raise
        return process, card['index']


def stop_by_signal(signum, _frame):
    raise SystemExit(128 + signum)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='Check files and idle cards without starting an engine.')
    parser.add_argument('--wait', action='store_true', help='Wait for the selected GPU policy to allow startup.')
    parser.add_argument('--gpu', type=int, choices=(SHARED_CARD, 4), help='Pin an explicitly approved GPU.')
    args = parser.parse_args()
    if ROOT.resolve(strict=True) != ROOT or ROOT.stat().st_uid != os.getuid():
        raise PermissionError('请从个人 DSW 项目工作区启动。')
    if (ROOT / 'vision-service' / 'local-qwen-retired').exists():
        parser.error('DSW 本地 Qwen 已停用，GPU 4 留给 H3 视频服务。')
    engine, weights = verify_snapshot()
    ffmpeg = ROOT.parents[1] / 'morpho-h3/cpu-edit/bin/ffmpeg'
    if not os.access(ffmpeg, os.X_OK):
        raise RuntimeError('需要 ffmpeg 制作图片与视频验收素材。')
    if args.check:
        devices = inventory({args.gpu}) if args.gpu is not None else inventory()
        print(json.dumps({'engine': str(engine), 'weights': str(weights), 'gpus': devices}, ensure_ascii=False))
        return

    os.umask(0o077)
    folder = ROOT / 'vision-service'
    folder.mkdir(mode=0o700, exist_ok=True)
    signal.signal(signal.SIGTERM, stop_by_signal)
    signal.signal(signal.SIGHUP, stop_by_signal)
    with (folder / 'service.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        key = secrets.token_urlsafe(24)
        process = None
        reported_waiting = False
        try:
            while process is None:
                try:
                    launch = start_on_available_gpu(engine, weights, folder, key, args.gpu)
                except ToolUnavailable as exc:
                    if exc.result['reason'] != 'local_model_in_use':
                        raise
                    launch = None
                if launch is not None:
                    process, gpu = launch
                    break
                if not reported_waiting:
                    if args.gpu == SHARED_CARD:
                        write_status(folder, 'waiting_for_gpu_capacity', gpu=args.gpu,
                                     max_preexisting_mib=SHARED_START_LIMIT_MIB)
                    else:
                        write_status(folder, 'waiting_for_idle_gpu',
                                     allowed_gpu_indices=[0, 1] if args.gpu is None else [args.gpu])
                    reported_waiting = True
                if not args.wait:
                    return
                time.sleep(15)
            write_status(folder, 'validating_media', gpu=gpu)
            proof = smoke_test(folder, key, ffmpeg)
            key_file = folder / 'api-key'
            key_file.write_text(key + '\n')
            try:
                write_status(folder, 'ready', gpu=gpu, address=f'http://127.0.0.1:{PORT}/v1',
                             modalities=['image', 'video'], verification=proof)
                code = process.wait()
                raise RuntimeError(f'视觉服务退出，状态码 {code}。')
            finally:
                key_file.unlink(missing_ok=True)
        except Exception as exc:
            diagnostics = exc.result if isinstance(exc, ToolUnavailable) else {'error': str(exc)}
            write_status(folder, 'failed', **{k: v for k, v in diagnostics.items() if k not in {'status', 'model'}})
            raise
        finally:
            if process is not None and process.poll() is None:
                stop_child(process)


if __name__ == '__main__':
    main()
