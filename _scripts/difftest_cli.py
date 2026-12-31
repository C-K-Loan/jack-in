#!/usr/bin/env python3
"""Differential run of cct.cli against the SAME module at another git ref.

Proves a cli.py refactor is behavior-identical: both versions are driven through the same
argv lists with every downstream call recorded, and any difference in recorded calls, exit
code, stdout, stderr or raised usage text is reported. Two tiers:

* HANDLERS: the flag-parsing handlers (project, branch, register, up, account, broadcast,
  who) on every argv up to length 3 over a per-handler vocabulary plus random longer ones.
* MAIN: cli.main on every registered subcommand, alias, internal entrypoint, removed
  word, typo and help/version, with varied arguments.

Run from the repo root, naming the ref that holds the OLD cli.py:

    python3 _scripts/difftest_cli.py c7fa814                     # old = cli.py at that ref
    python3 _scripts/difftest_cli.py c7fa814 --control           # break flag parsing
    python3 _scripts/difftest_cli.py c7fa814 --control-dispatch  # mis-wire one entry

Exit 0 when zero differences. Each control run must exit 1: the first proves the handler
tier can see a difference, the second proves the main tier can (kill -> cmd_peek). Only
the module's own dispatch is compared: the functions behind it are stubbed, so no tmux,
no mapping and no network are touched.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import itertools
import os
import random
import subprocess
import sys
import tempfile
import types
from typing import Any

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

from cct import (  # noqa: E402  # noqa: E402
    accounts,
    branch,
    commands,
    errors,
    fleet,
    heartbeat,
    lifecycle,
    picker,
    remote,
    tasks,
    top,
)
from cct import cli as new_cli  # noqa: E402

HANDLER_VOCAB: dict[str, list[str]] = {
    "cmd_project": [
        "register",
        "--project",
        "--fleet",
        "--tier",
        "--review-target",
        "p",
        "f",
        "",
        "-x",
        "--",
        "-",
        "x",
    ],
    "cmd_branch": [
        "--from",
        "--cwd",
        "--as",
        "--no-brief",
        "--new",
        "topic",
        "a question",
        "par",
        "/d",
        "-x",
        "--",
        "",
        "nm",
    ],
    "cmd_register": [
        "--project",
        "--fleet",
        "--engine",
        "-m",
        "--model",
        "--also",
        "working",
        "on",
        "x",
        "-",
        "--",
        "codex",
        "",
    ],
    "cmd_up": [
        "--host",
        "--engine",
        "-m",
        "--model",
        "-a",
        "--account",
        "--fleet",
        "--brief",
        "proj",
        "dev",
        "manager",
        "-x",
        "--",
        "-",
        "h",
        "",
        "b",
    ],
    "cmd_account": ["--engine", "ls", "add", "set-fleet", "codex", "x", "b", "fl", "", "--", "-q"],
    "cmd_broadcast": [
        "--high",
        "--all",
        "--wake",
        "--fleet",
        "--tag",
        "t1",
        "f",
        "hello",
        "n1",
        "n2",
        " ",
        "",
        "--",
        "-x",
    ],
    "cmd_who": ["--tag", "--host", "--json", "t", "h", "tgt", "-", "--", "-x", "", "--bogus"],
}
MAIN_ARGS = [
    "a",
    "b",
    "3",
    "4",
    "--cct-dir",
    "/x",
    "--force",
    "--fleet",
    "--tag",
    "t",
    "--account",
    "acc",
    "check",
    "--json",
    "-bad",
    "",
    "--",
]
STUBS = {
    tasks: ["project_register"],
    branch: ["branch"],
    fleet: ["register", "up", "who"],
    accounts: ["ls", "add", "set_fleet"],
    remote: ["simple", "hosts_check"],
    lifecycle: [
        "restart",
        "switch",
        "switch_fleet",
        "restore",
        "kill_exec",
        "relaunch",
        "rename_when_ready",
    ],
    heartbeat: ["hb_loop", "hb_status"],
    top: ["top"],
    picker: ["bare_cct"],
}


class _Cfg:
    """Stand-in Config: handlers only read .env on the _relaunch path."""

    def __init__(self) -> None:
        """Only the two keys the _relaunch handler pops."""
        self.env = {"TMUX": "x", "TMUX_PANE": "y"}


class _World:
    """Stand-in World: handlers only pass it through to the stubbed layer."""

    def __init__(self, cfg: object) -> None:
        """Keep the cfg so both sides construct it the same way."""
        self.cfg = cfg


def load_old(ref: str) -> types.ModuleType:
    """Import cct/cli.py as it was at `ref`, as module cct.cli_old."""
    src = subprocess.check_output(["git", "-C", REPO, "show", f"{ref}:cct/cli.py"], text=True)
    with tempfile.NamedTemporaryFile("w", suffix="_cli_old.py", delete=False) as fh:
        fh.write(src)
        path = fh.name
    spec = importlib.util.spec_from_file_location("cct.cli_old", path)
    if spec is None or spec.loader is None:
        msg = f"cannot load {path}"
        raise RuntimeError(msg)
    mod = importlib.util.module_from_spec(spec)
    mod.__package__ = "cct"
    sys.modules["cct.cli_old"] = mod
    spec.loader.exec_module(mod)
    return mod


class Recorder:
    """Records every stubbed downstream call as (tag, positional reprs, keyword reprs)."""

    def __init__(self) -> None:
        """Start with an empty call log."""
        self.calls: list[tuple[str, tuple[str, ...], tuple[tuple[str, str], ...]]] = []

    def stub(self, tag: str) -> Any:
        """A recording replacement for one downstream function."""

        def f(*a: object, **k: object) -> int:
            pos = tuple(repr(x) for x in a if not isinstance(x, (_Cfg, _World)))
            kw = tuple(sorted((kk, repr(v)) for kk, v in k.items() if kk != "out"))
            self.calls.append((tag, pos, kw))
            return 7

        return f

    def install(self, mods: list[types.ModuleType]) -> None:
        """Stub the downstream layer once, and the cmd_* handlers of both cli modules."""
        for mod, names in STUBS.items():
            for n in names:
                setattr(mod, n, self.stub(f"{mod.__name__.rsplit('.', 1)[-1]}.{n}"))
        for mod in mods:
            mod.World = _World
            mod.Config = types.SimpleNamespace(from_env=self._from_env)
            mod._maybe_subcommand_typo = self.stub("typo")  # noqa: SLF001
            for n in dir(mods[0]):
                if n.startswith("cmd_"):
                    setattr(mod, n, self.stub(n))

    def _from_env(self, env: dict[str, str] | None = None) -> _Cfg:
        self.calls.append(("from_env", (repr(None if env is None else env.get("CCT_DIR")),), ()))
        return _Cfg()


def run_one(rec: Recorder, fn: Any, argv: tuple[str, ...]) -> tuple[Any, ...]:
    """One invocation's observable outcome: rc or exception, calls, stdout, stderr."""
    rec.calls.clear()
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = fn(list(argv))
    except errors.CctError as e:
        return ("err", e.exit_code, str(e), tuple(rec.calls), out.getvalue(), err.getvalue())
    except Exception as e:  # noqa: BLE001 any difference in raised type is a finding
        return ("exc", type(e).__name__, str(e), tuple(rec.calls), out.getvalue(), err.getvalue())
    return ("rc", rc, tuple(rec.calls), out.getvalue(), err.getvalue())


def handler_cases(vocab: list[str], rng: random.Random, extra: int) -> set[tuple[str, ...]]:
    """Every argv up to length 3 over `vocab`, plus `extra` random ones of length 4 to 8."""
    cases: set[tuple[str, ...]] = set()
    for n in range(4):
        cases.update(itertools.product(vocab, repeat=n))
    for _ in range(extra):
        cases.add(tuple(rng.choice(vocab) for _ in range(rng.randint(4, 8))))
    return cases


def main() -> int:
    """Entry: compare old vs new on both tiers; print counts; exit 1 on any difference."""
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    ref, control = sys.argv[1], "--control" in sys.argv
    control_dispatch = "--control-dispatch" in sys.argv
    old = load_old(ref)
    rec = Recorder()
    rng = random.Random(7)  # noqa: S311 reproducibility, not security
    bad = 0

    # tier 1: handlers, compared BEFORE the cmd_* stubs replace them
    handlers = {n: (getattr(old, n), getattr(new_cli, n)) for n in HANDLER_VOCAB}
    for mod in (old, new_cli):
        mod.World = _World
    for mod, names in STUBS.items():
        for n in names:
            setattr(mod, n, rec.stub(f"{mod.__name__.rsplit('.', 1)[-1]}.{n}"))
    if control:
        orig = new_cli._take_flags  # noqa: SLF001

        def broken(argv: list[str], *a: object, **k: object) -> tuple[dict[str, Any], list[str]]:
            o, r = orig(argv, *a, **k)
            return o, [x for x in r if x != ""]

        new_cli._take_flags = broken  # noqa: SLF001
    for name, (fo, fn) in handlers.items():
        cases = handler_cases(HANDLER_VOCAB[name], rng, 20000)
        diffs = sum(
            run_one(rec, lambda a, f=fo: f(_Cfg(), a), c)
            != run_one(rec, lambda a, f=fn: f(_Cfg(), a), c)
            for c in cases
        )
        bad += diffs
        print(f"{name}: {len(cases)} argv cases, {diffs} differences")

    # tier 2: main, with every handler stubbed (names resolved at call time on both sides)
    rec.install([old, new_cli])
    if control_dispatch:
        new_cli._DISPATCH["kill"] = "cmd_peek"  # noqa: SLF001
    subs = sorted(
        set(commands.known_subcommands())
        | {
            "_hb-loop",
            "_hb-status",
            "_kill-exec",
            "_relaunch",
            "_rename-when-ready",
            "doctor",
            "sedn",
            "myagent",
            "dev",
            "--help",
            "-h",
            "--version",
            "-V",
        }
        | set(new_cli.REMOVED)
    )
    cases: set[tuple[str, ...]] = {()}
    for s in subs:
        for n in range(4):
            cases.update((s, *c) for c in itertools.product(MAIN_ARGS, repeat=n))
    for _ in range(40000):
        cases.add((rng.choice(subs), *[rng.choice(MAIN_ARGS) for _ in range(rng.randint(4, 7))]))
    diffs = sum(run_one(rec, old.main, c) != run_one(rec, new_cli.main, c) for c in sorted(cases))
    bad += diffs
    print(f"main: {len(subs)} first words, {len(cases)} argv cases, {diffs} differences")
    tag = "(control run: differences expected)" if control or control_dispatch else ""
    print("TOTAL differences:", bad, tag)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
