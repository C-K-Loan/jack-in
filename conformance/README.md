# Channel conformance rig

Every engine x channel runs the SAME cases against a loopback fake model (`fakellm.py`; no keys, 127.0.0.1 only):
ack and order, approval (allow), deny, state pushes, interrupt, dead-endpoint fallback, and (deep only) the
busy-send semantics the channel declares.

    python3 conformance/rig.py <out_dir> --engines reference,opencode --n 20 [--smoke]

Writes `channel.jsonl` (one line per send: ack, turn-start, turn-done, false_idle, false_busy, fallback),
`cases.jsonl` and `result.json` (the M25 summary rows `channel_<engine>_<channel>_<metric>`).
Exit 0 = the rig ran; verdicts are in the rows. `--smoke` = quick cases only, no 8 s SLOW sends: that is what
`test/test_conformance.py` runs in the PR gate (about 3 s). The full run is the `deep` suite (weekly and before
a STABLE tag; hook it into `make deep` once that target exists).

A truth rule for the false-state counts: the fake model's request log is the truth. `false_idle` = the channel
said idle while a SLOW turn was still running (0.5 s to 7 s after the model saw it); `false_busy` = still busy
1.5 s after the model saw an instant message.

To add an engine: write a harness in `conformance/` (`engine`, `channel`, `factory`, `start(fake_url, workdir)`,
`dead_endpoint()`, `stop()`; see `reference.py`) and list it in `rig.harnesses()`. `reference.py` is an in-process
engine used to test the rig itself; `test_conformance.py` keeps mutants (a state liar, a duplicator, a deaf
subscriber) that the rig must fail.
