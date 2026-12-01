# Copyright (c) 2025-2026 Tim Molteno (tim@elec.ac.nz)
"""The memory plan: row chunk and per-step estimates (:mod:`skarabina.memory`)."""
from types import SimpleNamespace

import pytest

from skarabina import memory

GB = 2**30
MEERKAT = dict(nrow=1_639_497, nchan=2511, ncorr=2)
STAGE0 = ["save", "autos", "uv-above", "nan", "clip", "spectral-window"]


def test_the_chunk_fills_the_budget_for_the_most_expensive_verb():
    result = memory.plan(STAGE0 + ["rflag"], 62 * GB, 12, **MEERKAT)
    assert result.limiting_step == "rflag"
    rows = result.row_chunk
    fits = memory.chunk_bytes("rflag", rows, 12, 2511, 2)
    assert fits <= memory.SAFETY * 62 * GB
    assert memory.chunk_bytes("rflag", rows + 1, 12, 2511, 2) > memory.SAFETY * 62 * GB - 1


def test_cheap_verbs_get_a_larger_chunk_than_the_flaggers():
    cheap = memory.plan(["nan", "clip"], 16 * GB, 12, **MEERKAT).row_chunk
    tfcrop = memory.plan(["nan", "tfcrop"], 16 * GB, 12, **MEERKAT).row_chunk
    rflag = memory.plan(["nan", "rflag"], 16 * GB, 12, **MEERKAT).row_chunk
    assert cheap > tfcrop > rflag


def test_the_chunk_scales_inversely_with_workers_and_visibilities_per_row():
    kw = dict(nrow=10**8)
    one = memory.plan(["tfcrop"], 64 * GB, 4, nchan=1024, ncorr=2, **kw).row_chunk
    more_workers = memory.plan(["tfcrop"], 64 * GB, 8, nchan=1024, ncorr=2, **kw).row_chunk
    wider = memory.plan(["tfcrop"], 64 * GB, 4, nchan=2048, ncorr=2, **kw).row_chunk
    assert more_workers == pytest.approx(one / 2, abs=1)
    assert wider == pytest.approx(one / 2, abs=1)


def test_the_chunk_leaves_no_worker_idle():
    result = memory.plan(["nan"], 512 * GB, 8, nrow=40_000, nchan=64, ncorr=2)
    assert result.row_chunk == 5000
    assert "workers" in result.limiting_step


def test_a_tiny_budget_gets_the_minimum_and_a_warning():
    result = memory.plan(["rflag"], 2 * GB, 64, nrow=10**7, nchan=4096, ncorr=4)
    assert result.row_chunk == memory.MIN_ROW_CHUNK
    assert any("--workers" in w for w in result.warnings)


def test_save_and_the_write_are_whole_table_steps():
    """Their estimate does not depend on the chunk, and is warned about."""
    small = memory.plan(STAGE0, 16 * GB, 12, write="write", **MEERKAT)
    large = memory.plan(STAGE0, 16 * GB, 12, write="write", row_chunk=50_000, **MEERKAT)
    whole = [line for line in small.lines if "whole table" in line]
    assert whole == [line for line in large.lines if "whole table" in line]
    assert any(w.startswith("save:") for w in small.warnings)      # ~20 GB > 16 GB
    assert any(w.startswith("write:") and "--write-changed-only" in w
               for w in small.warnings)


def test_writing_only_the_flags_or_an_averaged_ms_fits():
    flags_only = memory.plan(["nan"], 62 * GB, 12, write="write-flags", **MEERKAT)
    averaged = memory.plan(["nan"], 62 * GB, 12, write="write",
                           out_visibilities=1_639_497 * 2511 * 2 // 32, **MEERKAT)
    assert not flags_only.warnings and not averaged.warnings


def test_a_write_in_the_same_pass_costs_the_flaggers_room():
    """With the full write sharing the pass, its chunks and its buffered table
    are in memory while rflag runs, so the chunk must be smaller."""
    kw = dict(write="write", out_visibilities=1_639_497 * 2511 * 2 // 32, **MEERKAT)
    apart = memory.plan(STAGE0 + ["rflag"], 62 * GB, 12, **kw)
    together = memory.plan(STAGE0 + ["rflag"], 62 * GB, 12, concurrent_write=True, **kw)
    assert together.row_chunk < apart.row_chunk
    extra = memory.write_extra("write", MEERKAT["nrow"] * 2511 * 2,
                               kw["out_visibilities"])
    fits = memory.chunk_bytes("rflag", together.row_chunk, 12, 2511, 2, extra)
    assert fits + memory.TABLE_COST["write"] * kw["out_visibilities"] \
        <= memory.SAFETY * 62 * GB


def test_an_averaging_write_costs_more_than_a_plain_one():
    """The averaging step holds the input chunk it is reading while the
    averaged chunk is written, so the plan charges more for it."""
    plain = memory.write_extra("write", 1000, 1000)
    averaged = memory.write_extra("write", 1000, 100)
    assert averaged > plain
    assert memory.write_extra("write-flags", 1000, 1000) < plain
    assert memory.write_extra(None, 1000, 1000) == 0


def test_the_plan_says_which_backend_it_assumed(monkeypatch):
    from importlib import metadata

    monkeypatch.setenv("DASK_MS_BACKEND", "casacure")
    monkeypatch.setattr(metadata, "version", lambda _name: "3.8.9")
    streamed = memory.plan(["nan"], 62 * GB, 12, write="write", **MEERKAT)
    line = [ln for ln in streamed.lines if ln.strip().startswith("backend")]
    assert line and "casacure 3.8.9" in line[0] and "per-chunk" in line[0]

    monkeypatch.setattr(metadata, "version", lambda _name: "3.8.7")
    buffered = memory.plan(["nan"], 16 * GB, 12, write="write", **MEERKAT)
    line = [ln for ln in buffered.lines if ln.strip().startswith("backend")]
    assert line and "casacure 3.8.7" in line[0] and "buffered whole" in line[0]

    monkeypatch.setattr(memory, "on_casacure", lambda: False)
    plain = memory.plan(["nan"], 62 * GB, 12, **MEERKAT)
    line = [ln for ln in plain.lines if ln.strip().startswith("backend")]
    assert line and "python-casacore" in line[0]


def test_an_explicit_chunk_is_kept_and_checked():
    result = memory.plan(["rflag"], 8 * GB, 12, row_chunk=50_000, **MEERKAT)
    assert result.row_chunk == 50_000
    assert any("--row-chunk 50000" in w for w in result.warnings)


def test_fit_rows_raises_the_chunk_and_warns_with_the_levers():
    """skarabina#21: a planned chunk below one fit block is raised when the
    list has an auto-flagger, the estimates are printed at the raised chunk,
    and a raise that breaks the budget is warned about with the knobs that
    fix it -- not just announced."""
    kw = dict(nrow=10**7, nchan=4096, ncorr=4)
    planned = memory.plan(["rflag"], 8 * GB, 20, **kw)
    assert planned.row_chunk == memory.MIN_ROW_CHUNK
    raised = memory.plan(["rflag"], 8 * GB, 20, fit_rows=20_000, **kw)
    assert raised.row_chunk == 20_000
    assert raised.aligned_from == planned.row_chunk
    assert any("--fit-rows 20000 exceeds" in w and "--workers" in w
               for w in raised.warnings)
    # the too-small warning described the pre-raise chunk; the raise lifted
    # the chunk off the minimum, so it must not survive next to the new one
    assert not any("minimum chunk" in w for w in raised.warnings)
    # the printed estimate is the raised chunk's, not the planned one's
    line = [ln for ln in raised.lines if ln.strip().startswith("rflag")][0]
    expected = f"{memory.chunk_bytes('rflag', 20_000, 20, 4096, 4) / GB:7.1f}"
    assert expected in line, line


def test_fit_rows_rounds_the_chunk_down_to_whole_blocks():
    """Down-rounding stays inside the plan's budget, so it draws no warning."""
    kw = dict(nrow=10**8, nchan=1024, ncorr=2)
    planned = memory.plan(["tfcrop"], 64 * GB, 4, **kw)
    aligned = memory.plan(["tfcrop"], 64 * GB, 4, fit_rows=5_000, **kw)
    assert planned.row_chunk % 5_000 != 0
    assert aligned.row_chunk == planned.row_chunk // 5_000 * 5_000
    assert aligned.aligned_from == planned.row_chunk
    assert not aligned.warnings


def test_a_fit_block_raise_that_fits_is_not_warned():
    """A raise inside the budget only moves the chunk (the idle-worker cap
    here); the plan says which chunk it chose and nothing more."""
    result = memory.plan(["nan"], 512 * GB, 8, nrow=40_000, nchan=64, ncorr=2,
                         fit_rows=20_000)
    assert result.aligned_from == 5000
    assert result.row_chunk == 20_000
    assert not result.warnings


def test_available_memory_is_positive():
    assert memory.available_memory() > 0


def test_a_cgroup_limit_caps_available_memory(monkeypatch):
    monkeypatch.setattr(memory, "_cgroup_limit", lambda: 3 * GB)
    assert memory.available_memory() <= 3 * GB


def test_effective_workers():
    assert memory.effective_workers(3) == 3
    assert memory.effective_workers(0) >= 1


def _opts(path, **kw):
    base = dict(ms=path, row_chunk=None, memory_limit_gb=0.0, workers=2, msout=None,
                apply=False, write_changed_only=False, optimize=False, barber=False,
                frequency_average_factor=None, time_average_factor=None,
                fit_rows=0)
    base.update(kw)
    return SimpleNamespace(**base)


def test_cli_plans_the_chunk_from_the_flag_list(tmp_path, capsys):
    from ms_fixture import make_synthetic_ms

    from skarabina import flag_ops
    from skarabina.main import _row_chunk, _write_mode

    path = str(tmp_path / "m.ms")
    make_synthetic_ms(path, nchan=16, nrow=40, ncorr=2)
    ops = flag_ops.parse(["nan, rflag"])
    assert _row_chunk(_opts(path, row_chunk=123, memory_limit_gb=4), ops) == 123
    # 40 rows over 2 workers: the idle-worker cap wins over a 4 GB budget.
    assert _row_chunk(_opts(path, memory_limit_gb=4), ops) == memory.MIN_ROW_CHUNK
    out = capsys.readouterr().out
    assert "Memory plan" in out and "rflag" in out and "--memory-limit-GB" in out

    assert _write_mode(_opts(path)) is None
    assert _write_mode(_opts(path, msout="o.ms")) == "write"
    assert _write_mode(_opts(path, msout="o.ms", write_changed_only=True)) == "write-flags"
    assert _write_mode(_opts(path, msout="o.ms", write_changed_only=True,
                             frequency_average_factor=4)) == "write"
    assert _write_mode(_opts(path, apply=True)) == "write-flags"


def test_ms_shape(tmp_path):
    from ms_fixture import make_synthetic_ms

    from skarabina.dask_ms import ms_shape

    path = str(tmp_path / "m.ms")
    make_synthetic_ms(path, nchan=16, nrow=40, ncorr=2)
    assert ms_shape(path) == (40, 16, 2)


def test_a_streaming_backend_has_no_whole_table_steps():
    """casacure after 3.8.7 (and python-casacore) write a new table chunk by
    chunk: save and the write are per-chunk costs, nothing is reserved, and an
    11 GB full write draws no warning."""
    kw = dict(MEERKAT, out_visibilities=MEERKAT["nrow"] * MEERKAT["nchan"] * MEERKAT["ncorr"])
    buffered = memory.plan(["save"] + STAGE0, 16 * GB, 12, write="write",
                           concurrent_write=True, **kw)
    streamed = memory.plan(["save"] + STAGE0, 16 * GB, 12, write="write",
                           concurrent_write=True, streamed_writes=True, **kw)
    assert buffered.warnings and not streamed.warnings
    assert not [line for line in streamed.lines if "whole table" in line]
    assert any("save" in line and "streamed per chunk" in line for line in streamed.lines)
    assert streamed.row_chunk >= buffered.row_chunk


def test_writes_stream_follows_the_backend(monkeypatch):
    from importlib import metadata
    monkeypatch.setattr(memory, "on_casacure", lambda: False)
    assert memory.writes_stream()               # python-casacore
    monkeypatch.setattr(memory, "on_casacure", lambda: True)
    for installed, streams in (("3.8.7", False), ("3.8.8", True), ("3.9.0", True)):
        monkeypatch.setattr(metadata, "version", lambda _name, v=installed: v)
        assert memory.writes_stream() is streams, installed
