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

## Batch 2A follow-on: warm SQLite-served and cold fallback

Following the cache-ownership foundation through `11923b05e`, Batch 2A
(`f93ee90e1..9135bafbb`) streamed verified replay-checkpoint prefix records,
replaced the unbounded `inst._settled_candidates` strong dictionary with weak
aliases and compact review summaries, added a 64 MiB LRU parse bound and
rebuild suspension to `_RequestCarrier`, and tightened the parse, slot, tree
and per-instance cache budgets.

Both tables below compare `main` (`372d5f671`) against `9135bafbb` under
default pymalloc on macOS ARM64 with CPython 3.12.10 at generation 843
(`bb1d00bf3a88`, three rotated trials per arm on isolated APFS clones).

### Warm SQLite-served workload (`--workload warm`)

Re-aligns only the disposable clone's `cursors.reobs_journal` inode so
`exhaust/next/facts/state.sqlite3` serves `orient` and `next` as an in-place
daemon does, then reads 200 live Subjects via `get`.

| Stage | Main (`372d5f671`) | Batch 2A (`9135bafbb`) | Arena / alloc MiB delta |
|---|---:|---:|---|
| Imports | 175.7 / 175.7 · 1.35 s | 173.9 / 173.9 · 1.19 s | 62 → 62 · 60.8 → 60.9 MiB |
| Open | 646.1 / 853.3 · 12.31 s | 359.3 / 359.3 · 11.10 s | 503 → 156 · 110.5 → 150.4 MiB |
| Warm orient 1 | 852.9 / 868.8 · 11.74 s | 385.9 / 385.9 · 11.36 s | 537 → 174 · 521.4 → 163.9 MiB |
| Warm orient 2 | 853.3 / 868.8 · 59.4 ms | 386.0 / 386.0 · 48.1 ms | 537 → 174 · 521.4 → 163.9 MiB |
| Warm next | 853.3 / 868.8 · 29.7 ms | 386.0 / 386.0 · 28.5 ms | 537 → 174 · 521.4 → 164.0 MiB |
| 200 × get | 1189.8 / 1189.8 · 10.52 s | 515.8 / 515.8 · 10.51 s | 763 → 258 · 753.8 → 253.4 MiB |

Across the warm serving lifecycle, Batch 2A cut steady footprint by **44.4%**
at `open` (**-57.9%** peak), **54.8%** after `orient` and `next`
(853.3 → 386.0 MiB), and **56.7%** after 200 `get` calls (1189.8 → 515.8 MiB,
-674.1 MiB) with equal or lower latency at every stage.

### Cold fallback workload (`--workload cold`)

Exercises the full `_oracle_claim_rows` fallback when `claim_facts` is bypassed
(as on a cold clone or fallback request).

| Stage | Main (`372d5f671`) | Batch 2A (`9135bafbb`) | Arena / alloc MiB delta |
|---|---:|---:|---|
| Imports | 174.7 / 174.7 · 1.29 s | 174.6 / 174.6 · 1.24 s | 62 → 62 · 60.8 → 60.9 MiB |
| Open | 647.1 / 851.6 · 11.88 s | 315.2 / 322.1 · 11.13 s | 505 → 156 · 110.5 → 150.4 MiB |
| Cold orient | 1832.2 / 1832.2 · 47.24 s | 1535.3 / 1616.3 · 56.54 s | 1278 → 1163 · 934.6 → 341.0 MiB |
| Second orient | 1875.8 / 1876.0 · 14.07 s | 1432.1 / 1616.3 · 21.28 s | 1278 → 1163 · 1031.4 → 342.0 MiB |
| Next | 2839.1 / 3309.1 · 118.15 s | 2035.1 / 2368.2 · 118.86 s | 2174 → 1529 · 1081.8 → 382.0 MiB |

On the cold fallback path, Batch 2A cut `open` peak by **62.2%**
(851.6 → 322.1 MiB), `next` steady footprint by **28.3%** (2839.1 → 2035.1 MiB,
-804.0 MiB), `next` peak by **28.4%** (3309.1 → 2368.2 MiB, -940.9 MiB), and
allocated Python blocks after `next` by **64.7%** (1081.8 → 382.0 MiB), while
keeping `next` elapsed time flat (+0.6%). Cold `orient` re-parses more Claims
under the 64 MiB Claim parse budget (+7.2 s on second cold `orient`), while
warm `orient` serves from SQLite in 48 ms.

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

Use `--workload warm --skip-malloc` for the warm SQLite-served workload, and
`--extra-pairs 2` to add repeated `orient`/`next` pairs. The benchmark calls
the service functions directly. It does not start a daemon or install a unit.
