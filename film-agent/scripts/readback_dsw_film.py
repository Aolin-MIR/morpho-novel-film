"""Copy a completed DSW film artifact to the local archive, without running film work here."""
import argparse
import fcntl
import os
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import re
from shlex import join
import subprocess
import sys
import time

REMOTE = '/mnt/AIRSSD/user_workspace/liaolin2/morpho-personal/film-agent'
CONTROL = os.environ.get('MORPHO_FILM_CONTROL_SOCKET',
                         f'/run/user/{os.getuid()}/morpho-film-studio/control')
SSH = ['ssh', '-n', '-S', CONTROL,
       '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=7', 'work_personal']

ARTIFACT_PATH = re.compile(r'[a-zA-Z0-9/_.-]+')


_DSW_PERSONAL = Path(REMOTE).parents[1]
_SHARED_SOURCE = _DSW_PERSONAL if _DSW_PERSONAL.is_dir() else Path(__file__).resolve().parents[3] / 'book-video-agent'
sys.path.insert(0, str(_SHARED_SOURCE))

from media_harness_shared.artifact_receipts import ArtifactMismatch, receive_artifact
from media_harness_shared.media_io import file_sha256 as checksum


def readback(identifier, destination, timeout):
    end = time.monotonic() + timeout
    consecutive_errors = 0
    while True:
        try:
            rows = json.loads(subprocess.check_output(
                [*SSH, 'python3', REMOTE + '/code/scripts/dsw_film_agent.py', 'status', identifier], timeout=18))
        except (OSError, subprocess.SubprocessError) as exc:
            consecutive_errors += 1
            if consecutive_errors >= 4 or time.monotonic() >= end:
                raise ConnectionError('DSW 归档连接暂时不可用。') from exc
        else:
            consecutive_errors = 0
            if len(rows) != 1:
                raise ValueError('DSW 未找到该任务。')
            job = rows[0]
            if job['state'] == 'completed':
                break
            if job['state'] in {'failed', 'blocked', 'withdrawn'}:
                raise RuntimeError(job['error'])
        if time.monotonic() >= end:
            raise TimeoutError('DSW 任务仍在运行，尚无完整产物。')
        time.sleep(min(8, max(0, end - time.monotonic())))

    digest = copy_completed(job, destination)
    copy_companion(job, destination)
    confirm_archive(identifier, digest, destination)
    return digest


def copy_completed(job, destination):
    try:
        identifier, kind, project = job['id'], job['kind'], job['project']
        result = job['result']
        source = result['artifact']
    except (KeyError, TypeError) as error:
        raise ValueError('归档回执缺少任务或产物信息。') from error
    if (not isinstance(identifier, str) or not re.fullmatch(r'[a-f0-9]{24}', identifier)
            or not isinstance(project, str) or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,62}', project)):
        raise ValueError('归档回执的任务或项目编号无效。')
    base = REMOTE + '/artifacts/' + project + '/' + identifier
    if (not isinstance(source, str) or PurePosixPath(source).parent != PurePosixPath(base)
            or not ARTIFACT_PATH.fullmatch(source)):
        raise ValueError('归档文件未位于本任务的产物目录。')
    expected = result.get('artifact_sha256')
    # Older shot reviews identify the reviewed VIDEO in sha256, not their JSON receipt.
    if expected is None and kind not in {'review-shot', 'expert-shot-review'}:
        expected = result.get('sha256')
    if expected is None:
        response = subprocess.check_output([*SSH, 'sha256sum', '--', source], timeout=30).decode().split()
        if not response:
            raise ValueError('DSW 未返回原文件指纹。')
        expected = response[0]

    def transfer(offset, stream):
        command = ['tail', '-c', f'+{offset + 1}', '--', source] if offset else ['cat', '--', source]
        subprocess.run([*SSH, *command], stdout=stream, check=True, timeout=180)

    try:
        return receive_artifact(destination, expected, transfer, resume=True)
    except ArtifactMismatch as error:
        raise ValueError(f'回传文件核验失败：{error}') from error


def confirm_archive(identifier, digest, path):
    stamp = json.dumps({'sha256': digest, 'filename': path.name}, ensure_ascii=False).encode()
    base = REMOTE + '/studio-data/received'
    remote = (f'umask 077; mkdir -p {base} && cat > {base}/{identifier}.part && '
              f'mv -T {base}/{identifier}.part {base}/{identifier}.json')
    subprocess.run([*[arg for arg in SSH if arg != '-n'], remote], input=stamp, check=True, timeout=18)


def existing_receipts(identifiers):
    """Read previous server acknowledgements in one connection on watcher restart."""
    script = """
import json, re, sys
from pathlib import Path
base = Path(sys.argv[1])
receipts = {}
for identifier in json.load(sys.stdin):
    if not re.fullmatch('[0-9a-f]{24}', identifier):
        continue
    try:
        entry = json.loads((base / (identifier + '.json')).read_text())
        if isinstance(entry, dict):
            receipts[identifier] = entry
    except (FileNotFoundError, json.JSONDecodeError):
        continue
print(json.dumps(receipts))
"""
    command = join(['python3', '-c', script, REMOTE + '/studio-data/received'])
    ssh = [arg for arg in SSH if arg != '-n']
    data = subprocess.check_output([*ssh, command], input=json.dumps(list(identifiers)).encode(), timeout=20)
    return json.loads(data)


def claim_manifest(path):
    directory = Path.home() / '.cache/morpho-film/manifest-locks'
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    key = sha256(os.fsencode(path)).hexdigest()
    handle = (directory / key).open('a')
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        raise RuntimeError(f'已有进程回传此清单 {path}') from None
    return handle


def register_target(targets, conflicts, identifier, destination):
    if identifier in conflicts:
        conflicts[identifier].add(destination)
        return
    previous = targets.get(identifier)
    if previous is not None and previous != destination:
        conflicts[identifier] = {previous, destination}
        del targets[identifier]
        return
    targets[identifier] = destination


def edge_readback_targets(rows, targets, conflicts):
    for job in rows:
        if job['kind'] != 'repair-edge' or job['state'] != 'completed' or job['id'] not in targets:
            continue
        destination = Path(targets[job['id']])
        for key, suffix in (('pickup_render', '-补镜.mp4'), ('pickup_review', '-补镜复核.json')):
            identifier = job['result'].get(key)
            if not identifier:
                continue
            if not re.fullmatch(r'[0-9a-f]{24}', identifier):
                raise ValueError('接点返修返回了无效的补镜任务。')
            proposed = str(destination.with_name(destination.stem + suffix))
            register_target(targets, conflicts, identifier, proposed)


def continuation_readback_targets(rows, targets, conflicts):
    for job in rows:
        if (job['kind'] not in {'continue-edit','prepare-edit','verify-edit','route-rejection'} or job['state'] != 'completed'
                or job['id'] not in targets or not job['result'].get('next_job')):
            continue
        child = job['result']['next_job']
        if not re.fullmatch(r'[0-9a-f]{24}', child):
            raise ValueError('续剪回执的后续任务编号无效。')
        target = Path(targets[job['id']])
        label = {'continue-edit':'分支','prepare-edit':'复验','verify-edit':'复修','route-rejection':'后续'}[job['kind']]
        if job['result'].get('state')=='evidence_pending':
            label='取证'
        ext = '.mp4' if job['result'].get('state')=='retry_queued' else '.json'
        next_path = str(target.with_name(f'{target.stem}-{label}{ext}'))
        register_target(targets, conflicts, child, next_path)


def copy_companion(job, path):
    result = job['result']
    if job['kind'] in {'route-rejection', 'review-event'}:
        for kind, clip in result.get('evidence_clips', {}).items():
            label = {'source':'源片证据','cut':'切点证据','event':'连续事件证据'}[kind]
            copy_completed({**job, 'result':{'artifact':clip['clip'],'artifact_sha256':clip['sha256']}},
                           path.with_name(f'{path.stem}-{label}.mp4'))
    if job['kind'] == 'film-project' or (job['kind'] == 'verify-edit' and result['state'] == 'verified_working_branch'):
        for key, digest in (('media','media_sha256'), ('edit_project','edit_project_sha256')):
            suffix = Path(result[key]).suffix
            copy_completed({**job, 'result':{'artifact':result[key],'artifact_sha256':result[digest]}},
                           path.with_suffix(suffix))
    if job['kind'] in {'film-prop-insert','film-prop-reframe'}:
        for key,digest,suffix in (('edit_project','edit_project_sha256','-剪辑工程.zip'),
                                  ('timeline','timeline_sha256','-时间线.json'),
                                  ('proof','proof_sha256','-换剪记录.json')):
            copy_completed({**job,'result':{'artifact':result[key],'artifact_sha256':result[digest]}},
                           path.with_name(path.stem+suffix))
    if job['kind'] in {'film-project','film-captions','film-prop-reframe'} and 'captions' in result:
        copy_completed({**job,'result':{'artifact':result['captions'],'artifact_sha256':result['captions_sha256']}},
                       path.with_suffix('.srt'))
    if job['kind'] == 'film-project' and 'quality_report' in result:
        copy_completed({**job, 'result': {'artifact': result['quality_report'],
                                        'artifact_sha256': result['quality_report_sha256']}},
                       path.with_name(path.stem + '-质量记录.json'))
    if job['kind'] in {'repair-edge','adapt-edge'} and result.get('candidate'):
        preview = path.with_name(path.stem + '-接点试看.mp4')
        copy_completed({**job, 'result': {'artifact': result['candidate'],
                                         'sha256': result['candidate_sha256']}}, preview)
    if job['kind'] == 'repair-edge' and result.get('continuous_evidence'):
        evidence = result['continuous_evidence']
        for side, label in (('left','出镜原声'),('right','入镜原声')):
            destination = path.with_name(path.stem + '-' + label + '.mp4')
            copy_completed({**job, 'result': {'artifact':evidence[side+'_clip'],
                                             'sha256':evidence[side+'_sha256']}}, destination)
    if job['kind'] == 'continuous-cut':
        context = path.with_name(path.stem + '-帧和保护区间.json')
        copy_completed({**job, 'result': {'artifact': result['context'],
                                         'sha256': result['context_sha256']}}, context)


def project_readback_targets(rows,targets,conflicts):
    for entry in rows:
        if entry['kind']!='film-project' or entry['id'] not in targets or not entry['result']:
            continue
        render_jobs=entry['result'].get('render_jobs')
        if render_jobs is None:
            continue
        if not isinstance(render_jobs,dict):
            print(entry['id'],'回传登记的 render_jobs 无效，核对该项目的回执',flush=True)
            continue
        destination=Path(targets[entry['id']]).parent/'镜头'
        for shot,ident in render_jobs.items():
            if not re.fullmatch(r'[a-zA-Z0-9_-]+',shot) or not isinstance(ident,str) or not re.fullmatch(r'[0-9a-f]{24}',ident):
                print(entry['id'],'回传镜头登记无效，继续检查其他镜头',shot,flush=True)
                continue
            register_target(targets,conflicts,ident,str(destination/f'{shot}-{ident[:8]}.mp4'))


def watch(manifest, timeout, directory=None):
    deadline = time.monotonic() + timeout if timeout is not None else None
    finished = set()
    terminal_reports = set()
    archive_conflicts = {}
    locks = {}
    receipts = None
    try:
        while deadline is None or time.monotonic() < deadline:
            paths = {manifest.resolve()} if manifest else set()
            if directory:
                paths.update(path.resolve() for path in directory.glob('*.json'))
            for path in locks.keys() - paths:
                locks.pop(path).close()
            targets = {}
            conflicts = {}
            for path in sorted(paths):
                if path not in locks:
                    locks[path] = claim_manifest(path)
                try:
                    entries = json.loads(path.read_text(encoding='utf-8'))
                except (OSError, json.JSONDecodeError) as exc:
                    print('暂时无法读取清单', path, exc, flush=True)
                    continue
                if not isinstance(entries, dict):
                    print('回传清单不是任务与路径的映射', path, flush=True)
                    continue
                for identifier, destination in entries.items():
                    if (not re.fullmatch(r'[0-9a-f]{24}', identifier)
                            or not isinstance(destination, str) or not Path(destination).is_absolute()):
                        print('回传任务或路径无效', path, identifier, flush=True)
                        continue
                    register_target(targets, conflicts, identifier, destination)
            if not targets and not conflicts:
                time.sleep(10)
                continue
            try:
                if receipts is None:
                    receipts = existing_receipts(targets)
                rows = json.loads(subprocess.check_output(
                    [*SSH, 'python3', REMOTE + '/code/scripts/dsw_film_agent.py', 'status'], timeout=20))
            except (OSError, subprocess.SubprocessError):
                time.sleep(10)
                continue
            edge_readback_targets(rows, targets, conflicts)
            continuation_readback_targets(rows, targets, conflicts)
            project_readback_targets(rows, targets, conflicts)
            for identifier, destinations in sorted(conflicts.items()):
                if archive_conflicts.get(identifier) != destinations:
                    print(identifier, '回传路径冲突，等待修改清单', *sorted(destinations), flush=True)
            archive_conflicts = conflicts
            # New takes get the disk and network before verifying old local files.
            for job in sorted(rows, key=lambda item: item['id'] in receipts):
                identifier = job['id']
                if identifier not in targets or (identifier, targets[identifier]) in finished:
                    continue
                if job['state'] == 'completed':
                    path = Path(targets[identifier])
                    try:
                        digest = copy_completed(job, path)
                        copy_companion(job, path)
                        receipt = {'sha256': digest, 'filename': path.name}
                        if receipts.get(identifier) != receipt:
                            confirm_archive(identifier, digest, path)
                            receipts[identifier] = receipt
                    except (OSError, subprocess.SubprocessError, ValueError) as exc:
                        print(identifier, 'readback retry', str(exc), flush=True)
                        continue
                    print(identifier, digest, str(path), flush=True)
                    finished.add((identifier, targets[identifier]))
                elif job['state'] in {'failed', 'blocked', 'withdrawn'}:
                    marker = (identifier, targets[identifier], job['state'], job['updated_at'])
                    if marker not in terminal_reports:
                        print(identifier, job['state'], job['error'], flush=True)
                        terminal_reports.add(marker)
            time.sleep(10)
    finally:
        for lock in locks.values():
            lock.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('job', nargs='?')
    parser.add_argument('destination', type=Path, nargs='?')
    watch_mode = parser.add_mutually_exclusive_group()
    watch_mode.add_argument('--watch-manifest', type=Path)
    watch_mode.add_argument('--manifest-directory', type=Path)
    parser.add_argument('--continuous', action='store_true')
    parser.add_argument('--wait', type=int, default=0, metavar='SECONDS')
    args = parser.parse_args()
    if args.watch_manifest or args.manifest_directory:
        if args.job or args.destination or (args.continuous and args.wait) or (not args.continuous and args.wait <= 0):
            parser.error('回传监听请选择 --continuous 或正数的 --wait。')
        if args.manifest_directory and not args.manifest_directory.is_dir():
            parser.error('回传清单目录不存在。')
        watch(args.watch_manifest, None if args.continuous else args.wait, args.manifest_directory)
        return
    if args.continuous:
        parser.error('--continuous 需要指定回传清单。')
    if not args.job or not args.destination or not re.fullmatch(r'[0-9a-f]{24}', args.job) or args.wait < 0:
        parser.error('任务 ID 或等待时长无效。')
    print(readback(args.job, args.destination, args.wait), flush=True)


if __name__ == '__main__':
    main()
