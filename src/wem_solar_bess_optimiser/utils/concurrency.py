"""Shared concurrency primitives for bounded parallel execution.

The web layer runs several jobs at once, and a batch job fans its sites
across a thread pool — each site's sizing sweep then spawns its own
``ProcessPoolExecutor`` workers. ``WorkerBudget`` is the single global
governor: every sweep reserves its worker-process count up front so the
total number of live sweep processes never exceeds the machine budget,
no matter how many jobs × sites are in flight.

``RunCancelled`` is the cooperative-cancellation signal understood by the
core batch runner: progress callbacks raise it, and ``run_batch`` re-raises
it instead of recording it as a per-project failure. The web layer's
``JobCancelled`` subclasses it.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Iterator


class RunCancelled(Exception):
    """Raised by progress callbacks to cooperatively cancel a run."""


class WorkerBudget:
    """Atomic multi-permit reservation over a fixed pool of worker slots.

    ``reserve(n)`` blocks until *all* ``n`` permits are available and takes
    them in one step. Taking permits one at a time (e.g. n sequential
    ``Semaphore.acquire()`` calls) deadlocks: two threads each holding half
    the permits would wait on each other forever.
    """

    def __init__(self, total: int):
        if total < 1:
            raise ValueError("worker budget must be >= 1")
        self.total = int(total)
        self._available = int(total)
        self._cond = threading.Condition()

    @property
    def available(self) -> int:
        with self._cond:
            return self._available

    @contextmanager
    def reserve(self, n: int) -> Iterator[None]:
        """Block until ``n`` permits are free, hold them for the block.

        Requests larger than the whole budget are clamped to the budget —
        the caller still runs (with the entire budget) rather than
        deadlocking on an impossible reservation.
        """
        n = max(1, min(int(n), self.total))
        with self._cond:
            while self._available < n:
                self._cond.wait()
            self._available -= n
        try:
            yield
        finally:
            with self._cond:
                self._available += n
                self._cond.notify_all()
