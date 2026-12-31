"""cct-dash chat view: turns the tail of an agent's transcript into a short, chat-like list. Pure parsing, read-only.

Claude: ~/.claude*/projects/*/<uuid>.jsonl rows {type: user|assistant, message: {content: str | [blocks]}, isSidechain, isMeta, timestamp, uuid}.
Codex:  ~/.codex/sessions/**/rollout-*.jsonl rows {type: response_item|event_msg, payload: {type: message|reasoning|function_call|function_call_output|custom_tool_call|custom_tool_call_output|error|task_complete, ...}}.
        Item kinds confirmed on a real codex 0.174.0 rollout captured against a loopback fake model (dash/tests/fixtures/codex-rollout-fake.jsonl):
        edits arrive as an exec_command running apply_patch <<'PATCH' (default) or a freeform custom_tool_call (apply_patch), both shown as a diff row; reasoning -> a dim note; a failed turn -> an error note; an attached image -> a [image: path] placeholder.
Pi:     ~/.pi/agent/sessions/*/<time>_<id>.jsonl rows {type: message, id, parentId, message: {role, content}}: a tree, newest branch shown.
Views:  goose, crush, aider, vibe, opencode: see engview.py (rendered to a JSONL view; parse_view reads it).
Qwen:   ~/.qwen/projects/*/chats/<id>.jsonl rows {uuid, parentUuid, type: user|assistant|system, message: {role, parts: [{text}]}}.
Gemini: ~/.gemini/tmp/*/chats/session-*.jsonl rows {id, type: user|gemini|info|error|warning, content, toolCalls}, plus $set / $rewindTo control rows.
Item: {id, ts, role: user|peer|assistant|tool|note, text}.  Writes nothing; of cct it uses only the names (srv/cctnames.py).
"""

import json
import os
import re

from srv import cctnames

TEXT_CAP = 16000  # characters kept of one assistant/user message (was 2400: a long review with a table was cut mid-cell, "…" and all)
TOOL_CAP = 160  # characters kept of a tool summary line
PATCH_CAP = 2000  # characters kept of one apply_patch diff block (a file edit, not a one-line tool summary)
_LOCAL_CMD = re.compile(r"^\s*<(local-command|command-name|command-message|command-args)", re.S)
# a leading prompt glyph (❯, optionally followed by a non-breaking space) is what a message looks like when copied from the terminal
HUMAN_NAME = cctnames.human_name()
_HN = cctnames.display.label_pattern(HUMAN_NAME)  # with the old labels: old bus rows carry them
_HUMAN_DEVICE = re.compile(_HN + r"@[A-Za-z0-9._-]{1,253} via [a-z0-9-]{1,20}|" + _HN + r"@[a-z0-9-]{1,20}")   # old `<human>@<host> via <device>` and new `<human>@<device>`
_PEER = re.compile(
    rf"^[\s\u00a0]*(?:❯[\s\u00a0]*)?\[from ({_HUMAN_DEVICE.pattern}|[^\]\n]{{1,200}})\][\s\u00a0]*",
    re.S,
)
# the harness wraps pasted/relayed text in <pasted_content id="..."> ... </pasted_content>; look through it
# Claude Code prefixes a message relayed from another session with this line: the [from x] header follows it
_RELAY = re.compile(r"^\s*Another Claude session sent a message:[ \t\r]*\n", re.I)
_PASTE_OPEN = re.compile(r"^\s*<\\?pasted_content[^>]*>\s*", re.I)
_PASTE_CLOSE = re.compile(r"\s*<\\?/pasted_content[^>]*>\s*$", re.I)
_PASTE_TAG = re.compile(r"</?\\?pasted_content[^>]*>", re.I)
# cct labels sends from a human's shell or the dashboard as the configured human; other [from x] are agents
HUMAN_FROM = (*cctnames.OLD_LABELS, HUMAN_NAME.lower(), "human", "human-cli")
# since this instant a [from <human>] message is genuinely the human (detached helpers are stamped unknown-agent)
SENDER_FIXED_SINCE = "2026-10-06T06:00:00Z"
# user rows that the harness injects, not something a person typed
NOTE_PREFIXES = (
    "this session is being continued",
    "[request interrupted",
    "<task-notification",
    "caveat: the messages below",
    "<user-prompt-submit-hook",
    "stop hook feedback",
    "<system-reminder",
    "[system notification",
)
_SUMMARY = re.compile(r"<summary>\s*(.*?)\s*</summary>", re.S | re.I)
_STATUS = re.compile(r"<status>\s*(.*?)\s*</status>", re.S | re.I)


def note_line(text):
    """The tiny dim one-liner for a user row the HARNESS injected (never a person's words). Chosen by the row's own STRUCTURE (a leading tag / header, see NOTE_PREFIXES): a message that merely mentions a tag name is not one."""
    low = text.lower()
    summ, stat = _SUMMARY.search(text), _STATUS.search(text)
    if summ or low.startswith("<task-notification"):
        what = re.sub(r"\s+", " ", summ.group(1)).strip() if summ else ""
        state = re.sub(r"\s+", " ", stat.group(1)).strip() if stat else ""
        return clip(f"background task {state or 'update'}" + (f": {what}" if what else ""), 300)
    if low.startswith("this session is being continued"):
        return "conversation compacted: the earlier part was summarized"
    if low.startswith("[system notification"):
        return "system notification (not a message)"
    if low.startswith(("<user-prompt-submit-hook", "stop hook feedback")):
        return "hook feedback"
    if low.startswith("caveat: the messages below"):
        return "local command caveat"
    if low.startswith("<system-reminder"):
        return "system reminder"
    return clip(text, 300)   # "[Request interrupted ...]" reads fine as it is


def tail_lines(path, max_bytes):
    """Last complete lines of a file (bytes), reading at most max_bytes from the end."""
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        start = max(0, size - max_bytes)
        fh.seek(start)
        data = fh.read()
    lines = data.splitlines()
    return lines[1:] if start else lines  # the first line may be cut in half


def iter_tail_lines(path, max_bytes, block=4 << 20):
    """The lines of tail_lines(path, max_bytes), in the same order, WITHOUT holding the window: read in `block`s and yield
    line by line. tail_lines materialised the whole window as bytes plus a second copy as a list of lines (a 64-256 MB window
    peaked at 400-900 MB of RSS, which glibc then kept), and the parsers only ever iterate."""
    size = os.path.getsize(path)
    start = max(0, size - max_bytes)
    with open(path, "rb") as fh:
        fh.seek(start)
        carry, first = b"", bool(start)
        while True:
            buf = fh.read(block)
            if not buf:
                break
            parts = (carry + buf).split(b"\n")
            carry = parts.pop()
            for ln in parts:
                if first:  # the first line may be cut in half (the same rule as tail_lines)
                    first = False
                    continue
                yield ln.rstrip(b"\r")
        if carry and not first:
            yield carry.rstrip(b"\r")


def clip(s, n):
    s = s.strip()
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def clip_msg(s, n):
    """One chat message kept whole up to `n` characters. Past that it is cut at a LINE boundary (never mid table row or mid code line) and says how much is not shown."""
    s = s.strip()
    if len(s) <= n:
        return s
    cut = s[:n]
    nl = cut.rfind("\n")
    if nl > n // 2:
        cut = cut[:nl]
    return cut.rstrip() + f"\n\n… (+{len(s) - len(cut.rstrip()):,} more characters: the dashboard keeps the first {n:,} of one message; the agent's screen has the rest)"


_SR_LEAD = re.compile(r"^\s*<system-reminder[^>]*>.*?</system-reminder[^>]*>", re.S)
_SR_TRAIL = re.compile(
    r"<system-reminder[^>]*>(?:(?!<system-reminder).)*?</system-reminder[^>]*>\s*$", re.S
)


def clean(s):
    """Drop harness system-reminder blocks that are the whole message or sit at its start/end. A block a USER quotes in the MIDDLE of a message is their text: kept."""
    s = s or ""
    while True:
        n = _SR_LEAD.sub("", s, count=1)
        n = _SR_TRAIL.sub("", n, count=1)
        if n == s:
            return s.strip()
        s = n


def tool_summary(name, inp):
    """One short line for a tool call: the most telling argument."""
    inp = inp if isinstance(inp, dict) else {}
    for key in (
        "command",
        "cmd",
        "file_path",
        "path",
        "pattern",
        "url",
        "query",
        "description",
        "prompt",
    ):
        v = inp.get(key)
        if isinstance(v, str) and v.strip():
            first = v.strip().splitlines()[0]
            return clip(f"{name}  {first}", TOOL_CAP)
    for v in inp.values():
        if isinstance(v, str) and v.strip():
            return clip(f"{name}  {v.strip().splitlines()[0]}", TOOL_CAP)
    return clip(str(name), TOOL_CAP)


def _blocks_text(content):
    if isinstance(content, str):
        return content
    out = []
    for b in content or []:
        if isinstance(b, dict) and b.get("type") == "text":
            out.append(b.get("text") or "")
    return "\n".join(out)


def _result_text(content):
    if isinstance(content, str):
        return content
    return _blocks_text(content)


def _user_item(ts, rid, text):
    text = clean(text)
    if not text or _LOCAL_CMD.match(text):
        return None
    if text.lower().startswith(NOTE_PREFIXES):   # BEFORE the paste/relay unwrapping: a harness row is never a peer or the human
        return {"id": rid, "ts": ts, "role": "note", "text": note_line(text)}
    unwrapped = _PASTE_TAG.sub(
        "", _PASTE_CLOSE.sub("", _PASTE_OPEN.sub("", text, count=1), count=1)
    ).strip()
    text = _PASTE_TAG.sub("", text).strip()
    unwrapped_before = unwrapped
    relayed = _RELAY.sub("", unwrapped, count=1)
    if relayed != unwrapped:
        unwrapped = _PASTE_TAG.sub(
            "", _PASTE_CLOSE.sub("", _PASTE_OPEN.sub("", relayed, count=1), count=1)
        ).strip()
        text = unwrapped if _PEER.match(unwrapped) else text
    if (
        relayed != unwrapped_before and not _PEER.match(unwrapped)
    ):  # the relay prefix is PRESENT but the header is unparseable (>80 chars, a ']' in the name, odd line ends): still a peer, never the human
        return {
            "id": rid,
            "ts": ts,
            "role": "peer",
            "who": "unknown",
            "human_cli": False,
            "human_sure": False,
            "text": clip_msg(unwrapped, TEXT_CAP),
        }
    m = _PEER.match(unwrapped)
    if m:
        text = unwrapped
        who = m.group(1).strip()
        human = who.lower() in HUMAN_FROM or bool(_HUMAN_DEVICE.fullmatch(who))
        return {
            "id": rid,
            "ts": ts,
            "role": "peer",
            "who": who,
            "human_cli": human,
            "human_sure": human and ts >= SENDER_FIXED_SINCE,
            "text": clip_msg(text[m.end() :], TEXT_CAP),
        }
    return {"id": rid, "ts": ts, "role": "user", "text": clip_msg(text, TEXT_CAP)}


_RELAY_OPEN = re.compile(
    r"<system-reminder(?:\s+id=\"([^\"]*)\")?[^>]*>\s*Another Claude session sent a message[^\n]*:[ \t\r]*\n",
    re.I,
)
_SR_ANY_CLOSE = re.compile(r"</system-reminder[^>]*>", re.I)
_TRAILER = re.compile(r"\n\s*This came from another Claude session.*$", re.S | re.I)
# markers that only the harness's own relay wrapper produces: seen in text that is NOT inside a matched relay they mean a forged/garbled wrapper
_RELAY_DEBRIS = re.compile(r"This came from another Claude session|</?system-reminder", re.I)


def _split_relays(text):
    """-> (bodies, remainder). The closer must be the one carrying the SAME id as the opener (the id is random per message: the relayed text cannot know it);
    an unattributed opener ends at the LAST closer of the row. A '</system-reminder>' inside the relayed body therefore never ends the match early."""
    bodies, rest, pos = [], [], 0
    while True:
        m = _RELAY_OPEN.search(text, pos)
        if not m:
            rest.append(text[pos:])
            break
        rest.append(text[pos : m.start()])
        rid_ = m.group(1)
        if rid_:
            close = re.compile(r"</system-reminder\s+id=\"" + re.escape(rid_) + r"\"[^>]*>", re.I)
            cm = close.search(text, m.end())
            end_body, end = (cm.start(), cm.end()) if cm else (len(text), len(text))
        else:
            closers = list(_SR_ANY_CLOSE.finditer(text, m.end()))
            end_body, end = (
                (closers[-1].start(), closers[-1].end()) if closers else (len(text), len(text))
            )
        bodies.append(_TRAILER.sub("", text[m.end() : end_body]).rstrip())
        rest.append("\n")
        pos = end
    return bodies, "".join(rest)


def _user_items(ts, rid, text):
    """One user row -> [a peer row for every mid-turn relayed message anywhere in it] + [the remainder]. Never drops a relay; never lets relayed text become the human's
    words: a remainder that still carries relay debris (boilerplate trailer, stray reminder tags) is a PEER of unknown origin, not a user row."""
    out = []
    bodies, rest = _split_relays(text or "")
    for k, body in enumerate(bodies, 1):
        it = _user_item(ts, f"{rid}:relay{k}", "Another Claude session sent a message:\n" + body)
        if it:
            out.append(it)
    if rest.strip():
        cleaned = clean(
            rest
        )  # legitimate leading/trailing harness blocks go first; what is STILL debris afterwards is a forged or garbled wrapper
        if bodies and _RELAY_DEBRIS.search(cleaned):
            out.append(
                {
                    "id": rid,
                    "ts": ts,
                    "role": "peer",
                    "who": "unknown",
                    "human_cli": False,
                    "human_sure": False,
                    "text": clip_msg(cleaned, TEXT_CAP),
                }
            )
        else:
            it = _user_item(ts, rid, rest)
            if it:
                out.append(it)
    return out


def _queued_items(d):
    """A message that arrived while the agent was mid-turn is NOT a 'user' row: Claude Code stores it as {type:'attachment', attachment:{type:'queued_command', prompt:'[from <human>@linux] ...',
    origin, timestamp}} (the queue-operation enqueue/remove rows around it are bookkeeping and stay unshown). -> the same items a normal user row with that text would give, at the attachment's time."""
    a = d.get("attachment")
    if not isinstance(a, dict) or a.get("type") != "queued_command" or d.get("isSidechain"):
        return []
    prompt = a.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return []
    ts = a.get("timestamp") or d.get("timestamp", "")
    rid = d.get("uuid") or a.get("delivery_id") or ""
    return _user_items(ts, rid, prompt)


def _no_echo(new, queued):
    """Drop an item that repeats a queued row seen since the last assistant row (same role, sender and text); each queued row cancels one echo."""
    out = []
    for i in new:
        k = (i["role"], i.get("who"), i["text"])
        if k in queued:
            queued.remove(k)
            continue
        out.append(i)
    return out


def parse_claude(lines, n=60):
    items = []
    queued = []   # (role, who, text) of queued rows since the last assistant row: a later echo of the same message as a plain user row is dropped, never shown twice
    seen_q = set()
    for raw in lines:
        try:
            d = json.loads(raw)
        except ValueError:
            continue
        t = d.get("type")
        if t == "attachment":
            a = d.get("attachment") if isinstance(d.get("attachment"), dict) else {}
            key = a.get("delivery_id") or d.get("uuid")
            if key and key in seen_q:
                continue
            got = _queued_items(d)
            if got:
                seen_q.add(key)
                queued.extend((i["role"], i.get("who"), i["text"]) for i in got)
                items.extend(got)
            continue
        if t not in ("user", "assistant") or d.get("isSidechain") or d.get("isMeta"):
            continue
        ts, rid = d.get("timestamp", ""), d.get("uuid", "")
        content = (d.get("message") or {}).get("content")
        if t == "user" and d.get("isCompactSummary"):   # the harness's own compaction summary, flagged as such
            items.append({"id": rid, "ts": ts, "role": "note", "text": note_line("This session is being continued")})
            continue
        if t == "user":
            if isinstance(content, str):
                items.extend(_no_echo(_user_items(ts, rid, content), queued))
                continue
            texts = []
            for b in content or []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "tool_result":
                    res = clean(_result_text(b.get("content")))
                    first = res.splitlines()[0] if res else "(empty)"
                    items.append(
                        {
                            "id": f"{rid}:r",
                            "ts": ts,
                            "role": "tool",
                            "text": clip("↳ " + first, TOOL_CAP),
                        }
                    )
                elif b.get("type") == "text":
                    texts.append(b.get("text") or "")
            if texts:
                items.extend(_no_echo(_user_items(ts, rid, "\n".join(texts)), queued))
        else:  # assistant
            queued.clear()
            for i, b in enumerate(content or []):
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text" and (b.get("text") or "").strip():
                    items.append(
                        {
                            "id": f"{rid}:{i}",
                            "ts": ts,
                            "role": "assistant",
                            "text": clip_msg(b["text"], TEXT_CAP),
                        }
                    )
                elif b.get("type") == "tool_use":
                    items.append(
                        {
                            "id": f"{rid}:{i}",
                            "ts": ts,
                            "role": "tool",
                            "text": "⚙ " + tool_summary(b.get("name", "tool"), b.get("input")),
                        }
                    )
    return items[-n:]


_CODEX_IMG = re.compile(r'<image\s+name=\[[^\]]*\]\s+path="([^"]*)">(?:\s*\[image\])?(?:\s*</image>)?')
_CODEX_PATCH_FILES = re.compile(r"^\*\*\* (Add|Update|Delete|Move) File: (.+)$", re.M)
_CODEX_EXEC_OUT = re.compile(r"^Output:\s*$\n?", re.M)


def _codex_user_text(content):
    """Codex user content -> chat text. An input_image block carries only base64 data (never shown): it becomes a
    [image] placeholder, and codex's own <image name=... path=...> ... </image> wrapper around it collapses into one
    [image: path] placeholder (the dash's glyph table already tints that shape as an image row). A close tag the
    HUMAN typed without a wrapper is their text: only the wrapper itself is rewritten."""
    parts = []
    for b in content or []:
        if not isinstance(b, dict):
            continue
        if b.get("type") == "input_text":
            parts.append(b.get("text") or "")
        elif b.get("type") == "input_image":
            parts.append("[image]")

    def _img(m):
        return f"[image: {m.group(1)}]" if m.group(1) else "[image]"

    return _CODEX_IMG.sub(_img, "\n".join(parts)).strip()


def _codex_patch_in(cmd):
    """The apply_patch payload inside a unified-exec `cmd` (apply_patch <<'PATCH' ... PATCH), else None."""
    if not isinstance(cmd, str):
        return None
    i, j = cmd.find("*** Begin Patch"), cmd.find("*** End Patch")
    return cmd[i : j + len("*** End Patch")] if i >= 0 and j > i else None


def _codex_patch_text(patch):
    """An apply_patch payload -> one tool row: the touched files first, then the patch body clipped."""
    files = ", ".join(f"{op} {name}" for op, name in _CODEX_PATCH_FILES.findall(patch))
    return clip("✎ apply_patch" + (f"  {files}" if files else "") + "\n" + patch.strip(), PATCH_CAP)


# codex "code mode" (0.179): a tool call is the custom tool `exec` whose input is a JavaScript snippet calling `tools.<name>(...)`
_JS_STR = r'''("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')'''
_CODEX_JS_TOOL = re.compile(r"\btools\.(\w+)\(")
_CODEX_JS_CMD = re.compile(r'["\']?\bcmd["\']?\s*:\s*' + _JS_STR)
_CODEX_JS_PATCH = re.compile(r"\btools\.apply_patch\(\s*" + _JS_STR)
_CODEX_SCRIPT = re.compile(r"\AScript (\w+)[^\n]*\nWall time[^\n]*\nOutput:\n?")


def _js_str(lit):
    try:
        return json.loads(lit)
    except ValueError:   # a JS-only escape (\x41, \'): show the literal's inside as it is
        return lit[1:-1]


def _codex_exec_text(code):
    """One tool row for a code-mode `exec` script: the patch it applies, else its shell commands, else the tools it calls."""
    cmds = [_js_str(m) for m in _CODEX_JS_CMD.findall(code)]
    patch = next((p for p in (_codex_patch_in(c) for c in [_js_str(m) for m in _CODEX_JS_PATCH.findall(code)] + cmds + [code]) if p), None)
    if patch:
        return _codex_patch_text(patch)
    if cmds:
        return clip("⚙ shell  " + " ; ".join(c.strip().splitlines()[0] for c in cmds if c.strip()), TOOL_CAP)
    names = _CODEX_JS_TOOL.findall(code)
    return "⚙ " + (", ".join(names) if names else tool_summary("exec", {"input": code}))


def _codex_output_item(ts, rid, out):
    """The result row of a tool call; None for a code-mode "still running" stub (its `wait` output carries the result)."""
    if isinstance(out, list):   # code mode: [{type: input_text, text}, ...]
        out = "\n".join(str(b.get("text") or "") for b in out if isinstance(b, dict))
    out = clean(str(out or ""))
    m = _CODEX_SCRIPT.match(out)
    if m:
        out = out[m.end() :].strip("\n")
        if m.group(1) == "running" and not out:
            return None
        if m.group(1) == "failed":
            out = "Error: " + (out or "script failed")
        out = "done" if out.strip() == "{}" else out
    first = next((ln for ln in out.splitlines() if ln.strip()), "(empty)")
    if first.startswith("Chunk ID:"):   # 0.174 unified-exec chrome: the command's own output sits after the "Output:" line
        m = _CODEX_EXEC_OUT.search(out)
        if m:
            first = next((ln.strip() for ln in out[m.end() :].splitlines() if ln.strip()), first)
    return {
        "id": rid,
        "ts": ts,
        "role": "tool",
        "text": clip("↳ " + first, TOOL_CAP),
    }


def parse_codex(lines, n=60):
    items = []
    for raw in lines:
        try:
            d = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(d, dict):   # a stray JSON string/number row is not a rollout row
            continue
        t = d.get("type")
        if t not in ("response_item", "event_msg"):
            continue
        raw_p = d.get("payload")
        p, ts = raw_p if isinstance(raw_p, dict) else {}, d.get("timestamp", "")
        rid = str(d.get("ordinal", "")) or p.get("id", "")
        if t == "event_msg":
            # a failed turn records its error here: an `error` event, or `task_complete` carrying an error
            # (a {message} dict on 0.174, a bare string on other versions; anything else is not readable)
            err = p.get("message") if p.get("type") == "error" else p.get("error")
            msg = err.get("message") if isinstance(err, dict) else (err if isinstance(err, str) else None)
            if isinstance(msg, str) and msg.strip():
                items.append({"id": f"{rid}:err", "ts": ts, "role": "note", "text": clip("Error: " + msg.strip(), 300)})
            continue
        pt = p.get("type")
        if pt == "message":
            role = p.get("role")
            if role not in ("user", "assistant"):  # developer/system prompts are not conversation
                continue
            if role == "user":
                it = _user_item(ts, rid, _codex_user_text(p.get("content")))
                if it and not it["text"].startswith("<"):
                    items.append(it)
            else:
                text = "\n".join(
                    (b.get("text") or "") for b in p.get("content") or [] if isinstance(b, dict)
                )
                if text.strip():
                    items.append(
                        {"id": rid, "ts": ts, "role": "assistant", "text": clip_msg(text, TEXT_CAP)}
                    )
        elif pt == "reasoning":  # the model's own summary text only: one dim line, never a message bubble. A turn whose
            # reasoning carries only encrypted_content (no summary text) yields no note; that is expected, not a loss.
            summary = " ".join(
                (s.get("text") or "") for s in p.get("summary") or [] if isinstance(s, dict)
            ).strip()
            if summary:
                items.append({"id": rid, "ts": ts, "role": "note", "text": clip("thinking: " + summary, 300)})
        elif pt == "function_call" and p.get("name") != "wait":   # `wait` only polls a code-mode cell
            try:
                args = json.loads(p.get("arguments") or "{}")
            except ValueError:
                args = {}
            patch = _codex_patch_in(args.get("cmd") if isinstance(args, dict) else None)
            items.append(
                {
                    "id": rid,
                    "ts": ts,
                    "role": "tool",
                    "text": _codex_patch_text(patch)
                    if patch
                    else "⚙ " + tool_summary(p.get("name", "tool"), args),
                }
            )
        elif pt == "custom_tool_call":  # apply_patch arrives as a freeform custom tool call
            inp = p.get("input") if isinstance(p.get("input"), str) else ""
            patch = inp if p.get("name") == "apply_patch" and "*** Begin Patch" in inp else None
            if patch:
                text = _codex_patch_text(patch)
            elif p.get("name") == "exec" and "tools." in inp:
                text = _codex_exec_text(inp)
            else:
                text = "⚙ " + tool_summary(p.get("name", "tool"), {"input": inp} if inp else {})
            items.append({"id": rid, "ts": ts, "role": "tool", "text": text})
        elif pt in ("function_call_output", "custom_tool_call_output"):
            it = _codex_output_item(ts, rid, p.get("output"))
            if it:
                items.append(it)
    return items[-n:]


def _gemini_text(content):
    """Text of a gemini row's content: a string, or a list of parts of which only the text ones are shown."""
    if isinstance(content, str):
        return content
    return "\n".join((p.get("text") or "") for p in content or [] if isinstance(p, dict) and isinstance(p.get("text"), str))


def parse_gemini(lines, n=60):
    """Gemini CLI session file (JSONL). Rows carry an id; a later row with the same id REPLACES the earlier one (the CLI re-writes a
    message as it grows), and a {"$rewindTo": id} row drops everything after that id (a failed or undone turn). {"$set": ...} rows
    and the first row (session header) are not messages. The CLI's own <session_context> setup message is not conversation."""
    order, rows = [], {}
    for raw in lines:
        try:
            d = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        if "$rewindTo" in d:
            if d["$rewindTo"] in rows:
                keep = order[: order.index(d["$rewindTo"]) + 1]
                for rid in order[len(keep) :]:
                    del rows[rid]
                order = keep
            continue
        rid = d.get("id")
        if not rid or d.get("type") not in ("user", "gemini", "error", "warning", "info"):
            continue
        if rid not in rows:
            order.append(rid)
        rows[rid] = d
    items = []
    for rid in order:
        d = rows[rid]
        ts, kind, text = d.get("timestamp", ""), d["type"], _gemini_text(d.get("content"))
        if kind == "user":
            it = _user_item(ts, rid, text)
            if it and not it["text"].startswith("<"):
                items.append(it)
            continue
        if kind != "gemini":
            if text.strip():
                items.append({"id": rid, "ts": ts, "role": "note", "text": clip(clean(text), TOOL_CAP * 2)})
            continue
        for k, tc in enumerate(d.get("toolCalls") or []):
            if isinstance(tc, dict):
                items.append({"id": f"{rid}:t{k}", "ts": tc.get("timestamp") or ts, "role": "tool", "text": "⚙ " + tool_summary(tc.get("displayName") or tc.get("name") or "tool", tc.get("args"))})
        if text.strip():
            items.append({"id": rid, "ts": ts, "role": "assistant", "text": clip_msg(text, TEXT_CAP)})
    return items[-n:]


def _pi_text(content):
    """Text of a pi message: a string, or a list of blocks of which only the text ones are shown (thinking and images are not)."""
    if isinstance(content, str):
        return content
    return "\n".join((b.get("text") or "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")


def parse_pi(lines, n=60):
    """pi session file (JSONL). Entries form a tree through id/parentId: editing an earlier message starts a new branch in the same
    file. The conversation shown is the branch that ends at the NEWEST entry, walked back through its parents (the walk stops where
    a parent lies outside the lines given: a tail read). The system prompt row and model/thinking-level entries are not conversation."""
    entries, last = {}, None
    for raw in lines:
        try:
            d = json.loads(raw)
        except ValueError:
            continue
        if isinstance(d, dict) and d.get("id") and d.get("type") != "session":
            entries[d["id"]] = d
            last = d["id"]
    chain, seen = [], set()
    while last in entries and last not in seen:
        seen.add(last)
        chain.append(entries[last])
        last = entries[last].get("parentId")
    items = []
    for d in reversed(chain):
        rid, ts = d["id"], d.get("timestamp", "")
        if d.get("type") == "compaction":
            items.append({"id": rid, "ts": ts, "role": "note", "text": "context compacted"})
            continue
        m = d.get("message") if d.get("type") == "message" else None
        if not isinstance(m, dict):
            continue
        role, content = m.get("role"), m.get("content")
        if role == "user":
            it = _user_item(ts, rid, _pi_text(content))
            if it:
                items.append(it)
        elif role == "assistant":
            text = _pi_text(content)
            if text.strip():
                items.append({"id": rid, "ts": ts, "role": "assistant", "text": clip_msg(text, TEXT_CAP)})
            for k, b in enumerate(content if isinstance(content, list) else []):
                if isinstance(b, dict) and b.get("type") == "toolCall":
                    items.append({"id": f"{rid}:t{k}", "ts": ts, "role": "tool", "text": "⚙ " + tool_summary(b.get("name", "tool"), b.get("arguments"))})
        elif role == "toolResult":
            out = clean(_pi_text(content))
            items.append({"id": rid, "ts": ts, "role": "tool", "text": clip("↳ " + (out.splitlines()[0] if out else "(empty)"), TOOL_CAP)})
    return items[-n:]


def _qwen_parts(m):
    """The parts list of a qwen message ([] when it is not one)."""
    parts = m.get("parts") if isinstance(m, dict) else None
    return [p for p in parts or [] if isinstance(p, dict)]


def parse_qwen(lines, n=60):
    """Qwen Code session file (JSONL). Rows with type user|assistant are the conversation, in file order; the `system` rows
    (ui_telemetry and the snapshots, most of a file) are not. Text is the message's `parts[].text`; a part with a functionCall is one
    short tool line (shape taken from the Gemini API parts qwen uses, not yet captured live)."""
    items = []
    for raw in lines:
        try:
            d = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(d, dict) or not d.get("uuid") or d.get("type") not in ("user", "assistant"):
            continue
        rid, ts, parts = d["uuid"], d.get("timestamp", ""), _qwen_parts(d.get("message"))
        text = "\n".join(p["text"] for p in parts if isinstance(p.get("text"), str) and not p.get("thought"))
        if d["type"] == "user":
            it = _user_item(ts, rid, text) if text.strip() else None
            if it:
                items.append(it)
            continue
        for k, p in enumerate(parts):
            fc = p.get("functionCall")
            if isinstance(fc, dict):
                items.append({"id": f"{rid}:t{k}", "ts": ts, "role": "tool", "text": "⚙ " + tool_summary(fc.get("name", "tool"), fc.get("args"))})
        if text.strip():
            items.append({"id": rid, "ts": ts, "role": "assistant", "text": clip_msg(text, TEXT_CAP)})
    return items[-n:]


def _edit_diff(tool, inp):
    """An edit/write call of a view store (opencode: filePath + oldString/newString, or content) as a diff row like codex's apply_patch; else None."""
    if tool not in ("edit", "write") or not isinstance(inp, dict):
        return None
    path, old, new = inp.get("filePath"), inp.get("oldString"), inp.get("content" if tool == "write" else "newString")
    if not isinstance(path, str) or not isinstance(new, str):
        return None
    lines = [f"-{ln}" for ln in (old if isinstance(old, str) else "").splitlines()] + [f"+{ln}" for ln in new.splitlines()]
    return clip(clean(f"✎ {tool}  {path}\n" + "\n".join(lines)), PATCH_CAP)


def parse_view(lines, n=60):
    """A dash-owned engine VIEW file (engview.py: goose, crush, aider, vibe, opencode): one row per item
    {uuid, type: user|assistant|tool|result|note, timestamp, model, text} (+ "input" on tool rows, the arguments).
    tool = a tool call (text is the tool name), result = its output, note = an error."""
    items = []
    for raw in lines:
        try:
            d = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(d, dict) or not d.get("uuid") or d.get("type") not in ("user", "assistant", "tool", "result", "note") or not isinstance(d.get("text"), str):
            continue
        ts, text, kind = d.get("timestamp", ""), d["text"], d["type"]
        if kind == "user":
            it = _user_item(ts, d["uuid"], text) if text.strip() else None
            if it:
                items.append(it)
        elif kind == "assistant":
            if text.strip():
                items.append({"id": d["uuid"], "ts": ts, "role": "assistant", "text": clip_msg(text, TEXT_CAP)})
        elif kind == "tool":
            inp = d.get("input")
            diff = _edit_diff(text, inp)
            items.append({"id": d["uuid"], "ts": ts, "role": "tool", "text": diff or "⚙ " + tool_summary(text or "tool", inp if isinstance(inp, dict) else {})})
        elif kind == "result":
            out = clean(text)
            items.append({"id": d["uuid"], "ts": ts, "role": "tool", "text": clip("↳ " + (out.splitlines()[0] if out else "(empty)"), TOOL_CAP)})
        elif text.strip():
            items.append({"id": d["uuid"], "ts": ts, "role": "note", "text": clip(clean(text), TOOL_CAP * 2)})
    return items[-n:]


def rev_of(items):
    """Cheap change token: count + last id + last text length."""
    return (
        f"{len(items)}:{items[-1]['id'] if items else ''}:{len(items[-1]['text']) if items else 0}"
    )
