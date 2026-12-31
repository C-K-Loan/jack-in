"""Bug-class property: an import that cannot reach the state its file describes (#1448, B5).

`cct org import <file>` makes the org registry say what a file says: which fleet is in which org
(an org is a cell: its fleets share a box and its rules) and which fleet is a sub-fleet of which.
The primary refuses to move either end of a linked pair, and until #1448 the import never removed
a link, so a file that moved a sub-fleet, turned a pair around or dropped a link could not be
imported at all. The fix states the rules: a link goes first when it is in the file's way,
`--replace` makes the registry equal the file, and a merge never unlinks a fleet the file does not
mention (the primary then refuses the move, and says so).

Generated: pairs of registries over three orgs and five fleets with sub-fleet links (one hop,
same org, with and without a kind). The first is built on a real primary, the second is imported
as a file, with `--replace` or as a merge; the result is read back from the primary.

  I1  `--replace` gives exactly the file: every org, every fleet's org, every link and its kind,
      and nothing else
  I2  a merge gives the file's fleets and links, keeps every fleet and org the file does not
      mention, and removes a link only when it is in the file's way; when it must refuse (a
      sub-fleet the file does not mention hangs on a fleet the file moves or makes a sub-fleet),
      nothing at all is changed
  I3  importing the same file again has nothing to do
"""

import contextlib
import io
import tempfile

from hypothesis import example, given, settings
from hypothesis import strategies as st

from cct import db
from cct.config import Config
from cct.errors import CctError

BUGPROP = settings(derandomize=True, database=None, deadline=None, max_examples=150)

ORGS, FLEETS = ["Aorg", "Borg", "Corg"], ["f1", "f2", "f3", "f4", "f5"]


def _registry(orgs, places, wishes):
    """A valid registry (orgs, {fleet: org}, {sub: (parent, kind)}) from free draws."""
    fleets = {f: orgs[n % len(orgs)] for f, n in places.items()}
    links = {}
    for sub, parent, kind in wishes:
        ends = {sub, parent} <= set(fleets) and sub != parent and fleets[sub] == fleets[parent]
        taken = {p for p, _ in links.values()}
        if ends and sub not in taken and sub not in links and parent not in links:
            links[sub] = (parent, kind)
    return sorted(orgs), fleets, links


FLEET = st.sampled_from(FLEETS)
REGISTRY = st.builds(
    _registry,
    st.lists(st.sampled_from(ORGS), min_size=1, max_size=3, unique=True),
    st.dictionaries(FLEET, st.integers(0, 2), max_size=5),
    st.lists(st.tuples(FLEET, FLEET, st.sampled_from(["", "bench"])), max_size=3),
)


def _file(registry):
    """The registry as the v1 orgs document `cct org import` reads."""
    orgs, fleets, links = registry
    rows = []
    for org in orgs:
        mine = {f: link for f, link in links.items() if fleets[f] == org}
        rows.append(
            {
                "org": org,
                "fleets": sorted(f for f in fleets if fleets[f] == org),
                "fleet_parents": {f: parent for f, (parent, _) in mine.items()},
                "fleet_kinds": {f: kind for f, (_, kind) in mine.items() if kind},
            }
        )
    return {"v": 1, "orgs": rows}


def _read(cfg):
    """The registry as the primary holds it now."""
    with contextlib.closing(db.open_read(cfg)) as con:
        rows = db.orgs_doc(con)["orgs"]
    fleets = {f: row["org"] for row in rows for f in row["fleets"]}
    links = {
        f: (parent, row.get("fleet_kinds", {}).get(f, ""))
        for row in rows
        for f, parent in row.get("fleet_parents", {}).items()
    }
    return sorted(row["org"] for row in rows), fleets, links


def _import(cfg, registry, *, replace):
    """One `cct org import [--replace]`: (how many changes it planned, was it refused)."""
    ops, _ = db.import_ops(cfg, _file(registry), writer="t@h", replace=replace)
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            db.apply(cfg, ops, atomic=True)
    except CctError:
        return len(ops), True
    return len(ops), False


def _merged(cur, want):
    """What a merge of `want` into `cur` must give, or None when it must refuse."""
    (orgs, fleets, links), (w_orgs, w_fleets, w_links) = cur, want
    moves = {f for f in w_fleets if f in fleets and fleets[f] != w_fleets[f]}
    w_parents = {parent for parent, _ in w_links.values()}
    kept = {}
    for sub, (parent, kind) in links.items():
        in_the_way = bool({sub, parent} & moves) or sub in w_parents or parent in w_links
        if sub not in w_fleets and (parent in moves or parent in w_links):
            return None
        if not (in_the_way and sub in w_fleets):
            kept[sub] = (parent, kind)
    return sorted(set(orgs) | set(w_orgs)), {**fleets, **w_fleets}, {**kept, **w_links}


PAIR = {"f1": 0, "f2": 0, "f3": 0}
LINKED = (["Aorg", "Borg"], PAIR, [("f2", "f1", "bench")])


@BUGPROP
@given(REGISTRY, REGISTRY, st.booleans())
@example(_registry(*LINKED), _registry(["Aorg", "Borg"], PAIR, []), True)  # a dropped link
@example(_registry(*LINKED), _registry(["Aorg", "Borg"], PAIR, []), False)  # ...a merge keeps it
@example(_registry(*LINKED), _registry(["Borg", "Aorg"], {**PAIR, "f2": 1}, []), False)  # moved
@example(_registry(*LINKED), _registry(["Aorg"], PAIR, [("f1", "f2", "")]), False)  # turned
@example(_registry(*LINKED), _registry(["Borg"], PAIR, [("f2", "f1", "bench")]), False)  # a pair
@example(_registry(*LINKED), _registry(["Borg"], {"f1": 0}, []), False)  # refused: f2 hangs on
@example(_registry(*LINKED), _registry(["Borg"], {"f1": 0}, []), True)
@example(_registry(*LINKED), _registry(["Aorg"], {"f1": 0, "f3": 0}, [("f1", "f3", "")]), False)
@example(_registry(*LINKED), _registry(["Aorg"], PAIR, [("f3", "f2", "")]), False)  # one hop
@example(_registry(*LINKED), _registry(["Aorg"], PAIR, [("f1", "f3", "")]), False)  # a parent
@example(_registry(*LINKED), _registry(["Aorg"], PAIR, [("f1", "f3", "")]), True)  # becomes a sub
@example(_registry(*LINKED), _registry(["Aorg"], PAIR, [("f2", "f1", "")]), False)  # another kind
@example(_registry(*LINKED), _registry(["Aorg"], PAIR, [("f2", "f1", "")]), True)
def test_i1_i2_i3_an_import_reaches_the_state_its_file_describes(cur, want, replace):
    with tempfile.TemporaryDirectory(prefix="oi-") as tmp:
        cfg = Config.from_env(
            {
                "HOME": tmp,
                "CCT_DIR": f"{tmp}/cct",
                "CCT_DB": "on",
                "CCT_DB_PRIMARY": "local",
                "CCT_HOST": "sandbox",
                "CCT_TEST_MODE": "1",
            }
        )
        db.init(cfg)
        built = _import(cfg, cur, replace=True)
        start = _read(cfg)
        planned, refused = _import(cfg, want, replace=replace)
        got = _read(cfg)
        again = _import(cfg, want, replace=replace)
        still = _read(cfg)
    case = (cur, want, replace)
    assert (built[1], start) == (False, cur), case  # the first registry is itself an import
    expected = want if replace else _merged(cur, want)
    if expected is None:
        assert (refused, got, planned > 0) == (True, cur, True), case  # I2: refused whole
    else:
        assert (refused, got) == (False, expected), case  # I1, I2
        assert (again, still) == ((0, False), expected), case  # I3
