"""`cct calls summary` (plugins/calls/summary.py): what a master writes for its voice clone.

A throwaway HOME and CCT_DIR, a tmux socket with no server. Nothing here starts an engine.
"""

import io
import json
import os
import stat

import pytest

from cct import isolation, orgs, privacy
from cct import mapping as mapping_mod
from cct.config import Config
from cct.errors import EXIT_BLOCKED, EXIT_USAGE, CctError
from cct.jsonio import write_json_atomic
from plugins.calls import clonefile, summary, switch

MASTER = "web-master"


@pytest.fixture
def who(monkeypatch):
    """Who asks: `agent` is what the process tree proves, `human` what the human check says."""
    asks = {"agent": MASTER, "human": "an agent: not proven"}
    monkeypatch.setattr(privacy, "proven_caller", lambda _cfg: asks["agent"])
    monkeypatch.setattr(isolation, "not_human_typed", lambda _cfg, _proof=None: asks["human"])
    return asks


@pytest.fixture
def private(monkeypatch):
    """The private fleets; a test changes the set, then calls privacy.reset()."""
    fleets = set()
    monkeypatch.setattr(privacy, "_fleets", lambda _cfg: frozenset(fleets))
    return fleets


@pytest.fixture
def cfg(tmp_path, who, private):
    c = Config.from_env(
        {
            "HOME": str(tmp_path),
            "CCT_DIR": str(tmp_path / "cct"),
            "CCT_PROFILE": str(tmp_path / "profile"),
            "CCT_HOST": "here",
            "CCT_HUMAN": "alex",
            "CCT_TMUX_SOCKET": "cct-test-calls-summary-no-server",
        }
    )
    orgs.add_fleet(c, "Org", "web", create_org=True)
    orgs.add_fleet(c, "Org", "hush")
    _agent(c, MASTER)
    privacy.reset()
    yield c
    privacy.reset()


def _agent(cfg, name, fleet="web", ident="u-1", **more):
    rec = {"name": name, "fleet": fleet, "uuid": ident, "cwd": "", "project": "p", **more}
    write_json_atomic(mapping_mod.path(cfg, name), rec)


def _add(cfg, tmp_path, text, kind="full", *more):
    source = tmp_path / "text.md"
    source.write_bytes(text if isinstance(text, bytes) else text.encode())
    return switch.command(cfg, ["summary", "add", "--" + kind, "--file", str(source), *more])


def _shown(cfg, capsys, *argv):
    capsys.readouterr()
    assert switch.command(cfg, ["summary", "show", *argv]) == 0
    return capsys.readouterr().out


def _lines(cfg):
    with open(summary.path(cfg, MASTER), encoding="utf-8") as f:
        return [json.loads(line) for line in f]


def _refused(code, call):
    with pytest.raises(CctError) as e:
        call()
    assert e.value.exit_code == code
    return str(e.value)


def test_every_generation_stays_and_show_reads_the_newest(cfg, tmp_path, capsys):
    assert "none yet" in _shown(cfg, capsys)
    _add(cfg, tmp_path, "old state")
    _add(cfg, tmp_path, "old news", "update")
    _add(cfg, tmp_path, "new state")
    before = open(summary.path(cfg, MASTER), "rb").read()
    _add(cfg, tmp_path, "first news", "update")
    _add(cfg, tmp_path, "second news", "update")
    _add(cfg, tmp_path, "ask about tests", "starter")
    assert open(summary.path(cfg, MASTER), "rb").read().startswith(before)  # only ever appended
    assert [r["text"] for r in _lines(cfg)][:3] == ["old state", "old news", "new state"]
    now = _shown(cfg, capsys)
    assert "old state" not in now and "old news" not in now
    assert now.index("new state") < now.index("second news") < now.index("first news")
    assert now.index("first news") < now.index("ask about tests")
    every = _shown(cfg, capsys, "--all")
    assert every.index("old state") < every.index("old news") < every.index("new state")


def test_updates_and_starters_show_before_any_full_summary(cfg, tmp_path, capsys):
    _add(cfg, tmp_path, "early news", "update")
    _add(cfg, tmp_path, "a starter", "starter")
    now = _shown(cfg, capsys)
    assert "early news" in now and "a starter" in now


def test_the_row_and_the_files(cfg, tmp_path):
    _add(cfg, tmp_path, "line one\nline\u2028two\x1b[31m\tend")
    (row,) = _lines(cfg)
    assert (row["by"], row["kind"], row["fleet"], row["master"]) == (MASTER, "full", "web", "u-1")
    assert row["text"] == "line one\nline two [31m\tend"
    file = summary.path(cfg, MASTER)
    assert file.endswith(f"calls-clones/{MASTER}-voice/summary.jsonl")
    assert stat.S_IMODE(os.stat(file).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(os.path.dirname(file)).st_mode) == 0o700


def test_a_token_is_masked_before_it_is_kept(cfg, tmp_path):
    _add(cfg, tmp_path, "the key is ghp_" + "a1B2" * 8)
    assert "ghp_" not in _lines(cfg)[0]["text"]


def test_the_human_names_the_master(cfg, who, tmp_path, capsys):
    who.update(agent="", human="")
    _add(cfg, tmp_path, "from the desk", "starter", "--of", MASTER)
    assert _lines(cfg)[0]["by"] in ("human", "unverified")
    assert "from the desk" in _shown(cfg, capsys, "--of", MASTER)
    _refused(EXIT_USAGE, lambda: _add(cfg, tmp_path, "x", "full"))


def test_nobody_else_writes_or_reads(cfg, who, tmp_path):
    _add(cfg, tmp_path, "mine", "full", "--of", MASTER)  # naming oneself is fine
    _agent(cfg, "web-dev", ident="u-2")
    who["agent"] = "web-dev"
    _refused(EXIT_BLOCKED, lambda: _add(cfg, tmp_path, "theirs", "full", "--of", MASTER))
    _refused(EXIT_BLOCKED, lambda: switch.command(cfg, ["summary", "show", "--of", MASTER]))
    who["agent"] = ""  # a claimed name proves nothing, and the human check refuses
    _refused(EXIT_BLOCKED, lambda: _add(cfg, tmp_path, "claimed", "full", "--of", MASTER))
    assert [r["text"] for r in _lines(cfg)] == ["mine"]


def test_private_unknown_and_unfit_get_one_answer(cfg, who, private, tmp_path):
    who.update(agent="", human="")
    _agent(cfg, "hush-master", fleet="hush", ident="u-3")
    _agent(cfg, "no-session", ident="")
    _agent(cfg, "phone", ident="u-4", kind="call")
    private.add("hush")
    privacy.reset()
    answers = {
        _refused(EXIT_BLOCKED, lambda n=n: _add(cfg, tmp_path, "x", "full", "--of", n))
        for n in ("hush-master", "nobody", "no-session", "phone")
    }
    assert answers == {summary.NOBODY}
    assert not os.path.exists(os.path.join(cfg.cct_dir, "calls-clones"))


def test_a_row_of_a_private_time_is_never_served(cfg, private, tmp_path, capsys):
    _add(cfg, tmp_path, "written in web")
    _agent(cfg, MASTER, fleet="hush")
    private.add("web")  # the fleet it was written in turned private; the master moved on
    privacy.reset()
    assert "written in web" not in _shown(cfg, capsys, "--all")
    private.clear()
    privacy.reset()
    assert "written in web" in _shown(cfg, capsys, "--all")
    private.add("hush")  # private now: nothing at all, whatever the rows say
    privacy.reset()
    _refused(EXIT_BLOCKED, lambda: _shown(cfg, capsys))


def test_a_new_holder_of_the_name_gets_nothing(cfg, tmp_path, capsys):
    _add(cfg, tmp_path, "of the first")
    _agent(cfg, MASTER, ident="u-9")
    assert "of the first" not in _shown(cfg, capsys, "--all")


def test_broken_rows_are_skipped(cfg, tmp_path, capsys):
    _add(cfg, tmp_path, "good")
    good = _lines(cfg)[0]
    bad = [{**good, "kind": "x"}, {**good, "text": 1}, {**good, "ts": "1"}, [1]]
    with open(summary.path(cfg, MASTER), "a", encoding="utf-8") as f:
        f.write("not json\n" + "".join(json.dumps(r) + "\n" for r in bad))
    assert _shown(cfg, capsys, "--all").count("── ") == 1


def test_a_cut_off_write_is_said_and_does_not_swallow_the_next(cfg, tmp_path, capsys, monkeypatch):
    def cut(*args, **kwargs):
        f = io.open(*args, **kwargs)  # noqa: UP020 -- the real one, under the patched name
        whole = f.write
        f.write = lambda data: whole(data[:-5])
        return f

    _add(cfg, tmp_path, "before")
    with monkeypatch.context() as m:
        m.setattr(clonefile, "open", cut, raising=False)
        with pytest.raises(CctError, match="not kept"):
            _add(cfg, tmp_path, "cut off", "update")
    _add(cfg, tmp_path, "after", "update")
    shown = _shown(cfg, capsys, "--all")
    assert "before" in shown and "after" in shown and "cut off" not in shown


def test_a_row_written_past_the_verb_is_checked_and_cleaned(cfg, tmp_path, capsys):
    _add(cfg, tmp_path, "good")
    good = _lines(cfg)[0]
    no_fleet = {k: v for k, v in good.items() if k != "fleet"}
    bad = [{**no_fleet, "text": "nofleet"}, {**good, "text": "late", "ts": 10**30}]
    bad += [{**good, "ts": -1, "text": "early"}]
    raw = {**good, "text": "raw\x1b]0;x\x07", "by": "me\x1b[2J"}
    with open(summary.path(cfg, MASTER), "a", encoding="utf-8") as f:
        f.write("".join(json.dumps(r) + "\n" for r in [*bad, raw]))
    shown = _shown(cfg, capsys, "--all")
    assert not any(word in shown for word in ("nofleet", "late", "early", "\x1b", "\x07"))
    assert "raw ]0;x" in shown and "by me [2J" in shown


@pytest.mark.parametrize("swapped", [False, True])
def test_a_write_that_waited_for_a_removed_file_goes_into_a_new_one(
    cfg, tmp_path, monkeypatch, swapped
):
    _add(cfg, tmp_path, "first")
    file = summary.path(cfg, MASTER)
    real = clonefile.fcntl.flock
    done = []

    def removed_while_waiting(f, how):
        real(f, how)
        if not done:
            done.append(True)
            os.unlink(file)
            if swapped:
                open(file, "w").close()

    monkeypatch.setattr(clonefile.fcntl, "flock", removed_while_waiting)
    _add(cfg, tmp_path, "second")
    assert [r["text"] for r in _lines(cfg)] == ["second"]


def test_a_file_that_keeps_going_is_said(cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(
        clonefile.fcntl, "flock", lambda f, how: os.unlink(summary.path(cfg, MASTER))
    )
    assert "keeps being removed" in _refused(1, lambda: _add(cfg, tmp_path, "lost"))


def test_a_folder_gone_before_the_open_is_said(cfg, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(summary.privdirs, "makedirs", lambda *_: None)  # as if removed at once
    assert "not kept" in _refused(1, lambda: _add(cfg, tmp_path, "lost"))
    assert "kept for" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("data", "kind", "words"),
    [
        ("x" * 501, "starter", "at most 500"),
        (b"x" * 2001, "starter", "at most 500"),
        (b"\xff\xfe", "full", "cannot read"),
        (" \n ", "full", "empty"),
    ],
    ids=["too-many-characters", "too-many-bytes", "not-utf8", "blank"],
)
def test_a_text_that_is_not_kept(cfg, tmp_path, data, kind, words):
    assert words in _refused(EXIT_BLOCKED, lambda: _add(cfg, tmp_path, data, kind))
    assert not os.path.exists(summary.path(cfg, MASTER))


def test_the_cap_itself_fits_and_a_missing_file_is_said(cfg, tmp_path):
    _add(cfg, tmp_path, "é" * 500, "starter")
    gone = ["summary", "add", "--full", "--file", str(tmp_path / "gone")]
    assert "cannot read" in _refused(EXIT_BLOCKED, lambda: switch.command(cfg, gone))


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["drop"],
        ["show", "--of"],
        ["show", "extra"],
        ["add", "--full"],
        ["add", "--file", "f"],
        ["add", "--full", "--update", "--file", "f"],
        ["add", "--full", "--file", "f", "extra"],
    ],
)
def test_usage(cfg, argv):
    _refused(EXIT_USAGE, lambda: switch.command(cfg, ["summary", *argv]))
