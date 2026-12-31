"""The PLG-01 test fixture plugin: a real, tiny plugin driven by test/test_plg.py.

Copied by the tests into an allowlisted plugins dir (never loaded from here — this
tree is not on the loader's allowlist). In-process, a test reads module.SEEN; a
subprocess (iso.run) has no test to read it, so every event is ALSO appended as a
JSON line to $CCT_DIR/plugin-events.jsonl.
"""

from __future__ import annotations

import json
import os

from cct.commands import Command

PLUGIN = {
    "name": "plugindemo",
    "version": "1",
    "cli": True,
    "verbs": ["plugdemo"],
    "keys": [
        (
            "CCT_PLUGIN_PLUGINDEMO_GREETING",
            "profile",
            "the fixture plugin's key (test/fixtures/plugindemo)",
        )
    ],
    "hooks": ["spawn", "send"],
}

SEEN: list[dict] = []


def _record(event):
    def fn(**ctx):
        SEEN.append({"event": event, "ctx": ctx})
        cct_dir = os.environ.get("CCT_DIR")
        if cct_dir:  # a subprocess run: SEEN lives in a process the test cannot read
            with open(os.path.join(cct_dir, "plugin-events.jsonl"), "a") as fh:
                fh.write(json.dumps({"event": event, "ctx": ctx}) + "\n")

    return fn


def register(api):
    api.add_keys(PLUGIN["keys"])
    api.add_hook("spawn", _record("spawn"))
    api.add_hook("send", _record("send"))
    api.add_command(
        Command("plugdemo", "PLUGINS", "", "test fixture verb (drives the loader tests)"),
        _cmd,
    )


def _cmd(cfg, argv):
    print("plugdemo handled")
    return 0
