"use strict";
// Demo-only page: it shows the invented numbers in demo.json and nothing else.
function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
}

function bar(share, side) {
  const node = el("i");
  node.style[side] = Math.round(share * 100) + "%";
  return node;
}

function show(data) {
  document.getElementById("day").textContent = data.day;
  for (const t of data.tiles) {
    const box = el("section");
    box.append(el("h2", "", t.label), el("div", "value", t.value), el("small", "", t.note));
    document.getElementById("tiles").append(box);
  }
  const top = Math.max(...data.hours.map((h) => h.done));
  for (const h of data.hours) {
    const col = el("div", "col");
    col.append(el("b", "", h.done), bar(h.done / top, "height"), el("small", "", h.hour));
    document.getElementById("hours").append(col);
  }
  const most = Math.max(...data.agents.map((a) => a.done));
  for (const a of data.agents) {
    const row = el("div", "row");
    const track = el("div");
    track.append(bar(a.done / most, "width"));
    row.append(el("span", "", a.name), track, el("b", "", a.done));
    document.getElementById("agents").append(row);
  }
}

fetch("demo.json")
  .then((reply) => reply.json())
  .then(show)
  .catch(() => { document.getElementById("day").textContent = "demo.json could not be read"; });
