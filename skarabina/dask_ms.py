# Copyright (c) 2025-2026 Tim Molteno (tim@elec.ac.nz)
import logging
import math
import os
import shutil
import sys
import tempfile
import weakref
from contextlib import contextmanager
from functools import partial

import dask
import dask.array as da
import numpy as np
import yaml

# Import dask-ms before casacore.tables so daskms's casacore->casacure
# aliasing (daskms.activate_casacure_backend) is set up before the `casacore`
# import below resolves (the backend is pinned in skarabina/__init__.py).
import daskms  # noqa: F401
from casacore.tables import table  # noqa: E402
from dask.array import coarsen as da_coarsen
from dask import delayed
from dask.diagnostics import ProgressBar
from daskms import xds_from_ms, xds_to_table  # noqa: E402

from skarabina import flag_versions
from skarabina import flag_program
from skarabina.baselines import Baselines
from skarabina.extend import grow_flags, time_neighbours
from skarabina.nn_flagger import union_flags
from skarabina.rflag import rflag_plane
from skarabina.tfcrop import tfcrop_plane
from skarabina.tf_nn import combine_flags, nn_block_mask

logger = logging.getLogger(__name__)

# Number of rows per dask chunk when reading/writing MS columns.  Row-chunking
# the time axis bounds peak memory: each DATA chunk holds
# ROW_CHUNK_ROWS * nchan * ncorr * 8 bytes, and the I/O layer decodes it into
# the numpy buffer plus an intermediate cell copy, so the working set is a few
# chunks at a time (one per worker).  Mirrors tricolour's `--row-chunks`
# (default 10000).  Lower it (with --workers) to shrink peak RSS on large MSes.
ROW_CHUNK_ROWS = 10000

#: Whether tfcrop and rflag separate the baselines of a row chunk (see
#: :mod:`skarabina.baselines` and doc/RFLAG.md).  Off, every chunk is treated
#: as one baseline's time series, which is what versions up to 1.0.6 did.
AUTOFIT_BASELINES = True


#: Rows per fit block of rflag/tfcrop: the unit their thresholds are measured
#: over, aligned to absolute row 0 of the dataset and independent of
#: ``--workers`` and ``--row-chunk`` (issue #13).  Every dask row chunk is a
#: whole number of fit blocks (:func:`aligned_row_chunk`), so a block is never
#: cut by a chunk boundary and the same MS flags identically on every host.
#: 0 measures over each whole chunk instead (the behaviour up to 1.0.20).
#: A module setting, not an argument, because the flag program's forked
#: workers resolve the block function by name and inherit it.
FIT_ROWS = 20000


def set_fit_rows(fit_rows):
    """Set :data:`FIT_ROWS` (rows per rflag/tfcrop fit block; 0 = per chunk)."""
    global FIT_ROWS
    fit_rows = int(fit_rows or 0)
    if fit_rows < 0:
        raise ValueError(f"fit rows must be >= 0, got {fit_rows}")
    FIT_ROWS = fit_rows


def aligned_row_chunk(row_chunk, fit_rows=None):
    """``row_chunk`` rounded down to a whole number of fit blocks (at least one).

    The round-down keeps the memory plan's bound; a request smaller than one
    block is raised to one block, which is the only way a fit block is never
    split between two chunks.
    """
    fit_rows = FIT_ROWS if fit_rows is None else fit_rows
    row_chunk = max(1, int(row_chunk))
    if fit_rows <= 0:
        return row_chunk
    return max(fit_rows, row_chunk // fit_rows * fit_rows)


def _autofit_block(plane_function, data, existing, params, rows=None):
    """Run a plane-wise auto-flagger over one ``(row, chan, corr)`` block.

    The polarisation products are flagged independently, exactly as CASA does,
    so the loop over correlations lives here rather than in the algorithm.
    ``rows`` -- ``(antenna1, antenna2, scan)`` of the block's rows, ``scan``
    possibly None -- tells the algorithm which baseline each row belongs to;
    without it the rows are taken to be one baseline's time series.
    """
    fit = FIT_ROWS if FIT_ROWS > 0 else max(1, data.shape[0])
    pieces = []
    # The block starts at a multiple of FIT_ROWS in the dataset (the chunking
    # guarantees it), so these pieces are the same rows on every host.
    for start in range(0, max(1, data.shape[0]), fit):
        stop = start + fit
        piece_rows = None if rows is None else tuple(
            None if column is None else column[start:stop] for column in rows
        )
        baselines = None if piece_rows is None else Baselines(*piece_rows)
        planes = []
        for corr in range(data.shape[2]):
            flag, _ = plane_function(
                data[start:stop, :, corr], params, existing[start:stop, :, corr],
                baselines=baselines,
            )
            planes.append(flag)
        pieces.append(np.stack(planes, axis=2))
    return np.concatenate(pieces, axis=0)


def _tfcrop_block(amplitude, existing, params, rows=None):
    """TFCrop over one block; see :func:`_autofit_block`."""
    return _autofit_block(tfcrop_plane, amplitude, existing, params, rows)


def _rflag_block(data, existing, params, rows=None):
    """RFlag over one block; see :func:`_autofit_block`."""
    return _autofit_block(rflag_plane, data, existing, params, rows)


def _tf_nn_block(data, existing, params, rows=None):
    """TFCrop plus the served neural flagger over one block.

    ``rows`` is ``(antenna1, antenna2, scan, time)``; the wire protocol
    needs the antennas and times, tfcrop the first three.  See
    :mod:`skarabina.tf_nn` for the combination and its rationale.
    """
    if rows is None or len(rows) < 4:
        raise RuntimeError(
            "tf-nn needs the per-row ANTENNA1/ANTENNA2/SCAN_NUMBER/TIME"
            " columns"
        )
    antenna1, antenna2, scan, time = rows
    tfc_flags = _tfcrop_block(
        np.absolute(data), existing, params.tfcrop, (antenna1, antenna2, scan)
    )
    nn_flags = nn_block_mask(data, time, antenna1, antenna2, params)
    return combine_flags(tfc_flags, nn_flags, existing, params.mode)


def _nn_flagger_block(data, existing, params, rows=None):
    """Union a served neural flagger's flags into one block.

    ``rows`` is ``(antenna1, antenna2, scan, time)``; the serving protocol
    needs the antennas and times.  See :mod:`skarabina.nn_flagger` for the
    verb and its rationale.
    """
    if rows is None or len(rows) < 4:
        raise RuntimeError(
            "nn-flagger needs the per-row ANTENNA1/ANTENNA2/SCAN_NUMBER/TIME"
            " columns"
        )
    antenna1, antenna2, scan, time = rows
    nn_flags = nn_block_mask(data, time, antenna1, antenna2, params)
    return union_flags(existing, nn_flags)


def _prepare_block(block_function):
    """The block function for a verb, with the conversion that verb needs.

    TFCrop fits the amplitude plane; RFlag measures the scatter of the real and
    imaginary parts, so it needs the complex visibilities as they are.  Doing
    the conversion here keeps it in the same deferred call as the algorithm.
    """
    def run(data, existing, params, rows=None, scope=None):
        if block_function is _tfcrop_block:
            data = np.absolute(data)
        flags = block_function(data, existing, params, rows)
        if scope is not None:
            # --field: confine the block's NEW flags to the scope; flags that
            # are already set stay as they are everywhere else.
            flags = np.logical_or(
                np.logical_and(flags, scope.reshape((-1, 1, 1))), existing
            )
        return flags
    return run


def _flags_to_spill(block_function):
    """Wrap a block function so its flags go to disk and only counts come back.

    The auto-flaggers are the expensive part of a run and their result is
    needed by more than one later pass (the summary, the write), so it must be
    kept -- but keeping it in memory, as ``persist`` did, holds the whole flag
    cube and grows with the length of the table.  Each block's flags are
    written instead to ``path``, packed to one bit per visibility, and read back
    block by block by whichever pass needs them (:func:`_load_spilled_flags`).

    The call returns ``[[flagged, pre_existing, newly]]`` for the block: the
    three counts are reductions of arrays that are already in hand here, so
    the report costs no second evaluation of the block and no second read of
    the input flags.  ``newly`` is the set difference -- flagged now and not
    flagged before -- so it counts what this verb added (a visibility that
    was already flagged and is flagged again does not count) and can never
    be negative, whatever the other two totals are (#7).
    """
    def run(data, existing, params, path, scope, *rows):
        flags = block_function(data, existing, params, rows or None, scope)
        np.save(path, np.packbits(flags, axis=None), allow_pickle=False)
        return np.array(
            [[np.count_nonzero(flags), np.count_nonzero(existing),
              np.count_nonzero(flags & ~existing)]],
            dtype=np.int64,
        )
    return run


def _save_flag_block(flags, path):
    """Write one block of flags to ``path``, packed to one bit per visibility."""
    np.save(path, np.packbits(np.asarray(flags, dtype=bool), axis=None),
            allow_pickle=False)


def _load_spilled_flags(path, shape):
    """One block of flags written by :func:`_flags_to_spill`."""
    packed = np.load(path, allow_pickle=False)
    count = int(np.prod(shape))
    return np.unpackbits(packed, count=count).view(bool).reshape(shape)


def _spill_parent(ms_name):
    """Where the auto-flaggers keep their per-block results.

    ``$TMPDIR`` when the user has set it; otherwise beside the input MS, which
    is by construction a disk big enough for data of this size.  The system
    temporary directory is the last resort only, because on many machines it
    is a tmpfs -- memory, which is exactly what spilling is meant to spare.
    """
    if os.environ.get("TMPDIR"):
        # Read here rather than left to ``tempfile``, which caches the first
        # temporary directory it finds for the life of the process.
        return os.environ["TMPDIR"]
    parent = os.path.dirname(os.path.abspath(ms_name))
    return parent if os.access(parent, os.W_OK) else None


def _parameter_summary(params):
    """A one-line description of an auto-flagging run, for the console.

    Only the parameters that differ from CASA's defaults are named, so a default
    run prints just its name and an unusual one is obvious at a glance.
    """
    deviations = [
        "%s=%s" % (name, getattr(params, name))
        for name in sorted(params.DEFAULTS)
        if getattr(params, name) != params.DEFAULTS[name]
    ]
    return ", ".join(deviations) if deviations else "CASA defaults"


def _block_reduce(func, arr, factor, axis):
    """Apply ``func`` over consecutive blocks of ``factor`` along ``axis``.

    Uses :func:`dask.array.coarsen`, which handles chunk boundaries that
    are not evenly divisible by ``factor`` without fragmenting chunks
    (unlike a manual reshape, which splits irregularly and forces an
    expensive rechunk).  Trailing elements past the last full block are
    dropped (the caller handles them explicitly where needed).
    """
    return da_coarsen(func, arr, {axis: factor}, trim_excess=True)


def _flag_aware_average(bsum, flag, counts, data=None, weight=None, sigma=None):
    """Average blocks of samples with CASA ``mstransform``'s flag semantics.

    ``bsum(x)`` sums ``x`` over each block (the bin of a time average, the
    channel group of a frequency average) and returns one value per output
    sample.  ``flag`` is the input flag cube, already including FLAG_ROW
    where that applies.  ``counts`` is the number of input samples in each
    output block, broadcastable to ``bsum``'s output shape (a scalar where
    every block holds the same number of samples): the all-samples mean
    divides by it rather than summing an array of ones, which used to hold a
    whole float64 chunk per worker for a number the caller already knows.

    Per output sample (skarabina#16):

    * if any input sample is unflagged, DATA is the mean of the unflagged
      samples, WEIGHT_SPECTRUM the sum of their weights and SIGMA_SPECTRUM
      ``1/sqrt(sum 1/sigma^2)`` over them, and the output is **unflagged**;
    * if every input sample is flagged, DATA / WEIGHT_SPECTRUM /
      SIGMA_SPECTRUM are taken over **all** samples and the output is
      flagged -- the data are kept, not zeroed.

    That is what ``mstransform`` does for ``timeaverage`` and
    ``chanaverage``: an output sample is flagged only when all of its input
    samples are.  (Before 1.0.27 the flag was OR'd: one flagged input
    flagged an output whose unflagged average had just been computed.)

    The counts are float32 and the DATA mean is cast back to the input's
    dtype: counting in float64 and dividing complex64 by it held
    chunk-sized float64/complex128 temporaries per worker, which is what
    made an 8x frequency average cost ~11 bytes per input visibility in
    flight against the 4 the memory plan charged (skarabina#17).

    Returns a dict with FLAG and whichever of DATA / WEIGHT_SPECTRUM /
    SIGMA_SPECTRUM were given.
    """
    n_unf = bsum((~flag).astype(np.float32))
    has = n_unf > 0
    out = {"FLAG": ~has}
    if data is not None:
        mean_unf = bsum(da.where(flag, 0j, data)) / da.where(has, n_unf, 1)
        mean_all = bsum(data) / counts
        out["DATA"] = da.where(has, mean_unf, mean_all).astype(data.dtype)
    if weight is not None:
        out["WEIGHT_SPECTRUM"] = da.where(
            has, bsum(da.where(flag, 0, weight)), bsum(weight)
        )
    if sigma is not None:
        inv_var = 1.0 / (sigma * sigma)
        sum_inv = da.where(has, bsum(da.where(flag, 0, inv_var)), bsum(inv_var))
        out["SIGMA_SPECTRUM"] = da.sqrt(1.0 / da.where(sum_inv == 0, 1, sum_inv))
    return out


@contextmanager
def _maybe_quiet_stderr():
    """Suppress stderr unless root logger is at DEBUG level."""
    if logging.getLogger().getEffectiveLevel() <= logging.DEBUG:
        yield
    else:
        with open(os.devnull, "w") as devnull:
            old_stderr = sys.stderr
            sys.stderr = devnull
            try:
                yield
            finally:
                sys.stderr = old_stderr


def _ensure_writable(path):
    """Give the owner write permission on ``path``, changing no other bit.

    Every block ``_write_changed_only`` copies into its output is the output's
    own file -- only the *linked* ones are shared with the input -- so it has to
    be writable, or the column write that follows is refused by the filesystem.
    ``shutil.copy2`` preserves the mode, and an input whose blocks an earlier
    sharing run made read-only is exactly the case that produced
    ``storage error: Permission denied`` (issue #3): the first flagging run
    worked, the second one could not.
    """
    try:
        mode = os.stat(path).st_mode
        if not mode & 0o200:
            os.chmod(path, mode | 0o200)
    except OSError:
        pass


# Single source of truth for time-average smearing: both the flagger's summary
# and skarabina-analyze quote the same limit, so the constant and the loss
# criterion live here and nowhere else.
C_MS = 299792458.0
OMEGA_EARTH = 7.2921150e-5
# Default criterion for the reported limit: the longest integration whose
# time-average smearing costs at most this fraction of the amplitude at the
# edge of the field.  Expressed as a loss, not as a sinc argument, so the
# number means what its label says.
TIME_AVERAGE_LOSS = 0.10


def time_average_smearing_loss(dt_s, nu_hz, uv_m, theta_rad):
    """Fractional amplitude lost to time-average smearing.

    A visibility at angular distance ``theta_rad`` from the phase centre has
    delay ``τ = B·θ/c``; the Earth's rotation sweeps θ during an integration, so
    the residual phase sweeps by ``2π·x`` with

        x = ω_⊕ · Δt · B · ν · θ / c

    Averaging the phasor over the integration leaves the fringe-washing factor

        ρ = sinc(π·x) = sin(πx)/(πx)

    and this returns the loss ``1 − ρ``.  (Checked against a direct numerical
    average of the phasor in real units: the two agree to ~1e-6 over
    0 < x < 0.7, the range these limits live in.)  Inverse of
    :func:`time_average_loss_to_dt`; keep the two in step.
    """
    x = OMEGA_EARTH * float(dt_s) * float(uv_m) * float(nu_hz) * float(theta_rad) / C_MS
    if x == 0.0:
        return 0.0
    return 1.0 - math.sin(math.pi * x) / (math.pi * x)


def time_average_loss_to_dt(loss, nu_hz, uv_m, theta_rad):
    """Longest integration whose smearing loss stays at or below ``loss``.

    The inverse of :func:`time_average_smearing_loss`: solve
    ``sinc(π·x) = 1 − L`` for the first crossing and return the corresponding
    Δt.  Inverting the relation exactly rather than through the small-angle
    form keeps the criterion meaning what it says at any loss: the usual
    ``x ≈ √(6L)/π`` is 1.5% low at L = 0.1 and 3.7% low at L = 0.2.
    """
    loss = float(loss)
    if uv_m <= 0 or nu_hz <= 0 or theta_rad <= 0:
        return float("inf")
    if loss <= 0.0:
        return 0.0
    if loss >= 1.0:
        return float("inf")

    # First positive root of sinc(pi*x) = 1 - loss, by bisection on (0, 1).
    target = 1.0 - loss
    lo, hi = 1e-12, 1.0
    for _ in range(200):
        mid = 0.5 * (lo + hi)
        if math.sin(math.pi * mid) / (math.pi * mid) > target:
            lo = mid
        else:
            hi = mid
    x = 0.5 * (lo + hi)

    return x * C_MS / (OMEGA_EARTH * float(uv_m) * float(nu_hz) * float(theta_rad))


def max_integration_time(nu_max_hz, uv_max_m, fov_rad, loss=0.01):
    """Fringe-rotation integration-time limit for a full-width field of view.

    Time averaging decorrelates the visibilities.  Following Wijnholds (2018,
    MNRAS), the amplitude loss at angular distance ℓ from the phase centre is

        ρ = sinc(π · ω_⊕ · Δt · B · ν · ℓ / c)

    and this returns the longest Δt whose loss stays at or below ``loss``, i.e.
    the inverse of that relation.  For small losses it approaches the familiar

        Δt_max = c · √(6L) / (π · ω_⊕ · B_max · ν_max · ℓ)

    which is what earlier versions used; the exact inverse is 1.8% longer at
    L = 0.01 and 15.5% longer at L = 0.1, and the small-angle value is the more
    conservative of the two.

    ``fov_rad`` is the **full width** of the field of view, so ℓ -- the distance
    from the phase centre to its edge -- is half of it.  This is the same
    convention as ``skarabina-analyze --image-fov``.  Degenerate inputs return
    infinity.
    """
    return time_average_loss_to_dt(
        loss, nu_max_hz, uv_max_m, float(fov_rad) / 2.0
    )


# An integration whose rows are stamped with several TIME values, all within
# this fraction of the observing cadence, is treated as one integration.  The
# offset a writer introduces is far smaller than the gap between genuine
# integrations, so the split is unambiguous (see group_integrations).
INTEGRATION_TOLERANCE = 0.5


def group_integrations(time, tol_fraction=INTEGRATION_TOLERANCE):
    """Group rows of a measurement set into logical integrations.

    The obvious grouping -- start a new integration whenever ``TIME`` changes --
    is unreliable.  Some MS writers stamp a *single* integration's rows with
    more than one TIME value, splitting one integration into two partial
    groups.  Consumers then report the observation as having incomplete
    integration groups ("1695 rows where 1711 are needed for 58 antennas"),
    even though no data is missing: the parts hold disjoint baseline sets that
    together are the whole integration.

    On a MeerKAT MT0 file, 4 of 440 integrations were split this way, with
    offsets of exactly 1.000 s and part sizes of 333+1378, 1480+231, 1539+172
    and 1276+435 rows -- each pair summing to the full 1711 baselines.

    This grouping is gap-tolerant: the cadence is estimated from the median
    spacing of distinct TIME values, and a group is extended across any TIME
    change closer than ``tol_fraction`` of that cadence.  Intra-integration
    offsets are small compared with the cadence, so the parts are re-united
    while genuine integrations (one cadence apart) stay separate.

    Args:
        time: per-row TIME values (array-like), e.g. ``ds.TIME.data``.
        tol_fraction: split tolerance as a fraction of the estimated cadence.

    Returns:
        list of ``(start, end)`` index pairs, one per integration, in the order
        the rows appear in the input.
    """
    time = np.asarray(time, dtype=float)
    nrow = len(time)
    if nrow == 0:
        return []

    # Runs of *identical* TIME: the naive grouping before tolerance is applied.
    changes = np.nonzero(time[1:] != time[:-1])[0] + 1
    starts = np.concatenate(([0], changes))
    ends = np.concatenate((changes, [nrow]))

    # cadence = typical spacing between consecutive TIME values
    cadence = float(np.median(np.diff(time[starts]))) if len(starts) > 1 else 0.0
    tol = tol_fraction * cadence

    groups = []
    group_start = starts[0]
    for start, end in zip(starts[1:], ends[1:]):
        # Extend the current group across a TIME change that is merely a
        # re-stamping artefact; a gap of a full cadence starts a new one.
        if time[start] - time[group_start] < tol:
            continue
        groups.append((group_start, start))
        group_start = start
    groups.append((group_start, nrow))
    return groups


def integration_interval(interval, time=None):
    """The nominal, per-integration interval of an MS.

    ``summary()`` reports a single "current integration time".  Taking it from
    the first row's INTERVAL (or EXPOSURE) is fragile: if the writer split an
    integration, the first row may carry a shortened interval -- 5.997 s
    instead of the nominal 7.997 s on the MT0 file above -- so the reported
    figure understates the integration time and makes the fringe-rotation
    comparison misleading.  The most common value is the nominal one.

    Falls back to the median spacing between distinct TIME values when no
    interval column is available, and returns ``None`` if neither can be used.
    """
    if interval is not None:
        values = np.round(np.asarray(interval, dtype=float), 6)
        if values.size:
            counts = np.bincount(
                np.unique(values, return_inverse=True)[1], minlength=len(values)
            )
            return float(values[int(np.argmax(counts))])

    if time is not None:
        time = np.asarray(time, dtype=float)
        starts = np.concatenate(([0], np.nonzero(time[1:] != time[:-1])[0] + 1))
        if len(starts) > 1:
            return float(np.median(np.diff(time[starts])))
    return None


def parse_scan_spec(spec):
    """Parse a CASA-style scan selection into a sorted list of scan numbers.

    ``spec`` is a comma-separated list of scan numbers and inclusive ranges,
    e.g. ``"1,12,14"``, ``"0~5"`` or ``"0~5,20,30~32"``.  Whitespace is
    ignored.  ``None`` or an empty string selects every scan and returns
    ``None`` (the caller then leaves the dataset untouched).

    Raises :class:`RuntimeError` for anything that is not a number or a
    ``lo~hi`` range, and for a specification that names no scans at all.
    """
    if spec is None:
        return None
    text = str(spec).strip()
    if not text:
        return None

    scans = set()
    for part in text.replace(" ", "").split(","):
        if not part:
            continue
        if "~" in part:
            lo_s, _, hi_s = part.partition("~")
            try:
                lo, hi = int(lo_s), int(hi_s)
            except ValueError:
                raise RuntimeError(
                    f"Bad scan range {part!r} in scan selection {text!r}"
                    " (expected e.g. '0~5')"
                ) from None
            if hi < lo:
                lo, hi = hi, lo
            scans.update(range(lo, hi + 1))
        else:
            try:
                scans.add(int(part))
            except ValueError:
                raise RuntimeError(
                    f"Bad scan number {part!r} in scan selection {text!r}"
                    " (expected e.g. '1,12,14' or '0~5')"
                ) from None

    if not scans:
        return None
    return sorted(scans)


def field_spec_parts(spec):
    """Flatten a ``--field`` spec into individual names / FIELD_IDs.

    A string is split on commas, exactly as it always has been; a sequence
    -- the CLI's repeatable ``--field a --field b`` (skarabina#19) -- is
    taken element by element, and a string element is split too, so
    ``("a,b", "c")``, ``["a", "b", "c"]`` and ``"a, b, c"`` all mean the
    same thing.  A bare scalar (``set_field_scope(1)``) is one element.
    Whitespace around an element is ignored and empty pieces are dropped.
    """
    if isinstance(spec, str):
        elements = [spec]
    elif isinstance(spec, (list, tuple, set, frozenset, np.ndarray)):
        elements = list(spec)
    else:
        elements = [spec]
    parts = []
    for element in elements:
        for part in str(element).split(","):
            part = part.strip()
            if part:
                parts.append(part)
    return parts


def field_spec_text(spec):
    """The spec rendered as the single string reports and errors quote."""
    if isinstance(spec, str):
        return spec.strip()
    if isinstance(spec, (list, tuple, set, frozenset, np.ndarray)):
        return ",".join(str(element) for element in spec)
    return str(spec)


def spw_column_updates(nchan, chan_freq_hz, axis_hz=None):
    """Column values for a single-SPW SPECTRAL_WINDOW subtable.

    Returns a ``{column_name: value}`` mapping suitable for ``putcol()`` on a
    one-row SPECTRAL_WINDOW table: ``NUM_CHAN``, ``CHAN_FREQ``, every
    per-channel column supplied in ``axis_hz`` (``CHAN_WIDTH``,
    ``EFFECTIVE_BW`` and/or ``RESOLUTION``) and ``TOTAL_BANDWIDTH``.

    The subtable is copied verbatim from the input MS when a new MS is written,
    so it still describes the *input* channel setup after frequency averaging
    or after fully-flagged channels have been removed.  Writing these columns
    back is what keeps the subtable consistent with the main table -- every
    per-channel column must have exactly ``NUM_CHAN`` entries, or readers such
    as dask-ms reject the MS with "conflicting sizes for dimension 'chan'".
    """
    freq = np.asarray(chan_freq_hz, dtype=float).reshape(-1)
    nchan = int(nchan)
    if freq.size != nchan:
        raise RuntimeError(
            f"SPECTRAL_WINDOW bookkeeping error: {freq.size} channel"
            f" frequencies for {nchan} data channels"
        )

    updates = {
        "NUM_CHAN": np.array([nchan], dtype=np.int32),
        "CHAN_FREQ": freq.reshape(1, -1),
    }

    for name, values in (axis_hz or {}).items():
        if values is None:
            continue
        arr = np.asarray(values, dtype=float).reshape(-1)
        if arr.size != nchan:
            raise RuntimeError(
                f"SPECTRAL_WINDOW bookkeeping error: {arr.size} entries for"
                f" {name} but {nchan} data channels"
            )
        updates[name] = arr.reshape(1, -1)

    # TOTAL_BANDWIDTH is the sum of the channel widths.  CHAN_WIDTH is the
    # physical width, so prefer it over the (usually identical) RESOLUTION.
    for name in ("CHAN_WIDTH", "EFFECTIVE_BW", "RESOLUTION"):
        if name in updates:
            updates["TOTAL_BANDWIDTH"] = np.array(
                [float(np.sum(updates[name]))]
            )
            break

    return updates


def ms_shape(ms_name):
    """``(nrow, nchan, ncorr)`` of a measurement set's main table, cheaply.

    Read before the dask-ms dataset is built, because the row chunk it is
    built with is chosen from these (see :mod:`skarabina.memory`).  The
    channel and correlation counts come from the first row's DATA cell;
    ``(nrow, 1, 1)`` when there is no row to look at.
    """
    t = table(ms_name, ack=False)
    try:
        nrow = t.nrows()
        if nrow == 0:
            return 0, 1, 1
        shape = t.getcell("DATA", 0).shape
    finally:
        t.close()
    nchan, ncorr = (tuple(shape) + (1, 1))[:2]
    return nrow, int(nchan), int(ncorr)


class DaskMS:
    # Channel bookkeeping, filled in by __init__ from the SPECTRAL_WINDOW
    # subtable.  Class-level defaults keep instances built via __new__ (and the
    # synthetic doubles used in the tests) working.
    chan_freq_hz = None
    #: Per-channel SPECTRAL_WINDOW columns, keyed by column name.  Each one is
    #: averaged/subsampled alongside the data, so the written subtable stays
    #: consistent with the main table.
    chan_axis_hz = None
    spw_chan_count = None
    nspw = 0

    @property
    def chan_width_hz(self):
        """The SPECTRAL_WINDOW RESOLUTION column (per-channel width, Hz)."""
        return (self.chan_axis_hz or {}).get("RESOLUTION")

    @chan_width_hz.setter
    def chan_width_hz(self, value):
        if self.chan_axis_hz is None:
            self.chan_axis_hz = {}
        self.chan_axis_hz["RESOLUTION"] = value

    def __init__(self, ms_name, row_chunk=ROW_CHUNK_ROWS, workers=None,
                 fit_rows=None, flagversions_dir=None):
        self.name = ms_name
        #: where ``<ms>.flagversions`` lives for this MS (None = beside it).
        #: An MS in a read-only directory -- an archive master -- points this
        #: at a writable location; every save/restore of the MS then goes
        #: there (see flag_versions.flagversions_path).
        self.flagversions_dir = flagversions_dir
        if fit_rows is not None:
            set_fit_rows(fit_rows)
        #: ``fit_rows=0`` keeps ``row_chunk`` as given -- a caller whose flag
        #: list has no auto-flagger (the CLI without rflag/tfcrop), for which
        #: no flag depends on the block boundaries (skarabina#21); otherwise
        #: the chunk is a whole number of fit blocks (:func:`aligned_row_chunk`).
        self.row_chunk = aligned_row_chunk(row_chunk)
        #: dask thread count the run plans for (see skarabina.memory), used
        #: to size the flag program's worker pool to the same parallelism.
        self.workers = workers if workers and workers > 0 \
            else (os.cpu_count() or 1)
        print(f"Getting Data from MS file: {self.name}")
        print(f"Row chunk: {self.row_chunk} rows")

        if not os.path.exists(ms_name):
            raise RuntimeError(f"Measurement set {self.name} not found")

        # Some casacore bits here
        t = table(self.name)
        self.sub_table_names = t.getsubtables()
        t.close()
        logger.debug("Sub-table Names:")
        for s in self.sub_table_names:
            logger.debug(f"    {s}")

        # dask-ms groups by (FIELD_ID, DATA_DESC_ID) by default, which splits a
        # multi-field MS into one dataset *per field*.  Flagging, averaging and
        # writing have to see every field of a spectral window at once -- an MS
        # of calibrators plus targets would otherwise be silently reduced to
        # its first field.  Group by DATA_DESC_ID only, so all fields (with a
        # per-row FIELD_ID) travel together.
        self.datasets = xds_from_ms(
            self.name,
            group_cols=("DATA_DESC_ID",),
            # Row-chunk the read like tricolour (--row-chunks) so a pass over
            # a large MS only ever materialises a bounded window per worker.
            chunks={"row": self.row_chunk},
        )
        logger.debug(self.datasets)

        # Everything below operates on a single dataset, so silently processing
        # only the first one would quietly discard data (and write a truncated
        # output MS).
        if len(self.datasets) > 1:
            raise RuntimeError(
                f"Measurement set {self.name} contains {len(self.datasets)}"
                " DATA_DESC_IDs (i.e. more than one spectral window); skarabina"
                " processes a single spectral window. Split the MS by spectral"
                " window first (e.g. CASA mstransform/split), then run"
                " skarabina on each part."
            )

        self.ds = self.datasets[0]
        self.flag = da.asarray(self.ds.FLAG)
        self.flag_row = da.asarray(self.ds.FLAG_ROW)
        logger.debug(f"FLAG_ROW = {self.ds.FLAG_ROW}")
        self.antenna1 = da.asarray(self.ds.ANTENNA1)
        self.antenna2 = da.asarray(self.ds.ANTENNA2)

        self.data = da.asarray(self.ds.DATA)

        self.uvw = da.asarray(self.ds.UVW)
        self.u_arr = self.uvw[:, 0].T
        self.v_arr = self.uvw[:, 1].T
        self.w_arr = self.uvw[:, 2].T
        self.time = da.asarray(self.ds.TIME)

        try:
            self.weight_spectrum = da.asarray(self.ds.WEIGHT_SPECTRUM)
        except AttributeError:
            self.weight_spectrum = da.ones_like(self.data)

        # self.flag_mask = da.where(da.logical_not(self.flag), 1, 0)

        # Use casacore table.get_subtables

        # self.sub_tables = {}
        # for s in self.sub_table_names:
        #     try:
        #         self.sub_tables[s] = xds_from_table(s)
        #     except:
        #         print(f"Failed to open {s} as a subtable")
        #         pass
        self.changed = {}

        # The flag program (skarabina.flag_program): the verbs that are a
        # pure function of their block record themselves into it, and the
        # auto-flaggers run it in worker processes instead of dask threads.
        # None = not tried yet; False = unavailable (no pool / one block);
        # a FlagProgram = recording.  _program_base is where a *new* program
        # would start: "input", ("version", name) after a restore that ran
        # outside any program, or a spent FlagProgram after a flush.
        self._program = None
        self._program_base = "input"

        # Load the channel axis from the SPECTRAL_WINDOW subtable: the centre
        # frequencies, plus every per-channel width column (CHAN_WIDTH,
        # EFFECTIVE_BW, RESOLUTION).  All of them have NUM_CHAN entries and all
        # of them must be rewritten when the channel count changes.
        self.chan_freq_hz = None
        self.chan_axis_hz = {}
        # Number of channels the *subtable* currently describes.  Kept so that
        # write_new_ms() can tell whether the subtable needs rewriting after
        # frequency averaging / channel removal.
        self.spw_chan_count = None
        self.nspw = 0
        for s in self.sub_table_names:
            if "SPECTRAL_WINDOW" in s:
                try:
                    sw = table(s, ack=False)
                    chan_freq = sw.getcol("CHAN_FREQ")
                    self.nspw = chan_freq.shape[0]
                    self.chan_freq_hz = chan_freq[0]
                    self.spw_chan_count = chan_freq.shape[1]
                    for col in ("CHAN_WIDTH", "EFFECTIVE_BW", "RESOLUTION"):
                        if col in sw.colnames():
                            self.chan_axis_hz[col] = sw.getcol(col)[0]
                    sw.close()
                    # If the subtable has more channels than the actual
                    # data (e.g. from a pre-fix frequency-averaged MS),
                    # truncate to match.
                    nchan_ds = self.ds.FLAG.shape[1]
                    if len(self.chan_freq_hz) != nchan_ds:
                        logger.warning(
                            "CHAN_FREQ has %d entries but data has %d"
                            " channels — truncating",
                            len(self.chan_freq_hz),
                            nchan_ds,
                        )
                        self.chan_freq_hz = self.chan_freq_hz[:nchan_ds]
                        for col, values in self.chan_axis_hz.items():
                            self.chan_axis_hz[col] = values[:nchan_ds]
                except Exception:
                    logger.warning("Could not read CHAN_FREQ from %s", s)

    def _refresh_cached_columns(self):
        """Re-snapshot the column attributes set up in ``__init__``.

        ``__init__`` caches ``data``/``flag``/``uvw``/``u_arr``/``v_arr``/...
        as dask arrays.  Any operation that changes the *shape* of the dataset
        (row or channel selection) must refresh them, or later code that still
        reads the cached attributes would work on the pre-selection arrays.
        """
        ds = self.ds
        self.flag = da.asarray(ds.FLAG)
        self.flag_row = da.asarray(ds.FLAG_ROW)
        self.antenna1 = da.asarray(ds.ANTENNA1)
        self.antenna2 = da.asarray(ds.ANTENNA2)
        self.data = da.asarray(ds.DATA)
        self.uvw = da.asarray(ds.UVW)
        self.u_arr = self.uvw[:, 0].T
        self.v_arr = self.uvw[:, 1].T
        self.w_arr = self.uvw[:, 2].T
        self.time = da.asarray(ds.TIME)
        try:
            self.weight_spectrum = da.asarray(ds.WEIGHT_SPECTRUM)
        except AttributeError:
            self.weight_spectrum = da.ones_like(self.data)

    def select_scans(self, spec):
        """Keep only the rows belonging to the selected scans.

        ``spec`` is a CASA-style selection: a comma-separated list of scan
        numbers and inclusive ranges (e.g. ``"1,12,14"`` or ``"0~5"``); an
        empty specification keeps every scan (see :func:`parse_scan_spec`).

        Filtering happens at read time, so every later operation -- flagging,
        averaging, ``optimize`` and the write-out -- sees only the selected
        scans.
        """
        scans = parse_scan_spec(spec)
        if scans is None:
            return

        if "SCAN_NUMBER" not in self.ds.data_vars:
            raise RuntimeError(
                "MS has no SCAN_NUMBER column — cannot select scans"
            )

        scan_numbers = da.asarray(self.ds.SCAN_NUMBER.data)
        mask = da.isin(scan_numbers, np.asarray(scans))
        indices = da.nonzero(mask)[0].compute()
        if indices.size == 0:
            raise RuntimeError(
                f"Scan selection {str(spec)!r}: no rows in scans {scans}"
            )

        row_dim = self.ds.DATA.dims[0]
        n_before = int(self.ds.DATA.shape[0])
        self.ds = self.ds.isel({row_dim: indices})
        for var_name in self.ds.data_vars:
            if row_dim in self.ds[var_name].dims:
                self.changed[var_name] = True

        self._refresh_cached_columns()
        print(
            f"--scan {str(spec).strip()!r}: kept {indices.size} of {n_before}"
            f" rows, scans {scans}"
        )

    #: Set by :meth:`set_field_scope` to a per-row boolean mask: the flag
    #: verbs then confine their *new* flags to these rows (``--field``, CASA's
    #: ``field=`` selection for flagging).  ``save:``/``restore:`` stay
    #: whole-table, and averaging, ``optimize`` and the write see every field.
    #: None means every row.
    field_scope = None

    def set_field_scope(self, spec):
        """Confine the flag verbs to these fields' rows (``--field``).

        ``spec`` is a comma-separated list of field names or FIELD_IDs, as
        for ``--split``, or a sequence of them -- the CLI's repeatable
        ``--field a --field b`` arrives as a tuple (skarabina#19); both
        spellings mean the same thing (see :func:`field_spec_parts`).
        Unlike ``--scan`` this is not a row selection: the dataset keeps
        every row, and only the *new* flags the ``--flag`` verbs set are
        confined to the listed fields -- existing flags are never cleared.
        ``save:``/``restore:`` stay whole-table, and the write-out writes
        every field.
        """
        if "FIELD_ID" not in self.ds.data_vars:
            raise RuntimeError(
                "MS has no FIELD_ID column — cannot scope flags to fields"
            )
        wanted = set()
        for part in field_spec_parts(spec):
            wanted.add(self._resolve_field_id(part))
        field_ids = np.asarray(self.ds.FIELD_ID.data)
        scope = np.isin(field_ids, sorted(wanted))
        if not scope.any():
            raise RuntimeError(
                f"field selection {field_spec_text(spec)!r}: no rows in"
                f" fields {sorted(wanted)}"
            )
        self.field_scope = scope
        print(
            f"--field {field_spec_text(spec)!r}: flagging"
            f" {int(scope.sum())} of {scope.size} rows, fields"
            f" {sorted(wanted)}"
        )

    def _scope(self, mask):
        """AND a per-row boolean mask (any trailing axes) with the field scope.

        Identity when no ``--field`` was given.  The scope is applied to what
        a verb would *newly* flag, never to flags that are already set.
        """
        if self.field_scope is None:
            return mask
        scope = da.from_array(
            self.field_scope, chunks=(self.ds.FLAG.data.chunks[0],)
        )
        return da.logical_and(
            mask, scope.reshape((-1,) + (1,) * (mask.ndim - 1))
        )

    def _scope_slices(self, row_chunks):
        """The field scope cut into per-block slices, or Nones without one."""
        if self.field_scope is None:
            return [None] * len(row_chunks)
        starts = np.cumsum([0] + list(row_chunks[:-1]))
        return [
            self.field_scope[start: start + rows]
            for start, rows in zip(starts, row_chunks)
        ]

    #: The visibility source the data-reading verbs measure (``--data-column``):
    #: a CASA ``datacolumn`` spelling -- DATA, CORRECTED, MODEL, RESIDUAL
    #: (CORRECTED_DATA - MODEL_DATA) or RESIDUAL_DATA (DATA - MODEL_DATA).
    #: Set by :meth:`set_data_column`; DATA is what everything fit before the
    #: option existed.
    data_column = "DATA"

    #: CASA's datacolumn spellings -> (columns, operation).  The single-column
    #: entries are used as they are; the two-column ones subtract.
    _DATA_SOURCES = {
        "DATA": (("DATA",), None),
        "CORRECTED": (("CORRECTED_DATA",), None),
        "CORRECTED_DATA": (("CORRECTED_DATA",), None),
        "MODEL": (("MODEL_DATA",), None),
        "MODEL_DATA": (("MODEL_DATA",), None),
        "RESIDUAL": (("CORRECTED_DATA", "MODEL_DATA"), "sub"),
        "RESIDUAL_DATA": (("DATA", "MODEL_DATA"), "sub"),
    }

    def set_data_column(self, spec):
        """Choose what the data-reading verbs fit (``--data-column``).

        ``nan``, ``clip``, ``rflag`` and ``tfcrop`` measure the source named
        here instead of the DATA column, with CASA's spellings and meanings:
        ``RESIDUAL`` is CORRECTED_DATA - MODEL_DATA and ``RESIDUAL_DATA`` is
        DATA - MODEL_DATA.  The flags themselves always land on the MS's FLAG
        column.
        """
        key = str(spec).strip().upper()
        if key not in self._DATA_SOURCES:
            raise RuntimeError(
                f"unknown --data-column {spec!r}. Valid are DATA, CORRECTED"
                " (CORRECTED_DATA), MODEL (MODEL_DATA), RESIDUAL"
                " (CORRECTED_DATA - MODEL_DATA) and RESIDUAL_DATA"
                " (DATA - MODEL_DATA)"
            )
        columns, _ = self._DATA_SOURCES[key]
        for col in columns:
            if col not in self.ds.data_vars:
                raise RuntimeError(
                    f"--data-column {spec!r} needs the {col} column,"
                    f" which {self.name} does not have"
                )
        self.data_column = key
        print(f"--data-column {key}: flagging on {self._visibilities_label()}")

    def _visibilities_label(self):
        columns, op = self._DATA_SOURCES[self.data_column]
        return " - ".join(columns) if op == "sub" else columns[0]

    def _visibilities(self):
        """The visibilities the data-reading verbs measure, as a dask array."""
        columns, op = self._DATA_SOURCES[self.data_column]
        arrays = [da.asarray(self.ds[col].data) for col in columns]
        return arrays[0] - arrays[1] if op == "sub" else arrays[0]

    def rebase_data_column(self, source):
        """Take the written DATA column from another visibility column.

        ``mstransform(datacolumn=...)`` semantics for ``--data-from``: the
        output's DATA holds ``source``'s values (``DATA``, ``CORRECTED`` or
        ``MODEL``), which is what a downstream imager reads.  Call this
        before the averaging factors, so they average the substituted column
        exactly as ``mstransform`` would.
        """
        key = str(source).strip().upper()
        columns = {
            "DATA": "DATA",
            "CORRECTED": "CORRECTED_DATA",
            "CORRECTED_DATA": "CORRECTED_DATA",
            "MODEL": "MODEL_DATA",
            "MODEL_DATA": "MODEL_DATA",
        }
        if key not in columns:
            raise RuntimeError(
                f"unknown --data-from {source!r}. Valid are DATA, CORRECTED"
                " (CORRECTED_DATA) and MODEL (MODEL_DATA)"
            )
        col = columns[key]
        if col not in self.ds.data_vars:
            raise RuntimeError(
                f"--data-from {source!r} needs the {col} column,"
                f" which {self.name} does not have"
            )
        if col != "DATA":
            self.ds["DATA"] = (self.ds.DATA.dims, da.asarray(self.ds[col].data))
            self.changed["DATA"] = True
        print(f"--data-from {key}: the written DATA column holds {col}")

    #: When set (flag_ops.run sets it for a run), a step's statistics are
    #: queued rather than computed on the spot, and computed together in the
    #: next pass over the data (see :meth:`_report`).
    defer_reports = False

    #: The flag program (skarabina.flag_program): None = not tried yet,
    #: False = unavailable (no pool, one block), a FlagProgram = recording.
    #: Class-level defaults keep instances built via __new__ (the tests'
    #: synthetic doubles) on the lazy path.
    _program = None
    #: Where a *new* program would start: "input", ("version", name) after a
    #: restore outside any program, or a spent FlagProgram after a flush.
    _program_base = "input"
    #: dask thread count the run plans for; 0 = unknown, stay lazy.
    workers = 0

    #: Set by a pass that *reduces* the dataset -- ``optimize()``,
    #: ``time_average()``, ``frequency_average()`` -- to a description of what
    #: it removed, and None while the dataset still matches the input's shape.
    #: ``update_ms`` refuses to write such a dataset in place: an in-place
    #: update overwrites columns at their existing rows and channel widths, so
    #: it cannot honour a reduction (removed rows would remain, and cells
    #: written at a reduced channel count would desynchronise
    #: SPECTRAL_WINDOW).  A row *selection* (``select_scans``) does not set
    #: it: writing the selected rows back at their original positions is
    #: exactly what ``--apply`` should do for one.
    shape_reduction = None

    # ------------------------------------------------------------------
    # the flag program (see skarabina.flag_program)
    # ------------------------------------------------------------------

    def _program_for_recording(self):
        """The program to record a replayable verb into, or None.

        Created on the first verb that could record: the pool is prepared
        here when the CLI did not already fork it (the CLI's early fork is
        the cleaner one -- before any table is open -- so main() calls
        :func:`flag_program.prepare_pool` first).  A program is worth
        recording only if an auto-flagger could join it: at least two row
        blocks, at least two workers, a fork start method and the
        ``SKARABINA_FLAG_POOL`` switch on.  False caches the failure.
        """
        if self._program is not None:
            return self._program or None
        # FLAG is a dask array on the real path; the tests' synthetic doubles
        # sometimes carry numpy arrays, which have no chunks to chunk by.
        chunks = getattr(self.ds.FLAG.data, "chunks", ((self.ds.FLAG.shape[0],),))[0]
        base = self._program_base
        usable_base = base == "input" or (
            isinstance(base, flag_program.FlagProgram) and base.shm is not None
        ) or (isinstance(base, tuple) and base[0] == "version")
        if len(chunks) < 2 or self.workers < 2 \
                or not hasattr(os, "fork") \
                or not flag_program.pool_enabled_by_env() \
                or not usable_base:
            self._program = False
            return None
        if flag_program.prepare_pool(self.workers) is None:
            self._program = False
            return None
        rowids = np.asarray(self.ds.ROWID.data) if "ROWID" in self.ds \
            else np.arange(self.ds.FLAG.shape[0])
        self._program = flag_program.FlagProgram(
            self.name, chunks, self.ds.FLAG.shape,
            self._DATA_SOURCES[self.data_column], rowids, self.workers,
            scope=self.field_scope,
        )
        if base != "input":
            self._program.base = base
        return self._program

    def _active_program(self):
        """The program while it can still be recorded into, or None."""
        program = self._program
        return program if isinstance(program, flag_program.FlagProgram) \
            and program.recordable() else None

    def _record_layer(self, mask):
        """Record an elementwise mask layer, if a program is recordable.

        The lazy FLAG graph is built by the verb as always; the recording
        only matters if an auto-flagger later joins the program, in which
        case the child replays the layer instead of the parent evaluating
        the graph.  Returns the recorded :class:`flag_program.Layer`, for
        the verb to hand to :meth:`_report` as the report's settlement
        holder -- or None when nothing was recorded.
        """
        program = self._program_for_recording()
        if program is None:
            return None
        return program.append_layer(mask)

    def _poison_program(self, reason):
        """A verb the program cannot replay ran: record nothing further."""
        program = self._program
        if isinstance(program, flag_program.FlagProgram):
            program.poisoned = True
            logger.debug("flag program stops recording: %s", reason)

    def _flush_program(self):
        """Run the flag program, if one with an auto-flagger is pending.

        Idempotent, and called by every point that starts the run's final
        pass (the writes, ``materialise_flags``, ``flush_reports``): the
        children read the visibility column once, the reports print, and
        FLAG -- already the program's lazy array -- resolves from the shared
        buffer.  Afterwards a new program, should another verb record one,
        starts from this one's result.
        """
        program = self._program
        if not isinstance(program, flag_program.FlagProgram) \
                or not program.has_stage():
            return
        program.run()
        # FLAG is the program's own array: blocks unpack from the shared
        # buffer, so it is as materialised as the spill ever made it.
        self._materialised_flags = self.ds.FLAG.data
        self._program_base = program
        self._program = None

    def _report(self, reductions, report, layer=None):
        """Compute ``reductions`` and call ``report(*values)`` -- now, or later.

        Printing a step's counts needs a pass over what the step depends on,
        and a pass per step is a read of the MS per step: DATA, for nan and
        clip.  With :attr:`defer_reports` set the reductions are queued, and
        the next pass that reads the data anyway -- rflag/tfcrop's, the one
        that materialises the flags (:meth:`materialise_flags`), or
        :meth:`flush_reports` -- computes them in the same ``dask.compute``,
        where dask shares the reads between them.  Reports keep their order.

        ``layer`` is the :class:`flag_program.Layer` the verb recorded for
        the same counts: when the flag program runs, it settles the layer
        from the children's sums and prints the line itself, and the lazy
        reduction queued here is dropped instead of computed -- computing it
        would be a second pass over DATA.
        """
        if not self.defer_reports:
            report(*dask.compute(*reductions))
            return
        if "_pending" not in self.__dict__:
            self._pending = []
        self._pending.append((list(reductions), report, layer))

    def _take_pending(self):
        """The queued reductions (flat) and a callback that prints them.

        Entries whose layer the flag program settled are left out: their
        line has already printed, and their reductions would read the data
        column again.
        """
        pending = [entry for entry in self.__dict__.pop("_pending", [])
                   if not (entry[2] is not None and entry[2].settled)]
        flat = [r for reductions, _, _ in pending for r in reductions]

        def report(values):
            values = iter(values)
            for reductions, callback, _ in pending:
                callback(*[next(values) for _ in reductions])
        return flat, report

    def flush_reports(self):
        """Compute and print every queued report, in one pass."""
        self._flush_program()
        flat, report = self._take_pending()
        if flat:
            report(dask.compute(*flat))

    def materialise_flags(self):
        """One pass for the whole flag list: the final flags and every report.

        After the ``--flag`` list, FLAG is a lazy graph over everything the
        verbs read (DATA, for nan and clip), and each later step -- the
        summary, averaging, the write -- would evaluate it again: a read of
        DATA per step.  This evaluates it once, block by block, writing the
        flags to the spill directory at one bit per visibility (as rflag and
        tfcrop do) and FLAG_ROW to memory (a bool per row), and computes the
        queued reports in the same ``dask.compute``.  Later steps read the
        spilled flags.

        Calling it again when the flags have not changed since -- a second
        ``save:`` marker in the same run (issue #5) -- must not re-spill
        anything: the current FLAG already *is* the spill, so only queued
        reports can be left, and those are computed on their own.
        """
        self._flush_program()
        flag = self.ds.FLAG.data
        if flag is getattr(self, "_materialised_flags", None):
            self.flush_reports()
            return
        spill = self._spill_directory("flags")
        paths, saves = [], []
        for index in range(flag.numblocks[0]):
            path = os.path.join(spill, "block%06d.npy" % index)
            paths.append(path)
            saves.append(delayed(_save_flag_block)(flag.blocks[index], path))
        flat, report = self._take_pending()
        # optimize_graph=False: dask optimises delayed and array collections
        # separately, and fusing renames their shared tasks, so the spill
        # writes and the reports would each read DATA -- two passes in one
        # compute.  Unoptimised, the read tasks keep their keys and are shared.
        _, flag_row, *values = dask.compute(
            saves, self.ds.FLAG_ROW.data, *flat, optimize_graph=False
        )
        row_chunks = flag.chunks[0]
        shapes = ((rows,) + flag.shape[1:] for rows in row_chunks)
        self.ds["FLAG"] = (self.ds.FLAG.dims, da.concatenate([
            da.from_array(np.empty((0,) + flag.shape[1:], dtype=bool))
            if not rows else
            da.from_delayed(delayed(_load_spilled_flags)(path, shape),
                            shape=shape, dtype=bool)
            for path, shape, rows in zip(paths, shapes, row_chunks)
        ], axis=0) if paths else flag)
        self.ds["FLAG_ROW"] = (
            self.ds.FLAG_ROW.dims, da.from_array(np.asarray(flag_row), chunks=(row_chunks,))
        )
        self._refresh_cached_columns()
        # What the guard at the top of this method matches on: the object
        # identity of the FLAG array just installed.  Any verb that changes
        # the flags rebinds FLAG, so for it the guard fails and the next
        # materialise (the next save: snapshot, #5) spills again.
        self._materialised_flags = self.ds.FLAG.data
        report(values)

    def flag_autocorrelations(self):
        """Flag autocorrelation visibilities (``ANTENNA1 == ANTENNA2``).

        Auto baselines measure the total power of a single antenna: they carry
        no fringe information, so they are useless for imaging and are normally
        excluded from calibration.  Every visibility of an auto baseline is
        flagged, and ``FLAG_ROW`` is set for its row so that ``--optimize`` can
        drop the rows entirely.
        """
        for col in ("ANTENNA1", "ANTENNA2"):
            if col not in self.ds.data_vars:
                raise RuntimeError(
                    f"MS has no {col} column — cannot identify autocorrelations"
                )

        auto_row = self._scope(
            da.asarray(self.ds.ANTENNA1.data) == da.asarray(self.ds.ANTENNA2.data)
        )
        flags = self.ds.FLAG.data
        auto_flags = da.broadcast_to(auto_row[:, None, None], flags.shape)

        new_flags = da.logical_or(flags, auto_flags)
        new_flag_row = da.logical_or(self.ds.FLAG_ROW.data, auto_row)

        # The program's replay of the FLAG half (FLAG_ROW stays lazy: it is
        # measured over the antenna columns, which no child reads DATA for).
        self._record_layer(partial(flag_program._mask_autos))
        self.ds["FLAG"].data = new_flags
        self.ds["FLAG_ROW"] = (self.ds.FLAG_ROW.dims, new_flag_row)
        self.changed["FLAG"] = True
        self.changed["FLAG_ROW"] = True

        n_vis = int(np.prod(flags.shape))

        def report(n_auto_rows, n_flag_rows):
            n_auto_vis = int(n_auto_rows) * int(np.prod(flags.shape[1:]))
            print(
                "flag_autocorrelations: %d auto-baseline rows, %d visibilities"
                " flagged (%.2f%% of all); %d rows now flagged in total"
                % (
                    int(n_auto_rows),
                    n_auto_vis,
                    100.0 * n_auto_vis / n_vis if n_vis else 0.0,
                    int(n_flag_rows),
                )
            )
        self._report([da.sum(auto_row), da.sum(new_flag_row)], report)

    def flag_uv_above(self, uv_limit):
        """
        Flag rows where sqrt(u^2 + v^2) exceeds uv_limit (in meters).

        Every visibility of such a row is flagged in ``FLAG``, and ``FLAG_ROW``
        is set as well, as :meth:`flag_autocorrelations` does.  Setting
        ``FLAG_ROW`` alone (up to 1.0.34) was not enough: WSClean, and every
        reader that looks at ``FLAG`` only, imaged the cut rows, and an
        averaged ``--msout`` carried the cut in ``FLAG_ROW`` alone
        (meerkat_imaging#46).
        """
        print("flag_uv_above: %.1f m" % uv_limit)

        # Read from the live dataset: self.u_arr/v_arr/flag_row are __init__
        # snapshots that go stale once rows have been selected.
        uvw = self.ds["UVW"].data
        abs_uv = uvw[:, 0] * uvw[:, 0] + uvw[:, 1] * uvw[:, 1]
        uv_flag_mask = self._scope(da.greater(abs_uv, uv_limit * uv_limit))
        new_flag_row = da.logical_or(uv_flag_mask, self.ds["FLAG_ROW"].data)

        flags = self.ds.FLAG.data
        new_flags = da.logical_or(
            flags, da.broadcast_to(uv_flag_mask[:, None, None], flags.shape))
        # The program's replay of the FLAG half (FLAG_ROW stays lazy: it is
        # measured over UVW, which no child reads DATA for).
        self._record_layer(
            partial(flag_program._mask_uv_above, limit=float(uv_limit)))
        self.ds["FLAG"].data = new_flags
        self.changed["FLAG"] = True

        n_old = da.sum(self.ds["FLAG_ROW"].data)
        n_new = da.sum(new_flag_row)
        n_uv = da.sum(uv_flag_mask)
        max_uv = da.sqrt(da.max(abs_uv))

        def report(n_old_v, n_new_v, n_uv_v, max_uv_v):
            n_added = int(n_new_v) - int(n_old_v)
            print("flag_uv_above: max UV distance = %.1f m" % max_uv_v)
            print(
                "flag_uv_above: %d rows above uv limit, %d newly flagged (total: %d)"
                % (int(n_uv_v), n_added, int(n_new_v))
            )
        self._report([n_old, n_new, n_uv, max_uv], report)

        self.ds["FLAG_ROW"] = (self.ds.FLAG_ROW.dims, new_flag_row)
        self.changed["FLAG_ROW"] = True

    #: Rough cap on the floating-point values a single tfcrop block may hold.
    #: The block is the unit the algorithm fits over, so it has to be big enough
    #: for a meaningful bandpass and small enough to hold in memory: 8M values is
    #: 64 MB of float64, or 128 MB once the amplitude and its flags are both
    #: live, which is a reasonable working set per dask worker.
    AUTOFIT_BLOCK_VALUES = 8_000_000

    def _spill_directory(self, label):
        """A fresh directory for one auto-flagging run's per-block flags.

        All runs of this instance share one parent, removed when the instance
        is garbage collected or the interpreter exits, so a run leaves nothing
        behind; a later run's flags may be built on an earlier one's, so none
        is removed sooner.
        """
        if getattr(self, "_spill_root", None) is None:
            self._spill_root = tempfile.mkdtemp(
                prefix=".skarabina-spill-",
                dir=_spill_parent(getattr(self, "name", None) or "."),
            )
            weakref.finalize(
                self, shutil.rmtree, self._spill_root, ignore_errors=True
            )
        return tempfile.mkdtemp(prefix=label + "-", dir=self._spill_root)

    def _run_autofit(self, params, plane_function, block_function, label,
                     row_columns_fn=None):
        """Chunk the cube along time and run a plane-wise flagger over it.

        Shared by ``tfcrop`` and ``rflag``: both take the whole band and every
        correlation as the unit they work on, and neither can be vectorised
        across those axes, so both need the same chunking and reassembly.

        ``row_columns_fn`` supplies the per-block row columns
        (:meth:`_baseline_columns` by default; ``tf-nn`` passes
        :meth:`_nn_row_columns`).
        """
        import dask.array as _da

        print("%s: %s" % (label, _parameter_summary(params)))

        shape = self.ds.DATA.shape

        # The flag program: this verb's blocks run in worker processes rather
        # than dask threads (see skarabina.flag_program -- the GIL caps the
        # threaded blocks at a couple of cores).  Everything the verb needs --
        # the cheap layers recorded before it, the block function, the scope --
        # is replayable per block, so this branch needs no graph at all.
        program = self._program_for_recording()
        if program is not None and program.recordable():
            self._record_autofit(program, params, block_function, label, shape)
            return

        n_time, n_chan, n_corr = shape
        # The cube keeps the MS's own axis order, (time, chan, corr), and only
        # the *time* axis is chunked: a plane needs the whole band and every
        # correlation, so both are kept whole.  Getting this wrong is expensive
        # and silent -- transposing the chan and corr axes here made each block a
        # plane of two channels, and the fit then flagged every visibility in
        # the MS, 100 %, from a change that looked like a tidy-up.
        chunk = max(1, self.AUTOFIT_BLOCK_VALUES // max(1, n_chan * n_corr))
        chunk = min(chunk, max(1, n_time))
        if FIT_ROWS > 0 and chunk < n_time:
            chunk = min(aligned_row_chunk(chunk), n_time)

        def cube(array):
            """The data cube as (time, chan, corr), chunked along time.

            The band and correlation axes must each be a single chunk, since a
            plane needs both whole.  When the data already arrives that way --
            the usual case for a measurement set, where dask-ms reads a column
            as one array per data description -- the existing graph is used as
            it is.  Re-chunking would be a no-op in meaning but a real pass over
            the data in time, and on a 340k-row MS that pass is most of the run.
            """
            data = _da.asarray(array)
            aligned = FIT_ROWS <= 0 or all(
                n % FIT_ROWS == 0 for n in data.chunks[0][:-1]
            )
            if aligned and data.chunks[1:] == ((n_chan,), (n_corr,)):
                return data
            return _da.rechunk(data, (chunk, n_chan, n_corr))

        payload = cube(self._visibilities())
        existing = cube(self.ds.FLAG.data)
        # The blocks are paired by index, so the flags must be cut where the
        # data are.  They are not always: restore_flag_version sets FLAG from
        # an in-memory array, one chunk, and pairing that with a multi-chunk
        # DATA failed with an IndexError.
        if existing.chunks != payload.chunks:
            existing = existing.rechunk(payload.chunks)

        # One ``delayed`` call per block, evaluated exactly once, in ONE
        # ``compute``: that pass reads DATA and the incoming flags once, runs
        # the algorithm, writes each block's flags to the spill directory and
        # hands back only the two counts per block.  Nothing the size of the
        # table is ever held: a worker has one block in flight, and the result
        # lives on disk at one bit per visibility.  Every later pass (summary,
        # write) reads the flags back from there block by block, rather than
        # running the algorithm -- and the whole graph upstream of it -- again.
        row_columns = (row_columns_fn or self._baseline_columns)(payload.chunks[0])
        if self.defer_reports:
            self._defer_autofit(payload, existing, params, block_function,
                                row_columns, shape, label)
            return
        spill = self._spill_directory(label)
        block_function = _flags_to_spill(_prepare_block(block_function))
        counts = []
        paths = []
        scope_slices = self._scope_slices(payload.chunks[0])
        for time_index in range(payload.numblocks[0]):
            path = os.path.join(spill, "block%06d.npy" % time_index)
            paths.append(path)
            rows = [column.blocks[time_index] for column in row_columns]
            counts.append(
                delayed(block_function)(
                    payload.blocks[time_index], existing.blocks[time_index],
                    params, path, scope_slices[time_index], *rows,
                )
            )
        # The reports queued by earlier verbs read the same data (nan and clip
        # read DATA, as this pass does), so they are computed in this pass.
        pending, report_pending = self._take_pending()
        # Unoptimised for the reason given in materialise_flags: the blocks are
        # delayed, the reports arrays, and fusion would give each its own read.
        counts, *pending_values = dask.compute(counts, *pending, optimize_graph=False)
        report_pending(pending_values)
        counts = np.concatenate(counts) if counts else np.zeros((0, 3), int)
        new_count, _, newly = (int(n) for n in counts.sum(axis=0))
        total = int(np.prod(shape))

        new_flags = _da.concatenate(
            [
                _da.from_delayed(
                    delayed(_load_spilled_flags)(path, block_shape),
                    shape=block_shape, dtype=bool,
                )
                for path, block_shape in zip(
                    paths,
                    ((rows, n_chan, n_corr) for rows in payload.chunks[0]),
                )
            ],
            axis=0,
        ) if paths else _da.zeros(shape, dtype=bool, chunks=payload.chunks)

        self.ds["FLAG"] = (self.ds.FLAG.dims, new_flags)
        self.changed["FLAG"] = True
        # ``newly`` is the per-block set difference (see _flags_to_spill):
        # visibilities this verb flagged that were not flagged when it ran,
        # so a re-flag of an already-flagged one does not count and the
        # number can never be negative (#7).
        print(
            "%s: %d of %d visibilities flagged, %d newly (%.2f%% of all)"
            % (label, new_count, total, newly,
               100.0 * newly / total if total else 0.0)
        )

    def _record_autofit(self, program, params, block_function, label, shape):
        """Record one auto-flagger as a stage of the flag program.

        The same block function the lazy path runs is executed per block by
        the program's children (skarabina.flag_program resolves it by kind),
        on the same inputs: the visibilities, the flags as of this verb's
        position in the list, the row columns and the field scope.  The
        counts line prints when the program runs, from the children's sums.
        """
        kind = {
            _rflag_block: "rflag",
            _tfcrop_block: "tfcrop",
            _tf_nn_block: "tf_nn",
            _nn_flagger_block: "nn_flagger",
        }[block_function]
        if block_function in (_tf_nn_block, _nn_flagger_block):
            rows_kind = "nn"
        elif AUTOFIT_BASELINES and all(
            name in self.ds.data_vars for name in ("ANTENNA1", "ANTENNA2")
        ):
            rows_kind = "baselines"
        else:
            rows_kind = "none"

        total = int(np.prod(shape))

        def report(new_count, newly):
            print(
                "%s: %d of %d visibilities flagged, %d newly (%.2f%% of all)"
                % (label, new_count, total, newly,
                   100.0 * newly / total if total else 0.0)
            )
        program.append_stage(
            kind, params, block_function is _tfcrop_block, rows_kind, report
        )
        self.ds["FLAG"] = (self.ds.FLAG.dims, program.flags_array())
        self.changed["FLAG"] = True

    def _defer_autofit(self, payload, existing, params, block_function,
                       row_columns, shape, label):
        """The lazy form of :meth:`_run_autofit`, for a run that defers reports.

        The flags stay a graph of one delayed call per block and the counts
        are queued, so the run's final pass -- the write, or the pass that
        materialises the flags -- evaluates each block exactly once, sharing
        its read of DATA with every other step: no pass, and no spill, of the
        flagger's own.
        """
        plain = _prepare_block(block_function)
        blocks = []
        scope_slices = self._scope_slices(payload.chunks[0])
        for index in range(payload.numblocks[0]):
            rows = tuple(column.blocks[index] for column in row_columns) or None
            block = payload.blocks[index]
            blocks.append(da.from_delayed(
                delayed(plain)(block, existing.blocks[index], params, rows,
                               scope_slices[index]),
                shape=block.shape, dtype=bool,
            ))
        new_flags = da.concatenate(blocks, axis=0)
        self.ds["FLAG"] = (self.ds.FLAG.dims, new_flags)
        self.changed["FLAG"] = True
        total = int(np.prod(shape))

        def report(new_count, newly):
            # ``newly`` is the set difference ``new_flags & ~existing``:
            # visibilities this verb flagged that were not flagged when it
            # ran -- never a difference of two independently-evaluated
            # totals, which is what made it able to print a negative count
            # (#7).  A re-flag of an already-flagged visibility does not
            # count as new.
            new_count, newly = int(new_count), int(newly)
            print(
                "%s: %d of %d visibilities flagged, %d newly (%.2f%% of all)"
                % (label, new_count, total, newly,
                   100.0 * newly / total if total else 0.0)
            )
        self._report(
            [da.sum(new_flags), da.sum(new_flags & ~existing)], report
        )

    def _baseline_columns(self, row_chunks):
        """``[ANTENNA1, ANTENNA2, SCAN_NUMBER]`` chunked like the data, or ``[]``.

        Empty when :data:`AUTOFIT_BASELINES` is off or the antennas are not in
        the dataset; the scan is None-padded when the MS has no scan column, so
        a block always receives ``(antenna1, antenna2, scan)``.
        """
        if not AUTOFIT_BASELINES:
            return []
        names = ("ANTENNA1", "ANTENNA2")
        if any(name not in self.ds.data_vars for name in names):
            return []
        columns = [da.asarray(self.ds[name].data).rechunk((row_chunks,))
                   for name in names]
        if "SCAN_NUMBER" in self.ds.data_vars:
            columns.append(da.asarray(self.ds.SCAN_NUMBER.data).rechunk((row_chunks,)))
        else:
            columns.append(da.full(sum(row_chunks), -1, chunks=(row_chunks,), dtype=np.int32))
        return columns

    def _nn_row_columns(self, row_chunks):
        """``[ANTENNA1, ANTENNA2, SCAN_NUMBER, TIME]`` chunked like the data.

        The ``tf-nn`` verb's serving protocol carries the per-row antennas
        and times (the server derives uvw and integration grouping from
        them), so unlike :meth:`_baseline_columns` these are not optional:
        a missing column is an error at run time rather than a silently
        un-modelled row.
        """
        names = ("ANTENNA1", "ANTENNA2", "TIME")
        missing = [name for name in names if name not in self.ds.data_vars]
        if missing:
            raise RuntimeError(
                "tf-nn needs the %s column(s) of the MS" % ", ".join(missing)
            )
        columns = [
            da.asarray(self.ds[name].data).rechunk((row_chunks,))
            for name in ("ANTENNA1", "ANTENNA2")
        ]
        if "SCAN_NUMBER" in self.ds.data_vars:
            columns.append(
                da.asarray(self.ds.SCAN_NUMBER.data).rechunk((row_chunks,))
            )
        else:
            columns.append(
                da.full(
                    sum(row_chunks), -1, chunks=(row_chunks,), dtype=np.int32
                )
            )
        columns.append(da.asarray(self.ds.TIME.data).rechunk((row_chunks,)))
        return columns

    def flag_rflag(self, params):
        """Flag outliers from sliding-window statistics (a CASA ``rflag``).

        See :mod:`skarabina.rflag` for the algorithm and its deviations from the
        published one.  Shares its chunking with :meth:`flag_tfcrop`.
        """
        self._run_autofit(params, rflag_plane, _rflag_block, "flag_rflag")

    def flag_tfcrop(self, params):
        """Flag outliers on the 2-D time-frequency plane (a CASA ``tfcrop``).

        See :mod:`skarabina.tfcrop` for the algorithm and its deviations from
        the published one.  Shares its chunking with :meth:`flag_rflag`, which
        needs the same time-chunked, whole-band blocks; the chunk is the fit
        unit, so its length *is* CASA's ``ntime``.
        """
        self._run_autofit(params, tfcrop_plane, _tfcrop_block, "flag_tfcrop")

    def flag_tf_nn(self, params):
        """Flag with ``tfcrop`` and a served neural flagger, combined per block.

        See :mod:`skarabina.tf_nn` for the combination and its rationale.
        Shares its chunking with :meth:`flag_tfcrop` (the chunk is
        tfcrop's fit unit), and adds the per-row antenna/time columns the
        serving protocol needs (:meth:`_nn_row_columns`).
        """
        if self.chan_freq_hz is None:
            raise RuntimeError(
                "No SPECTRAL_WINDOW/CHAN_FREQ found in MS — tf-nn cannot"
                " describe the channel axis to the flagging server"
            )
        params.chan_freq_hz = self.chan_freq_hz
        self._run_autofit(
            params, tfcrop_plane, _tf_nn_block, "flag_tf_nn",
            row_columns_fn=self._nn_row_columns,
        )

    def flag_nn_flagger(self, params):
        """Union in the flags of a served neural flagger (the ``nn-flagger`` verb).

        See :mod:`skarabina.nn_flagger`.  Shares its chunking with
        :meth:`flag_tfcrop` and needs the per-row antenna/time columns the
        serving protocol requires (:meth:`_nn_row_columns`).
        """
        if self.chan_freq_hz is None:
            raise RuntimeError(
                "No SPECTRAL_WINDOW/CHAN_FREQ found in MS — nn-flagger cannot"
                " describe the channel axis to the flagging server"
            )
        params.chan_freq_hz = self.chan_freq_hz
        self._run_autofit(
            params, None, _nn_flagger_block, "flag_nn_flagger",
            row_columns_fn=self._nn_row_columns,
        )

    def flag_spectral_window(self, yaml_file):
        """
        Flag spectral windows from a YAML configuration file.

        YAML format — a list of entries, each with:
          spw: [[fmin_MHz, fmax_MHz], ...]   # frequency ranges to flag
          uv_below: <meters>                  # optional: only flag rows with UV < this
          uv_above: <meters>                  # optional: only flag rows with UV > this
        """
        if self.chan_freq_hz is None:
            raise RuntimeError(
                "No SPECTRAL_WINDOW/CHAN_FREQ found in MS — cannot flag by frequency"
            )

        with open(yaml_file) as f:
            entries = yaml.safe_load(f)

        if not isinstance(entries, list):
            raise RuntimeError("Spectral window YAML must be a list of entries")

        nchan = len(self.chan_freq_hz)
        ncorr = self.ds.FLAG.shape[2]
        # uv distance per row, lazy and chunked like the flags.  It used to be
        # computed eagerly (a pass over UVW of its own), and the row gates
        # built from it were numpy arrays: combined with the numpy channel
        # mask, da.logical_and of two numpy operands returned a NUMPY
        # (nrow, nchan, 1) array -- materialised whole, ~4 GB per YAML entry on
        # a 1.6M-row x 2511-channel MS, and embedded in the graph.  Everything
        # per row now stays a dask array, so an entry costs a chunk at a time.
        # UVW comes from the live dataset (self.u_arr/self.v_arr are the
        # __init__ snapshots and go stale after row selection).
        uvw = self.ds["UVW"].data
        uv_dist = da.sqrt(uvw[:, 0] ** 2 + uvw[:, 1] ** 2)
        row_chunks = self.ds.FLAG.data.chunks[0]
        # Read FLAG fresh from the live dataset so we OR onto the current
        # flags (including NaN/clip flags from flag_data), not the stale
        # __init__ snapshot.
        old_flags = self.ds.FLAG.data
        new_flags = old_flags

        # The combined flag update is built lazily, so the whole YAML costs no
        # pass of its own; the per-entry counts factor to channels x rows x
        # corr from the two 1-D gates and are queued with the run's reports.
        entry_stats = []  # (idx, n_chan, n_ranges, row count, uv_info)
        program_entries = []  # (chan_mask, uv_below, uv_above) per entry
        for idx, entry in enumerate(entries):
            spw_ranges = entry.get("spw", [])
            uv_below = entry.get("uv_below")
            uv_above = entry.get("uv_above")

            # Build channel mask: True where frequency falls in any range.
            # chan_freq_hz is a numpy array, so this is cheap and eager.
            chan_mask = np.zeros(nchan, dtype=bool)
            for fmin_mhz, fmax_mhz in spw_ranges:
                fmin_hz = float(fmin_mhz) * 1e6
                fmax_hz = float(fmax_mhz) * 1e6
                chan_mask = np.logical_or(
                    chan_mask,
                    (self.chan_freq_hz >= fmin_hz) & (self.chan_freq_hz <= fmax_hz),
                )
            n_chan_flagged = int(np.sum(chan_mask))

            # Per-row gate: which rows this entry applies to (lazy).
            row_gate = self._scope(
                da.ones(self.ds.FLAG.shape[0], dtype=bool, chunks=(row_chunks,))
            )
            uv_info = ""
            if uv_below is not None:
                row_gate = row_gate & (uv_dist < float(uv_below))
                uv_info += f", UV < {uv_below} m"
            if uv_above is not None:
                row_gate = row_gate & (uv_dist > float(uv_above))
                uv_info += f", UV > {uv_above} m"
            entry_stats.append(
                (idx, n_chan_flagged, len(spw_ranges), da.sum(row_gate), uv_info)
            )

            # The (nrow, nchan, ncorr) contribution from the two 1-D gates,
            # ORed into the running flags: the dask gate on the left keeps the
            # product a dask array.
            spw_flag = row_gate[:, np.newaxis, np.newaxis] & chan_mask[np.newaxis, :, np.newaxis]
            new_flags = da.logical_or(new_flags, spw_flag)
            program_entries.append(
                (chan_mask, uv_below, uv_above))

        # One layer replaying every entry's contribution to FLAG (the
        # per-entry count lines stay with the parent's UVW reductions).
        self._record_layer(
            partial(flag_program._mask_spectral, entries=program_entries))

        def report(*row_counts):
            for (idx, n_chan, n_ranges, _, uv_info), n_rows in zip(entry_stats, row_counts):
                print(
                    "flag_spectral_window[%d]: %d channels in %d range(s),"
                    " flagged %d visibilities%s"
                    % (idx, n_chan, n_ranges, n_chan * int(n_rows) * ncorr, uv_info)
                )
        self._report([rows for _, _, _, rows, _ in entry_stats], report)

        # Keep FLAG as a lazy dask array — downstream methods and writers
        # expect self.ds["FLAG"].data to stay lazy (they call .compute()).
        self.ds["FLAG"].data = new_flags
        self.changed["FLAG"] = True

    def flag_data(self, operations=None, defer=None):
        """
        flag_data: Flag all NAN visibilities.

        ``defer`` lets a caller that runs several operations in sequence avoid
        a full pass over ``DATA`` per operation.  Pass a dict; the reductions
        are collected into it as ``defer[label] = (label, |data|, mask)`` and
        nothing is computed.  The caller then evaluates them all at once with
        :meth:`report_data_flags`, which shares the single ``abs(DATA)``
        subgraph between every entry.  When ``defer`` is None the statistics are
        computed and printed here, as before.
        """
        if operations is None:
            operations = {}
        # Read from the live dataset: self.data/self.flag are __init__
        # snapshots that go stale once rows have been selected.
        abs_vis = da.abs(self._visibilities())
        update = False
        n_nan = 0
        n_clip = 0

        old_flags = self.ds.FLAG.data
        if "NAN" in operations:
            nan_flag_mask = self._scope(da.isnan(abs_vis))
            n_nan = da.sum(nan_flag_mask)
            nan_updated_flags = da.logical_or(nan_flag_mask, old_flags)
            update = True
        else:
            nan_updated_flags = old_flags

        if "CLIP" in operations:
            clip_min, clip_max = operations["CLIP"]
            min_flag_mask = da.less_equal(abs_vis, clip_min)
            max_flag_mask = da.greater_equal(abs_vis, clip_max)
            clip_flag_mask = self._scope(da.logical_or(min_flag_mask, max_flag_mask))
            n_clip = da.sum(clip_flag_mask)
            clip_updated_flags = da.logical_or(clip_flag_mask, nan_updated_flags)
            update = True
        else:
            clip_updated_flags = nan_updated_flags

        if update:
            self.ds["FLAG"].data = clip_updated_flags
            self.changed["FLAG"] = True

            if defer is not None:
                # Collect for one shared evaluation; the caller owns the print.
                # Its shared abs(DATA) subgraph belongs to this process, so
                # an auto-flagger after it cannot replay it: stay lazy.
                self._poison_program(
                    "flag_data(defer=...) evaluates its masks in-process")
                if "NAN" in operations:
                    defer[("nan",)] = abs_vis, nan_flag_mask
                if "CLIP" in operations:
                    defer[("clip", clip_min, clip_max)] = abs_vis, clip_flag_mask
                return

            total_v = int(np.prod(self.ds.FLAG.shape))

            def nan_report(count):
                if "NAN" in operations:
                    print(
                        "flag_data (NaN): flagged %d / %d visibilities (%.2f%%)"
                        % (int(count), total_v, 100.0 * int(count) / total_v)
                    )

            def clip_report(count):
                if "CLIP" in operations:
                    print(
                        "flag_data (clip [%s, %s]): flagged %d / %d visibilities (%.2f%%)"
                        % (
                            clip_min,
                            clip_max,
                            int(count),
                            total_v,
                            100.0 * int(count) / total_v,
                        )
                    )
            # Queued with the other steps' reports when a run defers them;
            # the recorded layers let the flag program settle these from the
            # children's sums instead of a second pass over DATA.
            nan_layer = clip_layer = None
            if "NAN" in operations:
                nan_layer = self._record_layer(
                    partial(flag_program._mask_nan))
                if nan_layer is not None:
                    nan_layer.report = nan_report
            if "CLIP" in operations:
                clip_layer = self._record_layer(
                    partial(flag_program._mask_clip, low=clip_min,
                            high=clip_max))
                if clip_layer is not None:
                    clip_layer.report = clip_report
            self._report([da.asarray(n_nan)], nan_report, layer=nan_layer)
            self._report([da.asarray(n_clip)], clip_report, layer=clip_layer)

    def flag_extend(self, params):
        """Grow flags into their neighbours (CASA ``flagdata(mode='extend')``).

        Parameter names and defaults are CASA's; the semantics and their
        documentation gaps are in :mod:`skarabina.extend`.  The time
        neighbours and growth groups come from the ANTENNA/TIME/SCAN_NUMBER
        index columns, read once, eagerly -- they are small.
        """
        flag = self.ds.FLAG.data
        ant1 = np.asarray(self.ds.ANTENNA1.data)
        ant2 = np.asarray(self.ds.ANTENNA2.data)
        time = np.asarray(self.ds.TIME.data)
        try:
            scan = np.asarray(self.ds.SCAN_NUMBER.data)
        except AttributeError:
            scan = np.zeros(len(ant1), dtype=np.int32)
        prev_idx, next_idx, group_ids, group_sizes = time_neighbours(
            ant1, ant2, scan, time
        )

        if params.extendpols:
            # Growth is computed on the per-(row, chan) union of the
            # correlations; since the grown mask contains its input, ORing it
            # back flags all correlations wherever any one was flagged --
            # which is exactly what extendpols asks for.  --field scopes both
            # the growth sources and its targets.
            union = self._scope(da.any(flag, axis=2))
            grown = grow_flags(
                union, prev_idx, next_idx, group_ids, group_sizes, params
            )
            new_flag = da.logical_or(flag, self._scope(grown[:, :, None]))
        else:
            # Each correlation grown independently: extendpols=False must not
            # leak a flag from one correlation into another.
            grown_corrs = [
                self._scope(grow_flags(
                    self._scope(flag[:, :, corr]), prev_idx, next_idx,
                    group_ids, group_sizes, params,
                ))
                for corr in range(int(flag.shape[2]))
            ]
            new_flag = da.logical_or(flag, da.stack(grown_corrs, axis=2))

        # grow_flags works per time-neighbour group and returns that grouping's
        # row chunks; every other variable (ROWID included) keeps FLAG's, and
        # the in-place write refuses a mismatch ("ROWID shape and/or chunking
        # does not match that of FLAG").
        #
        # The growth crosses rows (per-baseline groups, neighbour indices),
        # so a block cannot replay it: an auto-flagger after this verb runs
        # on the lazy path.
        self._poison_program("extend grows flags across rows")
        new_flag = new_flag.rechunk(flag.chunks)
        self.ds["FLAG"].data = new_flag
        self.changed["FLAG"] = True

        def report(n_new, n_old):
            size = flag.size
            print(
                "extend: +%d visibilities (%.2f%% -> %.2f%% flagged)"
                % (
                    int(n_new) - int(n_old),
                    100.0 * int(n_old) / size if size else 0.0,
                    100.0 * int(n_new) / size if size else 0.0,
                )
            )
        self._report([da.sum(new_flag), da.sum(flag)], report)

    def report_data_flags(self, defer):
        """Evaluate and print the reductions collected by ``flag_data(defer=...)``.

        One ``dask.compute`` covers every entry, so ``abs(DATA)`` — the
        expensive part, and the only thing here that reads the data column — is
        built once no matter how many operations were deferred.  This is what
        keeps an ordered sequence of N operations at one pass over ``DATA``
        instead of N.
        """
        if not defer:
            return
        entries = list(defer.items())
        total_v = int(np.prod(self.ds.FLAG.shape))

        def report(*counts):
            for (label, _), count in zip(entries, counts):
                kind = label[0]
                if kind == "nan":
                    print(
                        "flag_data (NaN): flagged %d / %d visibilities (%.2f%%)"
                        % (int(count), total_v, 100.0 * int(count) / total_v)
                    )
                else:
                    _, clip_min, clip_max = label
                    print(
                        "flag_data (clip [%s, %s]): flagged %d / %d visibilities (%.2f%%)"
                        % (
                            clip_min,
                            clip_max,
                            int(count),
                            total_v,
                            100.0 * int(count) / total_v,
                        )
                    )
        self._report([da.sum(mask) for _, (_, mask) in entries], report)

    def _report_integrations(self, time=None):
        """Report the integration structure of the MS, gap-tolerantly.

        Integrations are counted via :func:`group_integrations` rather than by
        counting distinct TIME values, so an integration whose rows were
        stamped with more than one TIME value counts once instead of twice.
        Groups holding fewer rows than a complete baseline set are called out:
        that is the shape of the "incomplete integration group" warning, and it
        is worth knowing about before time averaging.
        """
        if "TIME" not in self.ds.data_vars:
            return
        if time is None:
            time = self.ds.TIME.data.compute()
        if time.size == 0:
            return

        groups = group_integrations(time)
        counts = np.array([end - start for start, end in groups])
        print(f"    Integrations: {len(groups)}")

        starts = np.array([start for start, _ in groups])
        if len(starts) > 1:
            cadence = float(np.median(np.diff(time[starts])))
            print("    Integration cadence: %.3f s" % cadence)

        # Number of baselines in a complete integration, autos included.  A
        # group smaller than this has lost baselines (from flagging + optimize,
        # or because it is a subset of the MS).
        nant = None
        for sub in self.sub_table_names:
            if sub.endswith("/ANTENNA"):
                try:
                    at = table(sub, ack=False)
                    nant = at.nrows()
                    at.close()
                except Exception:
                    nant = None
                break
        if nant:
            complete = nant * (nant + 1) // 2
            # Only meaningful if the MS actually holds full integrations;
            # a deliberately reduced MS (a single field, say) has smaller ones.
            if counts.max() >= complete:
                n_short = int((counts < complete).sum())
                if n_short:
                    print(
                        "    Incomplete integration groups: %d/%d"
                        " (fewer than %d baselines)"
                        % (n_short, len(groups), complete)
                    )

    def summary(self):
        # The dask arrays, not the xarray DataArrays: da.sum of a DataArray
        # goes through its __array__, which evaluates the whole column
        # eagerly -- a separate pass over everything FLAG depends on (DATA, for
        # nan/clip), holding the whole flag cube in memory at once.
        num_flagged = da.sum(self.ds.FLAG.data)
        rows_flagged = da.sum(self.ds.FLAG_ROW.data)
        total = da.prod(da.array(self.ds.FLAG.shape))
        rows_total = da.prod(da.array(self.ds.FLAG_ROW.shape))
        percent = 100.0 * (num_flagged / total)
        rows_percent = 100.0 * (rows_flagged / rows_total)

        # Histogram of unflagged visibilities per row
        n_unflagged = da.sum(da.logical_not(self.ds.FLAG.data), axis=(1, 2))
        n_flagged_per_row = da.sum(self.ds.FLAG.data, axis=(1, 2))
        max_per_row = da.prod(da.array(self.ds.FLAG.shape[1:]))
        frac = n_unflagged / max_per_row
        bins = [
            da.sum(frac == 0.0),
            da.sum((frac > 0.0) & (frac <= 0.25)),
            da.sum((frac > 0.25) & (frac <= 0.50)),
            da.sum((frac > 0.50) & (frac <= 0.75)),
            da.sum((frac > 0.75) & (frac < 1.0)),
            da.sum(frac == 1.0),
        ]
        min_unflagged = da.min(n_unflagged)
        max_unflagged = da.max(n_unflagged)
        min_flagged = da.min(n_flagged_per_row)
        max_flagged = da.max(n_flagged_per_row)
        total_per_row = n_unflagged + n_flagged_per_row
        min_total_per_row = da.min(total_per_row)
        max_total_per_row = da.max(total_per_row)

        # Derive UV coordinates from the live dataset so the UV
        # percentiles, max-uv, and integration-time limit reflect any
        # averaging/optimize that has run (self.u_arr/v_arr are the
        # original __init__ snapshot and go stale once rows change).
        uvw = self.ds["UVW"].data
        u_arr = uvw[:, 0]
        v_arr = uvw[:, 1]
        abs_uv = da.sqrt(u_arr * u_arr + v_arr * v_arr)
        percentile_inputs = [25, 33, 50, 75, 95, 100]
        percentile_values = da.percentile(abs_uv.flatten(), percentile_inputs)

        # The per-row columns the report prints from, computed with the rest:
        # after time averaging they are graphs over the flags, and computing
        # them one by one in the report was a pass over DATA each.
        column_names = [name for name in ("TIME", "INTERVAL", "EXPOSURE", "FIELD_ID")
                        if name in self.ds.data_vars]

        # Printed by report(), when the values are in: now, or -- in a run
        # that defers its reports -- after the pass that computes them with
        # the write, so the summary costs no pass of its own.
        def report(
            percentile_values, num_flagged, rows_flagged, total,
            rows_total, percent, rows_percent, bins,
            min_unflagged, max_unflagged, min_flagged, max_flagged,
            max_per_row, min_total_per_row, max_total_per_row,
            column_values,
        ):
            columns = dict(zip(column_names, column_values))
            print(f"Flagging Summary ({self.name}): {percent} % - {num_flagged}/{total}.")
            print(f"    flags: {percent:4.2f} % - {num_flagged}/{total}.")
            print(f"    rows: {rows_percent:4.2f} % - {rows_flagged}/{rows_total}.")
            print(f"    max-uv: {percentile_values[-1]:4.2f}")
            print("    UV-Percentiles: ")
            for p, v in zip(percentile_inputs, percentile_values):
                print(f"        {p:6f}: \t{v:7.2f}")
            print("    Row flagging histogram (% of visibilities unflagged):")
            labels = ["   0%", " 1-25%", "26-50%", "51-75%", "76-99%", "  100%"]
            for label, count in zip(labels, bins):
                pct = 100.0 * int(count) / int(rows_total) if int(rows_total) > 0 else 0.0
                bar = "#" * max(1, int(pct / 2))
                print(f"        {label}: {int(count):8d} ({pct:5.1f}%) {bar}")
            print(
                f"    Visibilities per row: {int(max_per_row)} total"
                f" (unflagged: min={int(min_unflagged)}, max={int(max_unflagged)};"
                f" flagged: min={int(min_flagged)}, max={int(max_flagged)})",
            )
            if int(min_total_per_row) == int(max_total_per_row):
                print(
                    f"    Row size check: all rows consistent"
                    f" ({int(min_total_per_row)} elements each)"
                )
            else:
                print(
                    f"    Row size check: INCONSISTENT —"
                    f" min={int(min_total_per_row)}, max={int(max_total_per_row)}"
                )
            if self.chan_freq_hz is not None:
                nchan = len(self.chan_freq_hz)
                fmin = self.chan_freq_hz[0] / 1e6
                fmax = self.chan_freq_hz[-1] / 1e6
                span = fmax - fmin
                widths = self.chan_width_hz
                if widths is not None and len(widths) == nchan:
                    # Report the spectrum actually present (the sum of the channel
                    # widths), not the span between the band edges: those differ
                    # when --optimize has dropped channels from the middle of the
                    # band, and the span would then overstate the band.
                    bw = float(np.sum(widths)) / 1e6
                    chan_width = float(np.median(widths)) / 1e3
                    print(
                        f"    Spectral windows: {self.nspw}"
                        f" (channels: {nchan},"
                        f" {fmin:.3f}–{fmax:.3f} MHz,"
                        f" {chan_width:.1f} kHz each,"
                        f" {bw:.1f} MHz of spectrum)"
                    )
                    gaps = np.diff(self.chan_freq_hz) > 0.5 * (
                        np.asarray(widths)[1:] + np.asarray(widths)[:-1]
                    )
                    if gaps.any():
                        hole = float(np.sum(np.diff(self.chan_freq_hz)[gaps])) - float(
                            np.sum(np.asarray(widths)[1:][gaps])
                        )
                        print(
                            f"    Band has holes: {hole / 1e6:.3f} MHz inside the"
                            f" {span:.1f} MHz span is not covered by any channel"
                        )
                else:
                    print(
                        f"    Spectral windows: {self.nspw}"
                        f" (channels: {nchan},"
                        f" {fmin:.3f}–{fmax:.3f} MHz,"
                        f" bandwidth: {span:.1f} MHz)"
                    )

                # Fringe-rotation integration time limit (Wijnholds 2018, MNRAS).
                # Time averaging causes decorrelation that depends on baseline
                # length, frequency, and angular distance ℓ from the phase centre
                # (see max_integration_time).  --field-of-view is the full width of
                # the field of view, matching skarabina-analyze --image-fov; ℓ is
                # half of it, the distance from the phase centre to its edge.
                max_uv = percentile_values[-1]
                nu_max = fmax * 1e6
                fov_rad = getattr(self, "_fov_rad", 0.0174533)

                print(
                    "    Max integration time (fringe-rotation limit,"
                    " FOV=%.2f deg full width):" % math.degrees(fov_rad)
                )
                # The 10% row is TIME_AVERAGE_LOSS, the criterion
                # `skarabina-analyze` quotes as max_integration_time_s, so the two
                # commands can be compared directly.
                loss_pcts = sorted({1, 3, 5, int(round(TIME_AVERAGE_LOSS * 100))})
                for loss_pc in loss_pcts:
                    print(
                        "        %d%% loss:  %5.1f s"
                        % (loss_pc, max_integration_time(nu_max, max_uv, fov_rad, loss_pc / 100.0))
                    )

                if "INTERVAL" in self.ds.data_vars:
                    dt_current = integration_interval(columns["INTERVAL"])
                    if dt_current is not None:
                        print("    Current integration time: %.1f s" % dt_current)
                elif "EXPOSURE" in self.ds.data_vars:
                    dt_current = integration_interval(columns["EXPOSURE"])
                    if dt_current is not None:
                        print("    Current integration time: %.1f s" % dt_current)

                self._report_integrations(columns.get("TIME"))

            # Field listing
            print("    Fields:")
            field_names = {}
            for s in self.sub_table_names:
                if s.endswith("/FIELD"):
                    try:
                        ft = table(s, ack=False)
                        names = ft.getcol("NAME")
                        ft.close()
                        for i, name in enumerate(names):
                            field_names[i] = name.strip()
                    except Exception:
                        pass

            # FIELD_ID may be a data variable (multi-field MS) or an
            # attribute (single-field MS).
            if "FIELD_ID" in columns:
                field_ids = columns["FIELD_ID"]
                unique_ids = np.unique(field_ids)
            else:
                unique_ids = [int(self.ds.attrs.get("FIELD_ID", 0))]

            for fid in sorted(unique_ids):
                if "FIELD_ID" in columns:
                    n = int(np.sum(field_ids == fid))
                else:
                    n = int(self.ds.FLAG.shape[0])
                name = field_names.get(int(fid), f"FIELD_ID={fid}")
                print(f"        {fid}: {name:20s} {n:8d} rows")

        self._report(
            [
                percentile_values, num_flagged, rows_flagged, total,
                rows_total, percent, rows_percent, bins,
                min_unflagged, max_unflagged, min_flagged, max_flagged,
                max_per_row, min_total_per_row, max_total_per_row,
                [self.ds[name].data for name in column_names],
            ],
            report,
        )

    def time_average(self, factor):
        """
        Average every <factor> consecutive time samples of each baseline.

        Rows are grouped by (FIELD_ID, SCAN_NUMBER, ANTENNA1, ANTENNA2) — the
        baseline plus the boundaries a bin may not cross — and each group's
        rows are binned by time rank, ``factor`` integrations per bin.  The
        output is ordered time-major (bin centre, then baseline), so every
        output timestamp carries the full baseline set and the row count stays
        a multiple of the baseline count (killMS's conformance requirement).
        Incomplete trailing bins are dropped, matching the old row trim.

        Flags follow CASA ``mstransform`` (skarabina#16,
        :func:`_flag_aware_average`): a row with FLAG_ROW set counts as
        flagged everywhere; DATA, WEIGHT_SPECTRUM and SIGMA_SPECTRUM are
        taken over a bin's unflagged samples (mean / sum / inverse-variance)
        and the output sample is unflagged; only a sample whose every input
        is flagged is flagged, and it keeps the average of all of them.
        FLAG_ROW is set where every output sample of the row is flagged.
        Geometry (UVW, TIME, INTERVAL, EXPOSURE) is averaged **unmasked**
        over the whole bin: a fully-flagged bin keeps a valid timestamp and
        UVW.  ANTENNA1/2 and the other per-row metadata are constant within
        a bin (its first row).
        """
        if factor < 2:
            return

        nrow = self.ds.FLAG.shape[0]
        if factor > nrow:
            print(
                f"Time-averaging: factor {factor} is larger than the"
                f" {nrow} rows in the MS — skipping"
            )
            return

        row_dim = self.ds.DATA.dims[0]

        # Labels and times are read eagerly: five small per-row columns
        # (tens of MB even on a 1.8M-row MS) build the whole grouping, while
        # every visibility column below stays lazy.
        def _meta(name, dtype, default=0):
            if name in self.ds.data_vars:
                return np.asarray(self.ds[name].values).astype(dtype, copy=False)
            return np.full(nrow, default, dtype=dtype)

        a1 = _meta("ANTENNA1", np.int64)
        a2 = _meta("ANTENNA2", np.int64)
        scan = _meta("SCAN_NUMBER", np.int64)
        field = _meta("FIELD_ID", np.int64)
        time = _meta("TIME", np.float64)

        # One group per (field, scan, baseline): bins never cross a scan or
        # field boundary, and each baseline averages only its own rows —
        # never a neighbouring baseline's (skarabina#15).
        key = np.stack([field, scan, a1, a2], axis=1)
        uniq, labels = np.unique(key, axis=0, return_inverse=True)
        labels = labels.reshape(-1)

        # Rank each row within its group in ascending TIME (this also
        # tolerates input that is not time-sorted).
        order = np.lexsort((time, labels))
        sizes = np.bincount(labels, minlength=uniq.shape[0])
        starts = np.cumsum(sizes) - sizes
        within = np.empty(nrow, dtype=np.int64)
        within[order] = np.arange(nrow) - np.repeat(starts, sizes)

        # Complete bins only, per group — the old "discarding trailing rows"
        # behaviour, now per baseline instead of over the whole table.
        n_bins = sizes // factor
        full_limit = (n_bins * factor)[labels]
        in_bin = within < full_limit
        if not in_bin.any():
            print(
                f"Time-averaging: factor {factor} exceeds every baseline's"
                f" integration count — skipping"
            )
            return
        kept = np.nonzero(in_bin)[0]
        n_new = int(n_bins.sum())
        print(
            "Time-averaging: factor %d → %d rows across %d baseline groups"
            " (%d trailing rows dropped)" % (factor, n_new, len(uniq), nrow - len(kept))
        )

        # Output order: time-major.  Every row of a bin shares the bin's
        # centre TIME, so sorting by (bin centre, baseline label) puts each
        # timestamp's full baseline set together, consistently labelled, and
        # keeps scans/fields in time order (killMS reshapes rows as
        # (n_time_blocks, nbl, ...)).
        binid = within // factor
        maxb = int(binid.max()) + 1
        gid = labels[kept].astype(np.int64) * maxb + binid[kept]
        counts = np.bincount(gid)
        bin_mean = np.bincount(gid, weights=time[kept]) / np.maximum(counts, 1)
        centre = np.empty(nrow, dtype=np.float64)
        centre[kept] = bin_mean[gid]
        perm = kept[np.lexsort((labels[kept], centre[kept]))]

        # Reorder the whole dataset first; afterwards every column lives in
        # bins of exactly `factor` consecutive rows, so the block reductions
        # below average one bin per output row.
        self.ds = self.ds.isel({row_dim: perm})

        # A row-flagged row counts as flagged in every channel and
        # correlation (CASA's flag cube): its samples join no average.
        flag = self.ds["FLAG"].data | self.ds["FLAG_ROW"].data[:, None, None]

        def _vars(name):
            return self.ds[name].data if name in self.ds.data_vars else None

        # mstransform's semantics (skarabina#16): an output sample is the
        # mean of its unflagged inputs and unflagged; it is flagged only
        # when every input is, and then keeps the mean of all of them.
        # Every bin holds exactly `factor` samples (trailing rows dropped).
        averaged = _flag_aware_average(
            lambda x: _block_reduce(np.sum, x, factor, 0),
            flag,
            np.float32(factor),
            data=_vars("DATA"),
            weight=_vars("WEIGHT_SPECTRUM"),
            sigma=_vars("SIGMA_SPECTRUM"),
        )

        # Geometry is averaged UNMASKED over the bin: TIME/UVW take the bin
        # centre (a mean of every sample, flagged or not), INTERVAL and
        # EXPOSURE sum the bin's integrations.  A fully-flagged bin therefore
        # keeps a valid timestamp and uvw (the old masked mean divided 0/1
        # and zeroed them) and stays flagged through FLAG / FLAG_ROW.
        for col in ("UVW", "TIME"):
            if col in self.ds.data_vars:
                averaged[col] = _block_reduce(np.mean, self.ds[col].data, factor, 0)

        for col in ("INTERVAL", "EXPOSURE"):
            if col in self.ds.data_vars:
                averaged[col] = _block_reduce(np.sum, self.ds[col].data, factor, 0)

        # FLAG_ROW follows FLAG: an output row is row-flagged when every one
        # of its samples is flagged (mstransform), so a bin with one bad
        # integration no longer loses the good one.
        averaged["FLAG_ROW"] = da.all(averaged["FLAG"], axis=(1, 2))

        # Step 2: subsample the dataset to keep every <factor>-th row.
        # ANTENNA1/2, SCAN_NUMBER, FIELD_ID and every other per-row column
        # are constant within a bin, so first-of-bin keeps them (no
        # strided special case: the reorder above made them constant).
        # isel gives consistent dimensions and chunking (no conflicts).
        keep_idx = np.arange(0, n_new * factor, factor)
        self.ds = self.ds.isel({row_dim: keep_idx})

        # Step 3: replace the averaged columns.  Since isel already
        # reduced all variables to n_new rows, per-column assignment
        # against the same row count is safe.
        # Rechunk to match the existing row chunking from isel.
        row_chunks = self.ds.chunks.get(row_dim, None)
        for col, arr in averaged.items():
            if row_chunks is not None and len(arr.shape) >= 1:
                chunks = list(arr.chunks)
                chunks[0] = row_chunks
                arr = arr.rechunk(tuple(chunks))
            self.ds[col] = (self.ds[col].dims, arr)
            self.changed[col] = True
        # Fewer rows than the input: record it so update_ms cannot write the
        # averaged dataset back into the full-length table in place.
        self.shape_reduction = (
            f"time-averaging at factor {factor} reduced {nrow} rows to {n_new}"
        )

    def frequency_average(self, factor):
        """
        Average every <factor> consecutive frequency channels into one.

        Flags follow CASA ``mstransform`` (skarabina#16,
        :func:`_flag_aware_average`): DATA, WEIGHT_SPECTRUM and
        SIGMA_SPECTRUM are taken over a group's unflagged channels (mean /
        sum / inverse-variance) and the output channel is unflagged; only a
        channel whose every input is flagged is flagged, and it keeps the
        average of all of them.
        Trailing channels (fewer than <factor>) are combined into a
        single narrower channel rather than discarded.
        """
        if factor < 2:
            return

        nchan = self.ds.FLAG.shape[1]
        if factor > nchan:
            print(
                f"Frequency-averaging: factor {factor} is larger than the"
                f" {nchan} channels in the MS — skipping"
            )
            return
        n_full = nchan // factor
        n_rem = nchan % factor
        n_new = n_full + (1 if n_rem > 0 else 0)
        trim = n_full * factor

        if n_full == 0:
            # Factor larger than the channel count: nothing to average
            # (e.g. a single-channel MS).  Leave the data untouched.
            print(
                "Frequency-averaging: factor %d >= %d channels, nothing to do"
                % (factor, nchan)
            )
            return

        msg = "Frequency-averaging: factor %d → %d channels" % (factor, n_new)
        if n_rem > 0:
            msg += " (last channel from %d trailing)" % n_rem
        print(msg)

        chan_dim = self.ds.DATA.dims[1]

        # --- Compute averaged arrays ---
        # Block sums use _block_reduce (dask.array.coarsen) over the channel
        # axis.  Unlike a manual reshape it tolerates channel-chunk sizes that
        # are not divisible by `factor` without fragmenting the chunk grid,
        # giving a much smaller task graph for large MSes.  The trailing
        # channels (n_rem) are summed separately and appended as one channel.
        def _chan_sum(x):
            s = _block_reduce(np.sum, x[:, :trim, :], factor, 1)
            if n_rem > 0:
                s_rem = da.sum(x[:, trim:, :], axis=1, keepdims=True)
                s = da.concatenate([s, s_rem], axis=1)
            return s

        def _vars(name):
            return self.ds[name].data if name in self.ds.data_vars else None

        # mstransform's semantics (skarabina#16, _flag_aware_average): an
        # output channel is the mean of its unflagged inputs and unflagged; it
        # is flagged only when every input channel is, and then keeps the mean
        # of all of them.  FLAG_ROW is per row and unchanged by this.
        # Samples per output channel: `factor`, but n_rem in the tail.
        counts = np.full(n_new, factor, dtype=np.float32)
        if n_rem > 0:
            counts[-1] = n_rem
        averaged = _flag_aware_average(
            _chan_sum,
            self.ds["FLAG"].data,
            counts[None, :, None],
            data=_vars("DATA"),
            weight=_vars("WEIGHT_SPECTRUM"),
            sigma=_vars("SIGMA_SPECTRUM"),
        )

        # --- Apply to dataset ---
        keep_idx = np.arange(0, trim, factor)
        if n_rem > 0:
            keep_idx = np.append(keep_idx, trim)  # one extra for tail
        self.ds = self.ds.isel({chan_dim: keep_idx})

        chan_chunks = self.ds.chunks.get(chan_dim, None)
        for col, arr in averaged.items():
            if chan_chunks is not None:
                new_chunks = list(arr.chunks)
                new_chunks[1] = chan_chunks
                arr = arr.rechunk(tuple(new_chunks))
            self.ds[col] = (self.ds[col].dims, arr)
            self.changed[col] = True

        # Update the SPECTRAL_WINDOW CHAN_FREQ to match
        if self.chan_freq_hz is not None:
            freq_reshaped = self.chan_freq_hz[:trim].reshape(n_full, factor)
            avg_freq = np.mean(freq_reshaped, axis=1)
            if n_rem > 0:
                avg_rem = np.mean(self.chan_freq_hz[trim:])
                avg_freq = np.append(avg_freq, avg_rem)
            self.chan_freq_hz = avg_freq

        # ...and the per-channel width columns (CHAN_WIDTH, EFFECTIVE_BW,
        # RESOLUTION), which add up within a group the same way the frequency
        # span does.  Missing one leaves the subtable describing the input
        # channel count, which readers reject.
        for col, values in list((self.chan_axis_hz or {}).items()):
            if values is None:
                continue
            width_reshaped = values[:trim].reshape(n_full, factor)
            avg_width = np.sum(width_reshaped, axis=1)
            if n_rem > 0:
                avg_width = np.append(avg_width, np.sum(values[trim:]))
            self.chan_axis_hz[col] = avg_width
        # Fewer channels than the input: record it so update_ms cannot write
        # the narrowed cells back over the input's full-width ones in place.
        self.shape_reduction = (
            f"frequency-averaging at factor {factor} reduced {nchan}"
            f" channels to {n_new}"
        )

    def save_flag_version(self, versionname, comment="", snapshot=False):
        """Back up the flags of the MS as a CASA-compatible flag version.

        Writes ``<ms>.flagversions/flags.<versionname>`` and updates
        ``FLAG_VERSION_LIST``, in the same layout CASA's ``flagmanager`` uses,
        so the version can be listed and restored by either tool.

        ``snapshot=False`` -- what a leading ``save:`` marker uses -- reads
        the flags from the MS on disk: at the head of a run memory and disk
        agree, and reading the whole MS keeps a version complete under a row
        selection (a version holding only the rows left by ``--scan`` would
        fail the row-count check on restore), which is also what CASA's
        ``flagmanager`` does.

        ``snapshot=True`` -- what a ``save:`` that is not the leading marker
        uses -- backs up the run's *in-memory* flags instead (issue #5):
        flagging is in memory until ``--apply``/``--msout`` writes at the
        end, so a later marker reading from disk would silently back up the
        pre-run state.  The flags are materialised first
        (:meth:`materialise_flags`: the run's pass at that point, sharing its
        read of DATA with every report queued before the marker), then
        written over the on-disk flags at their ``ROWID`` positions -- the
        same scattered-row mapping ``--apply`` writes a row selection back
        at -- while the rows the run does not hold keep their on-disk flags,
        so the version stays whole-MS and the row-count check on restore
        still holds.

        Either way the read+write is streamed block by block
        (``flag_versions.save_version_streaming``), so saving a version of a
        large MS does not materialise the whole (multi-GB) flag cube in RAM.
        """
        if snapshot:
            # Materialise first: the overlay must point at the materialised
            # (spilled) flags, so the version write reads the spill and the
            # run still gets DATA at this point exactly once.
            self.materialise_flags()
            path = flag_versions.save_version_streaming(
                self.name, versionname, comment=comment,
                overlay=self._flag_overlay(),
                versions_dir=self.flagversions_dir,
            )
        else:
            path = flag_versions.save_version_streaming(
                self.name, versionname, comment=comment,
                versions_dir=self.flagversions_dir)
        print(f"flag version '{versionname}' saved to {path}")

    def _flag_overlay(self):
        """The in-memory flags as a version overlay: ``(ROWID, FLAG, FLAG_ROW)``.

        ``ROWID`` is the dataset's coordinate of MS row positions -- what
        ``xds_to_table`` writes a row-selected dataset back through -- so the
        merge places the run's flags exactly where ``--apply`` would write
        them, and the rows outside the selection keep their on-disk flags.
        """
        if "ROWID" in self.ds:
            rows = np.asarray(self.ds.ROWID.data)
        else:
            # A dataset that did not come from an MS read has no ROWID; only
            # an unreduced one can be mapped back positionally.
            t = table(self.name, ack=False, readonly=True)
            try:
                nrow_ms = t.nrows()
            finally:
                t.close()
            if int(self.ds.FLAG.shape[0]) != nrow_ms:
                raise RuntimeError(
                    "cannot snapshot the in-memory flags: the dataset holds"
                    f" {int(self.ds.FLAG.shape[0])} of the MS's {nrow_ms} rows"
                    " and carries no ROWID to map them back by"
                )
            rows = np.arange(nrow_ms)
        return rows, self.ds.FLAG.data, self.ds.FLAG_ROW.data

    def restore_flag_version(self, versionname):
        """Replace the flags in memory with a saved flag version.

        The flags are applied to the dataset, so any later flagging builds on
        the restored state and ``--msout``/``--apply`` write it out.  With
        neither of those the restored flags are discarded, exactly as with any
        other in-memory operation.

        The version's FLAG is read lazily in the dataset's row chunks, so a
        restore costs a chunk per worker, not the whole flag cube.
        """
        flag, flag_row = flag_versions.load_version_lazy(
            self.name, versionname, self.ds.FLAG.data.chunks[0],
            versions_dir=self.flagversions_dir,
        )

        nrow_ms = int(self.ds.FLAG.shape[0])
        if int(flag.shape[0]) != nrow_ms:
            raise RuntimeError(
                f"flag version '{versionname}' has {flag.shape[0]} rows but the"
                f" MS now has {nrow_ms}: the version no longer matches this data"
                " (CASA warns that versions are unique to the MS they came from;"
                " a reduced selection can also cause this)"
            )
        if tuple(flag.shape[1:]) != tuple(self.ds.FLAG.shape[1:]):
            raise RuntimeError(
                f"flag version '{versionname}' has shape {tuple(flag.shape)} but"
                f" the MS flags are {tuple(self.ds.FLAG.shape)}"
            )

        self.ds["FLAG"].data = flag
        self.ds["FLAG_ROW"] = (
            self.ds.FLAG_ROW.dims,
            da.from_array(flag_row, chunks=(self.ds.FLAG.data.chunks[0],)),
        )
        self.changed["FLAG"] = True
        self.changed["FLAG_ROW"] = True
        self._refresh_cached_columns()

        def report(flagged):
            print(
                "flag version '%s' restored: %.2f%% of visibilities and %d rows flagged"
                % (
                    versionname,
                    100.0 * int(flagged) / flag.size if flag.size else 0.0,
                    int(flag_row.sum()),
                )
            )
        # A restore restarts whatever is recorded: the program's base becomes
        # the version, discarding the ops before it (their reports' holders
        # are left unsettled, so their queued reductions still print).  With
        # no program to join, the run's next one starts from the version.
        holder = None
        program = self._program_for_recording()
        if program is not None:
            holder = flag_program.Layer(None, report)
            program.append_reset(versionname, holder)
            self.ds["FLAG"].data = program.flags_array()
            self._refresh_cached_columns()
        else:
            self._program_base = ("version", versionname)
        self._report([flag.sum()], report, layer=holder)

    def list_flag_versions(self):
        """The saved flag versions of this MS as ``[(name, comment), ...]``."""
        return flag_versions.list_versions(self.name,
                                           versions_dir=self.flagversions_dir)

    def optimize(self, keep_fully_flagged_channels=False):
        """
        Run through the flags, and remove all completely flagged rows
        and channels.

        A row is removed if either:
        - FLAG_ROW is True (explicitly marked as bad), or
        - Every individual visibility in FLAG is True (all channels ×
          correlations flagged).

        A channel is removed if all rows and all correlations are flagged
        for that channel (e.g. after flag_spectral_window).

        ``keep_fully_flagged_channels`` keeps those dead channels in the data
        instead.  Flagging already excludes them from imaging, so dropping them
        buys file size and nothing else -- and when a dead channel sits inside
        the band rather than at its edge, dropping it leaves a hole that no
        SPECTRAL_WINDOW column records (see :meth:`_warn_about_band_holes`).
        Keeping them is the safer choice when the output feeds other tools.
        """
        print("Remove all flagged rows and channels...")

        # Rows explicitly flagged via FLAG_ROW
        row_flagged = self.ds["FLAG_ROW"].data  # (nrow,)

        # Rows where every single visibility is individually flagged.
        # FLAG shape: (nrow, nchan, ncorr) → all over chan (axis=1) and corr (axis=2) → (nrow,)
        all_data_flagged = da.all(self.ds["FLAG"].data, axis=(1, 2))

        # Channels where all rows and correlations are flagged.
        # FLAG shape: (nrow, nchan, ncorr) → all over row (axis=0) and corr (axis=2) → (nchan,)
        chan_fully_flagged = da.all(self.ds["FLAG"].data, axis=(0, 2))

        # Combined: a row is removed if EITHER condition is true
        is_flagged = da.logical_or(row_flagged, all_data_flagged)
        unflagged_rows = da.logical_not(is_flagged)
        if keep_fully_flagged_channels:
            # Keep every channel; the flags already exclude the dead ones from
            # any image, and keeping them keeps the band contiguous.
            keep_channels = da.ones_like(chan_fully_flagged, dtype=bool)
        else:
            keep_channels = da.logical_not(chan_fully_flagged)

        # Compute all statistics in one pass
        n_overlap = da.sum(da.logical_and(row_flagged, all_data_flagged))
        (
            n_total,
            n_row_flagged,
            n_all_data_flagged,
            n_combined,
            n_unflagged,
            n_overlap,
            n_chan_total,
            n_chan_flagged,
        ) = dask.compute(
            row_flagged.size,
            da.sum(row_flagged),
            da.sum(all_data_flagged),
            da.sum(is_flagged),
            da.sum(unflagged_rows),
            n_overlap,
            chan_fully_flagged.size,
            da.sum(chan_fully_flagged),
        )

        n_extra = int(n_all_data_flagged) - int(n_overlap)

        print(f"Total rows:           {int(n_total):8d}")
        print(f"  FLAG_ROW flagged:   {int(n_row_flagged):8d}")
        print(f"  All-data-flagged:   {int(n_all_data_flagged):8d}")
        print(f"  Combined to remove: {int(n_combined):8d}")
        print(f"  Remaining:          {int(n_unflagged):8d}")
        print(f"  Extra rows caught by all(FLAG) check: {n_extra}")
        print(f"  Fully-flagged channels: {int(n_chan_flagged)} / {int(n_chan_total)}")

        if int(n_unflagged) == 0:
            raise RuntimeError(
                "No unflagged rows remain after optimize — nothing to write"
            )

        if int(n_chan_flagged) == int(n_chan_total):
            if keep_fully_flagged_channels:
                # Every channel is dead but we are keeping them: the output is
                # fully flagged, which is a legitimate (if useless) MS, so warn
                # rather than refuse.
                print(
                    "WARNING: every channel is fully flagged; the output MS is"
                    " entirely flagged"
                )
            else:
                raise RuntimeError("All channels fully flagged — nothing to write")

        # Find dimension names from DATA (typically "row", "chan")
        row_dim = self.ds.DATA.dims[0]
        chan_dim = self.ds.DATA.dims[1]

        # Build indexers for rows and channels.  Compute both masks in a
        # SINGLE dask pass (the channel mask is only needed when at least
        # one channel is fully flagged).
        drop_channels = int(n_chan_flagged) > 0 and not keep_fully_flagged_channels
        if drop_channels:
            keep_row_mask, keep_chan_mask = dask.compute(
                unflagged_rows, keep_channels
            )
            keep_row_idx = np.nonzero(keep_row_mask)[0]
            keep_chan_idx = np.nonzero(keep_chan_mask)[0]
            isel_indexers = {row_dim: keep_row_idx, chan_dim: keep_chan_idx}
        else:
            keep_row_mask = unflagged_rows.compute()
            keep_row_idx = np.nonzero(keep_row_mask)[0]
            isel_indexers = {row_dim: keep_row_idx}

        self.ds = self.ds.isel(isel_indexers)

        # Remember what left the table's shape, so update_ms can refuse to
        # write this dataset in place (it cannot remove rows or channels).
        removed = []
        if int(n_combined):
            removed.append(f"{int(n_combined)} fully-flagged row(s)")
        if drop_channels:
            removed.append(f"{int(n_chan_flagged)} fully-flagged channel(s)")
        if removed:
            self.shape_reduction = "optimize removed " + " and ".join(removed)

        # Removing channels must also drop them from the SPECTRAL_WINDOW
        # bookkeeping, otherwise the subtable written by write_new_ms() would
        # describe channels the data no longer has.
        if drop_channels:
            if self.chan_freq_hz is not None:
                self.chan_freq_hz = self.chan_freq_hz[keep_chan_idx]
            for col, values in list((self.chan_axis_hz or {}).items()):
                if values is not None:
                    self.chan_axis_hz[col] = values[keep_chan_idx]
            self._warn_about_band_holes(keep_chan_idx, n_chan_total)
        self._refresh_cached_columns()

        # Mark all changed variables
        for var_name in self.ds.data_vars:
            if row_dim in self.ds[var_name].dims:
                self.changed[var_name] = True

        print(
            f"Optimize complete."
            f" Rows: {int(n_unflagged)}, Channels: {int(n_chan_total) - int(n_chan_flagged)}"
        )

    def _warn_about_band_holes(self, keep_chan_idx, n_chan_total):
        """Warn when dropping channels leaves a hole inside the band.

        Removing a fully-flagged channel from the *edge* of the band just
        shortens it.  Removing one from the *middle* leaves a gap that no
        SPECTRAL_WINDOW column records: ``CHAN_WIDTH`` still describes each kept
        channel and ``TOTAL_BANDWIDTH`` still sums what is left, so a consumer
        that assumes contiguous channels will silently read the band as wider
        per channel than it is.  Say so, with the size of the hole.
        """
        freqs = self.chan_freq_hz
        if freqs is None or len(keep_chan_idx) < 2:
            return
        widths = (self.chan_axis_hz or {}).get("CHAN_WIDTH")
        if widths is None:
            widths = (self.chan_axis_hz or {}).get("RESOLUTION")
        if widths is None or len(widths) != len(freqs):
            return

        gaps = np.diff(freqs) > 0.5 * (widths[1:] + widths[:-1])
        n_gaps = int(np.count_nonzero(gaps))
        if n_gaps == 0:
            return
        hole_hz = float(np.sum(np.diff(freqs)[gaps] - widths[1:][gaps]))
        n_dropped_interior = int(
            np.count_nonzero(
                (keep_chan_idx > keep_chan_idx.min())
                & (keep_chan_idx < keep_chan_idx.max())
            )
        )
        print(
            f"WARNING: dropping {int(n_chan_total) - len(keep_chan_idx)} fully"
            f" flagged channel(s) split the band into {n_gaps + 1} pieces,"
            f" leaving {hole_hz / 1e6:.3f} MHz unused inside the band."
        )
        print(
            "         The hole is not recorded in SPECTRAL_WINDOW (CHAN_WIDTH"
            " and TOTAL_BANDWIDTH still describe the kept channels), so tools"
            " that assume contiguous channels will misread the band."
        )
        if n_dropped_interior:
            print(
                "         Use --keep-fully-flagged-channels to retain them and"
                " keep the band contiguous."
            )

    def _resolve_field_id(self, field):
        """Resolve a field name or numeric id to a FIELD_ID integer.

        A purely numeric spec is treated as a FIELD_ID; anything else is
        matched against the NAME column of the FIELD subtable.
        """
        field_names = {}
        for s in self.sub_table_names:
            if s.endswith("/FIELD"):
                try:
                    ft = table(s, ack=False)
                    names = ft.getcol("NAME")
                    ft.close()
                    for i, name in enumerate(names):
                        field_names[i] = name.strip()
                except Exception:
                    pass

        try:
            return int(field)
        except (ValueError, TypeError):
            pass

        spec = str(field).strip()
        for i, name in field_names.items():
            if name == spec:
                return i
        available = ", ".join(
            f"{i}: {n!r}" for i, n in sorted(field_names.items())
        )
        raise RuntimeError(
            f"Field {field!r} not found. Available fields: {available}"
        )

    def _select_field(self, ds, field):
        """Return ``ds`` reduced to the rows of a single field.

        ``field`` may be a numeric FIELD_ID or a field NAME.  Only the
        row dimension is filtered; every column (DATA, FLAG, UVW, ...)
        is carried over unchanged.
        """
        field_id = self._resolve_field_id(field)

        # Multi-field MS: FIELD_ID is a per-row data variable.
        if "FIELD_ID" in ds.data_vars:
            mask = ds.FIELD_ID.data == field_id
            indices = da.nonzero(mask)[0].compute()
            if indices.size == 0:
                raise RuntimeError(
                    f"--split: no rows with FIELD_ID={field_id} ({field!r})"
                )
            row_dim = ds.DATA.dims[0]
            print(
                f"--split: selected field {field!r} (FIELD_ID={field_id}),"
                f" {indices.size} rows"
            )
            return ds.isel({row_dim: indices})

        # Single-field MS: FIELD_ID is stored as a dataset attribute.
        attr_id = int(ds.attrs.get("FIELD_ID", 0))
        if attr_id != field_id:
            raise RuntimeError(
                f"--split: MS only contains FIELD_ID={attr_id},"
                f" cannot select {field_id} ({field!r})"
            )
        print(f"--split: single-field MS (FIELD_ID={field_id}), no rows removed")
        return ds

    @staticmethod
    def _renumber_split_field(ds):
        """FIELD_ID -> 0 for the rows of a --split: the output MS has one field.

        CASA's split/mstransform re-index the selected field to 0 and keep only
        its FIELD (and SOURCE) row; tools that select "field 0" by default
        (wsclean, tricolour's field-names: 0, DDFacet) otherwise see no data.
        """
        if "FIELD_ID" in ds.data_vars:
            return ds.assign(FIELD_ID=(ds.FIELD_ID.dims, da.zeros_like(ds.FIELD_ID.data)))
        ds = ds.copy()
        ds.attrs["FIELD_ID"] = 0
        return ds

    @staticmethod
    def _reduce_split_subtables(name, field_id):
        """Keep only the split field's FIELD row and its SOURCE row(s), both as id 0.

        The subtables were copied verbatim from the input MS; after this they
        match the renumbered main table, as CASA's split leaves them.
        """
        field_path = os.path.join(name, "FIELD")
        ft = table(field_path, readonly=False, ack=False)
        try:
            nfield = ft.nrows()
            if not 0 <= field_id < nfield:
                raise RuntimeError(
                    f"--split: FIELD_ID={field_id} is not a row of {field_path} ({nfield} rows)"
                )
            source_id = int(ft.getcell("SOURCE_ID", field_id))
            ft.removerows([i for i in range(nfield) if i != field_id])
            if source_id >= 0:
                ft.putcell("SOURCE_ID", 0, 0)
        finally:
            ft.close()

        source_path = os.path.join(name, "SOURCE")
        if source_id < 0 or not os.path.exists(source_path):
            return
        st = table(source_path, readonly=False, ack=False)
        try:
            if st.nrows() == 0:
                return
            ids = np.asarray(st.getcol("SOURCE_ID"))
            st.removerows(np.nonzero(ids != source_id)[0].tolist())
            if st.nrows():
                # One row per SPECTRAL_WINDOW_ID/TIME for this source: all become source 0.
                st.putcol("SOURCE_ID", np.zeros(st.nrows(), dtype=ids.dtype))
        finally:
            st.close()

    def write_new_ms(self, name, clobber, split=None, changed_only=False):
        """
        Write a new MS, and make sure it doesn't already exist.

        If ``split`` is given (a field name or FIELD_ID), only that
        field's rows are written to the output MS.

        ``changed_only`` avoids re-reading and rewriting the columns that did
        not change (see :meth:`_write_changed_only`).  It is only valid when the
        output has the same row and channel shape as the input; ``--split`` and
        any row/channel reduction change that shape, so they fall back to a full
        write with a warning.
        """
        ds_to_write = self.ds
        split_field_id = None
        if split is not None:
            ds_to_write = self._select_field(ds_to_write, split)
            split_field_id = self._resolve_field_id(split)
            ds_to_write = self._renumber_split_field(ds_to_write)

        if changed_only:
            reason = self._changed_only_blocker(split)
            if reason is not None:
                logger.warning(
                    "--write-changed-only: %s; writing every column instead",
                    reason,
                )
                print(f"--write-changed-only not applicable: {reason}")
                changed_only = False
            else:
                self._write_changed_only(ds_to_write, name, clobber)
                return

        all_tables = list(ds_to_write.keys())
        print(f"Writing {all_tables} to {name}")
        # The program (if any) runs before the write's graph is built: the
        # children read the visibility column while this process still can.
        self._flush_program()

        if os.path.exists(name):
            if not clobber:
                raise RuntimeError(
                    f"Measurement set {name} already exists. Use --clobber to overwrite"
                )
            logger.warning(f"Overwriting {name}")
            shutil.rmtree(name)

        writes = xds_to_table(ds_to_write, name, "ALL")

        # The reports queued by the run -- the verbs' counts, the summary --
        # are computed in the same pass as the write: FLAG is still the lazy
        # graph over DATA (nan, clip, rflag ...), and the write reads DATA for
        # its own column, so dask shares one read between them.
        pending, report = self._take_pending()
        with ProgressBar():
            _, *values = dask.compute(writes, *pending)
        report(values)

        # Copy subtables (SPECTRAL_WINDOW, ANTENNA, FIELD, etc.) from
        # the input MS.  xds_to_table only writes the main table.
        # Suppress casacore C++ stderr noise (SORT_COLUMNS etc.) unless
        # --debug is set.
        with _maybe_quiet_stderr():
            for sub in self.sub_table_names:
                sub_name = os.path.basename(sub)
                dest = os.path.join(name, sub_name)
                if os.path.exists(dest):
                    shutil.rmtree(dest)
                t = table(sub, ack=False)
                t.copy(dest, deep=True)
                t.close()
                logger.debug("  copied subtable %s", sub_name)

            # The main table that dask-ms created may not carry every keyword
            # of the input -- notably SOURCE, which links the MS to its SOURCE
            # subtable.  Without that link the copied subtable is invisible
            # (getsubtables() omits it) and CASA's Calibrater dies with
            # "NullTable::lock - Table object is empty".  Copy what is missing,
            # repointing subtable links at the newly written MS.
            self._copy_missing_keywords(name)

            if split_field_id is not None:
                self._reduce_split_subtables(name, split_field_id)

        # If channels were reduced (frequency_average or optimize), update
        # the SPECTRAL_WINDOW columns in the output MS.  The subtable was
        # copied verbatim from the input, so it still describes the input
        # channel setup until this rewrite happens.
        if self.chan_freq_hz is not None:
            nchan_in_ds = self.ds.FLAG.shape[1]
            if len(self.chan_freq_hz) != nchan_in_ds:
                raise RuntimeError(
                    "SPECTRAL_WINDOW bookkeeping error:"
                    f" {len(self.chan_freq_hz)} channel frequencies for"
                    f" {nchan_in_ds} data channels in {name}"
                )
            if self.spw_chan_count != nchan_in_ds:
                self._rewrite_spw_channels(name, nchan_in_ds)

    def _changed_only_blocker(self, split):
        """Why ``--write-changed-only`` cannot be used, or None if it can.

        The mode copies the input MS and overwrites only the changed columns in
        place, so it requires the output to have the input's row and channel
        shape: a different shape means every column's data layout changes.
        """
        if split is not None:
            return "--split selects rows, so every column must be rewritten"
        src = table(self.name, ack=False, readonly=True)
        try:
            src_rows = src.nrows()
            src_chan = src.getcell("FLAG", 0).shape[0]
        except Exception:
            src_rows = src.nrows()
            src_chan = None
        finally:
            src.close()
        ds_rows = int(self.ds.FLAG.shape[0])
        ds_chan = int(self.ds.FLAG.shape[1])
        if ds_rows != src_rows:
            return (
                f"the output has {ds_rows} rows against the input's {src_rows}"
                " (row selection or removal), so every column must be rewritten"
            )
        if src_chan is not None and ds_chan != src_chan:
            return (
                f"the output has {ds_chan} channels against the input's"
                f" {src_chan} (frequency averaging or channel removal), so every"
                " column must be rewritten"
            )
        return None

    def _column_file_groups(self, dminfo):
        """Group the table's ``table.fN`` blocks, and name the column each holds.

        Returns ``{base_name: (members, column_or_None)}`` where ``members`` are
        the block files belonging to one storage manager (``table.f1``,
        ``table.f1_TSM0``, ...).  The column is identified from the storage
        manager name recorded inside the block, which is how a bare column file
        can be attributed without parsing the binary ``table.dat``.

        ``None`` means the group could not be attributed.  Callers must treat an
        unattributed group as changed: sharing blocks with a column we cannot
        name would risk rewriting the input MS.
        """
        name2cols = {}
        for spec in dminfo.values():
            for col in spec.get("COLUMNS") or []:
                name2cols.setdefault(spec.get("NAME"), []).append(col)
        names = sorted((n for n in name2cols if n), key=len, reverse=True)

        groups = {}
        for entry in os.listdir(self.name):
            if not entry.startswith("table.f"):
                continue
            groups.setdefault(entry.split("_")[0], []).append(entry)

        result = {}
        for base, members in groups.items():
            blob = b""
            for member in members:
                try:
                    with open(os.path.join(self.name, member), "rb") as fh:
                        blob += fh.read(4096)
                except OSError:
                    pass
            column = None
            for name in names:
                if name.encode() in blob:
                    cols = name2cols[name]
                    column = cols[0] if len(cols) == 1 else None
                    break
            result[base] = (sorted(members), column)
        return result

    def _write_changed_only(self, ds_to_write, name, clobber):
        """Write only the columns that changed, reusing the input's blocks.

        A flagging run changes the flags and nothing else, so rewriting the
        whole measurement set is almost all waste: measured on the 92 GB MT0 MS,
        a full write puts 103 GB through casacore where a flagging run changes
        6.1 GB.  This copies the input MS's structure and shares the unchanged
        columns' data blocks with it, then writes only the changed columns.

        The saving is on writes only.  Reading the input goes through dask-ms,
        which attaches the whole measurement set's read graph to the table it
        opens for the write, so this path still reads every column; use
        ``update_ms`` (--apply) when the read dominates.

        Sharing is by hard link, so unchanged columns cost no data transfer at
        all.  That requires the output to be on the same filesystem as the
        input; where the link fails the block is copied instead, which is no
        worse than the full write.

        Shared blocks are then made read-only.  They are still perfectly
        readable -- both MSes open normally -- but an attempt to rewrite an
        unchanged column in the output is refused by the filesystem instead of
        silently altering the input MS.  Change the changed columns as often as
        you like; the changed columns always get fresh blocks.  ``--apply``
        remains the better option when the input itself may be modified.

        The fresh blocks belong to the output alone, so they are left writable
        even when the input's own block carries a read-only mode -- which is
        what an earlier sharing run leaves behind, a hard link being one inode.
        Without that the second run over the same input would die on the first
        column it had to write (issue #3).
        """
        if os.path.exists(name):
            if not clobber:
                raise RuntimeError(
                    f"Measurement set {name} already exists. Use --clobber to overwrite"
                )
            logger.warning(f"Overwriting {name}")
            shutil.rmtree(name)

        columns = {c for c, changed in self.changed.items() if changed}
        src = table(self.name, ack=False, readonly=True)
        dminfo = src.getdminfo()
        src.close()
        groups = self._column_file_groups(dminfo)

        shared, rewritten = [], []
        for base, (members, column) in sorted(groups.items()):
            if column is not None and column not in columns:
                shared.append((base, members))
            else:
                rewritten.append((base, members, column))

        n_shared = sum(len(m) for _, m in shared)
        print(
            f"Writing {name} (changed only): sharing {len(shared)} unchanged"
            f" column group(s), rewriting {len(columns)}:"
            f" {', '.join(sorted(columns)) or 'none'}"
        )
        for base, _, column in rewritten:
            if column in columns:
                logger.debug("  %s holds %s (changed)", base, column)

        with _maybe_quiet_stderr():
            os.makedirs(name, exist_ok=True)
            linked = copied = 0
            protected = []
            for base, members in shared:
                for member in members:
                    source = os.path.join(self.name, member)
                    target = os.path.join(name, member)
                    try:
                        os.link(source, target)
                        linked += 1
                        protected.append(target)
                    except OSError:
                        shutil.copy2(source, target)
                        # A copy is not shared, so nothing protects it: leave it
                        # writable, whatever mode the input's block carries.
                        _ensure_writable(target)
                        copied += 1
            for base, members, _ in rewritten:
                for member in members:
                    source = os.path.join(self.name, member)
                    if os.path.exists(source):
                        target = os.path.join(name, member)
                        shutil.copy2(source, target)
                        # copy2 keeps the mode, and this block is about to be
                        # written: an input left read-only by an earlier run
                        # must not make the output unwritable (issue #3).
                        _ensure_writable(target)
                        copied += 1

            # Everything that is not a column block: table.dat, table.info,
            # table.lock targets, the subtables and the main-table keywords.
            for entry in os.listdir(self.name):
                if entry.startswith("table.f"):
                    continue
                source = os.path.join(self.name, entry)
                target = os.path.join(name, entry)
                if os.path.isdir(source):
                    shutil.copytree(source, target, symlinks=True)
                elif not os.path.exists(target):
                    shutil.copy2(source, target)

            self._copy_missing_keywords(name)
            if self.chan_freq_hz is not None:
                nchan_in_ds = self.ds.FLAG.shape[1]
                if self.spw_chan_count != nchan_in_ds:
                    self._rewrite_spw_channels(name, nchan_in_ds)

            if columns:
                print(f"Updating table: {', '.join(sorted(columns))} in {name}")
                # Every changed column in one write, and in the same compute as
                # the run's queued reports: FLAG is still the lazy graph over
                # what the verbs read (DATA, for nan and clip), so this is the
                # run's one pass.  A write per column was a pass per column.
                self._write_columns(ds_to_write, name, sorted(columns))

            # Make the shared blocks read-only, so that rewriting an unchanged
            # column in the output fails loudly rather than altering the input.
            for target in protected:
                try:
                    os.chmod(target, os.stat(target).st_mode & ~0o222)
                except OSError:
                    pass

        print(
            f"  {linked} block(s) shared with the input ({n_shared} column"
            f" group(s), left read-only), {copied} copied or written"
        )

    def _write_columns(self, ds, name, columns):
        """Write ``columns`` of ``ds`` to ``name``, with the queued reports.

        One ``dask.compute`` for the write and every report the run has
        queued, so what they share -- the reads of DATA and FLAG behind the
        lazy flags -- is read once.
        """
        self._flush_program()
        writes = xds_to_table(ds, name, columns)
        pending, report = self._take_pending()
        with ProgressBar():
            _, *values = dask.compute(writes, *pending)
        report(values)

    def _copy_missing_keywords(self, name):
        """Copy main-table keywords the written MS is missing.

        A measurement set's sub-tables are reached through keywords on the main
        table (``SOURCE``, ``FIELD``, ... each holding ``Table: <path>``).  The
        table dask-ms writes carries most of them but not, for instance,
        ``SOURCE`` -- so a SOURCE sub-table copied alongside is orphaned and
        CASA cannot open the MS for calibration.  Sub-table links are rewritten
        to point inside the newly written MS; other keywords are copied
        verbatim.
        """
        src = table(self.name, ack=False)
        try:
            src_keywords = set(src.getkeywords())
            # Both handles closed before anything else: an inline
            # `table(name).getkeywords()` here leaked the whole handle -- the
            # table directory fd, its lock and every data file's -- on every
            # write, and a test suite of CLI runs died at its fd limit
            # (EMFILE) around the two-thirds mark.
            dest_read = table(name, ack=False)
            try:
                missing = src_keywords - set(dest_read.getkeywords())
            finally:
                dest_read.close()
            if not missing:
                return
            dest = table(name, readonly=False)
            try:
                # Keywords need an explicit user lock, unlike putcol().
                dest.lock()
                for key in sorted(missing):
                    value = src.getkeyword(key)
                    if isinstance(value, str) and value.startswith("Table:"):
                        sub = value.split(":", 1)[1].strip()
                        value = "Table: " + os.path.join(
                            os.path.abspath(name), os.path.basename(sub)
                        )
                    dest.putkeyword(key, value)
                    logger.debug("  copied keyword %s", key)
            finally:
                dest.unlock()
                dest.close()
            print(f"Copied {len(missing)} missing keyword(s) to {name}: {sorted(missing)}")
        finally:
            src.close()

    def _rewrite_spw_channels(self, name, nchan):
        """Rewrite the per-channel SPECTRAL_WINDOW columns of a written MS.

        Channel frequencies and every per-channel width column are taken from
        the live bookkeeping, so the subtable matches the main table after
        frequency averaging or channel removal.
        """
        if self.nspw > 1:
            raise RuntimeError(
                f"Cannot rewrite SPECTRAL_WINDOW for {self.name}: it has"
                f" {self.nspw} spectral windows, but only single-SPW"
                " measurement sets are supported"
            )

        updates = spw_column_updates(nchan, self.chan_freq_hz, self.chan_axis_hz)

        with _maybe_quiet_stderr():
            for sub in self.sub_table_names:
                if "SPECTRAL_WINDOW" not in sub:
                    continue
                dest = os.path.join(name, os.path.basename(sub))
                sw = table(dest, ack=False, readonly=False)
                try:
                    columns = set(sw.colnames())
                    for col, value in updates.items():
                        if col in columns:
                            sw.putcol(col, value)
                        else:
                            logger.warning(
                                "SPECTRAL_WINDOW has no %s column; skipping", col
                            )
                    # Safety net: every per-channel column must now have the
                    # new channel count.  A stale one (the CHAN_WIDTH bug that
                    # made dask-ms report "conflicting sizes for dimension
                    # 'chan'") is an error, not something to leave on disk.
                    stale = []
                    for col in sw.colnames():
                        if col in updates:
                            continue
                        try:
                            arr = np.asarray(sw.getcol(col))
                        except Exception:
                            continue
                        if arr.ndim >= 2 and arr.shape[-1] == self.spw_chan_count:
                            stale.append(col)
                    if stale:
                        raise RuntimeError(
                            "SPECTRAL_WINDOW still describes"
                            f" {self.spw_chan_count} channels in {stale} after"
                            f" rewriting to {nchan} channels; refusing to leave"
                            f" an inconsistent subtable in {dest}"
                        )
                finally:
                    sw.close()
                print(
                    f"SPECTRAL_WINDOW: rewrote {sorted(set(updates) & columns)}"
                    f" for {nchan} channels in {name}"
                )
                break

    def update_ms(self, name, clobber):
        """
        Update MS in place
        """
        if not clobber:
            raise RuntimeError(
                f"Measurement set {name} can't be changed. Use --clobber to overwrite"
            )
        if self.shape_reduction:
            raise RuntimeError(
                "--apply cannot write the reduced dataset:"
                f" {self.shape_reduction}. An in-place update overwrites"
                " columns at their existing rows and channel widths, so it"
                " cannot remove rows or channels: the removed rows would"
                " remain, and cells written at a reduced channel count would"
                " leave SPECTRAL_WINDOW describing channels the data no"
                " longer has. Use --msout PATH to write a new MS instead."
            )
        logger.warning(f"Updating {name}")

        columns = [c for c, changed in self.changed.items() if changed]
        if columns:
            print(f"Updating table: {', '.join(columns)} in {name}")
            # One compute for every changed column and the run's queued
            # reports -- the run's one pass (see _write_columns).  Each chunk's
            # write depends on that chunk's read, so the table is read before it
            # is overwritten, row chunk by row chunk.
            self._write_columns(self.ds, f"{name}", columns)
        for column in columns:
            self.changed[column] = False
