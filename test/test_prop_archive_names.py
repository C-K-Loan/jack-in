"""Bug-class properties: `cct archive` takes a STORED name as it is, and never takes a path.

Old mapping files carry names no spawn would accept today (capitals, spaces, dots, other
scripts). `archive.run` is driven for real over the file store in the sandbox, on generated
names of that kind and on generated path-like strings:

  L1  a stored mapping is archived and unarchived under its literal name, whatever characters the
      name holds and whether or not it has a session id: after the archive the name is reserved
      and no longer active, after the unarchive the mapping is back with every field it had
      (#161: the name went through the spawn-name check, so a legacy mapping could not be
      archived at all, and one without a session id raised in the pty-owner lookup)
  L2  a string that is not one filename component (empty, `.`, `..`, anything with a slash or a
      NUL) is refused as a usage error for both verbs, and no file under the state dir is
      created, moved or changed (#161: the price of dropping the spawn-name check must not be a
      path that reaches the store)
"""

import io
import itertools
import os

import proptest_gens as g
import pytest
from conftest import FakeWorld, Iso
from hypothesis import example, given
from hypothesis import strategies as st

from cct import archive, mapping
from cct.errors import EXIT_USAGE, CctError

_seq = itertools.count()
# one filename component: no slash, no NUL, no control characters; never `.` or `..` because the
# harness prefix comes first
TAIL = st.text(
    st.characters(codec="utf-8", exclude_categories=["Cc", "Cs"], exclude_characters="/"),
    min_size=1,
    max_size=12,
)
WORD = st.text("abZ9. -", min_size=1, max_size=5)
PATHLIKE = st.one_of(
    st.sampled_from(["", ".", "..", "/", "../x", "x/", "/abs/x", "x\0y", "\0"]),
    st.builds("{}/{}".format, WORD, WORD),
    st.builds("{}\0{}".format, WORD, WORD),
)


@pytest.fixture(scope="module")
def box():
    box = Iso()
    yield box
    box.kill_server()


def _tree(root):
    """Every file under `root` with its size and mtime (what a stray write would change)."""
    seen = {}
    for folder, _dirs, files in os.walk(root):
        for fn in files:
            st_ = os.stat(os.path.join(folder, fn))
            seen[os.path.join(folder, fn)] = (st_.st_size, st_.st_mtime_ns)
    return seen


@g.BUGPROP
@given(TAIL, st.booleans())
@example("Legacy Name.v1", True)  # 161: capitals, a space and a dot
@example("Old_Agent", False)  # 161: no session id, so the name itself is the pty identity
@example("x.json", True)
def test_l1_a_stored_name_is_archived_and_restored_as_it_is(box, tail, has_uuid):
    cfg, world, n = box.cfg, FakeWorld(box.cfg), next(_seq)
    name = box.name(tail)
    uuid = f"22222222-2222-4222-8222-{n:012d}" if has_uuid else ""
    box.write_mapping(name, uuid=uuid, model=f"m{n}")
    before = mapping.load(cfg, name)

    assert archive.run(cfg, world, [name], out=io.StringIO()) == 0
    assert name not in mapping.all_names(cfg)
    assert name in mapping.archived_names(cfg)
    assert archive.run(cfg, world, [name], restore=True, out=io.StringIO()) == 0
    after = mapping.load(cfg, name)
    assert name not in mapping.archived_names(cfg)
    assert {k: after[k] for k in before} == before


@g.BUGPROP
@given(PATHLIKE, st.booleans())
@example("../sessions/x", False)
def test_l2_a_path_is_refused_and_nothing_is_touched(box, target, restore):
    cfg, world = box.cfg, FakeWorld(box.cfg)
    box.write_mapping(box.name("bystander"), uuid="33333333-3333-4333-8333-333333333333")
    before = _tree(box.state_dir)
    with pytest.raises(CctError) as refused:
        archive.run(cfg, world, [target], restore=restore, out=io.StringIO())
    assert refused.value.exit_code == EXIT_USAGE
    assert "must be a stored name, not a path" in str(refused.value)
    assert _tree(box.state_dir) == before
