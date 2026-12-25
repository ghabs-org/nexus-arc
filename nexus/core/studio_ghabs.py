"""Opt-in team MCP profile. No delegation, generic catalog writes or approval tools."""

import hashlib
import hmac
import json
import os
import re
import uuid
from datetime import UTC, datetime

from nexus.core.studio_a2a_server import A2AError
from nexus.core.studio_execution import _label
from nexus.core.studio_ghabs_reviews import approved
from nexus.core.studio_openapi import _validate
from nexus.core.studio_resource_lifecycle import component_key, dependencies
from nexus.core.studio_schedules import StudioSchedules
from nexus.core.studio_team import ROLES

PREFIX = "NEXUS_STUDIO_GHABS_"
TOKEN_ID = "ghabs-mcp"
TEXT = {"type": "string", "minLength": 1}
ID = {**TEXT, "pattern": "^ghabs-[a-z0-9-]+$"}
KIND = {"enum": ["agents", "workflows"]}
BOOL = {"type": "boolean"}
REV = {"type": "integer", "minimum": 1}


def schema(fields, required=None):
    return {
        "type": "object",
        "properties": fields,
        "required": list(fields) if required is None else required,
        "additionalProperties": False,
    }


STEP = schema(
    {"id": TEXT, "agent_type": ID, "prompt": TEXT, "require_human_approval": BOOL},
    ["id", "agent_type"],
)
TARGET = {"kind": KIND, "id": ID}
# Reading covers the whole project. Everything else stays with this profile's own IDs.
READ_TARGET = {"kind": KIND, "id": {**TEXT, "pattern": "^[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}$"}}
BODY = {
    **TARGET,
    "name": TEXT,
    "description": {"type": "string"},
    "provider": TEXT,
    "model": TEXT,
    "instructions": TEXT,
    "steps": {"type": "array", "items": STEP, "minItems": 1, "maxItems": 32},
}
RUN = {"run_id": TEXT}
SCHEDULE = {"id": ID, "revision": REV}
# Scope, description, closed input schema.
TOOLS = {
    "studio_status": (
        "read",
        "List all agents and workflows of this project, and your own recent jobs and schedules. "
        "You can change only IDs that start with ghabs-. One without a revision cannot be read.",
        schema({}),
    ),
    "inspect": (
        "read",
        "Read any agent or workflow of this project. Credentials show as [redacted].",
        schema(READ_TARGET),
    ),
    "versions": (
        "read",
        "Read the saved versions of any agent or workflow of this project.",
        schema(READ_TARGET),
    ),
    "validate": (
        "read",
        "Check any saved agent or workflow of this project. Nothing runs.",
        schema(READ_TARGET),
    ),
    "create": (
        "write",
        "Create an agent with instructions or ordered workflow steps. agent_type is the agent ID. Use {result} for the previous output.",
        schema(BODY, ["kind", "id", "name"]),
    ),
    "edit": (
        "write",
        "Replace a definition at an exact revision.",
        schema({**BODY, "revision": TEXT}, ["kind", "id", "name", "revision"]),
    ),
    "activate": (
        "write",
        "Restore a reviewed immutable version.",
        schema({**TARGET, "version": TEXT, "revision": TEXT}),
    ),
    "delete": (
        "destroy",
        "Delete a reviewed definition at an exact revision.",
        schema({**TARGET, "revision": TEXT}),
    ),
    "launch": (
        "execute",
        "Submit once. Reuse the same 16–80 character idempotency_key for network retries.",
        schema(
            {
                **TARGET,
                "task": TEXT,
                "idempotency_key": {**TEXT, "pattern": "^[a-zA-Z0-9_-]{16,80}$"},
            }
        ),
    ),
    "get_run": ("read", "Read status, output and failure of your own job.", schema(RUN)),
    "pause": ("execute", "Request a pause before the next YAML step.", schema(RUN)),
    "continue_run": ("execute", "Continue an operator pause only.", schema(RUN)),
    "cancel": ("execute", "Request cancellation of a private job.", schema(RUN)),
    "checkpoint": (
        "execute",
        "Capture a failed or interrupted YAML workflow for retry.",
        schema(RUN),
    ),
    "resume": (
        "execute",
        "Retry unfinished work from a reviewed checkpoint. Human gates stay in Studio.",
        schema({**RUN, "digest": TEXT}),
    ),
    "schedule": (
        "execute",
        "Create a disabled schedule. Use ISO run_at and interval_seconds (0 for once).",
        schema(
            {
                "id": ID,
                "name": TEXT,
                "target_kind": {"enum": ["agent", "workflow"]},
                "target_id": ID,
                "task": TEXT,
                "run_at": TEXT,
                "interval_seconds": {"type": "integer", "minimum": 0},
            }
        ),
    ),
    "set_schedule": (
        "execute",
        "Pause or resume a schedule.",
        schema({**SCHEDULE, "enabled": BOOL}),
    ),
    "archive_schedule": ("destroy", "Archive an owned schedule.", schema(SCHEDULE)),
}


def token_id(project):
    return TOKEN_ID + "-" + hashlib.sha256(project.encode()).hexdigest()[:32]


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def schedule_revision(studio, data):
    normalized = studio.catalog.validate("schedules", {**data, "enabled": True})
    return fingerprint(normalized)


def authenticate(team, token, actor):
    if not token.startswith("ghabs_") or not os.getenv(PREFIX + "TOKEN_SHA256"):
        return None
    digest = hashlib.sha256(token.encode()).hexdigest()
    if (
        actor
        or not team
        or len(token) < 38
        or not hmac.compare_digest(digest, os.getenv(PREFIX + "TOKEN_SHA256", ""))
        or team.project_key != os.getenv(PREFIX + "PROJECT")
    ):
        raise PermissionError
    try:
        if not team.manager.has_project_access("ghabs", team.project_key):
            raise PermissionError
    except Exception:
        raise PermissionError from None
    role = team.bindings.get("ghabs")
    if role not in ROLES or role == "owner":
        raise PermissionError
    return {
        "nexus_id": "ghabs",
        "role": role,
        "token_id": token_id(team.project_key),
        "session_id": TOKEN_ID,
        "ghabs_profile": True,
    }


# Known key formats. "sk-" also occurs inside words, as in ghabs-desk-review-assistant:
# after a letter or digit it only counts when a long part with a digit in it follows.
API_KEY = re.compile(
    r"(?:ghabs_|nxs_)[\w-]{12,}|(?<![A-Za-z0-9])sk-[\w-]{12,}"
    r"|sk-(?=[\w-]{0,200}(?=[A-Za-z]{0,200}[0-9])[A-Za-z0-9]{12})[\w-]{12,}"
)
OWN_ID = re.compile(r"(?:(?:agents|workflows|schedules)[/:])?" + ID["pattern"].strip("^$"))
HIDDEN = "[redacted]"
CREDENTIAL = re.compile(
    "secret|passw|passphrase|token|authorization|credential|cookie|bearer"
    "|(?:api|access|private)[_-]?key",
    re.I,
)
# Any value in here can be a credential, whatever its name.
SETTINGS = re.compile("env|env_?vars|environment|headers", re.I)


def clean(value):
    """Hide credentials. IDs of this profile are names, whatever words they contain."""
    if isinstance(value, dict):
        # A list of settings names the credential beside its value.
        named = any(
            isinstance(value.get(field), str) and CREDENTIAL.search(value[field])
            for field in ("name", "key", "header")
        )
        result = {}
        for key, item in value.items():
            key = str(key)
            hide = (
                (CREDENTIAL.search(key) and not OWN_ID.fullmatch(key))
                or (SETTINGS.fullmatch(key) and isinstance(item, (dict, list)))
                or (named and key == "value")
            )
            result[API_KEY.sub(HIDDEN, key)] = HIDDEN if hide else clean(item)
        return result
    if isinstance(value, list):
        return [clean(item) for item in value]
    if isinstance(value, str):
        if OWN_ID.fullmatch(value):
            return value
        return _label(API_KEY.sub(HIDDEN, value), 32000)
    return value


def review_key(project, name, args, revisions):
    return hashlib.sha256(
        json.dumps([project, name, args, revisions], sort_keys=True).encode()
    ).hexdigest()


class Management:
    def __init__(self, studio, actor):
        self.studio, self.actor = studio, actor
        self.project = studio.team.project_key
        scopes = os.getenv(PREFIX + "SCOPES", "read").split()
        minimum = {
            "read": "viewer",
            "write": "builder",
            "destroy": "builder",
            "execute": "operator",
        }
        self.tools = {
            name: {"name": name, "description": description, "inputSchema": spec}
            for name, (scope, description, spec) in TOOLS.items()
            if scope in scopes and ROLES[actor["role"]] >= ROLES[minimum[scope]]
        }

    def dispatch(self, method, params):
        if method == "tools/list":
            return {"tools": list(self.tools.values())}
        if method != "tools/call":
            raise A2AError(-32601, "Method not supported")
        name = params.get("name")
        args = params.get("arguments", {})
        if not isinstance(name, str) or name not in self.tools:
            raise A2AError(-32602, "Tool not available")
        try:
            _validate({}, self.tools[name]["inputSchema"], args)
            with self.studio.lock:
                result = clean(self.call(name, args))
            return {
                "isError": False,
                "structuredContent": result,
                "content": [{"type": "text", "text": json.dumps(result)}],
            }
        except Exception:
            # Provider and schema errors can contain arbitrary input or credentials.
            return {
                "isError": True,
                "content": [
                    {
                        "type": "text",
                        "text": "Request refused. Check scope, inputs, ownership, revision and job state.",
                    }
                ],
            }

    def readable(self, kind):
        """All definitions of the project. Studio has no private ones: every member sees them.

        One that cannot be parsed, or that links to another file, is listed by ID only.
        """
        folder = self.studio.root / kind
        return [
            item
            if "document" in item and not (folder / f"{item['id']}.yaml").is_symlink()
            else {"id": item["id"]}
            for item in self.studio.definitions(kind)
        ]

    def read(self, name, kind, identity):
        s = self.studio
        item = next(i for i in self.readable(kind) if i["id"] == identity and "document" in i)
        if name == "inspect":
            return {k: item[k] for k in ("id", "revision", "document")}
        if name == "versions":
            return s.versions.list(kind, identity)
        if re.fullmatch(ID["pattern"], identity):
            self.target(kind, identity)
        try:
            if kind == "workflows":
                return s.validate_workflow(identity)
            doc = item["document"]
            s._definition_document(
                kind,
                {
                    **doc["spec"],
                    "name": doc["metadata"]["name"],
                    "id": identity,
                    "instructions": doc["spec"].get("purpose", ""),
                },
            )
            return {"valid": True}
        except (ValueError, KeyError, TypeError, AttributeError, FileNotFoundError):
            # The message can quote the definition.
            return {"valid": False, "errors": ["Not valid. Open it in Studio for the reason."]}

    def target(self, kind, identity, *, allow_broken=False):
        if not re.fullmatch(ID["pattern"], identity):
            raise PermissionError
        item = next(i for i in self.studio.definitions(kind) if i["id"] == identity)
        doc = item["document"]
        revisions = {kind + "/" + identity: item["revision"]}
        self.check_document(kind, identity, doc, revisions, allow_broken=allow_broken)
        return item, revisions

    def check_document(self, kind, identity, doc, revisions, *, allow_broken=False):
        if kind == "agents":
            spec = doc["spec"]
            if spec["agent_type"] != identity or set(spec) - {
                "agent_type",
                "purpose",
                "provider",
                "model",
                "max_retries",
                "timeout_seconds",
                "agent_card",
            }:
                raise PermissionError
            if (
                sum(
                    i.get("document", {}).get("spec", {}).get("agent_type") == identity
                    for i in self.studio.definitions(kind)
                )
                != 1
            ):
                raise PermissionError
        else:
            if "graph" in doc or not doc["steps"]:
                raise PermissionError
            for step in doc["steps"]:
                if set(step) - {"id", "agent_type", "prompt_template", "require_human_approval"}:
                    raise PermissionError
                if not re.fullmatch(ID["pattern"], step["agent_type"]):
                    raise PermissionError
                if not allow_broken:
                    revisions.update(self.target("agents", step["agent_type"])[1])

    def assert_unreferenced(self, kind, identity):
        key = component_key(kind, identity)
        for workflow in self.studio.definitions("workflows"):
            if key in dependencies("workflows", workflow["document"]):
                raise PermissionError
        for collection in ("schedules", "entrypoints", "evaluations"):
            if any(
                key in dependencies(collection, record)
                for record in self.studio.catalog.list(collection)
            ):
                raise PermissionError

    def pause_context(self, run):
        """Hash complete frozen records. Only return bounded decision context."""
        s = self.studio
        state = s._read(s._path("yaml-runs", run["id"]))
        if state["id"] != run["id"] or state["payload"]["requester_nexus_id"] != "ghabs":
            raise PermissionError
        collection = "yaml-runtime" if s.sql_state else "workflow-runtime/workflows"
        runtime = s._read(s._path(collection, state["runtime_id"]))
        payload = state["payload"]
        workflow = payload["workflow_snapshot"]
        agents = {step["agent_type"] for step in workflow["steps"]}
        if not all(re.fullmatch(ID["pattern"], agent) for agent in agents):
            raise PermissionError
        return {
            "workflow_digest": fingerprint(workflow),
            "agent_digests": {
                agent: fingerprint(payload["agent_snapshots"][agent]) for agent in sorted(agents)
            },
            "task_digest": fingerprint(payload["task"]),
            "workflow_id": state["workflow_id"],
            "current_step": state["current_step"],
            "status": run["status"],
            "generation": run.get("pause_generation", 0),
            "frozen_digest": fingerprint([state, runtime]),
        }

    def review_context(self, run):
        """Readable, redacted view of the frozen request. The digests cover the full records."""
        payload = self.studio._read(self.studio._path("yaml-runs", run["id"]))["payload"]
        return {
            "task": _label(payload["task"], 2000),
            "steps": [
                {
                    "id": step["id"],
                    "agent_type": step["agent_type"],
                    "prompt": _label(step.get("prompt_template", ""), 500),
                    "require_human_approval": bool(step.get("require_human_approval")),
                }
                for step in payload["workflow_snapshot"]["steps"]
            ],
        }

    def owned(self, run):
        return run.get("requester_nexus_id") == "ghabs" and run.get("api_token_id") == token_id(
            self.project
        )

    @staticmethod
    def summary(run):
        return {
            k: run[k]
            for k in (
                "id",
                "status",
                "output",
                "error",
                "created_at",
                "updated_at",
                "cancel_requested",
                "operator_paused",
                "pause_requested",
                "step",
            )
            if k in run
        }

    def call(self, name, args):
        s = self.studio
        kind, identity = args.get("kind"), args.get("id")
        revisions = {}
        if name == "studio_status":
            return {
                **{
                    k: [{"id": i["id"], "revision": i.get("revision")} for i in self.readable(k)]
                    for k in ("agents", "workflows")
                },
                "runs": [self.summary(r) for r in s.records("runs", limit=100, keep=self.owned)],
                "schedules": [
                    i
                    for i in s.catalog.list("schedules")
                    if i.get("owner_id") == "ghabs" and i["id"].startswith("ghabs-")
                ],
            }
        if "run_id" in args:
            run = s.run(args["run_id"])
            if not self.owned(run):
                raise PermissionError
            if name == "continue_run" and not run.get("operator_paused"):
                raise PermissionError
            if name in {"pause", "continue_run"}:
                if name == "pause" and (run.get("pause_requested") or run["status"] != "running"):
                    raise PermissionError
                revisions["pause"] = self.pause_context(run)
            if name == "get_run":
                return self.summary(run)
            if name in {"checkpoint", "resume"} and run["status"] not in {"failed", "interrupted"}:
                raise PermissionError
            if name == "resume":
                # The checkpoint digest is the same when a retry fails at the same step.
                revisions["run_state"] = self.pause_context(run)
        if name in {"inspect", "versions", "validate"}:
            return self.read(name, kind, identity)
        if kind and name != "create":
            item, revisions = self.target(
                kind,
                identity,
                allow_broken=name in {"edit", "delete", "activate"},
            )
            if name == "delete":
                self.assert_unreferenced(kind, identity)
            if name in {"edit", "delete", "activate"} and args["revision"] != item["revision"]:
                raise PermissionError
        if name == "activate":
            version = next(
                v for v in s.versions.list(kind, identity)["items"] if v["id"] == args["version"]
            )
            self.check_document(kind, identity, version["document"], revisions)
        if name in {"resume", "continue_run"}:
            revisions.update(self.target("workflows", run["workflow_definition_id"])[1])
        if name in {"create", "edit"}:
            if kind == "agents":
                if name == "create" and any(
                    i.get("document", {}).get("spec", {}).get("agent_type") == identity
                    for i in s.definitions(kind)
                ):
                    raise ValueError
                if "steps" in args or not args.get("instructions"):
                    raise ValueError
            else:
                if set(args) & {"provider", "model", "instructions"}:
                    raise ValueError
                if len({step["id"] for step in args["steps"]}) != len(args["steps"]):
                    raise ValueError
                for step in args["steps"]:
                    revisions.update(self.target("agents", step["agent_type"])[1])
            s._definition_document(kind, args)
        if name in {"set_schedule", "archive_schedule"}:
            schedule = s.catalog.get("schedules", identity)
            if schedule.get("owner_id") != "ghabs" or args["revision"] != schedule["revision"]:
                raise PermissionError
            revisions["schedule"] = schedule["revision"]
            revisions["content_digest"] = (
                schedule_revision(s, schedule["data"])
                if args.get("enabled")
                else fingerprint(schedule["data"])
            )
        if name == "schedule" or (name == "set_schedule" and args["enabled"]):
            data = args if name == "schedule" else schedule["data"]
            revisions.update(self.target(data["target_kind"] + "s", data["target_id"])[1])
        if name == "schedule":
            revisions["content_digest"] = schedule_revision(
                s, {k: v for k, v in args.items() if k not in {"id", "name"}}
            )
        key = review_key(self.project, name, args, revisions)
        if not approved(key):
            pending = {"pending_review": key, "revisions": revisions, "executed": False}
            if name in {"set_schedule", "archive_schedule"}:
                pending["schedule"] = schedule["data"]
            if name in {"pause", "continue_run", "resume"}:
                pending["context"] = self.review_context(run)
            return pending
        path = s._path("ghabs-audit", uuid.uuid4().hex)
        audit = {
            "actor": "ghabs",
            **({"resource_id": identity, "collection": kind or "schedules"} if identity else {}),
            **({"run_id": run["id"]} if "run_id" in args else {}),
            "project": self.project,
            "action": name,
            "digest": key,
            "time": datetime.now(UTC).isoformat(),
            "status": "started",
        }
        s._write(path, audit)
        if s.sql_state:
            # A failure also rolls back the records above, but not the definition files.
            s.lock.on_transaction_end(
                committed=lambda: None,
                rolled_back=lambda: s._write(path, {**audit, "status": "failed"}),
            )
        try:
            if name == "set_schedule" and args["enabled"]:
                s._write(s._path("ghabs-schedules", identity), {"key": key, "args": args})
            result = self.mutate(name, args)
        except Exception:
            s._write(path, {**audit, "status": "failed"})
            raise
        if name == "launch":
            audit["run_id"] = result["id"]
        s._write(path, {**audit, "status": "completed"})
        return result

    def mutate(self, name, args):
        s = self.studio
        kind, identity = args.get("kind"), args.get("id")
        if name == "create":
            return s.save_definition(kind, args)
        if name == "edit":
            return s.update_definition(kind, identity, args)
        if name == "delete":
            return s.delete_definition(kind, identity)
        if name == "activate":
            saved = s.versions.activate(kind, identity, args, self.actor)
            return {
                "id": identity,
                "revision": saved["revision"],
                "active": saved["lifecycle"]["active"],
            }
        if name == "launch":
            payload = {
                "kind": "chat" if kind == "agents" else "workflow",
                kind[:-1] + "_id": identity,
                "task": args["task"],
                "idempotency_key": args["idempotency_key"],
                "requester_nexus_id": "ghabs",
                "_api_token": token_id(self.project),
            }
            if kind == "agents":
                payload["worker_tools"] = "none"
            return self.summary(s.start_run(payload))
        if name in {"pause", "continue_run"}:
            return self.summary(
                s.legacy.operator_control(args["run_id"], self.actor, pause=name == "pause")
            )
        if name == "cancel":
            return self.summary(s.cancel_run(args["run_id"], self.actor))
        if name == "checkpoint":
            snapshot = s.workbench.capture_checkpoint(args["run_id"], self.actor)
            return {"digest": snapshot["digest"]}
        if name == "resume":
            return self.summary(s.workbench.resume_checkpoint(args["run_id"], args, self.actor))
        if name == "schedule":
            data = {k: v for k, v in args.items() if k not in {"name", "id"}}
            return s.catalog.save(
                "schedules",
                {
                    "name": args["name"],
                    "id": identity,
                    "requester_nexus_id": "ghabs",
                    "data": {**data, "enabled": False},
                },
            )
        if name == "set_schedule":
            return StudioSchedules(s).enabled(identity, args)
        if name == "archive_schedule":
            return s.catalog.archive("schedules", identity, args)
        raise PermissionError


def scheduled_context(studio, item):
    """Recheck approval and dependency revisions before every recurring dispatch."""
    if not item["id"].startswith("ghabs-"):
        return {}
    path = studio._path("ghabs-schedules", item["id"])
    if not path.exists() and item.get("owner_id") != "ghabs":
        return {}
    try:
        if item.get("owner_id") != "ghabs":
            raise PermissionError
        team = studio.team
        if (
            not os.getenv(PREFIX + "TOKEN_SHA256")
            or team.project_key != os.getenv(PREFIX + "PROJECT")
            or team.bindings["ghabs"]
            not in {
                "operator",
                "builder",
            }
        ):
            raise PermissionError
        team.assert_execution("ghabs")
        profile = Management(studio, {"role": team.bindings["ghabs"]})
        if "set_schedule" not in profile.tools:
            raise PermissionError
        pin = studio._read(path)
        data = item["data"]
        revisions = profile.target(data["target_kind"] + "s", data["target_id"])[1]
        revisions["schedule"] = item["revision"] - 1
        revisions["content_digest"] = schedule_revision(studio, data)
        if pin["args"] != {"id": item["id"], "revision": item["revision"] - 1, "enabled": True}:
            raise PermissionError
        key = review_key(team.project_key, "set_schedule", pin["args"], revisions)
        if key != pin["key"] or not approved(key):
            raise PermissionError
        return {
            "_api_token": token_id(team.project_key),
            **({"worker_tools": "none"} if data["target_kind"] == "agent" else {}),
        }
    except Exception:
        raise PermissionError("Schedule requires renewed review") from None
