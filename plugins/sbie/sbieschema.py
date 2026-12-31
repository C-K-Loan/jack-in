"""The Sandboxie wrapper's wire contract: the 13 verbs, their validators and the refusal codes.

ONE module shared by both ends: `cct-boxproxy` (the cell host, W4) imports it to validate a
cell's request, and `plugins.sbie.sbiebox` (boxd's skeleton, W1) imports it to re-validate the same
line on the box. Pure: no I/O. Design: reviews/SANDBOX-GUI-DRIVER-DESIGN-2026-12-16.md section
12.2 (+ 12.8 for `user_busy`).
"""

from __future__ import annotations

import collections
import json
import math
import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = [
    "ACTIONS",
    "AGENT",
    "BOX",
    "COMBOS",
    "ERRORS",
    "VERBS",
    "check_request",
    "check_wire",
    "text_ok",
]

# Every refusal a caller can see in `error`. `user_busy` carries the signal name in `reason`
# (the proxy shows it as `user_busy:<reason>`). First block: the proxy's own; second: boxd's.
ERRORS = (
    "bad_request",  # not in the 13-verb schema
    "unsupported_version",  # boxd: the line's `v` is not exactly 1
    "not_allowed",  # any other path or method
    "box_not_windows",  # the GPU state says linux, or the host key is not the pinned one
    "user_held",  # the GPU state says HOLD
    "gpu_unknown",
    "hostkey_not_pinned",
    "key_unavailable",
    "session_box",
    "session_cap",
    "rate_limited",
    "busy",
    "unreachable",
    "timeout",
    "rpc_failed",
    "bad_reply",
    "no_look_target",  # click_xy without a fresh look() target at that point (design 12.6)
    "look_needs_ui",  # look() before a `ui` of that window
    "look_not_needed",  # the last `ui` of that window had more than 3 actionable controls
    "look_budget",  # the daily look() cap
    # boxd's own
    "user_busy",  # user at the PC/streaming: reason = the signal
    "box_refused",  # not a Cell_NN box (the human's own boxes are invisible)
    "box_protected",  # reset of a protected_boxes box (holds many programs): refused, nothing ran
    "play_locked",  # the user approved this box's Playnite entry: no verb may touch it
    "foreign_pid",  # the pid is not in the named box
    "no_such_box",  # the box is not in the pool
    "audit_failed",  # the audit log could not be written: a state-changing verb does not run
    "no_such_item",  # install: not a quarantine item name
    "quarantine_unset",  # boxd: config.json names no quarantine dir: nothing to list or install
    "stage_refused",  # staging refused the item (link, ADS, control char, too big): detail
    "no_installer",  # no .exe/.msi/archive in the item (searched 3 folders deep)
    "disk_low",  # staging (or unpacking) would leave under the free-space floor on D:
    "size_wrong_disk",  # install: item too big/small for this cell's disk (detail: cells to use)
    "archive_incomplete",  # a volume of a multi-part archive is missing from the item
    "archive_password",  # the archive is password-protected; boxd never prompts or guesses
    "archive_bad",  # 7-Zip could not read the archive (no longer returned: see listing_failed)
    "listing_failed",  # the boxed 7-Zip listing failed, was empty or unparsable: fails closed
    "archive_odd_name",  # an archive volume name that cannot be passed safely to the console
    "sevenzip_untrusted",  # the pinned 7-Zip console is not placed, not pinned, or its hash differs
    "extract_failed",  # 7-Zip failed (or timed out) extracting inside the box
    "extract_mismatch",  # the box's unpacked files differ from the Windows Sandbox copy
    "staged_changed",  # the staged copy changed after the check/OK: nothing runs (detail: files)
    "check_failed",  # Check-Untrusted said FAIL (or crashed)
    "needs_review_ok",  # Check-Untrusted said REVIEW and the user has not OKed exactly these files
    "box_has_netexc",  # install into a box that has an internet exception: nothing joins it there
    "netexc_changed",  # launch: the excepted exe is not the pinned file (sha256) any more
    "first_contact_dirty",  # the Windows Sandbox first contact was not clean (or unavailable)
    "firewall_failed",  # the per-exe firewall rule could not be added: nothing runs
    "stage_av_blocked",  # the antivirus blocked a read while staging; the half-staged dir is gone
    "stage_failed",  # staging failed on the WRITE side (full disk, path too long): detail
    "io_failed",  # a file the verb needed could not be read (removed under it): reason = error type
    "wsb_busy",  # an old Windows Sandbox instance is still up: close it, then retry
    "install_failed",  # the installer ran, its verdict is no success (verdict + detail)
    "start_failed",  # the installer did not start in Windows Sandbox (exit_code null): detail
    "not_implemented",  # a Windows-only verb whose slice (W2/W6/W7) has not landed
    "foreign_window",  # the hwnd/element is not in the session box (Explorer, another box...)
    "no_such_element",  # the element id is not in the last `ui` snapshot
    "input_abort",  # real user input arrived mid-action: the session boxes were terminated
    "not_foreground",  # `key` only goes to the box window that is foreground
    "worker_failed",  # the Low-IL UIA worker timed out, overflowed or answered nonsense
    "act_failed",  # the element refused the pattern (detail says why)
)

BOX = re.compile(r"^Cell_[0-9]{2}\Z")  # not \d and $: other digits and a last newline
NAME = re.compile(r"^[A-Za-z0-9._ -]{1,120}$")
# the optional wire-level `agent` (which agent is calling boxd): a cct agent name, nothing else
AGENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")
ELEMENT = re.compile(r"^[A-Za-z0-9:_.-]{1,64}$")
REASON = re.compile(r"^[a-z0-9_-]{1,40}$")
RELPATH_BAD = re.compile(r'[\x00-\x1f:*?"<>|]')
# a prefix NEEDS its separator (sk-, ghp_, xoxb-): "outstanding" and "skateboarding" are words
KEY_SHAPE = re.compile(r"\b(?:(?:ou|sk|ghp|gho|ghs|xox[bp])[-_][-_A-Za-z0-9]{8,}|AKIA[A-Z0-9]{16})")
LONG_RUN = re.compile(r"[A-Za-z0-9+/=]{24,}")
COMBOS = frozenset(
    [
        "enter",
        "esc",
        "tab",
        "shift+tab",
        "space",
        "backspace",
        "up",
        "down",
        "left",
        "right",
        "alt+f4",
        "alt+tab",
        "ctrl+a",
        "pageup",
        "pagedown",
        "home",
        "end",
        "delete",
        *(f"f{i}" for i in range(1, 13)),
    ]
)
ACTIONS = ("invoke", "toggle", "select", "expand", "collapse", "set_text")


def _int(lo: int, hi: int) -> Callable[[Any], bool]:
    return lambda v: isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi


def _str(rx: re.Pattern[str]) -> Callable[[Any], bool]:
    return lambda v: isinstance(v, str) and rx.fullmatch(v) is not None


def _relpath(v: Any) -> bool:
    """A relative `.exe` path: no drive, no root, no `..`/`.` or empty part, no wildcards."""
    if not isinstance(v, str) or not 1 <= len(v) <= 260 or RELPATH_BAD.search(v):
        return False
    parts = re.split(r"[\\/]", v)
    return all(p not in ("", ".", "..") for p in parts) and v.lower().endswith(".exe")


def _entropy(text: str) -> float:
    n = len(text)
    return -sum(c / n * math.log2(c / n) for c in collections.Counter(text).values())


def text_ok(v: Any) -> bool:
    """Typed text (the design's section 8 filters): short, printable, nothing key-shaped."""
    if not isinstance(v, str) or not 1 <= len(v) <= 256:
        return False
    if any(not (32 <= ord(ch) < 127 or ch == "\n") for ch in v):
        return False
    if KEY_SHAPE.search(v) or LONG_RUN.search(v):
        return False
    return not (len(v) >= 24 and _entropy(v) > 4.5)


_BOX = _str(BOX)
_HWND = _int(1, 0xFFFFFFFF)
# verb -> {field: (valid?, required?)}; a field not listed is refused, never ignored
VERBS: dict[str, dict[str, tuple[Callable[[Any], bool], bool]]] = {
    "status": {},
    "items": {},
    "install": {
        "item": (_str(NAME), True),
        "box": (_BOX, True),
        "mode": (lambda v: v in ("auto", "manual"), False),
    },
    "launch": {"box": (_BOX, True), "relpath": (_relpath, True)},
    "procs": {"box": (_BOX, True)},
    "kill": {"box": (_BOX, True), "pid": (_int(1, 4194304), False)},
    "ui": {"box": (_BOX, True), "hwnd": (_HWND, False)},
    "act": {
        "box": (_BOX, True),
        "element": (_str(ELEMENT), True),
        "action": (lambda v: v in ACTIONS, True),
        "value": (text_ok, False),
    },
    "key": {"box": (_BOX, True), "hwnd": (_HWND, True), "combo": (lambda v: v in COMBOS, True)},
    "click_xy": {
        "box": (_BOX, True),
        "hwnd": (_HWND, True),
        "x": (_int(0, 8191), True),
        "y": (_int(0, 8191), True),
    },
    "shot": {"box": (_BOX, True), "hwnd": (_HWND, True)},
    "playnite_add": {
        "box": (_BOX, True),
        "relpath": (_relpath, True),
        "name": (_str(re.compile(r"^[A-Za-z0-9._ -]{1,80}$")), True),
    },
    "reset": {"box": (_BOX, True)},
}


def check_request(raw: bytes | str) -> tuple[dict[str, Any], str]:  # noqa: PLR0911
    """`(request, '')` for a request in the schema, else `({}, why)`. Pure.

    Besides `verb` and the verb's own fields, one wire-level optional key is accepted on every
    verb: `agent` (an agent name, see `AGENT`), which the caller may use to name itself (boxd
    reports it in its ActivityWatch presence heartbeats). It is never a verb field.
    """
    try:
        req = json.loads(raw)
    except ValueError:
        return {}, "the body is not JSON"
    if not isinstance(req, dict):
        return {}, "the body is not a JSON object"
    verb = req.get("verb")
    if not isinstance(verb, str) or verb not in VERBS:
        return {}, "unknown verb; the verbs are " + ", ".join(VERBS)
    spec = VERBS[verb]
    for key in req:
        if key not in ("verb", "agent") and key not in spec:
            return {}, f"{verb}: field {str(key)[:40]!r} is not in the schema"
    if "agent" in req and not _str(AGENT)(req["agent"]):
        return {}, "agent: not an agent name (letters, digits, . _ -, up to 40 chars)"
    for key, (valid, required) in spec.items():
        if key not in req:
            if required:
                return {}, f"{verb}: {key} is required"
        elif not valid(req[key]):
            return {}, f"{verb}: {key} is not valid"
    if verb == "act" and (req["action"] == "set_text") != ("value" in req):
        return {}, "act: value goes with set_text, and only with set_text"
    return req, ""


def check_wire(raw: bytes | str) -> tuple[dict[str, Any], str]:
    """Boxd's parser: `check_request` after dropping the proxy's `v` (must be exactly 1).

    `why` starts with `unsupported_version` when `v` is anything else; a line without `v` is
    checked as before. `v` is dropped BEFORE the schema check, which still refuses unknown keys.
    """
    try:
        req = json.loads(raw)
    except ValueError:
        return check_request(raw)
    if not isinstance(req, dict) or "v" not in req:
        return check_request(raw)
    ver = req.pop("v")
    if isinstance(ver, bool) or not isinstance(ver, int) or ver != 1:
        return {}, "unsupported_version: v must be 1"
    return check_request(json.dumps(req))  # `agent`, when present, survives to boxd
