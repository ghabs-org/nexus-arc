"""Opt-in team MCP profile. No delegation, generic catalog writes or approval tools.

Reading, cancelling and pausing happen at once. Everything else becomes a request that
the workspace owner decides in Studio, see studio_ghabs_requests.
"""

import hashlib
import hmac
import json
import os
import re
import uuid
from datetime import UTC, datetime

from nexus.core.studio_a2a_server import A2AError
from nexus.core.studio_agent_settings import default_agent_card
from nexus.core.studio_execution import _label
from nexus.core.studio_openapi import _validate
from nexus.core.studio_redaction import redact
from nexus.core.studio_resource_lifecycle import component_key, dependencies
from nexus.core.studio_team import ROLES

PREFIX = "NEXUS_STUDIO_GHABS_"
TOKEN_ID = "ghabs-mcp"
TEXT = {"type": "string", "minLength": 1}
ID = {**TEXT, "pattern": "^ghabs-[a-z0-9-]+$"}
KIND = {"enum": ["agents", "workflows"]}
BOOL = {"type": "boolean"}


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
ASKS = " Only asks: the owner decides in Studio within an hour. See studio_status for the result."
# Scope, description, closed input schema.
TOOLS = {
    "studio_status": (
        "read",
        "List all agents and workflows of this project, and your own recent jobs and requests. "
        "You can change only IDs that start with ghabs-.",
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
        "Create an agent with instructions or ordered workflow steps. agent_type is the agent ID. Use {result} for the previous output."
        + ASKS,
        schema(BODY, ["kind", "id", "name"]),
    ),
    "edit": (
        "write",
        "Replace a definition at an exact revision." + ASKS,
        schema({**BODY, "revision": TEXT}, ["kind", "id", "name", "revision"]),
    ),
    "activate": (
        "write",
        "Restore a saved version." + ASKS,
        schema({**TARGET, "version": TEXT, "revision": TEXT}),
    ),
    "delete": (
        "destroy",
        "Delete a definition at an exact revision." + ASKS,
        schema({**TARGET, "revision": TEXT}),
    ),
    "launch": (
        "execute",
        "Run once. Reuse the same 16–80 character idempotency_key to repeat a question; use a new one to ask again."
        + ASKS,
        schema(
            {
                **TARGET,
                "task": TEXT,
                "idempotency_key": {**TEXT, "pattern": "^[a-zA-Z0-9_-]{16,80}$"},
            }
        ),
    ),
    "get_run": ("read", "Read status, output and failure of your own job.", schema(RUN)),
    "pause": (
        "execute",
        "Pause your own workflow run before its next step. Happens at once.",
        schema(RUN),
    ),
    "continue_run": ("execute", "Continue your own run after your pause." + ASKS, schema(RUN)),
    "cancel": ("execute", "Cancel your own job. Happens at once.", schema(RUN)),
    "resume": (
        "execute",
        "Retry the unfinished steps of your own failed workflow run." + ASKS,
        schema(RUN),
    ),
}


def token_id(project):
    return TOKEN_ID + "-" + hashlib.sha256(project.encode()).hexdigest()[:32]


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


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
# Parts before a required mark have a maximum length, so long texts stay quick.
API_KEY = re.compile(
    r"""(?x)
    (?:ghabs_|nxs_)[\w-]{12,} | (?<![A-Za-z0-9])sk-[\w-]{12,}
    | sk-(?=[\w-]{0,200}(?=[A-Za-z]{0,200}[0-9])[A-Za-z0-9]{12})[\w-]{12,}
    | gh[oprsu]_[A-Za-z0-9]{20,} | github_pat_\w{20,}       # GitHub
    | gl(?:pat|dt|rt|cbt|ptt|ft|imt|agent|oas|soat|ffct)-[\w.-]{20,}  # GitLab
    | xox[a-z](?:\.xox[a-z])?-[\w-]{10,} | xapp-[\w-]{10,}  # Slack
    | https://hooks\.slack(?:-gov)?\.com/[^\s"'<>)\]]+
    | (?:AKIA|ASIA|ABIA|ACCA)[A-Z0-9]{16}                   # AWS
    | AIza[\w-]{30,} | ya29\.[\w.-]{20,} | GOCSPX-[\w-]{20,}  # Google
    | (?<!\d)\d{8,10}:[\w-]{35}                             # Telegram
    | eyJ[\w-]{8,600}\.[\w-]{8,}\.[\w-]*                   # JWT
    | -----BEGIN[ ][A-Z0-9 ]{0,40}PRIVATE[ ]KEY(?:[ ]BLOCK)?-----
      (?:.*?-----END[ ][A-Z0-9 ]{0,40}PRIVATE[ ]KEY(?:[ ]BLOCK)?-----|.*)
    """,
    re.S,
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


def clean(value, *, shorten=True):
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
            result[API_KEY.sub(HIDDEN, key)] = HIDDEN if hide else clean(item, shorten=shorten)
        return result
    if isinstance(value, list):
        return [clean(item, shorten=shorten) for item in value]
    if isinstance(value, str):
        if OWN_ID.fullmatch(value):
            return value
        value = API_KEY.sub(HIDDEN, value)
        return _label(value, 32000) if shorten else redact(value)
    return value


def review_key(project, name, args, revisions):
    return hashlib.sha256(
        json.dumps([project, name, args, revisions], sort_keys=True).encode()
    ).hexdigest()


class RefusedError(ValueError):
    """A refusal whose text Ghabs may read."""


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
            if scope in scopes
            and (scope == "read" or os.getenv(PREFIX + "CHANGES") == "on")
            and ROLES[actor["role"]] >= ROLES[minimum[scope]]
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
                # Line breaks and long texts stay, or an edit based on this would lose them.
                exact = name in {"inspect", "versions"}
                result = clean(self.call(name, args), shorten=not exact)
            return {
                "isError": False,
                "structuredContent": result,
                "content": [{"type": "text", "text": json.dumps(result)}],
            }
        except Exception as exc:
            # Provider and schema errors can contain arbitrary input or credentials.
            return {
                "isError": True,
                "content": [
                    {
                        "type": "text",
                        "text": clean(str(exc))
                        if isinstance(exc, RefusedError)
                        else "Refused. Check scope, inputs, ownership, revision, job state "
                        "and how many requests are still open.",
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
            else {"id": item["id"], "unreadable": True}
            for item in self.studio.definitions(kind)
        ]

    def versions(self, kind, identity):
        """Saved versions, without those that were read through a link to another file."""
        saved = self.studio.versions.list(kind, identity)
        return {**saved, "items": [v for v in saved["items"] if not v.get("linked")]}

    def read(self, name, kind, identity):
        s = self.studio
        item = next(i for i in self.readable(kind) if i["id"] == identity)
        if "document" not in item:
            if name == "inspect":
                return item
            raise RefusedError("This definition cannot be read. Its file has to be corrected.")
        if name == "inspect":
            return {k: item[k] for k in ("id", "revision", "document")}
        if name == "versions":
            return self.versions(kind, identity)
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

    def frozen(self, run):
        """What a continued run works with: saved when it started, plus the results so far."""
        state = self.studio._read(self.studio._path("yaml-runs", run["id"]))
        payload = state["payload"]
        workflow = payload["workflow_snapshot"]
        return {
            **{
                k: payload[k]
                for k in ("task", "expanded_task", "reference_context")
                if k in payload
            },
            "workflow": workflow,
            "agents": {
                step["agent_type"]: payload["agent_snapshots"][step["agent_type"]]
                for step in workflow["steps"]
            },
            "current_step": state["current_step"],
            "results_so_far": state["outputs"],
            # Not part of what will run, so a hidden word in it does not block the approval.
            "error": clean(run.get("error")),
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
        from nexus.core.studio_ghabs_requests import GhabsRequests

        s = self.studio
        if name == "studio_status":
            return {
                **{
                    k: [
                        {key: i[key] for key in ("id", "revision", "unreadable") if key in i}
                        for i in self.readable(k)
                    ]
                    for k in ("agents", "workflows")
                },
                "runs": [self.summary(r) for r in s.records("runs", limit=100, keep=self.owned)],
                "requests": GhabsRequests(s).recent(self.project),
            }
        if name in {"inspect", "versions", "validate"}:
            return self.read(name, args["kind"], args["id"])
        if name in {"get_run", "cancel", "pause"}:
            run = self.own_run(args["run_id"])
            if name == "get_run":
                return self.summary(run)
            if name == "cancel":
                run = s.cancel_run(run["id"], self.actor)
            else:
                if run.get("pause_requested") or run["status"] != "running":
                    raise PermissionError
                run = s.legacy.operator_control(run["id"], self.actor, pause=True)
            entry = {
                "id": uuid.uuid4().hex,
                "event": name,
                "actor": "ghabs",
                "action": name,
                "run_id": run["id"],
                "project": self.project,
                "updated_at": datetime.now(UTC).isoformat(),
            }
            s._write(s._path("ghabs-audit", entry["id"]), entry)
            return self.summary(run)
        return GhabsRequests(s).create(self, name, args)

    def own_run(self, identity):
        run = self.studio.run(identity)
        if not self.owned(run):
            raise PermissionError
        return run

    def prepare(self, name, args):
        """Check a change or run against the current state, and say exactly what it would do."""
        s = self.studio
        kind, identity = args.get("kind"), args.get("id")
        revisions, before, after, context = {}, None, None, {}
        if name in {"continue_run", "resume"}:
            run = self.own_run(args["run_id"])
            if run.get("cancel_requested") or run.get("awaiting_approval"):
                raise PermissionError
            if name == "resume":
                possible = run["status"] in {"failed", "interrupted"}
            else:
                possible = run["status"] == "waiting" and run.get("operator_paused")
            if not possible:
                raise PermissionError
            kind, identity = "workflows", run["workflow_definition_id"]
            revisions = {"run": self.pause_context(run), **self.target(kind, identity)[1]}
            context = self.frozen(run)
            if context.get("expanded_task", context["task"]) != context["task"]:
                raise RefusedError("This run used saved prompts or agents. Start a new one.")
            self.refuse_references("task", context["task"])
        elif name == "create":
            if any(
                identity in (i["id"], i.get("document", {}).get("spec", {}).get("agent_type"))
                for i in s.definitions(kind)
            ):
                raise ValueError("The ID is taken")
            after = self.draft(name, args, revisions)
        else:
            item, revisions = self.target(
                kind, identity, allow_broken=name in {"edit", "delete", "activate"}
            )
            before = item["document"]
            if name != "launch" and args["revision"] != item["revision"]:
                raise PermissionError
            if name == "delete":
                self.assert_unreferenced(kind, identity)
            elif name == "activate":
                saved = self.versions(kind, identity)["items"]
                after = next(v for v in saved if v["id"] == args["version"])["document"]
                self.check_document(kind, identity, after, revisions)
            elif name == "edit":
                after = self.draft(name, args, revisions, before)
            else:
                self.refuse_references("task", args["task"])
                steps = before["steps"] if kind == "workflows" else [{"agent_type": identity}]
                agents = {step["agent_type"] for step in steps}
                context = {
                    "agents": {
                        agent: self.target("agents", agent)[0]["document"]
                        for agent in sorted(agents)
                    }
                }
                if kind == "workflows":
                    context["workflow"] = before
                before = None
        if after and kind == "workflows":
            for step in after["steps"]:
                self.refuse_references(f"step {step['id']}", step.get("prompt_template") or "")
        plan = {
            "target": f"{kind[:-1]} {identity}",
            "revisions": revisions,
            "before": before,
            "after": after,
            "context": context,
        }
        # As it is saved and shown. Anything that JSON cannot hold is refused here.
        return json.loads(json.dumps(plan))

    def refuse_references(self, where, text):
        """Studio fills these in at the start, so the owner would not see what runs."""
        if found := self.studio.catalog.references(text):
            raise RefusedError(
                f"The {where} refers to a saved prompt or agent: {', '.join(sorted(set(found)))}. "
                "Write out what you mean instead."
            )

    def draft(self, name, args, revisions, before=None):
        """The definition that create or edit will save."""
        kind, identity = args["kind"], args["id"]
        if kind == "agents":
            if "steps" in args or not args.get("instructions"):
                raise ValueError
        else:
            if set(args) & {"provider", "model", "instructions"}:
                raise ValueError
            if len({step["id"] for step in args["steps"]}) != len(args["steps"]):
                raise ValueError
            for step in args["steps"]:
                revisions.update(self.target("agents", step["agent_type"])[1])
        doc = self.studio._definition_document(kind, args)[1]
        if kind == "workflows":
            if before:
                doc["metadata"] = {**before.get("metadata", {}), **doc["metadata"]}
        elif before:
            spec = {**before["spec"], **doc["spec"]}
            if not args.get("model"):
                spec.pop("model", None)
            doc["spec"] = spec
        else:
            doc["spec"]["agent_card"] = default_agent_card(
                identity,
                doc["metadata"]["name"],
                doc["metadata"]["description"],
                doc["spec"]["purpose"],
            )
        return doc

    def submitted(self, request):
        """The run that an approved request started, if it did."""
        s, owner = self.studio, token_id(self.project)
        if not s._launch_receipt("ghabs", owner, request).exists():
            return None
        return s.submitted_run("ghabs", owner, request)

    def mutate(self, name, args, request):
        """Carry out an approved request. Only GhabsRequests calls this."""
        s = self.studio
        kind, identity = args.get("kind"), args.get("id")
        if name == "create":
            return s.save_definition(kind, args)
        if name == "edit":
            return s.update_definition(kind, identity, args)
        if name == "delete":
            return s.delete_definition(kind, identity)
        if name == "activate":
            return s.versions.activate(kind, identity, args, self.actor)
        if name == "launch":
            payload = {
                "kind": "chat" if kind == "agents" else "workflow",
                kind[:-1] + "_id": identity,
                "task": args["task"],
                "idempotency_key": request,
                "requester_nexus_id": "ghabs",
                "_api_token": token_id(self.project),
            }
            if kind == "agents":
                payload["worker_tools"] = "none"
            return s.start_run(payload)
        if name == "continue_run":
            return s.legacy.operator_control(args["run_id"], self.actor, pause=False)
        if name == "resume":
            snapshot = s.workbench.capture_checkpoint(args["run_id"], self.actor)
            return s.workbench.resume_checkpoint(args["run_id"], snapshot, self.actor)
        raise PermissionError


def configured(team):
    """Whether this Studio has the Ghabs connection. Without it, nothing here applies."""
    return bool(
        team
        and os.getenv(PREFIX + "TOKEN_SHA256")
        and team.project_key == os.getenv(PREFIX + "PROJECT")
    )


def own_schedule(team, item):
    """A schedule that an earlier version of this connection created."""
    return (
        item.get("owner_id") == "ghabs"
        and re.fullmatch(ID["pattern"], item["id"])
        and configured(team)
    )


def own_profile(studio):
    """What Ghabs may do now, checked again when the owner approves a request."""
    team = studio.team
    role = team.bindings.get("ghabs") if team else None
    if role not in {"operator", "builder"} or not configured(team):
        raise PermissionError
    team.assert_execution("ghabs")
    return Management(
        studio, {"nexus_id": "ghabs", "role": role, "token_id": token_id(team.project_key)}
    )
