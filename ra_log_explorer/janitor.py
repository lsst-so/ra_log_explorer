"""Cache janitor: keep the cache under its cap between fetches, not only after them.

A sweep at the end of each fetch doesn't bound the cache by itself. Live
mode writes a whole night to the cache volume every night whether anyone
is looking or not, so with nobody fetching no sweep would ever run, and
the volume would fill a night at a time. Nor does it bound what lands
between one sweep and the next: several fetches can write at once, and
the cap's headroom is a fixed slice of the volume that the filesystem's
metadata (and any blocks it reserves for root) have already eaten into.

So a thread of its own checks on a timer. Checking the filesystem's free
space is one ``statvfs`` and runs every :data:`~.config.CACHE_CHECK_S`;
walking the cache to size it stats every file, so a walk runs at least
every :data:`~.config.CACHE_WALK_S` and otherwise only when free space
falls below :data:`~.config.MIN_FREE_BYTES`. A sweep that couldn't get
back above the floor is retried every :data:`~.config.CACHE_FLOOR_RETRY_S`
until free space recovers. The sweep itself (what is spared, what goes
first) is ``server.sweepCache``.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable

from .config import (
    CACHE_CHECK_S,
    CACHE_FLOOR_RETRY_S,
    CACHE_WALK_S,
    MAX_CACHE_BYTES,
    MIN_FREE_BYTES,
    cache_root,
)
from .fetch import diskUsage

log = logging.getLogger(__name__)


class CacheJanitor:
    """Runs ``sweep`` when the cache may be over its cap or its volume short of room."""

    def __init__(
        self,
        sweep: Callable[[], object],
        checkS: float = CACHE_CHECK_S,
        walkS: float = CACHE_WALK_S,
        retryS: float = CACHE_FLOOR_RETRY_S,
    ) -> None:
        self._sweep = sweep
        self._checkS = checkS
        self._walkS = walkS
        self._retryS = retryS
        # The first check walks: a volume a previous run left full has to be
        # cleared before anything else tries to write to it.
        self._lastWalk = -math.inf
        # Free space was still short after the last sweep: everything left
        # was in use then. Sweeping again every check would walk the whole
        # cache twice a minute for nothing, so the next try waits retryS.
        self._stuck = False
        self._stopEvent = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """Start the janitor thread; its first check runs at once (idempotent)."""
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._runLoop, name="cache-janitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Ask the thread to exit; returns without waiting for it."""
        self._stopEvent.set()

    def _runLoop(self) -> None:
        while not self._stopEvent.is_set():
            try:
                self.check()
            except Exception:  # noqa: BLE001 — the janitor must outlive any one bad pass
                log.exception("Cache janitor pass failed; next check in %.0fs", self._checkS)
            self._stopEvent.wait(self._checkS)

    def check(self, now: float | None = None) -> bool:
        """One check, sweeping if it is due. Returns whether it swept.

        Public so tests can drive it with their own clock (``now`` is
        ``time.monotonic()``-like).
        """
        now = time.monotonic() if now is None else now
        root = cache_root()
        used, free = diskUsage(root)
        low = free < MIN_FREE_BYTES
        if not low:
            self._stuck = False
        sinceWalk = now - self._lastWalk
        due = sinceWalk >= self._walkS
        retry = low and (not self._stuck or sinceWalk >= self._retryS)
        if not (due or retry):
            return False
        self._lastWalk = now
        if not low and used <= MAX_CACHE_BYTES:
            # The whole filesystem holds less than the cap, so the cache in
            # it does too: nothing to evict, and no walk needed to know it.
            return False
        self._sweep()
        self._stuck = diskUsage(root)[1] < MIN_FREE_BYTES
        return True
