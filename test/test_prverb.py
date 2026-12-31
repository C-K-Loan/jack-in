"""`cct pr open|ready|status` and the PR cell of task rows, on a fake gh and a throwaway repo."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from cct import cli, prverb, tasks
from cct.config import Config
from cct.errors import CctError

URL = "https://github.com/acme/widgets/pull/12"
GH = """#!{python}
import json, os, sys, time
d = {dir!r}
with open(os.path.join(d, "calls"), "a") as fh:
    fh.write(json.dumps({{"argv": sys.argv[1:], "gh_env": os.environ.get("GH_TOKEN", "")}}) + "\\n")
with open(os.path.join(d, "mode.json")) as fh:
    mode = json.load(fh)
verb = sys.argv[2]
if mode.get("sleep"):
    time.sleep(mode["sleep"])
if verb in mode.get("fail", []):
    sys.exit("boom " + os.environ.get("GH_TOKEN", ""))
if verb == "create":
    print(mode.get("created", {url!r}))
elif "-q" in sys.argv:
    print(mode.get("body", ""))
elif verb == "view":
    print(mode.get("view", json.dumps(
        {{"number": 12, "state": "OPEN", "isDraft": True, "url": {url!r}, "title": "Add it"}})))
"""


class Rig:
    def __init__(self, tmp_path, monkeypatch):
        self.dir = tmp_path
        self.repo = tmp_path / "repo"
        self.repo.mkdir()
        gh = tmp_path / "gh"
        gh.write_text(GH.format(python=sys.executable, dir=str(tmp_path), url=URL))
        gh.chmod(0o755)
        self.env = {"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "cct"), "CCT_GH": str(gh)}
        for k in ("GH_TOKEN", "GIT_DIR", "GIT_WORK_TREE"):
            monkeypatch.delenv(k, raising=False)
        monkeypatch.chdir(self.repo)
        self.git("init", "-q", "-b", "feat")
        self.git("commit", "-q", "--allow-empty", "-m", "Add it")
        self.body = tmp_path / "body.md"
        self.body.write_text("what and why\n")
        self.mode()

    def git(self, *args):
        who = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        r = subprocess.run(["git", *who, *args], check=True, capture_output=True, text=True)
        return r.stdout.strip()

    def mode(self, **kw):
        (self.dir / "mode.json").write_text(json.dumps(kw))

    def cfg(self, **env):
        return Config.from_env({**self.env, **env})

    def calls(self):
        p = self.dir / "calls"
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []

    def store(self):
        return json.loads((self.dir / "cct" / "pr-links.json").read_text())


@pytest.fixture
def rig(tmp_path, monkeypatch):
    return Rig(tmp_path, monkeypatch)


def _refused(fn, text):
    with pytest.raises(CctError) as e:
        fn()
    assert text in str(e.value)


def test_open_is_a_draft_of_the_current_branch_and_links_the_task(rig):
    assert prverb.open_pr(rig.cfg(), body_file=str(rig.body), task="demo-1") == URL
    argv = rig.calls()[-1]["argv"]
    assert argv[:4] == ["pr", "create", "--head", "feat"]
    assert argv[argv.index("--title") + 1] == "Add it"
    assert "--draft" in argv and "--base" not in argv
    assert rig.store()["links"] == {"demo-1": "acme/widgets#12"}
    assert rig.store()["prs"]["acme/widgets#12"]["state"] == "draft"


def test_open_ready_with_title_and_base(rig):
    prverb.open_pr(rig.cfg(), "feat", body_file=str(rig.body), title="T", base="main", draft=False)
    argv = rig.calls()[-1]["argv"]
    assert "--draft" not in argv and argv[-2:] == ["--base", "main"]
    assert rig.store()["prs"]["acme/widgets#12"]["state"] == "open"
    assert rig.store()["links"] == {}


def test_open_refusals(rig):
    cfg, body = rig.cfg(), str(rig.body)
    _refused(lambda: prverb.open_pr(cfg, body_file=str(rig.dir / "none")), "cannot read")
    _refused(lambda: prverb.open_pr(cfg, "nosuch", body_file=body), "pass --title")
    _refused(lambda: prverb.open_pr(cfg, "-x", body_file=body), "no branch")
    rig.body.write_text("  \n")
    _refused(lambda: prverb.open_pr(cfg, body_file=body), "is empty")
    assert rig.calls() == []
    rig.body.write_text("x")
    rig.mode(fail=["create"])
    _refused(lambda: prverb.open_pr(cfg, body_file=body), "gh pr create failed: boom")
    rig.git("checkout", "-q", "--detach")
    _refused(lambda: prverb.open_pr(cfg, body_file=body), "no branch")


def test_open_without_a_url_in_the_answer_links_nothing(rig, capsys):
    rig.mode(created="done")
    assert prverb.open_pr(rig.cfg(), body_file=str(rig.body), task="demo-1") == "done"
    assert "not linked" in capsys.readouterr().err
    assert not (rig.dir / "cct" / "pr-links.json").exists()


def test_prepush_line_of_the_head_is_required_where_the_repo_has_prepush(rig):
    makefile = rig.repo / "Makefile"
    makefile.write_text("test:\n\ttrue\n")
    prverb.open_pr(rig.cfg(), body_file=str(rig.body))
    makefile.write_text("prepush:  ## check\n\ttrue\n")
    sha = rig.git("rev-parse", "HEAD")
    rig.body.write_text("prepush: GREEN " + "0" * 40)
    _refused(lambda: prverb.open_pr(rig.cfg(), body_file=str(rig.body)), "GREEN " + sha)
    _refused(lambda: prverb.open_pr(rig.cfg(), "nosuch", body_file=str(rig.body)), "<head sha>")
    rig.body.write_text(f"prepush: GREEN {sha} stamped in 40s\n")
    assert prverb.open_pr(rig.cfg(), body_file=str(rig.body)) == URL


def test_ready_checks_the_body_on_the_pr_or_updates_it(rig):
    (rig.repo / "Makefile").write_text("prepush:\n\ttrue\n")
    sha = rig.git("rev-parse", "HEAD")
    rig.mode(body="no line")
    _refused(lambda: prverb.ready(rig.cfg()), "run `make prepush`")
    assert [c["argv"][1] for c in rig.calls()] == ["view"]
    rig.mode(body=f"prepush: GREEN {sha} stamped in 3s")
    assert prverb.ready(rig.cfg()) == "feat"
    assert [c["argv"][1] for c in rig.calls()][1:] == ["view", "ready", "view"]
    rig.body.write_text(f"prepush: GREEN {sha}")
    rig.mode(view="not json")
    prverb.ready(rig.cfg(), "feat", body_file=str(rig.body))
    assert [c["argv"][1] for c in rig.calls()][4:] == ["edit", "ready", "view"]


def test_status_states_and_unreadable_answers(rig):
    row = prverb.status(rig.cfg(), task="demo-2")
    assert (row["number"], row["state"], row["title"]) == (12, "draft", "Add it")
    assert rig.store()["links"] == {"demo-2": "acme/widgets#12"}
    base = {"number": 12, "state": "MERGED", "url": URL}
    rig.mode(view=json.dumps(base))
    assert prverb.status(rig.cfg())["state"] == "merged"
    for bad in ({**base, "state": "ODD"}, {**base, "url": "https://example.invalid/x"}, {}):
        rig.mode(view=json.dumps(bad))
        _refused(lambda: prverb.status(rig.cfg()), "cannot read")
    rig.mode(fail=["view"])
    _refused(lambda: prverb.status(rig.cfg()), "gh pr view failed")


def test_token_file_goes_only_to_the_child_and_is_scrubbed(rig):
    tok = rig.dir / "tok"
    tok.write_text("tkn-synthetic\n")
    tok.chmod(0o600)
    cfg = rig.cfg(CCT_GH_TOKEN_FILE=str(tok))
    prverb.status(cfg)
    assert rig.calls()[-1]["gh_env"] == "tkn-synthetic"
    assert "GH_TOKEN" not in os.environ
    assert "tkn-synthetic" not in (rig.dir / "cct" / "pr-links.json").read_text()
    rig.mode(fail=["view"])
    with pytest.raises(CctError) as e:
        prverb.status(cfg)
    assert "boom ***" in str(e.value) and "tkn-synthetic" not in str(e.value)


def test_token_sources_that_give_nothing_refuse_without_calling_gh(rig):
    loose = rig.dir / "loose"
    loose.write_text("tkn-synthetic")
    loose.chmod(0o640)
    two = rig.dir / "two"
    two.write_text("two words")
    two.chmod(0o600)
    for env in (
        {"CCT_GH_TOKEN_FILE": str(rig.dir / "absent")},
        {"CCT_GH_TOKEN_FILE": str(rig.dir)},
        {"CCT_GH_TOKEN_FILE": str(loose)},
        {"CCT_GH_TOKEN_FILE": str(two)},
        {"CCT_GH_TOKEN_CMD": "'unclosed"},
        {"CCT_GH_TOKEN_CMD": "false"},
    ):
        _refused(lambda env=env: prverb.status(rig.cfg(**env)), "no usable token")
    assert rig.calls() == []
    prverb.status(rig.cfg(CCT_GH_TOKEN_CMD="echo from-cmd"))  # noqa: S106 -- a fake
    assert rig.calls()[-1]["gh_env"] == "from-cmd"


def test_a_hung_or_missing_gh_is_cut_off(rig, monkeypatch):
    monkeypatch.setattr(prverb, "LOOKUP_S", 0.3)
    rig.mode(sleep=30)
    _refused(lambda: prverb.status(rig.cfg(), "feat"), "within 0.3 s")
    _refused(lambda: prverb.status(rig.cfg(CCT_GH="/nonexistent/gh"), "feat"), "cannot run")


def _rows(*refs):
    return [{"id": f"demo-{i}", "ref": r} for i, r in enumerate(refs, 1)]


def test_rows_show_linked_and_ref_named_prs_and_cache_them(rig):
    rows = _rows("github:acme/widgets#12", URL, "", "tracker:7")
    out = prverb.annotate(rig.cfg(), rows)
    assert [r.get("pr", {}).get("state") for r in out] == ["draft", "draft", None, None]
    assert "pr" not in rows[0]
    assert [c["argv"][:5] for c in rig.calls()] == [["pr", "view", "12", "-R", "acme/widgets"]]
    prverb.annotate(rig.cfg(), rows)
    assert len(rig.calls()) == 1
    prverb.status(rig.cfg(), task="demo-3")
    assert prverb.annotate(rig.cfg(), rows)[2]["pr"]["url"] == URL


def test_a_failed_lookup_keeps_the_last_state_and_merged_is_final(rig, monkeypatch):
    rows = _rows("github:acme/widgets#12")
    rig.mode(fail=["view"])
    got = prverb.annotate(rig.cfg(), rows)[0]["pr"]
    assert got.pop("stale").startswith("stale since ")
    assert got == {"number": 12, "state": "", "url": ""}
    prverb.annotate(rig.cfg(), rows)
    assert len(rig.calls()) == 1
    monkeypatch.setattr(prverb, "TTL_S", 0.0)
    rig.mode(view=json.dumps({"number": 12, "state": "MERGED", "url": URL}))
    assert prverb.annotate(rig.cfg(), rows)[0]["pr"]["state"] == "merged"
    prverb.annotate(rig.cfg(), rows)
    assert len(rig.calls()) == 2


def test_lookups_are_capped_and_an_unwritable_store_is_not_fatal(rig, monkeypatch):
    monkeypatch.setattr(prverb, "LOOKUPS", 1)

    def refuse(*a, **k):
        raise OSError("read-only")

    monkeypatch.setattr(prverb, "write_json_atomic", refuse)
    out = prverb.annotate(rig.cfg(), _rows("github:a/b#1", "github:a/b#2"))
    assert len(rig.calls()) == 1
    assert ["pr" in r for r in out] == [True, False]


def test_render_shows_the_pr_cell():
    row = {"id": "d-1", "status": "todo", "priority": "low", "title": "t"}
    assert tasks.render([{**row, "pr": {"number": 3, "state": "open"}}]).endswith("t  PR #3 open")
    assert tasks.render([{**row, "pr": {"number": 3, "state": ""}}]).endswith("PR #3 ?")
    assert "PR #" not in tasks.render([row])


def test_cli_verbs_and_task_rows(rig, capsys):
    cfg = rig.cfg()

    def run(*argv):
        assert cli.cmd_pr(cfg, list(argv)) == 0
        return capsys.readouterr().out

    assert run("open", "--body-file", str(rig.body)).strip() == URL
    assert run("ready").strip() == "cct pr: feat marked ready"
    assert run("status", "feat").startswith(f"#12 draft  {URL}")
    assert json.loads(run("status", "--json"))["number"] == 12
    for argv in ([], ["open"], ["merge"], ["status", "a", "b"], ["status", "--nope"]):
        _refused(lambda argv=argv: cli.cmd_pr(cfg, argv), "usage: cct pr open")

    assert cli.cmd_task(cfg, ["add", "ship it", "--project", "demo"]) == 0
    run("status", "--task", "demo-1")
    assert cli.cmd_task(cfg, ["ls", "--project", "demo"]) == 0
    assert "PR #12 draft" in capsys.readouterr().out
    assert cli.cmd_task(cfg, ["show", "demo-1", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["pr"]["url"] == URL


def test_a_failed_refresh_keeps_the_old_stamp_and_says_since_when(rig, monkeypatch):
    rows = _rows("github:acme/widgets#12")
    prverb.annotate(rig.cfg(), rows)
    at = rig.store()["prs"]["acme/widgets#12"]["at"]
    monkeypatch.setattr(prverb, "TTL_S", 0.0)
    rig.mode(fail=["view"])
    tok = rig.dir / "tok"
    tok.write_text("tkn-synthetic\n")
    tok.chmod(0o400)  # stricter than 0600: accepted
    cfg = rig.cfg(CCT_GH_TOKEN_FILE=str(tok))
    for _ in range(2):
        (out,) = prverb.annotate(cfg, rows)
    row = rig.store()["prs"]["acme/widgets#12"]
    assert (row["at"], row["stale_since"], row["state"]) == (at, at, "draft")
    assert row["tried"] >= at
    assert out["pr"]["state"] == "draft" and out["pr"]["stale"].endswith(": boom ***")
    assert "tkn-synthetic" not in json.dumps(rig.store())
    line = tasks.render([{"id": "d", "status": "s", "priority": "p", **out}])
    assert "PR #12 draft (stale since " in line
    rig.mode()
    assert "stale" not in prverb.annotate(rig.cfg(), rows)[0]["pr"]


def test_the_stale_reason_carries_no_token_and_says_something(rig, monkeypatch):
    gh = prverb._Gh(rig.cfg())
    leak = "HTTP 401 https://u:pw@github.com ghp_Synthetic1 github_pat_Synthetic2\nmore"
    monkeypatch.setattr(gh, "run", lambda *a: (False, "", leak))
    assert gh.view(["1"]) == (None, "HTTP 401 https://***@github.com *** ***")
    monkeypatch.setattr(gh, "run", lambda *a: (False, "", ""))
    assert gh.view(["1"]) == (None, "gh failed")
    monkeypatch.setattr(gh, "run", lambda *a: (True, "junk", ""))
    assert gh.view(["1"]) == (None, "gh gave an answer cct cannot read")


def test_an_unreadable_store_is_never_written_over(rig, capsys):
    path = rig.dir / "cct" / "pr-links.json"
    path.parent.mkdir()
    path.write_text("{torn")
    prverb.status(rig.cfg(), task="demo-1")
    assert path.read_text() == "{torn" and "not updated" in capsys.readouterr().err


def test_a_bad_stored_link_falls_back_to_the_ref(rig):
    path = rig.dir / "cct" / "pr-links.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"links": {"demo-1": "junk"}}))
    out = prverb.annotate(rig.cfg(), _rows("github:acme/widgets#12"))
    assert out[0]["pr"]["state"] == "draft"


def test_a_grandchild_holding_the_pipes_does_not_block_the_cut_off():
    class Stuck:
        pid = 0

        def __init__(self):
            self.waits = []

        def communicate(self, timeout=None):
            self.waits.append(timeout)
            raise subprocess.TimeoutExpired("x", timeout)

    with pytest.MonkeyPatch.context() as m:
        stuck = Stuck()
        m.setattr(prverb.subprocess, "Popen", lambda *a, **k: stuck)
        m.setattr(prverb.os, "killpg", lambda pid, sig: None)
        assert prverb._run(["x"], 0.1) == (False, "", "x gave no answer within 0.1 s")
    assert stuck.waits == [0.1, 1.0]
