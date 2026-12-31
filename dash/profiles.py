"""The 'Agent profiles' tab: which agent roles / engines / runners cct launches with which docs, skills and settings. READ-ONLY.

Imports nothing from cct (it must stay correct even if cct is wrong): it reads what cct leaves on disk and what the `cct` CLI prints (`cct roles`, `cct org runner --json`), and says plainly where
there is NO single source (the `gaps` list). Every file it lists can be opened through `file_view` (an allow-list: only paths this build listed; never a settings.json, which may hold secrets).

build(home, rows, roles_text, runner, ...) is pure (all inputs passed in) so the test drives it with a fake home.
"""
import json
import os
import re

MAX_FILE = 256 * 1024
SKILL_CAP = 400
_ACCT_DIR = re.compile(r"\.claude-[A-Za-z0-9]{1,8}")  # cct's `<claude dir>-<account>` convention


def config_dirs(home):
    """`.claude` plus every `.claude-<account>` directory in `home` (the cct account convention),
    so a host with accounts other than `b`, or with no `-b` at all, shows its own."""
    try:
        extra = sorted(d for d in os.listdir(home) if _ACCT_DIR.fullmatch(d) and os.path.isdir(os.path.join(home, d)))
    except OSError:
        extra = []
    return (".claude", *extra)
ROLE_RE = re.compile(r"^([A-Za-z0-9_.-]+):(?: \(no docs\))?$")
DOC_RE = re.compile(r"^\s+(ok|MISSING)\s+(\S.*)$")


def parse_roles(text):
    """`cct roles` output -> {role: [{doc, ok}]} in print order."""
    out, cur = {}, None
    for ln in (text or "").splitlines():
        m = ROLE_RE.match(ln)
        if m:
            cur = m.group(1)
            out[cur] = []
            continue
        m = DOC_RE.match(ln)
        if m and cur is not None:
            out[cur].append({"doc": m.group(2).strip(), "ok": m.group(1) == "ok"})
    return out


def _expand(home, p):
    return os.path.join(home, p[2:]) if p.startswith("~/") else p


def _file(home, p, allow):
    full = _expand(home, p)
    try:
        st = os.stat(full)
        ex, size = os.path.isfile(full), st.st_size
    except OSError:
        ex, size = False, 0
    if ex:
        allow.add(full)
    return {"path": p, "full": full, "exists": ex, "size": size}


def _read_json(p):
    try:
        with open(p) as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _read_config(path):
    out = {}
    try:
        with open(path) as fh:
            for ln in fh:
                ln = ln.strip()
                if ln and not ln.startswith("#") and "=" in ln:
                    k, v = ln.split("=", 1)
                    out[k.strip()] = v.strip().strip("'\"")
    except OSError:
        pass
    return out


def _skill_desc(path):
    try:
        with open(path, errors="replace") as fh:
            head = fh.read(4000)
    except OSError:
        return ""
    m = re.search(r"^description:\s*(.+?)\s*$", head, re.M)
    return (m.group(1).strip().strip("'\"") if m else "")[:240]


def scan_skills(root, label, allow, plugin=""):
    """Every <root>/<skill>/SKILL.md (one level)."""
    out = []
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return out
    for n in names:
        sk = os.path.join(root, n, "SKILL.md")
        if os.path.isfile(sk):
            allow.add(sk)
            out.append({"name": n, "desc": _skill_desc(sk), "path": sk, "from": label, "plugin": plugin})
    return out


def scan_plugins(cdir, allow):
    """Skills of the plugins the config dir ENABLES (settings.json enabledPlugins), found in its plugin cache."""
    st = _read_json(os.path.join(cdir, "settings.json"))
    enabled = [k for k, v in (st.get("enabledPlugins") or {}).items() if v]
    out = []
    for key in enabled:
        pname = key.split("@")[0]
        base = os.path.join(cdir, "plugins", "cache")
        hits = []
        try:
            for mk in os.listdir(base):
                pdir = os.path.join(base, mk, pname)
                if os.path.isdir(pdir):
                    for ver in sorted(os.listdir(pdir)):
                        hits.append(os.path.join(pdir, ver, "skills"))
        except OSError:
            pass
        found = False
        for h in hits[-1:]:   # the newest cached version
            sk = scan_skills(h, os.path.basename(cdir) + " plugin " + key, allow, plugin=key)
            out += sk
            found = found or bool(sk)
        if not found:
            out.append({"name": "(" + key + ")", "desc": "enabled plugin; no skills folder found in the plugin cache (it may provide agents/commands/hooks instead)", "path": "", "from": os.path.basename(cdir) + " plugin " + key, "plugin": key})
    return out


def settings_summary(cdir):
    st = _read_json(os.path.join(cdir, "settings.json"))
    perm = st.get("permissions") if isinstance(st.get("permissions"), dict) else {}
    hooks = st.get("hooks") if isinstance(st.get("hooks"), dict) else {}
    return {
        "dir": cdir,
        "exists": bool(st),
        "model": st.get("model") or "",
        "effort": st.get("effortLevel") or "",
        "permission_mode": perm.get("defaultMode") or "",
        "allow": [str(x) for x in (perm.get("allow") or [])][:12],
        "hooks": sorted(hooks),
        "plugins": sorted(k for k, v in (st.get("enabledPlugins") or {}).items() if v),
        "model_settings": {k: v for k, v in (st.get("modelSettings") or {}).items() if isinstance(v, dict)},
        "skip_danger_prompt": bool(st.get("skipDangerousModePermissionPrompt")),
    }


def _users(rows, pred):
    names = sorted(r.get("name", "") for r in rows if pred(r))
    return {"n": len(names), "names": names[:12]}


def cct_models(lifecycle_py):
    """(manager_model, default_model, found) from cct's own source: `MANAGER_MODEL = "opus"` / `DEFAULT_MODEL = "sonnet"` in cct/lifecycle.py (the dash imports nothing from cct, so it reads the constants)."""
    try:
        with open(lifecycle_py) as fh:
            t = fh.read()
        m1, m2 = re.search(r'^MANAGER_MODEL\s*=\s*"([^"]+)"', t, re.M), re.search(r'^DEFAULT_MODEL\s*=\s*"([^"]+)"', t, re.M)
        if m1 and m2:
            return m1.group(1), m2.group(1), True
    except OSError:
        pass
    return "opus", "sonnet", False


def build(home, rows, roles_text, runner, host="", cct_dir=None, project_dirs=(), lifecycle_py=None, briefs_dir=None):
    """The whole tab: {profiles, skillsets, settings, gaps, host}. `rows` = the dash's agent rows (name/engine/model/tags/state)."""
    cct_dir = cct_dir or os.path.join(home, ".cct")
    allow = set()
    cfg = _read_config(os.path.join(cct_dir, "config"))
    mgr_default, def_default, src_found = cct_models(lifecycle_py or "")
    default_model = (cfg.get("CCT_DEFAULT_MODEL") or "").strip()
    mgr_model = (cfg.get("CCT_DEFAULT_MANAGER_MODEL") or "").strip()
    rows = [r for r in rows if isinstance(r, dict) and r.get("state") != "dormant"]   # agents running NOW (every host the dash sees)
    roles = parse_roles(roles_text)
    cdirs = [os.path.join(home, d) for d in config_dirs(home) if os.path.isdir(os.path.join(home, d))]
    sets, settings = {}, []
    for cd in cdirs:
        b = os.path.basename(cd)
        sets[b] = {"title": f"~/{b}", "skills": scan_skills(os.path.join(cd, "skills"), f"~/{b}/skills", allow) + scan_plugins(cd, allow)}
        settings.append(settings_summary(cd))
    for pd in project_dirs:
        sk = scan_skills(os.path.join(pd, ".claude", "skills"), pd + "/.claude/skills", allow)
        if sk:
            sets["project:" + pd] = {"title": f"project {pd}", "skills": sk}
    for s in sets.values():
        s["skills"] = s["skills"][:SKILL_CAP]
    skill_ids = list(sets)
    main_cfg = settings[0] if settings else {}
    model_txt = default_model or def_default
    mgr_txt = mgr_model or mgr_default
    model_src = ("CCT_DEFAULT_MODEL in ~/.cct/config" if default_model else "built-in default (cct/lifecycle.py DEFAULT_MODEL)")
    mgr_src = ("CCT_DEFAULT_MANAGER_MODEL in ~/.cct/config" if mgr_model else "built-in default (cct/lifecycle.py MANAGER_MODEL)" + ("" if src_found else "; cct source not found here, value assumed"))
    is_mgr = lambda r: str(r.get("name", "")).rsplit(":", 1)[-1].endswith(("-manager", "-master"))
    by_name = f"{mgr_txt} for *-manager / *-master names, {model_txt} for the rest (chosen by the agent's NAME at spawn, not by the role)"
    profiles = []
    role_tag = lambda r: "role-" + r
    has_role_tag = lambda r: any(str(t).startswith("role-") for t in (r.get("tags") or []))
    profiles.append({
        "id": "model:manager", "group": "Spawn defaults (model, by agent name)", "title": "*-manager / *-master names", "engine": "claude", "model": mgr_txt + " (" + mgr_src + ")", "effort": "", "files": [], "skillsets": [], "settings": [],
        "users": _users(rows, is_mgr), "note": "a FRESH claude spawn whose name ends in -manager or -master gets this model unless -m is given; a resume keeps what the agent recorded (no existing agent changes model)", "source": "cct/lifecycle.py spawn_model (CCT_DEFAULT_MANAGER_MODEL)",
    })
    profiles.append({
        "id": "model:other", "group": "Spawn defaults (model, by agent name)", "title": "every other name", "engine": "claude", "model": model_txt + " (" + model_src + ")", "effort": "", "files": [], "skillsets": [], "settings": [],
        "users": _users(rows, lambda r: (r.get("engine") or "") == "claude" and not is_mgr(r)), "note": "a FRESH claude spawn without -m; count = running claude agents not named *-manager / *-master", "source": "cct/lifecycle.py spawn_model (CCT_DEFAULT_MODEL)",
    })
    bdir = briefs_dir or os.path.join(home, "Agent/cct/reviews/briefs")
    foot = os.path.join(bdir, "_footer.md")
    try:
        nbr = len([x for x in os.listdir(bdir) if x.endswith((".md", ".txt"))])
    except OSError:
        nbr = 0
    profiles.append({
        "id": "briefs:dispatch", "group": "Manager dispatch briefs", "title": "cct-master dispatch briefs", "engine": "", "model": "", "effort": "", "skillsets": [], "settings": [],
        "files": [_file(home, foot if not foot.startswith(home) else "~/" + os.path.relpath(foot, home), allow)], "users": {"n": nbr, "names": []},
        "note": "the footer cct-master appends to the briefs it dispatches to managers (NOT part of cct's spawn). 'agents' here = number of brief files in " + bdir + ".", "source": "cct-master's convention: reviews/briefs/_footer.md",
    })
    for role, docs in roles.items():
        if role == "dev":
            users = _users(rows, lambda r: not has_role_tag(r))
            note = "the default for a fresh spawn; NOT recorded on the agent, so this counts every agent with no explicit role tag (includes masters spawned before roles existed)"
        else:
            users = _users(rows, lambda r, role=role: role_tag(role) in (r.get("tags") or []))
            note = "recorded as the tag role-" + role + " on the agent" + ("; the default for --bench / --test / --ttl spawns" if role == "empty" else "")
        profiles.append({
            "id": "role:" + role, "group": "Spawn roles", "title": role, "engine": "(any: the role is only a doc list)", "model": by_name, "effort": (main_cfg.get("effort") or "") + (" (settings.json, not per role)" if main_cfg.get("effort") else "(not set)"),
            "files": [_file(home, d["doc"], allow) for d in docs], "skillsets": skill_ids, "settings": [s["dir"] for s in settings],
            "users": users, "note": note, "source": "cct/roles.py DEFAULTS + <cct_dir>/roles.json (the `cct roles` list below)",
        })
    for eng, eff in (("claude", "settings.json effortLevel / modelSettings per model (claude)"), ("codex", "spawn --effort -> -c model_reasoning_effort (codex only)"), ("opencode", "no effort setting (cct refuses --effort)"), ("agy", "no effort setting (cct refuses --effort)")):
        users = _users(rows, lambda r, eng=eng: (r.get("engine") or "") == eng)
        if not users["n"] and eng in ("agy",):
            continue
        profiles.append({
            "id": "engine:" + eng, "group": "Engines", "title": eng, "engine": eng, "model": (model_txt + " for a fresh spawn (" + model_src + ")") if eng == "claude" else "the engine's own default (cct passes no --model unless given)",
            "effort": eff, "files": [], "skillsets": skill_ids if eng == "claude" else [], "settings": [s["dir"] for s in settings] if eng == "claude" else [],
            "users": users, "note": "agents currently on this engine" + ("" if eng == "claude" else "; claude skills and settings.json do not apply to it"), "source": "cct/engines.py ENGINES",
        })
    kinds = {}
    for o in (runner or {}).get("orgs") or []:
        kinds.setdefault(o.get("runner") or "scope", []).append(o.get("org"))
    for kind in ("scope", "container"):
        orgs = kinds.get(kind, [])
        profiles.append({
            "id": "runner:" + kind, "group": "Runners (per org)", "title": "runner: " + kind, "engine": "", "model": "", "effort": "",
            "files": [], "skillsets": [], "settings": [],
            "users": {"n": len(orgs), "names": orgs[:12]},
            "note": ("agents run on the host in their org folder, host network" if kind == "scope" else "ONE long-lived rootless Podman container per org: read-only root, all capabilities dropped, no network namespace (egress only through the per-org broker), only the org folder mounted; flag CCT_RUNNER_CONTAINER is " + ("ON" if (runner or {}).get("flag") else "OFF") + " (a container org with the flag off is REFUSED, never run on the host)") + ". 'agents' here = number of ORGS with this runner.",
            "source": "`cct org runner --json` (cct/containerrunner.py)",
        })
    def mb(n):
        return f"{int(n) // (1024 * 1024)} MB" if isinstance(n, (int, float)) and n else "-"
    for cp in (runner or {}).get("profiles") or []:   # `cct org runner --json` "profiles": one row per org/fleet that launches in the org container (read-only, nothing probed)
        net, lim = cp.get("net") or {}, cp.get("limits") or {}
        fl = cp.get("fleet") or ""
        profiles.append({
            "id": "runner:container:" + str(cp.get("org")) + "/" + fl, "group": "Runners (per org)", "title": "container: " + str(cp.get("org")) + (" / " + fl if fl else " (whole org)"),
            "engine": ", ".join(cp.get("engines") or []), "model": "", "effort": "", "files": [_file(home, cp["folder"], allow)] if cp.get("folder") else [], "skillsets": [], "settings": [],
            "users": _users(rows, lambda r, fl=fl: bool(fl) and r.get("fleet") == fl),
            "note": ("container runner " + ("ENABLED" if cp.get("enabled") else "OFF (host flag CCT_RUNNER_CONTAINER; a container org is refused, never run on the host)")
                     + f"; user {cp.get('user')}; image {cp.get('image')}; state {cp.get('state')}; folder {cp.get('folder')}; net {net.get('mode')}" + (" allow " + ", ".join(net.get("allow") or []) if net.get("allow") else "")
                     + f"; limits mem {mb(lim.get('mem_max'))}, cpu {lim.get('cpu_quota')}%, pids {lim.get('pids')}; secrets (names) " + (", ".join(cp.get("secrets") or []) or "none")),
            "source": "`cct org runner --json` profiles (cct/containerrunner.py)",
        })
    profiles.append({
        "id": "spawn:throwaway", "group": "Spawn modes", "title": "throwaway (--bench / --test / --ttl / test-looking name)", "engine": "", "model": model_txt, "effort": "", "files": [], "skillsets": [], "settings": [],
        "users": {"n": 0, "names": []}, "note": "role defaults to 'empty' (no docs); there is no separate bench / experiments profile: they are ordinary spawns with these flags. Not counted (not recorded on the agent).", "source": "cct/lifecycle.py _apply_role",
    })
    gaps = [
        {"what": "Model and effort are not part of a role", "detail": "cct/roles.py profiles are lists of doc paths only. The model of a fresh claude spawn is chosen by the agent's NAME (lifecycle.spawn_model: *-manager / *-master => " + mgr_txt + ", else " + model_txt + "), whatever its --role; a master role on a dev-named agent gets " + model_txt + ". Effort comes from the claude config dir's settings.json, not from the role."},
        {"what": "Skills and settings are per config dir, not per role", "detail": "Which skills an agent has depends on the claude config dir its ACCOUNT uses (~/.claude vs ~/.claude-b) plus the project's .claude/skills and enabled plugins; a role cannot add or remove a skill. Settings (permission mode, hooks, plugins) are per config dir the same way."},
        {"what": "Role docs are hard-coded absolute paths", "detail": "roles.DEFAULTS names ~/Agent/... files that exist only on some hosts; a missing one is skipped with a warning at spawn (shown MISSING here). <cct_dir>/roles.json " + ("exists" if os.path.isfile(os.path.join(cct_dir, "roles.json")) else "does not exist on this host") + "."},
        {"what": "Permission mode is global", "detail": "yolo is one state file (~/.cct/yolo = " + (open(os.path.join(cct_dir, "yolo")).read().strip() if os.path.isfile(os.path.join(cct_dir, "yolo")) else "absent") + "), not per role or agent; heartbeats are set per agent at runtime, with no role default."},
        {"what": "Only THIS host is read", "detail": "Skills, settings and role docs are read from the host this dash runs on (" + (host or "local") + "). Other hosts' files differ and are not read from here: open that host's dash."},
        {"what": "No bench / experiments profile", "detail": "There is no named bench or experiments profile in cct; they are the throwaway spawn mode (role empty) plus whatever flags the spawner passes."},
    ]
    return {"host": host, "profiles": profiles, "skillsets": sets, "settings": settings, "gaps": gaps, "paths": sorted(allow), "config": {k: v for k, v in cfg.items() if re.search(r"MODEL|EFFORT|ROLE|RUNNER|YOLO|HEART|SPAWN", k)}}


def file_view(path, allow):
    """The text of one listed file (JSON-able dict), or {'error': ...}. `allow` is the path list the last build returned."""
    p = os.path.realpath(path or "")
    if not any(os.path.realpath(a) == p for a in allow):
        return {"error": "not a file this tab lists"}
    try:
        with open(p, "rb") as fh:
            raw = fh.read(MAX_FILE + 1)
    except OSError as e:
        return {"error": "cannot read: " + str(e)}
    return {"path": p, "text": raw[:MAX_FILE].decode("utf-8", "replace"), "truncated": len(raw) > MAX_FILE, "size": os.path.getsize(p)}


def lifecycle_path():
    """cct/lifecycle.py next to the `cct` launcher on this host ('' when not found)."""
    import shutil
    b = shutil.which("cct")
    return os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(b))), "cct", "lifecycle.py") if b else ""


def local_inputs():
    """What build() needs from THIS host: (roles_text, runner, lifecycle path, project dirs)."""
    import subprocess

    def run(a):
        try:
            r = subprocess.run(a, capture_output=True, text=True, timeout=20)
            return r.stdout if r.returncode == 0 else ""
        except (OSError, subprocess.TimeoutExpired):
            return ""

    try:
        runner = json.loads(run(["cct", "org", "runner", "--json"]) or "{}")
    except ValueError:
        runner = {}
    home = os.path.expanduser("~")
    proj = [d for d in (os.path.join(home, "Agent/cct/cct-clean"),) if os.path.isdir(d)]
    return run(["cct", "roles"]), runner, lifecycle_path(), proj


_DRIVER = '''
import json, os, sys
_mode = sys.argv[1]
_rows = json.loads(%(rows)r)
_roles, _runner, _lc, _proj = local_inputs()
_v = build(os.path.expanduser("~"), _rows, _roles, _runner, host=%(host)r, project_dirs=_proj, lifecycle_py=_lc)
print(json.dumps(_v if _mode == "build" else file_view(sys.argv[2], _v["paths"])))
'''


def remote_script(rows, host):
    """The python source to pipe into `ssh <host> python3 - build|file [path]`: this module + a driver (the remote host needs nothing installed beyond cct and python3)."""
    with open(__file__.replace(".pyc", ".py")) as fh:
        src = fh.read()
    return src + _DRIVER % {"rows": json.dumps(rows), "host": host}
