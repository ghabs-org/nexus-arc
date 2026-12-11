"""API tokens let scripts call shared Studio as the owner who made them, with a capped role."""

from datetime import UTC, datetime, timedelta

from tests.test_studio_team import team, wait  # noqa: F401  (fixture)


def bearer(token):
    return {"Authorization": f"Bearer {token}", "Origin": ""}


def test_api_tokens_act_for_their_creator_with_a_capped_role(team):  # noqa: F811
    service, policy, manager, request, _ = team
    code, created = request(
        "/api/workbench/apitokens/create",
        {"name": "Ops agent", "role": "operator", "expires_days": 30},
        user="owner",
    )
    assert code == 201 and created["token"].startswith("nxs_"), created
    token = created["token"]
    code, listed = request("/api/workbench/apitokens", user="owner")
    assert code == 200 and "secret_sha256" not in str(listed) and token not in str(listed)

    # No cookie and no cross-site token: the bearer token alone signs the request in.
    code, boot = request("/api/bootstrap", extra=bearer(token))
    assert code == 200 and boot["user"] == {"nexus_id": "owner", "role": "operator"}
    code, run = request(
        "/api/runs",
        {"kind": "tool", "tool": "text:wordcount", "args": ["one two"]},
        extra=bearer(token),
    )
    assert code in {201, 202}, run
    done = wait(service, run)
    assert done["requester_nexus_id"] == "owner" and done["api_token_id"] == created["id"]

    # The token's role, not the creator's, decides what it may do; tokens never manage tokens.
    assert request("/api/agents", {"name": "X", "instructions": "x"}, extra=bearer(token))[0] == 403
    assert request("/api/workbench/apitokens", extra=bearer(token))[0] == 403
    code, admin = request(
        "/api/workbench/apitokens/create", {"name": "Admin", "role": "owner"}, user="owner"
    )
    assert request("/api/workbench/apitokens", extra=bearer(admin["token"]))[0] == 403
    policy.bindings["owner"] = "builder"  # creator demoted: the token is capped too
    assert request("/api/bootstrap", extra=bearer(admin["token"]))[1]["user"]["role"] == "builder"
    policy.bindings["owner"] = "owner"

    # Other members cannot manage tokens; bad, revoked, expired or orphaned tokens fail.
    assert (
        request("/api/workbench/apitokens/create", {"name": "A", "role": "viewer"}, user="alice")[0]
        == 403
    )
    assert (
        request("/api/bootstrap", extra=bearer(token[:-1] + ("A" if token[-1] != "A" else "B")))[0]
        == 401
    )
    assert request(f"/api/workbench/apitokens/{created['id']}/revoke", {}, user="owner")[0] == 200
    assert request("/api/bootstrap", extra=bearer(token))[0] == 401
    path = service._path("api-tokens", admin["id"])
    record = service._read(path)
    service._write(
        path, {**record, "expires_at": (datetime.now(UTC) - timedelta(seconds=1)).isoformat()}
    )
    assert request("/api/bootstrap", extra=bearer(admin["token"]))[0] == 401
    service._write(path, record)
    manager.revoked.add("owner")
    assert request("/api/bootstrap", extra=bearer(admin["token"]))[0] == 401


def test_api_tokens_need_valid_input_and_shared_studio(team, tmp_path):  # noqa: F811
    from nexus.core.studio import StudioService

    _, _, _, request, _ = team
    for body in (
        {"name": "", "role": "viewer"},
        {"name": "x", "role": "admin"},
        {"name": "x", "role": "viewer", "expires_days": 400},
    ):
        assert request("/api/workbench/apitokens/create", body, user="owner")[0] == 400
    desktop = StudioService(tmp_path / "desktop")
    try:
        assert desktop.api_tokens.list(None) == {"enabled": False, "items": []}
        assert desktop.api_tokens.principal("Bearer nxs_" + "0" * 12 + "_" + "a" * 43) is None
    finally:
        desktop.close()
