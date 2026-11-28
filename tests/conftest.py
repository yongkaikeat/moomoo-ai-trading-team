"""Session-wide isolation from operator state on this machine.

`config.local.yaml` holds this operator's account ids and competition account label.
It is gitignored, so it exists on a laptop and does not exist in CI or on a fresh
checkout. A suite that reads it passes here and fails there (or, worse, silently
asserts against whatever account happens to be configured). Switch it off for every
test; `tests/test_config.py` turns it back on explicitly where the overlay is the
subject under test. The dashboard token is cleared for the same reason: cloud tests
inject a fake credential explicitly, and every other test must stay offline.
"""

from __future__ import annotations

import os
import socket
from tempfile import TemporaryDirectory

import pytest


OPERATOR_ENV = (
    "MOOMOO_CONFIG",
    "MOOMOO_CONFIG_LOCAL",
    "MOOMOO_ACC_ID",
    "MOOMOO_REHEARSAL_ACC_ID",
    "MOOMOO_TOKEN_JSON",
    "MOOMOO_TOKEN_FILE",
    "QODER_ACCESS_TOKEN",
    "QCA_STATE_API_TOKEN",
)


def _clear_operator_environment() -> None:
    """Discard inherited values without retaining or displaying credentials."""
    for name in OPERATOR_ENV:
        os.environ.pop(name, None)
    # Unset would enable the operator's default overlay again.
    os.environ["MOOMOO_CONFIG_LOCAL"] = ""


# Do this before test collection: settings.DEFAULT_PATH is captured at import time.
_clear_operator_environment()
_collection_home = TemporaryDirectory(prefix="moomoo-pytest-home-")
os.environ["HOME"] = _collection_home.name


def pytest_unconfigure(config):
    _collection_home.cleanup()


@pytest.fixture(autouse=True)
def _isolated_operator_environment(tmp_path):
    """Each test starts clean; its own monkeypatches can supply fake overrides."""
    _clear_operator_environment()
    import settings

    with pytest.MonkeyPatch.context() as isolation:
        home = tmp_path / "home"
        home.mkdir()
        isolation.setenv("HOME", str(home))
        settings.reset_cache()
        try:
            yield
        finally:
            settings.reset_cache()
            _clear_operator_environment()


@pytest.fixture(autouse=True)
def _no_external_network():
    """Allow the local OAuth callback test, but no real broker, OAuth or QCA calls."""
    getaddrinfo = socket.getaddrinfo
    connect = socket.socket.connect
    connect_ex = socket.socket.connect_ex

    def require_loopback(host):
        if host not in ("127.0.0.1", "::1", "localhost", b"127.0.0.1", b"::1", b"localhost"):
            raise AssertionError("external network is disabled in tests; inject a fake transport")

    def local_getaddrinfo(host, *args, **kwargs):
        require_loopback(host)
        return getaddrinfo(host, *args, **kwargs)

    def local_connect(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            require_loopback(address[0])
        return connect(sock, address)

    def local_connect_ex(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            require_loopback(address[0])
        return connect_ex(sock, address)

    # Keep this patch separate from the test's monkeypatch fixture so undoing a
    # test-specific fake cannot silently re-enable the network.
    with pytest.MonkeyPatch.context() as isolation:
        isolation.setattr(socket, "getaddrinfo", local_getaddrinfo)
        isolation.setattr(socket.socket, "connect", local_connect)
        isolation.setattr(socket.socket, "connect_ex", local_connect_ex)
        yield
