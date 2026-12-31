"""Phone push from the dash: the VAPID key (RFC 8292), the message encryption (RFC 8291, aes128gcm) and the send.

The only file that needs `cryptography` (nothing newer than 41). It is imported inside the functions: without it the dash starts
and serves as before, and the push routes answer one line. The devices and the outbox are cct/pushstore.py. Off unless
`CCT_PUSH=1` in ~/.cct/config. Only Apple's push hosts are ever connected to; no redirect is followed, no proxy is read.
The private key stays in its file: the push host sees the public key and signatures, never the key, never the message text.
"""

import base64
import hashlib
import hmac
import http.client
import json
import os
import re
import ssl
import sys
import threading
import time

from cct import pushstore
from cct.config import Config

SUB = "mailto:cct-push@example.com"  # generic on purpose: never a person's address
JWT_S = 11 * 3600  # RFC 8292 allows 24 h, Apple refuses more than 24: half of that
PAD_TO = 256  # every message has this size before encryption, so the length does not tell the name
TTL_S = 86400
TIMEOUT_S = 10
TICK_S = 10
MISSING = "push is off: the python 'cryptography' package is not installed on this host"
OFF = "push is off (CCT_PUSH=1 in ~/.cct/config turns it on)"
WAKE = threading.Event()


def config():
    return Config.from_env(dict(os.environ))


def available():
    try:
        import cryptography.hazmat.primitives.ciphers.aead  # noqa: F401
    except ImportError:
        return False
    return True


def why_off(cfg):
    """"" when push works here, else the one plain line."""
    if not pushstore.enabled(cfg):
        return OFF
    return "" if available() else MISSING


def b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def unb64(text):
    """The bytes of an unpadded (or padded) base64url string; ValueError for anything else."""
    if not isinstance(text, str) or len(text) > 200:
        raise ValueError("not base64url")
    text = text.rstrip("=")
    raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    if b64(raw) != text:
        raise ValueError("not base64url")
    return raw


def public_bytes(key):
    from cryptography.hazmat.primitives import serialization

    return key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def point(raw):
    """A P-256 public key from its 65 uncompressed bytes (the library checks it is on the curve)."""
    from cryptography.hazmat.primitives.asymmetric import ec

    if len(raw) != 65 or raw[0] != 4:
        raise ValueError("not an uncompressed P-256 point")
    return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), raw)


def vapid_key(cfg):
    """The host's key pair; made on first use, 0600, never overwritten."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    path = pushstore.key_path(cfg)
    if not os.path.lexists(path):
        pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
        os.makedirs(pushstore.folder(cfg), mode=0o700, exist_ok=True)
        tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb") as fh:
            fh.write(pem)
        try:
            os.link(tmp, path)  # fails when another thread made the key first: that one stays
        except FileExistsError:
            pass
        os.unlink(tmp)
    with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as fh:
        return serialization.load_pem_private_key(fh.read(), password=None)


def vapid_header(key, host, now):
    """The Authorization value for a push to `host`: an ES256 JWT (signature as 64 raw bytes) and the public key."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    claims = {"aud": f"https://{host}", "exp": int(now) + JWT_S, "sub": SUB}
    head = b64(b'{"typ":"JWT","alg":"ES256"}') + "." + b64(json.dumps(claims, separators=(",", ":")).encode())
    r, s = decode_dss_signature(key.sign(head.encode(), ec.ECDSA(hashes.SHA256())))
    return f"vapid t={head}.{b64(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}, k={b64(public_bytes(key))}"


def _hmac(key, data):
    return hmac.new(key, data, hashlib.sha256).digest()


def encrypt(plain, ua_public, auth, pad_to=PAD_TO, sender=None, salt=None):
    """The aes128gcm body for one device (RFC 8291 + 8188, one record). `sender` and `salt` are fresh unless a test gives them."""
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    sender = sender or ec.generate_private_key(ec.SECP256R1())
    salt = salt or os.urandom(16)
    mine = public_bytes(sender)
    shared = sender.exchange(ec.ECDH(), point(ua_public))
    ikm = _hmac(_hmac(auth, shared), b"WebPush: info\0" + ua_public + mine + b"\x01")
    prk = _hmac(salt, ikm)
    cek = _hmac(prk, b"Content-Encoding: aes128gcm\0\x01")[:16]
    nonce = _hmac(prk, b"Content-Encoding: nonce\0\x01")[:12]
    record = plain + b"\x02" + b"\0" * max(0, pad_to - len(plain) - 1)
    head = salt + (4096).to_bytes(4, "big") + bytes([len(mine)]) + mine
    return head + AESGCM(cek).encrypt(nonce, record, None)


def https_post(host, target, headers, body):
    """-> (status, Retry-After). http.client: it follows no redirect and reads no proxy from the environment."""
    conn = http.client.HTTPSConnection(host, 443, timeout=TIMEOUT_S, context=ssl.create_default_context())
    try:
        conn.request("POST", target, body=body, headers=headers)
        res = conn.getresponse()
        res.read(1024)
        return res.status, res.getheader("Retry-After") or ""
    finally:
        conn.close()


TRANSPORT = https_post  # tests put a fake push host here; nothing in the config or the environment can


def send(key, device, line, now):
    """One push -> (outcome, seconds the host asked us to wait). Logs the host, never the endpoint."""
    parts = pushstore.endpoint_parts(device.get("endpoint"))  # again: the file is not trusted more than a request
    if not parts:
        return "refused", 0
    host, target = parts
    try:
        body = encrypt(line.encode(), unb64(device["p256dh"]), unb64(device["auth"]))
        headers = {
            "Authorization": vapid_header(key, host, now),
            "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream",
            "TTL": str(TTL_S),
            "Urgency": "high",
        }
        status, wait = TRANSPORT(host, target, headers, body)
    except (OSError, http.client.HTTPException) as e:
        print(f"cct-dash: push to {host} failed: {type(e).__name__}", file=sys.stderr, flush=True)
        return "retry", 0
    except (ValueError, KeyError, TypeError):
        return "refused", 0
    if 200 <= status < 300:
        return "sent", 0
    if status in (404, 410):
        return "expired", 0
    print(f"cct-dash: push host {host} answered {status}", file=sys.stderr, flush=True)
    if status == 429 or status >= 500:
        return "retry", min(int(wait), TTL_S) if wait.isdigit() else 0
    return "refused", 0


def drain(cfg, now=None):
    """Send what is due. Does nothing while push is off."""
    if why_off(cfg):
        return
    now = time.time() if now is None else now
    todo = pushstore.due(cfg, now)
    if not todo:
        return
    key = vapid_key(cfg)
    for mid, line, device, _try in todo:
        pushstore.start(cfg, mid, device["id"])  # first: a failed write must never mean an endless re-send
        outcome, wait = send(key, device, line, now)
        pushstore.record(cfg, mid, device["id"], outcome, wait)


def loop():
    """The one sender thread: a slow push host holds up only this thread."""
    while True:
        try:
            drain(config())
        except Exception as e:  # noqa: BLE001 -- the sender must outlive a bad file or a full disk
            print(f"cct-dash: push sender: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        WAKE.wait(TICK_S)
        WAKE.clear()


def state(cfg):
    why = why_off(cfg)
    listed = [
        {"id": i, "device": d["device"], "created": d["created"], "state": d["state"]}
        for i, d in pushstore.devices(cfg).items()
    ]
    return {"ok": True, "on": not why, "why": why, "key": "" if why else b64(public_bytes(vapid_key(cfg))), "devices": listed}


def subscribe(cfg, req, who):
    """`req` is the browser's PushSubscription as JSON; `who` = {device, ip, by} from the request's own check."""
    keys = req.get("keys") if isinstance(req.get("keys"), dict) else {}
    if not pushstore.endpoint_parts(req.get("endpoint")):
        raise pushstore.RefusedError("refused: not an Apple push address (only Apple's push service is allowed)")
    try:
        ua_public, auth = unb64(keys.get("p256dh")), unb64(keys.get("auth"))
        point(ua_public)
        if len(auth) != 16:
            raise ValueError("auth")
    except ValueError:
        raise pushstore.RefusedError("refused: the subscription keys are not valid") from None
    return pushstore.add(cfg, {"endpoint": req["endpoint"], "p256dh": b64(ua_public), "auth": b64(auth), **who})


def who(h, A):
    """What a new device record says about who made it: the browser that passed the owner check."""
    ip = h.client_address[0]
    if ip in A.LOOPBACK_ADDRS:
        ip = h.headers.get("X-Cct-Peer", "").strip()[:64] or ip
    name = "this computer" if ip in A.own_addrs() else A._TS["name"].get(ip) or "a tailnet device"
    return {"device": re.sub(r"[^A-Za-z0-9 ._-]", "", name)[:40], "ip": ip, "by": str((A.ts_self() or {}).get("uid") or "")}


def api(path, req, who):
    """The /api/push/* routes, AFTER the caller has checked who asks -> (status code, body)."""
    cfg = config()
    if path == "/api/push/state":
        return 200, state(cfg)
    why = why_off(cfg)
    if why:
        return 409, {"ok": False, "error": why}
    try:
        if path == "/api/push/subscribe":
            res = {"ok": True, "id": subscribe(cfg, req, who)}
        elif path == "/api/push/remove":
            did = req.get("id")
            if not (isinstance(did, str) and pushstore.ID_RE.fullmatch(did)):
                return 400, {"ok": False, "error": "no such device"}
            pushstore.remove(cfg, did, "dash")
            res = {"ok": True}
        else:
            pushstore.queue_test(cfg)
            res = {"ok": True}
    except pushstore.RefusedError as e:
        return 409, {"ok": False, "error": str(e)}
    WAKE.set()
    return 200, res
