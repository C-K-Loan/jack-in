# Contributing to cct

Thanks for helping. cct is a stdlib-only Python CLI (shipped as one `cct.pyz`); all tooling below is dev-only. Please read `README.md` first (`docs/REFERENCE.md` has the details), and `SECURITY.md` before reporting anything security-related (never in a public issue).

## Dev setup

Requirements: Python **3.10** (the floor; shipped code must run on it), tmux, git, make.

```sh
python3.10 -m venv .venv
. .venv/bin/activate
pip install -e ".[dev]"      # pinned ruff, mypy, coverage, pytest, xdist, hypothesis, pytest-cov
```

Develop on 3.10 even if you also have a newer Python. 3.12-only syntax (for example an f-string that reuses its own quote character) passes locally on 3.12 and fails on the 3.10 floor. Run `python3.10 -m py_compile <file>` on every Python file you touch.

The dashboard's browser tests also need Playwright and its browsers; they print `skip: no playwright` and exit 0 when it is missing, which looks green but tests nothing. Install Playwright in a separate venv and run the dash tests with it (see `dash/README.md`; the sharded runner is `dash/tests/run_sharded.py`).

## The commands

All of these are `make` targets (each target has a one-line comment in the `Makefile`). GitHub CI is manual-only for now, so run them yourself.

| Command | What it does | When |
|---|---|---|
| `make prepush` | A quick check: changelog guard, ruff on the files your branch changed, mypy, every `srcscan` test, and the test files you touched. Writes a stamp for HEAD. Needs a clean working tree. | Before **every** push or PR update |
| `make pragma` | Audits `# pragma: no cover` tags | Before every push |
| `python -m pytest test/test_x.py` | The tests for the files you touched | While developing |

The `Makefile` also has the full gate (`check`), the whole suite (`test`), coverage (`cov`), opt-in live tests and `deep`; they are slow or spend model turns, and were not run while writing this file.

## Coverage rule: 100% line and branch

`make cov` fails below **100% line and branch coverage** over `cct/`, `plugins/`, `test/` and `scripts/` (`pyproject.toml`, `[tool.coverage.report] fail_under = 100`). Every new line and every new branch needs a test that runs it. Do not lower the number or add `omit` entries to get around it.

- A `# pragma: no cover` is allowed only with an approved tag; `make pragma` audits them.
- Code that cannot run in the default suite must not exist as an untested branch. Prefer restructuring so both arms are reachable.

## Lint, types and style

- `ruff` with `select = ["ALL"]` and a curated ignore list (each ignore carries its reason in `pyproject.toml`), plus `ruff format --check`. Line length 100.
- `mypy --strict` on the `cct` package.
- Keep shipped code stdlib-only. Dev tools never become a runtime dependency.
- Error messages name the fix ("what to run next"), not just the failure.

## Tests

- Tests live in `test/`, one file per area (`test_<area>.py`). Fixtures of real engine output live in `test/fixtures/`.
- Tests must be hermetic: no network, no real engine, no model calls, no writes to your real home or state directory. Use the temporary directories and the dummy engine (`test/dummy-engine/`) the existing tests use; integration tests use an isolated tmux socket.
- Markers: `integration`, `chaos`, `slow`, `deep`, `srcscan` (see `pyproject.toml`). Tests that scan the source tree are marked `srcscan` and always run in `make prepush`.
- **Opt-in live tests** (they spend model turns, or need a real engine or podman) are gated by an environment variable and are listed in the coverage `omit` in `pyproject.toml`, so `make check` is green without them. Examples: `test/test_live.py` (`CCT_LIVE=1`), `test/test_tru_vibe_live.py`, `test/test_oc_live.py` (`CCT_LIVE_OC=1`: the installed opencode against a loopback fake model; `test/oc_live_harness.py` re-captures the screens), `make live-codex` (the installed codex against a loopback fake model, no login: it compares every screen, rollout and dash chat row with `test/fixtures/codex_live/<version>/`; after a codex update run it, read the drift, then save the new version with `make live-codex ARGS=--write`). A new live test must follow the same pattern: skipped by default, in `omit`, and a `make` target or a comment saying how to run it.
- The default gate must not get slower. No sleeps to "let it settle"; do not add slow tests to the default run.
- Property tests use `hypothesis` (`proptests/`, `test/test_prop_*.py`).

## New settings and environment variables

A new `CCT_*` environment variable or setting must be registered: run `python3 scripts/gen_known_keys.py`, give it a documentation line, and add it to `docs/CONFIG.md`. A test fails otherwise.

## Pull requests

- Branch off `main`; keep the PR small and about one thing.
- Title says what changes. The description says what and why, and how you tested it.
- Paste the last line of a green `make prepush` into the PR description.
- Update the CLI help or the relevant doc for any user-visible change, and add a changelog fragment (`changelog.d/<slug>.md`, see Changelog below); never edit `CHANGELOG.md` itself.
- No secrets, tokens, hostnames, personal paths or addresses in code, tests, fixtures, logs or screenshots. Use synthetic data.
- Security problems: follow `SECURITY.md`, do not open a public PR.

## Changelog

`CHANGELOG.md` follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and [Semantic Versioning](https://semver.org/spec/v2.0.0.html), but **a PR does not edit it**: concurrent PRs all edited the same lines and conflicted. Add a fragment `changelog.d/<slug>.md` instead:

```
section: Fixed
- One plain-language sentence saying what changed for a user and why.
```

`section:` is one of `Added`, `Changed`, `Deprecated`, `Removed`, `Fixed`, `Security`, `Behaviour changes`; one or more `- ` bullets follow (continuation lines indented by two spaces); a PR with two sections adds two fragments. `make prepush` runs `scripts/changelog_guard.py`: a direct `CHANGELOG.md` edit is refused with `add changelog.d/<slug>.md instead`, and an unknown section tag or an empty fragment fails. If your branch already edits `CHANGELOG.md`, move the bullet into a fragment on your next rebase and drop your `CHANGELOG.md` hunk.

`python3 scripts/changelog_assemble.py --check` validates the fragments. The maintainer assembles them into `CHANGELOG.md` at release; see `changelog.d/README.md`.

## Licence and contribution terms

The licence is MIT, see [LICENSE](LICENSE).
