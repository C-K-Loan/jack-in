---
title: "How to use voice mode for agentic dev properly"
description: "A practical guide to talking to your coding agents: dictation you can check, a hands-free call loop, message numbers that never lose your words, and slide numbers in Hyperspace so you can point at anything by voice."
---

Voice is the fastest way to give a coding agent a long thought, and the easiest way to get it wrong. Speech is messy, summaries lose things, and "that screen over there" means nothing to an agent. This guide is the short list of habits that make voice mode work for real development.

## 1. Set up voice once

The dashboard has a microphone button in every chat. You press it, talk, press it again; a speech-to-text service **on your own machine** turns the recording into text. No cloud speech service is involved. The recording is kept on that machine, in the `.cct` folder, so that the chat can play it back; nothing deletes it for you. Setup is a small service and a settings file, see [Voice](/dashboard).

**Check before you send.** By default a finished recording is sent. Turn on "review before send" and the words land in the message box first, so you fix a misheard word (a project name is the usual victim) before an agent acts on it.

## 2. Use the call loop when your hands are busy

The call button next to the microphone starts a loop: you talk, the words show for a moment with a **cancel** button, the agent works, and when it has answered **and stopped working** the reply is read back to you with a local voice. The full reply is always in the chat as well, so long answers are read in short form and the rest is there to read later.

## 3. Say long, press short, type exact

- **Say** the long things: the background, the why, the fuzzy idea.
- **Press** the short things: yes, no, later.
- **Type** the exact things: a path, a command, a number.

A voice message that starts with the goal ("I want the login page to stop reloading") and then the symptoms works far better than a list of steps.

## 4. Never let a summary replace your words

Every voice message has a number. When something is relayed to an agent, give it **the summary and the number**, and let the agent read your exact words by number. When an agent writes down a task, it puts the number on it (`M42`). The jack-in ask ledger keeps it: `cct ask add <owner> --src call --ref M42`. See [Cite the human by message number](/cite-the-human).

## 5. Point at things by slide number

Hyperspace, the grid of report screens in the dashboard, gives **every slide an index**: the row and the slide, like `2.3`. It is shown at the top left, next to the workspace name and the slide's title, for example `2.3`, "Thought streams (3 of 5)".

That number is your handle. Say it to your agent along with the title:

> "Look at slide 2.3, Thought streams. Why does the top agent show no thoughts?"

The index is short enough to say out loud and unambiguous across a whole grid; the title is what lets your agent find the screen itself, because each screen is a plain page that also opens on its own at `/screens/<name>/`. Use both. Move around with the arrow keys or a game controller; the top left always tells you where you are. See [Hyperspace](/hyperspace).

## 6. Stack the modes

Voice does not replace the keyboard or the controller, it sits on top of them. Talk while you look at a slide, type the one exact path, press A to open the next screen. See [Input modes](/input-modes).

## 7. Make questions fit the mode

If you are on voice only, a question that needs a keyboard is a bad question. Tell your agents when you change mode and ask them to keep anything that needs you short and answerable with a word: yes, no, later.

## A five-line routine

1. Turn on "review before send".
2. Talk the whole thought, goal first.
3. Read the text, fix the misheard word, send.
4. Point at anything on screen by its slide number and title.
5. Let the agent quote your message number on every task it writes.
