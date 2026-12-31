"""The dashboard writes class-A intents through cct and reads only its sandbox mirrors."""

import json
import os
import subprocess
import sys
from pathlib import Path

from _bootstrap import PROFILE, ROOT

repo = Path(__file__).resolve().parents[2]
for key in list(os.environ):
    if key.startswith("CCT_") or key in ("TMUX", "TMUX_PANE"):
        os.environ.pop(key)
home = ROOT / "home"
bindir = home / ".local/bin"
bindir.mkdir(parents=True)
(bindir / "cct").symlink_to(repo / "bin/cct")
orgs = ROOT / "orgs.json"
orgs.write_text(json.dumps({"v": 1, "orgs": [{"org": "Research", "fleets": []}]}))
fav = ROOT / "pins.json"
PROFILE.write_text(
    "CCT_DB=off\nCCT_DB=on\n"
    f"CCT_DASH_FAVS={ROOT / 'wrong-pins.json'}\nCCT_DASH_FAVS={fav}\n"
)
(ROOT / "Agent").mkdir()
(ROOT / "tmux").mkdir()
os.environ.update(
    HOME=str(home), CCT_PROFILE=str(PROFILE), CCT_DIR=str(ROOT / "cct"),
    CCT_DB_DIR=str(ROOT / "db"), CCT_DB_PRIMARY="local",
    CCT_DB_STORES="dash_favorites,dash_archive,fleet_repos,fleet_reports,agent_status",
    CCT_ROOT=str(ROOT / "Agent"), CCT_DASH_ORGS=str(orgs),
    CCT_MAP_DIR=str(ROOT / "maps"), CCT_CLAUDE_DIR=str(home / ".claude"),
    CCT_TMUX_SOCKET="dash-small-store-test", TMUX_TMPDIR=str(ROOT / "tmux"),
)
sys.path.insert(0, str(repo / "dash"))
import app
import reportdb
import statusdb

subprocess.run([str(bindir / "cct"), "db", "init"], check=True, capture_output=True)
assert reportdb.rows() == [] and "error" not in reportdb.READ_STATE
assert statusdb.rows() == {} and "error" not in statusdb.READ_STATE
assert Path(app.FAVS_FILE) == fav
assert app.set_favs(["dev", "other"], "active") == (
    200, {"ok": True, "favs": ["dev", "other"], "active": "active"},
)
assert app.set_favs(None, "inactive")[0] == 200
assert app.get_favs()[1]["favs"] == ["dev", "other"]
assert app.get_favs()[1]["active"] == "inactive"
app.fleet_reports = lambda _now: {"dev": {"needs_human": [{"item": "question"}]}}
assert app.set_needs_archive("archive", [None, {"fleet": "dev", "item": "missing"}]) == (
    200, {"ok": True, "n": 0},
)
assert app.set_needs_archive("archive", [{"fleet": "dev", "item": "question"}]) == (
    200, {"ok": True, "n": 1},
)
assert "question" in app.load_needs_archive()["dev"]
assert app.set_needs_archive("unarchive", [{"fleet": "dev", "item": "question"}])[1]["n"] == 1
assert app.load_needs_archive() == {}

# A successful DB edit preserves a hand-edited local mirror; the read is still from the file.
hand = '{"favs":["manual"],"active":"all"}'
fav.write_text(hand)
assert app.set_favs(["db-only"])[0] == 200
assert fav.read_text() == hand and app.get_favs()[1]["favs"] == ["manual"]
assert json.loads(Path(str(fav) + ".db-export").read_text())["favs"] == ["db-only"]

# An unreachable primary cannot turn an enabled write into a local edit.
dead = ROOT / "dead-ssh"
dead.write_text("#!/bin/sh\nexit 255\n")
dead.chmod(0o755)
os.environ.update(CCT_DB_PRIMARY="peer", CCT_SSH=str(dead))
down = app.set_favs(["never-local"])
assert down[0] == 503, down
assert fav.read_text() == hand
assert app.set_needs_archive("archive", [{"fleet": "dev", "item": "question"}])[0] == 503
assert app.load_needs_archive() == {}

# Turning the store off restores its former file writer even with the same dead primary.
os.environ["CCT_DB_STORES"] = ""
assert app.set_favs(["local-only"], "all")[0] == 200
assert app.get_favs()[1]["favs"] == ["local-only"]
print("small DB stores: guarded mirrors, write-through overlays, and file-mode rollback passed")
