"""Minimal W3C Trace Context propagation (no OpenTelemetry SDK dependency).

Use it to carry one trace across bridge requests, workflow steps, connector
calls and audit records:

    with trace_span(traceparent=environ.get("HTTP_TRACEPARENT")) as span:
        ...  # every connector call inside sees current_span()

Outbound HTTP calls should call :func:`inject_headers` so providers and any
OTel collector downstream can join the same trace.

Spec: https://www.w3.org/TR/trace-context/
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Iterator, MutableMapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

TRACEPARENT_HEADER = "traceparent"
_TRACEPARENT_RE = re.compile(r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")
_INVALID_TRACE_ID = "0" * 32
_INVALID_SPAN_ID = "0" * 16


@dataclass(frozen=True)
class SpanContext:
    trace_id: str
    span_id: str
    parent_span_id: str | None = None
    sampled: bool = True

    @property
    def traceparent(self) -> str:
        return f"00-{self.trace_id}-{self.span_id}-{'01' if self.sampled else '00'}"

    def child(self) -> SpanContext:
        return SpanContext(self.trace_id, _new_span_id(), self.span_id, self.sampled)


def _new_trace_id() -> str:
    return secrets.token_hex(16)


def _new_span_id() -> str:
    return secrets.token_hex(8)


def parse_traceparent(value: str | None) -> SpanContext | None:
    """Parse a ``traceparent`` header. Returns ``None`` if absent or invalid."""
    match = _TRACEPARENT_RE.match(str(value or "").strip().lower())
    if not match:
        return None
    version, trace_id, span_id, flags = match.groups()
    if version == "ff" or trace_id == _INVALID_TRACE_ID or span_id == _INVALID_SPAN_ID:
        return None
    return SpanContext(trace_id=trace_id, span_id=span_id, sampled=bool(int(flags, 16) & 1))


_current: ContextVar[SpanContext | None] = ContextVar("nexus_trace_span", default=None)


def current_span() -> SpanContext | None:
    return _current.get()


def current_trace_id() -> str | None:
    span = _current.get()
    return span.trace_id if span else None


@contextmanager
def trace_span(traceparent: str | None = None) -> Iterator[SpanContext]:
    """Open a child span of ``traceparent``, else of the current span, else a new trace."""
    parent = parse_traceparent(traceparent) or _current.get()
    span = parent.child() if parent else SpanContext(_new_trace_id(), _new_span_id())
    token = _current.set(span)
    try:
        yield span
    finally:
        _current.reset(token)


def inject_headers(headers: MutableMapping[str, str]) -> MutableMapping[str, str]:
    """Add ``traceparent`` for the current span, if any. Returns ``headers``."""
    span = _current.get()
    if span is not None:
        headers[TRACEPARENT_HEADER] = span.traceparent
    return headers


__all__ = [
    "TRACEPARENT_HEADER",
    "SpanContext",
    "current_span",
    "current_trace_id",
    "inject_headers",
    "parse_traceparent",
    "trace_span",
]


@contextmanager
def recorded_span(trace_id: str, span_id: str) -> Iterator[SpanContext]:
    """Bind the same span identity used by Studio's persisted OTLP export."""
    parent = current_span()
    span = SpanContext(
        trace_id, span_id, parent.span_id if parent and parent.trace_id == trace_id else None
    )
    token = _current.set(span)
    try:
        yield span
    finally:
        _current.reset(token)
