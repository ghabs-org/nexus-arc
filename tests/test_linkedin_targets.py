"""Offline LinkedIn OAuth and organization verification. All transport is mocked."""

import json
from types import SimpleNamespace

import pytest

from nexus.connectors import linkedin_targets as targets
from nexus.connectors.linkedin import LinkedInConnectorError


@pytest.fixture
def auth(monkeypatch):
    routes = {
        "ArchiTech": {"organization": "Ghabs Org", "urn": "urn:li:organization:11"},
        "BioMe": {"organization": "BioSensAI", "urn": "urn:li:organization:22"},
    }
    monkeypatch.setenv("NEXUS_LINKEDIN_TARGETS", json.dumps(routes))
    monkeypatch.setenv("NEXUS_LINKEDIN_CLIENT_ID", "fixture")
    monkeypatch.setenv("NEXUS_LINKEDIN_CLIENT_SECRET", "dummy-secret")
    grant = {
        "active": True,
        "auth_type": "3L",
        "client_id": "fixture",
        "expires_at": 4102444800,
        "scope": "w_organization_social,r_organization_admin",
    }
    acl = {"organization": routes["ArchiTech"]["urn"], "role": "ADMINISTRATOR", "state": "APPROVED"}
    org = {"id": 11, "localizedName": "Ghabs Org"}
    calls = []

    def respond(url, **kw):
        assert kw["allow_redirects"] is False and kw["timeout"] <= 10
        calls.append(url)
        if url == "https://www.linkedin.com/oauth/v2/introspectToken":
            assert kw["data"]["token"] == "dummy-token"
            data = grant
        elif url == "https://api.linkedin.com/rest/organizationAcls":
            assert kw["params"]["q"] == "roleAssignee"
            data = {"elements": [acl]}
        else:
            assert url == "https://api.linkedin.com/rest/organizations/11"
            data = org
        return SimpleNamespace(status_code=200, json=lambda: data)

    monkeypatch.setattr(targets.requests, "post", respond)
    monkeypatch.setattr(targets.requests, "get", respond)
    return grant, acl, org, calls


def test_exact_organization(auth):
    targets.verify_organization("dummy-token", targets.target_for("ArchiTech"))
    assert len(auth[3]) == 3
    assert targets.target_for("BioMe")["organization"] == "BioSensAI"
    with pytest.raises(LinkedInConnectorError):
        targets.verify_organization("dummy-token", targets.target_for("BioMe"))


@pytest.mark.parametrize(
    "which,key,value",
    [
        (0, "active", False),
        (0, "client_id", "wrong"),
        (0, "expires_at", 1),
        (0, "scope", "w_member_social,r_organization_admin"),
        (0, "scope", "w_organization_social"),
        (0, "auth_type", "2L"),
        (1, "state", "REVOKED"),
        (1, "role", "ANALYST"),
        (1, "organization", "urn:li:person:11"),
        (2, "localizedName", "Wrong"),
        (2, "id", 22),
    ],
)
def test_fail_closed(auth, which, key, value):
    auth[which][key] = value
    with pytest.raises(LinkedInConnectorError):
        targets.verify_organization("dummy-token", targets.target_for("ArchiTech"))


def test_reject_arbitrary_author(auth, monkeypatch):
    with pytest.raises(ValueError):
        targets.target_for("unlisted")
    monkeypatch.setenv(
        "NEXUS_LINKEDIN_TARGETS",
        json.dumps({"fake": {"organization": "Member", "urn": "urn:li:person:42"}}),
    )
    with pytest.raises(ValueError):
        targets.routes()
    assert not auth[3]
