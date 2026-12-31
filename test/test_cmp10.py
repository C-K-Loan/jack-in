"""CMP-10 — C8: the Tracker→cct CLI invocation surface (docs/INTEGRATION.md C8).

Tracker shells out to exactly one subcommand: `cct send [--high] <name> "<msg>"`.
The Telegram bridge clips cct's STDERR verbatim to USER, so a failed send must
write its human-readable error to STDERR and NOTHING to stdout (a
diagnostics-to-stdout regression would feed garbage to Telegram).

success ⇔ exit 0 is SND-02's existing guarantee (not re-tested here).

FIX-REVERT: redirecting any send error to stdout, or accepting `--high` only
after the positionals, makes the relevant case below FAIL.
"""

import os

import pytest
from conftest import wait_for

pytestmark = pytest.mark.integration

FAST = {
    "CCT_SEND_SETTLE_TIMEOUT": "5",
    "CCT_SEND_TOTAL_TIMEOUT": "8",
    "CCT_SEND_VERIFY_TIMEOUT": "3",
    "CCT_SEND_TRANSPORT": "scrape",
    "CCT_SEND_THROTTLE": "0",
}


def _spawn(iso, suffix, **env):
    name = iso.name(suffix)
    iso.run(name, "--detach", "--new", env=env or None, check=0)
    return name


# ── C8 (1) — failed send: stderr carries the error, stdout is EMPTY ─────────
def test_cmp_10_failed_send_stderr_only(iso):
    cases = []
    # ghost target (no live, no mapping) — refused by the typo/resolve path
    cases.append(("ghost", iso.name("ghost-target"), None))
    # dormant with NO mapping uuid — the fork-hazard refusal
    noid = iso.name("dormant-noid")
    iso.write_mapping(noid, uuid="")
    cases.append(("dormant-no-uuid", noid, None))
    # blocked: a live target sitting on a DIALOG (never auto-answered)
    dlg = _spawn(iso, "dlg", DIALOG="1")
    wait_for(lambda: "Do you want" in iso.pane_text(dlg), desc="dialog up")
    cases.append(("blocked-dialog", dlg, {"DIALOG": "1"}))

    for label, target, extra in cases:
        env = dict(FAST)
        if extra:
            env.update(extra)
        r = iso.run("send", target, "a message", env=env, timeout=20)
        assert r.returncode != 0, label  # non-zero (C8.3)
        assert r.stderr.strip(), f"{label}: stderr must carry the error"
        assert "Traceback" not in r.stderr
        # STDOUT MUST BE EMPTY — the bridge clips stderr to USER; stdout garbage
        # would be forwarded to Telegram
        assert r.stdout == "", f"{label}: stdout must be empty, got {r.stdout!r}"


# ── C8 (2) — positional arg-order: flag BEFORE positionals (bridge's shape) ──
def test_cmp_10_arg_order_and_high_never_interrupts(iso):
    # both call shapes parse to (name, msg)
    plain = _spawn(iso, "plain")
    iso.wait_ready(plain)
    wait_for(lambda: "Renamed to:" in iso.pane_text(plain), desc="titler")
    uuid = iso.read_mapping(plain)["uuid"]
    r = iso.run("send", plain, "hello there", env=FAST, check=0, timeout=30)
    assert r.stdout == ""  # success also stdout-silent
    wait_for(lambda: _received(iso, uuid, "hello there"), desc="plain delivered")

    # --high BEFORE the positionals is parsed as the flag: a busy target gets the text
    # mid-turn and its turn is not interrupted (SND-12)
    busy = _spawn(iso, "busy", BUSY_SECONDS="4", DUMMY_PASTE_QUEUES="1")
    wait_for(lambda: "esc to interrupt" in iso.pane_text(busy), desc="busy")
    buuid = iso.read_mapping(busy)["uuid"]
    r2 = iso.run(
        "send",
        "--high",
        busy,
        "urgent now",
        env={**FAST, "CCT_SEND_SETTLE_TIMEOUT": "10", "CCT_SEND_VERIFY_TIMEOUT": "10"},
        timeout=30,
    )
    assert r2.returncode == 0 and r2.stdout == ""
    wait_for(lambda: _received(iso, buuid, "urgent now"), desc="high delivered")
    assert "interrupted" not in iso.pane_text(busy)


# ── C2 clarification — mapping JSON has NO 'name' field ─────────────────────
def test_cmp_10_mapping_has_no_name_field(iso):
    name = _spawn(iso, "noname")
    m = iso.read_mapping(name)  # raw JSON on disk
    assert "name" not in m, (
        "mappings must NOT carry a 'name' field — consumers "
        "derive it from the filename (C2/C4). None may be added 'helpfully'."
    )
    # filename IS the identity (tmux_name mirrors it, but 'name' is forbidden)
    assert m["tmux_name"] == name
    assert os.path.basename(iso.mapping_path(name)) == name + ".json"


def _received(iso, uuid, payload):
    return any(
        x["text"].endswith(payload)
        for x in iso.dummy_received(uuid)
        if not x["text"].startswith("/rename ")
    )
