"use strict";
// Data source: a path on this dash, for example a local cct API route. Empty = demo mode.
const SRC = "";
const src = SRC.startsWith("/") && !SRC.startsWith("//") ? SRC : "demo.json";

// Every value goes in as text, never as markup.
function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}
const $ = (id) => document.getElementById(id);

let sel = 0;

function move(step) {
  const cards = $("grid").children;
  if (!cards.length) return;
  cards[sel].classList.remove("on");
  sel = (sel + step + cards.length) % cards.length;
  cards[sel].classList.add("on");
  cards[sel].scrollIntoView({ block: "nearest" });
}

function show(data) {
  let n = 0;
  for (const fleet of data.fleets) {
    const card = el("section", "card");
    const list = el("ul");
    for (const item of fleet.items) {
      const li = el("li", ["done", "you", "busy"].includes(item.state) ? item.state : "");
      li.append(el("span", "num", String(++n)), item.text);
      list.append(li);
    }
    card.append(el("h2", "", fleet.name), list);
    $("grid").append(card);
  }
  $("note").textContent = data.fleets.length + " FLEETS, " + n + " ITEMS";
  move(0);
}

document.addEventListener("keydown", (ev) => {
  const step = ["ArrowRight", "ArrowDown"].includes(ev.key) ? 1 : ["ArrowLeft", "ArrowUp"].includes(ev.key) ? -1 : 0;
  if (step) { ev.preventDefault(); move(step); }
});

fetch(src, { credentials: "same-origin" })
  .then((r) => { if (!r.ok) throw new Error(String(r.status)); return r.json(); })
  .then(show)
  .catch(() => { $("note").textContent = "No data to show."; });
