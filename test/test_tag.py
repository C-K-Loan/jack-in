"""TAG section — tags (TEST_SPEC §14)."""

import pytest
from conftest import wait_for

pytestmark = pytest.mark.integration


def spawn(iso, suffix, fleet=None):
    name = iso.name(suffix)
    args = [name, "--detach", "--new"]
    if fleet:
        iso.repo("flt")
        args += ["--fleet", fleet]
    iso.run(*args, check=0)
    iso.wait_ready(name)
    wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler")
    return name


def test_tag_01_add_remove_list_idempotent(iso):
    name = spawn(iso, "tagme")
    iso.run("tag", name, "+foo", "+bar", check=0)
    assert set(iso.read_mapping(name)["tags"]) == {"foo", "bar"}
    # list
    out = iso.run("tag", name, check=0).stdout
    assert "foo" in out and "bar" in out
    # idempotent double-add
    r = iso.run("tag", name, "+foo", check=0)
    assert iso.read_mapping(name)["tags"].count("foo") == 1
    assert "already set" in r.stderr
    # remove
    iso.run("tag", name, "-foo", check=0)
    assert iso.read_mapping(name)["tags"] == ["bar"]
    # unknown -tag remove = no-op warn
    r2 = iso.run("tag", name, "-nope", check=0)
    assert "nothing to remove" in r2.stderr


def test_tag_02_charset_and_hostile(iso):
    name = spawn(iso, "tagcs")
    iso.run("tag", name, "+My Tag", check=0)  # slugged
    assert "my-tag" in iso.read_mapping(name)["tags"]
    for bad in ("+a/b", "+a:b", "+$(x)", "+a--b"):
        r = iso.run("tag", name, bad)
        assert r.returncode != 0, bad


def test_tag_03_persist_through_resume(iso):
    name = spawn(iso, "tagpersist", fleet=iso.name("flt"))
    iso.run("tag", name, "+keep", "+alive", check=0)
    iso.tmux("kill-session", "-t", "=" + name)
    iso.run(name, "--detach", check=0)  # resume
    iso.wait_ready(name)
    assert set(iso.read_mapping(name)["tags"]) == {"keep", "alive"}  # F6


def test_tag_04_filter_who_broadcast_restore_or(iso):
    iso.repo("flt")
    a = spawn(iso, "flt-dev", fleet=iso.name("flt"))
    b = spawn(iso, "flt-test", fleet=iso.name("flt"))
    iso.run("tag", a, "+red", check=0)
    iso.run("tag", b, "+blue", check=0)
    iso.run_in(
        a, "register", "wa", "--project", iso.name("flt"), "--fleet", iso.name("flt"), check=0
    )
    iso.run_in(
        b, "register", "wb", "--project", iso.name("flt"), "--fleet", iso.name("flt"), check=0
    )
    # who --tag red -> only a
    w = iso.run("who", iso.name("flt"), "--tag", "red", check=0).stdout
    assert a in w and b not in w
    # broadcast --tag: OR over multiple
    import json

    r = iso.run(
        "broadcast",
        "--tag",
        "red",
        "--tag",
        "blue",
        "hey",
        env={
            "CCT_SEND_THROTTLE": "0",
            "CCT_SEND_SETTLE_TIMEOUT": "8",
            "CCT_SEND_TOTAL_TIMEOUT": "12",
            "CCT_SEND_VERIFY_TIMEOUT": "3",
            "CCT_SEND_TRANSPORT": "scrape",
        },
        check=None,
        timeout=60,
    )
    tos = {json.loads(l)["to"] for l in iso.bus_lines() if '"kind": "broadcast"' in l}
    assert tos == {a, b}  # OR matched both


def test_tag_05_mirrored_to_tmux_option(iso):
    name = spawn(iso, "tagmirror")
    iso.run("tag", name, "+visible", check=0)
    opt = iso.tmux("show-options", "-t", name, "@tags").stdout
    assert "visible" in opt
    # cosmetic: deleting the option breaks nothing (mapping still authoritative)
    iso.tmux("set-option", "-t", name, "-u", "@tags")
    assert iso.read_mapping(name)["tags"] == ["visible"]
