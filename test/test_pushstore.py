"""cct/pushstore.py and `cct push`: phone push devices and outbox. Throwaway CCT_DIR, no network."""

import os
import stat

import pytest

from cct import backup, cli, isolation, pushstore
from cct.config import Config
from cct.errors import EXIT_BLOCKED, EXIT_OK, EXIT_USAGE, CctError

APPLE = "https://web.push.apple.com/"


@pytest.fixture
def cfg(tmp_path):
    env = {"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "cct")}
    return Config.from_env({**env, "CCT_PROFILE": str(tmp_path / "config")})


@pytest.fixture
def clock(monkeypatch):
    """The time every row and cap reads."""
    at = [1_000_000.0]
    monkeypatch.setattr("time.time", lambda: at[0])
    return at


def dev(n, name="iPhone"):
    keys = {"p256dh": "p", "auth": "a", "ip": "100.64.0.9", "by": "7"}
    return {"endpoint": f"{APPLE}{n}", "device": name, **keys}


def attempt(cfg, mid, did, outcome, wait=0):
    """One try as the sender writes it: the start row, then the outcome."""
    pushstore.start(cfg, mid, did)
    pushstore.record(cfg, mid, did, outcome, wait)


def lines(cfg, now):
    return [(line, d["id"]) for _mid, line, d, _n in pushstore.due(cfg, now)]


@pytest.mark.parametrize(
    "url",
    [
        "https://fcm.googleapis.com/fcm/send/x",
        "https://updates.push.services.mozilla.com/wpush/v2/x",
        "https://push.apple.com.evil.example/x",
        "https://evilpush.apple.com/x",
        "https://push.apple.com/x",
        "https://.push.apple.com/x",
        "https://web.push.apple.com./x",
        "https://user@web.push.apple.com/x",
        "https://web.push.apple.com@evil.example/x",
        "https://web.push.apple.com:8443/x",
        "https://web.push.apple.com\\@evil.example/x",
        "https://evil.example\\.push.apple.com/x",
        "https://web.push.apple.com/a b",
        "https://web.push.apple.com/a\r\nHost: evil",
        "http://web.push.apple.com/x",
        "HTTPS://web.push.apple.com/x",
        "https://WEB.push.apple.com/x",
        "https://127.0.0.1/x",
        "https://[::1]/x",
        "https://[web.push.apple.com/x",
        "https://web.push.apple.com/é",
        APPLE + "x" * pushstore.URL_MAX,
        None,
        7,
    ],
)
def test_only_apples_push_hosts_are_accepted(url):
    assert pushstore.endpoint_parts(url) is None


def test_an_apple_endpoint_gives_host_and_target():
    assert pushstore.endpoint_parts(APPLE + "a/b?c=1") == ("web.push.apple.com", "/a/b?c=1")
    assert pushstore.endpoint_parts("https://web.push.apple.com:443") == ("web.push.apple.com", "/")


def test_push_is_off_unless_the_profile_file_says_1(tmp_path, cfg):
    env_only = Config.from_env({**cfg.env, "CCT_PUSH": "1"})
    assert not pushstore.enabled(env_only)  # no file, and the variable is not read
    (tmp_path / "config").write_text("# x\nCCT_PUSH=0\n")
    assert not pushstore.enabled(cfg)
    (tmp_path / "config").write_text("export CCT_PUSH='1'\n")
    assert pushstore.enabled(cfg)
    (tmp_path / ".cct").mkdir()
    (tmp_path / ".cct" / "config").write_text("CCT_PUSH=1\n")
    home_only = {"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "cct")}
    assert pushstore.enabled(Config.from_env(home_only))


def test_a_new_device_is_announced_to_the_others_and_the_file_is_private(cfg, clock):
    assert pushstore.devices(cfg) == {}
    one = pushstore.add(cfg, dev(1))
    assert lines(cfg, clock[0]) == []  # nobody else to tell
    two = pushstore.add(cfg, dev(2))
    assert lines(cfg, clock[0]) == [(pushstore.ADDED, one)]
    clock[0] += 5
    assert pushstore.add(cfg, dev(2, "renamed")) == two  # same endpoint: an update, no notice
    assert len(pushstore.devices(cfg)) == 2
    assert pushstore.devices(cfg)[two]["device"] == "renamed"
    assert pushstore.devices(cfg)[two]["created"] == 1_000_000
    assert len(lines(cfg, clock[0])) == 1
    assert stat.S_IMODE(os.stat(pushstore.log_path(cfg)).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(pushstore.folder(cfg)).st_mode) == 0o700


def test_removal_tells_the_others_and_the_removed_device_and_keeps_the_history(cfg, clock):
    one, two = pushstore.add(cfg, dev(1)), pushstore.add(cfg, dev(2))
    for mid, _line, d, _n in pushstore.due(cfg, clock[0]):
        attempt(cfg, mid, d["id"], "sent")
    pushstore.remove(cfg, two, "dash")
    assert lines(cfg, clock[0]) == [(pushstore.REMOVED, one), (pushstore.REMOVED, two)]
    assert pushstore.devices(cfg)[two]["state"] == "removed"
    assert any(r["ev"] == "add" and r["id"] == two for r in pushstore.rows(cfg))
    with pytest.raises(pushstore.RefusedError, match="no such active device"):
        pushstore.remove(cfg, two, "dash")
    with pytest.raises(pushstore.RefusedError, match="no such"):
        pushstore.remove(cfg, "d-0000000000", "dash")
    assert pushstore.add(cfg, dev(2)) == two  # back again: announced again
    assert (pushstore.ADDED, one) in lines(cfg, clock[0])


def test_the_last_device_is_still_told_it_was_removed(cfg, clock):
    one = pushstore.add(cfg, dev(1))
    pushstore.remove(cfg, one, "cli")
    assert lines(cfg, clock[0]) == [(pushstore.REMOVED, one)]


def test_five_devices_and_ten_changes_a_day(cfg, clock):
    ids = [pushstore.add(cfg, dev(i)) for i in range(5)]
    with pytest.raises(pushstore.RefusedError, match="5 devices"):
        pushstore.add(cfg, dev(9))
    for did in ids:
        pushstore.remove(cfg, did, "cli")
    with pytest.raises(pushstore.RefusedError, match="10 devices"):
        pushstore.add(cfg, dev(9))
    clock[0] += pushstore.DAY_S + 1
    did = pushstore.add(cfg, dev(9))
    for i in range(20, 24):
        pushstore.add(cfg, dev(i))
    for d in list(pushstore.devices(cfg))[-5:]:
        pushstore.remove(cfg, d, "cli")
    with pytest.raises(pushstore.RefusedError):
        pushstore.remove(cfg, did, "cli")


def test_a_failed_send_waits_and_is_tried_four_times(cfg, clock):
    pushstore.add(cfg, dev(1))
    pushstore.queue_test(cfg)
    for tried, wait in enumerate(pushstore.BACKOFF_S, 1):
        ((mid, _line, d, n),) = pushstore.due(cfg, clock[0])
        assert n == tried
        attempt(cfg, mid, d["id"], "retry")
        assert pushstore.due(cfg, clock[0] + wait - 1) == []
        clock[0] += wait
    ((mid, _line, d, n),) = pushstore.due(cfg, clock[0])
    attempt(cfg, mid, d["id"], "retry")
    assert n == 4
    assert pushstore.due(cfg, clock[0] + 10**6) == []


def test_a_retry_after_longer_than_the_backoff_is_honoured(cfg, clock):
    pushstore.add(cfg, dev(1))
    pushstore.queue_test(cfg)
    ((mid, _line, d, _n),) = pushstore.due(cfg, clock[0])
    attempt(cfg, mid, d["id"], "retry", 600)
    assert pushstore.due(cfg, clock[0] + 599) == []
    assert len(pushstore.due(cfg, clock[0] + 600)) == 1


def test_a_start_with_no_outcome_backs_off_and_stops_after_four(cfg, clock):
    pushstore.add(cfg, dev(1))
    pushstore.queue_test(cfg)
    sends = 0
    for _ in range(2000):
        for mid, _line, d, _n in pushstore.due(cfg, clock[0]):
            pushstore.start(cfg, mid, d["id"])
            sends += 1
        clock[0] += 10
    assert sends == 4


def test_a_gone_subscription_is_expired_and_never_sent_to_again(cfg, clock):
    one = pushstore.add(cfg, dev(1))
    pushstore.queue_test(cfg)
    ((mid, _line, _d, _n),) = pushstore.due(cfg, clock[0])
    attempt(cfg, mid, one, "expired")
    assert pushstore.devices(cfg)[one]["state"] == "expired"
    with pytest.raises(pushstore.RefusedError, match="no device"):
        pushstore.queue_test(cfg)


def test_six_tests_an_hour(cfg, clock):
    pushstore.add(cfg, dev(1))
    for _ in range(pushstore.TESTS_AN_HOUR):
        pushstore.queue_test(cfg)
    with pytest.raises(pushstore.RefusedError, match="test messages"):
        pushstore.queue_test(cfg)
    clock[0] += 3601
    pushstore.queue_test(cfg)


def test_the_items_hook_names_the_agent_only_and_sends_one_push_per_item(cfg, clock):
    assert not pushstore.queue_item(cfg, "i1", "web-a")  # no device
    one = pushstore.add(cfg, dev(1))
    assert pushstore.queue_item(cfg, "i1", "web-a")
    assert not pushstore.queue_item(cfg, "i1", "web-a")
    assert pushstore.queue_item(cfg, "i2", None)
    assert lines(cfg, clock[0]) == [("agent web-a needs you", one), (pushstore.NAMELESS_LINE, one)]
    assert pushstore.item_line("x" * 50) == f"agent {'x' * 32} needs you"
    for bad in ("", "a b", "a\nb", "pay now: évil"):
        assert pushstore.item_line(bad) == pushstore.NAMELESS_LINE


def test_a_private_item_gets_the_one_fixed_line_at_most_every_four_hours(cfg, clock):
    one = pushstore.add(cfg, dev(1))
    assert pushstore.queue_item(cfg, "i1", "secret-agent", private=True)
    assert not pushstore.queue_item(cfg, "i2", "other-secret", private=True)
    assert lines(cfg, clock[0]) == [(pushstore.PRIVATE_LINE, one)]
    text = open(pushstore.log_path(cfg)).read()
    assert "secret-agent" not in text
    assert "i1" not in text
    clock[0] += pushstore.PRIVATE_EVERY_S + 1
    assert pushstore.queue_item(cfg, "i3", "secret-agent", private=True)


def test_a_damaged_line_is_skipped(cfg):
    one = pushstore.add(cfg, dev(1))
    with open(pushstore.log_path(cfg), "a") as fh:
        fh.write('{broken\n[1]\n{"ev":"removed","id":"' + one + '"}\n')
    assert pushstore.devices(cfg)[one]["state"] == "active"


def test_rotate_keeps_the_old_key_and_retires_the_devices(cfg, clock):
    assert not pushstore.rotate(cfg)
    one = pushstore.add(cfg, dev(1))
    pushstore.queue_test(cfg)
    with open(pushstore.key_path(cfg), "w") as fh:
        fh.write("old")
    assert pushstore.rotate(cfg)
    kept = [f for f in os.listdir(pushstore.folder(cfg)) if f.startswith("vapid.pem.")]
    assert len(kept) == 1
    assert pushstore.devices(cfg)[one]["state"] == "rotated"
    assert pushstore.due(cfg, clock[0]) == []


def test_cct_push_lists_and_only_the_human_removes_or_rotates(cfg, monkeypatch, capsys):
    seen = []
    monkeypatch.setattr(
        isolation, "not_human_typed", lambda c: seen.append(dict(c.env)) or "this is an agent"
    )
    cfg = Config.from_env({**cfg.env, "CCT_ROUTED": "1"})
    one = pushstore.add(cfg, dev(1))
    assert cli.cmd_push(cfg, ["ls"]) == EXIT_OK
    out = capsys.readouterr().out
    assert one in out
    assert "iPhone" in out
    assert APPLE not in out
    for argv in (["rm", one], ["rotate"]):
        with pytest.raises(CctError, match="only the human") as e:
            cli.cmd_push(cfg, argv)
        assert e.value.exit_code == EXIT_BLOCKED
    assert len(seen) == 2
    assert not any("CCT_ROUTED" in env for env in seen)  # the relay rule needs no terminal
    assert pushstore.devices(cfg)[one]["state"] == "active"
    monkeypatch.setattr(isolation, "not_human_typed", lambda _cfg: "")
    assert cli.cmd_push(cfg, ["rm", one]) == EXIT_OK
    with pytest.raises(CctError, match="no such active device"):
        cli.cmd_push(cfg, ["rm", one])
    assert cli.cmd_push(cfg, ["rotate"]) == EXIT_OK
    assert "no key yet" in capsys.readouterr().out
    with open(pushstore.key_path(cfg), "w") as fh:
        fh.write("k")
    assert cli.cmd_push(cfg, ["rotate"]) == EXIT_OK
    assert "moved aside" in capsys.readouterr().out
    for argv in ([], ["ls", "x"], ["rm"], ["rotate", "x"], ["add"]):
        with pytest.raises(CctError) as e:
            cli.cmd_push(cfg, argv)
        assert e.value.exit_code == EXIT_USAGE


def test_no_backup_takes_the_key_or_the_devices(cfg):
    pushstore.add(cfg, dev(1))
    with open(pushstore.key_path(cfg), "w") as fh:
        fh.write("k")
    for taken in (cfg.map_dir, os.path.join(cfg.cct_dir, "sends")):
        os.makedirs(taken, exist_ok=True)  # something for a backup to take
    store = pushstore.folder(cfg) + os.sep
    sources = backup._sources(cfg)
    assert sources
    overlap = [s for s in sources if (s + os.sep).startswith(store) or store.startswith(s + os.sep)]
    assert overlap == []
