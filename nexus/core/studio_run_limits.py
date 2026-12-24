"""Optional per-run operator limits. Persist reservations before provider dispatch."""

import math
import os
from datetime import UTC, datetime

from nexus.core.studio_routing import estimate_cost


def limits():
    result = {}
    for key in ("calls", "tokens", "seconds", "usd", "delegates", "fallbacks", "probe_seconds"):
        raw = os.getenv("NEXUS_STUDIO_MAX_" + key.upper())
        if raw is not None:
            value = float(raw) if key == "usd" else int(raw)
            if not math.isfinite(value) or value < (
                0 if key == "fallbacks" else 1 if key != "usd" else 0.000001
            ):
                raise ValueError(f"Invalid Studio limit for {key}")
            result[key] = value
    return result


def reserve(studio, run_id, policy):
    with studio.lock:
        path = studio._path("run-budgets", run_id)
        now = datetime.now(UTC).timestamp()
        state = studio._read(path) if path.exists() else {"start": now}
        for key in ("calls", "tokens", "usd"):
            if key in policy and (state.get(key, 0) >= policy[key] or state.get(key + "_unknown")):
                raise ValueError(f"Run budget exhausted or usage unavailable ({key})")
        remaining = None
        if "seconds" in policy:
            remaining = state["start"] + policy["seconds"] - now
            if remaining <= 0:
                raise ValueError("Run time budget exhausted")
        state["calls"] = state.get("calls", 0) + 1
        studio._write(path, state)
        return remaining


def settle(studio, record, policy):
    usage = record.get("usage", {})
    usd = None
    from nexus.core.studio_routing import SUBSCRIPTION_CLIS

    if "usd" in policy and record.get("provider") in SUBSCRIPTION_CLIS:
        usd = 0.0
    elif "usd" in policy and {"prompt_tokens", "completion_tokens"} <= usage.keys():
        usd, _ = estimate_cost(
            studio.telemetry.pricing_table(),
            record["provider"],
            record["model"],
            usage["prompt_tokens"],
            usage["completion_tokens"],
        )
    with studio.lock:
        path = studio._path("run-budgets", record["run_id"])
        state = studio._read(path)
        for key, amount in (("usd", usd), ("tokens", usage.get("total_tokens"))):
            if key in policy:
                if amount is None:
                    state[key + "_unknown"] = True
                else:
                    state[key] = state.get(key, 0) + amount
        studio._write(path, state)


def deadline(studio, run_id):
    """Pin a wall-clock deadline before any invocation, including tools or delays."""
    seconds = studio.run_limits.get("seconds")
    if seconds is None:
        return None
    with studio.lock:
        path = studio._path("run-budgets", run_id)
        now = datetime.now(UTC).timestamp()
        state = studio._read(path) if path.exists() else {}
        state.setdefault("start", now)
        remaining = state["start"] + seconds - now
        if remaining <= 0:
            raise ValueError("Run time budget exhausted")
        studio._write(path, state)
        return remaining


def delegate(studio, run_id):
    limit = getattr(studio, "run_limits", {}).get("delegates")
    if not limit:
        return
    with studio.lock:
        path = studio._path("run-budgets", run_id)
        state = studio._read(path) if path.exists() else {"start": datetime.now(UTC).timestamp()}
        if state.get("delegates", 0) >= limit:
            raise ValueError("Run delegation budget exhausted")
        state["delegates"] = state.get("delegates", 0) + 1
        studio._write(path, state)
