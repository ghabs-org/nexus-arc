"""Calendar lifecycle over the existing catalog, workspace lock and job queue."""

import hashlib
import json
import time
import uuid
from datetime import UTC, datetime, timedelta

from nexus.core.studio_calendar import next_occurrence
from nexus.core.studio_operations import _timestamp
from nexus.core.studio_resource_lifecycle import ResourceNotReadyError
from nexus.core.studio_run_checks import ProviderNotReadyError

LOOK_AHEAD = timedelta(hours=24)  # How early a person hears that a run cannot start
READ_AGAIN = timedelta(seconds=10)  # Resources of a run that is not due yet
CHECK_SECONDS = 600  # Provider sign-ins, models and worker images
ALERT_AGAIN = timedelta(hours=23)  # A schedule that runs every few minutes stays quiet
RESOURCE = {"inactive", "changed", "missing"}
PROVIDER = {"sign_in", "model", "worker_image", "access"}


def cadence(data):
    return hashlib.sha256(
        json.dumps(
            {
                **{key: data.get(key) for key in ("run_at", "cron", "interval_seconds")},
                "timezone": data.get("timezone", "UTC") if data.get("cron") else None,
            },
            sort_keys=True,
        ).encode()
    ).hexdigest()


def _reason(exc):
    """A code and a message that hold no prompt values or provider output."""
    if isinstance(exc, ResourceNotReadyError):
        kind, identity = exc.key.split(":", 1)
        what = f"The {kind.rstrip('s')} {identity}"
        if exc.code == "inactive":
            return exc.code, f"{what} is saved but not activated. Activate its build in Quick Build."
        return exc.code, (
            f"{what} changed after it was activated. Review the change and activate its "
            "build again in Quick Build."
        )
    if isinstance(exc, ProviderNotReadyError):
        return exc.code, str(exc)
    if isinstance(exc, PermissionError):
        return "access", "The owner of this schedule may no longer run work in this workspace."
    if isinstance(exc, FileNotFoundError):
        return "missing", "Something this schedule uses no longer exists. Review its target."
    return "setup", "Studio cannot start this run. Review its target, prompt values and access."


class StudioSchedules:
    def __init__(self, studio):
        self.studio = studio

    def state(self, item):
        path = self.studio._path("schedule-state", item["id"])
        state = self.studio._read(path) if path.exists() else {}
        signature = state.get("cadence")
        if state and signature is None:
            # Old records are upgraded from their immutable catalog revision.
            prior = (
                item
                if state.get("resource_revision") == item["revision"]
                else next(
                    (
                        v
                        for v in self.studio.catalog.history("schedules", item["id"])
                        if v["revision"] == state.get("resource_revision")
                    ),
                    None,
                )
            )
            signature = cadence(prior["data"]) if prior else cadence(item["data"])
            if prior is None:
                # Missing history cannot justify replaying an old date. Keep the
                # recorded progress and expose the uncertainty for review.
                state["legacy_timing_unverified"] = True
        if not state or signature != cadence(item["data"]):
            state = {
                "id": item["id"],
                "next_run_at": item["data"]["run_at"],
                # Retain the no-overlap guard even when cadence changes.
                **({"run_id": state["run_id"]} if state.get("run_id") else {}),
            }
        return {
            **state,
            "version": 1,
            "resource_revision": item["revision"],
            "cadence": cadence(item["data"]),
        }

    def details(self, identity, now=None):
        now = now or datetime.now(UTC)
        with self.studio.lock:
            item = self.studio.catalog.get("schedules", identity, archived=True)
            state = self.state(item)
            data = item["data"]
            upcoming, occurrence = [], state.get("next_run_at")
            if occurrence:
                upcoming.append(occurrence)
                for _ in range(4):
                    after = max(now, _timestamp(upcoming[-1]))
                    if data.get("cron"):
                        upcoming.append(
                            next_occurrence(data["cron"], data["timezone"], after).isoformat()
                        )
                    elif data["interval_seconds"]:
                        upcoming.append(
                            (after + timedelta(seconds=data["interval_seconds"])).isoformat()
                        )
                    else:
                        break
            events = [
                r
                for r in self.studio.records("schedule-occurrences", limit=None)
                if r["schedule_id"] == identity
            ]
            events.sort(key=lambda r: (r["claimed_at"], r["id"]), reverse=True)
            for event in events[:100]:
                if event.get("run_id"):
                    try:
                        event["status"] = self.studio.run(event["run_id"])["status"]
                    except FileNotFoundError:
                        event["status"] = "run-unavailable"
            return {
                "version": 1,
                "schedule": item,
                "state": state,
                "upcoming": upcoming,
                "occurrences": events[:100],
                "older_occurrences": max(0, len(events) - 100),
            }

    def enabled(self, identity, payload):
        if type(payload.get("enabled")) is not bool:
            raise ValueError("Enabled must be true or false")
        with self.studio.lock:
            item = self.studio.catalog.get("schedules", identity)
            if type(payload.get("revision")) is not int or payload["revision"] != item["revision"]:
                raise ValueError("Schedule changed; reopen its current revision")
            normalized = self.state(item)
            saved = self.studio.catalog.save(
                "schedules",
                {
                    "id": identity,
                    "revision": item["revision"],
                    "name": item["name"],
                    "description": item["description"],
                    "data": {**item["data"], "enabled": payload["enabled"]},
                },
            )
            self.studio._write(self.studio._path("schedule-state", identity), normalized)
            return saved

    def tick(self, now=None):
        now = now or datetime.now(UTC)
        if not isinstance(now, datetime) or now.utcoffset() is None:
            raise ValueError("Schedule dates must include a timezone")
        now = now.astimezone(UTC)
        upcoming = []
        for candidate in self.studio.catalog.list("schedules"):
            with self.studio.lock:
                # The listing can predate a pause/edit in another worker.
                item = self.studio.catalog.get("schedules", candidate["id"], archived=True)
                data = item["data"]
                if item["archived"] or not data["enabled"]:
                    continue
                state = self.state(item)
                due_at = state.get("next_run_at")
                late = bool(due_at) and _timestamp(due_at) <= now
                if not due_at:
                    continue
                if not late:
                    reads = self.studio.operations.schedule_reads
                    revision, at = reads.get(item["id"], (None, now))
                    if revision == item["revision"] and abs(now - at) < READ_AGAIN:
                        continue
                    reads[item["id"]] = (item["revision"], now)
                try:
                    self.studio.resource_lifecycle.assert_launch("schedules:" + item["id"])
                except (ValueError, FileNotFoundError) as exc:
                    # Preserve the due time until its reviewed build can activate.
                    self._problem(item, due_at, late, now, *_reason(exc))
                    continue
                if not late:
                    self._solved(item, RESOURCE)
                    upcoming.append((item, due_at))
                    continue
                if state.get("run_id"):
                    previous = self.studio.run(state["run_id"])
                    if previous["status"] in {"queued", "running", "waiting"}:
                        if previous["status"] == "waiting":
                            self._problem(
                                item, due_at, late, now, "previous",
                                "The previous run is still waiting for an answer. "
                                "This one starts when that run ends.",
                            )
                        continue
                due = state["next_run_at"]
                if data.get("cron"):
                    next_run = next_occurrence(data["cron"], data["timezone"], now).isoformat()
                else:
                    next_run = (
                        (now + timedelta(seconds=data["interval_seconds"])).isoformat()
                        if data["interval_seconds"]
                        else None
                    )
                occurrence = {
                    "version": 1,
                    "id": uuid.uuid4().hex,
                    "schedule_id": item["id"],
                    "schedule_revision": item["revision"],
                    "owner_id": item.get("owner_id"),
                    "due_at": due,
                    "claimed_at": now.isoformat(),
                    "status": "claimed",
                }
                path = self.studio._path("schedule-state", item["id"])
                state.update(
                    next_run_at=next_run,
                    claimed_at=now.isoformat(),
                    updated_at=now.isoformat(),
                    last_error=None,
                )
                # SQL holds state, occurrence and enqueue in one workspace transaction.
                # File state claims before dispatch; a crash never auto-replays an
                # unconfirmed external effect. Its claimed event remains inspectable.
                self.studio._write(path, state)
                event_path = self.studio._path("schedule-occurrences", occurrence["id"])
                self.studio._write(event_path, occurrence)
                try:
                    from nexus.core.studio_ghabs import scheduled_context

                    context = scheduled_context(self.studio, item)
                    run = self.studio.operations.launch_target(
                        data,
                        data["task"],
                        item.get("owner_id"),
                        **({"context": context} if context else {}),
                    )
                    state["run_id"] = occurrence["run_id"] = run["id"]
                    occurrence["status"] = "queued"
                    self._solved(item)
                except (ValueError, OSError, PermissionError) as exc:
                    self._problem(item, due, True, now, *_reason(exc))
                    state["last_error"] = (
                        "Schedule dispatch failed; review target, prompt values and account access"
                    )
                    occurrence["status"] = "dispatch-failed"
                self.studio._write(event_path, occurrence)
                self.studio._write(path, state)
        for item, due_at in upcoming:
            self._look_ahead(item, due_at, now)

    # Runs that cannot start

    def _saved(self, identity):
        path = self.studio._path("schedule-problems", identity)
        return self.studio._read(path) if path.exists() else {}

    def _look_ahead(self, item, due_at, now):
        """Check the providers of a run that starts soon. Not under the lock: it can ask Docker."""
        if _timestamp(due_at) - now > LOOK_AHEAD and self._saved(item["id"]).get("code") not in PROVIDER:
            return
        checked = self.studio.operations.schedule_checks
        revision, at = checked.get(item["id"], (None, 0))
        if revision == item["revision"] and time.monotonic() - at < CHECK_SECONDS:
            return
        checked[item["id"]] = (item["revision"], time.monotonic())
        found = None
        try:
            self.studio.run_checks.before_schedule(item["data"], item.get("owner_id"))
        except (ValueError, PermissionError, FileNotFoundError) as exc:
            found = _reason(exc)
        except OSError:
            return  # Not known, so not a problem
        with self.studio.lock:
            current = self.studio.catalog.get("schedules", item["id"], archived=True)
            if current["revision"] != item["revision"] or self.state(current)["next_run_at"] != due_at:
                return
            if found:
                self._problem(item, due_at, False, now, *found)
            else:
                # A missed run whose cause this check cannot see stays visible
                self._solved(item, PROVIDER if self._saved(item["id"]).get("late") else None)

    def _problem(self, item, due_at, late, now, code, message):
        """Save why a run cannot start, and tell its owner once per missed or coming run."""
        saved = self._saved(item["id"])
        record = {
            "id": item["id"],
            "revision": item["revision"],
            "owner_id": item.get("owner_id"),
            "due_at": due_at,
            "late": late,
            "code": code,
            "message": message,
            "since": saved["since"] if saved.get("code") == code else now.isoformat(),
            "alerts": dict(saved.get("alerts", {})),
        }
        phase = "late" if late else "ahead"
        last = record["alerts"].get(phase)
        missed = record["alerts"].get("late")
        if last is None:
            wanted = True
        elif last["due_at"] == due_at:
            wanted = last["code"] != code
        else:
            wanted = now - _timestamp(last["at"]) >= ALERT_AGAIN
        if (
            wanted
            and not (
                phase == "ahead"
                and missed
                and missed["code"] == code
                and now - _timestamp(missed["at"]) < ALERT_AGAIN
            )
            and _timestamp(due_at) - now <= LOOK_AHEAD
            and self.studio.run_alerts.schedule_problem(item, record)
        ):
            record["alerts"][phase] = {"at": now.isoformat(), "due_at": due_at, "code": code}
        if record != saved:
            self.studio._write(self.studio._path("schedule-problems", item["id"]), record)

    def _solved(self, item, codes=None):
        saved = self._saved(item["id"])
        if saved.get("code") and (
            codes is None or saved["code"] in codes or saved["revision"] != item["revision"]
        ):
            # What was already sent stays known, so a problem that comes and goes stays quiet
            self.studio._write(
                self.studio._path("schedule-problems", item["id"]),
                {**saved, "code": None, "message": None},
            )

    def problems(self, actor):
        """Enabled schedules that cannot start or did not start. Only people who may see its runs see why."""
        found, team = [], self.studio.team
        for item in self.studio.catalog.list("schedules"):
            saved = self._saved(item["id"]) if item["data"]["enabled"] else {}
            if not saved.get("code"):
                continue
            mine = not team or team.visible(saved, actor)
            found.append(
                {
                    **{key: saved[key] for key in ("id", "owner_id", "due_at", "late", "since")},
                    "name": item["name"],
                    "code": saved["code"] if mine else "hidden",
                    "message": saved["message"] if mine else "Its owner can see the reason.",
                }
            )
        return found
