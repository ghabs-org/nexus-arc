"""Operator-owned workflow and GCP notifications; never accept an agent destination."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

log = logging.getLogger(__name__)
_TERMINAL = {"completed", "failed", "cancelled", "interrupted"}
_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")
_METRIC = re.compile(r"[a-z][a-z0-9_]{0,63}")
_CHANNEL = re.compile(r"-?[a-zA-Z0-9]{1,64}")
_CHANNEL_IDS = {
    "slack": re.compile(r"[CGD][A-Z0-9]+"),
    "discord": re.compile(r"[1-9][0-9]{0,20}"),
    "telegram": re.compile(r"-?[1-9][0-9]{0,20}"),
}
_FILE = "NEXUS_STUDIO_NOTIFICATION_RULES_FILE"


def rule_id(value):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError("Notify requires a literal operator rule ID")
    return value


def _digest(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def _load(path):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate notification configuration field")
            result[key] = value
        return result

    with Path(path).open(encoding="utf-8") as handle:
        rules = json.load(handle, object_pairs_hook=unique)
    if not isinstance(rules, dict) or len(rules) > 20:
        raise ValueError("Configure up to 20 notification rules")
    for identity, rule in rules.items():
        rule_id(identity)
        if not isinstance(rule, dict):
            raise ValueError("Notification rules must be objects")
        common = {"kind", "mode", "connector_id", "connector_revision", "channel"}
        kinds = {
            "workflow": {"workflow_id", "trigger"},
            "gcp": {"target", "metric", "threshold"},
        }
        kind = rule.get("kind")
        if not isinstance(kind, str) or kind not in kinds or set(rule) != common | kinds[kind]:
            raise ValueError("Invalid notification rule fields")
        rule_id(rule["connector_id"])
        if (
            rule["mode"] not in ("preview", "live")
            or type(rule["connector_revision"]) is not int
            or rule["connector_revision"] < 1
            or not isinstance(rule["channel"], str)
            or not _CHANNEL.fullmatch(rule["channel"])
        ):
            raise ValueError("Pin a saved connector revision and literal channel ID")
        if kind == "workflow":
            rule_id(rule["workflow_id"])
            if rule["trigger"] not in ("terminal", "step"):
                raise ValueError("Use terminal or step for workflow notifications")
        else:
            rule_id(rule["target"])
            if (
                not isinstance(rule["metric"], str)
                or not _METRIC.fullmatch(rule["metric"])
                or type(rule["threshold"]) not in (int, float)
                or not -1e12 <= rule["threshold"] <= 1e12
            ):
                raise ValueError("Use an explicit GCP metric and finite numeric threshold")
    return rules


def _timestamp(value):
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.astimezone(UTC) if stamp.tzinfo else None
    except (TypeError, ValueError):
        return None


def _bucket(now):
    delayed = now - timedelta(minutes=5)
    return delayed.replace(minute=delayed.minute // 5 * 5, second=0, microsecond=0)


class StudioNotifications:
    def __init__(self, studio, *, rules_path=None, monitoring_factory=None):
        self.studio = studio
        self.rules_path = rules_path if rules_path is not None else os.environ.get(_FILE)
        self.monitoring_factory = monitoring_factory
        self.monitoring = None
        self.stop = threading.Event()
        self.worker = None
        self.pending = set()
        self.rescan = None
        self.operator = os.getenv("NEXUS_STUDIO_NOTIFICATION_OWNER") if studio.team else None
        self.enabled = bool(self.rules_path) and (not studio.team or bool(self.operator))

    def start(self):
        if not self.enabled or self.worker is not None:
            return

        def loop():
            while not self.stop.is_set():
                try:
                    self.tick()
                except Exception:
                    log.warning("Studio notification rules could not be processed")
                self.stop.wait(10)

        self.worker = threading.Thread(target=loop, name="nexus-notifications", daemon=True)
        self.worker.start()

    def close(self):
        self.stop.set()
        if self.worker:
            self.worker.join(timeout=2)

    def changed(self, run):
        if self.enabled and run.get("kind") == "workflow" and run.get("status") in _TERMINAL:
            if self.studio.sql_state:
                self.studio._write(
                    self.studio._path("notification-pending", run["id"]),
                    {"id": run["id"], "updated_at": run.get("updated_at"), "status": run["status"]},
                )
                return
            with self.studio.lock:
                if self.rescan is not None:
                    self.pending.add(run["id"])

    def _reviewer(self, actor):
        if self.studio.team:
            if not actor or actor.get("role") != "owner" or actor.get("token_id"):
                raise PermissionError("Notification history requires an owner session")
            self.studio.team.assert_execution(actor["nexus_id"])

    def overview(self, history=False, actor=None):
        if history:
            self._reviewer(actor)
        result = {"enabled": self.enabled, "rules": [], "deliveries": []}
        result["running"] = bool(self.worker and self.worker.is_alive())
        if not self.enabled:
            result["reason"] = (
                "Configure notification rules and owner"
                if self.studio.team
                else "No operator rules file"
            )
            return result
        try:
            rules = _load(self.rules_path)
        except Exception:
            result.update(enabled=False, reason="Check operator rules file")
            return result
        for identity, rule in rules.items():
            try:
                self._connection(rule)
                ready = True
            except Exception:
                ready = False
            active = (
                rule["kind"] != "workflow"
                or self.studio._path("notification-rules", _digest(identity, rule)).exists()
            )
            result["rules"].append(
                {
                    "id": identity,
                    "ready": ready and active,
                    "state": "blocked" if not ready else "ready" if active else "initializing",
                    "mode": rule["mode"],
                    "workflow_id": rule.get("workflow_id"),
                    "trigger": rule.get("trigger"),
                }
            )
        if history:
            result["deliveries"] = self.studio.records("notification-deliveries")
            for row in result["deliveries"]:
                if self.expired_claim(row):
                    row["status"] = "uncertain"

        return result

    @staticmethod
    def expired_claim(row):
        stamp = _timestamp(row.get("updated_at"))
        return (
            row.get("status") == "claimed"
            and stamp is not None
            and datetime.now(UTC) - stamp > timedelta(minutes=5)
        )

    def validate(self, workflow_id, document):
        nodes = [n for n in document.get("graph", {}).get("nodes", []) if n.get("kind") == "notify"]
        if not nodes:
            return
        status = self.overview()
        for node in nodes:
            self.require_rule(workflow_id, node["notification_rule"], status)

    @staticmethod
    def require_rule(workflow_id, identity, status):
        if not any(
            r["ready"] and r["workflow_id"] == workflow_id and r["id"] == identity
            for r in status["rules"]
        ):
            raise ValueError(
                "Notify unavailable. "
                + status.get(
                    "reason", "Check workflow rule, scheduler activation and connector revision"
                )
            )

    def reconcile(self, payload, actor=None):
        self._reviewer(actor)
        if not self.enabled:
            raise PermissionError("Notifications unavailable")
        action = payload.get("action")
        if action not in ("acknowledge", "retry"):
            raise ValueError("Choose acknowledge or retry")
        with self.studio.lock:
            identity = rule_id(payload.get("rule"))
            rule = _load(self.rules_path).get(identity)
            if not rule or rule["mode"] != "live":
                raise ValueError("Live rule unavailable")
            path = self.studio._path(
                "notification-deliveries", _digest(identity, rule, payload.get("event"))
            )
            row = self.studio._read(path)
            if (row["status"] != "uncertain" and not self.expired_claim(row)) or row[
                "updated_at"
            ] != payload.get("updated_at"):
                raise ValueError("Delivery changed. Refresh first")
            if action == "retry":
                if payload.get("confirmed_missing") is not True:
                    raise ValueError("Check the destination before retrying")
                data = self._connection(rule)
                row["attempts"] = row.get("attempts", 1) + 1
            row["reviewed_by"] = actor["nexus_id"] if actor else "desktop"
            row.update(
                status="claimed" if action == "retry" else "acknowledged",
                updated_at=datetime.now(UTC).isoformat(),
            )
            self.studio._write(path, row)
        if action == "retry":
            self._deliver((path, row), rule, data)
        return {"status": row["status"]}

    def mark_step(self, run_id, identity):
        rule_id(identity)
        # A step always records an intent. Only the operator's matching rule can deliver it.
        with self.studio.lock:
            run = self.studio.run(run_id)
            self.require_rule(run.get("workflow_id"), identity, self.overview())
            steps = run.get("notification_steps", [])
            if identity not in steps:
                self.studio._update_run(run_id, notification_steps=[*steps, identity])
        return {"notification_rule": identity, "status": "recorded"}

    def _connection(self, rule):
        record = self.studio.catalog.get("connectors", rule["connector_id"])
        data = record["data"]
        if self.studio.team:
            team = self.studio.team
            if (
                team.bindings.get(self.operator) != "owner"
                or data.get("credential_scope") != "service"
            ):
                raise PermissionError("Hosted delivery needs an owner and service credentials")
            team.assert_execution(self.operator)
        channel_pattern = _CHANNEL_IDS.get(data.get("type"))
        if (
            record["revision"] != rule["connector_revision"]
            or channel_pattern is None
            or not channel_pattern.fullmatch(rule["channel"])
            or data.get("channel") != rule["channel"]
            or not data.get("enabled")
            or "send" not in data.get("actions", ())
        ):
            raise PermissionError("Notification connector binding changed or is disabled")
        # A Discord webhook can post to a different channel than the saved ID.
        if data.get("type") == "discord" and (data.get("webhook_url") or data.get("webhook_env")):
            raise PermissionError("Use a Discord bot for a pinned notification channel")
        return data

    def _claim(self, identity, rule, event, text, now):
        path = self.studio._path("notification-deliveries", _digest(identity, rule, event))
        if path.exists():
            return None
        record = {
            "rule": identity,
            "event": event,
            "mode": rule["mode"],
            "text": text,
            "status": "preview" if rule["mode"] == "preview" else "claimed",
            "updated_at": datetime.now(UTC).isoformat()
            if rule["mode"] == "live"
            else now.isoformat(),
        }
        self.studio._write(path, record)
        if record["status"] == "preview":
            log.info("Notification preview [%s]: %s", identity, text)
            return None
        return path, record

    def _deliver(self, claim, rule, data):
        if not claim:
            return
        path, record = claim
        try:
            with self.studio.lock:
                if self.studio._read(path) != record or self.expired_claim(record):
                    return
            if (
                self.stop.is_set()
                or _load(self.rules_path).get(record["rule"]) != rule
                or self._connection(rule) != data
            ):
                raise PermissionError("Notification binding is no longer active")
            result = asyncio.run(
                asyncio.wait_for(
                    self.studio.connections.execute(
                        rule["connector_id"],
                        {"action": "send", "arguments": {"text": record["text"]}},
                        **({"actor": self.operator} if self.studio.team else {}),
                        approved=True,
                        expected_data=data,
                    ),
                    timeout=45,
                )
            )
            if not result:
                raise RuntimeError("No delivery receipt")
        except Exception:
            # Claims survive a crash; never retry a potentially accepted external post.
            record["status"] = "uncertain"
            log.warning("Notification outcome uncertain for rule %s", record["rule"])
        else:
            record["status"] = "sent"
        with self.studio.lock:
            current = self.studio._read(path)
            if current.get("status") == "claimed" and current["updated_at"] == record["updated_at"]:
                self.studio._write(path, record)

    def _workflow(self, identity, rule, data, now, runs):
        key = _digest(identity, rule)
        state_path = self.studio._path("notification-rules", key)
        with self.studio.lock:
            if not state_path.exists():
                self.studio._write(state_path, {"started_at": now.isoformat()})
                return
            start = _timestamp(self.studio._read(state_path)["started_at"])
        for run in runs:
            if self.stop.is_set():
                return
            status, run_id = run.get("status"), run.get("id")
            created = _timestamp(run.get("created_at"))
            if (
                run.get("kind") != "workflow"
                or run.get("workflow_id") != rule["workflow_id"]
                or status not in _TERMINAL
                or not isinstance(run_id, str)
                or not _ID.fullmatch(run_id)
                or created is None
                or created < start
                or (
                    rule["trigger"] == "step"
                    and status == "completed"
                    and identity not in run.get("notification_steps", ())
                )
            ):
                continue
            text = f"Workflow {rule['workflow_id']}: {status}. Studio run: {run_id}."
            with self.studio.lock:
                claim = self._claim(identity, rule, run_id, text, now)
            self._deliver(claim, rule, data)

    def _sample(self, rule, bucket):
        try:
            if self.monitoring is None:
                if self.monitoring_factory is None:
                    from nexus.connectors.gcp import ObservabilityConnector

                    self.monitoring_factory = ObservabilityConnector.from_env
                self.monitoring = self.monitoring_factory()
            metric = self.monitoring.check_metric(rule["target"], rule["metric"], end=bucket)
            value = metric.get("latest")
            if (
                metric["status"] == "ok"
                and _timestamp(metric.get("latest_at")) == bucket
                and type(value) in (float, int)
                and math.isfinite(value)
            ):
                return value
        except Exception:
            log.warning("GCP notification metric unavailable for target %s", rule["target"])
        return None

    def _gcp(self, identity, rule, data, now):
        bucket = _bucket(now)
        path = self.studio._path("notification-rules", _digest(identity, rule))
        # Reserve one read per bucket across scheduler instances.
        with self.studio.lock:
            state = self.studio._read(path) if path.exists() else {}
            last = _timestamp(state.get("bucket"))
            if last is not None and last >= bucket:
                return
            streak = state.get("streak", 0) if last == bucket - timedelta(minutes=5) else 0
            is_open = state.get("open", False)
            state.update(bucket=bucket.isoformat(), streak=0, observation="unknown")
            self.studio._write(path, state)
        value = self._sample(rule, bucket)
        claim = None
        with self.studio.lock:
            if self.stop.is_set() or self.studio._read(path)["bucket"] != bucket.isoformat():
                return
            if value is not None:
                breached = value >= rule["threshold"]
                streak = streak + 1 if breached else 0
                state.update(streak=streak, observation="breached" if breached else "healthy")
                next_open = streak >= 2 if not is_open else breached
                if next_open != is_open:
                    event = "opened" if next_open else "recovered"
                    text = (
                        f"GCP alert {event}: {rule['target']} {rule['metric']} = {value:g} "
                        f"(threshold {rule['threshold']:g}, sample {bucket.isoformat()})."
                    )
                    claim = self._claim(identity, rule, f"{bucket.isoformat()}:{event}", text, now)
                    state["open"] = next_open
            self.studio._write(path, state)
        self._deliver(claim, rule, data)

    def tick(self, now=None):
        if not self.enabled or self.stop.is_set():
            return
        now = now or datetime.now(UTC)
        rules = _load(self.rules_path)
        runs = []
        shared = (
            self.studio.records("notification-pending", limit=None) if self.studio.sql_state else []
        )
        blocked = False
        if not any(rule["kind"] == "workflow" for rule in rules.values()):
            with self.studio.lock:
                self.pending.clear()
                self.rescan = None
        else:
            # Rebuild on restart and periodically catch writes from other processes.
            with self.studio.lock:
                pending, self.pending = self.pending, set()
                scan = self.rescan is None or now >= self.rescan
                if scan:
                    self.rescan = now + timedelta(minutes=5)
            if scan:
                runs = self.studio.records("runs", limit=None)
            else:
                for identity in pending | {r["id"] for r in shared}:
                    try:
                        runs.append(self.studio.run(identity))
                    except FileNotFoundError:
                        continue
        for identity, rule in rules.items():
            if self.stop.is_set():
                break
            try:
                data = self._connection(rule)
                if rule["kind"] == "workflow":
                    self._workflow(identity, rule, data, now, runs)
                else:
                    self._gcp(identity, rule, data, now)
            except Exception:
                if rule["kind"] == "workflow":
                    blocked = True
                log.warning(
                    "Notification rule %s is blocked; check its configured connector", identity
                )

        if not blocked and not self.stop.is_set():
            for row in shared:
                with self.studio.lock:
                    path = self.studio._path("notification-pending", row["id"])
                    if path.exists() and self.studio._read(path) == row:
                        path.unlink(missing_ok=True)
