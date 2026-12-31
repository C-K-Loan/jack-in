"""/api/chat/live never streams a private-fleet agent's pane text (at open, or after a flip)."""

import os
import subprocess
import sys
from pathlib import Path


def test_lrp_01_live_reply_refuses_private_fleets(tmp_path):
    script = Path(__file__).resolve().parents[1] / "dash" / "tests" / "test_live_reply.py"
    env = {**os.environ, "HOME": str(tmp_path)}
    result = subprocess.run(
        [sys.executable, str(script)],
        cwd=script.parent,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "private at open" in result.stdout and "private mid-stream" in result.stdout
