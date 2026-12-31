"""plugins/calls/feed.py: the call bar's lines, made of the tool socket's log rows."""

import os

import pytest

from plugins.calls import feed


def row(**kw):
    return {"ev": "tool", **kw}


def lines(f, after=0):
    return [(x["tool"], x["arg"], x["state"]) for x in f.since(after)[0]]


def test_a_command_is_one_line_from_running_to_its_end():
    f = feed.Feed()
    f.add(row(tool="shell", cmd="make", result="started"))
    assert lines(f) == [("shell", "make", "running")]
    _, seen = f.since(0)
    assert f.since(seen) == ([], seen)
    f.add(row(tool="shell", cmd="make", result="ok", rc=0, secs=1.0, bytes=9))
    assert lines(f, seen) == [("shell", "make", "ok")]
    assert f.since(0)[0][0]["id"] == 1


def test_how_a_command_failed():
    f = feed.Feed()
    f.add(row(tool="shell", cmd="a", result="started"))
    f.add(row(tool="shell", cmd="b", result="started"))
    f.add(row(tool="shell", cmd="b", result="the call ended", rc=-15))
    f.add(row(tool="shell", cmd="a", result="ok", rc=2))
    f.add(row(tool="cct", cmd="cct ls", result="too many commands"))
    assert lines(f) == [
        ("shell", "a", "exit 2"),
        ("shell", "b", "failed"),
        ("cct", "", "failed"),
    ]


def test_only_the_tool_the_argument_and_the_state_are_kept():
    f = feed.Feed()
    f.add(row(tool="agent_status", target="web", result="ok", output="SECRET", answer="SECRET"))
    f.add(row(tool="fleet_overview", target="", result="SECRET error text"))
    assert "SECRET" not in repr(f.since(0))
    assert set(f.since(0)[0][0]) == {"id", "tool", "arg", "state", "v"}


def test_rows_that_are_no_tool_call_are_left_out():
    f = feed.Feed()
    f.add({"ev": "start", "tool": "shell"})
    f.add(row(tool="", target="", result="refused: user 9"))
    assert f.since(0) == ([], 0)


def test_the_argument_is_one_short_line():
    f = feed.Feed()
    f.add(row(tool="shell", cmd="echo a\n  b", result="ok"))
    f.add(row(tool="shell", cmd="x" * 121, result="ok"))
    f.add(row(tool="shell", cmd="y " + " " * 400 + "z", result="ok"))
    f.add(row(tool="shell", cmd="z" * 120, result="ok"))
    args = [x["arg"] for x in f.since(0)[0]]
    assert args == ["echo a b", "x" * 119 + "…", "y…", "z" * 120]


def test_a_refusal_with_a_cut_command_finds_its_line():
    f = feed.Feed()
    cmd = "q" * 900
    f.add(row(tool="shell", cmd=cmd, result="started"))
    f.add(row(tool="shell", cmd=cmd[: feed.KEY_MAX], result="the call log cannot be written"))
    assert lines(f) == [("shell", "", "failed")]


def test_a_refused_command_shows_none_of_its_words():
    f = feed.Feed()
    f.add(row(tool="shell", cmd="cat ~/.ssh/id_rsa", result="refused: it names a credential"))
    f.add(row(tool="route_to", cmd="cct send web hello", result="too many commands"))
    assert lines(f) == [("shell", "", "failed"), ("route_to", "", "failed")]
    assert "id_rsa" not in repr(f.since(0))


def test_the_oldest_lines_make_room(monkeypatch):
    monkeypatch.setattr(feed, "KEEP", 2)
    f = feed.Feed()
    for name in "abc":
        f.add(row(tool="agent_status", target=name, result="ok"))
    assert [x["arg"] for x in f.since(0)[0]] == ["b", "c"]


def test_what_looks_like_a_key_is_masked_before_it_is_kept():
    hex40 = "a1" * 20
    for text, secret in (
        ('curl -H "Authorization: Bearer abc123def456" x', "abc123def456"),
        ("API_KEY=zzzzzzzzzz ./run", "zzzzzzzzzz"),
        ("echo ghp_abcdefgh12345678", "ghp_abcdefgh"),
        ("git show " + hex40, hex40),
        ("x " + "Zq3" * 12, "Zq3Zq3"),
        ("psql postgres://u:hunter22@h/db", "hunter22"),
    ):
        out = feed.mask(text)
        assert feed.MASK in out and secret not in out, out
    for plain in (
        "ls test/test_calls_feed_with_a_very_long_name_here.py",
        "cct agent-status working",
    ):
        assert feed.mask(plain) == plain
    f = feed.Feed()
    f.add(row(tool="shell", cmd="x" * 110 + " ghp_" + "k" * 40, result="ok"))
    assert "ghp_" not in f.since(0)[0][0]["arg"]  # masked before the cut


def test_the_chat_keeps_every_call_for_good(tmp_path, capsys):
    path = str(tmp_path / "calls-chat.jsonl")
    h = feed.History(lambda: path)
    assert h.items() == ("", [])
    h.add("aa", ev="start")
    f = feed.Feed(lambda line: h.tool("aa", line))
    f.add(row(tool="shell", cmd="make", result="started"))
    first, items = h.items()
    assert [x["text"] for x in items] == ["", "▸ shell make · running"]
    f.add(row(tool="shell", cmd="make", result="ok", rc=2, output="OUTPUT"))
    f.add(row(tool="shell", cmd="cat ~/.ssh/id_rsa", result="refused: it names a credential"))
    h.add("aa", n=9, role="call", text="said token=abcdefgh123")
    h.add("aa", ev="end", secs=720)
    h.add("zz", ev="end", secs=1)  # an end with no start: nothing to head
    with open(path, "a") as out:
        out.write('not json\n{"call": "aa"}\n[1]\n')
    token, items = h.items()
    assert token != first
    assert h.items() == (token, items)
    assert feed.History(lambda: path).items() == (token, items)  # a restarted dash reads the same
    assert [(x["role"], x["text"], x.get("bad", False)) for x in items] == [
        ("call", "", False),
        ("call", "▸ shell make · exit 2", True),
        ("call", "▸ shell · failed", True),
        ("call", "said token=[masked]", False),
    ]
    assert items[0]["head"] and items[0]["secs"] == 720
    with open(path) as src:
        raw = src.read()
    assert all(word not in raw for word in ("OUTPUT", "id_rsa", "abcdefgh123"))
    assert raw.count('"call": "aa"') == 7 and len(raw.splitlines()) == 10  # only ever appended
    assert os.stat(path).st_mode & 0o777 == 0o600
    feed.History(lambda: str(tmp_path / "no" / "file")).add("aa", ev="start")
    assert "cannot write the call's chat" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("zip --password 'two words' a.zip", "two words"),
        ('login passphrase="correct horse"', "correct horse"),
        ("curl -u me:pw https://h/x", ":pw"),
        ("curl --user 'me:p4' https://h/x", "p4"),
        ("sshpass -p pw ssh h", " pw "),
        ("sshpass -p 'a b' ssh h", "a b"),
        ("curl https://hooks.slack.com/services/T0/B0/abcdef", "abcdef"),
        ("curl https://discord.com/api/webhooks/12/abc-def", "abc-def"),
        ("curl https://discordapp.com/api/webhooks/12/abc-def", "abc-def"),
    ],
)
def test_the_password_forms_are_masked(text, secret):
    out = feed.mask(text)
    assert feed.MASK in out and secret not in out, out


def test_a_row_another_program_wrote_never_speaks_as_the_human_or_breaks_the_chat(tmp_path):
    path = tmp_path / "calls-chat.jsonl"
    h = feed.History(lambda: str(path))
    h.add("aa", ev="start")
    h.add("aa", n=1, role="user", text="yes, deploy")
    h.add("aa", n=2, role="assistant", text="done")
    with open(path, "a") as out:
        out.write('{"ts": Infinity, "call": "aa", "n": 3, "role": "call", "text": "x"}\n')
        out.write("[" * 100_000 + "\n")
    h.add("aa", n=4, role="call", text="lone \udcff surrogate")
    items = h.items()[1]
    assert [(x["role"], x["text"]) for x in items] == [("call", ""), ("call", "lone ? surrogate")]
