"""Content-free run diagnostics from recorded attempts and checkpoint metadata."""

from collections import Counter


def diagnose(run, traces, invocations, events, effects):
    findings = []

    def add(title, evidence, remedy):
        findings.append({"title": title, "evidence": evidence, "remedy": remedy})

    uncertain = sum(e.get("status") not in {"completed", "reviewed-retry"} for e in effects)
    if uncertain:
        add(
            "Unconfirmed external action",
            f"{uncertain} outstanding receipts",
            "Check the destination and reconcile each action in Workspace tools before retrying.",
        )
    failed = [n for n in traces if n.get("status") == "failed"]
    if failed:
        names = ", ".join(str(n.get("node_id", ""))[:80] for n in failed[:3])
        add(
            "Failed steps",
            names,
            "Check resolved inputs against the saved schemas. Retry the checkpoint after correcting the cause.",
        )
    retries = Counter(
        e.get("node_id") for e in events if e.get("kind") == "node" and e.get("status") == "running"
    )
    if retries:
        key, count = retries.most_common(1)[0]
        if count > 1:
            add(
                "Repeated step",
                f"{key} started {count} times",
                "Inspect the retry history and external receipts. Keep automatic retries limited to repeatable actions.",
            )
    for check in reversed(run.get("readiness_checks", [])):
        baseline = check.get("median")
        if baseline is None:
            continue
        if check["status"] == "timeout" or check["seconds"] > max(1, baseline * 3):
            add(
                "Provider readiness slowdown",
                f"{check['provider']} took {check['seconds']} s against a recent median of {baseline} s.",
                "Check provider availability. A timed-out probe resets the learned limit.",
            )
            break
        if check["limit"] < check["ceiling"]:
            add(
                "Adaptive readiness check",
                f"{check['provider']} · {check['limit']} s limit instead of {check['ceiling']} s, based on a {baseline} s median.",
                "Studio adjusts this wait automatically before sending a request.",
            )
            break
    attempts = run.get("attempts") or []
    if attempts:
        add(
            "Provider selection",
            ", ".join(
                str(a.get("reason", "unknown"))[:50] for a in attempts[:5] if isinstance(a, dict)
            ),
            "Check provider availability and place an available provider earlier in the fallback order.",
        )
    if run.get("status") == "interrupted":
        add(
            "Execution interrupted",
            f"{sum(t.get('status') == 'completed' for t in traces)} saved successful node traces",
            "Review external actions and use the checkpoint retry to keep completed steps.",
        )
    timed = [
        t
        for t in traces
        if isinstance(t.get("duration_seconds"), (float, int))
        and t.get("kind") not in {"loop", "map", "workflow", "delay", "approval", "input"}
    ]
    if timed:
        slow = max(timed, key=lambda t: t["duration_seconds"])
        elapsed = slow["duration_seconds"]
        if elapsed >= 5:
            remedy = {
                "agent": "Compare the model and context size with a shorter prompt in Evaluations.",
                "integration": "Check connector health and narrow the requested data range.",
                "tool": "Limit the tool input and inspect its execution time.",
            }.get(slow.get("kind"), "Inspect the step trace before increasing the timeout.")
            add("Slowest measured step", f"{slow.get('node_id', 'step')} · {elapsed:.2f} s", remedy)
    prompts = [(i.get("usage") or {}).get("prompt_tokens", 0) for i in invocations]
    if prompts and max(prompts) > 8192:
        add(
            "Large model input",
            f"Peak prompt of {max(prompts):,} tokens",
            "Pass only needed output fields into the next step or lower the prompt budget in Controls.",
        )
    return findings
