"""How long finished runs are kept.

An hourly sweep removes finished runs that have not changed for the chosen number of
days, together with their steps, saved workflow state and checkpoints. It keeps
conversations, agents, workflows, builds, files, the audit log and the usage records
that spending and token totals are added up from.

A run stays, whatever its age, while something else still uses it: a build, an
evaluation report, a rating, or a task of a linked agent.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections import Counter
from datetime import UTC, datetime, timedelta

DEFAULT_DAYS = 90
MAX_DAYS = 3650
NOTICE_DAYS = 7  # Before the first removal, so that an owner can change the setting
SWEEP_SECONDS = 3600
BATCH = 50  # Runs removed under one hold of the workspace lock
FINISHED = ("completed", "failed", "cancelled", "interrupted")

# Records named after their run, which go with it
DETAILS = (
    "graph-runs",
    "yaml-runs",
    "checkpoint-index",
    "checkpoint-snapshots",
    "build-responses",
    "evaluation-progress",
    "execution-sequences",
    "run-budgets",
    "run-requests",
    "transcriptions",
)
# Records that name their run in ``run_id``, which go with it
STEPS = ("execution-events", "node-traces", "events")
# Records named after a run that show it is still needed
USERS = (
    "evaluation-reports",
    "external-runs",
    "openclaw-runs",
    "a2a-tasks",
    "link-tasks",
    "job-resumptions",
    "notification-pending",
)


class StudioRetention:
    def __init__(self, studio):
        self.studio = studio
        self._next = 0.0

    def _path(self, name="workspace"):
        return self.studio._path("retention", name)

    def config(self):
        path = self._path()
        saved = self.studio._read(path) if path.exists() else {}
        return {"revision": 0, "days": DEFAULT_DAYS, "starts_at": None, **saved}

    @staticmethod
    def _days(value):
        if value is not None and (type(value) is not int or not 1 <= value <= MAX_DAYS):
            raise ValueError(f"Keep finished runs for 1 to {MAX_DAYS} days, or leave it empty")
        return value

    def _assert_owner(self, actor):
        if self.studio.team and (not actor or actor["role"] != "owner"):
            raise PermissionError("Only a workspace owner changes how long runs are kept")

    def status(self, actor):
        config = self.config()
        return {
            "days": config["days"],
            "revision": config["revision"],
            "starts_at": config["starts_at"],
            "can_edit": not self.studio.team or bool(actor and actor["role"] == "owner"),
        }

    def save(self, payload, actor):
        """Set ``days``, or None to keep every run. The owner has seen the preview."""
        self._assert_owner(actor)
        with self.studio.lock:
            current = self.config()
            if payload.get("revision") != current["revision"]:
                raise ValueError("This setting changed. Refresh before saving")
            if "days" not in payload:
                raise ValueError("Choose how many days to keep finished runs")
            now = datetime.now(UTC).isoformat()
            self.studio._write(
                self._path(),
                {
                    **current,
                    "id": "workspace",
                    "days": self._days(payload["days"]),
                    "revision": current["revision"] + 1,
                    "starts_at": now,
                    "updated_at": now,
                },
            )
            self._next = 0.0
            return self.status(actor)

    def preview(self, days, actor):
        """What the setting would remove now: how many runs, their kinds and the oldest one."""
        self._assert_owner(actor)
        due = self._due(self._days(days))
        needed = {run["id"] for run in due if self._needed(run)}
        removed = [run for run in due if run["id"] not in needed]
        return {
            "days": days,
            "remove": len(removed),
            "kinds": dict(Counter(run.get("kind") or "workflow" for run in removed)),
            "oldest": min((run["updated_at"] for run in removed), default=None),
            "still_used": len(needed),
        }

    def _due(self, days, **where):
        if days is None:
            return []
        cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat()
        return self.studio.records(
            "runs", limit=None, before=("updated_at", cutoff), status=FINISHED, **where
        )

    def _needed(self, run):
        studio, identity = self.studio, run["id"]
        if any(studio._path(collection, identity).exists() for collection in USERS):
            return True
        if run.get("build_id") and studio._path("builds", run["build_id"]).exists():
            return True
        return bool(studio.records("response-feedback", limit=1, run_id=identity))

    def tick(self):
        """Sweep once an hour. The first sweep of a workspace waits for the notice period."""
        if time.monotonic() < self._next:
            return 0
        self._next = time.monotonic() + SWEEP_SECONDS
        with self.studio.lock:
            config = self.config()
            if config["starts_at"] is None:
                start = datetime.now(UTC) + timedelta(days=NOTICE_DAYS)
                config.update(id="workspace", starts_at=start.isoformat())
                self.studio._write(self._path(), config)
        if config["starts_at"] > datetime.now(UTC).isoformat():
            return 0
        return self.sweep(config["days"])

    def sweep(self, days):
        """Remove what is due. Returns how many runs were removed."""
        due = [run["id"] for run in self._due(days)]
        removed = 0
        for start in range(0, len(due), BATCH):
            with self.studio.lock:
                # Read again under the lock: a run may have been resumed or used since.
                batch = [
                    run
                    for run in self._due(days, id=tuple(due[start : start + BATCH]))
                    if not self._needed(run)
                ]
                if batch:
                    self._remove(batch)
                    removed += len(batch)
        if removed:
            logging.getLogger(__name__).info(
                "Removed %d finished runs older than %s days", removed, days
            )
        return removed

    def _remove(self, runs):
        """Remove runs and their details; each run record goes last, so a crash is retried."""
        studio, identities = self.studio, tuple(run["id"] for run in runs)
        workflows = []
        for identity in identities:
            path = studio._path("yaml-runs", identity)
            if path.exists() and studio._read(path).get("runtime_id"):
                workflows.append(studio._read(path)["runtime_id"])
        for collection in STEPS:
            self._delete(collection, "run_id", identities)
        if workflows:
            self._delete("yaml-audit", "workflow_id", tuple(workflows))
        for identity in workflows:
            studio._path("yaml-runtime", identity).unlink(missing_ok=True)
        for identity in identities:
            for collection in DETAILS:
                studio._path(collection, identity).unlink(missing_ok=True)
            studio._path("checkpoints", identity, "sqlite").unlink(missing_ok=True)
        if studio.sql_state:
            studio.sql_state.delete_jobs(identities)
        self._remember(runs)
        for identity in identities:
            studio._path("runs", identity).unlink(missing_ok=True)

    def _delete(self, collection, field, values):
        if self.studio.sql_state:
            self.studio.sql_state.delete_where(collection, **{field: values})
            return
        for path in self.studio._path(collection, "index").parent.glob("*.json"):
            with contextlib.suppress(ValueError, OSError):
                if self.studio._read(path).get(field) in values:
                    path.unlink(missing_ok=True)

    def _remember(self, runs):
        """Count removed runs, so that the run metric never goes down."""
        path = self._path("removed")
        totals = self.removed()
        for run in runs:
            owner = run.get("owner_id") or run.get("requester_nexus_id") or ""
            totals[(run.get("kind"), run.get("status"), owner)] += 1
        rows = [[*key, number] for key, number in totals.items()]
        self.studio._write(path, {"id": "removed", "runs": rows})

    def removed(self, owner=None) -> Counter:
        """Removed runs by (kind, status, owner)."""
        path = self._path("removed")
        rows = self.studio._read(path)["runs"] if path.exists() else []
        return Counter(
            {
                (kind, status, by): number
                for kind, status, by, number in rows
                if owner is None or by == owner
            }
        )


def start(studio, stop):
    def loop():
        while not stop.wait(60):
            try:
                studio.retention.tick()
            except Exception:
                logging.getLogger(__name__).exception("Old runs could not be removed")

    thread = threading.Thread(target=loop, name="studio-retention", daemon=True)
    thread.start()
    return thread
