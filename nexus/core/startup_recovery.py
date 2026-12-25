"""Startup reconciliation helpers extracted from inbox_processor."""

import asyncio
import json
import os
from collections.abc import Callable
from typing import Any

from nexus.core.openclaw_affinity_state import (
    OpenClawAffinityStateStore,
    scan_and_repair_affinity_state,
)

_INSTRUCTION_TEMPLATE_MARKERS = (
    "<agent_type from workflow steps",
    "<step name>",
    "<finding 1>",
    "<finding 2>",
    "<one-line summary of what you did>",
    "@<display name>",
)


def _looks_like_instruction_template(value: Any) -> bool:
    text = str(value or "").strip().lower()
    if not text:
        return False
    if "<" in text and ">" in text:
        return True
    return any(marker in text for marker in _INSTRUCTION_TEMPLATE_MARKERS)


def build_startup_workflow_payload_loader(
    *,
    db_only_task_mode,
    get_storage_backend,
    logger,
    nexus_core_storage_dir: str,
):
    def _load_startup_workflow_payload(workflow_id: str) -> dict[str, Any] | None:
        if db_only_task_mode():
            try:
                storage = get_storage_backend()
                workflow = asyncio.run(storage.load_workflow(str(workflow_id)))
            except Exception as exc:
                logger.debug(
                    "Startup reconciliation could not load workflow %s from storage: %s",
                    workflow_id,
                    exc,
                )
                return None
            if workflow is None:
                return None
            steps_payload = []
            for step in getattr(workflow, "steps", []) or []:
                agent = getattr(step, "agent", None)
                steps_payload.append(
                    {
                        "step_num": int(getattr(step, "step_num", 0) or 0),
                        "name": str(getattr(step, "name", "") or ""),
                        "status": str(
                            getattr(
                                getattr(step, "status", None),
                                "value",
                                getattr(step, "status", ""),
                            )
                            or ""
                        ),
                        "agent": {
                            "name": str(getattr(agent, "name", "") or ""),
                            "display_name": str(getattr(agent, "display_name", "") or ""),
                        },
                    }
                )
            return {
                "state": str(
                    getattr(
                        getattr(workflow, "state", None), "value", getattr(workflow, "state", "")
                    )
                    or ""
                ),
                "steps": steps_payload,
                "metadata": getattr(workflow, "metadata", {}) or {},
            }

        wf_file = os.path.join(nexus_core_storage_dir, "workflows", f"{workflow_id}.json")
        try:
            with open(wf_file, encoding="utf-8") as handle:
                payload = json.load(handle)
        except Exception:
            return None
        return payload if isinstance(payload, dict) else None

    return _load_startup_workflow_payload


def reconcile_openclaw_affinity_on_startup(
    *,
    logger,
    emit_alert: Callable[..., Any],
    get_workflow_state_mappings: Callable[[], dict[str, Any]],
    nexus_core_storage_dir: str | None = None,
) -> None:
    """Repair missing persisted OpenClaw affinity state from workflow mappings."""
    try:
        repaired = scan_and_repair_affinity_state(
            workflow_mappings=get_workflow_state_mappings() or {},
            store=OpenClawAffinityStateStore(base_dir=nexus_core_storage_dir) if nexus_core_storage_dir else None,
        )
    except Exception as exc:
        logger.debug("OpenClaw affinity startup reconciliation failed: %s", exc)
        return

    for record in repaired:
        emit_alert(
            (
                f"ℹ️ Restored OpenClaw affinity for workflow `{record.workflow_id}`"
                f" (issue #{record.issue_number or 'n/a'}, session `{record.session_key or 'n/a'}`)"
            ),
            severity="info",
            source="openclaw-affinity-startup",
            workflow_id=record.workflow_id,
            issue_number=record.issue_number or None,
            project_key=record.project_key or None,
        )


def reconcile_completion_signals_on_startup(
    *,
    logger,
    emit_alert: Callable[..., Any],
    get_workflow_state_mappings: Callable[[], dict[str, Any]],
    nexus_core_storage_dir: str | None,
    load_workflow_payload: Callable[[str], dict[str, Any] | None] | None = None,
    normalize_agent_reference: Callable[[str], str],
    extract_repo_from_issue_url: Callable[[str], str],
    read_latest_local_completion: Callable[[str], dict[str, Any] | None],
    read_latest_structured_comment: Callable[[str, str, str], dict[str, Any] | None],
    is_terminal_agent_reference: Callable[[str], bool],
) -> None:
    """Audit workflow/comment/local completion alignment and alert on drift.

    This only reports. It never completes a step, starts an agent or rewrites a completion.
    """
    mappings = get_workflow_state_mappings()
    if not mappings:
        return

    for issue_num, workflow_id in mappings.items():
        payload: dict[str, Any] | None = None
        if load_workflow_payload is not None:
            try:
                candidate = load_workflow_payload(str(workflow_id))
                payload = candidate if isinstance(candidate, dict) else None
            except Exception:
                payload = None
        elif nexus_core_storage_dir:
            wf_file = os.path.join(nexus_core_storage_dir, "workflows", f"{workflow_id}.json")
            try:
                with open(wf_file, encoding="utf-8") as handle:
                    loaded = json.load(handle)
                payload = loaded if isinstance(loaded, dict) else None
            except Exception:
                payload = None

        if not payload:
            continue

        state = str(payload.get("state", "")).strip().lower()
        if state not in {"running", "paused"}:
            continue

        expected_running_agent = ""
        expected_running_step_id = ""
        expected_running_step_num = 0
        for idx, step in enumerate(payload.get("steps", []), start=1):
            if not isinstance(step, dict):
                continue
            if str(step.get("status", "")).strip().lower() != "running":
                continue
            agent = step.get("agent")
            if not isinstance(agent, dict):
                continue
            expected_running_agent = normalize_agent_reference(
                str(agent.get("name") or agent.get("display_name") or "")
            ).lower()
            expected_running_step_id = normalize_agent_reference(str(step.get("name") or "")).lower()
            try:
                expected_running_step_num = int(step.get("step_num", 0) or 0)
            except (TypeError, ValueError):
                expected_running_step_num = 0
            if expected_running_step_num <= 0:
                expected_running_step_num = idx
            if expected_running_agent:
                break

        if not expected_running_agent or not expected_running_step_id or expected_running_step_num <= 0:
            continue

        metadata = payload.get("metadata", {}) if isinstance(payload.get("metadata"), dict) else {}
        issue_url = str(metadata.get("issue_url", "") or "")
        repo = extract_repo_from_issue_url(issue_url)
        project_name = str(metadata.get("project_name", "") or "")

        local_signal = read_latest_local_completion(str(issue_num))
        comment_signal = (
            read_latest_structured_comment(str(issue_num), repo, project_name) if repo else None
        )

        drifts = []
        local_agent = normalize_agent_reference((local_signal or {}).get("agent_type", "")).lower()
        local_next = (local_signal or {}).get("next_agent", "")
        if _looks_like_instruction_template(local_next):
            local_next = ""
        comment_next = (comment_signal or {}).get("next_agent", "")
        if _looks_like_instruction_template(comment_next):
            comment_next = ""

        if local_next and local_next != expected_running_agent:
            drifts.append(f"local next={local_next}")
        if comment_next and comment_next != expected_running_agent:
            drifts.append(f"comment next={comment_next}")
        if local_next and comment_next and local_next != comment_next:
            drifts.append("local/comment disagree")

        if not drifts:
            continue

        emit_alert(
            f"⚠️ Startup routing drift detected for issue #{issue_num}\n"
            f"Workflow RUNNING: `{expected_running_agent}`\n"
            f"Local completion from: `{local_agent or 'n/a'}`\n"
            f"Local completion next: `{local_next or 'n/a'}`\n"
            f"Latest structured comment next: `{comment_next or 'n/a'}`\n\n"
            "No automatic state changes were made. Reconcile manually before /continue.",
            severity="warning",
            source="inbox_processor",
        )
