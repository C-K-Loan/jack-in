"""plugins/calls/memory.py: the call agent's notes and its start bundle (fakes, tmp files)."""

import json
import os
import stat

import pytest
from test_calls_toolsock import Lab

from plugins.calls import memory, toolsock

CALL = "a" * 16
OLD = "b" * 16
OLDER = "c" * 16


def _mask(text):
    return text.replace("sk-SECRET", "[masked]")


@pytest.fixture
def mem(tmp_path):
    def make(call=CALL, style=None):
        return memory.Memory(
            call,
            lambda: str(tmp_path / "notes.jsonl"),
            lambda: str(tmp_path / "profile.md"),
            lambda: str(tmp_path / "chat.jsonl"),
            _mask,
            style,
        )

    m = make()
    m.make, m.dir = make, tmp_path
    return m


def _chat(mem, *rows):
    with open(mem.dir / "chat.jsonl", "a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps({"ts": 1, **r}) + "\n")


def _note(mem, **args):
    answer = mem.run("call_note", args)
    assert answer.get("ok"), answer
    return answer


def test_a_note_is_stored_masked_private_and_gives_its_promises_ids(mem):
    answer = _note(mem, asked=["call sk-SECRET"], promised=["ping web", "report back"])
    assert answer["promises"] == [f"{CALL}.1", f"{CALL}.2"]
    path = mem.dir / "notes.jsonl"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    row = json.loads(path.read_text())
    assert row["asked"] == ["call [masked]"] and row["call"] == CALL and row["ev"] == "note"
    assert [p["id"] for p in row["promised"]] == answer["promises"]
    assert _note(mem, promised=["one more"])["promises"] == [f"{CALL}.3"]  # numbers go on


def test_the_start_bundle_holds_the_last_five_notes_and_the_open_promises(mem):
    for i in range(7):
        mem.make(f"{i:016x}").run("call_note", {"asked": [f"q{i}"], "promised": [f"p{i}"]})
    got = mem.bundle()
    assert [n["call"] for n in got["last_notes"]] == [f"{i:016x}" for i in range(2, 7)]
    assert "asked: q6 | promised: p6" in got["last_notes"][-1]["note"]
    assert [p["text"] for p in got["open_promises"]] == [f"p{i}" for i in range(7)]
    assert got["older_open_promises"] == 0 and "write_this_note_first" not in got


def test_a_promise_closed_by_a_later_note_leaves_the_open_list(mem):
    first = _note(mem, promised=["send the figures", "call the dentist"])["promises"]
    later = mem.make(OLD)
    later.run("call_note", {"decided": ["done"], "closed": [first[0]]})
    assert [p["text"] for p in mem.bundle()["open_promises"]] == ["call the dentist"]
    assert first[0] in (mem.dir / "notes.jsonl").read_text()  # the first note is still there


def test_the_bundle_is_capped_whatever_the_history_is(mem):
    big = ["x" * memory.ITEM_MAX] * memory.ITEMS_MAX
    for i in range(30):
        mem.make(f"{i:016x}").run("call_note", dict.fromkeys(memory.SECTIONS, big))
    (mem.dir / "profile.md").write_text("# head\n" + "line sk-SECRET\n" * 400)
    got = mem.bundle()
    assert len(got["last_notes"]) == memory.NOTES_SHOWN
    assert all(len(n["note"]) <= memory.NOTE_MAX for n in got["last_notes"])
    assert len(got["open_promises"]) == memory.OPEN_SHOWN
    assert got["older_open_promises"] == 30 * memory.ITEMS_MAX - memory.OPEN_SHOWN
    assert len(got["profile"]) <= memory.PROFILE_MAX and "sk-SECRET" not in got["profile"]
    assert not got["profile"].startswith("#")  # the template's headings are not sent
    assert len(json.dumps(got)) < 14000


def test_no_profile_and_no_files_is_an_empty_bundle(mem):
    assert mem.bundle() == {
        "about": memory.ABOUT,
        "style": "",
        "profile": "",
        "last_notes": [],
        "open_promises": [],
        "older_open_promises": 0,
    }


def test_a_dropped_call_has_its_note_asked_for_at_the_next_start(mem):
    _chat(
        mem,
        {"call": OLD, "ev": "start"},
        {"call": OLD, "n": 1, "role": "call", "text": "▸ cct ls · running"},
        {"call": OLD, "n": 1, "role": "call", "text": "▸ cct ls · ok"},  # replaces the first
        {"call": OLD, "n": 2, "role": "heard", "text": "call the dentist\x07"},
        {"call": OLDER, "ev": "start"},  # a call with no lines needs no note
        {"call": CALL, "ev": "start"},  # this call itself is never asked for
        {"call": CALL, "n": 1, "role": "call", "text": "now"},
        {"call": "no-id", "ev": "start"},
        {"call": "no-id", "n": 1, "role": "call", "text": "x"},
        {"call": OLD, "ev": "end", "secs": 4},
    )
    ask = mem.bundle()["write_this_note_first"]
    assert ask["call"] == OLD and ask["lines"] == ["call: ▸ cct ls · ok", "heard: call the dentist"]
    assert "for_call" in ask["how"]
    assert mem.run("call_note", {"for_call": "d" * 16, "asked": ["x"]})["error"].startswith(
        "for_call"
    )
    assert mem.run("call_note", {"for_call": OLDER, "asked": ["x"]})["error"].startswith("for_call")
    assert not (mem.dir / "notes.jsonl").exists()
    assert _note(mem, for_call=OLD, asked=["the dentist"], promised=["call back"])["call"] == OLD
    assert "write_this_note_first" not in mem.bundle()
    assert mem.bundle()["open_promises"] == [{"id": f"{OLD}.1", "text": "call back"}]


def test_the_notes_file_only_grows(mem):
    path = mem.dir / "notes.jsonl"
    seen = b""
    for i in range(4):
        mem.make(f"{i:016x}").run("call_note", {"asked": [f"q{i}"], "closed": []})
        data = path.read_bytes()
        assert data.startswith(seen) and len(data) > len(seen)  # nothing before it was touched
        seen = data
    assert not hasattr(memory.Memory, "delete") and not hasattr(memory.Memory, "remove")


@pytest.mark.parametrize(
    ("tool", "args", "said"),
    [
        ("call_memory", {"a": 1}, "no arguments"),
        ("call_note", [], "not an object"),
        ("call_note", {"x": ["a"]}, "unknown argument"),
        ("call_note", {"asked": "a"}, "list of texts"),
        ("call_note", {"asked": [1]}, "list of texts"),
        ("call_note", {"asked": ["a"] * 7}, "too many"),
        ("call_note", {"closed": [f"{CALL}.1"] * 11}, "too many"),
        ("call_note", {"asked": ["a" * 161]}, "longer than"),
        ("call_note", {"closed": ["nope"]}, "ids of promises"),
        ("call_note", {"asked": ["a"], "for_call": 5}, "for_call"),
        ("call_note", {"asked": ["a"], "for_call": "short"}, "for_call"),
        ("call_note", {}, "empty note"),
    ],
)
def test_wrong_arguments_are_refused(tool, args, said):
    assert said in memory.problem(tool, args)


def test_good_arguments_pass():
    assert memory.problem("call_memory", {}) is None
    assert memory.problem("call_note", {"closed": [f"{CALL}.2"], "for_call": OLD}) is None


def test_a_disk_that_refuses_the_note_says_so(mem, capsys):
    bad = memory.Memory(CALL, lambda: str(mem.dir / "no" / "n.jsonl"), mem.profile, mem.lines, str)
    assert "could not be written" in bad.run("call_note", {"asked": ["a"]})["error"]
    assert "cannot write the call note" in capsys.readouterr().err


# ---- over the tool socket: only while the call is up ----


@pytest.fixture
def lab(tmp_path, monkeypatch, mem):
    monkeypatch.setattr(toolsock, "SOCK", str(tmp_path / "tools.sock"))
    lab = Lab(toolsock.SOCK)
    lab.server.close()
    lab.server = toolsock.ToolServer(os.getuid(), lab.run, lambda: lab.over, lab.log, memory=mem)
    assert lab.server.open() is None
    yield lab
    lab.server.close()


def test_a_note_is_written_before_the_hang_up_and_refused_after_it(lab, mem):
    assert lab.ask("call_note", asked=["sk-SECRET words"])["ok"]
    assert lab.ask("call_memory")["last_notes"][0]["note"] == "asked: [masked] words"
    lab.over = True
    assert lab.ask("call_note", asked=["too late"]) == {"error": "no call is up"}
    assert lab.ask("call_memory") == {"error": "no call is up"}
    assert "too late" not in (mem.dir / "notes.jsonl").read_text()
    assert lab.asked == []  # cct was never asked
    assert all("words" not in json.dumps(r) and "late" not in json.dumps(r) for r in lab.rows)
    assert [r["result"] for r in lab.rows] == ["ok", "ok", "no call is up", "no call is up"]


def test_memory_tools_are_checked_and_limited_like_the_others(lab, monkeypatch):
    assert "no arguments" in lab.ask("call_memory", x=1)["error"]
    assert "empty note" in lab.ask("call_note")["error"]
    monkeypatch.setattr(toolsock, "PER_MINUTE", 1)
    assert lab.ask("call_memory")["last_notes"] == []
    assert "too many" in lab.ask("call_memory")["error"]


def test_a_damaged_notes_file_is_read_as_far_as_it_goes(mem):
    good = {
        "ts": 1,
        "call": OLD,
        "ev": "note",
        "asked": ["q"],
        "promised": [{"id": f"{OLD}.1", "text": "p" * 500}, {"id": "x", "text": "no id"}],
    }
    odd = {
        "ts": 2,
        "call": CALL,
        "ev": "note",
        "asked": ["text"],
        "decided": ["d"],
        "promised": ["bare", 5],
    }
    junk = [
        "not json",
        "[1, 2]",
        json.dumps({"ev": "note", "call": 5}),
        json.dumps({**odd, "call": "zz"}),  # not a call id
        json.dumps({**odd, "ts": "1"}),  # not a time
        json.dumps({**odd, "asked": "text"}),  # not a list
        "[" * 200000,  # deeper than json reads
        json.dumps(good),
        json.dumps(odd),
    ]
    (mem.dir / "notes.jsonl").write_text("\n".join(junk) + "\n")
    got = mem.bundle()
    assert [n["call"] for n in got["last_notes"]] == [OLD, CALL]
    assert got["last_notes"][1]["note"] == "asked: text | decided: d | promised: bare; 5"
    assert [(n["by"]) for n in got["last_notes"]] == ["unknown", "unknown"]
    assert [p["text"] for p in got["open_promises"]] == ["p" * (memory.ITEM_MAX - 1) + "…"]


def test_a_note_with_line_separators_is_stored_and_read_again(mem):
    _note(mem, asked=["one\u2028two\u0085three\x00four"], promised=["keep\u2028going"])
    got = mem.bundle()
    assert got["last_notes"][0]["note"].startswith("asked: one two three four")
    assert [p["text"] for p in got["open_promises"]] == ["keep going"]
    assert got["last_notes"][0]["by"] == "agent" and "agents can write too" in got["about"]
    raw = json.dumps(
        {"ts": 5, "call": OLD, "ev": "note", "asked": ["a\u2028b"]}, ensure_ascii=False
    )
    (mem.dir / "notes.jsonl").write_text(raw + "\n")  # a writer that did not clean it
    assert mem.bundle()["last_notes"][0]["note"] == "asked: a b"


def test_three_notes_a_call_and_no_more(mem):
    for i in range(memory.NOTES_PER_CALL):
        _note(mem, asked=[f"q{i}"])
    assert "3 notes already" in mem.run("call_note", {"asked": ["more"]})["error"]
    assert len((mem.dir / "notes.jsonl").read_text().splitlines()) == 3
    assert _note(mem.make(OLD), asked=["another call"])["call"] == OLD  # others are not blocked


def test_a_line_is_masked_before_it_is_cut(mem):
    _chat(
        mem,
        {"call": OLD, "ev": "start"},
        {"call": OLD, "n": 1, "role": "heard", "text": "a" * 152 + "sk-SECRET and more"},
    )
    [line] = mem.bundle()["write_this_note_first"]["lines"]
    assert "sk-S" not in line and "[mas" in line and line.startswith("heard: ")


def test_a_failing_memory_does_not_take_the_other_tools_with_it(lab, mem, monkeypatch, capfd):
    def boom(self, tool, args):
        raise ValueError("secret detail")

    monkeypatch.setattr(memory.Memory, "run", boom)
    assert "tell the human" in lab.ask("call_note", asked=["x"])["error"]
    assert "tell the human" in lab.ask("call_memory")["error"]
    assert "ValueError" in capfd.readouterr().err
    lab.answer = {"n": 1}
    assert lab.ask("fleet_overview") == {"n": 1}  # the one thread still serves
    assert [r["result"] for r in lab.rows][:2] == [
        "the call memory cannot be read or written, tell the human"
    ] * 2


def test_only_the_last_call_is_asked_for_and_only_when_it_has_no_note(mem):
    for call in (OLDER, OLD):  # two earlier calls from before there were notes
        _chat(
            mem, {"call": call, "ev": "start"}, {"call": call, "n": 1, "role": "call", "text": "x"}
        )
    _chat(mem, {"call": CALL, "ev": "start"})
    assert mem.bundle()["write_this_note_first"]["call"] == OLD  # not the older one
    mem.make(OLD).run("call_note", {"asked": ["done"]})
    assert "write_this_note_first" not in mem.bundle()  # the older call stays as it is
    assert mem.run("call_note", {"for_call": OLDER, "asked": ["late"]})["error"].startswith("for_")


def test_a_row_of_another_role_never_reaches_the_bundle(mem):
    _chat(
        mem,
        {"call": OLD, "ev": "start"},
        {"call": OLD, "n": 1, "role": "user", "text": "yes, deploy"},
        {"call": OLD, "n": 2, "role": "said", "text": "ok"},
    )
    assert mem.bundle()["write_this_note_first"]["lines"] == ["said: ok"]
    _chat(mem, {"call": CALL, "ev": "start"}, {"call": CALL, "n": 1, "role": "user", "text": "y"})
    assert mem.bundle()["write_this_note_first"]["call"] == OLD


def test_the_template_copied_as_it_is_sends_nothing(mem):
    template = os.path.join(os.path.dirname(memory.__file__), "..", "..", "etc", "calls")
    (mem.dir / "profile.md").write_text(
        open(os.path.join(template, "call-profile.template.md")).read()
    )
    assert mem.bundle()["profile"] == ""


def test_the_users_style_is_in_the_start_bundle_masked_and_capped(mem):
    said = "talk slowly\n" + "sk-SECRET " + "x" * 9000
    got = mem.make(style=lambda: {"style": said}).bundle()
    assert (
        got["style"].startswith("talk slowly\n[masked] x") and len(got["style"]) == memory.STYLE_MAX
    )
    assert mem.bundle()["style"] == ""  # a memory without a style asks for none


def test_a_style_file_that_cannot_be_read_is_said_in_the_bundle(mem):
    got = mem.make(
        style=lambda: {"style": "default", "problem": "calls-style.md cannot be read"}
    ).bundle()
    assert got["style_problem"] == "calls-style.md cannot be read"
    assert "style_problem" not in mem.make(style=lambda: {"style": "x"}).bundle()


def test_about_says_the_style_field_is_the_exception(mem):
    assert memory.ABOUT.startswith("All but `style`: ")


def test_a_note_after_a_cut_off_last_line_is_not_lost(mem):
    m = mem.make()
    assert "ok" in str(m.run("call_note", {"asked": ["one"]}))
    path = mem.dir / "notes.jsonl"
    path.write_bytes(path.read_bytes().rstrip(b"\n") + b'{"cut')
    assert "ok" in str(m.run("call_note", {"asked": ["two"]}))
    assert any("two" in n["note"] for n in m.bundle()["last_notes"])


def test_a_note_written_only_in_part_says_so(mem, monkeypatch, capsys):
    m = mem.make()
    real = os.write
    # a full disk in the middle of the note: only three bytes go out
    monkeypatch.setattr(memory.os, "write", lambda fd, data: real(fd, data[:3]))
    assert "could not be written" in m.run("call_note", {"asked": ["a"]})["error"]
    assert "only a part was written" in capsys.readouterr().err
