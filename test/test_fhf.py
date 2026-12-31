"""FHF — FULL-HISTORY FORK: the clone carries the parent's whole file (TEST_SPEC section 54).

Unit by default: `clone_for_fork` is pure file surgery, so the fixtures are shaped on rows MEASURED
from a real 21,341-row transcript rather than invented. That distinction already caught a defect —
a 2-turn dummy carries no `session_id` at all, so a fixture without it passes while two thirds of a
real clone's rows keep pointing at the parent.
"""

import json
import os

import pytest

from cct import transcripts
from cct.config import Config

P = "11111111-1111-1111-1111-111111111111"
B = "22222222-2222-2222-2222-222222222222"
CWD = "/home/user/Agent/demo"


@pytest.fixture
def tcfg(tmp_path):
    return Config.from_env(
        {
            "CCT_DIR": str(tmp_path / "cct"),
            "CCT_CLAUDE_DIR": str(tmp_path / "claude"),
            "CCT_PROFILE": "/nonexistent-fhf-profile",
            "CCT_ROOT": str(tmp_path),
            "HOME": str(tmp_path / "home"),  # the host's profile is looked up under the home
        }
    )


def _rows():
    """A parent transcript in the REAL shapes: a compact_boundary system row, an isCompactSummary
    user row carrying BOTH id spellings and the render-only flag, a sidechain, a footer row."""
    return [
        {
            "type": "user",
            "sessionId": P,
            "parentUuid": None,
            "uuid": "a",
            "message": {"role": "user", "content": "one"},
        },
        {
            "type": "system",
            "subtype": "compact_boundary",
            "sessionId": P,
            "parentUuid": "a",
            "uuid": "b",
            "logicalParentUuid": "a",
            "level": "info",
            "compactMetadata": {"trigger": "auto", "preTokens": 123},
        },
        {
            "type": "user",
            "sessionId": P,
            "session_id": P,
            "isCompactSummary": True,
            "isVisibleInTranscriptOnly": True,
            "parentUuid": "b",
            "uuid": "c",
            "message": {"role": "user", "content": "summary"},
        },
        {
            "type": "assistant",
            "sessionId": P,
            "session_id": P,
            "parentUuid": "c",
            "uuid": "d",
            "message": {"role": "assistant", "content": "two"},
        },
        {
            "type": "user",
            "sessionId": P,
            "session_id": P,
            "isSidechain": True,
            "parentUuid": "d",
            "uuid": "e",
            "message": {"role": "user", "content": "sub"},
        },
        {"type": "cost-state", "sessionId": P, "totalCostUSD": 0.01},
    ]


def _seed(tcfg, rows, *, torn=""):
    src = transcripts.transcript_path(tcfg, CWD, P)
    os.makedirs(os.path.dirname(src), exist_ok=True)
    with open(src, "w") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")
        if torn:
            fh.write(torn)
    return src


def _clone_rows(tcfg, uuid=B):
    with open(transcripts.transcript_path(tcfg, CWD, uuid)) as fh:
        return [json.loads(l) for l in fh if l.strip()]


# ── FHF-01 the re-key: BOTH spellings, value-matched ───────────────────────
def test_fhf_01_both_id_spellings_are_rekeyed(tcfg):
    _seed(tcfg, _rows())
    path, n = transcripts.clone_for_fork(tcfg, P, B, CWD)
    assert path and n == 7  # 6 parent rows + the clone's OWN title row (finding 1)
    out = _clone_rows(tcfg)
    assert [k for r in out for k in ("sessionId", "session_id") if r.get(k) == P] == []
    assert {r["session_id"] for r in out if "session_id" in r} == {B}
    assert {r["sessionId"] for r in out} == {B}


def test_fhf_01b_a_foreign_id_under_the_same_key_is_left_alone(tcfg):
    # value-MATCHED, not key-matched: a row naming some other session is not ours to rewrite
    rows = _rows()
    rows[-1]["sessionId"] = "99999999-9999-9999-9999-999999999999"
    _seed(tcfg, rows)
    transcripts.clone_for_fork(tcfg, P, B, CWD)
    # [-2]: the LAST row is now the clone's own title row, so the foreign-id row is the one
    # before it. Indexed from the end on purpose — a drifted title row would red this too.
    assert _clone_rows(tcfg)[-2]["sessionId"] == "99999999-9999-9999-9999-999999999999"


# ── FHF-02 the live parent's torn tail vs a torn middle ───────────────────
def test_fhf_02_a_torn_final_line_is_dropped(tcfg):
    _seed(tcfg, _rows(), torn='{"type": "user", "sessionId": "' + P + '", "mes')
    path, n = transcripts.clone_for_fork(tcfg, P, B, CWD)
    assert path and n == 7  # the history survives + the title row; only the torn tail is gone
    assert len(_clone_rows(tcfg)) == 7


def test_fhf_02b_a_torn_middle_row_declines_rather_than_shipping_a_broken_chain(tcfg):
    src = _seed(tcfg, _rows())
    with open(src) as fh:
        lines = fh.readlines()
    lines.insert(2, "{not json\n")
    with open(src, "w") as fh:
        fh.writelines(lines)
    assert transcripts.clone_for_fork(tcfg, P, B, CWD) == ("", 0)
    assert not os.path.exists(transcripts.transcript_path(tcfg, CWD, B))


# ── FHF-03 declines, never raises ─────────────────────────────────────────
def test_fhf_03_no_parent_transcript_declines(tcfg):
    assert transcripts.clone_for_fork(tcfg, P, B, CWD) == ("", 0)


def test_fhf_03b_an_empty_parent_file_declines(tcfg):
    _seed(tcfg, [])
    assert transcripts.clone_for_fork(tcfg, P, B, CWD) == ("", 0)


# ── FHF-04 everything that makes the scrollback look like the parent's ────
def test_fhf_04_boundary_summary_sidechain_and_render_flags_survive(tcfg):
    _seed(tcfg, _rows())
    transcripts.clone_for_fork(tcfg, P, B, CWD)
    out = _clone_rows(tcfg)
    boundary = [r for r in out if r.get("subtype") == "compact_boundary"]
    assert boundary and boundary[0]["compactMetadata"] == {"trigger": "auto", "preTokens": 123}
    assert boundary[0]["logicalParentUuid"] == "a"  # acceptance 5: the boundary is still named
    assert any(r.get("isCompactSummary") for r in out)
    assert any(r.get("isVisibleInTranscriptOnly") for r in out)
    assert any(r.get("isSidechain") for r in out)  # acceptance 4
    assert any(r.get("type") == "cost-state" for r in out)


def test_fhf_05_the_uuid_chain_is_verbatim_and_closed(tcfg):
    _seed(tcfg, _rows())
    transcripts.clone_for_fork(tcfg, P, B, CWD)
    out = _clone_rows(tcfg)
    chain = [(r.get("parentUuid"), r["uuid"]) for r in out if r.get("uuid")]
    assert chain == [(None, "a"), ("a", "b"), ("b", "c"), ("c", "d"), ("d", "e")]
    known = {u for _, u in chain}
    assert [p for p, _ in chain if p is not None and p not in known] == []


# ── FHF-06 the write is atomic and lands where a resume will look ─────────
def test_fhf_06_atomic_write_at_the_cwd_encoded_path(tcfg):
    _seed(tcfg, _rows())
    path, _ = transcripts.clone_for_fork(tcfg, P, B, CWD)
    assert path == transcripts.transcript_path(tcfg, CWD, B)
    assert os.path.basename(os.path.dirname(path)) == transcripts.encode(CWD)
    assert not os.path.exists(path + ".tmp")  # a half-written clone must never be resumable


# ── FHF-07/08 the launch argv and the two decline conditions ──────────────
def test_fhf_07_argv_resumes_the_clone_or_falls_back_verbatim(tcfg):
    from cct import engines
    from cct.branch import _fork_argv

    eng = engines.get(tcfg, "claude")
    cloned = _fork_argv(tcfg, eng, P, B, cloned=True)
    assert cloned[-2:] == ["--resume", B]
    assert "--fork-session" not in cloned and "--session-id" not in cloned
    legacy = _fork_argv(tcfg, eng, P, B, cloned=False)
    # byte-identical to the pre-full-history argv (D4/F1): resume the PARENT, fork, pin the id
    assert legacy[-5:] == ["--resume", P, "--fork-session", "--session-id", B]


def test_fhf_08_declines_for_a_different_cwd_and_for_the_rollback_knob(tcfg):
    from cct.branch import _full_history_clone

    _seed(tcfg, _rows())
    m = {"cwd": CWD}
    assert _full_history_clone(tcfg, m, P, B, CWD)[1] == 7
    # --cwd case: the copied rows' own `cwd` fields would name a directory the clone does not run
    # in, and whether the resume honours the row field or the file location is UNMEASURED
    assert _full_history_clone(tcfg, m, P, B, "/some/other/dir") == ("", 0)
    off = Config.from_env({**tcfg.env, "CCT_FORK_FULL_HISTORY": "off"})
    assert _full_history_clone(off, m, P, B, CWD) == ("", 0)
    on = Config.from_env({**tcfg.env, "CCT_FORK_FULL_HISTORY": "ON"})  # only "off" disables
    assert on and _full_history_clone(on, m, P, B, CWD)[1] == 7


# ── FHF-09 the mapping provenance, carried and never minted ───────────────
def test_fhf_09_fork_provenance_is_additive_and_carried(tcfg):
    from cct import mapping

    m = mapping.upsert(
        tcfg,
        "fhf-branch",
        cwd=CWD,
        uuid=B,
        is_branch=True,
        parent="p",
        topic="t",
        forked_from=P,
        fork_rows=6,
    )
    assert (m["forked_from"], m["fork_rows"]) == (P, 6)
    # a LATER write (a resume, a switch) must not drop it
    again = mapping.upsert(tcfg, "fhf-branch", cwd=CWD, uuid=B, resume_status="resumed")
    assert (again["forked_from"], again["fork_rows"]) == (P, 6)
    # NEVER MINTED: a legacy --fork-session branch and a plain session carry neither key (C2)
    legacy = mapping.upsert(
        tcfg, "fhf-legacy", cwd=CWD, uuid=B[:-1] + "3", is_branch=True, parent="p", topic="t"
    )
    assert "forked_from" not in legacy and "fork_rows" not in legacy
    plain = mapping.upsert(tcfg, "fhf-plain", cwd=CWD, uuid=B[:-1] + "4")
    assert "forked_from" not in plain and "fork_rows" not in plain


# ── FHF-10 the clone goes where THE ENGINE will look, not where cct defaults ──
def test_fhf_10_projects_root_follows_the_engine_config_home(tcfg, tmp_path):
    # default account: the default tree, realpath'd
    assert transcripts.projects_root(tcfg) == os.path.realpath(tcfg.projects_dir)
    # a non-default account's config home: <config home>/projects, NOT the default tree
    home_b = tmp_path / "claude-b"
    (home_b / "projects").mkdir(parents=True)
    assert transcripts.projects_root(tcfg, str(home_b)) == os.path.realpath(
        str(home_b / "projects")
    )


def test_fhf_10b_a_symlinked_account_tree_resolves_to_one_name(tcfg, tmp_path):
    """THE CONFOUND THAT INVERTED MY FIRST READING, pinned so it cannot mislead twice.

    On this box ~/.claude-b/projects is a SYMLINK to ~/.claude/projects, so a measurement taken
    here cannot distinguish "the engine writes to the default tree" from "the engine writes to
    $CLAUDE_CONFIG_DIR/projects, which here IS the default tree". realpath makes the symlink box
    yield ONE name for one tree, so nothing double-counts.
    """
    home_b = tmp_path / "claude-b"
    home_b.mkdir()
    os.makedirs(tcfg.projects_dir, exist_ok=True)
    os.symlink(tcfg.projects_dir, str(home_b / "projects"))
    assert transcripts.projects_root(tcfg, str(home_b)) == os.path.realpath(tcfg.projects_dir)


def test_fhf_10c_the_clone_reads_and_writes_the_same_given_root(tcfg, tmp_path):
    """Both sides, because a parent and its branch run on the SAME account.

    A root-aware write with a default-tree READ would find no parent transcript on a box where
    the account tree is real, and silently fall back to --fork-session; the reverse would write a
    clone a non-default-account resume cannot see.
    """
    root = str(tmp_path / "acct" / "projects")
    src = transcripts.transcript_path(tcfg, CWD, P, root)
    os.makedirs(os.path.dirname(src), exist_ok=True)
    with open(src, "w") as fh:
        for r in _rows():
            fh.write(json.dumps(r) + "\n")
    # the default tree has nothing, so a root-blind implementation declines here
    assert transcripts.clone_for_fork(tcfg, P, B, CWD) == ("", 0)
    path, n = transcripts.clone_for_fork(tcfg, P, B, CWD, root)
    assert n == 7 and path == transcripts.transcript_path(tcfg, CWD, B, root)
    assert not os.path.exists(transcripts.transcript_path(tcfg, CWD, B))


# ── FHF-11 the file-level edges the row loop cannot reach ─────────────────
def test_fhf_11_an_unreadable_parent_file_declines(tcfg):
    src = _seed(tcfg, _rows())
    os.chmod(src, 0o000)
    try:
        assert transcripts.clone_for_fork(tcfg, P, B, CWD) == ("", 0)
    finally:
        os.chmod(src, 0o600)


def test_fhf_11b_blank_lines_and_non_object_rows_are_skipped(tcfg):
    """A transcript is append-only from several writers, so the file can hold a blank line, and a
    JSON row that is not an object has no session id to re-key. Neither is a reason to decline the
    whole clone; both are simply not rows we carry."""
    src = _seed(tcfg, _rows())
    with open(src) as fh:
        body = fh.read()
    with open(src, "w") as fh:
        fh.write(body.replace("\n", "\n\n", 1))  # a blank line between two real rows
        fh.write('"a bare string row"\n')
        fh.write("[1, 2, 3]\n")
    path, n = transcripts.clone_for_fork(tcfg, P, B, CWD)
    assert path and n == 9  # 6 real rows + two non-object rows, carried verbatim + title row
    out = _clone_rows(tcfg)
    # [-3:-1]: the clone's own title row is last now, so the carried pair sits before it
    assert out[-3:-1] == ["a bare string row", [1, 2, 3]]
    assert out[-1]["type"] == "custom-title"
    assert [
        k for r in out if isinstance(r, dict) for k in ("sessionId", "session_id") if r.get(k) == P
    ] == []


# ── FHF-12..17 — the pre-deploy findings (reviewer, REVIEW-full-history-1ccc085.md) ──────
TITLE = "soa-scorer-2"


def _titled_rows():
    """The parent, carrying its own custom-title row in the ENGINE's exact shape.

    Measured on a real 21 MB transcript: 1061 custom-title rows, every one of them exactly
    {customTitle, sessionId, type} — no uuid, no parentUuid, so these rows sit OUTSIDE the
    parentUuid chain. That is what makes appending one safe (and what would have made dropping
    the parent's safe too, the option the reviewer declined to take without this evidence).
    """
    rows = _rows()
    rows.insert(1, {"type": "custom-title", "customTitle": TITLE, "sessionId": P})
    return rows


def test_fhf_12_the_clone_does_not_inherit_the_parents_title(tcfg):
    """FINDING 1, and it fired on EVERY fork: three readers need a title to match exactly one
    transcript, and the clone is the parent's whole file, so it brought every title row along.

    `_title_recovery` (resolve.py) and `adopt` raise AMBIGUOUS on 2+, and `register`'s uuid
    recovery (fleet.py) needs exactly 1 and silently no-ops otherwise — all three fail SAFE, which
    is why this is a refusal rather than a wrong pick, and the refusal's advice names a file cct
    itself created. Measured by the reviewer: 1 match before the clone, 2 after. The forced retitle
    would fix it moments later, EXCEPT that rename.py documents the retitle failing after two
    attempts, and in that state the duplicate is permanent.
    FIX-REVERT: stop appending the clone's title row -> 2 matches -> RED.
    """
    _seed(tcfg, _titled_rows())
    assert len(transcripts.find_by_title(tcfg, TITLE)) == 1  # the premise, before anything
    path, _n = transcripts.clone_for_fork(tcfg, P, B, CWD, title="cct-demo-branch")
    assert path
    assert len(transcripts.find_by_title(tcfg, TITLE)) == 1  # STILL one: the clone is not a match
    assert transcripts.scan_transcript(path)[0] == "cct-demo-branch"  # it answers to its own name
    last = _clone_rows(tcfg)[-1]
    assert last == {"type": "custom-title", "customTitle": "cct-demo-branch", "sessionId": B}


def test_fhf_12b_a_titleless_caller_still_cannot_duplicate_the_parents_title(tcfg):
    """UNCONDITIONAL on purpose: the uniqueness those three readers depend on must not rest on a
    caller remembering to pass a name. With no title the clone takes its OWN uuid, which cannot
    collide with the parent's title by construction."""
    _seed(tcfg, _titled_rows())
    path, _n = transcripts.clone_for_fork(tcfg, P, B, CWD)
    assert len(transcripts.find_by_title(tcfg, TITLE)) == 1
    assert transcripts.scan_transcript(path)[0] == B


def test_fhf_13_an_unwritable_destination_declines_and_names_itself(tcfg, capsys):
    """FINDING 2: the docstring promised a DECLINE and the write path RAISED.

    Measured by the reviewer with the destination directory chmod'd r-x: PermissionError out of
    `clone_for_fork`, through a `branch()` with no handler, caught by cli.py as a generic
    "filesystem error — check CCT_DIR permissions" that names the WRONG directory (the unwritable
    path is the ENGINE's projects tree). So `cct branch` REFUSED where the contract promised a
    fallback to the old context window. Reachable as ENOSPC, EDQUOT, EROFS, or a projects tree the
    branch's account cannot write — the case the `root` parameter exists for.
    FIX-REVERT: drop the try/except -> PermissionError propagates -> RED.
    """
    import stat

    src = _seed(tcfg, _rows())
    d = os.path.dirname(src)
    os.chmod(d, stat.S_IRUSR | stat.S_IXUSR)
    try:
        assert transcripts.clone_for_fork(tcfg, P, B, CWD) == ("", 0)  # DECLINES, never raises
    finally:
        os.chmod(d, stat.S_IRWXU)
    assert "clone declined" in capsys.readouterr().err  # and it is not silent


def test_fhf_13b_a_mid_write_failure_leaves_no_tmp_behind(tcfg, monkeypatch, capsys):
    """THE ARM THAT PROVES THE LEAK, and the reviewer flagged this against its own first probe:
    an unwritable directory fails at open(), so no `.tmp` ever exists there and the debris check is
    VACUOUS. Failing AFTER the tmp is written is the real ENOSPC shape — measured, it both raised
    and left `<dst>.jsonl.tmp` on disk, where nothing globs for it.
    FIX-REVERT: drop the unlink in `_declined` -> a .tmp survives -> RED.
    """
    import glob

    src = _seed(tcfg, _rows())
    monkeypatch.setattr(
        os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError(28, "No space left on device"))
    )
    assert transcripts.clone_for_fork(tcfg, P, B, CWD) == ("", 0)
    assert not glob.glob(os.path.join(os.path.dirname(src), "*.tmp"))  # no invisible debris
    assert "No space left on device" in capsys.readouterr().err  # the errno is named, not swallowed


def test_fhf_14_a_non_ascii_row_survives_byte_for_byte(tcfg):
    """`ensure_ascii=True` escaped 1,936 of 11,033 rows on a real transcript and grew the clone by
    3.11% against a parent this is meant to reproduce. The fixtures had no non-ASCII row, so
    nothing saw it.
    FIX-REVERT: ensure_ascii back to the default -> the raw text is \\uXXXX -> RED.
    """
    rows = _rows()
    rows[0]["message"]["content"] = "größer — ✅ 日本語"
    _seed(tcfg, rows)
    path, _n = transcripts.clone_for_fork(tcfg, P, B, CWD)
    with open(path, encoding="utf-8") as fh:
        raw = fh.read()
    assert "größer — ✅ 日本語" in raw  # the bytes, not an escape of them
    assert "\\u" not in raw
    assert _clone_rows(tcfg)[0]["message"]["content"] == "größer — ✅ 日本語"


def test_fhf_15_the_copy_streams_instead_of_materialising_the_file(tcfg):
    """Measured by the reviewer on a real 21.3 MB / 11,033-row transcript: the old
    read-splitlines-map-join shape peaked at 263 MB RSS, about 12x the file, inside a command
    agents run on a box at load 25. Extrapolated, a 40 MB parent wants half a gigabyte.

    Pinned with tracemalloc rather than RSS (deterministic for pure-Python allocation) and with a
    generous ceiling: a quarter of the file, which is ~48x below the old shape's ratio, so this
    reds on a materialising implementation and not on allocator noise.
    FIX-REVERT: read the whole file into a list -> peak exceeds the file size -> RED.
    """
    import tracemalloc

    rows = _rows()
    rows[0]["message"]["content"] = "x" * 2000  # fat rows: ~2 KB each
    big = rows * 500  # ~1 MB of transcript, 3000 rows
    src = _seed(tcfg, big)
    size = os.path.getsize(src)
    tracemalloc.start()
    path, n = transcripts.clone_for_fork(tcfg, P, B, CWD)
    _cur, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert path and n == len(big) + 1
    assert peak < size // 4, f"peak {peak} on a {size}-byte file: not streaming"


def test_fhf_16_every_decline_names_itself(tcfg, capsys):
    """All five declines were SILENT: the only signal was the absence of `forked_from` in the
    mapping, after the fact. My own nam_12 docstring is the standard the reviewer held this to —
    non-fatal is right, silent is not.
    FIX-REVERT: drop either print -> the reason is gone -> RED.
    """
    from cct.branch import _full_history_clone

    m = {"cwd": CWD}
    assert _full_history_clone(tcfg, m, P, B, "/somewhere/else") == ("", 0)
    assert "different directory" in capsys.readouterr().err

    off = Config.from_env({**tcfg.env, "CCT_FORK_FULL_HISTORY": "off"})
    assert _full_history_clone(off, m, P, B, CWD) == ("", 0)
    assert "CCT_FORK_FULL_HISTORY=off" in capsys.readouterr().err

    assert transcripts.clone_for_fork(tcfg, P, B, CWD) == ("", 0)  # no transcript seeded
    assert "no transcript yet" in capsys.readouterr().err
