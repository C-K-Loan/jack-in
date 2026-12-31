"""VLV: the offline half of `make live-vibe`: its captured panes are gate fixtures (no key).

`bench/live_vibe.py` runs the real chain once on the cheapest Vibe model; the panes here
(`fixtures/vibe-live-*.txt`, header lines start with `# `) are made up in the layout it saw."""

import importlib.util
import pathlib
import re
import tempfile

import pytest

from cct import compact, engines, prompts

FIX = pathlib.Path(__file__).parent / "fixtures"


def pane(case):
    body = (FIX / f"vibe-live-{case}.txt").read_text()
    return "".join(ln for ln in body.splitlines(keepends=True) if not ln.startswith("# "))


def test_vlv_01_the_engine_reads_a_real_idle_pane_and_a_real_dialog():
    e = engines.ENGINES["vibe"]
    rows = pane("send").splitlines()
    assert any(re.match(e.prompt_row, r) for r in rows)  # the idle composer row
    assert any("ctx" in r and "/71.1k" in r for r in rows)  # the footer's own context readout
    dlg = pane("permission")
    assert all(f"{n}. " in dlg for n in "1234") and "Esc reject" in dlg


def test_vlv_02_compact_waits_for_the_line_vibe_really_prints():
    assert compact.MARKERS["vibe"] in pane("compact")
    assert compact._marks(pane("compact"), compact.MARKERS["vibe"]) == 1


def test_vlv_03_the_ask_form_is_detected_and_held_like_claudes():
    form = pane("form")
    det = prompts.detect("vibe", form)
    assert (det.kind, det.form) == ("question", "single-select")
    assert [o["label"] for o in det.options] == [
        "Red - Choose red",
        "Blue (Recommended) - Choose blue",
        "Type your answer...",
    ]
    assert "Pick a color?" in det.question
    # the hold rule: nothing may be typed into an open form (send waits), form or dialog alike
    assert engines.form_open("vibe", form) == "single-select"
    assert engines.form_open("vibe", pane("permission")) == "dialog"  # even with no journal read
    for ready in ("send", "compact"):
        assert engines.form_open("vibe", pane(ready)) == ""
        assert prompts.detect("vibe", pane(ready)) is None


def _live(monkeypatch, tmp_path, plant=None):
    """bench/live_vibe.py with a fake secret command and its sandbox made under tmp_path."""
    path = pathlib.Path(__file__).resolve().parents[1] / "bench" / "live_vibe.py"
    spec = importlib.util.spec_from_file_location("live_vibe_bench", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    asked = []
    real = tempfile.mkdtemp

    def mkdtemp(prefix, dir):  # noqa: A002 (the name tempfile uses)
        asked.append(dir)
        made = real(prefix=prefix, dir=tmp_path)
        (plant or (lambda _: None))(pathlib.Path(made))
        return made

    monkeypatch.setattr(mod.tempfile, "mkdtemp", mkdtemp)
    monkeypatch.setenv("CCT_SECRET_CMD", "echo made-up-key")
    return mod, asked


def test_the_live_vibe_sandbox_is_a_new_folder_each_run(monkeypatch, tmp_path):
    mod, asked = _live(monkeypatch, tmp_path)
    mod.sandbox_up()
    first = pathlib.Path(mod.SANDBOX)
    mod.sandbox_up()
    assert asked == ["/tmp", "/tmp"] and pathlib.Path(mod.SANDBOX) != first
    assert first.stat().st_mode & 0o777 == 0o700
    assert (first / ".vibe" / ".env").stat().st_mode & 0o777 == 0o600
    mod.sandbox_down()
    assert not (pathlib.Path(mod.SANDBOX) / ".vibe" / ".env").exists()


def test_the_live_vibe_key_is_never_written_into_a_file_that_is_there(monkeypatch, tmp_path):
    def plant(sandbox):
        (sandbox / ".vibe").mkdir()
        (sandbox / ".vibe" / ".env").symlink_to(tmp_path / "theirs")

    mod, _ = _live(monkeypatch, tmp_path, plant)
    with pytest.raises(FileExistsError):
        mod.sandbox_up()
    assert not (tmp_path / "theirs").exists()


def test_the_live_vibe_key_is_removed_when_a_setup_call_raises(monkeypatch, tmp_path):
    mod, _ = _live(monkeypatch, tmp_path)
    monkeypatch.setattr(mod, "quota", dict)
    seen = []

    def cct(*argv, **kw):
        seen.append(pathlib.Path(mod.SANDBOX, ".vibe", ".env").exists())
        raise RuntimeError("the first org call")

    monkeypatch.setattr(mod, "cct", cct)
    with pytest.raises(RuntimeError, match="first org call"):
        mod.main([])
    assert seen == [True] and not pathlib.Path(mod.SANDBOX, ".vibe", ".env").exists()
