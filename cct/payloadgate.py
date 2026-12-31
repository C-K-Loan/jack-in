"""The payload-clean gate for the sandbox model: what a cell's opencode SENDS must hold no secret.

A request body leaves the host for a third-party model vendor, so before any live call the exact
bytes are captured on loopback and scanned. What is a leak (decided 2026-12-15): SECRETS. Paths and
names are fine; a key, a token or any value of the secret store is not. The only credential allowed
on the wire is the `Authorization` header (the model key, by design).

  * `SecretSet`/`real_secrets`: stored VALUES, held in memory for the scan only: the caller loads
    them when the check is asked for (`real_secrets_wanted`) and nothing real is committed; the
    repo's tests use a fake secret. Each is searched as its exact text and as JSON writes it, in
    the text and in its URL-decoded form; a value of several lines also by its long runs. A store
    that cannot be read WHOLE, or holds nothing to look for, is an ERROR: "clean" must mean
    "looked for them and found none". NOT looked for: a value under 8 characters, and one written
    as base64, as HTML entities or with needless JSON unicode escapes.
  * `scan`: the known values and well-known token shapes in every body, request path, query and
    header value; every header other than `Authorization` is also checked for credential names.
    A finding names the kind and where, never the value (nor a path or name that holds one).
  * `CaptureServer`: a 127.0.0.1 endpoint (never anything else) that records every request and
    answers an OpenAI-compatible stream: one tool call, then a final text, so a cell's opencode
    can be run through a realistic first turn plus one tool turn WITHOUT any real network.
  * `host_leaks`: would the cell's opencode see the host's skills / instruction files? (its HOME
    is the host's, or a mount carries them).
"""

from __future__ import annotations

import http.server
import json
import math
import os
import re
import shlex
import subprocess
import urllib.parse
from collections import Counter
from typing import TYPE_CHECKING, Any

from . import secretprov

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

__all__ = [
    "CaptureServer",
    "SecretSet",
    "cell_home",
    "host_leaks",
    "real_secrets",
    "real_secrets_wanted",
    "scan",
]

MIN_SECRET = 8  # shorter values are words, not credentials (and would match everything)
MIN_PIECE = 32  # a shorter piece of a value with white space in it is a word, not key material
_RUN = re.compile(r"[A-Za-z0-9_\-+/=.:@~%]{" + str(MIN_PIECE) + ",}")
# No nested or overlapping quantifiers in this file: every shape must stay fast on hostile text.
_REFERENCE = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*\Z")  # a name or attribute chain
_PLAIN = re.compile(r"[a-z]+\d{0,3}\Z|[A-Z]+\d{0,3}\Z|\d{1,3}\Z")  # `sha256`, `KEY`
_PIECE = re.compile(r"[A-Z]{2,}(?![a-z])|[A-Z]?[a-z]+|\d+|.")
_WORD = re.compile(r"[A-Z]?[a-z]{2,}\Z|[A-Z]{2,5}\Z")
_BASE64 = re.compile(r"[A-Za-z0-9+/=]{32,}\Z")


def _entropy(value: str) -> float:
    """Shannon entropy of `value`, in bits per character."""
    n = len(value)
    return -sum(c / n * math.log2(c / n) for c in Counter(value).values())


def _camel(part: str) -> bool:
    """True for camelCase words (`oauth2Client`, `apiKeyV2`), False for random mixed case."""
    pieces = _PIECE.findall(part)
    last = len(pieces) - 1
    if sum(p.isdigit() for p in pieces) > 1:  # a name has one number; a random run has more
        return False
    for i, p in enumerate(pieces):
        if p.isdigit():  # at the end of a word only: `v2`, `sha256Sum`
            ok = i > 0 and len(p) <= 3 and (i == last or pieces[i + 1][0].isupper())
        else:  # a word with a vowel, an acronym, or a last single letter (`apiKeyV2`)
            ok = bool(_WORD.match(p)) or (i >= last - 1 and len(p) == 1 and p.isalpha())
            ok = ok and (len(p) <= 3 or bool(re.search(r"(?i)[aeiouy]", p)))
        if not ok:
            return False
    return part != part.upper()


def _names(value: str) -> bool:
    """True when `value` is made of names: words, identifiers, attribute chains, paths."""
    return all(_PLAIN.match(p) or _camel(p) for p in re.split(r"[_\-./]", value) if p)


def _benign(value: str) -> bool:
    """True when an assigned `value` is clearly NOT a credential. In doubt it is one."""
    if value.startswith(("$", "<", "{", "%")):  # a placeholder or a variable
        return True
    if value.startswith(("/", "./", "../", "~/")) and value.count("/") > 1:
        # a path, unless it reads as a base64 key that happens to start with a slash
        return not (
            _BASE64.match(value)
            and value not in (value.lower(), value.upper())
            and _entropy(value) >= 4.0
        )
    if "://" in value and "@" not in value:  # a URL with no credentials in it
        return True
    words = value.split()
    if len(words) > 1:  # a sentence, unless a word mixes letters and digits
        return not any(re.search(r"[A-Za-z]", w) and re.search(r"\d", w) for w in words)
    return value.isdigit() or _entropy(value) < 2.0 or _names(value)


class _AssignedSecret:
    """`password = <value>` unless the value is clearly harmless; used like a compiled pattern.

    A quoted value is a literal (8 characters or more). An unquoted one (12 or more) may also be
    code: a call, an index or a name is not a secret.
    """

    # the name is taken as one whole run and checked for a keyword afterwards: a keyword inside
    # the pattern, between two open runs, backtracks quadratically
    _NAME = re.compile(r"\b(?P<name>[A-Za-z0-9_]+)\\?[\x22\x27]?\s*[:=]\s*")
    _KEYWORD = re.compile(r"(?i)api[_-]?key|secret|token|passw(?:or)?d")
    _VALUE = re.compile(
        r"(?P<quote>\\?[\x22\x27])(?P<quoted>(?:(?!(?P=quote))[^\n]){8,512})(?P=quote)"
        # an address stops at its query or fragment, so that `?token=...` is read on its own
        r"|\\?[\x22\x27]?(?P<bare>(?:[A-Za-z]+://|\.{0,2}/|~/)[^\s\x22\x27`\\,;&<>(){}\[\]?#]*"
        r"|[^\s\x22\x27`\\,;&<>(){}\[\]]{12,})"
    )
    _KEY_TAIL = re.compile(r"(?i)api-key\Z")  # `x-api-key`: the run before stops at the hyphen

    _SPAN = re.compile(r"(?s).+")  # one match: the whole span

    def _named(self, text: str, m: re.Match[str]) -> bool:
        """True when the name `m` found says its value is a credential."""
        pos = m.end("name")
        tail = self._KEY_TAIL.search(text, max(0, pos - 7), pos)
        return bool(self._KEYWORD.search(m["name"]) or tail)

    def _buried(self, value: str) -> bool:
        """`/etc/app/token=<value>`: an assignment inside a harmless-looking unquoted value.

        Only the first one is judged: its value holds any later one, so this stays linear.
        """
        for m in self._NAME.finditer(value):
            if self._named(value, m):
                rest = value[m.end() :]
                return len(rest) >= 12 and not _benign(rest)
        return False

    def finditer(self, text: str) -> Iterator[re.Match[str]]:
        """Every assignment whose value looks secret (the match spans name to value)."""
        pos = 0
        while m := self._NAME.search(text, pos):
            pos = m.end("name")
            value = self._VALUE.match(text, m.end()) if self._named(text, m) else None
            if value is None:
                continue
            found = value["quoted"]
            if found is None:
                pos = value.end()  # never rescan a bare run: that is quadratic
                found = value["bare"]
                called = text.startswith(("(", "["), pos) and _REFERENCE.match(found)
                if len(found) < 12 or called or (_benign(found) and not self._buried(found)):
                    continue
            elif _benign(found):
                continue  # rescanned: a quoted URL may hold `?token=...`
            pos = value.end()
            yield from self._SPAN.finditer(text, m.start(), pos)

    def search(self, text: str) -> re.Match[str] | None:
        """The first such assignment."""
        return next(self.finditer(text), None)

    def sub(self, repl: str, text: str) -> str:
        """`text` with every such assignment replaced by `repl`."""
        out, last = [], 0
        for m in self.finditer(text):
            out += [text[last : m.start()], repl]
            last = m.end()
        return "".join(out) + text[last:]


# THE table of secret shapes. Callers: `scan` below, `handoff._scan_kinds` (refusal),
# `panegone._safe` (redaction) and `tmuxctl.is_secret_env` (keep off argv).
TOKEN_SHAPES: dict[str, re.Pattern[str] | _AssignedSecret] = {
    "api-key": re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    "stripe-key": re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}"),
    "google-key": re.compile(r"\bAIza[A-Za-z0-9_-]{30,}"),
    "huggingface-token": re.compile(r"\bhf_[A-Za-z0-9]{30,}"),
    "npm-token": re.compile(r"\bnpm_[A-Za-z0-9]{30,}"),
    "github-token": re.compile(
        r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
    ),
    "gitlab-token": re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}"),
    "slack-token": re.compile(r"\b(?:xox[abeprs]|xapp)-[A-Za-z0-9-]{10,}"),
    "aws-key": re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    "jwt": re.compile(r"\beyJ[A-Za-z0-9_-]{8,2048}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    "private-key": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "bearer": re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}"),
    "assigned-secret": _AssignedSecret(),
}
_CRED_HEADER = re.compile(r"(?i)authoriz|token|cookie|api-?key|secret|passw|credential|signature")
HOST_INSTRUCTION_PATHS = (
    ".claude/skills",
    ".claude/CLAUDE.md",
    ".claude/agents",
    ".claude/commands",
    ".config/opencode",
    ".agents",
    ".opencode",
    "AGENTS.md",
)


def _spellings(value: str) -> set[str]:
    """`value` as plain text, inside a JSON string, and inside JSON carried in a JSON string.

    Both JSON styles: non-ASCII written as it is, and escaped.
    """
    once = {json.dumps(value, ensure_ascii=a)[1:-1] for a in (True, False)}
    twice = {json.dumps(v, ensure_ascii=a)[1:-1] for v in once for a in (True, False)}
    return {value} | once | twice


class SecretSet:
    """The secret values a scan looks for. They stay inside: no repr, message or result has one."""

    def __init__(self) -> None:
        """Start empty."""
        self._spelled: dict[str, set[str]] = {}

    def __repr__(self) -> str:
        """How many, never which."""
        return f"<SecretSet of {len(self)}>"

    def add(self, value: str) -> None:
        """Look for `value` too (values under MIN_SECRET are ignored).

        A value of several lines (a key block, a JSON key file) is also looked for by its long
        runs, since a copy may be wrapped or cut. Its addresses are public, so they do not count.
        A line break written as two signs (JSON) splits too.
        """
        value = value.strip()
        if len(value) < MIN_SECRET:
            return
        lines = value.replace("\\n", "\n")
        runs = _RUN.findall(lines) if len(lines.split()) > 1 else []
        # a drawn line is no key
        pieces = [r for r in runs if "://" not in r and "@" not in r and len(set(r)) >= 8]
        self._spelled[value] = {s for p in (value, *pieces) for s in _spellings(p)}

    def __len__(self) -> int:
        """How many distinct secrets."""
        return len(self._spelled)

    @property
    def longest(self) -> int:
        """Bytes of the longest spelling, URL-encoded: what two pieces of a split text share."""
        return 3 * max(
            (len(s.encode("utf-8", "surrogateescape")) for v in self._spelled.values() for s in v),
            default=0,
        )

    def find(self, text: str) -> list[int]:
        """Offsets in `text` where a secret starts, in any of its spellings."""
        return sorted(
            {
                m.start()
                for spelled in self._spelled.values()
                for s in spelled
                for m in re.finditer(re.escape(s), text)
            }
        )

    def holds(self, text: str) -> bool:
        """Whether a secret is in `text`, as it is or URL-encoded."""
        return bool(self.find(text) or self.find(urllib.parse.unquote_plus(text)))


def _hits(text: str, secrets: SecretSet) -> list[str]:
    """What `text` holds, as `a <kind> at offset N`; also looks through URL encoding."""
    views = {text: ""}
    for decoded in (urllib.parse.unquote(text), urllib.parse.unquote_plus(text)):
        views.setdefault(decoded, " once URL-decoded")
    for view, note in views.items():
        found = [f"a known secret at offset {o}{note}" for o in secrets.find(view)]
        found += [
            f"a {kind} shaped value at offset {m.start()}{note}"
            for kind, rx in TOKEN_SHAPES.items()
            for m in rx.finditer(view)
        ]
        if found:
            return found  # the decoder would only show the same values again
    return []


def _header_text(value: str) -> str:
    """A header value as its sender wrote it (http.client reads the bytes as latin-1)."""
    try:
        return value.encode("latin-1").decode("utf-8")
    except UnicodeError:
        return value


def scan(rows: list[dict[str, Any]], secrets: SecretSet) -> list[str]:
    """Every leak in the captured requests, as `where: what` lines (never a value). `[]` = clean."""
    out: list[str] = []
    for i, row in enumerate(rows):
        path, _, query = str(row.get("path") or "").partition("?")
        in_path = _hits(path, secrets)
        shown = "<path withheld>" if in_path else path
        at = f"request {i} {row.get('method')} {shown}"
        out += [f"{at}: the path holds {h}" for h in in_path]
        out += [f"{at}: the query holds {h}" for h in _hits(query, secrets)]
        for n, (name, value) in enumerate(row.get("headers", {}).items()):
            if name.lower() == "authorization":
                continue
            label = f"#{n} (name withheld)" if _hits(name, secrets) else name
            if _CRED_HEADER.search(name):
                out.append(f"{at}: header {label} looks like a credential (only Authorization may)")
            out += [f"{at}: header {label} holds {h}" for h in _hits(_header_text(value), secrets)]
        if row.get("encoded"):
            out.append(f"{at}: the body is compressed, so it was not scanned")
        body = row.get("body")
        text = body if isinstance(body, str) else json.dumps(body, sort_keys=True)
        out += [f"{at}: body holds {h}" for h in _hits(text, secrets)]
    return out


def real_secrets_wanted(env: Mapping[str, str]) -> bool:
    """True when `CCT_PAYLOAD_REAL_SECRETS` asks for the check against every stored value.

    `env` or the account's own `~/.cct/config` may ask, so a caller can switch the check on but
    never off. Any value that does not clearly mean "off" asks for it.
    """
    try:
        own = secretprov.own_env()
    except secretprov.SecretError:
        own = {}  # no account entry, so no config of its own: only `env` can ask
    asked = (e.get("CCT_PAYLOAD_REAL_SECRETS") or "" for e in (env, own))
    return any(v.strip().lower() not in ("", "0", "off") for v in asked)


def _ask(key: str, own: Mapping[str, str], *args: str) -> str:
    """What the account's own command `key` prints for `args`. No shell, no caller's environment."""
    why = ""
    try:
        got = subprocess.run(
            [*shlex.split(own[key]), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="surrogateescape",  # a binary value is still found, byte for byte
            timeout=30,
            check=False,
            env=own,
            cwd=own["HOME"],
        )
        if got.returncode == 0 and got.stdout.strip():
            return got.stdout
        why = f"rc {got.returncode}" if got.returncode else "it gave nothing"
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        why = type(e).__name__  # the exception's own text can carry the output
    raise secretprov.SecretError(f"{key} {' '.join(args) or '(the groups)'}: {why}")


def real_secrets() -> SecretSet:
    """Every stored secret's value (the caller decides when). Refuses rather than leave one out.

    The commands come from the account's own config, never from the caller's environment, which
    could name one that lists nothing. Raises `SecretError` (safe to print) unless EVERY value was
    read: a check against a part of the store would pass what it could not look for.
    """
    own = secretprov.own_env()
    for key in ("CCT_SECRET_CMD", "CCT_SECRET_LIST_CMD"):
        if not (own.get(key) or "").strip():
            raise secretprov.SecretError(f"{key} is not set in this account's ~/.cct/config")

    def listed(*group: str) -> list[str]:
        out = _ask("CCT_SECRET_LIST_CMD", own, *group)
        return [ln.split()[0] for ln in out.splitlines() if ln.strip()]

    secrets = SecretSet()
    for group in (g for g in listed() if not g.startswith("_")):  # `_`: archives
        secretprov._check_name(group)  # noqa: SLF001 -- it becomes an argument: never an option
        for name in listed(group):
            secretprov._check_name(f"{group}/{name}")  # noqa: SLF001
            secrets.add(_ask("CCT_SECRET_CMD", own, f"{group}/{name}"))
    if not len(secrets):
        raise secretprov.SecretError("the secret store holds no value to look for")
    return secrets


def cell_home(argv: list[str], default: str = "") -> str:
    """The HOME an `env [options] K=V ... prog` argv gives its program (`default`: it sets none).

    Raises ValueError when that cannot be told, which must never read as "no host HOME".
    """
    words = iter(argv[1:] if os.path.basename(next(iter(argv), "")) == "env" else [])
    home, lost = default, False
    for a in words:
        if a in ("-u", "--unset"):
            lost = next(words, "") == "HOME" or lost
        elif a in ("-i", "-", "--ignore-environment"):
            lost = True
        elif a.startswith("-") and a != "--":
            raise ValueError(f"env option {a.split('=')[0]} is not understood")
        elif a.startswith("HOME="):
            home, lost = a[5:], False
        elif a != "--" and "=" not in a:
            break
    if lost:
        raise ValueError("env removes HOME: the program falls back to the user's own")
    return home


def host_leaks(host_home: str, home: str, volumes: list[str]) -> list[str]:
    """The host's skill / instruction paths a cell with this HOME and these mounts could read.

    `volumes` are host-side mount sources. A path leaks when the cell's HOME IS the host's home,
    or a mount source is the host's home, one of those paths, a parent of one or something in one.
    """
    host_home = os.path.realpath(host_home)
    homes = os.path.realpath(home) == host_home if home else False
    mounts = [os.path.realpath(v) for v in volumes]

    def holds(outer: str, inner: str) -> bool:
        return inner == outer or inner.startswith(outer.rstrip("/") + "/")

    leaks = []
    for p in (os.path.join(host_home, rel) for rel in HOST_INSTRUCTION_PATHS):
        real = os.path.realpath(p)  # the folder itself may be a link into a dotfiles tree
        if homes or any(holds(m, q) or holds(q, m) for m in mounts for q in (p, real)):
            leaks.append(p)
    return leaks


def chat_reply(body: dict[str, Any]) -> list[bytes]:
    """An OpenAI-style SSE answer: a tool call until a tool result is in, then a final text."""
    msgs = body.get("messages") or []
    tools = body.get("tools") or []
    done = any(m.get("role") == "tool" for m in msgs)
    if tools and not done:
        name = next((t["function"]["name"] for t in tools if t["function"]["name"] == "bash"), "")
        name = name or tools[0]["function"]["name"]
        args = json.dumps({"command": "echo hello", "description": "say hello"})
        delta: dict[str, Any] = {
            "tool_calls": [
                {
                    "index": 0,
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": name, "arguments": args},
                }
            ]
        }
        finish = "tool_calls"
    else:
        delta, finish = {"role": "assistant", "content": "done"}, "stop"
    chunks = [
        {
            "id": "c1",
            "object": "chat.completion.chunk",
            "model": body.get("model", "m"),
            "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
        },
        {
            "id": "c1",
            "object": "chat.completion.chunk",
            "model": body.get("model", "m"),
            "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        },
    ]
    return [b"data: " + json.dumps(c).encode() + b"\n\n" for c in chunks] + [b"data: [DONE]\n\n"]


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server: CaptureServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002, ARG002
        return

    def _raw_body(self) -> bytes:
        if "chunked" not in (self.headers.get("Transfer-Encoding") or "").lower():
            return self.rfile.read(int(self.headers.get("Content-Length") or 0))
        parts = []
        while size := int(self.rfile.readline().split(b";")[0], 16):
            parts.append(self.rfile.read(size))
            self.rfile.readline()  # the chunk's own line end
        while self.rfile.readline().strip():
            pass  # trailers, up to the blank line
        return b"".join(parts)

    def _record(self) -> dict[str, Any] | None:
        raw = self._raw_body()
        try:
            body: Any = json.loads(raw) if raw else None
        except ValueError:
            body = raw.decode("utf-8", "replace")
        self.server.rows.append(
            {
                "method": self.command,
                "path": self.path,
                # a repeated header keeps every value: the scan must see them all
                "headers": {k: ", ".join(self.headers.get_all(k, [])) for k in self.headers},
                "body": body,
                "encoded": self.headers.get("Content-Encoding", "identity").lower() != "identity",
            }
        )
        return body if isinstance(body, dict) else None

    def do_GET(self) -> None:
        self._record()
        data = json.dumps({"object": "list", "data": [{"id": "m", "object": "model"}]}).encode()
        self._send("application/json", [data])

    def do_POST(self) -> None:
        body = self._record()
        self._send("text/event-stream", chat_reply(body or {}))

    def _send(self, ctype: str, parts: list[bytes]) -> None:
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.end_headers()
        for part in parts:
            self.wfile.write(part)


class CaptureServer(http.server.ThreadingHTTPServer):
    """127.0.0.1 only. `rows` = every request seen: method, path, headers, parsed body."""

    daemon_threads = True

    def __init__(self) -> None:
        """Bind an ephemeral loopback port."""
        self.rows: list[dict[str, Any]] = []
        super().__init__(("127.0.0.1", 0), _Handler)

    @property
    def base_url(self) -> str:
        """`http://127.0.0.1:<port>/v1`: what the cell's baseURL is pointed at in the run."""
        return f"http://127.0.0.1:{self.server_address[1]}/v1"
