"""Shared conversation memory schema, formatting, and bounded store readers.

Bridges Nexus Studio sessions and ARC bot chat stores (filesystem/Redis)
through one canonical export/import format and prompt-budgeted formatter
without changing any live bot storage layout or Redis keys.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from nexus.core.prompt_budget import apply_prompt_budget
from nexus.core.studio_catalog import _text

STUDIO_MEMORY_FORMAT = "nexus-studio-memory/v1"
ARC_MEMORY_FORMAT = "nexus-arc-memory/v1"
MEMORY_EXPORT_FORMATS = (STUDIO_MEMORY_FORMAT, ARC_MEMORY_FORMAT)


def normalize_messages(
    entries: Any,
    *,
    max_messages: int = 1000,
    max_content_chars: int = 131072,
) -> list[dict[str, str]]:
    """Validate and normalize conversation messages to ``{role, content}`` dicts."""
    if not isinstance(entries, list) or not 1 <= len(entries) <= max_messages:
        raise ValueError("Import between one and one thousand messages")
    messages: list[dict[str, str]] = []
    for item in entries:
        if not isinstance(item, dict) or item.get("role") not in {"user", "assistant"}:
            raise ValueError("Imported messages may only use user and assistant roles")
        text = _text(item.get("content", item.get("text")), "Message content", max_content_chars)
        messages.append({"role": item["role"], "content": text})
    return messages


def build_export_document(
    title: str,
    messages: Any,
    *,
    fmt: str = STUDIO_MEMORY_FORMAT,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a canonical Studio/ARC conversation export document."""
    if fmt not in MEMORY_EXPORT_FORMATS:
        raise ValueError("Choose a Nexus Studio or Nexus ARC memory export")
    normalized = normalize_messages(messages)
    conversation: dict[str, Any] = {
        "title": _text(title, "Conversation title", 200),
        "messages": normalized,
    }
    if extra:
        conversation.update(extra)
    return {"format": fmt, "conversation": conversation}


def session_to_export(session_record: dict[str, Any]) -> dict[str, Any]:
    """Wrap a Studio session record in the canonical export envelope."""
    return {"format": STUDIO_MEMORY_FORMAT, "conversation": session_record}


def parse_export_document(
    document: Any,
    *,
    max_bytes: int = 900 * 1024,
) -> tuple[str, list[dict[str, str]], str]:
    """Validate an uploaded or bridged export document and return ``(title, messages, fmt)``."""
    if not isinstance(document, dict) or document.get("format") not in MEMORY_EXPORT_FORMATS:
        raise ValueError("Choose a Nexus Studio or Nexus ARC memory export")
    if len(json.dumps(document).encode()) > max_bytes:
        raise ValueError("Memory export must be no larger than 900 KiB")
    conversation = document.get("conversation", {})
    if not isinstance(conversation, dict):
        raise ValueError("Memory export conversation must be an object")
    title = _text(conversation.get("title"), "Conversation title", 200)
    messages = normalize_messages(conversation.get("messages"))
    return title, messages, str(document["format"])


def format_history_text(
    messages: Any,
    *,
    max_chars: int,
    summary_max_chars: int,
) -> dict[str, Any]:
    """Format conversation entries into budgeted ``Role: text`` history lines."""
    history: list[str] = []
    for msg in messages:
        try:
            data = msg if isinstance(msg, dict) else json.loads(msg)
            role = str(data.get("role", "unknown"))
            text = data.get("text", data.get("content", ""))
            history.append(f"{role.capitalize()}: {text}")
        except (json.JSONDecodeError, TypeError, AttributeError):
            continue
    return apply_prompt_budget(
        "\n".join(history),
        max_chars=max_chars,
        summary_max_chars=summary_max_chars,
    )


def read_filesystem_user_chats(
    path: Path | str,
    user_id: str,
    *,
    max_bytes: int = 16 * 1024 * 1024,
) -> dict[str, Any]:
    """Read bounded chat records for a numeric bot user from a filesystem state file."""
    file = Path(path)
    if file.stat().st_size > max_bytes:
        raise ValueError("Legacy metadata file exceeds the migration limit")
    data = json.loads(file.read_text(encoding="utf-8"))
    chats = data.get("users", {}).get(str(user_id), {}).get("chats", {})
    return chats if isinstance(chats, dict) else {}


def read_redis_user_chats(client: Any, user_id: str) -> dict[str, Any]:
    """Read chat metadata entries for a numeric bot user from Redis."""
    return {
        key: json.loads(value)
        for key, value in client.hgetall("user_chats:" + str(user_id)).items()
    }


def read_redis_chat_messages(
    client: Any,
    user_id: str,
    chat_id: str,
    *,
    limit: int = 1000,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Read metadata and bounded message history for a single Redis bot chat."""
    metadata = client.hget("user_chats:" + str(user_id), chat_id)
    if not metadata:
        raise PermissionError("Chat does not belong to your mapped legacy identity")
    chat = json.loads(metadata)
    messages = [
        json.loads(value) for value in client.lrange("chat_history:" + chat_id, -limit, -1)
    ]
    return chat, messages
