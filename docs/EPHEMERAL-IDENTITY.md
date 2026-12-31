# Fork and short-lived worker attribution (#145)

The fork launcher already writes the fork's own mapping and passes its name as
CCT_SEND_ORIGIN through the shared launch path. A PTY holder initially still
has the face as its parent: starting a new session does not itself reparent a
process. After a face crash and tier-1 recovery, the original holder/engine has
been reparented, while the replacement face is a separate process. The engine's
terminal also differs from the tmux face's. The existing identity walk only
indexes pane processes/terminals, so losing inherited identity environment then
leaves no structural fork anchor. The sandbox regression kills the face and
observes the same engine reattach before sending. The filed historical alert
samples alone do not prove how each worker was launched.

## Design chosen before implementation

Use a mapped PTY engine as an additional, verified ancestry anchor. A holder
record is only a candidate index, never proof: its engine PID must be an actual
ancestor of the invoking process, with matching kernel start ticks. Query the
live face for that mapped session. Before accepting the reply, authenticate the
Unix socket server's kernel peer PID against the real tmux pane process tree,
including start ticks. The face must confirm the same mapping identity and engine
PID. A forged record, a socket served by an unrelated process, stale/recycled
PIDs, or an unavailable face cannot confer established provenance. Ordinary
pane ancestry retains precedence. Forks resolve to their own mapping, not their
parent. No shared-directory heuristic or secret env token confers this proof.

Add `cct send --as-worker-of <parent> <target> <message>` for local agent sends.
The parent must be mapped, live, and equal the identity derived from the caller's
actual process chain (including the verified PTY anchor). Cwd equality, an origin
claim, an environment PID, or merely naming a known parent is insufficient. A
worker must keep its parent chain alive; a fully reparented job cannot earn this
grade without a different registration mechanism.

The bus keeps `from: <parent>` and gains the additive provenance value
`worker-verified`. The pane receives `[from worker of <parent> (verified)]`.
Thus recipients can distinguish a verified worker from a direct parent send or
an uncorroborated claim. No per-worker persistent mapping is needed. Replays keep
the existing outbox's provenance and pane text. This initial local-only flag
refuses remote routes, human feeds, on-wake parking, explicit --from and disabled
pane attribution, instead of dropping worker semantics on those paths.

PTY socket authentication requires kernel peer PID credentials and process start
ticks (Linux). Where those are unavailable, no new PTY proof is awarded: existing
attribution still works as before, and the worker flag needs ordinary proven pane
ancestry or refuses. This is process provenance under cct's existing trust in its
managed session processes, not isolation from a hostile same-UID process able to
replace cct code or compromise a running parent.

Genuine unknown senders retain the existing sentinel, alert records, throttle and
notification behavior. There is no fleet allowlist or unknown-alert suppression.
