"""Tests for `ra_log_explorer.server`."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest

from ra_log_explorer import config, exposureTimes
from ra_log_explorer import fetch as fetchModule
from ra_log_explorer import night, parse, server, sites
from ra_log_explorer.jobs import FetchJob, JobManager
from ra_log_explorer.server import ServerContext, ServerState

from .conftest import FakeSiteCatalog


def _ctxWithSites(siteCatalog: FakeSiteCatalog) -> server.ServerContext:
    """Build a ServerContext seeded with the test catalog. Match what
    `cli.cmdRun` does at startup so the unit-level tests of the request
    builders exercise the same plumbing.
    """
    return server.ServerContext(
        jobs=JobManager(),
        sites=siteCatalog.catalog,
        siteName=siteCatalog.defaultName,
    )


# ----- task palette -------------------------------------------------------


def test_assignTaskColors_pinned_isr_and_calibrate() -> None:
    mapping = server._assignTaskColors(["isr", "calibrateImage"])
    assert mapping["isr"] == server._TASK_COLOR_PINNED["isr"]
    assert mapping["calibrateImage"] == server._TASK_COLOR_PINNED["calibrateImage"]


def test_assignTaskColors_is_collision_free_up_to_palette_size() -> None:
    # The palette currently has 24 entries; sorted-index assignment must
    # not produce duplicate colours up to that count.
    n = len(server._TASK_PALETTE)
    tasks = [f"task{i:02d}" for i in range(n)]
    mapping = server._assignTaskColors(tasks)
    assert len(set(mapping.values())) == n


def test_assignTaskColors_is_collision_free_for_real_pipeline_tasks() -> None:
    # The full LSSTCam SFM + AOS pipeline graph today emits ~16 distinct
    # task labels. They must all get distinct colours.
    real = [
        "isr",
        "calibrateImage",
        "consolidateVisitSummary",
        "generateDonutDirectDetectTask",
        "cutOutDonutsCwfsPairTask",
        "reassignCwfsCutoutsPairTask",
        "calcZernikesTask",
        "aggregateZernikeTablesTask",
        "aggregateDonutStampsTask",
        "aggregateDonutTablesCwfsTask",
        "aggregateAOSVisitTableCwfsTask",
        "plotAOSTask",
        "plotDonutCwfsTask",
        "plotDonutFitsTask",
        "plotPairingTask",
        "plotPsfZernTask",
    ]
    mapping = server._assignTaskColors(real)
    assert len(mapping) == len(real)
    assert len(set(mapping.values())) == len(real)


def test_assignTaskColors_cycles_beyond_palette() -> None:
    # When tasks exceed palette size we accept collisions (a documented limit).
    # Verify that nothing crashes and that pinned tasks still get their
    # designated colours.
    n = len(server._TASK_PALETTE) + 4
    tasks = [f"task{i:02d}" for i in range(n)] + ["isr"]
    mapping = server._assignTaskColors(tasks)
    assert mapping["isr"] == server._TASK_COLOR_PINNED["isr"]
    assert len(mapping) == len(set(tasks))


def test_assignTaskColors_is_stable_under_input_reorder() -> None:
    # Sort-by-name means the output is invariant to input order.
    a = server._assignTaskColors(["b", "a", "c"])
    b = server._assignTaskColors(["c", "a", "b"])
    assert a == b


# ----- _toJsonable --------------------------------------------------------


def test_toJsonable_datetime_becomes_isoformat() -> None:
    t = dt.datetime(2026, 5, 20, 8, 45, 39, tzinfo=dt.timezone.utc)
    assert server._toJsonable(t) == t.isoformat()


def test_toJsonable_set_becomes_sorted_list() -> None:
    assert server._toJsonable({"b", "a", "c"}) == ["a", "b", "c"]


def test_toJsonable_dataclass_recurses() -> None:
    @dataclass
    class Inner:
        x: int

    @dataclass
    class Outer:
        a: int
        b: Inner

    out = server._toJsonable(Outer(a=1, b=Inner(x=2)))
    assert out == {"a": 1, "b": {"x": 2}}


def test_toJsonable_passes_primitives_through() -> None:
    assert server._toJsonable(42) == 42
    assert server._toJsonable("hi") == "hi"
    assert server._toJsonable(None) is None
    assert server._toJsonable([1, 2, 3]) == [1, 2, 3]
    assert server._toJsonable({"a": 1, "b": 2}) == {"a": 1, "b": 2}


def test_toJsonable_handles_nested_containers() -> None:
    payload = {"list": [{"set": {"a", "b"}}, dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)]}
    out = server._toJsonable(payload)
    assert out == {"list": [{"set": ["a", "b"]}, "2026-01-01T00:00:00+00:00"]}


# ----- _summaryToDict relevance window ------------------------------------


def _stubSummary(events: list[parse.Event], pod: str = "p", nLines: int = 0) -> parse.PodSummary:
    return parse.PodSummary(
        pod=pod,
        group="other",
        instrument=None,
        ordinal=None,
        nLines=nLines or len(events),
        nWarn=0,
        nError=0,
        nTraceback=0,
        firstTs=None,
        lastTs=None,
        expIdsSeen=set(),
        events=events,
    )


def _ev(t: dt.datetime, kind: str, expId: int | None = None, level: str = "info") -> parse.Event:
    return parse.Event(pod="p", t=t, kind=kind, level=level, expId=expId, raw="x")


def test_summaryToDict_includes_only_target_expId() -> None:
    tZero = dt.datetime(2026, 5, 20, 8, 45, 39, tzinfo=dt.timezone.utc)
    events = [
        _ev(tZero, "WORKER_PICKUP", expId=2026051900722),
        _ev(tZero, "WORKER_PICKUP", expId=2026051900721),  # different exposure
    ]
    out = server._summaryToDict(_stubSummary(events), tZero, 2026051900722)
    kinds = [e["kind"] for e in out["events"]]
    assert kinds == ["WORKER_PICKUP"]
    assert out["events"][0]["expId"] == 2026051900722


def test_summaryToDict_keeps_untagged_warn_only_in_work_window() -> None:
    tZero = dt.datetime(2026, 5, 20, 8, 45, 39, tzinfo=dt.timezone.utc)
    # Two relevant events bracketing the work window.
    relevantStart = tZero
    relevantEnd = tZero + dt.timedelta(seconds=10)
    events = [
        # Untagged WARN, well before the work window: should be filtered out.
        _ev(tZero - dt.timedelta(seconds=60), "WARN", level="warn"),
        # The two relevant events.
        _ev(relevantStart, "WORKER_PICKUP", expId=2026051900722),
        _ev(relevantStart + dt.timedelta(seconds=1), "WARN", level="warn"),  # in-window WARN -> kept
        _ev(relevantEnd, "WORKER_BINNED_PRELIMINARY_VISIT_IMAGE", expId=2026051900722),
        # Untagged WARN, well after: filtered out.
        _ev(relevantEnd + dt.timedelta(seconds=60), "WARN", level="warn"),
    ]
    out = server._summaryToDict(_stubSummary(events), tZero, 2026051900722)
    kinds = [e["kind"] for e in out["events"]]
    # 2 targeted + 1 in-window untagged warn = 3
    assert kinds == ["WORKER_PICKUP", "WARN", "WORKER_BINNED_PRELIMINARY_VISIT_IMAGE"]


def test_summaryToDict_keeps_a_pod_death_after_the_last_work_line() -> None:
    """Lifecycle markers are windowed on the broad exposure window, not
    the tight per-dataId one: a pod usually dies a few seconds AFTER its
    last work line — which is precisely when 'the pod died here' needs
    to stay visible. Narrowing them to the work window would silently
    drop the one marker that explains a truncated lane."""
    tZero = dt.datetime(2026, 5, 20, 8, 45, 39, tzinfo=dt.timezone.utc)
    expId = 2026051900722
    events = [
        _ev(tZero + dt.timedelta(seconds=5), "WORKER_PICKUP", expId=expId),
        _ev(tZero + dt.timedelta(seconds=10), "QUANTUM_DONE", expId=expId),
        # The death lands two minutes after the last work line — far
        # outside the [first-3s, last+3s] work window, well inside the
        # broad exposure window.
        _ev(tZero + dt.timedelta(seconds=120), "POD_RESTARTED", level="warn"),
        # And one outside even the broad window (the next exposure's
        # trouble) — that one stays off this lane.
        _ev(tZero + dt.timedelta(seconds=400), "POD_KILLED", level="warn"),
    ]
    out = server._summaryToDict(_stubSummary(events), tZero, expId)
    kinds = [e["kind"] for e in out["events"]]
    assert "POD_RESTARTED" in kinds
    assert "POD_KILLED" not in kinds


def test_summaryToDict_anchors_untagged_window_on_tZero_when_no_targeted_events() -> None:
    # A pod with no explicitly-tagged events for this dataId still surfaces
    # its untagged warnings, but scoped to a t₀-anchored window rather than
    # the whole (possibly very wide) fetch. This matters for range mode and
    # superset-reuse exposure views, where "keep all untagged" would pull
    # the entire span's warnings into a single dataId's timeline. The
    # fallback window is (t₀ - DEFAULT_WINDOW_BEFORE_S, t₀ +
    # DEFAULT_WINDOW_AFTER_S) = (t₀ - 5 s, t₀ + 300 s).
    tZero = dt.datetime(2026, 5, 20, 8, 45, 39, tzinfo=dt.timezone.utc)
    events = [
        _ev(tZero - dt.timedelta(seconds=60), "WARN", level="warn"),  # before window -> dropped
        _ev(tZero + dt.timedelta(seconds=60), "WARN", level="warn"),  # inside window -> kept
        _ev(tZero + dt.timedelta(seconds=3600), "WARN", level="warn"),  # far after -> dropped
    ]
    out = server._summaryToDict(_stubSummary(events), tZero, 2026051900722)
    assert len(out["events"]) == 1


# ----- _buildSummaryPayload reference points ------------------------------


def test_buildSummaryPayload_derives_head_define_visit_reference(headNodeJsonl: Path) -> None:
    headSummary = parse.summarizePod(headNodeJsonl)
    # The fixture's pod name slug doesn't classify as 'head' on its own, so
    # we manually re-group for the reference-point derivation to fire.
    headSummary.group = "head"
    headSummary.expIdsSeen.add(2026051900722)
    state = server.ServerState(
        cacheDir=headNodeJsonl.parent,
        cacheBytes=0,
        meta={},
        summaries=[headSummary],
        expId=2026051900722,
        tZero=dt.datetime(2026, 5, 20, 8, 45, 39, 267000, tzinfo=dt.timezone.utc),
        referencePoints=[
            {"label": "shutter close", "t": "", "offsetS": 0.0, "source": "shutter close"},
        ],
    )
    payload = server._buildSummaryPayload(state)
    refLabels = [r["label"] for r in payload["referencePoints"]]
    assert "shutter close" in refLabels
    assert "head node first defined visit" in refLabels


def test_buildSummaryPayload_taskColors_collision_free_over_fixtures(
    sfmWorkerJsonl: Path, aosWorkerJsonl: Path
) -> None:
    sfm = parse.summarizePod(sfmWorkerJsonl)
    sfm.expIdsSeen.add(2026051900722)
    aos = parse.summarizePod(aosWorkerJsonl)
    aos.expIdsSeen.add(2026051900722)
    state = server.ServerState(
        cacheDir=sfmWorkerJsonl.parent,
        cacheBytes=0,
        meta={},
        summaries=[sfm, aos],
        expId=2026051900722,
        tZero=dt.datetime(2026, 5, 20, 8, 45, 39, 267000, tzinfo=dt.timezone.utc),
    )
    payload = server._buildSummaryPayload(state)
    tc = payload["taskColors"]
    # Every distinct task in the fixtures must have a unique hex colour.
    assert len(tc) > 0
    assert len(set(tc.values())) == len(tc)


def test_summaryToDict_emits_per_pod_stats() -> None:
    """The per-pod payload includes start / duration / QG-build / wait
    stats that the UI's hover-tooltip consumes.
    """
    tZero = dt.datetime(2026, 5, 20, 8, 45, 39, tzinfo=dt.timezone.utc)
    firstT = tZero + dt.timedelta(seconds=40)
    lastT = tZero + dt.timedelta(seconds=72)
    qgBuiltEv = parse.Event(
        pod="p",
        t=firstT + dt.timedelta(seconds=2),
        kind="WORKER_QG_BUILT",
        level="info",
        expId=2026051900722,
        durationS=1.4,
    )
    finishEv = parse.Event(
        pod="p",
        t=lastT,
        kind="QUANTUM_DONE",
        level="info",
        expId=2026051900722,
        durationS=2.0,
    )
    summary = parse.PodSummary(
        pod="s-lsstcam-run-sfm-runner-workerset-5",
        group="sfm",
        instrument="LSSTCam",
        ordinal=5,
        nLines=100,
        nWarn=0,
        nError=0,
        nTraceback=0,
        firstTs=firstT - dt.timedelta(seconds=5),
        lastTs=lastT + dt.timedelta(seconds=10),
        expIdsSeen={2026051900722},
        events=[qgBuiltEv, finishEv],
        expIdFirstLast={2026051900722: (firstT, lastT)},
        expIdWaitSeconds={2026051900722: 0.36},
    )
    out = server._summaryToDict(summary, tZero, 2026051900722)
    assert out["firstRelevantOffsetS"] == pytest.approx(40.0)
    assert out["lastRelevantOffsetS"] == pytest.approx(72.0)
    assert out["relevantDurationS"] == pytest.approx(32.0)
    assert out["qgBuildSeconds"] == pytest.approx(1.4)
    assert out["waitSeconds"] == pytest.approx(0.36)
    # Clean SFM run: a finish event is present, so not flagged. The
    # 'looksTruncatedStart' field is intentionally absent — processing
    # cannot start before shutter close, which is inside the fetch
    # window by construction.
    assert "looksTruncatedStart" not in out
    assert out["looksTruncatedEnd"] is False


def test_summaryToDict_flags_truncated_end_when_worker_has_no_finish_event() -> None:
    """For sfm/aos/step1b/step1b-aos/backlog workers, absence of any
    canonical finish event (QUANTUM_DONE / WORKER_REPORT_* /
    WORKER_BINNED_*) for this expId means we likely cut off before the
    pod finished. A clean run with a finish event must NOT be flagged.
    """
    tZero = dt.datetime(2026, 5, 20, 8, 45, 39, tzinfo=dt.timezone.utc)
    firstT = tZero + dt.timedelta(seconds=40)
    lastT = tZero + dt.timedelta(seconds=72)
    summaryNoFinish = parse.PodSummary(
        pod="s-lsstcam-run-sfm-runner-workerset-9",
        group="sfm",
        instrument="LSSTCam",
        ordinal=9,
        nLines=10,
        nWarn=0,
        nError=0,
        nTraceback=0,
        firstTs=firstT,
        lastTs=lastT,
        expIdsSeen={2026051900722},
        events=[],
        expIdFirstLast={2026051900722: (firstT, lastT)},
    )
    out = server._summaryToDict(summaryNoFinish, tZero, 2026051900722)
    assert out["looksTruncatedEnd"] is True

    # A QUANTUM_DONE for this expId is enough to clear the flag — even
    # if it's at the very last line. (The previous timestamp-edge
    # heuristic would have false-positived here.)
    finish = parse.Event(
        pod="p", t=lastT, kind="QUANTUM_DONE", level="info", expId=2026051900722, durationS=1.2
    )
    summaryClean = parse.PodSummary(
        pod="s-lsstcam-run-sfm-runner-workerset-9",
        group="sfm",
        instrument="LSSTCam",
        ordinal=9,
        nLines=10,
        nWarn=0,
        nError=0,
        nTraceback=0,
        firstTs=firstT,
        lastTs=lastT,
        expIdsSeen={2026051900722},
        events=[finish],
        expIdFirstLast={2026051900722: (firstT, lastT)},
    )
    out = server._summaryToDict(summaryClean, tZero, 2026051900722)
    assert out["looksTruncatedEnd"] is False


def test_summaryToDict_does_not_flag_truncation_outside_worker_groups() -> None:
    """Head / metadata-server / cluster-mgr / plotter / one-off pods are
    NEVER flagged truncated — there's no canonical finish event we can
    expect from them, so we don't guess.
    """
    tZero = dt.datetime(2026, 5, 20, 8, 45, 39, tzinfo=dt.timezone.utc)
    firstT = tZero + dt.timedelta(seconds=40)
    lastT = tZero + dt.timedelta(seconds=72)
    for group, pod in [
        ("head", "s-lsstcam-run-head-node-abc-xyz"),
        ("metadata-server", "s-lsstcam-run-metadata-server-abc"),
        ("plotter", "s-lsstcam-run-plotter-abc"),
        ("psf-plot", "s-lsstcam-run-psf-plotting-abc"),
        ("one-off-postisr", "s-lsstcam-run-one-off-post-isr-abc"),
        ("other", "redis-0"),
    ]:
        summary = parse.PodSummary(
            pod=pod,
            group=group,
            instrument=None,
            ordinal=None,
            nLines=10,
            nWarn=0,
            nError=0,
            nTraceback=0,
            firstTs=firstT,
            lastTs=lastT,
            expIdsSeen={2026051900722},
            events=[],
            expIdFirstLast={2026051900722: (firstT, lastT)},
        )
        out = server._summaryToDict(summary, tZero, 2026051900722)
        assert out["looksTruncatedEnd"] is False, f"{group} mis-flagged"


def test_buildSummaryPayload_surfaces_other_pods_even_without_expId(sfmWorkerJsonl: Path) -> None:
    """Pods classified as 'other' must show up in the timeline even if their
    logs never mention the target dataId. This is the safety net so an
    unknown / mis-classified role still surfaces its warnings instead of
    being silently dropped.
    """
    sfm = parse.summarizePod(sfmWorkerJsonl)
    sfm.expIdsSeen.add(2026051900722)
    mystery = parse.PodSummary(
        pod="something-we-dont-classify",
        group="other",
        instrument=None,
        ordinal=None,
        nLines=1,
        nWarn=1,
        nError=0,
        nTraceback=0,
        firstTs=None,
        lastTs=None,
        expIdsSeen=set(),  # deliberately empty
    )
    state = server.ServerState(
        cacheDir=sfmWorkerJsonl.parent,
        cacheBytes=0,
        meta={},
        summaries=[sfm, mystery],
        expId=2026051900722,
        tZero=dt.datetime(2026, 5, 20, 8, 45, 39, 267000, tzinfo=dt.timezone.utc),
    )
    payload = server._buildSummaryPayload(state)
    podsInTimeline = {p["pod"] for p in payload["pods"]}
    assert "something-we-dont-classify" in podsInTimeline


def test_buildSummaryPayload_includes_groupLabels(sfmWorkerJsonl: Path) -> None:
    """The frontend strips the role prefix from each pod name; for that it
    needs the label → needle map from `parse.groupLabels()` in the payload."""
    sfm = parse.summarizePod(sfmWorkerJsonl)
    sfm.expIdsSeen.add(2026051900722)
    state = server.ServerState(
        cacheDir=sfmWorkerJsonl.parent,
        cacheBytes=0,
        meta={},
        summaries=[sfm],
        expId=2026051900722,
        tZero=dt.datetime(2026, 5, 20, 8, 45, 39, 267000, tzinfo=dt.timezone.utc),
    )
    payload = server._buildSummaryPayload(state)
    assert payload["groupLabels"] == parse.groupLabels()
    assert payload["groupLabels"]["sfm"] == "sfm-runner"


# ----- _eventToDict -------------------------------------------------------


def test_eventToDict_emits_offsetS_relative_to_tZero() -> None:
    tZero = dt.datetime(2026, 5, 20, 8, 45, 39, tzinfo=dt.timezone.utc)
    ev = parse.Event(
        pod="p",
        t=tZero + dt.timedelta(seconds=5.25),
        kind="WORKER_PICKUP",
        level="info",
    )
    d = server._eventToDict(ev, tZero)
    assert d["offsetS"] == pytest.approx(5.25)
    assert d["kind"] == "WORKER_PICKUP"
    assert d["pod"] == "p"


# ----- ServerContext keyed-state helpers ----------------------------------


def _makeExposureState(expId: int, *, cacheDir: Path | None = None) -> server.ServerState:
    """Minimal ServerState for keyed-storage tests — content doesn't matter."""
    return server.ServerState(
        cacheDir=cacheDir or Path(f"/tmp/cache-{expId}"),
        cacheBytes=0,
        meta={},
        summaries=[],
        expId=expId,
        tZero=dt.datetime(2026, 5, 21, 12, 0, tzinfo=dt.timezone.utc),
    )


def _makeNightState(dayObs: int, *, cacheDir: Path | None = None) -> server.NightState:
    return server.NightState(
        cacheDir=cacheDir or Path(f"/tmp/night-{dayObs}"),
        cacheBytes=0,
        meta={},
        summaries=[],
        dayObs=dayObs,
        startTime=dt.datetime(2026, 5, 21, 12, 0, tzinfo=dt.timezone.utc),
        endTime=dt.datetime(2026, 5, 22, 12, 0, tzinfo=dt.timezone.utc),
    )


def _makeRangeState(startId: int, stopId: int, *, cacheDir: Path | None = None) -> server.RangeState:
    return server.RangeState(
        cacheDir=cacheDir or Path(f"/tmp/range-{startId}-{stopId}"),
        cacheBytes=0,
        meta={},
        summaries=[],
        startId=startId,
        stopId=stopId,
        fromTime=dt.datetime(2026, 5, 20, 8, 45, tzinfo=dt.timezone.utc),
        toTime=dt.datetime(2026, 5, 20, 8, 51, tzinfo=dt.timezone.utc),
    )


def _emptyCtx() -> server.ServerContext:
    from ra_log_explorer.jobs import JobManager

    return server.ServerContext(jobs=JobManager())


def test_put_then_get_exposure_state_roundtrips() -> None:
    ctx = _emptyCtx()
    s = _makeExposureState(2026051900001)
    ctx.putExposureState(s)
    assert ctx.getExposureState(2026051900001) is s


def test_get_exposure_state_returns_None_when_unknown() -> None:
    ctx = _emptyCtx()
    assert ctx.getExposureState(2026051900001) is None


def test_put_then_get_night_state_roundtrips() -> None:
    ctx = _emptyCtx()
    n = _makeNightState(20260521)
    ctx.putNightState(n)
    assert ctx.getNightState(20260521) is n


def test_put_then_get_range_state_roundtrips() -> None:
    ctx = _emptyCtx()
    r = _makeRangeState(2026051900722, 2026051900750)
    ctx.putRangeState(r)
    assert ctx.getRangeState(server.rangeKey(2026051900722, 2026051900750)) is r


def test_get_range_state_returns_None_when_unknown() -> None:
    ctx = _emptyCtx()
    assert ctx.getRangeState(server.rangeKey(1, 2)) is None


def test_evictByCacheDir_drops_matching_range_state(tmp_path: Path) -> None:
    ctx = _emptyCtx()
    r = _makeRangeState(2026051900722, 2026051900750, cacheDir=tmp_path)
    ctx.putRangeState(r)
    ctx.evictByCacheDir(tmp_path)
    assert ctx.getRangeState(server.rangeKey(2026051900722, 2026051900750)) is None


def test_two_exposures_coexist_independently() -> None:
    """The multi-tab promise: loading exposure A doesn't evict exposure B."""
    ctx = _emptyCtx()
    a = _makeExposureState(2026051900001)
    b = _makeExposureState(2026051900002)
    ctx.putExposureState(a)
    ctx.putExposureState(b)
    assert ctx.getExposureState(2026051900001) is a
    assert ctx.getExposureState(2026051900002) is b


def test_lru_eviction_at_max_states(monkeypatch: pytest.MonkeyPatch) -> None:
    """Putting more than MAX states evicts the oldest by last-access."""
    monkeypatch.setattr(server, "_MAX_LOADED_STATES", 3)
    ctx = _emptyCtx()
    for eid in (1, 2, 3):
        ctx.putExposureState(_makeExposureState(eid))
    # Touch 1 so it becomes most-recently-used; 2 is oldest.
    ctx.getExposureState(1)
    ctx.putExposureState(_makeExposureState(4))
    assert ctx.getExposureState(2) is None  # evicted
    assert ctx.getExposureState(1) is not None
    assert ctx.getExposureState(3) is not None
    assert ctx.getExposureState(4) is not None


def test_night_and_range_slots_are_capped_like_exposures(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each kind holds at most ``_MAX_LOADED_STATES`` views, the least
    recently used going first, however little memory they hold."""
    monkeypatch.setattr(server, "_MAX_LOADED_STATES", 2)
    ctx = _emptyCtx()
    for dayObs in (20260520, 20260521):
        ctx.putNightState(_makeNightState(dayObs))
    ctx.getNightState(20260520)
    ctx.putNightState(_makeNightState(20260522))
    assert [ctx.getNightState(d) is not None for d in (20260520, 20260521, 20260522)] == [True, False, True]

    for startId in (1, 2):
        ctx.putRangeState(_makeRangeState(startId, startId + 10))
    ctx.getRangeState(server.rangeKey(1, 11))
    ctx.putRangeState(_makeRangeState(3, 13))
    loaded = [ctx.getRangeState(server.rangeKey(s, s + 10)) is not None for s in (1, 2, 3)]
    assert loaded == [True, False, True]
    # A kind's cap leaves the other kinds alone.
    assert ctx.getNightState(20260520) is not None


def _weighing(eventCount: int) -> list[parse.PodSummary]:
    """Summaries a loaded view's footprint counts as holding ``eventCount`` events."""
    summary = parse.PodSummary(
        pod="p",
        group="sfm",
        instrument=None,
        ordinal=None,
        nLines=0,
        nWarn=0,
        nError=0,
        nTraceback=0,
        firstTs=None,
        lastTs=None,
    )
    t = dt.datetime(2026, 5, 20, tzinfo=dt.timezone.utc)
    summary.events = [parse.Event(pod="p", t=t, kind="WARN", level="warn")] * eventCount
    return [summary]


def test_loaded_views_are_unloaded_to_fit_the_memory_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    """A count of loaded views bounds nothing when one summit night's SFM
    half is ~1 GiB: eight of them OOM-kill the pod, and with it the live
    poller and every user. Past MAX_LOADED_BYTES the least recently used
    go, whatever their kind, and the view just loaded always stays."""
    perView = 1000 * server._BYTES_PER_EVENT
    monkeypatch.setattr(server, "MAX_LOADED_BYTES", int(2.5 * perView))
    ctx = _emptyCtx()
    a = _makeExposureState(1)
    a.summaries = _weighing(1000)
    n = _makeNightState(20260521)
    n.summaries = _weighing(1000)
    ctx.putExposureState(a)
    ctx.putNightState(n)
    ctx.getExposureState(1)  # the night is now the least recently used
    r = _makeRangeState(2026051900722, 2026051900750)
    r.summaries = _weighing(1000)
    ctx.putRangeState(r)
    assert ctx.getNightState(20260521) is None
    assert ctx.getExposureState(1) is a
    # Alone over the ceiling: kept, everything else goes.
    huge = _makeExposureState(2)
    huge.summaries = _weighing(5000)
    ctx.putExposureState(huge)
    assert ctx.getExposureState(2) is huge
    assert ctx.getExposureState(1) is None
    assert ctx.getRangeState(server.rangeKey(2026051900722, 2026051900750)) is None


def test_evictByCacheDir_drops_matching_states(tmp_path: Path) -> None:
    """Deleting a cache window drops any state pointed at it."""
    ctx = _emptyCtx()
    cdA = tmp_path / "cache-A"
    cdA.mkdir()
    cdB = tmp_path / "cache-B"
    cdB.mkdir()
    ctx.putExposureState(_makeExposureState(1, cacheDir=cdA))
    ctx.putExposureState(_makeExposureState(2, cacheDir=cdB))
    ctx.putNightState(_makeNightState(20260521, cacheDir=cdA))
    ctx.evictByCacheDir(cdA)
    assert ctx.getExposureState(1) is None  # matched, evicted
    assert ctx.getExposureState(2) is not None  # unrelated, kept
    assert ctx.getNightState(20260521) is None  # matched, evicted


# ----- taiIsoToUtc ---------------------------------------------------------


def test_taiIsoToUtc_applies_TAI_minus_UTC_offset() -> None:
    """ConsDB obs_end is in TAI without a timezone marker; the helper
    must (1) treat it as TAI and (2) subtract 37s to land at UTC. Both
    halves matter — getting either wrong silently shifts every
    histogram bar.
    """
    out = exposureTimes.taiIsoToUtc("2026-05-20T08:46:16.267000")
    expected = dt.datetime(2026, 5, 20, 8, 45, 39, 267000, tzinfo=dt.timezone.utc)
    assert out == expected


def test_utcToTaiIso_inverts_taiIsoToUtc() -> None:
    """Persisting a hand-entered shutter close depends on this inverse: a
    UTC tZero must serialise back to the exact TAI ``obs_end`` string it
    came from, so the manual value round-trips through the per-site cache.
    """
    taiIso = "2026-06-24T14:38:41.380663"
    utc = exposureTimes.taiIsoToUtc(taiIso)
    assert exposureTimes.utcToTaiIso(utc) == taiIso


# ----- _buildNightPayload --------------------------------------------------


def test_buildNightPayload_carries_histograms_and_stats() -> None:
    """A minimal NightState end-to-end through ``_buildNightPayload``:
    summaries with one task-pickup + one calcZernikes-done land in the
    two histograms; tracebacks land in the failures table.
    """
    tShutter = dt.datetime(2026, 5, 21, 13, 0, 0, tzinfo=dt.timezone.utc)
    tPickup = tShutter + dt.timedelta(seconds=5)
    tCzEnd = tShutter + dt.timedelta(seconds=90)
    pickupEv = parse.Event(pod="p", t=tPickup, kind="QUANTUM_PREP", level="info", expId=100, taskLabel="isr")
    czDoneEv = parse.Event(
        pod="p",
        t=tCzEnd,
        kind="QUANTUM_DONE",
        level="info",
        expId=100,
        taskLabel="calcZernikesTask",
        durationS=2.0,
    )
    tbRecord = parse.TracebackRecord(
        pod="p",
        t=tCzEnd + dt.timedelta(seconds=1),
        expId=100,
        excClass="RuntimeError",
        excMessage="oops",
        body="",
    )
    summary = parse.PodSummary(
        pod="p",
        group="aos",
        instrument=None,
        ordinal=None,
        nLines=10,
        nWarn=0,
        nError=1,
        nTraceback=1,
        firstTs=tPickup,
        lastTs=tCzEnd,
        expIdsSeen={100},
        events=[pickupEv, czDoneEv],
        tracebacks=[tbRecord],
    )
    state = server.NightState(
        cacheDir=Path("/tmp/dummy"),
        cacheBytes=0,
        meta={},
        summaries=[summary],
        dayObs=20260521,
        startTime=dt.datetime(2026, 5, 21, 12, 0, tzinfo=dt.timezone.utc),
        endTime=dt.datetime(2026, 5, 22, 12, 0, tzinfo=dt.timezone.utc),
        shutterCloseByExpId={100: tShutter},
    )
    payload = server._buildNightPayload(state)
    assert payload["mode"] == "night"
    assert payload["dayObs"] == 20260521
    assert payload["stats"]["nTracebacks"] == 1
    assert payload["stats"]["nDataIdsWithTraceback"] == 1
    # The first-task histogram has one value (Δshutter ≈ 5s).
    assert payload["histograms"]["firstTaskStart"]["nValues"] == 1
    assert payload["histograms"]["calcZernikesEnd"]["nValues"] == 1
    # Failures table carries our one record.
    assert len(payload["failures"]) == 1
    assert payload["failures"][0]["excClass"] == "RuntimeError"


def test_buildNightPayload_carries_pod_restarts() -> None:
    """A POD_RESTARTED lifecycle event lands in the night payload's
    ``restarts`` list and ``stats.nPodRestarts``, attributed to the dataId
    the pod was processing at the time."""
    tShutter = dt.datetime(2026, 6, 5, 2, 17, 30, tzinfo=dt.timezone.utc)
    tPickup = tShutter + dt.timedelta(seconds=30)
    tRestart = tShutter + dt.timedelta(seconds=99)
    pickupEv = parse.Event(pod="p", t=tPickup, kind="WORKER_PICKUP", level="info", expId=2026060400222)
    restartEv = parse.Event(
        pod="p",
        t=tRestart,
        kind="POD_RESTARTED",
        level="warn",
        flavor="Started",
        message="Started container run-aos-worker (restart #2)  ·  on yagan01",
    )
    summary = parse.PodSummary(
        pod="p",
        group="aos",
        instrument=None,
        ordinal=None,
        nLines=10,
        nWarn=0,
        nError=0,
        nTraceback=0,
        firstTs=tPickup,
        lastTs=tRestart,
        expIdsSeen={2026060400222},
        events=[pickupEv, restartEv],
        expIdFirstLast={2026060400222: (tPickup, tRestart)},
    )
    state = server.NightState(
        cacheDir=Path("/tmp/dummy"),
        cacheBytes=0,
        meta={},
        summaries=[summary],
        dayObs=20260604,
        startTime=dt.datetime(2026, 6, 4, 12, 0, tzinfo=dt.timezone.utc),
        endTime=dt.datetime(2026, 6, 5, 12, 0, tzinfo=dt.timezone.utc),
        shutterCloseByExpId={2026060400222: tShutter},
    )
    payload = server._buildNightPayload(state)
    assert payload["stats"]["nPodRestarts"] == 1
    assert len(payload["restarts"]) == 1
    row = payload["restarts"][0]
    assert row["kind"] == "POD_RESTARTED"
    assert row["dataId"] == 2026060400222
    assert row["offsetS"] == pytest.approx(99.0)


def test_buildNightPayload_counts_missing_shutter_closes() -> None:
    """``stats.nMissingShutterClose`` surfaces how many dataIds need a
    ConsDB resolve we don't have yet — the UI uses this for a "still
    resolving …" notice."""
    tPickup = dt.datetime(2026, 5, 21, 13, 0, 0, tzinfo=dt.timezone.utc)
    pickupEv = parse.Event(pod="p", t=tPickup, kind="QUANTUM_PREP", level="info", expId=999, taskLabel="isr")
    summary = parse.PodSummary(
        pod="p",
        group="aos",
        instrument=None,
        ordinal=None,
        nLines=1,
        nWarn=0,
        nError=0,
        nTraceback=0,
        firstTs=tPickup,
        lastTs=tPickup,
        expIdsSeen={999},
        events=[pickupEv],
    )
    state = server.NightState(
        cacheDir=Path("/tmp/dummy"),
        cacheBytes=0,
        meta={},
        summaries=[summary],
        dayObs=20260521,
        startTime=dt.datetime(2026, 5, 21, 12, 0, tzinfo=dt.timezone.utc),
        endTime=dt.datetime(2026, 5, 22, 12, 0, tzinfo=dt.timezone.utc),
        shutterCloseByExpId={},  # nothing resolved
    )
    payload = server._buildNightPayload(state)
    assert payload["stats"]["nMissingShutterClose"] == 1


# ----- _podDetailForNight --------------------------------------------------


def test_podDetailForNight_offsetS_is_relative_to_night_start(tmp_path: Path) -> None:
    """In night mode there's no per-pod shutter close, so the per-line
    `offsetS` is measured from noon UTC of the dayObs. A line at 13:30
    on the right day should land at 1.5h × 3600 = 5400s.
    """
    import json as _json

    cacheDir = tmp_path / "night-cache"
    podsDir = cacheDir / "pods"
    podsDir.mkdir(parents=True)
    podName = "s-lsstcam-run-aos-worker-0"
    (podsDir / f"{podName}.jsonl").write_text(
        _json.dumps(
            {
                "timestamp": "2026-05-21T13:30:00.000+00:00",
                "labels": {"detected_level": "info"},
                "line": "2026-05-21 13:30:00,000 logger fn INFO   Running pipeline for 2026052100050\n",
            }
        )
        + "\n"
    )
    state = server.NightState(
        cacheDir=cacheDir,
        cacheBytes=0,
        meta={},
        summaries=[],
        dayObs=20260521,
        startTime=dt.datetime(2026, 5, 21, 12, 0, tzinfo=dt.timezone.utc),
        endTime=dt.datetime(2026, 5, 22, 12, 0, tzinfo=dt.timezone.utc),
    )
    out = server._podDetailForNight(state, podName)
    assert out["pod"] == podName
    assert len(out["lines"]) == 1
    assert out["lines"][0]["offsetS"] == 5400.0
    # dataId attribution still works in night mode (carryover-aware).
    assert out["lines"][0]["expId"] == 2026052100050


# ----- _tracebackContextForNight error paths -----------------------------


def test_tracebackContextForNight_returns_None_for_unknown_key(tmp_path: Path) -> None:
    """A bogus bodyKey must yield None so the endpoint can return 404
    rather than crashing or returning a misleading empty body."""
    state = server.NightState(
        cacheDir=tmp_path,
        cacheBytes=0,
        meta={},
        summaries=[],
        dayObs=20260521,
        startTime=dt.datetime(2026, 5, 21, 12, 0, tzinfo=dt.timezone.utc),
        endTime=dt.datetime(2026, 5, 22, 12, 0, tzinfo=dt.timezone.utc),
    )
    assert server._tracebackContextForNight(state, "nope") is None


def test_tracebackContextForNight_seeks_to_the_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A summit pod's night is up to ~200k lines. Reading from the top to a
    failure late in it is seconds of CPU per click, on a request thread,
    holding the GIL the whole time; the drilldown seeks there instead."""
    pod = "s-lsstcam-run-aos-worker-aosworkerset-3"
    (tmp_path / "pods").mkdir()
    t0 = dt.datetime(2026, 5, 21, 13, 0, tzinfo=dt.timezone.utc)
    rows = [(t0 + dt.timedelta(seconds=i), "info", f"{i} unrelated chatter") for i in range(5000)]
    late = t0 + dt.timedelta(seconds=6000)
    rows += [
        (
            late,
            "info",
            "2026-05-21 14:40:00,000 worker fn INFO   Running pipeline for 2026052100050 detector 5",
        ),
        (late + dt.timedelta(seconds=10), "error", "Traceback (most recent call last):"),
        (late + dt.timedelta(seconds=10, milliseconds=1), "error", "RuntimeError: bang"),
    ]
    with open(tmp_path / "pods" / f"{pod}.jsonl", "w") as fh:
        for t, level, raw in rows:
            fh.write(
                json.dumps(
                    {"timestamp": t.isoformat(), "labels": {"detected_level": level}, "line": raw + "\n"}
                )
                + "\n"
            )
    state = _makeNightState(20260521, cacheDir=tmp_path)
    state.summaries = parse.summarizeAll(tmp_path)
    tb = state.summaries[0].tracebacks[0]

    parsed = 0
    realParse = parse.parseLogLine

    def countingParse(*args: Any) -> Any:
        nonlocal parsed
        parsed += 1
        return realParse(*args)

    monkeypatch.setattr(parse, "parseLogLine", countingParse)
    out = server._tracebackContextForNight(state, night.makeBodyKey(pod, tb.t))
    assert out is not None
    assert out["contextSource"] == "dataId-block"
    assert [ln["raw"] for ln in out["lines"]][-1] == "RuntimeError: bang"
    assert parsed < 10, f"parsed {parsed} lines to reach a failure 5000 lines in"


def _podRow(t: dt.datetime, raw: str, level: str = "info") -> bytes:
    """One pod-log line as Loki's JSONL output carries it."""
    row = {"timestamp": t.isoformat(), "labels": {"detected_level": level}, "line": raw + "\n"}
    return (json.dumps(row) + "\n").encode()


def _failingPodNight(cacheDir: Path, prefix: bytes = b"", chatter: int = 0) -> tuple[server.NightState, str]:
    """A night of one AOS pod that fails dataId 2026052100050 after ``chatter``
    lines of work, with ``prefix`` (raw bytes) earlier in its log. Returns
    the loaded state and the failure's bodyKey."""
    pod = "s-lsstcam-run-aos-worker-aosworkerset-3"
    t = dt.datetime(2026, 5, 21, 14, 40, tzinfo=dt.timezone.utc)
    block = _podRow(
        t, "2026-05-21 14:40:00,000 worker fn INFO   Running pipeline for 2026052100050 detector 5"
    )
    for i in range(chatter):
        block += _podRow(t + dt.timedelta(seconds=1 + i), f"step {i} of the quantum")
    tbAt = t + dt.timedelta(seconds=chatter + 10)
    block += _podRow(tbAt, "Traceback (most recent call last):", "error")
    block += _podRow(tbAt + dt.timedelta(milliseconds=1), "RuntimeError: bang", "error")
    (cacheDir / "pods").mkdir()
    (cacheDir / "pods" / f"{pod}.jsonl").write_bytes(prefix + block)
    state = _makeNightState(20260521, cacheDir=cacheDir)
    state.summaries = parse.summarizeAll(cacheDir)
    return state, night.makeBodyKey(pod, state.summaries[0].tracebacks[0].t)


def test_tracebackContextForNight_reads_from_the_top_when_the_seek_cannot(tmp_path: Path) -> None:
    """The seek assumes every line is a Loki JSON row. One that isn't (a
    torn write, a hand-edited file) can cost the drilldown its speed but
    must not cost it its answer: the parser skips such lines, and the
    drilldown falls back to reading the pod from the top."""
    t0 = dt.datetime(2026, 5, 21, 13, 0, tzinfo=dt.timezone.utc)
    earlier = b"".join(_podRow(t0 + dt.timedelta(seconds=i), f"{i} unrelated chatter") for i in range(10))
    # Most of the file, so the bisection's first probe lands in it.
    unreadable = b"not a loki row\n" * 2000
    state, bodyKey = _failingPodNight(tmp_path, prefix=earlier + unreadable)
    out = server._tracebackContextForNight(state, bodyKey)
    assert out is not None
    assert out["contextSource"] == "dataId-block"
    raws = [ln["raw"] for ln in out["lines"]]
    assert raws[0].endswith("Running pipeline for 2026052100050 detector 5")
    assert raws[-1] == "RuntimeError: bang"
    assert not any("unrelated chatter" in r for r in raws)


def test_tracebackContextForNight_survives_a_row_with_no_timestamp(tmp_path: Path) -> None:
    """A JSON row whose timestamp is null is a row the parser skips, but
    the seek's bisection indexes it and gets a TypeError, not the
    JSONDecodeError the unreadable-line case raises. The same fallback
    applies: read from the top."""
    nullStamped = (json.dumps({"timestamp": None, "line": "no stamp\n"}) + "\n").encode() * 2000
    state, bodyKey = _failingPodNight(tmp_path, prefix=nullStamped)
    out = server._tracebackContextForNight(state, bodyKey)
    assert out is not None
    raws = [ln["raw"] for ln in out["lines"]]
    assert raws[0].endswith("Running pipeline for 2026052100050 detector 5")
    assert raws[-1] == "RuntimeError: bang"


def test_tracebackContextForNight_caps_a_huge_block_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dataId's block can run to thousands of lines; past the cap the
    response stops and flags itself truncated, so the UI can say the
    context is cut short rather than present a partial block as whole."""
    monkeypatch.setattr(server, "_TB_CONTEXT_MAX_LINES", 5)
    state, bodyKey = _failingPodNight(tmp_path, chatter=20)
    out = server._tracebackContextForNight(state, bodyKey)
    assert out is not None
    assert out["truncated"] is True
    assert len(out["lines"]) == 5
    # The captured traceback still rides along for the UI to fall back on.
    assert "RuntimeError: bang" in out["body"]


# ----- _resolveCacheWindow -------------------------------------------------


def test_resolveCacheWindow_rejects_components_with_path_separators(tmpCacheRoot: Path) -> None:
    """A URL segment carrying a slash or other unsafe char must fail the
    safety check at the path-component allowlist, not surface as a
    "directory not found" further down."""
    assert server._resolveCacheWindow("a/b", "ns", "slug") is None
    assert server._resolveCacheWindow("a", "..", "slug") is None
    assert server._resolveCacheWindow("a", "b", "..") is None


def test_resolveCacheWindow_rejects_podsSub_without_pods_prefix(tmpCacheRoot: Path) -> None:
    """The optional 4th segment must start with ``pods=`` so the URL
    space stays unambiguous — anything else short-circuits to None
    before any filesystem lookup."""
    # Plant a real window so the cluster/ns/slug branch is otherwise valid.
    d = tmpCacheRoot / "yagan" / "rapid-analysis" / "window-x" / "wrongprefix=__aos__"
    d.mkdir(parents=True)
    assert server._resolveCacheWindow("yagan", "rapid-analysis", "window-x", "wrongprefix=__aos__") is None


def test_resolveCacheWindow_returns_existing_dir(tmpCacheRoot: Path) -> None:
    d = tmpCacheRoot / "yagan" / "rapid-analysis" / "window-x"
    d.mkdir(parents=True)
    out = server._resolveCacheWindow("yagan", "rapid-analysis", "window-x")
    assert out == d


def test_resolveCacheWindow_returns_None_for_missing_dir(tmpCacheRoot: Path) -> None:
    """Valid component shape but the directory doesn't exist."""
    assert server._resolveCacheWindow("yagan", "rapid-analysis", "nope") is None


# ----- evictByCacheDir no-op path -----------------------------------------


def test_evictByCacheDir_no_match_is_noop(tmp_path: Path) -> None:
    """``evictByCacheDir`` must leave unrelated loaded states alone —
    we only ever evict the entries whose cacheDir matches the deleted
    target, not "everything in the dict".
    """
    ctx = _emptyCtx()
    cdA = tmp_path / "cache-A"
    cdA.mkdir()
    cdB = tmp_path / "cache-B"
    cdB.mkdir()
    cdGhost = tmp_path / "ghost"
    cdGhost.mkdir()
    ctx.putExposureState(_makeExposureState(1, cacheDir=cdA))
    ctx.putExposureState(_makeExposureState(2, cacheDir=cdB))
    ctx.evictByCacheDir(cdGhost)  # no state matches
    assert ctx.getExposureState(1) is not None
    assert ctx.getExposureState(2) is not None


# ----- _buildNightSpecFromRequest -----------------------------------------


def test_buildNightSpecFromRequest_happy_path(siteCatalog: FakeSiteCatalog) -> None:
    """A minimal valid body produces a FetchSpec with the AOS pod-regex
    pinned and the window set to the dayObs's noon-UTC bounds."""
    ctx = _ctxWithSites(siteCatalog)
    spec, site, dayObs, view = server._buildNightSpecFromRequest(ctx, {"dayObs": 20260521})
    assert dayObs == 20260521
    assert site.name == "summit"  # the site this server serves
    assert view == server.DEFAULT_NIGHT_VIEW == "aos"
    assert spec.podRegex == server.NIGHT_AOS_POD_REGEX
    # Window: noon UTC dayObs → noon UTC dayObs+1.
    assert spec.fromIso.startswith("2026-05-21T12:00:00")
    assert spec.toIso.startswith("2026-05-22T12:00:00")


def test_buildNightSpecFromRequest_ignores_a_site_in_the_body(siteCatalog: FakeSiteCatalog) -> None:
    """Which cluster gets queried is the server's, decided by where it
    runs. A body naming another site must not redirect the fetch — a
    summit deployment answering with BTS logs would be worse than an
    error, because it would look plausible."""
    ctx = _ctxWithSites(siteCatalog)
    spec, site, _, _ = server._buildNightSpecFromRequest(ctx, {"dayObs": 20260521, "site": "bts"})
    assert site.name == "summit"
    assert spec.cluster == "yagan"


def test_buildNightSpecFromRequest_rejects_missing_dayObs(siteCatalog: FakeSiteCatalog) -> None:
    ctx = _ctxWithSites(siteCatalog)
    with pytest.raises(ValueError, match="dayObs"):
        server._buildNightSpecFromRequest(ctx, {})


def test_buildNightSpecFromRequest_rejects_non_integer_dayObs(siteCatalog: FakeSiteCatalog) -> None:
    ctx = _ctxWithSites(siteCatalog)
    with pytest.raises(ValueError, match="YYYYMMDD"):
        server._buildNightSpecFromRequest(ctx, {"dayObs": "tomorrow"})


def test_buildNightSpecFromRequest_rejects_out_of_range_dayObs(siteCatalog: FakeSiteCatalog) -> None:
    """A YYYYMMDD outside the [1900, 3000] year band almost certainly
    means the caller passed something that isn't a dayObs — surface
    that as a 400 rather than letting a nonsense window go to Loki."""
    ctx = _ctxWithSites(siteCatalog)
    with pytest.raises(ValueError, match="YYYYMMDD"):
        server._buildNightSpecFromRequest(ctx, {"dayObs": 12345})


def test_buildNightSpecFromRequest_ignores_credentials_in_the_body(siteCatalog: FakeSiteCatalog) -> None:
    """Credentials are the service's, from its environment. A body that
    supplies its own must be ignored rather than honoured: the process
    env is shared, so one browser's wrong password would otherwise break
    fetches for everyone using the deployment."""
    ctx = _ctxWithSites(siteCatalog)
    spec, _, _, _ = server._buildNightSpecFromRequest(
        ctx, {"dayObs": 20260521, "password": "hunter2", "username": "someone-else", "workers": 999}
    )
    assert spec.username == server.DEFAULT_USERNAME
    assert spec.workers == server.DEFAULT_WORKERS


# ----- _buildRangeSpecFromRequest -----------------------------------------


def _rangeBody(**overrides: object) -> dict:
    body: dict = {
        "rangeStart": 2026051900722,
        "rangeStop": 2026051900750,
        "tZeroStart": "2026-05-20T08:46:16.267",
        "tZeroStop": "2026-05-20T08:51:09.512",
    }
    body.update(overrides)
    return body


def test_buildRangeSpecFromRequest_happy_path(siteCatalog: FakeSiteCatalog) -> None:
    """A valid body produces an all-pods spec whose window spans from the
    start anchor (minus the before-buffer) to the stop anchor (plus the
    after-buffer), with the TAI→UTC conversion applied to both anchors."""
    ctx = _ctxWithSites(siteCatalog)
    spec, site, startId, stopId, tZeroStart, tZeroStop, _ = server._buildRangeSpecFromRequest(
        ctx, _rangeBody()
    )
    assert (startId, stopId) == (2026051900722, 2026051900750)
    assert site.name == "summit"
    assert spec.podRegex is None  # range is an all-pods fetch
    # TAI inputs minus 37 s; default windowBefore=5, windowAfter=300.
    # start 08:46:16.267 TAI -> 08:45:39.267 UTC -> minus 5 s = 08:45:34.267.
    assert spec.fromIso.startswith("2026-05-20T08:45:34.267")
    # stop 08:51:09.512 TAI -> 08:50:32.512 UTC -> plus 300 s = 08:55:32.512.
    assert spec.toIso.startswith("2026-05-20T08:55:32.512")
    # The returned anchors are the UTC shutter closes (window-defining).
    assert tZeroStart == dt.datetime(2026, 5, 20, 8, 45, 39, 267000, tzinfo=dt.timezone.utc)
    assert tZeroStop == dt.datetime(2026, 5, 20, 8, 50, 32, 512000, tzinfo=dt.timezone.utc)


def test_buildRangeSpecFromRequest_tZeroUtc_skips_conversion(siteCatalog: FakeSiteCatalog) -> None:
    ctx = _ctxWithSites(siteCatalog)
    _, _, _, _, tZeroStart, _, _ = server._buildRangeSpecFromRequest(ctx, _rangeBody(tZeroUtc=True))
    assert tZeroStart == dt.datetime(2026, 5, 20, 8, 46, 16, 267000, tzinfo=dt.timezone.utc)


def test_buildRangeSpecFromRequest_ignores_a_site_in_the_body(siteCatalog: FakeSiteCatalog) -> None:
    ctx = _ctxWithSites(siteCatalog)
    _, site, *_, _ = server._buildRangeSpecFromRequest(ctx, _rangeBody(site="bts"))
    assert site.name == "summit"


def test_buildRangeSpecFromRequest_rejects_reversed_range(siteCatalog: FakeSiteCatalog) -> None:
    ctx = _ctxWithSites(siteCatalog)
    with pytest.raises(ValueError, match="greater than"):
        server._buildRangeSpecFromRequest(ctx, _rangeBody(rangeStart=2026051900750, rangeStop=2026051900722))


def test_buildRangeSpecFromRequest_rejects_oversize_span(siteCatalog: FakeSiteCatalog) -> None:
    ctx = _ctxWithSites(siteCatalog)
    start = 2026051900722
    with pytest.raises(ValueError, match="exceeds"):
        server._buildRangeSpecFromRequest(
            ctx, _rangeBody(rangeStart=start, rangeStop=start + config.MAX_RANGE_SPAN + 1)
        )


def test_buildRangeSpecFromRequest_rejects_missing_anchor(siteCatalog: FakeSiteCatalog) -> None:
    ctx = _ctxWithSites(siteCatalog)
    body = _rangeBody()
    del body["tZeroStart"]
    with pytest.raises(ValueError, match="tZeroStart"):
        server._buildRangeSpecFromRequest(ctx, body)


def test_buildRangeSpecFromRequest_ignores_credentials_in_the_body(siteCatalog: FakeSiteCatalog) -> None:
    ctx = _ctxWithSites(siteCatalog)
    spec, *_, _ = server._buildRangeSpecFromRequest(ctx, _rangeBody(password="hunter2", workers=999))
    assert spec.username == server.DEFAULT_USERNAME
    assert spec.workers == server.DEFAULT_WORKERS


def test_buildRangeSpecFromRequest_null_window_falls_back_to_default(siteCatalog: FakeSiteCatalog) -> None:
    """An empty browser number input serializes to JSON null; it must fall
    back to the default window, not crash on ``float(None)`` (which the
    handler doesn't catch — it would drop the connection with no
    response)."""
    ctx = _ctxWithSites(siteCatalog)
    spec, *_, _ = server._buildRangeSpecFromRequest(ctx, _rangeBody(windowBefore=None, windowAfter=None))
    # Defaults: start 08:45:39.267 − 5 s, stop 08:50:32.512 + 300 s.
    assert spec.fromIso.startswith("2026-05-20T08:45:34.267")
    assert spec.toIso.startswith("2026-05-20T08:55:32.512")


def test_buildRangeSpecFromRequest_zero_window_is_preserved(siteCatalog: FakeSiteCatalog) -> None:
    """``0`` is a legitimate window (start exactly at the shutter close)
    and must not be coerced to the default."""
    ctx = _ctxWithSites(siteCatalog)
    spec, *_, _ = server._buildRangeSpecFromRequest(ctx, _rangeBody(windowBefore=0))
    assert spec.fromIso.startswith("2026-05-20T08:45:39.267")


def test_buildSpecFromRequest_null_window_falls_back_to_default(siteCatalog: FakeSiteCatalog) -> None:
    """Same null-window robustness for the single-exposure endpoint, which
    shares the window-parsing helper."""
    ctx = _ctxWithSites(siteCatalog)
    spec, *_ = server._buildSpecFromRequest(
        ctx, {"exposureId": 1, "tZero": "2026-05-20T08:46:16.267", "windowBefore": None}
    )
    # 08:46:16.267 TAI − 37 s − default 5 s = 08:45:34.267.
    assert spec.fromIso.startswith("2026-05-20T08:45:34.267")


# ----- range payloads -----------------------------------------------------


def _rangeStateForPayload() -> server.RangeState:
    """A RangeState over [722, 725] where 724 is a skipped integer, 725
    resolved a shutter close but produced no logs, and 723 has a traceback."""
    tb = parse.TracebackRecord(
        pod="p",
        t=dt.datetime(2026, 5, 20, 8, 46, tzinfo=dt.timezone.utc),
        expId=2026051900723,
        excClass="RuntimeError",
        excMessage="boom",
        body="Traceback ...",
    )
    summary = parse.PodSummary(
        pod="p",
        group="aos",
        instrument=None,
        ordinal=None,
        nLines=1,
        nWarn=0,
        nError=1,
        nTraceback=1,
        firstTs=None,
        lastTs=None,
        expIdsSeen={2026051900722, 2026051900723},
        events=[],
        tracebacks=[tb],
    )
    state = server.RangeState(
        cacheDir=Path("/tmp/range"),
        cacheBytes=0,
        meta={},
        summaries=[summary],
        startId=2026051900722,
        stopId=2026051900725,
        fromTime=dt.datetime(2026, 5, 20, 8, 45, tzinfo=dt.timezone.utc),
        toTime=dt.datetime(2026, 5, 20, 8, 51, tzinfo=dt.timezone.utc),
    )
    base = dt.datetime(2026, 5, 20, 8, 45, 39, tzinfo=dt.timezone.utc)
    state.shutterCloseByExpId = {
        2026051900722: base,
        2026051900723: base + dt.timedelta(seconds=30),
        2026051900725: base + dt.timedelta(seconds=90),  # resolved but no logs
    }
    state.exposureInfoByExpId = {
        2026051900722: {"obs_end": base.isoformat(), "img_type": "science", "physical_filter": "z_20"},
    }
    return state


def test_buildRangePayload_lists_resolved_dataIds_with_overview() -> None:
    payload = server._buildRangePayload(_rangeStateForPayload())
    assert payload["mode"] == "range"
    assert payload["startId"] == 2026051900722 and payload["stopId"] == 2026051900725
    # 4 candidate ids (722..725); 724 has no resolved shutter close.
    assert payload["nMissing"] == 1
    ids = payload["dataIds"]
    assert [d["expId"] for d in ids] == [2026051900722, 2026051900723, 2026051900725]
    byId = {d["expId"]: d for d in ids}
    assert byId[2026051900723]["nTraceback"] == 1
    assert byId[2026051900722]["hasLogs"] is True
    assert byId[2026051900725]["hasLogs"] is False  # resolved but produced no logs
    # The curated ConsDB record rides along per dataId for the chip tooltip
    # (only 722 was resolved here; the others carry None).
    assert byId[2026051900722]["exposure"]["img_type"] == "science"
    assert byId[2026051900723]["exposure"] is None


def test_buildRangeExposurePayload_carries_exposure_record() -> None:
    state = _rangeStateForPayload()
    payload = server._buildRangeExposurePayload(state, 2026051900722)
    assert payload is not None
    assert payload["exposure"]["physical_filter"] == "z_20"


def test_buildRangeExposurePayload_reuses_exposure_shape_with_query() -> None:
    state = _rangeStateForPayload()
    payload = server._buildRangeExposurePayload(state, 2026051900722)
    assert payload is not None
    assert payload["mode"] == "range-exposure"
    assert payload["expId"] == 2026051900722
    assert payload["podDetailQuery"] == (
        "rangeStart=2026051900722&rangeStop=2026051900725&dataId=2026051900722"
    )
    assert "pods" in payload  # the reused exposure-payload body


def test_buildRangeExposurePayload_returns_None_for_skipped_id() -> None:
    state = _rangeStateForPayload()
    assert server._buildRangeExposurePayload(state, 2026051900724) is None


def test_buildSummaryPayload_carries_exposure_record() -> None:
    rec = {"obs_end": "2026-05-20T08:45:39.000", "img_type": "science", "physical_filter": "z_20"}
    state = server.ServerState(
        cacheDir=Path("/tmp/x"),
        cacheBytes=0,
        meta={},
        summaries=[],
        expId=2026051900722,
        tZero=dt.datetime(2026, 5, 20, 8, 45, 39, tzinfo=dt.timezone.utc),
        exposureInfo=rec,
    )
    payload = server._buildSummaryPayload(state)
    assert payload["exposure"] == rec


def test_buildSummaryPayload_exposure_is_None_when_unresolved() -> None:
    state = server.ServerState(
        cacheDir=Path("/tmp/x"),
        cacheBytes=0,
        meta={},
        summaries=[],
        expId=2026051900722,
        tZero=dt.datetime(2026, 5, 20, 8, 45, 39, tzinfo=dt.timezone.utc),
    )
    assert server._buildSummaryPayload(state)["exposure"] is None


def test_buildNightPayload_exposes_exposureInfo_map_keyed_by_string() -> None:
    rec = {"obs_end": "2026-05-21T13:00:00.000", "img_type": "science"}
    state = server.NightState(
        cacheDir=Path("/tmp/n"),
        cacheBytes=0,
        meta={},
        summaries=[],
        dayObs=20260521,
        startTime=dt.datetime(2026, 5, 21, 12, 0, tzinfo=dt.timezone.utc),
        endTime=dt.datetime(2026, 5, 22, 12, 0, tzinfo=dt.timezone.utc),
    )
    state.exposureInfoByExpId = {2026052100051: rec}
    payload = server._buildNightPayload(state)
    # JSON object keys must be strings, so the map is keyed by str(expId).
    assert payload["exposureInfo"] == {"2026052100051": rec}


# ----- _parseClientIso ----------------------------------------------------


def test_parseClientIso_accepts_Z_suffix() -> None:
    out = server._parseClientIso("2026-05-20T08:45:39Z")
    assert out == dt.datetime(2026, 5, 20, 8, 45, 39, tzinfo=dt.timezone.utc)


def test_parseClientIso_assumes_utc_when_no_offset() -> None:
    out = server._parseClientIso("2026-05-20T08:45:39")
    assert out == dt.datetime(2026, 5, 20, 8, 45, 39, tzinfo=dt.timezone.utc)


def test_parseClientIso_honours_explicit_negative_offset() -> None:
    """Negative offset path — important because the regex check uses
    ``"-" in s[10:]`` to detect tz offsets after the YYYY-MM-DD head."""
    out = server._parseClientIso("2026-05-20T05:45:39-03:00")
    # 05:45 UTC-3 == 08:45 UTC
    assert out == dt.datetime(2026, 5, 20, 8, 45, 39, tzinfo=dt.timezone.utc)


def test_parseClientIso_raises_ValueError_on_garbage() -> None:
    with pytest.raises(ValueError):
        server._parseClientIso("not a date")


# ----- _isoForLogcli (server.py copy) -------------------------------------


def test_isoForLogcli_emits_Z_suffix_and_utc() -> None:
    """logcli wants RFC3339Nano UTC; the helper must (a) end with Z
    (not ``+00:00``) and (b) convert any non-UTC input to UTC."""
    t = dt.datetime(2026, 5, 20, 9, 45, 39, tzinfo=dt.timezone(dt.timedelta(hours=1)))
    s = server._isoForLogcli(t)
    assert s.endswith("Z")
    assert "08:45:39" in s  # the +01:00 input projected to UTC


# ----- _resolveShutterClosesInto (night / range prefetch) -----------------


def _prefetchJob(siteCatalog: FakeSiteCatalog) -> tuple[FetchJob, sites.Site]:
    """A night FetchJob + the summit Site, for driving the prefetch path."""
    spec = config.FetchSpec(
        cluster="yagan",
        namespace="rapid-analysis",
        fromIso="2026-05-20T08:00:00Z",
        toIso="2026-05-20T09:00:00Z",
        username="u",
        lokiAddr="https://loki.example",
    )
    job = JobManager().createNightJob(spec, 20260520, siteName="summit")
    site = next(s for s in siteCatalog.catalog if s.name == "summit")
    return job, site


def _phase(job: FetchJob, name: str) -> dict[str, Any]:
    """The single progress event with ``phase == name``."""
    return next(e for e in job.events if e.get("phase") == name)


def test_resolveShutterCloses_requeries_manual_standins(
    tmpCacheRoot: Path, siteCatalog: FakeSiteCatalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `_manual` stand-in anchors its id *and* still joins the ConsDB
    batch, so a real row supersedes it. Treating it as an ordinary cache
    hit would freeze one hand-typed value into every future night/range
    view of that dataId — silently biasing every Δshutter derived from it.
    """
    exposureTimes.storeCachedRecord(
        2026052000001, exposureTimes.manualRecord("2026-05-20T00:00:00.000000"), siteName="summit"
    )
    siteCatalog.writeSummitToken()
    queried: list[list[int]] = []

    def fakeBatch(
        dataIds: Iterable[int],
        token: str,
        *,
        consdbUrl: str,
        chunkSize: int = 500,
        instrument: str | None = None,
    ) -> dict[int, exposureTimes.ExposureRecord]:
        queried.append(sorted(dataIds))
        return {2026052000001: {"obs_end": "2026-05-20T08:46:16.267000", "physical_filter": "r"}}

    monkeypatch.setattr(exposureTimes, "queryExposureRecordBatch", fakeBatch)
    job, site = _prefetchJob(siteCatalog)
    target: dict[int, dt.datetime] = {}
    info: dict[int, exposureTimes.ExposureRecord] = {}
    server._resolveShutterClosesInto({2026052000001}, target, info, job, site)

    assert queried == [[2026052000001]]  # the stand-in was re-queried
    # ConsDB's value won, in memory and on disk.
    assert target[2026052000001] == exposureTimes.taiIsoToUtc("2026-05-20T08:46:16.267000")
    assert info[2026052000001]["physical_filter"] == "r"
    stored = exposureTimes.lookupCachedRecord(2026052000001, siteName="summit")
    assert exposureTimes.isManual(stored) is False
    checked = _phase(job, "cache-checked")
    assert checked["cacheHits"] == 0 and checked["manualStandins"] == 1
    assert checked["remaining"] == 0  # anchored provisionally, so not "missing"
    assert _phase(job, "done")["stillMissing"] == 0


def test_resolveShutterCloses_keeps_manual_when_consdb_still_cannot_answer(
    tmpCacheRoot: Path, siteCatalog: FakeSiteCatalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stand-in is a *fallback*: when the re-query comes back empty it
    stays put, and the id is reported anchored rather than missing."""
    exposureTimes.storeCachedRecord(
        2026052000001, exposureTimes.manualRecord("2026-06-24T14:38:41.380663"), siteName="summit"
    )
    siteCatalog.writeSummitToken()

    def emptyBatch(
        dataIds: Iterable[int],
        token: str,
        *,
        consdbUrl: str,
        chunkSize: int = 500,
        instrument: str | None = None,
    ) -> dict[int, exposureTimes.ExposureRecord]:
        return {}

    monkeypatch.setattr(exposureTimes, "queryExposureRecordBatch", emptyBatch)
    job, site = _prefetchJob(siteCatalog)
    target: dict[int, dt.datetime] = {}
    info: dict[int, exposureTimes.ExposureRecord] = {}
    server._resolveShutterClosesInto({2026052000001}, target, info, job, site)

    assert target[2026052000001] == exposureTimes.taiIsoToUtc("2026-06-24T14:38:41.380663")
    stored = exposureTimes.lookupCachedRecord(2026052000001, siteName="summit")
    assert exposureTimes.isManual(stored) is True
    assert _phase(job, "done")["stillMissing"] == 0


def test_resolveShutterCloses_manual_survives_a_missing_token(
    tmpCacheRoot: Path, siteCatalog: FakeSiteCatalog
) -> None:
    """No token means no re-query at all — the stand-in still anchors the
    id, and `remaining` counts only the genuinely unresolvable one."""
    exposureTimes.storeCachedRecord(
        2026052000001, exposureTimes.manualRecord("2026-06-24T14:38:41.380663"), siteName="summit"
    )
    # Token deliberately absent.
    job, site = _prefetchJob(siteCatalog)
    target: dict[int, dt.datetime] = {}
    info: dict[int, exposureTimes.ExposureRecord] = {}
    server._resolveShutterClosesInto({2026052000001, 2026052000002}, target, info, job, site)

    assert target[2026052000001] == exposureTimes.taiIsoToUtc("2026-06-24T14:38:41.380663")
    assert 2026052000002 not in target
    assert _phase(job, "no-token")["remaining"] == 1  # only the un-anchored id


def _noBatch(*_a: Any, **_kw: Any) -> dict[int, exposureTimes.ExposureRecord]:
    raise AssertionError("ConsDB was queried")


def test_resolveShutterCloses_reports_a_blank_token_rather_than_sending_it(
    tmpCacheRoot: Path, siteCatalog: FakeSiteCatalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A token file that exists but is blank (a secret mounted before it
    was filled in) is a missing token. Sent anyway, ConsDB's refusal would
    surface as a query failure, where the progress line should say there
    is no token."""
    siteCatalog.writeSummitToken("  \n")
    monkeypatch.setattr(exposureTimes, "queryExposureRecordBatch", _noBatch)
    job, site = _prefetchJob(siteCatalog)
    target: dict[int, dt.datetime] = {}
    server._resolveShutterClosesInto({2026052000001}, target, {}, job, site)
    assert target == {}
    assert _phase(job, "empty-token")["remaining"] == 1


def test_resolveShutterCloses_a_row_without_obs_end_stays_missing(
    tmpCacheRoot: Path, siteCatalog: FakeSiteCatalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ConsDB can hold a row for an exposure with no ``obs_end`` (one that
    never completed). It anchors nothing, so it is counted missing rather
    than failing the job on a time it doesn't have."""
    siteCatalog.writeSummitToken()

    def rowWithoutEnd(*_a: Any, **_kw: Any) -> dict[int, exposureTimes.ExposureRecord]:
        return {
            2026052000001: {"obs_end": None, "img_type": "science"},
            2026052000002: {"obs_end": "2026-05-20T08:46:16.267000"},
        }

    monkeypatch.setattr(exposureTimes, "queryExposureRecordBatch", rowWithoutEnd)
    job, site = _prefetchJob(siteCatalog)
    target: dict[int, dt.datetime] = {}
    server._resolveShutterClosesInto({2026052000001, 2026052000002}, target, {}, job, site)
    assert list(target) == [2026052000002]
    done = _phase(job, "done")
    assert done["consdbHits"] == 1 and done["stillMissing"] == 1


def test_resolveShutterCloses_real_cache_hit_skips_consdb(
    tmpCacheRoot: Path, siteCatalog: FakeSiteCatalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The flip side: a genuine ConsDB-sourced record *is* immutable truth,
    so it must still short-circuit the batch query entirely."""
    exposureTimes.storeCachedRecord(
        2026052000001, {"obs_end": "2026-05-20T08:46:16.267000"}, siteName="summit"
    )
    siteCatalog.writeSummitToken()

    def boom(
        dataIds: Iterable[int], token: str, *, consdbUrl: str, chunkSize: int = 500
    ) -> dict[int, exposureTimes.ExposureRecord]:
        raise AssertionError("a real cache hit must not hit ConsDB")

    monkeypatch.setattr(exposureTimes, "queryExposureRecordBatch", boom)
    job, site = _prefetchJob(siteCatalog)
    target: dict[int, dt.datetime] = {}
    info: dict[int, exposureTimes.ExposureRecord] = {}
    server._resolveShutterClosesInto({2026052000001}, target, info, job, site)

    assert target[2026052000001] == exposureTimes.taiIsoToUtc("2026-05-20T08:46:16.267000")
    checked = _phase(job, "cache-checked")
    assert checked["cacheHits"] == 1 and checked["manualStandins"] == 0


# ----- the served site -----------------------------------------------------


def test_ctx_site_returns_the_configured_site(siteCatalog: FakeSiteCatalog) -> None:
    ctx = _ctxWithSites(siteCatalog)
    assert ctx.site().name == "summit"
    # A process serves whichever entry it was started with, not the
    # catalog's default: `--site bts` locally means BTS for the whole run.
    ctx.siteName = "bts"
    assert ctx.site().name == "bts"
    assert ctx.site().cluster == "manke"


def test_ctx_site_raises_for_a_name_not_in_the_catalog(siteCatalog: FakeSiteCatalog) -> None:
    """Fail loudly rather than falling back to an arbitrary entry. Serving
    the wrong observatory's logs is worse than serving none, because the
    same dataId exists at both and the answer would look plausible."""
    ctx = _ctxWithSites(siteCatalog)
    ctx.siteName = "ghost"
    with pytest.raises(sites.SitesConfigError):
        ctx.site()


def test_trimFloat_drops_a_pointless_decimal() -> None:
    """These land in an HTML number field. "300" reads as the default it
    is; "300.0" reads as a value somebody has already fiddled with."""
    assert server._trimFloat(300.0) == "300"
    assert server._trimFloat(5.0) == "5"
    assert server._trimFloat(0.0) == "0"
    assert server._trimFloat(12.5) == "12.5"
    assert server._trimFloat(0.1) == "0.1"


# ----- instrument threading -------------------------------------------------


def test_instrumentFromBody_defaults_to_lsstcam() -> None:
    """A body that doesn't say is an LSSTCam fetch — the default
    instrument is always LSSTCam."""
    assert server._instrumentFromBody({}) == "lsstcam"
    assert server._instrumentFromBody({"instrument": ""}) == "lsstcam"
    assert server._instrumentFromBody({"instrument": None}) == "lsstcam"


def test_instrumentFromBody_normalises_and_validates() -> None:
    assert server._instrumentFromBody({"instrument": "LATISS"}) == "latiss"
    with pytest.raises(ValueError):
        server._instrumentFromBody({"instrument": "hubble"})
    with pytest.raises(ValueError):
        server._instrumentFromBody({"instrument": 7})


def test_podBelongsToInstrument_rules() -> None:
    """Cross-instrument pods never belong; neutral pods always do; an
    unknown side keeps the pod rather than hiding work."""
    assert server._podBelongsToInstrument("LSSTCam", "lsstcam") is True
    assert server._podBelongsToInstrument("LATISS", "lsstcam") is False
    assert server._podBelongsToInstrument(None, "lsstcam") is True  # redis, squid, misc
    assert server._podBelongsToInstrument("LSSTCam", None) is True
    assert server._podBelongsToInstrument(None, None) is True


def _instrumentSummary(pod: str, instrument: str | None, expId: int) -> parse.PodSummary:
    return parse.PodSummary(
        pod=pod,
        group="sfm",
        instrument=instrument,
        ordinal=None,
        nLines=1,
        nWarn=0,
        nError=0,
        nTraceback=0,
        firstTs=None,
        lastTs=None,
        expIdsSeen={expId},
        events=[],
    )


def test_buildSummaryPayload_filters_pods_by_instrument(tmp_path: Path) -> None:
    """A LATISS view of id N must not attribute an LSSTCam pod's work —
    the same bare id names a different exposure on each instrument."""
    expId = 2026071100470
    tZero = dt.datetime(2026, 7, 12, 5, 42, 20, tzinfo=dt.timezone.utc)
    state = server.ServerState(
        cacheDir=tmp_path,
        cacheBytes=0,
        meta={},
        summaries=[
            _instrumentSummary("s-latiss-run-sfm-runner-1", "LATISS", expId),
            _instrumentSummary("s-lsstcam-run-sfm-runner-1", "LSSTCam", expId),
            _instrumentSummary("redis-0", None, expId),
        ],
        expId=expId,
        tZero=tZero,
        siteName="summit",
        instrument="latiss",
    )
    payload = server._buildSummaryPayload(state)
    assert payload["instrument"] == "latiss"
    assert {p["pod"] for p in payload["pods"]} == {"s-latiss-run-sfm-runner-1", "redis-0"}
    assert {p["pod"] for p in payload["podsAll"]} == {"s-latiss-run-sfm-runner-1", "redis-0"}


def test_buildSummaryPayload_without_instrument_keeps_every_pod(tmp_path: Path) -> None:
    """A state built before the instrument was known filters nothing —
    hiding work on an unknown pin would be worse than showing extra."""
    expId = 2026071100470
    state = server.ServerState(
        cacheDir=tmp_path,
        cacheBytes=0,
        meta={},
        summaries=[
            _instrumentSummary("s-latiss-run-sfm-runner-1", "LATISS", expId),
            _instrumentSummary("s-lsstcam-run-sfm-runner-1", "LSSTCam", expId),
        ],
        expId=expId,
        tZero=dt.datetime(2026, 7, 12, 5, 42, 20, tzinfo=dt.timezone.utc),
        siteName="summit",
    )
    payload = server._buildSummaryPayload(state)
    assert len(payload["pods"]) == 2


# ----- instrument pins through the resolution paths -------------------------


def _captureResolvePin(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Replace _resolveShutterClosesInto with a capture of its pin."""
    captured: dict = {}

    def fakeResolve(
        needIds: set[int],
        target: dict,
        infoTarget: dict,
        job: FetchJob,
        site: sites.Site,
        instrument: str | None = None,
    ) -> None:
        captured["needIds"] = set(needIds)
        captured["instrument"] = instrument

    monkeypatch.setattr(server, "_resolveShutterClosesInto", fakeResolve)
    return captured


def _tracebackSummary(expId: int) -> parse.PodSummary:
    s = _instrumentSummary("s-lsstcam-run-aos-worker-1", "LSSTCam", expId)
    s.tracebacks = [
        parse.TracebackRecord(
            pod=s.pod,
            t=dt.datetime(2026, 7, 12, 3, 0, tzinfo=dt.timezone.utc),
            expId=expId,
            excClass="RuntimeError",
            excMessage="boom",
            body="Traceback ...",
            reachedTerminator=True,
        )
    ]
    return s


def test_prefetchNightShutterCloses_pins_lsstcam(
    siteCatalog: FakeSiteCatalog, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """AOS runs on LSSTCam only, so every dataId in a night's logs is an
    LSSTCam id — the resolution must never wander to another table."""
    captured = _captureResolvePin(monkeypatch)
    state = server.NightState(
        cacheDir=tmp_path,
        cacheBytes=0,
        meta={},
        summaries=[],
        dayObs=20260711,
        startTime=dt.datetime(2026, 7, 11, 12, tzinfo=dt.timezone.utc),
        endTime=dt.datetime(2026, 7, 12, 12, tzinfo=dt.timezone.utc),
    )
    job, site = _prefetchJob(siteCatalog)
    server._prefetchNightShutterCloses(state, [_tracebackSummary(2026071100050)], job, site)
    assert captured["needIds"] == {2026071100050}
    assert captured["instrument"] == "lsstcam"


def test_prefetchRangeShutterCloses_pins_the_jobs_instrument(
    siteCatalog: FakeSiteCatalog, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A range is a run of ONE instrument's exposures; its server-side
    batch must resolve against that instrument's table only."""
    captured = _captureResolvePin(monkeypatch)
    t0 = dt.datetime(2026, 7, 12, 3, 0, tzinfo=dt.timezone.utc)
    state = server.RangeState(
        cacheDir=tmp_path,
        cacheBytes=0,
        meta={},
        summaries=[],
        startId=2026071100010,
        stopId=2026071100012,
        fromTime=t0,
        toTime=t0,
        instrument="latiss",
    )
    nightJob, site = _prefetchJob(siteCatalog)
    job = JobManager().createRangeJob(
        nightJob.spec, 2026071100010, 2026071100012, t0, t0, siteName="summit", instrument="latiss"
    )
    server._prefetchRangeShutterCloses(state, job, site)
    assert captured["instrument"] == "latiss"
    assert captured["needIds"] == {2026071100010, 2026071100011, 2026071100012}


def test_resolveShutterCloses_pin_reaches_cache_and_batch(
    siteCatalog: FakeSiteCatalog, tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pin governs BOTH halves of resolution: a colliding id already
    cached for both instruments must anchor to the pinned instrument's
    shutter close, and the ConsDB batch for misses must carry the pin."""
    collidingId = 2026071100408
    exposureTimes.storeCachedRecords(
        {collidingId: {"obs_end": "2026-07-12T03:58:52.091000", "instrument": "lsstcam"}},
        siteName="summit",
    )
    exposureTimes.storeCachedRecords(
        {collidingId: {"obs_end": "2026-07-12T04:58:03.354000", "instrument": "latiss"}},
        siteName="summit",
    )
    batchPins: list[str | None] = []

    def fakeBatch(
        dataIds: Iterable[int],
        token: str,
        *,
        consdbUrl: str,
        chunkSize: int = 500,
        instrument: str | None = None,
    ) -> dict[int, exposureTimes.ExposureRecord]:
        batchPins.append(instrument)
        return {}

    monkeypatch.setattr(exposureTimes, "queryExposureRecordBatch", fakeBatch)
    siteCatalog.writeSummitToken()

    target: dict[int, dt.datetime] = {}
    info: dict[int, exposureTimes.ExposureRecord] = {}
    job, site = _prefetchJob(siteCatalog)
    missId = 2026071100999  # not cached -> goes to the batch
    server._resolveShutterClosesInto({collidingId, missId}, target, info, job, site, instrument="latiss")

    # The cached hit anchored to the LATISS shutter close (TAI -37 s).
    assert target[collidingId] == dt.datetime(2026, 7, 12, 4, 57, 26, 354000, tzinfo=dt.timezone.utc)
    assert info[collidingId]["instrument"] == "latiss"
    assert batchPins == ["latiss"]


def test_resolveShutterCloses_pinned_batch_never_claims_the_bare_key(
    siteCatalog: FakeSiteCatalog, tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bare cache key is defined as the probe-order winner, and only
    writers that resolved the id that way may write it. A LATISS-pinned
    range prefetch resolving a colliding id must therefore store only the
    instrument key — clobbering the bare one would hand every later
    unqualified lookup (the night view's rebuild path included) the wrong
    exposure's shutter close."""
    collidingId = 2026071100408
    # The probe-order winner is already cached, as the poller would leave it.
    exposureTimes.storeCachedRecords(
        {
            collidingId: {
                "exposure_id": collidingId,
                "obs_end": "2026-07-12T03:58:52.091000",
                "instrument": "lsstcam",
            }
        },
        siteName="summit",
    )
    latissRec = {"exposure_id": collidingId, "obs_end": "2026-07-12T04:58:03.354000", "instrument": "latiss"}

    def fakeBatch(
        dataIds: Iterable[int],
        token: str,
        *,
        consdbUrl: str,
        chunkSize: int = 500,
        instrument: str | None = None,
    ) -> dict[int, exposureTimes.ExposureRecord]:
        return {collidingId: latissRec}

    monkeypatch.setattr(exposureTimes, "queryExposureRecordBatch", fakeBatch)
    siteCatalog.writeSummitToken()

    target: dict[int, dt.datetime] = {}
    info: dict[int, exposureTimes.ExposureRecord] = {}
    job, site = _prefetchJob(siteCatalog)
    # Nothing cached under latiss:<id>, so the id goes to the batch.
    server._resolveShutterClosesInto({collidingId}, target, info, job, site, instrument="latiss")

    # The LATISS answer landed under its own key…
    stored = exposureTimes.lookupCachedRecord(collidingId, siteName="summit", instrument="latiss")
    assert stored is not None and stored["instrument"] == "latiss"
    # …and the bare key still holds the probe-order winner.
    bare = exposureTimes.lookupCachedRecord(collidingId, siteName="summit")
    assert bare is not None and bare["instrument"] == "lsstcam"


def test_resolveShutterCloses_lsstcam_pin_still_writes_the_bare_key(
    siteCatalog: FakeSiteCatalog, tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The converse: an LSSTCam pin IS the probe-order answer, so the
    night prefetch keeps seeding bare keys for the home form."""
    missId = 2026071100999
    camRec = {"exposure_id": missId, "obs_end": "2026-07-12T03:58:52.091000", "instrument": "lsstcam"}

    def fakeBatch(
        dataIds: Iterable[int],
        token: str,
        *,
        consdbUrl: str,
        chunkSize: int = 500,
        instrument: str | None = None,
    ) -> dict[int, exposureTimes.ExposureRecord]:
        return {missId: camRec}

    monkeypatch.setattr(exposureTimes, "queryExposureRecordBatch", fakeBatch)
    siteCatalog.writeSummitToken()

    job, site = _prefetchJob(siteCatalog)
    target: dict[int, dt.datetime] = {}
    info: dict[int, exposureTimes.ExposureRecord] = {}
    server._resolveShutterClosesInto({missId}, target, info, job, site, instrument="lsstcam")

    bare = exposureTimes.lookupCachedRecord(missId, siteName="summit")
    assert bare is not None and bare["instrument"] == "lsstcam"


# ----- instrument on the cache-rebuild path ---------------------------------


def _awaitJob(job: FetchJob) -> None:
    with job.condition:
        job.condition.wait_for(job.isTerminal, timeout=30)
    assert job.status == "done", job.error


def _rebuildExposure(ctx: ServerContext, expId: int, instrument: str | None) -> ServerState | None:
    """Run the rebuild a deep link would start; ``None`` if there's nothing to rebuild."""
    job = server._startExposureRebuild(ctx, expId, instrument)
    if job is None:
        return None
    _awaitJob(job)
    with ctx.jobs.stateLock:
        return ctx.getExposureState(expId)


def _plantExposureCache(
    root: Path,
    expId: int,
    fromIso: str,
    toIso: str,
    cluster: str = "yagan",
    fetchedAt: str = "2026-07-12T06:00:00+00:00",
    instruments: tuple[str, ...] = ("lsstcam",),
) -> Path:
    import json as _json

    windowDir = root / cluster / "rapid-analysis" / "window-a"
    (windowDir / "pods").mkdir(parents=True)
    (windowDir / "_meta.json").write_text(
        _json.dumps(
            {
                "spec": {"fromIso": fromIso, "toIso": toIso},
                "fetched_at": fetchedAt,
                "pod_count": 0,
            }
        )
    )
    (windowDir / "_exposure_ids.txt").write_text("".join(f"{inst}:{expId}\n" for inst in instruments))
    return windowDir


def test_exposure_rebuild_refuses_a_window_that_misses_the_pinned_t0(
    siteCatalog: FakeSiteCatalog, tmpCacheRoot: Path
) -> None:
    """Being recorded under an instrument is not enough on its own: the
    pinned t0 must also fall inside the window, or the rebuild would dress
    the wrong logs up as this exposure. One window can legitimately be
    recorded for both instruments' exposures of an id (a wide enough
    window gets reused by both), which is what leaves this check the only
    thing standing between the two.
    """
    collidingId = 2026071100408
    # An LSSTCam window around its shutter close in UTC (obs_end is
    # TAI; -37 s puts t0 at 03:58:15.091 UTC).
    _plantExposureCache(
        tmpCacheRoot,
        collidingId,
        "2026-07-12T03:58:10.091000Z",
        "2026-07-12T04:03:15.091000Z",
        instruments=("lsstcam", "latiss"),
    )
    site = siteCatalog.catalog[0]
    exposureTimes.storeCachedRecords(
        {collidingId: {"obs_end": "2026-07-12T03:58:52.091000", "instrument": "lsstcam"}},
        siteName=site.name,
    )
    exposureTimes.storeCachedRecords(
        {collidingId: {"obs_end": "2026-07-12T04:58:03.354000", "instrument": "latiss"}},
        siteName=site.name,
    )
    ctx = _ctxWithSites(siteCatalog)
    # LATISS pin: its 04:58 t0 is outside the window on disk -> refuse.
    assert _rebuildExposure(ctx, collidingId, "latiss") is None
    # LSSTCam pin: t0 inside the window -> rebuilt, stamped with the pin.
    state = _rebuildExposure(ctx, collidingId, "lsstcam")
    assert state is not None
    assert state.instrument == "lsstcam"
    assert state.tZero == dt.datetime(2026, 7, 12, 3, 58, 15, 91000, tzinfo=dt.timezone.utc)


def test_exposure_rebuild_refuses_a_window_fetched_for_the_other_instrument(
    siteCatalog: FakeSiteCatalog, tmpCacheRoot: Path
) -> None:
    """The recorded pin rules a window out even when the t0 falls inside
    it. The pads are the user's to widen, and an hour-wide LSSTCam window
    swallows the LATISS twin's shutter close — at which point containment
    alone would hand LSSTCam's logs back as the LATISS exposure. What the
    fetch actually ran as is not a guess.
    """
    collidingId = 2026071100408
    _plantExposureCache(
        tmpCacheRoot,
        collidingId,
        "2026-07-12T03:58:10.091000Z",
        "2026-07-12T05:03:15.091000Z",  # widened: spans both instruments' t0
        instruments=("lsstcam",),
    )
    site = siteCatalog.catalog[0]
    exposureTimes.storeCachedRecords(
        {collidingId: {"obs_end": "2026-07-12T03:58:52.091000", "instrument": "lsstcam"}},
        siteName=site.name,
    )
    exposureTimes.storeCachedRecords(
        {collidingId: {"obs_end": "2026-07-12T04:58:03.354000", "instrument": "latiss"}},
        siteName=site.name,
    )
    ctx = _ctxWithSites(siteCatalog)
    assert _rebuildExposure(ctx, collidingId, "latiss") is None
    assert _rebuildExposure(ctx, collidingId, "lsstcam") is not None


# ----- instrument through the range per-exposure view -----------------------


def test_rangeExposurePayload_filters_pods_by_the_ranges_instrument(tmp_path: Path) -> None:
    expId = 2026071100010
    t0 = dt.datetime(2026, 7, 12, 3, 0, tzinfo=dt.timezone.utc)
    state = server.RangeState(
        cacheDir=tmp_path,
        cacheBytes=0,
        meta={},
        summaries=[
            _instrumentSummary("s-latiss-run-sfm-runner-1", "LATISS", expId),
            _instrumentSummary("s-lsstcam-run-sfm-runner-1", "LSSTCam", expId),
        ],
        startId=expId,
        stopId=expId + 2,
        fromTime=t0,
        toTime=t0,
        instrument="latiss",
    )
    state.shutterCloseByExpId[expId] = t0
    payload = server._buildRangeExposurePayload(state, expId)
    assert payload is not None
    assert payload["instrument"] == "latiss"
    assert {p["pod"] for p in payload["pods"]} == {"s-latiss-run-sfm-runner-1"}


def test_exposure_cache_lookup_picks_the_window_holding_this_t_zero(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch, siteCatalog: FakeSiteCatalog
) -> None:
    """A bare id is not unique: on a night both instruments observe, the
    same id names an exposure on each and both windows can be cached at
    once. Taking the newest and giving up if it doesn't fit made whichever
    deep link was opened second break the first — and re-fetching to
    repair it only swapped which one was broken."""
    ctx = ServerContext(jobs=JobManager(), sites=siteCatalog.catalog, siteName=siteCatalog.defaultName)
    expId = 2026071100445
    windows = {
        "lsstcam": (
            "2026-07-12T04:21:17.502000Z",
            "2026-07-12T04:26:22.502000Z",
            "2026-07-12T04:21:59.502000",
        ),
        "latiss": (
            "2026-07-12T05:24:48.895000Z",
            "2026-07-12T05:29:53.895000Z",
            "2026-07-12T05:25:30.895000",
        ),
    }
    for i, (instrument, (fromIso, toIso, obsEnd)) in enumerate(windows.items()):
        d = tmpCacheRoot / "yagan" / "rapid-analysis" / f"{fromIso}__{toIso}".replace(":", "")
        (d / "pods").mkdir(parents=True)
        (d / "_meta.json").write_text(
            json.dumps(
                {
                    "spec": {"fromIso": fromIso, "toIso": toIso, "podRegex": None},
                    "fetchSchemaVersion": fetchModule.CACHE_SCHEMA_VERSION,
                    # The LATISS window is the more recently fetched one.
                    "fetched_at": f"2026-07-12T0{i}:00:00+00:00",
                }
            )
        )
        (d / "_exposure_ids.txt").write_text(f"{instrument}:{expId}\n")
        exposureTimes.storeCachedRecord(
            expId,
            {"exposure_id": expId, "obs_end": obsEnd, "instrument": instrument},
            siteName="summit",
            bareKey=(instrument == "lsstcam"),
        )

    for instrument, (fromIso, _toIso, _obsEnd) in windows.items():
        state = _rebuildExposure(ctx, expId, instrument)
        assert state is not None, f"{instrument} deep link fell back to a re-fetch"
        assert state.cacheDir.name.startswith(fromIso.replace(":", "")[:17])
        assert state.instrument == instrument


def test_exposure_cache_lookup_tries_the_next_sites_window(
    tmpCacheRoot: Path, siteCatalog: FakeSiteCatalog
) -> None:
    """A laptop's cache can hold windows from both clusters, and only one
    site's exposure-time cache may know the id. The candidate with no
    record must be skipped, not treated as proof that none will resolve —
    giving up on the first miss broke the resolvable window behind it."""
    ctx = _ctxWithSites(siteCatalog)
    expId = 2026071100445
    # The manke window is the more recently fetched, so it is probed
    # first — and the bts exposure-time cache has no record at all.
    _plantExposureCache(
        tmpCacheRoot,
        expId,
        "2026-07-12T04:21:17.502000Z",
        "2026-07-12T04:26:22.502000Z",
        cluster="manke",
        fetchedAt="2026-07-12T07:00:00+00:00",
    )
    _plantExposureCache(
        tmpCacheRoot,
        expId,
        "2026-07-12T04:21:17.502000Z",
        "2026-07-12T04:26:22.502000Z",
        cluster="yagan",
        fetchedAt="2026-07-12T06:00:00+00:00",
    )
    exposureTimes.storeCachedRecord(
        expId,
        {"exposure_id": expId, "obs_end": "2026-07-12T04:21:59.502000", "instrument": "lsstcam"},
        siteName="summit",
    )

    state = _rebuildExposure(ctx, expId, "lsstcam")
    assert state is not None, "the resolvable yagan window was abandoned"
    assert state.siteName == "summit"


def test_night_rebuild_pins_shutter_lookups_to_lsstcam(
    tmpCacheRoot: Path, siteCatalog: FakeSiteCatalog
) -> None:
    """The rebuild resolves its shutter closes through
    _prefetchNightShutterCloses, and must pin them the same way: AOS is LSSTCam-only, and the bare
    key can legitimately hold the other instrument's record for a colliding
    id (probe order is evaluated at query time, and the LSSTCam row can
    land later). An unpinned rebuild would anchor the histograms an hour
    off."""
    dayObs = 20260711
    collidingId = 2026071100408
    cacheDir = tmpCacheRoot / "yagan" / "rapid-analysis" / "win" / "pods=__aos__"
    podsDir = cacheDir / "pods"
    podsDir.mkdir(parents=True)
    (cacheDir / "_meta.json").write_text(
        json.dumps(
            {
                "spec": {
                    "fromIso": "2026-07-11T12:00:00Z",
                    "toIso": "2026-07-12T12:00:00Z",
                    "podRegex": ".*aos.*",
                },
                "fetched_at": "2026-07-12T06:00:00+00:00",
                "pod_count": 1,
            }
        )
    )
    # One AOS worker whose traceback puts the colliding id into the set
    # of dataIds the night view needs a shutter close for.
    lines = [
        (
            "2026-07-12T03:59:00.000+00:00",
            "info",
            f"2026-07-12 03:59:00,000 worker fn INFO   Running pipeline for {collidingId} detector 191",
        ),
        ("2026-07-12T03:59:10.000+00:00", "error", "Traceback (most recent call last):"),
        ("2026-07-12T03:59:10.001+00:00", "error", "RuntimeError: bang"),
    ]
    with open(podsDir / "s-lsstcam-run-aos-worker-aosworkerset-2.jsonl", "w") as fh:
        for ts, level, raw in lines:
            fh.write(
                json.dumps({"timestamp": ts, "labels": {"detected_level": level}, "line": raw + "\n"}) + "\n"
            )
    # The bare key holds the LATISS record; the LSSTCam one is only under
    # its instrument key.
    exposureTimes.storeCachedRecords(
        {
            collidingId: {
                "exposure_id": collidingId,
                "obs_end": "2026-07-12T04:58:03.354000",
                "instrument": "latiss",
            }
        },
        siteName="summit",
    )
    exposureTimes.storeCachedRecords(
        {
            collidingId: {
                "exposure_id": collidingId,
                "obs_end": "2026-07-12T03:58:52.091000",
                "instrument": "lsstcam",
            }
        },
        siteName="summit",
        bareKey=False,
    )

    ctx = _ctxWithSites(siteCatalog)
    job = server._startNightRebuild(ctx, dayObs)
    assert job is not None
    _awaitJob(job)
    with ctx.jobs.stateLock:
        state = ctx.getNightState(dayObs)
    assert state is not None
    # Anchored to the LSSTCam shutter close (TAI -37 s), not the bare key's.
    assert state.shutterCloseByExpId[collidingId] == dt.datetime(
        2026, 7, 12, 3, 58, 15, 91000, tzinfo=dt.timezone.utc
    )


# ----- LRU eviction vs loaded states ---------------------------------------


def test_fetch_completion_evicts_loaded_states_for_LRU_removed_windows(
    siteCatalog: FakeSiteCatalog, tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A window LRU eviction removes must take its loaded state with it.

    Without this, a state held in memory over a deleted directory keeps
    serving its summary while every pod drilldown quietly comes back
    empty — iterPodLines treats the missing file as an empty one.
    """
    ctx = _ctxWithSites(siteCatalog)
    oldDir = tmpCacheRoot / "summit-cluster" / "ra" / "old-window"
    oldDir.mkdir(parents=True)
    staleState = server.ServerState(
        cacheDir=oldDir,
        cacheBytes=0,
        meta={},
        summaries=[],
        expId=2026052000001,
        tZero=dt.datetime(2026, 5, 20, 8, 46, tzinfo=dt.timezone.utc),
    )
    ctx.putExposureState(staleState)

    newDir = tmpCacheRoot / "summit-cluster" / "ra" / "new-window"
    (newDir / "pods").mkdir(parents=True)
    (newDir / "_meta.json").write_text("{}")
    monkeypatch.setattr(server, "evictToFit", lambda maxBytes, exempt=(), minFreeBytes=0: ([oldDir], 0))
    job = FetchJob(
        jobId="j1",
        spec=config.FetchSpec(
            lokiAddr="x",
            username="u",
            cluster="summit-cluster",
            namespace="ra",
            fromIso="2026-05-20T08:45:00Z",
            toIso="2026-05-20T08:50:00Z",
        ),
        siteName=siteCatalog.defaultName,
        instrument="lsstcam",
        expId=2026052000002,
        tZero=dt.datetime(2026, 5, 20, 8, 47, tzinfo=dt.timezone.utc),
    )
    job.cacheDir = newDir
    server._onFetchComplete(ctx)(job)
    # The evicted window's state is gone; the fresh fetch's state is in.
    assert ctx.getExposureState(2026052000001) is None
    assert ctx.getExposureState(2026052000002) is not None


def _plantEvictable(root: Path, name: str) -> Path:
    d = root / "yagan" / "rapid-analysis" / name
    (d / "pods").mkdir(parents=True)
    (d / "pods" / "p.jsonl").write_bytes(b"x" * 1000)
    (d / "_meta.json").write_text("{}")
    return d


def test_sweepCache_spares_what_jobs_and_the_live_poller_are_using(
    siteCatalog: FakeSiteCatalog, tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The janitor sweeps at any moment, not just as a job finishes with
    its own window. Whatever a running job is parsing, whatever a queued
    rebuild will read, and the nights the poller keeps (evicted, they'd
    just be pulled from Loki again) all have to survive it. A finished
    job's window is fair game, and so is a loaded view's: the view goes
    with it."""
    ctx = _ctxWithSites(siteCatalog)
    parsing = _plantEvictable(tmpCacheRoot, "parsing")
    rebuilding = _plantEvictable(tmpCacheRoot, "rebuilding")
    finished = _plantEvictable(tmpCacheRoot, "finished")
    lastNight = _plantEvictable(tmpCacheRoot, "last-night")
    loaded = _plantEvictable(tmpCacheRoot, "loaded")
    spec = config.FetchSpec(
        lokiAddr="x",
        username="u",
        cluster="yagan",
        namespace="rapid-analysis",
        fromIso="2026-05-20T08:45:00Z",
        toIso="2026-05-20T08:50:00Z",
    )
    tZero = dt.datetime(2026, 5, 20, 8, 46, tzinfo=dt.timezone.utc)
    running = ctx.jobs.createJob(spec, 2026052000001, tZero)
    running.status = "parsing"
    running.cacheDir = parsing
    queued = ctx.jobs.createJob(spec, 2026052000002, tZero)
    queued.rebuildFrom = rebuilding
    done = ctx.jobs.createJob(spec, 2026052000003, tZero)
    done.status = "done"
    done.cacheDir = finished
    ctx.live = type("Live", (), {"pinnedDirs": lambda self: [lastNight]})()
    ctx.putExposureState(
        ServerState(cacheDir=loaded, cacheBytes=0, meta={}, summaries=[], expId=2026052000009, tZero=tZero)
    )
    monkeypatch.setattr(server, "MAX_CACHE_BYTES", 0)
    server.sweepCache(ctx)
    assert parsing.exists() and rebuilding.exists() and lastNight.exists()
    assert not finished.exists() and not loaded.exists()
    assert ctx.getExposureState(2026052000009) is None


def test_serve_starts_the_cache_janitor(
    siteCatalog: FakeSiteCatalog, tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the janitor nothing evicts between fetches, and a live-mode
    deployment nobody is using fills its volume a night at a time."""
    ctx = _ctxWithSites(siteCatalog)
    started: list[Any] = []
    swept: list[server.ServerContext] = []

    class RecordingJanitor:
        def __init__(self, sweep: Any) -> None:
            self.sweep = sweep

        def start(self) -> None:
            started.append(self)

    class StopsAtOnce:
        def __init__(self, address: Any, handler: Any) -> None:
            pass

        def serve_forever(self) -> None:
            raise KeyboardInterrupt

        def server_close(self) -> None:
            pass

    monkeypatch.setattr(server, "CacheJanitor", RecordingJanitor)
    monkeypatch.setattr(server, "ThreadingHTTPServer", StopsAtOnce)
    monkeypatch.setattr(server, "checkLokiAccess", lambda *a: None)

    def recordingSweep(c: server.ServerContext, exempt: Iterable[Path] = ()) -> int:
        swept.append(c)
        return 0

    monkeypatch.setattr(server, "sweepCache", recordingSweep)
    server.serve("127.0.0.1", 0, ctx)
    assert len(started) == 1
    started[0].sweep()
    assert swept == [ctx]


def _plantAosNight(root: Path) -> Path:
    cacheDir = root / "yagan" / "rapid-analysis" / "win" / "pods=__aos__"
    (cacheDir / "pods").mkdir(parents=True)
    (cacheDir / "_meta.json").write_text(
        json.dumps(
            {
                "spec": {
                    "fromIso": "2026-07-11T12:00:00Z",
                    "toIso": "2026-07-12T12:00:00Z",
                    "podRegex": ".*aos.*",
                },
                "fetched_at": "2026-07-12T06:00:00+00:00",
                "pod_count": 0,
            }
        )
    )
    return cacheDir


def test_a_rebuild_stamps_its_window_before_the_job_claims_it(
    siteCatalog: FakeSiteCatalog, tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between finding the window and the job recording it as
    ``rebuildFrom``, nothing says the window is in use. The stamp does:
    an eviction pass reads it again just before removing anything."""
    cacheDir = _plantAosNight(tmpCacheRoot)
    ctx = _ctxWithSites(siteCatalog)
    stampedAtCreation: list[dt.datetime | None] = []
    realCreate = ctx.jobs.createNightJob

    def create(*args: Any, **kwargs: Any) -> FetchJob:
        stampedAtCreation.append(fetchModule.getCacheLastViewed(cacheDir))
        return realCreate(*args, **kwargs)

    monkeypatch.setattr(ctx.jobs, "createNightJob", create)
    monkeypatch.setattr(ctx.jobs, "startJob", lambda job, onComplete: job)
    job = server._startNightRebuild(ctx, 20260711)
    assert job is not None and job.rebuildFrom == cacheDir
    assert stampedAtCreation[0] is not None


def test_listing_and_rebuild_lookups_skip_a_window_deleted_mid_walk(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Eviction runs on its own thread, so a window can go between being
    listed and being looked inside. The admin listing and the rebuild
    lookups walk the same tree, and must skip it rather than answer 500."""
    cacheDir = _plantAosNight(tmpCacheRoot)
    gone = tmpCacheRoot / "yagan" / "rapid-analysis" / "gone"
    gone.mkdir()
    realIterdir = Path.iterdir

    def deletedMidWalk(self: Path) -> Any:
        if self == gone:
            raise FileNotFoundError(self)
        return realIterdir(self)

    monkeypatch.setattr(Path, "iterdir", deletedMidWalk)
    assert [d for d, _ in server._iterCompletedCaches(nightMode=True)] == [cacheDir]
    rows = server._listCacheWindows(fetchModule.cacheSizes(tmpCacheRoot)[1])
    assert [r["relPath"] for r in rows] == ["win/pods=__aos__"]


# ----- superseded "night so far" windows ------------------------------------


def _plantNightSlice(root: Path, fromIso: str, toIso: str, *, cluster: str = "yagan") -> Path:
    """A night-mode cache dir at the window path a real one would use."""
    windowDir = fetchModule.windowCachePath(
        cluster, "rapid-analysis", fromIso, toIso, config.NIGHT_AOS_POD_REGEX
    )
    (windowDir / "pods").mkdir(parents=True)
    (windowDir / "pods" / "s-lsstcam-run-aos-worker-1.jsonl").write_text("")
    (windowDir / "_meta.json").write_text(
        json.dumps(
            {
                "spec": {
                    "cluster": cluster,
                    "namespace": "rapid-analysis",
                    "fromIso": fromIso,
                    "toIso": toIso,
                    "podRegex": config.NIGHT_AOS_POD_REGEX,
                },
                "fetchSchemaVersion": fetchModule.CACHE_SCHEMA_VERSION,
                "fetched_at": f"2026-07-12T{toIso[11:13]}:00:00+00:00",
                "pod_count": 1,
            }
        )
    )
    fetchModule.markCacheViewed(windowDir)
    return windowDir


def _nightJob(cacheDir: Path, fromIso: str, toIso: str, siteName: str) -> FetchJob:
    """A finished night job whose *written* window is [fromIso, toIso).

    The requested window is always the whole night; the clamped one is
    what landed on disk, and only ``meta`` knows it.
    """
    job = FetchJob(
        jobId="n1",
        spec=config.FetchSpec(
            lokiAddr="x",
            username="u",
            cluster="yagan",
            namespace="rapid-analysis",
            fromIso="2026-07-11T12:00:00.000000Z",
            toIso="2026-07-12T12:00:00.000000Z",
            podRegex=config.NIGHT_AOS_POD_REGEX,
        ),
        siteName=siteName,
        kind="night",
        dayObs=20260711,
    )
    job.cacheDir = cacheDir
    job.meta = {
        "spec": {
            "cluster": "yagan",
            "namespace": "rapid-analysis",
            "fromIso": fromIso,
            "toIso": toIso,
            "podRegex": config.NIGHT_AOS_POD_REGEX,
        }
    }
    return job


NIGHT_START = "2026-07-11T12:00:00.000000Z"


def test_night_fetch_drops_the_night_so_far_windows_it_supersedes(
    siteCatalog: FakeSiteCatalog, tmpCacheRoot: Path
) -> None:
    """An in-progress night is served clamped to the watermark, so each
    fetch mints a new `[nightStart, watermark]` window and the previous
    one becomes a strict subset nothing will read again. Left alone they
    accumulate a few hundred MiB a click — and LRU reaches them *last*,
    because they are the freshest thing on disk, so the pass that
    eventually runs prefers yesterday's 9 GiB finalised night dir.
    """
    ctx = _ctxWithSites(siteCatalog)
    older = _plantNightSlice(tmpCacheRoot, NIGHT_START, "2026-07-11T20:00:00.000000Z")
    earlier = _plantNightSlice(tmpCacheRoot, NIGHT_START, "2026-07-11T18:00:00.000000Z")
    current = _plantNightSlice(tmpCacheRoot, NIGHT_START, "2026-07-11T22:00:00.000000Z")
    # A tab is sitting on one of the doomed windows.
    ctx.putNightState(
        server.NightState(
            cacheDir=older,
            cacheBytes=0,
            meta={},
            summaries=[],
            dayObs=20260711,
            startTime=config.dayObsStartUtc(20260711),
            endTime=config.dayObsEndUtc(20260711),
        )
    )

    job = _nightJob(current, NIGHT_START, "2026-07-11T22:00:00.000000Z", siteCatalog.defaultName)
    server._onFetchComplete(ctx)(job)

    assert current.exists()
    assert not older.exists() and not earlier.exists()
    # The stale window's own parent went with it, not just its pods= subdir.
    assert not older.parent.exists()
    # The tab's state was replaced rather than left pointing at a deleted
    # directory, which would serve a summary with empty pod drilldowns.
    state = ctx.getNightState(20260711)
    assert state is not None and state.cacheDir == current


def _plantSfmWindow(root: Path, fromIso: str, toIso: str, *, sliced: bool = True) -> Path:
    """An unfiltered window, by default a "night so far" cut from a live night dir."""
    windowDir = fetchModule.windowCachePath("yagan", "rapid-analysis", fromIso, toIso)
    (windowDir / "pods").mkdir(parents=True)
    (windowDir / "pods" / "s-lsstcam-run-sfm-runner-workerset-1.jsonl").write_text("")
    meta: dict = {
        "spec": {"cluster": "yagan", "namespace": "rapid-analysis", "fromIso": fromIso, "toIso": toIso},
        "fetchSchemaVersion": fetchModule.CACHE_SCHEMA_VERSION,
    }
    if sliced:
        meta["sliceSource"] = "/the/night/dir"
    (windowDir / "_meta.json").write_text(json.dumps(meta))
    return windowDir


def test_an_sfm_night_fetch_drops_only_the_night_so_far_windows_it_supersedes(
    siteCatalog: FakeSiteCatalog, tmpCacheRoot: Path
) -> None:
    """The SFM half is unfiltered, so its "night so far" slices are
    top-level windows, several GiB each on the summit, and the sweep only
    ever looked at nested ones. Top-level windows are also the night dirs
    themselves and every exposure and range window, none of which may go."""
    superseded = _plantSfmWindow(tmpCacheRoot, NIGHT_START, "2026-07-11T18:00:00.000000Z")
    current = _plantSfmWindow(tmpCacheRoot, NIGHT_START, "2026-07-11T22:00:00.000000Z")
    # A night dir: the poller's sidecar says so, finalised or not.
    nightDir = _plantSfmWindow(tmpCacheRoot, NIGHT_START, "2026-07-11T19:00:00.000000Z")
    (nightDir / fetchModule.LIVE_SIDECAR_NAME).write_text("{}")
    # An exposure, and a range, whose windows happen to start at noon.
    exposure = _plantSfmWindow(tmpCacheRoot, NIGHT_START, "2026-07-11T12:05:00.000000Z")
    fetchModule.addExposureToCache(exposure, 2026071100001, "lsstcam")
    rangeDir = _plantSfmWindow(tmpCacheRoot, NIGHT_START, "2026-07-11T13:00:00.000000Z")
    fetchModule.markCacheRange(rangeDir, 2026071100001, 2026071100009, instrument="lsstcam")
    # Fetched from Loki rather than cut from the night: not ours to judge.
    _plantSfmWindow(tmpCacheRoot, NIGHT_START, "2026-07-11T14:00:00.000000Z", sliced=False)
    # A superseded slice that an AOS night cache sits inside, which
    # deleting the window would take with it.
    holder = _plantSfmWindow(tmpCacheRoot, NIGHT_START, "2026-07-11T20:00:00.000000Z")
    nested = _plantNightSlice(tmpCacheRoot, NIGHT_START, "2026-07-11T20:00:00.000000Z")
    assert nested.parent == holder

    job = _nightJob(current, NIGHT_START, "2026-07-11T22:00:00.000000Z", siteCatalog.defaultName)
    job.spec = replace(job.spec, podRegex=None)
    job.nightView = config.NIGHT_VIEW_SFM
    job.meta["spec"]["podRegex"] = None
    assert server._supersededNightSlices(job) == [superseded]


def test_a_night_that_has_ended_is_only_rebuilt_whole(tmpCacheRoot: Path) -> None:
    """The "night so far" slices a night leaves behind are the newest AOS
    caches for its dayObs. While it is in progress the newest is the
    right rebuild source; after noon it is a truncated night, and a deep
    link would rebuild it as the night until someone fetched again."""
    start, end = config.dayObsStartUtc(20260711), config.dayObsEndUtc(20260711)
    clamped = _plantNightSlice(
        tmpCacheRoot, server._isoForLogcli(start), server._isoForLogcli(start + dt.timedelta(hours=3))
    )
    assert server._findNightCacheDir(20260711, "aos") is None, "a slice stood in for the whole night"
    whole = _plantNightSlice(tmpCacheRoot, server._isoForLogcli(start), server._isoForLogcli(end))
    assert server._findNightCacheDir(20260711, "aos") == whole
    assert clamped.exists()
    # Tonight's slices are still what a reload rebuilds.
    now = dt.datetime.now(dt.timezone.utc)
    tonight = config.currentDayObs(now)
    tonightStart = config.dayObsStartUtc(tonight)
    tonightSlice = _plantNightSlice(
        tmpCacheRoot,
        server._isoForLogcli(tonightStart),
        server._isoForLogcli(min(now, tonightStart + dt.timedelta(minutes=1))),
    )
    assert server._findNightCacheDir(tonight, "aos") == tonightSlice


def test_the_superseded_window_is_reclaimed_before_eviction_looks(
    siteCatalog: FakeSiteCatalog, tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ordering, which is the whole point of doing this here rather than
    leaving it to the LRU pass.

    These are bytes already known to be dead, and freeing them first is
    often the entire overage. A sweep that ran first would instead reach
    for the least-recently-viewed window — typically yesterday's
    finalised night dir, 9 GiB that cost minutes of Loki — and then this
    would free the redundant copy anyway, having paid for it.
    """
    ctx = _ctxWithSites(siteCatalog)
    stale = _plantNightSlice(tmpCacheRoot, NIGHT_START, "2026-07-11T18:00:00.000000Z")
    current = _plantNightSlice(tmpCacheRoot, NIGHT_START, "2026-07-11T22:00:00.000000Z")
    sawStale: list[bool] = []

    def recordingEvict(
        maxBytes: int, exempt: Iterable[Path] = (), minFreeBytes: int = 0
    ) -> tuple[list[Path], int]:
        sawStale.append(stale.exists())
        return [], 0

    monkeypatch.setattr(server, "evictToFit", recordingEvict)
    job = _nightJob(current, NIGHT_START, "2026-07-11T22:00:00.000000Z", siteCatalog.defaultName)
    server._onFetchComplete(ctx)(job)
    assert sawStale == [False], "eviction ran while the superseded window was still on disk"


def test_supersededNightSlices_tolerates_a_meta_without_a_window(tmp_path: Path) -> None:
    """A meta that can't say which window was written can't be reasoned
    about — return nothing rather than raising on the job thread, where
    the exception would surface as a failed fetch of a window that
    actually succeeded."""
    job = _nightJob(tmp_path, NIGHT_START, "2026-07-11T22:00:00.000000Z", "summit")
    job.meta = {}
    assert server._supersededNightSlices(job) == []
    job.meta = {"spec": {"fromIso": NIGHT_START, "toIso": None}}
    assert server._supersededNightSlices(job) == []


def test_night_fetch_keeps_windows_it_does_not_contain(
    siteCatalog: FakeSiteCatalog, tmpCacheRoot: Path
) -> None:
    """Only strict subsets go. A wider window still holds coverage this
    one doesn't — reachable when the watermark regresses (a cache wipe
    mid-night, or one tick of a newly-seen pod failing) — and another
    night, another site, or a different pod filter is simply not this
    night's business.
    """
    ctx = _ctxWithSites(siteCatalog)
    wider = _plantNightSlice(tmpCacheRoot, NIGHT_START, "2026-07-12T02:00:00.000000Z")
    otherNight = _plantNightSlice(tmpCacheRoot, "2026-07-10T12:00:00.000000Z", "2026-07-11T12:00:00.000000Z")
    otherSite = _plantNightSlice(tmpCacheRoot, NIGHT_START, "2026-07-11T18:00:00.000000Z", cluster="manke")
    current = _plantNightSlice(tmpCacheRoot, NIGHT_START, "2026-07-11T22:00:00.000000Z")
    # An exposure-mode window inside the night: all pods, no filter, and
    # nothing the AOS slice could stand in for.
    exposureWindow = fetchModule.windowCachePath(
        "yagan", "rapid-analysis", NIGHT_START, "2026-07-11T18:00:00.000000Z"
    )
    (exposureWindow / "pods").mkdir(parents=True)
    (exposureWindow / "_meta.json").write_text(
        json.dumps({"spec": {"fromIso": NIGHT_START, "toIso": "2026-07-11T18:00:00.000000Z"}})
    )

    job = _nightJob(current, NIGHT_START, "2026-07-11T22:00:00.000000Z", siteCatalog.defaultName)
    server._onFetchComplete(ctx)(job)

    for survivor in (wider, otherNight, otherSite, current, exposureWindow):
        assert survivor.exists(), survivor


def test_onFetchComplete_reports_parse_progress_per_pod(
    tmpCacheRoot: Path, siteCatalog: FakeSiteCatalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A summit night is ~a minute of parsing after the fetch. The job's
    progress stream says how far through it is, one event per pod, so the
    page shows movement rather than a full bar and nothing happening."""
    ctx = _ctxWithSites(siteCatalog)
    current = _plantNightSlice(tmpCacheRoot, NIGHT_START, "2026-07-11T22:00:00.000000Z")
    (current / "pods" / "s-lsstcam-run-aos-worker-2.jsonl").write_text("")
    monkeypatch.setattr(server, "_prefetchNightShutterCloses", lambda *a: None)
    job = _nightJob(current, NIGHT_START, "2026-07-11T22:00:00.000000Z", siteCatalog.defaultName)
    server._onFetchComplete(ctx)(job)
    parsed = [(e["i"], e["total"]) for e in job.events if e["type"] == "parsed"]
    assert parsed == [(1, 2), (2, 2)]


# ----- a window deleted under a loaded or loading view -----------------------

_OLDER_NIGHT = ("2026-07-10T12:00:00.000000Z", "2026-07-11T12:00:00.000000Z")


def _loadNightNestedInItsWindow(ctx: ServerContext, root: Path) -> Path:
    """Load the AOS half of an older night, cached where it really lives:
    nested in the night's own window dir. Returns that window dir."""
    nested = _plantNightSlice(root, *_OLDER_NIGHT)
    window = nested.parent
    (window / "pods").mkdir()
    (window / "_meta.json").write_text(json.dumps({"spec": {"fromIso": _OLDER_NIGHT[0]}}))
    with ctx.jobs.stateLock:
        ctx.putNightState(_makeNightState(20260710, cacheDir=nested))
    return window


def test_evicting_a_window_unloads_the_night_nested_in_it(
    tmpCacheRoot: Path, siteCatalog: FakeSiteCatalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A night-mode cache is ``<window>/pods=<slug>``. LRU eviction removes
    the window (viewing the nested cache never stamps it, so it looks
    cold) and reports only the window. The nested night stayed loaded
    over a directory that was gone: its summary still served, every pod
    drilldown and traceback from it empty."""
    ctx = _ctxWithSites(siteCatalog)
    window = _loadNightNestedInItsWindow(ctx, tmpCacheRoot)
    current = _plantNightSlice(tmpCacheRoot, NIGHT_START, "2026-07-11T22:00:00.000000Z")
    monkeypatch.setattr(server, "MAX_CACHE_BYTES", 1)
    monkeypatch.setattr(server, "_prefetchNightShutterCloses", lambda *a: None)
    job = _nightJob(current, NIGHT_START, "2026-07-11T22:00:00.000000Z", siteCatalog.defaultName)
    server._onFetchComplete(ctx)(job)
    assert not window.exists(), "the older night's window was not evicted"
    assert ctx.getNightState(20260710) is None
    assert ctx.getNightState(20260711) is not None


def test_deleting_a_window_unloads_the_night_nested_in_it(
    tmpCacheRoot: Path, siteCatalog: FakeSiteCatalog
) -> None:
    """The same from the admin page: deleting the window's row takes the
    night cache nested in it, so its loaded state has to go too."""
    ctx = _ctxWithSites(siteCatalog)
    window = _loadNightNestedInItsWindow(ctx, tmpCacheRoot)
    server._deleteCacheDir(ctx, window)
    assert not window.exists()
    assert ctx.getNightState(20260710) is None


def _exposureJob(cacheDir: Path, siteName: str) -> FetchJob:
    job = FetchJob(
        jobId="e1",
        spec=config.FetchSpec(
            lokiAddr="x",
            username="u",
            cluster="yagan",
            namespace="rapid-analysis",
            fromIso="2026-07-11T20:00:00.000000Z",
            toIso="2026-07-11T20:05:00.000000Z",
        ),
        siteName=siteName,
        instrument="lsstcam",
        expId=2026071100005,
        tZero=dt.datetime(2026, 7, 11, 20, 0, 30, tzinfo=dt.timezone.utc),
    )
    job.cacheDir = cacheDir
    return job


def _rangeJob(cacheDir: Path, siteName: str) -> FetchJob:
    job = _exposureJob(cacheDir, siteName)
    job.kind, job.expId, job.tZero = "range", None, None
    job.startId, job.stopId = 2026071100005, 2026071100006
    job.tZeroStart = dt.datetime(2026, 7, 11, 20, 0, 30, tzinfo=dt.timezone.utc)
    job.tZeroStop = dt.datetime(2026, 7, 11, 20, 1, 30, tzinfo=dt.timezone.utc)
    return job


@pytest.mark.parametrize("kind", ["exposure", "night", "range"])
def test_a_window_deleted_during_the_parse_fails_the_job(
    tmpCacheRoot: Path, siteCatalog: FakeSiteCatalog, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Parsing a summit night takes a minute, and another job's eviction
    pass or the admin page can remove the window meanwhile. The job used
    to publish what it had read by then, possibly no pods at all, as the
    view, with no error. It fails instead, saying why, and loads nothing."""
    import shutil

    ctx = _ctxWithSites(siteCatalog)
    cacheDir = _plantNightSlice(tmpCacheRoot, NIGHT_START, "2026-07-11T22:00:00.000000Z")
    job = {
        "exposure": _exposureJob(cacheDir, siteCatalog.defaultName),
        "range": _rangeJob(cacheDir, siteCatalog.defaultName),
        "night": _nightJob(cacheDir, NIGHT_START, "2026-07-11T22:00:00.000000Z", siteCatalog.defaultName),
    }[kind]

    def deletedMidParse(*_a: Any, **_kw: Any) -> list[parse.PodSummary]:
        shutil.rmtree(cacheDir)
        return []

    monkeypatch.setattr(server.parser, "summarizeAll", deletedMidParse)
    monkeypatch.setattr(server, "_prefetchNightShutterCloses", lambda *a: None)
    monkeypatch.setattr(server, "_prefetchRangeShutterCloses", lambda *a: None)
    with pytest.raises(RuntimeError, match="was deleted while it was being loaded"):
        server._onFetchComplete(ctx)(job)
    assert not ctx.exposureStates and not ctx.nightStates and not ctx.rangeStates


def test_a_live_night_not_yet_finalised_still_publishes(
    tmpCacheRoot: Path, siteCatalog: FakeSiteCatalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between its watermark reaching night end and finalisation, a live
    night dir is served as the night with no ``_meta.json`` of its own
    (see ``fetch._tryNightSlice``). Its sidecar is what says it is there."""
    ctx = _ctxWithSites(siteCatalog)
    nightDir = _plantNightSlice(tmpCacheRoot, NIGHT_START, "2026-07-12T12:00:00.000000Z")
    (nightDir / "_meta.json").unlink()
    (nightDir / fetchModule.LIVE_SIDECAR_NAME).write_text("{}")
    monkeypatch.setattr(server, "_prefetchNightShutterCloses", lambda *a: None)
    job = _nightJob(nightDir, NIGHT_START, "2026-07-12T12:00:00.000000Z", siteCatalog.defaultName)
    server._onFetchComplete(ctx)(job)
    assert ctx.getNightState(20260711) is not None


def test_a_state_published_while_its_window_is_being_deleted_is_dropped(
    tmpCacheRoot: Path, siteCatalog: FakeSiteCatalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delete evicts loaded states, then removes the files. A job can
    publish in between, its own check still finding the window on disk,
    so the delete evicts again once the files are gone."""
    import shutil

    ctx = _ctxWithSites(siteCatalog)
    cacheDir = _plantNightSlice(tmpCacheRoot, NIGHT_START, "2026-07-11T22:00:00.000000Z")
    realRmtree = shutil.rmtree

    def publishThenRemove(path: Any, *a: Any, **kw: Any) -> None:
        with ctx.jobs.stateLock:
            ctx.putNightState(_makeNightState(20260711, cacheDir=cacheDir))
        realRmtree(path, *a, **kw)

    monkeypatch.setattr(server.shutil, "rmtree", publishThenRemove)
    server._deleteCacheDir(ctx, cacheDir)
    assert not cacheDir.exists()
    assert ctx.getNightState(20260711) is None


# ----- the night's two views -----------------------------------------------


def test_nightViewFromBody_defaults_validates_and_normalises() -> None:
    assert server._nightViewFromBody({}) == "aos"
    assert server._nightViewFromBody({"view": None}) == "aos"
    assert server._nightViewFromBody({"view": "  SFM "}) == "sfm"
    with pytest.raises(ValueError, match="view must be one of"):
        server._nightViewFromBody({"view": "everything"})


def test_nightViewFromQuery_falls_back_rather_than_failing() -> None:
    """This rides beside a dayObs on read paths, where a 400 helps nobody.

    A body naming a bad view is a client bug worth reporting; a query
    string is something a person can type, and showing them the night
    they almost certainly meant beats an error page.
    """
    assert server._nightViewFromQuery({}) == "aos"
    assert server._nightViewFromQuery({"nightView": ["sfm"]}) == "sfm"
    assert server._nightViewFromQuery({"nightView": ["SFM"]}) == "sfm"
    assert server._nightViewFromQuery({"nightView": ["nonsense"]}) == "aos"


def test_nightPodFilter_is_None_for_aos_and_subtracts_for_sfm() -> None:
    """The AOS half re-filters nothing: Loki already did it.

    Testing every pod again would be a second implementation of the same
    rule, and the failure mode of two implementations is that they
    disagree without saying so.
    """
    assert server._nightPodFilter("aos") is None
    keep = server._nightPodFilter("sfm")
    assert keep is not None
    assert keep("s-lsstcam-run-sfm-runner-workerset-1")
    assert not keep("s-lsstcam-run-aos-worker-aosworkerset-1")


def test_buildNightSpecFromRequest_sfm_view_pushes_no_filter_to_loki(
    siteCatalog: FakeSiteCatalog,
) -> None:
    """LogQL (RE2) has no negative lookahead, so "not aos" cannot be a
    Loki filter at all — the SFM half fetches the night whole and
    partitions afterwards."""
    ctx = _ctxWithSites(siteCatalog)
    spec, _, dayObs, view = server._buildNightSpecFromRequest(ctx, {"dayObs": 20260521, "view": "sfm"})
    assert (view, dayObs) == ("sfm", 20260521)
    assert spec.podRegex is None
    # Same window either way: a dayObs is a dayObs.
    assert spec.fromIso.startswith("2026-05-21T12:00:00")
    assert spec.toIso.startswith("2026-05-22T12:00:00")


def test_buildNightSpecFromRequest_rejects_an_unknown_view(siteCatalog: FakeSiteCatalog) -> None:
    ctx = _ctxWithSites(siteCatalog)
    with pytest.raises(ValueError, match="view must be one of"):
        server._buildNightSpecFromRequest(ctx, {"dayObs": 20260521, "view": "sfmm"})


def test_both_night_views_of_one_dayObs_are_held_at_once(tmp_path: Path) -> None:
    """The two halves are different pods parsed from different windows.

    Keying the cache on dayObs alone — which is what it did before there
    were two — would mean opening one tab silently replaced the other's
    data with pods it never asked for.
    """
    ctx = server.ServerContext(jobs=JobManager())
    for view in ("aos", "sfm"):
        ctx.putNightState(
            server.NightState(
                cacheDir=tmp_path / view,
                cacheBytes=0,
                meta={},
                summaries=[],
                dayObs=20260813,
                startTime=config.dayObsStartUtc(20260813),
                endTime=config.dayObsEndUtc(20260813),
                view=view,
            )
        )
    assert len(ctx.nightStates) == 2
    aos = ctx.getNightState(20260813, "aos")
    sfm = ctx.getNightState(20260813, "sfm")
    assert aos is not None and sfm is not None
    assert aos.cacheDir != sfm.cacheDir
    # The default is the AOS half, which is what a bare dayObs has always
    # meant and what every existing deep link says.
    assert ctx.getNightState(20260813) is aos
    # Deleting one window drops only its own state.
    ctx.evictByCacheDir(tmp_path / "aos")
    assert ctx.getNightState(20260813, "aos") is None
    assert ctx.getNightState(20260813, "sfm") is sfm


def test_night_payload_carries_its_view(tmp_path: Path) -> None:
    state = server.NightState(
        cacheDir=tmp_path,
        cacheBytes=0,
        meta={},
        summaries=[],
        dayObs=20260813,
        startTime=config.dayObsStartUtc(20260813),
        endTime=config.dayObsEndUtc(20260813),
        view="sfm",
    )
    payload = server._buildNightPayload(state)
    assert payload["view"] == "sfm"
    assert payload["dayObs"] == 20260813


def test_the_sfm_night_omits_the_calcZernikes_histogram(tmp_path: Path) -> None:
    """calcZernikes is an AOS task. Drawing an empty chart for it on the
    SFM half would read as "it ran and produced nothing" rather than "not
    applicable here", so the payload leaves it out and the UI drops the
    card."""

    def state(view: str) -> server.NightState:
        return server.NightState(
            cacheDir=tmp_path,
            cacheBytes=0,
            meta={},
            summaries=[],
            dayObs=20260813,
            startTime=config.dayObsStartUtc(20260813),
            endTime=config.dayObsEndUtc(20260813),
            view=view,
        )

    aos = server._buildNightPayload(state("aos"))
    sfm = server._buildNightPayload(state("sfm"))
    assert aos["histograms"]["calcZernikesEnd"] is not None
    assert sfm["histograms"]["calcZernikesEnd"] is None
    # The first-task histogram means the same thing in both halves and
    # stays in both.
    assert aos["histograms"]["firstTaskStart"] is not None
    assert sfm["histograms"]["firstTaskStart"] is not None
