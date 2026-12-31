"""X2: a validator written `^...$` must refuse a trailing newline (`$` also matches before it).

Every module-level validator in cct/ is applied with `.fullmatch`. This refuses a new `^...$`
pattern used with `.match`, and checks that each changed validator refuses `value + "\\n"` while
it still takes the plain value."""

import ast
import pathlib
import re

import pytest

from cct import (
    adopt,
    containerrunner,
    db,
    egressbroker,
    heartbeat,
    httpfwd,
    killguard,
    limits,
    names,
    netoutbox,
    opencodeid,
    ptyholder,
    runnerplan,
    secretprov,
    sendledger,
    sweep,
    tasks,
    version,
    vpnrules,
)
from cct.errors import CctError

pytestmark = pytest.mark.srcscan  # source-scanning test: runs in `make prepush`

SRC = pathlib.Path(__file__).resolve().parent.parent / "cct"

# Text-screen parsers: they read lines of a terminal screen or a profile file, where `$` before a
# trailing newline is harmless and the loose reading is wanted.
SKIPPED = {
    ("prompts.py", "*"),  # every pattern there parses a rendered TUI screen
    ("codexstart.py", "_CHOICE"),
    ("config.py", "_PROFILE_LINE"),
    ("engines.py", "_CODEX_QUEUED_ROW"),
    ("humanlog.py", "_PASTE"),
}


def _anchored(call: ast.Call) -> bool:
    """A `re.compile("^...$")` call with a literal, no MULTILINE flag, `$` not escaped."""
    if (
        not call.args
        or not isinstance(call.args[0], ast.Constant)
        or not isinstance(call.args[0].value, str)
    ):
        return False
    pat = call.args[0].value
    if not (pat.startswith("^") and pat.endswith("$") and not pat.endswith("\\$")):
        return False
    return not any(
        isinstance(n, ast.Attribute) and n.attr in ("M", "MULTILINE")
        for a in call.args[1:]
        for n in ast.walk(a)
    )


def _is_re_call(call: ast.expr, fn: str) -> bool:
    return (
        isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr == fn
        and isinstance(call.func.value, ast.Name)
        and call.func.value.id == "re"
    )


def _offenders(tree: ast.Module, fname: str) -> list[str]:
    anchored = {
        t.id
        for node in tree.body
        if isinstance(node, ast.Assign)
        and _is_re_call(node.value, "compile")
        and _anchored(node.value)
        for t in node.targets
        if isinstance(t, ast.Name)
    }
    out = []
    for n in ast.walk(tree):
        if not (
            isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "match"
        ):
            continue
        owner = n.func.value
        if isinstance(owner, ast.Name) and owner.id in anchored:
            label = owner.id
        elif _is_re_call(n, "match") and _anchored(n):
            label = "re.match(<literal>)"
        else:
            continue
        if (fname, "*") in SKIPPED or (fname, label) in SKIPPED:
            continue
        out.append(f"{fname}:{n.lineno} {label}")
    return out


def test_no_anchored_pattern_used_with_match():
    bad = []
    for path in sorted(SRC.rglob("*.py")):
        bad += _offenders(ast.parse(path.read_text()), path.name)
    assert not bad, (
        "a `^...$` pattern used with .match accepts a trailing newline; use .fullmatch: "
        + ", ".join(bad)
    )

    src = "\n".join(
        [
            "import re",
            '_X = re.compile(r"^a+$")',
            '_Y = re.compile(r"^a+$", re.M)',
            '_Z = re.compile(r"^a+\\$")',
            "def f(s):",
            "    return _X.match(s), _Y.match(s), _Z.match(s), re.match(r'^b$', s), \\",
            "        re.match(r'b', s), s.match(1)",
        ]
    )
    assert _offenders(ast.parse(src), "m.py") == ["m.py:6 _X", "m.py:6 re.match(<literal>)"]
    skipped = ast.parse(
        "import re\n_CHOICE = re.compile(r'^a$')\ndef f(s):\n    return _CHOICE.match(s)\n"
    )
    assert _offenders(skipped, "codexstart.py") == []
    assert _offenders(skipped, "prompts.py") == []


UUID = "12345678-1234-1234-1234-123456789abc"
HEX = "0123456789abcdef" * 2


def _frame(method):
    return httpfwd.rewrite(
        b"%s http://h/ HTTP/1.1\r\n" % method.encode(), [method, "http://h/", "HTTP/1.1"], []
    )


CASES = {
    "validate_uuid": (names.validate_uuid, UUID),
    "adopt._UUID_RE": (lambda v: bool(adopt._UUID_RE.fullmatch(v)), UUID),
    "_safe_path": (lambda v: containerrunner._safe_path(v, "t"), "/srv/x"),
    "_FWD": (lambda v: bool(containerrunner._FWD.fullmatch(v)), "127.0.0.1:8080"),
    "db.staged": (lambda v: bool(db._TOKEN_RE.fullmatch(v)), HEX),
    "parse_allow": (lambda v: egressbroker.parse_allow(v + ":443"), "good.example"),
    "http method": (_frame, "GET"),
    "http token": (lambda v: bool(httpfwd._TOKEN.fullmatch(v)), "X-A"),
    "killguard sock": (
        lambda v: killguard._classify("tmux", ["tmux", "-L", v], include_test_tmux=False),
        "cct-test-ab",
    ),
    "limits size": (lambda v: bool(limits._SIZE.fullmatch(v)), "8G"),
    "heartbeat dur": (lambda v: bool(heartbeat._DUR.fullmatch(v)), "30"),
    "netoutbox.valid_id": (netoutbox.valid_id, HEX),
    "opencodeid.valid": (opencodeid.valid, "ses_abcdefgh12"),
    "ptyholder ident": (ptyholder._check_ident, "id-1"),
    "secretprov name": (secretprov._check_name, "my/secret"),
    "sendledger.valid_id": (sendledger.valid_id, HEX),
    "sweep sock": (lambda v: bool(sweep._TEST_SOCK.fullmatch(v)), "rmt-0a1b2c"),
    "sweep dir": (sweep._prod_dir, "/x/cct-prod/y"),
    "tasks id": (lambda v: bool(tasks._ID_RE.fullmatch(v)), "proj-12"),
    "runnerplan name": (lambda v: bool(runnerplan._NAME.fullmatch(v)), "cct-org-x"),
    "is_semver": (version.is_semver, "1.2.3"),
    "vpnrules label": (lambda v: vpnrules._name_why(v + ".example"), "good"),
}


def _accepted(fn, value):
    """True when fn takes `value` (returns a truthy value, or returns without raising)."""
    try:
        res = fn(value)
    except Exception:  # any refusal counts
        return False
    return res is not False and res != ""


@pytest.mark.parametrize("key", sorted(CASES))
def test_validator_refuses_trailing_newline(key):
    fn, value = CASES[key]
    plain = value
    if key == "vpnrules label":
        assert vpnrules._name_why("good.example") == ""
        assert vpnrules._name_why("good\n.example") != ""
        return
    if key == "sweep dir":
        assert sweep._prod_dir(plain) and not sweep._prod_dir("/x/cct-prod\n/y")
        return
    if key == "killguard sock":
        assert killguard._classify("tmux", ["tmux", "-L", plain], include_test_tmux=False) is None
        assert (
            killguard._classify("tmux", ["tmux", "-L", plain + "\n"], include_test_tmux=False)
            is not None
        )
        return
    if key == "parse_allow":
        assert egressbroker.parse_allow("good.example:443") == ("good.example", 443)
        with pytest.raises(CctError, match="is not host:port"):
            egressbroker.parse_allow("good.example\n:443")
        return
    if key == "http method":
        assert _frame("GET")
        with pytest.raises(httpfwd.FwdError):
            _frame("GET\n")
        return
    assert _accepted(fn, plain), f"{key}: the plain value must still pass"
    assert not _accepted(fn, plain + "\n"), f"{key}: accepted a trailing newline"


def test_the_one_remaining_re_match_literal_is_gone():
    src = (SRC.parent / "plugins" / "sbie" / "boxproxy.py").read_text()
    assert not re.search(r"re\.match\(r\"\^", src)
