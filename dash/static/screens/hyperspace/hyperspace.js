"use strict";
// Workspace grid: rows are workspaces, columns are slides. Demo mode reads workspaces.demo.json and
// frames the sibling screen folders listed here. Your own mode shows placeholders and reads no data.
const SCREENS = ["agent-heartbeat", "bundled-skills", "home-services", "human-digest", "mission-progress",
  "mission-stats", "my-apps", "pr-review", "swarm-report", "thought-streams", "token-flow"];
const W = 1920;
const H = 1080;
const MOVES = { ArrowUp: "up", ArrowDown: "down", ArrowLeft: "left", ArrowRight: "right" };
// Standard gamepad layout: button number to the key it stands for (A, B, X, Menu, D-pad).
const BUTTONS = { 0: "Enter", 1: "Backspace", 2: "t", 9: "Menu", 12: "ArrowUp", 13: "ArrowDown", 14: "ArrowLeft", 15: "ArrowRight" };
const STORE = "cct.hyperspace.demo";
// Your own grid before anything is wired up: the attention stack first, the rest empty.
const OWN = [
  { name: "Your workspace", slides: ["attention", "empty", "empty"] },
  { name: "Workspace 2", slides: ["empty", "empty", "empty"] },
  { name: "Workspace 3", slides: ["empty", "empty", "empty"] },
];
const TODO = ["Start one agent and give it a name.", "Give it one small task.", "Come back here when it asks you something."];
const NAMES = { attention: "attention stack", empty: "empty card" };

let spaces = [];
let row = 0;
let full = false;
let demoData = null;
let demo = remembered();
let toastTimer = 0;
// What you typed in your own grid, kept in memory only until a real send exists.
let draft = "";

// Storage can be blocked; the page then just starts in demo mode.
function remembered() {
  try {
    return window.localStorage.getItem(STORE) !== "off";
  } catch (err) {
    return true;
  }
}
function remember() {
  try {
    window.localStorage.setItem(STORE, demo ? "on" : "off");
  } catch (err) {
    return;
  }
}

// Every value goes in as text, never as markup.
function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
}
const $ = (id) => document.getElementById(id);
const title = (screen) => NAMES[screen] || screen.replace(/-/g, " ");
const current = () => spaces[row].cards[spaces[row].col];

function build(list) {
  const known = (s) => (demo ? SCREENS.includes(s) : s in NAMES);
  spaces = list.map((space) => ({
    name: String(space.name),
    col: 0,
    cards: space.slides.filter(known).map((screen) => ({ screen: screen, frame: null })),
  })).filter((space) => space.cards.length);
  spaces.forEach((space, r) => space.cards.forEach((card, c) => {
    card.box = el("div", "card");
    card.box.dataset.at = (r + 1) + "." + (c + 1);
    card.box.addEventListener("click", () => {
      if (row === r && space.col === c) return open();
      row = r;
      space.col = c;
      draw();
    });
    $("stage").append(card.box);
  }));
  draw();
}

// A placeholder card of your own grid: static text, no data behind it.
function own(screen) {
  const node = el("div", "own " + screen);
  if (screen === "empty") {
    node.textContent = "Empty card";
    return node;
  }
  const list = el("ol");
  for (const step of TODO) list.append(el("li", "", step));
  node.append(el("h2", "", "Human attention stack"), el("p", "", "Nothing needs you right now."), el("p", "", "Install to-do"), list);
  return node;
}

// A frame exists only near the selection, so far away screens run no timers.
function load(card, near) {
  if (near && !card.frame && !(card.screen in NAMES)) {
    card.frame = document.createElement("iframe");
    card.frame.title = title(card.screen);
    card.frame.tabIndex = -1;
    card.frame.setAttribute("sandbox", "allow-scripts allow-same-origin");
    card.frame.addEventListener("load", () => {
      // After a click inside an open screen the keys land there: back must still work.
      card.frame.contentDocument.addEventListener("keydown", (ev) => {
        if (ev.isTrusted && ["Escape", "Backspace", "t", "T"].includes(ev.key) && !ev.repeat) {
          ev.preventDefault();
          press(ev.altKey && ev.key === "Escape" ? "Menu" : ev.key);
        }
      });
    });
    card.frame.src = "../" + card.screen + "/index.html";
    card.box.prepend(card.frame);
  } else if (near && !card.frame) {
    card.frame = own(card.screen);
    card.box.prepend(card.frame);
  } else if (!near && card.frame) {
    card.frame.remove();
    card.frame = null;
  }
}

function place(card, left, top, width, height) {
  Object.assign(card.box.style, { left: left + "px", top: top + "px", width: width + "px", height: height + "px" });
  if (!card.frame) return;
  const inner = card.box.clientWidth;
  const tall = card.box.clientHeight;
  const scale = Math.min(inner / W, tall / H);
  card.frame.style.left = (inner - W * scale) / 2 + "px";
  card.frame.style.top = (tall - H * scale) / 2 + "px";
  card.frame.style.transform = "scale(" + scale + ")";
}

function draw() {
  if (!spaces.length) return;
  const vw = window.innerWidth;
  const vh = window.innerHeight;
  const width = vh > vw ? vw * 0.86 : Math.min(vw * 0.6, vh * 0.62 * W / H);
  const height = width * H / W;
  const gap = Math.min(vw, vh) * 0.04;
  document.body.classList.toggle("full", full);
  document.body.classList.toggle("own", !demo);
  $("mode").textContent = demo ? "Leave demo" : "Back to demo";
  spaces.forEach((space, r) => space.cards.forEach((card, c) => {
    const on = r === row && c === space.col;
    card.box.classList.toggle("on", on);
    load(card, Math.abs(r - row) <= 1 && Math.abs(c - space.col) <= 1);
    if (on && full) return place(card, 0, 0, vw, vh);
    place(card, (vw - width) / 2 + (c - space.col) * (width + gap), (vh - height) / 2 + (r - row) * (height + gap), width, height);
  }));
  const space = spaces[row];
  $("where").textContent = current().box.dataset.at;
  $("workspace").textContent = space.name;
  $("slide").textContent = title(current().screen) + "  (" + (space.col + 1) + " of " + space.cards.length + ")";
}

function move(way) {
  if (way === "up" || way === "down") {
    row = Math.max(0, Math.min(spaces.length - 1, row + (way === "up" ? -1 : 1)));
  } else {
    const space = spaces[row];
    space.col = Math.max(0, Math.min(space.cards.length - 1, space.col + (way === "left" ? -1 : 1)));
  }
  draw();
}

function open() {
  full = true;
  draw();
}

function close() {
  full = false;
  if (document.activeElement) document.activeElement.blur();
  window.focus();
  draw();
}

// Swap the whole grid between the demo and your own, and remember the choice.
function show() {
  $("stage").textContent = "";
  spaces = [];
  row = 0;
  full = false;
  if (!demo) build(OWN);
  else if (demoData) build(demoData.workspaces);
}
function toggle() {
  demo = !demo;
  remember();
  close();
  show();
}

const typing = () => !$("modal").hidden;
function ask() {
  $("answer").value = demo ? "" : draft;
  $("modal").hidden = false;
  $("answer").focus();
}
// Send goes nowhere yet: it closes the box and says that nothing was sent.
function done(sent) {
  $("modal").hidden = true;
  if (!demo) draft = $("answer").value;
  document.activeElement.blur();
  window.focus();
  if (!sent) return;
  $("toast").textContent = "Not sent: this box is not connected yet";
  window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => { $("toast").textContent = ""; }, 4000);
}

// One entry for keyboard and gamepad. An open screen gets every key that is not ours.
function press(key) {
  if (typing()) {
    // A sends and B cancels; the rest belongs to the text box.
    if (key === "Enter") done(true);
    else if (key === "Escape" || key === "Backspace") done(false);
    return true;
  }
  if (key === "Menu") toggle();
  else if (key === "t" || key === "T") ask();
  else if (!spaces.length) return false;
  else if (full) {
    if (key === "Escape" || key === "Backspace") close();
    else if (!(current().screen in NAMES)) {
      const inner = current().frame.contentWindow;
      inner.document.dispatchEvent(new inner.KeyboardEvent("keydown", { key: key, bubbles: true, cancelable: true }));
    }
  } else if (MOVES[key]) move(MOVES[key]);
  else if (key === "Enter") open();
  else if (key === "Escape" && demo) toggle();
  else return false;
  return true;
}

// Held directions repeat after a pause; A and B fire once per press.
const held = {};
function poll(now) {
  const down = {};
  const pads = navigator.getGamepads ? navigator.getGamepads() : [];
  for (const pad of Array.from(pads)) {
    if (!pad) continue;
    for (const n of Object.keys(BUTTONS)) {
      if (pad.buttons[n] && pad.buttons[n].pressed) down[BUTTONS[n]] = true;
    }
    const x = pad.axes[0] || 0;
    const y = pad.axes[1] || 0;
    if (Math.max(Math.abs(x), Math.abs(y)) > 0.6) {
      if (Math.abs(x) > Math.abs(y)) down[x < 0 ? "ArrowLeft" : "ArrowRight"] = true;
      else down[y < 0 ? "ArrowUp" : "ArrowDown"] = true;
    }
  }
  for (const key of Object.values(BUTTONS)) {
    if (!down[key]) delete held[key];
    else if (!(key in held)) {
      held[key] = now + 450;
      press(key);
    } else if (MOVES[key] && now >= held[key]) {
      held[key] = now + 180;
      press(key);
    }
  }
  window.requestAnimationFrame(poll);
}

document.addEventListener("keydown", (ev) => {
  if (ev.ctrlKey || ev.metaKey || (ev.altKey && ev.key !== "Escape")) return;
  // A held Escape must not go back and then leave the demo.
  if (ev.repeat && !MOVES[ev.key]) return;
  // While typing only Escape is ours; a focused button keeps its own Enter and space.
  if (typing() ? ev.key !== "Escape" : ev.key === "Enter" && ev.target.tagName === "BUTTON") return;
  if (press(ev.altKey ? "Menu" : ev.key)) ev.preventDefault();
});
$("mode").addEventListener("click", toggle);
$("type").addEventListener("click", ask);
$("send").addEventListener("click", () => done(true));
$("cancel").addEventListener("click", () => done(false));
window.addEventListener("resize", draw);
window.requestAnimationFrame(poll);

show();
fetch("workspaces.demo.json")
  .then((reply) => reply.json())
  .then((data) => {
    demoData = data;
    if (demo) show();
  })
  .catch(() => { $("workspace").textContent = "workspaces.demo.json could not be read"; });
