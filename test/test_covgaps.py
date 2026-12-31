"""Coverage for small reachable branches the quick lane never ran (gate of main 5f2726f)."""

import sys

import pytest

from cct import cli, orgs, ptyhost, trust
from cct.errors import CctError
from cct.lsfilter import LsFilter

pytestmark = pytest.mark.integration


def test_cov_01_cli_fallback_hands_pty_host_and_holder_to_ptyhost(iso, monkeypatch):
    monkeypatch.setattr(ptyhost, "run_face", lambda cfg, argv: 7 if argv == ["--help"] else 1)
    monkeypatch.setattr(ptyhost, "run_holder", lambda cfg, ident: 9 if ident == "abc" else 1)
    assert cli.cmd_pty_host(iso.cfg, ["--help"]) == 7
    assert cli._pty_holder(iso.cfg, ["abc"]) == 9


def test_cov_02_pty_holder_needs_exactly_one_ident(iso):
    for argv in ([], ["a", "b"]):
        with pytest.raises(CctError, match="_pty-holder <ident>"):
            cli._pty_holder(iso.cfg, argv)


def test_cov_03_unreadable_org_registry_means_no_fleets_known(iso, monkeypatch):
    def boom(cfg):
        raise OSError("registry unreadable")

    monkeypatch.setattr(orgs, "registry_doc", boom)
    flt = LsFilter(iso.cfg, org="nowhere")
    assert flt._org_fleets == set()


def test_cov_04_version_of_unreadable_binary_is_blank(tmp_path):
    assert trust._version_of([str(tmp_path / "no-such-binary")]) == ""  # OSError
    assert trust._version_of([sys.executable, "-c", "pass"]) == ""  # prints nothing: IndexError
    assert trust._version_of([sys.executable, "-c", "print('2.1.9 (x)')"]) == "2.1.9"
