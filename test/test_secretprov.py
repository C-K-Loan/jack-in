"""SEC: the pluggable secret provider (CCT_SECRET_CMD, env, file); fakes only, no real store."""

import os
import stat
import subprocess
import sys

import pytest

from cct import secretprov as sp

VALUE = "s3cr3t-VALUE-0123456789"


pytestmark = pytest.mark.usefixtures("no_ambient_secrets")


def _env(tmp_path, extra=None):
    return {"HOME": str(tmp_path), **(extra or {})}


def _file(tmp_path, name, mode, text=VALUE + "\n"):
    path = tmp_path / ".cct" / "secrets" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)
    return path


def test_sec_01_cmd_path_runs_cmd_with_the_name_and_reads_stdout(tmp_path, monkeypatch):
    seen = []

    def run(argv, **kw):
        seen.append((argv, kw))
        return subprocess.CompletedProcess(argv, 0, stdout=f"  {VALUE}\n")

    monkeypatch.setattr(subprocess, "run", run)
    env = _env(tmp_path, {"CCT_SECRET_CMD": "cct-secret get", "CCT_SECRET_K": "ignored-env-value"})
    assert sp.read("grp/k", env) == VALUE
    argv, kw = seen[0]
    assert argv == ["cct-secret", "get", "grp/k"] and kw["stderr"] == subprocess.DEVNULL
    assert "shell" not in kw  # never a shell
    _file(tmp_path, "grp/k", 0o600, "from-file")
    assert sp.read("grp/k", env) == VALUE  # the command wins over env and file


@pytest.mark.parametrize("how", ["rc", "empty", "oserror", "timeout", "badcmd"])
def test_sec_02_cmd_failures_are_clean_errors_without_a_value(tmp_path, monkeypatch, how):
    def run(argv, **kw):
        if how == "oserror":
            raise FileNotFoundError(VALUE)  # even a hostile OSError text must not leak
        if how == "timeout":
            raise subprocess.TimeoutExpired(argv, 5, output=VALUE)
        return subprocess.CompletedProcess(
            argv, 1 if how == "rc" else 0, stdout=VALUE if how == "rc" else " \n"
        )

    monkeypatch.setattr(subprocess, "run", run)
    cmd = "'unterminated" if how == "badcmd" else "x get"
    with pytest.raises(sp.SecretError) as e:
        sp.read("name", _env(tmp_path, {"CCT_SECRET_CMD": cmd}))
    assert VALUE not in str(e.value) and "CCT_SECRET_CMD" in str(e.value)
    assert sp.read_or_empty("name", _env(tmp_path, {"CCT_SECRET_CMD": cmd})) == ""


def test_sec_03_env_path_normalises_the_name(tmp_path):
    assert sp.env_name("hosta/box-key.x") == "CCT_SECRET_HOSTA_BOX_KEY_X"
    env = _env(tmp_path, {"CCT_SECRET_HOSTA_BOX_KEY_X": f" {VALUE} "})
    assert sp.read("hosta/box-key.x", env) == VALUE
    assert sp.read_or_empty("hosta/box-key.x", env) == VALUE


def test_sec_04_file_path_accepts_0600_and_refuses_anything_looser(tmp_path):
    path = _file(tmp_path, "sub/k", 0o600)
    assert sp.read("sub/k", _env(tmp_path)) == VALUE
    for mode in (0o644, 0o640, 0o604, 0o660):
        path.chmod(mode)
        with pytest.raises(sp.SecretError) as e:
            sp.read("sub/k", _env(tmp_path))
        msg = str(e.value)
        assert f"{mode:04o}" in msg and "chmod 600" in msg and VALUE not in msg
    assert sp.read_or_empty("sub/k", _env(tmp_path)) == ""


def test_sec_05_file_must_be_a_regular_file_never_a_symlink_or_a_dir(tmp_path):
    real = _file(tmp_path, "real", 0o600)
    link = real.parent / "link"
    link.symlink_to(real)
    with pytest.raises(sp.SecretError, match="cannot open"):
        sp.read("link", _env(tmp_path))
    (real.parent / "adir").mkdir()
    with pytest.raises(sp.SecretError, match="regular file"):
        sp.read("adir", _env(tmp_path))
    fifo_like = real.parent / "x"
    fifo_like.write_text("v")
    fifo_like.chmod(0o600)
    other = os.getuid() + 1
    real_fstat = os.fstat

    def fake_fstat(fd):
        st = real_fstat(fd)
        return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, other, *st[5:]))

    os.fstat = fake_fstat
    try:
        with pytest.raises(sp.SecretError, match="mode 0600"):
            sp.read("x", _env(tmp_path))
    finally:
        os.fstat = real_fstat


def test_sec_06_env_beats_file_and_order_is_cmd_env_file(tmp_path):
    _file(tmp_path, "k", 0o600, "from-file")
    assert sp.read("k", _env(tmp_path)) == "from-file"
    assert sp.read("k", _env(tmp_path, {"CCT_SECRET_K": "from-env"})) == "from-env"


def test_sec_07_missing_secret_is_the_standard_message(tmp_path):
    with pytest.raises(sp.SecretError) as e:
        sp.read("grp/some-key", _env(tmp_path))
    want = "secret grp/some-key not configured: set CCT_SECRET_CMD or CCT_SECRET_GRP_SOME_KEY"
    assert str(e.value) == want == sp.missing("grp/some-key")
    assert sp.read_or_empty("grp/some-key", _env(tmp_path)) == ""


@pytest.mark.parametrize(
    "bad", ["", "../x", "a/../b", "/abs", "a/", "x y", "a;b", "-x" * 100, ".hid"]
)
def test_sec_08_odd_names_are_refused_before_anything_runs(tmp_path, bad):
    with pytest.raises(sp.SecretError, match="not a plain name"):
        sp.read(bad, _env(tmp_path))
    with pytest.raises(sp.SecretError, match="not a plain name"):
        sp.shell_get(bad, _env(tmp_path))


def test_sec_09_shell_get_uses_the_cmd_or_the_module_and_quotes(tmp_path):
    assert (
        sp.shell_get("a/b", _env(tmp_path, {"CCT_SECRET_CMD": "cct-secret get"}))
        == "cct-secret get a/b"
    )
    mod = sp.shell_get("a/b", _env(tmp_path))
    assert "-m cct.secretprov a/b" in mod and "PYTHONPATH=" in mod and sys.executable in mod


def test_sec_10_main_prints_the_value_only_on_stdout_and_errors_clean(tmp_path, capsys):
    env = _env(tmp_path, {"CCT_SECRET_K": VALUE})
    old = dict(os.environ)
    try:
        os.environ.update(env)
        os.environ.pop("CCT_SECRET_CMD", None)
        assert sp.main(["k"]) == 0
        out = capsys.readouterr()
        assert out.out == VALUE + "\n" and out.err == ""
        assert sp.main(["nope"]) == 1
        out = capsys.readouterr()
        assert out.out == "" and "secret nope not configured" in out.err
        assert sp.main([]) == 2 and "usage" in capsys.readouterr().err
    finally:
        os.environ.clear()
        os.environ.update(old)


def test_sec_11_module_runs_as_a_script_in_a_real_process(tmp_path):
    root = os.path.dirname(os.path.dirname(os.path.abspath(sp.__file__)))
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "PYTHONPATH": root,
           "CCT_SECRET_K": VALUE, "CCT_TEST_MODE": "1"}  # fmt: skip
    ok = subprocess.run([sys.executable, "-m", "cct.secretprov", "k"], env=env,
                        capture_output=True, text=True, check=False)  # fmt: skip
    assert ok.returncode == 0 and ok.stdout == VALUE + "\n"
    bad = subprocess.run([sys.executable, "-m", "cct.secretprov", "zzz"], env=env,
                         capture_output=True, text=True, check=False)  # fmt: skip
    assert bad.returncode == 1 and VALUE not in bad.stdout + bad.stderr


def test_sec_12_environment_includes_the_profile_key(tmp_path, monkeypatch):
    (tmp_path / ".cct").mkdir()
    (tmp_path / ".cct" / "config").write_text('CCT_SECRET_CMD="cct-secret get"\n')
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CCT_SECRET_CMD", raising=False)
    monkeypatch.delenv("CCT_PROFILE", raising=False)
    got = sp.environment().get("CCT_SECRET_CMD")  # USER's one profile line
    assert got == "cct-secret get"
    monkeypatch.setattr(
        subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 0, stdout=VALUE)
    )
    assert sp.read("n") == VALUE  # env=None resolves through the profile


def test_sec_13_no_value_in_any_message_or_log(tmp_path, monkeypatch, capsys, caplog):
    """The value is read and returned, yet appears in no error, log record or captured output."""
    monkeypatch.setattr(
        subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 0, stdout=VALUE)
    )
    assert sp.read("n", _env(tmp_path, {"CCT_SECRET_CMD": "x"})) == VALUE
    path = _file(tmp_path, "f", 0o644)
    with pytest.raises(sp.SecretError) as e:
        sp.read("f", _env(tmp_path))
    out = capsys.readouterr()
    assert VALUE not in str(e.value) + out.out + out.err + caplog.text
    assert stat.S_IMODE(path.stat().st_mode) == 0o644  # we never chmod behind the user's back


def test_sec_14_cct_dir_moves_the_secrets_directory(tmp_path):
    other = tmp_path / "elsewhere"
    (other / "secrets").mkdir(parents=True)
    f = other / "secrets" / "k"
    f.write_text(VALUE)
    f.chmod(0o600)
    assert sp.read("k", _env(tmp_path, {"CCT_DIR": str(other)})) == VALUE


def test_sec_15_running_the_module_in_process_exits_with_main_status(monkeypatch, capsys):
    import runpy

    monkeypatch.setenv("CCT_SECRET_K", VALUE)
    monkeypatch.setattr(sys, "argv", ["secretprov", "k"])
    with pytest.raises(SystemExit) as e:
        runpy.run_module("cct.secretprov", run_name="__main__")
    assert e.value.code == 0 and capsys.readouterr().out == VALUE + "\n"


def test_sec_16_cct_dir_is_expanded_the_way_config_does(tmp_path, monkeypatch):
    """`CCT_DIR=~/.cct` in the profile: the file was looked for at a RELATIVE `~/.cct/secrets/k`."""
    from cct.config import Config

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("STATE", str(tmp_path / "state"))
    _file(tmp_path, "k", 0o600)
    (tmp_path / "state" / "secrets").mkdir(parents=True)
    moved = tmp_path / "state" / "secrets" / "k"
    moved.write_text("moved-value")
    moved.chmod(0o600)
    for spelled, want in (("~/.cct", VALUE), ("$STATE", "moved-value")):
        env = _env(tmp_path, {"CCT_DIR": spelled})
        assert sp.read("k", env) == want
        assert os.path.isfile(os.path.join(Config.from_env(env).cct_dir, "secrets", "k"))


def test_sec_17_a_fifo_never_blocks_and_binary_is_refused_not_altered(tmp_path):
    path = _file(tmp_path, "bin", 0o600)
    path.write_bytes(b"abc\xff\xfedef")
    with pytest.raises(sp.SecretError, match="not UTF-8"):
        sp.read("bin", _env(tmp_path))
    fifo = path.parent / "fifo"
    os.mkfifo(fifo, 0o600)
    code = "import sys; from cct import secretprov as s; print(s.read_or_empty('fifo') == '')"
    repo = os.path.dirname(os.path.dirname(os.path.abspath(sp.__file__)))
    env = {**os.environ, "HOME": str(tmp_path), "PYTHONPATH": repo}
    env.pop("CCT_DIR", None)
    got = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=30
    )
    assert got.stdout == "True\n", got.stderr
