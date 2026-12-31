# ruff: noqa: S107, RET502, RET503
"""A scriptable stand-in for the HTTP API of `opencode --port` (the endpoints cct uses).

Shapes are the ones measured on opencode 1.19.6: basic auth user `opencode`; GET /session/status
is `{}` or `{id: {"type": "busy"}}`; GET /permission lists pending requests; the TUI endpoints
return `true`; GET /event is an SSE stream.
"""

import base64
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeOpencode:
    def __init__(self, password="s3cret"):
        self.password = password
        self.status: dict = {}
        self.perms: list = []
        self.sessions: list = [{"id": "ses_1", "title": "t"}]
        self.prompt = ""
        self.submitted: list[str] = []
        self.replies: list[tuple[str, str]] = []
        self.aborted: list[str] = []
        self.fail: dict[str, int] = {}  # path -> http status to answer
        self.delay: dict[str, float] = {}  # path -> seconds to sit before answering
        self.events: list[dict] = []  # sent to every /event reader, then the stream stays open
        self.seen_auth: list[str] = []
        self.raw: dict[str, bytes] = {}  # path -> a non-JSON body
        self.close_stream = False  # end /event after the scripted events
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, code, obj):
                b = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def _gate(self):
                path = self.path.split("?")[0]
                outer.seen_auth.append(self.headers.get("Authorization", ""))
                want = "Basic " + base64.b64encode(f"opencode:{outer.password}".encode()).decode()
                if self.headers.get("Authorization") != want:
                    self._send(401, {"error": "unauthorized"})
                    return None
                if path in outer.delay:
                    time.sleep(outer.delay[path])
                if path in outer.fail:
                    self._send(outer.fail[path], {"error": "scripted"})
                    return None
                if path in outer.raw:
                    body = outer.raw[path]
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return None
                return path

            def do_GET(self):
                path = self._gate()
                if path is None:
                    return
                if path == "/session/status":
                    return self._send(200, outer.status)
                if path == "/permission":
                    return self._send(200, outer.perms)
                if path == "/session":
                    return self._send(200, outer.sessions)
                if path == "/event":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    for ev in outer.events:
                        self.wfile.write(b"data: " + json.dumps(ev).encode() + b"\n\n")
                        self.wfile.flush()
                    self.wfile.write(b"data: not json\n\n")
                    self.wfile.flush()
                    if outer.close_stream:
                        self.close_connection = True
                        return
                    try:
                        while True:
                            time.sleep(0.05)
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                    except OSError:
                        return
                self._send(404, {})

            def do_POST(self):
                path = self._gate()
                if path is None:
                    return
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"null")
                if path == "/tui/append-prompt":
                    outer.prompt += body["text"]
                    return self._send(200, True)
                if path == "/tui/submit-prompt":
                    outer.submitted.append(outer.prompt)
                    outer.prompt = ""
                    return self._send(200, True)
                if path.startswith("/permission/") and path.endswith("/reply"):
                    outer.replies.append((path.split("/")[2], body["reply"]))
                    outer.perms = []
                    return self._send(200, True)
                if path.startswith("/session/") and path.endswith("/abort"):
                    outer.aborted.append(path.split("/")[2])
                    outer.status = {}
                    return self._send(200, True)
                self._send(404, {})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
