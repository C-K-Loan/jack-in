/* Agent heartbeat: one trace per fleet, grouped by org, last 30 minutes, one spike per token burst.
   Data: ?src=<relative path on this server> returns the shape of demo.json; without it the page shows demo data.
   Each burst is [seconds ago, size from 0 to 1]. */
(function () {
  'use strict';
  var SRC = new URLSearchParams(location.search).get('src') || '';
  if (!/^\/?[A-Za-z0-9_-]+([\/.][A-Za-z0-9_-]+)*$/.test(SRC)) SRC = ''; // same server only
  var cv = document.getElementById('screen'), ctx = cv.getContext('2d'), note = document.getElementById('note');
  var COLORS = ['#19f0ff', '#ff2bd6', '#ffb224', '#7dff8a', '#a78bfa'];
  var SPAN = 1800, X0 = 470, X1 = 1500, data = null, loaded = 0;

  function ages(fleet, elapsed) {
    return fleet.ev.map(function (e) {
      return [SRC ? e[0] + elapsed : ((e[0] + elapsed) % SPAN), e[1]]; // demo data loops for ever
    }).filter(function (e) { return e[0] <= SPAN; }).sort(function (a, b) { return b[0] - a[0]; });
  }

  function trace(ev, base, amp, color) {
    ctx.beginPath();
    ctx.moveTo(X0, base);
    ev.forEach(function (e) {
      var x = X1 - (X1 - X0) * e[0] / SPAN, a = amp * Math.min(1, e[1]);
      ctx.lineTo(x - 5, base);
      ctx.lineTo(x - 2, base + a * 0.16);
      ctx.lineTo(x, base - a);
      ctx.lineTo(x + 3, base + a * 0.3);
      ctx.lineTo(x + 5, base);
    });
    ctx.lineTo(X1, base);
    ctx.strokeStyle = color;
    ctx.lineWidth = 2;
    ctx.stroke();
  }

  function draw() {
    ctx.clearRect(0, 0, cv.width, cv.height);
    if (data) {
      var elapsed = (Date.now() - loaded) / 1000, count = 0, row = 0, i;
      data.orgs.forEach(function (o) { count += o.fleets.length; });
      var h = Math.min(120, 920 / Math.max(1, count));
      ctx.font = '16px monospace';
      for (i = 0; i <= 6; i++) {
        var x = X0 + (X1 - X0) * i / 6;
        ctx.fillStyle = '#17203a';
        ctx.fillRect(x, 10, 1, h * count + 6);
        ctx.fillStyle = '#6c84a8';
        ctx.fillText(i === 6 ? 'now' : (30 - i * 5) + ' min ago', x - 40, h * count + 40);
      }
      data.orgs.forEach(function (o, n) {
        var color = COLORS[n % COLORS.length];
        ctx.fillStyle = color;
        ctx.fillRect(28, 14 + row * h, 3, o.fleets.length * h - 8);
        ctx.font = 'bold 22px sans-serif';
        ctx.fillText(o.name, 42, 18 + (row + o.fleets.length / 2) * h);
        o.fleets.forEach(function (f) {
          var ev = ages(f, elapsed), y = 10 + row * h, quiet = ev.length ? ev[ev.length - 1][0] : SPAN;
          var alive = quiet < 300;
          ctx.fillStyle = alive ? '#ffffff' : '#6c84a8';
          ctx.font = 'bold 22px sans-serif';
          ctx.fillText(f.name, 190, y + h * 0.45);
          ctx.font = '15px monospace';
          ctx.fillText(f.lead, 190, y + h * 0.78);
          ctx.fillText(f.pct.toFixed(2) + '% of the week', 1525, y + h * 0.6);
          ctx.fillText(alive ? f.agents + ' agents' : 'quiet ' + Math.floor(quiet / 60) + ' min', 1760, y + h * 0.6);
          ctx.globalAlpha = alive ? 1 : 0.42;
          trace(ev, y + h * 0.62, h * 0.54, color);
          if (alive) {
            ctx.fillStyle = quiet < 6 ? '#ffffff' : color;
            ctx.beginPath();
            ctx.arc(X1, y + h * 0.62, quiet < 6 ? 8 : 4, 0, 2 * Math.PI);
            ctx.fill();
          }
          ctx.globalAlpha = 1;
          row++;
        });
      });
    }
    setTimeout(draw, 200);
  }

  function load() {
    fetch(SRC || 'demo.json', { cache: 'no-store' })
      .then(function (r) { if (!r.ok) throw new Error('status ' + r.status); return r.json(); })
      .then(function (d) { data = d; loaded = Date.now(); note.textContent = SRC ? 'live' : 'demo data'; })
      .catch(function () { note.textContent = 'no data'; });
    if (SRC) setTimeout(load, 10000);
  }
  load();
  draw();
})();
