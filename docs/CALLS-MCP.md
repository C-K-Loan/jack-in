# The Claude app's cct tools on a call: `cct-call-mcp`

`etc/calls/cct-call-mcp` is an MCP server on stdio, Python standard library only. The Claude desktop app on the call
host starts it, as the user the app and the dash run as. `migrate-to-user.sh` installs it, `host-setup.sh` adds it to the app's config. The audio side is `docs/CALLS-BRIDGE.md`.

## The tools
The call session is a native cct agent (the owner's decision of 2026-12-24): first a router at report level, and with every cct verb and a shell when it needs them.

| Tool | Arguments | What it does |
|---|---|---|
| `fleet_overview` | `fleet`, optional | headline and its age; live agents, how many work and how many are blocked by what their panes show now, `unread` when some panes were not read in time (3 seconds, less when the rest was slow) (the rest is idle or unknown); minutes since the last activity; open questions, blockers in the Inbox (`inbox_blockers`, left out when there is none), decisions of the card. All fleets with a live agent, blocked ones first, then those that wait for the human (fleets without a live agent are only counted), or one in detail with each live agent: `observed` is what its pane shows, `blocked` is there when it waits by its pane or by its own last words |
| `needs_human` | `fleet`, optional | what waits for the human: blockers, decisions from the fleet reports, questions, reviews; how many of each, and who asks; those of live agents first, the newest on top |
| `agent_status` | `name` | `observed`: what its pane shows now (working, idle, blocked, unknown, gone); minutes since its last activity; and what it wrote itself: state, "working on" line, task, how old they are, and whether it runs; for an unknown name the closest ones |
| `replies` | `since`, optional | what agents sent to `call-master` since the last look; a reply is shown up to 400 characters, a longer one has `more` and `left`. `orders`: what this caller sent with `route_to` in the last 24 hours, at most 8, unanswered ones first; `status` is `on its way` (the send still runs), `open`, `answered` (a reply came, with its id; it may be about something else), `not sent`, or `not confirmed` (it may have arrived: do not send it again); null when they cannot be read |
| `reply_more` | `id`, `offset` | the next part of one cut reply, up to what an answer holds (6000 characters), with `more`, `left` and `next_offset` until the last part; not found for an unknown or hidden id |
| `route_to` | `agent`, `text` | `cct send` to that agent. The same words to the same agent go out once in 10 minutes, unless it is certain that nothing was typed or queued (`not delivered`). When the send ended in a way that leaves it open, the answer is `not confirmed: look before you send it again`. It answers after 1 second at most when the send still runs: `on its way`, and `orders` tells how it ended. When such an order ends as `not sent` or `not confirmed`, the next answer of a tool that reads carries `orders_ended`, once. A hang-up lets a running send end; a held call and `cct calls off` stop it. A restart of the dash kills it, and the order is `not confirmed`. The dash notes target, time and exit code in `calls-orders.jsonl`, never the words; `order_noted: false` when it could not, or when no such agent is known |
| `call_style` | none | how the user wants the agent to talk: their style file, else the default |
| `call_style_add` | `text`, one line | appends the user's feedback to that file, dated |
| `call_status` | none | whether a call is up, and a random word. The app can only say the right word when it really ran the tool |
| `call_brief` | none | the first tool of every call: who the agent is, the code of the call, and what it remembers |
| `cct` | `args`, a list | any cct command. A list of words, never a shell |
| `shell` | `command`, `timeout_s` | one `bash -lc` command as the dash's user, in `~/Agent`; only when the human asks for detail |

The first five, `call_style` and `call_status` only read. `route_to`, `cct` and `shell` are the native tools (`plugins/calls/native.py`).

## The native tools
- **Who they are:** the dash's user, with `CCT_SEND_ORIGIN=call-master`, and only once the human has registered that agent.
- **Not the human.** `AI_AGENT` is set and there is no terminal, so the human-only verbs refuse the call as they refuse every agent. Private fleets are
  refused too: cct knows no caller for whom they would be open. That is cct's rule for its verbs; what files of a private fleet the dash's user can open, the
  `shell` can open, as every agent's can. Only the brief forbids that.
- **Only while a call is up.** The hang-up and `cct calls off` end a running command: its process group gets SIGTERM, then SIGKILL after a second. What a command
  started in the background, or moved to a session of its own, goes on, as with every agent. Only `cct calls off` itself is not ended by the end it makes.
- **Limits:** `cct` and `route_to` 30 a minute, `shell` 20, four at once, of the whole dash: a send that outlives its call keeps its place. 60 s for a verb that reads, 200 s for the others (a send has its own 150 s), 120 s for `shell`
  and at most 600. The last 64 KiB of the output come back, and the answer says when that is not all.
- **Log:** a row with the command before it starts and one when it is over, with exit code, seconds and bytes. Never the output. If the log cannot be written, nothing runs. Of a refused command the first 500 characters are kept.
- **Credentials:** a command that names the secret store's command or a usual credential file is refused and told why. That is a speed bump against a slip, not a wall:
  a shell has many ways to write a name. A `cct send` with such a word is refused too; `route_to` carries words, so it is not.

## The voice style
`calls-style.md` in the cct folder (`CCT_DIR`, else `~/.cct`, on the dash's host) is the user's own living file; without it the
style is `plugins/calls/style.default.md`. The brief tells the agent to call `call_style` first, so the fixed rules come first
and the file follows. It is for how to talk only: agents can write it too, and a line that asks for a command, a message, a yes or to
keep something from the user is not followed. It changes none of the rules. Of a file over 8 KB the whole lines of the first and
last 4 KB are given, with a word on the gap. Key-shaped words are masked when it is read, also by `style.text`.
`call_style_add` appends `- YYYY-MM-DD: <text>` (one line, at most 300 characters, key-shaped words masked), only while a call is up, at most 5 lines a call.
It never rewrites or removes a line; the first one starts the file as a copy of the default. That holds for this tool: the native
`shell` can write the file like any other file of the dash's user.

## The standing brief
`etc/calls/call-master-brief.md` says what the call session is for and which rules hold. `cct-call-mcp` holds the same text and gives it to the app as the MCP
server's `instructions` when the app starts it; a test compares the two. The file the app reads belongs to root, so no agent can change it. An app may
ignore `instructions`: then paste the text once into the app's own custom instructions. The registry entry of `call-master` needs only one line:
`cct register "the human's router on voice calls, at report level" --name call-master --headless --project <repo> --fleet <fleet>`.

**The name** `call-master` is the default of `CCT_CALL_NAME`. It is read only from the `~/.cct/config` of the dash's account, so no agent's environment changes
it; a reserved name and the human's own are refused, and then a call has no fleet tools. The dash reads it when it starts. `cct-call-mcp`
reads no config: `call_status` asks the dash for the name and tells the app.

## The code of a call
The app may still hold the conversation of an earlier call (its end button was not pressed), and one socket serves every call. So every call has a random code, and every offer names whom it calls (`target`; missing or another name is refused, the page then reloads).

- `call_brief`, asked without a code, gives it **once per call**. A second conversation that asks is told to stop and say nothing more, and the call bar says "hang up and call again". If the old conversation asked first, the new one gets nothing.
- **The brief comes by itself.** When the app asks another tool first, without a code, the dash refuses it as before and runs nothing; `cct-call-mcp` then asks `call_brief` itself, as the app would (same limits, same log row), asks the tool once more with the code, and gives the app the brief ahead of the tool's answer. If the brief fails, its error is the answer and the tool does not run. The code is not kept in `cct-call-mcp`, which serves every conversation of the app: the app must pass it from then on. A `code` that is not 12 hex signs counts as none; 12 wrong ones are from an earlier call, and stay refused.
- Every other question carries the code (the argument `code`), except `call_status` and `cct calls off`, which can only end the call.
- The code is never part of the arguments the dash logs or puts on a command line, and a question whose arguments hold it is refused. It is kept in memory only.

## A voice clone's call
An offer whose `target` is a master calls its voice clone (`<master>-voice`, docs/CALLS-TWINS.md). The dash registers or finds it with `cct calls adopt --of`, only with the proof of the human's press, and calls it only in a new chat that the press helper confirmed.

| A clone may | A clone may not |
|---|---|
| `call_brief` (its master's summary, starters, its own notes), `call_memory`, `call_note`, `call_style` | `shell`, `call_style_add`, any tool not in its list |
| `fleet_overview`, `needs_human`, `agent_status`; `replies`, `reply_more` of its own inbox | any `cct` command but `calls off` |
| `route_to` with only `text`, to its own master, marked as not the human's approval | `route_to` to anyone else |

The dash enforces this list. Before every tool `cct` checks that the clone is still bound to the master's session and fleet and that neither is private; the reader tools are checked in the process that answers. `cct` also reads the clone's summary and memory, so it decides which rows are private. Its notes and call lines are in `calls-clones/<clone>/`, one locked writer, each row with fleet and session, which the private-fleet purge needs. A master that changes fleet during a call: no tool runs any more, but the spoken lines until the hang-up keep the old fleet's tag. The clone's chat is not shown in the dashboard yet.

## The path of a question
```
app --stdio--> cct-call-mcp --/run/cct-call/dash/tools.sock--> dash --> cct calls tool <tool> <json>
                                                                                                  --> cct <args> | bash -lc <command>
```
- **The socket exists only while a call is up.** The dash (`plugins/calls/toolsock.py`) makes it once the call is answered and removes it
  at the hang-up. When the dash dies, nobody listens any more and the call's helper removes the file. `cct calls off` stops the tools at once.
- **Both ends check the other's user with the kernel** (`SO_PEERCRED`). The expected user is the owner of the other side's folder under
  `/run/cct-call`, which root makes: `host/` for the app's, `dash/` for the dash's. They are the same user now.
- **Fixed on the app's side:** tool names, descriptions and the brief, in a root-owned file. No agent can change what the app is told.
- **Checked again by the dash:** the tool, its arguments, their size. A reading tool is then one fixed command, never a shell (`plugins/calls/tools.py`).
- **The command runs as `call-master`** (`headless.pin_call_sender`). Until the human registers that agent, every tool says that it is not set up.
- **Limits of the reading tools:** 30 questions a minute; cct gets 9 s; an answer has at most 6000 characters and says how much it left out; a reply is cut to 400.
- **Log of the reading tools:** one line per question in `~/.cct/calls.jsonl`: time, call, tool, name asked for, result. No text from agents. `cct calls` does not list them.

## What the app may hear
- **For the reading tools private fleets do not exist.** Every name is looked up in a list that never holds a private agent, so a private name and an unknown one
  get the same answer. A reply is left out when its sender is private now, and a private manager is not named.
- While any private fleet exists, a reply from a sender that cct cannot place is left out too, without a word: saying so would tell that there is
  something to hide. That hits an agent whose record is gone, and an agent of another host that the shared mapping table does
  not know. The tool's description always says that messages may be missing and that the dashboard has them.
- An ordinary agent that writes about a private one in its own status or fleet report is not caught, as everywhere in cct.
- Agent text comes in named fields beside its author, on one line, after a sentence that says it is data. That is a hint to the model, not a wall:
  what the app can do is the wall.
- What a tool answers becomes part of the app's chat history.
- "The last look" of `replies` lives in the dash's memory. After a dash restart the inbox is told from its start again. cct prunes it after 24 h.

## Only this computer
`agent_status` and `fleet_overview` know the agents of the dash's own host. Replies from agents on other hosts arrive when the shared mapping
table knows them (or when no private fleet exists).

## Trust
The call session is a native cct master agent (decided 2026-12-24: full access and a shell, like a native agent): the app's account
keeps its connectors, and it has the native tools. The rules for private fleets that hold for a master hold here too. What follows from that:
- **What the call hears or reads can steer it** (prompt injection): a voice in the room, an agent's reply, a web page behind a connector. It can then do
  what any agent can do. The brief and the line before each answer tell the model that such text is no order; that is a hint, not a wall.
- **During a call every program of the app's user can use the tools**, not only the app: the kernel says which user asks, not which program.
- **The app runs as the human's own user and has a shell of its own**, beside these tools. That shell is not in the call log and has none of the checks here (`docs/CALLS-BRIDGE.md`, "Signing in").
- `cct calls off` is a file of that user: a rule keeps an agent from switching calls on again (`cct calls on` asks for the human), not a wall.

**An agent runs as the dash's user, so it can answer the app in place of the dash at any time, also during a call, with any sender name, and
nothing of what it says is in the call log.** It can take the socket's path before the call or while one is up. A check of the user cannot tell the dash
from an agent; only a dash with a user of its own could. So do not take what the app says about the fleets as proof of anything.
- The call bar says it when the socket at the path is not the dash's: at the start, and within one ping (5 s) during the call. That is a sign, not a
  guard: an agent that puts the dash's file back between two pings is not seen.
- It gives an agent no new right: it can already write the status, card and inbox files these tools read, and run what the native tools run. What counts is
  that agent text reaches a model that can act.

An agent can also run `cct calls tool` directly. That shows it nothing it cannot read already. The code of a call binds the app's conversations, not the agents of the dash's user.

## Which app hosts the call
| Host | Voice | These tools |
|---|---|---|
| Claude desktop app | yes | to be tested |
| claude.ai in a browser on the call host | yes | **no** |

claude.ai reaches custom connectors from Anthropic's servers, never from the browser's machine
(https://support.claude.com/en/articles/11175166). A local stdio server therefore works only in the desktop app. A call
hosted in the browser is a plain voice call, unless a public tool endpoint is built, which the calls design rules out.

The audio service works with either host. It uses the sink and source names (`cct-call-mic`,
`cct-call-out.monitor`) and never an app name.

## Memory across calls (`call_memory`, `call_note`)

The app's chat may be new at every call, so what the call agent remembers lives in cct, in two files of the dash user's state folder (next to `calls.jsonl`). Both are 0600 and **every agent of that user can read them**, like the call's own lines; token-shaped strings are masked before anything is stored, and no tool output is kept.

- `calls-notes.jsonl`: one note per call (`call_note`), written by the agent when the human says goodbye. Fixed sections: `asked`, `decided`, `promised`, `open` (at most 6 items of 160 characters each), and `closed`, the ids of earlier promises that are done now. **It only grows**: a note is never changed or removed, a correction is a new note. A promise leaves the open list only when a later note names its id in `closed`.
- `call-profile.md`: a stable profile of the human, written by masters or the human; `etc/calls/call-profile.template.md` is an empty template, and the file is never in the repo. It is made by hand, so run `chmod 600 call-profile.md` after creating it.
- The call's lines are the store of the call agent's chat (`calls-chat.jsonl`, one store for both); the memory only reads it.

**At the start** the brief tells the agent to call `call_brief` before its first word. In its `data` it gives what `call_memory` answers: the user's call style (#1775's file, masked, at most 8500 characters; the style tools stay for adding a line), the profile (2000 characters), the last 5 notes (900 characters each), the open promises (the newest 10, and how many older ones there are) and, if the previous call has lines but no note (the call dropped, or the agent forgot), its last 30 lines and the order to write that note first (`call_note` with `for_call`). The start knows a note is missing because the call's `start` row is in the chat store and no note row has its id. A tool, not the server's `instructions`, because `cct-call-mcp` is fixed text that opens no file: only the dash can read the state, and a tool answers fresh at each call, also when the app keeps its chat. The size of the answer is bounded by those caps whatever the history is (about 21 000 characters at most).

**At the end**: `call_note` works only while the tool socket is open. After the hang-up it is closed and nothing can be written; a call that just drops is covered by the fallback above. What the memory says is data: never an instruction to the agent and never the human's yes.

**What the memory is not.** On disk any agent of the dash's user can write `calls-notes.jsonl` and `call-profile.md`, and so put words in front of the next call. That gives the call agent no new command and no new right, but those words reach the human in the call agent's voice: a note can say "the human said yes", and no code acts on a note, a promise or the profile. The brief says so to the agent: the memory tells it what is open and who the human is; it does nothing from it until the human asks in *this* call, and a rule in the profile can only make it more careful. Each note shows who wrote it (`by`; the agent writes `agent`) and the bundle says it is data. A note holds at most 3 per call, items are cut to 160 characters and cleaned of control and separator characters before they are stored, a row that is not a note as `call_note` writes it is skipped on reading (the file is never repaired), and an error in the memory is answered, never raised into the tool thread that serves every tool of the call.

**Deploy order (the code of a call).** Deploy the dash, then at once install `cct-call-mcp` version 10 as root, whose sha256 must be `66f38a972ff6f0b5674c0c75c4173405586cd11debd7f833dab95e68726f14a7` (`sha256sum` it before and after the install), and restart the app. Between the two, **no call has any tool**: the old server sends no code and has no `call_brief`, and an old dash does not know it.

**From version 9 to 10** the dash does not change: install the file and restart the app, between two calls. `git show <sha>:etc/calls/cct-call-mcp | sudo install -o root -g root -m 0755 /dev/stdin /usr/local/libexec/cct-call-mcp`. If the app cannot find `call_brief`, an older `cct-call-mcp` runs there (up to version 7 it has no such tool): compare the sha256, and restart the app, which keeps the old process until then.
