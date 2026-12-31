"""POST /api/v1/voice (A7): one recording from the phone app -> kept as a voice note + its transcript, for the app to review before it sends.

Multipart `file` (+ optional `chat`). iOS sends audio/mp4 (AAC in m4a), Android audio/ogg or audio/webm (Opus). NO conversion here: the speech service (voice/stt_service.py)
decodes whatever ffmpeg reads (webm/opus, ogg, mp4/m4a/aac with the index at either end, wav) from memory, so the bytes go to voiceclient.transcribe as they came, and the same
bytes are kept the way the web dash keeps a note (`VNOTES.keep` with no text = "review before send"). The kept note is served by A3's media route as `vn-<clip>-0`; A5's send
links it with `voice_clip` (VNOTES.sent), which needs the same `chat` the note was kept under, so the app should send `chat`. `A` is the dash module."""

import base64
import re
import secrets
from email.parser import BytesParser
from email.policy import HTTP

import voiceclient

OVERHEAD = 64 * 1024  # multipart framing and the small `chat` field
OK_TYPES = ("audio/", "video/webm", "video/mp4")  # what voiceclient and VNOTES take; phones label audio-only webm/mp4 as video/*
CHAT_RE = re.compile(r"[A-Za-z0-9._:-]{1,120}")


def parse(h, raw):
    """-> {name: (bytes, content-type)} of the multipart body, or None."""
    ct = h.headers.get("Content-Type", "")
    if not ct.lower().startswith("multipart/form-data") or "boundary=" not in ct.lower():
        return None
    try:
        msg = BytesParser(policy=HTTP).parsebytes(b"Content-Type: " + ct.encode("latin-1", "replace") + b"\r\nMIME-Version: 1.0\r\n\r\n" + raw)
        out = {}
        for p in msg.iter_parts():
            n = p.get_param("name", header="content-disposition")
            if n:
                out[n] = (p.get_payload(decode=True) or b"", p.get_content_type())
        return out
    except (ValueError, TypeError, AttributeError, LookupError):
        return None


def _chat_ok(A, chat):
    """A remote chat (host:name) needs its host in the dash's host list; a local one must be a known row (same rule as the web's save_voice_audio)."""
    if not (CHAT_RE.fullmatch(chat) and A.FAV_NAME_RE.fullmatch(chat)):
        return False
    rm = A.REMOTE_NAME_RE.fullmatch(chat)
    if rm:
        return rm.group(1) in A._remote_hosts()
    return chat in A.known_rows()


def handle(h, A, err, ok):
    """err(h, code, name, msg) and ok(h, obj) are apiv1's own emitters."""
    try:
        n = int(h.headers.get("Content-Length", "0"))
    except ValueError:
        n = 0
    if n <= 0:
        return err(h, 400, "bad_request", "send a multipart body with a `file` field")
    if n > voiceclient.VOICE_MAX + OVERHEAD:  # judged from the header, before reading a byte
        return err(h, 413, "too_large", f"recording is larger than {voiceclient.VOICE_MAX // 1048576} MB")
    fields = parse(h, h.rfile.read(n))
    if fields is None or "file" not in fields:
        return err(h, 400, "bad_request", "need multipart/form-data with a `file` field")
    data, mime = fields["file"]
    if not data:
        return err(h, 400, "bad_request", "the recording is empty")
    if len(data) > voiceclient.VOICE_MAX:
        return err(h, 413, "too_large", f"recording is larger than {voiceclient.VOICE_MAX // 1048576} MB")
    if not mime.startswith(OK_TYPES):
        return err(h, 415, "unsupported_media_type", "send audio/mp4, audio/ogg or audio/webm")
    chat = ""
    if "chat" in fields:
        chat = fields["chat"][0].decode("utf-8", "replace").strip()
        if chat and not _chat_ok(A, chat):
            return err(h, 404, "not_found", "no such chat")
    code, res = voiceclient.transcribe(base64.b64encode(data).decode(), mime)
    if code != 200:
        msg = str(res.get("error") or "transcription failed")
        if code == 503:
            return err(h, 503, "unavailable", msg)
        if code == 413:
            return err(h, 413, "too_large", msg)
        if code == 415:
            return err(h, 415, "unsupported_media_type", msg)
        return err(h, 400 if code == 400 else 502, "bad_request" if code == 400 else "transcribe_failed", msg)
    clip = "v" + secrets.token_hex(8)
    dur = res.get("audio_s") or 0
    if not A.VNOTES.keep(chat, clip, [(data, mime)], dur=dur, text=None):
        return err(h, 503, "save_failed", "could not keep the recording")
    return ok(h, {"clip": clip, "transcript": str(res.get("text") or ""), "duration_s": round(float(dur), 1) if isinstance(dur, (int, float)) else 0.0})
