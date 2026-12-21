"""Read-only planning using saved definitions and operator configuration."""

from nexus.core.studio_activation_setup import local_prerequisites
from nexus.core.studio_connections import READ_ACTIONS


def connector_health(studio, actor):
    items = []
    for record in studio.catalog.list("connectors"):
        if studio.team and not studio.team.visible(record, actor):
            continue
        data = record["data"]
        identity = record["id"]
        issues = []
        if not data.get("enabled"):
            issues.append("Disabled")
        else:
            try:
                issues.extend(
                    local_prerequisites(studio, "connectors:" + identity, record)["issues"]
                )
                if (data.get("auth") or {}).get("type") == "oauth":
                    status = studio.oauth.status(identity, actor)["status"]
                    if status != "connected":
                        issues.append(status)
            except (ValueError, KeyError, PermissionError, OSError):
                issues.append("Setup unavailable")
        item = {"id": identity, "name": record["name"], "issues": issues}
        if not studio.team or actor and actor.get("role") == "owner" and not actor.get("token_id"):
            from nexus.core.studio_resource_health import probe_action

            path = studio._path("connector-watches", identity)
            with studio.lock:
                watch = studio._read(path) if path.exists() else {}
            if data.get("enabled") and probe_action("connectors:" + identity, record):
                item.update(
                    action=probe_action("connectors:" + identity, record),
                    revision=record["revision"],
                )
            if watch:
                item.update(
                    status=watch["status"] if watch["revision"] == record["revision"] else "stale",
                    watching=watch["watch"],
                    checked=watch["checked"],
                )
        items.append(item)
    return {"items": items}


def simulate(studio, identity, actor):
    document = studio.definition("workflows", identity)
    report = studio.validate_workflow(identity)
    rules = studio.notifications.overview()["rules"]
    health = {r["id"]: r["issues"] for r in connector_health(studio, actor)["items"]}
    plan = []
    seen = {identity}

    def visit(graph, prefix):
        for node in graph.get("nodes", []):
            key = prefix + str(node.get("id", len(plan) + 1))
            kind = node.get("kind", "agent")
            reason = "Would run " + kind
            if kind == "notify":
                match = next(
                    (
                        r
                        for r in rules
                        if r["workflow_id"] == identity
                        and r["id"] == node["notification_rule"]
                        and r["ready"]
                    ),
                    None,
                )
                reason = (
                    "At run end · " + match["mode"]
                    if match
                    else "Blocked · notification rule unavailable"
                )
            elif kind == "integration":
                issues = health.get(node["connector_id"], ["Unavailable"])
                reason = (
                    ("Read" if node["action"] in READ_ACTIONS else "Approval required for write")
                    + " · "
                    + node["action"]
                )
                if issues:
                    reason = "Blocked · " + ", ".join(issues)
            elif kind in ("approval", "input"):
                reason = "Pause for " + kind
            elif kind in ("decision", "switch"):
                reason = "Branch depends on runtime input"
            elif kind == "tool":
                reason = "Tool · " + node["tool_id"] + " · verify side effects"
            plan.append({"id": key, "reason": reason})
            if kind in ("map", "loop"):
                visit(node["body"], key + "/")
            if kind == "workflow" and node["workflow_id"] not in seen:
                seen.add(node["workflow_id"])
                visit(studio.definition("workflows", node["workflow_id"])["graph"], key + "/")
        for field in ("on_success", "on_error"):
            if graph.get(field):
                visit(graph[field], prefix + field + "/")
        for index, handler in enumerate(graph.get("interop_exit_handlers", [])):
            visit(handler["body"], prefix + f"exit-{index}/")

    visit(document.get("graph") or {"nodes": document.get("steps", [])}, "")
    return {**report, "plan": plan, "limits": studio.run_limits}


def rehearse(studio, identity, actor, data):
    """Evaluate native control flow on sample data. Never dispatch a node or persist a run."""
    import json

    from nexus.core.studio_workflow_v2 import condition, resolve, validate_schema

    if studio.team:
        studio.team.assert_execution(actor["nexus_id"])
    studio.resource_lifecycle.assert_launch("workflows:" + identity)
    sample = data.get("input", "")
    mocks = data.get("outputs", {})
    if not isinstance(mocks, dict) or len(json.dumps([sample, mocks])) > 65536:
        raise ValueError("Provide sample input and a step output object within 64 KiB")
    document = studio.definition("workflows", identity)
    graph = document.get("graph", {})
    rows = []
    if not graph:
        from nexus.core.studio_workflow_v2 import steps_workflow_to_graph_v2

        try:
            graph = steps_workflow_to_graph_v2(document)["graph"]
        except ValueError as exc:
            report = simulate(studio, identity, actor)
            return {"steps": report["plan"], "status": f"Static validation only. {exc}"}
    if graph.get("version") == 2:
        snapshots = {
            v["id"]: v["document"] for v in studio.definitions("workflows") if v.get("document")
        }
        root, targets = studio.graph.structured.prepare(
            graph,
            {
                "workflow_id": identity,
                "workflow_input": sample,
                "task": "",
                "workflow_snapshots": snapshots,
            },
        )
    else:
        root, targets = studio.graph.validate(graph), {}
    ceiling = min(500, studio.workflow_limits["node_instances"])
    remaining = 524288
    calls = 0

    class SimulationPauseError(Exception):
        pass

    def execute(part, ctx, prefix):
        nonlocal remaining, calls
        if part.get("mapping_language") == "interop-template/v1":
            raise SimulationPauseError(
                "Imported template requires runtime mapping. Review the static plan"
            )
        validate_schema(part.get("input_schema"), ctx["input"])
        outputs = {}
        done = set()
        ctx = {**ctx, "nodes": outputs, "_mapping_language": part.get("mapping_language")}
        pending = {n["id"]: n for n in part["nodes"]}
        incoming_by_id = {name: [] for name in pending}
        origins = pending.copy()
        for edge in part["edges"]:
            if edge["target"] in incoming_by_id:
                incoming_by_id[edge["target"]].append(edge)
        while pending:
            before = len(pending)
            for name, node in list(pending.items()):
                incoming = incoming_by_id[name]
                if any(e["source"] != "START" and e["source"] not in done for e in incoming):
                    continue
                if len(rows) >= ceiling:
                    raise SimulationPauseError("Simulation node limit reached")
                key = prefix + name
                kind = node["kind"]
                row = {"id": key, "reason": kind}
                rows.append(row)
                del pending[name]
                done.add(name)

                def active(edge, target=name):
                    source = edge["source"]
                    if source == "START":
                        return True
                    if source not in outputs:
                        return False
                    value = outputs[source]
                    if edge.get("choice"):
                        origin = origins[source]
                        field = "choice"
                        if origin.get("decision", {}).get("format") == "nexus-typed-decision/v1":
                            field = (
                                "selected_branch"
                                if origin["decision"].get("escalate") == target
                                else "routed_branch"
                            )
                        elif origin.get("result_mode") == "interop":
                            field = "selected_branch"
                        if isinstance(value, str):
                            try:
                                value = json.loads(value)
                            except ValueError:
                                return False
                        return isinstance(value, dict) and value.get(field) == edge["choice"]
                    return (
                        not edge.get("contains")
                        or edge["contains"].casefold() in str(value).casefold()
                    )

                routes = [e for e in incoming if e.get("choice")]
                typed = any(
                    origins.get(e["source"], {}).get("decision", {}).get("format")
                    == "nexus-typed-decision/v1"
                    for e in routes
                )
                if (
                    (typed and not all(map(active, routes)))
                    or (incoming and not any(map(active, incoming)))
                    or ("when" in node and not condition(node["when"], ctx))
                ):
                    row["reason"] = "Skipped by branch"
                    continue
                local = {**ctx, "input": resolve(node.get("input", {"ref": "input"}), ctx)}
                validate_schema(node.get("input_schema"), local["input"])
                if kind == "switch":
                    choice = next(
                        (c["value"] for c in node["cases"] if condition(c["condition"], local)),
                        node.get("default"),
                    )
                    value = resolve(choice, local)
                elif kind == "map":
                    items = resolve(node["items"], local)
                    if not isinstance(items, list) or len(items) > node["max_items"]:
                        raise ValueError("Map input exceeds its item policy")
                    value = [
                        execute(
                            node["body"],
                            {**local, "input": item, "item": item, "index": i},
                            f"{key}/{i}/",
                        )
                        for i, item in enumerate(items)
                    ]
                elif kind == "loop":
                    value = None
                    for i in range(node["max_iterations"]):
                        value = execute(
                            node["body"],
                            {**local, "previous": value, "iteration": i},
                            f"{key}/{i}/",
                        )
                        if not condition(
                            node["condition"], {**local, "iteration": i, "result": value}
                        ):
                            break
                    else:
                        raise SimulationPauseError("Loop condition still true at its limit")
                elif kind == "workflow":
                    value = execute(targets[node["workflow_id"]]["graph"], local, key + "/")
                elif kind == "delay":
                    if node["delay_seconds"] > studio.run_limits.get("seconds", float("inf")):
                        raise SimulationPauseError("This delay alone exceeds the run time budget")
                    value = f"Waited {node['delay_seconds']} seconds"
                elif kind == "notify":
                    value = {"notification_rule": node["notification_rule"], "status": "recorded"}
                    row["reason"] = "Would record notification"
                elif kind == "approval":
                    if mocks.get(key) is not True:
                        raise SimulationPauseError(
                            "Approval required. Use true as a simulated approval for " + key
                        )
                    row["reason"] = "Simulated approval"
                    value = {"approved": True}
                else:
                    if kind == "integration":
                        studio.resource_lifecycle.assert_launch(
                            "connectors:" + node["connector_id"]
                        )
                        connector = studio.catalog.get("connectors", node["connector_id"])["data"]
                        if not connector.get("enabled") or node["action"] not in connector.get(
                            "actions", []
                        ):
                            raise SimulationPauseError("Connector or action disabled")
                        args = resolve(node.get("arguments", {}), local)
                        if not isinstance(args, dict) or len(json.dumps(args)) > 64000:
                            raise ValueError("Invalid integration arguments")
                        row["reason"] = (
                            ("Read" if node["action"] in READ_ACTIONS else "Approved write")
                            + " · "
                            + node["action"]
                        )
                    if kind == "agent":
                        calls += 1
                        if calls > studio.run_limits.get("calls", ceiling):
                            raise SimulationPauseError("Provider call limit would be exceeded")
                    if kind == "tool":
                        resolve(node.get("args", []), local)
                        resolve(node.get("kwargs", {}), local)
                    if key not in mocks:
                        raise SimulationPauseError("Supply a sample output for " + key)
                    value = mocks[key]
                    row["reason"] += " · simulated"
                validate_schema(node.get("output_schema"), value)
                encoded = json.dumps(value)
                remaining -= len(encoded)
                if remaining < 0:
                    raise SimulationPauseError("Simulation output limit reached")
                row["preview"] = encoded[:500]
                outputs[name] = value
            if len(pending) == before:
                raise ValueError("Simulation stalled")
        result = resolve(part.get("output_mapping", {"ref": "nodes"}), ctx)
        validate_schema(part.get("output_schema"), result)
        return result

    try:
        output = execute(root, {"input": sample}, "")
        return {"steps": rows, "status": "Simulated", "output": json.dumps(output)[:2000]}
    except SimulationPauseError as pause:
        return {"steps": rows, "status": str(pause)}
