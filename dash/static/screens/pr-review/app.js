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

let files = [];
let sel = 0;

function counts(parent, f) {
  parent.append(el("span", "plus", "+" + f.added), el("span", "minus", "-" + f.removed));
}

function pick(i) {
  if (!files.length) return;
  sel = (i + files.length) % files.length;
  const f = files[sel];
  [...$("files").children].forEach((row, n) => row.classList.toggle("on", n === sel));
  $("files").children[sel].scrollIntoView({ block: "nearest" });
  $("path").textContent = f.path + "  (" + (sel + 1) + " of " + files.length + ")";
  $("note").textContent = f.note || "";
  const code = $("code");
  code.replaceChildren();
  for (const h of f.hunks || []) {
    code.append(el("div", "hunk", h.header));
    let before = h.old, after = h.new;
    for (const text of h.lines) {
      const sign = text.charAt(0);
      const row = el("div", "line" + (sign === "+" ? " add" : sign === "-" ? " del" : ""));
      row.append(el("span", "no", sign === "+" ? "" : String(before++)),
        el("span", "no", sign === "-" ? "" : String(after++)), el("code", "", text));
      code.append(row);
    }
  }
  code.scrollTop = 0;
}

function show(pr) {
  $("where").textContent = pr.repo + "#" + pr.number + "  " + pr.head + " into " + pr.base;
  $("title").textContent = pr.title;
  $("summary").textContent = pr.summary;
  const meta = $("meta");
  meta.append(el("span", "chip", pr.author), el("span", "chip", pr.state));
  for (const c of pr.checks) meta.append(el("span", "chip " + (c.ok ? "ok" : "bad"), c.name + (c.ok ? " passed" : " failed")));
  files = pr.files;
  files.forEach((f, i) => {
    const row = el("button", "row");
    row.type = "button";
    row.append(el("span", "num", String(i + 1)), el("span", "name", f.path));
    counts(row, f);
    row.addEventListener("click", () => pick(i));
    $("files").append(row);
  });
  pick(0);
}

document.addEventListener("keydown", (ev) => {
  const step = ev.key === "ArrowDown" ? 1 : ev.key === "ArrowUp" ? -1 : 0;
  if (step) { ev.preventDefault(); pick(sel + step); }
});

fetch(src, { credentials: "same-origin" })
  .then((r) => { if (!r.ok) throw new Error(String(r.status)); return r.json(); })
  .then(show)
  .catch(() => { $("note").textContent = "No data to show."; });
