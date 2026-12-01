"""Markdown export against a seeded temporary SQLite database."""

from io import BytesIO

import pytest
from docx import Document
from pypdf import PdfReader

import localplaud.config as config
import localplaud.db.session as db_session
from localplaud.db.models import PlaudFile, Summary, Transcript, UserNote
from localplaud.db.session import init_db, session_scope
from localplaud.export_formats import render_notes, render_transcript
from localplaud.exporter import export_to_file, render_markdown

FILE_ID = "dab5c6ca728964152f32d93ed76c1950"


def _fresh_db(monkeypatch, tmp_path):
    """Point settings at a tmp sqlite file and reset the engine singletons."""
    db_file = tmp_path / "localplaud-test.db"
    monkeypatch.setenv("LOCALPLAUD_STORE__DATABASE_URL", f"sqlite:///{db_file}")
    monkeypatch.chdir(tmp_path)  # avoid picking up a real config.toml/.env
    config.get_settings(reload=True)
    monkeypatch.setattr(db_session, "_engine", None)
    monkeypatch.setattr(db_session, "_Session", None)


@pytest.fixture
def seeded_db(monkeypatch, tmp_path):
    _fresh_db(monkeypatch, tmp_path)
    init_db()
    with session_scope() as session:
        f = PlaudFile(
            id=FILE_ID,
            filename="2026-07-09 15:38:57",
            start_time_ms=1783582737000,
            duration_ms=2489000,
        )
        f.transcript = Transcript(
            provider="dummy",
            has_speakers=True,
            text="hello there\ngeneral kenobi",
            segments=[
                {"text": "hello there", "start": 0.0, "end": 1.5, "speaker": "SPEAKER_00"},
                {"text": "general kenobi", "start": 65.2, "end": 67.0, "speaker": "SPEAKER_01"},
                {"text": "繁體中文與 English <test> & symbols", "start": 70.0, "end": 73.0, "speaker": "SPEAKER_00"},
            ],
        )
        f.summaries = [
            Summary(
                template="default",
                title="A Chat",
                content_md="# A Chat\n\n繁體中文 **重點**。\n\n- 決策一\n- Decision two",
            ),
            Summary(template="meeting", title="Standup", content_md="# Standup\n\nDecisions."),
        ]
        f.user_notes = [
            UserNote(
                title="Launch answer",
                content_md="The team decided to ship.",
                source_type="ask",
                citations=[{"file_id": FILE_ID, "filename": "A Chat", "start": 65.2}],
            )
        ]
        session.add(f)
    return tmp_path


def test_render_markdown_contains_everything(seeded_db):
    md = render_markdown(FILE_ID)
    assert "# 2026-07-09 15:38:57" in md
    assert "## Default: A Chat" in md
    assert "## Meeting: Standup" in md
    assert "## Launch answer" in md
    assert "The team decided to ship." in md
    assert "- A Chat @ 01:05" in md
    assert "## Transcript" in md
    assert "**[00:00] Speaker 1:** hello there" in md
    assert "**[01:05] Speaker 2:** general kenobi" in md


def test_render_markdown_missing_file_raises(seeded_db):
    with pytest.raises(ValueError):
        render_markdown("nope")


def test_render_markdown_handles_bare_file(seeded_db):
    with session_scope() as session:
        session.add(PlaudFile(id="bare", filename="no extras"))
    md = render_markdown("bare")
    assert "# no extras" in md
    assert "## Transcript" not in md


def test_export_to_file_writes_default_path(seeded_db):
    path = export_to_file(FILE_ID)
    assert path.name == "export.md"
    assert path.parent.name == FILE_ID
    assert "## Transcript" in path.read_text(encoding="utf-8")


def test_export_to_file_explicit_dest(seeded_db, tmp_path):
    dest = tmp_path / "out" / "note.md"
    path = export_to_file(FILE_ID, dest)
    assert path == dest
    assert dest.exists()


def test_transcript_portable_formats_and_options(seeded_db):
    txt, media = render_transcript(FILE_ID, "txt", timestamps=False, speakers=False)
    assert media == "text/plain"
    assert b"hello there" in txt and b"[00:00]" not in txt and b"SPEAKER_00" not in txt

    srt, _ = render_transcript(FILE_ID, "srt")
    assert b"00:00:00,000 --> 00:00:01,500" in srt
    assert b"Speaker 1: hello there" in srt
    vtt, _ = render_transcript(FILE_ID, "vtt")
    assert vtt.startswith(b"WEBVTT\n") and b"00:01:05.200" in vtt

    for fmt, cue in (
        ("srt", b"00:00:00,000 --> 00:00:01,500"),
        ("vtt", b"00:00:00.000 --> 00:00:01.500"),
    ):
        labeled, _ = render_transcript(FILE_ID, fmt, timestamps=False, speakers=True)
        unlabeled, _ = render_transcript(FILE_ID, fmt, timestamps=False, speakers=False)
        assert cue + b"\nSpeaker 1: hello there" in labeled
        assert cue + b"\nhello there" in unlabeled


def test_transcript_document_formats_and_options(seeded_db):
    docx_bytes, docx_media = render_transcript(
        FILE_ID, "docx", timestamps=False, speakers=False
    )
    assert docx_media.endswith("wordprocessingml.document")
    document = Document(BytesIO(docx_bytes))
    docx_text = "\n".join(paragraph.text for paragraph in document.paragraphs)
    assert "繁體中文與 English <test> & symbols" in docx_text
    assert "SPEAKER_00" not in docx_text and "[00:00]" not in docx_text
    assert document.sections[0].top_margin.inches == pytest.approx(1.0)

    pdf_bytes, pdf_media = render_transcript(FILE_ID, "pdf")
    assert pdf_media == "application/pdf" and pdf_bytes.startswith(b"%PDF-")
    reader = PdfReader(BytesIO(pdf_bytes))
    assert len(reader.pages) >= 1
    pdf_text = "\n".join(page.extract_text() or "" for page in reader.pages)
    assert "Speaker 1" in pdf_text and "00:00" in pdf_text
    assert "繁體中文" in pdf_text


def test_notes_portable_formats(seeded_db):
    markdown, _ = render_notes(FILE_ID, "md")
    assert b"## A Chat" in markdown and b"## Launch answer" in markdown

    docx_bytes, docx_media = render_notes(FILE_ID, "docx")
    assert docx_media.endswith("wordprocessingml.document")
    document = Document(BytesIO(docx_bytes))
    text = "\n".join(paragraph.text for paragraph in document.paragraphs)
    assert "繁體中文 重點。" in text and "決策一" in text and "Launch answer" in text
    assert "**" not in text
    assert any(paragraph.style.name == "List Bullet" for paragraph in document.paragraphs)

    pdf_bytes, pdf_media = render_notes(FILE_ID, "pdf")
    assert pdf_media == "application/pdf" and pdf_bytes.startswith(b"%PDF-")
    reader = PdfReader(BytesIO(pdf_bytes))
    pdf_text = "\n".join(page.extract_text() or "" for page in reader.pages)
    assert "繁體中文" in pdf_text and "Launch answer" in pdf_text


def test_independent_export_excludes_imported_plaud_artifacts(monkeypatch, tmp_path):
    _fresh_db(monkeypatch, tmp_path)
    init_db()
    with session_scope() as session:
        file = PlaudFile(id="imported", filename="Imported only")
        file.transcripts = [
            Transcript(
                provider="plaud",
                source="cloud",
                text="paid transcript",
                segments=[{"text": "paid transcript", "start": 0.0, "end": 1.0}],
            )
        ]
        file.summaries = [
            Summary(template="plaud", source="cloud", content_md="paid note")
        ]
        session.add(file)

    md = render_markdown("imported")
    assert "# Imported only" in md
    assert "paid transcript" not in md
    assert "paid note" not in md
