"""FVW: `cct fleet-report view|split|tmux-keys` — the fleet report inside the terminal."""

import io
import json
import os
import re
import time
import types

import pytest

from cct import cli, fleetreport, fleetview, humanlog

NOW = 1_800_000_000.0
ANSI = re.compile(r"\x1b\[[0-9;]*m")
REP = {
    "fleet": "nova",
    "manager": "nova-master",
    "ts": "2027-01-15T07:45:00Z",
    "cooking": "ablation runs on the third model, plus a rather long second clause that must wrap",
    "needs_human": [
        {
            "item": "pick the model",
            "why": "blocks the sweep",
            "agent": "nova-dev",
            "answer_type": "yn",
            "since": "2027-01-12T08:00:00Z",
        },
        {"item": "approve spend", "recommendation": "say yes"},
    ],
    "roadmap": [
        {"item": "queued thing", "state": "queued"},
        {"item": "shipped thing", "state": "done"},
        {"item": "live thing", "state": "active", "note": "half way"},
        {"item": "stuck thing", "state": "blocked"},
    ],
}


def stamp(offset):
    import time

    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - offset))


def plain(text):
    return ANSI.sub("", text)


def data(rep=REP, user=()):
    return {"fleet": "nova", "report": rep, "user": list(user)}


def test_fvw_01_age():
    assert fleetview.age(stamp(120), NOW) == "2m"
    assert fleetview.age(stamp(7200), NOW) == "2h"
    assert fleetview.age(stamp(3 * 86400), NOW) == "3d"
    assert fleetview.age(stamp(-50), NOW) == "0m"  # a stamp from the future is not negative
    assert fleetview.age("garbage", NOW) == ""
    assert fleetview.age(None, NOW) == ""


def test_fvw_02_sections_and_order():
    user = [{"ts": stamp(600), "agent": "nova-dev", "source": "transcript"}]
    rep = {**REP, "ts": stamp(300)}
    text = plain(fleetview.render(data(rep, user), 80, color=False, now=NOW))
    heads = re.findall(r"╭─ (.*?) ─", text)
    assert heads == [
        "Fleet report · nova",
        "Cooking",
        "Needs from the human (2)",
        "Roadmap · active",
        "Roadmap · done",
        "Last messages from the human",
    ]
    assert "updated 5m ago" in text and "manager nova-master" in text
    assert "pick the model — blocks the sweep" in text
    assert "nova-dev, yes/no · waiting 3d" in text  # needs: owner, answer type, age
    assert "recommend: say yes" in text and "recommend: (none given)" in text
    # active before blocked before queued; done apart
    order = [text.index(x) for x in ("live thing", "stuck thing", "queued thing", "shipped thing")]
    assert order == sorted(order)
    assert "half way" in text and "10m ago · transcript" in text


def test_fvw_03_colour_only_when_asked():
    assert "\x1b[" in fleetview.render(data(), 80, color=True, now=NOW)
    assert "\x1b[" not in fleetview.render(data(), 80, color=False, now=NOW)


@pytest.mark.parametrize("width", [30, 36, 60])
def test_fvw_04_wraps_to_the_terminal_width(width):
    text = plain(fleetview.render(data(), width, color=True, now=NOW))
    assert max(len(ln) for ln in text.splitlines()) <= width
    assert "clause that must wrap" in " ".join(text.split())  # nothing lost by wrapping


def test_fvw_05_empty_states():
    bare = {"fleet": "nova", "manager": "m", "ts": stamp(60), "v": 1}
    text = plain(fleetview.render(data(bare), 80, color=False, now=NOW))
    for line in (
        "nothing posted",
        "nothing needs the human",
        "nothing active",
        "nothing done yet",
        "none in the last 3 days",
    ):
        assert line in text
    no_card = plain(fleetview.render(data(None), 80, color=False, now=NOW))
    assert "no report for this fleet yet" in no_card and "Cooking" not in no_card
    notime = plain(fleetview.render(data({**bare, "ts": "bad"}), 80, color=False, now=NOW))
    assert "updated" not in notime


class _Tmux:
    def __init__(self, out="", rc=0, panes="%1 %2", option=""):
        self.out, self.rc, self.panes, self.option, self.calls = out, rc, panes, option, []

    def run(self, *args, **_k):
        self.calls.append(args)
        if args[0] == "show-options":
            return types.SimpleNamespace(returncode=0, stdout=self.option + "\n")
        if args[0] == "list-panes":
            return types.SimpleNamespace(returncode=0, stdout=self.panes.replace(" ", "\n"))
        if args[0] == "split-window":
            return types.SimpleNamespace(returncode=self.rc, stdout="%9\n")
        return types.SimpleNamespace(returncode=self.rc, stdout=self.out)


def test_fvw_06_pane_fleet_option_then_mapping_then_none(iso):
    assert fleetview.pane_fleet(iso.cfg, _Tmux("nova\tsess"), "%1") == "nova"
    iso.write_mapping(iso.name("w"), uuid="u-w", fleet="mapped")
    assert fleetview.pane_fleet(iso.cfg, _Tmux(f"\t{iso.name('w')}"), "%1") == "mapped"
    assert fleetview.pane_fleet(iso.cfg, _Tmux("\t"), "%1") == ""
    assert fleetview.pane_fleet(iso.cfg, _Tmux("", rc=1), "%1") == ""


asked = []


@pytest.fixture
def wired(monkeypatch):
    monkeypatch.setattr(fleetview, "dash_user", lambda cfg, fleet: None)  # no dash: human-log
    monkeypatch.setattr(fleetreport, "show", lambda cfg, fleet: (REP, []))
    asked.clear()

    def rows(cfg, since, **kw):
        asked.append(kw)
        return [
            {"fleet": "nova", "agent": "old", "ts": stamp(900), "source": "dash"},
            {"fleet": "nova", "agent": "new", "ts": stamp(60), "source": "transcript"},
        ]

    monkeypatch.setattr(humanlog, "rows", rows)


def test_fvw_07_build_filters_the_fleet_and_lists_newest_first(iso, wired):
    d = fleetview.build(iso.cfg, "nova", NOW)
    assert [r["agent"] for r in d["user"]] == ["new", "old"]
    # the fallback reads only this fleet's newest transcripts, never everybody's
    assert asked == [{"fleet": "nova", "max_transcripts": fleetview._FALLBACK_TRANSCRIPTS}]


def test_fvw_08_view_by_fleet_pane_and_no_fleet(iso, wired, monkeypatch):
    out = io.StringIO()
    assert (
        fleetview.run(iso.cfg, _Tmux(), ["--fleet", "nova", "--no-color", "--width", "70"], out)
        == 0
    )
    assert "Needs from the human (2)" in out.getvalue() and "\x1b[" not in out.getvalue()
    out = io.StringIO()
    fleetview.run(iso.cfg, _Tmux("nova\ts"), ["--pane", "%3", "--color"], out)
    assert "\x1b[" in out.getvalue()
    monkeypatch.setenv("TMUX_PANE", "%4")  # no flag: the pane the process runs in
    out = io.StringIO()
    fleetview.run(iso.cfg, _Tmux("nova\ts"), [], out)
    assert "Fleet report · nova" in out.getvalue()
    monkeypatch.delenv("TMUX_PANE")
    out = io.StringIO()
    assert fleetview.run(iso.cfg, _Tmux(), [], out) == 0
    assert out.getvalue().strip() == "this agent has no fleet"
    out = io.StringIO()
    fleetview.run(iso.cfg, _Tmux("\t"), ["--pane", "%3"], out)
    assert out.getvalue().strip() == "this agent has no fleet"


def test_fvw_09_the_switch_turns_it_off(iso, capsys):
    from cct.config import Config

    off = Config.from_env({**iso.env, "CCT_FLEET_VIEW": "off"})
    assert fleetview.run(off, _Tmux(), ["--fleet", "nova"]) == 1
    assert "switched off" in capsys.readouterr().err
    assert fleetview.split(off, _Tmux(), "%1") == 1


class _TTY(io.StringIO):
    def isatty(self):
        return True


def test_fvw_12_split_toggles(iso):
    tmux = _Tmux(option="")
    assert fleetview.split(iso.cfg, tmux, "%1") == 0  # none open: split + remember
    names = [c[0] for c in tmux.calls]
    assert "split-window" in names
    split_call = next(c for c in tmux.calls if c[0] == "split-window")
    assert "50%" in split_call and "fleet-report view --pane %1 --pager --color" in split_call[-1]
    assert tmux.calls[-1][:5] == ("set-option", "-w", "-t", "%1", "@cct_frv")
    assert tmux.calls[-1][-1] == "%9"
    tmux = _Tmux(option="%2", panes="%1 %2")  # open: close it, forget it
    assert fleetview.split(iso.cfg, tmux, "%1") == 0
    assert ("kill-pane", "-t", "%2") in tmux.calls
    assert any(c[:2] == ("set-option", "-wu") for c in tmux.calls)
    tmux = _Tmux(option="%7", panes="%1")  # stale (closed by hand): forget it AND reopen
    assert fleetview.split(iso.cfg, tmux, "%1") == 0
    assert not any(c[0] == "kill-pane" for c in tmux.calls)
    assert any(c[0] == "split-window" for c in tmux.calls)
    assert fleetview.split(iso.cfg, _Tmux(rc=1), "%1") == 1  # tmux refused the split


def test_fvw_13_keys_snippet_and_install(iso, tmp_path):
    snip = fleetview.keys_snippet()
    assert "run-shell \"tmux split-window -Z -h -t '#{pane_id}'" in snip
    assert "display-popup" not in snip and "|| true" in snip
    assert "bind-key -n M-R run-shell" in snip and "--pager" in snip
    conf = tmp_path / "tmux.conf"
    conf.write_text("set -g mouse on")  # no trailing newline
    notes = fleetview.install_keys(iso.cfg, str(conf))
    assert any("backed up" in n for n in notes) and any("not re-sourced" in n for n in notes)
    assert len(list(tmp_path.glob("tmux.conf.cct-bak-*"))) == 1
    body = conf.read_text()
    assert body.startswith("set -g mouse on\nsource-file -q ") and body.count("source-file") == 1
    again = fleetview.install_keys(iso.cfg, str(conf))
    assert any("already sources" in n for n in again) and conf.read_text() == body
    fresh = tmp_path / "new.conf"  # no conf yet: nothing to back up
    notes = fleetview.install_keys(iso.cfg, str(fresh))
    assert not any("backed up" in n for n in notes) and "source-file" in fresh.read_text()


def test_fvw_14_command_dispatch(iso, wired, capsys, tmp_path, monkeypatch):
    monkeypatch.delenv("TMUX_PANE", raising=False)
    out = io.StringIO()
    assert fleetview.command(iso.cfg, _Tmux(), ["tmux-keys"], out) == 0
    assert "M-R" in out.getvalue()
    out = io.StringIO()
    conf = tmp_path / "c.conf"
    assert (
        fleetview.command(iso.cfg, _Tmux(), ["tmux-keys", "--install", "--conf", str(conf)], out)
        == 0
    )
    assert "wrote" in out.getvalue() and conf.exists()
    assert fleetview.command(iso.cfg, _Tmux(), ["view", "--fleet", "nova"], io.StringIO()) == 0
    assert fleetview.command(iso.cfg, _Tmux(), ["split", "--pane", "%1"], io.StringIO()) == 0
    with pytest.raises(Exception, match="split --pane"):
        fleetview.command(iso.cfg, _Tmux(), ["split"], io.StringIO())


def test_fvw_15_the_cli_verb_reaches_the_viewer(iso, wired, capsys):
    assert cli.cmd_fleet_report(iso.cfg, ["view", "--fleet", "nova", "--no-color"]) == 0
    assert "Roadmap · active" in capsys.readouterr().out
    assert cli.cmd_fleet_report(iso.cfg, ["tmux-keys"]) == 0
    assert "M-r" in capsys.readouterr().out


DASH_ROWS = {
    "rows": [
        {"ts": stamp(600), "agent": "nova-dev", "text": "ship it", "reply": "on it, running tests"},
        {"ts": stamp(900), "agent": "nova-dev", "text": "and the docs", "reply": None},
        {"ts": stamp(60), "agent": "elsewhere", "text": "not this fleet", "reply": "no"},
        {"ts": stamp(70), "agent": "nova-dev", "text": "", "reply": "no text, skipped"},
        "junk",
    ]
}


class _Resp(io.StringIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_fvw_16_dash_rows_give_his_text_and_the_first_reply(iso, monkeypatch):
    import json

    iso.write_mapping(iso.name("d"), uuid="u-d", fleet="nova")
    rows = {**DASH_ROWS}
    rows["rows"] = [
        {**r, "agent": iso.name("d")} if isinstance(r, dict) and r["agent"] == "nova-dev" else r
        for r in rows["rows"]
    ]
    seen = []
    monkeypatch.setattr(
        fleetview.urllib.request,
        "urlopen",
        lambda url, timeout: seen.append((url, timeout)) or _Resp(json.dumps(rows)),
    )
    got = fleetview.dash_user(iso.cfg, "nova")
    assert [r["text"] for r in got] == ["ship it", "and the docs"]  # this fleet, with text
    assert seen == [("http://127.0.0.1:8765/api/human-last", 1)]
    text = plain(
        fleetview.render({"fleet": "nova", "report": None, "user": got}, 70, color=False, now=NOW)
    )
    assert "ship it" in text and "↳ on it, running tests" in text and "10m ago" in text
    assert text.count("↳") == 1  # the unanswered one has no reply line


@pytest.mark.parametrize("failure", ["down", "junk"])
def test_fvw_17_a_dead_dash_falls_back_to_human_log_rows(iso, wired, monkeypatch, failure):
    def opener(url, timeout):
        if failure == "down":
            raise OSError("refused")
        return _Resp("not json")

    monkeypatch.setattr(fleetview.urllib.request, "urlopen", opener)
    monkeypatch.undo()  # the real dash_user, with the opener below
    monkeypatch.setattr(fleetview.urllib.request, "urlopen", opener)
    monkeypatch.setattr(fleetreport, "show", lambda cfg, fleet: (REP, []))
    calls = []
    monkeypatch.setattr(humanlog, "rows", lambda cfg, since, **kw: calls.append(kw) or [])
    assert fleetview.dash_user(iso.cfg, "nova") is None
    built_fb = fleetview.build(iso.cfg, "nova", NOW)
    assert built_fb["user"] == [] and len(calls) == 1 and built_fb["user_source"] == "fallback"


def test_fvw_17b_a_dash_with_nothing_for_the_fleet_is_final(iso, monkeypatch):
    import json

    monkeypatch.setattr(
        fleetview.urllib.request, "urlopen", lambda url, timeout: _Resp(json.dumps({"rows": []}))
    )
    monkeypatch.setattr(fleetreport, "show", lambda cfg, fleet: (REP, []))

    scans = []
    monkeypatch.setattr(humanlog, "rows", lambda *a, **k: scans.append(1) or [])
    got = fleetview.build(iso.cfg, "nova", NOW)
    assert got["user"] == [] and got["user_source"] == "dash"
    assert scans == []  # the slow human-log scan did not run


def test_fvw_17c_the_dash_rows_name_their_fleet(iso, monkeypatch):
    import json

    rows = [  # a host-b host with no mapping for user's agents: the row's own fleet decides
        {"ts": stamp(5), "agent": "user-only", "fleet": "nova", "text": "mine", "reply": None},
        {"ts": stamp(6), "agent": "user-x", "fleet": "other", "text": "not mine", "reply": None},
        {"ts": stamp(7), "agent": "user-y", "fleet": "", "text": "no fleet", "reply": None},
    ]
    monkeypatch.setattr(
        fleetview.urllib.request,
        "urlopen",
        lambda url, timeout: _Resp(json.dumps({"rows": rows})),
    )
    assert [r["text"] for r in fleetview.dash_user(iso.cfg, "nova")] == ["mine"]


def test_fvw_18_default_tmux_conf_is_under_the_config_home(tmp_path, iso, capsys):
    from cct.config import Config

    cfg = Config.from_env({**iso.env, "HOME": str(tmp_path)})
    assert fleetview.command(cfg, _Tmux(), ["tmux-keys", "--install"], io.StringIO()) == 0
    assert "source-file" in (tmp_path / ".tmux.conf").read_text()


def test_fvw_19_build_prefers_the_dash_rows_over_human_log(iso, wired, monkeypatch):
    rows = [{"agent": "a", "text": "hi", "ts": stamp(5), "reply": None}]
    monkeypatch.setattr(fleetview, "dash_user", lambda cfg, fleet: rows)
    assert fleetview.build(iso.cfg, "nova", NOW)["user"] == rows


def test_fvw_20_literal_pane_format_is_no_pane(iso, wired, monkeypatch):
    monkeypatch.delenv("TMUX_PANE", raising=False)
    out = io.StringIO()
    fleetview.run(iso.cfg, _Tmux("nova\ts"), ["--pane", "#{pane_id}"], out)
    assert out.getvalue().strip() == "this agent has no fleet"
    monkeypatch.setenv("TMUX_PANE", "%4")  # the literal falls back to the process's own pane
    out = io.StringIO()
    fleetview.run(iso.cfg, _Tmux("nova\ts"), ["--pane", "#{pane_id}"], out)
    assert "Fleet report · nova" in out.getvalue()


# ── the cache, the warm-up, the bench entry point and the viewer wiring ───────────────────
@pytest.fixture
def built(iso, wired):
    return iso.cfg


def test_fvw_23_cache_roundtrip(built):
    assert fleetview.read_cache(built, "nova") is None
    fleetview.write_cache(built, "nova", {"fleet": "nova", "report": REP, "user": []}, NOW)
    got = fleetview.read_cache(built, "nova")
    assert got["at"] == NOW and got["report"]["manager"] == "nova-master"
    path = fleetview.cache_path(built, "a/b")
    assert os.path.basename(path) == "a_b.json"  # a fleet name never leaves the directory
    with (
        open(fleetview.cache_path(built, "bad"), "w")
        if os.makedirs(os.path.dirname(path), exist_ok=True) is None
        else None as fh
    ):
        fh.write("[1]")
    assert fleetview.read_cache(built, "bad") is None


def test_fvw_24_warm_writes_debounces_and_never_raises(built, monkeypatch):
    monkeypatch.setattr(fleetview.os, "nice", lambda n: (_ for _ in ()).throw(OSError("no")))
    assert fleetview.warm(built, "nova") == 0
    first = fleetview.read_cache(built, "nova")
    assert first is not None and "Needs" not in first  # data, not text
    assert os.path.exists(fleetview.cache_path(built, "nova") + ".warm")
    fleetview.write_cache(built, "nova", {"fleet": "nova", "report": None, "user": []}, 1.0)
    assert fleetview.warm(built, "nova") == 0  # inside the minute: untouched
    assert fleetview.read_cache(built, "nova")["at"] == 1.0
    assert fleetview.warm(built, "nova", force=True) == 0  # forced: 5 s debounce, marker is fresh
    assert fleetview.read_cache(built, "nova")["at"] == 1.0
    old = time.time() - 30
    os.utime(fleetview.cache_path(built, "nova") + ".warm", (old, old))
    assert fleetview.warm(built, "nova", force=True) == 0
    assert fleetview.read_cache(built, "nova")["at"] > 1.0


def test_fvw_25_warm_gives_up_quietly(built, monkeypatch):
    def slow(cfg, fleet, now):
        raise TimeoutError("budget")

    monkeypatch.setattr(fleetview, "build", slow)
    assert fleetview.warm(built, "nova") == 0
    assert fleetview.read_cache(built, "nova") is None  # nothing half-written
    with pytest.raises(TimeoutError):
        fleetview._timeout(14, None)
    import signal

    assert signal.getitimer(signal.ITIMER_REAL)[0] == 0  # the alarm is always disarmed


def test_fvw_26_spawn_warm_only_when_somebody_looks(built, monkeypatch):
    spawned = []
    monkeypatch.setattr("cct.lifecycle._spawn_detached", lambda argv, env: spawned.append(argv))
    fleetview.spawn_warm(built, "nova")  # no cache yet: nobody looks
    assert spawned == []
    fleetview.write_cache(built, "nova", {"fleet": "nova", "report": REP, "user": []}, NOW)
    fleetview.spawn_warm(built, "nova")
    assert spawned[0][-4:] == ["--warm", "--force", "--fleet", "nova"]
    from cct.config import Config

    off = Config.from_env({**built.env, "CCT_FLEET_VIEW": "off"})
    fleetview.spawn_warm(off, "nova")
    assert len(spawned) == 1
    monkeypatch.setattr(
        "cct.lifecycle._spawn_detached", lambda a, e: (_ for _ in ()).throw(OSError("fork"))
    )
    fleetview.spawn_warm(built, "nova")  # a failing spawn never breaks `fleet-report set`


def test_fvw_27_run_warm_and_bench(built, capsys):
    assert fleetview.run(built, _Tmux(), ["--fleet", "nova", "--warm"]) == 0
    assert fleetview.read_cache(built, "nova") is not None
    out = io.StringIO()
    assert fleetview.run(built, _Tmux(), ["--fleet", "nova", "--bench"], out) == 0
    row = json.loads(out.getvalue())
    assert row["fleet"] == "nova" and row["cached"] is True and row["lines"] > 5
    assert row["user_source"] in ("dash", "fallback")
    assert {"cache_ms", "build_ms", "render_ms"} <= set(row)
    assert fleetview.run(built, _Tmux(), ["--fleet", "nova", "--warm", "--force"]) == 0


def test_fvw_28_the_viewer_gets_cached_data_at_once(built, monkeypatch):
    spawned = []
    monkeypatch.setattr(fleetview, "spawn_warm", lambda cfg, fleet: spawned.append(fleet))
    src = fleetview._source(built, "nova", False)
    title, body = src(70, False)  # cold: one build, written to the cache
    assert "Fleet report · nova" in title and "refreshed 0s ago" in title
    assert "Roadmap · active" in body and spawned == []
    cached = fleetview.read_cache(built, "nova")
    src(70, False)  # a fresh cache: shown as it is, nothing started
    assert spawned == []
    fleetview.write_cache(built, "nova", cached, time.time() - 30)
    title, _ = src(70, False)
    assert "refreshed 30s ago" in title and spawned == ["nova"]  # ... and a warm-up is started
    title, _ = src(70, True)  # `r`: build now
    assert "refreshed 0s ago" in title
    bare = fleetview._source(built, "none", False)  # no card: no "updated" in the title
    monkeypatch.setattr(fleetreport, "show", lambda cfg, fleet: (None, []))
    assert "updated" not in bare(70, True)[0]


def test_fvw_29_pager_hands_over_to_the_viewer(built, monkeypatch):
    shown = []

    def fake_run(source, fd=0, out=None, stamp=lambda: -1.0):
        shown.append((source(60, False)[0], stamp()))
        return True

    monkeypatch.setattr(fleetview.viewer, "run", fake_run)
    out = _TTY()
    assert fleetview.run(built, _Tmux(), ["--fleet", "nova", "--pager"], out) == 0
    assert shown[0][0].startswith("Fleet report · nova") and shown[0][1] > 0
    assert out.getvalue() == ""  # the viewer drew it, not print
    # no fleet: the viewer shows the one-line reason
    monkeypatch.delenv("TMUX_PANE", raising=False)
    fleetview.run(built, _Tmux(), ["--pager"], out)
    assert shown[1][0] == "Fleet report"
    # not a terminal on stdin: the viewer declines and the text is printed
    monkeypatch.setattr(fleetview.viewer, "run", lambda *a, **k: False)
    out = _TTY()
    fleetview.run(built, _Tmux(), ["--fleet", "nova", "--pager", "--no-color"], out)
    assert "Roadmap · active" in out.getvalue()
    out = _TTY()
    fleetview.run(built, _Tmux(), ["--pager"], out)
    assert out.getvalue().strip() == "this agent has no fleet"


def test_fvw_30_the_keys_warm_the_cache_without_blocking(built):
    snip = fleetview.keys_snippet()
    assert "set-option -g focus-events on" in snip
    for hook in ("client-attached[71]", "pane-focus-in[72]"):
        line = next(ln for ln in snip.splitlines() if f"set-hook -g {hook}" in ln)
        assert "run-shell -b" in line and "nice -n 19" in line  # detached, lowest priority
        assert "--warm --fleet '#{@fleet}' --pane '#{pane_id}'" in line
        assert line.rstrip().endswith('>/dev/null 2>&1\\""')


def test_fvw_31_mtime_of_a_missing_file_is_zero(tmp_path):
    assert fleetview._mtime(str(tmp_path / "nope")) == 0.0
    assert fleetview._mtime(str(tmp_path)) > 0


def test_fvw_32_humanlog_reads_only_the_fleet_and_the_newest_transcripts(
    tmp_path, iso, monkeypatch
):
    local, mtimes = {}, {}
    for i, fleet in enumerate(["nova", "nova", "nova", "other", "nova"]):
        path = tmp_path / f"t{i}.jsonl"
        path.write_text("")
        os.utime(path, (NOW + i * 10, NOW + i * 10))
        local[f"a{i}"] = {"fleet": fleet, "engine": "claude" if i != 4 else "codex", "p": str(path)}
        mtimes[f"a{i}"] = NOW + i * 10
    local["gone"] = {"fleet": "nova", "engine": "claude", "p": ""}  # no transcript at all
    local["blank"] = None
    monkeypatch.setattr(humanlog.transcripts, "locate", lambda cfg, m: m["p"])
    got = humanlog._candidates(iso.cfg, local, 0.0, "nova", 0)
    assert [n for n, _p in got] == ["a0", "a1", "a2"]  # the fleet, claude only, by name
    assert [n for n, _p in humanlog._candidates(iso.cfg, local, 0.0, "", 0)] == [
        "a0",
        "a1",
        "a2",
        "a3",
    ]
    assert [n for n, _p in humanlog._candidates(iso.cfg, local, 0.0, "nova", 2)] == ["a1", "a2"]
    assert humanlog._candidates(iso.cfg, local, NOW + 15, "nova", 0) == [
        ("a2", local["a2"]["p"])
    ]  # older than `since`: not read


def test_fvw_33_the_dash_url_is_durable(iso, monkeypatch):
    def cfg_with(**env):
        return types.SimpleNamespace(env=env)

    ssh_out = {"out": "user x\nhostname 100.1.2.3\nport 22\n"}
    argvs = []

    def fake_run(argv, **kw):
        argvs.append(argv)
        if ssh_out["out"] is None:
            raise OSError("no ssh")
        return types.SimpleNamespace(stdout=ssh_out["out"])

    monkeypatch.setattr(fleetview.subprocess, "run", fake_run)
    assert fleetview.dash_url(cfg_with()) == "http://127.0.0.1:8765"
    assert argvs == []  # nothing configured: ssh is never asked
    host = cfg_with(CCT_DASH_HOST="host-a")
    assert fleetview.dash_url(host) == "http://100.1.2.3:8765" and argvs == [
        ["ssh", "-G", "host-a"]
    ]
    both = cfg_with(CCT_DASH_HOST="host-a", CCT_DASH_URL="http://dash:9/")
    assert fleetview.dash_url(both) == "http://dash:9"  # the URL overrides the host
    ssh_out["out"] = "port 22\n"  # ssh knows no HostName: the alias itself
    assert fleetview.dash_url(host) == "http://host-a:8765"
    ssh_out["out"] = None  # no ssh binary
    assert fleetview.dash_url(host) == "http://host-a:8765"
