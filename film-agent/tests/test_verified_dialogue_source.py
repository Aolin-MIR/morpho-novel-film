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


def test_semantic_release_reuses_native_window_and_captions_the_recorded_words(tmp_path, monkeypatch):
    from contextlib import closing
    from hashlib import sha256
    import json
    import sqlite3

    import dsw_film_agent as film
    from film_captions import caption_rows
    from film_cut_methods import protect_native_dialogue
    from film_dialogue_equivalence import queue_if_needed
    from film_project import job, result
    from film_speech import speech_usable
    import local_story_gateway

    monkeypatch.setattr(film, "WORKSPACE", tmp_path)
    monkeypatch.setattr(film, "configure_text", lambda: None)
    monkeypatch.setattr(local_story_gateway, "generate_json",
                        lambda *a, **k: {"decision":"accept","reason":"Same instruction and recipient."})
    expected = "把这封信交给守门的人。"
    actual = "这封信给门口的守卫。"
    take_id, raw_id = "a" * 24, "b" * 24
    movie = tmp_path / "shot.mp4"
    movie.write_bytes(b"uniquely bound source")
    digest = sha256(movie.read_bytes()).hexdigest()
    raw = tmp_path / "dialogue-evidence.json"
    line = {"expected":expected,"transcript":actual,"exact":False,"word_match":"mismatch",
            "sha256":digest,"start_seconds":0.25,"end_seconds":2.5,"expect_no_dialogue":False}
    summary = {"spoken_words_match":False,"transcripts_exact":False,"picture_review":"pending_review"}
    raw.write_text(json.dumps({"lines":[line],**summary}))
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(film.DB_SCHEMA)
        for identifier, kind, inputs, deps, output in [
            (take_id, "render", {}, [], {"artifact":str(movie),"sha256":digest}),
            (raw_id, "dialogue-evidence", {"source":str(movie)}, [take_id],
             {**summary,"artifact":str(raw),"artifact_sha256":sha256(raw.read_bytes()).hexdigest()}),
        ]:
            with db:
                db.execute("""INSERT INTO jobs (id,project,kind,lane,inputs,dependencies,state,result,updated_at)
                              VALUES (?,'film',?,'cpu',?,?,'completed',?,'test')""",
                           (identifier,kind,json.dumps(inputs),json.dumps(deps),json.dumps(output)))
        shot = {"id":"shot","dialogue":expected,"dialogue_speaker":"邮差","beat":"信必须交给守门的人"}
        take, readback = job(db,take_id), job(db,raw_id)
        verdict = queue_if_needed(film,db,"film",shot,take,readback)
        assert verdict["state"] == "queued" and not speech_usable(result(readback))
        assert json.loads(verdict["dependencies"]) == [take_id,raw_id]
        measured = film.execute(db,verdict,json.loads(verdict["inputs"]),tmp_path)
        assert measured["spoken_words_match"] is False and speech_usable(measured)
        proof = json.loads(Path(measured["artifact"]).read_text())
        protect_native_dialogue((0,3),digest,proof["lines"])
        with pytest.raises(ValueError,match="截断"):
            protect_native_dialogue((0,2),digest,proof["lines"])
        with pytest.raises(ValueError,match="底片"):
            protect_native_dialogue((0,3),"c" * 64,proof["lines"])
        assert list(caption_rows(film,{
            "plan":{"film":{"narration":{"cues":[]}}},
            "timeline":{"segments":[{"shot_id":"shot","timeline_in":10,"timeline_out":13,"cut":[0,3],
                                    "sha256":digest,"native_dialogue":True,
                                    "dialogue_receipt":measured["artifact"]}]},
        })) == [(10.25,12.5,actual,"dialogue")]
        monkeypatch.setattr(local_story_gateway, "generate_json",
                            lambda *a, **k: {"decision":"repair","reason":"异常额外发声。"})
        measured = film.execute(db,verdict,json.loads(verdict["inputs"]),tmp_path)
        assert not speech_usable(measured)
        proof = json.loads(Path(measured["artifact"]).read_text())
        with pytest.raises(ValueError,match="尚未通过"):
            protect_native_dialogue((0,3),digest,proof["lines"])
