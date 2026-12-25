"""Accounts whose issues, comments and pull requests Nexus may act on.

Accounts are compared by the numeric ID the platform reports, because names can change
and can be chosen freely. Without a list nothing is accepted.
"""

import os
import re
from collections.abc import Iterable
from logging import Logger
from typing import Any

_SETTINGS = {
    "github": "NEXUS_ALLOWED_GITHUB_IDS",
    "gitlab": "NEXUS_ALLOWED_GITLAB_IDS",
}
_logged: set[str] = set()


def account_key(platform: str, user: Any) -> str:
    """Return ``github:123`` for a platform user object or ID, or ``""`` without an ID."""
    identity = str((user.get("id") if isinstance(user, dict) else user) or "")
    return f"{platform}:{identity}" if identity.isascii() and identity.isdigit() else ""


def refusal_reason(*accounts: str | None) -> str | None:
    """Return why Nexus must not act for these accounts, or None when all are allowed."""
    for account in accounts or ("",):
        platform, _, identity = str(account or "").partition(":")
        setting = _SETTINGS.get(platform)
        if not setting or not identity:
            return "the account ID is unknown"
        allowed = {
            item
            for item in re.split(r"[,\s]+", os.getenv(setting, ""))
            if item.isascii() and item.isdigit()
        }
        if not allowed:
            return f"{setting} lists no account IDs"
        if identity not in allowed:
            return f"account {account} is not in {setting}"
    return None


def allowed_only(items: Iterable[Any] | None, *, logger: Logger, context: str) -> list[Any]:
    """Keep the issues, comments or pull requests written by allowed accounts.

    Each refusal is logged once, because polling meets the same comments in every cycle.
    """
    kept = []
    for item in items or []:
        account = (
            item.get("authorAccount")
            if isinstance(item, dict)
            else getattr(item, "author_account", "")
        )
        reason = refusal_reason(account)
        if reason is None:
            kept.append(item)
            continue
        line = f"🚫 Left out {context}: {reason}"
        if line not in _logged:
            if len(_logged) >= 1000:
                _logged.clear()
            _logged.add(line)
            logger.warning(line)
    return kept
