"""VER-06 — CLI deprecation policy + registry.

The framework is proven with SYNTHETIC entries; the real registry is policy-checked (a
rename/removal owes users >= 1 warned MINOR release; the old spelling must keep WORKING and WARN,
naming the replacement + removal version). First real entry: dm -> send-human (SHV-2, 2026-07-28).
"""

from cct import deprecations
from cct.deprecations import Deprecation


def _violations():
    """Spellings whose entry breaks the VER-06 ramp (remove_in < 1 MINOR past since)."""
    return [
        sp
        for sp, d in deprecations.DEPRECATIONS.items()
        if not deprecations._minor_ramp_ok(d.since, d.remove_in)
    ]


def test_registry_holds_the_dm_alias_and_passes_policy():
    # SHV-2: `dm` is the first REAL deprecation — send-human is the canonical
    # spelling; the entry must satisfy the VER-06 ramp (_violations empty).
    expected = {"dm": Deprecation("send-human", "1.1.0", "1.3.0")}
    assert expected == deprecations.DEPRECATIONS
    assert _violations() == []


def test_resolve_current_spelling_passthrough():
    assert deprecations.resolve("send") == (
        "send",
        None,
    )  # unknown/current -> unchanged, no warning


def test_resolve_deprecated_names_replacement_and_removal(monkeypatch):
    import cct

    monkeypatch.setattr(cct, "__version__", "1.1.0")
    monkeypatch.setitem(deprecations.DEPRECATIONS, "msg", Deprecation("send", "1.1.0", "1.3.0"))
    canonical, warn = deprecations.resolve("msg")
    assert canonical == "send"  # STILL WORKS: the old spelling maps to its replacement
    assert warn and "send" in warn and "1.3.0" in warn and "deprecated" in warn  # names both


def test_warning_names_release_numbers_only_on_their_own_release_line(monkeypatch):
    import cct

    monkeypatch.setattr(cct, "__version__", "0.0.1")  # the public line starts below 1.1.0
    canonical, warn = deprecations.resolve("dm")
    assert canonical == "send-human"
    assert warn == (
        "cct: 'dm' is deprecated — use 'send-human' instead; it will be removed in a later release."
    )
    monkeypatch.setattr(cct, "__version__", "1.1.0-dev")
    assert deprecations.resolve("dm")[1] == (
        "cct: 'dm' is deprecated since 1.1.0 — use 'send-human' instead; "
        "it will be removed in 1.3.0."
    )


def test_minor_ramp_rule():
    assert deprecations._minor_ramp_ok("1.1.0", "1.2.0")  # exactly 1 minor of grace -> ok
    assert deprecations._minor_ramp_ok("1.1.0", "1.3.0")  # more than 1 minor -> ok
    assert deprecations._minor_ramp_ok("1.5.0", "2.0.0")  # a major bump qualifies
    assert not deprecations._minor_ramp_ok("1.1.0", "1.1.5")  # patch-only -> too little ramp
    assert not deprecations._minor_ramp_ok("1.1.0", "1.1.0")  # same version -> no ramp at all


def test_violations_empty_for_real_registry_and_catches_bad(monkeypatch):
    assert _violations() == []  # the shipped registry obeys the ramp (vacuously)
    monkeypatch.setitem(deprecations.DEPRECATIONS, "bad", Deprecation("new", "1.1.0", "1.1.1"))
    monkeypatch.setitem(deprecations.DEPRECATIONS, "ok", Deprecation("new2", "1.1.0", "1.3.0"))
    assert _violations() == ["bad"]  # only the patch-ramp entry is flagged


def test_cli_deprecated_subcommand_warns_and_dispatches_replacement(iso, monkeypatch, capsys):
    # end-to-end: a deprecated first word STILL RUNS (dispatched to the replacement) and WARNS.
    from cct import cli

    cfg = iso.cfg  # materialize BEFORE patching from_env (iso.cfg is a property that calls it)
    monkeypatch.setattr(cli.Config, "from_env", lambda *a, **k: cfg)
    monkeypatch.setitem(deprecations.DEPRECATIONS, "oldyolo", Deprecation("yolo", "1.1.0", "1.3.0"))
    got = {}
    monkeypatch.setattr(cli, "cmd_yolo", lambda cfg, argv: got.update(argv=argv) or 0)
    rc = cli.main(["oldyolo", "off"])
    assert rc == 0 and got["argv"] == ["off"]  # dispatched to the replacement with remaining args
    err = capsys.readouterr().err
    removal = "1.3.0" if deprecations._on_release_line("1.1.0") else "a later release"
    assert "deprecated" in err and "yolo" in err and removal in err  # names replacement + removal
