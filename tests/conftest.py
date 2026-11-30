# Copyright (c) 2025-2026 Tim Molteno (tim@elec.ac.nz)
"""The suite runs on casacure, in every import order.

Importing ``skarabina`` installs the backend default
(``DASK_MS_BACKEND=casacure``), and importing ``daskms`` activates the
``casacore`` -> ``casacure`` alias right here — at session start, before any
test module imports ``casacore`` directly (the fixtures do, some before they
touch skarabina at all).  python-casacore is not used (it does not work on
arm64) and need not be installed.
"""

import skarabina  # noqa: F401
import daskms  # noqa: F401

# Raise the file-descriptor soft limit to the hard limit for this session.
#
# The suite opens thousands of distinct table paths (every test builds its
# own MS), and the backend holds a `table.lock` fd per path for the life of
# the process; a full run's high-water is ~3 000 fds, which dies with
# "OSError: [Errno 24] Too many open files" at the default soft limit of
# 1024 (the hard limit is 1024*1024 on a typical host, so the raise is
# always available there).  Measured 2026-10-10; the per-path fd lifetime
# itself is a backend matter (see doc/CHANGES.md) -- a production run is
# one process over one MS and holds a bounded number either way.
import resource

try:
    _soft, _hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if _soft < _hard:
        resource.setrlimit(resource.RLIMIT_NOFILE, (_hard, _hard))
except (OSError, ValueError):
    pass  # a host that caps the hard limit keeps today's behaviour


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _fit_rows_per_chunk():
    """Library-level tests cut tiny chunks on purpose (chunk mechanics, spill
    files, read counts), so the fit block (``skarabina.dask_ms.FIT_ROWS``,
    issue #13) defaults to 0 = per chunk here and is restored afterwards.
    tests/test_fit_rows.py exercises the real default through the CLI."""
    from skarabina import dask_ms

    saved = dask_ms.FIT_ROWS
    dask_ms.FIT_ROWS = 0
    yield
    dask_ms.FIT_ROWS = saved


# Read counting shared by test_single_pass (the once-per-column
# invariant) and test_field_scope (the blocks a --field scope skips,
# skarabina#18): in-process dask-ms reads plus the flag program's
# child-process reads.
import collections  # noqa: E402


class _RunsAndChildren(collections.Counter):
    """In-process dask-ms reads plus the flag program's child-process reads."""

    def __init__(self, children):
        super().__init__()
        self.children = children

    def __getitem__(self, key):
        return super().__getitem__(key) + self.children.get(key, 0)


@pytest.fixture
def column_reads(monkeypatch):
    import daskms.reads as reads
    from skarabina import flag_program

    counts = _RunsAndChildren(flag_program.CHILD_READ_BYTES)
    flag_program.CHILD_READ_BYTES.clear()
    original = reads.ndarray_getcol

    def counting(row_runs, table_future, column, result, dtype):
        out = original(row_runs, table_future, column, result, dtype)
        # Counter.update, not counts[column] += ...: __getitem__ adds the
        # children's bytes, and it must not feed back into the stored value.
        counts.update({column: result.nbytes})
        return out

    monkeypatch.setattr(reads, "ndarray_getcol", counting)
    return counts
