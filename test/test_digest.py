"""cct-11 — `cct digest`: the one-page daily state of the world, built from the real stores."""

import dataclasses
import io
import json
import os
import time

import pytest
from test_db import _primary_env
from test_dbreports import _import_op, _report

from cct import cli, db, digest, errors, items, status
from cct.config import Config
from cct.errors import CctError
from cct.resolve import World


def _ts(offset=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + offset))


def _gh(tmp_path, body, rc=0):
    """A fake `gh` that prints `body` (a JSON-able object or raw text) and exits rc."""
    f = tmp_path / "gh"
    raw = body if isinstance(body, str) else json.dumps(body)
    (tmp_path / "gh.out").write_text(raw)
    f.write_text(f"#!/bin/sh\ncat {tmp_path}/gh.out\nexit {rc}\n")
    f.chmod(0o755)
    return str(f)


def _cfg(iso, tmp_path, gh=None, **env):
    return dataclasses.replace(
        iso.cfg,
        env={
            **iso.cfg.env,
            "CCT_GH": gh or _gh(tmp_path, []),
            "XDG_CONFIG_HOME": str(tmp_path / "x"),
            "CCT_DIGEST_REPOS": "owner/repo",  # no repo is configured by default
            **env,
        },
    )


def _seed_files(iso, cfg):
    os.makedirs(cfg.fleet_report_dir, exist_ok=True)
    rep = {
        "v": 1,
        "fleet": "alpha",
        "manager": "alpha-manager",
        "host": "h",
        "ts": _ts(),
        "cooking": "wiring — the $5 thing",
        "roadmap": [
            {"item": "shipped one", "state": "done", "since": _ts(-3600)},
            {"item": "shipped long ago", "state": "done", "since": "2020-01-01"},
            {"item": "done no date", "state": "done"},
            {"item": "building two", "state": "active"},
            {"item": "later", "state": "queued"},
        ],
        "lanes": [{"lane": "dev", "agents": ["a"], "doing": "tests"}],
        "needs_human": [
            {"item": "pick a name", "since": _ts(-3 * 86400)},
            {"item": "no age"},
            {"item": "odd age", "since": "garbage"},
        ],
    }
    with open(os.path.join(cfg.fleet_report_dir, "alpha.json"), "w") as fh:
        json.dump(rep, fh)
    os.makedirs(cfg.task_dir, exist_ok=True)
    rows = [
        {
            "id": "t-1",
            "title": "done thing",
            "status": "done",
            "closed_at": _ts(-60),
            "fleet": "alpha",
        },
        {"id": "t-2", "title": "old done", "status": "done", "closed_at": "2019-01-01T00:00:00Z"},
        {"id": "t-3", "title": "moving", "status": "in_progress", "project": "proj"},
        {"id": "t-4", "title": "idle", "status": "todo", "project": "proj"},
    ]
    rows = [{**r, "project": r.get("project", "proj"), "num": i + 1} for i, r in enumerate(rows)]
    with open(os.path.join(cfg.task_dir, "proj.json"), "w") as fh:
        json.dump({"v": 1, "project": "proj", "next": 5, "tasks": rows}, fh)
    os.makedirs(cfg.status_dir, exist_ok=True)
    for name, task, at in (
        (iso.name("ag1"), "cooking the $ thing", _ts()),
        ("ag2", "", _ts()),
        ("ag3", "stale", "2019-01-01T00:00:00Z"),
        ("", "x", _ts()),
    ):
        with open(os.path.join(cfg.status_dir, f"{name or 'anon'}.json"), "w") as fh:
            json.dump({"session_name": name, "task": task, "updated_at": at}, fh)
    iso.write_mapping(iso.name("ag1"), fleet="alpha")
    os.makedirs(items.items_dir(cfg), exist_ok=True)
    for i, (kind, who, fleet) in enumerate(
        (
            ("q", "bob", "alpha"),
            ("fyi", "bob", "alpha"),
            ("review", "cct-digest", ""),
            ("hard", "eve", ""),
        )
    ):
        with open(os.path.join(items.items_dir(cfg), f"{kind}-{i}.json"), "w") as fh:
            json.dump(
                {
                    "id": f"{kind}-{i}",
                    "kind": kind,
                    "from": who,
                    "fleet": fleet,
                    "text": "why — now",
                    "status": "open",
                    "ts": _ts(-7200),
                },
                fh,
            )


def test_dg_01_page_has_done_flight_needs_and_obeys_the_adhd_rules(iso, tmp_path):
    prs = [
        {"number": 7, "title": "late", "mergedAt": _ts(-10)},
        {"number": 6, "title": "early — $9", "mergedAt": _ts(-100)},
        {"number": 1, "title": "ancient", "mergedAt": "2019-01-01T00:00:00Z"},
        {"number": 2, "title": "no stamp"},
    ]
    cfg = _cfg(iso, tmp_path, _gh(tmp_path, prs), CCT_DIGEST_REPOS="o/r, ,o/s")
    _seed_files(iso, cfg)
    text, counts = digest.build(cfg, time.time())
    assert "—" not in text and "$" not in text
    assert text.index("Early") < text.index("Late")  # oldest merge first
    assert "ancient" not in text and "no stamp" not in text
    assert text.count("- Late\n") == 4 and "#7" not in text  # one query per repo; no PR numbers
    assert "## alpha\n**NEEDS HUMAN**\n- pick a name (3d)" in text
    assert "- no age\n" in text and "- odd age\n" in text
    assert "Q from bob: why - now (2h)" in text and "HARD from eve" in text
    assert "REVIEW from cct-digest" not in text and "FYI" not in text
    assert "- Shipped one\n" in text and "long ago" not in text and "no date" not in text
    assert "roadmap: building two" in text and "later" not in text
    assert "lane dev: tests" in text and "cooking: wiring - the 5 thing" in text
    assert "- Done thing\n" in text and "old done" not in text
    assert "task t-3: moving [in_progress]" in text and "idle" not in text
    assert (
        "## proj" in text and f"{iso.name('ag1')}: cooking the  thing" in text and "ag2" not in text
    )
    assert "stale" not in text and "anon" not in text
    assert counts == {"done": 6, "flight": 5, "needs": 5}
    head = digest.top(text)
    assert "## alpha" not in head and "# Detail by fleet" not in head
    needs = head.split("## Needs you\n")[1].split("## Done")[0].splitlines()
    assert needs[0].startswith("- alpha: pick a name (3d)")  # oldest first
    assert "Q from bob" in needs[1] + needs[2] and "HARD from eve" in needs[1] + needs[2]
    assert needs[3:] == ["- alpha: no age", "- alpha: odd age"]  # unknown ages last
    assert "- alpha: Shipped one" in head and "- Early - 9" in head
    assert head.index("alpha: Shipped") < head.index("Early")  # fleet rows before PRs
    flight = head.split("## In flight\n")[1].splitlines()
    assert flight[0] == "- alpha: cooking: wiring - the 5 thing (+3 more)"


def test_dg_02_long_lists_end_in_plus_n_more_and_empty_fleets_vanish(iso, tmp_path):
    cfg = _cfg(iso, tmp_path)
    os.makedirs(cfg.fleet_report_dir)
    big = {
        "v": 1,
        "fleet": "big",
        "manager": "m",
        "host": "h",
        "ts": _ts(),
        "needs_human": [{"item": f"n{i:02d}"} for i in range(11)],
        "roadmap": [{"item": f"w{i}", "state": "done", "since": _ts()} for i in range(10)],
    }
    empty = {"v": 1, "fleet": "quiet", "manager": "m", "host": "h", "ts": _ts()}
    for n, r in (("big", big), ("quiet", empty)):
        with open(os.path.join(cfg.fleet_report_dir, f"{n}.json"), "w") as fh:
            json.dump(r, fh)
    with open(os.path.join(cfg.fleet_report_dir, "aaa.json"), "w") as fh:
        json.dump(
            {
                **empty,
                "fleet": "aaa",
                "cooking": "c",
                "roadmap": [{"item": f"r{i}", "state": "active"} for i in range(6)],
            },
            fh,
        )
    open(os.path.join(cfg.fleet_report_dir, "notes.txt"), "w").close()
    (open(os.path.join(cfg.fleet_report_dir, "junk.json"), "w")).write("[1]")
    text, _ = digest.build(cfg, time.time())
    detail = text.split(digest.DIVIDER)[1]
    assert "- n07\n- +3 more" in detail and "n08" not in detail
    assert text.index("## big") < text.index("## aaa")  # most asks first, then by name
    assert "- roadmap: r2\n- +3 more" in text and "r3" not in text  # in flight shows 4
    head = digest.top(text)
    assert "- big: n09" in head and "n10" not in head  # top block: 10 asks
    assert "- big: W7" in head and "w8" not in head  # top block: 8 wins
    assert "- aaa: cooking: c (+6 more)" in head
    assert len(head.splitlines()) <= 30
    assert "## quiet" not in text and "## junk" not in text


@pytest.mark.parametrize(
    ("gh", "rc"),
    [("not json", 0), ({"no": "list"}, 0), ([], 1), ("/nonexistent/gh", None)],
)
def test_dg_03_gh_trouble_is_said_not_hidden(iso, tmp_path, gh, rc):
    path = gh if rc is None else _gh(tmp_path, gh, rc)
    cfg = _cfg(iso, tmp_path, path)
    text, _ = digest.build(cfg, time.time())
    assert "- not checked (gh gave no answer)" in text


def test_dg_04_no_prs_means_no_prs_section(iso, tmp_path):
    text, counts = digest.build(_cfg(iso, tmp_path), time.time(), hours=1)
    assert "Merged PRs" not in text and counts == {"done": 0, "flight": 0, "needs": 0}
    assert text.startswith("# Digest ") and "Last 1h" in text


def test_dg_05_db_stores_feed_the_page(iso, monkeypatch):
    iso.env["CCT_DB_STORES"] = "orgs,fleet_reports,agent_status"
    cfg = Config.from_env({**_primary_env(iso), "CCT_GH": "/nonexistent/gh"})
    db.init(cfg)
    rep = {
        **_report("dbf"),
        "ts": _ts(),
        "needs_human": [{"item": "from the db", "since": _ts(-7200)}],
    }
    db.apply(cfg, [_import_op(cfg, rep, fleet="dbf", body=json.dumps(rep))])
    agent = iso.name("dbagent")
    iso.write_mapping(agent, fleet="dbf")
    status.agent_status(cfg, World(cfg), "working", "r", name=agent, out=io.StringIO())
    status.set_task(cfg, World(cfg), "db task line", name=agent, out=io.StringIO())
    text, _ = digest.build(cfg, time.time())
    assert "- from the db (2h)" in text and f"{agent}: db task line" in text

    # a broken agent_status read must degrade to the files, not kill the digest
    def boom(_cfg):
        raise OSError("db gone")

    monkeypatch.setattr(digest.dbstatus, "records", boom)
    assert isinstance(digest._agent_records(cfg), list)


def test_dg_06_helpers(iso, tmp_path):
    assert digest._epoch("2026-02-30") is None and digest._epoch(5) is None
    assert digest._epoch("2026-11-18") == digest._epoch("2026-11-18T00:00:00Z")
    now = digest._epoch("2026-11-18T12:00:00Z")
    assert [
        digest._age(s, now)
        for s in (
            "2026-11-18T11:59:59Z",
            "2026-11-18T11:00:00Z",
            "2026-11-17T12:00:00Z",
            "2026-11-18T12:00:30Z",
            None,
        )
    ] == ["0m", "1h", "1d", "0m", ""]
    assert digest.clean("a" * 300).endswith("...") and len(digest.clean("a" * 300)) == 140
    cfg = _cfg(iso, tmp_path, CCT_DIGEST_TZ="Nowhere/Land")
    assert digest._tz(cfg) is digest.timezone.utc
    assert str(digest._tz(_cfg(iso, tmp_path))) == "Europe/Berlin"


def test_dg_07_write_and_post_only_the_top_block_once(iso, tmp_path):
    cfg = _cfg(iso, tmp_path)
    now = time.time()
    day = digest.write(cfg, now, "x\n").rsplit("/", 1)[1][:-3]
    page = f"# Digest {day}\n3 need you\n## Needs you\n- a\n{digest.DIVIDER}# Detail\n- deep\n"
    path = digest.write(cfg, now, page)
    assert path.startswith(os.path.join(cfg.cct_dir, "digests")) and open(path).read() == page
    first = digest.post(cfg, World(cfg), path)
    assert first and digest.post(cfg, World(cfg), path) is None  # once per day
    rec = items.load(cfg, first)
    assert rec["kind"] == "fyi" and rec["from"] == "cct-digest" and rec["artifacts"] == [path]
    assert rec["text"] == f"# Digest {day}\n3 need you\n## Needs you\n- a"
    assert digest.top("no divider\n") == "no divider\n"


def test_dg_08_cli_writes_prints_posts_and_refuses_bad_input(iso, tmp_path, capsys):
    cfg = _cfg(iso, tmp_path)
    assert cli.cmd_digest(cfg, ["--post"]) == 0
    out = capsys.readouterr()
    assert out.out.startswith("# Digest ") and "cct digest: wrote " in out.err
    assert os.listdir(os.path.join(cfg.cct_dir, "digests")) and items.rows(cfg, name="cct-digest")
    assert cli.cmd_digest(cfg, ["--quiet", "--hours", "48"]) == 0
    assert capsys.readouterr().out == ""
    for bad, why in (
        (["--hours", "0"], "--hours takes"),
        (["--hours", "x"], "--hours takes"),
        (["--hours", "721"], "--hours takes"),
        (["--hours", "٣"], "--hours takes"),
        (["stray"], "unexpected stray"),
        (["--timer", "maybe"], "--timer takes"),
    ):
        with pytest.raises(CctError, match=why):
            cli.cmd_digest(cfg, bad)


def test_dg_09_timer_units_install_and_remove(iso, tmp_path):
    log = tmp_path / "sysctl.log"
    ctl = tmp_path / "fakectl"
    ctl.write_text(f'#!/bin/sh\necho "$@" >> {log}\n[ -f {tmp_path}/fail ] && exit 1\nexit 0\n')
    ctl.chmod(0o755)
    cfg = _cfg(iso, tmp_path, CCT_SYSTEMCTL=str(ctl), CCT_DIR=iso.cfg.cct_dir)
    assert cli.cmd_digest(cfg, ["--timer", "on"]) == 0
    d = tmp_path / "x" / "systemd" / "user"
    service, timer = (d / digest.SERVICE).read_text(), (d / digest.TIMER).read_text()
    assert "digest --post --quiet" in service and f"Environment=CCT_DIR={cfg.cct_dir}" in service
    assert "OnCalendar=*-*-* 13:30:00 Europe/Berlin" in timer and "Persistent=true" in timer
    assert "--user enable --now cct-digest.timer" in log.read_text()
    assert cli.cmd_digest(cfg, ["--timer", "off"]) == 0
    assert not (d / digest.TIMER).exists()
    (tmp_path / "fail").write_text("")
    assert cli.cmd_digest(cfg, ["--timer", "on"]) == errors.EXIT_FAILED
    plain = dataclasses.replace(cfg, env={"XDG_CONFIG_HOME": str(tmp_path / "x")})
    assert "Environment=" not in digest.unit_texts(plain)[0]


def test_dg_10_the_real_cli_runs_end_to_end(iso, tmp_path):
    r = iso.run("digest", "--quiet", env={"CCT_GH": "/nonexistent/gh"}, check=0)
    assert r.returncode == 0 and r.stdout == ""
    assert os.listdir(os.path.join(iso.cct_dir, "digests"))
    assert "digest" in iso.run("--help", check=0).stdout


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("burn: incremental parsers for logs. More text", "Incremental parsers for logs"),
        ("fix(send): retry once (cct-39)", "Retry once"),
        ("PR cct-clean #207: digest: show plain words", "Show plain words"),
        ("task t-12: ship it", "Ship it"),
        ("no prefix here", "No prefix here"),
        ("", ""),
        (None, ""),
        ("#12 only", "Only"),
    ],
)
def test_dg_11_plain_language(raw, want):
    assert digest.plain(raw) == want


def test_dg_06_no_repo_configured_means_no_github_section(iso, tmp_path):
    cfg = _cfg(iso, tmp_path, CCT_DIGEST_REPOS="")
    assert digest.merged_prs(cfg, time.time()) == []
