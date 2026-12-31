#!/usr/bin/env node
// cct-fetch: the in-box helper for the sandbox torrent-queue proxy. A few calls and nothing else:
//   cct-fetch search [--category <name>] "<query>"                    find torrents (POST /search, up to 20 rows)
//   cct-fetch add [--category <name>] <magnet:?... | file.torrent>   queue it in the proxy's sandbox category
//   cct-fetch status [--category <name>]                              what that category holds
//   cct-fetch web-search "<query>"                                    search the web (POST /web/search, up to 20 hits)
//   cct-fetch read <url> [--more <offset>]                            a page as text (POST /web/read), ~200 lines a time;
//                                                                     a .torrent link answers "cct-fetch add --fetch-id <id>"
//   cct-fetch add --fetch-id <id>                                     queue the torrent that read fetched
// (web-search / read follow a DRAFT spec: each one's request and response handling is one small
// table or function below, WEB_ERRORS / webSearchBody / fmtWebSearch / webReadBody / fmtWebRead.)
//   cct-fetch details <hash>                                          one torrent: status + numbered file list
//   cct-fetch control <hash> <action> [...]                           pause | resume | force-start | recheck | reannounce |
//                                                                     files <idx,idx,..> skip|normal|high|max |
//                                                                     dl-limit <KiB/s|0> | ul-limit <KiB/s|0> |
//                                                                     add-trackers <url> [url..] | sequential on|off
// (details / control follow the proxy's final API: CTL_ERRORS, detailsPath / fmtDetails and
// the CTL_ACTIONS table are the one place each endpoint's request and response handling lives. <hash>
// may be the 8-hex prefix `status` prints: it is resolved through one status list (--category's, else the default), unique prefixes only.)
//   cct-fetch report "<text>"                                         tell cct-master (one way, <= 1500 chars)
// `report` posts to the host's cell-report relay (CCT_REPORT_ADDR, default 127.0.0.1:8192) through
// the same broker; that one loopback address must be on the cell's allowlist. It needs no token,
// shows only ok / refused (nothing comes back from cct-master), and is rate-limited to 10 an hour.
// --category opts into a library lane (e.g. iso): the proxy decides which names it accepts and
// refuses the rest (its answer is shown as is, nothing is whitelisted here); without it an item
// stays in the sandbox quarantine, as before. A routed item ends in that library's _quarantine.
// It goes out through the org's egress broker (HTTP CONNECT on HTTPS_PROXY / HTTP_PROXY, port
// 3128), so the org's allowlist must carry exactly the proxy address. The token comes from the
// environment (CCT_FETCH_TOKEN, a podman secret of the org user) and is never printed. No
// dependencies: node's own http only.
"use strict";
const http = require("http");
const fs = require("fs");

const ADDR = (process.env.CCT_FETCH_ADDR || "").trim(); // host:port of your proxy; no default
const TOKEN = (process.env.CCT_FETCH_TOKEN || "").trim();
const PROXY = process.env.HTTPS_PROXY || process.env.HTTP_PROXY || "";
// shown by `status` only: the proxy's finished-downloads folder on the queue host (nothing is read or written there)
const DONE_DIR = (process.env.CCT_FETCH_DONE_DIR || "<quarantine>").replace(/\/+$/, "");
const REPORT_ADDR = process.env.CCT_REPORT_ADDR || "127.0.0.1:8192";
const REPORT_MAX = 1500;
const TIMEOUT_MS = 20000;
const SEARCH_TIMEOUT_MS = 90000; // the search behind the proxy can be slow; one try, no retry loop
const MAX_QUERY = 200;
const WEB_TIMEOUT_MS = 60000; // a page fetch or search behind the proxy; one try, no retry loop
const PAGE_LINES = 200; // `read` prints this many lines per call

function die(msg, code) {
  process.stderr.write("cct-fetch: " + msg + "\n");
  process.exit(code || 1);
}

// why this is no usable proxy address ("" = fine). The value itself is never printed.
function addrProblem(addr) {
  if (!addr) return "CCT_FETCH_ADDR is not set (host:port of the proxy; podman secret fetch_addr of the org user): missing";
  const m = /^[A-Za-z0-9.-]+:([0-9]{1,5})$/.exec(addr);
  if (!m || Number(m[1]) < 1 || Number(m[1]) > 65535) return "the proxy address (podman secret fetch_addr) is bad: not one host:port";
  return "";
}

function request(method, path, body, cb, timeoutMs, addr) {
  const tmo = timeoutMs || TIMEOUT_MS;
  addr = addr || ADDR;
  const bad = addrProblem(addr);
  if (bad) die(bad, 2);
  const [host, port] = [addr.slice(0, addr.lastIndexOf(":")), Number(addr.slice(addr.lastIndexOf(":") + 1))];
  const headers = addr === ADDR ? { "X-Sandbox-Token": TOKEN, Host: addr } : { Host: addr };
  let data = null;
  if (body !== null) {
    data = Buffer.from(JSON.stringify(body));
    headers["Content-Type"] = "application/json";
    headers["Content-Length"] = data.length;
  }
  const go = (extra) => {
    const req = http.request({ host, port, method, path, headers, timeout: tmo, agent: false, ...extra }, (res) => {
      const chunks = [];
      res.on("data", (c) => chunks.push(c));
      res.on("end", () => cb(res.statusCode, Buffer.concat(chunks).toString("utf8")));
    });
    req.on("timeout", () => req.destroy(new Error("timed out")));
    req.on("error", (e) => die("request failed: " + e.message));
    req.end(data);
  };
  if (!PROXY) return go({});
  let p;
  try {
    p = new URL(PROXY);
  } catch (e) {
    return die("bad proxy setting");
  }
  const c = http.request({ host: p.hostname, port: Number(p.port || 3128), method: "CONNECT", path: addr, timeout: tmo });
  c.on("connect", (res, socket) => {
    if (res.statusCode !== 200) {
      socket.destroy();
      return die("the egress broker refused " + addr + " (HTTP " + res.statusCode + "): is it on this org's allowlist?");
    }
    // an agent whose only connection is the tunnel: `createConnection` alone is ignored when an agent is in use
    const agent = new http.Agent({ keepAlive: false });
    agent.createConnection = () => socket;
    go({ agent });
  });
  c.on("timeout", () => c.destroy(new Error("timed out")));
  c.on("error", (e) => die("proxy failed: " + e.message));
  c.end();
}

function show(code, text) {
  let j = null;
  try {
    j = JSON.parse(text);
  } catch (e) {
    /* not json */
  }
  if (code === 401) die("the proxy refused the token (HTTP 401)", 3);
  if (code >= 400) die("HTTP " + code + (j && j.error ? ": " + j.error : ""), 3);
  return j;
}

function humanSize(n) {
  let v = Number(n) || 0;
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let i = 0;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i++;
  }
  return (i === 0 ? String(v) : v.toFixed(1)) + " " + units[i];
}

// one line per /search status code; the proxy's own words are not shown for these
const SEARCH_ERRORS = {
  400: "the proxy rejected the search as a bad request",
  429: "search rate limit reached (30 per hour, shared by everyone using the proxy): try again later",
  502: "the search backend is slow or unreachable: try again later",
  503: "search is paused on the proxy",
};

function fmtSearch(code, text, category) {
  if (code === 401) die("the proxy refused the token (HTTP 401)", 3);
  if (code !== 200) die((SEARCH_ERRORS[code] || "search failed") + " (HTTP " + code + ")", 3);
  let j = null;
  try {
    j = JSON.parse(text);
  } catch (e) {
    /* not json */
  }
  const rows = (j && j.results) || [];
  if (!rows.length) return process.stdout.write("(no results)\n");
  const cell = (v, w) => {
    const t = String(v === undefined || v === null ? "" : v).replace(/\s+/g, " ");
    return t.length > w ? t.slice(0, w - 1) + "~" : t;
  };
  process.stdout.write(`${"#".padStart(2)}  ${"title".padEnd(60)}  ${"size".padStart(9)}  ${"seeds".padStart(5)}  indexer\n`);
  rows.forEach((r, i) => {
    process.stdout.write(
      `${String(i + 1).padStart(2)}  ${cell(r.title, 60).padEnd(60)}  ${humanSize(r.size).padStart(9)}  ${String(Number(r.seeders) || 0).padStart(5)}  ${cell(r.indexer, 30)}\n`
    );
  });
  process.stdout.write("magnets:\n");
  rows.forEach((r, i) => process.stdout.write(`${String(i + 1).padStart(2)}  ${r.magnet || "(none)"}\n`));
  process.stdout.write(`queue one: cct-fetch add --category ${category || "<category>"} '<magnet of the row>'\n`);
}

// Server text is untrusted (web pages, search snippets): drop ANSI/OSC escape sequences and every
// control character except newline and tab before anything is printed.
function clean(v) {
  return String(v === undefined || v === null ? "" : v)
    .replace(/\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?/g, "") // OSC ... BEL / ST
    .replace(/\x1b[P^_X][^\x1b]*(?:\x1b\\)?/g, "") // DCS / PM / APC / SOS strings
    .replace(/(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]/g, "") // CSI, 7-bit and 8-bit
    .replace(/\x1b[ -/]*[0-~]?/g, "") // any other ESC sequence
    .replace(/\r\n?/g, "\n")
    .replace(/[\x00-\x08\x0b-\x1f\x7f-\x9f]/g, "");
}

// one line per /web/* status code (DRAFT spec); the proxy's own words are not shown for these
const WEB_ERRORS = {
  400: "the proxy rejected the request as a bad request",
  403: "that address is not a public web page, or the host is blocked",
  429: "web limit reached (60 per hour, shared by everyone using the proxy): try again later",
  502: "the fetch behind the proxy failed or is unreachable: try again later",
  503: "web access is paused on the proxy",
};

function webJson(code, text) {
  if (code === 401) die("the proxy refused the token (HTTP 401)", 3);
  if (code !== 200) die((WEB_ERRORS[code] || "request failed") + " (HTTP " + code + ")", 3);
  try {
    return JSON.parse(text) || {};
  } catch (e) {
    return {};
  }
}

const oneLine = (v) => clean(v).replace(/\s+/g, " ").trim();

// POST /web/search {query} -> 200 {results:[{title,url,snippet}]}
const webSearchBody = (q) => ({ query: q });
function fmtWebSearch(code, text) {
  const rows = (webJson(code, text).results || []).slice(0, 20);
  if (!rows.length) return process.stdout.write("(no results)\n");
  rows.forEach((r, i) => {
    const snip = oneLine(r.snippet);
    process.stdout.write(`${i + 1}. ${oneLine(r.title) || "(no title)"}\n   ${oneLine(r.url)}\n${snip ? "   " + (snip.length > 200 ? snip.slice(0, 199) + "~" : snip) + "\n" : ""}`);
  });
  process.stdout.write("read one: cct-fetch read <url>\n");
}

// POST /web/read {url} -> 200 {content_type, text} | {fetch_id} (a .torrent)
const webReadBody = (url) => ({ url });
const shq = (u) => (/^[A-Za-z0-9._~:\/?#=%@+,-]+$/.test(u) ? u : "'" + u.replace(/'/g, "'\\''") + "'");
function fmtWebRead(code, text, url, offset) {
  const j = webJson(code, text);
  if (j.fetch_id !== undefined && j.fetch_id !== null) {
    return process.stdout.write("torrent: cct-fetch add --fetch-id " + oneLine(j.fetch_id).replace(/\s/g, "") + "\n");
  }
  const lines = clean(j.text).split("\n");
  if (lines[lines.length - 1] === "") lines.pop();
  if (offset > 0 && offset >= lines.length) return process.stdout.write("(nothing at line " + offset + ": the page has " + lines.length + " lines)\n");
  const end = offset + PAGE_LINES;
  if (lines.length === 0) return process.stdout.write("(empty page)\n");
  process.stdout.write(lines.slice(offset, end).join("\n") + "\n");
  if (end < lines.length) process.stdout.write("more: cct-fetch read " + shq(url) + " --more " + end + "\n");
}

// ---- details / control (the proxy's final API: GET /sandbox/details, POST /sandbox/control) ----
// one line per status code of both endpoints; the proxy's own words are not shown for these
const CTL_ERRORS = {
  400: "the proxy rejected the request as a bad request",
  403: "the proxy does not allow this for that torrent or action",
  404: "unknown hash: not a sandbox torrent on the proxy",
  429: "limit reached (control: 120 an hour, shared by everyone using the proxy): try again later",
  502: "the torrent client behind the proxy failed or is unreachable: try again later",
  503: "torrent control is paused on the proxy",
};

function ctlJson(code, text) {
  if (code === 401) die("the proxy refused the token (HTTP 401)", 3);
  if (code !== 200) die((CTL_ERRORS[code] || "request failed") + " (HTTP " + code + ")", 3);
  try {
    return JSON.parse(text) || {};
  } catch (e) {
    return {};
  }
}

const usage = (msg) => die(msg, 64);
const HASH_RE = /^(?:[0-9a-f]{40}|[0-9a-f]{64})$/i;
function checkHash(h) {
  if (!/^(?:[0-9a-f]{6,39}|[0-9a-f]{40}|[0-9a-f]{64})$/i.test(h)) usage("the hash must be 40 or 64 hex characters, or the prefix `cct-fetch status` shows (at least 6)");
  return h.toLowerCase();
}
// a prefix is resolved through GET /sandbox/status: of --category's list when given, else of the default
// one (the proxy owns the category names, so none is listed here). A hash listed twice counts once.
function resolveHash(h, cb) {
  if (HASH_RE.test(h)) return cb(h);
  request("GET", "/sandbox/status" + (category ? "?category=" + category : ""), null, (code, text) => {
    const found = new Set();
    for (const t of ctlJson(code, text).items || []) {
      const x = String((t && t.hash) || "").toLowerCase();
      if (x.startsWith(h)) found.add(x);
    }
    const hs = [...found];
    const hint = category ? "" : "; an item queued with --category needs it here too";
    if (!hs.length) die(`no torrent starts with ${h} (see cct-fetch status${hint})`, 3);
    if (hs.length > 1) die(`${h} is ambiguous, it matches: ${hs.map((x) => x.slice(0, 12)).join(" ")}: give more characters`, 3);
    if (!HASH_RE.test(hs[0])) die(`the proxy listed ${h} without its full hash: give the full 40-hex hash`, 3);
    cb(hs[0]);
  });
}

// GET /sandbox/details?hash=<hex> -> 200 {hash, name, state, progress 0..1, size, dlspeed, upspeed (B/s),
//   eta (s), num_seeds, num_leechs, ratio, save_path, category, tags, sequential_download, dl_limit,
//   up_limit (B/s, 0 = none), trackers:[{url, status, msg}], files:[{index, name, size, progress, priority}]}
const detailsPath = (hash) => "/sandbox/details?hash=" + hash;
const PRIORITY_NAMES = { 0: "skip", 1: "normal", 6: "high", 7: "max" }; // qBittorrent's numbers
const num = (v) => (Number.isFinite(Number(v)) ? Number(v) : 0);
const pct = (v) => (Math.min(1, Math.max(0, num(v))) * 100).toFixed(1) + "%";
function fmtEta(v) {
  const s = num(v);
  if (s <= 0 || s >= 8640000) return "-"; // none / "infinite" (100 days)
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  return h ? `${h}h${String(m).padStart(2, "0")}m` : m ? `${m}m${String(Math.floor(s % 60)).padStart(2, "0")}s` : `${Math.floor(s)}s`;
}
function fmtDetails(code, text, hash) {
  const j = ctlJson(code, text);
  const w = process.stdout.write.bind(process.stdout);
  w(`name:      ${oneLine(j.name) || "(unnamed)"}\n`);
  w(`hash:      ${hash}\n`);
  w(`state:     ${oneLine(j.state) || "?"}   progress ${pct(j.progress)}   size ${humanSize(j.size)}\n`);
  w(`speed:     down ${humanSize(j.dlspeed)}/s   up ${humanSize(j.upspeed)}/s   ETA ${fmtEta(j.eta)}\n`);
  w(`peers:     seeds ${num(j.num_seeds)}   peers ${num(j.num_leechs)}   ratio ${num(j.ratio).toFixed(2)}\n`);
  w(`category:  ${oneLine(j.category) || "(none: sandbox quarantine)"}   save path ${oneLine(j.save_path) || "?"}\n`);
  const lim = (v) => (num(v) > 0 ? humanSize(v) + "/s" : "none");
  const tags = (Array.isArray(j.tags) ? j.tags : String(j.tags || "").split(",")).map(oneLine).filter(Boolean).join(", ");
  w(`limits:    down ${lim(j.dl_limit)}   up ${lim(j.up_limit)}   sequential ${j.sequential_download ? "on" : "off"}   tags ${tags || "-"}\n`);
  for (const t of Array.isArray(j.trackers) ? j.trackers : []) {
    const msg = oneLine((t || {}).msg);
    w(`tracker:   ${oneLine((t || {}).url)}  ${oneLine((t || {}).status) || "?"}${msg ? "  " + msg : ""}\n`);
  }
  const files = Array.isArray(j.files) ? j.files : [];
  if (!files.length) return w("files:     (none listed)\n");
  w("files:\n");
  w(`${"idx".padStart(4)}  ${"progress".padStart(8)}  ${"priority".padEnd(8)}  ${"size".padStart(9)}  path\n`);
  files.forEach((f, i) => {
    f = f || {};
    const idx = Number.isInteger(f.index) && f.index >= 0 ? f.index : i;
    const pr = PRIORITY_NAMES[f.priority] || oneLine(f.priority) || "?";
    w(`${String(idx).padStart(4)}  ${pct(f.progress).padStart(8)}  ${pr.padEnd(8)}  ${humanSize(f.size).padStart(9)}  ${oneLine(f.name)}\n`);
  });
}

// POST /sandbox/control {hash, action, ...extra}: each action's extra fields come from its entry here;
// an entry gets the arguments after the action and returns the extra body fields (or dies, exit 64).
const noArgs = (name) => (a) => (a.length ? usage(`${name} takes no arguments`) : {});
const MAX_LIMIT_KIB = 48828; // the proxy's cap is 50 MB/s; stay under it whatever "MB" means
const limitArg = (name) => (a) => {
  if (a.length !== 1 || !/^[0-9]{1,10}$/.test(a[0]) || Number(a[0]) > MAX_LIMIT_KIB) {
    usage(`${name} takes one whole number of KiB/s, 0 to ${MAX_LIMIT_KIB} (0 = no limit)`);
  }
  return { bytes_per_s: Number(a[0]) * 1024 };
};
// CLI word -> {wire action name, how the arguments become body fields}
const PRIORITY_WIRE = { skip: 0, normal: 1, high: 6, max: 7 };
const CTL_ACTIONS = {
  pause: { wire: "pause", args: noArgs("pause") },
  resume: { wire: "resume", args: noArgs("resume") },
  "force-start": { wire: "force_start", args: noArgs("force-start") },
  recheck: { wire: "recheck", args: noArgs("recheck") },
  reannounce: { wire: "reannounce", args: noArgs("reannounce") },
  files: {
    wire: "set_file_priority",
    args(a) {
      if (a.length !== 2 || !/^[0-9]{1,6}(,[0-9]{1,6})*$/.test(a[0]) || !Object.prototype.hasOwnProperty.call(PRIORITY_WIRE, a[1])) {
        usage("files takes <idx,idx,..> (numbers from the details list) and skip|normal|high|max");
      }
      return { indexes: [...new Set(a[0].split(",").map(Number))], priority: PRIORITY_WIRE[a[1]] };
    },
  },
  "dl-limit": { wire: "set_dl_limit", args: limitArg("dl-limit") },
  "ul-limit": { wire: "set_ul_limit", args: limitArg("ul-limit") },
  "add-trackers": {
    wire: "add_trackers",
    args(a) {
      const ok = (u) => {
        if (!/^[\x21-\x7e]{1,2000}$/.test(u)) return false;
        try {
          const p = new URL(u);
          return ["http:", "https:", "udp:"].includes(p.protocol) && p.hostname !== "";
        } catch (e) {
          return false;
        }
      };
      if (!a.length || a.length > 20 || !a.every(ok)) usage("add-trackers takes 1-20 http://, https:// or udp:// tracker urls");
      return { urls: [...new Set(a)] };
    },
  },
  sequential: {
    wire: "set_sequential",
    args(a) {
      if (a.length !== 1 || !["on", "off"].includes(a[0])) usage("sequential takes on or off");
      return { on: a[0] === "on" };
    },
  },
};
const controlBody = (hash, word, extra) => ({ hash, action: CTL_ACTIONS[word].wire, ...extra });

function fmtStatus(j, category) {
  const items = (j && j.items) || [];
  if (!items.length) process.stdout.write("(nothing queued)\n");
  for (const t of items) {
    const pct = Math.round((Number(t.progress) || 0) * 100);
    const flag = t.capped ? " CAPPED" : "";
    const size = t.size ? "  " + (Number(t.size) / 1048576).toFixed(0) + " MiB" : "";
    process.stdout.write(`${String(t.hash || "").slice(0, 8)}  ${String(t.state || "?").padEnd(10)} ${String(pct).padStart(3)}%  ${t.name || ""}${size}${flag}\n`);
    // the proxy moves a finished item to <quarantine>/<name>/ on the queue host (the status call
    // does not say where, so it is derived once progress is 1)
    if (Number(t.progress) >= 1 && t.name) {
      const where = category
        ? `<${category} library>/_quarantine/<YYYY-MM-DD>-${t.name}/`
        : `${DONE_DIR}/${t.name}/`;
      process.stdout.write(`          done: ${where} (queue host, read-only)\n`);
    }
  }
  if (j && j.day_total_bytes !== undefined) process.stdout.write(`today: ${j.day_total_bytes} bytes\n`);
}

// optional "--category <name>" anywhere after the verb; the rest are the positional arguments
const argv = process.argv.slice(2);
let category = "";
const ci = argv.indexOf("--category");
if (ci >= 0) {
  category = argv[ci + 1] || "";
  if (!/^[a-z0-9-]+$/.test(category)) die("--category takes a lowercase name (the proxy's whitelist decides which)", 64);
  argv.splice(ci, 2);
}
// "--more <n>" (read) and "--fetch-id <id>" (add): the same way
function takeFlag(name) {
  const i = argv.indexOf(name);
  if (i < 0) return null;
  const v = argv[i + 1];
  argv.splice(i, v === undefined ? 1 : 2);
  return v === undefined ? "" : v;
}
const more = takeFlag("--more");
const fetchId = takeFlag("--fetch-id");
const [cmd, arg, ...rest] = argv;
const noToken = () => die("no token: CCT_FETCH_TOKEN is not set in this box (the org has no torrent_token secret)", 2);
if (cmd === "check" && arg === undefined) {
  // the deploy smoke: is this box's proxy address usable? Connects nowhere, needs no token.
  const bad = addrProblem(ADDR);
  if (bad) die(bad, 2);
  process.stdout.write("cct-fetch: fetch_addr ok\n");
} else if (cmd === "status" && arg === undefined) {
  if (!TOKEN) die("no token: CCT_FETCH_TOKEN is not set in this box (the org has no torrent_token secret)", 2);
  request("GET", "/sandbox/status" + (category ? "?category=" + category : ""), null, (code, text) => fmtStatus(show(code, text), category));
} else if (cmd === "search" && arg !== undefined && rest.length === 0) {
  if (!TOKEN) die("no token: CCT_FETCH_TOKEN is not set in this box (the org has no torrent_token secret)", 2);
  const q = arg.trim();
  if (!q) die("search needs a non-empty query", 64);
  if (q.length > MAX_QUERY) die("the query is " + q.length + " characters; the limit is " + MAX_QUERY, 64);
  const body = { query: q };
  if (category) body.category = category;
  request("POST", "/search", body, (code, text) => fmtSearch(code, text, category), SEARCH_TIMEOUT_MS);
} else if (cmd === "web-search" && arg !== undefined && rest.length === 0 && more === null && fetchId === null) {
  if (!TOKEN) noToken();
  const q = arg.trim();
  if (!q) die("web-search needs a non-empty query", 64);
  if (q.length > MAX_QUERY) die("the query is " + q.length + " characters; the limit is " + MAX_QUERY, 64);
  request("POST", "/web/search", webSearchBody(q), fmtWebSearch, WEB_TIMEOUT_MS);
} else if (cmd === "read" && arg && rest.length === 0 && fetchId === null) {
  if (!TOKEN) noToken();
  if (more !== null && !/^[0-9]+$/.test(more)) die("--more takes a line offset (0 or more)", 64);
  const off = more === null ? 0 : Number(more);
  request("POST", "/web/read", webReadBody(arg), (code, text) => fmtWebRead(code, text, arg, off), WEB_TIMEOUT_MS);
} else if (cmd === "add" && (arg || fetchId) && rest.length === 0 && more === null && !(arg && fetchId !== null)) {
  if (!TOKEN) die("no token: CCT_FETCH_TOKEN is not set in this box (the org has no torrent_token secret)", 2);
  let body;
  if (fetchId !== null) {
    if (!/^[A-Za-z0-9_-]{1,128}$/.test(fetchId)) die("--fetch-id takes the id that `cct-fetch read` printed", 64);
    body = { fetch_id: fetchId };
  } else if (arg.startsWith("magnet:?")) body = { magnet: arg };
  else if (arg.endsWith(".torrent") && fs.existsSync(arg)) {
    body = { torrent_b64: fs.readFileSync(arg).toString("base64"), filename: arg.split("/").pop() };
  } else die("add takes a magnet:? link or an existing .torrent file", 64);
  if (category) body.category = category;
  request("POST", "/sandbox/add", body, (code, text) => {
    const j = show(code, text);
    process.stdout.write("queued" + (j && j.hash ? " " + String(j.hash).slice(0, 8) : "") + (category ? " -> " + category : "") + "\n");
  });
} else if (cmd === "details" && arg !== undefined && rest.length === 0 && more === null && fetchId === null) {
  const want = checkHash(arg);
  if (!TOKEN) noToken();
  resolveHash(want, (hash) => request("GET", detailsPath(hash), null, (code, text) => fmtDetails(code, text, hash)));
} else if (cmd === "control" && arg !== undefined && rest.length >= 1 && more === null && fetchId === null) {
  const want = checkHash(arg);
  const [action, ...args] = rest;
  if (!Object.prototype.hasOwnProperty.call(CTL_ACTIONS, action)) usage("control action is one of: " + Object.keys(CTL_ACTIONS).join(", "));
  const extra = CTL_ACTIONS[action].args(args);
  if (!TOKEN) noToken();
  resolveHash(want, (hash) =>
    request("POST", "/sandbox/control", controlBody(hash, action, extra), (code, text) => {
      const j = ctlJson(code, text);
      const added = action === "add-trackers" ? `  (added ${num(j.added)}, dropped ${num(j.dropped)})` : "";
      process.stdout.write(`${hash.slice(0, 8)} ${[action, ...args].join(" ")}: ok${added}\n`);
    })
  );
} else if (cmd === "report" && arg !== undefined && rest.length === 0 && !category) {
  if (!arg.trim()) die("report needs some text", 64);
  if (arg.length > REPORT_MAX) die("report text is " + arg.length + " characters; the limit is " + REPORT_MAX, 64);
  request("POST", "/report", { text: arg }, (code) => {
    if (code === 200) return process.stdout.write("reported\n");
    const why = { 413: "too long", 429: "limit reached (10 an hour)", 400: "not accepted", 502: "could not be passed on" }[code];
    die("report refused (HTTP " + code + (why ? ": " + why : "") + ")", 3);
  }, null, REPORT_ADDR);
} else {
  die("usage: cct-fetch check | cct-fetch web-search \"<query>\" | cct-fetch read <url> [--more <offset>] | cct-fetch add --fetch-id <id> | cct-fetch search [--category <name>] \"<query>\" | cct-fetch add [--category <name>] <magnet:?...|file.torrent> | cct-fetch status [--category <name>] | cct-fetch details <hash> | cct-fetch control <hash> pause|resume|force-start|recheck|reannounce|files <idx,..> skip|normal|high|max|dl-limit <KiB/s>|ul-limit <KiB/s>|add-trackers <url>..|sequential on|off | cct-fetch report \"<text>\"", 64);
}
