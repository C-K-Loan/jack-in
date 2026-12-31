"""cct tasks and projects — the cct-owned task store (#65): contracts `task` and `project`.

A task is a record under `<cct_dir>/tasks/<project>.json` (one file per project, locked, atomic) and
a project a row in `<cct_dir>/projects.json`. Ids are `<project>-<num>`, counted per project. Rows
an earlier cct imported from another tracker keep their id, `ref` and `source` as they are.

Scope rule (TSK-01..03, carried over from the client): a bare `<num>` is scoped to the CALLER's
project (its mapping, else the cwd's); a full `<project>-<num>` id that names another project is
refused unless `--project` says so — a cross-fleet edit is one deliberate flag, never a typo.
"""

from __future__ import annotations

import os
import re
import time
from typing import TYPE_CHECKING, Any

from . import db, dbsmall, dbtasks, names, orgs, privacy, privdirs, userhooks
from . import mapping as mapping_mod
from .errors import CctError, usage
from .jsonio import locked, read_json, write_json_atomic
from .lifecycle import self_session_name

if TYPE_CHECKING:
    from .config import Config
    from .resolve import World

__all__ = [
    "PRIORITIES",
    "STATUSES",
    "add",
    "project_ls",
    "project_register",
    "project_show",
    "rows",
    "set_status",
    "show",
    "title",
]

STATUSES = ("todo", "claimed", "in_progress", "blocked", "review", "done", "archived")
OPEN_STATUSES = ("todo", "claimed", "in_progress", "blocked", "review")
# CLI spellings -> the stored word (the old client's aliases plus the legacy enums)
_STATUS_WORDS = {
    "in-progress": "in_progress",
    "wip": "in_progress",
    "ready-for-review": "review",
    "ready_for_review": "review",
    "ready_to_review": "review",
    "blocked_human": "blocked",
    "deleted": "archived",
}
PRIORITIES = ("critical", "high", "medium", "low", "backlog")
TIERS = ("tier1_bare", "tier2_dev", "tier3_live", "tier4_product")
TITLE_MAX = 200
_ID_RE = re.compile(r"^(?:(.+)-)?(\d{1,6})$")  # the project part is validated by names (RES-23)
_PROJECT_STATUSES = ("active", "dormant", "archived")


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# ── store ────────────────────────────────────────────────────────────────────
def _project_path(cfg: Config, project: str) -> str:
    return os.path.join(cfg.task_dir, f"{project}.json")


def _load_project_file(cfg: Config, project: str) -> dict[str, Any]:
    if db.enabled(cfg, "tasks"):
        return dbtasks.read_tasks(cfg, project)
    d = read_json(_project_path(cfg, project))
    if not isinstance(d, dict) or not isinstance(d.get("tasks"), list):
        return {"v": 1, "project": project, "next": 1, "tasks": []}
    return d


def _write_project_file(cfg: Config, project: str, d: dict[str, Any]) -> None:
    privdirs.makedirs(cfg.task_dir)
    write_json_atomic(_project_path(cfg, project), d, indent=2)


def _projects(cfg: Config) -> dict[str, Any]:
    if db.enabled(cfg, "projects"):
        return dbtasks.read_projects(cfg)
    d = read_json(cfg.projects_file)
    if not isinstance(d, dict) or not isinstance(d.get("projects"), dict):
        return {"v": 1, "projects": {}}
    return d


def _write_projects(cfg: Config, d: dict[str, Any]) -> None:
    privdirs.makedirs(os.path.dirname(cfg.projects_file))
    write_json_atomic(cfg.projects_file, d, indent=2)


# ── identity and scope ──────────────────────────────────────────────────────
def _caller(cfg: Config, world: World, name: str | None) -> str:
    """The writer's name: --name, else the ladder, else '' (a human at a terminal)."""
    if name:
        names.validate_name(name, what="--name")
        return name
    return self_session_name(cfg, world) or ""


def scope(cfg: Config, world: World, name: str | None, override: str = "") -> str:
    """The project a bare id or a new task belongs to: --project > mapping > cwd."""
    if override:
        return names.validate_name(override, what="--project value")
    who = _caller(cfg, world, name)
    m = (mapping_mod.load_listing(cfg, who) or {}) if who else {}
    project = str(m.get("project") or "") or orgs.project_of_cwd(cfg, os.getcwd())
    if not project or project == "global":
        # "or in a bare org folder", like `fleet.register`'s twin refusal: since the reorg an
        # org folder infers `global` too, and 99 bus rows come from sessions parked in one, so
        # the parenthetical named the less likely of the two ways to get here.
        raise usage(
            "cct task: no project scope — pass --project <p> (you are at the agent root "
            "or in a bare org folder)"
        )
    return names.validate_name(project, what="project")


def parse_id(raw: str, scope_project: str, *, override: bool) -> tuple[str, int]:
    """`<project>-<num>` or a bare `<num>` -> (project, num); TSK-02 cross-project refusal."""
    m = _ID_RE.fullmatch(raw.strip())
    if not m:
        raise usage(f"cct task: bad id {raw!r} — want <project>-<num> or <num>")
    project, num = m.group(1) or scope_project, int(m.group(2))
    names.validate_name(project, what="task id project")
    if project != scope_project and not override:
        raise usage(
            f"cct task: {raw!r} belongs to project '{project}', your scope is '{scope_project}' —"
            f" pass --project {project} to edit it on purpose"
        )
    return project, num


def _status_word(word: str) -> str:
    w = _STATUS_WORDS.get(word.strip().lower(), word.strip().lower())
    if w not in STATUSES:
        raise usage(f"cct task: unknown status {word!r} — one of {', '.join(STATUSES)}")
    return w


# ── verbs ───────────────────────────────────────────────────────────────────
def add(
    cfg: Config,
    world: World,
    title_text: str,
    *,
    project: str = "",
    priority: str = "medium",
    assigned_to: str = "",
    role_for: str = "",
    ref: str = "",
    description: str = "",
    depends_on: list[int] | None = None,
    name: str | None = None,
) -> dict[str, Any]:
    """Open a task in the caller's (or --project's) project; returns the record."""
    title_text = title_text.strip()
    if not title_text:
        raise usage("cct task add: a task needs a title")
    if len(title_text) > TITLE_MAX:
        raise usage(f"cct task add: title is {len(title_text)} chars, limit {TITLE_MAX}")
    if priority not in PRIORITIES:
        raise usage(f"cct task add: --priority must be one of {', '.join(PRIORITIES)}")
    proj = scope(cfg, world, name, project)
    by = _caller(cfg, world, name)
    if db.enabled(cfg, "tasks"):
        return dbsmall.write(
            cfg,
            "tasks",
            "add",
            {
                "project": proj,
                "title": title_text,
                "description": description.strip(),
                "priority": priority,
                "assigned_to": assigned_to,
                "role_for": role_for,
                "depends_on": list(depends_on or []),
                "ref": ref,
                "by": by,
                "ts": _now(),
                **privacy.stamp(cfg, by, assigned_to),
            },
        )
    with locked(_project_path(cfg, proj)):
        d = _load_project_file(cfg, proj)
        num = int(d.get("next") or 1)
        rec = {
            "v": 1,
            "id": f"{proj}-{num}",
            "project": proj,
            "num": num,
            "title": title_text,
            "description": description.strip(),
            "status": "todo",
            "priority": priority,
            "assigned_to": assigned_to,
            "role_for": role_for,
            "depends_on": list(depends_on or []),
            "ref": ref,
            "created_by": by,
            "source": "cct",
            "created_at": _now(),
            "updated_at": _now(),
            "closed_at": "",
            "history": [{"ts": _now(), "by": by, "status": "todo", "note": ""}],
            **privacy.stamp(cfg, by, assigned_to),
        }
        d["next"] = num + 1
        d["tasks"].append(rec)
        _write_project_file(cfg, proj, d)
    return rec


def set_status(
    cfg: Config,
    world: World,
    raw_id: str,
    word: str,
    *,
    note: str = "",
    project: str = "",
    assigned_to: str | None = None,
    name: str | None = None,
) -> dict[str, Any]:
    """Move a task to a status (and optionally assign it); appends to its history."""
    status = _status_word(word)
    proj, num = parse_id(raw_id, scope(cfg, world, name, project), override=bool(project))
    by = _caller(cfg, world, name)
    if status == "review":  # the quality gate (CCT_HOOK_READY, default off): exit 2 vetoes
        userhooks.ready_gate(cfg, id=f"{proj}-{num}", project=proj, by=by, note=note.strip())
    if db.enabled(cfg, "tasks"):
        return dbsmall.write(
            cfg,
            "tasks",
            "status",
            {
                "project": proj,
                "num": num,
                "status": status,
                "by": by,
                "ts": _now(),
                "note": note.strip(),
                "assigned_to": assigned_to,
                **privacy.stamp(cfg, by, assigned_to),
            },
        )
    with locked(_project_path(cfg, proj)):
        d = _load_project_file(cfg, proj)
        rec: dict[str, Any] | None = next((t for t in d["tasks"] if t.get("num") == num), None)
        if rec is None:
            raise usage(f"cct task: no task {proj}-{num}")
        rec["status"] = status
        if assigned_to is not None:
            rec["assigned_to"] = assigned_to
        rec["updated_at"] = _now()
        rec.update(privacy.stamp(cfg, by, assigned_to, prior=rec))
        rec["closed_at"] = _now() if status in ("done", "archived") else ""
        rec.setdefault("history", []).append(
            {"ts": _now(), "by": by, "status": status, "note": note.strip()}
        )
        _write_project_file(cfg, proj, d)
    return rec


def rows(
    cfg: Config,
    *,
    project: str = "",
    status: str = "",
    assigned_to: str = "",
    open_only: bool = False,
) -> list[dict[str, Any]]:
    """Tasks across one project (or every project file), newest first inside a project."""
    try:
        files = (
            dbtasks.task_files(cfg)
            if db.enabled(cfg, "tasks")
            else sorted(f for f in os.listdir(cfg.task_dir) if f.endswith(".json"))
        )
    except OSError:
        return []
    want_status = _status_word(status) if status else ""
    out: list[dict[str, Any]] = []
    for f in files:
        proj = f[:-5]
        if project and proj != project:
            continue
        for t in _load_project_file(cfg, proj)["tasks"]:
            if not isinstance(t, dict) or not t.get("id"):
                continue
            if want_status and t.get("status") != want_status:
                continue
            if open_only and t.get("status") not in OPEN_STATUSES:
                continue
            if assigned_to and t.get("assigned_to") != assigned_to:
                continue
            out.append(t)
    return out


def show(
    cfg: Config, world: World, raw_id: str, *, project: str = "", name: str | None = None
) -> dict[str, Any]:
    """One task by id; a bare id is scoped like `status`, a full id needs no scope (read-only)."""
    m = _ID_RE.fullmatch(raw_id.strip())
    if m and m.group(1) and not project:
        proj, num = names.validate_name(m.group(1), what="task id project"), int(m.group(2))
    else:
        proj, num = parse_id(raw_id, scope(cfg, world, name, project), override=True)
    found: dict[str, Any] | None = next(
        (t for t in _load_project_file(cfg, proj)["tasks"] if t.get("num") == num), None
    )
    if found is None:
        raise usage(f"cct task: no task {proj}-{num}")
    return found


def title(cfg: Config, ref: str) -> str:
    """The title behind a `task:<project>-<num>` ref, '' when the store has no such task."""
    m = _ID_RE.fullmatch(ref.strip())
    if not m or not m.group(1):
        return ""
    try:
        names.validate_name(m.group(1), what="task ref project")
    except CctError:
        return ""
    if db.enabled(cfg, "tasks"):
        return dbtasks.title(cfg, m.group(1), int(m.group(2)))
    for t in _load_project_file(cfg, m.group(1))["tasks"]:
        if isinstance(t, dict) and t.get("num") == int(m.group(2)):
            return str(t.get("title") or "")
    return ""


def shown(cfg: Config, rec: dict[str, Any]) -> dict[str, Any]:
    """A task as any reader may see it: no text a private agent wrote or was given."""
    history = [h for h in rec.get("history") or [] if isinstance(h, dict)]
    out = privacy.blank(
        cfg,
        rec,
        ("title", "description"),
        (rec.get("created_by"), rec.get("assigned_to"), *(h.get("by") for h in history)),
        (rec.get("fleet"), rec.get("project")),
    )
    if out is rec or not history:
        return out
    return {
        **out,
        "history": [{**h, "note": privacy.STUB} if h.get("note") else h for h in history],
    }


def render(tasks: list[dict[str, Any]]) -> str:
    """Scan-able lines: id, status, priority, assignee, title."""
    if not tasks:
        return ""
    wide = max(len(str(t.get("id") or "")) for t in tasks)
    lines = []
    for t in tasks:
        who = f"  @{t['assigned_to']}" if t.get("assigned_to") else ""
        pr = t.get("pr")
        cell = f"  PR #{pr['number']} {pr['state'] or '?'}" if pr else ""
        if pr and pr.get("stale"):
            cell += f" ({pr['stale']})"
        lines.append(
            f"  {t.get('id'):<{wide}}  {t.get('status'):<11} {t.get('priority'):<8} "
            f"{t.get('title')}{who}{cell}"
        )
    return "\n".join(lines)


# ── projects ────────────────────────────────────────────────────────────────
def project_register(
    cfg: Config,
    world: World,
    project: str,
    *,
    fleet: str = "",
    tier: str = "",
    review_target: str = "",
    path: str = "",
    org: str = "",
    display_name: str = "",
    name: str | None = None,
) -> dict[str, Any]:
    """Create or refresh a project row; non-empty values win, empty ones keep the prior."""
    proj = names.validate_name(project, what="--project value")
    if tier and tier not in TIERS:
        raise usage(f"cct project register: --tier must be one of {', '.join(TIERS)}")
    if path and not path.startswith("/"):
        raise usage("cct project register: --path must be absolute")
    by = _caller(cfg, world, name)
    if db.enabled(cfg, "projects"):
        return dbsmall.write(
            cfg,
            "projects",
            "register",
            {
                "name": proj,
                "fleet": fleet,
                "tier": tier,
                "review_target": review_target,
                "path": path,
                "org": org,
                "display_name": display_name,
                "registered_by": by,
                "root": cfg.agent_root,
                "ts": _now(),
                **privacy.stamp(cfg, by),
            },
        )
    with locked(cfg.projects_file):
        d = _projects(cfg)
        prev = d["projects"].get(proj) if isinstance(d["projects"].get(proj), dict) else {}
        rec = {
            "v": 1,
            "name": proj,
            "fleet": fleet or str(prev.get("fleet") or ""),
            "tier": tier or str(prev.get("tier") or "tier1_bare"),
            "review_target": review_target or str(prev.get("review_target") or ""),
            "path": path or str(prev.get("path") or os.path.join(cfg.agent_root, proj)),
            "org": org or str(prev.get("org") or ""),
            "display_name": display_name or str(prev.get("display_name") or proj),
            "status": str(prev.get("status") or "active"),
            "source": str(prev.get("source") or "cct"),
            "registered_by": by or str(prev.get("registered_by") or ""),
            "created_at": str(prev.get("created_at") or _now()),
            "updated_at": _now(),
            **privacy.stamp(cfg, by, prior=prev),
        }
        d["projects"][proj] = rec
        _write_projects(cfg, d)
    return rec


def project_ls(cfg: Config) -> list[dict[str, Any]]:
    """Every registered project, by name."""
    return [v for _k, v in sorted(_projects(cfg)["projects"].items()) if isinstance(v, dict)]


def project_show(cfg: Config, project: str) -> dict[str, Any]:
    """One project row, or a usage refusal."""
    rec = _projects(cfg)["projects"].get(project)
    if not isinstance(rec, dict):
        raise usage(
            f"cct project: no project {project!r} — cct project register --project {project}"
        )
    return rec
