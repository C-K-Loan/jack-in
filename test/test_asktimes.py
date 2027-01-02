"""`cct/asktimes.py` and `scripts/asktimes_report.py`: when an ask of the human was raised, sent and
answered. Fakes only: a throwaway HOME and CCT_DIR, no tmux server, no session, no engine.
"""

import importlib.util
import json
import os
from pathlib import Path

import pytest
from conftest import FakeWorld, as_host

from cct import (
    asktimes,
    backup,
    db,
    dbreports,
    fleetreport,
    isolation,
    items,
    jsonlappend,
    orgs,
    privacy,
    registry,
    settings,
)
from cct import mapping as mapping_mod
from cct.config import Config
from cct.jsonio import write_json_atomic

_SPEC = importlib.util.spec_from_file_location(
    "asktimes_report", Path(__file__).resolve().parents[1] / "scripts" / "asktimes_report.py"
)
report = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(report)


def _agent(cfg, name, fleet, **more):
    write_json_atomic(
        mapping_mod.path(cfg, name),
        {"name": name, "fleet": fleet, "uuid": "u-" + name, "cct_uuid": "c-" + name, **more},
    )


@pytest.fixture
def cfg(tmp_path, own, monkeypatch):
    own(CCT_HUMAN="alex")
    c = Config.from_env(
        {
            "HOME": str(tmp_path),
            "CCT_DIR": str(tmp_path / "cct"),
            "CCT_PROFILE": "/nonexistent/asktimes-test-profile",
            "CCT_HOST": "here",
            "CCT_TMUX_SOCKET": "cct-test-asktimes-no-server",
        }
    )
    as_host(monkeypatch, str(tmp_path / "account"), {**c.process_env, "CCT_HUMAN": "alex"})
    monkeypatch.setattr(isolation, "not_human_typed", lambda _cfg: "")
    for fleet in ("hush", "web", "box"):
        orgs.add_fleet(c, "Org", fleet, create_org=fleet == "hush")
    for name, fleet in (("hush-a", "hush"), ("web-a", "web"), ("box-a", "box")):
        _agent(c, name, fleet)
    privacy.reset()
    assert privacy.command(c, ["Org", "on"], "hush") == 0
    asktimes._CACHE.clear()
    yield c
    privacy.reset()


def _post(cfg, name, kind="q"):
    return items.post(cfg, FakeWorld(cfg), kind, "secret words", sender=name)


def _rows(cfg):
    try:
        with open(asktimes.path(cfg), encoding="utf-8") as f:
            return [json.loads(x) for x in f]
    except FileNotFoundError:
        return []


def _serve(cfg, *keys, ok=True):
    got = asktimes.tried(cfg, keys)
    asktimes.sent(cfg, got, ok)
    return got


def test_an_item_is_logged_raised_sent_and_answered_without_its_words(cfg):
    rec = _post(cfg, "web-a")
    assert _serve(cfg, rec["id"], "q-unknown") == [rec["id"]]
    assert _serve(cfg, rec["id"]) == []  # sent once
    items.done(cfg, rec["id"], answer="yes")
    assert [r["ev"] for r in _rows(cfg)] == ["raised", "try", "sent", "answered"]
    (one,) = asktimes.fold(cfg)[rec["id"]]
    assert one["by"] == "human" and one["sent"] >= one["raised"] <= one["answered"]
    assert "secret" not in open(asktimes.path(cfg), encoding="utf-8").read()
    assert os.stat(asktimes.path(cfg)).st_mode & 0o777 == 0o600


def test_a_second_raise_of_an_open_ask_is_no_second_round(cfg):
    for _ in range(2):
        asktimes.raised(cfg, "q-1", "q", ("web-a",), "web")
    assert len(asktimes.fold(cfg)["q-1"]) == 1


def test_an_fyi_is_no_ask_and_its_poster_withdrawing_is_not_the_human(cfg):
    fyi = _post(cfg, "web-a", "fyi")
    assert _rows(cfg) == []
    items.done(cfg, fyi["id"])
    rec = _post(cfg, "web-a", "review")
    items.done(cfg, rec["id"], by="web-a")
    assert _rows(cfg)[-1]["by"] == "owner"


def test_a_failed_send_is_tried_again(cfg):
    rec = _post(cfg, "web-a")
    assert _serve(cfg, rec["id"], ok=False) == [rec["id"]]
    assert asktimes.fold(cfg)[rec["id"]][0]["sent"] is None
    assert _serve(cfg, rec["id"]) == [rec["id"]]


def _private(cfg, how, monkeypatch):
    if how == "isolated":
        settings.set_value(cfg, "fleet", "box", "isolation", {"state": "on"})
        privacy.reset()
        return "box-a"
    if how == "undecided":
        monkeypatch.setattr(privacy, "undecided", lambda _c: True)
        return "web-a"
    return "hush-a"


@pytest.mark.parametrize("how", ["private", "isolated", "undecided"])
def test_a_private_ask_leaves_the_file_byte_identical(cfg, monkeypatch, how):
    other = _post(cfg, "web-a")
    name = _private(cfg, how, monkeypatch)
    before = Path(asktimes.path(cfg)).read_bytes()
    rec = _post(cfg, name)
    assert _serve(cfg, rec["id"]) == []
    items.done(cfg, rec["id"], answer="yes")
    fleet = rec["fleet"]
    asktimes.raised(cfg, asktimes.need_key(fleet, "x"), "needs", (name, name), fleet)
    asktimes.answered(cfg, asktimes.need_key(fleet, "x"), "human")
    assert Path(asktimes.path(cfg)).read_bytes() == before
    assert other["id"] in asktimes.fold(cfg)


def test_a_check_that_fails_is_private(cfg, monkeypatch):
    monkeypatch.setattr(privacy, "undecided", lambda _c: 1 / 0)
    assert asktimes.private(cfg, ("web-a",), "web")


def test_no_write_failure_reaches_the_caller(cfg, monkeypatch):
    rec = _post(cfg, "web-a")
    second = _post(cfg, "web-a")

    def full(*_a):
        raise OSError(28, "full")

    monkeypatch.setattr(jsonlappend, "append", full)
    assert _post(cfg, "web-a")["id"]
    assert asktimes.tried(cfg, [rec["id"], second["id"]]) == []
    asktimes.sent(cfg, [rec["id"]], True)
    asktimes.answered(cfg, rec["id"], "human")


def test_a_bad_line_and_an_answer_without_a_raise_are_skipped(cfg):
    rec = _post(cfg, "web-a")
    with open(asktimes.path(cfg), "a", encoding="utf-8") as f:
        f.write('nonsense\n[1]\n{"ev": "sent", "key": "gone", "ok": true, "ts": 1}\n')
    assert list(asktimes.fold(cfg)) == [rec["id"]]
    assert asktimes.fold(cfg) is asktimes.fold(cfg)  # cached until the file grows


def test_no_backup_takes_the_log(cfg):
    _post(cfg, "web-a")
    sources = backup._sources(cfg)
    assert cfg.cct_dir not in sources
    assert not any(asktimes.path(cfg).startswith(s + os.sep) for s in sources)


# ---- needs_human rows


def _card(cfg, **k):
    return fleetreport.set_report(cfg, FakeWorld(cfg), name="mgr", **k)


def test_needs_rows_are_raised_once_and_withdrawn_when_they_go(cfg):
    _agent(cfg, "mgr", "web")
    registry.upsert(cfg, "repo", "mgr", fleet="web", role="manager")
    _card(cfg, needs=[("sign the key", "only you")])
    key = asktimes.need_key("web", "sign the key")
    _card(cfg, needs=[("sign the key", "still")], cooking="x")
    assert len(asktimes.fold(cfg)[key]) == 1
    _card(cfg, needs_done=["sign the key"])
    assert asktimes.fold(cfg)[key][0]["by"] == "owner"
    _card(cfg, needs=[("sign the key", "again")])
    assert len(asktimes.fold(cfg)[key]) == 2
    _card(cfg, cooking="fresh", fresh=True)  # a re-derived card that drops the row
    assert asktimes.fold(cfg)[key][1]["by"] == "owner"
    assert "sign" not in open(asktimes.path(cfg), encoding="utf-8").read()


def test_needs_rows_of_the_db_store_are_logged_too(cfg, monkeypatch):
    _agent(cfg, "mgr", "web")
    registry.upsert(cfg, "repo", "mgr", fleet="web", role="manager")
    monkeypatch.setattr(db, "enabled", lambda _c, s: s == "fleet_reports")
    monkeypatch.setattr(fleetreport, "show", lambda _c, _f: ({"needs_human": ["old one"]}, []))
    new = {"manager": "mgr", "needs_human": [{"item": "new one"}]}
    monkeypatch.setattr(dbreports, "set_report", lambda *_a: ("p", new, []))
    asktimes.raised(cfg, asktimes.need_key("web", "old one"), "needs", ("mgr",), "web")
    assert _card(cfg, needs=[("new one", "why")]) == ("p", new, [])
    assert asktimes.fold(cfg)[asktimes.need_key("web", "old one")][0]["by"] == "owner"
    assert asktimes.need_key("web", "new one") in asktimes.fold(cfg)


# ---- the report


def _log(cfg, key, fleet, name, ts, sent=None, answered=None, by="human"):
    rows = [{"ev": "raised", "key": key, "kind": "q", "from": name, "fleet": fleet, "ts": ts}]
    if sent is not None:
        rows.append({"ev": "sent", "key": key, "ok": True, "ts": ts + sent})
    if answered is not None:
        rows.append({"ev": "answered", "key": key, "by": by, "ts": ts + answered})
    os.makedirs(cfg.cct_dir, exist_ok=True)
    with open(asktimes.path(cfg), "a", encoding="utf-8") as f:
        f.writelines(json.dumps(r) + "\n" for r in rows)


def test_the_report_has_median_and_p90_per_day_and_fleet(cfg, tmp_path, monkeypatch):
    for n, wait in enumerate((60, 120, 600)):
        _log(cfg, f"q-{n}", "web", "web-a", 86400, sent=wait, answered=wait * 2)
    _log(cfg, "q-own", "web", "web-a", 86400, answered=5, by="owner")
    out = tmp_path / "m.md"
    out.write_text("# Kept\n")
    monkeypatch.setattr(report.Config, "from_env", lambda _env: cfg)
    assert report.main(["--out", str(out)]) == 0
    text = out.read_text()
    assert text.startswith("# Kept\n") and text.count(report.BEGIN) == 1
    assert "| 1970-01-02 | web | 4 | 2.0 / 10.0 (3) | 4.0 / 20.0 (3) |" in text
    out.write_text(text + "after\n")
    report.write(str(out), report.section(cfg))
    assert out.read_text().endswith("after\n") and "not seen" in text


def test_a_fleet_turned_private_after_the_raise_is_absent(cfg):
    _log(cfg, "q-1", "box", "box-a", 86400, sent=60)
    assert any("| box |" in line for line in report.table(cfg))
    settings.set_value(cfg, "fleet", "box", "isolation", {"state": "on"})
    privacy.reset()
    assert report.table(cfg) == ["No asks logged yet."]


def test_no_fleet_lines_while_undecided(cfg, monkeypatch):
    _log(cfg, "q-1", "web", "web-a", 86400)
    monkeypatch.setattr(privacy, "undecided", lambda _c: True)
    assert report.table(cfg) == ["The privacy list cannot be read: no fleet lines."]


def test_a_new_file_and_a_broken_section(cfg, tmp_path):
    new = tmp_path / "new.md"
    report.write(str(new), report.section(cfg))
    assert new.read_text().startswith(report.BEGIN)
    bad = tmp_path / "bad.md"
    bad.write_text(report.BEGIN + "\nhalf")
    with pytest.raises(SystemExit):
        report.write(str(bad), "x")
    assert bad.read_text() == report.BEGIN + "\nhalf"
