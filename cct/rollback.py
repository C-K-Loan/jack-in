"""`cct rollback <name> [--turns N | --to <msg-uuid>] [--dry-run] [--apply]`: chat rollback.

After an accidental message (a broadcast, a wrong paste) the agent's conversation is cut back N
turns. The OLD transcript is never edited or deleted: the prefix is COPIED into a NEW session
uuid (the same re-key `cct branch` uses, so `claude --resume <new>` loads it), the cct mapping is
pointed at the new uuid, and a live pane restarts on it (a dormant agent stays dormant). The mapping
records `rollbacks: [{from, to, turns, why, by, at}]` (old = superseded), and the transcripts
backup keeps both files. Both share their prefix rows verbatim (same message uuids), so anything
keyed on message uuid counts the shared part once.

A TURN is one human/agent-sent user message plus everything after it up to the next one. Side
effects of the cut turns (files written, messages sent, PRs opened) are NOT undone, and both the
dry-run and the result say so.

Claude only: it is the one engine whose transcript is a parentUuid-chained jsonl that cct already
re-keys. codex/opencode keep their history in other stores and are refused by name.
"""

from __future__ import annotations

import contextlib
import dataclasses
import itertools
import json
import os
import re
import sys
import time
import uuid as uuidlib
from typing import TYPE_CHECKING, Any, TextIO

from . import lifecycle, mapping, monitor, privacy, transcripts
from .errors import EXIT_BLOCKED, CctError, failed, usage

if TYPE_CHECKING:
    from .config import Config
    from .resolve import World

USAGE = (
    "cct: usage: cct rollback <name> [--turns N | --to <msg-uuid>] [--why TEXT] "
    "[--dry-run | --apply] [--wait-idle[=SECONDS]] [--json]"
)
LIST_LAST = 10
SIDE_EFFECTS = (
    "NOTE: side effects of the cut turns are NOT undone (files written, messages sent, "
    "PRs opened, commands run). Only the conversation is rolled back."
)
_FROM = re.compile(r"^\[from ([^\]\s]+)\]")
# rows a human did not type: slash-command echoes, hook/caveat wrappers
_NOT_TYPED = (
    "<command-",
    "<local-command",
    "caveat:",
    "<bash-",
    "<system-reminder",
    "<task-notification",  # every background Bash/Monitor completion
    "[request interrupted",  # the Esc marker
    "<user-prompt-submit-hook",
)


@dataclasses.dataclass(frozen=True)
class Turn:
    """One user-sent message: where it sits in the file and who sent what."""

    line: int  # 0-based line of the user row in the transcript: the first row a cut removes
    uuid: str
    ts: str
    sender: str
    text: str


def _typed(rec: dict[str, Any]) -> str | None:
    """The text of a user row somebody (human or agent) SENT, else None (tool results etc.)."""
    if rec.get("type") != "user" or rec.get("isSidechain") or rec.get("isMeta"):
        return None
    if rec.get("isCompactSummary"):
        return None
    msg = rec.get("message")
    body = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(body, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in body):
            return None
        body = " ".join(
            str(b.get("text") or "")
            for b in body
            if isinstance(b, dict) and b.get("type") == "text"
        )
    if not isinstance(body, str) or not body.strip():
        return None
    if body.lstrip().lower().startswith(_NOT_TYPED):
        return None
    return body.strip()


def turns_of(jf: str) -> list[Turn]:
    """Every turn of a transcript, oldest first. A torn tail row is ignored."""
    out: list[Turn] = []
    with open(jf, encoding="utf-8", errors="ignore") as fh:
        for i, raw in enumerate(fh):
            if '"user"' not in raw:
                continue
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            text = _typed(rec)
            if text is None:
                continue
            m = _FROM.match(text)
            out.append(
                Turn(
                    i,
                    str(rec.get("uuid") or ""),
                    str(rec.get("timestamp") or ""),
                    m.group(1) if m else "human",
                    " ".join(text.split()),
                )
            )
    return out


def pick_cut(turns: list[Turn], n: int | None, to: str) -> tuple[int, list[Turn]]:
    """``(index of the first turn to cut, the turns that go)``; refuses what cannot be done."""
    if to:
        hit = [i for i, t in enumerate(turns) if t.uuid == to]
        if not hit:
            raise usage(
                f"cct rollback: no user message {to} in this conversation (--dry-run lists)"
            )
        k = hit[0]
    else:
        n = 1 if n is None else n
        if n < 1:
            raise usage("cct rollback: --turns wants a positive number")
        if n > len(turns):
            raise failed(
                f"cct rollback: --turns {n} but the conversation has only {len(turns)} turns"
            )
        k = len(turns) - n
    if k == 0:
        raise failed("cct rollback: that would remove the whole conversation; use a new session")
    return k, turns[k:]


def _rekeyed(raw: bytes, old: bytes, src_uuid: str, new_uuid: str) -> bytes | None:
    """One transcript row for the clone: the ORIGINAL bytes unless it names the old session.

    None = the row is not valid JSON (a torn row). Rows that carry no session id are copied
    byte for byte (no re-encoding, so nothing in them can change); the others get both id
    spellings swapped, like `cct branch`'s clone.
    """
    try:
        rec = json.loads(raw)
    except ValueError:
        return None
    if old not in raw or not isinstance(rec, dict):
        return raw
    for key in ("sessionId", "session_id"):
        if rec.get(key) == src_uuid:
            rec[key] = new_uuid
    return (json.dumps(rec, ensure_ascii=False) + "\n").encode()


def clone_prefix(src: str, src_uuid: str, new_uuid: str, cut_line: int, title: str) -> str:
    """Copy rows [0, cut_line) of `src` into `new_uuid`'s transcript, re-keyed; returns its path.

    Binary in, binary out (invalid UTF-8 is never silently dropped), through a tmp file + atomic
    rename, so a half-written clone is never resumable. The source is opened read-only and never
    touched. A torn row inside the prefix refuses: it would break the parentUuid chain.
    """
    dst = os.path.join(os.path.dirname(src), new_uuid + ".jsonl")  # same project dir as the old
    tmp = dst + ".tmp"
    old = src_uuid.encode()
    try:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(src, "rb") as rfh, open(tmp, "wb") as wfh:
            for raw in itertools.islice(rfh, cut_line):
                if not raw.strip():
                    continue
                row = _rekeyed(raw, old, src_uuid, new_uuid)
                if row is None:
                    raise failed(
                        "cct rollback: cannot copy the conversation "
                        "(a torn row in the middle of the transcript)"
                    )
                wfh.write(row if row.endswith(b"\n") else row + b"\n")
            wfh.write(transcripts._title_row(new_uuid, title).encode())  # noqa: SLF001
            wfh.flush()
            os.fsync(wfh.fileno())
        os.replace(tmp, dst)
    except OSError as e:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise failed(f"cct rollback: copying the conversation failed ({e.strerror or e})") from e
    except CctError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return dst


def _show(turns: list[Turn], cut: list[Turn], out: TextIO, name: str) -> None:
    gone = {t.line for t in cut}
    print(
        f"cct rollback {name}: last {min(LIST_LAST, len(turns))} of {len(turns)} turns:", file=out
    )
    for t in turns[-LIST_LAST:]:
        mark = "CUT" if t.line in gone else "   "
        print(f"  {mark} {t.ts[:19]}  {t.sender:<20} {t.uuid[:8]}  {t.text[:80]}", file=out)


def _show_json(turns: list[Turn], cut: list[Turn], out: TextIO, name: str) -> None:
    """The dry-run as one JSON object, for the dashboard's picker."""
    gone = {t.line for t in cut}
    rows = [
        {
            "uuid": t.uuid,
            "ts": t.ts,
            "sender": t.sender,
            "text": t.text[:200],
            "cut": t.line in gone,
        }
        for t in turns
    ]
    print(
        json.dumps({"name": name, "turns": rows, "cut": len(cut), "note": SIDE_EFFECTS}), file=out
    )


def _conversation(cfg: Config, world: World, name: str) -> tuple[str, str, list[Turn]]:
    """``(uuid, transcript path, turns)`` of the conversation `name` is on at this moment."""
    m = world.mapping(name) or {}
    if not m.get("uuid"):
        raise failed(f"cct rollback: '{name}' has no recorded conversation yet")
    cur, _ = transcripts.terminal_uuid(cfg, str(m["uuid"]))
    src = transcripts.find_transcript(cfg, cur)
    if not src:
        raise failed(f"cct rollback: no transcript on disk for {cur}")
    return cur, src, turns_of(src)


def _put_back(cfg: Config, world: World, name: str) -> None:
    """Restart the pane after a failed copy; a failure here never replaces the copy's error."""
    try:
        lifecycle.restart(cfg, world, name)
    except CctError as e:
        print(f"cct rollback: and putting the pane back failed: {e}", file=sys.stderr)


def _stop_idle(cfg: Config, world: World, name: str, wait_idle: float | None, sleep: Any) -> None:
    """Stop the live pane, only once the agent is idle; refuse (nothing changed) otherwise."""
    from . import move

    move._wait_idle(cfg, world, name, wait_idle, sleep, sys.stderr, "rollback")  # noqa: SLF001
    state = monitor.classify(cfg, world, name)
    if state != "idle":
        raise CctError(
            f"cct rollback: '{name}' is {state}, not idle; wait for its turn to end "
            "(--wait-idle). Nothing changed.",
            EXIT_BLOCKED,
        )
    if not lifecycle._kill_and_wait(world, name):  # noqa: SLF001 — else: a second writer
        raise failed(
            f"cct rollback: '{name}' did not stop; nothing was rolled back. "
            f"`cct restart {name}` brings it back on the same conversation."
        )


def _apply(
    cfg: Config,
    world: World,
    name: str,
    pick: tuple[int | None, str],
    ask: tuple[str, str, float | None],
    out: TextIO,
    sleep: Any,
) -> int:
    """The --apply half: idle, STOP the pane, cut from the file as it is NOW, copy, repoint, resume.

    The pane is stopped BEFORE the cut is computed or copied (Opus F01/F03): while it lived, a
    message delivered after the copy would have been typed into the old conversation, confirmed
    to its sender, and then lost when the pane resumed on the new file; and after `--wait-idle`
    the agent may have taken further turns, so the turn list from before the wait is stale.
    """
    n, to = pick
    why, who, wait_idle = ask
    who = who or os.environ.get("CCT_SESSION") or os.environ.get("USER") or "?"
    self_nm, _verdict = lifecycle.self_session_id(cfg, world)
    if self_nm == name:
        raise failed("cct rollback: refusing to roll back the session running this command")
    live = world.has_live(name)
    m = world.mapping(name) or {}
    if not live and lifecycle.engine_alive(cfg, name, m):
        # its tmux server died, its pty holder kept the engine: that engine has the turns in
        # memory and goes on writing the old file, and a restart would only give it a pane
        # rc 3, not EXIT_BLOCKED: the dash answers that one with "wait for idle", which cannot help
        raise failed(
            f"cct rollback: '{name}' has no pane but its engine still runs; `cct {name}` gives it "
            f"a pane, `cct kill {name}` stops it; then run this again. Nothing changed."
        )
    if live:
        _stop_idle(cfg, world, name, wait_idle, sleep)
    new = str(uuidlib.uuid4())
    try:
        # the file as it is NOW, not as it was before the wait: it can have rolled into a new one
        cur, src, turns = _conversation(cfg, world, name)
        k, cut = pick_cut(turns, n, to)
        clone_prefix(src, cur, new, turns[k].line, f"{name} [rolled back {new[:8]}]")
    except (CctError, OSError) as e:
        if live:  # the pane was stopped for this: put it back on the unchanged conversation
            _put_back(cfg, world, name)
        if isinstance(e, OSError):
            raise failed(
                f"cct rollback: cannot read the conversation ({e.strerror or e}); nothing changed"
            ) from e
        raise
    entry = {
        "from": cur,
        "to": new,
        "turns": len(cut),
        "why": why,
        "by": who,
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    mapping.set_fields(
        cfg,
        name,
        uuid=new,
        merge=None,
        rollbacks=[*(world.mapping(name) or {}).get("rollbacks", []), entry],
    )
    if not live:  # a dormant agent stays dormant: no wake, and no note that starts a turn
        print(
            f"cct rollback: '{name}' rolled back {len(cut)} turn(s) to {new} (was {cur}, kept, "
            f"superseded); it stays dormant, `cct {name}` resumes it",
            file=out,
        )
        print(SIDE_EFFECTS, file=out)
        return 0
    why_not = ""
    try:
        rc = lifecycle.restart(cfg, world, name)
    except CctError as e:
        rc, why_not = e.exit_code, f"\n{e}"
    if rc:
        print(
            f"cct rollback: '{name}' is mapped to {new} but the pane did not restart "
            f"(rc {rc}); `cct restart {name}` resumes it. The old transcript {cur} is kept."
            f"{why_not}",
            file=sys.stderr,
        )
        return rc
    print(
        f"cct rollback: '{name}' rolled back {len(cut)} turn(s); resumed on {new} "
        f"(was {cur}, kept, superseded)",
        file=out,
    )
    print(SIDE_EFFECTS, file=out)
    from . import messaging

    note = f"[cct] rolled back {len(cut)} turns by {who}" + (f": {why}" if why else "")
    try:
        messaging.send(
            cfg, world, name, note + ". Side effects of those turns were not undone.",
            from_override="cct", attribute=False,
        )  # fmt: skip
    except (
        CctError
    ) as e:  # the roll-back is DONE: a failed courtesy note must not look like failure
        print(
            f"cct rollback: done, but the note to '{name}' was not delivered ({e})", file=sys.stderr
        )
    return 0


def run(
    cfg: Config,
    world: World,
    name: str,
    *,
    n: int | None = None,
    to: str = "",
    why: str = "",
    apply: bool = False,
    wait_idle: float | None = None,
    out: TextIO | None = None,
    who: str = "",
    as_json: bool = False,
    sleep: Any = time.sleep,
) -> int:
    """List (default / --dry-run) or perform (--apply) the rollback of `name`."""
    out = out or sys.stdout
    m = world.mapping(name)
    if not m:
        raise failed(f"cct rollback: no mapping for '{name}' (is it a cct session?)")
    privacy.refuse(cfg, name, "rollback")  # every mode reads, and most print, the conversation
    engine = m.get("engine") or "claude"
    if engine != "claude":
        raise failed(
            f"cct rollback: '{name}' runs {engine}; only claude transcripts can be rolled back "
            "(codex and opencode keep their history in other stores)"
        )
    turns = _conversation(cfg, world, name)[2]
    if not turns:
        raise failed(f"cct rollback: '{name}' has no turns to roll back")
    k, cut = pick_cut(turns, n, to) if (n is not None or to or apply) else (len(turns), [])
    if not apply and as_json:
        _show_json(turns, cut, out, name)
        return 0
    if not apply:
        if not cut:  # a bare listing: nothing chosen yet
            _show(turns, [], out, name)
            print("pick one: --turns N or --to <msg-uuid>, then --apply", file=out)
            return 0
        _show(turns, cut, out, name)
        print(
            f"would roll '{name}' back {len(cut)} turn(s): the conversation continues from before "
            f'[{turns[k].ts[:19]} {turns[k].sender}] "{turns[k].text[:60]}"',
            file=out,
        )
        print(SIDE_EFFECTS, file=out)
        print(
            "nothing changed (add --apply). The old transcript is kept, marked superseded.",
            file=out,
        )
        return 0
    return _apply(cfg, world, name, (n, to), (why, who, wait_idle), out, sleep)


def _valued(opts: dict[str, Any], flag: str, v: str) -> None:
    """Store one `--turns N` / `--to U` / `--why T` into `opts`."""
    if not v:
        raise usage(USAGE)
    if flag != "--turns":
        opts["to" if flag == "--to" else "why"] = v
        return
    try:
        opts["n"] = int(v)
    except ValueError:
        raise usage(USAGE) from None


def parse(argv: list[str]) -> dict[str, Any]:
    """Arguments after the verb -> run() kwargs plus `name`."""
    opts: dict[str, Any] = {"apply": False}
    rest: list[str] = []
    dry = False
    it = iter(argv)
    for a in it:
        if a == "--dry-run":
            dry = True
            continue
        if a == "--apply":
            opts["apply"] = True
        elif a == "--json":
            opts["as_json"] = True
        elif a.startswith("--wait-idle"):
            from . import move

            opts["wait_idle"] = float(a.split("=", 1)[1]) if "=" in a else move.IDLE_WAIT_DEFAULT
        elif a in ("--turns", "--to", "--why"):
            _valued(opts, a, next(it, ""))
        elif a.startswith("-"):
            raise usage(USAGE)
        else:
            rest.append(a)
    if len(rest) != 1 or ("n" in opts and "to" in opts) or (dry and opts["apply"]):
        raise usage(USAGE)
    opts["name"] = rest[0]
    return opts
