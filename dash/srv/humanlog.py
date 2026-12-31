"""srv.humanlog: the remote review-file fetch, dash refactor slice S3.

Moved verbatim out of app.py, which re-exports every name. `_ssh_out` stays owned by app.py: app
injects the very object here (see the `srv.humanlog` block in app.py), so an `app.X = ...` patch reaches this module through the facade.
"""

import shlex

from review import remote_check, remote_rel
from srv.remote import _remote_hosts

# Owned by app.py and injected by it (identity, so the facade forwards patches); None until app.py has run that far.
_ssh_out = None


_RHOME: dict = {}  # host -> its $HOME (an absolute path, asked once over ssh)
_RREV: dict = {}  # (host, real path) -> (size, mtime, bytes): the last fetch of a remote review file, valid while size+mtime are unchanged
RREV_MAX_BYTES = 24 << 20


def _remote_home(host):
    h = _RHOME.get(host)
    if h is None:
        out = _ssh_out(host, 'printf %s "$HOME"', timeout=15).decode(errors="replace").strip()
        if out.startswith("/") and "\n" not in out:
            h = _RHOME[host] = out
    return h or ""


def review_remote_get(rec, k, rel=""):
    """(body, kind, ctype, error) for a review attachment that lives on rec['host']: read-only over the shared ssh master, the local rules applied to the REMOTE path (review.remote_check), realpath
    taken THERE so a symlink cannot leave a root, md/txt truncated at their cap, an image over its cap refused, cached by (size, mtime) so a re-open of an unchanged file costs one stat."""
    host, files = rec.get("host") or "", rec.get("files") or []
    if not isinstance(k, int) or not 0 <= k < len(files):
        return None, "", "", "no such attachment"
    if host not in _remote_hosts():
        return None, "", "", f"the file is on {host}, which this dash does not reach"
    home = _remote_home(host)
    if not home:
        return None, "", "", f"cannot reach {host} over ssh"
    cwd = rec.get("cwd") or ""

    def real_of(path):   # -> (real path, size, mtime) or None
        out = _ssh_out(host, f"p=$(realpath -e -- {shlex.quote(path)} 2>/dev/null) || exit 3; printf '%s\\n' \"$p\"; stat -c '%s %Y' -- \"$p\"", timeout=20).decode(errors="replace").split("\n")
        try:
            return out[0], int(out[1].split()[0]), int(out[1].split()[1])
        except (IndexError, ValueError):
            return None

    kind, ctype, cap, err = remote_check(files[k], home, cwd)   # lexical pre-check: type and root
    if err:
        return None, "", "", err
    got = real_of(files[k])
    if not got:
        return None, "", "", "file not found on " + host
    real, size, mtime = got
    if rel:
        kind0, _c, _p, err = remote_check(real, home, cwd)
        if err or kind0 not in ("md", "txt"):
            return None, "", "", err or "relative files resolve only from an md/txt attachment"
        path, err = remote_rel(real, rel)
        if err:
            return None, "", "", err
        kind, ctype, cap, err = remote_check(path, home, cwd)
        if err:
            return None, "", "", err
        got = real_of(path)
        if not got:
            return None, "", "", "file not found on " + host
        real, size, mtime = got
    kind, ctype, cap, err = remote_check(real, home, cwd)   # the REAL path is judged again: a symlink out of a root ends here
    if err:
        return None, "", "", err
    if kind == "image" and size > cap:
        return None, "", "", f"too large to preview ({size >> 20} MB, cap {cap >> 20} MB)"
    key = (host, real)
    hit = _RREV.get(key)
    if hit and hit[0] == size and hit[1] == mtime:
        return hit[2], kind, ctype, ""
    body = _ssh_out(host, f"head -c {min(size, cap)} -- {shlex.quote(real)}", timeout=40)
    if size and not body:
        return None, "", "", "could not read the file on " + host
    _RREV[key] = (size, mtime, body)
    while sum(len(v[2]) for v in _RREV.values()) > RREV_MAX_BYTES and len(_RREV) > 1:
        _RREV.pop(next(iter(_RREV)))
    return body, kind, ctype, ""
