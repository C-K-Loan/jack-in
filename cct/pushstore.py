"""Phone push (Web Push): the devices and the outbox, shared by the dash and `cct push`.

One append-only JSON-lines file, `<cct_dir>/webpush/push.jsonl` (0600): devices added, removed,
expired or rotated, the messages queued for them and the outcome of every send. Nothing is ever
deleted; a removed device is a row, not a gap. The sending and the encryption are in
`dash/webpush.py`, the only file that needs `cryptography`. Stdlib only.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.parse
from typing import TYPE_CHECKING, Any

from . import config, jsonlappend, privdirs
from .jsonio import locked

if TYPE_CHECKING:
    from .config import Config

MAX_DEVICES = 5
NOTICES_A_DAY = 10  # adds plus removals
TESTS_AN_HOUR = 6
PRIVATE_EVERY_S = 4 * 3600
BACKOFF_S = (60, 300, 900)  # waits between the four tries of one message to one device
DAY_S = 86400
URL_MAX = 1024
# Apple's push hosts only (USER's yes covers Apple). Fixed in code: no setting widens it.
HOST_RE = re.compile(r"[a-z0-9-]+(\.[a-z0-9-]+)*\.push\.apple\.com")
NAME_RE = re.compile(r"[A-Za-z0-9._-]+")
ID_RE = re.compile(r"d-[0-9a-f]{10}")
ADDED = "a device was added"
REMOVED = "a device was removed"
TEST_LINE = "test: phone push works"
PRIVATE_LINE = "a private item waits for you, look in the dash"
NAMELESS_LINE = "an agent needs you"


class RefusedError(Exception):
    """A push change that is not allowed; the text is one plain line."""


def folder(cfg: Config) -> str:
    """The push folder under the cct dir."""
    return os.path.join(cfg.cct_dir, "webpush")


def log_path(cfg: Config) -> str:
    """The append-only devices and outbox file."""
    return os.path.join(folder(cfg), "push.jsonl")


def key_path(cfg: Config) -> str:
    """The VAPID private key."""
    return os.path.join(folder(cfg), "vapid.pem")


def enabled(cfg: Config) -> bool:
    """`CCT_PUSH=1` in the profile file (~/.cct/config). The CCT_PUSH variable is NOT read."""
    return config.profile_setting(cfg, "CCT_PUSH") == "1"


def endpoint_parts(url: object) -> tuple[str, str] | None:
    """(host, request target) when `url` is an https URL on an Apple push host, else None."""
    if not isinstance(url, str) or len(url) > URL_MAX:
        return None
    if any(not "!" <= c <= "~" or c == "\\" for c in url) or not url.startswith("https://"):
        return None
    try:
        u = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    host = u.netloc.removesuffix(":443")
    if not HOST_RE.fullmatch(host):
        return None
    return host, (u.path or "/") + (f"?{u.query}" if u.query else "")


def device_id(endpoint: str) -> str:
    """The same endpoint is always the same device."""
    return "d-" + hashlib.sha256(endpoint.encode()).hexdigest()[:10]


def rows(cfg: Config) -> list[dict[str, Any]]:
    """Every readable row, oldest first; a damaged line is skipped."""
    try:
        fd = jsonlappend.open_read(log_path(cfg))
    except FileNotFoundError:
        return []
    out = []
    with open(fd, "rb") as fh:
        for raw in fh:
            try:
                row = json.loads(raw)
            except (ValueError, RecursionError):
                continue
            if isinstance(row, dict) and isinstance(row.get("ts"), int):
                out.append(row)
    return out


def devices(cfg: Config, log: list[dict[str, Any]] | None = None) -> dict[str, dict[str, Any]]:
    """Map id -> device, with `state`: active, removed, expired or rotated."""
    out: dict[str, dict[str, Any]] = {}
    for r in rows(cfg) if log is None else log:
        ev, did = r.get("ev"), str(r.get("id"))
        if ev == "add":
            old = out.get(did, {})
            created = old["created"] if old.get("state") == "active" else r["ts"]
            out[did] = {**r, "created": created, "state": "active"}
        elif ev in ("removed", "expired", "rotated") and did in out:
            out[did]["state"] = ev
    return out


def _active(devs: dict[str, dict[str, Any]]) -> list[str]:
    return [i for i, d in devs.items() if d["state"] == "active"]


def _count(log: list[dict[str, Any]], evs: tuple[str, ...], since: float) -> int:
    return sum(1 for r in log if r.get("ev") in evs and r["ts"] > since)


def _put(cfg: Config, row: dict[str, Any]) -> None:
    jsonlappend.append(log_path(cfg), row)


def _queue(cfg: Config, line: str, to: list[str], key: str = "", farewell: str = "") -> None:
    """One message for the devices `to`; `farewell` is a device that gets it although removed."""
    if to or farewell:
        mid = os.urandom(8).hex()
        _put(cfg, {"ev": "queue", "mid": mid, "line": line, "to": to, "key": key, "bye": farewell})


def _ready(cfg: Config) -> str:
    privdirs.makedirs(folder(cfg), 0o700)
    return log_path(cfg) + ".ops"


def _notice_room(log: list[dict[str, Any]]) -> None:
    if _count(log, ("add-new", "removed"), time.time() - DAY_S) >= NOTICES_A_DAY:
        raise RefusedError(f"refused: {NOTICES_A_DAY} devices were added or removed in 24 hours")


def add(cfg: Config, dev: dict[str, str]) -> str:
    """Store a subscription that was already checked; return its id.

    `dev` holds endpoint, p256dh, auth, device, ip and by. A known active endpoint is updated;
    a new one is announced to the other devices.
    """
    did = device_id(dev["endpoint"])
    with locked(_ready(cfg)):
        log = rows(cfg)
        devs = devices(cfg, log)
        new = devs.get(did, {}).get("state") != "active"
        if new:
            if len(_active(devs)) >= MAX_DEVICES:
                raise RefusedError(
                    f"refused: {MAX_DEVICES} devices are registered; remove one first"
                )
            _notice_room(log)
        _put(cfg, {**dev, "ev": "add", "id": did})
        if new:
            _put(cfg, {"ev": "add-new", "id": did})
            _queue(cfg, ADDED, _active(devs))
    return did


def remove(cfg: Config, did: str, via: str) -> None:
    """Stop pushing to a device; the others AND the removed one are told."""
    with locked(_ready(cfg)):
        log = rows(cfg)
        devs = devices(cfg, log)
        if devs.get(did, {}).get("state") != "active":
            raise RefusedError("no such active device")
        _notice_room(log)
        _put(cfg, {"ev": "removed", "id": did, "via": via})
        _queue(cfg, REMOVED, [i for i in _active(devs) if i != did], farewell=did)


def rotate(cfg: Config) -> bool:
    """Move the key aside (kept) and mark every device `rotated`; the dash makes a new key."""
    with locked(_ready(cfg)):
        try:
            os.rename(key_path(cfg), f"{key_path(cfg)}.{time.time_ns()}")
        except FileNotFoundError:
            return False
        for did in _active(devices(cfg)):
            _put(cfg, {"ev": "rotated", "id": did})
    return True


def queue_test(cfg: Config) -> None:
    """One test line to every active device, at most TESTS_AN_HOUR an hour."""
    with locked(_ready(cfg)):
        log = rows(cfg)
        to = _active(devices(cfg, log))
        if not to:
            raise RefusedError("no device is registered")
        if _count(log, ("test",), time.time() - 3600) >= TESTS_AN_HOUR:
            raise RefusedError(f"refused: {TESTS_AN_HOUR} test messages in the last hour")
        _put(cfg, {"ev": "test"})
        _queue(cfg, TEST_LINE, to)


def item_line(name: str | None) -> str:
    """The lock-screen line. `name` is the PROVEN sender of the item, or None."""
    if name and NAME_RE.fullmatch(name):
        return f"agent {name[:32]} needs you"
    return NAMELESS_LINE


def queue_item(cfg: Config, key: str, name: str | None, *, private: bool = False) -> bool:
    """THE HOOK for the items slice (ask levels): one push for the item `key`, False if not queued.

    Nothing calls it yet. The caller decides the level, proves `name` and decides `private`
    (the privacy test of `cli._shown_item`; any error there means private). A private item gets
    the fixed line, at most once in four hours. Quiet hours and hourly caps come with that slice.
    """
    with locked(_ready(cfg)):
        log = rows(cfg)
        to = _active(devices(cfg, log))
        queued = [r for r in log if r.get("ev") == "queue"]
        if private:
            line, key = PRIVATE_LINE, "private"
            since = time.time() - PRIVATE_EVERY_S
            seen = any(r["key"] == key and r["ts"] > since for r in queued)
        else:
            line, key = item_line(name), f"item:{key}"
            seen = any(r["key"] == key for r in queued)
        if seen or not to:
            return False
        _queue(cfg, line, to, key)
    return True


def due(cfg: Config, now: float) -> list[tuple[str, str, dict[str, Any], int]]:
    """(message id, line, device, try number) for every send that may run now."""
    log = rows(cfg)
    devs = devices(cfg, log)
    tried: dict[tuple[str, str], tuple[int, str, float, int]] = {}
    for r in log:
        if r.get("ev") in ("start", "try"):
            n = tried.get((r["mid"], r["id"]), (0, "", 0.0, 0))[0]
            # a start with no outcome after it (a full disk, a crash) backs off like `retry`
            n += r["ev"] == "start"
            tried[r["mid"], r["id"]] = (n, r.get("outcome", "retry"), r["ts"], r.get("wait", 0))
    out = []
    for r in log:
        if r.get("ev") != "queue":
            continue
        for did in [*r["to"], r["bye"]] if r["bye"] else r["to"]:
            d = devs.get(did)
            farewell = d is not None and did == r["bye"] and d["state"] == "removed"
            if d is None or (d["state"] != "active" and not farewell):
                continue
            n, outcome, at, wait = tried.get((r["mid"], did), (0, "retry", 0.0, 0))
            if outcome != "retry" or n > len(BACKOFF_S):
                continue
            if n and now < at + max(BACKOFF_S[n - 1], wait):
                continue
            out.append((r["mid"], r["line"], d, n + 1))
    return out


def start(cfg: Config, mid: str, did: str) -> None:
    """Written BEFORE a send, and counts as the try: no row, no send."""
    _put(cfg, {"ev": "start", "mid": mid, "id": did})


def record(cfg: Config, mid: str, did: str, outcome: str, wait: int = 0) -> None:
    """The outcome of one try: sent, retry, refused or expired (which also retires the device)."""
    _put(cfg, {"ev": "try", "mid": mid, "id": did, "outcome": outcome, "wait": wait})
    if outcome == "expired":
        _put(cfg, {"ev": "expired", "id": did})
