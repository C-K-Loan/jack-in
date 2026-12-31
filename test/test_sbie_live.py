r"""P0 (live 2026-12-17): no ';' line in a rendered box section (SBIE1405), boxd checks what
Sandboxie LOADED (SbieApi_QueryConf), Classes hive closed, service keys. Fakes only."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from test_sbie_w1 import Api, FakeOps
from test_sbie_w2 import ITEM, mk

from plugins.sbie import sbieiso, sbielive, sbiemain, sbieroots, sbiewin

TEMPLATE = (
    Path(__file__).resolve().parent.parent / "plugins" / "sbie" / "etc" / "Cell.ini.template"
).read_text()
SID = "S-1-5-21-1-2-3-1001"
GOOD = sbieiso.render(TEMPLATE, count=3, sid=SID)
ROOTS = sbieroots.DEFAULT_ROOTS


def test_render_has_no_semicolon_line_after_the_first_section_and_only_ini_syntax():
    assert GOOD.startswith("[Cell_01]")  # no header block: spliced into the live ini it would sit
    lines = [ln for ln in GOOD.splitlines() if ln.strip()]  # inside the section before it
    assert not [ln for ln in lines if ln.lstrip().startswith(";")]
    withhead = sbieiso.render(TEMPLATE, count=1, sid=SID, header=True)
    assert withhead.startswith("; RENDER") and "\n[Cell_01]\n" in withhead
    assert not [ln for ln in lines if ln.lstrip().startswith(";")]
    for ln in lines:  # what Sandboxie parses: key=value or [section]
        assert ln[0] == "[" and ln.endswith("]") or "=" in ln, ln
    assert sbieiso.syntax_problems(GOOD) == []
    assert sbieiso.check_ini_text(GOOD) == []
    for ph in ("@NN@", "@USERSID@", "@STAGE@", "@APPS@", "@BOXROOT@", "@SERVICE_KEYS@", "@DRIVE_"):
        assert ph not in "\n".join(lines)  # every placeholder was filled


def test_syntax_problems_flag_a_comment_or_junk_inside_a_cell_only():
    cell = "[Cell_01]\nEnabled=y\n"
    assert sbieiso.syntax_problems(cell + "; hello\n") == [
        "line 3: syntax: '; hello' is not key=value or [section]"
    ]
    assert len(sbieiso.syntax_problems(cell + "; a=b\n")) == 1  # a comment holding `=` counts too
    assert len(sbieiso.syntax_problems(cell + "junk\n")) == 1
    assert sbieiso.syntax_problems("; top\n[Other]\n; fine here\n" + cell + "\n") == []
    assert sbieiso.check_ini_text(GOOD.replace("Enabled=y", "; x\nEnabled=y", 1))[0].startswith(
        "line "
    )


def test_service_keys_and_classes_hive_are_closed_and_hkcu_classes_stays_write():
    for svc in ("Tailscale", "VNCServer", "sshd", "ssh-agent", "SunshineService"):
        for cs in ("CurrentControlSet", "ControlSet001"):
            key = rf"HKEY_LOCAL_MACHINE\SYSTEM\{cs}\Services\{svc}"
            assert f"ClosedKeyPath={key}" in GOOD
            assert sbieiso.check_ini_text(GOOD.replace(f"ClosedKeyPath={key}\n", "", 1)) == [
                f"Cell_01: missing ClosedKeyPath={key}"
            ]
    cls = f"\\REGISTRY\\USER\\{SID}_Classes"
    assert f"WriteKeyPath={cls}" in GOOD  # Write: host keys hidden, box-local writes allowed
    assert f"HKEY_USERS\\{SID}_Classes" not in GOOD  # that form had no effect live
    assert "WriteKeyPath=HKEY_CURRENT_USER\\Software\\Classes" in GOOD
    gone = GOOD.replace(f"WriteKeyPath={cls}\n", "", 1)
    assert sbieiso.check_ini_text(gone) == [
        "Cell_01: missing WriteKeyPath=\\REGISTRY\\USER\\<user SID>_Classes"
    ]
    for form in (
        cls,
        f"HKEY_USERS\\{SID}_Classes",
    ):  # a Closed rule would block HKCU\Software\Classes
        closed = GOOD.replace(
            f"WriteKeyPath={cls}\n", f"WriteKeyPath={cls}\nClosedKeyPath={form}\n", 1
        )
        assert sbieiso.check_ini_text(closed) == [
            f"Cell_01: ClosedKeyPath={form} closes the box-local HKCU\\Software\\Classes too"
        ]


# ---- what the driver LOADED ---------------------------------------------------------------------


def conf_of(box_rules):
    def conf(box, setting, idx):
        vals = box_rules.get((box, setting), [])
        return vals[idx] if idx < len(vals) else None

    return conf


def loaded(box="Cell_01", root=None):
    return conf_of(
        {
            (box, "FileRootPath"): [root or ROOTS.box(box)],
            (box, "ClosedKeyPath"): ["HKEY_X\\a", sbielive.PROBE_KEY.lower()],
            (box, "WriteKeyPath"): [f"\\REGISTRY\\USER\\{SID}_classes"],
        }
    )


def test_loaded_config_that_matches_has_no_problem_case_insensitively():
    assert sbielive.live_problems(loaded(), "Cell_01", ROOTS) == []
    assert sbielive.live_problems(loaded(root=ROOTS.box("Cell_01").upper()), "Cell_01", ROOTS) == []


def test_old_layout_still_loaded_is_refused_with_the_detail():
    old = loaded(root="C:\\Sandbox\\Cell_01")
    assert sbielive.live_problems(old, "Cell_01", ROOTS) == [
        f"Cell_01: loaded FileRootPath=C:\\Sandbox\\Cell_01 want {ROOTS.box('Cell_01')}"
    ]
    nothing = sbielive.live_problems(conf_of({}), "Cell_01", ROOTS)
    assert nothing == [
        f"Cell_01: loaded FileRootPath=none want {ROOTS.box('Cell_01')}",
        f"Cell_01: loaded config lacks ClosedKeyPath={sbielive.PROBE_KEY}",
        "Cell_01: loaded config lacks WriteKeyPath=\\REGISTRY\\USER\\<user SID>_Classes",
    ]


def test_loaded_values_stop_at_the_first_missing_index_and_at_the_cap(monkeypatch):
    assert sbielive.loaded_values(conf_of({("b", "k"): ["x", "y"]}), "b", "k") == ["x", "y"]
    monkeypatch.setattr(sbielive, "MAX_VALUES", 3)
    assert sbielive.loaded_values(lambda *_a: "v", "b", "k") == ["v", "v", "v"]


def test_sbie1405_in_the_event_log_is_a_problem():
    msgs = ["boot", " SBIE1405 Configuration file error in line 124: syntax error "]
    assert sbielive.log_problems(msgs) == [
        "event log: SBIE1405 Configuration file error in line 124: syntax error"
    ]
    assert sbielive.log_problems(["fine"]) == []
    bad = sbielive.not_loaded(loaded(), ["Cell_01"], lambda: msgs, ROOTS)
    assert len(bad) == 1 and bad[0].startswith("event log: SBIE1405")
    both = sbielive.not_loaded(conf_of({}), ["Cell_01", "Cell_02", "Cell_03"], lambda: msgs, ROOTS)
    assert len(both) == 6  # capped


def test_event_messages_query_no_events_is_ok_and_unreadable_is_unavailable():
    seen = []

    def run(cmd):
        seen.append(cmd)
        return 0, "SBIE1405 a\nSBIE1405 b\n"

    assert sbielive.event_messages(run, "2026-12-17T10:00:00") == ["SBIE1405 a", "SBIE1405 b"]
    assert "StartTime=[datetime]'2026-12-17T10:00:00'" in seen[0][-1]
    assert seen[0][:3] == ["powershell", "-NoProfile", "-Command"]
    none = lambda _c: (1, "No events were found that match the specified selection criteria.")  # noqa: E731
    assert sbielive.event_messages(none, "t") == []
    with pytest.raises(sbielive.LogUnavailable, match="exit 1"):
        sbielive.event_messages(
            lambda _c: (1, "Attempted to perform an unauthorized operation."), "t"
        )


def test_unreadable_event_log_does_not_refuse_and_is_noted():
    notes = []

    def denied():
        raise sbielive.LogUnavailable("exit 1")

    assert sbielive.not_loaded(loaded(), ["Cell_01"], denied, ROOTS, note=notes.append) == []
    assert notes == ["sbie1405_check_unavailable: exit 1"]
    # still refuses on a real config difference, with the log unavailable
    assert len(sbielive.not_loaded(conf_of({}), ["Cell_01"], denied, ROOTS)) == 3


def test_nt_paths_from_the_driver_compare_equal_to_the_ini_forms():
    dev = {"\\device\\harddiskvolume2": "C:", "\\device\\harddiskvolume5": "D:"}
    nt = "\\Device\\HarddiskVolume2\\Sandbox\\Cell_01"
    roots = sbieroots.from_mapping(
        {"stage_root": "C:\\CellStage", "apps_root": "C:\\CellApps", "box_root": "C:\\Sandbox"}
    )
    conf = conf_of(
        {
            ("Cell_01", "FileRootPath"): [nt],
            ("Cell_01", "WriteKeyPath"): [f"HKEY_USERS\\{SID}_Classes"],  # either name is read
            ("Cell_01", "ClosedKeyPath"): [
                "\\REGISTRY\\MACHINE\\SYSTEM\\controlset001\\Services\\TAILSCALE"
            ],
        }
    )
    assert sbielive.live_problems(conf, "Cell_01", roots, dev) == []
    assert sbielive.live_problems(conf, "Cell_01", roots) != []  # without the map: a difference
    assert sbielive.norm_path("\\Device\\HarddiskVolume2", dev) == "c:"  # the volume itself
    assert (
        sbielive.norm_path("\\Device\\HarddiskVolume22\\x", dev) == "\\device\\harddiskvolume22\\x"
    )
    for a, b in (
        ("HKLM\\SOFTWARE\\x", "\\REGISTRY\\MACHINE\\software\\X"),
        ("HKEY_LOCAL_MACHINE\\SOFTWARE\\x", "\\registry\\machine\\software\\x"),
        ("HKU\\S-1_Classes", "\\REGISTRY\\USER\\S-1_Classes"),
        ("HKEY_USERS\\S-1_Classes", "\\REGISTRY\\USER\\S-1_classes"),
    ):
        assert sbielive.norm_path(a) == sbielive.norm_path(b)


def test_since_is_the_ini_write_time_or_a_day_back():
    assert sbielive.since_iso("x", 0, lambda _p: 86400.0).startswith("1970-01-02")

    def gone(_p):
        raise OSError

    assert sbielive.since_iso("x", 3 * 86400.0, gone).startswith("1970-01-03")


def test_check_asks_every_cell_box_the_driver_knows():
    api = Api()
    api.pool = ["Cell_01", "Other"]
    api.conf = loaded()
    assert sbielive.check(api, "t", lambda _c: (0, ""), ROOTS) == []
    api.conf = conf_of({})
    assert len(sbielive.check(api, "t", lambda _c: (0, ""), ROOTS)) == 3


class ConfDll:
    def __init__(self, rc=0, value="D:\\Sandbox\\Cell_01"):
        self.rc, self.value, self.calls = rc, value, []

    def SbieApi_QueryConf(self, box, setting, idx, buf, nbytes):  # noqa: N802
        self.calls.append((box, setting, idx, nbytes))
        buf.value = self.value
        return self.rc


def win_api(dll):
    return sbiewin.WinSbieApi(
        dll, start="Start.exe", run=lambda *a, **k: None, sleep=lambda s: None
    )


def test_winsbieapi_conf_reads_the_loaded_value_and_none_past_the_end():
    dll = ConfDll()
    assert win_api(dll).conf("Cell_01", "FileRootPath", 0) == "D:\\Sandbox\\Cell_01"
    assert dll.calls == [("Cell_01", "FileRootPath", 0, 2048)]
    assert (
        win_api(ConfDll(rc=-1073741685)).conf("Cell_01", "ClosedKeyPath", 9) is None
    )  # 0xC000008B
    with pytest.raises(sbiewin.SbieError, match="SbieApi_QueryConf: 0xc0000022"):
        win_api(ConfDll(rc=0xC0000022)).conf("Cell_01", "FileRootPath", 0)


# ---- boxd refuses -------------------------------------------------------------------------------


def test_boxd_start_refuses_when_the_loaded_config_differs(tmp_path, capsys):
    (tmp_path / "locks").mkdir()
    seen = []

    def live(api, ini, data):
        seen.append((type(api).__name__, ini, data))
        return ["Cell_01: loaded FileRootPath=C:\\Sandbox\\Cell_01 want D:\\Sandbox\\Cell_01"]

    rc = sbiemain.main(
        ["--allow-sid", "S-1-5-21-9", "--data", str(tmp_path), "--sbie-ini", "X.ini"],
        make_api=Api,
        make_ops=lambda s: FakeOps([]),
        check_live=live,
    )
    assert rc == 6 and seen == [("Api", "X.ini", str(tmp_path))]
    assert "box_config_not_loaded: Cell_01: loaded FileRootPath" in capsys.readouterr().err
    rec = json.loads((tmp_path / "audit.log").read_text())
    assert rec["error"] == "box_config_not_loaded" and rec["ok"] is False
    ops = FakeOps([(5, b'{"verb": "status"}')])
    assert (
        sbiemain.main(
            ["--allow-sid", "S-1-5-21-9", "--data", str(tmp_path)],
            make_api=Api,
            make_ops=lambda s: ops,
            stop=lambda: ops.accepts > 1,
            check_live=lambda *_a: [],
        )
        == 0
    )


def test_install_refuses_box_config_not_loaded_and_runs_when_it_matches(tmp_path):
    asked = []

    def live(box):
        asked.append(box)
        return ["Cell_01: loaded config lacks ClosedKeyPath=x"]

    inst, _ = mk(tmp_path, live_check=live)
    got = inst.install(ITEM, "Cell_01", "auto")
    assert got == {
        "ok": False,
        "error": "box_config_not_loaded",
        "detail": "Cell_01: loaded config lacks ClosedKeyPath=x",
    }
    assert asked == ["Cell_01"]
    inst2, _ = mk(tmp_path / "b", live_check=lambda _b: [])
    assert inst2.install(ITEM, "Cell_01", "auto").get("error") != "box_config_not_loaded"


def test_render_cli_has_no_header_unless_asked(tmp_path):
    tpl = tmp_path / "t"
    tpl.write_text(TEMPLATE)
    out: list[str] = []
    assert sbieiso.main(["render", str(tpl), "--count", "1", "--sid", SID], out.append) == 0
    assert out[0].startswith("[Cell_01]")
    assert (
        sbieiso.main(["render", str(tpl), "--count", "1", "--sid", SID, "--header"], out.append)
        == 0
    )
    assert out[1].startswith("; RENDER")
