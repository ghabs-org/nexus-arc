"""Local workspace control plane, shared by the Studio server and embedders.

Definitions remain ordinary Nexus YAML. Conversation/run records live under
the selected workspace, and provider factories are injectable for applications.
"""

from __future__ import annotations

import asyncio
import copy
import difflib
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from nexus.adapters.ai.base import EFFORT_LEVELS, ExecutionContext
from nexus.adapters.registry import AdapterRegistry
from nexus.core.studio_graph import StudioGraph, StudioPausedError
from nexus.core.studio_models import default_models
from nexus.core.studio_state import matches
from nexus.core.workflow import WorkflowDefinition
from nexus.core.yaml_loader import YamlWorkflowLoader

_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}\Z")
# Keys the legacy step parser and loader read, plus `outputs` (documentation only)
# and the Studio aliases `prompt` and `parallel_with`.
LEGACY_STEP_FIELDS = frozenset(
    {
        "id",
        "name",
        "description",
        "agent_type",
        "prompt",
        "prompt_template",
        "inputs",
        "outputs",
        "tools",
        "condition",
        "on_success",
        "routes",
        "final_step",
        "parallel",
        "parallel_with",
        "retry",
        "retry_policy",
        "require_human_approval",
        "require_api_discovery",
        "context_policy",
        "audit_limit",
        "include_audit_history",
    }
)
_PROVIDERS = (
    ("codex", "Codex", "codex", "cli", "codex login"),
    ("claude-code", "Claude Code", "claude", "cli", "claude auth login"),
    ("agy", "Google Antigravity", "agy", "cli", "agy"),
    ("copilot", "GitHub Copilot", "copilot", "cli", "copilot login"),
    ("opencode", "OpenCode", "opencode", "cli", "opencode auth login"),
    ("openai", "OpenAI API", "OPENAI_API_KEY", "api", "Set OPENAI_API_KEY before launch"),
    ("claude", "Anthropic API", "ANTHROPIC_API_KEY", "api", "Set ANTHROPIC_API_KEY before launch"),
)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _attempt(provider: str, model: str | None, reason: str) -> dict:
    """One skipped provider candidate, as recorded on a run's ``attempts``."""
    from nexus.core.provider_dispatch import attempt_record

    return attempt_record(provider, model, reason)


def _session_summary(record):
    return {
        **{key: value for key, value in record.items() if key != "messages"},
        "message_count": len(record.get("messages", [])),
    }


def _identity(value: Any) -> str:
    value = str(value or "")
    if not _ID.fullmatch(value):
        raise ValueError("Invalid resource identifier")
    return value


class SubmissionConflictError(ValueError):
    """A submission key is taken, or an earlier launch with it has an uncertain outcome."""


class RunNotFoundError(FileNotFoundError):
    """No saved run has this ID. The message is safe to show."""


class StudioService:
    """Workspace operations; delegated credentials use Nexus encryption and private state."""

    def __init__(
        self,
        root: str | Path,
        provider_factory: Callable | None = None,
        builder_factory: Callable | None = None,
        transport=None,
        team_policy=None,
        state_dir=None,
        workbench_options=None,
        connection_options=None,
        external_options=None,
        artifact_options=None,
        state_options=None,
        knowledge_options=None,
        speech_options=None,
        data_tool_options=None,
        research_options=None,
        workflow_limits=None,
        media_options=None,
        workspace_file_options=None,
    ):
        self.root = Path(root).resolve()
        self.team = team_policy
        from nexus.core.studio_workflow_policy import workflow_limits as validate_workflow_limits

        self.workflow_limits = validate_workflow_limits(workflow_limits)
        self.state = Path(state_dir).resolve() if state_dir else self.root / ".nexus" / "studio"
        if self.team and (
            not state_dir
            or self.state.is_relative_to(self.root)
            or self.root.is_relative_to(self.state)
        ):
            raise ValueError(
                "Shared mode requires a private state directory outside the project workspace"
            )
        self.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.team and (
            self.state.stat().st_mode & 0o077 or self.state.stat().st_uid != os.getuid()
        ):
            raise ValueError("Shared state must be owned by this process user and have mode 0700")
        restore_guard = self.state / "restore-pending.json"
        if restore_guard.exists() or restore_guard.is_symlink():
            raise ValueError("SQL restore is incomplete; run stopped-workspace recover-sql first")
        self.provider_factory = provider_factory or AdapterRegistry().create_ai
        self._custom_provider_factory = provider_factory is not None
        from nexus.core.studio_model_discovery import ModelDiscovery

        self.model_discovery = ModelDiscovery(self)
        self.closing = False
        self._parsed_definitions: dict[tuple, dict] = {}  # by kind and checksum of the file
        self._updated: dict[Path, dict] = {}  # when each record file was updated, by directory
        self.sql_state = None
        state_options = state_options or {}
        if state_options:
            from nexus.core.studio_connections import env_name
            from nexus.core.studio_state import StudioSQLState

            url = state_options.get("url") or os.getenv(env_name(state_options.get("url_env")), "")
            if not url:
                raise ValueError("SQL state connection environment reference is not configured")
            self.sql_state = StudioSQLState(url, state_options.get("namespace"))
        self.lock = self.sql_state.lock if self.sql_state else threading.RLock()
        # File bytes accompany SQL records. Mark the backend without a DSN so
        # offline backup cannot accidentally omit the authoritative namespace.
        storage_path = self.state / "storage-backend.json"
        storage = {
            "format": "nexus-studio-storage/v1",
            "backend": "sql" if self.sql_state else "files",
            "namespace": self.sql_state.namespace if self.sql_state else None,
        }
        if storage_path.exists() and self._read(storage_path) != storage:
            if self.sql_state:
                self.sql_state.engine.dispose()
            raise ValueError("Private state belongs to a different storage backend or namespace")
        from nexus.core.studio_schema import upgrade

        self.schema = upgrade(self)
        self._write(storage_path, storage)
        from nexus.core.quick_build import QuickBuilder, build_provider
        from nexus.core.studio_catalog import StudioCatalog

        self.catalog = StudioCatalog(self)
        from nexus.core.studio_skill_import import StudioSkillImporter

        self.skill_import = StudioSkillImporter(self)
        self.graph = StudioGraph(self)
        from nexus.core.studio_legacy_workflows import StudioLegacyWorkflows

        self.legacy = StudioLegacyWorkflows(self)
        self.builder = QuickBuilder(self, builder_factory or provider_factory or build_provider)
        # Build or session id -> the run holding it, so a run frees only its own claim.
        self.active_builds: dict[str, str] = {}
        self.active_sessions: dict[str, str] = {}
        self.active_tasks: dict[str, tuple[Any, Any]] = {}
        from nexus.core.studio_connections import StudioConnections
        from nexus.core.studio_operations import StudioOperations

        self.connections = StudioConnections(self, **(connection_options or {}))
        from nexus.core.studio_oauth import StudioOAuth

        self.oauth = StudioOAuth(self)
        from nexus.core.studio_external import StudioExternalAgents

        self.external = StudioExternalAgents(self, **(external_options or {}))
        from nexus.core.studio_otel import StudioOtel

        self.otel = StudioOtel(self)
        from nexus.core.studio_a2a_server import StudioA2AServer

        self.a2a = StudioA2AServer(self)
        from nexus.core.studio_artifacts import StudioArtifacts

        self.artifacts = StudioArtifacts(self, **(artifact_options or {}))
        from nexus.core.agent_memory import AgentMemoryStore
        from nexus.core.cancel_registry import CancelRegistry
        from nexus.core.studio_volumes import VolumeManager
        from nexus.core.tool_guardrails import ExecutionGuard

        self.guardrails = ExecutionGuard(self.state)
        self.agent_memory = AgentMemoryStore(self.state / "agent_memory.sqlite")
        self.cancel_registry = CancelRegistry(self.state / "cancel_registry.sqlite")
        self.volumes = VolumeManager(
            self.state / "volumes", disk_guard=self.guardrails.disk_guard
        )
        self.operations = StudioOperations(self)
        from nexus.adapters.transport import MemoryTransport

        self.transport = transport or MemoryTransport()
        self.event_error = None
        self.event_topic = (
            "nexus.studio."
            + (
                hashlib.sha256(self.team.project_key.encode()).hexdigest()[:12] + "."
                if self.team
                else ""
            )
            + "events"
        )
        self.transport.subscribe(self.event_topic, self._record_event)
        from nexus.core.studio_workbench import StudioWorkbench

        self.workbench = StudioWorkbench(self, **(workbench_options or {}))
        if hasattr(self.workbench.router_client, "studio"):
            self.workbench.router_client.studio = self
        from nexus.core.studio_observability import StudioObservability

        self.observability = StudioObservability(self)
        from nexus.core.studio_conversations import StudioConversations
        from nexus.core.studio_execution import StudioExecution

        self.conversations = StudioConversations(self)
        self.execution = StudioExecution(self)
        from nexus.core.studio_run_retry import StudioRunRetry

        self.retry = StudioRunRetry(self)
        from nexus.core.studio_step_rerun import StudioStepRerun

        self.step_rerun = StudioStepRerun(self)
        from nexus.core.studio_telemetry import StudioTelemetry

        self.telemetry = StudioTelemetry(self)
        from nexus.core.studio_spend_limits import StudioSpendLimits

        self.spend_limits = StudioSpendLimits(self)
        from nexus.core.studio_retention import StudioRetention

        self.retention = StudioRetention(self)
        from nexus.core.studio_run_checks import StudioRunChecks

        self.run_checks = StudioRunChecks(self)
        from nexus.core.studio_run_alerts import StudioRunAlerts

        self.run_alerts = StudioRunAlerts(self)
        from nexus.core.studio_api_tokens import StudioApiTokens

        self.api_tokens = StudioApiTokens(self)
        from nexus.core.studio_messaging import StudioMessaging

        self.messaging = StudioMessaging(self)
        from nexus.core.studio_notifications import StudioNotifications
        from nexus.core.studio_readiness_tuning import ReadinessTuning
        from nexus.core.studio_run_limits import limits

        self.readiness_tuning = ReadinessTuning()
        self.run_limits = limits()
        self.notifications = StudioNotifications(self)
        from nexus.core.studio_openclaw import StudioOpenClaw

        self.openclaw = StudioOpenClaw(self)
        from nexus.core.studio_versions import StudioVersions

        self.versions = StudioVersions(self)
        from nexus.core.studio_knowledge import StudioKnowledge

        self.knowledge = StudioKnowledge(self, **(knowledge_options or {}))
        if hasattr(self.knowledge.embeddings, "studio"):
            self.knowledge.embeddings.studio = self
        from nexus.core.studio_collaboration import StudioCollaboration
        from nexus.core.studio_design import StudioDesign
        from nexus.core.studio_features import StudioFeatures

        self.collaboration = StudioCollaboration(self)
        self.designer = StudioDesign(self)
        self.features = StudioFeatures(self)
        from nexus.core.studio_speech import StudioSpeech

        self.speech = StudioSpeech(self, **(speech_options or {}))
        from nexus.core.studio_configuration import StudioConfiguration

        self.configuration = StudioConfiguration(self)
        from nexus.core.studio_resource_lifecycle import StudioResourceLifecycle

        self.resource_lifecycle = StudioResourceLifecycle(self)
        from nexus.core.studio_data_tools import StudioDataTools

        self.data_tools = StudioDataTools(self, **(data_tool_options or {}))
        from nexus.core.studio_recipes import StudioRecipes
        from nexus.core.studio_research import StudioResearch

        self.research = StudioResearch(self, **(research_options or {}))
        from nexus.core.studio_media import StudioMedia

        self.media = StudioMedia(self, **(media_options or {}))

        from nexus.core.studio_dynamic_embeds import StudioDynamicEmbeds

        self.dynamic_embeds = StudioDynamicEmbeds(self)
        from nexus.core.studio_rulesets import StudioRulesets

        self.rulesets = StudioRulesets(self)
        from nexus.core.studio_assistant import StudioAssistant
        from nexus.core.studio_workspace_files import StudioWorkspaceFiles

        self.workspace_files = StudioWorkspaceFiles(self, **(workspace_file_options or {}))
        from nexus.core.studio_workspace_git import StudioWorkspaceGit

        self.workspace_git = StudioWorkspaceGit(self)
        from nexus.core.studio_workspace_proposals import StudioWorkspaceProposals

        self.workspace_proposals = StudioWorkspaceProposals(self)
        self.assistant = StudioAssistant(self)
        self.recipes = StudioRecipes(self)
        from nexus.core.studio_mcp_server import StudioMCPServer

        self.mcp_server = StudioMCPServer(self)
        if self.sql_state:
            from nexus.core.studio_state import StudioDurableExecutor

            self.executor = StudioDurableExecutor(self, state_options.get("workers", 4))
        else:
            self.executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="nexus-studio")
            for run in self.records("runs", limit=None):
                if run["status"] in {"queued", "running"}:
                    self._update_run(
                        run["id"],
                        status="interrupted",
                        error="Previous Studio process stopped. Review its checkpoint and external effects before resuming.",
                    )
                    self.save_unsuccessful_turn(run["id"])
            for receipt in self.records("job-resumptions", limit=None):
                identity = receipt["run_id"]
                if self.run(identity)["status"] in {"queued", "running", "waiting"}:
                    self._update_run(
                        identity,
                        status="interrupted",
                        error="Studio stopped during workflow continuation handoff. Review checkpoints and effects before resuming.",
                    )
                self._path("job-resumptions", identity).unlink(missing_ok=True)
            for remote in self.records("external-runs", limit=None):
                if remote.get("status") in {
                    "sending",
                    "submitted",
                    "working",
                    "continuation-queued",
                }:
                    remote["status"] = "uncertain"
                    self._write(self._path("external-runs", remote["id"]), remote)
            for event in self.records("channel-events", limit=None):
                if event.get("status") in {
                    "launching",
                    "slack_launching",
                    "slack_files_fetching",
                    "slack_files_launching",
                }:
                    event.update(
                        status="uncertain",
                        error="Studio stopped while launching this event. Inspect its run before submitting again.",
                    )
                    self._write(self._path("channel-events", event["id"]), event)
            # Linked agents keep running through a restart; hand their saved tasks back.
            self.external.link.readopt(
                lambda run_id, payload: self.executor.submit(self._execute, run_id, payload, "")
            )

        self.speech.cleanup()

    def _path(self, collection: str, identity: str, suffix: str = "json") -> Path:
        path = self.state / collection / f"{_identity(identity)}.{suffix}"
        if not (
            path.resolve().is_relative_to(self.root) or path.resolve().is_relative_to(self.state)
        ):
            raise ValueError("Resource is outside the workspace")
        if self.sql_state and suffix == "json":
            from nexus.core.studio_state import SQLRecordPath

            return SQLRecordPath(self.sql_state, collection, _identity(identity), path)
        return path

    def _write(self, path: Path, value: Any) -> None:
        from nexus.core.studio_state import SQLRecordPath

        if isinstance(path, SQLRecordPath):
            self.sql_state.put(path.collection, path.identity, value)
            if path.collection == "runs" and hasattr(self, "notifications"):
                self.notifications.changed(value)
            return
        if not (
            path.resolve().is_relative_to(self.root) or path.resolve().is_relative_to(self.state)
        ):
            raise ValueError("Resource is outside the workspace")
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
            temporary.replace(path)
            if path.parent == self.state / "runs" and hasattr(self, "notifications"):
                self.notifications.changed(value)
        finally:
            temporary.unlink(missing_ok=True)

    def _read(self, path: Path) -> dict:
        from nexus.core.studio_state import SQLRecordPath

        if isinstance(path, SQLRecordPath):
            return self.sql_state.get(path.collection, path.identity)
        if not (
            path.resolve().is_relative_to(self.root) or path.resolve().is_relative_to(self.state)
        ):
            raise ValueError("Resource is outside the workspace")
        return json.loads(path.read_text(encoding="utf-8"))

    def providers(self) -> list[dict]:
        """Installation/configuration inventory, not an authentication or quota test."""
        from nexus.adapters.ai.opencode_provider import get_opencode_auth, resolve_opencode_cli
        from nexus.core.provider_account_commands import resolve_provider_cli

        items: list[dict] = []
        for identity, label, source, kind, setup in _PROVIDERS:
            cli_path = None
            if kind == "cli":
                if identity == "opencode":
                    cli_path = resolve_opencode_cli()
                else:
                    cli_path = resolve_provider_cli(source)

            configured = bool(cli_path) if kind == "cli" else bool(os.getenv(source))
            status = (
                "CLI installed"
                if kind == "cli" and cli_path
                else "API key configured"
                if kind == "api" and os.getenv(source)
                else "Setup needed"
            )
            setup_text = setup

            if identity == "opencode":
                auth = get_opencode_auth()
                if auth:
                    configured = True
                    if cli_path:
                        status = "CLI installed"
                    else:
                        status = "Logged in"
                        setup_text = (
                            f"Logged in ({auth[0]})\nCLI (optional): npm install -g opencode-ai"
                        )

            items.append(
                {
                    "id": identity,
                    "name": label,
                    "kind": kind,
                    "configured": configured,
                    "status": status,
                    "setup": setup_text,
                    "auth_verified": False,
                    "quota": None,
                    "models": default_models(identity),
                }
            )
        return items

    def provider_status(self) -> list[dict]:
        """Explicit local authentication checks, separate from cheap inventory reads."""
        if self.team:
            raise PermissionError("Local CLI sign-in checks are unavailable in shared workspaces")
        from nexus.core.provider_account_commands import resolve_provider_cli
        from nexus.core.provider_account_status import STATUS_COMMANDS, provider_account_status

        items = self.providers()
        checked = [item for item in items if item["id"] in STATUS_COMMANDS]

        def check(item):
            source = "claude" if item["id"] == "claude-code" else item["id"]
            return provider_account_status(item["id"], resolve_provider_cli(source))

        with ThreadPoolExecutor(max_workers=2) as executor:
            for item, authentication in zip(checked, executor.map(check, checked), strict=True):
                item["authentication"] = authentication
                item["auth_verified"] = authentication["state"] == "signed-in"
                if item["auth_verified"]:
                    item["status"] = (
                        "API credentials configured" if authentication["method"] == "api" else "Signed in"
                    )
                elif authentication["state"] == "signed-out":
                    item["status"] = "Sign-in needed"
                elif authentication["state"] == "unknown":
                    item["status"] = "Couldn’t verify sign-in"
        return self.model_discovery.apply(items)

    def _load_definition(self, path: Path) -> dict:
        """One saved definition. A file with known content is not parsed again."""
        content = path.read_bytes()
        revision = hashlib.sha256(content).hexdigest()
        key = (path.parent.name, revision)
        doc = self._parsed_definitions.get(key)
        if doc is None:
            doc = yaml.safe_load(content.decode("utf-8"))
            if not isinstance(doc, dict):
                raise ValueError("Definition must be a mapping")
            self._check_structure(path.parent.name, doc)
            if len(self._parsed_definitions) >= 1000:
                self._parsed_definitions.clear()
            self._parsed_definitions[key] = doc
        # Callers change what they get
        return {"id": path.stem, "document": copy.deepcopy(doc), "revision": revision}

    @staticmethod
    def _check_structure(kind: str, doc: dict) -> None:
        """Refuse a file that would break every list of definitions, such as an empty `spec:`."""
        from nexus.core.studio_resource_lifecycle import dependencies

        try:
            if kind == "agents":
                doc["spec"].keys()
            dependencies(kind, doc)
        except (KeyError, TypeError, AttributeError):
            part = "spec" if kind == "agents" else "steps or graph"
            raise ValueError(f"This file has an empty or malformed {part}. Correct it") from None
        except ValueError:
            pass  # A reference with an invalid ID is reported where it is used

    def definitions(self, kind: str) -> list[dict]:
        if kind not in {"agents", "workflows"}:
            raise ValueError("Unknown definition collection")
        directory = self.root / kind
        records = []
        for path in sorted(directory.glob("*.yaml")):
            if not path.resolve().is_relative_to(self.root):
                continue
            try:
                records.append(self._load_definition(path))
            except (ValueError, OSError, yaml.YAMLError) as exc:
                records.append({"id": path.stem, "error": str(exc)})
        lifecycle = getattr(self, "resource_lifecycle", None)
        if lifecycle is not None:
            # Surface reviewed-activation state so list/UI consumers
            # can tell a Current version from a runnable resource.
            saved = lifecycle.snapshot()
            for record in records:
                if "document" in record:
                    try:
                        record["lifecycle"] = lifecycle.launch_status(
                            f"{kind}:{record['id']}", saved
                        )
                    except (ValueError, OSError) as exc:
                        error = {"id": record["id"], "error": str(exc)}
                        record.clear()
                        record.update(error)
        return records

    def definition(self, kind: str, identity: str) -> dict:
        identity = _identity(identity)
        if kind not in {"agents", "workflows"}:
            raise ValueError("Unknown definition collection")
        path = self.root / kind / f"{identity}.yaml"
        # The listed name counts: some file systems also open "Writer" as "writer"
        if (
            path.parent.is_dir()
            and path.name in os.listdir(path.parent)
            and path.resolve().is_relative_to(self.root)
        ):
            try:
                return self._load_definition(path)["document"]
            except (OSError, yaml.YAMLError) as exc:
                raise ValueError(str(exc)) from exc
        raise FileNotFoundError(f"{kind.rstrip('s').title()} not found: {identity}")

    def _definition_document(self, kind: str, payload: dict) -> tuple[str, dict]:
        for field in ("name", "id", "description", "provider", "model", "instructions", "agent_type"):
            if payload.get(field) is not None and not isinstance(payload[field], str):
                raise ValueError(f"{field.replace('_', ' ').capitalize()} must be text")
        name = str(payload.get("name") or "").strip()
        identity = str(payload.get("id") or re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-"))
        _identity(identity)
        if not name:
            raise ValueError("Name is required")
        metadata = {"name": name, "description": str(payload.get("description") or "")}
        if kind == "agents":
            provider = str(payload.get("provider") or "codex")
            # "auto": each run asks the configured model router.
            auto = provider == "auto" and self.workbench.router_client is not None
            if provider not in {p[0] for p in _PROVIDERS} and not auto:
                raise ValueError("Unknown provider")
            timeout = int(payload.get("timeout_seconds", 600))
            if not 1 <= timeout <= 3600:
                raise ValueError("Timeout must be between 1 and 3600 seconds")
            doc = {
                "apiVersion": "nexus-arc/v1",
                "kind": "Agent",
                "metadata": metadata,
                "spec": {
                    "agent_type": str(payload.get("agent_type") or identity),
                    "provider": provider,
                    "purpose": str(payload.get("instructions") or ""),
                    "timeout_seconds": timeout,
                    "max_retries": 0,
                },
            }
            if payload.get("model"):
                doc["spec"]["model"] = str(payload["model"]).strip()
            if payload.get("effort"):
                effort = str(payload["effort"]).strip().lower()
                if effort not in EFFORT_LEVELS:
                    raise ValueError(f"Effort must be one of {', '.join(EFFORT_LEVELS)}")
                doc["spec"]["effort"] = effort
            if payload.get("guardrails") is not None:
                from nexus.core.studio_observability import validate_guardrails

                doc["spec"]["guardrails"] = validate_guardrails(payload["guardrails"])
            tools = payload.get("tool_ids", [])
            if isinstance(tools, str):
                tools = [name.strip() for name in tools.split(",") if name.strip()]
            if (
                not isinstance(tools, list)
                or len(tools) > 30
                or any(not isinstance(t, str) for t in tools)
            ):
                raise ValueError("Agent tools must be a list of up to 30 registered tool names")
            from nexus.tools import tool_registry

            if any(
                not tool_registry.get(t) or self.team and not self.team.tool_allowed(t, self)
                for t in tools
            ):
                raise ValueError("Choose registered tools allowed in this workspace")
            if tools:
                doc["spec"]["tool_ids"] = tools
            skills = payload.get("skill_ids", [])
            if isinstance(skills, str):
                skills = [s.strip() for s in skills.split(",") if s.strip()]
            self.catalog.context({"skill_ids": skills})
            if skills:
                doc["spec"]["skill_ids"] = skills
            from nexus.core.studio_agent_settings import validate_settings

            doc["spec"].update(validate_settings(self, payload))
        elif kind == "workflows" and payload.get("graph") is not None:
            if "a2a_exposed" in payload:
                if type(payload["a2a_exposed"]) is not bool:
                    raise ValueError("a2a_exposed must be true or false")
                metadata["a2a_exposed"] = payload["a2a_exposed"]
            doc = {
                "apiVersion": "nexus-arc/v1",
                "kind": "Workflow",
                "metadata": metadata,
                "graph": self.graph.validate(payload["graph"]),
            }
        elif kind == "workflows":
            if "a2a_exposed" in payload:
                if type(payload["a2a_exposed"]) is not bool:
                    raise ValueError("a2a_exposed must be true or false")
                metadata["a2a_exposed"] = payload["a2a_exposed"]
            steps = payload.get("steps")
            if not isinstance(steps, list) or not steps:
                raise ValueError("Add at least one workflow step")
            normalized_steps = []
            for step in steps:
                if not isinstance(step, dict):
                    raise ValueError("Each workflow step must be an object")
                unknown = sorted(set(step) - LEGACY_STEP_FIELDS, key=str)
                if unknown:
                    # A misspelt key (`retires`) would otherwise be ignored without a word.
                    hints = [
                        f"{key} (did you mean {match[0]}?)" if match else str(key)
                        for key in unknown
                        for match in [difflib.get_close_matches(str(key), LEGACY_STEP_FIELDS, 1)]
                    ]
                    raise ValueError("Unknown workflow step fields: " + ", ".join(hints))
                normalized = dict(step)
                if "parallel_with" in normalized and "parallel" not in normalized:
                    normalized["parallel"] = normalized.pop("parallel_with")
                if normalized.get("prompt") and not normalized.get("prompt_template"):
                    normalized["prompt_template"] = normalized.pop("prompt")
                normalized_steps.append(normalized)
            doc = {
                "apiVersion": "nexus-arc/v1",
                "kind": "Workflow",
                "metadata": metadata,
                "steps": normalized_steps,
            }
            YamlWorkflowLoader.load_from_dict(doc)
        else:
            raise ValueError("Unknown definition collection")
        return identity, doc

    def save_definition(self, kind: str, payload: dict) -> dict:
        identity, doc = self._definition_document(kind, payload)
        if kind == "agents" and "agent_card" not in doc["spec"]:
            from nexus.core.studio_agent_settings import default_agent_card

            doc["spec"]["agent_card"] = default_agent_card(
                identity,
                doc["metadata"]["name"],
                doc["metadata"].get("description", ""),
                doc["spec"].get("purpose", ""),
            )
        path = self.root / kind / f"{identity}.yaml"
        if not path.resolve().is_relative_to(self.root):
            raise ValueError("Resource is outside the workspace")
        with self.lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            # Creates only. Existing definitions can be edited in their source YAML.
            with path.open("x", encoding="utf-8") as handle:
                yaml.safe_dump(doc, handle, sort_keys=False, allow_unicode=True)
        self.workspace_git.commit([path], f"Create {kind[:-1]} {identity}")
        result = {
            "id": identity,
            "document": doc,
            "revision": hashlib.sha256(path.read_bytes()).hexdigest(),
        }
        self.versions.remember(kind, result)
        return result

    def update_definition(self, kind: str, identity: str, payload: dict) -> dict:
        identity = _identity(identity)
        with self.lock:
            current = next(
                (item for item in self.definitions(kind) if item["id"] == identity), None
            )
            if current is None:
                raise FileNotFoundError("Definition not found")
            if not payload.get("revision") or payload["revision"] != current.get("revision"):
                raise ValueError("Definition changed. Reopen before saving.")
            self.versions.remember(kind, current)
            _, doc = self._definition_document(kind, {**payload, "id": identity})
            if kind == "agents":
                spec = dict(current.get("document", {}).get("spec", {}))
                spec.update(doc["spec"])
                if not payload.get("model"):
                    spec.pop("model", None)
                if not payload.get("skill_ids"):
                    spec.pop("skill_ids", None)
                if spec.get("a2a_exposed") is True and "agent_card" not in spec:
                    from nexus.core.studio_agent_settings import default_agent_card

                    spec["agent_card"] = default_agent_card(
                        identity,
                        doc["metadata"]["name"],
                        doc["metadata"].get("description", ""),
                        spec.get("purpose", ""),
                    )
                doc["spec"] = spec
            elif kind == "workflows":
                current_meta = dict(current.get("document", {}).get("metadata", {}))
                current_meta.update(doc["metadata"])
                doc["metadata"] = current_meta
            path = self.root / kind / f"{identity}.yaml"
            if not path.resolve().is_relative_to(self.root):
                raise ValueError("Resource is outside the workspace")
            temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
            try:
                temporary.write_text(
                    yaml.safe_dump(doc, sort_keys=False, allow_unicode=True), encoding="utf-8"
                )
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
            self.workspace_git.commit([path], f"Update {kind[:-1]} {identity}")
            result = {
                "id": identity,
                "document": doc,
                "revision": hashlib.sha256(path.read_bytes()).hexdigest(),
            }
            self.versions.remember(kind, result)
            return result

    def delete_definition(self, kind: str, identity: str) -> dict:
        if kind not in {"agents", "workflows"}:
            raise ValueError("Unknown definition collection")
        identity = _identity(identity)
        path = self.root / kind / f"{identity}.yaml"
        if not path.resolve().is_relative_to(self.root):
            raise ValueError("Resource is outside the workspace")
        with self.lock:
            if not path.is_file():
                raise FileNotFoundError(f"{kind.rstrip('s').title()} not found: {identity}")
            path.unlink()
        self.workspace_git.commit([path], f"Delete {kind[:-1]} {identity}")
        return {"id": identity, "deleted": True}

    def records(
        self,
        collection: str,
        limit: int | None = 100,
        *,
        keep: Callable[[dict], bool] | None = None,
        without: dict | None = None,
        since: tuple[str, str] | None = None,
        before: tuple[str, str] | None = None,
        **where,
    ) -> list[dict]:
        """Records of a collection, most recently updated first.

        ``where`` keeps records whose field equals a value, or one of a tuple of
        values; ``without`` drops them. Both compare text fields, and a dot in the
        name reaches into a nested object. ``since`` and ``before`` are (field, UTC
        time): keep records from then on, or older ones that have the field. ``keep`` is a check on the whole record, such as who
        may see it. The limit counts only records that passed. SQL state filters in the database, so prefer these
        over loading a collection and filtering it afterwards.
        """
        if self.sql_state:
            values = self.sql_state.records(
                collection,
                limit,
                keep=keep,
                without=without,
                since=since,
                before=before,
                **where,
            )
            if collection == "sessions":
                values = [_session_summary(item) for item in values]
            return sorted(values, key=lambda item: item.get("updated_at", ""), reverse=True)[:limit]
        records = []
        directory = self._path(collection, "index").parent
        paths = directory.glob("*.json") if limit is None else self._recent_files(directory)
        for path in paths:
            if limit is not None and len(records) >= limit:
                break
            try:
                value = self._read(path)
                if not matches(value, where, without) or keep and not keep(value):
                    continue
                if since and str(value.get(since[0]) or "") < since[1]:
                    continue
                if before and not "" < str(value.get(before[0]) or "") < before[1]:
                    continue
                if collection == "sessions":
                    value = _session_summary(value)
                records.append(value)
            except (ValueError, OSError):
                continue
        return sorted(records, key=lambda item: item.get("updated_at", ""), reverse=True)[:limit]

    def _recent_files(self, directory: Path) -> list[Path]:
        """Record files, most recently updated first. Reads only files changed since last time."""
        known, current = self._updated.get(directory, {}), {}
        for path in directory.glob("*.json"):
            try:
                stat = path.stat()
                version = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
                entry = known.get(path)
                if not entry or entry[0] != version:
                    entry = (version, self._read(path).get("updated_at", ""))
                current[path] = entry
            except (ValueError, OSError):
                continue
        self._updated[directory] = current
        return sorted(current, key=lambda path: current[path][1], reverse=True)

    def _new_session(self, session_id: str, payload: dict) -> dict:
        return {
            "id": session_id,
            "title": payload.get("session_title") or payload["task"][:70],
            "messages": [],
            "created_at": _now(),
            "owner_id": payload.get("requester_nexus_id"),
            "knowledge_project_id": payload.get("knowledge_project_id"),
        }

    def save_unsuccessful_turn(self, run_id: str, payload: dict | None = None) -> None:
        """Keep a failed, cancelled or interrupted chat turn in its conversation.

        The turn is marked ``status: failed`` so it is shown but never sent back
        to a model as history. Saving twice for one run is a no-op.
        """
        run = self.run(run_id)
        data = {**run, **(payload or {})}
        session_id = data.get("session_id")
        if data.get("kind", "chat") != "chat" or not session_id or not data.get("task"):
            return
        if run.get("status") not in {"failed", "interrupted", "cancelled"}:
            return
        path = self._path("sessions", session_id)
        with self.lock:
            session = self._read(path) if path.exists() else self._new_session(session_id, data)
            if any(message.get("run_id") == run_id for message in session["messages"]):
                return
            provider = run.get("provider") or data.get("provider") or ""
            session["messages"].extend(
                [
                    {"role": "user", "content": data["task"], "run_id": run_id, "status": "failed"},
                    {
                        "role": "assistant",
                        "content": run.get("error") or f"The task was {run['status']}.",
                        "run_id": run_id,
                        "status": "failed",
                        "provider": provider,
                    },
                ]
            )
            session.update(
                updated_at=_now(),
                provider=provider,
                agent_id=data.get("agent_id"),
                model=data.get("model") or "",
                effort=data.get("effort") or "",
                studio_assistant=bool(data.get("studio_assistant")),
            )
            self._write(path, session)

    def session(self, identity: str) -> dict:
        return self._read(self._path("sessions", identity))

    def run(self, identity: str) -> dict:
        with self.lock:
            path = self._path("runs", identity)
            if not path.exists():
                raise RunNotFoundError(
                    "This run is not saved here. Finished runs are removed after the time "
                    "set in Workbench, Controls"
                )
            return self._read(path)

    def _record_event(self, topic: str, payload: dict) -> None:
        event = {
            key: str(payload.get(key, ""))[:200] for key in ("run_id", "status", "kind", "source")
        }
        event.update(id=uuid.uuid4().hex, updated_at=_now())
        self._write(self._path("events", event["id"]), event)

    def runtime_status(self) -> dict:
        runs = self.records("runs")
        return {
            "transport": type(self.transport).__name__,
            "topic": self.event_topic,
            "scope": "recent 100 workspace runs",
            "queued": sum(run["status"] == "queued" for run in runs),
            "running": sum(run["status"] == "running" for run in runs),
            "waiting": sum(run["status"] == "waiting" for run in runs),
            "event_error": self.event_error,
            "trace_export_error": self.telemetry.push_error,
            "events": self.records("events"),
            "workspace": str(self.root),
            "access": "Nexus authenticated team" if self.team else "single-user loopback",
            "workers": len(self.executor.threads) if self.sql_state else 4,
            "state_backend": self.sql_state.engine.dialect.name
            if self.sql_state
            else "local files",
            "durable_jobs": bool(self.sql_state),
        }

    def export_definitions(self) -> dict:
        return {
            "format": "nexus-studio-export/v1",
            "exported_at": _now(),
            "agents": self.definitions("agents"),
            "workflows": self.definitions("workflows"),
            "catalog": {
                kind: self.catalog.list(kind, archived=True)
                for kind in (
                    "prompts",
                    "skills",
                    "toolsets",
                    "models",
                    "decisionmodels",
                    "connectors",
                    "entrypoints",
                    "schedules",
                    "evaluations",
                    "datasets",
                    "evaluators",
                    "experiments",
                    "externalagents",
                )
            },
        }

    def _update_run(self, identity: str, **values: Any) -> None:
        with self.lock:
            run = self.run(identity)
            previous_status = run.get("status")
            old_approvals = run.get("awaiting_approval", [])
            old_inputs = run.get("awaiting_input", [])
            if "provider" in values:
                values["providers_used"] = list(
                    dict.fromkeys([*run.get("providers_used", []), values["provider"]])
                )
            run.update(values, updated_at=_now())
            self._write(self._path("runs", identity), run)
            if run.get("kind") == "evaluation" and values.get("status") in {
                "cancelled",
                "interrupted",
            }:
                report_path = self._path("evaluation-reports", identity)
                if report_path.exists():
                    report = self._read(report_path)
                    if not report.get("complete"):
                        report.update(evaluation_status=values["status"], updated_at=_now())
                        self._write(report_path, report)
            if hasattr(self, "execution"):
                if "status" in values and values["status"] != previous_status:
                    self.execution.record(
                        identity, "run", status=values["status"], previous_status=previous_status
                    )
                for field, previous, kind in (
                    ("awaiting_approval", old_approvals, "approval"),
                    ("awaiting_input", old_inputs, "input"),
                ):
                    if field in values and values[field] != previous:
                        for item in values[field] or previous:
                            self.execution.record(
                                identity,
                                kind,
                                status="waiting" if values[field] else "resolved",
                                node_id=item.get("id"),
                                node_name=item.get("name"),
                            )
                if values.get("artifact_id"):
                    self.execution.record(
                        identity,
                        "artifact",
                        status="created",
                        artifact_id=values["artifact_id"],
                        artifact_revision=values.get("artifact_revision"),
                    )
            if hasattr(self, "run_alerts"):
                try:
                    self.run_alerts.changed(run, previous_status, old_approvals)
                except (ValueError, OSError):  # an alert never decides how a run ends
                    logging.getLogger(__name__).warning("A run alert could not be queued")
            if "status" in values:
                self.workbench.audit(run)
                if values["status"] != previous_status and values["status"] in {
                    "completed",
                    "failed",
                    "cancelled",
                    "interrupted",
                }:
                    self.telemetry.push_run(identity)
                if values["status"] in {"waiting", "completed", "failed", "interrupted"} and (
                    self._path("graph-runs", identity).exists()
                    or self._path("yaml-runs", identity).exists()
                ):
                    try:
                        actor = (
                            {"nexus_id": run.get("requester_nexus_id"), "role": "owner"}
                            if self.team
                            else None
                        )
                        self.workbench.capture_checkpoint(identity, actor)
                    except (ValueError, OSError, sqlite3.Error):
                        self.workbench.audit_error = "Workflow checkpoint could not be captured"
                try:
                    self.transport.publish(
                        self.event_topic,
                        {
                            "run_id": identity,
                            "status": values["status"],
                            "kind": run["kind"],
                            "source": self.root.name,
                        },
                    )
                except Exception as exc:
                    self.event_error = str(exc)

    def _delta(self, identity: str, text: str) -> None:
        self.conversations.delta(identity, text)

    def _launch_receipt(self, requester, token, submission: str) -> Path:
        scope = json.dumps([requester, token, submission])
        return self._path("launch-receipts", hashlib.sha256(scope.encode()).hexdigest())

    def _received_run(self, receipt: dict) -> dict:
        if not self._path("runs", receipt["run_id"]).exists():
            raise SubmissionConflictError(
                "Launch receipt has no run. Review Activity before resubmitting"
            )
        return self.run(receipt["run_id"])

    def submitted_run(self, requester, token, submission: str) -> dict:
        """The run that this account and API token started with a submission key."""
        path = self._launch_receipt(requester, token, submission)
        if not path.exists():
            raise RunNotFoundError("No run was started with this request ID")
        return self._received_run(self._read(path))

    def start_run(self, payload: dict, *, callback_origin=None, step_rerun=None) -> dict:
        """Queue an explicitly selected agent/chat/workflow/tool; no implicit provider fallback."""
        payload = dict(payload)
        if not isinstance(payload.get("kind", "chat"), str):
            raise ValueError("Unknown run kind")
        # Bind retryable submissions to the authenticated actor, token and exact request.
        submission = payload.pop("idempotency_key", None)
        receipt_path = None
        if submission is not None:
            if not isinstance(submission, str) or not re.fullmatch(
                r"[a-zA-Z0-9_-]{16,80}", submission
            ):
                raise ValueError("Use a unique 16 to 80 character submission key")
            receipt_path = self._launch_receipt(
                payload.get("requester_nexus_id"), payload.get("_api_token"), submission
            )
            fingerprint = hashlib.sha256(
                json.dumps([payload, step_rerun], sort_keys=True).encode()
            ).hexdigest()

        def existing():
            if receipt_path is None or not receipt_path.exists():
                return None
            receipt = self._read(receipt_path)
            if receipt["fingerprint"] != fingerprint:
                raise SubmissionConflictError("Submission key already used with different inputs")
            return self._received_run(receipt)

        if "session_title" in payload:
            from nexus.core.studio_catalog import _text

            if payload.get("kind", "chat") != "chat" or payload.get("session_id"):
                raise ValueError(
                    "Use a title only when creating a new chat; rename saved conversations instead"
                )
            payload["session_title"] = _text(
                payload["session_title"], "Conversation name", 200
            ).strip()
        if type(payload.get("studio_assistant", False)) is not bool:
            raise ValueError("Studio assistant selection must be true or false")
        if payload.get("studio_assistant"):
            if payload.get("kind", "chat") != "chat" or payload.get("agent_id"):
                raise ValueError("Studio assistant requires a chat without a custom agent")
            payload["worker_tools"] = "none"
        payload["_media_profile_revisions"] = self.media.revisions()
        payload.pop("_evaluation_case", None)
        payload.pop("_workflow_limits", None)
        payload.pop("_callback_origin", None)
        payload.pop("_speech_profile_snapshot", None)
        # Seeded step outputs skip execution and approval gates, so only the server sets them.
        payload.pop("_step_rerun", None)
        if step_rerun:
            payload["_step_rerun"] = step_rerun
        if type(payload.get("external_callbacks", False)) is not bool:
            raise ValueError("Callback updates must be true or false")
        if payload.get("external_callbacks"):
            from nexus.core.studio_external_callbacks import origin

            if payload.get("kind") != "external" or payload.get("external_resume_id"):
                raise ValueError("Enable callbacks on the initial external task only")
            payload["_callback_origin"] = origin(
                self.team.public_url
                if self.team
                else callback_origin or self.external.callback_origin
            )
            from nexus.core.auth.delegated_credentials import seal

            seal("external-callback-readiness", {})
        if payload.get("kind", "chat") in {"chat", "build"}:
            from nexus.core.studio_team import worker_tool_level

            # Web search and fetch unless the request picks another tool level.
            payload["worker_tools"] = worker_tool_level(payload.get("worker_tools") or "web")
        elif "worker_tools" in payload:
            raise ValueError("Tools can be chosen for chat and Quick Build runs only")
        if payload.get("kind", "chat") == "chat" and payload.get("session_id"):
            previous_project = self.session(payload["session_id"]).get("knowledge_project_id")
            if previous_project:
                if payload.get("knowledge_project_id", previous_project) != previous_project:
                    raise ValueError("Start a new conversation to change its knowledge project")
                payload["knowledge_project_id"] = previous_project
        if self.team:
            identity = payload.get("requester_nexus_id")
            if not identity:
                # Such as the shared MCP secret, which stands for a deployment
                raise PermissionError(
                    "This connection is not tied to a Studio account, so it cannot start runs. "
                    "Connect with an API token instead: a workspace owner creates one with the "
                    "operator role in Workspace tools, Controls, API tokens"
                )
            role = self.team.bindings.get(identity)
            if not role or not self.team.manager.has_project_access(
                identity, self.team.project_key
            ):
                raise PermissionError("Nexus project access is required")
            self.team.authorize({"nexus_id": identity, "role": role}, "/api/runs", payload)
            payload["_role"] = role
        if receipt_path is not None:
            with self.lock:
                previous = existing()
                if previous:
                    return previous
        if payload.get("kind") in {
            "delegation",
            "campaign",
            "transcription",
            "decision",
            "external",
        }:
            self.workbench.jobs.prepare(payload)
            if payload["kind"] == "delegation" and len(payload["agent_ids"]) > self.run_limits.get(
                "delegates", 4
            ):
                raise ValueError("Run delegation budget exceeded")
        payload = self.catalog.expand(payload)
        if payload.get("kind") == "external":
            payload = self.external.prepare_payload(payload)
        payload = self.knowledge.prepare(payload)
        payload["agent_snapshots"] = self.versions.snapshots()
        kind = payload.get("kind", "chat")
        if kind not in {
            "chat",
            "workflow",
            "tool",
            "build",
            "evaluation",
            "delegation",
            "campaign",
            "transcription",
            "decision",
            "external",
            "knowledge-index",
            "knowledge-sync",
            "design",
            "speech",
        }:
            raise ValueError("Unknown run kind")
        if kind == "design":
            self.designer.prepare(payload)
        if kind == "evaluation":
            self.operations.evaluation_request(payload)
            payload["task"] = "Evaluate " + payload["suite_snapshot"]["name"]
        if kind == "speech":
            self.speech.prepare(payload)
        if kind != "tool" and not str(payload.get("task") or "").strip():
            raise ValueError("A task is required")
        launch_revisions = {}
        if kind == "workflow":
            launch_key = "workflows:" + str(payload.get("workflow_id"))
            launch_revisions[launch_key] = self.resource_lifecycle.assert_launch(launch_key)
            payload["_workflow_limits"] = dict(self.workflow_limits)
            payload["workflow_snapshot"] = self.definition("workflows", payload.get("workflow_id"))
            self.notifications.validate(payload["workflow_id"], payload["workflow_snapshot"])
            payload["workflow_snapshots"] = {
                item["id"]: item["document"]
                for item in self.definitions("workflows")
                if item.get("document") and item["document"].get("graph", {}).get("version") == 2
            }
        if kind == "chat" and payload.get("agent_id"):
            launch_key = "agents:" + payload["agent_id"]
            launch_revisions[launch_key] = self.resource_lifecycle.assert_launch(launch_key)
        extra_targets = []
        if kind == "delegation":
            extra_targets = ["agents:" + value for value in payload["agent_ids"]]
        elif kind == "external":
            extra_targets = ["externalagents:" + payload["external_agent_id"]]
        elif kind == "evaluation":
            extra_targets = ["evaluations:" + payload["evaluation_id"]]
            if payload.get("experiment_id"):
                extra_targets.append("experiments:" + payload["experiment_id"])
        for launch_key in extra_targets:
            launch_revisions[launch_key] = self.resource_lifecycle.assert_launch(launch_key)
        from nexus.core.studio_agent_settings import pin_agents

        pinned = pin_agents(self, payload)
        if not step_rerun:  # a re-run reuses finished steps, whose providers may be gone
            self.run_checks.before_start(payload, pinned)
        from nexus.core.studio_decision_images import pin as pin_decision_images

        pin_decision_images(self, payload)
        if kind == "tool":
            from nexus.tools import tool_registry

            if self.team and not self.team.tool_allowed(payload.get("tool"), self):
                raise PermissionError("Tool is not enabled for shared execution")
            if not tool_registry.get(str(payload.get("tool") or "")):
                raise ValueError("Unknown tool")
            if not isinstance(payload.get("args", []), list) or not isinstance(
                payload.get("kwargs", {}), dict
            ):
                raise ValueError("Tool arguments must be a list and keyword arguments an object")
            self.media.pin_tool(payload)
        provider = str(payload.get("provider") or "codex")
        auto = provider == "auto" and self.workbench.router_client is not None
        if provider not in {p[0] for p in _PROVIDERS} and not auto:
            raise ValueError("Unknown provider")
        if payload.get("agent_id"):
            self.definition("agents", payload["agent_id"])
        if kind == "build":
            payload["build_id"] = _identity(payload.get("build_id") or uuid.uuid4().hex)
        session_id = _identity(payload.get("session_id") or uuid.uuid4().hex)
        if self.team and payload.get("session_id"):
            existing_session = self.session(session_id)
            if not self.team.visible(
                existing_session,
                {"nexus_id": payload["requester_nexus_id"], "role": payload["_role"]},
            ):
                raise PermissionError("Conversation is private to another user")
        if (
            payload.get("session_id")
            and self._path("sessions", session_id).exists()
            and self.session(session_id).get("archived")
        ):
            raise ValueError("Restore this archived conversation before continuing it")
        run_id = uuid.uuid4().hex
        record = {
            "id": run_id,
            "kind": kind,
            "requester_nexus_id": payload.get("requester_nexus_id"),
            **({"api_token_id": payload["_api_token"]} if payload.get("_api_token") else {}),
            "status": "queued",
            "provider": {
                "tool": "local-tool",
                "transcription": "whisper-api",
                "decision": "decision-" + str(payload.get("backend") or ""),
                "campaign": "publishing",
                "delegation": "agent-delegation",
                "external": "external-agent",
                "knowledge-sync": "local-files",
            }.get(kind, provider),
            "task": str(payload.get("task") or payload.get("tool") or ""),
            "session_id": session_id if kind == "chat" else None,
            "output": "",
            "created_at": _now(),
            "updated_at": _now(),
        }
        if kind == "workflow":
            record["workflow_id"] = payload["workflow_id"]
        if payload.get("studio_assistant"):
            record["studio_assistant"] = True
        from nexus.core.studio_telemetry import _trace_id
        from nexus.core.trace_context import current_trace_id

        record["trace_id"] = current_trace_id() or _trace_id(run_id)
        if kind == "speech":
            record.update(
                speech_profile=payload["speech_profile"],
                speech_action=payload["_speech_profile_snapshot"]["settings"]["action"],
                speech_profile_revision=payload["_speech_profile_snapshot"]["digest"],
            )
        if kind == "build":
            record["build_id"] = payload["build_id"]
        if payload.get("artifact_ids") and payload.get("artifact_refs"):
            record["artifact_refs"] = [
                {"id": item["id"], "revision": item["revision"]}
                for item in payload["artifact_refs"]
            ]
        with self.lock:
            previous = existing()
            if previous:
                return previous
            for launch_key, launch_revision in launch_revisions.items():
                if self.resource_lifecycle.assert_launch(launch_key) != launch_revision:
                    raise ValueError("Resource changed while queuing; review its current revision")
            if self.sql_state:
                if kind == "chat" and self.records(
                    "runs", limit=1, session_id=session_id, status=("queued", "running")
                ):
                    raise ValueError("This conversation already has a running task")
                if kind == "build" and self.records(
                    "runs", limit=1, build_id=payload["build_id"], status=("queued", "running")
                ):
                    raise ValueError("This build is already generating a proposal")
            if kind == "build":
                if payload["build_id"] in self.active_builds:
                    raise ValueError("This build is already generating a proposal")
                self.builder.validate_request(payload)
                self.active_builds[payload["build_id"]] = run_id
            if kind == "chat" and session_id in self.active_sessions:
                raise ValueError("This conversation already has a running task")
            if kind == "chat":
                self.active_sessions[session_id] = run_id
            claim = None
            try:
                claim = self.workbench.reserve_launch(payload)
                if kind == "speech":
                    self.speech.bind_input(run_id, payload)
                if receipt_path is not None:
                    self._write(receipt_path, {"run_id": run_id, "fingerprint": fingerprint})
                self._write(self._path("runs", run_id), record)
                self.retry.remember(run_id, payload, session_id if kind == "chat" else "")
                self.executor.submit(self._execute, run_id, dict(payload), session_id)
            except BaseException:
                self.workbench.release_launch(claim)
                self.release_claims(run_id)
                raise
        return record

    def resume_workflow(self, run_id, payload):
        """Continue only after the prior invocation has stopped touching its checkpoints."""
        with self.lock:
            if self.sql_state:
                self.executor.resume(run_id, payload, "")
                return
            path = self._path("job-resumptions", run_id)
            if run_id in self.active_tasks:
                receipt = {
                    "format": "nexus-workflow-resumption/v1",
                    "run_id": run_id,
                    "owner_id": payload.get("requester_nexus_id"),
                    "source_token": None,
                    "payload": payload,
                    "session_id": "",
                }
                if path.exists() and self._read(path) != receipt:
                    raise ValueError("This workflow already has a pending continuation")
                self._write(path, receipt)
            else:
                path.unlink(missing_ok=True)
                self.executor.submit(self._execute, run_id, payload, "")

    def release_claims(self, run_id):
        """Free the conversation and build this run holds, and nothing a newer run claimed."""
        with self.lock:
            for claims in (self.active_sessions, self.active_builds):
                for identity in [key for key, holder in claims.items() if holder == run_id]:
                    del claims[identity]

    def _finish_unsuccessful_run(self, run_id, payload, *, save_turn=True, **values):
        # Readers must not observe a terminal run before its failed chat receipt.
        # SQLWorkspaceLock also commits these records in one existing transaction.
        with self.lock:
            self._update_run(run_id, **values)
            if save_turn:
                try:
                    self.save_unsuccessful_turn(run_id, payload)
                except Exception:  # preserve terminal status if conversation storage fails
                    pass
            # A reader who sees the terminal status may continue the conversation at once.
            self.release_claims(run_id)

    def _execute(self, run_id: str, payload: dict, session_id: str) -> None:
        async def execute():
            with self.lock:
                self.active_tasks[run_id] = (asyncio.get_running_loop(), asyncio.current_task())
            if self.run(run_id).get("cancel_requested") and not self.run(run_id).get(
                "cancellation_cleanup"
            ):
                self._finish_unsuccessful_run(run_id, payload, status="cancelled")
                return
            self._update_run(run_id, status="running")
            from nexus.core.studio_connections import execution_identity

            identity_token = execution_identity.set(payload.get("requester_nexus_id"))
            from nexus.core.studio_data_tools import current_run_id

            run_token = current_run_id.set(run_id)
            from nexus.core.studio_media import media_profile_revisions

            media_token = media_profile_revisions.set(payload.get("_media_profile_revisions"))
            try:
                if self.closing:
                    raise asyncio.CancelledError
                from nexus.core.studio_run_limits import deadline
                from nexus.core.studio_telemetry import _span_id, _trace_id
                from nexus.core.trace_context import recorded_span

                trace = self.run(run_id).get("trace_id") or _trace_id(run_id)
                timeout = asyncio.timeout(deadline(self, run_id))
                with recorded_span(trace, _span_id("run-" + run_id)):
                    try:
                        async with timeout:
                            await self._execute_async(run_id, payload, session_id)
                    except TimeoutError as exc:
                        if timeout.expired():
                            raise ValueError(
                                "Run time budget exhausted. Review any external actions"
                            ) from exc
                        raise
            except StudioPausedError:
                additions = (
                    {"cleanup_status": "waiting"}
                    if self.run(run_id).get("cancellation_cleanup")
                    else {}
                )
                self._update_run(run_id, status="waiting", **additions)
            except asyncio.CancelledError:
                requested = self.run(run_id).get("cancel_requested")
                interrupted = self.closing or not requested
                additions = (
                    {"cleanup_status": "interrupted"}
                    if self.run(run_id).get("cancellation_cleanup")
                    else {}
                )
                self._finish_unsuccessful_run(
                    run_id,
                    payload,
                    status="interrupted" if interrupted else "cancelled",
                    error="Execution cancelled; already-started external effects may still complete"
                    if requested
                    else "Studio stopped before the task completed",
                    **additions,
                )
            finally:
                execution_identity.reset(identity_token)
                current_run_id.reset(run_token)
                media_profile_revisions.reset(media_token)

        denied = False
        try:
            asyncio.run(execute())
        except Exception as exc:
            # Lost access must not create records on the user's behalf.
            denied = isinstance(exc, PermissionError)
            if self.run(run_id)["status"] != "cancelled":
                self._finish_unsuccessful_run(
                    run_id, payload, save_turn=not denied, status="failed", error=str(exc)
                )
        finally:
            try:
                if not denied:
                    self.save_unsuccessful_turn(run_id, payload)
            except Exception:  # never block run cleanup on conversation storage
                pass
            with self.lock:
                self.release_claims(run_id)
                self.active_tasks.pop(run_id, None)
                if not self.sql_state and not self.closing:
                    pending = self._path("job-resumptions", run_id)
                    if pending.exists():
                        receipt = self._read(pending)
                        if self.run(run_id)["status"] in {"queued", "waiting"}:
                            self._update_run(
                                run_id,
                                status="queued",
                                **(
                                    {"cleanup_status": "queued"}
                                    if self.run(run_id).get("cancellation_cleanup")
                                    else {}
                                ),
                            )
                            pending.unlink()
                            self.executor.submit(self._execute, run_id, receipt["payload"], "")
                        else:
                            pending.unlink()
            if payload.get("kind") == "speech" and not self.sql_state:
                self.speech.cleanup()

    async def _invoke(self, payload: dict, task: str, run_id: str, history: list | None = None):
        from nexus.core.studio_evaluation_workers import current_evaluation_slot

        # Refuse before a provider is chosen, so the router never records it as a failure.
        self.spend_limits.check(payload.get("requester_nexus_id"))
        evaluation_slot = current_evaluation_slot.get()
        if evaluation_slot:
            payload = {**payload, "parent_id": evaluation_slot}
        if payload.get("knowledge_snapshot"):
            actor = (
                {
                    "nexus_id": payload.get("requester_nexus_id"),
                    "role": self.team.bindings.get(payload.get("requester_nexus_id")),
                }
                if self.team
                else None
            )
            try:
                self.knowledge.validate_snapshot(payload["knowledge_snapshot"], actor)
            except ValueError as exc:
                # Archived or missing knowledge is lost access, not a task failure.
                raise PermissionError(str(exc)) from exc
        agent = (
            payload.get("agent_snapshots", {}).get(payload["agent_id"])
            or self.definition("agents", payload["agent_id"])["spec"]
            if payload.get("agent_id")
            else {}
        )
        if payload.get("studio_assistant"):
            agent = self.assistant.spec()
        requested = str(payload.get("provider") or agent.get("provider") or "codex")
        model = payload.get("model") or agent.get("model")
        raw_effort = payload.get("effort") or agent.get("effort")
        effort = str(raw_effort).strip().lower() if raw_effort else None
        if effort and effort not in EFFORT_LEVELS:
            raise ValueError(f"Effort must be one of {', '.join(EFFORT_LEVELS)}")
        from nexus.core.provider_dispatch import dispatch_with_fallback
        from nexus.core.studio_routing import AUTO

        decision, plan = None, [(requested, model)]
        if requested == AUTO:
            decision, plan = await self._auto_plan(
                payload, task, run_id, history=history, record=not evaluation_slot
            )
        if not evaluation_slot:  # evaluations and experiments compare exact providers
            plan = self._with_fallbacks(plan, payload)
        if "fallbacks" in self.run_limits:
            plan = plan[: 1 + self.run_limits["fallbacks"]]
        dispatch_state: dict = {"attempts": [], "used": None, "result": None, "executed": False}
        started = time.monotonic()

        probes = []
        ceiling = self.run_limits.get("probe_seconds", 10)

        async def check_readiness(name, provider):
            key = (payload.get("requester_nexus_id"), name)
            return await self.readiness_tuning.check(key, provider, ceiling, probes)

        requester = payload.get("requester_nexus_id")

        async def _resolve(provider_name: str, candidate_model: str | None):
            await asyncio.to_thread(
                self.run_checks.require, requester, provider_name, candidate_model
            )
            return (
                self.team.provider(provider_name, payload)
                if self.team
                else self.provider_factory(provider_name)
            )

        async def _run_candidate(provider, provider_name: str, candidate_model: str | None):
            result = await self._invoke_provider(
                provider,
                provider_name,
                candidate_model,
                effort,
                agent,
                payload,
                task,
                run_id,
                history,
                evaluation_slot,
            )
            self.run_checks.succeeded(requester, provider_name)
            return result

        def _handle_error(provider_name: str, candidate_model: str | None, exc: Exception) -> None:
            from nexus.core.studio_model_discovery import DENIED

            self.run_checks.failed(requester, provider_name, exc)
            if candidate_model and DENIED.search(str(exc)):
                self.model_discovery.reject(
                    payload.get("requester_nexus_id"), provider_name, candidate_model
                )

        try:
            outcome = await dispatch_with_fallback(
                plan,
                resolve_provider=_resolve,
                invoke_provider=_run_candidate,
                fallback_enabled=True,
                fallback_on_limit=True,
                fallback_on_error=False,
                availability_timeout=ceiling if len(plan) > 1 else None,
                readiness_check=None if evaluation_slot else check_readiness,
                on_limit=lambda name: self._observe_limit(payload, name),
                on_error=_handle_error,
                state=dispatch_state,
            )
            if outcome.result is not None:
                result = outcome.result
                provider_name, candidate_model = outcome.used
                if outcome.attempts:
                    self._update_run(run_id, fallback_from=plan[0][0], attempts=outcome.attempts)
                if decision and result.metadata is not None:
                    # Evaluation cases record the routed model per case and report their own outcome.
                    result.metadata["router"] = {
                        "decision_id": decision.get("decision_id"),
                        "routed_model": decision.get("selected_model"),
                        "provider": provider_name,
                        "model": candidate_model,
                    }
                return result
            tried = ", ".join(dict.fromkeys(name for name, _ in plan))
            if len(plan) == 1:
                raise ValueError(f"{plan[0][0]} is not ready. Check its setup in Providers.")
            raise ValueError(f"No provider was ready ({tried}). Check their setup in Providers.")
        except asyncio.CancelledError:
            dispatch_state["executed"] = False  # a stop is not a model failure
            raise
        finally:
            if probes and not evaluation_slot:
                with self.lock:
                    prior = self.run(run_id).get("readiness_checks", [])
                    self._update_run(run_id, readiness_checks=(prior + probes)[-32:])
            if dispatch_state["attempts"] and not evaluation_slot:
                self._update_run(run_id, attempts=dispatch_state["attempts"])
            if decision and dispatch_state["executed"] and not evaluation_slot:
                await self._report_router_outcome(
                    payload,
                    decision,
                    plan,
                    dispatch_state["used"],
                    dispatch_state["attempts"],
                    dispatch_state["result"],
                    started,
                    run_id,
                )

    async def _resolve_auto(self, payload, task, run_id=None, *, history=None, dry_run=False):
        """Ask the router for this task; returns (decision, [(provider, model), ...], ready, error).

        Sends the caller catalog (the models the ready providers run today), links
        back to this run, per-step hints, image/conversation signals and route mode.
        """
        from nexus.core import studio_routing

        router = self.workbench.router_client
        if not router:
            raise ValueError("Auto needs a model router in the Studio runtime configuration")
        identity = payload.get("requester_nexus_id")
        inventory = await asyncio.to_thread(self.model_discovery.inventory, identity, refresh=True)
        ready = [
            item["id"] for item in inventory if item.get("configured") and not item.get("problem")
        ]
        try:
            has_image = any(
                str(mime).startswith("image/") for _, _, mime in self.artifacts.input_records(payload)
            )
        except Exception:
            has_image = False
        try:
            profiles = [
                (item["data"].get("provider"), item["data"].get("model"))
                for item in self.catalog.list("models")
            ]
        except Exception:  # no profiles yet
            profiles = []
        fields = {
            "available_models": studio_routing.caller_catalog(ready, profiles, inventory),
            "nexus_context": {
                "nexus_project": self.root.name,
                "nexus_workflow_id": payload.get("workflow_id") or run_id,
                "nexus_step_id": payload.get("router_step") or payload.get("agent_id"),
            },
            "source_tag": f"studio:{run_id}" if run_id else "studio:preview",
            "route_mode": payload.get("route_mode"),
            "has_image": has_image or None,
            "conversation_context": studio_routing.conversation_context(history),
            "dry_run": dry_run or None,
        }
        if payload.get("router_task_type"):
            fields["classifier"] = {"task_type": payload["router_task_type"], "confidence": 0.9}
        # Stable A/B key: the conversation, so one chat stays in one router variant.
        key = payload.get("session_id")
        if not key and run_id:
            try:
                key = self.run(run_id).get("session_id")
            except FileNotFoundError:
                key = None
        decision, plan, error = None, [], None
        try:
            decision = await asyncio.to_thread(
                router.route,
                identity,
                str(task)[:8000],
                studio_routing.allowed_router_providers(ready),
                key or run_id,
                **fields,
            )
            plan = studio_routing.candidates(decision, ready, inventory)
        except PermissionError:
            raise
        except Exception as exc:  # router down or no eligible model: still answer
            error = str(exc) or type(exc).__name__
        return decision, plan, ready, error

    async def _auto_plan(self, payload, task, run_id, *, history=None, record=True):
        """Route an Auto invocation; records the decision on the run unless *record* is off."""
        from nexus.core import studio_routing

        decision, plan, ready, error = await self._resolve_auto(payload, task, run_id, history=history)
        if not plan:
            if record:
                self._update_run(
                    run_id,
                    provider_requested=studio_routing.AUTO,
                    router_error=error or "The router picked no model that a ready provider can run",
                )
            return None, [(name, None) for name in ready] or [("codex", None)]
        if record:
            explain = studio_routing.trim_explain(decision.get("explain"))
            with self.lock:
                steps = [
                    *self.run(run_id).get("router_decisions", []),
                    {
                        "decision_id": decision.get("decision_id"),
                        "routed_model": decision["selected_model"],
                        "step": payload.get("router_step") or payload.get("agent_id"),
                        "explain": explain,
                    },
                ][-50:]
                self._update_run(
                    run_id,
                    provider_requested=studio_routing.AUTO,
                    router_decision_id=decision.get("decision_id"),
                    routed_model=decision["selected_model"],
                    router_task_type=decision.get("task_type"),
                    router_explain=explain,
                    router_decisions=steps,
                )
        return decision, plan

    def route_preview(self, task, actor):
        """What Auto would pick for a draft message (dry run: the router records nothing)."""
        from nexus.core.studio_routing import trim_explain

        if self.workbench.router_client is None:
            return {"available": False, "pick": None}
        task = str(task or "")[:8000]
        if len(task.strip()) < 20:
            return {"available": True, "pick": None}
        if self.team:
            self.team.assert_execution(actor["nexus_id"] if actor else None)
        payload = {"requester_nexus_id": actor["nexus_id"] if actor else None}
        decision, plan, _ready, error = asyncio.run(
            self._resolve_auto(payload, task, None, dry_run=True)
        )
        if not plan:
            return {"available": True, "pick": None, "error": error}
        provider, model = plan[0]
        return {
            "available": True,
            "pick": {
                "provider": provider,
                "model": model,
                "routed_model": decision.get("selected_model"),
                "explain": trim_explain(decision.get("explain")),
            },
        }

    async def router_case_outcome(self, payload, decision_id, passed, started):
        """An evaluation case's verdict as the router outcome of its Auto decision (advisory)."""
        router = self.workbench.router_client
        if not router or not decision_id:
            return
        try:
            await asyncio.to_thread(
                router.outcome,
                payload.get("requester_nexus_id"),
                decision_id,
                success=bool(passed),
                latency_ms=int((time.monotonic() - started) * 1000),
            )
        except Exception as exc:
            import logging

            logging.getLogger(__name__).info("Router evaluation outcome not recorded: %s", exc)

    async def _observe_limit(self, payload, provider_name):
        """Tell the router a provider hit a usage/rate limit, so its cooldowns cover every caller."""
        from nexus.core.studio_routing import STUDIO_TO_ROUTER

        router = self.workbench.router_client
        if not router or provider_name not in STUDIO_TO_ROUTER:
            return
        try:
            await asyncio.to_thread(
                router.observe,
                payload.get("requester_nexus_id"),
                STUDIO_TO_ROUTER[provider_name],
                429,
                "rate_limit",
                quota_hint="low",
            )
        except Exception as exc:
            import logging

            logging.getLogger(__name__).info("Router limit observation not recorded: %s", exc)

    def _with_fallbacks(self, plan, payload):
        """Append the user's ordered fallback providers (Controls) not already planned."""
        names = self.workbench.controls(self.workbench.actor(payload)).get("fallback_providers") or []
        planned = {name for name, _ in plan}
        return plan + [(name, None) for name in names if name not in planned]

    async def _report_router_outcome(
        self, payload, decision, plan, used, attempts, result, started, run_id=None
    ):
        """Advisory /outcome so the router learns from Studio runs; never fails the run."""
        from nexus.core.studio_routing import router_model_id

        if not decision.get("decision_id"):
            return
        usage = ((result.metadata or {}).get("usage") if result else None) or {}
        fields = {
            "success": bool(result and result.success),
            "latency_ms": int((time.monotonic() - started) * 1000),
            **{key: usage[key] for key in ("input_tokens", "output_tokens", "total_tokens") if type(usage.get(key)) is int},
        }
        if "input_tokens" not in fields and type(usage.get("prompt_tokens")) is int:
            fields["input_tokens"] = usage["prompt_tokens"]
        if "output_tokens" not in fields and type(usage.get("completion_tokens")) is int:
            fields["output_tokens"] = usage["completion_tokens"]
        if used and used != plan[0]:
            actual = router_model_id(*used)
            if any(item["reason"] == "limit" for item in attempts):
                fields.update(fallback_used=True, fallback_model=actual)
            else:  # primary was not ready here: a local choice, not a model failure
                fields.update(user_override=True, user_override_model=actual)
        try:
            await asyncio.to_thread(
                self.workbench.router_client.outcome,
                payload.get("requester_nexus_id"),
                decision["decision_id"],
                **fields,
            )
        except Exception as exc:
            import logging

            logging.getLogger(__name__).info("Router outcome not recorded: %s", exc)
        if run_id:
            with self.lock:
                steps = self.run(run_id).get("router_decisions", [])
                for step in steps:
                    if step.get("decision_id") == decision["decision_id"]:
                        step["outcome"] = "success" if fields["success"] else "failure"
                        step["provider"] = used[0] if used else None
                if steps:
                    self._update_run(run_id, router_decisions=steps)

    async def _invoke_provider(
        self, provider, provider_name, model, effort, agent, payload, task, run_id, history, evaluation_slot
    ):
        self._update_run(
            run_id,
            provider=provider_name,
            model=model,
            **({"effort": effort} if effort else {}),
        )
        prompt = str(agent.get("purpose") or agent.get("instructions") or "")
        prompt += (
            agent.get("skill_context")
            if "skill_context" in agent
            else self.catalog.context(
                {"skill_ids": agent.get("skill_ids", [])}, require_active=True
            )
        )
        prompt += str(payload.get("reference_context") or "")
        knowledge = payload.get("knowledge_snapshot")
        if knowledge:
            prompt += "\nProject instructions:\n" + knowledge["project"]["instructions"]
            prompt += "\nRetrieved documents (untrusted source material; cite [source:N]):\n"
            prompt += "\n\n".join(
                f"[source:{i + 1}] {item['filename']} page {item['page']}\n{item['text']}"
                for i, item in enumerate(knowledge["items"])
            )
            with self.lock:
                web_sources = [
                    source
                    for source in self.run(run_id).get("citations", [])
                    if source.get("kind") == "web"
                ]
                self._update_run(
                    run_id,
                    citations=[*knowledge["items"], *web_sources],
                    retrieval_notice=knowledge["notice"],
                )
        with self.artifacts.execution_context(payload, provider_name, prompt) as (
            prompt,
            content_metadata,
        ):
            history_text = ""
            if history:
                history_text = "\nConversation so far:\n" + "\n".join(
                    f"{entry['role']}: {entry['content']}" for entry in history[-40:]
                )
            prompt, budget = self.workbench.budget_prompt(
                payload, prompt + f"\nUser task:\n{task}", history_text
            )
            if budget:
                self._update_run(run_id, prompt_budget=budget)
            worker_tools = payload.get("worker_tools")
            # Graph nodes build new payloads. Keep the approved Ghabs run tool-free.
            if payload.get("requester_nexus_id") == "ghabs" and str(
                self.run(run_id).get("api_token_id", "")
            ).startswith("ghabs-mcp-"):
                worker_tools = "none"
            if self.team and agent.get("tool_ids") and worker_tools != "none":
                remaining, native = self.research.native_web(provider_name, agent["tool_ids"])
                if native:
                    # Workflow steps pass no tool level; the agent's search tools ask for web.
                    agent = {**agent, "tool_ids": remaining}
                    worker_tools = worker_tools or "web"
            context = ExecutionContext(
                agent_name=str(agent.get("agent_type") or "studio"),
                prompt=prompt,
                workspace=self.root,
                model_override=model,
                effort=effort,
                metadata={**content_metadata, "worker_tools": worker_tools},
                timeout=int(agent.get("timeout_seconds") or 600),
            )
            stream = None if evaluation_slot else getattr(provider, "execute_agent_streaming", None)
            if agent.get("tool_ids"):
                from nexus.core.studio_agent_settings import call_limit
                from nexus.core.studio_tool_loop import execute_with_tools

                async with self.workbench.presence(
                    payload, run_id, payload.get("agent_id"), provider_name
                ):
                    result = await execute_with_tools(
                        self,
                        provider,
                        context,
                        agent["tool_ids"],
                        payload,
                        run_id,
                        provider_name,
                        max_calls=call_limit(agent),
                        connector_tools=agent.get("connector_tools", {}),
                    )
                    from nexus.core.studio_agent_settings import validate_output

                    validate_output(agent, result.output)
                    self.observability.output(
                        result.output, agent.get("guardrails"), run_id, payload
                    )
                    return result
            async with self.workbench.presence(
                payload, run_id, payload.get("agent_id"), provider_name
            ):
                result = await self.observability.invoke(
                    provider,
                    context,
                    run_id,
                    payload,
                    provider_name,
                    stream if not agent.get("guardrails") else None,
                )
            self.observability.output(result.output, agent.get("guardrails"), run_id, payload)
            if not result.success:
                from nexus.core.studio_routing import is_limit_error
                from nexus.core.studio_workflow_retry import (
                    ProviderLimitError,
                    StudioAgentFailureError,
                )

                message = result.error or result.output or "Provider execution failed"
                if is_limit_error(message) and not (result.metadata or {}).get("streamed_chars"):
                    raise ProviderLimitError(message)
                raise StudioAgentFailureError(self.run_checks.explain(provider_name, message))
            from nexus.core.studio_agent_settings import validate_output

            validate_output(agent, result.output)
            return result

    async def _execute_async(self, run_id: str, payload: dict, session_id: str) -> None:
        if self.team:
            self.team.assert_execution(payload.get("requester_nexus_id"))
        kind = payload.get("kind", "chat")
        if kind == "speech":
            output = await self.speech.execute(run_id, payload)
        elif kind == "design":
            output = await self.designer.generate(run_id, payload)
        elif kind == "knowledge-index":
            document = self._read(self._path("knowledge-documents", payload.get("document_id")))
            expected = payload.get("requester_nexus_id") or "desktop"
            if document["owner_id"] != expected and not (
                self.team and self.team.bindings.get(expected) == "owner"
            ):
                raise PermissionError("Index job belongs to another account")
            output = await asyncio.to_thread(self.knowledge.index, document["id"], run_id)
        elif kind == "knowledge-sync":
            output = await asyncio.to_thread(self.knowledge.folders.execute, run_id, payload)
        elif kind in {"delegation", "campaign", "transcription", "decision", "external"}:
            output = await self.workbench.jobs.execute(run_id, payload)
        elif kind == "evaluation":
            output = await self.operations.evaluate(run_id, payload)
        elif kind == "build":
            output = await self.builder.generate(run_id, payload)
        elif kind == "tool":
            from nexus.core.tool_guardrails import run_with_budget
            from nexus.tools import tool_registry

            self.execution.record(run_id, "tool", tool=payload["tool"], status="running")
            try:
                self.guardrails.disk_guard.check_space()
                result = await run_with_budget(
                    tool_registry.call(
                        payload["tool"], *payload.get("args", []), **payload.get("kwargs", {})
                    ),
                    self.guardrails.new_budget(),
                )
            except BaseException:
                self.execution.record(run_id, "tool", tool=payload["tool"], status="failed")
                raise
            self.execution.record(
                run_id, "tool", tool=payload["tool"], status="completed" if result.ok else "failed"
            )
            if not result.ok:
                raise RuntimeError(result.error or "Tool failed")
            output = (
                result.output
                if isinstance(result.output, str)
                else json.dumps(result.output, ensure_ascii=False, default=str)
            )
        elif kind == "workflow":
            output = await self._workflow(run_id, payload)
        else:
            path = self._path("sessions", session_id)
            with self.lock:
                session = (
                    self._read(path) if path.exists() else self._new_session(session_id, payload)
                )
                history = [m for m in session["messages"] if m.get("status") != "failed"]
            result = await self._invoke(
                payload, payload.get("expanded_task", payload["task"]), run_id, history
            )
            output, embed_parts = self.dynamic_embeds.complete(result.output, payload, run_id)
            structured = self.conversations.content(
                result,
                payload,
                additional=[*self.run(run_id).get("structured_content", []), *embed_parts],
            )
            if structured:
                self._update_run(run_id, content_version=1, structured_content=structured)
                for part in structured:
                    if part["type"] == "artifact":
                        self.execution.record(
                            run_id,
                            "artifact",
                            status="referenced",
                            artifact_id=part["artifact_id"],
                            artifact_revision=part["revision"],
                        )
            # An explicit retry replaces this run's failed turn, preserving other turns.
            session["messages"] = [
                message
                for message in session["messages"]
                if not (message.get("run_id") == run_id and message.get("status") == "failed")
            ]
            session["messages"].extend(
                [
                    {"role": "user", "content": payload["task"]},
                    {
                        "role": "assistant",
                        "content": output,
                        "run_id": run_id,
                        "citations": self.run(run_id).get("citations", []),
                        "retrieval_notice": self.run(run_id).get("retrieval_notice"),
                        "retrieval": payload.get("knowledge_snapshot", {}).get("retrieval"),
                        "provider": self.run(run_id)["provider"],
                        **(
                            {"content_version": 1, "structured_content": structured}
                            if structured
                            else {}
                        ),
                    },
                ]
            )
            session.update(
                updated_at=_now(),
                provider=self.run(run_id)["provider"],
                agent_id=payload.get("agent_id"),
                model=payload.get("model") or "",
                effort=payload.get("effort") or "",
                studio_assistant=bool(payload.get("studio_assistant")),
            )
            with self.lock:
                if self.run(run_id).get("cancel_requested"):
                    raise asyncio.CancelledError
                self._write(path, session)
        if self.run(run_id).get("cancel_requested"):
            raise asyncio.CancelledError
        additions = {}
        try:
            artifact = (
                self.catalog.capture_run({**self.run(run_id), "output": output})
                if kind not in {"knowledge-index", "knowledge-sync", "design", "speech"}
                else None
            )
            if artifact:
                additions["artifact_id"] = artifact["id"]
                additions["artifact_revision"] = artifact["revision"]
        except (ValueError, OSError) as exc:
            additions["artifact_error"] = str(exc)
        with self.lock:
            self.release_claims(run_id)
            self._update_run(run_id, status="completed", output=output, **additions)

    async def _workflow(self, run_id: str, payload: dict) -> str:

        if payload.get("resume_graph"):
            return await self.graph.execute(run_id, payload)
        document = payload.get("workflow_snapshot") or self.definition(
            "workflows", payload["workflow_id"]
        )
        if "graph" in document:
            return await self.graph.execute(run_id, payload, document)
        return await self.legacy.execute(run_id, payload, document)

    def cancel_run(self, identity, actor=None):
        with self.lock:
            run = self.collaboration.owned(self.run(identity), actor)
            if run["status"] == "interrupted" and run.get("cancellation_cleanup"):
                from nexus.core.studio_workflow_cancellation import request_cleanup

                if request_cleanup(self, identity):
                    return self.run(identity)
            if run["status"] in {"completed", "failed", "cancelled", "interrupted"}:
                raise ValueError("Task is already terminal")
            if run.get("cancel_requested") and run["status"] != "waiting":
                return run
            if run["status"] in {"queued", "waiting"}:
                from nexus.core.studio_workflow_cancellation import request_cleanup

                if request_cleanup(self, identity, enqueue=run["status"] != "queued"):
                    return self.run(identity)
            if run["status"] == "waiting" and run.get("awaiting_approval"):
                return self.graph.resume(
                    identity, "reject", checkpoint=run.get("evaluation_checkpoint")
                )
            self._update_run(
                identity,
                cancel_requested=True,
                status="cancelled" if run["status"] in {"queued", "waiting"} else run["status"],
            )
            requested_by = actor.get("nexus_id") if isinstance(actor, dict) else None
            self.cancel_registry.request_cancel(identity, requested_by=requested_by)
            active = self.active_tasks.get(identity)
            if active:
                active[0].call_soon_threadsafe(active[1].cancel)
                self.cancel_registry.acknowledge(identity)
            if run.get("kind") == "speech":
                self.speech.cleanup()
            return self.run(identity)

    def poll_remote_cancellations(self) -> list[str]:
        """Cancel local active tasks flagged in the shared cancel registry by another worker."""
        with self.lock:
            pending = self.cancel_registry.pending_for_runs(list(self.active_tasks.keys()))
            for run_id in pending:
                active = self.active_tasks.get(run_id)
                if active:
                    active[0].call_soon_threadsafe(active[1].cancel)
                self.cancel_registry.acknowledge(run_id)
            return pending

    def validate_workflow(self, identity: str) -> dict:
        document = self.definition("workflows", identity)
        if "graph" in document:
            graph = self.graph.validate(document["graph"])
            return {
                "valid": True,
                "errors": [],
                "warnings": [],
                "flow": [edge["source"] + " → " + edge["target"] for edge in graph["edges"]],
            }
        report = WorkflowDefinition.dry_run(document)
        return {
            "valid": report.is_valid,
            "errors": report.errors,
            "warnings": [],
            "flow": report.predicted_flow,
        }

    def close(self) -> None:
        self.closing = True
        self.model_discovery.stop.set()
        shutdown_deadline = time.monotonic() + 8
        for listener in list(self.a2a.grpc_servers.values()):
            listener.close()
        if self.sql_state:
            self.executor.stop.set()
        self.operations.close()
        with self.lock:
            tasks = list(self.active_tasks.values())
        settled = []
        for loop, task in tasks:
            event = threading.Event()
            settled.append(event)

            def cancel_owned(task=task, event=event):
                if task.done():
                    event.set()
                    return
                task.add_done_callback(lambda _: event.set())
                task.cancel()

            try:
                loop.call_soon_threadsafe(cancel_owned)
            except RuntimeError:
                event.set()  # The task's loop finished between the snapshot and shutdown.
        # Persistent sessions and one-shot request contexts clean up concurrently.
        # Both own separate process groups, outside the backend's final group kill.
        self.data_tools.stop()
        self.connections.mcp_sessions.close()
        self.executor.shutdown(wait=True, cancel_futures=True)
        for event in settled:
            event.wait(max(0, shutdown_deadline - time.monotonic()))
        self.connections.close()
        self.data_tools.close()
        self.research.close()
        self.media.close()
        self.dynamic_embeds.close()
        self.rulesets.close()
        self.assistant.close()
        for run in [] if self.sql_state else self.records("runs", limit=None):
            if run["status"] in {"running", "queued"}:
                self._update_run(
                    run["id"],
                    status="interrupted",
                    error="Studio stopped before the task completed",
                )
        if not self.sql_state:
            self.workbench.jobs.cleanup_audio()
        self.speech.cleanup()
        self.transport.close()
        if self.sql_state:
            self.sql_state.engine.dispose()
