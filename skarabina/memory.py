# Copyright (c) 2025-2026 Tim Molteno (tim@elec.ac.nz)
"""Planning a run's memory: the row chunk, and what no chunk can bound.

A run is a sequence of steps -- reading, the ``--flag`` verbs, the write --
and its peak is the peak of its most expensive step, not their sum (measured:
the meerkat stage-0 list with rflag peaked at 21.1 GB, rflag alone at
20.6 GB).  Each step's memory is one of two kinds:

* **per chunk**: the step holds about one row chunk per dask worker, so it
  costs ``fixed + workers x row_chunk x nchan x ncorr x b``, and a smaller
  chunk bounds it.  Reading and every flag verb are of this kind.  The count
  is the workers even when the table has fewer chunks than that: measured on
  scan 1 (2026-09-26), a 40 000-row chunk of a 143 716-row table -- four
  chunks -- peaked *above* four chunks' worth of the per-visibility cost, so
  capping the count at the table's own chunk count under-predicts exactly
  where the working set is largest.
* **per table**: the step holds the whole table whatever the chunk.  casacure
  up to 3.8.7 buffers what it writes into a new table until the table is
  complete, so ``save:<name>`` holds the whole flag cube and a full
  ``--msout`` write the whole output table (~56 bytes per output visibility:
  40.7 GB to write an 11 GB MS).  No chunk size helps; the plan reports them
  and warns when they exceed the limit.  A backend that streams writes
  (python-casacore; casacure after 3.8.7, which grows the written table in
  place) makes them per-chunk steps: :func:`writes_stream` tells which.

The row chunk is the largest that keeps every per-chunk step of the run within
the limit -- so it is set by the most expensive verb in the list -- and no
larger than keeps every worker busy.  A larger chunk is better for the
flaggers (each baseline's time series in a chunk is longer).  The constants are
measured on mergA_tim (doc/RFLAG.md §7.3-7.4) and rounded up.
"""

import math
import os
from dataclasses import dataclass, field

GB = 2**30

#: Per-chunk steps: ``(bytes per visibility of one row chunk in flight per
#: worker, fixed bytes)``.  Measured as peak RSS over rows in flight at 5000-
#: and 10 000-row chunks x 12 workers on a 2511-channel, 2-correlation MS;
#: tfcrop and rflag are the linear fits of doc/RFLAG.md §7.3.  The cheap verbs
#: were re-checked with bench/mem_recal.py on casacure 3.8.9 (2026-09-26): the
#: stage-0 list without a write measured 2.7-5.5 B per input visibility in
#: flight, depending on the chunk, so 4 still carries headroom.
CHUNK_COST = {
    "read": (0.5, 0),
    "autos": (2, 0),
    "uv-above": (1, 0),
    "nan": (4, 0),
    "clip": (4, 0),
    # 5 until 1.0.8, when its row gates held a table-sized numpy array; lazy,
    # it measures as nan does (1.81 GB at 10 000 rows x 12 workers on scan 1).
    "spectral-window": (4, 0),
    "restore": (3, 0),
    "tfcrop": (30, 3.5 * GB),
    "rflag": (36, 2.5 * GB),
    # tfcrop plus the serving wire copies (vis pairs, weights, response).
    "tf-nn": (34, 3.5 * GB),
    # the serving wire copies alone: vis pairs, weights, response, one block.
    "nn-flagger": (8, 0),
}

#: Added to every per-chunk step when the write shares the flagging pass (it
#: does unless ``--optimize``/``--barber`` split it): the chunks the write holds
#: are in flight at the same time as the flaggers'.  A full write (with its
#: averaging) holds DATA, WEIGHT_SPECTRUM and SIGMA_SPECTRUM -- measured: the
#: stage-0 list + rflag peaked 5.4 GB above the same run with a separate write
#: pass, at 12 workers x 11 977 rows x 2511 x 2, 7.5 B per visibility; a
#: flags-only write holds FLAG and FLAG_ROW.  Re-measured on casacure 3.8.9,
#: which streams the write, with bench/mem_recal.py (2026-09-26): a full write
#: adds 5.7-9.3 B per input visibility in flight on scan 1 (the spread is the
#: chunk sizes measured, see BENCHMARKS.md), a flags-only write ~0, so 4.5
#: keeps the plan above the smaller-chunk runs and a flags write stays cheap.
CONCURRENT_WRITE_COST = {"write": 4.5, "write-flags": 0.5}

#: Added on top of a full write when the output is smaller than the input: the
#: averaging step holds the input chunk it is averaging while the averaged
#: chunk is written, which a write of the same shape does not.
#:
#: First fitted at 3.0-6.6 B per input visibility in flight above the
#: un-averaged write on scan 1, then 3.0-4.3 on a 4096-chan MS after the
#: skarabina#17 averaging fix (float32 counts, no ones-like chunk, DATA kept
#: at the input dtype; before the fix factor 8 cost ~11 B/vis of float64/
#: complex128 temporaries, which is what the 108 GB NGC 7541 run died of).
#: Those fits came from bench/mem_recal.py runs on a few workers whose reads
#: were I/O-bound -- most chunk slots empty -- so they priced a partial house.
#: The two events where every slot filled measured ~19 B/vis for the whole
#: worst step: #17 at 117 GiB / 19.1-19.2 B/vis (20 workers x 20 000 rows x
#: 4096 x 4, skarabina 1.0.27, killed by earlyoom) and #20 at 113.8 GiB /
#: 18.7 B/vis (same shape and workers, skarabina 1.0.32, whose plan still
#: charged 12.5 and was killed the same way, 2026-12-01).  11 puts that step
#: at worst-verb 4 + write 4.5 + 11 = 19.5 B/vis -- at or above every
#: measured peak, and above the raw columns the step holds (DATA 8 +
#: WEIGHT_SPECTRUM 4 + SIGMA_SPECTRUM 4 + FLAG 1 at MeerKAT's complex64).
#: The cost on the small shapes the old fits came from is over-planned now:
#: the chunk shrinks (scan 1: 11 977 -> ~7 700 rows at 12 workers) and the
#: pass takes more of them.  See BENCHMARKS.md (skarabina#20) and re-fit from
#: a full-house measurement, not a partial one, if a change moves this step.
CONCURRENT_AVERAGING_COST = 11

#: Per-table steps: bytes per visibility of the whole table they hold --
#: ``save`` per visibility of the input MS, the writes per visibility of the
#: output (after averaging).  Only a backend that buffers its writes has them.
TABLE_COST = {
    "save": 2.5,
    "write": 56.0,          # --msout, every column
    "write-flags": 1.5,     # --write-changed-only / --apply: flag columns only
}

#: A streamed ``save:``: one flag_versions.CHUNK_ROWS chunk of FLAG in
#: flight, as the numpy read plus the backend's pending cells (~3 B per
#: visibility; measured 184 MiB peak for an 800k x 256 x 4 cube).
SAVE_CHUNK_ROWS = 20_000
SAVE_CHUNK_COST = 3

#: The last casacure that buffers a new table's writes whole.
BUFFERING_CASACURE = (3, 8, 7)

#: Memory a run holds whatever it does: interpreter, libraries, per-row
#: columns, the task graph.
BASE_BYTES = 0.5 * GB

#: Fraction of the limit the per-chunk steps may plan to use; the rest is
#: headroom for what the model does not count (allocator slack, the OS).
SAFETY = 0.8

#: Bounds on an automatically chosen chunk.  Below the minimum the per-chunk
#: overhead dominates and a baseline has too few integrations in a chunk for
#: rflag's time windows; the maximum only keeps a chunk's task sane.
MIN_ROW_CHUNK = 1000
MAX_ROW_CHUNK = 500_000


def _cgroup_limit():
    """The container's memory limit in bytes, or None when there is none."""
    for path in ("/sys/fs/cgroup/memory.max",                    # cgroup v2
                 "/sys/fs/cgroup/memory/memory.limit_in_bytes"):  # cgroup v1
        try:
            with open(path) as fh:
                text = fh.read().strip()
        except OSError:
            continue
        if text.isdigit() and int(text) < 2**60:   # "max" or a huge sentinel = none
            return int(text)
    return None


def available_memory():
    """Bytes of RAM this process can use now, or None if it cannot be told.

    ``MemAvailable`` from /proc/meminfo -- memory that can be had without
    swapping, counting reclaimable cache -- capped by a cgroup limit when the
    process runs in a container.  Falls back to the physical memory size.
    """
    available = None
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    available = int(line.split()[1]) * 1024
                    break
    except OSError:
        pass
    if available is None:
        try:
            available = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
        except (ValueError, OSError, AttributeError):
            available = None
    limit = _cgroup_limit()
    if limit is not None:
        available = limit if available is None else min(available, limit)
    return available


def _version_tuple(text):
    parts = []
    for piece in text.split(".")[:3]:
        digits = "".join(ch for ch in piece if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts + [0] * (3 - len(parts)))


def on_casacure():
    """Whether the installed daskms carries the casacure backend.

    The backend is permanent (skarabina/__init__.py pins
    ``DASK_MS_BACKEND=casacure``), so the question is about the *installed*
    daskms: the dask-ms-2 fork ships ``daskms.casacure_backend``; upstream
    dask-ms with python-casacore does not.
    """
    try:
        from daskms.casacure_backend import activate_casacure_backend  # noqa: F401

        return True
    except ImportError:
        return False


def writes_stream():
    """Whether the table backend writes a new table chunk by chunk.

    python-casacore writes through bounded bucket caches.  casacure up to
    3.8.7 buffered a new table's cells until it was complete; later casacure
    grows the table in place at each flush.  The backend is whatever the
    installed daskms provides (permanently dask-ms-2's casacure for a
    normal skarabina install, see skarabina/__init__.py).
    """
    if not on_casacure():
        return True
    try:
        from importlib.metadata import version
        return _version_tuple(version("casacure")) > BUFFERING_CASACURE
    except Exception:
        return False


def backend_note():
    """Which backend and write behaviour the plan assumed, as one phrase.

    Printed with the plan: a peak measured against the plan is only meaningful
    next to the casacure (or python-casacore) it was planned for.
    """
    last = ".".join(str(part) for part in BUFFERING_CASACURE)
    if not on_casacure():
        return "python-casacore: writes through bounded bucket caches"
    try:
        from importlib.metadata import version
        installed = version("casacure")
    except Exception:
        return "casacure (version unknown): writes assumed buffered"
    if _version_tuple(installed) > BUFFERING_CASACURE:
        return f"casacure {installed} (>{last}): each write is a per-chunk step"
    return f"casacure {installed} (<= {last}): a written table is buffered whole"


def write_extra(write, in_visibilities, out_visibilities):
    """Per-visibility cost a write that shares the pass adds to every step."""
    if write not in CONCURRENT_WRITE_COST:
        return 0
    extra = CONCURRENT_WRITE_COST[write]
    if write == "write" and out_visibilities < in_visibilities:
        extra += CONCURRENT_AVERAGING_COST
    return extra


def effective_workers(workers):
    """The dask thread count a ``--workers`` value means (0: all cores)."""
    return workers if workers and workers > 0 else (os.cpu_count() or 1)


def chunk_bytes(step, row_chunk, workers, nchan, ncorr, extra=0):
    """Estimated peak of a per-chunk step, in bytes (base included).

    ``extra`` is added to the step's bytes per visibility; ``workers`` chunks
    are assumed to be in flight, for the reason the module docstring gives.
    """
    per_vis, fixed = CHUNK_COST[step]
    return BASE_BYTES + fixed + workers * row_chunk * nchan * ncorr * (per_vis + extra)


def table_bytes(step, visibilities):
    """Estimated peak of a per-table step, in bytes (base included)."""
    return BASE_BYTES + TABLE_COST[step] * visibilities


@dataclass
class Plan:
    """A run's memory plan: the row chunk, and log lines and warnings.

    ``aligned_from`` is the chunk the plan chose before it was rounded to a
    whole number of ``--fit-rows`` fit blocks -- set (and different from
    ``row_chunk``) only when such a rounding moved the chunk, up or down.
    """
    row_chunk: int
    limiting_step: str
    lines: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    aligned_from: int | None = None


def _largest_chunk(steps, budget, workers, nchan, ncorr, extra=0):
    """The largest row chunk keeping every per-chunk step within ``budget``."""
    chosen, limiting = MAX_ROW_CHUNK, "the maximum"
    for step in steps:
        per_vis, fixed = CHUNK_COST[step]
        room = budget - BASE_BYTES - fixed
        rows = int(room // (workers * nchan * ncorr * (per_vis + extra))) if room > 0 else 0
        if rows < chosen:
            chosen, limiting = rows, step
    return chosen, limiting


def plan(steps, memory_bytes, workers, nrow, nchan, ncorr,
         write=None, out_visibilities=None, row_chunk=None, fit_rows=0,
         concurrent_write=False, streamed_writes=False):
    """Plan a run: choose the row chunk (unless given) and estimate each step.

    ``steps`` are the flag verbs in order (``"save"``, ``"nan"``, ...).
    ``write`` is ``None``, ``"write"`` (a full ``--msout``) or
    ``"write-flags"`` (``--write-changed-only``/``--apply``);
    ``out_visibilities`` is the output's size after averaging (default: the
    input's).  ``concurrent_write`` says the full write shares the flagging
    pass (the CLI's single pass): its per-chunk cost is then added to every
    step, and its whole-table buffer reserved out of the budget, because both
    grow while the flaggers' chunks are in flight.  ``streamed_writes`` says
    the backend writes chunk by chunk (:func:`writes_stream`): ``save`` and
    the writes then hold no whole table, so nothing is reserved or warned.
    ``fit_rows`` rounds the chunk to whole fit blocks of that many rows
    (``dask_ms.FIT_ROWS``; 0 = no rounding): a caller whose ``--flag`` list
    has no rflag/tfcrop passes 0, since no flag then depends on the block
    boundaries, and the planned chunk is used exactly.  With an auto-flagger,
    a chunk below one block is raised to it -- the estimates are printed at
    the raised chunk, and a raise that breaks the budget is warned about with
    the knobs that fix it (skarabina#21).
    """
    nchan, ncorr = max(1, nchan), max(1, ncorr)
    chunked = ["read"] + [s for s in dict.fromkeys(steps) if s in CHUNK_COST]
    whole = [s for s in dict.fromkeys(steps) if s in TABLE_COST]
    nvis = nrow * nchan * ncorr
    out = nvis if out_visibilities is None else out_visibilities
    concurrent = concurrent_write and write in CONCURRENT_WRITE_COST
    extra = write_extra(write, nvis, out) if concurrent else 0
    reserve = TABLE_COST[write] * out if concurrent and not streamed_writes else 0
    budget = SAFETY * memory_bytes - reserve
    if row_chunk is None:
        chosen, limiting = _largest_chunk(chunked, budget, workers, nchan, ncorr, extra)
        if nrow:
            idle_cap = max(MIN_ROW_CHUNK, math.ceil(nrow / workers))
            if idle_cap < chosen:
                chosen, limiting = idle_cap, f"{workers} workers over {nrow} rows"
        too_small = chosen < MIN_ROW_CHUNK
        chosen = max(MIN_ROW_CHUNK, chosen)
    else:
        chosen, limiting, too_small = row_chunk, "--row-chunk", False

    # Round to whole fit blocks (skarabina#21): the caller passes 0 when no
    # verb in the list measures over fit blocks, so a flag-free list keeps
    # the planned chunk exactly.  All the estimates below are computed at the
    # rounded chunk, so the plan describes the run that will actually happen.
    aligned_from = None
    if fit_rows > 0:
        aligned = max(fit_rows, chosen // fit_rows * fit_rows)
        if aligned != chosen:
            aligned_from, chosen = chosen, aligned
            if chosen > aligned_from:
                limiting = f"the --fit-rows {fit_rows} fit block"
        if too_small and chosen > MIN_ROW_CHUNK:
            too_small = False    # the raise lifted the chunk off the minimum

    # The chunk search and the estimates both assume every worker has a chunk
    # in flight (the module docstring says why the count is not capped).
    result = Plan(chosen, limiting, aligned_from=aligned_from)
    result.lines.append(
        f"Memory plan: limit {memory_bytes / GB:.1f} GB, {workers} workers,"
        f" {nrow} rows x {nchan} chan x {ncorr} corr;"
        f" row chunk {chosen} rows, set by {limiting}")
    result.lines.append(f"  {'backend':<16} {backend_note()}")
    suffix = "  per chunk, with the write in the same pass" if concurrent else "  per chunk"
    for step in chunked:
        estimate = chunk_bytes(step, chosen, workers, nchan, ncorr, extra) + reserve
        result.lines.append(f"  {step:<16} {estimate / GB:7.1f} GB{suffix}")
    if streamed_writes:
        for step in whole:
            estimate = BASE_BYTES + SAVE_CHUNK_ROWS * nchan * ncorr * SAVE_CHUNK_COST
            result.lines.append(f"  {step:<16} {estimate / GB:7.1f} GB  streamed per chunk")
        if write is not None and not concurrent:
            per_vis = CONCURRENT_WRITE_COST.get(write, 0)
            estimate = BASE_BYTES + workers * chosen * nchan * ncorr * per_vis
            result.lines.append(f"  {write:<16} {estimate / GB:7.1f} GB  per chunk")
        tables = []
    else:
        tables = [(step, table_bytes(step, nvis)) for step in whole]
        if write is not None:
            tables.append((write, table_bytes(write, out)))
    for step, estimate in tables:
        result.lines.append(f"  {step:<16} {estimate / GB:7.1f} GB  whole table")
        if estimate > memory_bytes:
            advice = (" -- average first, or write only the flags"
                      " (--write-changed-only / --apply)") if step == "write" else ""
            result.warnings.append(
                f"{step}: needs ~{estimate / GB:.0f} GB whatever the row chunk"
                f" (casacure buffers the whole table it writes), over the"
                f" {memory_bytes / GB:.0f} GB limit{advice}")

    if too_small:
        result.warnings.append(
            f"{limiting} does not fit the limit even at the minimum chunk of"
            f" {MIN_ROW_CHUNK} rows; lower --workers")
    if row_chunk is not None:
        worst = max(chunked, key=lambda s: chunk_bytes(s, chosen, workers, nchan, ncorr))
        estimate = chunk_bytes(worst, chosen, workers, nchan, ncorr, extra) + reserve
        if estimate > budget:
            result.warnings.append(
                f"--row-chunk {chosen} with {workers} workers plans ~{estimate / GB:.1f} GB"
                f" for {worst}, over {SAFETY:.0%} of the {memory_bytes / GB:.1f} GB limit")
    if aligned_from is not None and aligned_from < chosen:
        worst = max(chunked, key=lambda s: chunk_bytes(s, chosen, workers, nchan, ncorr))
        estimate = chunk_bytes(worst, chosen, workers, nchan, ncorr, extra) + reserve
        if estimate > budget:
            result.warnings.append(
                f"--fit-rows {fit_rows} exceeds the planned row chunk {aligned_from}:"
                f" the chunk is raised to one fit block and {worst} then plans"
                f" ~{estimate / GB:.1f} GB, over {SAFETY:.0%} of the"
                f" {memory_bytes / GB:.1f} GB limit; lower --workers (each worker"
                f" holds a chunk of at least one fit block) or lower --fit-rows"
                f" (it changes what the flaggers measure over)")
    return result
