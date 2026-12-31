#!/usr/bin/env python3
"""The dash's JSON request bodies, as properties: whatever a client sends, the answer is an HTTP answer (never a traceback), and nothing is stored or passed to `cct` that cannot be written back.
Run: python3 tests/_bootstrap.py tests/test_prop_bodies.py"""
import _bootstrap  # noqa: F401
import io, json, os, subprocess, sys, tempfile, traceback
TMP = tempfile.mkdtemp()  # every store path is set BEFORE the dash is imported
os.environ.update(CCT_DASH_DEVICES=os.path.join(TMP, "dev.json"), CCT_DASH_CHAT_PREFS=os.path.join(TMP, "prefs.json"), CCT_DASH_V1_SENDS=os.path.join(TMP, "v1sends.json"),
                  CCT_DASH_V1_INBOX_SENDS=os.path.join(TMP, "v1inbox.json"), CCT_DASH_FAVS=os.path.join(TMP, "favs.json"), CCT_DASH_DOCK=os.path.join(TMP, "dock.json"))
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(HERE), os.path.join(os.path.dirname(os.path.dirname(HERE)), "test")]
import proptest_gens  # noqa: F401,E402  (registers and loads the gate / nightly profile)
from hypothesis import example, given  # noqa: E402
from hypothesis import strategies as st  # noqa: E402
import app, apiv1, apiv1_chats, apiv1_inbox, apiv1_send  # noqa: E402

RAN = []  # argv of every `cct answer` a body reached


def fake_run(argv, **kw):
    [a.encode() for a in argv]  # what exec does: a lone surrogate cannot become an argument
    assert not any("\x00" in a for a in argv)
    RAN.append(argv)
    return subprocess.CompletedProcess(argv, 0, "{}", "")


app.subprocess.run = fake_run
app.prompts_feature = lambda: True
app._dash_proof = lambda: ""
app.known_rows = lambda: {"c": {"name": "c"}}
ANSWERS = []  # what apiv1's two emitters were given
apiv1._ok = lambda h, obj, code=200: ANSWERS.append((code, obj))
apiv1._err = lambda h, code, name, msg, hdr=None: ANSWERS.append((code, {"code": name, "message": msg}))

TEXT = st.text(st.one_of(st.sampled_from("\x00\x1b\n -/.:\u017f\u0131\u212a\ud800\udcff"), st.characters(codec=None)), max_size=12)
LEAF = st.none() | st.booleans() | st.integers() | st.floats() | TEXT
JSON = st.recursive(LEAF, lambda c: st.lists(c, max_size=3) | st.dictionaries(TEXT, c, max_size=3), max_leaves=6)


def bodies(**good):
    """A dict of these fields, each the good value, any JSON or absent."""
    return st.fixed_dictionaries({}, optional={k: st.one_of(v, JSON) for k, v in good.items()})


class H:
    def __init__(self, raw, length=None):
        self.headers = {"Content-Length": str(len(raw)) if length is None else length}
        self.rfile = io.BytesIO(raw)


def writable(obj):
    json.dumps(obj, ensure_ascii=False, allow_nan=False).encode()


# -- the body reader ------------------------------------------------------------------------------
@given(st.one_of(st.binary(max_size=200), JSON.map(lambda j: json.dumps(j).encode())), st.one_of(st.none(), st.text(max_size=6)))
@example(b"[" * 10_000, None)
@example(b'{"a":' * 3000, None)
@example(b'{"text":"\\ud800"}', None)
@example(b'{"\\udcff":1}', None)
@example(b'{"a":["\xed\xa0\x80"]}', None)
def t_a_body_is_a_writable_object_or_none(raw, length):
    got = apiv1._body(H(raw, length))
    if got is not None:
        assert isinstance(got, dict)
        json.dumps(got, ensure_ascii=False).encode()


# -- pairing (the one route without a token) ------------------------------------------------------
@given(bodies(code=TEXT, platform=st.sampled_from(sorted(apiv1.LABELS)), device_name=TEXT))
@example({"code": "x", "platform": []})
@example({"code": "x", "platform": {}})
def t_any_pairing_body_gets_an_answer(b):
    ANSWERS.clear()
    apiv1._ST.update(blocked_until=0, fails=[])
    apiv1._pair(H(json.dumps(b).encode()))
    assert len(ANSWERS) == 1 and ANSWERS[0][0] >= 400


# -- the stores the web writes --------------------------------------------------------------------
NAMES = st.sampled_from(["c", "host-a:c", "a b", ""])
STAMPS = st.dictionaries(NAMES, st.one_of(st.floats(), st.integers()), max_size=3)


@given(bodies(seen=STAMPS, hide=NAMES, unhide=NAMES, touch=NAMES))
@example({"seen": {"c": float("inf")}})
@example({"seen": {"c": float("nan")}})
def t_a_dock_update_is_stored_as_plain_json_or_refused(req):
    code, res = app.dock_set(req)
    assert code in (200, 400)
    writable(res)


@given(bodies(favs=st.lists(NAMES, max_size=3), active=st.sampled_from(sorted(app.ACTIVE_MODES))))
def t_a_favorites_update_is_stored_as_plain_json_or_refused(req):
    code, res = app.set_favs(req.get("favs"), req.get("active"), "p")
    assert code in (200, 400)
    writable(res)


@given(bodies(pinned=st.booleans(), archived=st.booleans(), muted=st.booleans(), notify_on_reply=st.booleans()))
def t_a_chat_patch_is_applied_or_refused(body):
    code, res = apiv1_chats.patch_chat(app, "c", body, "p")
    assert code in (200, 400)
    writable(res)


# -- answering a prompt ---------------------------------------------------------------------------
@given(bodies(name=st.just("c"), hash=st.just("0" * 12), picks=st.lists(st.integers(0, 120), max_size=3), text=TEXT, keys=st.lists(st.sampled_from(sorted(app.PRM_KEYS)), max_size=3)))
@example({"name": "c", "hash": "0" * 12, "keys": [[]]})
@example({"name": "c", "hash": "0" * 12, "keys": [{}]})
def t_a_prompt_answer_reaches_cct_as_plain_arguments_or_is_refused(req):
    try:
        json.dumps(req, ensure_ascii=False).encode()
    except UnicodeEncodeError:
        return  # the body reader has refused it
    code, _res = app.answer_prompt(req, True)
    assert code in (200, 400)


# -- what the app's own send / answer routes make of a body ---------------------------------------
@given(bodies(client_id=st.just("cid-0000-0001"), text=st.just(""), media=st.lists(TEXT, max_size=2)))
def t_a_send_body_that_is_no_send_is_refused(b):
    if isinstance(b.get("client_id"), str) and isinstance(b.get("text"), str) and not b.get("media"):
        b.pop("text")
    ANSWERS.clear()
    apiv1_send.send(H(b""), app, {"label": "p@ios"}, "c", b)
    assert len(ANSWERS) == 1 and ANSWERS[0][0] in (400, 502)


@given(bodies(client_id=st.just("cid-0000-0002"), text=st.just("")))
def t_an_inbox_answer_with_no_text_is_refused(b):
    if isinstance(b.get("text"), str) and b["text"].strip():
        b.pop("text")
    code, res = apiv1_inbox.answer(app, {"label": "p@ios"}, "item-1", b)
    assert code == 400
    writable(res)


@given(bodies(device_hint=TEXT, device_override=TEXT))
def t_any_device_fields_name_a_device(req):
    got = app.browser_device(req, {})
    assert got["device"] and got["sender"].endswith("@" + got["device"])


# -- found inputs, pinned -------------------------------------------------------------------------
def t_found_inputs():
    ANSWERS.clear()
    apiv1._ST.update(blocked_until=0, fails=[], codes={"SAAAAAAA": apiv1._now() + 60})
    apiv1._pair(H(json.dumps({"code": "\u017faaaaaaa", "platform": "ios"}).encode()))
    assert ANSWERS[0][0] == 410 and "SAAAAAAA" in apiv1._ST["codes"]  # a long s is not an S
    assert app.dock_set({"seen": {"c": float("inf")}})[0] == 400
    assert app.answer_prompt({"name": "c", "hash": "0" * 12, "keys": [[]]}, True)[0] == 400
    # the web dash's own POST path: a body it cannot write back is a 400, not a dropped connection
    for raw in (b"[" * 10_000, b'{"name":"c","text":"\\ud800"}'):
        got = post("/api/send", raw)
        assert got[0] == 400, got


def post(path, raw):
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
    c.request("POST", path, body=raw, headers={"Host": f"127.0.0.1:{PORT}", "Origin": f"http://127.0.0.1:{PORT}", "X-Dash": app.DASH_TOKEN, "Content-Type": "application/json"})
    r = c.getresponse()
    out = r.status, r.read()
    c.close()
    return out


import http.client, http.server, threading  # noqa: E402

srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
PORT = srv.server_address[1]
app.own_addrs(); app.ts_self()

bad = 0
for name, prop in [(n, f) for n, f in list(globals().items()) if n.startswith("t_")]:
    try:
        prop()
        print(f"ok   {name}")
    except BaseException:  # noqa: BLE001  (hypothesis raises ExceptionGroups too)
        bad += 1
        print(f"FAIL {name}")
        traceback.print_exc()
srv.shutdown()
print(f"{bad} failed")
sys.exit(1 if bad else 0)
