"""The assistant PROSE of a turn in progress, read from a pane capture, for the live bubble of the chat. Pure: no tmux, no files, no clock.

Only the LAST assistant block is looked at, and only when it is plain prose: a tool call, a tool result, a diff or a box is never part of the answer. When a row
is unclear it is dropped (a missing word is better than leaked tool output); a finished message arrives from the transcript anyway.
Engines with rules: claude, codex. An engine name PHRASES does not know is treated as claude by the callers, as PHRASES itself does."""

import re

_MARK = {"claude": "\u25cf ", "codex": "\u2022 "}  # column 0 only: tool output is indented under its own result row
_BOX_CHARS = "\u2502\u2503\u256d\u256e\u2570\u256f\u250c\u2510\u2514\u2518\u251c\u2524\u2500\u252c\u2534\u253c"
_TOOL = {
    "claude": re.compile(
        r"(?:[A-Z][A-Za-z]*(?:[ _][A-Z][A-Za-z]*)?|mcp__\S+)\("  # Bash(…), Web Search(…): no space before the paren
        r"|.*\(MCP\)"
        r"|.*\(ctrl\+[a-z] to "  # a collapsed summary: "Read 2 files (ctrl+o to expand)"
        r"|(?:Read|Reading|Searched|Searching|Listed|Listing|Ran|Running|Calling|Called)\b.*\b\d+\b"
        r"|(?:Agent|Background command|Task) \""
        r"|.*\u2026$"  # a progress line
    ),
    "codex": re.compile(
        r"(?:Ran |Running |Explored$|Exploring$|Updated Plan|Called |Calling |Waited for|Waiting for|Viewed Image|Spawned |Searched |Interacted with"
        r"|Messages to be submitted|Queued follow-up|Edited \d+ files|(?:Edited|Added|Deleted|Proposed Change|Applied) .*\(\+\d+ -\d+\))"
    ),
}
_RESULT = ("\u23bf", "\u2514 ")  # claude "⎿", codex "└ ": a block that has one is a tool block
_DIFF_ROW = re.compile(r"\s+\d+ [+-]")  # "    12 +x": a diff under a header the terminal wrapped, so the header alone does not say it is a tool
_WRAP_MIN = 60  # a row this long, followed by a row that starts lower-case, was wrapped by the terminal


def has_rules(engine):
    return engine in _MARK


def prose_of(text, engine, prompt, is_spinner):
    """-> the prose of the assistant block in progress, "" when there is none (or it is not clearly prose). `prompt` is the engine's composer glyph, `is_spinner(row)` says
    whether a row is the live turn row."""
    mark, tool = _MARK[engine], _TOOL[engine]
    rows = [r.rstrip() for r in (text or "").splitlines()]
    start = next((i for i in range(len(rows) - 1, -1, -1) if rows[i].startswith(mark) and not is_spinner(rows[i])), None)
    if start is None:
        return ""
    head = rows[start][len(mark):].strip()
    if tool.match(head):
        return ""
    body, end = [], len(rows)
    for i in range(start + 1, len(rows)):
        r = rows[i]
        if r and not r.startswith("  "):  # column 0: the block is over
            end = i
            break
        s = r.lstrip()
        if s.startswith(_RESULT):
            return ""
        if _DIFF_ROW.match(r):
            return ""
        body.append(r)
    # A message typed AFTER this block (a prompt row above the composer, which is the last prompt row) means the block belongs to an earlier turn.
    if len([r for r in rows[end:] if r.startswith(prompt)]) > 1:
        return ""
    out, prev = [head], rows[start]
    for r in body:
        s = r[2:]
        if s.lstrip().startswith(tuple(_BOX_CHARS)):
            prev = ""
            continue
        if len(prev) >= _WRAP_MIN and s[:1].islower():
            out[-1] += " " + s
        else:
            out.append(s)
        prev = r
    return "\n".join(out).strip()
