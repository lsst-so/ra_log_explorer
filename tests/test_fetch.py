"""Tests for `ra_log_explorer.fetch`."""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import logging
import shutil
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from ra_log_explorer import fetch
from ra_log_explorer.config import FetchSpec

# ----- humanBytes ---------------------------------------------------------


@pytest.mark.parametrize(
    "n,expected",
    [
        (0, "0.0 B"),
        (512, "512.0 B"),
        (1024, "1.0 KiB"),
        (1536, "1.5 KiB"),
        (1024 * 1024, "1.0 MiB"),
        (5 * 1024 * 1024 * 1024, "5.0 GiB"),
    ],
)
def test_humanBytes(n: int, expected: str) -> None:
    assert fetch.humanBytes(n).strip() == expected


# ----- _parseIso ----------------------------------------------------------


def test_parseIso_handles_z_suffix() -> None:
    t = fetch._parseIso("2026-05-20T08:45:39Z")
    assert t == dt.datetime(2026, 5, 20, 8, 45, 39, tzinfo=dt.timezone.utc)


def test_parseIso_handles_microseconds() -> None:
    t = fetch._parseIso("2026-05-20T08:45:39.267000Z")
    assert t == dt.datetime(2026, 5, 20, 8, 45, 39, 267000, tzinfo=dt.timezone.utc)


def test_parseIso_handles_explicit_offset() -> None:
    t = fetch._parseIso("2026-05-20T09:45:39+01:00")
    assert t == dt.datetime(2026, 5, 20, 8, 45, 39, tzinfo=dt.timezone.utc)


def test_parseIso_treats_naive_as_utc() -> None:
    t = fetch._parseIso("2026-05-20T08:45:39")
    assert t == dt.datetime(2026, 5, 20, 8, 45, 39, tzinfo=dt.timezone.utc)


# ----- findSupersetCache --------------------------------------------------


def _writeCache(
    root: Path, cluster: str, namespace: str, fromIso: str, toIso: str, *, partial: bool = False
) -> Path:
    fromSlug = fromIso.replace(":", "").replace(".", "_")
    toSlug = toIso.replace(":", "").replace(".", "_")
    d = root / cluster / namespace / f"{fromSlug}__{toSlug}"
    (d / "pods").mkdir(parents=True)
    (d / "_meta.json").write_text(
        json.dumps(
            {
                "spec": {
                    "lokiAddr": "x",
                    "username": "u",
                    "cluster": cluster,
                    "namespace": namespace,
                    "fromIso": fromIso,
                    "toIso": toIso,
                    "workers": 8,
                },
                "fetchSchemaVersion": fetch.CACHE_SCHEMA_VERSION,
                "pod_count": 0,
                "total_bytes": 0,
                "pod_bytes": {},
                "errors": {},
                "fetchComplete": True,
                "window_in_past": True,
                "fromCache": False,
                "cacheReuse": "none",
            }
        )
    )
    if partial:
        (d / fetch.PARTIAL_FLAG).write_text("")
    return d


def test_findSupersetCache_returns_None_when_no_cache(tmpCacheRoot: Path) -> None:
    assert (
        fetch.findSupersetCache("yagan", "rapid-analysis", "2026-05-20T08:46:00Z", "2026-05-20T08:46:30Z")
        is None
    )


def test_findSupersetCache_finds_strict_superset(tmpCacheRoot: Path) -> None:
    _writeCache(tmpCacheRoot, "yagan", "rapid-analysis", "2026-05-20T08:00:00Z", "2026-05-20T09:00:00Z")
    found = fetch.findSupersetCache("yagan", "rapid-analysis", "2026-05-20T08:30:00Z", "2026-05-20T08:35:00Z")
    assert found is not None


def test_findSupersetCache_accepts_exact_match_as_superset(tmpCacheRoot: Path) -> None:
    # An equal window is a (trivial) superset; the function returns it.
    d = _writeCache(tmpCacheRoot, "yagan", "rapid-analysis", "2026-05-20T08:00:00Z", "2026-05-20T08:05:00Z")
    found = fetch.findSupersetCache("yagan", "rapid-analysis", "2026-05-20T08:00:00Z", "2026-05-20T08:05:00Z")
    assert found == d


def test_findSupersetCache_returns_None_when_not_contained(tmpCacheRoot: Path) -> None:
    _writeCache(tmpCacheRoot, "yagan", "rapid-analysis", "2026-05-20T08:00:00Z", "2026-05-20T08:05:00Z")
    # Window straddles the cached one
    assert (
        fetch.findSupersetCache("yagan", "rapid-analysis", "2026-05-20T07:55:00Z", "2026-05-20T08:10:00Z")
        is None
    )


def test_findSupersetCache_skips_partial(tmpCacheRoot: Path) -> None:
    _writeCache(
        tmpCacheRoot,
        "yagan",
        "rapid-analysis",
        "2026-05-20T08:00:00Z",
        "2026-05-20T09:00:00Z",
        partial=True,
    )
    assert (
        fetch.findSupersetCache("yagan", "rapid-analysis", "2026-05-20T08:30:00Z", "2026-05-20T08:35:00Z")
        is None
    )


def test_findSupersetCache_skips_no_meta(tmpCacheRoot: Path) -> None:
    d = tmpCacheRoot / "yagan" / "rapid-analysis" / "weird-dir"
    d.mkdir(parents=True)
    assert (
        fetch.findSupersetCache("yagan", "rapid-analysis", "2026-05-20T08:30:00Z", "2026-05-20T08:35:00Z")
        is None
    )


def test_findSupersetCache_picks_smallest_superset(tmpCacheRoot: Path) -> None:
    # Bigger superset
    _writeCache(tmpCacheRoot, "yagan", "rapid-analysis", "2026-05-20T07:00:00Z", "2026-05-20T10:00:00Z")
    # Smaller (tighter) superset
    tight = _writeCache(
        tmpCacheRoot, "yagan", "rapid-analysis", "2026-05-20T08:00:00Z", "2026-05-20T09:00:00Z"
    )
    found = fetch.findSupersetCache("yagan", "rapid-analysis", "2026-05-20T08:30:00Z", "2026-05-20T08:35:00Z")
    assert found == tight


def test_findSupersetCache_handles_corrupt_meta(tmpCacheRoot: Path) -> None:
    d = tmpCacheRoot / "yagan" / "rapid-analysis" / "broken"
    (d / "pods").mkdir(parents=True)
    (d / "_meta.json").write_text("not valid json")
    assert (
        fetch.findSupersetCache("yagan", "rapid-analysis", "2026-05-20T08:00:00Z", "2026-05-20T08:01:00Z")
        is None
    )


def test_findSupersetCache_isolates_by_cluster_and_namespace(tmpCacheRoot: Path) -> None:
    _writeCache(tmpCacheRoot, "elsewhere", "rapid-analysis", "2026-05-20T07:00:00Z", "2026-05-20T10:00:00Z")
    _writeCache(tmpCacheRoot, "yagan", "other-ns", "2026-05-20T07:00:00Z", "2026-05-20T10:00:00Z")
    # Asked for yagan/rapid-analysis; the cached ones don't match either tuple.
    assert (
        fetch.findSupersetCache("yagan", "rapid-analysis", "2026-05-20T08:30:00Z", "2026-05-20T08:35:00Z")
        is None
    )


# ----- loadPodLogPath / cacheDuSizeBytes ----------------------------------


def test_loadPodLogPath(tmp_path: Path) -> None:
    assert fetch.loadPodLogPath(tmp_path, "some-pod") == tmp_path / "pods" / "some-pod.jsonl"


def test_cacheDuSizeBytes_sums_recursively(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "1.txt").write_text("hello")
    (tmp_path / "a" / "2.txt").write_text("worlds!")
    (tmp_path / "b.txt").write_text("x")
    assert fetch.cacheDuSizeBytes(tmp_path) == len("hello") + len("worlds!") + len("x")


def test_cacheDuSizeBytes_empty_tree(tmp_path: Path) -> None:
    (tmp_path / "empty").mkdir()
    assert fetch.cacheDuSizeBytes(tmp_path) == 0


# ----- addExposureToCache / getCacheExposureIds ---------------------------


def test_getCacheExposureIds_returns_empty_when_no_sidecar(tmp_path: Path) -> None:
    assert fetch.getCacheExposureIds(tmp_path) == []


def test_addExposureToCache_then_get_roundtrips(tmp_path: Path) -> None:
    fetch.addExposureToCache(tmp_path, 2026051900722, "lsstcam")
    assert fetch.getCacheExposureIds(tmp_path) == [("lsstcam", 2026051900722)]


def test_addExposureToCache_accumulates_distinct_ids_sorted(tmp_path: Path) -> None:
    # Same cache, multiple triggering dataIds (the superset-reuse case).
    fetch.addExposureToCache(tmp_path, 2026051900723, "lsstcam")
    fetch.addExposureToCache(tmp_path, 2026051900722, "lsstcam")
    fetch.addExposureToCache(tmp_path, 2026051900724, "lsstcam")
    assert fetch.getCacheExposureIds(tmp_path) == [
        ("lsstcam", 2026051900722),
        ("lsstcam", 2026051900723),
        ("lsstcam", 2026051900724),
    ]


def test_addExposureToCache_dedupes_repeated_ids(tmp_path: Path) -> None:
    fetch.addExposureToCache(tmp_path, 2026051900722, "lsstcam")
    fetch.addExposureToCache(tmp_path, 2026051900722, "lsstcam")
    fetch.addExposureToCache(tmp_path, 2026051900722, "lsstcam")
    assert fetch.getCacheExposureIds(tmp_path) == [("lsstcam", 2026051900722)]


def test_addExposureToCache_keeps_both_instruments_of_a_shared_id(tmp_path: Path) -> None:
    """A window wide enough to be reused by both instruments' exposures of
    one id holds two *different* exposures. Collapsing them to the bare id
    would drop one of them from the cache listing — and make the other's
    link the only way back into a window that holds both."""
    fetch.addExposureToCache(tmp_path, 2026051900722, "latiss")
    fetch.addExposureToCache(tmp_path, 2026051900722, "lsstcam")
    assert fetch.getCacheExposureIds(tmp_path) == [
        ("latiss", 2026051900722),
        ("lsstcam", 2026051900722),
    ]


def test_addExposureToCache_on_missing_dir_is_a_noop(tmp_path: Path) -> None:
    # No raise.
    fetch.addExposureToCache(tmp_path / "does-not-exist", 2026051900722, "lsstcam")


def test_getCacheExposureIds_skips_unqualified_lines(tmp_path: Path) -> None:
    """An entry that names no instrument names no exposure. Nothing
    tolerates one — the deploy-time schema flush is how an older
    sidecar's bare ids go away, not a reader that guesses at them."""
    (tmp_path / fetch.EXPOSURE_IDS_NAME).write_text(
        "2026051900722\nnot-a-number\nlatiss:nope\nlsstcam:2026051900723\n:2026051900724\n"
    )
    assert fetch.getCacheExposureIds(tmp_path) == [("lsstcam", 2026051900723)]


# ----- markCacheRange / getCacheRange -------------------------------------


def test_getCacheRange_returns_None_when_no_sidecar(tmp_path: Path) -> None:
    assert fetch.getCacheRange(tmp_path) is None


def test_markCacheRange_then_get_roundtrips(tmp_path: Path) -> None:
    """The pin the range was fetched under rides in the sidecar, so the
    rebuild path can resolve each in-range id against the right table."""
    fetch.markCacheRange(tmp_path, 2026051900722, 2026051900750, instrument="latiss")
    assert fetch.getCacheRange(tmp_path) == (2026051900722, 2026051900750)
    assert fetch.getCacheRangeInstrument(tmp_path) == "latiss"


def test_a_two_line_range_sidecar_is_not_a_range_cache(tmp_path: Path) -> None:
    """There is exactly one sidecar format — three lines. A two-line file
    (what an older build wrote) is malformed, not a degraded-but-usable
    range: this project keeps no backwards compatibility, and the
    CACHE_SCHEMA_VERSION flush means such files never survive a deploy."""
    (tmp_path / "_range.txt").write_text("2026051900722\n2026051900750\n")
    assert fetch.getCacheRange(tmp_path) is None
    assert fetch.getCacheRangeInstrument(tmp_path) is None


def test_markCacheRange_on_missing_dir_is_a_noop(tmp_path: Path) -> None:
    fetch.markCacheRange(tmp_path / "does-not-exist", 1, 2, instrument="lsstcam")  # no raise
    assert fetch.getCacheRange(tmp_path / "does-not-exist") is None


def test_getCacheRange_returns_None_on_malformed_sidecar(tmp_path: Path) -> None:
    (tmp_path / fetch.RANGE_NAME).write_text("only-one-line\n")
    assert fetch.getCacheRange(tmp_path) is None
    (tmp_path / fetch.RANGE_NAME).write_text("not-a-number\nalso-bad\nlsstcam\n")
    assert fetch.getCacheRange(tmp_path) is None


# ----- markCacheViewed / getCacheLastViewed -------------------------------


def test_markCacheViewed_writes_iso_timestamp(tmp_path: Path) -> None:
    fetch.markCacheViewed(tmp_path)
    p = tmp_path / fetch.LAST_VIEWED_NAME
    assert p.exists()
    # Should round-trip to a datetime via _parseIso (which the
    # getCacheLastViewed helper uses internally).
    assert fetch.getCacheLastViewed(tmp_path) is not None


def test_markCacheViewed_with_explicit_when(tmp_path: Path) -> None:
    when = dt.datetime(2026, 5, 21, 13, 0, 0, tzinfo=dt.timezone.utc)
    fetch.markCacheViewed(tmp_path, when=when)
    assert fetch.getCacheLastViewed(tmp_path) == when


def test_getCacheLastViewed_returns_None_when_missing(tmp_path: Path) -> None:
    assert fetch.getCacheLastViewed(tmp_path) is None


def test_getCacheLastViewed_returns_None_when_unparseable(tmp_path: Path) -> None:
    (tmp_path / fetch.LAST_VIEWED_NAME).write_text("not a timestamp")
    assert fetch.getCacheLastViewed(tmp_path) is None


def test_markCacheViewed_on_missing_dir_is_a_noop(tmp_path: Path) -> None:
    # No raise.
    fetch.markCacheViewed(tmp_path / "does-not-exist")


# ----- evictToFit ----------------------------------------------------------


def _plantWindowWithBody(
    root: Path,
    cluster: str,
    namespace: str,
    fromIso: str,
    toIso: str,
    bodyBytes: int,
    *,
    lastViewed: dt.datetime | None,
) -> Path:
    fromSlug = fromIso.replace(":", "").replace(".", "_")
    toSlug = toIso.replace(":", "").replace(".", "_")
    d = root / cluster / namespace / f"{fromSlug}__{toSlug}"
    (d / "pods").mkdir(parents=True)
    (d / "_meta.json").write_text(
        json.dumps(
            {
                "spec": {
                    "lokiAddr": "x",
                    "username": "u",
                    "cluster": cluster,
                    "namespace": namespace,
                    "fromIso": fromIso,
                    "toIso": toIso,
                    "workers": 8,
                },
                "fetchSchemaVersion": fetch.CACHE_SCHEMA_VERSION,
                "pod_count": 1,
                "total_bytes": bodyBytes,
                "pod_bytes": {},
                "errors": {},
                "fetchComplete": True,
                "window_in_past": True,
                "fromCache": False,
                "cacheReuse": "none",
            }
        )
    )
    (d / "pods" / "fake.jsonl").write_bytes(b"x" * bodyBytes)
    if lastViewed is not None:
        fetch.markCacheViewed(d, when=lastViewed)
    return d


def test_evictToFit_noop_when_under_limit(tmpCacheRoot: Path) -> None:
    _plantWindowWithBody(
        tmpCacheRoot,
        "yagan",
        "rapid-analysis",
        "2026-05-20T08:00:00Z",
        "2026-05-20T08:05:00Z",
        bodyBytes=1000,
        lastViewed=dt.datetime(2026, 5, 21, tzinfo=dt.timezone.utc),
    )
    removed, _ = fetch.evictToFit(maxBytes=10 * 1000)
    assert removed == []


def test_evictToFit_removes_oldest_until_under_limit(tmpCacheRoot: Path) -> None:
    base = dt.datetime(2026, 5, 21, tzinfo=dt.timezone.utc)
    a = _plantWindowWithBody(
        tmpCacheRoot,
        "yagan",
        "rapid-analysis",
        "2026-05-20T08:00:00Z",
        "2026-05-20T08:05:00Z",
        bodyBytes=2000,
        lastViewed=base - dt.timedelta(hours=2),  # oldest
    )
    b = _plantWindowWithBody(
        tmpCacheRoot,
        "yagan",
        "rapid-analysis",
        "2026-05-20T09:00:00Z",
        "2026-05-20T09:05:00Z",
        bodyBytes=2000,
        lastViewed=base - dt.timedelta(hours=1),
    )
    c = _plantWindowWithBody(
        tmpCacheRoot,
        "yagan",
        "rapid-analysis",
        "2026-05-20T10:00:00Z",
        "2026-05-20T10:05:00Z",
        bodyBytes=2000,
        lastViewed=base,  # newest
    )
    # Limit at 3000 bytes — we have ~6000 bytes total (3 caches × 2KB each
    # plus some meta), so eviction should drop the two oldest.
    removed, _ = fetch.evictToFit(maxBytes=3000)
    assert a in removed
    assert b in removed
    assert c not in removed
    assert not a.exists()
    assert c.exists()


def test_evictToFit_skips_exempt(tmpCacheRoot: Path) -> None:
    base = dt.datetime(2026, 5, 21, tzinfo=dt.timezone.utc)
    a = _plantWindowWithBody(
        tmpCacheRoot,
        "yagan",
        "rapid-analysis",
        "2026-05-20T08:00:00Z",
        "2026-05-20T08:05:00Z",
        bodyBytes=2000,
        lastViewed=base - dt.timedelta(hours=2),
    )
    b = _plantWindowWithBody(
        tmpCacheRoot,
        "yagan",
        "rapid-analysis",
        "2026-05-20T09:00:00Z",
        "2026-05-20T09:05:00Z",
        bodyBytes=2000,
        lastViewed=base - dt.timedelta(hours=1),
    )
    # Even though A is the LRU, the exempt set spares it. B gets the chop.
    removed, _ = fetch.evictToFit(maxBytes=3000, exempt=[a])
    assert a in [c for c in [a] if c.exists()]
    assert b in removed
    assert not b.exists()
    assert a.exists()


# ----- _run_logcli + listPods + _fetchOnePod (subprocess-mocked) ----------


class _FakeCompleted:
    """Stand-in for the ``subprocess.CompletedProcess`` we capture."""

    def __init__(self, stdout: bytes = b"", returncode: int = 0) -> None:
        self.stdout = stdout
        self.returncode = returncode


def _stubSpec() -> FetchSpec:
    return FetchSpec(
        lokiAddr="https://loki",
        username="u",
        cluster="yagan",
        namespace="rapid-analysis",
        fromIso="2026-05-20T08:00:00Z",
        toIso="2026-05-20T08:10:00Z",
    )


def test_run_logcli_includes_user_and_addr_in_cmd(monkeypatch: pytest.MonkeyPatch) -> None:
    """``_run_logcli`` must call the logcli binary with the connection flags
    threaded in, not via env vars that could leak.
    """
    captured: dict[str, list[str]] = {}

    def fakeRun(cmd: list[str], **kw: Any) -> _FakeCompleted:
        captured["cmd"] = list(cmd)
        return _FakeCompleted(stdout=b"hello")

    monkeypatch.setenv("LOKI_PASSWORD", "x")
    monkeypatch.setattr(fetch.subprocess, "run", fakeRun)
    out = fetch._run_logcli(_stubSpec(), ["series", '{cluster="yagan"}'])
    assert out == b"hello"
    assert captured["cmd"][0] == "logcli"
    assert "--username=u" in captured["cmd"]
    assert "--addr=https://loki" in captured["cmd"]
    assert captured["cmd"][-2:] == ["series", '{cluster="yagan"}']


def test_run_logcli_raises_when_LOKI_PASSWORD_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LOKI_PASSWORD", raising=False)
    with pytest.raises(fetch.FetchError, match="LOKI_PASSWORD"):
        fetch._run_logcli(_stubSpec(), ["series"])


def test_run_logcli_treats_a_blank_LOKI_PASSWORD_as_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deployed, the password comes from a VaultSecret marked optional so
    the pod starts before the secret exists — which means the variable
    can be present and empty. That has to produce the same actionable
    sentence as an absent one, not a bare logcli auth failure that reads
    like a Loki outage."""
    for blank in ("", "   "):
        monkeypatch.setenv("LOKI_PASSWORD", blank)
        with pytest.raises(fetch.FetchError, match="LOKI_PASSWORD"):
            fetch._run_logcli(_stubSpec(), ["series"])


def test_run_logcli_raises_FetchError_when_binary_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fakeRun(*_a: Any, **_kw: Any) -> _FakeCompleted:
        raise FileNotFoundError("logcli")

    monkeypatch.setenv("LOKI_PASSWORD", "x")
    monkeypatch.setattr(fetch.subprocess, "run", fakeRun)
    with pytest.raises(fetch.FetchError, match="not found on PATH"):
        fetch._run_logcli(_stubSpec(), ["series"])


def test_run_logcli_raises_FetchError_with_stderr_excerpt_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fakeRun(*_a: Any, **_kw: Any) -> _FakeCompleted:
        raise fetch.subprocess.CalledProcessError(
            returncode=1, cmd=["logcli"], output=b"", stderr=b"bad query: parse error\n"
        )

    monkeypatch.setenv("LOKI_PASSWORD", "x")
    monkeypatch.setattr(fetch.subprocess, "run", fakeRun)
    with pytest.raises(fetch.FetchError, match="bad query: parse error"):
        fetch._run_logcli(_stubSpec(), ["series"])


def test_run_logcli_raises_FetchError_on_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    def fakeRun(*_a: Any, **_kw: Any) -> _FakeCompleted:
        raise fetch.subprocess.TimeoutExpired(cmd=["logcli"], timeout=1.0)

    monkeypatch.setenv("LOKI_PASSWORD", "x")
    monkeypatch.setattr(fetch.subprocess, "run", fakeRun)
    with pytest.raises(fetch.FetchError, match="timed out"):
        fetch._run_logcli(_stubSpec(), ["series"])


def test_matcher_default_has_cluster_and_namespace_only() -> None:
    spec = _stubSpec()
    assert fetch._matcher(spec) == '{cluster="yagan",namespace="rapid-analysis"}'


def test_matcher_pins_pod_when_given() -> None:
    m = fetch._matcher(_stubSpec(), pod="s-lsstcam-run-sfm-runner-0")
    assert 'pod="s-lsstcam-run-sfm-runner-0"' in m


def test_matcher_uses_podRegex_when_set(monkeypatch: pytest.MonkeyPatch) -> None:
    from ra_log_explorer.config import FetchSpec

    spec = FetchSpec(
        lokiAddr="x",
        username="u",
        cluster="yagan",
        namespace="rapid-analysis",
        fromIso="x",
        toIso="y",
        podRegex=".*aos.*",
    )
    m = fetch._matcher(spec)
    assert 'pod=~".*aos.*"' in m


def test_listPods_parses_series_output(monkeypatch: pytest.MonkeyPatch) -> None:
    seriesOutput = (
        b'{cluster="yagan", namespace="rapid-analysis", pod="aos-worker-3"}\n'
        b'{cluster="yagan", namespace="rapid-analysis", pod="sfm-runner-1"}\n'
        b'{cluster="yagan", namespace="rapid-analysis", pod="aos-worker-3"}\n'
        # also a line with no `pod=` label — silently dropped.
        b'{cluster="yagan", namespace="rapid-analysis"}\n'
    )

    def fakeRunLogcli(*_a: Any, **_kw: Any) -> bytes:
        return seriesOutput

    monkeypatch.setattr(fetch, "_run_logcli", fakeRunLogcli)
    pods = fetch.listPods(_stubSpec())
    assert pods == ["aos-worker-3", "sfm-runner-1"]  # deduped + sorted


def test_listPods_handles_malformed_series_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    # An unterminated `pod="...` should be ignored, not crash.
    seriesOutput = (
        b"random garbage\n"
        b'{cluster="yagan", pod="ok-pod"}\n'
        b'{cluster="yagan", pod="\n'  # no closing quote on this line
    )

    def fakeRunLogcli(*_a: Any, **_kw: Any) -> bytes:
        return seriesOutput

    monkeypatch.setattr(fetch, "_run_logcli", fakeRunLogcli)
    pods = fetch.listPods(_stubSpec())
    assert pods == ["ok-pod"]


# ----- count_over_time oracle parsing -------------------------------------


def test_parseCountOutput_reads_vector_sample() -> None:
    out = b'{"metric":{},"value":[1748600000,"1717"]}\n'
    assert fetch._parseCountOutput(out) == 1717


def test_parseCountOutput_reads_pretty_printed_array() -> None:
    # The real shape logcli emits for `instant-query -o jsonl` on a metric
    # query: a pretty-printed JSON array of vector samples (NOT one per line).
    out = b"""[
  {
    "metric": {},
    "value": [
      1780203600,
      "44597"
    ]
  }
]"""
    assert fetch._parseCountOutput(out) == 44597


def test_parseCountOutput_sums_per_stream_samples() -> None:
    # A bare count_over_time (no sum) emits one sample per stream; we add them.
    out = (
        b'{"metric":{"detected_level":"info"},"value":[1,"100"]}\n'
        b'{"metric":{"detected_level":"warn"},"value":[1,"7"]}\n'
    )
    assert fetch._parseCountOutput(out) == 107


def test_parseCountOutput_returns_None_on_garbage() -> None:
    assert fetch._parseCountOutput(b"not json\n") is None
    assert fetch._parseCountOutput(b"") is None
    assert fetch._parseCountOutput(b'{"no":"value"}\n') is None


def test_countOverTime_builds_instant_query_and_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fakeRunLogcli(_spec: FetchSpec, extraArgs: list[str], **_kw: Any) -> bytes:
        captured["args"] = list(extraArgs)
        return b'{"metric":{},"value":[1,"42"]}\n'

    monkeypatch.setattr(fetch, "_run_logcli", fakeRunLogcli)
    fromT = dt.datetime(2026, 5, 20, 8, 0, 0, tzinfo=dt.timezone.utc)
    toT = dt.datetime(2026, 5, 20, 8, 0, 5, tzinfo=dt.timezone.utc)
    spec = _stubSpec()
    n = fetch._countOverTime(spec, fetch._matcher(spec, pod="pod-x"), fromT, toT)
    assert n == 42
    args = captured["args"]
    assert args[0] == "instant-query"
    assert "sum(count_over_time(" in args[1]
    assert 'pod="pod-x"' in args[1]
    # 5s window in ms (LogQL rejects ns/us), plus the 1ms superset pad.
    assert "[5001ms]" in args[1]
    assert any(a.startswith("--now=") for a in args)


def test_countOverTime_range_is_a_strict_superset_of_the_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The selector covers ``(to - range, to]`` but the fetch covers
    ``[from, to)``, and a zero count skips the chunk's fetch entirely — so
    the range must round *up* and pad, never truncate. A sub-ms fraction
    that ``round()`` would have discarded is the case that used to lose a
    line sitting on the window's left edge."""
    captured: dict[str, Any] = {}

    def fakeRunLogcli(_spec: FetchSpec, extraArgs: list[str], **_kw: Any) -> bytes:
        captured["args"] = list(extraArgs)
        return b'{"metric":{},"value":[1,"0"]}\n'

    monkeypatch.setattr(fetch, "_run_logcli", fakeRunLogcli)
    fromT = dt.datetime(2026, 5, 20, 8, 0, 0, tzinfo=dt.timezone.utc)
    # 2000.4 ms: round() gives 2000 (narrower than the window), ceil gives 2001.
    toT = fromT + dt.timedelta(microseconds=2_000_400)
    assert fetch._countOverTime(_stubSpec(), "pod-x", fromT, toT) == 0
    assert "[2002ms]" in captured["args"][1]


def test_countOverTime_treats_empty_window_as_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    """A zero-width (or inverted) window is empty by construction — no query,
    and no ``ceil(0) + 1`` turning it into a live 1ms range selector."""

    def boom(*_a: Any, **_kw: Any) -> bytes:
        raise AssertionError("should not query Loki for an empty window")

    monkeypatch.setattr(fetch, "_run_logcli", boom)
    t = dt.datetime(2026, 5, 20, 8, 0, 0, tzinfo=dt.timezone.utc)
    assert fetch._countOverTime(_stubSpec(), "p", t, t) == 0
    assert fetch._countOverTime(_stubSpec(), "p", t, t - dt.timedelta(seconds=1)) == 0


def test_countOverTime_returns_None_on_fetch_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: Any, **_kw: Any) -> bytes:
        raise fetch.FetchError("loki down")

    monkeypatch.setattr(fetch, "_run_logcli", boom)
    fromT = dt.datetime(2026, 5, 20, 8, 0, 0, tzinfo=dt.timezone.utc)
    toT = dt.datetime(2026, 5, 20, 8, 5, 0, tzinfo=dt.timezone.utc)
    assert fetch._countOverTime(_stubSpec(), "p", fromT, toT) is None


# ----- _queryWindowToFile -------------------------------------------------


def test_queryWindowToFile_batches_at_cap_and_counts_lines(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured: dict[str, Any] = {}

    def fakeRunLogcli(
        _spec: FetchSpec,
        extraArgs: list[str],
        timeout: float | None = None,
        stdoutPath: Path | None = None,
    ) -> bytes:
        captured["args"] = list(extraArgs)
        captured["timeout"] = timeout
        assert stdoutPath is not None
        stdoutPath.write_bytes(b'{"a":1}\n{"b":2}\n{"c":3}\n')
        return b""

    monkeypatch.setattr(fetch, "_run_logcli", fakeRunLogcli)
    out = tmp_path / "pod.jsonl"
    fromT = dt.datetime(2026, 5, 20, 8, 0, 0, tzinfo=dt.timezone.utc)
    toT = dt.datetime(2026, 5, 20, 8, 0, 5, tzinfo=dt.timezone.utc)
    got = fetch._queryWindowToFile(_stubSpec(), "pod-x", fromT, toT, out)
    assert got == 3
    args = captured["args"]
    # The batch size MUST equal the server cap (see SERVER_QUERY_CAP): the
    # single-batch trust check and the no-early-stop guarantee both hinge on
    # it. Forward + jsonl preserve order and labels for the parser.
    assert f"--batch={fetch.SERVER_QUERY_CAP}" in args
    assert "--limit=0" in args
    assert "--forward" in args
    assert "jsonl" in args
    assert captured["timeout"] == fetch.PER_POD_TIMEOUT_S


# ----- _fetchOnePod chunker -----------------------------------------------
#
# These drive the recursive count-presized fetch with the two cluster calls
# (count_over_time + the windowed query) replaced by an in-memory model of a
# pod's log stream, and SERVER_QUERY_CAP shrunk so the splitting logic runs
# on tiny line counts. The chunker's correctness rests on a single invariant:
# a window is trusted only when its single fetch returns < SERVER_QUERY_CAP
# lines (i.e. logcli didn't paginate, so #17270 couldn't fire).


class _FakeLoki:
    """In-memory pod log stream: a sorted list of event timestamps. Both the
    count oracle and the windowed query read from it, so they always agree."""

    def __init__(self, events: list[dt.datetime]) -> None:
        self.events = sorted(events)
        self.countCalls: list[tuple[dt.datetime, dt.datetime]] = []
        self.queryCalls: list[tuple[dt.datetime, dt.datetime]] = []

    def _inWindow(self, fromT: dt.datetime, toT: dt.datetime) -> int:
        return sum(1 for t in self.events if fromT <= t < toT)

    def count(self, _spec: FetchSpec, _pod: str, fromT: dt.datetime, toT: dt.datetime) -> int | None:
        self.countCalls.append((fromT, toT))
        return self._inWindow(fromT, toT)

    def query(self, _spec: FetchSpec, _pod: str, fromT: dt.datetime, toT: dt.datetime, outPath: Path) -> int:
        self.queryCalls.append((fromT, toT))
        n = self._inWindow(fromT, toT)
        with open(outPath, "wb") as fh:
            for i in range(n):
                fh.write(b'{"i":%d}\n' % i)
        return n


def _evenEvents(fromT: dt.datetime, toT: dt.datetime, n: int) -> list[dt.datetime]:
    span = (toT - fromT).total_seconds()
    return [fromT + dt.timedelta(seconds=span * (i + 0.5) / n) for i in range(n)]


def _countFileLines(path: Path) -> int:
    return path.read_bytes().count(b"\n")


def _installFakeLoki(monkeypatch: pytest.MonkeyPatch, fl: _FakeLoki, cap: int = 10, target: int = 8) -> None:
    monkeypatch.setattr(fetch, "_countOverTime", fl.count)
    monkeypatch.setattr(fetch, "_queryWindowToFile", fl.query)
    monkeypatch.setattr(fetch, "SERVER_QUERY_CAP", cap)
    monkeypatch.setattr(fetch, "CHUNK_TARGET_LINES", target)


def test_fetchOnePod_single_shot_when_under_cap(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    spec = _stubSpec()
    fromT, toT = fetch._parseIso(spec.fromIso), fetch._parseIso(spec.toIso)
    fl = _FakeLoki(_evenEvents(fromT, toT, 6))  # 6 < cap(10)
    _installFakeLoki(monkeypatch, fl)
    out = tmp_path / "pod.jsonl"
    res = fetch._fetchOnePod(spec, "pod-x", out)
    assert res.complete is True
    assert res.lines == 6
    assert res.expected == 6
    assert _countFileLines(out) == 6
    # One window, fetched once — no splitting.
    assert len(fl.queryCalls) == 1


def test_fetchOnePod_splits_when_count_exceeds_cap_and_loses_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    spec = _stubSpec()
    fromT, toT = fetch._parseIso(spec.fromIso), fetch._parseIso(spec.toIso)
    fl = _FakeLoki(_evenEvents(fromT, toT, 30))  # 30 >> cap(10)
    _installFakeLoki(monkeypatch, fl)
    out = tmp_path / "pod.jsonl"
    res = fetch._fetchOnePod(spec, "pod-x", out)
    assert res.complete is True
    # Every line preserved across the split — the whole point.
    assert res.lines == 30
    assert _countFileLines(out) == 30
    # The big window was presized away, never fetched whole: every *fetched*
    # window came back under the cap.
    for fromW, toW in fl.queryCalls:
        assert fl._inWindow(fromW, toW) < fetch.SERVER_QUERY_CAP


def test_fetchOnePod_blind_bisects_when_count_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """With the oracle dark (count returns None) correctness must still hold:
    the got<cap self-check drives the splitting on its own."""
    spec = _stubSpec()
    fromT, toT = fetch._parseIso(spec.fromIso), fetch._parseIso(spec.toIso)
    fl = _FakeLoki(_evenEvents(fromT, toT, 25))
    _installFakeLoki(monkeypatch, fl)
    monkeypatch.setattr(fetch, "_countOverTime", lambda *_a, **_k: None)
    out = tmp_path / "pod.jsonl"
    res = fetch._fetchOnePod(spec, "pod-x", out)
    assert res.complete is True
    assert res.lines == 25
    assert _countFileLines(out) == 25
    assert res.expected is None  # oracle was dark


def test_fetchOnePod_empty_window_skips_the_query(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    spec = _stubSpec()
    fl = _FakeLoki([])  # no events anywhere
    _installFakeLoki(monkeypatch, fl)
    out = tmp_path / "pod.jsonl"
    res = fetch._fetchOnePod(spec, "pod-x", out)
    assert res.complete is True
    assert res.lines == 0
    assert fl.queryCalls == []  # oracle said 0 — never hit the query path
    assert out.read_bytes() == b""


def test_fetchOnePod_flags_incomplete_at_split_floor(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A burst denser than one batch within MIN_SPLIT_S can't be fetched
    losslessly; we keep what we got but flag the pod rather than lie."""
    spec = FetchSpec(
        lokiAddr="https://loki",
        username="u",
        cluster="yagan",
        namespace="rapid-analysis",
        fromIso="2026-05-20T08:00:00.000000Z",
        toIso="2026-05-20T08:00:01.000000Z",  # exactly MIN_SPLIT_S wide
    )
    fromT, toT = fetch._parseIso(spec.fromIso), fetch._parseIso(spec.toIso)
    fl = _FakeLoki(_evenEvents(fromT, toT, 12))  # 12 >= cap(10) in a 1s span
    _installFakeLoki(monkeypatch, fl)
    monkeypatch.setattr(fetch, "MIN_SPLIT_S", 1.0)
    out = tmp_path / "pod.jsonl"
    res = fetch._fetchOnePod(spec, "pod-x", out)
    assert res.complete is False
    assert res.reason  # carries a human-readable why
    # Best-effort: we still keep the lines we did pull rather than dropping all.
    assert res.lines == 12


def test_fetchOnePod_flags_a_burst_found_only_after_splitting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The split floor is usually reached several splits into a wide
    window. The one burst that can't be split must still mark the whole
    pod incomplete (the flag the incomplete-fetch banner and the CLI
    warning read), while every other line of the window still arrives."""
    spec = _stubSpec()
    fromT, toT = fetch._parseIso(spec.fromIso), fetch._parseIso(spec.toIso)
    burstAt = fromT + (toT - fromT) / 3
    burst = _evenEvents(burstAt, burstAt + dt.timedelta(milliseconds=1), 12)  # 12 >= cap(10) in 1 ms
    fl = _FakeLoki(_evenEvents(fromT, toT, 20) + burst)
    _installFakeLoki(monkeypatch, fl)
    out = tmp_path / "pod.jsonl"
    res = fetch._fetchOnePod(spec, "pod-x", out)
    assert res.complete is False
    assert "can't be split finer" in res.reason
    assert res.lines == _countFileLines(out) == 32
    assert len(fl.queryCalls) > 2, "the burst should only have been found by splitting"


def test_run_logcli_streams_stdout_to_file_when_stdoutPath_given(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    out = tmp_path / "x.jsonl"

    def fakeRun(cmd: list[str], **kw: Any) -> _FakeCompleted:
        # Streaming mode passes an open file handle as stdout=; emulate
        # logcli writing to it.
        kw["stdout"].write(b"line1\nline2\n")
        return _FakeCompleted(returncode=0)

    monkeypatch.setenv("LOKI_PASSWORD", "x")
    monkeypatch.setattr(fetch.subprocess, "run", fakeRun)
    ret = fetch._run_logcli(_stubSpec(), ["query"], stdoutPath=out)
    assert ret == b""
    assert out.read_bytes() == b"line1\nline2\n"


def test_fetchAll_happy_path_invokes_listPods_and_fetchOnePod(
    monkeypatch: pytest.MonkeyPatch, tmpCacheRoot: Path
) -> None:
    """End-to-end happy path with subprocess fully mocked: listPods returns
    two pods, ``_fetchOnePod`` writes a tiny payload for each, and
    ``fetchAll`` returns a meta block containing both."""

    def fakeListPods(_spec: FetchSpec) -> list[str]:
        return ["aos-0", "sfm-0"]

    fetched: list[str] = []

    def fakeFetchOne(_spec: FetchSpec, pod: str, outPath: Path) -> fetch._PodFetch:
        body = f'{{"pod":"{pod}"}}\n'.encode()
        outPath.write_bytes(body)
        fetched.append(pod)
        return fetch._PodFetch(pod=pod, nbytes=len(body), lines=1, expected=1, complete=True, reason="")

    # Force `windowInPast` false-positive to trigger a fresh fetch
    # (window is well in the past relative to "now").
    monkeypatch.setattr(fetch, "listPods", fakeListPods)
    monkeypatch.setattr(fetch, "_fetchOnePod", fakeFetchOne)
    spec = _stubSpec()
    cacheDir, meta = fetch.fetchAll(spec)
    assert sorted(fetched) == ["aos-0", "sfm-0"]
    assert meta["pod_count"] == 2
    assert set(meta["pod_bytes"]) == {"aos-0", "sfm-0"}
    assert meta["fromCache"] is False
    assert meta["cacheReuse"] == "none"
    # Files actually landed in the cacheDir/pods subdir.
    assert (cacheDir / "pods" / "aos-0.jsonl").exists()
    assert (cacheDir / "pods" / "sfm-0.jsonl").exists()
    # Partial flag was cleared at the end of a successful run.
    assert not (cacheDir / fetch.PARTIAL_FLAG).exists()


def test_fetchAll_collects_per_pod_errors_without_bailing(
    monkeypatch: pytest.MonkeyPatch, tmpCacheRoot: Path
) -> None:
    """One pod failing shouldn't fail the whole fetch — errors are
    captured per-pod in the meta block."""

    def fakeListPods(_spec: FetchSpec) -> list[str]:
        return ["ok-pod", "bad-pod"]

    def fakeFetchOne(_spec: FetchSpec, pod: str, outPath: Path) -> fetch._PodFetch:
        if pod == "bad-pod":
            raise fetch.FetchError("simulated")
        outPath.write_bytes(b"{}\n")
        return fetch._PodFetch(pod=pod, nbytes=3, lines=1, expected=1, complete=True, reason="")

    monkeypatch.setattr(fetch, "listPods", fakeListPods)
    monkeypatch.setattr(fetch, "_fetchOnePod", fakeFetchOne)
    _, meta = fetch.fetchAll(_stubSpec())
    assert "bad-pod" in meta["errors"]
    assert "simulated" in meta["errors"]["bad-pod"]
    assert meta["pod_bytes"]["bad-pod"] == 0
    assert meta["pod_bytes"]["ok-pod"] == 3


def test_fetchAll_progress_callback_fires_per_pod(
    monkeypatch: pytest.MonkeyPatch, tmpCacheRoot: Path
) -> None:
    def fakeListPods(_spec: FetchSpec) -> list[str]:
        return ["a", "b", "c"]

    def fakeFetchOne(_spec: FetchSpec, pod: str, outPath: Path) -> fetch._PodFetch:
        outPath.write_bytes(b"x")
        return fetch._PodFetch(pod=pod, nbytes=1, lines=1, expected=1, complete=True, reason="")

    seen: list[tuple[str, int, int]] = []

    def progress(pod: str, i: int, total: int) -> None:
        seen.append((pod, i, total))

    monkeypatch.setattr(fetch, "listPods", fakeListPods)
    monkeypatch.setattr(fetch, "_fetchOnePod", fakeFetchOne)
    fetch.fetchAll(_stubSpec(), progress=progress)
    assert len(seen) == 3
    # Final tick's index == total.
    assert seen[-1][1] == 3 and seen[-1][2] == 3


def test_fetchAll_reuses_superset_when_no_exact_match(
    monkeypatch: pytest.MonkeyPatch, tmpCacheRoot: Path
) -> None:
    """If we ask for [B, C] and the cache has [A, D] with A<B<C<D, we
    should reuse the wider window rather than firing a fresh fetch."""
    # Plant a superset cache covering an hour-long window.
    superset = fetch.ensureWindowCacheDir(
        "yagan", "rapid-analysis", "2026-05-20T08:00:00Z", "2026-05-20T09:00:00Z"
    )
    (superset / "_meta.json").write_text(
        json.dumps(
            {
                "spec": {
                    "lokiAddr": "x",
                    "username": "u",
                    "cluster": "yagan",
                    "namespace": "rapid-analysis",
                    "fromIso": "2026-05-20T08:00:00Z",
                    "toIso": "2026-05-20T09:00:00Z",
                    "workers": 8,
                    "podRegex": None,
                },
                "fetchSchemaVersion": fetch.CACHE_SCHEMA_VERSION,
                "pod_count": 1,
                "total_bytes": 0,
                "pod_bytes": {},
                "errors": {},
                "fetchComplete": True,
                "window_in_past": True,
                "fromCache": False,
                "cacheReuse": "none",
            }
        )
    )
    from ra_log_explorer.config import FetchSpec

    requestedSpec = FetchSpec(
        lokiAddr="x",
        username="u",
        cluster="yagan",
        namespace="rapid-analysis",
        fromIso="2026-05-20T08:30:00Z",  # narrower window, fully inside superset
        toIso="2026-05-20T08:35:00Z",
    )

    def shouldNotBeCalled(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("listPods/fetchOnePod called despite superset hit")

    monkeypatch.setattr(fetch, "listPods", shouldNotBeCalled)
    monkeypatch.setattr(fetch, "_fetchOnePod", shouldNotBeCalled)
    out, meta = fetch.fetchAll(requestedSpec)
    assert out == superset
    assert meta["cacheReuse"] == "superset"
    assert meta["fromCache"] is True
    assert meta["cacheReusePath"].endswith(superset.name)


def test_fetchAll_returns_exact_cache_hit_without_fetching(
    monkeypatch: pytest.MonkeyPatch, tmpCacheRoot: Path
) -> None:
    """When an exact-spec cache already exists for a past window, no new
    fetch is started."""
    spec = _stubSpec()
    cacheDir = fetch.ensureWindowCacheDir(spec.cluster, spec.namespace, spec.fromIso, spec.toIso)
    (cacheDir / "_meta.json").write_text(
        json.dumps(
            {
                "spec": dt_asdict(spec),
                "fetchSchemaVersion": fetch.CACHE_SCHEMA_VERSION,
                "pod_count": 1,
                "total_bytes": 0,
                "errors": {},
            },
        )
    )

    def shouldNotBeCalled(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("listPods/fetchOnePod called even though cache exists")

    monkeypatch.setattr(fetch, "listPods", shouldNotBeCalled)
    monkeypatch.setattr(fetch, "_fetchOnePod", shouldNotBeCalled)
    out, meta = fetch.fetchAll(spec)
    assert out == cacheDir
    assert meta["cacheReuse"] == "exact"
    assert meta["fromCache"] is True


def test_fetchAll_refetches_when_cache_schema_outdated(
    monkeypatch: pytest.MonkeyPatch, tmpCacheRoot: Path
) -> None:
    """A cache written by an older fetch schema (no ``fetchSchemaVersion``)
    may be truncated, so it must NOT be re-served — we re-fetch instead.
    This is what keeps a stale v1 (50k-capped) night out of the UI."""
    spec = _stubSpec()
    cacheDir = fetch.ensureWindowCacheDir(spec.cluster, spec.namespace, spec.fromIso, spec.toIso)
    # v1-style meta: note the absent fetchSchemaVersion field.
    (cacheDir / "_meta.json").write_text(
        json.dumps({"spec": dt_asdict(spec), "pod_count": 1, "total_bytes": 0, "errors": {}})
    )

    refetched: list[bool] = []

    def fakeListPods(_spec: FetchSpec) -> list[str]:
        refetched.append(True)
        return []

    monkeypatch.setattr(fetch, "listPods", fakeListPods)
    _, meta = fetch.fetchAll(spec)
    assert refetched == [True], "outdated cache must be re-fetched, not re-served"
    assert meta["cacheReuse"] == "none"
    assert meta["fetchSchemaVersion"] == fetch.CACHE_SCHEMA_VERSION


def test_fetchAll_refetches_when_the_cached_meta_is_corrupt(
    monkeypatch: pytest.MonkeyPatch, tmpCacheRoot: Path
) -> None:
    """An unparseable ``_meta.json`` means "no usable cache", exactly as
    a missing one does.

    Every other reader already treats it that way. Letting the exact-hit
    path raise instead would turn one truncated file — a full disk, a
    killed writer — into a 500 on every future request for that window,
    recoverable only by finding and deleting the directory by hand.
    """
    spec = _stubSpec()
    cacheDir = fetch.ensureWindowCacheDir(spec.cluster, spec.namespace, spec.fromIso, spec.toIso)
    (cacheDir / "_meta.json").write_text('{"spec": {"fromIso": "2026-')  # truncated mid-write

    refetched: list[bool] = []

    def fakeListPods(_spec: FetchSpec) -> list[str]:
        refetched.append(True)
        return []

    monkeypatch.setattr(fetch, "listPods", fakeListPods)
    _, meta = fetch.fetchAll(spec)
    assert refetched == [True]
    assert meta["cacheReuse"] == "none"
    assert meta["fetchSchemaVersion"] == fetch.CACHE_SCHEMA_VERSION


def test_fetchAll_marks_complete_when_all_pods_succeed(
    monkeypatch: pytest.MonkeyPatch, tmpCacheRoot: Path
) -> None:
    def fakeListPods(_spec: FetchSpec) -> list[str]:
        return ["a", "b"]

    def fakeFetchOne(_spec: FetchSpec, pod: str, outPath: Path) -> fetch._PodFetch:
        outPath.write_bytes(b"x")
        return fetch._PodFetch(pod=pod, nbytes=1, lines=1, expected=1, complete=True, reason="")

    monkeypatch.setattr(fetch, "listPods", fakeListPods)
    monkeypatch.setattr(fetch, "_fetchOnePod", fakeFetchOne)
    _, meta = fetch.fetchAll(_stubSpec())
    assert meta["fetchComplete"] is True
    assert meta["errors"] == {}
    assert meta["incomplete_pods"] == {}
    assert meta["pod_lines"] == {"a": 1, "b": 1}
    assert meta["pod_expected"] == {"a": 1, "b": 1}
    assert meta["fetchSchemaVersion"] == fetch.CACHE_SCHEMA_VERSION


def test_fetchAll_marks_incomplete_when_a_pod_cannot_be_reconciled(
    monkeypatch: pytest.MonkeyPatch, tmpCacheRoot: Path
) -> None:
    """A pod whose chunks couldn't be proven lossless (soft shortfall, not a
    hard logcli error) lands in ``incomplete_pods`` and makes the whole
    fetch incomplete — even though no exception was raised."""

    def fakeListPods(_spec: FetchSpec) -> list[str]:
        return ["good", "lossy"]

    def fakeFetchOne(_spec: FetchSpec, pod: str, outPath: Path) -> fetch._PodFetch:
        outPath.write_bytes(b"{}\n")
        if pod == "lossy":
            return fetch._PodFetch(
                pod=pod, nbytes=3, lines=1, expected=99, complete=False, reason="burst too dense"
            )
        return fetch._PodFetch(pod=pod, nbytes=3, lines=1, expected=1, complete=True, reason="")

    monkeypatch.setattr(fetch, "listPods", fakeListPods)
    monkeypatch.setattr(fetch, "_fetchOnePod", fakeFetchOne)
    _, meta = fetch.fetchAll(_stubSpec())
    assert meta["errors"] == {}  # nothing hard-failed
    assert meta["incomplete_pods"] == {"lossy": "burst too dense"}
    assert meta["fetchComplete"] is False
    assert meta["pod_expected"]["lossy"] == 99


def test_fetchAll_marks_incomplete_and_keeps_partial_bytes_on_pod_error(
    monkeypatch: pytest.MonkeyPatch, tmpCacheRoot: Path
) -> None:
    """A streamed pod query that dies mid-download leaves a partial file.
    We keep it (and count its bytes) but flag the pod errored and the
    whole fetch incomplete — the signal the UI/CLI shout about."""

    def fakeListPods(_spec: FetchSpec) -> list[str]:
        return ["bad"]

    def fakeFetchOne(_spec: FetchSpec, pod: str, outPath: Path) -> tuple[str, int]:
        outPath.write_bytes(b"partial\n")  # streamed some bytes...
        raise fetch.FetchError("logcli timed out")  # ...then died

    monkeypatch.setattr(fetch, "listPods", fakeListPods)
    monkeypatch.setattr(fetch, "_fetchOnePod", fakeFetchOne)
    cacheDir, meta = fetch.fetchAll(_stubSpec())
    assert "bad" in meta["errors"]
    assert meta["fetchComplete"] is False
    assert meta["pod_bytes"]["bad"] == len(b"partial\n")
    assert (cacheDir / "pods" / "bad.jsonl").read_bytes() == b"partial\n"


def dt_asdict(spec: FetchSpec) -> dict[str, Any]:
    """Small shim so the cache _meta.json round-trips."""
    from dataclasses import asdict

    return asdict(spec)


def test_findSupersetCache_does_not_match_across_podRegex(tmpCacheRoot: Path) -> None:
    """An exposure-mode cache (podRegex=None) must NOT be a valid superset
    for a night-mode (podRegex set) fetch, and vice versa. The on-disk pod
    sets are different — pretending they aren't would silently serve up
    incomplete or unrelated data.
    """
    # Plant an unfiltered (exposure-mode) cache covering an hour.
    _writeCache(
        tmpCacheRoot,
        "yagan",
        "rapid-analysis",
        "2026-05-20T08:00:00Z",
        "2026-05-20T09:00:00Z",
    )
    # Ask for a night-mode fetch (.*aos.*) within that hour — must miss.
    assert (
        fetch.findSupersetCache(
            "yagan",
            "rapid-analysis",
            "2026-05-20T08:30:00Z",
            "2026-05-20T08:35:00Z",
            podRegex=".*aos.*",
        )
        is None
    )


def test_findSupersetCache_matches_filtered_to_filtered(tmpCacheRoot: Path) -> None:
    """A night-mode cache (podRegex=X) is a valid superset for another
    night-mode request with the same regex, but only nests one level
    deeper than the exposure-mode layout — make sure the discovery
    walker actually reaches it.
    """
    fromIso, toIso = "2026-05-20T07:00:00Z", "2026-05-20T10:00:00Z"
    fromSlug = fromIso.replace(":", "").replace(".", "_")
    toSlug = toIso.replace(":", "").replace(".", "_")
    # Mirror the on-disk layout: <root>/<cluster>/<ns>/<window>/pods=<slug>/
    nightDir = tmpCacheRoot / "yagan" / "rapid-analysis" / f"{fromSlug}__{toSlug}" / "pods=_aos_"
    (nightDir / "pods").mkdir(parents=True)
    (nightDir / "_meta.json").write_text(
        json.dumps(
            {
                "spec": {
                    "lokiAddr": "x",
                    "username": "u",
                    "cluster": "yagan",
                    "namespace": "rapid-analysis",
                    "fromIso": fromIso,
                    "toIso": toIso,
                    "workers": 8,
                    "podRegex": ".*aos.*",
                },
                "fetchSchemaVersion": fetch.CACHE_SCHEMA_VERSION,
                "pod_count": 1,
                "total_bytes": 0,
                "pod_bytes": {},
                "errors": {},
                "fetchComplete": True,
                "window_in_past": True,
                "fromCache": False,
                "cacheReuse": "none",
            }
        )
    )
    found = fetch.findSupersetCache(
        "yagan", "rapid-analysis", "2026-05-20T08:30:00Z", "2026-05-20T08:35:00Z", podRegex=".*aos.*"
    )
    assert found == nightDir


def test_fetchAll_refetches_when_window_extends_into_future(
    monkeypatch: pytest.MonkeyPatch, tmpCacheRoot: Path
) -> None:
    """If the requested window's end is in the future, we must NOT serve
    the cache — a snapshot from earlier would miss every line that lands
    between cache time and "now". This is the safety net for night-mode
    runs against the current dayObs."""
    spec = FetchSpec(
        lokiAddr="x",
        username="u",
        cluster="yagan",
        namespace="rapid-analysis",
        # toIso 100 years in the future ⇒ window_in_past=False ⇒ refetch.
        fromIso="2026-05-20T08:00:00Z",
        toIso="2126-05-20T09:00:00Z",
    )
    # Plant a complete-looking cache at the same location.
    cacheDir = fetch.ensureWindowCacheDir(spec.cluster, spec.namespace, spec.fromIso, spec.toIso)
    (cacheDir / "_meta.json").write_text(
        json.dumps({"spec": dt_asdict(spec), "pod_count": 5, "total_bytes": 0, "errors": {}})
    )

    listPodsCalled: list[bool] = []

    def fakeListPods(_spec: FetchSpec) -> list[str]:
        listPodsCalled.append(True)
        return []

    monkeypatch.setattr(fetch, "listPods", fakeListPods)
    fetch.fetchAll(spec)
    assert listPodsCalled == [True], "fetchAll must refetch when the window ends in the future"


def test_fetchAll_writes_partial_flag_while_running(
    monkeypatch: pytest.MonkeyPatch, tmpCacheRoot: Path
) -> None:
    """The `.partial` flag is the only signal that a cache dir was
    interrupted mid-fetch. listPods runs first, fetchAll writes
    `.partial` before then; we observe it from inside listPods to pin
    the ordering."""
    spec = _stubSpec()
    partialSeen: list[bool] = []

    def fakeListPods(_spec: FetchSpec) -> list[str]:
        # By now, fetchAll has already written `.partial`.
        cacheDir = fetch.windowCachePath(_spec.cluster, _spec.namespace, _spec.fromIso, _spec.toIso)
        partialSeen.append((cacheDir / fetch.PARTIAL_FLAG).exists())
        return []

    monkeypatch.setattr(fetch, "listPods", fakeListPods)
    fetch.fetchAll(spec)
    assert partialSeen == [True]
    # And the flag is gone after a successful run.
    cacheDir = fetch.windowCachePath(spec.cluster, spec.namespace, spec.fromIso, spec.toIso)
    assert not (cacheDir / fetch.PARTIAL_FLAG).exists()


def test_evictToFit_handles_nested_night_caches(tmpCacheRoot: Path) -> None:
    """Night-mode caches live at <root>/<cluster>/<ns>/<window>/pods=<slug>/.
    The LRU walker must find and evict them — otherwise the cache grows
    forever in night-mode use, which defeats the size cap entirely.
    """
    base = dt.datetime(2026, 5, 21, tzinfo=dt.timezone.utc)
    windowOuter = tmpCacheRoot / "yagan" / "rapid-analysis" / "win-x"
    nightInner = windowOuter / "pods=_aos_"
    (nightInner / "pods").mkdir(parents=True)
    (nightInner / "_meta.json").write_text(
        json.dumps(
            {
                "spec": {
                    "lokiAddr": "x",
                    "username": "u",
                    "cluster": "yagan",
                    "namespace": "rapid-analysis",
                    "fromIso": "2026-05-20T08:00:00Z",
                    "toIso": "2026-05-20T08:05:00Z",
                    "workers": 8,
                    "podRegex": ".*aos.*",
                },
                "pod_count": 1,
                "total_bytes": 0,
                "pod_bytes": {},
                "errors": {},
                "window_in_past": True,
                "fromCache": False,
                "cacheReuse": "none",
            }
        )
    )
    (nightInner / "pods" / "fake.jsonl").write_bytes(b"x" * 5000)
    fetch.markCacheViewed(nightInner, when=base - dt.timedelta(days=1))
    removed, _ = fetch.evictToFit(maxBytes=1000)
    # The night cache was the only thing on disk; it must be the one
    # that got evicted.
    assert nightInner in removed
    assert not nightInner.exists()


def test_evictToFit_prunes_empty_parent_dirs(tmpCacheRoot: Path) -> None:
    """When the only cache under a (cluster, ns) tree is evicted, the
    empty parent directories should be pruned too — otherwise the
    cache root accumulates empty cluster/ns scaffolding forever.
    """
    base = dt.datetime(2026, 5, 21, tzinfo=dt.timezone.utc)
    d = _plantWindowWithBody(
        tmpCacheRoot,
        "yagan",
        "rapid-analysis",
        "2026-05-20T08:00:00Z",
        "2026-05-20T08:05:00Z",
        bodyBytes=5000,
        lastViewed=base - dt.timedelta(days=1),
    )
    removed, _ = fetch.evictToFit(maxBytes=0)  # evict everything
    assert d in removed
    # The cluster/ namespace/ scaffolding should also be gone.
    assert not (tmpCacheRoot / "yagan" / "rapid-analysis").exists()
    assert not (tmpCacheRoot / "yagan").exists()
    # The root itself stays so subsequent fetches still work.
    assert tmpCacheRoot.exists()


def test_evictToFit_prunes_empty_window_parent_for_night_cache(tmpCacheRoot: Path) -> None:
    """A night cache lives at ``<root>/<cluster>/<ns>/<window>/pods=<slug>/``.
    When evicted, the now-empty ``<window>/`` and the ``<cluster>/<ns>/``
    scaffolding should also be pruned.
    """
    import json as _json

    base = dt.datetime(2026, 5, 21, tzinfo=dt.timezone.utc)
    windowOuter = tmpCacheRoot / "yagan" / "rapid-analysis" / "win-x"
    nightInner = windowOuter / "pods=__aos__"
    (nightInner / "pods").mkdir(parents=True)
    (nightInner / "_meta.json").write_text(
        _json.dumps(
            {
                "spec": {
                    "lokiAddr": "x",
                    "username": "u",
                    "cluster": "yagan",
                    "namespace": "rapid-analysis",
                    "fromIso": "2026-05-20T08:00:00Z",
                    "toIso": "2026-05-20T08:05:00Z",
                    "workers": 8,
                    "podRegex": ".*aos.*",
                },
                "pod_count": 1,
                "total_bytes": 0,
                "pod_bytes": {},
                "errors": {},
                "window_in_past": True,
                "fromCache": False,
                "cacheReuse": "none",
            }
        )
    )
    (nightInner / "pods" / "fake.jsonl").write_bytes(b"x" * 5000)
    fetch.markCacheViewed(nightInner, when=base - dt.timedelta(days=1))
    fetch.evictToFit(maxBytes=0)
    # The pods=<slug> inner dir gets removed first; then the outer
    # window dir is empty, so it goes too; then the namespace dir;
    # then the cluster dir.
    assert not nightInner.exists()
    assert not windowOuter.exists()


def test_cacheSizes_reports_the_total_and_each_window_in_one_walk(tmpCacheRoot: Path) -> None:
    """A window's size includes the night caches nested in it, which are
    also sized on their own; files outside any window (the exposure-time
    records) count towards the total only."""
    w = tmpCacheRoot / "yagan" / "rapid-analysis" / "win-a"
    (w / "pods").mkdir(parents=True)
    (w / "pods" / "a.jsonl").write_bytes(b"x" * 100)
    (w / "pods=__aos__" / "pods").mkdir(parents=True)
    (w / "pods=__aos__" / "pods" / "b.jsonl").write_bytes(b"x" * 40)
    (tmpCacheRoot / "exposure-times" / "summit").mkdir(parents=True)
    (tmpCacheRoot / "exposure-times" / "summit" / "20260520.json").write_bytes(b"{}  ")
    total, sizes = fetch.cacheSizes(tmpCacheRoot)
    assert total == 144
    assert sizes[w] == 140
    assert sizes[w / "pods=__aos__"] == 40
    assert fetch.cacheDuSizeBytes(w) == 140


def test_evictToFit_counts_a_nested_night_cache_once(tmpCacheRoot: Path) -> None:
    """Evicting a night cache shrinks the window it is nested in, so a
    later decision about that window sees its remaining size and the
    sweep stops as soon as the cache fits."""
    base = dt.datetime(2026, 5, 21, tzinfo=dt.timezone.utc)
    outer = _plantWindowWithBody(
        tmpCacheRoot,
        "yagan",
        "rapid-analysis",
        "2026-05-20T08:00:00Z",
        "2026-05-20T09:00:00Z",
        1000,
        lastViewed=base - dt.timedelta(days=1),
    )
    inner = outer / "pods=__aos__"
    (inner / "pods").mkdir(parents=True)
    (inner / "_meta.json").write_text(json.dumps({"spec": {"podRegex": ".*aos.*"}}))
    (inner / "pods" / "fake.jsonl").write_bytes(b"x" * 3000)
    fetch.markCacheViewed(inner, when=base - dt.timedelta(days=2))
    removed, total = fetch.evictToFit(maxBytes=2000)
    assert removed == [inner]
    assert outer.exists()
    assert total == fetch.cacheDuSizeBytes(tmpCacheRoot) <= 2000


def test_evictToFit_spares_the_window_an_exempt_cache_is_nested_in(tmpCacheRoot: Path) -> None:
    """A night-mode cache lives inside its night's window dir. With only
    the cache itself exempt, a sweep that reached that window first took
    the just-fetched night cache with it, and the job went on to parse an
    empty directory and publish a night of no pods."""
    base = dt.datetime(2026, 5, 21, tzinfo=dt.timezone.utc)
    outer = _plantWindowWithBody(
        tmpCacheRoot,
        "yagan",
        "rapid-analysis",
        "2026-05-20T12:00:00Z",
        "2026-05-21T12:00:00Z",
        3000,
        lastViewed=base - dt.timedelta(days=1),
    )
    inner = outer / "pods=__aos__"
    (inner / "pods").mkdir(parents=True)
    (inner / "_meta.json").write_text(json.dumps({"spec": {"podRegex": ".*aos.*"}}))
    (inner / "pods" / "fake.jsonl").write_bytes(b"x" * 100)
    fetch.markCacheViewed(inner, when=base)
    other = _plantWindowWithBody(
        tmpCacheRoot,
        "yagan",
        "rapid-analysis",
        "2026-05-20T08:00:00Z",
        "2026-05-20T08:05:00Z",
        2000,
        lastViewed=base - dt.timedelta(hours=1),
    )
    removed, _ = fetch.evictToFit(maxBytes=1000, exempt=[inner])
    assert removed == [other]
    assert inner.exists() and outer.exists()


def _plantNestedNightCache(window: Path, bodyBytes: int, lastViewed: dt.datetime) -> Path:
    """A night-mode cache nested in ``window``, as the AOS half of a night is."""
    inner = window / "pods=__aos__"
    (inner / "pods").mkdir(parents=True)
    (inner / "_meta.json").write_text(json.dumps({"spec": {"podRegex": ".*aos.*"}}))
    (inner / "pods" / "fake.jsonl").write_bytes(b"x" * bodyBytes)
    fetch.markCacheViewed(inner, when=lastViewed)
    return inner


_EVICT_BASE = dt.datetime(2026, 5, 21, tzinfo=dt.timezone.utc)


def _plantNightWindow(root: Path, bodyBytes: int, lastViewed: dt.datetime) -> Path:
    return _plantWindowWithBody(
        root,
        "yagan",
        "rapid-analysis",
        "2026-05-20T12:00:00Z",
        "2026-05-21T12:00:00Z",
        bodyBytes,
        lastViewed=lastViewed,
    )


def test_evictToFit_keeps_a_window_as_fresh_as_the_cache_nested_in_it(tmpCacheRoot: Path) -> None:
    """Opening a night's AOS half stamps the nested cache, never the night
    dir it sits in. Ordered on its own stamp, a night dir nobody opens
    directly looked cold and was evicted, taking the half in daily use
    with it. A window is as recent as the latest of itself and what is
    nested in it."""
    outer = _plantNightWindow(tmpCacheRoot, 3000, _EVICT_BASE - dt.timedelta(days=3))
    inner = _plantNestedNightCache(outer, 100, _EVICT_BASE)
    other = _plantWindowWithBody(
        tmpCacheRoot,
        "yagan",
        "rapid-analysis",
        "2026-05-20T08:00:00Z",
        "2026-05-20T08:05:00Z",
        2000,
        lastViewed=_EVICT_BASE - dt.timedelta(days=1),
    )
    removed, total = fetch.evictToFit(maxBytes=4000)
    assert removed == [other]
    assert inner.exists() and outer.exists()
    assert total == fetch.cacheDuSizeBytes(tmpCacheRoot) <= 4000


def test_evictToFit_takes_a_cold_nested_cache_and_leaves_its_window(tmpCacheRoot: Path) -> None:
    """The other way round nothing is shared: the nested cache has its own
    recency, so one nobody opens goes alone while the night dir people
    are slicing stays."""
    outer = _plantNightWindow(tmpCacheRoot, 1000, _EVICT_BASE)
    inner = _plantNestedNightCache(outer, 3000, _EVICT_BASE - dt.timedelta(days=3))
    other = _plantWindowWithBody(
        tmpCacheRoot,
        "yagan",
        "rapid-analysis",
        "2026-05-20T08:00:00Z",
        "2026-05-20T08:05:00Z",
        500,
        lastViewed=_EVICT_BASE - dt.timedelta(days=1),
    )
    removed, total = fetch.evictToFit(maxBytes=2500)
    assert removed == [inner]
    assert outer.exists() and other.exists()
    assert total == fetch.cacheDuSizeBytes(tmpCacheRoot) <= 2500


def test_evictToFit_takes_the_nested_cache_before_its_window_on_a_tie(tmpCacheRoot: Path) -> None:
    """At equal recency the nested cache goes first: that alone may fit the
    cap, where removing the window would take both. Sorted by name the
    window came first, digits sorting before ``pods=``."""
    outer = _plantNightWindow(tmpCacheRoot, 1000, _EVICT_BASE)
    inner = _plantNestedNightCache(outer, 3000, _EVICT_BASE)
    removed, total = fetch.evictToFit(maxBytes=2000)
    assert removed == [inner]
    assert outer.exists()
    assert total == fetch.cacheDuSizeBytes(tmpCacheRoot) <= 2000
    # Still over: the window goes next, and its size no longer counts the cache.
    removed, total = fetch.evictToFit(maxBytes=100)
    assert removed == [outer]
    assert total == fetch.cacheDuSizeBytes(tmpCacheRoot) == 0


def test_evictToFit_survives_a_window_deleted_under_it(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An admin delete can remove a window between its being listed and
    the look inside it for nested caches. The pass runs in a job's
    completion callback, so raising there would fail a fetch that had
    succeeded."""
    import shutil

    gone = _plantNightWindow(tmpCacheRoot, 1000, _EVICT_BASE - dt.timedelta(days=2))
    other = _plantWindowWithBody(
        tmpCacheRoot,
        "yagan",
        "rapid-analysis",
        "2026-05-20T08:00:00Z",
        "2026-05-20T08:05:00Z",
        2000,
        lastViewed=_EVICT_BASE - dt.timedelta(days=1),
    )
    listed = fetch._iterCacheDirs(tmpCacheRoot)

    def listThenDelete(root: Path) -> list[Path]:
        shutil.rmtree(gone)
        return listed

    monkeypatch.setattr(fetch, "_iterCacheDirs", listThenDelete)
    removed, _ = fetch.evictToFit(maxBytes=100)
    assert removed == [other]


def test_evictToFit_treats_unviewed_as_oldest(tmpCacheRoot: Path) -> None:
    base = dt.datetime(2026, 5, 21, tzinfo=dt.timezone.utc)
    unviewed = _plantWindowWithBody(
        tmpCacheRoot,
        "yagan",
        "rapid-analysis",
        "2026-05-20T08:00:00Z",
        "2026-05-20T08:05:00Z",
        bodyBytes=2000,
        lastViewed=None,  # never opened
    )
    viewed = _plantWindowWithBody(
        tmpCacheRoot,
        "yagan",
        "rapid-analysis",
        "2026-05-20T09:00:00Z",
        "2026-05-20T09:05:00Z",
        bodyBytes=2000,
        lastViewed=base - dt.timedelta(days=365),  # very old, but recorded
    )
    # With limit 3000 we must evict one. The never-opened cache should
    # go first — it's the "safest to drop" by design.
    removed, _ = fetch.evictToFit(maxBytes=3000)
    assert unviewed in removed
    assert viewed.exists()


def _threeWindows(root: Path) -> tuple[Path, Path, Path]:
    """Three 2000-byte exposure windows, oldest first."""
    return tuple(  # type: ignore[return-value]
        _plantWindowWithBody(
            root,
            "yagan",
            "rapid-analysis",
            f"2026-05-20T{hour:02d}:00:00Z",
            f"2026-05-20T{hour:02d}:05:00Z",
            bodyBytes=2000,
            lastViewed=_EVICT_BASE - dt.timedelta(hours=10 - hour),
        )
        for hour in (8, 9, 10)
    )


def test_evictToFit_frees_twice_the_floor_even_under_the_cap(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cap is a share of the volume, sized before anything was written
    to it. What the volume can still take is a different number (the
    filesystem's metadata, fetches in flight) and it is the one that
    decides whether the next write fails. Short of the floor, the oldest
    go until twice it is free: stopping at the floor itself would let the
    next minute of a long fetch's writes set off another full walk."""
    a, b, c = _threeWindows(tmpCacheRoot)
    monkeypatch.setattr(
        fetch, "diskUsage", lambda _root: (0, 1000 + 2000 * sum(not w.exists() for w in (a, b, c)))
    )
    removed, _ = fetch.evictToFit(maxBytes=1 << 30, minFreeBytes=2000)
    # 3000 free after the first would meet the floor; 4000 needs the second.
    assert removed == [a, b]
    assert c.exists()


def test_evictToFit_ignores_free_space_without_a_floor(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _threeWindows(tmpCacheRoot)
    monkeypatch.setattr(fetch, "diskUsage", lambda _root: (0, 0))
    removed, _ = fetch.evictToFit(maxBytes=1 << 30)
    assert removed == []


@contextlib.contextmanager
def _writtenByAnotherThread(window: Path) -> Iterator[None]:
    """Hold ``window``'s write lock on another thread, as a fetch into it would."""
    taken, done = threading.Event(), threading.Event()

    def hold() -> None:
        with fetch.windowWriteLock(window):
            taken.set()
            done.wait(10)

    thread = threading.Thread(target=hold, daemon=True)
    thread.start()
    assert taken.wait(10)
    try:
        yield
    finally:
        done.set()
        thread.join(10)


def test_evictToFit_passes_over_a_window_being_written(tmpCacheRoot: Path) -> None:
    """Eviction runs on its own thread, at any moment. A window can
    hold a ``_meta.json`` while something writes into it again (a
    refetch over a dead fetch's window, the poller's re-pull over a
    night), and deleting it then pulls files out from under the writer.
    The next oldest goes instead."""
    a, b, c = _threeWindows(tmpCacheRoot)
    with _writtenByAnotherThread(a):
        removed, _ = fetch.evictToFit(maxBytes=5000)
    assert removed == [b]
    assert a.exists() and c.exists()


def test_evictToFit_passes_over_a_window_whose_nested_cache_is_being_written(tmpCacheRoot: Path) -> None:
    """A night's AOS half is written under its own lock, inside the
    night's window: removing the window would take it mid-write."""
    outer = _plantNightWindow(tmpCacheRoot, 3000, _EVICT_BASE - dt.timedelta(days=3))
    inner = _plantNestedNightCache(outer, 100, _EVICT_BASE - dt.timedelta(days=3))
    other = _plantWindowWithBody(
        tmpCacheRoot,
        "yagan",
        "rapid-analysis",
        "2026-05-20T08:00:00Z",
        "2026-05-20T08:05:00Z",
        2000,
        lastViewed=_EVICT_BASE,
    )
    with _writtenByAnotherThread(inner):
        removed, _ = fetch.evictToFit(maxBytes=3500)
    assert removed == [other]
    assert outer.exists() and inner.exists()


def test_evictToFit_says_so_when_nothing_more_may_go(
    tmpCacheRoot: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Everything left is exempt, so the cache stays over its cap. Nothing
    can be done about that here, but a deployment heading for a full
    volume should say so in its log rather than in a failed write."""
    a, b, c = _threeWindows(tmpCacheRoot)
    with caplog.at_level(logging.INFO, logger="ra_log_explorer.fetch"):
        removed, _ = fetch.evictToFit(maxBytes=1000, exempt=[b, c])
    assert removed == [a]
    assert "Cache: evicted 1 window(s)" in caplog.text
    assert "nothing left may be evicted" in caplog.text


def test_evictToFit_asks_again_whether_a_window_is_in_use(tmpCacheRoot: Path) -> None:
    """A pass walks the whole cache before it removes anything (seconds at
    summit scale), and a job can take a window up meanwhile: a fetch
    handing it back as a cache hit, a rebuild queued on it. Asked only
    once, up front, the exemptions would miss it."""
    a, b, c = _threeWindows(tmpCacheRoot)
    asked: list[int] = []

    def inUse() -> list[Path]:
        asked.append(1)
        return [] if len(asked) == 1 else [a]

    removed, _ = fetch.evictToFit(maxBytes=5000, exempt=inUse)
    assert a.exists()
    assert removed == [b]


def test_evictToFit_keeps_a_window_used_since_the_walk_ordered_it(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A view landing between the walk and the removal (an exposure sliced
    out of an old night, a cache hit) stamps the window. The stamp is
    read again under the window's lock, just before it would go."""
    a, b, c = _threeWindows(tmpCacheRoot)
    realLock = fetch._lockForEviction

    def viewedJustThen(d: Path) -> Any:
        if d == a:
            fetch.markCacheViewed(a)
        return realLock(d)

    monkeypatch.setattr(fetch, "_lockForEviction", viewedJustThen)
    removed, _ = fetch.evictToFit(maxBytes=5000)
    assert a.exists()
    assert removed == [b]


def _plantPartialWindow(root: Path, hour: int) -> Path:
    """A window a fetch left ``.partial``: pod bytes on disk, no ``_meta.json``."""
    d = fetch.ensureWindowCacheDir(
        "yagan", "rapid-analysis", f"2026-05-20T{hour:02d}:00:00Z", f"2026-05-20T{hour:02d}:05:00Z"
    )
    (d / "pods").mkdir()
    (d / "pods" / "p.jsonl").write_bytes(b"x" * 2000)
    (d / fetch.PARTIAL_FLAG).write_text("")
    return d


def test_evictToFit_reclaims_a_dead_fetchs_window_first(tmpCacheRoot: Path) -> None:
    """A fetch killed part-way (an OOM kill, a deploy), or one whose meta
    write hit a full disk, leaves a ``.partial`` window with no
    ``_meta.json``. For a whole night that is gigabytes nothing else
    would ever reclaim, and it is as good as never used. One a fetch is
    still writing holds the window's lock, and stays."""
    a, b, c = _threeWindows(tmpCacheRoot)
    dead = _plantPartialWindow(tmpCacheRoot, 11)
    writing = _plantPartialWindow(tmpCacheRoot, 12)
    with _writtenByAnotherThread(writing):
        removed, _ = fetch.evictToFit(maxBytes=7500)
    assert removed == [dead, a]
    assert writing.exists() and b.exists() and c.exists()


def test_evictToFit_finishes_a_delete_something_wrote_into(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A view stamping ``_last_viewed.txt`` while the window is being
    deleted makes rmtree fail with ENOTEMPTY on its way out, after the
    meta and pod files are gone. Counted as a failed eviction, the gutted
    window would keep its loaded view, and the pass would take another
    window to make up for it."""
    a, b, c = _threeWindows(tmpCacheRoot)
    realRmtree = shutil.rmtree
    raced: list[Path] = []

    def rewrittenMidDelete(path: Any, *args: Any, **kwargs: Any) -> None:
        if Path(path) == a and not raced:
            raced.append(a)
            realRmtree(a / "pods")
            (a / fetch.META_NAME).unlink()
            raise OSError(39, "Directory not empty")  # _last_viewed.txt was written again
        realRmtree(path, *args, **kwargs)

    monkeypatch.setattr(fetch.shutil, "rmtree", rewrittenMidDelete)
    removed, _ = fetch.evictToFit(maxBytes=5000)
    assert removed == [a]
    assert not a.exists() and b.exists()


def test_cache_walks_skip_a_window_deleted_mid_walk(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Eviction runs on its own thread, and the admin page deletes too, so
    a window can go between being listed and being looked inside. The
    walk raising there would fail a fetch whose post-fetch sweep it was,
    or lose the janitor's pass."""
    a, b, c = _threeWindows(tmpCacheRoot)
    realIterdir = Path.iterdir

    def deletedMidWalk(self: Path) -> Any:
        if self == a:
            raise FileNotFoundError(self)
        return realIterdir(self)

    monkeypatch.setattr(Path, "iterdir", deletedMidWalk)
    assert sorted(fetch._iterCacheDirs(tmpCacheRoot)) == [a, b, c]
    assert (
        fetch.findSupersetCache(
            "yagan", "rapid-analysis", "2026-05-20T08:01:00Z", "2026-05-20T08:02:00Z", ".*aos.*"
        )
        is None
    )


def test_fetchAll_stamps_the_window_it_hands_back(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Until its caller records that it is using the window, a concurrent
    eviction pass has only the stamp to go on, and an unstamped window
    counts as never used: the first to go. The CLI's eager fetch never
    records it at all."""

    def fakeFetchOne(_spec: FetchSpec, pod: str, outPath: Path) -> fetch._PodFetch:
        outPath.write_bytes(b"{}\n")
        return fetch._PodFetch(pod=pod, nbytes=3, lines=1, expected=1, complete=True, reason="")

    monkeypatch.setattr(fetch, "listPods", lambda _spec: ["aos-0"])
    monkeypatch.setattr(fetch, "_fetchOnePod", fakeFetchOne)
    monkeypatch.setattr(fetch, "_fetchOnePodEvents", lambda _spec, _pod, _outPath: 0)
    fresh, meta = fetch.fetchAll(_stubSpec())
    assert meta["cacheReuse"] == "none"
    assert fetch.getCacheLastViewed(fresh) is not None
    (fresh / fetch.LAST_VIEWED_NAME).unlink()
    exact, meta = fetch.fetchAll(_stubSpec())
    assert (exact, meta["cacheReuse"]) == (fresh, "exact")
    assert fetch.getCacheLastViewed(exact) is not None


def test_fetchAll_stamps_a_superset_it_hands_back(tmpCacheRoot: Path) -> None:
    wide = _plantWindowWithBody(
        tmpCacheRoot,
        "yagan",
        "rapid-analysis",
        "2026-05-20T08:00:00Z",
        "2026-05-20T09:00:00Z",
        bodyBytes=10,
        lastViewed=None,
    )
    out, meta = fetch.fetchAll(
        FetchSpec(
            lokiAddr="x",
            username="u",
            cluster="yagan",
            namespace="rapid-analysis",
            fromIso="2026-05-20T08:30:00Z",
            toIso="2026-05-20T08:35:00Z",
        )
    )
    assert (out, meta["cacheReuse"]) == (wide, "superset")
    assert fetch.getCacheLastViewed(wide) is not None


# ----- ensureCacheSchemaCurrent (whole-cache flush on schema bump) ---------


def test_ensureCacheSchemaCurrent_noop_on_empty_cache_and_writes_sentinel(
    tmpCacheRoot: Path,
) -> None:
    removed = fetch.ensureCacheSchemaCurrent()
    assert removed == 0
    sentinel = tmpCacheRoot / fetch.CACHE_SCHEMA_SENTINEL
    assert sentinel.read_text().strip() == str(fetch.CACHE_SCHEMA_VERSION)


def test_ensureCacheSchemaCurrent_flushes_when_sentinel_absent(tmpCacheRoot: Path) -> None:
    """A pre-existing cache from before the sentinel existed (older tool
    version) is treated as stale: the whole tree is flushed."""
    d = _writeCache(tmpCacheRoot, "yagan", "rapid-analysis", "2026-05-20T08:00:00Z", "2026-05-20T08:05:00Z")
    assert d.exists()
    removed = fetch.ensureCacheSchemaCurrent()
    assert removed == 1
    assert not d.exists()
    assert not (tmpCacheRoot / "yagan").exists()
    assert (tmpCacheRoot / fetch.CACHE_SCHEMA_SENTINEL).read_text().strip() == str(fetch.CACHE_SCHEMA_VERSION)


def test_ensureCacheSchemaCurrent_flushes_on_version_mismatch(tmpCacheRoot: Path) -> None:
    (tmpCacheRoot / fetch.CACHE_SCHEMA_SENTINEL).write_text("2\n")
    _writeCache(tmpCacheRoot, "yagan", "rapid-analysis", "2026-05-20T08:00:00Z", "2026-05-20T08:05:00Z")
    _writeCache(tmpCacheRoot, "manke", "rapid-analysis", "2026-05-20T08:00:00Z", "2026-05-20T08:05:00Z")
    removed = fetch.ensureCacheSchemaCurrent()
    assert removed == 2  # both cluster trees gone
    assert not any(p.is_dir() for p in tmpCacheRoot.iterdir())
    assert (tmpCacheRoot / fetch.CACHE_SCHEMA_SENTINEL).read_text().strip() == str(fetch.CACHE_SCHEMA_VERSION)


def test_ensureCacheSchemaCurrent_noop_when_already_current(tmpCacheRoot: Path) -> None:
    (tmpCacheRoot / fetch.CACHE_SCHEMA_SENTINEL).write_text(f"{fetch.CACHE_SCHEMA_VERSION}\n")
    d = _writeCache(tmpCacheRoot, "yagan", "rapid-analysis", "2026-05-20T08:00:00Z", "2026-05-20T08:05:00Z")
    removed = fetch.ensureCacheSchemaCurrent()
    assert removed == 0
    assert d.exists()  # current-schema cache survives untouched


def test_ensureCacheSchemaCurrent_drops_live_sidecars_before_removing(
    tmpCacheRoot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The flush is best-effort per top-level entry, so its rmtree can fail
    part-way — a concurrent `cache flush` from another process is enough.
    A night that lost pod files while keeping its `_live.json` is worse
    than either outcome: the poller would resume appending to files that
    now start mid-night, and every slice cut from them would be short
    while claiming to be complete."""
    nightDir = tmpCacheRoot / "yagan" / "rapid-analysis" / "night"
    (nightDir / fetch.PODS_DIR_NAME).mkdir(parents=True)
    fetch.writeLiveSidecar(
        nightDir,
        {
            "version": fetch.LIVE_SIDECAR_VERSION,
            "fromIso": "2026-07-11T12:00:00.000000Z",
            "watermarkIso": "2026-07-11T13:00:00.000000Z",
            "pods": {},
        },
    )
    realRmtree = shutil.rmtree
    doomed = nightDir.parent.parent  # the cluster tree the flush removes

    def wedgedRmtree(path: Any, *a: Any, **k: Any) -> None:
        if Path(path) == doomed:
            # Fails having removed nothing, which is the case that leaves a
            # sidecar behind to vouch for files that may already be gone.
            raise OSError(39, "Directory not empty")
        realRmtree(path, *a, **k)

    monkeypatch.setattr(fetch.shutil, "rmtree", wedgedRmtree)
    fetch.ensureCacheSchemaCurrent()
    assert nightDir.exists(), "this test is about the delete failing, not succeeding"
    assert fetch.readLiveSidecar(nightDir) is None


# ----- diagnostics logging -------------------------------------------------


def _summitSpec() -> FetchSpec:
    return FetchSpec(
        lokiAddr="https://loki.example",
        username="omega",
        cluster="yagan",
        namespace="rapid-analysis",
        fromIso="2026-10-15T00:00:00.000000Z",
        toIso="2026-10-15T00:05:00.000000Z",
    )


def test_listPods_is_quiet_even_when_empty(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The live poller lists every few minutes, and a quiet namespace makes
    an empty listing normal there; only callers that expect pods warn."""
    monkeypatch.setattr(fetch, "_run_logcli", lambda spec, args, **k: b"")
    with caplog.at_level(logging.WARNING, logger="ra_log_explorer.fetch"):
        assert fetch.listPods(_summitSpec()) == []
    assert caplog.text == ""


def test_fetchAll_warns_when_the_listing_is_empty(
    monkeypatch: pytest.MonkeyPatch, tmpCacheRoot: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An empty listing is the one failure that raises nothing, so a fetch
    that gets one leaves a line naming what was asked and as whom."""
    monkeypatch.setattr(fetch, "listPods", lambda spec: [])
    with caplog.at_level(logging.WARNING, logger="ra_log_explorer.fetch"):
        _, meta = fetch.fetchAll(_summitSpec())
    assert meta["pod_count"] == 0
    assert "Loki has no streams" in caplog.text
    assert 'cluster="yagan"' in caplog.text
    assert "user 'omega' at https://loki.example" in caplog.text


def test_checkLokiAccess_warns_when_the_cluster_has_no_pods(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def fake(spec: FetchSpec, args: list[str], **k: Any) -> bytes:
        return b"yagan\n" if args[0] == "labels" else b""

    monkeypatch.setattr(fetch, "_run_logcli", fake)
    with caplog.at_level(logging.INFO, logger="ra_log_explorer.fetch"):
        fetch.checkLokiAccess("https://loki.example", "omega", "yagan", "rapid-analysis")
    assert "Loki has no streams" in caplog.text
    assert "self-check OK" not in caplog.text


def test_checkLokiAccess_keeps_the_traceback_of_an_unexpected_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A FetchError is an answer from Loki; anything else is a bug here."""

    def fake(spec: FetchSpec, args: list[str], **k: Any) -> bytes:
        raise KeyError("boom")

    monkeypatch.setattr(fetch, "_run_logcli", fake)
    with caplog.at_level(logging.ERROR, logger="ra_log_explorer.fetch"):
        fetch.checkLokiAccess("https://loki.example", "omega", "yagan", "rapid-analysis")
    assert "Loki self-check failed" in caplog.text
    assert "Traceback" in caplog.text


def test_checkLokiAccess_names_the_clusters_it_can_see(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Pointed at a Loki (or tenant) without the configured cluster, every
    fetch succeeds empty; the self-check is what says so."""
    calls: list[list[str]] = []

    def fake(spec: FetchSpec, args: list[str], **k: Any) -> bytes:
        calls.append(args)
        return b"antu\nmanke\n"

    monkeypatch.setattr(fetch, "_run_logcli", fake)
    with caplog.at_level(logging.INFO, logger="ra_log_explorer.fetch"):
        fetch.checkLokiAccess("https://loki.example", "omega", "yagan", "rapid-analysis")
    assert [a[:2] for a in calls] == [["labels", "cluster"]], "no series query once the cluster is missing"
    assert "sees no cluster 'yagan'" in caplog.text
    assert "antu, manke" in caplog.text


def test_checkLokiAccess_reports_ok(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def fake(spec: FetchSpec, args: list[str], **k: Any) -> bytes:
        if args[0] == "labels":
            return b"manke\nyagan\n"
        return b'{cluster="yagan", namespace="rapid-analysis", pod="head-node-0"}\n'

    monkeypatch.setattr(fetch, "_run_logcli", fake)
    with caplog.at_level(logging.INFO, logger="ra_log_explorer.fetch"):
        fetch.checkLokiAccess("https://loki.example", "omega", "yagan", "rapid-analysis")
    assert "Loki self-check OK" in caplog.text
    assert "1 pod(s) logging to yagan/rapid-analysis" in caplog.text


def test_checkLokiAccess_logs_failures_without_raising(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """It runs on a bare thread at startup; an exception there would vanish."""

    def fake(spec: FetchSpec, args: list[str], **k: Any) -> bytes:
        raise fetch.FetchError("logcli timed out after 180.0s")

    monkeypatch.setattr(fetch, "_run_logcli", fake)
    with caplog.at_level(logging.ERROR, logger="ra_log_explorer.fetch"):
        fetch.checkLokiAccess("https://loki.example", "omega", "yagan", "rapid-analysis")
    assert "Loki self-check failed" in caplog.text
    assert "timed out" in caplog.text
