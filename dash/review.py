"""REVIEW attachments: which local files an agent's `file:/abs/path` may make the dashboard preview (#24 C2).

Split out of app.py (#25 structure): no globals of app.py, only the roots below. app.py re-exports the names, so
`app.review_file`, `app.REVIEW_ROOTS` (the SAME list: tests append to it) keep working.
"""

import os
import posixpath
import urllib.parse

HOME = os.path.expanduser("~")
AGENT_ROOT = f"{HOME}/Agent"
UPLOAD_DIR = os.environ.get("CCT_DASH_UPLOADS", f"{HOME}/.cct/dash-uploads")  # screenshots pasted into a chat

REVIEW_TYPES = {".md": ("md", "text/plain; charset=utf-8", 512 * 1024), ".txt": ("txt", "text/plain; charset=utf-8", 512 * 1024),
                ".png": ("image", "image/png", 12 << 20), ".jpg": ("image", "image/jpeg", 12 << 20), ".jpeg": ("image", "image/jpeg", 12 << 20),
                ".gif": ("image", "image/gif", 12 << 20), ".webp": ("image", "image/webp", 12 << 20),
                ".mp4": ("video", "video/mp4", 60 << 20), ".webm": ("video", "video/webm", 60 << 20)}
REVIEW_DENY = {".ssh", ".gnupg", ".aws", ".kube", ".docker", ".claude", ".codex", ".config", ".cct"}
# #24 C2: a `file:/abs/path` in an agent's REVIEW status is AGENT-CHOSEN; without roots it made the dashboard serve any md/txt/
# image/video on the machine to the owner's browser (~/.claude memory, other users' notes). Only these roots, plus the item's own
# cwd and CCT_DASH_REVIEW_ROOTS (colon-separated), are previewable; the deny set applies to the part BELOW the root, so the
# uploads dir under ~/.cct stays servable while ~/Agent/x/.claude/... does not.
BULK_AGENT = os.environ.get("CCT_DASH_REVIEW_BULK_ROOT", "")   # a second folder that holds project trees, here and on the other hosts; unset = none
BULK_AGENT = posixpath.normpath(BULK_AGENT) if BULK_AGENT.startswith("/") and BULK_AGENT.strip("/") else ""
REVIEW_ROOTS = [AGENT_ROOT] + ([BULK_AGENT] if os.path.isdir(BULK_AGENT) else []) + [r for r in os.environ.get("CCT_DASH_REVIEW_ROOTS", "").split(":") if r]


def review_root_of(path, extra=()):
    """The MOST SPECIFIC allowed root `path` sits under, or ''. Longest wins so the uploads dir (under ~/.cct) is judged as
    itself, not as a `.cct` below a wider root."""
    hits = []
    for root in [*REVIEW_ROOTS, UPLOAD_DIR, *[r for r in extra if r]]:  # UPLOAD_DIR is defined further down
        root = os.path.realpath(root)
        if path == root or path.startswith(root + os.sep):
            hits.append(root)
    return max(hits, key=len) if hits else ""


def review_file(rec, k):
    """(path, kind, ctype, cap, error) for attachment k of a stored review item. The path comes from the stored item, never from the client.
    Only this machine's files, only safe types, never a URL, never a credentials dir."""
    files = rec.get("files") or []
    if not isinstance(k, int) or not 0 <= k < len(files):
        return None, "", "", 0, "no such attachment"
    raw = files[k]
    if rec.get("host"):
        return None, "", "", 0, f"the file is on {rec['host']}: fetched over ssh (see review_remote_plan)"
    if not isinstance(raw, str) or not raw.startswith("/") or "\x00" in raw:
        return None, "", "", 0, "not an absolute local path"
    return review_check(os.path.realpath(raw), extra=(rec.get("cwd") or "",))


def review_check(path, extra=()):
    ext = os.path.splitext(path)[1].lower()
    if ext not in REVIEW_TYPES:
        return None, "", "", 0, f"no preview for {ext or 'this file type'} (md, txt, png, jpg, gif, webp, mp4, webm only)"
    root = review_root_of(path, extra)
    if not root:
        return None, "", "", 0, "refused: outside the review roots (the project, ~/Agent, the uploads dir)"
    if REVIEW_DENY & set(path[len(root):].split(os.sep)):
        return None, "", "", 0, "refused: credentials or config directory"
    if not os.path.isfile(path):
        return None, "", "", 0, "file not found"
    kind, ctype, cap = REVIEW_TYPES[ext]
    return path, kind, ctype, cap, ""


def review_rel(rec, k, rel):
    """A file an attached md/txt points at (image, link): resolved against that file's directory, must stay inside it, same type/deny rules."""
    base, kind, _, _, err = review_file(rec, k)
    if err or kind not in ("md", "txt"):
        return None, "", "", 0, err or "relative files resolve only from an md/txt attachment"
    rel = urllib.parse.unquote(str(rel or "")).split("#")[0].split("?")[0]
    rel = rel[7:] if rel.startswith("file://") else rel
    if not rel or "\x00" in rel or len(rel) > 400:
        return None, "", "", 0, "bad path"
    root = os.path.dirname(base)
    path = os.path.realpath(os.path.join(root, rel))
    if not path.startswith(root + os.sep):
        return None, "", "", 0, "refused: outside the attachment's folder"
    return review_check(path, extra=(rec.get("cwd") or "",))


def review_fileinfo(rec, k):
    name = os.path.basename(str((rec.get("files") or [""])[k]))
    if rec.get("host"):   # remote: no ssh here (this runs on every state compute); the type is judged now, the file when it is opened
        raw = str((rec.get("files") or [""])[k])
        ext = os.path.splitext(raw)[1].lower()
        if ext not in REMOTE_TYPES:
            return {"name": name, "path": raw, "ok": False, "error": f"no remote preview for {ext or 'this file type'} (md, txt, png, jpg, gif, webp only)"}
        return {"name": name, "path": raw, "ok": True, "kind": REMOTE_TYPES[ext][0], "remote": rec["host"]}
    path, kind, ctype, cap, err = review_file(rec, k)
    if err:
        return {"name": name, "path": str(rec["files"][k]), "ok": False, "error": err}
    size = os.path.getsize(path)
    if kind in ("md", "txt"):   # the text previews are truncated, not refused
        return {"name": name, "path": rec["files"][k], "ok": True, "kind": kind, "size": size, "truncated": size > cap}
    if size > cap:
        return {"name": name, "path": rec["files"][k], "ok": False, "kind": kind, "size": size, "error": f"too large to preview ({size >> 20} MB, cap {cap >> 20} MB)"}
    return {"name": name, "path": rec["files"][k], "ok": True, "kind": kind, "size": size}


# ---- a review file that lives on the OTHER host (the item's `host`): fetched read-only over the shared ssh master by app.py. The rules are the local ones, applied to the REMOTE path: only md/txt/images (no video: too big
# to pull over ssh), under that host's ~/Agent, CCT_DASH_REVIEW_BULK_ROOT, its uploads dir or the item's own cwd, never below a credentials/config dir; the path is realpath'ed THERE, so a symlink cannot lead out of a root.
REMOTE_TYPES = {e: v for e, v in REVIEW_TYPES.items() if v[0] in ("md", "txt", "image")}


def remote_roots(home, cwd=""):
    roots = [f"{home}/Agent", BULK_AGENT, f"{home}/.cct/dash-uploads", cwd]
    return [posixpath.normpath(r) for r in roots if r and r.startswith("/") and home.startswith("/")]


def remote_check(path, home, cwd=""):
    """(kind, ctype, cap, error) for an absolute path on the remote host (already realpath'ed there, or only lexical for the pre-check)."""
    if not isinstance(path, str) or not path.startswith("/") or "\x00" in path or "\n" in path or len(path) > 1000:
        return "", "", 0, "not an absolute path"
    path = posixpath.normpath(path)
    ext = os.path.splitext(path)[1].lower()
    if ext not in REMOTE_TYPES:
        return "", "", 0, f"no remote preview for {ext or 'this file type'} (md, txt, png, jpg, gif, webp only)"
    hits = [r for r in remote_roots(home, cwd) if path == r or path.startswith(r + "/")]
    if not hits:
        return "", "", 0, "refused: outside the review roots on that host (~/Agent, CCT_DASH_REVIEW_BULK_ROOT, the uploads dir, the item's project)"
    root = max(hits, key=len)
    if REVIEW_DENY & set(path[len(root):].split("/")):
        return "", "", 0, "refused: credentials or config directory"
    kind, ctype, cap = REMOTE_TYPES[ext]
    return kind, ctype, cap, ""


def remote_rel(base_real, rel):
    """A file an attached remote md/txt points at, resolved against the (real) directory of that file; must stay inside it."""
    rel = urllib.parse.unquote(str(rel or "")).split("#")[0].split("?")[0]
    rel = rel[7:] if rel.startswith("file://") else rel
    if not rel or "\x00" in rel or "\n" in rel or len(rel) > 400:
        return None, "bad path"
    d = posixpath.dirname(base_real)
    path = posixpath.normpath(posixpath.join(d, rel))
    return (path, "") if path.startswith(d + "/") else (None, "refused: outside the attachment's folder")
