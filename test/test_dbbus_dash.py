"""Dashboard bus consumer runs independently against isolated snapshots and hot files."""

import os
import subprocess
import sys
from pathlib import Path

from conftest import REPO
from test_db import _on_env, _primary_env
from test_dbbus import _cfg, _log, _quiet

from cct import db, dbq
from cct.config import Config


def test_dbbus_12_dash_union_cache_and_per_store_rollback(iso, monkeypatch):
    primary = _cfg(iso)
    _quiet(monkeypatch)
    db.init(primary)
    _log(primary, "local acknowledged")
    dbq.drain(primary, "bus")
    other = Config.from_env(
        {
            **_primary_env(iso),
            "CCT_HOST": "other-host",
            "CCT_BUS": str(Path(iso.state_dir, "other-bus.jsonl")),
        }
    )
    _log(other, "remote acknowledged")
    dbq.drain(other, "bus")
    local = Config.from_env(_on_env(iso))
    snap = db.snapshot_bytes(primary)
    db.install_replica(local, snap, db.snapshot_header(primary, snap))
    _log(local, "local pending")
    before = Path(local.bus).read_bytes()
    script = r"""
import os, busdb, logs
logs.BUS = os.environ['CCT_BUS']
for key in ('IDJ', 'COMM', 'REAP', 'OLD_MON', 'MAP_DIR'):
    setattr(logs, key, os.environ['CCT_DIR'] + '/missing')
def events():
    view = logs.snapshot()
    return {r['text']: r for r in view['events']}, view
rows, view = events()
assert set(rows) == {'local acknowledged', 'remote acknowledged', 'local pending'}, rows
assert view['total'] == 3  # acknowledged local row appears once
assert rows['remote acknowledged']['host'] == 'other-host'
assert rows['local pending']['seq'] is None
assert view['bus_db']['role'] == 'replica'
assert events()[0] == rows  # cached read preserves state and events
with open(logs.BUS, 'a') as fh:
    fh.write('\n{"ts":"2026-11-10T22:00:00Z","text":"new local"}\n')
assert 'new local' in events()[0]  # cache invalidates on append
os.environ['CCT_DB_STORES'] = 'orgs'
rows, view = events()
assert 'bus_db' not in view and 'remote acknowledged' not in rows
assert 'host' not in rows['local acknowledged']  # legacy JSON shape
os.environ['CCT_DB_STORES'] = 'bus'
os.environ['CCT_DB_DIR'] += '/absent'
rows, view = events()
assert 'error' in view['bus_db'] and 'local pending' in rows
assert 'remote acknowledged' not in rows
assert not os.path.exists(os.environ['CCT_DB_DIR'])
"""
    run = subprocess.run(
        [sys.executable, "-c", script],
        cwd=os.path.join(REPO, "dash"),
        env={**_on_env(iso), "CCT_DB_DIR": local.db_dir},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    assert Path(local.bus).read_bytes().startswith(before)
