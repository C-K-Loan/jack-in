"""SF section — the message body comes from a FILE, never through the shell (TEST_SPEC §67).

A body passed as argv is parsed by the shell before cct ever sees it. On 2026-10-20 three
agents had bodies silently mangled that way inside a few hours: backticks around a function
name, around a code phrase, and around a flag name were COMMAND-SUBSTITUTED, so each message
arrived with a HOLE where the phrase belonged, and in two of the three the sender only noticed
because a reader said the sentence made no sense. All three already held a
no-backticks-in-send-bodies rule when they broke it.

That is the signature of a hazard the discipline cannot cover: the rule binds in the cases you
are thinking about it and not in the one where you are thinking about the code you are quoting.
`--file` removes the shell from the path instead of asking anyone to remember it is there.

Refusal tier is CLI-level (`iso.run`) because the point is the real argv path; the verbatim
case is an integration send to a live pane, because "the body arrived unchanged" is a claim
about what the TARGET received.
"""

import json
import os

import pytest
from conftest import wait_for

SEND_ENV = {"CCT_SEND_FAST": "1"}

# The exact two substitution classes that mangled real messages: command substitution and
# parameter expansion. Written as a fixture rather than inline so the test cannot accidentally
# quote them into harmlessness.
HOSTILE = 'see `_recency_of` and `kind="dm"` plus $HOME and $(echo no) and "quotes"\n'


def test_sf_01_a_body_from_a_file_reaches_the_pane_verbatim(iso):
    """SF-01 [I] THE MOTIVATING CASE: backticks and dollars arrive unchanged.

    The bus row is the instrument, not the pane: the TUI RENDERS backticked code as styled
    text, so a stripped backtick and a rendered one look identical there. The bus stores what
    `cct send` actually received, which is exactly the question "did the shell substitute
    before cct saw it" (cct-rev-lastact, 2026-10-20).
    """
    name = iso.name("sf-verbatim")
    iso.run(name, "--detach", "--new", check=0)
    iso.wait_ready(name)
    os.makedirs(iso.cct_dir, exist_ok=True)
    path = os.path.join(iso.cct_dir, "body.txt")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(HOSTILE)
    r = iso.run("send", "--file", path, name, env=SEND_ENV, check=None, timeout=60)
    assert r.returncode in (0, 5), r.stderr
    wait_for(
        lambda: any("_recency_of" in line for line in iso.bus_lines()),
        desc="the send's bus row",
        timeout=30,
    )
    # PARSE the row; do not grep the raw JSON line. A `"` is backslash-escaped in JSON, so
    # `kind="dm"` cannot appear literally there -- my first version failed on exactly that and
    # it was the TEST reading the wrong representation, not the transport losing anything.
    row = json.loads([line for line in iso.bus_lines() if "_recency_of" in line][-1])
    for fragment in ("`_recency_of`", '`kind="dm"`', "$HOME", "$(echo no)"):
        assert fragment in row["text"], f"{fragment!r} did not survive the transport"


def test_sf_02_a_missing_file_is_refused(iso):
    """SF-02 [U] refused, not sent empty: a body typed into someone's pane cannot be recalled."""
    r = iso.run("send", "--file", "/nonexistent/body.txt", "t", env=SEND_ENV, check=None)
    assert r.returncode == 1
    assert "no such file" in r.stderr


@pytest.mark.parametrize("content", ["", "   \n\t\n  "])
def test_sf_03_an_empty_or_whitespace_body_is_refused(iso, content):
    """SF-03 [U] an empty body would type a BARE ENTER into the target's pane.

    Both shapes, because `-s` (non-empty file) and "has a non-space character" are different
    predicates and only the second is the one that matters.
    """
    os.makedirs(iso.cct_dir, exist_ok=True)
    path = f"{iso.cct_dir}/empty.txt"
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
    r = iso.run("send", "--file", path, "t", env=SEND_ENV, check=None)
    assert r.returncode == 1
    assert "empty" in r.stderr and "bare Enter" in r.stderr


def test_sf_04_a_message_given_both_ways_is_refused(iso):
    """SF-04 [U] `--file X target words...` is AMBIGUOUS about which body the sender meant.

    Refused rather than resolved by precedence: a precedence rule is a thing the sender has to
    know, and getting it wrong sends the wrong text to someone else's pane.
    """
    os.makedirs(iso.cct_dir, exist_ok=True)
    path = f"{iso.cct_dir}/body.txt"
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("from the file\n")
    r = iso.run("send", "--file", path, "t", "typed", "words", env=SEND_ENV, check=None)
    assert r.returncode == 1
    assert "BOTH ways" in r.stderr
    assert "typed words" in r.stderr  # names what it saw, so the sender can see the collision


def test_sf_05_the_flag_needs_a_value(iso):
    """SF-05 [U] `--file` with nothing after it is a usage error, like `--from`."""
    r = iso.run("send", "--file", env=SEND_ENV, check=None)
    assert r.returncode == 1
    assert "--file needs a value" in r.stderr


def test_sf_06_send_human_takes_a_file_and_no_target(iso):
    """SF-06 [U] the human feed has no target, so `rest` must be EMPTY before the body is
    appended -- the `dm_only` arm of the same refusal."""
    os.makedirs(iso.cct_dir, exist_ok=True)
    path = f"{iso.cct_dir}/body.txt"
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("to the human\n")
    r = iso.run("send-human", "--file", path, "extra", env=SEND_ENV, check=None)
    assert r.returncode == 1
    assert "BOTH ways" in r.stderr


@pytest.mark.parametrize("body", ["one trailing\n", "three trailing\n\n\n"])
def test_sf_07_a_trailing_newline_does_not_cost_a_confirmed_delivery(iso, body):
    """SF-07 [I] a file conventionally ends with a newline; no typed send ever produces one.

    Pasted into a TUI input line that newline SUBMITS during the paste, so the explicit Enter
    afterwards lands on an empty line and the confirmation check cannot prove the turn ran.
    MEASURED on a live pane before the fix: body "x\n" gave rc 5 DELIVERED-UNCONFIRMED while the
    same body without gave rc 0 turn confirmed. BOTH ARRIVED -- so arrival does not see this and
    SF-01, which asserts the bus row, cannot either. The EXIT CODE is the only observable that
    distinguishes them, which is why this case asserts rc 0 rather than the text.

    It also mattered beyond feedback quality: unfixed, every --file send would add a
    `delivered-unconfirmed` bus row, moving the exact numerator the dm fix's invariant protects.
    """
    name = iso.name("sf-nl")
    iso.run(name, "--detach", "--new", check=0)
    iso.wait_ready(name)
    os.makedirs(iso.cct_dir, exist_ok=True)
    path = os.path.join(iso.cct_dir, "nl.txt")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(body)
    r = iso.run("send", "--file", path, name, env=SEND_ENV, check=None, timeout=60)
    assert r.returncode == 0, f"expected a CONFIRMED send, got rc={r.returncode}: {r.stderr}"


def test_sf_08_a_non_utf8_body_file_is_refused(iso):
    """SF-08 [U] a binary body file is REFUSED, where it used to raise an uncaught traceback.

    `read_text(encoding="utf-8")` raises UnicodeDecodeError on non-UTF-8 bytes, and that is a
    ValueError -- so the `except OSError` arm next to it could never see it. Found by
    cct-rev-lastact; the shape is ordinary rather than contrived, because the entire point of
    --file is that people point it at files, and a PDF, an image, a .pyc or a BOM'd UTF-16
    document all land here. A traceback is also the WRONG failure: it says nothing about which
    file or why, which is what a refusal is for.
    """
    os.makedirs(iso.cct_dir, exist_ok=True)
    path = f"{iso.cct_dir}/body.bin"
    with open(path, "wb") as fh:
        fh.write(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
    r = iso.run("send", "--file", path, "t", env=SEND_ENV, check=None)
    assert r.returncode == 1, r.stderr
    assert "not UTF-8 text" in r.stderr
    assert "Traceback" not in r.stderr  # the defect was an UNCAUGHT exception, so assert on it
    assert "byte 0" in r.stderr  # names WHERE, so the sender can tell which file they meant


# Two routes to the same arm, deliberately. /proc/self/mem is readable by stat and raises EIO for
# ANY euid, so the coverage leg does not depend on who runs the suite; chmod 000 is the shape a
# person actually hits, and it proves nothing when the runner is root, which is the one case the
# first route still covers. The arm went unexercised in the first submission and surfaced only as
# two uncovered statements -- the fourth time this author shipped the refusal half untested.
# THE APPLICABILITY TESTS ARE COLLECTION-TIME MARKS, NOT `if ...: pytest.skip(...)` IN THE BODY,
# and that is the coverage floor's doing rather than style. Written as in-body guards they were two
# statements NOTHING ON THIS BOX DRIVES -- /proc/self/mem exists so the first never fired, euid is
# 1000 so the second never fired -- which is 2 dead statements plus 2 partial branches and a RED
# coverage leg at 97% on this file. Exactly the class _FakeTmux's docstring in test_attr.py names:
# dead defence in a helper only these tests drive. A `skipif` condition is a decorator EXPRESSION
# evaluated at collection, so it has no branch to leave half-taken, and the route still drops out
# correctly under root or on a kernel without /proc.
@pytest.mark.parametrize(
    "route",
    [
        pytest.param(
            "proc-mem",
            marks=pytest.mark.skipif(
                not os.path.isfile("/proc/self/mem"),
                reason="no /proc/self/mem on this kernel; the chmod route still covers the arm",
            ),
        ),
        pytest.param(
            "chmod-000",
            marks=pytest.mark.skipif(
                os.geteuid() == 0,
                reason="root reads a chmod-000 file; the proc-mem route covers the arm",
            ),
        ),
    ],
)
def test_sf_09_an_unreadable_body_file_is_refused(iso, route):
    """SF-09 [U] a file that isfile() accepts but cannot be READ is refused, not crashed."""
    if route == "proc-mem":
        path = "/proc/self/mem"
    else:
        os.makedirs(iso.cct_dir, exist_ok=True)
        path = f"{iso.cct_dir}/unreadable.txt"
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("a body nobody can read")
        os.chmod(path, 0o000)
    try:
        r = iso.run("send", "--file", path, "t", env=SEND_ENV, check=None)
        assert r.returncode == 1, r.stderr
        assert "cannot read" in r.stderr
        assert "Traceback" not in r.stderr
    finally:
        if route == "chmod-000":
            os.chmod(path, 0o644)  # or the tmp tree cannot be cleaned up


@pytest.mark.parametrize(
    ("label", "raw", "named"),
    [
        # utf-16le WITHOUT a BOM is the silent one: every byte is valid UTF-8, so it decodes
        # cleanly to "p\x00i\x00n\x00g\x00" and the decode arm never fires. With a BOM it raises
        # and SF-08 catches it instead -- the same file format on two different paths.
        ("utf-16le, no BOM", "ping".encode("utf-16-le"), "0x0"),
        # ESC can CLOSE the bracketed paste the body is delivered inside, leaving the remainder to
        # be interpreted as keystrokes in someone else's pane.
        ("bracketed-paste close", b"hello\x1b[201~and now this is typed", "0x1b"),
        # a NUL-only file is not EMPTY: "\x00".strip() is truthy, so the emptiness guard passes it.
        ("NUL only", b"\x00\x00\x00", "0x0"),
        # M23 D14: a LONE CR used to be folded to "\n" by text-mode reading BEFORE this check, so
        # --file delivered what argv refuses. A CR after a newline is not CRLF either.
        ("lone CR", b"a\rb", "0xd"),
        ("CR then LF is not CRLF", b"a\n\rb", "0xd"),
    ],
)
def test_sf_10_a_control_character_body_is_refused(iso, label, raw, named):
    """SF-10 [U] valid UTF-8 is not the same thing as TYPEABLE TEXT.

    Decoding cleanly does not make a body safe to paste into someone else's pane, and these
    three shapes each get past a guard that only catches undecodable bytes.
    """
    os.makedirs(iso.cct_dir, exist_ok=True)
    path = f"{iso.cct_dir}/ctl.bin"
    with open(path, "wb") as fh:
        fh.write(raw)
    r = iso.run("send", "--file", path, "t", env=SEND_ENV, check=None)
    assert r.returncode == 1, f"{label} was not refused: {r.stderr}"
    assert "control characters" in r.stderr
    assert named in r.stderr  # names the offending byte, not just that one exists


def test_sf_11_a_multi_line_body_with_tabs_is_still_accepted(iso):
    """SF-11 [I] THE GUARD'S OTHER DIRECTION: multi-line is the feature's MAIN USE.

    SF-10 refuses control characters, and \\t and \\n are deliberately exempt -- the body is
    delivered inside a BRACKETED PASTE, which is precisely what makes a multi-line body arrive as
    one message instead of submitting at every newline. A guard written one character wider would
    refuse every multi-paragraph brief and pass all of SF-10, so the acceptance is asserted here
    rather than left implied: refusing correctly is only half the claim.

    Routed to the human feed, which needs no live pane, and asserted on the FEED CONTENT because
    the question is whether the interior newlines and tabs survived rather than whether rc was 0.
    """
    os.makedirs(iso.cct_dir, exist_ok=True)
    path = f"{iso.cct_dir}/multi.txt"
    body = "first paragraph\n\nsecond, with code:\n\tdef f():\n\t\treturn 1\n"
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(body)
    r = iso.run("send-human", "--file", path, env=SEND_ENV, check=None)
    assert r.returncode == 0, f"a legitimate multi-line body was refused: {r.stderr}"
    rows = [json.loads(ln) for ln in iso.bus_lines() if "second, with code" in ln]
    assert rows, "the multi-line body never reached the feed"
    text = rows[-1]["text"]
    assert "first paragraph\n\nsecond, with code:" in text  # interior blank line survived
    assert "\tdef f():\n\t\treturn 1" in text  # tabs survived, and the trailing \n is stripped
    assert not text.endswith("\n")


def test_sf_11b_a_crlf_file_is_still_accepted_as_plain_lines(iso):
    """M23 D14 refuses a LONE CR; a Windows file's CRLF line endings stay ordinary newlines."""
    os.makedirs(iso.cct_dir, exist_ok=True)
    path = f"{iso.cct_dir}/crlf.txt"
    with open(path, "wb") as fh:
        fh.write(b"first crlfmark\r\nsecond\r\n")
    r = iso.run("send-human", "--file", path, env=SEND_ENV, check=None)
    assert r.returncode == 0, f"a CRLF file was refused: {r.stderr}"
    rows = [json.loads(ln) for ln in iso.bus_lines() if "crlfmark" in ln]
    assert rows and rows[-1]["text"] == "first crlfmark\nsecond"


# ── SF-12 the control-character refusal guards EVERY body, not only --file ──────────────────
@pytest.mark.parametrize(
    ("label", "body", "named"),
    [
        ("ESC closes the bracketed paste", "hello\x1b[201~\rrest", "0x1b"),
        ("Ctrl-C interrupts the turn", "hi\x03", "0x3"),
        ("backspace", "oo\x08ps", "0x8"),
        ("DEL", "oops\x7f", "0x7f"),
    ],
)
def test_sf_12_a_positional_body_with_control_characters_is_refused_before_typing(
    iso, label, body, named
):
    """SF-10 proved the --file reader refuses control characters, and the reason it gives is
    the sharp one: the body rides INSIDE A BRACKETED PASTE, so an ESC can end the paste early
    and the remainder types as KEYSTROKES in someone else's pane. The positional body, the
    broadcast body and a parked --on-wake row all bypassed that guard. The one gate now sits at
    the top of send(): rc 1, the byte named, nothing typed, nothing parked, no bus row."""
    from cct import inbox

    name = iso.name("ctl-target")
    iso.write_mapping(name, uuid="66666666-6666-4666-8666-666666666666")  # dormant, resumable
    for args in (
        ("send", name, body),
        ("send", "--on-wake", name, body),
        ("broadcast", name, body),
    ):
        r = iso.run(*args, env=SEND_ENV, check=None)
        assert r.returncode == 1, f"{label} via {args[0]} was not refused: rc={r.returncode}"
        assert "control characters" in r.stderr and named in r.stderr, (label, r.stderr)
        assert "KEYSTROKES" in r.stderr  # says WHY, not just that
    assert not os.path.exists(inbox.path(iso.cfg, name))  # the --on-wake form parked nothing
    assert name not in iso.live_sessions()  # and nothing was revived to type into
    assert not any(name in ln and "send" in ln for ln in iso.bus_lines())  # no delivery row


def test_sf_12b_a_parked_row_with_control_characters_is_skipped_never_typed(iso, monkeypatch):
    """Defence in depth at the drain: a row that could only have been hand-written (send refuses
    it before parking) is SKIPPED with a line on stderr -- not typed, and not raised either,
    because the drain runs on every revive and a raise would wedge that agent's revives forever
    on one bad row. The good rows around it still land, in order."""
    import io

    from cct import inbox, messaging
    from cct.resolve import World

    name = iso.name("ctl-parked")
    inbox.park(iso.cfg, name, "peer", "before")
    os.makedirs(iso.cfg.inbox_dir, exist_ok=True)
    with open(inbox.path(iso.cfg, name), "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": "t", "from": "evil", "text": "x\x1b[201~\ry"}) + "\n")
    inbox.park(iso.cfg, name, "peer", "after")
    typed = []
    monkeypatch.setattr(messaging, "_inject", lambda *a, **k: typed.append(a[4]))
    err = io.StringIO()
    monkeypatch.setattr("sys.stderr", err)
    assert inbox.drain(iso.cfg, World(iso.cfg), name, "claude") == 2  # injected, not read
    assert typed == ["[from peer] before", "[from peer] after"]
    assert "skipped a parked row" in err.getvalue() and "0x1b" in err.getvalue()
    assert "evil" in err.getvalue()
    assert not os.path.exists(inbox.path(iso.cfg, name))  # still cleared


def test_sf_12c_the_helper_names_each_offending_byte_once_and_exempts_tab_and_newline():
    from cct.errors import CctError
    from cct.messaging import control_chars, refuse_control_chars

    assert control_chars("a\tb\nc") == []
    assert control_chars("\x1b\x1b\x00\x7f") == ["\x00", "\x1b", "\x7f"]
    refuse_control_chars("plain\n\twith whitespace")  # no raise
    with pytest.raises(CctError) as e:
        refuse_control_chars("x\x1by", what="brief")
    assert e.value.exit_code == 1
    assert "the brief contains" in str(e.value) and "0x1b" in str(e.value)
