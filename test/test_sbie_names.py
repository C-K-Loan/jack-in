"""The names of sbie: neutral defaults, a strict file, and every start refuses on a broken one."""

from __future__ import annotations

import json
import re
import types
from pathlib import Path

import pytest

from cct import legacy
from cct.errors import CctError
from plugins.sbie import boxproxy, sbieetc, sbieiso, sbiemain, sbienames, sbiepipe

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = (sbieetc.ETC / "Cell.ini.template").read_text()
SID = "S-1-5-21-1-2-3-1001"
FULL = {
    "data_root": "C:\\ProgramData\\Other-1",
    "pipe": "other-pipe",
    "firewall_task": "Other-Fw",
    "boxd_task": "Other-Boxd",
    "closed_root_files": ["notes*", "a b.txt"],
    "closed_program_data": ["Vendor"],
    "closed_drive_names": {"c": ["Cshare"]},
    "never_boxes": ["desk_1"],
    "codes": {"user_busy": "x_busy", "user_held": "x_held", "box_not_windows": "y_not_windows"},
}


@pytest.fixture
def given(monkeypatch):
    """Set what the names file holds (None = no file); every cache starts and ends empty."""

    def clear():
        for cached in (
            sbienames.load,
            sbieiso.closed_files,
            sbieiso._drive_parts,
            sbieiso.required,
        ):
            cached.cache_clear()

    def put(raw):
        if raw is not None and not isinstance(raw, bytes):
            raw = json.dumps(raw).encode()
        monkeypatch.setattr(sbienames, "_read", lambda: raw)
        clear()

    yield put
    monkeypatch.undo()
    clear()


def _render():
    return sbieiso.render(TEMPLATE, count=1, sid=SID)


def test_without_a_file_the_names_are_neutral(given):
    given(None)
    n = sbienames.load()
    assert n == sbienames.Names() and not sbienames.present()
    assert n.boxd_dir == "C:\\ProgramData\\cct-box\\boxd" and n.closed_root_files == (
        "DumpStack.log",
    )
    assert [sbienames.code(c) for c in sbienames.CODES] == list(sbienames.CODES)
    assert sbiepipe.pipe_name() == "\\\\.\\pipe\\cct-boxd"
    text = _render()
    assert sbieiso.check_ini_text(text) == [] and sbieiso.unfilled(text) == []
    # an empty `closed_program_data` leaves no empty line (the empty drive names always left one)
    assert text.count("\n\n") == 1
    for line in (
        "ClosedFilePath=C:\\ProgramData\\cct-box\\\n",
        "ClosedFilePath=C:\\DumpStack.log\n",
        "ClosedIpcPath=\\Device\\NamedPipe\\cct-boxd*\n",
    ):
        assert line in text
        assert len(sbieiso.check_ini_text(text.replace(line, ""))) == 1  # the start check wants it


def test_with_a_file_all_its_names_count_in_the_ini_and_in_the_check(given):
    given(FULL)
    assert sbienames.present() and sbienames.load().never_boxes == ("desk_1",)
    text = _render()
    assert sbieiso.check_ini_text(text) == []
    for line in (
        "ClosedFilePath=C:\\ProgramData\\Other-1\\\n",
        "ClosedFilePath=C:\\notes*\n",
        "ClosedFilePath=C:\\ProgramData\\Vendor\n",
        "ClosedFilePath=D:\\Cshare\n",
        "ClosedIpcPath=\\Device\\NamedPipe\\other-pipe*\n",
    ):
        assert len(sbieiso.check_ini_text(text.replace(line, ""))) == 1, line
    assert sbieiso.uncovered_root_files(["NOTES.md", "a b.txt", "DumpStack.log", "x"]) == 2
    assert sbiemain.sbienames.code("user_held") == "x_held"


BAD = {
    "data_root": [
        5, "D:\\ProgramData\\x", "C:\\ProgramData\\",
        "C:\\ProgramData\\a\\b", "C:\\ProgramData\\a b",
        "C:\\ProgramData\\..", "C:\\ProgramData\\a\n",
    ],
    "pipe": ["", "a b", "a\\b", "a*", "a\n", None],
    "firewall_task": ["a'b"],
    "boxd_task": ["a&b"],
    "closed_root_files": [
        "x", [5], [""], ["a,b"], ["a\\b"], ["a:b"], ["a/b"], ["a|b"], ["!a"], ["a<b"], ["a>b"],
        ['a"b'],
        ["a=b"], ["a%b"], ["a@b"], ["a?b"], ["a\nb"], ["a\x7f"], [" a"], ["*"], ["ab*"], ["a*bc"],
        ["abc**"],
    ],
    "closed_program_data": [["abcd*"], ["a,b"], "x"],
    "closed_drive_names": [
        [], {"c": "Cx"}, {"c": ["Dx"]}, {"C": ["Cx"]}, {"cc": ["ccx"]}, {"c": ["Cxyz*"]},
        {"c": [""]},
    ],
    "never_boxes": [["Desk"], ["a b"], "x"],
    "codes": [
        [], {}, {**FULL["codes"], "more": "z_busy"},
        *({**FULL["codes"], "user_busy": v}
          for v in ("busy", "wsb_busy", "x_held", "x-y_busy", 5)),
        {**FULL["codes"], "box_not_windows": "not windows"},
    ],
}  # fmt: skip


@pytest.mark.parametrize(("key", "value"), [(k, v) for k, vs in BAD.items() for v in vs])
def test_a_value_of_the_wrong_shape_is_refused_and_not_repeated(key, value):
    with pytest.raises(sbienames.NamesError) as err:
        sbienames.parse(json.dumps({**FULL, key: value}).encode())
    assert str(err.value) == f"live-names.json: {key} is refused"


@pytest.mark.parametrize(
    "raw",
    [b"", b"{", b"[" * 200_000, b"\xff", b"[]", b"{}", json.dumps({**FULL, "x": 1}).encode()]
    + [json.dumps({k: v for k, v in FULL.items() if k != gone}).encode() for gone in FULL],
)
def test_a_broken_file_is_an_error_and_nothing_starts(given, tmp_path, capsys, raw):
    given(raw)
    with pytest.raises(sbienames.NamesError):
        sbienames.load()
    started = []
    rc = sbiemain.main(
        ["--allow-sid", "S-1-5-21-9", "--data", str(tmp_path)],
        make_api=lambda: started.append(1),
        make_ops=started.append,
    )
    assert rc == 7 and "boxd: live-names.json" in capsys.readouterr().err
    with pytest.raises(CctError, match=r"live-names\.json"):
        boxproxy.serve(None)
    assert started == [] and list(tmp_path.iterdir()) == []


def test_the_file_is_read_beside_the_module_and_unreadable_is_an_error(monkeypatch, tmp_path):
    monkeypatch.setattr(sbienames, "__file__", str(tmp_path / "sbienames.py"))
    assert sbienames._read() is None
    (tmp_path / sbienames.FILE).write_bytes(b"x")
    assert sbienames._read() == b"x"
    (tmp_path / sbienames.FILE).unlink()
    (tmp_path / sbienames.FILE).mkdir()
    with pytest.raises(sbienames.NamesError, match="cannot be read"):
        sbienames._read()


@pytest.mark.parametrize(
    ("ours", "file", "refused"),
    [(True, FULL, False), (True, None, True), (False, None, False), (False, FULL, False)],
)
def test_the_proxy_needs_the_file_where_cct_has_its_own(given, monkeypatch, ours, file, refused):
    given(file)
    monkeypatch.setattr(legacy, "expected", lambda: ours)
    if refused:
        with pytest.raises(CctError, match=r"live-names\.json is missing"):
            boxproxy.serve(None)
    else:
        assert boxproxy._check_names() is None


def test_a_broken_or_demanded_file_of_old_names_stops_the_proxy_too(given, monkeypatch):
    given(FULL)

    def broken():
        raise legacy.LegacyError("old names unreadable")

    monkeypatch.setattr(legacy, "expected", broken)
    with pytest.raises(CctError, match="old names unreadable"):
        boxproxy.serve(None)


def test_boxd_refuses_a_data_folder_the_ini_does_not_close(given, tmp_path):
    """The old folder, an ini rendered without the names, no names file: both would agree."""
    given(None)
    ini = tmp_path / "Sandboxie.ini"
    ini.write_text(_render())
    n = sbienames.load()
    for same in (n.boxd_dir, n.boxd_dir.upper(), "C:/ProgramData/cct-box/x/../boxd/"):
        assert not any("--data" in p for p in sbiemain.ini_problems(str(ini), same)), same
    for other in ("C:\\ProgramData\\Other-1\\boxd", n.data_root, n.boxd_dir + "\\x", "boxd", ""):
        got = sbiemain.ini_problems(str(ini), other)
        assert got[0] == "--data is not C:\\ProgramData\\cct-box\\boxd", other
    assert sbiemain._refuse_open_ini(
        sbiemain.ini_problems(str(ini), "C:\\ProgramData\\Other-1\\boxd"), str(tmp_path)
    )


def test_the_start_record_counts_open_root_files_without_naming_them(given, tmp_path, monkeypatch):
    given(FULL)
    for name in ("notes.txt", "secret-plan.txt", "b.txt"):
        (tmp_path / name).write_text("")
    (tmp_path / "folder").mkdir()
    assert sbiemain._open_root_files((), str(tmp_path)) == 2
    assert sbiemain._open_root_files((), str(tmp_path / "none")) == "unknown"
    monkeypatch.setattr(sbiemain, "_open_root_files", lambda _closed: 2)
    rec = sbiemain._start_record(sbiemain._load_cfg(str(tmp_path)), False)
    assert rec["root_files_open"] == 2 and "secret" not in json.dumps(rec)


def test_readers_take_any_first_word_but_only_a_text():
    for err in ("user_busy", "x_busy", "someone_busy"):
        assert sbienames.is_busy(err)
    for err in (
        "busy",
        "wsb_busy",
        "user_busy ",
        "user_held",
        "a-b_busy",
        "",
        None,
        5,
        ["x_busy"],
    ):
        assert not sbienames.is_busy(err)
    js = (ROOT / "etc" / "org-agent" / "cct-box.js").read_text()
    shape = re.search(r"STOP_ERRORS = /\^(.*)\\b/;", js)[1]
    assert shape.replace("(busy", "(?:busy") == sbienames.STOP_SHAPE.pattern  # one rule, two places
    stop = [e for e in boxproxy.ERRORS if sbienames.STOP_SHAPE.fullmatch(e)]
    assert sorted(stop) == sorted(sbienames.CODES)


def test_the_proxy_sends_its_own_code_for_any_busy_answer(given):
    given(FULL)
    said = []
    me = types.SimpleNamespace(deny=lambda *a: said.append(a[:2]))
    for err, reason in (("user_busy", "pad"), ("old_busy", "pad"), ("x_busy", "NOT ok")):
        out = json.dumps({"ok": False, "error": err, "reason": reason})
        boxproxy.Proxy.answer(me, {"verb": "status"}, out)
    assert said == [(403, "x_busy:pad"), (403, "x_busy:pad"), (403, "x_busy:unknown")]


def test_the_etc_files_render_to_bytes_with_nothing_left(given, tmp_path):
    given(FULL)
    said = []
    out = tmp_path / "out"
    assert sbieetc.main(["render", "--out", str(out)], said.append) == 0
    names = {f.name for f in sbieetc.ETC.iterdir()} - {sbieetc.OWN_RENDER}
    assert {f.name for f in out.iterdir()} == names == set(said[0].split("\n"))
    for f in out.iterdir():
        raw, src = f.read_bytes(), (sbieetc.ETC / f.name).read_bytes()
        assert raw.count(b"\n") == src.count(b"\n") and raw.count(b"\r") == src.count(b"\r")
        assert not re.search(rb"@[A-Z_]+@", raw), f.name
    assert b"'other-pipe'" in (out / "rpc.ps1").read_bytes()
    assert b'-File "C:\\ProgramData\\Other-1\\boxd\\rpc.ps1"' in (out / "rpc.cmd").read_bytes()
    boxd = (out / "Boxd.task.xml").read_text()
    assert "-TaskName Other-Boxd" in boxd and "&lt;USER_SID&gt;" in boxd  # the admin's own part
    assert "/tn\n  Other-Fw" in (out / "CellFirewall.task.xml").read_text()
    # a second time: the folder is not empty, and nothing in it changes
    assert sbieetc.main(["render", "--out", str(out)], said.append) == 2
    assert "not empty" in said[-1]


def test_a_render_that_cannot_finish_writes_nothing(given, tmp_path):
    given(FULL)
    said, etc = [], tmp_path / "etc"
    etc.mkdir()
    (etc / "a.txt").write_text("fine")
    (etc / "b.txt").write_text("@NOBODY@")
    assert sbieetc.main(["render", "--out", str(tmp_path / "o")], said.append, etc) == 2
    assert said == ["render: not filled in: @NOBODY@"] and not (tmp_path / "o").exists()
    assert sbieetc.main(["paint"], said.append) == 2
    given(b"{")
    assert sbieetc.main(["render", "--out", str(tmp_path / "o")], said.append) == 2
    assert "live-names.json is not JSON" in said[-1] and not (tmp_path / "o").exists()


def test_the_header_may_name_placeholders_the_boxes_may_not():
    assert sbieiso.unfilled("; @DATA@\n[Cell_01]\nA=@X_Y@\nB=@USERSID@_Classes\n") == [
        "@USERSID@",
        "@X_Y@",
    ]
    assert sbieiso.unfilled(sbieiso.render(TEMPLATE, count=1, sid=SID, header=True)) == []
