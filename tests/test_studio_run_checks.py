import json
import subprocess
import time
from types import SimpleNamespace

import pytest

from nexus.core import studio_team
from nexus.core.models import AgentResult
from nexus.core.studio import StudioService
from nexus.core.studio_run_checks import ProviderNotReadyError, login_expired
from nexus.core.studio_team import NexusTeamPolicy

EXPIRED = "Failed to authenticate: OAuth session expired and could not be refreshed"
IMAGE = "worker@sha256:" + "a" * 64


@pytest.fixture
def studio(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    policy = NexusTeamPolicy(
        project_key="project",
        public_url="https://studio.test",
        login_url="https://studio.test/login",
        bindings={"ada": "owner", "bob": "operator"},
        manager=SimpleNamespace(has_project_access=lambda *_: True),
        environment_resolver=lambda user: (
            {"NEXUS_ACCOUNT_AUTH_PROVIDERS": "claude,codex", "HOME": str(home)},
            None,
        ),
        runner_image=IMAGE,
    )
    monkeypatch.setattr(studio_team, "worker_image_missing", lambda image: False)
    monkeypatch.setattr("nexus.core.studio_team.shutil.which", lambda name: "/bin/" + name)
    service = StudioService(tmp_path / "project", team_policy=policy, state_dir=tmp_path / "state")
    service.home, service.calls, service.reply = home, [], AgentResult(success=True, output="ok")

    class Provider:
        async def check_availability(self):
            return True

        async def execute_agent(self, context):
            service.calls.append(context)
            return service.reply

    policy.provider = lambda name, payload, builder=False: Provider()
    yield service
    service.close()


def sign_in(studio, *, access=-1, refresh=-1):
    now = time.time()
    login = {"expiresAt": (now + access) * 1000, "refreshTokenExpiresAt": (now + refresh) * 1000}
    path = studio.home / ".claude/.credentials.json"
    path.write_text(json.dumps({"claudeAiOauth": login}))


def start(studio, provider="claude-code", **values):
    run = studio.start_run(
        {"task": "Hello", "provider": provider, "requester_nexus_id": "ada", **values}
    )
    for _ in range(400):
        run = studio.run(run["id"])
        if run["status"] not in {"queued", "running"}:
            return run
        time.sleep(0.02)
    raise AssertionError("run did not finish")


def test_an_expired_login_is_refused_before_a_run_is_saved(studio):
    sign_in(studio)
    with pytest.raises(ProviderNotReadyError, match="Claude Code sign-in has expired.*Nexus account"):
        start(studio)
    assert not studio.records("runs") and not studio.calls
    items = {item["id"]: item for item in studio.model_discovery.inventory("ada")}
    assert items["claude-code"]["status"] == "Sign-in needed"
    assert "problem" not in items["codex"]
    assert start(studio, "codex")["status"] == "completed"
    sign_in(studio, refresh=3600)  # The CLI renews this one by itself.
    assert start(studio)["status"] == "completed"


def test_an_unknown_login_never_blocks(tmp_path):
    path = tmp_path / ".claude/.credentials.json"
    assert not login_expired({"HOME": str(tmp_path)})
    path.parent.mkdir()
    for text in ("", "[]", "{}", '{"claudeAiOauth": {"expiresAt": 1}}',
                 '{"claudeAiOauth": {"expiresAt": 1, "refreshTokenExpiresAt": null}}'):
        path.write_text(text)
        assert not login_expired({"HOME": str(tmp_path)}), text
    path.write_text('{"claudeAiOauth": {"expiresAt": 1, "refreshTokenExpiresAt": 1}}')
    assert login_expired({"HOME": str(tmp_path)})
    assert not login_expired({"HOME": str(tmp_path), "ANTHROPIC_API_KEY": "key"})


def test_a_refused_sign_in_is_remembered_until_the_login_changes(studio):
    sign_in(studio, refresh=3600)
    studio.reply = AgentResult(success=False, output="", error=EXPIRED)
    run = start(studio)
    assert run["status"] == "failed" and run["error"].endswith(
        "Sign in again in your Nexus account settings, then retry."
    )
    studio.reply = AgentResult(success=True, output="ok")
    with pytest.raises(ProviderNotReadyError):
        start(studio)
    # Reading the model list again does not prove that the sign-in works.
    studio.model_discovery._update("ada", "claude-code", {"HOME": str(studio.home)}, True)
    assert studio.run_checks.problem("ada", "claude-code")["code"] == "sign_in"
    time.sleep(0.01)
    sign_in(studio, refresh=7200)
    assert start(studio)["status"] == "completed"
    path = studio.model_discovery._path("ada", "claude-code")
    assert "sign_in_refused" not in studio._read(path)


def test_a_refused_model_is_named_and_other_models_still_run(studio):
    studio.reply = AgentResult(
        success=False,
        output="",
        error="The 'm-1' model is not supported when using Codex with a ChatGPT account. "
        "model_not_in_accessible_catalog",
    )
    assert start(studio, "codex", model="m-1")["status"] == "failed"
    studio.reply = AgentResult(success=True, output="ok")
    with pytest.raises(ProviderNotReadyError, match="refused the model m-1"):
        start(studio, "codex", model="m-1")
    assert start(studio, "codex", model="m-2")["status"] == "completed"


def test_a_workflow_names_the_agent_that_cannot_run(studio):
    for name, provider in (("Writer", "codex"), ("Checker", "claude-code")):
        studio.save_definition(
            "agents", {"name": name, "provider": provider, "instructions": "Work"}
        )
    sign_in(studio)
    agents = studio.versions.snapshots()
    payload = {"kind": "workflow", "requester_nexus_id": "ada", "agent_snapshots": agents}
    writer, checker = sorted(agents, key=lambda key: agents[key]["provider"], reverse=True)
    studio.run_checks.before_start(payload, {writer})
    with pytest.raises(ProviderNotReadyError, match="Claude Code sign-in"):
        studio.run_checks.before_start(payload, {writer, checker})


def test_fallback_providers_take_over_instead_of_a_refusal(studio, monkeypatch):
    sign_in(studio)
    controls = studio.workbench.controls
    monkeypatch.setattr(
        studio.workbench,
        "controls",
        lambda actor: {**controls(actor), "fallback_providers": ["codex"]},
    )
    run = start(studio)
    assert run["status"] == "completed" and run["provider"] == "codex"
    assert run["attempts"][0]["provider"] == "claude-code"


@pytest.mark.parametrize(
    "returncode,stderr,missing",
    [
        (1, b"Error response from daemon: No such image: worker", True),
        (1, b"error during connect: refused", False),
        (0, b"", False),
    ],
)
def test_only_docker_saying_so_makes_an_image_missing(monkeypatch, returncode, stderr, missing):
    monkeypatch.setattr(studio_team, "_worker_images", {})
    monkeypatch.setattr("nexus.core.studio_team.shutil.which", lambda name: "/bin/docker")
    calls = []

    def run(command, **options):
        calls.append(command)
        return subprocess.CompletedProcess(command, returncode, b"", stderr)

    monkeypatch.setattr(studio_team.subprocess, "run", run)
    assert studio_team.worker_image_missing(IMAGE) is missing
    assert studio_team.worker_image_missing(IMAGE) is missing
    assert len(calls) == (1 if returncode == 0 else 2)  # Only a found image is remembered.


def test_a_missing_worker_image_is_reported(studio, monkeypatch):
    monkeypatch.setattr(studio_team, "worker_image_missing", lambda image: image == IMAGE)
    with pytest.raises(ProviderNotReadyError, match="worker image is missing"):
        start(studio, "codex")
