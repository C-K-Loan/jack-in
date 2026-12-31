# QA-07: the single command surface. `make check` is IDENTICAL locally and in CI
# (the CI job calls these same targets — QA-08 pipeline smoke asserts that). All
# tooling is dev-only; the shipped cct.pyz stays python>=3.10 stdlib-only.
PY ?= python3
# GATE-RESTRUCTURE: the gate's pytest PLUGIN SET is PINNED, never ambient. Measured on
# the dev box: 10 plugins autoloaded from the shared user site, 7 of them declared
# NOWHERE in pyproject [dev] (rerunfailures, timeout, asyncio, anyio, typeguard, faker,
# langsmith) — a clean pinned runner loads 3. An undeclared plugin can silently change
# a result (rerunfailures RETRIES a failing test), so the gate would be measuring a
# different suite on every box. Autoload OFF + the three pinned plugins named explicitly
# makes dev box, the remote runner and CI load the identical set.
# SPT_NOENV=1 FOR THE SAME REASON THE PLUGIN SET IS PINNED: a package that need not be installed
# changes what the suite measures. xdist sets each worker's process title, and `setproctitle`
# rewrites the argv/environ area to do it, which CLOBBERS /proc/<worker>/environ -- only COLUMNS
# and LINES survive. `clip._read_environ` reads exactly that file, so test_clip's own-environ case
# is red on any host where the optional `setproctitle` happens to be installed and green where it
# is not (this box: not installed, so it passes here and fails on the gate host). SPT_NOENV=1 is
# the knob setproctitle documents for this. It is set on PYTEST so every leg inherits it rather
# than each target remembering, and it is a no-op where the package is absent.
PYTEST := PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 SPT_NOENV=1 $(PY) -m pytest \
	-p xdist.plugin -p xdist.looponfail -p pytest_cov.plugin
# PAR: xdist worker count for the det suite. Default 6 shards the ~8min serial run
# to ~2:15 on this box; N=0 runs serial/in-process (equivalence baseline). Per-test
# Iso isolation (own RUNID → own sandbox/socket/canary) makes workers parallel-safe.
# FLEET RULE (2026-10-05): a serialized heavy run exports PYTEST_XDIST_WORKERS, and the cap is
# worthless if the Makefile ignores it — measured load 43 on 32 cores from three concurrent
# xdist gates. Read it here so every caller honours it without having to remember.
N ?= $(or $(PYTEST_XDIST_WORKERS),6)
PYTEST_EXTRA ?=
# COV_CONTEXT=--cov-context=test records WHICH test ran each line (the full gate sets it; then
# `_scripts/select_tests.py build-map` turns .coverage into the file -> tests map the selector reads).
COV_CONTEXT ?=

.PHONY: check-before check-after cov-canary cov-report cov-one dash-srv-lint dash-cov live-vibe live-forms deep dash-visual dash-visual-update prepush install-completion install-tmux-helpers check ci lint format-check type test test-live bench cov pragma dash-ruff pyz plugin-zips pyz-check contract apps-contracts actionlint mutations-refresh changelog-check clean

prepush:                    ## ~60 s pre-push check (lint, mypy daemon, srcscan + touched tests); stamps HEAD for the queue
	_scripts/prepush.sh

live-vibe:                  ## LIVE Vibe micro-tests (ministral-3b, ~6 short turns, sandbox home, cap 0.30 EUR): on demand, from a bare human shell, never in the gate
	taskset -c 4-7,12-15 nice -n 10 $(PY) bench/live_vibe.py

live-forms:                 ## LIVE form micro-tests (Haiku, ~6 short turns): on demand / before a release, from a bare human shell, never in the gate
	taskset -c 4-7,12-15 nice -n 10 $(PY) bench/live_forms.py

# --- developer gate: everything a merge must pass -------------------------------
# three parts, so that the export can run them one by one (scripts/export_release.py)
check: check-before cov check-after
	@echo "make check: all QA gates green"

check-before: lint format-check type

check-after: pragma pyz-check apps-contracts dash-ruff

# the interpreter with Playwright. A comment behind the value would leave its spaces in the value.
DASH_PY ?= python3   # a python3 with Playwright

deep:                       ## formal/ proof models (~30 s) + proptests/ at the deep profile + the dash end-to-end deep set (dash/tests/deep_e2e_*.py, only where Playwright is installed); weekly and before a STABLE tag, never in the PR gate
	$(PY) -m formal
	CCT_PROP_PROFILE=deep PYTHONPATH=test$(if $(PYTHONPATH),:$(PYTHONPATH)) PYTEST_ADDOPTS="-p conftest" $(PY) -m pytest proptests -p no:cacheprovider -o addopts="-q"
	cd dash && PLAYWRIGHT_BROWSERS_PATH=$(HOME)/.cache/ms-playwright $(DASH_PY) tests/run_sharded.py tests/deep_e2e_*.py

# VISUAL BASELINE (hard rule "no visible change" for the Fable lanes): Playwright pixel diffs of every dash view/tab/modal, desktop + phone, light + dark, against
# dash/tests/visual/baseline/. On the lab box only. A SEPARATE target, not part of the PR gate leg: ~1.5-2 min at 4 jobs. Any differing pixel fails; the expected/actual/diff
# images go to dash/tests/visual/out/ (CCT_VISUAL_OUT). The CLI goldens (--help of every verb + key outputs) are test/test_cli_golden.py and run in the normal suite.
# dash-visual-update rewrites the baseline: an INTENDED look change only, with the changed pictures in the PR for a human look. See docs/VISUAL-BASELINE.md.
DASH_VISUAL_JOBS ?= 4
dash-visual:                ## visual baseline: pixel-diff every dash view against dash/tests/visual/baseline (the lab box, ~2 min, separate from the PR gate)
	cd dash && PLAYWRIGHT_BROWSERS_PATH=$(HOME)/.cache/ms-playwright $(DASH_PY) tests/visual_baseline.py --jobs $(DASH_VISUAL_JOBS)

dash-visual-update:         ## REWRITE the visual baseline (intended look changes only; never to turn a failing run green)
	cd dash && PLAYWRIGHT_BROWSERS_PATH=$(HOME)/.cache/ms-playwright $(DASH_PY) tests/visual_baseline.py --update --jobs $(DASH_VISUAL_JOBS)

mutations-refresh:          ## G4: rewrite every mutation arm's `after` from the current files (anchors that match once); commit the JSON
	$(PY) _scripts/mutate.py --record-context

apps-contracts:             ## MONOREPO.md: the engine's published contracts + the dash consumer test (fast, no tmux/network/model)
	$(PY) contracts/check.py
	cd dash && $(PY) tests/test_dash_contract_cct.py

# --- what CI runs (same targets; separated so the smoke can enumerate them) -----
ci: lint format-check type cov pragma pyz-check contract actionlint dash-ruff

lint:                       ## QA-01 ruff lint (select ALL, curated ignores) + the dash/srv bug-class set
	$(PY) -m ruff check cct/ plugins/ test/ conformance/ scripts/ _scripts/ bin/cct
	$(MAKE) dash-srv-lint

format-check:               ## QA-01 formatting is enforced, not just suggested
	$(PY) -m ruff format --check cct/ plugins/ test/ conformance/ scripts/ _scripts/ bin/cct

# dash/srv (dash refactor plan): the bug-class rule set of the dash ruff gate plus PLW0603 (no `global` rebinding in
# srv/), ZERO baseline. --isolated: the repo's select-ALL config is for cct/, not for moved dash code.
DASH_SRV_RULES := F,B,E9,PLE,PLW0603,PLW1509,PLW1510,PLW2901
dash-srv-lint:              ## ruff bug-class set on dash/srv, zero findings allowed
	$(PY) -m ruff check --isolated --target-version py310 --select $(DASH_SRV_RULES) dash/srv

# `make dash-cov`: the dash test leg with coverage on dash/srv ONLY. Every file named in dash/srv/COVERED must reach 100%
# line+branch, and so must every plugins/*/dash.py. Whole leg by default; DASH_COV_TESTS="tests/test_x.py ..." narrows it (then only what those tests reach is
# proven). DASH_COV_PY must have `coverage` and, for the browser tests, Playwright. A silent 0%
# cannot pass: every app test imports srv.facade, so a broken sitecustomize hook leaves facade.py short of 100%.
# Each run writes into its own .dash-cov/<epoch> folder (gitignored), so no data from an earlier run is mixed in.
DASH_COV_PY ?= $(DASH_PY)
DASH_COV_TESTS ?=
DASH_COV_EPOCH := $(shell date +%s)
DASH_COV_DIR ?= $(CURDIR)/.dash-cov/$(DASH_COV_EPOCH)
dash-cov:                   ## dash leg with coverage on dash/srv only; fail_under=100 line+branch for dash/srv/COVERED
	@$(DASH_COV_PY) -c "import coverage" || { echo "dash-cov: no coverage module in DASH_COV_PY=$(DASH_COV_PY)"; exit 2; }
	mkdir -p $(DASH_COV_DIR)
	cd dash && PLAYWRIGHT_BROWSERS_PATH=$(HOME)/.cache/ms-playwright COV_PLUGINS_ROOT=$(CURDIR) COVERAGE_PROCESS_START=$(CURDIR)/dash/srv/dash-cov.rc COVERAGE_FILE=$(DASH_COV_DIR)/.coverage PYTHONPATH=$(CURDIR)$(if $(PYTHONPATH),:$(PYTHONPATH)) $(DASH_COV_PY) tests/run_sharded.py $(DASH_COV_TESTS)
	cd dash && COVERAGE_FILE=$(DASH_COV_DIR)/.coverage $(DASH_COV_PY) -m coverage combine --rcfile=srv/dash-cov.rc $(DASH_COV_DIR)
	cd dash && COVERAGE_FILE=$(DASH_COV_DIR)/.coverage PYTHONPATH=$(CURDIR)/dash $(DASH_COV_PY) -m coverage report --rcfile=srv/dash-cov.rc --fail-under=100 --show-missing --include="$$(grep '\.py$$' srv/COVERED | sed 's|^|$(CURDIR)/dash/srv/|' | paste -sd, -),$(CURDIR)/plugins/*/dash.py"

type:                       ## QA-02 mypy --strict on the package
	$(PY) -m mypy

# PYTEST_EXTRA: the gate runner passes --deselect for each quarantined node id here (`test`
# only). `cov` reads test/quarantine.txt itself: scripts/quarantine.py runs the listed tests
# apart, coverage appended, so a failure there is reported and not red.
test:                       ## fast test run (no coverage instrumentation), sharded across N workers
	$(PYTEST) -n $(N) $(PYTEST_EXTRA)

test-live:                  ## LIVE: real claude sessions on the cheapest model (spends turns; opt-in)
	CCT_LIVE=1 $(PYTEST) -n 2 test/test_live.py

cov:                        ## QA-03 branch coverage, fail_under=100 (cct+test+scripts+plugins) — SHARDED (PAR)
	rm -f .coverage .coverage.* .cov-red.xml
	# PAR: pytest-cov (not bare `coverage run`) so xdist WORKER coverage is flushed
	# and combined at worker-finish — bare COVERAGE_PROCESS_START races `combine` and
	# drops worker data nondeterministically. COVERAGE_PROCESS_START still feeds the
	# cct SUBPROCESS coverage; PYTHONPATH lets each worker load sitecustomize.
	# --cov-fail-under=0 defers enforcement to `coverage report` (below) so cov_canary
	# runs first with its specific subprocess-death diagnostic (old flow preserved).
	# PYTHONPATH APPENDS, never replaces: a remote runner installs its pinned tooling with
	# `pip install --target` and carries it on PYTHONPATH (the only shape where a symlinked
	# `python3` under a stripped PATH can still import coverage — see docs/GATE.md). A bare
	# `PYTHONPATH=$(CURDIR)` here dropped that directory and the leg died `No module named
	# pytest`; with a venv on PATH it would instead have run and quietly lost one case.
	COVERAGE_FILE=$(CURDIR)/.coverage COVERAGE_PROCESS_START=$(CURDIR)/pyproject.toml \
	COV_PLUGINS_ROOT=$(CURDIR) \
	PYTHONPATH=$(CURDIR)$(if $(PYTHONPATH),:$(PYTHONPATH)) \
		$(PY) scripts/quarantine.py run -- env $(PYTEST) -n $(N) --cov=cct --cov=test --cov=scripts --cov=plugins --cov-branch \
		--cov-report= --cov-fail-under=0 $(COV_CONTEXT) -o junit_family=xunit1 --junit-xml=$(CURDIR)/.cov-red.xml
	$(MAKE) cov-canary cov-report

# one test of `cov` alone, the node id in $$COV_TEST, its lines added to .coverage
cov-one:
	rm -f .cov-one.xml
	COVERAGE_FILE=$(CURDIR)/.coverage COVERAGE_PROCESS_START=$(CURDIR)/pyproject.toml COV_PLUGINS_ROOT=$(CURDIR) PYTHONPATH=$(CURDIR)$(if $(PYTHONPATH),:$(PYTHONPATH)) $(PYTEST) --cov=cct --cov=test --cov=scripts --cov=plugins --cov-branch --cov-append --cov-report= --cov-fail-under=0 $(COV_CONTEXT) -o junit_family=xunit1 --junit-xml=$(CURDIR)/.cov-one.xml "$$COV_TEST"

cov-canary:
	$(PY) scripts/cov_canary.py      # instrumentation LOAD-BEARING: RED if subprocess coverage died

cov-report:
	# NAMED, NOT SILENCED: this step routinely prints
	#   CoverageWarning: Data file '.coverage.host-a.pidNNN.XXXX' isn't a coverage data file
	#   Combined 0 files, 1 file errored
	# over a TRUNCATED datafile left by a subprocess this suite SIGKILLs on purpose (SND-20).
	# It is benign and CANNOT fake a pass: a lost datafile can only make lines look UNCOVERED, so
	# with fail_under=100 its failure direction is RED, never green -- and cov_canary above is the
	# independent check that subprocess coverage lived at all. The real numbers come from the
	# primary .coverage that pytest-cov already combined, which is why the per-file table is
	# intact. NOT suppressed on purpose: a recurring benign error trains a reader to skip this
	# block, and that is exactly where a real one would hide.
	$(PY) -m coverage report         # enforces fail_under=100 (config)

pragma:                     ## QA-04 every no-cover pragma carries an allowed tag
	$(PY) scripts/pragma_audit.py cct plugins test scripts

dash-ruff:                  ## dash/ bug-class ruff (F,B,E9,PLE,..): fails only on findings above scripts/dash_ruff_baseline.json (--update to ratchet)
	$(PY) scripts/dash_ruff_gate.py

changelog-check:            ## changelog.d fragments valid, CHANGELOG.md not edited directly by this branch
	$(PY) scripts/changelog_guard.py

pyz:                        ## build the shippable artifact
	$(PY) scripts/build_pyz.py dist/cct.pyz
	cd dist && sha256sum cct.pyz > SHA256SUMS

plugin-zips:                ## build each optional plugin on its own into dist/plugins/<name>.zip
	$(PY) scripts/build_pyz.py --plugin all

pyz-check:                  ## QA-09/VER-07 reproducibility: two builds are byte-identical
	$(PY) scripts/build_pyz.py dist/cct.pyz
	$(PY) scripts/build_pyz.py dist/cct.pyz.2
	cmp dist/cct.pyz dist/cct.pyz.2
	@echo "pyz-check: reproducible (byte-identical rebuild)"

contract:                   ## QA-09/VER-08 v1 CMP fixtures pass against the built artifact
	$(PYTEST) test/test_cmp.py test/test_cmp10.py -q

actionlint:                 ## QA-08 lint the CI workflow files themselves
	@if command -v actionlint >/dev/null 2>&1; then actionlint; \
	else echo "actionlint not installed — CI provides it (skipped locally)"; fi

# Bash completion ships FROM THE REPO (etc/completion/cct.bash) and is installed on THIS host plus
# every ssh alias in COMPLETION_HOSTS (default: none; e.g. `make install-completion COMPLETION_HOSTS="a b"`). Re-run after changing the file. A host that
# is unreachable is reported and skipped, never fatal: the local install has already happened.
COMPLETION_HOSTS ?=
COMPLETION_DEST ?= .local/share/bash-completion/completions
# hosts whose login shell is zsh (the Mac): the native etc/completion/cct.zsh + a marked ~/.zshrc block
ZSH_COMPLETION_HOSTS ?=
install-completion:         ## install etc/completion/cct.bash locally and on COMPLETION_HOSTS
	mkdir -p $(HOME)/$(COMPLETION_DEST)
	install -m 0644 etc/completion/cct.bash $(HOME)/$(COMPLETION_DEST)/cct
	@for h in $(COMPLETION_HOSTS); do \
	  if ssh -o BatchMode=yes -o ConnectTimeout=5 $$h "mkdir -p $(COMPLETION_DEST)" \
	     && scp -q -o BatchMode=yes -o ConnectTimeout=5 etc/completion/cct.bash $$h:$(COMPLETION_DEST)/cct; \
	  then echo "completion installed on $$h"; else echo "completion: $$h unreachable, skipped"; fi; \
	done
	@for h in $(ZSH_COMPLETION_HOSTS); do \
	  if scp -q -o BatchMode=yes -o ConnectTimeout=5 etc/completion/cct.zsh $$h:.cct-completion.zsh \
	     && ssh -o BatchMode=yes -o ConnectTimeout=5 $$h sh -s < etc/completion/install-zsh.sh; \
	  then echo "zsh completion installed on $$h"; else echo "zsh completion: $$h unreachable, skipped"; fi; \
	done

# The tmux status helpers (sh, no python): Linux hosts reference them by the deployed prod path, the Mac
# has no deployed tree, so they are copied next to its `cct` launcher. cct-hb-status runs
# `$(dirname $0)/cct`, so it must sit beside `cct` (~/.local/bin on the Mac).
TMUX_HELPER_HOSTS ?= mac
TMUX_HELPER_DEST ?= .local/bin
install-tmux-helpers:       ## copy bin/cct-hb-status + bin/cct-tmux-theme beside `cct` on TMUX_HELPER_HOSTS
	@for h in $(TMUX_HELPER_HOSTS); do \
	  if scp -q -o BatchMode=yes -o ConnectTimeout=5 bin/cct-hb-status bin/cct-tmux-theme $$h:$(TMUX_HELPER_DEST)/ \
	     && ssh -o BatchMode=yes -o ConnectTimeout=5 $$h "chmod +x $(TMUX_HELPER_DEST)/cct-hb-status $(TMUX_HELPER_DEST)/cct-tmux-theme"; \
	  then echo "tmux helpers installed on $$h:$(TMUX_HELPER_DEST)"; else echo "tmux helpers: $$h unreachable, skipped"; fi; \
	done

clean:
	rm -rf dist .coverage coverage.xml .mypy_cache .ruff_cache .pytest_cache
