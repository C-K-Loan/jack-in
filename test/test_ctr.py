"""CTR — the engine PRODUCES its published contracts (contracts/schemas) from the real verbs.

MONOREPO.md: the apps read only what contracts/ names, and their tests consume the golden fixtures.
This file is the other half: every producer the contracts describe runs here in the sandbox and its
real output is validated by the same stdlib checker the apps use. Change a producer and this goes
red until schema + fixture + VERSION + CHANGELOG move with it, which is the signal to the consumers.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys

import pytest
from conftest import wait_for

from cct import errors
from cct.resolve import World

pytestmark = pytest.mark.integration

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location(
    "contracts_check", os.path.join(_ROOT, "contracts", "check.py")
)
assert _spec is not None and _spec.loader is not None
contracts = importlib.util.module_from_spec(_spec)
sys.modules["contracts_check"] = contracts
_spec.loader.exec_module(contracts)

FAST_ENV = {
    "CCT_SEND_SETTLE_TIMEOUT": "5",
    "CCT_SEND_TOTAL_TIMEOUT": "8",
    "CCT_SEND_VERIFY_TIMEOUT": "3",
    "CCT_SEND_MAX_ATTEMPTS": "2",
}


def test_ctr_01_top_json_rows_meet_the_contract(iso):
    """`cct top --json` rows: every published key, typed as the schema says, dormant AND live."""
    broken = iso.name("ctr-broken")
    iso.write_mapping(broken, uuid="ctr-u1", engine="codex", fleet="lunar", cwd="/w/d")
    u, _ = iso.seed_transcript(iso.agent_root, title="ctr dormant")
    dormant = iso.name("ctr-dormant")
    iso.write_mapping(dormant, uuid=u, engine="claude", fleet="lunar", cwd=iso.agent_root)
    live = iso.name("ctr-live")
    iso.run(live, "--detach", check=0)
    iso.wait_ready(live)
    r = iso.run("top", "--json")
    assert r.returncode == 0
    rows = json.loads(r.stdout)
    contracts.check(rows, "top-row")
    by = {x["name"]: x for x in rows}
    # #56: a mapping without a transcript is BROKEN here as it is to `cct ls` (one verdict)
    assert by[broken]["kind"] == "broken" and by[broken]["state"] == "broken"
    assert by[dormant]["kind"] == "dormant" and by[dormant]["pid"] == 0
    assert by[dormant]["rss_kb"] is None and by[dormant]["uuid"] == u  # #57 uuid rides along
    assert by[broken]["uuid"] == "ctr-u1"
    assert by[live]["kind"] == "live" and by[live]["pid"] > 0 and by[live]["host"] == ""
    # the golden fixture the apps test against is the same shape as the real output
    contracts.check(contracts.load_fixture("top-row"), "top-row")


def test_ctr_02_status_record_meets_the_contract(iso):
    """`agent-status` writes the C5 prefix in order; `set-task` adds only additive keys."""
    nm = iso.name("ctr-status")
    iso.write_mapping(nm, uuid="ctr-u2", engine="claude", fleet="lunar", cwd="/w/s")
    r = iso.run(
        "agent-status",
        "blocked",
        "needs USER | Q: which port?",
        "--on",
        "human",
        "--name",
        nm,
        check=0,
    )
    assert r.returncode == 0
    path = os.path.join(iso.cfg.status_dir, "ctr-u2.json")
    with open(path, encoding="utf-8") as fh:
        rec = json.load(fh)
    contracts.check(rec, "status-record")
    assert list(rec)[:5] == ["session_name", "identifier", "state", "reason", "updated_at"]
    assert rec["session_name"] == nm and rec["identifier"] == "ctr-u2" and rec["on"] == "human"
    r = iso.run("set-task", "CTR gate", "--name", nm, check=0)
    assert r.returncode == 0
    with open(path, encoding="utf-8") as fh:
        rec = json.load(fh)
    contracts.check(rec, "status-record")
    assert rec["task"] == "CTR gate" and rec["state"] == "blocked"
    contracts.check(contracts.load_fixture("status-record"), "status-record")
    contracts.check(contracts.load_fixture("status-record-task"), "status-record")


def test_ctr_03_bus_row_meets_the_contract(iso):
    """A real send writes a bus row whose seven leading keys are the frozen prefix, in order."""
    nm = iso.name("ctr-bus")
    iso.run(nm, "--detach", check=0)
    iso.wait_ready(nm)
    wait_for(lambda: "Renamed to:" in iso.pane_text(nm), desc="titler done")
    r = iso.run("send", "--", nm, "contract probe", env=FAST_ENV, timeout=45)
    assert r.returncode in (errors.EXIT_OK, errors.EXIT_UNCONFIRMED)
    rows = [json.loads(ln) for ln in iso.bus_lines() if '"kind": "send"' in ln]
    assert rows, "the send wrote no bus row"
    contracts.check(rows, "bus-row")
    assert list(rows[-1])[:7] == ["ts", "from", "to", "project", "priority", "kind", "text"]
    assert rows[-1]["to"] == nm and rows[-1]["text"] == "contract probe"
    contracts.check(contracts.load_fixture("bus-row"), "bus-row")


def test_ctr_04_send_exit_codes_match_errors_py():
    """The published rc ladder IS cct/errors.py: same names and numbers, nothing else."""
    fx = contracts.load_fixture("send-exit-codes")
    contracts.check(fx, "send-exit-codes")
    published = {c["name"]: c["rc"] for c in fx["codes"]}
    actual = {k: v for k, v in vars(errors).items() if k.startswith("EXIT_") and isinstance(v, int)}
    assert published == actual
    assert next(c for c in fx["codes"] if c["rc"] == errors.EXIT_UNCONFIRMED)["retry"] is False
    assert next(c for c in fx["codes"] if c["rc"] == errors.EXIT_FAILED)["retry"] is True
    assert next(c for c in fx["codes"] if c["rc"] == errors.EXIT_TAMPER)["retry"] is False  # #59


def test_ctr_05_fleet_report_fixture_and_checker_refusals():
    """The manager-written report validates; the checker refuses what the dash would clamp away."""
    rep = contracts.load_fixture("fleet-report")
    contracts.check(rep, "fleet-report")
    with pytest.raises(contracts.ContractError, match=r"\$\.v: 2 not in enum"):
        contracts.check({**rep, "v": 2}, "fleet-report")
    with pytest.raises(contracts.ContractError, match=r"missing required key 'manager'"):
        contracts.check({k: v for k, v in rep.items() if k != "manager"}, "fleet-report")
    with pytest.raises(contracts.ContractError, match=r"roadmap\[0\]\.state: 'soon' not in enum"):
        contracts.check({**rep, "roadmap": [{"item": "x", "state": "soon"}]}, "fleet-report")
    with pytest.raises(contracts.ContractError, match=r"does not match"):
        contracts.check({**rep, "fleet": "bad fleet name"}, "fleet-report")
    with pytest.raises(contracts.ContractError, match=r"expected type string"):
        contracts.check({**rep, "cooking": 7}, "fleet-report")
    with pytest.raises(contracts.ContractError, match=r"below minimum"):
        contracts.check([{**contracts.load_fixture("top-row")[0], "pid": -1}], "top-row")
    # the CLI validates every fixture and reports the count
    assert contracts.main([]) == 0


def test_ctr_06_ls_json_meets_the_contract(iso):
    """`cct ls --all --json`: schema key + the four kind lists, each row in its kind's shape."""
    dormant = iso.name("ctr-ls-dormant")
    iso.write_mapping(dormant, uuid="ctr-u6", engine="claude", fleet="lunar", cwd="/w/l")
    live = iso.name("ctr-ls-live")
    iso.run(live, "--detach", check=0)
    iso.wait_ready(live)
    r = iso.run("ls", "--all", "--json")
    assert r.returncode == 0
    obj = json.loads(r.stdout)
    contracts.check(obj, "ls-json")
    assert obj["schema"] == 1
    assert live in {x["name"] for x in obj["live"]}
    # a mapping whose uuid has no transcript yet is `broken` to ls AND to top (#56, one verdict)
    assert dormant in {x["name"] for x in obj["broken"]}
    assert (
        next(
            x for x in json.loads(iso.run("top", "--json", check=0).stdout) if x["name"] == dormant
        )["kind"]
        == "broken"
    )
    assert obj["runs"] == []  # #55: present from this train, empty until a `cct run`
    contracts.check(contracts.load_fixture("ls-json"), "ls-json")


def test_ctr_08_heartbeat_record_meets_the_contract(iso):
    """`cct heartbeat` writes <hb_dir>/<name>.json with the message and clock the readers poll."""
    nm = iso.name("ctr-hb")
    iso.run(nm, "--detach", check=0)
    iso.wait_ready(nm)
    r = iso.run_in(nm, "heartbeat", "contract probe", "60", "120", check=0)
    assert r.returncode == 0
    path = os.path.join(iso.cfg.hb_dir, nm + ".json")
    with open(path, encoding="utf-8") as fh:
        rec = json.load(fh)
    contracts.check(rec, "heartbeat")
    assert rec["message"] == "contract probe" and rec["interval_s"] == 60
    r = iso.run_in(nm, "heartbeat", "--stop", check=0)
    assert r.returncode == 0
    contracts.check(contracts.load_fixture("heartbeat"), "heartbeat")


def test_ctr_07_registry_entry_meets_the_contract(iso):
    """`cct register` writes <root>/<project>/<registry_file>; agents[name] is the contract."""
    nm = iso.name("ctr-reg")
    iso.write_mapping(nm, uuid="ctr-u7", engine="claude", fleet="lunar", cwd="/w/r")
    r = iso.run(
        "register", "contract probe", "--project", "ctr-project", "--fleet", "lunar", "--name", nm
    )
    assert r.returncode == 0, r.stderr
    reg_path = os.path.join(iso.agent_root, "ctr-project", iso.cfg.registry_file)
    with open(reg_path, encoding="utf-8") as fh:
        reg = json.load(fh)
    assert reg["version"] == 4 and isinstance(reg["agents"], dict)
    entry = next(e for e in reg["agents"].values() if e.get("name") == nm)  # map key != name
    contracts.check(entry, "registry-agent")
    assert entry["fleet"] == "lunar" and entry["working_on"] == "contract probe"
    contracts.check(contracts.load_fixture("registry-agent"), "registry-agent")


def test_ctr_09_inbox_item_records_meet_the_contract(iso):
    """`cct inbox post` writes the published inbox-item shape; `done` keeps it in-contract."""
    from cct import items

    name = iso.name("ctr-poster")
    iso.write_mapping(name, uuid="u-ctr", fleet="ctr")
    item_id = iso.run(
        "inbox", "post", "--review", "look", "--artifact", "/tmp/a.png", "--name", name, check=0
    ).stdout.strip()
    (rec,) = items.rows(iso.cfg)
    contracts.check(rec, "inbox-item")
    iso.human_done(item_id, "--answer", "seen")
    items.post(iso.cfg, World(iso.cfg), "fyi", "mine", sender=name, claimed="pat")
    items.done(iso.cfg, items.rows(iso.cfg)[0]["id"], answer="moot", by=name)
    for closed in items.rows(iso.cfg, open_only=False):
        contracts.check(closed, "inbox-item")
    for fx in ("inbox-item", "inbox-item-answered"):
        contracts.check(contracts.load_fixture(fx), "inbox-item")
    with pytest.raises(contracts.ContractError, match="not in enum"):
        contracts.check({**rec, "kind": "memo"}, "inbox-item")
    with pytest.raises(contracts.ContractError, match="does not match"):
        contracts.check({**rec, "artifacts": ["relative.png"]}, "inbox-item")


def test_ctr_10_task_and_project_records_meet_the_contracts(iso):
    """`cct task add|status` and `cct project register` write the published shapes."""
    from cct import tasks

    name = iso.name("ctr-tasker")
    iso.write_mapping(name, uuid="u-task", project=iso.name("ctrproj"))
    iso.run("task", "add", "contract probe", "--priority", "high", "--name", name, check=0)
    task_id = iso.run("task", "add", "second", "--name", name, check=0).stdout.strip()
    iso.run("task", "status", task_id, "review", "--note", "look", "--name", name, check=0)
    for t in tasks.rows(iso.cfg, project=iso.name("ctrproj")):
        contracts.check(t, "task")
    iso.run("project", "register", "--project", iso.name("ctrproj"), "--fleet", "f", check=0)
    contracts.check(tasks.project_show(iso.cfg, iso.name("ctrproj")), "project")
    for fx, schema in (("task", "task"), ("task-tracker", "task"), ("project", "project")):
        contracts.check(contracts.load_fixture(fx), schema)
    with pytest.raises(contracts.ContractError, match="not in enum"):
        contracts.check({**contracts.load_fixture("task"), "status": "soon"}, "task")
    with pytest.raises(contracts.ContractError, match="does not match"):
        contracts.check({**contracts.load_fixture("project"), "name": "Bad Name"}, "project")


def test_ctr_11_run_records_and_the_runs_list_meet_the_contracts(iso):
    """`cct run` writes the `run` shape; `cct ls --json` carries its join keys under `runs`."""
    from cct import runs

    iso.run("run", "--fleet", "ctr", "--name", "lane-1", "--", "true", check=0)
    (rec,) = runs.rows(iso.cfg)
    contracts.check(rec, "run")
    obj = json.loads(iso.run("ls", "--all", "--json", check=0).stdout)
    contracts.check(obj, "ls-json")
    assert obj["runs"][0]["uuid"] == rec["uuid"] and obj["runs"][0]["rc"] == 0
    contracts.check(contracts.load_fixture("run"), "run")
    with pytest.raises(contracts.ContractError, match="does not match"):
        contracts.check({**rec, "uuid": "not-a-uuid"}, "run")
