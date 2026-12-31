"""Feature 52 consumer contract: cct-written files, read by each external consumer's OWN code.

The writer-side goldens (test_cmp) pin cct's bytes; this pins the other half. One module-scoped
world drives the real cct CLI (dummy engine, isolated tmux socket) under a sandbox HOME laid
out like the Tracker profile (CCT_MAP_DIR, CCT_BUS, CCT_HB_DIR, CCT_STATUS_DIR under
<home>/.claude, registries under <home>/Agent): two sessions (one --fleet), sends, send-human,
agent-status, register, heartbeat start + --stop, then `cct kill` on one so ls has a dormant row.
Each consumer then reads those files through its own function, loaded from its own tree by
test/fixtures/c52_consumers.py under its own interpreter, and the test asserts on what it
EXTRACTS. Inventory and hand-over rows: docs/FEATURE-52-CONSUMERS.md.

A consumer tree absent on this host SKIPS with its path in the reason (the host-b gate runner
has none of them, so there every consumer case skips and the consumer-free contract tests
below still run). Rulings by cct-architect 2026-10-04: (a) `cct ls` TEXT is not a contract
(the JSON shape is pinned here instead); (b), (c), (d) are consumer bugs, pinned as
xfail(strict=True) pointing at the hand-over table. Real ~/.claude is never written by cct
(HOME and every profile path are sandboxed). test_c52_real_claude_untouched stats the real
mapping/ids/status/heartbeat/projects paths for this run's names, and READS (read-only) the
last 256 KiB of the real bus to assert this run's name prefix is absent; with no real bus it
SKIPS as "not measured". No consumer touches the harness's protected roots:
test/fixtures/c52_hook/sitecustomize.py rides PYTHONPATH into every CPython the runner spawns
and refuses reads and writes under ~/.claude, ~/.cct and ~/.config/tracker, and writes under
~/Agent (exit 3); its docstring has the exact rule. The two bash cases (restore_uuid,
completion) are outside that hook; each runs one line extracted from an explicit consumer path
against an explicit sandbox path.
"""

import json
import os
import re
import shutil
import subprocess
import time

import pytest
from conftest import PREFIX, REPO, X07, Iso, assert_sandboxed

pytestmark = pytest.mark.integration

RUNNER = os.path.join(REPO, "test", "fixtures", "c52_consumers.py")
GUARD_DIR = os.path.join(REPO, "test", "fixtures", "c52_hook")  # sitecustomize: real-~/.claude hook
REAL_HOME = os.path.expanduser("~")
REAL_CLAUDE = os.path.join(REAL_HOME, ".claude")
# read-only, last BUS_TAIL bytes; C52_REAL_BUS points it at a scratch copy (positive control)
REAL_BUS = os.environ.get("C52_REAL_BUS", os.path.join(REAL_CLAUDE, "bus-messages.jsonl"))
BUS_TAIL = 256 * 1024
# the harness's protected roots (conftest X-07): ~/Agent holds the consumer trees, so writes only
PROTECTED = {
    REAL_CLAUDE: "rw",
    os.path.join(REAL_HOME, ".cct"): "rw",
    os.path.join(REAL_HOME, ".config", "tracker"): "rw",
    os.path.join(REAL_HOME, "Agent"): "w",
}
HANDOVER = "docs/FEATURE-52-CONSUMERS.md, 'Hand-over: consumer bugs' row"

# consumer tree -> (root the runner loads from, interpreter it runs under). C52_ROOT_<TREE>
# points a tree at a patched COPY (fix-revert); the real trees are only ever read.
ROOTS = {
    "cct-top": (
        os.environ.get("C52_ROOT_CCT_TOP", f"{REAL_HOME}/Agent/cct/cct-top"),
        "python3",
    ),
    "dash": (os.environ.get("C52_ROOT_DASH", f"{REAL_HOME}/Agent/cct/cct-clean/dash"), "python3"),
    "tracker": (
        os.environ.get("C52_ROOT_TRACKER", f"{REAL_HOME}/Agent/user-assistant/src"),
        f"{REAL_HOME}/Agent/user-assistant/.venv/bin/python",
    ),
    "audit-ls": (f"{REAL_HOME}/.cct/audit-ls-coverage.py", "python3"),
    "restore-all": (f"{REAL_HOME}/.local/bin/cct-restore-all", "python3"),
    "completion": (f"{REAL_HOME}/.local/share/bash-completion/completions/cct", "python3"),
}
# the file inside a script-dir tree that the runner actually loads (c52_consumers.py)
ENTRY = {"dash": "app.py"}
TREE = {
    "top_mapping": "cct-top",
    "top_bus": "cct-top",
    "top_registry": "cct-top",
    "top_heartbeat": "cct-top",
    "dash_collect": "dash",
    "dash_bus": "dash",
    "g_messages": "tracker",
    "g_fleets": "tracker",
    "g_heartbeats": "tracker",
    "g_telegram": "tracker",
    "g_roster": "tracker",
    "g_level": "tracker",
    "g_status": "tracker",
    "g_encoder": "tracker",
    "audit_ls": "audit-ls",
    "restore_uuid": "restore-all",
    "completion": "completion",
}

MAPPING_KEYS = [
    "tmux_name",
    "cwd",
    "uuid",
    "engine",
    "model",
    "resume_status",
    "project",
    "fleet",
    "account",
    "started_at",
]
KILL_TEXT = "session killed (mapping kept, resumable)"
BUS_KEYS = ["ts", "from", "to", "project", "priority", "kind", "text"]
# Written only when non-empty and always AFTER text, so a reader stopping at BUS_KEYS is unaffected:
# `status`/`via` predate this, and SND-ORIGIN added target_state (classify()'s verdict at typing
# time)
# and confirm (what the confirmation step observed). Named rather than wildcarded on purpose.
# REGISTERING A NEW ADDITIVE FIELD IS DELIBERATELY NOT FREE: the prefix check above would let
# an unknown key through silently, so this allowlist is the half that catches it. `typed_ts`
# (build order E) joins it because test_brc_02 needs a TYPING-time stamp -- `ts` is written after
# the attempt loop and is a completion time, so injection spacing cannot be read from it.
BUS_ADDITIVE = {"status", "via", "target_state", "confirm", "provenance", "typed_ts"}
HB_KEYS = {"pid", "message", "interval_s", "duration_s", "started_at"}
STATUS_KEYS = ["session_name", "identifier", "state", "reason", "updated_at"]
REG_ENTRY_KEYS = {
    "name",
    "session_id",
    "role",
    "fleet",
    "engine",
    "model",
    "cwd",
    "tmux",
    "working_on",
    "updated_at",
}


class World:
    """What cct wrote, where, and the names/uuids a consumer should extract."""

    def __init__(self, iso):
        self.iso = iso
        self.home = os.path.join(iso.state_dir, "home")
        self.claude = os.path.join(self.home, ".claude")
        self.agent = os.path.join(self.home, "Agent")
        self.map_dir = os.path.join(self.claude, "tmux-sessions")
        self.bus = os.path.join(self.claude, "bus-messages.jsonl")
        self.hb_dir = os.path.join(self.claude, "heartbeats")
        self.status_dir = os.path.join(self.claude, "agent-status")
        self.a = PREFIX + "c52-dev"
        self.b = PREFIX + "c52-reviewer"
        self.fleet = PREFIX + "c52fleet"
        self.proj = PREFIX + "c52app"
        # '_' and '.' in the cwd: cct encodes [/._] -> '-', a '/'-only encoder diverges (d)
        self.repo = os.path.join(self.agent, PREFIX + "c52_app.v2")
        self.uuids = {}
        self.cct_uuids = {}
        self.bus_snapshots = []
        self.hb_running = None
        self.hb_after_stop = None

    def profile(self):
        """The Tracker profile (~/.config/cct/tracker-shadow.profile), rooted in the sandbox."""
        return {
            "HOME": self.home,
            "CCT_CLAUDE_DIR": self.claude,
            "DUMMY_CLAUDE_DIR": self.claude,
            "CCT_MAP_DIR": self.map_dir,
            "CCT_BUS": self.bus,
            "CCT_HB_DIR": self.hb_dir,
            "CCT_STATUS_DIR": self.status_dir,
            "CCT_ROOT": self.agent,
            "CCT_REGISTRY_FILE": "agents.json",
            "CCT_CHANNELS": "user,projects",
        }

    def mapping(self, name):
        with open(os.path.join(self.map_dir, name + ".json")) as fh:
            return json.load(fh)

    def registry(self, project):
        with open(os.path.join(self.agent, project, "agents.json")) as fh:
            return json.load(fh)

    def bus_bytes(self):
        with open(self.bus, "rb") as fh:
            return fh.read()

    def desc(self):
        """The world as the runner sees it (JSON on stdin)."""
        return {
            "home": self.home,
            "map_dir": self.map_dir,
            "bus": self.bus,
            "names": [self.a, self.b],
            "fleet": self.fleet,
            "proj": self.proj,
            "repo": self.repo,
            "uuids": self.uuids,
            "ls_json": self.ls_json,
        }

    def runner_env(self):
        """Consumer env: sandbox HOME, tmux pinned to the iso socket, no coverage, no .pyc."""
        env = {k: v for k, v in self.iso.env.items() if not k.startswith(("COVERAGE", "PYTHON"))}
        env.update(
            PATH=self.shim + os.pathsep + env["PATH"],
            CCT=os.path.join(REPO, "bin", "cct"),
            C52_PROTECTED=json.dumps(
                {"roots": PROTECTED, "read_ok": [ROOTS["audit-ls"][0]]}  # its own main script
            ),
            PYTHONDONTWRITEBYTECODE="1",
            PYTHONPATH=GUARD_DIR,  # after the PYTHON* filter: every descendant CPython is guarded
        )
        return env


def _shim_tmux(w):
    """Consumers call bare `tmux`; this pins every such call to the sandbox socket."""
    w.shim = os.path.join(w.iso.state_dir, "c52-bin")
    os.makedirs(w.shim)
    p = os.path.join(w.shim, "tmux")
    with open(p, "w") as fh:
        fh.write(f'#!/bin/sh\nexec {shutil.which("tmux")} -L {w.iso.socket} "$@"\n')
    os.chmod(p, 0o755)


def _build(w):
    iso = w.iso
    iso.env.update(w.profile())
    iso.agent_root, iso.claude_dir = w.agent, w.claude
    iso.projects_dir = os.path.join(w.claude, "projects")
    for d in (iso.projects_dir, w.repo):
        os.makedirs(d)
    assert not assert_sandboxed(iso.env, X07.roots, X07.protected)
    _shim_tmux(w)
    iso.run(w.a, "--detach", "--new", "--fleet", w.fleet, "--cwd", w.repo, check=0)
    iso.wait_ready(w.a)
    iso.run(w.b, "--detach", "--new", "--cwd", w.repo, check=0)
    iso.wait_ready(w.b)
    iso.run_in(w.a, "send", w.b, "c52 hello b", cwd=w.repo, check=0)
    w.bus_snapshots.append(w.bus_bytes())
    iso.run_in(w.a, "send", "--high", w.b, "c52 urgent b", cwd=w.repo, check=0)
    iso.run_in(w.a, "send-human", "c52 human ping", cwd=w.repo, check=0)
    iso.run_in(w.a, "send-human", "--fyi", "c52 fyi", cwd=w.repo, check=0)
    w.bus_snapshots.append(w.bus_bytes())
    iso.run_in(w.a, "agent-status", "working", "c52 reason", cwd=w.repo, check=0)
    iso.run_in(w.a, "register", "c52 work", "--project", w.proj, "--fleet", w.fleet, check=0)
    iso.run_in(w.b, "register", "c52 review", "--project", w.proj, check=0)
    iso.run_in(w.a, "heartbeat", "c52 beat", "1h", "2h", check=0)
    with open(os.path.join(w.hb_dir, w.a + ".json")) as fh:
        w.hb_running = json.load(fh)
    iso.run_in(w.a, "heartbeat", "--stop", check=0)
    w.hb_after_stop = sorted(os.listdir(w.hb_dir))
    for n in (w.a, w.b):
        m = w.mapping(n)
        w.uuids[n], w.cct_uuids[n] = m["uuid"], m["cct_uuid"]
    iso.run("kill", w.b, check=0)  # mapping kept: ls/roster see a dormant row with its cwd
    w.ls_json = iso.run("ls", "--all", "--json", check=0).stdout
    w.who_json = {f: iso.run("who", f, "--json", check=0).stdout for f in (w.fleet, w.proj)}
    w.bus_snapshots.append(w.bus_bytes())
    # a RUNNING heartbeat for the readers (cct-top checks the pid is alive); kill_server reaps it
    iso.run_in(w.a, "heartbeat", "c52 beat", "1h", "2h", check=0)


def _real_claude_untouched(w):
    """No file named for this run's sessions exists under the real ~/.claude (stat only)."""
    names = [w.a, w.b, *w.uuids.values(), *w.cct_uuids.values()]
    subs = ("tmux-sessions", "tmux-sessions/ids", "agent-status", "heartbeats")
    paths = [os.path.join(REAL_CLAUDE, sub, n + ".json") for sub in subs for n in names]
    paths.append(os.path.join(REAL_CLAUDE, "projects", re.sub(r"[/._]", "-", w.repo)))
    return [p for p in paths if os.path.lexists(p)]


@pytest.fixture(scope="module")
def w():
    world = World(Iso())
    try:
        _build(world)
        yield world
    finally:
        world.iso.kill_server()


def _real_bus_tail(path):
    """The last BUS_TAIL bytes of the real bus, read-only; a visible SKIP when it is absent."""
    if not os.path.exists(path):
        pytest.skip(f"real bus not measured: {path} does not exist on this host")
    with open(path, "rb") as fh:
        fh.seek(max(0, os.path.getsize(path) - BUS_TAIL))
        return fh.read()


def _consumer(case, w, roots=None):
    """Run one consumer case; SKIP (naming the path) when its tree or interpreter is absent."""
    root, interp = (roots or ROOTS)[TREE[case]]
    exe = shutil.which(interp)
    # the ENTRY FILE, not just the folder: a stub dir (a checkout's dash folder that
    # holds only CCT-AGENT-PROMPT.md) used to pass the folder check and then die with
    # FileNotFoundError
    entry = os.path.join(root, ENTRY[TREE[case]]) if TREE[case] in ENTRY else root
    if not (os.path.exists(entry) and exe):
        pytest.skip(f"feature-52 consumer absent on this host: {entry} (interpreter {interp})")
    r = subprocess.run(
        [exe, RUNNER, case, root],
        input=json.dumps(w.desc()),
        capture_output=True,
        text=True,
        env=w.runner_env(),
        timeout=180,
    )
    # returncode BEFORE stdout: a guard hit ends in os._exit(3), which skips the stdout flush,
    # so the rc (and stderr's touch report) is the evidence and stdout may be empty or partial.
    assert r.returncode == 0, f"consumer case {case} rc={r.returncode}\n{r.stderr[-3000:]}"
    return json.loads(r.stdout)["got"]  # parsed only once rc 0 says the guard stayed quiet


# ── consumer-free contract (runs on every host) ─────────────────────────────
def test_c52_mapping_files(w):
    # C2: filename IS the name, field order, uuid a non-empty string here, started_at int;
    # bash completion lists `ls <map_dir> | sed s/.json$//`, so no other top-level *.json.
    for n in (w.a, w.b):
        m = w.mapping(n)
        assert list(m)[: len(MAPPING_KEYS)] == MAPPING_KEYS
        assert m["tmux_name"] == n and m["cwd"] == w.repo and m["engine"] == "claude"
        assert isinstance(m["uuid"], str) and len(m["uuid"]) == 36
        assert isinstance(m["started_at"], int)
    assert w.mapping(w.a)["fleet"] == w.fleet and w.mapping(w.b)["fleet"] == w.proj
    top = sorted(f for f in os.listdir(w.map_dir) if f.endswith(".json"))
    assert top == sorted([w.a + ".json", w.b + ".json"])


def test_c52_bus_file(w):
    # C1: one JSON object per line, every line ends in \n (no \r), exact field order,
    # append-only (each earlier snapshot is a byte prefix of the later one), raw text.
    data = w.bus_snapshots[-1]
    assert all(data.startswith(s) for s in w.bus_snapshots)
    assert data.endswith(b"\n") and b"\r" not in data
    recs = [json.loads(ln) for ln in data.split(b"\n")[:-1]]
    # C2 ADDITIVE-KEYS, the same shape this file already uses for mappings
    # (list(m)[: len(MAPPING_KEYS)] == MAPPING_KEYS): the seven C1 keys and their ORDER are the
    # external-reader contract and are asserted as a PREFIX, so a rename, reorder or drop still
    # fails. Anything after them must be a KNOWN additive field, so an unrecognised key is still a
    # contract break — which is the half a bare prefix check would give away.
    for r in recs:
        assert list(r)[: len(BUS_KEYS)] == BUS_KEYS
        assert set(list(r)[len(BUS_KEYS) :]) <= BUS_ADDITIVE, list(r)
    for r in recs:
        time.strptime(r["ts"], "%Y-%m-%dT%H:%M:%SZ")
    got = [[r["from"], r["to"], r["priority"], r["kind"], r["text"]] for r in recs]
    assert got == [
        [w.a, w.b, "normal", "send", "c52 hello b"],
        [w.a, w.b, "high", "send", "c52 urgent b"],
        [w.a, "human", "normal", "dm", "c52 human ping"],
        [w.a, "projects", "normal", "dm", "c52 fyi"],
        ["cct", w.b, "normal", "kill", KILL_TEXT],
    ]
    assert {r["project"] for r in recs} == {os.path.basename(w.repo)}


def test_c52_registry_status_heartbeat_files(w):
    # C3 registry v4 keyed by session uuid; C5 agent-status keyed by uuid; C7 heartbeat.
    reg = w.registry(w.proj)
    assert reg["version"] == 4 and reg["project"] == w.proj
    assert set(reg["agents"]) == {w.uuids[w.a], w.uuids[w.b]}
    assert all(set(e) == REG_ENTRY_KEYS for e in reg["agents"].values())
    roles = {e["name"]: (e["role"], e["fleet"]) for e in reg["agents"].values()}
    assert roles == {w.a: ("dev", w.fleet), w.b: ("reviewer", w.proj)}
    with open(os.path.join(w.status_dir, w.uuids[w.a] + ".json")) as fh:
        st = json.load(fh)
    # C5 keys EXACT: the VOC/STK fields are additive and never minted, so an agent that only
    # calls agent-status keeps the five-key file every external observer has parsed.
    assert list(st) == STATUS_KEYS and st["state"] == "working" and st["session_name"] == w.a
    assert set(w.hb_running) >= HB_KEYS and w.hb_running["message"] == "c52 beat"
    assert (w.hb_running["interval_s"], w.hb_running["duration_s"]) == (3600, 7200)
    assert w.a + ".json" not in w.hb_after_stop


def test_c52_cli_json_shapes(w):
    # Ruling (a): machine consumers read `cct ls --all --json` / `cct who --json`, not text.
    ls = json.loads(w.ls_json)
    assert ls["schema"] == 1 and {"live", "dormant", "adoptable", "broken"} <= set(ls)
    assert [(r["name"], r["uuid"], r["fleet"]) for r in ls["live"]] == [
        (w.a, w.uuids[w.a], w.fleet)
    ]
    assert [(r["name"], r["uuid"], r["cwd"]) for r in ls["dormant"]] == [
        (w.b, w.uuids[w.b], w.repo)
    ]
    who = {f: json.loads(out) for f, out in w.who_json.items()}
    assert sorted(e["name"] for e in who[w.proj]) == [w.a, w.b]
    assert [e["name"] for e in who[w.fleet]] == [w.a]


def test_c52_real_claude_untouched(w):
    assert _real_claude_untouched(w) == []
    assert w.iso.env["HOME"] == w.home and not w.home.startswith(REAL_CLAUDE)
    # every bus record cct wrote names a session carrying this run's unique PREFIX; none may
    # sit in the real bus tail (read-only; SKIP "not measured" when there is no real bus)
    assert PREFIX.encode() not in _real_bus_tail(REAL_BUS)


def test_c52_real_bus_tail_helper(tmp_path):
    # absent -> a visible SKIP naming the path, never a pass; present -> exactly the tail
    with pytest.raises(pytest.skip.Exception, match="not measured"):
        _real_bus_tail(str(tmp_path / "absent.jsonl"))
    bus = tmp_path / "bus.jsonl"
    bus.write_bytes(b"x" * BUS_TAIL + b"tail-end")
    assert _real_bus_tail(str(bus)) == b"x" * (BUS_TAIL - 8) + b"tail-end"


def test_c52_consumer_helper_skips_and_reaches(w, tmp_path):
    # The skip is a SKIP naming the path, never a pass; a present tree is really executed.
    gone = {"completion": (str(tmp_path / "absent"), "python3")}
    with pytest.raises(pytest.skip.Exception, match="absent on this host"):
        _consumer("completion", w, roots=gone)
    fake = tmp_path / "completion"
    fake.write_text("    command ls \"$map_dir\" 2>/dev/null | sed -n 's/\\.json$//p'\n")
    assert _consumer("completion", w, roots={"completion": (str(fake), "python3")}) == [
        w.a,
        w.b,
    ]


# ── consumers: expected built FIRST, then ONE assert on what the consumer extracted ─────
# (a skip raises inside _consumer, so anything after the call would only run on hosts that
# have the tree; keeping each test to "expected, then one statement" keeps the 100% coverage
# leg identical on the host-b runner, where every consumer tree is absent.)
def _bus_events(w):
    p = os.path.basename(w.repo)
    return [
        [w.a, w.b, "send", p, "c52 hello b"],
        [w.a, w.b, "send", p, "c52 urgent b"],
        [w.a, "human", "dm", p, "c52 human ping"],
        [w.a, "projects", "dm", p, "c52 fyi"],
        ["cct", w.b, "kill", p, KILL_TEXT],
    ]


def test_c52_cct_top_mapping(w):
    want = {
        n: {"tmux_name": n, "fleet": f, "account": "", "engine": "claude", "uuid": w.uuids[n]}
        for n, f in ((w.a, w.fleet), (w.b, w.proj))
    }
    assert _consumer("top_mapping", w) == want


def test_c52_cct_top_bus(w):
    want = {
        "bus_path": w.bus,
        "events": _bus_events(w),
        "ts_parsed": True,
        "parse_bus_line": _bus_events(w),
        "second_poll": [],
    }
    assert _consumer("top_bus", w) == want


def test_c52_cct_top_registry_values(w):
    # what load_registry extracts per agent (fleet, role); its KEY is xfail (c) below
    want = [[w.proj, "reviewer"], [w.fleet, "dev"]]
    assert sorted(_consumer("top_registry", w).values()) == want


def test_c52_cct_top_heartbeat(w):
    assert _consumer("top_heartbeat", w) == {w.a: [True, True], w.b: None}


def test_c52_dash_collect(w):
    want = {"map_dir": w.map_dir, "rows": {}}
    for n, f, state in ((w.a, w.fleet, "live"), (w.b, w.proj, "dormant")):
        u = w.uuids[n]
        want["rows"][n] = {
            "engine": "claude",
            "cwd": w.repo,
            "mapping_uuid": u,
            "cct_uuid": w.cct_uuids[n],
            "v2_uuid": u,
            "fleet": f,
            "state": state,
            "flags": [],
        }
    assert _consumer("dash_collect", w) == want


def test_c52_dash_bus(w):
    keys = ("actor", "target", "kind", "project", "text")
    extra = ["", "high", "", "", ""]
    want = {
        "bus_path": w.bus,
        "events": [{**dict(zip(keys, e)), "extra": x} for e, x in zip(_bus_events(w), extra)],
    }
    assert _consumer("dash_bus", w) == want


def test_c52_tracker_read_messages_range(w):
    data = w.bus_snapshots[-1]
    first = data.index(b"\n") + 1
    last_ts = json.loads(data.split(b"\n")[-2])["ts"]
    tss = [json.loads(ln)["ts"] for ln in data.split(b"\n")[:-1]]
    rows = [[e[0], e[1], e[2], e[4]] for e in _bus_events(w)]
    want = {
        "bus_path": w.bus,
        "rows": rows,
        "offsets": [0, len(data), len(data)],
        "after_first": rows[1:],
        "before_first_end": rows[:1],
        "since_last": sum(t >= last_ts for t in tss),
        "until_before": 0,
        # fleet scope resolves from/to through the registries: A is in the --fleet, B in proj
        "fleet": {w.fleet: rows[:4], w.proj: [rows[0], rows[1], rows[4]]},
    }
    assert first < len(data)
    assert _consumer("g_messages", w) == want


def test_c52_tracker_read_fleets(w):
    want = [
        {"fleet": w.proj, "agents": [[w.b, "reviewer", "claude", w.proj, False]]},
        {"fleet": w.fleet, "agents": [[w.a, "dev", "claude", w.proj, True]]},
    ]
    assert _consumer("g_fleets", w) == want


def test_c52_tracker_read_heartbeats(w):
    assert _consumer("g_heartbeats", w) == [[w.a, "c52 beat", 3600, 7200, True]]


def test_c52_tracker_telegram_routing(w):
    p = os.path.basename(w.repo)
    rule = "\n" + "─" * 16 + "\n"
    want = [
        ["skip", f"{w.a} → {w.b}  ·  {p}{rule}c52 hello b"],
        ["private", f"‼️ HIGH  {w.a} → {w.b}  ·  {p}{rule}c52 urgent b"],
        ["private", f"{w.a} → human  ·  {p}{rule}c52 human ping"],
        ["projects", f"{w.a} → projects  ·  {p}{rule}c52 fyi"],
        ["skip", f"cct → {w.b}  ·  {p}{rule}{KILL_TEXT}"],
    ]
    assert _consumer("g_telegram", w) == want


def test_c52_tracker_cct_roster_parse(w):
    want = [
        ["dormant", "dormant", w.b, w.uuids[w.b], "claude", None, w.repo],
        ["live", "active", w.a, w.uuids[w.a], "claude", w.fleet, None],
    ]
    assert _consumer("g_roster", w) == want


def test_c52_tracker_project_level(w):
    want = {"level": 2, "tier": "reviewer", "review_target": w.b, "member_count": 2}
    assert _consumer("g_level", w) == want


def test_c52_tracker_observer_state(w):
    # state + reason are extracted; freshness is xfail (b) below
    assert _consumer("g_status", w)["extracted"] == ["working", "c52 reason"]


def test_c52_audit_ls_coverage(w):
    want = {"rc": 0, "mode": "JSON", "live-mapped": "1", "dormant": "1", "verdict": "OK"}
    assert _consumer("audit_ls", w) == want


def test_c52_restore_all_uuid_line(w):
    assert _consumer("restore_uuid", w) == {w.a: w.uuids[w.a], w.b: w.uuids[w.b]}


def test_c52_bash_completion_names(w):
    assert _consumer("completion", w) == sorted([w.a, w.b])


# ── consumer bugs: rulings (b), (c), (d) -> xfail(strict) until the consumer is fixed ─────
@pytest.mark.xfail(
    strict=True, reason=f"(b) observer reads set_at, cct writes updated_at: {HANDOVER} 2"
)
def test_c52_x_observer_sees_fresh_status(w):
    assert _consumer("g_status", w)["fresh"] is True


@pytest.mark.xfail(strict=True, reason=f"(c) cct-top keys the registry by uuid: {HANDOVER} 3")
def test_c52_x_cct_top_registry_by_tmux_name(w):
    want = {w.a: [w.fleet, "dev"], w.b: [w.proj, "reviewer"]}
    assert _consumer("top_registry", w) == want


@pytest.mark.xfail(strict=True, reason=f"(d) Tracker encodes cwd with '/' only: {HANDOVER} 4")
def test_c52_x_tracker_transcript_dir_encoder(w):
    want = {
        "row": [w.b, w.uuids[w.b], w.repo],
        "stalled_detector_finds_transcript": True,
        "api_main_dir_exists": True,
    }
    assert _consumer("g_encoder", w) == want


def test_c52_observer_xfail_has_its_cause(w):
    # (b) fails for the RIGHT reason: cct's status file carries updated_at, not set_at
    with open(os.path.join(w.status_dir, w.uuids[w.a] + ".json")) as fh:
        st = json.load(fh)
    assert ("updated_at" in st, "set_at" in st) == (True, False)


def test_c52_registry_xfail_has_its_cause(w):
    # (c) fails for the RIGHT reason: cct keys the registry by session uuid, not tmux name
    keys = set(w.registry(w.proj)["agents"])
    assert (keys, keys & {w.a, w.b}) == ({w.uuids[w.a], w.uuids[w.b]}, set())


def test_c52_encoder_xfail_has_its_transcript(w):
    # (d) fails for the RIGHT reason: cct's [/._] encoding of that cwd holds the transcript
    enc = re.sub(r"[/._]", "-", w.repo)
    assert os.path.exists(os.path.join(w.claude, "projects", enc, w.uuids[w.b] + ".jsonl"))
