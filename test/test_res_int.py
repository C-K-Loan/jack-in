"""RES section, [I] tier — real binary + isolated tmux + dummy engine."""

import os

import pytest
from conftest import wait_for

pytestmark = pytest.mark.integration


def test_res_04_live_dev_attaches_role_preemption_dead(iso):
    # #50-B D2: `cct dev` with a LIVE session named 'dev' -> that session
    # (grandfather, tmux authoritative); with NO live 'dev' -> refusal + hint.
    myapp_cwd = iso.repo("myapp")
    iso.raw_session("dev", allow_unprefixed=True)
    r = iso.run("dev", "--detach", cwd=myapp_cwd, check=0)
    assert "live" in r.stderr
    assert iso.live_sessions() == ["dev"]  # nothing spawned
    assert not os.path.isfile(iso.mapping_path(iso.name("myapp") + "-dev"))
    assert not os.path.isfile(iso.mapping_path("dev"))
    iso.tmux("kill-session", "-t", "=dev")
    r = iso.run("dev", "--detach", cwd=myapp_cwd)
    assert r.returncode == 2
    assert "role word" in r.stderr and "cct <project> dev" in r.stderr
    assert iso.live_sessions() == []  # refused = nothing created


def test_res_05_live_name_attaches_no_second_session(iso):
    name = iso.name("myapp-dev")
    iso.run(name, "--detach", check=0)
    iso.wait_ready(name)
    before = iso.live_sessions()
    r = iso.run(name, "--detach", check=0)
    assert "live" in r.stderr
    assert iso.live_sessions() == before  # exactly one, same session


def test_res_06_dormant_mapping_uuid_wins_over_title_decoy(iso):
    name = iso.name("resume-me")
    repo = iso.repo("resume-repo")
    uuid, _ = iso.seed_transcript(repo)  # no title
    iso.seed_transcript(repo, title=name)  # decoy shares the NAME as title
    iso.write_mapping(name, uuid=uuid, cwd=repo)
    iso.run(name, "--detach", check=0)
    launch = wait_for(lambda: iso.launch_or_none(uuid), desc="dummy resume launch")
    assert launch["resumed"] is True and launch["sid"] == uuid


def test_res_07_dormant_no_mapping_unique_title_resumes(iso):
    name = iso.name("titled")
    repo = iso.repo("titled-repo")
    uuid, _ = iso.seed_transcript(repo, title=name)
    iso.run(name, "--detach", check=0)
    launch = wait_for(lambda: iso.launch_or_none(uuid), desc="dummy resume launch")
    assert launch["resumed"] is True and launch["sid"] == uuid


def test_res_08_ambiguous_title_refuses(iso):
    name = iso.name("twins")
    repo = iso.repo("twins-repo")
    iso.seed_transcript(repo, title=name)
    iso.seed_transcript(repo, title=name)
    r = iso.run(name, "--detach")
    assert r.returncode != 0
    assert "AMBIGUOUS" in r.stderr or "refusing" in r.stderr.lower()
    assert iso.live_sessions() == []
    assert not os.path.isfile(iso.mapping_path(name))


def test_res_09_mapping_uuid_fallback_when_rename_never_landed(iso):
    name = iso.name("untitled")
    repo = iso.repo("untitled-repo")
    uuid, _ = iso.seed_transcript(repo)  # transcript, NO customTitle
    iso.write_mapping(name, uuid=uuid, cwd=repo)
    iso.run(name, "--detach", check=0)
    launch = wait_for(lambda: iso.launch_or_none(uuid), desc="dummy resume launch")
    assert launch["resumed"] is True and launch["sid"] == uuid


def test_res_26_full_precedence_lookup_then_verbatim(iso):
    # #50-B D2 precedence: live -> record-resume -> broken-record ERROR ->
    # verbatim create (repo name = hint, never synthesis).
    name = iso.name("x")
    repo_of_name = iso.repo("x")  # ~Agent/<name> repo
    uuid, _ = iso.seed_transcript(repo_of_name)
    iso.write_mapping(name, uuid=uuid, cwd=repo_of_name)
    iso.raw_session(name)  # live wins first

    r = iso.run(name, "--detach", check=0)  # 1) live -> attach
    assert "live" in r.stderr
    assert iso.live_sessions() == [name]

    iso.tmux("kill-session", "-t", "=" + name)  # 2) record -> resume its uuid
    iso.run(name, "--detach", check=0)
    launch = wait_for(lambda: iso.launch_or_none(uuid), desc="resume launch")
    assert launch["resumed"] is True and launch["sid"] == uuid
    iso.tmux("kill-session", "-t", "=" + name)

    import shutil

    # 3) BROKEN record (transcript wiped) -> explicit fork-guard ERROR naming
    # the record; NOTHING is created — the old ladder silently spawned x-dev here.
    shutil.rmtree(iso.projects_dir)
    os.makedirs(iso.projects_dir)
    r = iso.run(name, "--detach")
    assert r.returncode != 0
    assert "BROKEN" in r.stderr and "--new" in r.stderr
    assert iso.live_sessions() == []
    assert not os.path.isfile(iso.mapping_path(name + "-dev"))

    # 4) no identity at all -> VERBATIM create; the repo name is a HINT line
    os.unlink(iso.mapping_path(name))
    shutil.rmtree(iso.ids_dir(), ignore_errors=True)  # clear BOTH identity surfaces
    r = iso.run(name, "--detach", check=0)
    assert "did you mean" in r.stderr.lower()  # repo hint, not a block
    assert os.path.isfile(iso.mapping_path(name))
    assert not os.path.isfile(iso.mapping_path(name + "-dev"))
    m = iso.read_mapping(name)
    assert m["uuid"] != uuid  # genuinely fresh, no fork


def test_res_28_headless_autodetach_and_guard_fixture(iso):
    # #48 acceptance fixtures verbatim (namespaced per harness §0):
    # live x-apply-1; headless `cct x-apply-2` -> rc 2 + suggestion;
    # with --new -> rc 0 + 'up (detached)'.
    a1 = iso.name("x-apply-1")
    iso.run(a1, "--new", check=0)  # headless spawn: --detach implied, rc 0
    assert a1 in iso.live_sessions()
    # headless ATTACH path: rc 0 + positive confirmation, no wedged attach
    r = iso.run(a1, check=0)
    assert "live" in r.stderr and "implying --detach" in r.stderr
    # headless near-miss spawn: rc 2 + suggestion on stderr, nothing created
    a2 = iso.name("x-apply-2")
    r = iso.run(a2)
    assert r.returncode == 2
    assert "Did you mean" in r.stderr and a1 in r.stderr
    assert a2 not in iso.live_sessions()
    # --new override: spawns headless with the positive confirmation
    r = iso.run(a2, "--new", check=0)
    assert "up (detached)" in r.stderr
    assert a2 in iso.live_sessions()
