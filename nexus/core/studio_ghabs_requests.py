"""Requests of Ghabs that wait for the workspace owner.

Ghabs asks, Studio saves. Only an owner who is signed in can approve, in the Approval
inbox. An approved request is carried out once, for the content and revisions it was
shown with. If Studio stops halfway, it becomes "uncertain" and is never repeated.
"""

import json
import os
import re
import unicodedata
import uuid
from datetime import UTC, datetime, timedelta

from nexus.core.studio_ghabs import PREFIX, clean, fingerprint, own_profile, review_key
from nexus.core.studio_openapi import _validate

COLLECTION = "ghabs-requests"
LIFETIME = timedelta(hours=1)
# Approval and execution follow each other at once. After this a claim was interrupted.
CLAIM = timedelta(seconds=60)
MAX_OPEN = 5
MAX_BYTES = 128 * 1024
CONTENT = ("args", "before", "after", "context")
STALE = "What it depends on has changed, or changes are switched off. Ghabs has to ask again."
MESSAGES = {
    "pending": "Waiting for the owner in Studio's Approval inbox. Nothing has happened yet.",
    "running": "Approved. Studio is carrying it out.",
    "done": "Approved and carried out once.",
    "rejected": "The owner rejected this. Nothing was changed.",
    "expired": "Nobody decided within an hour. Nothing was changed.",
    "changed": STALE + " Nothing was changed.",
    "failed": "Approved, but Studio could not carry it out. Nothing was changed.",
    "uncertain": "Studio stopped halfway or could not confirm the result. It may have been "
    "carried out in part. It will not be repeated. Check it in Studio.",
}
TITLES = {
    "create": "Create",
    "edit": "Change",
    "activate": "Restore a version of",
    "delete": "Delete",
    "launch": "Run",
    "pause": "Pause",
    "cancel": "Cancel",
    "continue_run": "Continue a paused run of",
    "resume": "Retry a failed run of",
}


def _now():
    return datetime.now(UTC)


def _texts(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _texts(item)
    elif isinstance(value, list):
        for item in value:
            yield from _texts(item)
    elif isinstance(value, str):
        yield value


# The Unicode names say which other characters draw nothing. Python's unicodedata has no
# table for the property Default_Ignorable_Code_Point, which means the same.
_BLANK = re.compile("VARIATION SELECTOR|FILLER|JOINER|INHERENT|BLANK")
_EMOJI = {"So", "Sm", "Sk"}


def _in_emoji(text, at):
    """One emoji selector after a symbol, or one joiner between two symbols."""
    before, after = text[at - 1 : at], text[at + 1 : at + 2]
    if text[at] == "\ufe0f":
        if before and before in "0123456789#*":
            return after == "\u20e3"
        return before > "\x7f" and unicodedata.category(before) in _EMOJI
    if text[at] != "\u200d" or not after or unicodedata.category(after) != "So":
        return False
    if before == "\ufe0f":
        return _in_emoji(text, at - 1)
    return before > "\x7f" and unicodedata.category(before) in _EMOJI


def _unseen(text):
    """Characters that show nothing, or make a text look different from what it is."""
    return any(
        (
            unicodedata.category(c) in {"Cc", "Cf", "Co", "Cs", "Cn", "Zl", "Zp"}
            and c not in "\n\r\t"
            or _BLANK.search(unicodedata.name(c, ""))
        )
        and not _in_emoji(text, at)
        for at, c in enumerate(text)
        if c > "\x7e" or c < " "
    )


class GhabsRequests:
    def __init__(self, studio):
        self.studio = studio

    def _path(self, identity):
        return self.studio._path(COLLECTION, identity)

    def _records(self, **where):
        return self.studio.records(COLLECTION, limit=None, **where)

    def _save(self, record, event, **changes):
        now = _now().isoformat()
        record.update(changes, updated_at=now)
        self.studio._write(self._path(record["id"]), record)
        entry = {
            "id": uuid.uuid4().hex,
            "request_id": record["id"],
            "event": event,
            "actor": "ghabs" if event == "requested" else record.get("decided_by"),
            "action": record["action"],
            "resource": record["target"],
            "run_id": record.get("run_id"),
            "project": record["project"],
            "digest": record["digest"],
            "updated_at": now,
        }
        self.studio._write(self.studio._path("ghabs-audit", entry["id"]), entry)
        return record

    def _refresh(self):
        """Close what nobody decided in time and what was interrupted. Needs the lock."""
        for record in self._records(
            project=self.studio.team.project_key, status=("pending", "running")
        ):
            if record["status"] == "pending":
                if datetime.fromisoformat(record["expires_at"]) <= _now():
                    self._save(record, "expired", status="expired")
            elif datetime.fromisoformat(record["claimed_at"]) + CLAIM <= _now():
                self._save(record, "uncertain", status="uncertain")

    @staticmethod
    def public(record):
        return {
            "request_id": record["id"],
            "status": record["status"],
            "action": record["action"],
            "target": record["target"],
            "expires_at": record["expires_at"],
            "message": MESSAGES[record["status"]],
            **{key: record[key] for key in ("run_id", "revision") if record.get(key)},
        }

    def recent(self, project):
        self._refresh()
        return [self.public(r) for r in self._records(project=project)[:20]]

    # Asking

    def create(self, profile, name, args):
        """Save a request, or return the one that already asks for the same."""
        plan = profile.prepare(name, args)
        digest = review_key(profile.project, name, args, plan["revisions"])
        self._refresh()
        for record in self._records(project=profile.project, action=name):
            if record["digest"] == digest and record["status"] in {"pending", "running"}:
                return self.public(record)
            if name == "launch" and record["idempotency_key"] == args["idempotency_key"]:
                if record["intent"] != fingerprint(args):
                    raise ValueError("Submission key already used with different inputs")
                return self.public(record)
        if len(self._records(project=profile.project, status=("pending", "running"))) >= MAX_OPEN:
            raise ValueError("Too many open requests")
        content = {"args": args, **{key: plan[key] for key in CONTENT[1:]}}
        if len(json.dumps(content).encode()) > MAX_BYTES:
            raise ValueError("Too large to review")
        # Only the readable form is kept. If that differs, approval is not possible.
        shown = clean(content, shorten=False)
        blocked = None
        if shown != content:
            blocked = "Part of this looks like a credential and is hidden, so you can't approve it."
        elif any(_unseen(text) for text in _texts(content)):
            blocked = "This contains characters that can't be seen, so you can't approve it."
        now = _now()
        return self.public(
            self._save(
                {
                    "id": uuid.uuid4().hex,
                    "owner_id": "ghabs",
                    "project": profile.project,
                    "action": name,
                    "target": plan["target"],
                    "revisions": plan["revisions"],
                    "digest": digest,
                    "intent": fingerprint(args),
                    "idempotency_key": args.get("idempotency_key"),
                    "blocked": blocked,
                    "created_at": now.isoformat(),
                    "expires_at": (now + LIFETIME).isoformat(),
                    **shown,
                },
                "requested",
                status="pending",
            )
        )

    # Deciding

    def allowed(self, actor):
        """An owner in a signed-in session. No API token, no MCP connection, never Ghabs."""
        team = self.studio.team
        return bool(
            team
            and actor
            and actor.get("role") == "owner"
            and actor.get("session_id")
            and not actor.get("token_id")
            and not actor.get("ghabs_profile")
            and actor.get("nexus_id")
            and actor["nexus_id"] == os.getenv(PREFIX + "GAB_NEXUS_ID")
            and actor["nexus_id"] != "ghabs"
            and team.bindings.get(actor["nexus_id"]) == "owner"
        )

    def _verify(self, record):
        """The profile that may carry this out now, if it is still exactly what was shown."""
        profile = own_profile(self.studio)
        if record["project"] != profile.project or record["action"] not in profile.tools:
            raise PermissionError
        _validate({}, profile.tools[record["action"]]["inputSchema"], record["args"])
        plan = profile.prepare(record["action"], record["args"])
        key = review_key(profile.project, record["action"], record["args"], plan["revisions"])
        if key != record["digest"] or any(plan[k] != record[k] for k in CONTENT[1:]):
            raise ValueError("Changed")
        return profile

    def _current(self, record):
        # A failed check undoes the surrounding SQL transaction, so it gets its own.
        try:
            with self.studio.lock:
                self._verify(record)
            return True
        except Exception:
            return False

    def items(self, actor):
        """Entries for the Approval inbox. Not to be called with the lock held."""
        if not self.allowed(actor):
            return []
        with self.studio.lock:
            self._refresh()
            records = self._records(
                project=self.studio.team.project_key, status=("pending", "uncertain")
            )
        items = []
        for record in records:
            if record.get("checked_at"):
                continue
            if record["status"] == "uncertain":
                problem, actions = MESSAGES["uncertain"], ["checked"]
            else:
                problem = record["blocked"] or (None if self._current(record) else STALE)
                actions = ["reject"] if problem else ["approve", "reject"]
            items.append(
                {
                    "id": "ghabs-" + record["id"],
                    "kind": "ghabs",
                    "source_id": record["id"],
                    "title": f"{TITLES[record['action']]} {record['target']}",
                    "owner_id": "ghabs",
                    "status": record["status"],
                    "updated_at": record["updated_at"],
                    "digest": self._view(record),
                    "actions": actions,
                    "link": None,
                    "detail": {
                        "problem": problem,
                        "request": {
                            key: record.get(key)
                            for key in (
                                *("action", "target", "project", "created_at", "expires_at"),
                                *("revisions", *CONTENT, "run_id"),
                            )
                        },
                    },
                }
            )
        return items

    @staticmethod
    def _view(record):
        return fingerprint([record["id"], record["status"], record["digest"]])

    def decide(self, item, payload, actor):
        """Record the decision of the owner. Approval carries the request out, once."""
        if not self.allowed(actor):
            raise PermissionError(
                "Only an owner who is signed in can decide this. API tokens are refused"
            )
        self.studio.team.assert_execution(actor["nexus_id"])
        action, notes = payload.get("decision"), payload.get("notes") or ""
        if action not in {"approve", "reject", "checked"}:
            raise ValueError("Choose approve or reject")
        if payload.get("confirm") is not True:
            raise ValueError("Review the details and confirm this decision")
        if not isinstance(notes, str) or len(notes) > 2000:
            raise ValueError("Review notes must be text up to 2000 characters")
        path = self._path(item.removeprefix("ghabs-"))
        with self.studio.lock:
            self._refresh()
            if not path.exists():
                raise FileNotFoundError("Review item was resolved or is not visible")
            record = self.studio._read(path)
        # Not under the lock: a failed check would undo what is written next.
        stale = action == "approve" and not record["blocked"] and not self._current(record)
        with self.studio.lock:
            record = self.studio._read(path)
            if record["project"] != self.studio.team.project_key:
                raise PermissionError
            decision = {"decided_by": actor["nexus_id"], "decided_at": _now().isoformat()}
            if action == "checked":
                if record["status"] != "uncertain" or record.get("checked_at"):
                    raise ValueError("Only an uncertain result can be marked as checked")
                record = self._save(
                    record, "checked", checked_at=_now().isoformat(), checked_by=actor["nexus_id"]
                )
                return self.public(record)
            if record["status"] != "pending":
                raise ValueError(f"This request is already {record['status']}")
            if datetime.fromisoformat(record["expires_at"]) <= _now():
                raise ValueError("This request has expired")
            if payload.get("digest") != self._view(record):
                raise ValueError("Review state changed. Open and review it again")
            decision["notes"] = notes
            if action == "reject":
                return self.public(self._save(record, "rejected", status="rejected", **decision))
            if record["blocked"]:
                raise PermissionError(record["blocked"])
            if stale:
                return self.public(self._save(record, "changed", status="changed", **decision))
            # Used up from here on, whatever happens next.
            claim = uuid.uuid4().hex
            self._save(
                record,
                "approved",
                status="running",
                claim=claim,
                claimed_at=_now().isoformat(),
                **decision,
            )
        return self.public(self._run(path, claim))

    def _run(self, path, claim):
        started = finished = False
        try:
            with self.studio.lock:
                record = self.studio._read(path)
                if (
                    record["status"] != "running"
                    or record["claim"] != claim
                    or datetime.fromisoformat(record["claimed_at"]) + CLAIM <= _now()
                ):
                    return record
                if (
                    record["decided_by"] != os.getenv(PREFIX + "GAB_NEXUS_ID")
                    or self.studio.team.bindings.get(record["decided_by"]) != "owner"
                    or datetime.fromisoformat(record["expires_at"]) <= _now()
                ):
                    raise PermissionError
                self.studio.team.assert_execution(record["decided_by"])
                profile = self._verify(record)
                started = True
                result = profile.mutate(record["action"], record["args"], record["id"])
                finished = True
                run = record["action"] in {"launch", "continue_run", "resume", "pause", "cancel"}
                return self._save(
                    record,
                    "done",
                    status="done",
                    **({"run_id": result["id"]} if run else {}),
                    **({"revision": result["revision"]} if "revision" in result else {}),
                )
        except Exception:
            status, extra = self._outcome(record, finished) if started else ("changed", {})
        with self.studio.lock:
            record = self.studio._read(path)
            return self._save(record, status, status=status, **extra)

    def _outcome(self, record, finished):
        """What an error left behind. Without proof that nothing happened: uncertain."""
        if record["action"] == "launch":
            try:
                run = own_profile(self.studio).submitted(record["id"])
            except Exception:
                return "uncertain", {}
            if run:
                # Saved but interrupted: with files, such a run can stay queued forever.
                return "done" if finished else "uncertain", {"run_id": run["id"]}
        return ("failed" if self._current(record) else "uncertain"), {}
