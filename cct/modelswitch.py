"""`cct model <name|host:name> <model-id>`: switch a LIVE claude session's model for its next turn.

It types ONLY `/model <id>` into the pane, UNSTAMPED (the normal `[from ...]` stamp would make the
line an ordinary message, not a slash command), and that is why it is a verb of its own and not a
flag on `send`: the id is checked against a FIXED allowlist, so it can never become a general way
to type unstamped text, and the human origin is required, so an agent cannot change another
agent's (or its own) model. The line is delivered by the ordinary `messaging.send` (settle wait,
journal, bus row attributed to the sender), and a remote target rides ONE guarded ssh hop.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import sys
import time
from typing import TYPE_CHECKING, Any

from . import mapping, messaging, modelpill, names, prompts, remote
from .display import human_labels, human_name
from .errors import (
    EXIT_BLOCKED,
    EXIT_FAILED,
    EXIT_OK,
    EXIT_UNCONFIRMED,
    EXIT_USAGE,
    CctError,
    usage,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import IO

    from .config import Config
    from .resolve import World

# The models a human may pick (the dashboard's menu offers the same four). A fixed list on
# purpose: a new model is a one-line change HERE, reviewed, never a free-text argument.
MODELS = ("claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5")
LABELS = {
    "claude-fable-5-2": "Fable 5.2",
    "claude-opus-5-5": "Opus 5.5",
    "claude-sonnet-5-5": "Sonnet 5.5",
    "claude-haiku-5-5": "Haiku 5.5",
}  # how claude's own confirmation dialog names them
SETTLE_S = 4.0  # how long we watch the pane for claude's answer after typing /model
FEATURE = "model-switch"  # `cct --version --json` features: a caller may rely on this verb
USAGE = (
    "cct: usage: cct model [--from <session>[@host]] [--why <text>] <name|host:name> <model-id>\n"
    "       cct model --log [<name>] [--json]   (the audit log of every switch)"
)
AUDIT_OP = "model-switch"  # the journal annotation op of one audited switch
WHY_MAX = 200  # chars of --why kept in the audit row


def parse(argv: list[str]) -> tuple[str, str, str, str]:
    """(from_override, target, model id, why) of the words after `model`; else a usage error."""
    origin, why, rest, i = "", "", [], 0
    while i < len(argv):
        a = argv[i]
        if a == "--":
            rest += argv[i + 1 :]
            break
        if a == "--from":
            if i + 1 >= len(argv):
                raise usage("cct model: --from needs a value")
            origin, i = argv[i + 1], i + 2
        elif a == "--why":
            if i + 1 >= len(argv):
                raise usage("cct model: --why needs a value")
            why, i = " ".join(argv[i + 1].split()), i + 2
            if len(why) > WHY_MAX:
                raise usage(f"cct model: --why is at most {WHY_MAX} characters")
        elif a.startswith("-"):
            raise usage(f"cct model: unknown flag '{a}'")
        else:
            rest.append(a)
            i += 1
    if len(rest) != 2:  # exactly <target> <model-id>
        raise usage(USAGE)
    if rest[1] not in MODELS:
        raise usage(f"cct model: '{rest[1]}' is not one of: {', '.join(MODELS)}")
    return origin, rest[0], rest[1], why


class _Verdict(str):
    """The human check's refusal text, carrying the PROOF and EVIDENCE the verdict used.

    A str subclass so every caller, seam and test keeps seeing (and patching with) a plain
    string; only the audit writers ask for what it carries (``isolation._proof_used`` /
    ``isolation._evidence_used``).
    """

    __slots__ = ("evidence", "proof")
    proof: str  # the proof kind this verdict used; assigned by _not_human below
    evidence: dict[str, Any]  # the measured evidence behind the verdict (audit rows)


def _not_human(cfg: Config, world: World | None, dash_proof: str | None = None) -> str:
    """Why this process is NOT the human ('' when it is): the one shared human check's refusal.

    Unchanged seam (the tests patch this name, in both spellings, ``isolation._not_human`` and
    here, and existing 2-argument patches keep working: the callers pass ``dash_proof`` only
    for the two verbs that carry the narrow dash exception); the verdict itself comes from
    :func:`_human_gate` below, and the returned string carries the PROOF and the EVIDENCE the
    verdict used for the audit rows.
    """
    who, proof, evidence = _human_gate(cfg, world, dash_proof)
    v = _Verdict(who)
    v.proof, v.evidence = proof, evidence
    return v


# The proof kinds an audit row can record (isolation._proof_used reads the carried one):
PROOF_LEGACY = "legacy"  # the legacy gate graded and REFUSED: no proof existed
PROOF_LEGACY_BARE = "legacy-bare"  # the legacy gate ALLOWED: a server-free /proc ancestry
PROOF_DASH = "dash"  # the dash's own authenticated request: the NARROW exception's proof

DASH_PROOF_FLAG = "--dash-proof"  # a BARE flag: the one-time token itself rides STDIN, never argv


def take_dash_proof(argv: list[str]) -> tuple[str | None, list[str]]:
    """``(token|None, argv without the flag)`` for the two verbs that carry the exception.

    ``--dash-proof`` is stripped only BEFORE any ``--`` terminator (after it the word is a
    positional) and the one-time token line is read from stdin. The flag is the ONLY
    dash-facing knob of the two verbs that carry the exception (answer,
    model); stdin is the one channel a sibling process cannot read, so the token value never
    appears in the environment or in /proc/<pid>/cmdline. A caller that never passes the flag
    never has stdin touched (a person at a terminal keeps their keyboard).
    """
    for i, word in enumerate(argv):
        if word == "--":
            return None, argv
        if word == DASH_PROOF_FLAG:
            try:
                token = sys.stdin.readline().strip()
            except (OSError, ValueError):
                token = ""
            return token or None, argv[:i] + argv[i + 1 :]
    return None, argv


# THE BARE HUMAN'S LAUNCHER, as an exact rule (the lanes r1 tightening): a bare verdict needs
# an ancestor that is a LOGIN or a TERMINAL — the process that allocated the caller's pty:
# an ssh login (sshd), a console login (login, any *getty), or a terminal emulator (anything
# with "terminal" in its comm — gnome-terminal-server on this box — plus the emulators whose
# executable names do not contain it). A same-uid process CAN name itself any of these
# (prctl, or a renamed binary), so this rung raises the bar against the helper that allocates
# its own pty and grabs a controlling terminal on it; it is not a proof, and the KNOWN LIMIT
# (a same-uid process that forges the whole shape) is closed only by the strict root proof.
LOGIN_OR_TERMINAL_COMMS = (
    "sshd",
    "sshd-session",
    "login",
    "xterm",
    "konsole",
    "kitty",
    "alacritty",
    "wezterm",
    "foot",
    "tilix",
)


def _is_login_or_terminal(comm: str) -> bool:
    """Is ``comm`` one of the login/terminal ancestors the bare human's chain holds?"""
    return comm in LOGIN_OR_TERMINAL_COMMS or comm.endswith("getty") or "terminal" in comm


def _proc_mounted() -> bool:
    """Is /proc mounted? The gate is /proc-anchored end to end.

    A host without it (macOS) gets a REFUSAL, never a bare verdict read off the ps fallbacks
    (their comm spellings cannot be verified from this Linux box — the macOS shape in
    particular; fail closed and say so, docs/ISOLATION.md).
    """
    return os.path.exists("/proc/self")


def _agent_names(cfg: Config) -> set[str]:
    """The registered agent names, from cct's own registry — or '' on any read failure.

    EVIDENCE-ONLY input (see _human_gate): a registry that cannot be read yields no names,
    which can only mark a session as NOT an agent's — a weaker refusal message, never a
    different verdict.
    """
    try:
        from . import dbmappings

        return set(dbmappings.names(cfg))
    except Exception:  # noqa: BLE001 - the classification must never fail the gate
        return set()


def _server_started(cfg: Config, server_pid: int) -> dict[str, Any]:
    """How the tmux server ``server_pid`` itself came to be, from /proc — or ``{}``.

    The requested signal — an agent-started server holds the agent pane it was started
    from in its OWN ancestry — is measurable only in a narrow window: tmux DAEMONIZES its
    server (the client forks it and exits at once) and the orphan is adopted by init or the
    session subreaper, so MEASURED on this host a server's parent is pid 1 within
    milliseconds and the starter's pane is gone from /proc. This walk records the rare
    surviving shape (another tmux server in the server's ancestry, whose pane child's
    session — looked up on THAT server's own /proc-derived socket — names who started it:
    a registered agent's session = an agent pane, so the server is agent-started). The
    ALWAYS-measurable classification — the caller's session against the registry — is
    recorded by the caller, not here; the fleet socket cct uses is deliberately NOT a
    recorded signal (env-derived, and the row must stay byte-identical under every
    environment override). Nothing here can flip a verdict: the refusal under every
    server was decided before this runs.
    """
    from .lifecycle import (
        TMUX_SERVER_COMM,
        _ancestor_parents,
        _proc_comm,
        pane_table_on,
        tmux_server_socket,
    )

    parents = _ancestor_parents(server_pid)
    if not parents or server_pid not in parents:
        return {}
    prev, pid, seen = 0, parents[server_pid][0], set()
    while pid > 1 and pid not in seen:
        seen.add(pid)
        if _proc_comm(pid) == TMUX_SERVER_COMM:  # EXACT: the tmux CLIENT's comm is "tmux"
            out: dict[str, Any] = {"from_server_pid": pid}
            fsock = tmux_server_socket(pid)
            if fsock and prev:
                _tty, by_pid, _err = pane_table_on(cfg, fsock)
                sess = by_pid.get(prev, "")
                if sess:
                    out["from_session"] = sess
                    out["from_agent_pane"] = sess in _agent_names(cfg)
            return out
        prev = pid
        pid = parents.get(pid, (0, ""))[0]
    return {}


def _bare_verdict(
    cfg: Config,
    parents: dict[int, tuple[int, str]],
    chain: list[dict[str, Any]],
    launcher: str,
    dash_proof: str | None = None,
) -> tuple[str, str, dict[str, Any]]:
    """``(why-not-human, proof, evidence)`` for a chain walked with NO tmux server in it.

    TIGHTENED (the lanes r1 review): the walk alone no longer passes — `setsid -f`, a double
    fork, `systemd-run --user` and cron all shed tmux and used to read as the human. The EXACT
    RULE for a local bare allow: the caller's own /proc stat tty_nr is non-zero (a controlling
    terminal: the setsid/systemd-run/cron shapes have none) AND the walk found a LOGIN or
    TERMINAL ancestor (the process that allocated that pty: sshd, a login, a *getty or a
    terminal emulator — a helper that allocates its OWN pty has itself there instead, and a
    chain that ends at the user systemd manager with nothing in between is the dash's and the
    transient unit's shape, refused). A relayed hop (CCT_ROUTED) keeps its own positive
    evidence and is EXEMPT from the ctty rule (a relay runs over pipes): THE ROOT-PARENT
    RULE — the sshd ancestor counts only when its OWN direct parent is the root-owned sshd
    (uid 0 from /proc/<pid>/status). comm and the exe basename are both attacker-chosen (a
    same-uid agent can exec a binary it NAMED sshd itself); uid is not, and only root can
    make a root-owned parent. A user-owned "sshd" with no root sshd above it is refused.
    The ssh-to-self KNOWN LIMIT stays documented (as does sudo NOPASSWD:ALL, which can make
    root processes on demand); only the strict root proof closes both.
    """
    from . import humanproof, provenance

    # THE NARROW DASH EXCEPTION (cct-master decision, #1357): answer/model only, and the
    # token cannot lift the marker or pane refusals (those fired before this function was
    # reached) — it only opens the bare path the dash's subprocess shape lands in. Strict
    # mode has no exception: the root proof is the only way in there.
    if dash_proof is not None and not humanproof.strict():
        from . import dashproof

        if dashproof.verify_and_consume(cfg, dash_proof):
            return "", PROOF_DASH, {"verdict": "dash"}
        # a bad, replayed or expired token falls through to the normal refusals below
    if cfg.env.get("CCT_ROUTED"):
        ssh_parents = {p: pp for p, (pp, _tty) in parents.items()}
        sshd = provenance._ancestor_sshd(ssh_parents, os.getpid())  # noqa: SLF001
        # THE ROOT-PARENT RULE (Sonnet review, 2026-12-21): an sshd-shaped ancestor alone
        # proves NOTHING — comm and the exe basename are both chosen by whoever exec'd the
        # binary, and a same-uid agent can exec a copy it NAMED sshd itself, with its own
        # shell as the parent. The one thing it cannot paint on is UID: the shape of a real
        # ssh hop is the user-side sshd child whose DIRECT parent is the root-owned
        # privileged sshd (uid 0, /proc/<pid>/status — world-readable), and only root can
        # manufacture a root-owned parent. An unreadable uid (-1) is not 0: refused, fail
        # closed. Residual: sudo NOPASSWD:ALL can make root processes on demand — only the
        # strict root proof (cct/humanproof.py) closes that.
        sshd_parent = ssh_parents.get(sshd, 0)
        if not provenance.under_root_sshd(ssh_parents, sshd):
            return (
                "a relayed switch must arrive over ssh — an sshd in the parent chain whose"
                " own parent is the ROOT sshd (uid 0, the privileged monitor) — and this one"
                " did not: a process that merely named itself sshd is not that hop. Run this"
                " from your own terminal, or as `sudo -k cct-human-proof cct <the same"
                " arguments>` once root installs it",
                PROOF_LEGACY,
                {
                    "verdict": "routed-no-sshd" if not sshd else "routed-sshd-unproven",
                    "sshd": sshd,
                    "sshd_parent": sshd_parent,
                    "chain": chain,
                },
            )
        return (
            "",
            PROOF_LEGACY_BARE,
            {
                "verdict": "bare",
                "routed": True,
                "sshd": sshd,
                "sshd_parent": sshd_parent,
                "chain": chain,
            },
        )
    tty = parents.get(os.getpid(), (0, ""))[1]  # the CALLER's own controlling terminal
    if tty in ("", "?"):
        return (
            "no controlling terminal: the bare shape without one is the setsid/double-fork,"
            " systemd-run and cron shape, not a person at a shell. Run this from your own"
            " terminal, or as `sudo -k cct-human-proof cct <the same arguments>` once root"
            " installs it",
            PROOF_LEGACY,
            {"verdict": "no-ctty", "chain": chain},
        )
    if not launcher:
        return (
            "a controlling terminal but no login or terminal process in the parent chain"
            " (the ssh login or terminal emulator that allocated it): a pty a helper"
            " allocated for itself is not a person's terminal. Run this from your own"
            " terminal, or as `sudo -k cct-human-proof cct <the same arguments>` once root"
            " installs it",
            PROOF_LEGACY,
            {"verdict": "no-login-terminal", "tty": tty, "chain": chain},
        )
    return "", PROOF_LEGACY_BARE, {"verdict": "bare", "tty": tty, "via": launcher, "chain": chain}


def _human_gate(
    cfg: Config, world: World | None, dash_proof: str | None = None
) -> tuple[str, str, dict[str, Any]]:
    """``(why-not-human, proof, evidence)``: the LEGACY human check, fail-closed (P1 2026-12-21).

    Ignores --from and CCT_SEND_ORIGIN (anyone can write those), and THE ENVIRONMENT ENTIRELY
    as a source of humanness: TMUX, TMUX_PANE, TMUX_TMPDIR and CCT_TMUX_SOCKET are all
    caller-settable, and a gate that reads any of them can be pointed at a socket that says
    whatever the caller likes. The verdict comes from the KERNEL instead — the caller's own
    /proc parent chain, the one thing a same-uid process cannot choose:

    * an agent-runtime marker in the environment -> refused (a refusal rung; env can only hurt
      the forger, never prove it human);
    * the chain walked, and it holds a TMUX SERVER (identified by the kernel's name for the
      process, corroborated by the socket its own file descriptors serve): the caller runs
      inside a tmux PANE of that server — whoever owns it (the fleet's server, a sandbox
      server, or a server the caller started itself two commands ago: a same-uid process can
      start one, so server OWNERSHIP can never prove humanness) — and is NEVER proven human
      by the legacy gate. The server's socket is read from /proc (its fds against
      /proc/net/unix), never from the environment, and a server that does not answer changes
      nothing: the refusal stands, the evidence records why;
    * the chain walked to init with NO tmux server anywhere in it: the TIGHTENED bare rule
      (_bare_verdict) — a LOCAL bare allow needs a controlling terminal (the caller's own
      /proc stat tty_nr) AND a login/terminal ancestor (the process that allocated that
      pty: sshd, a login, a *getty, a terminal emulator). The shed shapes — `setsid -f`, a
      double fork, `systemd-run --user`, cron — and the systemd `--user`-child shapes (no
      tty) are now REFUSED, with ONE narrow exception (a cct-master decision): `cct answer`
      and `cct model` pass with a one-time token the dash minted IN-PROCESS for an
      AUTHENTICATED request (cct/dashproof.py; stdin-borne, TTL-bounded, consumed on use —
      see _bare_verdict). A human at a terminal (gnome-terminal, an ssh login) passes, and a
      relayed hop (CCT_ROUTED + an sshd ancestor) keeps its own
      rule, exempt from the ctty requirement (a relay runs over pipes). RESIDUAL, the
      documented legacy KNOWN LIMIT: a same-uid process that forges the whole shape (its
      own pty plus a comm named like a terminal) is indistinguishable by /proc alone; the
      strict root proof (cct/humanproof.py) is the only thing that closes it;
    * the chain CANNOT be walked -> undecidable -> refused;
    * a hop relayed from another host (CCT_ROUTED) must additionally carry a REAL ssh hop
      in its ancestry: an sshd ancestor whose OWN parent is the root-owned sshd (uid 0,
      /proc/<pid>/status). An sshd NAME alone proves nothing — comm and the exe basename
      are chosen by whoever exec'd the binary, so a same-uid agent can plant an ancestor
      it named sshd itself; uid it cannot paint on, and only root makes a root-owned
      parent. KNOWN LIMIT: a same-uid agent can ssh to a host itself (or hold sudo
      NOPASSWD:ALL and make root processes), just as it could `tmux send-keys` — only the
      strict root proof closes that.

    EVIDENCE (what the audit row records, per the gate's contract): the verdict's name, the
    ancestry chain walked (pid + comm, nearest first, bounded, the matched server always the
    last entry), and for a pane refusal the server's pid, socket and the session the caller
    sits in — plus how the gate told that server apart: whether the caller's session is a
    registered agent's (cct's own registry), and, in the rare shape where tmux's
    daemonization did not orphan the server first, what the server's own ancestry shows
    about who started it. For a relayed hop the row also names the sshd ancestor and the
    root-owned parent the routed rule matched. The fleet socket is deliberately NOT recorded
    (env-derived).
    ALL of it is recorded AFTER the refusal was decided:
    no classification here can turn a refusal into a pass, so a forged environment can at
    worst lie about a label in the row, never about the verdict.
    """
    from .lifecycle import (
        _ancestor_parents,
        _proc_comm,
        agent_runtime_env,
        is_tmux_server_comm,
        pane_table_on,
        tmux_server_socket,
    )

    del world  # the seam keeps the (cfg, world) shape; the verdict reads no World, no env socket
    if not _proc_mounted():
        return (
            "no /proc on this host: the human check's evidence is /proc-anchored, and without"
            " it the verdict is undecidable — never proven human. Run this from your own"
            " terminal, or as `sudo -k cct-human-proof cct <the same arguments>` once root"
            " installs it",
            PROOF_LEGACY,
            {"verdict": "no-proc"},
        )
    if agent_runtime_env(cfg.env):
        return (
            "an agent runtime marker is in the environment",
            PROOF_LEGACY,
            {"verdict": "agent-marker"},
        )
    parents = _ancestor_parents(os.getpid())
    if not parents:
        return (
            "the process tree could not be walked and undecidable is never proven human — run"
            " this from your own terminal, or as `sudo -k cct-human-proof cct <the same"
            " arguments>` once root installs it",
            PROOF_LEGACY,
            {"verdict": "unknown"},
        )
    chain: list[dict[str, Any]] = []  # nearest-first, bounded for the audit row
    server_pid, pane_pid, pid, seen = 0, 0, os.getpid(), set()
    prev = 0  # the pid last seen below the server: the pane child, remembered by the walk itself
    launcher = ""  # the nearest login/terminal ancestor: the process that allocated the pty
    while pid > 1 and pid not in seen:
        seen.add(pid)  # a cycle cannot happen in a pid tree, but a corrupt table must not hang us
        comm = _proc_comm(pid)
        if not launcher and _is_login_or_terminal(comm):
            launcher = comm  # tracked in the walk, not the capped chain: depth-independent
        if len(chain) < 12:
            chain.append({"pid": pid, "comm": comm})
        if is_tmux_server_comm(comm):
            server_pid = pid
            pane_pid = (
                prev  # never read back out of the capped chain (deep chains would misattribute)
            )
            chain.append(
                {"pid": pid, "comm": comm, "server": True}
            )  # past the cap: the row must name its server
            break  # the NEAREST server decides; what is above it is irrelevant
        prev = pid
        pid = parents.get(pid, (0, ""))[0]
    if server_pid:
        socket = tmux_server_socket(server_pid)
        session, socket_err = "", ""
        if socket:
            _tty, by_pid, terr = pane_table_on(cfg, socket)
            session = "" if terr else by_pid.get(pane_pid, "")
            socket_err = terr
        # HOW THE GATE TELLS THE SERVERS APART (all of it EVIDENCE-ONLY — the refusal below
        # stands under EVERY server, so none of this can flip a verdict): the caller's own
        # session against cct's registry (a registered agent's session names the caller) and
        # the server's own ancestry for the rare shape where the starter's pane is still there (tmux
        # daemonizes its server — the client forks it and exits at once — so MEASURED the
        # orphan's parent is pid 1 and the starter's pane is gone from /proc within
        # milliseconds; the walk records it only when it survives).
        agent_session = bool(session) and session in _agent_names(cfg)
        started = _server_started(cfg, server_pid)
        why = (
            f"this process runs inside a tmux pane (server pid {server_pid}"
            + (f", socket {socket}" if socket else ", socket unreadable")
            + (f", session '{session}'" if session else "")
            + (" — a registered agent's session" if agent_session else "")
            + ") — a caller under ANY tmux server is never proven human: the human's legacy"
            " shape is a parent chain with no tmux server in it. Run this from your own"
            " terminal, or as `sudo -k cct-human-proof cct <the same arguments>` once root"
            " installs it"
        )
        return (
            why,
            PROOF_LEGACY,
            {
                "verdict": "agent-pane",
                "server_pid": server_pid,
                "socket": socket,
                "session": session,
                **({"session_agent": agent_session} if session else {}),
                **({"socket_err": socket_err} if socket_err else {}),
                **({"server_started": started} if started else {}),
                "chain": chain,
            },
        )
    # chain exhausted with NO tmux server in it: the TIGHTENED bare rule (see _bare_verdict)
    return _bare_verdict(cfg, parents, chain, launcher, dash_proof)


def _audit(
    cfg: Config, world: World, who: str, target: str, to_model: str, why: str, rc: int
) -> None:
    """Append ONE witness-only journal row for a switch a human did. Never raises, never blocks it.

    The row rides the hash-chained identity journal (`cct verify` covers it). It is written on THIS
    host for a local target; a relayed switch is audited by the far host's own run. `frm` is best
    effort: the model on record (a switch records it), else the last audited switch, else "". A
    journal that cannot be written loses the row, never the switch.
    """
    from . import journal

    if not journal.enabled(cfg):
        return
    try:
        prior = [e["to"] for e in rows(cfg, target) if e.get("rc") == EXIT_OK]
        launched = (world.mapping(target) or {}).get("model") or ""
        journal.append_annotation(
            cfg,
            AUDIT_OP,
            "",
            who=who,
            agent=target,
            frm=launched or (prior[-1] if prior else ""),
            to=to_model,
            why=why,
            rc=rc,
            at=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        )
    except Exception as exc:  # noqa: BLE001 - an audit failure must not undo a done switch
        print(f"cct model: audit row not written: {exc}", file=sys.stderr)


def rows(cfg: Config, agent: str = "") -> list[dict[str, Any]]:
    """The audited switches, oldest first; `agent` keeps one session's."""
    from . import journal

    return [
        e
        for e in journal.read_events(cfg)
        if e.get("op") == AUDIT_OP and (not agent or e.get("agent") == agent)
    ]


def log(cfg: Config, argv: list[str], out: IO[str] | None = None) -> int:
    """`cct model --log [<name>] [--json]`: print the audit log, one switch per line."""
    out = sys.stdout if out is None else out
    as_json, names_ = False, []  # type: bool, list[str]
    for a in argv:
        if a == "--log":
            continue
        if a == "--json":
            as_json = True
        elif a.startswith("-") or len(names_) >= 1:
            raise usage(USAGE)
        else:
            names_.append(a)
    found = rows(cfg, names_[0] if names_ else "")
    if as_json:
        out.write(json.dumps(found) + "\n")
        return EXIT_OK
    for e in found:
        frm = LABELS.get(e.get("frm") or "", e.get("frm") or "?")
        to = LABELS.get(e["to"], e["to"])
        why = f' "{e["why"]}"' if e.get("why") else ""
        open_ = "" if e.get("rc") == EXIT_OK else "  (typed, not confirmed)"
        out.write(f"{e.get('at', '?')}  {e['who']}  {e['agent']}  {frm} -> {to}{why}{open_}\n")
    if not found:
        out.write("cct model: no switch recorded yet\n")
    return EXIT_OK


def run(
    cfg: Config,
    world: World,
    argv: list[str],
    route: Callable[[Config, World, str], tuple[str, bool]] | None = None,
) -> int:
    """The verb. Refuses BEFORE anything is typed: bad id, not the human, not a live claude.

    `route` is the shared bare-name -> host:name resolver `cct send` uses (the central DB): a name
    this host does not know but a peer has goes there, after the human-only check above.
    """
    dash_proof, argv = take_dash_proof(argv)  # the NARROW dash exception's one-time token (stdin)
    if "--log" in argv:  # read-only: the audit log, open to anyone who can run cct
        return log(cfg, argv)
    origin, target, model, why = parse(argv)
    from . import isolation

    refusal = isolation.not_human_typed(cfg, dash_proof)
    if refusal:
        raise CctError(f"cct model: refused: {refusal}", EXIT_BLOCKED)
    # --from / CCT_SEND_ORIGIN are only the bus/display LABEL here, never the authorization: any
    # agent can type `--from <human>`. The label is the human's whatever was claimed.
    origin = origin if origin.partition("@")[0] in human_labels(cfg) else human_name(cfg)
    src = origin
    if target.startswith("-") or any(c in target for c in " \t\n"):
        raise usage(f"cct model: bad target '{target}'")
    parsed = remote.parse_addr(cfg, target)
    if not parsed and route:
        names.validate_name(target, what="model target")
        routed, went = route(cfg, world, target)
        if went:
            parsed = remote.parse_addr(cfg, routed)
    if parsed:  # host:name: one guarded ssh hop; the far side re-checks everything
        names.validate_name(parsed[1], what="remote session name")
        return remote.model_switch(
            cfg,
            parsed[0],
            parsed[1],
            model,
            src if "@" in src else f"{src}@{cfg.host_label}",
            why,
        )
    names.validate_name(target, what="model target")
    if not world.has_live(target):
        raise CctError(
            f"cct model: '{target}' is not running; a model switch needs a live session "
            "(nothing was started or typed)",
            EXIT_FAILED,
        )
    engine = (world.mapping(target) or {}).get("engine") or "claude"
    if engine != "claude":
        raise CctError(
            f"cct model: '{target}' runs {engine}; only claude sessions switch model this way",
            EXIT_USAGE,
        )
    print(f"cct model: {target} -> {model} (takes effect from its next turn)", file=sys.stderr)
    # A slash command starts no turn, so send's verify window can only run out: with the default
    # 8 s x 3 attempts `cct model` sat ~25 s before saying "typed, unconfirmed". The retries are
    # verify-only (Enter is never re-sent), so one short window loses nothing; _settle() reads
    # the real verdict from the pane. An operator's smaller budget still wins.
    quick = dataclasses.replace(
        cfg, send_verify_timeout=min(cfg.send_verify_timeout, 2.0), send_max_attempts=1
    )
    rc = messaging.send(
        quick, world, target, f"/model {model}", from_override=origin, attribute=False
    )
    if rc not in (EXIT_OK, EXIT_UNCONFIRMED):  # not typed: nothing to confirm
        return rc

    # A slash command starts no turn, so `send` can only say "typed, unconfirmed" (rc 5): the
    # honest verdict comes from the pane. With history, claude asks "Switch model?" and waits.
    rc = _settle(cfg, world, target, model)
    _audit(cfg, world, human_name(cfg), target, model, why, rc)
    if rc != EXIT_OK:
        print(
            f"cct model: typed into '{target}', but claude did not confirm it (mid-turn, it waits"
            " for the turn to end). Nothing was recorded: a restart keeps the old model. Look with"
            f" `cct peek {target}`, and run this again when the agent is idle.",
            file=sys.stderr,
        )
        return rc
    _record(cfg, target, model)
    world.tmux.set_option(target, "@model", modelpill.short("claude", model))  # the footer
    return rc


def _settle_s(cfg: Config) -> float:
    """SETTLE_S, overridable by CCT_MODEL_SETTLE_S (tests: no wait for a dialog never coming)."""
    try:
        return float(cfg.env.get("CCT_MODEL_SETTLE_S", SETTLE_S))
    except ValueError:
        return SETTLE_S


def _applied(pane: str, model: str) -> bool:
    """Does claude's own "Set model to X" stand under the LAST `/model <id>` we typed?"""
    rows = prompts.screen_rows("claude", pane)
    typed = [i for i, r in enumerate(rows) if f"/model {model}" in r]
    named = "|".join(map(re.escape, (LABELS[model], model)))
    said = re.compile(rf"[\s⎿]*Set model to (?:{named})(?![\w.])")
    return bool(typed) and any(said.match(r) for r in rows[typed[-1] + 1 :])


def _settle(cfg: Config, world: World, target: str, model: str) -> int:
    """Answer claude's dialog for THIS model; 0 once the switch is applied, 5 when nothing shows it.

    A key is pressed only on the dialog as claude draws it (`prompts.model_switch_target`): Enter
    when it names the model we typed, Escape when it names another one. Its words anywhere else on
    the pane are text, and a key sent there would hit the agent's turn or its input line.
    """
    end = time.monotonic() + _settle_s(cfg)
    confirmed = False
    while True:
        pane = world.tmux.capture_pane(target)
        asked = prompts.model_switch_target(pane)
        if _applied(pane, model) or (confirmed and asked is None):
            return EXIT_OK
        if asked == LABELS[model] and not confirmed:
            world.tmux.send_enter(target)
            confirmed = True
            end = time.monotonic() + _settle_s(cfg)
        elif asked is not None and not confirmed:
            world.tmux.send_key(target, "Escape")
            raise CctError(
                f"cct model: '{target}' asked to switch to a different model than "
                f"{LABELS[model]}; cancelled it (nothing changed)",
                EXIT_FAILED,
            )
        if time.monotonic() >= end:
            return EXIT_UNCONFIRMED
        time.sleep(0.3)


def _record(cfg: Config, target: str, model: str) -> None:
    """Write the new model into the mapping: a restart, revive or account switch passes it on."""
    try:
        mapping.set_fields(cfg, target, model=model)
    except (CctError, OSError) as exc:
        print(
            f"cct model: '{target}' runs {model} now, but that was NOT recorded ({exc}): its next"
            " restart goes back to the old model",
            file=sys.stderr,
        )
