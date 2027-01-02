---
title: "Your swarm on the go"
description: "Stay jacked in from your phone or laptop when you are away from home, on public Wi-Fi or mobile data, through Tailscale."
---

Your agents keep running on your computer at home. You reach them from your phone or laptop over [Tailscale](https://tailscale.com), a private network between your own devices. Traffic between those devices is encrypted, so it also works on hotel or café Wi-Fi and on mobile data. You do not open any port on your router.

## Before you leave

On the computer that runs your agents:

1. Install Tailscale and sign in.
2. Keep the computer awake and powered. A sleeping computer runs no agents and answers nobody.
3. Turn on SSH (on macOS: Remote Login; on Linux: the OpenSSH server) if you want a terminal from outside.
4. Note the machine's Tailscale name. The examples below call it `homebox`.

On every phone and laptop you take with you: install Tailscale and sign in to the same network. Test all of it from mobile data **before** you travel.

## Phone: the dashboard

Start the [dashboard](/dashboard) on your computer so that it also listens on its Tailscale address:

```sh
CCT_DASH_PORT=8765 CCT_DASH_TAILNET=1 python3 dash/app.py
```

Then open `http://homebox:8765` on the phone. You see every agent, answer what waits in the Inbox and send messages. Bookmark the page. Installing it as an app needs `https` or localhost, so this plain address cannot be installed.

**Read this first:** whoever can open the dashboard can drive your agents, and there is no password. Turn this on only when your Tailscale network holds your own devices and nobody else's. See [who can open it](/dashboard#who-can-open-it).

## Laptop or MacBook: a terminal

Plain SSH over Tailscale is enough:

```sh
ssh you@homebox
cct ls            # what is running
cct myapp-dev     # attach to one agent
```

If {{product}} is installed on the laptop too, list `homebox` in your hosts file (see [Remote and cross-host](/remote)) and stay in your local shell:

```sh
cct homebox:myapp-dev
cct send homebox:myapp-master "status?"
```

When the connection drops, cct retries and attaches the same session again. The agent itself does not stop when your link does.

## Checklist

- Tailscale is on, on both ends.
- The home computer is awake, on power and set to start Tailscale after a reboot.
- Every device has a screen lock.
- A lost phone or laptop: remove it from your Tailscale network at once, and treat it like a leaked key.
