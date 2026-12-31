# Per-box, per-exe internet exception (Example Party App 3 in Cell_44)

**Goal:** one program (here "Example Party App 3") can reach the internet (phones join a room on rooms.example), in
**Cell_44 only**, for **that one file only** (full path + sha256, never a bare name: the cell picks names).
Everything else in that box and every other box stays network-off, and even
that exe cannot reach the LAN, the tailnet or loopback.

Three independent layers; each refuses what it does not expect, and the middle one is the only one boxd can open alone.

| layer | who writes it | what it says |
|---|---|---|
| Sandboxie | `Sandboxie.ini` (render step) | `AllowNetworkAccess=*,n` in every Cell box, plus `AllowNetworkAccess=The Example Party App 3.exe,y` in Cell_44 only |
| boxd | `config.json` (admin-write) | `network_exceptions`: the allowlist boxd checks and audits |
| Windows firewall | SYSTEM helper + `CellFirewall-netexc.json` (admin-write) | per-exe-path BLOCK outbound to private/tailnet/link-local/loopback instead of block-all |

**The excepted box must be locked and hold nothing else.** Sandboxie's line matches the image NAME, and Windows
Firewall rules exist only for paths boxd asked for. So a process that already runs in the excepted box can copy itself to
a new path under the excepted name: Sandboxie lets it out and no firewall rule stops it, LAN and tailnet included. No
layer here can close that; keeping other code out of the box does. Therefore:
- boxd refuses `install` into a box with an exception (`box_has_netexc`). Install the program first, add the exception after.
- Lock the box (the user approves its launcher entry) before the exception goes live, and never install, unpack or copy
  anything else into it. To change the program: take the exception out, reset or reinstall, pin the new file.

## 1. boxd `config.json`

```json
{"network_exceptions": [{"box": "Cell_44", "path": "D:\\CellApps\\<id>\\The Example Party App 3.exe", "sha256": "<64 lower-case hex>", "why": "approved: rooms on rooms.example"}]}
```

Validation (`plugins/sbie/sbienet.py`): at most 4 entries; `box` = `Cell_NN`; `path` = the full path as the BOX sees it
(under this cell's `apps_root`), its last part a file name ending in `.exe` (no wildcards, no `,` `:` `?` `"`); `sha256` = that
file's content, from the copy under the box root (`Get-FileHash D:\Sandbox\Cell_44\drive\D\CellApps\<id>\X.exe`, lower case);
`why` short printable text; no two entries with one file name in one box.
The old form (`"exe": "<name>"`) is refused. ONE bad entry refuses the whole
list: no exception at all, and boxd refuses to start (`box_config_open`, `config.json network_exceptions[i]: ...`).
boxd writes one audit line per exception at start (`note: network_exception`, box, path, sha256, why).

## 2. Sandboxie

Syntax: `AllowNetworkAccess=program.exe,y|n` (https://sandboxie-plus.com/wfpsupport/, section AllowNetworkAccess: "An
applicable `AllowNetworkAccess=...,y` choice or runtime exemption is the relevant way to avoid the blanket gate"; the
process-specific value wins over `*` for that program. Order of the two lines does not matter for the gate; the live
test below proves it). `python -m plugins.sbie.sbieiso render plugins\sbie\etc\Cell.ini.template --config C:\ProgramData\cct-box\boxd\config.json`
puts the `,y` line into THAT box only (the template has an `@NETEXC@` line, dropped for every other box).

`sbieiso` (the ini file, at boxd start) and `sbielive` (what the driver loaded, at start and before each install) refuse:
any `AllowNetworkAccess ...,y` line that is not an allowlisted pair of THAT box (a template-wide `y`, `*,y`, the right exe in
another box, another exe in Cell_44), a missing `*,n`, and a missing expected `,y` line.

## 3. Firewall

For an allowlisted (box, path) whose file still has the pinned sha256 (else `netexc_changed`, nothing starts) boxd's `launch` does NOT call `block`; it asks the helper for `internet_only` for both exe
paths (`D:\CellApps\<id>\...\X.exe` and the box copy `...\Cell_44\drive\D\CellApps\...`; same path rules as today).
The request is `{"id","box","exe","action":"internet_only"}`; the answer must echo the `action` (an old helper that
ignores it is refused, fail closed).

`CellFirewall-helper.ps1` accepts `internet_only` only for a (box, full path) pair in `CellFirewall-netexc.json` NEXT
TO the helper, written by an admin, same ACL as `CellFirewall-roots.json` (SYSTEM and Administrators Full, others Read and
Execute):

```json
[{"box": "Cell_44", "path": "D:\\CellApps\\<id>\\The Example Party App 3.exe"}]
```

The request's exe must be that path, or the same file under the box root (`<box_root>\Cell_44\drive\D\CellApps\...`). Any
other path with the same file name is refused. The old form (`"exe"`) makes the whole file invalid: no exception.

A missing or invalid file, or an unlisted pair, answers `netexc_not_allowlisted`: boxd's config alone cannot open the network.

**Interface for `New-CellFirewallRule.ps1` (the box host's admin has it; not in the repo): `-InternetOnly`** (a switch, same `-Box -ExePath`):
1. remove THIS exe path's existing block rules (in and out);
2. add BLOCK outbound, TCP and UDP, for this program, RemoteAddress
   `10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,100.64.0.0/10,169.254.0.0/16,127.0.0.0/8,LocalSubnet,fc00::/7,fe80::/10`;
3. keep the inbound block (loopback is not filtered by Windows Firewall anyway, and New-NetFirewallRule refuses `::1`: not listed);
4. **every rule `-Profile Any`** (both NICs are category Private; never rely on profile scoping);
5. idempotent (re-running replaces, never duplicates).
No explicit ALLOW rule: facts of the box host (2026-12-18): `DefaultOutboundAction` is NotConfigured on all three profiles, the
effective policy is BlockInbound, AllowOutbound.

A BLOCK rule always beats an ALLOW, so the private-range block is final for that exe. Removing an exception later: take the
pair out of config.json and the helper file, re-render, restart boxd; the next launch calls `block` again (block-all).

## Live test (the box host's admin, after the steps in the PR body)
1. In Cell_44 the app exe opens a room on rooms.example, a phone joins.
2. From the boxed exe a LAN target (192.0.2.84) and a tailnet address (100.x) are unreachable; so is 127.0.0.1.
3. Another exe in Cell_44 has no network at all (not even DNS).
4. The same exe name in another box (or another Cell_NN launch) has no network: the render and the helper file name Cell_44 only.
5. The same exe name at another path in Cell_44: `launch` asks for `block` and it has no network.
6. `install` into Cell_44 answers `box_has_netexc`.
7. `Sandboxie.ini` check: moving the `,y` line to another box makes boxd refuse to start (`box_config_open`).
