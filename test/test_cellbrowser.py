"""`browser=headless` for a cell: the setting, its gate, what it may not stand next to, the launch,
the image recipe and the two scripts in the image.

No browser, no container, no network: podman and sudo are a fake hop, node runs the launcher against
a fake MCP server in tmp_path, and the shell guard reads a fake first-process environment."""

from __future__ import annotations

import datetime
import fnmatch
import http.client
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from cct import (
    cellbrowser,
    egressbroker,
    hostcfg,
    isolation,
    lifecycle,
    orgs,
    runnerplan,
    sandboxmodel,
    settings,
    toolscatalog,
    vpnrules,
    vpnupstream,
)
from cct import containerrunner as cr
from cct.config import Config
from cct.errors import EXIT_BLOCKED, CctError

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
IMAGE = os.path.join(ROOT, "etc", "org-agent")
NODE = shutil.which("node") or "node"  # the gate has it; without it these tests are red
GOOD = {"state": "on", "model": "local", "fetch": False, "browser": "headless"}


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    """A host that runs cell browsers, fleet f1 of org acme, the human at the keyboard."""
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "")
    monkeypatch.setattr(isolation, "CELLS_ROOT", str(tmp_path / "cells"))
    monkeypatch.setattr(cellbrowser, "secret_names", lambda cfg, org, fleet: [])
    home = tmp_path / "home"
    home.mkdir()
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "CCT_TEST_MODE": "1"}
    out = Config.from_env({**env, "CCT_CELL_BROWSER": "on", "CCT_RUNNER_CONTAINER": "on"})
    orgs.add_org_file(out, "acme")
    orgs.add_fleet(out, "acme", "f1")
    return out


def _set(cfg, *words, fleet="f1"):
    return isolation.command(cfg, "set-isolation", ["acme", *words], fleet, False)


def _on(cfg, *more):
    return _set(cfg, "on", "model=local", "fetch=off", "browser=headless", *more)


def _row(cfg):
    return settings.stored(cfg, "fleet", "f1", "isolation")


def _eff(cfg):
    return isolation.effective_sandbox(cfg, "acme", "f1")


def _refused(cfg, call, match):
    before = _row(cfg)
    with pytest.raises(CctError, match=match) as e:
        call()
    assert e.value.exit_code == EXIT_BLOCKED and _row(cfg) == before
    last = open(os.path.join(cfg.cct_dir, "isolation-audit.jsonl")).read().splitlines()[-1]
    assert json.loads(last)["verdict"] == "refused"


# ---- the setting and its gate --------------------------------------------------------------------


def test_cbr_01_off_by_default_and_parsed(cfg, capsys):
    eff = _eff(cfg)
    assert {k: eff[k] for k in cellbrowser.FIELDS} == {
        "browser": "off", "browser_profile": "fresh", "browser_key": "none",
    }  # fmt: skip
    assert cellbrowser.notes(eff) == []
    for bad in ("browser=screen", "browser=on", "browser_profile=x", "browser_key=yes"):
        with pytest.raises(CctError, match="must be one of"):
            _set(cfg, bad)
    with pytest.raises(CctError, match="tools= takes names from"):
        _set(cfg, "tools=browser")  # one switch, one gate
    assert _on(cfg, "browser_profile=keep") == 0
    out = capsys.readouterr().out
    assert "browser=headless browser_profile=keep" in out
    assert "a page can steer this agent; do not give a browser cell anything a stranger" in out
    assert "logins in it are readable by the agent and stay on disk until a person removes" in out
    # the browser notes promise no backup; turning isolation on newly made f1 private, and says so
    assert not [n for n in out.splitlines() if n.startswith("NOTE:") and "backup" in n]
    assert "fleet f1 is private (isolated); backup of this fleet is off now" in out


@pytest.mark.parametrize(
    ("words", "why"),
    [
        (["browser=headless"], "puts a web browser in the cell"),
        (["browser_profile=keep"], "keeps the browser's logins"),
        (["browser_key=own-capped"], "cct cannot check its spend cap"),
    ],
)
def test_cbr_02_loosening_is_the_humans_and_tightening_is_free(cfg, monkeypatch, words, why):
    _set(cfg, "on", "model=local", "fetch=off")
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "under an agent")
    _refused(cfg, lambda: _set(cfg, *words), why)
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "")
    assert _set(cfg, *words) == 0
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "under an agent")
    field = words[0].partition("=")[0]
    assert _set(cfg, f"{field}={cellbrowser.DEFAULTS[field]}") == 0


# ---- what a browser may not stand next to, in both orders ----------------------------------------


def test_cbr_03_root_in_both_orders(cfg):
    _set(cfg, "on", "model=local", "fetch=off", "root=on")
    _refused(cfg, lambda: _set(cfg, "browser=headless"), "Chromium as root")
    _set(cfg, "root=off", "browser=headless")
    _refused(cfg, lambda: _set(cfg, "root=on"), "Chromium as root")
    _set(cfg, "root=")  # the org's own row reaches the fleet now
    _refused(cfg, lambda: _set(cfg, "root=on", fleet=""), "Chromium as root")


def test_cbr_04_net_full_in_both_orders(cfg):
    _on(cfg)
    net = lambda *a: egressbroker.command(cfg, "set-net", ["acme", *a], False, fleet="f1")  # noqa: E731
    _refused(cfg, lambda: net("full"), "own address")
    assert net("allowlist", "allow=example.com:443") == 0
    _set(cfg, "browser=off")
    assert net("full") == 0
    _refused(cfg, lambda: _set(cfg, "browser=headless"), "own address")


def test_cbr_04b_set_net_asks_under_every_org_the_fleet_can_be_in(cfg):
    orgs.add_org_file(cfg, "other")
    _set(cfg, "browser=headless", fleet="")  # the org's row; f1 and the loose fleet inherit it
    for fleet in ("f1", "loose"):
        _set(cfg, "on", "model=local", "fetch=off", fleet=fleet)
        assert isolation.effective_sandbox(cfg, "acme", fleet)["browser"] == "headless"
    net = lambda org, fleet: egressbroker.command(  # noqa: E731
        cfg, "set-net", [org, "full"], False, fleet=fleet
    )
    with pytest.raises(CctError, match="is not in org other"):
        net("other", "f1")
    with pytest.raises(CctError, match=r"acme/loose may not have a browser .*own address"):
        net("other", "loose")
    for fleet in ("f1", "loose"):
        assert not settings.stored(cfg, "fleet", fleet, "net")


def test_cbr_05_a_devices_grant_in_both_orders(cfg):
    grant = pytest.importorskip("plugins.devices.grant")
    settings.set_value(cfg, "fleet", "f1", cr.DEVICES_KEY, {"paths": ["/dev/serial/by-id/x"]})
    _set(cfg, "on", "model=local", "fetch=off")
    _refused(cfg, lambda: _set(cfg, "browser=headless"), "hardware within a page's reach")
    settings.set_value(cfg, "fleet", "f1", cr.DEVICES_KEY, {})
    _set(cfg, "browser=headless")
    os.makedirs(isolation.cell_root(cfg, "acme", "f1"))
    ask = ["devices=/dev/serial/by-id/x"]
    _refused(cfg, lambda: grant._grant(cfg, "acme", "f1", ask), "a page must never")
    assert cr.devices_rows(cfg) == {}
    _set(cfg, "browser=off")
    with pytest.raises(CctError, match="is required"):  # past the browser check now
        grant._grant(cfg, "acme", "f1", [])


def test_cbr_05b_a_grant_asks_under_every_org_the_fleet_can_be_in(cfg, monkeypatch):
    grant = pytest.importorskip("plugins.devices.grant")
    monkeypatch.setattr(isolation, "migrated", lambda cfg, org, fleet: True)
    orgs.add_org_file(cfg, "other")
    _set(cfg, "browser=headless", fleet="")  # the org's row; f1 and the loose fleet inherit it
    for fleet in ("f1", "loose"):
        _set(cfg, "on", "model=local", "fetch=off", fleet=fleet)
    ask = ["devices=/dev/serial/by-id/x"]
    with pytest.raises(CctError, match="is not in org other"):
        grant._grant(cfg, "other", "f1", ask)
    with pytest.raises(CctError, match="refused: acme/loose has a browser"):
        grant._grant(cfg, "other", "loose", ask)
    assert cr.devices_rows(cfg) == {}


def test_cbr_06_it_needs_an_own_fleet_cell_and_a_host_that_runs_browsers(cfg):
    words = ("on", "model=local", "fetch=off", "browser=headless")
    _refused(cfg, lambda: _set(cfg, *words, fleet=""), "fleet cell of its own")
    cfg.env.pop("CCT_CELL_BROWSER")
    _refused(cfg, lambda: _on(cfg), "CCT_CELL_BROWSER is not on")
    assert _set(cfg, "browser=headless", "off") == 0  # no cell: nothing to protect yet
    _refused(cfg, lambda: _set(cfg, "on"), "CCT_CELL_BROWSER is not on")


def test_cbr_07_real_keys_need_the_humans_word(cfg, capsys):
    _refused(cfg, lambda: _set(cfg, "on", "model=openrouter", "fetch=off", "browser=headless"),
             "OpenRouter key .*cct cannot check the cap")  # fmt: skip
    _refused(cfg, lambda: _set(cfg, "on", "model=local", "fetch=on", "browser=headless"),
             "download-queue token")  # fmt: skip
    _on(cfg)
    _refused(cfg, lambda: _set(cfg, "model=openrouter"), "OpenRouter key")
    assert _set(cfg, "model=openrouter", "browser_key=own-capped") == 0
    assert "is YOUR word" in capsys.readouterr().out
    _refused(cfg, lambda: _set(cfg, "browser_key=none"), "OpenRouter key")


def test_cbr_08_a_claude_login_token_in_the_cell(cfg, monkeypatch, capsys):
    held = {"names": ["claude_token"]}
    monkeypatch.setattr(cellbrowser, "secret_names", lambda cfg, org, fleet: held["names"])
    _refused(cfg, lambda: _on(cfg), "claude_token secret, a login to a real account")
    held["names"] = None  # it cannot be read from here: say so, the script and the launch refuse
    assert _on(cfg) == 0
    assert "could not list the secrets" in capsys.readouterr().err
    ((title, step),) = cellbrowser.provision_steps("cct-org-x")
    assert "stop if cct-org-x has claude_token" in title
    for found, rc in (("true", 0), ("false", 1)):
        sh = f"sudo() {{ {'false' if rc == 0 else 'true'}; }}\nid() {{ :; }}\nset -e\n{step}\n"
        got = subprocess.run(["sh", "-c", sh], capture_output=True, text=True, check=False)
        assert got.returncode == rc, (found, got.stderr)


def test_cbr_09_the_secret_names_are_read_through_the_hop(cfg, tmp_path, monkeypatch):
    import pwd

    monkeypatch.undo()  # the real `secret_names`
    asked = []

    def hop(cfg, cmd):
        asked.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "claude_token\nmistral_key\n", "")

    monkeypatch.setattr(cr, "_exec", hop)

    def nobody(name):
        raise KeyError(name)

    monkeypatch.setattr(pwd, "getpwnam", nobody)
    assert cellbrowser.secret_names(cfg, "acme", "f1") == [] and asked == []
    monkeypatch.setattr(pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=4242))
    assert cellbrowser.secret_names(cfg, "acme", "f1") == ["claude_token", "mistral_key"]
    assert "XDG_RUNTIME_DIR=/run/user/4242" in asked[0] and asked[0][:3] == ["sudo", "-n", "-u"]
    monkeypatch.setattr(cr, "_exec", lambda c, cmd: subprocess.CompletedProcess(cmd, 1, "", "no"))
    assert cellbrowser.secret_names(cfg, "acme", "f1") is None

    def broken(cfg, cmd):
        raise CctError("no hop", 2)

    monkeypatch.setattr(cr, "_exec", broken)
    assert cellbrowser.secret_names(cfg, "acme", "f1") is None


# ---- the launch ----------------------------------------------------------------------------------


def _stamp(cfg, text):
    path = isolation.image_stamp_path(cfg, "acme", "f1")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def _ago(days):
    today = datetime.datetime.now(datetime.timezone.utc).date()
    return "browser:" + (today - datetime.timedelta(days=days)).isoformat()


def test_cbr_10_every_launch_checks_again(cfg, capsys):
    assert cellbrowser.check_launch(cfg, "acme", "f1", "claude") is False  # no browser, no opinion
    _on(cfg)
    with pytest.raises(CctError, match="its image does not have it"):
        cellbrowser.check_launch(cfg, "acme", "f1", "opencode")
    _stamp(cfg, _ago(0))
    capsys.readouterr()
    assert cellbrowser.check_launch(cfg, "acme", "f1", "opencode") is True
    assert capsys.readouterr().err == ""
    with pytest.raises(CctError, match="only opencode gets a browser in this version, not claude"):
        cellbrowser.check_launch(cfg, "acme", "f1", "claude")
    # rows that changed behind the setting's back: refused here
    settings.set_value(cfg, "fleet", "f1", "isolation", {**GOOD, "root": True})
    with pytest.raises(CctError, match="Chromium as root"):
        cellbrowser.check_launch(cfg, "acme", "f1", "opencode")
    settings.set_value(cfg, "fleet", "f1", "isolation", GOOD)
    settings.set_value(cfg, "fleet", "f1", "net", {"mode": "full"})
    with pytest.raises(CctError, match="own address"):
        cellbrowser.check_launch(cfg, "acme", "f1", "opencode")


@pytest.mark.parametrize(
    ("stamp", "says", "warns"),
    [
        (_ago(0), "browser 0 days old", False),
        (_ago(-1), "browser 0 days old", False),
        (_ago(13), "browser 13 days old", False),
        (_ago(14), "browser 14 days old: rebuild the image soon", True),
        (_ago(29), "browser 29 days old: rebuild the image soon", True),
        (_ago(30), "browser 30 days old: it will NOT start; rebuild the image", True),
        (_ago(-9), "browser of unknown age: it will NOT start; rebuild the image", True),
        (
            "sqlite,browser:soon",
            "browser of unknown age: it will NOT start; rebuild the image",
            True,
        ),
    ],
)
def test_cbr_11_an_old_browser_warns_and_the_cell_still_starts(cfg, capsys, stamp, says, warns):
    _on(cfg)
    _stamp(cfg, stamp)
    assert cellbrowser.age_text(_eff(cfg), stamp) == says
    assert cellbrowser.check_launch(cfg, "acme", "f1", "opencode") is True
    assert (says in capsys.readouterr().err) is warns
    assert isolation.command(cfg, "isolation", ["acme"], "f1", False) == 0
    assert f"({says})" in capsys.readouterr().out


def test_cbr_12_the_pane_command_refuses_before_any_container(cfg, monkeypatch):
    _on(cfg)
    # the launch reads the HOST's view: the switch counts from the account's own profile only
    (Path(cfg.home) / ".cct").mkdir(exist_ok=True)
    (Path(cfg.home) / ".cct" / "config").write_text("CCT_CELL_BROWSER=on\n")
    monkeypatch.setattr(hostcfg, "account_home", lambda: cfg.home)
    made = []
    monkeypatch.setattr(cr.ContainerRunner, "prepare", lambda *a: made.append(a))
    monkeypatch.setattr(lifecycle, "_container_gate", lambda *a: True)
    monkeypatch.setattr(lifecycle, "_launch_org", lambda *a: "acme")
    eng = SimpleNamespace(name="opencode", command=lambda cfg: ["opencode"])
    name = next(
        n for n, f in vars(lifecycle).items()
        if callable(f) and "THE ONE PANE COMMAND" in (getattr(f, "__doc__", "") or "")
    )  # fmt: skip
    with pytest.raises(CctError, match="its image does not have it"):
        getattr(lifecycle, name)(cfg, "a1", "/w", ["opencode"], eng, {}, {}, "f1")
    assert made == []


def test_cbr_13_the_exec_goes_through_the_key_guard_with_the_browser_registered(cfg):
    box = cr.ContainerRunner(cfg)
    _set(cfg, "on", "model=openrouter", "fetch=off")
    plain = box.wrap(["opencode"], "a1", "acme", "f1", "/w")
    assert cellbrowser.GUARD not in plain and '"mcp"' not in " ".join(plain)
    _set(cfg, "browser=headless", "browser_key=own-capped", "browser_profile=keep")
    argv = box.wrap(["opencode"], "a1", "acme", "f1", "/w")
    at = argv.index(cellbrowser.GUARD)
    assert argv[at : at + 4] == [cellbrowser.GUARD, "--own-capped-key", "--", "env"]
    assert argv[-3:-1] == ["opencode", "-m"]
    conf = next(a for a in argv if a.startswith(sandboxmodel.CONF + "=")).partition("=")[2]
    assert json.loads(conf)["mcp"] == {
        "browser": {
            "type": "local",
            "command": ["cct-browser", "mcp"],
            "enabled": True,
            "environment": {"CCT_BROWSER_MODE": "headless", "CCT_BROWSER_PROFILE": "keep"},
        }
    }
    _set(cfg, "model=local", "browser_key=none")
    assert "--own-capped-key" not in cellbrowser.guard(cfg, "acme", "f1", ["/x/opencode", "-c"])
    assert cellbrowser.guard(cfg, "acme", "f1", ["/x/opencode", "-c"])[-2:] == ["opencode", "-c"]


def test_cbr_13b_the_kept_profile_is_in_no_backup_list():
    from cct import transcriptbackup

    rels = [rel for _, rel in transcriptbackup._ORG_ROOTS]
    rels += [transcriptbackup._OPENCODE_DB, *sum(transcriptbackup._FIND_RELS.values(), ())]
    for rel in rels:
        assert not fnmatch.fnmatch("browser", rel.split("/")[0]), rel


# ---- the image -----------------------------------------------------------------------------------


def test_cbr_14_the_hidden_catalog_row_and_its_epoch(cfg, monkeypatch):
    assert toolscatalog.BROWSER not in isolation.CATALOG
    datetime.date.fromisoformat(toolscatalog.BROWSER_EPOCH)
    tools = ["browser", "sqlite"]
    epoch = toolscatalog.BROWSER_EPOCH
    assert toolscatalog.build_args(tools)["CCT_BROWSER"] == epoch
    assert "CCT_BROWSER" not in toolscatalog.build_args(["sqlite"])
    assert toolscatalog.stamp_text(tools) == f"sqlite,browser:{epoch}"
    assert toolscatalog.stamp_epoch("sqlite") is None is toolscatalog.stamp_epoch(None)
    key = toolscatalog.image_key(tools, {})
    assert f"--build-arg CCT_BROWSER={epoch}" in toolscatalog.build_command("u", tools)
    monkeypatch.setattr(toolscatalog, "BROWSER_EPOCH", "2099-01-01")  # a bump: a new image
    assert toolscatalog.image_key(tools, {}) != key
    assert toolscatalog.image_state(tools, f"sqlite,browser:{epoch}") == "stale"
    _on(cfg, "tools=sqlite")
    assert isolation.image_tools(_eff(cfg)) == ["sqlite", "browser"]
    label = f"--label=cct.tools={toolscatalog.tools_hash(tools)}"
    assert label in cr.run_argv("u", "/o", "/h", {}, sockdir="/s", tools=["sqlite", "browser"])


def test_cbr_15_provisioning_builds_it_and_stops_on_a_claude_login(cfg, tmp_path, monkeypatch):
    etc = tmp_path / "etc" / "org-agent"
    etc.mkdir(parents=True)
    (etc / "Containerfile").write_text("FROM scratch\n")
    monkeypatch.setattr(runnerplan, "_ETC_DIR", str(etc.parent))
    monkeypatch.setattr(runnerplan, "_refuse_dev_tree", lambda cfg: None)
    monkeypatch.setattr(runnerplan, "pick_uid", lambda env: 60001)
    monkeypatch.setattr(runnerplan, "_with_disks", lambda *a: ())

    def steps():
        return runnerplan._plan_steps(
            cfg, "acme", "f1", "acme", "acme--f1", [], "me", 3 * 10**5, None
        )

    _set(cfg, "on", "model=openrouter", "fetch=off")
    assert not [t for t, _ in steps() if "claude login" in t]
    _set(cfg, "browser=headless", "browser_key=own-capped")
    titles = [t for t, _ in steps()]
    at = next(i for i, t in enumerate(titles) if "claude login" in t)
    assert "build the org image" in titles[at + 1]
    build = steps()[at + 1][1]
    assert f"CCT_BROWSER={toolscatalog.BROWSER_EPOCH}" in build
    assert f"browser:{toolscatalog.BROWSER_EPOCH}" in build  # what `age_text` reads back


def _image(name):
    with open(os.path.join(IMAGE, name), encoding="utf-8") as fh:
        return fh.read()


def test_cbr_16_the_recipe_pins_and_runs_no_install_script():
    text = _image("Containerfile")
    assert "npm ci --ignore-scripts" in text and "playwright install" not in text
    want = json.loads(_image("browser-package.json"))["dependencies"]
    lock = json.loads(_image("browser-package-lock.json"))["packages"]
    assert lock[""]["dependencies"] == want
    for name, version in want.items():
        assert re.fullmatch(r"\d+\.\d+\.\d+", version), (name, version)
    for name, pkg in lock.items():
        if name:
            assert pkg["integrity"].startswith("sha512-"), name
            assert pkg["resolved"].startswith("https://registry.npmjs.org/"), name
            assert not pkg.get("hasInstallScript"), name
    policy = json.loads(_image("browser-policy.json"))
    assert policy["MaxConnectionsPerProxy"] < isolation.LIMIT_DEFAULTS["conns"]
    assert policy["DnsOverHttpsMode"] == "off" and policy["QuicAllowed"] is False


def test_cbr_17_the_builders_script_takes_only_a_date(tmp_path):
    text = open(os.path.join(ROOT, "etc", "imgbuild", "cct-image-publish")).read()
    assert '--build-arg CCT_BROWSER="$CCT_BROWSER"' in text
    block = re.search(r"^CCT_BROWSER=.*?^esac$", text, re.DOTALL | re.MULTILINE)[0]
    args = tmp_path / "cct-image-args"
    for line, rc in (
        ("CCT_BROWSER=2026-12-26\n", 0), ("CCT_APT=\n", 0), ("CCT_BROWSER=1 --x\n", 65),
    ):  # fmt: skip
        args.write_text(line)
        sh = f"set -eu\nstage={tmp_path}\n{block}\n"
        assert subprocess.run(["sh", "-c", sh], check=False).returncode == rc, line
    block = re.search(r"^CCT_DESKTOP=.*?^esac$", text, re.DOTALL | re.MULTILINE)[0]
    assert '--build-arg CCT_DESKTOP="$CCT_DESKTOP"' in text
    for line, rc in (("CCT_DESKTOP=on\n", 0), ("CCT_APT=\n", 0), ("CCT_DESKTOP=on --x\n", 65)):
        args.write_text(line)
        sh = f"set -eu\nstage={tmp_path}\n{block}\n"
        assert subprocess.run(["sh", "-c", sh], check=False).returncode == rc, line


def test_cbr_18_the_preset_and_the_brief(capsys):
    assert isolation.cell_profile(["show", "browser", "acme"], "f1") == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("cct org set-isolation acme --fleet f1 on model=local fetch=off")
    assert "rate=60 hostrate=20" in out[0] and "browser_key=none" in out[0]
    assert out[1:3] == [
        "cct org set-net acme --fleet f1 web-vpn", "cct org set-limits acme --fleet f1 mem=6G",
    ]  # fmt: skip
    # the higher caps are never a line that runs when the recipe is pasted
    assert [x for x in out if "rate=240" in x] == [
        "# cct org set-isolation acme --fleet f1 rate=240 hostrate=60"
    ]
    assert all(x.startswith("# ") for x in out[3:]) and out[-1] == f"# brief: {cellbrowser.BRIEF}"
    brief = " ".join(open(cellbrowser.BRIEF, encoding="utf-8").read().replace("*", "").split())
    assert "A page can steer this agent." in brief
    assert "Do not give a browser cell anything a stranger must not have" in brief
    assert "stay on disk until a person removes them" in brief


# ---- the launcher in the image (node, a fake MCP server) -----------------------------------------


@pytest.fixture
def box(tmp_path):
    """The image's /usr/local/lib/cct-browser, with a server that prints what it was given."""
    lib = tmp_path / "lib"
    server = lib / "node_modules" / "@playwright" / "mcp"
    server.mkdir(parents=True)
    shutil.copy(os.path.join(IMAGE, "cct-browser.js"), lib)
    (server / "cli.js").write_text(
        "const fs = require('fs');\n"
        "console.log(JSON.stringify({args: process.argv.slice(2), env: process.env,"
        " config: JSON.parse(fs.readFileSync(process.argv[3], 'utf8'))}));\n"
    )
    fake = lib / "node_modules" / "playwright"
    fake.mkdir()
    (fake / "index.js").write_text("exports.chromium = {launch: async (o) => o};\n")
    (lib / "epoch").write_text(_ago(1).partition(":")[2] + "\n")

    def run(*args, **env):
        base = {"HOME": str(tmp_path / "state"), "PATH": "/usr/bin:/bin"}
        return subprocess.run(
            [NODE, str(lib / "cct-browser.js"), *args],
            capture_output=True, text=True, check=False, env={**base, **env}, timeout=30,
        )  # fmt: skip

    return SimpleNamespace(run=run, lib=lib, state=tmp_path / "state" / "browser")


def test_cbr_19_mcp_over_stdio_with_the_fixed_configuration(box):
    r = box.run(
        "mcp", PLAYWRIGHT_MCP_PORT="9", PLAYWRIGHT_MCP_CDP_ENDPOINT="x", NODE_OPTIONS="", DEBUG="*"
    )
    got = json.loads(r.stdout)
    assert got["args"] == ["--config", str(box.state / "mcp.json")]
    assert not [
        k for k in got["env"] if k.startswith("PLAYWRIGHT") or k in ("NODE_OPTIONS", "DEBUG")
    ]
    conf = got["config"]
    assert "server" not in conf and conf["webmcp"] is False  # no port; no tools from a page
    launch = conf["browser"]["launchOptions"]
    assert launch["proxy"] == {"server": cr.PROXY, "bypass": "<-loopback>"}
    assert launch["chromiumSandbox"] is False and launch["headless"] is True
    assert "--disable-quic" in launch["args"]
    assert not [a for a in launch["args"] if "remote-debugging" in a]
    assert conf["browser"]["isolated"] is True and "userDataDir" not in conf["browser"]
    assert conf["outputDir"] == str(box.state / "output")
    keep = json.loads(box.run("config", CCT_BROWSER_PROFILE="keep").stdout)["browser"]
    assert keep["userDataDir"] == str(box.state / "profile") and "isolated" not in keep


def test_cbr_20_dev_ports_open_by_name_after_the_loopback_rule(box):
    script = box.lib / "s.js"
    script.write_text("require('cct-browser').launch().then((o) => console.log(JSON.stringify(o)))")
    bypass = lambda r: json.loads(r.stdout)["proxy"]["bypass"]  # noqa: E731
    assert bypass(box.run("run", str(script))) == "<-loopback>"
    # Chromium lets a LATER rule win, so the closed rule stands first
    got = box.run("run", "--dev", "3000,5173", str(script))
    assert bypass(got) == "<-loopback>,localhost:3000,localhost:5173"
    box.state.mkdir(parents=True)
    (box.state / "dev-ports").write_text("8080\n")
    saved = json.loads(box.run("config").stdout)["browser"]["launchOptions"]["proxy"]["bypass"]
    assert saved == "<-loopback>,localhost:8080"
    for bad in ("3128", "18793", "4567", "80", "99999", "3000;*", "", "x"):
        r = box.run("run", "--dev", bad, str(script), CCT_MODEL_FWD="127.0.0.1:4567")
        assert r.returncode == 64 and "not a dev port" in r.stderr, bad


def test_cbr_21_an_old_or_unreadable_browser_does_not_start(box):
    script = box.lib / "s.js"
    script.write_text("require('cct-browser').launch().then(() => console.log('started'))")
    epoch = box.lib / "epoch"
    for days, rc in ((13, 0), (14, 0), (29, 0), (30, 78), (-9, 78)):
        epoch.write_text(_ago(days).partition(":")[2])
        for args in (["mcp"], ["run", str(script)]):
            r = box.run(*args)
            assert r.returncode == rc, (days, args, r.stderr)
            assert ("ask for a rebuild" in r.stderr) is (days in (14, 29)), days
    for text in ("", "yesterday", "2026-13-45"):
        epoch.write_text(text)
        assert box.run("mcp").returncode == 78, text
    epoch.unlink()
    r = box.run("mcp")
    assert r.returncode == 78 and "of unknown age" in r.stderr
    days = re.search(r"WARN_DAYS = (\d+), MAX_DAYS = (\d+)", _image("cct-browser.js")).groups()
    assert tuple(map(int, days)) == (cellbrowser.WARN_DAYS, cellbrowser.MAX_DAYS)


def test_cbr_22_usage(box):
    for args in (
        [],
        ["nope"],
        ["mcp", "--port", "9"],
        ["config", "x"],
        ["run"],
        ["run", "--dev", "3000"],
    ):
        assert box.run(*args).returncode == 64, args


# ---- browser=desktop -----------------------------------------------------------------------------


def test_cbr_30_a_desktop_is_one_step_looser_with_the_same_refusals(cfg, monkeypatch, capsys):
    _on(cfg)
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "under an agent")
    _refused(cfg, lambda: _set(cfg, "browser=desktop"), "gives the cell's browser a desktop")
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "")
    assert _set(cfg, "browser=desktop") == 0
    _refused(cfg, lambda: _set(cfg, "root=on"), "Chromium as root")
    _refused(cfg, lambda: _set(cfg, "model=openrouter"), "OpenRouter key")
    _stamp(cfg, _ago(0))  # the image of a headless cell
    with pytest.raises(CctError, match="browser=desktop, but its image does not have it"):
        cellbrowser.check_launch(cfg, "acme", "f1", "opencode")
    _stamp(cfg, _ago(0) + ",desktop\n")
    assert cellbrowser.check_launch(cfg, "acme", "f1", "opencode") is True
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "under an agent")
    assert _set(cfg, "browser=headless") == 0  # a tightening


def test_cbr_31_the_desktop_row(cfg):
    _on(cfg, "tools=sqlite")
    _set(cfg, "browser=desktop")
    tools = isolation.image_tools(_eff(cfg))
    assert tools == ["sqlite", "browser", "desktop"]
    epoch = toolscatalog.BROWSER_EPOCH
    assert toolscatalog.stamp_text(tools) == f"sqlite,browser:{epoch},desktop"
    args = toolscatalog.build_args(tools)
    assert (args["CCT_BROWSER"], args["CCT_DESKTOP"]) == (epoch, "on")
    assert "CCT_DESKTOP" not in toolscatalog.build_args(["browser"])
    assert toolscatalog.image_key(tools, {}) != toolscatalog.image_key(["sqlite", "browser"], {})
    label = f"--label=cct.tools={toolscatalog.tools_hash(tools)}"
    assert label in cr.run_argv("u", "/o", "/h", {}, sockdir="/s", tools=tools)
    assert "${CCT_DESKTOP:+chromium tigervnc-standalone-server}" in _image("Containerfile")


@pytest.fixture
def desk(box, tmp_path):
    """The launcher of a desktop image, with an X server that only records how it was started."""
    js, x = box.lib / "cct-browser.js", tmp_path / "x"
    x.mkdir()
    server = x / "Xtigervnc"
    server.write_text(
        f'#!/bin/sh\necho "$@" >> {x}/argv\nenv > {x}/env\nsleep 0.3\n'
        f"touch {x}/X1 {x}/view/rfb.sock\necho $$ > {x}/lock\nexec sleep 60\n"
    )
    server.chmod(0o755)
    text = js.read_text()
    for real, fake in (
        ("/usr/bin/Xtigervnc", server), ("/tmp/.X11-unix/X1", x / "X1"),
        ("/tmp/.X1-lock", x / "lock"), ("/tmp/cct-view/rfb.sock", x / "view" / "rfb.sock"),
    ):  # fmt: skip
        assert text.count(f'"{real}"') == 1
        text = text.replace(f'"{real}"', f'"{fake}"')
    js.write_text(text)
    (box.lib / "desktop").write_text("")
    box.x = x
    yield box
    if (x / "lock").exists():
        os.kill(int((x / "lock").read_text()), signal.SIGKILL)


def test_cbr_32_the_desktop_starts_once_and_has_no_port(desk):
    r = desk.run("mcp", CHROMIUM_FLAGS="--no-proxy-server", CCT_BROWSER_MODE="desktop")
    got = json.loads(r.stdout)
    launch = got["config"]["browser"]["launchOptions"]
    assert launch["executablePath"] == "/usr/lib/chromium/chromium" and launch["headless"] is False
    assert launch["proxy"]["bypass"] == "<-loopback>" and launch["proxy"]["server"] == cr.PROXY
    assert got["env"]["DISPLAY"] == ":1" and "CHROMIUM_FLAGS" not in got["env"]
    assert desk.run("mcp").returncode == 0  # the server runs already
    (argv,) = (desk.x / "argv").read_text().splitlines()
    flags = argv.split()
    for flag in ("-rfbport=-1", "-rfbunixmode=0600", "-AcceptCutText=0", "-SendCutText=0",
                 "-AcceptSetDesktopSize=0", f"-rfbunixpath={desk.x}/view/rfb.sock"):  # fmt: skip
        assert flag in flags, flag
    assert "-nolisten tcp" in argv and "CHROMIUM_FLAGS" not in (desk.x / "env").read_text()
    assert (desk.x / "view").stat().st_mode & 0o777 == 0o700


def test_cbr_40_who_may_be_watched(cfg, monkeypatch):
    def why(org="acme", fleet="f1"):
        return cellbrowser.view_refusal(cfg, org, fleet)

    def private(value):
        settings.set_value(cfg, "fleet", "f1", "private", value)

    assert why() == "the cell has no desktop"  # no isolation at all
    _on(cfg)
    assert why() == "the cell has no desktop"  # headless
    _set(cfg, "browser=desktop")
    assert why() == ""
    assert why(org="other") == why(fleet="f2") == why(fleet="") == "no such cell"
    for value in ({"on": True}, {}, {"on": "false"}, {"on": 0}, {"on": None}):
        private(value)
        assert why() == "the fleet is private", value
    private({"on": False})
    assert why() == ""
    _set(cfg, "off")
    assert why() == "the cell has no desktop"
    _set(cfg, "on")
    monkeypatch.setitem(cfg.env, "CCT_CELL_BROWSER", "off")
    assert why() == "the cell may not have a browser now"
    monkeypatch.setitem(cfg.env, "CCT_CELL_BROWSER", "on")
    monkeypatch.setattr(settings, "rows", lambda cfg: 1 / 0)
    assert why() == "the cell's settings cannot be read"


def test_cbr_41_the_view_hop_has_only_fixed_words(cfg):
    _on(cfg, "browser=desktop")
    user = runnerplan.user_of(isolation.cell_name(cfg, "acme", "f1"))
    want = ["sudo", "-n", "-u", user, runnerplan.ENTER, "--view"]
    assert cellbrowser.view_argv(cfg, "acme", "f1") == want


def test_cbr_32b_two_starters_make_one_server(desk):
    env = {"HOME": str(desk.state.parent), "PATH": "/usr/bin:/bin"}
    argv = [NODE, str(desk.lib / "cct-browser.js"), "mcp"]
    out = subprocess.DEVNULL
    both = [subprocess.Popen(argv, env=env, stdout=out, stderr=out) for _ in range(2)]
    assert [p.wait(timeout=30) for p in both] == [0, 0]
    assert len((desk.x / "argv").read_text().splitlines()) == 1
    assert not os.path.lexists(desk.x / "view" / "starting")


def test_cbr_32d_a_server_without_its_sockets_yet_is_waited_for(desk):
    (desk.x / "Xtigervnc").write_text(
        f'#!/bin/sh\necho "$@" >> {desk.x}/argv\necho $$ > {desk.x}/lock\nsleep 1\n'
        f"touch {desk.x}/X1 {desk.x}/view/rfb.sock\nexec sleep 60\n"
    )
    env = {"HOME": str(desk.state.parent), "PATH": "/usr/bin:/bin"}
    argv = [NODE, str(desk.lib / "cct-browser.js"), "mcp"]
    one = subprocess.Popen(argv, env=env, stdout=subprocess.DEVNULL)
    end = time.monotonic() + 20
    while not (desk.x / "lock").exists() and time.monotonic() < end:
        time.sleep(0.01)
    assert not (desk.x / "X1").exists()
    assert desk.run("mcp").returncode == 0
    assert (desk.x / "X1").exists()  # the second one came back only now
    assert one.wait(timeout=30) == 0 and len((desk.x / "argv").read_text().splitlines()) == 1


def test_cbr_32c_what_a_dead_server_or_starter_left_does_not_block(desk):
    gone = subprocess.Popen(["true"])
    gone.wait()
    (desk.x / "view").mkdir(mode=0o700)
    for lock in ("", "0", "1\n", "x", f"{gone.pid}\n"):  # "" and 0 would ask about the asker itself
        (desk.x / "lock").write_text(lock)
        (desk.x / "view" / "starting").symlink_to(str(gone.pid))
        assert desk.run("mcp").returncode == 0, lock
        assert not os.path.lexists(desk.x / "view" / "starting")
        os.kill(int((desk.x / "lock").read_text()), signal.SIGKILL)
        (desk.x / "lock").unlink()
    assert len((desk.x / "argv").read_text().splitlines()) == 5


def test_cbr_33_an_image_without_a_desktop_says_so(box):
    r = box.run("mcp", CCT_BROWSER_MODE="desktop")
    assert r.returncode == 78 and "no desktop" in r.stderr


def test_cbr_34_a_desktop_that_does_not_start_is_an_error(desk):
    js = desk.lib / "cct-browser.js"
    text = js.read_text()
    assert text.count("Date.now() + 10000") == 1
    js.write_text(text.replace("Date.now() + 10000", "Date.now() + 100"))
    (desk.x / "Xtigervnc").unlink()
    r = desk.run("mcp")
    assert r.returncode == 70 and "the desktop did not start" in r.stderr and r.stdout == ""
    assert not os.path.lexists(desk.x / "view" / "starting")
    (desk.x / "view" / "starting").symlink_to(str(os.getpid()))  # a living starter: wait, not start
    assert desk.run("mcp").returncode == 70
    assert os.path.lexists(desk.x / "view" / "starting")


def _view(tmp, path):
    text = _image("cct-view")
    assert text.count("/tmp/cct-view/rfb.sock") == 1
    js = os.path.join(tmp, "cct-view.js")
    with open(js, "w", encoding="utf-8") as fh:
        fh.write(text.replace("/tmp/cct-view/rfb.sock", path))
    pipe = subprocess.PIPE
    return subprocess.Popen([NODE, js], stdin=pipe, stdout=pipe, stderr=subprocess.DEVNULL)


def test_cbr_35_cct_view_is_a_plain_pipe_and_ends_with_either_side(short):
    path = os.path.join(short, "r.sock")
    with _view(short, path) as p:  # no desktop
        assert p.communicate(timeout=20)[0] == b"" and p.returncode == 69
    with socket.socket(socket.AF_UNIX) as srv:
        srv.bind(path)
        srv.listen(1)
        srv.settimeout(20)
        blob = bytes(range(256)) * 4  # binary: a terminal in between would change it
        for closer in ("viewer", "desktop"):
            with _view(short, path) as p:
                conn, _ = srv.accept()
                conn.settimeout(20)
                p.stdin.write(blob)
                p.stdin.flush()
                assert conn.recv(len(blob), socket.MSG_WAITALL) == blob
                conn.sendall(blob)
                assert p.stdout.read(len(blob)) == blob
                (p.stdin if closer == "viewer" else conn).close()
                assert p.wait(timeout=20) == 0, closer
                conn.close()


# ---- the key guard in the image (sh, a fake first process) ---------------------------------------


@pytest.mark.parametrize(
    ("held", "own", "rc"),
    [
        ("HOME=/state", False, 0),
        ("HOME=/state\0CLAUDE_CODE_OAUTH_TOKEN=x", False, 78),
        ("HOME=/state\0CLAUDE_CODE_OAUTH_TOKEN=x", True, 78),  # no word of the human opens this
        ("HOME=/state\0OPENROUTER_API_KEY=x", False, 78),
        ("HOME=/state\0MISTRAL_API_KEY=x", False, 78),
        ("HOME=/state\0CCT_FETCH_TOKEN=x", False, 78),
        ("HOME=/state\0OPENROUTER_API_KEY=x", True, 0),
        ("HOME=/state\0OPENROUTER_API_KEY=", False, 0),  # set but empty: no key
        ("NOTE=a\nOPENROUTER_API_KEY=x", False, 0),  # text inside another value
        ("", False, 78),
        (None, False, 78),
    ],
)
def test_cbr_23_the_guard_judges_the_keys_really_in_the_box(tmp_path, held, own, rc):
    init = tmp_path / "environ"
    if held is not None:
        init.write_text(held + ("\0" if held else ""))
    text = _image("cct-browser-guard")
    assert text.count("/proc/1/environ") == 1
    guard = tmp_path / "guard"
    guard.write_text(text.replace("/proc/1/environ", str(init)))
    argv = ["sh", str(guard), *(["--own-capped-key"] if own else []), "--", "echo", "started"]
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}
    r = subprocess.run(argv, capture_output=True, text=True, check=False, env=env)
    assert (r.returncode, r.stdout) == (rc, "started\n" if rc == 0 else ""), r.stderr
    if rc == 0 and not own:  # the same key handed to the agent only, not to the first process
        r = subprocess.run(
            argv, capture_output=True, check=False, env={**env, "CCT_FETCH_TOKEN": "x"}
        )
        assert r.returncode == 78
    assert subprocess.run(["sh", str(guard), "echo"], check=False, env=env).returncode == 64


LOGINS = (".claude/.credentials.json", ".codex/auth.json", ".local/share/opencode/auth.json")


@pytest.mark.parametrize("own", [False, True])
@pytest.mark.parametrize("name", LOGINS)
def test_cbr_23b_a_login_file_in_the_state_folder_is_always_refused(tmp_path, name, own):
    init = tmp_path / "environ"
    init.write_text("HOME=/state\0")
    guard = tmp_path / "guard"
    guard.write_text(_image("cct-browser-guard").replace("/proc/1/environ", str(init)))
    argv = ["sh", str(guard), *(["--own-capped-key"] if own else []), "--", "echo", "started"]
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path / "state")}

    def start():
        return subprocess.run(argv, capture_output=True, text=True, check=False, env=env)

    assert start().returncode == 0  # absent
    login = tmp_path / "state" / name
    login.parent.mkdir(parents=True)
    login.write_text("")
    assert start().returncode == 0
    login.write_text('{"k": "SENTINEL"}')
    r = start()
    assert (r.returncode, r.stdout) == (78, "")
    assert str(login) in r.stderr and "moves the file out" in r.stderr
    assert "do not delete" in r.stderr and "SENTINEL" not in r.stderr
    login.write_text("{}\n")  # opencode's file without a login
    assert start().returncode == (0 if "opencode" in name else 78)


# ---- loopback, as the browser asks for it --------------------------------------------------------

SPELLINGS = (
    "localhost",
    "x.localhost",
    "127.0.0.1",
    "127.0.0.2",
    "[::1]",
    "::1",
    "0.0.0.0",  # noqa: S104 -- a target a page may ask for, nothing binds it
    "127.1",
)


@pytest.mark.parametrize("host", SPELLINGS)
def test_cbr_24_the_broker_refuses_every_spelling_of_loopback(host):
    ips = {"home_ips": ["198.51.100.1"], "exit_ips": ["198.51.100.2"]}
    for port in (80, 443, 3000):
        row = {"mode": "allowlist", "allow": ["example.com:443", "127.0.0.1:18793"]}
        assert egressbroker.decide(row, host, port, ["127.0.0.1"])[0] == [], (host, port)
        got = vpnrules.decide_vpn(host, port, ["127.0.0.1"], ports=[80, 443, 3000], **ips)
        assert got[0] == [], (host, port)


@pytest.fixture
def short():
    """A unix socket path has a length limit that tmp_path can pass."""
    with tempfile.TemporaryDirectory(prefix="cbr-") as d:
        yield d


@pytest.mark.parametrize("host", SPELLINGS[:5])
@pytest.mark.parametrize(
    "ask", ["GET http://{h}:18793/v1/models HTTP/1.1", "CONNECT {h}:3000 HTTP/1.1"]
)
def test_cbr_25_a_page_asking_the_live_broker_for_loopback_gets_nothing(cfg, short, host, ask):
    """A plain request and a websocket (Chromium sends CONNECT for `ws://`), in both open modes."""
    dialled = []
    _on(cfg)
    for mode in ("allowlist", "web-vpn"):
        row = {"mode": mode, "allow": ["127.0.0.1:18793"], "ports": [80, 443]}
        settings.set_value(cfg, "fleet", "f1", "net", row)
        srv = _broker(cfg, dialled, short)
        try:
            with socket.socket(socket.AF_UNIX) as s:
                s.settimeout(10)
                s.connect(srv.server_address)
                s.sendall(f"{ask.format(h=host)}\r\nHost: {host}\r\n\r\n".encode())
                resp = http.client.HTTPResponse(s)
                resp.begin()
            assert resp.status in (403, 405), (mode, host, ask, resp.read())
        finally:
            srv.shutdown()
            srv.server_close()
    assert dialled == []


def _broker(cfg, dialled, tmp):
    """The real broker and the real web-vpn rules; every way out only records that it was used."""
    vpn = vpnupstream.Upstream(cfg, connect=dialled.append, check=lambda: "")
    vpn.home_ips, vpn.exit_ips = frozenset(["198.51.100.1"]), frozenset(["198.51.100.2"])
    srv = egressbroker.Broker(
        os.path.join(tmp, "p.sock"), cfg, "acme", lambda h, p: ["127.0.0.1"],
        lambda a, p: dialled.append((a, p)), "f1", vpn,
    )  # fmt: skip
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    return srv
