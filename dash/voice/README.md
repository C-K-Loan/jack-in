# Voice for the dashboard (#66)

Phase 1: a 🎤 button in every dash chat pane. Tap to record, tap again to stop (or hold and release). The clip goes to the dash, the dash hands it to a
**local** speech-to-text service on host-b, and the text lands in the message box for you to check; nothing is sent until you press send. No cloud speech
API anywhere (not the browser Web Speech API either: it ships audio to Google). The clip is held in memory for the request and never stored.

    phone/browser --(dash, tailnet only)--> dash /api/transcribe --(tailnet, X-Voice-Token)--> cct-stt on host-b (ffmpeg + faster-whisper, CPU)

`stt_service.py` is a separate process in its own venv (`faster-whisper` only); the cct engine gains no dependency. `cct-stt.service` is the user unit.

## Live mic meter (while recording)
While you record (dictation or a call) the composer shows bars that follow the real microphone level (an AnalyserNode on the recorder's own stream, ~30 fps, no second `getUserMedia`), the input device's name (`track.label`, else `enumerateDevices`, else "Microphone"), and a red **no signal** line (text + colour, a polite live region) when the level stays flat for 2 s; it clears as soon as sound returns. The AudioContext is closed when the recording ends. With `prefers-reduced-motion` it is one level bar instead of moving bars. Page-only (`dash/index.html`); test: `dash/tests/test_mic_meter.py`.

## Voice note bubble + fast poll
The moment a recording stops, the chat shows your own bubble "🎤 voice note · transcribing…", which becomes the transcribed text, then queued / sending, then delivered; it is dropped when the transcript row lands (no duplicate). A failed job drops it and the red voice line with the kept-recording buttons stays. Your own send (text or voice) also resets the chat poll backoff to the fast cadence. Test: `dash/tests/test_voice_pendbubble.py`.

## Phase 2: call a session (📞)
The 📞 button next to 🎤 starts a **call** with that agent. Loop: tap **talk**, speak, tap again -> local whisper -> your words show for 3 s with a **cancel** button
(a mis-heard sentence goes into the message box instead of to the agent) -> sent like a typed message (`cct send`, plain send: delivered when the agent is idle)
-> the dash waits until the agent has answered **and stopped working** (three quiet polls, 2 s apart; up to 10 min) -> the reply is read aloud by **local piper**
-> "your turn: tap talk". **skip reply** stops the speech/wait; **end call** closes it. Push-to-talk only (no always-on mic, no wake word).

    dash /api/speak --(tailnet, X-Voice-Token)--> cct-stt POST /speak {"text"} --> `python -m piper` (en_US-lessac-medium) --> WAV --> the page plays it

What is read: prose only. Code blocks become "a code block is in the chat", links "a link", tables are skipped, markdown marks dropped; at most ~1200 characters
(then "The rest is in the chat."). The full reply is always in the chat log. The page never speaks text from anywhere but the agent's own assistant messages.
Needs `pip install piper-tts` in the service venv and the voice files in `~/.local/share/cct-voice/voices/` (`CCT_TTS_VOICE` overrides the path).
Measured on host-b at load ~23: 60 chars -> 3.0 s wall, 190 chars (8.8 s of audio) -> 5.9 s wall. Piper starts one short process per reply and keeps nothing resident.
Phones on plain http: the in-call talk button also falls back to the native recorder (see below); playback works on plain http.

## Install (done once)
- host-b: see the header of `cct-stt.service` (venv + `pip install faster-whisper`, copy `stt_service.py`, token file, `systemctl --user enable --now cct-stt`).
  The unit binds 127.0.0.1. For any other box to reach it (the dash, the TV voice remote: one address, one token), put the box's tailnet address in `~/.cct/stt.env` (see below) BEFORE starting it.
- dash host: `~/.cct/voice.json` = `{"url": "http://<speech host tailscale ip>:8780", "token": "<same secret>"}` (chmod 600). No file = voice is off and the mic is DIMMED (tooltip + a toast on tap say why); `/api/voice` answers `enabled:false`.
- **Moving the dash to another host: copy `~/.cct/voice.json` (mode 600) with it, plus `~/.cct/voice-token` on the stt host.** It is not in the repo, so a move silently drops it (2026-12-08: the mic vanished on the phone until it was copied back). Check after a move: `curl -s 127.0.0.1:<port>/api/voice` must say `enabled:true`.

## Microphone needs HTTPS (phone)
Browsers only give a page the microphone in a **secure context** (https or localhost). The dash is plain `http://<tailscale ip>:8765`, so a phone refuses
`getUserMedia`. The mic button therefore falls back, there, to the phone's own recorder (a file input with `capture`), which works on plain http and goes
through the same transcription. For the in-page recorder on the phone, turn on HTTPS certificates for the tailnet (Tailscale admin console, DNS page) and run
`tailscale serve --bg --https=443 http://127.0.0.1:8765` on the dash host; then open `https://<host>.<tailnet>.ts.net`.

## One speech API: long audio is handled inside cct-stt
"Everybody just uses the same API, especially the chunking." Every client (the cct dash, a TV page, anything else on the tailnet) sends the **whole recording** to `POST /transcribe` and does no cutting,
retrying or loop detection of its own. The contract (same request as before: raw audio bytes + `X-Voice-Token`; old clients keep working unchanged):

| | |
|---|---|
| request | `POST /transcribe`, body = one audio file of any length up to 15 min (`CCT_STT_MAX_SECONDS` 900, `CCT_STT_MAX_BYTES` 64 MB): webm/opus, ogg, wav, mp4/m4a with the index at either end |
| several files | a recorder that was restarted every few seconds: all files back to back in the body + `X-Voice-Parts: <byte length of each, comma separated>`; they are joined into one recording first |
| answer | `{"ok": true, "text", "audio_s", "ms", "pieces", "retries", "ms_per_audio_s", "model"}` |
| partial | a piece failed after some text was made: still 200, plus `"partial": true, "done_s": <seconds covered>, "error"`; an unreadable file of a several-file recording: `"partial": true, "bad_parts": [..]`. The text so far is never thrown away, and a client must not pass it off as the whole note |
| errors | 429 `busy` + `retry_s` (4 requests are already inside: ask again), 504 `busy` (no text at all in time: ask again), 413 `too_long` (over 15 min) or too many bytes, 415 (not audio ffmpeg can read), 500 (model failure) |
| preview | `POST /transcribe?preview=1`: ONE short piece (at most 30 s) whose text is only shown. Lowest priority: answered 429 `busy` + `skipped` at once whenever a real transcription runs or waits; the caller drops that piece and does not retry |

What the service does with a long recording: cuts it into pieces of 7 to 14 s at the quietest 0.3 s of that range (up to 18 s stays one piece; 14 s is the TV page's measured limit, 20 s pieces were unstable on its
stress clip), transcribes them in order, and guards against whisper's runaway loops: an answer with a phrase 3+ times in a row over 9+ words, or more than 30 chars per second, is asked for again (3 tries), one
with under 4 chars per second on a piece of 8 s or more once more (2 tries); the fullest sane answer wins, and if every try looped each repeated phrase is kept once. Every piece has its own 30 s deadline
(a piece that timed out is tried again) and the request a budget of max(30 s, 1.5 x the audio). Sharing: one model, one worker; each request queues ONE piece at a time, so two long recordings take turns
piece by piece and a short TV command waits for a piece or two, never for a whole recording.

The vocabulary prompt (cct, dash, fleet report ...) goes to every piece on its first try. Its price: where a piece was cut in the middle of a sentence the model sometimes puts a word of the list
there instead of speech ("Cct, put that on the shopping list" for "bread. Put that on the shopping list", "...not more than tmux. 10 minutes from the station"), or drops the piece ("I'll be back." for
11 s of speech). Two guards:

1. A piece after the first gets the list plus the last 12 words of the text so far, so the model continues the speaker's sentence and not the list.
2. A piece whose text still starts or ends with a word of the list is asked for once more without any prompt (one extra try, counted in `retries`). Where this second answer has nothing there, or
   another word ("bread." where the first said "Cct,"), the prompt was talking and the second answer's edge is used. Where it has the same word in its own spelling ("T-Mux", "poll request", "C-Clough":
   letters at least 45% alike) the word was said and stays as the prompt spelled it. A retry of any kind never repeats the prompt.

This holds for a one-piece clip too (a TV command): its text is the same as before unless a list word at its very start or end was not said, and a command that starts or ends with a list word
("Claude, ...", "... the dash.") takes one more try (about half a second for a short clip). In a recording of several pieces a lower-case letter after a full stop is made a capital (with running
text in the prompt the model often goes on in lower case).

Measured 2026-12-06 on host-b with the 99 s clip cut hard every 11 s (so every cut is mid-sentence), and with a 20 s clip full of fleet words:

| prompt of the pieces after the first | "Cct," at a piece start | "tmux." at a piece end | piece lost | fleet words heard |
|---|---|---|---|---|
| the list (as before) | yes | yes | yes ("I'll be back.") | 7 of 7 |
| none | no | no | no | 2 of 7 ("Open Teamocks on C-Cloe and look at the poll request") |
| the last words only | no | no | words lost in most runs | not measured |
| the list + the last words (now) | no | no | no | 7 of 7 |

Through the service with forced hard cuts (pieces of 11 s and of 8 s, 109 pieces): no list word in the text (before: "tmux." in one of 46). 16 short clips that really start or end with a list
word ("Cct, show me the dash.", "Then open tmux.", "Now look at host-b."): all 16 kept. Bench (`stt_bench.py`, 22 cases incl. the fleet-word clip): all pass, speed unchanged.
With the service's own cuts (at pauses) the old code did not leak in 106 pieces of the same clip: the leak needs a cut inside a sentence, which happens when someone talks for 14 s without a pause.

Measured on host-b with real audio (`voice/stt_bench.py`: piper speech, base.en, 4 threads, the box at load ~20; "matched" = share of the spoken words found in the transcript):

| case | audio | pieces | wall | ms per audio second | result |
|---|---|---|---|---|---|
| 5 s webm/opus (model already loaded) | 4 s | 1 | 0.7 s | ~170 | ok |
| 90 s webm/opus / m4a index-at-end / wav | 99 s | 9 | 7.5 to 8.2 s | 75 to 83 | 0.97 to 0.98 matched |
| 5 min webm/opus / m4a | 314 s | 28 | 21.5 to 24.1 s | 69 to 77 | 0.97 matched |
| loop-prone: repeated commands under pink noise with 11 s noise-only gaps | 47 s | 4 | 3.7 s | 78 | every word once, 2 retries, no runaway |
| 80 s sent as ten 8 s files, cut mid-word | 80 s | 7 | 6.2 s | 77 | 0.97 matched |
| two 5 min recordings at once | 2 x 314 s | 28 each | 43 s each | ~137 | both whole, 0.97 |
| a 4 s clip sent while those two run | 4 s | 1 | 2.0 s | | ok (it does not wait for them) |
| a preview while those two run | | | 0.0 s | | 429 skipped |
| webm cut off in the middle | 50 s readable | 4 | 3.4 s | | what is readable is transcribed |
| the second half of a webm (no header), random bytes | | | 0.1 s | | 415 |
| 15.5 min recording | | | 1.5 s | | 413 too_long |

Limits of the measurement: synthetic speech, one voice, one run. The TV page's own stress clip was not available to this test (the loop-prone clip here is home-made), and real phone recordings were not measured.
Pure tests (fake engine): `tests/test_stt_long.py`.

## Live dictation: live text in the message box while you talk, each stretch transcribed once
While recording, the page restarts its recorder every few seconds (at the first pause after 5 s, at the latest after 12 s; 8 s fixed where it cannot listen to the level). Each of those files is (1) written to
IndexedDB at once and (2) sent as a **preview** (`/api/transcribe` with `preview: true`), whose text is the **live text**: it is written straight into the message box, after whatever was typed there,
dimmed and in italics. Live text is display only: while it is in the box the box cannot be typed into, nothing can be sent from it and it is not saved as a draft; a piece the service skipped shows as "…".
At stop the job's text replaces it: with stop = send the box is emptied and the message goes out; with "review before send" the live text stays, still dimmed, until the final text
takes its place as normal, editable text (if the transcription fails the live text is taken out again). If something else changed the box while recording, the box is left alone from then on and the live
text goes back to the status line. On stop the page hands **every file of the recording, in order,** to `/api/voice-send` in one POST. A file that already has live text goes **with that text** and the server does not transcribe it
again (USER 12-24: never both); only what the live text does not have (the last stretch, a skipped one) is transcribed, and with no live text at all the whole recording is, in one request
(`X-Voice-Parts`). The audio goes up either way: it is the voice bubble. A transcribed text is never thrown away: if its delivery fails it goes into the message box, and if the page
said "not sent" only because it got no answer, it keeps asking for 15 minutes and shows what the job made. Review before send", a retry of a kept note and an audio file from the phone's recorder
use the same job with `review: true` (nothing sent, the text lands in the message box). The page stops a recording at 14:45. The page no longer asks for a final text itself (only a call turn still does).

The service cannot be knocked over by it: one model in memory behind one worker thread, at most `CCT_STT_INFLIGHT` (4) clips inside (the 5th gets 429 "busy" at once; the page waits and retries), a deadline per clip (30 s, `CCT_STT_CHUNK_TIMEOUT_S`; longer for a long clip, see below; answers 504 instead of hanging; a clip still queued then never runs), and a load-aware fallback: when the last 3 clips each took longer than 0.8 x their audio (`CCT_STT_SLOW_RTF`) the
service drops the main model and answers with `CCT_STT_FALLBACK_MODEL` (tiny.en in the unit file), trying the main one again after 5 min (`CCT_STT_RETRY_MAIN_S`). `GET /health` shows model, inflight / limit and the recent speed.
Reinstalling the unit, in this order (on a box whose clients dial its tailnet address, the dash and TV voice both):
1. `echo 'CCT_STT_BIND=<this box tailnet address>' > ~/.cct/stt.env`
2. `cp cct-stt.service ~/.config/systemd/user/`
3. `systemctl --user daemon-reload && systemctl --user restart cct-stt`
4. check: `ss -ltn | grep 8780` shows the tailnet address, not 127.0.0.1.

Without step 1 the unit still starts and shows "active", but listens on loopback only: the dash mic and read-aloud answer 502 "the transcriber did not answer" (also with the dash on the same box, since `~/.cct/voice.json` holds the tailnet URL), and TV voice fails the same way.

Model measurement, host-b at load ~40 (16 cores, 4 threads, int8), 32 s of synthetic speech (piper) with this fleet's vocabulary, cut into 5 s chunks like the live path, WER on the exact text; a noisy copy
(gain 0.6 + noise) in the second number. `s/chunk` = seconds to transcribe one 5 s chunk (real time needs < 5):

| model | WER clean / noisy | s per 5 s chunk (avg, max) | keeps up? |
|---|---|---|---|
| tiny.en | not measured (fallback only) | about 1 s (earlier bench, quiet box) | yes |
| base.en | 0.05 / 0.15 | 3.5 (13) clean, 1.8 (3.1) noisy | yes, mostly |
| small.en | 0.06 / 0.09 | 9.4 (31) clean, 5.7 (8) noisy | no at this load (about 1-2 x real time) |
| distil-large-v3 | 0.05 / 0.06 | 22.9 (26) clean, 24.2 (29) noisy | no (about 4.6 x real time) |
| large-v3-turbo | 0.11 / not run | 20.7 (28) | no |
Pick: **base.en** (keeps up at this load, as before) with **tiny.en** as the emergency fallback. small.en is the better model on noisy audio and would be the choice on a quiet box; with the fallback on, setting
`CCT_STT_MODEL=small.en CCT_STT_FALLBACK_MODEL=base.en` gives small.en when the box is quiet and base.en when it is not. The distil / turbo models are far out of reach on this CPU at this load.
Limits of the measurement: synthetic (TTS) speech, one speaker, one run each at one load level; real microphone audio and accents were not measured.

## Voice notes in the chat ("like WhatsApp, with a little play button, and below it the text")
A voice note that went to an agent shows in the chat history as a voice bubble: play / pause button, progress bar, duration, and the transcript right below it in the same bubble. The agent gets the
text, exactly as before; the audio is not sent to it.

* **Storage** (`voicenotes.py`): `~/.cct/dash-voice-notes/<clip>/` holds `meta.json` and the recorder's own files (`p0.bin`, `p1.bin`, ...: webm/opus from Chrome, mp4/aac from Safari), directory 0700,
  files 0600. `CCT_DASH_VOICE_NOTES_DIR` moves it. **Nothing is ever deleted there**: a voice note is part of the chat history. Size is what the browser recorded: measured with Chrome's recorder
  0.92 MB per minute (15.8 KB per second; a 15 min note is about 14 MB). Safari's mp4 was not measured.
* **When it is stored**: stop = send: by the dash, the moment the transcript exists and before the text is sent. Review before send: at the same moment, without a message; when the text is sent the
  page names the note (`/api/send {"voice": [clip]}`) and the dash links it to the text that really went out (edited or not). A note whose text was never sent stays unlinked on disk (not shown, not deleted).
* **How a chat row finds its note**: the chat is read from the agent's transcript, which knows nothing of audio. `GET /api/chat` adds `voice: {clip, dur, n, size}` to a human row when a kept note for
  that agent has the same text (white space ignored, the first 200 characters decide, nearest in time within 6 hours). Old messages have no note and render as before.
* **Playing**: `GET /api/voice-note?clip=&part=` serves one file and wants the page's per-boot token (`X-Dash`), so a bare link does not play. The page fetches the files, plays them one after the
  other through one audio element (started inside the tap, which iOS requires) and keeps them for the page's lifetime.
* **Limits**: an agent that is renamed loses the link to its older notes (the files stay). A note recorded in one browser may not play in another (webm on an old iPhone): the bubble then says
  "cannot play this recording here", the transcript is still there. Tested with Chromium's real recorder end to end and with WebKit (iPhone 15 profile) on WAV files; not on a real iPhone.

## A recording is never lost
Every part of a recording is written to **IndexedDB in the browser** the moment it exists and stays there until its text has gone out: sent, accepted by the send queue, or in the message box under
"review before send". Whatever fails (the transcriber, the dash, the network, a reload, a closed tab, a phone that locked) the clip comes back in the chat's status line with four choices:
**play** (listen to it), **retry** (the whole recording is transcribed again), **send as audio** (no transcription: the browser turns the kept parts into one 16 kHz mono WAV, uploads it in 3 MB slices to
`/api/voice-audio`, the dash stores it as `~/.cct/dash-uploads/voice-<stamp>-<clip>.wav` (on the agent's own host for a remote agent) and the agent gets a normal message ending in
`[voice note, audio only (not transcribed): <path>]`), **discard** (asks twice). A kept note is offered again when its chat is opened, for 7 days; after a reload a retry never sends by itself: the whole text lands
in the box, in order, for a check. One tab owns a kept clip (Web Locks), so a second tab never offers a recording the first is still making. A clip the dash took over (fire and forget) is asked about first
(`/api/voice-send-status`): delivered = removed silently, still transcribing = left alone, unknown = offered with a warning to check the chat. No IndexedDB (private mode) = memory only, as before. Call turns are not stored.

(History, superseded by "One speech API" above: the cutting moved into the service, the cap is 15 min and `truncated` is gone.) Long recordings, and why pieces AND a longer deadline: the page already cut a recording into pieces and transcribes them one request at a time, in order, each piece retried on its own, so that stayed the
main path (it also gives the live text). Pieces are now cut **at the first pause after 5 s, at the latest after 12 s** (a level meter on the microphone; 8 s fixed where the page cannot listen), instead of every 4 s:
fewer words cut in half. The service deadline was the other half of the bug: a flat 30 s failed any single clip over about 65 s when whisper took its slow retry path (504, and a one-clip caller had nothing
else to retry with). It is now `max(30 s, CCT_STT_TIMEOUT_PER_AUDIO_S (1.5) x the audio length)`: short pieces (ours, the TV page's 7-14 s) keep exactly 30 s, a 95 s clip gets 142 s, the 120 s cap 180 s
(the dash waits 200 s for a whole clip). One-clip callers remain: a call turn, an audio file the browser cannot decode, other clients of cct-stt. A clip cut at the 120 s cap answers `truncated: true` and the page says so.
Parts are queued in the order they were recorded, not the order the recorders finish (a stop right after a cut used to be able to swap the last two).

mp4 with the index at the end (non-faststart: a phone's own recorder, any plain `.mp4`/`.m4a`): ffmpeg read the clip from a pipe and cannot seek there, so every such file over a few seconds failed with 415
(measured: 10 s fails, a 3 s file slips through ffmpeg's buffer). The service now gives ffmpeg a seekable input that stays in memory (a Linux memfd; the audio is never written to disk, the human's rule for voice audio; a 0600 file in a fresh 0700 folder only where there is no memfd). What browsers record: Chromium/Firefox webm or ogg with opus; Safari (macOS and iOS)
mp4/AAC, and from 18.4 also webm/opus, which the page asks for first. Safari's mp4 is expected to be **fragmented** (index first, readable from a pipe), which would make the phone's own recorder app
(the plain-http fallback) and audio files the failing case rather than the in-page recorder; that part is NOT verified on a real iPhone/Mac (WebKit on Linux has no Safari recorder). It no longer matters for
correctness: the service reads both layouts, and the test covers plain, faststart and fragmented mp4, m4a, webm and wav with real ffmpeg.
Not changed: base.en repeating itself on repetitive audio (rare; the fixes are decoder settings that need a WER run to justify).

## Voice send is fire and forget (default)

Tap stop = done. While recording the page shows the live preview. On stop it makes ONE POST to `/api/voice-send` with a clip id, the text already in the box and every audio file of the recording
(up to ~44 MB; more = kept, "send as audio"). The dash then owns the send (`voicesend.py`): it gives the speech service only the files that came without live text, joins the text
after the box text and sends it through the normal per-agent send queue, even if the phone locks or the tab closes. It holds its place in the agent's queue from the moment it is accepted, so a
typed message sent right after arrives after it. Same clip id again (phone retry) = the existing job, never a second send. A transcription failure, also a partial one (the text so far is shown, not sent),
keeps the audio (memory, plus `~/.cct/dash-voice/<clip>/` on the real dash, resumed after a dash restart), shows the error with a retry button, and never blocks the agent's queue; an empty transcript is never
sent. `review: true` = transcribe only (state `done`, no queue place). The job gives up after 11 min (`DEADLINE_S`). Status: `GET /api/voice-send-status?id=<clip>`.
If the page itself cannot reach the dash (offline) the text goes back into the box and the audio is kept in the page for a retry; closing the tab in that window loses it.

## Voice choices in the dash

The chat menu's "voice…" saves two values in `voice-prefs.json` (`CCT_DIR`, else `~/.cct`) through `POST /api/voice-prefs`; `GET /api/voice` returns them. `speed` only changes how fast the page plays a read-aloud reply (the pitch stays). `style` (`usual`, `brief`, `detailed`) makes the calls plugin add one fixed sentence to the call style text (before your own lines, after the shipped default or your file's copy of it). It never writes your `calls-style.md`, and your own lines there win. The voice and speed of a live app call are set in the Claude app.

## Phase 0: what was picked and measured (host-b, 16 cores, load 30-80 during the measurements)
- **STT: faster-whisper (CTranslate2, int8, CPU), model `base.en`.** Reasons: pure pip, no compile (whisper.cpp needs a toolchain build and a model fetch step),
  handles our short English clips, int8 CPU is fine, and the model can be unloaded when idle. `small.en` is more accurate on odd words but 2.5x the CPU.
  Both were measured; with the vocabulary prompt (cct, dash, fleet report, pull request ...) base.en got the 10 s test sentence right except "game gem" for a project name.
- **TTS (phase 2): piper, voice `en_US-lessac-medium`.** Pure pip + a 63 MB model; synthesised the 9.9 s test clip in 2.7 s wall (15 CPU-s, 16 threads), i.e. faster than real time.
- Whisper on a 9.9 s clip, int8, 4 threads, quiet-ish box (bench script, direct): tiny.en 1.1-1.5 s (3.3 CPU-s), base.en 2.3 s (6.4 CPU-s), small.en 6.6-7.3 s (15 CPU-s).
- Through the running service at **host-b load 100** (the box was badly oversubscribed the whole time): base.en at `Nice=10` took 96 s for an 11 s clip; with `CPUWeight=300` and no nice
  it took 39-44 s for a 9.9 s clip. small.en at load ~30 took 13-23 s. So latency is set by host-b's contention, not by the model; a quiet box would be ~2-3 s (base.en).
  If voice has to feel instant while host-b is loaded, the answer is a smaller model (`CCT_STT_MODEL=tiny.en`, ~3x faster, a few more mistakes) or an idle core, not a bigger quota.
- Accuracy: base.en and small.en both got the 10 s test sentence right except the project name (heard as "game-gen"/"game gem"); the transcript is only a draft in the box, you check it before sending.
- CPU cost (cct_cpu_profile.py, 30 s window, two small.en clips): `python stt_service.py` = 1.4 cores average over the window (~20 CPU-s per clip); idle = 0 (model unloaded after 10 min).
  The unit runs `CPUWeight=300`, `CPUQuota=400%`, `MemoryMax=3G`, so a clip can never take more than 4 cores.
