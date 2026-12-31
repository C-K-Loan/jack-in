// The chat widget's button. It runs in the app's own page, so it holds nothing: the chat is in an iframe of the dashboard, which this page cannot read.
// The frame and what is around it never get opacity, filter or transform: with one of them the browser cannot tell that the frame is really seen, and Send stays off.
(() => {
  "use strict";
  const me = document.currentScript, agent = me && me.dataset.agent;
  if (!agent || window.top !== window) return;
  const base = new URL(me.src).origin;
  const theme = /^(dark|light)$/.test(me.dataset.theme || "") ? me.dataset.theme : "";   // the app's look; else the device's
  const colour = /^#[0-9a-f]{6}$/i.test(me.dataset.accent || "") ? me.dataset.accent : "#2f6feb";
  const host = document.createElement("div"), root = host.attachShadow({ mode: "open" });
  const button = document.createElement("button");
  const put = (el, css) => Object.assign(el.style, css);
  const small = () => window.innerWidth < 520;
  let frame = null, open = false, ready = false, told = "", chosen = "";
  // What this page offers the chat: its address, its title and what is selected. The chat shows it; only the human adds it to a message.
  const offer = () => {
    if (!open || !ready) return;
    const picked = String(window.getSelection() || "") || chosen;
    const now = { type: "cct-widget:context", url: location.href.slice(0, 2000), title: document.title.slice(0, 200), selection: picked.slice(0, 4000) };
    if (JSON.stringify(now) === told) return;
    told = JSON.stringify(now);
    frame.contentWindow.postMessage(now, base);
  };
  setInterval(offer, 1000);
  put(host, { position: "fixed", right: "16px", bottom: "16px", zIndex: "2147483000" });
  put(button, { border: "0", borderRadius: "24px", padding: "12px 18px", font: "600 14px system-ui, sans-serif", color: "#fff", background: colour, cursor: "pointer" });
  button.type = "button";
  button.textContent = "Chat";
  const own = me.dataset.button === "off";   // the app has a button of its own
  button.setAttribute("aria-label", "Chat with " + agent);
  const place = () => {
    if (!frame) return;
    const seen = window.visualViewport;   // on a phone: the part above the keyboard
    put(frame, small()
      ? { left: "0", top: (seen ? seen.offsetTop : 0) + "px", right: "auto", bottom: "auto", width: "100%", height: seen ? seen.height + "px" : "100%" }
      : { left: "auto", top: "auto", right: "16px", bottom: "16px", width: "400px", height: Math.min(620, window.innerHeight - 32) + "px" });
  };
  const show = (on) => {
    open = on;
    if (on && !frame) {
      frame = document.createElement("iframe");
      frame.title = "Chat with " + agent;
      frame.referrerPolicy = "no-referrer";
      if (me.dataset.mic !== undefined) frame.allow = "microphone";   // for the frame's own origin; the dashboard allows it only for an app with `--mic`
      put(frame, { position: "fixed", boxSizing: "border-box", border: "1px solid #8886", background: theme === "dark" ? "#15181d" : "#fff", colorScheme: "normal" });
      frame.src = base + "/embed?agent=" + encodeURIComponent(agent) + "&app=" + encodeURIComponent(location.origin);
      root.append(frame);
    }
    if (frame) frame.style.display = on ? "block" : "none";
    button.style.display = on || own ? "none" : "block";
    place();
    if (on) offer(); else { chosen = ""; button.focus(); }
  };
  button.addEventListener("pointerdown", () => { chosen = String(window.getSelection() || ""); });   // the press may end the selection
  button.addEventListener("click", () => show(true));
  window.addEventListener("cct-widget:open", () => show(true));   // the app's own button; opening takes no focus and sends nothing
  window.addEventListener("resize", place);
  if (window.visualViewport) for (const what of ["resize", "scroll"]) window.visualViewport.addEventListener(what, place);
  window.addEventListener("message", (e) => {
    if (e.origin !== base || !frame || e.source !== frame.contentWindow) return;
    if (e.data === "cct-widget:close") show(false);
    if (e.data === "cct-widget:ready") {
      ready = true; told = "";
      frame.contentWindow.postMessage({ type: "cct-widget:theme", accent: colour, theme }, base);
      offer();
    }
  });
  if (own) button.style.display = "none";
  root.append(button);
  const add = () => document.body.append(host);
  if (document.body) add(); else document.addEventListener("DOMContentLoaded", add);
})();
