"""What THIS HOST says about isolation, whatever the caller's environment says.

Precedence is env > profile (CFG-05), so a caller can point any lookup elsewhere: `CCT_DB=off`,
`CCT_DB_STORES`, `CCT_DB_DIR`, `CCT_DIR`, `CCT_PROFILE`, `HOME`. That is fine for an agent's own
knobs and wrong for a protection. THE RULE: a setting from the caller's environment may add a
protection and never turns one off. A launch asks every view here, the host's own first
(`containerrunner.launch_view`).
"""

from __future__ import annotations

import contextlib
import dataclasses
import io
import os
import re

from . import db
from .config import _KNOWN_PROFILE_KEYS, Config, _load_profile
from .errors import EXIT_FAILED, CctError

__all__ = [
    "account_home",
    "account_view",
    "host_home",
    "own_views",
    "refuse_loose_records",
    "registries",
]

_STORES = frozenset(("orgs", "settings"))  # the two stores an isolation lookup reads
# the profile keys that say where those stores are and whether they count
_LOOKUP_KEYS = (
    "CCT_CGROUP",
    "CCT_DB",
    "CCT_DB_DIR",
    "CCT_DB_PRIMARY",
    "CCT_DB_STORES",
    "CCT_DIR",
    "CCT_ROOT",
    "CCT_SETTINGS_FILE",
)
# the profile keys that say where the records of a live agent are: only a switch asks for them
_RECORD_KEYS = ("CCT_DIR", "CCT_MAP_DIR", "CCT_PTY_DIR")
_VAR = re.compile(r"\$(?:(\w+)|\{([^}]*)\})", re.ASCII)  # what os.path.expandvars replaces


def account_home() -> str:
    """The account's own home, whatever HOME says ('' for a uid without a row or a real path)."""
    from . import secretprov  # local: only this asks it

    try:
        return os.path.realpath(secretprov.own_home())
    except KeyError:  # a container
        return ""


def host_home(cfg: Config) -> str:
    """The home whose profile configures the host these sessions live on.

    The account's own, whatever HOME says, when the sessions are kept under it.
    """
    account = account_home()
    inside = account and os.path.realpath(cfg.map_dir).startswith(account + os.sep)
    return account if inside else cfg.home


def _expand(value: str, home: str) -> str:
    """`value` with `~` and `$HOME` as `home`; any other `$NAME` stays as written."""
    value = _VAR.sub(lambda m: home if (m[1] or m[2]) == "HOME" else m[0], value)
    return home + value[1:] if value == "~" or value.startswith("~/") else value


def _profile(home: str) -> dict[str, str]:
    """The profile of `home`, its paths expanded with THAT home and never the caller's HOME.

    Any other variable has only the caller's word for its value, so one in a setting the lookup
    depends on is refused.
    """
    path = os.path.join(home, ".cct", "config")
    said = {k: _expand(v, home) for k, v in _load_profile(path).items()}
    loose = [k for k in _LOOKUP_KEYS if _VAR.search(said.get(k, ""))]
    if loose:
        raise CctError(
            f"cct: {path}: {', '.join(loose)} uses a variable of the caller's environment, so it"
            " cannot say where this host keeps its org registry: refusing to start an agent that"
            " might run unconfined. Write the path out (`~` and `$HOME` are fine).",
            EXIT_FAILED,
        )
    return said


def _host_env(cfg: Config, home: str, said: dict[str, str]) -> dict[str, str]:
    """The caller's environment without its cct settings, except those that cannot loosen.

    Kept: the test hooks (a test never reaches a real container), the container flag when it is
    ON, more sandbox orgs, and what a cell needs to start where the profile is silent
    (`CCT_PLUGINS`, the model route, which `sandboxmodel.check_route` judges by itself).
    """
    from . import sandboxmodel

    env = {
        k: v
        for k, v in cfg.process_env.items()
        if not k.startswith("CCT_")
        or k.startswith("CCT_TEST_")
        or (k not in said and (k == "CCT_PLUGINS" or k.startswith("CCT_SANDBOX_")))
    }
    env["HOME"] = home
    env.pop("CCT_SANDBOX_FETCH", None)
    if sandboxmodel.mode(cfg) == "off":  # it would switch every sandbox org off
        env.pop("CCT_SANDBOX_MODEL", None)
    # as `_profile` expanded them: the readers would expand the raw text with the caller's HOME
    env.update({k: v for k, v in said.items() if k in _KNOWN_PROFILE_KEYS and home in v})
    if (cfg.process_env.get("CCT_RUNNER_CONTAINER") or "").strip().lower() == "on":
        env["CCT_RUNNER_CONTAINER"] = "on"
    more = f"{said.get('CCT_SANDBOX_ORGS', '')} {cfg.process_env.get('CCT_SANDBOX_ORGS', '')}"
    if more.strip():
        env["CCT_SANDBOX_ORGS"] = " ".join(dict.fromkeys(more.split()))
    return env


def _config_of(cfg: Config, home: str) -> Config:
    with contextlib.redirect_stderr(io.StringIO()):  # the caller's own load said it already
        return Config.from_env(_host_env(cfg, home, _profile(home)))


def registries(cfg: Config) -> list[Config]:
    """Every configuration that may hold this host's orgs and settings, the host's own first.

    The caller's own (last) may add to them, for a host configured by its units, but never hides
    one. Where the profile does not mention `CCT_DB`, a database that exists still counts; a
    profile that says `CCT_DB=off` is the host's own choice.
    """
    home = host_home(cfg)
    host = _config_of(cfg, home)
    found = [host]
    if "CCT_DB" not in _profile(home) and not all(db.enabled(cfg, s) for s in _STORES):
        dirs = dict.fromkeys((host.db_dir, cfg.db_dir))
        for at in (dataclasses.replace(host, db_dir=d) for d in dirs):
            primary = os.path.exists(db.primary_path(at))
            if primary or os.path.exists(db.replica_path(at)):
                role = "local" if primary else cfg.db_primary
                stores = at.db_stores | _STORES
                found.append(
                    dataclasses.replace(at, db_enabled=True, db_stores=stores, db_primary=role)
                )
    return [*found, cfg]


def own_views(cfg: Config) -> list[Config]:
    """The host's own configurations ONLY, for a decision the caller must not be able to add to.

    The account's home and profile, and the database they lead to; of the caller's environment
    nothing but PATH. Only for a uid with an account (`account_home`). Raises when the profile lets
    the caller fill in where the records are (`refuse_loose_records`).
    """
    env = {k: v for k, v in cfg.process_env.items() if k == "PATH"}
    host = _config_of(dataclasses.replace(cfg, process_env=env), account_home())
    refuse_loose_records(host)
    return registries(host)[:-1]  # the last one is `host` again, in the caller's place


def account_view(cfg: Config) -> Config | None:
    """The account's own configuration when `cfg`'s sessions are kept elsewhere, else None.

    `HOME=/tmp/x cct new --cwd ~/Agent/<org>/<project>` starts a session in a world of its own,
    but the org folder it works in is still this account's.
    """
    account = account_home()
    if not account or account == os.path.realpath(host_home(cfg)):
        return None
    return _config_of(cfg, account)


def refuse_loose_records(cfg: Config) -> None:
    """Refuse when the host's profile lets the caller fill in where a live agent's records are.

    A variable in the path has only the caller's word for its value, and a relative path starts in
    the caller's folder: records planted there would pass for the host's own. Not in `_LOOKUP_KEYS`,
    which refuse every launch: a launch does not judge by these two. Asked by a switch and by
    `own_views`.
    """
    for home in dict.fromkeys(filter(None, (host_home(cfg), account_home()))):
        said = _profile(home)
        paths = {k: os.path.expanduser(said[k]) for k in _RECORD_KEYS if k in said}  # `~user`
        loose = [k for k, v in paths.items() if _VAR.search(v) or not os.path.isabs(v)]
        if loose:
            raise CctError(
                f"cct switch: {', '.join(loose)} in {home}/.cct/config is not a full path, so the"
                " caller's environment decides which records count as this host's own. Nothing was"
                " changed. Write the path out in ~/.cct/config (`~` and `$HOME` are fine).",
                EXIT_FAILED,
            )
