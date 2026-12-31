"""Session identity: "one live identity per name", "a live session owns an active mapping", and
"no name is a dead end". MODEL (the spawn path is tmux + files + three processes).

Part 1, the spawn race. One name x; two spawners (`cct x`, or a send reviving x), one archiver
(`cct archive x`, or the TTL sweep after its kill). A spawner, as merged for W9 (#1004, #1012):
  resolve   read mapping + tmux, decide fresh/resume, mint a uuid if fresh     NO lock
  lock      take `spawn-locks/x.lock` (cct/spawnlock.py), then look at tmux AGAIN: x came up
            while we waited -> AlreadyUpError, mapping untouched   (lifecycle.create_session)
  upsert    mapping.upsert; refused if the identity is archived
  tmux      `tmux new-session -s x`, then the lock is released
The archiver (mapping.archive_mapping): takes the same lock NON-blocking and refuses "is being
spawned"; else under the mapping locks: refuse if live, else move the identity to the archive.
  mode "file": a second fresh upsert would overwrite the uuid (mapping.py)
  mode "db":   the primary refuses it (dbmappings.py); host-b runs this mode
Properties:
  uuid_agrees   a live x runs the conversation its mapping names
  live_is_owned a live x has an active mapping (else: send and attach are refused "archived",
                unarchive is refused "live"; only kill gets out)
`lock=False` is the code before W9 (baseline 9f581d60): kept so the suite shows the model still
SEES the race when the lock is taken away. The same race on the real `cct`: formal/spawn_chaos.py.
Not modelled: a kill between the two spawners (the loser then starts with the uuid it resolved
before it waited).

Part 2, the name states {N0 none, N1 active, N2 archived, N4 active + a DIFFERENT archived}, with
the transition table read from mapping.py (refuse_archived :848-892, archive_source :896-925):
  no_dead_end   from every reachable state the name can be archived again without renaming it

Run: python3 -m formal.identity
"""

from __future__ import annotations

from typing import NamedTuple

from formal import mc


class St(NamedTuple):
    map: str = ""  # uuid in the ACTIVE mapping ("" = none)
    arch: bool = False  # the identity sits in the archive store
    live: str = ""  # uuid the running engine was started with ("" = not live)
    sp: tuple = (("resolve", ""), ("resolve", ""))  # per spawner: (pc, uuid)
    ar: str = "start"
    lock: str = ""  # the per-name spawn lock (fix only)


def make_step(mode: str, lock: bool = True):
    def step(s: St):
        for i in (0, 1):
            pc, u = s.sp[i]
            who = f"spawn{i}"

            def to(t: St, pc: str, u: str = u, i=i) -> St:
                return t._replace(sp=t.sp[:i] + ((pc, u),) + t.sp[i + 1 :])

            if pc == "resolve" and not s.live and not s.arch:
                uid = s.map if s.map else f"U{i}"  # a mapped name resumes its uuid, a free one mints
                yield f"{who}: resolve ({'resume' if s.map else 'fresh'} {uid})", to(s, "lock" if lock else "upsert", uid)
            elif pc == "lock" and not s.lock:
                if s.live:  # the re-check under the lock (#1012)
                    yield f"{who}: lock, x came up while it waited: joins, mapping untouched", to(s, "end")
                else:
                    yield f"{who}: takes the spawn lock, x still not live", to(s._replace(lock=who), "upsert")
            elif pc == "upsert":
                if s.arch:
                    yield f"{who}: upsert refused (archived)", to(s._replace(lock=""), "end")
                elif mode == "db" and s.map and s.map != u:
                    yield f"{who}: upsert refused by the primary", to(s._replace(lock=""), "end")
                else:
                    yield f"{who}: upsert uuid={u}", to(s._replace(map=u), "tmux")
            elif pc == "tmux":
                if s.live:
                    yield f"{who}: new-session fails (duplicate session), rc 3", to(s._replace(lock=""), "end")
                else:
                    yield f"{who}: new-session, engine runs {u}", to(s._replace(live=u, lock=""), "end")
        if s.ar == "start" and s.lock:
            yield "archive: refused, x is being spawned", s._replace(ar="end")
        elif s.ar == "start" and s.map and not s.live:
            yield "archive: not live, identity moved to the archive", s._replace(map="", arch=True, ar="end")

    return step


def uuid_agrees(s: St) -> bool:
    return not (s.live and s.map and s.live != s.map)


def live_is_owned(s: St) -> bool:
    return not (s.live and not s.map)


def test_spawn_lock_closes_both() -> None:
    """PROOF for the merged code (W9): both properties, both modes, a free and a mapped name. Also
    no spawner ever sees "duplicate session", and the lock is free when everyone is done."""
    props = {
        "uuid_agrees": uuid_agrees,
        "live_is_owned": live_is_owned,
        "lock_released": lambda s: not (s.lock and all(pc == "end" for pc, _ in s.sp)),
    }
    edges = {"no_duplicate_session": lambda _a, label, _b: "duplicate session" not in label}
    for mode in ("file", "db"):
        for init in (St(), St(map="U")):
            mc.must_hold(f"identity {mode} mode, spawn lock", mc.check([init], make_step(mode), props, edge_props=edges))


def test_without_the_lock_the_model_sees_the_race() -> None:
    """The baseline's counterexamples, kept as the model's own regression test: take the lock away
    and the checker must find them again (a model that cannot fail proves nothing)."""
    r = mc.check([St()], make_step("file", lock=False), {"uuid_agrees": uuid_agrees})
    mc.must_fail("identity file mode, no lock: uuid_agrees", r, "uuid_agrees")
    print("   " + " ; ".join(label for label, _ in r.trace[1:]))
    for mode in ("file", "db"):
        r = mc.check([St(map="U")], make_step(mode, lock=False), {"live_is_owned": live_is_owned})
        mc.must_fail(f"identity {mode} mode, no lock: live_is_owned", r, "live_is_owned")
        print("   " + " ; ".join(label for label, _ in r.trace[1:]))


# ── part 2: name states ─────────────────────────────────────────────────────────────────────────
def names(rename: bool, fix: bool):
    def step(n: str):
        if n == "N0":
            yield "spawn", "N1"
        elif n == "N1":
            yield "archive", "N2"
            if rename:
                yield "rename x -> y", "N0"
        elif n == "N2":
            yield "unarchive", "N1"
            if not fix:
                yield "spawn --force-new-identity", "N4"  # mapping.py:889; `--new` alone is refused at :870
        elif n == "N4":
            yield "send / kill / restart / spawn", "N4"  # archive, unarchive, TTL reap, move: refused (:922-925)
            if rename:
                yield "rename x -> y", "N2"

    return step


def test_name_dead_end() -> None:
    """COUNTEREXAMPLE today (work order W12): N4 can never be archived again (live: the two
    qa-bench records on host-b); only a rename gets out. With the fix the state does not exist."""
    r = mc.check(["N0"], names(False, False), goal=lambda n: n == "N2")
    mc.must_fail("identity name states: no_dead_end", r, "goal unreachable")
    print("   " + " ; ".join(f"{label} -> {st}" for label, st in r.trace[1:]))
    mc.must_hold("identity name states with W12", mc.check(["N0"], names(False, True), goal=lambda n: n == "N2"))


if __name__ == "__main__":
    test_spawn_lock_closes_both()
    test_without_the_lock_the_model_sees_the_race()
    test_name_dead_end()
