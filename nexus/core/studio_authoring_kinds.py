"""Per-kind reference pages for the authoring skills, read from the validators.

The fields and error messages come from the validator source itself, so a page
cannot describe a rule the installed Studio does not apply. Nothing is executed.
"""

import ast
import importlib.util
from functools import lru_cache
from pathlib import Path

RECEIVERS = {"data", "payload", "node", "graph", "spec", "case", "judge", "source", "value"}

# Where each kind is validated: (module, function, kind branch or None for the whole function).
SOURCES = {
    "agents": [
        ("nexus.core.studio", "StudioService._definition_document", "agents"),
        ("nexus.core.studio_agent_settings", "validate_settings", None),
    ],
    "workflows": [("nexus.core.studio_workflow_v2", "StudioWorkflowV2.validate", None)],
}
for _kind in (
    "datasets",
    "evaluators",
    "experiments",
    "prompts",
    "skills",
    "toolsets",
    "artifacts",
):
    SOURCES[_kind] = [("nexus.core.studio_catalog", "StudioCatalog.validate", _kind)]
for _kind in (
    "evaluations",
    "schedules",
    "connectors",
    "entrypoints",
    "models",
    "externalagents",
    "decisionmodels",
):
    SOURCES[_kind] = [("nexus.core.studio_operations", "StudioOperations.validate", _kind)]


@lru_cache(None)
def _tree(module):
    return ast.parse(Path(importlib.util.find_spec(module).origin).read_text())


def _function(module, qualname):
    node = _tree(module)
    for part in qualname.split("."):
        node = next(
            (
                child
                for child in ast.iter_child_nodes(node)
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and child.name == part
            ),
            None,
        )
        if node is None:
            return None
    return node


def _branches(function, kind):
    """Bodies of every `if kind == "<kind>":` inside the function."""
    bodies = []
    for node in ast.walk(function):
        test = getattr(node, "test", None)
        if (
            isinstance(node, ast.If)
            and isinstance(test, ast.Compare)
            and isinstance(test.left, ast.Name)
            and test.left.id == "kind"
            and isinstance(test.ops[0], ast.Eq)
            and isinstance(test.comparators[0], ast.Constant)
            and test.comparators[0].value == kind
        ):
            bodies.extend(node.body)
    return bodies


def _text(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            part.value if isinstance(part, ast.Constant) else "…" for part in node.values
        )
    return None


def _imports(nodes):
    found = {}
    for statement in nodes:
        for node in ast.walk(statement):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("nexus."):
                for alias in node.names:
                    found[alias.asname or alias.name] = (node.module, alias.name)
    return found


def _collect(module, nodes, fields, messages, seen, depth=0):
    module_tree = _tree(module)
    names = {**_imports(module_tree.body), **_imports(nodes)}
    local = {
        node.name
        for node in module_tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    for statement in nodes:
        for node in ast.walk(statement):
            if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call) and node.exc.args:
                message = _text(node.exc.args[0])
                if message and message not in messages:
                    messages.append(message)
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "get"
                and isinstance(func.value, ast.Name)
                and func.value.id in RECEIVERS
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
                and node.args[0].value not in fields
                and not node.args[0].value.startswith("_")
            ):
                fields.append(node.args[0].value)
            if depth < 4 and isinstance(func, ast.Name):
                target = names.get(func.id) or ((module, func.id) if func.id in local else None)
                if target and target not in seen:
                    seen.add(target)
                    function = _function(*target)
                    if function is not None:
                        _collect(target[0], function.body, fields, messages, seen, depth + 1)


def node_kinds():
    """Structured workflow node kinds, from the validator's own allow-list."""
    function = _function("nexus.core.studio_workflow_v2", "StudioWorkflowV2.validate")
    for node in ast.walk(function):
        if (
            isinstance(node, ast.Compare)
            and isinstance(node.left, ast.Name)
            and node.left.id == "kind"
            and isinstance(node.ops[0], ast.NotIn)
            and isinstance(node.comparators[0], ast.Set)
        ):
            return [item.value for item in node.comparators[0].elts]
    return []


def kind_reference(kind):
    fields, messages, seen = [], [], set()
    for module, qualname, branch in SOURCES[kind]:
        function = _function(module, qualname)
        nodes = _branches(function, branch) if branch else function.body
        _collect(module, nodes, fields, messages, seen)
    return fields, messages


def kind_pages():
    pages = {}
    for kind in SOURCES:
        fields, messages = kind_reference(kind)
        if kind in {"agents", "workflows"}:
            where = (
                f"A definition with `collection: {kind}`, an `id` and a `document`. "
                "Studio checks the document with the rules below."
            )
        else:
            where = (
                f"A catalog resource with `kind: {kind}`, an `id`, a `name` and `data`. "
                "Studio checks `data` with the rules below."
            )
        lines = [
            f"# `{kind}`",
            "",
            where,
            "This page is generated from the installed validators.",
            "",
        ]
        if kind == "workflows":
            names = ", ".join(f"`{name}`" for name in node_kinds())
            lines += [f"Structured (version 2) node kinds: {names}.", ""]
        if fields:
            names = ", ".join(f"`{name}`" for name in fields)
            lines += ["## Fields the validator reads", "", f"{names}.", ""]
        lines += [
            "## Common mistakes",
            "",
            "Each line is an error Studio returns when a value breaks a rule. "
            "`…` stands for a value filled in at run time.",
            "",
            *(f"- {message}" for message in messages),
            "",
        ]
        pages[f"references/kinds/{kind}.md"] = "\n".join(lines)
    return pages
