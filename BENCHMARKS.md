# Skarabina benchmarks

Local timing measurements of skarabina.  The harness that produces them is
`bench/` (see [AGENTS.md](AGENTS.md) for how to run it); each section records
the host, date, backend and workload with its numbers, because a timing without
those is not comparable to anything.

Transcribe a new measurement here when a change claims to make flagging faster,
and keep `bench/meerkat-flags.yml` in step with the `flag-average` step of
`../meerkat_imaging/white-belt-0-flagging.yml`.

---

## The averaging write's charge at a full house (skarabina#20), 2026-12-01/02

**Why** — the day after the #17 fix shipped (1.0.32), the same stage-0
flag-and-average was killed the same way on the same host: spark (DGX,
121 GiB + 16 swap, earlyoom SIGTERM at 2 % available), 4096-channel MS
(5 850 510 rows x 4096 x 4, 5 711 430 kept), 72 GB budget, 20 workers,
factor 8.  The plan charged 12.5 B per input visibility in flight (worst
verb 4 + write 4.5 + averaging 4) and chose 14 968 rows, raised to 20 000 by
the fit-block alignment (#21); the main process reached **113.8 GiB
(116 582 MiB) — 18.7 B/vis over 20 x 20 000 x 16 384** — and was killed at
43 % progress after 23 min.  The same command had passed that morning with
earlyoom's lowest reading at 43 % available: a partial house (about 12 of 20
slots in flight).

**Derivation** — the only measurements where every slot filled are the two
killed runs: #17 at 19.1–19.2 B/vis (pre-#17-fix code, whose float64
averaging temporaries are gone) and #20 at 18.7 B/vis (post-fix).  The
per-verb constants were all fitted from bench/mem_recal.py runs on a few
workers whose reads were I/O-bound — a partial house — so the averaging
increment (3.0–4.3 B/vis at 4 workers) priced three slots' overlap, not
twenty's.  The step's raw columns put a hard floor on the charge: DATA 8 +
WEIGHT_SPECTRUM 4 + SIGMA_SPECTRUM 4 + FLAG 1 = 17 B/vis at MeerKAT's
complex64, before any temporary — above the 12.5 the plan charged.

**Change** — `CONCURRENT_AVERAGING_COST` 4 → 11, making the worst
stage-0-with-averaging-write step plan at 19.5 B/vis: at or above both
full-house measurements, and above the raw-column floor.  On the partial-house
shapes the old fits came from this over-plans (the chunk shrinks where the
memory charge binds; at 80 GB on scan 1 the idle-worker cap still binds and
the chunk is unchanged).  Re-fit from a full-house rig, not a partial one,
if a change moves this step — see the note at the end.

**Projection** — the exact #20 command under the new plan (spark,
casacure 3.8.45, dask-ms-2 0.2.38; plan printed 2026-12-01):

| plan | chunk | model worst step | projected full house |
|---|---|---|---|
| 1.0.32 (old charge, fit raise) | 14 968 → 20 000 | 76.8 GiB @ 20000 | 113.8 GiB measured, killed |
| patched (charge 19.5, no raise — no autoflagger in the list) | 9 595 | 57.6 GiB | ~56 GiB @ 18.7 B/vis |

The no-raise line is #21's conditional: the #20 flag list has no
rflag/tfcrop, so the chunk stays at the planned size.  (The first patched
run exposed the second alignment site: `DaskMS.__init__` re-aligned the
9 595-row chunk to the global 20 000 fit block and printed
`Row chunk: 20000 rows`; fixed by passing the same conditional `fit_rows`
down to the constructor.)

**Validation** — the run was re-launched on spark gated on the host being
free (the production pipeline's own stage-0 was on the MS when the patched
run was due); the sampler reports max RSS of the main process every 5 s:

| run | chunk | peak RSS (main) | outcome |
|---|---|---|---|
| 1.0.32, 2026-12-01 (#20) | 20 000 | 113.8 GiB | killed by earlyoom at 43 % |
| patched, 2026-12-02, spark 00:06, load ~1 | 9 595 | **24.8 GiB** (25 994 548 KiB, the main process plus its 20 forked helpers, 5 s samples) | exit 0 in 1731 s |

The patched run was a partial house again — 8.5 B/vis measured against the
19.5 charged (the plan's model is the full house the two killed runs
realized, so it held with ~3x headroom rather than landing on the limit).
The full-house charge stays fitted to the killed runs until the controlled
rig below exists.

**Still wanted** — a controlled full-house measurement of the averaging
write: an MS that fits in the page cache (reads never stall, every worker
holds a chunk through the write), sweep `--workers`, fit the total charge
per input visibility in flight.  bench/mem_recal.py's harness shape (a few
workers on a spinning-disk-resident MS) measures the partial house that
under-fit this constant in the first place.

---

## The averaging write's working set (skarabina#17), 2026-11-26

**Why** — the NGC 7541 stage-0 `flag-average` run (master MS 2 151 072 rows x
4096 chan x 4 corr, 534 GB) was planned at `memory-limit-GB 108`: a 22 518-row
chunk, aligned to 20 000 by `--fit-rows`, worst step 86.4 GB.  It reached
**117 GiB RSS** on spark (121 GiB, 20 workers) and earlyoom killed it
(2026-11-17).  117 GiB over 20 workers x 20 000 rows x 16 384 vis is 19.1 B
per input visibility in flight, where the plan charges 12.5 (worst verb 4 +
write 4.5 + averaging 4).

**Reproduction** (moist, casacure 3.8.45, dask-ms-2 0.2.37 editable; a
synthetic 24 000 x 4096 x 4 MS with the master's column set,
`.bench/scratch/issue17/shape24k.ms`; `bench/mem_recal.py --workers 4
--frequency-average-factor 8 --fit-rows 0`, stage-0 flag list; medians of 3
where given):

| case | chunk | peak MiB | plan/measured |
|---|---|---|---|
| stage-0 list, no write | 500-4000 | 809-1568 | 0.98-1.78 |
| + full write | 500-4000 | 1225-2674 | 0.84-1.17 |
| + full write, x8 average | 500 / 1000 / 2000 | 2170 / 2511 / 3188 | **0.66 / 0.57 / 0.64** |

Only the averaging write misses, by ~1.6x.  Its increment over the same run
without averaging was ~11 B per input visibility in flight, against the 4 the
plan charges -- a constant fitted at factor 32 on 2511x2 (scan 1), where the
averaging step's per-input-visibility costs are four times smaller.

**Cause** — `_flag_aware_average` counted the unflagged samples into a
chunk-sized float64 array, summed a chunk-sized float64 `ones_like` just to
learn the bin size, and divided complex64 sums by the float64 count, so the
averaged DATA column came out complex128 (twice the output blocks, plus a
cast in the write).  Fix: float32 counts, the bin size from the caller (every
bin holds exactly `factor` samples; the frequency tail holds `n_rem`), and
the DATA mean cast back to the input dtype.  Averaged output vs 1.0.27:
FLAG / FLAG_ROW / WEIGHT_SPECTRUM / SIGMA_SPECTRUM bit-identical, DATA within
1 ulp of complex64.

**After the fix** (same harness, medians of 3):

| case | chunk | peak MiB | increment over write | plan/measured |
|---|---|---|---|---|
| write, no average | 1000 / 2000 | 1367 / 1789 | -- | 1.05 / 0.86 |
| write, x8 average | 1000 / 2000 | 1601 / 2357 | 3.6 / 4.3 B/vis | 0.90 / 0.87 |
| write, x32 average | 1000 / 2000 | 1564 / 2240 | 3.0 / 4.1 B/vis | 0.92 / 0.91 |

The x8 peaks fell by a third and the increment is now factor-independent --
it is the transients' overlap, not the output blocks -- so
`CONCURRENT_AVERAGING_COST = 4` stands and the plan brackets the medians
within the usual 0.85-1.15.  A 79-chan x 2-corr control (synth.ms, chunk
12 000) shows no measurable averaging increment either way (444 vs 459 MiB),
as before.

**End-to-end** — the exact failing command (same MS, flag list, 108 GB
budget, 20 workers; the plan picks 22 518 rows, aligned to 20 000) rerun on
spark 2026-11-26, RSS sampled every 5 s (VmHWM is the peak):

| stack | peak RSS | outcome |
|---|---|---|
| fixed skarabina (this change), casacure 3.8.45 / dask 2026.11.0 / dask-ms-2 0.2.37 | **14.5 GiB** | completed, 22 min |
| skarabina 1.0.27, same dependency versions | 17.6 GiB | completed |
| the original `ghcr.io/tmolteno/skarabina:1.0.27` image (casacure 3.8.41, dask 2026.8.0, dask-ms-2 0.2.36, apptainer) | 16.8 GiB | completed |

Two things follow.  The fix cuts the end-to-end peak ~18 % (17.6 -> 14.5 GiB
against its own control).  And the 117 GiB event did not reproduce under ANY
stack today: the pass is I/O-bound (~534 GB in 22-30 min), so only ~3 of the
20 chunk slots are ever in flight (~5.5 GB per 20 000-row x 4096 x 4 chunk in
the averaging write); 117 GiB is 19.1 B/vis with ALL 20 slots full, which is
what a host serving 20 concurrent chunk reads at speed produces -- the
conditions of the original night (the pipeline's `master-info` analyze step
reads the MS just before `flag-average`, warming the cache).  The plan's
`workers x row_chunk` model is exactly that worst case, which is why the
per-visibility charge has to be right: at the pre-fix 19.1 B/vis a full house
is 117 GiB (over the 108 GB budget, killed); at the post-fix ~15 B/vis it is
~91 GiB (inside it).  The fix restores the budget's guarantee for the day the
I/O is fast again; the 64 GB workaround in meerkat_imaging can be dropped
once a release carries it.

---

## The auto-flaggers in worker processes (the flag program), 2026-10-10

**Why** — the rflag/tfcrop blocks are hundreds of medium-size numpy calls, and
the Python-level dispatch of each holds the GIL, so the threaded scheduler
dask runs them in cannot use more than a couple of cores no matter how many
workers there are.  `py-spy --gil` on a 4-worker run: ~58 % of the GIL-held
time is `numpy`'s `_wrapfunc` alone, 16 % `ndarray_putcol`.  The worker-count
sweep below is the same flag list at 1/2/4/8 `--workers`: wall time stops
improving beyond two workers and *regresses* at eight (on 37 % more CPU) —
convoy effects, not a lack of work.

**Change** — `skarabina/flag_program.py`: the verbs that are a pure function
of their block record into a *program*, and the auto-flaggers execute it per
row block in forked worker processes that read their own rows of the
visibility column through casacure and return the flags through shared
memory (one bit per visibility, no disk spill, no pickled payloads).  DATA is
still read exactly once for a flags-only write; a full `--msout` write reads
it a second time for its own column.  `SKARABINA_FLAG_POOL=0` restores the
lazy in-process path (tests assert the two write identical flags).

**Method** — the stage-0 list plus `rflag` over `.bench/data/synth.ms`
(430 000 rows x 79 channels x 2 correlations, 1.16 GiB), `--write-changed-only`,
`--summary`, A/B with `SKARABINA_FLAG_POOL` on the same build
(skarabina 1.0.18 + the change, casacure 3.8.31).  Host moist (Intel Core
Ultra 7 258V, 8 cores, 30.8 GiB) — a laptop-class chip whose memory bandwidth
saturates before its cores; **load 0.6-1.0 for the table below** (a background
job burst to 4-5 later in the day: under that load the 8 default workers
oversubscribe the ~4 free cores and the pool's edge shrinks to nothing — cap
`--workers` to the cores you actually have, which is what the threaded path
effectively did for free).

| path | wall (s) | CPU | parent peak RSS | rflag pass alone |
|---|---|---|---|---|
| threads (`SKARABINA_FLAG_POOL=0`) | 9.10-9.16 | ~305 % | 2.99-3.06 GiB | ~6.5 s |
| flag program (default) | 6.96-7.13 | ~425 % | 447 MiB | 4.8-5.0 s |

The same run's worker sweep, timed on the program's own pass
(`program.run`) with the row chunk set to keep every worker busy:

| workers | program.run (s) |
|---|---|
| 2 | 9.9 |
| 4 | 5.9 |
| 8 | 5.0 |

2 → 4 workers is near-linear; 4 → 8 is bandwidth-bound *on this host* — a
server part (the 12-core schmalzburg, the pipeline's DGX) has the bandwidth to
keep scaling where this does not.  The threaded path's best case, for
comparison, was 8.3 s at four workers and 9.1 s at eight.

Raw runs: `bench/results/baseline-casacure31.json` (before, threaded),
`bench/results/pool-casacure31.json` (after; the per-op numbers there were
taken under bursty load — quote the table above, not that file's seq row).

**Why** — handover §3.1.  `CONCURRENT_WRITE_COST["write"]` (8 B per input
visibility) was measured while casacure buffered a whole written table, and the
plan charged a write's cost per *input* visibility whether or not averaging
shrank the output.  With 3.8.9's in-place writes those constants needed
re-measuring: the same day's canonical 15-scan run planned 46.4 GB and peaked
at 27.9 GB, 1.66x over.

**Method** — `bench/mem_recal.py`, new here.  One skarabina process per case
over `.bench/scan1.ms` (143 716 rows x 2511 channels x 2 correlations) with the
stage-0 list, or a single verb, at a fixed `--row-chunk`; the child's true peak
comes from `wait4`'s rusage and is printed beside the plan's own estimate for
that same run.  Peak RSS varies run to run, so every case was repeated 2-3
times and the median is quoted; the `plan` columns are what
`skarabina.memory` said for that configuration, before and after the refit.

Host schmalzburg (12 cores, 62 GiB), casacure 3.8.9, **load 5-13 throughout**
(a shared box -- most of the spread below is that), skarabina 1.0.10 plus the
refit.  `runs` is the number of skarabina runs behind each row.

| case | rows/chunk | workers | runs | peak min | median | max | plan before | ratio | plan after | ratio |
|---|---|---|---|---|---|---|---|---|---|---|
| verbs, no write | 5 000 | 12 | 3 | 2 020 | 2 122 | 2 161 | 1 638 | 0.77 | 1 638 | 0.77 |
| verbs, no write | 12 000 | 12 | 5 | 1 672 | 2 384 | 2 728 | 3 277 | 1.37 | 3 277 | 1.37 |
| verbs, no write | 40 000 | 12 | 3 | 4 562 | 4 997 | 5 310 | 9 728 | 1.95 | 9 728 | 1.95 |
| verbs, no write | 12 000 | 6 | 2 | 2 158 | 2 242 | 2 327 | 1 843 | 0.82 | 1 843 | 0.82 |
| verbs + flags write | 5 000 | 12 | 1 | 2 032 | 2 032 | 2 032 | 1 946 | 0.96 | 1 843 | 0.91 |
| verbs + flags write | 12 000 | 12 | 3 | 2 297 | 2 397 | 2 469 | 3 994 | 1.67 | 3 584 | 1.50 |
| verbs + flags write | 40 000 | 12 | 1 | 4 950 | 4 950 | 4 950 | 11 981 | 2.42 | 10 854 | 2.19 |
| verbs + full write | 5 000 | 12 | 4 | 2 938 | 2 975 | 3 078 | 3 994 | 1.34 | 2 970 | 1.00 |
| verbs + full write | 12 000 | 12 | 4 | 3 823 | 4 118 | 4 584 | 8 806 | 2.14 | 6 349 | 1.54 |
| verbs + full write | 40 000 | 12 | 3 | 6 862 | 7 594 | 8 447 | 28 058 | 3.69 | 20 070 | 2.64 |
| verbs + full write | 5 000 | 6 | 2 | 2 526 | 2 571 | 2 615 | 2 253 | 0.88 | 1 741 | 0.68 |
| verbs + full write | 12 000 | 6 | 2 | 3 591 | 4 148 | 4 705 | 4 608 | 1.11 | 3 482 | 0.84 |
| verbs + 32x average + full write | 5 000 | 12 | 4 | 3 336 | 3 704 | 4 141 | 3 994 | 1.08 | 4 096 | 1.11 |
| verbs + 32x average + full write | 12 000 | 12 | 4 | 5 612 | 6 919 | 8 538 | 8 806 | 1.27 | 9 114 | 1.32 |
| verbs + 32x average + full write | 40 000 | 12 | 3 | 9 072 | 10 072 | 13 065 | 28 058 | 2.79 | 29 286 | 2.91 |
| verbs + 32x average + full write | 12 000 | 6 | 2 | 5 403 | 5 686 | 5 970 | 4 608 | 0.81 | 4 813 | 0.85 |
| `save:imported` alone | 5 000 | 12 | 1 | 705 | 705 | 705 | 819 | 1.16 | 819 | 1.16 |
| `save:imported` alone | 12 000 | 12 | 5 | 775 | 805 | 855 | 1 229 | 1.53 | 819 | 1.02 |
| `save:imported` alone | 40 000 | 12 | 1 | 1 213 | 1 213 | 1 213 | 2 765 | 2.28 | 1 638 | 1.35 |

Peaks and plans in MiB.

### What the refit changed

| constant | was | now | why |
|---|---|---|---|
| `CONCURRENT_WRITE_COST["write"]` | 8 | 4.5 | the measured increment over the same run without a write is 5.7-9.3 B per input visibility in flight at 5 000 rows and 5.9-10.4 at 40 000, but only 5.2-5.9 at 12 000; 8 fitted the shape it was measured on |
| `CONCURRENT_AVERAGING_COST` | — (the write's 8 covered it) | 4 | an averaging write costs 3.0-6.6 B/vis in flight *more* than an un-averaged one: the averaging step holds the input chunk it reads while the averaged chunk is written.  Charged only when the output is smaller than the input |
| `CONCURRENT_WRITE_COST["write-flags"]` | 1 | 0.5 | a flags-only write measured at or slightly below the flagging pass alone |
| `CHUNK_COST["read"]` | 1 | 0.5 | `save:imported` alone is that read: 1 229 MiB planned, 805 measured |
| `save:`'s streamed chunk | 20 000 rows x 3 B/vis | unchanged | checked on scan 1 with `save:` alone: 800 MiB planned, 805 MiB measured |

The plan now also prints the backend it assumed, so a peak can be read against
the constants that were in force:

```
Memory plan: limit (available RAM) 52.4 GB, 12 workers, 143716 rows x 2511 chan x 2 corr; row chunk 11977 rows, set by 12 workers over 143716 rows
  backend          casacure 3.8.9 (>3.8.7): each write is a per-chunk step
  read                 5.9 GB  per chunk, with the write in the same pass
  nan                  8.9 GB  per chunk, with the write in the same pass
```

### Reading the result

- **The five runs §3.1 names are now bracketed.**  Against the *worst* run
  measured for each configuration, the plan after the refit is 0.97-1.07 for
  the full write at 5 000 rows (2 970 vs 3 078), the full write at 12 000
  (6 349 vs 4 584 -- 1.39, the one that misses), the averaged write at 5 000
  (4 096 vs 4 141), at 12 000 (9 114 vs 8 538) and `save:` alone (819 vs 855).
  Against the medians those are 1.00, 1.54, 1.11, 1.32 and 1.02.  Three of the
  five sit within 5 % *below* the worst observed run; the run-to-run spread
  (up to ±50 % on the averaged 12 000-row case: 5 612-8 538 MiB in one sitting)
  is wider than the ±25 % the refit was asked to hit, so the constants are
  calibrated to the medians and `SAFETY`'s 20 % covers the rest.
- **Over-prediction is now the main error, and it grows with the chunk**: 1.5x
  at 12 000 rows, 2.6-2.9x at 40 000.  The measured peak grows *sublinearly*
  with the chunk (2 384 MiB at 12 000 rows, 4 997 at 40 000 for the same list),
  which a `workers x row_chunk x bytes_per_visibility` form cannot represent;
  capping the count of resident chunks at `ceil(nrow / row_chunk)` makes it
  worse (the 40 000-row runs then plan *below* what they measure: 4 chunks'
  worth is not what a run holds).  A per-chunk term alongside the per-worker
  one is what would fit both, and is not in yet.
- **The worker scaling the model assumes is wrong for these verbs.**  Halving
  `--workers` (12 -> 6) at 12 000 rows cut the peak's increment over the base
  by 7-30 % where the model expects 50 % (2 384 -> 2 242 MiB with no write,
  4 412 -> 4 148 with a full write, 6 919 -> 5 686 with an averaging write).
  That is why the plan under-predicts the 6-worker rows above (0.68-0.85) and
  why `--workers` is not the memory lever the constants imply.
- **This does not fix the canonical run's over-prediction.**  On the master MS
  (1 622 478 rows, 32x average, 12 workers) the plan still says 46.4 GB against
  the 27.9 GB measured -- the same 1.66x as before, with a slightly smaller
  chunk (65 425 rows against 68 151).  Its chunk is memory-limit-driven, and at
  that size the measured cost per visibility is roughly half what the 12 000-row
  scan-1 runs show, which is the same sublinearity as above.  Treat the plan as
  an upper bound there, not a prediction.
- The suite is unaffected: 457 tests pass under casacure, with the same 5
  `test_write_changed_only.py` failures handover §3.4 lists.

---

## Flagging the bandpass calibrator on schmalzburg, 2026-09-26

**Why** — the list of 2026-09-24 re-measured on the desktop with the current
stack: skarabina 1.0.10 (whose `rflag` was reworked in `7d1433a`) and casacure
3.8.9 (editable build of `../casacure`: tables grow in place on write).

**Workload** — `.bench/data/bpcal.ms`, the same copy of the real MeerKAT L-band
bandpass-calibrator MS the 2026-09-24 section used: 429,257 rows, 79 channels
(6,687.5 kHz each, 901.0–1420.9 MHz), 2 correlations, one field
(`J0408-6545`), 1.56 GiB, 67,822,606 visibilities, 227 integrations at 8 s
cadence.  It arrives **71.21 % flagged** (48,296,656 visibilities, 158,528 rows
or 36.93 % row-flagged).  No averaging, so the run sees the data as they
arrived.  (A second copy of this MS — the pipeline's 2026-09-24
`bpcal_mergA_tim_fast_ave.ms` — arrives only 62.91 % flagged; the bench keeps
the 71.21 % copy so these tables stay comparable.)

**Flag list** — unchanged from 2026-09-24 (`meerkat-flags.yml`, the stage-0
sequence plus the `rflag` verb): `save:imported, autos, uv-above 8000, nan,
clip 0 100, spectral-window (spectral-flags-L.yml), rflag`.

**Host** — schmalzburg: AMD Ryzen 5 5600G, 12 cores, 62.2 GiB RAM, NVMe;
skarabina 1.0.10 (git `8c918ea`), Python 3.13.5, numpy 2.5.0, dask 2024.10.0,
dask-ms 0.2.32, casacure 3.8.9.  Single measurement, load 1.18 at the start and
2.85 at the end.

**Command**

```
python bench/flag_timing.py --ms .bench/data/bpcal.ms --mode both \
    --tag bpcal-casacure-389
```

### Results

| mode | operation(s) | wall (s) | peak RSS (MiB) | flags reported | rc |
|---|---|---|---|---|---|
| seq | all 7, one process | 13.2 | 3060 | 71.88% | 0 |
| per-op | `save:imported` | 1.6 | 318 | 71.21% | 0 |
| per-op | `autos` | 1.4 | 336 | 71.21% | 0 |
| per-op | `uv-above 8000` | 1.2 | 291 | 71.21% | 0 |
| per-op | `nan` | 1.6 | 560 | 71.21% | 0 |
| per-op | `clip 0 100` | 1.6 | 684 | 71.21% | 0 |
| per-op | `spectral-window` (L band) | 1.4 | 400 | 71.21% | 0 |
| per-op | `rflag` (CASA defaults) | 12.2 | 2786 | 71.88% | 0 |

### Reading the result

- **The pass costs 13 s here against 957 s on `echo`** (2026-09-24), and the
  shape of the cost is the same: `rflag` is 12.2 s of the 13.2 s (92 %), the
  other six operations 1.2–1.6 s each.  Host, skarabina and casacure all
  changed, so read the ~72× as a stack difference, not a code gain.
- **Part of the `rflag` gain is that it now does less work.**  On this same
  input skarabina 1.0.5 flagged *everything* — 19.5 M visibilities, ending at
  100.00 % — where 1.0.10 flags **452,236 visibilities, 0.67 % of all**, ending
  at 71.88 %: it adds no row flags at all (158,528 rows before and after) and
  leaves 28.12 % of the visibilities unflagged.  The old run also emitted
  `RuntimeWarning: All-NaN slice encountered` for every window whose samples
  were already flagged; this one emits none.  Same MS, same CASA-default
  parameters, so the outcome changed with the code — the neighbour-median
  rework (`7d1433a`) and the fixes between 1.0.5 and 1.0.10 — and it no longer
  shows the coarse-grid collapse `doc/NEW_FLAGGING.md` §10.5 warns about.
  Which change did it is not isolated here: 1.0.5 was not run on this host.
- The six stage-0 operations still change nothing on this MS: each ends at the
  input's own 71.21 % (48,296,656 / 67,822,606), because `uv-above 8000` cannot
  fire (the longest baseline is 7,652.7 m) and the others' hits are already
  covered by the imported flags.
- The seven isolated runs sum to 21.0 s against the 13.2 s single-process
  total: each per-op process reads the MS again, and `save:imported`'s 1.6 s is
  that floor (read 1.56 GiB of MS, write the flag columns back).  7 × ~1.5 s of
  it dwarfs the flagging arithmetic itself.
- The write is `--write-changed-only`: the run reports `13 block(s) shared with
  the input, 20 copied or written`.  The bench restored owner-write on the
  input's blocks before 7 of the 8 runs (the first, seq, ran on the fresh
  copy) — see the issue section at the end.
- Peak RSS is 3.0 GiB for the pass, 2.8 GiB of it inside `rflag` (whose plan
  asks 5.3 GB per chunk), against 2.6 GiB on the laptop.
- Do not set this table against the 2026-09-24/25 ones without care: those are
  the `echo` laptop (8-core i5-8365U, SATA, 15.4 GiB), skarabina 1.0.5 and a
  locally built casacure.  The 2026-09-25 section's own warning applies — the
  same code ran ~1.3× slower on `echo` a day later, which is larger than most
  of the effects being measured.

---

## The canonical pipeline run on the master MS, 2026-09-26

**Why** — AGENTS.md's canonical end-to-end command, recorded here for the first
time over the full scan list (the rows in AGENTS.md are the *scan-1* input,
11× smaller) and the first with casacure's in-place writes.

**Workload** — `../meerkat_imaging/ms-orig/mergA_tim.ms`, the 124 GiB master
MS, scans `1,12,14,19,21,28,29,33,41,43,53,54,56,58,63`: 1,622,478 of its
1,639,497 rows, flagged and 32× frequency-averaged into `bench_ave.ms`.  The
flag list is the recipe's stage-0 list without `rflag` (the autoflag step the
recipe runs separately).

**Host** — schmalzburg as above, skarabina 1.0.10 (git `8c918ea`), casacure
3.8.9.  Load 0.87 at the start (a quiet box, unusually) and 6.07 when the run
ended, which is the run's own 12 workers.

**Command** — run from `../meerkat_imaging`:

```
DASK_MS_BACKEND=casacure /usr/bin/time -v \
  /home/tim/github/skarabina/.venv/bin/skarabina --ms ms-orig/mergA_tim.ms \
  --scan 1,12,14,19,21,28,29,33,41,43,53,54,56,58,63 \
  --summary --time-average-factor 1 --frequency-average-factor 32 --clobber \
  --flag save:imported --flag autos --flag "uv-above 2500" --flag nan \
  --flag "clip 0 100" --flag "spectral-window spectral-flags-L.yml" \
  --field-of-view 3.3deg --msout bench_ave.ms
```

### Results

| quantity | value |
|---|---|
| wall | **4:15.80** (255.8 s) |
| user / sys | 689.5 s / 413.8 s (431 % CPU) |
| peak RSS | **27.9 GB** |
| output | 1,622,478 rows, 79 channels, 2 correlations, 4.2 GB |
| input read | 133 GB — one pass over the 124 GiB input |
| exit status | 0 |

Checks: every selected scan keeps its row count and its TIME, ANTENNA1/2, UVW,
INTERVAL, EXPOSURE and FIELD_ID values; the output holds exactly the 15
requested scans; `SPECTRAL_WINDOW` is rewritten for 79 channels and the missing
`SOURCE` keyword copied.

### Reading the result

- 431 % CPU over 255.8 s means the pass is not CPU-saturated even here: it
  reads 133 GB — one pass, as designed — so it is partly I/O-bound.
- **The memory plan over-predicts this workload by 1.66×.**  It projected
  46.4 GB for `nan`/`clip`/`spectral-window` by taking the largest chunk that
  keeps every verb inside 80 % of the 58 GB it saw as available — a 68,205-row
  chunk, "set by nan" — and the measured peak was 27.9 GB.  Those constants
  were fitted when casacure still buffered a whole written table; with 3.8.9's
  in-place writes this is exactly the gap handover §3.1 asks to close.
- `save:imported` rotated the master's flag version the way the pipeline's own
  stage-0 run does: `flags.imported` became `imported.old.20260926162539` and
  `<ms>.flagversions` grew from 14 GB to 15 GB.
- The averaged output is deleted after the run (AGENTS.md asks for that);
  `bench_ave.ms` is 4.2 GB while it exists.

---

## Writing: casacure grows tables in place, 2026-09-26

Host schmalzburg (12 cores, 62 GB), load 6-8 (shared: timings are
load-dependent), casacure `d016b8d` (released as 3.8.8), skarabina
`21ea072`.  The input is `.bench/scan1.ms`, a copy of scan 1 of mergA_tim:
143 716 rows x 2511 channels x 2 correlations.  The command is the
AGENTS.md canonical benchmark:

```
DASK_MS_BACKEND=casacure /usr/bin/time -v .venv/bin/skarabina --ms scan1.ms \
  --summary --time-average-factor 1 --frequency-average-factor 32 --clobber \
  --flag save:imported --flag autos --flag "uv-above 2500" --flag nan \
  --flag "clip 0 100" --flag "spectral-window ../bench/spectral-flags-L.yml" \
  --field-of-view 3.3deg --msout bench_ave.ms
```

| build | output | wall | user | sys | peak RSS |
|---|---|---|---|---|---|
| casacure 3.8.7 (2026-09-25, AGENTS.md) | 79 chan | 74.4 s | 119.8 s | 56.7 s | 21.7 GB |
| casacure `d016b8d`, skarabina `ca9264e` (averaging still dropped) | 2511 chan, 11 GB | 37.8 s | 27.7 s | 28.0 s | 4.1 GB |
| casacure `d016b8d`, skarabina `21ea072` | 79 chan, 375 MB | **17.2 s** | 69.1 s | 23.1 s | **7.4 GB** |

Checks:
- The output's TIME, ANTENNA1/2, SCAN_NUMBER, FIELD_ID, DATA_DESC_ID,
  STATE_ID, UVW, INTERVAL and EXPOSURE are identical to the input.
- The saved `flags.imported` FLAG and FLAG_ROW equal the input's.

### casacure 3.8.8 against python-casacore

Same host, input and flag list, with the two backends run alternately, twice
each (load 7 rising to 11).  python-casacore 3.8.1 runs from a separate venv
(`.venv-casacore` on schmalzburg: `uv venv -p 3.13` + `uv pip install -e .
python-casacore`), without `DASK_MS_BACKEND`.

| workload | casacure 3.8.8 | python-casacore 3.8.1 | ratio (time / peak) |
|---|---|---|---|
| + 32x frequency average, `--msout` | 17.3 s, 7.40 GB / 17.5 s, 7.41 GB | 21.3 s, 10.1 GB / 22.5 s, 8.99 GB | **0.80 / 0.77** |
| + `--write-changed-only --msout` | 7.7 s, 2.51 GB / 7.6 s, 2.23 GB | 13.8 s, 4.16 GB / 10.6 s, 4.49 GB | **0.62 / 0.54** |

The two backends' averaged outputs are identical in every readable
main-table column and in SPECTRAL_WINDOW, and their printed reports match.
(FLAG_CATEGORY is unreadable by casacore in the input too.)

### Reading the result

- casacure 3.8.7 buffered every table it wrote until complete.  The 21.7 GB
  was the `save:` backup of the 8 GB flag cube; a full-resolution `--msout`
  was ~56 B per visibility, about 40 GB for this scan.
- Now each flush appends default rows to the storage managers and patches
  the chunk in (`../casacure/MEMORY.md`).  The full-resolution write, 11 GB
  of output, peaks at 4.1 GB.
- The averaged run peaks higher (7.4 GB) because the averaging and the
  flaggers' chunks are in flight together.  That is the per-chunk working set
  of 12 workers x 11 977 rows, so `--row-chunk` / `--workers` bound it.
- In casacure's own suite (`tests/test_write_scaling.py`, a dask-ms write in
  2000-row chunks), 256k rows (a 375 MiB table) took 1865 MiB and 57.6 s
  before.  It now takes 188 MiB and 1.45 s, against python-casacore's
  234 MiB and 2.4 s.  1.02M rows (1.5 GiB) take 224 MiB and 6.5 s.

---

## Flagging the bandpass calibrator, 2026-09-24

**Workload** — `.bench/data/bpcal.ms`, the local copy of a real MeerKAT L-band
bandpass-calibrator MS: 429,257 rows, 79 channels, 2 correlations, 227
integrations (8 s cadence), one field (`J0408-6545`), 1.56 GiB,
67,822,606 visibilities.  It **arrives 71.21 % flagged** (48,296,656
visibilities, 158,528 rows or 36.9 % fully row-flagged), which is the state the
imported flags leave it in.  No averaging is applied
(`--frequency-average-factor 1 --time-average-factor 1`), so the run sees the
data exactly as they arrived.

**Flag list** — the stage-0 sequence of `../meerkat_imaging`
(`white-belt-0-flagging.yml`, step `flag-average`) with the `rflag` verb
appended, which is the CASA autoflag loop that recipe still delegates to CASA
(`recipe-loop-autocal`, `flagdata(mode='rflag')`):

```
save:imported, autos, uv-above 8000, nan, clip 0 100,
spectral-window (spectral-flags-L.yml), rflag
```

**Host** — `echo`: Intel Core i5-8365U @ 1.60 GHz, 8 cores, 15.4 GiB RAM, SATA
SSD; skarabina 1.0.5 (git `be38252`), Python 3.14.7, dask-ms 0.2.32 with a
locally built casacure (its version string said 3.8.3; PyPI's 3.8.3 cannot even
open this MS, see the next section).  Single measurement, no repetition.

**Commands**

```
python bench/flag_timing.py --tag bpcal-seq-casacure
python bench/flag_timing.py --mode per-op --tag bpcal-perop-casacure-repaired
```

### Results

| mode | operation(s) | wall (s) | peak RSS (MiB) | flags reported | rc |
|---|---|---|---|---|---|
| seq | all 7, one process | 956.7 | 2598 | 100.00% | 0 |
| per-op | `save:imported` | 16.6 | 1860 | 71.21% | 0 |
| per-op | `autos` | 27.0 | 1854 | 71.21% | 0 |
| per-op | `uv-above 8000` | 19.6 | 1833 | 71.21% | 0 |
| per-op | `nan` | 23.6 | 2022 | 71.21% | 0 |
| per-op | `clip 0 100` | 24.0 | 2084 | 71.21% | 0 |
| per-op | `spectral-window` (L band) | 17.2 | 1918 | 71.21% | 0 |
| per-op | `rflag` (CASA defaults) | 828.9 | 2524 | 100.00% | 0 |

### Reading the result

- The whole pipeline-style pass costs **16 minutes** wall clock and **2.6 GiB**
  peak RSS on this laptop CPU.  **`rflag` is 87 % of it** (828.9 s of
  956.7 s); the other six operations together are 128 s.
- The seven isolated runs sum to 957.0 s against the 956.7 s single-process
  run, so the operations share no work here — and the six non-rflag ones run at
  essentially the cost of reading the MS and rewriting the flag columns.
  `save:imported` measures that floor: 16.6 s to read the MS, snapshot the
  flags and write the (unchanged) flag columns back.
- On this MS the meerkat stage-0 list does nothing: each of `autos`,
  `uv-above 8000`, `nan`, `clip 0 100` and `spectral-window` ends with the
  input's own flag fraction, 71.21 %, in the run's `Flagging Summary`.
  `uv-above 8000` cannot fire at all — the longest baseline is 7652.7 m — and
  the others' hits are already covered by the imported flags.  The remaining
  28.79 % of the data goes only when `rflag` runs: it flags **every remaining
  unflagged visibility**, 19.5 M of them, leaving the MS 100 % flagged.
- That outcome is the coarse-grid failure mode `doc/NEW_FLAGGING.md` §10.5
  warns about.  The spectral step compares each channel with its neighbours, so
  on a 79-channel grid with 6.7 MHz channels the band's own slope enters the
  measured `freqdev`; the documentation's advice for such data is to supply
  `freqdev` rather than let it be measured.  With CASA's defaults on this MS
  the threshold collapses and nothing survives.  Heavily flagged input does not
  help either: `skarabina/rflag.py` emits `RuntimeWarning: All-NaN slice
  encountered` for every window whose samples were all flagged already.  The
  timing above is the honest cost of the operation as configured; a run that
  leaves a sane fraction of the data unflagged is what `--rflag-args "..."` is
  for.
- The output is written with `--write-changed-only`, so only `FLAG` and
  `FLAG_ROW` are rewritten (the run reports `13 block(s) shared with the input,
  20 copied or written`).  The bench restores owner-write on the input's blocks
  before each run — see the issue below; without that repair, five of the seven
  per-op runs fail, which is how the issue was found.
- Sequencing note: `nan` and `clip` are deferred by skarabina into one dask
  pass, so although they appear before `spectral-window` and `rflag` in the
  list, their work is reported after them in the log (`flag_data (NaN)`, then
  `flag_data (clip [0.0, 100.0])`).

---

## casacure 3.8.6 vs 3.8.7, 2026-09-25

**Why** — casacure 3.8.7 reads ISM and tiled columns straight into the numpy
buffer, patches tiled and StandardStMan cells in place on flush, and keeps only
the written rows in its write buffer.  Same workload and flag list as the
section above, measured twice **in one sitting on the same machine**, so the
I/O gain and the CPU-bound flagging can be told apart.

**Setup** — `.bench/data/bpcal.ms` and the meerkat stage-0 list as above;
casacure 3.8.6 and 3.8.7 (PyPI wheels), Python 3.14.7, numpy 2.5.3, dask-ms
0.2.32, skarabina 1.0.5 (git `cca9ea4`).  Both versions were swapped in and out
of the bench venv between runs; 3.8.7 ran first, 3.8.6 second, which is what
the `rflag` control below measures.

**Commands**

```
uv pip install --python .venv-bench/bin/python "casacure==3.8.6"
python bench/flag_timing.py --mode seq    --tag ab-386-seq
python bench/flag_timing.py --mode per-op --tag ab-386-perop
# …then the same two with casacure==3.8.7 (tags ab-387-seq / ab-387-perop)
```

### Results

| mode | operation | 3.8.6 wall (s) | 3.8.7 wall (s) | ratio | 3.8.6 RSS (MiB) | 3.8.7 RSS (MiB) |
|---|---|---|---|---|---|---|
| seq | all 7, one process | 1154.9 | 1087.0 | **1.06×** | 1761 | 1985 |
| per-op | `save:imported` | 21.0 | 13.0 | 1.62× | 596 | 671 |
| per-op | `autos` | 25.6 | 15.6 | 1.64× | 362 | 363 |
| per-op | `uv-above 8000` | 20.6 | 10.8 | 1.91× | 352 | 352 |
| per-op | `nan` | 35.5 | 19.4 | 1.83× | 557 | 529 |
| per-op | `clip 0 100` | 37.4 | 17.8 | 2.10× | 562 | 581 |
| per-op | `spectral-window` | 25.2 | 13.0 | 1.94× | 452 | 452 |
| per-op | `rflag` (CASA defaults) | 1058.0 | 1096.8 | 0.96× | 1694 | 1844 |

### Reading the result

- **The I/O the release targets is 1.6–2.1× faster.**  Every operation whose
  cost is dominated by reading the MS and writing the flag columns gained:
  `clip` 2.1×, `spectral-window` 1.9×, `uv-above` 1.9×, `nan` 1.8×, `autos`
  1.6×, and the I/O floor `save:imported` 1.6× (21.0 s → 13.0 s).
- **`rflag` is the control, and it did not move**: 1058.0 s vs 1096.8 s — the
  baseline ran 3.7 % *quicker*, on the version that ran second.  It is
  numpy-bound, casacure never enters its hot path, so that difference is machine
  drift between the two blocks rather than an effect of the release.  Read the
  I/O ratios as ±4 %, and note which way the drift ran: 3.8.6 was measured
  second, when the machine was quicker, so the gains above are if anything
  understated.
- **End to end the pass gains only 6 %** (1154.9 s → 1087.0 s), because `rflag`
  is the whole run: 1096.8 s of the 1087.0 s single-process total, the other six
  operations 90 s together.  A faster casacure cannot help a workload that
  spends 90 %+ of its time in the sliding-window median.
- **Peak RSS is not better on this workload** (seq 1761 → 1985 MiB, per-op
  `rflag` 1694 → 1844).  The sparse write buffer should show on a large table
  with many columns; here the flag columns are the only ones written and the
  read side dominates the footprint.
- **Do not compare this table with the 2026-09-24 one without a factor.**
  `rflag` alone took 828.9 s then and ~1058–1097 s now — the same code, ~1.3×
  slower on today's machine (thermal/load).  That factor is larger than the
  improvement being measured, which is exactly why the A/B above was run as one
  sitting rather than against yesterday's numbers.
- The 2026-09-24 runs used a **locally built** casacure (its version string read
  3.8.3).  PyPI's 3.8.3 wheel cannot open this MS at all — it dies with
  `RuntimeError: storage error: unsupported data-manager type TiledShapeStMan`
  — so that local build was newer code than its version string admits, and
  3.8.6 is the correct "before" for the 3.8.7 comparison.

---

## rflag: sort-based medians and a spilled result, 2026-09-25

**Why** — `rflag` was 87 % of the bpcal run above (828.9 s of 956.7 s).
Profiling one 10 000-row, 79-channel block put 1.9 s of its 2.2 s in
`np.nanmedian`, whose small-axis path goes through masked arrays (the
neighbour medians of the spectral step); the time step made ~10 numpy calls per
channel.  Separately, `_run_autofit` `persist()`ed the whole flag cube (memory
that grows with the table) and then ran a second pass over the incoming FLAG
graph just to count the pre-existing flags.

**Change** — a sort-based `_nanmedian` (same two middle values, same average,
so bit-identical flags), the time step vectorised over groups of channels and
the neighbour medians over groups of rows (`rflag.GROUP_VALUES` bounds the
temporaries), and each block's flags written to a spill directory at one bit
per visibility instead of persisted.  One `compute` now runs the algorithm,
writes the spill and returns both counts; later passes read the flags back
block by block.  The spill lives in `$TMPDIR` if set, else beside the input MS
(not `/tmp`, which is often tmpfs), and is removed with the `DaskMS` instance.

**Workload** — `bpcal.ms` is not on this host, so a synthetic MS of the same
shape stands in: 430 000 rows (and 860 000 for the scaling check) × 79
channels × 2 correlations, Gaussian noise about 10+0j, ~0.1 % of rows ×30,
FLAG ~69 % set (37 % whole rows, the first 8 channels, 45 % random), built
with `bench/make_synthetic_ms.py` (on `tests/ms_fixture.make_synthetic_ms`).  Each run:
`skarabina --ms synth.ms --flag rflag --msout out.ms --clobber --write-changed-only`.
"old" is git `351e8d6` run from a worktree; "new" is this change.

**Host** — `moist`: Intel Core Ultra 7 258V, 8 cores, 30 GiB RAM; Python
3.11, numpy 2.4.6, dask-ms 0.2.23, **python-casacore 3.8.1** (not casacure).
Single measurement each; load average 1.4–3.3 during the runs (other work on
the box), so the wall times are load-dependent.

| rows | flag list | build | wall (s) | user (s) | peak RSS (MiB) |
|---|---|---|---|---|---|
| 430k | `rflag` | old | 65.1 | 139.0 | 1775 |
| 430k | `rflag` | new | **7.95** | 40.7 | **882** |
| 860k | `rflag` | old | 133.0 | 282.8 | 2027 |
| 860k | `rflag` | new | **15.0** | 81.2 | **892** |
| 430k | `rflag, autos, nan, clip 0 100, spectral-window` + `--summary` | old | 68.0 | 141.6 | 1821 |
| 430k | same | new | **10.4** | 43.4 | **916** |

- The written `FLAG` and `FLAG_ROW` are byte-identical between old and new in
  both the 430k runs, and so are the reported counts (66 407 144 flagged,
  19 600 219 newly).
- Peak RSS no longer follows the table: doubling the rows moved the new build
  by 10 MiB, the old one by 252 MiB.
- The rows above were measured *before* the fix below, so old and new could
  be compared flag for flag; both flag 97.7 % of the MS.  That is the same
  collapse as the 100 % on bpcal.  Its cause: `np.where(flagged, np.nan,
  plane)` on complex data gives `nan+0j`, so every flagged sample's imaginary
  part entered the statistics as a zero, and on data this heavily pre-flagged
  the spectral deviation came out 0.09 against a noise of 1.0.  With flagged
  samples NaN in both parts (`rflag._MISSING`), the same 430k run flags
  **43 540 new visibilities (0.06 %)** — the injected bursts — instead of
  19.6 M, in 8.12 s and 886 MiB.  bpcal's own result needs re-measuring on
  `echo`.

---

## tfcrop: vectorised flagging, batched time fits, 2026-09-25

**Why** — with the dask side already shared with `rflag` (spilled per-block
flags, one pass), tfcrop's own arithmetic was the cost: 0.78 s per
10 000-row × 79-channel plane, two thirds of it `flag_1d` called once per row
(two `np.median` calls per iteration), and most of the rest ~20 small `lstsq`
fits per column in the time direction.  That work is interpreter-bound, so
dask's threads fought over the GIL: 16 planes took 3.7 s on one thread and
6.1 s on eight.

**Change** — `flag_lanes` flags every row (or column) at once with the
sort-based median now in `skarabina/nanstats.py` (bit-identical to the
`flag_1d` loop); `robust_fit_columns` fits all columns' time series together,
solving each piece's weighted least squares through its normal equations; the
optional `usewindowstats` pass reduces strided window views instead of looping
per point; `tfcrop.GROUP_VALUES` bounds the temporaries.

**Workload / host** — as the rflag section above: the `bench/make_synthetic_ms.py`
MS (79 chan × 2 corr, ~69 % pre-flagged), `--flag tfcrop` with CASA defaults,
`--write-changed-only`; `moist`, python-casacore 3.8.1, load average 0.5–2.5.
"1.0.5"/"1.0.6" are those tags run from worktrees; single measurements.

| rows | build | wall (s) | user (s) | sys (s) | peak RSS (MiB) |
|---|---|---|---|---|---|
| 430k | 1.0.5 | 83.9 | 102.0 | 40.0 | 571 |
| 430k | 1.0.6 | 82.0 | 100.1 | 39.7 | 529 |
| 430k | new | **8.41** | 36.5 | 2.6 | 718 |
| 860k | 1.0.6 | 163.1 | 200.4 | 77.9 | 582 |
| 860k | new | **15.6** | 73.0 | 4.3 | 761–803 |
| 1.72M | new | **31.0** | 144.9 | 8.2 | 778 |

- The written `FLAG` is identical to 1.0.6's: **0 of 67 940 000** flags differ
  at 430k (168 182 new flags in both).  1.0.5 and 1.0.6 also agree with each
  other.
- The per-plane pieces are bit-identical to the loops they replace except the
  batched time fit, which agrees to rounding (`test_robust_fit_columns_agrees_with_robust_fit`).
  The one difference found in the old-vs-new sweep is a degenerate plane of
  exact constants: `lstsq` fitted a column's baseline as 0.9999999999999998,
  and the noiseless fallback (flag any deviation from 1) then flagged the whole
  column; the normal equations give exactly 1 and flag nothing.
- The single-thread cost per plane fell from 0.78 s to 0.29 s; the rest of the
  gain is that the work is now GIL-free numpy and runs on all eight workers
  (16 planes: 1.24 s on eight threads).  The 1.0.x `sys` time was lock
  contention between those threads.
- Peak RSS is higher than 1.0.6's by ~200 MiB because eight workers now really
  run concurrently, each with bounded temporaries; it does not grow with the
  table (718 → ~780 → 778 MiB over a 4× longer MS; repeated 860k runs spread by
  40 MiB).  For comparison `rflag` at 1.72M rows peaked at 903 MiB (882 at 430k).
- **Afterwards, pre-existing flags were taken out of tfcrop's scatter**
  (`flag_1d`/`flag_lanes`, see `doc/CHANGES.md`), which changes the flags.
  Same 430k MS: 8.00 s, 708 MiB; 271 190 new flags instead of 168 182.  All
  18 958 live samples of the ~0.1 % injected-RFI rows are caught either way;
  the difference is false positives on clean data, 0.71 % → 1.19 % of the live
  samples.  This MS's pre-flags are random picks of clean noise, so counting
  them gave each row a larger, equally clean sample -- on real data those
  samples are dead or RFI, which is what the fix is for.

---

## Issue: `--write-changed-only` leaves the input read-only, then fails on it

Found while building this bench (2026-09-24, skarabina 1.0.5), reported as
[issue #3](https://github.com/tmolteno/skarabina/issues/3), and **fixed** after
1.0.5: blocks *copied* into the output — every rewritten column, and every
block of a cross-filesystem write — are now left writable, so a run no longer
dies on an input that an earlier run made read-only.  The reproduction below
therefore applies to 1.0.5 and earlier; on a fixed build the second command
succeeds.  The analysis is kept because the shape of the bug is worth
recognising: a mode-preserving copy of a file that is about to be written.

**Symptom.**  A `--write-changed-only` run that has to write a flag column dies
with

```
RuntimeError: storage error: Permission denied (os error 13)
```

raised from `daskms/writes.py:46` (`ndarray_putcol` → `table.flush()`), after
printing `Updating table: FLAG in <msout>`.

**Cause.**  `skarabina/dask_ms.py::_write_changed_only` hard-links every block
it does not rewrite into the output and then chmods those links read-only, "so
that rewriting an unchanged column in the output fails loudly rather than
altering the input".  A hard link is the same inode, so that chmod also lands on
the **input's** own `table.fN`: after one such run the input MS has read-only
blocks (in `bpcal.ms`: `table.f17_TSM1` … `table.f24_TSM1`, `-r--r--r--`, among
them the block `_column_file_groups` attributes to `FLAG`).  The next run that
must rewrite such a column copies it with

```python
for base, members, _ in rewritten:
    for member in members:
        source = os.path.join(self.name, member)
        if os.path.exists(source):
            shutil.copy2(source, os.path.join(name, member))
```

and `shutil.copy2` **preserves the mode**, so the fresh copy in the output is
read-only as well.  The column write that follows targets that copy and is
refused by the filesystem.

The sharing — and so the failure — only happens when the output MS is on the
same filesystem as the input.  Across devices `os.link` raises `EXDEV` and the
code falls back to `shutil.copy2` for the shared list too, so nothing is
chmod'ed and nothing breaks.

**Reproduction** (on `bpcal.ms`, about a minute — start from writable blocks so
that the first run can succeed and spoil them; the output must share the
input's filesystem):

```
chmod u+w .bench/data/bpcal.ms/table.f*
printf 'ops:\n  - save:imported\n  - autos\n' > /tmp/repro-readonly.yml
python bench/flag_timing.py --mode per-op --no-repair-input-perms \
    --ops-file /tmp/repro-readonly.yml --tag repro-readonly
```

Equivalently, without the bench:

```
skarabina --ms .bench/data/bpcal.ms --msout .bench/scratch/o1.ms --clobber \
    --write-changed-only --flag save:imported     # 15 blocks shared, input now read-only
skarabina --ms .bench/data/bpcal.ms --msout .bench/scratch/o2.ms --clobber \
    --write-changed-only --flag autos             # EACCES writing FLAG
```

The first run, `save:imported`, changes no column, so `FLAG`'s block is shared
and chmod'ed read-only — through the hard link, on the input too.  The second,
`autos`, then has to rewrite `FLAG` and fails with EACCES.  In the full per-op
pass the same happens to `nan`, `clip`, `spectral-window` and `rflag`; only
`uv-above 8000` succeeds, because on this MS it touches `FLAG_ROW` alone.  The
first attempt's results are in `bench/results/bpcal-perop-casacure.json` (rc=1
rows); running `chmod u+w .bench/data/bpcal.ms/table.f*` and repeating the same
per-op pass gives rc=0 throughout (`bpcal-perop-casacure-repaired.json`), which
is what `bench/flag_timing.py --repair-input-perms` (the default) does before
each run.

**Suggested fix.**  Make the rewritten block writable before writing it — copy
the mode over, then `os.chmod(target, os.stat(target).st_mode | 0o200)` — or
copy the block with the content but without the permission bits (plain
`shutil.copyfile`).  Separately, the read-only protection on a hard-linked
block cannot be confined to the output: it always reaches the input's inode, so
a pipeline that flags an MS, writes it and flags it again will meet this on the
second run.
