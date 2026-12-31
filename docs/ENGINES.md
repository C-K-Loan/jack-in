# Engine support

"Send check" is how strong the proof is that a message reached the agent.
`transcript`: cct finds your text in the engine's own session store (a file or database). `screen`: cct can only see
that the agent's screen went busy, which cannot tell your turn from one already running.

The tests listed use fixtures, stubs or captured screens, not a live model. **No engine was run
against a real model for these docs**; only `dummy` was run end to end. "Captured on" is the
engine version the screen markers were recorded from; other versions may be read wrongly.

| Engine | Send check | Resume | `--yolo` passes | Captured on | Evidence |
|---|---|---|---|---|---|
| `claude` (reference) | transcript | by id | `--dangerously-skip-permissions` | socket send needs 2.1.224+ | `test/test_spn.py`, `test/test_ipc.py`, `cct/engines.py` |
| `codex` | transcript once cct knows the conversation id | by captured id; refused without one | `--dangerously-bypass-approvals-and-sandbox` | 0.174.0 (send check) | `test/test_codex_confirm.py`, `test/test_cxid.py` |
| `vibe` | transcript | by id, else fresh | `--auto-approve` | 3.2.3 | `test/test_vibe.py`, `test/test_vibe_store.py` |
| `opencode` | transcript (its own database) once cct knows the session, else screen; private fleets: never read | by id, else fresh (reported) | no flag | 1.19.x | `test/test_opencode_store.py`, `test/test_opencode_resume.py` |
| `gemini` | screen | by id | `--approval-mode yolo` | 0.70.0 | `test/test_gemini.py` |
| `qwen` | screen | by id | `--approval-mode yolo` | 0.28.4 | `test/test_qwen.py` |
| `pi` | screen | by id | no flag: **pi never asks** | 1.6.0 | `test/test_pi.py` |
| `goose` | screen | by name | no flag (goose's own `GOOSE_MODE`) | 1.60.2 | `test/test_goose.py` |
| `aider` | screen | from its history file | `--yes-always` | 0.86.2 | `test/test_aider.py` |
| `crush` | screen | **no**: starts fresh | `-y` | 0.102.0 | `test/test_crush.py` |
| `agy` | screen | newest conversation (`--continue`), not by id | `--dangerously-skip-permissions` | not verified | `test/test_agy.py` |

Fresh `claude`, `codex` and `opencode` agents get cct's MCP tools without any setup
(`CCT_MCP_DEFAULT=off` opts out). For codex this needs a version with `--no-daemon`; no
`~/.codex` config file is written (`test/test_mcp_codex.py`).

Account switching works for `claude` and `codex`; the idle reaper only stops `claude` sessions
(`supports_account` and `reapable` in `cct/engines.py`).
