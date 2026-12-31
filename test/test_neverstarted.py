"""A never-started agent (its uuid has no transcript) is re-created fresh, never resumed.

2026-12-08: two spawns died with the tmux server before their first turn; `cct <name>` and the next
send resumed them onto the transcript-less uuid, `claude --resume` found no conversation, the pane
exited at once and every send said "died mid-send"."""

import uuid

from test_snd import spawn_ready


def test_nvs_01_a_restart_onto_a_uuid_with_no_transcript_starts_fresh_under_it(iso):
    name = iso.name("born-dead")
    ghost = str(uuid.uuid4())
    iso.raw_session(name)  # a live host for the name ...
    iso.write_mapping(name, uuid=ghost)  # ... whose conversation nobody ever wrote a transcript for
    out = iso.run("restart", name, check=0)
    iso.wait_ready(name)
    assert "never started" in out.stderr + out.stdout
    assert iso.read_mapping(name)["resume_status"] == "fresh-fallback"  # not "resumed"
    assert iso.read_mapping(name)["uuid"] == ghost  # same identity, pinned with --session-id


def test_nvs_02_a_session_with_a_transcript_is_still_resumed(iso):
    name, first = spawn_ready(iso, "alive")
    iso.run("kill", name, check=0)
    out = iso.run(name, "--detach", check=0)
    iso.wait_ready(name)
    assert "never started" not in out.stderr + out.stdout
    assert iso.read_mapping(name)["uuid"] == first  # the real conversation came back
