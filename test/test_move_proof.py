"""A failed `cct move` leaves a source that WORKS, not just one that is listed.

Bench M25b could not prove the restored source answers. This drives a REAL agent (tmux + dummy
engine): the transport to the target is faked and refuses the spawn, everything on this side
(kill, archive, unarchive, resume) is the real code. Then a message is sent to the restored agent
and its answer is read back from the transcript; the transcript is compared against a copy taken
BEFORE the move, in a separate file.
"""

import io
import json
import shutil
import subprocess

import pytest
from conftest import wait_for
from test_cov_snd import send, spawn_ready, user_count

from cct import move as M
from cct.errors import EXIT_FAILED
from cct.resolve import World

CP = subprocess.CompletedProcess


def _fake_target(monkeypatch, *, spawn_rc, spawn_err="spawn-err"):
    def sh(cfg, host, cmd, timeout=120):
        if cmd.startswith("hostname"):
            return CP([], 0, "other-host\n/home/r", "")
        if cmd.startswith("if [ ! -e"):
            return CP([], 0, "none", "")
        if cmd.startswith("sha256sum"):
            return CP([], 0, "x" * 64 + "  f", "")
        return CP([], 0, "", "")

    def rrun(cfg, host, args, **kw):
        if args == ["--version"]:
            return CP([], 0, "cct 1.2.3\n", "")
        if "--would-accept" in args:
            return CP([], 0, "", "")
        return CP([], spawn_rc, "", spawn_err)

    monkeypatch.setattr(M, "_sh", sh)
    monkeypatch.setattr(M, "_rsync", lambda *a, **k: CP([], 0, "", ""))
    monkeypatch.setattr(M, "_sha256", lambda p: "x" * 64)
    monkeypatch.setattr(M.remote, "run", rrun)


def _records(path):
    with open(path) as fh:
        return [json.loads(ln) for ln in fh if ln.strip()]


@pytest.mark.integration
def test_move_proof_01_the_restored_source_answers_and_its_transcript_is_intact(
    iso, monkeypatch, tmp_path
):
    name, uuid = spawn_ready(iso, "mvproof")
    jf = iso.transcript_path(iso.agent_root, uuid)
    before_copy = tmp_path / "before-the-move.jsonl"  # a SEPARATE file, taken before anything
    shutil.copyfile(jf, before_copy)
    before = before_copy.read_bytes()
    _fake_target(monkeypatch, spawn_rc=3, spawn_err="target refused")
    out = io.StringIO()
    rc = M.run(iso.cfg, World(iso.cfg), [name], "host-b", apply=True, force=True,
               sleep=lambda s: None, out=out)  # fmt: skip
    assert rc == EXIT_FAILED
    text = out.getvalue()
    assert "RESTORED here" in text, text
    # restored: live again, and NOT archived (the claim was released and handed back)
    iso.wait_ready(name)
    assert iso.read_mapping(name)["uuid"] == uuid
    # it answers: one message in, the echo out
    n = user_count(iso, uuid)
    assert send(iso, name, "ping after the failed move").returncode == 0
    wait_for(lambda: user_count(iso, uuid) == n + 1, desc="the restored agent took the message")
    wait_for(
        lambda: any(
            str(r["message"]["content"]).startswith("echo:")
            and str(r["message"]["content"]).endswith("ping after the failed move")
            for r in _records(jf)
            if r.get("type") == "assistant"
        ),
        desc="the restored agent answered",
        diag=lambda: "\n".join(map(json.dumps, _records(jf)[-6:])),
    )
    # the transcript is intact: the copy from BEFORE the move is a byte prefix of the file now
    after = open(jf, "rb").read()
    assert after.startswith(before) and len(after) > len(before)
