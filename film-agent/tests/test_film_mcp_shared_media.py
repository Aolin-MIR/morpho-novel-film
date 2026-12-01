"""Check the existing film MCP's scope and compatibility with shared media tools."""

from pathlib import Path
import sys

import pytest


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import film_local_model_mcp as film_mcp


@pytest.fixture
def root(tmp_path):
    workspace = tmp_path / "morpho-personal" / "film-agent"
    (workspace / "artifacts" / "sample").mkdir(parents=True)
    (workspace.parent / "projects" / "second").mkdir(parents=True)
    return workspace


def rpc(root, name, arguments):
    return film_mcp.rpc(root, {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    })["result"]


def forbid_model(*args, **kwargs):
    pytest.fail("Shared media tools must not acquire the local Qwen lease")


def test_existing_mcp_lists_case_and_media_tools(root):
    result = film_mcp.rpc(root, {"method": "tools/list", "id": 1})["result"]
    by_name = {row["name"]: row for row in result["tools"]}
    assert set(by_name) == {
        "local_model_status", "film_segment_draft", "film_hold_advice",
        "check_tts", "probe_audio", "search_audio_library", "audition_audio_library",
        "film_aesthetics", "image_aesthetics", "qwen_request",
        "research_recent_trends", "project_recovery_status", "find_task_files", "read_task_file", "inspect_task_media", film_mcp.image_cutout.TOOL,
        "search_materials", "use_reference_image", "submit_illustration_job", "illustration_job_status",
    }
    assert by_name["check_tts"]["inputSchema"]["required"] == ["workspace", "audio", "expected"]
    assert by_name["check_tts"]["inputSchema"]["properties"]["gpu"] == (
        film_mcp.mcp_media.TTS_SCHEMA["properties"]["gpu"]
    )
    assert by_name["film_hold_advice"]["inputSchema"]["properties"] == film_mcp.HOLD_FIELDS


@pytest.mark.parametrize("workspace", ("artifacts/sample", "morpho-project", "film-task"))
def test_tts_passes_real_workspace_and_optional_fields_to_shared_contract(root, monkeypatch, workspace):
    account_project = root.parent / "projects" / "second"
    if workspace == "film-task":
        workspace = "artifacts/sample/" + "a"*24
        (root / workspace).mkdir()
    scope = account_project if workspace == "morpho-project" else root / workspace
    selected = str(scope) if workspace == "morpho-project" else workspace
    evidence = {"review": {"recommendation": "retry", "optimization": {"target": "asr"}}}

    def check(bound_workspace, *, audio, expected, end, gpu):
        assert bound_workspace == scope
        assert (audio, expected, end, gpu) == ("voice.wav", "请重听这一段。", 5.2, None)
        return evidence

    monkeypatch.setattr(film_mcp, "lease", forbid_model)
    monkeypatch.setattr(film_mcp.mcp_media, "tts_for_workspace", check)
    result = rpc(root, "check_tts", {"workspace": selected, "audio": "voice.wav",
                                    "expected": "请重听这一段。", "end": 5.2, "gpu": None})
    assert result["isError"] is False
    assert result["structuredContent"] == {"result": evidence}


@pytest.mark.parametrize("override", [False, True])
def test_search_and_audition_keep_films_licensed_catalogue(root, monkeypatch, override):
    from media_harness_shared import audio_library
    from film_shared_foley import candidates, resolve

    calls = []
    registered = root.parents[1] / ("custom-catalogue" if override else "audio_drama")
    registered.mkdir()
    if override:
        monkeypatch.setenv("FILM_AUDIO_DRAMA_ROOT", str(registered))
    else:
        monkeypatch.delenv("FILM_AUDIO_DRAMA_ROOT", raising=False)
    monkeypatch.setenv("MORPHO_STORY_RUNTIME", "dsw-local")
    recording = registered / "sound.wav"
    recording.write_bytes(b"licensed recording")
    asset = {"id": "sound-1", "path": str(recording), "duration_s": 2, "license": "CC0-1.0"}

    def read(catalogue, *, kind, query, asset_id, limit, licensed, timeout, run):
        assert licensed is True
        calls.append((catalogue, kind, query, asset_id, timeout))
        return {"asset": asset} if asset_id else {"assets": [asset]}

    def audition(workspace, kind, record, roots, seconds, offset):
        assert (workspace, kind, record, roots) == (
            root / "artifacts" / "sample", "sound", asset, (registered,),
        )
        return {"audio": str(workspace / "audio-auditions" / "sound-1.wav")}

    monkeypatch.setattr(film_mcp, "lease", forbid_model)
    monkeypatch.setattr(audio_library, "catalogue_request", read)
    monkeypatch.setattr(audio_library, "audition_recording", audition)
    assert rpc(root, "search_audio_library", {"kind": "sound", "query": "开门"})["isError"] is False
    assert rpc(root, "audition_audio_library", {
        "workspace": "artifacts/sample", "kind": "sound", "asset_id": "sound-1",
    })["isError"] is False
    if override:
        assert resolve("readify-foley:sound-1", 0.1)[0] == recording
        assert calls[-1] == (registered, "sound", "", "sound-1", 12)
        source_description = "木" * 240
        assert "readify-foley:sound-1" in candidates(source_description)
        assert calls[-1] == (registered, "sound", source_description, "", 12)
        too_long = rpc(root, "search_audio_library", {"kind": "sound", "query": source_description})
        assert too_long["isError"] is True
    assert calls[:2] == [(registered, "sound", "开门", "", 35),
                         (registered, "sound", "", "sound-1", 35)]


def test_outside_or_aliased_workspace_is_rejected_before_media_read(root, monkeypatch):
    monkeypatch.setattr(film_mcp.mcp_media, "probe_for_workspace", forbid_model)
    link = root / "artifacts" / "other"
    link.symlink_to(root.parent / "projects" / "second", target_is_directory=True)
    for scope in (str(root.parent), str(link), "artifacts/../artifacts/sample"):
        result = rpc(root, "probe_audio", {"workspace": scope, "audio": "voice.wav"})
        assert result["isError"] is True


def test_shared_error_does_not_break_existing_mcp_status_compatibility(root, monkeypatch):
    def failed(*args, **kwargs):
        raise RuntimeError("SenseVoice unavailable")

    monkeypatch.setattr(film_mcp.mcp_media, "tts_for_workspace", failed)
    result = rpc(root, "check_tts", {
        "workspace": "artifacts/sample", "audio": "voice.wav", "expected": "台词。",
    })
    assert result["isError"] is True
    assert "SenseVoice unavailable" in result["structuredContent"]["reason"]
    local = {"status": "unavailable", "reason": "local_qwen_retired"}
    monkeypatch.setattr(film_mcp, "status", lambda workspace: local)
    result = rpc(root, "local_model_status", {})
    assert result["isError"] is False
    assert result["structuredContent"] == local


@pytest.mark.parametrize("name,ident,medium", [
    ("film_aesthetics", "20", "film"), ("image_aesthetics", "69", "image"),
])
def test_aesthetic_discovery_reaches_the_real_shared_library_without_a_model(root, monkeypatch, name, ident, medium):
    monkeypatch.setattr(film_mcp, "complete", forbid_model)
    result = rpc(root, name, {"concept_ids": [ident]})
    assert result["isError"] is False
    value = result["structuredContent"]["result"]
    assert value["medium"] == medium
    assert value["concepts"][0]["id"] == ident
    assert value["concepts"][0]["status"] == "concept_guidance"


def test_aesthetic_mcp_reports_a_wrong_medium_instead_of_substituting(root, monkeypatch):
    monkeypatch.setattr(film_mcp, "complete", forbid_model)
    result = rpc(root, "image_aesthetics", {"concept_ids": ["20"]})
    assert result["isError"] is True
    assert result["structuredContent"]["status"] == "error"


def test_project_recovery_requires_fresh_bound_media_and_one_dispatch(root, monkeypatch):
    from hashlib import sha256
    import json
    import sqlite3

    import film_project_recovery as recovery

    project = root / "artifacts" / "sample"
    ident = "a" * 24
    parent = project / ident
    parent.mkdir()
    child = project / "b"
    child.mkdir()
    asset = child / "dialogue.json"
    actual = b'{"line":"validated"}'
    digest = sha256(actual).hexdigest()
    early = "2026-11-30T12:00:00+00:00"
    late = "2026-11-30T12:05:00+00:00"
    issue = {"job":"b","step":"dialogue-evidence","actual":"原声缺少关键一句"}
    (parent / "project-state.json").write_text(json.dumps(
        {"hold":{"reason":"缺少材料","evidence":{"shot":issue}}}))
    with sqlite3.connect(root / "queue.sqlite3") as db:
        db.execute("""CREATE TABLE jobs (id TEXT,project TEXT,state TEXT,kind TEXT,
                      updated_at TEXT,result TEXT,error TEXT)""")
        db.execute("CREATE TABLE project_poll (job_id TEXT)")
        db.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?,?)",
                   (ident,"sample","blocked","film-project",early,"{}","待原声"))
        db.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?,?)",
                   ("b","sample","completed","dialogue-evidence",late,
                    json.dumps({"artifact":str(asset),"artifact_sha256":digest}),None))
    def inspect():
        answer = rpc(root, "project_recovery_status", {"workspace":str(parent)})
        assert not answer["isError"], answer
        return answer["structuredContent"]["result"]
    assert "recovery_proof" not in inspect()
    asset.write_bytes(b"broken")
    assert "recovery_proof" not in inspect()
    asset.write_bytes(actual)
    proof = inspect()
    assert proof["issues"][0]["reason"] == "原声缺少关键一句"
    assert proof["recovery_proof"]["evidence"][0]["sha256"] == digest
    with sqlite3.connect(root / "queue.sqlite3") as db:
        db.execute("UPDATE jobs SET updated_at=? WHERE id='b'", (early,))
    assert "recovery_proof" not in inspect()
    issue["result"] = {"artifact_sha256":"e"*64}
    (parent / "project-state.json").write_text(json.dumps(
        {"hold":{"reason":"缺少材料","evidence":{"shot":issue}}}))
    proof = inspect()
    assert proof["recovery_proof"]["evidence"][0]["sha256"] == digest
    (root / "manual-queue-pause.json").write_text("{}")
    assert "recovery_proof" not in inspect()
    (root / "manual-queue-pause.json").unlink()
    monkeypatch.setattr(recovery,"active_worker",lambda path: True)
    with recovery.connection(root,write=True) as db:
        original = recovery.verify_artifact
        def outside_queue_transaction(*args, **kwargs):
            assert not db.in_transaction
            return original(*args, **kwargs)
        monkeypatch.setattr(recovery,"verify_artifact",outside_queue_transaction)
        with pytest.raises(ValueError):
            recovery.resume(db,root,ident,"old-case")
        assert recovery.resume(db,root,ident,proof["case"]) == {"state":"queued","native_id":ident}
        with pytest.raises(ValueError):
            recovery.resume(db,root,ident,proof["case"])
