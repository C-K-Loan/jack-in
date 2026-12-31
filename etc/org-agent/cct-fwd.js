// cct-fwd: the container's only way out. It has NO network namespace of its own; this pipes to the
// org's egress broker (a unix socket), and the broker decides what passes.
//  1. 127.0.0.1:3128: a plain HTTP CONNECT proxy for the engines (HTTPS_PROXY): each connection is
//     piped to the broker as is.
//  2. optional model route (CCT_MODEL_FWD=127.0.0.1:<port>): a client that cannot use a proxy (the
//     model SDK is told plain http://127.0.0.1:<port>) connects to the SAME address inside the box.
//     We send the broker `CONNECT <that address>` ourselves, check its 200, then pipe the bytes.
//     The target is fixed by the launch (never by the client), and it is the broker's allowlist
//     that lets it through: no extra mount, no extra capability, same path as every other byte.
const net = require("net");
const sock = process.env.CCT_EGRESS_SOCK;
const model = process.env.CCT_MODEL_FWD || "";
if (!sock) { console.error("cct-fwd: CCT_EGRESS_SOCK is not set"); process.exit(2); }
const mm = /^127\.0\.0\.1:([0-9]{1,5})$/.exec(model);
if (model && (!mm || Number(mm[1]) < 1 || Number(mm[1]) > 65535 || mm[1] === "3128")) {
  console.error("cct-fwd: CCT_MODEL_FWD must be 127.0.0.1:<port>, not 3128"); process.exit(2);
}

function pipe(c, u) {
  c.pipe(u); u.pipe(c);
  const end = () => { c.destroy(); u.destroy(); };
  c.on("error", end); u.on("error", end); c.on("close", end); u.on("close", end);
}

net.createServer((c) => pipe(c, net.connect(sock))).listen(3128, "127.0.0.1");

if (mm) {
  net.createServer((c) => {
    c.pause();
    const u = net.connect(sock);
    const end = () => { c.destroy(); u.destroy(); };
    c.on("error", end); u.on("error", end); c.on("close", end);
    let buf = Buffer.alloc(0);
    const onHead = (d) => {
      buf = Buffer.concat([buf, d]);
      const at = buf.indexOf("\r\n\r\n");
      if (at < 0) { if (buf.length > 4096) end(); return; }
      u.removeListener("data", onHead);
      u.pause();
      if (!/^HTTP\/1\.[01] 200 /.test(buf.toString("latin1", 0, at))) return end();
      const rest = buf.subarray(at + 4);
      if (rest.length) c.write(rest);
      u.on("close", end);
      pipe(c, u);
      c.resume(); u.resume();
    };
    u.on("data", onHead);
    u.write(`CONNECT ${model} HTTP/1.1\r\nHost: ${model}\r\n\r\n`);
  }).listen(Number(mm[1]), "127.0.0.1");
}
