"""`cct widget`: the list of private apps that may show one agent's chat. Fake mappings only."""

import importlib
import json
import os
import re
from types import SimpleNamespace

import pytest
from conftest import as_host

from cct import cli, isolation, mapping, orgs, privacy, settings, widget
from cct.config import Config
from cct.errors import EXIT_BLOCKED, EXIT_FAILED, EXIT_USAGE, CctError
from cct.jsonio import write_json_atomic

APP, AGENT = "https://kb.example", "kb-agent"


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    c = Config.from_env({"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "cct")})
    for fleet in ("kb", "secret"):
        orgs.add_fleet(c, "Acme", fleet, create_org=True)
    for name, fleet in ((AGENT, "kb"), ("hidden", "secret"), ("loner", "")):
        write_json_atomic(
            mapping.path(c, name),
            {"name": name, "fleet": fleet, "uuid": "u-" + name, "cct_uuid": "c-" + name},
        )
    settings.set_value(c, "fleet", "secret", privacy.SETTING_KEY, {"on": True})
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "")
    as_host(monkeypatch, c.home, c.process_env)
    privacy.reset()
    yield c
    privacy.reset()


def _refused(cfg, *argv):
    with pytest.raises(CctError) as e:
        cli.cmd_widget(cfg, list(argv))
    return e.value.exit_code, str(e.value)


def _audit(cfg):
    with open(os.path.join(cfg.cct_dir, "isolation-audit.jsonl"), encoding="utf-8") as fh:
        return [(r["verb"], r["scope"], r["verdict"]) for r in map(json.loads, fh)]


def test_allow_ls_rm(cfg, capsys):
    assert cli.cmd_widget(cfg, ["ls"]) == 0
    assert "no app may show a chat" in capsys.readouterr().out
    assert cli.cmd_widget(cfg, ["allow", APP, AGENT]) == 0
    (app,), wrong = widget.read(cfg)
    assert wrong == ""
    assert app[:5] == (APP, "kb", AGENT, "kb", ("c-" + AGENT, "u-" + AGENT))
    capsys.readouterr()
    assert cli.cmd_widget(cfg, ["ls"]) == 0
    assert capsys.readouterr().out == f"{APP}  {AGENT}  fleet=kb  label=kb\n"
    assert cli.cmd_widget(cfg, ["ls", "--json"]) == 0
    got = json.loads(capsys.readouterr().out)
    assert (got["apps"][0]["agent"], got["problem"]) == (AGENT, "")
    code, text = _refused(cfg, "allow", APP, AGENT)  # one origin, one agent
    assert code == EXIT_FAILED
    assert "already shows" in text
    code, text = _refused(cfg, "allow", APP + ":8443", AGENT)  # one label, one app
    assert code == EXIT_FAILED
    assert "--label" in text
    assert cli.cmd_widget(cfg, ["allow", APP + ":8443", AGENT, "--label", "second"]) == 0
    assert cli.cmd_widget(cfg, ["rm", APP]) == 0
    assert [a.label for a in widget.read(cfg)[0]] == ["second"]
    assert _refused(cfg, "rm", APP)[0] == EXIT_FAILED
    assert _audit(cfg) == [
        ("widget-allow", APP, "ok"),
        ("widget-allow", APP, "ok"),
        ("widget-allow", APP + ":8443", "ok"),
        ("widget-allow", APP + ":8443", "ok"),
        ("widget-rm", APP, "ok"),
    ]


def test_an_agent_may_close_but_not_open(cfg, monkeypatch):
    cli.cmd_widget(cfg, ["allow", APP, AGENT])
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "an agent pane")
    code, text = _refused(cfg, "allow", "https://other.example", AGENT)
    assert code == EXIT_BLOCKED
    assert "only the human" in text
    assert _audit(cfg)[-1] == ("widget-allow", "https://other.example", "refused")
    assert cli.cmd_widget(cfg, ["rm", APP]) == 0
    assert widget.read(cfg) == ([], "")


@pytest.mark.parametrize(
    "origin",
    [
        "http://kb.example",
        "https://KB.example",
        "https://*.example",
        "https://kb.example/",
        "https://kb.example; script-src *",
        "https://kb.example\n",
        "https://u@kb.example",
        "https://kb.example:0",
        "https://-kb.example",
        "https://",
    ],
)
def test_a_strange_origin_is_refused_and_not_read_either(cfg, origin):
    assert _refused(cfg, "allow", origin, AGENT)[0] == EXIT_USAGE
    cli.cmd_widget(cfg, ["allow", APP, AGENT])
    with open(widget.path(cfg), encoding="utf-8") as fh:
        data = json.load(fh)
    data["apps"].append({**data["apps"][0], "origin": origin})
    write_json_atomic(widget.path(cfg), data)
    apps, wrong = widget.read(cfg)
    assert [a.origin for a in apps] == [APP]
    assert "1 bad" in wrong


def test_who_may_not_be_shown(cfg):
    code, text = _refused(cfg, "allow", APP, "hidden")
    assert code == EXIT_BLOCKED
    assert "private" in text
    assert "no fleet" in _refused(cfg, "allow", APP, "loner")[1]
    assert "no agent" in _refused(cfg, "allow", APP, "nobody")[1]
    assert "no agent" in _refused(cfg, "allow", APP, "host:agent")[1]
    assert "--label" in _refused(cfg, "allow", APP, AGENT, "--label", "Bad Label")[1]
    assert not os.path.exists(widget.path(cfg))


@pytest.mark.parametrize(
    "change",
    [
        {"label": 1},
        {"label": "a" * 14},
        {"agent": "a b"},
        {"fleet": ""},
        {"ids": ["one"]},
        {"ids": "ab"},
        {"ids": ["one", 2]},
        {"added": "now"},
        {"added": True},
    ],
)
def test_a_hand_edited_entry_is_ignored(cfg, change):
    cli.cmd_widget(cfg, ["allow", APP, AGENT])
    with open(widget.path(cfg), encoding="utf-8") as fh:
        data = json.load(fh)
    data["apps"][0].update(change)
    write_json_atomic(widget.path(cfg), data)
    assert widget.read(cfg)[0] == []


@pytest.mark.parametrize("text", ["{", "[]", '{"v": 2, "apps": []}', '{"v": 1, "apps": {}}'])
def test_a_damaged_list_allows_nothing_and_is_never_written_over(cfg, capsys, text):
    os.makedirs(cfg.cct_dir, exist_ok=True)
    with open(widget.path(cfg), "w", encoding="utf-8") as fh:
        fh.write(text)
    apps, wrong = widget.read(cfg)
    assert apps == []
    assert "no app is allowed" in wrong
    assert _refused(cfg, "allow", APP, AGENT)[0] == EXIT_FAILED
    assert _refused(cfg, "rm", APP)[0] == EXIT_FAILED
    assert cli.cmd_widget(cfg, ["ls"]) == 0
    assert "no app is allowed" in capsys.readouterr().err
    with open(widget.path(cfg), encoding="utf-8") as fh:
        assert fh.read() == text


def test_rm_closes_an_app_beside_broken_entries_and_keeps_those(cfg, capsys):
    cli.cmd_widget(cfg, ["allow", APP, AGENT])
    with open(widget.path(cfg), encoding="utf-8") as fh:
        one = json.load(fh)["apps"][0]
    bad = [{"origin": "https://*.example", "more": 1}, "junk"]
    write_json_atomic(
        widget.path(cfg), {"v": 1, "apps": [bad[0], one, {**one, "agent": 5}, "junk"]}
    )
    assert _refused(cfg, "allow", "https://b.example", AGENT)[0] == EXIT_FAILED  # stays strict
    capsys.readouterr()
    assert cli.cmd_widget(cfg, ["rm", APP]) == 0
    assert "2 bad" in capsys.readouterr().err
    with open(widget.path(cfg), encoding="utf-8") as fh:
        assert json.load(fh) == {"v": 1, "apps": bad}


def test_a_label_named_twice_shows_neither(cfg):
    cli.cmd_widget(cfg, ["allow", APP, AGENT])
    with open(widget.path(cfg), encoding="utf-8") as fh:
        one = json.load(fh)["apps"][0]
    two = {**one, "origin": "https://b.example"}
    write_json_atomic(widget.path(cfg), {"v": 1, "apps": [one, two]})
    assert widget.read(cfg)[0] == []


def test_an_origin_named_twice_shows_neither_and_no_dict_is_no_entry(cfg):
    cli.cmd_widget(cfg, ["allow", APP, AGENT])
    with open(widget.path(cfg), encoding="utf-8") as fh:
        one = json.load(fh)["apps"][0]
    write_json_atomic(
        widget.path(cfg), {"v": 1, "apps": [one, {**one, "agent": "x"}, "https://a.example"]}
    )
    apps, wrong = widget.read(cfg)
    assert apps == []
    assert "3 bad" in wrong


@pytest.mark.parametrize(
    "argv", [[], ["allow", APP], ["allow", APP, AGENT, "--x", "y"], ["rm"], ["ls", "x"], ["show"]]
)
def test_usage(cfg, argv):
    code, text = _refused(cfg, *argv)
    assert code == EXIT_USAGE
    assert "usage: cct widget allow" in text


def test_mic_is_said_at_allow_and_nowhere_else(cfg, capsys):
    assert cli.cmd_widget(cfg, ["allow", APP, AGENT, "--mic", "--label", "voice"]) == 0
    assert f"{APP} itself can then use the microphone as well" in capsys.readouterr().out
    assert cli.cmd_widget(cfg, ["allow", APP + ":8443", AGENT]) == 0
    assert "microphone" not in capsys.readouterr().out
    assert [(a.label, a.mic) for a in widget.read(cfg)[0]] == [("voice", True), ("kb", False)]
    assert cli.cmd_widget(cfg, ["ls"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert [ln.endswith("  mic=on") for ln in lines] == [True, False]
    assert cli.cmd_widget(cfg, ["ls", "--json"]) == 0
    assert [a["mic"] for a in json.loads(capsys.readouterr().out)["apps"]] == [True, False]
    with open(os.path.join(cfg.cct_dir, "isolation-audit.jsonl"), encoding="utf-8") as fh:
        assert [r["to"].get("mic", False) for r in map(json.loads, fh)] == [True, False]
    assert _refused(cfg, "allow", APP, AGENT, "--mic")[0] == EXIT_FAILED  # rm, then allow again
    assert _refused(cfg, "allow", "https://x.example", AGENT, "--mic", "--mic")[0] == EXIT_USAGE


@pytest.mark.parametrize(
    ("mic", "usable"), [("true", 0), (1, 0), (None, 0), (True, 1), (False, 1), ("absent", 1)]
)
def test_the_mic_mark_is_a_real_bool(cfg, mic, usable):
    cli.cmd_widget(cfg, ["allow", APP, AGENT])
    with open(widget.path(cfg), encoding="utf-8") as fh:
        data = json.load(fh)
    if mic == "absent":
        del data["apps"][0]["mic"]
    else:
        data["apps"][0]["mic"] = mic
    with open(widget.path(cfg), "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    assert len(widget.read(cfg)[0]) == usable


@pytest.fixture
def embed(monkeypatch):
    """The dash's side (dash/srv/embed.py), for the rules that are also mutation arms."""
    monkeypatch.syspath_prepend(os.path.join(os.path.dirname(os.path.dirname(__file__)), "dash"))
    return importlib.import_module("srv.embed")


def test_only_one_https_origin_may_frame_the_dashboard(embed):
    assert embed.frame_ancestors("https://kb.example") == "'self' https://kb.example"
    for value in ("on", "", "off", "*", "http://kb.example", "https://a.example https://b.example"):
        assert embed.frame_ancestors(value) == "'self'"


def test_only_a_marked_entry_opens_the_microphone(embed, monkeypatch):
    row = {"cct_uuid": "c1", "mapping_uuid": "u1"}
    plain = widget.App(APP, "kb", AGENT, "kb", ("c1", "u1"), 1)
    for app, policy in ((plain, "microphone=()"), (plain._replace(mic=True), "microphone=(self)")):
        headers, _ = embed.answer(app, row, True, "127.0.0.1:1")
        assert policy in headers["Permissions-Policy"]
    said = []
    monkeypatch.setattr(embed, "stranger", lambda h, a: "")
    monkeypatch.setattr(embed, "by_token", lambda h: plain)
    monkeypatch.setattr(embed, "row_of", lambda a, app: row)
    monkeypatch.setattr(embed, "_transcribe", lambda h, a, app: said.append("heard"))
    monkeypatch.setattr(embed, "_no", lambda h, code, *a: said.append(code))
    h = SimpleNamespace(path="/embed/api/transcribe", headers={}, _guard=lambda *a, **k: (1, ""))
    dash = SimpleNamespace(browser_like=lambda headers: True)
    embed.post(h, dash)
    monkeypatch.setattr(embed, "by_token", lambda h: plain._replace(mic=True))
    embed.post(h, dash)
    assert said == [404, "heard"]


def test_a_press_while_a_recording_is_ending_starts_nothing():
    """The browser test (test_embed_ui.py) holds the behaviour; this holds its three lines."""
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(here, "dash", "embed", "embed.js"), encoding="utf-8") as fh:
        src = fh.read()
    click = re.search(r'mic\.addEventListener\("click".*?\n  \}\);', src, re.DOTALL)[0]
    assert "|| held || ending ||" in click
    stop = re.search(r"const stop = .*", src)[0]
    assert stop.index("ending = true") < stop.index("rec.stop()")
    assert re.search(r"rec\.onstop = \(\) => \{\n\s*ending = false;", src)
