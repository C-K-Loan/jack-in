# contracts/ — the engine's published surfaces

What an app may depend on, as JSON Schema (`schemas/`) plus golden fixtures (`fixtures/`), with a
stdlib validator (`check.py`). See MONOREPO.md for the rules; this file is the how-to.

## For the engine (cct)
`test/test_ctr.py` runs the real verb in the sandbox and validates its output with `check()`. If
you change a producer (`top.py snapshot`, `status.py _compose`, `bus.py`, `errors.py`), the CTR
case goes red until the schema, the fixture, `VERSION` and `CHANGELOG.md` move with it — and the
CHANGELOG line is what the architect sends to the consumers' masters.

## For an app
```python
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "contracts"))
from check import load_fixture, check          # stdlib, no install

rows = load_fixture("top-row")                 # what the engine promises to print
# feed `rows` through YOUR parser exactly as production does (monkeypatch the subprocess call)
```
Your test lives in `<app>/tests/test_<app>_contract_cct.py` (unique basename: pytest collects every app in one run), runs in well under a second, needs no
network, no tmux, no model and no keys, and is run by `make apps-contracts` (part of `make check`).
When it goes red after an engine change, the architect sends you the fixture diff; you adapt your
parser, never the engine.

## Naming
`fixtures/<schema>.json` or `fixtures/<schema>-<variant>.json` validate against
`schemas/<schema>.json`. `python3 contracts/check.py` validates every fixture.
