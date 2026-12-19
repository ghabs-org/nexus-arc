"""What the interop bridge does with each declarative kind besides agents and workflows.

`KIND_COVERAGE` lists every kind of the external declarative format, with the
outcome and the reason shown to the user:

- convert: becomes a native resource, or a setting proposal, in the reviewed release;
- reject: fails conversion, saying where in Studio the same thing is set up;
- not_applicable: Studio has no such concept; reported as an adaptation, not imported.

Credentials, endpoints and token digests are never imported.
"""

import re

_ROLES = (
    "Studio teams use four workspace roles (viewer, operator, builder, owner) bound to "
    "Nexus IDs in the team policy"
)

KIND_COVERAGE = {
    "agent": (
        "convert",
        "Agent definition; its model alias needs an explicit bindings.models entry",
    ),
    "workflow": ("convert", "Workflow definition"),
    "model": (
        "convert",
        "Model profile from the explicit bindings.models provider and model; endpoints and "
        "credentials are not imported",
    ),
    "linkAgent": (
        "convert",
        "Linked agent, saved disabled; its link token is read from the environment variable "
        "named in bindings.linkagents",
    ),
    "budget": (
        "convert",
        "Monthly spending limits from the workspace budget and the default user budget, "
        "proposed for an owner to save in Controls",
    ),
    "connector": (
        "reject",
        "Connectors carry credentials: create the Studio connection, then bind references "
        "to it with bindings.connectors",
    ),
    "toolset": (
        "reject",
        "Add the tool package directory as a Tool package connection, then bind references "
        "with bindings.toolsets",
    ),
    "skill": (
        "reject",
        "Save the skill in Library, then bind agent references with bindings.skills",
    ),
    "dataset": ("reject", "Import datasets with Library → Datasets → Import dataset + judge"),
    "evaluator": ("reject", "Import evaluators with Library → Evaluators → Import dataset + judge"),
    "experiment": ("reject", "Import experiments with Experiment Lab → Import experiment"),
    "entrypoint": (
        "not_applicable",
        "Studio serves its own channels, API and agent link endpoint; set them up in Studio",
    ),
    "rbacRole": ("not_applicable", _ROLES),
    "rbacGrant": ("not_applicable", _ROLES),
    "rbacClaimMapping": ("not_applicable", _ROLES),
    "serviceAccount": ("not_applicable", _ROLES),
}

LINK_FIELDS = {"entrypoint", "tokenSha256", "owner", "team", "wake"}
BUDGET_FIELDS = {"subjectType", "amount", "warningPercentage", "isDefault", "users"}
MAX_USD = 1_000_000


def _amount(bridge, value, path):
    """US dollars with at most two decimals, or None for unlimited."""
    if value is None:
        return None
    text = str(value).strip() if type(value) in (str, int, float) else ""
    if re.fullmatch(r"\d+(\.\d{1,2})?", text) and 0 < float(text) <= MAX_USD:
        return round(float(text), 2)
    bridge.issue(
        path, "invalid_amount", "Amount is US dollars up to 1,000,000 with two decimals, or null"
    )
    return None


def _note(bridge, path, kind, outcome, reason):
    bridge.adaptations.append({"path": path, "kind": kind, "outcome": outcome, "reason": reason})


def convert_kind(bridge, source, path, kind, name, description):
    """Native resource for a converted kind, else None (diagnostic or adaptation recorded)."""
    from nexus.core.studio_interop_configuration import identity

    known = KIND_COVERAGE.get(kind) if isinstance(kind, str) else None
    outcome, reason = known or ("reject", None)
    if outcome == "not_applicable":
        _note(bridge, path, kind, outcome, reason)
        return None
    if outcome == "reject":
        bridge.issue(
            path + "/kind",
            "unsupported_kind",
            reason or "Unknown resource kind; agent, workflow, model, linkAgent and budget convert",
        )
        return None
    spec = source.get("spec")
    if not isinstance(spec, dict):
        bridge.issue(path + "/spec", "invalid_type", "spec must be an object")
        return None
    target = bridge.attempt(path + "/name", lambda: identity(name))
    if target is None:
        return None
    if kind == "budget":
        _budget(bridge, bridge.fields(spec, BUDGET_FIELDS, path + "/spec"), path)
        return None
    resource = {"id": target, "name": name, "description": description}
    if kind == "model":
        if spec.get("modelType", "chat") != "chat":
            bridge.issue(
                path + "/spec/modelType",
                "unsupported_type",
                "Decision models are not model profiles; bind decision nodes with bindings.decisions",
            )
            return None
        binding = bridge.bindings.get("models", {}).get(name)
        if not binding:
            bridge.issue(
                path,
                "binding_required",
                "Bind this model alias in bindings.models to a Nexus provider and model",
            )
            return None
        if "profile" in binding:
            _note(bridge, path, kind, "bound", "Uses the existing model profile")
            return None
        if not binding.get("model"):
            bridge.issue(
                path,
                "binding_required",
                "A model profile needs a model in its bindings.models entry",
            )
            return None
        _note(bridge, path, kind, "convert", "Endpoint and credentials are not imported")
        data = {key: binding[key] for key in ("provider", "model", "effort") if binding.get(key)}
        return {"kind": "models", **resource, "data": data}
    # linkAgent
    bridge.fields(spec, LINK_FIELDS, path + "/spec")
    token_env = bridge.bindings.get("linkagents", {}).get(name)
    if not token_env:
        bridge.issue(
            path,
            "binding_required",
            "Name the environment variable holding this agent's link token in bindings.linkagents",
        )
        return None
    agent = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-")[:128]
    _note(
        bridge,
        path,
        kind,
        "convert",
        f"Connects to Studio's link endpoint as {agent}; the token digest, entrypoint, owner "
        "and team are not imported",
    )
    return {
        "kind": "externalagents",
        **resource,
        "data": {"transport": "link", "agent": agent, "token_env": token_env},
    }


def _budget(bridge, spec, path):
    """Fold a budget into bridge.spend_limits; only the workspace and default user budgets map."""
    limits = bridge.spend_limits
    subject = spec.get("subjectType")
    if subject == "mesh":
        key = "monthly_usd"
    elif subject == "user" and spec.get("isDefault") is True and not spec.get("users"):
        key = "account_usd"
    else:
        bridge.issue(
            path,
            "unsupported_budget",
            "Only the workspace budget and the default user budget convert; account limits "
            "name workspace member IDs, so set them in Controls",
        )
        return
    if key in limits:
        bridge.issue(path, "duplicate_identity", f"Only one budget can set {key}")
        return
    limits[key] = _amount(bridge, spec.get("amount"), path + "/spec/amount")
    warn = spec.get("warningPercentage")
    if warn is None:
        return
    if type(warn) is not int or not 1 <= warn <= 100:
        bridge.issue(
            path + "/spec/warningPercentage", "invalid_type", "Warning percentage is 1 to 100"
        )
    elif key == "monthly_usd" or "warn_percent" not in limits:
        limits["warn_percent"] = warn  # Studio has one warning level; the workspace budget's wins
