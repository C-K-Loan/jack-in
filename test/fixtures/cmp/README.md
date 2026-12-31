# CMP golden fixtures (CMP-01..09)

All values are made up. The files keep the record shapes of the frozen contracts that
`test/test_cmp.py` pins; the `*-vendored.py` files are code, not data.

| File | Contract | Used by |
|---|---|---|
| `c1-writer-vendored.py` | C1: the bus writer, byte for byte | CMP-01, CMP-09 |
| `c1-bus-records.jsonl` | C1: one sample row per kind | reference only |
| `c2-mapping-full.json`, `c2-mapping-branch-legacy.json` | C2: the two old mapping shapes | CMP-03 |
| `c3-read-fleets-vendored.py` | C3: the external registry reader | CMP-04 |
| `c3-registry-v4.json` | C3: a sample registry | reference only |
| `cmp05-tmux-naming.md` | C4: the tmux naming facts | CMP-05 |
| `c5-agent-status.json` | C5: field order of a status record | CMP-06 |
| `c7-heartbeat.json` | C7: a sample heartbeat file | reference only |
| `c8-path-encoding-vendored.py` | C8: the path encoder | CMP-08, RSM |
| `cmp09-shadow-contract.md` | shared lock and shared bus | CMP-09 |
