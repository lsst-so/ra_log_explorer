"""Tests for the live night cache: slicing in `fetch`, polling in `live`."""

from __future__ import annotations

import datetime as dt
import functools
import json
import logging
import shutil
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, BinaryIO

import pytest

from ra_log_explorer import exposureTimes, fetch, live, server, sites
from ra_log_explorer.config import (
    FetchSpec,
    currentDayObs,
    dayObsEndUtc,
    dayObsStartUtc,
    windowCachePath,
)
from ra_log_explorer.jobs import FetchJob, JobManager

from .conftest import FakeSiteCatalog

UTC = dt.timezone.utc


def _lokiLine(ts: dt.datetime, msg: str = "hello") -> bytes:
    """One Loki JSONL line stamped at ``ts`` (nanosecond-style, +00:00)."""
    stamp = ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f") + "000+00:00"
    return (
        json.dumps({"labels": {"detected_level": "info"}, "line": msg, "timestamp": stamp}) + "\n"
    ).encode()


def _eventLine(ts: dt.datetime, name: str, body: str = "reason=Started kind=Pod count=2") -> bytes:
    """One k8s/events JSONL line, as the namespace-wide query returns it.

    ``name`` is the involved object — a pod for most events, but the
    stream also carries ReplicaSet / Job / Deployment events, which is
    exactly the breadth the poller keeps.
    """
    stamp = ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f") + "000+00:00"
    return (json.dumps({"labels": {"name": name}, "line": body, "timestamp": stamp}) + "\n").encode()


def _pretendInProgress(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make fetch's clock read 12:59 on 20260711, so that night is still in progress."""
    monkeypatch.setattr(fetch, "_utcNow", lambda: _t(59))


def _t(minute: int, second: int = 0) -> dt.datetime:
    """A timestamp inside the 20260711 night (12:xx UTC)."""
    return dt.datetime(2026, 7, 11, 12, minute, second, tzinfo=UTC)


# ----- currentDayObs --------------------------------------------------------


def test_currentDayObs_afternoon_is_same_date() -> None:
    assert currentDayObs(dt.datetime(2026, 7, 11, 13, 0, tzinfo=UTC)) == 20260711


def test_currentDayObs_morning_is_previous_date() -> None:
    assert currentDayObs(dt.datetime(2026, 7, 12, 11, 59, tzinfo=UTC)) == 20260711


def test_currentDayObs_rolls_at_noon() -> None:
    assert currentDayObs(dt.datetime(2026, 7, 12, 12, 0, tzinfo=UTC)) == 20260712


def test_currentDayObs_inverts_dayObsStartUtc() -> None:
    assert currentDayObs(dayObsStartUtc(20260711)) == 20260711


# ----- firstOffsetAtOrAfter -------------------------------------------------


def _writeLines(path: Path, times: list[dt.datetime]) -> list[int]:
    """Write one line per timestamp; return each line's start offset."""
    offsets = []
    pos = 0
    with open(path, "wb") as fh:
        for ts in times:
            offsets.append(pos)
            raw = _lokiLine(ts)
            fh.write(raw)
            pos += len(raw)
    offsets.append(pos)  # EOF offset, for convenience
    return offsets


def test_firstOffsetAtOrAfter_exact_and_between(tmp_path: Path) -> None:
    f = tmp_path / "pod.jsonl"
    times = [_t(0), _t(1), _t(2), _t(3)]
    offsets = _writeLines(f, times)
    limit = offsets[-1]
    with open(f, "rb") as fh:
        # Exactly on a line's timestamp -> that line.
        assert fetch.firstOffsetAtOrAfter(fh, _t(1), limit) == offsets[1]
        # Between two lines -> the later one.
        assert fetch.firstOffsetAtOrAfter(fh, _t(1, 30), limit) == offsets[2]
        # Before everything -> offset 0; after everything -> limit.
        assert fetch.firstOffsetAtOrAfter(fh, _t(0) - dt.timedelta(hours=1), limit) == 0
        assert fetch.firstOffsetAtOrAfter(fh, _t(59), limit) == limit


def test_firstOffsetAtOrAfter_respects_limit(tmp_path: Path) -> None:
    """Bytes past the durable limit — e.g. a concurrent half-append — are
    invisible, even when they'd otherwise match."""
    f = tmp_path / "pod.jsonl"
    offsets = _writeLines(f, [_t(0), _t(1)])
    limit = offsets[-1]
    with open(f, "ab") as fh:
        fh.write(_lokiLine(_t(2))[:17])  # torn write beyond the limit
    with open(f, "rb") as fh:
        assert fetch.firstOffsetAtOrAfter(fh, _t(2), limit) == limit


# ----- slicing --------------------------------------------------------------


def _makeNightDir(
    root: Path,
    dayObs: int = 20260711,
    watermark: dt.datetime | None = None,
    podTimes: dict[str, list[dt.datetime]] | None = None,
    podEventTimes: dict[str, list[dt.datetime]] | None = None,
) -> Path:
    """Build a live night dir with a sidecar and per-pod files on disk."""
    fromIso = fetch._fmtLogcliTime(dayObsStartUtc(dayObs))
    toIso = fetch._fmtLogcliTime(dayObsEndUtc(dayObs))
    nightDir = windowCachePath("yagan", "rapid-analysis", fromIso, toIso)
    (nightDir / fetch.PODS_DIR_NAME).mkdir(parents=True)
    (nightDir / fetch.PODS_EVENTS_DIR_NAME).mkdir(parents=True)
    pods: dict[str, Any] = {}
    for pod, times in (podTimes or {}).items():
        f = nightDir / fetch.PODS_DIR_NAME / f"{pod}.jsonl"
        offsets = _writeLines(f, times)
        pods[pod] = {
            "watermarkIso": fetch._fmtLogcliTime(watermark or dayObsEndUtc(dayObs)),
            "bytes": offsets[-1],
            "lines": len(times),
            "eventBytes": 0,
            "eventLines": 0,
        }
    for pod, times in (podEventTimes or {}).items():
        f = nightDir / fetch.PODS_EVENTS_DIR_NAME / f"{pod}.jsonl"
        offsets = _writeLines(f, times)
        pods.setdefault(pod, {"watermarkIso": toIso, "bytes": 0, "lines": 0})
        pods[pod]["eventBytes"] = offsets[-1]
        pods[pod]["eventLines"] = len(times)
    sidecar = {
        "version": fetch.LIVE_SIDECAR_VERSION,
        "dayObs": dayObs,
        "fromIso": fromIso,
        "toIso": toIso,
        "watermarkIso": fetch._fmtLogcliTime(watermark) if watermark else toIso,
        "eventsWatermarkIso": fetch._fmtLogcliTime(watermark) if watermark else toIso,
        "finalised": watermark is None,
        "updatedAt": dt.datetime.now(UTC).isoformat(),
        "pods": pods,
        "eventPods": {},
        "errors": {},
        "incomplete_pods": {},
    }
    fetch.writeLiveSidecar(nightDir, sidecar)
    return nightDir


def _sliceSpec(fromT: dt.datetime, toT: dt.datetime) -> FetchSpec:
    return FetchSpec(
        lokiAddr="https://loki.example",
        username="u",
        cluster="yagan",
        namespace="rapid-analysis",
        fromIso=fetch._fmtLogcliTime(fromT),
        toIso=fetch._fmtLogcliTime(toT),
    )


def test_findNightDirCovering_honours_watermark(tmpCacheRoot: Path) -> None:
    nightDir = _makeNightDir(tmpCacheRoot, watermark=_t(30))
    found = fetch.findNightDirCovering("yagan", "rapid-analysis", _t(10), _t(20))
    assert found == nightDir
    # A window ending past the watermark is not covered yet.
    assert fetch.findNightDirCovering("yagan", "rapid-analysis", _t(10), _t(31)) is None
    # Wrong cluster: nothing.
    assert fetch.findNightDirCovering("manke", "rapid-analysis", _t(10), _t(20)) is None


def test_materializeNightSlice_produces_normal_cache(tmpCacheRoot: Path) -> None:
    podTimes = {
        "sfm-runner-1": [_t(0), _t(5), _t(10), _t(15), _t(25)],
        "head-node": [_t(4), _t(6)],
        "quiet-pod": [_t(29)],
    }
    nightDir = _makeNightDir(tmpCacheRoot, watermark=_t(30), podTimes=podTimes)
    spec = _sliceSpec(_t(5), _t(15))
    sliceDir, meta = fetch.materializeNightSlice(nightDir, spec)

    assert meta["cacheReuse"] == "night-slice"
    assert meta["fetchComplete"] is True
    assert meta["sliceSource"] == str(nightDir)
    # Half-open [5, 15): sfm gets 12:05 and 12:10 but not 12:15.
    sfm = (sliceDir / "pods" / "sfm-runner-1.jsonl").read_bytes()
    assert sfm == _lokiLine(_t(5)) + _lokiLine(_t(10))
    # head-node's 12:06 line is in; quiet-pod has nothing in range.
    assert (sliceDir / "pods" / "head-node.jsonl").read_bytes() == _lokiLine(_t(6))
    assert not (sliceDir / "pods" / "quiet-pod.jsonl").exists()
    assert meta["pod_lines"] == {"sfm-runner-1": 2, "head-node": 1}
    assert (sliceDir / "pods.txt").read_text().split() == ["head-node", "sfm-runner-1"]
    # The result is a first-class cache: a second identical request is an
    # exact hit served without touching the night dir (or the network).
    againDir, againMeta = fetch.fetchAll(spec)
    assert againDir == sliceDir
    assert againMeta["cacheReuse"] == "exact"


def test_fetchAll_serves_slice_without_network(tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _makeNightDir(tmpCacheRoot, watermark=_t(30), podTimes={"sfm-runner-1": [_t(7)]})

    def boom(*args: Any, **kwargs: Any) -> bytes:
        raise AssertionError("fetchAll should not have run logcli")

    monkeypatch.setattr(fetch, "_run_logcli", boom)
    cacheDir, meta = fetch.fetchAll(_sliceSpec(_t(5), _t(10)))
    assert meta["cacheReuse"] == "night-slice"
    assert (cacheDir / "pods" / "sfm-runner-1.jsonl").read_bytes() == _lokiLine(_t(7))


def test_slice_inherits_night_fallshort_maps(tmpCacheRoot: Path) -> None:
    nightDir = _makeNightDir(tmpCacheRoot, watermark=_t(30), podTimes={"sfm-runner-1": [_t(7)]})
    sidecar = fetch.readLiveSidecar(nightDir)
    assert sidecar is not None
    sidecar["errors"] = {"dead-pod": "logcli timed out"}
    fetch.writeLiveSidecar(nightDir, sidecar)
    _, meta = fetch.materializeNightSlice(nightDir, _sliceSpec(_t(5), _t(10)))
    assert meta["fetchComplete"] is False
    assert "dead-pod" in meta["errors"]


def test_materializeNightSlice_honours_podRegex(tmpCacheRoot: Path) -> None:
    """A night-mode (AOS-filtered) request slices only matching pods and
    lands in the nested pods= dir a real filtered fetch would use."""
    podTimes = {
        "s-lsstcam-run-aos-worker-1": [_t(6)],
        "s-lsstcam-run-sfm-runner-1": [_t(7)],
    }
    nightDir = _makeNightDir(tmpCacheRoot, watermark=_t(30), podTimes=podTimes)
    sidecar = fetch.readLiveSidecar(nightDir)
    assert sidecar is not None
    sidecar["errors"] = {"s-lsstcam-run-sfm-runner-9": "logcli timed out"}
    fetch.writeLiveSidecar(nightDir, sidecar)

    spec = replace(_sliceSpec(_t(5), _t(10)), podRegex=".*aos.*")
    sliceDir, meta = fetch.materializeNightSlice(nightDir, spec)
    assert sliceDir.name.startswith("pods=")
    assert meta["pod_lines"] == {"s-lsstcam-run-aos-worker-1": 1}
    assert not (sliceDir / "pods" / "s-lsstcam-run-sfm-runner-1.jsonl").exists()
    # The SFM pod's error can't affect an AOS-only slice; it must not
    # spuriously flag this window incomplete.
    assert meta["errors"] == {}
    assert meta["fetchComplete"] is True


def test_fetchAll_serves_inprogress_night_clamped_to_watermark(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Night mode on the current night: the request is the night's own
    (future-ending) window, served as "the night so far" with no Loki
    round trip."""
    podTimes = {
        "s-lsstcam-run-aos-worker-1": [_t(6), _t(40)],
        "s-lsstcam-run-sfm-runner-1": [_t(7)],
    }
    nightDir = _makeNightDir(tmpCacheRoot, watermark=_t(30), podTimes=podTimes)

    def boom(*args: Any, **kwargs: Any) -> bytes:
        raise AssertionError("in-progress night should be sliced, not fetched")

    monkeypatch.setattr(fetch, "_run_logcli", boom)
    _pretendInProgress(monkeypatch)
    # The night's own window, exactly as the night-mode fetch path
    # builds it: the clamp keys off "request == the night's own window,
    # watermark short of its end, night not over".
    spec = replace(
        _sliceSpec(dayObsStartUtc(20260711), dayObsEndUtc(20260711)),
        podRegex=".*aos.*",
    )
    cacheDir, meta = fetch.fetchAll(spec)
    assert meta["cacheReuse"] == "night-slice"
    # Clamped to the watermark: the 12:40 line is not there yet.
    assert meta["spec"]["toIso"] == fetch._fmtLogcliTime(_t(30))
    assert meta["pod_lines"] == {"s-lsstcam-run-aos-worker-1": 1}
    # Re-opening against an unchanged watermark reuses the same slice.
    again, meta2 = fetch.fetchAll(spec)
    assert again == cacheDir
    assert meta2["cacheReuse"] == "exact"

    # Once it advances, the *path* moves with it — the window is
    # [nightStart, watermark] — so the same request writes a second,
    # wider directory and the first becomes a strict subset nothing will
    # read again. Both are on disk here; whose job it is to reclaim the
    # loser is server._supersededNightSlices, on the fetch-job callback.
    sidecar = fetch.readLiveSidecar(nightDir)
    assert sidecar is not None
    sidecar["watermarkIso"] = fetch._fmtLogcliTime(_t(45))
    for record in sidecar["pods"].values():
        record["watermarkIso"] = sidecar["watermarkIso"]
    fetch.writeLiveSidecar(nightDir, sidecar)
    wider, meta3 = fetch.fetchAll(spec)
    assert wider != cacheDir
    assert meta3["spec"]["toIso"] == fetch._fmtLogcliTime(_t(45))
    assert cacheDir.exists() and wider.exists()


def test_a_night_refetch_reclaims_the_window_it_supersedes(
    tmpCacheRoot: Path, siteCatalog: FakeSiteCatalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The two halves run together: a real clamped slice, then the real
    fetch-job callback over it.

    Both halves are pinned separately above — that an advancing watermark
    writes a second directory, and that the callback deletes what it
    supersedes — but the seam between them is ``job.meta["spec"]["toIso"]``
    carrying the *written* window rather than the requested one, which
    only real metas can show. An echo of the request would compare
    against night end and pass every assertion about the window it *did*
    supersede, while quietly deleting one it didn't: hence the regressed
    watermark below, which is what a cache wipe mid-night or one tick of
    a newly-seen pod failing leaves behind.
    """
    podTimes = {"s-lsstcam-run-aos-worker-1": [_t(6), _t(40)]}
    nightDir = _makeNightDir(tmpCacheRoot, watermark=_t(30), podTimes=podTimes)
    monkeypatch.setattr(
        fetch,
        "_run_logcli",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must be sliced, not fetched")),
    )
    _pretendInProgress(monkeypatch)
    spec = replace(_sliceSpec(dayObsStartUtc(20260711), dayObsEndUtc(20260711)), podRegex=".*aos.*")

    def watermarkTo(when: dt.datetime) -> None:
        sidecar = fetch.readLiveSidecar(nightDir)
        assert sidecar is not None
        sidecar["watermarkIso"] = fetch._fmtLogcliTime(when)
        for record in sidecar["pods"].values():
            record["watermarkIso"] = sidecar["watermarkIso"]
        fetch.writeLiveSidecar(nightDir, sidecar)

    earlierDir, _m = fetch.fetchAll(spec)  # [nightStart, 12:30)
    watermarkTo(_t(50))
    aheadDir, _m = fetch.fetchAll(spec)  # [nightStart, 12:50)
    watermarkTo(_t(45))  # the watermark regressed
    secondDir, secondMeta = fetch.fetchAll(spec)  # [nightStart, 12:45)
    assert len({earlierDir, aheadDir, secondDir}) == 3

    ctx = server.ServerContext(jobs=JobManager(), sites=siteCatalog.catalog, siteName=siteCatalog.defaultName)
    job = FetchJob(
        jobId="night-1",
        spec=spec,
        siteName=siteCatalog.defaultName,
        kind="night",
        dayObs=20260711,
    )
    job.cacheDir, job.meta = secondDir, secondMeta
    server._onFetchComplete(ctx)(job)

    assert not earlierDir.exists(), "the superseded window survived a real refetch"
    # The window that reaches *past* this one stays: it holds coverage
    # 12:45 doesn't, and only the written window's own end says so.
    assert aheadDir.exists(), "a window this fetch does not contain was deleted"
    # What was kept holds the line the earliest window was too early for.
    assert secondDir.exists()
    kept = (secondDir / fetch.PODS_DIR_NAME / "s-lsstcam-run-aos-worker-1.jsonl").read_bytes()
    assert kept == b"".join(_lokiLine(t) for t in (_t(6), _t(40)))
    state = ctx.getNightState(20260711)
    assert state is not None and state.cacheDir == secondDir


def test_an_sfm_night_refetch_reclaims_the_window_it_supersedes(
    tmpCacheRoot: Path, siteCatalog: FakeSiteCatalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The SFM half's "night so far" is a top-level window, a copy of the
    whole night up to the watermark: several GiB a click on the summit.
    Through real slices and the real callback, the one a refetch
    supersedes goes, and the night dir it was cut from stays."""
    podTimes = {"s-lsstcam-run-sfm-runner-1": [_t(6), _t(40)]}
    nightDir = _makeNightDir(tmpCacheRoot, watermark=_t(30), podTimes=podTimes)
    monkeypatch.setattr(
        fetch,
        "_run_logcli",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must be sliced, not fetched")),
    )
    _pretendInProgress(monkeypatch)
    spec = _sliceSpec(dayObsStartUtc(20260711), dayObsEndUtc(20260711))  # unfiltered

    earlierDir, _m = fetch.fetchAll(spec)  # [nightStart, 12:30)
    sidecar = fetch.readLiveSidecar(nightDir)
    assert sidecar is not None
    sidecar["watermarkIso"] = fetch._fmtLogcliTime(_t(45))
    for record in sidecar["pods"].values():
        record["watermarkIso"] = sidecar["watermarkIso"]
    fetch.writeLiveSidecar(nightDir, sidecar)
    laterDir, laterMeta = fetch.fetchAll(spec)  # [nightStart, 12:45)
    assert earlierDir.parent == laterDir.parent == nightDir.parent and earlierDir != laterDir

    ctx = server.ServerContext(jobs=JobManager(), sites=siteCatalog.catalog, siteName=siteCatalog.defaultName)
    job = FetchJob(
        jobId="night-1",
        spec=spec,
        siteName=siteCatalog.defaultName,
        kind="night",
        dayObs=20260711,
        nightView="sfm",
    )
    job.cacheDir, job.meta = laterDir, laterMeta
    server._onFetchComplete(ctx)(job)

    assert not earlierDir.exists(), "the superseded SFM window survived a real refetch"
    assert laterDir.exists() and nightDir.exists()
    assert fetch.readLiveSidecar(nightDir) is not None
    state = ctx.getNightState(20260711, "sfm")
    assert state is not None and state.cacheDir == laterDir


def test_fetchAll_does_not_clamp_arbitrary_future_windows(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A user window that merely *extends past* the watermark is not
    silently clamped — it falls through to a real fetch."""
    _makeNightDir(tmpCacheRoot, watermark=_t(30), podTimes={"s-lsstcam-run-aos-worker-1": [_t(6)]})
    calls: list[str] = []

    def fakeRunLogcli(_spec: FetchSpec, extraArgs: list[str], **_kw: Any) -> bytes:
        calls.append(extraArgs[0])
        return b""

    monkeypatch.setattr(fetch, "_run_logcli", fakeRunLogcli)
    spec = _sliceSpec(_t(10), _t(45))  # ends past the 12:30 watermark
    _, meta = fetch.fetchAll(spec)
    assert meta["cacheReuse"] == "none"
    assert calls  # it really went to Loki


def test_a_slice_that_fails_falls_back_to_a_fetch(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In live mode nearly every view is a slice of the night. Slicing is
    an optimisation, so one that fails (the volume filling up, say) costs
    the fetch that would have happened without it, not the view."""
    _makeNightDir(tmpCacheRoot, watermark=_t(30), podTimes={"sfm-runner-1": [_t(7)]})

    def volumeFull(nightDir: Path, spec: FetchSpec) -> tuple[Path, dict]:
        raise OSError(28, "No space left on device")

    calls: list[str] = []

    def fakeRunLogcli(_spec: FetchSpec, extraArgs: list[str], **_kw: Any) -> bytes:
        calls.append(extraArgs[0])
        return b""

    monkeypatch.setattr(fetch, "materializeNightSlice", volumeFull)
    monkeypatch.setattr(fetch, "_run_logcli", fakeRunLogcli)
    _, meta = fetch.fetchAll(_sliceSpec(_t(5), _t(10)))
    assert meta["cacheReuse"] == "none"
    assert calls


def test_findSupersetCache_skips_live_dirs(tmpCacheRoot: Path) -> None:
    """A live-built night dir must never be handed over as a superset —
    that path parses whole directories, and a night is minutes of parse."""
    nightDir = _makeNightDir(tmpCacheRoot, watermark=None, podTimes={"sfm-runner-1": [_t(7)]})
    # Give it the _meta.json a finalised night carries, so only the
    # sidecar check can exclude it.
    (nightDir / fetch.META_NAME).write_text(
        json.dumps(
            {
                "spec": {
                    "lokiAddr": "x",
                    "username": "u",
                    "cluster": "yagan",
                    "namespace": "rapid-analysis",
                    "fromIso": fetch._fmtLogcliTime(dayObsStartUtc(20260711)),
                    "toIso": fetch._fmtLogcliTime(dayObsEndUtc(20260711)),
                    "workers": 8,
                    "podRegex": None,
                },
                "fetchSchemaVersion": fetch.CACHE_SCHEMA_VERSION,
            }
        )
    )
    found = fetch.findSupersetCache(
        "yagan",
        "rapid-analysis",
        fetch._fmtLogcliTime(_t(5)),
        fetch._fmtLogcliTime(_t(10)),
    )
    assert found is None


def test_slice_carries_pod_lifecycle_events(tmpCacheRoot: Path) -> None:
    """The k8s/events stream is sliced by its own recorded byte count, and
    only for pods that emitted app logs in the window — matching a real
    fetch, which enumerates pods from the app-log series listing."""
    nightDir = _makeNightDir(
        tmpCacheRoot,
        watermark=_t(30),
        podTimes={"sfm-runner-1": [_t(6)], "quiet-pod": [_t(29)]},
        podEventTimes={
            "sfm-runner-1": [_t(4), _t(7), _t(20)],
            "quiet-pod": [_t(7)],
            "some-replicaset-abc12": [_t(7)],
        },
    )
    sliceDir, meta = fetch.materializeNightSlice(nightDir, _sliceSpec(_t(5), _t(10)))
    assert meta["pod_event_lines"] == {"sfm-runner-1": 1}
    events = (sliceDir / fetch.PODS_EVENTS_DIR_NAME / "sfm-runner-1.jsonl").read_bytes()
    assert events == _lokiLine(_t(7))  # [5, 10): not 12:04, not 12:20
    # No app logs in the window => no lifecycle file either, for a pod or
    # for an object that never had app logs at all.
    assert not (sliceDir / fetch.PODS_EVENTS_DIR_NAME / "quiet-pod.jsonl").exists()
    assert not (sliceDir / fetch.PODS_EVENTS_DIR_NAME / "some-replicaset-abc12.jsonl").exists()


def test_sliceFileByTime_refuses_to_slice_a_file_into_itself(tmp_path: Path) -> None:
    """The destination is opened "wb", which truncates — so src == dst
    would empty the file before a byte was read."""
    f = tmp_path / "pod.jsonl"
    _writeLines(f, [_t(1), _t(2)])
    before = f.read_bytes()
    with pytest.raises(fetch.FetchError, match="into itself"):
        fetch._sliceFileByTime(f, f, _t(0), _t(59), len(before))
    assert f.read_bytes() == before


def test_fetchAll_serves_the_nights_own_window_without_self_slicing(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between the watermark reaching night end and finalisation writing
    _meta.json — where --live-day-obs parks permanently — a request for
    the night's own all-pods window used to slice the night dir into
    itself, deleting every pod file. It gets handed the night dir."""
    nightDir = _makeNightDir(
        tmpCacheRoot, watermark=dayObsEndUtc(20260711), podTimes={"pod-a": [_t(3), _t(7)]}
    )
    (nightDir / fetch.META_NAME).unlink(missing_ok=True)
    podFile = nightDir / fetch.PODS_DIR_NAME / "pod-a.jsonl"
    before = podFile.read_bytes()

    def boom(*a: Any, **k: Any) -> bytes:
        raise AssertionError("no Loki round trip expected")

    monkeypatch.setattr(fetch, "_run_logcli", boom)
    spec = _sliceSpec(dayObsStartUtc(20260711), dayObsEndUtc(20260711))
    cacheDir, meta = fetch.fetchAll(spec)
    assert cacheDir == nightDir
    assert podFile.read_bytes() == before
    assert meta["pod_lines"] == {"pod-a": 2}
    assert meta["liveBuilt"] is True


def test_fetchAll_refuses_to_fetch_over_a_live_night_dir(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fresh fetch opens every pods/<pod>.jsonl "wb". Against a dir the
    poller is appending to that is silent corruption, so it is refused."""
    _makeNightDir(tmpCacheRoot, watermark=_t(30), podTimes={"pod-a": [_t(3)]})
    monkeypatch.setattr(fetch, "_run_logcli", lambda *a, **k: b"")
    _pretendInProgress(monkeypatch)
    spec = _sliceSpec(dayObsStartUtc(20260711), dayObsEndUtc(20260711))
    with pytest.raises(fetch.FetchError, match="live night directory"):
        fetch.fetchAll(spec, forceRefresh=True)


def test_a_night_that_has_ended_is_not_served_clamped(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Clamping is for the night in progress. A night that is over with
    its watermark short of its end is being re-pulled from Loki (or
    awaits the orphan sweep), and whoever asks for it wants all of it:
    the AOS half goes to Loki like any other fetch, into its own nested
    dir, and the SFM half, which is the night dir itself, is refused
    with the re-pull named rather than handed a truncated night marked
    complete."""
    nightDir = _makeNightDir(
        tmpCacheRoot, watermark=_t(30), podTimes={"s-lsstcam-run-aos-worker-1": [_t(6), _t(40)]}
    )
    monkeypatch.setattr(fetch, "_utcNow", lambda: dayObsEndUtc(20260711) + dt.timedelta(hours=1))
    calls: list[str] = []

    def fakeRunLogcli(_spec: FetchSpec, extraArgs: list[str], **_kw: Any) -> bytes:
        calls.append(extraArgs[0])
        return b""

    monkeypatch.setattr(fetch, "_run_logcli", fakeRunLogcli)
    own = _sliceSpec(dayObsStartUtc(20260711), dayObsEndUtc(20260711))
    aosDir, aosMeta = fetch.fetchAll(replace(own, podRegex=".*aos.*"))
    assert aosMeta["cacheReuse"] == "none" and calls, "the AOS half did not go to Loki"
    assert aosDir.parent == nightDir and aosDir.name.startswith("pods=")
    with pytest.raises(fetch.FetchError, match="still being pulled from Loki") as refused:
        fetch.fetchAll(own)
    assert fetch._fmtLogcliTime(_t(30)) in str(refused.value)
    clamped = windowCachePath(
        "yagan", "rapid-analysis", own.fromIso, fetch._fmtLogcliTime(_t(30)), podRegex=None
    )
    assert not clamped.exists(), "a slice of the ended night was written after all"
    assert (nightDir / fetch.PODS_DIR_NAME / "s-lsstcam-run-aos-worker-1.jsonl").exists()


def test_fetchAll_prefers_an_exact_cache_over_slicing(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A window already fetched in full is served as-is: the slice path
    must not overwrite it with a copy out of the night dir."""
    _makeNightDir(tmpCacheRoot, watermark=_t(30), podTimes={"pod-a": [_t(6), _t(7)]})
    spec = _sliceSpec(_t(5), _t(10))
    exactDir, _ = fetch.materializeNightSlice(  # any real window will do
        fetch.findNightDirCovering("yagan", "rapid-analysis", _t(5), _t(10)), spec  # type: ignore[arg-type]
    )
    # Mark it so we can tell it apart from a fresh slice.
    marker = exactDir / fetch.PODS_DIR_NAME / "hand-fetched.jsonl"
    marker.write_bytes(_lokiLine(_t(6)))

    def boom(*a: Any, **k: Any) -> bytes:
        raise AssertionError("no Loki round trip expected")

    monkeypatch.setattr(fetch, "_run_logcli", boom)
    again, meta = fetch.fetchAll(spec)
    assert again == exactDir
    assert meta["cacheReuse"] == "exact"
    assert marker.exists()  # untouched: no re-slice ran


def test_night_slice_prunes_files_a_failed_attempt_left_behind(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """summarizeAll enumerates pods/ rather than pods.txt, so a pod file
    stranded by an earlier attempt on this window would be parsed as part
    of it. A slice that rewrites the window clears them."""
    nightDir = _makeNightDir(tmpCacheRoot, watermark=_t(30), podTimes={"pod-a": [_t(6)]})
    spec = _sliceSpec(_t(5), _t(10))
    sliceDir = windowCachePath("yagan", "rapid-analysis", spec.fromIso, spec.toIso)
    (sliceDir / fetch.PODS_DIR_NAME).mkdir(parents=True)
    (sliceDir / fetch.PODS_DIR_NAME / "ghost-pod.jsonl").write_bytes(_lokiLine(_t(6)))

    _, meta = fetch.materializeNightSlice(nightDir, spec)
    assert not (sliceDir / fetch.PODS_DIR_NAME / "ghost-pod.jsonl").exists()
    assert meta["pod_lines"] == {"pod-a": 1}


def test_materializeNightSlice_leaves_partial_flag_on_failure(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A half-copied window must never look like a cache hit."""
    nightDir = _makeNightDir(tmpCacheRoot, watermark=_t(30), podTimes={"pod-a": [_t(6)]})
    monkeypatch.setattr(
        fetch, "_sliceFileByTime", lambda *a, **k: (_ for _ in ()).throw(OSError("disk gone"))
    )
    spec = _sliceSpec(_t(5), _t(10))
    with pytest.raises(OSError):
        fetch.materializeNightSlice(nightDir, spec)
    sliceDir = windowCachePath("yagan", "rapid-analysis", spec.fromIso, spec.toIso)
    assert (sliceDir / fetch.PARTIAL_FLAG).exists()


def test_concurrent_fetchAll_for_one_window_is_serialised(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two people clicking the same ready exposure at once used to have
    both threads writing the same pods/<pod>.jsonl. The window lock makes
    the loser wait and then take the winner's result as a cache hit."""
    import threading

    _makeNightDir(tmpCacheRoot, watermark=_t(30), podTimes={"pod-a": [_t(6), _t(7), _t(8)]})
    spec = _sliceSpec(_t(5), _t(10))
    inFlight = {"n": 0, "maxConcurrent": 0}
    guard = threading.Lock()
    realSlice = fetch._sliceNightInto

    def observedSlice(*a: Any, **k: Any) -> Any:
        with guard:
            inFlight["n"] += 1
            inFlight["maxConcurrent"] = max(inFlight["maxConcurrent"], inFlight["n"])
        try:
            time.sleep(0.05)
            return realSlice(*a, **k)
        finally:
            with guard:
                inFlight["n"] -= 1

    monkeypatch.setattr(fetch, "_sliceNightInto", observedSlice)
    monkeypatch.setattr(fetch, "_run_logcli", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no net")))

    results: list[tuple[Path, dict]] = []
    errors: list[Exception] = []

    def run() -> None:
        try:
            results.append(fetch.fetchAll(spec))
        except Exception as e:  # noqa: BLE001 — collected, then asserted on below
            errors.append(e)

    threads = [threading.Thread(target=run) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert not errors
    assert inFlight["maxConcurrent"] == 1
    assert len({str(d) for d, _ in results}) == 1
    # Exactly one thread did the copying; the others exact-hit its result.
    assert sorted(m["cacheReuse"] for _, m in results) == ["exact", "exact", "exact", "night-slice"]
    sliceDir = results[0][0]
    assert (sliceDir / fetch.PODS_DIR_NAME / "pod-a.jsonl").read_bytes() == b"".join(
        _lokiLine(t) for t in (_t(6), _t(7), _t(8))
    )


def test_clamped_slice_and_direct_window_fetch_are_serialised(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """fetchAll's lock is on the *requested* window path, and the clamped
    branch writes somewhere else: night mode on the current dayObs asks
    for the night's own window but slices into [nightStart, watermark].
    A direct request for exactly that window locks it as its own
    requested path — so the two used to be able to interleave bytes in
    the same pod files. _tryNightSlice now locks the slice's real
    destination too."""
    import threading

    _makeNightDir(tmpCacheRoot, watermark=_t(30), podTimes={"pod-a": [_t(6), _t(7), _t(8)]})
    _pretendInProgress(monkeypatch)
    nightOwn = _sliceSpec(dayObsStartUtc(20260711), dayObsEndUtc(20260711))  # clamps to the watermark
    direct = _sliceSpec(dayObsStartUtc(20260711), _t(30))  # the clamped target, asked for directly
    inFlight = {"n": 0, "maxConcurrent": 0}
    guard = threading.Lock()
    realSlice = fetch._sliceNightInto

    def observedSlice(*a: Any, **k: Any) -> Any:
        with guard:
            inFlight["n"] += 1
            inFlight["maxConcurrent"] = max(inFlight["maxConcurrent"], inFlight["n"])
        try:
            time.sleep(0.05)
            return realSlice(*a, **k)
        finally:
            with guard:
                inFlight["n"] -= 1

    monkeypatch.setattr(fetch, "_sliceNightInto", observedSlice)
    monkeypatch.setattr(fetch, "_run_logcli", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no net")))

    results: list[tuple[Path, dict]] = []
    errors: list[Exception] = []

    def run(spec: FetchSpec) -> None:
        try:
            results.append(fetch.fetchAll(spec))
        except Exception as e:  # noqa: BLE001 — collected, then asserted on below
            errors.append(e)

    threads = [threading.Thread(target=run, args=(s,)) for s in (nightOwn, direct, nightOwn, direct)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert not errors
    assert inFlight["maxConcurrent"] == 1
    # Both request shapes land on the one materialized window, whole.
    assert len({str(d) for d, _ in results}) == 1
    sliceDir = results[0][0]
    assert (sliceDir / fetch.PODS_DIR_NAME / "pod-a.jsonl").read_bytes() == b"".join(
        _lokiLine(t) for t in (_t(6), _t(7), _t(8))
    )


# ----- LiveNightManager -----------------------------------------------------


def _site() -> sites.Site:
    return sites.Site(
        name="summit",
        cluster="yagan",
        namespace="rapid-analysis",
        lokiAddr="https://loki.example",
        consdbUrl="https://consdb.example/query",
        consdbTokenFile=None,
        title="Summit Log Explorer",
    )


@pytest.fixture
def manager(tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch) -> live.LiveNightManager:
    """A manager whose network edges are stubbed to safe defaults.

    Individual tests override the stubs they care about. lag is zero so
    tick targets are exactly the ``now`` passed in.
    """
    monkeypatch.setattr(live, "listPods", lambda spec: [])
    monkeypatch.setattr(live, "fetchEventsWindowInto", lambda spec, a, b, fh: (0, True, ""))
    monkeypatch.setattr(
        live.exposureTimes, "queryExposureRecordsForDayObs", lambda dayObs, token, *, consdbUrl: []
    )
    return live.LiveNightManager(site=_site(), username="u", workers=2, pollS=60.0, lagS=0.0)


def _podFetchStub(times: list[dt.datetime], calls: list[Any] | None = None) -> Any:
    """A fetchPodWindowInto stand-in emitting ``times`` clipped to the window.

    Note the stub applies half-open ``[fromT, toT)`` semantics itself, so
    it cannot on its own reveal a boundary bug in the caller — hence the
    optional ``calls`` log, which lets a test assert that consecutive
    windows tile rather than trusting the stub to normalise them.
    """

    def stub(
        spec: FetchSpec, pod: str, fromT: dt.datetime, toT: dt.datetime, fh: BinaryIO
    ) -> tuple[int, bool, str]:
        if calls is not None:
            calls.append((pod, fromT, toT))
        n = 0
        for ts in times:
            if fromT <= ts < toT:
                fh.write(_lokiLine(ts))
                n += 1
        return n, True, ""

    return stub


def test_tick_appends_and_advances_watermark(
    manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(live, "listPods", lambda spec: ["pod-a"])
    # 12:10 sits exactly on the first tick's boundary: it must land in the
    # second window, exactly once. A closed upper bound would duplicate
    # it, and a fetch starting one tick-width late would drop it.
    monkeypatch.setattr(live, "fetchPodWindowInto", _podFetchStub([_t(3), _t(7), _t(10), _t(40)], calls))

    manager.tick(now=_t(10))
    snap = manager.snapshot()
    assert snap["dayObs"] == 20260711
    assert fetch._parseIso(snap["watermark"]) == _t(10)
    assert snap["totalLines"] == 2  # 12:10 and 12:40 are beyond the first target

    manager.tick(now=_t(50))
    snap = manager.snapshot()
    assert fetch._parseIso(snap["watermark"]) == _t(50)
    assert snap["totalLines"] == 4

    # The windows the poller *asked* for tile exactly: each starts where
    # the previous ended, with no overlap and no gap. Asserting on the
    # requests rather than the bytes is what makes this an off-by-one
    # test — the stub would silently absorb a half-open violation.
    assert [(c[1], c[2]) for c in calls] == [
        (dayObsStartUtc(20260711), _t(10)),
        (_t(10), _t(50)),
    ]
    nightDir = fetch.findNightDirCovering("yagan", "rapid-analysis", _t(1), _t(45))
    assert nightDir is not None
    podFile = nightDir / fetch.PODS_DIR_NAME / "pod-a.jsonl"
    # Ticks tile: four lines, once each, in order.
    assert podFile.read_bytes() == b"".join(_lokiLine(t) for t in (_t(3), _t(7), _t(10), _t(40)))


def test_failed_pod_holds_watermark_then_retries(
    manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, dt.datetime, dt.datetime]] = []

    def failingFetch(
        spec: FetchSpec, pod: str, fromT: dt.datetime, toT: dt.datetime, fh: BinaryIO
    ) -> tuple[int, bool, str]:
        calls.append((pod, fromT, toT))
        if pod == "pod-bad" and len([c for c in calls if c[0] == "pod-bad"]) == 1:
            raise fetch.FetchError("transient 502")
        fh.write(_lokiLine(fromT))
        return 1, True, ""

    monkeypatch.setattr(live, "listPods", lambda spec: ["pod-good", "pod-bad"])
    monkeypatch.setattr(live, "fetchPodWindowInto", failingFetch)

    manager.tick(now=_t(10))
    snap = manager.snapshot()
    assert "pod-bad" in snap["errors"]
    # Global watermark pinned at the failed pod's coverage (night start).
    assert fetch._parseIso(snap["watermark"]) == dayObsStartUtc(20260711)

    manager.tick(now=_t(20))
    snap = manager.snapshot()
    assert snap["errors"] == {}
    assert fetch._parseIso(snap["watermark"]) == _t(20)
    # The retry re-fetched pod-bad's whole missed span from night start.
    badCalls = [c for c in calls if c[0] == "pod-bad"]
    assert badCalls[1][1] == dayObsStartUtc(20260711)
    assert badCalls[1][2] == _t(20)


def test_pod_absent_from_listing_advances_free(
    manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(live, "listPods", lambda spec: ["pod-a"])
    monkeypatch.setattr(live, "fetchPodWindowInto", _podFetchStub([_t(3)]))
    manager.tick(now=_t(10))

    # pod-a stops emitting; the watermark must not stick at its death.
    monkeypatch.setattr(live, "listPods", lambda spec: [])
    manager.tick(now=_t(30))
    snap = manager.snapshot()
    assert fetch._parseIso(snap["watermark"]) == _t(30)


def _consdbStub(records: list[dict[str, Any]]) -> Any:
    return lambda dayObs, token, *, consdbUrl: records


def test_readiness_follows_watermark(manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch) -> None:
    # obs_end is TAI = UTC + 37 s. Shutter closes 12:10:00 and 12:29:00 UTC.
    records = [
        {"exposure_id": 2026071100001, "obs_end": "2026-07-11T12:10:37", "instrument": "lsstcam"},
        {"exposure_id": 2026071100002, "obs_end": "2026-07-11T12:29:37", "instrument": "lsstcam"},
    ]
    monkeypatch.setattr(live.exposureTimes, "queryExposureRecordsForDayObs", _consdbStub(records))
    manager.tick(now=_t(30))
    rows = {r["dataId"]: r for r in manager.snapshot()["exposures"]}
    # windowAfter (300 s) past 12:10 is 12:15 <= watermark 12:30: ready.
    assert rows[2026071100001]["ready"] is True
    # 12:29 + 300 s = 12:34 > 12:30: not yet.
    assert rows[2026071100002]["ready"] is False
    # Newest first.
    assert [r["dataId"] for r in manager.snapshot()["exposures"]] == [2026071100002, 2026071100001]
    # Records were persisted to the per-site exposure-time cache, so the
    # UI's /api/exposure-time lookup resolves instantly.
    cached = exposureTimes.lookupCachedRecord(2026071100001, siteName="summit")
    assert cached is not None and cached["obs_end"] == "2026-07-11T12:10:37"


def test_restart_recovery_truncates_unrecorded_bytes(
    tmpCacheRoot: Path, manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(live, "listPods", lambda spec: ["pod-a"])
    monkeypatch.setattr(live, "fetchPodWindowInto", _podFetchStub([_t(3)]))
    manager.tick(now=_t(10))
    nightDir = fetch.findNightDirCovering("yagan", "rapid-analysis", _t(1), _t(9))
    assert nightDir is not None
    podFile = nightDir / fetch.PODS_DIR_NAME / "pod-a.jsonl"
    recorded = podFile.stat().st_size
    # Simulate a crash mid-append: bytes on disk the sidecar never heard of.
    with open(podFile, "ab") as fh:
        fh.write(b'{"torn": ')

    fresh = live.LiveNightManager(site=_site(), username="u", workers=2, pollS=60.0, lagS=0.0)
    monkeypatch.setattr(live, "listPods", lambda spec: [])
    fresh.tick(now=_t(20))
    assert podFile.stat().st_size == recorded


def test_rollover_finalises_night(manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live, "listPods", lambda spec: ["pod-a"])
    monkeypatch.setattr(live, "fetchPodWindowInto", _podFetchStub([_t(3)]))
    # Verification pass agrees with what was appended.
    monkeypatch.setattr(live, "countPodWindow", lambda spec, pod, a, b: 1)
    manager.tick(now=_t(10))

    monkeypatch.setattr(live, "listPods", lambda spec: [])
    manager.tick(now=dt.datetime(2026, 7, 12, 12, 1, tzinfo=UTC))  # next dayObs

    oldNight = windowCachePath(
        "yagan",
        "rapid-analysis",
        fetch._fmtLogcliTime(dayObsStartUtc(20260711)),
        fetch._fmtLogcliTime(dayObsEndUtc(20260711)),
    )
    meta = json.loads((oldNight / fetch.META_NAME).read_text())
    assert meta["fetchComplete"] is True
    assert meta["liveBuilt"] is True
    assert meta["pod_lines"] == {"pod-a": 1}
    sidecar = fetch.readLiveSidecar(oldNight)
    assert sidecar is not None and sidecar["finalised"] is True
    # The manager has moved on to the new night.
    assert manager.snapshot()["dayObs"] == 20260712


def test_rollover_verification_refetches_mismatched_pod(
    manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(live, "listPods", lambda spec: ["pod-a"])
    monkeypatch.setattr(live, "fetchPodWindowInto", _podFetchStub([_t(3)]))
    manager.tick(now=_t(10))

    # The oracle says far more lines existed than were appended (e.g.
    # lines ingested later than the lag allowed for) — well past the
    # dedup-slack tolerance, so the pod must be refetched.
    refetchTimes = [_t(3) + dt.timedelta(seconds=i) for i in range(150)]
    monkeypatch.setattr(live, "fetchPodWindowInto", _podFetchStub(refetchTimes))
    monkeypatch.setattr(live, "countPodWindow", lambda spec, pod, a, b: 150)
    monkeypatch.setattr(live, "listPods", lambda spec: [])
    manager.tick(now=dt.datetime(2026, 7, 12, 12, 1, tzinfo=UTC))

    oldNight = windowCachePath(
        "yagan",
        "rapid-analysis",
        fetch._fmtLogcliTime(dayObsStartUtc(20260711)),
        fetch._fmtLogcliTime(dayObsEndUtc(20260711)),
    )
    meta = json.loads((oldNight / fetch.META_NAME).read_text())
    assert meta["pod_lines"] == {"pod-a": 150}
    assert meta["fetchComplete"] is True
    podFile = oldNight / fetch.PODS_DIR_NAME / "pod-a.jsonl"
    assert podFile.stat().st_size == sum(len(_lokiLine(ts)) for ts in refetchTimes)


def test_rollover_verification_tolerates_oracle_dedup_slack(
    manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """count_over_time counts duplicate storage-chunk entries the log
    path dedups (~tens of lines/pod/night, measured). A shortfall inside
    the tolerance must NOT trigger a whole-pod refetch — with strict
    equality, finalisation would re-pull nearly the entire night daily."""
    monkeypatch.setattr(live, "listPods", lambda spec: ["pod-a"])
    monkeypatch.setattr(live, "fetchPodWindowInto", _podFetchStub([_t(3)]))
    manager.tick(now=_t(10))

    def refetchForbidden(*a: Any, **k: Any) -> tuple[int, bool, str]:
        raise AssertionError("within-tolerance shortfall must not refetch")

    monkeypatch.setattr(live, "fetchPodWindowInto", refetchForbidden)
    # 1 line on disk, oracle claims 25: shortfall 24 <= tolerance floor.
    monkeypatch.setattr(live, "countPodWindow", lambda spec, pod, a, b: 25)
    monkeypatch.setattr(live, "listPods", lambda spec: [])
    manager.tick(now=dt.datetime(2026, 7, 12, 12, 1, tzinfo=UTC))

    oldNight = windowCachePath(
        "yagan",
        "rapid-analysis",
        fetch._fmtLogcliTime(dayObsStartUtc(20260711)),
        fetch._fmtLogcliTime(dayObsEndUtc(20260711)),
    )
    meta = json.loads((oldNight / fetch.META_NAME).read_text())
    assert meta["pod_lines"] == {"pod-a": 1}
    assert meta["pod_expected"] == {"pod-a": 25}  # recorded for the audit trail
    assert meta["fetchComplete"] is True


def test_fixed_dayobs_pins_the_night(tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """--live-day-obs: a staged historical night plays 'tonight' — the
    poller opens that night and the clock-driven rollover never fires."""
    monkeypatch.setattr(live, "listPods", lambda spec: [])
    monkeypatch.setattr(live, "fetchEventsWindowInto", lambda spec, a, b, fh: (0, True, ""))
    monkeypatch.setattr(
        live.exposureTimes, "queryExposureRecordsForDayObs", lambda dayObs, token, *, consdbUrl: []
    )
    mgr = live.LiveNightManager(
        site=_site(), username="u", workers=2, pollS=60.0, lagS=0.0, fixedDayObs=20260711
    )
    mgr.tick(now=dt.datetime(2026, 8, 10, 15, 0, tzinfo=UTC))  # "today" is a month later
    snap = mgr.snapshot()
    assert snap["dayObs"] == 20260711
    assert snap["nightStart"] == fetch._fmtLogcliTime(dayObsStartUtc(20260711))
    # A second tick on yet another day still doesn't roll the night over.
    mgr.tick(now=dt.datetime(2026, 8, 11, 15, 0, tzinfo=UTC))
    assert mgr.snapshot()["dayObs"] == 20260711


def test_snapshot_disabled_shape_from_server() -> None:
    """The /api/live contract when live mode is off is a static shape."""
    from ra_log_explorer.jobs import JobManager
    from ra_log_explorer.server import ServerContext

    ctx = ServerContext(jobs=JobManager())
    assert ctx.live is None


# ----- k8s/events demux -----------------------------------------------------


def _eventsStub(lines: list[bytes]) -> Any:
    """A fetchEventsWindowInto stand-in emitting ``lines`` verbatim."""

    def stub(spec: FetchSpec, fromT: dt.datetime, toT: dt.datetime, fh: BinaryIO) -> tuple[int, bool, str]:
        for raw in lines:
            fh.write(raw)
        return len(lines), True, ""

    return stub


def test_events_only_name_does_not_hold_the_watermark_back(
    manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The namespace-wide events query returns names that never emit app
    logs — rescheduled pods, and ReplicaSet/Job objects. They are kept,
    but they make no claim about app-log coverage, so one appearing must
    not drag the global watermark back to night start (which would strip
    every exposure of its "ready" state and stop every slice)."""
    monkeypatch.setattr(live, "listPods", lambda spec: ["pod-a"])
    monkeypatch.setattr(live, "fetchPodWindowInto", _podFetchStub([_t(3)]))
    manager.tick(now=_t(10))
    assert fetch._parseIso(manager.snapshot()["watermark"]) == _t(10)

    monkeypatch.setattr(
        live,
        "fetchEventsWindowInto",
        _eventsStub([_eventLine(_t(12), "some-replicaset-abc12"), _eventLine(_t(13), "pod-a")]),
    )
    manager.tick(now=_t(20))
    assert fetch._parseIso(manager.snapshot()["watermark"]) == _t(20)

    nightDir = fetch.findNightDirCovering("yagan", "rapid-analysis", _t(1), _t(20))
    assert nightDir is not None
    # Kept on disk, both of them — breadth is deliberate.
    assert (nightDir / fetch.PODS_EVENTS_DIR_NAME / "some-replicaset-abc12.jsonl").exists()
    assert (nightDir / fetch.PODS_EVENTS_DIR_NAME / "pod-a.jsonl").exists()
    sidecar = fetch.readLiveSidecar(nightDir)
    assert sidecar is not None
    # ...but filed apart from the pods, and with no watermark of its own.
    assert "some-replicaset-abc12" not in sidecar["pods"]
    assert sidecar["eventPods"]["some-replicaset-abc12"]["eventLines"] == 1
    assert "watermarkIso" not in sidecar["eventPods"]["some-replicaset-abc12"]
    # An app-log pod's events go on its own record, as before.
    assert sidecar["pods"]["pod-a"]["eventLines"] == 1
    # And pods.txt stays the app-log pod list a batch fetch would write.
    assert (nightDir / fetch.PODS_LIST_NAME).read_text().split() == ["pod-a"]


def test_event_only_name_promotes_when_it_starts_logging(
    manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pod seen in events before its first app log gets one record when
    it finally shows up in a listing, carrying its event counters over."""
    monkeypatch.setattr(live, "listPods", lambda spec: [])
    monkeypatch.setattr(live, "fetchEventsWindowInto", _eventsStub([_eventLine(_t(5), "pod-late")]))
    manager.tick(now=_t(10))

    monkeypatch.setattr(live, "listPods", lambda spec: ["pod-late"])
    monkeypatch.setattr(live, "fetchPodWindowInto", _podFetchStub([_t(12)]))
    monkeypatch.setattr(live, "fetchEventsWindowInto", _eventsStub([]))
    manager.tick(now=_t(20))

    nightDir = fetch.findNightDirCovering("yagan", "rapid-analysis", _t(1), _t(20))
    assert nightDir is not None
    sidecar = fetch.readLiveSidecar(nightDir)
    assert sidecar is not None
    assert sidecar["eventPods"] == {}
    record = sidecar["pods"]["pod-late"]
    assert record["lines"] == 1 and record["eventLines"] == 1
    assert fetch._parseIso(manager.snapshot()["watermark"]) == _t(20)


def test_events_fetch_failure_leaves_span_retryable(
    manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed events query must not advance the events watermark (the
    span is retried), must not block the app-log watermark, and must
    surface in the snapshot."""
    monkeypatch.setattr(live, "listPods", lambda spec: ["pod-a"])
    monkeypatch.setattr(live, "fetchPodWindowInto", _podFetchStub([_t(3)]))

    def boom(*a: Any, **k: Any) -> tuple[int, bool, str]:
        raise fetch.FetchError("logcli timed out")

    monkeypatch.setattr(live, "fetchEventsWindowInto", boom)
    manager.tick(now=_t(10))
    snap = manager.snapshot()
    assert "logcli timed out" in (snap["eventsError"] or "")
    assert fetch._parseIso(snap["watermark"]) == _t(10)  # app logs unaffected

    seen: list[tuple[dt.datetime, dt.datetime]] = []

    def record(spec: FetchSpec, fromT: dt.datetime, toT: dt.datetime, fh: BinaryIO) -> tuple[int, bool, str]:
        seen.append((fromT, toT))
        return 0, True, ""

    monkeypatch.setattr(live, "fetchEventsWindowInto", record)
    manager.tick(now=_t(20))
    # The retry covers the whole missed span, from night start.
    assert seen == [(dayObsStartUtc(20260711), _t(20))]
    assert manager.snapshot()["eventsError"] is None


def test_events_failure_is_retried_even_when_the_app_watermark_is_current(
    manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The events retry must not depend on the app-log frontier moving.

    Once the app-log watermark reaches the tick's target — which is
    permanent at night end, where every later tick and finalisation
    itself land on the early-return path — an events failure from an
    earlier tick would otherwise never be retried, and the night would
    finalise missing the tail's lifecycle markers."""
    monkeypatch.setattr(live, "listPods", lambda spec: ["pod-a"])
    monkeypatch.setattr(live, "fetchPodWindowInto", _podFetchStub([_t(3)]))

    def boom(*a: Any, **k: Any) -> tuple[int, bool, str]:
        raise fetch.FetchError("logcli timed out")

    monkeypatch.setattr(live, "fetchEventsWindowInto", boom)
    manager.tick(now=_t(10))
    assert "logcli timed out" in (manager.snapshot()["eventsError"] or "")

    # Same now again: target == watermark, so the app-log side has
    # nothing to do — the events span must still be retried.
    seen: list[tuple[dt.datetime, dt.datetime]] = []

    def record(spec: FetchSpec, fromT: dt.datetime, toT: dt.datetime, fh: BinaryIO) -> tuple[int, bool, str]:
        seen.append((fromT, toT))
        fh.write(_eventLine(_t(5), "pod-a"))
        return 1, True, ""

    monkeypatch.setattr(live, "fetchEventsWindowInto", record)
    manager.tick(now=_t(10))
    assert seen == [(dayObsStartUtc(20260711), _t(10))]
    assert manager.snapshot()["eventsError"] is None
    # The catch-up is durable: the sidecar on disk carries the advanced
    # events watermark, not just the in-memory copy.
    nightDir = fetch.findNightDirCovering("yagan", "rapid-analysis", _t(1), _t(9))
    assert nightDir is not None
    sidecar = fetch.readLiveSidecar(nightDir)
    assert sidecar is not None
    assert fetch._parseIso(sidecar["eventsWatermarkIso"]) == _t(10)
    assert (nightDir / fetch.PODS_EVENTS_DIR_NAME / "pod-a.jsonl").read_bytes() == _eventLine(_t(5), "pod-a")


def test_evictToFit_drops_the_live_sidecar_before_removing_a_night(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A finalised night is an ordinary evictable window, but its rmtree
    can fail part-way — and a tree that lost pod files while keeping its
    sidecar would still be offered up by findNightDirCovering, serving
    short slices that claim to be complete. The delete endpoints already
    unlink sidecars first; eviction must too."""
    nightDir = _makeNightDir(tmpCacheRoot, watermark=None, podTimes={"pod-a": [_t(3)]})
    (nightDir / fetch.META_NAME).write_text(json.dumps({"fetchSchemaVersion": fetch.CACHE_SCHEMA_VERSION}))
    fetch.markCacheViewed(nightDir, when=dt.datetime(2020, 1, 1, tzinfo=UTC))

    realRmtree = shutil.rmtree

    def wedgedRmtree(path: Any, *a: Any, **k: Any) -> None:
        if Path(path) == nightDir:
            raise OSError(39, "Directory not empty")
        realRmtree(path, *a, **k)

    monkeypatch.setattr(fetch.shutil, "rmtree", wedgedRmtree)
    removed, _ = fetch.evictToFit(maxBytes=0)
    assert removed == []  # the rmtree failed...
    assert nightDir.exists()
    # ...but the sidecar went first, so the survivor can't pass for a
    # usable night dir.
    assert fetch.readLiveSidecar(nightDir) is None
    assert fetch.findNightDirCovering("yagan", "rapid-analysis", _t(1), _t(9)) is None


def test_events_append_failure_rolls_back(
    manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Events are demuxed into many files with a single shared watermark,
    so a failure part-way has to roll back — otherwise the retry appends
    the already-written lines a second time and every POD_* marker in
    that span doubles for the rest of the night."""
    monkeypatch.setattr(live, "listPods", lambda spec: ["pod-a"])
    monkeypatch.setattr(live, "fetchPodWindowInto", _podFetchStub([_t(3)]))
    manager.tick(now=_t(10))
    nightDir = fetch.findNightDirCovering("yagan", "rapid-analysis", _t(1), _t(9))
    assert nightDir is not None
    eventsDir = nightDir / fetch.PODS_EVENTS_DIR_NAME

    # Make the *second* name's append fail for real: a directory where the
    # events file should be, so open(..., "ab") raises IsADirectoryError.
    # Names are appended in sorted order, so aaa-pod lands first.
    (eventsDir / "zzz-pod.jsonl").mkdir()
    monkeypatch.setattr(
        live,
        "fetchEventsWindowInto",
        _eventsStub([_eventLine(_t(15), "aaa-pod"), _eventLine(_t(16), "zzz-pod")]),
    )
    manager.tick(now=_t(20))
    # aaa-pod's append is undone along with the failed one.
    assert not (eventsDir / "aaa-pod.jsonl").exists()
    sidecar = fetch.readLiveSidecar(nightDir)
    assert sidecar is not None
    assert fetch._parseIso(sidecar["eventsWatermarkIso"]) == _t(10)
    assert sidecar["eventPods"]["aaa-pod"] == {"eventBytes": 0, "eventLines": 0}
    assert "events append failed" in (manager.snapshot()["eventsError"] or "")
    # The app-log side is unaffected and keeps advancing.
    assert fetch._parseIso(manager.snapshot()["watermark"]) == _t(20)

    # The retry replays the same span exactly once — no duplicates.
    (eventsDir / "zzz-pod.jsonl").rmdir()
    manager.tick(now=_t(30))
    assert (eventsDir / "aaa-pod.jsonl").read_bytes() == _eventLine(_t(15), "aaa-pod")
    assert (eventsDir / "zzz-pod.jsonl").read_bytes() == _eventLine(_t(16), "zzz-pod")
    assert manager.snapshot()["eventsError"] is None


def test_app_log_append_failure_rolls_back(
    manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A partial app-log append must leave nothing behind.

    The pod's watermark is deliberately not advanced when a fetch raises,
    so the same span is retried next tick and appended *after* whatever
    landed — and the sidecar's byte count, advanced only on success, then
    covers the stranded bytes too. The window would be durably
    duplicated, torn and out of time order while the line count still
    matched the oracle, so finalisation's verification would pass it as
    trustworthy. Nothing later ever revisits it.
    """
    monkeypatch.setattr(live, "listPods", lambda spec: ["pod-a"])
    monkeypatch.setattr(live, "fetchPodWindowInto", _podFetchStub([_t(3)]))
    manager.tick(now=_t(10))
    nightDir = fetch.findNightDirCovering("yagan", "rapid-analysis", _t(1), _t(9))
    assert nightDir is not None
    podFile = nightDir / fetch.PODS_DIR_NAME / "pod-a.jsonl"
    good = podFile.read_bytes()
    assert good == _lokiLine(_t(3))

    # Second tick: the staged bytes are fine, but the copy into the pod
    # file dies part-way (a full cache volume is the realistic cause —
    # the poller never evicts, and a busy night is ~9 GiB). Failing the
    # copy rather than stubbing _appendFile is the point: the rollback
    # under test lives inside it.
    realCopy = shutil.copyfileobj

    def partialThenFail(fromFh: Any, toFh: Any, *args: Any, **kwargs: Any) -> None:
        toFh.write(fromFh.read(20))  # a torn prefix of the increment
        toFh.flush()
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(shutil, "copyfileobj", partialThenFail)
    monkeypatch.setattr(live, "fetchPodWindowInto", _podFetchStub([_t(15), _t(16)]))
    manager.tick(now=_t(20))

    # Nothing of the failed span survived, and the record still describes
    # exactly the bytes on disk.
    assert podFile.read_bytes() == good
    sidecar = fetch.readLiveSidecar(nightDir)
    assert sidecar is not None
    assert sidecar["pods"]["pod-a"]["bytes"] == len(good)
    assert sidecar["pods"]["pod-a"]["lines"] == 1
    assert fetch._parseIso(sidecar["pods"]["pod-a"]["watermarkIso"]) == _t(10)

    # The retry replays the whole span exactly once, in order.
    monkeypatch.setattr(shutil, "copyfileobj", realCopy)
    monkeypatch.setattr(live, "fetchPodWindowInto", _podFetchStub([_t(15), _t(16)]))
    manager.tick(now=_t(30))
    assert podFile.read_bytes() == good + _lokiLine(_t(15)) + _lokiLine(_t(16))
    assert sidecar is not None
    after = fetch.readLiveSidecar(nightDir)
    assert after is not None
    assert after["pods"]["pod-a"]["bytes"] == podFile.stat().st_size
    assert after["pods"]["pod-a"]["lines"] == 3


def test_slicing_a_night_counts_as_using_the_night(
    manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """LRU has to see the source, not only the slice.

    Eviction ranks windows by `_last_viewed.txt`, and a slice serve used
    to touch only the slice's own. A finalised night whose slices are in
    daily use therefore looked untouched and was reclaimed first — the
    9 GiB thing nobody can cheaply rebuild, evicted to keep the cheap
    derivatives that came out of it.
    """
    monkeypatch.setattr(live, "listPods", lambda spec: ["pod-a"])
    monkeypatch.setattr(live, "fetchPodWindowInto", _podFetchStub([_t(3), _t(5)]))
    manager.tick(now=_t(10))
    nightDir = fetch.findNightDirCovering("yagan", "rapid-analysis", _t(1), _t(9))
    assert nightDir is not None

    stale = dt.datetime(2020, 1, 1, tzinfo=dt.timezone.utc)
    fetch.markCacheViewed(nightDir, when=stale)
    assert fetch.getCacheLastViewed(nightDir) == stale

    result = fetch._tryNightSlice(_sliceSpec(_t(2), _t(6)))
    assert result is not None
    sliceDir, _meta = result
    assert sliceDir != nightDir
    bumped = fetch.getCacheLastViewed(nightDir)
    assert bumped is not None and bumped > stale


def test_a_pod_being_refetched_suspends_slicing(
    manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While finalisation swaps a pod's file wholesale, no slice may be
    taken from the night.

    The pod's record reads zero bytes for the minutes the refetch takes,
    and a slicer honours that by *omitting the pod* — not by waiting.
    Finalisation has already cleared that pod's error flags, so the slice
    is written with fetchComplete: true, and every later identical
    request exact-hits it. That is a permanently wrong cache, produced
    exactly when people are opening the night that just ended.
    """
    monkeypatch.setattr(live, "listPods", lambda spec: ["pod-a"])
    monkeypatch.setattr(live, "fetchPodWindowInto", _podFetchStub([_t(3), _t(5)]))
    manager.tick(now=_t(10))
    nightDir = fetch.findNightDirCovering("yagan", "rapid-analysis", _t(1), _t(9))
    assert nightDir is not None
    spec = _sliceSpec(_t(2), _t(6))
    # Ordinarily this window slices straight out of the night.
    assert fetch._tryNightSlice(spec) is not None

    sidecar = fetch.readLiveSidecar(nightDir)
    assert sidecar is not None
    sidecar["rewritingPod"] = "pod-a"
    fetch.writeLiveSidecar(nightDir, sidecar)
    # Now it declines, so the caller does a real fetch rather than
    # materialising a silently pod-less window.
    assert fetch._tryNightSlice(spec) is None

    sidecar.pop("rewritingPod")
    fetch.writeLiveSidecar(nightDir, sidecar)
    assert fetch._tryNightSlice(spec) is not None


def test_a_refetch_starting_mid_slice_is_still_caught(
    manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate in `_tryNightSlice` reads the sidecar, then waits for the
    destination window's lock — which another thread's slice can hold for
    as long as its copy takes. A refetch beginning in that gap would be
    invisible to the check that already ran, so the copy itself has to
    look again. Otherwise the pod is omitted from a window written as
    complete, and every later identical request exact-hits it.
    """
    monkeypatch.setattr(live, "listPods", lambda spec: ["pod-a"])
    monkeypatch.setattr(live, "fetchPodWindowInto", _podFetchStub([_t(3), _t(5)]))
    manager.tick(now=_t(10))
    nightDir = fetch.findNightDirCovering("yagan", "rapid-analysis", _t(1), _t(9))
    assert nightDir is not None
    sidecar = fetch.readLiveSidecar(nightDir)
    assert sidecar is not None
    # The refetch has started since the gate looked: the pod publishes
    # zero durable bytes, and its error flags were cleared before it.
    sidecar["rewritingPod"] = "pod-a"
    sidecar["pods"]["pod-a"]["bytes"] = 0
    fetch.writeLiveSidecar(nightDir, sidecar)

    with pytest.raises(fetch.FetchError, match="rewriting pod-a"):
        fetch.materializeNightSlice(nightDir, _sliceSpec(_t(2), _t(6)))
    # And the aborted attempt left no window that could pass for a hit.
    target = windowCachePath(
        "yagan", "rapid-analysis", fetch._fmtLogcliTime(_t(2)), fetch._fmtLogcliTime(_t(6))
    )
    assert not (target / fetch.META_NAME).exists()


def test_unfilable_event_lines_are_counted_rather_than_silently_dropped(
    manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An events line with no ``name`` label can't be filed under a pod,
    so it is dropped — and the watermark advances past it, so nothing
    ever comes back for it. A dropped *Pod* event is a missing POD_*
    marker on somebody's timeline.

    Whether live Loki emits such a line is not answerable from this
    repo: the captured corpus is already demuxed, so every line in it
    lost the label on the way in. The count makes it answerable from the
    deployment's own /api/live rather than by assumption.
    """
    monkeypatch.setattr(live, "listPods", lambda spec: ["pod-a"])
    monkeypatch.setattr(live, "fetchPodWindowInto", _podFetchStub([_t(3)]))
    nameless = (
        json.dumps(
            {
                "labels": {},
                "line": "reason=Started kind=Pod count=1",
                "timestamp": "2026-07-11T12:15:00.000000000+00:00",
            }
        )
        + "\n"
    ).encode()
    monkeypatch.setattr(live, "fetchEventsWindowInto", _eventsStub([_eventLine(_t(14), "pod-a"), nameless]))
    manager.tick(now=_t(20))
    snap = manager.snapshot()
    assert snap["eventsUnfiled"] == 1
    # The filable line still landed, and the watermark still advanced —
    # the count is a report, not a brake.
    nightDir = fetch.findNightDirCovering("yagan", "rapid-analysis", _t(1), _t(9))
    assert nightDir is not None
    assert (nightDir / fetch.PODS_EVENTS_DIR_NAME / "pod-a.jsonl").exists()
    assert snap["eventsError"] is None

    # A clean tick doesn't reset it: it is cumulative for the night.
    monkeypatch.setattr(live, "fetchEventsWindowInto", _eventsStub([_eventLine(_t(25), "pod-a")]))
    manager.tick(now=_t(30))
    assert manager.snapshot()["eventsUnfiled"] == 1


def test_non_pod_events_are_inert_to_the_parser(tmp_path: Path) -> None:
    """Keeping ReplicaSet events is only safe because nothing downstream
    trips over them: summarizeAll enumerates pods from pods/, so a
    lifecycle file with no app-log sibling is never opened, and
    classifyK8sEvent drops any event whose object isn't a Pod."""
    from ra_log_explorer import parse

    (tmp_path / "pods").mkdir()
    (tmp_path / "pods_events").mkdir()
    (tmp_path / "pods" / "pod-a.jsonl").write_bytes(_lokiLine(_t(1)))
    (tmp_path / "pods_events" / "some-replicaset-abc12.jsonl").write_bytes(
        _eventLine(_t(2), "some-replicaset-abc12", "reason=SuccessfulCreate kind=ReplicaSet count=1")
    )
    summaries = parse.summarizeAll(tmp_path)
    assert [s.pod for s in summaries] == ["pod-a"]
    # And even if such a line were handed to the classifier, it declines.
    obj = json.loads(_eventLine(_t(2), "rs", "reason=SuccessfulCreate kind=ReplicaSet count=1"))
    assert parse.classifyK8sEvent("rs", obj) is None


# ----- recovery, orphans, and the deleted-cache case ------------------------


def test_recoverNight_wipes_a_dir_with_no_sidecar(
    tmpCacheRoot: Path, manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The poller owns the current night's path. A dir left there by
    something else (an aborted batch fetch) can't be trusted to line up
    with a watermark we never wrote, so it starts over."""
    nightDir = windowCachePath(
        "yagan",
        "rapid-analysis",
        fetch._fmtLogcliTime(dayObsStartUtc(20260711)),
        fetch._fmtLogcliTime(dayObsEndUtc(20260711)),
    )
    (nightDir / fetch.PODS_DIR_NAME).mkdir(parents=True)
    (nightDir / fetch.PODS_DIR_NAME / "stale-pod.jsonl").write_bytes(_lokiLine(_t(1)))
    (nightDir / fetch.META_NAME).write_text("{}")

    monkeypatch.setattr(live, "listPods", lambda spec: [])
    manager.tick(now=_t(10))
    assert not (nightDir / fetch.PODS_DIR_NAME / "stale-pod.jsonl").exists()
    assert not (nightDir / fetch.META_NAME).exists()
    assert fetch.readLiveSidecar(nightDir) is not None


def test_recoverNight_clears_stranded_temp_files(
    manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Increments stage through temp files in the night dir; a crash mid
    tick strands them where nothing else would ever clean them up."""
    monkeypatch.setattr(live, "listPods", lambda spec: ["pod-a"])
    monkeypatch.setattr(live, "fetchPodWindowInto", _podFetchStub([_t(3)]))
    manager.tick(now=_t(10))
    nightDir = fetch.findNightDirCovering("yagan", "rapid-analysis", _t(1), _t(9))
    assert nightDir is not None
    (nightDir / "live-inc-xyz.jsonl").write_bytes(b"half a fetch")
    (nightDir / "live-events-xyz.jsonl").write_bytes(b"half a fetch")

    fresh = live.LiveNightManager(site=_site(), username="u", workers=2, pollS=60.0, lagS=0.0)
    monkeypatch.setattr(live, "listPods", lambda spec: [])
    fresh.tick(now=_t(20))
    assert not (nightDir / "live-inc-xyz.jsonl").exists()
    assert not (nightDir / "live-events-xyz.jsonl").exists()


def test_openNight_adopts_a_finalised_night_without_fetching(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--live-day-obs pointed at an already-finalised night: nothing left
    to fetch, so the poller must adopt it rather than re-pull the night."""
    _makeNightDir(tmpCacheRoot, watermark=None, podTimes={"pod-a": [_t(3)]})  # watermark=None => finalised

    def boom(*a: Any, **k: Any) -> Any:
        raise AssertionError("a finalised night must not be re-fetched")

    monkeypatch.setattr(live, "listPods", boom)
    monkeypatch.setattr(live, "fetchPodWindowInto", boom)
    monkeypatch.setattr(live, "fetchEventsWindowInto", boom)
    monkeypatch.setattr(
        live.exposureTimes, "queryExposureRecordsForDayObs", lambda dayObs, token, *, consdbUrl: []
    )
    mgr = live.LiveNightManager(
        site=_site(), username="u", workers=2, pollS=60.0, lagS=0.0, fixedDayObs=20260711
    )
    mgr.tick(now=dt.datetime(2026, 8, 10, 15, 0, tzinfo=UTC))
    snap = mgr.snapshot()
    assert snap["finalised"] is True
    assert snap["totalLines"] == 1


def test_cache_wipe_under_the_poller_recovers(
    tmpCacheRoot: Path, manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DELETE /api/cache is one click on the home page and takes the
    active night dir with it. Before, every later tick died writing to a
    directory that no longer existed, and live mode stayed dead until the
    next noon rollover."""
    import shutil

    monkeypatch.setattr(live, "listPods", lambda spec: ["pod-a"])
    monkeypatch.setattr(live, "fetchPodWindowInto", _podFetchStub([_t(3), _t(20)]))
    manager.tick(now=_t(10))

    shutil.rmtree(tmpCacheRoot)  # what server._deleteCacheRoot does
    tmpCacheRoot.mkdir(parents=True, exist_ok=True)

    manager.tick(now=_t(30))
    snap = manager.snapshot()
    assert fetch._parseIso(snap["watermark"]) == _t(30)
    nightDir = fetch.findNightDirCovering("yagan", "rapid-analysis", _t(1), _t(30))
    assert nightDir is not None
    # Re-fetched from night start, so nothing is missing from the rebuild.
    assert (nightDir / fetch.PODS_DIR_NAME / "pod-a.jsonl").read_bytes() == _lokiLine(_t(3)) + _lokiLine(
        _t(20)
    )


def test_orphaned_night_is_finalised_on_a_later_tick(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restart across noon leaves the previous night unfinalised: no
    _meta.json, so the cache listing skips it and LRU eviction can't
    reclaim it, while du still counts its ~9 GiB against the cap. The
    poller sweeps for those when it opens a new night."""
    orphan = _makeNightDir(
        tmpCacheRoot,
        dayObs=20260710,
        watermark=_t(30) - dt.timedelta(days=1),
        podTimes={"pod-a": [dt.datetime(2026, 7, 10, 13, 0, tzinfo=UTC)]},
    )
    assert not (orphan / fetch.META_NAME).exists()
    assert fetch._iterCacheDirs(tmpCacheRoot) == []  # invisible to eviction

    monkeypatch.setattr(live, "listPods", lambda spec: [])
    monkeypatch.setattr(live, "fetchEventsWindowInto", lambda spec, a, b, fh: (0, True, ""))
    monkeypatch.setattr(live, "countPodWindow", lambda spec, pod, a, b: 1)
    monkeypatch.setattr(
        live.exposureTimes, "queryExposureRecordsForDayObs", lambda dayObs, token, *, consdbUrl: []
    )
    mgr = live.LiveNightManager(site=_site(), username="u", workers=2, pollS=60.0, lagS=0.0)
    mgr.tick(now=_t(10))  # opens 20260711, sweeps, finalises the orphan

    meta = json.loads((orphan / fetch.META_NAME).read_text())
    assert meta["liveBuilt"] is True
    assert meta["pod_lines"] == {"pod-a": 1}
    sidecar = fetch.readLiveSidecar(orphan)
    assert sidecar is not None and sidecar["finalised"] is True
    # Now a first-class window: listed, and reclaimable by LRU eviction.
    assert orphan in fetch._iterCacheDirs(tmpCacheRoot)
    assert mgr.snapshot()["orphanError"] is None
    assert mgr.snapshot()["dayObs"] == 20260711


def test_orphan_finalisation_failure_never_breaks_the_tick(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _makeNightDir(
        tmpCacheRoot,
        dayObs=20260710,
        watermark=_t(30) - dt.timedelta(days=1),
        podTimes={"pod-a": [dt.datetime(2026, 7, 10, 13, 0, tzinfo=UTC)]},
    )

    def listPods(spec: FetchSpec) -> list[str]:
        if spec.fromIso.startswith("2026-07-10"):
            raise fetch.FetchError("loki is down for that night")
        return []

    monkeypatch.setattr(live, "listPods", listPods)
    monkeypatch.setattr(live, "fetchEventsWindowInto", lambda spec, a, b, fh: (0, True, ""))
    monkeypatch.setattr(
        live.exposureTimes, "queryExposureRecordsForDayObs", lambda dayObs, token, *, consdbUrl: []
    )
    mgr = live.LiveNightManager(site=_site(), username="u", workers=2, pollS=60.0, lagS=0.0)
    mgr.tick(now=_t(10))
    snap = mgr.snapshot()
    assert "loki is down" in (snap["orphanError"] or "")
    # The current night's own tick still completed.
    assert fetch._parseIso(snap["watermark"]) == _t(10)
    # It is re-queued, not dropped: a night nobody finalises is the whole
    # problem, so it keeps being retried (one aborted listing per tick).
    mgr.tick(now=_t(20))
    assert "loki is down" in (mgr.snapshot()["orphanError"] or "")


def test_runLoop_survives_a_failing_tick(
    manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The poll loop is the only thing keeping live mode alive; one bad
    cycle must be reported, not fatal."""
    calls = {"n": 0}

    def flakyTick(now: dt.datetime | None = None) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("kaboom")
        manager.stop()

    monkeypatch.setattr(manager, "tick", flakyTick)
    monkeypatch.setattr(manager, "_pollS", 30.0)
    manager._runLoop()
    assert calls["n"] >= 2
    assert "kaboom" in (manager.snapshot()["lastError"] or "")


# ----- finalisation ---------------------------------------------------------


def test_rollover_refetch_keeps_its_own_incomplete_flag(
    manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The end-of-night refetch can itself come back unreconcilable (the
    split floor). Clearing the pod's old flags after that call erased the
    new one, publishing the night as complete while a pod was short."""
    monkeypatch.setattr(live, "listPods", lambda spec: ["pod-a"])
    monkeypatch.setattr(live, "fetchPodWindowInto", _podFetchStub([_t(3)]))
    manager.tick(now=_t(10))

    def incompleteRefetch(
        spec: FetchSpec, pod: str, fromT: dt.datetime, toT: dt.datetime, fh: BinaryIO
    ) -> tuple[int, bool, str]:
        fh.write(_lokiLine(_t(3)))
        return 1, False, "burst below the split floor"

    monkeypatch.setattr(live, "fetchPodWindowInto", incompleteRefetch)
    monkeypatch.setattr(live, "countPodWindow", lambda spec, pod, a, b: 9999)
    monkeypatch.setattr(live, "listPods", lambda spec: [])
    manager.tick(now=dt.datetime(2026, 7, 12, 12, 1, tzinfo=UTC))

    oldNight = windowCachePath(
        "yagan",
        "rapid-analysis",
        fetch._fmtLogcliTime(dayObsStartUtc(20260711)),
        fetch._fmtLogcliTime(dayObsEndUtc(20260711)),
    )
    meta = json.loads((oldNight / fetch.META_NAME).read_text())
    assert meta["incomplete_pods"] == {"pod-a": "burst below the split floor"}
    assert meta["fetchComplete"] is False


def test_refetch_publishes_zero_bytes_before_swapping_the_file(
    manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request thread slicing this pod reads the sidecar, then the file.
    Across the refetch's os.replace it could pair the old byte count with
    the new inode and copy a prefix of it; publishing zero first makes
    the worst case "nothing yet" instead of "a truncated window"."""
    monkeypatch.setattr(live, "listPods", lambda spec: ["pod-a"])
    monkeypatch.setattr(live, "fetchPodWindowInto", _podFetchStub([_t(3)]))
    manager.tick(now=_t(10))
    nightDir = fetch.findNightDirCovering("yagan", "rapid-analysis", _t(1), _t(9))
    assert nightDir is not None

    seen: list[int] = []

    def observingRefetch(
        spec: FetchSpec, pod: str, fromT: dt.datetime, toT: dt.datetime, fh: BinaryIO
    ) -> tuple[int, bool, str]:
        # What a concurrent reader would see mid-swap.
        sidecar = fetch.readLiveSidecar(nightDir)
        assert sidecar is not None
        seen.append(int(sidecar["pods"]["pod-a"]["bytes"]))
        fh.write(_lokiLine(_t(3)))
        return 1, True, ""

    monkeypatch.setattr(live, "fetchPodWindowInto", observingRefetch)
    monkeypatch.setattr(live, "countPodWindow", lambda spec, pod, a, b: 9999)
    monkeypatch.setattr(live, "listPods", lambda spec: [])
    manager.tick(now=dt.datetime(2026, 7, 12, 12, 1, tzinfo=UTC))
    assert seen == [0]
    sidecar = fetch.readLiveSidecar(nightDir)
    assert sidecar is not None and sidecar["pods"]["pod-a"]["bytes"] > 0


# ----- instruments ----------------------------------------------------------


def test_colliding_ids_across_instruments_both_appear(
    manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """LSSTCam and LATISS both number from 1 each night, so on any night
    they co-observe the same id names a different exposure on each. Both
    have to show up, each linkable to its own instrument."""
    records = [
        {"exposure_id": 2026071100001, "obs_end": "2026-07-11T12:05:37", "instrument": "lsstcam"},
        {"exposure_id": 2026071100001, "obs_end": "2026-07-11T12:06:37", "instrument": "latiss"},
    ]
    monkeypatch.setattr(live.exposureTimes, "queryExposureRecordsForDayObs", _consdbStub(records))
    manager.tick(now=_t(30))
    rows = manager.snapshot()["exposures"]
    assert [(r["dataId"], r["instrument"]) for r in rows] == [
        (2026071100001, "latiss"),
        (2026071100001, "lsstcam"),
    ]
    assert all(r["ready"] for r in rows)
    # Each is cached under its own key; the bare key holds the probe-order
    # winner, which is what a lookup with no instrument resolves to.
    latiss = exposureTimes.lookupCachedRecord(2026071100001, siteName="summit", instrument="latiss")
    assert latiss is not None and latiss["obs_end"] == "2026-07-11T12:06:37"
    bare = exposureTimes.lookupCachedRecord(2026071100001, siteName="summit")
    assert bare is not None and bare["instrument"] == "lsstcam"


def test_consdb_records_are_persisted_once_and_as_a_whole(
    manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Records are immutable, so re-writing the per-site cache file every
    tick is pure churn on the cache volume. But when something *is* new
    the whole list has to go in, not just the delta: the bare-id keys
    hold the probe-order winner across instruments, which can't be
    decided from a subset."""
    cam = {"exposure_id": 2026071100001, "obs_end": "2026-07-11T12:05:37", "instrument": "lsstcam"}
    latiss = {"exposure_id": 2026071100001, "obs_end": "2026-07-11T12:06:37", "instrument": "latiss"}
    stored: list[list[dict[str, Any]]] = []
    monkeypatch.setattr(
        live.exposureTimes,
        "storeCachedRecordList",
        lambda records, *, siteName: stored.append(list(records)),
    )
    monkeypatch.setattr(live.exposureTimes, "queryExposureRecordsForDayObs", _consdbStub([cam]))
    manager.tick(now=_t(10))
    manager.tick(now=_t(20))  # nothing new
    assert len(stored) == 1

    # The LATISS exposure turns up late. The whole list is re-offered, so
    # the bare key stays the probe-order (LSSTCam) record rather than
    # being overwritten by the only record in the delta.
    monkeypatch.setattr(live.exposureTimes, "queryExposureRecordsForDayObs", _consdbStub([cam, latiss]))
    manager.tick(now=_t(30))
    assert len(stored) == 2
    assert stored[1] == [cam, latiss]


def test_orphan_sweep_ignores_a_night_that_has_not_ended(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--live-day-obs pins the poller to a historical night, which makes
    the *real* current night's dir "not the one we're tracking" without
    it being finished. Topping that up to an end-time in the future would
    mark a night complete that isn't."""
    _makeNightDir(
        tmpCacheRoot,
        dayObs=20260810,
        watermark=dt.datetime(2026, 8, 10, 14, 0, tzinfo=UTC),
        podTimes={"pod-a": [dt.datetime(2026, 8, 10, 13, 0, tzinfo=UTC)]},
    )
    inProgress = windowCachePath(
        "yagan",
        "rapid-analysis",
        fetch._fmtLogcliTime(dayObsStartUtc(20260810)),
        fetch._fmtLogcliTime(dayObsEndUtc(20260810)),
    )
    monkeypatch.setattr(live, "listPods", lambda spec: [])
    monkeypatch.setattr(live, "fetchEventsWindowInto", lambda spec, a, b, fh: (0, True, ""))
    monkeypatch.setattr(
        live.exposureTimes, "queryExposureRecordsForDayObs", lambda dayObs, token, *, consdbUrl: []
    )
    mgr = live.LiveNightManager(
        site=_site(), username="u", workers=2, pollS=60.0, lagS=0.0, fixedDayObs=20260711
    )
    mgr.tick(now=dt.datetime(2026, 8, 10, 15, 0, tzinfo=UTC))
    assert not (inProgress / fetch.META_NAME).exists()
    assert mgr.snapshot()["orphanError"] is None


def test_fresh_fetch_prunes_files_a_failed_attempt_left_behind(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same hazard as the slice path: summarizeAll reads the directory,
    not pods.txt, so a pod file stranded by an earlier attempt on this
    window would be parsed as part of it."""
    spec = _sliceSpec(_t(5), _t(10))
    windowDir = windowCachePath("yagan", "rapid-analysis", spec.fromIso, spec.toIso)
    (windowDir / fetch.PODS_DIR_NAME).mkdir(parents=True)
    (windowDir / fetch.PODS_DIR_NAME / "ghost-pod.jsonl").write_bytes(_lokiLine(_t(6)))
    (windowDir / fetch.PODS_EVENTS_DIR_NAME).mkdir(parents=True)
    (windowDir / fetch.PODS_EVENTS_DIR_NAME / "ghost-pod.jsonl").write_bytes(_lokiLine(_t(6)))

    monkeypatch.setattr(fetch, "listPods", lambda spec: ["real-pod"])
    monkeypatch.setattr(fetch, "_fetchOnePod", lambda spec, pod, outPath: _writeOnePod(outPath, [_t(6)]))
    monkeypatch.setattr(fetch, "_fetchOnePodEvents", lambda spec, pod, outPath: 0)
    cacheDir, meta = fetch.fetchAll(spec)
    assert not (cacheDir / fetch.PODS_DIR_NAME / "ghost-pod.jsonl").exists()
    assert not (cacheDir / fetch.PODS_EVENTS_DIR_NAME / "ghost-pod.jsonl").exists()
    assert sorted(p.stem for p in (cacheDir / fetch.PODS_DIR_NAME).glob("*.jsonl")) == ["real-pod"]


def _writeOnePod(outPath: Path, times: list[dt.datetime]) -> Any:
    outPath.write_bytes(b"".join(_lokiLine(t) for t in times))
    return fetch._PodFetch(
        pod=outPath.stem,
        nbytes=outPath.stat().st_size,
        lines=len(times),
        complete=True,
        reason="",
        expected=len(times),
    )


def test_a_failed_rollover_does_not_block_the_new_night(
    manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finalisation does a real top-up, so Loki being unwell can fail it.
    Opening tonight is the urgent half — the old night is left to the
    orphan sweep rather than retried in front of everything else."""
    monkeypatch.setattr(live, "listPods", lambda spec: ["pod-a"])
    monkeypatch.setattr(live, "fetchPodWindowInto", _podFetchStub([_t(3)]))
    manager.tick(now=_t(10))

    def listPods(spec: FetchSpec) -> list[str]:
        if spec.fromIso.startswith("2026-07-11"):
            raise fetch.FetchError("loki is down")
        return []

    monkeypatch.setattr(live, "listPods", listPods)
    manager.tick(now=dt.datetime(2026, 7, 12, 12, 1, tzinfo=UTC))
    snap = manager.snapshot()
    assert snap["dayObs"] == 20260712  # tonight opened regardless
    assert "loki is down" in (snap["orphanError"] or "")

    # Once Loki recovers, the sweep finishes the job.
    monkeypatch.setattr(live, "listPods", lambda spec: [])
    monkeypatch.setattr(live, "countPodWindow", lambda spec, pod, a, b: 1)
    manager.tick(now=dt.datetime(2026, 7, 12, 12, 5, tzinfo=UTC))
    oldNight = windowCachePath(
        "yagan",
        "rapid-analysis",
        fetch._fmtLogcliTime(dayObsStartUtc(20260711)),
        fetch._fmtLogcliTime(dayObsEndUtc(20260711)),
    )
    assert json.loads((oldNight / fetch.META_NAME).read_text())["liveBuilt"] is True
    assert manager.snapshot()["orphanError"] is None


def test_an_unreconcilable_increment_flags_the_pod(
    manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chunk the fetcher couldn't prove lossless (the split floor) is a
    soft fall-short: the lines that did arrive are kept and the watermark
    advances, but the pod is flagged so the night can't pass for
    complete. It stays flagged for the rest of the night — a pod short
    somewhere may be short anywhere, including in a later slice."""

    def unreconcilable(
        spec: FetchSpec, pod: str, fromT: dt.datetime, toT: dt.datetime, fh: BinaryIO
    ) -> tuple[int, bool, str]:
        fh.write(_lokiLine(fromT))
        return 1, False, "5000-line burst in under a second"

    monkeypatch.setattr(live, "listPods", lambda spec: ["pod-a"])
    monkeypatch.setattr(live, "fetchPodWindowInto", unreconcilable)
    manager.tick(now=_t(10))
    snap = manager.snapshot()
    assert snap["incompletePods"] == {"pod-a": "5000-line burst in under a second"}
    assert fetch._parseIso(snap["watermark"]) == _t(10)  # not a hard failure

    # And it reaches any window sliced out of the night.
    nightDir = fetch.findNightDirCovering("yagan", "rapid-analysis", _t(1), _t(9))
    assert nightDir is not None
    _, meta = fetch.materializeNightSlice(nightDir, _sliceSpec(_t(1), _t(9)))
    assert meta["fetchComplete"] is False
    assert "pod-a" in meta["incomplete_pods"]


def test_a_failed_end_of_night_refetch_is_reported_not_swallowed(
    manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refetch is the last chance to be right about a short pod. If
    it can't run, the night must say so rather than ship as complete."""
    monkeypatch.setattr(live, "listPods", lambda spec: ["pod-a"])
    monkeypatch.setattr(live, "fetchPodWindowInto", _podFetchStub([_t(3)]))
    manager.tick(now=_t(10))

    def failingRefetch(*a: Any, **k: Any) -> tuple[int, bool, str]:
        raise fetch.FetchError("logcli timed out")

    monkeypatch.setattr(live, "fetchPodWindowInto", failingRefetch)
    monkeypatch.setattr(live, "countPodWindow", lambda spec, pod, a, b: 9999)
    monkeypatch.setattr(live, "listPods", lambda spec: [])
    manager.tick(now=dt.datetime(2026, 7, 12, 12, 1, tzinfo=UTC))

    oldNight = windowCachePath(
        "yagan",
        "rapid-analysis",
        fetch._fmtLogcliTime(dayObsStartUtc(20260711)),
        fetch._fmtLogcliTime(dayObsEndUtc(20260711)),
    )
    meta = json.loads((oldNight / fetch.META_NAME).read_text())
    assert "end-of-night refetch failed" in meta["errors"]["pod-a"]
    assert meta["fetchComplete"] is False


def test_events_rollback_truncates_rather_than_deleting_prior_content(
    manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A name that already had events keeps them: the rollback undoes
    this span's append, not the file."""
    monkeypatch.setattr(live, "listPods", lambda spec: ["pod-a"])
    monkeypatch.setattr(live, "fetchPodWindowInto", _podFetchStub([_t(3)]))
    monkeypatch.setattr(live, "fetchEventsWindowInto", _eventsStub([_eventLine(_t(5), "aaa-pod")]))
    manager.tick(now=_t(10))
    nightDir = fetch.findNightDirCovering("yagan", "rapid-analysis", _t(1), _t(9))
    assert nightDir is not None
    eventsDir = nightDir / fetch.PODS_EVENTS_DIR_NAME
    firstSpan = (eventsDir / "aaa-pod.jsonl").read_bytes()
    assert firstSpan == _eventLine(_t(5), "aaa-pod")

    (eventsDir / "zzz-pod.jsonl").mkdir()
    monkeypatch.setattr(
        live,
        "fetchEventsWindowInto",
        _eventsStub([_eventLine(_t(15), "aaa-pod"), _eventLine(_t(16), "zzz-pod")]),
    )
    manager.tick(now=_t(20))
    assert (eventsDir / "aaa-pod.jsonl").read_bytes() == firstSpan
    sidecar = fetch.readLiveSidecar(nightDir)
    assert sidecar is not None
    assert sidecar["eventPods"]["aaa-pod"]["eventLines"] == 1


def test_recoverNight_drops_event_files_the_sidecar_never_heard_of(
    tmpCacheRoot: Path, manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bytes nothing vouches for are bytes we can't place in time."""
    nightDir = _makeNightDir(tmpCacheRoot, watermark=_t(10), podTimes={"pod-a": [_t(3)]})
    (nightDir / fetch.PODS_EVENTS_DIR_NAME / "ghost.jsonl").write_bytes(_eventLine(_t(4), "ghost"))
    monkeypatch.setattr(live, "listPods", lambda spec: [])
    manager.tick(now=_t(20))
    assert not (nightDir / fetch.PODS_EVENTS_DIR_NAME / "ghost.jsonl").exists()


def test_consdb_failure_is_surfaced_without_stopping_the_night(
    manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ConsDB and Loki fail independently; losing the exposure list must
    not cost us the logs (or vice versa)."""
    monkeypatch.setattr(live, "listPods", lambda spec: ["pod-a"])
    monkeypatch.setattr(live, "fetchPodWindowInto", _podFetchStub([_t(3)]))

    def boom(*a: Any, **k: Any) -> Any:
        raise exposureTimes.ConsDbError("ConsDB HTTP 503: Service Unavailable")

    monkeypatch.setattr(live.exposureTimes, "queryExposureRecordsForDayObs", boom)
    manager.tick(now=_t(10))
    snap = manager.snapshot()
    assert "503" in (snap["consdbError"] or "")
    assert snap["exposures"] == []
    assert fetch._parseIso(snap["watermark"]) == _t(10)
    assert snap["totalLines"] == 1


# ----- diagnostics logging -------------------------------------------------


def test_a_failing_tick_is_logged_with_its_traceback(
    manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The loop survives anything, so a failure it doesn't log here reaches
    only /api/live, and the pod log says nothing."""

    def boom(now: dt.datetime | None = None) -> None:
        manager.stop()
        raise fetch.FetchError("logcli failed (rc=1): 401 Unauthorized")

    monkeypatch.setattr(manager, "tick", boom)
    with caplog.at_level(logging.ERROR, logger="ra_log_explorer.live"):
        manager._runLoop()
    assert "Live tick failed" in caplog.text
    assert "401 Unauthorized" in caplog.text
    assert "Traceback" in caplog.text
    assert "401 Unauthorized" in (manager.snapshot()["lastError"] or "")


def test_each_tick_logs_a_summary(
    manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(live, "listPods", lambda spec: ["pod-a"])
    monkeypatch.setattr(live, "fetchPodWindowInto", _podFetchStub([_t(3), _t(7)]))
    with caplog.at_level(logging.INFO, logger="ra_log_explorer.live"):
        manager.tick(now=_t(10))
    assert "Live: opened dayObs 20260711" in caplog.text
    assert "Live tick dayObs 20260711: +2 lines from 1 active pods (1 pods tonight)" in caplog.text


def test_a_consdb_outage_is_logged_once_and_its_end_noted(
    manager: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(*a: Any, **k: Any) -> Any:
        raise exposureTimes.ConsDbError("ConsDB HTTP 503: Service Unavailable")

    monkeypatch.setattr(live.exposureTimes, "queryExposureRecordsForDayObs", boom)
    with caplog.at_level(logging.INFO, logger="ra_log_explorer.live"):
        manager.tick(now=_t(10))
        manager.tick(now=_t(20))
        monkeypatch.setattr(
            live.exposureTimes, "queryExposureRecordsForDayObs", lambda dayObs, token, *, consdbUrl: []
        )
        manager.tick(now=_t(30))
    assert caplog.text.count("ConsDB query for dayObs 20260711 failed") == 1
    assert "ConsDB reachable again" in caplog.text


# ----- the previous night ---------------------------------------------------

_PREV = 20260710


def _prev(hour: int, minute: int = 0) -> dt.datetime:
    """A timestamp inside the 20260710 night, ``hour`` hours after its noon start."""
    return dayObsStartUtc(_PREV) + dt.timedelta(hours=hour, minutes=minute)


def _backfillManager(
    monkeypatch: pytest.MonkeyPatch, calls: list[Any], **kwargs: Any
) -> live.LiveNightManager:
    """A manager that keeps the previous night, over a Loki holding one pod on both nights."""
    monkeypatch.setattr(live, "listPods", lambda spec: ["pod-a"])
    monkeypatch.setattr(
        live, "fetchPodWindowInto", _podFetchStub([_prev(1), _prev(15, 30), _prev(23, 59), _t(3)], calls)
    )
    monkeypatch.setattr(live, "fetchEventsWindowInto", lambda spec, a, b, fh: (0, True, ""))
    monkeypatch.setattr(live, "countPodWindow", lambda spec, pod, a, b: 1)
    monkeypatch.setattr(
        live.exposureTimes,
        "queryExposureRecordsForDayObs",
        lambda dayObs, token, *, consdbUrl: [
            {
                "exposure_id": dayObs * 100000 + 1,
                "obs_end": "2026-07-11T01:00:00.000000",
                "instrument": "lsstcam",
            }
        ],
    )
    return live.LiveNightManager(site=_site(), username="u", workers=2, pollS=60.0, lagS=0.0, **kwargs)


def _awaitBackfill(mgr: live.LiveNightManager) -> None:
    assert mgr._backfill is not None, "no re-pull was started"
    mgr._backfill.join(30)
    assert not mgr._backfill.is_alive()


def test_a_missing_previous_night_is_re_pulled_beside_tonight(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a cache flush (a schema bump on deploy, the admin page's
    button, a new volume) last night would be gone, and it is the night
    people are still asking about. It comes back whole and finalised, an
    hour per increment so a restart resumes it, while tonight's poll goes
    on as usual."""
    calls: list[Any] = []
    mgr = _backfillManager(monkeypatch, calls, backfillPrevious=True)
    mgr.tick(now=_t(10))
    _awaitBackfill(mgr)

    prevDir = mgr._nightDir(_PREV)
    meta = json.loads((prevDir / fetch.META_NAME).read_text())
    assert meta["pod_lines"] == {"pod-a": 3}
    sidecar = fetch.readLiveSidecar(prevDir)
    assert sidecar is not None and sidecar["finalised"] is True
    assert (prevDir / fetch.PODS_DIR_NAME / "pod-a.jsonl").read_bytes() == b"".join(
        _lokiLine(t) for t in (_prev(1), _prev(15, 30), _prev(23, 59))
    )
    prevWindows = [(a, b) for _, a, b in calls if a < dayObsStartUtc(20260711)]
    assert prevWindows == [(_prev(h), _prev(h + 1)) for h in range(24)]
    # Its exposures are cached too, so the night's views resolve offline.
    assert exposureTimes.lookupCachedRecord(_PREV * 100000 + 1, siteName="summit") is not None
    # Tonight was polled as usual.
    mgr._publishSnapshot()
    snap = mgr.snapshot()
    assert snap["dayObs"] == 20260711 and fetch._parseIso(snap["watermark"]) == _t(10)
    assert snap["backfillDayObs"] is None and snap["backfillError"] is None


def test_a_finalised_previous_night_is_left_alone(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prevDir = _makeNightDir(tmpCacheRoot, dayObs=_PREV, podTimes={"pod-a": [_prev(1)]})
    sidecar = fetch.readLiveSidecar(prevDir)
    assert sidecar is not None
    sidecar["finalised"] = True
    fetch.writeLiveSidecar(prevDir, sidecar)
    mgr = _backfillManager(monkeypatch, [], backfillPrevious=True)
    mgr.tick(now=_t(10))
    assert mgr._backfill is None


def test_a_half_pulled_previous_night_is_resumed_not_swept(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restart mid re-pull leaves the night unfinalised, which also makes
    it look like an orphan. Exactly one thread may finish it: the re-pull,
    from where it stopped."""
    _makeNightDir(tmpCacheRoot, dayObs=_PREV, watermark=_prev(6), podTimes={"pod-a": [_prev(1)]})
    calls: list[Any] = []
    mgr = _backfillManager(monkeypatch, calls, backfillPrevious=True)
    mgr.tick(now=_t(10))
    assert mgr._orphanDirs == []
    _awaitBackfill(mgr)
    prevWindows = [(a, b) for _, a, b in calls if a < dayObsStartUtc(20260711)]
    assert prevWindows[0] == (_prev(6), _prev(7))
    assert json.loads((mgr._nightDir(_PREV) / fetch.META_NAME).read_text())["pod_lines"] == {"pod-a": 3}


def test_a_failed_re_pull_is_retried_on_the_next_tick(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr = _backfillManager(monkeypatch, [], backfillPrevious=True)
    tonight = fetch._fmtLogcliTime(dayObsStartUtc(20260711))

    def lokiDownForLastNight(spec: FetchSpec) -> list[str]:
        if spec.fromIso < tonight:
            raise fetch.FetchError("502 from Loki")
        return ["pod-a"]

    monkeypatch.setattr(live, "listPods", lokiDownForLastNight)
    mgr.tick(now=_t(10))
    _awaitBackfill(mgr)
    mgr._publishSnapshot()
    assert "502 from Loki" in mgr.snapshot()["backfillError"]
    assert not (mgr._nightDir(_PREV) / fetch.META_NAME).exists()

    monkeypatch.setattr(live, "listPods", lambda spec: ["pod-a"])
    mgr.tick(now=_t(20))
    _awaitBackfill(mgr)
    assert (mgr._nightDir(_PREV) / fetch.META_NAME).exists()


def test_no_re_pull_by_default_or_with_a_pinned_night(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pinned to a staged dayObs, the night before it is real data nobody
    asked for; and the capture tool and tests drive the poller directly."""
    for kwargs in ({}, {"backfillPrevious": True, "fixedDayObs": 20260711}):
        mgr = _backfillManager(monkeypatch, [], **kwargs)
        mgr.tick(now=_t(10))
        assert mgr._backfill is None, kwargs


def test_a_re_pull_running_across_noon_is_not_also_swept_as_an_orphan(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A summit night takes the re-pull about an hour, so the noon rollover
    can land in the middle of one. By then the night it is pulling is two
    nights back and looks like any other unfinalised orphan; were the
    sweep to finish it too, two threads would append to the same pod
    files. The re-pull stays its only writer."""
    import threading

    calls: list[Any] = []
    mgr = _backfillManager(monkeypatch, calls, backfillPrevious=True)
    stub = live.fetchPodWindowInto
    pulling, release = threading.Event(), threading.Event()

    def heldMidNight(
        spec: FetchSpec, pod: str, fromT: dt.datetime, toT: dt.datetime, fh: BinaryIO
    ) -> tuple[int, bool, str]:
        if fromT == _prev(6) and not pulling.is_set():
            pulling.set()
            release.wait(10)
        return stub(spec, pod, fromT, toT, fh)

    monkeypatch.setattr(live, "fetchPodWindowInto", heldMidNight)
    prevDir = mgr._nightDir(_PREV)
    try:
        mgr.tick(now=_t(10))
        assert pulling.wait(10)
        mgr.tick(now=dayObsStartUtc(20260712) + dt.timedelta(minutes=10))
        assert mgr.snapshot()["dayObs"] == 20260712
        assert mgr.snapshot()["backfillDayObs"] == _PREV
        assert not (prevDir / fetch.META_NAME).exists(), "the sweep finalised a night still being pulled"
    finally:
        release.set()
    _awaitBackfill(mgr)
    assert json.loads((prevDir / fetch.META_NAME).read_text())["pod_lines"] == {"pod-a": 3}
    assert (prevDir / fetch.PODS_DIR_NAME / "pod-a.jsonl").read_bytes() == b"".join(
        _lokiLine(t) for t in (_prev(1), _prev(15, 30), _prev(23, 59))
    )


def test_a_re_pull_that_fails_after_noon_is_retried_on_its_own_thread(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A re-pull still running at the noon rollover is kept from the orphan
    sweep. If it then failed, nobody owned its night: no longer the
    previous night, and not in the sweep's list, it stayed unfinalised
    (unlisted, unevictable, "still being pulled") until the next rollover.
    The re-pull retries it, on its own thread, once the previous night
    is on disk: the sweep finalises on the poller's, and a mostly
    unpulled night there would hold tonight's polling up for the length
    of the pull."""
    import threading

    calls: list[Any] = []
    mgr = _backfillManager(monkeypatch, calls, backfillPrevious=True)
    stub = live.fetchPodWindowInto
    pulling, release = threading.Event(), threading.Event()

    def heldMidNight(
        spec: FetchSpec, pod: str, fromT: dt.datetime, toT: dt.datetime, fh: BinaryIO
    ) -> tuple[int, bool, str]:
        if fromT == _prev(6) and not pulling.is_set():
            pulling.set()
            release.wait(10)
        return stub(spec, pod, fromT, toT, fh)

    monkeypatch.setattr(live, "fetchPodWindowInto", heldMidNight)
    finalisedOn: dict[int, str] = {}
    finalise = mgr._finaliseNight

    def recordingFinalise(night: live._Night) -> None:
        finalisedOn[night.dayObs] = threading.current_thread().name
        finalise(night)

    monkeypatch.setattr(mgr, "_finaliseNight", recordingFinalise)
    prevDir = mgr._nightDir(_PREV)
    afterNoon = dayObsStartUtc(20260712)
    lastNight = fetch._fmtLogcliTime(dayObsStartUtc(20260711))
    try:
        mgr.tick(now=_t(10))
        assert pulling.wait(10)
        mgr.tick(now=afterNoon + dt.timedelta(minutes=10))
        # Loki starts failing the night being re-pulled, after the rollover.
        monkeypatch.setattr(
            live,
            "listPods",
            lambda spec: (
                ["pod-a"] if spec.fromIso >= lastNight else _raise(fetch.FetchError("502 from Loki"))
            ),
        )
    finally:
        release.set()
    _awaitBackfill(mgr)
    failed = mgr._backfill
    assert mgr._backfillError is not None and "502 from Loki" in mgr._backfillError
    assert not (prevDir / fetch.META_NAME).exists()

    # While Loki is down the retry keeps failing, and the sweep still leaves the night alone.
    mgr.tick(now=afterNoon + dt.timedelta(minutes=20))
    _awaitBackfill(mgr)
    assert mgr._backfill is not failed and mgr._backfill is not None
    assert mgr._backfill.name == f"live-backfill-{_PREV}"
    assert mgr._orphanDirs == [] and _PREV not in finalisedOn

    monkeypatch.setattr(live, "listPods", lambda spec: ["pod-a"])
    mgr.tick(now=afterNoon + dt.timedelta(minutes=30))
    _awaitBackfill(mgr)
    assert finalisedOn[_PREV] == f"live-backfill-{_PREV}"
    assert json.loads((prevDir / fetch.META_NAME).read_text())["pod_lines"] == {"pod-a": 3}
    assert (prevDir / fetch.PODS_DIR_NAME / "pod-a.jsonl").read_bytes() == b"".join(
        _lokiLine(t) for t in (_prev(1), _prev(15, 30), _prev(23, 59))
    )
    assert mgr._backfillError is None and mgr._backfillRetries == []
    # Nothing left to retry: the next poll starts no re-pull at all.
    done = mgr._backfill
    mgr.tick(now=afterNoon + dt.timedelta(minutes=40))
    assert mgr._backfill is done


def test_a_failed_re_pull_is_not_swept_as_an_orphan_at_the_next_rollover(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A night whose re-pull failed is unfinalised with nothing running on
    it, which is what an orphan looks like once noon has passed. It stays
    the re-pull's to retry; the sweep and the retry never both have it."""
    import threading

    mgr = _backfillManager(monkeypatch, [], backfillPrevious=True)
    lastNight = fetch._fmtLogcliTime(dayObsStartUtc(20260711))
    monkeypatch.setattr(
        live,
        "listPods",
        lambda spec: ["pod-a"] if spec.fromIso >= lastNight else _raise(fetch.FetchError("502 from Loki")),
    )
    finalisedOn: dict[int, str] = {}
    finalise = mgr._finaliseNight

    def recordingFinalise(night: live._Night) -> None:
        finalisedOn[night.dayObs] = threading.current_thread().name
        finalise(night)

    monkeypatch.setattr(mgr, "_finaliseNight", recordingFinalise)
    mgr.tick(now=_t(10))
    _awaitBackfill(mgr)
    assert mgr._backfillError is not None

    monkeypatch.setattr(live, "listPods", lambda spec: ["pod-a"])
    afterNoon = dayObsStartUtc(20260712) + dt.timedelta(minutes=10)
    assert mgr._findOrphanNights(20260712, afterNoon) == []
    mgr.tick(now=afterNoon)
    _awaitBackfill(mgr)
    assert finalisedOn[_PREV] == f"live-backfill-{_PREV}"
    assert fetch.readLiveSidecar(mgr._nightDir(_PREV))["finalised"] is True  # type: ignore[index]


def _finalisingThreads(mgr: live.LiveNightManager, monkeypatch: pytest.MonkeyPatch) -> dict[int, str]:
    """Record, per dayObs, the thread that finalises it."""
    import threading

    finalisedOn: dict[int, str] = {}
    finalise = mgr._finaliseNight

    def recordingFinalise(night: live._Night) -> None:
        finalisedOn[night.dayObs] = threading.current_thread().name
        finalise(night)

    monkeypatch.setattr(mgr, "_finaliseNight", recordingFinalise)
    return finalisedOn


def _lokiDownBefore(monkeypatch: pytest.MonkeyPatch, dayObs: int | None) -> None:
    """Fail every pod listing for a window starting before ``dayObs`` (none, if ``None``)."""
    cutoff = fetch._fmtLogcliTime(dayObsStartUtc(dayObs)) if dayObs is not None else ""
    monkeypatch.setattr(
        live,
        "listPods",
        lambda spec: ["pod-a"] if spec.fromIso >= cutoff else _raise(fetch.FetchError("502 from Loki")),
    )


def test_a_night_that_always_fails_does_not_hold_up_the_previous_night(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed re-pull is retried, but after the previous night, never
    ahead of it: a night Loki fails on every attempt would otherwise keep
    every later last night off the disk until a restart."""
    import shutil

    mgr = _backfillManager(monkeypatch, [], backfillPrevious=True)
    finalisedOn = _finalisingThreads(mgr, monkeypatch)
    _lokiDownBefore(monkeypatch, 20260711)  # 20260710 can never be pulled
    mgr.tick(now=_t(10))
    _awaitBackfill(mgr)
    afterNoon = dayObsStartUtc(20260712)
    mgr.tick(now=afterNoon + dt.timedelta(minutes=10))
    _awaitBackfill(mgr)
    assert mgr._backfillRetries == [_PREV]

    # Last night goes missing (its row deleted on the admin page).
    shutil.rmtree(mgr._nightDir(20260711))
    del finalisedOn[20260711]
    mgr.tick(now=afterNoon + dt.timedelta(minutes=20))
    _awaitBackfill(mgr)
    assert finalisedOn[20260711] == "live-backfill-20260711"
    assert fetch.readLiveSidecar(mgr._nightDir(20260711))["finalised"] is True  # type: ignore[index]
    # The failing night is still tried, and still the re-pull's alone.
    mgr.tick(now=afterNoon + dt.timedelta(minutes=30))
    _awaitBackfill(mgr)
    assert mgr._backfill is not None and mgr._backfill.name == f"live-backfill-{_PREV}"
    assert mgr._backfillRetries == [_PREV]
    assert mgr._findOrphanNights(20260712, afterNoon + dt.timedelta(minutes=30)) == []


def test_two_failed_re_pulls_are_both_kept_for_the_re_pull_thread(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The previous night's re-pull can fail while an older night is still
    waiting for its retry. Remembering only the latest failure dropped the
    older night to the orphan sweep, which finalises on the poller's
    thread. Every failed night stays queued until it is on disk."""
    import shutil

    mgr = _backfillManager(monkeypatch, [], backfillPrevious=True)
    finalisedOn = _finalisingThreads(mgr, monkeypatch)
    afterNoon = dayObsStartUtc(20260712)
    orphansSeen: list[Path] = []

    def tick(minutes: int) -> None:
        now = afterNoon + dt.timedelta(minutes=minutes)
        mgr.tick(now=now)
        _awaitBackfill(mgr)
        orphansSeen.extend(mgr._findOrphanNights(20260712, now))

    _lokiDownBefore(monkeypatch, 20260711)
    mgr.tick(now=_t(10))
    _awaitBackfill(mgr)
    tick(10)  # the rollover; 20260710 has failed twice by now
    shutil.rmtree(mgr._nightDir(20260711))
    del finalisedOn[20260711]
    _lokiDownBefore(monkeypatch, 20260712)  # now last night can't be pulled either
    tick(20)
    assert mgr._backfillRetries == [_PREV, 20260711]
    tick(30)
    assert mgr._backfillRetries == [_PREV, 20260711]

    _lokiDownBefore(monkeypatch, None)
    tick(40)
    tick(50)
    assert finalisedOn == {20260711: "live-backfill-20260711", _PREV: f"live-backfill-{_PREV}"}
    assert mgr._backfillRetries == [] and mgr._backfillError is None
    assert orphansSeen == []
    done = mgr._backfill
    mgr.tick(now=afterNoon + dt.timedelta(minutes=60))
    assert mgr._backfill is done


def _raise(e: Exception) -> Any:
    raise e


def test_a_re_pull_with_consdb_down_still_finalises_the_night(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The night's ConsDB records only spare its views a lookup later; the
    logs are the night. ConsDB being down costs the records, with a
    warning, and never the finalised night, nor a re-pull of all of it."""
    mgr = _backfillManager(monkeypatch, [], backfillPrevious=True)

    def consdbDown(dayObs: int, token: str, *, consdbUrl: str) -> list:
        raise exposureTimes.ConsDbError("ConsDB HTTP 503: Service Unavailable")

    monkeypatch.setattr(live.exposureTimes, "queryExposureRecordsForDayObs", consdbDown)
    with caplog.at_level(logging.WARNING, logger="ra_log_explorer.live"):
        mgr.tick(now=_t(10))
        _awaitBackfill(mgr)
    assert (mgr._nightDir(_PREV) / fetch.META_NAME).exists()
    mgr._publishSnapshot()
    assert mgr.snapshot()["backfillError"] is None
    assert f"ConsDB records for dayObs {_PREV} not cached" in caplog.text
    assert exposureTimes.lookupCachedRecord(_PREV * 100000 + 1, siteName="summit") is None
    # Finalised, so the next poll leaves it alone.
    pulled = mgr._backfill
    mgr.tick(now=_t(20))
    assert mgr._backfill is pulled


def _plantFetchedNight(dayObs: int, podTimes: dict[str, list[dt.datetime]]) -> Path:
    """What POST /api/fetch-night (sfm) leaves at the night's path: a
    completed ordinary window with pods, their events, and no sidecar."""
    fromIso = fetch._fmtLogcliTime(dayObsStartUtc(dayObs))
    toIso = fetch._fmtLogcliTime(dayObsEndUtc(dayObs))
    nightDir = windowCachePath("yagan", "rapid-analysis", fromIso, toIso)
    (nightDir / fetch.PODS_DIR_NAME).mkdir(parents=True)
    (nightDir / fetch.PODS_EVENTS_DIR_NAME).mkdir()
    for pod, times in podTimes.items():
        _writeLines(nightDir / fetch.PODS_DIR_NAME / f"{pod}.jsonl", times)
        (nightDir / fetch.PODS_EVENTS_DIR_NAME / f"{pod}.jsonl").write_bytes(_eventLine(times[0], pod))
    meta = {
        "spec": {
            "lokiAddr": "x",
            "username": "u",
            "cluster": "yagan",
            "namespace": "rapid-analysis",
            "fromIso": fromIso,
            "toIso": toIso,
            "workers": 8,
            "podRegex": None,
        },
        "fetchSchemaVersion": fetch.CACHE_SCHEMA_VERSION,
        "fetched_at": dt.datetime.now(UTC).isoformat(),
        "pod_count": len(podTimes),
        "pod_lines": {pod: len(times) for pod, times in podTimes.items()},
        "pod_event_lines": {pod: 1 for pod in podTimes},
        "errors": {},
        "incomplete_pods": {},
        "fetchComplete": True,
        "cacheReuse": "none",
    }
    (nightDir / fetch.META_NAME).write_text(json.dumps(meta))
    return nightDir


def test_a_previous_night_already_fetched_whole_is_adopted_not_re_pulled(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Last night fetched from the form (after deleting its row on the
    admin page, say) is already what the re-pull would produce. The
    re-pull used to open the dir as a fresh night, which destroyed the
    window and pulled it again. It is adopted instead: a finalised
    sidecar built from the files, so it slices like any night, and not
    one Loki call for it."""
    nightDir = _plantFetchedNight(_PREV, {"pod-a": [_prev(1), _prev(15, 30), _prev(23, 59)]})
    podFile = nightDir / fetch.PODS_DIR_NAME / "pod-a.jsonl"
    before = podFile.read_bytes()
    metaBefore = (nightDir / fetch.META_NAME).read_text()
    calls: list[Any] = []
    mgr = _backfillManager(monkeypatch, calls, backfillPrevious=True)
    mgr.tick(now=_t(10))
    _awaitBackfill(mgr)

    assert podFile.read_bytes() == before
    assert (nightDir / fetch.META_NAME).read_text() == metaBefore
    assert not [c for c in calls if c[1] < dayObsStartUtc(20260711)], "the adopted night was fetched anyway"
    sidecar = fetch.readLiveSidecar(nightDir)
    assert sidecar is not None and sidecar["finalised"] is True
    assert sidecar["pods"]["pod-a"]["bytes"] == len(before)
    assert sidecar["pods"]["pod-a"]["lines"] == 3
    assert (
        sidecar["pods"]["pod-a"]["eventBytes"]
        == (nightDir / fetch.PODS_EVENTS_DIR_NAME / "pod-a.jsonl").stat().st_size
    )
    assert exposureTimes.lookupCachedRecord(_PREV * 100000 + 1, siteName="summit") is not None
    # An exposure window inside it is now sliced rather than fetched.
    monkeypatch.setattr(fetch, "_run_logcli", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no net")))
    sliceDir, meta = fetch.fetchAll(_sliceSpec(_prev(15), _prev(16)))
    assert meta["cacheReuse"] == "night-slice"
    assert (sliceDir / fetch.PODS_DIR_NAME / "pod-a.jsonl").read_bytes() == _lokiLine(_prev(15, 30))
    assert (sliceDir / fetch.PODS_EVENTS_DIR_NAME / "pod-a.jsonl").exists() is False  # event at 13:00
    # Adopted is finalised: the next poll leaves it alone.
    adopted = mgr._backfill
    mgr.tick(now=_t(20))
    assert mgr._backfill is adopted


def test_the_re_pull_never_opens_a_night_dir_a_fetch_is_writing(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fetch of last night's own window from the form writes into the
    very dir the re-pull opens. Opening it then rmtree'd pods/ under the
    fetch, and both wrote the same files afterwards: the night held the
    fetch's lines and the re-pull's hours, the sidecar vouched for the
    fetch's prefix as hour one. The re-pull takes the window's write
    lock without waiting and leaves a dir someone holds until the next
    poll, by when the fetch has finished and its window is adopted."""
    spec = _backfillManager(monkeypatch, [], backfillPrevious=True)._nightSpec(_PREV)
    nightDir = windowCachePath(spec.cluster, spec.namespace, spec.fromIso, spec.toIso)
    (nightDir / fetch.PODS_DIR_NAME).mkdir(parents=True)
    (nightDir / fetch.PARTIAL_FLAG).write_text("")
    podFile = nightDir / fetch.PODS_DIR_NAME / "pod-a.jsonl"
    _writeLines(podFile, [_prev(1)])
    calls: list[Any] = []
    mgr = _backfillManager(monkeypatch, calls, backfillPrevious=True)

    def untouched() -> None:
        assert (nightDir / fetch.PARTIAL_FLAG).exists()
        assert podFile.read_bytes() == _lokiLine(_prev(1))
        assert fetch.readLiveSidecar(nightDir) is None
        assert not [c for c in calls if c[1] < dayObsStartUtc(20260711)]
        assert mgr._backfillError is None

    # The fetch holds the window's lock, mid-write.
    lock = fetch.windowWriteLock(nightDir)
    assert lock.acquire(blocking=False)
    try:
        mgr.tick(now=_t(10))
        _awaitBackfill(mgr)
        untouched()
    finally:
        lock.release()
    # The fetch finished: the window is whole, and the next poll adopts it.
    (nightDir / fetch.PARTIAL_FLAG).unlink()
    (nightDir / fetch.PODS_EVENTS_DIR_NAME).mkdir()
    meta = json.loads((_plantFetchedNight(20260101, {"x": [_prev(1)]}) / fetch.META_NAME).read_text())
    meta["spec"].update(fromIso=spec.fromIso, toIso=spec.toIso)
    meta["pod_lines"], meta["pod_event_lines"] = {"pod-a": 1}, {}
    (nightDir / fetch.META_NAME).write_text(json.dumps(meta))
    mgr.tick(now=_t(30))
    _awaitBackfill(mgr)
    sidecar = fetch.readLiveSidecar(nightDir)
    assert sidecar is not None and sidecar["finalised"] is True
    assert sidecar["pods"] == {
        "pod-a": {
            "watermarkIso": spec.toIso,
            "bytes": len(_lokiLine(_prev(1))),
            "lines": 1,
            "eventBytes": 0,
            "eventLines": 0,
        }
    }
    assert podFile.read_bytes() == _lokiLine(_prev(1))


@pytest.mark.parametrize("staleMeta", [False, True])
def test_a_dead_fetchs_dir_is_re_pulled_over_and_never_adopted(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch, staleMeta: bool
) -> None:
    """A fetch that died (Loki failed it, the pod restarted) leaves its
    ``.partial`` behind. Every writer of one holds the window's lock, so
    found with the lock free it belongs to nobody, and only another fetch
    of that exact window would ever clear it: deferring to it kept last
    night off the disk for good. The re-pull opens the dir afresh
    instead. It never adopts it, even over a ``_meta.json`` an earlier,
    completed fetch of the window left there: the files beside it are
    the dead fetch's."""
    nightDir = _plantFetchedNight(_PREV, {"pod-a": [_prev(2)], "pod-dead": [_prev(3)]})
    if not staleMeta:
        (nightDir / fetch.META_NAME).unlink()
    (nightDir / fetch.PARTIAL_FLAG).write_text("")
    calls: list[Any] = []
    mgr = _backfillManager(monkeypatch, calls, backfillPrevious=True)
    mgr.tick(now=_t(10))
    _awaitBackfill(mgr)

    assert mgr._backfillError is None
    assert not (nightDir / fetch.PARTIAL_FLAG).exists()
    sidecar = fetch.readLiveSidecar(nightDir)
    assert sidecar is not None and sidecar["finalised"] is True
    prevWindows = [(a, b) for _, a, b in calls if a < dayObsStartUtc(20260711)]
    assert prevWindows == [(_prev(h), _prev(h + 1)) for h in range(24)]
    # Only what the re-pull fetched: nothing of the dead fetch's survives.
    assert [f.name for f in (nightDir / fetch.PODS_DIR_NAME).iterdir()] == ["pod-a.jsonl"]
    assert (nightDir / fetch.PODS_DIR_NAME / "pod-a.jsonl").read_bytes() == b"".join(
        _lokiLine(t) for t in (_prev(1), _prev(15, 30), _prev(23, 59))
    )
    assert list((nightDir / fetch.PODS_EVENTS_DIR_NAME).iterdir()) == []
    assert json.loads((nightDir / fetch.META_NAME).read_text())["pod_lines"] == {"pod-a": 3}


# ----- what eviction must leave alone ----------------------------------------


def _nightPath(dayObs: int) -> Path:
    return windowCachePath(
        "yagan",
        "rapid-analysis",
        fetch._fmtLogcliTime(dayObsStartUtc(dayObs)),
        fetch._fmtLogcliTime(dayObsEndUtc(dayObs)),
    )


def test_pinnedDirs_names_tonight_and_every_night_the_poller_keeps(tmpCacheRoot: Path) -> None:
    keeper = live.LiveNightManager(
        site=_site(), username="u", workers=2, pollS=60.0, lagS=0.0, backfillPrevious=True
    )
    assert keeper.pinnedDirs(_t(10)) == [_nightPath(20260710), _nightPath(20260711)]
    # An older night whose re-pull is running, or failed and waits its turn.
    keeper._backfillDayObs = 20260708
    keeper._backfillRetries = [20260705]
    assert keeper.pinnedDirs(_t(10)) == [_nightPath(d) for d in (20260705, 20260708, 20260710, 20260711)]
    # Pinned to a staged night, there is no previous night to keep.
    staged = live.LiveNightManager(
        site=_site(),
        username="u",
        workers=2,
        pollS=60.0,
        lagS=0.0,
        fixedDayObs=20260601,
        backfillPrevious=True,
    )
    assert staged.pinnedDirs(_t(10)) == [_nightPath(20260601)]


def test_a_sweep_leaves_last_night_but_not_the_night_before(
    siteCatalog: FakeSiteCatalog, tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finalised, last night is an ordinary window with a ``_meta.json``,
    and as often as not the least recently viewed one. Evicted, the poller
    would start pulling it from Loki again on its next tick, and a sweep
    under the same pressure would evict it again. The night before it
    is nobody's to keep."""
    nights = {}
    for dayObs in (20260709, 20260710):
        nightDir = _makeNightDir(tmpCacheRoot, dayObs=dayObs, podTimes={"pod-a": [dayObsStartUtc(dayObs)]})
        (nightDir / fetch.META_NAME).write_text(
            json.dumps({"fetchSchemaVersion": fetch.CACHE_SCHEMA_VERSION})
        )
        fetch.markCacheViewed(nightDir, when=dt.datetime(2020, 1, 1, tzinfo=UTC))
        nights[dayObs] = nightDir
    monkeypatch.setattr(server, "MAX_CACHE_BYTES", 0)
    ctx = server.ServerContext(jobs=JobManager(), sites=siteCatalog.catalog, siteName=siteCatalog.defaultName)
    keeper = live.LiveNightManager(
        site=_site(), username="u", workers=2, pollS=60.0, lagS=0.0, backfillPrevious=True
    )
    monkeypatch.setattr(keeper, "pinnedDirs", functools.partial(keeper.pinnedDirs, _t(10)))
    ctx.live = keeper
    server.sweepCache(ctx)
    assert nights[20260710].exists()
    assert not nights[20260709].exists()


def test_a_slice_of_a_night_deleted_under_it_fails_rather_than_coming_up_short(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Eviction can take an old night while an exposure is being sliced out
    of it, and the slicer works from the sidecar it already read, which
    still lists every pod. Skipping the pods whose files had gone would
    write the slice as complete with pods missing, and every later
    request would take it as an exact hit. Failing falls back to a fetch."""
    nightDir = _makeNightDir(tmpCacheRoot, watermark=_t(30), podTimes={"pod-a": [_t(7)], "pod-b": [_t(8)]})
    (nightDir / fetch.PODS_DIR_NAME / "pod-b.jsonl").unlink()
    spec = _sliceSpec(_t(5), _t(10))
    with pytest.raises(fetch.FetchError, match="deleted mid-slice"):
        fetch.materializeNightSlice(nightDir, spec)
    sliceDir = windowCachePath(spec.cluster, spec.namespace, spec.fromIso, spec.toIso)
    assert (sliceDir / fetch.PARTIAL_FLAG).exists()
    assert not (sliceDir / fetch.META_NAME).exists()

    calls: list[str] = []

    def fakeRunLogcli(_spec: FetchSpec, extraArgs: list[str], **_kw: Any) -> bytes:
        calls.append(extraArgs[0])
        return b""

    monkeypatch.setattr(fetch, "_run_logcli", fakeRunLogcli)
    _, meta = fetch.fetchAll(spec)
    assert meta["cacheReuse"] == "none"
    assert calls


def test_a_slice_is_stamped_as_viewed_when_handed_back(tmpCacheRoot: Path) -> None:
    """Unstamped, the slice would count as never used, the first thing a
    concurrent eviction pass takes, before its job has claimed it."""
    _makeNightDir(tmpCacheRoot, watermark=_t(30), podTimes={"pod-a": [_t(7)]})
    sliceDir, meta = fetch.fetchAll(_sliceSpec(_t(5), _t(10)))
    assert meta["cacheReuse"] == "night-slice"
    assert fetch.getCacheLastViewed(sliceDir) is not None


def test_an_orphan_is_finalised_under_its_window_lock(
    manager: live.LiveNightManager, tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No pin covers an orphan, and between finalisation writing
    ``_meta.json`` and the finalised sidecar it is an eviction candidate.
    Evicted then, the sidecar written next would land in a gutted dir and
    vouch for files that are gone. Holding the lock makes eviction pass
    it over."""
    dayObs = 20260705
    nightDir = _makeNightDir(
        tmpCacheRoot,
        dayObs=dayObs,
        watermark=dayObsStartUtc(dayObs) + dt.timedelta(hours=1),
        podTimes={"pod-a": [dayObsStartUtc(dayObs)]},
    )
    manager._orphanDirs = [nightDir]
    heldElsewhere: list[bool] = []

    def finalise(night: Any) -> None:
        free: list[bool] = []

        def probe() -> None:
            lock = fetch.windowWriteLock(nightDir)
            got = lock.acquire(blocking=False)
            if got:
                lock.release()
            free.append(got)

        prober = threading.Thread(target=probe)
        prober.start()
        prober.join(10)
        heldElsewhere.append(not free[0])

    monkeypatch.setattr(manager, "_finaliseNight", finalise)
    manager._finaliseOneOrphan()
    assert heldElsewhere == [True]
