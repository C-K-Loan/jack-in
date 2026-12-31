"""Cross-host name routing from cached per-host slices (cluster U1).

CCT_CLUSTER=off forces pure-local resolution everywhere, as if this module did not exist
(the CCT_IDV2 model, ids.py). The knob is on the CFG-02 profile allowlist so the rollback
also works from a pinned profile, not only from the environment.

WHAT A SLICE IS. `<CCT_DIR>/cluster/index/<host>.json` holding {host, fetched_at, names}:
the name set that host reported, nothing more. It is replaced WHOLESALE on refresh, so
there is no merge-conflict class, no read-modify-write, and therefore no lock -- the atomic
replace in write_json_atomic is the whole concurrency story. A slice is an OPTIMISATION and
never an authority: on a miss the live fan-out decides, and spawn-time enforcement (U2) is
required to ignore slices entirely and ask the owning host.

WHAT THE SLICE CANNOT DO, AND WHY PREFER-LIVE IS NOT HERE. The design has slices carry
`state live|dormant|broken` per name and resolve multi-host hits by preferring the live one.
The R1 query it names as the source (`cct ls --names`, fleet.ls_names) returns NAMES ONLY --
liveness is exactly the tmux/World work U0 removed to get 16.58s down to 29ms. So a
names-only slice cannot rank its candidates, and U1 does not guess: two or more claimants
REFUSE, listing every host with its view's age, and teach host:name (which the design keeps
as the override and disambiguator). That costs one typed prefix on the ~10 names the census
found colliding -- 9 of them dead-dead rows that U1.5 cleans -- and it never misdelivers.
Making prefer-live real needs a state-carrying query, which is a unit, not a flag.

LOCALITY IS STRUCTURAL, NOT A TIEBREAK. Routing is consulted only after local resolution has
already missed, so a name this host knows can never be routed away. The case the design
wants prefer-live for -- live on a peer, DORMANT here -- therefore still resolves locally;
that is a known, deliberate U1 boundary rather than an oversight.
"""

from __future__ import annotations

import contextlib
import os
from typing import TYPE_CHECKING, Any, NamedTuple

from .errors import EXIT_FAILED, CctError
from .jsonio import read_json, write_json_atomic

if TYPE_CHECKING:
    from .config import Config

__all__ = [
    "Claim",
    "claims",
    "enabled",
    "fan_out",
    "index_dir",
    "read_slice",
    "reroute_after_miss",
    "route",
    "slice_path",
    "ttl_seconds",
    "write_slice",
]

# 15 minutes. A slice older than this never routes on its own: route() asks the hosts again, and
# only a host that answers and still lists the name is used.
_TTL_DEFAULT = 900.0

# 4 home machines; the fan-out is bounded by the host count anyway. Named so the cap is not
# mistaken for a tuning knob -- past the real cluster size it would only add threads.
_MAX_WORKERS = 4

# Sender-side cap on ONE name query. Deliberately NOT cfg.remote_deadline, which defaults to
# 170s: that cap exists for a SEND, which legitimately blocks while the far pane settles. A
# name query is measured at ~360ms, and a resolution path that can block for most of three
# minutes is a hang, not a slow answer. Stated here because the knob sits one call away in
# remote.send and the two look unifiable.
_QUERY_DEADLINE = 10.0


class Claim(NamedTuple):
    """One host's claim on a name, with how old the view behind it is."""

    host: str
    age: float  # seconds since fetched_at; inf when the stamp is missing, <=0, garbage or futured
    fresh: bool  # age <= ttl; never true for an inf age, so an untrusted stamp is never "fresh"


def enabled(cfg: Config) -> bool:
    """Kill-switch gate: CCT_CLUSTER=off -> pure-local; anything else (unset too) is ON."""
    return (cfg.env.get("CCT_CLUSTER") or "").strip().lower() != "off"


def ttl_seconds(cfg: Config) -> float:
    """Age past which a slice's view is called out as stale. Garbage falls back to the default."""
    try:
        val = float(cfg.env.get("CCT_CLUSTER_TTL") or _TTL_DEFAULT)
    except (TypeError, ValueError):
        return _TTL_DEFAULT
    return val if val > 0 else _TTL_DEFAULT


def index_dir(cfg: Config) -> str:
    """Directory holding the per-host slices. Naming it does NOT create it."""
    return os.path.join(cfg.cct_dir, "cluster", "index")


def slice_path(cfg: Config, host: str) -> str:
    """Path of one host's slice. Naming it does NOT create it."""
    return os.path.join(index_dir(cfg), f"{host}.json")


def read_slice(cfg: Config, host: str) -> dict[str, Any] | None:
    """One host's cached slice, or None when there is no usable one.

    CREATES NOTHING -- not the dir, not the file, not a lock. This is the read path the U0
    guard is about, and `locked()` is deliberately not used here because it would makedirs
    the index dir on a pure read (slices are replaced wholesale, so there is nothing to lock).
    """
    sl = read_json(slice_path(cfg, host), None)
    if not isinstance(sl, dict) or not isinstance(sl.get("names"), list):
        return None
    return sl


def write_slice(cfg: Config, host: str, names: list[str]) -> None:
    """Replace one host's slice wholesale. Only ever reached after a live query answered."""
    import time

    write_json_atomic(
        slice_path(cfg, host),
        {"host": host, "fetched_at": time.time(), "names": sorted(set(names))},
    )


# A slice written by a CONCURRENT cct process can carry a stamp a few ms after the `now` that
# claims() already captured, so a small future offset is an ordinary race and clamps to 0. A
# stamp further ahead than this is a wrong clock, not a race, and must not read as fresh.
_CLOCK_SKEW_GRACE = 60.0


def _age_of(sl: dict[str, Any], now: float) -> float:
    """Seconds since this slice was fetched, or inf when the stamp cannot be trusted.

    INF, NOT ZERO, for a missing / non-positive / non-numeric / far-future stamp -- and the
    inversion from throttle.py is deliberate, not an oversight. throttle maps a missing stamp to
    0 because there the safe direction is "do not sleep" (X-08); here it is "say you do not
    know". Same input, opposite default, decided by the risk direction, so nobody copies
    throttle's 0 into a freshness check.

    WHAT THE OLD `or 0` DID, measured rather than reasoned: a missing key, 0 and None all
    produced an epoch-sized age of 29878451 minutes, which `_refuse_ambiguous` printed to a
    human as "(view 29878451m old)". Only a non-numeric stamp reached inf, which is not what
    `Claim.age` claimed. A FUTURE stamp was worse than wrong: `max(0.0, now - stamp)` gave 0.0,
    the freshest value possible, so a clock-jumped slice suppressed its own age line.
    """
    raw = sl.get("fetched_at")
    try:
        stamp = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return float("inf")
    if stamp <= 0 or stamp > now + _CLOCK_SKEW_GRACE:
        return float("inf")
    return max(0.0, now - stamp)


def claims(cfg: Config, name: str, *, hosts: list[str] | None = None) -> list[Claim]:
    """Every configured host whose CACHED slice carries this name, oldest view last.

    Read-only and ssh-free: this is the cheap path that answers the common case without
    paying a round-trip.
    """
    import time

    from . import remote

    now = time.time()
    ttl = ttl_seconds(cfg)
    out: list[Claim] = []
    for host in hosts if hosts is not None else remote.peer_hosts(cfg):
        sl = read_slice(cfg, host)
        if sl is None or name not in sl["names"]:
            continue
        age = _age_of(sl, now)
        out.append(Claim(host, age, age <= ttl))
    return sorted(out, key=lambda c: c.age)


def _query_names(cfg: Config, host: str) -> list[str] | None:
    """The R1 name-only query on one host, or None when the host did not answer.

    Rides the existing ssh machinery, so BatchMode, the 3s ConnectTimeout and the version
    handshake's contract hard-stop all apply unchanged. A host that is asleep costs the
    connect timeout and nothing else.
    """
    import json as _json

    from . import remote

    try:
        cp = remote.run(cfg, host, ["ls", "--names", "--json"], deadline=_QUERY_DEADLINE)
    except CctError:
        return None
    if cp.returncode != 0:
        return None
    try:
        got = _json.loads(cp.stdout or "")
    except ValueError:
        return None
    if not isinstance(got, list) or not all(isinstance(x, str) for x in got):
        return None
    return got


def fan_out(cfg: Config, hosts: list[str] | None = None) -> dict[str, list[str]]:
    """Query every configured host in parallel and refresh the slice of each that answered.

    This is the AUTHORITY on a miss -- the cache is only ever an optimisation over it. Hosts
    that fail are simply absent from the result: an unreachable peer must never read as "the
    name is not out there", which is why the caller reports what it could not see rather than
    concluding from silence.
    """
    from concurrent.futures import ThreadPoolExecutor

    from . import remote

    targets = hosts if hosts is not None else remote.peer_hosts(cfg)
    if not targets:
        return {}
    got: dict[str, list[str]] = {}
    with ThreadPoolExecutor(max_workers=min(_MAX_WORKERS, len(targets))) as pool:
        for host, names in zip(targets, pool.map(lambda h: _query_names(cfg, h), targets)):
            if names is not None:
                got[host] = names
                # the slice is only an optimisation: a full disk must not lose the answer in hand
                with contextlib.suppress(OSError):
                    write_slice(cfg, host, names)
    return got


def _ask_hosts(
    cfg: Config, name: str, hosts: list[str]
) -> tuple[list[Claim], dict[str, list[str]]]:
    """Fan out: (the hosts that ANSWERED and list the name, every answer).

    Read from the answers in hand, never from the slices on disk: a slice may belong to a host
    that did not answer us, or have been written by a concurrent cct in the meantime.
    """
    got = fan_out(cfg, hosts)
    return [Claim(h, 0.0, True) for h in hosts if name in got.get(h, ())], got


def _age_note(c: Claim) -> str:
    """How old this view is, for a refusal a human reads -- or that we cannot tell.

    "age unknown" rather than a number, because the number was the bug: an untrusted stamp used
    to render as "(view 29878451m old)", which reads as a measurement and is not one.
    """
    if c.fresh:
        return ""
    if c.age == float("inf"):
        return "   (age unknown -- that slice carries no usable timestamp)"
    return f"   (view {c.age / 60:.0f}m old)"


def _refuse_ambiguous(name: str, found: list[Claim]) -> None:
    """Two or more claimants: REFUSE and teach host:name. Never auto-pick."""
    rows = "\n".join(f"  {c.host}:{name}{_age_note(c)}" for c in found)
    raise CctError(
        f"cct: '{name}' is claimed by {len(found)} hosts, and this view cannot tell which "
        f"one is LIVE -- picking for you is how a message reaches the wrong session. "
        f"Say which:\n{rows}\n"
        f"(host:name is the disambiguator. If one of those rows is dead, `cct hosts check` "
        f"and clear it on the owning host. If two are one machine, give both lines in the hosts "
        f"file the same `label=<its name>`.)",
        EXIT_FAILED,
    )


def _refuse_unconfirmed(name: str, hosts: list[str]) -> None:
    """Only a silent host has the name: REFUSE. Staying local would create a second agent of it."""
    rows = "\n".join(f"  {h}:{name}   (once {h} answers again)" for h in hosts)
    raise CctError(
        f"cct: '{name}' was last listed on {', '.join(hosts)} too long ago to trust, and no "
        f"answer comes from there now — not creating a second '{name}' here. Either use:\n{rows}\n"
        f"  cct --new {name}   (a fresh LOCAL agent of that name)",
        EXIT_FAILED,
    )


def route(cfg: Config, name: str) -> str | None:
    """The host that should answer for this bare name, or None to stay local.

    Call this ONLY after local resolution has missed; a name this host knows is never
    routed away. Returns None when the cluster is off, when no hosts are configured (the
    single-node case, which costs zero ssh and creates nothing), or when nothing claims the
    name. Raises on two or more claimants, and when the only claim is an old one from a host
    that does not answer.

    THERE IS NO CACHE-ONLY MODE. An earlier `probe=False` kwarg offered one and no caller in
    the tree ever passed it except a test, while the docstring sold it in the present tense to
    "callers on a latency budget, such as completion" -- a caller that does not exist. CFG-06
    settles that shape: a test-only hook lives under CCT_TEST_* and is inert without
    CCT_TEST_MODE=1, and promotion to prod goes to the architect first. So it is gone rather
    than reworded. When a completion path does arrive and needs to skip the fan-out, it asks
    for `claims()` directly, which is already the cache-only read.
    """
    if not enabled(cfg):
        return None

    from . import remote

    hosts = remote.peer_hosts(cfg)
    if not hosts:
        return None

    cached = claims(cfg, name, hosts=hosts)
    if cached and all(c.fresh for c in cached):
        if len(cached) > 1:
            _refuse_ambiguous(name, cached)
        return cached[0].host
    # MISS, or a view older than the TTL (which proves nothing): go ask. Only here -- a fan-out on
    # every resolution would make a typo cost one connect timeout per host.
    found, got = _ask_hosts(cfg, name, hosts)
    # a FRESH claim from a host that did not answer still stands; an answering host's answer
    # replaces what its slice said
    both = {c.host: c for c in [*found, *(c for c in cached if c.fresh and c.host not in got)]}
    found = [both[h] for h in hosts if h in both]
    if len(found) > 1:
        _refuse_ambiguous(name, found)
    # a silent host proves nothing: its old claim may be the agent that was meant
    silent = [c for c in cached if not c.fresh and c.host not in got]
    if silent and found:
        _refuse_ambiguous(name, [*found, *silent])
    if silent:
        _refuse_unconfirmed(name, [c.host for c in silent])
    if not found:
        return None
    for c in cached:
        if name not in got.get(c.host, [name]):
            _refuse_other_agent(cfg, name, c.host, found[0].host)
    return found[0].host


def _refuse_other_agent(cfg: Config, name: str, gone: str, alt: str) -> None:
    """`gone` answered without the name: refuse `alt` unless the DB shows the same fleet there."""
    fleets = _fleets_of(cfg, name)
    meant = fleets.get(gone) or _fleet_here(cfg, name)
    if not meant or fleets.get(alt) != meant:
        raise CctError(
            f"cct: '{name}' is no longer on {gone}. {alt} has a session of that name, but nothing "
            f"shows it is the same agent (same fleet), so the message was NOT re-sent there. If "
            f"you mean that one, say so: {alt}:{name}",
            EXIT_FAILED,
        )


def reroute_after_miss(cfg: Config, name: str, tried: str) -> str | None:
    """After a routed hop was REFUSED (rc 3) at `tried`, the one retry the design allows.

    rc 3 IS NOT "UNKNOWN NAME". A session that exists bounces with it too: mid-turn, a human's
    draft in the box, a respawning holder, sometimes after typing. So `tried` keeps its claim
    unless it ANSWERS this fan-out without the name. Then the one other host that lists the name
    is returned, but only when the central DB shows it in the same FLEET as the one that was meant:
    a list of names proves the name, not the agent. While `tried` still claims it (or stays
    silent, which proves nothing), a claim elsewhere is a DIFFERENT session of the same name:
    refuse and name the hosts, never re-send.
    None = keep the refusal as it stands.
    """
    if not enabled(cfg):
        return None

    from . import remote

    hosts = remote.peer_hosts(cfg)
    if tried not in hosts:
        return None  # not a host of ours to compare the answers with
    found, got = _ask_hosts(cfg, name, hosts)
    others = [c for c in found if c.host != tried]
    if not others:
        return None
    if name in got.get(tried, [name]):
        state = "still lists it" if tried in got else "does not answer now"
        rows = "\n".join(f"  {h}:{name}" for h in [tried, *(c.host for c in others)])
        raise CctError(
            f"cct: '{name}' was refused by {tried}, which {state}, and "
            f"{', '.join(c.host for c in others)} has a session of that name too. That may be a "
            f"different agent, so the message was NOT re-sent there. Say which:\n{rows}",
            EXIT_FAILED,
        )
    if len(others) > 1:
        _refuse_ambiguous(name, others)
    alt = others[0].host
    _refuse_other_agent(cfg, name, tried, alt)
    return alt


def _fleets_of(cfg: Config, name: str) -> dict[str, str]:
    """Ssh alias -> the fleet of `name` there, from the central DB (the fresher answer wins)."""
    from . import remote, remotels

    rows = remotels.remote_agents(cfg, name=name)
    rows += remotels.peer_claims(cfg, name, ask_on_miss=True)
    return {remote.alias_for(cfg, r["host"]) or "": str(r.get("fleet") or "") for r in rows}


def _fleet_here(cfg: Config, name: str) -> str:
    """The fleet in this host's own record of `name` (archived too), '' when it has none."""
    from . import mapping

    rec = mapping.load(cfg, name) or mapping.load_archived(cfg, name) or {}
    return str(rec.get("fleet") or "")
