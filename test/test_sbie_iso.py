r"""R2d: the Cell box is closed to READS (template + startup check). Fakes only."""

from __future__ import annotations

import json
from pathlib import Path

from test_sbie_w1 import Api, FakeOps

from plugins.sbie import sbieiso, sbiemain, sbienames

TEMPLATE = (
    Path(__file__).resolve().parent.parent / "plugins" / "sbie" / "etc" / "Cell.ini.template"
).read_text()
SID = "S-1-5-21-1-2-3-1001"
GOOD = sbieiso.render(TEMPLATE, count=1, sid=SID)
# top-level names of a data drive D:, the shapes a live box host showed (2026-12-17)
D_NAMES = [  # made up: what matters is the spread of first characters
    "$RECYCLE.BIN", "Backups", "Archive", "Apps", "apps_2", "notes", "LogDir", "zz.tmp",
    "old_files", "Folder-062", "Sandbox", "Software", "System Volume Information", "Things",
    "TO_SORT",
]  # fmt: skip


def _rules(text=GOOD, keys=sbieiso.FILE_KEYS):
    items = sbieiso.parse_sections(text)["Cell_01"]
    return [v for k, v in items if k in {x.lower() for x in keys}]


def _closed(path, text=GOOD):
    return any(sbieiso._glob(r, path) for r in _rules(text))


def test_template_satisfies_its_own_check():
    assert sbieiso.check_ini_text(GOOD) == []
    assert sbieiso.check_ini_text("") == []  # no cell box at all: nothing to run


def test_every_known_d_top_level_name_and_its_children_are_closed_cellstage_is_not():
    for name in D_NAMES:
        assert _closed(f"D:\\{name}"), name
        assert _closed(f"D:\\{name}\\sub\\file.txt"), name
    assert _closed("D:\\THINGS\\x")  # case-blind
    assert not _closed("D:\\CellStage\\item\\setup.exe")
    assert not _closed("D:\\CellApps\\slug\\app.exe")
    assert not _closed("D:\\")  # the root itself stays listable: names leak, contents do not


def test_other_drives_profiles_and_secrets_are_closed_system_paths_are_not():
    for p in (
        "E:\\x", "Z:\\x", "C:\\Users\\alice\\Documents\\save.dat",
        "C:\\Users\\alice\\.ssh\\id_ed25519",
        "C:\\Users\\other\\AppData\\Roaming\\discord\\Local Storage\\x",
        sbienames.load().boxd_dir + "\\x",
        "C:\\ProgramData\\Tailscale\\tailscaled.state", "C:\\Program Files\\Sunshine\\config\\x",
        "C:\\Windows\\Sandboxie.ini", "C:\\Sandbox\\Other\\x", "C:\\Windows.old\\Users",
    ):  # fmt: skip
        assert _closed(p), p
    for p in sbieiso.NEEDED_READABLE:
        assert not _closed(p), p
    assert "WriteFilePath" in GOOD and "ClosedFilePath=C:\\Users\\\n" not in GOOD


def test_a_glob_rule_is_compiled_once_however_many_paths_it_meets():
    sbieiso._glob_rx.cache_clear()
    assert [sbieiso._glob(r"D:\Apps", p) for p in (r"d:\apps\x", r"d:\other", r"d:\apps")] == [
        True,
        False,
        True,
    ]
    assert sbieiso._glob_rx.cache_info().misses == 1


def test_glob_semantics():
    g = sbieiso._glob
    assert g("C:\\Foo", "c:\\foobar\\x")  # implicit trailing star
    assert not g("|C:\\Foo", "C:\\Foobar") and g("|C:\\Foo", "C:\\foo")  # `|` suppresses it
    assert g("C:\\a*\\z", "C:\\ab\\c\\z") and not g(
        "C:\\a*\\z", "C:\\ab\\zz"
    )  # star given: no implicit
    assert g("C:\\?x", "C:\\ax") and not g("C:\\?x\\", "C:\\bxy")


def test_missing_line_is_named_and_selector_rules_do_not_count():
    bad = GOOD.replace("ClosedFilePath=E:\\\n", "")
    assert sbieiso.check_ini_text(bad) == ["Cell_01: missing ClosedFilePath=E:\\"]
    sel = GOOD.replace("ClosedFilePath=E:\\\n", "ClosedFilePath=!notepad.exe,E:\\\n")
    assert sbieiso.check_ini_text(sel) == ["Cell_01: missing ClosedFilePath=E:\\"]
    no_hkcu = GOOD.replace("WriteKeyPath=HKEY_CURRENT_USER\\Software\n", "")
    assert sbieiso.check_ini_text(no_hkcu) == [
        "Cell_01: missing ClosedKeyPath=HKEY_CURRENT_USER\\Software"
    ]
    # Closed on the whole profile is accepted as the stricter form (it only costs box-side writes)
    strict = GOOD.replace("WriteKeyPath=HKEY_CURRENT_USER", "ClosedKeyPath=HKEY_CURRENT_USER")
    assert sbieiso.check_ini_text(strict) == []


def test_open_template_specificity_and_open_clipboard_are_refused():
    for line, frag in (
        ("OpenFilePath=D:\\Things", "opens a path"),
        ("OpenKeyPath=HKEY_CURRENT_USER\\Software", "opens a path"),
        ("OpenClipboard=y", "opens a path"),
        ("Template=OpenBluetooth", "templates add rules"),
        ("UseRuleSpecificity=y", "re-open"),
        ("NoSecurityIsolation=y", "re-open"),
    ):
        probs = sbieiso.check_ini_text(GOOD + line + "\n")
        assert len(probs) >= 1 and frag in probs[-1], (line, probs)
    assert sbieiso.check_ini_text(GOOD.replace("OpenClipboard=n\n", "")) == [
        "Cell_01: missing OpenClipboard=n"
    ]
    assert sbieiso.check_ini_text(GOOD + "UseRuleSpecificity=n\n") == []


def test_needed_paths_closed_by_mistake_is_refused_and_other_boxes_are_ignored():
    probs = sbieiso.check_ini_text(GOOD + "ClosedFilePath=D:\\CellStage\n")
    assert probs == [
        "Cell_01: needed path D:\\CellStage\\item\\setup.exe is closed by D:\\CellStage"
    ]
    assert (
        sbieiso.check_ini_text(GOOD + "ClosedFilePath=!a.exe,C:\\Windows\n") == []
    )  # selector: not judged
    human = "[Other]\nOpenFilePath=D:\\Things\n# note\n; note\n[Cell_x]\nOpenFilePath=a\n"
    assert sbieiso.check_ini_text(human + GOOD) == []  # only Cell_nn sections are checked
    body2 = GOOD.partition("[Cell_01]")[2].replace("ClosedFilePath=F:\\\n", "")
    two = GOOD + "[Cell_02]" + body2.replace("Cell_01", "Cell_02")
    assert sbieiso.check_ini_text(two) == ["Cell_02: missing ClosedFilePath=F:\\"]
    assert sbieiso.parse_sections("k=v\n[a]\njunk\nB = c d\n") == {"a": [("b", "c d")]}


def test_ini_file_decoding_and_unreadable_fail_closed(tmp_path):
    for raw in (GOOD.encode("utf-16"), GOOD.encode("utf-8-sig"), GOOD.encode("cp1252")):
        assert sbieiso.check_ini_file("x", lambda _p, r=raw: r) == []
    assert sbieiso.decode_ini(b"\xe9") == "\xe9"  # not UTF-8: ANSI

    def gone(_p):
        raise FileNotFoundError

    assert sbieiso.check_ini_file("x", gone) == ["ini unreadable: FileNotFoundError"]
    f = tmp_path / "Sandboxie.ini"
    f.write_bytes(
        GOOD.replace("OpenClipboard=n", "OpenClipboard=y").encode("utf-16")
    )  # the real reader
    assert sbieiso.check_ini_file(str(f)) == [
        "Cell_01: missing OpenClipboard=n",
        "Cell_01: openclipboard=y opens a path",
    ]
    assert sbieiso.check_ini_file(str(tmp_path / "none"))[0].startswith("ini unreadable")


def test_boxd_refuses_to_start_on_an_open_cell_and_starts_on_a_closed_one(tmp_path, capsys):
    (tmp_path / "locks").mkdir()
    seen = []

    def check(path, _data):
        seen.append(path)
        return ["Cell_01: missing ClosedFilePath=E:\\", "Cell_01: OpenFilePath=a opens a path"]

    rc = sbiemain.main(
        ["--allow-sid", "S-1-5-21-9", "--data", str(tmp_path), "--sbie-ini", "X.ini"],
        make_api=Api,
        make_ops=lambda s: 1 / 0,  # never reached: no pipe, no box action
        check_ini=check,
    )
    assert rc == 5 and seen == ["X.ini"]
    assert "box_config_open: Cell_01: missing" in capsys.readouterr().err
    rec = json.loads((tmp_path / "audit.log").read_text())
    assert (
        rec["error"] == "box_config_open" and rec["ok"] is False and "OpenFilePath" in rec["reason"]
    )
    ops = FakeOps([(5, b'{"verb": "status"}')])
    rc = sbiemain.main(
        ["--allow-sid", "S-1-5-21-9", "--data", str(tmp_path)],
        make_api=Api,
        make_ops=lambda s: ops,
        stop=lambda: ops.accepts > 1,
        check_ini=lambda p, _d: [] if p == sbiemain.SBIE_INI else ["wrong default"],
    )
    assert rc == 0


def test_iso3_root_files_programdata_and_remote_access_keys():
    """Round 3 (live test): what a boxed cmd could still read."""
    for p in (
        "C:\\dumpstack.LOG", "C:\\ProgramData\\NordVPN\\x",
        "C:\\ProgramData\\Claude\\Logs\\x.log",
        "C:\\ProgramData\\Mozilla\\x",
        "C:\\ProgramData\\Oracle\\Java\\x", "C:\\ProgramData\\1pw\\x",
    ):  # fmt: skip
        assert _closed(p), p
    for p in (  # the system folders, ProgramData\Microsoft and Package Cache stay readable
        "C:\\Windows\\System32\\x.ps1", "C:\\Program Files\\x",
        "C:\\ProgramData\\Microsoft\\Windows\\x",
        "C:\\ProgramData\\Package Cache\\{g}\\setup.exe", "C:\\CellTools\\7zip\\7z.exe",
    ):  # fmt: skip
        assert not _closed(p), p
    keys = _rules(keys=("WriteKeyPath", "ClosedKeyPath"))
    for want in (*sbieiso.ISO3_CLOSED_KEYS, *sbieiso.ISO3_WRITE_KEYS):
        assert want in keys
    assert "OpenClipboard=n" in GOOD
    for line in (
        "WriteKeyPath=HKEY_CURRENT_USER\\Environment\n",
        "ClosedKeyPath=HKEY_LOCAL_MACHINE\\SOFTWARE\\OpenSSH\n",
    ):
        bad = sbieiso.check_ini_text(GOOD.replace(line, ""))
        val = line.split("=", 1)[1].strip()
        assert bad == [f"Cell_01: missing {'ClosedKeyPath'}={val}"]


def test_iso3_root_files_listed_and_classes_hive_needs_a_real_sid():
    for name in ("DumpStack.log", "DumpStack.log.tmp"):
        assert _closed(f"C:\\{name}"), name
    assert not _closed("C:\\Windows\\x.ps1")
    assert f"WriteKeyPath=\\REGISTRY\\USER\\{SID}_Classes" in GOOD
    assert "WriteKeyPath=HKEY_CURRENT_USER\\Software\\Classes" in GOOD
    unfilled = sbieiso.check_ini_text(sbieiso.render(TEMPLATE, count=1))  # no sid: placeholder left
    assert unfilled == ["Cell_01: missing WriteKeyPath=\\REGISTRY\\USER\\<user SID>_Classes"]
    other = GOOD.replace(f"{SID}_Classes", "S-1-5-18_Classes")  # not a user SID: still refused
    assert len(sbieiso.check_ini_text(other)) == 1


def test_programdata_letters_are_write_not_closed_and_named_secrets_stay_closed():
    """2026-12-18 round: a box writes ProgramData\\<vendor>; named Closed dirs stay closed."""
    closed, write = _rules(keys=("ClosedFilePath",)), _rules(keys=("WriteFilePath",))
    for want in sbieiso.ISO3_WRITE_FILES:
        assert want in write and want not in closed
    assert r"C:\ProgramData\g*" in write and r"C:\ProgramData\m*" not in write
    assert r"C:\ProgramData\p*" not in write
    for named in (
        "Mozilla", "NordVPN", "Claude", "Microsoft\\Crypto", "Microsoft\\Vault",
        "Microsoft\\Wlansvc", "Microsoft\\Credentials", "Tailscale", "ssh", "Sunshine", "Playnite",
        "Sandboxie-Plus", sbienames.load().data_root.rsplit("\\", 1)[1] + "\\",
    ):  # fmt: skip
        assert f"C:\\ProgramData\\{named}" in closed, named
        assert any(sbieiso._glob(r, f"C:\\ProgramData\\{named}\\x") for r in closed), named
    # a Write rule does not match the Microsoft / Package Cache paths installers read
    assert not any(sbieiso._glob(r, p) for r in write for p in sbieiso.NEEDED_READABLE)


def test_a_closed_letter_wildcard_or_a_missing_write_one_is_refused():
    line = "WriteFilePath=C:\\ProgramData\\g*\n"
    assert line in GOOD
    assert sbieiso.check_ini_text(GOOD.replace(line, "")) == [
        "Cell_01: missing WriteFilePath=C:\\ProgramData\\g*"
    ]
    closed = GOOD.replace(line, "ClosedFilePath=C:\\ProgramData\\g*\n")
    assert sbieiso.check_ini_text(closed) == [
        "Cell_01: missing WriteFilePath=C:\\ProgramData\\g*",
        "Cell_01: ClosedFilePath=C:\\ProgramData\\g* must be WriteFilePath "
        "(the box needs its own ProgramData copy)",
    ]
    both = GOOD + "ClosedFilePath=C:\\ProgramData\\g*\n"
    assert len(sbieiso.check_ini_text(both)) == 1
    gone = GOOD.replace("ClosedFilePath=C:\\ProgramData\\Microsoft\\Wlansvc\n", "")
    assert sbieiso.check_ini_text(gone) == [
        "Cell_01: missing ClosedFilePath=C:\\ProgramData\\Microsoft\\Wlansvc"
    ]
