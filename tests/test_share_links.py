"""Public read-only recording share links."""

from __future__ import annotations

from urllib.parse import urlsplit

import pytest


@pytest.fixture
def clients(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    import localplaud.db.session as db_session
    from localplaud.config import get_settings

    monkeypatch.setenv("LOCALPLAUD_STORE__DATABASE_URL", f"sqlite:///{tmp_path/'share.db'}")
    monkeypatch.setenv("LOCALPLAUD_POLLER__DOWNLOAD_DIR", str(tmp_path / "audio"))
    monkeypatch.setenv("LOCALPLAUD_API__LOGIN_PASSWORD", "share-test-password")
    monkeypatch.setenv("LOCALPLAUD_API__SESSION_SECRET", "share-test-session-secret")
    monkeypatch.setenv("LOCALPLAUD_API__SESSION_COOKIE_SECURE", "false")
    monkeypatch.setattr(db_session, "_engine", None)
    monkeypatch.setattr(db_session, "_Session", None)
    get_settings(reload=True)

    from localplaud.api.app import app
    from localplaud.db.session import init_db

    init_db()
    authenticated = TestClient(app, base_url="http://localplaud.test")
    login = authenticated.post(
        "/login", data={"password": "share-test-password"}, follow_redirects=False
    )
    assert login.status_code == 303
    public = TestClient(app, base_url="http://localplaud.test")
    return authenticated, public, tmp_path


def _seed_recording(tmp_path, *, file_id="recording", trash=False):
    from localplaud.db.models import (
        FileStatus,
        PlaudFile,
        Speaker,
        StageName,
        StageRun,
        StageStatus,
        Summary,
        Transcript,
        TranscriptRevision,
    )
    from localplaud.db.session import session_scope

    audio = tmp_path / f"{file_id}.mp3"
    audio.write_bytes(bytes(range(100)))
    with session_scope() as session:
        recording = PlaudFile(
            id=file_id,
            filename="Cloud title",
            local_title="Local weekly sync",
            status=FileStatus.done,
            duration_ms=65_000,
            start_time_ms=1_783_582_737_000,
            audio_path=str(audio),
            is_trash=trash,
        )
        session.add(recording)
        session.flush()
        transcript = Transcript(
            file_id=file_id,
            provider="faster-whisper",
            source="local",
            text="raw local transcript",
            segments=[
                {
                    "text": "raw local transcript",
                    "start": 1.0,
                    "end": 3.0,
                    "speaker": "SPEAKER_00",
                }
            ],
            has_speakers=True,
        )
        session.add(transcript)
        session.flush()
        session.add(
            TranscriptRevision(
                file_id=file_id,
                base_transcript_id=transcript.id,
                revision=1,
                source="local",
                text="corrected canonical line",
                segments=[
                    {
                        "text": "corrected canonical line",
                        "start": 1.0,
                        "end": 3.0,
                        "speaker": "SPEAKER_00",
                    }
                ],
                has_speakers=True,
            )
        )
        session.add(Speaker(file_id=file_id, key="SPEAKER_00", display_name="Alice Chen"))
        session.add(
            Summary(
                file_id=file_id,
                template="meeting",
                title="Meeting notes",
                content_md="Local generated note",
                source="local",
                input_transcript_source="local",
            )
        )
        session.add(
            Summary(
                file_id=file_id,
                template="cloud-import",
                title="Plaud note",
                content_md="paid cloud note must stay private",
                source="cloud",
            )
        )
        session.add(
            Summary(
                file_id=file_id,
                template="cloud-derived-local",
                title="Mislabelled note",
                content_md="cloud-derived local note must stay hidden",
                source="local",
                input_transcript_source="cloud",
            )
        )
        session.add(
            Summary(
                file_id=file_id,
                template="mind_map",
                title="Old map",
                content_md="stale map must stay hidden",
                source="local",
                input_transcript_source="local",
            )
        )
        session.add(
            StageRun(
                file_id=file_id,
                stage=StageName.mind_map,
                status=StageStatus.completed,
                detail={"stale": True},
            )
        )
    return audio.read_bytes()


def _create_link(client, file_id="recording") -> dict:
    response = client.post(f"/api/files/{file_id}/share-link")
    assert response.status_code == 200
    return response.json()


def _share_path(link: dict) -> str:
    return urlsplit(link["url"]).path


def test_create_and_get_active_share_link(clients):
    authenticated, public, tmp_path = clients
    _seed_recording(tmp_path)

    created = _create_link(authenticated)
    token = _share_path(created).removeprefix("/share/")
    assert created["active"] is True
    assert len(token) >= 40
    assert created["url"] == f"http://localplaud.test/share/{token}"
    assert created["created_at"] and created["last_used_at"] is None

    fetched = authenticated.get("/api/files/recording/share-link")
    assert fetched.status_code == 200
    assert fetched.json() == created
    assert _create_link(authenticated) == created
    assert public.get("/api/files/recording/share-link").status_code == 401


def test_public_page_is_local_read_only_and_noindex(clients):
    authenticated, public, tmp_path = clients
    _seed_recording(tmp_path)
    path = _share_path(_create_link(authenticated))

    page = public.get(path)
    assert page.status_code == 200
    assert page.headers["X-Robots-Tag"] == "noindex, nofollow"
    assert '<meta name="robots" content="noindex">' in page.text
    assert "Local weekly sync" in page.text
    assert "corrected canonical line" in page.text
    assert "raw local transcript" not in page.text
    assert "Alice Chen" in page.text
    assert "Local generated note" in page.text
    # Transcript minimap ships with the transcript view.
    assert 'id="minimap"' in page.text
    assert "paint" in page.text and "data-start" in page.text
    assert "paid cloud note must stay private" not in page.text
    assert "cloud-derived local note must stay hidden" not in page.text
    # Link-preview and assistant fetchers probe with HEAD before reading.
    assert public.head(path).status_code == 200
    assert "stale map must stay hidden" not in page.text
    assert "Ask localplaud" not in page.text


def test_public_audio_supports_ranges_and_dies_on_revoke(clients):
    authenticated, public, tmp_path = clients
    audio = _seed_recording(tmp_path)
    path = _share_path(_create_link(authenticated))

    ranged = public.get(f"{path}/audio", headers={"Range": "bytes=10-19"})
    assert ranged.status_code == 206
    assert ranged.content == audio[10:20]
    assert ranged.headers["Content-Range"] == "bytes 10-19/100"
    assert ranged.headers["X-Robots-Tag"] == "noindex, nofollow"

    # Whoever can play the shared audio can also download it as a named file.
    assert f'href="{path}/audio?download=1"' in public.get(path).text
    saved = public.get(f"{path}/audio?download=1")
    assert saved.status_code == 200 and saved.content == audio
    assert saved.headers["Content-Disposition"].startswith("attachment;")
    assert ".mp3" in saved.headers["Content-Disposition"]
    assert "attachment" not in public.get(f"{path}/audio").headers.get("Content-Disposition", "")

    assert authenticated.delete("/api/files/recording/share-link").status_code == 200
    assert authenticated.delete("/api/files/recording/share-link").status_code == 200
    assert public.get(f"{path}/audio").status_code == 404


def test_revoke_and_recreate_never_revives_old_token(clients):
    authenticated, public, tmp_path = clients
    _seed_recording(tmp_path)
    first = _create_link(authenticated)
    first_path = _share_path(first)

    assert authenticated.delete("/api/files/recording/share-link").json() == {"ok": True}
    assert public.get(first_path).status_code == 404
    assert public.get(f"{first_path}/audio").status_code == 404
    assert authenticated.get("/api/files/recording/share-link").json()["active"] is False

    second = _create_link(authenticated)
    assert second["url"] != first["url"]
    assert public.get(_share_path(second)).status_code == 200
    assert public.get(first_path).status_code == 404


def test_unknown_and_trash_recordings_are_not_shareable(clients):
    authenticated, public, tmp_path = clients
    _seed_recording(tmp_path, file_id="trashed", trash=True)

    unknown = public.get("/share/not-a-real-token")
    assert unknown.status_code == 404
    assert unknown.headers["X-Robots-Tag"] == "noindex, nofollow"
    assert public.get("/share/not-a-real-token/audio").status_code == 404
    assert authenticated.post("/api/files/missing/share-link").status_code == 404
    assert authenticated.post("/api/files/trashed/share-link").status_code == 404

    _seed_recording(tmp_path, file_id="later-trashed")
    path = _share_path(_create_link(authenticated, "later-trashed"))
    from localplaud.db.models import PlaudFile
    from localplaud.db.session import session_scope

    with session_scope() as session:
        session.get(PlaudFile, "later-trashed").is_trash = True
    assert public.get(path).status_code == 404
    assert public.get(f"{path}/audio").status_code == 404


def test_cloud_only_transcript_never_appears_on_public_share(clients):
    authenticated, public, tmp_path = clients
    from localplaud.db.models import FileStatus, PlaudFile, Summary, Transcript
    from localplaud.db.session import session_scope

    with session_scope() as session:
        recording = PlaudFile(id="cloud-only", filename="Imported", status=FileStatus.done)
        recording.transcripts.append(
            Transcript(
                provider="plaud",
                source="cloud",
                text="paid cloud transcript must stay private",
                segments=[
                    {
                        "text": "paid cloud transcript must stay private",
                        "start": 0.0,
                        "end": 1.0,
                    }
                ],
            )
        )
        recording.summaries.append(
            Summary(
                template="plaud",
                source="cloud",
                content_md="paid cloud summary must stay private",
            )
        )
        session.add(recording)

    page = public.get(_share_path(_create_link(authenticated, "cloud-only")))
    assert page.status_code == 200
    assert "Transcript is not available yet." in page.text
    assert "paid cloud transcript must stay private" not in page.text
    assert "paid cloud summary must stay private" not in page.text


def test_notes_render_as_switchable_pages(clients):
    """Each note gets its own page with a pill switcher, like Plaud's pager."""
    authenticated, public, tmp_path = clients
    _seed_recording(tmp_path)
    from localplaud.db.models import Summary
    from localplaud.db.session import session_scope

    path = _share_path(_create_link(authenticated))

    # A single visible note renders without the switcher.
    single = public.get(path)
    assert single.status_code == 200
    assert 'class="note-tabs"' not in single.text
    assert 'id="note-page-1"' in single.text

    with session_scope() as session:
        session.add(
            Summary(
                file_id="recording",
                template="action_items",
                title="Action items",
                content_md="- follow up with Alice",
                source="local",
                input_transcript_source="local",
            )
        )

    page = public.get(path)
    assert page.status_code == 200
    # Both notes appear as tabs; the first page is visible, the second hidden.
    tabs = page.text.split('class="note-tabs"', 1)[1].split("</div>", 1)[0]
    assert ">Action items</button>" in tabs
    assert ">Meeting notes</button>" in tabs
    assert 'id="note-page-1" role="tabpanel"' in page.text
    assert 'id="note-page-2" role="tabpanel" aria-labelledby="note-tab-2" hidden' in page.text
    # Content still ships for both pages, and the switcher JS is wired.
    assert "follow up with Alice" in page.text
    assert "Local generated note" in page.text
    assert "data-note-tab" in page.text
    assert "buildOutline" in page.text


@pytest.mark.parametrize("show_notes", [False, True])
def test_share_audio_controls_do_not_require_shared_transcript(clients, show_notes):
    authenticated, public, tmp_path = clients
    audio = _seed_recording(tmp_path)
    response = authenticated.post(
        "/api/files/recording/share-link",
        json={"options": {"audio": True, "transcript": False, "notes": show_notes}},
    )
    assert response.status_code == 200
    path = _share_path(response.json())

    page = public.get(path)
    assert page.status_code == 200
    assert f'src="{path}/audio"' in page.text
    assert f'href="{path}/audio?download=1"' in page.text
    assert 'id="panel-transcript"' not in page.text
    assert 'id="tab-transcript"' not in page.text
    assert ('id="panel-summary"' in page.text) is show_notes
    assert ('role="tablist"' in page.text) is show_notes
    assert "corrected canonical line" not in page.text
    assert ("Local generated note" in page.text) is show_notes
    assert public.get(f"{path}/audio").content == audio
    assert public.get(f"{path}/audio?download=1").content == audio


def test_share_options_control_public_content(clients):
    authenticated, public, tmp_path = clients
    _seed_recording(tmp_path)
    created = _create_link(authenticated)
    assert created["options"] == {
        "audio": True,
        "transcript": True,
        "notes": True,
        "plaud_artifacts": False,
    }
    path = _share_path(created)

    disabled = authenticated.post(
        "/api/files/recording/share-link",
        json={
            "options": {
                "audio": False,
                "transcript": False,
                "notes": False,
                "plaud_artifacts": False,
            }
        },
    )
    assert disabled.status_code == 200
    assert disabled.json()["url"] == created["url"]
    assert disabled.json()["options"]["audio"] is False

    page = public.get(path)
    assert page.status_code == 200
    assert "Local weekly sync" in page.text
    assert "corrected canonical line" not in page.text
    assert "Local generated note" not in page.text
    assert "<audio" not in page.text and "download=1" not in page.text
    assert public.get(f"{path}/audio").status_code == 404
    assert public.get(f"{path}/audio?download=1").status_code == 404

    restored = authenticated.post(
        "/api/files/recording/share-link",
        json={
            "options": {
                "audio": True,
                "transcript": True,
                "notes": True,
                "plaud_artifacts": False,
            }
        },
    )
    assert restored.status_code == 200
    page = public.get(path)
    assert "corrected canonical line" in page.text
    assert "Local generated note" in page.text
    assert public.get(f"{path}/audio").status_code == 200


def test_plaud_imported_content_requires_explicit_opt_in_and_label(clients):
    authenticated, public, tmp_path = clients
    from localplaud.db.models import FileStatus, PlaudFile, Summary, Transcript
    from localplaud.db.session import session_scope

    with session_scope() as session:
        recording = PlaudFile(id="cloud-only", filename="Imported", status=FileStatus.done)
        recording.transcripts.append(
            Transcript(
                provider="plaud",
                source="cloud",
                text="imported cloud transcript line",
                segments=[
                    {"text": "imported cloud transcript line", "start": 0.0, "end": 1.0}
                ],
            )
        )
        recording.summaries.append(
            Summary(
                template="plaud",
                title="Plaud summary",
                source="cloud",
                content_md="imported cloud summary body",
            )
        )
        session.add(recording)

    path = _share_path(_create_link(authenticated, "cloud-only"))
    page = public.get(path)
    assert "imported cloud transcript line" not in page.text
    assert "imported cloud summary body" not in page.text

    enabled = authenticated.post(
        "/api/files/cloud-only/share-link",
        json={
            "options": {
                "audio": True,
                "transcript": True,
                "notes": True,
                "plaud_artifacts": True,
            }
        },
    )
    assert enabled.status_code == 200
    page = public.get(path)
    assert "imported cloud transcript line" in page.text
    assert "imported cloud summary body" in page.text
    assert "Imported from Plaud" in page.text


def test_page_view_updates_last_used_at(clients):
    authenticated, public, tmp_path = clients
    _seed_recording(tmp_path)
    created = _create_link(authenticated)
    assert created["last_used_at"] is None

    assert public.get(_share_path(created)).status_code == 200
    used = authenticated.get("/api/files/recording/share-link").json()["last_used_at"]
    assert used is not None


def test_missing_share_html_is_private_and_indistinguishable(clients):
    owner, public, tmp_path = clients
    _seed_recording(tmp_path)
    path = _share_path(_create_link(owner))
    owner.delete("/api/files/recording/share-link")
    headers = {"accept": "text/html", "accept-language": "zh-TW"}
    page = public.get(path, headers=headers)
    assert page.status_code == 404
    assert page.text == public.get("/share/invalid", headers=headers).text
    assert '<html lang="zh-Hant-TW"' in page.text
    assert "無法使用此分享連結" in page.text
    assert "Local weekly sync" not in page.text and path not in page.text
    assert '<a href="/' not in page.text and 'href="/login"' not in page.text
    assert public.get(path + "/audio", headers=headers).json() == {"detail": "Not Found"}
    assert public.get(path).json() == {"detail": "Not Found"}
    head = public.head(path, headers=headers)
    assert head.status_code == 404 and head.headers["content-type"] == "application/json"


def test_share_template_names_and_read_only_transcript(clients):
    from sqlalchemy import select

    from localplaud.db.models import Summary
    from localplaud.db.session import session_scope

    owner, public, tmp_path = clients
    _seed_recording(tmp_path)
    with session_scope() as db:
        summary = db.scalar(select(Summary).where(Summary.template == "meeting"))
        summary.title = "Local weekly sync"
        summary.template_snapshot = {"name": "Minutes"}
        summary.content_md = "# Local weekly sync\n\n## Agenda\nOriginal text"
        db.add(Summary(
            file_id="recording", template="tasks", title=summary.title,
            template_snapshot={"name": "Tasks"}, content_md="# Other heading",
            source="local", input_transcript_source="local",
        ))
    link = owner.post("/api/files/recording/share-link", json={"options": {"audio": False}})
    html = public.get(_share_path(link.json())).text
    assert ">Minutes</button>" in html and ">Tasks</button>" in html
    assert "<h1>Local weekly sync</h1>" not in html
    assert "Original text" in html and "Other heading" in html
    assert '<div class="segment"' in html and 'id="shared-audio"' not in html


def test_browser_error_pages_preserve_api_and_partial_responses(clients):
    client, public, _ = clients
    headers = {"accept": "text/html"}
    unknown = client.get("/unknown", headers=headers)
    assert unknown.status_code == 404 and "<h1>Page not found</h1>" in unknown.text
    for path in ("/file/missing", "/file/missing?workspace=true"):
        page = client.get(path, headers=headers)
        assert page.status_code == 404 and "<h1>Recording not found</h1>" in page.text
        assert 'href="/home"' in page.text and 'href="/"' in page.text
        assert client.get(path).text == "Not found"
        assert client.get(path, headers={**headers, "HX-Request": "true"}).text == "Not found"
    assert client.get("/unknown", headers={**headers, "HX-Request": "true"}).json() == {
        "detail": "Not Found"
    }
    for non_document in ({"accept": "text/html;q=0, application/json"},
                         {**headers, "Sec-Fetch-Dest": "empty"}):
        assert client.get("/unknown", headers=non_document).json() == {"detail": "Not Found"}
    for path in ("/api/missing", "/audio/missing", "/file/missing/export/audio"):
        original = client.get(path)
        html = client.get(path, headers=headers)
        assert original.status_code == html.status_code == 404
        assert original.content == html.content
        assert html.headers["content-type"] == "application/json"
    login = public.post("/login", data={"password": "wrong", "next": "/home"})
    assert login.status_code == 401 and 'aria-describedby="login-error"' in login.text
    assert 'name="next" value="/home"' in login.text


def test_public_errors_do_not_expose_details_or_redirect_to_private_app(clients, monkeypatch):
    from fastapi import HTTPException
    from fastapi.testclient import TestClient

    from localplaud.api import share_links
    from localplaud.api.app import app

    def fail(*args):
        raise RuntimeError("private information")

    monkeypatch.setattr(share_links, "_public_link", fail)
    headers = {"accept": "text/html"}
    public = TestClient(app, raise_server_exceptions=False)
    error = public.get("/share/test", headers=headers)
    assert error.status_code == 500
    assert "This page could not load" in error.text
    assert "private information" not in error.text and 'href="/home"' not in error.text
    assert public.get("/share/test").text == "Internal Server Error"
    assert public.get("/share/test/audio", headers=headers).text == "Internal Server Error"

    def deny(*args):
        raise HTTPException(403, "private information")

    monkeypatch.setattr(share_links, "_public_link", deny)
    denied = public.get("/share/test", headers=headers)
    assert denied.status_code == 403 and "This link is unavailable" in denied.text
    assert "private information" not in denied.text
    assert public.get("/share/test").json() == {"detail": "private information"}
