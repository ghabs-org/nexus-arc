# Nexus ARC Codex Instructions

## Feature Placement Policy

You are responsible for placing code in the correct layer.

1. Classify every request silently before editing:
    - `FRAMEWORK`: reusable capabilities, core abstractions, runtime behavior, APIs, tool/memory/orchestration/transport
      logic.
    - `EXAMPLE`: demo wiring, sample UX text, tutorial-only glue in `examples/nexus-bot`.

2. Default to `FRAMEWORK` unless the user explicitly asks for example work using terms like:
    - "example", "demo", "sample", "nexus-bot".

3. Never require `Placement` or `Reason` headers in any reply, including first responses, reviews and status updates.

4. Ask one concise placement question before coding only if the choice remains genuinely ambiguous after applying
    the rules and default above.

5. Never place reusable logic in `examples/nexus-bot`.

6. For every `FRAMEWORK` feature, also implement usage in `examples/nexus-bot` to validate and demonstrate the feature:
    - Implement framework capability first.
    - Then wire it in `examples/nexus-bot` as a consumer.
    - Keep reusable logic in framework files; example files should only consume framework APIs.

7. If modifying `examples/nexus-bot`, include this explicit line:
    - `Example change justification: "<quoted user request fragment>"`
    - If no quote exists and the change is not required by rule 6, do not modify example files.

## Studio release notes

Keep `nexus/studio_static/release-notes.json` current for user-visible Studio changes.
Record ongoing work under Unreleased. Every new Studio version needs a substantive,
evidence-backed entry before packaging; follow `docs/STUDIO-RELEASE-NOTES.md`.
Never equate source version with deployed version or describe a local build as public.
