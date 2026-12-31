---
title: "calls plugin: dashboard audio bridge"
description: The calls plugin adds the server side of a WebRTC audio bridge to the dashboard. There is no call button yet, so it is not usable end to end.
---

The `calls` plugin adds the server side of a WebRTC audio bridge between the dashboard and a host that runs a voice app. It is **not usable as a phone call yet**: the dashboard has no call button or in-call bar. It is off by default.

## Status

| Part | State |
|---|---|
| Four dashboard routes for offer, ping, hangup and state | merged |
| Call button and in-call bar | not built |
| A test tool for the voice app (`etc/calls/cct-call-mcp`, one status tool) | in the tree, installed by nothing |
| Audio service and read-only fleet tools for a call | in review, not merged |

The bridge was tried with the WebRTC library against stand-in audio programs. The committed tests use a stand-in for the library.

## Enable it

```ini
# ~/.cct/config on the dashboard host
CCT_PLUGINS=calls
CCT_PLUGIN_CALLS_PYTHON=/home/me/calls-venv/bin/python
```

Restart the dashboard.

## What it needs

- Linux.
- A Python with `aiortc` (the docs use a venv with `aiortc==1.18.0`).
- `parec` and `pacat` (from `pulseaudio-utils`) and the audio devices on the call host.
- `CCT_DASH_LOCAL_CHECK=enforce` (the default). Otherwise a call offer is refused with 503.
- Permission for the dashboard user to open the call host's audio socket. You grant this yourself.

## What it adds

| Route | Does |
|---|---|
| `GET /api/calls/state` | whether a call is active |
| `POST /api/calls/offer` | start a call; one at a time |
| `POST /api/calls/ping` | keep it alive; it ends after 20 seconds without one |
| `POST /api/calls/hangup` | end it |

| Setting | Meaning |
|---|---|
| `CCT_PLUGIN_CALLS_PYTHON` | python that has `aiortc`; default the dashboard's own |
| `CCT_PLUGIN_CALLS_FLEET` | fleet of the identity a call press registers |
| `CCT_PLUGIN_CALLS_PROJECT` | project of the identity a call press registers |
| `CCT_PLUGIN_CALLS_INTO` | sessions on other computers that may be called |

No CLI verbs. Details are in `docs/CALLS-BRIDGE.md`.

## Security notes

- Whoever passes the dashboard's owner check can talk into the app and hear it. That is the feature.
- Media ports are opened only on the dashboard's own loopback and tailnet addresses.
- Opening the audio socket to the dashboard user lets every process of that user send sound into and record that audio session.

## Questions

### How do I make a call from the dashboard?

You cannot yet. The routes exist, but the page that uses them is not built.

### How do I check that the host is ready?

Run `cct plugins check calls`. It reports missing programs. It does not check that `aiortc` is installed or that the local user check is set.

## Related

- [Plugins](/plugins)
- [Dashboard](/dashboard)
- [Coming](/plugins/coming)
