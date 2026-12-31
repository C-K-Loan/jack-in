"""Dashboard device display metadata for pane attribution."""

from __future__ import annotations

import os
import re
import sys
from typing import TYPE_CHECKING

from . import legacy
from .names import slug

if TYPE_CHECKING:
    from .config import Config

DEVICE_ENV = "CCT_SEND_DEVICE"
_DEVICE = re.compile(r"[a-z0-9-]{1,20}")
_NAME_OK = re.compile(r"[a-z0-9-]{1,32}")
DEFAULT_HUMAN = "user"  # the human's label where CCT_HUMAN is unset
DEFAULT_CALL = "call-master"  # the call agent's name where CCT_CALL_NAME is unset
_SPARE_HUMAN = "human-cli"  # ... and where an older agent already holds that name (reserved)

# The human-voice front ends (P1 voice): a verified `cct mcp --profile voice` server speaks AS
# the human, tagged with where the words came from. VOICE_VIA_ENV is the marker such a server
# sets for the verbs it runs; VOICE_TOKEN_* is the credential that makes the marker mean
# anything (a plain env var would let any agent stamp itself as the human).
VOICE_VIA_ENV = "CCT_VOICE_VIA"
VOICE_TOKEN_ENV = "CCT_VOICE_TOKEN"  # noqa: S105 -- an env NAME, never a value
VOICE_TOKEN_NAME = "cct/voice_mcp_token"  # noqa: S105 -- a secret NAME, never a value
# (CCT_VOICE_TOKEN_NAME in the account's own ~/.cct/config can pin another)
VOICE_VIA_RE = re.compile(r"[a-z0-9-]{1,20}")


def _own(key: str) -> str:
    """A setting from the ACCOUNT's own `~/.cct/config`, never from the caller's environment.

    Who the human is decides what the privacy filter shows and whose words a message is, so the
    process that asks must not choose the answer. Read again only when the file changes: the
    privacy filter asks once per row.
    """
    from . import secretprov

    try:
        path = os.path.join(secretprov.own_home(), ".cct", "config")
        st = os.stat(path)
    except (KeyError, OSError):  # no account entry, no config: nothing is set
        return ""
    stamp = (path, st.st_ino, st.st_mtime_ns, st.st_size)
    if stamp not in _OWN:
        _OWN.clear()
        _OWN[stamp] = secretprov.own_env()
    return _OWN[stamp].get(key, "").strip()


_OWN: dict[tuple[str, int, int, int], dict[str, str]] = {}


def human_name(cfg: Config | None) -> str:
    """The human's own origin label: CCT_HUMAN of the account's own config, else `user`.

    A value that is not a plain lowercase name, or that is already a session's name, would make
    an agent "the human" at every site that trusts this label: the default stands in, with one
    warning. The default is not used either where an agent from before its reservation holds it.
    """
    map_dir = getattr(cfg, "map_dir", "")

    def taken(name: str) -> bool:
        return bool(map_dir) and os.path.exists(os.path.join(map_dir, name + ".json"))

    want = _own("CCT_HUMAN")
    # an old label is reserved for longer than any session here lives
    if _NAME_OK.fullmatch(want) and (want in legacy.names("human_labels") or not taken(want)):
        return want
    default = _SPARE_HUMAN if taken(DEFAULT_HUMAN) else DEFAULT_HUMAN
    if want and want not in _WARNED:
        _WARNED.add(want)
        print(
            f"cct: CCT_HUMAN={want!r} is not a usable human name; using {default!r}",
            file=sys.stderr,
        )
    return default


_WARNED: set[str] = set()


def human_cli(cfg: Config) -> str:
    """Who a person at a bare shell signs as: the checked label, `human-cli` when none is set."""
    return human_name(cfg) if _own("CCT_HUMAN") else "human-cli"


def labels_of(human: str) -> frozenset[str]:
    """`human` and the old labels this installation still reads (old rows and archives).

    The default label is in it only where it IS the label: `user@<peer>` from a machine that does
    not reserve the name yet must not be this host's human.
    """
    return frozenset((human, *legacy.names("human_labels")))


def human_labels(cfg: Config | None) -> frozenset[str]:
    """Every bus label that is this host's human; LegacyError when the old ones are unreadable."""
    return labels_of(human_name(cfg))


def label_pattern(human: str) -> str:
    """The same labels as one regex group."""
    return "(?:" + "|".join(re.escape(n) for n in sorted(labels_of(human))) + ")"


def _label_res(human: str) -> tuple[re.Pattern[str], re.Pattern[str]]:
    """(old `<n>@<host> via <device>`, new `<n>@<device>`); `<n>` is a label of the human only."""
    who = label_pattern(human)
    return (
        re.compile(rf"({who}@[A-Za-z0-9._-]{{1,253}}) via [a-z0-9-]{{1,20}}"),  # the OLD label
        re.compile(rf"{who}@[a-z0-9-]{{1,20}}"),  # the label now; the dashboard host is not shown
    )


def is_pane_sender(value: str, sender: str, human: str = DEFAULT_HUMAN) -> bool:
    """Check a label against the actual sender before using it in a pane.

    Both forms are accepted (old `<human>@<host> via <device>`, new `<human>@<device>`). Either way
    the label must name the human and the actual SENDER must be the human's own origin: the
    string never makes anyone human, and an agent-shaped label (`cct-master@iphone`) is refused.
    """
    names = labels_of(human)
    old, new = _label_res(human)
    match = old.fullmatch(value)
    if match:
        return sender in names or sender == match[1]
    return bool(new.fullmatch(value)) and sender.partition("@")[0] in names


def send_device(cfg: Config, sender: str) -> str:
    """Only the human's own origin may carry a device, even on a relay."""
    value = cfg.env.get(DEVICE_ENV, "")
    return (
        value if sender.partition("@")[0] in human_labels(cfg) and _DEVICE.fullmatch(value) else ""
    )


def pane_sender(cfg: Config, sender: str) -> str:
    """Add the display suffix after identity and provenance have been resolved."""
    device = send_device(cfg, sender)
    if not device:
        return sender
    label = f"{human_name(cfg)}@{device}"
    return label if is_pane_sender(label, sender, human_name(cfg)) else sender


def human_display(cfg: Config | None) -> str:
    """How the human is NAMED in messages: CCT_HUMAN_NAME, else the bus label.

    A display name that is a session's name is not used: it would make that agent the human.
    """
    want = _own("CCT_HUMAN_NAME")
    map_dir = getattr(cfg, "map_dir", "")
    taken = map_dir and os.path.exists(os.path.join(map_dir, slug(want) + ".json"))
    return want if want and not taken else human_name(cfg)


def names_human(cfg: Config | None, label: str) -> bool:
    """True when `label` (without any `@host`) names this host's human.

    Case-insensitive on purpose: CCT_HUMAN_NAME is a display name ('Alex'), not a session slug.
    """
    return label.lower() in human_labels(cfg) | {human_display(cfg).lower()}


def claims_human(cfg: Config | None, claim: str) -> bool:
    """True when a claimed origin names the human, in any spelling.

    `<name>@host`, `<name> via <tag>`, the display name, `human` and `human-cli` all count.
    So does `user` where it is not the label: a peer may have it as its human's.
    """
    base, via, _tag = claim.rpartition(" via ")
    who = (base if via else claim).strip().partition("@")[0]
    return who in {"human", "human-cli", DEFAULT_HUMAN, slug(human_display(cfg))} or names_human(
        cfg, who
    )


def is_voice_label(cfg: Config, label: str) -> bool:
    """True for `<human>[@host] via <front end>`: the human, whichever front end typed it."""
    base, via, tag = label.rpartition(" via ")
    return bool(
        via and VOICE_VIA_RE.fullmatch(tag) and names_human(cfg, base.strip().partition("@")[0])
    )


def call_name(cfg: Config | None = None) -> str:
    """The name of the ONE call agent: CCT_CALL_NAME of the account's own config.

    Refused when it is no session name, is reserved, or names the human in any spelling: every
    command of a call runs under this name.
    """
    from .errors import usage
    from .names import is_reserved, validate_name

    name = validate_name(_own("CCT_CALL_NAME") or DEFAULT_CALL, what="CCT_CALL_NAME")
    if is_reserved(name) or claims_human(cfg, name):
        raise usage(f"cct: CCT_CALL_NAME={name!r} is a reserved name or the human's own")
    return name


def voice_token_name() -> str:
    """The secret NAME the voice token is checked against, as this ACCOUNT configured it."""
    from . import secretprov

    try:
        return secretprov.own_env().get("CCT_VOICE_TOKEN_NAME") or VOICE_TOKEN_NAME
    except secretprov.SecretError:
        return VOICE_TOKEN_NAME


def voice_token_ok(cfg: Config) -> bool:
    """True when the voice token in the env matches the secret (constant-time compare).

    Only the TOKEN is the caller's. The secret it must match comes from the account's own config
    and files (`secretprov.own_env`): whoever sets the token must not also set the answer.
    A missing token, an unreadable secret or a mismatch all say False — no path through here
    ever says WHY, so none can be used as an oracle. No message or log line carries a value.
    """
    import hmac

    from . import secretprov

    token = (cfg.env.get(VOICE_TOKEN_ENV) or "").strip()
    if not token:
        return False
    try:
        own = secretprov.own_env()
        want = secretprov.read_own(own.get("CCT_VOICE_TOKEN_NAME") or VOICE_TOKEN_NAME, own)
    except secretprov.SecretError:
        return False
    # bytes: compare_digest raises on a non-ASCII str
    return hmac.compare_digest(token.encode("utf-8", "replace"), want.encode("utf-8", "replace"))


def voice_via_ok(cfg: Config) -> str:
    """The verified `via` tag of a human-voice invocation, or ''.

    The marker env var means nothing on its own (any process can set an env var): it only
    counts when the voice token it came with matches the secret. Without the pair the caller
    falls through to the ordinary identity ladder, exactly as before.
    """
    via = (cfg.env.get(VOICE_VIA_ENV) or "").strip()
    return via if via and VOICE_VIA_RE.fullmatch(via) and voice_token_ok(cfg) else ""


def voice_label(cfg: Config, via: str) -> str:
    """`<human> via <front end>` — the sender a verified voice invocation speaks as."""
    return f"{human_display(cfg)} via {via}"
