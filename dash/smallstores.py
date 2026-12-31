"""Write-through bridge. Dashboard reads stay on the existing JSON mirrors."""

import json
import os
import shutil
import subprocess

import reportdb

STORES = ("fleet_repos", "dash_favorites", "dash_archive")  # dash_org_assign retired by #121 (the engine verbs own org membership)


def enabled(store):
    return reportdb.config(store) is not None


def file_path(store, key, default):
    if not enabled(store):
        return os.environ.get(key, default)
    return os.path.expanduser(os.path.expandvars(reportdb.environment().get(key) or default))


def edit(store, **intent):
    try:
        r = subprocess.run(
            [shutil.which("cct") or "cct", "db", "edit", store, "--stdin"],
            input=json.dumps(intent), capture_output=True, text=True, timeout=35,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return 503, {"ok": False, "error": f"Could not reach the settings store: {e}"}
    if r.returncode:
        error = r.stderr.strip() or "The settings write failed"
        code = (409 if "too many" in error else 400) if r.returncode == 1 else 503
        return code, {"ok": False, "error": error}
    try:
        result = json.loads(r.stdout)
        if not isinstance(result.get("document"), dict) or not isinstance(result.get("changed"), int):
            raise ValueError("invalid write receipt")
    except (AttributeError, ValueError):
        return 503, {"ok": False, "error": "The write may have applied; refresh before retrying"}
    return 200, result
