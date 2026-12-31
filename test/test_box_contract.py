"""Contract table: cct-box.js -> boxproxy -> boxd/sbieschema, for EVERY verb and optional field.

The real `etc/org-agent/cct-box.js` runs under node against a loopback capture server (no live
calls); what it posts goes through the proxy's real `check_request`/`check_look`, the proxy's real
`wire_line` builder, and boxd's real `check_wire` + `Boxd.handle`. A drift between the three ends
(the `v` field, 2026-12-18) fails here instead of on the first live call."""

import concurrent.futures
import http.server
import json
import os
import re
import shutil
import subprocess
import threading
import time

import pytest

pytest.importorskip("plugins.sbie")  # a public export leaves the plugin out

from plugins.sbie import boxproxy, sbieschema
from plugins.sbie.sbiebox import Boxd

JS = os.path.join(os.path.dirname(__file__), "..", "etc", "org-agent", "cct-box.js")
B = "Cell_01"
# (argv, verb): every verb at least once, every optional field of every verb at least once
CASES = [
    (["status"], "status"),
    (["items"], "items"),
    (["install", "Some Item-1", B], "install"),
    (["install", "Some Item-1", B, "--manual"], "install"),
    (["launch", B, "dir/app.exe"], "launch"),
    (["procs", B], "procs"),
    (["kill", B], "kill"),
    (["kill", B, "1234"], "kill"),
    (["ui", B], "ui"),
    (["ui", B, "77"], "ui"),
    (["act", B, "OK", "invoke"], "act"),
    (["act", B, "OK", "set_text", "hello"], "act"),
    (["key", B, "77", "enter"], "key"),
    (["click_xy", B, "77", "10", "20"], "click_xy"),
    (["shot", B, "77"], "shot"),
    (["playnite-add", B, "dir/app.exe", "My App"], "playnite_add"),
    (["reset", B], "reset"),
    (["look", B, "77", "where is the start button?"], "look"),
]


class Capture(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.seen.append((self.path, body))
        out = b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


def run_box(addr, state_dir, argv):
    """One real `node cct-box.js <argv>` against the loopback capture server."""
    state = state_dir / "state.json"
    snap = [{"id": "e1", "name": "OK", "type": "Button", "enabled": True, "hwnd": 77}]
    state.write_text(json.dumps({"steps": 0, "last": int(time.time() * 1000), "boxes": {B: snap}}))
    env = {"PATH": os.environ["PATH"], "CCT_BOXPROXY_ADDR": addr, "CCT_BOX_STATE": str(state)}
    done = subprocess.run(["node", JS, *argv], env=env, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    """(path, body) of every case, run in parallel (node start-up dominates)."""
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Capture)
    srv.seen = []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    addr = f"127.0.0.1:{srv.server_address[1]}"

    # one state dir per case, made here in the main thread: mktemp from pool threads raced
    dirs = [tmp_path_factory.mktemp(f"box{i}") for i in range(len(CASES))]
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda a: run_box(addr, a[0], a[1][0]), zip(dirs, CASES)))
    srv.shutdown()
    srv.server_close()
    return srv.seen


needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="no node")


@needs_node
def test_every_case_reached_the_proxy_once(built):
    assert len(built) == len(CASES)


@needs_node
def test_what_cct_box_builds_is_accepted_end_to_end(built):
    for path, body in built:
        if path == "/v1/look":
            req, why = boxproxy.check_look(body)
            assert why == "" and set(req) == {"box", "hwnd", "question"}
            continue
        assert path == "/v1/box"
        req, why = boxproxy.check_request(body)  # the proxy's own check of the cell's request
        assert why == "", (body, why)
        line = boxproxy.wire_line(req)  # what the proxy forwards to boxd over ssh
        assert line.endswith("\n") and json.loads(line)["v"] == 1
        got, why = sbieschema.check_wire(line)  # boxd's parser
        assert why == "" and got == req and "v" not in got, (line, why)


@needs_node
def test_table_covers_every_verb_and_every_field(built):
    js = open(JS, encoding="utf-8").read()
    listed = re.search(r"const VERBS = \[(.*?)\];", js, re.DOTALL).group(1)
    assert set(re.findall(r'"(\w+)"', listed)) == set(sbieschema.VERBS)
    fields: dict[str, set] = {v: set() for v in sbieschema.VERBS}
    for path, body in built:
        if path == "/v1/box":
            req = json.loads(body)
            fields[req["verb"]] |= set(req) - {"verb"}
    for verb, spec in sbieschema.VERBS.items():
        assert fields[verb] == set(spec), verb


class _Api:
    def boxes(self):
        return [B]


@pytest.mark.parametrize("v", [0, 2, "1", True, None, 1.5])
def test_boxd_refuses_any_other_version(v):
    got, why = sbieschema.check_wire(json.dumps({"v": v, "verb": "status"}))
    assert got == {} and why.startswith("unsupported_version")
    boxd = Boxd(_Api(), object(), [], lambda rec: None)
    rep = json.loads(boxd.handle(json.dumps({"v": v, "verb": "status"})))
    assert rep["ok"] is False and rep["error"] == "unsupported_version"


def test_boxd_serves_the_exact_line_the_proxy_builds():
    boxd = Boxd(_Api(), object(), [], lambda rec: None)
    rep = json.loads(boxd.handle(boxproxy.wire_line({"verb": "status"}).strip()))
    assert rep["ok"] is True


def test_v_is_dropped_before_the_schema_check_which_still_refuses_unknown_keys():
    assert sbieschema.check_wire('{"v": 1, "verb": "status"}') == ({"verb": "status"}, "")
    assert sbieschema.check_wire('{"verb": "status"}') == ({"verb": "status"}, "")
    assert "'x'" in sbieschema.check_wire('{"v": 1, "verb": "status", "x": 1}')[1]
    assert sbieschema.check_wire("[1]")[1] and sbieschema.check_wire("nope")[1]
    assert "unsupported_version" in sbieschema.ERRORS
