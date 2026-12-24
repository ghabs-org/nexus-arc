"""Real route/cookie/state checks; upstream exchanges are tested independently."""

import base64
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import pytest
import sqlalchemy as sa


@pytest.fixture
def browser_routes(monkeypatch, tmp_path, request):
    import webhook_server as web

    from nexus.core.auth import browser_login as login
    from nexus.core.auth import credential_store as store
    from nexus.core.auth import oauth_onboarding_domain as auth

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'accounts.db'}")
    store._AuthBase.metadata.create_all(engine)
    monkeypatch.setattr(store, "_get_engine", lambda: engine)
    # SQLite strips time zones; production auth uses PostgreSQL timestamptz.
    monkeypatch.setattr(auth, "_now_utc", lambda: datetime.now(UTC).replace(tzinfo=None))
    monkeypatch.setattr(web, "NEXUS_AUTH_ENABLED", True)
    monkeypatch.setattr(web, "NEXUS_PUBLIC_BASE_URL", "http://localhost")
    monkeypatch.setattr(web, "_WEB_SESSION_COOKIE_SECURE", False)
    monkeypatch.setenv("NEXUS_CREDENTIALS_MASTER_KEY", base64.b64encode(b"k" * 32).decode())
    monkeypatch.setenv("NEXUS_PUBLIC_BASE_URL", "http://localhost")
    for provider in login.PROVIDERS:
        monkeypatch.setenv(f"NEXUS_{provider.upper()}_CLIENT_ID", provider + "-app")
        monkeypatch.setenv(f"NEXUS_{provider.upper()}_CLIENT_SECRET", "synthetic-secret")
    monkeypatch.setenv("NEXUS_META_APP_ID", "meta-app")
    monkeypatch.setenv("NEXUS_META_APP_SECRET", "synthetic-secret")
    monkeypatch.setattr(web, "_svc_get_session_and_setup_status", lambda sid: {
        "exists": bool(sid), "session_id": sid, "setup": {"ready": True},
    })
    exchanges = []

    def complete(provider):
        def exchange(*, code, state):
            record = auth._assert_valid_callback_session(state, provider)
            exchanges.append((provider, code))
            auth.update_auth_session(session_id=record.session_id, nexus_id="canonical", status="oauth_done")
            return {"session_id": record.session_id, "nexus_id": "canonical", "provider": provider}
        return exchange

    for provider in login.PROVIDERS:
        if provider == "linkedin" and getattr(request, "param", None) == "real_linkedin":
            continue
        monkeypatch.setattr(auth, f"complete_{provider}_oauth", complete(provider))
    monkeypatch.setattr(web, "_notify_onboarding_message", lambda **kw: pytest.fail("Browser login must not send chat messages"))
    yield web, exchanges
    engine.dispose()


def start(client, provider="github", **extra):
    response = client.post("/auth/browser/start", data={"provider": provider, "next": "/studio", **extra})
    assert response.status_code == 303
    assert "no-store" in response.headers["Cache-Control"]
    assert "HttpOnly" in response.headers["Set-Cookie"]
    assert "SameSite=Lax" in response.headers["Set-Cookie"]
    assert "Path=/auth" in response.headers["Set-Cookie"]
    return parse_qs(urlsplit(response.headers["Location"]).query)["state"][0]


def test_login_page_shows_all_configured_identity_providers(browser_routes):
    web, _ = browser_routes
    response = web.app.test_client().get("/login")
    assert response.status_code == 200
    # Native form POSTs need their Origin; no-referrer makes browsers send null.
    assert response.headers["Referrer-Policy"] == "same-origin"
    for label in ("GitHub", "GitLab", "LinkedIn", "X", "Meta"):
        assert f"Continue with {label}".encode() in response.data
    assert b'<details class="login-reference">' in response.data
    assert b'action="/login"' in response.data


def test_studio_linkedin_consent(browser_routes, monkeypatch):
    from nexus.core.auth import oauth_onboarding_domain as auth

    web, exchanges = browser_routes
    client = web.app.test_client()
    endpoint = '/auth/studio/linkedin'
    assert client.get(endpoint + '?session=ignored').status_code == 401
    client.set_cookie(web._WEB_SESSION_COOKIE_NAME, 'browser')
    monkeypatch.setattr(web._browser_login, 'connection_owner', lambda sid: 'canonical' if sid == 'browser' else pytest.fail())
    monkeypatch.setenv('NEXUS_LINKEDIN_SCOPES', 'openid profile')
    headers = {'Origin': 'http://localhost'}
    form = {'action': 'connect'}
    assert client.post(endpoint, data=form, headers=headers).status_code == 400
    form['organization_consent'] = 'yes'
    assert client.post(endpoint, data=form, headers={'Origin': 'https://other.invalid'}).status_code == 403
    response = client.post(endpoint, data=form, headers=headers)
    assert response.status_code == 200 and 'HttpOnly' in response.headers['Set-Cookie']
    assert set(response.json) == {'authorization_url'}
    query = parse_qs(urlsplit(response.json['authorization_url']).query)
    settings = client.get('/auth/studio/apps/linkedin').json
    assert settings['client_id'] is None
    assert query['redirect_uri'] == [settings['callback']]
    assert set(query['scope'][0].split()) == {'openid', 'profile', 'r_organization_admin', 'w_organization_social'}
    state = query['state'][0]
    assert auth._assert_valid_callback_session(state, 'linkedin').nexus_id == 'canonical'
    callback = '/auth/linkedin/callback?code=mock&state=' + state
    assert web.app.test_client().get(callback).status_code == 400
    result = client.get(callback)
    assert result.status_code == 303 and result.location == '/#connectors'
    assert exchanges == [('linkedin', 'mock')]


def test_studio_linkedin_status_and_verification(browser_routes, monkeypatch):
    from types import SimpleNamespace

    from nexus.connectors import linkedin_targets
    from nexus.connectors.linkedin import linkedin_connector_service as service

    web, _ = browser_routes
    client = web.app.test_client()
    client.set_cookie(web._WEB_SESSION_COOKIE_NAME, 'browser')
    endpoint = '/auth/studio/linkedin'
    assert client.get(endpoint).status_code == 401
    monkeypatch.setattr(web._browser_login, 'connection_owner', lambda sid: 'canonical')
    monkeypatch.setenv('NEXUS_LINKEDIN_TARGETS', '{"A":{"organization":"Page","urn":"urn:li:organization:11"}}')
    account = SimpleNamespace(connected=True, is_expired=False, access_token='synthetic-private')
    def lookup(*, nexus_id):
        assert nexus_id == 'canonical'
        return account
    monkeypatch.setattr(service, 'get_auth_status', lookup)
    monkeypatch.setattr(service, 'get_connection', lookup)
    calls = []
    monkeypatch.setattr(linkedin_targets, 'verify_organization', lambda token, target: calls.append(target['urn']))
    response = client.get(endpoint)
    assert response.json['status'] == 'connected' and 'no-store' in response.headers['Cache-Control']
    assert b'synthetic-private' not in response.data and not calls
    headers = {'Origin': 'http://localhost'}
    form = {'action': 'verify', 'workflow_id': 'A', 'urn': 'urn:li:organization:12'}
    assert client.post(endpoint, data=form, headers=headers).status_code == 409 and not calls
    form['urn'] = 'urn:li:organization:11'
    response = client.post(endpoint, data=form, headers=headers)
    assert response.json['status'] == 'verified' and calls == [form['urn']]
    assert b'synthetic-private' not in response.data
    account.is_expired = True
    assert client.get(endpoint).json['status'] == 'expired'
    assert client.post(endpoint, data=form, headers=headers).status_code == 403
    monkeypatch.delenv('NEXUS_LINKEDIN_CLIENT_SECRET')
    assert client.get(endpoint).json['status'] == 'not_configured'


def test_browser_service_stores_real_attempt(browser_routes):
    web, _ = browser_routes
    result = web._browser_login.start_browser_login(provider="github")
    assert result["context"]


@pytest.mark.parametrize("provider", ["github", "gitlab", "linkedin", "x", "meta"])
def test_callback_sets_authenticated_cookie_and_local_redirect(browser_routes, provider):
    web, exchanges = browser_routes
    client = web.app.test_client()
    state = start(client, provider)
    response = client.get(f"/auth/{provider}/callback", query_string={"state": state, "code": "synthetic-code"})
    assert response.status_code == 303
    assert response.headers["Location"] == "/studio"
    cookies = response.headers.getlist("Set-Cookie")
    assert any(web._WEB_SESSION_COOKIE_NAME + "=" in cookie for cookie in cookies)
    assert any("nexus_browser_login=" in cookie and "Max-Age=0" in cookie for cookie in cookies)
    assert exchanges == [(provider, "synthetic-code")]
    replay = client.get(f"/auth/{provider}/callback", query_string={"state": state, "code": "synthetic-code"})
    assert replay.status_code == 400
    assert len(exchanges) == 1


def test_foreign_browser_cannot_exchange_callback(browser_routes):
    web, exchanges = browser_routes
    state = start(web.app.test_client())
    response = web.app.test_client().get("/auth/github/callback", query_string={"state": state, "code": "stolen-code"})
    assert response.status_code == 400
    assert not exchanges
    assert not any(web._WEB_SESSION_COOKIE_NAME + "=" in c for c in response.headers.getlist("Set-Cookie"))


def test_cross_origin_login_and_unconfigured_provider_rejected(browser_routes, monkeypatch):
    web, exchanges = browser_routes
    client = web.app.test_client()
    assert client.post("/auth/browser/start", data={"provider": "github"}, headers={"Origin": "https://evil.test"}).status_code == 403
    monkeypatch.delenv("NEXUS_GITHUB_CLIENT_SECRET")
    assert client.post("/auth/browser/start", data={"provider": "github"}).status_code == 400
    assert b"Continue with GitHub" not in client.get("/login").data
    assert not exchanges


def test_browser_login_accepts_selected_provider_callback_origin(browser_routes, monkeypatch):
    web, _ = browser_routes
    monkeypatch.setattr(web, "NEXUS_PUBLIC_BASE_URL", "https://accounts.example")
    monkeypatch.setenv("NEXUS_PUBLIC_BASE_URL", "https://accounts.example")
    monkeypatch.setenv("NEXUS_GITHUB_CALLBACK_URL", "https://studio.example/auth/github/callback")
    response = web.app.test_client().post(
        "/auth/browser/start", base_url="https://studio.example", data={"provider": "github"},
        headers={"Origin": "https://studio.example", "Sec-Fetch-Site": "same-origin"},
    )
    assert response.status_code == 303
    query = parse_qs(urlsplit(response.headers["Location"]).query)
    assert query["redirect_uri"] == ["https://studio.example/auth/github/callback"]
    assert "Secure" in response.headers["Set-Cookie"]


def test_browser_login_treats_default_https_port_as_same_origin(browser_routes, monkeypatch):
    web, _ = browser_routes
    monkeypatch.setattr(web, "NEXUS_PUBLIC_BASE_URL", "https://studio.example:443")
    monkeypatch.setenv("NEXUS_PUBLIC_BASE_URL", "https://studio.example:443")
    response = web.app.test_client().post(
        "/auth/browser/start", base_url="https://studio.example", data={"provider": "github"},
        headers={"Origin": "https://studio.example", "Sec-Fetch-Site": "same-origin"},
    )
    assert response.status_code == 303


def test_proxied_https_callback_sets_secure_cookies_with_internal_http_config(browser_routes, monkeypatch):
    web, _ = browser_routes
    monkeypatch.setattr(web, "NEXUS_PUBLIC_BASE_URL", "http://auth-internal")
    monkeypatch.setenv("NEXUS_PUBLIC_BASE_URL", "http://auth-internal")
    monkeypatch.setenv("NEXUS_GITHUB_CALLBACK_URL", "https://studio.example/auth/github/callback")
    client = web.app.test_client()
    first = client.post("/auth/browser/start", base_url="http://studio.example", data={"provider": "github"},
                        headers={"Origin": "https://studio.example", "Sec-Fetch-Site": "same-origin"})
    assert first.status_code == 303
    assert "Secure" in first.headers["Set-Cookie"]
    state = parse_qs(urlsplit(first.headers["Location"]).query)["state"][0]
    done = client.get("/auth/github/callback", base_url="https://studio.example", query_string={"state": state, "code": "synthetic"})
    assert done.status_code == 303
    session_cookie = next(cookie for cookie in done.headers.getlist("Set-Cookie") if cookie.startswith(web._WEB_SESSION_COOKIE_NAME + "="))
    assert "Secure" in session_cookie and "HttpOnly" in session_cookie
    refreshed = client.get("/login?next=/workspace", base_url="http://studio.example")
    assert refreshed.status_code == 302
    assert "Secure" in refreshed.headers["Set-Cookie"]


def test_proxy_header_spoofing_cannot_allow_foreign_origin(browser_routes):
    web, exchanges = browser_routes
    response = web.app.test_client().post("/auth/browser/start", data={"provider": "github"}, headers={
        "Origin": "https://evil.test", "X-Forwarded-Host": "evil.test", "X-Forwarded-Proto": "https",
        "Sec-Fetch-Site": "same-origin",
    })
    assert response.status_code == 403 and not exchanges


def test_denial_expires_attempt_without_exchange_or_session_cookie(browser_routes):
    web, exchanges = browser_routes
    client = web.app.test_client()
    state = start(client)
    response = client.get("/auth/github/callback", query_string={"state": state, "error": "access_denied"})
    assert response.status_code == 400
    assert b"cancelled" in response.data
    assert not exchanges
    assert web._svc_get_auth_session_by_state(state) is None


def test_incomplete_setup_stays_on_account_page(browser_routes, monkeypatch):
    web, exchanges = browser_routes
    monkeypatch.setattr(web, "_svc_get_session_and_setup_status", lambda sid: {"setup": {"ready": False}})
    client = web.app.test_client()
    state = start(client, session="must-not-reuse-this")
    response = client.get("/auth/github/callback", query_string={"state": state, "code": "synthetic-code"})
    assert response.status_code == 200
    assert b"Account setup" in response.data
    assert b"Other sign-in accounts" in response.data
    assert "Location" not in response.headers
    assert exchanges == [("github", "synthetic-code")]


def test_login_disabled_blocks_direct_start(browser_routes, monkeypatch):
    web, _ = browser_routes
    monkeypatch.setattr(web, "NEXUS_AUTH_ENABLED", False)
    assert web.app.test_client().post("/auth/browser/start", data={"provider": "github"}).status_code == 404


def test_browser_account_can_connect_social_without_reusing_login_attempt(browser_routes):
    web, _ = browser_routes
    store = web._browser_login.onboarding
    from nexus.core.auth.credential_store import upsert_github_credentials

    upsert_github_credentials(nexus_id="canonical", github_user_id=123, github_login="owner",
                             github_token_enc="synthetic", org_verified=True)
    client = web.app.test_client()
    state = start(client)
    response = client.get("/auth/github/callback", query_string={"state": state, "code": "synthetic"})
    assert response.status_code == 303
    original = store.get_auth_session_by_state(state)
    connection = client.get("/auth/start", query_string={"session": original.session_id, "provider": "linkedin"})
    assert connection.status_code == 303
    new_state = parse_qs(urlsplit(connection.headers["Location"]).query)["state"][0]
    assert new_state != state
    linked = store.get_auth_session_by_state(new_state)
    assert linked.nexus_id == "canonical" and linked.chat_platform == "web-connect"
    done = client.get("/auth/linkedin/callback", query_string={"state": new_state, "code": "synthetic"})
    assert done.status_code == 303
    assert done.headers["Location"].startswith("/auth/setup?session=")
    assert store.get_auth_session(original.session_id).status == "oauth_done"


def test_https_marks_both_context_and_authenticated_cookies_secure(browser_routes, monkeypatch):
    web, _ = browser_routes
    monkeypatch.setattr(web, "_WEB_SESSION_COOKIE_SECURE", True)
    client = web.app.test_client()
    response = client.post("/auth/browser/start", base_url="https://localhost", data={"provider": "github"})
    assert "Secure" in response.headers["Set-Cookie"]
    state = parse_qs(urlsplit(response.headers["Location"]).query)["state"][0]
    done = client.get("/auth/github/callback", base_url="https://localhost", query_string={"state": state, "code": "synthetic"})
    assert done.status_code == 303
    assert all("Secure" in cookie and "HttpOnly" in cookie for cookie in done.headers.getlist("Set-Cookie"))


def _existing_subscription_user(web, client):
    from nexus.core.auth import oauth_onboarding_domain as auth
    from nexus.core.auth.credential_store import upsert_github_credentials

    upsert_github_credentials(nexus_id="subscription-owner", github_user_id=456, github_login="existing",
                             github_token_enc="synthetic-private-token", org_verified=True)
    sid = auth.create_login_session_for_user(nexus_id="subscription-owner", discord_user_id="", discord_username=None)
    auth.update_auth_session(session_id=sid, status="oauth_done")
    client.set_cookie(web._WEB_SESSION_COOKIE_NAME, sid)
    return sid


def test_login_offers_three_subscription_connections(browser_routes):
    web, _ = browser_routes
    page = web.app.test_client().get("/login?next=/workspace")
    for label in ("Codex", "Claude", "Antigravity"):
        assert f"Connect {label}".encode() in page.data
    assert b"Sign in to Nexus first" in page.data
    assert b"/auth/subscription?" in page.data


@pytest.mark.parametrize("provider", ["codex", "claude", "agy"])
def test_subscription_choice_survives_identity_login_before_ai_setup(browser_routes, monkeypatch, provider):
    web, _ = browser_routes
    client = web.app.test_client()
    first = client.get("/auth/subscription", query_string={"provider": provider, "next": "/workspace"})
    assert first.status_code == 302
    destination = parse_qs(urlsplit(first.headers["Location"]).query)["next"][0]
    assert parse_qs(urlsplit(destination).query)["provider"] == [provider]
    monkeypatch.setattr(web, "_svc_get_session_and_setup_status", lambda _: {"setup": {"ready": False}})
    state = start(client, "gitlab", next=destination)
    done = client.get("/auth/gitlab/callback", query_string={"state": state, "code": "synthetic"})
    assert done.status_code == 303
    assert done.headers["Location"] == destination


@pytest.mark.parametrize("provider,label", [("codex", "Codex"), ("claude", "Claude"), ("agy", "Antigravity")])
def test_connection_page_uses_cookie_owner_and_never_starts_cli(browser_routes, monkeypatch, provider, label):
    web, _ = browser_routes
    client = web.app.test_client()
    sid = _existing_subscription_user(web, client)
    monkeypatch.setattr(web._subscription_accounts.shutil, "which", lambda _: "/synthetic/cli")
    monkeypatch.setattr(web._browser_login.onboarding.subprocess, "Popen", lambda *a, **kw: pytest.fail("Viewing must not start CLI"))
    response = client.get("/auth/subscription", query_string={"provider": provider, "session": "someone-else", "next": "//evil.test"})
    assert response.status_code == 200
    assert f"Connect {label}".encode() in response.data
    assert b"someone-else" not in response.data
    assert web._svc_format_login_session_ref(sid).encode() in response.data
    assert b"synthetic-private-token" not in response.data
    assert response.headers["Cache-Control"] == "no-store"
    assert b"use_codex_account" not in response.data  # No unsaved Use switch on the standalone page.
    assert b"next=%2F" in response.data
    assert b"No API key is needed" in response.data


def test_missing_cli_disables_connection_with_explanation(browser_routes, monkeypatch):
    web, _ = browser_routes
    client = web.app.test_client()
    _existing_subscription_user(web, client)
    monkeypatch.setattr(web._subscription_accounts.shutil, "which", lambda _: None)
    response = client.get("/auth/subscription?provider=claude")
    assert response.status_code == 200
    assert b"Install the Claude CLI on the Studio server" in response.data
    assert b"startProviderConnect('claude')\" disabled" in response.data


def test_subscription_page_rejects_expired_session_and_bad_provider(browser_routes):
    web, _ = browser_routes
    client = web.app.test_client()
    sid = _existing_subscription_user(web, client)
    web._browser_login.onboarding.update_auth_session(session_id=sid, status="expired")
    assert client.get("/auth/subscription?provider=codex").status_code == 302
    assert client.get("/auth/subscription?provider=shell").status_code == 400


def test_subscription_page_respects_disabled_auth(browser_routes, monkeypatch):
    web, _ = browser_routes
    monkeypatch.setattr(web, "NEXUS_AUTH_ENABLED", False)
    assert web.app.test_client().get("/auth/subscription?provider=codex").status_code == 404


def test_subscription_service_failure_is_sanitized(browser_routes, monkeypatch):
    web, _ = browser_routes

    def unavailable(**kwargs):
        raise RuntimeError("private-account-store-detail")

    monkeypatch.setattr(web._subscription_accounts, "subscription_account_context", unavailable)
    response = web.app.test_client().get("/auth/subscription?provider=codex")
    assert response.status_code == 503
    assert b"Account service unavailable" in response.data
    assert b"private-account-store-detail" not in response.data
    assert response.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize("provider", ["copilot", "opencode"])
def test_account_shortcut_retained_through_incomplete_nexus_setup(browser_routes, monkeypatch, provider):
    web, _ = browser_routes
    client = web.app.test_client()
    first = client.get("/auth/setup", query_string={"connection": provider, "next": "/workspace", "session": "untrusted"})
    assert first.status_code == 302
    destination = parse_qs(urlsplit(first.headers["Location"]).query)["next"][0]
    assert parse_qs(urlsplit(destination).query)["connection"] == [provider]
    assert "untrusted" not in destination
    monkeypatch.setattr(web, "_svc_get_session_and_setup_status", lambda _: {"setup": {"ready": False}})
    state = start(client, "gitlab", next=destination)
    done = client.get("/auth/gitlab/callback", query_string={"state": state, "code": "synthetic"})
    assert done.status_code == 303 and done.headers["Location"] == destination


def _real_setup_payload(web, monkeypatch):
    from nexus.core.auth import oauth_onboarding_domain as auth

    monkeypatch.setattr(auth, "get_setup_status", lambda _: {
        "ready": True, "github_linked": True, "git_provider_linked": True, "org_verified": True,
        "copilot_ready": True, "ai_provider_ready": True, "projects": ["fixture"], "project_access_count": 1,
    })
    monkeypatch.setattr(web, "_svc_get_session_and_setup_status", auth.get_session_and_setup_status)


@pytest.mark.parametrize("provider,expected", [("copilot", b'id="copilot-h"'), ("opencode", b'id="opencode-h"')])
def test_account_shortcut_shows_existing_full_form_for_cookie_owner(browser_routes, monkeypatch, provider, expected):
    web, _ = browser_routes
    client = web.app.test_client()
    sid = _existing_subscription_user(web, client)
    _real_setup_payload(web, monkeypatch)
    response = client.get("/auth/setup", query_string={"connection": provider, "session": "someone-else"})
    assert response.status_code == 200 and expected in response.data
    assert b'action="/auth/ai-keys"' in response.data
    assert web._svc_format_login_session_ref(sid).encode() in response.data
    assert b"someone-else" not in response.data
    assert b"synthetic-private-token" not in response.data
    assert response.headers["Cache-Control"] == "no-store"


def test_copilot_shortcut_explains_missing_github_account(browser_routes, monkeypatch):
    from nexus.core.auth import credential_store as store

    web, _ = browser_routes
    client = web.app.test_client()
    sid = _existing_subscription_user(web, client)
    with store.Session(store._get_engine()) as session:
        row = session.get(store._UserCredentialRow, "subscription-owner")
        row.github_user_id = None
        row.github_token_enc = None
        row.gitlab_user_id = 123
        session.commit()
    _real_setup_payload(web, monkeypatch)
    monkeypatch.setattr(web._subscription_accounts.onboarding, "get_setup_status", lambda _: {"ready": False, "gitlab_linked": True})
    response = client.get("/auth/setup?connection=copilot")
    assert response.status_code == 200
    assert b"Copilot needs a linked GitHub account" in response.data
    assert b"Link GitHub for Copilot" in response.data
    assert web._svc_format_login_session_ref(sid).encode() in response.data
    assert b'name="use_copilot_account"' not in response.data


@pytest.mark.parametrize("provider,fields", [("copilot", {"use_copilot_account": "1"}), ("opencode", {"opencode_api_key": "sk-synthetic-opencode-key-123456"})])
def test_shortcut_forms_reuse_encrypted_saving_and_preserve_other_accounts(browser_routes, monkeypatch, provider, fields):
    from nexus.core.auth import credential_store as store
    from nexus.core.auth.credential_crypto import decrypt_secret

    web, _ = browser_routes
    client = web.app.test_client()
    sid = _existing_subscription_user(web, client)
    _real_setup_payload(web, monkeypatch)
    # Saving setup invokes the existing notification helper; this browser fixture has no chat destination.
    monkeypatch.setattr(web, "_notify_onboarding_message", lambda **kwargs: None)
    store.upsert_ai_provider_keys(nexus_id="subscription-owner", codex_account_enabled=True)
    monkeypatch.setenv("NEXUS_CLI_AUTH_MODE", "account")
    response = client.post("/auth/ai-keys", data={"session_id": sid, **fields})
    assert response.status_code == 200
    credentials = store.get_user_credentials("subscription-owner")
    assert credentials.codex_account_enabled
    if provider == "opencode":
        assert decrypt_secret(credentials.opencode_api_key_enc) == fields["opencode_api_key"]
    else:
        assert credentials.copilot_account_enabled


def test_login_exposes_copilot_and_explicit_opencode_api_key_shortcuts(browser_routes):
    web, _ = browser_routes
    response = web.app.test_client().get("/login")
    assert b"Connect Copilot" in response.data
    assert b"Set up OpenCode API key" in response.data
    assert b"OpenCode requires its own API key" in response.data


@pytest.mark.parametrize("provider", ["linkedin", "meta", "x"])
def test_studio_app_registration(browser_routes, monkeypatch, tmp_path, provider):
    from nexus.core.auth import social_apps
    web, _ = browser_routes
    client = web.app.test_client()
    client.set_cookie(web._WEB_SESSION_COOKIE_NAME, 'browser')
    monkeypatch.setattr(web._browser_login, 'connection_owner', lambda sid: 'canonical')
    monkeypatch.setenv("NEXUS_OAUTH_APP_DIR", str(tmp_path))
    monkeypatch.setenv("NEXUS_OAUTH_APP_ADMINS", "other")
    endpoint = '/auth/studio/apps/' + provider
    headers = {'Origin': 'http://localhost'}
    form = dict(client_id='test-app', secret='private-value')
    assert client.get(endpoint).json['managed']
    for suffix in ('_ID', '_SECRET'):
        monkeypatch.delenv(social_apps.PREFIXES[provider] + suffix)
    assert client.post(endpoint, data=form, headers=headers).status_code == 403
    monkeypatch.setenv("NEXUS_OAUTH_APP_ADMINS", "canonical")
    assert client.post(endpoint, data=form).status_code == 403
    result = client.post(endpoint, data=form, headers=headers)
    assert result.json['client_id'] == 'test-app'
    assert result.json['configured'] and b'private-value' not in result.data
    assert b'private-value' not in next(tmp_path.glob('*.enc')).read_bytes()
    assert web._browser_login.onboarding._social_app(provider) == ('test-app', 'private-value')
    assert web._browser_login.provider_client_id(provider) == 'test-app'


def test_studio_linkedin_retry_profile_after_scope_denial(browser_routes, monkeypatch):
    web, exchanges = browser_routes
    client = web.app.test_client()
    client.set_cookie(web._WEB_SESSION_COOKIE_NAME, 'browser')
    monkeypatch.setattr(web._browser_login, 'connection_owner', lambda sid: 'canonical')
    monkeypatch.setenv('NEXUS_LINKEDIN_SCOPES', 'openid profile email w_member_social r_verify')

    def start(choice):
        response = client.post('/auth/studio/linkedin', headers={'Origin': 'http://localhost'},
                               data={'action': 'connect', 'organization_consent': choice})
        return parse_qs(urlsplit(response.json['authorization_url']).query)

    query = start('yes')
    assert set(query['scope'][0].split()) == {'openid', 'profile', 'r_organization_admin', 'w_organization_social'}
    callback = '/auth/linkedin/callback'
    denied = client.get(callback, query_string={'error': 'unauthorized_scope_error', 'state': query['state'][0]})
    assert denied.status_code == 400 and b'Profile only' in denied.data and not exchanges
    retry = start('no')
    assert retry['scope'] == ['openid profile']
    assert retry['state'] != query['state']
    done = client.get(callback, query_string={'state': retry['state'][0], 'code': 'fixture'})
    assert done.status_code == 303 and done.location == '/#connectors'
    assert exchanges == [('linkedin', 'fixture')]


@pytest.mark.parametrize("browser_routes", ["real_linkedin"], indirect=True)
def test_studio_linkedin_member_consent_and_grant(browser_routes, monkeypatch):
    from types import SimpleNamespace
    from nexus.core.auth import oauth_onboarding_domain as auth
    from nexus.connectors.linkedin import linkedin_connector_service

    web, _ = browser_routes
    client = web.app.test_client()
    client.set_cookie(web._WEB_SESSION_COOKIE_NAME, "browser")
    monkeypatch.setattr(web._browser_login, "connection_owner", lambda sid: "canonical")
    monkeypatch.delenv("NEXUS_LINKEDIN_TARGETS", raising=False)
    token = {"access_token": "fixture-token", "expires_in": 3600, "scope": "openid profile"}

    def exchange(url, **kwargs):
        assert url == "https://www.linkedin.com/oauth/v2/accessToken"
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: token)

    monkeypatch.setattr(auth.requests, "post", exchange)
    monkeypatch.setattr(auth.LinkedInClient, "get_profile_me", lambda self, **kw: {"name": "Ada", "sub": "abc"})
    endpoint = "/auth/studio/linkedin"

    def start_member(choice="member"):
        response = client.post(endpoint, headers={"Origin": "http://localhost"},
                               data={"action": "connect", "organization_consent": choice})
        query = parse_qs(urlsplit(response.json["authorization_url"]).query)
        expected = "openid profile w_member_social" if choice == "member" else "openid profile"
        assert query["scope"] == [expected]
        return query["state"][0]

    callback = "/auth/linkedin/callback"
    denied = client.get(callback, query_string={"state": start_member(), "error": "unauthorized_scope_error"})
    assert denied.status_code == 400 and b"Share on LinkedIn" in denied.data
    missing = client.get(callback, query_string={"state": start_member(), "code": "test"})
    assert missing.status_code == 400 and b"did not grant" in missing.data
    token["scope"] = "openid%20profile%20w_member_social"
    result = client.get(callback, query_string={"state": start_member(), "code": "test"})
    assert result.status_code == 303 and result.location == "/#connectors"
    connection = linkedin_connector_service.get_connection(nexus_id="canonical")
    assert connection.member_publish_name == "Ada" and connection.author_urn == "urn:li:person:abc"
    status = client.get(endpoint)
    assert status.json["member_name"] == "Ada" and status.json["targets"] == []
    assert b"fixture-token" not in status.data
    # Extra permissions on the provider token do not override the user's choice.
    assert client.get(callback, query_string={"state": start_member("no"), "code": "test"}).status_code == 303
    assert client.get(endpoint).json["member_name"] is None
