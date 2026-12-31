---
title: opencode
description: "Run opencode agents under cct: spawn options, model choice and resume."
---

# opencode (`opencode`)

```sh
cct helper --engine opencode -m <provider/model> --fleet <fleet>
```

## Before the first start: a key file

cct starts opencode only when it finds a key file for the agent. Without one it refuses
(`has no resolvable fleet key`) and starts nothing. Write the fleet's OpenRouter key to
`~/.cct/keys/<fleet>.key`:

```sh
mkdir -p -m 700 ~/.cct/keys
(umask 077; cat > ~/.cct/keys/<fleet>.key)     # paste the key, Enter, then Ctrl-D
```

The file is found by `--project`, then `--fleet`, then the start of the agent's name
(`web-dev` finds `web.key`). Two kinds of model are different: `mistral/` models use a Mistral key
file (see [Spawn and resolve](/spawn-resolve)), and opencode's own free models (`opencode/...-free`)
need none.

cct gives each agent its own opencode data folder, so a login you made with
`opencode auth login` is **not** used. Your opencode config file is.

## A local model

Any server that speaks the OpenAI API works. Name it in `~/.config/opencode/opencode.json`:

```json
{
  "enabled_providers": ["local"],
  "model": "local/my-model",
  "small_model": "local/my-model",
  "provider": {
    "local": {
      "npm": "@ai-sdk/openai-compatible",
      "options": { "baseURL": "http://127.0.0.1:8080/v1", "apiKey": "none" },
      "models": { "my-model": { "limit": { "context": 32768, "output": 512 } } }
    }
  }
}
```

`opencode models` must list `local/my-model`. **The key file is still required**, although a local
model needs no key: any text will do. With `enabled_providers` as above opencode uses only the
local server.

```sh
mkdir -p -m 700 ~/.cct/keys
(umask 077; echo unused > ~/.cct/keys/lab.key)
cct helper --engine opencode -m local/my-model --fleet lab --new --detach
cct send helper "say hello"
cct peek helper
```

Give the server a context of at least 16K tokens: the first turn alone (opencode's own prompt plus
cct's tools) took almost 10K here. A small model on a busy CPU can take minutes for it; `cct peek`
shows `cooking` until then.

## How it behaves

- **Identity**: opencode picks its own session id; cct learns it.
- **Resume**: by session id. When that is not possible it starts fresh in the same directory and
  records it, so lost context is never silent.
- **Send check**: opencode's session database once the session is known (a message waiting behind
  a running turn is reported as queued), otherwise the screen. For agents of a private fleet the
  database is never read.
- **Keys, not accounts**: one key file per fleet (above); `--account` is refused.
  The key of a private fleet is only for that fleet's agents and the human.
- **MCP tools**: registered through `OPENCODE_CONFIG`, on by default.
- **No bypass flag**: `--yolo` passes nothing to opencode.
- **Idle reaper**: never stops an opencode session.
