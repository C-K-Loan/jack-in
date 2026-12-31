"""plugins/calls/oldhost.py: is this a call host that was not migrated? Made-up owners."""

import os
import stat
import types

import pytest

from plugins.calls import oldhost


@pytest.fixture
def host(tmp_path, monkeypatch):
    """`host[path]` is (owner, kind) of the two folders. The switch is held."""
    out = {"host": (7001, stat.S_IFDIR), "dash": (7002, stat.S_IFDIR)}

    def lstat(path):
        if path not in out:
            raise FileNotFoundError(path)
        return types.SimpleNamespace(st_uid=out[path][0], st_mode=out[path][1])

    monkeypatch.setattr(oldhost, "HOST", "host")
    monkeypatch.setattr(oldhost, "DASH", "dash")
    monkeypatch.setattr(oldhost, "HELD", str(tmp_path / "off"))
    monkeypatch.setattr(oldhost, "os", types.SimpleNamespace(lstat=lstat, path=os.path))
    names = {7002: types.SimpleNamespace(pw_name="ann")}
    monkeypatch.setattr(oldhost, "pwd", types.SimpleNamespace(getpwuid=names.__getitem__))
    (tmp_path / "off").touch()
    return out


def test_two_owners_are_an_old_host(host):
    assert (oldhost.there(), oldhost.held(), oldhost.dash_user()) == (True, True, "ann")
    os.unlink(oldhost.HELD)
    assert (oldhost.there(), oldhost.held()) == (True, False)


def test_the_migration_ends_it_while_the_dash_runs(host):
    assert oldhost.held()
    host["host"] = host["dash"]  # the held file stays behind
    assert (oldhost.there(), oldhost.held(), oldhost.dash_user()) == (False, False, "")


@pytest.mark.parametrize("name", ["host", "dash"])
@pytest.mark.parametrize("what", [None, (7002, stat.S_IFLNK), (7002, stat.S_IFREG)])
def test_when_it_is_not_clear_the_held_switch_counts(host, name, what):
    host["host"] = host["dash"]
    del host[name]
    if what:
        host[name] = what
    assert (oldhost.there(), oldhost.held(), oldhost.dash_user()) == (False, True, "")


def test_a_user_without_a_name(host):
    host["dash"] = (7003, stat.S_IFDIR)
    assert (oldhost.there(), oldhost.dash_user()) == (True, "")
