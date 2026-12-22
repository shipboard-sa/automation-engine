"""
Purpose: Shared test setup: all circuits live, and no test may reach a network service.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: python -m pytest
"""
import errno
import socket

import pytest

from engine import arbiter

LIVE_PORTS = {3000, 8000, 8100, 8200}
_real_connect, _real_connect_ex = socket.socket.connect, socket.socket.connect_ex


def _blocked(sock, address) -> bool:
    if sock.family not in (socket.AF_INET, socket.AF_INET6):
        return False
    host, port = str(address[0]), address[1]
    loopback = host in ("localhost", "::1") or host.startswith("127.")
    return not loopback or port in LIVE_PORTS


def _guarded_connect(sock, address):
    if _blocked(sock, address):
        raise ConnectionRefusedError(errno.ECONNREFUSED, f"blocked in tests (tests/conftest.py): {address}")
    return _real_connect(sock, address)


def _guarded_connect_ex(sock, address):
    return errno.ECONNREFUSED if _blocked(sock, address) else _real_connect_ex(sock, address)


class _AllLive(dict):

    def get(self, key, default=None):
        return "live"


def pytest_configure(config):
    config.addinivalue_line("markers", "circuit_states: use the io_master `state:` values as written (D-107)")
    socket.socket.connect, socket.socket.connect_ex = _guarded_connect, _guarded_connect_ex


def pytest_unconfigure(config):
    socket.socket.connect, socket.socket.connect_ex = _real_connect, _real_connect_ex


@pytest.fixture(autouse=True)
def _all_circuits_live(request, monkeypatch):
    if request.node.get_closest_marker("circuit_states"):
        return
    real = arbiter.IoPolicy.from_io_master.__func__

    def all_live(cls, data, read_only_modules=None):
        p = real(cls, data, read_only_modules)
        p.state = _AllLive(p.state)
        return p

    monkeypatch.setattr(arbiter.IoPolicy, "from_io_master", classmethod(all_live))
