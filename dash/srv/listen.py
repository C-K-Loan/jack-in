"""Where the dashboard listens: loopback always, never 0.0.0.0.

This node's Tailscale address too only when asked (`CCT_DASH_TAILNET=1`, environment or cct
profile): the page carries the token that drives the agents, so any device on the tailnet that
can open the page could send to them.
"""

import os
from collections.abc import Callable, Mapping

from srv.profile import _profile_value


def tailnet(
    env: Mapping[str, str] | None = None, value: Callable[[str], str] = _profile_value
) -> bool:
    """True only with CCT_DASH_TAILNET=1 and no CCT_DASH_BIND (which means loopback only)."""
    env = os.environ if env is None else env
    return "CCT_DASH_BIND" not in env and value("CCT_DASH_TAILNET") == "1"
