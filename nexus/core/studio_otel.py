"""OpenTelemetry GenAI trace ingestion (OTLP/HTTP, JSON or protobuf).

An external agent sends its spans with its own token. Model and tool spans
become the same content-free rows the agent link writes; prompts, completions
and tool arguments are never stored. A span binds to a run through a
`nexus.run_id` attribute, but only to a run of that agent; every other GenAI
span lands in a standalone external trace in Activity.
"""

import hashlib
import hmac
import json
import os
import struct
import zlib
from datetime import UTC, datetime

MAX_BODY = 4 * 1024 * 1024
MAX_SPANS = 2000
MODEL_OPERATIONS = {"chat", "text_completion", "generate_content"}


# Rows shared with the agent link


def record_model(
    studio, run_id, actor, agent, *, identity, provider, model, status, duration, counts, at=None
):
    from nexus.core.studio_workbench import now

    row = {
        "id": identity,
        "run_id": run_id,
        "owner_id": actor,
        "provider": provider,
        "model": model,
        "agent": agent,
        "status": status,
        "duration_seconds": round(duration, 3),
        "created_at": at or now(),
    }
    if "input" in counts or "output" in counts:
        row["usage"] = {
            "prompt_tokens": counts.get("input", 0),
            "completion_tokens": counts.get("output", 0),
            "total_tokens": counts.get("input", 0) + counts.get("output", 0),
            **{
                name: counts[key]
                for key, name in (
                    ("cachedInput", "cached_prompt_tokens"),
                    ("cacheWrite", "cache_write_tokens"),
                    ("reasoning", "reasoning_tokens"),
                )
                if key in counts
            },
        }
    row["workflow_id"] = studio.run(run_id).get("workflow_id")
    studio._write(studio._path("invocation-traces", identity), row)
    studio.execution.record(
        run_id,
        "invocation",
        status=status,
        source_id=identity,
        agent=agent,
        provider=provider,
        model=model,
        duration_seconds=row["duration_seconds"],
    )


def record_tool(studio, run_id, actor, *, identity, tool, ok, duration):
    row = {
        "id": identity,
        "owner_id": actor,
        "run_id": run_id,
        "tool": tool,
        "ok": ok,
        "duration_seconds": round(duration, 3),
    }
    studio._write(studio._path("tool-traces", identity), row)
    studio.execution.record(
        run_id, "tool", tool=tool, status="completed" if ok else "failed", source_id=identity
    )


# OTLP protobuf, decoded into the OTLP/JSON shape


def _varint(buf, i):
    value = shift = 0
    while True:
        if i >= len(buf) or shift > 63:
            raise ValueError("Bad protobuf varint")
        byte = buf[i]
        value |= (byte & 0x7F) << shift
        i, shift = i + 1, shift + 7
        if not byte & 0x80:
            return value, i


def _fields(buf):
    out, i = [], 0
    while i < len(buf):
        key, i = _varint(buf, i)
        number, wire = key >> 3, key & 7
        if wire == 0:
            value, i = _varint(buf, i)
        elif wire in {1, 5}:
            size = 8 if wire == 1 else 4
            value, i = buf[i : i + size], i + size
        elif wire == 2:
            size, i = _varint(buf, i)
            value, i = buf[i : i + size], i + size
        else:
            raise ValueError("Unsupported protobuf wire type")
        if i > len(buf):
            raise ValueError("Truncated protobuf message")
        out.append((number, wire, value))
    return out


def _any(buf):
    for number, wire, value in _fields(buf):
        if number == 1 and wire == 2:
            return {"stringValue": value.decode("utf-8", "replace")}
        if number == 2 and wire == 0:
            return {"boolValue": bool(value)}
        if number == 3 and wire == 0:
            return {"intValue": str(value - (1 << 64) if value >= 1 << 63 else value)}
        if number == 4 and wire == 1:
            return {"doubleValue": struct.unpack("<d", value)[0]}
    return {}  # arrays, maps and bytes carry nothing Studio keeps


def _attributes(items):
    out = []
    for buf in items:
        fields = {n: v for n, w, v in _fields(buf) if w == 2}
        if 1 in fields:
            out.append(
                {"key": fields[1].decode("utf-8", "replace"), "value": _any(fields.get(2, b""))}
            )
    return out


def _span(buf):
    span, attrs = {}, []
    for number, wire, value in _fields(buf):
        if wire == 2 and number in {1, 2, 4}:
            span[{1: "traceId", 2: "spanId", 4: "parentSpanId"}[number]] = value.hex()
        elif number == 5 and wire == 2:
            span["name"] = value.decode("utf-8", "replace")
        elif number in {7, 8} and wire == 1:
            key = "startTimeUnixNano" if number == 7 else "endTimeUnixNano"
            span[key] = str(struct.unpack("<Q", value)[0])
        elif number == 9 and wire == 2:
            attrs.append(value)
        elif number == 15 and wire == 2:
            status = {(n, w): v for n, w, v in _fields(value)}
            span["status"] = {"code": status.get((3, 0), 0)}
    span["attributes"] = _attributes(attrs)
    return span


def decode_protobuf(body):
    resource_spans = []
    for number, wire, rs in _fields(body):
        if number != 1 or wire != 2:
            continue
        item = {"resource": {"attributes": []}, "scopeSpans": []}
        for n, w, v in _fields(rs):
            if n == 1 and w == 2:
                item["resource"]["attributes"] = _attributes(
                    [a for an, aw, a in _fields(v) if an == 1 and aw == 2]
                )
            elif n == 2 and w == 2:
                item["scopeSpans"].append(
                    {"spans": [_span(s) for sn, sw, s in _fields(v) if sn == 2 and sw == 2]}
                )
        resource_spans.append(item)
    return {"resourceSpans": resource_spans}


def _flat(attributes):
    out = {}
    for item in attributes if isinstance(attributes, list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("key"), str):
            continue
        value = item.get("value") if isinstance(item.get("value"), dict) else {}
        for kind in ("stringValue", "boolValue", "intValue", "doubleValue"):
            if kind in value:
                out[item["key"]] = value[kind]
                break
    return out


def _int(value):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


class StudioOtel:
    def __init__(self, studio):
        self.studio = studio

    def source(self, authorization):
        """The external agent whose ingest token this is; linked agents use their link token."""
        scheme, _, token = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise PermissionError
        matches = []
        for record in self.studio.catalog.list("externalagents"):
            data = record["data"]
            env = data.get(
                "token_env" if data.get("transport") == "link" else "telemetry_token_env"
            )
            expected = os.getenv(env, "") if env and data.get("enabled") else ""
            if expected and hmac.compare_digest(expected.encode(), token.encode()):
                matches.append(record)
        if len(matches) != 1:  # a token shared by two agents is ambiguous
            raise PermissionError
        return matches[0]

    def receive(self, headers, body):
        """Ingest one OTLP export; returns the content type to answer with."""
        source = self.source(headers.get("Authorization"))
        if (headers.get("Content-Encoding") or "").lower() == "gzip":
            inflate = zlib.decompressobj(16 + zlib.MAX_WBITS)
            body = inflate.decompress(body, MAX_BODY)
            if inflate.unconsumed_tail:
                raise ValueError("Trace export exceeds 4 MiB once decompressed")
        kind = (headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if kind == "application/json":
            payload = json.loads(body)
        elif kind == "application/x-protobuf":
            payload = decode_protobuf(body)
        else:
            raise TypeError("Send OTLP as application/json or application/x-protobuf")
        if not isinstance(payload, dict) or not isinstance(payload.get("resourceSpans", []), list):
            raise ValueError("Expected an OTLP trace export")
        spans = []
        for rs in payload.get("resourceSpans", []):
            rs = rs if isinstance(rs, dict) else {}
            resource = _flat((rs.get("resource") or {}).get("attributes"))
            for ss in rs.get("scopeSpans") or []:
                spans += [
                    (resource, s) for s in (ss or {}).get("spans") or [] if isinstance(s, dict)
                ]
        if len(spans) > MAX_SPANS:
            raise ValueError(f"Send at most {MAX_SPANS} spans per export")
        for resource, span in spans:
            self._span(source, resource, span)
        return kind

    def _run_for(self, source, run_id):
        """The run a span may join: one of this agent's runs, else None."""
        studio = self.studio
        if not isinstance(run_id, str) or not run_id.isalnum() or len(run_id) > 64:
            return None
        if not studio._path("runs", run_id).exists():
            return None
        run = studio.run(run_id)
        external = studio._path("external-runs", run_id)
        if external.exists() and studio._read(external).get("agent_id") == source["id"]:
            return run
        checkpoint = studio._path("graph-runs", run_id)
        if run.get("kind") == "workflow" and checkpoint.exists():
            # The run's frozen graph and nested-workflow snapshots, not today's definitions.
            from nexus.core.studio_resource_lifecycle import dependencies

            state = studio._read(checkpoint)
            graphs = [
                state.get("graph"),
                *state.get("payload", {}).get("workflow_snapshots", {}).values(),
            ]
            key = "externalagents:" + source["id"]
            for graph in graphs:
                if isinstance(graph, dict):
                    document = graph if "graph" in graph else {"graph": graph}
                    if key in dependencies("workflows", document):
                        return run
        return None

    def _standalone(self, source, trace_id):
        """One completed Activity item per source trace, so unbound spans stay visible."""
        from nexus.core.studio_workbench import now

        studio = self.studio
        run_id = hashlib.sha256(f"otel:{source['id']}:{trace_id}".encode()).hexdigest()[:32]
        with studio.lock:
            if not studio._path("runs", run_id).exists():
                studio._write(
                    studio._path("runs", run_id),
                    {
                        "id": run_id,
                        "kind": "external",
                        "requester_nexus_id": source.get("owner_id"),
                        "status": "completed",
                        "provider": "external-agent",
                        "task": f"External trace from {source['name']}",
                        "session_id": None,
                        "output": "",
                        "external_trace": {"agent_id": source["id"], "trace_id": trace_id},
                        "created_at": now(),
                        "updated_at": now(),
                    },
                )
            return studio.run(run_id)

    def _span(self, source, resource, span):
        attrs = _flat(span.get("attributes"))
        if not any(key.startswith("gen_ai.") for key in attrs):
            return  # HTTP, database and other spans are not agent steps
        name = str(span.get("name") or "")
        operation = str(attrs.get("gen_ai.operation.name") or name.split(" ")[0])
        trace_id = str(span.get("traceId") or "unknown")[:64]
        run = self._run_for(source, attrs.get("nexus.run_id") or resource.get("nexus.run_id"))
        run = run or self._standalone(source, trace_id)
        actor = run.get("requester_nexus_id") or run.get("owner_id")
        identity = (
            "otel-"
            + hashlib.sha256(
                f"{source['id']}:{trace_id}:{span.get('spanId')}".encode()
            ).hexdigest()[:32]
        )
        start, end = _int(span.get("startTimeUnixNano")), _int(span.get("endTimeUnixNano"))
        duration = max(0, (end - start) / 1e9) if start is not None and end is not None else 0
        status = span.get("status") if isinstance(span.get("status"), dict) else {}
        failed = status.get("code") in {2, "STATUS_CODE_ERROR"} or "error.type" in attrs
        agent = source["data"].get("agent") or source["name"]
        if operation in MODEL_OPERATIONS:
            counts = {
                key: _int(attrs.get(attr))
                for key, attr in (
                    ("input", "gen_ai.usage.input_tokens"),
                    ("output", "gen_ai.usage.output_tokens"),
                )
                if _int(attrs.get(attr)) is not None
            }
            model = attrs.get("gen_ai.response.model") or attrs.get("gen_ai.request.model")
            provider = attrs.get("gen_ai.provider.name") or attrs.get("gen_ai.system")
            record_model(
                self.studio,
                run["id"],
                actor,
                agent,
                identity=identity,
                provider=str(provider or "opentelemetry")[:256],
                model=str(model or "unknown")[:256],
                status="failed" if failed else "completed",
                duration=duration,
                counts=counts,
                at=datetime.fromtimestamp(end / 1e9, UTC).isoformat() if end else None,
            )
        elif operation == "execute_tool":
            record_tool(
                self.studio,
                run["id"],
                actor,
                identity=identity,
                tool=str(attrs.get("gen_ai.tool.name") or "tool")[:256],
                ok=not failed,
                duration=duration,
            )
        else:
            self.studio.execution.record(
                run["id"],
                "progress",
                message=f"{name[:200]} ({duration:.1f}s{', failed' if failed else ''})",
                source_id=identity,
            )
