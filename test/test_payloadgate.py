"""The payload-clean gate (PR 6b): the scanner, the loopback capture endpoint, the cell's own HOME.

PURE and OFFLINE. The secret here is FAKE; real stored values are only ever loaded by the
opt-in live run (`CCT_PAYLOAD_REAL_SECRETS=1`, test_payload_live.py), never committed."""

import http.client
import json
import random
import string
import subprocess
import time
import urllib.parse

import pytest

from cct import payloadgate as pg
from cct import secretprov
from cct.tmuxctl import is_secret_env

FAKE = "fake-Secret-VALUE-0123456789"
FAKE2 = "another-FAKE-xyz-9876543210abc"


def _hashes(*values):
    h = pg.SecretSet()
    for v in values:
        h.add(v)
    return h


def _row(body, headers=None, path="/v1/chat/completions", method="POST"):
    return {"method": method, "path": path, "headers": headers or {}, "body": body}


def test_pgt_01_the_set_finds_values_and_never_shows_one():
    h = _hashes(FAKE, "short", FAKE2)  # `short` is under the minimum: ignored
    assert len(h) == 2
    assert repr(h) == "<SecretSet of 2>"
    assert h.find(f"x {FAKE} y") == [2]
    assert h.find(f"KEY={FAKE}&z=1") == [4]  # inside a longer token-like run
    assert h.find("nothing here") == [] and h.find("short") == []


def test_pgt_02_a_known_secret_in_a_body_fails_the_scan_without_printing_it():
    h = _hashes(FAKE)
    clean = [_row({"messages": [{"role": "user", "content": "hello /home/someone/proj"}]})]
    assert pg.scan(clean, h) == []  # paths and names are fine: only secrets matter
    dirty = [_row({"messages": [{"role": "user", "content": f"env: TOKEN_X={FAKE}"}]})]
    found = pg.scan(dirty, h)
    assert any("known secret" in f and "request 0" in f for f in found)
    assert FAKE not in "\n".join(found)
    text_body = [_row(f"raw {FAKE} text")]  # a non-JSON body is scanned as text
    assert "known secret" in pg.scan(text_body, h)[0]
    assert pg.scan([_row(None)], h) == []  # a GET has no body


@pytest.mark.parametrize(
    ("kind", "value"),
    [
        ("api-key", "sk-abcdefghijklmnopqrstuvwx"),
        ("github-token", "ghp_abcdefghijklmnopqrstuvwxyz0123"),
        ("slack-token", "xoxb-1234567890-abcdefghij"),
        ("aws-key", "AKIAABCDEFGHIJKLMNOP"),
        ("jwt", "eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.abcdefghijkl"),
        ("private-key", "-----BEGIN RSA PRIVATE KEY-----"),
        ("bearer", "Bearer abcdefghijklmnop1234"),
        ("assigned-secret", 'api_key = "abcdefghijkl1234"'),
    ],
)
def test_pgt_03_token_shapes_fail_the_scan(kind, value):
    found = pg.scan([_row({"messages": [{"content": f"see {value} ok"}]})], pg.SecretSet())
    assert any(f"{kind} shaped" in f for f in found), (kind, found)
    assert value not in "\n".join(found)


# made up here, split so that no scanner reads a key in this file
_TAIL = "abcdefghij0123456789ABCDEFGHIJ012345"


@pytest.mark.parametrize(
    ("kind", "value"),
    [
        ("stripe-key", "sk_" + "live_" + _TAIL[:24]),
        ("stripe-key", "rk_" + "test_" + _TAIL[:24]),
        ("google-key", "AI" + "za" + _TAIL[:35]),
        ("huggingface-token", "hf" + "_" + _TAIL[:34]),
        ("npm-token", "np" + "m_" + _TAIL),
        ("gitlab-token", "glp" + "at-" + _TAIL[:20]),
        ("aws-key", "AS" + "IAABCDEFGHIJKLMNOP"),
        ("slack-token", "xa" + "pp-1-A0000-" + _TAIL[:20]),
        ("slack-token", "xox" + "e-1-" + _TAIL[:20]),
        ("assigned-secret", "password = 'S3cretValue12345'"),
        ("assigned-secret", 'password: "Tr0ub4dor"'),
        ("assigned-secret", "passwd='Correct!Horse'"),
        ("assigned-secret", 'db_password = "hunter2 hunter2hunter2"'),
        ("assigned-secret", '{"client_secret": "qWzRtYuIoPaSdFgHjKlMnBvCx"}'),
        ("assigned-secret", '{\\"api_key\\": \\"abcdefghij0123\\"}'),
        ("assigned-secret", "API_TOKEN=" + _TAIL[:16]),
        ("assigned-secret", "password=Xk9!mQ2#vL8z(a"),
        ("assigned-secret", "SECRET=S3cretValue12345"),
        ("assigned-secret", 'token = "abcdefghij0123'),  # no closing quote
        ("assigned-secret", 'token_url = "https://h.example/x?token=abcdefghij0123"'),
    ],
)
def test_pgt_07_vendor_shapes_and_quoted_passwords_are_caught(kind, value):
    assert pg.TOKEN_SHAPES[kind].search(f"see {value}\n"), value


@pytest.mark.parametrize(
    "line",
    [
        "password = get_password()",
        "token = some_function_name(arg)",
        "token = request_token(client)",
        "token = self.getToken2()",
        "secret_path = os.path.join(base, name)",
        "password_field: document.getElementById('pw')",
        '{"max_output_tokens_hint": "unlimited_please"}',
        "api_key = os.environ['API_KEY']",
        "api_key = settings.api_key_v2",
        "token = session_token_value",
        "secret = oauth2Client",
        "password: Optional[str] = None",
        'password_label = "Enter at least 8 characters"',
        'password = "${DB_PASSWORD}"',
        'token_file = "/run/user/1000/token.sock"',
        'token_url = "https://example.invalid/oauth2/token"',
        'secret_kind = "AuthenticationTokenProvider"',
        'password = "xxxxxxxxxxxx"',
        "token_expiry = 1234567890123",
        "hf_hub_download(repo_id)",
    ],
)
def test_pgt_08_code_lines_are_not_secrets(line):
    assert pg.scan([_row(line)], pg.SecretSet()) == []


def test_pgt_09_assigned_secret_redacts_every_value_and_keeps_the_rest():
    rx = pg.TOKEN_SHAPES["assigned-secret"]
    line = "a password='S3cretValue12345' b token = get_token() c secret=abcdefghij0123 d"
    assert rx.sub("[r]", line) == "a [r] b token = get_token() c [r] d"


def test_pgt_10_a_shaped_env_value_stays_off_argv():
    assert is_secret_env("PLAIN", "AI" + "za" + _TAIL[:35])
    assert not is_secret_env("PLAIN", "/usr/bin")
    assert is_secret_env("MY_API_TOKEN", "x")  # by the variable's name, before any shape
    assert is_secret_env("PLAIN", "sk-" + "x")  # by the value's prefix


def _made(alphabet, n, rng):
    return "".join(rng.choice(alphabet) for _ in range(n))


# what the first `assigned-secret` pattern caught, as made-up values: none may slip through
_WAS_CAUGHT = [
    'api_key = "abcdefghijkl1234"',
    "api_key = " + "v1w2x3y4z5" * 2,
    "aws_secret_access_key=/" + "K7MDnGx/bPxRfiCY2qZt8LmNpQ4sVw7Ab3Ef9Hj",
    "aws_secret_access_key=/" + "PNtqrYTvFLGeddL+fcZygnpweGWVSZAHsvmxQ",
    "auth_token=MTA1NzQ2.GhT7kx." + _TAIL[:27],
    "auth_token=abcDEfgh.ijklmn.opqrsTUvwxyzAbCdEfGh1",
    "token=" + "QQ0BsfTNEghWZ5XQ",
    "token=" + "550e8400-e29b-41d4-a716-446655440000",
    "secret: Zm9vYmFyYmF6cXV4Zm9v==",
    "x-api-key: abcd1234efgh5678",
    "PASSWORD=abc123def456.",
    "token_url=https://host.example/x?token=" + _TAIL[:16],
    "token_url=https://host.example/x?a=1&token=" + _TAIL[:16],
    "token_url=https://host.example/cb#access_token=" + _TAIL[:16],
    "secret_path=/api/v1/items?api_key=" + _TAIL[:16],
    "token_url=https://user:" + _TAIL[:16] + "@host.example/x",
    "secret_path=/etc/app/token=" + _TAIL[:16],
    "secret_file=~/x/password=" + _TAIL[:16],
    "secret_path=./a/token:" + _TAIL[:16],
    "token_url=https://host.example/x/api-key=" + _TAIL[:16],
]


@pytest.mark.parametrize(
    "line",
    [
        "secret_path=/etc/app/token=short",  # too short to be a credential
        "secret_path=/etc/app/token=some/other/path",  # a path again
        "secret_path=/etc/app/name=" + _TAIL[:16],  # the inner name is no credential
    ],
)
def test_pgt_11b_a_harmless_assignment_inside_a_path_stays_clean(line):
    assert not pg.TOKEN_SHAPES["assigned-secret"].search(line), line


@pytest.mark.parametrize("line", _WAS_CAUGHT)
def test_pgt_11_what_was_caught_before_is_still_caught(line):
    assert pg.TOKEN_SHAPES["assigned-secret"].search(line), line


def test_pgt_12_every_made_dotted_slash_and_uuid_token_is_caught():
    rng = random.Random(1)
    b64 = string.ascii_letters + string.digits
    rx = pg.TOKEN_SHAPES["assigned-secret"]
    for _ in range(300):
        dotted = ".".join(_made(b64 + "-_", n, rng) for n in (24, 6, 27))
        slashed = "/" + _made(b64 + "+/", 39, rng)
        uuid = "-".join(_made("0123456789abcdef", n, rng) for n in (8, 4, 4, 4, 12))
        for value in (dotted, slashed, uuid):
            assert rx.search("auth_token=" + value), value


_HOSTILE = [
    "SECRET=" + "A" * 10000,
    "SECRET=" + "Ab" * 5000,
    "SECRET=a" + "_a" * 5000 + "!",
    "token" * 2000,
    "token" + " " * 10000,
    "token=" * 1700,
    "token=a?" * 1250,
    "token=//x/?" * 850,
    "secret=/" + "a=/" * 3300,
    "secret=/" + "/token=" * 1400,
    "token=https://" * 700,
    'token="' * 1400,
    "token='" + 'token="' * 1400,
    'token="abcdefgh" ' * 600,
    "secret=abcdefghijkl( " * 480,
    "eyJ-" * 2500,
    "eyJ-" * 250 + "." + "eyJ-" * 2250,
    "sk-" * 3300,
    "AIza" + "-AIza" * 2000,
    "xapp-" * 2000,
    "Bearer " + " " * 10000,
    "-----BEGIN " + "A " * 5000,
    "-----BEGIN " * 900,
]


@pytest.mark.parametrize("kind", sorted(pg.TOKEN_SHAPES))
def test_pgt_13_no_shape_is_slow_on_hostile_text(kind):
    for text in _HOSTILE:
        best = min(_cpu(pg.TOKEN_SHAPES[kind], text) for _ in range(3))
        assert best < 0.05, (kind, text[:30], best)


def _cpu(rx, text):
    start = time.process_time()
    list(rx.finditer(text))
    return time.process_time() - start


def test_pgt_04_only_the_authorization_header_may_carry_a_credential():
    ok = {
        "Authorization": f"Bearer {FAKE}",  # the model key, by design
        "Content-Type": "application/json",
        "Accept": "*/*",
        "Host": "127.0.0.1:1",
        "x-session-id": "abc",
        "User-Agent": "opencode/1",
    }
    assert pg.scan([_row({"a": 1}, ok)], _hashes(FAKE)) == []
    bad = {**ok, "X-Api-Key": "v", "Cookie": "a=b", "Proxy-Authorization": "x", "X-Auth-Token": "t"}
    found = pg.scan([_row({"a": 1}, bad)], pg.SecretSet())
    assert sorted(f.split("header ")[1].split()[0] for f in found) == [
        "Cookie",
        "Proxy-Authorization",
        "X-Api-Key",
        "X-Auth-Token",
    ]


@pytest.fixture
def store(tmp_path, own):
    """A made-up secret store and the account config that names its two commands.

    `ls` and `ls.<group>` hold what the listing prints; `put(..., config={...})` replaces keys.
    """
    root = tmp_path / "store"
    root.mkdir()
    tool = tmp_path / "fake-store"
    tool.write_text(
        "#!/bin/sh\n"
        f'cd {root} && echo "$*" >> calls || exit 9\n'
        'case "$1" in ls) exec cat "ls${2:+.$2}";; get) exec cat "$2";; esac\n'
    )
    tool.chmod(0o755)

    def put(files, config=None):
        for name, text in files.items():
            (root / name).parent.mkdir(exist_ok=True)
            (root / name).write_text(text)
        cmds = {"CCT_SECRET_CMD": f"{tool} get", "CCT_SECRET_LIST_CMD": f"{tool} ls"}
        own(**{**cmds, **(config or {})})

    put.calls = lambda: (root / "calls").read_text().splitlines()
    put.root = root
    return put


GOOD = {"ls": "svc1 1\n", "ls.svc1": "alpha\n", "svc1/alpha": FAKE}


def _refusal():
    with pytest.raises(secretprov.SecretError) as e:
        pg.real_secrets()
    assert FAKE not in str(e.value)
    return str(e.value)


def test_pgt_05_every_stored_value_is_read_and_archives_are_skipped(store):
    store(
        {
            "ls": "svc1   2\n_archive 3\n\nsvc2 1\n",
            "ls.svc1": "alpha  extra\nbeta\n",
            "ls.svc2": "gamma\n",
            "svc1/alpha": FAKE + "\n",
            "svc1/beta": "tiny",
            "svc2/gamma": FAKE2,
        }
    )
    h = pg.real_secrets()
    assert len(h) == 2 and h.find(FAKE) == [0] and h.find(FAKE2) == [0]
    assert "ls _archive" not in store.calls()


@pytest.mark.parametrize("key", ["CCT_SECRET_CMD", "CCT_SECRET_LIST_CMD"])
@pytest.mark.parametrize("value", ["", "  "])
def test_pgt_06_an_unset_command_refuses_whatever_the_callers_environment_says(
    store, monkeypatch, key, value
):
    monkeypatch.setenv(key, "echo from-the-caller")
    store(GOOD, {key: value})
    assert f"{key} is not set" in _refusal()


@pytest.mark.parametrize(
    ("cmd", "why"),
    [
        ("/nonexistent/lister", "(the groups): FileNotFoundError"),
        ("'unbalanced", "(the groups): ValueError"),
        ("/bin/false", "(the groups): rc 1"),
        ("/bin/true", "(the groups): it gave nothing"),
        ("/bin/echo _archive", "no value to look for"),
    ],
)
def test_pgt_06b_a_listing_that_fails_or_names_nothing_refuses(store, cmd, why):
    store(GOOD, {"CCT_SECRET_LIST_CMD": cmd})
    assert why in _refusal()


def test_pgt_06c_a_listing_that_hangs_refuses(store, monkeypatch):
    store(GOOD)

    def slow(*a, **k):
        raise subprocess.TimeoutExpired(a[0], k["timeout"], output=FAKE)

    monkeypatch.setattr(pg.subprocess, "run", slow)
    assert "TimeoutExpired" in _refusal()


@pytest.mark.parametrize(
    ("files", "why"),
    [
        ({"ls": "svc1\nsvc2\n", "ls.svc2": ""}, "CCT_SECRET_LIST_CMD svc2: it gave nothing"),
        ({"ls": "svc1\ngone\n"}, "CCT_SECRET_LIST_CMD gone: rc 1"),
        ({"ls.svc1": "alpha\nlocked\n"}, "CCT_SECRET_CMD svc1/locked: rc 1"),
        (
            {"ls.svc1": "alpha\nempty\n", "svc1/empty": "\n"},
            "CCT_SECRET_CMD svc1/empty: it gave nothing",
        ),
        ({"ls.svc1": "alpha\n../../x\n"}, "not a plain name"),
        ({"svc1/alpha": "tiny"}, "no value to look for"),
    ],
)
def test_pgt_06d_a_part_of_the_store_that_cannot_be_read_refuses_the_whole(store, files, why):
    store({**GOOD, **files})
    assert why in _refusal()


@pytest.mark.parametrize("group", ["-x", "--help", "../svc1"])
def test_pgt_06e_a_group_that_reads_like_an_option_never_reaches_the_command(store, group):
    store({**GOOD, "ls": f"{group}\nsvc1\n"})
    assert "not a plain name" in _refusal()
    assert store.calls() == ["ls"]


def test_pgt_06f_the_command_gets_the_accounts_environment_not_the_callers(store, monkeypatch):
    monkeypatch.setenv("LEAKED", "caller")
    store(GOOD)
    seen = []
    real = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (seen.append(k), real(*a, **k))[1])
    pg.real_secrets()
    assert len(seen) == 3
    assert all("LEAKED" not in k["env"] and not k.get("shell") for k in seen)


def test_pgt_05b_no_other_store_than_the_configured_one_is_ever_asked(store, monkeypatch):
    started = []
    real = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda a, **k: (started.append(a[0]), real(a, **k))[1])
    store(GOOD)
    pg.real_secrets()
    tool = str(store.root.parent / "fake-store")
    assert started == [tool] * 3
    started.clear()
    for key in ("CCT_SECRET_CMD", "CCT_SECRET_LIST_CMD"):  # half a setting: no default steps in
        store(GOOD, {key: ""})
        _refusal()
    assert started == []


def test_pgt_06g_either_side_may_ask_for_the_check_and_the_caller_cannot_switch_it_off(
    own, monkeypatch
):
    key = "CCT_PAYLOAD_REAL_SECRETS"
    for off in ("", "0", "off", " OFF "):
        assert not pg.real_secrets_wanted({key: off})
    for on in ("1", "yes", "ture"):  # an unknown word asks: it must never pass quietly
        assert pg.real_secrets_wanted({key: on})
    own(**{key: "1"})
    assert pg.real_secrets_wanted({}) and pg.real_secrets_wanted({key: "0"})
    own(**{key: "0"})
    assert pg.real_secrets_wanted({key: "1"}) and not pg.real_secrets_wanted({})

    def nobody():
        raise KeyError("no such uid")

    monkeypatch.setattr(secretprov, "own_home", nobody)
    assert pg.real_secrets_wanted({key: "1"}) and not pg.real_secrets_wanted({})
    assert "no password entry" in _refusal()


def test_pgt_06l_a_binary_value_is_read_and_found(store):
    store(GOOD)
    (store.root / "svc1/alpha").write_bytes(b"\xff\xfe" + FAKE.encode())
    text = (b"x \xff\xfe" + FAKE.encode()).decode("utf-8", "surrogateescape")
    assert pg.real_secrets().find(text) == [2]


LINES = [
    "Ab1/Cd2+" * 8,
    "Ef3+Gh4/" * 8,
    "Ij5" + "z" * 20,
]  # made up: two full lines, a short last one


def test_pgt_06h_a_value_with_line_breaks_is_found_by_its_long_runs():
    block = "\n".join(["-- made-up block --", *LINES])
    h = _hashes(block)
    assert len(h) == 1 and h.find(block)[0] == 0
    assert h.find(f"before\n{LINES[1]}\nafter") and h.find(f'"x{LINES[0]}y"')
    assert not h.find(f"-- made-up block --\n{LINES[2]}")  # words and short lines are no secret
    urls = "https://example.com/" + "p" * 40, "q" * 40 + "@example.com"
    h = _hashes(" ".join(urls))
    assert not h.find(urls[0]) and not h.find(urls[1])


def test_pgt_06m_a_drawn_line_in_a_stored_note_is_no_key():
    h = _hashes("\n".join(["my note", "-" * 40, LINES[0], "=" * 40]))
    assert not h.find("-" * 60) and not h.find("=" * 60)
    assert h.find(f"a\n{LINES[0]}\nb")


def test_pgt_06j_the_key_lines_out_of_a_json_key_file_are_found():
    for gap in (" ", ""):  # pretty and minified: there the line breaks are the two signs \\n
        value = f'{{"kind":{gap}"made-up","key":{gap}"' + "\\n".join(LINES) + '"}'
        h = _hashes(value)
        assert all(h.find(f"a\n{line}\nb") for line in LINES[:2])


def test_pgt_07_cell_home_reads_the_env_prefix_of_an_argv():
    assert pg.cell_home(["env", "A=1", "HOME=/state", "opencode"]) == "/state"
    assert pg.cell_home(["env", "A=1", "opencode", "HOME=x"], "dflt") == "dflt"  # after the program
    assert pg.cell_home(["opencode"], "dflt") == "dflt"
    assert pg.cell_home(["env", "A=1"]) == ""
    assert pg.cell_home(["/usr/bin/env", "-i", "HOME=/state", "opencode"]) == "/state"
    assert pg.cell_home([], "dflt") == "dflt"
    assert pg.cell_home(["env", "-i", "-u", "X", "HOME=/a", "HOME=/b", "opencode"]) == "/b"
    assert pg.cell_home(["env", "-u", "HOME", "--", "HOME=/a", "opencode"]) == "/a"
    for unknown in (["-i"], ["-u", "HOME"], ["HOME=/a", "-u", "HOME"], ["-S", "HOME=/a x"]):
        with pytest.raises(ValueError, match=r"HOME|not understood"):
            pg.cell_home(["env", *unknown, "opencode"], "/state")


def test_pgt_08_host_leaks(tmp_path):
    host = tmp_path / "host"
    (host / ".claude" / "skills").mkdir(parents=True)
    state = tmp_path / "cellhome" / "state"
    state.mkdir(parents=True)
    assert pg.host_leaks(str(host), "/state", [str(state), "/org/folder"]) == []
    same = pg.host_leaks(str(host), str(host), [])  # HOME is the host's: everything is visible
    assert str(host / ".claude/skills") in same and len(same) == len(pg.HOST_INSTRUCTION_PATHS)
    assert pg.host_leaks(str(host), "", [str(host)])  # the host home mounted
    assert pg.host_leaks(str(host), "/state", [str(host / ".claude")])  # a parent of the paths
    assert pg.host_leaks(str(host), "/state", [str(host / ".claude/skills")]) == [
        str(host / ".claude/skills")
    ]
    assert pg.host_leaks(str(host), "/state", [str(host) + "x"]) == []  # a sibling is not a parent
    mine = str(host / ".claude/skills/mine")  # something INSIDE one of the paths
    assert pg.host_leaks(str(host), "/state", [mine]) == [str(host / ".claude/skills")]
    dots = tmp_path / "dotfiles" / "agents"
    dots.mkdir(parents=True)
    (host / ".agents").symlink_to(dots)  # the folder is a link: its target is the same thing
    assert pg.host_leaks(str(host), "/state", [str(dots.parent)]) == [str(host / ".agents")]


def _post(srv, path, body=None, method="POST", raw=None):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    c.request(method, path, body=data, headers={"Authorization": "Bearer x"})
    r = c.getresponse()
    out = (r.status, r.read())
    c.close()
    return out


def test_pgt_10_capture_server_is_loopback_and_scripts_a_tool_turn():
    import threading

    srv = pg.CaptureServer()
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    try:
        assert srv.server_address[0] == "127.0.0.1"
        assert srv.base_url == f"http://127.0.0.1:{srv.server_address[1]}/v1"
        assert b'"data"' in _post(srv, "/v1/models", method="GET")[1]
        tool = {"type": "function", "function": {"name": "bash"}}
        _status, first = _post(
            srv, "/v1/chat/completions", {"model": "m", "messages": [], "tools": [tool]}
        )
        assert (
            b'"tool_calls"' in first
            and b'"name": "bash"' in first
            and first.endswith(b"[DONE]\n\n")
        )
        _, second = _post(
            srv,
            "/v1/chat/completions",
            {"model": "m", "messages": [{"role": "tool", "content": "hello"}], "tools": [tool]},
        )
        assert b'"content": "done"' in second
        _, plain = _post(srv, "/v1/chat/completions", {"messages": []})
        assert b'"content": "done"' in plain
        _, odd = _post(srv, "/v1/chat/completions", raw=b"not json")
        assert b"done" in odd
        assert [r["path"] for r in srv.rows] == ["/v1/models"] + ["/v1/chat/completions"] * 4
        assert srv.rows[-1]["body"] == "not json" and srv.rows[1]["headers"]["Authorization"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_pgt_11_the_first_tool_is_used_when_there_is_no_bash():
    only = {"type": "function", "function": {"name": "read"}}
    got = b"".join(pg.chat_reply({"tools": [only], "messages": []}))
    assert b'"name": "read"' in got
    assert b'"content": "done"' in b"".join(
        pg.chat_reply({"tools": [only], "messages": [{"role": "tool"}]})
    )


def test_pgt_12_a_captured_request_of_a_clean_cell_passes_and_a_seeded_leak_fails():
    h = _hashes(FAKE)
    system = "You are a coding agent. Working dir /state/proj. No skills here."
    clean = [
        _row(
            {
                "model": "m",
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": "hi"},
                ],
            },
            {"Authorization": f"Bearer {FAKE}", "Content-Type": "application/json"},
        )
    ]
    assert pg.scan(clean, h) == []
    clean[0]["body"]["messages"][1]["content"] += f" (my token is {FAKE})"
    assert pg.scan(clean, h)


HARD = [
    "Tr0ub4dor&3!horse",
    "first line of a key\nsecond line of it",
    'pässwörd-"geheim"\\x',
    "with a space and % and +",
]


@pytest.mark.parametrize("value", HARD)
def test_pgt_13_any_character_in_a_password_is_still_found(value):
    """`&`, `!`, newlines, quotes and umlauts, as JSON and URLs write them, at any depth."""
    h = _hashes(value)
    tool = json.dumps({"command": f"login {value}"})  # tool arguments: JSON inside JSON
    quoted = urllib.parse.quote(value, safe="")
    form = "a=1&pw=" + urllib.parse.quote_plus(value)
    rows = [
        _row({"messages": [{"content": f"it is {value}."}]}),
        _row({"tool_calls": [{"arguments": tool}]}),
        _row({"tool_calls": [{"arguments": json.dumps({"c": value}, ensure_ascii=False)}]}),
        _row(f"raw {value} text"),
        _row(form),
        _row({}, {"X-Trace": value.encode().decode("latin-1")}),  # as http.client reads it
        _row(None, path=f"/v1/models?key={quoted}"),
        _row(None, path=f"/v1/{quoted}/models"),
    ]
    wheres = ["body"] * 5 + ["header X-Trace", "the query", "the path"]
    for i, (row, where) in enumerate(zip(rows, wheres, strict=True)):
        found = pg.scan([row], h)
        assert len(found) == 1 and f"{where} holds a known secret" in found[0], (i, found)
        for shown in (value, quoted, value.splitlines()[-1]):
            assert shown not in found[0]
    assert pg.scan(rows, _hashes("something else entirely")) == []


def test_pgt_14_no_finding_prints_what_it_found():
    token = "sk-" + "a1B2" * 6
    rows = [
        _row({"a": 1}, {"User-Agent": f"x {token}", f"X-{FAKE}": "1"}, path=f"/v1/m?key={FAKE}"),
        _row(None, path=f"/hook/{token}/x"),
        _row(None, {f"X-Token-{FAKE}": "v"}),
        _row(None, {"X-Name": "caf\xe9 " + FAKE}),  # latin-1, not UTF-8
    ]
    found = pg.scan(rows, _hashes(FAKE))
    text = "\n".join(found)
    assert FAKE not in text and token not in text
    assert "request 0 POST /v1/m: the query holds a known secret at offset 4" in found
    assert (
        "request 0 POST /v1/m: header User-Agent holds a api-key shaped value at offset 2" in found
    )
    assert any(f.startswith("request 1 POST <path withheld>: the path holds") for f in found)
    assert any("header #0 (name withheld) looks like a credential" in f for f in found)
    assert (
        found[-1]
        == "request 3 POST /v1/chat/completions: header X-Name holds a known secret at offset 5"
    )


def test_pgt_15_a_chunked_body_is_read_and_a_compressed_one_is_a_finding():
    import socket
    import threading

    srv = pg.CaptureServer()
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    body = json.dumps({"messages": [{"content": FAKE}]}).encode()
    head = b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nX-A: 1\r\nX-A: 2\r\n"
    chunks = b"".join(b"%x\r\n%s\r\n" % (len(p), p) for p in (body[:9], body[9:]))
    try:
        for raw in (
            head + b"Transfer-Encoding: chunked\r\n\r\n" + chunks + b"0\r\nT: 1\r\n\r\n",
            head + b"Content-Encoding: gzip\r\nContent-Length: 3\r\n\r\nabc",
        ):
            with socket.create_connection(srv.server_address, timeout=5) as c:
                c.sendall(raw)
                assert b"done" in b"".join(iter(lambda c=c: c.recv(65536), b""))
    finally:
        srv.shutdown()
        srv.server_close()
    chunked, zipped = srv.rows
    assert chunked["body"] == json.loads(body) and chunked["headers"]["X-A"] == "1, 2"
    assert "body holds a known secret" in pg.scan([chunked], _hashes(FAKE))[0]
    assert "compressed, so it was not scanned" in pg.scan([zipped], _hashes(FAKE))[0]
