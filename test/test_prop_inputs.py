"""The call presser's parsers and the sbie names, as properties (see `test_prop_boundaries.py`).

Only the pure reading functions of the presser run here: nothing opens a display or clicks.
"""

import contextlib
import importlib.machinery
import importlib.util
import json
import pathlib
import re
import tempfile

import proptest_gens  # noqa: F401  (registers and loads the gate / nightly profile)
import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from plugins.sbie import sbiebox, sbienames, sbieschema

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "etc" / "calls" / "cct-call-press"


def _load():
    loader = importlib.machinery.SourceFileLoader("cct_call_press_prop", str(SCRIPT))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(mod)
    return mod


press = _load()
TEXT = st.text(
    st.one_of(
        st.sampled_from("a0 ,=[]()%{}*+?|\\\n\x00\u0665\uff11\u017f\u2028\udcff"), st.characters()
    ),
    max_size=30,
)


# -- the presser's reference images ---------------------------------------------------------------
@st.composite
def ppms(draw):
    """A P6 file whose header and length may each be wrong, or any bytes."""
    if draw(st.booleans()):
        return draw(st.binary(max_size=200))
    w, h = draw(st.integers(0, 14)), draw(st.integers(0, 14))
    head = draw(st.sampled_from([b"P6 %d %d 255\n", b"P6\n%d\t%d\n255 ", b"P5 %d %d 255\n"])) % (
        w,
        h,
    )
    pixel = draw(st.binary(min_size=3, max_size=3))
    body = bytearray(pixel * (w * h))
    for i in draw(st.lists(st.integers(0, max(0, w * h - 1)), max_size=30)):
        body[i * 3 : i * 3 + 3] = b"\x00\xff\x00"[: len(body[i * 3 : i * 3 + 3])]
    return head + bytes(body) + draw(st.binary(max_size=2))


@given(ppms())
@example(b"P6 12 12 255\n" + b"\x00\x00\x00" * 100 + b"\xff\xff\xff" * 44)
@example(b"P6 9999 9999 255\n")
def test_a_reference_image_is_read_exactly_or_refused(data):
    try:
        w, h, rgb = press.image("x.ppm", data)
    except press.Refused:
        return
    assert w in press.SIDE and h in press.SIDE and len(rgb) == w * h * 3 and data.endswith(rgb)


# -- the presser's config -------------------------------------------------------------------------
KEYS = st.sampled_from(["user", "title", *press.POINTS["check"]])
VALUES = st.one_of(TEXT, st.sampled_from(["kay", "1,2", "9999,0", "(", "a{4294967296}", ""]))
CONFS = st.one_of(
    st.binary(max_size=200),
    st.lists(
        st.one_of(st.just("[press]"), st.builds("{}={}".format, KEYS, VALUES), TEXT), max_size=10
    ).map(lambda ls: "\n".join(ls).encode("utf-8", "replace")),
)
GOOD = "[press]\nuser=kay\ntitle={}\nnewchat={}\nempty=1,2\ncomposer=1,2\nend=1,2\n"


def _config(raw: bytes, word: str = "check"):
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(press, "trusted", lambda _path: raw)
        return press.config(word)


@given(CONFS, st.sampled_from(sorted(press.POINTS)))
@example(GOOD.format("Claude", "1,2").encode(), "check")
@example(GOOD.format("a{4294967296}", "1,2").encode(), "start")
@example(GOOD.format("(" * 5000 + ")" * 5000, "1,2").encode(), "start")
@example(GOOD.format("Claude", "\u0661,2").encode(), "start")
def test_a_presser_config_is_read_or_refused(raw, word):
    try:
        user, title, points = _config(raw, word)
    except press.Refused:
        return
    assert re.fullmatch(press.USER_NAME, user) and title.pattern
    assert set(points) <= set(press.POINTS[word])
    assert all(0 <= v <= 9999 for at in points.values() for v in at)


@pytest.mark.parametrize(
    ("title", "at"),
    [("a{4294967296}", "1,2"), ("(" * 5000 + ")" * 5000, "1,2"), ("x", "\uff11,2")],
    ids=["count-overflows", "nested-too-deep", "a-fullwidth-digit"],
)
def test_a_config_that_crashed_or_looked_alike_is_refused(title, at):
    with pytest.raises(press.Refused):
        _config(GOOD.format(title, at).encode(), "start")


# -- the presser's run stamps (a file in the home, which anything of that user can write) ---------
@given(st.binary(max_size=100))
@example(b"\xff\xfe 1.5")
@example(b"9" * 400 + b".0")
def test_any_stamp_file_lets_a_run_in_or_refuses_it(raw):
    with tempfile.TemporaryDirectory() as home:
        pathlib.Path(home, ".cct-call-press.end").write_bytes(raw)
        with contextlib.suppress(press.Refused), press.rate_limit(home, "end"):
            pass


# -- sbie names -----------------------------------------------------------------------------------
NAMEVAL = st.one_of(
    TEXT, st.sampled_from(["cct-box", r"C:\ProgramData\x", "a*", "wsb_busy", "x_busy"])
)
JSON = st.recursive(
    st.none() | st.booleans() | st.integers() | NAMEVAL,
    lambda c: (
        st.lists(c, max_size=3)
        | st.dictionaries(st.sampled_from(["c", *sbienames.CODES]) | TEXT, c, max_size=3)
    ),
    max_leaves=6,
)
NEUTRAL = sbienames.Names()
FILE = {
    k: (list(v) if isinstance(v, tuple) else v)
    for k, v in ((k, getattr(NEUTRAL, k)) for k in sbienames._CHECKS)
}


@st.composite
def name_files(draw):
    """A good file of names with one value replaced, or any bytes."""
    if draw(st.booleans()):
        return draw(st.binary(max_size=200))
    return json.dumps({**FILE, draw(st.sampled_from(sorted(FILE))): draw(JSON)}).encode()


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _strings(k)
            yield from _strings(v)
    else:
        for v in value:
            yield from _strings(v)


@given(name_files())
@example(json.dumps(FILE).encode())
@example(json.dumps({**FILE, "closed_drive_names": {"a": ["ab"]}}).encode())
@example(json.dumps({**FILE, "closed_program_data": ["a\u2028b"]}).encode())
@example(json.dumps({**FILE, "closed_program_data": ["a\udcffb"]}).encode())
def test_a_file_of_names_is_one_line_names_or_refused(raw):
    try:
        got = sbienames.parse(raw)
    except sbienames.NamesError:
        return
    for text in _strings([getattr(got, k) for k in FILE]):
        text.encode()
        assert len(text.splitlines()) <= 1


BOXISH = st.one_of(
    TEXT,
    st.builds(
        "{}{}{}".format,
        st.sampled_from(["Cell_", "cell_", "Ce\u217cl_"]),
        st.text(st.sampled_from("0123456789\u0663\uff14"), min_size=1, max_size=3),
        st.sampled_from(["", "\n", " "]),
    ),
)


@given(st.lists(BOXISH, max_size=4))
@example(["Cell_01\n", "Cell_\u0663\u0663", "Cell_07"])
def test_the_pool_holds_only_plain_cell_names(listed):
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(sbienames, "load", lambda: NEUTRAL)
        pool = sbiebox.cell_boxes(listed)
    assert all(re.fullmatch("Cell_[0-9][0-9]", n) for n in pool)
    assert all(bool(sbieschema.BOX.match(n)) == (n in pool) for n in listed)
