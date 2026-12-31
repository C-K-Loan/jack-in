"""TSK — the cct-native task and project store (#65): `cct task`, `cct project`, the one-time
import, and the `task:` ref in `set-task`.

One file per project under <cct_dir>/tasks/, projects.json beside it; ids `<project>-<num>`.
The scope rule the older client had (bare id = the caller's project; another project's id
needs --project) is kept, now against the local store.
"""

from __future__ import annotations

import json
import os

import pytest

from cct import tasks
from cct.errors import EXIT_USAGE, CctError
from cct.resolve import World


def _tasker(iso, suffix="tasker", project=None):
    name = iso.name(suffix)
    iso.write_mapping(name, uuid=f"u-{suffix}", project=project or iso.name("proj"))
    return name, project or iso.name("proj")


def _ids(iso, *argv):
    """The ids `cct task ls <argv> --json` prints."""
    return [t["id"] for t in json.loads(iso.run("task", "ls", *argv, "--json", check=0).stdout)]


def test_tsk_01_add_scopes_to_the_callers_project_and_numbers_per_project(iso):
    name, proj = _tasker(iso)
    a = iso.run("task", "add", "first thing", "--name", name, check=0).stdout.strip()
    b = iso.run(
        "task", "add", "second", "--priority", "high", "--assign", "worker", "--role", "dev",
        "--ref", "github:o/r#1", "--desc", "details", "--depends", "1", "--name", name, "--json",
        check=0,
    )  # fmt: skip
    rec = json.loads(b.stdout)
    assert a == f"{proj}-1" and rec["id"] == f"{proj}-2" and rec["num"] == 2
    assert (rec["status"], rec["priority"], rec["assigned_to"]) == ("todo", "high", "worker")
    assert (rec["role_for"], rec["ref"], rec["depends_on"]) == ("dev", "github:o/r#1", [1])
    assert (rec["description"], rec["created_by"], rec["source"]) == ("details", name, "cct")
    assert rec["history"] == [{"ts": rec["created_at"], "by": name, "status": "todo", "note": ""}]
    # another project counts from 1 again; --project overrides the mapping's
    other = iso.name("other")
    c = iso.run("task", "add", "elsewhere", "--project", other, "--name", name, check=0)
    assert c.stdout.strip() == f"{other}-1"
    files = sorted(f for f in os.listdir(iso.cfg.task_dir) if f.endswith(".json"))
    assert files == [f"{other}.json", f"{proj}.json"]
    # the file shape: v, project, next, tasks
    d = json.load(open(os.path.join(iso.cfg.task_dir, f"{proj}.json")))
    assert d["v"] == 1 and d["project"] == proj and d["next"] == 3 and len(d["tasks"]) == 2
    # refusals: empty title, over-long title, bad priority, no verb, valueless flag
    for argv, msg in (
        (["task", "add", "   ", "--name", name], "needs a title"),
        (["task", "add", "x" * 201, "--name", name], "limit 200"),
        (["task", "add", "t", "--priority", "urgent", "--name", name], "--priority must be"),
        (["task"], "usage"),
        (["task", "add", "t", "--name"], "usage"),
        (["task", "bogus"], "usage"),
        (["task", "add", "nobody"], "no project scope"),  # no identity, cwd = agent root
    ):
        r = iso.run(*argv, check=None)
        assert r.returncode == EXIT_USAGE and msg in r.stderr, (argv, r.stderr)


def test_tsk_02_status_moves_with_history_and_a_bare_id_is_scoped(iso):
    name, proj = _tasker(iso)
    iso.run("task", "add", "move me", "--name", name, check=0)
    r = iso.run("task", "status", "1", "wip", "--note", "started", "--name", name, check=0)
    assert f"{proj}-1 -> in_progress" in r.stdout
    r = iso.run(
        "task", "status", f"{proj}-1", "ready-for-review", "--assign", "rev", "--name", name,
        "--json", check=0,
    )  # fmt: skip
    rec = json.loads(r.stdout)
    assert rec["status"] == "review" and rec["assigned_to"] == "rev" and rec["closed_at"] == ""
    assert [h["status"] for h in rec["history"]] == ["todo", "in_progress", "review"]
    assert rec["history"][1]["note"] == "started" and rec["history"][2]["by"] == name
    iso.run("task", "status", "1", "done", "--name", name, check=0)
    rec = tasks.show(iso.cfg, World(iso.cfg), "1", name=name)
    assert rec["status"] == "done" and rec["closed_at"]
    assert tasks.rows(iso.cfg, project=proj, open_only=True) == []
    # reopened: closed_at says CLOSED NOW, so it clears the moment the task is open again
    iso.run("task", "status", "1", "claimed", "--name", name, check=0)
    rec = tasks.show(iso.cfg, World(iso.cfg), "1", name=name)
    assert rec["status"] == "claimed" and rec["closed_at"] == ""
    assert [t["id"] for t in tasks.rows(iso.cfg, project=proj, open_only=True)] == [f"{proj}-1"]
    for argv, msg in (
        (["task", "status", "9", "done", "--name", name], "no task"),
        (["task", "status", "1", "frobnicate", "--name", name], "unknown status"),
        (["task", "status", "not an id", "done", "--name", name], "bad id"),
        (["task", "status", "1", "--name", name], "usage"),
    ):
        r = iso.run(*argv, check=None)
        assert r.returncode == EXIT_USAGE and msg in r.stderr, (argv, r.stderr)


def test_tsk_03_another_projects_id_is_refused_unless_project_is_passed(iso):
    name, proj = _tasker(iso)
    other = iso.name("elsewhere")
    iso.run("task", "add", "theirs", "--project", other, "--name", name, check=0)
    r = iso.run("task", "status", f"{other}-1", "done", "--name", name, check=None)
    assert r.returncode == EXIT_USAGE and f"belongs to project '{other}'" in r.stderr
    assert f"--project {other}" in r.stderr
    assert tasks.show(iso.cfg, World(iso.cfg), f"{other}-1", name=name)["status"] == "todo"
    iso.run("task", "status", f"{other}-1", "done", "--project", other, "--name", name, check=0)
    assert tasks.show(iso.cfg, World(iso.cfg), "1", project=other, name=name)["status"] == "done"
    # the scope ladder: --project > mapping project > cwd
    assert tasks.scope(iso.cfg, World(iso.cfg), name) == proj
    assert tasks.scope(iso.cfg, World(iso.cfg), name, "x-y") == "x-y"
    with pytest.raises(CctError, match="--project value"):
        tasks.scope(iso.cfg, World(iso.cfg), name, "Bad Name")
    nomap = iso.name("nomap")
    iso.write_mapping(nomap, uuid="u-nomap")  # no project on the mapping -> the cwd decides
    with pytest.raises(CctError, match="no project scope"):
        tasks.scope(iso.cfg, World(iso.cfg), nomap)


def test_tsk_04_ls_and_show_filter_and_render(iso):
    name, proj = _tasker(iso)
    for title, prio in (("a", "low"), ("b", "critical"), ("c", "medium")):
        iso.run("task", "add", title, "--priority", prio, "--name", name, check=0)
    iso.run("task", "status", "2", "done", "--name", name, check=0)
    iso.run("task", "status", "3", "claimed", "--assign", "me", "--name", name, check=0)
    out = iso.run("task", "ls", "--name", name, check=0).stdout
    assert f"{proj}-1" in out and "critical" in out and "@me" in out
    assert _ids(iso, "--open", "--name", name) == [f"{proj}-1", f"{proj}-3"]
    assert _ids(iso, "--status", "done", "--name", name) == [f"{proj}-2"]
    assert _ids(iso, "--assigned", "me", "--name", name) == [f"{proj}-3"]
    other = iso.name("o2")
    iso.run("task", "add", "elsewhere", "--project", other, "--name", name, check=0)
    assert len(_ids(iso, "--all")) == 4 and _ids(iso, "--project", other) == [f"{other}-1"]
    r = iso.run("task", "ls", "--project", iso.name("empty"), check=0)
    assert "cct task: none" in r.stdout
    shown = json.loads(iso.run("task", "show", f"{proj}-3", "--json", check=0).stdout)
    assert shown["title"] == "c"
    assert "claimed" in iso.run("task", "show", "3", "--name", name, check=0).stdout
    assert iso.run("task", "show", "7", "--name", name, check=None).returncode == EXIT_USAGE
    assert tasks.rows(iso.cfg, status="done") and tasks.render([]) == ""
    # a corrupt project file reads as empty, never a crash
    with open(os.path.join(iso.cfg.task_dir, f"{other}.json"), "w") as fh:
        fh.write("[]")
    assert tasks.rows(iso.cfg, project=other) == []
    assert tasks.title(iso.cfg, f"{other}-1") == "" and tasks.title(iso.cfg, "junk") == ""
    assert tasks.title(iso.cfg, f"{proj}-1") == "a" and tasks.title(iso.cfg, "Bad Name-1") == ""
    # a junk entry inside an otherwise good file is skipped; a missing store dir is empty
    junk = iso.name("junk")
    with open(os.path.join(iso.cfg.task_dir, f"{junk}.json"), "w") as fh:
        json.dump({"v": 1, "project": junk, "next": 2, "tasks": [5, {"no": "id"}]}, fh)
    assert tasks.rows(iso.cfg, project=junk) == []
    gone = iso.cfg.__class__(**{**iso.cfg.__dict__, "task_dir": os.path.join(iso.state_dir, "no")})
    assert tasks.rows(gone) == []
    r = iso.run("task", "show", "Bad Name-1", check=None)
    assert r.returncode == EXIT_USAGE and "task id project" in r.stderr
    with pytest.raises(CctError, match="unknown status"):
        tasks.rows(iso.cfg, status="soon")


def test_tsk_05_project_register_merges_and_ls_show_read_back(iso):
    name, proj = _tasker(iso)
    r = iso.run(
        "project", "register", "--project", proj, "--fleet", "fl", "--tier", "tier2_dev",
        "--review-target", "rev", "--path", "/tmp/p", "--org", "ORG-X", "--display-name", "Proj",
        "--name", name, "--json", check=0,
    )  # fmt: skip
    rec = json.loads(r.stdout)
    assert rec["name"] == proj and rec["fleet"] == "fl" and rec["tier"] == "tier2_dev"
    assert rec["review_target"] == "rev" and rec["path"] == "/tmp/p" and rec["org"] == "ORG-X"
    assert (rec["display_name"], rec["registered_by"], rec["source"]) == ("Proj", name, "cct")
    assert rec["status"] == "active" and rec["created_at"] == rec["updated_at"]
    # a bare re-register keeps every prior value; a new value wins
    iso.run("project", "register", "--project", proj, "--org", "ORG-H", check=0)
    rec2 = tasks.project_show(iso.cfg, proj)
    assert (rec2["fleet"], rec2["org"], rec2["created_at"]) == ("fl", "ORG-H", rec["created_at"])
    # defaults for a fresh project: tier1_bare, path under the agent root, display = name
    other = iso.name("fresh")
    iso.run("project", "register", "--project", other, check=0)
    fresh = tasks.project_show(iso.cfg, other)
    assert fresh["tier"] == "tier1_bare" and fresh["path"].endswith("/" + other)
    assert fresh["display_name"] == other and fresh["registered_by"] == ""
    out = iso.run("project", "ls", check=0).stdout
    assert proj in out and "fl" in out and other in out
    listed = json.loads(iso.run("project", "ls", "--json", check=0).stdout)
    assert [p["name"] for p in listed] == sorted([proj, other])
    assert json.loads(iso.run("project", "show", proj, "--json", check=0).stdout)["org"] == "ORG-H"
    for argv, msg in (
        (["project", "register"], "usage"),
        (["project", "register", "--project", proj, "--tier", "gold"], "--tier must be"),
        (["project", "register", "--project", proj, "--path", "rel"], "must be absolute"),
        (["project", "register", "--project", "Bad Name"], "--project value"),
        (["project", "show", iso.name("nope")], "no project"),
        (["project", "nope"], "usage"),
    ):
        r = iso.run(*argv, check=None)
        assert r.returncode == EXIT_USAGE and msg in r.stderr, (argv, r.stderr)
    with open(iso.cfg.projects_file, "w") as fh:
        fh.write("{bad")
    assert tasks.project_ls(iso.cfg) == []


def test_tsk_07_set_task_takes_a_task_ref_and_shows_the_stores_title(iso):
    name, proj = _tasker(iso)
    iso.run("task", "add", "the real title", "--name", name, check=0)
    iso.run("set-task", "--ref", f"task:{proj}-1", "--name", name, check=0)
    shown = iso.run("set-task", "--name", name, check=0).stdout
    assert "the real title" in shown and "task:" in shown
    iso.run("set-task", "--ref", f"task:{proj}-99", "--name", name, check=0)
    assert f"task:{proj}-99" in iso.run("set-task", "--name", name, check=0).stdout  # no title
    r = iso.run("set-task", "--ref", "file:x.md", "--name", name, check=None)
    assert r.returncode == EXIT_USAGE and "only --ref task:<id> / tracker:<id>" in r.stderr


def test_tsk_06_imported_rows_stay_as_they_are_and_the_import_is_gone(iso):
    name, proj = _tasker(iso)
    old = {
        "v": 1, "id": f"{proj}-781", "num": 781, "project": proj, "title": "from before",
        "status": "review", "priority": "high", "ref": "oldtracker:4120", "source": "oldtracker",
        "history": [{"ts": "t1", "by": "oldtracker-import", "status": "todo", "note": ""}],
    }  # fmt: skip
    path = tasks._project_path(iso.cfg, proj)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        json.dump({"v": 1, "project": proj, "next": 782, "tasks": [old]}, fh)
    for argv in (["import", "/x.sqlite"], ["import", "/x.sqlite", "--dry-run"]):
        r = iso.run("task", *argv, "--name", name, check=None)
        assert (r.returncode, "usage" in r.stderr) == (EXIT_USAGE, True)
    assert iso.run("task", "add", "new", "--name", name, check=0).stdout.strip() == f"{proj}-782"
    assert tasks.rows(iso.cfg, project=proj)[0].items() >= old.items()
    iso.run("task", "status", "781", "done", "--name", name, check=0)
    (done,) = [t for t in tasks.rows(iso.cfg, project=proj) if t["num"] == 781]
    assert (done["status"], done["ref"], done["source"]) == ("done", old["ref"], old["source"])
