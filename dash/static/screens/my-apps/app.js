"use strict";
// Demo-only page: the one thing it reads is the synthetic demo.json beside it.
const STATES = ["ok", "warn", "down"];

function el(tag, cls, text) {
  const node = document.createElement(tag);
  node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
}

function card(item) {
  const box = el("article", "card");
  const head = el("div", "head");
  const state = STATES.includes(item.state) ? item.state : "warn";
  head.append(el("span", "name", item.name), el("span", "state " + state, item.status));
  const meta = el("div", "meta");
  meta.append(el("span", "", item.stack), el("span", "", item.updated));
  box.append(head, el("div", "desc", item.desc), meta);
  return box;
}

fetch("demo.json")
  .then((response) => response.json())
  .then((data) => {
    document.getElementById("hint").textContent = data.hint;
    document.getElementById("grid").append(...data.items.map(card));
  })
  .catch(() => {
    document.getElementById("hint").textContent = "demo data could not be loaded";
  });
