#!/usr/bin/env python3
"""/api/v1 device pairing + bearer auth (A1b), over a real loopback server. Run: python3 tests/_bootstrap.py tests/test_apiv1_auth.py"""
import _bootstrap  # noqa: F401
import _t
import http.client, http.server, json, os, stat, sys, tempfile, threading
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["CCT_PUBLIC_HOST"] = "https://dash-a.example/"  # scheme and slash are dropped
import app, apiv1

TMP = tempfile.mkdtemp()
os.environ["CCT_DASH_DEVICES"] = os.path.join(TMP, "dash-devices.json")
CLOCK = [1_800_000_000.0]
apiv1._now = lambda: CLOCK[0]
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
PORT = srv.server_address[1]
HOST = f"127.0.0.1:{PORT}"

def req(method, path, body=None, headers=None, web=False):
    h = {"Host": HOST, **(headers or {})}
    if web: h.update({"X-Dash": app.DASH_TOKEN, "Content-Type": "application/json", "Origin": f"http://{HOST}", "User-Agent": "Mozilla/5.0"})
    elif body is not None: h["Content-Type"] = "application/json"
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
    c.request(method, path, body=json.dumps(body) if body is not None else None, headers=h)
    r = c.getresponse(); raw = r.read(); c.close()
    try: j = json.loads(raw)
    except ValueError: j = None
    return r.status, j, raw

check = _t.checker("gw", width=72, sep=' expected ', want_default=False)
def pair(platform="ios", name="iPhone 15 Pro", code=None):
    code = code or req("POST", "/api/v1/pair-codes", {}, web=True)[1]["code"]
    return req("POST", "/api/v1/pair", {"code": code, "platform": platform, "device_name": name})
def bearer(t): return {"Authorization": f"Bearer {t}"}
ERR = lambda j: (j.get("ok"), sorted(j["error"]))

# pair-codes: page guard
s, j, _ = req("POST", "/api/v1/pair-codes", {})
check("pair-codes without the page token is refused", s, 403)
s, j, _ = req("POST", "/api/v1/pair-codes", {}, {"X-Dash": app.DASH_TOKEN, "Origin": f"http://{HOST}", "User-Agent": "curl/8"})
check("pair-codes with the token but not from a browser is refused", (s, "browser" in json.dumps(j)), (403, True))
s, j, _ = req("POST", "/api/v1/pair-codes", {}, web=True)
check("pair-codes shape", (s, sorted(j), len(j["code"]), set(j["code"]) <= set(apiv1.CODE_ALPHABET), j["expires_at"] - CLOCK[0], j["qr"]),
      (200, ["code", "expires_at", "qr"], 8, True, 120, f"cctapp://pair?host=dash-a.example&code={j['code']}"))
check("alphabet has no lookalikes", set("0O1I") & set(apiv1.CODE_ALPHABET), set())

# happy path
s, j, _ = pair()
TOK, DEV = j["token"], j["device"]
check("pair ok: 200, token, Device keys", (s, len(TOK) >= 43, {"id", "label", "platform", "paired_at"} <= set(DEV), DEV["label"], DEV["platform"]), (200, True, True, "user@iphone-app", "ios"))
check("device has no hash or token in the reply", "sha256" in json.dumps(DEV) or TOK in json.dumps(DEV), False)
s, j, _ = pair("ios")
check("second iphone label gets -2", j["device"]["label"], "user@iphone-app-2"); TOK2, DEV2 = j["token"], j["device"]
s, j, _ = pair("android", "Pixel")
check("android label", j["device"]["label"], "user@android-app"); TOK3 = j["token"]

# me, devices shapes
s, j, _ = req("GET", "/api/v1/me", headers=bearer(TOK))
check("/me shape", (s, sorted(j), j["device"]["id"] == DEV["id"], isinstance(j["server"]["features"], list), "build" in j["server"]), (200, ["device", "server"], True, True, True))
s, j, _ = req("GET", "/api/v1/devices", headers=bearer(TOK))
check("/devices shape", (s, len(j["devices"]), all({"id", "label", "platform", "paired_at"} <= set(d) for d in j["devices"]), "token_sha256" in json.dumps(j)), (200, 3, True, False))

# store: no token, 0600
raw = open(os.environ["CCT_DASH_DEVICES"]).read()
check("store has no token string", any(t in raw for t in (TOK, TOK2, TOK3)), False)
check("store has the sha256", apiv1._hash(TOK) in raw, True)
check("store mode 0600", stat.S_IMODE(os.stat(os.environ["CCT_DASH_DEVICES"]).st_mode), 0o600)

# 401s
for label, hd in (("missing bearer", {}), ("garbage bearer", bearer("nope")), ("not a bearer scheme", {"Authorization": "Basic abc"})):
    s, j, _ = req("GET", "/api/v1/me", headers=hd)
    check(f"{label} -> 401 with the contract error body", (s, j), (401, {"ok": False, "error": {"code": "unauthorized", "message": "unknown or revoked device token"}}))

# last_seen at most once a minute
t0 = json.load(open(os.environ["CCT_DASH_DEVICES"]))["devices"][0]["last_seen"]
CLOCK[0] += 30; req("GET", "/api/v1/me", headers=bearer(TOK))
check("last_seen not bumped within a minute", json.load(open(os.environ["CCT_DASH_DEVICES"]))["devices"][0]["last_seen"], t0)
CLOCK[0] += 40; req("GET", "/api/v1/me", headers=bearer(TOK))
check("last_seen bumped after a minute", json.load(open(os.environ["CCT_DASH_DEVICES"]))["devices"][0]["last_seen"], CLOCK[0])

# revoke
s, j, _ = req("DELETE", f"/api/v1/devices/{DEV2['id']}", headers=bearer(TOK))
check("revoke ok", s, 200)
s, j, _ = req("GET", "/api/v1/me", headers=bearer(TOK2)); check("revoked token refused at once", (s, j["error"]["code"]), (401, "unauthorized"))
s, j, _ = req("GET", "/api/v1/devices", headers=bearer(TOK)); check("revoked device not listed", DEV2["id"] in json.dumps(j), False)
s, j, _ = req("DELETE", "/api/v1/devices/dev_ffffff", headers=bearer(TOK)); check("unknown device id -> 404", s, 404)
s, j, _ = req("DELETE", f"/api/v1/devices/{DEV['id']}"); check("DELETE without bearer -> 401", s, 401)
# the web page lists and revokes with its page token
s, j, _ = req("GET", "/api/v1/devices", web=True); check("web page lists devices with the page token", (s, len(j["devices"])), (200, 2))
s, j, _ = req("DELETE", f"/api/v1/devices/{DEV['id']}", web=True); check("web page revokes", s, 200)
s, j, _ = req("GET", "/api/v1/me", headers=bearer(TOK)); check("that token is dead", s, 401)
s, j, _ = req("GET", "/api/v1/devices", headers={"X-Dash": "wrong"}); check("wrong page token is refused", s, 403)

# codes: reuse, expiry, 4th drops oldest
s, j, _ = req("POST", "/api/v1/pair-codes", {}, web=True); c1 = j["code"]
check("reused code -> 410", (pair(code=c1)[0], pair(code=c1)[0], pair(code=c1)[1]["error"]["code"]), (200, 410, "code_invalid"))
apiv1._ST["fails"].clear(); apiv1._ST["blocked_until"] = 0
s, j, _ = req("POST", "/api/v1/pair-codes", {}, web=True); c2 = j["code"]
CLOCK[0] += 121
check("expired code -> 410", pair(code=c2)[0], 410)
apiv1._ST["fails"].clear(); apiv1._ST["blocked_until"] = 0; apiv1._ST["codes"].clear()
cs = [req("POST", "/api/v1/pair-codes", {}, web=True)[1]["code"] for _ in range(4)]
check("at most 3 open codes", len(apiv1._ST["codes"]), 3)
check("4th code dropped the oldest", (cs[0] in apiv1._ST["codes"], cs[3] in apiv1._ST["codes"]), (False, True))
check("the oldest no longer pairs (410)", pair(code=cs[0])[0], 410)
apiv1._ST["fails"].clear(); apiv1._ST["blocked_until"] = 0
check("a surviving code pairs", pair(code=cs[1])[0], 200)
check("lower-case entry is accepted", pair(code=cs[2].lower())[0], 200)
check("bad body -> 400", (req("POST", "/api/v1/pair", {"code": "X"})[0], req("POST", "/api/v1/pair", {"code": "X", "platform": "ios"})[0] in (400, 410)), (400, True))

# non-ASCII / odd-format codes: 410 (not a crash), counted as failed attempts
apiv1._ST["fails"].clear(); apiv1._ST["blocked_until"] = 0
odd = [pair(code=c)[0] for c in ("K7QH2M9\u00e9", "\u4e2d\u6587\u4e2d\u6587\u4e2d\u6587\u4e2d\u6587", "short", "lowercase!!", "")]
check("odd-format codes (non-ASCII etc.) -> 410, no crash", odd[:4], [410] * 4)
check("they count as failed attempts", len(apiv1._ST["fails"]), 4)

# rate limit
apiv1._ST["fails"].clear(); apiv1._ST["blocked_until"] = 0
good = req("POST", "/api/v1/pair-codes", {}, web=True)[1]["code"]
st = [req("POST", "/api/v1/pair", {"code": "AAAAAAAA", "platform": "ios", "device_name": "x"})[0] for _ in range(5)]
check("5 wrong codes -> 410s", st, [410] * 5)
s, j, _ = pair(code=good); check("6th attempt is 429 even with a valid code", (s, j["error"]["code"]), (429, "rate_limited"))
CLOCK[0] += 61
check("after the minute pairing works again", pair(code=good)[0], 200)

# old routes unchanged
c = http.client.HTTPConnection("127.0.0.1", PORT); c.request("POST", "/api/send", json.dumps({"name": "x", "text": "y"}), {"Host": HOST, "Content-Type": "application/json", **bearer(TOK3)})
r = c.getresponse(); r.read()
check("/api/send with only a bearer (no page token) is refused", r.status, 403)
for m in ("DELETE", "PATCH"):
    c = http.client.HTTPConnection("127.0.0.1", PORT); c.request(m, "/api/send", headers={"Host": HOST, **bearer(TOK3)}); r = c.getresponse(); r.read()
    check(f"non-v1 {m} still 501 as before", r.status, 501)
s, j, _ = req("GET", "/api/v1/nope", headers=bearer(TOK3)); check("unknown v1 route 404", s, 404)
s, j, _ = pair("desktop", "desk"); check("the desktop app pairs as user@desktop-app", (s, j["device"]["label"], j["device"]["platform"]), (200, "user@desktop-app", "desktop"))
s, j, _ = pair("windows"); check("an unknown platform is still refused", s, 400)
print("\nFAILED:", check.bad) if check.bad else print("\nall passed")
check.finish()