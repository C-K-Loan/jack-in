"""P0 sbie: an Inno setup that crashes after its logged successful install. Fakes only."""

from __future__ import annotations

import pytest
from test_sbie_w2 import FIX, IID, ITEM, Run, tree
from test_sbie_w2 import mk as mk_installer

from plugins.sbie import sbieflow, sbieinstall, sbieitems

LOG = f"drive/D/CellApps/{IID}/_log/{sbieitems.INNO_LOG}"
T = "2026-12-18 10:00:00.123   "  # Inno pads the stamp with three spaces
OK = T + "Installation process succeeded.\n"
RUN = "".join(
    T + ln + "\n"
    for ln in (
        "-- Run entry --",
        "Run as: Original user",
        "Type: Exec",
        r"Filename: C:\x\__redist\vcredist_x64.exe",
        "Parameters: /install /quiet",
    )
)
CRASH = 3221226525


class LogRun(Run):
    """A runner whose setup writes `log` (and the app) and ends with `code`."""

    def __init__(self, root, log, exe=True, **kw):
        files = [f"drive/D/CellApps/{IID}/App/app.exe"] if exe else []
        super().__init__(root, write=files or None, **kw)
        self.log = log

    def run(self, box, argv, timeout, *, wait, capture=None, tmp=None):
        if self.log is not None:
            tree(self.root, {LOG: self.log.encode()})
        return super().run(box, argv, timeout, wait=wait, capture=capture, tmp=tmp)


def install(tmp_path, log, exe=True, code=CRASH):
    run = LogRun(tmp_path / "br", log, exe, code=code)
    inst, _ = mk_installer(tmp_path, runner=run)
    return inst.install(ITEM, "Cell_01", "auto"), run


def test_log_flag_only_for_inno_and_it_is_the_last_argument():
    log = r"D:\CellApps\x\_log\inno-setup.log"
    assert sbieinstall.command("inno", "s.exe", "D:\\t", log)[-1] == f"/LOG={log}"
    assert sbieinstall.command("nsis", "s.exe", "D:\\t", log) == sbieinstall.command(
        "nsis", "s.exe", "D:\\t"
    )
    assert sbieinstall.command("inno", "s.exe", "D:\\t") == sbieinstall.command(
        "inno", "s.exe", "D:\\t", None
    )


def test_boxd_passes_the_log_flag_to_an_inno_setup(tmp_path):
    rep, run = install(tmp_path, OK + RUN, code=0)
    assert rep["verdict"] == "installed" and "warning" not in rep
    assert run.calls[0][1][-1] == rf"/LOG=D:\CellApps\{IID}\_log\{sbieitems.INNO_LOG}"


def test_success_then_a_run_crash_counts_as_installed_with_a_warning(tmp_path):
    rep, _ = install(tmp_path, OK + RUN)
    assert rep["ok"] is True and rep["verdict"] == "installed_postinstall_failed"
    assert "error" not in rep and rep["exit_code"] == CRASH
    assert str(CRASH) in rep["warning"] and "Parameters: /install /quiet" in rep["warning"]
    assert f"{IID}/App/app.exe" in rep["files"] and rep["truncated"] is False
    assert "installed_postinstall_failed" in sbieflow.OK_VERDICTS
    assert "after its logged successful install" in rep["warning"]


FINISH = (
    T
    + "Need to restart Windows? No\n"
    + T
    + "Exception: Access violation at address 00517820 in module setup_x.tmp. Write of 24C\n"
)


def test_a_crash_at_the_finish_page_counts_as_installed(tmp_path):
    rep, _ = install(tmp_path, OK + FINISH)
    assert rep["ok"] is True and rep["verdict"] == "installed_postinstall_failed"
    assert "error" not in rep and str(CRASH) in rep["warning"]
    assert "Access violation at address 00517820" in rep["warning"]


@pytest.mark.parametrize(
    "log",
    [
        T + "Starting the installation process.\n" + RUN,  # crashed before success
        T + "Starting the installation process.\n" + FINISH,  # crashed before success
        "Installation process succeeded.\n",  # not Inno's timestamped line
        T + "Note: Installation process succeeded.\n",  # the text inside another line
        "x " + OK,  # junk before the timestamp
        "",  # an empty log
    ],
)
def test_other_logs_stay_failed(tmp_path, log):
    rep, _ = install(tmp_path, log)
    assert rep["ok"] is False and rep["error"] == "install_failed"
    assert rep["verdict"] == "silent_failed" and "warning" not in rep
    assert "exit code" in rep["detail"]


def test_a_failed_inno_install_shows_the_log_tail(tmp_path):
    rep, _ = install(tmp_path, T + "Starting the installation process.\n" + "x" * 900 + "END")
    assert rep["detail"].endswith("END") and "inno log tail" in rep["detail"]
    assert len(rep["detail"]) < 600


def test_no_app_exe_stays_failed(tmp_path):
    rep, _ = install(tmp_path, OK + RUN, exe=False)
    assert rep["ok"] is False and rep["verdict"] == "silent_failed"


def test_only_an_uninstaller_stays_failed(tmp_path):
    run = LogRun(tmp_path / "br", OK + RUN, exe=False, code=CRASH)
    run.write = [f"drive/D/CellApps/{IID}/unins000.exe", f"drive/D/CellApps/{IID}/_log/a.exe"]
    inst, _ = mk_installer(tmp_path, runner=run)
    rep = inst.install(ITEM, "Cell_01", "auto")
    assert rep["ok"] is False


def test_no_log_stays_failed_as_today(tmp_path):
    rep, _ = install(tmp_path, None)
    assert rep["ok"] is False and rep["detail"] == (
        f"silent_failed: the installer ended with exit code {CRASH}"
    )


def test_an_unreadable_tree_stays_failed(tmp_path, monkeypatch):
    def boom(_root):
        raise OSError("gone")

    monkeypatch.setattr(sbieitems, "scan_installed", boom)
    rep, _ = install(tmp_path, OK + RUN)
    assert rep["ok"] is False and rep["verdict"] == "silent_failed"


def test_a_timeout_with_a_good_log_is_not_recovered(tmp_path):
    run = LogRun(tmp_path / "br", OK + RUN, code=None, timed_out=True)
    inst, _ = mk_installer(tmp_path, runner=run)
    rep = inst.install(ITEM, "Cell_01", "auto")
    assert rep["ok"] is False and rep["verdict"] == "timeout" and "warning" not in rep


def test_a_non_inno_setup_is_never_recovered(tmp_path):
    run = LogRun(tmp_path / "br", OK + RUN, code=CRASH)
    inst, _ = mk_installer(tmp_path, files={"setup.exe": FIX["nsis"]}, runner=run)
    rep = inst.install(ITEM, "Cell_01", "auto")
    assert rep["ok"] is False and "inno log" not in rep["detail"]
    assert "/LOG=" not in " ".join(run.calls[0][1])


def test_files_are_capped(tmp_path, monkeypatch):
    monkeypatch.setattr(sbieflow, "LIST_FILES_MAX", 1)
    rep, _ = install(tmp_path, OK + RUN)
    assert len(rep["files"]) == 1 and rep["truncated"] is True


def test_inno_postinstall_returns_the_last_log_line():
    assert sbieitems.inno_postinstall(OK + RUN).endswith("Parameters: /install /quiet")
    assert sbieitems.inno_postinstall(OK).endswith("Installation process succeeded.")
    assert sbieitems.inno_postinstall(OK.replace(T, "2026-12-18 10:00:00 ")) is not None
    assert sbieitems.inno_postinstall(RUN) is None


def test_app_exe_prefers_the_biggest_real_exe():
    files = {
        "unins000.exe": {"size": 99},
        "_tmp/a.exe": {"size": 98},
        "g/small.exe": {"size": 1},
        "g/Big.EXE": {"size": 50},
        "a.dll": {"size": 500},
    }
    assert sbieitems.app_exe(files) == "g/Big.EXE"
    assert sbieitems.app_exe({"a.dll": {"size": 1}}) is None


REAL = "2026-12-18 20:52:04.628   Installation process succeeded.\n"


def test_the_real_inno_log_line_with_three_spaces_matches():
    assert sbieitems.inno_postinstall(REAL) == REAL.strip()
    assert sbieitems.inno_postinstall(REAL.replace("   ", " ")) is not None  # one space too


def test_an_unpacked_layout_finds_the_root_exe():
    files = {
        "_x1/setup_basegame_1.exe": {"size": 320},
        "_x1/App/Data.exe": {"size": 900},  # inside the unpacked archive: not the program
        "BaseApp.exe": {"size": 10},
        "unins000.exe": {"size": 50},
        "tools/redist_helper.exe": {"size": 60},
        "__redist/vcredist_x64.exe": {"size": 70},
        "Mods/vcredist.exe": {"size": 80},
    }
    assert sbieitems.app_exe(files) == "BaseApp.exe"


def test_only_the_unpacked_setup_means_no_app_exe():
    files = {"_x1/setup_basegame_1.exe": {"size": 320}, "_x2/a/b.exe": {"size": 5}}
    assert sbieitems.app_exe(files) is None


def test_an_item_with_only_the_setup_in_x1_stays_failed(tmp_path):
    run = LogRun(tmp_path / "br", OK + FINISH, exe=False, code=CRASH)
    run.write = [f"drive/D/CellApps/{IID}/_x1/setup_app_1.exe"]
    inst, _ = mk_installer(tmp_path, runner=run)
    rep = inst.install(ITEM, "Cell_01", "auto")
    assert rep["ok"] is False and rep["error"] == "install_failed"


# --- the REAL file: UTF-8 BOM + CRLF (and UTF-16 with a BOM), read through `_inno_log` -----------
STAMP = "2026-12-18 20:57:20.000   "
REAL_LINES = [
    STAMP + "Starting the installation process.",
    STAMP + "Installation process succeeded.",
    STAMP + "Need to restart Windows? No",
    STAMP + "Exception: Access violation at address 00517820 in module setup_x.tmp.",
]
REAL_BYTES = b"\xef\xbb\xbf" + "\r\n".join(REAL_LINES).encode() + b"\r\n"


def read_log(tmp_path, raw):
    view = rf"D:\CellApps\{IID}\_log\{sbieitems.INNO_LOG}"
    path = tmp_path / "drive" / "D" / "CellApps" / IID / "_log" / sbieitems.INNO_LOG
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return sbieflow.Installer._inno_log(str(tmp_path), view)


@pytest.mark.parametrize(
    "raw",
    [
        REAL_BYTES,
        REAL_BYTES.replace(b"\r\n", b"\r"),  # a lone CR
        REAL_BYTES.replace(b"\r\n", b"\n"),
        "\ufeff".encode("utf-16-le") + "\r\n".join(REAL_LINES).encode("utf-16-le"),
        "\ufeff".encode("utf-16-be") + "\r\n".join(REAL_LINES).encode("utf-16-be"),
    ],
    ids=["utf8-bom-crlf", "cr", "lf", "utf16le", "utf16be"],
)
def test_the_real_log_bytes_are_read_and_matched(tmp_path, raw):
    text = read_log(tmp_path, raw)
    assert "\r" not in text and not text.startswith("\ufeff")
    assert text.splitlines()[1] == REAL_LINES[1]
    assert sbieitems.inno_postinstall(text).endswith("setup_x.tmp.")


@pytest.mark.parametrize("codec", ["utf-8", "utf-16-le"])
def test_a_huge_log_is_read_from_its_tail(tmp_path, codec):
    pad = ("x" * 99 + "\r\n") * 20000  # 2 MB of text, odd offsets for the cut
    raw = ("\ufeff" + pad + "\r\n".join(REAL_LINES) + "\r\n").encode(codec)
    text = read_log(tmp_path, raw)
    assert len(text) < len(pad) and text.splitlines()[-3] == REAL_LINES[-3]
    assert sbieitems.inno_postinstall(text) is not None


def test_a_missing_log_reads_as_empty(tmp_path):
    assert sbieflow.Installer._inno_log(str(tmp_path), r"D:\nope\x.log") == ""


def test_install_reads_the_real_bytes_end_to_end(tmp_path):
    run = LogRun(tmp_path / "br", None, code=CRASH)
    run.log = ""
    inst, _ = mk_installer(tmp_path, runner=run)
    orig = run.run

    def run_with_real_bytes(*a, **kw):
        out = orig(*a, **kw)
        (tmp_path / "br" / LOG).write_bytes(REAL_BYTES)
        return out

    run.run = run_with_real_bytes
    rep = inst.install(ITEM, "Cell_01", "auto")
    assert rep["ok"] is True and rep["verdict"] == "installed_postinstall_failed"
    assert "Access violation" in rep["warning"]


# --- the whole chain, Inno-like, from real bytes ---------------------------------------------
class RimRun(Run):
    """The setup: unpacks into `_x1`, installs a tree with non-ASCII names, logs, then crashes."""

    def run(self, box, argv, timeout, *, wait, capture=None, tmp=None):
        app = f"drive/D/CellApps/{IID}"
        tree(
            self.root,
            {
                f"{app}/_x1/setup_basegame_1.exe": b"S" * 320,  # the unpacked setup is the biggest
                f"{app}/BaseApp.exe": b"G" * 10,
                f"{app}/Data/Core/Languages/Catal\u00e0.tar": b"c",
                f"{app}/Data/Core/Languages/\u65e5\u672c\u8a9e.tar": b"j",
                f"{app}/Data/Core/Languages/\ud55c\uad6d\uc5b4.tar": b"k",
                f"{app}/unins000.exe": b"U" * 50,
                f"{app}/_log/{sbieitems.INNO_LOG}": REAL_BYTES,
            },
        )
        return super().run(box, argv, timeout, wait=wait, capture=capture, tmp=tmp)


def test_a_late_crash_end_to_end_through_install_to_the_verdict(tmp_path):
    inst, _ = mk_installer(tmp_path, runner=RimRun(tmp_path / "br", code=CRASH))
    rep = inst.install(ITEM, "Cell_01", "auto")
    assert rep["ok"] is True and rep["verdict"] == "installed_postinstall_failed"
    assert rep["exit_code"] == CRASH and "error" not in rep
    assert "Access violation at address 00517820" in rep["warning"]
    assert f"{IID}/BaseApp.exe" in rep["files"]
    assert any("\u65e5\u672c\u8a9e.tar" in f for f in rep["files"])


def test_scan_installed_has_no_name_rule_and_skips_links(tmp_path):
    tree(tmp_path, {"Catal\u00e0.tar": b"c", "a/b/c/d/deep.exe": b"x", "a/b/ok.exe": b"xy"})
    (tmp_path / "ln").symlink_to(tmp_path / "a")
    (tmp_path / "a" / "flink.exe").symlink_to(tmp_path / "Catal\u00e0.tar")
    assert sbieitems.scan_installed(str(tmp_path)) == {
        "Catal\u00e0.tar": {"size": 1},
        "a/b/ok.exe": {"size": 2},
    }


def test_scan_installed_caps_the_entries(tmp_path, monkeypatch):
    tree(tmp_path, {"a": b"1", "b": b"2"})
    monkeypatch.setattr(sbieitems, "MAX_ENTRIES", 1)
    with pytest.raises(sbieitems.StageError):
        sbieitems.scan_installed(str(tmp_path))
