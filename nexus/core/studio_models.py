"""Fallback suggestions until account discovery succeeds.

Manual model IDs and saved profiles remain editable. The picker and Auto use
the per-account inventory maintained by studio_model_discovery.
"""

from __future__ import annotations

_CLAUDE = (
    ("claude-opus-5-5", "Claude Opus 5.5"),
    ("claude-sonnet-5-5", "Claude Sonnet 5.5"),
    ("claude-haiku-5-5", "Claude Haiku 5.5"),
    ("claude-fable-5-1", "Claude Fable 5.1"),
)
_OPENAI = (
    ("gpt-6.1-sol", "GPT-6.1-Sol"),
    ("gpt-6.3-astra", "GPT-6.3-Astra"),
    ("gpt-6.2-astra", "GPT-6.2-Astra"),
    ("gpt-6.2-sol", "GPT-6.2-Sol"),
    ("gpt-6-astra", "GPT-6-Astra"),
    ("gpt-6-sol", "GPT-6-Sol"),
    ("gpt-6-luna", "GPT-6-Luna"),
    ("gpt-5.6-sol", "GPT-5.6-Sol"),
    ("gpt-5.6-terra", "GPT-5.6-Terra"),
    ("gpt-5.6-luna", "GPT-5.6-Luna"),
)

DEFAULT_MODELS: dict[str, tuple[tuple[str, str], ...]] = {
    "codex": _OPENAI,
    "openai": _OPENAI,
    "claude-code": _CLAUDE,
    "claude": _CLAUDE,
    # Antigravity model IDs carry their effort level.
    "agy": (
        ("gemini-4-neon-high", "Gemini 4 Neon (High)"),
        ("gemini-4-neon-xhigh", "Gemini 4 Neon (XHigh)"),
        ("gemini-4-neon-medium", "Gemini 4 Neon (Medium)"),
        ("gemini-4-neon-low", "Gemini 4 Neon (Low)"),
        ("gemini-4-carbon-medium", "Gemini 4 Carbon (Medium)"),
        ("gemini-4-carbon-high", "Gemini 4 Carbon (High)"),
        ("gemini-4-carbon-low", "Gemini 4 Carbon (Low)"),
        ("gemini-4-hydrogen-high", "Gemini 4 Hydrogen (High)"),
        ("gemini-4-hydrogen-xhigh", "Gemini 4 Hydrogen (XHigh)"),
        ("gemini-4-hydrogen-medium", "Gemini 4 Hydrogen (Medium)"),
        ("gemini-4-hydrogen-low", "Gemini 4 Hydrogen (Low)"),
        ("claude-opus-5-5-low", "Claude Opus 5.5 (Low)"),
        ("claude-opus-5-5-medium", "Claude Opus 5.5 (Medium)"),
        ("claude-opus-5-5-high", "Claude Opus 5.5 (High)"),
        ("claude-sonnet-5-5-low", "Claude Sonnet 5.5 (Low)"),
        ("claude-sonnet-5-5-medium", "Claude Sonnet 5.5 (Medium)"),
        ("claude-sonnet-5-5-high", "Claude Sonnet 5.5 (High)"),
    ),
    # Copilot has no listing command; "auto" lets it choose per request.
    "copilot": (("auto", "Auto"),),
    "opencode": tuple(
        (f"opencode/{model}", label)
        for model, label in (
            *_CLAUDE,
            ("gpt-6.1-sol", "GPT-6.1-Sol"),
            ("gemini-4-argon", "Gemini 4 Argon"),
            ("gemini-3.8-flash", "Gemini 3.8 Flash"),
            ("glm-5.3-flash-free", "GLM 5.3 Flash (free)"),
        )
    ),
}


def default_models(provider: str) -> list[dict]:
    """Return ``[{"id", "name"}]`` suggestions for *provider*, empty when unknown."""
    return [{"id": model, "name": name} for model, name in DEFAULT_MODELS.get(provider, ())]
