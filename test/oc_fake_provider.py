# ruff: noqa: E501
"""A fake OpenAI-compatible chat endpoint that SCRIPTS opencode turns (loopback only, no model).

LIVE harness piece (test/oc_live_harness.py, test/test_oc_live.py); omitted from coverage like the
other opt-in files. `python oc_fake_provider.py PORT LOGFILE` serves until killed.

Each request is answered from the LAST user message (a tool result ends the turn with a plain reply):
- a keyword among its words returns ONE scripted tool call, but only when the request offers that
  tool (the title agent offers none, so it never fires a dialog): BASH EXT EDIT FETCH Q1 QM Q3
  PLAN SUB (a `task` call whose child prompt is "BASH ..."), so each opencode surface can be
  triggered on demand with fake paths only;
- SLOW streams text for ~60 s (a long busy turn: the `esc interrupt` row stays up); NAP does the same
  for ~8 s (the end-to-end tests, which only need the turn to outlast a `cct send`);
- anything else answers `fake reply: done.` after ~3 s (model latency: a 25 ms turn is never seen busy)
Every request is logged as one JSON line (last user text, offered tools) for the readiness check.
"""

import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_OPT = lambda *labels: [{"label": x, "description": x.lower()[:1]} for x in labels]  # noqa: E731

SCRIPT = {
    "BASH": ("bash", {"command": "touch fake-probe.txt", "description": "Create probe file"}),
    "EXT": ("read", {"filePath": "/srv/fake-outside/notes.txt"}),
    "EDIT": ("write", {"filePath": "fake-file.txt", "content": "hello\n"}),
    "FETCH": ("webfetch", {"url": "https://example.invalid/page", "format": "text"}),
    "SUB": (
        "task",
        {"description": "fake subtask", "prompt": "BASH please", "subagent_type": "general"},
    ),
    "PLAN": ("plan_exit", {}),
    "Q1": (
        "question",
        {
            "questions": [
                {
                    "question": "Which colour for the fake chart?",
                    "header": "Colour",
                    "options": _OPT("Red", "Blue"),
                }
            ]
        },
    ),
    "QM": (
        "question",
        {
            "questions": [
                {
                    "question": "Pick fake toppings",
                    "header": "Toppings",
                    "multiple": True,
                    "options": _OPT("Cheese", "Olives"),
                }
            ]
        },
    ),
    "Q3": (
        "question",
        {
            "questions": [
                {"question": "Fake size?", "header": "Size", "options": _OPT("Small", "Large")},
                {
                    "question": "Fake speed?",
                    "header": "Speed",
                    "custom": False,
                    "options": _OPT("Fast", "Slow"),
                },
            ]
        },
    ),
}
SLOW_SECONDS = 60
NAP_SECONDS = 8
REPLY_SECONDS = 3


def last_user(msgs):
    """The newest user text since the last tool result, or None when a tool result is newest."""
    for m in reversed(msgs):
        if m.get("role") == "tool":
            return None
        if m.get("role") == "user":
            c = m.get("content")
            return (
                c
                if isinstance(c, str)
                else " ".join(p.get("text", "") for p in c if isinstance(p, dict))
            )
    return None


class Handler(BaseHTTPRequestHandler):
    log_path = ""

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"data": [{"id": "m", "object": "model"}]}).encode())

    def _ev(self, delta, finish=None):
        d = {
            "id": "c1",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": "m",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
        self.wfile.write(f"data: {json.dumps(d)}\n\n".encode())
        self.wfile.flush()

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}")
        text = last_user(body.get("messages", [])) or ""
        offered = {t.get("function", {}).get("name") for t in body.get("tools") or []}
        with open(self.log_path, "a") as fh:
            fh.write(
                json.dumps(
                    {
                        "t": time.time(),
                        "last_user": text[:80],
                        "tools": sorted(x for x in offered if x),
                    }
                )
                + "\n"
            )
        words = text.split()
        call = next((v for k, v in SCRIPT.items() if k in words and v[0] in offered), None)
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        try:
            if call:
                fn = {"name": call[0], "arguments": json.dumps(call[1])}
                self._ev(
                    {
                        "role": "assistant",
                        "tool_calls": [
                            {"index": 0, "id": "call_1", "type": "function", "function": fn}
                        ],
                    }
                )
                self._ev({}, "tool_calls")
            elif offered and ("SLOW" in words or "NAP" in words):
                for i in range(SLOW_SECONDS if "SLOW" in words else NAP_SECONDS):
                    self._ev({"role": "assistant", "content": f"fake slow chunk {i}. "})
                    time.sleep(1)
                self._ev({}, "stop")
            else:
                if offered:  # model latency: a turn that ends in 25 ms is never seen as busy, so a send cannot be confirmed
                    time.sleep(REPLY_SECONDS)
                self._ev({"role": "assistant", "content": "fake reply: done."})
                self._ev({}, "stop")
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):  # opencode aborted the turn (esc)
            pass


def serve(port, log_path):
    Handler.log_path = log_path
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


if __name__ == "__main__":
    serve(int(sys.argv[1]), sys.argv[2])
