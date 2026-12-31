"""P0: the boxed console command is one STRING (list2cmdline turned the outer quotes to \\")."""

from __future__ import annotations

import pytest

from plugins.sbie.sbiewin import boxed_capture_cmd

START = r"C:\Program Files\Sandboxie-Plus\Start.exe"
HEAD = r'"C:\Program Files\Sandboxie-Plus\Start.exe" /box:Cell_07 /wait cmd.exe /s /c'


def test_list_call_exact_string():
    got = boxed_capture_cmd(
        START,
        "Cell_07",
        [r"C:\CellTools\7zip\7z.exe", "l", "-slt", "-y", "-bd", r"D:\CellApps\g\a.rar"],
        r"D:\CellApps\g\_log\x-list.txt",
    )
    assert got == (
        HEAD + r' "C:\CellTools\7zip\7z.exe l -slt -y -bd D:\CellApps\g\a.rar'
        r' < NUL > D:\CellApps\g\_log\x-list.txt 2>&1"'
    )
    assert '\\"' not in got  # the old list form had backslash-quote here


def test_extract_call_exact_string():
    got = boxed_capture_cmd(
        START,
        "Cell_07",
        [r"C:\CellTools\7zip\7z.exe", "x", "-y", "-bd", "-aoa", r"-oD:\CellApps\g\out", "a.rar"],
        r"D:\log\x-x.txt",
    )
    assert got.endswith(
        r' "C:\CellTools\7zip\7z.exe x -y -bd -aoa -oD:\CellApps\g\out a.rar'
        r' < NUL > D:\log\x-x.txt 2>&1"'
    )
    assert got.startswith(HEAD)


def test_paths_with_spaces_quote_each_argument():
    got = boxed_capture_cmd(
        START, "Cell_07", ["7z.exe", "l", r"D:\Cell Apps\a b.rar"], r"D:\Cell Apps\_log\l.txt"
    )
    assert got.endswith(
        ' "7z.exe l "D:\\Cell Apps\\a b.rar" < NUL > "D:\\Cell Apps\\_log\\l.txt" 2>&1"'
    )
    assert '\\"' not in got


@pytest.mark.parametrize("bad", ['a"b', "a%b", "a^b", "a&b", "a|b", "a<b", "a>b", "a\nb", "a\rb"])
@pytest.mark.parametrize("where", ["argv", "capture", "box"])
def test_metacharacters_refused(bad, where):
    argv, cap, box = ["7z.exe", "l"], "log.txt", "Cell_07"
    if where == "argv":
        argv = [*argv, bad]
    elif where == "capture":
        cap = bad
    else:
        box = bad
    with pytest.raises(ValueError, match="unsafe"):
        boxed_capture_cmd(START, box, argv, cap)
