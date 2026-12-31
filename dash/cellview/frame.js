// The page inside the sandboxed iframe. It asks its parent for a ticket on a private channel, shows the ticket on the
// websocket, and hands the open socket to noVNC. The server's answer says the mode of the ticket: only in control
// does noVNC take keys and the pointer, and the bridge drops them in every other view. The only thing it
// ever tells the parent is the word "end"; a text is shown here.
(() => {
  "use strict";
  const say = document.getElementById("say"), channel = new MessageChannel(), port = channel.port1;
  const end = text => { say.textContent = text; port.postMessage("end"); port.close(); };
  const start = ticket => {
    const secure = location.protocol === "https:" ? "wss://" : "ws://";
    const socket = new WebSocket(secure + location.host + "/cellview/ws");
    socket.onopen = () => socket.send(ticket);
    socket.onclose = () => end("The view did not open.");
    socket.onmessage = event => {
      let answer = {};
      try { answer = JSON.parse(event.data); } catch { /* not ok, then */ }
      socket.onopen = socket.onclose = socket.onmessage = null;
      if (answer.ok !== true) { end(String(answer.error || "The view did not open.")); return; }
      say.textContent = "";
      const screen = document.getElementById("screen"), control = answer.mode === "control";
      const view = new RFB(screen, socket, { shared: false });
      view.viewOnly = !control;
      if (control) { screen.className = "control"; view.addEventListener("connect", () => view.focus()); }
      view.scaleViewport = true;
      view.resizeSession = false;
      view.addEventListener("disconnect", () => end("The view ended."));
    };
  };
  port.onmessage = event => { port.onmessage = null; start(String(event.data)); };
  say.textContent = "Connecting…";
  parent.postMessage("cellview-ready", "*", [channel.port2]); // no secret in it: any parent may hear it
})();
