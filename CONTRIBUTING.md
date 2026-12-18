# Contributing to Cruxible

Thanks for your interest in contributing! This document covers the basics.

## Development Setup

```bash
git clone https://github.com/cruxible-ai/cruxible.git
cd cruxible
uv sync --all-packages --all-extras
```

## Running Tests

```bash
uv run pytest -n auto --dist loadfile   # the whole suite
uv run pytest tests/test_claims -v      # a selection
```

CI splits the suite into parallel jobs by test file. `CRUXIBLE_TEST_SHARD=i/N`
(1-based) keeps only the files of shard `i` of `N`; unset, nothing is left out.
Each file lands in exactly one shard, balanced by the per-file seconds in
`tests/support/shard_durations.json` when that table exists, else by test
count. To rerun one CI shard locally:

```bash
CRUXIBLE_TEST_SHARD=2/4 uv run pytest -n auto --dist loadfile
```

CI also writes each shard's per-file seconds (`CRUXIBLE_TEST_DURATIONS_OUT`)
and uploads them; `tests/support/sharding.py` shows how to merge them into a
new table.

The provider-runtime tests (provider installation, package index) run against
a [cruxible-providers](https://github.com/cruxible-ai/cruxible-providers)
checkout, as CI does at the commit pinned in `.github/workflows/ci.yml`. Point
`CRUXIBLE_PROVIDERS_CHECKOUT` at one and install its runtime; without the
variable those tests skip:

```bash
export CRUXIBLE_PROVIDERS_CHECKOUT=../cruxible-providers
uv pip install "$CRUXIBLE_PROVIDERS_CHECKOUT/packages/cruxible-provider-runtime"
```

The CI and PyPI workflows check out the kits commit in
`scripts/kits_release.json` and run its `python scripts/kits.py check` with
the candidate Cruxible virtual environment first on `PATH`. The checker commits
each preview on a fresh daemon, verifies the installed receipt offline, and
previews the automation and recipes. Index providers need PyPI access. Cruxible
checks their exact wheel and embedded lock hashes against the kit manifest.
A locally rebuilt wheel can have different bytes.

To reproduce the daily GHCR check for one kit, run
`uv run python scripts/check_kit_install.py security`. It pulls the latest
published version and verifies a fresh commit against that exact pull. Pass
a local kit directory instead to test the same path before publishing.

Some tests pin golden outputs (public contract and HTTP snapshots, wire
catalogs, served surfaces). If a change intentionally shifts a pinned shape,
regenerate it with the matching `scripts/update_*.py` updater and review the
resulting diff as part of the change.

## Code Quality

```bash
uv run ruff check src packages/cruxible-client/src tests    # lint
uv run ruff format src packages/cruxible-client/src tests   # format
uv run mypy src packages/cruxible-client/src                # type check
```

## Pull Requests

1. Fork the repo and create a branch from `main`
2. Make your changes with tests
3. Ensure `scripts/ci_parity.sh` passes (lint, format, type check, tests and the version lockstep, as CI runs them)
4. Open a pull request with a clear description of what and why

## Reporting Issues

Open a GitHub issue with:
- What you expected
- What happened
- Steps to reproduce
- Cruxible version (`cruxible --version`)

## License

By contributing, you agree that your contributions will be licensed under the Apache License 2.0.
