"""Messages to a person when one of their runs needs them, ends or cannot start.

Each person picks one of the saved Telegram, Slack or Discord connections. The message
names the run or schedule and links to Studio; it never carries the task, the answer or
an error text. An approval that nobody answers is repeated after a while, then once a day.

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
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)
EVENTS = ("approval", "failed", "completed")
SERVICES = {"telegram": "Telegram", "slack": "Slack", "discord": "Discord"}
QUIET_SECONDS = 60  # A run that succeeds sooner was most likely watched
EXPIRES = timedelta(hours=6)  # Older alerts say nothing useful any more
REMIND_HOURS = (0, 1, 4, 24)  # 0 is never
REMIND_AGAIN = timedelta(hours=24)
REMINDERS = 7  # Per waiting approval
# Why a scheduled run cannot start, without names or text from the run itself
SCHEDULE_REASONS = {
    "inactive": "the build it uses is not activated",
    "changed": "something it uses changed after it was activated",
    "missing": "something it uses no longer exists",
    "previous": "its previous run is still waiting for an answer",
    "sign_in": "a provider sign-in has expired",
    "model": "a provider refused the chosen model",
    "worker_image": "the worker image is missing on the server",
    "access": "its owner may no longer run work here",
    "setup": "its settings need a review",
}
# A run stopped by one of these keeps its due time
HELD = {"inactive", "changed", "missing", "previous"}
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
        return {
            "revision": 0,
            "connector_id": "",
            "events": ["approval", "failed"],
            "remind_hours": 4,
            **saved,
        }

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
            "remind_hours": config["remind_hours"],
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
            remind = payload.get("remind_hours", current["remind_hours"])
            if type(remind) is not int or remind not in REMIND_HOURS:
                raise ValueError("Choose when to repeat an alert about a waiting approval")
            self.studio._write(
                self._path(owner),
                {
                    "owner_id": owner,
                    "connector_id": connector,
                    "events": [event for event in EVENTS if event in events],
                    "remind_hours": remind,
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
        if event == "approval":
            self.studio._write(
                self.studio._path("run-alert-reminders", run["id"]),
                {
                    "id": run["id"],
                    "owner_id": owner,
                    "since": datetime.now(UTC).isoformat(),
                    "sent": 0,
                },
            )
        self._queue(owner, event, run_id=run["id"])

    def _queue(self, owner, event, **values):
        """Save an alert for sending. False when this person does not want it."""
        config = self.config(owner)
        if not config["connector_id"] or event not in config["events"]:
            return False
        identity = uuid.uuid4().hex
        self.studio._write(
            self.studio._path("run-alert-queue", identity),
            {
                "id": identity,
                "owner_id": owner,
                "event": event,
                "status": "queued",
                "created_at": datetime.now(UTC).isoformat(),
                **values,
            },
        )
        self.wake.set()
        return True

    def schedule_problem(self, item, problem):
        """A scheduled run cannot start, or did not start. Part of the ``failed`` alerts."""
        return self._queue(
            item.get("owner_id"),
            "failed",
            schedule_id=item["id"],
            code=problem["code"],
            due_at=problem["due_at"],
            late=problem["late"],
        )

    def _schedule_text(self, row):
        """The message about a schedule, or None when it is solved by now."""
        item = self.studio.catalog.get("schedules", row["schedule_id"], archived=True)
        path = self.studio._path("schedule-problems", row["schedule_id"])
        problem = self.studio._read(path) if path.exists() else {}
        if item["archived"] or not item["data"]["enabled"] or problem.get("code") != row["code"]:
            return None
        zone = item["data"].get("timezone") or "UTC"
        due = datetime.fromisoformat(row["due_at"]).astimezone(ZoneInfo(zone))
        when = f"{due:%a} {due.day} {due:%b}, {due:%H:%M} ({zone})"
        verb = "did not start" if row["late"] else "will not be able to start"
        text = f"Schedule {item['name']} {verb} on {when}: {SCHEDULE_REASONS[row['code']]}."
        if row["late"] and row["code"] in HELD:
            text += " It starts as soon as this is solved. Pause the schedule if you no longer want it."
        if self.studio.team:
            text += f"\n{self.studio.team.public_url.rstrip('/')}/#schedules"
        return text

    def _remind(self, now=None):
        """Queue another alert for approvals that are still waiting."""
        now = now or datetime.now(UTC)
        for listed in self.studio.records("run-alert-reminders", limit=None):
            path = self.studio._path("run-alert-reminders", listed["id"])
            with self.studio.lock:
                if not path.exists():
                    continue
                row = self.studio._read(path)
                try:
                    run = self.studio.run(row["id"])
                except FileNotFoundError:
                    run = {}
                if (
                    run.get("status") != "waiting"
                    or not run.get("awaiting_approval")
                    or row["sent"] >= REMINDERS
                ):
                    path.unlink(missing_ok=True)
                    continue
                hours = self.config(row["owner_id"])["remind_hours"]
                if not hours:
                    continue
                last = row.get("last")
                due = _time(last) + REMIND_AGAIN if last else _time(row["since"]) + timedelta(hours=hours)
                if now < due:
                    continue
                if self._queue(row["owner_id"], "approval", run_id=row["id"], since=row["since"]):
                    self.studio._write(
                        path, {**row, "sent": row["sent"] + 1, "last": now.isoformat()}
                    )

    def _text(self, run, event, since=None):
        kind = KINDS[run["kind"]]
        name = run.get("workflow_id") if run["kind"] == "workflow" else None
        what = f"{kind} {name}" if name else kind
        waiting = "is waiting for your approval."
        if since:
            hours = max(1, int((datetime.now(UTC) - _time(since)).total_seconds() // 3600))
            count, unit = (hours, "hour") if hours < 48 else (hours // 24, "day")
            waiting = f"has been waiting for your approval for {count} {unit}{'s' if count > 1 else ''}."
        text = {
            "approval": f"{what} {waiting}",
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
        self._remind()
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
                if row.get("schedule_id"):
                    text = self._schedule_text(row)
                    if text is None:
                        continue  # Solved in the meantime
                else:
                    run = self.studio.run(row["run_id"])
                    if row["event"] == "approval" and not run.get("awaiting_approval"):
                        continue  # Answered in the meantime
                    text = self._text(run, row["event"], row.get("since"))
                self._send(owner, config["connector_id"], text)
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
