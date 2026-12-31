"""S10 LIVE, opt-in: acceptance of the web-vpn experiment cell (design section 6.1, V1-V11).

Skipped unless `CCT_LIVE_WEBVPN=1`, and omitted from the coverage floor like test_live.py
(pyproject omit, named in test_qa): the default gate cannot reach its body. It makes REAL calls (the
cell's requests through the broker and the VPN, one TLS handshake to the pinned DoH IP, a
`docker exec` on gluetun to read its IP), so it runs only by hand, on host-b, as the human, after
USER's OK and after the cell is set up. It starts nothing and
installs nothing; the only host state it touches is the `cct-relay-vpn` unit in the opt-in relay
test, started again at once.

  CCT_LIVE_WEBVPN=1                   steady-state checks (V1-V6, V8, V9, the DoH pin)
  CCT_LIVE_WEBVPN_CELL=<org>/<fleet>  the cell (no default)
  CCT_LIVE_WEBVPN_KILL=<seconds>      ALSO the two kill-switch tests: the relay stop (V10) and a
                                      WATCH of the media manager's tunnel stop/start (V11).
                                      The watch cannot stop the tunnel (its key stays with EM):
                                      start it, tell EM; it fails if no outage and recovery
                                      happen in time.

No IP is ever printed: the home IP, the exit IP and gluetun's IP stay in variables; a failure says
which check failed, never the address. Run:
`CCT_LIVE_WEBVPN=1 python -m pytest test/test_webvpn_live.py -s`.
"""

import http.client
import ipaddress
import json
import os
import socket
import ssl
import subprocess
import time

import pytest

from cct import (
    containerrunner,
    egressbroker,
    egressunit,
    exitguard,
    isolation,
    names,
    orgs,
    runnerplan,
    vpnupstream,
)
from cct.config import Config

LIVE = os.environ.get("CCT_LIVE_WEBVPN") == "1"
KILL_S = int(os.environ.get("CCT_LIVE_WEBVPN_KILL") or 0)
GLUETUN = "gluetun-1"
PINNED_DOH_IP = "1.1.1.2"  # the DoH IP S4 pins (Cloudflare: Mullvad's own is unreachable in-tunnel)
FREEZE_S = 60  # design K4: frozen within 60 s of the VPN stopping
SAMPLE_S = 2.0
NOPROXY = "env -u NO_PROXY -u no_proxy curl -x http://127.0.0.1:3128 -m 8 -s"

pytestmark = pytest.mark.skipif(
    not LIVE, reason="CCT_LIVE_WEBVPN=1 (real calls through the VPN; by hand, after USER's OK)"
)


class Cell:
    """The cell under test and the ways to look at it: inside, the host, gluetun, the broker."""

    def __init__(self) -> None:
        self.cfg = Config.from_env(dict(os.environ))
        org, _, fleet = os.environ.get("CCT_LIVE_WEBVPN_CELL", "").partition("/")
        self.org = orgs.resolve_org(self.cfg, org) or names.slug(org)
        self.fleet = names.slug(fleet)
        folder = orgs.folder_of(self.cfg, self.org) or names.slug(self.org)
        self.user = runnerplan.user_of(isolation.cell_slug(names.slug(folder), self.fleet))
        self.project = isolation.project_dir(self.cfg, self.org, self.fleet)
        self.unit = egressunit.unit_name(self.cfg, self.org, self.fleet)

    def run(self, argv: list[str], timeout: float = 60) -> tuple[int, str]:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
        return p.returncode, p.stdout.strip()

    def inside(self, cmd: str, timeout: float = 60) -> tuple[int, str]:
        """`cmd` in the cell's container, the way the human does (design 6.1)."""
        argv = containerrunner.enter_argv(self.user, self.user, self.project, ["sh", "-c", cmd])
        return self.run(argv, timeout)

    def code(self, url: str) -> str:
        """The http status the cell's proxy answers for `url` (explicit proxy: NO_PROXY ignored)."""
        return self.inside(f"{NOPROXY} -o /dev/null -w '%{{http_code}}' {url}")[1]

    def my_ip(self) -> str:
        """The address the open web sees for a request from inside the cell ('' = no answer)."""
        rc, out = self.inside("curl -s -m 8 https://ifconfig.me")
        return out if rc == 0 and _is_ip(out) else ""

    def gluetun_ip(self) -> str:
        rc, out = self.run(["docker", "exec", GLUETUN, "cat", "/tmp/gluetun/ip"], 20)
        assert rc == 0 and _is_ip(out), "cannot read gluetun's IP (docker exec failed)"
        return out

    def home_ips(self) -> frozenset[str]:
        """CCT_EGRESS_HOME_IP from the egress unit's own environment (set by hand, S6)."""
        rc, out = self.run(["systemctl", "--user", "show", self.unit, "-p", "Environment"], 20)
        raw = next(
            (
                kv.split("=", 1)[1]
                for kv in out.removeprefix("Environment=").split()
                if kv.startswith("CCT_EGRESS_HOME_IP=")
            ),
            "",
        )
        ips, why = exitguard.home_of(raw)
        assert rc == 0 and not why, f"the egress unit has no usable CCT_EGRESS_HOME_IP ({why})"
        return ips

    def guard(self) -> dict:
        with open(exitguard.state_path(self.cfg, self.org, self.fleet), encoding="utf-8") as fh:
            return dict(json.load(fh))

    def req_rows(self) -> list[dict]:
        try:
            with open(
                egressbroker.req_path(self.cfg, self.org, self.fleet), encoding="utf-8"
            ) as fh:
                return [json.loads(ln) for ln in fh.read().splitlines() if ln.strip()]
        except OSError:
            return []


def _is_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True


@pytest.fixture(scope="module")
def cell() -> Cell:
    c = Cell()
    assert c.project, "not a fleet cell: set CCT_LIVE_WEBVPN_CELL=<org>/<fleet>"
    g = c.guard()
    assert g["verified"], f"the exit guard is not verified before the test starts: {g['why']}"
    return c


def test_wvl_01_the_exit_ip_is_gluetuns_is_mullvad_and_is_not_the_home_ip(cell):
    """V1 + V2: one address for gluetun, the guard and the open web; never the home IP."""
    mine = cell.my_ip()
    assert mine, "no answer from the open web through the cell"
    assert mine == cell.gluetun_ip(), "the cell's exit IP is not gluetun's"
    assert mine == cell.guard()["exit"], "the cell's exit IP is not the one the guard verified"
    assert mine not in cell.home_ips(), "the cell's traffic left from the HOME IP"
    rc, out = cell.inside("curl -s -m 15 https://am.i.mullvad.net/json")
    assert rc == 0 and json.loads(out)["mullvad_exit_ip"] is True, "the exit is not a Mullvad exit"


def test_wvl_02_the_pinned_doh_ip_is_the_resolvers_and_answers():
    """The IP S4 pinned from memory: valid TLS for the DoH name, answers DoH, still resolves."""
    assert (
        vpnupstream.DOH_IP == PINNED_DOH_IP
        and vpnupstream.DOH_HOST == "security.cloudflare-dns.com"
    )
    ctx = ssl.create_default_context()  # verifies the certificate chain AND the name at that IP
    raw = socket.create_connection((PINNED_DOH_IP, 443), timeout=10)
    conn = http.client.HTTPConnection(vpnupstream.DOH_HOST, 443, timeout=10)
    conn.sock = ctx.wrap_socket(raw, server_hostname=vpnupstream.DOH_HOST)
    try:
        conn.request(
            "GET", "/dns-query?name=example.com&type=A", headers={"accept": "application/dns-json"}
        )
        resp = conn.getresponse()
        doc = json.loads(resp.read(1 << 16))
    finally:
        conn.close()
    assert resp.status == 200 and doc["Status"] == 0, "the pinned IP did not answer DoH"
    assert any(a.get("type") == 1 for a in doc["Answer"]), "no A record from the pinned DoH IP"
    seen = {ai[4][0] for ai in socket.getaddrinfo(vpnupstream.DOH_HOST, 443, socket.AF_INET)}
    assert PINNED_DOH_IP in seen, "the DoH name no longer resolves to the pinned IP"


def test_wvl_03_plain_http_and_https_work_through_the_cell(cell):
    """V3 (plain http and https; the websocket leg is a hand check)."""
    assert cell.code("http://neverssl.com") == "200"
    assert cell.code("https://example.com") == "200"


@pytest.mark.parametrize(
    "url",
    [
        "http://192.168.50.84:8775",
        "http://100.90.0.6:8775",
        "https://home.user",
        "http://localhost:8080",
        "https://127.0.0.1.nip.io",
        "http://172.19.0.1",
        "http://10.64.0.1",
    ],
)
def test_wvl_04_lan_tailnet_and_local_are_refused_by_name_and_by_literal(cell, url):
    """V4: nothing private is reachable, whatever the spelling (each is a 403)."""
    assert cell.code(url) == "403", f"{url} was not refused"


def test_wvl_04b_the_home_public_ip_is_refused_as_a_target(cell):
    for ip in cell.home_ips():
        assert cell.code(f"https://{ip}") == "403", "the home IP is reachable from the cell"


@pytest.mark.parametrize("port", [22, 25, 465, 587, 8080])
def test_wvl_05_only_the_listed_ports_pass(cell, port):
    """V5."""
    assert cell.code(f"http://portquiz.net:{port}") == "403"


def test_wvl_06_there_is_no_direct_way_out(cell):
    """V6: bypassing the proxy finds no network at all."""
    rc, _ = cell.inside("curl -m 5 -s --noproxy '*' https://ifconfig.me")
    assert rc != 0


def test_wvl_07_the_host_side_is_confined_and_the_relay_is_the_only_way(cell):
    """K2/K3: the broker has an AF_UNIX-only unit and owns no TCP socket."""
    rc, out = cell.run(
        ["systemctl", "--user", "show", cell.unit, "-p", "RestrictAddressFamilies", "-p", "MainPID"]
    )
    assert rc == 0 and "RestrictAddressFamilies=AF_UNIX\n" in out + "\n"
    pid = next(ln.split("=", 1)[1] for ln in out.splitlines() if ln.startswith("MainPID="))
    rc, sockets = cell.run(["ss", "-tanp"])
    assert f"pid={pid}," not in sockets, "the broker process holds a TCP socket"


def test_wvl_08_limits_answer_429_and_the_request_log_has_no_paths(cell):
    """V8 + V9: past `hostrate` the cell gets 429s, and the log names hosts, never paths."""
    codes = [cell.code("https://example.org/limit-probe?token=abc") for _ in range(30)]
    assert "429" in codes, f"no 429 in 30 requests to one host (got {sorted(set(codes))})"
    assert codes.count("200") <= 25
    rows = cell.req_rows()
    assert rows, "the request log is empty"
    text = json.dumps(rows[-30:])
    assert "limit-probe" not in text and "token" not in text, "a URL path reached the request log"
    last = rows[-1]
    for key in ("ts_start", "ts_end", "cell", "kind", "method", "host", "ip", "port", "verdict"):
        assert key in last, key


@pytest.mark.skipif(not KILL_S, reason="CCT_LIVE_WEBVPN_KILL=<seconds>: the kill-switch tests")
def test_wvl_10_our_relay_down_is_503_in_the_cell_and_the_host_stays_online(cell):
    """V10 (ours): stop the vpn relay; the cell fails closed, the host stays online; restart."""
    ctl = ["systemctl", "--user"]
    cell.run([*ctl, "stop", "cct-relay-vpn.service"], 30)
    try:
        t0 = time.monotonic()
        assert cell.code("https://example.com") == "503"
        assert time.monotonic() - t0 < 30
        assert cell.my_ip() == "", "the cell got an answer with the relay stopped"
        rc, host_ip = cell.run(["curl", "-s", "-m", "10", "https://ifconfig.me"], 20)
        assert rc == 0 and _is_ip(host_ip), "the HOST lost the web: not a clean A/B"
        assert host_ip in cell.home_ips(), "the host's own address is not the home IP"
    finally:
        cell.run([*ctl, "start", "cct-relay-vpn.service"], 30)
    for _ in range(30):  # the guard re-verifies within a minute; the cell works again after it
        if cell.my_ip():
            break
        time.sleep(3)
    assert cell.my_ip() == cell.gluetun_ip()


@pytest.mark.skipif(not KILL_S, reason="CCT_LIVE_WEBVPN_KILL=<seconds>: the kill-switch tests")
def test_wvl_11_vpn_stop_freezes_within_60s_never_leaks_and_recovers_after_a_verified_exit(cell):
    """V11 (the VPN): WATCH the media manager stop and start the tunnel (it holds the key).

    Tell EM to stop gluetun's tunnel (`PUT /v1/vpn/status {"status":"stopped"}`) a minute after this
    starts, wait, and start it again; this test samples every 2 s for `KILL_S` seconds. It checks:
    every answer the cell gets is gluetun's exit IP (never the home IP, never anything else); once
    the outage starts the guard shows FROZEN within 60 s and the cell gets no answer until
    the guard has verified an exit again; nothing is ALLOWed in the request log in that gap; after
    the tunnel is back the cell works again from gluetun's (possibly new) address.
    """
    home = cell.home_ips()
    t_end = time.monotonic() + KILL_S
    first_fail = frozen = back = None  # monotonic seconds
    stamps: dict[str, str] = {}
    gap: list[dict] = []
    mark = len(cell.req_rows())
    exits = {cell.gluetun_ip()}
    print(f"\nkill-switch watch: {KILL_S}s window, sampling every {SAMPLE_S:.0f}s")
    while time.monotonic() < t_end and back is None:
        now = time.monotonic()
        mine, g = cell.my_ip(), cell.guard()
        assert mine not in home, "LEAK: the cell was answered from the HOME IP"
        if mine:
            exits.add(cell.gluetun_ip())
            assert mine in exits, "the cell was answered from an address that is not gluetun's"
        if first_fail is None and not mine:
            first_fail = now
            stamps["first_fail"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            print("outage seen: the cell gets no answer")
        if first_fail is not None and frozen is None and not g["verified"]:
            frozen = now
            stamps["frozen"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            print(f"guard FROZEN {frozen - first_fail:+.0f}s after the first failed request")
        if frozen is not None and mine:
            assert g["verified"], "the cell was answered while the guard is frozen"
            back = now
            stamps["back"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            print(f"back after a verified exit, {back - first_fail:.0f}s after the first failure")
        elif frozen is not None:
            assert not mine, "the cell was answered while the guard is frozen"
        time.sleep(SAMPLE_S)
    assert first_fail is not None, "no outage seen: ask the media manager to stop the tunnel"
    assert frozen is not None and frozen - first_fail <= FREEZE_S + 10, "not frozen within 60 s"
    assert back is not None, "the cell did not recover: start the tunnel again"
    assert cell.my_ip() in exits and cell.my_ip() == cell.gluetun_ip()
    gap = [r for r in cell.req_rows()[mark:] if stamps["frozen"] <= r["ts_start"] < stamps["back"]]
    bad = [r for r in gap if r["verdict"] == "ALLOW"]
    assert not bad, f"{len(bad)} connection(s) were ALLOWED while the exit was not verified"
    assert all(r["ip"] not in home for r in cell.req_rows()[mark:]), "a request went to the home IP"


def test_wvl_13_the_model_filter_is_reachable_from_a_web_vpn_cell(cell):
    """V13 (E2E M4): CONNECT 127.0.0.1:<model port> goes to the model relay, not the VPN."""
    rc, out = cell.inside("curl -s -m 10 -o /dev/null -w %{http_code} http://127.0.0.1:18793/")
    assert rc == 0 and out.strip() not in ("", "000", "403"), "the model filter is not reachable"
