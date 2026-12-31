"""Browsers run on host-b ONLY. Importing this (every browser test does, through _bootstrap / _pageerr) installs an import hook: on the machine USER works on (host-a, "user") importing playwright
exits with a clear message instead of ever launching a Chromium/WebKit here. Not a convention to be careful about: there is no way to start a browser from a dash test on this host.
CCT_DASH_ALLOW_NO_BROWSER=1 (a host opts in; default off) raises ImportError instead of exiting: a browser test then takes its "no playwright" path, a counted `skip` line, and its server-side checks still decide.
CCT_BLOCK_BROWSER=1 forces the block anywhere. The hosts that are always blocked are in cct's file of old names: a tree without the file has none, a broken file stops every browser test."""
import importlib.abc
import json
import os
import socket
import sys

def _hosts():
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "cct", "legacy-names.json"), encoding="utf-8") as fh:
            return tuple(json.load(fh)["browserless_hosts"])
    except FileNotFoundError:
        return ()


BLOCKED_HOSTS = _hosts()
MESSAGE = "browsers run on host-b only (ssh host-b): this dash test needs Playwright, which is refused on this machine"


def blocked():
    return os.environ.get("CCT_BLOCK_BROWSER") == "1" or socket.gethostname() in BLOCKED_HOSTS


class _Refuse(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name == "playwright" or name.startswith("playwright."):
            sys.stderr.write(MESSAGE + "\n")
            if os.environ.get("CCT_DASH_ALLOW_NO_BROWSER") == "1":
                raise ModuleNotFoundError(MESSAGE, name=name)
            raise SystemExit(2)
        return None


if blocked() and not any(isinstance(f, _Refuse) for f in sys.meta_path):
    sys.meta_path.insert(0, _Refuse())
