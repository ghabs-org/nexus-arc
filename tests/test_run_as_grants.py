from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from io import BytesIO
from types import SimpleNamespace

import pytest

from nexus.connectors.run_as import DelegationGrant, run_as_authority
from nexus.connectors.run_as_grants import (
    GRANTS_DB_ENV,
    SqliteGrantStore,
    default_grant_store,
    reset_default_grant_store,
)
from nexus.core.command_bridge.http import CommandBridgeConfig, create_command_bridge_app


class _DummyRouter:
    pass


def _call_bridge(
    app,
    method: str,
    path: str,
    *,
    body: dict | None = None,
    query_string: str = "",
    auth_token: str = "test-token",
):
    raw = json.dumps(body).encode("utf-8") if body is not None else b""
    captured: dict = {}

    def start_response(status, headers):
        captured["status"] = status
        captured["headers"] = dict(headers)

    environ = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": query_string,
        "CONTENT_LENGTH": str(len(raw)),
        "wsgi.input": BytesIO(raw),
        "HTTP_AUTHORIZATION": f"Bearer {auth_token}",
    }
    payload = b"".join(app(environ, start_response))
    return captured["status"], json.loads(payload.decode("utf-8"))


@pytest.fixture
def isolated_grants_db(tmp_path, monkeypatch):
    db_path = tmp_path / "grants.sqlite"
    monkeypatch.setenv(GRANTS_DB_ENV, str(db_path))
    reset_default_grant_store()
    old_grants = run_as_authority._grants
    run_as_authority._grants = None
    try:
        yield db_path
    finally:
        run_as_authority._grants = old_grants
        reset_default_grant_store()


def test_sqlite_grant_store_crud_and_persistence(tmp_path):
    db_path = tmp_path / "grants.sqlite"
    store = SqliteGrantStore(db_path)

    expires = datetime.now(tz=UTC) + timedelta(hours=1)
    g1 = store.add(
        DelegationGrant(
            grantor="owner-1",
            grantee="agent-1",
            scopes=frozenset({"linkedin.*"}),
            expires_at=expires,
            grant_id="g-1",
        )
    )
    store.add(
        DelegationGrant(
            grantor="owner-2",
            grantee="agent-2",
            scopes=frozenset({"github.read"}),
            grant_id="g-2",
        )
    )

    loaded = store.get("g-1")
    assert loaded is not None
    assert loaded.grantor == "owner-1"
    assert loaded.grantee == "agent-1"
    assert loaded.scopes == frozenset({"linkedin.*"})
    assert loaded.expires_at == g1.expires_at

    assert [g.grant_id for g in store.find(grantor="owner-1", grantee="agent-1")] == ["g-1"]
    assert [g.grant_id for g in store.list_for(grantor="owner-2")] == ["g-2"]
    assert [g.grant_id for g in store.list_for(grantee="agent-1")] == ["g-1"]

    reopened = SqliteGrantStore(db_path)
    assert reopened.get("g-1") is not None
    assert reopened.revoke("g-1") is True
    assert reopened.revoke("g-1") is False
    assert reopened.get("g-1") is None


def test_default_grant_store_honors_env_and_resets(isolated_grants_db):
    store = default_grant_store()
    assert isinstance(store, SqliteGrantStore)
    assert store.path == isolated_grants_db
    store.add(DelegationGrant(grantor="u1", grantee="a1", scopes=frozenset({"*"}), grant_id="persist-1"))

    reset_default_grant_store()
    reloaded = default_grant_store()
    assert reloaded is not store
    assert reloaded.get("persist-1") is not None


def test_bridge_grant_endpoints_crud_and_filtering(isolated_grants_db):
    app = create_command_bridge_app(_DummyRouter(), config=CommandBridgeConfig(auth_token="test-token"))

    status, created = _call_bridge(
        app,
        "POST",
        "/api/v1/operator/run-as/grants",
        body={
            "grantor": "owner",
            "grantee": "agent-1",
            "scopes": ["linkedin.connection.use"],
            "ttl_seconds": 300,
        },
    )
    assert status.startswith("201")
    assert created["ok"] is True
    grant_id = created["grant"]["grant_id"]
    assert created["grant"]["active"] is True
    assert created["grant"]["scopes"] == ["linkedin.connection.use"]

    past = (datetime.now(tz=UTC) - timedelta(hours=1)).isoformat()
    status, expired_resp = _call_bridge(
        app,
        "POST",
        "/api/v1/operator/run-as/grants",
        body={
            "grantor": "owner",
            "grantee": "agent-2",
            "scopes": ["linkedin.*"],
            "expires_at": past,
            "grant_id": "expired-1",
        },
    )
    assert status.startswith("201")
    assert expired_resp["grant"]["active"] is False

    status, listed = _call_bridge(app, "GET", "/api/v1/operator/run-as/grants")
    assert status.startswith("200")
    assert [g["grant_id"] for g in listed["grants"]] == [grant_id]

    status, all_listed = _call_bridge(
        app, "GET", "/api/v1/operator/run-as/grants", query_string="include_expired=true"
    )
    assert status.startswith("200")
    assert {g["grant_id"] for g in all_listed["grants"]} == {grant_id, "expired-1"}

    status, filtered = _call_bridge(
        app,
        "GET",
        "/api/v1/operator/run-as/grants",
        query_string="grantor=owner&grantee=agent-2&include_expired=1",
    )
    assert status.startswith("200")
    assert [g["grant_id"] for g in filtered["grants"]] == ["expired-1"]

    status, revoked = _call_bridge(app, "DELETE", f"/api/v1/operator/run-as/grants/{grant_id}")
    assert status.startswith("200")
    assert revoked == {"ok": True, "grant_id": grant_id, "revoked": True}

    status, missing = _call_bridge(app, "DELETE", f"/api/v1/operator/run-as/grants/{grant_id}")
    assert status.startswith("404")
    assert missing["ok"] is False
    assert missing["error"] == "grant_not_found"


@pytest.mark.parametrize(
    "body",
    [
        {"grantee": "agent-1", "scopes": ["*"]},
        {"grantor": "owner", "grantee": "agent-1", "scopes": []},
        {"grantor": "owner", "grantee": "agent-1", "scopes": ["  "]},
        {
            "grantor": "owner",
            "grantee": "agent-1",
            "scopes": ["*"],
            "expires_at": "2030-01-01T00:00:00+00:00",
            "ttl_seconds": 60,
        },
        {"grantor": "owner", "grantee": "agent-1", "scopes": ["*"], "ttl_seconds": 0},
        {"grantor": "owner", "grantee": "agent-1", "scopes": ["*"], "ttl_seconds": -10},
        {"grantor": "owner", "grantee": "agent-1", "scopes": ["*"], "expires_at": "not-a-date"},
    ],
)
def test_bridge_grant_validation_errors(isolated_grants_db, body):
    app = create_command_bridge_app(_DummyRouter(), config=CommandBridgeConfig(auth_token="test-token"))
    status, data = _call_bridge(app, "POST", "/api/v1/operator/run-as/grants", body=body)
    assert status.startswith("400")
    assert data["ok"] is False


def test_bridge_grants_end_to_end_with_linkedin_publish(isolated_grants_db, monkeypatch):
    import nexus.connectors.linkedin as linkedin_mod
    import nexus.core.social_publish_linkedin as publish_mod
    from nexus.adapters.social.base import PublishResult

    monkeypatch.setenv("NEXUS_RUN_AS_MODE", "enforce")
    record = SimpleNamespace(
        linkedin_token_enc="enc",
        linkedin_author_urn="urn:li:person:owner",
        linkedin_token_expires_at=None,
    )
    monkeypatch.setattr(linkedin_mod, "_get_user_credentials", lambda _nid: record)
    monkeypatch.setattr(linkedin_mod, "_decrypt_secret", lambda _val: "token-123")
    monkeypatch.setattr(publish_mod, "_record_social_publish_event", lambda **_kw: None)

    class _StubAdapter:
        def __init__(self, access_token, author_urn):
            self.access_token = access_token
            self.author_urn = author_urn

        async def publish(self, post):
            return PublishResult.ok(
                platform="linkedin",
                campaign_id=post.campaign_id,
                idempotency_key="idem-1",
                post_id="ugc-1",
                dry_run=False,
            )

    monkeypatch.setattr(publish_mod, "LinkedInSocialAdapter", _StubAdapter)

    app = create_command_bridge_app(_DummyRouter(), config=CommandBridgeConfig(auth_token="test-token"))

    denied = publish_mod.publish_linkedin_text(
        content="hi", campaign_id="c1", nexus_id="owner", dry_run=False, principal_id="agent-1"
    )
    assert denied["ok"] is False and "run_as denied" in denied["error"]

    status, created = _call_bridge(
        app,
        "POST",
        "/api/v1/operator/run-as/grants",
        body={"grantor": "owner", "grantee": "agent-1", "scopes": ["linkedin.connection.use"]},
    )
    assert status.startswith("201")
    grant_id = created["grant"]["grant_id"]

    allowed = publish_mod.publish_linkedin_text(
        content="hi", campaign_id="c1", nexus_id="owner", dry_run=False, principal_id="agent-1"
    )
    assert allowed["ok"] is True

    status, _ = _call_bridge(app, "DELETE", f"/api/v1/operator/run-as/grants/{grant_id}")
    assert status.startswith("200")

    denied_again = publish_mod.publish_linkedin_text(
        content="hi", campaign_id="c1", nexus_id="owner", dry_run=False, principal_id="agent-1"
    )
    assert denied_again["ok"] is False and "run_as denied" in denied_again["error"]
