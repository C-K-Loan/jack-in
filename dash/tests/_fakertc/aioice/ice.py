"""Fake aioice.ice for test_calls.py: the real one returns every interface address; this stand-in returns a LAN one."""


def get_host_addresses(use_ipv4, use_ipv6):
    return ["192.0.2.9"]
