"""G8: the flake list and its one rerun (test/flaky.py)."""

import datetime
import types

import pytest
from flaky import DASH_FLAKY_FILE, FLAKY_FILE, MAX_DAYS, active, load, problems, protocol

TODAY = datetime.date(2026, 12, 8)


def _e(test, **kw):
    return {"test": test, "owner": "me", "why": "load", "expires": "2027-01-01", **kw}


def test_fl_01_both_committed_lists_are_well_formed_and_not_expired():
    for path in (FLAKY_FILE, DASH_FLAKY_FILE):
        entries = load(path)
        assert entries and problems(entries, datetime.datetime.now().astimezone().date()) == [], (
            path
        )
    assert load(FLAKY_FILE.with_name("absent.json")) == []


def test_fl_02_an_entry_needs_owner_why_and_a_near_iso_expiry():
    assert problems([_e("t")], TODAY) == []
    assert problems([_e("t", owner="")], TODAY) == ["t: no owner"]
    assert problems([_e("t", expires="soon")], TODAY) == ["t: expires is not an ISO date"]
    far = (TODAY + datetime.timedelta(days=MAX_DAYS + 1)).isoformat()
    assert problems([_e("t", expires=far)], TODAY) == [
        f"t: expires more than {MAX_DAYS} days ahead"
    ]


def test_fl_03_only_a_listed_unexpired_test_is_active_and_params_match_their_base():
    entries = [_e("a.py::test_x"), _e("b.py::*", expires="2026-12-01")]
    assert active(entries, "a.py::test_x", TODAY) and active(entries, "a.py::test_x[1]", TODAY)
    assert not active(entries, "a.py::test_y", TODAY)
    assert not active(entries, "b.py::test_z", TODAY)  # expired: RED again


class _Hook:
    def __init__(self):
        self.log = []

    def __getattr__(self, name):
        return lambda **kw: self.log.append(name)


def _item():
    return types.SimpleNamespace(
        nodeid="a.py::test_x", location=("a.py", 1, "test_x"), ihook=_Hook()
    )


def _runner(*outcomes):
    calls = iter(outcomes)

    def run(item, nextitem, log):
        assert log is False
        return [types.SimpleNamespace(failed=next(calls))]

    return run


def test_fl_04_a_listed_failure_is_rerun_once_and_a_pass_is_a_flake_not_red():
    entries = [_e("a.py::test_x")]
    item = _item()
    with pytest.warns(pytest.PytestWarning, match="FLAKE a.py::test_x"):
        assert protocol(item, None, entries, TODAY, _runner(True, False))
    assert item.ihook.log == [
        "pytest_runtest_logstart",
        "pytest_runtest_logreport",
        "pytest_runtest_logfinish",
    ]


def test_fl_05_a_second_failure_stays_red_and_a_first_pass_runs_once_and_others_are_untouched():
    entries = [_e("a.py::test_x")]
    again = types.SimpleNamespace(failed=True)
    item = _item()
    assert protocol(item, None, entries, TODAY, lambda *a, **k: [again])  # fails twice: reported
    quiet = _runner(False)  # a second call would raise StopIteration
    assert protocol(_item(), None, entries, TODAY, quiet)
    other = _item()
    other.nodeid = "a.py::other"
    assert protocol(other, None, entries, TODAY, quiet) is False
