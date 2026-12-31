"""Round 2, W2/W2b live fixes from the RC12 live test (BOXD_RC12_LIVE_TEST_2026-12-17.md).

Every case uses the strings and errors that log captured. Fakes only; nothing runs PowerShell,
7-Zip or Windows."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from test_sbie_fix2 import Helper, spool_fw
from test_sbie_w2 import FC, FW, IID, ITEM, Appr, Checker, Run, mk, tree
from test_sbie_w2b import LISTING, SETUP, UNEXPECTED_END, Unp
from test_sbie_w2b import mk as mk_w2b
from test_sbie_w2b import run as run_w2b

from plugins.sbie import sbiearch, sbiecfg, sbieflow, sbieitems, sbienames, sbieroots, sbieschema

SBIE = Path(__file__).resolve().parent.parent / "plugins" / "sbie" / "etc"
DOCS = Path(__file__).resolve().parent.parent / "docs"
UNC = "\\\\192.0.2.84\\items\\_quarantine\\2026-12-17-boxdtest-eicar\\eicar-test.zip"


# ---- (1) firstcontact.ps1: no nested argv on Windows PowerShell 5.1 (log W2-S) -----------------


def nests_json(line: str) -> bool:
    """True for `@(... ConvertFrom-Json ...)`: 5.1 wraps the one array object in a second array."""
    return "ConvertFrom-Json" in line and "@(" in line.split("ConvertFrom-Json", maxsplit=1)[0]


def test_the_nesting_form_is_recognised():
    assert nests_json(
        "$argv = @(Get-Content C:\\Guest\\argv.json -Raw | ConvertFrom-Json)"
    )  # the RC12 line
    assert nests_json(
        "$a = @((Get-Content x -Raw | ConvertFrom-Json))"
    )  # also banned: copy with foreach
    assert not nests_json("$argvRaw = Get-Content C:\\Guest\\argv.json -Raw | ConvertFrom-Json")
    assert not nests_json("$argv = @()")


@pytest.mark.parametrize("script", sorted(p.name for p in SBIE.glob("*.ps1")))
def test_no_powershell_script_wraps_convertfrom_json_in_an_array(script):
    for n, line in enumerate((SBIE / script).read_text().splitlines(), 1):
        assert not nests_json(line), f"{script}:{n}: {line}"


def test_firstcontact_copies_the_parsed_argv_item_by_item():
    code = (SBIE / "firstcontact.ps1").read_text()
    assert "$argvRaw = Get-Content C:\\Guest\\argv.json -Raw | ConvertFrom-Json" in code
    assert "foreach ($item in $argvRaw) { $argv += [string]$item }" in code
    assert code.index("$argv = @()") < code.index("$sp = @{ FilePath = $argv[0]")


# ---- (2) the pinned 7-Zip lives outside the closed data folder (log W2b-X) -----------------------


def test_the_default_console_dir_is_outside_the_closed_data_dir():
    assert sbiecfg.DEFAULT_SEVENZIP_DIR == "C:\\CellTools\\7zip"
    closed = (SBIE / "Cell.ini.template").read_text()
    assert "ClosedFilePath=@DATA@\\" in closed  # the template still closes it...
    assert not sbiecfg.DEFAULT_SEVENZIP_DIR.lower().startswith(
        sbienames.load().data_root.lower()
    )  # ...so the console is not in it
    assert sbiecfg.BoxdConfig().sevenzip_dir == sbiecfg.DEFAULT_SEVENZIP_DIR


def test_the_archive_doc_names_the_new_dir_and_the_admin_step():
    doc = (DOCS / "SBIE-ARCHIVES.md").read_text()
    assert (
        "ReadFilePath=C:\\CellTools\\7zip" in doc
        and '"sevenzip_dir": "C:\\\\CellTools\\\\7zip"' in doc
    )
    assert "listing_failed" in doc and "Where the console lives" in doc


# ---- (3) the listing fails closed (log W2b-Y) --------------------------------------------------


class NoDirRun:
    """Like cmd.exe: `> <log>` works only when the log's dir exists (else exit 1, no file)."""

    def __init__(self, root, text="Type = 7z\nSize = 3", code=0):
        self.root, self.text, self.code, self.dirs_before = root, text, code, []

    def box_root(self, box):
        return str(self.root)

    def run(self, box, argv, timeout, *, wait, capture=None, tmp=None):
        import os

        host = sbiearch.box_host_path(str(self.root), capture)
        self.dirs_before.append(os.path.isdir(os.path.dirname(host)))
        if not self.dirs_before[-1]:
            return sbieflow.RunResult(1, False, [])
        with open(host, "w") as fh:
            fh.write(self.text)
        return sbieflow.RunResult(self.code, False, [])


def test_the_log_dir_is_created_before_7zip_runs(tmp_path):
    r = NoDirRun(tmp_path)
    u = sbiearch.BoxUnpacker(r, "C:\\CellTools\\7zip\\7z.exe", "D:\\CellApps\\g\\_log", 99)
    assert u.list("Cell_01", "D:\\a.7z", "l1") == (0, "Type = 7z\nSize = 3")
    assert (
        u.extract("Cell_01", "D:\\a.7z", "D:\\o", "x1") == 0
    )  # a second run: the dir already exists
    assert r.dirs_before == [True, True]


def test_an_uncreatable_log_dir_is_an_empty_failed_listing_which_the_flow_refuses(tmp_path):
    (tmp_path / "drive" / "D" / "CellApps").mkdir(parents=True)
    (tmp_path / "drive" / "D" / "CellApps" / "g").write_text("a FILE where the dir should go")
    r = NoDirRun(tmp_path)
    u = sbiearch.BoxUnpacker(r, "7z", "D:\\CellApps\\g\\_log", 99)
    assert u.list("Cell_01", "D:\\a.7z", "l1") == (1, "")  # exit 1, no log: the RC12 measurement
    assert sbiearch.parse_listing(1, "") == ("listing_failed", 0)


@pytest.mark.parametrize(
    "listing",
    [
        (1, ""),  # cmd could not open the redirect: exit 1, no log (the RC12 measurement)
        (1, "Access is denied.\n"),  # the boxed console that the closed dir hid
        (None, ""),  # timeout
        (0, ""),
        (2, "ERROR: Cannot open file as archive"),
        (0, "7-Zip 26.06 (x64)\n\nScanning the drive for archives:\n"),  # no `Type = ` line
    ],
)
def test_a_failed_empty_or_unparsable_listing_refuses_and_runs_nothing(tmp_path, listing):
    unp = Unp(tmp_path / "br", listing=listing)
    inst, p, _ = mk_w2b(tmp_path, {"g.7z.001": b"x", "g.7z.002": b"y"}, unpacker=unp)
    assert run_w2b(inst) == {"ok": False, "error": "listing_failed"}
    assert [c[0] for c in unp.calls] == ["l"]  # never extracted
    assert (
        p["first_contact"].xcalls == [] and p["runner"].calls == []
    )  # Windows Sandbox never opened


@pytest.mark.parametrize(
    ("listing", "error"),
    [
        ((255, "Enter password (will not be echoed):"), "archive_password"),  # pw7z, exit 255
        ((0, LISTING + "Encrypted = +\n"), "archive_password"),  # pwzip
        (
            (
                2,
                UNEXPECTED_END,
            ),
            "archive_incomplete",
        ),
    ],
)
def test_the_password_and_volume_checks_still_win_over_a_bad_exit(tmp_path, listing, error):
    inst, _, _ = mk_w2b(tmp_path, {"g.zip": b"x"}, unpacker=Unp(tmp_path / "br", listing=listing))
    assert run_w2b(inst) == {"ok": False, "error": error}


def test_listing_failed_is_a_known_error():
    assert "listing_failed" in sbieschema.ERRORS and "archive_bad" in sbieschema.ERRORS


# ---- (4) the task XML declares UTF-16 (log 0.8) ------------------------------------------------


def test_the_task_xml_declares_utf16_and_parses_as_utf16():
    text = (SBIE / "CellFirewall.task.xml").read_text(encoding="utf-8")
    assert (
        text.startswith('<?xml version="1.0" encoding="UTF-16"?>')
        and "UTF-8" not in text.split("?>")[0]
    )
    assert (
        text.isascii()
    )  # on disk it stays plain ASCII: Get-Content -Encoding UTF8 reads it either way
    root = ET.fromstring(text.encode("utf-16"))  # noqa: S314 - our own file, as the task service gets it
    assert root.tag.endswith("}Task")
    assert (
        "UTF-16LE" in text and "0x8004131a" in text
    )  # the comment says why and what schtasks needs


# ---- (5) the AV detail is fixed and holds no host path (log W2-V) ------------------------------


def av_open(monkeypatch, name):
    real_open = open

    def op(path, *a, **k):
        if str(path).endswith(name):
            raise OSError(22, "Invalid argument", UNC)  # Python's text for ERROR_VIRUS_INFECTED
        return real_open(path, *a, **k)

    monkeypatch.setattr(sbieitems, "open", op, raising=False)


def test_eicar_detail_is_a_fixed_sentence_with_the_relative_name_only(tmp_path, monkeypatch):
    inst, p = mk(tmp_path, {"setup.exe": SETUP, "sub/eicar-test.zip": b"X5O!P%@AP"})
    av_open(monkeypatch, "eicar-test.zip")
    got = inst.install(ITEM, "Cell_01", "auto")
    assert got == {
        "ok": False,
        "error": "stage_av_blocked",
        "detail": "blocked by antivirus while staging sub/eicar-test.zip",
    }
    assert p["first_contact"].calls == [] and p["runner"].calls == []
    assert not (tmp_path / "stage" / IID).exists()  # nothing half-staged is left


def test_a_blocked_read_while_hashing_a_reused_stage_names_the_file(tmp_path, monkeypatch):
    inst, _ = mk(tmp_path, checker=Checker("REVIEW"))
    assert inst.install(ITEM, "Cell_01", "auto")["error"] == "needs_review_ok"

    # one file only: the walk order is the filesystem's, so "the first file hashed" is not fixed
    av_open(monkeypatch, "readme.txt")
    got = inst.install(ITEM, "Cell_01", "auto")
    assert got["detail"] == "blocked by antivirus while staging readme.txt"
    assert "192.168" not in str(got) and "quarantine" not in str(got)


def test_any_other_oserror_while_staging_gets_the_fixed_text_without_a_name(tmp_path, monkeypatch):
    inst, _ = mk(tmp_path, checker=Checker("REVIEW"))
    inst.install(ITEM, "Cell_01", "auto")
    monkeypatch.setattr(sbieitems, "manifest_of", lambda _r: (_ for _ in ()).throw(OSError(UNC)))
    got = inst.install(ITEM, "Cell_01", "auto")
    assert got["detail"] == "blocked by antivirus while staging"


# ---- (5b) no host path in any reply detail (sweep) ---------------------------------------------

SRC = "\\\\192.0.2.84\\items\\_quarantine"


def win_installer(**kw):
    parts = {
        "checker": Checker(),
        "approvals": Appr(),
        "first_contact": FC(),
        "firewall": FW(),
        "runner": Run("D:\\Sandbox\\Cell_01"),
        "config": sbiecfg.BoxdConfig(roots=sbieroots.DEFAULT_ROOTS),  # the reference D: layout
    }
    parts.update(kw)
    return sbieflow.Installer(
        source=SRC, stage_root="D:\\CellStage", out_root="D:\\CellStage\\_wsb", **parts
    )


@pytest.mark.parametrize(
    "text",
    [
        UNC,
        SRC + "\\x",
        "D:\\CellStage\\ab12\\setup.exe is bad",
        "D:\\\\CellStage\\\\ab12\\\\setup.exe",  # JSON-escaped
        "D:/CellStage/ab12/setup.exe",
        "see D:\\Sandbox\\Cell_01\\drive\\D\\CellApps\\g\\a.exe now",
        "'D:\\CellStage\\_wsb\\f40e7fc56adfe170\\out\\report.json'",
    ],
)
def test_no_host_path_survives_in_any_detail(text):
    inst = win_installer()
    got = inst._scrub(
        {"ok": False, "error": "check_failed", "detail": "x " + text + " y"}, "Cell_01"
    )
    assert got["error"] == "check_failed" and "<path>" in got["detail"]
    for bad in ("192.168", "CellStage", "Sandbox", "_quarantine", "quarantine", "report.json"):
        assert bad not in got["detail"], got


def test_scrub_leaves_guest_paths_and_detail_less_replies_alone():
    inst = win_installer()
    guest = {
        "ok": False,
        "error": "start_failed",
        "detail": "Cannot convert 'C:\\In\\7z2606-x64.exe /S'",
    }
    assert inst._scrub(guest, "Cell_01") == guest
    plain = {"ok": False, "error": "busy"}
    assert inst._scrub(plain, "Cell_01") is plain
    assert inst._scrub({"detail": 5}, "Cell_01") == {"detail": 5}


def test_a_checker_verdict_that_names_the_stage_dir_is_scrubbed_in_the_reply(tmp_path):
    inst, _ = mk(tmp_path, checker=Checker(f"exit 3: report in {tmp_path}/stage/x/r.txt"))
    got = inst.install(ITEM, "Cell_01", "auto")
    assert (
        got["error"] == "check_failed"
        and str(tmp_path) not in got["detail"]
        and "<path>" in got["detail"]
    )


# ---- (6) firewall_failed carries the reason (log W2-W) -----------------------------------------


def bad_fw(msg):
    class Bad:
        def block(self, box, exe_path):
            raise OSError(msg)

    return Bad()


def test_install_and_launch_show_the_firewall_reason_bounded_and_clean(tmp_path):
    msg = "task start: ERROR: The task is disabled.\n" + "x" * 300
    inst, _ = mk(tmp_path, firewall=bad_fw(msg))
    got = inst.install(ITEM, "Cell_01", "auto")
    assert got["error"] == "firewall_failed"
    assert got["detail"] == ("task start: ERROR: The task is disabled.?" + "x" * 300)[:120]
    root = tmp_path / "br"
    tree(root, {"drive/D/CellApps/g/bin/app.exe": b"x"})
    inst2, _ = mk(tmp_path / "l", firewall=bad_fw(f"helper: refused {root}/x"), runner=Run(root))
    got2 = inst2.launch("Cell_01", "g/bin/app.exe")
    assert got2 == {"ok": False, "error": "firewall_failed", "detail": "helper: refused <path>"}


@pytest.mark.parametrize(
    ("mode", "detail"),
    [
        ("trigger_fails", "task start: ERROR: Access is denied."),
        ("no", "helper: refusing path outside cell roots?"),  # the helper's own reason
    ],
)
def test_the_spool_firewall_passes_task_start_and_helper_reasons(tmp_path, mode, detail):
    fw, _, _ = spool_fw(tmp_path, mode)
    with pytest.raises(OSError) as exc:
        fw.block("Cell_01", "D:\\CellApps\\g\\a.exe")
    assert str(exc.value) == detail


def test_a_disabled_task_message_from_schtasks_reaches_the_reply(tmp_path):
    class Disabled(Helper):
        def trigger(self):
            raise OSError(
                "ERROR: The task is disabled."
            )  # what `ps_run_cmd(merge_stderr=True)` returns

    spool = tmp_path / "spool"
    (spool / "req").mkdir(parents=True)
    (spool / "res").mkdir()
    fw = sbieflow.SpoolFirewall(str(spool), Disabled(spool).trigger, roots=sbieroots.DEFAULT_ROOTS)
    inst = win_installer(firewall=fw)
    root = tmp_path / "br"
    tree(root, {"drive/D/CellApps/g/bin/app.exe": b"x"})
    inst.runner = Run(root)
    got = inst.launch("Cell_01", "g/bin/app.exe")
    assert got == {
        "ok": False,
        "error": "firewall_failed",
        "detail": "task start: ERROR: The task is disabled.",
    }
