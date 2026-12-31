"""Every journaled identity write replays, and a field write never creates a name (X7, X8).

X8: `journal.replay` skips an op that is not in STORE_OPS, so a writer using an unlisted op was
journaled and then lost by replay and by `cct journal compact`. The source scan walks every write
site; the property runs the real writers and compares replay with the store on disk.
X7: `mapping.set_fields` on a name with no mapping created one. Every caller but headless register
means an existing agent, and several hold a name that a rename can retire under them.
"""

import ast
import json
import os
import pathlib
import tempfile
import types

import proptest_gens  # noqa: F401  (registers and loads the gate / deep profile)
import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from cct import codexid, cwdmig, fleet, ids, journal, mapping, opencodeid, registry, rename
from cct.config import Config
from cct.errors import EXIT_FAILED, CctError, NoMappingError

ROOT = pathlib.Path(__file__).resolve().parent.parent
MODES = [{}, {"CCT_IDV2": "off"}]


def _cfg(tmp, **env):
    """A Config whose home, store and profile are all inside `tmp`."""
    tmp = str(tmp)
    return Config.from_env(
        {"HOME": tmp, "CCT_DIR": f"{tmp}/cct", "CCT_PROFILE": f"{tmp}/none", "CCT_ROOT": tmp, **env}
    )


def _uuid(n):
    return f"00000000-0000-4000-8000-{n:012d}"


# ── X8: the source scan ─────────────────────────────────────────────────────
# Where the op of a write is not a literal, it is one of these: a parameter handed on by the two
# writers (their own callers are scanned), or journal.store_op(), which only returns known ops.
PASS_ON = {"op", "journal_op"}
OP_ARG = {"append_event": 1, "_journal_write": 3}  # position of the op argument


def _is_store_op(node):
    return isinstance(node, ast.Constant) and node.value in journal.STORE_OPS


def _unreplayable(src):
    """Line numbers of the journal writes in `src` whose op replay may not know."""
    bad = []
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Call):
            fn = getattr(node.func, "attr", getattr(node.func, "id", ""))
            ops = [k.value for k in node.keywords if k.arg == "journal_op"]
            if fn in OP_ARG:
                ops += node.args[OP_ARG[fn] : OP_ARG[fn] + 1]
                ops += [k.value for k in node.keywords if k.arg == "op"]
            bad += [
                node.lineno
                for op in ops
                if not _is_store_op(op) and not (isinstance(op, ast.Name) and op.id in PASS_ON)
            ]
            if fn == "append_annotation" and any(k.arg == "post_image" for k in node.keywords):
                bad.append(node.lineno)  # a post-image in an annotation is a write replay skips
        elif isinstance(node, ast.FunctionDef):
            a = node.args
            pairs = [*zip(a.kwonlyargs, a.kw_defaults, strict=True)]
            bad += [
                node.lineno
                for arg, dflt in pairs
                if arg.arg == "journal_op" and dflt is not None and not _is_store_op(dflt)
            ]
    return bad


@pytest.mark.srcscan
def test_x8_every_journal_write_site_uses_an_op_that_replays():
    files = [p for d in ("cct", "plugins", "dash") for p in (ROOT / d).rglob("*.py")]
    sources = {p: p.read_text(encoding="utf-8") for p in files}
    sites = {p: s for p, s in sources.items() if "journal_op" in s or "append_" in s}
    assert {"mapping.py", "codexid.py", "opencodeid.py", "headless.py"} <= {p.name for p in sites}
    assert [f"{p.relative_to(ROOT)}:{n}" for p, s in sites.items() for n in _unreplayable(s)] == []


@pytest.mark.srcscan
@pytest.mark.parametrize(
    ("src", "bad"),
    [
        ("set_fields(c, n, journal_op='codex-id')", []),
        ("set_fields(c, n, journal_op='new-op')", [1]),
        ("m.set_fields(c, n, journal_op=pick())", [1]),
        ("journal.append_event(c, 'new-op', i, r)", [1]),
        ("journal.append_event(c, cct_uuid=i, post_image=r, op='new-op')", [1]),
        ("_journal_write(c, r, i, 'new-op')", [1]),
        ("_journal_write(c, r, i, journal_op)", []),
        ("journal.append_annotation(c, 'kill', i, post_image=r)", [1]),
        ("journal.append_annotation(c, 'kill', i)", []),
        ("def f(*, journal_op='new-op', x): pass", [1]),
        ("def f(*, journal_op='spawn', x): pass", []),
    ],
)
def test_x8_the_scan_sees_each_kind_of_write_site(src, bad):
    assert _unreplayable(src) == bad


def test_x8_an_op_from_another_build_is_journaled_as_repoint():
    assert journal.store_op("codex-id") == "codex-id"
    assert [journal.store_op(op) for op in ("later-op", None, ["spawn"])] == ["repoint"] * 3


# ── X8: replay equals the live store ────────────────────────────────────────
NAMES = ("a", "b", "c")
name = st.sampled_from(NAMES)
VERBS = [
    "spawn", "codex-id", "drift", "agree", "opencode-id", "headless", "repoint",
    "archive", "unarchive", "compact", "rotate",
]  # fmt: skip
OPS = st.lists(
    st.one_of(
        st.tuples(st.sampled_from(VERBS), name, st.just("")),
        st.tuples(st.just("rename"), name, name),
    ),
    max_size=14,
)


class Store:
    """The real writers over a throwaway store; an op that does not apply is a CctError."""

    def __init__(self, tmp):
        self.cfg, self.serial = _cfg(tmp), 0

    def new(self):
        self.serial += 1
        return _uuid(self.serial)

    def step(self, verb, n, arg):
        cfg = self.cfg
        if verb == "spawn":
            mapping.upsert(cfg, n, cwd="/w", engine="codex")
        elif verb in ("codex-id", "drift"):
            codexid._reconcile(cfg, n, self.new())
        elif verb == "agree":
            codexid._reconcile(cfg, n, str((mapping.load(cfg, n) or {}).get("uuid") or ""))
        elif verb == "opencode-id":
            mapping.set_fields(cfg, n, uuid=self.new(), journal_op="opencode-id")
        elif verb == "headless":
            mapping.set_fields(
                cfg, n, journal_op="headless-register", create=True, tmux_name=n, kind="call"
            )
        elif verb == "repoint":
            mapping.set_fields(cfg, n, cwd="/other")
        elif verb == "rename":
            mapping.rename_mapping(cfg, n, arg)
        elif verb == "archive":
            mapping.archive_mapping(cfg, n, why="test", check=lambda _m: None)
        elif verb == "unarchive":
            mapping.archive_mapping(cfg, n, restore=True, check=lambda _m: None)
        elif verb == "compact":
            journal.compact(cfg)
        else:
            journal.rotate(cfg, force=True)


@given(OPS)
@example([("spawn", "a", ""), ("codex-id", "a", "")])
@example([("spawn", "a", ""), ("codex-id", "a", ""), ("drift", "a", ""), ("agree", "a", "")])
@example([("spawn", "a", ""), ("opencode-id", "a", ""), ("compact", "a", "")])
@example([("headless", "a", ""), ("rotate", "a", "")])
@example([("spawn", "a", ""), ("rename", "a", "c"), ("codex-id", "a", ""), ("repoint", "a", "")])
@example([("spawn", "a", ""), ("archive", "a", ""), ("rotate", "a", ""), ("unarchive", "a", "")])
def test_x8_replay_equals_the_live_store_after_any_ops(steps):
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(tmp)
        for verb, n, arg in steps:
            before = set(mapping.all_names(store.cfg))
            try:
                store.step(verb, n, arg)
            except CctError:
                assert set(mapping.all_names(store.cfg)) == before  # a refusal creates nothing
            new = set(mapping.all_names(store.cfg)) - before
            assert not new or verb in ("spawn", "headless", "unarchive", "rename")  # X7
        assert journal.replay(store.cfg) == dict(ids.iter_raw_records(store.cfg))


# ── X8: a checkpoint an older build folded without the four ops ─────────────
def _old_checkpoint(cfg, *, records):
    """The checkpoint an older build wrote at the current tail: no `ops`, some events missing."""
    os.makedirs(cfg.journal_dir, exist_ok=True)
    with open(journal.checkpoint_path(cfg), "w", encoding="utf-8") as fh:
        json.dump({"as_of": journal.tail_seq(cfg), "records": records}, fh)


@pytest.mark.parametrize("where", ["active", "sealed", "pruned"])
def test_x8_a_lossy_old_checkpoint_is_folded_again_from_the_events_on_disk(tmp_path, where):
    cfg = _cfg(tmp_path)
    journal.append_event(cfg, "spawn", "u1", {"name": "a", "uuid": ""})
    lossy = {"u1": {"name": "a", "uuid": "", "journal_seq": 2}, "old": {"name": "o"}}
    journal.append_event(cfg, "codex-id", "u1", {"name": "a", "uuid": "U"})
    if where != "active":
        journal.rotate(cfg, force=True)
    if where == "pruned":
        journal.rotate(cfg, force=True)
        assert len(journal.prune(cfg, keep=0)) == 2
    _old_checkpoint(cfg, records=lossy)
    want = {"u1": {"name": "a", "uuid": "U", "journal_seq": 3}, "old": {"name": "o"}}
    assert journal.replay(cfg) == want
    journal.compact(cfg)  # and the next compact stores the repaired fold
    ck = json.loads(pathlib.Path(journal.checkpoint_path(cfg)).read_text(encoding="utf-8"))
    assert ck["records"] == want and set(ck["ops"]) == journal.STORE_OPS


@pytest.mark.parametrize("compact_first", [False, True])
def test_x8_a_crash_between_the_seal_and_the_rename_loses_no_sealed_segment(
    tmp_path, monkeypatch, compact_first
):
    """The newest seal has no segment file yet: that is an unfinished rotation, not a gap."""
    cfg = _cfg(tmp_path)
    store = Store(tmp_path)
    for n in NAMES:  # one sealed segment per agent, each ending in an op the old build skipped
        store.step("spawn", n, "")
        store.step("codex-id", n, "")
        if n != "c":
            store.step("rotate", n, "")

    def crash(*_a):
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(journal, "_finish_seal", crash)  # the seal line is written, the rename is not
        with pytest.raises(KeyboardInterrupt):
            journal.rotate(cfg, force=True)
    assert len(journal.read_seals(cfg)) == 3 and not os.path.exists(journal.segment_path(cfg, 3))
    disk = dict(ids.iter_raw_records(cfg))
    cid = mapping.load(cfg, "a")["cct_uuid"]
    stale = {**disk[cid], "engine_uuid": "", "journal_seq": disk[cid]["journal_seq"] - 1}
    _old_checkpoint(cfg, records={cid: stale})  # `a` stale, `b` and `c` missing
    if compact_first:  # a compact stamps the full `ops`, so a loss here would be permanent
        journal.compact(cfg)
    assert journal.replay(cfg) == disk
    store.step("repoint", "b", "")  # the next append finishes the rotation
    assert os.path.exists(journal.segment_path(cfg, 3))
    assert journal.replay(cfg) == dict(ids.iter_raw_records(cfg))


def test_x8_a_missing_segment_or_a_lost_tail_never_brings_older_events_back(tmp_path):
    cfg = _cfg(tmp_path)
    journal.append_event(cfg, "spawn", "u1", {"name": "first"})
    journal.rotate(cfg, force=True)
    journal.append_event(cfg, "rename", "u1", {"name": "second"})
    journal.rotate(cfg, force=True)
    newest = {"u1": {"name": "second", "journal_seq": 4}}
    _old_checkpoint(cfg, records=newest)
    os.rename(journal.segment_path(cfg, 2), tmp_path / "gone")  # a gap: segment 1 is not read
    assert journal.replay(cfg) == newest
    late = {"u1": {"name": "third", "journal_seq": 90}}
    with open(journal.checkpoint_path(cfg), "w", encoding="utf-8") as fh:
        json.dump({"as_of": 90, "records": late}, fh)
    journal.append_event(cfg, "spawn", "u1", {"name": "older"})
    assert journal.replay(cfg) == late  # the journal ends before the checkpoint: it stands


# ── X7: a stale name is refused, and each caller copes ──────────────────────
@pytest.mark.parametrize("mode", MODES)
def test_x7_a_field_write_never_creates_a_name(tmp_path, mode):
    cfg = _cfg(tmp_path, **mode)
    mapping.upsert(cfg, "a", cwd="/w", engine="codex")
    mapping.rename_mapping(cfg, "a", "c")
    seen = len(journal.read_events(cfg))
    with pytest.raises(NoMappingError, match="no saved agent 'a'") as e:
        mapping.set_fields(cfg, "a", merge=lambda _prev: {"fleet": "f"})
    assert e.value.exit_code == EXIT_FAILED
    assert codexid._reconcile(cfg, "a", _uuid(1)) == (_uuid(1), "")  # the late id capture
    assert mapping.all_names(cfg) == ["c"] and len(journal.read_events(cfg)) == seen
    assert codexid._reconcile(cfg, "c", _uuid(1)) == (_uuid(1), "")
    assert mapping.load(cfg, "c")["uuid"] == _uuid(1)
    out = mapping.set_fields(cfg, "h", create=True, tmux_name="h", kind="call")
    assert out["kind"] == "call" and mapping.load(cfg, "h")["kind"] == "call"


def test_x7_a_mirror_left_by_a_crashed_rename_is_not_an_agent(tmp_path):
    cfg = _cfg(tmp_path)
    mapping.upsert(cfg, "a", cwd="/w", uuid=_uuid(1), engine="codex")
    stale = pathlib.Path(mapping.path(cfg, "a")).read_bytes()
    mapping.rename_mapping(cfg, "a", "c")
    pathlib.Path(mapping.path(cfg, "a")).write_bytes(stale)  # died before the unlink
    with pytest.raises(NoMappingError, match="it is 'c' now"):
        mapping.set_fields(cfg, "a", fleet="f")
    assert [r["name"] for _cid, r in ids.iter_raw_records(cfg)] == ["c"]


def test_x7_a_mirror_whose_record_is_lost_is_still_the_agent(tmp_path):
    cfg = _cfg(tmp_path)
    cid = mapping.upsert(cfg, "a", cwd="/w", uuid=_uuid(1), engine="codex")["cct_uuid"]
    os.rename(ids.record_path(cfg, cid), tmp_path / "lost")
    assert mapping.set_fields(cfg, "a", fleet="f")["uuid"] == _uuid(1)


def _renamed_first(monkeypatch, mod, attr="set_fields"):
    """Let a rename a -> z win the race: it lands right before the first write to `a`."""
    real = getattr(mod, attr)

    def late(cfg, n, *args, **kw):
        if n == "a":
            mapping.rename_mapping(cfg, "a", "z")
        return real(cfg, n, *args, **kw)

    monkeypatch.setattr(mod, attr, late)


def test_x7_list_callers_skip_the_renamed_agent_and_finish_the_rest(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    for n in ("a", "b"):
        mapping.upsert(cfg, n, cwd="/w", engine="codex", fleet="old")
    with monkeypatch.context() as m:
        _renamed_first(m, mapping)
        rename._retag_fleet(cfg, "old", "new")
    assert {n: mapping.load(cfg, n)["fleet"] for n in mapping.all_names(cfg)} == {
        "b": "new",
        "z": "old",
    }
    mapping.rename_mapping(cfg, "z", "a")
    with monkeypatch.context() as m:
        _renamed_first(m, mapping)
        changes = [types.SimpleNamespace(where=n, old="/w", new="/x") for n in ("a", "b")]
        assert cwdmig._apply_mappings(cfg, changes) == (1, 1)
    assert mapping.all_names(cfg) == ["b", "z"] and mapping.load(cfg, "b")["cwd"] == "/x"


def test_x7_late_captures_and_the_fleet_heal_leave_no_ghost(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    mapping.upsert(cfg, "a", cwd="/w", engine="opencode")
    monkeypatch.setattr(registry, "ambiguous_fleets", lambda _c: {})
    monkeypatch.setattr(registry, "fleet_by_agent", lambda _c: {"a": "f"})
    monkeypatch.setattr(opencodeid, "find", lambda *_a: "ses_x")
    monkeypatch.setattr(codexid, "session_id_for_pane", lambda *_a, **_k: _uuid(9))
    got = []
    for write in (
        lambda: codexid.capture(cfg, "a", 1),
        lambda: ids.reconcile_fleet(cfg, apply=True),
        lambda: opencodeid.backstop(cfg, "a"),
    ):
        with monkeypatch.context() as m:
            _renamed_first(m, mapping)
            got.append(write())
        assert mapping.all_names(cfg) == ["z"]
        mapping.rename_mapping(cfg, "z", "a")
    assert got[0] == (_uuid(9), "")  # the pane's id is still reported, just not recorded


def test_x7_register_from_an_unmapped_session_writes_the_roster_only(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(fleet, "self_session_name", lambda *_a: "plain")
    world = types.SimpleNamespace(cwd=lambda: "/w", has_live=lambda _n: False)
    assert fleet.register(cfg, world, "work", project="proj", fleet="f") == 0
    assert "has no saved agent record" in capsys.readouterr().err
    assert mapping.all_names(cfg) == []
    rows = registry.load(cfg, "proj")["agents"].values()
    assert [(r["name"], r["fleet"]) for r in rows] == [("plain", "f")]
