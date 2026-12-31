"""Fleet dashboard groups (parity gap 4): needs-input / ready-for-review / working / idle.
One pure function (`group_of`) and one builder (`build`) shared by the dash's /api/groups and /api/v1/groups. Reads only what the dash already holds
(chats as apiv1_chats builds them, the declared view, the cached stuck-prompt list): no ssh, tmux or ps in the request path. `A` is the dash module."""

import apiv1_chats

SCHEMA = 1
GROUPS = ("needs-input", "ready-for-review", "working", "idle")
# keep in step with cct/groups.py (the CLI's declared-only twin); the dash cannot import the cct package


def group_of(state, dv, prompted):
    """The group of one chat, or None for a chat that is not running (asleep, dead).
    state: apiv1_chats.chat_state; dv: the declared view ({} when none); prompted: an open dialog on its pane (`cct prompts`)."""
    if state in ("asleep", "dead"):
        return None
    if prompted:
        return "needs-input"  # a dialog stops the agent even while its spinner runs
    if state == "working":
        return "working"
    if state in ("waiting", "blocked"):
        return "needs-input"
    if (dv.get("state") or "") == "done" or ((dv.get("parsed") or {}).get("reviews")):
        return "ready-for-review"
    return "idle"


def build(A):
    """{"schema", "generated"-less body}: groups (every group present, each a list of rows) and counts. A row is a small slice of the chat."""
    chats, _hosts = apiv1_chats.build(A, True)
    declared = (A.state_payload().get("declared")) or {}
    prompted = {r.get("target") for r in (A.prompts_view().get("rows") or [])}
    out = {g: [] for g in GROUPS}
    for c in chats:
        n = c["name"]
        g = group_of(c["state"], declared.get(n) or {}, n in prompted)
        if g is None:
            continue
        row = {k: c[k] for k in ("name", "title", "host", "fleet", "state", "state_text", "task") if k in c}
        if c.get("ask"):
            row["ask"] = c["ask"]
        out[g].append(row)
    for rows in out.values():
        rows.sort(key=lambda r: r["name"])
    return {"schema": SCHEMA, "groups": out, "counts": {g: len(out[g]) for g in GROUPS}}
