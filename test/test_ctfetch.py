"""cct-fetch (etc/org-agent/cct-fetch.js): the in-box helper for the sandbox torrent-queue proxy.

Run against a fake proxy API on loopback, directly and through a fake CONNECT egress broker. No
network beyond 127.0.0.1; skipped when node is missing."""

import base64
import contextlib
import json
import os
import shutil
import socket
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import ClassVar

import pytest

from cct import egressbroker as eb
from cct import orgs
from cct.config import Config

JS = os.path.join(os.path.dirname(__file__), "..", "etc", "org-agent", "cct-fetch.js")
pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="node missing")
TOKEN = "t0ken-must-never-print"  # noqa: S105 -- a fake


class Api(BaseHTTPRequestHandler):
    seen: ClassVar[list] = []
    lanes: ClassVar[dict | None] = None  # category ("" = default) -> hashes the status list returns

    def log_message(self, *a):
        pass

    def _reply(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authed(self):
        if self.headers.get("X-Sandbox-Token") != TOKEN:
            self._reply(401, {"error": "bad token"})
            return False
        return True

    def do_GET(self):
        Api.seen.append((self.path, None))
        if not self._authed():
            return
        if self.path.startswith("/sandbox/details?hash="):
            self._ctl({"hash": self.path.split("=", 1)[1]})
        elif Api.lanes is not None and self.path.startswith("/sandbox/status"):
            lane = self.path.partition("category=")[2]
            self._reply(200, {"items": [{"hash": h, "name": "n"} for h in Api.lanes.get(lane, [])]})
        elif "category=resolve" in self.path:
            hs = ["abcdef01" + "1" * 32, "abcdef01" + "2" * 32, "ab12" + "c" * 36, "99887766"]
            self._reply(200, {"items": [{"hash": h, "name": "n"} for h in hs] + [None]})
        elif "category=bogus" in self.path:
            self._reply(400, {"error": "unknown category 'bogus'"})
        else:
            self._reply(
                200,
                {
                    "items": [
                        {
                            "hash": "dd8255ecdc7c",
                            "name": "Big Buck Bunny",
                            "state": "stoppedDL",
                            "progress": 0.5,
                            "capped": True,
                            "size": 2097152,
                        },
                        {
                            "hash": "ee9366fd1c0d",
                            "name": "debian-13.8-netinst",
                            "state": "stalledUP",
                            "progress": 1,
                            "size": 800 * 1048576,
                        },
                    ],
                    "day_total_bytes": 7,
                },
            )

    def _search(self, body):
        q = body["query"]
        if q in ("400", "429", "502", "503", "418"):
            self._reply(int(q), {"error": "backend words"})
        elif q == "none":
            self._reply(200, {"results": []})
        elif q == "sparse":
            self._reply(200, {"results": [{"title": None}]})
        elif q == "junk":
            self._reply(200, {"nope": 1})
        else:
            rows = [
                {
                    "title": "Ubuntu 24.04 ISO",
                    "size": 6 * 1024**3,
                    "seeders": 120,
                    "indexer": "idx-a",
                    "magnet": "magnet:?xt=urn:btih:aaa",
                },
                {
                    "title": "x" * 80,
                    "size": 512,
                    "seeders": 0,
                    "indexer": "idx-b",
                    "magnet": "magnet:?xt=urn:btih:bbb",
                },
                {"title": "Small", "size": 1536, "seeders": 3, "indexer": "idx-c", "magnet": "m"},
                {"title": "Mid", "size": 5 * 1048576, "seeders": 1, "indexer": "i", "magnet": "m"},
            ]
            self._reply(200, {"results": rows})

    def _web(self, body):
        if self.path == "/web/search":
            q = body["query"]
            if q.isdigit():
                self._reply(int(q), {"error": "backend words"})
            elif q == "none":
                self._reply(200, {"results": []})
            elif q == "ansi":
                self._reply(
                    200,
                    {
                        "results": [
                            {
                                "title": "\x1b[31mred\x1b[0m\x07 t",
                                "url": "http://a/\x1b]0;x\x07b",
                                "snippet": "s\x00n\nip " + "y" * 300,
                            }
                        ]
                    },
                )
            elif q == "junk":
                self._reply(200, "not-an-object")
            else:
                self._reply(
                    200,
                    {
                        "results": [
                            {
                                "title": "T%d" % i,
                                "url": "https://e/%d" % i,
                                "snippet": "snip %d" % i,
                            }
                            for i in range(25)
                        ]
                    },
                )
            return
        u = body["url"]
        if u.rsplit("/", 1)[-1].isdigit():
            self._reply(int(u.rsplit("/", 1)[-1]), {"error": "backend words"})
        elif u.endswith(".torrent"):
            self._reply(200, {"fetch_id": "f-123 \x1b[1m"})
        elif u.endswith("/empty"):
            self._reply(200, {"content_type": "text/plain", "text": ""})
        elif u.endswith("/ansi"):
            self._reply(
                200,
                {
                    "content_type": "text/html",
                    "text": "a\x1b[2Jb\x1b]8;;http://x\x07c\x1b[?25l\x1bP1;2q\x1b\\d\x1bM\x9b31m\r\nok\tz\x07\n",
                },
            )
        elif u.endswith("/short"):
            self._reply(200, {"content_type": "text/plain", "text": "one\ntwo\n"})
        else:  # /long: 450 numbered lines
            self._reply(
                200,
                {"content_type": "text/html", "text": "".join("line %d\n" % i for i in range(450))},
            )

    def _ctl(self, body):
        h = body["hash"]
        if h.startswith("0"):  # 0<code>aaa..: that status code
            self._reply(int(h[1:4]), {"error": "backend words"})
        elif self.path == "/sandbox/control":
            if body["action"] == "add_trackers":
                self._reply(200, {"added": 2, "dropped": 1})
            else:
                self._reply(200, {"ok": True})
        elif h.startswith("f000"):
            self._reply(200, "not-an-object")
        elif h.startswith("f001"):  # sparse and odd values
            self._reply(
                200,
                {
                    "name": None,
                    "progress": 7,
                    "eta": 8640000,
                    "ratio": "x",
                    "files": [None, {"index": 9, "priority": 3, "name": "a\x1b[31m.bin"}],
                },
            )
        elif h.startswith("f003"):
            self._reply(200, {"tags": "x, y,,"})
        elif h.startswith("f002"):
            self._reply(200, {"name": "empty", "files": "nope", "eta": 45, "progress": -1})
        else:
            files = [
                {"index": 0, "name": "d/a.iso", "size": 3 << 30, "progress": 0.5, "priority": 1},
                {"index": 1, "name": "d/b.txt", "size": 100, "progress": 1, "priority": 0},
                {"index": 2, "name": "d/c\x1b[2J.nfo", "size": 2048, "progress": 0, "priority": 7},
                {"name": "d/d.nfo", "size": 1, "progress": 0, "priority": "high"},
            ]
            self._reply(
                200,
                {
                    "name": "Big \x1b[31mBuck\x1b[0m Bunny",
                    "state": "downloading",
                    "progress": 0.425,
                    "size": 5 * 1024**3,
                    "dlspeed": 1572864,
                    "upspeed": 0,
                    "eta": 3725,
                    "num_seeds": 12,
                    "num_leechs": 3,
                    "ratio": 0.5,
                    "category": "iso",
                    "save_path": "iso/_quarantine",
                    "tags": ["a\x1b[1m", "b"],
                    "sequential_download": True,
                    "dl_limit": 524288,
                    "up_limit": 0,
                    "trackers": [
                        {"url": "udp://t.example:6969", "status": "working", "msg": "ok\x07"},
                        {"url": "http://t2/a", "status": "not working", "msg": ""},
                        None,
                    ],
                    "files": files,
                },
            )

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        Api.seen.append((self.path, body))
        if not self._authed():
            return
        if self.path == "/search":
            self._search(body)
            return
        if self.path.startswith("/web/"):
            self._web(body)
            return
        if self.path == "/sandbox/control":
            self._ctl(body)
            return
        if body.get("category") == "bogus":
            self._reply(400, {"error": "unknown category 'bogus'"})
        else:
            self._reply(
                200 if "magnet" in body or "torrent_b64" in body or "fetch_id" in body else 400,
                {"hash": "abcdef0123456789", "error": "need magnet"},
            )


@pytest.fixture
def api():
    Api.seen = []
    srv = HTTPServer(("127.0.0.1", 0), Api)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"127.0.0.1:{srv.server_port}"
    srv.shutdown()


def fetch(addr, *args, token=TOKEN, proxy="", done_dir=""):
    env = {"PATH": os.environ["PATH"], "CCT_FETCH_ADDR": addr}
    if done_dir:
        env["CCT_FETCH_DONE_DIR"] = done_dir
    if token:
        env["CCT_FETCH_TOKEN"] = token
    if proxy:
        env["HTTPS_PROXY"] = proxy
    return subprocess.run(["node", JS, *args], env=env, capture_output=True, text=True, timeout=30)


def test_cft_01_status_lists_the_category_and_never_prints_the_token(api):
    r = fetch(api, "status")
    assert r.returncode == 0
    assert (
        "dd8255ec" in r.stdout
        and "stoppedDL" in r.stdout
        and " 50%" in r.stdout
        and "CAPPED" in r.stdout
    )
    assert "today: 7 bytes" in r.stdout
    assert TOKEN not in r.stdout + r.stderr


def test_cft_02_add_a_magnet_and_a_torrent_file(api, tmp_path):
    r = fetch(api, "add", "magnet:?xt=urn:btih:abc&dn=ubuntu")
    assert r.returncode == 0 and r.stdout.strip() == "queued abcdef01"
    f = tmp_path / "x.torrent"
    f.write_bytes(b"d4:spami1ee")
    assert fetch(api, "add", str(f)).returncode == 0
    assert Api.seen[0] == ("/sandbox/add", {"magnet": "magnet:?xt=urn:btih:abc&dn=ubuntu"})
    path, body = Api.seen[1]
    assert (
        base64.b64decode(body["torrent_b64"]) == b"d4:spami1ee" and body["filename"] == "x.torrent"
    )


def test_cft_03_refusals_have_their_own_exit_codes(api, tmp_path):
    assert fetch(api, "status", token="").returncode == 2  # no secret in this box
    r = fetch(api, "status", token="wrong")  # noqa: S106
    assert r.returncode == 3 and "401" in r.stderr and "wrong" not in r.stderr
    # a secret stored with a trailing newline still works (node rejects a newline in a header)
    assert fetch(api, "status", token=TOKEN + "\n").returncode == 0
    r = fetch(api, "add", "magnet:?xt=urn:btih:abc", token="wrong")  # noqa: S106
    assert r.returncode == 3 and "401" in r.stderr and "wrong" not in r.stderr
    for bad in (
        ["add"],
        ["add", "http://x"],
        ["add", str(tmp_path / "missing.torrent")],
        ["add", "a", "b"],
        ["nope"],
        [],
    ):
        assert fetch(api, *bad).returncode == 64, bad


def test_cft_04_through_the_egress_broker_with_connect(api):
    host, port = api.split(":")
    log = []

    def broker(srv):
        for _ in range(2):  # the two requests that reach the broker
            c, _ = srv.accept()
            head = b""
            while b"\r\n\r\n" not in head:
                head += c.recv(4096)
            target = head.split()[1].decode()
            log.append(target)
            if target != api:
                c.sendall(b"HTTP/1.1 403 cct-egress\r\nContent-Length: 0\r\n\r\n")
                c.close()
                continue
            up = socket.create_connection((host, int(port)))
            c.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")

            def pipe(a, b):
                with contextlib.suppress(OSError):
                    while d := a.recv(4096):
                        b.sendall(d)
                b.close()

            threading.Thread(target=pipe, args=(c, up), daemon=True).start()
            threading.Thread(target=pipe, args=(up, c), daemon=True).start()

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    threading.Thread(target=broker, args=(srv,), daemon=True).start()
    proxy = f"http://127.0.0.1:{srv.getsockname()[1]}"
    r = fetch(api, "status", proxy=proxy)
    assert r.returncode == 0 and "Big Buck Bunny" in r.stdout and log == [api]
    # an address that is not on the allowlist is refused by the broker: a clear message, no token
    r = fetch("127.0.0.1:9", "status", proxy=proxy)
    assert r.returncode == 1 and "allowlist" in r.stderr and TOKEN not in r.stderr
    # a broker that is not there
    r = fetch(api, "status", proxy="http://127.0.0.1:1")
    assert r.returncode == 1 and "proxy failed" in r.stderr
    srv.close()


def test_cft_08_status_shows_the_size_and_where_a_finished_item_is(api):
    r = fetch(api, "status")
    assert "Big Buck Bunny  2 MiB CAPPED" in r.stdout
    assert "debian-13.8-netinst  800 MiB" in r.stdout and " 100%" in r.stdout
    assert "done: <quarantine>/debian-13.8-netinst/ (queue host" in r.stdout
    assert r.stdout.count("done:") == 1  # the half-done one has no location yet
    r = fetch(api, "status", done_dir="/srv/example/done//")
    assert "done: /srv/example/done/debian-13.8-netinst/ (queue host" in r.stdout


def test_cft_09_category_is_passed_through_and_the_proxy_decides(api):
    r = fetch(api, "add", "--category", "iso", "magnet:?xt=urn:btih:abc")
    assert r.returncode == 0 and r.stdout.strip() == "queued abcdef01 -> iso"
    want = {"magnet": "magnet:?xt=urn:btih:abc", "category": "iso"}
    assert Api.seen[-1] == ("/sandbox/add", want)
    # an unknown name is the proxy's refusal, shown as is (nothing is whitelisted in cct-fetch)
    r = fetch(api, "add", "magnet:?xt=urn:btih:abc", "--category", "bogus")
    assert r.returncode == 3 and "unknown category 'bogus'" in r.stderr
    r = fetch(api, "status", "--category", "bogus")
    assert r.returncode == 3 and "unknown category" in r.stderr
    # no --category: the body has none, today's behaviour
    fetch(api, "add", "magnet:?xt=urn:btih:abc")
    assert "category" not in Api.seen[-1][1]


def test_cft_10_status_for_a_category_names_the_library_quarantine(api):
    r = fetch(api, "status", "--category", "iso", done_dir="/srv/example/done")
    assert Api.seen[-1][0] == "/sandbox/status?category=iso"
    want = "done: <iso library>/_quarantine/<YYYY-MM-DD>-debian-13.8-netinst/ (queue host"
    assert want in r.stdout
    assert "/srv/example/done" not in r.stdout


def test_cft_11_a_bad_category_is_a_usage_error(api):
    for bad in (["status", "--category"], ["add", "magnet:?x", "--category", "Bad Name"]):
        r = fetch(api, *bad)
        assert r.returncode == 64 and "--category" in r.stderr, bad


def test_cft_12_search_prints_the_table_the_magnets_and_the_hint(api):
    r = fetch(api, "search", "ubuntu", "--category", "iso")
    assert r.returncode == 0, r.stderr
    assert Api.seen[-1] == ("/search", {"query": "ubuntu", "category": "iso"})
    lines = r.stdout.splitlines()
    assert lines[0].split() == ["#", "title", "size", "seeds", "indexer"]
    assert " 1  Ubuntu 24.04 ISO" in lines[1] and "6.0 GiB" in lines[1] and "idx-a" in lines[1]
    assert "120" in lines[1]
    assert "512 B" in lines[2] and ("x" * 59 + "~") in lines[2]  # long titles are cut
    assert "1.5 KiB" in lines[3] and "5.0 MiB" in lines[4]
    assert " 1  magnet:?xt=urn:btih:aaa" in lines
    assert lines[-1] == "queue one: cct-fetch add --category iso '<magnet of the row>'"
    assert TOKEN not in r.stdout + r.stderr
    # no --category: no key in the body, a placeholder in the hint
    r = fetch(api, "search", "  ubuntu  ")
    assert Api.seen[-1] == ("/search", {"query": "ubuntu"})
    assert "--category <category> '" in r.stdout


def test_cft_13_search_with_no_hits_or_odd_rows(api):
    assert fetch(api, "search", "none").stdout == "(no results)\n"
    assert fetch(api, "search", "junk").stdout == "(no results)\n"
    r = fetch(api, "search", "sparse")
    assert r.returncode == 0 and "(none)" in r.stdout and "0 B" in r.stdout


def test_cft_14_each_search_status_code_has_a_one_line_message(api):
    want = {
        "400": "bad request",
        "429": "shared by everyone",
        "502": "search backend",
        "503": "paused",
        "418": "search failed (HTTP 418)",
    }
    for code, text in want.items():
        r = fetch(api, "search", code)
        assert r.returncode == 3 and text in r.stderr and f"HTTP {code}" in r.stderr, code
        assert len(r.stderr.strip().splitlines()) == 1 and "backend words" not in r.stderr
    r = fetch(api, "search", "x", token="wrong")  # noqa: S106
    assert r.returncode == 3 and "401" in r.stderr and "wrong" not in r.stderr


def test_cft_15_search_checks_the_query_before_any_call(api):
    assert fetch(api, "search", "x" * 200).returncode == 0
    n = len(Api.seen)
    r = fetch(api, "search", "x" * 201)
    assert r.returncode == 64 and "201" in r.stderr and "200" in r.stderr
    r = fetch(api, "search", "   ")
    assert r.returncode == 64 and "non-empty" in r.stderr
    for bad in (["search"], ["search", "a", "b"]):
        assert fetch(api, *bad).returncode == 64, bad
    assert len(Api.seen) == n
    assert fetch(api, "search", "q", token="").returncode == 2


def test_cft_16_the_category_name_is_sent_as_given(api):
    for c in ("iso", "docs"):  # the proxy owns the names: nothing is mapped
        fetch(api, "search", "q", "--category", c)
        assert Api.seen[-1][1]["category"] == c
        fetch(api, "add", "--category", c, "magnet:?xt=urn:btih:abc")
        assert Api.seen[-1][1]["category"] == c
        fetch(api, "status", "--category", c)
        assert Api.seen[-1][0] == "/sandbox/status?category=" + c


def test_cft_17_search_goes_through_the_egress_broker(api):
    host, port = api.split(":")
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)

    def broker():
        c, _ = srv.accept()
        head = b""
        while b"\r\n\r\n" not in head:
            head += c.recv(4096)
        up = socket.create_connection((host, int(port)))
        c.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
        for a, b in ((c, up), (up, c)):
            threading.Thread(target=_pipe, args=(a, b), daemon=True).start()

    def _pipe(a, b):
        with contextlib.suppress(OSError):
            while d := a.recv(4096):
                b.sendall(d)
        b.close()

    threading.Thread(target=broker, daemon=True).start()
    r = fetch(api, "search", "ubuntu", proxy=f"http://127.0.0.1:{srv.getsockname()[1]}")
    assert r.returncode == 0 and "Ubuntu 24.04 ISO" in r.stdout
    srv.close()


def test_cft_18_web_search_prints_a_numbered_list(api):
    r = fetch(api, "web-search", "  rust async  ")
    assert r.returncode == 0 and TOKEN not in r.stdout
    assert Api.seen[-1] == ("/web/search", {"query": "rust async"})
    out = r.stdout.splitlines()
    assert out[:3] == ["1. T0", "   https://e/0", "   snip 0"]
    assert "20. T19" in r.stdout and "21." not in r.stdout  # at most 20 rows
    assert out[-1] == "read one: cct-fetch read <url>"
    assert fetch(api, "web-search", "none").stdout == "(no results)\n"
    assert fetch(api, "web-search", "junk").stdout == "(no results)\n"


def test_cft_19_web_search_status_codes_and_query_checks(api):
    want = {
        "400": "bad request",
        "403": "not a public",
        "429": "60 per hour",
        "502": "unreachable",
        "503": "paused",
        "418": "request failed",
    }
    for code, text in want.items():
        r = fetch(api, "web-search", code)
        assert r.returncode == 3 and text in r.stderr and f"HTTP {code}" in r.stderr, code
        assert len(r.stderr.strip().splitlines()) == 1 and "backend words" not in r.stderr
    r = fetch(api, "web-search", "x", token="wrong")  # noqa: S106
    assert r.returncode == 3 and "401" in r.stderr and "wrong" not in r.stderr
    assert fetch(api, "web-search", "x" * 200).returncode == 0
    n = len(Api.seen)
    r = fetch(api, "web-search", "x" * 201)
    assert r.returncode == 64 and "201" in r.stderr
    r = fetch(api, "web-search", "  ")
    assert r.returncode == 64 and "non-empty" in r.stderr
    for bad in (["web-search"], ["web-search", "a", "b"], ["web-search", "a", "--more", "1"]):
        assert fetch(api, *bad).returncode == 64, bad
    assert len(Api.seen) == n
    assert fetch(api, "web-search", "q", token="").returncode == 2


def test_cft_20_read_pages_with_more(api):
    r = fetch(api, "read", "https://e/long")
    assert r.returncode == 0 and Api.seen[-1] == ("/web/read", {"url": "https://e/long"})
    out = r.stdout.splitlines()
    assert out[0] == "line 0" and out[199] == "line 199" and len(out) == 201
    assert out[-1] == "more: cct-fetch read https://e/long --more 200"
    out = fetch(api, "read", "https://e/long", "--more", "200").stdout.splitlines()
    assert out[0] == "line 200" and out[-1] == "more: cct-fetch read https://e/long --more 400"
    out = fetch(
        api, "read", "--more", "400", "https://e/long"
    ).stdout.splitlines()  # flag first works too
    assert out[0] == "line 400" and out[-1] == "line 449" and len(out) == 50  # last page: no hint
    assert fetch(api, "read", "https://e/long", "--more", "0").stdout.startswith("line 0\n")
    assert (
        fetch(api, "read", "https://e/long", "--more", "450").stdout
        == "(nothing at line 450: the page has 450 lines)\n"
    )
    assert fetch(api, "read", "https://e/short").stdout == "one\ntwo\n"
    assert fetch(api, "read", "https://e/empty").stdout == "(empty page)\n"


def test_cft_21_read_quotes_the_url_in_the_hint(api):
    r = fetch(api, "read", "https://e/long?a=1&b=it's")
    assert (
        r.stdout.splitlines()[-1]
        == "more: cct-fetch read 'https://e/long?a=1&b=it'\\''s' --more 200"
    )


def test_cft_22_read_a_torrent_link_gives_the_fetch_id(api):
    r = fetch(api, "read", "https://e/x.torrent")
    assert r.returncode == 0 and r.stdout == "torrent: cct-fetch add --fetch-id f-123\n"


def test_cft_23_read_status_codes_and_usage(api):
    want = {
        "400": "bad request",
        "403": "not a public",
        "429": "60 per hour",
        "502": "unreachable",
        "503": "paused",
        "418": "request failed",
    }
    for code, text in want.items():
        r = fetch(api, "read", "https://e/" + code)
        assert r.returncode == 3 and text in r.stderr and f"HTTP {code}" in r.stderr, code
        assert len(r.stderr.strip().splitlines()) == 1 and "backend words" not in r.stderr
    r = fetch(api, "read", "https://e/x", token="wrong")  # noqa: S106
    assert r.returncode == 3 and "401" in r.stderr
    n = len(Api.seen)
    for bad in (
        ["read"],
        ["read", "u", "v"],
        ["read", "u", "--more", "-1"],
        ["read", "u", "--more", "x"],
        ["read", "u", "--more"],
        ["read", "u", "--fetch-id", "a"],
    ):
        assert fetch(api, *bad).returncode == 64, bad
    assert len(Api.seen) == n
    assert fetch(api, "read", "https://e/long", token="").returncode == 2


def test_cft_24_add_fetch_id(api):
    r = fetch(api, "add", "--fetch-id", "f-123")
    assert r.returncode == 0 and r.stdout == "queued abcdef01\n"
    assert Api.seen[-1] == ("/sandbox/add", {"fetch_id": "f-123"})
    fetch(api, "add", "--category", "docs", "--fetch-id", "f_9")
    assert Api.seen[-1] == ("/sandbox/add", {"fetch_id": "f_9", "category": "docs"})
    n = len(Api.seen)
    for bad in (
        ["--fetch-id", "bad id!"],
        ["--fetch-id", "a" * 129],
        ["--fetch-id"],
        ["--fetch-id", "a", "magnet:?x"],
        ["--fetch-id", "a", "--more", "1"],
        ["--fetch-id", "a", "b"],
    ):
        assert fetch(api, "add", *bad).returncode == 64, bad
    assert len(Api.seen) == n
    assert fetch(api, "add", "--fetch-id", "a", token="").returncode == 2
    assert (
        fetch(api, "add", "magnet:?xt=urn:btih:abc").stdout == "queued abcdef01\n"
    )  # the other forms are unchanged


def test_cft_25_server_text_is_stripped_of_control_and_ansi_chars(api):
    r = fetch(api, "web-search", "ansi")
    assert (
        r.returncode == 0
        and "\x1b" not in r.stdout
        and "\x07" not in r.stdout
        and "\x00" not in r.stdout
    )
    lines = r.stdout.splitlines()
    assert lines[0] == "1. red t" and lines[1] == "   http://a/b"
    assert lines[2].startswith("   sn ip yyy") and lines[2].endswith("~") and len(lines[2]) == 203
    r = fetch(api, "read", "https://e/ansi")
    assert r.stdout == "abcd\nok\tz\n"
    assert not any(c in r.stdout for c in "\x1b\x07\x9b\r")
    r = fetch(api, "read", "https://e/x.torrent")
    assert "\x1b" not in r.stdout


def test_cft_26_web_goes_through_the_egress_broker(api):
    host, port = api.split(":")
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)

    def pipe(a, b):
        with contextlib.suppress(OSError):
            while d := a.recv(4096):
                b.sendall(d)
        b.close()

    def broker():
        c, _ = srv.accept()
        head = b""
        while b"\r\n\r\n" not in head:
            head += c.recv(4096)
        up = socket.create_connection((host, int(port)))
        c.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
        for a, b in ((c, up), (up, c)):
            threading.Thread(target=pipe, args=(a, b), daemon=True).start()

    threading.Thread(target=broker, daemon=True).start()
    r = fetch(api, "read", "https://e/short", proxy=f"http://127.0.0.1:{srv.getsockname()[1]}")
    assert r.returncode == 0 and r.stdout == "one\ntwo\n"
    srv.close()


H40 = "ab" * 20
H64 = "CD" * 32


def test_cft_27_details_prints_the_status_and_the_numbered_files(api):
    r = fetch(api, "details", H40.upper())
    assert r.returncode == 0 and TOKEN not in r.stdout + r.stderr
    assert Api.seen[-1] == ("/sandbox/details?hash=" + H40, None)
    out = r.stdout.splitlines()
    assert out[0] == "name:      Big Buck Bunny" and out[1] == "hash:      " + H40
    assert out[2] == "state:     downloading   progress 42.5%   size 5.0 GiB"
    assert out[3] == "speed:     down 1.5 MiB/s   up 0 B/s   ETA 1h02m"
    assert out[4] == "peers:     seeds 12   peers 3   ratio 0.50"
    assert out[5] == "category:  iso   save path iso/_quarantine"
    assert out[6] == "limits:    down 512.0 KiB/s   up none   sequential on   tags a, b"
    assert out[7] == "tracker:   udp://t.example:6969  working  ok"
    assert out[8] == "tracker:   http://t2/a  not working"
    assert out[9] == "tracker:     ?" and out[10] == "files:"
    assert out[11].split() == ["idx", "progress", "priority", "size", "path"]
    rows = [x.split() for x in out[12:]]
    assert rows[0] == ["0", "50.0%", "normal", "3.0", "GiB", "d/a.iso"]
    assert rows[1] == ["1", "100.0%", "skip", "100", "B", "d/b.txt"]
    assert rows[2][:3] == ["2", "0.0%", "max"] and rows[2][-1] == "d/c.nfo"  # ANSI stripped
    assert rows[3][:3] == ["3", "0.0%", "high"]  # no index from the server: its position
    assert "\x1b" not in r.stdout
    assert (
        fetch(api, "details", H64).returncode == 0
        and Api.seen[-1][0] == "/sandbox/details?hash=" + H64.lower()
    )


def test_cft_28_details_odd_replies(api):
    h = lambda p: p + "a" * (40 - len(p))  # noqa: E731
    r = fetch(api, "details", h("f001"))
    assert r.returncode == 0
    out = r.stdout.splitlines()
    assert out[0] == "name:      (unnamed)" and out[1].startswith("hash:")
    assert "progress 100.0%" in out[2] and "state:     ?" in out[2] and "ETA -" in out[3]
    assert "ratio 0.00" in out[4]
    assert out[5] == "category:  (none: sandbox quarantine)   save path ?"
    assert out[6] == "limits:    down none   up none   sequential off   tags -"
    assert out[9].split() == ["0", "0.0%", "?", "0", "B"]  # a null row
    assert out[10].split() == ["9", "0.0%", "3", "0", "B", "a.bin"]
    r = fetch(api, "details", h("f002"))
    assert "progress 0.0%" in r.stdout and "ETA 45s" in r.stdout
    assert r.stdout.splitlines()[-1] == "files:     (none listed)"
    r = fetch(api, "details", h("f000"))  # not an object: an empty status, no crash
    assert r.returncode == 0 and "name:      (unnamed)" in r.stdout
    r = fetch(api, "details", h("f003"))  # tags as a comma string
    assert "tags x, y" in r.stdout


def test_cft_29_details_and_control_status_codes(api):
    want = {
        "400": "bad request",
        "403": "does not allow",
        "404": "unknown hash",
        "429": "limit reached",
        "502": "unreachable",
        "503": "paused",
        "418": "request failed",
    }
    for verb in (["details", None], ["control", None, "pause"]):
        for code, text in want.items():
            args = [("0" + code).ljust(40, "a") if a is None else a for a in verb]
            r = fetch(api, *args)
            assert r.returncode == 3 and text in r.stderr and f"HTTP {code}" in r.stderr, code
            assert len(r.stderr.strip().splitlines()) == 1 and "backend words" not in r.stderr
        args = [H40 if a is None else a for a in verb]
        r = fetch(api, *args, token="wrong")  # noqa: S106
        assert r.returncode == 3 and "401" in r.stderr and "wrong" not in r.stderr
        assert fetch(api, *args, token="").returncode == 2


def test_cft_30_control_sends_each_action_body(api):
    cases = [
        (["pause"], {"action": "pause"}),
        (
            ["add-trackers", "udp://t.example:6969/announce", "https://t2/a", "http://t3"],
            {
                "action": "add_trackers",
                "urls": ["udp://t.example:6969/announce", "https://t2/a", "http://t3"],
            },
        ),
        (["resume"], {"action": "resume"}),
        (["force-start"], {"action": "force_start"}),
        (["recheck"], {"action": "recheck"}),
        (["reannounce"], {"action": "reannounce"}),
        (
            ["files", "0,2,2,10", "skip"],
            {"action": "set_file_priority", "indexes": [0, 2, 10], "priority": 0},
        ),
        (["files", "3", "max"], {"action": "set_file_priority", "indexes": [3], "priority": 7}),
        (["files", "3", "high"], {"action": "set_file_priority", "indexes": [3], "priority": 6}),
        (["files", "3", "normal"], {"action": "set_file_priority", "indexes": [3], "priority": 1}),
        (["dl-limit", "512"], {"action": "set_dl_limit", "bytes_per_s": 524288}),
        (["dl-limit", "0"], {"action": "set_dl_limit", "bytes_per_s": 0}),
        (["dl-limit", "48828"], {"action": "set_dl_limit", "bytes_per_s": 48828 * 1024}),
        (["ul-limit", "64"], {"action": "set_ul_limit", "bytes_per_s": 65536}),
        (["sequential", "on"], {"action": "set_sequential", "on": True}),
        (["sequential", "off"], {"action": "set_sequential", "on": False}),
    ]
    for args, extra in cases:
        r = fetch(api, "control", H64, *args)
        assert r.returncode == 0, (args, r.stderr)
        tail = "  (added 2, dropped 1)" if args[0] == "add-trackers" else ""
        assert r.stdout == f"{H64.lower()[:8]} {' '.join(args)}: ok{tail}\n"
        assert Api.seen[-1] == ("/sandbox/control", {"hash": H64.lower(), **extra})
        assert TOKEN not in r.stdout + r.stderr


def test_cft_31_control_validates_before_any_call(api):
    n = len(Api.seen)
    bad = [
        ["control"],
        ["control", H40],  # no action
        ["control", "abc", "pause"],  # short hash
        ["control", "g" * 40, "pause"],
        ["control", H40 + "0", "pause"],
        ["control", H40, "explode"],
        ["control", H40, "constructor"],
        ["control", H40, "pause", "now"],
        ["control", H40, "resume", "x"],
        ["control", H40, "files"],
        ["control", H40, "files", "1,2"],
        ["control", H40, "files", "1,,2", "skip"],
        ["control", H40, "files", "a", "skip"],
        ["control", H40, "files", "-1", "skip"],
        ["control", H40, "files", "1234567", "skip"],
        ["control", H40, "files", "1", "urgent"],
        ["control", H40, "files", "1", "skip", "x"],
        ["control", H40, "dl-limit"],
        ["control", H40, "dl-limit", "-5"],
        ["control", H40, "dl-limit", "1.5"],
        ["control", H40, "dl-limit", "abc"],
        ["control", H40, "dl-limit", "12345678901"],
        ["control", H40, "dl-limit", "48829"],
        ["control", "abcde", "pause"],
        ["control", H40, "ul-limit", "1", "2"],
        ["control", H40, "add-trackers"],
        ["control", H40, "add-trackers", "ftp://x/a"],
        ["control", H40, "add-trackers", "javascript:alert(1)"],
        ["control", H40, "add-trackers", "http://"],
        ["control", H40, "add-trackers", "nonsense"],
        ["control", H40, "add-trackers", "http://ok/a", "http://bad host/"],
        ["control", H40, "add-trackers", "http://x/\u00e9"],
        ["control", H40, "add-trackers", "http://x/" + "a" * 2000],
        ["control", H40, "add-trackers", *["http://t/%d" % i for i in range(21)]],
        ["control", H40, "sequential"],
        ["control", H40, "sequential", "maybe"],
        ["control", H40, "pause", "--more", "1"],
        ["details"],
        ["details", "abc"],
        ["details", H40, "x"],
        ["details", H40, "--fetch-id", "x"],
    ]
    for args in bad:
        r = fetch(api, *args)
        assert r.returncode == 64, (args, r.stderr)
        assert r.stderr.startswith("cct-fetch: ") and len(r.stderr.strip().splitlines()) == 1
    assert len(Api.seen) == n  # nothing reached the proxy
    assert "hex" in fetch(api, "details", "abc").stderr


def test_cft_33_a_short_prefix_is_resolved_through_the_status_list(api):
    full = "abcdef01" + "1" * 32
    r = fetch(api, "details", "ABCDEF011", "--category", "resolve")
    assert r.returncode == 0, r.stderr
    assert [p for p, _ in Api.seen] == [
        "/sandbox/status?category=resolve",
        "/sandbox/details?hash=" + full,
    ]
    assert "hash:      " + full in r.stdout
    r = fetch(api, "control", "ab12cc", "pause", "--category", "resolve")
    assert r.returncode == 0 and r.stdout == "ab12cccc pause: ok\n"
    assert Api.seen[-1] == ("/sandbox/control", {"hash": "ab12" + "c" * 36, "action": "pause"})
    n = len(Api.seen)
    r = fetch(api, "details", "abcdef01", "--category", "resolve")  # two torrents start with it
    assert r.returncode == 3 and "ambiguous" in r.stderr
    assert "abcdef011111" in r.stderr and "abcdef012222" in r.stderr
    r = fetch(api, "control", "123456", "pause", "--category", "resolve")
    assert r.returncode == 3 and "no torrent starts with 123456" in r.stderr
    r = fetch(api, "details", "998877", "--category", "resolve")  # listed without its full hash
    assert r.returncode == 3 and "full 40-hex" in r.stderr
    assert not any(
        p.startswith("/sandbox/details") or p == "/sandbox/control" for p, _ in Api.seen[n:]
    )
    r = fetch(api, "details", "abcdef", "--category", "bogus")  # the status call itself fails
    assert r.returncode == 3 and "bad request" in r.stderr
    assert fetch(api, "details", "abcdef01", token="").returncode == 2


@pytest.fixture
def lanes():
    Api.lanes = {}
    yield Api.lanes
    Api.lanes = None


def test_cft_34_a_short_hash_is_looked_up_in_one_status_list(api, lanes):
    one = "a63b8ca6" + "1" * 32
    lanes["iso"] = [one]
    r = fetch(api, "details", "a63b8ca6", "--category", "iso")
    assert r.returncode == 0, r.stderr
    assert [p for p, _ in Api.seen] == [
        "/sandbox/status?category=iso",
        "/sandbox/details?hash=" + one,
    ]
    lanes[""] = [one]
    r = fetch(api, "control", "A63B8CA6", "pause")
    assert r.returncode == 0 and r.stdout == "a63b8ca6 pause: ok\n"
    assert Api.seen[-1] == ("/sandbox/control", {"hash": one, "action": "pause"})


def test_cft_35_the_same_full_hash_listed_twice_is_one_match(api, lanes):
    full = "a63b8ca6" + "2" * 32
    lanes[""] = [full, full.upper(), "ffffffff" + "3" * 32]
    r = fetch(api, "details", "a63b8c")
    assert r.returncode == 0, r.stderr
    assert Api.seen[-1][0] == "/sandbox/details?hash=" + full


def test_cft_36_two_different_hashes_are_ambiguous(api, lanes):
    lanes[""] = ["a63b8ca6" + "1" * 32, "a63b8ca6" + "2" * 32]
    r = fetch(api, "control", "a63b8ca6", "pause")
    assert r.returncode == 3 and "ambiguous" in r.stderr
    assert "a63b8ca61111 a63b8ca62222" in r.stderr
    assert [p for p, _ in Api.seen] == ["/sandbox/status"]  # nothing was sent to control


def test_cft_37_no_match_names_the_category_flag_only_without_one(api, lanes):
    lanes["iso"] = ["a63b8ca6" + "1" * 32]
    r = fetch(api, "details", "a63b8ca6")  # listed under a category, not in the default list
    assert r.returncode == 3 and "no torrent starts with a63b8ca6" in r.stderr
    assert "--category" in r.stderr
    r = fetch(api, "details", "bbbbbb", "--category", "iso")
    assert r.returncode == 3 and "no torrent starts with bbbbbb" in r.stderr
    assert "--category" not in r.stderr


def test_cft_32_details_and_control_go_through_the_egress_broker(api):
    host, port = api.split(":")
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    targets = []

    def pipe(a, b):
        with contextlib.suppress(OSError):
            while d := a.recv(4096):
                b.sendall(d)
        b.close()

    def broker():
        for _ in range(2):
            c, _ = srv.accept()
            head = b""
            while b"\r\n\r\n" not in head:
                head += c.recv(4096)
            targets.append(head.split()[1].decode())
            up = socket.create_connection((host, int(port)))
            c.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            for a, b in ((c, up), (up, c)):
                threading.Thread(target=pipe, args=(a, b), daemon=True).start()

    threading.Thread(target=broker, daemon=True).start()
    proxy = f"http://127.0.0.1:{srv.getsockname()[1]}"
    assert fetch(api, "details", H40, proxy=proxy).returncode == 0
    assert fetch(api, "control", H40, "pause", proxy=proxy).returncode == 0
    assert targets == [api, api]
    srv.close()


class Report(BaseHTTPRequestHandler):
    seen: ClassVar[list] = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        Report.seen.append((self.path, body, self.headers.get("X-Sandbox-Token")))
        code = 400 if body["text"] == "refuse me" else 200
        self.send_response(code)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")


@pytest.fixture
def relay_addr():
    Report.seen = []
    srv = HTTPServer(("127.0.0.1", 0), Report)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"127.0.0.1:{srv.server_port}"
    srv.shutdown()


def _report(addr, *args):
    env = {"PATH": os.environ["PATH"], "CCT_REPORT_ADDR": addr}
    return subprocess.run(
        ["node", JS, "report", *args], env=env, capture_output=True, text=True, timeout=30
    )


def test_cft_report_posts_text_to_the_report_addr_and_shows_only_ok(relay_addr):
    r = _report(relay_addr, "bug: x")
    assert r.returncode == 0 and r.stdout.strip() == "reported"
    assert Report.seen == [("/report", {"text": "bug: x"}, None)]  # no token needed, none sent


def test_cft_report_refusals_and_usage(relay_addr):
    assert _report(relay_addr, "x" * 1501).returncode == 64  # too long: refused before any call
    assert _report(relay_addr, "  ").returncode == 64
    assert _report(relay_addr).returncode == 64
    assert _report(relay_addr, "a", "b").returncode == 64
    assert Report.seen == []
    r = _report(relay_addr, "refuse me")
    assert r.returncode == 3 and "HTTP 400" in r.stderr


def test_cft_no_proxy_address_is_refused_with_a_clear_line():
    env = {"PATH": os.environ["PATH"], "CCT_FETCH_TOKEN": TOKEN}
    r = subprocess.run(["node", JS, "status"], env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 2 and "CCT_FETCH_ADDR is not set" in r.stderr
    assert TOKEN not in r.stdout + r.stderr


def test_cft_the_proxy_address_is_trimmed(api):
    r = fetch(api + "\n", "status")
    assert r.returncode == 0 and "dd8255ec" in r.stdout


@pytest.mark.parametrize("bad", ["http://h:1", "h:1\nx:2", "h", "h:123456", "a b:1"])
def test_cft_an_address_that_is_not_one_host_port_is_refused(bad):
    r = fetch(bad, "status")
    assert r.returncode == 2 and "not one host:port" in r.stderr and TOKEN not in r.stderr


def test_cft_check_accepts_a_good_address_without_connecting_or_a_token():
    r = fetch("192.0.2.9:8191", "check", token="")
    assert r.returncode == 0 and r.stdout == "cct-fetch: fetch_addr ok\n"
    assert Api.seen == [] or "192.0.2.9" not in str(Api.seen)


@pytest.mark.parametrize(
    ("addr", "word"),
    [
        ("", "missing"),
        ("h", "bad"),
        ("h:0", "bad"),
        ("h:65536", "bad"),
        ("http://zz-host:1", "bad"),
    ],
)
def test_cft_check_names_the_secret_and_never_the_address(addr, word):
    r = fetch(addr, "check")
    assert r.returncode == 2 and "fetch_addr" in r.stderr and word in r.stderr
    assert "zz-host" not in r.stderr + r.stdout and TOKEN not in r.stderr


class Queue(BaseHTTPRequestHandler):
    """A stand-in queue proxy that owns the category names and refuses any other."""

    names: ClassVar[tuple] = ("software", "video", "audio", "documents", "other")
    full = "c0ffee00" + "4" * 32
    seen: ClassVar[list] = []

    def log_message(self, *a):
        pass

    def _answer(self, category, obj):
        ok = category in self.names
        data = json.dumps(obj if ok else {"error": "unknown category " + category}).encode()
        self.send_response(200 if ok else 400)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        Queue.seen.append(self.path)
        if self.path.startswith("/sandbox/details"):
            return self._answer("software", {"name": "netinst"})
        category = self.path.partition("category=")[2]
        return self._answer(category, {"items": [{"hash": self.full, "name": "netinst"}]})

    def do_POST(self):
        Queue.seen.append(self.path)
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self._answer(body["category"], {"hash": self.full})


def test_cft_38_category_names_end_to_end_through_the_egress_broker(tmp_path, human_caller):
    """cct-fetch -> the box's TCP forwarder -> the real egress broker -> the queue proxy."""
    Queue.seen = []
    proxy_srv = HTTPServer(("127.0.0.1", 0), Queue)
    threading.Thread(target=proxy_srv.serve_forever, daemon=True).start()
    addr = f"127.0.0.1:{proxy_srv.server_port}"
    home = tmp_path / "home"
    home.mkdir()
    cfg = Config.from_env({"HOME": str(home), "PATH": "/usr/bin:/bin", "CCT_TEST_MODE": "1"})
    orgs.add_org_file(cfg, "acme")
    eb.command(cfg, "set-net", ["acme", "allowlist", "allow=" + addr], False)
    sock = str(tmp_path / "b.sock")
    broker = eb.Broker(sock, cfg, "acme")
    threading.Thread(target=broker.serve_forever, daemon=True).start()
    front = socket.socket()  # what cct-fwd does in the box: TCP in, the broker's socket out
    front.bind(("127.0.0.1", 0))
    front.listen(8)

    def pipe(a, b):
        with contextlib.suppress(OSError):
            while data := a.recv(65536):
                b.sendall(data)
            b.shutdown(socket.SHUT_WR)

    def forward():
        with contextlib.suppress(OSError):
            while True:
                c = front.accept()[0]
                up = socket.socket(socket.AF_UNIX)
                up.connect(sock)
                for a, b in ((c, up), (up, c)):
                    threading.Thread(target=pipe, args=(a, b), daemon=True).start()

    threading.Thread(target=forward, daemon=True).start()
    via = f"http://127.0.0.1:{front.getsockname()[1]}"
    magnet = "magnet:?xt=urn:btih:abc"
    try:
        r = fetch(addr, "add", "--category", "software", magnet, proxy=via)
        assert r.returncode == 0 and r.stdout.strip() == "queued c0ffee00 -> software", r.stderr
        r = fetch(addr, "details", "c0ffee00", "--category", "software", proxy=via)
        assert r.returncode == 0 and "netinst" in r.stdout, r.stderr
        for args in (["add", magnet], ["status"], ["search", "q"]):
            r = fetch(addr, *args, "--category", "games", proxy=via)
            assert r.returncode == 3 and "HTTP 400" in r.stderr, (args, r.stdout, r.stderr)
        assert len(Queue.seen) == 6  # every call reached the proxy: it did the refusing
    finally:
        front.close()
        broker.shutdown()
        broker.server_close()
        proxy_srv.shutdown()
