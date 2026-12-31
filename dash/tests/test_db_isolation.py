"""A live-looking host profile and DB must not leak into any dash test reader."""
import _bootstrap

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

DASH = Path(__file__).resolve().parents[1]
host = _bootstrap.ROOT / "host-home"
host_db = host / ".cct" / "db"
host_db.mkdir(parents=True)
profile = host / ".cct" / "config"
profile.write_text(f"CCT_DB=on\nCCT_DB_STORES=orgs,fleet_reports,agent_status\n"
                   f"CCT_DIR={host}/.cct\nCCT_DB_DIR={host_db}\nHOST_PROFILE_SENTINEL=leaked\n")
with sqlite3.connect(host_db / "primary.sqlite") as con:
    con.executescript("PRAGMA user_version=5; CREATE TABLE fleet_reports(body,seq); "
                     "CREATE TABLE agent_status(ident,writer_host,body,deleted);")
    con.execute("INSERT INTO fleet_reports VALUES (?,1)", (json.dumps({"fleet":"HOST-LEAK"}),))
    con.execute("INSERT INTO agent_status VALUES ('host-agent','host',?,0)",
                (json.dumps({"session_name":"HOST-LEAK"}),))

script = r'''
import os, pathlib, sys
import _bootstrap
sys.path.insert(0, os.environ["DASH_TEST_APP"])
import reportdb, statusdb
assert reportdb.environment().get("HOST_PROFILE_SENTINEL") is None
for key in ("CCT_PROFILE", "CCT_DIR", "CCT_DB_DIR"):
    assert pathlib.Path(os.environ[key]).is_relative_to(_bootstrap.ROOT), (key, os.environ[key])
assert pathlib.Path(os.environ["CCT_PROFILE"]).is_file()
assert reportdb.rows() is None and statusdb.rows() is None
# Even an explicitly enabled DB test can see only its sandbox, never the inherited host DB.
os.environ.update(CCT_DB="on", CCT_DB_STORES="fleet_reports,agent_status")
for store in ("fleet_reports", "agent_status"):
    assert pathlib.Path(reportdb.config(store)[0]).is_relative_to(_bootstrap.ROOT)
assert reportdb.rows() == [] and statusdb.rows() == {}
assert "error" in reportdb.READ_STATE and "error" in statusdb.READ_STATE
# Fixture/demo subprocesses also ignore inherited profile/path settings before importing app.
import fixture
home, fixture_rows = fixture.build_home()
fixture.install(home, fixture_rows)
assert os.environ["CCT_PROFILE"] == home + "/.cct/config"
assert os.environ["CCT_DIR"] == home + "/.cct"
assert os.environ["CCT_DB_DIR"] == home + "/.cct/db"
assert reportdb.rows() is None and statusdb.rows() is None
print("profile and both DB readers isolated")
'''
env = dict(os.environ, HOME=str(host), CCT_PROFILE=str(profile), CCT_DIR=str(host / ".cct"),
           CCT_DB_DIR=str(host_db), CCT_DB="on", CCT_DB_STORES="fleet_reports,agent_status",
           CCT_DB_PRIMARY="local", DASH_TEST_APP=str(DASH), PYTHONPATH=str(DASH / "tests"))
r = subprocess.run([sys.executable, "-c", script], cwd=DASH, env=env,
                   capture_output=True, text=True, timeout=20)
assert r.returncode == 0, r.stdout + r.stderr
assert "both DB readers isolated" in r.stdout
print("ok    hostile host profile cannot leak into either DB reader")
