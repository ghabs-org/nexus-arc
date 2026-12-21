"""Read-only, operator-scoped GCP health snapshots using Cloud Monitoring."""

from __future__ import annotations

import json
import math
import os
import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import median
from typing import Any
from urllib.parse import urlencode

_MONITORING = "https://monitoring.googleapis.com/v3/projects/"
_PROJECT = re.compile(r"(?:[a-z][a-z0-9-]{4,28}[a-z0-9])\Z")
_LABEL = re.compile(r"[a-z0-9][a-z0-9.-]{0,127}\Z")
_LABEL_KEY = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]{0,127}\Z")

# (resource type, metric type, API aligner, reported unit)
_GKE = {
    "cpu_request_ratio": ("container/cpu/request_utilization", "ALIGN_MAX", "ratio"),
    "cpu_limit_ratio": ("container/cpu/limit_utilization", "ALIGN_MAX", "ratio"),
    "memory_request_ratio": ("container/memory/request_utilization", "ALIGN_MAX", "ratio"),
    "memory_limit_ratio": ("container/memory/limit_utilization", "ALIGN_MAX", "ratio"),
    "restarts": ("container/restart_count", "ALIGN_DELTA", "count"),
}
_RUN = {
    "cpu_utilization_p95": ("container/cpu/utilizations", "ALIGN_PERCENTILE_95", "ratio"),
    "memory_utilization_p95": ("container/memory/utilizations", "ALIGN_PERCENTILE_95", "ratio"),
    "instances": ("container/instance_count", "ALIGN_MAX", "count"),
    "request_latency_p95": ("request_latencies", "ALIGN_PERCENTILE_95", "ms"),
    "startup_latency_p95": ("container/startup_latencies", "ALIGN_PERCENTILE_95", "ms"),
    "requests": ("request_count", "ALIGN_SUM", "count"),
    "server_errors": ("request_count", "ALIGN_SUM", "count"),
}
_COUNT_TOTAL = {"requests", "server_errors", "restarts"}


class GCPMonitoringError(RuntimeError):
    """A safe error message that does not contain response bodies or credentials."""


def _identifier(value: Any, label: str, pattern: re.Pattern[str] = _LABEL) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError(f"Invalid {label}")
    return value


def _eq(key: str, value: str) -> str:
    return f"{key} = {json.dumps(value)}"


def _target_specs(target: dict[str, Any]) -> list[tuple[str, str, str, str]]:
    project = _identifier(target.get("project"), "project", _PROJECT)
    location = _identifier(target.get("location"), "location")
    kind = target.get("kind")
    if kind == "gke":
        resource = "k8s_container"
        labels = {
            "location": location,
            "cluster_name": _identifier(target.get("cluster"), "cluster"),
            "namespace_name": _identifier(target.get("namespace"), "namespace"),
        }
        prefix = _identifier(target.get("pod_prefix"), "pod_prefix")
        if not prefix.endswith("-"):
            raise ValueError("GKE pod_prefix must end with '-'")
        pod_filter = f"resource.labels.pod_name = starts_with({json.dumps(prefix)})"
        group, metrics = "kubernetes.io/", _GKE
    elif kind == "cloud_run":
        resource = "cloud_run_revision"
        labels = {
            "location": location,
            "service_name": _identifier(target.get("service"), "service"),
        }
        pod_filter = ""
        group, metrics = "run.googleapis.com/", _RUN
    else:
        raise ValueError("Target kind must be gke or cloud_run")

    base = [_eq("resource.type", resource), _eq("resource.labels.project_id", project)]
    base.extend(_eq(f"resource.labels.{key}", value) for key, value in labels.items())
    if pod_filter:
        base.append(pod_filter)
    if kind == "gke" and target.get("container") is not None:
        base.append(
            _eq("resource.labels.container_name", _identifier(target["container"], "container"))
        )
    specs = []
    for name, (metric, aligner, unit) in metrics.items():
        criteria = [*base, _eq("metric.type", group + metric)]
        if name == "server_errors":
            criteria.append(_eq("metric.labels.response_code_class", "5xx"))
        specs.append((name, " AND ".join(criteria), aligner, unit))
    queue = target.get("queue")
    if queue is not None:
        if not isinstance(queue, dict):
            raise ValueError("queue must be an object")
        metric = _identifier(
            queue.get("metric_type"),
            "queue metric_type",
            re.compile(r"[a-zA-Z0-9.-]+/[a-zA-Z0-9_./-]{1,199}\Z"),
        )
        res = _identifier(
            queue.get("resource_type"), "queue resource, e.g. generic_task", _LABEL_KEY
        )
        queue_labels = queue.get("metric_labels", {})
        if not isinstance(queue_labels, dict) or not queue_labels:
            raise ValueError("queue requires exact metric_labels for isolation")
        criteria = [
            _eq("metric.type", metric),
            _eq("resource.type", res),
            _eq("resource.labels.project_id", project),
        ]
        for label, value in queue_labels.items():
            _identifier(label, "queue metric label", _LABEL_KEY)
            if not isinstance(value, str) or not value or len(value) > 160:
                raise ValueError("Invalid queue metric label value")
            criteria.append(_eq(f"metric.labels.{label}", value))
        specs.append(("queue_backlog", " AND ".join(criteria), "ALIGN_MAX", "count"))
    return specs


def _stamp(value: datetime) -> str:
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def _number(point: dict[str, Any]) -> float | None:
    raw = point.get("value", {})
    if not isinstance(raw, dict):
        return None
    raw = raw.get("doubleValue", raw.get("int64Value"))
    try:
        num = float(raw)
    except (ValueError, TypeError, OverflowError):
        return None
    return num if math.isfinite(num) else None


class ObservabilityConnector:
    """One credential identity and named, administrator-controlled targets."""

    def __init__(self, targets: dict[str, Any], session: Any = None):
        if not isinstance(targets, dict) or not 1 <= len(targets) <= 100:
            raise ValueError("Configure 1–100 named GCP targets")
        self._targets = {
            name: (target["project"], target["kind"], _target_specs(target))
            for name, target in self._validated(targets)
        }
        self._session = session

    @staticmethod
    def _validated(targets: dict[str, Any]):
        for name, target in targets.items():
            _identifier(name, "target name")
            if not isinstance(target, dict) or not {"kind", "project"} <= target.keys():
                raise ValueError("Every target needs a kind and a project")
            yield name, target

    @classmethod
    def from_env(cls):
        file = os.environ.get("NEXUS_GCP_TARGETS_FILE")
        if not file:
            raise GCPMonitoringError("Set NEXUS_GCP_TARGETS_FILE to an operator-managed JSON file")
        with Path(file).open(encoding="utf-8") as handle:
            return cls(json.load(handle))

    def _transport(self):
        if self._session is None:
            try:
                import google.auth
                from google.auth.transport.requests import AuthorizedSession

                credentials, _ = google.auth.default(
                    scopes=["https://www.googleapis.com/auth/monitoring.read"]
                )
                self._session = AuthorizedSession(credentials)
            except Exception:
                raise GCPMonitoringError(
                    "Google Application Default Credentials are unavailable; configure a "
                    "read-only workload identity and install nexus-arc[gcp-observability]"
                ) from None
        return self._session

    def _read(self, project, name, filters, aligner, unit, start, end):
        params = {
            "filter": filters,
            "interval.startTime": _stamp(start),
            "interval.endTime": _stamp(end),
            "view": "FULL",
            "pageSize": 10000,
            "aggregation.alignmentPeriod": "300s",
            "aggregation.perSeriesAligner": aligner,
        }
        url = f"{_MONITORING}{project}/timeSeries"
        try:
            response = self._transport().get(
                params=params, url=url, timeout=8, allow_redirects=False
            )
            code = response.status_code
            if code != 200:
                return {"status": "unavailable", "http_status": code, "unit": unit}
            body = response.json()
            if not isinstance(body, dict) or not isinstance(body.get("timeSeries", []), list):
                raise ValueError("Invalid API response")
        except GCPMonitoringError:
            raise
        except Exception:
            return {"status": "unavailable", "unit": unit}

        if body.get("nextPageToken") or body.get("executionErrors"):
            # Never compute totals, rates or comparisons from a known incomplete result.
            return {"status": "partial", "unit": unit}
        buckets = defaultdict(list)
        count = 0
        for series in body.get("timeSeries", []):
            for point in series.get("points", []):
                val = _number(point)
                stamp = point.get("interval", {}).get("endTime")
                if val is not None and stamp:
                    buckets[stamp].append(val)
                    count += 1
        if not buckets:
            return {"status": "no_data", "unit": unit}

        # For utilization and latency use the highest series per bucket, not a pooled percentile.
        # Count buckets use sum; otherwise report the maximum across series.
        reducer = sum if name in _COUNT_TOTAL or name == "instances" else max
        ordered = sorted(buckets)
        values = [reducer(buckets[t]) for t in ordered]
        result = {
            "status": "ok",
            "unit": unit,
            "latest": values[-1],
            "latest_at": ordered[-1],
            "peak": max(values),
            "median_bucket": median(values),
            "points": count,
            "buckets": len(values),
        }
        if name in _COUNT_TOTAL:
            result["total"] = sum(values)
        if name == "queue_backlog" and len(values) >= 2:
            result["change"] = values[-1] - values[0]
        return result

    @staticmethod
    def _window(minutes: int):
        if type(minutes) is not int or minutes < 15 or minutes > 360 or minutes % 5:
            raise ValueError("minutes must be a multiple of 5 between 15 and 360")
        return timedelta(minutes=minutes)

    def _target(self, target: str):
        if not isinstance(target, str) or target not in self._targets:
            raise ValueError("Unknown GCP target; use an operator-configured target name")
        return self._targets[target]

    def _snapshot(self, target: str, start: datetime, end: datetime):
        project, kind, specs = self._target(target)
        metrics = {
            name: self._read(project, name, filt, aligner, unit, start, end)
            for name, filt, aligner, unit in specs
        }
        return {
            "target": target,
            "kind": kind,
            "start": _stamp(start),
            "end": _stamp(end),
            "bucket_seconds": 300,
            "metrics": metrics,
            "console_url": "https://console.cloud.google.com/monitoring/metrics-explorer?"
            + urlencode({"project": project}),
        }

    @staticmethod
    def _end():
        # Leave time for the platform metrics to become visible and keep complete buckets.
        now = datetime.now(UTC) - timedelta(minutes=5)
        return now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0)

    def check_metric(self, target: str, metric: str, *, end: datetime):
        """Read only one configured signal, for one completed five-minute bucket."""
        project, _, specs = self._target(target)
        for name, filters, aligner, unit in specs:
            if name == metric:
                return self._read(
                    project, name, filters, aligner, unit, end - timedelta(minutes=5), end
                )
        raise ValueError("The metric is not configured for this target")

    def check_workload(self, target: str, minutes: int = 60):
        """Read a workload's recent resource and demand signals."""
        duration = self._window(minutes)
        end = self._end()
        return self._snapshot(target, end - duration, end)

    def compare_windows(self, target: str, minutes: int = 60):
        """Read adjacent equal windows; do not infer missing data or root cause."""
        duration = self._window(minutes)
        end = self._end()
        return {
            "baseline": self._snapshot(target, end - 2 * duration, end - duration),
            "current": self._snapshot(target, end - duration, end),
        }
