"""POST /api/v1/media (A6): image upload for the apps' composers. Multipart `file` (+ optional `chat`), stdlib only. Storage is the dash's own: `store_upload` (same dir, same generated
name, same two-week clean-up) and `push_upload` for a `host:name` chat (same scp copy as the web path). The Media id is `up-<name>`, served by A3's GET /api/v1/media/{id}. `A` is the dash module."""

import re
import sys
import threading
import urllib.parse

import apiv1_msgs

MAX_BYTES = 20 * 1024 * 1024
HEAD_SLACK = 65536  # multipart framing and the small `chat` field
HEIC_BRANDS = (b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1")
_L = threading.Lock()
_REMOTE = {}  # (media id, host) -> the path of the copy on that host (so a later send names the file where the agent can read it)


def _err(*a):
    return sys.modules["apiv1"]._err(*a)


def _ok(*a):
    return sys.modules["apiv1"]._ok(*a)


def parse_multipart(body, ctype):
    """{field name: (bytes, filename-or-None)} from a multipart/form-data body, or None when it is not one."""
    m = re.search(r'boundary="?([^";]+)"?', ctype or "")
    if not m or not (ctype or "").lower().startswith("multipart/form-data"):
        return None
    delim = b"--" + m.group(1).encode()
    out = {}
    for part in body.split(delim)[1:]:
        if part.startswith(b"--"):
            break
        head, sep, data = part.partition(b"\r\n\r\n")
        if not sep:
            continue
        nm = re.search(rb'name="([^"]*)"', head)
        if nm:
            fn = re.search(rb'filename="([^"]*)"', head)
            out[nm.group(1).decode("latin-1")] = (data[:-2] if data.endswith(b"\r\n") else data, fn.group(1).decode("latin-1") if fn else None)
    return out


def remote_path(A, mid, host, local):
    """The path to put in a message for a chat on `host`: the copy made at upload time, else copy it now. (None, why) when the copy fails."""
    with _L:
        got = _REMOTE.get((mid, host))
    if got:
        return got, ""
    ok, where = A.push_upload(host, local)
    if ok:
        with _L:
            _REMOTE[(mid, host)] = where
            if len(_REMOTE) > 500:
                _REMOTE.pop(next(iter(_REMOTE)))
        return where, ""
    return None, where


def upload(h, A, dev):
    try:
        n = int(h.headers.get("Content-Length", "0"))
    except ValueError:
        n = 0
    if n <= 0:
        return _err(h, 400, "bad_request", "send a multipart/form-data body with a `file` field")
    if n > MAX_BYTES + HEAD_SLACK:  # decided from the header, before a byte of the body is read
        h.close_connection = True
        return _err(h, 413, "too_large", f"the image is larger than {MAX_BYTES // 1048576} MB")
    body = h.rfile.read(n)
    form = parse_multipart(body, h.headers.get("Content-Type", ""))
    f = (form or {}).get("file")
    if not f or not f[0]:
        return _err(h, 400, "bad_request", "multipart field `file` is required")
    raw = f[0]
    if len(raw) > MAX_BYTES:
        return _err(h, 413, "too_large", f"the image is larger than {MAX_BYTES // 1048576} MB")
    if raw[4:8] == b"ftyp" and raw[8:12] in HEIC_BRANDS:
        return _err(h, 415, "unsupported_media_type", "HEIC is not accepted: convert the photo to JPEG in the app before uploading")
    ext = A._sniff_image(raw)
    if not ext:
        return _err(h, 415, "unsupported_media_type", "not a PNG, JPEG, GIF or WebP image")
    chat = (form.get("chat") or (b"", None))[0].decode("utf-8", "replace").strip()
    rm = None
    if chat:
        if not A.FAV_NAME_RE.fullmatch(chat):
            return _err(h, 400, "bad_request", "bad chat name")
        rm = A.REMOTE_NAME_RE.fullmatch(chat)
        if rm and rm.group(1) not in A._remote_hosts():
            return _err(h, 404, "not_found", f"unknown host {rm.group(1)!r}")
        if not rm and chat not in A.known_rows():
            return _err(h, 404, "not_found", "no such chat")
    path = A.store_upload(raw, ext)
    media = apiv1_msgs.media_for_path(A, path)
    if not media:
        return _err(h, 500, "store_failed", "the image could not be stored")
    if rm:
        where, why = remote_path(A, media["id"], rm.group(1), path)
        if where is None:
            return _err(h, 502, "copy_failed", why or "could not copy the image to that host")
    return _ok(h, media)


def dispatch(h, A, dev, method, path):
    if path == "/api/v1/media" and method == "POST":
        upload(h, A, dev)
        return True
    return False
