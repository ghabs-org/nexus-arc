"""Offline, versioned authoring skills for external coding assistants.

Only framework guidance is exported. Workspace content, credentials and catalog
skills are not read. Installation stages every skill before replacing any copy.
"""

import argparse
import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path

FORMAT = "nexus-authoring-skills/v1"
MARKER = ".nexus-authoring.json"
SKILLS = (
    "nexus-studio",
    "nexus-studio-config",
    "nexus-author",
    "nexus-tools-connectors",
    "nexus-evaluate",
    "nexus-operate",
    "nexus-troubleshoot",
)


def add_parser(subparsers):
    parser = subparsers.add_parser("ai-assistance", help="Export and install AI authoring skills")
    groups = parser.add_subparsers(dest="assistance_group", required=True)
    skill = groups.add_parser("skill", help="Manage Nexus authoring skills")
    operations = skill.add_subparsers(dest="assistance_operation", required=True)
    for name in ("install", "export", "check"):
        operation = operations.add_parser(name, help=f"{name.title()} offline authoring skills")
        if name == "export":
            operation.add_argument("--to", required=True, help="Destination skill bundle directory")
        elif name == "check":
            operation.add_argument(
                "--path", help="Skill root to check; otherwise check known roots"
            )
        else:
            operation.add_argument("--target", choices=("agents", "codex", "claude"))
            operation.add_argument("--scope", choices=("project", "user"))
            operation.add_argument("--to", help="Explicit skill root; excludes target/scope")
        if name != "check":
            operation.add_argument("--force", action="store_true", help="Replace generated copies")


def _json(value):
    return json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def cli_reference(parser):
    """Render the actual parser tree without invoking commands or reading settings."""
    lines = ["# Nexus command reference", "", "Generated from this installation's CLI parser.", ""]

    def visit(current, command):
        lines.extend([f"## `{command}`", ""])
        for action in current._actions:
            if isinstance(action, argparse._SubParsersAction):
                continue
            flags = ", ".join(action.option_strings) or action.dest
            detail = action.help or ""
            choices = f" Choices: {', '.join(map(str, action.choices))}." if action.choices else ""
            lines.append(f"- `{flags}`: {detail}{choices}")
        lines.append("")
        for action in current._actions:
            if isinstance(action, argparse._SubParsersAction):
                for name, child in action.choices.items():
                    visit(child, command + " " + name)

    visit(parser, "nexus")
    return "\n".join(lines)


def configuration_example():
    """Minimal portable native release; checked against the real validator in tests."""
    return {
        "format": "nexus-studio-config/v1",
        "definitions": [
            {
                "collection": "agents",
                "id": "researcher",
                "document": {
                    "apiVersion": "nexus-arc/v1",
                    "kind": "Agent",
                    "metadata": {"name": "Researcher", "description": "Review supplied evidence"},
                    "spec": {
                        "agent_type": "researcher",
                        "provider": "codex",
                        "purpose": "Review explicitly supplied evidence and cite sources.",
                        "timeout_seconds": 600,
                        "max_retries": 0,
                    },
                },
            }
        ],
        "resources": [],
    }


AUTHOR = """Build in Studio or as a native configuration release (see the
nexus-studio-config skill for validate, plan and apply). Before writing a
definition, read `references/kinds/agents.md` or `references/kinds/workflows.md`
in the nexus-studio-config skill: they list every field and error Studio checks.

## Agents

- Choose the provider explicitly: {providers}. Never infer one from a model name,
  and never switch provider when one fails; the run fails instead.
- An agent gets tools only through its `tool_ids` allow-list. Give it the fewest
  tools that do the job.
- Timeouts are 1 to 3600 seconds.

## Structured workflows (version 2)

Node kinds: {nodes}.

- Each node may retry 0 to 3 times. A node that changes something outside Studio
  must directly follow an `approval` node and never retries automatically.
- A `decision` node returns one of fixed typed choices; edges can branch on the
  exact choice.
- `map` runs steps for each item of a list, `loop` repeats steps with a bound, and
  `workflow` calls a saved workflow.
- Schemas and mappings are JSON. A reference is an object such as
  `{{"ref": "input"}}`; a whole-value reference keeps its JSON type.

Default limits; the administrator runtime configuration can change them:

```json
{limits}```

## Legacy workflow YAML

YAML in `<workspace>/workflows/` runs on the original engine with routes, loops,
retries, approval gates and checkpoints. A parallel group has at most four steps
and uses `parallel: [earlier_step_id]`. Put arbitrary branching in a structured
workflow instead.

## Before handing over

Run `nexus config validate` on the release, then `nexus config plan`, and show the
user the plan. Apply only after they approve it.
"""

TOOLS = """## Tools for agents

- Enabled connections register tools. An agent can call a tool only when its
  `tool_ids` lists it. A toolset groups 1 to 100 registered tools.
- A model cannot approve its own action: returning `confirm: true` does nothing.
- `nexus toolset validate PATH` checks a toolset directory or manifest;
  `nexus toolset build PATH --output-dir dist` builds its wheel.

## Tool packages

A tool package runs console tools in Studio's networkless worker sandbox. Each
executable describes itself with `--schema`.

1. Create a **Tool package** connection with the package directory and a worker
   profile. Save it disabled.
2. Choose **Discover tools**. Studio records the declared tools against the
   package's content digest; after any change to the package, discover again.
3. Choose the enabled tools. Only tools declaring `effect: read_only` can run
   without approval.
4. Put plain settings in **Settings** and map each secret to an environment
   variable name. Then enable the connection.

A tool can ask a model through its callback socket (JSON-RPC `llm/call`). It gets
the model of the run step that called it, and only inside such a step.

## Connectors

Connection types: {types}.

- Saved or imported connectors start disabled. Enable one only after its setup is
  complete and the user agrees.
- Credentials are environment references or server credentials, never inline
  values in a definition or release.
- OpenAPI: 3.0 and 3.1, local references only. The configured authentication must
  satisfy a security option the operation declares. Studio does not obtain or
  refresh OAuth tokens for OpenAPI.
- SQL: read-only transactions by default. Writes need confirmation or a workflow
  approval gate, and a failed write is never retried automatically.
- MCP: a remote MCP account starts with discovery only and no callable tools;
  choose the tools explicitly.

## Approvals and uncertain effects

Every external change records an attempt before sending. If the result is
uncertain, review it in **Workspace tools → Controls → External action review**,
record what happened or allow one reviewed retry, then resume the workflow from its
checkpoint. Never repeat the action yourself to find out.
"""

EVALUATE = """Saving a dataset, evaluator or experiment never runs a model. Runs start only
when the user asks.

## Datasets

**Library → Datasets.** Import CSV, YAML or JSON, or write cases by hand; at most
100 cases. Each case has an input and at least one check: a phrase check, a
structured assertion (exact output, JSON-path value, numeric range) or a judge.
A CSV `expected` column becomes an exact answer. Rules for each field:
`references/kinds/datasets.md` in the nexus-studio-config skill.

## Evaluators

**Library → Evaluators.** Grading instructions, an explicit provider and model,
and a pass threshold from 0 to 1. Optional choice labels map to fixed scores
(`Supported = 1`); the model picks a label and the saved mapping decides the score.
Unknown labels and malformed answers fail.

## Experiments

**Experiment Lab.** One evaluation suite revision, 1 to 4 provider/model variants,
1 to 20 runs per case and a minimum pass rate; at most 400 planned case runs. Every
variant must meet the threshold on its own, so a strong variant cannot hide a weak
one.

## Gate a change on a report

Download the report JSON from the report page. It holds inputs and answers: keep
it private. Then:

```sh
nexus eval check-report evaluation-report.json
nexus eval check-report evaluation-report.json --threshold 0.9
nexus eval compare-reports baseline-report.json candidate-report.json
```

`--threshold` can raise the saved threshold, never lower it. These commands call
no model and change nothing in Studio.
"""

OPERATE = """## Run Studio

- `nexus studio --dir PATH` serves the workspace on http://127.0.0.1:5003. Run one
  file-backed Studio per state directory.
- `--runtime-config` (private, administrator-owned) selects SQL state, workers,
  model routing and logs. With SQL state, several controllers and
  `nexus studio --worker-only` workers can share the work.
- Binding a public address requires `--team-config`, and then `--state-dir` must
  sit outside the workspace.

## Team mode

The team configuration lives outside the workspace and reuses the existing Nexus
login service, sessions and credentials. Roles, each including the one before:
`viewer` reads shared definitions and their own records; `operator` also runs tasks
and decides approvals; `builder` also edits definitions and resources; `owner`
also manages connectors and entrypoints and can inspect every private record. Only
an owner changes the monthly spending limits (**Workbench → Controls**).

## Back up and restore

Stop every Studio and worker for the workspace first; `--stopped` confirms you did.

```sh
python -m nexus.core.studio_backup create /srv/nexus/project /srv/backups/studio-1 \\
  --state-dir /var/lib/nexus/studio-private --stopped
python -m nexus.core.studio_backup verify /srv/backups/studio-1
python -m nexus.core.studio_backup restore /srv/backups/studio-1 /srv/nexus/restore-review
```

- Destinations must be new directories, outside the project and its state.
- SQL workspaces also need `--state-url-env NAME --namespace NAME`.
- Restore makes a review copy: runs that were in progress become interrupted,
  schedules, connections and entrypoints are disabled, and sharing is revoked.
- Login stores, provider accounts and environment files are not in the backup;
  back them up with their own procedures. Snapshots hold private data unencrypted.

## Upgrade

Back up, stop the Studio processes, upgrade the package, then start them again.
Check **Workspace tools → Deployment checks** afterwards. On a host that uses the
Docker access proxy, `nexus studio-host-check` inspects its ownership store.
"""

TROUBLESHOOT = """Find out what happened before changing or repeating anything.

## Look at the run

- `nexus chat --url URL --run-id RUN_ID` shows a saved run without submitting
  anything again.
- In Studio, the run details show the provider, each workflow node, tool calls and
  guardrails. **Analytics** lists runs by status, provider and duration.
- Traces over HTTP: `GET /api/workbench/traces/<run_id>/usage` and
  `GET /api/workbench/traces/<run_id>/otel`; metrics at `GET /api/metrics`.
- **Approval inbox** lists waiting approvals, interrupted workflows, uncertain
  external effects and requests for input.

## Never repeat blindly

After a lost connection, the submission may or may not have reached Studio. Check
Activity or the run first. If an external change is uncertain, use
**Controls → External action review**, then resume from the checkpoint.

## Common causes

- **The provider failed.** Studio never switches to another provider. Check the
  provider's sign-in or API key on the Studio server, not on the user's machine.
- **"… monthly spending limit … is reached".** An owner raises or lifts the limit in
  **Workbench → Controls**.
- **A save or release was rejected.** The error names the rule. Find it under
  `references/kinds/` in the nexus-studio-config skill.
- **A tool is missing.** The connection is disabled, the tool is not enabled on it,
  or the agent's `tool_ids` does not list it.
- **A tool package refuses to run.** The package changed since its tools were
  discovered; discover them again.
- **"Model calls from a tool need a run step that chose a model".** The tool ran
  outside a run step, or the step uses automatic routing.
- **A workflow stopped before a change.** It waits at an approval gate; decide it
  in the Approval inbox.
"""


def skill_bundle():
    from nexus import __version__
    from nexus.cli import build_parser
    from nexus.core.studio import _PROVIDERS
    from nexus.core.studio_authoring_kinds import kind_pages, node_kinds
    from nexus.core.studio_catalog import KINDS
    from nexus.core.studio_connections import NATIVE
    from nexus.core.studio_interop_kinds import KIND_COVERAGE
    from nexus.core.studio_workflow_policy import workflow_limits

    commands = cli_reference(build_parser())
    configuration = (
        "# Native Studio configuration\n\n"
        "Release format: `nexus-studio-config/v1`. Top-level keys are `format`, "
        "`definitions`, `resources`. Definitions contain `collection`, `id`, `document`. "
        "Definition collections are `agents` and `workflows`. Catalog resources contain "
        "`kind`, `id`, `name`, optional `description`, and `data`.\n\n"
        "Installed catalog collections: " + ", ".join(f"`{kind}`" for kind in KINDS) + ".\n\n"
        "Binary artifacts are transferred separately, never in configuration releases. "
        "Provider IDs: " + ", ".join(f"`{item[0]}`" for item in _PROVIDERS) + ".\n\n"
        "Default structured workflow limits:\n\n```json\n" + _json(workflow_limits()) + "```\n\n"
        "The example JSON is a native release. The server's "
        "configuration preflight is authoritative for fields, resource dependencies, "
        "registered tools, graph schemas and administrator limits.\n\n"
        "## Review and apply\n\n"
        "Use an explicit running Studio URL. `validate` checks the whole release; "
        "`plan` returns an ID and digest for review. `apply` accepts that saved plan, "
        "not a raw release. Never apply before the user reviews the concrete changes.\n\n"
        "```sh\n"
        "nexus config validate configuration.json --url http://127.0.0.1:5003\n"
        "nexus config plan configuration.json --url http://127.0.0.1:5003 -o reviewed-plan.json\n"
        "nexus config apply reviewed-plan.json --url http://127.0.0.1:5003\n"
        "```\n\n"
        "Imported connector, entrypoint, external-agent and schedule resources stay disabled "
        "until local setup and explicit enabling. Store secrets in server credentials or "
        "environment references. Do not inline them in exported definitions.\n\n"
        "## Rules for each kind\n\n"
        "Before writing a definition or resource, read its page under `references/kinds/` "
        "(for example `references/kinds/connectors.md`). Each page lists the fields Studio "
        "reads and the errors it returns, generated from the installed validators.\n\n"
        "## External configurations\n\n"
        "Use `nexus config convert-interop` for external documents with explicit bindings. "
        "A conversion's diagnostics must be resolved before review. Unsupported fields "
        "must never be silently dropped. What each external `kind:` becomes:\n\n"
        "| Kind | Outcome | Nexus side |\n| --- | --- | --- |\n"
        + "".join(
            f"| `{kind}` | {outcome} | {reason} |\n"
            for kind, (outcome, reason) in KIND_COVERAGE.items()
        )
    )
    overview = (
        "# Studio operation\n\n"
        "Launch `nexus studio --dir PATH`; the default URL is http://127.0.0.1:5003. "
        "A browser on another machine cannot use its file picker to read VM paths. "
        "Studio Workspace files exposes only configured server roots; private Library "
        "artifacts can be attached explicitly to chat or knowledge projects.\n\n"
        "Agent YAML lives in `<workspace>/agents/`; workflow YAML in `<workspace>/workflows/`. "
        "Private state defaults to `<workspace>/.nexus/studio`, or the configured state directory. "
        "Knowledge projects are document collections, not host directories.\n\n"
        "Codex and Claude Code providers use their configured server-side CLI account. "
        "API providers have separate billing. Never silently switch providers or send "
        "documents to an external embedding service.\n\n"
        "Use `nexus chat --url URL` for terminal chat. Inspect an existing run with "
        "`--run-id`; inspection does not resubmit it. After a lost connection or uncertain "
        "external effect, inspect the saved run and approval state instead of retrying a mutation.\n\n"
        "This authoring package contains no workspace data or live credentials. It does "
        "not grant filesystem access, authenticate an assistant, install dependencies, "
        "activate resources or bypass Nexus permissions.\n"
    )
    bodies = {
        "nexus-studio": (
            "Use when asked to operate Nexus Studio, find server workspace files, or explain "
            "providers, projects and saved runs.",
            "Read [Studio operation](references/studio.md) for storage, provider and recovery "
            "behavior. Read [commands](references/commands.md) for exact installed CLI flags.\n\n"
            "For a narrower task, use the matching skill:\n\n"
            "- nexus-studio-config: configuration releases, the rules for each resource kind, "
            "and converting external configuration.\n"
            "- nexus-author: agents, workflows and decisions.\n"
            "- nexus-tools-connectors: tools, tool packages, connectors and approvals.\n"
            "- nexus-evaluate: datasets, evaluators, experiments and the report gate.\n"
            "- nexus-operate: hosting, team mode, backups, restore and updates.\n"
            "- nexus-troubleshoot: failed or stuck runs, traces and common errors.\n",
            {"references/studio.md": overview, "references/commands.md": commands},
        ),
        "nexus-studio-config": (
            "Use when asked to author, validate, review, import or export Nexus Studio agents, "
            "workflows and configuration releases.",
            "Read [configuration](references/configuration.md) before writing a release. "
            "Start with [the native example](references/configuration.json). "
            "Read [commands](references/commands.md) for installed command syntax. "
            "Run complete preflight and review the saved plan before applying. "
            "Unsupported mappings require diagnostics, never guessed substitutions.\n",
            {
                "references/configuration.md": configuration,
                "references/configuration.json": _json(configuration_example()),
                "references/commands.md": commands,
                **kind_pages(),
            },
        ),
        "nexus-author": (
            "Use when asked to design or change Nexus Studio agents, structured workflows, "
            "decision steps or legacy workflow YAML.",
            AUTHOR.format(
                nodes=", ".join(f"`{name}`" for name in node_kinds()),
                providers=", ".join(f"`{item[0]}`" for item in _PROVIDERS),
                limits=_json(workflow_limits()),
            ),
            {},
        ),
        "nexus-tools-connectors": (
            "Use when asked to give Nexus Studio agents tools, build a tool package, or set up "
            "OpenAPI, SQL, MCP and other connectors and their approvals.",
            TOOLS.format(types=", ".join(f"`{name}`" for name in sorted(NATIVE))),
            {},
        ),
        "nexus-evaluate": (
            "Use when asked to test Nexus Studio agents or workflows with datasets, "
            "evaluators and experiments, or to gate a change on an evaluation report.",
            EVALUATE,
            {},
        ),
        "nexus-operate": (
            "Use when asked to host, share, back up, restore or upgrade a Nexus Studio "
            "workspace, or to manage its roles and spending limits.",
            OPERATE,
            {},
        ),
        "nexus-troubleshoot": (
            "Use when a Nexus Studio run failed, stalled or did something unexpected, or a "
            "save was rejected, and the cause needs finding.",
            TROUBLESHOOT,
            {},
        ),
    }
    packages = {}
    for name, (description, body, references) in bodies.items():
        files = {
            "SKILL.md": f"---\nname: {name}\ndescription: {description}\n---\n\n{body}",
            **references,
        }
        files[MARKER] = _json(
            {
                "format": FORMAT,
                "version": __version__,
                "name": name,
                "files": {
                    key: hashlib.sha256(text.encode()).hexdigest() for key, text in files.items()
                },
            }
        )
        packages[name] = files
    return packages


def _safe_path(path):
    path = Path(os.path.abspath(path))
    for ancestor in (path, *path.parents):
        if ancestor.is_symlink():
            raise ValueError("Skill destinations must not traverse symbolic links")
    return path


def _files(path):
    if not path.is_dir() or path.is_symlink():
        raise ValueError("Expected a regular skill directory")
    files = set()
    for item in path.rglob("*"):
        if item.is_symlink() or not (item.is_dir() or item.is_file()):
            raise ValueError("Skill copies must contain regular files and directories only")
        if item.is_file():
            files.add(item.relative_to(path).as_posix())
    return files


def install_skills(destination, *, force=False):
    """Install both generated packages with preflight and rollback on write failure."""
    destination = _safe_path(destination)
    packages = skill_bundle()
    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = destination / ".nexus-authoring.lock"
    try:
        lock.mkdir(mode=0o700)
    except FileExistsError:
        raise ValueError(
            "Another authoring installation is active; inspect its lock before retrying"
        ) from None
    staged = None
    changed = []
    try:
        for name, files in packages.items():
            path = destination / name
            if path.exists() or path.is_symlink():
                existing = _files(path)
                if not force:
                    raise ValueError(
                        "Authoring skills already exist; use --force to replace generated copies"
                    )
                if existing - set(files):
                    raise ValueError(
                        "Skill contains extra files; preserve custom content before replacement"
                    )
        staged = Path(tempfile.mkdtemp(prefix=".nexus-authoring-", dir=destination))
        for name, files in packages.items():
            path = staged / name
            for relative, text in files.items():
                target = path / relative
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                with target.open("x", encoding="utf-8", newline="\n") as stream:
                    os.chmod(target, 0o600)
                    stream.write(text)
        for name in packages:
            target, backup = destination / name, staged / (name + ".previous")
            if target.exists():
                target.rename(backup)
            changed.append((target, backup))
            (staged / name).rename(target)
    except BaseException:
        try:
            for target, backup in reversed(changed):
                if target.exists():
                    shutil.rmtree(target)
                if backup.exists():
                    backup.rename(target)
        except BaseException:
            # Keep recoverable originals if the filesystem also rejects rollback.
            recovery = staged
            staged = None
            raise OSError(
                f"Skill rollback failed; preserve and restore originals from {recovery}"
            ) from None
        raise
    finally:
        if staged is not None:
            shutil.rmtree(staged)
        lock.rmdir()
    return {"format": FORMAT, "path": str(destination), "skills": list(packages)}


def check_skills(destination):
    """Compare every generated file and marker with this installed framework."""
    destination = _safe_path(destination)
    results = []
    for name, files in skill_bundle().items():
        path = destination / name
        try:
            actual = _files(path)
            errors = sorted(actual ^ set(files))
            for relative, text in files.items():
                target = path / relative
                if relative in actual and (
                    target.stat().st_size != len(text.encode())
                    or target.read_bytes() != text.encode()
                ):
                    errors.append(relative)
            results.append(
                {"name": name, "valid": not errors, "mismatched_files": sorted(set(errors))}
            )
        except (ValueError, OSError):
            results.append({"name": name, "valid": False, "error": "Missing or unsafe skill copy"})
    return {
        "format": FORMAT,
        "path": str(destination),
        "valid": all(r["valid"] for r in results),
        "skills": results,
    }


def assistance_command(args):
    operation = args.assistance_operation
    if operation == "check":
        if args.path:
            paths = [Path(args.path)]
        else:
            candidates = [
                base / folder / "skills"
                for base in (Path.cwd(), Path.home())
                for folder in (".agents", ".claude")
            ]
            paths = list(
                dict.fromkeys(
                    path for path in candidates if any((path / name).exists() for name in SKILLS)
                )
            )
        results = [check_skills(path) for path in paths]
        valid = bool(results) and all(result["valid"] for result in results)
        print(_json({"valid": valid, "copies": results}), end="")
        if not valid:
            raise SystemExit(1)
        return
    if operation == "export":
        destination = Path(args.to)
    elif args.to:
        if args.target is not None or args.scope is not None:
            raise ValueError("--to cannot be combined with --target or --scope")
        destination = Path(args.to)
    else:
        base = Path.home() if args.scope == "user" else Path.cwd()
        destination = base / (".claude" if args.target == "claude" else ".agents") / "skills"
    print(_json(install_skills(destination, force=args.force)), end="")
