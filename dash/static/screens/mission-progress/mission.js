/* Mission in progress: the running numbers of one work session.
   Data: {schema:1, sub, grade, score, feedback, legend, stats:[[label,value,unit]], highlights:[{text,warn}]}
   SRC (or ?src=) names a same-origin address that serves it; empty = the invented demo.json.
   Every string is drawn as text. */
(function () {
  'use strict';
  var SRC = '';
  function $(id) { return document.getElementById(id); }
  function el(tag, text) { var e = document.createElement(tag); e.textContent = String(text); return e; }

  // only an address on this page's own origin is ever read
  function source() {
    var want = new URLSearchParams(location.search).get('src') || SRC;
    if (!want) return 'demo.json';
    var url = new URL(want, location.href);
    return url.origin === location.origin ? url.href : 'demo.json';
  }

  function show(d) {
    ['sub', 'grade', 'score', 'feedback', 'legend'].forEach(function (id) { $(id).textContent = d[id] || ''; });
    if (d.demo) $('sub').textContent = 'DEMO // ' + $('sub').textContent;
    $('stats').textContent = '';
    (d.stats || []).forEach(function (s) {
      var row = el('div', '');
      row.className = 'row';
      row.append(el('span', s[0]), el('b', String(s[1]) + (s[2] || '')));
      $('stats').append(row);
    });
    $('highlights').textContent = '';
    (d.highlights || []).forEach(function (h) {
      var li = el('li', h.text);
      if (h.warn) li.className = 'warn';
      $('highlights').append(li);
    });
  }

  function load() {
    fetch(source(), { redirect: 'error' }).then(function (r) {
      if (!r.ok) throw new Error('status ' + r.status);
      return r.json();
    }).then(show).catch(function () { $('sub').textContent = 'The data could not be read.'; });
  }
  load();
  setInterval(load, 60000);
})();
