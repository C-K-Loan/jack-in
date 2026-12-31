"""/api/v1 messages (paged) and media (A3). The transcript parsing, caching, remote reads and voice annotation all stay in the dash's chat_payload();
this file only maps its items to the contract's Message and serves the images / voice files they reference by opaque ids.
`A` is the dash module, passed in by the dispatcher. No client path is ever opened: an id names a file the dash itself wrote (upload dir) or a kept voice note."""

import hashlib
import json
import os
import re
import struct
import time

from srv.cctnames import HUMAN_ROLE

SHOT_RE = re.compile(r"\[screenshot:\s*([^\]\n]+?)\s*\]")
UP_NAME_RE = re.compile(r"\d{8}-\d{6}-[0-9a-f]{8}\.(png|jpg|gif|webp)")
UP_ID_RE = re.compile(r"up-(\d{8}-\d{6}-[0-9a-f]{8}\.(?:png|jpg|gif|webp))")
VN_ID_RE = re.compile(r"vn-([A-Za-z0-9_-]{1,64})-(\d{1,3})")
TOOL_RE = re.compile(r"^⚙\s+(\S+)")
MIMES = {"png": "image/png", "jpg": "image/jpeg", "gif": "image/gif", "webp": "image/webp"}
LIVE_TAIL_MAX = 1500
_DIMS = {}  # (path, mtime_ns) -> (mime, size, w, h): headers are read once per file


def sniff(head):
    """(ext, w, h) from the first bytes of an image: PNG IHDR, GIF header, JPEG SOF, WebP VP8/VP8L/VP8X. No PIL. (None, 0, 0) when unknown."""
    try:
        if head[:8] == b"\x89PNG\r\n\x1a\n":
            w, h = struct.unpack(">II", head[16:24])
            return "png", w, h
        if head[:6] in (b"GIF87a", b"GIF89a"):
            w, h = struct.unpack("<HH", head[6:10])
            return "gif", w, h
        if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
            k = head[12:16]
            if k == b"VP8 ":
                w, h = struct.unpack("<HH", head[26:30])
                return "webp", w & 0x3FFF, h & 0x3FFF
            if k == b"VP8L":
                b = struct.unpack("<I", head[21:25])[0]
                return "webp", (b & 0x3FFF) + 1, ((b >> 14) & 0x3FFF) + 1
            if k == b"VP8X":
                return "webp", int.from_bytes(head[24:27], "little") + 1, int.from_bytes(head[27:30], "little") + 1
            return "webp", 0, 0
        if head[:3] == b"\xff\xd8\xff":
            i = 2
            while i + 9 < len(head):
                if head[i] != 0xFF:
                    i += 1
                    continue
                m = head[i + 1]
                if m in (0xD8, 0x01) or 0xD0 <= m <= 0xD7:
                    i += 2
                    continue
                n = struct.unpack(">H", head[i + 2 : i + 4])[0]
                if m in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    h, w = struct.unpack(">HH", head[i + 5 : i + 9])
                    return "jpg", w, h
                i += 2 + n
            return "jpg", 0, 0
    except (struct.error, IndexError):
        pass
    return None, 0, 0


def _upload_file(A, basename):
    """The real path of an upload-dir image by its generated basename, else None. Only names the dash itself generates; realpath must stay inside the dir."""
    if not UP_NAME_RE.fullmatch(basename or ""):
        return None
    root = os.path.realpath(A.UPLOAD_DIR)
    p = os.path.realpath(os.path.join(root, basename))
    return p if os.path.dirname(p) == root and os.path.isfile(p) else None


def media_for_path(A, path):
    """A Media dict for a `[screenshot: path]` path, or None when that file is not in the upload dir on this machine (remote chats: skipped, never an error)."""
    p = _upload_file(A, os.path.basename(path.strip()))
    if not p or os.path.realpath(path.strip()) != p:
        return None
    try:
        st = os.stat(p)
        key = (p, st.st_mtime_ns)
        if key not in _DIMS:
            with open(p, "rb") as f:
                ext, w, h = sniff(f.read(262144))
            _DIMS[key] = (ext, st.st_size, w, h)
            if len(_DIMS) > 2000:
                _DIMS.pop(next(iter(_DIMS)))
        ext, size, w, h = _DIMS[key]
    except OSError:
        return None
    if not ext:
        return None
    mid = "up-" + os.path.basename(p)
    return {"id": mid, "kind": "image", "mime": MIMES[ext], "size": size, "w": w, "h": h, "url": f"/api/v1/media/{mid}"}


def map_item(A, it, pending=False):
    role, text = it.get("role"), str(it.get("text") or "")
    m = {"id": str(it.get("id")), "ts": float(A._iso(it.get("ts")) or 0)}
    sender = ""
    if role == "user":
        r, sender = HUMAN_ROLE, HUMAN_ROLE
    elif role == "peer":
        who = str(it.get("who") or "")
        r, sender = (HUMAN_ROLE, who or HUMAN_ROLE) if it.get("human_cli") else ("peer", who)
    elif role == "assistant":
        r = "agent"
    elif role == "tool":
        r = "tool"
        t = TOOL_RE.match(text)
        m["tool"] = t.group(1) if t else ""
        text = " ".join(text.split())
    else:
        r = "note"
        text = " ".join(text.split())
    m["role"], m["text"] = r, text
    if sender:
        m["sender"] = sender
    imgs = [x for x in (media_for_path(A, p) for p in SHOT_RE.findall(text)) if x] if r in (HUMAN_ROLE, "peer", "agent") else []
    if imgs:
        m["images"] = imgs
    v = it.get("voice")
    if isinstance(v, dict) and v.get("clip"):
        n = max(1, int(v.get("n") or 1))
        urls = [f"/api/v1/media/vn-{v['clip']}-{i}" for i in range(n)]
        m["voice"] = {"clip": v["clip"], "duration_s": float(v.get("dur") or 0), "url": urls[0], "parts": urls}
    if pending:
        m["pending"] = True
    h = hashlib.sha1((text + "|" + ",".join(x["id"] for x in imgs) + "|" + str((m.get("voice") or {}).get("clip", ""))).encode()).hexdigest()
    m["rev"] = int(h[:7], 16)
    return m


def live_of(res):
    ln = res.get("live_now") if isinstance(res, dict) else None
    st = (res.get("state") or {}).get("state") if isinstance(res.get("state"), dict) else None
    if not ln and st != "working":
        return None
    ln = ln or {}
    tail = "\n".join(ln.get("tail") or [])[-LIVE_TAIL_MAX:]
    return {"working": bool(ln.get("spinner")) or st == "working", "spinner": ln.get("spinner") or "", "tail": tail}


def pending_idx(items, queued):
    """Indexes of the human rows still queued inside the agent. The agent's queue count (a cached `cct ls`) and the transcript are not in sync, so only human rows AFTER the
    newest agent or tool row can be pending (anything the agent already acted on never is), at most `queued` of them."""
    if not queued:
        return set()
    last_agent = max((i for i, it in enumerate(items) if it.get("role") in ("assistant", "tool")), default=-1)
    humans = [i for i, it in enumerate(items) if i > last_agent and (it.get("role") == "user" or (it.get("role") == "peer" and it.get("human_cli")))]
    return set(humans[-queued:])


def _all(A, name, limit):
    code, res = A.chat_payload(name, limit=limit)
    if code != 200:
        return code, res, []
    items = A.VNOTES.annotate(name, res.get("items") or [])
    pend = pending_idx(items, int(res.get("queued") or 0))
    return 200, res, [map_item(A, it, i in pend) for i, it in enumerate(items)]


def page(A, name, after=None, before=None, limit=60):
    """(http code, body). See the contract: no cursor = newest page; `after` = newer; `before` = older; an unknown cursor = newest page with reset."""
    limit = max(1, min(int(limit), 400))
    code, res, ms = _all(A, name, max(A.CHAT_N_DEFAULT, limit))
    if code != 200:
        return code, res
    ids = [m["id"] for m in ms]
    more = bool(res.get("more"))
    reset = False
    if before and before not in ids and more:  # the cursor may sit older than the parsed window: one bigger read
        code, res, ms = _all(A, name, A.CHAT_N_MAX)
        ids, more = [m["id"] for m in ms], bool(res.get("more"))
    if after and not before:
        if after in ids:
            return 200, {"name": name, "messages": ms[ids.index(after) + 1 :][:limit], "has_more_before": True, "reset": False, **_live(res)}
        reset = True
    elif before:
        if before in ids:
            i = ids.index(before)
            if i - limit < 0 and more and len(ms) < A.CHAT_N_MAX:
                code, res, ms = _all(A, name, A.CHAT_N_MAX)
                ids, more = [m["id"] for m in ms], bool(res.get("more"))
                i = ids.index(before) if before in ids else i
            lo = max(0, i - limit)
            return 200, {"name": name, "messages": ms[lo:i], "has_more_before": lo > 0 or more, "reset": False}
        reset = True
    return 200, {"name": name, "messages": ms[-limit:], "has_more_before": len(ms) > limit or more, "reset": reset, **_live(res)}


def _live(res):
    lv = live_of(res)
    return {"live": lv} if lv else {}


# ---- media -----------------------------------------------------------------------------------------------------------------
def _media_bytes(A, mid):
    """(bytes, mime) for an opaque media id, or None. Ids: up-<generated upload name> and vn-<kept voice clip>-<part>."""
    m = UP_ID_RE.fullmatch(mid or "")
    if m:
        p = _upload_file(A, m.group(1))
        if not p:
            return None
        try:
            with open(p, "rb") as f:
                return f.read(), MIMES[m.group(1).rsplit(".", 1)[1]]
        except OSError:
            return None
    if (mid or "").startswith("rv-"):  # a review artifact of an inbox item (A8): resolved from the stored item through the web's review_file checks
        import apiv1_inbox

        return apiv1_inbox.review_media(A, mid)
    m = VN_ID_RE.fullmatch(mid or "")
    if m:
        try:
            return A.VNOTES.read(m.group(1), int(m.group(2)))
        except (ValueError, OSError):
            return None
    return None


def serve_media(h, A, mid, err):
    got = _media_bytes(A, mid)
    if not got:
        return err(h, 404, "not_found", "no such media")
    body, mime = got
    total, status, hdr = len(body), 200, {}
    rng = h.headers.get("Range", "")
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip()) if rng else None
    if m and (m.group(1) or m.group(2)):
        if m.group(1):
            a = int(m.group(1))
            b = min(int(m.group(2)), total - 1) if m.group(2) else total - 1
        else:  # suffix: the last N bytes
            a, b = max(0, total - int(m.group(2))), total - 1
        if a >= total or a > b:
            h.send_response(416)
            h.send_header("Content-Range", f"bytes */{total}")
            h.send_header("Content-Length", "0")
            h.end_headers()
            return
        body, status, hdr = body[a : b + 1], 206, {"Content-Range": f"bytes {a}-{b}/{total}"}
    h.send_response(status)
    h.send_header("Content-Type", mime)
    h.send_header("Content-Length", str(len(body)))
    h.send_header("Accept-Ranges", "bytes")
    h.send_header("Cache-Control", "private, max-age=31536000, immutable")
    for k, v in hdr.items():
        h.send_header(k, v)
    h.end_headers()
    h.wfile.write(body)
