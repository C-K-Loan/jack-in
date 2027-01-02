"""VER-01 — version + release identity (semver, commit, contract, --version [--json])."""

import io
import json
import re
import shutil
import subprocess
from pathlib import Path

from cct import version


def test_is_semver():
    assert version.is_semver("1.1.0") is True
    assert version.is_semver("1.1.0-dev") is True  # prerelease ok
    assert version.is_semver("10.20.30-rc.1") is True
    assert version.is_semver("1.0") is False  # not MAJOR.MINOR.PATCH
    assert version.is_semver("1.0-dev") is False  # the OLD non-semver form
    assert version.is_semver("v1.1.0") is False  # no leading v
    assert version.is_semver("abc") is False
    assert version.is_semver("1.2.3.4") is False  # anchored at the end: no 4th part
    assert version.is_semver("1.1.0x") is False  # nor trailing junk


def test_semver_tuple():
    assert version.semver_tuple("1.2.3") == (1, 2, 3)
    assert version.semver_tuple("2.0.0-rc1") == (2, 0, 0)  # prerelease ignored
    assert version.semver_tuple("1.2.3.4") == (1, 2, 3)  # first 3 dot parts, no validation


def test_ver_version_is_semver():
    from cct import __version__

    assert version.is_semver(__version__)  # the shipped version is strict semver


def test_commit_embedded_git_and_unknown(monkeypatch):
    monkeypatch.setattr(version, "_EMBEDDED_COMMIT", "deadbee")
    assert version._commit() == "deadbee"  # build-embedded wins
    monkeypatch.setattr(version, "_EMBEDDED_COMMIT", "")

    def _fail(*a, **k):
        raise OSError

    monkeypatch.setattr(version.subprocess, "run", _fail)
    assert version._commit() == "unknown"  # git unavailable -> unknown

    class _R:
        returncode, stdout = 1, ""

    monkeypatch.setattr(version.subprocess, "run", lambda *a, **k: _R())
    assert version._commit() == "unknown"  # git nonzero -> unknown

    class _OK:
        returncode, stdout = 0, "abc1234\n"

    monkeypatch.setattr(version.subprocess, "run", lambda *a, **k: _OK())
    assert version._commit() == "abc1234"  # git success -> short sha


def test_version_info_and_line():
    info = version.version_info()
    assert set(info) == {"name", "version", "commit", "commit_id", "python", "contract", "features"}
    assert info["name"] == "cct" and info["contract"] == "v1"
    assert version.is_semver(info["version"])
    line = version.version_line()
    assert line.startswith("cct ") and f"({info['commit']})" in line


# ── CLI --version / --version --json (subprocess) ────────────────────────────
def test_cli_version_line(iso):
    r = iso.run("--version", check=0)
    assert r.stdout.startswith("cct ")
    assert "(" in r.stdout and ")" in r.stdout  # cct <semver> (<sha>)


def test_cli_version_json(iso):
    r = iso.run("--version", "--json", check=0)
    d = json.loads(r.stdout)
    assert d["name"] == "cct" and d["contract"] == "v1"
    assert version.is_semver(d["version"])
    assert d["commit"] and d["python"]


def test_ver_08_contract_linkage():
    # VER-08 [C]: the contract version pinned in `--version --json` MUST match INTEGRATION.md's
    # declared contract; a binary claiming that contract passes the v1 CMP fixtures (the release
    # gate is test_cmp.py — the byte-frozen C1/C2/C3 goldens).
    from pathlib import Path

    integ = (Path(__file__).resolve().parent.parent / "docs" / "INTEGRATION.md").read_text().lower()
    assert f"contract {version.CONTRACT}" in integ  # e.g. "contract v1" in the doc header
    assert version.version_info()["contract"] == version.CONTRACT
    # the CMP suite (test_cmp.py) is the release gate for a v1 claim — it exists + is collected
    assert (Path(__file__).resolve().parent / "test_cmp.py").is_file()


# ── DESLOP-8a0: the --version contract as its readers parse it ───────────────
# deploy-prod.sh echoes the human line as its smoke; remote.is_cct_banner and remote._probe parse
# both outputs on a peer. These pins hold the exact bytes, not just "has parentheses".
_LINE_RE = re.compile(r"^cct \d+\.\d+\.\d+(-[0-9A-Za-z.-]+)? \(([0-9a-f]{7,40}|unknown)\)$")
_REPO = Path(__file__).resolve().parent.parent


def _checkout_sha():
    """What `_commit()` should report for this tree, read independently of cct."""
    r = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        cwd=_REPO,
        capture_output=True,
        text=True,
        check=False,
    )
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else "unknown"


def test_cli_version_line_exact_format(iso):
    from cct import __version__

    r = iso.run("--version", check=0)
    assert r.stdout.endswith("\n") and r.stdout.count("\n") == 1, r.stdout
    m = _LINE_RE.fullmatch(r.stdout[:-1])
    assert m, r.stdout
    assert r.stdout == f"cct {__version__} ({_checkout_sha()})\n"


def test_version_line_unknown_and_embedded(monkeypatch):
    from cct import __version__

    def _fail(*a, **k):
        raise OSError

    monkeypatch.setattr(version, "_EMBEDDED_COMMIT", "")
    monkeypatch.setattr(version.subprocess, "run", _fail)
    assert version.version_line() == f"cct {__version__} (unknown)"
    assert _LINE_RE.fullmatch(version.version_line())
    monkeypatch.setattr(version, "_EMBEDDED_COMMIT", "deadbee")
    assert version.version_line() == f"cct {__version__} (deadbee)"  # embedded skips git


def test_commit_git_call_and_failure_shapes(monkeypatch):
    monkeypatch.setattr(version, "_EMBEDDED_COMMIT", "")
    seen = []

    def _rec(argv, **k):
        seen.append((argv, k))
        return subprocess.CompletedProcess(argv, 0, "abc1234\n", "")

    monkeypatch.setattr(version.subprocess, "run", _rec)
    assert version._commit() == "abc1234"
    argv, k = seen[0]
    assert argv == ["git", "rev-parse", "--short", "HEAD"]
    assert Path(k["cwd"]) == _REPO and k["timeout"] == 2

    def _timeout(*a, **k):
        raise subprocess.TimeoutExpired("git", 2)

    monkeypatch.setattr(version.subprocess, "run", _timeout)
    assert version._commit() == "unknown"  # a hung git is a SubprocessError, not a crash
    monkeypatch.setattr(
        version.subprocess,
        "run",
        lambda argv, **k: subprocess.CompletedProcess(argv, 128, "abc1234\n", "fatal"),
    )
    assert version._commit() == "unknown"  # nonzero rc wins over any stdout
    monkeypatch.setattr(
        version.subprocess,
        "run",
        lambda argv, **k: subprocess.CompletedProcess(argv, 0, "  \n", ""),
    )
    assert version._commit() == "unknown"  # blank stdout


def test_cli_version_sha_is_the_checkout_not_the_callers_cwd(iso, tmp_path):
    # Behavioral cwd pin: run from inside ANOTHER git repo, the sha is still this checkout's.
    other = tmp_path / "other-repo"
    other.mkdir()
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
    subprocess.run([*git, "init", "-q"], cwd=other, check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], cwd=other, check=True)
    theirs = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        cwd=other,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    r = iso.run("--version", cwd=str(other), check=0)
    sha = _LINE_RE.fullmatch(r.stdout[:-1]).group(2)
    assert sha == _checkout_sha()
    assert sha != theirs


def test_cli_version_json_exact_keys_and_bytes(iso):
    from cct import __version__

    r = iso.run("--version", "--json", check=0)
    d = json.loads(r.stdout)
    keys = ["name", "version", "commit", "commit_id", "python", "contract", "features", "host"]
    assert list(d) == keys
    py = subprocess.run(
        [
            shutil.which("python3", path=iso.env["PATH"]),
            "-c",
            "import platform as p;print(p.python_version())",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert d == {
        "name": "cct",
        "version": __version__,
        "commit": _checkout_sha(),
        "commit_id": "",
        "python": py,
        "contract": "v1",
        "features": [
            "batch-recv",
            "on-wake-send",
            "model-switch",
            "compact",
            "answer-prompts",
            "human-log",
            "set-fleet",
            "relay-send",
            "attach-only",
        ],
        "host": iso.cfg.host_label,
    }
    assert r.stdout == json.dumps(d, indent=2) + "\n"  # 2-space indent, key order as listed


def test_version_json_survives_a_profile_the_config_refuses(monkeypatch, capsys):
    from cct import cli
    from cct.errors import CctError

    def broken():
        raise CctError("bad profile")

    monkeypatch.setattr(cli.Config, "from_env", broken)
    assert cli.main(["--version", "--json"]) == 0
    assert "host" not in json.loads(capsys.readouterr().out)
    assert cli.main(["--version"]) == 0


def test_remote_handshake_parses_our_own_version_output(iso, monkeypatch):
    # What remote.py reads from this module: CONTRACT (version_handshake refuses a mismatch),
    # BASELINE_CONTRACT (a peer with no contract), the --json keys name/version/contract, the
    # banner shape is_cct_banner accepts, and is_semver/semver_tuple for the --from gate.
    from cct import __version__, remote

    assert version.CONTRACT == "v1" and version.BASELINE_CONTRACT == "v1"
    assert remote.is_cct_banner(version.version_line())

    calls = []

    def _peer(json_rc):
        def _run(cfg, host, args, **k):
            calls.append(args)
            if args == ["--version", "--json"]:
                return subprocess.CompletedProcess(args, json_rc, version.version_json() + "\n", "")
            return subprocess.CompletedProcess(args, 0, version.version_line() + "\n", "")

        return _run

    monkeypatch.setattr(remote, "run", _peer(0))
    probed = remote._probe(iso.cfg, "h")
    assert probed == (version.CONTRACT, __version__, True)
    assert remote._from_supported(probed[1])  # by the feature, whatever the release number is
    assert calls == [["--version", "--json"]]  # a current peer costs one round trip
    out = io.StringIO()
    assert remote.version_handshake(iso.cfg, "h", out=out) == __version__
    assert out.getvalue() == ""  # same contract, same version: no note
    calls.clear()
    monkeypatch.setattr(remote, "run", _peer(2))  # banner-only peer
    assert remote._probe(iso.cfg, "h") == (version.BASELINE_CONTRACT, __version__, True)
    assert calls == [["--version", "--json"], ["--version"]]
