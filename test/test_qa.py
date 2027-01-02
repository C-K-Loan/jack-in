"""QA gate self-tests (§26). QA-04 pragma audit, QA-06 fix-revert honesty of the
coverage config, QA-08 the CI pipeline is itself tested, QA-09 reproducible pyz +
contract. The audit/build scripts are imported and driven IN-PROCESS so they fall
under the same 100% coverage gate they enforce (no untested glue).
"""

import re
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.srcscan  # source-scanning test: runs in `make prepush`

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "scripts"
sys.path.insert(0, str(SCRIPTS))  # scripts/ importable (module imported once)

import build_pyz  # noqa: E402
import cov_canary  # noqa: E402
import pragma_audit  # noqa: E402


# ------------------------------------------------ QA-03 coverage-instrumentation canary
def test_cov_canary_marker_present_in_cli():
    # The subprocess-only marker MUST exist in cli.py, else the load-bearing guard
    # silently can't fire. This test fails loudly if the marker line is edited away.
    ln = cov_canary.canary_line(REPO)
    assert ln > 0
    assert (
        cov_canary.CANARY_MARKER in (REPO / cov_canary.CANARY_FILE).read_text().splitlines()[ln - 1]
    )


def test_cov_canary_marker_missing_raises(tmp_path):
    (tmp_path / "cct").mkdir()
    (tmp_path / "cct" / "cli.py").write_text("def main():\n    pass\n")  # no marker
    with pytest.raises(SystemExit):
        cov_canary.canary_line(tmp_path)


def test_cov_canary_green_when_line_covered(monkeypatch, capsys):
    monkeypatch.setattr(cov_canary, "load_executed", lambda root: {cov_canary.canary_line(root)})
    assert cov_canary.main() == 0
    assert "OK" in capsys.readouterr().out


def test_cov_canary_red_when_no_child_recorded_the_line(monkeypatch, capsys):
    # Simulate "no bin/cct child recorded the canary line": cli.py's canary line unrecorded.
    # The guard MUST go RED (return 1) so the gate can't lie green (fix-revert core).
    monkeypatch.setattr(cov_canary, "load_executed", lambda _: set())
    assert cov_canary.main() == 1
    err = capsys.readouterr().err
    # The text must name BOTH causes and must not assert the chain is broken: a red canary on a
    # narrowed selection is equally the signature of a cwd that shadows a relative `source` name,
    # which is the cause that actually fired here (2026-11-10) with the plumbing intact.
    assert "SHADOWS" in err and "instrumentation chain" in err
    assert "NO bin/cct child in this run recorded it" in err
    monkeypatch.setattr(cov_canary, "load_executed", lambda _: None)  # no data at all
    assert cov_canary.main() == 1


def test_cov_canary_load_executed_reads_combined_data(tmp_path, monkeypatch):
    # Drive load_executed against a crafted coverage data file (covers the loader).
    import coverage

    (tmp_path / "cct").mkdir()
    cli = tmp_path / "cct" / "cli.py"
    cli.write_text("x = 1\ny = 2\nz = 3\n")
    data = coverage.CoverageData(basename=str(tmp_path / ".coverage"))
    data.add_lines({str(cli.resolve()): {2}})
    data.write()
    monkeypatch.chdir(tmp_path)
    # pin COVERAGE_FILE at the synthetic data (the outer run sets it globally, else
    # coverage.Coverage() would load the real run's data, not ours).
    monkeypatch.setenv("COVERAGE_FILE", str(tmp_path / ".coverage"))
    assert set(cov_canary.load_executed(tmp_path)) == {2}


# ---------------------------------------------------------------- QA-04 pragma audit
# The real-tree audit is NOT re-run here: `make check` runs `make pragma` (same roots) right after
# the cov leg, so a pytest copy only paid ~3 s per gate for the same verdict. The audit code itself
# stays covered by the synthetic-tree tests below.
def test_untagged_pragma_flagged(tmp_path):
    f = tmp_path / "m.py"
    f.write_text("x = 1  # pragma: no cover\n")
    v = pragma_audit.audit([tmp_path])
    assert len(v) == 1
    assert "missing a justification tag" in str(v[0])
    assert v[0].lineno == 1


@pytest.mark.parametrize("tag", pragma_audit.ALLOWED_TAGS)
def test_tagged_pragma_passes(tmp_path, tag):
    f = tmp_path / "m.py"
    f.write_text(f"x = 1  # pragma: no cover  # {tag}\n")
    assert pragma_audit.audit([tmp_path]) == []


def test_string_mention_is_not_a_pragma(tmp_path):
    # A docstring / string literal that mentions the token must NOT be flagged
    # (tokenize inspects only real COMMENT tokens).
    f = tmp_path / "m.py"
    f.write_text('"""talks about # pragma: no cover in prose."""\nPRAGMA = "pragma: no cover"\n')
    assert pragma_audit.audit([tmp_path]) == []


def test_audit_accepts_a_single_file(tmp_path):
    f = tmp_path / "m.py"
    f.write_text("x = 1  # pragma: no cover  # platform-exclusive\n")
    assert pragma_audit.audit([f]) == []


def test_pragma_main_clean(tmp_path, capsys):
    (tmp_path / "ok.py").write_text("x = 1  # pragma: no cover  # interactive-tty\n")
    assert pragma_audit.main([str(tmp_path)]) == 0
    assert "valid tag" in capsys.readouterr().out


def test_pragma_main_flags_and_returns_1(tmp_path, capsys):
    (tmp_path / "bad.py").write_text("x = 1  # pragma: no cover\n")
    assert pragma_audit.main([str(tmp_path)]) == 1
    err = capsys.readouterr().err
    assert "disallowed no-cover pragma" in err and "allowed tags" in err


def test_pragma_main_default_roots_runs(tmp_path, monkeypatch):
    # No argv -> defaults to cct/test/scripts of the CWD. A tiny synthetic tree keeps the
    # default-roots branch covered without re-auditing the real repo (`make pragma` does that).
    for d in ("cct", "test", "scripts"):
        (tmp_path / d).mkdir()
    (tmp_path / "cct" / "ok.py").write_text("x = 1  # pragma: no cover  # interactive-tty\n")
    monkeypatch.chdir(tmp_path)
    assert pragma_audit.main([]) == 0


def test_pragma_main_filters_missing_roots(tmp_path):
    # A named root that doesn't exist is dropped, not crashed on.
    assert pragma_audit.main([str(tmp_path / "nope")]) == 0


# ---------------------------------------------------------------- QA-09 reproducible pyz
def test_pyz_build_is_byte_reproducible(tmp_path):
    a = build_pyz.build(REPO / "cct", tmp_path / "a.pyz")
    b = build_pyz.build(REPO / "cct", tmp_path / "b.pyz")
    assert a.read_bytes() == b.read_bytes()


def test_pyz_has_shebang_and_is_executable(tmp_path):
    p = build_pyz.build(REPO / "cct", tmp_path / "c.pyz")
    data = p.read_bytes()
    assert data.startswith(b"#!")
    assert p.stat().st_mode & 0o111  # executable bits set


def test_pyz_runs_as_a_program(tmp_path):
    p = build_pyz.build(REPO / "cct", tmp_path / "d.pyz")
    r = subprocess.run([sys.executable, str(p), "--version"], capture_output=True, text=True)
    assert r.returncode == 0
    assert "cct" in r.stdout


def test_zip_date_time_honors_source_date_epoch():
    # VER-07: SOURCE_DATE_EPOCH (reproducible-builds convention) is honored when set + valid.
    assert build_pyz.zip_date_time({}) == build_pyz.EPOCH  # unset -> the fixed 1980 epoch
    assert build_pyz.zip_date_time({"SOURCE_DATE_EPOCH": "1609459200"}) == (2021, 1, 1, 0, 0, 0)
    assert (
        build_pyz.zip_date_time({"SOURCE_DATE_EPOCH": "nope"}) == build_pyz.EPOCH
    )  # bad -> fallback
    assert (
        build_pyz.zip_date_time({"SOURCE_DATE_EPOCH": "0"}) == build_pyz.EPOCH
    )  # pre-1980 -> clamped


def test_pyz_reproducible_under_source_date_epoch(tmp_path, monkeypatch):
    # two builds with the SAME SOURCE_DATE_EPOCH are byte-identical, and the honored timestamp
    # actually takes effect (differs from the fixed-epoch build).
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1609459200")
    a = build_pyz.build(REPO / "cct", tmp_path / "sde_a.pyz")
    b = build_pyz.build(REPO / "cct", tmp_path / "sde_b.pyz")
    assert a.read_bytes() == b.read_bytes()
    monkeypatch.delenv("SOURCE_DATE_EPOCH")
    c = build_pyz.build(REPO / "cct", tmp_path / "sde_c.pyz")
    assert c.read_bytes() != a.read_bytes()


def test_changelog_keep_a_changelog_and_current_version():
    # VER-07: CHANGELOG.md in keep-a-changelog format, an entry for the current version, and every
    # version heading is valid semver (the vX.Y.Z release-tag convention).
    from cct import __version__, version

    text = (REPO / "CHANGELOG.md").read_text()
    assert "# Changelog" in text and "Keep a Changelog" in text
    base = __version__.split("-")[0]  # 1.1.0-dev -> 1.1.0
    assert version.is_semver(base) and f"[{base}]" in text  # current release documented
    for heading in re.findall(r"^## \[(\d[^\]]*)\]", text, re.MULTILINE):
        assert version.is_semver(heading), heading  # each versioned heading is semver


def test_iter_sources_sorted_and_covers_package():
    names = [n for n, _ in build_pyz.iter_sources(REPO / "cct")]
    assert names == sorted(names)
    assert "cct/cli.py" in names


def test_build_pyz_main_default_and_explicit(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "cct").mkdir()
    (tmp_path / "cct" / "__init__.py").write_text('__version__ = "1.0.0"\n')
    # the command line runs what it built, so the stand-in package has to answer --version
    (tmp_path / "cct" / "cli.py").write_text(
        'def main(argv):\n    print(\'{"version": "1.0.0", "commit": "unknown"}\')\n    return 0\n'
    )
    assert build_pyz.main([]) == 0  # default dest dist/cct.pyz, default pkg-root cct
    assert (tmp_path / "dist" / "cct.pyz").exists()
    assert build_pyz.main([str(tmp_path / "x.pyz"), "--pkg-root", str(tmp_path / "cct")]) == 0
    assert (tmp_path / "x.pyz").exists()
    assert "built" in capsys.readouterr().out


# ---------------------------------------------------------------- PLG-01 packaging: core vs plugins
def _names(path):
    with zipfile.ZipFile(path) as zf:
        return zf.namelist()


def test_core_pyz_holds_no_plugin(tmp_path):
    names = _names(build_pyz.build(REPO / "cct", tmp_path / "core.pyz"))
    # besides cct/ only the role docs ship, which an agent reads (roles.shipped_dir); no plugin
    extra = sorted(n for n in names if n != "__main__.py" and not n.startswith("cct/"))
    assert extra == sorted(f"etc/roles/{p.name}" for p in (REPO / "etc" / "roles").glob("*.md"))


def test_every_shipped_plugin_builds_alone_and_reproducibly(tmp_path):
    root = REPO / "plugins"
    shipped = build_pyz.plugin_names(root)
    assert {"devices", "fetch", "home", "sbie"} <= set(shipped)
    for name in shipped:
        a = build_pyz.build_plugin(root, name, tmp_path / f"{name}.a.zip")
        b = build_pyz.build_plugin(root, name, tmp_path / f"{name}.b.zip")
        assert a.read_bytes() == b.read_bytes()
        names = _names(a)
        assert f"{name}/__init__.py" in names
        assert all(n.startswith(f"{name}/") and "__pycache__" not in n for n in names)


def test_installed_plugin_archive_serves_its_verb_from_the_pyz(tmp_path):
    # the documented install: extract into <CCT_DIR>/plugins/, enable, run the built artifact
    pyz = build_pyz.build(REPO / "cct", tmp_path / "cct.pyz")
    archive = build_pyz.build_plugin(REPO / "plugins", "sbie", tmp_path / "sbie.zip")
    with zipfile.ZipFile(archive) as zf:
        zf.extractall(tmp_path / ".cct" / "plugins")
    subprocess.run(["chmod", "-R", "go-w", str(tmp_path / ".cct")], check=True)
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "CCT_DIR": str(tmp_path / ".cct")}
    cmd = [sys.executable, str(pyz), "sandbox-model", "box-proxy-unit", "show"]
    off = subprocess.run(cmd, env=env, cwd=tmp_path, capture_output=True, text=True)
    assert off.returncode != 0 and "needs plugin 'sbie'" in off.stderr
    env["CCT_PLUGINS"] = "sbie"
    on = subprocess.run(cmd, env=env, cwd=tmp_path, capture_output=True, text=True)
    assert on.returncode == 0, on.stderr
    assert "[Service]" in on.stdout


def _fake_plugin(tmp_path, name="demo"):
    d = tmp_path / "plugins" / name
    (d / "etc").mkdir(parents=True)
    (d / "__init__.py").write_text("")
    (d / "etc" / "x.ini").write_text("x\n")
    return d


def test_plugin_archive_leaves_caches_and_dot_files_out(tmp_path):
    d = _fake_plugin(tmp_path)
    (d / "__pycache__").mkdir()
    (d / "__pycache__" / "a.cpython-310.pyc").write_bytes(b"c")
    (d / "stray.pyc").write_bytes(b"c")
    (d / ".env").write_text("x\n")
    assert [n for n, _ in build_pyz.iter_plugin_files(d)] == ["demo/__init__.py", "demo/etc/x.ini"]


def test_plugin_archive_refuses_a_symlink(tmp_path):
    d = _fake_plugin(tmp_path)
    (tmp_path / "outside").write_text("private\n")
    (d / "leak").symlink_to(tmp_path / "outside")
    with pytest.raises(ValueError, match="symlink"):
        build_pyz.build_plugin(tmp_path / "plugins", "demo", tmp_path / "demo.zip")


@pytest.mark.parametrize("name", ["nope", "../demo"])
def test_plugin_build_refuses_an_unknown_name(tmp_path, name):
    _fake_plugin(tmp_path)
    with pytest.raises(ValueError, match=r"no plugin .*found: demo"):
        build_pyz.build_plugin(tmp_path / "plugins", name, tmp_path / "o.zip")


def test_build_pyz_main_builds_one_or_all_plugins(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    _fake_plugin(tmp_path)
    _fake_plugin(tmp_path, "other")
    assert build_pyz.main(["--plugin", "demo"]) == 0  # default roots: plugins -> dist/plugins
    assert [p.name for p in (tmp_path / "dist" / "plugins").iterdir()] == ["demo.zip"]
    out = tmp_path / "out"
    root = str(tmp_path / "plugins")
    assert build_pyz.main(["--plugin", "all", str(out), "--plugins-root", root]) == 0
    assert sorted(p.name for p in out.iterdir()) == ["demo.zip", "other.zip"]
    assert build_pyz.main(["--plugin", "nope"]) == 2
    assert "no plugin 'nope'" in capsys.readouterr().err


# ---------------------------------------------------------------- QA-07 single config home
def test_pyproject_is_the_single_config_home():
    text = (REPO / "pyproject.toml").read_text()
    sections = ("[tool.ruff]", "[tool.mypy]", "[tool.coverage.run]", "[tool.pytest.ini_options]")
    for section in sections:
        assert section in text, f"{section} must live in pyproject.toml"
    # no competing config files that could silently diverge from the single home
    for stray in ("pytest.ini", "setup.cfg", "mypy.ini", ".coveragerc", "tox.ini", "ruff.toml"):
        assert not (REPO / stray).exists(), f"{stray} would fork QA config away from pyproject"


# ---------------------------------------------------------------- QA-06 fix-revert honest gate
def test_coverage_config_cannot_silently_exclude_files():
    text = (REPO / "pyproject.toml").read_text()
    # source is the WHOLE tree so a deleted test that leaves lines uncovered fails
    # CI — not a hand-picked subset that would hide the drop (QA-06). The three names are
    # SPLIT across two settings and the split is load-bearing, not style: `cct` must be
    # IMPORT-resolved (source_pkgs) because a bare `source` name is resolved against the
    # process's cwd as a directory first, and every bin/cct child runs from a sandbox agent
    # root that the root-lock tests fill with an org folder called `cct` — which silently
    # took the real package out of every child's source. `test` must stay a DIRECTORY,
    # because `test` as a package name is the stdlib's (/usr/lib/python3.x/test), so
    # source_pkgs there would measure CPython's suite and drop ours. Either half put back
    # the other way is a measurement change, so both are pinned by name.
    assert re.search(r'source_pkgs\s*=\s*\[\s*"cct"\s*\]', text)
    # every directory by the ABSOLUTE spelling: a relative one resolves against a child's cwd
    root = "${COV_PLUGINS_ROOT-.}/"
    source = ", ".join(f'"{root}{name}"' for name in ("test", "scripts", "plugins"))
    assert f"\nsource = [{source}]\n" in text
    assert 'env["COV_PLUGINS_ROOT"] = REPO' in (REPO / "test" / "conftest.py").read_text()
    make = (REPO / "Makefile").read_text()
    assert "--cov=plugins" in make and "COV_PLUGINS_ROOT=$(CURDIR)" in make
    # what pytest omits above, the dash side must measure and lint
    assert ",$(CURDIR)/plugins/*/dash.py" in make
    assert "${COV_PLUGINS_ROOT-..}/plugins" in (REPO / "dash" / "srv" / "dash-cov.rc").read_text()
    assert "plugins/*/dash.py" in (REPO / "scripts" / "dash_ruff_gate.py").read_text()
    assert not re.search(r'^\s*source\s*=\s*\[[^\]]*"cct"', text, re.MULTILINE), (
        "cct as a plain `source` entry is shadowed by a sandbox directory of the same name"
    )
    assert not re.search(r'^\s*source_pkgs\s*=\s*\[[^\]]*"test"', text, re.MULTILINE), (
        "test as a source_pkgs entry resolves to the STDLIB test package, not this repo's"
    )
    assert "fail_under = 100" in text
    # omit may drop the coverage-bootstrap + vendored oracles, but must NEVER hoist
    # cct/ source or the test HARNESS out of measurement (that would hide a drop).
    omit = re.search(r"omit\s*=\s*\[([^\]]*)\]", text)
    assert omit, "coverage.run must declare an omit block (the bootstrap + fixtures)"
    # #29: a FOREIGN deployed tree (cct-prod) is NOT this tree's cct/ source or
    # harness — omitting its coverage data keeps a stray cct-prod invocation from
    # phantom-inflating the combine (it can never hide a drop in THIS tree).
    # Explicit set, no prefix rule: a new omit entry changes this test (DESLOP-7c ruling).
    allowed = {
        "lib/*",
        "sitecustomize.py",
        # a plugin's dash side ONLY (dash code, held at 100% by make dash-cov, pinned below);
        # spelled to the file name, so no core module of a plugin can hide behind it
        "*/plugins/*/dash.py",
        "*/cct-prod/*",
        # a zipapp is a BUILT COPY of this package: source_pkgs matches it by module name, and
        # the zip is gone by report time (see the pyproject comment). The leading */ is REQUIRED,
        # not decorative: coverage expands a leading */ to any depth, while a bare * matches
        # within one segment only, so "*.pyz/*" matches NOTHING and would fail open. Pinned in
        # that exact spelling here so the silent form cannot be substituted for it.
        "*/*.pyz/*",
        "test/fixtures/*",
        "test/fixtures/c52_consumers.py",
        "test/fixtures/c52_hook/sitecustomize.py",
        "test/fixtures/plugindemo/__init__.py",
        # the fake engine, a program tests launch: never measured before the sources were anchored,
        # pinned by test_cov_harness's flake-rerun test
        "test/dummy-engine/dummy-engine",
        # RC2 (architect, 2026-11-03): the two OPT-IN suites spend model turns / measure latency
        # and must not sit inside the floor `make check` enforces without them. They are gated
        # by CCT_LIVE / CCT_BENCH, run by hand or in the architect's gate, and named here one
        # by one so a third opt-in file changes this test too.
        "test/test_live.py",
        "test/test_killguard_live_e2e.py",  # opt-in: killguard deny vs real claude (CCT_LIVE_E2E=1)
        "test/test_payload_live.py",
        "test/test_bench.py",
        "test/oc_fake_provider.py",  # live rig: scripted loopback model (CCT_LIVE_OC=1 run only)
        "test/codex_fake_responses.py",  # capture rig: loopback Responses API for the codex fixture
        "test/codex_live_harness.py",  # live rig: the installed codex (make live-codex)
        "test/oc_live_harness.py",  # live rig: the installed opencode in a throwaway tmux
        "test/test_oc_live.py",  # opt-in: re-captures every opencode surface (CCT_LIVE_OC=1)
        "test/test_oc_live_e2e.py",  # opt-in: real cct + real opencode (CCT_LIVE_OC=1)
        "test/test_tru_vibe_live.py",  # opt-in: a real vibe in tmux (CCT_LIVE_VIBE_TRUST=1)
        "test/test_webvpn_live.py",  # opt-in: real web-vpn cell calls (CCT_LIVE_WEBVPN=1)
        "test/test_sandbox_model_route_podman.py",  # opt-in rootless podman proof (PODMAN_PROOF=1)
        "test/test_calls_migrate_podman.py",  # skipped without podman and a local ubuntu image
    }
    raw = re.findall(r'"([^"]+)"', omit.group(1))
    for entry in raw:  # anything not anchored would be made absolute against a child's cwd
        assert entry.startswith(("*/", "/", root)), f"omit entry {entry!r} is cwd-relative"
    entries = [entry.removeprefix(root) for entry in raw]
    for entry in entries:
        assert not entry.startswith("cct"), f"omit must not exclude cct source: {entry}"
        assert entry in allowed, f"omit entry {entry!r} could hide harness/test code (QA-06)"
    # the two c52 harness files are omitted BY NAME, with their reasons, not only via the glob
    c52 = {"test/fixtures/c52_consumers.py", "test/fixtures/c52_hook/sitecustomize.py"}
    assert c52 <= set(entries), f"explicit c52 omit entries missing: {c52 - set(entries)}"
    # "test/fixtures/*" omits every file under it, so harness CODE there must be named here:
    # the vendored oracles, the two c52 files and the account-home hook, nothing else.
    fixture_py = {str(p.relative_to(REPO)) for p in (REPO / "test" / "fixtures").rglob("*.py")}
    assert fixture_py == {
        "test/fixtures/account_home/sitecustomize.py",
        "test/fixtures/c52_consumers.py",
        "test/fixtures/c52_hook/sitecustomize.py",
        "test/fixtures/cmp/c1-writer-vendored.py",
        "test/fixtures/cmp/c3-read-fleets-vendored.py",
        "test/fixtures/cmp/c8-path-encoding-vendored.py",
        "test/fixtures/plugindemo/__init__.py",
    }, f"new .py under test/fixtures would be silently omitted from coverage: {fixture_py}"


# ---------------------------------------------------------------- QA-08 pipeline is tested
def _make_targets():
    """Target -> prereq list, parsed from the Makefile."""
    targets = {}
    for line in (REPO / "Makefile").read_text().splitlines():
        m = re.match(r"^([a-z][a-z0-9-]*):\s*(.*?)(?:##.*)?$", line)
        if m and not line.startswith("\t"):
            targets[m.group(1)] = m.group(2).split()
    return targets


def test_ci_target_prereqs_all_defined():
    targets = _make_targets()
    assert "ci" in targets and "check" in targets
    for prereq in targets["ci"] + targets["check"]:
        assert prereq in targets, f"Makefile 'ci'/'check' references undefined target {prereq}"


def test_workflow_only_calls_defined_make_targets():
    targets = _make_targets()
    wf = (REPO / ".github" / "workflows" / "ci.yml").read_text()
    called = re.findall(r"make (?:PY=\S+ )?([a-z][a-z0-9-]*)", wf) + re.findall(
        r"make ([a-z][a-z0-9-]*) PY=", wf
    )
    assert called, "the CI workflow must drive the build through make targets"
    for t in called:
        assert t in targets, f"workflow calls 'make {t}' but the Makefile has no such target"


def test_workflow_downloads_are_pinned():
    # a stranger's branch or tag must not be able to change what CI runs: actions by full commit id,
    # and a downloaded file is a fixed release, checked before it is unpacked
    wf = (REPO / ".github" / "workflows" / "ci.yml").read_text()
    uses = re.findall(r"^\s*(?:-\s*)?uses:\s*(\S+)", wf, re.MULTILINE)
    assert uses
    for u in uses:
        assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", u), f"action not pinned to a commit: {u}"
    assert "raw.githubusercontent.com" not in wf and "/latest/" not in wf
    assert not re.search(r"<\(\s*curl|curl[^\n]*\|\s*(?:sudo\s+)?(?:ba|z)?sh\b", wf)
    assert re.search(r"ACTIONLINT_SHA256: [0-9a-f]{64}\n", wf)
    steps = ('curl -fsSL -o "$tgz"', "sha256sum -c -", "tar -xzf")
    fetch, check, unpack = (wf.index(w) for w in steps)
    assert fetch < check < unpack


def test_pipeline_smoke_executes_safe_targets():
    # One cheap smoke: make parses the Makefile and resolves the non-recursive targets CI runs
    # (`-n` prints the recipes without running them). Actually executing `pragma` and `pyz-check`
    # here duplicated `make check`, which runs both right after pytest (two pyz builds, ~6 s per
    # gate); the pyz build/reproducibility code is covered by the test_pyz_* tests above.
    r = subprocess.run(
        ["make", "-n", "pragma", "pyz-check", f"PY={sys.executable}"],
        cwd=REPO,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, f"make -n failed: {r.stderr}"
    assert "pragma_audit.py" in r.stdout and "cmp dist/cct.pyz" in r.stdout


def test_docs_site_is_node_artifact_free():
    # PUBLIC_RELEASE / zero-dep invariant: the docs content tree must NEVER carry an Astro/npm
    # toolchain into the core repo (that would break the 'grep the pyz clean' + gate-free property).
    # The site build lives in the publish pipeline; only Markdown/assets live here.
    site = REPO / "docs" / "site"
    banned = {
        "package.json",
        "package-lock.json",
        "node_modules",
        "astro.config.mjs",
        "astro.config.js",
        "astro.config.ts",
    }
    offenders = [p.name for p in site.rglob("*") if p.name in banned or p.suffix == ".astro"]
    assert offenders == [], f"node/Astro artifacts must not enter docs/site: {offenders}"
    assert (site / "README.md").is_file()  # the Starlight-setup README
    assert list((site / "content").glob("*.md"))  # the content pages


# ── _scripts/ allowlist: tooling that the 100% floor does not measure ───────────────────
_SCRIPTS_ALLOWED = {
    "debload.py",
    "dep_map.py",
    # Hand-run, one-shot shadow CI for one PR head (test/test_devci.py pins it on a fake repo).
    "devci.py",
    "difftest_cli.py",
    "gate.sh",
    # G2: the `make prepush` runner (shell, nothing to measure).
    "prepush.sh",
    # Sourced by prepush.sh: dmypy idle timeout + stop at exit (test_prepush_dmypy).
    "prepush_dmypy.sh",
    # Hand-run operator tool (shell, nothing to measure): lists/stops orphaned test tmux servers.
    # Its behaviour is pinned by test/test_reap_tmux.py (dry run, --kill by pid, age/idle rules).
    "reap-test-tmux.sh",
    "mutate.py",
    # WO-0: replays stored mutation arms against a property test (a throwaway-worktree tool).
    "prop_replay.py",
    # IDLE-BG: the acceptance instrument. Extended ON PURPOSE, which is what this guard asks for.
    # It belongs beside dep_map.py rather than under a measured path: ANALYSIS tooling that reads
    # live operational state (the message bus) and is imported by nothing, so the 100% floor would
    # be measuring a report generator against fixtures of its own input. The figures it produces
    # were cross-checked by an independent ad-hoc scan of the same jsonl before they were quoted
    # anywhere, which is the control that matters for a number an acceptance decision rests on.
    "bus_unconfirmed_rate.py",
    # #112 PR-3: the measurement behind DESIGN.md §12 ruling 4 (auto = pty > ipc > keystrokes).
    # Extended ON PURPOSE: a bench that drives all three send carriers against the dummy in the
    # harness's own sandbox and prints the latency / confirmation-grade table. Imported by
    # nothing, reads no fixture of its own output, and its figures are quoted next to the
    # command that reproduces them -- analysis tooling, the bus_unconfirmed_rate.py class.
    "pty_vs_ipc_bench.py",
    # CWM (d): the probe that settles whether a stored cwd is a RECORD or an ADDRESS. Extended ON
    # PURPOSE, and it is the clearest case this guard describes: it spends real model turns on the
    # real claude, which a measured path must never do, and the question it answers cannot be
    # asked of the dummy because the dummy is the thing that would have to be wrong.
    # `transcripts.resume_cwd_for`'s docstring claims the opposite of what the migration assumes,
    # so the claim needed the real binary. Imported by nothing; cwm_10 is its gate-cheap half.
    "real_engine_revive.py",
    # PANE-DISPLAY e2e: needs the real claude binary, Xvfb and a real xclip (only the real engine
    # decides whether it reads the clipboard). Opt-in, imported by nothing; test_panedisp.py is
    # its gate-cheap half.
    "real_engine_paste.py",
    # select-tests: the diff -> tests/bench/tier selector fastbatch and the gate call, and the
    # replay that proves it against the gate logs. Extended ON PURPOSE: dev/gate tooling that
    # runs git and reads gate logs on the gate host (like mutate.py and gate.sh); its behaviour
    # is pinned by test/test_select_tests.py and no product module imports either.
    "select_replay.py",
    "select_tests.py",
}


def test_qa_scripts_dir_is_an_allowlist():
    """Exactly these files may live in _scripts/ (same shape as the test/fixtures guard).

    _scripts/ sits outside the coverage source (cct, test, scripts), so a file there is not
    held to the 100% floor. That is right for tooling whose job is to run the suite, break
    it on purpose or drive another git ref's code (mutate, gate, difftest), and wrong for
    anything else: product code or a helper the tests import belongs under a measured
    path. Falsification: add any other file to _scripts/ -> RED, and the allowlist has to
    be extended on purpose.
    """
    found = {p.name for p in (REPO / "_scripts").iterdir() if p.name != "__pycache__"}
    assert found == _SCRIPTS_ALLOWED


def _advice_census(lines):
    """(hazard, built) over (name, lineno, text) triples; comment lines are skipped here.

    A FUNCTION, not an inline loop, so the violation branch can be driven by a positive control.
    Inline, the `built.append` arm is DEAD CODE whenever the tree is clean, which under
    `fail_under=100` is how this check first turned the cov leg RED. Writing the filters as
    comprehensions would have silenced the floor and left the predicate UNPINNED instead -- the
    documented blind spot (an `if` inside a comprehension generates no branch arcs), so it is the
    wrong repair for a check whose whole value is the predicate.
    """
    hazard, built = [], []
    for name, i, line in lines:
        if line.lstrip().startswith("#"):
            continue
        if "add-fleet <Org>" in line:
            hazard.append(f"{name}:{i}")
        if "add-fleet" in line and "{fleet or " in line:
            built.append(f"{name}:{i}")
    return hazard, built


def _cct_source_lines():
    return [
        (f.name, i, line)
        for f in sorted((REPO / "cct").glob("*.py"))
        for i, line in enumerate(f.read_text().splitlines(), 1)
    ]


def test_no_refusal_site_builds_its_own_org_folder_advice():
    """QA CENSUS over the hazard's own string (reviewer G1).

    The launch gate's comment asserted that BOTH refusals in this tree read `orgs.folder_gap`, so
    they "cannot drift into disagreeing". There were FOUR sites in that class and TWO read it, and
    the drift the rule ruled out was already present when the rule was written. An ARM on the gate
    cannot catch that: the gate is one of the two that already complied, so its green is exactly as
    narrow as the count. The census therefore has to be over the TREE, not over a call site.

    FIX-REVERT: hardcode `cct org add-fleet <Org> {fleet or repo}` into any refusal -> RED.
    """
    # POSITIVE CONTROL FIRST, because a census that has never fired on anything is not evidence.
    # It also pins BOTH terms of the compound `if` separately: branch coverage instruments the
    # STATEMENT, not each sub-condition, so a predicate whose second term alone is ever falsified
    # would sail through at 100% with the first term inverted.
    control = [
        ("fake.py", 1, '        f"Fix: `cct org add-fleet <Org> {fleet or repo}`."'),  # both terms
        ("fake.py", 2, "        # add-fleet <Org> {fleet or repo} in a COMMENT is not a site"),
        ("fake.py", 3, "    fleet=fleet or repo,  # registration default: no braces, no command"),
        ("fake.py", 4, '    raise failed("run `cct org add-fleet <Org> swarm-dashboard`")'),  # lit
        ("fake.py", 5, '    print(f"into fleet {fleet or repo}")'),  # interpolation, no command
    ]
    hazard, built = _advice_census(control)
    # line 2 (comment) is skipped; 3 and 5 are not the hazard shape at all
    assert hazard == ["fake.py:1", "fake.py:4"], hazard
    assert built == ["fake.py:1"], built  # 4 falsifies the interpolation term, 5 the command term

    # WHAT THIS DELIBERATELY DOES NOT FLAG, because my first version did and was wrong: a bare
    # `fleet=fleet or repo` at the REGISTRATION site (control line 3), the registry's long-standing
    # default of a one-project fleet named after the repo.
    #
    # THE REASON I FIRST DOCUMENTED FOR THAT EXCLUSION WAS ITSELF FALSE (reviewer). I wrote that
    # the registration site writes a registry FIELD rather than an `orgs` membership row. It does
    # both, one step removed, and `fleet.py` falsifies the distinction -- grep these three rather
    # than trusting line numbers, which expire:
    #     registry.py   `"fleet": fleet or prev_fleet or project or repo,`   project-only -> repo
    #     fleet.py      `register_fleet = fleet or str(m.get("fleet") or previous.get("fleet")`
    #     fleet.py      `orgs.add_fleet(cfg, org, register_fleet, create_org=create_org)`
    # `previous` is the prior REGISTRY entry, so a later `cct register --org` promotes that default
    # into exactly the membership row E1 objects to.
    #
    # THE EXCLUSION IS STILL RIGHT, AND THE SOUND REASON IS THAT THE HINT IS CARRIED. E1's defect
    # was advice whose remedy the giving caller could not consume: `upsert` got `fleet=""`, so the
    # offered command could not resolve anything. The registration site instead passes
    # `fleet=fleet or repo` (`lifecycle.py`, same expression), so the membership that results
    # actually resolves the directory. The first reason is falsifiable by one grep; the second is
    # not, which is the only difference that matters in a documented exclusion.
    # A census that cried wolf there would be turned off, so the predicate is the ADVICE shape.
    hazard, built = _advice_census(_cct_source_lines())
    # ONE producer of the advice, and it is the one that tells fleet from project.
    assert {h.split(":")[0] for h in hazard} == {"orgs.py"}, hazard
    # and no site interpolates "whichever name I happen to have" into a membership command.
    assert built == [], built
