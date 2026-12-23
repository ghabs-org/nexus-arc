"""Callback and picker handlers extracted from telegram_bot."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from nexus.core.interactive.context import InteractiveContext

from nexus.core.callbacks.callback_inline_service import (
    handle_merge_queue_inline_action,
    parse_inline_action,
)
from nexus.core.callbacks.callback_menu_service import (
    handle_menu_callback as service_menu_callback_handler,
)
from nexus.core.telegram.telegram_router_feedback_service import restore_feedback_prompt


@dataclass
class CallbackHandlerDeps:
    logger: logging.Logger
    prompt_issue_selection: Callable[..., Awaitable[None]]
    dispatch_command: Callable[..., Awaitable[None]]
    get_project_label: Callable[[str], str]
    get_repo: Callable[[str], str]
    get_direct_issue_plugin: Callable[[str], Any]
    get_workflow_state_plugin: Callable[..., Any]
    workflow_state_plugin_kwargs: dict[str, Any]
    action_handlers: dict[str, Callable[..., Awaitable[None]]]
    report_bug_action: Callable[[InteractiveContext, str, str], Awaitable[None]]
    # Final feedback submission (ok, or wrong after the task+model steps).
    # `final` is True only for completed flows; a bare `wrong` must never
    # record directly — it must ask follow-ups first.
    route_feedback_action: Callable[..., Awaitable[None]] | None = None
    requester_context_builder: Callable[[int], dict[str, Any]] | None = None


def _resolve_direct_issue_plugin(
    deps: CallbackHandlerDeps,
    repo: str,
    requester_nexus_id: str | None,
):
    if requester_nexus_id:
        try:
            return deps.get_direct_issue_plugin(repo, requester_nexus_id=requester_nexus_id)
        except TypeError:
            return deps.get_direct_issue_plugin(repo)
    return deps.get_direct_issue_plugin(repo)


async def core_callback_router(ctx: InteractiveContext, deps: CallbackHandlerDeps):
    query = ctx.query
    if query is None:
        return
    data = query.action_data
    monitor_prefixes = (
        "status:",
        "active:",
        "logs:",
        "logsfull:",
        "tail:",
        "fuse:",
    )
    if data.startswith("routefb:"):
        await route_feedback_handler(ctx, deps)
        return
    if data.startswith("pickcmd:"):
        await project_picker_handler(ctx, deps)
    elif (
        data.startswith("pickissue")
        or data.startswith("pickissue_manual:")
        or data.startswith("pickissue_state:")
    ):
        await issue_picker_handler(ctx, deps)
    elif data.startswith("pickmonitor:") or data.startswith(monitor_prefixes):
        await monitor_project_picker_handler(ctx, deps)
    elif data.startswith("flow:close"):
        await flow_close_handler(ctx, deps)
    elif data.startswith("menu:"):
        await menu_callback_handler(ctx, deps)
    elif data == "close":
        await close_flow_handler(ctx, deps)


async def project_picker_handler(ctx: InteractiveContext, deps: CallbackHandlerDeps):
    await ctx.answer_callback_query()
    query = ctx.query
    if query is None:
        return
    query_data = query.action_data

    if not query_data or not query_data.startswith("pickcmd:"):
        return

    _, command, project_key = query_data.split(":", 2)
    ctx.user_state["pending_command"] = command
    ctx.user_state["pending_project"] = project_key

    if command == "agents":
        ctx.user_state.pop("pending_command", None)
        ctx.user_state.pop("pending_project", None)
        await deps.dispatch_command(ctx, command, project_key, "")
        return

    pending_issue = ctx.user_state.get("pending_issue")
    if pending_issue and command != "respond":
        ctx.user_state.pop("pending_issue", None)
        await deps.dispatch_command(ctx, command, project_key, pending_issue)
        return

    if pending_issue and command == "respond":
        await ctx.edit_message_text(
            message_id=query.message_id,
            text=f"Selected {deps.get_project_label(project_key)}. Now send the response message.",
        )
        return

    await deps.prompt_issue_selection(ctx, command, project_key, edit_message=True)


async def issue_picker_handler(ctx: InteractiveContext, deps: CallbackHandlerDeps):
    await ctx.answer_callback_query()
    query = ctx.query
    if query is None:
        return
    query_data = query.action_data

    if not query_data:
        return

    if query_data.startswith("pickissue_manual:"):
        _, command, project_key = query_data.split(":", 2)
        ctx.user_state["pending_command"] = command
        ctx.user_state["pending_project"] = project_key
        await ctx.edit_message_text(
            message_id=query.message_id,
            text=f"Selected {deps.get_project_label(project_key)}. Send the issue number.",
        )
        return

    if query_data.startswith("pickissue_state:"):
        _, issue_state, command, project_key = query_data.split(":", 3)
        await deps.prompt_issue_selection(
            ctx,
            command,
            project_key,
            edit_message=True,
            issue_state=issue_state,
        )
        return

    if not query_data.startswith("pickissue:"):
        return

    _, command, project_key, issue_num = query_data.split(":", 3)
    await ctx.edit_message_text(
        message_id=query.message_id,
        text=ctx.text,
        buttons=[],
    )
    await deps.dispatch_command(ctx, command, project_key, issue_num)


async def monitor_project_picker_handler(ctx: InteractiveContext, deps: CallbackHandlerDeps):
    await ctx.answer_callback_query()
    query = ctx.query
    if query is None:
        return
    query_data = query.action_data

    if not query_data:
        return

    command = ""
    project_key = ""
    extra_args: list[str] = []

    parts = query_data.split(":")
    if query_data.startswith("pickmonitor:"):
        if len(parts) < 3:
            return
        command = parts[1]
        project_key = parts[2]
        extra_args = parts[3:]
    else:
        if len(parts) < 2:
            return
        command = parts[0]
        project_key = parts[1]
        extra_args = parts[2:]

    if command in {"logs", "logsfull", "tail", "fuse"}:
        ctx.user_state["pending_command"] = command
        ctx.user_state["pending_project"] = project_key
        await deps.prompt_issue_selection(ctx, command, project_key, edit_message=True)
        return

    # Check for direct handlers in action_handlers first (status, active, etc.)
    handler = deps.action_handlers.get(command)
    if handler:
        ctx.args = [project_key] + extra_args
        await handler(ctx)
        return

    await ctx.edit_message_text(
        message_id=query.message_id,
        text="Unsupported monitoring command.",
    )


async def close_flow_handler(ctx: InteractiveContext, deps: CallbackHandlerDeps):
    await ctx.answer_callback_query()
    query = ctx.query
    if query is None:
        return
    await ctx.edit_message_text(
        message_id=query.message_id,
        text=ctx.text,
        buttons=[],
    )


async def flow_close_handler(ctx: InteractiveContext, deps: CallbackHandlerDeps):
    await ctx.answer_callback_query()
    query = ctx.query
    if query is None:
        return
    await ctx.edit_message_text(
        message_id=query.message_id,
        text="❌ Cancelled.",
    )


async def menu_callback_handler(ctx: InteractiveContext, deps: CallbackHandlerDeps):
    await service_menu_callback_handler(ctx)


# Model verdict labels for Step 2 of Wrong flow
MODEL_VERDICT_LABELS: dict[str, str] = {
    "too_cheap": "📉 Too cheap",
    "ok": "✅ OK",
    "too_powerful": "📈 Too powerful",
}


def _build_wrong_task_buttons(decision_id: str):
    """Use the same task choices for initial entry and Back navigation."""
    from nexus.adapters.notifications.base import Button  # type: ignore

    buttons = [
        [
            Button("coding", callback_data=f"routefb:wrong_task:{decision_id}:coding"),
            Button("review", callback_data=f"routefb:wrong_task:{decision_id}:code_review"),
        ],
        [
            Button("reasoning", callback_data=f"routefb:wrong_task:{decision_id}:reasoning"),
            Button("chat", callback_data=f"routefb:wrong_task:{decision_id}:general_chat"),
        ],
        [
            Button("summarization", callback_data=f"routefb:wrong_task:{decision_id}:summarization"),
            Button("fast_utility", callback_data=f"routefb:wrong_task:{decision_id}:fast_utility"),
        ],
        [
            Button("long_context", callback_data=f"routefb:wrong_task:{decision_id}:long_context"),
            Button("vision", callback_data=f"routefb:wrong_task:{decision_id}:vision"),
        ],
        [
            Button("⏭ Skip", callback_data=f"routefb:wrong_task:{decision_id}:skip"),
            Button("⬅️ Back", callback_data=f"routefb:back:{decision_id}:initial"),
        ],
    ]
    return buttons


async def route_feedback_handler(ctx: InteractiveContext, deps: CallbackHandlerDeps):
    await ctx.answer_callback_query()
    query = ctx.query
    if query is None or deps.route_feedback_action is None:
        return

    parts = query.action_data.split(":")
    if len(parts) < 3 or parts[0] != "routefb":
        await ctx.edit_message_text(query.message_id, "❌ Invalid routing feedback action.")
        return

    verdict = parts[1]
    decision_id = parts[2].strip()
    if not decision_id:
        await ctx.edit_message_text(query.message_id, "❌ Invalid routing feedback action.")
        return

    # ── Back navigation ──────────────────────────────────────────────────
    if verdict == "back":
        target = parts[3] if len(parts) >= 4 else "initial"
        if target == "initial":
            text, buttons = restore_feedback_prompt(
                user_id=str(ctx.user_id), decision_ref=decision_id
            )
            await ctx.edit_message_text(
                message_id=query.message_id,
                text=text,
                buttons=buttons,
                parse_mode=None,
            )
        elif target == "wrong_task":
            # Show the wrong task selection again
            try:
                buttons = _build_wrong_task_buttons(decision_id)
                await ctx.edit_message_text(
                    message_id=query.message_id,
                    text="❌ Step 1/2 — Which task was it?",
                    buttons=buttons,  # type: ignore
                )
            except Exception:
                await ctx.edit_message_text(
                    message_id=query.message_id,
                    text="❌ Which task was correct? Reply with e.g. `wrong -> reasoning` or `skip`.",
                )
        return

    # ── ✅ Correct ──────────────────────────────────────────────────────
    if verdict == "ok":
        await deps.route_feedback_action(ctx, decision_id, "ok", None, None)
        return

    # ── ❌ Wrong - Step 1/2: ask which task was correct ────────────────
    if verdict == "wrong" and len(parts) == 3:
        try:
            buttons = _build_wrong_task_buttons(decision_id)
            await ctx.edit_message_text(
                message_id=query.message_id,
                text="❌ Step 1/2 — Which task was it?",
                buttons=buttons,  # type: ignore
            )
        except Exception:
            await ctx.edit_message_text(
                message_id=query.message_id,
                text="❌ Which task was correct? Reply with e.g. `wrong -> reasoning` or `skip`.",
            )
        return

    # ── Fix/Task selected (also handles wrong_task from router feedback service) - Step 2/2: ask about model quality ──────────
    if verdict in {"fix", "wrong_task"}:
        if len(parts) < 4:
            await ctx.edit_message_text(query.message_id, "❌ Missing corrected task type.")
            return
        corrected_task = parts[3].strip()
        if corrected_task == "skip":
            corrected_task = None
        # Show model verdict prompt (Step 2/2)
        try:
            from nexus.adapters.notifications.base import Button  # type: ignore

            buttons = [
                [
                    Button("📉 Too cheap", callback_data=f"routefb:wrong_model:{decision_id}:{corrected_task or 'skip'}:too_cheap"),
                    Button("✅ OK", callback_data=f"routefb:wrong_model:{decision_id}:{corrected_task or 'skip'}:ok"),
                    Button("📈 Too powerful", callback_data=f"routefb:wrong_model:{decision_id}:{corrected_task or 'skip'}:too_powerful"),
                ],
                [
                    Button("⬅️ Back", callback_data=f"routefb:back:{decision_id}:wrong_task"),
                    Button("⏭ Skip", callback_data=f"routefb:wrong_model:{decision_id}:{corrected_task or 'skip'}:skip"),
                ],
            ]
            await ctx.edit_message_text(
                message_id=query.message_id,
                text="❌ Step 2/2 — Was the model right?",
                buttons=buttons,  # type: ignore
            )
        except Exception:
            await ctx.edit_message_text(
                message_id=query.message_id,
                text="❌ Step 2/2 — Was the model right? (too cheap / ok / too powerful)",
            )
        return

    # ── Wrong Model verdict selected - submit feedback ─────────────────
    if verdict == "wrong_model":
        if len(parts) < 5:
            await ctx.edit_message_text(query.message_id, "❌ Invalid model verdict.")
            return
        corrected_task = parts[3].strip()
        model_verdict = parts[4].strip()
        if corrected_task == "skip":
            corrected_task = None
        if model_verdict == "skip":
            model_verdict = None
        await deps.route_feedback_action(ctx, decision_id, "wrong", corrected_task, model_verdict)
        return

    await ctx.edit_message_text(query.message_id, "❌ Invalid routing feedback action.")


# Reasons offered after Deny, so the record says why the workflow stopped.
DENY_REASONS: dict[str, str] = {
    "notready": "Not ready yet",
    "changes": "Needs changes",
    "risky": "Too risky",
    "dropped": "No longer needed",
}


def _approver_name(ctx: InteractiveContext, deps: CallbackHandlerDeps) -> str:
    """Who answered: the Nexus account when there is one, else the chat user."""
    if callable(deps.requester_context_builder) and str(ctx.user_id).isdigit():
        try:
            requester = deps.requester_context_builder(int(str(ctx.user_id)))
            nexus_id = str(requester.get("nexus_id") or "").strip()
            if nexus_id:
                return nexus_id
        except Exception as exc:
            deps.logger.warning("Could not resolve the approver's account: %s", exc)
    return f"{ctx.client.name}:{ctx.user_id}"


async def _answer_workflow_approval(
    ctx: InteractiveContext,
    deps: CallbackHandlerDeps,
    *,
    action: str,
    payload: str,
    project: str,
) -> None:
    """Approve or deny the workflow step named by ``<issue>_<step>[_<reason>]``."""
    from nexus.adapters.notifications.base import Button

    message_id = ctx.query.message_id
    issue, _, rest = payload.partition("_")
    step, _, reason_key = rest.partition("_")
    if not step.isdigit():
        await ctx.edit_message_text(
            message_id=message_id, text="❌ This approval request is not valid any more."
        )
        return
    subject = f"step {step} of issue #{issue}"

    if action == "wfdeny" and reason_key not in DENY_REASONS:
        buttons = [
            [Button(label, callback_data=f"wfdeny_{issue}_{step}_{key}|{project}")]
            for key, label in DENY_REASONS.items()
        ]
        buttons.append(
            [Button("✅ Approve instead", callback_data=f"wfapprove_{issue}_{step}|{project}")]
        )
        await ctx.edit_message_text(
            message_id=message_id,
            text=f"❌ Why deny {subject}? This stops the workflow.",
            buttons=buttons,
        )
        return

    try:
        plugin = deps.get_workflow_state_plugin(
            **deps.workflow_state_plugin_kwargs,
            cache_key="workflow:state-engine",
        )
        who = _approver_name(ctx, deps)
        if action == "wfdeny":
            reason = DENY_REASONS[reason_key]
            answered = await plugin.deny_step(issue, who, reason=reason, step_num=int(step))
        else:
            answered = await plugin.approve_step(issue, who, step_num=int(step))
        if not answered:
            await ctx.edit_message_text(
                message_id=message_id,
                text=f"ℹ️ {subject.capitalize()} is not waiting for approval any more.",
            )
            return
        if action == "wfdeny":
            await ctx.edit_message_text(
                message_id=message_id,
                text=f"❌ Denied {subject}: {reason}.\n\nThe workflow has been stopped.",
            )
            return
        status = await plugin.get_workflow_status(issue) or {}
        text = await _launch_approved_step(deps, issue, project, status.get("current_agent_type"))
        await ctx.edit_message_text(
            message_id=message_id, text=f"✅ Approved {subject}.\n\n{text}"
        )
    except Exception as exc:
        deps.logger.exception("Could not answer the approval of %s", subject)
        await ctx.edit_message_text(
            message_id=message_id, text=f"❌ Error answering the approval request: {exc}"
        )


async def _launch_approved_step(
    deps: CallbackHandlerDeps, issue: str, project: str, agent: str | None
) -> str:
    """Start the approved step's agent. The approval stands when the launch fails."""
    from nexus.core.runtime.agent_launcher import launch_next_agent

    pid = tool = None
    try:
        pid, tool = await asyncio.to_thread(
            launch_next_agent,
            issue_number=issue,
            next_agent=agent,
            trigger_source="approval",
            repo_override=deps.get_repo(project),
        )
    except Exception:
        deps.logger.exception("Could not launch %s for approved issue #%s", agent, issue)
    if pid or tool == "duplicate-suppressed":
        return f"`{agent}` is working on it."
    return f"`{agent}` did not start. Use /continue {project} {issue} to start it."


async def inline_keyboard_handler(ctx: InteractiveContext, deps: CallbackHandlerDeps):
    await ctx.answer_callback_query()
    query = ctx.query
    if query is None:
        return
    query_data = query.action_data

    if not query_data:
        return

    parsed = parse_inline_action(query_data)
    if not parsed:
        return
    action, issue_num, project_hint = parsed

    if not project_hint:
        await ctx.edit_message_text(
            message_id=query.message_id,
            text=(
                "❌ This action is missing project context and is no longer supported.\n"
                "Please trigger the latest message/action again."
            ),
        )
        return

    if action == "report_bug":
        await deps.report_bug_action(ctx, issue_num, project_hint)
        return

    deps.logger.info(f"Inline keyboard action: {action} for issue #{issue_num}")

    if action in deps.action_handlers:
        await deps.dispatch_command(ctx, action, project_hint, issue_num)
        return
    elif action in {"mqapprove", "mqretry", "mqmerge"}:
        await handle_merge_queue_inline_action(
            ctx, action=action, issue_num=issue_num, project_hint=project_hint
        )
        return
    elif action == "respond":
        await ctx.edit_message_text(
            message_id=query.message_id,
            text=(
                f"✍️ To respond to issue #{issue_num}, use:\n\n"
                f"`/respond {project_hint} {issue_num} <your message>`\n\n"
                f"Example:\n"
                f"`/respond {project_hint} {issue_num} Approved, proceed with implementation`"
            ),
        )
    elif action == "approve":
        ctx.args = [issue_num]
        await ctx.edit_message_text(
            message_id=query.message_id,
            text=f"✅ Approving implementation for issue #{issue_num}...",
        )

        try:
            requester_nexus_id = None
            if callable(deps.requester_context_builder):
                requester_context = deps.requester_context_builder(int(str(ctx.user_id)))
                requester_nexus_id = str(requester_context.get("nexus_id") or "").strip() or None
            repo = deps.get_repo(project_hint)
            plugin = _resolve_direct_issue_plugin(deps, repo, requester_nexus_id)
            if not plugin or not plugin.add_comment(
                issue_num,
                "✅ Implementation approved. Please proceed.",
            ):
                await ctx.edit_message_text(
                    message_id=query.message_id,
                    text=f"❌ Error approving issue #{issue_num}",
                )
                return
            await ctx.edit_message_text(
                message_id=query.message_id,
                text=(
                    f"✅ Implementation approved for issue #{issue_num}\n\n"
                    f"Agent will continue automatically."
                ),
            )
        except Exception as exc:
            await ctx.edit_message_text(
                message_id=query.message_id,
                text=f"❌ Error approving: {exc}",
            )
    elif action == "reject":
        ctx.args = [issue_num]
        await ctx.edit_message_text(
            message_id=query.message_id,
            text=f"❌ Rejecting implementation for issue #{issue_num}...",
        )

        try:
            requester_nexus_id = None
            if callable(deps.requester_context_builder):
                requester_context = deps.requester_context_builder(int(str(ctx.user_id)))
                requester_nexus_id = str(requester_context.get("nexus_id") or "").strip() or None
            repo = deps.get_repo(project_hint)
            plugin = _resolve_direct_issue_plugin(deps, repo, requester_nexus_id)
            if not plugin or not plugin.add_comment(
                issue_num,
                "❌ Implementation rejected. Please revise.",
            ):
                await ctx.edit_message_text(
                    message_id=query.message_id,
                    text=f"❌ Error rejecting issue #{issue_num}",
                )
                return
            await ctx.edit_message_text(
                message_id=query.message_id,
                text=(
                    f"❌ Implementation rejected for issue #{issue_num}\n\n"
                    f"Agent has been notified."
                ),
            )
        except Exception as exc:
            await ctx.edit_message_text(
                message_id=query.message_id,
                text=f"❌ Error rejecting: {exc}",
            )
    elif action in {"wfapprove", "wfdeny"}:
        await _answer_workflow_approval(
            ctx, deps, action=action, payload=issue_num, project=project_hint
        )
