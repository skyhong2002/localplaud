"""Pipeline resumability: stages are skipped when their artifact exists, and
recomputed with force. Uses fake providers so it's fast and network-free."""

from __future__ import annotations

import pytest


def _reset_db(monkeypatch, tmp_path):
    import localplaud.db.session as db_session
    from localplaud.config import get_settings

    monkeypatch.setenv("LOCALPLAUD_STORE__DATABASE_URL", f"sqlite:///{tmp_path / 'p.db'}")
    monkeypatch.setenv("LOCALPLAUD_ASR__PROVIDER", "faster-whisper")
    monkeypatch.setenv("LOCALPLAUD_PIPELINE__CONVERT", "false")  # skip ffmpeg
    monkeypatch.setenv("LOCALPLAUD_PIPELINE__POLISH", "false")
    # These tests persist evidence-mode notes and exercise reuse/resume, not the mode.
    monkeypatch.setenv("LOCALPLAUD_PIPELINE__NOTE_QUALITY", "evidence")
    monkeypatch.setattr(db_session, "_engine", None)
    monkeypatch.setattr(db_session, "_Session", None)
    get_settings(reload=True)


def _install_fakes(monkeypatch, counters):
    from localplaud.asr.base import Segment, Transcript

    def fake_asr(wav, settings):
        counters["asr"] += 1
        return Transcript(
            segments=[
                Segment(text="hello world", start=0.0, end=1.0, speaker="SPEAKER_00"),
                Segment(text="again", start=1.2, end=2.0, speaker="SPEAKER_00"),
            ],
            language="en",
            provider="fake",
            has_speakers=True,
        )

    def fake_summary(transcript, settings, **kwargs):
        counters["sum"] += 1
        return {
            "title": "T",
            "content_md": "# T\n\nbody",
            "template_snapshot": {
                "execution": {"version": "evidence-notes/v2", "note_quality": "evidence"}
            },
            "provider": "fake",
            "model": "m",
            "template": settings.pipeline.summary_template,
        }

    def fake_mindmap(transcript, settings, summary_md=None):
        counters["mm"] += 1
        return {
            "template": "mind_map",
            "title": None,
            "content_md": "# T\n- point",
            "provider": "fake",
            "model": "m",
            "detail": {"outline_nodes": 2},
        }

    def fake_embed(chunks, settings):
        counters["emb"] += 1
        return [b"\x00\x00\x80?" for _ in chunks], "fake", 1  # one float32 = 1.0

    monkeypatch.setattr("localplaud.worker.pipeline.transcribe.run_asr", fake_asr)
    monkeypatch.setattr("localplaud.worker.pipeline.summarize.summarize", fake_summary)
    monkeypatch.setattr("localplaud.worker.pipeline.mindmap.generate_mind_map", fake_mindmap)
    monkeypatch.setattr("localplaud.worker.pipeline.index.embed_chunks", fake_embed)


def test_corrupt_transcript_preserves_notes_and_degrades_without_provider_calls(
    monkeypatch, tmp_path
):
    _reset_db(monkeypatch, tmp_path)
    from localplaud.db.models import FileStatus, PlaudFile, StageName, StageStatus, Summary
    from localplaud.db.models import Transcript as TranscriptRow
    from localplaud.db.session import init_db, session_scope
    from localplaud.worker.pipeline import process_derived_artifacts

    init_db()
    with session_scope() as session:
        session.add(PlaudFile(id="corrupt", filename="corrupt", status=FileStatus.done))
        session.add(
            TranscriptRow(
                file_id="corrupt",
                source="local",
                provider="test",
                text="Thank you. " * 30,
                segments=[
                    {"text": "Thank you.", "start": i * 20, "end": i * 20 + 1} for i in range(30)
                ],
            )
        )
        session.add(
            Summary(
                file_id="corrupt",
                template="plaud-autopilot",
                source="local",
                content_md="Existing note preserved",
            )
        )
    counters = {"asr": 0, "sum": 0, "mm": 0, "emb": 0}
    _install_fakes(monkeypatch, counters)
    process_derived_artifacts("corrupt")
    assert not any(counters.values())
    with session_scope() as session:
        row = session.get(PlaudFile, "corrupt")
        assert row.summaries[0].content_md == "Existing note preserved"
        assert row.status == FileStatus.partial
        runs = {run.stage: run for run in row.stage_runs}
        for stage in (StageName.summarize, StageName.mind_map, StageName.index):
            assert runs[stage].status == StageStatus.degraded
            assert runs[stage].detail["transcript_quality"]["blocking"] is True


def test_note_guard_rejects_concurrent_edit_without_archiving_it(monkeypatch, tmp_path):
    _reset_db(monkeypatch, tmp_path)
    from localplaud.config import get_settings
    from localplaud.db.models import FileStatus, PlaudFile, Summary
    from localplaud.db.models import Transcript as TranscriptRow
    from localplaud.db.session import init_db, session_scope
    from localplaud.worker.pipeline import _note_generation_inputs, _persist_summary

    init_db()
    with session_scope() as session:
        session.add(PlaudFile(id="edited", filename="edited", status=FileStatus.done))
        session.add(
            TranscriptRow(
                file_id="edited", source="local", provider="test", text="Local only", segments=[]
            )
        )
        session.add(
            Summary(
                file_id="edited",
                template="plaud-autopilot",
                source="local",
                content_md="Initial note",
            )
        )
    _, guard = _note_generation_inputs("edited", get_settings(), "plaud-autopilot")
    with session_scope() as session:
        session.get(PlaudFile, "edited").summaries[0].content_md = "User's new edit"
    with pytest.raises(RuntimeError, match="變更"):
        _persist_summary(
            "edited",
            {"template": "plaud-autopilot", "content_md": "Generated"},
            expected_note_inputs=guard,
        )
    with session_scope() as session:
        row = session.get(PlaudFile, "edited")
        assert row.summaries[0].content_md == "User's new edit"


def test_rejected_note_preserves_dependent_map_but_indexes_current_transcript(
    monkeypatch, tmp_path
):
    _reset_db(monkeypatch, tmp_path)
    from localplaud.db.models import FileStatus, PlaudFile, StageName, StageStatus, Summary
    from localplaud.db.models import Transcript as TranscriptRow
    from localplaud.db.session import init_db, session_scope
    from localplaud.llm.base import LLMOutputInvalid
    from localplaud.worker.pipeline import process_derived_artifacts

    init_db()
    with session_scope() as session:
        session.add(PlaudFile(id="review-failed", filename="r", status=FileStatus.done))
        session.add(
            TranscriptRow(
                file_id="review-failed",
                source="local",
                provider="test",
                text="Current transcript",
                segments=[{"text": "Current transcript", "start": 0, "end": 3}],
            )
        )
        for template in ("plaud-autopilot", "mind_map"):
            session.add(
                Summary(
                    file_id="review-failed",
                    template=template,
                    source="local",
                    content_md="Previous " + template,
                )
            )
    counters = {"asr": 0, "sum": 0, "mm": 0, "emb": 0}
    _install_fakes(monkeypatch, counters)

    def reject(*args, **kwargs):
        raise LLMOutputInvalid("Decision contradicts source")

    monkeypatch.setattr("localplaud.worker.pipeline.summarize.summarize", reject)
    process_derived_artifacts("review-failed")
    assert counters["mm"] == 0 and counters["emb"] == 1
    with session_scope() as session:
        row = session.get(PlaudFile, "review-failed")
        assert row.status == FileStatus.partial
        assert all(n.content_md == "Previous " + n.template for n in row.summaries)
        stages = {x.stage: x for x in row.stage_runs}
        assert stages[StageName.summarize].status == StageStatus.failed
        assert stages[StageName.mind_map].status == StageStatus.degraded
        assert stages[StageName.index].status == StageStatus.completed


def test_pipeline_resumes_and_forces(monkeypatch, tmp_path):
    _reset_db(monkeypatch, tmp_path)
    from localplaud.db.models import FileStatus, PlaudFile, StageName, StageStatus
    from localplaud.db.session import init_db, session_scope
    from localplaud.worker.pipeline import process_file

    init_db()
    audio = tmp_path / "a.wav"
    audio.write_bytes(b"RIFFfake")
    with session_scope() as s:
        s.add(PlaudFile(id="f1", filename="r", status=FileStatus.downloaded, audio_path=str(audio)))

    counters = {"asr": 0, "sum": 0, "mm": 0, "emb": 0}
    _install_fakes(monkeypatch, counters)

    # First run: every stage executes once.
    process_file("f1")
    assert counters == {"asr": 1, "sum": 1, "mm": 1, "emb": 1}
    with session_scope() as s:
        f = s.get(PlaudFile, "f1")
        assert f.status == FileStatus.done
        assert f.transcript is not None and len(f.summaries) == 2 and len(f.chunks) == 1
        assert [segment["text"] for segment in f.local_transcript.segments] == ["hello world again"]
        stages = {run.stage: run for run in f.stage_runs}
        assert stages[StageName.convert].status == StageStatus.skipped
        assert stages[StageName.transcribe].attempts == 1
        assert stages[StageName.transcribe].status == StageStatus.completed
        assert stages[StageName.transcribe].detail["speaker_grouping"]["output_segments"] == 1
        assert stages[StageName.align].status == StageStatus.degraded
        assert stages[StageName.align].detail["forced_alignment"] is False
        assert "no word timestamps" in stages[StageName.align].error
        assert stages[StageName.diarize].detail["provided_by_asr"] is True
        assert stages[StageName.summarize].attempts == 1
        assert stages[StageName.index].attempts == 1
        assert all(run.resolved_profile_snapshot for run in stages.values())
        assert (
            stages[StageName.transcribe].resolved_profile_snapshot["stages"]["transcribe"][
                "connection"
            ]
            == "asr:faster-whisper"
        )
        assert f.local_transcript.resolved_profile_snapshot
        assert all(summary.resolved_profile_snapshot for summary in f.summaries)
        assert all(chunk.resolved_profile_snapshot for chunk in f.chunks)

    # Second run without force: all stages skipped (artifacts reused).
    process_file("f1")
    assert counters == {"asr": 1, "sum": 1, "mm": 1, "emb": 1}
    with session_scope() as s:
        stages = {run.stage: run for run in s.get(PlaudFile, "f1").stage_runs}
        assert stages[StageName.transcribe].attempts == 1
        assert stages[StageName.align].attempts == 1
        assert stages[StageName.summarize].attempts == 1
        assert stages[StageName.index].attempts == 1

    # With force: everything recomputes.
    process_file("f1", force=True)
    assert counters == {"asr": 2, "sum": 2, "mm": 2, "emb": 2}
    with session_scope() as s:
        stages = {run.stage: run for run in s.get(PlaudFile, "f1").stage_runs}
        assert stages[StageName.transcribe].attempts == 2
        assert stages[StageName.align].attempts == 2
        assert stages[StageName.summarize].attempts == 2
        assert stages[StageName.index].attempts == 2


def test_new_plaud_upload_reaches_playable_export_without_cloud_intelligence(monkeypatch, tmp_path):
    import wave
    from contextlib import contextmanager
    from datetime import UTC, datetime
    from pathlib import Path

    from fastapi.testclient import TestClient

    from localplaud.api.app import app
    from localplaud.cli import process_automatic_pending
    from localplaud.config import get_settings
    from localplaud.db.models import FileStatus, PlaudFile
    from localplaud.db.session import init_db, session_scope
    from localplaud.db.tenancy import DEFAULT_WORKSPACE_ID, workspace_scope
    from localplaud.plaud.models import PlaudFileDTO
    from localplaud.poller.poll import poll_once

    _reset_db(monkeypatch, tmp_path)
    monkeypatch.setenv("LOCALPLAUD_POLLER__DOWNLOAD_DIR", str(tmp_path / "recordings"))
    monkeypatch.setenv("LOCALPLAUD_POLLER__AUTO_DOWNLOAD", "true")
    monkeypatch.setenv("LOCALPLAUD_PIPELINE__ARTIFACT_MODE", "independent")
    monkeypatch.setenv("LOCALPLAUD_PIPELINE__AUTO_PROCESS_UNTRANSCRIBED_ONLY", "true")
    settings = get_settings(reload=True)
    init_db()
    counters = {"asr": 0, "sum": 0, "mm": 0, "emb": 0}
    _install_fakes(monkeypatch, counters)
    listed = []

    class RawAudioOnlyPlaud:
        def iter_files(self, *, include_trash):
            yield from listed

        def download_audio(self, dto, destination):
            assert dto.id == "new-raw-upload"
            audio = destination / "audio.wav"
            with wave.open(str(audio), "wb") as writer:
                writer.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                writer.writeframes(b"\x00\x20" * 32000)
            return audio

    @contextmanager
    def make_client(_config):
        yield RawAudioOnlyPlaud()

    monkeypatch.setattr("localplaud.imports.make_plaud_client", make_client)
    monkeypatch.setattr("localplaud.poller.poll.make_plaud_client", make_client)
    with workspace_scope(DEFAULT_WORKSPACE_ID):
        assert poll_once(settings)["new"] == 0

    listed.append(PlaudFileDTO(
        id="new-raw-upload", filename="Recorder upload", duration=2000,
        start_time=int(datetime.now(UTC).timestamp() * 1000),
    ))
    client = TestClient(app)
    discovery = client.post("/api/imports/plaud/check")
    assert discovery.status_code == 200
    assert discovery.json() == {
        "new": 1, "queued": 1,
        "recordings": [{"id": "new-raw-upload", "title": "Recorder upload", "queued": True}],
    }
    assert not any(counters.values())

    with workspace_scope(DEFAULT_WORKSPACE_ID):
        assert poll_once(settings)["downloaded"] == 1
        assert process_automatic_pending(settings) == 1
    assert counters == {"asr": 1, "sum": 1, "mm": 1, "emb": 1}
    with session_scope() as session:
        recording = session.get(PlaudFile, "new-raw-upload")
        assert recording.status == FileStatus.done and recording.origin == "plaud"
        assert Path(recording.audio_path).is_file()
        assert {transcript.source for transcript in recording.transcripts} == {"local"}
        assert {note.source for note in recording.summaries} == {"local"}
        assert {note.template for note in recording.summaries} >= {"mind_map"}

    assert client.get("/file/new-raw-upload?tab=notes").status_code == 200
    audio = client.get("/audio/new-raw-upload", headers={"Range": "bytes=0-15"})
    assert audio.status_code == 206 and audio.content.startswith(b"RIFF")
    captions = client.get("/file/new-raw-upload/export/transcript.srt")
    assert captions.status_code == 200 and "-->" in captions.text and "hello world" in captions.text
    notes = client.get("/file/new-raw-upload/export/notes.md")
    assert notes.status_code == 200 and "body" in notes.text


def test_derived_artifacts_run_without_audio_and_preserve_upstream_stages(monkeypatch, tmp_path):
    _reset_db(monkeypatch, tmp_path)
    from sqlalchemy import select

    from localplaud.db.models import (
        FileStatus,
        PlaudFile,
        StageAttempt,
        StageName,
        StageRun,
        StageStatus,
    )
    from localplaud.db.models import Transcript as TranscriptRow
    from localplaud.db.session import init_db, session_scope
    from localplaud.worker.pipeline import process_derived_artifacts

    init_db()
    upstream = {
        StageName.convert: (StageStatus.skipped, 0),
        StageName.transcribe: (StageStatus.completed, 2),
        StageName.align: (StageStatus.degraded, 1),
        StageName.diarize: (StageStatus.completed, 3),
        StageName.correct: (StageStatus.skipped, 0),
    }
    with session_scope() as session:
        recording = PlaudFile(
            id="derived-only",
            filename="derived-only",
            status=FileStatus.done,
            audio_path=None,
            wav_path=None,
        )
        session.add(recording)
        session.add(
            TranscriptRow(
                file_id=recording.id,
                provider="fake-asr",
                model="fake-model",
                source="local",
                language="en",
                text="canonical local transcript",
                segments=[
                    {
                        "text": "canonical local transcript",
                        "start": 0.0,
                        "end": 2.0,
                        "speaker": "SPEAKER_00",
                    }
                ],
                has_speakers=True,
            )
        )
        for stage, (status, attempts) in upstream.items():
            session.add(
                StageRun(
                    file_id=recording.id,
                    stage=stage,
                    status=status,
                    attempts=attempts,
                    provider="upstream-provider",
                    model="upstream-model",
                    artifact_source="local",
                    detail={"sentinel": stage.value},
                    resolved_profile_snapshot={"sentinel": stage.value},
                    error="degraded evidence" if status == StageStatus.degraded else None,
                )
            )

    counters = {"asr": 0, "sum": 0, "mm": 0, "emb": 0}
    _install_fakes(monkeypatch, counters)

    process_derived_artifacts("derived-only")

    assert counters == {"asr": 0, "sum": 1, "mm": 1, "emb": 1}
    with session_scope() as session:
        recording = session.get(PlaudFile, "derived-only")
        assert recording.status == FileStatus.done
        assert recording.audio_path is None and recording.wav_path is None
        assert recording.processing_token is None and recording.processing_lease_until is None
        assert {summary.template for summary in recording.summaries} == {
            "plaud-autopilot",
            "mind_map",
        }
        assert recording.chunks
        assert all(summary.input_transcript_source == "local" for summary in recording.summaries)
        assert all(chunk.input_transcript_source == "local" for chunk in recording.chunks)

        stages = {run.stage: run for run in recording.stage_runs}
        for stage, (status, attempts) in upstream.items():
            run = stages[stage]
            assert run.status == status
            assert run.attempts == attempts
            assert run.provider == "upstream-provider"
            assert run.model == "upstream-model"
            assert run.detail == {"sentinel": stage.value}
            assert run.resolved_profile_snapshot == {"sentinel": stage.value}
        assert stages[StageName.summarize].attempts == 1
        assert stages[StageName.mind_map].attempts == 1
        assert stages[StageName.index].attempts == 1

        upstream_attempts = list(
            session.scalars(
                select(StageAttempt).where(
                    StageAttempt.file_id == recording.id,
                    StageAttempt.stage.in_(tuple(upstream)),
                )
            )
        )
        assert upstream_attempts == []


def test_derived_generation_uses_one_shot_profile_in_run_and_attempt_snapshots(
    monkeypatch, tmp_path
):
    _reset_db(monkeypatch, tmp_path)
    from sqlalchemy import select

    from localplaud.db.models import (
        ExecutionProfile,
        FileStatus,
        PlaudFile,
        ProfileStageSelection,
        RecordingProfileOverride,
        StageAttempt,
        StageName,
        StageRun,
        Transcript,
    )
    from localplaud.db.session import init_db, session_scope
    from localplaud.worker.pipeline import process_derived_artifacts

    init_db()
    with session_scope() as session:
        system = session.scalar(
            select(ExecutionProfile).where(ExecutionProfile.is_system_default.is_(True))
        )
        explicit = ExecutionProfile(
            key="one-shot-notes",
            name="One-shot notes",
            version=1,
        )
        explicit.stage_selections = [
            ProfileStageSelection(
                stage=selection.stage,
                connection_id=selection.connection_id,
                model_id=selection.model_id,
                options=dict(selection.options or {}),
            )
            for selection in system.stage_selections
        ]
        session.add(explicit)
        session.add(
            PlaudFile(
                id="one-shot",
                filename="one-shot",
                status=FileStatus.done,
                transcripts=[
                    Transcript(
                        provider="fake-asr",
                        model="fake-model",
                        source="local",
                        language="en",
                        text="canonical local transcript",
                        segments=[
                            {
                                "text": "canonical local transcript",
                                "start": 0.0,
                                "end": 2.0,
                            }
                        ],
                    )
                ],
            )
        )
        session.flush()
        explicit_id = explicit.id

    counters = {"asr": 0, "sum": 0, "mm": 0, "emb": 0}
    _install_fakes(monkeypatch, counters)
    process_derived_artifacts("one-shot", profile_id=explicit_id)

    with session_scope() as session:
        assert session.get(RecordingProfileOverride, "one-shot") is None
        for stage in (StageName.summarize, StageName.mind_map, StageName.index):
            run = session.scalar(
                select(StageRun).where(StageRun.file_id == "one-shot", StageRun.stage == stage)
            )
            attempt = session.scalar(
                select(StageAttempt).where(
                    StageAttempt.file_id == "one-shot", StageAttempt.stage == stage
                )
            )
            for snapshot in (
                run.resolved_profile_snapshot,
                attempt.resolved_profile_snapshot,
            ):
                explicit_layer = snapshot["layer_provenance"][-1]
                assert explicit_layer["kind"] == "explicit_generation"
                assert explicit_layer["profile_id"] == explicit_id


def test_derived_artifacts_require_canonical_local_transcript(monkeypatch, tmp_path):
    _reset_db(monkeypatch, tmp_path)
    from localplaud.db.models import FileStatus, PlaudFile
    from localplaud.db.session import init_db, session_scope
    from localplaud.worker.pipeline import process_derived_artifacts

    init_db()
    with session_scope() as session:
        session.add(
            PlaudFile(
                id="derived-missing-transcript",
                filename="derived-missing-transcript",
                status=FileStatus.done,
                audio_path=None,
                wav_path=None,
            )
        )

    with pytest.raises(ValueError, match="canonical local transcript required"):
        process_derived_artifacts("derived-missing-transcript")

    with session_scope() as session:
        recording = session.get(PlaudFile, "derived-missing-transcript")
        assert recording.status == FileStatus.error
        assert recording.processing_token is None and recording.processing_lease_until is None
        assert recording.stage_runs == []


@pytest.mark.parametrize("missing_pyannote", [False, True], ids=["available", "recover-missing"])
def test_diarization_resume_uses_raw_transcript_not_canonical_revision(
    monkeypatch, tmp_path, missing_pyannote
):
    _reset_db(monkeypatch, tmp_path)
    import sys

    from sqlalchemy import select

    from localplaud.config import get_settings
    from localplaud.db.models import (
        FileStatus,
        PlaudFile,
        StageAttempt,
        StageName,
        StageStatus,
        TranscriptRevision,
    )
    from localplaud.db.models import Transcript as TranscriptRow
    from localplaud.db.session import init_db, session_scope
    from localplaud.worker.pipeline import process_file

    for stage in ("ALIGN", "SUMMARIZE", "MIND_MAP", "INDEX"):
        monkeypatch.setenv(f"LOCALPLAUD_PIPELINE__{stage}", "false")
    monkeypatch.setenv("LOCALPLAUD_DIARIZE__PROVIDER", "pyannote")
    get_settings(reload=True)
    init_db()
    audio = tmp_path / "raw-lane.wav"
    audio.write_bytes(b"RIFFfake")
    with session_scope() as session:
        row = PlaudFile(
            id="raw-lane",
            filename="raw-lane",
            status=FileStatus.downloaded,
            audio_path=str(audio),
        )
        session.add(row)
        raw = TranscriptRow(
            file_id=row.id,
            provider="fake-asr",
            model="raw-asr-model",
            source="local",
            text="raw\nwords",
            segments=[
                {"text": "raw", "start": 0.0, "end": 0.5, "speaker": None},
                {"text": "words", "start": 0.5, "end": 1.0, "speaker": None},
            ],
            has_speakers=False,
        )
        session.add(raw)
        session.flush()
        raw_id = raw.id
        session.add(
            TranscriptRevision(
                file_id=row.id,
                base_transcript_id=raw.id,
                revision=1,
                source="local",
                text="corrected words",
                segments=[
                    {
                        "text": "corrected words",
                        "start": 0.0,
                        "end": 1.0,
                        "speaker": None,
                    }
                ],
                kind="user_edit",
                provider="correction-provider",
                model="correction-model",
                has_speakers=False,
            )
        )

    seen = []

    if missing_pyannote:
        with monkeypatch.context() as unavailable:
            unavailable.setitem(sys.modules, "pyannote", None)
            process_file("raw-lane")
        with session_scope() as session:
            row = session.get(PlaudFile, "raw-lane")
            run = next(item for item in row.stage_runs if item.stage == StageName.diarize)
            assert row.status == FileStatus.partial
            assert row.local_transcript.id == raw_id
            assert not row.local_transcript.has_speakers
            assert row.corrected_transcript.text == "corrected words"
            assert run.status == StageStatus.degraded
            assert "pyannote.audio not installed" in run.error

    def fake_diarize(_wav, transcript, _cfg):
        seen.append(transcript.text)
        for segment in transcript.segments:
            segment.speaker = "SPEAKER_00"
        transcript.has_speakers = True
        return transcript

    monkeypatch.setattr("localplaud.worker.pipeline.diarize", fake_diarize)

    process_file("raw-lane")

    assert seen == ["raw\nwords"]
    with session_scope() as session:
        stages = {run.stage.value: run for run in session.get(PlaudFile, "raw-lane").stage_runs}
        assert stages["transcribe"].provider == "fake-asr"
        assert stages["transcribe"].model == "raw-asr-model"
    with session_scope() as session:
        row = session.get(PlaudFile, "raw-lane")
        assert row.local_transcript.id == raw_id
        assert row.transcript_revisions[0].base_transcript_id == raw_id
        assert row.local_transcript.text == "raw\nwords"
        assert len(row.local_transcript.segments) == 1
        assert row.local_transcript.segments[0]["text"] == "raw words"
        assert row.corrected_transcript.text == "corrected words"
        first_diarization = session.scalar(
            select(StageAttempt).where(
                StageAttempt.file_id == row.id,
                StageAttempt.stage == StageName.diarize,
                StageAttempt.status == StageStatus.completed,
            )
        )
        assert first_diarization is not None
        expected_provider = first_diarization.provider
        expected_model = first_diarization.model

    process_file("raw-lane")

    with session_scope() as session:
        row = session.get(PlaudFile, "raw-lane")
        diarization = next(run for run in row.stage_runs if run.stage.value == "diarize")
        assert diarization.provider == expected_provider
        assert diarization.model == expected_model
        assert diarization.detail["provided_by_asr"] is False
        assert diarization.detail["reused_attempt"] == (2 if missing_pyannote else 1)


def test_diarization_killed_by_memory_pressure_is_retried_before_the_pipeline_moves_on(
    monkeypatch, tmp_path
):
    _reset_db(monkeypatch, tmp_path)
    from sqlalchemy import select

    from localplaud.asr.base import AsrResourceError
    from localplaud.config import get_settings
    from localplaud.db.models import FileStatus, PlaudFile, StageAttempt, StageName, StageStatus
    from localplaud.db.models import Transcript as TranscriptRow
    from localplaud.db.session import init_db, session_scope
    from localplaud.worker import pipeline

    for stage in ("ALIGN", "SUMMARIZE", "MIND_MAP", "INDEX"):
        monkeypatch.setenv(f"LOCALPLAUD_PIPELINE__{stage}", "false")
    monkeypatch.setenv("LOCALPLAUD_PIPELINE__SPEECH_RESOURCE_RETRY_SECONDS", "0")
    get_settings(reload=True)
    init_db()
    audio = tmp_path / "long.wav"
    audio.write_bytes(b"RIFFfake")
    with session_scope() as session:
        session.add(
            PlaudFile(
                id="long", filename="long", status=FileStatus.downloaded, audio_path=str(audio)
            )
        )
        session.add(
            TranscriptRow(
                file_id="long",
                provider="fake-asr",
                model="m",
                source="local",
                text="a\nb",
                segments=[
                    {"text": "a", "start": 0.0, "end": 0.5, "speaker": None},
                    {"text": "b", "start": 0.5, "end": 1.0, "speaker": None},
                ],
                has_speakers=False,
            )
        )

    calls = []

    def flaky_diarize(_wav, transcript, _cfg):
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            raise AsrResourceError("nemotron GPU process failed (exit -9)")
        for segment in transcript.segments:
            segment.speaker = "SPEAKER_00"
        transcript.has_speakers = True
        return transcript

    monkeypatch.setattr("localplaud.worker.pipeline.diarize", flaky_diarize)
    monkeypatch.setattr(pipeline, "_renew_processing_claim", lambda file_id: None)

    pipeline.process_file("long")

    assert calls == [1, 2]
    with session_scope() as session:
        row = session.get(PlaudFile, "long")
        diarization = next(run for run in row.stage_runs if run.stage == StageName.diarize)
        assert diarization.status == StageStatus.completed
        attempts = list(
            session.scalars(
                select(StageAttempt)
                .where(StageAttempt.file_id == "long", StageAttempt.stage == StageName.diarize)
                .order_by(StageAttempt.attempt)
            )
        )
        assert [a.status for a in attempts] == [StageStatus.failed, StageStatus.completed]
        assert row.local_transcript.has_speakers


def test_ai_revision_reuse_requires_current_raw_structure():
    from localplaud.db.models import Transcript as TranscriptRow
    from localplaud.db.models import TranscriptRevision
    from localplaud.worker.pipeline import _revision_matches_raw_structure

    segments = [
        {
            "text": "raw",
            "start": 0.0,
            "end": 1.0,
            "speaker": "SPEAKER_00",
            "words": [
                {
                    "text": "raw",
                    "start": 0.0,
                    "end": 1.0,
                    "speaker": "SPEAKER_00",
                }
            ],
        }
    ]
    raw = TranscriptRow(id=7, file_id="lineage", provider="asr", source="local", segments=segments)
    revision = TranscriptRevision(
        file_id="lineage",
        base_transcript_id=7,
        revision=1,
        source="local",
        segments=[dict(segments[0]) | {"text": "polished"}],
    )

    assert _revision_matches_raw_structure(revision, raw) is True
    revision.segments[0]["speaker"] = "SPEAKER_01"
    assert _revision_matches_raw_structure(revision, raw) is False
    revision.base_transcript_id = None
    assert _revision_matches_raw_structure(revision, raw) is False


def test_index_failure_keeps_transcript_and_summary(monkeypatch, tmp_path):
    _reset_db(monkeypatch, tmp_path)
    from localplaud.db.models import FileStatus, PlaudFile, StageName, StageStatus
    from localplaud.db.session import init_db, session_scope
    from localplaud.worker.pipeline import process_file

    init_db()
    audio = tmp_path / "index-failure.wav"
    audio.write_bytes(b"RIFFfake")
    with session_scope() as s:
        s.add(PlaudFile(id="index-failure", status=FileStatus.downloaded, audio_path=str(audio)))

    counters = {"asr": 0, "sum": 0, "mm": 0, "emb": 0}
    _install_fakes(monkeypatch, counters)

    def fail_embed(chunks, settings):
        counters["emb"] += 1
        raise RuntimeError("embedding model unavailable")

    monkeypatch.setattr("localplaud.worker.pipeline.index.embed_chunks", fail_embed)
    process_file("index-failure")

    with session_scope() as s:
        f = s.get(PlaudFile, "index-failure")
        assert f.status == FileStatus.partial
        assert f.local_transcript is not None
        assert {s.template for s in f.summaries} == {"plaud-autopilot", "mind_map"}
        assert len(f.chunks) == 0
        index_run = next(x for x in f.stage_runs if x.stage == StageName.index)
        assert index_run.status == StageStatus.failed
        assert index_run.attempts == 1
        assert "embedding model unavailable" in index_run.error
        assert f.pipeline_retry_count == 1
        assert f.pipeline_next_retry_at is not None


def test_asr_failure_marks_core_pipeline_error(monkeypatch, tmp_path):
    _reset_db(monkeypatch, tmp_path)
    from localplaud.db.models import FileStatus, PlaudFile, StageName, StageStatus
    from localplaud.db.session import init_db, session_scope
    from localplaud.worker.pipeline import process_file

    init_db()
    audio = tmp_path / "asr-failure.wav"
    audio.write_bytes(b"RIFFfake")
    with session_scope() as s:
        s.add(PlaudFile(id="asr-failure", status=FileStatus.downloaded, audio_path=str(audio)))

    def fail_asr(wav, settings):
        raise RuntimeError("ASR model unavailable")

    monkeypatch.setattr("localplaud.worker.pipeline.transcribe.run_asr", fail_asr)
    with pytest.raises(RuntimeError, match="ASR model unavailable"):
        process_file("asr-failure")

    with session_scope() as s:
        f = s.get(PlaudFile, "asr-failure")
        assert f.status == FileStatus.error
        assert f.local_transcript is None
        transcribe_run = next(x for x in f.stage_runs if x.stage == StageName.transcribe)
        assert transcribe_run.status == StageStatus.failed
        assert transcribe_run.attempts == 1
        assert f.pipeline_retry_count == 1
        assert f.pipeline_next_retry_at is not None


def test_pending_batch_prioritizes_newest_recordings(monkeypatch, tmp_path):
    _reset_db(monkeypatch, tmp_path)
    from localplaud.db.models import FileStatus, PlaudFile
    from localplaud.db.session import init_db, session_scope
    from localplaud.worker.pipeline import process_pending

    init_db()
    with session_scope() as s:
        for file_id, started in (("old", 100), ("new", 300), ("middle", 200)):
            s.add(
                PlaudFile(
                    id=file_id,
                    status=FileStatus.downloaded,
                    audio_path=f"/{file_id}.wav",
                    start_time_ms=started,
                )
            )

    processed = []
    monkeypatch.setattr(
        "localplaud.worker.pipeline.process_file",
        lambda file_id, settings, force=False: processed.append(file_id),
    )
    assert process_pending(limit=2) == 2
    assert processed == ["new", "middle"]


def test_pending_batch_propagates_daemon_owner_to_worker_threads(monkeypatch, tmp_path):
    _reset_db(monkeypatch, tmp_path)
    from localplaud.config import get_settings
    from localplaud.db.models import FileStatus, PlaudFile
    from localplaud.db.session import init_db, session_scope
    from localplaud.worker.claims import current_processing_owner, processing_owner
    from localplaud.worker.pipeline import process_pending

    settings = get_settings()
    settings.pipeline.concurrency = 2
    init_db()
    with session_scope() as session:
        session.add_all(
            [
                PlaudFile(
                    id=f"owned-{index}",
                    status=FileStatus.downloaded,
                    audio_path=f"/owned-{index}.wav",
                    start_time_ms=index,
                )
                for index in range(2)
            ]
        )

    observed: list[str | None] = []
    monkeypatch.setattr(
        "localplaud.worker.pipeline.process_file",
        lambda _file_id, _settings, force=False: observed.append(current_processing_owner()),
    )
    with processing_owner("daemon-owner"):
        assert process_pending(settings) == 2
    assert observed == ["daemon-owner", "daemon-owner"]


def test_processing_claim_token_carries_daemon_owner_within_column_limit(monkeypatch, tmp_path):
    _reset_db(monkeypatch, tmp_path)
    from localplaud.db.models import FileStatus, PlaudFile
    from localplaud.db.session import init_db, session_scope
    from localplaud.worker.claims import processing_owner
    from localplaud.worker.pipeline import _claim_processing, _release_processing

    init_db()
    with session_scope() as session:
        session.add(PlaudFile(id="owned-claim", status=FileStatus.done))
    with processing_owner("0123456789abcdef"):
        token = _claim_processing("owned-claim", require_audio=False, mark_processing=False)
    assert token.startswith("daemon:0123456789abcdef:")
    assert len(token) <= 64
    _release_processing("owned-claim", token)


def test_displaced_pipeline_cannot_publish_or_mark_failure(monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import UTC, datetime, timedelta
    from threading import Event

    _reset_db(monkeypatch, tmp_path)
    from localplaud.asr.base import Segment, Transcript
    from localplaud.db.models import FileStatus, PlaudFile, StageName, StageStatus
    from localplaud.db.session import init_db, session_scope
    from localplaud.worker.pipeline import PipelineAlreadyRunning, process_file

    init_db()
    audio = tmp_path / "takeover.wav"
    audio.write_bytes(b"RIFFfake")
    with session_scope() as session:
        session.add(
            PlaudFile(
                id="takeover",
                status=FileStatus.downloaded,
                audio_path=str(audio),
            )
        )

    provider_started = Event()
    provider_return = Event()

    def delayed_asr(_wav, _settings):
        provider_started.set()
        assert provider_return.wait(5)
        return Transcript(
            segments=[Segment(text="stale result", start=0.0, end=1.0)],
            provider="old-worker",
            model="old-model",
        )

    monkeypatch.setattr("localplaud.worker.pipeline.transcribe.run_asr", delayed_asr)
    with ThreadPoolExecutor(max_workers=1) as pool:
        old_worker = pool.submit(process_file, "takeover")
        assert provider_started.wait(5)
        with session_scope() as session:
            recording = session.get(PlaudFile, "takeover")
            recording.processing_token = "new-owner-token"
            recording.processing_lease_until = datetime.now(UTC) + timedelta(minutes=5)
            recording.status = FileStatus.processing
            recording.error = None
        provider_return.set()
        with pytest.raises(PipelineAlreadyRunning, match="no longer active"):
            old_worker.result(timeout=5)

    with session_scope() as session:
        recording = session.get(PlaudFile, "takeover")
        assert recording.processing_token == "new-owner-token"
        assert recording.status == FileStatus.processing
        assert recording.error is None
        assert recording.local_transcript is None
        transcribe_run = next(
            run for run in recording.stage_runs if run.stage == StageName.transcribe
        )
        assert transcribe_run.status == StageStatus.running


def test_displaced_conversion_never_publishes_partial_wav(monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import UTC, datetime, timedelta
    from threading import Event

    _reset_db(monkeypatch, tmp_path)
    monkeypatch.setenv("LOCALPLAUD_PIPELINE__CONVERT", "true")
    monkeypatch.setenv("LOCALPLAUD_POLLER__DOWNLOAD_DIR", str(tmp_path / "audio"))
    from localplaud.config import get_settings
    from localplaud.db.models import FileStatus, PlaudFile
    from localplaud.db.session import init_db, session_scope
    from localplaud.store.files import wav_path
    from localplaud.worker.pipeline import PipelineAlreadyRunning, process_file

    get_settings(reload=True)
    init_db()
    audio = tmp_path / "source.opus"
    audio.write_bytes(b"raw")
    with session_scope() as session:
        session.add(
            PlaudFile(
                id="wav-takeover",
                status=FileStatus.downloaded,
                audio_path=str(audio),
            )
        )

    staged = Event()
    release = Event()

    def partial_convert(_source, destination, **kwargs):
        destination.write_bytes(b"partial-old-owner")
        staged.set()
        assert release.wait(5)

    monkeypatch.setattr("localplaud.worker.pipeline.convert.to_wav", partial_convert)
    with ThreadPoolExecutor(max_workers=1) as pool:
        old_worker = pool.submit(process_file, "wav-takeover")
        assert staged.wait(5)
        with session_scope() as session:
            row = session.get(PlaudFile, "wav-takeover")
            row.processing_token = "replacement"
            row.processing_lease_until = datetime.now(UTC) + timedelta(minutes=5)
        release.set()
        with pytest.raises(PipelineAlreadyRunning, match="no longer active"):
            old_worker.result(timeout=5)

    final_wav = wav_path("wav-takeover")
    assert not final_wav.exists()
    assert list(final_wav.parent.glob(".*.tmp.wav")) == []
    with session_scope() as session:
        row = session.get(PlaudFile, "wav-takeover")
        assert row.processing_token == "replacement"
        assert row.wav_path is None


def test_vocabulary_detail_write_is_fenced_after_takeover(monkeypatch, tmp_path):
    from datetime import UTC, datetime, timedelta

    _reset_db(monkeypatch, tmp_path)
    from localplaud.db.models import FileStatus, PlaudFile, StageName
    from localplaud.db.session import init_db, session_scope
    from localplaud.worker.pipeline import PipelineAlreadyRunning, process_file

    init_db()
    audio = tmp_path / "vocabulary.wav"
    audio.write_bytes(b"RIFF")
    with session_scope() as session:
        session.add(
            PlaudFile(
                id="vocabulary-takeover",
                status=FileStatus.downloaded,
                audio_path=str(audio),
            )
        )
    counters = {"asr": 0, "sum": 0, "mm": 0, "emb": 0}
    _install_fakes(monkeypatch, counters)

    def displace_then_report(file_id, **_kwargs):
        with session_scope() as session:
            row = session.get(PlaudFile, file_id)
            row.processing_token = "replacement"
            row.processing_lease_until = datetime.now(UTC) + timedelta(minutes=5)
        return {"replacements": 1, "revision": 1}

    monkeypatch.setattr("localplaud.vocabulary.apply_vocabulary", displace_then_report)
    with pytest.raises(PipelineAlreadyRunning, match="no longer active"):
        process_file("vocabulary-takeover")
    with session_scope() as session:
        row = session.get(PlaudFile, "vocabulary-takeover")
        run = next(item for item in row.stage_runs if item.stage == StageName.transcribe)
        assert "vocabulary" not in (run.detail or {})
        assert row.processing_token == "replacement"


def test_note_index_handoff_asserts_claim_before_independent_work(monkeypatch, tmp_path):
    _reset_db(monkeypatch, tmp_path)
    from localplaud.db.models import FileStatus, PlaudFile
    from localplaud.db.session import init_db, session_scope
    from localplaud.worker.pipeline import PipelineAlreadyRunning, process_file

    init_db()
    audio = tmp_path / "handoff.wav"
    audio.write_bytes(b"RIFF")
    with session_scope() as session:
        session.add(PlaudFile(id="handoff", status=FileStatus.downloaded, audio_path=str(audio)))
    counters = {"asr": 0, "sum": 0, "mm": 0, "emb": 0}
    _install_fakes(monkeypatch, counters)
    provider_calls = 0

    def stale_claim(*_args, **_kwargs):
        raise PipelineAlreadyRunning("processing claim for handoff is no longer active")

    def note_provider(*_args, **_kwargs):
        nonlocal provider_calls
        provider_calls += 1
        return 0

    monkeypatch.setattr("localplaud.worker.pipeline._assert_processing_claim", stale_claim)
    monkeypatch.setattr("localplaud.worker.knowledge_index.process_file_documents", note_provider)
    with pytest.raises(PipelineAlreadyRunning, match="no longer active"):
        process_file("handoff")
    assert provider_calls == 0


def test_pending_batch_resumes_audio_less_derived_retry(monkeypatch, tmp_path):
    _reset_db(monkeypatch, tmp_path)
    from localplaud.db.models import (
        FileStatus,
        PlaudFile,
        StageName,
        StageRun,
        StageStatus,
    )
    from localplaud.db.models import Transcript as TranscriptRow
    from localplaud.db.session import init_db, session_scope
    from localplaud.worker.pipeline import process_pending

    init_db()
    with session_scope() as session:
        session.add_all(
            [
                PlaudFile(
                    id="derived-retry",
                    status=FileStatus.partial,
                    transcripts=[
                        TranscriptRow(
                            source="local",
                            provider="test",
                            text="canonical transcript",
                            segments=[{"text": "canonical transcript", "start": 0.0, "end": 1.0}],
                        )
                    ],
                    stage_runs=[
                        StageRun(
                            stage=StageName.summarize,
                            status=StageStatus.failed,
                            detail={"stale": True, "derived_only": True},
                        )
                    ],
                ),
                PlaudFile(id="metadata-only-error", status=FileStatus.error),
            ]
        )

    derived = []
    full = []
    monkeypatch.setattr(
        "localplaud.worker.pipeline.process_derived_artifacts",
        lambda file_id, settings: derived.append(file_id),
    )
    monkeypatch.setattr(
        "localplaud.worker.pipeline.process_file",
        lambda file_id, settings, force=False: full.append(file_id),
    )
    assert process_pending() == 1
    assert derived == ["derived-retry"]
    assert full == []


def test_independent_mode_ignores_but_preserves_cloud_transcript(monkeypatch, tmp_path):
    _reset_db(monkeypatch, tmp_path)
    from localplaud.db.models import FileStatus, PlaudFile
    from localplaud.db.models import Transcript as TranscriptRow
    from localplaud.db.session import init_db, session_scope
    from localplaud.worker.pipeline import process_file

    init_db()
    audio = tmp_path / "cloud.wav"
    audio.write_bytes(b"RIFFfake")
    with session_scope() as s:
        s.add(
            PlaudFile(
                id="cloud-only",
                filename="r",
                status=FileStatus.downloaded,
                audio_path=str(audio),
                transcripts=[
                    TranscriptRow(
                        provider="plaud",
                        source="cloud",
                        text="paid cloud text",
                        segments=[{"text": "paid cloud text", "start": 0.0, "end": 1.0}],
                    )
                ],
            )
        )

    counters = {"asr": 0, "sum": 0, "mm": 0, "emb": 0}
    _install_fakes(monkeypatch, counters)
    process_file("cloud-only")
    assert counters == {"asr": 1, "sum": 1, "mm": 1, "emb": 1}

    with session_scope() as s:
        f = s.get(PlaudFile, "cloud-only")
        assert {t.source for t in f.transcripts} == {"cloud", "local"}
        assert f.transcript is not None
        assert f.transcript.source == "local"
        assert f.transcript.text == "hello world again"

    # Resume uses the local transcript and never falls back to the Plaud copy.
    process_file("cloud-only")
    assert counters == {"asr": 1, "sum": 1, "mm": 1, "emb": 1}


def test_migration_mode_can_explicitly_reuse_cloud_transcript(monkeypatch, tmp_path):
    _reset_db(monkeypatch, tmp_path)
    monkeypatch.setenv("LOCALPLAUD_PIPELINE__ARTIFACT_MODE", "migration")
    monkeypatch.setenv("LOCALPLAUD_PIPELINE__PREFER_CLOUD_ARTIFACTS", "true")
    from localplaud.config import get_settings
    from localplaud.db.models import FileStatus, PlaudFile
    from localplaud.db.models import Transcript as TranscriptRow
    from localplaud.db.session import init_db, session_scope
    from localplaud.worker.pipeline import process_file

    settings = get_settings(reload=True)
    init_db()
    audio = tmp_path / "migration.wav"
    audio.write_bytes(b"RIFFfake")
    with session_scope() as s:
        s.add(
            PlaudFile(
                id="migration",
                status=FileStatus.downloaded,
                audio_path=str(audio),
                transcripts=[
                    TranscriptRow(
                        provider="plaud",
                        source="cloud",
                        text="cloud text",
                        segments=[{"text": "cloud text", "start": 0.0, "end": 1.0}],
                    )
                ],
            )
        )

    counters = {"asr": 0, "sum": 0, "mm": 0, "emb": 0}
    _install_fakes(monkeypatch, counters)
    process_file("migration", settings=settings)
    assert counters == {"asr": 0, "sum": 1, "mm": 1, "emb": 1}
    with session_scope() as s:
        assert [t.source for t in s.get(PlaudFile, "migration").transcripts] == ["cloud"]


def test_silent_audio_completes_without_generating_invented_artifacts(monkeypatch, tmp_path):
    _reset_db(monkeypatch, tmp_path)
    from localplaud.asr.base import Transcript
    from localplaud.db.models import FileStatus, PlaudFile, StageName, StageStatus
    from localplaud.db.session import init_db, session_scope
    from localplaud.worker import pipeline

    init_db()
    audio = tmp_path / "silent.wav"
    audio.write_bytes(b"fixture")
    with session_scope() as session:
        session.add(
            PlaudFile(
                id="silent",
                filename="Original date",
                audio_path=str(audio),
                status=FileStatus.downloaded,
                origin="local",
            )
        )
    calls = []

    def no_speech(*args, **kwargs):
        calls.append("asr")
        return Transcript(segments=[], provider="faster-whisper", model="large-v3-turbo")

    def forbidden(*args, **kwargs):
        raise AssertionError("Empty speech must never invoke a downstream model")

    monkeypatch.setattr(pipeline.transcribe, "run_asr", no_speech)
    monkeypatch.setattr(pipeline.summarize, "generate_recording_title", forbidden)
    monkeypatch.setattr(pipeline.summarize, "summarize", forbidden)
    monkeypatch.setattr(pipeline.mindmap, "generate_mind_map", forbidden)
    monkeypatch.setattr(pipeline, "diarize", forbidden)
    pipeline.process_file("silent")
    pipeline.process_file("silent")
    pipeline.process_derived_artifacts("silent")
    assert calls == ["asr"]
    with session_scope() as session:
        row = session.get(PlaudFile, "silent")
        assert row.status == FileStatus.done
        assert row.local_transcript.text == ""
        assert row.local_transcript.source == "local"
        assert row.generated_title is None
        assert row.display_title == "Original date"
        assert not row.summaries and not row.chunks
        assert row.pipeline_retry_count == 0
        stages = {run.stage: run for run in row.stage_runs}
        assert stages[StageName.transcribe].status == StageStatus.completed
        for stage in (
            StageName.align,
            StageName.diarize,
            StageName.correct,
            StageName.summarize,
            StageName.mind_map,
            StageName.index,
        ):
            assert stages[stage].status == StageStatus.skipped


@pytest.mark.parametrize("kind,preserved", [("ai_polish", False), ("user_edit", True)])
def test_empty_reasr_does_not_revive_machine_text_but_preserves_human_text(
    monkeypatch, tmp_path, kind, preserved
):
    _reset_db(monkeypatch, tmp_path)
    from localplaud.asr.base import Transcript as AsrTranscript
    from localplaud.config import get_settings
    from localplaud.db.models import FileStatus, PlaudFile, Transcript, TranscriptRevision
    from localplaud.db.session import init_db, session_scope
    from localplaud.worker import pipeline

    init_db()
    audio = tmp_path / "empty.wav"
    audio.write_bytes(b"fixture")
    with session_scope() as session:
        row = PlaudFile(
            id="re-asr",
            filename="Original",
            origin="local",
            audio_path=str(audio),
            status=FileStatus.downloaded,
        )
        raw = Transcript(
            file_id="re-asr",
            source="local",
            provider="fake",
            text="old text",
            segments=[{"text": "old text", "start": 0, "end": 1}],
        )
        session.add(row)
        session.add(raw)
        session.flush()
        session.add(
            TranscriptRevision(
                file_id="re-asr",
                base_transcript_id=raw.id,
                revision=1,
                source="local",
                kind=kind,
                text="old text",
                segments=[{"text": "old text", "start": 0, "end": 1}],
            )
        )
    settings = get_settings().model_copy(deep=True)
    for stage in ("align", "diarize", "polish", "summarize", "mind_map", "index"):
        setattr(settings.pipeline, stage, False)
    monkeypatch.setattr(
        pipeline.transcribe,
        "run_asr",
        lambda *a: AsrTranscript(segments=[], provider="fake", model="turbo"),
    )
    monkeypatch.setattr(pipeline, "_ensure_generated_title", lambda *a: False)
    pipeline.process_file("re-asr", settings, force=True)
    with session_scope() as session:
        row = session.get(PlaudFile, "re-asr")
        assert row.local_transcript.text == ""
        assert row.corrected_transcript.text == ("old text" if preserved else "")
        assert row.transcript_revisions[0].text == "old text"
        assert len(row.transcript_revisions) == (1 if preserved else 2)


@pytest.mark.parametrize(
    "kind", ["speech_cleanup", "speech_retranscribe", "user_edit", "restore", "vocabulary"]
)
def test_context_polish_follows_acoustic_revision_without_reviving_raw(monkeypatch, tmp_path, kind):
    _reset_db(monkeypatch, tmp_path)
    from localplaud.asr.base import Segment
    from localplaud.asr.base import Transcript as AsrTranscript
    from localplaud.config import get_settings
    from localplaud.db.models import PlaudFile, Transcript, TranscriptRevision
    from localplaud.db.session import init_db, session_scope
    from localplaud.worker import pipeline

    init_db()
    audio = tmp_path / "speech.wav"
    audio.write_bytes(b"fixture")
    kept = {"text": "口琴社要辦銀心派對", "start": 1.0, "end": 2.0, "speaker": "SPEAKER_00"}
    discarded = {"text": "Thank you", "start": 8.0, "end": 9.0, "speaker": "SPEAKER_00"}
    with session_scope() as session:
        row = PlaudFile(id="context", origin="local", audio_path=str(audio), filename="fixture")
        session.add(row)
        raw = Transcript(
            file_id="context",
            source="local",
            provider="fake",
            language="zh",
            segments=[kept, discarded],
            text=kept["text"] + "\nThank you",
        )
        session.add(raw)
        session.flush()
        session.add(
            TranscriptRevision(
                file_id="context",
                base_transcript_id=raw.id,
                revision=1,
                source="local",
                kind=kind,
                note="vocabulary:manual rules=1" if kind == "vocabulary" else None,
                segments=[kept],
                text=kept["text"],
            )
        )
    settings = get_settings().model_copy(deep=True)
    for stage in ("transcribe", "align", "diarize", "summarize", "mind_map", "index"):
        setattr(settings.pipeline, stage, False)
    settings.pipeline.polish = True
    calls = []

    def correct(transcript, _settings, **kwargs):
        calls.append(transcript.text)
        assert transcript.text == kept["text"]
        assert len(transcript.segments) == 1
        return {
            "transcript": AsrTranscript(
                segments=[Segment(text="口琴社要辦迎新派對", start=1, end=2, speaker="SPEAKER_00")],
                language="zh",
            ),
            "provider": "fake",
            "model": "test-model",
            "prompt_version": "transcript-polish/v4",
            "detail": {},
        }

    monkeypatch.setattr(pipeline.polish, "polish_transcript", correct)
    monkeypatch.setattr(pipeline, "_ensure_generated_title", lambda *a: False)
    pipeline.process_file("context", settings)
    pipeline.process_file("context", settings)
    expected_calls = 1 if kind.startswith("speech_") else 0
    assert len(calls) == expected_calls
    with session_scope() as session:
        row = session.get(PlaudFile, "context")
        assert row.local_transcript.text.endswith("Thank you")
        assert row.transcript_revisions[0].text == kept["text"]
        current = row.corrected_transcript_for_source("local")
        assert len(current.segments) == 1
        assert current.segments[0]["start"] == 1
        assert current.segments[0]["end"] == 2
        if expected_calls:
            assert current.kind == "ai_polish_after_speech"
            assert current.text == "口琴社要辦迎新派對"
            assert current.provider == "fake" and current.model == "test-model"
            assert len(row.transcript_revisions) == 2
        else:
            assert current.kind == kind
            assert current.text == kept["text"]
            assert len(row.transcript_revisions) == 1

    if expected_calls:
        # Simulate raw replacement, including its detached historical pointers.
        kept["text"] = "課程銀心派對"
        with session_scope() as session:
            row = session.get(PlaudFile, "context")
            for previous in row.transcript_revisions:
                previous.base_transcript_id = None
            row.local_transcript.text = kept["text"]
            row.local_transcript.segments = [dict(kept)]
        pipeline.process_derived_artifacts("context", settings)
        assert calls == ["口琴社要辦銀心派對", "課程銀心派對"]
        with session_scope() as session:
            row = session.get(PlaudFile, "context")
            assert row.corrected_transcript.kind == "ai_polish"
            assert len(row.transcript_revisions) == 3


@pytest.mark.parametrize("old_kind", ["ai_polish", "vocabulary", "speech_cleanup"])
def test_notes_retry_automatically_upgrades_raw_correction_and_preserves_on_review_failure(
    monkeypatch, tmp_path, old_kind
):
    _reset_db(monkeypatch, tmp_path)
    from localplaud.asr.base import Segment
    from localplaud.asr.base import Transcript as AsrTranscript
    from localplaud.config import get_settings
    from localplaud.db.models import PlaudFile, StageName, Summary, Transcript, TranscriptRevision
    from localplaud.db.session import init_db, session_scope
    from localplaud.llm.base import LLMTransientError
    from localplaud.worker import pipeline

    init_db()
    with session_scope() as db:
        db.add(PlaudFile(id="upgrade", origin="local", filename="fixture"))
        raw = Transcript(
            file_id="upgrade",
            source="local",
            provider="fake-asr",
            text="社團銀心派對",
            segments=[{"text": "社團銀心派對", "start": 0, "end": 1, "speaker": "a"}],
        )
        db.add(raw)
        db.flush()
        db.add(
            TranscriptRevision(
                file_id="upgrade",
                base_transcript_id=raw.id if old_kind == "ai_polish" else None,
                revision=1,
                source="local",
                kind=old_kind,
                provider="old",
                model="old",
                prompt_version="transcript-polish/v2",
                text="AI invented a deadline",
                segments=[{"text": "AI invented a deadline", "start": 0, "end": 1, "speaker": "a"}],
            )
        )
        db.add(
            Summary(
                file_id="upgrade",
                source="local",
                template="plaud-autopilot",
                content_md="existing notes",
            )
        )
    settings = get_settings().model_copy(deep=True)
    settings.pipeline.polish = True
    counts = {"asr": 0, "sum": 0, "mm": 0, "emb": 0}
    _install_fakes(monkeypatch, counts)
    failed = True
    inputs = []

    def correct(transcript, _settings, **kwargs):
        inputs.append(transcript.text)
        assert transcript.text == "社團銀心派對"
        if failed:
            raise LLMTransientError("review unavailable")
        return {
            "transcript": AsrTranscript(
                segments=[Segment(text="社團迎新派對", start=0, end=1, speaker="a")]
            ),
            "provider": "fake",
            "model": "test",
            "prompt_version": "transcript-polish/v4",
            "detail": {},
        }

    monkeypatch.setattr(pipeline.polish, "polish_transcript", correct)
    pipeline.process_derived_artifacts("upgrade", settings)
    with session_scope() as db:
        r = db.get(PlaudFile, "upgrade")
        assert len(r.transcript_revisions) == 1
        assert r.summaries[0].content_md == "existing notes"
        assert r.status.value == "partial"
        assert r.audio_path is None
        r.pipeline_next_retry_at = None
    assert counts == {"asr": 0, "sum": 0, "mm": 0, "emb": 0}
    failed = False
    generate_notes = pipeline.summarize.summarize

    def notes_unavailable(*args, **kwargs):
        raise LLMTransientError("notes unavailable")

    monkeypatch.setattr(pipeline.summarize, "summarize", notes_unavailable)
    assert pipeline.process_pending(settings) == 1
    with session_scope() as db:
        r = db.get(PlaudFile, "upgrade")
        assert r.status.value == "partial"
        r.pipeline_next_retry_at = None
        assert r.corrected_transcript.text == "社團迎新派對"
    monkeypatch.setattr(pipeline.summarize, "summarize", generate_notes)
    assert pipeline.process_pending(settings) == 1
    pipeline.process_derived_artifacts("upgrade", settings)
    assert counts["asr"] == 0
    assert inputs == ["社團銀心派對"] * 2
    with session_scope() as db:
        r = db.get(PlaudFile, "upgrade")
        assert r.corrected_transcript.text == "社團迎新派對"
        assert len(r.transcript_revisions) == 2
        assert all(n.input_transcript_revision == 2 for n in r.summaries)
        assert all(c.input_transcript_revision == 2 for c in r.chunks)
        assert next(x for x in r.stage_runs if x.stage == StageName.correct).attempts == 2
        assert r.status.value == "done"


def test_execution_only_connection_settings_do_not_invalidate_completed_stages():
    from localplaud.worker.pipeline import _profile_stage_matches

    def snapshot(**configuration):
        base = {"api_mode": "responses", "polish_chunk_chars": 8000, "summary_chunk_chars": 32000}
        return {
            "stages": {
                "correct": {
                    "connection": "llm:ai-gateway",
                    "model": "sky-quality",
                    "configuration": base | {"timeout_seconds": 900} | configuration,
                }
            }
        }

    old = snapshot()
    assert _profile_stage_matches(old, snapshot(timeout_seconds=1800), "correct")
    assert _profile_stage_matches(old, snapshot(summary_chunk_chars=6000), "correct")
    assert _profile_stage_matches(old, snapshot(quota_reserve_percent=10), "correct")
    assert not _profile_stage_matches(old, snapshot(polish_chunk_chars=4000), "correct")
    assert not _profile_stage_matches(old, snapshot(reasoning_effort="low"), "correct")


@pytest.mark.parametrize("force", [False, True])
def test_timestamp_validation_preserves_forced_evidence_only_for_reused_asr(
    monkeypatch, tmp_path, force
):
    _reset_db(monkeypatch, tmp_path)
    from localplaud.asr.base import Segment, Transcript, Word
    from localplaud.config import get_settings
    from localplaud.db.models import FileStatus, PlaudFile, StageName, StageRun, StageStatus
    from localplaud.db.models import Transcript as StoredTranscript
    from localplaud.db.session import init_db, session_scope
    from localplaud.worker import pipeline

    settings = get_settings()
    settings.pipeline.summarize = settings.pipeline.mind_map = settings.pipeline.index = False
    settings.pipeline.diarize = False
    init_db()
    audio = tmp_path / "original.wav"
    audio.write_bytes(b"retained raw audio")
    segments = [
        {
            "text": "hello world",
            "start": 0,
            "end": 1,
            "words": [
                {"text": "hello", "start": 0, "end": 0.5},
                {"text": "world", "start": 0.5, "end": 1},
            ],
        }
    ]
    with session_scope() as session:
        session.add(PlaudFile(id="aligned", status=FileStatus.done, audio_path=str(audio)))
        session.add(
            StoredTranscript(
                file_id="aligned",
                source="local",
                provider="mlx-whisper",
                model="turbo",
                text="hello world",
                segments=segments,
            )
        )
        session.add(
            StageRun(
                file_id="aligned",
                stage=StageName.align,
                status=StageStatus.completed,
                provider="whisperx",
                model="wav2vec2-auto",
                resolved_profile_snapshot={"stages": {"align": {"provider_type": "whisperx"}}},
                detail={
                    "forced_alignment": True,
                    "word_count": 2,
                    "implementation_version": "verified-version",
                },
            )
        )
    monkeypatch.setattr(pipeline, "_ensure_generated_title", lambda *a, **kw: None)
    calls = []

    def asr(*a, **kw):
        calls.append(1)
        return Transcript(
            provider="mlx-whisper",
            model="turbo",
            segments=[
                Segment(
                    text="hello world",
                    start=0,
                    end=1,
                    words=[
                        Word(text="hello", start=0, end=0.5),
                        Word(text="world", start=0.5, end=1),
                    ],
                )
            ],
        )

    monkeypatch.setattr(pipeline.transcribe, "run_asr", asr)
    pipeline.process_file("aligned", settings, force=force)
    with session_scope() as session:
        row = session.get(PlaudFile, "aligned")
        run = next(r for r in row.stage_runs if r.stage == StageName.align)
        assert run.detail["forced_alignment"] is (not force)
        if not force:
            assert run.provider == "whisperx"
            assert run.detail["implementation_version"] == "verified-version"
            assert run.detail["timing_validation"]["forced_alignment"] is False
            assert row.local_transcript.segments == segments
        assert calls == ([1] if force else [])


def test_correction_degradation_survives_reuse_and_does_not_retry(monkeypatch, tmp_path):
    _reset_db(monkeypatch, tmp_path)
    from localplaud.asr.base import Segment
    from localplaud.asr.base import Transcript as AsrTranscript
    from localplaud.config import get_settings
    from localplaud.db.models import PlaudFile, StageName, Transcript, TranscriptRevision
    from localplaud.db.session import init_db, session_scope
    from localplaud.worker import pipeline, polish

    init_db()
    audio = tmp_path / "speech.wav"
    audio.write_bytes(b"fixture")
    segments = [
        {"text": "口琴社要辦銀心派對", "start": 1.0, "end": 2.0, "speaker": "SPEAKER_00"},
        {"text": "很長很長的一段", "start": 3.0, "end": 9.0, "speaker": "SPEAKER_01"},
    ]
    with session_scope() as session:
        session.add(PlaudFile(id="degraded", origin="local", audio_path=str(audio),
                              filename="fixture"))
        raw = Transcript(file_id="degraded", source="local", provider="fake", language="zh",
                         segments=segments, text="\n".join(s["text"] for s in segments))
        session.add(raw)
        session.flush()
        session.add(TranscriptRevision(file_id="degraded", base_transcript_id=raw.id, revision=1,
                                       source="local", kind="speech_cleanup", segments=segments,
                                       text=raw.text))
    settings = get_settings().model_copy(deep=True)
    for stage in ("transcribe", "align", "diarize", "summarize", "mind_map", "index"):
        setattr(settings.pipeline, stage, False)
    settings.pipeline.polish = True
    calls = []

    def correct(transcript, _settings, **kwargs):
        calls.append(1)
        return {
            "transcript": AsrTranscript(
                segments=[
                    Segment(text="口琴社要辦迎新派對", start=1, end=2, speaker="SPEAKER_00"),
                    Segment(text="很長很長的一段", start=3, end=9, speaker="SPEAKER_01"),
                ],
                language="zh",
            ),
            "provider": "fake",
            "model": "test-model",
            "prompt_version": polish.PROMPT_VERSION,
            # Segment 1's correction never fit the output budget.
            "detail": {"truncated_segment_ids": [1], "kept_truncated_segments": 1,
                       "review": {"truncated_segment_ids": [1]}},
        }

    monkeypatch.setattr(pipeline.polish, "polish_transcript", correct)
    monkeypatch.setattr(pipeline, "_ensure_generated_title", lambda *a: False)

    def correct_run():
        with session_scope() as session:
            row = session.get(PlaudFile, "degraded")
            run = next(r for r in row.stage_runs if r.stage == StageName.correct)
            return str(run.status), dict(run.detail), row.pipeline_retry_count

    pipeline.process_file("degraded", settings)
    status, detail, retries = correct_run()
    assert status == "completed" and retries == 0
    assert detail["truncated_segment_ids"] == [1]
    with session_scope() as session:
        current = session.get(PlaudFile, "degraded").corrected_transcript_for_source("local")
        assert current.resolved_profile_snapshot["correction_degraded"] == {
            "polish": [1], "review": [1]
        }

    # A later run reuses the correction; its degradation stays visible.
    pipeline.process_file("degraded", settings)
    assert calls == [1]
    status, detail, retries = correct_run()
    assert status == "completed" and detail["reused"] is True and retries == 0
    assert detail["truncated_segment_ids"] == [1]
    assert detail["review"] == {"truncated_segment_ids": [1]}
    with session_scope() as session:
        from localplaud.api.app import _correction_degraded_segments

        row = session.get(PlaudFile, "degraded")
        current = row.corrected_transcript_for_source("local")
        assert [item["index"] for item in _correction_degraded_segments(
            row.transcript_revisions, current)] == [1]
