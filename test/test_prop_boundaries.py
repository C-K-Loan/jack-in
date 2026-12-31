"""Parsers on a trust boundary, as properties: names, send bodies, the profile, plugin manifests.
The export's word file and reviewed list are in `test_prop_export.py`, which the public copy leaves
out together with the export script.

One contract for all of them: whatever the input, the answer is a value or the documented error
(`CctError`, `RefusedError`, `ManifestError`), never a traceback, and nothing is accepted that a
later shell, tmux or path use would read differently. Each found input is pinned as a plain test.
"""

import json
import os
import pathlib
import re
import string
import sys
import tempfile
import types

import proptest_gens  # noqa: F401  (registers and loads the gate / nightly profile)
import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from cct import config, messaging, names, pluginmanifest, privdirs
from cct.errors import EXIT_PROFILE, CctError

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE / "fuzz"))

import fuzz_parsers  # noqa: E402

# characters that break a shell, tmux, a path or a terminal, and look-alikes of ASCII ones
HOSTILE = (
    "/\\:@.;|&$`'\"(){}<>*?!#~%^ \t\r\n\x00\x1b\x7f\x85"
    "\u2028\u200b\u202e\uff41\u0430\u212a\u017f\u0131\u0130"
)
TEXT = st.text(st.one_of(st.sampled_from(HOSTILE), st.characters()), max_size=80)
NAMEISH = st.one_of(
    TEXT,
    st.text(st.sampled_from(string.ascii_letters + string.digits + "- " + HOSTILE), max_size=70),
)


def _legal(name: str) -> bool:
    return (
        0 < len(name) <= names.NAME_MAX
        and set(name) <= set(string.ascii_lowercase + string.digits + "-")
        and name[0] != "-"
        and name[-1] != "-"
        and "--" not in name
    )


# -- names ----------------------------------------------------------------------------------------
@given(NAMEISH)
@example("cct-sentinel\n")
@example("a" * 65)
@example("a/b")
def test_a_name_is_accepted_iff_it_is_safe_everywhere(word):
    for check in (names.validate_name, names.validate_spawn_name):
        try:
            got = check(word)
        except CctError:
            assert not _legal(word) or check is names.validate_spawn_name
        else:
            assert got == word and _legal(word)


@given(NAMEISH)
@example("\u212aai")
def test_slugging_never_turns_a_look_alike_into_ascii(typed):
    try:
        got = names.validate_name(names.slug(typed))
    except CctError:
        return
    assert typed.isascii() and got == typed.lower().replace(" ", "-")


@given(TEXT)
@example("0123ABCD-0000-4000-8000-000000000000")
def test_a_uuid_is_8_4_4_4_12_ascii_hex_or_refused(word):
    try:
        got = names.validate_uuid(word)
    except CctError:
        return
    assert re.fullmatch("[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", got)
    assert got == word.lower()


# -- send body ------------------------------------------------------------------------------------
@given(st.one_of(st.none(), TEXT, st.text(st.characters(codec=None), max_size=40)))
@example("\x1b[201~\x03")
@example("\udcff")
def test_a_send_body_is_unchanged_or_refused(body):
    bad = (
        body is None
        or not body.strip()
        or any(
            (c < " " and c not in "\t\n") or c == "\x7f" or "\ud800" <= c <= "\udfff" for c in body
        )
    )
    try:
        got = messaging._gated_body(body)
    except CctError:
        assert bad
    else:
        assert got == body and not bad


# -- profile --------------------------------------------------------------------------------------
KEYS = st.sampled_from(sorted(config._KNOWN_PROFILE_KEYS))
VALUES = st.one_of(
    st.sampled_from(
        ["", "x", "nan", "inf", "-1", "1e999", "3.5", "on", "$HOME", "~nobody", "\x00"]
    ),
    TEXT,
)
LINES = st.one_of(
    st.builds("{}={}".format, KEYS, VALUES),
    st.builds('export {}="{}" # c'.format, KEYS, VALUES),
    TEXT,
)
PROFILES = st.one_of(
    st.binary(max_size=200),
    st.lists(LINES, max_size=6).map(lambda ls: "\n".join(ls).encode("utf-8", "replace")),
)


def _from_env(raw: bytes) -> config.Config:
    with tempfile.TemporaryDirectory() as home:
        path = os.path.join(home, "profile")
        pathlib.Path(path).write_bytes(raw)
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(privdirs, "add_root", lambda _path: None)  # no state from example to example
            return config.Config.from_env({"HOME": home, "CCT_PROFILE": path})


@given(PROFILES)
@example(b"CCT_SEND_MAX_ATTEMPTS=many\n")
@example(b"CCT_TMUX_TIMEOUT=soon\n")
@example(b"CCT_DIR=/tmp/a\x00b\n")
def test_any_profile_gives_a_config_or_a_cct_error(raw):
    try:
        cfg = _from_env(raw)
    except CctError:
        return
    assert not any("\x00" in v for v in cfg.env.values())


@given(
    st.dictionaries(
        KEYS,
        st.text(st.characters(codec="utf-8", exclude_characters='"\r\n\x00'), max_size=30),
        max_size=5,
    )
)
def test_a_quoted_profile_value_round_trips(values):
    with tempfile.TemporaryDirectory() as d:
        path = pathlib.Path(d, "p")
        path.write_bytes("".join(f'{k}="{v}"\n' for k, v in values.items()).encode())
        assert config._load_profile(str(path)) == values


# -- plugin manifest ------------------------------------------------------------------------------
JSON = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats() | TEXT,
    lambda child: st.lists(child, max_size=3) | st.dictionaries(TEXT, child, max_size=3),
    max_leaves=8,
)
GOOD = {
    "name": "p",
    "version": "1",
    "description": "d",
    "requires": {"python": {"stdlib": True}, "host": {"os": ["linux"]}},
}
WITH_FILE = json.loads(json.dumps(GOOD))
WITH_FILE["requires"]["credentials"] = [{"name": "n", "from": "file", "hard": False}]


def _spots(node, at=()):
    yield at
    items = (
        node.items()
        if isinstance(node, dict)
        else enumerate(node)
        if isinstance(node, list)
        else ()
    )
    for key, child in items:
        yield from _spots(child, (*at, key))


@st.composite
def manifests(draw):
    """A good manifest with one part replaced by any JSON, or any bytes."""
    if draw(st.booleans()):
        return draw(st.binary(max_size=200) | JSON.map(lambda j: json.dumps(j).encode()))
    doc = json.loads(json.dumps(WITH_FILE))
    at = draw(st.sampled_from(list(_spots(doc))[1:]))
    node = doc
    for key in at[:-1]:
        node = node[key]
    node[at[-1]] = draw(JSON)
    return json.dumps(doc).encode()


@given(manifests())
@example(json.dumps(GOOD).encode())
@example(json.dumps(WITH_FILE).encode())
@example(b"[" * 100_000)
@example(b"1" * 5000)
def test_a_manifest_is_loaded_clean_or_refused(raw):
    with tempfile.TemporaryDirectory() as d:
        plugin = pathlib.Path(d, "p")
        plugin.mkdir()
        (plugin / "plugin.json").write_bytes(raw)
        got, why = None, ""
        try:
            got = pluginmanifest.load(plugin)
        except pluginmanifest.ManifestError as e:
            why = str(e)
    if got is None:
        assert why and "\n" not in why
        return
    assert got["name"] == "p"
    pluginmanifest.keys(got)
    for cred in got["requires"].get("credentials", []):
        assert cred["from"] != "file" or (
            not os.path.isabs(cred["name"]) and ".." not in cred["name"].split("/")
        )


# -- found inputs, pinned -------------------------------------------------------------------------
def test_a_knob_that_is_no_number_warns_and_keeps_its_default(capsys):
    cfg = _from_env(b"CCT_TMUX_TIMEOUT=soon\nCCT_SEND_MAX_ATTEMPTS=3.5\n")
    assert (cfg.tmux_timeout, cfg.send_max_attempts) == (30.0, 3)
    err = capsys.readouterr().err
    assert "CCT_TMUX_TIMEOUT is not a number" in err and "soon" not in err
    assert "CCT_SEND_MAX_ATTEMPTS is not a number" in err


def test_an_empty_send_lock_timeout_still_means_zero():
    assert _from_env(b"CCT_SEND_LOCK_TIMEOUT=\n").send_lock_timeout == 0.0


def test_a_profile_line_with_a_nul_byte_is_refused():
    with pytest.raises(CctError) as refused:
        _from_env(b"CCT_DIR=/tmp/a\x00b\n")
    assert refused.value.exit_code == EXIT_PROFILE


def test_a_kelvin_sign_does_not_name_the_agent_with_a_k():
    with pytest.raises(CctError):
        names.validate_name(names.slug("\u212aai"))
    assert names.slug("My Kai") == "my-kai"


# -- the atheris harness, on the found inputs (atheris itself only runs at night) -----------------
@pytest.mark.parametrize(
    ("target", "data"),
    [
        ("profile", b"CCT_SEND_MAX_ATTEMPTS=many\n"),
        ("profile", b"CCT_DIR=\n"),
        ("manifest", b"{}"),
    ],
)
def test_a_fuzz_target_lets_only_the_documented_error_through(target, data, monkeypatch, tmp_path):
    monkeypatch.setattr(privdirs, "add_root", lambda _path: None)
    fuzz_parsers.TARGETS[target](str(tmp_path), data)


def test_the_fuzz_entry_point_hands_its_target_to_atheris(monkeypatch):
    seen = []
    fake = types.SimpleNamespace(
        Setup=lambda argv, one: (seen.append(argv), one(b"{}")),
        instrument_all=lambda: None,
        Fuzz=lambda: seen.append("fuzz"),
    )
    monkeypatch.setitem(sys.modules, "atheris", fake)
    monkeypatch.setattr(privdirs, "add_root", privdirs.add_root)  # main() replaces it
    fuzz_parsers.main(["f", "manifest", "-runs=1"])
    assert seen == [["f", "-runs=1"], "fuzz"]
    with pytest.raises(SystemExit, match="usage"):
        fuzz_parsers.main(["f", "nothing"])
