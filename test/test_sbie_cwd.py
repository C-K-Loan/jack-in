"""Boxed installs and launches start in the exe's own folder (`boxed_start_cmd`)."""

from __future__ import annotations

from plugins.sbie.sbiewin import boxed_start_cmd

START = r"C:\Program Files\Sandboxie-Plus\Start.exe"
HEAD = r'"C:\Program Files\Sandboxie-Plus\Start.exe" /box:Cell_07'


def test_install_waits_in_the_installer_folder():
    got = boxed_start_cmd(START, "Cell_07", [r"D:\CellApps\g\_x1\setup.exe", "/S"], wait=True)
    assert got == (
        HEAD + r' /wait cmd.exe /s /c "start "" /D D:\CellApps\g\_x1 /wait '
        r'D:\CellApps\g\_x1\setup.exe /S"'
    )


def test_launch_does_not_wait_in_the_app_folder():
    got = boxed_start_cmd(START, "Cell_07", [r"D:\CellApps\g\app.exe"], wait=False)
    assert got == HEAD + r' cmd.exe /s /c "start "" /D D:\CellApps\g D:\CellApps\g\app.exe"'


def test_paths_with_spaces_quote_dir_and_exe():
    got = boxed_start_cmd(START, "Cell_07", [r"D:\Cell Apps\a b\x.exe", "-w"], wait=False)
    assert isinstance(got, str)
    assert got.endswith(' "start "" /D "D:\\Cell Apps\\a b" "D:\\Cell Apps\\a b\\x.exe" -w"')


def test_no_folder_keeps_the_plain_list():
    assert boxed_start_cmd(START, "Cell_07", ["msiexec", "/i", "x.msi"], wait=True) == [
        START,
        "/box:Cell_07",
        "/wait",
        "msiexec",
        "/i",
        "x.msi",
    ]
    assert boxed_start_cmd(START, "Cell_07", [], wait=False) == [START, "/box:Cell_07"]


def test_unsafe_character_keeps_the_plain_list():
    argv = [r"D:\g\setup.exe", "/s", '/v"/qn INSTALLDIR=\\"D:\\t\\""']
    assert boxed_start_cmd(START, "Cell_07", argv, wait=True) == [
        START,
        "/box:Cell_07",
        "/wait",
        *argv,
    ]
    assert isinstance(boxed_start_cmd(START, "Cell_07", [r"D:\g\a%b.exe"], wait=False), list)
