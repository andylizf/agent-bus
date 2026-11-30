# Design: one shared GPU sampler per node

Status: draft for review. Nothing here is implemented. Data, all in this worktree: `tmp/poll-latency-20261126/`
(first measurement) and `tmp/poll-latency-20261126-2/` (second), copied from
`/scratch/gpfs/TRIDAO/al9080/poll-latency/results/` and `results2/`; `tmp/poll-latency-20261127/` (third, with its
pre-registration `PREREG.md` and the analyses `run1/analysis_all.json` and `run2/analysis_all.json`). Benchmarks:
`tools/poll_latency_bench.py` (pinned `code-fad107ef09/`), `tools/poll_latency_bench2.py` (pinned
`code2-6f774380b8/`) and `tools/poll_latency_bench3.py` with `tools/poll_latency_run3.sh` (snapshot
`code3-9518d4562f`), analyzed by `tools/poll_latency_analyze3.py`.

Scope: this changes how `bus` and its pages take and share GPU readings. The implementation is based on tag v2.0.8
(`63a8926`); line references to `lib/agentbus/runner.py` are to that tag. Release verification keeps v2.0.8's rules
(the job has ended by exit and identity checks, then a GPU check after the stop); the source of the GPU check
changes, and release and handoff checks wait for a sample taken after they began (3.3). gpupool's own queries (`cotenancy.py`,
the dispatcher's `box.sh` probe) belong to the gpupool owner session and are outside this change; the snapshot is
offered to them as an interface (3.5).

## 1. Who queries the GPUs on della-tridao today

| Caller | What it runs | Cadence | Scales with |
|---|---|---|---|
| gpupool `cotenancy.py` (one per gpupool run on the box) | `nvidia-smi --query-gpu` + `--query-compute-apps` | every 5 s | number of gpupool runs |
| public feed (mac-mini `board_feed.py` → ssh → `page.collect`) | `--query-gpu`, `--query-compute-apps`, `-q -d PIDS` | every 15 s | fixed |
| private page (`agent-bus-v2-page.service`) | same three | every 20 s | fixed |
| each `bus` supervisor, utilization sample | same three | every 24 passes (120 s) | number of runs |
| each supervisor verifying a release, each exclusive run waiting for its handoff (`runner.handoff_waits`) | same three | every pass (5 s) | number of runs in those states |
| gpupool's box probes from the dispatcher (`experiment/tool/probes/box.sh` in MyClaw's `claude-skills`) | `nvidia-smi --query-gpu` + `--query-compute-apps` over ssh, whole node | each dispatcher pass | fixed |
| root `nv-hostengine` (DCGM), `nvidia-persistenced` | NVML in-process | continuous | not ours |

In the first measurement 2.43 `nvidia-smi` processes per second started on the node during the timed blocks, about
2.2/s of them not from the benchmark; every one seen in a separate 20 s check was our account's. One `nvidia-smi` call takes
152 ms median (max 540 ms, 120 calls).

## 2. Measurements

### 2.1 First run: pollers in blocks (2026-11-26 10:58–11:09 ET)

gpupool task `20261126-105648-0427-gpu-monitoring-vs-cuda-launch`, della-tridao GPU 3, `--isolation timing`, rc 0.
One process alternates `tiny_rt` (host round trip of a tiny launch plus `cuCtxSynchronize`) and a fixed ~100 µs kernel
(`spin_dev` by CUDA events, `spin_rt` by the host). Conditions none / smi (3 queries every 5 s) / nvml (one sweep every
5 s); 4 rounds × 3 × 50 s, order rotated; ~1.56 million samples per condition; percentiles from 1% bins. The board
feed, publisher and private page were stopped; gpupool's `cotenancy.py` pollers and the supervisors' 120 s samples
ran in every condition (104–117 `nvidia-smi` per `none` block).

| µs (block range) | none | smi | nvml |
|---|---|---|---|
| tiny_rt p99 | 11.92 [10.58–14.55] | 12.53 [12.04–13.30] | 11.92 [10.58–12.66] |
| tiny_rt p99.9 | 17.93 | 18.29 | 17.58 |
| tiny_rt max | 72.7 [59.7–72.7] | 310.0 [81.8–310.0] | 96.7 [79.3–96.7] |
| spin_rt p99 / max | 114.1 / 400.7 | 115.3 / 444.3 | 114.1 / 386.2 |
| spin_dev p99 / p99.9 / max | 102.3 / 107.5 / 130.3 | 102.3 / 107.5 / 124.2 | 102.3 / 107.5 / 150.9 |

What it supports: consolidating queries. NVML sweeps of a 40-call set (2.2; the production set costs more, 2.4) took
15.9 ms median against ~460 ms for a three-call `nvidia-smi` sweep, and showed nothing beyond the background at p99
and p99.9. What it does not establish: the cause of the higher maxima in polled blocks. The recording threshold
(3× median, 210.7 µs for `tiny_rt`) kept only one `tiny_rt` peak, so the 79–97 µs maxima cannot be placed in time;
the one recorded peak (310 µs, smi block) came 2.28 s after the previous sweep ended and 2.34 s before the next
began, with no `nvidia-smi` of the benchmark in flight. The first NVML sweep (146.7 ms) was the first after
`nvmlInit` and handle acquisition, timed without them. The script did not check NVML return codes. The second run
addresses these.

### 2.2 Second run: resident poller, real query against a matched no-op (2026-11-26 11:23–11:38 ET)

gpupool task `20261126-112222-30c9-gpu-query-vs-cuda-launch-spike`, della-tridao GPU 3, `--isolation timing`, rc 0,
873 s. One poller process, started and warmed before any timed block (NVML init 224 ms, first sweep after init
92 ms, then five warm sweeps 11–32 ms). A sweep is 40 NVML calls: memory, utilization, minor, compute and graphics
lists for 8 GPUs. It leaves out the MIG-mode and `NVML_PROCESS_MODE_ALL` calls the production sampler makes (3.2);
the third run (2.4) includes them. Return codes were checked on every call. They were saved for the first sweep and
every timed poll, and none was nonzero; the five warm-up sweeps' codes were not saved. Blocks of 45 s in three
families, shuffled per round, 6 rounds (18 blocks, ~350,000 samples each):

- `idle`: the poller sleeps.
- `nvml`: every 3–7 s (random) it wakes and, by a coin flip, either sweeps all 8 GPUs or makes the same 40 ctypes
  calls into libc instead.
- `smi`: every 3–7 s it runs either the collector's three `nvidia-smi` queries or three `/bin/sleep 0.158`
  (the median `nvidia-smi` call), so fork, exec and wake are matched.

Every sample above a threshold was logged with its time (`tiny_rt` > 60 µs, `spin_rt` > 160 µs, `spin_dev` > 110 µs;
medians about 10, 111 and 101 µs).

Background removed for the window: the board feed and publisher on mac-mini, the private page service, and the three
`cotenancy.py` pollers of our gpupool runs on the box (the two running before and the benchmark task's own),
paused with SIGSTOP and resumed with SIGCONT by `tools/quiet_cotenancy.py` (log `poll-latency/quiet2.log`). Not
removed: the two supervisors' 120 s samples, gpupool's box probes, DCGM and the persistence daemon, and other sources
under our account that were not identified. The watcher still counted 652 `nvidia-smi` starts in the 844 s, all under
our uid, about 87 of them the benchmark's own, leaving 0.67/s (against 2.2/s in the first run).

What the pause cost: the two gpupool tasks already running lost about 16 min of cotenancy observation each, and had
`quiet_cotenancy.py` been killed while they were stopped, nothing would have resumed them. Future one-off experiments
pause only runs explicitly enrolled for it, record the gap in each paused run's record, and have a resume that does
not depend on the pausing process (a separate deadline that sends SIGCONT whatever happened to the guard). Production
never signals pollers.

Per block (range over 6 blocks per family):

| | idle | nvml | smi |
|---|---|---|---|
| `tiny_rt` max, µs | median 68 [57–70] | 69 [46–228] | 68 [66–70] |
| `tiny_rt` > 60 µs per 100k samples | 0.29 [0.00–0.57] | 0.29 [0.00–0.57] | 0.29 [0.29–0.29] |
| `spin_rt` max, µs | 252 [122–360] | 255 [127–376] | 278 [125–292] |
| `spin_dev` max, µs | 120 [112–128] | 120 [114–140] | 124 [114–149] |
| `spin_dev` > 110 µs per 100k | 16.2 [8.0–34.9] | 19.5 [12.6–90.0] | 13.6 [9.7–46.9] |

Inside each poll's window (its start to 50 ms after its end):

| | nvml real (26) | nvml no-op (25) | smi real (29) | smi no-op (23) |
|---|---|---|---|---|
| `tiny_rt` > 60 µs | 0 | 0 | 0 | 0 |
| `spin_rt` > 160 µs | 0 | 0 | 1 (211 µs) | 0 |
| `spin_dev` > 110 µs, per event (largest five) | 51, 1, 1, 1, 1 | 1, 1, 1, 1, 0 | 17, 14, 12, 2, 2 | 4, 2, 2, 2, 1 |

Reading (rests only on this run; one GPU, 6 blocks per family, 23–29 events per arm):

- Launch round trip: the run had 103 poll windows (55 real queries, 48 no-ops). All 17 `tiny_rt` samples over
  60 µs in the run fell outside them, and per-block maxima and exceedance rates are the same across families. The
  largest peak (228 µs, an `nvml` block) had no poll within 1 s and was 1.37 s from the nearest `nvidia-smi` start.
  So a query and a slow launch were not observed to coincide in this run; that is not a finding of no effect. The
  first run's higher maxima in polled blocks did not recur once the poller was resident (consistent with, not proof
  of, the poller's start-up being the cause there).
- Kernel time on the device: one of the 26 real NVML windows (90.7 ms: a 40.7 ms sweep plus the 50 ms tail) held 51
  slow kernels; the burst ran from 39.5 to 94.2 ms after the sweep ended, 257 slow kernels in all, up to 124 µs. No
  90.7 ms stretch of any idle block held more than 4. The other 25 real NVML windows looked like the no-ops. Three of
  29 real `nvidia-smi` windows had 12–17 slow kernels, against at most 4 for any no-op. Whether the sweep caused the
  burst was open: it was one event. The third run (2.4) is the follow-up this called for, with enough real sweeps and
  the production call set; there a burst of this size also occurs with no query.
- Cost: the median real query took 14.7 ms with the 40-call NVML set (26 sweeps) and 404 ms with the three
  `nvidia-smi` calls (29 events). The production NVML set costs about ten times the 40-call set (2.4).

### 2.3 NVML facts on this node (probe, 2026-11-26, driver 615.71.10)

- `nvml.h` from CUDA 13.3 on the node: `nvmlDeviceGetComputeRunningProcesses_v3` and
  `…GraphicsRunningProcesses_v3` fill `nvmlProcessInfo_v2_t` (`pid`, `usedGpuMemory`, `gpuInstanceId`,
  `computeInstanceId`; `nvmlProcessInfo_t` is the same type). `nvmlDeviceGetRunningProcessDetailList` takes
  `nvmlProcessDetailList_v1_t` (`version` = `sizeof | 1<<24`, `mode`, `numProcArrayEntries`, `procArray` of
  `nvmlProcessDetail_v1_t`, which adds `usedGpuCcProtectedMemory`). The library exports all of them.
- MIG: `nvmlDeviceGetMigMode` returns current mode 0 (disabled) on all 8 GPUs.
- Compute ∪ graphics lists equal `nvidia-smi -q -d PIDS`'s pid set on every GPU (types seen: C, G).
- `NVML_PROCESS_MODE_ALL` (3) is supported (rc 0) and lists 27–33 pids on every GPU, idle ones included: the
  persistence daemon (pid 5036), DCGM's `nv-hostengine` (9074) and every CUDA process on the node, since a CUDA
  process opens all eight devices (measured: a process with `CUDA_VISIBLE_DEVICES=5` holds fds to all of
  `/dev/nvidia0..7`). On idle GPU 3 all 27 report 0 bytes; on GPU 5 the two with nonzero memory are its two compute
  processes. So ALL is not an occupancy list; its entries with nonzero memory are a cross-check for allocations the
  compute and graphics lists miss.
- Cost of the 40-call set, from a dry run of the poller outside gpupool (no CUDA context): `nvmlInit_v2` 87 ms, first
  sweep after init 39 ms, warm sweeps 9.1–9.3 ms (memory, utilization, minor, compute and graphics lists for 8 GPUs);
  in the timed run, 224 ms, 92 ms and 11–32 ms (2.2). The production set's cost is in 2.4. No nonzero return code in
  the probe, the dry run, or the saved codes of the timed run (its warm-up sweeps' codes were not saved).
- Device minors do not follow indices (index 5 = bus BC = minor 0; index 0 = bus 1A = minor 1), read from
  `/proc/driver/nvidia/gpus/<bus>/information`.

### 2.4 Third run: production call set, real query against a matched no-op (2026-11-27 17:23–18:43 ET)

Result: no evidence that an NVML sweep or an `nvidia-smi` query causes kernel-time bursts on the measured GPU. Over
the run's two repetitions, bursts followed 2 of 600 real queries, 1 of 600 no-ops and 5 of 5,600 idle windows. The
outcome bounded is the mean number of slow kernels ending within 150 ms of a query's start: in the all-events
analysis, the confidence intervals of its ratio real/no-op rule out a ratio above about 1.4 for NVML and 1.7 for
`nvidia-smi`.

Setup, fixed in `PREREG.md` before the run: della-tridao GPU 3 (B300, no booking in the window), gpupool
`--isolation timing`, two repetitions of the same schedule (seed 3), labeled run 1 and run 2 below, both rc 0:
run 1 17:23–18:02 ET (task
`te6da33bd2079g1`, 18.6 million iterations over 2,336 s), run 2 18:04–18:43 ET (`te6da33bd2079g2`, 17.7 million over
2,295 s). Kernels as in 2.2 (`tiny` round trip and a ~100 µs `spin` timed by CUDA events, back to back), every
iteration recorded with its CLOCK_MONOTONIC end time. A resident poller, initialized and warmed first, ran 600 events
per run in 6 segments of 100, each segment with 25 of each kind in shuffled order, each started 2–4 s after the
previous one ended, and 60 s idle before the first segment and after each:

- `nvml_real`: one sweep with the production call set (3.2): per GPU memory, utilization, minor, MIG mode, compute
  list v3, graphics list v3 and the process detail list in mode ALL (called twice, size then fill), 64 calls for the
  8 GPUs. No call returned nonzero.
- `nvml_noop`: 64 ctypes calls into libc `getpid`.
- `smi_real`: `nvidia-smi --query-compute-apps=gpu_uuid,pid,used_gpu_memory --format=csv,noheader,nounits`.
- `smi_noop`: `/bin/sleep` for the warm-up median `smi_real` duration (0.199 s in run 1, 0.165 s in run 2).

A slow kernel is a `spin_dev` above the p99.9 of the idle segments (108.6 µs in run 1, 112.0 µs in run 2; medians
101.1 and 101.7 µs). Each event counts the slow kernels ending within 150 ms of its start, a window of about 1,160–1,190
kernels; a burst is a window with 20 or more. Idle segments are tiled into 150 ms windows (2,800 per run) for the
same counts.

Background was recorded, not paused: a watcher scanning `/proc` every 50 ms logged 2,272 and 2,305 `nvidia-smi`
starts from other sources (about 1.0/s), 94% and 92% of them under our account (gpupool `cotenancy.py` and run
wrappers, the mac-mini feed, the private page, supervisors, `box.sh` probes) and most of the rest another user's
supervisor and probes. 481 of the 600 events in each run had one within 1 s.

| | run 1 | run 2 |
|---|---|---|
| NVML sweep, median duration | 137 ms | 150 ms |
| `nvidia-smi --query-compute-apps`, median duration | 165 ms | 182 ms |
| NVML ratio of mean slow-kernel counts, real/no-op [95% bootstrap CI], permutation p | 1.00 [0.75–1.34], 1.0 | 0.84 [0.50–1.41], 0.57 |
| `nvidia-smi` ratio of mean slow-kernel counts, permutation p | 1.01 [0.76–1.34], 0.97 | 1.20 [0.85–1.69], 0.34 |
| bursts, NVML real / no-op (size) | 0/150 / 0/150 | 1/150 (27) / 1/150 (50) |
| bursts, `nvidia-smi` real / no-op (size) | 0/150 / 0/150 | 1/150 (24) / 0/150 |
| bursts in idle windows (largest window count) | 1/2,800 (59) | 4/2,800 (62) |

Every Fisher test on the burst fractions gives p = 1.0. By the pre-registered rule this is "no evidence" for both
families in both runs: neither test is significant and the real arms' burst fractions (2/600 together) match the
no-op (1/600) and idle (5/5,600) rates.

- Anchored at the query's end instead (window [end, end + 150 ms], same thresholds; exploratory, not
  pre-registered, computed from the raw arrays), bursts followed 1 of 600 real queries (run 2
  `nvidia-smi`, 33 slow kernels) and 1 of 600 no-ops (run 2 NVML no-op, 50).
- The 11-26 burst (2.2: 51 slow kernels in a 90.7 ms window after one NVML sweep) is the size that also occurs with no
  query here: one no-op window held 50 slow kernels and idle windows up to 59 and 62.
- With events that had a background `nvidia-smi` start within 1 s removed (21–41 events per arm), every comparison
  keeps a CI that includes 1. The widest is run 2's `nvidia-smi`, 2.53 [0.92–6.80], p = 0.11, which holds that run's
  one real burst among 25 real and 28 no-op events. The largest `spin_dev` in any real window (1,775 µs, run 2
  `nvidia-smi`) is below the idle segments' maximum (1,909 µs in run 2, 1,970 µs in run 1).
- Cost: the production set's sweep is about ten times the 40-call set's (2.2), and one `nvidia-smi` query costs about
  as much as one NVML sweep. Warm-up sweeps took 95–114 ms (run 1) and 114–145 ms (run 2), the first sweep after init
  239 and 318 ms, `nvmlInit_v2` 86 and 95 ms. Which calls account for the difference from the 40-call set was not
  measured.
- Limits: one GPU on one node. The watcher sees only `nvidia-smi` starts; NVML calls by other processes (DCGM, the
  persistence daemon, other users' NVML tools) were not observable, so idle and no-op windows are free of our
  benchmark's queries but not of those.

### 2.5 Prior reports

Two NVIDIA developer-forum threads are the only outside reports used here; both are anecdotes, not controlled tests.
In one (https://forums.developer.nvidia.com/t/nvml-overhead/70480), a reply timed 100 iterations of the CUDA sample
`matrixMulCUBLAS` with and without `watch -n 0.1 nvidia-smi` running (GPU not named; the asker's was a GTX 1080):
2 min 33 s against 2 min 7 s of wall time, while the reported throughput stayed at about 5,500 GFLOPS. That is
overhead on the host side with kernel throughput unchanged, consistent with 2.4. A later reply there says that
keeping one `nvidia-smi -q -l 86400` running in the background makes separate `nvidia-smi` commands instant, which
fits one resident sampler that initializes NVML once (3.2). The other thread
(https://forums.developer.nvidia.com/t/the-kernels-run-faster-when-running-watch-n-0-1-nvidia-smi/158027) reports
the opposite direction: memory-bandwidth-bound kernels on a V100 ran 18% faster under `watch -n 0.1 nvidia-smi`. The
thread has no replies and no explanation; a clock or power-state effect is a plausible one (inference, not tested).

## 3. Design

### 3.1 One sampler per user per node, shared by everything of that user

- `bus sampler`: a systemd user service with `ConditionHost=`, one per user on the node. It is the only process of
  `bus` that queries the driver; supervisors, the private page and the public feed read its output. Under failure it
  retries centrally with backoff; readers never query the driver themselves, so the query count does not grow with
  the number of jobs, failing or not.
- Output: `$XDG_RUNTIME_DIR/agent-bus/gpus.json` (node-local tmpfs, 0600, written by temp file + `rename`): `seq`
  (increments by one per sample), `boot_id`, `started_mono` and `ended_mono` (CLOCK_MONOTONIC of the sample's start
  and end), `source` (`nvml` or `nvidia-smi`), the sampler's pid and start ticks, and per GPU `uuid, index, bus,
  minor, state (ok | unknown), mem_used, mem_total, util, procs: [{pid, start_ticks, type, mem}], unattributed_mb,
  other`. A process's start ticks are read from `/proc/<pid>/stat` right after the NVML call; a pid whose start ticks
  cannot be read, or that is gone, is recorded with `start_ticks: null` and counts as unknown identity.
- Trust: release and handoff decisions use only the same user's private snapshot. Another user's readings are never
  decision input; a shared, board-level copy (if ever added) is display-only.
- Cadence: 10 s (`AGENT_BUS_SAMPLE_S`). Display readers accept a snapshot up to 30 s old.

### 3.2 NVML binding

NVML is the primary source because one call path covers compute and graphics processes (and the ALL list), with a
return code per call, without forking a process or parsing text. `nvidia-smi --query-compute-apps` lists compute
processes only, which is why the fallback needs `-q -d PIDS` as well. Cost does not decide it: a production-set
sweep takes 137–150 ms median and one `nvidia-smi --query-compute-apps` 165–182 ms (2.4); the fallback's three
`nvidia-smi` calls took 404 ms median together (2.2).

- `ctypes` with explicit `argtypes`/`restype` for each symbol, resolved by name at load (`…_v2` init/handle calls,
  `…RunningProcesses_v3` with the `nvmlProcessInfo_v2_t` layout above); a missing symbol means NVML is unusable and
  the sampler uses the fallback.
- `nvmlInit_v2` once per sampler process. Cold start (init, handles, first sweep) is timed and logged apart from
  steady sweeps.
- Every return code is checked. `INSUFFICIENT_SIZE` on a process list grows the buffer to the reported count plus
  margin and retries; anything else nonzero for a GPU makes that GPU `unknown` in this sample.
  `UNINITIALIZED`, `GPU_IS_LOST`, `RESET_REQUIRED` or a handle error re-initializes and re-acquires all handles
  before the next sample.
- MIG: `nvmlDeviceGetMigMode`. A GPU is `ok` only when the call succeeds and reports MIG disabled. MIG enabled, a
  nonzero return code, or a mode that cannot be read makes it `unknown`, since the per-device process lists then need
  per-instance handles.
- Allocations outside the compute and graphics lists: each sample also calls the process detail list with
  `NVML_PROCESS_MODE_ALL` and records pids with nonzero memory that neither list had (`other`). Each GPU carries
  `unattributed_mb` = `mem_used` minus the memory of the processes in the compute and graphics lists (each pid
  counted once). The page shows a GPU as owner unknown when `unattributed_mb` exceeds 2048 or it has `other`
  entries; 3.3 uses the same two tests.
- Fallback when NVML cannot be loaded or initialized: the sampler runs `nvidia-smi --query-gpu` (with
  `mig.mode.current`), `--query-compute-apps` and `-q -d PIDS` itself at the same cadence and writes the same file
  with `source: nvidia-smi`: `unattributed_mb` from `memory.used` minus the listed processes' memory, MIG as above (a
  GPU is `ok` only when the mode reads `Disabled`), and `other` always empty, since `nvidia-smi` has no ALL list.
  Memory no listed process accounts for is never shown as free.
- What the fallback cannot see: an allocation that only the ALL list shows. Under NVML it is an `other` entry and
  holds a release at any size; under the fallback it is only part of `unattributed_mb`, so it holds only above the
  2048 MiB margin. A 512 MiB allocation visible only in the ALL list holds an NVML release and passes the fallback's.
  The margin stays at 2048 MiB; this is the fallback's stated limit.

### 3.3 Fresh-sample rule for release verification and exclusive handoff

The 30 s display freshness is not enough for decisions: a snapshot can predate the event it is meant to confirm, or
be the last one a stalled sampler wrote. This rule is about correctness and holds whatever a query costs or does to
timing.

Which sample a decision may use:

- A check begins when a release check starts after the job has ended, or when a run enters `waiting-handoff`. The
  supervisor then records `check_started_mono` on the node's monotonic clock and the node's `boot_id`, and keeps both
  in the run's state file, so they survive passes and supervisor restarts. When the node's current `boot_id` differs
  from the recorded one, the check begins again.
- A qualifying sample has the recorded `boot_id`, a `started_mono` later than `check_started_mono`, covers every
  target GPU's UUID with `state: ok` (for a handoff, the target GPUs are the booked GPUs), and is at most 30 s old at
  the moment of the decision (`now_mono − ended_mono`, three cycles, `AGENT_BUS_DECISION_MAX_AGE_S`). With 10 s
  sampling that is the next cycle. The age limit means a stalled sampler's last clean snapshot cannot authorize a
  release or a handoff decided later.
- Expiry: a sample qualifies only for the state of the board when it started. While a release or handoff also waits
  for other board entries on its GPUs to exit, the supervisor resets `check_started_mono` to the current monotonic
  time in the pass that first observes the last of those entries gone, and the decision needs a sample started after
  that. A sample is used only in the pass that reads it; one that a pass cannot act on is not kept for a later pass.
- A process in that sample is matched by uid and start ticks (pid plus start ticks, so a reused pid is not mistaken
  for the job's).

Release (the job has ended: slice gone twice or unpopulated, recorded escapes gone by identity, as in v2.0.8):

- The decision is v2.0.8's `gpu_release_check`, fed from the snapshot. A process of ours on a target GPU does not
  hold the release when another live run of ours positively owns it by its records, or when the owner confirmed it is
  not this run's; any other process of ours holds and leads to needs-reconcile. Another user's process does not hold a
  release.
- Reconciliation stays per GPU: GPUs with nothing unattributed are released individually (`gpus_released`) while the
  others stay held (`held_gpus`).
- The entry stays `stopping`, with the claim and supervisor kept and the held GPUs claimed, while any of these holds:
  no qualifying sample; a target GPU missing from the sample or `unknown`; a process whose identity is unknown
  (`start_ticks: null`, owner unreadable); on a target GPU `unattributed_mb` over 2048 or any `other` entry (up to
  2048 MiB without `other` entries is taken as driver and context overhead and does not hold); the sampler failing.
- Nothing is released early and checked later: `finish()` archives the entry and notifies the requester
  (`runner.py` line 1224), so every check happens before it.

Exclusive handoff:

- The supervisor starts an exclusive job only from `waiting-handoff` (the `waiting-handoff` branch of the supervisor
  pass, `runner.py` around line 1573, which calls `handoff_waits` and then `start_main`). Every reason not to start
  keeps the run in `waiting-handoff` with the reason in `handoff_waits`: no qualifying sample, a target GPU missing or `unknown`, an identity unknown, unattributed memory or `other` entries as for
  a release, or any process of anyone on a booked GPU.
- In the pass that launches, the supervisor reads the board again and starts the job only if that read shows no
  other entry on the booked GPUs and the sample still qualifies against the current `check_started_mono`.

Both sources:

- The decision reads only the snapshot's fields (`state`, `procs`, `unattributed_mb`, `other`), so `source: nvml`
  and `source: nvidia-smi` pass through identical code and thresholds. What differs is what each source can see:
  an allocation visible only in NVML's ALL list holds under the fallback only above the 2048 MiB margin (3.2).
- Both sources hold on a GPU whose MIG mode is enabled or cannot be read (`state: unknown`).
- `/dev/nvidia*` file descriptors, `/dev/dri/renderD*` and MPS server pids are recorded as diagnostics on a held
  release (what the owner sees in `bus ls` and the notice); they never decide a release. Signaling is unchanged:
  only individually recorded processes of the run, through pidfd.

### 3.4 Timing bookings

The sampler keeps sampling every GPU during `benchmark-timing` bookings and does not pause on a booking's GPUs while
its timed command runs. The third run (2.4) found no excess of slow kernels after an NVML sweep or an `nvidia-smi`
query on the measured GPU: for the mean number of slow kernels ending within 150 ms of a query's start, the
all-events analysis rules out a ratio real/no-op above about 1.4 (NVML) and 1.7 (`nvidia-smi`). A pause would guard
against a harm that was not measured. A timing booking's exclusive run starts its command once its handoff passes
(3.3), as any exclusive run does.

### 3.5 Interface offered to gpupool

gpupool's `cotenancy.py` and its dispatcher's `box.sh` probe belong to the gpupool owner session and keep their own
`nvidia-smi` queries unless that session changes them; nothing in the rollout (5) depends on it. What they may read:

- The same-user snapshot of 3.1, at the path and with the fields listed there. A reader under the same uid on the
  node reads it directly; a remote probe reads it over ssh (`cat`), falling back to its own query when the file is
  absent or older than its tolerance.
- `seq` identifies a sample, so a reader that polls faster than the sampler records each sample once and can record a
  missing sequence number as a missing sample. Per-job attribution stays the reader's own: the snapshot carries pids,
  start ticks and memory, not gpupool jobs.
- The cadence is 10 s (6), coarser than `cotenancy.py`'s current 5 s.

### 3.6 Failure summary

| Situation | Sampler | Release | Handoff | Display |
|---|---|---|---|---|
| NVML works | NVML each cycle | wait for a fresh covering sample | same | ≤30 s snapshot |
| NVML unusable | `nvidia-smi` sweep each cycle | same; ALL-only allocations seen only above 2048 MiB | same | same, `source` shown |
| sample fails or older than 30 s, GPU unknown, identity unknown, unattributed memory | retries centrally with backoff | hold (`stopping`) | wait (`waiting-handoff`) | readings unavailable / owner unknown, nothing free |

## 4. Tests

- Binding: a fake NVML (C stub built in the test, or a ctypes shim) returning compute, graphics and ALL lists
  (a pid in both lists counted once; an ALL entry with memory and no context → `other`), `INSUFFICIENT_SIZE` with a
  larger count then success, a per-GPU error (that GPU unknown), `UNINITIALIZED`/`GPU_IS_LOST` (re-init and handle
  re-acquisition), MIG enabled (unknown); NVML missing → `nvidia-smi` source; return codes of every call checked.
- Snapshot: atomic write; `seq` monotonic; `started_mono`/`ended_mono`/`boot_id` present; start ticks recorded;
  a vanished pid → `start_ticks: null`.
- Fresh-sample rule: a check started after a sample does not use it, waits for the next, and decides on one that
  covers every target GPU with `state: ok`; a different boot id → not used; a reused pid with other start ticks → not
  ours; a sample whose `ended_mono` is more than 30 s old at the decision → not used (a sampler stopped after one
  clean sample authorizes nothing); `check_started_mono` survives a supervisor restart; a sample that qualified
  before the last other board entry on the GPUs was observed gone → not used, the next one after that pass is.
- Release: a sample missing one target UUID, a GPU unknown, an identity unknown, unattributed memory, a failing
  sampler → held (`stopping`, claim kept, supervisor alive); a process of ours positively attributed to another live
  run, or confirmed by the owner, → does not hold; an unattributed one → needs-reconcile on its GPU only, the other
  GPUs released; `unattributed_mb` 2048 → releases, 2049 or any `other` entry → held.
- Handoff: each of the same conditions keeps the run in `waiting-handoff` (never `stopping`) and the job unstarted;
  a board entry that appears on a booked GPU between the sample and the launch pass → not started.
- Both sources: the same snapshot fields with `source: nvml` and `source: nvidia-smi` → the same decision; a 512 MiB
  allocation present only in the ALL list → NVML source holds the release, the fallback (which sees it as 512 MiB of
  `unattributed_mb`) releases; MIG enabled, or unreadable (NVML error or an unparsable `nvidia-smi` value), → unknown
  and held under both sources; no direct driver query from any reader of `bus` (fake `nvidia-smi` and fake NVML count
  calls: zero outside the sampler).
- v2.0.7 cases, present in v2.0.8, on the snapshot path: an EGL-only process of ours keeps the run from releasing;
  another user's graphics process blocks an exclusive handoff; nothing outside the run's records is signaled.
- della-tridao: the full suite (systemd) and real-driver tests (`AGENT_BUS_TEST_REAL_SMI=1`), including one NVML
  sample compared with `nvidia-smi -q -d PIDS` taken at the same moment.

## 5. Rollout, smallest step first

Both steps build on tag v2.0.8 (`63a8926`) and are deployed outside booked timing windows. Each step first runs the
Mac suite (`-j 1`) and the della-tridao full suite with systemd and real-driver tests.

1. Shared per-node snapshot on the current `nvidia-smi` queries (the fallback path as the only path), at 10 s.
   - Start the sampler service first and verify that it writes a snapshot with `source: nvidia-smi`, younger than
     30 s, covering every GPU the node's live runs and bookings target.
   - Then switch the readers: `bus upgrade --build` (supervisors re-exec onto the snapshot for utilization samples,
     release checks and handoff waits), the private page restarted, the public feed's collect switched. None of them
     queries the driver afterwards. This removes the per-run and per-reader queries of `bus` and its pages; gpupool's
     queries continue as they are.
   - Verify `bus doctor`, the snapshot's freshness, the node's `nvidia-smi` rate from our account, and that live
     runs stay up.
   - Rollback: every reader back to the previous build's direct queries (supervisors re-exec, page restarted, feed
     reverted); stop the sampler only after every reader is back on direct queries.
2. Switch the sampler's source to NVML once step 1 has run cleanly.
   - Verify a snapshot with `source: nvml`, younger than 30 s, covering every target GPU, then the same checks as
     step 1.
   - Rollback to step 1: the sampler goes back to the `nvidia-smi` source and keeps running, and the readers stay on
     the snapshot.

## 6. Settled questions

- Cadence: 10 s. gpupool may read the snapshot at that rate (3.5).
- Immediate samples: a releasing or handing-off supervisor waits up to one cycle; a request for an immediate sample
  (a signal to the sampler) is deferred and not part of this design.
- Margin: release and handoff hold on `unattributed_mb` over 2048 MiB, the page's "in use" margin, with the
  fallback's limit stated in 3.2.
- Deploys: both rollout steps go out outside booked timing windows.
