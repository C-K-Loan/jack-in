---
title: "Hyperspace"
description: "A grid of live report screens for your swarm that you move through with the arrow keys or a game controller."
---

**Hyperspace is a wall of report screens for your agents.** It is a tab of the dashboard: a grid you move around with the arrow keys or a game controller, and every square of the grid is a screen, a small page that shows one thing about your swarm.

Open it at `/screens/hyperspace/index.html` on your dashboard. It starts in **demo mode**, with invented data, so you can look around before anything of yours is in it.

## Moving around

| Control | What it does |
|---|---|
| arrow keys, or the D-pad or stick of a game controller | move between screens |
| A (Enter on a keyboard) | open the screen |
| B | go back |
| X | open the text box |
| Menu | switch demo mode on and off |

Any game controller your browser sees as a gamepad works. Press a button once if the page does not notice it at first.

## Every slide has a number

The top left shows where you are: the row and the slide, like `2.3`, next to the workspace name and the slide's title with its place in the row ("Thought streams (3 of 5)"). Use it as a short handle when you talk about a slide, to a colleague or to your agents: say the number and the title. See [How to use voice mode](/how-to-voice-mode).

## Leaving demo mode

"Leave demo" shows your own grid. It starts empty: the screens fill with your data as your swarm produces it.

## The screens

Eleven screens also open on their own at `/screens/<name>/`, each with invented demo data:

| Screen | Shows |
|---|---|
| Swarm report | how the swarm is doing |
| Mission in progress | the work that is under way |
| Mission stats | numbers about it |
| Thought streams | what the agents are thinking about, live |
| Agent heartbeat | which agents are alive and when they last reported |
| Token flow | where your tokens go |
| PR review | a pull request, read-only |
| Human digest | a summary of what needs your eyes |
| Bundled skills | the skills that come with jack-in |
| Services | your services at a glance |
| My apps | your apps at a glance |

Each screen is a plain web page, so you can open one in a window of its own.
