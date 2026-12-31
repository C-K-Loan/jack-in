// The chat page inside the widget's iframe. The page around it belongs to an app that may be hacked: it can move the focus in here, cover this frame, or
// show it while the human types elsewhere. So nothing counts as typed, and nothing is sent, before a real press inside this frame.
// All text is put in as text: no HTML is ever built here (dash/tests/test_embed.py looks for it).
(() => {
  "use strict";
  const boot = JSON.parse(document.body.dataset.boot);
  delete document.body.dataset.boot;
  const HOLD_MS = 500, SAVE_MS = 300, POLL_MS = 3000, STATUS_MS = 1000, UNKNOWN_MAX = 10, PRESS_MS = 300, REC_MS = 300000;
  const swap = (into, ...kids) => { into.textContent = ""; into.append(...kids); };   // not replaceChildren: the TV's Chromium 84 has none
  const el = (tag, id, text) => { const e = document.createElement(tag); if (id) e.id = id; if (text) e.textContent = text; return e; };
  const head = el("header"), state = el("span", "state"), close = el("button", "close", "Close");
  const warn = el("div", "warn"), log = el("div", "log"), note = el("div", "note"), form = el("div", "form");
  const box = el("textarea", "box"), send = el("button", "send", "Send");
  head.append(el("b", "", boot.agent), state, close);
  log.setAttribute("role", "log"); note.setAttribute("role", "status");
  close.type = send.type = "button"; box.maxLength = boot.max;
  box.setAttribute("aria-label", "Message to " + boot.agent); box.placeholder = "Message " + boot.agent;
  const extra = el("div", "extra"), add = el("button", "add", "Picture"), file = el("input", "file");
  add.type = "button"; file.type = "file"; file.accept = "image/*"; file.multiple = true;
  const listen = el("div", "listen"), secs = el("span", "secs"), bar = el("i", "level"), meter = el("span", "meter"), mic = el("button", "mic", "Mic");
  mic.type = "button"; listen.hidden = true; meter.append(bar);
  listen.append(el("b", "", "Listening"), secs, meter);
  const hint = el("div", "hint", "Press in the box, then you can send it.");
  form.append(box, add, file, send);
  if (boot.mic) form.insertBefore(mic, send);
  document.body.append(head, warn, log, note, extra, listen, hint, form);
  if (!boot.app) close.remove();   // this page is on its own: there is nothing to close it into
  if (boot.renewed) warn.textContent = "A new agent has the name " + boot.agent + " since " + boot.renewed + ": it is not the one this app was allowed for.";

  // ---- may a key or a press here count?
  const SEES = "IntersectionObserver" in window && "isVisible" in IntersectionObserverEntry.prototype;
  let armed = false, down = false, restored = false, linked = false, pressed = -1e9, until = 0, seen = !SEES, typed = "", busy = false, dead = false, loading = 0;
  const ready = () => armed && !restored && seen && !busy && !loading && !dead && !document.hidden && performance.now() >= until && box.value.trim() !== "";
  const paint = () => { send.disabled = !ready(); hint.hidden = dead || box.value.trim() === "" || (armed && !restored && !linked); };
  const hold = () => { until = performance.now() + HOLD_MS; paint(); setTimeout(paint, HOLD_MS + 20); };
  addEventListener("pointerdown", (e) => { if (e.isTrusted) { armed = down = true; pressed = performance.now(); paint(); } }, true);
  for (const end of ["pointerup", "pointercancel"]) addEventListener(end, (e) => { if (e.isTrusted && down) { down = false; pressed = performance.now(); } }, true);   // a finger may rest: the focus comes while it is down, or right after
  addEventListener("keydown", (e) => { if (e.isTrusted && e.key === "Tab") { armed = true; paint(); } }, true);
  addEventListener("blur", () => { armed = down = false; paint(); });
  addEventListener("focus", () => { if (!down && performance.now() - pressed > PRESS_MS) armed = false; hold(); });   // focus without a press just before it: the app moved it
  addEventListener("resize", hold);
  document.addEventListener("visibilitychange", hold);
  if (SEES) new IntersectionObserver((all) => {
    const now = all[all.length - 1].isVisible;
    if (now && !seen) hold();
    seen = now; paint();
    if (!now) quiet();
  }, { threshold: [0, 0.5, 1], trackVisibility: true, delay: 100 }).observe(form);
  else if ("IntersectionObserver" in window) new IntersectionObserver((all) => { if (!all[all.length - 1].isIntersecting) quiet(); }).observe(form);
  box.addEventListener("pointerdown", (e) => { if (e.isTrusted) { restored = linked = false; paint(); } });
  box.addEventListener("input", (e) => {
    if (e.isTrusted && armed) { restored = linked = false; typed = box.value; keepSoon(); wake(); }
    else { box.value = typed; note.textContent = "Press inside this chat first, then type."; }
    paint();
  });
  hold();

  // ---- the server
  const call = async (path, body) => {
    const r = await fetch("/embed/api/" + path, { method: body ? "POST" : "GET", cache: "no-store", redirect: "error", headers: { "X-Embed": boot.token, ...(body ? { "Content-Type": "application/json" } : {}) }, body: body && JSON.stringify(body) });
    const j = await r.json().catch(() => ({}));
    if (r.ok) return j;
    const err = j.error || {};
    if (err.code === "token") renew();
    throw Object.assign(new Error(err.message || "HTTP " + r.status), { code: err.code, status: r.status });
  };
  const KEY = "cct-embed-reloaded";
  const renew = () => {   // the dashboard restarted, or this app left the list: one reload tells which
    if (dead) return;
    dead = true; paint(); quiet();
    if (sessionStorage.getItem(KEY)) { note.textContent = "This chat is not open here any more."; return; }
    sessionStorage.setItem(KEY, "1");
    location.reload();
  };

  // ---- the draft: kept in this browser, per app and agent, until it is sent
  const DRAFT = (boot.app ? "cct-embed-draft:" : "cct-open-draft:") + JSON.stringify([boot.app, boot.agent]);   // the open page shares the dashboard's own store
  let timer = 0, going = "";   // going: the words on their way; they are no draft, or a reload would bring back what was sent
  const keep = () => {
    clearTimeout(timer);
    try { if (typed.trim() && !linked && !(busy && typed === going)) localStorage.setItem(DRAFT, typed); else localStorage.removeItem(DRAFT); } catch (e) { /* storage is off in this browser: no drafts */ }
  };
  const keepSoon = () => { clearTimeout(timer); timer = setTimeout(keep, SAVE_MS); };
  addEventListener("pagehide", keep);
  try { box.value = typed = (localStorage.getItem(DRAFT) || "").slice(0, boot.max); } catch (e) { /* as above */ }
  if (typed) { restored = true; note.textContent = "Your draft from before."; }   // else one click, on Send, would send words of last week

  // ---- what the agent does; an agent that sleeps is woken by the first words, never by opening the chat
  const WORDS = { working: "working", ready: "ready", asleep: "asleep", stopped: "stopped by you", away: "its computer does not answer" };
  let doing = "", woken = false;
  const show = (now) => {
    if (now !== "asleep") woken = false;
    doing = now;
    state.textContent = WORDS[now] || "";
    send.textContent = now === "stopped" ? "Send when it wakes" : "Send";
  };
  const wake = () => {
    if (doing !== "asleep" || woken || !typed.trim()) return;
    woken = true; note.textContent = "Waking " + boot.agent + " while you type.";
    call("wake", { ids: boot.ids }).catch(() => {});   // only a head start: the send wakes it too
  };

  // ---- the mic button: the sound goes to the dashboard's own speech service and comes back as words in the box. Never the browser's
  // speech recognition (it may send the sound to the browser's maker), nothing is stored, nothing is sent, the page around is told nothing.
  let tape = null, asking = false, turn = 0, held = null, sends = 0, other = false, ending = false;   // held: a recording whose words are not there yet; turn: the try that may still start; ending: stopped, its onstop (and so its words) not here yet
  const quiet = () => { turn++; asking = false; if (tape) tape.stop(); paint(); };
  const take_over = (words) => {
    const c = el("div"), t = el("div"), b = el("button", "takeOver", "Add to the box");
    c.className = "chip"; b.type = "button"; t.append(el("b", "", "Dictated before the last message or the change of agent"), words);
    b.addEventListener("click", (e) => { if (e.isTrusted && armed && seen) { c.remove(); append(words); } });
    c.append(t, b); warn.append(c);
  };
  const append = (words) => {
    box.value = typed = (box.value && !/\s$/.test(box.value) ? box.value + " " + words : box.value + words).slice(0, boot.max);
    keepSoon(); wake(); hold();   // Send waits: these words appeared, the human has not read them yet
  };
  const write = async (what) => {
    held = what; what.busy = true; chips(); note.textContent = "Writing down what you said.";
    try {
      const j = await call("transcribe", { data: await base64(what.blob), mime: what.blob.type });
      if (held !== what) return;
      held = null;
      if (!j.text) note.textContent = "No words were heard.";
      else if (what.sends !== sends || other) { note.textContent = ""; take_over(j.text); }
      else { note.textContent = ""; append(j.text); }
    } catch (e) { what.busy = false; note.textContent = "Not written down: " + (e.message || "no answer"); }
    chips();
  };
  const record = async () => {
    const mine = ++turn;
    asking = true; paint();
    const Sound = window.AudioContext || window.webkitAudioContext, ctx = new Sound();   // made inside the press: a phone keeps it asleep otherwise
    ctx.resume().catch(() => {});
    let stream = null;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      if (mine !== turn || document.hidden || !seen || dead) throw new Error("closed meanwhile");
      const type = ["audio/webm;codecs=opus", "audio/mp4", "audio/ogg;codecs=opus"].find((t) => MediaRecorder.isTypeSupported(t));
      const rec = new MediaRecorder(stream, { audioBitsPerSecond: 32000, ...(type ? { mimeType: type } : {}) }), parts = [], began = performance.now(), from = sends;
      const node = ctx.createAnalyser(), wave = new Uint8Array(256);
      node.fftSize = 256; ctx.createMediaStreamSource(stream).connect(node);
      const off = () => { stream.getTracks().forEach((t) => t.stop()); ctx.close().catch(() => {}); };
      let tick = 0, me = null;
      // "Listening" ends the moment the tracks do, and only for this recording: a late onstop must not hide or unhook a newer one
      const ended = () => { if (tape !== me) return; tape = null; listen.hidden = true; mic.textContent = "Mic"; mic.className = ""; };
      rec.ondataavailable = (e) => { if (e.data.size) parts.push(e.data); };
      rec.onstop = () => {
        ending = false;   // first: from here its words are `held`, which keeps the next press out
        clearInterval(tick); off(); ended(); paint();
        if (parts.length && !dead) write({ blob: new Blob(parts, { type: rec.mimeType || type || "audio/webm" }), sends: from });
      };
      const stop = () => { clearInterval(tick); if (rec.state !== "inactive") { ending = true; rec.stop(); } off(); ended(); paint(); };
      tick = setInterval(() => {
        const ms = performance.now() - began;
        secs.textContent = Math.floor(ms / 1000) + " s";
        node.getByteTimeDomainData(wave);
        bar.style.width = Math.min(100, Math.max(...wave.map((v) => Math.abs(v - 128)))) + "%";
        if (ms >= REC_MS || !document.documentElement.clientHeight) stop();   // this recording's own end
      }, 100);
      rec.start(1000);
      tape = me = { stop };
      listen.hidden = false; secs.textContent = "0 s"; mic.textContent = "Stop"; mic.className = "on"; note.textContent = "";
    } catch (e) {
      if (stream) stream.getTracks().forEach((t) => t.stop());
      ctx.close().catch(() => {});
      if (mine === turn) note.textContent = "The microphone is not available (" + (e.name || "blocked") + ").";
    }
    if (mine === turn) asking = false;
    paint();
  };
  mic.addEventListener("keydown", (e) => { if (e.repeat) e.preventDefault(); });   // a key held down starts nothing
  mic.addEventListener("click", (e) => {
    if (!e.isTrusted) return;
    if (tape || asking) return quiet();
    if (!armed || !seen || dead || held || ending || document.hidden || performance.now() < until) return;   // ending: a second recording would make the first one's words come too late
    record();
  });
  document.addEventListener("visibilitychange", () => { if (document.hidden) quiet(); });
  addEventListener("pagehide", quiet);

  // ---- what goes along: offered by the app or a link, added only by a press here; pictures
  const from = boot.app ? "" : " (from a link, not checked)";
  const KINDS = { page: "Page" + from, selection: "Selected text" };
  const offered = { page: null, selection: null }, added = { page: null, selection: null };
  let pictures = [], fresh = 0;
  const words = (kind, v) => kind === "page" ? [v.title, v.url].filter(Boolean).join("\n") : v.text;
  const chips = () => {
    swap(extra);
    if (held && !held.busy) {
      const c = el("div"), again = el("button", "again", "Try again"), drop = el("button", "drop", "Throw away");
      c.className = "chip on"; again.type = drop.type = "button";
      again.addEventListener("click", (e) => { if (e.isTrusted && armed && seen) write(held); });
      drop.addEventListener("click", (e) => { if (e.isTrusted) { held = null; note.textContent = ""; chips(); } });
      c.append(el("div", "", "A recording without words yet"), again, drop); extra.append(c);
    }
    for (const kind of ["page", "selection"]) {
      const on = added[kind], v = on || offered[kind];
      if (!v) continue;
      const c = el("div"), text = el("div"), b = el("button", "", on ? "Remove" : "Add");
      c.className = on ? "chip on" : "chip"; b.type = "button";
      text.append(el("b", "", KINDS[kind] + (on ? ": goes along" : " offered")), words(kind, v));
      b.setAttribute("aria-label", b.textContent + " " + KINDS[kind]);
      b.addEventListener("click", (e) => {
        if (!e.isTrusted || !armed || !seen) return;
        if (!on && performance.now() < fresh) return;   // it changed under the finger
        added[kind] = on ? null : v; hold(); chips();
      });
      c.append(text, b); extra.append(c);
    }
    pictures.forEach((p) => {
      const c = el("div"), i = el("img"), b = el("button", "", "Remove");
      c.className = "chip on"; i.src = p.url; i.alt = "picture that goes along"; b.type = "button";
      b.addEventListener("click", () => { pictures = pictures.filter((x) => x !== p); URL.revokeObjectURL(p.url); chips(); });
      c.append(i, b); extra.append(c);
    });
  };
  const text = (v, most) => typeof v === "string" ? v.slice(0, most) : "";
  const take = (url, title, selection) => {
    let at = null;
    try { at = new URL(text(url, 2000)); } catch (e) { /* no address, no page */ }
    const good = at && /^https?:$/.test(at.protocol) && (!boot.app || at.origin === boot.app) && at.href.length <= 2000;
    offered.page = good ? { url: at.href, title: text(title, 200) } : null;
    offered.selection = text(selection, 4000).trim() ? { text: text(selection, 4000) } : null;
    fresh = performance.now() + HOLD_MS; chips();
  };
  if (boot.app) addEventListener("message", (e) => {
    if (e.source !== parent || e.origin !== boot.app || !e.data || typeof e.data !== "object") return;
    if (e.data.type === "cct-widget:context") take(e.data.url, e.data.title, e.data.selection);
    if (e.data.type === "cct-widget:theme" && /^(dark|light)$/.test(e.data.theme)) document.documentElement.dataset.theme = e.data.theme;
    if (e.data.type === "cct-widget:theme" && /^#[0-9a-f]{6}$/i.test(e.data.accent)) {   // the Send button only; the words on it stay readable
      const n = parseInt(e.data.accent.slice(1), 16), light = (0.299 * (n >> 16) + 0.587 * ((n >> 8) & 255) + 0.114 * (n & 255)) > 150;
      send.style.background = send.style.borderColor = e.data.accent; send.style.color = light ? "#000" : "#fff";
    }
  });
  const context = () => added.page || added.selection ? { ...(added.page || {}), ...(added.selection ? { selection: added.selection.text } : {}) } : null;

  const MOST = 1500000, SIDE = 2000;
  const smaller = async (blob) => {   // a phone's photo is made smaller before it leaves
    if (blob.size <= MOST) return blob;
    const map = await createImageBitmap(blob), by = Math.min(1, SIDE / Math.max(map.width, map.height)), c = document.createElement("canvas");
    c.width = Math.round(map.width * by); c.height = Math.round(map.height * by);
    c.getContext("2d").drawImage(map, 0, 0, c.width, c.height);
    return new Promise((done) => c.toBlob((b) => done(b || blob), "image/jpeg", 0.85));
  };
  const base64 = (blob) => new Promise((done, no) => { const r = new FileReader(); r.onload = () => done(r.result.split(",")[1]); r.onerror = no; r.readAsDataURL(blob); });
  const attach = async (files) => {
    for (const f of files) {
      if (pictures.length + loading >= boot.pictures) { note.textContent = "At most " + boot.pictures + " pictures in one message."; return; }
      loading++; paint(); note.textContent = "Adding the picture.";
      try {
        const blob = await smaller(f), j = await call("upload", { data: await base64(blob) });
        pictures.push({ id: j.id, url: URL.createObjectURL(blob) }); note.textContent = "";
      } catch (e) { note.textContent = "The picture was not added: " + (e.message || "it cannot be read"); }
      loading--; paint(); chips();
    }
  };
  add.addEventListener("click", (e) => { if (e.isTrusted && armed) file.click(); });
  file.addEventListener("change", () => { attach([...file.files]); file.value = ""; });
  box.addEventListener("paste", (e) => {
    const files = [...(e.clipboardData ? e.clipboardData.files : [])].filter((f) => f.type.startsWith("image/"));
    if (!files.length) return;
    e.preventDefault();
    if (e.isTrusted && armed) attach(files);
  });

  // ---- a link that fills the box (a bookmarklet, a share menu): /embed/open only. The words after # never reach a server
  if (!boot.app) {
    const q = new URLSearchParams(location.search), h = new URLSearchParams(location.hash.slice(1)), get = (k) => h.get(k) || q.get(k) || "";
    // A stranger may have written it, and it goes out as the human's words: nothing in it may be out of sight. The same rules as _clean in srv/embed.py
    const plain = (t) => t.replace(/\r\n?|[\u2028\u2029\x85\v\f]/g, "\n").replace(/[^\P{C}\n\t]/gu, "").replace(/[^\S\n]{9,}/g, " ").replace(/\n\s*\n/g, "\n\n")
      .replace(/\[(?=\s*(?:screenshot|from|page context|end of page context)\b)/gi, "(").replace(/(?<![\p{L}\p{N}])@/gu, "(at)").trim().slice(0, 2000).trim();
    const given = plain(get("text")), url = get("url");
    history.replaceState(null, "", location.pathname + "?agent=" + encodeURIComponent(boot.agent));
    if (url) take(url, "", "");
    const fillIn = () => { box.value = typed = given; restored = linked = true; keep();   // no draft before that press: a reload would call it the human's own
      paint(); note.textContent = "This text came from a link, not from you: " + given.split("\n").length + " lines, " + given.length + " characters. Read all of it, then press in the box to be able to send it."; };
    if (given.trim() && !typed.trim()) fillIn();
    else if (given.trim() && given !== typed) {
      const c = el("div"), t = el("div"), b = el("button", "useLink", "Use it instead of my draft");
      c.className = "chip"; b.type = "button"; t.append(el("b", "", "Text from a link"), given);
      b.addEventListener("click", (e) => { if (e.isTrusted) { c.remove(); fillIn(); } });
      c.append(t, b); warn.append(c);
    }
  }

  // ---- the chat
  const shown = new Map();   // picture -> its address in this page: each is read once
  const picture = (p) => {
    if (!shown.has(p.f)) shown.set(p.f, fetch("/embed/api/img?f=" + encodeURIComponent(p.f) + "&k=" + p.k, { cache: "no-store", redirect: "error", headers: { "X-Embed": boot.token } })
      .then((r) => { if (!r.ok) throw new Error("HTTP " + r.status); return r.blob(); }).then((b) => URL.createObjectURL(b)));
    const i = el("img"); i.alt = "picture";
    shown.get(p.f).then((u) => { i.onload = toEnd; i.src = u; }, () => { shown.delete(p.f); i.replaceWith("[image]"); });
    return i;
  };
  const LINK = /https?:\/\/[^\s<>"'`]+/g;
  const fill = (into, text) => {
    let at = 0;
    for (const m of text.matchAll(LINK)) {
      const url = m[0].replace(/[.,;:!?)\]]+$/, ""), a = el("a", "", url);
      a.href = url; a.target = "_blank"; a.rel = "noopener noreferrer";
      into.append(text.slice(at, m.index), a);
      at = m.index + url.length;
    }
    into.append(text.slice(at));
  };
  let low = true, at = 0;   // the newest message stays in view, unless the human scrolled up
  const toEnd = () => { if (low) log.scrollTop = log.scrollHeight; };
  log.addEventListener("scroll", () => {   // the list may have got smaller since: only a move up is the human's
    if (log.scrollHeight - log.scrollTop - log.clientHeight < 40) low = true; else if (log.scrollTop < at) low = false;
    at = log.scrollTop;
  });
  new ResizeObserver(toEnd).observe(log);   // chips or the phone's keyboard take room
  const draw = (items) => {
    swap(log, ...items.map((it) => {
      const m = el("div"), when = new Date(it.ts);
      m.className = it.me ? "m me" : "m";
      fill(m, it.text);
      m.append(...it.pictures.map(picture));
      if (it.ts && !Number.isNaN(+when)) m.append(el("small", "", when.toLocaleString([], { dateStyle: "short", timeStyle: "short" })));
      return m;
    }));
    if (!items.length) log.append(el("div", "none", "No messages to show yet."));
    toEnd();
  };
  let since = "";
  const poll = async () => {
    if (dead) return;
    let next = POLL_MS;
    if (!document.hidden && document.documentElement.clientHeight) {
      try {
        const j = await call("chat?state=" + doing + "&since=" + encodeURIComponent(since));
        sessionStorage.removeItem(KEY);
        show(j.state);
        if (j.ids.some((id, i) => id && boot.ids[i] && id !== boot.ids[i])) { other = true; if (!warn.textContent.includes("Another agent is called")) warn.prepend("Another agent is called " + boot.agent + " now. Close this chat and reload the page."); }
        if (!j.unchanged) { since = j.token; draw(j.items); }
        if (since && (j.held || !j.unchanged)) next = 200;   // the server waits for the next change, not this page
      } catch (e) {
        doing = ""; state.textContent = "no connection";
        if (e.status === 404 && e.code) { dead = true; paint(); quiet(); swap(log); note.textContent = e.message; return; }
      }
    }
    setTimeout(poll, next);
  };
  const SAY = { accepted: "Sending.", delivered: "Delivered.", unconfirmed: "Sent, but not confirmed. Look at the chat; do not send it again.", parked: "Kept: it is delivered when the agent wakes.", queued_host: "Waiting for the agent's machine." };
  const back = (text, why, along) => {   // nothing arrived: the words and what went along come back, unless new words are there
    note.textContent = why;
    if (box.value) return;
    box.value = typed = text; keep(); paint();
    for (const kind of ["page", "selection"]) added[kind] = added[kind] || along[kind];
    pictures = [...along.pictures, ...pictures].slice(0, boot.pictures); chips();
  };
  const follow = async (id, text, along) => {
    for (let unknown = 0; ;) {
      await new Promise((r) => setTimeout(r, STATUS_MS));
      let st;
      try { st = await call("send-status?id=" + id); } catch (e) {
        if (dead) return;
        unknown = e.status === 404 && e.code ? unknown + 1 : 0;   // a proxy's own 404 says nothing about the send
        if (unknown >= UNKNOWN_MAX) return back(text, "It did not arrive. Nothing was sent.", along);
        continue;
      }
      unknown = 0;
      if (st.status === "accepted") { note.textContent = st.label || SAY.accepted; continue; }
      if (!SAY[st.status]) return back(text, "Not sent: " + (st.label || st.status), along);
      note.textContent = SAY[st.status];
      return;
    }
  };
  const go = async (e) => {
    if (!e.isTrusted || !ready()) return;
    const text = box.value, id = Array.from(crypto.getRandomValues(new Uint8Array(12)), (b) => b.toString(16).padStart(2, "0")).join(""), along = { ...added, pictures };
    busy = true; sends++; going = text; keep(); paint(); note.textContent = SAY.accepted;
    let sent = false;
    try {
      await call("send", { client_id: id, text, ids: boot.ids, park: doing === "stopped", context: context(), media: pictures.map((p) => p.id) });
      sent = true;
    } catch (x) {
      if (x.code) note.textContent = "Not sent: " + x.message;
      else sent = true;   // no answer, or one that is not the dashboard's own (a proxy's error): it may have arrived, so its status is asked for and it is never sent again
    }
    if (sent) {
      for (const kind of ["page", "selection"]) if (added[kind] === along[kind]) added[kind] = null;
      pictures = pictures.filter((p) => !along.pictures.includes(p)); chips();   // one added meanwhile stays for the next message
      if (box.value === text) box.value = typed = ""; follow(id, text, along);
    }
    busy = false; keep(); paint();
  };
  send.addEventListener("click", go);
  box.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); go(e); } });
  const shut = () => { quiet(); parent.postMessage("cct-widget:close", boot.app); };
  close.addEventListener("click", shut);
  if (boot.app) addEventListener("keydown", (e) => { if (e.isTrusted && e.key === "Escape" && !e.repeat && !e.isComposing && !e.defaultPrevented) shut(); });
  if (boot.app) parent.postMessage("cct-widget:ready", boot.app);
  poll();
})();
