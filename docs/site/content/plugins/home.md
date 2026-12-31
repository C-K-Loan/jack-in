---
title: home plugin
description: "An optional plugin that adds a list of your recent messages and the replies to the dashboard's fleet report."
---

# `home`

An optional plugin. It needs the dashboard, on Linux or macOS. Rows from remote hosts also need
key-based ssh to each of them.

Dashboard extras for the person running the fleet. Today it adds a "last messages from you" list
at the bottom of the fleet report: each recent human message with the agent's first reply, also
shown by `cct fleet-report show`. It adds no CLI verbs.

```ini
CCT_PLUGINS=home
```

Restart the dashboard after enabling it. `CCT_HUMAN_NAME` sets what the dashboard calls you.
