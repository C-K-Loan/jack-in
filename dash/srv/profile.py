"""srv.profile: the cct profile lookup, dash refactor slice S5.

Moved verbatim out of app.py, which re-exports the name (so `app._profile_value` patches reach it through the facade).
It sits in its own module because both the remote pull (srv.remote) and app.py need it.
"""

import os
import re


def _profile_value(key: str) -> str:
    """`key` from the environment, else the last `KEY=VALUE` line of the cct profile
    (`CCT_PROFILE` or ~/.cct/config). The dash imports nothing from cct, so it reads the file."""
    v = (os.environ.get(key) or "").strip()
    if v:
        return v
    try:
        with open(os.environ.get("CCT_PROFILE") or os.path.expanduser("~/.cct/config"), encoding="utf-8") as fh:
            for ln in fh:
                m = re.match(rf"\s*(?:export\s+)?{re.escape(key)}=(.*)$", ln)
                if m:
                    v = m.group(1).strip().strip("\"'")
    except OSError:
        # silence is right: no profile file means the default
        pass
    return v


LOOPBACK_HOST = "127.0.0.1:" + (os.environ.get("CCT_DASH_PORT") or "8765")


def public_host() -> str:
    """The name clients reach this dash by (`CCT_PUBLIC_HOST`, env or profile): a bare host or host:port, any scheme and
    trailing slash dropped. Unset = loopback only (127.0.0.1:<dash port>), so nothing ships a private domain."""
    v = _profile_value("CCT_PUBLIC_HOST")
    v = re.sub(r"^[a-z][a-z0-9+.-]*://", "", v, flags=re.I).strip().strip("/")
    return v or LOOPBACK_HOST


def public_base() -> str:
    """`https://<public host>`, or `http://127.0.0.1:<port>` when no public host is configured."""
    h = public_host()
    return "http://" + h if h == LOOPBACK_HOST else "https://" + h
