"use strict";
// Demo-only page: it shows the invented posts in demo.json and nothing else.
let items = [];
let at = 0;

function text(id, value) {
  document.getElementById(id).textContent = value;
}

function mark(tag, on, value) {
  const node = document.createElement(tag);
  if (on) node.className = "on";
  if (value) node.textContent = value;
  return node;
}

function show(step) {
  if (!items.length) return;
  at = (at + step + items.length) % items.length;
  const item = items[at];
  text("pos", (at + 1) + " / " + items.length);
  text("kind", item.kind);
  text("source", item.source);
  text("who", item.who + " " + item.handle);
  text("title", item.title);
  text("excerpt", item.excerpt);
  document.getElementById("dots").replaceChildren(...items.map((_, i) => mark("i", i === at)));
  document.getElementById("next").replaceChildren(
    ...items.map((other, i) => mark("li", i === at, other.who + ": " + other.title)));
}

document.addEventListener("keydown", (event) => {
  if (event.key === "ArrowRight") show(1);
  if (event.key === "ArrowLeft") show(-1);
});
setInterval(() => show(1), 20000);

fetch("demo.json")
  .then((reply) => reply.json())
  .then((data) => { items = data.items; show(0); })
  .catch(() => text("title", "demo.json could not be read"));
