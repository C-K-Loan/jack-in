"""Window titles are durable: cct sets set-titles/set-titles-string whenever it makes a session."""

from types import SimpleNamespace

from cct import tmuxctl
from cct.config import Config


def _tmux(tmp_path, monkeypatch, env=None):
    cfg = Config.from_env({"HOME": str(tmp_path), "CCT_DIR": str(tmp_path), **(env or {})})
    t = tmuxctl.Tmux(cfg)
    calls = []

    def run(*a, **_k):
        calls.append(a)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(t, "run", run)
    return t, calls


def test_ttl_01_default_applies_both_options_in_one_call(tmp_path, monkeypatch):
    t, calls = _tmux(tmp_path, monkeypatch)
    t.new_session_detached("a", str(tmp_path), "true")
    opts = [c for c in calls if "set-titles" in c]
    assert len(opts) == 1
    assert opts[0] == (
        "set-option", "-g", "set-titles", "on", ";",
        "set-option", "-g", "set-titles-string", "cct: #S",
    )  # fmt: skip


def test_ttl_02_override_string_and_empty_leaves_tmux_alone(tmp_path, monkeypatch):
    t, calls = _tmux(tmp_path, monkeypatch, {"CCT_TMUX_TITLE": "ck: #S"})
    t.new_session_detached("a", str(tmp_path), "true")
    assert any("ck: #S" in c for c in calls)
    t, calls = _tmux(tmp_path, monkeypatch, {"CCT_TMUX_TITLE": ""})
    t.new_session_detached("a", str(tmp_path), "true")
    assert not any("set-titles" in c for c in calls)


def test_ttl_03_a_failing_option_call_never_fails_the_spawn(tmp_path, monkeypatch):
    t, _calls = _tmux(tmp_path, monkeypatch)
    ok = SimpleNamespace(returncode=0, stdout="", stderr="")
    bad = SimpleNamespace(returncode=1, stdout="", stderr="no server")
    monkeypatch.setattr(t, "run", lambda *a, **_k: bad if "set-titles" in a else ok)
    t.new_session_detached("a", str(tmp_path), "true")  # must not raise


def _links(tmp_path, monkeypatch, version, shown=""):
    t, calls = _tmux(tmp_path, monkeypatch)

    def run(*a, **_k):
        calls.append(a)
        out = version if a == ("-V",) else shown if a[:1] == ("show-options",) else ""
        return SimpleNamespace(returncode=0, stdout=out, stderr="")

    monkeypatch.setattr(t, "run", run)
    return t, calls


_SET = ("set-option", "-as", "terminal-features", ",*:hyperlinks")


def test_ttl_04_tmux_34_appends_the_hyperlinks_feature_once(tmp_path, monkeypatch):
    t, calls = _links(tmp_path, monkeypatch, "tmux 3.4\n")
    t.new_session_detached("a", str(tmp_path), "true")
    assert calls.count(_SET) == 1  # appended with -as, never `set -s terminal-features X`
    assert calls.index(_SET) > calls.index(("show-options", "-s", "terminal-features"))
    calls.clear()
    t.new_session_detached("b", str(tmp_path), "true")  # the version is asked once per Tmux
    assert ("-V",) not in calls and calls.count(_SET) == 1


def test_ttl_05_old_tmux_skips_with_one_log_line(tmp_path, monkeypatch):
    t, calls = _links(tmp_path, monkeypatch, "tmux 3.3a\n")
    t.new_session_detached("a", str(tmp_path), "true")
    t.new_session_detached("b", str(tmp_path), "true")
    assert _SET not in calls and not any(c[:1] == ("show-options",) for c in calls)
    log = [
        p for p in tmp_path.rglob("*") if p.is_file() and "OSC 8" in p.read_text(errors="ignore")
    ]
    assert len(log) == 1
    assert sum(p.read_text().count("no OSC 8 links") for p in log) >= 1


def test_ttl_06_already_set_and_unreadable_version_do_nothing(tmp_path, monkeypatch):
    t, calls = _links(
        tmp_path, monkeypatch, "tmux 3.5\n", shown="terminal-features[3] *:hyperlinks\n"
    )
    t.new_session_detached("a", str(tmp_path), "true")
    assert _SET not in calls
    t, calls = _links(tmp_path, monkeypatch, "tmux master\n")
    t.new_session_detached("a", str(tmp_path), "true")
    assert _SET not in calls  # no number: skipped quietly


def test_ttl_07_a_tmux_error_on_the_probe_never_fails_the_spawn(tmp_path, monkeypatch):
    from cct.errors import failed

    t, calls = _tmux(tmp_path, monkeypatch)

    def run(*a, **_k):
        if a[:1] in (("-V",), ("show-options",)):
            raise failed("tmux wedged")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(t, "run", run)
    t.new_session_detached("a", str(tmp_path), "true")
    t._hyperlinks_ok = True
    t.apply_hyperlinks()  # the show-options arm raises too: still no failure
