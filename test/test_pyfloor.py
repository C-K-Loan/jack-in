"""The Python floor is 3.10 and every place that states it agrees (no tomllib: it is 3.11+)."""

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_pyfloor_01_pyproject_ruff_and_launcher_name_the_same_floor():
    text = (ROOT / "pyproject.toml").read_text()
    assert re.search(r'^requires-python = ">=3\.10"$', text, re.MULTILINE)
    assert re.search(r'^target-version = "py310"$', text, re.MULTILINE)
    assert re.search(r'^python_version = "3\.10"$', text, re.MULTILINE)
    assert '"3.9"' not in (ROOT / ".github/workflows/ci.yml").read_text()


def test_pyfloor_02_launcher_refuses_python_39_and_accepts_310():
    guard = (ROOT / "bin" / "cct").read_text().split("_here = ")[0]
    code = "import sys\nsys.version_info = ({v}, 0, 0)\n" + guard.replace(
        "from __future__ import annotations", ""
    )

    def run(v: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-c", code.format(v=v)], capture_output=True, text=True, check=False
        )

    old = run("3, 9")
    assert old.returncode == 1 and "python >= 3.10 required" in old.stderr
    assert run("3, 10").returncode == 0
