# Copyright (c) 2025-2026 Tim Molteno (tim@elec.ac.nz)
"""``--io-threads`` sizes dask-ms's per-table I/O pool (dask-ms#2).

Every ``getcol`` and ``putcol`` of a table runs on one pool per table, so the
run's pool size decides whether its reads and writes are one thread wide.  The
value reaches dask-ms as ``DASKMS_IO_THREADS``, which the executor reads when
it is first constructed -- so these tests assert the environment the CLI
leaves behind, and dask-ms's own ``test_executor_io_threads`` asserts the pool
size that produces.
"""
import os
from types import SimpleNamespace

from click.testing import CliRunner

from skarabina.main import _configure_io_threads, main


def _opts(io_threads=0):
    return SimpleNamespace(io_threads=io_threads)


def test_auto_is_capped_at_four(monkeypatch):
    """0 = auto: min(workers, 4) -- 4 measured 2x end to end, 8 was slower
    and cost 46 GiB, because memory scales with the chunks in flight."""
    for workers, expected in ((20, "4"), (2, "2"), (1, "1")):
        monkeypatch.delenv("DASKMS_IO_THREADS", raising=False)
        _configure_io_threads(_opts(), workers)
        assert os.environ["DASKMS_IO_THREADS"] == expected, workers


def test_explicit_thread_count_wins(monkeypatch):
    monkeypatch.delenv("DASKMS_IO_THREADS", raising=False)
    _configure_io_threads(_opts(8), 2)
    assert os.environ["DASKMS_IO_THREADS"] == "8"


def test_an_environment_value_survives_the_auto_default(monkeypatch):
    monkeypatch.setenv("DASKMS_IO_THREADS", "6")
    _configure_io_threads(_opts(), 20)
    assert os.environ["DASKMS_IO_THREADS"] == "6"


def test_io_threads_is_a_cli_option():
    result = CliRunner().invoke(main, ["--help"])
    assert result.exit_code == 0, result.output
    assert "--io-threads" in result.output
