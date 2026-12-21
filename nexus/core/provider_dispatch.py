"""Shared async provider dispatch and fallback execution core.

Used by both Nexus Studio (``StudioService._invoke``) and the ARC framework
``AIOrchestrator`` so fallback sequencing, availability checks, rate-limit
handling, and attempt recording live in one place.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any


def attempt_record(provider: str, model: str | None, reason: str) -> dict[str, str | None]:
    """Build a structured record for a skipped or failed provider attempt."""
    return {"provider": provider, "model": model, "reason": reason}


@dataclass
class DispatchOutcome:
    """Result returned by :func:`dispatch_with_fallback`."""

    result: Any = None
    used: tuple[str, str | None] | None = None
    attempts: list[dict[str, str]] = field(default_factory=list)
    executed: bool = False
    last_error: str | None = None


async def dispatch_with_fallback(
    plan: Sequence[tuple[str, str | None]],
    *,
    resolve_provider: Callable[[str, str | None], Any],
    invoke_provider: Callable[[Any, str, str | None], Any],
    fallback_enabled: bool = True,
    fallback_on_limit: bool = True,
    fallback_on_error: bool = False,
    availability_timeout: float | None = None,
    readiness_check: Callable | None = None,
    on_limit: Callable[[str], Any] | None = None,
    on_error: Callable[[str, str | None, Exception], Any] | None = None,
    state: dict[str, Any] | None = None,
) -> DispatchOutcome:
    """Execute ``plan`` in order with shared availability and fallback rules.

    When ``state`` is supplied, ``used``, ``attempts``, ``result``, ``executed``,
    and ``last_error`` are updated in-place as each candidate runs so callers can
    inspect live progress inside ``finally:`` blocks even on cancellation or error.
    """
    from nexus.core.studio_workflow_retry import ProviderLimitError

    attempts: list[dict[str, str]] = []
    outcome = DispatchOutcome(attempts=attempts)
    if state is not None:
        state.update(
            result=None,
            used=None,
            attempts=attempts,
            executed=False,
            last_error=None,
        )

    def _sync() -> None:
        if state is not None:
            state["result"] = outcome.result
            state["used"] = outcome.used
            state["executed"] = outcome.executed
            state["last_error"] = outcome.last_error

    for index, (provider_name, candidate_model) in enumerate(plan):
        try:
            provider = resolve_provider(provider_name, candidate_model)
            if inspect.isawaitable(provider):
                provider = await provider
        except (ValueError, PermissionError):
            if len(plan) == 1 or not fallback_enabled:
                raise
            attempts.append(attempt_record(provider_name, candidate_model, "unavailable"))
            continue

        try:
            if readiness_check and fallback_enabled and index + 1 < len(plan):
                ready = await readiness_check(provider_name, provider)
            else:
                check = provider.check_availability()
                ready = (
                    await asyncio.wait_for(check, availability_timeout)
                    if availability_timeout
                    else await check
                )
        except (TimeoutError, ConnectionError, OSError) as exc:
            if not availability_timeout or not fallback_enabled or index + 1 == len(plan):
                raise
            attempts.append(
                attempt_record(
                    provider_name,
                    candidate_model,
                    "probe timeout" if isinstance(exc, TimeoutError) else "connection failed",
                )
            )
            continue
        if not ready:
            attempts.append(attempt_record(provider_name, candidate_model, "not ready"))
            continue

        outcome.used = (provider_name, candidate_model)
        outcome.executed = True
        _sync()

        try:
            result = await invoke_provider(provider, provider_name, candidate_model)
        except ProviderLimitError:
            attempts.append(attempt_record(provider_name, candidate_model, "limit"))
            if on_limit is not None:
                hook = on_limit(provider_name)
                if inspect.isawaitable(hook):
                    await hook
            if fallback_on_limit and fallback_enabled and index + 1 < len(plan):
                continue
            raise
        except Exception as exc:
            if on_error is not None:
                hook = on_error(provider_name, candidate_model, exc)
                if inspect.isawaitable(hook):
                    await hook
            if fallback_on_error and fallback_enabled:
                outcome.last_error = str(exc)
                attempts.append(attempt_record(provider_name, candidate_model, "error"))
                _sync()
                continue
            raise

        outcome.result = result
        _sync()
        if hasattr(result, "success") and not result.success:
            outcome.last_error = getattr(result, "error", None)
            _sync()
            if fallback_on_error and fallback_enabled:
                outcome.result = None
                attempts.append(attempt_record(provider_name, candidate_model, "failed"))
                _sync()
                continue
            return outcome

        return outcome

    return outcome
