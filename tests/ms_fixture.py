# Copyright (c) 2025-2026 Tim Molteno (tim@elec.ac.nz)
"""Helpers for tests that need a real (small) measurement set on disk.

Most tests build a synthetic ``DaskMS`` with ``__new__`` and never touch
casacore.  The write path (``write_new_ms``) cannot be tested that way: it
creates a real MS and rewrites sub-tables, so those tests need a genuine MS to
start from.  ``default_ms`` plus a little sub-table filling gives us one
without needing CASA.
"""
import os
import shutil

import numpy as np
from casacore.tables import (
    complete_ms_desc,
    default_ms,
    default_ms_subtable,
    maketabdesc,
    table,
)

CHANNEL_WIDTH_HZ = 1.0e7
BASE_FREQUENCY_HZ = 1.0e9


def channel_frequencies(nchan):
    """Channel centre frequencies for the synthetic MS."""
    return BASE_FREQUENCY_HZ + np.arange(nchan, dtype=float) * CHANNEL_WIDTH_HZ


def _fill(path, sub, row, nrows=1):
    """Replace the contents of a sub-table with ``nrows`` rows.

    Columns the default description does not provide are skipped, so the
    fixture does not depend on a particular casacore version's MS flavour.
    """
    t = table(os.path.join(path, sub), readonly=False)
    if t.nrows() > 0:
        t.removerows(list(range(t.nrows())))
    t.addrows(nrows)
    columns = set(t.colnames())
    for col, val in row.items():
        if col in columns:
            t.putcol(col, val)
    t.close()


def make_synthetic_ms(path, nchan=4, nrow=4, ncorr=1, scan_numbers=None,
                      field_ids=None, field_names=("TEST",), auto_rows=0,
                      times=None, interval=10.0,
                      antenna_names=("a0", "a1"), antenna_positions=None,
                      state_obs_modes=None, state_ids=None):
    """Create a minimal single-SPW MS at ``path`` and return the path.

    ``auto_rows`` rows are written as autocorrelations (ANTENNA1 ==
    ANTENNA2); the rest are cross-correlations between antennas 0 and 1.

    ``field_ids`` gives the FIELD_ID of each row (default: all in field 0), so
    tests can build a multi-field MS -- the shape of a real calibrator+target
    observation, where every field must survive flagging, averaging and the
    write-out.

    ``state_obs_modes`` fills the STATE sub-table with those OBS_MODE rows
    (default: none, as before) and ``state_ids`` gives each row's STATE_ID
    (default: all 0); given either, the main table's STATE_ID is written --
    what an intent selection (``--intent``) resolves against.

    ``times`` gives the TIME of each row (default: ``k * interval``), so a
    test can lay out a schedule -- long target scans, short calibrator
    scans, gaps for slew -- rather than a uniform tick.  ``interval`` is the
    per-row INTERVAL (and EXPOSURE).  ``antenna_names`` and
    ``antenna_positions`` ((nant, 3) ITRF metres) populate the ANTENNA
    subtable beyond the default two-station layout; the data columns always
    use antennas 0 and 1 regardless.
    """
    path = str(path)
    shutil.rmtree(path, ignore_errors=True)

    main_desc = complete_ms_desc()
    tabdesc = maketabdesc(
        [{"name": k, "desc": v} for k, v in main_desc.items() if not k.startswith("_")]
    )
    default_ms(path, tabdesc)

    # default_ms does not create SOURCE, but a real MS has one (and its
    # main-table keyword), so tests can catch a written MS that loses the link.
    source = os.path.join(path, "SOURCE")
    if not os.path.isdir(source):
        default_ms_subtable("SOURCE", source)
    _fill(path, "SOURCE", {
        "SOURCE_ID": np.arange(len(field_names), dtype=np.int32),
        "TIME": np.zeros(len(field_names)),
        "INTERVAL": np.zeros(len(field_names)),
        "SPECTRAL_WINDOW_ID": np.zeros(len(field_names), dtype=np.int32),
        "NUM_LINES": np.zeros(len(field_names), dtype=np.int32),
        "NAME": np.array(list(field_names)),
        "CALIBRATION_GROUP": np.zeros(len(field_names), dtype=np.int32),
        "CODE": np.array([""] * len(field_names)),
    }, nrows=len(field_names))
    main = table(path, readonly=False)
    main.putkeyword("SOURCE", f"Table: {os.path.abspath(source)}")
    main.close()

    freqs = channel_frequencies(nchan)
    _fill(path, "SPECTRAL_WINDOW", {
        "NUM_CHAN": np.array([nchan], dtype=np.int32),
        "CHAN_FREQ": freqs.reshape(1, -1),
        "CHAN_WIDTH": np.full((1, nchan), CHANNEL_WIDTH_HZ),
        "RESOLUTION": np.full((1, nchan), CHANNEL_WIDTH_HZ),
        "EFFECTIVE_BW": np.full((1, nchan), CHANNEL_WIDTH_HZ),
        "TOTAL_BANDWIDTH": np.array([nchan * CHANNEL_WIDTH_HZ]),
        "REF_FREQUENCY": np.array([freqs.mean()]),
    })
    _fill(path, "DATA_DESCRIPTION", {
        "SPECTRAL_WINDOW_ID": np.array([0], dtype=np.int32),
        "POLARIZATION_ID": np.array([0], dtype=np.int32),
        "FLAG_ROW": np.array([False]),
    })
    # CORR_TYPE follows the polarization basis of the row count (the
    # cal_fixture convention: {1: [9], 2: [9, 12], 4: [9, 10, 11, 12]});
    # the MODEL_DATA unity fill (clearcal) reads it.
    corr_types = {1: [9], 2: [9, 12], 4: [9, 10, 11, 12]}.get(ncorr, [9] * ncorr)
    _fill(path, "POLARIZATION", {
        "NUM_CORR": np.array([ncorr], dtype=np.int32),
        "CORR_TYPE": np.array([corr_types], dtype=np.int32),
        "CORR_PRODUCT": np.zeros((1, ncorr, 2), dtype=np.int32),
    })
    _fill(path, "FIELD", {
        "NAME": np.array(list(field_names)),
        "NUM_POLY": np.zeros(len(field_names), dtype=np.int32),
        "PHASE_DIR": np.zeros((len(field_names), 1, 2)),
        "DELAY_DIR": np.zeros((len(field_names), 1, 2)),
        "REFERENCE_DIR": np.zeros((len(field_names), 1, 2)),
        "SOURCE_ID": np.arange(len(field_names), dtype=np.int32),
        "TIME": np.zeros(len(field_names)),
    }, nrows=len(field_names))
    _fill(path, "ANTENNA", {
        "NAME": np.array(list(antenna_names)),
        "STATION": np.array([f"s{i}" for i in range(len(antenna_names))]),
        "TYPE": np.array(["GROUND-BASED"] * len(antenna_names)),
        "MOUNT": np.array(["ALT-AZ"] * len(antenna_names)),
        "POSITION": (
            np.zeros((len(antenna_names), 3))
            if antenna_positions is None
            else np.asarray(antenna_positions, dtype=float)
        ),
        "OFFSET": np.zeros((len(antenna_names), 3)),
        "DISH_DIAMETER": np.full(len(antenna_names), 13.5),
        "FLAG_ROW": np.zeros(len(antenna_names), dtype=bool),
    }, nrows=len(antenna_names))
    _fill(path, "OBSERVATION", {
        "TELESCOPE_NAME": np.array(["MEERKAT"]),
        "TIME_RANGE": np.zeros((1, 2)),
        "OBSERVER": np.array(["nobody"]),
        "LOG": np.array([[""]]),
        "SCHEDULE": np.array([[""]]),
        "PROJECT": np.array([""]),
        "RELEASE_DATE": np.array([0.0]),
        "FLAG_ROW": np.array([False]),
    })
    _fill(path, "PROCESSOR", {
        "TYPE": np.array(["CORRELATOR"]),
        "SUBTYPE": np.array([""]),
        "TYPE_ID": np.array([0], dtype=np.int32),
        "MODE_ID": np.array([0], dtype=np.int32),
        "FLAG_ROW": np.array([False]),
    })
    if state_obs_modes is not None:
        nstate = len(state_obs_modes)
        _fill(path, "STATE", {
            "OBS_MODE": np.array(list(state_obs_modes)),
            "CAL": np.zeros(nstate, dtype=np.int32),
            "SIG": np.zeros(nstate, dtype=bool),
            "REF": np.zeros(nstate, dtype=bool),
            "LOAD": np.zeros(nstate),
            "SUB_SCAN": np.zeros(nstate, dtype=np.int32),
            "FLAG_ROW": np.zeros(nstate, dtype=bool),
        }, nrows=nstate)

    antenna1 = np.resize(np.array([0, 1], dtype=np.int32), nrow)
    antenna2 = np.resize(np.array([1, 0], dtype=np.int32), nrow)
    if auto_rows:
        if auto_rows > nrow:
            raise ValueError("auto_rows cannot exceed nrow")
        antenna2[:auto_rows] = antenna1[:auto_rows]  # ANTENNA1 == ANTENNA2
    scans = (
        np.zeros(nrow, dtype=np.int32)
        if scan_numbers is None
        else np.asarray(scan_numbers, dtype=np.int32)
    )
    fields = (
        np.zeros(nrow, dtype=np.int32)
        if field_ids is None
        else np.asarray(field_ids, dtype=np.int32)
    )

    t = table(path, readonly=False)
    t.addrows(nrow)
    if times is None:
        times = np.arange(nrow, dtype=float) * interval
    times = np.asarray(times, dtype=float)
    if times.shape != (nrow,):
        raise ValueError(f"times must have one entry per row ({nrow}), got {times.shape}")
    t.putcol("TIME", times)
    t.putcol("TIME_CENTROID", times)
    t.putcol("ANTENNA1", antenna1)
    t.putcol("ANTENNA2", antenna2)
    t.putcol("DATA_DESC_ID", np.zeros(nrow, dtype=np.int32))
    t.putcol("FIELD_ID", fields)
    if state_obs_modes is not None or state_ids is not None:
        if state_ids is None:
            state_ids = np.zeros(nrow, dtype=np.int32)
        t.putcol("STATE_ID", np.asarray(state_ids, dtype=np.int32))
    t.putcol("SCAN_NUMBER", scans)
    t.putcol("INTERVAL", np.full(nrow, interval))
    t.putcol("EXPOSURE", np.full(nrow, interval))
    t.putcol("UVW", np.stack([np.arange(nrow) * 500.0, np.zeros(nrow), np.zeros(nrow)], axis=1))
    t.putcol("DATA", np.ones((nrow, nchan, ncorr), dtype=complex))
    t.putcol("FLAG", np.zeros((nrow, nchan, ncorr), dtype=bool))
    # FLAG_CATEGORY is left empty: casacore's hypercolumn shape for it is tied
    # to the number of categories, which is zero for a fresh MS.
    t.putcol("FLAG_ROW", np.zeros(nrow, dtype=bool))
    t.putcol("WEIGHT", np.ones((nrow, ncorr)))
    t.putcol("SIGMA", np.ones((nrow, ncorr)) * 0.1)
    t.putcol("WEIGHT_SPECTRUM", np.ones((nrow, nchan, ncorr)))
    t.putcol("SIGMA_SPECTRUM", np.ones((nrow, nchan, ncorr)) * 0.1)
    t.close()
    return path
