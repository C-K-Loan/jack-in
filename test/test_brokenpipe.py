"""A CLI exits quietly when its reader goes away (`cct db apply | head`): no traceback, no
`filesystem error` line, nothing recorded in errors.jsonl."""

from __future__ import annotations

import io
import os

from cct import cli


def _closed_reader():
    """A stdout whose pipe has no reader: the next flush raises BrokenPipeError for real."""
    r, w = os.pipe()
    os.close(r)
    return io.TextIOWrapper(os.fdopen(w, "wb"), write_through=False)


def test_bp_01_a_closed_reader_ends_the_verb_quietly(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CCT_DIR", str(tmp_path / ".cct"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CCT_PROFILE", str(tmp_path / "none"))
    out = _closed_reader()

    def spew(cfg, argv) -> int:
        monkeypatch.setattr("sys.stdout", out)
        out.write("x" * 200_000)  # past the buffer: the write itself hits the closed pipe

    monkeypatch.setattr(cli, "_dispatch", spew)
    assert cli.main(["db", "apply", "--stdin"]) == 0
    assert capsys.readouterr().err == ""  # no "filesystem error", no traceback
    assert not (tmp_path / ".cct" / "errors.jsonl").exists()  # and not an error on record
    monkeypatch.undo()


def test_bp_02_the_quiet_stdout_never_raises_without_a_real_fd(monkeypatch):
    monkeypatch.setattr("sys.stdout", io.StringIO())  # no fileno()
    cli._quiet_stdout()
