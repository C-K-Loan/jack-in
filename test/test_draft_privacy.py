"""What a human typed in an agent's input box never leaves the pane in a refusal text.

The pen's refusal used to carry 32 bytes of hex of every draft buffer. That text reaches the bus,
errors.jsonl and the stderr of the NEXT sender, private fleets included. Counts and flags only.
"""

import base64
import hashlib
import io
import os
import types

import pytest

from cct import boxstuck, inbox, lifecycle, mapping, messaging, outbox, ptydraft, ptyhost
from cct.config import Config
from cct.engines import paste_marker

TYPED = "horse-battery-0123456789abcdef"  # synthetic, not token-shaped (privacy gate)
BUFFERS = ("compose", "protocol", "screen", "stash", "hold")


def _face_reply(buffer, tmp_path):
    """The face's real refusal fields (tracker snapshot, stash info) with TYPED in one buffer."""
    raw = TYPED.encode()
    tracker = ptyhost.ComposeTracker()
    if buffer == "compose":
        tracker.feed(raw)
    if buffer == "protocol":
        tracker.feed(b"\x1b]" + raw)  # an unfinished escape: held in the parser, not the compose
    saved = {
        "phase": "capture",
        "draft": raw.hex() if buffer == "stash" else "",
        "held": raw.hex() if buffer == "hold" else "",
    }
    stash = types.SimpleNamespace(active=True, path=str(tmp_path / "x.draft.json"), saved=saved)
    rep = {
        "ok": False,
        "reason": "human-pending",
        "screen_hex": raw.hex() if buffer == "screen" else "",
        **tracker.snapshot(),
        **ptydraft.Stash.info(stash),
    }
    assert raw[:16].hex() in str(rep), "the reply must really hold the token's bytes"
    return rep


def _assert_clean(text):
    """No token, 8-byte piece of it, hex, base64 or hash of it anywhere in `text`."""
    raw = TYPED.encode()
    pieces = [raw, raw[:32], *(raw[i : i + 8] for i in range(len(raw) - 7))]
    low = text.lower()
    for p in pieces:
        assert p.decode() not in text
        assert p.hex() not in low
    for lead in range(3):  # base64 of the token at each alignment, without the edge characters
        assert base64.b64encode(b"\0" * lead + raw).decode()[4:-4] not in text
    for algo in ("md5", "sha1", "sha256"):
        assert hashlib.new(algo, raw).hexdigest()[:12] not in low


@pytest.fixture
def rig(tmp_path, monkeypatch):
    cfg = Config.from_env({"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "cct")})
    monkeypatch.setattr(mapping, "load", lambda c, n: {})
    monkeypatch.setattr(messaging.orgs, "project_of_cwd", lambda c, cwd: "global")
    monkeypatch.setattr(boxstuck, "note_refusal", lambda *a: None)  # an alert is a send
    monkeypatch.setattr(boxstuck, "note_held", lambda *a: None)
    return types.SimpleNamespace(cfg=cfg, tmux=None, mapping=lambda n: {})


def _written(cfg):
    """{file name: text} of every file under the throwaway CCT_DIR."""
    out = {}
    for base, _dirs, files in os.walk(cfg.cct_dir):
        for f in files:
            with open(os.path.join(base, f), encoding="utf-8", errors="replace") as fh:
                out[f] = fh.read()
    return out


@pytest.mark.parametrize("buffer", BUFFERS)
@pytest.mark.parametrize("path", ["stash", "typed"])
def test_dpr_01_a_typed_token_reaches_no_log_bus_or_next_sender(
    rig, tmp_path, monkeypatch, capsys, buffer, path
):
    """FIX-REVERT: put any `*_hex` field back into `diagnostic` or `typed` -> RED."""
    rep = _face_reply(buffer, tmp_path)
    monkeypatch.setattr(ptyhost, "request", lambda *a, **k: dict(rep))
    monkeypatch.setattr(ptyhost, "inject", lambda *a, **k: dict(rep))

    def carrier(text):
        if path == "stash":
            ptydraft.send_stashed(rig, "priv-a", "/none.sock", text)
        else:
            ptyhost.typed("/none.sock", text)

    cfg, said = rig.cfg, []
    # 1. the send path's on-wake drain and 2. the revive's: both write the refusal to the bus
    inbox.park(cfg, "priv-a", "bob", "parked hello")
    with pytest.raises(ptyhost.PenRefusedError) as e:
        messaging._drain_backlog_for_send(cfg, rig, "priv-a", "claude", {"cwd": "/"}, carrier)
    said.append(str(e.value))
    monkeypatch.setattr(lifecycle, "_revive_carrier", lambda *a: carrier)
    with pytest.raises(ptyhost.PenRefusedError) as e:
        lifecycle._drain_inbox(cfg, rig, "priv-a", {"cwd": "/"})
    said.append(str(e.value))
    # 3. the outbox replay run by the NEXT sender: its stderr and errors.jsonl
    outbox.open_row(cfg, "priv-a", sender="bob", text="hi", pane_text="[from bob] hi")
    (row,) = outbox.inflight(cfg, "priv-a")
    err = io.StringIO()
    step = outbox._replay_keys(
        cfg, rig, "priv-a", "claude", (row, outbox.RETYPE), (None, {}, None, [row]), carrier, err
    )
    assert step == ("stop", "") and "refused" in err.getvalue()

    files = _written(cfg)
    assert files["messages.jsonl"].count("drain-refused") == 2
    assert "outbox replay refused" in files["errors.jsonl"]
    std = capsys.readouterr()
    for text in (*files.values(), *said, err.getvalue(), std.out, std.err):
        _assert_clean(text)


def test_dpr_02_the_refusal_still_says_which_buffer_holds_how_much(tmp_path):
    n = len(TYPED)
    want = {
        "compose": f"pty compose: {n} byte(s)",
        "protocol": f"protocol: {n + 2} byte(s)",  # ESC ] counts too
        "screen": f"screen: {n} byte(s)",
        "stash": f"pty stash: {n} byte(s)",
        "hold": f"pty hold: {n} byte(s)",
    }
    for buffer in BUFFERS:
        assert want[buffer] in ptydraft.diagnostic(_face_reply(buffer, tmp_path))


def test_dpr_03_a_stuck_paste_marker_is_named_without_the_text_around_it(capsys):
    """The receipt's `chip` was the whole input line; an old face still sends that."""
    for marker in ("[Pasted text #4 +12 lines]", "[Pasted text #1]", "[Pasted 42 characters]"):
        line = f"{TYPED} {marker} {TYPED}"
        assert paste_marker(line) == marker
        messaging._report_confirmed("t", {"submitted": False, "chip": line}, best_effort=False)
        err = capsys.readouterr().err
        assert marker in err
        _assert_clean(err)
    assert paste_marker(TYPED) == "" and paste_marker(None) == ""
