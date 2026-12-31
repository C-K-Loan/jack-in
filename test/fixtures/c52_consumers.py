"""Feature-52 consumer runner: feed cct-written files to each consumer's OWN parse code.

Run by test/test_c52.py as `<consumer interpreter> c52_consumers.py <case> <root>`, with the
world description (sandbox paths, names, uuids, captured CLI output) as JSON on stdin and
HOME pointing at the sandbox, so every `~/.claude/...` a consumer computes at import time
lands in the sandbox. It loads the consumer from <root> (the real tree, or a patched COPY for
a fix-revert), calls the consumer's function, and prints {"got": <what it extracted>} as JSON.

Guards: test/fixtures/c52_hook/sitecustomize.py is on PYTHONPATH (runner_env), so this
process and every CPython it spawns (audit-ls-coverage.py and the cct that calls) start with
its audit hook, which refuses reads and writes under ~/.claude, ~/.cct and ~/.config/tracker
and writes under ~/Agent (exact rule in its docstring), records each, and exits 3. main()
refuses to run without it. A case that both raised and touched reports the touch and exits 3
in main()'s finally, so its traceback is lost (deliberate: the touch is the finding).
Residual surface the hook cannot see: the two bash cases (restore_uuid, completion), each of
which runs one line extracted from an explicit consumer path against an explicit sandbox path
(a mapping file, map_dir). PYTHONDONTWRITEBYTECODE (set by the test)
keeps .pyc out of the consumer trees. Lives under test/fixtures/ because it is a
reference-oracle adapter whose branches depend on which consumer trees the host has: like the
vendored readers next to it, it is omitted from the 100% coverage leg. Must run on the
consumers' own interpreters (acme venv python3.10, system python3), so stdlib only.
"""

import ast
import importlib
import importlib.util
import json
import os
import re
import subprocess
import sys

import sitecustomize as guard  # the c52 hook (test/fixtures/c52_hook), not a stdlib one


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _pkg(root, dotted):
    """Import a package module from <root> (acme uses relative imports); prove the origin."""
    sys.path.insert(0, root)
    mod = importlib.import_module(dotted)
    assert os.path.abspath(mod.__file__).startswith(os.path.abspath(root) + os.sep), mod.__file__
    return mod


def _bus_records(w):
    with open(w["bus"]) as fh:
        return [json.loads(ln) for ln in fh]


# ── cct-top (T = <root>/cct_top) ────────────────────────────────────────────
def _top(root):
    return _load(os.path.join(root, "cct_top", "collect.py"), "c52_top_collect")


def case_top_mapping(root, w):
    col = _top(root)
    keys = ("tmux_name", "fleet", "account", "engine", "uuid")
    return {n: {k: col._mapping(n).get(k) for k in keys} for n in w["names"]}


def case_top_bus(root, w):
    col = _top(root)
    tail = col.BusTail()  # default path = the consumer's own ~/.claude/bus-messages.jsonl
    events = tail.poll()
    with open(w["bus"]) as fh:
        parsed = [col.parse_bus_line(ln) for ln in fh]
    return {
        "bus_path": col.BUS,
        "events": [list(e[1:]) for e in events],
        "ts_parsed": all(e[0] > 0 for e in events),
        "parse_bus_line": [list(e[1:]) for e in parsed],
        "second_poll": tail.poll(),
    }


def case_top_registry(root, w):
    return {k: list(v) for k, v in _top(root).load_registry().items()}


def case_top_heartbeat(root, w):
    col = _top(root)
    out = {}
    for n in w["names"]:
        hb = col.heartbeat(n)  # (alive, secs_to_next_beat, secs_remaining) or None
        out[n] = None if hb is None else [hb[0], hb[2] > 0]
    return out


# ── cct dash (D = <root>, a script dir: app.py does `import logs`) ───────────
def case_dash_collect(root, w):
    sys.path.insert(0, root)
    app = _load(os.path.join(root, "app.py"), "c52_dash_app")
    keys = ("engine", "cwd", "mapping_uuid", "cct_uuid", "v2_uuid", "fleet", "state", "flags")
    rows = {r["name"]: {k: r.get(k) for k in keys} for r in app.collect()["rows"]}
    return {"map_dir": app.MAP_DIR, "rows": rows}


def case_dash_bus(root, w):
    sys.path.insert(0, root)
    logs = _load(os.path.join(root, "logs.py"), "c52_dash_logs")
    logs._read_new_bus()
    keys = ("kind", "actor", "target", "project", "text", "extra")
    return {"bus_path": logs.BUS, "events": [{k: e[k] for k in keys} for e in logs._bus["ev"]]}


# ── acme (G = the acme tree's src) ──────────────────────────────────────────
def case_g_messages(root, w):
    ts = _pkg(root, "core.tmux_sessions")
    with open(w["bus"], "rb") as fh:
        first_len = len(fh.readline())

    def rows(res):
        return [[r["from"], r["to"], r["kind"], r["text"]] for r in res["rows"]]

    full = ts.read_messages_range()
    last_ts = full["rows"][-1]["ts"]
    return {
        "bus_path": str(ts._MSG_LOG),
        "rows": rows(full),
        "offsets": [full["start_offset"], full["offset"], full["head_offset"]],
        "after_first": rows(ts.read_messages_range(after_offset=first_len)),
        "before_first_end": rows(ts.read_messages_range(before_offset=first_len)),
        "since_last": len(ts.read_messages_range(since=last_ts)["rows"]),
        "until_before": len(ts.read_messages_range(until="1970-01-01T00:00:00Z")["rows"]),
        "fleet": {f: rows(ts.read_messages_range(fleet=f)) for f in (w["fleet"], w["proj"])},
    }


def case_g_fleets(root, w):
    ts = _pkg(root, "core.tmux_sessions")
    keys = ("name", "role", "engine", "project", "live")
    return [
        {"fleet": f["fleet"], "agents": [[a[k] for k in keys] for a in f["agents"]]}
        for f in ts.read_fleets()
        if f["fleet"] in (w["fleet"], w["proj"])
    ]


def case_g_heartbeats(root, w):
    ts = _pkg(root, "core.tmux_sessions")
    keys = ("name", "message", "interval_s", "duration_s", "active")
    return [[r[k] for k in keys] for r in ts.read_heartbeats() if r["name"] in w["names"]]


def case_g_telegram(root, w):
    tg = _pkg(root, "bridges.telegram_cct")
    return [[tg._choose_channel(r), tg._format_outbound(r)] for r in _bus_records(w)]


def case_g_roster(root, w):
    cr = _pkg(root, "core.cct_roster")
    keys = ("bucket", "status", "name", "uuid", "engine", "fleet", "cwd")
    return sorted([getattr(r, k) for k in keys] for r in cr._parse(json.loads(w["ls_json"])))


def case_g_level(root, w):
    return _pkg(root, "core.db").project_level(w["proj"])


def case_g_status(root, w):
    ob = _pkg(root, "core.observer")
    st = ob.read_mcp_status(w["uuids"][w["names"][0]])
    return {"extracted": [st["state"], st["reason"]], "fresh": st["age_s"] < ob.MCP_FRESH_S}


def case_g_encoder(root, w):
    """Both acme transcript-dir encoders, fed the DORMANT roster row of cct's own ls --json."""
    sd = _pkg(root, "core.stalled_detector")
    cr = sys.modules["core.cct_roster"]
    row = next(r for r in cr._parse(json.loads(w["ls_json"])) if r.bucket == "dormant")
    # api/main.py is the FastAPI app (import = server wiring): exec ONLY its pure encoder.
    src = os.path.join(root, "api", "main.py")
    with open(src) as fh:
        tree = ast.parse(fh.read(), src)
    fn = next(
        n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_cwd_to_project_name"
    )
    ns = {}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), src, "exec"), ns)  # noqa: S102 the consumer's own def
    slug = ns["_cwd_to_project_name"](row.cwd)
    projects = os.path.join(w["home"], ".claude", "projects")
    return {
        "row": [row.name, row.uuid, row.cwd],
        "stalled_detector_finds_transcript": sd._worklog_mtime(row) is not None,
        "api_main_dir_exists": os.path.isdir(os.path.join(projects, slug)),
    }


# ── script-only consumers (~/.cct, ~/.local/bin, bash completion) ───────────
def case_audit_ls(root, w):
    # run_path, not `python <script>`: the script lives in ~/.cct, and a script's own dir is
    # sys.path[0], which every import then LISTS (a guarded read). run_path on a plain file
    # leaves sys.path alone, and cwd=HOME (the sandbox) is the -c entry '' instead.
    # Two divergences from running the script directly: sys.argv is ['-c'] (the script reads
    # no sys.argv) and sys.path[0] is the sandbox HOME, not ~/.cct (it imports only stdlib).
    # That equivalence is a property of THIS script: re-check it if audit-ls-coverage.py ever
    # grows a flag or a sibling import. And since -c puts cwd on sys.path, nothing may be
    # written at the sandbox HOME root (a stray .py there would shadow an import).
    boot = f"import runpy; runpy.run_path({root!r}, run_name='__main__')"
    r = subprocess.run(
        [sys.executable, "-c", boot],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=w["home"],
    )
    lines = r.stdout.splitlines()
    mode = re.search(r"coverage \((\w+) mode\)", r.stdout)
    counts = {ln.split()[0]: ln.split()[1] for ln in lines if ln.startswith(("live-", "dormant"))}
    return {
        "rc": r.returncode,
        "mode": mode and mode.group(1),
        "live-mapped": counts.get("live-mapped"),
        "dormant": counts.get("dormant"),
        "verdict": lines[-1].split()[0] if lines else r.stderr,
    }


def _line_of(path, needle):
    with open(path) as fh:
        return next(ln.strip() for ln in fh if needle in ln)


def case_restore_uuid(root, w):
    """cct-restore-all's own uuid line, run per mapping file exactly as its loop feeds it."""
    line = _line_of(root, "python3 -c")
    out = {}
    for n in w["names"]:
        f = os.path.join(w["map_dir"], n + ".json")
        r = subprocess.run(
            ["bash", "-c", f'{line}\nprintf %s "$u"'],
            capture_output=True,
            text=True,
            env={**os.environ, "f": f},
        )
        out[n] = r.stdout
    return out


def case_completion(root, w):
    """The completion's own name-listing pipeline over the mapping dir."""
    line = _line_of(root, 'command ls "$map_dir"')
    r = subprocess.run(
        ["bash", "-c", line],
        capture_output=True,
        text=True,
        env={**os.environ, "map_dir": w["map_dir"]},
    )
    return r.stdout.splitlines()


def main():
    if not getattr(guard, "C52_GUARD", False):
        sys.exit("c52 runner: the protected-roots guard is not installed (PYTHONPATH)")
    case, root = sys.argv[1], sys.argv[2]
    w = json.load(sys.stdin)
    try:
        got = globals()["case_" + case](root, w)
    finally:
        if guard.report():
            sys.exit(3)
    print(json.dumps({"got": got}))


if __name__ == "__main__":
    main()
