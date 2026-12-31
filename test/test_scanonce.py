"""WO-4: one transcript folder scan per `ls` / `top` call, not one per miss.

A uuid with no transcript is the normal case for dormant and broken mappings, and every such miss
re-listed every project folder (168 `_scan_projects` calls for one `cct ls --json`)."""

import io
import os
import uuid

from cct import fleet, picker, transcripts
from cct.resolve import World


def _count_scans(monkeypatch):
    calls = []
    real = transcripts._scan_projects

    def counting(base, idx, dirs):
        calls.append(base)
        return real(base, idx, dirs)

    monkeypatch.setattr(transcripts, "_scan_projects", counting)
    return calls


def _store(iso):
    cfg = iso.cfg
    os.makedirs(os.path.join(cfg.projects_dir, "-proj-a"), exist_ok=True)
    return cfg


def test_sco_01_misses_inside_scan_once_cost_one_scan_outside_they_keep_rescanning(
    iso, monkeypatch
):
    cfg = _store(iso)
    transcripts.invalidate_path_index()
    calls = _count_scans(monkeypatch)
    with transcripts.scan_once(cfg):
        assert all(transcripts.find_transcript(cfg, str(uuid.uuid4())) is None for _ in range(50))
    assert len(calls) == 1  # the entry scan; no miss re-listed anything
    transcripts.invalidate_path_index()
    calls.clear()
    for _ in range(50):
        transcripts.find_transcript(cfg, str(uuid.uuid4()))
    assert len(calls) > 10  # today's behaviour outside the context is unchanged


def test_sco_02_outside_the_context_a_file_created_after_the_index_was_built_is_found(iso):
    cfg = _store(iso)
    transcripts.invalidate_path_index()
    with transcripts.scan_once(cfg):
        pass  # an index exists now
    late = str(uuid.uuid4())
    open(os.path.join(cfg.projects_dir, "-proj-a", late + ".jsonl"), "w").close()
    assert transcripts.find_transcript(cfg, late)  # the freshness-sensitive callers still see it


def test_sco_03_ls_and_the_top_roster_scan_the_folders_once(iso, monkeypatch):
    cfg = _store(iso)
    for i in range(50):  # dormant mappings whose uuid has no transcript
        iso.write_mapping(iso.name(f"gh{i}"), uuid=str(uuid.uuid4()))
    calls = _count_scans(monkeypatch)
    out = io.StringIO()
    transcripts.invalidate_path_index()
    fleet._ls(
        cfg, World(cfg), as_json=True, show_all=True, unscoped=True, table=None, flt=None, out=out
    )
    assert 0 < len(calls) <= 2, len(calls)
    calls.clear()
    rows = picker.build_rows(cfg, World(cfg), include_unmanaged=False)
    assert len([r for r in rows if r.kind == "broken"]) >= 50
    assert 0 < len(calls) <= 2, len(calls)


def test_sco_04_other_account_roots_are_indexed_once_and_a_miss_there_never_globs(iso, monkeypatch):
    cfg = _store(iso)
    other_proj = os.path.join(cfg.claude_dir + "-b", "projects", "-proj-b")
    os.makedirs(other_proj)
    here = str(uuid.uuid4())
    open(os.path.join(other_proj, here + ".jsonl"), "w").close()
    transcripts.invalidate_path_index()
    globbed = []
    real_glob = transcripts.glob.glob
    monkeypatch.setattr(
        transcripts.glob, "glob", lambda *a, **k: globbed.append(a) or real_glob(*a, **k)
    )
    with transcripts.scan_once(cfg):
        with transcripts.scan_once(cfg):  # nests: the inner entry builds nothing again
            assert transcripts.find_transcript(cfg, here).endswith(here + ".jsonl")
        assert transcripts.find_transcript(cfg, str(uuid.uuid4())) is None
    assert [
        g for g in globbed if "projects" in g[0] and "*" in g[0]
    ] == []  # indexed, never globbed


def test_sco_05_a_second_batch_on_a_built_index_refreshes_it(iso):
    cfg = _store(iso)
    transcripts.invalidate_path_index()
    with transcripts.scan_once(cfg):
        pass
    late = str(uuid.uuid4())
    open(os.path.join(cfg.projects_dir, "-proj-a", late + ".jsonl"), "w").close()
    with transcripts.scan_once(cfg):  # the index exists: the entry re-lists changed folders
        assert transcripts.find_transcript(cfg, late)


def test_sco_06_outside_the_context_a_miss_in_a_built_other_root_still_globs(iso):
    cfg = _store(iso)
    other_proj = os.path.join(cfg.claude_dir + "-b", "projects", "-proj-b")
    os.makedirs(other_proj)
    transcripts.invalidate_path_index()
    with transcripts.scan_once(cfg):
        pass  # the other root's index is built here
    late = str(uuid.uuid4())
    open(os.path.join(other_proj, late + ".jsonl"), "w").close()
    assert transcripts.find_transcript(cfg, late).endswith(late + ".jsonl")  # glob: freshness kept
    assert transcripts.find_transcript(cfg, str(uuid.uuid4())) is None


def test_sco_07_account_roots_globs_once_per_batch_and_never_caches_outside_it(iso, monkeypatch):
    cfg = _store(iso)
    os.makedirs(os.path.join(cfg.claude_dir + "-b", "projects", "-proj-b"))
    transcripts.invalidate_path_index()
    globbed = []
    real_glob = transcripts.glob.glob
    monkeypatch.setattr(
        transcripts.glob, "glob", lambda *a, **k: globbed.append(a) or real_glob(*a, **k)
    )
    want = transcripts.account_roots(cfg)
    assert len(want) == 2
    globbed.clear()
    with transcripts.scan_once(cfg):
        n_enter = len(globbed)  # the entry asks for the roots once
        for _ in range(50):
            assert transcripts.account_roots(cfg) == want
        with transcripts.scan_once(cfg):  # nests: the outer batch's answer still holds
            assert transcripts.account_roots(cfg) == want
        assert len(globbed) <= n_enter + 1, globbed  # one fill on the first in-batch ask
    globbed.clear()
    os.makedirs(os.path.join(cfg.claude_dir + "-c", "projects", "-proj-c"))
    assert len(transcripts.account_roots(cfg)) == 3  # outside a batch: never a stale answer
    assert globbed


def test_sco_08_human_log_candidates_list_the_folders_once_for_the_whole_roster(iso, monkeypatch):
    from cct import humanlog

    cfg = _store(iso)
    transcripts.invalidate_path_index()
    local = {f"a{i}": {"engine": "claude", "uuid": str(uuid.uuid4())} for i in range(60)}
    mine = str(uuid.uuid4())
    path = os.path.join(cfg.projects_dir, "-proj-a", mine + ".jsonl")
    open(path, "w").close()
    local["hit"] = {"engine": "claude", "uuid": mine}
    local["codex"] = {"engine": "codex", "uuid": str(uuid.uuid4())}
    calls = _count_scans(monkeypatch)
    got = humanlog._candidates(cfg, local, 0.0, "", 0)
    assert got == [("hit", path)]
    assert len(calls) <= 2, len(calls)  # 60 misses used to re-list the store 60 times
