"""Content-free invocation traces and deterministic output guardrails."""

from __future__ import annotations

import asyncio
import time
import uuid


def validate_guardrails(policy):
    if not isinstance(policy, dict) or set(policy) - {"max_output_chars", "forbidden_phrases"}:
        raise ValueError("Guardrails support output character limits and forbidden phrases")
    maximum = policy.get("max_output_chars", 262144)
    phrases = policy.get("forbidden_phrases", [])
    if type(maximum) is not int or not 100 <= maximum <= 262144:
        raise ValueError("Output limit must be between 100 and 262144 characters")
    if (
        not isinstance(phrases, list)
        or len(phrases) > 20
        or any(
            not isinstance(value, str) or not value.strip() or len(value) > 200 for value in phrases
        )
    ):
        raise ValueError("Choose up to twenty nonempty forbidden output phrases")
    return {"max_output_chars": maximum, "forbidden_phrases": phrases}


def check_output(output, policy):
    if not policy:
        return
    if len(output) > policy["max_output_chars"]:
        raise ValueError("Agent output exceeded its configured guardrail limit")
    if any(phrase.casefold() in output.casefold() for phrase in policy["forbidden_phrases"]):
        raise ValueError("Agent output was blocked by its configured phrase guardrail")


def normalize_usage(usage) -> dict:
    """Provider token usage in OpenAI names (prompt/completion/total).

    Claude Code, Antigravity and the Anthropic API report input_tokens/output_tokens;
    Anthropic cache reads/writes count as prompt tokens.
    """
    if not isinstance(usage, dict):
        return {}

    def count(*keys):
        values = [usage[k] for k in keys if type(usage.get(k)) is int and usage[k] >= 0]
        return sum(values) if values else None

    prompt = (
        count("prompt_tokens")
        if "prompt_tokens" in usage
        else count("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    )
    completion = (
        count("completion_tokens") if "completion_tokens" in usage else count("output_tokens")
    )
    total = count("total_tokens")
    if total is None and (prompt is not None or completion is not None):
        total = (prompt or 0) + (completion or 0)
    return {
        key: value
        for key, value in (
            ("prompt_tokens", prompt),
            ("completion_tokens", completion),
            ("total_tokens", total),
        )
        if value is not None
    }


class StudioObservability:
    def __init__(self, studio):
        self.studio = studio

    async def invoke(
        self,
        provider,
        context,
        run_id,
        payload,
        provider_name,
        stream=None,
        parent_id=None,
    ):
        from nexus.core.studio_run_limits import reserve, settle
        from nexus.core.studio_workbench import now

        # Before the call: a reached monthly limit refuses it; running calls finish.
        self.studio.spend_limits.check(payload.get("requester_nexus_id"))
        policy = getattr(self.studio, "run_limits", {})
        metered = policy.keys() & {"seconds", "calls", "tokens", "usd"}
        timeout = reserve(self.studio, run_id, policy) if metered else None
        effective_parent = (
            parent_id
            or payload.get("parent_id")
            or getattr(context, "parent_id", None)
            or (context.metadata or {}).get("parent_id")
        )
        record = {
            "id": uuid.uuid4().hex,
            "run_id": run_id,
            "owner_id": payload.get("requester_nexus_id"),
            "provider": provider_name,
            "model": context.model_override,
            "agent": context.agent_name,
            "workflow_id": payload.get("workflow_id"),
            "prompt_chars": len(context.prompt),
            "created_at": now(),
        }
        if effective_parent:
            record["parent_id"] = str(effective_parent)
        started = time.monotonic()
        streaming = callable(stream)
        self.studio.execution.record(
            run_id,
            "invocation",
            status="running",
            source_id=record["id"],
            parent_id=record.get("parent_id"),
            agent=record["agent"],
            provider=provider_name,
            model=record["model"],
        )
        if streaming:
            self.studio.conversations.begin(run_id, record["id"])
        result = None
        streamed = [0]

        def delta(text):
            streamed[0] += len(text or "")
            return self.studio.conversations.delta(run_id, text, record["id"])

        try:
            call = stream(context, delta) if streaming else provider.execute_agent(context)
            result = await asyncio.wait_for(call, timeout) if timeout else await call
            record.update(
                status="completed" if result.success else "failed", output_chars=len(result.output)
            )
            usage = normalize_usage((result.metadata or {}).get("usage"))
            if usage:
                record["usage"] = usage
            if result.metadata is None:
                result.metadata = {}
            result.metadata["invocation_id"] = record["id"]
            # Fallback to another provider is only safe while nothing reached the viewer.
            result.metadata["streamed_chars"] = streamed[0]
            return result
        except BaseException:
            record["status"] = "interrupted-or-failed"
            raise
        finally:
            if metered:
                settle(self.studio, record, policy)
            if streaming:
                self.studio.conversations.finish(run_id, record["id"], result)
            record.update(duration_seconds=round(time.monotonic() - started, 3), updated_at=now())
            self.studio._write(self.studio._path("invocation-traces", record["id"]), record)
            self.studio.execution.record(
                run_id,
                "invocation",
                status=record["status"],
                source_id=record["id"],
                parent_id=record.get("parent_id"),
                agent=record["agent"],
                provider=provider_name,
                model=record["model"],
                duration_seconds=record["duration_seconds"],
            )

    def output(self, text, policy, run_id, payload):
        if not policy:
            return
        try:
            check_output(text, policy)
        except ValueError:
            from nexus.core.studio_workbench import now

            record = {
                "id": uuid.uuid4().hex,
                "run_id": run_id,
                "owner_id": payload.get("requester_nexus_id"),
                "status": "blocked",
                "output_chars": len(text),
                "created_at": now(),
            }
            self.studio._write(self.studio._path("guardrail-events", record["id"]), record)
            raise
