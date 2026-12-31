/* Thought streams: one day, one vertical line per stream, a mark per moment (diamond = key moment).
   Data: {schema:1, taxonomy:[{id,name}], days:[{date, entries:[{t, streams:[id], kind, key, title}]}]}
   SRC (or ?src=) names a same-origin address that serves it; empty = the invented demo.json.
   Keys: Left/Right stream, Up/Down moment, P/N day, Enter autoplay. Every string is drawn as text. */
(function () {
  'use strict';
  var SRC = '';
  var COLORS = ['#19f0ff', '#ff2bd6', '#ffe600', '#3d9bff', '#8f7bff', '#5cf2a5'];
  var S = { days: [], names: {}, day: 0, stream: 0, moment: 0, timer: null };
  function $(id) { return document.getElementById(id); }
  function el(tag, text) { var e = document.createElement(tag); e.textContent = String(text); return e; }
  function hm(t) { return new Date(t * 1000).toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' }); }
  function wrap(n, size) { return size ? ((n % size) + size) % size : 0; }

  // only an address on this page's own origin is ever read
  function source() {
    var want = new URLSearchParams(location.search).get('src') || SRC;
    if (!want) return 'demo.json';
    var url = new URL(want, location.href);
    return url.origin === location.origin ? url.href : 'demo.json';
  }

  function draw() {
    var day = S.days[S.day] || { date: '', entries: [] };
    var en = day.entries.slice().sort(function (a, b) { return a.t - b.t; });
    var ids = [];
    en.forEach(function (e) { e.streams.forEach(function (id) { if (ids.indexOf(id) < 0) ids.push(id); }); });
    S.stream = wrap(S.stream, ids.length);
    var fid = ids[S.stream];
    var list = en.filter(function (e) { return e.streams.indexOf(fid) >= 0; });
    S.moment = wrap(S.moment, list.length);
    var cur = list[S.moment];
    var cv = $('lines'), ctx = cv.getContext('2d'), W = cv.width, H = cv.height;
    var top = 150, left = 80, cw = (W - left - 120) / Math.max(1, ids.length);
    var t0 = en.length ? en[0].t : 0, span = en.length ? Math.max(1, en[en.length - 1].t - t0) : 1;
    function X(c) { return left + c * cw + cw / 2; }
    function Y(t) { return top + 10 + (t - t0) / span * (H - top - 30); }
    ctx.clearRect(0, 0, W, H);
    ctx.textBaseline = 'middle';
    ctx.font = '16px monospace';
    for (var h = Math.ceil(t0 / 3600) * 3600; h <= t0 + span; h += 3600) {
      ctx.fillStyle = '#6c84a833';
      ctx.fillRect(left, Y(h), W - left, 1);
      ctx.fillStyle = '#6c84a8';
      ctx.fillText(hm(h), 8, Y(h));
    }
    ids.forEach(function (id, c) {
      var on = c === S.stream, color = COLORS[c % COLORS.length];
      ctx.fillStyle = color;
      ctx.globalAlpha = on ? 0.9 : 0.3;
      ctx.fillRect(X(c) - 1, top, 2, H - top);
      ctx.globalAlpha = 1;
      ctx.save();
      ctx.translate(X(c), top - 14);
      ctx.rotate(-0.72);
      ctx.fillStyle = on ? '#fff' : color;
      ctx.fillText(S.names[id] || id, 0, 0);
      ctx.restore();
    });
    en.forEach(function (e) {
      e.streams.forEach(function (id) {
        var c = ids.indexOf(id), r = e.key ? 7 : 3;
        ctx.fillStyle = e.key ? '#ffe600' : COLORS[c % COLORS.length];
        ctx.beginPath();
        if (e.key) {
          ctx.moveTo(X(c), Y(e.t) - r);
          ctx.lineTo(X(c) + r, Y(e.t));
          ctx.lineTo(X(c), Y(e.t) + r);
          ctx.lineTo(X(c) - r, Y(e.t));
        } else {
          ctx.arc(X(c), Y(e.t), r, 0, 6.2832);
        }
        ctx.fill();
      });
    });
    if (cur) {
      ctx.strokeStyle = '#fff';
      ctx.beginPath();
      ctx.arc(X(S.stream), Y(cur.t), 12, 0, 6.2832);
      ctx.stroke();
    }
    $('day').textContent = day.date;
    $('name').textContent = S.names[fid] || fid || 'No day to show yet.';
    $('count').textContent = ids.length ? 'stream ' + (S.stream + 1) + ' of ' + ids.length + ', ' + list.length + ' moments' : '';
    var ol = $('moments');
    ol.textContent = '';
    list.forEach(function (e, i) {
      var li = el('li', ''), head = hm(e.t) + '  ' + e.kind + (e.key ? '  // key moment' : '');
      li.append(el('b', head), e.title || '');
      if (i === S.moment) li.className = 'lit';
      ol.append(li);
    });
    if (ol.children[S.moment]) ol.children[S.moment].scrollIntoView({ block: 'nearest' });
  }

  function advance() {
    var before = S.moment;
    S.moment += 1;
    draw();
    if (S.moment <= before) { S.stream += 1; S.moment = 0; draw(); }
  }
  document.addEventListener('keydown', function (ev) {
    var k = ev.key;
    if (k === 'ArrowLeft') { S.stream -= 1; S.moment = 0; }
    else if (k === 'ArrowRight') { S.stream += 1; S.moment = 0; }
    else if (k === 'ArrowUp') { S.moment -= 1; }
    else if (k === 'ArrowDown') { S.moment += 1; }
    else if (k === 'p') { S.day = wrap(S.day - 1, S.days.length); S.moment = 0; }
    else if (k === 'n') { S.day = wrap(S.day + 1, S.days.length); S.moment = 0; }
    else if (k === 'Enter') {
      if (S.timer) { clearInterval(S.timer); S.timer = null; } else { S.timer = setInterval(advance, 5000); }
    } else return;
    ev.preventDefault();
    draw();
  });

  fetch(source(), { redirect: 'error' }).then(function (r) {
    if (!r.ok) throw new Error('status ' + r.status);
    return r.json();
  }).then(function (d) {
    (d.taxonomy || []).forEach(function (s) { S.names[s.id] = s.name; });
    S.days = d.days || [];
    S.day = Math.max(0, S.days.length - 1);
    $('note').textContent = (d.demo ? 'DEMO: everything here is invented.  ' : '') + 'Left/Right: stream.  Up/Down: moment.  P/N: day.  Enter: autoplay.';
    draw();
  }).catch(function () { $('note').textContent = 'The data could not be read.'; });
})();
