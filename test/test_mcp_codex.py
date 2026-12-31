"""S7: codex gets cct's MCP server at launch (`-c` overrides), it acts only for a proven pane."""

import io
import json
import os
import stat
import subprocess
import sys

import pytest
from conftest import wait_for

from cct import config, engines, lifecycle, mcp, provenance
from cct.errors import CctError

NEW_HELP = "  -c, --config <key=value>\n      --no-daemon\n"

# A codex stand-in. It answers --help, logs its argv, and on launch does what codex does with
# `-c mcp_servers.cct.*`: runs that command as its own child with only HOME, PATH and the listed
# env_vars, then makes the tool calls the test left for this agent.
FAKE = r"""#!{python}
import json, os, subprocess, sys, time
here = os.path.dirname(os.path.abspath(__file__))
if "--help" in sys.argv:
    print({help!r}); sys.exit(0)
with open(os.path.join(here, "argv.jsonl"), "a") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\n")
conf = dict(a.split("=", 1) for a in sys.argv[1:] if a.startswith("mcp_servers.cct."))
conf = {{k.rsplit(".", 1)[1]: json.loads(v) for k, v in conf.items()}}
calls = os.path.join(here, "calls.json")
print("\u203a ", flush=True)
if conf and os.path.exists(calls):
    env = {{k: os.environ[k] for k in ["HOME", "PATH", *conf["env_vars"]] if k in os.environ}}
    env["CCT_SEND_ORIGIN"] = "ghost"  # a caller-set claim, however it got there
    lines = [
        json.dumps({{"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": c}})
        for i, c in enumerate(json.load(open(calls)))
    ]
    os.rename(calls, calls + ".taken")
    r = subprocess.run(
        [conf["command"], *conf["args"]],
        input="\n".join(lines) + "\n", capture_output=True, text=True, env=env, timeout=90,
    )
    with open(os.path.join(here, "replies.jsonl"), "w") as fh:
        fh.write(r.stdout)
time.sleep(300)
"""


def fake_codex(folder, text=NEW_HELP):
    path = os.path.join(str(folder), "fake-codex")
    with open(path, "w") as fh:
        fh.write(FAKE.format(python=sys.executable, help=text))
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
    return path


def overrides(argv):
    return {
        a.split("=", 1)[0].rsplit(".", 1)[1]: json.loads(a.split("=", 1)[1])
        for a in argv
        if a.startswith("mcp_servers.cct.")
    }


def codex_cfg(tmp_path, text=NEW_HELP, **env):
    return config.Config.from_env(
        {
            "HOME": str(tmp_path),
            "CCT_DIR": str(tmp_path / "cct"),
            "CCT_ENGINE_CMD_CODEX": fake_codex(tmp_path, text),
            **env,
        }
    )


def test_codex_mcp_01_launch_and_resume_carry_the_overrides(tmp_path):
    cfg = codex_cfg(tmp_path, CCT_SEND_ORIGIN="ghost", CCT_HUMAN="someone")
    codex = engines.ENGINES["codex"]
    path = mcp.launch_config(cfg, codex)
    assert path == mcp.mcp_config_path(cfg)
    for argv in (
        codex.launch_argv(cfg, mcp_config=path),
        codex.resume_argv(cfg, session_id="u", mcp_config=path),
        codex.resume_argv(cfg, mcp_config=path),
    ):
        assert argv.count("--no-daemon") == 1
        got = overrides(argv)
        assert got["command"] == lifecycle.cct_bin()
        assert got["args"] == ["mcp", "--require-identity"]
        assert got["tool_timeout_sec"] == 210
        assert {"TMUX", "CCT_DIR", "CCT_HUMAN"} <= set(got["env_vars"])
        assert not {"CCT_SEND_ORIGIN", "TMUX_PANE"} & set(got["env_vars"])
    resumed = codex.resume_argv(cfg, session_id="u", mcp_config=path)
    assert resumed.index("--no-daemon") < resumed.index("resume")
    assert "--no-daemon" not in codex.launch_argv(cfg)
    assert not (tmp_path / ".codex").exists()


@pytest.mark.parametrize("text", ["  -c, --config <key=value>\n", "      --no-daemon\n"])
def test_codex_mcp_02_a_codex_without_the_options_launches_plain(tmp_path, capsys, text):
    cfg = codex_cfg(tmp_path, text)
    codex = engines.ENGINES["codex"]
    assert mcp.launch_config(cfg, codex) == ""
    assert "WITHOUT cct's MCP tools" in capsys.readouterr().err
    absent = config.Config.from_env({**cfg.env, "CCT_ENGINE_CMD_CODEX": str(tmp_path / "absent")})
    assert mcp.launch_config(absent, codex) == ""
    assert mcp.launch_config(cfg, engines.ENGINES["opencode"]) == ""
    assert mcp.launch_config(cfg, engines.ENGINES["claude"]) == mcp.mcp_config_path(cfg)


def _call(cfg, tool, run, **args):
    req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
    req["params"] = {"name": tool, "arguments": args}
    return mcp.handle(cfg, req, run=run, require_identity=True)["result"]


def test_codex_mcp_03_only_a_proven_caller_may_write(tmp_path, monkeypatch):
    cfg = codex_cfg(tmp_path)
    ran = []

    def run(_cfg, argv):
        ran.append(argv)
        return 0, "{}", ""

    def grade(value):
        monkeypatch.setattr(provenance, "gather", lambda *a: None)
        monkeypatch.setattr(provenance, "decide", value)

    for unproven in (provenance.ENV_ASSERTED, provenance.UNKNOWN):
        grade(lambda sig, g=unproven: ("ghost", g))
        res = _call(cfg, "send", run, name="peer", text="hi", dedup_key="k")
        assert res["isError"] and "cannot prove which agent" in res["content"][0]["text"]
    assert not ran
    assert not _call(cfg, "ls", run)["isError"]  # looking needs no identity

    def disagree(sig):
        raise CctError("two identities", 2)

    grade(disagree)
    assert _call(cfg, "set_task", run, text="x")["isError"]
    grade(lambda sig: ("me", provenance.ESTABLISHED))
    assert not _call(cfg, "send", run, name="peer", text="hi")["isError"]
    assert [a[0] for a in ran] == ["ls", "send"]
    assert {t["name"] for t in mcp.TOOLS} >= mcp.READ_ONLY


def test_codex_mcp_04_the_server_drops_every_caller_claim(tmp_path, monkeypatch):
    cfg = codex_cfg(tmp_path, CCT_SEND_ORIGIN="ghost")
    seen = []
    monkeypatch.setattr(mcp, "handle", lambda c, req, **kw: seen.append((c, kw)))
    mcp.serve(cfg, io.StringIO("{}\n"), io.StringIO(), require_identity=True)
    mcp.serve(cfg, io.StringIO("{}\n"), io.StringIO())
    (strict, kw), (plain, _) = seen
    assert kw["require_identity"]
    assert "CCT_SEND_ORIGIN" not in strict.env and "CCT_SEND_ORIGIN" not in strict.child_env()
    assert plain.env["CCT_SEND_ORIGIN"] == "ghost"  # claude's server is as it was


def _replies(path):
    with open(path) as fh:
        return [json.loads(ln)["result"] for ln in fh.read().splitlines()]


@pytest.mark.integration
def test_codex_mcp_05_a_pane_speaks_as_itself_and_keeps_the_tools_over_resume(iso, tmp_path):
    iso.env["CCT_ENGINE_CMD_CODEX"] = fake_codex(tmp_path)
    iso.env["CCT_MCP_DEFAULT"] = "on"
    peer = iso.name("s7-peer")
    iso.run(peer, "--detach", "--new", check=0)
    iso.wait_ready(peer)
    wait_for(lambda: "Renamed to:" in iso.pane_text(peer), desc="titler")
    name = iso.name("s7-codex")
    calls = [{"name": "send", "arguments": {"name": peer, "text": "s7 hello", "fast": True}}]
    (tmp_path / "calls.json").write_text(json.dumps(calls))
    iso.run(name, "--detach", "--new", "--engine", "codex", check=0, timeout=90)
    out = tmp_path / "replies.jsonl"
    wait_for(lambda: out.exists() and out.read_text().strip(), timeout=90, desc="tool reply")
    assert not _replies(out)[0]["isError"], _replies(out)
    wait_for(lambda: "s7 hello" in iso.pane_text(peer), desc="delivery")
    screen = iso.pane_text(peer)
    assert f"from {name}" in screen and "ghost" not in screen, screen
    assert iso.read_mapping(name)["mcp"]

    iso.tmux("kill-session", "-t", "=" + name)  # then a resume off the mapping
    iso.run(name, "--detach", "--last", check=0, timeout=90)
    log = tmp_path / "argv.jsonl"
    wait_for(lambda: len(log.read_text().splitlines()) == 2, timeout=60, desc="relaunch")
    assert "resume" in json.loads(log.read_text().splitlines()[1])
    for line in log.read_text().splitlines():
        argv = json.loads(line)
        assert "--no-daemon" in argv and overrides(argv)["args"][-1] == "--require-identity"


@pytest.mark.integration
def test_codex_mcp_06_outside_every_pane_an_env_claim_is_refused(iso):
    env = dict(iso.env, CCT_SEND_ORIGIN="ghost")
    req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
    req["params"] = {"name": "send", "arguments": {"name": "peer", "text": "hi"}}
    r = subprocess.run(
        [sys.executable, lifecycle.cct_bin(), "mcp", "--require-identity"],
        input=json.dumps(req) + "\n",
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=True,
    )
    res = json.loads(r.stdout)["result"]
    assert res["isError"] and "cannot prove which agent" in res["content"][0]["text"]
