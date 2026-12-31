"""The single-file build's fake engine (`cct/fakeengine.py`), run in-process."""

from __future__ import annotations

import io
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

from cct import engines, fakeengine, transcripts, trust
from cct.config import Config
from cct.transcripts import encode


def _run(tmp_path, argv, typed, monkeypatch):
    monkeypatch.chdir(tmp_path)
    out = io.StringIO()
    rc = fakeengine.main([*argv, "--home", str(tmp_path / "home")], io.StringIO(typed), out)
    return rc, out.getvalue()


def _rows(tmp_path, sid, base="home"):
    path = tmp_path / base / "projects" / encode(os.getcwd()) / f"{sid}.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_it_records_and_echoes_a_message_a_rename_and_a_multiline_paste(tmp_path, monkeypatch):
    typed = "hello\n\n/rename dev1\n\x1b[200~one\ntwo\x1b[201~\n\x1bgo\n"
    rc, shown = _run(tmp_path, ["--model", "m", "--session-id", "s-1"], typed, monkeypatch)
    assert rc == 0 and "echo: hello" in shown and "Renamed to: dev1" in shown
    rows = _rows(tmp_path, "s-1")
    assert [r["message"]["content"] for r in rows if r["type"] == "user"] == [
        "hello",
        "one\ntwo",
        "go",
    ]
    assert [r["customTitle"] for r in rows if r["type"] == "custom-title"] == ["dev1"]
    assert rows[0]["type"] == "session-start" and rows[0]["resumed"] is False
    assert {r["sessionId"] for r in rows} == {"s-1"}


def test_resume_needs_the_conversation(tmp_path, monkeypatch):
    rc, shown = _run(tmp_path, ["--resume", "gone"], "", monkeypatch)
    assert rc == 1 and "No conversation found with session ID: gone" in shown
    _run(tmp_path, ["--session-id", "s-2"], "", monkeypatch)
    rc, _ = _run(tmp_path, ["--resume", "s-2"], "", monkeypatch)
    assert rc == 0 and _rows(tmp_path, "s-2")[-1]["resumed"] is True


def test_it_makes_an_id_of_its_own_and_needs_a_home(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    assert fakeengine.main(["--home", str(tmp_path / "h")]) == 0
    assert len(list((tmp_path / "h" / "projects").rglob("*.jsonl"))) == 1
    assert fakeengine.main([]) == 2


def test_a_zipapp_ships_this_engine_as_dummy(tmp_path, monkeypatch):
    pyz = str(tmp_path / "cct.pyz")
    Path(pyz).write_bytes(b"")
    monkeypatch.setattr("cct.version.code_root", lambda: pyz)
    monkeypatch.setattr(engines, "code_root", lambda: pyz)
    got = shlex.split(engines._shipped_dummy("/state"))
    assert got == [sys.executable, pyz, fakeengine.VERB, "--home", "/state/fake-engine"]


def test_the_checkout_entry_point_runs_it(tmp_path):
    cct = Path(__file__).resolve().parents[1] / "bin" / "cct"
    env = {**os.environ, "HOME": str(tmp_path)}
    got = subprocess.run(
        [sys.executable, str(cct), fakeengine.VERB, "--session-id", "s-4", "--home", "h"],
        cwd=tmp_path,
        env=env,
        input="hi\n",
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert got.returncode == 0 and "echo: hi" in got.stdout, got.stderr


def _cfg(tmp_path, **env):
    return Config.from_env({"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "state"), **env})


def test_cct_finds_the_fake_transcript_in_its_own_state_folder(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    assert transcripts.find_transcript(cfg, "s-5") is None  # no fake folder yet
    monkeypatch.chdir(tmp_path)
    home = transcripts.fake_home(cfg.cct_dir)
    fakeengine.main(["--session-id", "s-5", "--home", home], io.StringIO(""), io.StringIO())
    assert transcripts.find_transcript(cfg, "s-5").startswith(os.path.realpath(home))
    assert transcripts.find_transcript(cfg, "s-6") is None
    assert transcripts.find_transcript(cfg, "s-5", root=str(tmp_path / "other")) is None


def test_only_the_single_files_own_fake_gets_no_trust_entry(tmp_path, monkeypatch):
    dummy = engines.ENGINES["dummy"]
    monkeypatch.setattr(engines, "is_zipapp", lambda: True)
    assert trust.config_file(_cfg(tmp_path), dummy, {}) == ""
    overridden = _cfg(tmp_path, CCT_ENGINE_CMD_DUMMY="/x/dummy")
    assert trust.config_file(overridden, dummy, {}) == str(tmp_path / ".claude.json")
    assert not engines.ENGINES["claude"].built_in_fake(_cfg(tmp_path))
    assert dummy.override(_cfg(tmp_path))  # the override or the shipped fake, by state folder
