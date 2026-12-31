# ruff: noqa: E501, PLR0911, RET503
"""Loopback fake model, v3 (cct-re-engines, 2026-12-08; copied here (formatting only) as the conformance rig's model).

Speaks OpenAI chat-completions, OpenAI Responses (codex), Anthropic Messages (claude) and Gemini
streamGenerateContent, all with SSE. No key, no network beyond 127.0.0.1.

Prompt magic (searched in the LAST user message only):
  SLOW      reply streams 8 chunks, 1 s apart (a turn that stays busy ~8 s), for mid-turn tests
  RUNTOOL   the model asks for ONE shell tool call (name picked from the request's tools), then
            answers in text once a tool result is in the conversation
  otherwise one short reply "fake reply N" (N counts requests, so a replayed message is visible)
Every request is logged as one JSON line to argv[2]: {t, path, n_tools, last_user}.
Usage: python3 fakellm3.py <port> [logfile]
"""

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOG = open(sys.argv[2], "a") if len(sys.argv) > 2 else sys.stderr
COUNT = [0]
LOCK = threading.Lock()


def pick_tool(tools):
    names = []
    for t in tools or []:
        f = t.get("function", t)
        if "name" in f:
            names.append(
                (
                    f["name"],
                    f.get("parameters") or f.get("input_schema") or f.get("input_schema") or {},
                )
            )
    for key in ("shell", "bash", "command", "exec", "run"):
        for n, sch in names:
            if key in n.lower():
                return n, sch
    return names[0] if names else ("bash", {})


def args_for(sch):
    props = (sch or {}).get("properties", {})
    req = (sch or {}).get("required") or list(props)[:1]
    out = {}
    for k in req:
        ty = (props.get(k) or {}).get("type", "string")
        out[k] = "touch cct-probe.txt" if ty == "string" else (False if ty == "boolean" else 1)
    return out or {"command": "touch cct-probe.txt"}


def text_of(x):
    if isinstance(x, str):
        return x
    if isinstance(x, list):
        return " ".join(text_of(i) for i in x)
    if isinstance(x, dict):
        return " ".join(
            text_of(v) for k, v in x.items() if k in ("text", "content", "parts", "input_text")
        )
    return ""


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _sse(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

    def _chunk(self, s):
        d = s.encode()
        self.wfile.write(b"%x\r\n%s\r\n" % (len(d), d))
        self.wfile.flush()

    def do_GET(self):
        self._json(
            {
                "object": "list",
                "data": [{"id": "fake-model", "object": "model"}],
                "models": [{"name": "models/fake-model"}],
            }
        )

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) or b"{}"
        try:
            body = json.loads(raw)
        except Exception:
            body = {}
        p = self.path.split("?")[0]
        with LOCK:
            COUNT[0] += 1
            num = COUNT[0]
        # last user text + whether a tool result is already in
        last_user, have_result = "", False
        if "contents" in body:  # gemini
            cs = body["contents"]
            have_result = any("functionResponse" in pt for c in cs for pt in c.get("parts", []))
            for c in reversed(cs):
                if c.get("role") == "user" and any("text" in pt for pt in c.get("parts", [])):
                    last_user = text_of(c["parts"])
                    break
        elif "input" in body:  # responses
            items = (
                body["input"]
                if isinstance(body["input"], list)
                else [{"role": "user", "content": body["input"]}]
            )
            have_result = any(i.get("type") == "function_call_output" for i in items)
            for i in reversed(items):
                if i.get("role") == "user":
                    last_user = text_of(i.get("content"))
                    break
        else:  # chat completions / anthropic
            ms = body.get("messages", [])
            have_result = any(
                m.get("role") == "tool"
                or (
                    isinstance(m.get("content"), list)
                    and any(
                        isinstance(b, dict) and b.get("type") == "tool_result" for b in m["content"]
                    )
                )
                for m in ms
            )
            for m in reversed(ms):
                if m.get("role") == "user":
                    t = text_of(m.get("content"))
                    if t.strip() and not (
                        isinstance(m.get("content"), list)
                        and all(
                            isinstance(b, dict) and b.get("type") == "tool_result"
                            for b in m["content"]
                        )
                    ):
                        last_user = t
                        break
        LOG.write(
            json.dumps(
                {
                    "t": round(time.time(), 3),
                    "path": p,
                    "n": num,
                    "n_tools": len(body.get("tools", []) or []),
                    "last_user": last_user[-120:],
                }
            )
            + "\n"
        )
        LOG.flush()
        slow = "SLOW" in last_user
        runtool = "RUNTOOL" in last_user and not have_result
        text = "fake reply %d from the loopback model" % num
        pieces = ["slow part %d " % i for i in range(8)] if slow else [text]
        gap = 1.0 if slow else 0.0
        stream = body.get("stream", False) or "streamGenerateContent" in p or "/responses" in p

        if "countTokens" in p:
            return self._json({"totalTokens": 12})
        if "generateContent" in p.lower() or "enerateContent" in p:  # gemini
            if "streamGenerateContent" not in p:
                return self._json(
                    {
                        "candidates": [
                            {
                                "content": {"role": "model", "parts": [{"text": "ok"}]},
                                "finishReason": "STOP",
                            }
                        ],
                        "usageMetadata": {
                            "promptTokenCount": 10,
                            "candidatesTokenCount": 1,
                            "totalTokenCount": 11,
                        },
                    }
                )
            decls = [d for t in body.get("tools", []) for d in t.get("functionDeclarations", [])]
            self._sse()
            if runtool:
                name, sch = pick_tool([{"function": d} for d in decls])
                parts = [[{"functionCall": {"name": name, "args": args_for(sch)}}]]
            else:
                parts = [[{"text": s}] for s in pieces]
            for i, pt in enumerate(parts):
                last = i == len(parts) - 1
                o = {
                    "candidates": [
                        {
                            "content": {"role": "model", "parts": pt},
                            "index": 0,
                            **({"finishReason": "STOP"} if last else {}),
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 100,
                        "candidatesTokenCount": 9,
                        "totalTokenCount": 109,
                    },
                }
                self._chunk("data: " + json.dumps(o) + "\r\n\r\n")
                if gap and not last:
                    time.sleep(gap)
            return self._chunk("")

        if p.rstrip("/").endswith("/responses"):  # openai responses (codex)
            self._sse()

            def ev(t, d):
                d["type"] = t
                self._chunk("event: %s\ndata: %s\n\n" % (t, json.dumps(d)))

            ev("response.created", {"response": {"id": "resp_%d" % num}})
            if runtool:
                name, sch = pick_tool(body.get("tools"))
                item = {
                    "type": "function_call",
                    "id": "fc_1",
                    "call_id": "call_%d" % num,
                    "name": name,
                    "arguments": json.dumps(args_for(sch)),
                }
                ev("response.output_item.added", {"output_index": 0, "item": item})
                ev("response.output_item.done", {"output_index": 0, "item": item})
            else:
                ev(
                    "response.output_item.added",
                    {
                        "output_index": 0,
                        "item": {
                            "type": "message",
                            "role": "assistant",
                            "id": "msg_%d" % num,
                            "content": [],
                        },
                    },
                )
                for s in pieces:
                    ev(
                        "response.output_text.delta",
                        {
                            "item_id": "msg_%d" % num,
                            "output_index": 0,
                            "content_index": 0,
                            "delta": s,
                        },
                    )
                    if gap:
                        time.sleep(gap)
                ev(
                    "response.output_item.done",
                    {
                        "output_index": 0,
                        "item": {
                            "type": "message",
                            "role": "assistant",
                            "id": "msg_%d" % num,
                            "content": [{"type": "output_text", "text": "".join(pieces)}],
                        },
                    },
                )
            ev(
                "response.completed",
                {
                    "response": {
                        "id": "resp_%d" % num,
                        "usage": {
                            "input_tokens": 100,
                            "input_tokens_details": None,
                            "output_tokens": 9,
                            "output_tokens_details": None,
                            "total_tokens": 109,
                        },
                    }
                },
            )
            return self._chunk("")

        if p.rstrip("/").endswith("/messages"):  # anthropic (claude)
            if not stream:
                return self._json(
                    {
                        "id": "m1",
                        "type": "message",
                        "role": "assistant",
                        "model": "fake-model",
                        "stop_reason": "end_turn",
                        "content": [{"type": "text", "text": "ok"}],
                        "usage": {"input_tokens": 5, "output_tokens": 1},
                    }
                )
            self._sse()

            def ev(t, d):
                d["type"] = t
                self._chunk("event: %s\ndata: %s\n\n" % (t, json.dumps(d)))

            ev(
                "message_start",
                {
                    "message": {
                        "id": "msg_%d" % num,
                        "type": "message",
                        "role": "assistant",
                        "model": body.get("model", "fake-model"),
                        "content": [],
                        "stop_reason": None,
                        "usage": {"input_tokens": 100, "output_tokens": 1},
                    }
                },
            )
            if runtool:
                name, sch = pick_tool(body.get("tools"))
                ev(
                    "content_block_start",
                    {
                        "index": 0,
                        "content_block": {
                            "type": "tool_use",
                            "id": "toolu_%d" % num,
                            "name": name,
                            "input": {},
                        },
                    },
                )
                ev(
                    "content_block_delta",
                    {
                        "index": 0,
                        "delta": {
                            "type": "input_json_delta",
                            "partial_json": json.dumps(args_for(sch)),
                        },
                    },
                )
                ev("content_block_stop", {"index": 0})
                stop = "tool_use"
            else:
                ev(
                    "content_block_start",
                    {"index": 0, "content_block": {"type": "text", "text": ""}},
                )
                for s in pieces:
                    ev(
                        "content_block_delta",
                        {"index": 0, "delta": {"type": "text_delta", "text": s}},
                    )
                    if gap:
                        time.sleep(gap)
                ev("content_block_stop", {"index": 0})
                stop = "end_turn"
            ev(
                "message_delta",
                {
                    "delta": {"stop_reason": stop, "stop_sequence": None},
                    "usage": {"output_tokens": 9},
                },
            )
            ev("message_stop", {})
            return self._chunk("")

        # openai chat completions
        if not body.get("stream"):
            return self._json(
                {
                    "id": "c1",
                    "object": "chat.completion",
                    "model": "fake-model",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "ok"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 1, "total_tokens": 11},
                }
            )
        self._sse()

        def ch(delta, fin=None, usage=None):
            o = {
                "id": "c1",
                "object": "chat.completion.chunk",
                "model": "fake-model",
                "choices": [{"index": 0, "delta": delta, "finish_reason": fin}],
            }
            if usage:
                o["usage"] = usage
            self._chunk("data: " + json.dumps(o) + "\n\n")

        if runtool:
            name, sch = pick_tool(body.get("tools"))
            ch(
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_%d" % num,
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args_for(sch))},
                        }
                    ],
                }
            )
            ch({}, "tool_calls")
        else:
            ch({"role": "assistant", "content": ""})
            for s in pieces:
                ch({"content": s})
                if gap:
                    time.sleep(gap)
            ch({}, "stop")
        self._chunk(
            "data: "
            + json.dumps(
                {
                    "id": "c1",
                    "object": "chat.completion.chunk",
                    "model": "fake-model",
                    "choices": [],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 9, "total_tokens": 109},
                }
            )
            + "\n\n"
        )
        self._chunk("data: [DONE]\n\n")
        self._chunk("")


ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
