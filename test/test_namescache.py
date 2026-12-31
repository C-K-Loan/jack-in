"""TAB's remote-names cache is kept fresh by the monitor sweep, not only by TAB presses."""

import os

from cct import monitor, remotels


def _stamp(cfg):
    return os.path.join(cfg.cct_dir, "cache", "remote-names.stamp")


def test_nmc_01_a_missing_or_old_stamp_rewrites_and_a_fresh_one_does_not(iso, monkeypatch):
    calls = []
    monkeypatch.setattr(remotels, "refresh_names_cache", lambda cfg, pull: calls.append(pull))
    assert remotels.refresh_names_if_stale(iso.cfg) is True  # never written
    os.makedirs(os.path.dirname(_stamp(iso.cfg)), exist_ok=True)
    open(_stamp(iso.cfg), "w").close()
    mtime = os.stat(_stamp(iso.cfg)).st_mtime
    assert remotels.refresh_names_if_stale(iso.cfg, now=mtime + 60) is False
    assert remotels.refresh_names_if_stale(iso.cfg, now=mtime + 601) is True
    assert calls == [False, False]


def test_nmc_02_the_sweep_calls_it_and_a_failure_never_breaks_the_sweep(iso, monkeypatch):
    seen = []

    def boom(cfg):
        seen.append(1)
        raise RuntimeError("replica unreadable")

    monkeypatch.setattr(remotels, "refresh_names_if_stale", boom)

    class _W:
        class tmux:  # noqa: N801
            @staticmethod
            def list_session_names():
                return []

    monitor.monitor_pass(iso.cfg, _W(), reap="off", now=1.0, out=open(os.devnull, "w"))
    assert seen == [1]
