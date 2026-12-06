# Copyright (c) 2025-2026 Tim Molteno (tim@elec.ac.nz)
"""``--field``: the flag verbs confine their new flags to the selected fields.

CASA's ``field=`` selection for flagging.  Every verb's *new* flags are
scoped to the listed fields' rows -- flags that are already set are never
cleared -- while ``save:``/``restore:`` stay whole-table and the write-out
keeps every field.  The synthetic MS interleaves two fields in time on
shared baselines, so a time-neighbour growth that ignored the scope would
bleed from one field's row into the other's and be caught here.
"""
import shutil

import numpy as np
import pytest
import xarray as xr
from click.testing import CliRunner

from skarabina.dask_ms import DaskMS, field_spec_parts, field_spec_text
from skarabina.extend import ExtendParams
from skarabina.rflag import RFlagParams

from casacore.tables import table  # noqa: E402
from ms_fixture import make_synthetic_ms  # noqa: E402
from skarabina.main import main  # noqa: E402
from test_rflag import spike_plane  # noqa: E402
from test_flag_program import _run, _flags_of, _ms_with_work  # noqa: E402
from test_flag_program import NROW, NCHAN, NCORR  # noqa: E402


def _make_ms(flags=None, field_ids=(0, 0, 1, 1), ant1=None, ant2=None,
             data=None, uvw_u=None):
    """A synthetic two-field MS: rows in chunks of two."""
    field_ids = np.asarray(field_ids, dtype=np.int32)
    nrow = field_ids.size
    nchan, ncorr = 5, 1
    if flags is None:
        flags = np.zeros((nrow, nchan, ncorr), dtype=bool)
    if data is None:
        data = np.ones((nrow, nchan, ncorr), dtype=complex)
    if ant1 is None:
        ant1 = np.zeros(nrow, dtype=np.int32)
        ant2 = np.ones(nrow, dtype=np.int32)
    uvw = np.zeros((nrow, 3))
    if uvw_u is not None:
        uvw[:, 0] = uvw_u

    ds = xr.Dataset(
        {
            "DATA": (("row", "chan", "corr"), np.asarray(data, dtype=complex)),
            "FLAG": (("row", "chan", "corr"), np.asarray(flags, dtype=bool)),
            "WEIGHT_SPECTRUM": (("row", "chan", "corr"), np.ones(flags.shape)),
            "UVW": (("row", "uvw"), uvw),
            "TIME": (("row",), np.arange(nrow, dtype=float) * 10.0),
            "ANTENNA1": (("row",), np.asarray(ant1, dtype=np.int32)),
            "ANTENNA2": (("row",), np.asarray(ant2, dtype=np.int32)),
            "FLAG_ROW": (("row",), np.zeros(nrow, dtype=bool)),
            "FIELD_ID": (("row",), field_ids),
        }
    ).chunk({"row": 2, "chan": nchan, "corr": ncorr})

    ms = DaskMS.__new__(DaskMS)
    ms.ds = ds
    ms.changed = {}
    ms.name = "<synthetic>"
    ms.sub_table_names = []
    ms._refresh_cached_columns()
    return ms


def test_autos_flag_only_the_scoped_fields_rows():
    # Row 0: an auto in field 0; row 2: an auto in field 1.
    ms = _make_ms(
        ant1=[0, 0, 0, 0], ant2=[0, 1, 0, 1], field_ids=[0, 0, 1, 1],
    )
    ms.set_field_scope("1")

    ms.flag_autocorrelations()

    flags = np.asarray(ms.ds.FLAG.data)
    flag_row = np.asarray(ms.ds.FLAG_ROW.data)
    assert flags[2].all() and flag_row[2], "the scoped field's auto is flagged"
    assert not flags[0].any() and not flag_row[0], (
        "the other field's auto must be left alone"
    )


def test_nan_flagging_is_scoped():
    data = np.ones((4, 5, 1), dtype=complex)
    data[0] = np.nan          # field 0
    data[2] = np.nan          # field 1
    ms = _make_ms(data=data)
    ms.set_field_scope("1")

    ms.flag_data({"NAN": True})

    flags = np.asarray(ms.ds.FLAG.data)
    assert flags[2].all(), "the scoped field's NaN row is flagged"
    assert not flags[0].any(), "the other field's NaN row is untouched"


def test_uv_above_is_scoped():
    ms = _make_ms(uvw_u=[9000.0, 100.0, 9000.0, 100.0])
    ms.set_field_scope("1")

    ms.flag_uv_above(8000.0)

    flag_row = np.asarray(ms.ds.FLAG_ROW.data)
    assert flag_row.tolist() == [False, False, True, False]
    flags = np.asarray(ms.ds.FLAG.data)
    assert flags.all(axis=(1, 2)).tolist() == [False, False, True, False]
    assert flags.any(axis=(1, 2)).tolist() == [False, False, True, False]


def test_extend_growth_stays_inside_the_scope():
    # One baseline, four integrations, fields interleaved by pair: row 2's
    # time neighbours are rows 1 (field 0) and 3 (field 1).  Scoping to
    # field 1, the growth must reach row 3 but not row 1.
    flags = np.zeros((4, 5, 1), dtype=bool)
    flags[2, 2, 0] = True
    ms = _make_ms(flags=flags, field_ids=[0, 0, 1, 1])
    ms.set_field_scope("1")

    ms.flag_extend(ExtendParams(flagneartime=True))

    out = np.asarray(ms.ds.FLAG.data)
    assert out[3, 2, 0], "the in-field neighbour is flagged"
    assert not out[1, 2, 0], "the other field's neighbour must not be reached"
    assert out.sum() == 2


def test_rflag_flags_only_the_scoped_fields_rfi():
    """The auto-flaggers' blocks are scoped in the block wrapper: the
    statistics may see every row, but the flags they produce land only in
    the selected field."""
    plane = spike_plane(3.0, ntime=64)
    data = np.repeat(plane[:, :, None], 1, axis=2).astype(complex)
    flags = np.zeros(data.shape, dtype=bool)
    ms = _make_ms(flags=flags, data=data, field_ids=[0] * 32 + [1] * 32)
    ms.set_field_scope("0")

    ms.flag_rflag(RFlagParams())

    out = np.asarray(ms.ds.FLAG.data)
    assert out[:32, 20, 0].mean() > 0.9, "the scoped field's RFI channel flagged"
    assert not out[32:].any(), "not one flag outside the scoped field"


def test_set_field_scope_resolves_names_and_rejects_unknown(tmp_path):
    path = make_synthetic_ms(
        str(tmp_path / "fields.ms"), nrow=4, nchan=3,
        field_ids=[0, 0, 1, 1], field_names=("CAL", "PCAL"),
    )
    ms = DaskMS(path, row_chunk=1000)

    ms.set_field_scope("PCAL, 0")
    assert ms.field_scope.tolist() == [True, True, True, True]

    with pytest.raises(RuntimeError, match="not found"):
        ms.set_field_scope("NOPE")


def test_cli_field_scopes_autos_but_keeps_every_field(tmp_path):
    # Autos in rows 0 and 1 (fields CAL and PCAL); --field CAL must flag
    # only row 0, and the applied MS keeps all four rows.
    path = make_synthetic_ms(
        str(tmp_path / "cli.ms"), nrow=4, nchan=4,
        field_ids=[0, 1, 0, 1], field_names=("CAL", "PCAL"), auto_rows=2,
    )
    result = CliRunner().invoke(
        main,
        ["--ms", path, "--field", "CAL", "--flag", "autos", "--apply",
         "--clobber"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    assert "flagging 2 of 4 rows, fields [0]" in result.output

    t = table(path, ack=False)
    try:
        assert t.nrows() == 4, "--field is not a row selection"
        assert np.asarray(t.getcol("FLAG_ROW")).tolist() == [
            True, False, False, False,
        ]
    finally:
        t.close()


# --- the fast path that skips blocks no flag of ours can reach (skarabina#18) ---

def test_skipped_blocks_read_no_visibility_column(
        monkeypatch, tmp_path, column_reads):
    """``--field cal`` covers 4 of the 8 row blocks: the other four must not
    be read at all, while every block's FLAG is still read so the reports
    keep counting the flags already set there."""
    from skarabina import flag_program  # noqa: F401  (the counter it fills)

    work_ms = _ms_with_work(tmp_path / "in.ms")
    monkeypatch.setenv("SKARABINA_FLAG_POOL", "1")
    _run(work_ms, tmp_path / "out.ms", "nan, clip 0 100, rflag",
         ["--field", "cal"])

    one_pass = NROW * NCHAN * NCORR * 8          # a full read of DATA
    assert column_reads["DATA"] == one_pass // 2, (
        f"read {column_reads['DATA']} of DATA, expected the in-scope half "
        f"({one_pass // 2} of {one_pass}): the out-of-scope blocks were read")
    assert column_reads["FLAG"] == NROW * NCHAN * NCORR, (
        "each block's base flags are read exactly once, skipped or not")


def test_scoped_run_equals_the_full_run_masked_by_the_scope(
        monkeypatch, tmp_path):
    """A ``--field`` run must equal an unscoped run whose new flags are
    masked to the scope, over the input flags -- the identity the skip rests
    on: what a skipped block would have computed is exactly what the scope
    was discarding.

    The fixture's blocks are field-pure (2400 rows, chunk 300, fields
    0-599/1200-1799 vs 600-1199/1800-2399), so the auto-flaggers' per-block
    statistics are the same in both runs wherever the scope keeps a flag.
    """
    work_ms = _ms_with_work(tmp_path / "in.ms")
    outs = {}
    for label, extra in (("scoped", ["--field", "cal"]), ("full", [])):
        out = tmp_path / f"out-{label}.ms"
        _run(work_ms, out, "nan, clip 0 100, rflag", extra)
        outs[label] = _flags_of(out)[0]
    scoped, full = outs["scoped"], outs["full"]

    t = table(str(work_ms), readonly=True, ack=False)
    try:
        field = np.asarray(t.getcol("FIELD_ID"))
        input_flags = np.asarray(t.getcol("FLAG"))
    finally:
        t.close()
    scope = (field == 0)[:, None, None]

    assert np.array_equal(scoped, (full & scope) | input_flags), (
        "the scoped run differs from the masked full run")
    assert scoped[:600].any(), "the in-scope field must still be flagged"
    assert np.array_equal(scoped[600:1200], input_flags[600:1200]), (
        "an out-of-scope field must keep exactly its input flags")


# --- --field is repeatable: --field A --field B is --field A,B (skarabina#19) ---

def test_field_spec_parts_flattens_every_spelling():
    """One parser behind both spellings -- the comma string the CLI has always
    taken, and the tuple a repeated --field arrives as."""
    assert field_spec_parts("A, B") == ["A", "B"]
    assert field_spec_parts(["A", "B"]) == ["A", "B"]
    assert field_spec_parts(("A", "B")) == ["A", "B"]
    # a sequence element may carry commas of its own, and whitespace inside
    # an element is ignored, exactly as in the string form
    assert field_spec_parts(("A,B", "C")) == ["A", "B", "C"]
    assert field_spec_parts(["A, B"]) == ["A", "B"]
    # empty pieces are dropped, not resolved
    assert field_spec_parts("A,,B") == ["A", "B"]
    assert field_spec_parts(["A", "", "B"]) == ["A", "B"]
    assert field_spec_parts([]) == []
    assert field_spec_parts(()) == []
    # a bare FIELD_ID and a numpy array of names are both sequences of one kind
    assert field_spec_parts(1) == ["1"]
    assert field_spec_parts(np.array(["A", "B"])) == ["A", "B"]


def test_field_spec_text_is_the_string_reports_quote():
    assert field_spec_text(" A , B ") == "A , B"
    assert field_spec_text(["A", "B"]) == "A,B"
    assert field_spec_text(("A,B", "C")) == "A,B,C"
    assert field_spec_text(np.array([0, 1])) == "0,1"
    assert field_spec_text(1) == "1"


def test_set_field_scope_accepts_a_sequence_like_the_comma_string():
    ids = [0, 0, 1, 1]
    comma = _make_ms(field_ids=ids)
    comma.set_field_scope("0, 1")
    listed = _make_ms(field_ids=ids)
    listed.set_field_scope(["0", "1"])
    tupled = _make_ms(field_ids=ids)
    tupled.set_field_scope(("0", "1"))
    assert comma.field_scope.all()
    assert np.array_equal(comma.field_scope, listed.field_scope)
    assert np.array_equal(comma.field_scope, tupled.field_scope)


def test_set_field_scope_sequence_prints_the_canonical_line(capsys):
    ms = _make_ms(field_ids=[0, 0, 1, 1])
    ms.set_field_scope(["0", 1])          # ids of either type, through a list
    out = capsys.readouterr().out
    assert "--field '0,1'" in out, out
    assert "flagging 4 of 4 rows, fields [0, 1]" in out, out


def test_set_field_scope_bare_field_id_is_one_element():
    ms = _make_ms(field_ids=[0, 0, 1, 1])
    ms.set_field_scope(1)
    assert not ms.field_scope[:2].any()
    assert ms.field_scope[2:].all()


def test_set_field_scope_sequence_with_an_unknown_field_raises():
    ms = _make_ms(field_ids=[0, 0, 1, 1])
    with pytest.raises(RuntimeError, match="not found"):
        ms.set_field_scope(["0", "NOPE"])


def test_set_field_scope_empty_sequence_raises_like_the_empty_string():
    ms = _make_ms(field_ids=[0, 0, 1, 1])
    with pytest.raises(RuntimeError, match="no rows in fields"):
        ms.set_field_scope([])


def _two_field_ms(tmp_path, name):
    """A four-row MS whose fields are named, so names can be passed to --field."""
    return make_synthetic_ms(
        str(tmp_path / name), nrow=4, nchan=4,
        field_ids=[0, 1, 0, 1], field_names=("CAL", "TGT"), auto_rows=2,
    )


def _written_flags(path):
    with table(path, ack=False) as t:
        return (np.asarray(t.getcol("FLAG")), np.asarray(t.getcol("FLAG_ROW")))


def test_cli_repeated_field_scopes_every_named_field(tmp_path):
    """--field CAL --field TGT flags both fields' autos, and reports the
    scope as one canonical line."""
    path = _two_field_ms(tmp_path, "repeat.ms")
    result = CliRunner().invoke(
        main,
        ["--ms", path, "--field", "CAL", "--field", "TGT",
         "--flag", "autos", "--apply", "--clobber"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    assert "flagging 4 of 4 rows, fields [0, 1]" in result.output, result.output
    assert "--field 'CAL,TGT'" in result.output, result.output
    _, flag_row = _written_flags(path)
    # autos in both fields are now in scope (the single-field test below
    # flags only the first of them)
    assert flag_row.tolist() == [True, True, False, False]


def test_cli_repeated_and_comma_field_write_the_same_flags(tmp_path):
    """The two spellings must be the same run, byte for byte."""
    comma = _two_field_ms(tmp_path, "comma.ms")
    repeated = str(tmp_path / "repeated.ms")
    shutil.copytree(comma, repeated)

    for path, extra in ((comma, ["--field", "CAL,TGT"]),
                        (repeated, ["--field", "CAL", "--field", "TGT"])):
        result = CliRunner().invoke(
            main,
            ["--ms", path, "--flag", "autos", "--apply", "--clobber"] + extra,
            catch_exceptions=False,
        )
        assert result.exit_code == 0, result.output

    comma_flags, comma_row = _written_flags(comma)
    rep_flags, rep_row = _written_flags(repeated)
    assert np.array_equal(comma_flags, rep_flags)
    assert np.array_equal(comma_row, rep_row)


def test_cli_repeated_field_deduplicates(tmp_path):
    """--field CAL --field CAL is --field CAL: the scope is a set of fields."""
    single = _two_field_ms(tmp_path, "once.ms")
    twice = str(tmp_path / "twice.ms")
    shutil.copytree(single, twice)

    result = CliRunner().invoke(
        main,
        ["--ms", twice, "--field", "CAL", "--field", "CAL",
         "--flag", "autos", "--apply", "--clobber"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    assert "flagging 2 of 4 rows, fields [0]" in result.output, result.output

    result = CliRunner().invoke(
        main,
        ["--ms", single, "--field", "CAL", "--flag", "autos",
         "--apply", "--clobber"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output

    flags_a, row_a = _written_flags(single)
    flags_b, row_b = _written_flags(twice)
    assert np.array_equal(flags_a, flags_b)
    assert np.array_equal(row_a, row_b)


def test_cli_without_a_field_is_not_rejected():
    """--field absent is () under multiple=True, not None: a plain run must
    still start (the guard in main used to be `is not None`)."""
    result = CliRunner().invoke(main, ["--help"])
    assert result.exit_code == 0, result.output
    text = " ".join(result.output.split())
    assert "--field" in text
    assert "more than once" in text, text
