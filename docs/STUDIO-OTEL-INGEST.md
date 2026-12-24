# OpenTelemetry trace ingestion

External agents can send their OpenTelemetry GenAI spans to Studio. Model calls
and tool calls then show in Activity and in spend, as for any other run.
The agent does not need the agent link or a Nexus SDK.

## Sending traces

Point an OTLP/HTTP trace exporter at Studio:

```
OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=http://<studio-host>:<port>/api/studio/otel/v1/traces
OTEL_EXPORTER_OTLP_TRACES_HEADERS=Authorization=Bearer <token>
```

- **Payload:** `application/x-protobuf` (the usual exporter default) or
  `application/json`, optionally gzip-compressed.
- **Limits:** at most 4 MiB, decompressed size included, and 2000 spans per export.
- **Token:**
  - A linked agent sends its link token.
  - An A2A agent sends the token held in its **Telemetry token environment
    variable**, set on the external agent.
  - A token that matches no enabled external agent, or more than one, is refused
    with 401.
- **Browsers:** requests with an `Origin` header are refused.

## What Studio keeps

Only spans with `gen_ai.*` attributes are kept. HTTP, database and other spans are
ignored. The operation comes from `gen_ai.operation.name`, or else from the first
word of the span name.

| Span | Becomes |
| --- | --- |
| `chat`, `text_completion`, `generate_content` | A model step: `gen_ai.response.model` (or `gen_ai.request.model`), `gen_ai.provider.name` (or `gen_ai.system`), `gen_ai.usage.input_tokens` and `gen_ai.usage.output_tokens`, duration. |
| `execute_tool` | A tool step: `gen_ai.tool.name`, duration, failed or not. |
| Other GenAI spans, such as `invoke_agent` | A progress line with the span name and duration. |

A span with error status, or with an `error.type` attribute, is recorded as failed.

Prompts, completions, tool arguments and results are never stored, even when
the exporter captures them. The rows are the ones the agent link writes for the
same steps.

A retried export rewrites the same rows: each is keyed by the agent, trace and
span IDs.

## Which run the spans join

Add a `nexus.run_id` attribute, on the resource or on a span, to attach spans to
a Studio run. A linked agent gets the run ID as the task's `traceId`. The run ID
is accepted only for:

- an external-agent run of the same agent;
- a workflow run whose graph, or one of its nested workflows, uses the agent as
  a node.

Spans with no run ID, or a run ID that doesn't qualify, are not dropped. They go
to a completed **External trace from <agent>** item in Activity: one per agent and
trace ID, so later batches of the same trace join it.

## Not covered

- Metrics and logs signals.
- Exporting Studio's own telemetry to an outside collector.
- Automatic binding for tools Studio launches itself.
