"""CLU section — the cct cluster program (TEST_SPEC §70).

U0 is the R1 NAME-ONLY QUERY, and it is a prerequisite rather than a convenience. Measured on
this host: `ls --json` 16.58s / 457KB against `all_names` 17.1ms (~970x), because ls's cost
scales with the BIG host and the big host is the one you stand on -- the original sketch assumed
the remote hop was expensive and the measurement inverted that (host-b 360ms, mac 362ms). A
completion path on a 100ms budget cannot refresh inline at 16.58s, so without this verb the
slice cache's staleness stops being a tunable and becomes the whole design.

THE WHOLE UNIT IS AN ABSENCE: no World, no tmux, no adopt scan. That is what makes it cheap and
what makes it structurally read-only, which is the single new failure mode the cluster design
names for U0 -- "a READ that mutates", by creating a dir or writing an index.
"""

import json
import os

import pytest

from cct import fleet
from cct.config import Config
from cct.errors import CctError

pytestmark = pytest.mark.integration


def test_clu_01_the_name_query_emits_exactly_the_mapped_names(iso):
    """CLU-01 [I] one name per line, the MAPPED set, and nothing the expensive path adds.

    Seeded with three mapped rows across all three states plus ONE ADOPTABLE transcript. The
    adoptable must NOT appear: R5 measured that adoptable rows hold no tmux session name, which
    is why they were ruled out of the collision namespace -- so the query that feeds the cluster
    index must not invent names for them. Asserting the exact set also pins the cheap path
    against reunification with `fleet.ls`, whose output carries headers, columns and adoptables.
    """
    root = iso.agent_root
    live = iso.name("clu-live")
    iso.raw_session(live)
    uuid_l, _ = iso.seed_transcript(root, title=live)
    iso.write_mapping(live, uuid=uuid_l, cwd=root)

    dorm = iso.name("clu-dorm")
    uuid_d, _ = iso.seed_transcript(root, title=dorm)
    iso.write_mapping(dorm, uuid=uuid_d, cwd=root)

    broke = iso.name("clu-broke")
    iso.write_mapping(broke, uuid="00000000-0000-4000-8000-000000000000", cwd=root)

    adopt = iso.name("clu-adoptable")
    iso.seed_transcript(root, title=adopt)  # transcript only: NO mapping, so NO name

    r = iso.run("ls", "--names", check=0)
    got = [x for x in r.stdout.splitlines() if x.strip()]
    assert sorted(got) == sorted([live, dorm, broke]), got
    assert adopt not in got, "an adoptable holds no name (R5); the query must not invent one"
    assert got == sorted(got), "the contract is a SORTED list, so a diff between hosts is stable"


def test_clu_02_names_refuses_every_flag_it_cannot_honour(iso):
    """CLU-02 [I] --names honours --json and REFUSES the rest, naming each one.

    SND-24's rule applied to a flag of my own: a flag accepted for a verb must reach its body or
    be refused. The name query has no table to render and no scope to narrow -- it is the whole
    mapping store by definition -- so silently dropping `--all` or `--table` would be the exact
    defect that rule exists for, and `ls --josn` (CLI-HARDEN c) is the same shape one flag over.
    """
    for bad in ("--all", "--unscoped", "--table", "--plain"):
        r = iso.run("ls", "--names", bad, check=None)
        assert r.returncode == 1, f"{bad} must be refused, not ignored (rc {r.returncode})"
        assert "--names does not combine with" in r.stderr
        assert bad in r.stderr, "the refusal must NAME the flag it is refusing"
    ok = iso.run("ls", "--names", "--json", check=0)
    assert isinstance(json.loads(ok.stdout), list), "--json is the one combination it honours"


def test_clu_03_the_query_creates_nothing_and_survives_a_store_that_never_existed(iso, tmp_path):
    """CLU-03 [I] THE U0 GUARD: a read that mutates is the unit's only new failure mode.

    Pointed at a map dir that does not exist -- which is also the fresh-host and single-node
    case -- the query must return cleanly, emit nothing, and CREATE NOTHING. `all_names` catches
    OSError and returns the empty set, so the absence of any `ensure_dirs` on this path is the
    guard; this test is what keeps the absence true, since nothing else would notice a dir
    appearing.
    """
    import io as _io

    # POSITIVE CONTROL FIRST, and it is not optional (cct-rev-lastact): every assertion below is
    # satisfiable by an `ls_names` that IGNORES CCT_MAP_DIR -- rc 0 if it never looked, empty
    # output if it read some other path, and `not missing.exists()` precisely BECAUSE nothing
    # looked at it. So the negative result only means "looked and created nothing" once the knob
    # is shown to be LIVE. Same shape as the control-set rule: a control that can pass for a
    # second reason tests nothing.
    populated = tmp_path / "store"
    populated.mkdir()
    (populated / "clu-knob-probe.json").write_text("{}")
    live_cfg = Config.from_env(dict(iso.env, CCT_MAP_DIR=str(populated)))
    probe = _io.StringIO()
    assert fleet.ls_names(live_cfg, out=probe) == 0
    assert "clu-knob-probe" in probe.getvalue(), (
        "CCT_MAP_DIR does not reach the query, so the empty-store result below proves nothing"
    )

    missing = tmp_path / "no-such-store"
    cfg = Config.from_env(dict(iso.env, CCT_MAP_DIR=str(missing)))
    buf = _io.StringIO()
    rc = fleet.ls_names(cfg, out=buf)
    assert rc == 0 and buf.getvalue() == ""
    assert not missing.exists(), "a READ created the store dir -- the one thing U0 must not do"
    assert not os.path.exists(os.path.join(str(missing), "ids")), "nor the ids dir"


def test_clu_04_names_is_advertised_where_a_user_would_look(iso):
    """CLU-04 [I] the flag appears in the ls synopsis, so it is findable.

    SND-23's rule: `--file` shipped working and undiscoverable, and `--from` had been
    undiscoverable since RMT-11, because a usage string is a separate literal from the parser and
    drift between them is silent. ls advertised neither `--table` nor `--plain` before this unit,
    which is the same gap one verb over -- both are named here too, since this is the section
    being touched.
    """
    out = iso.run("--help", check=0).stdout + iso.run("ls", "--josn", check=None).stderr
    assert "--names" in out, "a flag nobody can find cannot be reached for"
    # by its verb: another verb's usage may say `| ls`
    syn = next(
        ln
        for ln in iso.run("--help", check=0).stdout.splitlines()
        if ln.lstrip().startswith("cct ls ")
    )
    for flag in ("--names", "--table", "--plain"):
        assert flag in syn, f"{flag} is accepted by ls and not advertised: {syn!r}"


# ── U1: cross-host routing from cached slices ───────────────────────────────


def _cfg(iso, tmp_path, slot="cctdir"):
    """A cfg whose SLICE CACHE is per-test but whose LOCAL MAPPING is still iso's.

    map_dir defaults to <cct_dir>/sessions (config.py), so moving CCT_DIR for the cache
    silently moves the local name store too -- and a test that does that routes names it
    believes are local, because the local authority it is checking against is empty.
    """
    return Config.from_env(
        dict(
            iso.env,
            CCT_DIR=str(tmp_path / slot),
            CCT_MAP_DIR=Config.from_env(iso.env).map_dir,
        )
    )


def _hosts(cfg, *names):
    """Write the hosts registry (remote.list_hosts' only input) and return cfg."""
    import os as _os

    from cct import remote

    _os.makedirs(cfg.cct_dir, exist_ok=True)
    with open(remote.hosts_file(cfg), "w") as fh:
        fh.write("".join(f"{n}\n" for n in names))
    return cfg


def _same_fleet(monkeypatch, *hosts):
    """The central DB shows the name in ONE fleet on every given host: the same agent (HRT-12)."""
    from cct import remotels

    rows = [{"host": h, "fleet": "f", "state": "", "mtime": 0.0} for h in hosts]
    monkeypatch.setattr(remotels, "remote_agents", lambda *_a, **_k: rows)


def _no_ssh(monkeypatch):
    """Make ANY ssh hop a test failure, and hand back the (empty) call log.

    A route that is supposed to cost zero round-trips cannot be verified by timing it; the
    only honest assertion is that the transport was never entered.
    """
    from cct import remote

    calls = []

    def boom(cfg, host, remote_args, **kw):
        calls.append((host, remote_args))
        raise AssertionError(f"ssh hop to {host} on a path that must cost none: {remote_args}")

    monkeypatch.setattr(remote, "run", boom)
    return calls


def _answers(monkeypatch, table):
    """Fake the R1 query: {host: [names]}; a host absent from the table does not answer."""
    import json as _json
    import subprocess

    from cct import remote

    seen = []

    def fake(cfg, host, remote_args, **kw):
        seen.append((host, remote_args))
        if host not in table:
            return subprocess.CompletedProcess([], 255, "", "ssh: connect timeout")
        return subprocess.CompletedProcess([], 0, _json.dumps(table[host]), "")

    monkeypatch.setattr(remote, "run", fake)
    return seen


def test_clu_05_single_node_is_structurally_inert(iso, tmp_path, monkeypatch):
    """CLU-05 [I] no hosts configured: no ssh, no dirs, no opinion -- and the knob is LIVE.

    THE BINDING CONSTRAINT of the whole program. Note the positive control, for the same
    reason CLU-03 needs one: `route() is None` plus `not exists()` is satisfied by a module
    that does nothing at all, so the empty-cluster result only means something once the SAME
    cfg shape is shown to route when a host does claim the name.
    """
    from cct import cluster

    cfg = _cfg(iso, tmp_path)
    _no_ssh(monkeypatch)

    # no hosts file at all -- the single-node case
    assert cluster.route(cfg, "anything") is None
    assert not os.path.exists(cluster.index_dir(cfg)), "a read created the slice dir"
    assert not os.path.exists(os.path.join(cfg.cct_dir, "cluster")), "a read created cluster/"

    # POSITIVE CONTROL: same cfg, one host, one cached slice -> it DOES route, with no ssh.
    _hosts(cfg, "mac")
    cluster.write_slice(cfg, "mac", ["clu-u1-probe"])
    assert cluster.route(cfg, "clu-u1-probe") == "mac", (
        "routing is dead in this cfg, so the inert result above proves nothing"
    )


def test_clu_06_reading_a_slice_creates_nothing(iso, tmp_path):
    """CLU-06 [I] read_slice on a cold host makes no dir, no file, no lock.

    jsonio.locked() does makedirs on the lock path, so a slice read written the obvious way
    (lock, read, maybe write) would create the index dir on a pure read -- the exact "a READ
    that mutates" mode the design names. Slices are replaced WHOLESALE, so there is nothing
    to lock and the read stays a plain open.
    """
    from cct import cluster

    cfg = _cfg(iso, tmp_path)
    assert cluster.read_slice(cfg, "mac") is None
    assert not os.path.exists(cluster.index_dir(cfg))
    assert not os.path.exists(cluster.slice_path(cfg, "mac") + ".lock"), "a read took a lock"

    cluster.write_slice(cfg, "mac", ["b", "a", "a"])
    sl = cluster.read_slice(cfg, "mac")
    assert sl is not None and sl["names"] == ["a", "b"], sl
    assert sl["host"] == "mac" and sl["fetched_at"] > 0


def test_clu_07_two_claimants_refuse_and_name_both_hosts(iso, tmp_path, monkeypatch):
    """CLU-07 [I] the one genuinely new loss class: never auto-pick between claimants.

    A names-only slice cannot tell live from dormant (liveness is the tmux work U0 removed),
    so picking would be a guess, and the thing it would be guessing at is WHICH SESSION gets
    the message. The refusal lists every host and teaches host:name, which the design keeps
    as the disambiguator.
    """
    from cct import cluster
    from cct.errors import EXIT_FAILED, CctError

    cfg = _hosts(_cfg(iso, tmp_path), "mac", "clo")
    _no_ssh(monkeypatch)
    cluster.write_slice(cfg, "mac", ["twin"])
    cluster.write_slice(cfg, "clo", ["twin"])

    with pytest.raises(CctError) as ei:
        cluster.route(cfg, "twin")
    msg = str(ei.value)
    assert ei.value.exit_code == EXIT_FAILED, ei.value.exit_code
    assert "mac:twin" in msg and "clo:twin" in msg, msg
    assert "host:name" in msg, "the refusal must teach the disambiguator"

    # and a SINGLE claimant in the same cfg still routes -- the refusal is about ambiguity,
    # not about having two hosts configured.
    # A name NOTHING claims: the miss path runs for real now that there is no cache-only mode
    # (CFG-06 -- the `probe=False` kwarg it used to take was a test-only API on a product
    # function), so the fan-out has to answer instead of being forbidden to happen.
    _answers(monkeypatch, {"mac": ["twin"], "clo": ["twin"]})
    assert cluster.route(cfg, "only-on-mac") is None
    _no_ssh(monkeypatch)
    cluster.write_slice(cfg, "mac", ["twin", "solo"])
    cluster.write_slice(cfg, "clo", ["twin"])
    assert cluster.route(cfg, "solo") == "mac"


def test_clu_08_the_kill_switch_reverts_to_pure_local(iso, tmp_path, monkeypatch):
    """CLU-08 [I] CCT_CLUSTER=off: no routing, no ssh, no refusal -- as if the module were gone.

    Both arms matter. The OFF arm must not even REFUSE on two claimants, because the whole
    point of a rollback is that the pre-U1 behaviour returns -- and pre-U1, a bare name that
    two hosts happen to share resolved locally without comment.
    """
    from cct import cluster

    base = dict(_cfg(iso, tmp_path).env)
    on = _hosts(Config.from_env(base), "mac", "clo")
    _no_ssh(monkeypatch)
    cluster.write_slice(on, "mac", ["gone"])
    cluster.write_slice(on, "clo", ["gone"])

    off = Config.from_env(dict(base, CCT_CLUSTER="off"))
    assert cluster.route(off, "gone") is None, "the kill-switch did not stop resolution"
    assert cluster.reroute_after_miss(off, "gone", "mac") is None

    # POSITIVE CONTROL: with the knob unset the very same slices REFUSE, so the None above is
    # the switch working and not an empty cache.
    from cct.errors import CctError

    with pytest.raises(CctError, match="'gone' is claimed by 2 hosts"):
        cluster.route(Config.from_env(base), "gone")


def test_clu_09_fan_out_only_on_a_miss(iso, tmp_path, monkeypatch):
    """CLU-09 [I] a cached hit pays nothing; only a MISS asks the network.

    The latency mode the design names: a fan-out on every resolution makes a typo cost one
    connect timeout per host. The cache hit is asserted by the transport never being entered.
    """
    from cct import cluster

    cfg = _hosts(_cfg(iso, tmp_path), "mac", "clo")
    cluster.write_slice(cfg, "mac", ["cached"])

    _no_ssh(monkeypatch)
    assert cluster.route(cfg, "cached") == "mac"  # no ssh, or _no_ssh would have raised

    seen = _answers(monkeypatch, {"clo": ["fresh-on-clo"], "mac": ["cached"]})
    assert cluster.route(cfg, "fresh-on-clo") == "clo"
    assert sorted(h for h, _ in seen) == ["clo", "mac"], seen
    assert all(a[:2] == ["ls", "--names"] for _, a in seen), "the fan-out must use the R1 verb"
    # the fan-out REFRESHED the slices it got, so the same name is now a cache hit
    _no_ssh(monkeypatch)
    assert cluster.route(cfg, "fresh-on-clo") == "clo"


def test_clu_10_an_unreachable_host_is_not_evidence_of_absence(iso, tmp_path, monkeypatch):
    """CLU-10 [I] a host that does not answer must never read as "the name is not there".

    The silence-is-absence trap. A sleeping mac returns rc 255; concluding "no claimant" from
    that and spawning locally is how the invariant U2 turns on gets violated by its own cache.
    A host that failed keeps whatever slice it had, but a stale one no longer routes on its own:
    past the TTL the host has to answer and still list the name.
    """
    import time

    from cct import cluster
    from cct.errors import CctError

    cfg = _hosts(_cfg(iso, tmp_path), "mac", "clo")
    # mac's view is ancient but it is the only view there is
    cluster.write_slice(cfg, "mac", ["old-name"])
    sp = cluster.slice_path(cfg, "mac")
    sl = cluster.read_slice(cfg, "mac")
    assert sl is not None
    sl["fetched_at"] = time.time() - 86400
    with open(sp, "w") as fh:
        import json as _json

        _json.dump(sl, fh)

    # nobody answers: the old view is not routed on, and silence does not DELETE mac's claim
    _answers(monkeypatch, {})
    with pytest.raises(CctError, match="not creating a second"):
        cluster.route(cfg, "old-name")
    assert cluster.read_slice(cfg, "mac") is not None, "silence wiped a slice"


def test_clu_11_the_one_retry_is_rc3_only(iso, tmp_path, monkeypatch):
    """CLU-11 [I] re-addressing a refused hop is safe; re-addressing an UNCONFIRMED one doubles it.

    rc 3 is the far end refusing before it typed anything, so nothing landed. rc 5 means the
    message may already sit in that pane -- the rc-5 boundary, where nothing re-sends. rc 0
    obviously never retries. The guard is asserted through the CLI helper, because the rc is
    what the helper is handed and the branch is where the mistake would live.
    """
    from cct import cluster
    from cct.cli import _cluster_reroute_once
    from cct.errors import EXIT_FAILED, EXIT_OK, EXIT_UNCONFIRMED

    cfg = _hosts(_cfg(iso, tmp_path), "mac", "clo")
    _answers(monkeypatch, {"mac": [], "clo": ["moved"]})
    _same_fleet(monkeypatch, "mac", "clo")

    assert _cluster_reroute_once(cfg, "moved", "mac", EXIT_FAILED, routed=True) == "clo"
    for rc in (EXIT_UNCONFIRMED, EXIT_OK, 1, 2, 6):
        assert _cluster_reroute_once(cfg, "moved", "mac", rc, routed=True) is None, rc
    # a host:name the USER typed is their address, not ours to correct
    assert _cluster_reroute_once(cfg, "moved", "mac", EXIT_FAILED, routed=False) is None
    # and never back to the host that just refused
    _answers(monkeypatch, {"mac": ["moved"], "clo": []})
    assert _cluster_reroute_once(cfg, "moved", "mac", EXIT_FAILED, routed=True) is None
    assert cluster.enabled(cfg)


def test_clu_12_a_name_this_host_knows_is_never_routed_away(iso, tmp_path, monkeypatch):
    """CLU-12 [I] locality is STRUCTURAL: the hook sits behind the local authority.

    Asked in the same two parts messaging.send asks it in -- a record OR a live pane -- so
    there is no third notion of "known here" to drift. A local record wins even when a peer
    claims the same name, which is also why U1 does NOT implement prefer-live: beating a
    dormant local row with a live remote one needs state this slice does not carry.
    """
    from cct import cluster
    from cct.cli import _cluster_route_send_target
    from cct.resolve import World

    cfg = _hosts(_cfg(iso, tmp_path), "mac")
    cluster.write_slice(cfg, "mac", ["shared-name", "only-remote"])
    _no_ssh(monkeypatch)

    known = iso.name("shared-name")
    iso.write_mapping(known, uuid="00000000-0000-4000-8000-00000000000c", cwd=iso.agent_root)
    cluster.write_slice(cfg, "mac", [known, "only-remote"])

    world = World(cfg)
    assert _cluster_route_send_target(cfg, world, known) == (known, False), (
        "a name with a LOCAL record was routed away"
    )
    # POSITIVE CONTROL: the only-remote name in the same cfg DOES get rewritten
    assert _cluster_route_send_target(cfg, world, "only-remote") == ("mac:only-remote", True)
    # an explicit host:name is passed through untouched and not marked as ours
    assert _cluster_route_send_target(cfg, world, "clo:thing") == ("clo:thing", False)


def test_clu_13_every_spawn_shaping_field_turns_routing_off(iso):
    """CLU-13 [I] `cct foo --engine codex` STATES an intent to create; no remote evidence beats it.

    _SPAWN_SHAPING is written as a positive list precisely so a field added to SpawnArgs later
    shows up as a missing name rather than as silent routing -- so this pins that claim against
    the dataclass instead of restating it. Without the second half, a new field would sail
    through and `cct foo --newflag` would attach to a peer's session.
    """
    import dataclasses

    from cct.cli import _SPAWN_SHAPING, _bare_name_invocation
    from cct.resolve import SpawnArgs

    assert _bare_name_invocation(SpawnArgs(positionals=["foo"]))
    assert _bare_name_invocation(SpawnArgs(positionals=["foo"], detach=True)), (
        "--detach only says 'not my terminal', and headless implies it"
    )
    assert not _bare_name_invocation(SpawnArgs(positionals=[]))
    assert not _bare_name_invocation(SpawnArgs(positionals=["a", "b"]))

    for f in _SPAWN_SHAPING:
        sa = SpawnArgs(positionals=["foo"])
        cur = getattr(sa, f)
        setattr(sa, f, ["x"] if isinstance(cur, list) else (True if cur is False else "x"))
        assert not _bare_name_invocation(sa), f"{f} did not stop routing"

    known = {f.name for f in dataclasses.fields(SpawnArgs)}
    # engine_cmd is NOT a flag: no parser sets it, only the revive path (messaging) hands it in,
    # so it can never be typed after a bare name and has no routing intent to state.
    unclassified = known - set(_SPAWN_SHAPING) - {"positionals", "detach", "engine_cmd"}
    assert not unclassified, (
        f"SpawnArgs grew {sorted(unclassified)}: decide whether each one states an intent to "
        f"CREATE (add to _SPAWN_SHAPING) or not (add to this test's allowlist). Left "
        f"unclassified, `cct <name> --{sorted(unclassified)[0]}` silently routes to a peer."
    )


def test_clu_14_a_peer_that_answers_badly_is_a_miss_not_a_crash(iso, tmp_path, monkeypatch):
    """CLU-14 [I] every degraded answer degrades to "no claim": garbage in, None out.

    THE CASE THAT WILL ACTUALLY HAPPEN is the second one: a peer running a cct older than U0
    does not know `ls --names`, so its stdout is a usage error rather than JSON. A resolver
    that assumed JSON would traceback on contact with a host that is merely out of date --
    during a rollout, which is exactly when the cluster spans two versions.
    """
    import subprocess

    from cct import cluster, remote

    cfg = _hosts(_cfg(iso, tmp_path), "mac")

    def answer(rc, out):
        monkeypatch.setattr(
            remote, "run", lambda *a, **k: subprocess.CompletedProcess([], rc, out, "")
        )

    answer(0, "cct ls: unknown flag --names")  # an OLD peer: not JSON at all
    assert cluster.route(cfg, "x") is None
    answer(0, '{"not": "a list"}')  # JSON, wrong shape
    assert cluster.route(cfg, "x") is None
    answer(0, "[1, 2, 3]")  # a list, wrong element type
    assert cluster.route(cfg, "x") is None
    answer(255, "")  # unreachable
    assert cluster.route(cfg, "x") is None
    assert cluster.read_slice(cfg, "mac") is None, "a bad answer was cached as a slice"

    # a sender-side deadline raises rather than returning an rc, and that is still a miss
    def boom(*a, **k):
        from cct.errors import failed

        raise failed("cct: the remote hop to 'mac' exceeded the sender-side deadline")

    monkeypatch.setattr(remote, "run", boom)
    assert cluster.route(cfg, "x") is None

    # POSITIVE CONTROL for all five: a well-formed answer in the same cfg DOES claim.
    answer(0, '["real-name"]')
    assert cluster.route(cfg, "real-name") == "mac"

    # a corrupt fetched_at reads as infinitely old -- still usable, never a crash
    sl = cluster.read_slice(cfg, "mac")
    assert sl is not None
    sl["fetched_at"] = "not-a-number"
    with open(cluster.slice_path(cfg, "mac"), "w") as fh:
        json.dump(sl, fh)
    claim = cluster.claims(cfg, "real-name")
    assert claim and claim[0].age == float("inf") and not claim[0].fresh

    # garbage TTL falls back to the default instead of poisoning every freshness check
    assert cluster.ttl_seconds(Config.from_env(dict(iso.env, CCT_CLUSTER_TTL="soon"))) == 900.0
    assert cluster.ttl_seconds(Config.from_env(dict(iso.env, CCT_CLUSTER_TTL="-5"))) == 900.0
    assert cluster.ttl_seconds(Config.from_env(dict(iso.env, CCT_CLUSTER_TTL="30"))) == 30.0

    # fan_out over NO hosts is a required guard, not defensive padding: max_workers=min(4, 0)
    # is 0, and ThreadPoolExecutor raises on that.
    assert cluster.fan_out(cfg, []) == {}

    # and the tripwire the other cases rely on is itself live -- a detector that never fires
    # proves nothing about the paths asserted to not reach it.
    calls = _no_ssh(monkeypatch)
    with pytest.raises(AssertionError, match="must cost none"):
        remote.run(cfg, "mac", ["ls"])
    assert calls == [("mac", ["ls"])]


def test_clu_15_ambiguity_found_by_the_fan_out_refuses_too(iso, tmp_path, monkeypatch):
    """CLU-15 [I] the refusal cannot live on the cache path alone.

    CLU-07 covers two claimants already in the cache. A name absent from every slice reaches
    the SECOND decision point, after the live fan-out -- and that is the path a just-spawned
    duplicate arrives on, so a refusal implemented only before the fan-out would miss the
    freshest and most likely collision there is.
    """
    from cct import cluster
    from cct.errors import CctError

    cfg = _hosts(_cfg(iso, tmp_path), "mac", "clo")
    _answers(monkeypatch, {"mac": ["born-twice"], "clo": ["born-twice"]})
    with pytest.raises(CctError, match="claimed by 2 hosts"):
        cluster.route(cfg, "born-twice")

    # the retry path has the same second decision point, for the same reason
    cfg3 = _hosts(_cfg(iso, tmp_path, "three"), "mac", "clo", "third")
    _answers(monkeypatch, {"clo": ["twin"], "third": ["twin"], "mac": []})
    with pytest.raises(CctError, match="claimed by 2 hosts"):
        cluster.reroute_after_miss(cfg3, "twin", "mac")

    # and with no hosts at all the retry is inert, like every other cluster entry point
    # a SEPARATE cct dir, because a cfg sharing this tmp_path would read the hosts file
    # written above and the "inert" assertion would pass for the wrong reason
    assert cluster.reroute_after_miss(_cfg(iso, tmp_path, "bare"), "twin", "mac") is None


class _Exec(Exception):
    """Stands in for execvp, which never returns in production."""


def test_clu_16_a_bare_name_that_lives_on_a_peer_goes_there(iso, monkeypatch):
    """CLU-16 [I] the attach path: `cct <name>` for a name only a peer has.

    Both arms, because they are different promises. With a terminal cct EXECS into the remote
    attach; headless -- which every agent-driven invocation is -- it cannot, so it prints the
    address and exits 0 instead of wedging on an attach it has no tty for (#48a). The note
    names `cct --new <name>` either way, because "this name exists elsewhere" must not become
    "you cannot have it here".
    """
    from cct import cli, cluster, remote
    from cct.resolve import Resolution

    _hosts(iso.cfg, "mac")
    cluster.write_slice(iso.cfg, "mac", ["peer-only"])
    _answers(
        monkeypatch, {"mac": ["peer-only"]}
    )  # hermetic: a refresh must not ssh to the real `mac`
    monkeypatch.setattr(
        cli, "resolve", lambda cfg, world, sa: Resolution(name="peer-only", mode="fresh", notes=[])
    )

    rec = []

    def fake_attach(cfg, host, name):
        rec.append((host, name))
        raise _Exec

    monkeypatch.setattr(remote, "attach", fake_attach)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    with pytest.raises(_Exec):
        cli.cmd_spawn(iso.cfg, ["peer-only"])
    assert rec == [("mac", "peer-only")], rec

    # headless: no tty to attach with, so say where it is and leave rc 0
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    rec.clear()
    assert cli.cmd_spawn(iso.cfg, ["peer-only"]) == 0
    assert rec == [], "headless must not exec an attach it has no terminal for"

    # POSITIVE CONTROL: a name no peer claims still spawns locally, so the two arms above are
    # about the CLAIM and not about cmd_spawn having stopped spawning.
    monkeypatch.setattr(
        cli, "resolve", lambda cfg, world, sa: Resolution(name="nobody-has", mode="fresh", notes=[])
    )
    made = []
    monkeypatch.setattr(cli.lifecycle, "create_session", lambda *a, **k: made.append(a[2].name))
    assert cli.cmd_spawn(iso.cfg, ["nobody-has"]) == 0
    assert made == ["nobody-has"], made


def test_clu_17_the_two_boundaries_a_removal_cannot_pin(iso, monkeypatch):
    """CLU-17 [I] two BOUNDARIES, not two more guards (docs/GATE.md standing widening rule).

    A removal proves a guard exists somewhere; only a widening says where it stops. Both of
    these survived every case above, which is the rule's whole point.

    1. THE KILL-SWITCH IS READ CASE- AND WHITESPACE-INSENSITIVELY. An operator reaching for a
       rollback types `CCT_CLUSTER=OFF` as readily as `=off`, and a rollback that silently does
       not apply is worse than no rollback, because the revert gets believed.
    2. "KNOWN HERE" IS A RECORD *OR* A LIVE PANE. A raw tmux session with no mapping is the
       second half alone -- an adopted-but-unmapped session is exactly that -- so checking only
       the mapping would route away a name whose session is running on this host.
    """
    from cct import cluster
    from cct.cli import _cluster_route_send_target
    from cct.resolve import World

    for spelling in ("off", "OFF", "Off", " off ", "off\n"):
        cfg = Config.from_env(dict(iso.env, CCT_CLUSTER=spelling))
        assert not cluster.enabled(cfg), f"CCT_CLUSTER={spelling!r} did not disable routing"
    for spelling in ("", "on", "yes", "0", "offish"):
        cfg = Config.from_env(dict(iso.env, CCT_CLUSTER=spelling))
        assert cluster.enabled(cfg), f"CCT_CLUSTER={spelling!r} must NOT disable routing"

    # a LIVE pane with no mapping at all -- the half of the local authority a mapping-only
    # check would miss
    raw = iso.name("clu-raw")
    iso.raw_session(raw)
    _hosts(iso.cfg, "mac")
    cluster.write_slice(iso.cfg, "mac", [raw, "clu-not-here"])
    _no_ssh(monkeypatch)

    world = World(iso.cfg)
    assert world.has_live(raw) and not world.mapping(raw), (
        "fixture drifted: this case needs a live pane that has NO mapping"
    )
    assert _cluster_route_send_target(iso.cfg, world, raw) == (raw, False), (
        "a live pane on THIS host was routed to a peer"
    )
    # POSITIVE CONTROL: the other name in the same slice does route, so the line above is about
    # the live pane and not about routing being off in this cfg.
    assert _cluster_route_send_target(iso.cfg, world, "clu-not-here") == ("mac:clu-not-here", True)


def test_clu_18_the_retry_actually_re_sends_through_cmd_send(iso, monkeypatch):
    """CLU-18 [I] the rc-3 reroute end to end, not just the decision helper.

    CLU-11 pins WHICH rc may retry; this pins that the retry then HAPPENS -- a second hop, to
    the other host, carrying the same message. Separate cases because the decision and the
    delivery fail independently: a correct predicate whose result is dropped looks exactly
    like a correct implementation from the helper's side.
    """
    from cct import cli, cluster, remote, where
    from cct.errors import EXIT_FAILED, EXIT_OK

    _hosts(iso.cfg, "mac", "clo")
    _same_fleet(monkeypatch, "mac", "clo")
    monkeypatch.setattr(where, "locate", lambda *_a: where.Where("here"))  # the slices route
    cluster.write_slice(iso.cfg, "mac", ["wandered"])  # the stale view that misroutes
    _answers(monkeypatch, {"mac": [], "clo": ["wandered"]})  # the refreshed truth

    sends = []

    def fake_send(cfg, host, name, msg, **kw):
        sends.append((host, name, msg))
        return EXIT_FAILED if host == "mac" else EXIT_OK

    monkeypatch.setattr(remote, "send", fake_send)
    rc = cli.cmd_send(iso.cfg, ["wandered", "hello", "there"])
    assert rc == EXIT_OK, rc
    assert sends == [
        ("mac", "wandered", "hello there"),
        ("clo", "wandered", "hello there"),
    ], sends

    # AND THE OTHER DIRECTION: an UNCONFIRMED first hop is never re-sent, so the caller sees
    # rc 5 and exactly ONE hop. This is the half that would double a message.
    from cct.errors import EXIT_UNCONFIRMED

    # A FRESH NAME, and clo's slice reset: the fan-out above left clo claiming "wandered", so
    # reusing it here would hit the two-claimant REFUSAL instead of the rc-5 path -- passing
    # for the wrong reason in the one case whose whole point is that nothing re-sends.
    cluster.write_slice(iso.cfg, "mac", ["only-mac-has"])
    cluster.write_slice(iso.cfg, "clo", [])
    sends.clear()
    monkeypatch.setattr(remote, "send", lambda *a, **k: (sends.append(a[1]), EXIT_UNCONFIRMED)[1])
    assert cli.cmd_send(iso.cfg, ["only-mac-has", "hi"]) == EXIT_UNCONFIRMED
    assert sends == ["mac"], f"an unconfirmed send was re-routed: {sends}"


def test_clu_19_a_stale_claimant_that_never_answered_is_not_retried(iso, tmp_path, monkeypatch):
    """CLU-19 [I] the retry goes only to a host the AUTHORITY confirmed, never off a stale slice.

    This is the load-bearing half of `c.host in got` (cct-rev-lastact ruling 2026-10-22). The
    same expression in `route` is near-tautological, because we only get there when no slice
    carried the name; `reroute_after_miss` has no prior slice check at all, and `claims` re-reads
    slices FROM DISK, so after the fan-out it mixes refreshed views with stale ones.

    Pinned by a CASE rather than by the coverage argument offered for it: 100% branch coverage
    does not establish that a comprehension's `if` took its false arc, and a covered arc would
    say nothing about production reachability either way.
    """
    from cct import cluster

    cfg = _hosts(_cfg(iso, tmp_path), "mac", "clo")
    cluster.write_slice(cfg, "clo", ["drifted"])  # a STALE claim, written before clo went down
    # mac answers and does not have it; clo never answers, so its claim is unconfirmed
    _answers(monkeypatch, {"mac": []})

    assert cluster.reroute_after_miss(cfg, "drifted", "mac") is None, (
        "retried at a host whose claim the fan-out could not confirm"
    )
    assert cluster.read_slice(cfg, "clo") is not None, "silence wiped the stale slice"

    # POSITIVE CONTROL: the moment clo DOES answer with the name, the same call retries there.
    _answers(monkeypatch, {"mac": [], "clo": ["drifted"]})
    _same_fleet(monkeypatch, "mac", "clo")
    assert cluster.reroute_after_miss(cfg, "drifted", "mac") == "clo"


def test_clu_20_route_also_filters_a_claim_from_a_host_that_never_answered(
    iso, tmp_path, monkeypatch
):
    """CLU-20 [I] route's post-fan-out filter is a GUARD too, and this is the case that drives it.

    It corrects an earlier comment of mine calling it tautological. The false arc needs the same
    cause as reroute's: a CONCURRENT cct miss writes a peer's slice during our own fan-out, so the
    peer claims at the second claims() having never answered US.

    TWO CLAIMS, FROM TWO SOURCES, and they have to be read together (cct-rev-lastact):
      * THIS CASE proves THE FILTER WORKS. The fixture simulates the EFFECT -- a peer's slice
        gaining the name mid-fan-out -- by writing it from a fake query.
      * IT DOES NOT prove PRODUCTION REACHES that state. Production's CAUSE is a separate cct
        process missing during our fan-out, which no fixture here exercises. That half rests on
        the EXPOSURE WINDOW: one fan-out bounded by _QUERY_DEADLINE (10s) here, against a whole
        refused hop plus a fan-out (cfg.remote_deadline 170s, ~18x) in reroute_after_miss.
    A reader who sees only the case concludes the window argument was decoration, and the next
    person then deletes the guard with a clean conscience.
    """
    from cct import cluster

    cfg = _hosts(_cfg(iso, tmp_path), "mac", "clo")
    answered = []

    def fake_query(_cfg, host):
        answered.append(host)
        if host == "mac":
            return []  # answers, and does not carry the name
        # clo: a concurrent cct miss writes clo's slice mid-fan-out, then clo goes silent to US
        cluster.write_slice(cfg, "clo", ["ghost"])
        return None

    monkeypatch.setattr(cluster, "_query_names", fake_query)
    assert cluster.route(cfg, "ghost") is None, (
        "routed to a host whose claim appeared mid-fan-out and which never answered us"
    )
    assert sorted(answered) == ["clo", "mac"], answered
    assert cluster.read_slice(cfg, "clo") is not None, "the mid-fan-out write was lost"

    # POSITIVE CONTROL: once clo ANSWERS with the name, the same call routes there -- so the None
    # above is the filter rejecting an unconfirmed claim, not route failing to resolve at all.
    monkeypatch.setattr(cluster, "_query_names", lambda _c, h: ["ghost"] if h == "clo" else [])
    assert cluster.route(cfg, "ghost") == "clo"


def test_clu_21_an_untrusted_stamp_reads_as_unknown_not_as_a_number(iso, tmp_path, monkeypatch):
    """CLU-21 [I] every stamp a slice cannot vouch for maps to inf, and renders as "age unknown".

    THE BUG THIS REPLACES WAS USER-FACING AND IT PRINTED A MEASUREMENT IT DID NOT HAVE. With
    `float(sl.get("fetched_at") or 0)` a missing key, 0 and None all produced an epoch-sized age
    -- 29878451 minutes -- which the ambiguity refusal rendered to a human as
    "(view 29878451m old)". Only a NON-NUMERIC stamp reached inf, which is not what `Claim.age`
    claimed. A FUTURE stamp was worse than wrong: `max(0.0, now - stamp)` gave 0.0, the freshest
    value there is, so a clock-jumped slice suppressed its own age line.

    THE DEFAULT IS INVERTED FROM throttle.py ON PURPOSE (X-08 spec-case). throttle maps a missing
    stamp to 0 because its safe direction is "do not sleep"; a slice age maps it to inf because
    the safe direction here is "say you do not know". A precedent transfers its QUESTION, not its
    ANSWER (cct-rev-lastact).

    AND THE GRACE IS NOT SLOP. A slice written by a CONCURRENT cct process can carry a stamp a
    few ms after the `now` claims() already captured -- that is the very race these filters exist
    for -- so a small future offset clamps to 0 while a far-future one reads unknown. A strict
    `stamp > now` would have flagged legitimate concurrent writes as untrusted.
    """
    import time

    from cct import cluster

    now = time.time()
    untrusted = {
        "missing key": {},
        "zero": {"fetched_at": 0},
        "None": {"fetched_at": None},
        "negative": {"fetched_at": -5},
        "non-numeric": {"fetched_at": "soon"},
        "far future": {"fetched_at": now + 86400},
    }
    for label, sl in untrusted.items():
        age = cluster._age_of(sl, now)
        assert age == float("inf"), f"{label}: age {age!r} is a number we do not have"
        note = cluster._age_note(cluster.Claim("mac", age, age <= 900))
        assert "age unknown" in note, f"{label}: rendered {note!r}"
        assert "m old" not in note, f"{label}: printed a measurement it does not have"

    # the race clamps; the real ages still measure
    assert cluster._age_of({"fetched_at": now + 2}, now) == 0.0, "a concurrent write read as junk"
    assert cluster._age_of({"fetched_at": now - 60}, now) == pytest.approx(60, abs=1)
    stale = cluster.Claim("mac", 7200.0, False)
    assert "(view 120m old)" in cluster._age_note(stale)
    assert cluster._age_note(cluster.Claim("mac", 5.0, True)) == "", "a fresh view needs no note"

    # END TO END: an untrusted stamp is never routed on; with no host answering, nothing is picked
    cfg = _hosts(_cfg(iso, tmp_path), "mac", "clo")
    _answers(monkeypatch, {})
    for host in ("mac", "clo"):
        cluster.write_slice(cfg, host, ["twin"])
        sp = cluster.slice_path(cfg, host)
        sl = cluster.read_slice(cfg, host)
        assert sl is not None
        del sl["fetched_at"]
        with open(sp, "w") as fh:
            json.dump(sl, fh)
    with pytest.raises(CctError, match="not creating a second"):
        cluster.route(cfg, "twin")
