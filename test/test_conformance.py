"""The channel conformance rig (conformance/): its output format and its ability to FAIL.

The gate runs the smoke (reference channel, quick cases, a few seconds). The full rig, with the
8 s SLOW sends and the busy-send case, is the `deep` suite: `python3 conformance/rig.py OUT`.
A rig that cannot fail proves nothing, so each mutant below is a channel with one specific bug and
must fail the case that names it.
"""

import json
import os
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
CONF = os.path.join(os.path.dirname(HERE), "conformance")  # outside test/: not a coverage source
RIG = os.path.join(CONF, "rig.py")
sys.path.insert(0, CONF)

import reference  # noqa: E402
import rig  # noqa: E402

from cct.channels import State  # noqa: E402


def _run(out, *args):
    r = subprocess.run(
        [sys.executable, RIG, str(out), "--smoke", *args],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert r.returncode == 0, r.stderr
    return r


def test_cnf_01_the_cli_writes_the_raw_rows_and_the_m25_summary(tmp_path):
    _run(tmp_path, "--engines", "reference,codex", "--n", "4")
    sends = [json.loads(ln) for ln in open(tmp_path / "channel.jsonl")]
    fields = {"engine", "channel", "run", "i", "ack_ms", "turn_start_ms", "turn_done_ms"}
    fields |= {"false_idle", "false_busy", "fallback", "ok", "err"}
    ref = [r for r in sends if r["engine"] == "reference"]
    assert len(ref) == 4 and all(fields <= set(r) for r in ref)
    assert all(r["ok"] and r["ack_ms"] < 50 and r["false_busy"] == 0 for r in ref), ref
    res = json.load(open(tmp_path / "result.json"))
    assert res["section"] == "channel" and len(res["load1"]) == 2 and len(res["date"]) == 10
    assert all({"metric", "value", "unit", "better", "n", "note"} == set(r) for r in res["rows"])
    metrics = {r["metric"]: r for r in res["rows"]}
    assert metrics["channel_reference_reference_ack_p50_ms"]["unit"] == "ms"
    assert metrics["channel_reference_reference_false_idle"]["unit"] == "count"
    assert metrics["channel_reference_reference_cases_failed"]["value"] == 0
    assert metrics["channel_codex_none_missing"]["value"] == 1  # no adapter yet: a row, not a crash


def test_cnf_02_a_correct_channel_passes_every_quick_case(tmp_path):
    _run(tmp_path, "--n", "2")
    cases = [json.loads(ln) for ln in open(tmp_path / "cases.jsonl")]
    assert {c["case"] for c in cases} == {
        "ack_and_order",
        "approval",
        "deny",
        "subscribe",
        "interrupt",
        "dead_endpoint",
    }
    assert [c for c in cases if not c["ok"]] == []


class StateLiar(reference.ReferenceChannel):
    """Mutant: always reports idle, so a pending approval is invisible."""

    def state(self):
        return State("idle")


class Duplicator(reference.ReferenceChannel):
    """Mutant: the text reaches the model twice (a retry that should never have happened)."""

    def deliver(self, text, mode="queue"):
        super().deliver(text, mode)
        return super().deliver(text, mode)


class Deaf(reference.ReferenceChannel):
    """Mutant: never pushes a transition."""

    def subscribe(self, cb):
        pass


@pytest.mark.parametrize(
    ("mutant", "must_fail"),
    [(StateLiar, "approval"), (Duplicator, "ack_and_order"), (Deaf, "subscribe")],
)
def test_cnf_03_each_mutant_fails_the_case_that_names_its_bug(
    monkeypatch, mutant, must_fail, tmp_path
):
    class H(reference.ReferenceHarness):
        factory = mutant

    monkeypatch.setattr(rig, "harnesses", lambda: {"mutant": H})
    _sends, cases = rig.run_engine(
        "mutant", 0, True, str(tmp_path), "t", only={must_fail}, patience=0.1
    )
    failed = {c["case"] for c in cases if not c["ok"]}
    assert must_fail in failed, f"{mutant.__name__} slipped past: failed={failed}"
