"use strict";
// Where the real list comes from: a relative address of the local cct API. Empty = demo mode.
const SRC = "";

function add(parent, tag, text) {
  const el = parent.appendChild(document.createElement(tag));
  el.textContent = text;
  return el;
}

async function load() {
  const note = document.getElementById("note");
  if (!SRC) note.textContent = "demo data";
  try {
    const res = await fetch(SRC || "demo.json");
    if (!res.ok) throw new Error("status " + res.status);
    const data = await res.json();
    document.getElementById("group").textContent = data.group;
    document.getElementById("count").textContent = data.skills.length;
    const grid = document.getElementById("grid");
    for (const skill of data.skills) {
      const card = add(grid, "article", "");
      add(card, "h2", skill.name);
      add(card, "p", skill.about);
    }
  } catch (err) {
    note.textContent = "could not load the skill list";
  }
}

load();
