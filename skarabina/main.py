# Copyright (c) 2025-2026 Tim Molteno (tim@elec.ac.nz)
import datetime
import logging
import os
from importlib.metadata import version as get_version
from types import SimpleNamespace

import click
from angle_parser import parse_angle

from skarabina import barber, caltable, dask_ms, flag_ops, memory

logger = logging.getLogger(__name__)

#: The verbs whose flags depend on ``--fit-rows``' fit blocks (rflag/tfcrop
#: and the neural flaggers built on tfcrop).  Only these make the row chunk a
#: whole number of fit blocks -- with no auto-flagger in the list no flag
#: depends on the block boundaries, so the chunk stays at the planned size
#: (skarabina#21).
AUTOFLAG_VERBS = ("tfcrop", "rflag", "tf-nn", "nn-flagger")


def _run_caltable(opts, ops):
    """A --flag run against a calibration table (skarabina.caltable).

    The same dispatcher, none of the measurement set's options: every
    MS-only option is rejected here, before anything runs, so a mis-aimed
    command fails on the option rather than partway through a run.
    """
    ms_only = []
    if opts.scan is not None:
        ms_only.append("--scan")
    # --field is multiple=True, so absent is () rather than None: test
    # truthiness, or every caltable run would be rejected here (skarabina#19).
    if opts.field:
        ms_only.append("--field")
    if opts.data_from.upper() != "DATA":
        ms_only.append("--data-from")
    for flag_name, opt in (("--frequency-average-factor",
                            opts.frequency_average_factor),
                           ("--time-average-factor",
                            opts.time_average_factor)):
        if opt is not None and opt > 1:
            ms_only.append(flag_name)
    if opts.optimize:
        ms_only.append("--optimize")
    if opts.clearcal:
        ms_only.append("--clearcal")
    if opts.addmodel:
        ms_only.append("--addmodel")
    if opts.intent:
        ms_only.append("--intent")
    if opts.barber:
        ms_only.append("--barber")
    if opts.msout:
        ms_only.append("--msout")
    if ms_only:
        raise RuntimeError(
            f"{opts.ms}: a calibration table is flagged in place (--apply);"
            f" not supported: {', '.join(ms_only)}"
        )
    ct = caltable.CalTable(opts.ms)
    ct.set_data_column(opts.data_column)
    if not ops:
        print("No flagging operations requested (--flag was not given)")
    flag_ops.run(ct, ops, flush=False)
    if opts.summary:
        ct.summary()
    if opts.apply:
        ct.update_ms(opts.ms, opts.clobber)
    elif ops:
        print("Nothing written: pass --apply to update the table's FLAG"
              " column")
    ct.flush_reports()


def _run_clearcal(opts):
    """CASA's ``clearcal`` on the input MS, in place (``--clearcal``).

    (Re)initialises the calibration scratch columns the way
    ``casatasks.clearcal(vis, field=..., intent=..., addmodel=...)`` does:
    ``CORRECTED_DATA`` is reset to ``DATA`` and ``MODEL_DATA`` (if present)
    to unity in total intensity (zero in the cross-hands).  When the columns
    are missing they are created from ``DATA``'s descriptor and initialised
    over the whole dataset -- ``MODEL_DATA`` only with ``--addmodel`` -- and
    ``--field``/``--intent`` are ignored, exactly as CASA ignores its
    selection there.  With the columns already present, ``--field`` (field
    names or numeric FIELD_IDs) and ``--intent`` (comma-separated
    case-insensitive ``*``/``?`` patterns matched against ``STATE.OBS_MODE``,
    CASA's ``intent=``) restrict the reset to the selected rows.

    This writes the input MS directly, so it needs ``--clobber`` (like
    ``--apply``).  It runs first, before any ``--flag`` processing: a run
    that also flags reads DATA twice -- the clearcal pass here plus the
    run's own single pass -- the documented exception to the single-pass
    rule (see AGENTS.md).  The implementation is
    ``casacure.tables.clearcal``, a streaming row-chunked pass whose peak
    memory tracks one chunk of the visibility cube.
    """
    import casacure.tables

    if not hasattr(casacure.tables, "clearcal"):
        raise RuntimeError(
            "--clearcal needs casacure>=3.8.46 (pip install -U casacure): the"
            " installed casacure has no clearcal"
        )
    if not opts.clobber:
        raise RuntimeError(
            f"{opts.ms}: --clearcal changes the input MS in place. Use"
            " --clobber to allow it"
        )
    field = dask_ms.field_spec_text(opts.field) if opts.field else ""
    intent = (opts.intent or "").strip()
    if field or intent:
        print(f"clearcal: selection field={field!r} intent={intent!r}")
    rep = casacure.tables.clearcal(
        opts.ms, addmodel=opts.addmodel, field=field, intent=intent
    )
    for name in rep["added"]:
        print(f"clearcal: created {name}")
    if rep["selection_ignored"]:
        print("clearcal: creating the scratch columns -- selection ignored"
              " (CASA clearcal)")
    if rep["cleared_model_keywords"]:
        print("clearcal: cleared the on-the-fly model keywords:"
              f" {', '.join(rep['cleared_model_keywords'])}")
    print(f"clearcal: initialised {rep['initialized_rows']} rows")


def _write_mode(opts):
    """What the run writes, for the memory plan: None, "write" or "write-flags"."""
    averaging = any(
        f is not None and f > 1
        for f in (opts.frequency_average_factor, opts.time_average_factor)
    )
    if opts.msout:
        # --write-changed-only falls back to a full write when averaging
        # changes the shape of the data.
        return "write-flags" if opts.write_changed_only and not averaging else "write"
    if opts.apply:
        return "write-flags"
    return None


def _row_chunk(opts, ops):
    """The row chunk for this run, from the memory plan (printed).

    ``--row-chunk`` when given; otherwise the largest chunk that keeps every
    step of ``ops`` within --memory-limit-GB (default: the RAM available).
    See :mod:`skarabina.memory`.
    """
    workers = memory.effective_workers(opts.workers)
    limit = opts.memory_limit_gb * 2**30 if opts.memory_limit_gb > 0 \
        else memory.available_memory()
    if limit is None:
        row_chunk = opts.row_chunk or dask_ms.ROW_CHUNK_ROWS
        print(f"Row chunk: {row_chunk} rows (free memory unknown)")
        return row_chunk
    nrow, nchan, ncorr = dask_ms.ms_shape(opts.ms)
    out = nrow * nchan * ncorr
    for factor in (opts.time_average_factor, opts.frequency_average_factor):
        if factor is not None and factor > 1:
            out //= factor
    result = memory.plan(
        [op.verb for op in ops], limit, workers, nrow, nchan, ncorr,
        write=_write_mode(opts), out_visibilities=out, row_chunk=opts.row_chunk or None,
        # The write shares the flagging pass unless --optimize/--barber split it.
        concurrent_write=not (opts.optimize or opts.barber),
        streamed_writes=memory.writes_stream(),
        # Fit blocks only constrain the chunking when an auto-flagger is in
        # the list (skarabina#21): without one no flag depends on the block
        # boundaries, so the chunk stays at the planned size.
        fit_rows=opts.fit_rows if any(op.verb in AUTOFLAG_VERBS for op in ops) else 0,
    )
    source = "--memory-limit-GB" if opts.memory_limit_gb > 0 else "available RAM"
    print(result.lines[0].replace("limit", f"limit ({source})", 1))
    for line in result.lines[1:]:
        print(line)
    if any(op.verb in ("tfcrop", "rflag", "tf-nn", "nn-flagger") for op in ops) \
            and workers > 1 and dask_ms.flag_program.pool_enabled_by_env():
        # The flag program's result buffer (skarabina.flag_program): one bit
        # per visibility, held once for the run, not per worker.
        shared = nrow * nchan * ncorr / 8
        unit, shown = ("GB", shared / 2**30) if shared >= 2**30 \
            else ("MiB", shared / 2**20)
        print(f"  autofit flags    {shown:7.1f} {unit}  in shared memory"
              " (one bit per visibility)")
    # The plan rounds the chunk to whole fit blocks when the list has an
    # auto-flagger (skarabina#21); its estimates are already at the rounded
    # chunk, and an over-budget raise is warned about there.
    if result.aligned_from is not None:
        print(f"Row chunk: {result.row_chunk} rows (a whole number of {opts.fit_rows}"
              "-row fit blocks, --fit-rows)")
    for warning in result.warnings:
        logger.warning(warning)
    return result.row_chunk


def _configure_io_threads(opts, workers):
    """Size dask-ms's per-table I/O pool for this run (dask-ms#2).

    Every ``getcol`` and ``putcol`` of a table runs on that pool, so the
    default of one thread serialises a whole run's reads and writes however
    many dask threads its graph has.  ``--io-threads`` wins over an explicit
    ``DASKMS_IO_THREADS``, which wins over the auto default of
    ``min(workers, 4)`` -- 4 measured 2x end to end on a 534 GB
    flag-and-average with bit-identical output, while 8 was slower than 4 and
    cost 46 GiB, because memory scales with the row chunks in flight.  Called
    before anything opens a table: the executor reads the variable when it is
    first constructed.
    """
    if opts.io_threads > 0:
        os.environ["DASKMS_IO_THREADS"] = str(opts.io_threads)
    else:
        os.environ.setdefault("DASKMS_IO_THREADS", str(min(workers, 4)))


@click.command("skarabina")
@click.option("--ms", required=True, help="Input measurement set")
@click.option(
    "--scan",
    default=None,
    help="Keep only these scans: comma-separated numbers and lo~hi ranges"
    " (e.g. '1,12,14' or '0~5'). Default is all scans.",
)
@click.option("--msout", default=None, help="Output measurement set")
@click.option(
    "--flag-versions-dir",
    default=None,
    help="Directory for <ms>.flagversions (default: beside each MS). Set it"
    " when the MS's own directory is read-only -- an archive master: the"
    " flag versions are then written as <dir>/<ms-name>.flagversions, and"
    " the same directory must be given again on any later restore.",
)
@click.option(
    "--write-changed-only",
    is_flag=True,
    default=False,
    help="With --msout, share the input's unchanged column blocks with the"
    " output and write only the columns that changed. Avoids re-reading and"
    " rewriting the whole MS for a flagging run. Requires the same row and"
    " channel shape as the input, and the same filesystem for the sharing to"
    " take effect",
)
@click.option(
    "--summary", is_flag=True, default=False, help="Print the flagging summary"
)
@click.option(
    "--optimize",
    is_flag=True,
    default=False,
    help="Optimize measurement set size while keeping rows of equal length",
)
@click.option(
    "--keep-fully-flagged-channels",
    is_flag=True,
    default=False,
    help="With --optimize, keep channels whose visibilities are all flagged"
    " instead of removing them. Flagging already excludes them from imaging,"
    " so keeping them only costs file size -- but it avoids splitting the band"
    " with a hole that SPECTRAL_WINDOW cannot record",
)
@click.option(
    "--time-average-factor",
    type=int,
    default=1,
    help="Combine every N consecutive rows by averaging UVW and visibility data",
)
@click.option(
    "--frequency-average-factor",
    type=int,
    default=1,
    help="Combine every N consecutive frequency channels by averaging",
)
@click.option(
    "--clobber", is_flag=True, default=False, help="Replace the output measurement set"
)
@click.option("--barber", is_flag=True, default=False, help="Perform barber flagging")
@click.option(
    "--barber-pol", type=int, default=None, help="Polarization selection for barber"
)
@click.option(
    "--apply",
    is_flag=True,
    default=False,
    help="Apply flags in-place (update the input MS)",
)
@click.option(
    "--clearcal",
    is_flag=True,
    default=False,
    help="CASA's clearcal: (re)initialise the calibration scratch columns of"
    " the input MS, in place (requires --clobber). CORRECTED_DATA is reset to"
    " DATA and MODEL_DATA (if present) to unity; when the columns are missing"
    " they are created from DATA's descriptor and initialised over the whole"
    " dataset -- MODEL_DATA only with --addmodel -- with --field/--intent"
    " ignored (CASA ignores its selection there too). Runs first, before any"
    " --flag processing.",
)
@click.option(
    "--addmodel",
    is_flag=True,
    default=False,
    help="With --clearcal, also create MODEL_DATA (CASA's addmodel).",
)
@click.option(
    "--intent",
    type=str,
    default=None,
    help="With --clearcal, reset only rows whose STATE.OBS_MODE matches these"
    " comma-separated, case-insensitive '*'/'?' patterns (CASA's intent=,"
    " e.g. '*BANDPASS*'). Ignored when the scratch columns are created.",
)
@click.option(
    "--flag",
    "flag_specs",
    multiple=True,
    metavar="ENTRY[, ENTRY...]",
    help="A flagging operation, or a comma-separated run of them, in the"
    " order they should run. Repeatable; occurrences are concatenated."
    " Verbs: autos, uv-above <metres>, nan, clip <lo> <hi>, extend"
    " [key=value ...], tfcrop [key=value ...], rflag [key=value ...],"
    " spectral-window <file.yml>, and the markers save:<name> /"
    " restore:<name>. extend, tfcrop and rflag take CASA's flagdata"
    " parameters, e.g. 'extend [growtime=90, flagneartime=true]',"
    " 'tfcrop [timecutoff=4, maxnpieces=7]' or 'rflag [winsize=5,"
    " timedevscale=4]'. See doc/NEW_FLAGGING.md.",
)
@click.option(
    "--flag-file",
    "flag_files",
    multiple=True,
    type=click.Path(exists=True, dir_okay=False, readable=True),
    metavar="FILE",
    help="Read --flag entries from a file: a YAML list, or one entry per line"
    " with '#' comments. Concatenated with --flag in the order given.",
)
@click.option("--debug", is_flag=True, default=False, help="Switch on debugging output")
@click.option(
    "--field-of-view",
    type=str,
    default="1.0 deg",
    show_default=True,
    help="Field-of-view full width (value with unit: deg, arcmin, arcsec, rad)."
    " The same convention as skarabina-analyze --image-fov; the distance from"
    " the phase centre to the edge is half of it.",
)
@click.option(
    "--split",
    type=str,
    default=None,
    help="When writing (--msout), keep only this field's rows"
    " (field name or numeric FIELD_ID)",
)
@click.option(
    "--field",
    type=str,
    multiple=True,
    help="With --flag, confine the verbs' new flags to these fields' rows:"
         " field names or numeric FIELD_IDs, comma-separated and/or given"
         " more than once (--field A --field B is exactly --field A,B) --"
         " like --split, but any number of them. This is CASA's field="
         " selection for flagging: existing flags are never cleared,"
         " save:/restore: stay whole-table, and averaging, --optimize and"
         " the write keep every field.",
)
@click.option(
    "--data-column",
    "data_column",
    type=str,
    default="DATA",
    show_default=True,
    help="What nan/clip/rflag/tfcrop measure: DATA, CORRECTED (CORRECTED_DATA),"
    " MODEL (MODEL_DATA), RESIDUAL (CORRECTED_DATA - MODEL_DATA) or"
    " RESIDUAL_DATA (DATA - MODEL_DATA). CASA's flagdata datacolumn. The"
    " flags always land on the FLAG column.",
)
@click.option(
    "--data-from",
    "data_from",
    type=str,
    default="DATA",
    show_default=True,
    help="Which column the written DATA holds: DATA, CORRECTED"
    " (CORRECTED_DATA) or MODEL (MODEL_DATA). mstransform's datacolumn"
    " semantics for the write: e.g. --data-from CORRECTED writes the"
    " corrected visibilities as DATA, which is what imaging reads. Runs"
    " before the averaging factors, so they average the substituted column.",
)
@click.option(
    "--row-chunk",
    type=int,
    default=None,
    help="Number of rows read/written per dask array chunk. Default: the"
    " largest chunk that keeps every step of the --flag list within"
    " --memory-limit-GB with --workers threads, so it is set by the most"
    " expensive verb (rflag ~36 and tfcrop ~30 bytes per visibility per worker,"
    " the other verbs 1-4). The run prints its memory plan. Given explicitly,"
    " it is used as is. Mirrors tricolour's --row-chunks.",
)
@click.option(
    "--fit-rows",
    type=int,
    default=dask_ms.FIT_ROWS,
    show_default=True,
    help="Rows per fit block of rflag/tfcrop: the unit their thresholds are"
    " measured over, aligned to absolute row 0 of the MS. Row chunks are"
    " rounded to a whole number of blocks (only when an auto-flagger is in"
    " the --flag list), so the flags do not depend on --workers, --row-chunk"
    " or the host's core count. A chunk below this is raised to one block --"
    " above the memory plan if that is smaller; the plan warns and names the"
    " knobs (--workers, --fit-rows) when it happens. 0 = measure over each"
    " whole row chunk (the behaviour up to 1.0.20: host-dependent).",
)
@click.option(
    "--memory-limit-GB",
    "memory_limit_gb",
    type=float,
    default=0.0,
    show_default=True,
    help="Memory the run may plan for, in GB; sets the row chunk when"
    " --row-chunk is not given. 0 = the RAM available now (MemAvailable,"
    " capped by a container limit). Two steps hold a whole table whatever the"
    " chunk -- save:<name> (~2.5 B per visibility) and a full --msout write"
    " (~56 B per output visibility) -- and are warned about when they do not"
    " fit.",
)
@click.option(
    "--workers",
    type=int,
    default=0,
    help="Number of dask threads (0 = dask default, all CPU cores), and of"
         " the flag program's worker processes when the --flag list has an"
         " auto-flagger (rflag/tfcrop/tf-nn/nn-flagger). Running flagging"
         " with many workers materialises one chunk per thread at once, so"
         " capping this (e.g. --workers 4) is the main lever for bounding"
         " peak RAM on a large MS. Mirrors tricolour's --nworkers.",
)
@click.option(
    "--io-threads",
    type=int,
    default=0,
    help="Concurrent table I/O threads, i.e. DASKMS_IO_THREADS (0 = auto:"
         " min(--workers, 4)). Every getcol and putcol of a measurement set"
         " runs on them, so 1 serialises a whole run's reads and writes:"
         " 4 threads halved a 534 GB flag-and-average (dask-ms#2) with"
         " bit-identical output, and 8 was slower than 4 while costing 46"
         " GiB, because memory scales with the row chunks in flight -- hence"
         " the cap, and hence raise it only with the RAM to hold them.",
)
@click.version_option(
    version=get_version("skarabina"),
    prog_name="skarabina",
    message="%(prog)s %(version)s",
)
def main(**kw):
    print("Mupati (skarabina): The 1GC flagger")
    opts = SimpleNamespace(**kw)

    level = logging.DEBUG if opts.debug else logging.INFO
    logging.basicConfig(level=level)
    root = logging.getLogger()
    root.setLevel(level)

    # Bound dask's thread pool (and with it the number of chunks materialised
    # concurrently). dask's default is one thread per CPU core; on a large MS
    # that means dozens of concurrent chunk reads, each holding a numpy buffer
    # plus (via the I/O layer) a decoded cell copy — the dominant source of
    # peak RSS. An explicit, capped pool keeps memory predictable.
    # See tricolour.apps.tricolour.app.main (ThreadPool(nworkers)).
    if opts.workers is not None and opts.workers > 0:
        from multiprocessing.pool import ThreadPool
        import dask

        dask.config.set(pool=ThreadPool(opts.workers))
        logger.debug("dask thread pool set to %d workers", opts.workers)

    # dask-ms emits noisy warnings/tracebacks for unpopulated MS columns
    # (MODEL_DATA shape guessing, FLAG_CATEGORY with no rows). These are
    # harmless — the columns exist in schema but were never written to.
    logging.getLogger("daskms").setLevel(logging.ERROR)

    if opts.debug:
        ts = datetime.datetime.now().timestamp()
        fh = logging.FileHandler(filename=f"skarabina.{ts}.log")
        fh.setLevel(level)
        root.addHandler(fh)
        root.debug(f"options: {vars(opts)}")

    # The flag list is parsed first: the row chunk is planned from it.
    flag_specs = list(opts.flag_specs)
    for path in opts.flag_files:
        flag_specs.extend(flag_ops.load_file(path))
    ops = flag_ops.parse(flag_specs)

    # Size dask-ms's per-table I/O pool now: the caltable probe below opens
    # a table, and the executor reads DASKMS_IO_THREADS when it is first
    # constructed (dask-ms#2).
    workers = memory.effective_workers(opts.workers)
    _configure_io_threads(opts, workers)

    # A calibration table takes the CalTable path: the same --flag list
    # through the same dispatcher, but no dask and none of the measurement
    # set's options (see skarabina.caltable and _run_caltable).  This is
    # before _row_chunk, whose memory plan reads the MS via dask-ms.
    if caltable.table_kind(opts.ms) == "cal":
        _run_caltable(opts, ops)
        return

    # --clearcal is a separate in-place pass over the input MS (CASA's
    # clearcal task): it runs before the dataset is built so the run sees
    # the columns it created, and before any --flag processing.  The flag
    # list is parsed first (above) so a bad list fails before the MS is
    # changed.
    if opts.addmodel and not opts.clearcal:
        raise RuntimeError("--addmodel is only meaningful with --clearcal")
    if opts.intent and not opts.clearcal:
        raise RuntimeError("--intent is only meaningful with --clearcal")
    if opts.clearcal:
        _run_clearcal(opts)

    # Fork the flag program's worker pool before anything opens a table or
    # spawns a dask thread -- the cleanest moment to fork (the auto-flaggers'
    # blocks run in it; see skarabina.flag_program).  No-op unless the list
    # holds an auto-flagger and the run asked for more than one worker.
    dask_ms.set_fit_rows(opts.fit_rows)
    has_autofit = any(op.verb in AUTOFLAG_VERBS for op in ops)
    if has_autofit:
        dask_ms.flag_program.prepare_pool(workers)

    ms = dask_ms.DaskMS(opts.ms, row_chunk=_row_chunk(opts, ops), workers=workers,
                        flagversions_dir=opts.flag_versions_dir,
                        # The DaskMS aligns its chunk to whole fit blocks of
                        # the fit_rows it is given; without an auto-flagger
                        # the planned chunk stands (skarabina#21), matching
                        # the memory plan above.
                        fit_rows=opts.fit_rows if has_autofit else 0)
    fov_str = opts.field_of_view if opts.field_of_view is not None else "1.0 deg"
    # Full width, in radians; summary() halves it to get the distance from the
    # phase centre to the edge of the field.
    ms._fov_rad = parse_angle(fov_str)

    # --- Flagging: the --flag list IS the run ---
    #
    # The entries are the operations, in the order they will run, so there is no
    # separate "enable" step and no hidden canonical order.  Statistics for the
    # data-flagging steps are deferred into one dask pass (see flag_ops.run), so
    # a long sequence reads the data column once rather than once per step.

    if not ops:
        print("No flagging operations requested (--flag was not given)")

    # Row selection precedes the sequence: every verb -- and the write-out --
    # sees only the selected scans.  With no 'scan' verb in --flag, doing it
    # here keeps --scan's documented meaning ("keep only these scans") without
    # needing a token for it.  A save: further down the list merges its
    # in-memory snapshot back over the whole MS (see save_flag_version), so
    # the version it writes stays restorable (#5).
    if opts.scan is not None:
        print(f"scan selection: {opts.scan!r}")
        ms.select_scans(opts.scan)

    # --field is multiple=True: absent is (), not None, and an empty spec
    # would raise "no rows in fields []" -- so test truthiness (skarabina#19).
    if opts.field:
        ms.set_field_scope(opts.field)

    if opts.data_column != "DATA":
        ms.set_data_column(opts.data_column)

    flag_ops.run(ms, ops, flush=False)

    # One pass for the whole list.  FLAG is now a lazy graph over what the
    # verbs read -- DATA, for nan and clip -- and every later step (summary,
    # averaging, the write) would evaluate it again, a read of DATA each.
    # When one of them follows, the flags are materialised once, with every
    # queued report computed in the same pass; otherwise only the reports.
    #
    # Whatever comes last reads the flags anyway, so it is the pass: a write
    # (full, averaged, --write-changed-only or --apply) computes the flags,
    # the averaging and every queued report -- the summary's included -- in
    # its own dask.compute; with no write, flush_reports does.  --optimize and
    # --barber read the flags before the write (to choose rows, to plot), so
    # the flags are materialised for them in one pass of their own.
    reads_flags_early = opts.optimize or opts.barber
    if ops and reads_flags_early:
        ms.materialise_flags()

    if opts.data_from.upper() != "DATA":
        # After the flagging (which measures --data-column's source, not the
        # written column) and before the averaging factors: they must average
        # the substituted column, exactly as mstransform(datacolumn=...)
        # averages its source.
        ms.rebase_data_column(opts.data_from)

    # --- Row removal / averaging (MUST be last before writing) ---
    #
    # Lazy: the write's pass computes them with the flags.  (760e0ee dropped
    # these calls with the old pass logic, so 1.0.8 silently ignored
    # --frequency-average-factor, --time-average-factor and --optimize;
    # tests/test_cli_transforms.py now runs them through the CLI.)

    if opts.frequency_average_factor is not None and opts.frequency_average_factor > 1:
        ms.frequency_average(opts.frequency_average_factor)

    if opts.time_average_factor is not None and opts.time_average_factor > 1:
        ms.time_average(opts.time_average_factor)

    if opts.optimize:
        if opts.msout is None:
            raise RuntimeError(
                "--optimize has no effect without --msout:"
                " it only removes fully-flagged rows and channels in"
                " memory, so the result is discarded unless written."
                " Add --msout PATH to write a new, smaller MS. --apply"
                " cannot take its place: an in-place update overwrites"
                " columns of the existing table and can remove nothing"
                " (dask-ms writes each row back where it came from, so"
                " optimize's removals would silently not happen, or"
                " leave SPECTRAL_WINDOW describing removed channels)."
            )
        ms.optimize(keep_fully_flagged_channels=opts.keep_fully_flagged_channels)

    # --- Read-only reports (after all processing) ---

    if opts.summary:
        ms.summary()

    if opts.barber:
        barber.barber(ms, opts.barber_pol)

    # --- Write output ---

    if opts.msout:
        ms.write_new_ms(
            opts.msout,
            opts.clobber,
            split=opts.split,
            changed_only=opts.write_changed_only,
        )
    elif opts.apply:
        ms.update_ms(opts.ms, opts.clobber)

    # Anything still queued (a run whose last pass did not take the reports).
    ms.flush_reports()
