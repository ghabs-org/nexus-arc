"""Re-run one step of a finished workflow run as a new run, optionally with extra input.

Steps that are not re-run reuse the source run's saved outputs; the source run is
never changed. YAML runs re-run in order; graph runs re-run the chosen node and, when
continuing, every node downstream of it.
"""

from __future__ import annotations

from copy import deepcopy

MODES = {"continue", "only"}
NOTE_LIMIT = 4000


class StudioStepRerun:
    def __init__(self, studio):
        self.studio = studio

    def source(self, run_id, actor):
        studio = self.studio
        run = studio.collaboration.owned(studio.run(run_id), actor)
        for kind in ("yaml", "graph"):
            path = studio._path(f"{kind}-runs", run_id)
            if path.exists():
                return run, studio._read(path), kind
        return run, None, None

    @staticmethod
    def graph_key(state, identity):
        return ("root/" if state["graph"].get("version") == 2 else "") + identity

    def describe(self, run_id, actor=None):
        studio = self.studio
        with studio.lock:
            run, state, kind = self.source(run_id, actor)
            blocked = ""
            if run["kind"] != "workflow":
                blocked = "Only workflow runs have steps to re-run."
            elif run["status"] not in {"completed", "failed", "cancelled", "interrupted"}:
                blocked = "Wait for this run to finish before re-running a step."
            elif state is None:
                blocked = "Step re-run needs a saved workflow run; this run has none."
            elif studio.team and (not actor or actor["nexus_id"] != run.get("requester_nexus_id")):
                blocked = "Only the account that started this run can re-run its steps."
            elif studio.team and actor["role"] == "viewer":
                blocked = "Execution access is required to re-run a step."
            elif kind == "yaml" and any(
                step.get("parallel") or step.get("parallel_with")
                for step in self.document_steps(state)
            ):
                blocked = "Step re-run is not available for workflows with parallel steps yet."
            steps = []
            if state is not None:
                for node in state.get("graph", {}).get("nodes", []):
                    key = self.graph_key(state, node["id"]) if kind == "graph" else node["id"]
                    failure = state.get("failed_nodes", {}).get("root") == node["id"]
                    steps.append(
                        {
                            "id": node["id"],
                            "name": node.get("name", node["id"]),
                            "kind": node.get("kind", "agent"),
                            "status": "failed"
                            if failure
                            else state.get("nodes", {}).get(key, "not run"),
                            "has_output": key in state.get("outputs", {}),
                        }
                    )
            if not blocked:
                for step in steps:
                    key = self.graph_key(state, step["id"]) if kind == "graph" else step["id"]
                    step["output_preview"] = str(state.get("outputs", {}).get(key, ""))[:2000]
                    if key in state.get("input_previews", {}):
                        step["input_preview"] = state["input_previews"][key]
                    step["route"] = str(state.get("decision_routes", {}).get(key, ""))[:200]
                    step["dependencies"] = [
                        edge["source"]
                        for edge in state["graph"].get("edges", [])
                        if edge["target"] == step["id"]
                    ]
            effects = [
                row
                for row in studio.records("integration-effects", limit=None)
                if row.get("run_id") == run_id
            ]
            if any(row.get("status") not in {"completed", "reviewed-retry"} for row in effects):
                blocked = (
                    "Review the uncertain external action under Workspace tools before re-running."
                )
            return {
                "run_id": run_id,
                "format": kind,
                "can_rerun": not blocked and bool(steps),
                "blocked_reason": blocked,
                "steps": steps,
                "requires_effect_review": bool(effects)
                or any(step["kind"] == "tool" for step in steps),
            }

    @staticmethod
    def document_steps(state):
        snapshot = state.get("payload", {}).get("workflow_snapshot") or {}
        document = snapshot.get("document", snapshot)
        return document.get("steps", []) if isinstance(document, dict) else []

    def queue(self, run_id, data, actor=None):
        studio = self.studio
        step_id, mode = data.get("step_id"), data.get("mode", "continue")
        note = data.get("note", "")
        if mode not in MODES:
            raise ValueError("Choose to continue the workflow or re-run only this step.")
        if not isinstance(note, str) or len(note) > NOTE_LIMIT:
            raise ValueError(f"Extra input must be text up to {NOTE_LIMIT} characters.")
        if "confirm_effects" in data and type(data["confirm_effects"]) is not bool:
            raise ValueError("Effect review confirmation must be true or false.")
        plan = self.describe(run_id, actor)
        if not plan["can_rerun"]:
            raise ValueError(plan["blocked_reason"])
        index = next((i for i, s in enumerate(plan["steps"]) if s["id"] == step_id), None)
        if index is None:
            raise ValueError("Choose a step from this run.")
        run, state, kind = self.source(run_id, actor)
        if kind == "graph":
            studio.notifications.validate(state["workflow_id"], {"graph": state["graph"]})
            again = {step_id} | (set() if mode == "only" else self.downstream(state, step_id))
            reused = [s for s in plan["steps"] if s["id"] not in again]
            if note.strip() and plan["steps"][index]["kind"] != "agent":
                raise ValueError("Extra input can only be added to an agent step.")
            current = studio.definition("workflows", state["workflow_id"]).get("graph") or {}
            if current.get("version") != state["graph"].get("version"):
                raise ValueError(
                    "This workflow changed format since the source run; start a new run instead."
                )
        else:
            reused = plan["steps"][:index] + (plan["steps"][index + 1 :] if mode == "only" else [])
        # Reused outputs stand in for executed steps, so every reused step needs one
        # (a graph step the source run skipped stays skipped).
        missing = [
            step["name"]
            for step in reused
            if not step["has_output"] and not (kind == "graph" and step["status"] == "skipped")
        ]
        if missing:
            raise ValueError(
                "These steps have no saved output to reuse: "
                + ", ".join(missing)
                + ". Re-run an earlier step or continue the workflow instead."
            )
        if plan["requires_effect_review"] and data.get("confirm_effects") is not True:
            raise ValueError(
                "This run recorded external actions. Confirm that repeating its steps is safe."
            )
        saved = state["payload"]
        payload = {
            key: saved[key]
            for key in (
                "task",
                "provider",
                "model",
                "effort",
                "requester_nexus_id",
                "workflow_input",
            )
            if key in saved
        }
        if saved.get("artifact_refs"):
            refs = [{"id": r["id"], "revision": r["revision"]} for r in saved["artifact_refs"]]
            payload.update(artifact_refs=refs, artifact_ids=[r["id"] for r in refs])
        if actor:
            payload["requester_nexus_id"] = actor["nexus_id"]
        payload.update(kind="workflow", workflow_id=state["workflow_id"])
        if kind == "graph":
            step_rerun = {
                "format": "graph",
                "source_run_id": run_id,
                "step_id": step_id,
                "rerun": sorted(again),
                "note": note.strip(),
            }
        else:
            step_rerun = {
                "source_run_id": run_id,
                "step_num": index + 1,
                "mode": mode,
                "note": note.strip(),
                "names": [step["name"] for step in plan["steps"]],
            }
        if data.get("idempotency_key"):
            payload["idempotency_key"] = data["idempotency_key"]
        queued = studio.start_run(payload, step_rerun=step_rerun)
        rerun_of = {
            "run_id": run_id,
            "step_id": step_id,
            "step_name": plan["steps"][index]["name"],
            "mode": mode,
            "note": note.strip(),
        }
        studio._update_run(queued["id"], rerun_of=rerun_of)
        return {**queued, "rerun_of": rerun_of}

    @staticmethod
    def downstream(state, step_id):
        """Every node reachable from the chosen one through the run's edges."""
        children = {}
        for edge in state["graph"].get("edges", []):
            children.setdefault(edge["source"], set()).add(edge["target"])
        for node in state["graph"]["nodes"]:
            for dependency in node.get("depends_on", []):
                children.setdefault(dependency, set()).add(node["id"])
        found, pending = set(), [step_id]
        while pending:
            for child in children.get(pending.pop(), ()):
                if child not in found:
                    found.add(child)
                    pending.append(child)
        return found

    def seed_graph(self, run_id, payload):
        """The new run's graph state: reused nodes keep the source run's saved results.

        Only node results carry over; the source run's failures, retries and
        cancellation do not. The graph is the one the source run used; agents are
        their current versions, as in a YAML re-run.
        """
        rerun = payload.get("_step_rerun")
        if not rerun or rerun.get("format") != "graph":
            return None
        source = self.studio._read(self.studio._path("graph-runs", rerun["source_run_id"]))
        graph = deepcopy(source["graph"])
        again = set(rerun["rerun"])
        keep = [self.graph_key(source, n["id"]) for n in graph["nodes"] if n["id"] not in again]

        def kept(values):
            return {
                key: value
                for key, value in values.items()
                if any(key == k or key.startswith(k + "/") for k in keep)
            }

        note = rerun.get("note")
        if note:
            node = next(n for n in graph["nodes"] if n["id"] == rerun["step_id"])
            if graph.get("version") != 2:  # version 1 renders prompts with str.format
                note = note.replace("{", "{{").replace("}", "}}")
            node["prompt"] = (
                node.get("prompt", "{task}") + "\n\nAdditional input for this re-run:\n" + note
            )
        # The new run's own payload (current agents, requester); nested workflows stay
        # as the source run's graph used them.
        saved = {key: value for key, value in payload.items() if key != "_step_rerun"}
        if "workflow_snapshots" in source["payload"]:
            saved["workflow_snapshots"] = source["payload"]["workflow_snapshots"]
        state = {
            "id": run_id,
            "graph": graph,
            "workflow_id": source["workflow_id"],
            "payload": saved,
            "nodes": kept(source["nodes"]),
            "outputs": kept(source["outputs"]),
        }
        if "limits" in source:
            state["limits"] = source["limits"]
        if graph.get("version") == 2:
            state["started"] = {}
        for field in ("decision_routes", "skip_reasons", "input_previews"):
            if field in source:
                state[field] = kept(source[field])
        return state
