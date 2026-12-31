"""PUO: `cct transcripts purge --apply` is switched off (USER 12-26): nothing is purged or deleted.

Throwaway CCT_DIR, database and destination (the `cfg` fixture of test_backupflag).
"""

import ast
import contextlib
import json
from pathlib import Path

import pytest
from test_backupflag import NORM, PRIV, U_PRIV, _backed_up, _clone, _purge, _set
from test_backupflag import cfg as _cfg  # the fixture only: its autouse one opens the purge

from cct import db, isolation, privacy
from cct import transcriptbackup as tb
from cct import transcriptpurge as tp
from cct import transcriptstore as ts
from cct.errors import EXIT_BLOCKED, CctError

cfg = _cfg
OFF = "purge --apply is switched off: nothing is purged or deleted"


def _everything(cfg):
    """Every file of the copies and the clones with its bytes, and every index row and op."""
    files = {
        str(p): p.read_bytes()
        for top in (cfg.transcripts_dest, cfg.cct_dir + "/calls-clones", cfg.db_queue_dir)
        for p in sorted(Path(top).rglob("*"))
        if p.is_file()
    }
    with contextlib.closing(db.open_read(cfg)) as con:
        rows = [
            tuple(map(tuple, con.execute(f"SELECT * FROM {table}")))  # noqa: S608 -- two names here
            for table in ("transcripts", "ops")
        ]
    return files, rows


@pytest.fixture
def purgeable(cfg, capsys):
    """A private fleet with copies, rows and a clone folder: before 12-26 `--apply` removed them."""
    _backed_up(cfg, capsys)
    _set(cfg, "set-private", PRIV, "on")
    privacy.reset()
    _clone(cfg, U_PRIV, (PRIV, 1))
    return cfg


def test_puo_01_apply_refuses_with_every_gate_open(purgeable, capsys):
    before = _everything(purgeable)
    assert len(before[0]) > 3 and all(before[1])
    for argv in (["purge", "--fleet", f"Org-ops/{PRIV}", "--apply"], ["purge", "--apply"]):
        with pytest.raises(CctError, match=OFF) as e:
            tb.command(purgeable, argv)
        assert e.value.exit_code == EXIT_BLOCKED
    assert _everything(purgeable) == before
    log = Path(purgeable.cct_dir, "isolation-audit.jsonl").read_text().splitlines()
    rows = [r for r in map(json.loads, log) if r["verb"] == "transcripts-purge"]
    assert [r["verdict"] for r in rows] == ["refused"] * 2


def test_puo_02_an_agent_and_an_ordinary_fleet_get_the_same_answer(purgeable, monkeypatch):
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "inside a cct session")
    for fleet in (PRIV, NORM):
        with pytest.raises(CctError, match=OFF):
            tp.command(purgeable, ["--fleet", f"Org-ops/{fleet}", "--apply"])


def test_puo_03_the_dry_run_still_lists_and_changes_nothing(purgeable, capsys):
    before = _everything(purgeable)
    assert _purge(purgeable) == 0
    out = capsys.readouterr().out
    assert "would remove " in out and "dry run: " in out and "add --apply" not in out
    assert out.endswith(f"; nothing changed ({OFF} (rule of 12-26))\n")
    assert _everything(purgeable) == before


@pytest.mark.parametrize(
    "call",
    [
        lambda c, p: tp.apply(c, None, None, None, PRIV),
        lambda c, p: tp._remove_copies(None, None),
        lambda c, p: tp._remove(str(p)),
        lambda c, p: tp._remove_clone(c, str(p.parent), None, PRIV),
        lambda c, p: tp._rewrite_db(c, None),
        lambda c, p: tp.Reach(c).remove(None, "x"),
        lambda c, p: ts.remove(str(p.parent), p.name),
        lambda c, p: ts.Store.remove(None, "x"),
    ],
    ids=["apply", "copies", "path", "clone", "db", "reach", "store", "worker"],
)
def test_puo_04_every_other_way_in_refuses_too(cfg, tmp_path, call):
    """A direct Python call, and the `remove` of the ssh worker, asked or asking."""
    kept = tmp_path / "x-voice" / "copy"
    kept.parent.mkdir()
    kept.write_text("FAKE-TEXT")
    with pytest.raises(CctError, match=OFF) as e:
        call(cfg, kept)
    assert e.value.exit_code == EXIT_BLOCKED and kept.read_text() == "FAKE-TEXT"


# By name: what is not a removal of the purge.
_ALLOWED = {
    "transcriptpurge.command": "takes the word --apply out of its argument list",
    "transcriptstore.serve": "hands the `remove` verb to `remove`, which refuses",
}
_DELETES = {"unlink", "remove", "rmdir", "rmtree"}


def _name(func):
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


def _removes(fn):
    """Whether this function calls a delete, or names a DELETE, UPDATE or VACUUM statement."""
    calls = {_name(n.func) for n in ast.walk(fn) if isinstance(n, ast.Call)}
    texts = [n.value for n in ast.walk(fn) if isinstance(n, ast.Constant) and type(n.value) is str]
    sql = any(t.lstrip().startswith(("DELETE ", "UPDATE ", "VACUUM")) for t in texts)
    return sql or bool(calls & _DELETES)


def _guarded(fn):
    body = fn.body[1:] if ast.get_docstring(fn) is not None else fn.body
    first = body[0].value if body and isinstance(body[0], ast.Expr) else None
    return isinstance(first, ast.Call) and _name(first.func) == "refuse_delete"


def _unguarded(source):
    fns = [n for n in ast.walk(ast.parse(source)) if isinstance(n, ast.FunctionDef)]
    return {fn.name for fn in fns if _removes(fn) and not _guarded(fn)}


def test_puo_05_every_function_that_removes_something_refuses_first():
    """Also the ones a later merge brings (#1670 has its own)."""
    found = {
        f"{mod.__name__.rpartition('.')[2]}.{name}"
        for mod in (tp, ts)
        for name in _unguarded(Path(mod.__file__).read_text())
    }
    assert found == set(_ALLOWED)
    for body in ("os.unlink(p)", "shutil.rmtree(p)", "con.execute('DELETE FROM x')"):
        assert _unguarded(f"def f(p):\n    'doc'\n    {body}\n") == {"f"}
        assert not _unguarded(f"def f(p):\n    'doc'\n    ts.refuse_delete()\n    {body}\n")
    assert _unguarded("def f(p):\n    x = 1\n    refuse_delete()\n    os.remove(p)\n") == {"f"}
