"""TRV-90: LIVE, opt-in: a real vibe in a throwaway org dir starts without the trust dialog.

Skipped unless `CCT_LIVE_VIBE_TRUST=1` (needs `vibe` and `tmux`; no key, no model turn), and omitted
from the coverage floor like test_live.py (pyproject omit, named in test_qa): the default gate
cannot reach its body. Run: `CCT_LIVE_VIBE_TRUST=1 python -m pytest test/test_tru_vibe_live.py`.
"""

import os
import re
import shutil
import subprocess
import time

import pytest
from test_tru import _cfg

from cct import prompts, trust
from cct.engines import ENGINES

VIBE = ENGINES["vibe"]


LIVE = os.environ.get("CCT_LIVE_VIBE_TRUST") == "1"


@pytest.mark.skipif(
    not LIVE or not shutil.which("vibe") or not shutil.which("tmux"),
    reason="CCT_LIVE_VIBE_TRUST=1 (needs vibe + tmux): starts a real vibe, no model turn, no key",
)
def test_trv_90_a_real_vibe_in_a_throwaway_org_dir_starts_without_the_dialog(tmp_path):
    """The proof the hook is WIRED: pre-trust the cwd through the spawn hook, start the real vibe
    (fake key, no network turn), and the pane reaches the composer with no trust dialog. The
    control case (no pre-trust) must show the dialog, or the test proves nothing."""
    org = tmp_path / "org-throwaway" / "agent"
    org.mkdir(parents=True)
    (org / "AGENTS.md").write_text("# test\n")
    vhome = tmp_path / "vh"
    sock = f"trv{os.getpid()}"
    env = {
        **os.environ,
        "VIBE_HOME": str(vhome),
        "MISTRAL_API_KEY": "fake-not-a-key",
        "VIBE_ENABLE_AUTO_UPDATE": "false",
        "VIBE_ENABLE_UPDATE_CHECKS": "false",
    }

    def screen(name):
        cmd = ["tmux", "-L", sock, "new-session", "-d", "-s", name, "-x", "120", "-y", "40", "-c"]
        subprocess.run([*cmd, str(org), "vibe"], env=env, check=True)
        try:
            out = prev = ""
            for _ in range(60):  # until the pane stops changing on a dialog or the composer row
                time.sleep(0.5)
                out = subprocess.run(
                    ["tmux", "-L", sock, "capture-pane", "-p", "-t", name],
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout
                done = "Trust this folder?" in out or re.search(r"^>\s*$", out, re.MULTILINE)
                if done and out == prev:
                    return out
                prev = out
            return out
        finally:
            subprocess.run(["tmux", "-L", sock, "kill-server"], check=False)

    control = screen("control")
    assert prompts.detect("vibe", control, quiet=1).kind == "trust"  # the catalog sees the real one
    cfg = _cfg(tmp_path, VIBE_HOME=str(vhome))
    assert trust.pretrust(cfg, VIBE, {}, str(org)) == "added"
    got = screen("trusted")
    assert "Trust this folder?" not in got
    assert prompts.detect("vibe", got, quiet=1) is None
    assert re.search(r"^>\s*$", got, re.MULTILINE)  # the composer is up
