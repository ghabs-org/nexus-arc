"""Runtime guardrails: wall/CPU compute budgets and disk free-space guards."""

from __future__ import annotations

import asyncio
import os
import shutil
import time
from collections.abc import Awaitable
from pathlib import Path
from typing import Any, TypeVar

T = TypeVar("T")

MAX_WALL_SECONDS_ENV = "NEXUS_TOOL_MAX_WALL_SECONDS"
DISK_MIN_FREE_MB_ENV = "NEXUS_DISK_MIN_FREE_MB"
VOLUME_MAX_WRITE_MB_ENV = "NEXUS_VOLUME_MAX_WRITE_MB"


class ComputeBudgetExceeded(TimeoutError):  # noqa: N818
    """Raised when a tool or task exceeds its wall-clock or CPU budget."""


class DiskGuardError(OSError):
    """Raised when a write exceeds size limits or violates free-space reserves."""


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


class ComputeBudget:
    """Tracks elapsed wall-clock and CPU time against configured limits."""

    def __init__(
        self,
        max_wall_seconds: float = 30.0,
        max_cpu_seconds: float | None = None,
    ) -> None:
        self.max_wall_seconds = float(max_wall_seconds)
        self.max_cpu_seconds = float(max_cpu_seconds) if max_cpu_seconds is not None else None
        self.started_wall = time.monotonic()
        self.started_cpu = time.process_time()

    def elapsed_wall(self) -> float:
        return time.monotonic() - self.started_wall

    def elapsed_cpu(self) -> float:
        return time.process_time() - self.started_cpu

    def remaining_seconds(self) -> float:
        return self.max_wall_seconds - self.elapsed_wall()

    def check(self) -> None:
        wall = self.elapsed_wall()
        if wall > self.max_wall_seconds:
            raise ComputeBudgetExceeded(
                f"Wall-time budget exceeded ({wall:.3f}s > {self.max_wall_seconds:.3f}s)"
            )
        if self.max_cpu_seconds is not None:
            cpu = self.elapsed_cpu()
            if cpu > self.max_cpu_seconds:
                raise ComputeBudgetExceeded(
                    f"CPU budget exceeded ({cpu:.3f}s > {self.max_cpu_seconds:.3f}s)"
                )


async def run_with_budget(awaitable: Awaitable[T], budget: ComputeBudget) -> T:
    """Run an awaitable bounded by ``budget``."""
    budget.check()
    timeout = max(0.001, budget.remaining_seconds())
    try:
        result = await asyncio.wait_for(awaitable, timeout=timeout)
    except TimeoutError as exc:
        raise ComputeBudgetExceeded(
            f"Wall-time budget exceeded ({budget.max_wall_seconds:.3f}s)"
        ) from exc
    budget.check()
    return result


class DiskGuard:
    """Checks maximum write size and minimum free disk reserve before writes."""

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        min_free_bytes: int = 100 * 1024 * 1024,
        max_write_bytes: int = 16 * 1024 * 1024,
    ) -> None:
        self.path = Path(path)
        self.min_free_bytes = int(min_free_bytes)
        self.max_write_bytes = int(max_write_bytes)

    def _existing_ancestor(self) -> Path:
        candidate = self.path.resolve()
        while not candidate.exists() and candidate != candidate.parent:
            candidate = candidate.parent
        return candidate

    def check_space(self, required_bytes: int = 0) -> dict[str, int]:
        usage = shutil.disk_usage(self._existing_ancestor())
        if usage.free - required_bytes < self.min_free_bytes:
            raise DiskGuardError(
                f"Insufficient disk space: {usage.free} bytes free, "
                f"need {required_bytes} + {self.min_free_bytes} reserve"
            )
        return {
            "free_bytes": int(usage.free),
            "total_bytes": int(usage.total),
            "min_free_bytes": self.min_free_bytes,
        }

    def check_write(self, size_bytes: int) -> dict[str, int]:
        if size_bytes < 0 or size_bytes > self.max_write_bytes:
            raise DiskGuardError(
                f"Write size {size_bytes} bytes exceeds limit {self.max_write_bytes} bytes"
            )
        return self.check_space(size_bytes)


class ExecutionGuard:
    """Bundle of compute budget defaults and disk guard configured from env."""

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        max_wall_seconds: float | None = None,
        max_cpu_seconds: float | None = None,
        min_free_bytes: int | None = None,
        max_write_bytes: int | None = None,
    ) -> None:
        self.max_wall_seconds = (
            float(max_wall_seconds)
            if max_wall_seconds is not None
            else _env_float(MAX_WALL_SECONDS_ENV, 30.0)
        )
        self.max_cpu_seconds = float(max_cpu_seconds) if max_cpu_seconds is not None else None
        resolved_min_free = (
            int(min_free_bytes)
            if min_free_bytes is not None
            else int(_env_float(DISK_MIN_FREE_MB_ENV, 100.0) * 1024 * 1024)
        )
        resolved_max_write = (
            int(max_write_bytes)
            if max_write_bytes is not None
            else int(_env_float(VOLUME_MAX_WRITE_MB_ENV, 16.0) * 1024 * 1024)
        )
        self.disk_guard = DiskGuard(
            path,
            min_free_bytes=resolved_min_free,
            max_write_bytes=resolved_max_write,
        )

    def new_budget(self) -> ComputeBudget:
        return ComputeBudget(
            max_wall_seconds=self.max_wall_seconds,
            max_cpu_seconds=self.max_cpu_seconds,
        )

    def status(self) -> dict[str, Any]:
        usage = shutil.disk_usage(self.disk_guard._existing_ancestor())
        return {
            "max_wall_seconds": self.max_wall_seconds,
            "max_cpu_seconds": self.max_cpu_seconds,
            "min_free_bytes": self.disk_guard.min_free_bytes,
            "max_write_bytes": self.disk_guard.max_write_bytes,
            "free_bytes": int(usage.free),
            "total_bytes": int(usage.total),
        }


__all__ = [
    "DISK_MIN_FREE_MB_ENV",
    "MAX_WALL_SECONDS_ENV",
    "VOLUME_MAX_WRITE_MB_ENV",
    "ComputeBudget",
    "ComputeBudgetExceeded",
    "DiskGuard",
    "DiskGuardError",
    "ExecutionGuard",
    "run_with_budget",
]
