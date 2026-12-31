"""The checkout guard: git writes are refused in the checkout the hook loads from.

The checkouts here are bare folder shapes in tmp_path (a ``.git`` folder, a linked worktree's
``.git`` file); no git command is ever run.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys

import pytest

from cct import checkoutguard as C
from cct import killguard as K
from cct import secretprov
from cct.config import Config

WRITE, UNKNOWN = "would change it", "cannot tell"


@pytest.fixture
def lab(tmp_path, monkeypatch):
    """{L} the live checkout, {W} a linked worktree, {O} another repo, {P} a plain folder,
    {N} a path that does not exist, {A} a link to the live checkout."""
    for name in C._GIT_ENV:
        monkeypatch.delenv(name, raising=False)
    base = os.path.realpath(tmp_path)
    dirs = {k: os.path.join(base, v) for k, v in _NAMES.items()}
    for sub in ("live-cct/.git/worktrees/w1", "live-cct/cct", "other/.git", "plain", "wt/w1"):
        os.makedirs(os.path.join(base, sub))
    with open(os.path.join(dirs["W"], ".git"), "w", encoding="utf-8") as fh:
        fh.write(f"gitdir: {dirs['L']}/.git/worktrees/w1\n")
    os.symlink(dirs["L"], dirs["A"])
    monkeypatch.setattr(secretprov, "own_home", lambda: dirs["P"])  # never the real account's
    monkeypatch.setenv("HOME", dirs["P"])
    monkeypatch.setenv("CKG_LIVE", dirs["L"])
    return dirs


_NAMES = {
    "L": "live-cct",
    "W": "wt/w1",
    "O": "other",
    "P": "plain",
    "N": "wt/new",
    "A": "alias",
    "B": ".",
}


def fill(text, lab):
    for key, path in lab.items():
        text = text.replace("{" + key + "}", path)
    return text


def judge(lab, cwd, command):
    module = os.path.join(lab["L"], "cct", "killguard.py")
    return C.refusals(
        fill(command, lab), cwd=os.path.normpath(lab[cwd]), module_file=module, shell=K
    )


REFUSED = [  # (the folder the shell is in, the command, what the refusal says)
    # in the checkout, a folder of it, or through a link to it
    ("L", "git merge abc123", WRITE),
    ("L", "/usr/bin/git merge abc123", WRITE),
    ("P", "cd {L}/cct && git commit -am x", WRITE),
    ("P", "cd {A} && git merge x", WRITE),
    ("P", "cd {L}; git merge x", WRITE),
    ("P", "cd {L}\ngit merge x", WRITE),
    ("P", "cd -P -- {L} && git merge x", WRITE),
    ("P", "command cd {L} && git merge x", WRITE),
    ("P", "pushd {L} && git merge x", WRITE),
    ("P", "cd .. && cd live-cct && git merge x", WRITE),
    ("P", "cd {L}/.git && git gc", WRITE),
    # named by a flag or a variable of git
    ("P", "git -C {L} merge x", WRITE),
    ("P", "git -C {B} -C live-cct reset --hard", WRITE),
    ("P", "git --no-pager -c a.b=c -C {L} stash", WRITE),
    ("P", "git --git-dir={L}/.git update-ref refs/heads/main x", WRITE),
    ("P", "git --git-dir {L}/.git gc", WRITE),
    ("O", "git --work-tree={L} checkout -- .", WRITE),
    ("O", "git --work-tree {L} checkout -- .", WRITE),
    ("O", "git -c core.worktree={L} checkout -- .", WRITE),
    ("P", "GIT_DIR={L}/.git git gc", WRITE),
    ("P", "export GIT_DIR={L}/.git; git gc", WRITE),
    ("O", "env GIT_WORK_TREE={L} git checkout -- .", WRITE),
    ("O", "GIT_INDEX_FILE={L}/.git/index git add .", WRITE),
    # the incident: a step before failed, so the shell never left the checkout
    ("L", "git worktree add {N} x; cd {N}; git merge x", WRITE),
    ("L", "git worktree add {N} x\ncd {N}\ngit merge x", WRITE),
    ("P", "cd {L} && git worktree add {N} x; cd {N}; git merge x", WRITE),
    ("L", "git worktree add {N} x && cd {N}; git merge x", WRITE),
    ("L", "cd {N} || git merge x", WRITE),
    ("L", "! cd {N} && git merge x", WRITE),
    ("L", "bash <<'X'\ncd {N}\ngit merge x\nX", WRITE),
    ("L", "bash -e <<'X'\ncd {N} && ls\ngit merge x\nX", WRITE),
    # a cd that does not outlive its subshell, pipeline or background job
    ("L", "(cd {W}); git merge x", WRITE),
    ("L", "(cd {W} && git merge x) && git merge x", WRITE),
    ("L", "ls | cd {W}; git merge x", WRITE),
    ("L", "cd {W} | ls; git merge x", WRITE),
    ("L", "ls | { cd {W}; }; git merge x", WRITE),
    ("L", "cd {W} & git merge x", WRITE),
    ("P", "(cd {L} && git merge x)", WRITE),
    ("P", "{ cd {L}; git merge x; }", WRITE),
    # every command position
    ("L", "ls | git apply", WRITE),
    ("L", "true &&\ngit merge x", WRITE),
    ("L", "> out && git merge x", WRITE),
    ("L", "false || git merge x", WRITE),
    ("L", "if git merge x; then ls; fi", WRITE),
    ("L", "if ls; then git merge x; else ls; fi", WRITE),
    ("P", "if ls; then cd {L}; fi; git merge x", WRITE),
    ("L", "if ls; then cd {W}; else git merge x; fi", WRITE),
    ("L", "until cd {N}; do git merge x; done", WRITE),
    ("P", "for d in {W} {L}; do git -C $d merge x; done", WRITE),
    ("P", "for d in a b; do git merge x; cd {L}; done", WRITE),
    ("P", "while git merge x; do cd {L}; done", WRITE),
    ("L", "case a in b) cd {W};; a) git merge x;; esac", WRITE),
    ("P", "f() { git merge x; }; cd {L}; f", WRITE),
    ("L", "f() { cd {W}; }; git merge x", WRITE),
    ("L", "function f { cd {W}; }; git merge x", WRITE),
    ("L", "echo $(git merge x)", WRITE),
    ("L", 'x="`git merge x`"', WRITE),
    ("L", "echo ${x:=$(git merge x)}", WRITE),
    ("L", "bash -c 'git merge x'", WRITE),
    ("P", "bash -lc 'cd {L} && git merge x'", WRITE),
    ("L", "C='git merge x'; bash -c \"$C\"", WRITE),
    ("L", "eval git merge x", WRITE),
    ("P", "eval cd {L}; git merge x", WRITE),
    ("L", "echo 'git merge x' | sh", WRITE),
    ("L", "cat <<X | bash\ngit merge x\nX", WRITE),
    ("L", "trap 'git merge x' EXIT", WRITE),
    ("L", "timeout 5 git merge x", WRITE),
    ("L", "ls | xargs git add", WRITE),
    ("L", "find . -name a -exec git add {} +", WRITE),
    ("L", "flock /tmp/l -c 'git merge x'", WRITE),
    ("P", "env -C {L} git merge x", WRITE),
    ("P", "sudo --chdir={L} git merge x", WRITE),
    # values the text or the environment gives
    ("P", "D={L}; git -C $D merge x", WRITE),
    ("P", 'D={B}; cd "${D}/live-cct" && git merge x', WRITE),
    ("P", "git -C $CKG_LIVE merge x", WRITE),
    ("P", "git -C ~/../live-cct merge x", WRITE),
    ("L", "cd {P} && cd {L} && git -C $PWD merge x", WRITE),
    ("P", "G='git -C {L}'; $G merge x", WRITE),
    ("P", "O='-C {L}'; git $O merge x", WRITE),
    ("P", "V=merge; git --git-dir={L}/.git $V x", WRITE),
    ("L", "G=$(command -v git); $G merge x", WRITE),
    ("L", "$NOBODY git merge x", WRITE),
    ("L", "git $NOBODY", WRITE),
    ("L", "cd {W} && cd - && git merge x", WRITE),
    ("L", "cd {W} && popd; git merge x", WRITE),
    # what the text does not settle, in a command about this checkout
    ("L", "cd $NOBODY && git merge x", UNKNOWN),
    ("L", "cd $NOBODY/.. && cd sub && git merge x", UNKNOWN),
    ("L", "cd {W}; D={P}; D+=/x; cd $D && git merge x", UNKNOWN),
    ("P", "git -C {L} fetch && git -C {B}/$NOBODY merge x", UNKNOWN),
    ("P", "git -C {L} fetch && git -C /$NOBODY merge x", UNKNOWN),
    ("P", "git -C {L}/$NOBODY merge x", UNKNOWN),
    ("P", "ls {L}; ls | xargs -I{} git -C {} merge x", UNKNOWN),
    ("P", "git -C {L} merge 'x", UNKNOWN),
    ("L", "git merge 'x", UNKNOWN),
    ("B", "cd live-cct && git merge 'x", UNKNOWN),
    ("L", "echo $(case a in a) git merge x;; esac)", UNKNOWN),
    # globs and braces are matched on disk: the "all repos" loop from the parent folder
    ("B", "for d in */; do (cd $d; git pull); done", WRITE),
    ("B", "for d in */; do cd $d && git pull; cd ..; done", WRITE),
    ("P", "for d in {B}/*; do git -C $d merge x; done", WRITE),
    ("P", "for d in ../*; do git -C $d merge x; done", WRITE),
    ("B", "for d in *; do git -C {B}/$d merge x; done", WRITE),
    ("B", "for d in al*; do git -C $d merge x; done", WRITE),
    ("P", "cd {B}/l*e-cct && git merge x", WRITE),
    ("P", "git -C {B}/liv?-cct merge x", WRITE),
    ("P", "D={B}/live-*; cd $D && git merge x", WRITE),
    ("P", "git -C {B}/{other,live-{x,cct}} merge x", WRITE),
    ("B", "for d in {other,live-cct}; do git -C $d merge x; done", WRITE),
    ("B", "R='other live-cct'; for d in $R; do git -C $d merge x; done", WRITE),
    ("L", "cd none-* && git merge x", UNKNOWN),
    # a command word the text does not settle, that can be git
    ("L", "${GIT:-git} merge x", WRITE),
    ("P", "${GIT:-git} -C {L} merge x", WRITE),
    ("L", "${VCS:-x} -q merge x", WRITE),
    ("L", "$NOBODY merge x", WRITE),
    ("L", "$(cat tool) merge x", WRITE),
    ("L", "`cat tool` merge x", WRITE),
    ("L", "${CMD[@]} merge x", WRITE),
    ("L", "${TOOL:-x} {L}/file", WRITE),
    ("L", "${SUDO:-} git merge x", WRITE),
    ("P", "${GIT:-git -C {L}} merge x", UNKNOWN),
    # no comment opens this rule
    ("L", "git merge x  # cct-allow-kill the deploy", WRITE),
    ("L", "bash -c 'git merge x # cct-allow-kill the deploy'", WRITE),
    ("L", "git merge 'x # cct-allow-kill the deploy", UNKNOWN),
]

ALLOWED = [
    # the allow list, in the checkout
    ("L", "git worktree add --detach {N} x"),
    ("L", "git worktree remove {W} && git worktree prune && git worktree list"),
    ("P", "git -C {L} fetch github main"),
    ("L", "git fetch --prune --upload-pack=x"),
    ("L", "git status -sb; git log -3; git show x; git diff --stat"),
    (
        "L",
        "git diff --output-indicator-new=x",
    ),
    ("L", "git rev-parse HEAD; git reflog; git reflog show x; git ls-files -m"),
    ("L", "git branch --list; git branch -r -l 'x*'; git branch --list --format=x"),
    ("L", "git remote -v; git config --get a.b; git config --local --get a.b"),
    ("L", "git; git --version"),
    ("L", "V=status; git $V"),
    # another place: a worktree of the checkout, its git directory, another repo, no repo
    ("W", "git merge x && git commit -am y && git push"),
    ("L", "cd {W} && git merge x"),
    ("L", "cd {W}; git merge x"),
    ("L", "git -C {W} merge x"),
    ("P", "git --git-dir={L}/.git/worktrees/w1 gc"),
    ("O", "git merge {L}"),
    ("P", "git init"),
    # joined so that a failed step stops the rest
    ("L", "git worktree add {N} x && cd {N} && git merge x"),
    ("L", "cd {N} || exit 1; git merge x"),
    ("L", "cd {N} || { echo no; exit 1; }; git merge x"),
    ("L", "bash -e <<'X'\ncd {N}\ngit merge x\nX"),
    ("L", "bash <<'X'\nset -e\ncd {N}\ngit merge x\nX"),
    ("L", "(cd {W} && git merge x); git fetch"),
    ("L", "if cd {N}; then git merge x; fi"),
    ("L", "for n in a b; do cd {W} && git merge $n; done"),
    # unknown places in a command that is not about this checkout
    ("P", "cd $NOBODY && git merge x"),
    ("P", "git -C {L} fetch && git -C {P}/$NOBODY merge x"),
    ("P", "git merge 'x"),
    ("L", "echo 'x"),
    # git as text, and scripts, which are not read
    ("L", "echo git merge x; grep git merge"),
    ("L", "bash deploy.sh"),
    ("L", "su x; flock /tmp/l ls 'a b'"),
    ("L", "bash -c 'ls' && curl x | sh"),
    ("W", "git commit -m \"$(cat <<'X'\ngit -C {L} merge isn't run\nX\n)\""),
    # globs that match only other places
    ("B", "for d in wt/*; do (cd $d; git pull); done"),
    ("B", "cd oth?r && git merge x; git -C {plain,other} merge x"),
    # a command word that is not settled, but does not write here
    ("L", "${GIT:-git} status; $(command -v git) -C {W} merge x"),
    ("L", "${PY:-python3} -m pytest test; ${SUDO:-} git status {L}"),
    ("P", "${TOOL:-{L}/bin/tool} send x"),
    ("P", "${GIT:-git} merge x"),
]


@pytest.mark.parametrize(("cwd", "command", "want"), REFUSED)
def test_ckg_refused(lab, cwd, command, want):
    out = judge(lab, cwd, command)
    assert any(want in reason for reason in out), out
    assert all(lab["L"] in r and "\n" not in r and "allow" not in r for r in out)
    assert all("run it from a script in the deploy path" in r for r in out)


@pytest.mark.parametrize(("cwd", "command"), ALLOWED)
def test_ckg_allowed(lab, cwd, command):
    assert judge(lab, cwd, command) == []


@pytest.mark.parametrize(
    "form",
    [
        *("merge x", "checkout x", "switch x", "reset --hard", "cherry-pick x", "rebase x"),
        *("stash", "apply p", "am p", "add .", "commit", "pull", "push", "clean -fd", "rm x"),
        *("stash pop", "stash drop", "bisect start", "symbolic-ref HEAD x"),
        *("restore .", "gc", "update-ref a b", "tag x", "archive -o x HEAD"),
        *("worktree add -f -B main x", "worktree add --force -B main x", "worktree add -fB m x"),
        *("grep -O x", "grep -nOless x", "grep --open-files-in-pager=vi x"),
        *("stash list --output=x", "rev-list --output=x a", "range-diff --output=x a b c"),
        *("diff-tree --output x a b", "shortlog --output=x", "whatchanged --output=x"),
        *("worktree move a b", "worktree", "reflog expire", "reflog delete x"),
        *("branch", "branch x", "branch -D x", "branch --list -D x", "branch -f a b"),
        *("remote", "remote add a b", "config a b", "config --get a --unset b"),
        *("log --output=x", "show --outpu x", "diff --output x"),
        *("fetch -u o a:a", "fetch -fu o a:a", "fetch --update-head-ok o a:a", "an-alias"),
    ],
)
def test_ckg_every_other_verb_or_form_is_a_write(lab, form):
    assert len(judge(lab, "L", f"git {form}")) == 1
    assert judge(lab, "W", f"git {form}") == []


@pytest.mark.parametrize(
    "form",
    [
        *("merge-base --is-ancestor a b", "merge-tree --write-tree a b", "range-diff a b c"),
        *("cat-file -p x", "rev-list --count a..b", "grep -n x", "grep -eTODO", "blame f"),
        *("ls-tree -r x", "for-each-ref refs/heads", "show-ref x", "diff-tree -p x"),
        *("stash list", "branch --show-current", "describe --tags", "name-rev x", "shortlog -s"),
        *("whatchanged -1", "count-objects -v", "ls-remote o", "var GIT_EDITOR"),
        *("check-ignore f", "check-attr -a f", "worktree add -f x y", "worktree add -B b x y"),
    ],
)
def test_ckg_reading_is_allowed_in_the_checkout(lab, form):
    assert judge(lab, "P", f"git -C {{L}} {form}") == []


def test_ckg_a_huge_folder_or_brace_list_is_unknown(lab, monkeypatch):
    many = ",".join(f"v{i}" for i in range(C._VALUES_MAX + 1))
    assert UNKNOWN in judge(lab, "L", f"cd {{P}}/{{{many}}} && git merge x")[0]
    monkeypatch.setattr(C, "_MATCHES_MAX", 0)
    assert UNKNOWN in judge(lab, "L", "cd {B}/* && git merge x")[0]


def test_ckg_git_variables_of_the_session_count(lab, monkeypatch):
    monkeypatch.setenv("GIT_DIR", os.path.join(lab["L"], ".git"))
    assert judge(lab, "P", "git gc")


def test_ckg_too_many_values_are_unknown(lab):
    many = " ".join(f"v{i}" for i in range(C._VALUES_MAX + 1))
    out = judge(lab, "L", f"for d in {many}; do cd {{P}}/$d && git merge x; done")
    assert len(out) == 1 and UNKNOWN in out[0]


def test_ckg_a_checkout_that_is_itself_a_worktree(lab):
    """The hook can be wired from a linked worktree: that one is protected, with its git dir."""
    module = os.path.join(lab["W"], "cct", "killguard.py")

    def refused(command, cwd):
        return bool(C.refusals(fill(command, lab), cwd=lab[cwd], module_file=module, shell=K))

    assert refused("git merge x", "W")
    assert refused("git --git-dir={L}/.git/worktrees/w1 gc", "P")
    assert not refused("git merge x", "L")


def test_ckg_no_checkout_nothing_to_protect(lab):
    module = os.path.join(lab["P"], "cct", "killguard.py")
    assert C.checkout_root(module) is None
    assert C.refusals("git merge x", cwd=lab["P"], module_file=module, shell=K) == []


def test_ckg_unbalanced_control_words_do_not_crash(lab):
    assert judge(lab, "L", "fi; then git merge x")
    assert judge(lab, "L", "a) git merge x")


# ── through the hook ─────────────────────────────────────────────────────────


def _hook(command, **body):
    return K.hook_main(
        io.StringIO(json.dumps({"tool_name": "Bash", "tool_input": {"command": command}, **body}))
    )


def _reason(text):
    out = json.loads(text)["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny"
    return out["permissionDecisionReason"]


def test_ckg_hook_refuses_in_the_checkout_it_loads_from(lab, capsys, monkeypatch):
    monkeypatch.setattr(K, "__file__", os.path.join(lab["L"], "cct", "killguard.py"))
    shutil.copy(C.__file__, os.path.join(lab["L"], "cct"))
    assert _hook("git merge x", cwd=lab["L"]) == 0
    assert _reason(capsys.readouterr().out).startswith("cct checkoutguard: 'git merge' can run in ")
    monkeypatch.chdir(lab["L"])  # a harness that names no folder: the hook's own
    assert _hook("git merge x") == 0
    assert "checkoutguard" in _reason(capsys.readouterr().out)
    # the kill guard's old comment opens nothing here; a hidden git is looked at too
    for command in ("git merge x # cct-allow-kill y", "${VCS:-x} merge x"):
        assert _hook(command, cwd=lab["L"]) == 0
        assert "checkoutguard" in _reason(capsys.readouterr().out)
    for command, cwd in (("git merge x", lab["W"]), ("git status", lab["L"]), ("ls", lab["L"])):
        assert _hook(command, cwd=cwd) == 0
        assert capsys.readouterr().out == ""


def test_ckg_hook_crash_refuses_git_and_is_logged(lab, capsys, monkeypatch, tmp_path):
    """Allowed after a crash, one bug in the guard would open the live checkout silently."""
    monkeypatch.setenv("CCT_DIR", str(tmp_path / "state"))
    # no checkoutguard.py next to the module
    monkeypatch.setattr(K, "__file__", os.path.join(lab["L"], "cct", "killguard.py"))
    for command in ("git merge x", "g\\it merge x", "/usr/bin/git reset --hard", "G=git; $G pull"):
        assert _hook(command, cwd=lab["L"]) == 0
        reason = _reason(capsys.readouterr().out)
        assert reason.startswith("cct checkoutguard: the checkout guard failed"), command
    for command in ("ls $HOME", "cat $X/.git/config"):  # names no git: Bash goes on
        assert _hook(command, cwd=lab["L"]) == 0
        assert capsys.readouterr().out == "", command
    log = (tmp_path / "state" / "killguard.log").read_text(encoding="utf-8")
    assert "hook crashed, git refused | FileNotFoundError" in log and "git merge x" in log
    assert "hook failed open | FileNotFoundError" in log and "ls $HOME" in log


def _account_link(lab):
    """The account's `~/.local/bin/cct` points into the live checkout."""
    bindir = os.path.join(lab["P"], ".local", "bin")
    os.makedirs(bindir)
    os.symlink(os.path.join(lab["L"], "bin", "cct"), os.path.join(bindir, "cct"))


def _launch_from(checkout, monkeypatch, state):
    """Write the hook as a launch from `checkout` does; what its copy then refuses, run for real."""
    monkeypatch.setattr(K, "__file__", os.path.join(checkout, "cct", "killguard.py"))
    pkg = os.path.join(checkout, "cct")
    os.makedirs(pkg, exist_ok=True)
    for module in (K.hook_main, C.refusals):
        shutil.copy(module.__code__.co_filename, pkg)
    shim = K.write_hook_script(Config.from_env({"HOME": state, "CCT_DIR": state}))

    def refused(folder):
        call = {"tool_name": "Bash", "tool_input": {"command": "git merge x"}, "cwd": folder}
        r = subprocess.run(
            [sys.executable, shim],
            input=json.dumps(call),
            capture_output=True,
            text=True,
            timeout=60,
            env={**os.environ, "CCT_DIR": state},
        )
        assert r.returncode == 0
        return "checkoutguard" in r.stdout

    return refused


def _log(state):
    with open(os.path.join(state, "killguard.log"), encoding="utf-8") as fh:
        return fh.read()


def test_ckg_a_second_checkout_cannot_unprotect_the_live_one(lab, tmp_path, monkeypatch, capsys):
    """rev-sec's repro: a launch from another checkout with the live CCT_DIR."""
    _account_link(lab)
    state = str(tmp_path / "state")
    for launched_from in (lab["L"], lab["O"]):
        refused = _launch_from(launched_from, monkeypatch, state)
        assert refused(lab["L"]) and not refused(lab["O"])
    assert f"launch from {lab['O']}: the hook still protects {lab['L']}" in _log(state)
    assert capsys.readouterr().err == ""  # no fallback in use
    assert not os.path.exists(os.path.join(state, "hooks", "protected-checkout"))


def test_ckg_without_an_account_link_the_first_record_stands(lab, tmp_path, monkeypatch, capsys):
    state = str(tmp_path / "state")
    for launched_from in (lab["L"], lab["O"]):
        refused = _launch_from(launched_from, monkeypatch, state)
        assert refused(lab["L"]) and not refused(lab["O"])
        err = capsys.readouterr().err  # every launch says so, and how to end the fallback
        assert f"protecting {lab['L']}, from " in err and "link ~/.local/bin/cct to " in err
    assert f"the hook still protects {lab['L']}" in _log(state)
    shutil.rmtree(os.path.join(lab["L"], ".git"))  # no checkout any more: the record moves
    refused = _launch_from(lab["O"], monkeypatch, state)
    assert refused(lab["O"])
    record = os.path.join(state, "hooks", "protected-checkout")
    with open(record, encoding="utf-8") as fh:
        assert fh.read() == lab["O"]


def test_ckg_no_checkout_anywhere_protects_nothing(lab, tmp_path, monkeypatch, capsys):
    state = str(tmp_path / "state")
    refused = _launch_from(lab["P"], monkeypatch, state)
    assert not refused(lab["L"])
    assert capsys.readouterr().err == ""
    assert not os.path.exists(os.path.join(state, "hooks", "protected-checkout"))


@pytest.mark.parametrize("left", [b"", b" \n", b"/li\xffve"], ids=["empty", "blank", "not-utf-8"])
def test_ckg_a_record_that_names_nothing_is_written_again(tmp_path, left):
    """A crash or a full disk can leave the record empty or damaged: it must not stay, naming no
    checkout, and it must not raise: a hook that cannot be written refuses every claude launch."""
    record = tmp_path / "protected-checkout"
    record.write_bytes(left)
    live = tmp_path / "live"
    (live / ".git").mkdir(parents=True)
    assert K._recorded_checkout(str(record), str(live)) == str(live)
    assert record.read_text(encoding="utf-8") == str(live)


def test_ckg_the_record_of_a_launch_that_was_first_stands(tmp_path, monkeypatch):
    record = str(tmp_path / "protected-checkout")
    live = tmp_path / "live"
    (live / ".git").mkdir(parents=True)
    assert K._recorded_checkout(record, None) is None  # nothing recorded, no checkout here

    def beaten(src, dst):
        with open(dst, "w", encoding="utf-8") as fh:
            fh.write(str(live))
        raise FileExistsError(dst)

    monkeypatch.setattr(K.os, "link", beaten)
    assert K._recorded_checkout(record, str(tmp_path / "mine")) == str(live)
    assert not [n for n in os.listdir(tmp_path) if n.startswith(".kgimpl-")]


def test_ckg_an_unwritable_log_does_not_stop_the_launch(tmp_path):
    K._note(Config.from_env({"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "no")}), "x")
    assert not (tmp_path / "no").exists()


def test_ckg_the_wired_shim_enforces_it(lab, tmp_path, monkeypatch):
    """The generated shim, as the harness runs it: copies of both files, no cct package."""
    _account_link(lab)
    cfg = Config.from_env({"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "state")})
    pkg = os.path.join(lab["L"], "cct")
    for module in (K, C):
        shutil.copy(module.__file__, pkg)
    monkeypatch.setattr(K, "__file__", os.path.join(pkg, "killguard.py"))  # the writer is in L
    shim = K.write_hook_script(cfg)
    for module in (K, C):
        os.unlink(os.path.join(pkg, os.path.basename(module.__file__)))  # only the copies are left
    call = {"tool_name": "Bash", "tool_input": {"command": "git merge x"}, "cwd": lab["L"]}
    r = subprocess.run(
        [sys.executable, shim],
        input=json.dumps(call),
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "CCT_DIR": str(tmp_path / "state")},
    )
    assert r.returncode == 0 and "checkoutguard" in _reason(r.stdout)
    assert not (tmp_path / "state" / "killguard.log").exists()
