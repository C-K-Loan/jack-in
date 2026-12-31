"""CTX: an agent's context size is read from its store (no pane): a claude transcript's LAST
usage block, or a codex rollout's NEWEST token_count event (S6/G7)."""

import json
import os

import pytest

from cct import fleet, transcripts


def asst(inp=0, cread=0, ccreate=0, out=99, **extra):
    use = {
        "input_tokens": inp,
        "cache_read_input_tokens": cread,
        "cache_creation_input_tokens": ccreate,
        "output_tokens": out,
    }
    msg = {"role": "assistant", "model": extra.pop("model", "claude-opus-5-5"), "usage": use}
    return json.dumps({"type": "assistant", "message": msg, **extra})


def write(tmp_path, *rows, raw=b""):
    p = tmp_path / "t.jsonl"
    p.write_bytes(("\n".join(rows) + "\n").encode() + raw)
    return str(p)


def test_ctx_01_sums_input_and_both_cache_counters_of_the_newest_reply(tmp_path):
    jf = write(tmp_path, asst(1, 1000, 100), asst(6, 120_000, 2_000, out=5000))
    assert transcripts.context_tokens(jf) == 122_006  # the newest; output is not context


def test_ctx_02_rows_that_are_not_the_main_threads_reply_are_skipped(tmp_path):
    jf = write(
        tmp_path,
        asst(10, 50_000),
        asst(1, 900_000, isSidechain=True),  # a subagent's context is not this agent's
        asst(5, 700_000, model="<synthetic>"),  # a harness-made row
        json.dumps({"type": "user", "message": {"usage": {"input_tokens": 777_777}}}),
        json.dumps({"type": "assistant", "message": {"usage": "not-a-dict"}}),
        '{"type": "assistant", "usage": 1, "message": "not-a-dict"}',
        '[1, "usage"]',  # parses, but is not a row
        '{"type": "assistant", "usage": broken',  # does not parse
        "an unrelated line",
    )
    assert transcripts.context_tokens(jf) == 50_010


@pytest.mark.parametrize(
    "marker",
    [
        {"type": "system", "subtype": "compact_boundary"},
        {"type": "user", "isCompactSummary": True, "message": {"content": "summary"}},
    ],
)
def test_ctx_03_a_compaction_newer_than_the_last_usage_makes_it_unknown(tmp_path, marker):
    assert transcripts.context_tokens(write(tmp_path, asst(1, 9_000), json.dumps(marker))) is None
    # ... and the figure is back once the agent answers after the compaction
    assert (
        transcripts.context_tokens(
            write(tmp_path, asst(1, 9_000), json.dumps(marker), asst(2, 3_000))
        )
        == 3_002
    )


def test_ctx_04_unknown_cases(tmp_path):
    assert transcripts.context_tokens(None) is None
    assert transcripts.context_tokens(str(tmp_path / "missing.jsonl")) is None
    assert transcripts.context_tokens(write(tmp_path, '{"type": "user"}')) is None
    assert transcripts.context_tokens(write(tmp_path, asst(0, 0, 0))) is None  # all zero = unknown


def test_ctx_05_only_the_tail_is_read_and_its_cut_first_line_is_dropped(tmp_path, monkeypatch):
    monkeypatch.setattr(transcripts, "_CTX_TAIL", 400)
    filler = [json.dumps({"type": "user", "message": {"content": "x" * 60}}) for _ in range(30)]
    jf = write(tmp_path, asst(1, 5_000_000), *filler, asst(3, 42))  # the big one is out of range
    assert transcripts.context_tokens(jf) == 45
    assert transcripts.context_tokens(write(tmp_path, *filler)) is None  # nothing usable in range


def test_ctx_06_the_ls_field_is_additive_and_engine_gated(tmp_path, monkeypatch):
    monkeypatch.setattr(transcripts, "locate", lambda cfg, m: str(tmp_path / m["f"]))
    (tmp_path / "a.jsonl").write_text(asst(1, 2_000) + "\n")
    (tmp_path / "b.jsonl").write_text('{"type": "user"}\n')
    (tmp_path / "rollout-c.jsonl").write_text(
        json.dumps(
            {
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {"last_token_usage": {"input_tokens": 111}},
                },
            }
        )
        + "\n"
    )
    assert fleet._context_field(None, {"f": "a.jsonl"}) == {"context_tokens": 2001}
    assert fleet._context_field(None, {"f": "a.jsonl", "engine": "claude"}) == {
        "context_tokens": 2001
    }
    assert fleet._context_field(None, {"f": "b.jsonl"}) == {}  # unknown: the key is absent
    assert fleet._context_field(None, {"f": "rollout-c.jsonl", "engine": "codex"}) == {
        "context_tokens": 111
    }
    # an engine with no store reader still gets no field
    assert fleet._context_field(None, {"f": "rollout-c.jsonl", "engine": "crush"}) == {}


def test_ctx_07_last_compaction_is_the_newest_boundary_rows_id(tmp_path, monkeypatch):
    boundary = {"type": "system", "subtype": "compact_boundary", "uuid": "b1"}
    summary = {"type": "user", "isCompactSummary": True, "uuid": "s1"}
    stamp = {"type": "system", "subtype": "compact_boundary", "timestamp": "t9"}
    bare = {"type": "user", "isCompactSummary": True}
    rows = [json.dumps(r) for r in (boundary, summary)]
    assert transcripts.last_compaction(write(tmp_path, asst(1, 5), *rows)) == "s1"
    assert transcripts.last_compaction(write(tmp_path, json.dumps(stamp))) == "t9"
    assert transcripts.last_compaction(write(tmp_path, json.dumps(bare))) == "compacted"
    noise = ["a compact word", '{"type": "x"} compact', "[1] compact", '"compact"']
    assert transcripts.last_compaction(write(tmp_path, asst(1, 5), *noise)) == ""
    assert transcripts.last_compaction(None) == ""
    assert transcripts.last_compaction(str(tmp_path / "missing")) == ""
    monkeypatch.setattr(
        transcripts, "_CTX_TAIL", 300
    )  # only the tail; its cut first line is dropped
    filler = [json.dumps({"type": "user", "message": {"content": "x" * 60}}) for _ in range(20)]
    assert transcripts.last_compaction(write(tmp_path, *rows, *filler)) == ""


# ── codex rollouts (S6/G7): the newest token_count event is the figure ────────
CODEX_CAPTURE = os.path.join(
    os.path.dirname(__file__), "..", "dash", "tests", "fixtures", "codex-rollout-fake.jsonl"
)


def rollout(tmp_path, name, *rows, raw=b""):
    p = tmp_path / name
    p.write_bytes(("\n".join(rows) + "\n").encode() + raw)
    return str(p)


def test_ctx_08_codex_reads_the_real_rollout_capture(tmp_path):
    # The committed REAL capture (codex 0.174, a `codex exec` run against the fake-model
    # harness): its NEWEST token_count event carries last_token_usage.input_tokens == 111
    # (the prompt of its newest turn) while its thread-CUMULATIVE bill is 798 -- the capture
    # itself proves the two differ, and the column shows the context, not the bill.
    jf = rollout(
        tmp_path,
        "rollout-2026-12-20T22-26-25-01a29590-32d1-7532-9911-d72fe65b7221.jsonl",
        raw=open(CODEX_CAPTURE, "rb").read(),
    )
    newest = [
        json.loads(line)
        for line in open(CODEX_CAPTURE, "rb").read().splitlines()
        if b'"token_count"' in line
    ][-1]["payload"]["info"]
    assert newest["total_token_usage"]["total_tokens"] == 798  # the cumulative bill...
    assert newest["last_token_usage"]["input_tokens"] == 111  # ...is NOT the context
    assert transcripts.context_tokens(jf) == 111
    assert transcripts.context_tokens(str(tmp_path / "rollout-missing.jsonl")) is None


def test_ctx_09_codex_skips_events_without_a_readable_total(tmp_path):
    def tc(**info):
        return json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": info}})

    rows = [
        tc(last_token_usage={"input_tokens": 111}),  # the only readable one in the tail
        tc(),  # no info
        tc(last_token_usage={}),  # no figure
        tc(last_token_usage={"input_tokens": 0}),  # zero = unknown
        tc(last_token_usage={"input_tokens": "7"}),  # not an int
        tc(
            total_token_usage={"total_tokens": 9999}
        ),  # the thread-cumulative bill is NOT the context
        json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": "x"}}),
        '{"type": "event_msg", "payload": "token_count"}',  # a non-dict payload
        '["token_count"]',  # parses, but is not a row
        '{"type": "event_msg", "payload": {"type": "token_count"',  # torn line
        '{"type": "response_item", "payload": {"type": "message"}}',  # never a token_count
    ]
    assert transcripts.context_tokens(rollout(tmp_path, "rollout-skips.jsonl", *rows)) == 111
    assert transcripts.context_tokens(rollout(tmp_path, "rollout-empty.jsonl")) is None


def test_ctx_10_the_route_is_the_rollouts_filename_not_the_content(tmp_path):
    # A claude-named file holding a token_count row still reads the CLAUDE path (no usage
    # block): only rollout-*.jsonl (what codex_rollout builds) takes the codex reader.
    line = json.dumps(
        {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {"last_token_usage": {"input_tokens": 500}},
            },
        }
    )
    assert transcripts.context_tokens(write(tmp_path, line)) is None


def test_ctx_11_codex_reads_only_the_tail_and_drops_its_cut_first_line(tmp_path, monkeypatch):
    monkeypatch.setattr(transcripts, "_CTX_TAIL", 400)
    good = json.dumps(
        {
            "type": "event_msg",
            "payload": {"type": "token_count", "info": {"last_token_usage": {"input_tokens": 42}}},
        }
    )
    filler = [
        json.dumps({"type": "response_item", "payload": {"type": "message", "content": "x" * 60}})
        for _ in range(30)
    ]
    jf = rollout(tmp_path, "rollout-tail.jsonl", good, *filler)  # the event is out of range
    assert transcripts.context_tokens(jf) is None
    assert transcripts.context_tokens(rollout(tmp_path, "rollout-tail2.jsonl", *filler, good)) == 42


def test_ctx_12_the_vibe_route_is_unchanged_by_the_router(tmp_path):
    # The router refactor must not disturb the vibe path: a meta.json store routes by its
    # BASENAME (the file itself is never opened) and reads the provider's last-turn prompt
    # from CURRENT -> generations/<gen>/projection-state.json (a synthetic store).
    d = tmp_path / "vstore"
    (d / "generations" / "g1").mkdir(parents=True)
    (d / "meta.json").write_text("{}\n")
    (d / "CURRENT").write_text(json.dumps({"generation": "g1"}) + "\n")
    (d / "generations" / "g1" / "projection-state.json").write_text(
        json.dumps({"snapshot": {"session": {"contextUsage": {"inputTokens": 100}}}}) + "\n"
    )
    assert transcripts.context_tokens(str(d / "meta.json")) == 100
