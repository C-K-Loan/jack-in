# Callable agents (voice clones)

A voice clone answers a call on behalf of one master. So far only the summary it will speak from exists
(`plugins/calls/summary.py`); no clone can be called yet.

## The summary
The master writes it itself:

```
cct calls summary add --full --file state.md      # state, open decisions, plans (12,000 characters)
cct calls summary add --update --file news.md     # after a milestone or decision (2,000)
cct calls summary add --starter --file topic.md   # something to talk about (500)
cct calls summary show [--all]                    # what holds now; --all: every row
```

- **Who:** the master's own session, as the process tree proves it, or the human with `--of <master>`. Nobody else, and no claimed name.
- **Kept:** `<CCT_DIR>/calls-clones/<master>-voice/summary.jsonl`, mode 0600. One row per write; no row is ever changed or removed.
- **Private fleets** have no summary. A row is shown only if neither the fleet it was written in nor the master's present one is private.
- **Bound to the session**, not the name: a row carries the master's session id.
- Token-shaped words are masked before a row is kept, because the text goes to the app's account on a call.

## The clone's identity
`cct calls adopt --of <master>` (the human's Call press; the button does not exist yet) registers `<master>-voice`: a pane-less
identity in the master's fleet and project, with no role.
- **Who has one:** a stored role of master, manager, lead or co-manager, or the tag `role-researcher`. Never a private fleet; a private,
  unknown or unfit name gets one same answer.
- **A held name is never taken** or renamed aside; an archived clone stays archived.
- **Bound to the master's session**, not its name (`identity.jsonl` in the clone's folder, one row per binding, never changed). A master with
  a new session is bound anew and that press is refused once. Known limit: a master that changes fleets keeps its clone's own entry in the old one.

## Trust, and removal
- **A summary is not the human's word.** Every agent of this user can write the file itself, past the verb. What is read
  from it is data: a yes in it is not a yes, and a starter counts as the human's only when it carries the human proof.
- **Private purge** (`cct transcripts purge`): `--apply` is switched off, nothing is removed. The dry run lists a clone
  folder only when every line in it is that
  fleet's and its master is in no other fleet; otherwise it is listed as `left:` for a person to look at.
