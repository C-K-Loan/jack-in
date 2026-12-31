"""What the call's agent does, one line per tool call, for the call bar and the call agent's chat.

Fed with the rows of the call log as the tool socket writes them (toolsock.py). Of a row only the
tool's name, its short argument and whether it failed are kept: never an output or an answer.
What did not run shows no argument: a command refused for naming a credential may hold one.
The bar's lines (Feed) are in memory only. The chat's lines (History) are stored for good: append
only, nothing is ever pruned.

Standard library only, and nothing from cct: dash.py loads this file by its path.
"""

from __future__ import annotations

import collections
import json
import os
import re
import sys
import threading
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

KEEP = 500  # lines of one call
ARG_MAX = 120  # characters of the argument shown
KEY_MAX = 500  # toolsock cuts a refused command to this: its row still finds its line

ROLES = ("call", "heard", "said")  # never "user": the page would show it as the human's message
MASK = "[masked]"
# token-shaped words. Over-masking (a git sha, a long id) costs a few characters of a line;
# a key stored for good cannot be taken back
_KEYED = re.compile(
    r"""((?:token|secret|passw(?:or)?d|api[_-]?key|authorization|bearer|cookie)[\w-]*["']?"""
    r"""(?:\s*[=:]\s*|\s+)(?:(?:bearer|basic|token)\s+)?["']?)[^\s"'&;|]{6,}""",
    re.IGNORECASE,
)
_QUOTED = re.compile(
    r"""((?:token|secret|passw(?:or)?d|passphrase|api[_-]?key)(?:\s*[=:]\s*|\s+))"""
    r"""("[^"]+"|'[^']+')""",
    re.IGNORECASE,
)
_SPOKEN = re.compile(  # a password said aloud, as text; only with a digit, or prose would go
    r"((?:passw(?:or)?d|passphrase|token|secret|api[ _-]?key)\s+is\s+)(?=[^\s,]*\d)[^\s,]{6,}",
    re.IGNORECASE,
)
_USER_PASS = re.compile(r"((?<!\S)(?:-u|--user)[ =]?[\"']?[^\s:\"']+:)[^\s\"']+")
_SSHPASS = re.compile(r"(\bsshpass\s+-p\s*)(\"[^\"]*\"|'[^']*'|\S+)")
_HOOK = re.compile(r"(hooks\.slack\.com/services/|discord(?:app)?\.com/api/webhooks/)\S+")
_URL_USER = re.compile(r"(://[^/\s:@]+:)[^/\s@]+(?=@)")
_SHAPED = re.compile(
    r"(?:sk-|sk_|rk_|ghp_|gho_|ghs_|ghu_|github_pat_|glpat-|xox[abprs]-|AKIA|ASIA|AIza|ya29\.|hf_)"
    r"[\w.-]{8,}|eyJ[\w-]{8,}\.[\w-]+\.[\w-]+"
)
_HEX = re.compile(r"(?<![0-9A-Za-z])[0-9a-fA-F]{32,}(?![0-9A-Za-z])")
_RUN = re.compile(r"[A-Za-z0-9+/=_-]{32,}")


def _opaque(m: re.Match[str]) -> str:
    """Mask a long run when a piece of it reads as random: upper, lower, digit; 24+ long."""
    run = m.group(0)
    for part in run.split("/"):
        if len(part) >= 24 and all(re.search(c, part) for c in ("[a-z]", "[A-Z]", "[0-9]")):
            return MASK
    return run


def mask(text: str) -> str:
    """`text` with what looks like a key, a token or a password replaced."""
    text = _SHAPED.sub(MASK, text)
    for rx in (_QUOTED, _SPOKEN, _USER_PASS, _SSHPASS, _HOOK):
        text = rx.sub(lambda m: m.group(1) + MASK, text)
    text = _KEYED.sub(lambda m: m.group(1) + MASK, text)
    text = _URL_USER.sub(lambda m: m.group(1) + MASK, text)
    return _RUN.sub(_opaque, _HEX.sub(MASK, text))


class Feed:
    """The lines of one call. A line that changes gets a new `v`, so a page that polls sees it."""

    def __init__(self, keep: Callable[[dict[str, Any]], None] | None = None) -> None:
        """No lines yet. `keep` gets each line when it is new or changed."""
        self.keep = keep
        self.lock = threading.Lock()
        self.lines: collections.deque[dict[str, Any]] = collections.deque(maxlen=KEEP)
        self.running: list[tuple[tuple[str, str], dict[str, Any]]] = []
        self.made = self.v = 0

    def add(self, row: dict[str, Any]) -> None:
        """Take a row of the call log. A row that is not of a tool call is left out."""
        if row.get("ev") != "tool" or not row.get("tool"):
            return
        tool = str(row["tool"])
        arg = str(row.get("cmd", row.get("target", "")))
        key = (tool, arg[:KEY_MAX])
        result = row.get("result")
        if result == "started":
            state = "running"
        elif result != "ok":
            state = "failed"
        else:
            state = f"exit {row['rc']}" if row.get("rc") else "ok"
        with self.lock:
            line = None
            if state != "running":
                for i, (other, waiting) in enumerate(self.running):
                    if other == key:
                        line = waiting
                        del self.running[i]
                        break
            if line is None:
                self.made += 1
                # masked before it is cut: half a key is still a key
                short = " ".join(mask(arg)[: ARG_MAX * 2].split())
                if len(short) > ARG_MAX or len(arg) > ARG_MAX * 2:
                    short = short[: ARG_MAX - 1] + "…"
                line = {"id": self.made, "tool": tool[:40], "arg": short}
                self.lines.append(line)
                if state == "running":
                    self.running.append((key, line))
            if state == "failed" and "rc" not in row:  # it did not run: not its words
                line["arg"] = ""
            self.v += 1
            line.update(state=state, v=self.v)
            if self.keep:
                self.keep(dict(line))  # under the lock: the states of a line are stored in order

    def since(self, after: int) -> tuple[list[dict[str, Any]], int]:
        """(the lines that are new or changed after `after`, what to ask from next time)."""
        with self.lock:
            return [dict(x) for x in self.lines if x["v"] > after], self.v


class History:
    """What the call agent's chat shows of its calls: a file that only grows, one JSON row per line.

    A row of a call: ``{ts, call, ev: "start"|"end", secs}`` or ``{ts, call, n, role, text, bad?}``.
    A later row with the same (call, n) replaces the text of the earlier one, in its place.
    The file is 0600 and every agent of this user can read it. A stored line says what was done or
    heard, it is never the human's yes: nothing may act on it.
    """

    def __init__(
        self, path: Callable[[], str], write: Callable[[dict[str, Any]], None] | None = None
    ) -> None:
        """`path` is asked on every use. `write` takes a row in the place of the plain append."""
        self.path, self.write = path, write
        self.lock = threading.Lock()
        self.seen: tuple[tuple[str, int, int], list[dict[str, Any]]] | None = None

    def add(self, call: str, **row: Any) -> None:
        """Append one row. A disk that refuses it does not stop the call."""
        if "text" in row:
            row["text"] = mask(row["text"]).encode(errors="replace").decode()  # no lone surrogate
        line = {"ts": int(time.time()), "call": call, **row}
        data = (json.dumps(line) + "\n").encode()
        try:
            if self.write:
                self.write(line)
                return
            fd = os.open(self.path(), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.write(fd, data)
            finally:
                os.close(fd)
        except OSError as e:
            print(f"calls: cannot write the call's chat: {e}", file=sys.stderr, flush=True)

    def tool(self, call: str, line: dict[str, Any]) -> None:
        """A line of the feed, as the chat shows it."""
        text = " ".join(x for x in ("▸", line["tool"], line["arg"], "·", line["state"]) if x)
        bad = line["state"] not in ("ok", "running")
        self.add(call, n=line["id"], role="call", text=text, **({"bad": True} if bad else {}))

    def items(self) -> tuple[str, list[dict[str, Any]]]:
        """(a token that changes when the file does, the chat's items, oldest first)."""
        path = self.path()
        with self.lock:
            try:
                st = os.stat(path)
                key = (path, st.st_size, st.st_mtime_ns)
                if not self.seen or self.seen[0] != key:
                    with open(path, encoding="utf-8", errors="replace") as f:
                        self.seen = (key, _fold(f))
            except OSError:
                return "", []
            return f"calls:{key[1]}:{key[2]}", self.seen[1]


def _fold(rows: Any) -> list[dict[str, Any]]:
    """The file's rows as chat items. A row that cannot be read is skipped."""
    items: dict[str, dict[str, Any]] = {}
    for ln in rows:
        _take(items, ln)
    return list(items.values())


def _take(items: dict[str, dict[str, Any]], ln: str) -> None:
    """One row of the file into the items."""
    try:
        r = json.loads(ln)
        call, ts = str(r["call"]), int(r["ts"])
        if r.get("ev") == "start":
            head = {"id": "call-" + call, "role": "call", "head": True, "ts": ts, "text": ""}
            items[call] = head
        elif r.get("ev") == "end":
            if call in items:
                items[call]["secs"] = int(r["secs"])
        elif r["role"] in ROLES:
            key = f"call-{call}-{int(r['n'])}"
            old = items.get(key)
            item: dict[str, Any] = {"id": key, "role": str(r["role"]), "text": str(r["text"])}
            item["ts"] = old["ts"] if old else ts
            if r.get("bad"):
                item["bad"] = True
            items[key] = item
            if item["role"] != "call" and call in items:
                items[call]["stt"] = True  # the header then says whose words these are
    except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
        return
