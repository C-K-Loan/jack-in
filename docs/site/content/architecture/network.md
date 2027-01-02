---
title: "Network topology"
description: "Hosts, devices and the private network: what runs where, which ports exist, and how you and your agents reach each other at home and away."
sidebar:
  order: 6
---

jack-in adds no network of its own. Hosts talk over ssh, devices open a dashboard page over http,
and everything rides on a private network that you already trust. The examples use
[Tailscale](https://tailscale.com). Hosts can use any network over which they can ssh to each
other. The dashboard is stricter: it answers only the machine it runs on and your own Tailscale
devices. A plain home network is not enough for a phone or a tablet.

## Hosts

<figure class="arch-dia not-content" style="margin:1.5rem 0">
<svg xmlns="http://www.w3.org/2000/svg" class="ad" viewBox="0 0 720 555" width="720" height="555" style="max-width:100%;height:auto" role="img" aria-label="Deployment and network"><title>Deployment and network</title><desc>Hosts are peers joined by ssh. Each one keeps working alone; when a link returns, the queues drain in order.</desc><style>.ad text{font-family:var(--brand-font-body,'JetBrains Mono',Consolas,Menlo,monospace)}.ad .t{font-size:13px;font-weight:600;fill:var(--sl-color-white,#fff)}.ad .s{font-size:11.5px;fill:var(--sl-color-text,#cfe3e8)}.ad .l{font-size:11px;fill:var(--sl-color-gray-3,#a3bcc2)}.ad .d{font-size:11px;fill:var(--sl-color-gray-4,#6f8f96)}.ad .g{font-size:10.5px;font-weight:600;letter-spacing:.12em;fill:var(--sl-color-text-accent,#00e5f0)}.ad .hot{fill:#ff7ee8}.ad .acc{fill:var(--sl-color-text-accent,#00e5f0)}.ad .warn{fill:#ffb454}.ad .fr{fill:var(--brand-panel,#080c16);stroke:#00e5f04d}.ad .lb{fill:var(--brand-panel,#080c16)}.ad .b{fill:var(--sl-color-gray-6,#0b111d);stroke:#35606a;stroke-width:1}.ad .k-core{fill:var(--sl-color-accent-low,#072a30);stroke:var(--sl-color-accent,#00a9b3)}.ad .k-key{fill:var(--sl-color-accent-low,#072a30);stroke:var(--sl-color-text-accent,#00e5f0);stroke-width:1.6}.ad .k-human{fill:#1d0a1b;stroke:#ff2bd6}.ad .k-risk{fill:#1f0a12;stroke:#ff5c7a}.ad .k-note{fill:none;stroke:var(--sl-color-hairline-light,#1c4a52);stroke-dasharray:3 3}.ad .e{fill:none;stroke:var(--sl-color-gray-4,#6f8f96);stroke-width:1.2}.ad .e.red{stroke:#ff5c7a}.ad .e.da{stroke-dasharray:5 4}.ad .ll{stroke:var(--sl-color-hairline-light,#1c4a52);stroke-dasharray:3 4}.ad .grp{fill:none;stroke:#35606a;stroke-dasharray:4 4}.ad .m{fill:var(--sl-color-gray-4,#6f8f96)}.ad .m.red{fill:#ff5c7a}</style><defs><marker id="topology-m" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L10 5L0 10z" class="m"/></marker><marker id="topology-ms" viewBox="0 0 10 10" refX="1" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M10 0L0 5L10 10z" class="m"/></marker><marker id="topology-mr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L10 5L0 10z" class="m red"/></marker><marker id="topology-mrs" viewBox="0 0 10 10" refX="1" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M10 0L0 5L10 10z" class="m red"/></marker></defs><rect x="0.5" y="0.5" width="719" height="554" class="fr"/><rect x="18" y="44" width="684" height="363" class="grp"/><text x="28" y="61" class="g" text-anchor="start">JACK-IN RUNS ON EACH HOST · NO CCT PORT FACES THE INTERNET</text><rect x="30" y="116" width="183" height="141" class="b k-key"/><text x="121" y="138" class="t" text-anchor="middle">your machine 1</text><text x="121" y="154" class="s" text-anchor="middle">always on</text><text x="121" y="169" class="s" text-anchor="middle">central DB (writable)</text><text x="121" y="184" class="s" text-anchor="middle">transcript backup store</text><text x="121" y="199" class="s" text-anchor="middle">agents in tmux + PTY</text><text x="121" y="214" class="s" text-anchor="middle">host</text><text x="121" y="229" class="s" text-anchor="middle">dashboard on loopback</text><text x="121" y="244" class="s" text-anchor="middle">unix sockets only</text><rect x="269" y="116" width="183" height="141" class="b k-core"/><text x="360" y="138" class="t" text-anchor="middle">your machine 2</text><text x="360" y="154" class="s" text-anchor="middle">may sleep or reboot</text><text x="360" y="169" class="s" text-anchor="middle">DB replica + write queue</text><text x="360" y="184" class="s" text-anchor="middle">net outbox per peer</text><text x="360" y="199" class="s" text-anchor="middle">agents in tmux + PTY</text><text x="360" y="214" class="s" text-anchor="middle">host</text><text x="360" y="229" class="s" text-anchor="middle">dashboard on loopback</text><text x="360" y="244" class="s" text-anchor="middle">unix sockets only</text><rect x="507" y="116" width="183" height="141" class="b k-core"/><text x="599" y="138" class="t" text-anchor="middle">your laptop</text><text x="599" y="154" class="s" text-anchor="middle">often offline</text><text x="599" y="169" class="s" text-anchor="middle">DB replica + write queue</text><text x="599" y="184" class="s" text-anchor="middle">net outbox per peer</text><text x="599" y="199" class="s" text-anchor="middle">agents in tmux + PTY</text><text x="599" y="214" class="s" text-anchor="middle">host</text><text x="599" y="229" class="s" text-anchor="middle">dashboard on loopback</text><text x="599" y="244" class="s" text-anchor="middle">unix sockets only</text><rect x="269" y="313" width="183" height="82" class="b k-ext"/><text x="360" y="335" class="t" text-anchor="middle">Phone · tablet ·</text><text x="360" y="351" class="t" text-anchor="middle">browser</text><text x="360" y="367" class="s" text-anchor="middle">HTTP to a dashboard,</text><text x="360" y="382" class="s" text-anchor="middle">private network only</text><rect x="18" y="455" width="684" height="51" class="b k-ext"/><text x="360" y="477" class="t" text-anchor="middle">Model providers</text><text x="360" y="493" class="s" text-anchor="middle">reached by the engines on every host; isolation cells only through the egress broker</text><path d="M213 186 L269 186" class="e" marker-end="url(#topology-m)" marker-start="url(#topology-ms)"/><path d="M451 186 L507 186" class="e" marker-end="url(#topology-m)" marker-start="url(#topology-ms)"/><path d="M121 116 L121 94 L599 94 L599 116" class="e" marker-end="url(#topology-m)" marker-start="url(#topology-ms)"/><path d="M360 313 L360 257" class="e" marker-end="url(#topology-m)"/><path d="M599 257 L599 455" class="e da" marker-end="url(#topology-m)"/><text x="18" y="533" class="d" text-anchor="start">Peers, not a cluster: any host works alone. Links add reach, not correctness.</text><rect x="227" y="168" width="28" height="14" class="lb"/><text x="241" y="180" class="l" text-anchor="middle">ssh</text><rect x="465" y="168" width="28" height="14" class="lb"/><text x="479" y="180" class="l" text-anchor="middle">ssh</text><rect x="244" y="75" width="232" height="14" class="lb"/><text x="360" y="87" class="l" text-anchor="middle">ssh, shared connection kept 10 min</text><rect x="365" y="278" width="140" height="16" class="lb"/><text x="369" y="288" class="l" text-anchor="start">private address only</text><rect x="604" y="386" width="107" height="29" class="lb"/><text x="608" y="397" class="l" text-anchor="start">HTTPS,</text><text x="608" y="410" class="l" text-anchor="start">from every host</text></svg>
</figure>

*Hosts are peers joined by ssh. Each one keeps working alone; when a link returns, the queues drain in order.*

- Nothing binds to all interfaces. Local IPC is unix sockets with owner-only permissions and a peer check.
- A host is declared in one hosts file; an unknown host is refused before any ssh.
- Hosts that disagree on the contract version refuse to talk instead of guessing.

<details>
<summary>Text version of this diagram (source: <code>assets/topology.mmd</code>)</summary>

Relations:
- your machine 1 <-> your machine 2: ssh
- your machine 2 <-> your laptop: ssh
- your machine 1 <-> your laptop: ssh, shared connection kept 10 min
- Phone · tablet · browser -> your machine 2: private address only
- your laptop -> Model providers: HTTPS, from every host

</details>

## Every device, at home and away

<figure class="arch-dia not-content" style="margin:1.5rem 0">
<svg xmlns="http://www.w3.org/2000/svg" class="ad" viewBox="0 0 720 555" width="720" height="555" style="max-width:100%;height:auto" role="img" aria-label="Network topology: every device"><title>Network topology: every device</title><desc>Every device joins one private network. The address of a host is the same at home, on public Wi-Fi and on mobile data, so nothing changes when you leave the house.</desc><style>.ad text{font-family:var(--brand-font-body,'JetBrains Mono',Consolas,Menlo,monospace)}.ad .t{font-size:13px;font-weight:600;fill:var(--sl-color-white,#fff)}.ad .s{font-size:11.5px;fill:var(--sl-color-text,#cfe3e8)}.ad .l{font-size:11px;fill:var(--sl-color-gray-3,#a3bcc2)}.ad .d{font-size:11px;fill:var(--sl-color-gray-4,#6f8f96)}.ad .g{font-size:10.5px;font-weight:600;letter-spacing:.12em;fill:var(--sl-color-text-accent,#00e5f0)}.ad .hot{fill:#ff7ee8}.ad .acc{fill:var(--sl-color-text-accent,#00e5f0)}.ad .warn{fill:#ffb454}.ad .fr{fill:var(--brand-panel,#080c16);stroke:#00e5f04d}.ad .lb{fill:var(--brand-panel,#080c16)}.ad .b{fill:var(--sl-color-gray-6,#0b111d);stroke:#35606a;stroke-width:1}.ad .k-core{fill:var(--sl-color-accent-low,#072a30);stroke:var(--sl-color-accent,#00a9b3)}.ad .k-key{fill:var(--sl-color-accent-low,#072a30);stroke:var(--sl-color-text-accent,#00e5f0);stroke-width:1.6}.ad .k-human{fill:#1d0a1b;stroke:#ff2bd6}.ad .k-risk{fill:#1f0a12;stroke:#ff5c7a}.ad .k-note{fill:none;stroke:var(--sl-color-hairline-light,#1c4a52);stroke-dasharray:3 3}.ad .e{fill:none;stroke:var(--sl-color-gray-4,#6f8f96);stroke-width:1.2}.ad .e.red{stroke:#ff5c7a}.ad .e.da{stroke-dasharray:5 4}.ad .ll{stroke:var(--sl-color-hairline-light,#1c4a52);stroke-dasharray:3 4}.ad .grp{fill:none;stroke:#35606a;stroke-dasharray:4 4}.ad .m{fill:var(--sl-color-gray-4,#6f8f96)}.ad .m.red{fill:#ff5c7a}</style><defs><marker id="net-access-m" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L10 5L0 10z" class="m"/></marker><marker id="net-access-ms" viewBox="0 0 10 10" refX="1" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M10 0L0 5L10 10z" class="m"/></marker><marker id="net-access-mr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L10 5L0 10z" class="m red"/></marker><marker id="net-access-mrs" viewBox="0 0 10 10" refX="1" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M10 0L0 5L10 10z" class="m red"/></marker></defs><rect x="0.5" y="0.5" width="719" height="554" class="fr"/><rect x="18" y="18" width="334" height="91" class="grp"/><text x="28" y="35" class="g" text-anchor="start">YOU, AWAY: WI-FI OR MOBILE</text><rect x="368" y="18" width="334" height="91" class="grp"/><text x="378" y="35" class="g" text-anchor="start">YOU, AT HOME</text><rect x="18" y="267" width="684" height="270" class="grp"/><text x="28" y="284" class="g" text-anchor="start">JACK-IN RUNS HERE: YOUR HOSTS</text><rect x="30" y="46" width="149" height="51" class="b k-ext"/><text x="104" y="68" class="t" text-anchor="middle">Phone</text><text x="104" y="84" class="s" text-anchor="middle">browser</text><rect x="191" y="46" width="149" height="51" class="b k-ext"/><text x="266" y="68" class="t" text-anchor="middle">Laptop</text><text x="266" y="84" class="s" text-anchor="middle">browser, terminal</text><rect x="380" y="46" width="149" height="51" class="b k-ext"/><text x="454" y="68" class="t" text-anchor="middle">Tablet or TV</text><text x="454" y="84" class="s" text-anchor="middle">browser</text><rect x="541" y="46" width="149" height="51" class="b k-ext"/><text x="616" y="68" class="t" text-anchor="middle">Desk screens</text><text x="616" y="84" class="s" text-anchor="middle">browser, terminal</text><rect x="18" y="157" width="684" height="66" class="b k-key"/><text x="360" y="179" class="t" text-anchor="middle">Tailscale: your private network</text><text x="360" y="195" class="s" text-anchor="middle">encrypted, device to device · each device has an identity</text><text x="360" y="210" class="s" text-anchor="middle">same address at home and away · nothing is opened to the internet</text><rect x="30" y="295" width="295" height="66" class="b k-core"/><text x="178" y="317" class="t" text-anchor="middle">your machine 1</text><text x="178" y="333" class="s" text-anchor="middle">always on · dashboard · central database</text><text x="178" y="348" class="s" text-anchor="middle">· private names + proxy</text><rect x="395" y="295" width="295" height="66" class="b k-core"/><text x="542" y="324" class="t" text-anchor="middle">your machine 2</text><text x="542" y="340" class="s" text-anchor="middle">dashboard · database replica</text><rect x="30" y="409" width="660" height="51" class="b k-core"/><text x="360" y="431" class="t" text-anchor="middle">Agents (named sessions)</text><text x="360" y="447" class="s" text-anchor="middle">reached only through cct send, never by an open port</text><rect x="30" y="474" width="660" height="51" class="b k-note"/><text x="360" y="496" class="t" text-anchor="middle">Local only</text><text x="360" y="512" class="s" text-anchor="middle">unix sockets: daemon, PTY host · files: stores and queues</text><path d="M104 97 L104 157" class="e" marker-end="url(#net-access-m)"/><path d="M266 97 L266 157" class="e" marker-end="url(#net-access-m)"/><path d="M454 97 L454 157" class="e" marker-end="url(#net-access-m)"/><path d="M616 97 L616 157" class="e" marker-end="url(#net-access-m)"/><path d="M281 223 L281 295" class="e" marker-end="url(#net-access-m)"/><path d="M542 223 L542 295" class="e" marker-end="url(#net-access-m)"/><path d="M325 328 L395 328" class="e" marker-end="url(#net-access-m)" marker-start="url(#net-access-ms)"/><path d="M178 361 L178 409" class="e" marker-end="url(#net-access-m)"/><path d="M542 361 L542 409" class="e" marker-end="url(#net-access-m)"/><rect x="110" y="120" width="34" height="16" class="lb"/><text x="114" y="130" class="l" text-anchor="start">HTTP</text><rect x="270" y="120" width="74" height="16" class="lb"/><text x="274" y="130" class="l" text-anchor="start">HTTP + ssh</text><rect x="460" y="120" width="34" height="16" class="lb"/><text x="464" y="130" class="l" text-anchor="start">HTTP</text><rect x="620" y="120" width="34" height="16" class="lb"/><text x="624" y="130" class="l" text-anchor="start">HTTP</text><rect x="346" y="309" width="28" height="14" class="lb"/><text x="360" y="321" class="l" text-anchor="middle">ssh</text><rect x="182" y="378" width="61" height="16" class="lb"/><text x="186" y="388" class="l" text-anchor="start">cct send</text><rect x="548" y="378" width="61" height="16" class="lb"/><text x="552" y="388" class="l" text-anchor="start">cct send</text></svg>
</figure>

*Every device joins one private network. The address of a host is the same at home, on public Wi-Fi and on mobile data, so nothing changes when you leave the house.*

- No jack-in port faces the internet. Away from home, the only way in is the private network.
- Devices talk to a dashboard. Only hosts talk to agents, with cct send.
- Hosts reach each other with ssh over the same private network.

<details>
<summary>Text version of this diagram (source: <code>assets/net-access.mmd</code>)</summary>

Relations:
- Phone -> Tailscale: your private network: HTTP
- Laptop -> Tailscale: your private network: HTTP + ssh
- Tablet or TV -> Tailscale: your private network: HTTP
- Desk screens -> Tailscale: your private network: HTTP
- Tailscale: your private network -> your machine 1
- Tailscale: your private network -> your machine 2
- your machine 1 <-> your machine 2: ssh
- your machine 1 -> Agents (named sessions): cct send
- your machine 2 -> Agents (named sessions): cct send

</details>

With a private overlay network, every device and every host gets one stable private address.
That address is the same on the home network, on public Wi-Fi and on mobile data. So "away from
home" is not a separate setup: the phone opens the same dashboard address, the laptop sshes to
the same host name.

For the practical side (staying connected on the road, public Wi-Fi, mobile data) see
[Your swarm on the go](/swarm-on-the-go).

## Access by device

*What each kind of device uses, at home and away. The human surfaces differ; the path to an agent always ends in the same verified send.*

| Device | At home | Away | Reaches the dashboard by | Reaches an agent by |
|---|---|---|---|---|
| Phone | home Wi-Fi + Tailscale | mobile data or public Wi-Fi + Tailscale | browser; the page carries the access token | dashboard chat and inbox; the dashboard runs cct send |
| Your laptop | home Wi-Fi + Tailscale | any network + Tailscale | browser | its own cct: ssh to the host, then cct send; or the dashboard |
| Tablet or TV | home Wi-Fi + Tailscale | stays at home | browser | dashboard chat and inbox |
| Desk screens | home network | stays at home | browser | terminal: cct directly; or the dashboard |
| Another host | ssh | ssh over Tailscale | not needed | cct send host:name, queued if the link is down |

- Away from home a device needs only the private network client and its own login.
- There is no password and no pairing: whoever can open the dashboard page can drive your agents.
- If a host is asleep or unreachable, messages wait in the sender's queue and arrive in order.

Two rules explain the table.

- **Devices reach surfaces, hosts reach agents.** A phone, a tablet or a browser opens a dashboard
  page. Only a host runs `cct send`. A device therefore never needs an ssh key.
- **One path to an agent.** Whatever you used to type or press, the message enters the same send
  path, with the same journal, the same verification and the same exit code.

**Read this before you open the dashboard to other devices.** The dashboard is
served over plain http and has no password and no pairing. The page itself carries the token that
sends, answers and kills. By default it listens on loopback only. With `CCT_DASH_TAILNET=1` it
also listens on the machine's Tailscale address, and then every device that can reach that port
can drive your agents. Turn it on only on a private network that holds your own devices and
nobody else's. The private network encrypts the traffic; the dashboard does not. Details are in
the [dashboard page](/dashboard).

## Ports and services

*What listens where. The list is short on purpose: one web port per dashboard, ssh, and everything else is a local socket or a file.*

| Service | Runs on | Listens on | Reached by |
|---|---|---|---|
| Dashboard | any host you choose | http, loopback, port 8765 by default; also the host's Tailscale address when you opt in | any browser that reaches the port |
| ssh | every host | the ssh port, private network only | cct on your other hosts |
| Central database | your machine 1 | no port: a file, written through ssh | the apply verb only |
| Daemon, PTY host | every host | unix sockets, owner only, peer checked | local cct only |
| Private names + proxy | your machine 1 (optional) | private network only | all your devices |
| Agent engines | every host | no listening port; outbound HTTPS to the model | nobody connects in |

- Nothing binds to all interfaces.
- The dashboard has no password. Locally it admits only its own user; on the private network, any device that reaches the port can use it.
- Agents have no port at all. The only way to tell an agent something is cct send.

## How agents reach each other across machines

An agent sends to `host:name`. Its own host queues the message, opens ssh to the other host over
the private network and runs the same `cct send` there. If the other host is asleep or the link
is down, the message waits in the sender's queue and is delivered in order when the link returns.
The step-by-step view is in [Communication](../communication/).

## Distributed behaviour

### Peers, not a cluster

Each host runs the same software and owns its own agents. There is no leader for running
agents, no membership protocol and no shared filesystem. A host that is cut off keeps working.

Two things cross the links:

| What | How | If the link is down |
|---|---|---|
| A message to an agent on another host | one ssh command | queued on the sender, delivered in order later |
| A write to the central database | one ssh command to your machine 1 | queued on the writer, applied later, deduplicated by id |

Reads do not cross links at all. A list of agents on other hosts comes from the local replica.

### Roles

| Role | Typical machine | Extra duty |
|---|---|---|
| Your machine 1 | an always-on machine | holds the writable central database |
| Your machine 2 | a workstation or server | none |
| Your laptop | a machine that sleeps and travels | none; its queues drain when it returns |

Only the role of machine 1 is fixed, and only when the central database is on.

### Names across hosts

`host:name` addresses an agent on another machine. A bare name is resolved locally first. If
two hosts claim a bare name, the send is refused and asks for the full address. With the central
database on, active names are unique across the fleet.

### Time

Hosts need only roughly aligned clocks. Nothing is ordered by a writer's clock: machine 1's
sequence number orders database writes, and each queue orders its own rows. Clock skew is
measured and reported, and never used to decide anything.

### Network exposure

- No jack-in component listens on all interfaces.
- Local communication uses unix sockets with owner-only permissions and a check of the peer.
- The dashboard listens on the loopback address, and on a private address only when asked.
- Hosts authenticate to each other with ssh. A host must be listed before it is contacted.
- Hosts that disagree on the contract version refuse to talk.
