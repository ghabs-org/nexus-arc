"""Alerting system for Nexus - monitors for errors and stuck workflows.

Sends alerts for critical issues via the EventBus (emit_alert):
- High error rates
- Stuck workflows (>1 hour without progress)
- Repeated agent failures
- Memory, swap or disk space running low on the machine
- nexus-router alerts about its OpenClaw plugin (routing or feedback cards silently stopped)
"""

import asyncio
import json
import logging
import os
import shutil
from datetime import datetime, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from nexus.core.config import NEXUS_STATE_DIR
from nexus.core.integrations.audit_query_factory import get_audit_query
from nexus.core.integrations.notifications import emit_alert
from nexus.core.router_client import RouterClient
from nexus.core.state_manager import HostStateManager

logger = logging.getLogger(__name__)

# A low resource counts as recovered this many points above the threshold, so a value
# that hovers around it is one incident.
_RECOVERY_MARGIN_PERCENT = 5


def _read_free_resources(disk_path: str) -> dict[str, tuple[int, int]]:
    """Return free and total bytes of memory, swap and disk; leave out what cannot be read.

    In a container, ``/proc/meminfo`` describes the whole machine.
    """
    resources: dict[str, tuple[int, int]] = {}
    try:
        with open("/proc/meminfo", encoding="ascii") as f:
            fields = {name: int(rest.split()[0]) * 1024 for name, rest in (line.split(":", 1) for line in f)}
        resources["Memory"] = (fields["MemAvailable"], fields["MemTotal"])
        resources["Swap"] = (fields["SwapFree"], fields["SwapTotal"])
    except (OSError, ValueError, LookupError) as e:
        logger.debug("Memory figures unavailable: %s", e)
    try:
        disk = shutil.disk_usage(disk_path)
        # Not disk.total: part of it is reserved for root, which would hide a full disk.
        resources["Disk"] = (disk.free, disk.used + disk.free)
    except OSError as e:
        logger.debug("Disk figures unavailable: %s", e)
    return {name: (free, total) for name, (free, total) in resources.items() if total > 0}


class AlertingSystem:
    """Monitors system health and sends alerts for critical issues.

    Uses :func:`get_audit_query` for data and :func:`emit_alert`
    for notification delivery (via EventBus).
    """

    def __init__(self) -> None:
        self.scheduler = AsyncIOScheduler()
        self.state_manager = HostStateManager()

        # Thresholds (configurable via environment)
        self.error_rate_threshold = int(
            os.getenv("ALERT_ERROR_RATE_THRESHOLD", "10")
        )  # errors per hour
        self.stuck_workflow_hours = int(
            os.getenv("ALERT_STUCK_WORKFLOW_HOURS", "2")
        )  # hours without progress
        self.agent_failure_threshold = int(
            os.getenv("ALERT_AGENT_FAILURE_THRESHOLD", "3")
        )  # failures in 1 hour

        self.low_resource_percent = int(
            os.getenv("ALERT_LOW_RESOURCE_PERCENT", "10")
        )  # percent free of memory, swap or disk; 0 turns the check off

        # Alert cooldown (prevent spam)
        self.alert_cooldown_minutes = int(os.getenv("ALERT_COOLDOWN_MINUTES", "30"))
        self.last_alerts: dict[str, datetime] = {}
        # Router alerts already sent, by code and start of the failure streak:
        # one message per incident, however long it lasts and however often the bot restarts.
        self.router_alerts_file = os.path.join(NEXUS_STATE_DIR, "router_alerts_sent.json")
        self.router_alerts_sent = self._load_names(self.router_alerts_file)
        # Resources that are low and were reported, until they recover.
        self.low_resources_file = os.path.join(NEXUS_STATE_DIR, "low_resources_reported.json")
        self.low_resources_reported = self._load_names(self.low_resources_file)

    def start(self) -> None:
        """Start the alerting scheduler."""
        check_interval_minutes = int(os.getenv("ALERT_CHECK_INTERVAL_MINUTES", "15"))

        self.scheduler.add_job(
            self.check_for_alerts,
            trigger=IntervalTrigger(minutes=check_interval_minutes),
            id="alert_check",
            name="Alert System Check",
            replace_existing=True,
        )

        self.scheduler.start()
        logger.info("Alerting system started. Checking every %s minutes", check_interval_minutes)

    def stop(self) -> None:
        """Stop the alerting scheduler."""
        if self.scheduler.running:
            self.scheduler.shutdown()
            logger.info("Alerting system stopped")

    async def check_for_alerts(self) -> None:
        """Main alert checking loop - runs periodically."""
        try:
            logger.debug("Running alert checks...")
            await self._check_error_rates()
            await self._check_stuck_workflows()
            await self._check_agent_failures()
            await self._check_resources()
            await self._check_router_plugin()
        except Exception as e:
            logger.error("Error in alert check: %s", e)

    # ------------------------------------------------------------------
    # Checks
    # ------------------------------------------------------------------

    async def _check_error_rates(self) -> None:
        """Check for high error rates."""
        try:
            query = get_audit_query()
            error_events = {"AGENT_FAILED", "AGENT_TIMEOUT_KILL", "ERROR", "WORKFLOW_ERROR"}
            error_count = query.count_events(error_events, since_hours=1)

            if error_count >= self.error_rate_threshold:
                alert_key = "high_error_rate"
                if self._should_send_alert(alert_key):
                    message = (
                        f"🚨 High Error Rate Detected\n\n"
                        f"Detected {error_count} errors in the last hour.\n"
                        f"Threshold: {self.error_rate_threshold} errors/hour\n\n"
                        f"Check /logs and /audit for details."
                    )
                    if await self._deliver(alert_key, message, severity="error", source="alerting"):
                        self.last_alerts[alert_key] = datetime.now()
        except Exception as e:
            logger.error("Error checking error rates: %s", e)

    async def _check_stuck_workflows(self) -> None:
        """Check for workflows stuck without progress."""
        try:
            stuck_workflows = self._find_stuck_workflows()

            if stuck_workflows:
                alert_key = "stuck_workflows"
                if self._should_send_alert(alert_key):
                    message = f"⏰ Stuck Workflows Detected\n\nFound {len(stuck_workflows)} stuck workflow(s):\n\n"

                    for workflow in stuck_workflows[:5]:
                        issue = workflow["issue_number"]
                        status = workflow["status"]
                        hours_stuck = workflow["hours_stuck"]
                        message += f"• Issue #{issue} - {status} ({hours_stuck:.1f}h)\n"

                    if len(stuck_workflows) > 5:
                        message += f"\n... and {len(stuck_workflows) - 5} more"

                    message += "\n\nUse /continue <issue#> to check status\n"
                    message += "Use /kill <issue#> to stop stuck agents"

                    if await self._deliver(alert_key, message, severity="warning", source="alerting"):
                        self.last_alerts[alert_key] = datetime.now()
        except Exception as e:
            logger.error("Error checking stuck workflows: %s", e)

    async def _check_agent_failures(self) -> None:
        """Check for repeated agent failures."""
        try:
            query = get_audit_query()
            failure_events = {"AGENT_FAILED", "AGENT_TIMEOUT_KILL"}
            failures = query.count_events(failure_events, since_hours=1)

            if failures >= self.agent_failure_threshold:
                alert_key = "agent_failures"
                if self._should_send_alert(alert_key):
                    message = (
                        f"⚠️ Repeated Agent Failures\n\n"
                        f"Detected {failures} agent failures in the last hour.\n"
                        f"Threshold: {self.agent_failure_threshold} failures/hour\n\n"
                        f"Check /audit and /logs for details."
                    )
                    if await self._deliver(alert_key, message, severity="warning", source="alerting"):
                        self.last_alerts[alert_key] = datetime.now()
        except Exception as e:
            logger.error("Error checking agent failures: %s", e)

    async def _check_resources(self) -> None:
        """Report memory, swap or disk space running low, once until it recovers."""
        if self.low_resource_percent <= 0:
            return
        try:
            disk_path = NEXUS_STATE_DIR if os.path.isdir(NEXUS_STATE_DIR) else "/"
            resources = await asyncio.to_thread(_read_free_resources, disk_path)
            recovered_at = self.low_resource_percent + _RECOVERY_MARGIN_PERCENT
            still_low = [
                name
                for name in self.low_resources_reported
                if name not in resources or 100 * resources[name][0] < recovered_at * resources[name][1]
            ]
            newly_low = [
                name
                for name, (free, total) in resources.items()
                if name not in still_low and 100 * free < self.low_resource_percent * total
            ]
            if newly_low:
                lines = "\n".join(
                    f"• {name}: {free / 1024**3:.1f} GB of {total / 1024**3:.1f} GB free"
                    for name, (free, total) in resources.items()
                    if name in newly_low
                )
                message = (
                    f"💾 Server Running Low\n\n{lines}\n\n"
                    f"Limit: {self.low_resource_percent}% free. "
                    "When memory or disk runs out, services slow down or stop."
                )
                if await self._deliver("low_resources", message, severity="warning", source="alerting"):
                    still_low += newly_low
            if still_low != self.low_resources_reported:
                self.low_resources_reported = still_low
                self._save_names(self.low_resources_file, still_low)
        except Exception as e:
            logger.error("Error checking memory and disk space: %s", e)

    async def _check_router_plugin(self) -> None:
        """Forward nexus-router's OpenClaw plugin alerts (from GET /diagnostics) once each."""
        client = RouterClient.from_env(timeout=10)
        if client is None:
            return
        try:
            diagnostics = await asyncio.to_thread(client.diagnostics)
        except Exception as e:  # an unreachable router has its own health checks
            logger.debug("Router diagnostics unavailable: %s", e)
            return
        alerts = (diagnostics.get("openclaw_plugin") or {}).get("alerts") or []
        for alert in alerts:
            key = f"router_plugin:{alert.get('code')}:{alert.get('since')}"
            if key in self.router_alerts_sent or not alert.get("message"):
                continue
            if await self._deliver(
                key,
                f"🧭 Nexus Router\n\n{alert['message']}",
                severity="warning",
                source="nexus-router",
                dedup_key=key,
            ):
                self.router_alerts_sent = [*self.router_alerts_sent, key][-100:]
                self._save_names(self.router_alerts_file, self.router_alerts_sent)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _load_names(path: str) -> list[str]:
        try:
            with open(path, encoding="utf-8") as f:
                names = json.load(f)
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as e:
            logger.warning("Cannot read the alerts already sent: %s", e)
            return []
        return [str(name) for name in names] if isinstance(names, list) else []

    @staticmethod
    def _save_names(path: str, names: list[str]) -> None:
        """Save what was already reported; if that fails, a restart repeats an alert, no more."""
        partial = path + ".partial"
        try:
            os.makedirs(os.path.dirname(partial), exist_ok=True)
            with open(partial, "w", encoding="utf-8") as f:
                json.dump(names, f)
            os.replace(partial, path)
        except OSError as e:
            logger.warning("Cannot save the alerts already sent: %s", e)

    async def _deliver(self, key: str, message: str, **options) -> bool:
        """Send an alert and report whether a channel accepted it.

        The caller only marks an alert as sent on ``True``, so the next check retries it.
        """
        delivered = bool(await asyncio.to_thread(emit_alert, message, **options))
        if delivered:
            logger.info("Alert sent: %s", key)
        else:
            logger.warning("Alert not delivered: %s", key)
        return delivered

    def _find_stuck_workflows(self) -> list[dict]:
        """Find workflows that haven't made progress recently."""
        try:
            stuck = []
            cutoff_time = datetime.now() - timedelta(hours=self.stuck_workflow_hours)

            tracked_issues = self.state_manager.load_tracked_issues()

            for issue_key, issue_data in tracked_issues.items():
                status = issue_data.get("status", "unknown")

                if status in ["implemented", "rejected", "stopped"]:
                    continue

                last_update_str = issue_data.get("updated_at")
                if last_update_str:
                    try:
                        last_update = datetime.fromisoformat(last_update_str)

                        if last_update < cutoff_time:
                            hours_stuck = (datetime.now() - last_update).total_seconds() / 3600

                            stuck.append(
                                {
                                    "issue_number": issue_key,
                                    "status": status,
                                    "last_update": last_update_str,
                                    "hours_stuck": hours_stuck,
                                }
                            )
                    except Exception:
                        continue

            return stuck
        except Exception as e:
            logger.error("Error finding stuck workflows: %s", e)
            return []

    def _should_send_alert(self, alert_key: str) -> bool:
        """Check if enough time has passed since last alert of this type."""
        if alert_key not in self.last_alerts:
            return True

        last_alert_time = self.last_alerts[alert_key]
        cooldown_duration = timedelta(minutes=self.alert_cooldown_minutes)

        return datetime.now() - last_alert_time >= cooldown_duration

    async def send_custom_alert(self, message: str, title: str = "🔔 Alert") -> None:
        """Send a custom alert via EventBus."""
        try:
            full_message = f"{title}\n\n{message}"
            await self._deliver(title, full_message, severity="info", source="alerting")
        except Exception as e:
            logger.error("Error sending custom alert: %s", e)


# Global singleton
_alerting_system: AlertingSystem | None = None


def get_alerting_system() -> AlertingSystem | None:
    """Get the global AlertingSystem instance."""
    return _alerting_system


def init_alerting_system() -> AlertingSystem:
    """Initialize the global alerting system.

    Returns:
        AlertingSystem instance
    """
    global _alerting_system
    _alerting_system = AlertingSystem()
    return _alerting_system
