"""Studio <-> nexus-router glue: provider ids, Auto candidates, fallback rules.

nexus-router speaks OpenClaw provider ids ("openai-codex/gpt-6.1-sol"); Studio runs
its own providers ("codex" + model "gpt-6.1-sol"). Pure functions, no I/O.
"""

from __future__ import annotations

import re

AUTO = "auto"

# Router provider -> Studio providers that can run its models, preferred first
# (subscription CLI before the metered API).
ROUTER_TO_STUDIO = {
    "openai-codex": ("codex",),
    "anthropic": ("claude-code", "claude"),
    "github-copilot": ("copilot",),
    "google-antigravity": ("agy",),
    "opencode-go": ("opencode",),
    "opencode": ("opencode",),
    "openai": ("openai",),
}
STUDIO_TO_ROUTER = {
    studio: router for router, studios in ROUTER_TO_STUDIO.items() for studio in studios
}

_CLAUDE_ALIAS_NAME = re.compile(r"^(?:claude\s+)?(opus|sonnet|haiku|fable)\s+(\d+(?:\.\d+)*)\b", re.I)

# Provider output that means "this account is out of quota / throttled": worth
# trying the next provider. Same wording llm-cli-proxy treats as a 429.
LIMIT = re.compile(
    r"usage limit|rate limit|rate-limited|hit your limit|limit reached|quota|\b429\b|too many requests",
    re.I,
)


def allowed_router_providers(ready: list[str]) -> list[str]:
    """Router provider ids for the Studio providers this user can run."""
    ready_set = set(ready)
    return sorted({
        router for router, studios in ROUTER_TO_STUDIO.items()
        if any(studio in ready_set for studio in studios)
    })


def _claude_canonical_model(row: dict) -> str | None:
    """Map Claude CLI short alias + display name (e.g. opus + Opus 5.5) to claude-opus-5-5."""
    if row.get("id") not in {"opus", "sonnet", "haiku", "fable"}:
        return None
    match = _CLAUDE_ALIAS_NAME.match(str(row.get("name") or "").strip())
    if not match:
        return None
    family, version = match.groups()
    return f"claude-{family.lower()}-{version.replace('.', '-')}"


def _to_router_model_id(provider: str, model: str | None, inventory=()) -> str | None:
    if not model:
        return None
    if provider == "opencode" and model.startswith(("opencode/", "opencode-go/")):
        return model
    if provider == "claude-code":
        for item in inventory:
            if item["id"] != "claude-code":
                continue
            row = next((entry for entry in item.get("models", ()) if entry.get("id") == model), None)
            canonical = _claude_canonical_model(row) if row else None
            if canonical:
                model = canonical
            break
    router_provider = STUDIO_TO_ROUTER.get(provider)
    return f"{router_provider}/{model}" if router_provider else None


def _eligible(provider, model, inventory):
    for item in inventory:
        if item["id"] != provider:
            continue
        catalog = item.get("catalog", {})
        if model in catalog.get("excluded", ()):
            return False
        if catalog.get("source") == "discovered":
            return any(row["id"] == model for row in item["models"])
    return True


def _resolve_candidate_model(studio: str, router_provider: str, model: str, inventory) -> str | None:
    if studio == "opencode" and router_provider in ("opencode", "opencode-go"):
        full_id = f"{router_provider}/{model}"
        if _eligible("opencode", full_id, inventory):
            return full_id
        return model if _eligible("opencode", model, inventory) else None
    if studio == "claude-code" and router_provider == "anthropic":
        for item in inventory:
            if item["id"] != "claude-code":
                continue
            catalog = item.get("catalog", {})
            excluded = catalog.get("excluded", ())
            if model in excluded:
                return None
            if catalog.get("source") == "discovered":
                if any(row["id"] == model for row in item["models"]) and model not in excluded:
                    return model
                for row in item["models"]:
                    if _claude_canonical_model(row) == model and row["id"] not in excluded:
                        return row["id"]
                return None
        return model
    return model if _eligible(studio, model, inventory) else None


def candidates(decision: dict, ready: list[str], inventory=()) -> list[tuple[str, str | None]]:
    """Ordered (studio_provider, model) pairs from a router decision.

    The selected model first, then the router's fallbacks; each mapped to the
    first ready Studio provider for its router provider. Unmappable ids are skipped.
    """
    ready_set = set(ready)
    pairs: list[tuple[str, str | None]] = []
    for model_id in [decision.get("selected_model"), *(decision.get("fallbacks") or [])]:
        if not isinstance(model_id, str) or "/" not in model_id:
            continue
        router_provider, model = model_id.split("/", 1)
        resolved = None
        studio = None
        for candidate_studio in ROUTER_TO_STUDIO.get(router_provider, ()):
            if candidate_studio not in ready_set:
                continue
            candidate_model = _resolve_candidate_model(candidate_studio, router_provider, model, inventory)
            if candidate_model is not None:
                studio, resolved = candidate_studio, candidate_model
                break
        if studio and (studio, resolved) not in pairs:
            pairs.append((studio, resolved))
    return pairs


def router_model_id(provider: str, model: str | None, inventory=()) -> str | None:
    """Studio (provider, model) back to the router's provider/model id, for /outcome."""
    return _to_router_model_id(provider, model, inventory)


def is_limit_error(text: str | None) -> bool:
    return bool(text and LIMIT.search(text))


# Text-only families among the default model suggestions; everything else takes images.
_TEXT_ONLY = ("gpt-oss", "glm-", "/auto")


def caller_catalog(ready: list[str], profiles=(), inventory=()) -> list[dict]:
    """The models ready providers run today, as router ids, for /route ``available_models``.

    Saved model profiles (``(provider, model)`` pairs) come first, then Studio's
    discovered models or built-in suggestions when discovery has never succeeded.
    Account exclusions apply to saved profiles and router responses too.
    """
    from nexus.core.studio_models import DEFAULT_MODELS

    ready_set = set(ready)
    pairs = [(p, m) for p, m in profiles if p in ready_set and isinstance(m, str) and m.strip()]
    discovered = {
        item["id"]: [row["id"] for row in item["models"]]
        for item in inventory if item.get("catalog", {}).get("source") == "discovered"
    }
    for p in ready:
        models = discovered.get(p, [m for m, _label in DEFAULT_MODELS.get(p, ())])
        pairs.extend((p, m) for m in models)
    seen, catalog = set(), []
    for provider, model in pairs:
        if not _eligible(provider, model.strip(), inventory):
            continue
        model_id = _to_router_model_id(provider, model.strip(), inventory)
        if model_id and model_id not in seen:
            seen.add(model_id)
            catalog.append({"id": model_id, "vision": not any(t in model_id for t in _TEXT_ONLY)})
    return catalog[:200]


def conversation_context(history, turns: int = 8, limit: int = 2000) -> str | None:
    """Recent turns for the router's classifier (used for classification, never stored)."""
    if not history:
        return None
    text = "\n".join(
        f"{entry.get('role')}: {str(entry.get('content') or '')[:600]}"
        for entry in history[-turns:]
    )
    return text[-limit:] or None


# Studio CLI providers run on flat-rate logins; their marginal per-call cost is 0.
SUBSCRIPTION_CLIS = {"codex", "claude-code", "agy", "copilot", "opencode"}


def estimate_cost(table, provider, model, prompt_tokens, completion_tokens):
    """(usd, source) for one call, from the router's /pricing table; (None, None) if unpriced."""
    rates, source = token_rates(table, provider, model, prompt_tokens)
    if rates is None:
        return None, None
    usd = (int(prompt_tokens or 0) * rates[0] + int(completion_tokens or 0) * rates[1]) / 1e6
    return round(usd, 6), source


def token_rates(table, provider, model, prompt_tokens):
    """((input, output) USD per million tokens, source) of one call; (None, None) if unpriced."""
    import fnmatch

    if provider in SUBSCRIPTION_CLIS:
        return (0.0, 0.0), "subscription"
    model_id = router_model_id(provider, model) if model and model != "default" else None
    if provider == "agent-link" and model and "/" in model:
        model_id = model  # Linked agents report a router-style pricing key.
    models = (table or {}).get("models") or {}
    if not model_id or not models:
        return None, None
    price = models.get(model_id)
    if price is None:
        matches = [pattern for pattern in models if fnmatch.fnmatchcase(model_id, pattern)]
        price = models[max(matches, key=len)] if matches else None
    if price is None:
        return None, None
    input_rate, output_rate = price.get("input_per_mtok", 0), price.get("output_per_mtok", 0)
    tier = price.get("long_context")
    if (
        isinstance(tier, dict)
        and int(prompt_tokens or 0) > int(tier.get("above_input_tokens") or 0) > 0
    ):
        # Long-context rates price the whole request (Haiku 5.5 over 100K, OpenAI over 272K).
        input_rate = tier.get("input_per_mtok", input_rate)
        output_rate = tier.get("output_per_mtok", output_rate)
    return (float(input_rate), float(output_rate)), "tariff"


def trim_explain(explain) -> dict | None:
    """What Studio keeps of a router explanation: rules, task, top three candidates.

    ``considered`` counts every model the router scored, so the UI can say how
    many lost out beyond the three it shows.
    """
    if not isinstance(explain, dict):
        return None
    classifier = explain.get("classifier") or {}
    scores = explain.get("model_scores") or []
    return {
        "rules": list(explain.get("rules_triggered") or [])[:12],
        "task": classifier.get("effective_task_type") or classifier.get("task_type"),
        "complexity": classifier.get("complexity"),
        "confidence": classifier.get("confidence"),
        "classifier": classifier.get("source"),
        "candidates": [{"model": item.get("model"), "score": item.get("total")} for item in scores[:3]],
        "considered": len(scores),
        "policy": explain.get("policy_id"),
    }


if __name__ == "__main__":
    decision = {
        "selected_model": "anthropic/claude-opus-5-5",
        "fallbacks": ["openai-codex/gpt-6.1-sol", "nvidia/x", "anthropic/claude-opus-5-5", "bad"],
    }
    assert candidates(decision, ["codex", "claude"]) == [
        ("claude", "claude-opus-5-5"),
        ("codex", "gpt-6.1-sol"),
    ]
    assert candidates(decision, ["claude-code", "claude"])[0] == ("claude-code", "claude-opus-5-5")
    assert allowed_router_providers(["codex", "claude", "claude-code", "x"]) == [
        "anthropic",
        "openai-codex",
    ]
    assert (
        router_model_id("claude-code", "m") == "anthropic/m" and router_model_id("x", "m") is None
    )
    assert is_limit_error("ERROR: You've hit your usage limit.") and not is_limit_error(
        "syntax error"
    )
    catalog = caller_catalog(["claude-code", "copilot", "agy"])
    assert {"id": "anthropic/claude-opus-5-5", "vision": True} in catalog
    assert {"id": "github-copilot/auto", "vision": False} in catalog
    assert {"id": "google-antigravity/gemini-4-neon-xhigh", "vision": True} in catalog
    history = [{"role": "user", "content": "x" * 900}] * 20
    assert len(conversation_context(history)) <= 2000 and conversation_context([]) is None
    trimmed = trim_explain(
        {
            "rules_triggered": ["a"],
            "classifier": {"task_type": "coding", "confidence": 0.9},
            "model_scores": [{"model": "m", "total": 0.8}] * 5,
        }
    )
    assert trimmed["task"] == "coding" and len(trimmed["candidates"]) == 3
    print("studio_routing ok")
