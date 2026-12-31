"""P1 sbie: per-box per-exe internet exception (a party app in Cell_44). Fakes only: config parse,
render, ini check, loaded check, launch path (skip block, request internet_only), spool request,
the helper's refusal rules (text checks: no PowerShell on the CI hosts), boxd audit."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest
from test_sbie_grace import Procs, Time
from test_sbie_live import conf_of, loaded
from test_sbie_w2 import FW, ITEM, Run, mk, tree

from plugins.sbie import (
    sbiecfg,
    sbieflow,
    sbieiso,
    sbielive,
    sbiemain,
    sbienames,
    sbienet,
    sbieroots,
    sbieschema,
)

ETC = Path(__file__).resolve().parent.parent / "plugins" / "sbie" / "etc"
TEMPLATE = (ETC / "Cell.ini.template").read_text()
SID = "S-1-5-21-1-2-3-1001"
JB = "The Example Party App 3.exe"
JBP = rf"D:\CellApps\jb\{JB}"
SHA = hashlib.sha256(b"x").hexdigest()
GOOD = [{"box": "Cell_44", "path": JBP, "sha256": SHA, "why": "approved: rooms on rooms.example"}]
EXC = sbienet.parse(GOOD)[0]
ROOTS = sbieroots.DEFAULT_ROOTS  # the layout these inis are rendered for: required, never built in
# the block the ini below is rendered for (boxd needs it: there is no built-in layout)
ROOTS_BLOCK = {
    "roots": {
        "stage_root": r"D:\CellStage",
        "apps_root": r"D:\CellApps",
        "box_root": r"D:\Sandbox",
    }
}


def sections(text):
    return sbieiso.parse_sections(text)


# ---- config ------------------------------------------------------------------------------------


def entry(name="a.exe", **over):
    return {"box": "Cell_44", "path": rf"D:\CellApps\g\{name}", "sha256": SHA, **over}


def test_parse_accepts_the_one_allowlisted_pair():
    got, err = sbienet.parse(GOOD)
    assert err == "" and got == (sbienet.NetExc("Cell_44", JBP, SHA, GOOD[0]["why"]),)
    assert sbienet.parse(None) == ((), "")
    assert got[0].exe == JB
    assert sbienet.parse([entry(box="Cell_01")])[0][0].why == ""


@pytest.mark.parametrize(
    "raw",
    [
        "x",
        {"box": "Cell_44"},
        [1],
        [entry(extra=1)],
        [{"box": "Cell_44", "exe": "a.exe"}],  # the old form: a bare name the cell can choose
        [entry(exe="a.exe")],
        [entry(box="cell_44")],
        [entry(box="Cell_4")],
        [entry(box=4)],
        [entry(path=None)],
        [entry(path=5)],
        [entry(path="a.exe")],
        [entry(path=r"D:\a.exe")],  # in no folder
        [entry(path=r"\\srv\share\a.exe")],
        [entry(path="D:/CellApps/a.exe")],
        [entry(path=r"D:\CellApps\..\a.exe")],
        [entry(path=r"D:\CellApps\\g\a.exe")],
        [entry(path=r"D:\CellApps\g:s\a.exe")],
        [entry("*.exe")],
        [entry("a.com")],
        [entry("a,y.exe")],
        [entry(".exe")],
        [entry("a?.exe")],
        [entry("a.exe\n")],
        [entry("\\".join(["g" * 90] * 5) + ".exe")],  # over 400 characters
        [entry(sha256=None)],
        [entry(sha256="ab")],
        [entry(sha256=SHA.upper())],
        [entry(why="x" * 121)],
        [entry(why="a\nb")],
        [entry(why=3)],
        [entry(), entry("A.EXE")],
        [entry(), entry(r"other\a.exe")],  # one name, two files: Sandboxie cannot tell them apart
        [entry(f"{i}.exe") for i in range(sbienet.MAX_EXCEPTIONS + 1)],
    ],
)
def test_parse_refuses_the_whole_list_on_any_bad_entry(raw):
    got, err = sbienet.parse(raw)
    assert got == () and err.startswith("network_exceptions")


def test_load_config_gpu_url_is_empty_unless_the_file_names_one(tmp_path):
    path = tmp_path / "config.json"
    path.write_text("{}")
    assert sbiecfg.load_config(str(path)).gpu_url == ""
    off = sbiemain._start_record(sbiecfg.load_config(str(path)), False)
    assert off["gpu_hold"] == "off (no gpu_url)"
    path.write_text('{"gpu_url": "https://host.example/state"}')
    assert sbiecfg.load_config(str(path)).gpu_url == "https://host.example/state"
    assert "gpu_hold" not in sbiemain._start_record(sbiecfg.load_config(str(path)), False)


def test_load_config_carries_the_exceptions_or_none_when_bad(tmp_path):
    f = tmp_path / "config.json"
    f.write_text(json.dumps({"network_exceptions": GOOD}))
    cfg = sbiecfg.load_config(str(f))
    assert cfg.network_exceptions == EXC and cfg.network_exceptions_error == ""
    f.write_text(json.dumps({"network_exceptions": [{"box": "Cell_44", "exe": "x.exe"}]}))
    cfg = sbiecfg.load_config(str(f))
    assert (
        cfg.network_exceptions == ()
        and "an object with box, path, sha256" in cfg.network_exceptions_error
    )
    assert sbiecfg.load_config(str(tmp_path / "none")).network_exceptions == ()


# ---- render ------------------------------------------------------------------------------------


def test_render_adds_the_allow_line_to_that_box_only_next_to_block_all():
    text = sbieiso.render(TEMPLATE, count=48, sid=SID, exceptions=EXC)
    secs = sections(text)
    for name, items in secs.items():
        allow = [v for k, v in items if k == "allownetworkaccess"]
        assert allow == (["*,n", f"{JB},y"] if name == "Cell_44" else ["*,n"]), name
    assert text.count(",y") == 1 and "@NETEXC@" not in text
    # the allow line follows the block-all line directly
    assert f"AllowNetworkAccess=*,n\nAllowNetworkAccess={JB},y\n" in text
    assert sbieiso.check_ini_text(text, exceptions=EXC) == []


def test_render_without_exceptions_has_no_allow_line_and_no_blank_line():
    text = sbieiso.render(TEMPLATE, count=3, sid=SID)
    assert ",y" not in text and "@NETEXC@" not in text
    names = sbieiso.drive_names(sbieroots.DEFAULT_ROOTS)
    assert text.count("\n\n") == (0 if names else 3)  # one per box, from the empty names list
    assert sbieiso.check_ini_text(text) == []


def test_the_cli_reads_the_exceptions_from_config_json(tmp_path):
    cfg = tmp_path / "config.json"
    tpl = tmp_path / "t.ini"
    tpl.write_text(TEMPLATE)
    out = []
    cfg.write_text(json.dumps({**ROOTS_BLOCK, "network_exceptions": GOOD}))
    assert (
        sbieiso.main(
            ["render", str(tpl), "--config", str(cfg), "--count", "44", "--sid", SID], out.append
        )
        == 0
    )
    assert out[0].count(",y") == 1
    cfg.write_text(json.dumps({**ROOTS_BLOCK, "network_exceptions": "x"}))
    out.clear()
    assert sbieiso.main(["render", str(tpl), "--config", str(cfg)], out.append) == 2
    assert out[0].startswith("render: network_exceptions")


# ---- the ini check -----------------------------------------------------------------------------


def with_line(text, box, line):
    return text.replace(f"[{box}]\n", f"[{box}]\n{line}\n", 1)


def test_the_ini_check_refuses_any_allow_line_that_is_not_the_allowlisted_pair():
    base = sbieiso.render(TEMPLATE, count=48, sid=SID, exceptions=EXC)
    assert sbieiso.check_ini_text(base, exceptions=EXC) == []
    # without the allowlist the very same ini is refused (boxd's config alone decides)
    got = sbieiso.check_ini_text(base)
    assert got == [
        "Cell_44: AllowNetworkAccess=The Example Party App 3.exe,y is not an allowlisted "
        "network exception"
    ]
    for box, line in (
        ("Cell_43", f"AllowNetworkAccess={JB},y"),  # the right exe in another box
        ("Cell_44", "AllowNetworkAccess=other.exe,y"),  # another exe in the right box
        ("Cell_01", "AllowNetworkAccess=y"),  # template-wide style
        ("Cell_01", "AllowNetworkAccess=*,y"),
    ):
        bad = sbieiso.check_ini_text(with_line(base, box, line), exceptions=EXC)
        assert [p for p in bad if "not an allowlisted" in p and p.startswith(box)], (box, line)


def test_the_ini_check_wants_the_line_and_the_block_all():
    plain = sbieiso.render(TEMPLATE, count=48, sid=SID)
    assert sbieiso.check_ini_text(plain, exceptions=EXC) == [
        f"Cell_44: missing AllowNetworkAccess={JB},y"
    ]
    no_block = plain.replace("AllowNetworkAccess=*,n\n", "", 1)
    assert sbieiso.check_ini_text(no_block) == ["Cell_01: missing AllowNetworkAccess=*,n"]


def test_boxd_start_check_and_audit_follow_config_json(tmp_path, monkeypatch):
    monkeypatch.setattr(sbienames.Names, "same_dir", lambda _self, _path: True)
    data = tmp_path / "data"
    data.mkdir()
    sb = tmp_path / "Sandboxie.ini"
    sb.write_text(sbieiso.render(TEMPLATE, count=48, sid=SID, exceptions=EXC), encoding="utf-16")
    (data / "config.json").write_text(json.dumps({**ROOTS_BLOCK, "network_exceptions": GOOD}))
    assert sbiemain.ini_problems(str(sb), str(data)) == []
    # the allowlist removed: the ini line is now refused
    (data / "config.json").write_text(json.dumps(ROOTS_BLOCK))
    assert "not an allowlisted" in sbiemain.ini_problems(str(sb), str(data))[0]
    (data / "config.json").write_text(
        json.dumps({**ROOTS_BLOCK, "network_exceptions": [{"box": "x"}]})
    )
    got = sbiemain.ini_problems(str(sb), str(data))
    assert got[0].startswith("config.json network_exceptions[0]") and len(got) > 1
    # one audit line per exception
    recs = []
    sbiemain.audit_exceptions(sbiecfg.BoxdConfig(network_exceptions=EXC), recs.append)
    assert recs == [{"verb": "start", "ok": True, "note": "network_exception", "box": "Cell_44",
                     "path": JBP, "sha256": SHA, "why": GOOD[0]["why"]}]  # fmt: skip
    sbiemain.audit_exceptions(sbiecfg.BoxdConfig(), recs.append)
    assert len(recs) == 1


# ---- what the driver loaded --------------------------------------------------------------------


def conf_with(box, allow):
    rules = {
        (box, "FileRootPath"): [sbieroots.DEFAULT_ROOTS.box(box)],
        (box, "ClosedKeyPath"): [sbielive.PROBE_KEY],
        (box, "WriteKeyPath"): [f"\\REGISTRY\\USER\\{SID}_classes"],
        (box, "AllowNetworkAccess"): allow,
    }
    return conf_of(rules)


def test_loaded_check_accepts_block_all_and_only_the_allowlisted_pair():
    assert sbielive.live_problems(loaded(), "Cell_01", ROOTS) == []  # no value loaded at all: fine
    p = conf_with("Cell_01", ["*,n"])
    assert sbielive.live_problems(p, "Cell_01", ROOTS, exceptions=EXC) == []
    ok = conf_with("Cell_44", ["*,n", JB.lower() + ",y"])
    assert sbielive.live_problems(ok, "Cell_44", ROOTS, exceptions=EXC) == []


def test_loaded_check_refuses_an_unlisted_or_missing_allow_line():
    bad = sbielive.live_problems(conf_with("Cell_44", ["*,n", f"{JB},y"]), "Cell_44", ROOTS)
    assert bad == [
        f"Cell_44: loaded AllowNetworkAccess={JB},y is not an allowlisted network exception"
    ]
    other = conf_with("Cell_43", ["*,n", f"{JB},y", "y"])
    assert len(sbielive.live_problems(other, "Cell_43", ROOTS, exceptions=EXC)) == 2
    gone = sbielive.live_problems(conf_with("Cell_44", ["*,n"]), "Cell_44", ROOTS, exceptions=EXC)
    assert gone == [f"Cell_44: loaded config lacks AllowNetworkAccess={JB.casefold()},y"]


def test_the_not_loaded_and_check_wrappers_pass_the_exceptions():
    ok = conf_with("Cell_44", ["*,n", f"{JB},y"])
    assert sbielive.not_loaded(ok, ["Cell_44"], list, ROOTS, exceptions=EXC) == []
    assert sbielive.not_loaded(ok, ["Cell_44"], list, ROOTS) != []

    class Api:
        conf = staticmethod(ok)

        @staticmethod
        def boxes():
            return ["Cell_44"]

    got = sbielive.check(Api, "t", lambda c: (0, ""), sbieroots.DEFAULT_ROOTS, None, exceptions=EXC)
    assert got == []


# ---- launch ------------------------------------------------------------------------------------


class NetFW(FW):
    def __init__(self):
        super().__init__()
        self.net = []

    def internet_only(self, box, exe_path):
        self.net.append((box, exe_path))


def launcher(tmp_path, exe, exceptions, fw=None):
    root = tmp_path / "br"
    tree(root, {f"drive/D/CellApps/g/bin/{exe}": b"x"})
    tm = Time()
    fw = fw or NetFW()
    inst, _ = mk(
        tmp_path, runner=Run(root), firewall=fw, procs=Procs(0, rf"D:\CellApps\g\bin\{exe}"),
        sleep=tm.sleep, now=tm.now,
        config=sbiecfg.BoxdConfig(network_exceptions=exceptions, roots=sbieroots.DEFAULT_ROOTS),
    )  # fmt: skip
    return inst, fw


def exc(path=r"D:\CellApps\g\bin\app.exe", **over):
    got, err = sbienet.parse([entry(path=path, **over)])
    assert err == ""
    return got


def test_launch_of_the_allowlisted_pair_skips_block_and_asks_for_internet_only(tmp_path):
    inst, fw = launcher(tmp_path, JB.lower(), exc(rf"D:\CellApps\g\bin\{JB}"))
    assert inst.launch("Cell_44", f"g/bin/{JB.lower()}")["ok"] is True
    assert fw.rules == []
    assert len(fw.net) == 2
    assert fw.net[0][1] == rf"D:\CellApps\g\bin\{JB.lower()}"
    assert fw.net[1][1].endswith(rf"\drive\D\CellApps\g\bin\{JB.lower()}")
    assert {b for b, _ in fw.net} == {"Cell_44"}


@pytest.mark.parametrize(
    ("box", "exe", "path"),
    [
        ("Cell_43", "app.exe", r"D:\CellApps\g\bin\app.exe"),
        ("Cell_44", "other.exe", r"D:\CellApps\g\bin\app.exe"),
        ("Cell_44", "app.exe", r"D:\CellApps\g\app.exe"),  # S5: the same name elsewhere
    ],
)
def test_launch_of_any_other_pair_still_blocks_everything(tmp_path, box, exe, path):
    inst, fw = launcher(tmp_path, exe, exc(path))
    assert inst.launch(box, f"g/bin/{exe}")["ok"] is True
    assert len(fw.rules) == 2 and fw.net == []


def test_launch_of_the_exception_refuses_a_file_that_is_not_the_pinned_one(tmp_path):
    inst, fw = launcher(tmp_path, "app.exe", exc(sha256="0" * 64))
    want = {"ok": False, "error": "netexc_changed", "detail": "not the pinned sha256"}
    assert inst.launch("Cell_44", "g/bin/app.exe") == want

    def unreadable(_path):
        raise OSError("locked")

    inst.sha_of = unreadable
    assert inst.launch("Cell_44", "g/bin/app.exe") == want
    assert fw.net == [] and fw.rules == [] and inst.runner.calls == []


def test_nothing_is_installed_into_a_box_with_an_exception(tmp_path):
    inst, fw = launcher(tmp_path, "app.exe", exc())
    got = inst.install(ITEM, "Cell_44", "auto")
    assert got["error"] == "box_has_netexc" and inst.runner.calls == [] and fw.rules == []
    assert not (tmp_path / "stage").exists()
    assert inst.install(ITEM, "Cell_43", "auto")["ok"] is True
    assert {"box_has_netexc", "netexc_changed"} <= set(sbieschema.ERRORS)


def test_launch_of_the_exception_fails_closed_when_the_helper_refuses(tmp_path):
    class Refuse(NetFW):
        def internet_only(self, box, exe_path):
            raise OSError("helper: netexc_not_allowlisted")

    inst, _ = launcher(tmp_path, "app.exe", exc(), Refuse())
    got = inst.launch("Cell_44", "g/bin/app.exe")
    assert got["error"] == "firewall_failed" and "netexc_not_allowlisted" in got["detail"]
    assert inst.runner.calls == []  # nothing started


# ---- the spool request -------------------------------------------------------------------------

EXE = r"D:\CellApps\g\bin\app.exe"


def answer(spool, ok=True, **over):
    """A helper stand-in: reads the one request and answers it."""

    def trigger():
        req = next((spool / "req").glob("req-*.json"))
        want = json.loads(req.read_text())
        res = {"ok": ok, "detail": "d", **want, **over}
        (spool / "res").mkdir(exist_ok=True)
        (spool / "res" / req.name.replace("req-", "res-")).write_text(json.dumps(res))
        seen.append(want)

    seen = []
    return trigger, seen


def test_the_spool_firewall_sends_the_action_only_for_internet_only(tmp_path):
    (tmp_path / "req").mkdir()
    trig, seen = answer(tmp_path)
    fw = sbieflow.SpoolFirewall(str(tmp_path), trig, roots=sbieroots.DEFAULT_ROOTS)
    fw.block("Cell_44", EXE)
    fw.internet_only("Cell_44", EXE)
    assert [sorted(w) for w in seen] == [["box", "exe", "id"], ["action", "box", "exe", "id"]]
    assert seen[1]["action"] == "internet_only"


def test_an_old_helper_that_ignores_the_action_is_refused(tmp_path):
    (tmp_path / "req").mkdir()

    def trigger():  # answers without echoing the action
        req = next((tmp_path / "req").glob("req-*.json"))
        want = json.loads(req.read_text())
        want.pop("action")
        (tmp_path / "res").mkdir(exist_ok=True)
        (tmp_path / "res" / req.name.replace("req-", "res-")).write_text(
            json.dumps({"ok": True, **want})
        )

    fw = sbieflow.SpoolFirewall(str(tmp_path), trigger, roots=sbieroots.DEFAULT_ROOTS)
    with pytest.raises(OSError, match="another request"):
        fw.internet_only("Cell_44", EXE)
    with pytest.raises(OSError, match="outside_cell_roots"):
        fw.internet_only("Cell_44", r"C:\Windows\x.exe")


# ---- the helper script (no PowerShell here: its text is the contract) ----------------------------


def helper_code():
    text = (ETC / "CellFirewall-helper.ps1").read_text()
    return "\n".join(x for x in text.splitlines() if not x.lstrip().startswith("#"))


def test_the_helper_refuses_internet_only_for_unlisted_pairs():
    code = helper_code()
    for needle in (
        "Join-Path $PSScriptRoot 'CellFirewall-netexc.json'",  # its OWN file, next to the script
        "$e.box -cne $r.box",  # exact box
        "$r.exe -ieq $e.path -or $r.exe -ieq $copy",  # the FULL path or its copy in the box root
        "'\\drive\\' + $e.path.Substring(0, 1) + $e.path.Substring(2)",
        "-not (Test-Plain $e.path)",
        "return 'netexc_not_allowlisted'",
        "if ($null -eq $list)",  # missing or invalid file = no exception
        "$j.Count -gt 8",
        "@('block', 'internet_only') -cnotcontains $r.action", "'bad_action'",
        "$extra = @{}", "$extra = @{ InternetOnly = $true }",  # a hashtable splat binds by name
        "-ExePath $exe @extra",
    ):  # fmt: skip
        assert needle in code, needle
    assert (
        "network_exceptions" not in code and "CellFirewall-netexc.json" in code
    )  # it reads its own file, never boxd's config.json
    assert 'config.json"' not in code.replace(
        "python -m plugins.sbie.sbieiso fwroots --config config.json", ""
    )  # the only mention is the command that writes the roots file
    assert "GetFileName" not in code and "$e.exe" not in code  # never by the bare name
    # the allowlist test runs after the path rules and BEFORE the one rule-script call
    assert code.index("Test-Request $r") < code.index("Test-NetExc $r") < code.index("& $Rule")
    assert code.count("& $Rule") == 1 and "New-NetFirewallRule" not in code
    assert "@('-InternetOnly')" not in code and "::1" not in code  # no positional string splat
    assert "action = $action" in code  # echoed, boxd compares it


def test_the_docs_name_the_files_the_acl_and_the_rule_script_interface():
    doc = (Path(__file__).resolve().parent.parent / "docs" / "SBIE-NETEXC.md").read_text()
    for needle in ("network_exceptions", "CellFirewall-netexc.json", "-InternetOnly",
                   "-Profile Any",
                   "SYSTEM", "AllowNetworkAccess=The Example Party App 3.exe,y", "192.0.2.84",
                   "Lock the box", "box_has_netexc", "netexc_changed", "sha256",
                   "sandboxie-plus.com/wfpsupport", "100.64.0.0/10", "fc00::/7"):  # fmt: skip
        assert needle in doc, needle
    assert re.search(r"CellFirewall-roots\.json", doc)
