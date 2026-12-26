# Daemon memory and allocator comparison

Keep the default allocator in generated launchd and systemd services.
`PYTHONMALLOC=malloc` saved memory after the first `next`, but the saving
reversed on repeated reads. The median final footprint was 522.2 MiB higher
with malloc on the same code. The short-run timings met the 25% limit.

## Five-stage workload

The comparison used baseline `372d5f671` and the cache fixes through
`11923b05e` on macOS ARM64 with CPython 3.12.10. Generation 841 contained
roughly 10,000 Claims. Each trial used a fresh process and an isolated APFS
clone. Each configuration ran three times, rotating its position in the run
order. All trials saw the same accepted head and returned three items for `next`.

Cells give median **current physical footprint / lifetime peak in MiB** and
wall time for the indicated stage. The final row measures the call to
`sys._debugmallocstats()` after `next`. Malloc does not report pymalloc arenas.

| Stage | Main + pymalloc | Fixes 1–2 + pymalloc | Fixes 1–2 + malloc |
|---|---:|---:|---:|
| Imports | 173.0 / 173.0 · 1.23 s | 171.7 / 171.7 · 1.13 s | 172.7 / 172.7 · 1.18 s |
| Open | 647.4 / 849.3 · 11.81 s | 698.3 / 795.2 · 10.87 s | 469.4 / 811.5 · 11.80 s |
| Cold orient | 1665.1 / 1665.1 · 45.78 s | 1583.8 / 1583.8 · 41.52 s | 1368.2 / 1368.2 · 44.85 s |
| Second orient | 1775.7 / 1775.7 · 13.46 s | 1584.7 / 1584.7 · 8.14 s | 1383.2 / 1383.2 · 8.94 s |
| Next | 2837.6 / 3322.0 · 107.01 s | 2720.0 / 3036.5 · 97.36 s | 2543.4 / 3314.6 · 105.88 s |
| Allocator stats after next | 2838.0 / 3322.0 · 66.56 ms | 2720.0 / 3036.5 · 9.85 ms | 2543.4 / 3314.6 · 0.22 ms |

With the fixes in place, malloc reduced current footprint by 32.8% at open,
13.6% at cold orient, 12.7% at the second orient and 6.5% at `next`. Median
latency rose by 8.5%, 8.0%, 9.85% and 8.8% respectively. The largest rise was
under the 25% limit. The `next` peak rose by 278.1 MiB (9.2%). With default
pymalloc, the fixes reduced the arena count after next from 2,172 to 1,976
and the size of allocated blocks from 1,083.0 MiB to 991.1 MiB.

## Repeated reads

The follow-up added two more `orient`/`next` pairs in each process, using
the same head and evaluation time across configurations. The results for the
fixes are medians of three trials each, separate from the five-stage workload.

| Longer trial | Main¹ | Fixes 1–2 + pymalloc | Fixes 1–2 + malloc |
|---|---:|---:|---:|
| First next | 2836.9 / 3318.4 · 105.13 s | 2719.8 / 3035.6 · 107.38 s | 2571.8 / 3289.8 · 109.80 s |
| Third orient | 2889.5 / 3318.4 · 14.22 s | 2730.3 / 3035.6 · 10.48 s | 2607.2 / 3289.8 · 10.83 s |
| Second next | 2998.7 / 3318.4 · 59.63 s | 2584.8 / 3076.0 · 56.30 s | 3216.0 / 3289.8 · 64.18 s |
| Fourth orient | 2998.7 / 3318.4 · 14.55 s | 2584.9 / 3076.0 · 8.92 s | 3216.4 / 3289.8 · 10.34 s |
| Third next | 3011.5 / 3318.4 · 56.87 s | 2730.7 / 3076.0 · 56.82 s | 3252.9 / 3289.8 · 64.80 s |

¹ Main is one reference trial for the longer sequence. The allocator
decision compares the two fixed configurations. The measurements are from
macOS. Linux allocator behavior remains unmeasured.

All three longer trials under malloc ended between 3,227.9 and 3,254.7 MiB.
With pymalloc the range was 2,677.8 to 2,733.6 MiB. Malloc raised the final
median footprint by 19.1%, the peak by 6.95% and the final call’s latency
by 14.0%. A service that lives across requests needs a sustained reduction.
These readings do not establish a production ceiling.

## Reproduce

From the fixed checkout on macOS with APFS, set `STATE_ROOT` and
`INSTANCE_ID` in the shell environment. The driver copies
only the selected instance, trust and daemon directories, removes copied
locks, and opens a new disposable copy for each trial. Output is JSON Lines.

```sh
(
  set -eu
  scratch=$(mktemp -d /tmp/cruxible-profile.XXXXXXXX)
  trap 'rm -rf -- "$scratch"' EXIT
  mkdir "$scratch/main"
  git archive 372d5f671 src packages/cruxible-client/src | tar -xf - -C "$scratch/main"
  UV_PROJECT_ENVIRONMENT="$scratch/venv" uv run --locked --all-packages --all-extras \
    --python 3.12.10 python benchmarks/daemon_memory.py --baseline "$scratch/main" \
    --state-root "$STATE_ROOT" --instance-id "$INSTANCE_ID" --runs 3
)
```

Use `--extra-pairs 2` to add the repeated reads. The benchmark calls the
service functions directly. It does not start a daemon or install a unit.
