---
title: "Local web dashboard and its tabs"
description: "Run the optional cct dashboard on your own machine and see sessions, inbox, timeline, logs and more."
---

The {{product}} dashboard is an optional local web page that shows every agent, what it is doing and what needs you. Start it from a checkout and open `http://127.0.0.1:8765`.

```sh
CCT_DASH_BIND=1 CCT_DASH_PORT=8765 python3 dash/app.py
```

## Tabs

| Tab | What it shows |
|---|---|
| Sessions | every agent with state, task, fleet, engine and age; click a row to chat, a fleet view groups them |
| Inbox | hard blockers, questions and review items from agents, answered in place |
| Input needed | agents waiting on a dialog or question; appears only when there is one |
| Saved | review items you starred, with their files |
| Timeline | each agent's task history as bars (partial: tasks only, not states) |
| Logs | messages and identity changes, newest first, with delivery status |
| Cct prompt cheat sheet | the instructions you can paste into an agent |
| Cct report templates | the fleet report formats |
| Machines | each host: up or asleep, load, free memory, agents running |
| Profiles | which roles, engines and runners agents launch with |
| State | one page: what waits on you, what is in flight, what went live, every fleet's report |

[Plugins](/plugins) can add tabs, for example the kanban Board.

## Who can open it

By default it listens on loopback (`127.0.0.1`) only. With `CCT_DASH_TAILNET=1` (environment or cct profile) it also listens on the machine's Tailscale address, if there is one, so a phone on your tailnet can reach it. It never listens on all addresses.

**Warning: on the tailnet, every device that can reach the port can drive your agents.** The page itself carries the token that sends, answers and kills, so whoever can open the page can use it, and many agents run with their permission prompts off. Set `CCT_DASH_TAILNET=1` only on a tailnet that holds your own devices and nobody else's (no shared nodes or devices), and treat a lost phone like a leaked key. There is no pairing step that keeps the token out of the page yet.

There is **no password**. On Linux a connection from this machine is admitted only if it belongs to the dashboard's own user (`CCT_DASH_ALLOW_UIDS` adds others, such as a local reverse proxy). Without `/proc` (macOS) local users cannot be told apart. The dashboard can send, answer, kill and upload, so read the security policy (`SECURITY.md`) before you expose it.

Agent text is never rendered as HTML. Agents of a [private fleet](/privacy) show no chat text.

## Install it as an app

Over `https` or on localhost, use your browser's Install or Add to Home Screen. The app caches only the page shell, never your data.

## Framing the dashboard

No other site can show the dashboard's pages in a frame. `CCT_DASH_FRAME_LOCK=https://app.example` lets that one `https` origin do so as well (`on`, the default, and every other value keep it closed).

## Show a chat in your own app

A private web app can show the chat with one agent in its corner. Allow the app once, then add one line to its pages:

```sh
cct widget allow https://notes.example notes-agent
```

```html
<script src="https://<your dashboard>/widget.js" data-agent="notes-agent" defer></script>
```

- The chat opens when you press the button. It shows your messages and the agent's answers. Tool output, the screen and messages from other agents stay in the dashboard.
- New messages show at once, and the top line says if the agent works, is ready, sleeps or was stopped by you. Your first words wake a sleeping agent; opening the chat never does. For an agent you stopped, the button keeps the message until it wakes.
- What you typed and did not send is kept in this browser.
- The app offers the page you are on and the text you selected. Nothing of it goes along until you press Add, and the agent sees it marked as the page's content, not as your words. Up to four pictures can go along too: paste them or press Picture.
- `data-accent="#336699"` on the script tag gives the button and Send the app's colour. `data-theme="dark"` or `"light"` sets the panel's look; without it, the device decides.
- Escape inside the chat closes it.
- `/embed/open?agent=notes-agent` is the same chat on a page of its own, for a phone or a bookmark. A link can fill it: `#text=...&url=...`. Such text is marked as coming from a link and can only be sent after you press in the box.
- `/api/widget-apps` lists which app shows which agent, for a start page.
- Mic (optional): allow the app with `--mic` and put `data-mic` on its script tag. You press Mic, speak and press Stop (5 minutes at most); the words go into the box and are sent only when you press Send. It needs `https` and the dashboard's voice service set up (`~/.cct/voice.json`). An app that sends its own `Permissions-Policy` needs `microphone=(self "https://<your dashboard>")`; `self` cannot be left out. The app itself can then use the microphone too.
- To open the chat from a button of your app, send `dispatchEvent(new Event("cct-widget:open"))`; `data-button="off"` hides the widget's own button. Typed text stays when you close it.
- The app cannot read the chat and cannot send. Press inside the chat before you type; only then do words and Enter count.
- Messages arrive as yours, marked with the app's name. A message that starts with `/` or `!` is refused: use the dashboard for commands.
- It opens only on devices that may open the dashboard. Behind a reverse proxy, the proxy must reach the dashboard over loopback and set `X-Cct-Peer` to the real client's address.
- Safari and Firefox cannot tell when an app covers the chat with something else. There, only the rule that you press inside the chat first protects you.
- If the Send button stays off, something covers the chat, or the app gives the page around it an opacity, filter or transform.

No other site can show the dashboard itself in a frame.

## Questions

### How do I open the dashboard?

Run the command above and open `http://127.0.0.1:8765`.

### How do I answer an agent's question?

Open the Inbox tab, type under the card and press Enter. It is sent with a normal `cct send`.

### Why is a fleet's chat empty?

The fleet may be private, so its text is not shown.

## Related

- [Send](/send)
- [Privacy](/privacy)
- [Plugins](/plugins)
- [Monitor and reap](/monitor-reap)
