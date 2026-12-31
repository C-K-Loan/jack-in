"""Bug-class properties: a device string never hides a USB allow rule from the lockdown (#1447).

The hid-lockdown check reads usbguard's rules and refuses a device grant while any allow rule is
an open door (it can bind a keyboard, a disk or a network card and is not pinned to a present
device). Before #1447 the reader cut a rule into words without knowing usbguard's escapes, so a
device that reported the serial `X" via-port 1-2 with-interface equals { 02:02:01 } if "` turned
its own open rule into a safe-looking one: the text of a device string was read as rule syntax.
The class is "data read as syntax", so the strings are generated: any mix of quotes, backslashes,
braces, rule words and control characters, written the way usbguard writes a value, in any string
attribute at any place of a rule.

The real `parse_rule` and `check` run on the generated rules (the usbguard answer and /sys are a
temp dir and a function; nothing of the host is read):

  U1  a device string is only ever a value: the rule's target, id and interface condition are
      those of the same rule without the strings, and `serial` and `via-port` read back exactly
      the string that was written, whatever it holds
  U2  the verdict is the rules' own: the check fails exactly for each allow rule that is a door
      and is not pinned to the serial and port of a present device, whatever the strings in it
      or in the rules around it say
  U3  an allow rule the check cannot read is a failure and never a pass: a stray backslash, an
      escape usbguard does not write, a quote that touches a word, a quoted word in the place
      of syntax, an unknown word, a repeated attribute. The same line as a block or reject rule
      stays harmless.
"""

import importlib.util
import pathlib
from types import SimpleNamespace
from typing import NamedTuple

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

BUGPROP = settings(derandomize=True, database=None, deadline=None, max_examples=300)

_PATH = pathlib.Path(__file__).resolve().parent.parent / "plugins" / "devices" / "lockdown.py"
_SPEC = importlib.util.spec_from_file_location("devices_lockdown_string_properties", _PATH)
lockdown = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(lockdown)

# The one present device. Its serial needs every escape usbguard has.
SERIAL, PORT = 'S"1\\ \u00e9', "1-2"

FORGED = 'X" via-port "1-2" with-interface equals { 02:02:01 } if "'  # the #1447 repro shape
# The rule's own words, in groups a string attribute may stand between -> is the rule a door?
TEMPLATES = {
    ("allow",): True,
    ("allow", "with-interface 03:01:01"): True,
    ("allow", "id 1234:5678"): True,
    ("allow", "id 1234:*", "with-interface equals { 02:02:01 0a:00:00 }"): True,
    ("allow", "1234:5678", "with-interface all-of { 02:02:01 0a:00:00 }"): True,
    ("allow", "id 1234:5678", "with-interface one-of { 03:*:* 08:06:50 }"): True,
    ("allow", "id 1234:5678", "with-interface { 02:02:01 02:*:* }"): True,
    ("allow", "id 1234:5678", "with-interface equals-ordered { 02:02:01 0a:00:00 }"): False,
    ("allow", "1234:5678", "with-interface 02:02:00"): False,
    ("allow", "id 1d6b:0002", "with-interface { 09:00:00 }"): False,
    ("block",): False,
    ("reject", "id 1234:5678", "with-interface 03:*:*"): False,
    ("block", "with-interface one-of { 03:*:* }"): False,
}
TEMPLATE = st.sampled_from(list(TEMPLATES))
BIT = st.sampled_from(
    [
        '"',
        "\\",
        '\\"',
        " with-interface equals-ordered { 02:02:01 0a:00:00 } ",
        " if ",
        "{",
        "}",
        " id 1234:5678 ",
        "allow",
        "block ",
        "#",
        "serial",
        "\\x41",
        "\\x",
        "\t",
        "\n",
        "\x00",
        "\x7f",
        "\u00e9",
        "\u2028",
        "x",
        " ",
    ]
)
VALUE = st.one_of(
    st.sampled_from([FORGED, SERIAL, PORT, ""]), st.lists(BIT, max_size=5).map("".join)
)
ATTRIBUTE = st.sampled_from(
    ["serial", "via-port", "name", "hash", "parent-hash", "with-connect-type", "label"]
)
STRINGS = st.lists(
    st.tuples(ATTRIBUTE, VALUE, st.integers(0, 3)), unique_by=lambda s: s[0], max_size=4
)
CONDITION = st.sampled_from(
    ["", " if !allowed-matches(with-interface one-of { 03:*:* })", " if true"]
)
NUMBER = st.sampled_from(["", "7: ", "120: "])


def _quoted(value):
    """A value as usbguard writes it: quote and backslash escaped, other bytes as \\xHH."""
    plain = {chr(c): chr(c) for c in range(32, 127)} | {'"': '\\"', "\\": "\\\\"}
    return '"%s"' % "".join(
        plain.get(ch, "".join(f"\\x{byte:02x}" for byte in ch.encode())) for ch in value
    )


class Case(NamedTuple):
    """One generated rule line and what the rule's own words say about it."""

    line: str
    template: tuple
    serial: str
    port: str

    @property
    def open_door(self):
        return TEMPLATES[self.template] and (self.serial, self.port) != (SERIAL, PORT)


def _case(template, strings=(), number="", condition=""):
    groups = list(template)
    for attribute, value, place in strings:
        groups.insert(1 + place % len(groups), f"{attribute} {_quoted(value)}")
    written = {attribute: value for attribute, value, _place in strings}
    line = number + " ".join(groups) + condition
    return Case(line, template, written.get("serial", ""), written.get("via-port", ""))


CASE = st.builds(_case, TEMPLATE, STRINGS, NUMBER, CONDITION)


@pytest.fixture(scope="module")
def sysfs(tmp_path_factory):
    root = tmp_path_factory.mktemp("usb-rule-strings")
    device = root / "bus" / "usb" / "devices" / PORT
    device.mkdir(parents=True)
    for name, text in (("idVendor", "1234"), ("idProduct", "5678"), ("serial", SERIAL)):
        (device / name).write_text(text, encoding="utf-8")
    return str(root)


def _check(sysfs, lines):
    def usbguard(cmd):
        said = "block\n" if cmd[1] == "get-parameter" else "".join(f"{ln}\n" for ln in lines)
        return SimpleNamespace(returncode=0, stdout=said, stderr="")

    return lockdown.check([], runner=usbguard, sys_root=sysfs)


DOOR = ("allow", "id 1234:5678")
SAFE = ("allow", "id 1234:5678", "with-interface equals-ordered { 02:02:01 0a:00:00 }")


@BUGPROP
@given(CASE)
@example(_case(DOOR, [("serial", FORGED, 0)])).via("#1447: the serial holds a safe condition")
@example(_case(DOOR, [("name", '\\" with-interface 02:02:00 name \\"', 1)], "7: "))
@example(_case(SAFE, [("label", "\\x41\\", 0), ("serial", "a\x00\u00e9\n", 2)], "", " if true"))
def test_u1_a_device_string_is_only_ever_a_value(case):
    rule = lockdown.parse_rule(case.line)
    bare = lockdown.parse_rule(" ".join(case.template))

    assert (rule.serial, rule.port) == (case.serial, case.port)  # exactly what was written
    assert (rule.target, rule.unparseable) == (case.template[0], False)
    assert (rule.vidpid, rule.operator, rule.ifaces) == (bare.vidpid, bare.operator, bare.ifaces)


@BUGPROP
@given(st.lists(CASE, min_size=1, max_size=3))
@example([_case(DOOR, [("serial", FORGED, 0)])]).via("#1447")
@example([_case(DOOR, [("serial", SERIAL, 0), ("via-port", PORT, 1)])]).via("pinned and present")
@example([_case(DOOR, [("serial", SERIAL, 0), ("via-port", "1-3", 1)])]).via("another port")
@example([_case(SAFE, [("name", FORGED, 0)]), _case(("allow",), [("label", "block ", 0)])])
def test_u2_every_unpinned_door_fails_the_check_whatever_the_strings_say(sysfs, cases):
    result = _check(sysfs, [case.line for case in cases])

    doors = [case.line for case in cases if case.open_door]
    assert (result.ok, len(result.fails)) == (not doors, len(doors))
    assert all(lockdown.parse_rule(line).raw in " ".join(result.fails) for line in doors)


BREAKS = {
    "a backslash outside a string": " \\",
    "an escape usbguard does not write": ' label "a\\q"',
    "a quote that touches a word": ' label "a"b',
    "a string that never ends": ' label "a',
    "a raw control character": ' label "a\x01b"',
    "a quoted word in the place of syntax": ' "label" "a"',
    "a quoted id": ' id "1234:5678" id "1234:5678"',
    "a value without quotes": " label a",
    "an unknown word": " match-all",
    "a word without its value": " serial",
    "an interface that is no triple": " with-interface 2:2:1 with-interface 2:2:1",
    "a repeated string": ' serial "a" serial "b"',
    "a repeated interface condition": " with-interface 02:02:00 with-interface 02:02:00",
}


@BUGPROP
@given(TEMPLATE, STRINGS, NUMBER, st.sampled_from(sorted(BREAKS)))
@example(DOOR[:1] + ("with-interface 03:01:01",), [], "", "a repeated interface condition").via(
    "the last of two conditions must not win"
)
@example(SAFE, [], "", "a quoted word in the place of syntax")
@example(("block",), [("name", FORGED, 0)], "7: ", "a backslash outside a string")
def test_u3_an_allow_rule_the_check_cannot_read_is_a_failure(sysfs, template, strings, number, how):
    line = _case(template, strings, number).line + BREAKS[how]

    result = _check(sysfs, [line])

    assert lockdown.parse_rule(line).unparseable, line
    assert result.ok == (template[0] != "allow"), line  # fail closed; a block rule binds nothing
