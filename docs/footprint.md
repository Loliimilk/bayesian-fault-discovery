# Local store resource check

**Status of the recorded run: blocked after cleanup.** All 16 client
requests succeeded. The Windows host fell below the memory guard after the
store had been removed. This run does not qualify the machine for Kind.

## Reproduce

Use the [local setup](setup.md), a Linux amd64 engine with cgroup v2,
and a Windows or Linux shell on the same machine. Avoid remote Docker
contexts. A WSL shell measures Linux as its host. Run from Windows to
measure Windows headroom. Keep the same background workloads or record
the differences. Do not start a parallel test or cluster.

```sh
python -B tests/test_footprint.py
python -B tools/measure_footprint.py
```

The [runner](../tools/measure_footprint.py) uses a new Compose project,
private volumes and a random loopback port. A network-disabled observer
runs from the pinned PostgreSQL image. It has no host mounts or Docker
socket. Each of the 11 long-running targets has a read-only counter
reader running as an unprivileged user. The five initialization jobs
finish before sampling. The store is torn down before the last window.
Existing projects and engine settings are left alone.

For offline analysis, replace RUN_ID with the suffix printed by the runner.

```sh
python -B tools/measure_footprint.py --report runs/footprint-RUN_ID
```

Keep the output directory private. It includes HTTP bodies, synthetic
keys and database snapshots. Each raw frame is saved before checking
resource limits. Exit 2 indicates a resource stop during measurement or
an incomplete offline report. Other errors also require investigation.
The offline command recomputes counters, checks completed phase summaries
and labels partial windows. Only a successful run writes `complete.json`.

## Measurement protocol

* Sample nine points per window with a minimum interval of one second.
  Measure the engine before the store, idle with all targets healthy,
  during a functional check and after store removal. Build, initialization,
  reconciliation and teardown are outside the measured windows.
* During the functional window, start one Seattle listing followed by
  one checkout per interval, sequentially, with a new key for each order.
  A slow pair extends its interval. Check all 80 products and the $699.99
  receipt. Require eight matching orders and authorizations at restore.
  This rate is independent of the planned [load profile](design.md).
* Host and Linux CPU are average busy percentages of their own total
  processor time. [Counter definitions](../tools/footprint.py) exclude
  Linux iowait from busy time and avoid counting guest time twice. Stack
  CPU is the sum of each cgroup's change in `usage_usec` divided by its
  elapsed uptime in microseconds. One unit represents one fully busy CPU.
* Memory and swap for the store are the largest sampled sums of
  `memory.current` and `memory.swap.current` across the targets. Memory
  includes charged cache. These are sampled values, not continuous peaks.
  The reader processes and health checks contribute overhead. Host and
  engine totals overlap on a virtualized machine. Never add them together.
* Free disk uses the minimum available space on the system filesystem,
  workspace filesystem and observer root filesystem. A virtual disk can
  advertise much more space than its physical backing store. Check the
  actual backing drive separately. The runner also records `du -sk` for
  each data directory in `postgres-bytes.json` before teardown.
* Inspect start times and restart counters at both ends of each store
  window. Check cgroup CPU throttling, OOM kills and engine swap activity.
  Missing data or a counter reset must not be interpreted as zero.

## Observed values

Windows 11, Intel Core i7-12700H, 20 logical CPUs, 15.73 GiB usable RAM.
Docker Desktop with WSL 2, Linux x86-64, 20 CPUs, 5.79 GiB visible RAM
under a 6 GiB WSL limit, 2 GiB Linux swap. Engine 29.9.2, Compose 5.6.1,
Python 3.14.7. One other container was already running. A single local
observation cannot isolate the effect of unrelated activity.

| Metric | Before | Idle | Functional | After (partial) |
|---|---:|---:|---:|---:|
| Samples | 9 | 9 | 9 | 8 |
| Seconds | 8.004 | 8.003 | 8.003 | 7.003 |
| Host CPU, % | 12.49 | 23.85 | 38.02 | 41.51 |
| Engine CPU, % | 1.42 | 4.59 | 7.77 | 3.22 |
| Store CPU, cores | — | 0.2924 | 0.6849 | — |
| Store memory, MiB | — | 497.29 | 515.17 | — |
| Host available, MiB | 1,369.25 | 502.70 | 482.98 | 39.10 |
| Engine available, MiB | 3,929.91 | 3,597.41 | 3,581.87 | 3,837.09 |
| Store swap, KiB | — | 8 | 8 | — |
| Engine swap used, MiB | 0.250 | 0.559 | 0.559 | 0.555 |
| System disk free, GiB | 11.036 | 11.034 | 11.034 | 11.032 |
| Workspace free, GiB | 8.435 | 8.435 | 8.403 | 8.396 |
| Engine filesystem free, GiB | 925.813 | 925.584 | 925.583 | 925.812 |
| Store restarts | — | 0 | 0 | — |
| Throttled periods / OOM kills | — | 0 / 0 | 0 / 0 | — |

The first three windows completed. No swap-in or swap-out page counter
increased inside any sampled window. Linux swap and the Windows page file
are separate. The largest frame collection span was 21 ms. Both store
windows had 11 healthy targets. All eight orders and authorizations
were reconciled and the five baseline hashes verified before cleanup.
The last window stopped at 39.10 MiB of available host RAM. The store
was already gone. These measurements do not identify the cause.

The original runner held per-database disk sizes until final success.
The stop left no durable values for those sizes. Saving them immediately
and offline replay were added after this run. The table uses only captured
filesystem counters. Free-space changes cannot be attributed to individual
databases.

## Decision for the next step

The measurement guards are local safety choices. Before launch require
at least 1 GiB available on the host and 1.5 GiB in Linux. After launch
stop below 256 MiB on the host or 512 MiB in Linux. Require 2 GiB free
on each observed filesystem throughout. These checks cover sample times
only. A successful measurement does not authorize cluster provisioning.

For the next toolchain preflight, first close this Compose project.
Use a provisional floor of **2 GiB available on the host and 1.5 GiB
in the engine** across a fresh window. The before-to-functional drop in
sampled minima was about 886 MiB on the host and 348 MiB in Linux.
Adding a 1 GiB working margin and rounding up to the next half GiB gives
these screening values. This is a conservative planning rule for a repeat
check, not a measured Kubernetes requirement. Keep the 2 GiB disk floor
after accounting for downloads and extraction on the actual backing drive.
Repeat the full check with stable background activity before deployment.
Measure the bare cluster separately before adding workloads or monitoring.
