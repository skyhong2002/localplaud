"""Offline Chromium acceptance with real templates, SSE frames and synthetic WAV playback.

Run as an explicit pytest path with Playwright installed. The synthetic ASGI app
uses an ephemeral loopback port with lifecycle hooks disabled.
"""

from __future__ import annotations

import os
import socket
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import uvicorn
from fastapi.responses import JSONResponse, Response

from localplaud.db.models import PlaudFile, TranscriptRevision
from localplaud.db.session import session_scope
from localplaud.preferences import get_workspace_preferences, save_workspace_preferences
from tests.test_decision_journey import FIRST, QUESTION, SECOND, web  # noqa: F401

playwright = pytest.importorskip("playwright.sync_api")


@pytest.mark.parametrize("width,height", [(1366, 900), (390, 844), (320, 680)])
def test_ask_browser(web, width, height):  # noqa: F811
    keyboard = width == 320
    errors = []
    media = []
    outputs = os.getenv("DECISION_SCREENSHOTS")
    # The latest segment at the same second is a different speaker.
    with session_scope() as db:
        if keyboard:
            save_workspace_preferences(
                db, {**get_workspace_preferences(db), "locale": "zh-Hant-TW"}
            )
        transcript = db.get(PlaudFile, "later").local_transcript
        transcript.segments = [
            *transcript.segments,
            {"start": 4.75, "end": 7.75, "speaker": "SPEAKER_01", "text": "Unrelated overlap."},
        ]
        transcript.text += " Unrelated overlap."

    async def offline_app(scope, receive, send):
        path = scope["path"]
        if path == "/api/ask/readiness":
            return await JSONResponse(
                {
                    "llm": {"ok": False, "provider": "offline"},
                    "ready": False,
                    "indexed_recordings": 2,
                    "total_recordings": 2,
                }
            )(scope, receive, send)
        if path.startswith("/audio/"):
            media.append(path)
        if scope["method"] != "GET" and path not in ("/ask/stream", "/ask"):
            return await Response(status_code=405)(scope, receive, send)
        await web.app(scope, receive, send)

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    base = f"http://127.0.0.1:{listener.getsockname()[1]}"
    server = uvicorn.Server(uvicorn.Config(offline_app, lifespan="off", log_level="warning"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.02)
    assert server.started

    def serve(route):
        if urlsplit(route.request.url).netloc == urlsplit(base).netloc:
            return route.continue_()
        errors.append("unexpected external request")
        return route.abort()

    with playwright.sync_playwright() as engine:
        browser = engine.chromium.launch(executable_path=os.getenv("DECISION_CHROMIUM"))
        page = browser.new_page(
            viewport={"width": width, "height": height}, service_workers="block"
        )
        page.set_default_timeout(6000)
        page.route("**/*", serve)
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.add_init_script("""
            window.seeks = []; window.plays = [];
            document.addEventListener('seeked', e => window.seeks.push(e.target.currentTime), true);
            document.addEventListener('playing', e => window.plays.push(e.target.currentTime), true);
        """)

        def capture(stage):
            if outputs:
                page.screenshot(path=Path(outputs) / f"{stage}-{width}.png", animations="disabled")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")

        def ask(question):
            page.locator("#sf-ask-input").fill(question)
            page.locator(".sf-send").click()

        try:
            page.goto(base + "/ask")
            page.locator("[data-sf-empty]").wait_for()
            capture("empty")
            ask(QUESTION)
            page.locator(".sf-decisions").wait_for()
            assert FIRST in page.locator(".sf-decisions").inner_text()
            assert SECOND in page.locator(".sf-decisions").inner_text()
            assert page.locator("[data-sf-decisions]").is_checked()
            if keyboard:
                assert "決策時間軸" in page.locator("body").inner_text()
            capture("timeline")
            ref = page.locator("ol.sf-decisions a[data-decision-play]").nth(1)
            target = ref.get_attribute("href")
            if keyboard:
                ref.press("Enter")
            else:
                ref.click()
            page.locator("[data-decision-return]").wait_for()
            page.wait_for_function("window.seeks.some(t => Math.abs(t - 4.75) < 0.25)")
            page.wait_for_function("window.plays.some(t => Math.abs(t - 4.75) < 0.25)")
            assert "/file/later?" in page.url
            assert any(path == "/audio/later" for path in media)
            page.locator(".seg.ws-source-target").first.wait_for()
            assert SECOND in page.locator(".seg.ws-source-target").first.inner_text()
            print("playback", width, page.evaluate("[window.seeks, window.plays]"))
            capture("source")
            back = page.locator("[data-decision-return]")
            if keyboard:
                back.press("Enter")
            else:
                back.click()
            page.locator(".sf-decisions").wait_for()
            assert "thread=" in page.url
            page.wait_for_function("document.activeElement.id === location.hash.slice(1)")
            ask("後來呢？")
            page.locator(".sf-decisions").nth(1).wait_for()
            assert SECOND in page.locator(".sf-decisions").nth(1).inner_text()
            with session_scope() as db:
                db.add(
                    TranscriptRevision(file_id="later", revision=1, text="Corrected", segments=[])
                )
                db.get(PlaudFile, "early").audio_path = None
            page.goto(base + target)
            page.locator(".sf-decision-unavailable").first.wait_for()
            assert SECOND not in page.content()
            capture("expired")
            media.clear()
            page.locator(".sf-decisions a[data-decision-link]").first.click()
            page.locator(".seg.ws-source-target").first.wait_for()
            assert not media
            page.goto(base + "/ask")
            page.locator(".sf-decision-toggle").click()
            ask("UnrelatedProject")
            page.locator(".sf-decision-summary").wait_for()
            assert page.locator(".sf-decisions").count() == 0
            capture("unanswered")
            ask("問" * 4001)
            page.locator("#sf-ask-status.error").wait_for()
            assert not errors
        except Exception:
            print(
                page.url,
                page.locator("body").inner_text()[-1000:],
                errors,
                media,
                page.evaluate("[window.seeks, window.plays]"),
            )
            if outputs:
                page.screenshot(path=Path(outputs) / f"error-{width}.png")
            raise
        finally:
            browser.close()
            server.should_exit = True
            thread.join(5)
