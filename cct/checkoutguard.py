"""The checkout guard: refuse git writes in the checkout the live cct runs from (P1).

Every cct command, hook and service on a host runs from one git checkout. Twice in one day an
agent's shell ran a git WRITE inside it: ``git worktree add`` failed, the ``cd`` after it never
ran, and the ``git merge`` meant for the new worktree put unmerged code live. This module is a
second rule of the kill guard's PreToolUse Bash hook (``killguard.hook_main`` calls it).

* PROTECTED is the checkout this file is loaded from (its real path) and its git directory. A
  linked worktree of it, at any other path, is not: that is where the work belongs.
* A git command is REFUSED when it can run in the protected checkout (its working directory,
  ``-C``, ``--git-dir``, ``--work-tree``, ``-c core.worktree=`` or the ``GIT_*`` variables) and
  is not on the short allow list in ``_ALLOWED``.
* The working directory is FOLLOWED through the command: after ``cd X && git ...`` it is X, but
  after ``cd X; git ...`` it is also the old one unless X exists now, because a failed ``cd``
  leaves the shell where it was (the incident).
* A place the text does not settle (``cd "$(...)"``, an unparseable line) is refused only when
  the command names the checkout or starts in it.

There is no override: an agent could write any comment itself, so the kill guard's does not
count here. A deploy runs as a script (``bash deploy.sh``), and script files are not read.
Nothing here is ever run. Out of reach of a per-command text hook, besides scripts: an alias, a
name another command prints, or a program that calls git itself (``gh``, ``make``).

Like killguard.py this file is loaded by path, without the cct package.
"""

from __future__ import annotations

import glob
import os
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ["checkout_root", "refusals"]

Dirs = frozenset[str]

_GIT_WORD = re.compile(r"(?<![\w.-])git(?![\w-])")
_REF = re.compile(r"\$(?:([A-Za-z_]\w*)|\{([A-Za-z_]\w*)\})")
_OPEN = re.compile(r"[$`*?\[{]")  # from here on the shell decides what the path is
_SHELL_OPEN = re.compile(r"[$`]")
_GLOB = re.compile(r"[*?\[]")
_BRACES = re.compile(r"(?<!\$)\{([^{}]*,[^{}]*)\}")
_SEP = re.compile(r"&&|\|\||[|;&()\n]")
_FUNCTION = re.compile(r"\(\s*\)")
_UNKNOWN = "$"  # a path nothing is known about
_VALUES_MAX = 64  # more possible values than this: unknown
_MATCHES_MAX = 20_000  # disk entries one glob may look at

_DEPLOY = "for a deploy or a restore, run it from a script in the deploy path"
_GIT_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE")
_PLACE_FLAGS = {"--git-dir", "--work-tree"}
_VALUED_FLAGS = {"-c", "--namespace", "--super-prefix", "--config-env", "--attr-source"}
_CORE_WORKTREE = re.compile(r"core\.worktree=(.*)", re.IGNORECASE | re.DOTALL)
_OUTPUT = re.compile(r"--outp(?:u|ut)?(?:=.*)?", re.DOTALL)  # writes a file
# grep -O runs a program; a value flag before the O makes it part of that value (-eTODO)
_PAGER = re.compile(r"-[^-efmABCO]*O.*|--op.*", re.DOTALL)
_MOVES_HEAD = re.compile(r"-[A-Za-z0-9]*u.*|--update-h.*", re.DOTALL)  # fetch into the HEAD branch
_LIST_FLAG = re.compile(
    r"--list|-[larv]+|--(?:all|remotes|verbose|(?:no-)?(?:contains|merged|color|column))"
    r"|--(?:contains|no-contains|merged|no-merged|points-at|format|sort|color|column)=.*",
    re.DOTALL,
)
_SCOPE_FLAG = re.compile(r"--(?:local|global|system|worktree|show-origin|show-scope|null)|-z")


def _prints(args: list[str]) -> bool:
    return not any(map(_OUTPUT.fullmatch, args))


def _greps(args: list[str]) -> bool:
    return _prints(args) and not any(map(_PAGER.fullmatch, args))


def _manages_worktrees(args: list[str]) -> bool:
    short = "".join(_short(args))
    forced = "f" in short or "--force" in args  # with -B: moves a branch checked out elsewhere
    return args[:1] in (["add"], ["remove"], ["list"], ["prune"]) and not (forced and "B" in short)


def _short(words: list[str]) -> list[str]:
    return [w for w in words if re.fullmatch(r"-[A-Za-z]+", w)]


def _lists_branches(args: list[str]) -> bool:
    if args == ["--show-current"]:
        return True
    flags = [a for a in args if a.startswith("-")]
    return bool({"--list", "-l"} & set(flags)) and all(map(_LIST_FLAG.fullmatch, flags))


def _gets_config(args: list[str]) -> bool:
    flags = [a for a in args if a.startswith("-") and not _SCOPE_FLAG.fullmatch(a)]
    return flags == ["--get"]


# merge-tree adds objects to the store, never a ref or a file
_READS = (
    *("status", "rev-parse", "ls-files", "log", "show", "diff", "merge-base", "merge-tree"),
    *("range-diff", "cat-file", "rev-list", "blame", "ls-tree", "for-each-ref", "show-ref"),
    *("diff-tree", "describe", "name-rev", "shortlog", "whatchanged", "count-objects"),
    *("ls-remote", "var", "check-ignore", "check-attr"),
)
# THE allow list: every verb (or form of it) not named here counts as a write
_ALLOWED: dict[str, Callable[[list[str]], bool]] = {
    **dict.fromkeys(_READS, _prints),
    "grep": _greps,
    "stash": lambda args: args[:1] == ["list"] and _prints(args),
    "fetch": lambda args: not any(map(_MOVES_HEAD.fullmatch, args)),
    "worktree": _manages_worktrees,
    "reflog": lambda args: args[:1] not in (["expire"], ["delete"], ["drop"], ["write"]),
    "branch": _lists_branches,
    "remote": lambda args: args in (["-v"], ["--verbose"]),
    "config": _gets_config,
}

# what makes a command word the text does not settle look like git
_VERBS = {
    *_ALLOWED,
    *("add", "am", "apply", "bisect", "checkout", "cherry-pick", "clean", "commit", "gc"),
    *("init", "merge", "mv", "pull", "push", "rebase", "reset", "restore", "revert", "rm"),
    *("submodule", "switch", "symbolic-ref", "tag", "update-index", "update-ref"),
}

_DECLARES = {"export", "declare", "typeset", "local", "readonly"}
_LEAVES = {"exit", "return", "break", "continue"}
_CHDIRS = {"-C", "-D", "--chdir"}  # of env and sudo
_OPENERS = {"{", "if", "while", "until", "for", "select", "case"}
_CLOSES = {
    ")": {"("},
    "}": {"{"},
    "fi": {"if"},
    "done": {"while", "until", "for", "select"},
    "esac": {"case"},
}
_BRANCHES = {"then", "do", "else", "elif"}


# ── which directories belong to the protected checkout ────────────────────────


def checkout_root(module_file: str) -> str | None:
    """The git checkout that holds `module_file` (``<root>/cct/<module>``); None if it is none."""
    root = os.path.dirname(os.path.dirname(os.path.realpath(module_file)))
    return root if os.path.lexists(os.path.join(root, ".git")) else None


def _git_dir(root: str) -> str:
    """The real git directory of `root` (a linked worktree's ``.git`` is a file naming it)."""
    path = os.path.join(root, ".git")
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            path = os.path.join(root, fh.read().partition("gitdir:")[2].strip())
    return os.path.realpath(path)


def _inside(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder + "/")


def _join(base: str, word: str) -> str:
    """`word` as a path from `base`; an expansion at its start may be absolute: unknown."""
    lost = word[:1] in ("$", "`", "{") or (base == _UNKNOWN and word[:1] != "/")
    return _UNKNOWN if lost else os.path.join(base, word)


def _braces(word: str) -> list[str]:
    """``a{b,c}`` is ab and ac."""
    out = [word]
    while m := next(filter(None, map(_BRACES.search, out)), None):
        out = [
            w[: k.start()] + part + w[k.end() :]
            for w in out
            for k in [_BRACES.search(w) or m]
            for part in k.group(1).split(",")
        ]
        if len(out) > _VALUES_MAX:
            return [_UNKNOWN]
    return out


class _Checkout:
    def __init__(self, root: str) -> None:
        self.root = root
        self.git_dir = _git_dir(root)

    def holds(self, path: str) -> bool | None:
        """Whether git run at `path` acts on this checkout; None when the text cannot tell."""
        if m := _OPEN.search(path):
            known = path[: m.start()]
            real = os.path.realpath(known) if known else ""
            if known.endswith("/"):
                real = real.rstrip("/") + "/"
            could = (self.root + "/").startswith(real) or real.startswith(self.root + "/")
            return None if could else False
        real = os.path.realpath(path)
        if _inside(real, self.git_dir):
            parts = real[len(self.git_dir) + 1 :].split("/")
            # .git/worktrees/<name> is the git directory of a LINKED worktree
            linked = len(parts) > 1 and parts[0] == "worktrees"
            return not (linked and os.path.isdir(os.path.join(self.git_dir, *parts[:2])))
        while not os.path.lexists(os.path.join(real, ".git")):
            if (parent := os.path.dirname(real)) == real:
                return False
            real = parent
        return real == self.root

    def matches(self, word: str, cwd: str) -> list[str]:
        """What a glob matches on disk from `cwd`; the word itself when that is nothing.

        Every match that leads to this checkout is kept, and one of each other kind.
        """
        if _SHELL_OPEN.search(word) or not _GLOB.search(word):
            return [word]
        found: dict[str | bool | None, str] = {}
        for n, name in enumerate(glob.iglob(word, root_dir=cwd)):
            if n == _MATCHES_MAX:
                found[""] = word  # the rest stays unknown
                break
            path = os.path.join(cwd, name)
            real = os.path.realpath(path)
            found.setdefault(real if _inside(self.root, real) else self.holds(path), name)
        return list(found.values()) or [word]

    def named_in(self, text: str, cwd: str) -> bool:
        """Whether `text` names this checkout, by its path or its folder name."""
        name = re.escape(os.path.basename(self.root)) + r"(?![\w.-])"
        beside = os.path.realpath(cwd) == os.path.dirname(self.root)
        return self.root in text or bool(
            re.search(("" if beside else "/") + name, text)  # a bare name is a path only there
        )


# ── the flow of the working directory through one command string ──────────────


class _Flow(NamedTuple):
    """The directories the shell can be in after a list, by how the list ended."""

    ok: Dirs
    early: Dirs = Dirs()  # failed before its last command: `bash -e` goes on after these
    last: Dirs = Dirs()  # its last command failed

    @property
    def bad(self) -> Dirs:
        return self.early | self.last


@dataclass
class _Frame:
    """An open ``(``, ``{`` or control keyword."""

    kind: str
    op: str  # how it was joined to what came before, and the flow there
    before: _Flow
    entry: Dirs
    start: int  # the segment and words a loop's next pass starts from
    words: list[str]
    subshell: bool  # a cd inside does not outlive it
    loose: bool  # which of its parts ran is unknown
    seen: Dirs
    again: bool = False


class _Script:
    """One command string: feeds each command the directories it can run in."""

    def __init__(self, guard: _Guard, segs: list[Any], cwds: Dirs, *, errexit: bool) -> None:
        self.guard = guard
        self.segs = segs
        self.errexit = errexit
        self.flow = _Flow(cwds)
        self.chain = cwds  # where the current && / || chain started
        self.op = ";"
        self.prev = (self.op, self.flow)  # the last command's own connector and flow before it
        self.frames: list[_Frame] = []
        self.defines = False  # the next { opens a function body

    def run(self) -> _Flow:
        i = 0
        while i < len(self.segs):
            self.connect(self.segs[i].seps)
            i = self.segment(i)
        return self.flow

    def incoming(self, op: str, flow: _Flow) -> Dirs:
        if op == "&&":
            return flow.ok
        if op == "||":
            return flow.bad
        dirs = flow.ok | flow.early | (Dirs() if self.errexit else flow.last)
        if op == "&":  # what ran in the background moved nothing here
            dirs |= self.chain
        self.chain = dirs
        return dirs

    def settle(self, op: str, before: _Flow, ok: Dirs, bad: Dirs) -> None:
        self.prev = (op, before)
        if op == "&&":
            self.flow = _Flow(ok, before.bad, bad)
        elif op == "||":
            self.flow = _Flow(before.ok | ok, last=bad)
        else:
            self.flow = _Flow(ok, last=bad)
        if self.frames:
            self.frames[-1].seen |= ok | bad
        self.op = ";"

    def connect(self, seps: str) -> None:
        """Take the connectors between two commands."""
        self.defines = bool(_FUNCTION.search(seps))
        for sep in _SEP.findall(seps):
            if sep == "(":
                self.push("(", 0, [])
            elif sep == ")":
                if self.close(")") is None and self.frames:
                    self.restart(self.frames[-1].seen)  # a case pattern: a new branch
            elif sep != "\n" or self.op not in ("&&", "||", "|"):
                self.op = ";" if sep == "\n" else sep

    def restart(self, dirs: Dirs) -> None:
        self.flow, self.op = _Flow(dirs), ";"

    def joined(self) -> tuple[bool, str, _Flow, Dirs]:
        """(fed by a pipe, connector, flow before, directories) of the command that starts."""
        piped = self.op == "|"
        op, before = self.prev if piped else (self.op, self.flow)
        return piped, op, before, self.incoming(op, before)

    def push(self, kind: str, start: int, words: list[str]) -> None:
        piped, op, before, dirs = self.joined()
        loose = kind not in ("(", "{") or self.defines
        subshell = piped or kind == "("
        self.frames.append(_Frame(kind, op, before, dirs, start, words, subshell, loose, seen=dirs))
        self.restart(dirs)

    def close(self, word: str) -> tuple[int, list[str]] | None:
        """End the construct `word` closes. A place to go on from: a loop that moved runs twice.

        None also when nothing it could close is open (a case pattern's own parenthesis).
        """
        if not self.frames or self.frames[-1].kind not in _CLOSES[word]:
            return None
        frame = self.frames.pop()
        seen = frame.seen | self.flow.ok | self.flow.bad
        if word == "done" and seen != frame.entry and not frame.again:
            frame.again, frame.seen = True, seen
            self.frames.append(frame)
            self.restart(seen)
            return frame.start, frame.words
        ok, bad = (seen, seen) if frame.loose else (self.flow.ok, self.flow.bad)
        if frame.subshell:
            ok = bad = frame.entry
        self.settle(frame.op, frame.before, ok, bad)
        return -1, []

    def branch(self, word: str) -> None:
        """``then`` and ``do`` follow a condition that held; the others can follow any part."""
        kind, seen = (self.frames[-1].kind, self.frames[-1].seen) if self.frames else ("", Dirs())
        held = word in ("then", "do") and kind != "until"
        self.restart(self.flow.ok if held else seen | self.flow.bad)

    def segment(self, i: int) -> int:
        """Run segment `i`; the index of the next one."""
        seg = self.segs[i]
        words = list(seg.tokens)
        dirs = self.joined()[3]
        self.guard.expansions(seg, dirs)
        if not words:
            self.command([], seg, negated=False)
        negated = False
        while words:
            word, words = words[0], words[1:]
            if word in _OPENERS:
                loops = word in ("for", "select")
                self.push(word, i, [] if loops else words)
                if loops:
                    self.guard.bind_loop(words, dirs)
                if loops or word == "case":
                    break
            elif word in _BRANCHES:
                self.branch(word)
            elif word in _CLOSES:
                if (jump := self.close(word)) and jump[0] >= 0:
                    i, words = jump
                    seg = self.segs[i]
            elif word == "!":
                negated = True
            elif word == "function":
                self.defines, words = True, words[1:]
            else:
                self.command([word, *words], seg, negated=negated)
                break
        return i + 1

    def command(self, words: list[str], seg: Any, *, negated: bool) -> None:
        piped, op, before, dirs = self.joined()
        if words[:1] == ["set"] and self.guard.depth and any("e" in w for w in _short(words)):
            self.errexit = True  # not at the top: the harness runs that text where -e is ignored
        ok, bad = self.guard.run(words, seg, dirs)
        if piped:
            ok = bad = dirs
        self.settle(op, before, *((bad, ok) if negated else (ok, bad)))


# ── the commands themselves ───────────────────────────────────────────────────


@dataclass
class _Guard:
    shell: Any  # the killguard module: its shell parser and word tables
    checkout: _Checkout
    concerned: bool  # the command names the checkout, or starts in it
    values: dict[str, list[str]] = field(default_factory=dict)  # every value a variable is given
    seen: Dirs = field(default_factory=Dirs)  # every directory the command can move to
    found: dict[str, None] = field(default_factory=dict)  # the refusals, in order
    depth: int = -1

    def walk(self, text: str, cwds: Dirs, *, errexit: bool = False) -> _Flow:
        """Judge one command string run from any of `cwds`."""
        same = _Flow(cwds, last=cwds)
        parsed = self.shell._parse(text) if self.depth < self.shell._DEPTH_MAX else None  # noqa: SLF001 our own parser
        if parsed is None:
            if self.concerned and self.names_git(text):
                self.refuse_unknown()
            return same
        segs = parsed
        self.depth += 1
        self.seen |= cwds
        flow = _Script(self, segs, cwds, errexit=errexit).run()
        if any(_FUNCTION.search(s.seps) or "function" in s.tokens for s in segs):
            # a function runs wherever it is called
            _Script(self, segs, self.seen, errexit=errexit).run()
            flow = _Flow(self.seen, last=self.seen)
        self.depth -= 1
        return flow

    def names_git(self, text: str) -> bool:
        return bool(self.shell._names(_GIT_WORD, text))  # noqa: SLF001

    def refuse_unknown(self) -> None:
        self.found[
            f"cannot tell whether this git command writes in {self.checkout.root}, the checkout "
            f"the live cct runs from: use literal paths and join the steps with &&; {_DEPLOY}"
        ] = None

    # words and variables

    def expansions(self, seg: Any, cwds: Dirs) -> None:
        """What the shell runs and sets while it expands a command's words."""
        for name, value in seg.sets:
            self.bind(f"{name}={value}", cwds)
        for text in seg.subs:
            self.walk(text, cwds)

    def bind(self, word: str, cwds: Dirs) -> bool:
        """Record a ``NAME=value`` word; False when it is none."""
        m = self.shell._ASSIGN.fullmatch(word)  # noqa: SLF001
        if m is None:
            return False
        name, plus, value = m.groups()
        self.learn(name, [_UNKNOWN] if plus else self.expand_all(value, cwds))
        return True

    def learn(self, name: str, values: list[str]) -> None:
        known = self.values.setdefault(name, [])
        known += [v for v in dict.fromkeys(values) if v not in known]

    def bind_loop(self, words: list[str], cwds: Dirs) -> None:
        """``for NAME in a b``: NAME is each of the words, and of what they match on disk."""
        for word in words[2:]:
            for cwd in sorted(cwds):
                for value in self.expand(word, cwd):
                    split = _REF.search(word) and not _SHELL_OPEN.search(value)
                    for part in value.split() if split else [value]:
                        self.learn(words[0], self.on_disk(part, cwd))

    def on_disk(self, word: str, cwd: str) -> list[str]:
        return [m for w in _braces(word) for m in self.checkout.matches(w, cwd)]

    def expand_all(self, word: str, cwds: Dirs) -> list[str]:
        return list(dict.fromkeys(v for c in sorted(cwds) for v in self.expand(word, c)))

    def expand(self, word: str, cwd: str) -> list[str]:
        """Every value `word` can have; what stays unknown keeps its ``$``."""
        out, pos = [""], 0
        for m in _REF.finditer(word):
            name = m.group(1) or m.group(2)
            values = self.values.get(name) or [os.environ.get(name, m.group(0))]
            if name == "PWD":
                values = [cwd]
            out = [o + word[pos : m.start()] + v for o in out for v in values]
            pos = m.end()
            if len(out) > _VALUES_MAX:
                return [_UNKNOWN]
        return [os.path.expanduser(o + word[pos:]) for o in out]

    def move(self, cwds: Dirs, word: str) -> Dirs:
        return frozenset(
            _join(c, path)
            for c in cwds
            for v in self.expand(word, c)
            for path in self.on_disk(v, c)
        )

    # one command position

    def run(self, words: list[str], seg: Any, cwds: Dirs) -> tuple[Dirs, Dirs]:
        """Judge one command; the directories after it, by success and by failure."""
        while words and (words[0] in ("command", "builtin") or self.bind(words[0], cwds)):
            words = words[1:]
        if not words:
            return cwds, cwds
        head, args = words[0], words[1:]
        if _REF.search(head) or "`" in head or "$(" in head or "${" in head:
            self.run_value(head, args, seg, cwds)
            return cwds, cwds
        base = os.path.basename(head)
        if base in _LEAVES:
            return Dirs(), Dirs()
        if base in ("cd", "pushd", "popd"):
            return self.change_dir(base, args, cwds)
        if base == "eval":
            flow = self.payload(" ".join(args), cwds)
            return flow.ok, flow.bad
        self.other(base, args, seg, cwds)
        return cwds, cwds

    def other(self, base: str, args: list[str], seg: Any, cwds: Dirs) -> None:
        """A command that leaves the shell's own directory alone."""
        if base == "git":
            self.git(args, cwds)
        elif base in _DECLARES:
            for word in args:
                self.bind(word, cwds)
        elif base in self.shell._SHELLS:  # noqa: SLF001
            self.shell_code(args, seg, cwds)
        elif base == "trap":
            self.payload(" ".join(args[:1]), cwds)
        elif base not in self.shell._PLAIN:  # noqa: SLF001
            self.wrapper(base, args, seg, cwds)

    def run_value(self, head: str, args: list[str], seg: Any, cwds: Dirs) -> None:
        """``G="git -C x"; $G merge``: the command is one of the variable's values."""
        for value in self.expand_all(head, cwds):
            if not _OPEN.search(value):
                self.run([*value.split(), *args], seg, cwds)
                continue
            self.wrapper("", args, seg, cwds)  # ${SUDO:-} git merge
            verb = next((a for a in args if not a.startswith("-")), "")
            words = [value, *args]
            like_git = self.names_git(value) or not _VERBS.isdisjoint(args)
            named = any(self.checkout.named_in(" ".join(words), c) for c in cwds)
            if os.path.basename(verb) != "git" and (like_git or named):
                # ${GIT:-git} merge, $(command -v git) merge; its own words can hold a -C
                inside = like_git and any(self.checkout.named_in(value, c) for c in cwds)
                self.git(args, cwds | {_UNKNOWN} if inside else cwds)

    def change_dir(self, base: str, args: list[str], cwds: Dirs) -> tuple[Dirs, Dirs]:
        operands = [a for a in args if a == "-" or not a.startswith("-")]
        if base == "popd" or operands == ["-"] or (base == "pushd" and not operands):
            return self.seen, cwds
        ok: set[str] = set()
        bad: set[str] = set()
        for cwd in cwds:
            for path in self.move(frozenset([cwd]), (operands or ["~"])[0]):
                ok.add(path if _OPEN.search(path) else os.path.normpath(path))
                if not os.path.isdir(path):
                    bad.add(cwd)  # it may fail, and leave the shell where it was
        self.seen |= ok
        return frozenset(ok), frozenset(bad)

    def payload(self, text: str, cwds: Dirs, *, errexit: bool = False) -> _Flow:
        """Code in an argument: walked as written, or as each value of a lone variable."""
        flow = _Flow(cwds, last=cwds)
        for value in self.expand(text, "") if _REF.fullmatch(text) else [text]:
            flow = self.walk(value, cwds, errexit=errexit)
        return flow

    def shell_code(self, args: list[str], seg: Any, cwds: Dirs) -> None:
        """A shell: its ``-c`` text, or the script on its stdin."""
        has_c, stdin, operands = self.shell._shell_args(args)  # noqa: SLF001
        errexit = any("e" in flag for flag in _short(args[: len(args) - len(operands)]))
        texts = operands[:1] if has_c else []
        if stdin and not has_c:
            texts = list(seg.heredocs)
            for stage in seg.producer:
                echoes = stage.tokens[:1] in (["echo"], ["printf"])
                texts += [*stage.heredocs, *([" ".join(stage.tokens[1:])] if echoes else [])]
        for text in texts:
            self.payload(text, cwds, errexit=errexit)

    def wrapper(self, base: str, args: list[str], seg: Any, cwds: Dirs) -> None:
        """sudo, env, timeout, xargs, find -exec, any unknown command: git among its words."""
        runs = {"git", "eval", *self.shell._SHELLS}  # noqa: SLF001
        i = next((i for i, a in enumerate(args) if os.path.basename(a) in runs), len(args))
        before = [base, *args[:i]]
        if {"env", "sudo"} & set(map(os.path.basename, before)):
            for k, word in enumerate(before):
                flag, eq, value = word.partition("=")
                if flag in _CHDIRS:
                    cwds = self.move(cwds, value if eq else "".join(before[k + 1 : k + 2]))
        for word in before:
            self.bind(word, cwds)
        if i < len(args):
            self.run(args[i:], seg, cwds)
        elif base in self.shell._PREFIX_SIMPLE | self.shell._LEADS_TO_KILL:  # noqa: SLF001
            for word in args:  # flock x -c '...', su -c '...', watch '...'
                if " " in word and self.names_git(word):
                    self.payload(word, cwds)

    def git(self, args: list[str], cwds: Dirs) -> None:
        """Refuse a git command that can write in the protected checkout."""
        places: list[str] = []
        whole, start = args, cwds
        while args and args[0].startswith(("-", "$")):
            if args[0].startswith("$"):  # git $OPTS merge: each value it can have
                values = self.expand(args[0], "")
                if any(_OPEN.search(v) for v in values):
                    break
                for v in values:
                    self.git([*whole[: len(whole) - len(args)], *v.split(), *args[1:]], start)
                return
            flag, eq, value = args[0].partition("=")
            args = args[1:]
            if flag in _PLACE_FLAGS | _VALUED_FLAGS | {"-C"} and not eq:
                value, args = "".join(args[:1]), args[1:]
            if flag == "-C":
                cwds = self.move(cwds, value)
            elif flag in _PLACE_FLAGS:
                places.append(value)
            elif m := _CORE_WORKTREE.fullmatch(value if flag == "-c" else ""):
                places.append(m.group(1))
        allowed = _ALLOWED.get(args[0]) if args else None
        if args and not (allowed and allowed(args[1:])):
            self.judge(args[0], places, cwds)

    def judge(self, verb: str, places: list[str], cwds: Dirs) -> None:
        """Refuse the writing `verb` when a directory it acts on is, or may be, protected."""
        for name in _GIT_ENV:
            places += self.values.get(name) or filter(None, [os.environ.get(name)])
        held = {self.checkout.holds(d) for d in cwds.union(*(self.move(cwds, p) for p in places))}
        if True in held:
            root = self.checkout.root
            self.found[
                f"'git {verb}' can run in {root}, the checkout the live cct runs from, and "
                f"would change it: work in a worktree of it (git -C {root} worktree add <absolute "
                f"path>) and join the steps with && so a failed step stops the rest; {_DEPLOY}"
            ] = None
        elif None in held and self.concerned:
            self.refuse_unknown()


def refusals(command: str, *, cwd: str, module_file: str, shell: Any) -> list[str]:
    """Why `command`, run from `cwd`, may not run (empty list = allowed).

    `module_file` lies in the protected checkout; `shell` is the killguard module.
    """
    root = checkout_root(module_file)
    if root is None:
        return []  # not a git checkout (an installed package): nothing to protect
    checkout = _Checkout(root)
    concerned = checkout.named_in(command, cwd) or checkout.holds(cwd) is True
    guard = _Guard(shell, checkout, concerned)
    guard.walk(command, frozenset([cwd]))
    return list(guard.found)
