from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from nexus.connectors.linkedin import LinkedInConnectorError, LinkedInConnectorService
from nexus.connectors.run_as import (
    DelegationGrant,
    InMemoryGrantStore,
    RunAsAuthority,
    RunAsContext,
    RunAsDenied,
)


@pytest.fixture
def audit():
    return []


@pytest.fixture
def grants():
    return InMemoryGrantStore()


@pytest.fixture
def authority(grants, audit):
    return RunAsAuthority(grants=grants, sinks=[audit.append], mode="enforce")


def test_self_service_allowed_with_matching_scope(authority, audit):
    ctx = RunAsContext.self_service("u1", ["linkedin.*"])
    decision = authority.authorize(ctx, connector="linkedin", action="connection.use")
    assert decision.allowed and decision.reason == "self"
    assert audit[0]["allowed"] is True
    assert audit[0]["scope"] == "linkedin.connection.use"


def test_missing_scope_denied_and_audited(authority, audit):
    ctx = RunAsContext.self_service("u1", ["github.*"])
    with pytest.raises(RunAsDenied):
        authority.authorize(ctx, connector="linkedin", action="connection.use")
    assert audit[0]["allowed"] is False


def test_delegation_requires_grant(authority, grants):
    ctx = RunAsContext(principal_id="agent-1", acting_for="u1", actor_kind="agent", scopes={"*"})
    with pytest.raises(RunAsDenied):
        authority.authorize(ctx, connector="linkedin", action="connection.use")

    grant = grants.add(DelegationGrant(grantor="u1", grantee="agent-1", scopes={"linkedin.connection.*"}))
    decision = authority.authorize(ctx, connector="linkedin", action="connection.use")
    assert decision.allowed and decision.grant_id == grant.grant_id


def test_grant_scope_and_expiry_enforced(authority, grants):
    ctx = RunAsContext(principal_id="agent-1", acting_for="u1", scopes={"*"})
    grants.add(DelegationGrant(grantor="u1", grantee="agent-1", scopes={"linkedin.auth_status.read"}))
    with pytest.raises(RunAsDenied):
        authority.authorize(ctx, connector="linkedin", action="connection.use")

    expired = DelegationGrant(
        grantor="u1",
        grantee="agent-1",
        scopes={"*"},
        expires_at=datetime.now(tz=UTC) - timedelta(seconds=1),
    )
    grants.add(expired)
    with pytest.raises(RunAsDenied):
        authority.authorize(ctx, connector="linkedin", action="connection.use")


def test_revoked_grant_denied(authority, grants):
    ctx = RunAsContext(principal_id="agent-1", acting_for="u1", scopes={"*"})
    grant = grants.add(DelegationGrant(grantor="u1", grantee="agent-1", scopes={"*"}))
    assert grants.revoke(grant.grant_id)
    with pytest.raises(RunAsDenied):
        authority.authorize(ctx, connector="linkedin", action="connection.use")


def test_audit_record_has_no_secrets_and_sink_errors_swallowed(grants):
    def broken(_record):
        raise RuntimeError("sink down")

    authority = RunAsAuthority(grants=grants, sinks=[broken], mode="enforce")
    ctx = RunAsContext.self_service("u1", ["*"], workflow_id="wf-9", trace_id="t-1")
    record = authority.authorize(ctx, connector="linkedin", action="x").audit_record()
    assert record["workflow_id"] == "wf-9" and record["trace_id"] == "t-1"
    assert not any("token" in k for k in record)


def test_context_requires_identities():
    with pytest.raises(ValueError):
        RunAsContext(principal_id="", acting_for="u1")


def _service(monkeypatch, authority):
    import nexus.connectors.linkedin as linkedin_mod

    record = SimpleNamespace(
        linkedin_token_enc="enc",
        linkedin_author_urn="urn:li:person:abc",
        linkedin_token_expires_at=None,
    )
    monkeypatch.setattr(linkedin_mod, "_get_user_credentials", lambda nexus_id: record)
    monkeypatch.setattr(linkedin_mod, "_decrypt_secret", lambda value: "token-123")
    return LinkedInConnectorService(authority=authority)


def test_linkedin_get_connection_enforces_run_as(monkeypatch, authority, audit):
    service = _service(monkeypatch, authority)

    conn = service.get_connection(nexus_id="u1", run_as=RunAsContext.self_service("u1", ["linkedin.*"]))
    assert conn.access_token == "token-123"
    assert audit[-1]["scope"] == "linkedin.connection.use"

    with pytest.raises(RunAsDenied):
        service.get_connection(nexus_id="u1", run_as=RunAsContext.self_service("u1", ["linkedin.auth_status.*"]))


def test_linkedin_rejects_acting_for_mismatch(monkeypatch, authority):
    service = _service(monkeypatch, authority)
    with pytest.raises(LinkedInConnectorError):
        service.get_connection(nexus_id="u2", run_as=RunAsContext.self_service("u1", ["*"]))


def test_linkedin_legacy_call_without_run_as_unchanged(monkeypatch, authority, audit):
    service = _service(monkeypatch, authority)
    assert service.get_connection(nexus_id="u1").access_token == "token-123"
    assert audit == []


def test_audit_mode_records_denial_but_allows(grants, audit, monkeypatch):
    monkeypatch.setenv("NEXUS_RUN_AS_MODE", "audit")
    authority = RunAsAuthority(grants=grants, sinks=[audit.append])
    ctx = RunAsContext(principal_id="agent-1", acting_for="u1", scopes={"*"})
    decision = authority.authorize(ctx, connector="linkedin", action="connection.use")
    assert decision.allowed is False
    assert audit[0]["allowed"] is False and audit[0]["mode"] == "audit"


def test_env_enforce_mode_raises(grants, monkeypatch):
    monkeypatch.setenv("NEXUS_RUN_AS_MODE", "enforce")
    authority = RunAsAuthority(grants=grants)
    ctx = RunAsContext(principal_id="agent-1", acting_for="u1", scopes={"*"})
    with pytest.raises(RunAsDenied):
        authority.authorize(ctx, connector="linkedin", action="connection.use")


def test_audit_record_picks_up_current_trace(authority, audit):
    from nexus.core.trace_context import trace_span

    with trace_span() as span:
        authority.authorize(RunAsContext.self_service("u1", ["*"]), connector="linkedin", action="x")
    assert audit[-1]["trace_id"] == span.trace_id


def test_publish_linkedin_text_denies_foreign_principal_in_enforce(monkeypatch):
    import nexus.core.social_publish_linkedin as mod
    from nexus.connectors.run_as import run_as_authority

    monkeypatch.setenv("NEXUS_RUN_AS_MODE", "enforce")
    _service(monkeypatch, run_as_authority)
    result = mod.publish_linkedin_text(
        content="hi", campaign_id="c1", nexus_id="owner", dry_run=False, principal_id="intruder"
    )
    assert result["ok"] is False and "run_as denied" in result["error"]


def test_studio_campaigns_default_adapter_audits_x_and_meta(monkeypatch):
    from nexus.connectors.run_as import run_as_authority
    from nexus.core.studio_campaigns import StudioCampaigns

    seen = []
    monkeypatch.setattr(run_as_authority, "_sinks", [*run_as_authority._sinks, seen.append])
    monkeypatch.setattr(
        "nexus.core.auth.credential_store.get_user_credentials",
        lambda _identity: SimpleNamespace(
            x_oauth_token_enc="enc-tok",
            x_oauth_secret_enc="enc-sec",
            meta_page_token_enc="enc-meta",
            meta_page_id="page-1",
            meta_ig_account_id="ig-1",
        ),
    )
    monkeypatch.setattr("nexus.core.auth.credential_crypto.decrypt_secret", lambda v: f"dec-{v}")

    team = SimpleNamespace(assert_execution=lambda _identity: None)
    workbench = SimpleNamespace(studio=SimpleNamespace(team=team, sql_state=True))
    campaigns = StudioCampaigns(workbench)

    campaigns.default_adapter("x", "u1")
    campaigns.default_adapter("meta_instagram", "u1")

    scopes = [rec["scope"] for rec in seen]
    assert "x.connection.use" in scopes
    assert "meta.connection.use" in scopes
