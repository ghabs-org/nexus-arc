"""Known reasons why a run could not work, checked before it starts.

Everything here comes from local facts: the expiry times in the user's own CLI login,
a sign-in or model that the provider refused earlier, and the worker image on the
Docker host. No check calls a provider, so an unknown state never blocks a run.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

NAMES = {"codex": "Codex", "claude-code": "Claude Code", "agy": "Antigravity", "opencode": "OpenCode"}
# A refused sign-in stays refused until the login changes. Retry now and then all the
# same, in case the provider was at fault.
SIGN_IN_RETRY = 3600
SIGN_IN_REFUSED = re.compile(
    r"OAuth session expired|OAuth token (?:has )?(?:expired|been revoked)|failed to authenticate|"
    r"refresh token (?:was|has been|is) (?:already used|revoked|expired|invalid)|"
    r"not logged in|please (?:log|sign) ?in again",
    re.I,
)


class ProviderNotReadyError(ValueError):
    """The run cannot work as asked. The message says what to change."""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


def login_expired(env, now=None) -> bool:
    """Whether Claude Code's saved login can no longer be renewed."""
    if env.get("ANTHROPIC_API_KEY"):
        return False
    home = Path(env.get("HOME") or Path.home())
    try:
        login = json.loads((home / ".claude/.credentials.json").read_text("utf-8"))["claudeAiOauth"]
        ends = [login["expiresAt"], login["refreshTokenExpiresAt"]]
    except (OSError, ValueError, KeyError, TypeError):
        return False
    now = (now or time.time()) * 1000
    return all(type(end) in (int, float) and 0 < end <= now for end in ends)


class StudioRunChecks:
    def __init__(self, studio):
        self.studio = studio

    def _environment(self, identity):
        """The user's provider environment, and the worker image that uses it."""
        team = self.studio.team
        if not team:
            return os.environ, None
        try:
            values, error = team.environment_resolver(identity)
        except Exception:
            return None, team.runner_image
        return (None if error else values), team.runner_image

    def problem(self, identity, provider, model=None, *, environment=None):
        """``{"code", "message"}`` when this provider cannot run now, otherwise None."""
        if provider not in NAMES or self.studio._custom_provider_factory:
            return None
        name = NAMES[provider]
        discovery = self.studio.model_discovery
        record = discovery._read(discovery._path(identity, provider))
        env, image = environment or self._environment(identity)
        if env is None:
            return None  # Reported by the provider setup check
        refused = record.get("sign_in_refused") or {}
        if (provider == "claude-code" and login_expired(env)) or (
            refused.get("until", 0) > time.time()
            and refused.get("stamp") == self._stamp(provider, env, image)
        ):
            return {
                "code": "sign_in",
                "message": f"Your {name} sign-in has expired. {self._sign_in_again(provider)}",
            }
        if model and record.get("denied", {}).get(model, 0) > time.time():
            return {
                "code": "model",
                "message": f"{name} refused the model {model} for your account. "
                "Choose another model, or refresh the model list in Providers.",
            }
        if image:
            from nexus.core.studio_team import worker_image_missing

            if worker_image_missing(image):
                return {
                    "code": "worker_image",
                    "message": "The Studio worker image is missing on this server. "
                    "Ask the workspace owner to install the configured image.",
                }
        return None

    @staticmethod
    def _stamp(provider, env, image):
        from nexus.core.studio_model_discovery import fingerprint

        return fingerprint(provider, env, image)

    def _remember(self, identity, provider, value):
        discovery = self.studio.model_discovery
        path = discovery._path(identity, provider)
        with self.studio.lock:
            record = discovery._read(path)
            if value is None and "sign_in_refused" not in record:
                return
            record.pop("sign_in_refused", None)
            if value:
                record["sign_in_refused"] = value
            self.studio._write(path, record)

    def failed(self, identity, provider, message):
        """Remember a refused sign-in, tied to this exact login."""
        if provider not in NAMES or not SIGN_IN_REFUSED.search(str(message)):
            return
        env, image = self._environment(identity)
        if env is not None:
            self._remember(
                identity,
                provider,
                {"until": time.time() + SIGN_IN_RETRY, "stamp": self._stamp(provider, env, image)},
            )

    def succeeded(self, identity, provider):
        discovery = self.studio.model_discovery
        if provider in NAMES and "sign_in_refused" in discovery._read(
            discovery._path(identity, provider)
        ):
            self._remember(identity, provider, None)

    def require(self, identity, provider, model=None):
        found = self.problem(identity, provider, model)
        if found:
            raise ProviderNotReadyError(found["message"], found["code"])

    def explain(self, provider, message):
        """Add what to do to a refused sign-in."""
        if provider in NAMES and SIGN_IN_REFUSED.search(str(message)):
            return f"{message}. {self._sign_in_again(provider)}"
        return message

    def _sign_in_again(self, provider):
        place = "your Nexus account settings" if self.studio.team else f"the {NAMES[provider]} CLI"
        return f"Sign in again in {place}, then retry."

    def before_start(self, payload, pinned=()):
        """Refuse a new run whose providers are known not to work, before it is saved.

        A user with fallback providers is not refused: the run moves on to the next one.
        """
        kind = payload.get("kind", "chat")
        if kind not in {"chat", "build", "workflow", "delegation"}:
            return
        agents = payload.get("agent_snapshots") or {}
        if kind in {"workflow", "delegation"}:
            chosen = [(agent.get("name") or key, agent) for key, agent in agents.items() if key in pinned]
        else:
            chosen = [(None, agents.get(payload.get("agent_id")) or {})]
        identity = payload.get("requester_nexus_id")
        controls = self.studio.workbench.controls(self.studio.workbench.actor(payload))
        if controls.get("fallback_providers"):
            return
        checked = {}
        for agent, spec in chosen:
            # The same order as the run itself uses
            provider = str(payload.get("provider") or spec.get("provider") or "codex")
            model = payload.get("model") or spec.get("model")
            key = (provider, model)
            if key not in checked:
                checked[key] = self.problem(identity, provider, model)
            if checked[key]:
                message = checked[key]["message"]
                raise ProviderNotReadyError(
                    f"Agent {agent}: {message}" if agent else message, checked[key]["code"]
                )

    def before_schedule(self, data, owner):
        """Raise what is known to stop this schedule's run, without starting it."""
        from nexus.core.studio_agent_settings import pin_agents

        payload = {"requester_nexus_id": owner, "agent_snapshots": self.studio.versions.snapshots()}
        if data["target_kind"] == "workflow":
            payload.update(
                kind="workflow",
                workflow_id=data["target_id"],
                workflow_snapshot=self.studio.definition("workflows", data["target_id"]),
                workflow_snapshots={
                    item["id"]: item["document"]
                    for item in self.studio.definitions("workflows")
                    if item.get("document")
                },
            )
        else:
            payload["kind"] = "chat"
            if data["target_id"] not in {"studio-assistant", "general-assistant"}:
                payload["agent_id"] = data["target_id"]
        self.before_start(payload, pin_agents(self.studio, payload))

    def apply(self, inventory, identity=None):
        """Show known problems on the provider list, and leave those providers out of Auto."""
        ready = [item for item in inventory if item.get("configured") and item["id"] in NAMES]
        if ready and not self.studio._custom_provider_factory:
            environment = self._environment(identity)
            for item in ready:
                found = self.problem(identity, item["id"], environment=environment)
                if found:
                    item["problem"] = found
                    item["status"] = {
                        "sign_in": "Sign-in needed",
                        "worker_image": "Worker image missing",
                    }.get(found["code"], item["status"])
        return inventory
