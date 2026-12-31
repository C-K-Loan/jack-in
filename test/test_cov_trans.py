"""Unit coverage for the `trans` cluster (transcripts / adopt / backup) — QA-03.

Fast, in-process, no subprocess or tmux (so no X-07 surface beyond the sandbox
files each test plants under the iso projects/cct dirs). Every test asserts REAL
behavior — flip the code under test and the assertion fails (fix-revert honest);
none is a coverage-only smoke. Run TOGETHER WITH test_adp.py / test_bkp.py to see
combined coverage.
"""

import io
import json
import os

import pytest
from conftest import FakeWorld

from cct import adopt, backup, config, transcripts
from cct.errors import CctError


# ── helpers ─────────────────────────────────────────────────────────────────
def _write(path, *lines):
    """Write raw jsonl-ish lines (each a str OR a dict) to path, verbatim."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        for l in lines:
            fh.write((l if isinstance(l, str) else json.dumps(l)) + "\n")
    return path


# ════════════════════════ transcripts.encode / resume_cwd_for ═══════════════
def test_resume_cwd_for_ancestor_walk_matches():
    # pdir encodes /a/b; a deeper recorded cwd must walk UP to the encoded ancestor.
    pdir = transcripts.encode("/a/b")
    jf = f"/proj/{pdir}/x.jsonl"
    assert transcripts.resume_cwd_for(jf, "/a/b/c/d") == "/a/b"  # lines 44-47


@pytest.mark.parametrize(
    ("jf", "field", "want"),
    [
        # pdir == encode("/") == "-"; the walk exhausts, the explicit root check wins
        (f"/proj/{transcripts.encode('/')}/x.jsonl", "/x/y", "/"),
        # nothing on the ancestor chain (nor "/") encodes to pdir -> echo the field back
        ("/proj/never-encodes-to-this/x.jsonl", "/a/b", "/a/b"),
    ],
)
def test_resume_cwd_for_root_dir(jf, field, want):
    assert transcripts.resume_cwd_for(jf, field) == want


def test_transcript_path_encodes_dir(iso):
    p = transcripts.transcript_path(iso.cfg, "/home/u/my.app", "uid-1")
    assert p == os.path.join(iso.cfg.projects_dir, "-home-u-my-app", "uid-1.jsonl")  # line 55


# ════════════════════════ transcripts.scan_transcript ═══════════════════════
def test_scan_transcript_malformed_and_type_guards(iso):
    jf = os.path.join(iso.projects_dir, "enc-scan", "s.jsonl")
    _write(
        jf,
        '{"type": "custom-title" BROKEN',  # 73-74: '"custom-title"' present, bad JSON
        '{"note":"custom-title","type":"user"}',  # 75->69: valid, type != custom-title
        '{"cwd": NOPE',  # 80-81: '"cwd"' present, bad JSON
        {"type": "custom-title", "customTitle": "Real Title", "sessionId": "sid-9"},
        {"type": "session-start", "cwd": "/real/cwd"},
    )
    title, sid, cwd = transcripts.scan_transcript(jf)
    assert (title, sid, cwd) == ("Real Title", "sid-9", "/real/cwd")


def test_scan_transcript_oserror_returns_none():
    # unreadable file -> OSError swallowed -> all-None (lines 83-84).
    assert transcripts.scan_transcript("/no/such/dir/missing.jsonl") == (None, None, None)


# ════════════════════════ transcripts.find_by_title ═════════════════════════
def test_find_by_title_a_stat_race_skips_that_file_and_keeps_the_rest(iso, monkeypatch):
    """HOT: find_by_title answers from the persisted title index, which stats each transcript
    once. A file that vanishes between the glob and the stat is SKIPPED (there is nothing to
    score), and its twin with the same title still matches with its real mtime."""
    _uuid, jf = iso.seed_transcript(iso.agent_root, title="cctt-cov-title")
    uuid2, _jf2 = iso.seed_transcript(iso.agent_root, title="cctt-cov-title")
    real_stat = os.stat

    def boom(p, *a, **k):
        if p == jf:
            raise OSError("simulated stat race")
        return real_stat(p, *a, **k)

    monkeypatch.setattr(os, "stat", boom)
    matches = transcripts.find_by_title(iso.cfg, "cctt-cov-title")
    assert [m[1] for m in matches] == [uuid2]
    assert matches[0][0] > 0  # a real mtime, never a zero placeholder


# ════════════════════════ transcripts.derive_resume_cwd (no cwd_field) ═══════
def test_derive_resume_cwd_single_candidate(iso):
    # a real dir under agent_root whose encoding matches the transcript's parent dir;
    # a mapping with a cwd is also present so the mapping-universe loop runs (130-132).
    proj = os.path.join(iso.agent_root, "coolproj")
    os.makedirs(proj, exist_ok=True)
    iso.write_mapping(iso.name("hasmap"), cwd=os.path.join(iso.agent_root, "elsewhere"))
    iso.write_mapping(iso.name("nocwd"), cwd="")  # cwd-less mapping -> if-false arm (131->129)
    jf = os.path.join(iso.projects_dir, transcripts.encode(proj), "u.jsonl")
    os.makedirs(os.path.dirname(jf), exist_ok=True)
    open(jf, "w").close()
    assert transcripts.derive_resume_cwd(iso.cfg, jf, None) == proj  # lines 123-135


def test_derive_resume_cwd_no_candidate_raises(iso):
    # agent_root missing -> os.listdir OSError swallowed (125-126); nothing encodes
    # to the transcript's parent dir -> the "cannot derive" refusal (136-141).
    env = dict(iso.env, CCT_ROOT=os.path.join(iso.state_dir, "no-such-root"))
    cfg = config.Config.from_env(env)
    jf = os.path.join(iso.projects_dir, "nothing-encodes-here", "u.jsonl")
    os.makedirs(os.path.dirname(jf), exist_ok=True)
    open(jf, "w").close()
    with pytest.raises(CctError) as ei:
        transcripts.derive_resume_cwd(cfg, jf, None)
    assert "cannot derive" in str(ei.value)


def test_derive_resume_cwd_encoding_collision_refuses(iso):
    # two real dirs collide under the lossy [/._]->- encoding -> refuse (142-146).
    a = os.path.join(iso.agent_root, "my.app")
    b = os.path.join(iso.agent_root, "my_app")
    os.makedirs(a, exist_ok=True)
    os.makedirs(b, exist_ok=True)
    jf = os.path.join(iso.projects_dir, transcripts.encode(a), "u.jsonl")
    os.makedirs(os.path.dirname(jf), exist_ok=True)
    open(jf, "w").close()
    with pytest.raises(CctError) as ei:
        transcripts.derive_resume_cwd(iso.cfg, jf, None)
    assert "ENCODING COLLISION" in str(ei.value)


def test_derive_resume_cwd_with_cwd_field_delegates(iso):
    # cwd_field present -> the ancestor-walk path (line 118-119), no dir decoding.
    jf = os.path.join(iso.projects_dir, transcripts.encode(iso.agent_root), "u.jsonl")
    assert transcripts.derive_resume_cwd(iso.cfg, jf, iso.agent_root) == iso.agent_root


# ════════════════════════ transcripts.last_message_preview ══════════════════
def test_last_message_preview_skips_junk_returns_list_content(iso):
    jf = os.path.join(iso.projects_dir, "enc-prev", "p.jsonl")
    # file order top->bottom; the fn walks BOTTOM->TOP, so the good assistant line
    # (list content) is reached only after skipping the three junk lines below it.
    _write(
        jf,
        {
            "type": "assistant",
            "message": {"content": [{"text": "hello"}, {"text": "world"}, {"notext": 1}]},
        },
        "{malformed json here",  # 160-161: ValueError -> continue
        {"type": "system", "message": {"content": "ignored"}},  # 163: wrong type
        {"type": "user", "message": {"content": ""}},  # 168: empty content
    )
    assert transcripts.last_message_preview(jf) == "hello world"  # 166 list-join + return


def test_last_message_preview_truncates(iso):
    _uuid, jf = iso.seed_transcript(
        iso.agent_root,
        extra_lines=[{"type": "user", "message": {"role": "user", "content": "abcdefghij"}}],
    )
    assert transcripts.last_message_preview(jf, maxlen=5) == "abcd…"  # truncation branch


def test_last_message_preview_no_message_returns_empty(iso):
    jf = _write(
        os.path.join(iso.projects_dir, "enc-empty", "e.jsonl"),
        {"type": "session-start", "cwd": "/x"},  # only non-message lines
    )
    assert transcripts.last_message_preview(jf) == ""  # line 171 (loop falls through)


def test_last_message_preview_oserror_returns_empty():
    assert transcripts.last_message_preview("/no/such/file.jsonl") == ""  # lines 155-156


# ════════════════════════ transcripts.user_line_count ═══════════════════════
def test_user_line_count_parses_not_greps(iso):
    jf = os.path.join(iso.projects_dir, "enc-count", "c.jsonl")
    _write(
        jf,
        {"type": "user", "message": {"content": "one"}},  # counted
        {"type": "assistant", "message": {"content": "reply"}},  # no '"user"' -> 183 skip
        {"type": "assistant", "message": {"role": "user"}},  # both markers, type!=user -> 186->182
        "a plain line with neither marker",  # 183 skip
        '{"type":"user" TRAILING GARBAGE',  # has both markers, bad JSON -> 188-189
        {"type": "user", "message": {"content": "two"}},  # counted
    )
    assert transcripts.user_line_count(jf) == 2  # only the two well-formed user records


def test_user_line_count_oserror_returns_zero():
    assert transcripts.user_line_count("/no/such/file.jsonl") == 0  # lines 190-191


# ════════════════════════ adopt.age ═════════════════════════════════════════
def test_age_units():
    import time as _t

    now = _t.time()
    assert adopt.age(now - 90000) == "1d"  # line 81 (d)
    assert adopt.age(now - 3700) == "1h"  # line 81 (h)
    assert adopt.age(now - 120) == "2m"  # line 81 (m)
    assert adopt.age(now - 5) == "5s"  # line 82 (sub-minute)
    assert adopt.age(now + 100) == "0s"  # future mtime clamps to 0 (max(0,...))


# ════════════════════════ adopt.list_unmanaged (empty) ══════════════════════
def test_list_unmanaged_empty(iso):
    buf = io.StringIO()
    assert adopt.list_unmanaged(iso.cfg, buf) == 0  # lines 89-90
    assert "no unmanaged transcripts" in buf.getvalue()


# ════════════════════════ adopt.unmanaged_transcripts edge rows ═════════════
def test_unmanaged_skips_when_sessionid_is_managed(iso):
    # file basename uuid is NOT managed, but its recorded sessionId IS -> skip (line 58).
    managed = iso.name("owner-by-sid")
    iso.write_mapping(managed, uuid="SID-OWNED")
    jf = os.path.join(iso.projects_dir, "enc-sid", "AAAAAAAA-1111-4111-8111-AAAAAAAAAAAA.jsonl")
    _write(jf, {"type": "custom-title", "customTitle": "t", "sessionId": "SID-OWNED"})
    assert all(
        e["uuid"] != "AAAAAAAA-1111-4111-8111-AAAAAAAAAAAA"
        for e in adopt.unmanaged_transcripts(iso.cfg)
    )


def test_unmanaged_broken_symlink_is_not_offered(iso):
    # a broken symlink transcript cannot be stat'd, so the persisted title index drops it:
    # a dangling file is not adoptable (nothing to resume), and must not crash the listing.
    d = os.path.join(iso.projects_dir, "enc-broken")
    os.makedirs(d, exist_ok=True)
    uuid = "BBBBBBBB-2222-4222-8222-BBBBBBBBBBBB"
    os.symlink("/nonexistent/target.jsonl", os.path.join(d, uuid + ".jsonl"))
    assert [e for e in adopt.unmanaged_transcripts(iso.cfg) if e["uuid"] == uuid] == []


# ════════════════════════ adopt._resolve_target (title miss) ════════════════
def test_resolve_target_unknown_title_refused(iso):
    with pytest.raises(CctError) as ei:
        adopt._resolve_target(iso.cfg, "no-such-title-anywhere")
    assert "no transcript titled" in str(ei.value)  # line 116


# ════════════════════════ adopt._transcript_holder (/proc scan) ═════════════
def test_transcript_holder_finds_live_open_fd(iso):
    _uuid, jf = iso.seed_transcript(iso.agent_root)
    proc = iso.env["CCT_TEST_PROC"]
    os.symlink(jf, os.path.join(proc, "1", "fd", "3"))  # pid 1 of the fake tree holds it
    assert adopt._transcript_holder(jf, proc) == "1"


def test_transcript_holder_proc_listdir_oserror(iso, monkeypatch):
    _uuid, jf = iso.seed_transcript(iso.agent_root)
    real_listdir = os.listdir
    monkeypatch.setattr(
        os,
        "listdir",
        lambda p: (_ for _ in ()).throw(OSError()) if p == "/proc" else real_listdir(p),
    )
    assert adopt._transcript_holder(jf) is None  # lines 131-132


def test_transcript_holder_per_fd_oserror_skips_and_keeps_scanning(iso, monkeypatch):
    # deterministic race: within ONE pid's fd dir, fd "3" vanishes (realpath raises)
    # but a LATER fd "7" still points at the transcript. The per-fd guard (140-141)
    # must swallow fd "3" and KEEP scanning so fd "7" is matched -> pid returned.
    # (Removing the INNER guard makes the outer one abort the whole pid -> None,
    # which is why this asserts the pid, not just "no crash".)
    _uuid, jf = iso.seed_transcript(iso.agent_root)
    real = os.path.realpath(jf)
    orig_listdir, orig_realpath = os.listdir, os.path.realpath

    def fake_listdir(p):
        if p == "/proc":
            # a REAL non-holder pid (self) ahead of 4242: its fd dir is listed via
            # the passthrough (orig_listdir) and holds nothing -> scan continues to 4242.
            return ["1", "4242"]
        if p == "/proc/4242/fd":
            return ["3", "7"]
        return []  # pid 1 holds nothing; no real fd dir is read

    def fake_realpath(p):
        s = str(p)
        if s.endswith("/proc/4242/fd/3"):
            raise OSError("simulated racing fd vanish")
        if s.endswith("/proc/4242/fd/7"):
            return real
        return orig_realpath(p)

    monkeypatch.setattr(os, "listdir", fake_listdir)
    monkeypatch.setattr(os.path, "realpath", fake_realpath)
    assert adopt._transcript_holder(jf) == "4242"  # lines 138 + 140-141 + 139


def test_adopt_refuses_when_transcript_open(iso):
    # full adopt(): a live process holding the transcript fd -> single-writer refusal
    # BEFORE any tmux/create_session (so it stays fully in-process). Covers line 176.
    _uuid, jf = iso.seed_transcript(iso.agent_root)
    uuid = os.path.basename(jf)[:-6]
    os.symlink(jf, os.path.join(iso.env["CCT_TEST_PROC"], "1", "fd", "3"))
    with pytest.raises(CctError) as ei:
        adopt.adopt(iso.cfg, FakeWorld(iso.cfg), uuid, iso.name("adopt-open"))
    assert "OPEN by a" in str(ei.value)


# ════════════════════════ backup edge branches ══════════════════════════════
def _seed_map(iso, name="s1", uuid="11111111-1111-4111-8111-111111111111"):
    iso.write_mapping(iso.name(name), uuid=uuid)


def test_backup_skips_absent_bus(iso):
    # no messages.jsonl -> the `isfile(bus)` guard's FALSE arm (branch 33->35).
    _seed_map(iso)
    dest = os.path.join(iso.cct_dir, "backups")
    os.makedirs(iso.cct_dir, exist_ok=True)
    snap = backup.backup(iso.cfg, None, stamp="20260101-000000", dest=dest, out=io.StringIO())
    assert os.path.isdir(os.path.join(snap, "sessions"))
    assert not os.path.isfile(os.path.join(snap, "messages.jsonl"))


def test_backup_external_source_flattened_to_basename(iso):
    # a bus pinned OUTSIDE cct_dir lands under its flattened basename (else, line 84).
    ext_bus = os.path.join(iso.state_dir, "external-bus.jsonl")
    _write(ext_bus, '{"ts":"t","from":"a","to":"b"}')
    env = dict(iso.env, CCT_BUS=ext_bus)
    cfg = config.Config.from_env(env)
    _seed_map(iso)
    dest = os.path.join(iso.cct_dir, "backups")
    os.makedirs(iso.cct_dir, exist_ok=True)
    snap = backup.backup(cfg, None, stamp="20260102-000000", dest=dest, out=io.StringIO())
    assert os.path.isfile(os.path.join(snap, "external-bus.jsonl"))  # flattened basename


def test_backup_new_file_absent_in_prev_is_copied(iso):
    # second snapshot introduces a NEW mapping absent from prev -> the isfile(cand)
    # FALSE arm (branch 110->113): no prev_file, so it is copied not hardlinked.
    dest = os.path.join(iso.cct_dir, "backups")
    os.makedirs(iso.cct_dir, exist_ok=True)
    _seed_map(iso, "orig")
    backup.backup(iso.cfg, None, stamp="20260101-000000", dest=dest, out=io.StringIO())
    _seed_map(iso, "added", uuid="22222222-2222-4222-8222-222222222222")  # brand-new source
    snap2 = backup.backup(iso.cfg, None, stamp="20260102-000000", dest=dest, out=io.StringIO())
    orig2 = os.path.join(snap2, "sessions", iso.name("orig") + ".json")
    added2 = os.path.join(snap2, "sessions", iso.name("added") + ".json")
    snap1_orig = os.path.join(dest, "snap-20260101-000000", "sessions", iso.name("orig") + ".json")
    assert os.stat(orig2).st_ino == os.stat(snap1_orig).st_ino  # unchanged -> hardlink (110->True)
    assert os.path.isfile(added2)  # new file present, copied (110->False path)


def test_backup_same_stat_failure_is_false():
    # _same on a missing path -> OSError swallowed -> False (lines 123-124).
    assert backup._same("/no/such/a", "/no/such/b") is False


# ── DLG stale-pane time-gate primitives (§31 STL) ───────────────────────────
def test_iso_epoch_unparseable_arms():
    # transcripts._iso_epoch: non-str / empty / garbage -> None; real Z-form parses.
    assert transcripts._iso_epoch(None) is None
    assert transcripts._iso_epoch("") is None
    assert transcripts._iso_epoch(12345) is None
    assert transcripts._iso_epoch("not-a-timestamp") is None
    assert transcripts._iso_epoch("2026-07-28T04:11:42.202Z") is not None


def test_last_error_epoch_record_arms(tmp_path):
    # last_error_epoch: unreadable file -> None; garbage JSON line skipped;
    # falsy isApiErrorMessage skipped; record without a parseable timestamp
    # skipped; NEWEST of several error records wins.
    assert transcripts.last_error_epoch(str(tmp_path / "missing.jsonl")) is None
    jf = tmp_path / "t.jsonl"
    jf.write_text(
        'not json but mentions "isApiErrorMessage"\n'
        '["isApiErrorMessage"]\n'  # valid JSON, not a record: skipped
        + json.dumps({"isApiErrorMessage": False, "timestamp": "2026-01-01T00:00:00Z"})
        + "\n"
        + json.dumps({"isApiErrorMessage": True})  # no timestamp -> skipped
        + "\n"
        + json.dumps({"isApiErrorMessage": True, "timestamp": "2026-01-01T00:00:00Z"})
        + "\n"
        + json.dumps({"isApiErrorMessage": True, "timestamp": "2026-06-01T00:00:00Z"})
        + "\n"
        + json.dumps({"type": "user", "message": {"content": "no error flag here"}})
        + "\n"
    )
    got = transcripts.last_error_epoch(str(jf))
    assert got == transcripts._iso_epoch("2026-06-01T00:00:00Z")  # newest wins
    only_bad = tmp_path / "bad.jsonl"
    only_bad.write_text(json.dumps({"isApiErrorMessage": True, "timestamp": "garbage"}) + "\n")
    assert transcripts.last_error_epoch(str(only_bad)) is None


def test_last_error_epoch_reads_only_appended_bytes(tmp_path, monkeypatch):
    # #14: a repeat ask costs the bytes appended since, and the newest error carries over.
    jf = tmp_path / "t.jsonl"
    err = lambda ts: json.dumps({"isApiErrorMessage": True, "timestamp": ts}) + "\n"  # noqa: E731
    jf.write_text(err("2026-01-01T00:00:00Z"))
    assert transcripts.last_error_epoch(str(jf)) == transcripts._iso_epoch("2026-01-01T00:00:00Z")
    first = os.path.getsize(jf)
    with open(jf, "a") as fh:
        fh.write(json.dumps({"type": "user"}) + "\n" + err("2026-02-01T00:00:00Z"))
    seen: list[int] = []
    real = transcripts._new_lines

    def spy(path, st, size, needle):
        seen.append(st.offset)
        return real(path, st, size, needle)

    monkeypatch.setattr(transcripts, "_new_lines", spy)
    assert transcripts.last_error_epoch(str(jf)) == transcripts._iso_epoch("2026-02-01T00:00:00Z")
    assert seen == [first]  # resumed at the consumed offset, not byte 0
    assert transcripts.last_error_epoch(str(jf)) == transcripts._iso_epoch("2026-02-01T00:00:00Z")


# ── codex rollouts (S6/G16): the failed-turn record is the replay proof ─────────
def _rollout(tmp_path, name, *rows):
    jf = tmp_path / name
    jf.write_text("\n".join(rows) + "\n")
    return str(jf)


def test_last_error_epoch_codex_reads_the_real_rollout_capture(tmp_path):
    # G16: a codex rollout has no isApiErrorMessage rows; its failed turns are the proof
    # source. The committed REAL capture (codex 0.174, the S3 fake-model run) ends its
    # FAILNOW turn with a task_complete carrying the stream error: its timestamp is it.
    src = os.path.join(
        os.path.dirname(__file__), "..", "dash", "tests", "fixtures", "codex-rollout-fake.jsonl"
    )
    jf = tmp_path / "rollout-2026-12-20T22-26-25-real.jsonl"
    jf.write_bytes(open(src, "rb").read())
    assert transcripts.last_error_epoch(str(jf)) == transcripts._iso_epoch(
        "2026-12-20T22:26:32.574Z"
    )
    assert transcripts.last_error_epoch(str(tmp_path / "rollout-missing.jsonl")) is None


def test_last_error_epoch_codex_shapes_and_rejects(tmp_path):
    # The two readable shapes (the same ones chat renders): an `error` event (message as a
    # dict on 0.174, a bare string on other versions) and a task_complete carrying an
    # error. Everything else -- no message, a blank message, a non-error event that merely
    # says "error", a non-dict payload, a non-record, garbage, a torn line, a record with no
    # timestamp -- is skipped, and the NEWEST readable record wins over an older tail one.
    rows = [
        json.dumps(
            {"type": "event_msg", "timestamp": "2026-01-01T00:00:00Z", "payload": {"type": "error"}}
        ),  # no message -> skipped
        json.dumps(
            {
                "type": "event_msg",
                "timestamp": "2026-02-01T00:00:00Z",
                "payload": {"type": "error", "message": "   "},
            }
        ),  # blank -> skipped
        json.dumps(
            {
                "type": "event_msg",
                "timestamp": "2026-03-01T00:00:00Z",
                "payload": {"type": "task_complete"},
            }
        ),  # a turn that completed fine
        json.dumps(
            {
                "type": "event_msg",
                "timestamp": "2026-04-01T00:00:00Z",
                "payload": {"type": "error", "message": "stream disconnected"},
            }
        ),
        json.dumps(
            {
                "type": "event_msg",
                "timestamp": "2026-05-01T00:00:00Z",
                "payload": {
                    "type": "task_complete",
                    "error": {"message": "usage cap", "codex_error_info": "usage"},
                },
            }
        ),
        json.dumps(
            {
                "type": "event_msg",
                "timestamp": "2026-06-01T00:00:00Z",
                "payload": {
                    "type": "agent_message",
                    "message": "the word error, not a failed turn",
                },
            }
        ),
        json.dumps({"type": "event_msg", "timestamp": "2026-07-01T00:00:00Z", "payload": "error"}),
        '["error"]',
        'not json but mentions "error"',
        '{"type": "event_msg", "payload": {"type": "error", "message": "tor',
        json.dumps(
            {
                "type": "event_msg",
                "payload": {"type": "task_complete", "error": {"message": "no timestamp"}},
            }
        ),
        json.dumps(
            {
                "type": "event_msg",
                "timestamp": "2026-08-01T00:00:00Z",
                "payload": {"type": "task_complete", "error": "bare string on older versions"},
            }
        ),
        json.dumps(
            {
                "type": "event_msg",
                "timestamp": "2026-03-15T00:00:00Z",
                "payload": {"type": "error", "message": "older than the newest, ignored"},
            }
        ),
    ]
    jf = _rollout(tmp_path, "rollout-shapes.jsonl", *rows)
    assert transcripts.last_error_epoch(jf) == transcripts._iso_epoch("2026-08-01T00:00:00Z")


def test_last_error_epoch_codex_is_incremental(tmp_path):
    # #14, the codex key: a repeat ask costs the bytes appended since, and the newest
    # error carries in the per-file accumulator (no new lines -> served from acc).
    jf = tmp_path / "rollout-inc.jsonl"
    jf.write_text(
        json.dumps(
            {
                "type": "event_msg",
                "timestamp": "2026-01-01T00:00:00Z",
                "payload": {"type": "task_complete", "error": {"message": "first"}},
            }
        )
        + "\n"
    )
    assert transcripts.last_error_epoch(str(jf)) == transcripts._iso_epoch("2026-01-01T00:00:00Z")
    with open(jf, "a") as fh:
        filler = json.dumps(
            {
                "type": "event_msg",
                "timestamp": "2026-01-02T00:00:00Z",
                "payload": {"type": "token_count"},
            }
        )
        fh.write(
            filler
            + "\n"
            + json.dumps(
                {
                    "type": "event_msg",
                    "timestamp": "2026-02-01T00:00:00Z",
                    "payload": {"type": "error", "message": "second"},
                }
            )
            + "\n"
        )
    assert transcripts.last_error_epoch(str(jf)) == transcripts._iso_epoch("2026-02-01T00:00:00Z")
    assert transcripts.last_error_epoch(str(jf)) == transcripts._iso_epoch("2026-02-01T00:00:00Z")


def test_codex_recovery_epoch_shapes_and_rejects(tmp_path):
    # The G16 un-cap's positive evidence: the newest COMPLETED turn (a task_complete
    # carrying no error). A failed turn, another event kind, a non-dict payload, garbage,
    # a torn line or a record with no timestamp is not evidence; newest wins; unreadable
    # means None; a repeat ask with no new bytes is served from the accumulator.
    rows = [
        json.dumps(
            {
                "type": "event_msg",
                "timestamp": "2026-01-01T00:00:00Z",
                "payload": {"type": "task_complete"},
            }
        ),
        json.dumps(
            {
                "type": "event_msg",
                "timestamp": "2026-02-01T00:00:00Z",
                "payload": {"type": "task_complete", "error": {"message": "failed"}},
            }
        ),  # a failed turn is not a recovery
        json.dumps(
            {
                "type": "event_msg",
                "timestamp": "2026-03-01T00:00:00Z",
                "payload": {"type": "task_complete", "error": "bare string"},
            }
        ),
        json.dumps(
            {
                "type": "event_msg",
                "timestamp": "2026-04-01T00:00:00Z",
                "payload": {"type": "token_count", "info": {}},
            }
        ),
        json.dumps(
            {"type": "event_msg", "timestamp": "2026-05-01T00:00:00Z", "payload": "task_complete"}
        ),  # a non-dict payload
        '["task_complete"]',
        'not json but mentions "task_complete"',
        '{"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "tor',
        json.dumps(
            {
                "type": "event_msg",
                "payload": {"type": "task_complete", "last_agent_message": "no timestamp"},
            }
        ),
        json.dumps(
            {
                "type": "event_msg",
                "timestamp": "2026-06-01T00:00:00Z",
                "payload": {"type": "task_complete", "last_agent_message": "done"},
            }
        ),
        json.dumps(
            {
                "type": "event_msg",
                "timestamp": "2026-05-15T00:00:00Z",
                "payload": {"type": "task_complete", "last_agent_message": "older, ignored"},
            }
        ),
    ]
    jf = _rollout(tmp_path, "rollout-recovery.jsonl", *rows)
    assert transcripts._codex_recovery_epoch(jf) == transcripts._iso_epoch("2026-06-01T00:00:00Z")
    assert transcripts._codex_recovery_epoch(jf) == transcripts._iso_epoch(
        "2026-06-01T00:00:00Z"
    )  # acc-carried: nothing new
    assert transcripts._codex_recovery_epoch(str(tmp_path / "rollout-missing.jsonl")) is None
    with open(jf, "a") as fh:
        fh.write(
            json.dumps(
                {
                    "type": "event_msg",
                    "timestamp": "2026-07-01T00:00:00Z",
                    "payload": {"type": "task_complete", "last_agent_message": "newer"},
                }
            )
            + "\n"
        )
    assert transcripts._codex_recovery_epoch(jf) == transcripts._iso_epoch("2026-07-01T00:00:00Z")
