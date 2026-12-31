"""`closed_root_files` in boxd's config.json: more files in `C:\\` closed by name. Fakes only."""

from __future__ import annotations

import json

import pytest

from plugins.sbie import sbiecfg, sbieetc, sbieiso, sbiemain, sbienames

TEMPLATE = sbieetc.ETC / "Cell.ini.template"
SID = "S-1-5-21-1-2-3-1001"
ROOTS = {
    "stage_root": "D:\\CellStage",
    "apps_root": "D:\\CellApps",
    "box_root": "D:\\Sandbox",
}
LINES = ["ClosedFilePath=C:\\my plan.txt\n", "ClosedFilePath=C:\\backup-*\n"]


def write(tmp_path, closed, **more):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"roots": ROOTS, "closed_root_files": closed, **more}))
    return path


def render(path, *flags):
    out: list[str] = []
    argv = ["render", str(TEMPLATE), "--config", str(path), "--sid", SID, "--count", "2", *flags]
    return sbieiso.main(argv, out.append), out[0]


def test_the_names_are_added_to_every_box_and_the_start_check_wants_them(tmp_path, monkeypatch):
    monkeypatch.setattr(sbienames.Names, "same_dir", lambda _self, _path: True)
    rc, text = render(write(tmp_path, ["my plan.txt", "backup-*"]))
    assert rc == 0 and [text.count(line) for line in LINES] == [2, 2]
    for name in sbienames.load().closed_root_files:  # added to, never instead of
        assert text.count(f"ClosedFilePath=C:\\{name}\n") == 2
    ini = tmp_path / "Sandboxie.ini"
    ini.write_text(text)
    assert sbiemain.ini_problems(str(ini), str(tmp_path)) == []
    for line in LINES:  # gone from ONE box: refused
        ini.write_text(text.replace(line, "", 1))
        want = [f"Cell_01: missing {line.strip()}"]
        assert sbiemain.ini_problems(str(ini), str(tmp_path)) == want


def test_without_the_list_nothing_changes(tmp_path):
    path = write(tmp_path, [])
    rc, text = render(path)
    plain = sbieiso.render(TEMPLATE.read_text(), count=2, sid=SID)
    assert (rc, text) == (0, plain)
    path.write_text(json.dumps({"roots": ROOTS}))
    assert render(path) == (0, plain)


def test_a_name_the_plugin_closes_already_is_written_once(tmp_path):
    name = sbienames.load().closed_root_files[-1]
    rc, text = render(write(tmp_path, [name.upper(), "x1.txt", "X1.TXT"]))
    assert rc == 0 and text.casefold().count(f"=c:\\{name}\n".casefold()) == 2
    assert f"C:\\{name}\n" in text and text.casefold().count("=c:\\x1.txt\n") == 2


@pytest.mark.parametrize(
    "bad",
    ["x", {"a": 1}, 0, False, "", [5], [""], ["ok.txt", "a,b"], ["a\\b"], ["C:x"], ["*"], ["ab*"],
     ["a*bc"], ["a?b"], ["a=b"], ["a%b%"], ["@SID@"], ["a\nb"], [" a"], ["a/b"]],
)  # fmt: skip
def test_a_bad_list_stops_the_start_and_the_render_and_is_not_repeated(tmp_path, capsys, bad):
    path = write(tmp_path, bad)
    why = "closed_root_files must be a list of plain file names (one * at the end is fine)"
    cfg = sbiecfg.load_config(str(path))
    assert cfg.closed_root_files == () and cfg.closed_root_files_error == why
    assert render(path) == (2, f"render: {why}")
    started: list[object] = []
    rc = sbiemain.main(
        ["--allow-sid", "S-1-5-21-9", "--data", str(tmp_path)],
        make_api=lambda: started.append(1),
        make_ops=started.append,
    )
    assert rc == 7 and started == [] and f"config.json: {why}" in capsys.readouterr().err
    assert json.loads((tmp_path / "audit.log").read_text())["error"] == "bad_config"


@pytest.mark.parametrize("name", ["Windows", "Win*", "Program Files*", "CellTools"])
def test_a_name_that_closes_what_the_boxes_need_is_refused_at_the_render(tmp_path, name):
    rc, text = render(write(tmp_path, [name]))
    assert rc == 2 and text.startswith("render: closed_root_files: Cell_01: needed path C:\\")


@pytest.mark.parametrize("name", ["Users", "use*", "USERS*"])
def test_a_name_that_closes_the_profiles_is_refused_at_the_render(tmp_path, name):
    assert render(write(tmp_path, [name])) == (
        2,
        "render: closed_root_files: a name closes C:\\Users",
    )
    assert render(write(tmp_path, ["Users.txt"]))[0] == 0  # a file of its own


def test_the_open_file_count_knows_the_list(tmp_path):
    (tmp_path / "my plan.txt").write_text("")
    (tmp_path / "other.txt").write_text("")
    assert sbiemain._open_root_files((), str(tmp_path)) == 2
    assert sbiemain._open_root_files(("my plan.txt",), str(tmp_path)) == 1


def test_the_start_record_counts_with_the_list(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(sbiemain, "_open_root_files", lambda closed: seen.append(closed) or 0)
    cfg = sbiecfg.load_config(str(write(tmp_path, ["my plan.txt"])))
    rec = sbiemain._start_record(cfg, False)
    assert seen == [("my plan.txt",)] and rec["root_files_open"] == 0
    assert "plan" not in json.dumps(rec)
