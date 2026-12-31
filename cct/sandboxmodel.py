"""The sandbox model: which OpenAI-compatible endpoint a SANDBOX org's opencode talks to.

The rule: sandboxed agents use OpenRouter or a local GPU/CPU model, never a
Claude account. Everything is config, in `~/.cct/config`:

  CCT_SANDBOX_ORGS         org folders this applies to (space separated); empty = nothing changes
  CCT_SANDBOX_MODEL        openrouter (default) | local | off; any other word is
                           refused, and `off` counts only when the profile says it
  CCT_SANDBOX_KEY          secret NAME of the OpenRouter key (default openrouter_key)
  CCT_SANDBOX_OR_MODEL     the OpenRouter model (default qwen/qwen3.7-flash, cheap, does tool calls)
  CCT_SANDBOX_LOCAL        ip:port of the local OpenAI-compatible server (no shipped default)
  CCT_SANDBOX_LOCAL_MODEL  the model name that server answers to
  CCT_SANDBOX_FETCH        on: the org also gets the torrent-queue helper (secret + allowlist
                           entry), which the `fetch` plugin serves; without it, refused

How it reaches the box (nothing here prints or stores a key):
  * the key is a podman secret of the org user (`provision_steps`), env OPENROUTER_API_KEY
  * the endpoint is opencode's own config, handed over as OPENCODE_CONFIG_CONTENT on the exec argv
    (no file in the org's home), plus `-m <model>` when the launch named none;
  * the org's egress allowlist is exactly `allow()`: openrouter.ai:443, or the local ip:port.
"""

from __future__ import annotations

import json
import os
import shlex
from typing import TYPE_CHECKING, Any

from . import config, secretprov
from .errors import EXIT_BLOCKED, CctError

if TYPE_CHECKING:
    from .config import Config

__all__ = [
    "allow",
    "applies",
    "apply",
    "cell_applies",
    "cell_mode",
    "check_route",
    "config_json",
    "model_name",
    "provision_steps",
    "route",
    "script_steps",
    "setting_routes",
    "usage",
]

MODES = ("openrouter", "local", "off")
DEFAULT_KEY = "openrouter_key"  # a secret NAME; CCT_SANDBOX_KEY maps it in the host profile
DEFAULT_OR_MODEL = "qwen/qwen3.7-flash"
OR_ROUTE = "openrouter.ai:443"
DEFAULT_LOCAL = ""  # no shipped address: CCT_SANDBOX_LOCAL names the local model server
DEFAULT_LOCAL_MODEL = "sandbox-qwen2.5-1.5b"
ETC_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "etc", "org-agent"
)
CONF = "OPENCODE_CONFIG_CONTENT"
# the cell's OWN home (the container's state dir, `containerrunner.STATE`): opencode looks for
# skills and instruction files under HOME and XDG_*, so pinning them here keeps every host skill
# and instruction file (the host's ~/.claude/skills, ~/.config/opencode, ~/.agents, ...) out of the
# model's system prompt. Belt and braces: opencode's own switch for the Claude Code files is on.
CELL_HOME = "/state"
CELL_ENV = (
    f"HOME={CELL_HOME}",
    f"XDG_CONFIG_HOME={CELL_HOME}/.config",
    f"XDG_DATA_HOME={CELL_HOME}/.local/share",
    "OPENCODE_DISABLE_CLAUDE_CODE=1",
)


def _get(cfg: Config, key: str, default: str) -> str:
    return (cfg.env.get(key) or "").strip() or default


def mode(cfg: Config) -> str:
    """One of `MODES`; REFUSES any other word, and an `off` the profile does not say.

    The word also decides isolation: `off` takes the box from every org isolated only through
    `CCT_SANDBOX_ORGS`. So a typo is never read as `off`, and a caller cannot say it for the host.
    """
    raw = _get(cfg, "CCT_SANDBOX_MODEL", "openrouter")
    word = raw.lower()
    if word not in MODES:
        raise CctError(
            f"cct: CCT_SANDBOX_MODEL={raw!r} is not a sandbox model mode. Refusing: read as `off`"
            f" it would start sandboxed agents on the host. Use one of: {', '.join(MODES)}",
            EXIT_BLOCKED,
        )
    if word == "off" and not _profile_says_off(cfg):
        raise CctError(
            "cct: CCT_SANDBOX_MODEL=off comes from the environment, not from the profile."
            " Refusing: a caller cannot switch the sandbox off. Unset it, or the human puts"
            " `CCT_SANDBOX_MODEL=off` in ~/.cct/config",
            EXIT_BLOCKED,
        )
    return word


def _profile_says_off(cfg: Config) -> bool:
    path = cfg.process_env.get("CCT_PROFILE") or os.path.join(cfg.home, ".cct", "config")
    said = config._load_profile(path)  # noqa: SLF001 -- the literal profile, without the environment
    return said.get("CCT_SANDBOX_MODEL", "").strip().lower() == "off"


def applies(cfg: Config, org: str) -> bool:
    """True when `org` (a folder name or slug, any case) is a sandbox org and a mode is on."""
    orgs = (cfg.env.get("CCT_SANDBOX_ORGS") or "").casefold().split()
    return bool(org) and org.casefold() in orgs and mode(cfg) != "off"


def fetch_on(cfg: Config) -> bool:
    """Whether settings ASK for the torrent helper; serving it is the `fetch` plugin's."""
    return (cfg.env.get("CCT_SANDBOX_FETCH") or "").strip().lower() == "on"


def _fetch(cfg: Config) -> Any:
    """The `fetch` plugin's service; refuses (never drops the secret or route) without it."""
    from . import plugins

    return plugins.require(cfg, "fetch", "a sandbox cell with fetch on")


def _cell(cfg: Config, org: str, fleet: str) -> dict[str, Any]:
    """The resolved isolation setting (`cct/isolation.py`) of the org's / fleet's cell."""
    from . import isolation

    return isolation.effective_sandbox(cfg, org, fleet)


def cell_mode(cfg: Config, org: str, fleet: str = "") -> str:
    """The model mode of the cell this launch belongs to; `off` when it is not isolated."""
    eff = _cell(cfg, org, fleet)
    return eff["model"] if eff["state"] == "on" and eff["model"] in MODES else "off"


def cell_applies(cfg: Config, org: str, fleet: str = "") -> bool:
    """True when an isolated cell (org, or the fleet's own) runs a sandbox model."""
    return cell_mode(cfg, org, fleet) != "off"


def is_cell_agent(cfg: Config, mapping: dict[str, Any] | None) -> bool:
    """True when this session (its mapping row) runs inside a sandbox-model cell.

    ONE predicate for "a sandboxed cell agent": the spawn path asks `cell_applies` for the org and
    fleet it is launching into, and every automated message (harness nudges, the reaper's ask,
    heartbeats) asks it here for an existing session, so the two cannot drift. A cell agent
    cannot reach host paths such as `~/Agent/cct`, so a nudge that names them only confuses it.
    """
    from . import orgs

    fleet = str((mapping or {}).get("fleet") or "")
    org = orgs.org_of_fleet(cfg, fleet) if fleet else None
    return bool(org) and cell_applies(cfg, str(org), fleet)


def route(key: str, raw: str) -> str:
    """The address setting `key` names, as ONE plain `host:port`; anything else is refused.

    The value ends up in a script the operator runs with sudo and in the cell's own config, and
    any agent of this user can edit the profile it comes from.
    """
    from .egressbroker import parse_allow

    try:
        host, port = parse_allow(raw)
    except CctError:
        host, port = "*", 0
    if "*" in host or raw.split() != [raw]:
        raise CctError(f"cct sandbox-model: {key}={raw!r} is not one host:port", EXIT_BLOCKED)
    return f"{host}:{port}"


def _cell_route(cfg: Config, org: str, fleet: str) -> list[tuple[str, str]]:
    """The cell's model route, unless every part of it is stored by the human or shipped.

    A cell whose isolation row names no `model` follows `CCT_SANDBOX_MODEL` (or its absence), so
    even a shipped address is then the setting's choice.
    """
    m = cell_mode(cfg, org, fleet)
    out = _model_route(cfg, m)
    if out or m == "off" or _cell(cfg, org, fleet)["from"]["model"] != "default":
        return out
    addr = {"openrouter": OR_ROUTE}.get(m, "")
    return [("CCT_SANDBOX_MODEL", addr)] if addr else []


def _model_route(cfg: Config, m: str) -> list[tuple[str, str]]:
    """The route of mode `m` when a setting names its address."""
    key, addr = "", ""
    if m == "local":
        key, addr = "CCT_SANDBOX_LOCAL", _get(cfg, "CCT_SANDBOX_LOCAL", DEFAULT_LOCAL)
    return [(key, route(key, addr))] if addr else []


def setting_routes(cfg: Config, org: str, fleet: str = "") -> list[tuple[str, str]]:
    """The `(setting, host:port)` pairs a cell's routes take from agent-writable settings.

    A shipped address is not one when the human stored the cell's `model` (`_cell_route`).
    """
    out = _cell_route(cfg, org, fleet)
    if _cell(cfg, org, fleet)["fetch"]:
        key = "CCT_SANDBOX_FETCH_ADDR"
        out += [(key, route(key, a)) for a in _fetch(cfg).allow(cfg)]
    return out


def _unapproved(
    cfg: Config, org: str, fleet: str, routes: list[tuple[str, str]]
) -> list[tuple[str, str]]:
    """The `routes` on neither list only the human widens: the `net` row, the isolation `allow=`."""
    from . import egressbroker

    row = egressbroker.effective(cfg, org, fleet)["allow"]
    own = [a.lower() for a in _cell(cfg, org, fleet)["allow"]]
    return [(k, a) for k, a in routes if a not in own and not egressbroker.listed(row, a)]


def check_route(cfg: Config, org: str, fleet: str = "") -> None:
    """REFUSE a launch whose model address comes from a setting the human never approved.

    `net` none is let through: nothing leaves such a cell, whatever the setting says.
    """
    from . import egressbroker, isolation

    cell = isolation.cell_fleet(cfg, org, fleet)
    if egressbroker.effective(cfg, org, cell)["mode"] == "none":
        return
    new = _unapproved(cfg, org, cell, _cell_route(cfg, org, fleet))
    if new:
        key, addr = new[0]
        where = f"{org} --fleet {cell}" if cell else org
        raise CctError(
            f"cct: {key} points the cell of {where} at {addr}, which is not on its egress"
            f" allowlist. Refusing to launch. Undo the edit, or the human adds the address with"
            f" `cct org set-net {where} ... allow=...` (allow= replaces the list: see"
            f" `cct org net {where}`)."
            + (
                f" Or the human stores the model: `cct org set-isolation {where} model=...`."
                if key == "CCT_SANDBOX_MODEL"
                else ""
            ),
            EXIT_BLOCKED,
        )


def allow(cfg: Config, org: str = "", fleet: str = "") -> list[str]:
    """The egress allowlist entries a sandbox org needs, and nothing more.

    With `org`, it is the CELL's: its own model, its own `fetch` field (no fetch, no proxy
    address) and the extra `allow` entries its isolation setting names.
    """
    eff = _cell(cfg, org, fleet) if org else None
    m = cell_mode(cfg, org, fleet) if eff else mode(cfg)
    fetch = bool(eff["fetch"]) if eff else fetch_on(cfg)
    out = []
    if m == "openrouter":
        out.append(OR_ROUTE)
    elif m == "local":
        # unset: no route is allowlisted (fail closed, never a shipped IP)
        out += [a for _key, a in _model_route(cfg, m)]
    if fetch:
        out += [route("CCT_SANDBOX_FETCH_ADDR", a) for a in _fetch(cfg).allow(cfg)]
    if eff:  # a cell's extra entries come last
        out += [a for a in eff["allow"] if a not in out]
    return out


def model_name(cfg: Config, m: str = "") -> str:
    """The opencode `-m` value for the mode (provider/model); `m` = a cell's own mode."""
    if (m or mode(cfg)) == "local":
        return "sandbox/" + _get(cfg, "CCT_SANDBOX_LOCAL_MODEL", DEFAULT_LOCAL_MODEL)
    return "openrouter/" + _get(cfg, "CCT_SANDBOX_OR_MODEL", DEFAULT_OR_MODEL)


def config_json(cfg: Config, m: str = "", extra: dict[str, Any] | None = None) -> str:
    """Opencode's config for the mode, as one JSON line. No secret in it (the key is env).

    `extra` adds whole top-level blocks (`mcp` for a cell with a browser).
    """
    conf: dict[str, Any] = {
        "$schema": "https://opencode.ai/config.json",
        "autoupdate": False,
        "share": "disabled",
        # no dialog ever: a path outside the project just fails (a cell cannot answer one, and an
        # unanswered "Access external directory" ask hangs the agent). The other permissions keep
        # opencode's own defaults.
        "permission": {"external_directory": "deny"},
    }
    if (m or mode(cfg)) == "local":
        addr = _get(cfg, "CCT_SANDBOX_LOCAL", DEFAULT_LOCAL)
        if not addr:
            raise CctError(
                "cct sandbox-model: mode 'local' needs CCT_SANDBOX_LOCAL set (ip:port of the"
                " local model server) — no address is shipped as a default",
                1,
            )
        addr = route("CCT_SANDBOX_LOCAL", addr)
        name = _get(cfg, "CCT_SANDBOX_LOCAL_MODEL", DEFAULT_LOCAL_MODEL)
        conf["provider"] = {
            "sandbox": {
                "npm": "@ai-sdk/openai-compatible",
                "name": "sandbox",
                "options": {"baseURL": f"http://{addr}/v1", "apiKey": "local"},
                "models": {name: {"name": name, "limit": {"context": 32768, "output": 2048}}},
            }
        }
    else:
        name = _get(cfg, "CCT_SANDBOX_OR_MODEL", DEFAULT_OR_MODEL)
        conf["provider"] = {"openrouter": {"models": {name: {"name": name}}}}
    conf.update(extra or {})
    return json.dumps(conf, separators=(",", ":"), sort_keys=True)


def apply(cfg: Config, argv: list[str], org: str, fleet: str = "") -> list[str]:
    """`argv` for a sandbox cell's opencode: the endpoint config on the exec argv, a default model.

    Anything that is not opencode, or a launch outside an isolated cell, comes back untouched.
    The exec pins HOME and XDG_* to the cell's own home (`CELL_ENV`).
    """
    m = cell_mode(cfg, org, fleet)
    if m == "off" or os.path.basename(argv[0]) != "opencode":
        return argv
    rest = list(argv[1:])
    if not any(a in ("-m", "--model") or a.startswith("--model=") for a in rest):
        rest = ["-m", model_name(cfg, m), *rest]
    from . import cellbrowser

    cell = _cell(cfg, org, fleet)
    extra = {"mcp": cellbrowser.mcp_entry(cell)} if cell["browser"] != "off" else None
    return ["env", f"{CONF}={config_json(cfg, m, extra)}", *CELL_ENV, argv[0], *rest]


def script_steps(org: str, fleet: str = "") -> list[str]:
    """The printed commands that review and run `provision-runner --script` for a cell.

    The script calls sudo, so nothing but root may change it between the review and the run: it
    goes into a fresh directory only root can write. A fixed /tmp name could be pre-created or
    rewritten by any process of this user. The operator runs it (it reads their secret store).
    """
    cell = f"{org} --fleet {fleet}" if fleet else org
    f = '"${d:?}/provision.sh"'  # an empty $d (the mktemp failed) stops the line
    return [
        'd=$(sudo mktemp -d /run/cct-provision.XXXXXXXX) && sudo chmod 0755 "$d"',
        f"cct org provision-runner {cell} --script | sudo install -m 0644 /dev/stdin {f}",
        f"less {f} && sh {f}  # HUMAN: review, then run once as yourself (it calls sudo)",
    ]


def _fetch_addr_step(user: str, pod: str, addr: str, new: list[tuple[str, str]]) -> tuple[str, str]:
    """The `fetch_addr` podman secret: the address `cct-fetch` sends the token to, in the box.

    A fetch cell does not start without it. The address is a setting any agent can edit, so one
    the human never approved is printed as a comment, like the `set-net` line.
    """
    title = f"store the proxy address fetch_addr for {user}"
    if not addr:
        return title, (
            "# no CCT_SANDBOX_FETCH_ADDR: the cell will not start until the podman secret"
            " fetch_addr is there"
        )
    line = (
        f"{pod} rm fetch_addr 2>/dev/null || true; "
        f"printf %s {shlex.quote(addr)} | {pod} create fetch_addr -"
    )
    why = [
        f"{a} comes from {k}, a setting any agent can edit"
        for k, a in new
        if k == "CCT_SANDBOX_FETCH_ADDR"
    ]
    if why:
        title += " (NOT run here: check the address, then run it by hand)"
        line = "\n".join(f"# {x}" for x in [*why, line])
    return title, line


def provision_steps(cfg: Config, org: str, user: str, fleet: str = "") -> list[tuple[str, str]]:
    """Extra `provision-runner` steps for a sandbox cell: its secrets and its egress allowlist.

    `fleet` names a fleet's own cell (its own user, so its own podman secrets). The cell's
    `fetch` field decides the `torrent_token`: with fetch off the secret is REMOVED (and the
    proxy address is not on the allowlist), so no fetch means no secret and no route.
    """
    m = cell_mode(cfg, org, fleet)
    if m == "off":
        return []
    fetch = bool(_cell(cfg, org, fleet)["fetch"])
    cell = f"{org} --fleet {fleet}" if fleet else org
    pod = f"sudo -u {user} env XDG_RUNTIME_DIR=/run/user/$(id -u {user}) podman secret"
    steps = []
    secrets = []
    if m == "openrouter":
        secrets.append(("openrouter_key", _get(cfg, "CCT_SANDBOX_KEY", DEFAULT_KEY)))
    if fetch:
        secrets.append(_fetch(cfg).secret(cfg))
    else:
        steps.append(
            (
                f"no fetch for {user}: remove its torrent_token secret if one is there",
                f"{pod} rm torrent_token 2>/dev/null || true",
            )
        )
    for sname, source in secrets:
        steps.append(
            (
                f"store the sandbox secret {sname} for {user} (the value never prints)",
                # fetch FIRST and refuse an empty value: sh has no pipefail, so a failed
                # secret read in a pipe would otherwise store an empty secret (Fable SHOULD 5);
                # the value stays in a shell variable and a builtin printf, never an argv
                f"v=$({secretprov.shell_get(source, cfg.env)} | tr -d '\\r\\n'); "
                f'[ -n "$v" ] || {{ echo "cct: {secretprov.missing(source)}:'
                f' not storing an empty {sname}" >&2; exit 1; }}; '
                f"{pod} rm {sname} 2>/dev/null || true; "
                f'printf %s "$v" | {pod} create {sname} -; unset v',
            )
        )
    new = _unapproved(cfg, org, fleet, setting_routes(cfg, org, fleet))
    if fetch:
        steps.append(_fetch_addr_step(user, pod, _fetch(cfg).address(cfg), new))
    # the broker's managed unit: only PRINTED (shell comments: running this script never installs
    # it); the human installs it with the explicit commands
    steps.append(
        (
            f"the supervised egress broker of {cell}: review, then install by hand (not run here)",
            f"# cct org egress-unit {cell} print\n"
            f"# cct org egress-unit {cell} install\n"
            f"# cct org egress-unit {cell} enable",
        )
    )
    # allow() holds the configured entries only: an unset local model or fetch proxy address
    # allowlists nothing (fail closed), it never falls back to a shipped address
    title = f"the egress allowlist of {cell}: exactly the sandbox model" + (
        " and the torrent proxy" if fetch else ""
    )
    hosts = shlex.quote(",".join(allow(cfg, org, fleet)))
    line = f"cct org set-net {cell} allowlist allow={hosts}"
    if new:  # running the whole script must not approve an address an agent may have planted
        title += " (NOT run here: check the addresses, then run it by hand)"
        why = [f"{a} comes from {k}, a setting any agent can edit" for k, a in new]
        line = "\n".join(f"# {x}" for x in [*why, *line.splitlines()])
    steps.append((title, line))
    return steps


def usage(cfg: Config, *, opener: Any = None) -> dict[str, Any]:
    """The OpenRouter key's own budget (usage, limit, limit_remaining in USD); never the key."""
    key_name = _get(cfg, "CCT_SANDBOX_KEY", DEFAULT_KEY)
    try:
        key = secretprov.read(key_name, cfg.env)
    except secretprov.SecretError as exc:
        raise CctError(f"cct sandbox-model: {exc}", 1) from None
    import urllib.request  # lazy: only this usage probe talks http, a launch must not import it

    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/key",
        headers={"Authorization": "Bearer " + key},
    )
    try:
        with (opener or urllib.request.urlopen)(req, timeout=20) as r:
            data = json.load(r).get("data", {})
    except (OSError, ValueError) as e:
        raise CctError(
            f"cct sandbox-model: OpenRouter did not answer ({type(e).__name__})", 1
        ) from None
    return {k: data.get(k) for k in ("usage", "limit", "limit_remaining")}
