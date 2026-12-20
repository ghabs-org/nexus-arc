"""Reviewable DAG definitions using Nexus graph nodes and parallel execution."""

from __future__ import annotations

import asyncio
import json
import re
from string import Formatter

from nexus.core.studio_catalog import _text


class StudioPausedError(Exception):
    """A persisted local workflow needs a human decision."""


def collect_upstream_outputs(node_id, nodes_by_id, incoming, active, outputs):
    """Collect active upstream node outputs, walking past control nodes.

    - ``delay`` nodes are transparent (their wait message is skipped).
    - ``approval`` nodes forward upstream outputs when they have active upstream
      edges; a gate wired directly from ``START`` keeps its own approval output.
    - ``decision`` nodes forward upstream outputs followed by their own verdict.
    - All other nodes contribute their output without recursing past them.
    """
    collected = []
    seen = set()

    def visit(target_id):
        found_upstream = False
        for edge in incoming.get(target_id, ()):
            source = edge["source"]
            if source == "START" or not active(edge):
                continue
            found_upstream = True
            if source in seen:
                continue
            seen.add(source)
            kind = nodes_by_id.get(source, {}).get("kind", "agent")
            if kind == "delay":
                visit(source)
            elif kind == "approval":
                has_upstream = visit(source)
                if not has_upstream and source in outputs:
                    collected.append(outputs[source])
            elif kind == "decision":
                visit(source)
                if source in outputs:
                    collected.append(outputs[source])
            else:
                if source in outputs:
                    collected.append(outputs[source])
        return found_upstream

    visit(node_id)
    return collected


class StudioGraph:
    def __init__(self, studio):
        self.studio = studio
        from nexus.core.studio_workflow_v2 import StudioWorkflowV2

        self.structured = StudioWorkflowV2(studio)

    def validate(self, graph, agent_ids=None, connections=None):
        if isinstance(graph, dict) and graph.get("version") == 2:
            return self.structured.validate(graph, agent_ids=agent_ids, connections=connections)
        if not isinstance(graph, dict) or set(graph) - {"nodes", "edges"}:
            raise ValueError("Graph must contain nodes and edges")
        nodes, edges = graph.get("nodes"), graph.get("edges")
        if (
            not isinstance(nodes, list)
            or not 1 <= len(nodes) <= 40
            or not isinstance(edges, list)
            or len(edges) > 160
        ):
            raise ValueError("Use 1–40 nodes and at most 160 edges")
        normalized, identities = [], set()
        for node in nodes:
            if not isinstance(node, dict) or set(node) - {
                "id",
                "name",
                "kind",
                "agent_id",
                "prompt",
                "position",
                "tool_id",
                "args",
                "kwargs",
                "decision",
                "connector_id",
                "action",
                "arguments",
                "tool",
                "retries",
                "delay_seconds",
            }:
                unknown = (
                    sorted(
                        set(node)
                        - {
                            "id",
                            "name",
                            "kind",
                            "agent_id",
                            "prompt",
                            "position",
                            "tool_id",
                            "args",
                            "kwargs",
                            "decision",
                            "connector_id",
                            "action",
                            "arguments",
                            "tool",
                            "retries",
                            "delay_seconds",
                        }
                    )
                    if isinstance(node, dict)
                    else []
                )
                raise ValueError(
                    "Unsupported graph node fields" + (": " + ", ".join(unknown) if unknown else "")
                )
            identity = node.get("id")
            if (
                not isinstance(identity, str)
                or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", identity)
                or identity in identities
            ):
                raise ValueError("Node IDs must be unique lowercase identifiers")
            identities.add(identity)
            kind = node.get("kind", "agent")
            if kind not in {"agent", "approval", "tool", "decision", "integration", "delay"}:
                raise ValueError(
                    "Graph nodes support agents, registered tools and human approval gates"
                )
            result = {
                "id": identity,
                "name": _text(node.get("name"), "Node name", 160),
                "kind": kind,
            }
            if kind == "agent":
                if agent_ids is None or node.get("agent_id") not in agent_ids:
                    self.studio.definition("agents", node.get("agent_id"))
                prompt = _text(node.get("prompt"), "Node prompt", 16000)
                for _, field, spec, conversion in Formatter().parse(prompt):
                    if field is not None and (field != "task" or spec or conversion):
                        raise ValueError("Graph prompts support only {task}")
                result.update(agent_id=node["agent_id"], prompt=prompt)
            if kind == "tool":
                from nexus.tools import tool_registry

                tool_id = node.get("tool_id")
                if self.studio.team and not self.studio.team.tool_allowed(tool_id, self.studio):
                    raise PermissionError("Tool is not enabled for shared execution")
                if not isinstance(tool_id, str) or not tool_registry.get(tool_id):
                    raise ValueError("Choose a registered tool")
                args, kwargs = node.get("args", []), node.get("kwargs", {})
                if (
                    not isinstance(args, list)
                    or not isinstance(kwargs, dict)
                    or len(json.dumps([args, kwargs])) > 65536
                ):
                    raise ValueError(
                        "Tool args must be a JSON list and kwargs a JSON object, at most 64 KiB"
                    )
                result.update(tool_id=tool_id, args=args, kwargs=kwargs)
            from nexus.core.studio_nodes import StudioNodeTypes

            result.update(StudioNodeTypes(self.studio).validate(node, connections))
            position = node.get("position")
            if position is not None:
                if (
                    not isinstance(position, dict)
                    or set(position) != {"x", "y"}
                    or any(
                        type(v) not in {int, float} or not 0 <= v <= 10000
                        for v in position.values()
                    )
                ):
                    raise ValueError(
                        "Node positions must be numeric coordinates between 0 and 10000"
                    )
                result["position"] = position
            normalized.append(result)
        normalized_edges, pairs = [], set()
        incoming = {identity: [] for identity in identities}
        for edge in edges:
            if not isinstance(edge, dict) or set(edge) - {"source", "target", "contains", "choice"}:
                raise ValueError("Unsupported graph edge fields")
            source, target = edge.get("source"), edge.get("target")
            if (
                source not in identities | {"START"}
                or target not in identities
                or source == target
                or (source, target) in pairs
            ):
                raise ValueError("Edges need valid distinct nodes and must be unique")
            pairs.add((source, target))
            match = edge.get("contains", "")
            if not isinstance(match, str) or len(match) > 1000 or source == "START" and match:
                raise ValueError(
                    "Edge conditions use a phrase (up to 1000 characters), after agent nodes"
                )
            incoming[target].append(source)
            normalized_edge = {"source": source, "target": target, "contains": match}
            if edge.get("choice"):
                choice = _text(edge["choice"], "Decision route", 64)
                origin = next((n for n in normalized if n["id"] == source), {})
                if origin.get("kind") != "decision":
                    raise ValueError("Choice edges must name an option of their source decision")
                decision = origin.get("decision", {})
                if decision.get("format") == "nexus-typed-decision/v1":
                    targets = set(decision.get("routes", {}).values()) | {
                        decision[k] for k in ("default", "escalate") if decision.get(k)
                    }
                    route_on = decision.get("route_on")
                    valid_choices = set(decision.get("routes", {}).keys()) | targets
                    if route_on and route_on in decision.get("questions", {}):
                        criteria = decision["questions"][route_on].get("criteria", {})
                        if isinstance(criteria, dict):
                            valid_choices |= set(criteria.keys())
                    if choice not in valid_choices:
                        raise ValueError("Choice edges must name an option of their source decision")
                elif choice not in decision.get("options", {}):
                    raise ValueError("Choice edges must name an option of their source decision")
                normalized_edge["choice"] = choice
            normalized_edges.append(normalized_edge)
        if any(not parents for parents in incoming.values()):
            raise ValueError("Every node needs an incoming edge; connect entry nodes from START")
        visited = {"START"}
        while pending := [
            identity
            for identity, parents in incoming.items()
            if identity not in visited and all(parent in visited for parent in parents)
        ]:
            visited.update(pending)
        if visited != identities | {"START"}:
            raise ValueError("Graph contains a cycle or unreachable nodes")
        result = {"nodes": normalized, "edges": normalized_edges}
        StudioNodeTypes(self.studio).validate_gates(result)
        return result

    async def execute(self, run_id, payload, document=None):
        return await self.structured.execute(run_id, payload, document)

    @staticmethod
    def output(graph, outputs):
        return "\n\n".join(
            f"{node['name']}\n{outputs[node['id']]}"
            for node in graph["nodes"]
            if node["id"] in outputs
        )

    def resume(self, run_id, decision, *, checkpoint=None):
        from nexus.core.studio_experiments import checkpoint_id

        identity = checkpoint_id(self.studio, run_id)
        path = self.studio._path("graph-runs", identity)
        if self.studio._path("yaml-runs", identity).exists() and not path.exists():
            return self.studio.legacy.resume(run_id, decision, checkpoint=checkpoint)
        return self.structured.resume(run_id, decision, checkpoint=checkpoint)
