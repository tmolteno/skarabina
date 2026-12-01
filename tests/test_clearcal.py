# Copyright (c) 2025-2026 Tim Molteno (tim@elec.ac.nz)
"""``--clearcal``: CASA's ``casatasks.clearcal`` semantics through the CLI.

The casacure implementation has its own semantic matrix
(``../casacure/tests/test_clearcal.py``); these tests pin the CLI contract:

* ``--clearcal`` writes the input MS in place and requires ``--clobber``;
* the CASA rules reach the CLI intact: create-ignores-selection,
  reset-honours-``--field``/``--intent``, ``--addmodel`` creates
  ``MODEL_DATA``, and the unity fill zeroes only the cross-hands;
* ``--addmodel``/``--intent`` require ``--clearcal``;
* a calibration table rejects the MS-only options;
* a run that also flags works, and clearcal runs first.
"""
import numpy as np
import pytest
from click.testing import CliRunner

from skarabina import dask_ms  # noqa: F401  (daskms before casacore.tables)
from casacore.tables import table  # noqa: E402

from cal_fixture import make_synthetic_caltable  # noqa: E402
from ms_fixture import make_synthetic_ms  # noqa: E402
from skarabina.main import main  # noqa: E402


def _run(*args):
    result = CliRunner().invoke(main, list(args), catch_exceptions=False)
    assert result.exit_code == 0, result.output
    return result


def _cols(ms):
    t = table(ms, ack=False)
    try:
        return {n: t.getcol(n) for n in ("DATA", "CORRECTED_DATA", "MODEL_DATA")
                if n in t.colnames()}
    finally:
        t.close()


def _garbage(ms):
    t = table(ms, readonly=False, ack=False)
    g = np.full(t.getcol("DATA").shape, 42 + 42j, dtype=np.complex64)
    t.putcol("CORRECTED_DATA", g)
    if "MODEL_DATA" in t.colnames():
        t.putcol("MODEL_DATA", g)
    t.close()


def _strip_scratch(ms):
    """Drop the scratch columns: the pre-clearcal state of a real MS.

    ``make_synthetic_ms`` builds from casacore's *complete* MS description,
    which carries CORRECTED_DATA/MODEL_DATA already -- a CASA-style MS after
    a calibration run.  clearcal's create path needs the raw-ingest state:
    DATA only.
    """
    t = table(ms, readonly=False, ack=False)
    t.removecols([n for n in ("CORRECTED_DATA", "MODEL_DATA")
                  if n in t.colnames()])
    t.close()


@pytest.fixture
def ms(tmp_path):
    # 6 rows, 2 fields (TEST1/TEST2), 3 rows each, no scratch columns.
    p = make_synthetic_ms(str(tmp_path / "in.ms"), nchan=4, nrow=6, ncorr=2,
                          field_ids=[0, 0, 0, 1, 1, 1],
                          field_names=("TEST1", "TEST2"))
    _strip_scratch(p)
    return p


@pytest.fixture
def scratch_ms(tmp_path):
    # The same MS with its scratch columns already present (the CASA state
    # after a calibration run): clearcal resets rather than creates.
    return make_synthetic_ms(str(tmp_path / "in.ms"), nchan=4, nrow=6, ncorr=2,
                             field_ids=[0, 0, 0, 1, 1, 1],
                             field_names=("TEST1", "TEST2"))


@pytest.fixture
def intent_ms(tmp_path):
    # STATE rows: rows 2, 3, 5 carry CALIBRATE_BANDPASS.
    p = make_synthetic_ms(str(tmp_path / "in.ms"), nchan=4, nrow=6, ncorr=2,
                          state_obs_modes=("OBSERVE_TARGET",
                                           "CALIBRATE_BANDPASS"),
                          state_ids=[0, 0, 1, 1, 0, 1])
    _strip_scratch(p)
    return p


# ---------------------------------------------------------------------------
# The create path
# ---------------------------------------------------------------------------

def test_clearcal_creates_corrected_data(ms):
    result = _run("--ms", ms, "--clearcal", "--clobber")
    assert "created CORRECTED_DATA" in result.output
    assert "initialised 6 rows" in result.output
    cols = _cols(ms)
    assert np.array_equal(cols["CORRECTED_DATA"], cols["DATA"])
    assert "MODEL_DATA" not in cols


def test_clearcal_addmodel_creates_model_data(ms):
    _run("--ms", ms, "--clearcal", "--addmodel", "--clobber")
    cols = _cols(ms)
    # 2-corr XX/YY (CORR_TYPE [9, 12]): unity in both.
    assert np.array_equal(
        cols["MODEL_DATA"], np.ones((6, 4, 2), dtype=np.complex64))


def test_clearcal_create_ignores_selection(ms):
    result = _run("--ms", ms, "--clearcal", "--addmodel", "--clobber",
                  "--field", "TEST2", "--intent", "*NO_MATCH*")
    assert "selection ignored" in result.output
    cols = _cols(ms)
    assert np.array_equal(cols["CORRECTED_DATA"], cols["DATA"])


# ---------------------------------------------------------------------------
# The reset path (CASA: selection applies)
# ---------------------------------------------------------------------------

def test_clearcal_reset_rewrites_both_columns(ms):
    _run("--ms", ms, "--clearcal", "--addmodel", "--clobber")
    _garbage(ms)
    _run("--ms", ms, "--clearcal", "--clobber")
    cols = _cols(ms)
    assert np.array_equal(cols["CORRECTED_DATA"], cols["DATA"])
    assert np.all(cols["MODEL_DATA"] == 1)


def test_clearcal_reset_field_selection(ms):
    _run("--ms", ms, "--clearcal", "--addmodel", "--clobber")
    _garbage(ms)
    _run("--ms", ms, "--clearcal", "--clobber", "--field", "TEST2")
    cols = _cols(ms)
    assert np.all(cols["CORRECTED_DATA"][:3] == 42 + 42j)
    assert np.array_equal(cols["CORRECTED_DATA"][3:], cols["DATA"][3:])
    assert np.all(cols["MODEL_DATA"][:3] == 42 + 42j)
    assert np.all(cols["MODEL_DATA"][3:] == 1)


def test_clearcal_first_run_on_scratchful_ms_resets(scratch_ms):
    # With the scratch columns already present (a CASA-calibrated MS), even
    # the first --clearcal is CASA's reset: the selection applies and
    # nothing is reported as created.
    _garbage(scratch_ms)
    result = _run("--ms", scratch_ms, "--clearcal", "--clobber",
                  "--field", "TEST2")
    assert "created" not in result.output
    cols = _cols(scratch_ms)
    assert np.all(cols["CORRECTED_DATA"][:3] == 42 + 42j)
    assert np.array_equal(cols["CORRECTED_DATA"][3:], cols["DATA"][3:])


def test_clearcal_reset_intent_selection(intent_ms):
    _run("--ms", intent_ms, "--clearcal", "--addmodel", "--clobber")
    _garbage(intent_ms)
    _run("--ms", intent_ms, "--clearcal", "--clobber",
         "--intent", "*BANDPASS*")
    cols = _cols(intent_ms)
    for r in (2, 3, 5):
        assert np.array_equal(cols["CORRECTED_DATA"][r], cols["DATA"][r])
    for r in (0, 1, 4):
        assert np.all(cols["CORRECTED_DATA"][r] == 42 + 42j)


# ---------------------------------------------------------------------------
# Option contracts
# ---------------------------------------------------------------------------

def test_clearcal_requires_clobber(ms):
    with pytest.raises(RuntimeError, match="clobber"):
        CliRunner().invoke(main, ["--ms", ms, "--clearcal"],
                           catch_exceptions=False)


def test_addmodel_requires_clearcal(ms):
    with pytest.raises(RuntimeError, match="only meaningful with --clearcal"):
        CliRunner().invoke(main, ["--ms", ms, "--addmodel", "--clobber"],
                           catch_exceptions=False)


def test_intent_requires_clearcal(ms):
    with pytest.raises(RuntimeError, match="only meaningful with --clearcal"):
        CliRunner().invoke(main,
                           ["--ms", ms, "--intent", "*X*", "--clobber"],
                           catch_exceptions=False)


def test_clearcal_rejected_for_caltable(tmp_path):
    cal = make_synthetic_caltable(str(tmp_path / "g.ct"))
    with pytest.raises(RuntimeError, match="--clearcal"):
        CliRunner().invoke(main,
                           ["--ms", cal, "--clearcal", "--addmodel",
                            "--clobber", "--flag", "nan"],
                           catch_exceptions=False)


# ---------------------------------------------------------------------------
# Combined runs
# ---------------------------------------------------------------------------

def test_clearcal_then_flags_in_one_run(ms):
    result = _run("--ms", ms, "--clearcal", "--addmodel", "--clobber",
                  "--flag", "nan", "--apply")
    assert "created CORRECTED_DATA" in result.output
    cols = _cols(ms)
    assert np.array_equal(cols["CORRECTED_DATA"], cols["DATA"])


def test_clearcal_with_msout_keeps_the_scratch_columns(ms, tmp_path):
    out = str(tmp_path / "out.ms")
    _run("--ms", ms, "--clearcal", "--addmodel", "--clobber",
         "--msout", out)
    cols = _cols(out)
    assert np.array_equal(cols["CORRECTED_DATA"], cols["DATA"])
    assert np.all(cols["MODEL_DATA"] == 1)
