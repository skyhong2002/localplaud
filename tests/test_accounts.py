"""Authorization acceptance: no legacy key, pending-data boundary, OIDC, and recovery."""

import asyncio
import base64
import hashlib
import re
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select, text

from localplaud.api import accounts as auth
from localplaud.api.accounts import render as render_account_page
from localplaud.config import ApiConfig, get_settings
from localplaud.db.models import AccountUser, AuthTransaction, Base, BrowserSession, OAuthIdentity
from localplaud.db.session import session_scope

PASSWORD = "a-long-test-password"


@pytest.fixture
def client(monkeypatch, tmp_path):
    import localplaud.db.session as db_session
    from localplaud.api.app import app

    config = tmp_path / "empty.toml"
    config.write_text("")
    monkeypatch.setenv("LOCALPLAUD_CONFIG", str(config))
    for key, value in {
        "STORE__DATABASE_URL": f"sqlite:///{tmp_path / 'auth.db'}",
        "API__ACCOUNTS_ENABLED": "true",
        "API__SESSION_SECRET": "test-random-secret",
        "API__OWNER_EMAIL": "owner@example.com",
        "API__OWNER_USERNAME": "sky",
        "API__PUBLIC_URL": "https://testserver",
        "API__AUTH_TOKEN": "old-secret",
        "API__LOGIN_PASSWORD": "old-password",
        "API__GOOGLE_CLIENT_ID": "test-client",
        "API__GOOGLE_CLIENT_SECRET": "test-secret",
        "API__GOOGLE_REDIRECT_URI": "https://testserver/auth/google/callback",
    }.items():
        monkeypatch.setenv("LOCALPLAUD_" + key, value)
    monkeypatch.setattr(db_session, "_engine", None)
    monkeypatch.setattr(db_session, "_Session", None)
    get_settings(reload=True)
    Base.metadata.create_all(db_session.get_engine())
    monkeypatch.setattr(
        auth, "render", lambda request, name, **context: JSONResponse({"template": name, **context})
    )
    result = TestClient(
        app,
        base_url="https://testserver",
        headers={"Origin": "https://testserver"},
        follow_redirects=False,
    )
    yield result
    result.close()
    db_session.get_engine().dispose()


def create_user(username="someone", role="member", status="active", password=True):
    with session_scope() as db:
        user = AccountUser(
            username=username,
            email=f"{username}@example.com",
            role=role,
            status=status,
            owner_slot="owner" if role == "owner" else None,
            password_hash=auth.PASSWORDS.hash(PASSWORD) if password else None,
        )
        db.add(user)
        db.flush()
        return user.id


def login(client, username="someone"):
    result = client.post("/login", data={"identifier": username, "password": PASSWORD})
    assert result.status_code == 303
    return result


def _android_upload_request():
    proof = secrets.token_urlsafe(32)
    value = base64.urlsafe_b64encode(hashlib.sha256(proof.encode()).digest()).decode().rstrip("=")
    return {"challenge": value}, {"Authorization": f"Upload-Proof {proof}"}


def _approve_android_upload(client):
    body, headers = _android_upload_request()
    assert client.post("/account/android-upload", data=body).status_code == 200
    response = client.post("/api/imports/local/android-grant", headers=headers)
    assert response.status_code == 200
    return response


def test_android_upload_grant_is_limited_to_one_workspace_and_upload_route(client, monkeypatch, tmp_path):
    from localplaud.api import imports

    def file_dir(file_id):
        path = tmp_path / file_id
        path.mkdir(exist_ok=True)
        return path

    monkeypatch.setattr(imports, "file_dir", file_dir)
    monkeypatch.setattr(imports, "_probe_audio", lambda _path: imports._AudioProbe(100, "verified"))
    grant_path = "/api/imports/local/android-grant"
    upload_path = "/api/imports/local/audio"
    assert client.post(grant_path).status_code == 401
    create_user("member")
    create_user("other")
    login(client, "other")
    other_scope = _approve_android_upload(client).json()["capture_scope"]
    client.cookies.clear()
    login(client, "member")
    grant_response = _approve_android_upload(client)
    assert grant_response.status_code == 200
    assert "no-store" in grant_response.headers["cache-control"]
    grant = grant_response.json()
    assert grant["expires_at"].endswith("Z")
    token = grant["upload_token"]

    with TestClient(client.app, base_url="https://testserver", follow_redirects=False) as native:
        native.headers["Authorization"] = f"Bearer {token}"
        assert native.get("/api/files").status_code == 401
        assert native.post(grant_path).status_code == 401
        assert native.post("/api/imports/plaud/check").status_code == 403

        captured_at_ms = int((datetime.now(UTC) - timedelta(days=1)).timestamp() * 1000)

        def upload(scope, *, upload_id="fa820954-30b1-4fc1-868c-ad5cb310ecd0", headers=None, captured_at=captured_at_ms):
            data = {"capture_scope": scope, "captured_at_ms": str(captured_at)}
            if upload_id:
                data["upload_id"] = upload_id
            return native.post(upload_path, data=data, files={"file": ("test.opus", b"audio")}, headers=headers)

        scope = grant["capture_scope"]
        assert upload(other_scope).status_code == 409
        assert upload(scope, upload_id=None).status_code == 422
        assert upload(scope, captured_at=captured_at_ms + 2 * 86400_000).status_code == 422
        invalid = f"{token[:-1]}{'0' if token[-1] != '0' else '1'}"
        assert upload(scope, headers={"Authorization": f"Bearer {invalid}"}).status_code == 401
        response = upload(scope)
        assert response.status_code == 201
        assert response.json()["upload_id"] == "fa820954-30b1-4fc1-868c-ad5cb310ecd0"
        retry = upload(scope)
        assert retry.json() == response.json()
        for receipt in (response, retry):
            assert receipt.headers["x-localplaud-upload-id"] == response.json()["upload_id"]
            assert receipt.headers["x-localplaud-recording-id"] == response.json()["id"]
        assert [row["id"] for row in client.get("/api/files").json()["files"]] == [response.json()["id"]]
        from localplaud.db.models import PlaudFile
        from localplaud.db.tenancy import system_scope

        with system_scope(), session_scope() as db:
            recording = db.get(PlaudFile, response.json()["id"])
            assert recording.start_time_ms == captured_at_ms
            assert recording.raw["upload_channel"] == "android_grant"
            assert recording.raw["upload_session_id"] == int(token.split(".")[1])
        client.cookies.clear()
        login(client, "other")
        assert not client.get("/api/files").json()["files"]


def test_android_upload_grant_expires_and_session_revocation_invalidates_it(client, monkeypatch):
    create_user("member")
    login(client, "member")
    issued_at = auth.now()
    grant = _approve_android_upload(client).json()
    token = grant["upload_token"]
    session_id = int(token.split(".")[1])
    with TestClient(client.app, base_url="https://testserver", headers={"Authorization": f"Bearer {token}"}) as native:
        path = "/api/imports/local/audio"
        assert native.post(path).status_code == 422
        with monkeypatch.context() as clock:
            clock.setattr(auth, "now", lambda: issued_at + timedelta(hours=1, seconds=1))
            assert native.post(path).status_code == 401
        assert client.post(f"/account/sessions/{session_id}/revoke").status_code == 303
        assert native.post(path).status_code == 401


def test_android_approval_requires_browser_consent_and_only_one_matching_exchange(client, monkeypatch):
    approve_path = "/account/android-upload"
    claim_path = "/api/imports/local/android-grant"
    body, headers = _android_upload_request()
    assert client.post(approve_path, data=body).status_code == 401
    create_user("member")
    login(client, "member")
    monkeypatch.setattr(auth, "render", render_account_page)
    page = client.get(approve_path, params=body)
    assert page.status_code == 200
    assert page.headers["x-frame-options"] == "DENY"
    assert page.headers["content-security-policy"] == "frame-ancestors 'none'"
    assert "允許上傳" in page.text and "member" in page.text
    assert headers["Authorization"].split()[1] not in page.text
    assert client.post(claim_path, headers=headers).status_code == 404
    assert client.post(
        approve_path, data=body, headers={"Origin": "https://not-localplaud.example"}
    ).status_code == 403
    approved = client.post(approve_path, data=body)
    assert approved.status_code == 200
    _, wrong_proof = _android_upload_request()

    def claim(proof_headers):
        with TestClient(client.app, base_url="https://testserver") as native:
            return native.post(claim_path, headers=proof_headers)

    assert claim(wrong_proof).status_code == 404
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(claim, (headers, headers)))
    assert sorted(response.status_code for response in results) == [200, 404]
    grant = next(response.json() for response in results if response.status_code == 200)
    _, account, _, workspace = grant["capture_scope"].split(":")
    session_id = grant["upload_token"].split(".")[1]
    for response in (page, approved):
        assert f"帳號 #{account} · 工作區 #{workspace} · 瀏覽器工作階段 #{session_id}" in response.text
        assert grant["upload_token"] not in response.text
    assert client.post(approve_path, data=body).status_code == 409
    expired_body, expired_proof = _android_upload_request()
    assert client.post(approve_path, data=expired_body).status_code == 200
    expired_at = auth.now() + timedelta(minutes=5, seconds=1)
    monkeypatch.setattr(auth, "now", lambda: expired_at)
    assert claim(expired_proof).status_code == 404


@pytest.mark.parametrize("path", ["/account", "/admin/users?notice=updated"])
def test_account_navigation_leaves_workspace_shell(client, monkeypatch, path):
    create_user(role="owner")
    login(client)
    monkeypatch.setattr(auth, "render", render_account_page)
    partial = client.get(path, headers={"HX-Request": "true", "HX-Target": "app-view"})
    assert partial.status_code == 200
    assert partial.headers["HX-Redirect"] == path
    assert partial.content == b""
    full = client.get(path)
    assert full.status_code == 200
    assert "HX-Redirect" not in full.headers
    assert 'id="workspace-sidebar"' in full.text
    assert 'id="app-view"' in full.text
    assert 'id="account-content"' in full.text
    assert 'accounts.css' in full.text
    assert 'someone' in full.text


def test_pending_account_keeps_workspace_metadata_out_of_page(client, monkeypatch):
    from localplaud.api import app as web

    create_user(status="pending")
    login(client)
    monkeypatch.setattr(auth, "render", render_account_page)

    def forbidden_workspace_context(*args):
        pytest.fail("Pending accounts must not query private workspace context")

    monkeypatch.setattr(web, "_base_ctx", forbidden_workspace_context)
    response = client.get("/account")
    assert response.status_code == 200
    assert "等待擁有者核准" in response.text
    assert 'id="workspace-sidebar"' not in response.text
    assert 'id="account-content"' not in response.text
    assert '/static/css/app.css' in response.text
    assert 'action="/account/password"' in response.text


def test_registration_reserves_owner_and_creates_pending(client):
    for username, email in [("sky", "intruder@example.com"), ("intruder", "owner@example.com")]:
        result = client.post(
            "/register",
            data={
                "username": username,
                "email": email,
                "password": PASSWORD,
                "password_confirm": PASSWORD,
            },
        )
        assert result.json()["error"]
    result = client.post(
        "/register",
        data={
            "username": "new-user",
            "email": "new@example.com",
            "password": PASSWORD,
            "password_confirm": PASSWORD,
        },
    )
    assert result.status_code == 303 and result.headers["location"] == "/account"
    account = client.get("/account").json()
    assert account["account_user"]["status"] == "pending"
    assert account["sessions"][0]["current"]
    with session_scope() as db:
        assert db.scalar(select(AccountUser)).password_hash.startswith("$argon2id$")


def test_pending_cannot_reach_any_private_route(client):
    from localplaud.api.app import app

    create_user(status="pending")
    login(client)
    for route in app.routes:
        path = getattr(route, "path", "")
        if path in auth.PUBLIC or path.startswith(
            ("/static", "/share/", "/api/worker/v1", "/account", "/logout")
        ):
            continue
        path = re.sub(r"\{[^}]+\}", "123", path)
        for method in getattr(route, "methods", []):
            if method == "OPTIONS":
                continue
            response = client.request(method, path)
            expected = 401 if path == "/api/integrations/completion-status" else 403
            assert response.status_code == expected, (method, path, response.status_code)
    response = client.get("/", headers={"HX-Request": "true"})
    assert response.headers["HX-Redirect"] == "/account"


def test_signed_out_rejections_are_marked_noindex(client):
    # robots.txt alone cannot keep a linked URL out of an index; the login
    # redirect and every 401/403 rejection must also say noindex.
    responses = [
        client.get("/"),
        client.get("/sitemap.xml"),
        client.get("/api/files"),
        client.get("/", headers={"HX-Request": "true"}),
        client.get("/", headers={"Accept": "text/html"}),
        client.post("/api/files", headers={"Origin": "https://elsewhere.example"}),
    ]
    assert [r.status_code for r in responses] == [401, 401, 401, 401, 303, 403]
    for response in responses:
        assert response.headers["X-Robots-Tag"] == "noindex, nofollow"
        assert response.headers["Cache-Control"] == "private, no-store"


def test_legacy_tokens_and_unbound_sessions_rejected(client):
    for headers, query in [
        ({"X-Auth-Token": "old-secret"}, ""),
        ({"Authorization": "Bearer old-secret"}, ""),
        ({}, "?token=old-secret"),
    ]:
        assert client.get("/api/files" + query, headers=headers).status_code == 401
    with session_scope() as db:
        db.add(
            BrowserSession(
                token_hash=auth.digest("legacy"), expires_at=auth.now() + timedelta(days=1)
            )
        )
    client.cookies.set(auth.COOKIE, "legacy")
    assert client.get("/api/files").status_code == 401
    response = client.post("/login", data={"password": "old-password"})
    assert response.json()["error"]


def test_members_use_their_workspace_but_not_system_administration(client):
    create_user("sky", role="owner")
    create_user()
    login(client)
    assert client.get("/api/files").status_code == 200
    assert client.get("/api/preferences/workspace").status_code == 200
    assert client.get("/api/providers/profiles").status_code == 200
    assert client.get("/status").status_code == 200
    for path in [
        "/admin/users",
        "/api/system/about",
        "/api/backups",
        "/api/storage",
        "/api/providers/connections",
        "/api/providers/workers",
    ]:
        assert client.get(path).status_code == 403, path
    for path in ["/admin/users", "/api/providers/profiles", "/api/backups"]:
        assert client.post(path).status_code == 403, path
    assert client.post("/api/folders", json={"name": "Mine"}).status_code in {200, 201}


def test_owner_manages_status_and_revocation_is_immediate(client):
    owner = create_user("sky", role="owner")
    member = create_user("member")
    pending = create_user("someone", status="pending")
    login(client, "member")
    assert client.post(f"/admin/users/{pending}", data={"status": "active"}).status_code == 403
    login(client, "someone")
    cookie = client.cookies.get(auth.COOKIE)
    login(client, "sky")
    assert (
        "error"
        in client.post(f"/admin/users/{owner}", data={"status": "disabled"}).headers["location"]
    )
    assert (
        "notice"
        in client.post(f"/admin/users/{pending}", data={"status": "active"}).headers["location"]
    )
    users = {row["username"]: row for row in client.get("/admin/users").json()["users"]}
    assert users["someone"]["workspace"]["recordings"] == 0
    assert users["sky"]["workspace"]["id"] == 1
    assert (
        "notice"
        in client.post(f"/admin/users/{member}", data={"status": "disabled"}).headers["location"]
    )
    client.cookies.clear()
    client.cookies.set(auth.COOKIE, cookie)
    assert client.get("/account").status_code == 401


def test_owner_creates_active_members_with_their_own_workspace(client):
    from localplaud.db.models import Workspace

    create_user("sky", role="owner")
    form = {"username": " New.Member ", "email": "New@Example.com", "password": PASSWORD}
    login(client, "sky")
    created = client.post("/admin/users", data=form)
    assert created.headers["location"].endswith("notice=created")
    for duplicate in (
        form,
        {**form, "username": "other"},
        {**form, "username": "sky", "email": "x@example.com"},
    ):
        assert client.post("/admin/users", data=duplicate).json()["create_error"]
    for invalid in ({"username": "a"}, {"email": "nope"}, {"password": "short"}):
        rejected = client.post("/admin/users", data={**form, **invalid}).json()
        assert rejected["create_error"]
        assert "password" not in rejected["draft"]
    with session_scope() as db:
        user = db.scalar(select(AccountUser).where(AccountUser.username == "new.member"))
        assert (user.role, user.status, user.email) == ("member", "active", "new@example.com")
        workspace = db.scalar(select(Workspace).where(Workspace.owner_user_id == user.id))
        assert workspace is not None and workspace.id != 1
    login(client, "new.member")
    assert client.get("/api/files").json()["files"] == []
    assert client.post("/admin/users", data=form).status_code == 403


def test_sessions_are_private_password_change_and_operator_recovery(client):
    one = create_user("sky", role="owner")
    two = create_user("admin")
    login(client, "admin")
    session_id = client.get("/account").json()["sessions"][0]["id"]
    client.cookies.clear()
    login(client, "sky")
    assert client.post(f"/account/sessions/{session_id}/revoke").status_code == 404
    assert client.post(f"/api/sessions/{session_id}/revoke").status_code == 404
    assert all(s["id"] != session_id for s in client.get("/account").json()["sessions"])
    response = client.post(
        "/account/password",
        data={
            "current_password": PASSWORD,
            "password": PASSWORD + "2",
            "password_confirm": PASSWORD + "2",
        },
    )
    assert response.headers["location"] == "/account?notice=password"
    auth.recover_owner_password(PASSWORD)
    assert client.get("/account").status_code == 401
    login(client, "sky")
    with session_scope() as db:
        assert db.get(AccountUser, one).role == "owner"
        assert db.get(AccountUser, two).role == "member"


def test_csrf_and_safe_redirect_and_cache(client):
    create_user()
    for origin in ["https://evil.example", "null", "https://testserver.evil.example"]:
        assert (
            client.post(
                "/login",
                headers={"Origin": origin},
                data={"identifier": "someone", "password": PASSWORD},
            ).status_code
            == 403
        )
    assert client.post("/register", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    response = client.post(
        "/login", data={"identifier": "someone", "password": PASSWORD, "next": "//evil.example"}
    )
    assert response.headers["location"] == "/"
    assert response.headers["Cache-Control"] == "private, no-store"
    assert "Cookie" in response.headers["Vary"]


def oauth_start(client):
    start = client.get("/auth/google")
    assert start.status_code == 303
    query = parse_qs(urlsplit(start.headers["location"]).query)
    assert query["code_challenge_method"] == ["S256"]
    assert query["scope"] == ["openid email profile"]
    return query


def test_google_owner_bootstrap_replay_and_persistent_owner(client, monkeypatch):
    async def exchange(code, transaction):
        return {
            "sub": "google-owner",
            "email": "owner@example.com",
            "email_verified": True,
            "hd": "example.com",
        }

    monkeypatch.setattr(auth, "exchange_google", exchange)
    query = oauth_start(client)
    callback = "/auth/google/callback?" + urlencode_test(state=query["state"][0], code="code")
    response = client.get(callback)
    assert response.headers["location"] == "/"
    account = client.get("/account").json()["account_user"]
    assert account["username"] == "sky" and account["role"] == "owner"
    assert "error" in client.get(callback).headers["location"]
    get_settings().api.owner_email = "changed@example.com"
    query = oauth_start(client)
    client.get("/auth/google/callback?" + urlencode_test(state=query["state"][0], code="code"))
    assert client.get("/account").json()["account_user"]["id"] == account["id"]


def urlencode_test(**kwargs):
    from urllib.parse import urlencode

    return urlencode(kwargs)


def test_google_binding_state_expiry_and_email_collision(client, monkeypatch):
    create_user()
    called = []

    async def exchange(code, transaction):
        called.append(code)
        return {
            "sub": "someone-sub",
            "email": "someone@example.com",
            "email_verified": True,
            "hd": "example.com",
        }

    monkeypatch.setattr(auth, "exchange_google", exchange)
    query = oauth_start(client)
    assert "error" in client.get("/auth/google/callback?state=wrong&code=x").headers["location"]
    assert not called
    query = oauth_start(client)
    result = client.get(
        "/auth/google/callback?" + urlencode_test(state=query["state"][0], code="x")
    )
    assert result.headers["location"] == "/login?error=link_required"
    with session_scope() as db:
        assert db.scalar(select(OAuthIdentity)) is None
    login(client)
    query = parse_qs(urlsplit(client.get("/auth/google?link=1").headers["location"]).query)
    result = client.get(
        "/auth/google/callback?" + urlencode_test(state=query["state"][0], code="x")
    )
    assert result.headers["location"] == "/account?notice=linked"
    assert client.get("/account").json()["google_linked"]
    query = oauth_start(client)
    with session_scope() as db:
        tx = db.scalar(
            select(AuthTransaction).where(
                AuthTransaction.state_hash == auth.digest(query["state"][0])
            )
        )
        tx.expires_at = auth.now() - timedelta(seconds=1)
    assert (
        "error"
        in client.get(
            "/auth/google/callback?" + urlencode_test(state=query["state"][0], code="x")
        ).headers["location"]
    )


def test_oidc_signature_nonce_audience_issuer_email_verification(client, monkeypatch):
    from authlib.jose import JsonWebKey, jwt
    from authlib.jose.errors import JoseError
    from joserfc.errors import JoseError as RFCJoseError

    key = JsonWebKey.generate_key("RSA", 2048, is_private=True, options={"kid": "one"})
    claims = {
        "iss": "https://accounts.google.com",
        "aud": "test-client",
        "sub": "subject",
        "iat": int(auth.now().timestamp()),
        "exp": int(auth.now().timestamp()) + 300,
        "nonce": "correct-nonce",
        "email": "owner@example.com",
        "email_verified": True,
    }
    payload = {}

    class FakeOAuth:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def fetch_token(self, *a, **kw):
            return payload

    class FakeHTTP(FakeOAuth):
        async def get(self, *a, **kw):
            return SimpleNamespace(
                raise_for_status=lambda: None, json=lambda: {"keys": [key.as_dict()]}
            )

    monkeypatch.setattr(auth, "AsyncOAuth2Client", FakeOAuth)
    monkeypatch.setattr(auth.httpx, "AsyncClient", FakeHTTP)
    tx = SimpleNamespace(verifier="verifier", nonce="correct-nonce")

    def run(data, signing_key=key):
        payload["id_token"] = jwt.encode({"alg": "RS256", "kid": "one"}, data, signing_key).decode()
        return asyncio.run(auth.exchange_google("code", tx))

    assert run(claims)["sub"] == "subject"
    for patch in (
        {"nonce": "wrong"},
        {"aud": "evil"},
        {"iss": "https://evil.example"},
        {"email_verified": False},
        {"email_verified": "true"},
        {"exp": 1},
    ):
        with pytest.raises((JoseError, RFCJoseError, ValueError)):
            run(claims | patch)
    with pytest.raises((JoseError, RFCJoseError, ValueError)):
        run(claims, JsonWebKey.generate_key("RSA", 2048, is_private=True))


def test_migration_is_additive_idempotent_and_fail_closed(tmp_path):
    from localplaud.db.migrations import migrate_account_sessions

    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    with engine.begin() as conn:
        conn.execute(
            text("CREATE TABLE browser_sessions (id INTEGER PRIMARY KEY, token_hash VARCHAR(64))")
        )
        conn.execute(text("INSERT INTO browser_sessions VALUES (1, 'legacy')"))
    Base.metadata.create_all(engine)
    migrate_account_sessions(engine)
    migrate_account_sessions(engine)
    assert "user_id" in {c["name"] for c in inspect(engine).get_columns("browser_sessions")}
    with engine.connect() as conn:
        assert conn.execute(text("SELECT token_hash, user_id FROM browser_sessions")).one() == (
            "legacy",
            None,
        )
    with pytest.raises(ValueError):
        ApiConfig(accounts_enabled=True)


def test_rate_limit_ignores_forwarded_headers(client):
    for index in range(31):
        response = client.post(
            "/login",
            headers={"X-Forwarded-For": f"198.51.100.{index}"},
            data={"identifier": "none", "password": "x"},
        )
    assert response.status_code == 429


def test_google_password_recovery_needs_recent_verified_auth(client, monkeypatch):
    user_id = create_user("sky", role="owner")
    with session_scope() as db:
        db.add(OAuthIdentity(user_id=user_id, subject="owner-sub"))

    async def exchange(code, transaction):
        return {
            "sub": "owner-sub",
            "email": "sky@example.com",
            "email_verified": True,
            "hd": "example.com",
        }

    monkeypatch.setattr(auth, "exchange_google", exchange)
    query = oauth_start(client)
    client.get("/auth/google/callback?" + urlencode_test(state=query["state"][0], code="x"))
    with session_scope() as db:
        original_time = db.scalar(select(BrowserSession)).authenticated_at
    response = client.post(
        "/account/password", data={"password": PASSWORD + "2", "password_confirm": PASSWORD + "2"}
    )
    assert response.headers["location"] == "/account?notice=password"
    with session_scope() as db:
        session = db.scalar(select(BrowserSession))
        assert session.authenticated_at == original_time
        session.authenticated_at = auth.now() - timedelta(minutes=11)
    response = client.post(
        "/account/password", data={"password": PASSWORD, "password_confirm": PASSWORD}
    )
    assert response.headers["location"] == "/account?error=password"


def test_link_transaction_cannot_cross_sessions(client, monkeypatch):
    create_user()
    login(client)
    query = parse_qs(urlsplit(client.get("/auth/google?link=1").headers["location"]).query)

    async def exchange(code, transaction):
        return {
            "sub": "subject",
            "email": "someone@example.com",
            "email_verified": True,
            "hd": "example.com",
        }

    monkeypatch.setattr(auth, "exchange_google", exchange)
    client.cookies.delete(auth.COOKIE)
    response = client.get(
        "/auth/google/callback?" + urlencode_test(state=query["state"][0], code="x")
    )
    assert "error" in response.headers["location"]
    with session_scope() as db:
        assert db.scalar(select(OAuthIdentity)) is None


def test_concurrent_callback_consumption_is_single_use(client):
    from concurrent.futures import ThreadPoolExecutor

    from sqlalchemy import delete

    query = oauth_start(client)
    state_hash = auth.digest(query["state"][0])

    def consume():
        with session_scope() as db:
            return db.scalar(
                delete(AuthTransaction)
                .where(AuthTransaction.state_hash == state_hash)
                .returning(AuthTransaction.state_hash)
            )

    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(lambda _: consume(), range(4)))
    assert results.count(state_hash) == 1


@pytest.mark.parametrize("google_enabled", [False, True])
def test_login_recovery_help_matches_available_sign_in_methods(client, monkeypatch, google_enabled):
    monkeypatch.setattr(auth, "render", render_account_page)
    if not google_enabled:
        get_settings().api.google_client_secret = None
    page = client.get("/login")
    assert page.status_code == 200
    assert ('href="/auth/google?' in page.text) is google_enabled
    help_text = re.search(r"<details\b[^>]*>(.*?)</details>", page.text, re.S)
    assert help_text and "管理員" in help_text[1]
    assert ("Google" in help_text[1]) is google_enabled


def test_incomplete_google_keeps_local_login_and_operator_account_recovery(client):
    create_user(status="pending")
    get_settings().api.google_client_secret = None
    assert not client.get("/login").json()["google_enabled"]
    assert client.get("/auth/google").headers["location"] == "/login?error=google_unavailable"
    auth.recover_account_password(PASSWORD + "recovered", username="someone")
    result = client.post(
        "/login", data={"identifier": "someone@example.com", "password": PASSWORD + "recovered"}
    )
    assert result.headers["location"] == "/account"
    with pytest.raises(ValueError):
        auth.recover_owner_password(PASSWORD)


@pytest.mark.parametrize("claim_patch", [{}, {"hd": ""}, {"hd": "wrong.example"}])
def test_unhosted_google_email_cannot_bootstrap_owner(client, monkeypatch, claim_patch):
    async def exchange(code, transaction):
        return {
            "sub": "candidate-owner",
            "email": "owner@example.com",
            "email_verified": True,
            **claim_patch,
        }

    monkeypatch.setattr(auth, "exchange_google", exchange)
    query = oauth_start(client)
    response = client.get(
        "/auth/google/callback?" + urlencode_test(state=query["state"][0], code="x")
    )
    assert response.headers["location"] == "/login?error=google"
    with session_scope() as db:
        assert db.scalar(select(AccountUser)) is None
        assert db.scalar(select(OAuthIdentity)) is None


def test_gmail_bootstrap_and_unhosted_new_user_pending(client, monkeypatch):
    get_settings().api.owner_email = "owner@gmail.com"
    claims = {"sub": "gmail-owner", "email": "owner@gmail.com", "email_verified": True}

    async def exchange(code, transaction):
        return claims

    monkeypatch.setattr(auth, "exchange_google", exchange)
    query = oauth_start(client)
    response = client.get(
        "/auth/google/callback?" + urlencode_test(state=query["state"][0], code="x")
    )
    assert response.headers["location"] == "/"
    assert client.get("/account").json()["account_user"]["role"] == "owner"
    claims = {"sub": "third-party-user", "email": "other@example.com", "email_verified": True}
    query = oauth_start(client)
    client.get("/auth/google/callback?" + urlencode_test(state=query["state"][0], code="x"))
    assert client.get("/account").json()["account_user"]["status"] == "pending"


def test_unhosted_google_email_cannot_link_local_account(client, monkeypatch):
    create_user()
    login(client)

    async def exchange(code, transaction):
        return {"sub": "third-party-sub", "email": "someone@example.com", "email_verified": True}

    monkeypatch.setattr(auth, "exchange_google", exchange)
    query = parse_qs(urlsplit(client.get("/auth/google?link=1").headers["location"]).query)
    response = client.get(
        "/auth/google/callback?" + urlencode_test(state=query["state"][0], code="x")
    )
    assert response.headers["location"] == "/login?error=google"
    with session_scope() as db:
        assert db.scalar(select(OAuthIdentity)) is None


@pytest.mark.parametrize(
    "mutation", ["revoke", "password_reset", "role_change", "disable", "expire", "stale_auth"]
)
def test_link_rechecks_auth_after_awaiting_google(client, monkeypatch, mutation):
    from sqlalchemy import delete

    user_id = create_user()
    login(client)
    query = parse_qs(urlsplit(client.get("/auth/google?link=1").headers["location"]).query)

    async def exchange(code, transaction):
        # Middleware has already authenticated the callback. The remote response
        # boundary lets another request revoke/alter its authorizing session.
        with session_scope() as db:
            row = db.get(BrowserSession, transaction.session_id)
            user = db.get(AccountUser, user_id)
            if mutation == "disable":
                user.status = "disabled"
            elif mutation == "expire":
                row.expires_at = auth.now() - timedelta(seconds=1)
            elif mutation == "stale_auth":
                row.authenticated_at = auth.now() - timedelta(minutes=11)
            else:
                if mutation == "role_change":
                    user.status = "pending"
                if mutation == "password_reset":
                    user.password_hash = auth.PASSWORDS.hash("replacement-password")
                db.execute(delete(BrowserSession).where(BrowserSession.user_id == user_id))
        return {
            "sub": "linked-sub",
            "email": "someone@example.com",
            "email_verified": True,
            "hd": "example.com",
        }

    monkeypatch.setattr(auth, "exchange_google", exchange)
    response = client.get(
        "/auth/google/callback?" + urlencode_test(state=query["state"][0], code="x")
    )
    assert response.headers["location"] == "/login?error=google"
    assert auth.COOKIE + "=" not in response.headers.get("set-cookie", "")
    with session_scope() as db:
        assert db.scalar(select(OAuthIdentity)) is None


def test_link_cookie_rotation_cannot_reuse_recycled_session_id(client, monkeypatch):
    create_user()
    login(client)
    session_id = client.get("/account").json()["sessions"][0]["id"]
    query = parse_qs(urlsplit(client.get("/auth/google?link=1").headers["location"]).query)
    login(client)
    # SQLite may recycle integer ids after rotation; the exact cookie remains distinct.
    assert client.get("/account").json()["sessions"][0]["id"] == session_id

    async def exchange(code, transaction):
        raise AssertionError("A replaced session must not reach token exchange")

    monkeypatch.setattr(auth, "exchange_google", exchange)
    response = client.get(
        "/auth/google/callback?" + urlencode_test(state=query["state"][0], code="x")
    )
    assert response.headers["location"] == "/login?error=google"


def test_link_publication_serializes_with_concurrent_revocation(client, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from sqlalchemy import delete

    user_id = create_user()
    login(client)
    query = parse_qs(urlsplit(client.get("/auth/google?link=1").headers["location"]).query)

    async def exchange(code, transaction):
        return {
            "sub": "linked-sub",
            "email": "someone@example.com",
            "email_verified": True,
            "hd": "example.com",
        }

    monkeypatch.setattr(auth, "exchange_google", exchange)
    original_new_session = auth.new_session
    started = Event()
    tasks = []
    with ThreadPoolExecutor(max_workers=1) as executor:

        def revoke_all():
            with session_scope() as db:
                started.set()
                db.execute(delete(BrowserSession).where(BrowserSession.user_id == user_id))

        def publishing(db, user, request, **kwargs):
            # The callback already read the authorizing session. A competing
            # revocation now queues behind its write lock and must remove even
            # the replacement session as soon as this transaction commits.
            tasks.append(executor.submit(revoke_all))
            assert started.wait(timeout=2)
            assert not tasks[0].done()
            return original_new_session(db, user, request, **kwargs)

        monkeypatch.setattr(auth, "new_session", publishing)
        response = client.get(
            "/auth/google/callback?" + urlencode_test(state=query["state"][0], code="x")
        )
        assert response.headers["location"] == "/account?notice=linked"
        tasks[0].result(timeout=5)
    assert client.get("/account").status_code == 401
    with session_scope() as db:
        assert db.scalar(select(BrowserSession).where(BrowserSession.user_id == user_id)) is None


@pytest.mark.parametrize('account_mode', ['true', 'false'])
def test_completion_machine_credential_is_narrow_and_revocable(client, monkeypatch, account_mode):
    import hashlib

    from localplaud.db.models import FileStatus, PlaudFile

    path = '/api/integrations/completion-status'
    token = 'synthetic-completion-only-token-123456789'
    monkeypatch.setenv('LOCALPLAUD_API__ACCOUNTS_ENABLED', account_mode)
    monkeypatch.setenv('LOCALPLAUD_API__COMPLETION_TOKEN_SHA256', hashlib.sha256(token.encode()).hexdigest())
    get_settings(reload=True)
    with session_scope() as db:
        # No paid/cloud AI artifacts, local transcript or summaries required.
        db.add(PlaudFile(id='raw', filename='Raw audio', status=FileStatus.downloaded))
        db.add(PlaudFile(id='done', filename='Cloud name', generated_title='Generated',
                         local_title='User title', status=FileStatus.done, duration_ms=12000))
        db.add(PlaudFile(id='trash', filename='Deleted', status=FileStatus.done, is_trash=True))
    headers = {'Authorization': f'Bearer {token}'}
    assert client.get(path).status_code == 401
    assert client.get(path, headers={'Authorization': 'Bearer old-secret'}).status_code == 401
    assert client.get(path, headers={'X-Auth-Token': token}).status_code == 401
    assert client.get(path, params={'token': token}).status_code == 401
    response = client.get(path, headers=headers)
    assert response.status_code == 200
    assert response.headers['Cache-Control'] == 'private, no-store'
    files = response.json()['files']
    assert [f['id'] for f in files] == ['done', 'raw']
    assert files[0]['filename'] == 'User title'
    assert files[1]['status'] == 'downloaded'
    assert set(files[0]) == {'id', 'filename', 'status', 'duration_ms', 'start_time_ms'}
    assert client.post(path, headers=headers).status_code == 405
    for other in ['/api/files', '/admin/users', '/api/files/raw/usage', '/audio/raw', '/file/raw']:
        assert client.get(other, headers=headers).status_code == 401
    monkeypatch.setenv('LOCALPLAUD_API__COMPLETION_TOKEN_SHA256', hashlib.sha256(b'rotated').hexdigest())
    get_settings(reload=True)
    assert client.get(path, headers=headers).status_code == 401


def test_failed_login_keeps_only_escaped_identifier(client, monkeypatch):
    monkeypatch.setattr(auth, "render", render_account_page)
    result = client.post("/login", data={"identifier": 'm"><i>', "password": "private-value"})
    assert 'value="m&#34;&gt;&lt;i&gt;"' in result.text
    assert 'aria-describedby="login-error"' in result.text
    assert "private-value" not in result.text


def test_session_label_is_readable_and_raw_agent_is_escaped(client, monkeypatch):
    monkeypatch.setattr(auth, "render", render_account_page)
    create_user()
    client.headers["User-Agent"] = "Mozilla/5.0 (Macintosh; Intel Mac OS X) Chrome/110 <test>"
    login(client)
    page = client.get("/account")
    assert "Chrome · macOS" in page.text and "Chrome/110 &lt;test&gt;" in page.text
    assert '<time datetime="' in page.text
