import json
from types import SimpleNamespace

import pytest

from nexus.core import studio_model_discovery as discovery
from nexus.core.studio import StudioService
from nexus.core.studio_routing import caller_catalog, candidates
from nexus.core.studio_team import NexusTeamPolicy


def test_catalog_formats_preserve_provider_ids_and_ignore_hidden_models():
    response = {"models": [{"slug": "one", "visibility": "list"}, {"slug": "two", "visibility": "hide"}]}
    assert discovery.parse_cli("codex", json.dumps(response)) == [{"id": "one", "name": "one"}]
    assert discovery.parse_cli("agy", "Fetching...\nabc-high\tABC High\n")[0]["id"] == "abc-high"
    models = discovery.parse_cli("opencode", "other/test\nopencode/a\nopencode-go/b\nopencode/a")
    assert [m["id"] for m in models] == ["opencode/a", "opencode-go/b"]
    response = {"type": "control_response", "response": {"response": {"models": [
        {"value": "default"}, {"value": "opus", "displayName": "Opus 5.5"}
    ]}}}
    assert discovery.parse_cli("claude-code", json.dumps(response)) == [{"id": "opus", "name": "Opus 5.5"}]
    with pytest.raises(ValueError):
        discovery.parse_cli("opencode", "Please sign in")
    with pytest.raises(ValueError):
        discovery.parse_cli("codex", '{"models":[]}')


def test_refresh_persistence_expiry_credentials_and_failure(tmp_path, monkeypatch):
    service = StudioService(tmp_path)
    cache = service.model_discovery
    monkeypatch.setattr(service, "providers", lambda: [{"id": "openai", "configured": True}])
    monkeypatch.setenv("OPENAI_API_KEY", "private-first")
    calls = []

    def load(provider, key):
        calls.append(key)
        if len(calls) == 4:
            raise RuntimeError("private-error")
        return [{"id": f"m{len(calls)}", "name": "Current"}]

    monkeypatch.setattr(discovery, "api_models", load)
    try:
        assert cache.inventory(refresh=True)[0]["models"][0]["id"] == "m1"
        cache = discovery.ModelDiscovery(service)
        assert cache.inventory(refresh=True)[0]["models"][0]["id"] == "m1"
        monkeypatch.setenv("OPENAI_API_KEY", "private-second")
        assert cache.inventory(refresh=True)[0]["models"][0]["id"] == "m2"
        path = cache._path(None, "openai")
        service._write(path, {**service._read(path), "next": 0})
        assert cache.inventory(refresh=True)[0]["models"][0]["id"] == "m3"
        stale = cache.inventory(refresh=True, force=True)[0]
        assert stale["catalog"]["failed"] and stale["models"][0]["id"] == "m3"
        assert "private" not in path.read_text() and "private" not in str(stale)
        assert len(calls) == 4
    finally:
        service.close()


def test_shared_accounts_isolated_and_subscription_does_not_enable_api(tmp_path, monkeypatch):
    team = NexusTeamPolicy(
        project_key="project", public_url="https://studio.test", login_url="https://studio.test/login",
        bindings={"ada": "owner", "bob": "operator", "guest": "viewer"},
        manager=SimpleNamespace(has_project_access=lambda *_: True),
        environment_resolver=lambda user: ({"NEXUS_ACCOUNT_AUTH_PROVIDERS": "claude", "USER": user}, None),
        runner_image="worker@sha256:" + "a" * 64,
    )
    monkeypatch.setattr("nexus.core.studio_team.shutil.which", lambda name: "/bin/" + name)
    def inspect(provider, env, image):
        assert provider == "claude-code" and image == team.runner_image
        return [{"id": env["USER"], "name": "Test"}], {"version": "1.0.0"}
    monkeypatch.setattr(discovery, "inspect_cli", inspect)
    service = StudioService(tmp_path)
    service.team = team
    try:
        cache = service.model_discovery
        with pytest.raises(PermissionError):
            cache.inventory("guest", refresh=True)
        for user in ("ada", "bob"):
            items = {m["id"]: m for m in cache.inventory(user, refresh=True)}
            assert not items["claude"]["configured"]
            assert items["claude-code"]["models"][0]["id"] == user
        cache.reject("ada", "claude-code", "ada")
        for user, expected in (("ada", []), ("bob", ["bob"])):
            items = cache.inventory(user)
            ids = caller_catalog(["claude-code"], [("claude-code", "ada")], items)
            assert [row["id"] for row in ids] == ["anthropic/" + m for m in expected]
    finally:
        service.team = None
        service.close()


def test_router_uses_matching_provider_and_blocks_stale_fallback():
    inventory = [
        {"id": "claude-code", "catalog": {"source": "discovered"}, "models": [{"id": "opus"}]},
        {"id": "claude", "catalog": {"source": "discovered"}, "models": [{"id": "api-only"}]},
    ]
    decision = {"selected_model": "anthropic/api-only", "fallbacks": ["anthropic/no", "anthropic/opus"]}
    assert candidates(decision, ["claude", "claude-code"], inventory) == [
        ("claude", "api-only"), ("claude-code", "opus")
    ]


def test_version_detection_is_independent_from_model_listing(monkeypatch):
    async def probe(self, version):
        return "codex-cli 0.9.4" if version else '{"models":[{"slug":"x","visibility":"list"}]}'
    monkeypatch.setattr(discovery.ContainerCLIProvider, "inspect_models", probe)
    monkeypatch.setattr(discovery, "latest_version", lambda _: "0.10.0")
    assert discovery.inspect_cli("codex", {}, "image")[1]["outdated"]
    monkeypatch.setattr(discovery, "latest_version", lambda _: 1 / 0)
    assert discovery.inspect_cli("codex", {}, "image")[0][0]["id"] == "x"


def test_model_refresh_http_requires_token_and_ignores_client_identity(tmp_path, monkeypatch):
    import threading
    import urllib.error
    import urllib.request
    from http.server import ThreadingHTTPServer

    from nexus.studio import make_studio_handler

    studio = StudioService(tmp_path)
    calls = []

    def inventory(identity, **kwargs):
        calls.append((identity, kwargs))
        return [{"id": "codex", "models": [{"id": "m", "name": "current"}]}]

    monkeypatch.setattr(studio.model_discovery, "inventory", inventory)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_studio_handler(studio, "test-token"))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        origin = f"http://127.0.0.1:{server.server_port}"
        request = urllib.request.Request(
            origin + "/api/providers/models", data=b'{"force":true,"requester_nexus_id":"other"}',
            headers={"Content-Type": "application/json", "Origin": origin},
        )
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request, timeout=5)
        assert error.value.code == 403 and not calls
        request.add_header("X-Nexus-Studio-Token", "test-token")
        with urllib.request.urlopen(request, timeout=5) as response:
            assert json.load(response)["items"][0]["models"][0]["id"] == "m"
        assert calls == [(None, {"refresh": True, "force": True})]
    finally:
        server.shutdown()
        server.server_close()
        studio.close()


def test_claude_aliases_and_opencode_prefixes_round_trip_with_router():
    from nexus.core.studio_routing import allowed_router_providers, router_model_id

    inventory = [
        {
            "id": "claude-code",
            "catalog": {"source": "discovered", "excluded": []},
            "models": [
                {"id": "opus", "name": "Opus 5.5"},
                {"id": "sonnet", "name": "Sonnet 5.5"},
                {"id": "claude-fable-5-2", "name": "Fable 5.2"},
            ],
        },
        {
            "id": "opencode",
            "catalog": {"source": "discovered", "excluded": []},
            "models": [
                {"id": "opencode/big-pickle", "name": "opencode/big-pickle"},
                {"id": "opencode-go/deepseek-v4-pro", "name": "opencode-go/deepseek-v4-pro"},
            ],
        },
    ]
    assert allowed_router_providers(["opencode"]) == ["opencode", "opencode-go"]
    assert allowed_router_providers(["codex", "claude", "claude-code", "x"]) == ["anthropic", "openai-codex"]

    cat_ids = [row["id"] for row in caller_catalog(["claude-code", "opencode"], inventory=inventory)]
    assert cat_ids == [
        "anthropic/claude-opus-5-5",
        "anthropic/claude-sonnet-5-5",
        "anthropic/claude-fable-5-2",
        "opencode/big-pickle",
        "opencode-go/deepseek-v4-pro",
    ]
    assert router_model_id("opencode", "opencode-go/deepseek-v4-pro") == "opencode-go/deepseek-v4-pro"
    assert router_model_id("claude-code", "opus", inventory) == "anthropic/claude-opus-5-5"

    decision = {
        "selected_model": "anthropic/claude-opus-5-5",
        "fallbacks": [
            "opencode/big-pickle",
            "opencode-go/deepseek-v4-pro",
            "anthropic/claude-fable-5-2",
        ],
    }
    assert candidates(decision, ["claude-code", "opencode"], inventory) == [
        ("claude-code", "opus"),
        ("opencode", "opencode/big-pickle"),
        ("opencode", "opencode-go/deepseek-v4-pro"),
        ("claude-code", "claude-fable-5-2"),
    ]

    inventory[0]["catalog"]["excluded"] = ["opus"]
    filtered_ids = [row["id"] for row in caller_catalog(["claude-code"], inventory=inventory)]
    assert "anthropic/claude-opus-5-5" not in filtered_ids
    assert candidates(decision, ["claude-code"], inventory) == [("claude-code", "claude-fable-5-2")]
