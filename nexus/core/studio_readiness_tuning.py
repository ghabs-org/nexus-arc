"""Bound waits on provider probes without racing model requests or changing provider order."""

import asyncio
import statistics
import threading
import time
from collections import OrderedDict, deque


class ReadinessTuning:
    def __init__(self):
        self._lock = threading.Lock()
        self._samples = OrderedDict()

    def observe(self, key, elapsed):
        with self._lock:
            updated, history = self._samples.pop(key, (0, deque(maxlen=16)))
            if elapsed is None:
                # A timeout can mean the provider has slowed down. Relearn at the full limit.
                return
            if time.monotonic() - updated > 900:
                history.clear()
            history.append(elapsed)
            self._samples[key] = (time.monotonic(), history)
            if len(self._samples) > 1024:
                self._samples.popitem(last=False)

    def estimate(self, key, ceiling):
        with self._lock:
            updated, history = self._samples.get(key, (0, ()))
            if len(history) < 5 or time.monotonic() - updated > 900:
                return ceiling, None
            baseline = statistics.median(history)
            # Retain headroom for variance and cold starts.
            return min(ceiling, max(2.0, 4 * baseline, 1.5 * max(history))), baseline

    async def check(self, key, provider, ceiling, diagnostics):
        limit, baseline = self.estimate(key, ceiling)
        started = time.monotonic()
        result = "unavailable"
        try:
            ready = await asyncio.wait_for(provider.check_availability(), limit)
            if ready:
                result = "ready"
            return ready
        except TimeoutError:
            result = "timeout"
            raise
        finally:
            elapsed = time.monotonic() - started
            self.observe(key, elapsed if result == "ready" else None)
            diagnostics.append(
                {
                    "provider": key[1],
                    "seconds": round(elapsed, 3),
                    "limit": round(limit, 3),
                    "ceiling": ceiling,
                    "median": round(baseline, 3) if baseline is not None else None,
                    "status": result,
                }
            )
