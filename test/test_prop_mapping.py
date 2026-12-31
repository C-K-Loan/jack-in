"""What a spawn may and may not change in a mapping (Fable lane 4, implicit invariants; theme 3).

`mapping.compose_spawn` is the one pure function every spawn, resume and restart goes through
(file mode and, field for field, the primary). The rules below are relied on by every reader of a
mapping and stated only in scattered comments:

  I1  the name written is the name asked for, and a spawn that names no uuid keeps the recorded
      one (a resume can never lose or swap the conversation by omission);
  I2  the sticky fields are never erased by leaving them out, and a value that is given wins;
  I3  what an agent was renamed from is history: once recorded it never changes. Who spawned it
      is carried too, until a spawn passes another one (only a NEW conversation does);
  I4  `account`, `mcp` and `pty` keep their three states: None keeps, a value writes (an empty
      account and `mcp=False` clear, `pty=False` is recorded);
  I5  composing twice with the same arguments changes nothing (a retried spawn is harmless).

Counterexamples X5 (uuid uniqueness is checked by `upsert` only) and X6 (a resume drops
`history`), file mode, were filed in reviews/FABLE-INVARIANTS-2026-12-23.md and are fixed
(#1415). The two tests at the end pin the fixes.
"""

import contextlib

import proptest_gens  # noqa: F401  (registers and loads the gate / deep profile)
import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from cct import codexid, mapping
from cct.config import Config
from cct.errors import CctError

STICKY = ("engine", "model", "effort", "project", "fleet")
WORD = st.sampled_from(["", "a", "b"])
PREV = st.fixed_dictionaries(
    {},
    optional={
        "uuid": st.sampled_from(["", "u-old", None]),
        **dict.fromkeys(STICKY, st.sampled_from(["", "old", None])),
        "account": st.sampled_from(["", "acct", None]),
        "tags": st.lists(WORD, max_size=2),
        "former_name": WORD,
        "spawned_by": WORD,
        "engine_cmd": WORD,
        "mcp": st.booleans(),
        "pty": st.booleans(),
    },
)
ARGS = st.fixed_dictionaries(
    {"cwd": st.just("/w"), "started_at": st.just(7.0)},
    optional={
        "uuid": st.sampled_from(["", "u-new"]),
        **dict.fromkeys(STICKY, st.sampled_from(["", "new"])),
        "account": st.sampled_from(["", "other", None]),
        "tags": st.none() | st.lists(WORD, max_size=2),
        "spawned_by": WORD,
        "engine_cmd": WORD,
        "mcp": st.sampled_from([None, True, False]),
        "pty": st.sampled_from([None, True, False]),
    },
)


@given(PREV, ARGS)
@example(
    {"uuid": "u-old", "spawned_by": "a", "former_name": "b", "mcp": True, "pty": False},
    {"cwd": "/w"},
)
@example({"account": "acct", "mcp": True}, {"cwd": "/w", "account": "", "mcp": False, "pty": False})
def test_i1_to_i5_a_spawn_keeps_what_it_does_not_name(prev, args):
    m = mapping.compose_spawn("x", prev, **args)
    assert m["tmux_name"] == "x"
    assert m["uuid"] == (args.get("uuid") or prev.get("uuid") or "")  # I1
    for k in STICKY:  # I2
        assert m[k] == (args.get(k) or prev.get(k) or "")
    assert m["tags"] == (args["tags"] if args.get("tags") is not None else prev.get("tags") or [])
    assert m.get("former_name", "") == prev.get("former_name", "")  # I3
    assert m.get("spawned_by", "") == (args.get("spawned_by") or prev.get("spawned_by", ""))
    assert m.get("engine_cmd", "") == (args.get("engine_cmd") or prev.get("engine_cmd", ""))
    acct = args.get("account")  # I4
    assert m["account"] == (acct if acct is not None else prev.get("account") or "")
    mcp = args.get("mcp")
    assert m.get("mcp", False) == (mcp if mcp is not None else bool(prev.get("mcp")))
    pty = args.get("pty")
    assert m.get("pty") == (pty if pty is not None else prev.get("pty"))
    assert mapping.compose_spawn("x", m, **args) == m  # I5


MODES = [{}, {"CCT_IDS": "1"}]  # file mode, without and with the ids store
U = "11111111-1111-4111-8111-111111111111"


def _cfg(tmp_path, mode):
    env = {"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "cct"), "CCT_ROOT": str(tmp_path)}
    return Config.from_env({**env, **mode})


@pytest.mark.parametrize("mode", MODES)
def test_x5_an_id_capture_never_gives_two_names_one_conversation(tmp_path, mode):
    cfg = _cfg(tmp_path, mode)
    mapping.upsert(cfg, "a", cwd=str(tmp_path), uuid=U, engine="codex")
    mapping.upsert(cfg, "b", cwd=str(tmp_path), engine="codex")
    with contextlib.suppress(CctError):  # the fix may refuse or record drift; both are fine
        codexid._reconcile(cfg, "b", U)
    assert mapping.uuid_owner(cfg, U, exclude="a") is None


@pytest.mark.parametrize("mode", MODES)
def test_x6_a_plain_resume_keeps_the_history_of_a_rolled_session(tmp_path, mode):
    cfg = _cfg(tmp_path, mode)
    mapping.upsert(cfg, "a", cwd=str(tmp_path), uuid="u1", engine="claude")
    mapping.set_fields(cfg, "a", uuid="u2", history=[{"uuid": "u1"}], journal_op="repoint")
    mapping.upsert(cfg, "a", cwd=str(tmp_path), resume_status="ok")
    assert mapping.load(cfg, "a").get("history") == [{"uuid": "u1"}]
