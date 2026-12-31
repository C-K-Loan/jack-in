"""Structure of etc/org-agent/Containerfile: the P1 cell tools sit in one contiguous apt layer."""

from __future__ import annotations

import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CF = os.path.join(ROOT, "etc/org-agent/Containerfile")
TOOLS = {
    "python3",
    "python3-pip",
    "python3-venv",
    "jq",
    "p7zip-full",
    "p7zip-rar",
    "unzip",
    "zip",
    "file",
    "ffmpeg",
    "mediainfo",
}


def _instructions():
    lines = [ln for ln in open(CF) if not ln.startswith("#")]
    text = "".join(lines)
    return [re.sub(r"\\\n\s*", " ", i) for i in re.split(r"\n(?=[A-Z]+ )", text) if i.strip()]


def _tools_layer():
    hits = [i for i in _instructions() if i.startswith("RUN") and "p7zip-rar" in i]
    assert len(hits) == 1
    return hits[0]


def test_tools_in_one_apt_layer_without_recommends():
    run = _tools_layer()
    assert run.count("apt-get install") == 1 and "--no-install-recommends" in run
    got = set(run.split("--no-install-recommends", 1)[1].split("&&", 1)[0].split())
    assert got >= TOOLS
    assert "pip install" not in run
    assert run.rstrip().endswith("rm -rf /var/lib/apt/lists/*")


def test_non_free_enabled_only_inside_that_layer_and_switched_off():
    run = _tools_layer()
    on = run.index("Components: main non-free/")
    off = run.rindex("s/^Components: main non-free$/Components: main/")
    assert on < run.index("apt-get update") < run.index("apt-get install") < off
    others = [i for i in _instructions() if i.startswith("RUN") and i != run]
    assert not any("non-free" in i for i in others)


def test_tools_block_is_contiguous_before_the_env():
    ins = _instructions()
    i = ins.index(_tools_layer())
    # only the browser block and the runtime package-manager config (S9) sit before the env
    j = next(n for n, x in enumerate(ins) if x.startswith("RUN") and "90cct-proxy" in x)
    assert ins[i + 1].startswith("ARG CCT_BROWSER") and "chromium-headless-shell" in ins[j - 1]
    assert all(x.startswith(("ARG", "COPY", "RUN chmod")) for x in ins[i + 1 : j])
    assert ins[j + 1].startswith("ENV HOME=/state")
    assert "npm install -g" in ins[i - 1]


def test_base_image_is_pinned_by_digest():
    froms = [i.strip() for i in _instructions() if i.startswith("FROM")]
    assert len(froms) == 1
    assert re.fullmatch(r"FROM \S+:\S+@sha256:[0-9a-f]{64}", froms[0])
