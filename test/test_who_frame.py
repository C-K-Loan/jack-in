"""`cct who` takes its two health checks from ONE frame per live pane, all frames in one tmux exec.

It asked tmux 3 to 7 things per live agent, each its own exec. The answers must be the ones the
separate reads give: every test here runs `who` both ways on the same real panes and compares.
"""

import io
import json
import shlex
import sys
from pathlib import Path

import pytest
from conftest import wait_for

from cct import fleet, inbound, mapping
from cct.config import Config
from cct.framed import FrameTmux
from cct.resolve import World

pytestmark = pytest.mark.skipif(
    sys.platform != "linux", reason="the engine's environ is read from /proc"
)

FLEET = "framefleet"


def _fleet(iso, monkeypatch, count):
    """`count` live panes of one fleet, each showing a bypass footer; (cfg, names, config home)."""
    home = Path(iso.state_dir, "actual-config")
    cwd = Path(iso.agent_root, "project")
    home.mkdir()
    cwd.mkdir()
    monkeypatch.setattr(inbound, "MANAGED_SETTINGS", str(Path(iso.state_dir, "managed.json")))
    script = Path(iso.state_dir, "policy-engine")
    script.write_text(
        "#!/usr/bin/env python3\nimport time\n"
        'print("❯\\n⏵⏵ bypass permissions on",flush=True)\ntime.sleep(120)\n'
    )
    script.chmod(0o755)
    cfg = Config.from_env({**iso.env, "CCT_ENGINE_CMD_CLAUDE": str(script)})
    names = [iso.name(f"frame-{i}") for i in range(count)]
    for name in names:
        uuid, _ = iso.seed_transcript(str(cwd))
        mapping.upsert(cfg, name, cwd=str(cwd), uuid=uuid, engine="claude", fleet=FLEET)
        iso.raw_session(name, cmd=shlex.join(["env", f"CLAUDE_CONFIG_DIR={home}", str(script)]))
    for name in names:
        wait_for(lambda n=name: "bypass permissions on" in iso.pane_text(n), desc="footer")
    return cfg, names, home


def _counted(cfg):
    """A real World whose tmux records every exec it makes."""
    world = World(cfg)
    real, calls = world.tmux.run, []

    def run(*args, **kw):
        calls.append(args)
        return real(*args, **kw)

    world.tmux.run = run  # type: ignore[method-assign]
    return world, calls


def _who(cfg, world):
    as_json, text = io.StringIO(), io.StringIO()
    assert fleet.who(cfg, world, FLEET, as_json=True, out=as_json) == 0
    assert fleet.who(cfg, world, FLEET, out=text) == 0
    return json.loads(as_json.getvalue()), text.getvalue()


def test_who_frame_01_same_rows_as_the_separate_reads_in_far_fewer_execs(iso, monkeypatch):
    cfg, names, home = _fleet(iso, monkeypatch, 3)
    world, calls = _counted(cfg)
    rows, text = _who(cfg, world)
    framed_calls = list(calls)
    assert sorted(r["name"] for r in rows) == sorted(names)
    for r in rows:  # the check really ran on every pane: the footer was seen, the policy is unset
        assert r["warnings"][0].startswith("WARN INBOUND POLICY:")
        assert r["inbound_policy"]["config_home"] == str(home)

    calls.clear()
    monkeypatch.setattr(fleet, "framed_world", lambda w: w)  # the separate reads, as before
    assert _who(cfg, world) == (rows, text)

    def per_who(seq):  # `_who` runs who twice (json, text)
        assert len(seq) % 2 == 0 and seq[: len(seq) // 2] == seq[len(seq) // 2 :]
        return seq[: len(seq) // 2]

    old, new = per_who([c[0] for c in calls]), per_who([c[0] for c in framed_calls])
    # before: who's own list, then per pane 1 capture (wedge) + has-session, capture, pane_dead,
    # pane_pid, pane_current_path, pane_start_command (inbound)
    assert sorted(old) == sorted(
        ["list-sessions"] + ["capture-pane"] * 6 + ["has-session"] * 3 + ["display-message"] * 12
    )
    # now: who's own list, ONE exec with every pane's frame, one session list for the three
    # has-session questions, and per pane the start command (not in the frame)
    assert new == ["list-sessions", "display-message", "list-sessions"] + ["display-message"] * 3
    frames = per_who(framed_calls)[1]
    assert [a for a in frames if a.startswith("=")] == [f"={n}:" for n in names for _ in "123"]


def test_who_frame_02_a_batch_tmux_refuses_falls_back_pane_by_pane(iso, monkeypatch):
    cfg, _names, _ = _fleet(iso, monkeypatch, 2)
    world, calls = _counted(cfg)
    want = _who(cfg, world)
    calls.clear()
    monkeypatch.setattr(type(world.tmux), "frames", lambda self, names: None)
    assert _who(cfg, world) == want
    one = [c[0] for c in calls][: len(calls) // 2]
    # no batch: who's list, each pane's own frame (wedge asks first), then the session list and
    # each pane's start command (inbound)
    assert one == [
        "list-sessions",
        *["display-message"] * 2,
        "list-sessions",
        *["display-message"] * 2,
    ]


def test_who_frame_03_a_pane_that_went_away_reads_as_it_did(iso, monkeypatch):
    cfg, names, _ = _fleet(iso, monkeypatch, 2)
    world, _calls = _counted(cfg)
    real_prefetch = FrameTmux.prefetch
    asked = []

    def prefetch(self, wanted):
        asked.append(list(wanted))
        # the pane dies after who listed it and before any frame is taken
        assert iso.tmux("kill-session", "-t", "=" + names[0]).returncode == 0
        real_prefetch(self, wanted)

    monkeypatch.setattr(FrameTmux, "prefetch", prefetch)
    as_json = io.StringIO()
    assert fleet.who(cfg, world, FLEET, as_json=True, out=as_json) == 0
    rows = {r["name"]: r for r in json.loads(as_json.getvalue())}
    assert asked == [names]
    assert "warnings" not in rows[names[0]]  # gone: no footer to see, so no finding, as before
    assert rows[names[1]]["warnings"][0].startswith("WARN INBOUND POLICY:")
