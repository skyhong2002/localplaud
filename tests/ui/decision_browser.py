"""Opt-in offline Chromium check of library Ask UI states, using simulated SSE.

Run explicitly with Playwright and its Chromium installed:
    python -m pytest -p tests.runtime_offline -q tests/ui/decision_browser.py
Set CHROMIUM_EXECUTABLE for a different local Chromium executable.
No server, accounts, provider, or real audio are needed.
"""

from __future__ import annotations

import json
import os
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.test_decision_ui import EMPTY, STALE, _source, _thread
from tests.test_surfaces import _client


@pytest.mark.parametrize("width,height", [(390, 844), (1280, 800)])
def test_decision_browser_states(monkeypatch, tmp_path, width, height):
    playwright = pytest.importorskip("playwright.sync_api")
    client = _client(monkeypatch, tmp_path)
    src = _source()
    src["filename"] = "A" * 240
    src["decision"]["quote"] += " 說明 " * 120
    src["decision"]["owner"] = "Jamie"
    thread = _thread([src, _source(2) | {"audio_available": False}])
    monkeypatch.setattr("localplaud.ask_threads.get_thread", lambda *_a, **_kw: thread)
    monkeypatch.setattr("localplaud.ask_threads.ask_in_thread", lambda *_a, **_kw: thread)
    page_html = client.get("/ask").text
    history_html = client.get("/ask?thread=demo").text

    def stream():
        return client.post("/ask/stream", data={"q": "Atlas?", "ui": "chat"}).text

    valid = stream()
    thread = _thread([], EMPTY)
    empty = stream()
    thread = _thread(
        [{"target": "transcript", "unavailable": True, "decision": {"status": "unavailable"}}],
        STALE,
    )
    expired = client.get("/ask?thread=demo&citation_unavailable=1").text
    requests = []
    pending = []
    errors = []

    def intercept(route):
        req = route.request
        url = urlsplit(req.url)
        if url.netloc != "decision.test":
            errors.append("Unexpected external request")
            return route.abort()
        if url.path == "/ask":
            html = (
                expired
                if "citation_unavailable" in url.query
                else history_html
                if url.query
                else page_html
            )
            return route.fulfill(content_type="text/html", body=html)
        if url.path == "/ask/stream":
            request = parse_qs(req.post_data or "")
            requests.append(request)
            question = request["q"][0]
            if question == "Atlas?":
                pending.append(route)
                return
            if question == "timeout":
                return route.fulfill(status=504, body="")
            if question == "disconnect":
                body = 'event: delta\ndata: {"text":"Partial response"}\n\n'
            elif question == "empty":
                body = empty
            else:
                body = valid
            return route.fulfill(content_type="text/event-stream", body=body)
        if url.path == "/api/ask/readiness":
            return route.fulfill(json={"indexed_recordings": 2, "llm": {"ok": True}})
        if url.path.startswith("/static/"):
            response = client.get(url.path)
            return route.fulfill(
                status=response.status_code,
                content_type=response.headers.get("content-type", "application/octet-stream"),
                body=response.content,
            )
        return route.fulfill(status=404)

    with playwright.sync_playwright() as runtime:
        browser = runtime.chromium.launch(
            executable_path=os.environ.get("CHROMIUM_EXECUTABLE"),
            args=["--disable-background-networking"],
        )
        page = browser.new_page(
            viewport={"width": width, "height": height},
            reduced_motion="reduce",
            service_workers="block",
        )
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.route("**/*", intercept)
        page.set_default_timeout(5000)
        host = "https://decision.test"
        page.goto(host + "/ask")
        page.locator("[data-sf-empty]").wait_for()
        tracking = page.locator("[data-sf-decisions]")
        question = page.locator("#sf-ask-input")
        status = page.locator("[data-sf-status]")
        assert not tracking.is_checked()
        tracking.check()

        def ask(text):
            question.fill(text)
            question.press("Enter")

        ask("界" * 4001)
        playwright.expect(status).to_contain_text("Question too long")
        assert not requests and len(question.input_value()) == 4001
        with page.expect_request("**/ask/stream"):
            ask("Atlas?")
        page.locator("[data-sf-pending]").wait_for()
        assert tracking.is_disabled()
        assert page.locator(".sf-send").get_attribute("data-mode") == "stop"
        pending.pop().fulfill(content_type="text/event-stream", body=valid)
        page.locator("#decision-12-2").wait_for()
        assert requests[-1]["decision_tracking"] == ["true"]
        assert page.locator(".sf-decision-quote b").count() == 0
        for selector in ("html", "[data-sf-scroll]", ".sf-decisions"):
            assert page.locator(selector).evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        if output := os.environ.get("DECISION_BROWSER_OUTPUT"):
            page.screenshot(path=f"{output}/ask-{width}.png")
        page.locator("#decision-12-1 .sf-cite").click()
        panel = page.locator("[data-sf-sources-body]")
        assert panel.locator(".sf-source.on [data-decision-play]").count() == 2
        assert panel.locator('[data-source-index="2"] [data-decision-play]').count() == 0
        if output:
            page.screenshot(path=f"{output}/sources-{width}.png")
        page.keyboard.press("Escape")
        assert not panel.is_visible()
        assert page.locator("#decision-12-1 .sf-cite:focus").count() == 1
        ask("timeout")
        playwright.expect(status).to_contain_text("timed out")
        assert requests[-1]["thread_id"] == ["demo"] and tracking.is_checked()
        assert page.locator("#decision-12-2").count() == 1
        ask("disconnect")
        playwright.expect(status).to_contain_text("connection was interrupted")
        assert page.locator(".sf-live").count() == 0
        tracking.uncheck()
        ask("empty")
        playwright.expect(status).to_contain_text("No matching decisions")
        assert requests[-1]["decision_tracking"] == ["false"]
        assert not page.locator("[data-sf-save-note]").count()
        # Come back from another page. Hash-only navigation would keep the
        # simulated empty response in the same document without a history read.
        page.goto("about:blank")
        page.goto(host + "/ask?thread=demo#decision-12-2")
        page.locator("#decision-12-2:focus").wait_for()
        assert tracking.is_checked()
        # Returning from playback parks the mini player above the bottom edge.
        # The composer and its Send button must remain fully clickable.
        page.evaluate("""() => {
            document.querySelector('#lp-mini-player').hidden = false;
            document.body.classList.add('has-mini-player');
        }""")
        question.fill("timeout")
        page.locator(".sf-send").click()
        playwright.expect(status).to_contain_text("timed out")
        # The already open answer loses access. Its checked redirect returns
        # 404 and HTMX must discard the stale evidence on the open page.
        page.locator("#decision-12-1 [data-decision-play]").last.click()
        page.wait_for_url("**/ask?thread=demo&citation_unavailable=1")
        assert "Atlas moved" not in page.content()
        assert not page.locator("[data-decision-link]").count()
        page.goto("about:blank")
        page.goto(host + "/ask?thread=demo&citation_unavailable=1#decision-12-1")
        page.locator("#decision-12-1:focus").wait_for()
        playwright.expect(status).to_contain_text("expired")
        assert not page.locator("[data-decision-link]").count()
        assert not errors, json.dumps(errors)
        browser.close()
