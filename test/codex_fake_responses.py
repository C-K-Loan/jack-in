# ruff: noqa: E501
"""A fake OpenAI RESPONSES-API endpoint that SCRIPTS codex turns (loopback only, no model).

`test/codex_live_harness.py` drives an interactive codex against it (one command, every surface); the
recipe below is the older `codex exec` one behind the dash's rollout fixture.

Capture rig for the dash's codex rollout fixture (dash/tests/fixtures/codex-rollout-fake.jsonl):
a REAL `codex exec` run against this server, with an isolated CODEX_HOME, a fake HOME (so no
real path lands in the rollout) and a 4x4 PNG attachment. No network, no model, no spend.

    python3 test/codex_fake_responses.py PORT LOGFILE            # serves until killed

    export CODEX_HOME=<tmp>/home HOME=<tmp>/fakehome FAKE_API_KEY=fake
    printf 'fake png' > <cwd>/fake.png   # any real PNG works; codex embeds it as base64
    codex exec --skip-git-repo-check --sandbox workspace-write -i fake.png -- "SHELLANDPATCH please"
    codex exec resume --skip-git-repo-check --enable apply_patch_freeform <session-id> "PATCHFREE please"
    codex exec resume --skip-git-repo-check <session-id> "FAILNOW please"      # the socket dies mid-stream
    codex exec resume --skip-git-repo-check <session-id> "HELLOPLAIN please"
    # the rollout lands in <CODEX_HOME>/sessions/YYYY/MM/DD/rollout-*.jsonl: commit a copy as the fixture

<CODEX_HOME>/config.toml for the capture (loopback provider, codex 0.174.0):
    model = "fake-m"
    model_provider = "fake"
    [model_providers.fake]
    name = "Fake"
    base_url = "http://127.0.0.1:8397/v1"
    wire_api = "responses"
    env_key = "FAKE_API_KEY"

Each request is answered from the LAST user message, staged by the tool outputs already in this
turn: SHELLANDPATCH returns a reasoning item + an `exec_command` echo, then an `exec_command`
running `apply_patch <<'PATCH'` (the default unified-exec edit shape), then the final reply;
PATCHFREE returns a freeform `custom_tool_call` apply_patch (executed only when the feature is
offered; the refused call + error output are themselves real rollout shapes); FAILNOW closes the
SSE stream before `response.completed` (the turn ends with a recorded stream error); anything
else answers `fake reply: done.`. For the live harness: SLOW holds the stream open (a running turn),
ASKEXEC asks to run a command outside the sandbox, ASKPATCH edits a file outside the workspace,
ASKUSER (one question) and ASKTWO (two) call request_user_input (offered in plan mode), LIMIT is a 429 usage-limit refusal. codex's
own "generate a title" side request gets a plain title, never the scripted tool calls. GET /v1/models satisfies the startup check. Every request is
logged as one JSON line (input item kinds, last user text) for the readiness check.
"""

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

USAGE = {
    "input_tokens": 111,
    "input_tokens_details": {"cached_tokens": 0},
    "output_tokens": 22,
    "total_tokens": 133,
}
PATCH_HEREDOC = "apply_patch <<'PATCH'\n*** Begin Patch\n*** Add File: fake_note.txt\n+a fake note from the fake model\n*** End Patch\nPATCH"
FREEFORM_PATCH = "*** Begin Patch\n*** Add File: fake_note_free.txt\n+fake note via the freeform tool\n*** End Patch"


TITLE_ASK = "Generate a concise"  # codex's own side request; it quotes the user's prompt


def call(name, call_id, args):
    return {
        "type": "function_call",
        "id": f"fc_{call_id}",
        "call_id": call_id,
        "name": name,
        "arguments": json.dumps(args),
    }


# one-call prompts of the live harness: keyword -> the tool call the fake model answers with
ASKS = {
    "ASKEXEC": call(
        "exec_command",
        "call_ask_exec",
        {
            "cmd": "touch fake-approved.txt",
            "sandbox_permissions": "require_escalated",
            "justification": "May I create the fake file?",
        },
    ),
    "ASKPATCH": call(
        "exec_command",
        "call_ask_patch",
        {"cmd": PATCH_HEREDOC.replace("fake_note.txt", "../outside/fake_note.txt")},
    ),
    "ASKUSER": call(
        "request_user_input",
        "call_ask_user",
        {
            "questions": [
                {
                    "id": "colour",
                    "header": "Colour",
                    "question": "Which fake colour should I use?",
                    "options": [
                        {"label": "Red (Recommended)", "description": "The fake default."},
                        {"label": "Blue", "description": "The other fake colour."},
                    ],
                }
            ]
        },
    ),
}


# ASKTWO: the same tool with a second question, whose footer says "submit all"
_two = json.loads(ASKS["ASKUSER"]["arguments"])
_two["questions"].append(
    {
        "id": "size",
        "header": "Size",
        "question": "Which fake size should I use?",
        "options": [
            {"label": "Small (Recommended)", "description": "The fake default."},
            {"label": "Large", "description": "The other fake size."},
        ],
    }
)
ASKS["ASKTWO"] = call("request_user_input", "call_ask_two", _two)


def last_user(items):
    for it in reversed(items or []):
        if it.get("type") == "message" and it.get("role") == "user":
            return " ".join(
                p.get("text", "") for p in it.get("content") or [] if isinstance(p, dict)
            )
    return ""


def turn_outputs(items):
    """Tool output items since the last user message (this turn): the stage counter."""
    n = 0
    for it in reversed(items or []):
        if it.get("type") == "message" and it.get("role") == "user":
            break
        if it.get("type") in ("function_call_output", "custom_tool_call_output"):
            n += 1
    return n


class H(BaseHTTPRequestHandler):
    log_path = ""  # set per server by make_server
    release = threading.Event()  # set by the owner on shutdown: a SLOW turn ends

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"data": [{"id": "fake-m", "object": "model"}]}).encode())

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}")
        items = body.get("input") or []
        text = last_user(items)
        with open(self.log_path, "a") as log:
            log.write(
                json.dumps({"kinds": [it.get("type") for it in items], "last_user": text[:60]})
                + "\n"
            )
        words = [] if text.startswith(TITLE_ASK) else text.split()
        if "LIMIT" in words:
            err = {"type": "usage_limit_reached", "message": "The usage limit has been reached"}
            self.send_response(429)
            self.send_header("content-type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"error": err}).encode())
            return
        if "FAILNOW" in words:  # die mid-stream: the turn ends with a recorded stream error
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.end_headers()
            self.wfile.write(
                b"data: "
                + json.dumps({"type": "response.created", "response": {"id": "resp_9"}}).encode()
                + b"\n\n"
            )
            self.wfile.flush()
            self.close_connection = True
            try:
                self.connection.close()
            except OSError:
                pass
            return
        out = []
        ask = next((ASKS[w] for w in words if w in ASKS), None)
        if ask and turn_outputs(items) == 0:
            out = [ask]
        elif "SHELLANDPATCH" in words:
            stage = turn_outputs(items)
            if stage == 0:
                out = [
                    {
                        "type": "reasoning",
                        "id": "rs_1",
                        "summary": [
                            {
                                "type": "summary_text",
                                "text": "fake reasoning: I will run a shell echo, then edit a file.",
                            }
                        ],
                    },
                    {
                        "type": "function_call",
                        "id": "fc_1",
                        "call_id": "call_shell_1",
                        "name": "exec_command",
                        "arguments": json.dumps({"cmd": "echo fake-shell-output && pwd"}),
                    },
                ]
            elif stage == 1:
                out = [
                    {
                        "type": "reasoning",
                        "id": "rs_2",
                        "summary": [
                            {
                                "type": "summary_text",
                                "text": "fake reasoning: now I will add a file with a patch.",
                            }
                        ],
                    },
                    {
                        "type": "function_call",
                        "id": "fc_2",
                        "call_id": "call_patch_exec_1",
                        "name": "exec_command",
                        "arguments": json.dumps({"cmd": PATCH_HEREDOC}),
                    },
                ]
            else:
                out = [
                    {
                        "type": "message",
                        "id": "msg_2",
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": "fake reply: shell ran and the patch was applied.",
                            }
                        ],
                    }
                ]
        elif "PATCHFREE" in words:
            if turn_outputs(items) == 0:
                out = [
                    {
                        "type": "reasoning",
                        "id": "rs_3",
                        "summary": [
                            {
                                "type": "summary_text",
                                "text": "fake reasoning: now via the freeform apply_patch tool.",
                            }
                        ],
                    },
                    {
                        "type": "custom_tool_call",
                        "id": "ct_1",
                        "call_id": "call_patch_free_1",
                        "name": "apply_patch",
                        "input": FREEFORM_PATCH,
                    },
                ]
            else:
                out = [
                    {
                        "type": "message",
                        "id": "msg_3",
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": "fake reply: the freeform patch was applied.",
                            }
                        ],
                    }
                ]
        else:
            out = [
                {
                    "type": "message",
                    "id": "msg_1",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "fake reply: done."}],
                }
            ]
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()

        def sse(o):
            self.wfile.write(f"data: {json.dumps(o)}\n\n".encode())
            self.wfile.flush()

        if "SLOW" in words:
            sse({"type": "response.created", "response": {"id": "resp_1"}})
            self.release.wait(120)
        for i, it in enumerate(out):
            sse(
                {
                    "type": "response.output_item.added",
                    "output_index": i,
                    "item": {
                        k: v
                        for k, v in it.items()
                        if k not in ("summary", "arguments", "input", "content")
                    },
                }
            )
            if it["type"] == "message":
                sse(
                    {
                        "type": "response.output_text.delta",
                        "output_index": i,
                        "content_index": 0,
                        "delta": it["content"][0]["text"],
                    }
                )
            sse({"type": "response.output_item.done", "output_index": i, "item": it})
        sse(
            {
                "type": "response.completed",
                "response": {"id": "resp_1", "object": "response", "output": out, "usage": USAGE},
            }
        )


class Server(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        """codex hangs up on a turn it interrupts: that is a script step, not a crash to print."""


def make_server(port, log_path):
    """A server on loopback (port 0 = any free one) with its own request log; the caller serves it."""
    handler = type("Handler", (H,), {"log_path": str(log_path), "release": threading.Event()})
    return Server(("127.0.0.1", port), handler)


if __name__ == "__main__":
    make_server(int(sys.argv[1]), sys.argv[2]).serve_forever()
