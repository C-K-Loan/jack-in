"""zsh completion: same behaviour as the bash one (subcommands, names, dash-part fallback)."""

import os
import re
import shutil
import subprocess
import sys

import pytest
from conftest import REPO

ZSH = os.path.join(os.path.dirname(__file__), "..", "etc", "completion", "cct.zsh")
BASH = os.path.join(os.path.dirname(__file__), "..", "etc", "completion", "cct.bash")
INSTALL = os.path.join(os.path.dirname(__file__), "..", "etc", "completion", "install-zsh.sh")
needs_zsh = pytest.mark.skipif(shutil.which("zsh") is None, reason="zsh not installed")


def _words(text, pattern):
    return set(re.search(pattern, text, re.DOTALL).group(1).split())


def test_zsh_01_the_subcommand_and_engine_lists_match_the_bash_file():
    bash, zsh = open(BASH).read(), open(ZSH).read()
    assert _words(bash, r'local subcmds="([^"]+)"') == _words(zsh, r"_cct_subcmds=\(([^)]+)\)")
    for lst in ("claude codex opencode agy gemini pi qwen crush goose aider", "forever off status"):
        assert lst in bash and lst in zsh
    verbs = r"send\|switch\|peek\|kill\|rename\|restart\|tag\|move\|archive\|unarchive"
    more = r"\|draft\|paste\|model\|answer\|set-fleet\|role"
    assert re.search(verbs + more + r"\)", bash)
    assert re.search(verbs + more + r"\|--from", zsh)


def test_zsh_05_the_verb_lists_equal_the_command_registry():
    """Fable #5: the hand-typed lists had lost 27 verbs; the registry is the source."""
    # a fresh interpreter: a plugin loaded earlier in this worker appends ITS verbs to
    # commands.COMMANDS, and the completion files list the core's
    code = "from cct import commands\nprint(*(c.name for c in commands.COMMANDS))"
    out = subprocess.run(
        [sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True, check=True
    ).stdout
    want = set(out.split()) - {"pty-host"}  # the internal pen holder stays out
    bash, zsh = open(BASH).read(), open(ZSH).read()
    assert _words(bash, r'local subcmds="([^"]+)"') == want
    assert _words(zsh, r"_cct_subcmds=\(([^)]+)\)") == want


# zsh is absent on the gate hosts: these run on the Mac only, so their bodies are no-cover
@needs_zsh
def test_zsh_02_prefix_then_dash_part_fallback():  # pragma: no cover  # platform-exclusive
    def pick(word, *names):
        code = f'source {ZSH}; _cct_pick "{word}" {" ".join(names)}; print -l $reply'
        out = subprocess.run(["zsh", "-f", "-c", code], capture_output=True, text=True, check=True)
        return out.stdout.split()

    names = ("sonnet", "demo-net-worker-dev", "user-net-master")
    assert pick("net", *names) == ["demo-net-worker-dev", "user-net-master"]  # not "sonnet"
    assert pick("net", *names, "netflix") == ["netflix"]  # a prefix hit wins
    assert pick("NET", *names) == ["demo-net-worker-dev", "user-net-master"]
    assert pick("zzz", *names) == [] and pick("", "a", "b") == ["a", "b"]


# zsh is absent on the gate hosts: these run on the Mac only, so their bodies are no-cover
@needs_zsh
def test_zsh_03_dispatcher_names_engines_accounts():  # pragma: no cover  # platform-exclusive
    def run(words):
        code = (
            f"source {ZSH}; _cct_names() {{ print -l sonnet demo-net-worker-dev; }}; "
            'compadd() { print -r -- "$*"; }; '
            f"words=({words}); CURRENT=${{#words}}; _cct"
        )
        r = subprocess.run(["zsh", "-f", "-c", code], capture_output=True, text=True, check=True)
        return r.stdout.strip()

    assert run("cct send net") == "-U -- demo-net-worker-dev"
    assert run("cct ls --engine co") == "-U -- codex"
    assert run("cct switch x a") == "-U -- a"
    assert run("cct yolo o") == "-U -- off"
    assert run("cct kill") == "-U -- sonnet demo-net-worker-dev"  # empty word: every name


def test_zsh_04_the_installer_is_idempotent_and_replaces_the_old_bash_lines(tmp_path):
    rc = tmp_path / ".zshrc"
    rc.write_text(
        "export A=1\n# cct tab completion (bash script via bashcompinit) - x\n"
        "autoload -U +X bashcompinit && bashcompinit\nsource ~/.cct-completion.bash\nexport B=2\n"
    )
    env = {**os.environ, "HOME": str(tmp_path)}
    for _ in range(2):
        subprocess.run(["sh", INSTALL], env=env, check=True, capture_output=True)
    text = rc.read_text()
    assert text.count("# >>> cct zsh completion >>>") == 1
    assert "cct-completion.bash" not in text and "export A=1" in text and "export B=2" in text
    assert "source ~/.cct-completion.zsh" in text and (tmp_path / ".zshrc.cct-bak").exists()
