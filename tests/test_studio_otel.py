import gzip
import http.client
import json
import struct
import threading
from http.server import ThreadingHTTPServer

import pytest

from nexus.core.studio import StudioService
from nexus.studio import make_studio_handler
from tests.test_studio_agent_link import Client

TOKEN = "synthetic-otel-token-local-only-1234"
PATH = "/api/studio/otel/v1/traces"


@pytest.fixture
def otel(tmp_path, monkeypatch):
    monkeypatch.setenv("OTEL_TEST_TOKEN", TOKEN)
    studio = StudioService(tmp_path)
    record = studio.catalog.save(
        "externalagents",
        {
            "name": "Claims",
            "data": {
                "transport": "link",
                "agent": "claims-triage",
                "token_env": "OTEL_TEST_TOKEN",
                "enabled": True,
            },
        },
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_studio_handler(studio, "csrf-test"))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield studio, record, server.server_port
    server.shutdown()
    server.server_close()
    studio.close()


def post(port, body, *, kind="application/json", token=TOKEN, headers=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    data = json.dumps(body).encode() if isinstance(body, dict) else body
    connection.request(
        "POST",
        PATH,
        data,
        {"Content-Type": kind, "Authorization": f"Bearer {token}", **(headers or {})},
    )
    response = connection.getresponse()
    return response.status, response.read()


def attr(key, value):
    kind = "intValue" if isinstance(value, int) else "stringValue"
    return {"key": key, "value": {kind: str(value) if kind == "intValue" else value}}


def span(span_id, name, attrs, *, code=0, trace="ab" * 16):
    return {
        "traceId": trace,
        "spanId": span_id,
        "name": name,
        "startTimeUnixNano": "1700000000000000000",
        "endTimeUnixNano": "1700000001500000000",
        "attributes": [attr(k, v) for k, v in attrs.items()],
        "status": {"code": code},
    }


def export(spans, resource=None):
    return {
        "resourceSpans": [
            {
                "resource": {"attributes": [attr(k, v) for k, v in (resource or {}).items()]},
                "scopeSpans": [{"spans": spans}],
            }
        ]
    }


def chat(run_id=None, span_id="01" * 8, **extra):
    attrs = {
        "gen_ai.operation.name": "chat",
        "gen_ai.provider.name": "openai",
        "gen_ai.request.model": "gpt-test",
        "gen_ai.usage.input_tokens": 12,
        "gen_ai.usage.output_tokens": 5,
        **({"nexus.run_id": run_id} if run_id else {}),
        **extra,
    }
    return span(span_id, "chat gpt-test", attrs)


def rows(studio, collection, run_id):
    return [r for r in studio.records(collection, limit=None) if r.get("run_id") == run_id]


def connect(port, name="claims-triage", token=TOKEN):
    agent = Client(port, name=name, token=token)
    agent.ready()
    return agent


def external_run(studio, record, port, name="claims-triage", token=TOKEN):
    """A delivered external run of a connected linked agent."""
    agent = connect(port, name, token)
    run = studio.start_run({"kind": "external", "external_agent_id": record["id"], "task": "x"})
    agent.until("task")
    return run, agent


def test_genai_spans_join_the_agents_run_as_model_and_tool_steps(otel):
    studio, record, port = otel
    run, agent = external_run(studio, record, port)
    status, body = post(
        port,
        export(
            [
                chat(),
                span(
                    "02" * 8,
                    "execute_tool lookup",
                    {
                        "gen_ai.operation.name": "execute_tool",
                        "gen_ai.tool.name": "lookup",
                        "gen_ai.tool.call.id": "c1",
                    },
                    code=2,
                ),
                span("03" * 8, "invoke_agent claims", {"gen_ai.operation.name": "invoke_agent"}),
                span("04" * 8, "GET /policies", {"http.method": "GET"}),
            ],
            resource={"nexus.run_id": run["id"], "service.name": "claims"},
        ),
    )
    assert (status, json.loads(body)) == (200, {})
    [model] = rows(studio, "invocation-traces", run["id"])
    assert model["provider"] == "openai" and model["model"] == "gpt-test"
    assert model["agent"] == "claims-triage" and model["duration_seconds"] == 1.5
    assert model["usage"] == {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17}
    [tool] = rows(studio, "tool-traces", run["id"])
    assert tool["tool"] == "lookup" and tool["ok"] is False
    events = {e["kind"]: e for e in rows(studio, "execution-events", run["id"])}
    assert events["invocation"]["model"] == "gpt-test"
    assert events["tool"]["status"] == "failed"
    assert events["progress"]["message"].startswith("invoke_agent claims (1.5s")
    # The HTTP span is not an agent step.
    assert not any("GET /policies" in json.dumps(e) for e in events.values())
    agent.close()


def test_unbound_or_foreign_spans_become_one_external_trace_per_trace(otel, monkeypatch):
    studio, record, port = otel
    other_token = "synthetic-other-token-local-only-99"
    monkeypatch.setenv("OTHER_TOKEN", other_token)
    other = studio.catalog.save(
        "externalagents",
        {
            "name": "Other",
            "data": {
                "transport": "link",
                "agent": "other",
                "token_env": "OTHER_TOKEN",
                "enabled": True,
            },
        },
    )
    # Another agent's run: not ours to annotate.
    foreign, agent = external_run(studio, other, port, "other", other_token)
    assert post(port, export([chat(foreign["id"])]))[0] == 200
    assert post(port, export([chat(span_id="05" * 8)]))[0] == 200
    assert rows(studio, "invocation-traces", foreign["id"]) == []
    [trace] = [r for r in studio.records("runs", limit=None) if r.get("external_trace")]
    assert trace["kind"] == "external" and trace["status"] == "completed"
    assert trace["external_trace"] == {"agent_id": record["id"], "trace_id": "ab" * 16}
    assert trace["task"] == "External trace from Claims"
    assert len(rows(studio, "invocation-traces", trace["id"])) == 2
    # An exporter retry rewrites the same rows.
    assert post(port, export([chat(span_id="05" * 8)]))[0] == 200
    assert len(rows(studio, "invocation-traces", trace["id"])) == 2
    agent.close()


def test_workflow_spans_join_a_workflow_that_uses_the_agent(otel):
    studio, record, port = otel
    workflow = studio.save_definition(
        "workflows",
        {
            "name": "Flow",
            "graph": {
                "version": 2,
                "nodes": [
                    {
                        "id": "t",
                        "kind": "agent",
                        "external_agent_id": record["id"],
                        "prompt": "{task}",
                    }
                ],
                "output_mapping": {"ref": "nodes.t"},
            },
        },
    )
    agent = connect(port)
    run = studio.start_run({"kind": "workflow", "workflow_id": workflow["id"], "task": "x"})
    agent.until("task")
    assert post(port, export([chat(run["id"])]))[0] == 200
    assert len(rows(studio, "invocation-traces", run["id"])) == 1
    agent.close()


def field(number, value):
    """Protobuf encoding: varint for ints, length-delimited for bytes and strings."""

    def varint(n):
        out = b""
        while True:
            out += bytes([(n & 0x7F) | (0x80 if n > 0x7F else 0)])
            n >>= 7
            if not n:
                return out

    if isinstance(value, int):
        return varint(number << 3) + varint(value)
    value = value.encode() if isinstance(value, str) else value
    return varint(number << 3 | 2) + varint(len(value)) + value


def pb_attr(key, value):
    any_value = field(3, value) if isinstance(value, int) else field(1, value)
    return field(1, key) + field(2, any_value)


def fixed(number, value):
    return bytes([number << 3 | 1]) + struct.pack("<Q", value)


def test_protobuf_and_gzip_exports_decode_like_json(otel):
    studio, record, port = otel
    run, agent = external_run(studio, record, port)
    pb_span = (
        field(1, bytes.fromhex("cd" * 16))
        + field(2, bytes.fromhex("0a" * 8))
        + field(5, "chat gpt-test")
        + fixed(7, 1_700_000_000_000_000_000)
        + fixed(8, 1_700_000_002_000_000_000)
        + field(9, pb_attr("gen_ai.operation.name", "chat"))
        + field(9, pb_attr("gen_ai.request.model", "gpt-test"))
        + field(9, pb_attr("gen_ai.usage.input_tokens", 7))
        + field(9, pb_attr("gen_ai.usage.output_tokens", 3))
        + field(15, field(3, 2))
    )
    resource = field(1, pb_attr("nexus.run_id", run["id"]))
    message = field(1, field(1, resource) + field(2, field(2, pb_span)))
    status, body = post(
        port,
        gzip.compress(message),
        kind="application/x-protobuf",
        headers={"Content-Encoding": "gzip"},
    )
    assert (status, body) == (200, b"")
    [model] = rows(studio, "invocation-traces", run["id"])
    assert model["status"] == "failed" and model["duration_seconds"] == 2.0
    assert model["usage"]["total_tokens"] == 10 and model["provider"] == "opentelemetry"
    agent.close()


def test_ingest_refusals(otel, monkeypatch):
    studio, record, port = otel
    body = export([chat()])
    assert post(port, body, token="wrong-token")[0] == 401
    assert post(port, body, kind="text/plain")[0] == 415
    assert post(port, b"{not json")[0] == 400
    assert post(port, body, headers={"Origin": "https://evil.example"})[0] == 403
    # An A2A agent uses its own telemetry token; a token two agents share is refused.
    monkeypatch.setenv("A2A_TELEMETRY", "synthetic-a2a-telemetry-local-77")
    a2a = studio.catalog.save(
        "externalagents",
        {
            "name": "Remote",
            "data": {
                "url": "https://agent.example",
                "enabled": True,
                "telemetry_token_env": "A2A_TELEMETRY",
            },
        },
    )
    assert a2a["data"]["telemetry_token_env"] == "A2A_TELEMETRY"
    assert post(port, body, token="synthetic-a2a-telemetry-local-77")[0] == 200
    monkeypatch.setenv("A2A_TELEMETRY", TOKEN)
    assert post(port, body)[0] == 401
