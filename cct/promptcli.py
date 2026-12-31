"""`cct prompts` and `cct answer`: find the agents waiting on input, answer them as the human.

`prompts` is read-only and open to anyone (an agent can already `peek`). `answer` presses keys in
another session's pane, so it is HUMAN-ONLY by the same measured test as `cct model` (positive
bareness of the process tree, an sshd ancestor for a relayed hop; `--from` and the environment are
labels, never authorization), takes only an allowlist of named keys, and refuses unless the screen
it is asked about is still the screen the human read (the hash). Every answer is audited.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

from . import (
    boxstuck,
    modelswitch,
    names,
    orgs,
    privacy,
    privdirs,
    probes,
    prompts,
    remote,
    shadow,
    transcripts,
)
from . import ttl as ttl_mod
from .display import human_labels, human_name
from .errors import (
    EXIT_BLOCKED,
    EXIT_FAILED,
    EXIT_NEEDS_LOGIN,
    EXIT_OK,
    CctError,
    usage,
)
from .jsonio import append_jsonl

if TYPE_CHECKING:
    from .config import Config
    from .resolve import World

FEATURE = "answer-prompts"  # `cct --version --json` features: a caller may rely on both verbs
KEY_NAMES = {
    "Enter": "Enter",
    "Esc": "Escape",
    "Up": "Up",
    "Down": "Down",
    "Left": "Left",
    "Right": "Right",
    "Tab": "Tab",
    "Space": "Space",
    "BSpace": "BSpace",
    "y": "y",
    "n": "n",
    **{str(d): str(d) for d in range(1, 10)},
}  # the whole key allowlist: nothing else is ever sent as a key, and never a raw tmux string
MAX_KEYS = 20
SECRET_KEYS = ("Enter", "Esc")  # all that may be pressed at a secret prompt (continue / cancel)
MAX_TEXT = 500
GAP_S = 0.05  # between two keys: a TUI redraws between them
SETTLE_S = 0.4  # before re-reading the screen after an answer
PROMPTS_USAGE = "cct: usage: cct prompts [--json] [--local]"
ANSWER_USAGE = (
    "cct: usage: cct answer [--from <session>[@host]] <name|host:name> --hash <screen_hash> "
    "(--pick N [--pick M ...] | --text <text> | --keys K[,K...])"
)
_CTRL = re.compile(r"[\x00-\x1f\x7f]")
_WORK_PAUSE_S = 0.25


# ── prompts ────────────────────────────────────────────────────────────────────────────────────
def _idle_map(world: World, names: list[str]) -> dict[str, bool | None]:
    """Per pane: True only when the kernel PROVES nothing runs under it (no net, no CPU burn).

    Two /proc reads a moment apart: a child that appeared or burned CPU between them is work; a
    child blocked on a prompt burns none. None = a probe could not answer, which never reports.
    """
    snap1 = probes.snapshot()
    time.sleep(_WORK_PAUSE_S)
    snap2 = probes.snapshot()
    out: dict[str, bool | None] = {}
    for name in names:
        pid = world.tmux.display(name, "#{pane_pid}")
        pids = probes.tree(snap2, int(pid)) if pid.isdigit() else None
        if not pids or not snap2.procs:
            out[name] = None
            continue
        net = probes.net_open(snap2, pids)
        before = set((probes.tree(snap1, pids[0]) or [])[1:])
        cpu = {p: snap1.procs.get(p, (0, 0))[1] for p in pids[1:]}
        work = probes.work_of(snap2, pids, before, cpu)
        out[name] = None if net is None else (not net and not work)
    return out


def _row(
    cfg: Config, name: str, eng: str, act: int | None, det: prompts.Detected
) -> dict[str, Any]:
    row = {
        "name": name,
        "host": cfg.host_label,
        "engine": eng,
        "since": act,
        "age_s": None if act is None else max(0, int(time.time()) - act),
        **det.as_dict(),
    }
    held = boxstuck.held_info(cfg, name)
    if held and str(held.get("by") or "").startswith("form-open"):
        # sends are WAITING behind this open form (the dash shows "N waiting for your answer")
        row["held_since"] = int(float(held.get("first") or 0))
        row["held_sends"] = int(held.get("count") or 0)
    return row


def _stub(row: dict[str, Any]) -> dict[str, Any]:
    """A private agent's row: name, host, engine, kind and age; every other field is empty.

    Built from the fields it MAY carry, so a field added to `Detected` later cannot leak. The empty
    fields stay because an older cct or dash reading this host's `--json` expects the keys.
    """
    keep = {k: row[k] for k in ("name", "host", "engine", "since", "age_s")}
    return {**keep, **prompts.Detected(row["kind"], privacy.STUB).as_dict()}


def _detect(
    cfg: Config,
    world: World,
    name: str,
    eng: str,
    pane: str,
    *,
    quiet: float | None = None,
    idle: bool | None = None,
) -> prompts.Detected | None:
    """`prompts.detect`, except a vibe agent's open approval comes from its journal first."""
    if eng == "vibe":
        meta = transcripts.locate(cfg, world.mapping(name))
        app = transcripts.vibe_callbacks(meta)[0] if meta else None
        if app:
            return prompts.vibe_detect(app, pane)
    # opencode's highlighted choice is colour only: read the colour capture too
    esc = world.tmux.capture_pane_esc(name) if eng == "opencode" else None
    return prompts.detect(eng, pane, quiet=quiet, idle=idle, esc=esc)


def scan(cfg: Config, world: World) -> list[dict[str, Any]]:
    """This host's waiting agents, computed on demand (no shadow state, nothing persisted).

    A private agent's screen is classified in memory, to know that it waits; its row is a stub.
    """
    now = time.time()
    rows: list[dict[str, Any]] = []
    later: list[tuple[str, str, str, int | None, float]] = []
    fleets: dict[str, str] = {}  # as mapped when the pane was read
    for name in sorted(world.live_names()):
        m = world.mapping(name)
        if not m or world.tmux.pane_dead(name):
            continue
        fleets[name] = str(m.get("fleet") or "")
        eng = m.get("engine") or "claude"
        pane = world.tmux.capture_pane(name)
        act = world.tmux.window_activity(name)
        quiet = None if act is None else max(0.0, now - act)
        det = _detect(cfg, world, name, eng, pane, quiet=quiet)
        if det is not None:
            rows.append(_row(cfg, name, eng, act, det))
        elif (
            quiet is not None
            and quiet >= prompts.GENERIC_QUIET_S
            and prompts.maybe_unknown(eng, pane)
        ):
            later.append((name, eng, pane, act, quiet))
    idle = _idle_map(world, [t[0] for t in later]) if later else {}
    for name, eng, pane, act, quiet in later:
        det = prompts.detect(eng, pane, quiet=quiet, idle=idle.get(name))
        if det is not None:
            rows.append(_row(cfg, name, eng, act, det))
    # Both: the name may have been renamed or archived since its pane was read (an unknown name is
    # not private), or the agent moved into a private fleet.
    rows = [
        _stub(r)
        if privacy.is_private_fleet(cfg, fleets[r["name"]]) or privacy.is_private(cfg, r["name"])
        else r
        for r in rows
    ]
    for r, eng in ((r, r["engine"]) for r in rows if r["kind"] in ("unknown", "choice")):
        with contextlib.suppress(Exception):  # the corpus is an instrument: never break the verb
            why = {"kind": r["kind"], "name": r["name"]}
            shadow._corpus(cfg, eng, r["tail"], why, name=r["name"])  # noqa: SLF001
    return rows


_DOWN_LOCK = threading.Lock()
DOWN_S = 300.0  # an ssh-failed host is skipped this long (CCT_PROMPTS_DOWN_S), then tried again


def _down_path(cfg: Config) -> str:
    return os.path.join(cfg.cct_dir, "prompts-down.json")


def _down_load(cfg: Config) -> dict[str, float]:
    try:
        with open(_down_path(cfg), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {h: float(t) for h, t in data.items() if isinstance(t, (int, float))}


def _down_save(cfg: Config, down: dict[str, float]) -> None:
    try:
        privdirs.makedirs(cfg.cct_dir)
        tmp = f"{_down_path(cfg)}.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(down, fh)
        os.replace(tmp, _down_path(cfg))
    except OSError:
        pass  # a cache that cannot be written only costs the next scan its ssh timeout


def _down_mark(cfg: Config, host: str, when: float | None) -> None:
    """Stamp host as down (when) or forget it (None); locked: the fan-out threads share one file."""
    with _DOWN_LOCK:
        down = _down_load(cfg)
        if when is None:
            down.pop(host, None)
        else:
            down[host] = when
        _down_save(cfg, down)


def _down_s(cfg: Config) -> float:
    return _float(cfg.env.get("CCT_PROMPTS_DOWN_S"), DOWN_S)


def _remote_rows(cfg: Config, host: str) -> tuple[list[dict[str, Any]], str]:
    """One host's rows over the relay ('' error on success). A peer without the feature: refused.

    An ssh link that failed (timeout, no route, rc 255) is remembered: the host is skipped for
    DOWN_S and reported 'unreachable', so a poll every few seconds does not pay its timeout each
    time. A host that ANSWERS (even with a refusal) is never skipped.
    """
    now = time.time()
    down = _down_load(cfg)
    left = down.get(host, 0.0) + _down_s(cfg) - now
    if left > 0:
        return [], f"unreachable (skipped, retry in {int(left) + 1}s)"
    try:
        done = remote.prompts_hop(cfg, host)
    except CctError as e:
        _down_mark(cfg, host, now)
        return [], f"unreachable: {e}"
    if done.returncode == 255:
        _down_mark(cfg, host, now)
        why = ((done.stderr or "").strip().splitlines() or ["ssh failed"])[-1][:200]
        return [], f"unreachable: {why}"
    if host in down:
        _down_mark(cfg, host, None)
    if done.returncode != 0:
        return [], (done.stderr or "").strip() or f"rc {done.returncode}"
    try:
        data = json.loads(done.stdout)
    except ValueError:
        return [], "unreadable reply"
    rows = [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []
    for r in rows:
        r["host"] = r.get("host") or host
    return rows, ""


def fleet(cfg: Config, world: World, *, local: bool) -> tuple[list[dict[str, Any]], list[str]]:
    """Local rows plus every configured host's, and one warning per host that did not answer."""
    rows = scan(cfg, world)
    warns: list[str] = []
    hosts = [] if local else remote.list_hosts(cfg)
    if hosts:
        with ThreadPoolExecutor(max_workers=min(8, len(hosts))) as ex:
            for host, (got, err) in zip(hosts, ex.map(lambda h: _remote_rows(cfg, h), hosts)):
                rows += got
                if err:
                    warns.append(f"cct prompts: host {host}: {err}")
    rows.sort(key=lambda r: (r.get("host") or "", r.get("name") or ""))
    return rows, warns


def _render(rows: list[dict[str, Any]]) -> str:
    out = []
    for r in rows:
        age = "" if r.get("age_s") is None else f" {r['age_s']}s"
        flags = ("  [multi]" if r["multi"] else "") + ("  [secret]" if r["secret"] else "")
        out.append(f"{r['name']}  ({r['host']}, {r['engine']})  {r['kind']}{age}{flags}")
        out += [f"    {ln}" for ln in r["tail"].splitlines()[-8:]]
        out += [f"    hash {r['screen_hash']}"] if r["screen_hash"] else []
    return "\n".join(out)


def run_prompts(cfg: Config, world: World, argv: list[str]) -> int:
    """`cct prompts [--json] [--local]`."""
    flags = set(argv)
    if not flags <= {"--json", "--local"} or len(argv) != len(flags):
        raise usage(PROMPTS_USAGE)
    rows, warns = fleet(cfg, world, local="--local" in flags)
    for w in warns:
        print(w, file=sys.stderr)
    if "--json" in flags:
        print(json.dumps(rows))
    elif rows:
        print(_render(rows))
    else:
        print("cct prompts: no agent is waiting on input", file=sys.stderr)
    return EXIT_OK


# ── answer ─────────────────────────────────────────────────────────────────────────────────────
def _validate(a: dict[str, Any]) -> None:
    modes = [bool(a["picks"]), a["text"] is not None, a["keys"] is not None]
    if len(a["rest"]) != 1 or not a["hash"] or modes.count(True) != 1:
        raise usage(ANSWER_USAGE)
    if a["keys"] is not None:
        bad = [k for k in a["keys"] if k not in KEY_NAMES]
        if bad or not 1 <= len(a["keys"]) <= MAX_KEYS:
            raise usage(
                f"cct answer: --keys takes 1-{MAX_KEYS} of {', '.join(KEY_NAMES)}"
                + (f" (not: {', '.join(bad)})" if bad else "")
            )
    if a["text"] is not None and (
        not a["text"] or len(a["text"]) > MAX_TEXT or _CTRL.search(a["text"])
    ):
        raise usage(f"cct answer: --text is 1-{MAX_TEXT} characters, no control characters")


def parse_answer(argv: list[str]) -> dict[str, Any]:
    """The flags of `cct answer`: one of --pick / --text / --keys, plus --hash and the target."""
    a: dict[str, Any] = {
        "from": "",
        "hash": "",
        "picks": [],
        "text": None,
        "keys": None,
        "rest": [],
    }
    i = 0
    while i < len(argv):
        w = argv[i]
        if w == "--":
            a["rest"] += argv[i + 1 :]
            break
        if w in ("--from", "--hash", "--pick", "--text", "--keys"):
            if i + 1 >= len(argv):
                raise usage(f"cct answer: {w} needs a value")
            v = argv[i + 1]
            if w == "--pick":
                if not v.isdigit() or not 1 <= int(v) <= 99:
                    raise usage(f"cct answer: --pick wants an option number, got '{v}'")
                a["picks"].append(int(v))
            elif w == "--keys":
                a["keys"] = (a["keys"] or []) + v.split(",")
            else:
                a[w[2:]] = v
            i += 2
        elif w.startswith("-"):
            raise usage(f"cct answer: unknown flag '{w}'")
        else:
            a["rest"].append(w)
            i += 1
    _validate(a)
    return a


def _nav(cur: int, to: int) -> list[str]:
    return ["Down"] * (to - cur) if to > cur else ["Up"] * (cur - to)


def _plan_wrap(det: prompts.Detected, cur: int | None, to: int) -> list[str]:
    """Left/Right round a one-row choice list that wraps (opencode): the shorter way, then Enter."""
    if cur is None:
        raise usage(
            "cct answer: cannot tell which choice is highlighted; answer it in the terminal "
            "(nothing was sent)"
        )
    n = len(det.options)
    fwd = (to - cur) % n
    return ["Right"] * fwd + ["Enter"] if fwd <= n - fwd else ["Left"] * (n - fwd) + ["Enter"]


def _refuse_held(det: prompts.Detected) -> None:
    """A form opencode only HOLDS so far: detected, never answered from here."""
    if det.kind in prompts.OC_HELD_KINDS:
        raise usage(
            f"cct answer: this opencode form ({det.kind}) is held, not answerable here yet; "
            "answer it in the terminal (nothing was sent)"
        )


def _oc_digit(det: prompts.Detected, opt: dict[str, Any]) -> str:
    """The digit key that selects one opencode question row (1-9 only; never navigate blind)."""
    if opt["key"] not in KEY_NAMES or len(opt["key"]) != 1:
        raise usage(
            f"cct answer: option {opt['n']} has no single-digit key; answer it in the terminal "
            "(nothing was sent)"
        )
    if det.tabs and det.tab is None:
        raise usage(
            "cct answer: cannot tell which tab is on show; answer it in the terminal "
            "(nothing was sent)"
        )
    return str(opt["key"])


def _oc_plan_pick(det: prompts.Detected, picks: list[int]) -> list[str]:
    """An opencode `question`: a digit selects its row (a single question or tab saves at once)."""
    opts = {o["n"]: o for o in det.options}
    if not opts:
        if det.tabs and picks == [1]:  # the Review tab: Enter submits every answer
            return ["Enter"]
        raise usage("cct answer: this prompt shows no options; use --keys or --text")
    if any(p not in opts for p in picks):
        raise usage(f"cct answer: no option {picks[0]} (options: {', '.join(map(str, opts))})")
    if any(opts[p].get("free") for p in picks):
        raise usage("cct answer: that row takes typed text; use --text (nothing was sent)")
    if not det.multi:
        if len(picks) != 1:
            raise usage("cct answer: a single-choice prompt takes exactly one --pick")
        return [_oc_digit(det, opts[picks[0]])]
    want = set(picks)
    digits = [
        _oc_digit(det, o)
        for n, o in opts.items()
        if not o.get("free") and (n in want) != o["checked"]
    ]
    return [*digits, "Right", "Enter"]  # the digits toggle; Right is the Confirm tab, Enter sends


def _oc_plan_text(det: prompts.Detected) -> tuple[list[str], list[str]]:
    """An opencode `question`: the custom row's digit opens its editor, Enter saves the text."""
    row = next((o for o in det.options if o.get("free")), None)
    if row is None:
        raise usage("cct answer: this question takes no typed answer; use --pick or --keys")
    after = ["Enter", "Right", "Enter"] if det.multi else ["Enter"]
    return [_oc_digit(det, row)], after


def plan_pick(det: prompts.Detected, picks: list[int]) -> list[str]:
    """The key sequence that picks option numbers `picks`: navigate from the cursor, then confirm.

    A single-select list takes exactly one pick and Enter. A multi-select list takes the DESIRED
    checked set: Space toggles every box that differs, then the Submit row (when there is one) and
    Enter. Navigation is relative to the row the screen shows selected, so it never depends on a
    digit shortcut a particular dialog may or may not honour.
    """
    _refuse_held(det)
    if det.kind == "opencode-question":
        return _oc_plan_pick(det, picks)
    opts = det.options
    if not opts:
        raise usage("cct answer: this prompt shows no options; use --keys or --text")
    index = {o["n"]: i for i, o in enumerate(opts)}
    missing = [p for p in picks if p not in index]
    if missing:
        raise usage(f"cct answer: no option {missing[0]} (options: {', '.join(map(str, index))})")
    cur = next((i for i, o in enumerate(opts) if o["selected"]), 0)
    if not det.multi:
        if len(picks) != 1:
            raise usage("cct answer: a single-choice prompt takes exactly one --pick")
        if det.axis == "h":
            known = any(o["selected"] for o in opts)
            return _plan_wrap(det, cur if known else None, index[picks[0]])
        shortcut = opts[index[picks[0]]].get("key")
        if shortcut:  # vibe: the dialog's own digit, no arrow navigation to get wrong
            return [shortcut]
        return [*_nav(cur, index[picks[0]]), "Enter"]
    if any("checked" not in opts[index[p]] for p in picks):
        raise usage("cct answer: --pick names an option that has no checkbox")
    want = set(picks)
    keys: list[str] = []
    for i, o in enumerate(opts):
        if "checked" in o and (o["n"] in want) != o["checked"]:
            keys += [*_nav(cur, i), "Space"]
            cur = i
    sub = next((i for i, o in enumerate(opts) if prompts.SUBMIT.match(o["label"])), cur)
    return [*keys, *_nav(cur, sub), "Enter"]


def plan_text(det: prompts.Detected) -> tuple[list[str], list[str]]:
    """(keys before the text, keys after): the text itself is typed literally between them."""
    _refuse_held(det)
    if det.kind == "opencode-question":
        return _oc_plan_text(det)
    if det.secret:
        raise CctError(
            f"cct answer: this prompt ({det.kind}) asks for a secret; type it in the terminal "
            "(nothing was sent)",
            EXIT_NEEDS_LOGIN,
        )
    row = prompts.free_row(det.options)
    if row is not None:
        cur = next((i for i, o in enumerate(det.options) if o["selected"]), 0)
        return _nav(cur, row), ["Enter"]
    if det.free_text and not det.options:
        return [], ["Enter"]
    raise usage(f"cct answer: this prompt ({det.kind}) takes no text; use --pick or --keys")


def _press(cfg: Config, world: World, name: str, keys: list[str]) -> None:
    gap = _float(cfg.env.get("CCT_ANSWER_GAP_S"), GAP_S)
    for done, k in enumerate(keys):
        if not world.tmux.send_key(name, KEY_NAMES[k]):
            raise CctError(
                f"cct answer: tmux refused '{k}' after {done} key(s) (the pane may be gone)",
                EXIT_FAILED,
            )
        time.sleep(gap)


def _float(v: str | None, default: float) -> float:
    try:
        return float(v) if v is not None else default
    except ValueError:
        return default


def _audit(cfg: Config, row: dict[str, Any]) -> None:
    """One 0600 row per answer: who, device, pane, what was pressed, which screen."""
    path = os.path.join(cfg.cct_dir, "answers.jsonl")
    privdirs.makedirs(cfg.cct_dir)
    os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
    append_jsonl(path, row)


def answer_local(cfg: Config, world: World, a: dict[str, Any], target: str, label: str) -> int:
    """Press the answer on THIS host's pane, if the screen is still the one the human read."""
    if not world.has_live(target):
        raise CctError(f"cct answer: '{target}' is not running here", EXIT_FAILED)
    eng = (world.mapping(target) or {}).get("engine") or "claude"
    rows = prompts.screen_rows(eng, world.tmux.capture_pane(target))  # as `cct prompts` read it
    if prompts.screen_hash(rows) != a["hash"]:
        raise CctError(
            f"cct answer: the screen of '{target}' changed; re-read it with `cct prompts` "
            "(nothing was sent)",
            EXIT_FAILED,
        )
    # The hash is the proof the human saw THIS screen listed as a prompt, so the probes that
    # qualified it are not repeated: read it as quiet and idle.
    det = _detect(
        cfg, world, target, eng, "\n".join(rows), quiet=prompts.GENERIC_QUIET_S, idle=True
    )
    if det is None:
        raise CctError(f"cct answer: '{target}' is not waiting on a prompt now", EXIT_FAILED)
    if det.secret and (a["picks"] or any(k not in SECRET_KEYS for k in a["keys"] or [])):
        raise CctError(
            f"cct answer: this prompt ({det.kind}) asks for a secret; only "
            f"{'/'.join(SECRET_KEYS)} may be pressed here (a digit or y/n could type a PIN); "
            "type it in the terminal (nothing was sent)",
            EXIT_NEEDS_LOGIN,
        )
    before: list[str] = []
    after: list[str] = []
    text = a["text"]
    if text is not None:
        before, after = plan_text(det)
    elif a["picks"]:
        before = plan_pick(det, a["picks"])
    else:
        before = a["keys"]
        esc_only = before == ["Escape"] and det.keys == prompts.OC_ESC_KEYS
        if det.kind == "opencode-modal" and not esc_only:
            raise usage(
                f"cct answer: this opencode dialog ({det.kind}) takes only Escape, and only on a "
                "picker; answer it in the terminal (nothing was sent)"
            )
    # one more look right before the first key: the window between read and press stays tiny
    if prompts.screen_hash(prompts.screen_rows(eng, world.tmux.capture_pane(target))) != a["hash"]:
        raise CctError(
            f"cct answer: the screen of '{target}' moved just now; re-read it (nothing was sent)",
            EXIT_FAILED,
        )
    _audit(
        cfg,
        {
            "ts": time.time(),
            "who": human_name(cfg),
            "origin": label,
            "via": "bench-org exception" if a.get("bench") else "human",
            "device": a["device"],
            "host": cfg.host_label,
            "name": target,
            "kind": det.kind,
            "pressed": before + (["text:" + text[:200]] if text is not None else []) + after,
            "hash": a["hash"],
        },
    )
    _press(cfg, world, target, before)
    if text is not None:
        if not world.tmux.send_literal(target, text):
            raise CctError("cct answer: tmux refused the text", EXIT_FAILED)
        time.sleep(GAP_S)
        _press(cfg, world, target, after)
    time.sleep(_float(cfg.env.get("CCT_ANSWER_SETTLE_S"), SETTLE_S))
    new = prompts.screen_hash(prompts.screen_rows(eng, world.tmux.capture_pane(target)))
    print(
        f"cct answer: {target} ({det.kind}): sent; the screen "
        + ("changed" if new != a["hash"] else "did NOT change (it may still be asking)"),
        file=sys.stderr,
    )
    if det.callback:
        meta = transcripts.locate(cfg, world.mapping(target))
        got = transcripts.vibe_callbacks(meta)[1].get(det.callback) if meta else None
        print(
            f"cct answer: {target}: journal "
            + (f"resolved the approval: {got}" if got else "has NOT resolved the approval yet"),
            file=sys.stderr,
        )
    return EXIT_OK


BENCH_ORG = "cct-bench"  # the ONE org whose throwaway agents a non-human caller may answer


def bench_target(cfg: Config, world: World, target: str) -> bool:
    """Is `target` a throwaway agent of the bench sandbox org? Decided HERE, from the registry.

    The narrow exception to "only the human answers" (approved, for the live form suite): a LOCAL
    agent that is (1) mapped into a fleet that belongs to org `cct-bench` AND is a bench-kind
    sub-fleet, and (2) carries a live TTL record (written only at spawn: a real agent has none,
    and relabelling a real agent into the fleet does not give it one). Nothing the caller says
    (flags, env, --from) is read. Any doubt (registry unreachable, remote target) is "no".
    """
    if ":" in target or "@" in target or not world.has_live(target):
        return False
    fleet = str((world.mapping(target) or {}).get("fleet") or "")
    if not fleet or orgs.org_of_fleet(cfg, fleet) != BENCH_ORG:
        return False
    if orgs.fleet_links(cfg)[1].get(fleet) != "bench":
        return False
    return os.path.exists(ttl_mod.record_path(cfg, target))


def run_answer(cfg: Config, world: World, argv: list[str]) -> int:
    """`cct answer`: parse, prove the caller is the human, then press (here or one guarded hop)."""
    dash_proof, argv = modelswitch.take_dash_proof(
        argv
    )  # the NARROW dash exception's token (stdin)
    a = parse_answer(argv)
    from . import isolation

    refusal = isolation.not_human_typed(cfg, dash_proof)
    a["bench"] = False
    if refusal:
        a["bench"] = bool(a["rest"]) and bench_target(cfg, world, a["rest"][0])
        if not a["bench"]:
            raise CctError(f"cct answer: refused: {refusal}", EXIT_BLOCKED)
    from .display import send_device

    origin = a["from"] if a["from"].partition("@")[0] in human_labels(cfg) else human_name(cfg)
    a["device"] = send_device(cfg, origin)
    target = a["rest"][0]
    if target.startswith("-") or any(c in target for c in " \t\n"):
        raise usage(f"cct answer: bad target '{target}'")
    parsed = remote.parse_addr(cfg, target)
    if parsed:
        names.validate_name(parsed[1], what="remote session name")
        src = origin if "@" in origin else f"{origin}@{cfg.host_label}"
        return remote.answer_hop(cfg, parsed[0], parsed[1], argv_for_hop(a), src)
    names.validate_name(target, what="answer target")
    return answer_local(cfg, world, a, target, origin)


def argv_for_hop(a: dict[str, Any]) -> list[str]:
    """The far side's `cct answer` words (without the target), rebuilt from the PARSED values."""
    out = ["--hash", a["hash"]]
    for p in a["picks"]:
        out += ["--pick", str(p)]
    if a["text"] is not None:
        out += ["--text", a["text"]]
    if a["keys"] is not None:
        out += ["--keys", ",".join(a["keys"])]
    return out
