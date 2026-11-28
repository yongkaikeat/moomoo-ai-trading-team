"""The auth helper: PKCE math, URL shape, callback handling and the token file contract."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import stat
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from tools import moomoo_auth


def _challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_pkce_is_s256_and_two_calls_differ():
    verifier, challenge = moomoo_auth.pkce_pair()
    other, _ = moomoo_auth.pkce_pair()

    assert 43 <= len(verifier) <= 128
    assert set(verifier) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")
    assert challenge == _challenge(verifier)
    assert "=" not in challenge, "PKCE challenges are unpadded base64url"
    assert verifier != other


def test_the_authorisation_url_asks_for_the_declared_scope():
    url = moomoo_auth.authorize_url(
        endpoint=moomoo_auth.AUTHORIZE_ENDPOINT,
        client_id="abc",
        redirect_uri="http://127.0.0.1:8765/callback",
        scope=moomoo_auth.DEFAULT_SCOPE,
        state="st",
        challenge="ch",
        resource="https://mcp.moomoo.com/mcp",
    )

    assert url.startswith(moomoo_auth.AUTHORIZE_ENDPOINT + "?")
    assert "response_type=code" in url
    assert "code_challenge_method=S256" in url
    assert "trade%3Awrite" in url, "the scope separator must not break the URL"
    assert "state=st" in url
    assert "resource=https%3A%2F%2Fmcp.moomoo.com%2Fmcp" in url


def test_no_resource_parameter_when_there_is_no_mcp_url():
    url = moomoo_auth.authorize_url(
        endpoint="https://x/authorize",
        client_id="abc",
        redirect_uri="http://127.0.0.1:1/callback",
        scope="quote:read",
        state="s",
        challenge="c",
    )
    assert "resource=" not in url


def test_an_error_callback_is_refused_out_loud():
    with pytest.raises(SystemExit, match="access_denied"):
        moomoo_auth.parse_callback("error=access_denied&error_description=user%20refused")
    with pytest.raises(SystemExit, match="no authorisation code"):
        moomoo_auth.parse_callback("state=only")


def test_a_state_mismatch_is_refused():
    moomoo_auth.check_state("expected", "expected")
    with pytest.raises(SystemExit, match="state mismatch"):
        moomoo_auth.check_state("expected", "other")
    with pytest.raises(SystemExit, match="state mismatch"):
        moomoo_auth.check_state("expected", "")


def test_the_token_file_keeps_its_shape_and_its_mode(tmp_path):
    path = tmp_path / "token.json"
    stored = moomoo_auth.write_token(
        path,
        client_id="cid",
        mcp_url="https://mcp.moomoo.com/mcp",
        redirect_uri="http://127.0.0.1:8765/callback",
        scope="quote:read trade:write accid:*",
        token={"access_token": "a", "refresh_token": "r", "expires_in": 3600, "token_type": "Bearer"},
    )

    on_disk = json.loads(path.read_text())
    assert on_disk["client_id"] == "cid"
    assert on_disk["scope"] == "quote:read trade:write accid:*"
    assert on_disk["token"]["_obtained_at"] == pytest.approx(stored["token"]["_obtained_at"]), (
        "the broker decides expiry from _obtained_at + expires_in"
    )
    assert on_disk["token"]["refresh_token"] == "r"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_an_unadvertised_scope_is_refused_before_the_consent():
    """The server narrows an unknown scope silently, so the request is checked first."""
    moomoo_auth._check_scope("quote:read trade:write", ["quote:read", "trade:write"])
    moomoo_auth._check_scope("quote:read", [])
    with pytest.raises(SystemExit, match="not advertised"):
        moomoo_auth._check_scope("quote:read admin:all", ["quote:read", "trade:write"])


def test_expiry_is_derived_from_obtained_at():
    now = time.time()
    expires_at, stale = moomoo_auth._expiry({"_obtained_at": now, "expires_in": 3600})
    assert expires_at == pytest.approx(now + 3600)
    assert stale is False

    _later, stale = moomoo_auth._expiry({"_obtained_at": now - 7200, "expires_in": 3600})
    assert stale is True, "a token past expiry must be reported stale, not valid"
    assert moomoo_auth._expiry({}) == (0.0, False)


def test_status_refuses_a_missing_token_file_without_touching_the_network(tmp_path):
    assert moomoo_auth.status(tmp_path / "absent.json", {}) == 2


def test_a_grant_without_an_access_token_is_not_written(tmp_path):
    path = tmp_path / "token.json"
    with pytest.raises(SystemExit, match="no access token"):
        moomoo_auth.write_token(
            path,
            client_id="cid",
            mcp_url="https://mcp.moomoo.com/mcp",
            redirect_uri="http://127.0.0.1:8765/callback",
            scope="quote:read",
            token={"expires_in": 3600},
        )
    assert not path.exists()


def test_reauthorising_writes_where_the_broker_reads(tmp_path, monkeypatch):
    """A grant written to the built-in default while the broker reads a configured path
    looks exactly like "the authorisation did not take". Precedence must match the broker.
    """
    monkeypatch.setenv("MOOMOO_TOKEN_FILE", str(tmp_path / "configured.json"))
    assert moomoo_auth._token_path("") == tmp_path / "configured.json"
    assert moomoo_auth._token_path(str(tmp_path / "cli.json")) == tmp_path / "cli.json"


def test_the_callback_listener_refuses_a_non_loopback_host():
    """redirect_uri comes from a file, not from us; never bind it where the network can reach."""
    with pytest.raises(SystemExit, match="not loopback"):
        moomoo_auth._serve_once("http://192.168.1.10:8765/callback", timeout=0.1)


def test_the_loopback_accepts_exactly_one_callback():
    port = _free_port()
    redirect = f"http://127.0.0.1:{port}/callback"
    seen: dict = {}

    thread = threading.Thread(
        target=lambda: seen.update(moomoo_auth._serve_once(redirect, timeout=5)), daemon=True
    )
    thread.start()

    for _ in range(50):
        try:
            with urllib.request.urlopen(f"{redirect}?code=abc123&state=xyz", timeout=2) as reply:
                assert reply.status == 200
            break
        except (urllib.error.URLError, ConnectionError):
            time.sleep(0.1)
    else:  # pragma: no cover - only on a port that never came up
        pytest.fail("the loopback listener never accepted the callback")

    thread.join(5)
    assert seen == {"code": "abc123", "state": "xyz"}
    assert not Path(redirect).exists()
