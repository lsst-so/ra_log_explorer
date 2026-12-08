"""Tests for the cache janitor's timing: when it sweeps, and when it leaves the cache alone."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from ra_log_explorer import janitor

CAP = 100
FLOOR = 10


class _Volume:
    """A stand-in filesystem for the janitor to read, and a sweep that counts."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, used: int, free: int) -> None:
        self.used = used
        self.free = free
        self.sweeps = 0
        self.freedBySweep = 0
        monkeypatch.setattr(janitor, "diskUsage", lambda _root: (self.used, self.free))
        monkeypatch.setattr(janitor, "MAX_CACHE_BYTES", CAP)
        monkeypatch.setattr(janitor, "MIN_FREE_BYTES", FLOOR)

    def sweep(self) -> None:
        self.sweeps += 1
        self.free += self.freedBySweep


def _janitor(volume: _Volume) -> janitor.CacheJanitor:
    return janitor.CacheJanitor(sweep=volume.sweep, checkS=30.0, walkS=300.0)


def test_the_first_check_sweeps(tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A volume a previous run left full is cleared before anything else
    gets a chance to fail writing to it."""
    volume = _Volume(monkeypatch, used=CAP + 1, free=1000)
    assert _janitor(volume).check(now=0.0) is True
    assert volume.sweeps == 1


def test_no_walk_while_the_whole_filesystem_is_under_the_cap(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cache is part of what the filesystem holds, so a filesystem
    under the cap means a cache under it too: one statvfs says so, where
    a walk would stat every file."""
    volume = _Volume(monkeypatch, used=CAP, free=1000)
    jan = _janitor(volume)
    assert jan.check(now=0.0) is False
    assert volume.sweeps == 0


def test_the_cap_is_walked_for_only_every_walk_interval(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    volume = _Volume(monkeypatch, used=CAP + 1, free=1000)
    jan = _janitor(volume)
    assert jan.check(now=0.0) is True
    assert [jan.check(now=t) for t in (30.0, 150.0, 299.0)] == [False, False, False]
    assert jan.check(now=300.0) is True
    assert volume.sweeps == 2


def test_short_of_the_floor_it_sweeps_at_once(tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fetches landing at once can eat the headroom in minutes, and the
    walk interval is too long to wait for."""
    volume = _Volume(monkeypatch, used=CAP + 1, free=1000)
    volume.freedBySweep = 1000
    jan = _janitor(volume)
    jan.check(now=0.0)
    volume.free = FLOOR - 1
    assert jan.check(now=30.0) is True
    assert volume.sweeps == 2


def test_a_floor_it_cannot_meet_is_retried_every_few_minutes(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When a sweep leaves the volume short, everything left was in use at
    that moment. Sweeping again each check would walk the cache twice a
    minute for nothing. Waiting the walk interval (an hour) would let a
    night ending or a job finishing make gigabytes evictable while fetches
    ran the volume dry. So it tries again after the retry interval, or as
    soon as free space recovers and then runs short again."""
    volume = _Volume(monkeypatch, used=CAP + 1, free=FLOOR - 1)
    jan = janitor.CacheJanitor(sweep=volume.sweep, checkS=30.0, walkS=3600.0, retryS=300.0)
    assert jan.check(now=0.0) is True
    assert [jan.check(now=t) for t in (30.0, 60.0, 270.0)] == [False, False, False]
    assert jan.check(now=300.0) is True
    volume.free = 1000
    assert jan.check(now=330.0) is False
    volume.free = FLOOR - 1
    assert jan.check(now=360.0) is True
    assert volume.sweeps == 3


def test_the_thread_checks_at_once(tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The first check runs when the thread starts, not one interval later:
    a volume a previous run left full has to be cleared first."""
    volume = _Volume(monkeypatch, used=CAP + 1, free=1000)
    swept = threading.Event()

    def sweep() -> None:
        volume.sweep()
        swept.set()

    jan = janitor.CacheJanitor(sweep=sweep, checkS=3600.0, walkS=3600.0)
    jan.start()
    try:
        assert swept.wait(10), "no sweep until a whole check interval had passed"
    finally:
        jan.stop()


def test_the_thread_survives_a_failed_pass(tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _Volume(monkeypatch, used=CAP + 1, free=1000)
    calls: list[int] = []
    secondPass = threading.Event()

    def sweep() -> None:
        calls.append(1)
        if len(calls) == 1:
            raise OSError("the first pass fails")
        secondPass.set()

    jan = janitor.CacheJanitor(sweep=sweep, checkS=0.01, walkS=0.0)
    jan.start()
    try:
        assert secondPass.wait(10), "the janitor stopped after a failed pass"
    finally:
        jan.stop()
