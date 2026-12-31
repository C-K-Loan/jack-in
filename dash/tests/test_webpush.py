#!/usr/bin/env python3
"""Phone push (dash/webpush.py): the RFC 8291 vector byte for byte, the VAPID signature, the send against a fake push host, the
/api/push/* routes with their owner checks, and the service worker's two handlers. No browser and NO network: the transport is
replaced in code, and a socket guard fails any connect that is not to this machine."""
import _bootstrap  # noqa: F401  # isolate the host profile/DB before importing the app
import http.client, http.server, json, os, shutil, socket, stat, subprocess, sys, threading, time
from pathlib import Path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
import webpush
from cct import pushstore
from _check import check
import _check

_connect = socket.socket.connect
outside = []
def guarded(sock, addr):
    if isinstance(addr, tuple) and addr[0] not in ("127.0.0.1", "::1"):
        outside.append(addr)
        raise OSError("this test connects to nothing outside this machine")
    return _connect(sock, addr)
socket.socket.connect = guarded

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

U = webpush.unb64
# RFC 8291 section 5
AS_PRIVATE = ec.derive_private_key(int.from_bytes(U("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"), "big"), ec.SECP256R1())
UA_PRIVATE = ec.derive_private_key(int.from_bytes(U("q1dXpw3UpT5VOmu_cf_v6ih07Aems3njxI-JWgLcM94"), "big"), ec.SECP256R1())
UA_PUBLIC = U("BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4")
AUTH = U("BTBZMqHH6r4Tts7J_aSIgg")
body = webpush.encrypt(b"When I grow up, I want to be a watermelon", UA_PUBLIC, AUTH, pad_to=0, sender=AS_PRIVATE, salt=U("DGv6ra1nlYgDCS1FRnbzlw"))
check("RFC 8291 section 5: the body byte for byte", webpush.b64(body) == "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN", webpush.b64(body))


def opened(body, private=UA_PRIVATE, auth=AUTH):
    """What the phone does with a body: -> (the line, the padded record's size)."""
    salt, idlen = body[:16], body[20]
    sender, cipher = body[21:21 + idlen], body[21 + idlen:]
    mine = webpush.public_bytes(private)
    ikm = webpush._hmac(webpush._hmac(auth, private.exchange(ec.ECDH(), webpush.point(sender))), b"WebPush: info\0" + mine + sender + b"\x01")
    prk = webpush._hmac(salt, ikm)
    record = AESGCM(webpush._hmac(prk, b"Content-Encoding: aes128gcm\0\x01")[:16]).decrypt(webpush._hmac(prk, b"Content-Encoding: nonce\0\x01")[:12], cipher, None)
    return record.rstrip(b"\0")[:-1].decode(), len(record)


a, b = webpush.encrypt(b"agent a needs you", UA_PUBLIC, AUTH), webpush.encrypt(b"agent " + b"x" * 32 + b" needs you", UA_PUBLIC, AUTH)
check("padded: a short and a long name give the same size", len(a) == len(b) and opened(a) == ("agent a needs you", webpush.PAD_TO), (len(a), len(b), opened(a)))
check("a fresh key and salt each time", webpush.encrypt(b"x", UA_PUBLIC, AUTH) != webpush.encrypt(b"x", UA_PUBLIC, AUTH))
for label, raw in (("short", UA_PUBLIC[:64]), ("compressed form", b"\x02" + UA_PUBLIC[1:]), ("off the curve", UA_PUBLIC[:-1] + bytes([UA_PUBLIC[-1] ^ 1]))):
    try:
        webpush.point(raw)
        check(f"p256dh {label} refused", False)
    except ValueError:
        check(f"p256dh {label} refused", True)
for bad in ("!!!", "a", None, "A" * 201, "Zm9v\n"):
    try:
        U(bad)
        check(f"not base64url: {bad!r}"[:60], False)
    except ValueError:
        check(f"not base64url: {bad!r}"[:60], True)

# ---- the key and the VAPID header
cfg = webpush.config()
key = webpush.vapid_key(cfg)
path = pushstore.key_path(cfg)
check("the key file is 0600, its folder 0700", (stat.S_IMODE(os.stat(path).st_mode), stat.S_IMODE(os.stat(pushstore.folder(cfg)).st_mode)) == (0o600, 0o700))
check("the same key the second time", webpush.public_bytes(webpush.vapid_key(cfg)) == webpush.public_bytes(key))
_link = os.link
def lost_race(src, dst):
    shutil.copy(path, path + ".won")
    raise FileExistsError(dst)
os.rename(path, path + ".first")
os.link = lambda src, dst: (_link(path + ".first", dst), lost_race(src, dst))
check("two makers: the first key stays, no temp file left", webpush.public_bytes(webpush.vapid_key(cfg)) == webpush.public_bytes(key) and not [f for f in os.listdir(pushstore.folder(cfg)) if ".tmp." in f])
os.link = _link
head = webpush.vapid_header(key, "web.push.apple.com", 1000)
token, k = head.removeprefix("vapid t=").split(", k=")
h, c, s = token.split(".")
sig = U(s)
key.public_key().verify(encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big")), f"{h}.{c}".encode(), ec.ECDSA(hashes.SHA256()))
claims = json.loads(U(c))
check("VAPID: ES256, 64 raw signature bytes, aud = the origin only, exp within 12 h, a generic sub", (json.loads(U(h))["alg"], len(sig), claims["aud"], claims["exp"] - 1000 <= 12 * 3600, claims["sub"]) == ("ES256", 64, "https://web.push.apple.com", True, "mailto:cct-push@example.com"), claims)
check("VAPID: k is the public key", U(k) == webpush.public_bytes(key))

# ---- off by default, and without the library
server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H)
threading.Thread(target=server.serve_forever, daemon=True).start()
PORT = server.server_address[1]
GOOD = {"Content-Type": "application/json", "X-Dash": app.DASH_TOKEN}


def post(path, req=None, **headers):
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=20)
    conn.request("POST", path, json.dumps(req or {}), {**GOOD, **headers})
    res = conn.getresponse()
    out = res.status, json.loads(res.read())
    conn.close()
    return out


shutil.rmtree(pushstore.folder(cfg))
SUB = {"endpoint": "https://web.push.apple.com/abc", "keys": {"p256dh": webpush.b64(UA_PUBLIC), "auth": webpush.b64(AUTH)}}
profile = Path(os.environ["CCT_PROFILE"])
os.environ["CCT_PUSH"] = "1"  # the environment does not switch it on
st, j = post("/api/push/state")
check("off by default: state says why, no key", (st, j["on"], j["key"], j["why"]) == (200, False, "", webpush.OFF), j)
for route in ("subscribe", "remove", "test"):
    st, j = post(f"/api/push/{route}", SUB)
    check(f"off: {route} answers one line", (st, j["error"]) == (409, webpush.OFF), j)
check("off: nothing was written", not os.path.exists(pushstore.folder(cfg)))
profile.write_text(profile.read_text() + "CCT_PUSH=1\n")
real_crypto = sys.modules["cryptography.hazmat.primitives.ciphers.aead"]
sys.modules["cryptography.hazmat.primitives.ciphers.aead"] = None  # the import now raises
st, j = post("/api/push/state")
check("library missing: the panel is told push is off", (st, j["on"], j["why"]) == (200, False, webpush.MISSING), j)
for route in ("subscribe", "remove", "test"):
    st, j = post(f"/api/push/{route}", SUB)
    check(f"library missing: {route} answers one line", (st, j["error"]) == (409, webpush.MISSING), j)
webpush.drain(cfg)
check("library missing: nothing was written", not os.path.exists(pushstore.folder(cfg)))
sys.modules["cryptography.hazmat.primitives.ciphers.aead"] = real_crypto

# ---- who may ask
for label, status, headers in (
    ("no page token", 403, {"X-Dash": "0" * 32}),
    ("a device bearer token instead of the page token", 403, {"X-Dash": "", "Authorization": "Bearer abc"}),
    ("through a proxy", 403, {"X-Forwarded-For": "192.0.2.1"}),
    ("another origin", 403, {"Origin": "https://evil.example"}),
    ("a foreign peer named by the front", 403, {"X-Cct-Peer": "192.0.2.7"}),
):
    for route in ("state", "subscribe", "remove", "test"):
        st, j = post(f"/api/push/{route}", SUB, **headers)
        check(f"{route}: {label} = {status}", st == status, (st, j))
app.PRIVATE_NAMES = ("dash.example",)
for route in ("state", "subscribe", "remove", "test"):
    st, j = post(f"/api/push/{route}", SUB, Host="dash.example")
    check(f"{route}: the front's name without X-Cct-Peer = 403", st == 403 and "X-Cct-Peer" in j["error"], (st, j))
check("nobody refused wrote anything", pushstore.devices(cfg) == {})
st, j = post("/api/push/state", Host="dash.example", **{"X-Cct-Peer": "127.0.0.1"})
check("the front that names the client is let in", st == 200 and j["on"], (st, j))
app.PRIVATE_NAMES = ()

# ---- subscribe, send, remove
posts, answer = [], [(201, "")]
def fake_host(host, target, headers, body):
    posts.append((host, target, headers, body))
    if isinstance(answer[0], Exception):
        raise answer[0]
    return answer[0]
webpush.TRANSPORT = fake_host
for label, req, why in (
    ("another push service", {**SUB, "endpoint": "https://fcm.googleapis.com/x"}, "Apple"),
    ("no keys", {"endpoint": SUB["endpoint"]}, "keys"),
    ("a bad point", {**SUB, "keys": {**SUB["keys"], "p256dh": webpush.b64(b"\x04" + b"\x01" * 64)}}, "keys"),
    ("a short auth", {**SUB, "keys": {**SUB["keys"], "auth": "AAAA"}}, "keys"),
):
    st, j = post("/api/push/subscribe", req)
    check(f"subscribe refused: {label}", st == 409 and why in j["error"], (st, j))
st, j = post("/api/push/test")
check("test with no device says so", st == 409 and "no device" in j["error"], j)
st, j = post("/api/push/subscribe", SUB)
did = j.get("id")
check("subscribe: stored", st == 200 and pushstore.ID_RE.fullmatch(did or ""), j)
rec = pushstore.devices(cfg)[did]
check("the record says which browser made it", (rec["device"], rec["ip"]) == ("this computer", "127.0.0.1"), rec)
st, j = post("/api/push/state")
text = json.dumps(j)
check("the list gives id, device, created, state and nothing secret", sorted(j["devices"][0]) == ["created", "device", "id", "state"] and not any(x in text for x in ("apple.com", SUB["keys"]["p256dh"], SUB["keys"]["auth"], "PRIVATE KEY")), j)
check("the page key is the public key", U(j["key"]) == webpush.public_bytes(webpush.vapid_key(cfg)))
st, j = post("/api/push/test")
check("test queued", st == 200 and webpush.WAKE.is_set(), j)
webpush.drain(cfg)
host, target, headers, sent = posts[-1]
check("one push to the device's own address", (host, target, len(posts)) == ("web.push.apple.com", "/abc", 1), posts)
check("headers: aes128gcm, TTL, high urgency, no Topic", (headers["Content-Encoding"], headers["TTL"], headers["Urgency"], "Topic" in headers, headers["Authorization"].startswith("vapid t=")) == ("aes128gcm", "86400", "high", False, True), headers)
check("the phone reads the test line", opened(sent)[0] == pushstore.TEST_LINE)
webpush.drain(cfg)
check("sent once", len(posts) == 1)
logged = Path(pushstore.log_path(cfg)).read_text()
check("the outcome row says sent", '"outcome": "sent"' in logged)

for label, result, want in (
    ("404", (404, ""), "expired"), ("410", (410, ""), "expired"), ("403", (403, ""), "refused"), ("a redirect", (301, ""), "refused"),
    ("429", (429, "120"), "retry"), ("503 with a date", (503, "Wed, 21 Oct"), "retry"), ("no network", OSError("down"), "retry"),
    ("a broken answer", http.client.BadStatusLine("x"), "retry"),
):
    answer[0] = result
    got = webpush.send(key, rec, "line", time.time())
    check(f"{label} -> {want}", got[0] == want and got[1] == (120 if label == "429" else 0), got)
n = len(posts)
check("a stored address outside Apple is not connected to", webpush.send(key, {**rec, "endpoint": "https://evil.example/x"}, "l", 1) == ("refused", 0) and len(posts) == n)
check("a damaged record is refused", webpush.send(key, {**rec, "auth": None}, "l", 1) == ("refused", 0) and len(posts) == n)

answer[0] = (201, "")
st, j = post("/api/push/remove", {"id": "../x"})
check("remove: a bad id", st == 400, j)
st, j = post("/api/push/remove", {"id": "d-0000000000"})
check("remove: an unknown id", st == 409, j)
st, j = post("/api/push/remove", {"id": did})
webpush.drain(cfg)
check("removing the only device tells it", st == 200 and opened(posts[-1][3])[0] == pushstore.REMOVED, j)
n = len(posts)
webpush.drain(cfg)
check("and only once", len(posts) == n)

# ---- the outcome cannot be written (a full disk): four sends, spaced, never every round
st, j = post("/api/push/subscribe", {**SUB, "endpoint": "https://web.push.apple.com/full-disk"})
post("/api/push/test")
_record = pushstore.record
def full(*_a, **_k):
    raise OSError("no space left")
pushstore.record = full
n, t0, at = len(posts), time.time(), []
for step in range(0, 4000, 10):
    before = len(posts)
    try:
        webpush.drain(cfg, t0 + step)
    except OSError:
        pass
    at += [step] * (len(posts) - before)
pushstore.record = _record
# the rows are stamped with the real time (t0), so each try is due at t0 + its own wait
check("outcome writes fail: 4 sends in all, spaced by the backoff", at == [0, *pushstore.BACKOFF_S], at)

# ---- the sender thread survives a bad round
rounds = []
def bad_then_stop(_cfg, now=None):
    rounds.append(1)
    if len(rounds) == 1:
        raise OSError("disk")
    raise KeyboardInterrupt
_drain, webpush.drain = webpush.drain, bad_then_stop
webpush.TICK_S = 0.01
try:
    webpush.loop()
except KeyboardInterrupt:
    pass
check("the sender goes on after an error", len(rounds) == 2)
webpush.drain = _drain

# ---- the real transport: http.client to 443 with a checked certificate, no redirect followed
class Answer:
    status = 301
    def read(self, n): return b""
    def getheader(self, name): return None
made = []
class Conn:
    def __init__(self, host, port, timeout, context):
        made.append((host, port, context.check_hostname, context.verify_mode.name))
    def request(self, method, target, body, headers): made.append((method, target))
    def getresponse(self): return Answer()
    def close(self): made.append("closed")
_https, http.client.HTTPSConnection = http.client.HTTPSConnection, Conn
got = webpush.https_post("web.push.apple.com", "/x", {}, b"")
http.client.HTTPSConnection = _https
check("the real transport: TLS verified, one request, a 301 is not followed", got == (301, "") and made == [("web.push.apple.com", 443, True, "CERT_REQUIRED"), ("POST", "/x"), "closed"], (got, made))

# ---- the service worker: one line shown under a constant title, one fixed page opened
sw = app.sw_body().decode()
if shutil.which("node"):
    js = """
const L = {}, shown = [], opened = [];
self = { location: { origin: "http://h" }, addEventListener: (n, f) => (L[n] = f), skipWaiting() {},
  registration: { showNotification: (t, o) => { shown.push([t, o]); return Promise.resolve(); } },
  clients: { claim() {}, matchAll: async () => [], openWindow: async (u) => opened.push(u) } };
""" + sw + """
const run = async (name, ev) => { let p; L[name]({ ...ev, waitUntil: (x) => (p = x) }); await p; };
(async () => {
  await run("push", { data: { text: () => "agent a needs you" } });
  await run("push", {});
  await run("notificationclick", { notification: { close() {}, data: { url: "https://evil.example/" } } });
  self.clients.matchAll = async () => [{ focus: async () => ({ navigate: (u) => opened.push("focused " + u) }) }];
  await run("notificationclick", { notification: { close() {} } });
  console.log(JSON.stringify([shown.map(([t, o]) => [t, o.body]), opened]));
})();
"""
    out = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=30, check=False)
    check("sw: shows the line under 'cct', a tap opens /inbox whatever the message says", out.stdout.strip() == json.dumps([[["cct", "agent a needs you"], ["cct", ""]], ["/inbox", "focused /inbox"]], separators=(",", ":")), (out.stdout, out.stderr[-300:]))

check("nothing outside this machine was connected to", not outside, outside)
server.shutdown()
sys.exit(1 if _check.bad else 0)
