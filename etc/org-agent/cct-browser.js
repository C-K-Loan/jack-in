#!/usr/bin/env node
// cct-browser: the browser of a cell with `browser=headless` or `browser=desktop`.
//   cct-browser mcp                              Playwright's MCP server over stdio (never a port)
//   cct-browser run [--dev 3000,5173] <script>   a node script; require("cct-browser").launch()
//   cct-browser config                           print the browser configuration
// The flags here are hygiene. The walls are outside: this box has no network but the cell's egress
// broker, and that decides what passes. Chromium's own sandbox is off (the box denies the user
// namespaces it needs), so an OLD Chromium is the one thing refused here: see `fresh`.
"use strict";
const fs = require("fs");
const path = require("path");
const { spawn, spawnSync } = require("child_process");

const CHROMIUM = "/usr/bin/chromium-headless-shell";
// The binary itself. Debian's /usr/bin/chromium is a script that deletes old crash reports in /state
// (nothing there is ever deleted) and adds flags of its own.
const FULL = "/usr/lib/chromium/chromium";
// The image has a desktop: the browser is a full Chromium on an X server of its own (`desktop`)
const DESKTOP = fs.existsSync(path.join(__dirname, "desktop"));
const XSERVER = "/usr/bin/Xtigervnc", DISPLAY = ":1";
const X_SOCKET = "/tmp/.X11-unix/X1", X_LOCK = "/tmp/.X1-lock";
const RFB = "/tmp/cct-view/rfb.sock"; // cct-view connects here
const STARTING = path.join(path.dirname(RFB), "starting"); // a link that names the starter's pid
const PROXY = "http://127.0.0.1:3128";
const STATE = path.join(process.env.HOME || "/state", "browser");
const WARN_DAYS = 14, MAX_DAYS = 30; // cct/cellbrowser.py has the same two
const CLOSED = [3128, 18793]; // the egress proxy and the model route: never a dev server

function die(code, text) { console.error(`cct-browser: ${text}`); process.exit(code); }

function age(now = Date.now()) {
  let text = "";
  try { text = fs.readFileSync(path.join(__dirname, "epoch"), "utf8").trim(); } catch { return null; }
  const born = /^\d{4}-\d\d-\d\d$/.test(text) ? Date.parse(text) : NaN;
  const days = Math.floor((now - born) / 86400000);
  return days >= -1 ? days : null; // NaN too: an age nobody can read counts as too old
}

function fresh() {
  const days = age();
  if (days === null || days >= MAX_DAYS) {
    die(78, `this Chromium is ${days === null ? "of unknown age" : `${days} days old`}: not starting`
      + " it. The human rebuilds the image (cct org provision-runner) and recreates the container.");
  }
  if (days >= WARN_DAYS) console.error(`cct-browser: this Chromium is ${days} days old: ask for a rebuild`);
}

// ports of the agent's own dev servers, opened by name (localhost:<port>); none by default
function devPorts(words) {
  const model = Number((process.env.CCT_MODEL_FWD || "").split(":")[1]);
  return words.map((w) => {
    const n = /^[0-9]{4,5}$/.test(w) ? Number(w) : 0;
    if (n < 1024 || n > 65535 || n === model || CLOSED.includes(n)) die(64, `not a dev port: ${w}`);
    return n;
  });
}

function savedPorts() {
  let text = "";
  try { text = fs.readFileSync(path.join(STATE, "dev-ports"), "utf8"); } catch { return []; }
  return devPorts(text.split(/[\s,]+/).filter(Boolean));
}

// Is this pid alive? Only a whole number above 1 is a pid: kill(0) would ask about ourselves.
function alive(text) {
  const pid = /^\s*\d+\s*$/.test(text) ? Number(text) : 0;
  try { return pid > 1 && process.kill(pid, 0); } catch { return false; }
}

function running() {
  try { return alive(fs.readFileSync(X_LOCK, "utf8")); } catch { return false; }
}

// True for the ONE process that may start the server: a second starter would remove the first's
// sockets. The link is made with its pid in it, in one step; a dead starter's link is taken over.
function first() {
  for (let i = 0; i < 2; i++) {
    try { fs.symlinkSync(String(process.pid), STARTING); return true; } catch { /* it exists */ }
    try {
      if (alive(fs.readlinkSync(STARTING))) return false;
      fs.unlinkSync(STARTING);
    } catch { /* just gone: try once more */ }
  }
  return false;
}

// Starts the X server once per container. It has no TCP port: the picture leaves only through
// `cct-enter --view`, whose reader trusts nothing that comes from here. So these flags are hygiene.
// Up only with its sockets: between the lock and the socket a Chromium would find no screen.
function up() {
  return running() && fs.existsSync(RFB) && fs.existsSync(X_SOCKET);
}

function desktop() {
  if (!DESKTOP) {
    if (process.env.CCT_BROWSER_MODE === "desktop") die(78, "this image has no desktop: provision again");
    return;
  }
  if (up()) return;
  fs.mkdirSync(path.dirname(RFB), { recursive: true, mode: 0o700 });
  const mine = first();
  if (mine && !running()) startServer();
  const nap = new Int32Array(new SharedArrayBuffer(4));
  for (const end = Date.now() + 10000; !up() && Date.now() < end;) Atomics.wait(nap, 0, 0, 50);
  if (mine) fs.unlinkSync(STARTING);
  if (!up()) die(70, "the desktop did not start");
}

function startServer() {
  for (const f of [RFB, X_SOCKET]) fs.rmSync(f, { force: true }); // left by a server that died
  const child = spawn(XSERVER, [
    DISPLAY, "-geometry", "1280x800", "-depth", "24", "-nolisten", "tcp",
    "-rfbport=-1", `-rfbunixpath=${RFB}`, "-rfbunixmode=0600", "-SecurityTypes=None",
    "-AcceptCutText=0", "-SendCutText=0", "-SendPrimary=0", "-AcceptSetDesktopSize=0",
    "-NeverShared=1", "-FrameRate=5",
  ], { detached: true, stdio: "ignore", env: cleanEnv() });
  child.on("error", () => {}); // the caller reports it: the sockets never appear
  child.unref();
}

function launchOptions(ports) {
  return {
    executablePath: DESKTOP ? FULL : CHROMIUM,
    headless: !DESKTOP,
    chromiumSandbox: false,
    // `<-loopback>` takes away Chromium's rule that loopback skips the proxy, so every spelling of
    // it goes to the broker, which refuses. It must come FIRST: a later entry wins over it.
    proxy: { server: PROXY, bypass: ["<-loopback>", ...ports.map((p) => `localhost:${p}`)].join(",") },
    args: [
      ...(DESKTOP ? ["--window-position=0,0", "--window-size=1280,800"] : []),
      "--disable-quic",
      "--webrtc-ip-handling-policy=disable_non_proxied_udp",
      "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    ],
  };
}

function config(ports) {
  const keep = process.env.CCT_BROWSER_PROFILE === "keep";
  return {
    browser: {
      browserName: "chromium",
      ...(keep ? { userDataDir: path.join(STATE, "profile") } : { isolated: true }),
      launchOptions: launchOptions(ports),
    },
    webmcp: false, // a page must not hand the agent tools of its own
    imageResponses: "omit", // text models; a screenshot is a file in outputDir
    outputDir: path.join(STATE, "output"),
  };
}

// what steers Playwright or node from outside is dropped: the configuration above is the only one
function cleanEnv() {
  const env = {}; // CHROMIUM_*: Debian's wrapper script takes flags from there
  for (const [k, v] of Object.entries(process.env)) {
    if (!/^(PLAYWRIGHT_|PW|CHROMIUM_|NODE_OPTIONS$|DEBUG$)/.test(k)) env[k] = v;
  }
  if (DESKTOP) env.DISPLAY = DISPLAY;
  return env;
}

function node(args, env) {
  const r = spawnSync(process.execPath, args, { stdio: "inherit", env });
  if (r.error) die(70, r.error.message);
  process.exit(r.status === null ? 70 : r.status);
}

function main([verb, ...rest]) {
  if (verb === "config" && !rest.length) return console.log(JSON.stringify(config(savedPorts()), null, 2));
  if (verb === "mcp" && !rest.length) {
    fresh();
    desktop();
    fs.mkdirSync(path.join(STATE, "output"), { recursive: true, mode: 0o700 });
    const file = path.join(STATE, "mcp.json");
    fs.writeFileSync(file, JSON.stringify(config(savedPorts())), { mode: 0o600 });
    return node([path.join(__dirname, "node_modules/@playwright/mcp/cli.js"), "--config", file], cleanEnv());
  }
  if (verb === "run") {
    let ports = [];
    if (rest[0] === "--dev") { ports = devPorts((rest[1] || "").split(",")); rest = rest.slice(2); }
    if (!rest.length) die(64, "run needs a script");
    fresh();
    desktop();
    const paths = `${__dirname}:${path.join(__dirname, "node_modules")}`;
    return node(rest, { ...cleanEnv(), NODE_PATH: paths, CCT_BROWSER_DEV: ports.join(",") });
  }
  return die(64, "usage: cct-browser mcp | run [--dev <port,...>] <script> [args...] | config");
}

exports.launch = () => {
  fresh();
  const ports = devPorts((process.env.CCT_BROWSER_DEV || "").split(",").filter(Boolean));
  return require("playwright").chromium.launch(launchOptions(ports));
};

if (require.main === module) main(process.argv.slice(2));
