"""A call host that `etc/calls/migrate-to-user.sh` has not reached yet.

There the calls run as a user of their own. What the plugin does differently until the migration:
- the audio service holds the kill switch with a file of its own, HELD, which only root and the
  user of the calls can remove. cct says so and never removes it;
- the dash's user cannot look at the app's display. It asks with a file, and a unit of the user of
  the calls runs the press helper's `check` (check.py);
- the app's shell is only the dash's, so `id -un` in a call gives the dash's user (smoke.py).

The sign is who owns the two folders of the sockets. They lie in a folder of root, so no agent can
change it, and the migration gives both to one user. It is looked at every time: the dash runs on
while root migrates.
"""

from __future__ import annotations

import os
import pwd
import stat

HOST = "/run/cct-call/host"  # the audio service's folder
DASH = "/run/cct-call/dash"  # the dash's folder
HELD = "/var/lib/cct-call/held/off"
RELEASE = f"rm {HELD}"  # for root


def _owners() -> tuple[int, int] | None:
    """The owners of HOST and DASH, None when one is missing or no real folder."""
    try:
        both = os.lstat(HOST), os.lstat(DASH)
    except OSError:
        return None
    if not all(stat.S_ISDIR(one.st_mode) for one in both):
        return None
    return both[0].st_uid, both[1].st_uid


def there() -> bool:
    """Whether this computer is such a call host for sure."""
    uids = _owners()
    return uids is not None and uids[0] != uids[1]


def held() -> bool:
    """Whether HELD keeps calls off: always, but on a host that is migrated for sure."""
    if not os.path.lexists(HELD):
        return False
    uids = _owners()
    return uids is None or uids[0] != uids[1]


def dash_user() -> str:
    """The user the dash of such a host runs as, "" when it has no name or this is no such host."""
    uids = _owners()
    if uids is None or uids[0] == uids[1]:
        return ""
    try:
        return pwd.getpwuid(uids[1]).pw_name
    except KeyError:
        return ""
