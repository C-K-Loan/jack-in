"""CLI-HARDEN (a): the command registry is the single source of truth.

The KEY acceptance pin (USER's): a test that DIFFS the registry against every
subcommand main() actually dispatches AND against the rendered --help. It goes
RED if a subcommand exists in one place but is absent from another — the drift
that let --help omit heartbeat/journal/top/... and left restart/top out of the
typo-guard.
"""

from __future__ import annotations

import os

import pytest

from cct import cli, commands, legacy, names
from cct.errors import CctError

pytestmark = pytest.mark.srcscan  # source-scanning test: runs in `make prepush`

# Internal, underscore-prefixed entrypoints are dispatched but deliberately not
# user-facing: excluded from --help + the typo-guard, so excluded from the diff.
_INTERNAL = (
    "_hb-loop",
    "_hb-beat",
    "_hb-expire",
    "_hb-status",
    "_batch-recv",  # M24f: a relayed batch of sends in one process
    "_daemon",  # cct-46: the per-host poll helper (systemd user unit)
    "_kill-exec",
    "_relaunch",
    "_rename-when-ready",
    "_clip-shim",
    "_clip-read",
    "_pty-holder",
    "_dbq-drain",  # #122: the detached DB write-queue drainer
    "_index-build",  # the detached title-index builder
    "_cell-snapshot",  # one cell's opencode.db snapshot, in a child the backup can stop
    "_transcript-store",  # the transcript backup destination worker
)


def _dispatched_subcommands() -> set[str]:
    """Every first word main() routes to a handler: the keys of cli._DISPATCH."""
    return set(cli._DISPATCH)


def _help_subcommands() -> set[str]:
    """The subcommand names rendered as `cct <name> ...` lines in the generated section.

    Parses commands.render_subcommands() (the authoritative generated help), NOT the
    hand-written SPAWN/ATTACH header — whose pseudo-entries (`cct <role>`, the bare
    `cct  project from $PWD` prose) are not subcommands.
    """
    out: set[str] = set()
    for line in commands.render_subcommands().splitlines():
        s = line.strip()
        if s.startswith("cct "):
            out.add(s[len("cct ") :].split()[0])
    return out


def test_cli_registry_matches_dispatch():
    """SOURCE-OF-TRUTH PIN: registry known-set == main()'s dispatched subcommands.

    Falsification 'reg-orphan': add a Command to commands.COMMANDS with no matching
    cli._DISPATCH key -> known_subcommands() gains it, dispatched doesn't -> RED.
    Falsification 'dispatch-orphan': add a "zzz" key to cli._DISPATCH with no registry
    entry -> dispatched gains it, known_subcommands() doesn't -> RED.
    Falsification 'dangling-handler': point a key at a name cli does not define -> RED
    here, instead of a KeyError the first time someone types that subcommand.
    """
    dispatched = {s for s in _dispatched_subcommands() if not s.startswith("_")}
    assert dispatched == set(commands.known_subcommands())
    # and the internal ones really are all underscore-prefixed (nothing public hidden)
    assert {s for s in _dispatched_subcommands() if s.startswith("_")} == set(_INTERNAL)
    assert [n for n in cli._DISPATCH.values() if not callable(getattr(cli, n, None))] == []


def test_cli_help_lists_every_public_command():
    """--help lists every public command exactly once, and nothing extra.

    Falsification 'help-drift': revert USAGE_TEXT's subcommand section to a
    hand-written subset (drop heartbeat) -> the generated section is no longer a
    substring of USAGE_TEXT -> RED. This is USER's headline "--help has no heartbeat
    data" turned into a standing pin.
    """
    # WIRING: --help actually embeds the generated section (not a hand-written list)
    assert commands.render_subcommands() in cli.USAGE_TEXT
    # every public command appears exactly once in the generated section, nothing extra
    assert _help_subcommands() == {c.name for c in commands.COMMANDS}
    # the concrete regression that started this: heartbeat MUST be documented
    assert "heartbeat" in _help_subcommands() and "cct heartbeat" in cli.USAGE_TEXT
    # aliases are shown parenthetically, never as their own top-level entry
    assert "dm" not in _help_subcommands()


def test_cli_known_derives_from_registry_and_every_verb_is_reserved():
    """restart + top are known; EVERY registered verb and alias is a reserved session name."""
    assert {"restart", "top"} <= set(cli._KNOWN_SUBCOMMANDS)
    assert set(cli._KNOWN_SUBCOMMANDS) == set(commands.all_names())
    assert commands.all_names() <= names.RESERVED  # the 27-verbs-valid-as-names bug
    assert names.RESERVED - commands.all_names() == set(names.RETIRED)
    for verb in ("restart", "inbox", "move", "draft", "db", "run", "verify"):
        assert names.is_reserved(verb)
        with pytest.raises(CctError, match=f"'{verb}' is a reserved name"):
            names.validate_spawn_name(verb)


def test_commands_registry_wellformed():
    """Registry hygiene: unique names, no name/alias collisions, every field filled."""
    pub = tuple(c.name for c in commands.COMMANDS)
    assert len(pub) == len(set(pub))  # names unique
    all_words = list(pub) + [a for c in commands.COMMANDS for a in c.aliases]
    assert len(all_words) == len(set(all_words))  # aliases don't collide with names/each other
    for c in commands.COMMANDS:
        assert c.name and c.group and c.blurb  # args may be ""; the rest required


def test_render_subcommands_groups_and_aliases():
    """render_subcommands groups in first-seen order and annotates aliases."""
    rendered = commands.render_subcommands()
    assert "COORDINATE" in rendered and "MAINTENANCE" in rendered
    # COORDINATE (first group) renders before MAINTENANCE (last)
    assert rendered.index("COORDINATE") < rendered.index("MAINTENANCE")
    # the alias is annotated on its owner's line, not given its own entry
    assert "(alias: dm)" in rendered


def test_the_colliding_verbs_each_point_at_their_neighbour():
    """Fable #21: six 'bring back' spellings and two set-fleet verbs say which one this is not."""
    blurb = {c.name: c.blurb for c in commands.COMMANDS}
    pointers = {
        "restore": "cct recover",
        "recover": "cct restore",
        "unarchive": "cct transcripts restore",
        "set-fleet": "cct account set-fleet",
        "account": "cct set-fleet",
        "transcripts": "cct restore",
    }
    for verb, other in pointers.items():
        assert other in blurb[verb], (verb, other)


needs_surface_doc = pytest.mark.skipif(
    not os.path.exists(os.path.join(os.path.dirname(__file__), "..", "CLI-AND-TOOL-SURFACE.md")),
    reason="this tree has no CLI-AND-TOOL-SURFACE.md",
)


@needs_surface_doc
def test_the_surface_doc_names_every_registered_verb_and_no_removed_one():
    """Fable #15: the doc missed 24 verbs and documented `cct a2a`, which does not exist."""
    import os
    import re

    doc = open(os.path.join(os.path.dirname(__file__), "..", "CLI-AND-TOOL-SURFACE.md")).read()
    for verb in tuple(c.name for c in commands.COMMANDS):
        assert re.search(r"cct " + re.escape(verb) + r"\b", doc), (
            f"{verb} is not in the surface doc"
        )
    assert "a2a" not in doc


# Words that look like flags in a section's table but are not that verb's flags: send-human shares
# send's parser; sweep's table quotes process command lines; org's A14b section covers set-isolation
# and friends (parsed in cct/orgs.py); grid's section also holds `engines [--json]`; `--flag`,
# `--help` and `-shaped` are prose in send's rows.
_SURFACE_DOC_NOT_FLAGS = {
    "send": {"--flag", "--help", "-shaped"},
    "send-human": {"--fast", "--file"},
    "sweep": {"--cct-dir", "--resume", "--session-id", "--user", "-I", "-L", "-S", "-c"},
    "org": {"--agent", "--apply", "--fleet", "--json"},
    "grid": {"--json"},
}


@needs_surface_doc
def test_every_flag_the_surface_doc_gives_a_verb_is_one_the_verb_has():
    """Fable B18: the doc's per-verb tables are checked against the verb's help and parser.

    The name check above passed while `cct adopt` was documented with `--fleet`, `--tag` and
    `--force`, which its parser refuses. For every `## A<n>. cct <verb>` section, each flag in the
    heading and the table rows must appear in the verb's registry synopsis, its full usage text or
    the flag literals of its handler.
    """
    import ast
    import inspect
    import os
    import re

    flag = r"(?<![\w-])(--?[a-zA-Z][\w-]*)"
    doc = open(os.path.join(os.path.dirname(__file__), "..", "CLI-AND-TOOL-SURFACE.md")).read()
    doc = doc[: doc.index("# B. Current")]
    tree = ast.parse(inspect.getsource(cli))
    funcs = {n.name: n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    rows = {c.name: c for c in commands.COMMANDS}

    def literals(handler):
        return {
            n.value
            for n in ast.walk(funcs[handler])
            if isinstance(n, ast.Constant) and isinstance(n.value, str)
        }

    stale = {}
    checked = []
    for sec in re.split(r"\n(?=## )", doc):
        lines = sec.split("\n")
        m = re.match(r"## A\w+\. `cct ([a-z][\w-]*)", lines[0])
        if not m or m.group(1) not in rows:
            continue
        verb = m.group(1)
        checked.append(verb)
        known = set(re.findall(flag, rows[verb].args + commands.USAGES.get(verb, "")))
        known |= literals(cli._DISPATCH[verb])
        shown = set(re.findall(flag, " ".join([lines[0]] + [x for x in lines if x[:1] == "|"])))
        stale[verb] = sorted(shown - known - _SURFACE_DOC_NOT_FLAGS.get(verb, set()))
    assert {"adopt", "peek", "send", "task"} <= set(checked)
    assert {v: f for v, f in stale.items() if f} == {}


# Flags that a handler spells but no user types: the outbox retrier's own re-entry points.
_INTERNAL_FLAGS = {"--replay", "--retry", "--revive"}
# Old spellings this installation still reads (cct/legacy-names.json): parsed, not in the synopsis.
_OLD_FLAGS = set(legacy.renamed("flags"))


def test_every_flag_a_handler_parses_is_in_that_verbs_synopsis():
    """Fable #2: the help line is checked against the PARSER's own flag literals, for every verb.

    A flag that works but is missing from `cct <verb> --help` is invisible to the agents that read
    it. The synopsis is the registry row plus the verb's full USAGES text (one copy of each).
    """
    import ast
    import inspect
    import re

    tree = ast.parse(inspect.getsource(cli))
    funcs = {n.name: n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    rows = {c.name: c for c in commands.COMMANDS}

    def usages(verb):
        return commands.USAGES.get(verb, "")

    def parsed_flags(handler):
        return (
            {
                n.value
                for n in ast.walk(funcs[handler])
                if isinstance(n, ast.Constant)
                and isinstance(n.value, str)
                and re.fullmatch(r"--?[a-zA-Z][\w-]*", n.value)
                and not n.value.startswith("--_")
            }
            - _INTERNAL_FLAGS
            - _OLD_FLAGS
        )

    # a comprehension, not a loop with an `if missing:` arm: when nothing is missing (the passing
    # case) a loop's body is a line that never runs, and the gate measures test files too
    missing = {
        verb: sorted(f for f in parsed_flags(handler) if f not in rows[verb].args + usages(verb))
        for verb, handler in cli._DISPATCH.items()
        if verb in rows and handler in funcs
    }
    gaps = {verb: flags for verb, flags in missing.items() if flags}
    assert gaps == {}


def test_help_for_prints_the_full_usage_of_the_verbs_that_have_one():
    assert commands.USAGES["task"] in commands.help_for("task")
    assert commands.help_for("ls").count("cct ls") == 1  # no full text: just the row
    assert set(commands.USAGES) <= commands.all_names()
