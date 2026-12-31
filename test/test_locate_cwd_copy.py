"""`cct move` leaves one transcript under several project keys; sends verify against the live one.

The guard's move apply went 7 s -> 49 s because the move's probe send read the dead twin (the copy
under the SOURCE cwd's key), never saw its payload and answered rc 5 after the whole verify window.
"""

import os
import time

from cct import transcripts

U = "6aceb0a7-4867-417c-b47d-c78a57b8cfe6"


def _copy(root, cwd_key, mtime):
    d = os.path.join(root, cwd_key)
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, U + ".jsonl")
    open(p, "w").write("{}\n")
    os.utime(p, (mtime, mtime))
    return p


def test_locate_prefers_the_copy_under_the_mappings_own_cwd_whatever_the_scan_order(iso):
    cfg = iso.cfg
    cwd = "/srv/box/Agent/org/proj"
    live_key = transcripts.encode(cwd)
    now = time.time()
    for dead_key in ("-aaa-first", "-zzz-last"):  # the twin sorts before AND after the live key
        dead = _copy(cfg.projects_dir, dead_key, now)  # rsync -a: same mtime on every copy
        live = _copy(cfg.projects_dir, live_key, now)
        transcripts.invalidate_path_index()
        m = {"uuid": U, "cwd": cwd, "engine": "claude"}
        assert transcripts.locate(cfg, m) == live
        os.unlink(dead)
        os.unlink(live)


def test_locate_without_a_cwd_copy_falls_back_to_the_uuid_lookup(iso):
    cfg = iso.cfg
    only = _copy(cfg.projects_dir, "-somewhere-else", time.time())
    transcripts.invalidate_path_index()
    assert transcripts.locate(cfg, {"uuid": U, "cwd": "/no/such/cwd", "engine": "claude"}) == only
    assert transcripts.locate(cfg, {"uuid": U, "engine": "claude"}) == only  # no cwd at all


def test_locate_newest_cwd_copy_wins_across_account_roots(iso):
    cfg = iso.cfg
    cwd = "/srv/box/Agent/org/proj2"
    key = transcripts.encode(cwd)
    acct = cfg.claude_dir + "-b"
    now = time.time()
    _copy(cfg.projects_dir, key, now - 100)
    live = _copy(os.path.join(acct, "projects"), key, now)
    transcripts.invalidate_path_index()
    assert transcripts.locate(cfg, {"uuid": U, "cwd": cwd, "engine": "claude"}) == live
