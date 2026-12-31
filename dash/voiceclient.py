"""Dashboard side of the mic button (#66): forward one recorded clip to the LOCAL speech-to-text service (voice/stt_service.py, a user unit on host-b)
and return the text. Nothing is stored here and nothing leaves the tailnet: the clip lives in memory for the length of the request.
Config: ~/.cct/voice.json {"url": "http://<tailscale ip>:8780", "token": "<shared secret>"}, or CCT_STT_URL + CCT_STT_TOKEN. Absent = voice is off (the mic is hidden)."""
import base64
import json
import os
import urllib.error
import urllib.request

VOICE_TEXT_MAX = 200_000  # = the dashboard's send limit (app.SEND_MAX): a transcript is never cut shorter than what can be sent

HOME = os.path.expanduser("~")
VOICE_FILE = os.environ.get("CCT_DASH_VOICE", f"{HOME}/.cct/voice.json")
VOICE_MAX = 48 * 1024 * 1024       # recorded bytes of one whole recording, all its files together (15 min of opus is 2 to 14 MB, a 15 min 16 kHz WAV 29 MB; the service itself takes 64 MB)
VOICE_TIMEOUT_S = 600              # one whole recording: the service cuts it into pieces itself and normally needs ~0.1 x its length; after this the dash gives up (the page keeps the audio for a retry)
VOICE_PREVIEW_TIMEOUT_S = 40       # one live preview piece (the service answers or skips it within 30 s)
VOICE_PARTS_MAX = 400
_OK_TYPES = ("audio/", "video/webm", "video/mp4")   # phones' recorders label audio-only webm/mp4 as video/*


def config():
    """(url, token) or None when voice is not set up on this dash."""
    url, tok = os.environ.get("CCT_STT_URL", ""), os.environ.get("CCT_STT_TOKEN", "")
    if not (url and tok):
        try:
            with open(VOICE_FILE) as fh:
                d = json.load(fh)
            url, tok = str(d.get("url") or ""), str(d.get("token") or "")
        except (OSError, ValueError, AttributeError):
            return None
    return (url.rstrip("/"), tok) if url.startswith("http://") and tok else None


def status():
    return {"ok": True, "enabled": config() is not None}


_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # no proxy of the environment


def transcribe(data, mime, chunk=False, preview=False, to=None):
    """-> (http code, {"ok", "text"|"error", ...}). The ONE way the dash turns audio into text: the whole recording goes to the speech service in one request and the service does the cutting,
    the retries and the loop guard (see voice/stt_service.py). `data` is the base64 of the recording, or a LIST of base64 strings when the browser made it as several files (they are one recording, in order);
    `mime` is what the browser says it is. preview=True: one short live piece whose text is only shown while the user still talks; the service skips it ("busy" + "skipped") whenever real work waits.
    `chunk` is accepted for old pages and ignored. A recording the service could only do in part comes back as ok False + "partial" + "text" (what it has): the caller keeps the audio.
    `to`: (url, token) to use in place of the config's, and with no proxy: a call sends its sound only to the address it checked."""
    cfg = to or config()
    if not cfg:
        return 503, {"ok": False, "error": "voice is not set up on this dashboard (no ~/.cct/voice.json)"}
    datas = data if isinstance(data, list) else [data]
    if not datas or len(datas) > VOICE_PARTS_MAX or not all(isinstance(d, str) and d for d in datas) or (preview and len(datas) != 1):
        return 400, {"ok": False, "error": "no audio"}
    if not isinstance(mime, str) or not mime.startswith(_OK_TYPES):
        return 415, {"ok": False, "error": "not an audio recording"}
    if sum(len(d) for d in datas) > VOICE_MAX * 4 // 3 + 16 * len(datas):
        return 413, {"ok": False, "error": f"recording is larger than {VOICE_MAX // 1048576} MB"}
    try:
        raws = [base64.b64decode(d, validate=True) for d in datas]
    except ValueError:
        return 400, {"ok": False, "error": "audio is not valid base64"}
    if not all(raws):
        return 400, {"ok": False, "error": "no audio"}
    headers = {"X-Voice-Token": cfg[1], "Content-Type": "application/octet-stream"}
    if len(raws) > 1:
        headers["X-Voice-Parts"] = ",".join(str(len(r)) for r in raws)
    req = urllib.request.Request(cfg[0] + "/transcribe" + ("?preview=1" if preview else ""), data=b"".join(raws), method="POST", headers=headers)
    try:
        with (_DIRECT.open if to else urllib.request.urlopen)(req, timeout=VOICE_PREVIEW_TIMEOUT_S if preview else VOICE_TIMEOUT_S) as r:
            res = json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read())
            msg = body.get("error") or f"HTTP {e.code}"
        except (ValueError, AttributeError):
            body, msg = {}, f"HTTP {e.code}"
        if e.code in (429, 504):   # the service is full / too slow right now: not a failure of the clip, the caller retries it a moment later (a preview piece is dropped instead)
            out = {"ok": False, "error": str(msg)[:120], "busy": True, "retry_s": min(max(int(body.get("retry_s") or 3), 1), 30) if isinstance(body, dict) else 3}
            if preview:
                out["skipped"] = True
            return 503, out
        if e.code == 413 and isinstance(body, dict) and body.get("too_long"):
            return 413, {"ok": False, "error": str(msg)[:160], "too_long": True}
        return 502, {"ok": False, "error": "the transcriber refused it: " + str(msg)[:120]}
    except (OSError, ValueError):   # URLError/timeout/refused (the service is down) and a non-JSON reply
        return 502, {"ok": False, "error": "the transcriber did not answer (is cct-stt running on the speech host?)"}
    if not isinstance(res, dict) or not res.get("ok"):
        return 502, {"ok": False, "error": "the transcriber returned an error"}
    text = str(res.get("text") or "")[:VOICE_TEXT_MAX]
    out = {"text": text, "ms": res.get("ms"), "audio_s": res.get("audio_s"), "pieces": res.get("pieces")}
    if res.get("partial"):   # only a part of the recording became text: never pass that off as the whole note
        done = res.get("done_s")
        why = str(res.get("error") or "the transcriber stopped early")[:120]
        return 502, {"ok": False, "partial": True, "error": (f"only the first {round(done)} s of {round(res.get('audio_s') or 0)} s were transcribed ({why})" if isinstance(done, (int, float)) else why), **out}
    return 200, {"ok": True, **out}


SPEAK_MAX = 1500                   # characters spoken per reply; the service clips at the same size


def speak(text):
    """-> (http code, {"ok", "data" (base64 WAV), "mime"} | {"ok": False, "error"}). The reply to read aloud goes to the LOCAL piper on the service box."""
    cfg = config()
    if not cfg:
        return 503, {"ok": False, "error": "voice is not set up on this dashboard (no ~/.cct/voice.json)"}
    if not isinstance(text, str) or not text.strip():
        return 400, {"ok": False, "error": "no text"}
    req = urllib.request.Request(cfg[0] + "/speak", data=json.dumps({"text": text.strip()[:SPEAK_MAX]}).encode(), method="POST",
                                 headers={"X-Voice-Token": cfg[1], "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=VOICE_TIMEOUT_S) as r:
            wav = r.read(16 * 1024 * 1024)
    except urllib.error.HTTPError as e:
        return 502, {"ok": False, "error": f"the speech service refused it (HTTP {e.code})"}
    except (OSError, ValueError):
        return 502, {"ok": False, "error": "the speech service did not answer (is cct-stt running on the speech host?)"}
    if not wav.startswith(b"RIFF"):
        return 502, {"ok": False, "error": "the speech service returned something that is not audio"}
    return 200, {"ok": True, "data": base64.b64encode(wav).decode(), "mime": "audio/wav"}
