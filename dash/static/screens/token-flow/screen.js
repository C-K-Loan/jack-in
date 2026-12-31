/* Token flow: weekly limit -> orgs -> fleets -> agents. Ribbon width = share of the week used in 30 minutes.
   Data: ?src=<relative path on this server> returns the shape of demo.json; without it the page shows demo data. */
(function () {
  'use strict';
  var SRC = new URLSearchParams(location.search).get('src') || '';
  if (!/^\/?[A-Za-z0-9_-]+([\/.][A-Za-z0-9_-]+)*$/.test(SRC)) SRC = ''; // same server only
  var cv = document.getElementById('screen'), ctx = cv.getContext('2d'), note = document.getElementById('note');
  var COLORS = ['#19f0ff', '#ff2bd6', '#ffb224', '#7dff8a', '#a78bfa'];
  var root = null, edges = [], parts = [], last = 0;

  function sum(list) { return list.reduce(function (t, n) { return t + n.pts; }, 0); }

  function layout(data) {
    var orgs = data.orgs.map(function (o, i) {
      var color = COLORS[i % COLORS.length];
      var fleets = o.fleets.map(function (f) {
        var agents = f.agents.map(function (a) { return { name: a[0], pts: a[1], color: color, kids: [] }; });
        return { name: f.name, pts: sum(agents), color: color, kids: agents };
      });
      return { name: o.name, pts: sum(fleets), color: color, kids: fleets };
    });
    root = { name: Math.round(data.week_left) + '% of the week left', pts: sum(orgs), color: COLORS[0], kids: orgs };
    var count = 0;
    orgs.forEach(function (o) { o.kids.forEach(function (f) { count += f.kids.length; }); });
    var row = 900 / Math.max(1, count), scale = 450 / Math.max(1e-9, root.pts), y = 70;
    function place(node, depth) {
      node.x = [40, 420, 920, 1420][depth];
      node.h = Math.max(3, node.pts * scale);
      if (!node.kids.length) { node.y = y + row / 2; node.h = Math.min(node.h, row - 4); y += row; return; }
      var from = y;
      node.kids.forEach(function (k) { place(k, depth + 1); });
      node.y = (from + y) / 2;
    }
    place(root, 0);
    edges = [];
    (function link(node) {
      var total = node.kids.reduce(function (t, k) { return t + k.h; }, 0), at = node.y - node.h / 2;
      node.kids.forEach(function (k) {
        var h = k.h / total * node.h;
        edges.push({ from: node, to: k, y0: at, h0: h });
        at += h;
        link(k);
      });
    })(root);
    parts = edges.map(function (e, i) { return { e: e, s: (i * 0.37) % 1 }; });
  }

  function point(e, s, across) {
    var x0 = e.from.x + 12, y0 = e.y0 + e.h0 * across, y1 = e.to.y - e.to.h / 2 + e.to.h * across;
    var ease = s * s * (3 - 2 * s);
    return [x0 + (e.to.x - x0) * s, y0 + (y1 - y0) * ease];
  }

  function draw(ms) {
    var dt = Math.min(0.1, (ms - last) / 1000);
    last = ms;
    ctx.clearRect(0, 0, cv.width, cv.height);
    if (root) {
      ctx.font = '18px monospace';
      ctx.fillStyle = '#6c84a8';
      ['weekly limit', 'org', 'fleet', 'agent'].forEach(function (c, i) { ctx.fillText(c, [40, 420, 920, 1420][i], 34); });
      edges.forEach(function (e) {
        ctx.beginPath();
        var i, p;
        for (i = 0; i <= 20; i++) { p = point(e, i / 20, 0); ctx.lineTo(p[0], p[1]); }
        for (i = 20; i >= 0; i--) { p = point(e, i / 20, 1); ctx.lineTo(p[0], p[1]); }
        ctx.globalAlpha = 0.2;
        ctx.fillStyle = e.to.color;
        ctx.fill();
        ctx.globalAlpha = 1;
      });
      parts.forEach(function (q) {
        q.s = (q.s + dt * 0.45) % 1;
        var p = point(q.e, q.s, 0.5);
        ctx.fillStyle = '#ffffff';
        ctx.fillRect(p[0] - 3, p[1] - 2, 6, 4);
      });
      [root].concat(edges.map(function (e) { return e.to; })).forEach(function (n) {
        ctx.fillStyle = n.color;
        ctx.fillRect(n.x, n.y - n.h / 2, 12, n.h);
        ctx.font = '20px sans-serif';
        ctx.fillStyle = '#d6f3ff';
        ctx.fillText(n.name + '  ' + n.pts.toFixed(2) + '%', n.x + 24, n === root ? n.y - n.h / 2 - 16 : n.y + 7);
      });
    }
    requestAnimationFrame(draw);
  }

  function load() {
    fetch(SRC || 'demo.json', { cache: 'no-store' })
      .then(function (r) { if (!r.ok) throw new Error('status ' + r.status); return r.json(); })
      .then(function (data) { layout(data); note.textContent = SRC ? 'live' : 'demo data'; })
      .catch(function () { note.textContent = 'no data'; });
    if (SRC) setTimeout(load, 10000);
  }
  load();
  requestAnimationFrame(draw);
})();
