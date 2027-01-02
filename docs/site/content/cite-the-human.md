---
title: "Cite the human by message number"
description: "When you talk to your agents by voice, nothing gets paraphrased away: every message has a number, and agents point at it."
---

You talk fast. You ramble, you change your mind halfway through a sentence, you say "the thing from before". A voice assistant that **summarizes** you before passing it on drops exactly the parts that mattered.

So there is a simple rule for voice chats with a fleet: **the words are relayed verbatim, by number.**

## How it works

1. Every message you speak gets a number in the voice chat's transcript: message 41, message 42, and so on.
2. The voice assistant hands an agent your words in two parts: a **short summary** so the agent knows what it is about, and the **message number** so it can read your exact words.
3. The agent reads message 42 as you said it, not as somebody retold it.
4. When the agent writes down a task, it puts the number on it: `M42`. Anyone who picks the task up later can follow `M42` back to what you really said.

An invented example:

> **You, message 42:** "Yeah so, the login page, it's, when I click the button nothing, well, it flashes, and then the old page again. Not on my phone though. Only the laptop."
>
> **Summary the agent gets:** "Login button flashes and reloads the page on the laptop; phone is fine."
>
> **The agent's task:** `T-7: login page reloads on the laptop (M42)`

If the summary and your words ever disagree, the words win.

## What is in jack-in today

Whatever voice assistant you put in front of your agents, jack-in keeps the number attached:

- **The ask ledger** records what the human asked for, where it came from and a reference: `cct ask add <owner> --src call --ref M42`. The source is one of terminal, chat, call or phone. See [`cct ask`](/reference/messaging).
- **Tasks** carry a reference too: `cct task add` and `cct set-task --ref <ref>`.
- **Long messages** go by file, so the shell never touches them: `cct send --file <path> <name>`.
- **Dictation** in the dashboard turns your speech into text, see [Voice](/dashboard). By default the text is sent, unchecked, as soon as you stop the recording. Turn on "review before send" to check it first.

## Rules of thumb

- Number first, summary second. A summary helps an agent decide whether to read the original; it never replaces it.
- Quote the number, not the paraphrase: "as in M42", not "as you said earlier".
- Keep real transcripts out of public places. The number is enough to point at them.
