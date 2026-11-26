from pathlib import Path
from subprocess import CompletedProcess
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import verify_dsw_film_dialogue as dialogue


def test_dsw_scope_is_checked_before_ffprobe(tmp_path, monkeypatch):
    personal = tmp_path / "personal"
    personal.mkdir()
    clip = tmp_path / "outside.wav"
    clip.touch()
    monkeypatch.setattr(dialogue, "REMOTE", str(personal))
    monkeypatch.setattr(dialogue, "probe_json", lambda *a, **k: pytest.fail("opened an outside source"))
    with pytest.raises(ValueError, match="个人工作区"):
        dialogue.verify(clip, "对白。", 0, 2, None, on_dsw=True)


def test_dialogue_rejects_file_replaced_during_asr(tmp_path, monkeypatch):
    clip = tmp_path / "voice.wav"
    clip.write_bytes(b"original")
    monkeypatch.setattr(dialogue, "probe_json", lambda *a, **k: {
        "format": {"duration": "4.0"}, "streams": [{"codec_type": "audio"}],
    })

    def decode(args, **options):
        assert args.index("-ss") > args.index("-i")
        assert args[args.index("-f")+1] == "wav"
        return CompletedProcess(args, 0, stdout=b"real window")

    def transcribe(command, env, audio):
        clip.write_bytes(b"replacement")
        return {"text": "对白。"}

    monkeypatch.setattr(dialogue.subprocess, "run", decode)
    monkeypatch.setattr(dialogue, "read_worker", transcribe)
    with pytest.raises(ValueError, match="转写期间"):
        dialogue.verify(clip, "对白。", 0, 2, None)


def test_readback_accepts_valid_job_path_and_preserves_legacy_review_digest(tmp_path, monkeypatch):
    from hashlib import sha256

    from media_harness_shared import artifact_receipts
    import readback_dsw_film as readback

    body = b'{"review":"accepted"}'
    expected = sha256(body).hexdigest()
    job_id = "a" * 24
    source = f"{readback.REMOTE}/artifacts/a-film/{job_id}/review-shot.json"
    job = {"id": job_id, "kind": "review-shot", "project": "a-film",
           "result": {"artifact": source, "sha256": "b" * 64}}
    monkeypatch.setattr(artifact_receipts, "_TRANSFER_LOCKS", tmp_path / "locks")

    def checksum(command, **kwargs):
        assert command[-3:] == ["sha256sum", "--", source]
        return f"{expected}  {source}\n".encode()

    def transfer(command, stdout, **kwargs):
        assert command[-3:] == ["cat", "--", source]
        stdout.write(body)

    monkeypatch.setattr(readback.subprocess, "check_output", checksum)
    monkeypatch.setattr(readback.subprocess, "run", transfer)
    path = tmp_path / "review.json"
    assert readback.copy_completed(job, path) == expected
    assert path.read_bytes() == body
    with pytest.raises(ValueError, match="目录"):
        readback.copy_completed({**job, "result": {"artifact": source.replace("a-film", "other")}}, path)
