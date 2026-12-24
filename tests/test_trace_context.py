from nexus.core.trace_context import (
    current_span,
    current_trace_id,
    inject_headers,
    parse_traceparent,
    trace_span,
)

VALID = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"


def test_parse_valid_and_invalid():
    span = parse_traceparent(VALID)
    assert span.trace_id == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert span.span_id == "00f067aa0ba902b7" and span.sampled
    for bad in (None, "", "garbage", "ff-" + VALID[3:], "00-" + "0" * 32 + "-00f067aa0ba902b7-01",
                "00-4bf92f3577b34da6a3ce929d0e0e4736-" + "0" * 16 + "-01"):
        assert parse_traceparent(bad) is None


def test_trace_span_continues_incoming_trace():
    with trace_span(traceparent=VALID) as span:
        assert span.trace_id == "4bf92f3577b34da6a3ce929d0e0e4736"
        assert span.parent_span_id == "00f067aa0ba902b7"
        assert span.span_id != "00f067aa0ba902b7"
        assert current_trace_id() == span.trace_id
    assert current_span() is None


def test_nested_spans_share_trace_and_restore():
    with trace_span() as outer:
        with trace_span() as inner:
            assert inner.trace_id == outer.trace_id
            assert inner.parent_span_id == outer.span_id
        assert current_span() == outer


def test_inject_headers():
    assert inject_headers({}) == {}
    with trace_span(traceparent=VALID) as span:
        headers = inject_headers({"a": "b"})
    assert headers["traceparent"] == span.traceparent
    assert headers["traceparent"].startswith("00-4bf92f3577b34da6a3ce929d0e0e4736-")


def test_linkedin_headers_carry_traceparent():
    from nexus.connectors.linkedin import LinkedInClient

    assert "traceparent" not in LinkedInClient("t").build_headers()
    with trace_span() as span:
        assert LinkedInClient("t").build_headers()["traceparent"] == span.traceparent


def test_completion_comment_stamps_trace_id_and_run_as():
    from nexus.core.completion import CompletionSummary, build_completion_comment

    plain = build_completion_comment(CompletionSummary(agent_type="dev", summary="done"))
    assert "**Trace ID:**" not in plain
    assert "**Run As:**" not in plain

    explicit = build_completion_comment(
        CompletionSummary(agent_type="dev", summary="done", trace_id="abc123", run_as="agent-1")
    )
    assert "**Trace ID:** `abc123`" in explicit
    assert "**Run As:** `agent-1`" in explicit

    with trace_span(traceparent=VALID) as span:
        implicit = build_completion_comment(CompletionSummary(agent_type="dev", summary="done"))
    assert f"**Trace ID:** `{span.trace_id}`" in implicit
