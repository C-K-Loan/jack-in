"""Property: file mode (with and without the ids store) and DB mode keep the same mappings.

Generated sequences of spawn / resume / restart / roll / id-capture on throwaway stores:
the roll lineage `history` only grows (X6), no uuid is ever owned by two names (X5), and the
three store modes end in the same state with the same refusals.
"""

import os

import proptest_gens  # noqa: F401  (registers the hypothesis profile; import BEFORE @given)
import pytest
from conftest import Iso
from hypothesis import example, given
from hypothesis import strategies as st

from cct import db, mapping
from cct.config import Config
from cct.errors import CctError

NAMES = ("a", "b")
UUIDS = ("u1", "u2", "u3")
OP = st.tuples(
    st.sampled_from(["spawn", "roll", "capture"]), st.sampled_from(NAMES), st.sampled_from(UUIDS)
)
SEQ = st.lists(OP, min_size=1, max_size=12)


def _cfgs(iso):
    def env(label, **extra):
        d = os.path.join(iso.state_dir, label, "cct")
        return Config.from_env({**iso.env, "CCT_DIR": d, **extra})

    primary = env(
        "db",
        CCT_DB="on",
        CCT_DB_PRIMARY="local",
        CCT_HOST="primary",
        CCT_DB_STORES="orgs,mappings",
    )
    db.init(primary)
    return {
        "file+ids": env("fi"),
        "file": env("f", CCT_IDV2="off"),
        "db": primary,
    }


def _step(cfg, iso, op, name, uuid):
    """Apply one op; returns "ok", "skip" or "refused"."""
    cur = mapping.load(cfg, name)
    try:
        if op == "spawn":  # a fresh spawn, a resume and a restart are all one upsert
            mapping.upsert(cfg, name, cwd=iso.agent_root, engine="codex", uuid=uuid)
        elif cur is None:
            return "skip"
        elif op == "roll":  # resolve.py's repoint: new uuid + the grown lineage, one write
            hist = list(cur.get("history") or [])
            if cur.get("uuid"):
                hist.append({"uuid": cur["uuid"]})
            mapping.set_fields(cfg, name, uuid=uuid, history=hist, journal_op="repoint")
        else:  # codexid / opencodeid id capture: a bare uuid write
            mapping.set_fields(cfg, name, uuid=uuid, journal_op="codex-id")
    except CctError:
        return "refused"
    return "ok"


def _state(cfg):
    out = {}
    for n in NAMES:
        m = mapping.load(cfg, n)
        out[n] = None if m is None else (m.get("uuid") or "", list(m.get("history") or []))
    return out


@given(SEQ)
@example([("spawn", "a", "u1"), ("roll", "a", "u2"), ("spawn", "a", "")])  # X6
@example([("spawn", "a", "u1"), ("spawn", "b", ""), ("capture", "b", "u1")])  # X5
@example([("spawn", "a", "u1"), ("spawn", "b", "u2"), ("roll", "b", "u1")])  # X5 via the repoint
@example([("spawn", "b", ""), ("roll", "b", "u2")])  # a roll of a record with no uuid yet
def test_mapping_modes_keep_history_and_uuid_ownership(seq):
    iso = Iso()
    cfgs = _cfgs(iso)
    traces = {k: [] for k in cfgs}
    seen = {k: {n: [] for n in NAMES} for k in cfgs}
    for op, name, uuid in seq:
        for k, cfg in cfgs.items():
            traces[k].append(_step(cfg, iso, op, name, uuid))
            state = _state(cfg)
            owned = [v[0] for v in state.values() if v and v[0]]
            assert len(owned) == len(set(owned)), (k, state)  # no uuid owned by two names
            for n, v in state.items():
                hist = v[1] if v else []
                assert hist[: len(seen[k][n])] == seen[k][n], (k, n, hist)  # history only grows
                seen[k][n] = hist
    assert traces["file"] == traces["file+ids"] == traces["db"]
    assert _state(cfgs["file"]) == _state(cfgs["file+ids"]) == _state(cfgs["db"])


def test_codex_capture_of_an_owned_uuid_is_drift_not_a_second_owner():
    from cct import codexid

    iso = Iso()
    cfg = _cfgs(iso)["file"]
    mapping.upsert(cfg, "a", cwd=iso.agent_root, engine="codex", uuid="u1")
    mapping.upsert(cfg, "b", cwd=iso.agent_root, engine="codex")
    stored, note = codexid._reconcile(cfg, "b", "u1")
    assert stored == "" and "already mapped" in note
    assert not mapping.load(cfg, "b")["uuid"]


@pytest.mark.parametrize("ids", ["on", "off"])
def test_a_file_mode_respawn_on_the_default_server_drops_the_old_tmux_socket(tmp_path, ids):
    """The recorded server proves who a session is (#1619): a stale one must not outlive a spawn."""
    env = {"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "cct"), "CCT_PROFILE": os.devnull}
    cfg = Config.from_env({**env, "CCT_IDV2": ids, "CCT_TEST_MODE": "1"})
    mapping.upsert(cfg, "a", cwd=str(tmp_path), engine="codex", uuid="u1")
    old = str(tmp_path / "gone-server")  # no server answers there
    mapping.set_fields(cfg, "a", tmux_socket=old, codex_id_drift="x")
    assert mapping.load(cfg, "a")["tmux_socket"] == old
    mapping.upsert(cfg, "a", cwd=str(tmp_path), engine="codex", uuid="u1")
    m = mapping.load(cfg, "a")
    assert "tmux_socket" not in m
    assert m["codex_id_drift"] == "x"  # every other rider still survives the spawn (X6)
