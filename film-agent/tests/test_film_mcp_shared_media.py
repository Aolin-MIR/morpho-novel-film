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
    }
    assert by_name["check_tts"]["inputSchema"]["required"] == ["workspace", "audio", "expected"]
    assert by_name["check_tts"]["inputSchema"]["properties"]["gpu"] == (
        film_mcp.mcp_media.TTS_SCHEMA["properties"]["gpu"]
    )
    assert by_name["film_hold_advice"]["inputSchema"]["properties"] == film_mcp.HOLD_FIELDS


@pytest.mark.parametrize("workspace", ("artifacts/sample", "morpho-project"))
def test_tts_passes_real_workspace_and_optional_fields_to_shared_contract(root, monkeypatch, workspace):
    account_project = root.parent / "projects" / "second"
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


def test_search_and_audition_keep_films_licensed_catalogue(root, monkeypatch):
    calls = []

    def search(catalogue, *, kind, query, licensed):
        calls.append(("search", catalogue, kind, query, licensed))
        return {"assets": [{"id": "sound-1"}]}

    def audition(workspace, catalogue, *, kind, asset_id, licensed):
        calls.append(("audition", workspace, catalogue, kind, asset_id, licensed))
        return {"audio": str(workspace / "audio-auditions" / "sound-1.wav")}

    monkeypatch.setattr(film_mcp, "lease", forbid_model)
    monkeypatch.setattr(film_mcp.mcp_media, "search_catalogue", search)
    monkeypatch.setattr(film_mcp.mcp_media, "audition_catalogue", audition)
    assert rpc(root, "search_audio_library", {"kind": "sound", "query": "开门"})["isError"] is False
    assert rpc(root, "audition_audio_library", {
        "workspace": "artifacts/sample", "kind": "sound", "asset_id": "sound-1",
    })["isError"] is False
    assert calls == [
        ("search", root.parents[1] / "audio_drama", "sound", "开门", True),
        ("audition", root / "artifacts" / "sample", root.parents[1] / "audio_drama", "sound", "sound-1", True),
    ]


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
