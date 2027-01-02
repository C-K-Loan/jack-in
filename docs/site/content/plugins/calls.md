---
title: "calls plugin: voice calls from the dashboard"
description: The calls plugin adds a Call button to the dashboard and connects the call to a Claude desktop app on the same host, which can use cct during the call.
---

The `calls` plugin lets you call your fleet from the dashboard. The dashboard carries your voice over WebRTC to a Claude desktop app that runs on the same Linux host, and the app can ask cct about your agents while you talk. It is off by default, and it needs a host setup with root steps. During a call the app can send messages and run cct and shell commands as the dashboard's user, so turn it on only on a host you trust it with.

## What there is

| Part | What it does |
|---|---|
| Call button and call bar | in the chat of the `call-master` agent: timer, mute, hang up. A desktop also has a Call button on the home page |
| Audio service (`etc/calls/cct-call-host`) | passes sound to and from the app; installed on the host, one call at a time, 60 minutes at most |
| Tools for the app (`etc/calls/cct-call-mcp`) | read the state of the fleet, and also send messages, run cct commands and run shell commands |
| `cct calls` | status, the kill switch, checks and a test call |

## Set it up

Follow `docs/CALLS-BRIDGE.md` in the repository, section "Deploy". In short:

1. Add `calls` to the plugins on the dashboard host and restart the dashboard.

   ```ini
   # ~/.cct/config
   CCT_PLUGINS=calls
   CCT_PLUGIN_CALLS_PYTHON=/home/me/calls-venv/bin/python
   ```

2. Install the audio service as root, then run `etc/calls/host-setup.sh` as the dashboard's user.
3. Sign in to the Claude desktop app that the setup starts.
4. Set `CCT_PLUGIN_CALLS_PROJECT` (and `CCT_PLUGIN_CALLS_FLEET` in an org) in the profile file, so that the first Call press can register the `call-master` agent.

## What it needs

- Linux, with the dashboard and the audio service on the same host.
- A Python with `aiortc` (the docs use a venv with `aiortc==1.18.0`).
- `parec` and `pacat` (from `pulseaudio-utils`).
- `CCT_DASH_LOCAL_CHECK=enforce` (the default). Otherwise a call offer is refused with 503.

## The `cct calls` command

| Command | Does |
|---|---|
| `cct calls` | shows whether calls are on, whether one is up, and recent calls |
| `cct calls off` | ends a running call and allows no new one; anyone may |
| `cct calls on` | allows calls again; **human only** |
| `cct calls check` | checks that the next call would find the app's buttons |
| `cct calls smoke` | makes one test call; asks for the sudo password |

## Settings

| Setting | Meaning |
|---|---|
| `CCT_PLUGIN_CALLS_PYTHON` | python that has `aiortc`; default the dashboard's own |
| `CCT_PLUGIN_CALLS_FLEET` | fleet of the identity a Call press registers |
| `CCT_PLUGIN_CALLS_PROJECT` | project of the identity a Call press registers |
| `CCT_PLUGIN_CALLS_INTO` | sessions on other computers that may be called |

## Security notes

- Whoever passes the dashboard's owner check can talk into the app and hear it. That is the feature.
- The app's agent has tools that send messages and run commands as the dashboard's user. It is not treated as the human, so human-only verbs refuse it.
- Agents that run as the same user as the app can reach the audio service and the app. The kill switch is a rule for them, not a wall.
- Media ports are opened only on the dashboard's own loopback and tailnet addresses.

## Questions

### How do I make a call from the dashboard?

After the setup, open the chat of `call-master`, press **Call** and allow the microphone.

### How do I check that the host is ready?

Run `cct plugins check calls` for missing programs, and `cct calls check` for the app itself.

## Related

- [Plugins](/plugins)
- [Dashboard](/dashboard)
