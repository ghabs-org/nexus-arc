"""Messages to a person when one of their runs needs them or ends.

Each person picks one of the saved Telegram, Slack or Discord connections. The message
names the run and links to Studio; it never carries the task, the answer or an error text.

An alert is saved together with the status that caused it, so a restart does not lose it.
Each one is sent at most once: when a send fails, the messaging service may still have
accepted it, so it is not repeated.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import threading
import uuid
from datetime import UTC, datetime, timedelta

log = logging.getLogger(__name__)
EVENTS = ("approval", "failed", "completed")
SERVICES = {"telegram": "Telegram", "slack": "Slack", "discord": "Discord"}
QUIET_SECONDS = 60  # A run that succeeds sooner was most likely watched
EXPIRES = timedelta(hours=6)  # Older alerts say nothing useful any more
KINDS = {
    "chat": "Conversation",
    "workflow": "Workflow",
    "build": "Quick Build",
    "evaluation": "Evaluation",
    "delegation": "Team task",
    "campaign": "Publishing",
    "external": "External task",
    "design": "Design",
}


def _time(value):
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


class StudioRunAlerts:
    def __init__(self, studio):
        self.studio = studio
        self.wake = threading.Event()

    def _path(self, owner):
        key = hashlib.sha256((owner or "desktop").encode()).hexdigest()
        return self.studio._path("run-alerts", key)

    def config(self, owner):
        path = self._path(owner)
        saved = self.studio._read(path) if path.exists() else {}
        return {"revision": 0, "connector_id": "", "events": ["approval", "failed"], **saved}

    def _connections(self):
        for item in self.studio.catalog.list("connectors"):
            data = item["data"]
            if data.get("type") in SERVICES and data.get("enabled") and "send" in data.get("actions", ()):
                yield item

    def _usable(self, connector_id, owner):
        """The connection's settings, checked again for every message."""
        item = next((c for c in self._connections() if c["id"] == connector_id), None)
        if item is None:
            raise ValueError("Choose an enabled Telegram, Slack or Discord connection that can send")
        team = self.studio.team
        if (
            team
            and item["data"].get("credential_scope") == "service"
            and team.bindings.get(owner) != "owner"
        ):
            raise PermissionError("Only a workspace owner can use a shared service connection")
        return item["data"]

    def status(self, actor):
        owner = self.studio.workbench.owner(actor)
        config = self.config(owner)
        choices = []
        for item in self._connections():
            try:
                self._usable(item["id"], owner)
            except PermissionError:
                continue
            choices.append(
                {"id": item["id"], "name": item.get("name") or item["id"],
                 "service": SERVICES[item["data"]["type"]]}
            )
        return {
            "connector_id": config["connector_id"],
            "events": config["events"],
            "revision": config["revision"],
            "problem": config.get("problem"),
            "connections": choices,
        }

    def save(self, payload, actor):
        owner = self.studio.workbench.owner(actor)
        connector, events = payload.get("connector_id", ""), payload.get("events")
        if not isinstance(connector, str) or len(connector) > 96:
            raise ValueError("Choose a saved connection")
        if (
            not isinstance(events, list)
            or any(event not in EVENTS for event in events)
            or (connector and not events)
        ):
            raise ValueError("Choose when to send an alert")
        if connector:
            self._usable(connector, owner)
        with self.studio.lock:
            current = self.config(owner)
            if payload.get("revision") != current["revision"]:
                raise ValueError("This setting changed. Refresh before saving")
            self.studio._write(
                self._path(owner),
                {
                    "owner_id": owner,
                    "connector_id": connector,
                    "events": [event for event in EVENTS if event in events],
                    "revision": current["revision"] + 1,
                    "updated_at": datetime.now(UTC).isoformat(),
                },
            )
        return self.status(actor)

    def test(self, actor):
        """Send one message now, so that the person sees whether the connection works."""
        owner = self.studio.workbench.owner(actor)
        connector = self.config(owner)["connector_id"]
        if not connector:
            raise ValueError("Choose and save a connection first")
        try:
            self._send(owner, connector, "Nexus Studio alerts are on.")
        except Exception as exc:
            log.warning("Test alert could not be sent (%s)", type(exc).__name__)
            raise ValueError(
                "The test alert could not be confirmed. Check the connection's credential and channel"
            ) from None
        return {"sent": True}

    def changed(self, run, previous_status, previous_approvals):
        """Called with every saved run change, inside the same transaction."""
        status = run.get("status")
        if run.get("kind") not in KINDS:
            return
        event = None
        if run.get("awaiting_approval") and run["awaiting_approval"] != previous_approvals:
            event = "approval"
        elif status != previous_status and status in {"failed", "interrupted"}:
            event = "failed"
        elif status != previous_status and status == "completed":
            started, ended = _time(run.get("created_at")), _time(run.get("updated_at"))
            if started and ended and (ended - started).total_seconds() >= QUIET_SECONDS:
                event = "completed"
        if event is None:
            return
        owner = run.get("requester_nexus_id")
        config = self.config(owner)
        if not config["connector_id"] or event not in config["events"]:
            return
        identity = uuid.uuid4().hex
        self.studio._write(
            self.studio._path("run-alert-queue", identity),
            {
                "id": identity,
                "run_id": run["id"],
                "owner_id": owner,
                "event": event,
                "status": "queued",
                "created_at": datetime.now(UTC).isoformat(),
            },
        )
        self.wake.set()

    def _text(self, run, event):
        kind = KINDS[run["kind"]]
        name = run.get("workflow_id") if run["kind"] == "workflow" else None
        what = f"{kind} {name}" if name else kind
        text = {
            "approval": f"{what} is waiting for your approval.",
            "failed": f"{what} stopped before it finished.",
            "completed": f"{what} finished.",
        }[event]
        if self.studio.team:
            view = "inbox" if event == "approval" else "activity"
            text += f"\n{self.studio.team.public_url.rstrip('/')}/#{view}"
        return f"{text}\nRun {run['id'][:8]}"

    def _send(self, owner, connector_id, text):
        data = self._usable(connector_id, owner)
        receipt = asyncio.run(
            asyncio.wait_for(
                self.studio.connections.execute(
                    connector_id,
                    {"action": "send", "arguments": {"text": text}},
                    **({"actor": owner} if self.studio.team else {}),
                    approved=True,
                    expected_data=data,
                ),
                timeout=30,
            )
        )
        if not receipt:
            raise RuntimeError("No delivery receipt")

    def tick(self):
        """Send what is queued. Returns how many alerts were sent."""
        sent = 0
        for row in self.studio.records("run-alert-queue", limit=None):
            path = self.studio._path("run-alert-queue", row["id"])
            with self.studio.lock:
                # Taken before sending: a crash in between loses it rather than sending it twice.
                if not path.exists():
                    continue
                path.unlink(missing_ok=True)
            created = _time(row["created_at"])
            if created is None or datetime.now(UTC) - created > EXPIRES:
                continue
            owner = row.get("owner_id")
            config = self.config(owner)
            if not config["connector_id"] or row["event"] not in config["events"]:
                continue
            problem = None
            try:
                run = self.studio.run(row["run_id"])
                if row["event"] == "approval" and not run.get("awaiting_approval"):
                    continue  # Answered in the meantime
                self._send(owner, config["connector_id"], self._text(run, row["event"]))
                sent += 1
            except FileNotFoundError:
                continue
            except Exception as exc:
                # Not the text: it can hold the messaging token's request address.
                log.warning("Run alert could not be confirmed (%s)", type(exc).__name__)
                problem = "The last alert could not be confirmed. Check the connection."
            if config.get("problem") != problem:
                self._note(owner, config["revision"], problem)
        return sent

    def _note(self, owner, revision, problem):
        with self.studio.lock:
            current = self.config(owner)
            if current["revision"] == revision:
                self.studio._write(self._path(owner), {**current, "problem": problem})


def start(studio, stop):
    def loop():
        while not stop.is_set():
            # Another process may have queued an alert, so look now and then as well.
            studio.run_alerts.wake.wait(15)
            studio.run_alerts.wake.clear()
            if stop.is_set():
                return
            try:
                studio.run_alerts.tick()
            except Exception:
                log.exception("Run alerts could not be processed")

    thread = threading.Thread(target=loop, name="studio-run-alerts", daemon=True)
    thread.start()
    return thread
