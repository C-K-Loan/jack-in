"""VPN: the pure web-vpn rules, the `ports=` setting, the one-cell rule, the 503 (no network)."""

import socket
import threading

import pytest

from cct import egressbroker as eb
from cct import orgs, vpnrules, vpnupstream
from cct.config import Config
from cct.errors import CctError

HOME = ["9.9.9.9"]
EXIT = ["1.1.1.1"]
KW = {"ports": [80, 443], "home_ips": HOME, "exit_ips": EXIT}


def _d(host, addrs, port=443, **over):
    return vpnrules.decide_vpn(host, port, addrs, **{**KW, **over})


def test_vpn_01_a_public_name_passes_and_returns_sorted_literals():
    assert _d("Example.com.", ["93.184.216.35", "93.184.216.34", "93.184.216.34"]) == (
        ["93.184.216.34", "93.184.216.35"],
        "",
    )
    assert _d("8.8.8.8", ["8.8.8.8"], port=80) == (["8.8.8.8"], "")  # a public literal
    assert _d("xn--bcher-kva.example", ["8.8.4.4"])[1] == ""  # punycode is plain ASCII


@pytest.mark.parametrize(
    "addr",
    [
        "10.1.2.3",
        "172.16.0.1",
        "192.168.50.84",
        "127.0.0.1",
        "169.254.169.254",
        "100.64.0.1",
        "100.90.0.5",  # tailnet
        "100.127.255.254",
        "10.64.0.1",  # Mullvad internal
        "0.0.0.0",  # noqa: S104 -- a test value, nothing binds it
        "224.0.0.1",
        "255.255.255.255",
        "240.0.0.1",
        "198.18.0.1",
        "192.0.0.8",
        "fd00::1",  # ULA
        "fe80::1",
        "::1",
        "2606:4700::1111",  # public v6: not carried
        "::ffff:10.0.0.1",  # v4-mapped private
        "::ffff:8.8.8.8",  # v4-mapped public: still refused
        "64:ff9b::a00:1",  # NAT64 wrapping 10.0.0.1
        "not-an-ip",
        "",
    ],
)
def test_vpn_02_every_non_public_or_odd_address_refuses(addr):
    got, why = _d("example.com", [addr])
    assert got == [] and why


@pytest.mark.parametrize(
    "host",
    [
        "localhost",
        "foo.localhost",
        "router",  # single label
        "nas.oldlan",
        "x.y.oldlan",
        "printer.local",
        "a.lan",
        "svc.internal",
        "x.home.arpa",
        "home.arpa",
        "host.tail1234.ts.net",
        "127.1",  # legacy IPv4 spelling
        "0x7f.1",
        "1.2.3",
        "example.123",
        "[::1]",
        "::1",
        "a..b.com",
        "-a.com",
        "a-.com",
        "exa mple.com",
        "ex_ample.com",
        "bücher.example",
        "a" * 64 + ".com",
        ("a" * 60 + ".") * 5 + "com",
        "",
        "   ",
    ],
)
def test_vpn_03_local_and_odd_names_refuse_even_with_public_answers(old_names, host):
    got, why = _d(host, ["8.8.8.8"])
    assert got == [] and why


def test_vpn_04_ports_are_a_whitelist_and_mail_ports_never_pass():
    assert _d("example.com", ["8.8.8.8"], port=80)[1] == ""
    for port in (22, 8080, 0, 65536, -1, 25, 465, 587):
        assert "not allowed" in _d("example.com", ["8.8.8.8"], port=port)[1]
    # a hand-edited row that lists a mail port still cannot open it
    assert _d("example.com", ["8.8.8.8"], port=25, ports=[25, 80])[0] == []
    assert _d("example.com", ["8.8.8.8"], port=587, ports=[587])[0] == []
    assert _d("example.com", ["8.8.8.8"], port=8080, ports=[8080, 80])[1] == ""
    assert _d("example.com", ["8.8.8.8"], port=True)[0] == []  # a bool is no port
    assert _d("example.com", ["8.8.8.8"], port="443")[0] == []  # type: ignore[arg-type]
    assert "none" in _d("example.com", ["8.8.8.8"], ports=[])[1]
    assert (
        vpnrules.clean_ports("80,443") == [] and vpnrules.clean_ports([True, "80", 0, 70000]) == []
    )
    assert vpnrules.clean_ports([443, 25, 80, 80, 587, 465]) == [80, 443]


def test_vpn_05_home_and_exit_ips_are_never_dialled_and_must_be_known():
    assert "home or VPN exit" in _d("example.com", ["9.9.9.9"])[1]
    assert "home or VPN exit" in _d("example.com", ["8.8.8.8", "1.1.1.1"])[1]
    assert "not known" in _d("example.com", ["8.8.8.8"], home_ips=[])[1]
    assert "not known" in _d("example.com", ["8.8.8.8"], exit_ips=())[1]
    assert "not known" in _d("example.com", ["8.8.8.8"], home_ips=[], exit_ips=[])[1]


def test_vpn_06_no_answer_or_one_bad_answer_refuses_the_whole_name():
    assert "does not resolve" in _d("example.com", [])[1]
    for mixed in (["8.8.8.8", "10.0.0.1"], ["10.0.0.1", "8.8.8.8"], ["8.8.8.8", "::1"]):
        got, why = _d("example.com", mixed)
        assert got == [] and why  # DNS rebinding: public AND private in one answer


def test_vpn_07_rebinding_is_caught_by_re_resolution_at_every_call():
    answers = iter([["8.8.8.8"], ["127.0.0.1"], ["8.8.8.8"]])
    seen = []

    def resolve(host):
        seen.append(host)
        return next(answers)

    ctx = {"ports": [443], "home_ips": HOME, "exit_ips": EXIT}
    assert vpnrules.vet("rebind.example.com", 443, resolve, **ctx) == (["8.8.8.8"], "")
    got, why = vpnrules.vet("rebind.example.com", 443, resolve, **ctx)  # now private
    assert got == [] and "not a public address" in why
    assert vpnrules.vet("rebind.example.com", 443, resolve, **ctx)[0] == ["8.8.8.8"]
    assert seen == ["rebind.example.com"] * 3  # asked every time, never cached


def test_vpn_08_a_failing_or_garbled_resolver_refuses():
    def boom(_host):
        raise OSError("servfail")

    ctx = {"ports": [443], "home_ips": HOME, "exit_ips": EXIT}
    got, why = vpnrules.vet("example.com", 443, boom, **ctx)
    assert got == [] and "OSError" in why
    assert vpnrules.vet("example.com", 443, lambda h: [None], **ctx)[0] == []
    assert vpnrules.vet("example.com", 443, lambda h: [], **ctx)[0] == []
    assert vpnrules.vet("localhost", 443, lambda h: ["8.8.8.8"], **ctx)[0] == []  # name first


# ---- the setting: ports=, the one-cell rule, human-only, the 503 -----------------------------


def _cfg(tmp_path):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    cfg = Config.from_env({"HOME": str(home), "PATH": "/usr/bin:/bin", "CCT_TEST_MODE": "1"})
    orgs.add_org_file(cfg, "acme")
    orgs.add_org_file(cfg, "beta")
    return cfg


def _human(monkeypatch, who=""):
    from cct import isolation

    monkeypatch.setattr(isolation, "_not_human", lambda _cfg: who)


def test_vpn_09_set_net_web_vpn_stores_ports_and_reads_them_back(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    _human(monkeypatch)
    assert eb.effective(cfg, "acme") == {"mode": "none", "allow": []}  # no ports key elsewhere
    eb.command(cfg, "set-net", ["acme", "web-vpn"], False)
    assert eb.effective(cfg, "acme") == {"mode": "web-vpn", "allow": [], "ports": [80, 443]}
    assert "web-vpn ports=80,443" in capsys.readouterr().out
    eb.command(cfg, "set-net", ["acme", "web-vpn", "ports=8080, 443,443"], False)
    assert eb.effective(cfg, "acme")["ports"] == [443, 8080]
    eb.command(cfg, "set-net", ["acme", "web-vpn"], False)  # a switch without ports= keeps them
    assert eb.effective(cfg, "acme")["ports"] == [443, 8080]
    eb.command(cfg, "set-net", ["acme", "web-vpn", "ports=80", "allow=127.0.0.1:18793"], False)
    assert eb.effective(cfg, "acme") == {
        "mode": "web-vpn",
        "allow": ["127.0.0.1:18793"],
        "ports": [80],
    }
    eb.command(cfg, "set-net", ["acme", "none"], False)
    assert "ports" not in eb.effective(cfg, "acme")
    eb.command(cfg, "net", [], False)
    assert "ports=" not in capsys.readouterr().out.split("acme")[-1].splitlines()[0]


@pytest.mark.parametrize(
    ("args", "msg"),
    [
        (["web-vpn", "ports=25"], "can never be added"),
        (["web-vpn", "ports=80,465"], "can never be added"),
        (["web-vpn", "ports=587,443"], "can never be added"),
        (["web-vpn", "ports="], "comma list"),
        (["web-vpn", "ports=80,x"], "comma list"),
        (["web-vpn", "ports=0"], "comma list"),
        (["web-vpn", "ports=65536"], "comma list"),
        (["web-vpn", "ports=80", "ports=443"], "each once"),
        (["web-vpn", "ports"], "each once"),
        (["web-vpn", "x=1"], "each once"),
        (["allowlist", "allow=a.io:443", "ports=80"], "web-vpn only"),
        (["full", "ports=80"], "web-vpn only"),
    ],
)
def test_vpn_10_bad_ports_and_options_are_refused(tmp_path, monkeypatch, args, msg):
    cfg = _cfg(tmp_path)
    _human(monkeypatch)
    with pytest.raises(CctError, match=msg):
        eb.command(cfg, "set-net", ["acme", *args], False)
    assert eb.effective(cfg, "acme")["mode"] == "none"  # nothing was stored


def test_vpn_11_a_stored_row_out_of_range_is_narrowed_on_read(tmp_path):
    from cct import settings

    cfg = _cfg(tmp_path)
    settings.set_value(
        cfg, "org", "acme", "net", {"mode": "web-vpn", "allow": [], "ports": [25, 80]}
    )
    assert eb.effective(cfg, "acme")["ports"] == [80]
    settings.set_value(cfg, "org", "acme", "net", {"mode": "web-vpn", "allow": [], "ports": "all"})
    assert eb.effective(cfg, "acme")["ports"] == []  # garbage opens nothing
    settings.set_value(cfg, "org", "acme", "net", {"mode": "web-vpn", "allow": []})
    assert eb.effective(cfg, "acme")["ports"] == [80, 443]  # absent: the default
    assert eb._fmt({"mode": "web-vpn", "allow": [], "ports": []}).endswith("ports=none")


def test_vpn_12_only_one_web_vpn_cell_at_a_time(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    _human(monkeypatch)
    eb.command(cfg, "set-net", ["acme", "web-vpn"], False, fleet="f1")
    eb.command(cfg, "set-net", ["acme", "web-vpn", "ports=80"], False, fleet="f1")  # itself: fine
    for org, fleet in (("acme", "f2"), ("beta", ""), ("beta", "f9")):
        with pytest.raises(CctError, match="already the web-vpn cell"):
            eb.command(cfg, "set-net", [org, "web-vpn"], False, fleet=fleet)
    eb.command(cfg, "set-net", ["beta", "allowlist", "allow=a.io:443"], False)  # other modes: free
    eb.command(cfg, "set-net", ["acme", "none"], False, fleet="f1")  # the first steps down
    eb.command(cfg, "set-net", ["beta", "web-vpn"], False)  # now the second may
    with pytest.raises(CctError, match=r"(fleet f1|org beta) is already"):
        eb.command(cfg, "set-net", ["acme", "web-vpn"], False, fleet="f1")


def test_vpn_13_web_vpn_and_a_widened_port_are_human_only(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    _human(monkeypatch, "under an agent")
    with pytest.raises(CctError, match="only the human may do that"):
        eb.command(cfg, "set-net", ["acme", "web-vpn"], False)  # no cell needed
    _human(monkeypatch)
    eb.command(cfg, "set-net", ["acme", "web-vpn", "ports=443"], False)
    _human(monkeypatch, "under an agent")
    with pytest.raises(CctError, match=r"adds port 80"):
        eb.command(cfg, "set-net", ["acme", "web-vpn", "ports=80,443"], False)
    assert eb.effective(cfg, "acme")["ports"] == [443]
    eb.command(cfg, "set-net", ["acme", "none"], False)  # narrowing out is free


def test_vpn_14_an_unconfined_or_unlearned_web_vpn_broker_refuses(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    _human(monkeypatch)
    eb.command(cfg, "set-net", ["acme", "web-vpn"], False)
    resolved, dialled = [], []
    path = str(tmp_path / "s" / "proxy.sock")
    srv = eb.Broker(
        path,
        cfg,
        "acme",
        resolve=lambda h, p: resolved.append(h) or ["8.8.8.8"],
        connect=lambda a, p: dialled.append(a) or socket.socket(),
        vpn=vpnupstream.Upstream(cfg, check=lambda: "broker not confined (x)"),
    )
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        for target in ("example.com:443", "8.8.8.8:443", "localhost:443"):
            c = socket.socket(socket.AF_UNIX)
            c.connect(path)
            c.sendall(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
            data = c.recv(4096)
            c.close()
            assert data.startswith(b"HTTP/1.1 503") and b"not confined" in data
    finally:
        srv.shutdown()
        srv.server_close()
    assert resolved == [] and dialled == []  # no lookup and no dial from the host, ever


assert eb.decide({"mode": "web-vpn"}, "a.io", 443, ["8.8.8.8"])[0] == []


def test_vpnrules_refuses_the_6to4_relay_range():
    assert "not a public address" in vpnrules.decide_vpn(
        "example.com", 443, ["192.88.99.1"], **KW)[1]  # fmt: skip


def test_vpr_too_many_answers_refuse_the_name():
    many = [f"93.184.216.{n}" for n in range(1, vpnrules.MAX_ANSWERS + 2)]
    assert _d("example.com", many[:-1])[0]
    assert _d("example.com", many) == (
        [],
        f"example.com: more than {vpnrules.MAX_ANSWERS} addresses",
    )


@pytest.mark.parametrize(
    "host",
    ["\u212a.example", "a.\u212a.example", "\uff41.example", "\u0130.example", "b\xfc.example"],
)
def test_vpr_nothing_folds_into_an_ascii_name(host):
    """U+212A lower-cases to `k`: a name is judged as it came, and only ASCII passes."""
    assert _d(host, ["93.184.216.34"]) == ([], f"{host}: not a plain DNS name")
    assert "not a plain" in vpnrules.target_why(host, 443, [443])
    assert vpnrules.plain_host(host) == ""
