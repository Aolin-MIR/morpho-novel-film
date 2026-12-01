"""Inspect and resume the original film when a blocked dependency has new proof."""
from argparse import ArgumentParser
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
import sys

sys.path.append("/mnt/AIRSSD/user_workspace/liaolin2")
from media_harness_shared.artifact_receipts import ArtifactMismatch, verify_artifact
from media_harness_shared.media_io import source_signature
from media_harness_shared.repair import automatic_recovery, case_digest, recovery_proof

JOB = re.compile(r"[0-9a-f]{24}")


def connection(root, *, write=False):
    mode = "rw" if write else "ro"
    db = sqlite3.connect((root / "queue.sqlite3").as_uri() + "?mode=" + mode, uri=True, timeout=15)
    db.row_factory = sqlite3.Row
    return db


def read(path):
    try:
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}


def status(db, root, ident, project=None, *, verify=verify_artifact):
    if not JOB.fullmatch(ident):
        raise ValueError("请选择原电影制作编号。")
    row = db.execute("""SELECT * FROM jobs WHERE id=? AND kind='film-project'""", (ident,)).fetchone()
    if row is None or (project is not None and project != row["project"]):
        raise ValueError("电影原任务与当前项目不符。")
    directory = root / "artifacts" / row["project"] / ident
    if directory.resolve() != directory or not directory.is_relative_to(root / "artifacts"):
        raise ValueError("电影状态文件不属于原项目。")

    ledger = read(directory / "project-state.json")
    hold = ledger.get("hold") or {}
    result = json.loads(row["result"] or "{}")
    paused = (root / "manual-queue-pause.json").exists()
    report = {"native_id": ident, "state": row["state"], "paused": paused,
              "reason": hold.get("reason") or row["error"] or result.get("stage", "")}
    if paused or row["state"] not in {"failed", "blocked"}:
        return report
    evidence = hold.get("evidence") or {}
    if not isinstance(evidence, dict):
        return report

    issues = []
    proof = []
    # The film project worker already handles these references in its own queue.
    native_references = set(result.get("awaited_references", ()))
    for label, issue in evidence.items():
        if not isinstance(issue, dict):
            continue
        actual = issue.get("actual")
        if isinstance(actual, list):
            actual = "；".join(str(item.get("actual") or item.get("reason") or item.get("transcript", ""))
                              for item in actual[:2] if isinstance(item, dict))
        if isinstance(actual, str) and actual:
            issues.append({"item": label, "stage": issue.get("step"), "reason": actual[:240]})
        dependency = issue.get("job")
        if not isinstance(dependency, str) or dependency in native_references:
            continue
        child = db.execute("""SELECT kind,updated_at,result FROM jobs
                             WHERE id=? AND project=? AND state='completed'""",
                           (dependency, row["project"])).fetchone()
        if not child or not child["result"]:
            continue
        try:
            changed_at = datetime.fromisoformat(child["updated_at"])
            held_at = datetime.fromisoformat(row["updated_at"])
            produced = json.loads(child["result"])
            if not isinstance(produced, dict):
                continue
            path = produced.get("artifact")
            digest = produced.get("artifact_sha256") or (produced.get("sha256") if child["kind"] == "render" else None)
            earlier = issue.get("result")
            prior_digest = (earlier.get("artifact_sha256") or earlier.get("sha256")) if isinstance(earlier, dict) else None
            if (not path or not digest or digest == prior_digest or changed_at < held_at
                    or changed_at == held_at and not prior_digest):
                continue
            verify(path, digest, root=directory.parent, reject_symlink=True)
        except (OSError, TypeError, ValueError):
            continue
        proof.append({"kind": "completed_dependency", "native_id": ident, "dependency": dependency, "sha256": digest})
    report["issues"] = issues[:8]
    if not proof:
        return report
    proof = recovery_proof(native_id=ident, failure=case_digest("film.project.hold", hold), evidence=proof)
    gate = automatic_recovery(state=row["state"], action="film", **proof)
    report.update(recovery_proof=proof, case=gate["action_sha256"])
    return report


def resume(db, root, ident, case):
    files = {}

    def bind_file(path, digest, *, root, reject_symlink):
        candidate = root / path
        signature = source_signature(candidate)
        verify_artifact(path, digest, root=root, reject_symlink=reject_symlink)
        if source_signature(candidate) != signature:
            raise ArtifactMismatch("电影依赖在核验期间已变化。")
        files[candidate, digest] = signature

    def unchanged(path, digest, *, root, reject_symlink):
        candidate = root / path
        if candidate.is_symlink() or files.get((candidate,digest)) != source_signature(candidate):
            raise ArtifactMismatch("电影依赖在派单期间已变化。")

    current = status(db, root, ident, verify=bind_file)
    if not case or current.get("case") != case:
        raise ValueError("原影片的依赖证据或队列状态已变化。")
    with db:
        db.execute("BEGIN IMMEDIATE")
        confirmed = status(db, root, ident, verify=unchanged)
        if confirmed.get("case") != case:
            raise ValueError("原影片的依赖证据或队列状态已变化。")
        if not active_worker(root):
            raise ValueError("原电影项目 worker 尚未在线。")
        db.execute("UPDATE jobs SET state='queued',error=NULL,updated_at=? WHERE id=?",
                   (datetime.now(timezone.utc).isoformat(timespec="seconds"), ident))
        db.execute("DELETE FROM project_poll WHERE job_id=?", (ident,))
    return {"state": "queued", "native_id": ident}


def active_worker(root):
    worker = read(root / ".project-worker.json")
    pid = worker.get("pid")
    if type(pid) is not int or pid <= 0:
        return False
    process = Path("/proc") / str(pid)
    try:
        command = (process / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")
        if len(command) < 4 or command[-2:] != [b"work", b"project"]:
            return False
        script = (process / "cwd").resolve(strict=True) / command[-3].decode()
        return script.resolve(strict=True) == root / "code/scripts/dsw_film_agent.py"
    except (OSError, UnicodeError):
        return False


def inspect(root, workspace):
    workspace = Path(workspace)
    parts = workspace.relative_to(root / "artifacts").parts
    if len(parts) != 2:
        raise ValueError("请绑定原影片任务目录。")
    project, ident = parts
    with closing(connection(root)) as db:
        return status(db, root, ident, project)


def main():
    args = ArgumentParser(description=__doc__)
    args.add_argument("--root", required=True, type=Path)
    args.add_argument("--resume", required=True)
    args.add_argument("--case", required=True)
    args = args.parse_args()
    root = args.root.resolve(strict=True)
    with closing(connection(root, write=True)) as db:
        print(json.dumps(resume(db, root, args.resume, args.case), ensure_ascii=False))


if __name__ == "__main__":
    main()
