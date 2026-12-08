"""Loki/logcli wrapper: list pods and download per-pod logs with caching.

Caching strategy
----------------
Logs are keyed by the (cluster, namespace, fromIso, toIso) tuple. The cache
directory contains:

  _meta.json          mandatory; records the spec, fetchSchemaVersion,
                      fetched_at, byte/line totals, the count_over_time
                      oracle per pod, the two fall-short maps
                      (errors, incomplete_pods) behind fetchComplete, and
                      the per-pod k8s/events line counts
  pods/<pod>.jsonl    one Loki JSONL file per pod that had any output
  pods_events/<pod>.jsonl  one k8s/events JSONL file per pod (the pod
                      lifecycle stream: scheduling, start/stop, kills,
                      OOMs) — low-volume, auxiliary, never gates
                      fetchComplete; a fetch error here just means no
                      lifecycle markers for that pod
  pods.txt            cached list of pod names

A cache hit re-uses the existing files iff:
  * _meta.json is present and well-formed
  * _meta.json carries the current ``fetchSchemaVersion`` (so caches
    written by an older, possibly-truncating version of the tool are
    never silently re-served — they re-fetch instead)
  * the requested window's end time is in the past at fetch time (so future
    re-runs would not pick up new logs anyway)
  * the cache was completed (no .partial flag file)

If the window extends into the future, we always re-fetch — otherwise we
would silently return a snapshot from before the window finished.

Schema-version flush
--------------------
On top of the per-cache ``fetchSchemaVersion`` guard, bumping
``CACHE_SCHEMA_VERSION`` triggers a one-shot flush of the *entire* cache
tree (see :func:`ensureCacheSchemaCurrent`, called once at process
start). The per-cache guard alone would re-fetch stale windows lazily,
one surprise-slow load at a time; the flush makes the cost explicit and
up front, and guarantees no data written by an older (possibly
line-dropping) fetch path can survive anywhere on disk. A sentinel file
at the cache root records the version the cache was built with.

Completeness
------------
``logcli`` silently drops log lines on wide, busy windows (Loki bug
grafana/loki#17270: across a multi-stream response it advances the next
batch's cursor by the *global* max timestamp, so a busier stream's tail
falls into a 1 ns dedup gap and vanishes). The loss only happens when a
query *paginates* — i.e. when some batch comes back full and logcli asks
for another. So each per-pod fetch is built entirely out of single-batch
queries: we size each time-chunk (presized by ``count_over_time``, the
exact server-side oracle) so it returns fewer than one ``--batch`` worth
of lines, and trust a chunk only when ``got < BATCH`` proves it completed
in a single, un-paginated request. Chunks that still fill a batch are
discarded and re-fetched as time-split halves until every piece fits, or
— at the :data:`MIN_SPLIT_S` floor — flagged. See :func:`_fetchOnePod`.

A fetch is therefore incomplete in two distinct ways, both recorded in
``_meta.json`` and surfaced loudly downstream: a hard per-pod ``logcli``
failure (``errors``), or a pod whose chunks could not be reconciled to a
single-batch guarantee (``incomplete_pods``). ``fetchComplete`` is
``True`` iff both maps are empty.

Superset reuse: when the requested window has no exact match but is fully
contained within some other cached window for the same (cluster, namespace),
that wider cache is reused instead of triggering a fetch. The cached series
query for [C, D] catches every pod that emitted in [C, D], so anything that
emitted in [A, B] ⊆ [C, D] is captured too. We deliberately pick the
*smallest* superset to minimize unrelated content.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import BinaryIO, Callable

from .config import FetchSpec, cache_root, ensureWindowCacheDir, windowCachePath

# The canonical Loki-timestamp parser (nanosecond precision, local-cluster
# offset) lives in parse.py; the slice path bisects raw JSONL by timestamp
# and must agree with the parser about what those timestamps mean.
from .parse import _parseTimestamp as _parseLokiTimestamp

log = logging.getLogger(__name__)

# Bumped whenever a change to how we fetch makes older caches untrustworthy.
# v1 (implicit, no field) capped each pod at 50_000 lines and so silently
# tail-dropped the busiest pods on a full night; v2 fetched with logcli
# --limit=0 but still silently dropped lines on wide busy windows (Loki bug
# grafana/loki#17270); v3 fetches in count-presized single-batch chunks and
# verifies completeness structurally; v4 additionally fetches each pod's
# k8s/events stream into a parallel pods_events/ tree (restart/kill/OOM
# lifecycle markers) — a v3 cache has no such tree, so it must re-fetch to
# pick those up; v5 dropped every compatibility reader (bare-string
# exposure-time entries, two-line _range.txt sidecars, pre-eventPods live
# sidecars) — nothing written by an older build is interpreted, per the
# no-backwards-compatibility rule in caching.md, and this flush is what
# makes that safe; v6 qualifies every _exposure_ids.txt entry with the
# instrument it was fetched under, since a bare id names a different
# exposure on each and the cache listing links back to one of them; v7
# splits the per-site exposure-time file into one file per dayObs
# (``exposure-times/<site>/<dayObs>.json``).
# Bumping this value flushes the whole cache (see
# ``ensureCacheSchemaCurrent``) and, as a second line of defence, any
# individual cache lacking this exact value is re-fetched, not re-served.
CACHE_SCHEMA_VERSION = 7

# Sentinel at the cache root recording the schema version its contents were
# built with. A mismatch (or its absence) means a version bump happened, so
# the whole tree is flushed before anything is read. Lives at the root (not
# per-cache) precisely so the flush can be a single cheap check.
CACHE_SCHEMA_SENTINEL = "_cache_schema_version.txt"

# logcli's per-request batch size, set equal to the cluster's Loki
# ``max_entries_limit_per_query`` (≈5000 on yagan/manke). Two things hinge
# on this number, and both break if it *exceeds* the true server cap:
#   * logcli paginates in batches of this size. A batch that comes back
#     *full* (== this many entries) is the only thing that makes logcli ask
#     for another batch — and it's that next-batch cursor advance where
#     grafana/loki#17270 drops lines. So a fetch whose total ``got`` is
#     *fewer* than this completed in one un-paginated request and cannot
#     have lost anything.
#   * if we asked for a batch larger than the server cap, a full server
#     response (cap entries < our batch) would look non-full and logcli
#     would stop early — silently truncating. So never raise this above the
#     real cap; lowering it only costs extra (still-correct) chunking.
SERVER_QUERY_CAP = 5000

# Target lines per presized chunk. Comfortably below SERVER_QUERY_CAP so the
# single-batch fetch has headroom for log-rate non-uniformity within the
# chunk and still comes back ``got < SERVER_QUERY_CAP`` (i.e. trusted).
CHUNK_TARGET_LINES = 4000

# Floor on how finely we split a window in time. >SERVER_QUERY_CAP lines from
# one pod inside this span is an implausible burst we cannot fetch in a
# single batch; rather than recurse forever we keep what we got and flag the
# pod incomplete. Generous: real pods average single-digit lines/second.
MIN_SPLIT_S = 1.0

# Cap on how many sub-windows one split produces, so a pathological count
# can't fan out into hundreds of children at once; deeper recursion handles
# the rest.
MAX_SPLIT_PARTS = 60

# Per-pod query timeout. A presized chunk is bounded (≤ SERVER_QUERY_CAP
# lines) so it returns quickly, but a very chatty pod over a full night
# fans out into many chunks; this budget covers the whole per-pod tree. The
# series listing and the count_over_time oracle keep shorter timeouts.
PER_POD_TIMEOUT_S = 1800.0
COUNT_TIMEOUT_S = 180.0

PARTIAL_FLAG = ".partial"
META_NAME = "_meta.json"
PODS_LIST_NAME = "pods.txt"
PODS_DIR_NAME = "pods"
# Parallel to PODS_DIR_NAME: one k8s/events JSONL per pod. Kept in its own
# dir (not mixed into pods/) so the parser's pods/*.jsonl glob still sees
# only app-log files — the events stream is a different line shape and is
# read through a separate path (see parse.classifyK8sEvent).
PODS_EVENTS_DIR_NAME = "pods_events"
# Per-cache sidecar holding the ISO timestamp of when this window was
# last opened by the user. Used to LRU-evict old caches when the
# total on-disk size exceeds the configured max. Living alongside
# the cache (rather than in a central index) means deleting the
# directory takes the bookkeeping with it.
LAST_VIEWED_NAME = "_last_viewed.txt"
# Per-cache sidecar holding the exposures that have been the *trigger*
# for a fetch landing on this cache: one ``<instrument>:<dataId>`` per
# line, ascending by id. One cache can serve multiple dataIds via
# superset reuse — the user-facing cache table surfaces all of them as
# clickable shortcuts back to each exposure's per-visit view, and each
# needs its instrument to link anywhere useful (a bare id names a
# different exposure on each). See ``addExposureToCache`` for the writer.
EXPOSURE_IDS_NAME = "_exposure_ids.txt"
# Per-cache sidecar marking a range-mode fetch: three lines, ``startId``,
# ``stopId``, then the instrument the run was fetched under — the bounds
# alone don't identify a range, since every instrument that observed that
# many exposures has a span with them. A range cache is structurally an ordinary exposure
# cache (all pods, one wide window) — this sidecar is what lets the
# cache listing label it "range" and deep-link back to /?rangeStart=…&
# rangeStop=… instead of the single-exposure view. See ``markCacheRange``.
RANGE_NAME = "_range.txt"


class FetchError(RuntimeError):
    pass


def writeCacheSchemaSentinel(root: Path) -> None:
    """Record that the cache under ``root`` is the current schema's (best-effort).

    Whatever empties the cache rewrites this as well: a root without it is
    an unversioned cache, which the next process start flushes whole.
    """
    try:
        (root / CACHE_SCHEMA_SENTINEL).write_text(f"{CACHE_SCHEMA_VERSION}\n")
    except OSError:
        pass


def ensureCacheSchemaCurrent() -> int:
    """Flush the entire cache tree iff it was built by a different schema.

    Call this once at process start. A sentinel file at the cache root
    records the ``CACHE_SCHEMA_VERSION`` its contents were written with;
    when that doesn't match (including the first run after an upgrade,
    where the sentinel is absent), every cached window is removed and the
    sentinel rewritten. Returns the number of top-level entries deleted
    (0 when already current or empty), so the caller can tell the user why
    the next load is slow.

    This is deliberately heavier-handed than the per-cache
    ``fetchSchemaVersion`` guard: that guard re-fetches stale windows
    lazily, one surprise-slow load at a time, and leaves untrusted bytes
    on disk in the meantime. The flush makes the cost explicit and up
    front and guarantees nothing written by an older (possibly
    line-dropping) fetch path survives anywhere.
    """
    root = cache_root()
    sentinel = root / CACHE_SCHEMA_SENTINEL
    current = str(CACHE_SCHEMA_VERSION)
    try:
        recorded = sentinel.read_text().strip() if sentinel.exists() else None
    except OSError:
        recorded = None
    if recorded == current:
        return 0
    removed = 0
    for child in root.iterdir():
        if child.name == CACHE_SCHEMA_SENTINEL:
            continue
        try:
            if child.is_dir():
                # Sidecars first, for the reason spelled out in
                # ``dropLiveSidecarsUnder``: this rmtree is best-effort, and
                # a night dir that lost pod files but kept its ``_live.json``
                # would be adopted by the poller and sliced from as though it
                # were whole. A concurrent ``cache flush`` from another
                # process is enough to make that partial delete happen.
                dropLiveSidecarsUnder(child)
                shutil.rmtree(child)
            else:
                child.unlink()
            removed += 1
        except OSError:
            pass  # best-effort; the per-cache guard still refuses stale meta
    writeCacheSchemaSentinel(root)
    if removed:
        log.info(
            "Cache schema changed (was %s, now %s); flushed %d cached window(s). "
            "They will re-fetch on demand.",
            recorded or "unversioned",
            current,
            removed,
        )
    return removed


def _run_logcli(
    spec: FetchSpec,
    extraArgs: list[str],
    timeout: float = 300.0,
    stdoutPath: Path | None = None,
) -> bytes:
    """Run logcli with the spec's connection args plus extras.

    When ``stdoutPath`` is given, logcli's stdout is streamed straight to
    that file (bounded memory — used for the potentially huge per-pod
    query) and ``b""`` is returned. Otherwise stdout is captured in full
    and returned (used for the small ``series`` listing).

    On failure the partial file, if any, is left in place: the caller
    records the pod as errored and a partial download is still better
    than nothing, as long as we flag it.
    """
    cmd = [
        "logcli",
        f"--username={spec.username}",
        f"--addr={spec.lokiAddr}",
        "--quiet",
        *extraArgs,
    ]
    env = os.environ.copy()
    # Blank counts as unset. Deployed, LOKI_PASSWORD comes from a
    # VaultSecret marked optional, so the variable can exist and be empty
    # while the secret is still missing — and an empty password reaches
    # logcli as a bare auth failure rather than as the sentence below.
    if not (env.get("LOKI_PASSWORD") or "").strip():
        raise FetchError(
            "LOKI_PASSWORD is not set in the environment. "
            "Export it (or source the shell rc that does) before running."
        )
    # The password travels in the environment, never in argv, so the
    # arguments are safe to log.
    t0 = time.monotonic()
    try:
        if stdoutPath is not None:
            with open(stdoutPath, "wb") as fh:
                subprocess.run(cmd, check=True, stdout=fh, stderr=subprocess.PIPE, env=env, timeout=timeout)
            log.debug("logcli %s -> %s (%.2fs)", extraArgs, stdoutPath.name, time.monotonic() - t0)
            return b""
        result = subprocess.run(cmd, check=True, capture_output=True, env=env, timeout=timeout)
        log.debug("logcli %s -> %d bytes (%.2fs)", extraArgs, len(result.stdout), time.monotonic() - t0)
        return result.stdout
    except FileNotFoundError as e:
        raise FetchError("logcli binary not found on PATH") from e
    except subprocess.CalledProcessError as e:
        err = FetchError(
            f"logcli failed (rc={e.returncode}): {e.stderr.decode('utf-8', 'replace').strip()[:500]}"
        )
        log.debug("logcli %s failed after %.2fs: %s", extraArgs, time.monotonic() - t0, err)
        raise err from e
    except subprocess.TimeoutExpired as e:
        log.debug("logcli %s timed out after %.0fs", extraArgs, timeout)
        raise FetchError(f"logcli timed out after {timeout}s") from e


def _matcher(spec: FetchSpec, pod: str | None = None) -> str:
    """Build the LogQL ``{cluster=…, namespace=…, ...}`` matcher.

    If ``pod`` is given we pin the matcher to that exact pod (used for
    per-pod queries). Otherwise we honour ``spec.podRegex`` if set, so
    night-mode fetches can restrict the series listing to just the
    pod-name patterns we care about (e.g. ``.*aos.*``).
    """
    parts = [f'cluster="{spec.cluster}"', f'namespace="{spec.namespace}"']
    if pod is not None:
        parts.append(f'pod="{pod}"')
    elif spec.podRegex:
        parts.append(f'pod=~"{spec.podRegex}"')
    return "{" + ",".join(parts) + "}"


def _eventsMatcher(spec: FetchSpec, pod: str) -> str:
    """Build the LogQL matcher for one pod's k8s lifecycle events.

    The ``k8s/events`` Loki stream has no ``pod`` label — the involved
    object's name lives in ``name=`` — so we pin ``name="<pod>"`` plus
    ``job="k8s/events"``. Scoping by cluster + namespace keeps it fast and
    means it can never overlap the app-log query (which selects on
    ``pod=`` with no ``job``).
    """
    return f'{{cluster="{spec.cluster}",namespace="{spec.namespace}",' f'job="k8s/events",name="{pod}"}}'


def listPods(spec: FetchSpec) -> list[str]:
    """List unique pod names that emitted logs in the requested window."""
    matcher = _matcher(spec)
    out = _run_logcli(
        spec,
        ["series", matcher, f"--from={spec.fromIso}", f"--to={spec.toIso}"],
    )
    pods: set[str] = set()
    for line in out.decode("utf-8", "replace").splitlines():
        # series output prints {label="value", ...} per stream; extract pod=
        idx = line.find('pod="')
        if idx == -1:
            continue
        end = line.find('"', idx + 5)
        if end == -1:
            continue
        pods.add(line[idx + 5 : end])
    return sorted(pods)


def _warnNoPods(spec: FetchSpec) -> None:
    """Log that a listing Loki answered successfully came back empty.

    On screen this is just "No pods found", with nothing raised anywhere.
    The usual causes are a window Loki no longer holds (retention, or a
    gap in the cluster's log shipping), credentials that can't see the
    cluster, or a window on the wrong side of a timezone mistake. Not
    called from the live poller, whose short increments are legitimately
    empty whenever the namespace is quiet.
    """
    log.warning(
        "Loki has no streams for %s from %s to %s (user %r at %s)",
        _matcher(spec),
        spec.fromIso,
        spec.toIso,
        spec.username,
        spec.lokiAddr,
    )


# How far back the startup self-check looks. Long enough that a namespace
# whose pods are all alive is certain to have logged something, short
# enough to be one cheap query.
SELF_CHECK_WINDOW = dt.timedelta(hours=1)


def checkLokiAccess(lokiAddr: str, username: str, cluster: str, namespace: str) -> None:
    """Log what Loki shows these credentials over the last hour.

    Run once at startup, off the request path, and never raises. A fetch
    that finds no pods is otherwise silent (every query succeeds and comes
    back empty), so this says up front whether the configured cluster is
    visible at all, and if not, which clusters are.
    """
    toT = dt.datetime.now(dt.timezone.utc)
    spec = FetchSpec(
        lokiAddr=lokiAddr,
        username=username,
        cluster=cluster,
        namespace=namespace,
        fromIso=_fmtLogcliTime(toT - SELF_CHECK_WINDOW),
        toIso=_fmtLogcliTime(toT),
    )
    who = f"user {username!r} at {lokiAddr}"
    try:
        out = _run_logcli(
            spec,
            ["labels", "cluster", f"--from={spec.fromIso}", f"--to={spec.toIso}"],
            timeout=COUNT_TIMEOUT_S,
        )
        clusters = sorted({ln.strip() for ln in out.decode("utf-8", "replace").splitlines() if ln.strip()})
        if cluster not in clusters:
            log.warning(
                "Loki self-check: %s sees no cluster %r in the last hour, so fetches of recent "
                "windows will find no pods. Clusters it can see: %s",
                who,
                cluster,
                ", ".join(clusters) or "(none)",
            )
            return
        pods = listPods(spec)
    except FetchError as e:
        log.error("Loki self-check failed for %s: %s", who, e)
        return
    except Exception:  # noqa: BLE001 (diagnostics only; never take the server down)
        log.exception("Loki self-check failed for %s", who)
        return
    if not pods:
        _warnNoPods(spec)
        return
    log.info(
        "Loki self-check OK: %s sees %d pod(s) logging to %s/%s in the last hour",
        who,
        len(pods),
        cluster,
        namespace,
    )


def _fmtLogcliTime(t: dt.datetime) -> str:
    """Format a datetime for logcli ``--from``/``--to``/``--now``.

    RFC3339 with a ``Z`` suffix (microsecond precision). logcli honours the
    explicit ``Z`` as UTC — matching how ``spec.fromIso``/``toIso`` are
    produced upstream, so split-window boundaries stay consistent with the
    requested window.
    """
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def _countOverTime(spec: FetchSpec, matcher: str, fromT: dt.datetime, toT: dt.datetime) -> int | None:
    """Return how many lines ``matcher`` emitted in ``[fromT, toT)``, or None.

    Uses ``sum(count_over_time(...))`` evaluated at ``--now=toT`` over a
    range selector spanning the window. count_over_time is a *server-side*
    aggregation — it never paginates entries, so unlike a log query it is
    exact and immune to grafana/loki#17270. It is the oracle we presize
    chunks by (and record for transparency).

    Best-effort: any failure (logcli error, unparseable output) returns
    ``None``. Correctness never depends on the *value* — the single-batch
    ``got < SERVER_QUERY_CAP`` check in :func:`_fetchWindowInto` is what
    actually guarantees no lines were dropped; the count only makes the
    chunking efficient and gives humans a number to sanity-check against.

    Correctness *does* depend on it never under-counting, because a zero
    short-circuits the fetch of that window entirely (see
    :func:`_fetchWindowInto`). The range is padded to guarantee that: see
    the comment on ``rangeMs`` below. The count may therefore run a hair
    high — harmless, it only ever costs a query that comes back empty.
    """
    # LogQL range selectors take Prometheus-style durations whose smallest
    # unit is milliseconds (``ns``/``us`` are rejected).
    #
    # The selector covers ``(toT - rangeMs, toT]`` while the fetch covers
    # ``[fromT, toT)``, so an exactly-sized range sits *narrower* than the
    # window at its left edge — it excludes ``fromT`` itself, and rounding
    # to whole ms can clip up to another ~0.5 ms. A line in that sliver, in
    # a window with nothing else in it, would make the oracle say "empty"
    # and the chunk would be skipped without ever being fetched: a silent
    # drop, reported complete. Rounding *up* plus 1 ms of pad makes the
    # counted range a strict superset of the fetched window, so a zero
    # count is now proof the window really is empty.
    spanMs = (toT - fromT).total_seconds() * 1000
    if spanMs <= 0:
        return 0
    rangeMs = math.ceil(spanMs) + 1
    query = f"sum(count_over_time({matcher}[{rangeMs}ms]))"
    try:
        out = _run_logcli(
            spec,
            ["instant-query", query, f"--now={_fmtLogcliTime(toT)}", "-o", "jsonl"],
            timeout=COUNT_TIMEOUT_S,
        )
    except FetchError:
        return None
    return _parseCountOutput(out)


def _parseCountOutput(out: bytes) -> int | None:
    """Pull the integer sample value out of an instant-query result.

    logcli's ``-o jsonl`` for a *metric* query is actually a pretty-printed
    JSON **array** of vector samples (not one object per line), each
    ``{"metric": {...}, "value": [<ts>, "<count>"]}``. We sum the samples
    (a ``sum(...)`` yields one; a bare ``count_over_time`` would yield one
    per stream). A line-by-line fallback covers any other shape. Returns
    ``None`` if nothing parses — see :func:`_countOverTime` on why safe.
    """
    text = out.decode("utf-8", "replace").strip()
    if not text:
        return None
    samples: list[object] = []
    try:
        obj = json.loads(text)
        samples = obj if isinstance(obj, list) else [obj]
    except json.JSONDecodeError:
        # Fallback: some outputs really are one JSON object per line.
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                samples.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    total = 0
    found = False
    for sample in samples:
        value = sample.get("value") if isinstance(sample, dict) else None
        # Loki vector sample: value == [<unixSeconds>, "<count>"].
        if isinstance(value, list) and len(value) == 2:
            try:
                total += int(float(value[1]))
                found = True
            except (TypeError, ValueError):
                continue
    return total if found else None


def _queryWindowToFile(
    spec: FetchSpec, matcher: str, fromT: dt.datetime, toT: dt.datetime, outPath: Path
) -> int:
    """Fetch ``[fromT, toT)`` for one matcher into ``outPath``; return line count.

    A single ``query`` with ``--batch=SERVER_QUERY_CAP``. ``--forward`` =>
    ascending output; ``-o jsonl`` => one Loki API JSON object per line
    (keeps labels, esp. detected_level, intact). The caller decides whether
    to trust the result based on the returned count vs the batch size.
    """
    _run_logcli(
        spec,
        [
            "query",
            matcher,
            f"--from={_fmtLogcliTime(fromT)}",
            f"--to={_fmtLogcliTime(toT)}",
            "--limit=0",
            f"--batch={SERVER_QUERY_CAP}",
            "-o",
            "jsonl",
            "--forward",
        ],
        timeout=PER_POD_TIMEOUT_S,
        stdoutPath=outPath,
    )
    return _countLines(outPath)


def _countLines(path: Path) -> int:
    """Count newline-terminated lines in a file without loading it whole."""
    n = 0
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1 << 20)
            if not chunk:
                break
            n += chunk.count(b"\n")
    return n


def _appendFileInto(src: Path, dst: BinaryIO) -> None:
    """Append ``src``'s bytes to the already-open binary file ``dst``."""
    with open(src, "rb") as fh:
        shutil.copyfileobj(fh, dst)


@dataclass
class _PodFetch:
    """Outcome of fetching one pod's logs across all its chunks."""

    pod: str
    nbytes: int
    lines: int
    expected: int | None  # count_over_time oracle for the whole pod window
    complete: bool
    reason: str  # "" when complete; else why a chunk could not be reconciled


def _fetchOnePod(spec: FetchSpec, pod: str, outPath: Path) -> _PodFetch:
    """Fetch *all* of one pod's logs into ``outPath`` without dropping lines.

    logcli silently loses entries on wide, busy windows (grafana/loki#17270,
    a cross-stream cursor-advance bug that only bites when a query
    paginates). We sidestep it by building the output entirely from
    *single-batch* queries: presize each time-chunk by the count_over_time
    oracle, fetch it in one ``--batch`` request, and trust it only when
    ``got < SERVER_QUERY_CAP`` proves it didn't paginate. Anything bigger is
    split in time and retried; see :func:`_fetchWindowInto`.

    Output stays globally time-ascending (chunks are processed left→right,
    each ``--forward``) so the parser's ordering assumption still holds.
    """
    fromT = _parseIso(spec.fromIso)
    toT = _parseIso(spec.toIso)
    matcher = _matcher(spec, pod=pod)
    expected = _countOverTime(spec, matcher, fromT, toT)
    with open(outPath, "wb") as fh:
        lines, complete, reason = _fetchWindowInto(spec, matcher, fromT, toT, fh, expected)
    return _PodFetch(
        pod=pod,
        nbytes=outPath.stat().st_size,
        lines=lines,
        expected=expected,
        complete=complete,
        reason=reason,
    )


def _fetchWindowInto(
    spec: FetchSpec,
    matcher: str,
    fromT: dt.datetime,
    toT: dt.datetime,
    fh: BinaryIO,
    expected: int | None,
) -> tuple[int, bool, str]:
    """Fetch ``[fromT, toT)`` for one matcher, appending to open file ``fh``.

    Returns ``(linesWritten, complete, reason)``. ``expected`` is the
    count_over_time oracle for *this* window (``None`` => look it up). The
    invariant that makes this lossless: a window is only trusted when its
    single fetch returns fewer than one full batch of lines, which means
    logcli never advanced a batch cursor and so #17270 never fired.
    """
    if expected is None:
        expected = _countOverTime(spec, matcher, fromT, toT)
    if expected == 0:
        # Safe to skip the query outright: the oracle's range is padded to be
        # a strict superset of this window (see :func:`_countOverTime`), so a
        # zero here can't be hiding a line sitting on the left edge.
        return 0, True, ""
    span = (toT - fromT).total_seconds()
    # Oracle already proves this won't fit one batch: split up front rather
    # than waste a fetch we know will paginate (and be discarded).
    if expected is not None and expected >= SERVER_QUERY_CAP and span > MIN_SPLIT_S:
        return _splitWindowInto(spec, matcher, fromT, toT, fh, expected)

    # Chunk temps go in the system temp dir, NOT the pods dir: a crash mid-
    # fetch must never strand a ".chunk-*.jsonl" beside the real pod files,
    # where the parser (which globs pods/*.jsonl) would mistake it for a pod.
    # We append via copyfileobj, so the temp needn't share a filesystem.
    fd, tmpName = tempfile.mkstemp(prefix="ra-log-chunk-", suffix=".jsonl")
    os.close(fd)  # mkstemp opens it; _queryWindowToFile reopens to write
    tmpPath = Path(tmpName)
    try:
        got = _queryWindowToFile(spec, matcher, fromT, toT, tmpPath)
        if got < SERVER_QUERY_CAP:
            _appendFileInto(tmpPath, fh)  # one un-paginated batch — trusted
            return got, True, ""
        if span <= MIN_SPLIT_S:
            # >SERVER_QUERY_CAP lines from one pod in ≤MIN_SPLIT_S: an
            # implausible burst we can't fetch losslessly in one batch. Keep
            # what we got but flag it — never silently pretend it's whole.
            _appendFileInto(tmpPath, fh)
            return got, False, f"{got}+ lines in {span:.3f}s exceeds one batch and can't be split finer"
    finally:
        tmpPath.unlink(missing_ok=True)
    # got >= cap and we have room to split: the count under-counted (or was
    # unavailable). Discard the untrusted fetch and recurse on halves.
    return _splitWindowInto(spec, matcher, fromT, toT, fh, max(expected or 0, got))


def _splitWindowInto(
    spec: FetchSpec,
    matcher: str,
    fromT: dt.datetime,
    toT: dt.datetime,
    fh: BinaryIO,
    expected: int,
) -> tuple[int, bool, str]:
    """Split ``[fromT, toT)`` into equal-time sub-windows and fetch each.

    The half-open split tiles the window exactly (``[a, mid) ∪ [mid, b)``),
    so no entry is dropped or duplicated at a boundary. The number of parts
    is sized from the oracle to aim for ~``CHUNK_TARGET_LINES`` each; any
    sub-window that still overflows gets split again by :func:`_fetchWindowInto`.
    """
    span = (toT - fromT).total_seconds()
    nParts = 2
    if expected > 0:
        nParts = min(MAX_SPLIT_PARTS, max(2, math.ceil(expected / CHUNK_TARGET_LINES)))
    edges = [fromT + dt.timedelta(seconds=span * i / nParts) for i in range(nParts + 1)]
    total = 0
    complete = True
    reason = ""
    for a, b in zip(edges[:-1], edges[1:]):
        ln, ok, why = _fetchWindowInto(spec, matcher, a, b, fh, expected=None)
        total += ln
        if not ok:
            complete = False
            reason = reason or why
    return total, complete, reason


def fetchPodWindowInto(
    spec: FetchSpec, pod: str, fromT: dt.datetime, toT: dt.datetime, fh: BinaryIO
) -> tuple[int, bool, str]:
    """Append every app-log line of one pod's ``[fromT, toT)`` to open ``fh``.

    The live poller's building block: same lossless count-presized
    single-batch chunking as a full fetch (see :func:`_fetchWindowInto`),
    but appending an arbitrary window to an already-open file instead of
    owning a whole cache directory. Returns ``(lines, complete, reason)``.
    """
    return _fetchWindowInto(spec, _matcher(spec, pod=pod), fromT, toT, fh, expected=None)


def countPodWindow(spec: FetchSpec, pod: str, fromT: dt.datetime, toT: dt.datetime) -> int | None:
    """Exact server-side line count for one pod's ``[fromT, toT)``, or None.

    The count_over_time oracle (immune to #17270 — see
    :func:`_countOverTime`), exposed for the live poller's end-of-night
    verification pass: lines-appended-over-the-night is checked against
    this before a night dir is finalised as trustworthy.
    """
    return _countOverTime(spec, _matcher(spec, pod=pod), fromT, toT)


def _namespaceEventsMatcher(spec: FetchSpec) -> str:
    """LogQL matcher for the whole namespace's k8s/events stream.

    Unlike :func:`_eventsMatcher` this doesn't pin ``name=`` to one pod:
    the live poller fetches every pod's lifecycle events in one chunked
    query per tick (rather than one query per pod per tick) and splits
    the result by the ``name`` label afterwards.
    """
    return f'{{cluster="{spec.cluster}",namespace="{spec.namespace}",job="k8s/events"}}'


def fetchEventsWindowInto(
    spec: FetchSpec, fromT: dt.datetime, toT: dt.datetime, fh: BinaryIO
) -> tuple[int, bool, str]:
    """Append the namespace's k8s/events lines for ``[fromT, toT)`` to ``fh``.

    Chunked with the same lossless machinery as the app-log fetch: a
    per-exposure events window is a handful of lines, but the live
    poller's first catch-up tick can span most of a night, where a naive
    single query would paginate (and #17270 could bite).
    """
    return _fetchWindowInto(spec, _namespaceEventsMatcher(spec), fromT, toT, fh, expected=None)


def _fetchOnePodEvents(spec: FetchSpec, pod: str, outPath: Path) -> int:
    """Fetch one pod's k8s/events lines into ``outPath``; return line count.

    The ``k8s/events`` stream is low-volume — a pod's whole lifecycle
    (scheduling, image pulls, container start/stop, kills, OOMs) is a
    handful of lines over an exposure window and dozens over a night — so
    unlike the app-log stream it never approaches one batch and needs none
    of the count-presized chunking #17270 forces on ``_fetchOnePod``. One
    ``--forward`` single-batch query is enough; the ``--batch`` cap is a
    backstop so a pathological pod can't stream unbounded.

    Best-effort by contract (see :func:`fetchAll`): the caller treats any
    raised ``FetchError`` as "no lifecycle markers for this pod", never as
    a hard fetch failure — the app logs are what completeness is judged on.
    """
    matcher = _eventsMatcher(spec, pod)
    _run_logcli(
        spec,
        [
            "query",
            matcher,
            f"--from={spec.fromIso}",
            f"--to={spec.toIso}",
            "--limit=0",
            f"--batch={SERVER_QUERY_CAP}",
            "-o",
            "jsonl",
            "--forward",
        ],
        timeout=COUNT_TIMEOUT_S,
        stdoutPath=outPath,
    )
    return _countLines(outPath)


def _parseIso(s: str) -> dt.datetime:
    """Parse an ISO-8601 string into an aware UTC datetime."""
    t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return t.astimezone(dt.timezone.utc)


# ----- live night cache -----------------------------------------------------
#
# The live poller (see ``live.py``) maintains one all-pods window dir per
# night, at the ordinary window path for [noon UTC, noon UTC + 24h), and
# appends to its per-pod JSONL files every tick. While it does, a
# ``_live.json`` sidecar records how far the night has been fetched:
#
#   {
#     "version": 1,
#     "dayObs": 20260711,
#     "fromIso": "...", "toIso": "...",       # the nominal night window
#     "watermarkIso": "...",                  # all app logs <= this are on disk
#     "eventsWatermarkIso": "...",            # ditto for the k8s/events stream
#     "finalised": false,                     # true once the night is complete
#     "updatedAt": "...",
#     "pods": {"<pod>": {"watermarkIso": "...", "bytes": N, "lines": N,
#                         "eventBytes": N, "eventLines": N}},
#     "eventPods": {"<name>": {"eventBytes": N, "eventLines": N}},
#     "errors": {"<pod>": "..."},             # cumulative hard fetch failures
#     "incomplete_pods": {"<pod>": "..."}     # cumulative unreconcilable chunks
#   }
#
# ``pods`` holds pods that emitted *app logs*, and only those records
# carry a ``watermarkIso`` — the global watermark is the minimum over
# them. ``eventPods`` holds names seen only in the namespace's k8s/events
# stream: rescheduled pods, and non-Pod objects (ReplicaSets, Jobs) whose
# events that stream also carries. They are kept — breadth costs nothing
# and the parser ignores what it can't use — but they make no claim about
# app-log coverage, so they must not be able to hold the watermark back.
# A name promotes from ``eventPods`` into ``pods``, carrying its counters,
# the first time it appears in an app-log listing.
#
# The sidecar is the coordination point between the poller (single
# writer; atomic replace once per tick, only after the tick's bytes are
# on disk) and everyone else (readers): a byte recorded in ``pods`` is
# durably on disk, and a request window ending at or before
# ``watermarkIso`` can be served entirely from the night dir. Because
# the per-pod files are time-ascending JSONL, an arbitrary sub-window is
# extracted by binary-searching each file for the boundary offsets and
# copying the byte range — no index to maintain, no parsing.
#
# "Durably" here means the poller wrote and closed those bytes before it
# published the count — enough that a process restart (the case that
# happens) recovers exactly, via truncation back to the recorded counts.
# Neither the appends nor the sidecar replace are fsync'd, so a machine
# losing power could in principle land the sidecar without the bytes;
# recovery would then leave a short file the finalisation audit catches.
#
# A dir carrying this sidecar (live *or* finalised) is deliberately
# excluded from superset reuse: handing a whole night to the parser to
# answer a five-minute question would take minutes, while slicing is
# near-instant. ``fetchAll`` consults the slice path before the superset
# path, so every contained request is still served without touching Loki.

LIVE_SIDECAR_NAME = "_live.json"
LIVE_SIDECAR_VERSION = 1

# One lock per window directory, guarding everything that writes into it.
# Two request threads asking for the same window used to race: both would
# find no cache, and both would then write the same pods/<pod>.jsonl
# files — a fresh fetch against a slice, or two slices against each
# other, interleaving bytes and clearing each other's .partial flag. The
# window is the unit because the window is what a directory holds; the
# loser simply waits and then takes the winner's result as an exact hit,
# which is also what makes a duplicate fetch cost nothing.
_windowLocks: dict[Path, threading.RLock] = {}
_windowLocksGuard = threading.Lock()


def windowWriteLock(windowDir: Path) -> threading.RLock:
    """The process-wide write lock for one cache window directory.

    Re-entrant so that nested acquisition — ``fetchAll`` holds the
    requested window's lock across a slice that can target that same
    window — is safe by construction rather than by everyone remembering
    the ordering. The registry only ever grows: one small entry per
    distinct window this process has written, which is cheap enough not
    to be worth reclaiming.
    """
    with _windowLocksGuard:
        lock = _windowLocks.get(windowDir)
        if lock is None:
            lock = threading.RLock()
            _windowLocks[windowDir] = lock
        return lock


def readLiveSidecar(nightDir: Path) -> dict | None:
    """Return the parsed ``_live.json`` for a night dir, or ``None``.

    Best-effort by design: a missing, unparseable, or wrong-version
    sidecar means "not a usable live night dir" — callers fall back to
    the ordinary fetch paths rather than failing the request.
    """
    p = nightDir / LIVE_SIDECAR_NAME
    try:
        sidecar = json.loads(p.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(sidecar, dict) or sidecar.get("version") != LIVE_SIDECAR_VERSION:
        return None
    if not sidecar.get("fromIso") or not sidecar.get("watermarkIso"):
        return None
    return sidecar


def writeLiveSidecar(nightDir: Path, sidecar: dict) -> None:
    """Atomically replace a night dir's ``_live.json``.

    Written via a temp file + ``os.replace`` so a reader can never see a
    half-written sidecar — it observes either the previous tick's state
    or this one's, both of which under-promise relative to the bytes
    actually on disk.
    """
    target = nightDir / LIVE_SIDECAR_NAME
    fd, tmpName = tempfile.mkstemp(prefix="_live-", suffix=".json", dir=nightDir)
    tmpPath = Path(tmpName)
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(sidecar, fh, indent=2)
        os.replace(tmpPath, target)
    finally:
        tmpPath.unlink(missing_ok=True)


def firstOffsetAtOrAfter(fh: BinaryIO, target: dt.datetime, limit: int) -> int:
    """Byte offset of the first line in ``fh`` with timestamp >= ``target``.

    ``fh`` is an open Loki JSONL file in ``--forward`` (time-ascending)
    order; ``limit`` bounds the search to the first ``limit`` bytes — the
    poller may be appending beyond that (including a partial line), so
    everything past the recorded byte count is treated as not there.
    Returns ``limit`` when every line in range is earlier than ``target``.

    Binary search over byte positions, resolving each probe to the next
    line boundary. The probe seeks to ``pos - 1`` so a probe landing
    exactly on a line start doesn't skip that line.
    """

    def lineStartAtOrAfter(pos: int) -> int:
        if pos <= 0:
            return 0
        fh.seek(pos - 1)
        fh.readline()
        return fh.tell()

    def timestampAt(start: int) -> dt.datetime:
        fh.seek(start)
        raw = fh.readline()
        obj = json.loads(raw)
        return _parseLokiTimestamp(obj["timestamp"])

    lo, hi = 0, limit
    # Invariants: every line starting before ``lo`` has ts < target, and
    # the answer is the first line boundary at or after ``hi``'s final
    # value — see the return below.
    while lo < hi:
        mid = (lo + hi) // 2
        start = lineStartAtOrAfter(mid)
        if start >= limit:
            hi = mid
            continue
        fh.seek(start)
        line = fh.readline()
        if start + len(line) > limit:
            # The line straddles the recorded byte count — a concurrent
            # append in progress. Beyond the durable range; not there.
            hi = mid
            continue
        if timestampAt(start) < target:
            lo = start + len(line)
        else:
            hi = mid
    return min(lineStartAtOrAfter(lo), limit)


def findNightDirCovering(cluster: str, namespace: str, fromT: dt.datetime, toT: dt.datetime) -> Path | None:
    """Return the live/finalised night dir fully covering ``[fromT, toT)``.

    Coverage means the night's window start is at or before ``fromT``
    *and* the recorded watermark is at or past ``toT`` — i.e. every line
    the request could want is already durably on disk. Nights don't
    overlap, so the first match is the only one.
    """
    base = cache_root() / cluster / namespace
    if not base.exists():
        return None
    for window in base.iterdir():
        if not window.is_dir():
            continue
        sidecar = readLiveSidecar(window)
        if sidecar is None:
            continue
        try:
            nightFrom = _parseIso(sidecar["fromIso"])
            watermark = _parseIso(sidecar["watermarkIso"])
        except (KeyError, ValueError):
            continue
        if nightFrom <= fromT and toT <= watermark:
            return window
    return None


def _sliceFileByTime(
    src: Path, dst: Path, fromT: dt.datetime, toT: dt.datetime, limit: int
) -> tuple[int, int]:
    """Copy ``src``'s lines with ``fromT <= ts < toT`` to ``dst``.

    ``limit`` is the durable byte count from the sidecar — bytes past it
    (a concurrent append) are ignored. Returns ``(bytes, lines)`` copied;
    ``(0, 0)`` means ``dst`` was not created.
    """
    if src.resolve() == dst.resolve():
        # Opening dst "wb" would truncate src before a single byte was
        # read, silently emptying the file we were asked to copy. Callers
        # are supposed to prevent this (see materializeNightSlice); this
        # is the backstop that keeps a bug there from destroying data.
        raise FetchError(f"refusing to slice {src} into itself")
    limit = min(limit, src.stat().st_size)
    if limit <= 0:
        return 0, 0
    with open(src, "rb") as fh:
        a = firstOffsetAtOrAfter(fh, fromT, limit)
        b = firstOffsetAtOrAfter(fh, toT, limit)
        if b <= a:
            return 0, 0
        fh.seek(a)
        remaining = b - a
        lines = 0
        with open(dst, "wb") as out:
            while remaining > 0:
                chunk = fh.read(min(1 << 20, remaining))
                if not chunk:
                    break
                out.write(chunk)
                lines += chunk.count(b"\n")
                remaining -= len(chunk)
    return b - a, lines


def materializeNightSlice(nightDir: Path, spec: FetchSpec) -> tuple[Path, dict]:
    """Extract ``spec``'s window from a live night dir into a normal cache.

    The result is byte-identical to what a fresh Loki fetch of the same
    window would have produced (the night dir holds every line, in the
    same ``--forward`` JSONL shape), laid out as an ordinary exposure
    cache at the requested window's own path — so everything downstream
    (parsing, superset reuse, the cache listing, deletion) treats it as
    a first-class window and later identical requests exact-hit it.

    Call under :func:`windowWriteLock` for the destination window (which
    is what :func:`fetchAll` does): two threads materializing the same
    slice would otherwise interleave bytes in the same pod files.
    """
    t0 = time.time()
    sidecar = readLiveSidecar(nightDir)
    if sidecar is None:
        raise FetchError(f"{nightDir} has no usable {LIVE_SIDECAR_NAME}")
    if sidecar.get("rewritingPod"):
        # Re-checked against *this* read of the sidecar, not only the one
        # ``_tryNightSlice`` gated on: acquiring the destination window's
        # lock can block for as long as another thread's slice takes, and
        # end-of-night verification can start swapping a pod's file in
        # that gap. The slice would then honour that pod's zeroed byte
        # count by omitting it — and be written as complete, because
        # finalisation clears the pod's error flags before refetching.
        raise FetchError(f"{nightDir} is rewriting {sidecar['rewritingPod']}; refusing to slice it")
    fromT = _parseIso(spec.fromIso)
    toT = _parseIso(spec.toIso)
    requestedDir = windowCachePath(spec.cluster, spec.namespace, spec.fromIso, spec.toIso, spec.podRegex)
    if requestedDir.resolve() == nightDir.resolve():
        # The destination *is* the source: every pod file would be opened
        # for writing while being read, emptying the night. Reachable when
        # the night's watermark has reached its end but it hasn't been
        # finalised yet (so the exact-hit check upstream found no
        # _meta.json) and the request is the night's own all-pods window.
        # Nothing to extract anyway — the night dir already is that window.
        raise FetchError(f"night slice for {spec.fromIso}..{spec.toIso} would overwrite {nightDir}")
    ensureWindowCacheDir(spec.cluster, spec.namespace, spec.fromIso, spec.toIso, spec.podRegex)
    partialPath = requestedDir / PARTIAL_FLAG
    partialPath.write_text("")
    # Deliberately no try/finally around the flag: if the copy raises,
    # the flag must *stay*, so a half-copied window can never be mistaken
    # for a cache hit. The fallback fetch — or the next slice attempt —
    # rewrites the directory and clears it then.
    meta = _sliceNightInto(nightDir, sidecar, spec, requestedDir, fromT, toT, t0)
    partialPath.unlink(missing_ok=True)
    return requestedDir, meta


def _sliceNightInto(
    nightDir: Path,
    sidecar: dict,
    spec: FetchSpec,
    requestedDir: Path,
    fromT: dt.datetime,
    toT: dt.datetime,
    t0: float,
) -> dict:
    """Copy the byte ranges and write the slice's ``_meta.json``."""
    podsDir = requestedDir / PODS_DIR_NAME
    podsEventsDir = requestedDir / PODS_EVENTS_DIR_NAME
    podsDir.mkdir(parents=True, exist_ok=True)
    podsEventsDir.mkdir(parents=True, exist_ok=True)

    # Loki pod-regex matchers are RE2 and fully anchored; fullmatch is
    # the Python equivalent, so a filtered (night-mode) slice keeps
    # exactly the pods a real filtered fetch would have listed.
    podFilter = re.compile(spec.podRegex) if spec.podRegex else None

    podRecords = sidecar.get("pods") or {}
    perPodBytes: dict[str, int] = {}
    perPodLines: dict[str, int] = {}
    perPodEventLines: dict[str, int] = {}
    totalBytes = 0
    for pod, record in sorted(podRecords.items()):
        if podFilter is not None and podFilter.fullmatch(pod) is None:
            continue
        src = nightDir / PODS_DIR_NAME / f"{pod}.jsonl"
        if not src.exists():
            if int(record.get("bytes") or 0) > 0:
                # The sidecar says this pod has lines: the night is being
                # deleted under us (evicted, say). Skipping it would write
                # a short slice as complete, and every later request would
                # take it as an exact hit.
                raise FetchError(f"{src} is gone; {nightDir} was deleted mid-slice")
            continue
        nbytes, lines = _sliceFileByTime(
            src, podsDir / f"{pod}.jsonl", fromT, toT, int(record.get("bytes") or 0)
        )
        if lines == 0:
            (podsDir / f"{pod}.jsonl").unlink(missing_ok=True)
            continue
        perPodBytes[pod] = nbytes
        perPodLines[pod] = lines
        totalBytes += nbytes
        # Events only for pods that emitted app logs in the window —
        # mirroring a real fetch, which enumerates pods via the app-log
        # series listing before fetching either stream. (The night dir
        # also holds lifecycle events for non-pod objects; those have no
        # app-log file, so they never reach a slice.)
        evSrc = nightDir / PODS_EVENTS_DIR_NAME / f"{pod}.jsonl"
        if evSrc.exists():
            _, evLines = _sliceFileByTime(
                evSrc, podsEventsDir / f"{pod}.jsonl", fromT, toT, int(record.get("eventBytes") or 0)
            )
            if evLines:
                perPodEventLines[pod] = evLines
            else:
                (podsEventsDir / f"{pod}.jsonl").unlink(missing_ok=True)

    pods = sorted(perPodBytes)
    # A previous attempt on this window (a slice that failed part-way, or
    # a fetch against an older schema) may have left pod files the night
    # dir has nothing to say about. summarizeAll reads the directory, not
    # pods.txt, so anything stale left here would be parsed as part of
    # this window.
    _pruneStalePodFiles(podsDir, set(pods))
    _pruneStalePodFiles(podsEventsDir, set(perPodEventLines))
    (requestedDir / PODS_LIST_NAME).write_text("\n".join(pods) + "\n")

    # The night's cumulative fall-short maps are inherited for every pod
    # the slice's filter admits — not narrowed to the window: a pod whose
    # fetch failed at *some* point in the night may be missing lines
    # anywhere, including here, and a short slice must not pass for
    # complete. Pods outside the filter can't affect this slice's data,
    # so a filtered (night-mode) slice drops their entries rather than
    # inheriting alarms about pods it doesn't contain.
    def _inherited(m: dict | None) -> dict[str, str]:
        return {
            p: why for p, why in (m or {}).items() if podFilter is None or podFilter.fullmatch(p) is not None
        }

    errors = _inherited(sidecar.get("errors"))
    incompletePods = _inherited(sidecar.get("incomplete_pods"))
    meta = {
        "spec": asdict(spec),
        "fetchSchemaVersion": CACHE_SCHEMA_VERSION,
        "fetched_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "elapsed_s": time.time() - t0,
        "pod_count": len(pods),
        "total_bytes": totalBytes,
        "pod_bytes": perPodBytes,
        "pod_lines": perPodLines,
        "pod_expected": {},
        "errors": errors,
        "incomplete_pods": incompletePods,
        "fetchComplete": not errors and not incompletePods,
        "pod_event_lines": perPodEventLines,
        "event_errors": {},
        "window_in_past": True,
        "fromCache": False,
        "cacheReuse": "night-slice",
        "sliceSource": str(nightDir),
    }
    (requestedDir / META_NAME).write_text(json.dumps(meta, indent=2))
    return meta


def _pruneStalePodFiles(podsDir: Path, keep: set[str]) -> None:
    """Remove ``<podsDir>/*.jsonl`` for pods not in ``keep``."""
    for f in podsDir.glob("*.jsonl"):
        if f.stem not in keep:
            f.unlink(missing_ok=True)


def liveNightMeta(
    sidecar: dict,
    spec: FetchSpec,
    *,
    podExpected: dict[str, int] | None = None,
    elapsedS: float = 0.0,
) -> dict:
    """Build a normal ``_meta.json`` body from a live night's sidecar.

    One builder for both users so a night dir is described the same way
    whether it is being finalised (the poller writes this to disk, adding
    the ``count_over_time`` audit in ``podExpected``) or handed straight
    to a caller asking for the night's own window before finalisation.
    The result is deliberately indistinguishable from a batch fetch's
    meta apart from ``liveBuilt``, so every downstream consumer — the
    cache listing, LRU eviction, deletion, the rebuild paths — treats it
    as an ordinary window.
    """
    pods: dict[str, dict] = sidecar.get("pods") or {}
    errors = dict(sidecar.get("errors") or {})
    incomplete = dict(sidecar.get("incomplete_pods") or {})
    return {
        "spec": asdict(spec),
        "fetchSchemaVersion": CACHE_SCHEMA_VERSION,
        "fetched_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "elapsed_s": elapsedS,
        "pod_count": len(pods),
        "total_bytes": sum(int(r.get("bytes") or 0) for r in pods.values()),
        "pod_bytes": {p: int(r.get("bytes") or 0) for p, r in pods.items()},
        "pod_lines": {p: int(r.get("lines") or 0) for p, r in pods.items()},
        "pod_expected": dict(podExpected or {}),
        "errors": errors,
        "incomplete_pods": incomplete,
        "fetchComplete": not errors and not incomplete,
        "pod_event_lines": {p: int(r.get("eventLines") or 0) for p, r in pods.items()},
        "event_errors": {},
        "window_in_past": True,
        "fromCache": False,
        "cacheReuse": "none",
        "liveBuilt": True,
    }


def _utcNow() -> dt.datetime:
    """The wall clock, as one function so tests can stand in for it."""
    return dt.datetime.now(dt.timezone.utc)


def _nightHasEnded(sidecar: dict) -> bool:
    """True once the night a sidecar describes is over by the clock."""
    try:
        return _parseIso(sidecar["toIso"]) <= _utcNow()
    except (KeyError, ValueError):
        return False


def _liveDirRefusal(requestedDir: Path) -> str:
    """Why a fresh fetch into ``requestedDir``, a live night dir, is refused."""
    sidecar = readLiveSidecar(requestedDir)
    if sidecar is not None and not sidecar.get("finalised") and _nightHasEnded(sidecar):
        return (
            f"dayObs {sidecar.get('dayObs')} has ended but its logs are still being pulled from Loki "
            f"(on disk through {sidecar.get('watermarkIso')}); try again in a few minutes"
        )
    return (
        f"{requestedDir} is a live night directory maintained by the poller; "
        "refusing to overwrite it with a fresh fetch"
    )


def _findNightDirTouching(cluster: str, namespace: str, fromT: dt.datetime) -> tuple[Path, dict] | None:
    """Return the ``(dir, sidecar)`` of the night dir whose span holds ``fromT``.

    Weaker than :func:`findNightDirCovering`: the caller decides what to
    do about the request's *end* (full coverage, or clamping the night's
    own window to the watermark). Nights don't overlap, so the first
    match is the only one.
    """
    base = cache_root() / cluster / namespace
    if not base.exists():
        return None
    for window in base.iterdir():
        if not window.is_dir():
            continue
        sidecar = readLiveSidecar(window)
        if sidecar is None:
            continue
        try:
            nightFrom = _parseIso(sidecar["fromIso"])
            nightTo = _parseIso(sidecar["toIso"])
        except (KeyError, ValueError):
            continue
        if nightFrom <= fromT < nightTo:
            return window, sidecar
    return None


def _tryNightSlice(spec: FetchSpec) -> tuple[Path, dict] | None:
    """Serve ``spec`` from a live/finalised night dir, or return ``None``.

    Two windows qualify:

    * one the watermark fully covers — sliced as asked (works for both
      all-pods and ``podRegex`` requests; the night dir's pod set is a
      superset of any filter, and the slice applies the filter);
    * the night's *own* window while the night is still in progress
      (night mode on the current dayObs) — sliced clamped to the
      watermark, i.e. "the night so far". Only the full night window
      gets this treatment: silently clamping an arbitrary user window
      would hand back less than was asked for with nothing to say so.

    Any slice failure returns ``None`` — the ordinary fetch paths are
    the fallback, and the worst case is the fetch that would have
    happened anyway.
    """
    found = _findNightDirTouching(spec.cluster, spec.namespace, _parseIso(spec.fromIso))
    if found is None:
        return None
    nightDir, sidecar = found
    if sidecar.get("rewritingPod"):
        # End-of-night verification is replacing a pod's file wholesale
        # (see live._refetchWholePod). Its record currently claims zero
        # bytes, which a slice would honour by omitting the pod — and
        # that slice would be written as complete and reused forever.
        # Fall back to an ordinary fetch for the minutes this takes.
        return None
    try:
        watermark = _parseIso(sidecar["watermarkIso"])
    except (KeyError, ValueError):
        return None
    if _parseIso(spec.toIso) <= watermark:
        sliceSpec = spec
    elif (
        spec.fromIso == sidecar["fromIso"] and spec.toIso == sidecar["toIso"] and not _nightHasEnded(sidecar)
    ):
        # Only while the night is in progress. A night that has ended
        # with its watermark short of its end is being re-pulled from
        # Loki (or awaits the orphan sweep); the user asked for the whole
        # night, and a clamped slice would be served as it, complete.
        if watermark <= _parseIso(spec.fromIso):
            return None  # nothing fetched yet
        sliceSpec = replace(spec, toIso=sidecar["watermarkIso"])
    else:
        return None
    # A repeat of the same request against an unchanged watermark lands
    # on a slice that already exists — reuse it rather than re-copying.
    target = windowCachePath(
        sliceSpec.cluster, sliceSpec.namespace, sliceSpec.fromIso, sliceSpec.toIso, sliceSpec.podRegex
    )
    # fetchAll's lock is on the *requested* window path. In the clamped
    # branch the slice lands somewhere else — [nightStart, watermark] —
    # which a direct request for that same window locks as its own
    # requested path, so without this a clamped night-mode open and a
    # direct fetch of "the night so far" could interleave bytes in the
    # same pod files. Re-entrant, so the common (unclamped) case, where
    # target IS the already-locked requested dir, costs nothing.
    with windowWriteLock(target):
        # Serving anything out of this night counts as using the night
        # itself. Without this only the slice's own sidecar is touched,
        # so a finalised night whose slices are in daily use looks
        # untouched to LRU eviction and is reclaimed before them — the
        # expensive thing evicted to keep the cheap derivatives that
        # cannot be rebuilt without it.
        markCacheViewed(nightDir)
        if (target / META_NAME).exists() and not (target / PARTIAL_FLAG).exists():
            try:
                meta = json.loads((target / META_NAME).read_text())
            except (OSError, json.JSONDecodeError):
                meta = None
            if meta and meta.get("fetchSchemaVersion") == CACHE_SCHEMA_VERSION:
                meta["fromCache"] = True
                meta["cacheReuse"] = "exact"
                markCacheViewed(target)
                return target, meta
        if target.resolve() == nightDir.resolve():
            # The request *is* the night's own window, and the night dir
            # already holds exactly that — hand it over rather than copying
            # it onto itself (which would truncate every pod file as it read
            # it). A finalised night takes the exact-hit branch above; this
            # covers the gap between the watermark reaching night end and
            # finalisation writing _meta.json, which is where the
            # --live-day-obs staging mode parks permanently.
            return nightDir, liveNightMeta(sidecar, sliceSpec)
        try:
            sliced = materializeNightSlice(nightDir, sliceSpec)
        except Exception as e:  # noqa: BLE001 — slice is an optimisation
            log.warning("night-slice from %s failed (%s); falling back to a fetch", nightDir, e)
            return None
        markCacheViewed(target)
        return sliced


def findSupersetCache(
    cluster: str,
    namespace: str,
    fromIso: str,
    toIso: str,
    podRegex: str | None = None,
) -> Path | None:
    """Return the *smallest* cached window that fully contains [fromIso, toIso].

    A cache directory is considered usable only if it has a valid ``_meta.json``
    and no ``.partial`` flag. Returns ``None`` if no superset is on disk.

    Pod-filter compatibility: only cache entries whose stored
    ``spec.podRegex`` matches the requested one are considered. An
    exposure-mode (all-pods) cache is NOT a valid superset for a
    night-mode (AOS-only) request, because the on-disk pod sets differ.
    """
    fromT = _parseIso(fromIso)
    toT = _parseIso(toIso)
    base = cache_root() / cluster / namespace
    if not base.exists():
        return None
    candidates: list[tuple[dt.timedelta, Path]] = []
    # When night-mode (podRegex set), candidates live under base/<window>/pods=<slug>/.
    # When exposure-mode (no podRegex), candidates live under base/<window>/.
    # Walk both depths so each mode finds its own kind.
    windowDirs: list[Path] = []
    if podRegex is None:
        # Live-built night dirs (active or finalised, marked by their
        # _live.json sidecar) are excluded: parsing a whole night to
        # answer a contained window takes minutes, and fetchAll's slice
        # path — consulted before this one — already serves those
        # requests near-instantly.
        windowDirs = [d for d in base.iterdir() if d.is_dir() and not (d / LIVE_SIDECAR_NAME).exists()]
    else:
        for d in _subdirs(base):
            # _subdirs: a window evicted on another thread mid-walk is skipped, not raised on.
            for inner in _subdirs(d):
                if inner.name.startswith("pods="):
                    windowDirs.append(inner)
    for window in windowDirs:
        metaP = window / META_NAME
        if not metaP.exists() or (window / PARTIAL_FLAG).exists():
            continue
        try:
            meta = json.loads(metaP.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if meta.get("fetchSchemaVersion") != CACHE_SCHEMA_VERSION:
            continue  # older (possibly truncated) cache — re-fetch, don't reuse
        specMeta = meta.get("spec") or {}
        if specMeta.get("podRegex") != podRegex:
            continue  # different filter scope; on-disk pod set is different
        cFromIso = specMeta.get("fromIso")
        cToIso = specMeta.get("toIso")
        if not cFromIso or not cToIso:
            continue
        try:
            cFrom = _parseIso(cFromIso)
            cTo = _parseIso(cToIso)
        except ValueError:
            continue
        if cFrom <= fromT and toT <= cTo:
            candidates.append((cTo - cFrom, window))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0])
    return candidates[0][1]


def fetchAll(
    spec: FetchSpec,
    progress: Callable[[str, int, int], None] | None = None,
    forceRefresh: bool = False,
) -> tuple[Path, dict]:
    """Fetch (or load from cache) the full log set for `spec`.

    Returns a ``(cacheDir, meta)`` tuple. ``cacheDir`` is the directory the
    caller should read pod files from — typically the exact-spec dir, but on
    a superset cache hit it points to whichever wider window we found.

    Serialised per requested window (see :func:`windowWriteLock`): a
    second caller asking for a window someone else is already fetching or
    slicing blocks until they're done, and then takes their result as an
    ordinary cache hit rather than writing the same files underneath
    them. The wait is the price of the fetch it would have duplicated.

    The window returned is stamped as viewed before it is handed back
    (under its write lock, except a superset's), so an eviction pass
    running meanwhile keeps it: the caller has not yet had a chance to
    say it is using it.
    """
    requestedDir = windowCachePath(spec.cluster, spec.namespace, spec.fromIso, spec.toIso, spec.podRegex)
    with windowWriteLock(requestedDir):
        return _fetchAllLocked(spec, requestedDir, progress, forceRefresh)


def _fetchAllLocked(
    spec: FetchSpec,
    requestedDir: Path,
    progress: Callable[[str, int, int], None] | None,
    forceRefresh: bool,
) -> tuple[Path, dict]:
    """:func:`fetchAll`'s body, under the requested window's write lock."""
    metaPath = requestedDir / META_NAME
    partialPath = requestedDir / PARTIAL_FLAG

    windowEnd = _parseIso(spec.toIso)
    windowInPast = _utcNow() > windowEnd

    # Cache eligibility is the same for both modes: only honour a cache
    # if the window is fully in the past. For night mode this means the
    # current/in-progress dayObs always triggers a fresh fetch — a
    # cached snapshot from earlier in the same night would miss every
    # exposure logged since then. For exposure mode the window-must-end-
    # in-the-past rule already covered this; we just no longer make an
    # exception for the podRegex case.
    cacheEligible = (not forceRefresh) and windowInPast
    if cacheEligible:
        # Exact-spec cache hit? Only honour it if the cache was written by
        # the current fetch schema — an older (v1) cache may be truncated,
        # so we fall through and re-fetch rather than re-serve it.
        if requestedDir.exists() and metaPath.exists() and not partialPath.exists():
            # A meta we can't parse means the same thing as one that
            # isn't there: no usable cache. Every other reader treats it
            # that way; raising out of here instead would turn a
            # truncated file (a full disk, a killed writer) into a 500 on
            # every future request for that window, with no way back
            # except finding and deleting the directory by hand.
            try:
                meta = json.loads(metaPath.read_text())
            except (OSError, json.JSONDecodeError):
                meta = None
            if meta is not None and meta.get("fetchSchemaVersion") == CACHE_SCHEMA_VERSION:
                meta["fromCache"] = True
                meta["cacheReuse"] = "exact"
                markCacheViewed(requestedDir)
                return requestedDir, meta
    # A live-built night dir serves contained windows by slicing —
    # near-instant, no Loki round trip. Deliberately *outside* the
    # cacheEligible gate: an in-progress night's own window (night mode
    # on the current dayObs) ends in the future, but is legitimately
    # served clamped to the watermark — "the night so far".
    if not forceRefresh:
        sliced = _tryNightSlice(spec)
        if sliced is not None:
            return sliced
    if cacheEligible:
        # Otherwise, look for a wider cached window that contains us.
        # Superset reuse is only honoured when the pod-filter matches;
        # otherwise an exposure-mode (all-pods) window could pretend to
        # contain a night-mode (AOS-only) window and vice-versa, even
        # though their on-disk contents differ.
        superset = findSupersetCache(spec.cluster, spec.namespace, spec.fromIso, spec.toIso, spec.podRegex)
        if superset is not None:
            # Stamped before the meta is read, so an eviction pass that
            # reaches it from here on keeps it (see evictToFit).
            # findSupersetCache already parsed this meta, but it can be
            # deleted or rewritten between then and here; an unreadable
            # one just means "no superset after all", not a 500.
            markCacheViewed(superset)
            try:
                meta = loadCacheMeta(superset)
            except (OSError, json.JSONDecodeError, FileNotFoundError):
                meta = None
            if meta is not None:
                meta["fromCache"] = True
                meta["cacheReuse"] = "superset"
                meta["cacheReusePath"] = str(superset)
                return superset, meta

    # No usable cache — fetch fresh into the requested dir. Unless the
    # poller owns it: a fresh fetch opens every pods/<pod>.jsonl "wb",
    # which against a live night dir means truncating files the poller is
    # concurrently appending to. Refusing loudly beats corrupting the
    # night. (Normally unreachable — the slice path above serves these —
    # but forceRefresh skips it, and so does an unparseable sidecar.)
    if (requestedDir / LIVE_SIDECAR_NAME).exists():
        raise FetchError(_liveDirRefusal(requestedDir))
    ensureWindowCacheDir(spec.cluster, spec.namespace, spec.fromIso, spec.toIso, spec.podRegex)
    podsDir = requestedDir / PODS_DIR_NAME
    podsEventsDir = requestedDir / PODS_EVENTS_DIR_NAME
    podsListPath = requestedDir / PODS_LIST_NAME
    partialPath.write_text("")
    podsDir.mkdir(parents=True, exist_ok=True)
    podsEventsDir.mkdir(parents=True, exist_ok=True)

    t0 = time.time()
    pods = listPods(spec)
    if not pods:
        _warnNoPods(spec)
    podsListPath.write_text("\n".join(pods) + "\n")
    # A previous attempt on this window (a fetch that died, or a night
    # slice that failed part-way) may have left pod files behind.
    # summarizeAll reads the directory rather than pods.txt, so anything
    # stale here would be parsed as part of this window.
    _pruneStalePodFiles(podsDir, set(pods))
    _pruneStalePodFiles(podsEventsDir, set(pods))

    perPodBytes: dict[str, int] = {}
    perPodLines: dict[str, int] = {}
    perPodExpected: dict[str, int] = {}
    totalBytes = 0
    # Two distinct ways a fetch falls short, both surfaced loudly downstream:
    #   errors          — a hard logcli failure (timeout, transient 5xx)
    #   incompletePods  — chunks that couldn't be reconciled to a single-batch
    #                     guarantee, i.e. data #17270 may have eaten
    errors: dict[str, str] = {}
    incompletePods: dict[str, str] = {}

    with ThreadPoolExecutor(max_workers=spec.workers) as ex:
        futures = {ex.submit(_fetchOnePod, spec, pod, podsDir / f"{pod}.jsonl"): pod for pod in pods}
        for i, fut in enumerate(as_completed(futures), 1):
            pod = futures[fut]
            try:
                res = fut.result()
                perPodBytes[pod] = res.nbytes
                perPodLines[pod] = res.lines
                if res.expected is not None:
                    perPodExpected[pod] = res.expected
                totalBytes += res.nbytes
                if not res.complete:
                    incompletePods[pod] = res.reason or "chunks could not be reconciled"
            except Exception as e:  # noqa: BLE001 - collect, don't bail
                # Hard per-pod failure. A streamed query may have left a
                # partial file behind; count whatever bytes landed.
                errors[pod] = str(e)
                partialFile = podsDir / f"{pod}.jsonl"
                partialBytes = partialFile.stat().st_size if partialFile.exists() else 0
                perPodBytes[pod] = partialBytes
                totalBytes += partialBytes
            if progress is not None:
                progress(pod, i, len(pods))

    # Second, far cheaper pass: each pod's k8s/events lifecycle stream into
    # the parallel pods_events/ tree. Auxiliary by design — a failure here
    # is recorded but never flips fetchComplete or strands the fetch; it
    # just means that pod gets no restart/kill/OOM markers on the timeline.
    perPodEventLines: dict[str, int] = {}
    eventErrors: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=spec.workers) as ex:
        eventFutures = {
            ex.submit(_fetchOnePodEvents, spec, pod, podsEventsDir / f"{pod}.jsonl"): pod for pod in pods
        }
        for evFut in as_completed(eventFutures):
            pod = eventFutures[evFut]
            try:
                perPodEventLines[pod] = evFut.result()
            except Exception as e:  # noqa: BLE001 - auxiliary; collect, don't bail
                eventErrors[pod] = str(e)

    elapsed = time.time() - t0
    log.info(
        "Fetched %s/%s %s to %s: %d pods, %d lines, %s in %.1fs",
        spec.cluster,
        spec.namespace,
        spec.fromIso,
        spec.toIso,
        len(pods),
        sum(perPodLines.values()),
        humanBytes(totalBytes).strip(),
        elapsed,
    )
    for label, failures in (("failed", errors), ("could not be fetched losslessly", incompletePods)):
        if failures:
            first = next(iter(sorted(failures)))
            log.warning("%d pod(s) %s; e.g. %s: %s", len(failures), label, first, failures[first])
    if eventErrors:
        first = next(iter(sorted(eventErrors)))
        log.warning(
            "k8s/events fetch failed for %d pod(s); e.g. %s: %s", len(eventErrors), first, eventErrors[first]
        )
    meta = {
        "spec": asdict(spec),
        "fetchSchemaVersion": CACHE_SCHEMA_VERSION,
        "fetched_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "elapsed_s": elapsed,
        "pod_count": len(pods),
        "total_bytes": totalBytes,
        "pod_bytes": perPodBytes,
        "pod_lines": perPodLines,
        # count_over_time oracle per pod (when available) — lets a human (or
        # test) sanity-check lines-written against what Loki says was there.
        "pod_expected": perPodExpected,
        "errors": errors,
        "incomplete_pods": incompletePods,
        # True iff every pod's logs were fetched in full: no hard failure and
        # every chunk proved lossless. Either map non-empty => missing data.
        # Deliberately ignores the k8s/events pass below — that stream is
        # auxiliary, so a gap in it is not "missing data" for the window.
        "fetchComplete": not errors and not incompletePods,
        # k8s/events lifecycle stream (auxiliary): lines fetched per pod, and
        # any per-pod fetch error. Neither gates fetchComplete.
        "pod_event_lines": perPodEventLines,
        "event_errors": eventErrors,
        "window_in_past": windowInPast,
        "fromCache": False,
        "cacheReuse": "none",
    }
    metaPath.write_text(json.dumps(meta, indent=2))
    partialPath.unlink(missing_ok=True)
    markCacheViewed(requestedDir)
    return requestedDir, meta


def loadPodLogPath(cacheDir: Path, pod: str) -> Path:
    return cacheDir / PODS_DIR_NAME / f"{pod}.jsonl"


def loadCacheMeta(cacheDir: Path) -> dict:
    metaPath = cacheDir / META_NAME
    if not metaPath.exists():
        raise FileNotFoundError(metaPath)
    return json.loads(metaPath.read_text())


def cacheDuSizeBytes(root: Path) -> int:
    """Return on-disk size of the entire cache tree under `root`."""
    return cacheSizes(root)[0]


def diskUsage(root: Path) -> tuple[int, int]:
    """``(used, free)`` bytes on the filesystem holding ``root``.

    ``free`` is what an unprivileged writer can still use. The app does
    not run as root, so blocks the filesystem reserves for root are as
    good as full.
    """
    usage = shutil.disk_usage(root)
    return usage.used, usage.free


def cacheSizes(root: Path) -> tuple[int, dict[Path, int]]:
    """Total bytes under the cache root, and per cache window, in one walk.

    The per-window map is keyed by every ``<cluster>/<ns>/<window>`` dir
    (inclusive of any night caches nested in it) and every
    ``.../<window>/pods=<slug>`` dir. Callers needing several sizes take
    them all from one call: a summit night is over a thousand files and
    an exposure slice several hundred, so the walk is the expensive part
    of a cache listing or an eviction pass.

    ``os.scandir`` rather than ``Path.rglob``: the file type comes from
    the directory entry, so each file costs one ``stat`` instead of two.
    """
    total = 0
    sizes: dict[Path, int] = {}
    stack: list[tuple[str, int, tuple[Path, ...]]] = [(str(root), 0, ())]
    while stack:
        path, depth, owners = stack.pop()
        try:
            it = os.scandir(path)
        except OSError:
            continue
        with it:
            for entry in it:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        inner = owners
                        if depth == 2 or (depth == 3 and entry.name.startswith("pods=")):
                            key = Path(entry.path)
                            sizes[key] = 0
                            inner = owners + (key,)
                        stack.append((entry.path, depth + 1, inner))
                    elif entry.is_file(follow_symlinks=False):
                        n = entry.stat(follow_symlinks=False).st_size
                        total += n
                        for owner in owners:
                            sizes[owner] += n
                except OSError:
                    pass
    return total, sizes


def humanBytes(n: int) -> str:
    """Format ``n`` bytes as a short human-readable string (e.g. "1.5 KiB")."""
    units = ["B", "KiB", "MiB", "GiB", "TiB"]
    x = float(n)
    # The ``or u == units[-1]`` branch guarantees the loop always
    # returns on its final iteration, so mypy treats the function as
    # exhaustively returning a str.
    for u in units:
        if x < 1024.0 or u == units[-1]:
            return f"{x:6.1f} {u}"
        x /= 1024.0
    raise AssertionError("unreachable")  # pragma: no cover


def stderrProgress(pod: str, i: int, total: int) -> None:
    bar = f"[{i:4d}/{total}]"
    sys.stderr.write(f"\r{bar} {pod[:80]:<80}")
    sys.stderr.flush()
    if i == total:
        sys.stderr.write("\n")


# ----- per-cache last-viewed tracking + LRU eviction -----------------------


def markCacheViewed(cacheDir: Path, when: dt.datetime | None = None) -> None:
    """Write the ISO timestamp the user last opened this cache window.

    Best-effort: a write failure here is not worth interrupting an
    otherwise-successful request. The sidecar file just becomes
    out-of-date.
    """
    if not cacheDir.exists():
        return
    ts = (when or dt.datetime.now(dt.timezone.utc)).isoformat()
    try:
        (cacheDir / LAST_VIEWED_NAME).write_text(ts)
    except OSError:
        pass


def addExposureToCache(cacheDir: Path, expId: int, instrument: str) -> None:
    """Record that ``(instrument, expId)`` was a trigger for this cache window.

    A given window can be reused by multiple dataIds (the default
    fetch window is ~5 minutes wide, so consecutive exposures often
    land on the same superset cache). We append rather than overwrite,
    de-duplicate, and keep the file sorted so the UI can render a
    stable list. Best-effort: a write failure does not interrupt the
    request — the sidecar just won't carry that id.

    ``instrument`` is required, for the same reason ``markCacheRange``
    requires one: a bare id names a different exposure on each
    instrument, so an unqualified entry can't tell the cache listing
    which run this window holds — and the link it renders would open the
    twin. There is one sidecar format and no reader tolerates a bare id.
    """
    if not cacheDir.exists():
        return
    existing = set(getCacheExposureIds(cacheDir))
    existing.add((instrument, int(expId)))
    body = "\n".join(f"{inst}:{eid}" for eid, inst in sorted((e, i) for i, e in existing)) + "\n"
    try:
        (cacheDir / EXPOSURE_IDS_NAME).write_text(body)
    except OSError:
        pass


def getCacheExposureIds(cacheDir: Path) -> list[tuple[str, int]]:
    """The ``(instrument, dataId)`` pairs recorded as triggers for this cache.

    Sorted by ascending dataId, then instrument. ``[]`` if the sidecar is
    missing or unparseable — same best-effort contract as the writer. A
    line that isn't ``<instrument>:<dataId>`` is skipped rather than
    interpreted: the deploy-time schema flush is the upgrade path from an
    older format, not a tolerant reader (see caching.md).
    """
    p = cacheDir / EXPOSURE_IDS_NAME
    if not p.exists():
        return []
    out: set[tuple[str, int]] = set()
    try:
        for line in p.read_text().splitlines():
            instrument, sep, rawId = line.strip().partition(":")
            if not sep or not instrument:
                continue
            try:
                out.add((instrument, int(rawId)))
            except ValueError:
                continue
    except OSError:
        return []
    return [(inst, eid) for eid, inst in sorted((e, i) for i, e in out)]


def markCacheRange(cacheDir: Path, startId: int, stopId: int, instrument: str) -> None:
    """Record that this cache is a range-mode fetch over ``[startId, stopId]``.

    ``instrument`` is the pin the range was fetched under — a range is a
    run of *one* instrument's exposures, and the rebuild path needs the
    pin back to resolve each in-range id against the right table (a bare
    lookup on a colliding id would anchor to the other instrument's
    shutter close). It is required: there is exactly one sidecar format,
    three lines, and no reader tolerates fewer (see caching.md's
    no-backwards-compatibility rule).

    Best-effort, same contract as :func:`addExposureToCache`: a write
    failure does not interrupt the request — the cache just won't be
    recognised as a range in the listing (it falls back to "exposure").
    """
    if not cacheDir.exists():
        return
    try:
        (cacheDir / RANGE_NAME).write_text(f"{int(startId)}\n{int(stopId)}\n{instrument}\n")
    except OSError:
        pass


def getCacheRange(cacheDir: Path) -> tuple[int, int] | None:
    """Return the ``(startId, stopId)`` recorded for a range cache, or
    ``None`` if the sidecar is missing or unparseable — same best-effort
    contract as the writer."""
    lines = _readRangeSidecar(cacheDir)
    if lines is None:
        return None
    try:
        return int(lines[0]), int(lines[1])
    except ValueError:
        return None


def getCacheRangeInstrument(cacheDir: Path) -> str | None:
    """The instrument recorded in a range cache's sidecar, or ``None``
    when the sidecar is missing or malformed (in which case
    :func:`getCacheRange` won't recognise the dir as a range either)."""
    lines = _readRangeSidecar(cacheDir)
    return lines[2] if lines is not None else None


def _readRangeSidecar(cacheDir: Path) -> list[str] | None:
    """The non-blank lines of ``_range.txt``, or ``None`` if unusable.

    Exactly one format exists: startId, stopId, instrument — one per
    line. Anything shorter (including what an older build wrote) is
    malformed, so the dir simply isn't a range cache; the deploy-time
    schema flush is the upgrade path, not a tolerant reader.
    """
    p = cacheDir / RANGE_NAME
    if not p.exists():
        return None
    try:
        lines = [s.strip() for s in p.read_text().splitlines() if s.strip()]
    except OSError:
        return None
    return lines if len(lines) >= 3 else None


def getCacheLastViewed(cacheDir: Path) -> dt.datetime | None:
    """Return the timestamp from a cache's ``_last_viewed.txt`` sidecar,
    or ``None`` if the file is missing or unparseable."""
    p = cacheDir / LAST_VIEWED_NAME
    if not p.exists():
        return None
    try:
        return _parseIso(p.read_text().strip())
    except (OSError, ValueError):
        return None


def _iterCacheDirs(root: Path) -> list[Path]:
    """Every cache dir under ``root`` that eviction may consider.

    Top-level windows and the night ``pods=…`` dirs nested in them, each
    holding a ``_meta.json`` or a ``.partial`` flag. A fetch still
    writing a ``.partial`` window holds its write lock, which eviction
    checks, so any other is a dead fetch's (killed, or failed writing its
    meta to a full disk) and nothing else would ever reclaim it. A night
    the live poller hasn't finalised (sidecar, no meta) is not a
    candidate. Dirs deleted while this walks are skipped.
    """

    def isCache(d: Path) -> bool:
        if (d / META_NAME).exists():
            return True
        return (d / PARTIAL_FLAG).exists() and not (d / LIVE_SIDECAR_NAME).exists()

    out: list[Path] = []
    if not root.exists():
        return out
    for cluster in _subdirs(root):
        for ns in _subdirs(cluster):
            for window in _subdirs(ns):
                if isCache(window):
                    out.append(window)
                # Night-mode nests one level deeper under pods=<slug>/.
                for inner in _subdirs(window):
                    if inner.name.startswith("pods=") and isCache(inner):
                        out.append(inner)
    return out


def _subdirs(d: Path) -> list[Path]:
    """``d``'s subdirectories, or none if ``d`` was deleted from under the caller."""
    try:
        return [p for p in d.iterdir() if p.is_dir()]
    except OSError:
        return []


def dropLiveSidecarsUnder(target: Path) -> None:
    """Unlink every ``_live.json`` under ``target`` before it is removed.

    A live night dir is only trustworthy because its sidecar vouches for
    the byte ranges of the files beside it. Deleting the tree can fail
    part-way — the poller or a request thread can be concurrently
    creating files in it, so ``rmtree`` can hit ``ENOTEMPTY`` — and a
    tree that lost pod files but kept its sidecar is worse than either
    outcome: the poller's intactness check passes, it resumes appending
    to files that now start mid-night, and every slice taken from them
    is short while claiming to be complete.

    Removing the sidecar first makes a partial delete indistinguishable
    from a full one: no sidecar, so the poller opens the night afresh.
    Every path that removes cache trees — the DELETE endpoints and LRU
    eviction alike — goes through this first.
    """
    for sidecar in [target / LIVE_SIDECAR_NAME, *target.rglob(LIVE_SIDECAR_NAME)]:
        try:
            sidecar.unlink(missing_ok=True)
        except OSError:
            pass


# One eviction pass at a time. The janitor's and a finishing job's would
# otherwise each size the tree and evict against their own total, between
# them taking up to twice what the cache was over by.
_evictLock = threading.Lock()


def evictToFit(
    maxBytes: int,
    exempt: Iterable[Path] | Callable[[], Iterable[Path]] = (),
    minFreeBytes: int = 0,
) -> tuple[list[Path], int]:
    """Evict the least-recently-used cache windows until the on-disk total
    is at or below ``maxBytes`` and the filesystem holding the cache has
    at least ``minFreeBytes`` free.

    Short of the floor, a pass frees up to twice it. Stopping at the floor
    itself would let the next minute of a long fetch's writes trigger
    another full walk, and another, for as long as the fetch ran.

    Caches in ``exempt`` are never removed, nor is any window holding one:
    a night-mode cache is nested in its night's window dir, and removing
    that removes it too. ``exempt`` may be a callable, asked again for each
    window just before it goes, since a pass walks the whole cache first
    (seconds, at summit scale) and a window can come into use meanwhile.
    For the same reason a window used since the walk ordered it is kept,
    and so is one something is writing into right now (whatever holds its
    :func:`windowWriteLock`, or the lock of a cache nested in it), which is
    passed over rather than waited for.

    Caches without a ``_last_viewed.txt`` sidecar are treated as oldest,
    and so is a dead fetch's ``.partial`` window. A window is as recently
    used as the latest of itself and the night caches nested in it, since
    removing it removes them; a nested cache keeps its own recency and can
    go while its window stays. At equal recency the nested cache goes
    first.

    Returns the directories that were removed and the cache's total
    size afterwards, so a caller that wants the total needn't walk the
    tree a second time.
    """
    root = cache_root()

    def exemptNow() -> set[Path]:
        return {p.resolve() for p in (exempt() if callable(exempt) else exempt)}

    def isExempt(d: Path, keep: set[Path]) -> bool:
        dR = d.resolve()
        return any(e.is_relative_to(dR) for e in keep)

    with _evictLock:
        total, sizes = cacheSizes(root)
        freeTarget = minFreeBytes
        if minFreeBytes > 0 and diskUsage(root)[1] < minFreeBytes:
            freeTarget = 2 * minFreeBytes

        def short() -> bool:
            return total > maxBytes or (freeTarget > 0 and diskUsage(root)[1] < freeTarget)

        if not short():
            return [], total
        # Sort by (recency ASC, nested before its window, dir name) so
        # untouched caches go first and ties are broken stably. A nested
        # cache goes before its window on a tie because removing it alone
        # may be enough, where removing the window takes both.
        keep = exemptNow()
        candidates = [
            (_evictionRecency(d), not d.name.startswith("pods="), d)
            for d in _iterCacheDirs(root)
            if not isExempt(d, keep)
        ]
        candidates.sort(key=lambda x: (x[0], x[1], x[2].name))
        removed: list[Path] = []
        freed = 0
        for recency, _, d in candidates:
            if not short():
                break
            if not d.exists():
                continue  # a night cache nested in a window evicted before it
            held = _lockForEviction(d)
            if held is None:
                continue
            sz = sizes.get(d, 0)
            try:
                if isExempt(d, exemptNow()) or _evictionRecency(d) > recency:
                    continue
                gone = _removeCacheTree(d)
            finally:
                for lock in held:
                    lock.release()
            if not gone:
                continue
            removed.append(d)
            total -= sz
            freed += sz
            if d.parent in sizes:
                # The enclosing window's size counts its nested night caches.
                sizes[d.parent] -= sz
            # Tidy up newly-empty parents (cluster/, namespace/, and the
            # window dir for night caches whose pods= subdir we just
            # removed).
            parent = d.parent
            while parent != root and parent.exists() and not any(parent.iterdir()):
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent
        if removed:
            log.info(
                "Cache: evicted %d window(s), %s; now %s (cap %s)",
                len(removed),
                humanBytes(freed).strip(),
                humanBytes(total).strip(),
                humanBytes(maxBytes).strip(),
            )
        if short():
            log.warning(
                "Cache: %s (cap %s) with %s free (floor %s), and nothing left may be evicted:"
                " the rest is in use, being written, or kept by the live poller",
                humanBytes(total).strip(),
                humanBytes(maxBytes).strip(),
                humanBytes(diskUsage(root)[1]).strip(),
                humanBytes(minFreeBytes).strip(),
            )
        return removed, total


def _evictionRecency(d: Path) -> dt.datetime:
    """When cache dir ``d`` was last used, as eviction orders it.

    Never used (no ``_last_viewed.txt``), or a ``.partial`` window, counts
    as the epoch. A window counts as recent as the latest of itself and
    the night caches nested in it. That is read here rather than stamped
    on the window at each view: a stamp would cost a write per view, and
    the window's own stamp is the one the admin table shows.
    """
    epoch = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
    if (d / PARTIAL_FLAG).exists():
        return epoch
    recency = getCacheLastViewed(d) or epoch
    if not d.name.startswith("pods="):
        for inner in _subdirs(d):
            if inner.name.startswith("pods="):
                recency = max(recency, getCacheLastViewed(inner) or epoch)
    return recency


def _removeCacheTree(d: Path) -> bool:
    """Delete one cache dir; returns whether it is gone as a cache.

    Sidecar first: a finalised live night is an ordinary evictable window,
    but if its rmtree fails part-way the surviving sidecar would vouch for
    files that are gone, and every slice taken from it would be short
    while claiming to be complete. An rmtree also fails when another
    thread writes into the dir as it goes (a view stamping
    ``_last_viewed.txt``), so a second pass takes whatever the first left.
    Once ``_meta.json`` and any ``.partial`` are gone, the dir no longer
    passes for a cache and counts as removed even if a stray file
    survives: its loaded views have to go with it.
    """
    dropLiveSidecarsUnder(d)
    try:
        shutil.rmtree(d)
        return True
    except OSError:
        pass
    try:
        shutil.rmtree(d, ignore_errors=True)
    except OSError:
        pass
    return not d.exists() or not ((d / META_NAME).exists() or (d / PARTIAL_FLAG).exists())


def _lockForEviction(d: Path) -> list[threading.RLock] | None:
    """Take the write locks of ``d`` and every cache nested in it, without waiting.

    ``None``, holding none of them, if any is taken: something is writing
    there, and deleting the tree would pull files out from under it.
    """
    paths = [d]
    if not d.name.startswith("pods="):
        try:
            paths += [p for p in d.iterdir() if p.is_dir() and p.name.startswith("pods=")]
        except OSError:
            return None  # deleted since it was listed
    held: list[threading.RLock] = []
    for p in paths:
        lock = windowWriteLock(p)
        if not lock.acquire(blocking=False):
            for h in held:
                h.release()
            return None
        held.append(lock)
    return held
