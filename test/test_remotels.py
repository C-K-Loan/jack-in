"""REMOTE-LS: other hosts' agents come from the LOCAL replica of the central DB (no ssh)."""

import dataclasses
import io
import json
import time

from test_db import _primary_env

from cct import db, dbmappings, fleet, ids, remotels
from cct.config import Config
from cct.resolve import World


def _cfg(iso, **env):
    return Config.from_env(
        {
            **_primary_env(iso),
            "CCT_HOST": "me",
            "CCT_DB_STORES": "orgs,mappings,agent_status",
            "CCT_MAP_DIR": iso.cfg.map_dir,
            **env,
        }
    )


def _put(cfg, store, verb, args, host):
    op = db.make_op(cfg, store, verb, args, writer="test") | {"host": host}
    return db.apply(cfg, [op])[0]


def _remote_mapping(cfg, name, cid, host, **extra):
    rec = ids.from_legacy(name, {"engine": "claude", "uuid": "eu-" + cid, **extra}, cid)
    _put(cfg, "mappings", "import", {"bodies": [rec], "owner": host}, host)


def _status(cfg, name, host, state="working", at="2026-11-13T10:00:00Z"):
    body = {
        "session_name": name,
        "identifier": "id-" + name,
        "state": state,
        "reason": "r",
        "updated_at": at,
    }
    _put(cfg, "agent_status", "set", {"ident": "i-" + name, "body": json.dumps(body)}, host)


def _seed(iso):
    cfg = _cfg(iso)
    db.init(cfg)
    _remote_mapping(
        cfg,
        "gpu-host-ops-manager",
        "c1",
        "host-b",
        cwd="/srv/infra",
        fleet="infra",
        spawned_by="u-boss",
    )
    _remote_mapping(cfg, "other-dev", "c2", "gpu-host")
    _status(cfg, "gpu-host-ops-manager", "host-b", state="idle")
    return cfg


def test_rls_01_remote_agents_listed_with_host_state_and_cwd(iso):
    cfg = _seed(iso)
    rows = {e["name"]: e for e in remotels.remote_agents(cfg)}
    a = rows["gpu-host-ops-manager"]
    assert (a["host"], a["state"], a["cwd"], a["fleet"]) == (
        "host-b",
        "idle",
        "/srv/infra",
        "infra",
    )
    assert a["mtime"] > 0
    assert a["spawned_by"] == "u-boss"  # the digest recipient walk for agents on other hosts
    assert rows["other-dev"]["spawned_by"] == ""
    assert rows["other-dev"]["state"] == "" and rows["other-dev"]["host"] == "gpu-host"
    assert remotels.remote_names(cfg) == ["gpu-host-ops-manager", "other-dev"]


def test_rls_02_own_host_and_archived_rows_are_not_remote(iso):
    cfg = _seed(iso)
    _remote_mapping(cfg, "mine", "c3", "me")  # this host's own agent is local, not remote
    assert "mine" not in remotels.remote_names(cfg)


def test_rls_03_db_off_or_missing_or_old_replica_is_empty_never_an_error(iso):
    assert remotels.remote_agents(iso.cfg) == []  # CCT_DB unset
    cfg = _cfg(iso)  # DB on, but no database file yet
    assert remotels.remote_agents(cfg) == []
    db.init(cfg)
    assert remotels.remote_agents(dataclasses.replace(cfg, db_stores=frozenset({"orgs"}))) == []
    # a replica that predates the agent_status table: the join fails -> nothing, not a crash
    import sqlite3

    con = sqlite3.connect(db.primary_path(cfg))
    con.execute("DROP TABLE agent_status")
    con.commit()
    con.close()
    assert remotels.remote_agents(cfg) == []


def test_rls_04_bad_stamp_is_zero(iso):
    assert remotels._epoch("garbage") == 0.0
    assert remotels._epoch("2026-11-13T10:00:00Z") > 1.7e9
    assert remotels._epoch(None) == 0.0 and time.time() > 0


def test_rls_05_ls_shows_remote_section_plain_and_table(iso):
    cfg = _seed(iso)
    plain = io.StringIO()
    fleet.ls(cfg, World(cfg), table=False, out=plain)
    text = plain.getvalue()
    assert "# remote (2)" in text
    assert "gpu-host-ops-manager" in text and "host=host-b" in text and "state=idle" in text
    assert text.index("# adoptable") < text.index("# remote")  # appended after the frozen part
    table = io.StringIO()
    fleet.ls(cfg, World(cfg), table=True, out=table)
    assert "@host-b" in table.getvalue() and "gpu-host-ops-manager" in table.getvalue()
    assert "(idle)" in table.getvalue()


def test_rls_06_ls_without_db_prints_no_remote_section(iso):
    buf = io.StringIO()
    fleet.ls(iso.cfg, World(iso.cfg), table=False, out=buf)
    assert "# remote" not in buf.getvalue()
    assert dbmappings.enabled(iso.cfg) is False


# ── ls --names --remote + the shipped bash completion ───────────────────────
def test_rls_07_ls_names_remote_flag(iso):
    from cct import cli

    cfg = _seed(iso)
    buf = io.StringIO()
    assert fleet.ls_names(cfg, remote=True, out=buf) == 0
    assert buf.getvalue().split() == ["gpu-host-ops-manager", "other-dev"]
    js = io.StringIO()
    fleet.ls_names(cfg, as_json=True, remote=True, out=js)
    assert json.loads(js.getvalue()) == ["gpu-host-ops-manager", "other-dev"]
    import pytest

    from cct.errors import CctError

    with pytest.raises(CctError, match="--remote is a modifier of --names"):
        cli.cmd_ls(cfg, ["ls", "--remote"])


def test_rls_08_bash_completion_reads_cache_and_never_ssh(tmp_path):
    import os
    import subprocess

    from conftest import REPO

    script = os.path.join(REPO, "etc", "completion", "cct.bash")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    # the stub answers `cct ls --names --remote` from a file (no file = failure, rc 1); the
    # warm-refresh gate keeps the background refresh from landing before the stale read
    answer = tmp_path / "answer"
    gate = tmp_path / "refresh-gate"
    fake = bindir / "cct"
    fake.write_text(
        "#!/bin/sh\n"
        f"[ -e {tmp_path}/warm ] && while [ ! -e {gate} ]; do sleep 0.05; done\n"
        f"[ \"$*\" = 'ls --names --remote' ] && cat {answer}\n"
    )
    ssh = bindir / "ssh"
    ssh.write_text(f"#!/bin/sh\ntouch {tmp_path}/ssh-was-called\n")
    for f in (fake, ssh):
        f.chmod(0o755)
    (tmp_path / "map").mkdir()
    (tmp_path / "map" / "local-one.json").write_text("{}")
    env = {
        "PATH": f"{bindir}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "CCT_DIR": str(tmp_path / "cctdir"),
        "CCT_MAP_DIR": str(tmp_path / "map"),
        "TMUX_TMPDIR": str(tmp_path),
    }

    def complete(word):
        code = (
            f'source "{script}"; COMP_WORDS=(cct {word}); COMP_CWORD=1; _cct; '
            'printf "%s\\n" "${COMPREPLY[@]}"'
        )
        return subprocess.run(
            ["bash", "-c", code], env=env, capture_output=True, text=True, timeout=20, check=True
        ).stdout.split()

    cache = tmp_path / "cctdir" / "cache" / "remote-names"
    stamp = tmp_path / "cctdir" / "cache" / "remote-names.stamp"
    # a refresh that FAILS leaves nothing behind that looks fresh: the next TAB asks again
    assert complete("demo-b") == []
    assert not cache.exists()
    # COLD: the first TAB fills the cache inline, so another host's agent completes at once
    answer.write_text("demo-bot-manager\n")
    assert complete("demo-b") == ["demo-bot-manager"]
    assert cache.read_text().split() == ["demo-bot-manager"]
    assert complete("local") == ["local-one"]  # local mapping names still complete
    # WARM but old: this TAB serves the old copy, the refresh lands behind it
    (tmp_path / "warm").write_text("")
    answer.write_text("demo-bot-manager\nnew-remote\n")
    os.utime(stamp, (1, 1))
    assert complete("new-") == []
    gate.write_text("")
    subprocess.run(
        [
            "sh",
            "-c",
            f'for _ in $(seq 100); do grep -q new-remote "{cache}" && exit 0; sleep 0.1; done; '
            "exit 1",
        ],
        check=True,
    )
    assert complete("new-") == ["new-remote"]
    # the other name-taking verbs complete remote names too (`cct move NAME`)
    code = (
        f'source "{script}"; COMP_WORDS=(cct move new-); COMP_CWORD=2; _cct; '
        'printf "%s\\n" "${COMPREPLY[@]}"'
    )
    got = subprocess.run(["bash", "-c", code], env=env, capture_output=True, text=True, check=True)
    assert got.stdout.split() == ["new-remote"]
    assert not (tmp_path / "ssh-was-called").exists()


def test_rls_09_open_failure_is_empty(iso, monkeypatch):
    cfg = _seed(iso)
    monkeypatch.setattr(db, "open_local", lambda c: (_ for _ in ()).throw(OSError("gone")))
    assert remotels.remote_agents(cfg) == []


def test_rls_10_batch_loader_reads_local_rows_in_one_pass_and_falls_back(iso, monkeypatch):
    from cct import mapping
    from cct.errors import CctError

    cfg = _seed(iso)
    _remote_mapping(cfg, "zeta", "c8", "me", cwd="/z")
    _remote_mapping(cfg, "alpha", "c9", "me", cwd="/a")
    got = dbmappings.load_all(cfg)
    assert list(got) == ["alpha", "zeta"] and got["zeta"]["cwd"] == "/z"
    assert dbmappings.load_all(cfg, archived=True) == {}
    assert set(mapping.load_all_listing(cfg)) == {"alpha", "zeta"}
    monkeypatch.setattr(
        dbmappings, "load_all", lambda *a, **k: (_ for _ in ()).throw(CctError("newer"))
    )
    assert set(mapping.load_all_listing(cfg)) == {"alpha", "zeta"}  # per-name degrade
    assert mapping.load_all_listing(cfg, archived=True) == {}
