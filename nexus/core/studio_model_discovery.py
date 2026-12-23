"""Model inventory from provider metadata only. Never persist raw CLI output or credentials."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import platform
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.request import urlopen

from nexus.core.studio_team import ContainerCLIProvider, TeamAccessError

DAY = 86400
CLI = {
    "codex": ("codex", "debug", "models"),
    "agy": ("agy", "models"),
    "opencode": ("opencode", "models", "--standalone"),
    "claude-code": (
        "claude", "-p", "--input-format", "stream-json", "--output-format", "stream-json",
        "--verbose", "--tools", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
    ),
}
INITIALIZE = b'{"type":"control_request","request_id":"models","request":{"subtype":"initialize"}}\n'
API_KEYS = {"openai": "OPENAI_API_KEY", "claude": "ANTHROPIC_API_KEY"}
VERSION = re.compile(r"\b(?:v)?(\d+\.\d+\.\d+)\b")
MODEL_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_./:+-]{0,159}")
DENIED = re.compile(
    r"model_not_in_accessible_catalog|\bmodel_not_found\b|\bModelNotFoundError\b|"
    r"model [^\n]{1,120} (?:is not supported when using Codex|does not exist or you do not have access)",
    re.I,
)


def command(provider, version=False):
    args = CLI[provider]
    if version:
        return [args[0], "--version"], b""
    return list(args), INITIALIZE if provider == "claude-code" else b""


def normalize(rows):
    models = {}
    for model, label in rows:
        if isinstance(model, str) and MODEL_ID.fullmatch(model):
            name = " ".join(str(label or model).split())[:160]
            models[model] = {"id": model, "name": name}
    if not models:
        raise ValueError("No usable models")
    return list(models.values())


def parse_cli(provider, output):
    if provider == "codex":
        return normalize(
            (m["slug"], m.get("display_name")) for m in json.loads(output)["models"]
            if m.get("visibility") == "list"
        )
    if provider == "agy":
        return normalize(line.split("\t", 1) for line in output.splitlines() if "\t" in line)
    if provider == "opencode":
        return normalize(
            (line, line) for line in output.splitlines()
            if line.startswith(("opencode/", "opencode-go/"))
        )
    rows = []
    for line in output.splitlines():
        if not line.startswith("{"):
            continue
        event = json.loads(line)
        if event.get("type") != "control_response":
            continue
        for model in event["response"]["response"]["models"]:
            value, label = model["value"], model.get("displayName")
            if value != "default":
                # Keep the CLI's actual aliases. Display labels can change across releases.
                rows.append((value, label))
    return normalize(rows)


def api_models(provider, key):
    # Use the same SDK endpoints as the execution adapters, including pagination.
    if provider == "openai":
        from openai import OpenAI

        with OpenAI(api_key=key, timeout=12, max_retries=0) as client:
            return normalize(
                (m.id, m.id) for m in client.models.list()
                if re.match(r"^(gpt-|o[1-9])", m.id)
                and not re.search(r"audio|realtime|transcribe|tts|image|embedding|search-preview|instruct|codex", m.id)
            )
    from anthropic import Anthropic

    with Anthropic(api_key=key, timeout=12, max_retries=0) as client:
        return normalize((m.id, m.display_name) for m in client.models.list() if m.id.startswith("claude-"))


def latest_version(provider):
    arch = "arm64" if platform.machine().lower() in {"arm64", "aarch64"} else "amd64"
    urls = {
        "codex": "https://registry.npmjs.org/@openai%2fcodex/latest",
        "claude-code": "https://registry.npmjs.org/@anthropic-ai%2fclaude-code/latest",
        "agy": f"https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests/linux_{arch}.json",
        "opencode": "https://raw.githubusercontent.com/anomalyco/homebrew-tap/HEAD/opencode-v2.rb",
    }
    with urlopen(urls[provider], timeout=5) as response:
        raw = response.read(512_000).decode()
    if provider == "opencode":
        return re.search(r'^\s*version "(\d+\.\d+\.\d+)"', raw, re.M)[1]
    return VERSION.fullmatch(json.loads(raw)["version"])[1]


def inspect_cli(provider, env, image):
    if image:
        worker = ContainerCLIProvider(provider, env, image)

        def run(version):
            return asyncio.run(worker.inspect_models(version))
    else:
        from nexus.adapters.ai.opencode_provider import resolve_opencode_cli
        from nexus.core.provider_account_commands import resolve_provider_cli

        binary = resolve_opencode_cli() if provider == "opencode" else resolve_provider_cli(CLI[provider][0])
        if not binary:
            raise ValueError("CLI unavailable")

        def run(version):
            args, data = command(provider, version)
            result = subprocess.run(
                [binary, *args[1:]], input=data, capture_output=True, timeout=25,
                cwd=Path.home(), check=True,
            )
            return result.stdout.decode(errors="replace")

    info = {}
    try:
        version = VERSION.search(run(True))[1]
        info["version"] = version
        latest = latest_version(provider)
        info["latest"] = latest
        info["outdated"] = tuple(map(int, latest.split("."))) > tuple(map(int, version.split(".")))
    except Exception:
        pass  # Release metadata must never gate the account catalog.
    return parse_cli(provider, run(False)), info


def fingerprint(provider, env, image):
    home = Path(env.get("HOME") or Path.home())
    sources = {
        "codex": (Path(env.get("CODEX_HOME") or home / ".codex") / "auth.json", "OPENAI_API_KEY"),
        "claude-code": (home / ".claude/.credentials.json", "ANTHROPIC_API_KEY"),
        "agy": (Path(env.get("AGY_HOME") or home) / ".gemini/antigravity-cli/antigravity-oauth-token", ""),
        "opencode": (home / ".local/share/opencode/auth.json", "OPENCODE_API_KEY"),
    }
    path, key = sources.get(provider, (None, API_KEYS.get(provider)))
    stamp = None
    if path:
        try:
            stamp = path.stat().st_mtime_ns
        except OSError:
            pass
    alternate = None
    if provider == "opencode" and not image:
        alternate = env.get("OPENCODE_KEY") or env.get("OPENCODE_TOKEN")
    value = (image, env.get(key) or alternate, stamp, env.get("NEXUS_ACCOUNT_AUTH_PROVIDERS"))
    return hashlib.sha256(repr(value).encode()).hexdigest()


class ModelDiscovery:
    """One persistent record per Studio principal and provider, shared by UI and routing."""

    def __init__(self, studio):
        self.studio = studio
        self.stop = threading.Event()
        self.locks = {}
        self.guard = threading.Lock()

    def _path(self, identity, provider):
        principal = str(identity) if self.studio.team else "local"
        key = hashlib.sha256(f"{principal}/{provider}".encode()).hexdigest()
        return self.studio._path("provider-models", key)

    def _read(self, path):
        try:
            return self.studio._read(path)
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def reject(self, identity, provider, model):
        if not model or provider not in (*CLI, *API_KEYS):
            return
        path = self._path(identity, provider)
        with self.studio.lock:
            record = self._read(path)
            denied = record.setdefault("denied", {})
            denied[model] = time.time() + DAY
            if len(denied) > 256:
                del denied[min(denied, key=denied.get)]
            self.studio._write(path, record)

    def apply(self, inventory, identity=None):
        for item in inventory:
            if not item["configured"] or item["id"] not in (*CLI, *API_KEYS):
                continue
            record = self._read(self._path(identity, item["id"]))
            denied = [m for m, until in record.get("denied", {}).items() if until > time.time()]
            models = record.get("models", item.get("models", []))
            item["models"] = [m for m in models if m["id"] not in denied]
            item["catalog"] = {
                "source": "discovered" if "models" in record else "defaults",
                "updated": record.get("updated"),
                "failed": record.get("failed", False),
                "excluded": denied,
                **record.get("cli", {}),
            }
        return self.studio.run_checks.apply(inventory, identity)

    def inventory(self, identity=None, *, refresh=False, force=False):
        items = self.studio.providers()
        team = self.studio.team
        if not refresh or self.studio._custom_provider_factory:
            return self.apply(team.providers(items, identity) if team else items, identity)
        if team:
            team.assert_execution(identity)
            env, error = team.environment_resolver(identity)
            if error:
                raise TeamAccessError("Nexus provider setup is not ready")
            items = team.configured_providers(items, env)
        else:
            env = os.environ
        ready = [i["id"] for i in items if i["configured"] and i["id"] in (*CLI, *API_KEYS)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda p: self._update(identity, p, env, force), ready))
        return self.apply(items, identity)

    def _update(self, identity, provider, env, force):
        with self.guard:
            lock = self.locks.setdefault((identity, provider), threading.Lock())
        # A concurrent click waits for the current refresh rather than starting another.
        if not lock.acquire(blocking=False):
            with lock:
                return
        try:
            team = self.studio.team
            image = team.runner_image if team and provider in CLI else None
            if team and provider in CLI and not image:
                return
            path = self._path(identity, provider)
            previous = self._read(path)
            stamp = fingerprint(provider, env, image)
            if not force and stamp == previous.get("stamp") and time.time() < previous.get("next", 0):
                return
            try:
                if provider in CLI:
                    models, info = inspect_cli(provider, env, image)
                else:
                    models, info = api_models(provider, env[API_KEYS[provider]]), {}
                record = {"models": models, "cli": info, "updated": time.time()}
            except Exception:
                logging.getLogger(__name__).warning("Could not refresh %s model catalog", provider)
                record = {**previous, "failed": True}
            record.update(
                stamp=fingerprint(provider, env, image),
                next=time.time() + (900 if record.get("failed") else DAY),
            )
            with self.studio.lock:
                record["denied"] = {
                    m: until for m, until in self._read(path).get("denied", {}).items()
                    if until > time.time()
                }
                refused = self._read(path).get("sign_in_refused")
                if refused:  # a model list does not prove that the sign-in works
                    record["sign_in_refused"] = refused
                self.studio._write(path, record)
        finally:
            lock.release()

    def start(self):
        def loop():
            team = self.studio.team
            while not self.stop.is_set():
                principals = [k for k, role in team.bindings.items() if role != "viewer"] if team else [None]
                for identity in principals:
                    if self.stop.is_set():
                        return
                    try:
                        self.inventory(identity, refresh=True)
                    except Exception:
                        logging.getLogger(__name__).warning("Scheduled model discovery unavailable")
                self.stop.wait(900)

        threading.Thread(target=loop, name="studio-model-discovery", daemon=True).start()
