"""Vault isolation regressions use only fabricated accounts, grants and paths."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

import settings
from broker.moomoo_mcp_client import MoomooMcpClient, MoomooMcpError, token_file_path
from tests import helpers
from tools import moomoo_auth, qca_runs

ROOT = Path(__file__).resolve().parents[1]
CLEARED_ENV = (
    "MOOMOO_CONFIG",
    "MOOMOO_ACC_ID",
    "MOOMOO_REHEARSAL_ACC_ID",
    "MOOMOO_TOKEN_JSON",
    "MOOMOO_TOKEN_FILE",
    "QODER_ACCESS_TOKEN",
)


@pytest.mark.parametrize("contaminated", [False, True], ids=["clean", "fake-vault"])
def test_collection_bootstrap_discards_operator_inputs(tmp_path, contaminated):
    """A fresh interpreter catches import-time config capture, before fixtures exist."""
    operator_home = tmp_path / "operator-home"
    token_path = operator_home / ".qoder" / "moomoo-mcp" / "token.json"
    token_path.parent.mkdir(parents=True)
    token_path.write_text(
        json.dumps({"token": {"access_token": "dummy-inherited-file-token"}}), encoding="utf-8"
    )
    config_path = tmp_path / "operator-config.yaml"
    overlay_path = tmp_path / "operator-overlay.yaml"
    for path in (config_path, overlay_path):
        path.write_text("moomoo:\n  acc_id: dummy-inherited-account\n", encoding="utf-8")

    # Never copy the parent environment: even a failing child sees only fake values.
    env = {"HOME": str(operator_home), "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1"}
    if contaminated:
        env.update(
            MOOMOO_CONFIG=str(config_path),
            MOOMOO_CONFIG_LOCAL=str(overlay_path),
            MOOMOO_ACC_ID="dummy-vault-account",
            MOOMOO_REHEARSAL_ACC_ID="dummy-vault-rehearsal",
            MOOMOO_TOKEN_JSON=json.dumps({"token": {"access_token": "dummy-vault-inline"}}),
            MOOMOO_TOKEN_FILE=str(token_path),
            QODER_ACCESS_TOKEN="dummy-vault-qoder",
        )

    script = textwrap.dedent("""
        import os
        from pathlib import Path
        import runpy
        import sys

        protected = {os.path.abspath(path) for path in sys.argv[1:]}

        def forbid_operator_files(event, args):
            if event == "open" and isinstance(args[0], str):
                if os.path.abspath(args[0]) in protected:
                    raise AssertionError("an operator fixture must never be opened")

        sys.addaudithook(forbid_operator_files)
        bootstrap = runpy.run_path("tests/conftest.py")
        clean_names = (
            "MOOMOO_CONFIG", "MOOMOO_ACC_ID", "MOOMOO_REHEARSAL_ACC_ID",
            "MOOMOO_TOKEN_JSON", "MOOMOO_TOKEN_FILE", "QODER_ACCESS_TOKEN",
        )
        try:
            for name in clean_names:
                assert name not in os.environ, name
            assert os.environ["MOOMOO_CONFIG_LOCAL"] == ""

            import settings
            from tests import helpers
            from broker.moomoo_mcp_client import MoomooMcpClient, MoomooMcpError
            from tools import moomoo_auth

            assert settings.DEFAULT_PATH == "config.yaml"
            cfg = settings.load()
            assert cfg.get("moomoo.acc_id") == ""
            assert cfg.get("account.rehearsal_account_id") == ""
            cfg = helpers.cfg()
            assert cfg.get("moomoo.acc_id") == helpers.TEST_ACC_ID
            assert cfg.get("account.rehearsal_account_id") == helpers.TEST_ACC_ID
            token = moomoo_auth._token_path("")
            assert token.is_relative_to(Path.home())
            assert str(token) not in protected
            assert not token.exists()
            try:
                MoomooMcpClient.from_config(cfg)
            except MoomooMcpError as exc:
                assert "no Moomoo OAuth token" in str(exc)
            else:
                raise AssertionError("collection must not discover an operator grant")

            # Exercise two fixture lifecycles with a deliberately leaked dummy value
            # and cached config, without depending on test ordering in the outer suite.
            for index in range(2):
                test_dir = Path.home() / str(index)
                test_dir.mkdir()
                fixture = bootstrap["_isolated_operator_environment"].__wrapped__(test_dir)
                next(fixture)
                try:
                    for name in clean_names:
                        assert name not in os.environ, name
                    assert os.environ["MOOMOO_CONFIG_LOCAL"] == ""
                    assert settings.get().get("moomoo.acc_id") == ""
                    for name in clean_names:
                        os.environ[name] = "dummy-leaked-value"
                    os.environ["MOOMOO_CONFIG_LOCAL"] = "dummy-leaked-overlay.yaml"
                    settings.get().raw["moomoo"]["acc_id"] = "dummy-cached-account"
                finally:
                    try:
                        next(fixture)
                    except StopIteration:
                        pass
        finally:
            bootstrap["pytest_unconfigure"](None)
    """)
    result = subprocess.run(
        [sys.executable, "-c", script, str(token_path), str(config_path), str(overlay_path)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_ordinary_tests_start_without_credentials_or_operator_overrides(tmp_path):
    # Report names only, never an environment mapping or an inherited credential.
    remaining = [name for name in CLEARED_ENV if name in os.environ]
    assert remaining == []
    overlay_disabled = os.environ.get("MOOMOO_CONFIG_LOCAL") == ""
    assert overlay_disabled
    assert settings.DEFAULT_PATH == "config.yaml"
    assert Path.home() == tmp_path / "home"
    cfg = helpers.cfg()
    assert cfg.get("moomoo.acc_id") == helpers.TEST_ACC_ID
    assert cfg.get("account.rehearsal_account_id") == helpers.TEST_ACC_ID
    token = Path(token_file_path(cfg)).expanduser()
    assert token.is_relative_to(Path.home())
    assert not token.exists()
    with pytest.raises(MoomooMcpError, match="no Moomoo OAuth token"):
        MoomooMcpClient.from_config(cfg)
    assert qca_runs.fetch_runs("dummy-deployment").configured is False


def test_individual_tests_can_inject_dummy_accounts_overlay_and_tokens(tmp_path, monkeypatch):
    overlay = tmp_path / "dummy-overlay.yaml"
    overlay.write_text(
        "account:\n  competition_account_label: dummy-overlay-label\n", encoding="utf-8"
    )
    mounted = tmp_path / "dummy-token.json"
    mounted.write_text(
        json.dumps({"token": {"access_token": "dummy-file-token"}}), encoding="utf-8"
    )
    monkeypatch.setenv("MOOMOO_CONFIG_LOCAL", str(overlay))
    monkeypatch.setenv("MOOMOO_ACC_ID", "dummy-explicit-account")
    monkeypatch.setenv("MOOMOO_REHEARSAL_ACC_ID", "dummy-explicit-rehearsal")
    monkeypatch.setenv("MOOMOO_TOKEN_FILE", str(mounted))
    monkeypatch.setenv(
        "MOOMOO_TOKEN_JSON", json.dumps({"token": {"access_token": "dummy-inline-token"}})
    )
    cfg = helpers.cfg()
    assert cfg.get("moomoo.acc_id") == "dummy-explicit-account"
    assert cfg.get("account.rehearsal_account_id") == "dummy-explicit-rehearsal"
    assert cfg.get("account.competition_account_label") == "dummy-overlay-label"
    client = MoomooMcpClient.from_config(cfg)
    assert client.acc_id == "dummy-explicit-account"
    assert client.token_path == mounted
    assert moomoo_auth._token_path("") == mounted
    assert client._load_token()["token"]["access_token"] == "dummy-inline-token"

    monkeypatch.delenv("MOOMOO_TOKEN_JSON")
    client = MoomooMcpClient.from_config(cfg)
    assert client._load_token()["token"]["access_token"] == "dummy-file-token"


def test_configured_dummy_token_file_is_not_masked_by_isolation(tmp_path):
    mounted = tmp_path / "configured-dummy-token.json"
    mounted.write_text(
        json.dumps({"token": {"access_token": "dummy-configured-token"}}), encoding="utf-8"
    )
    cfg = helpers.cfg()
    cfg.raw["moomoo"]["token_file"] = str(mounted)
    client = MoomooMcpClient.from_config(cfg)
    assert client.token_path == mounted
    assert client._load_token()["token"]["access_token"] == "dummy-configured-token"


def test_network_guard_rejects_external_destinations_before_io(tmp_path):
    """Even if the guard regresses, the underlying transports here are inert fakes."""
    script = textwrap.dedent("""
        import runpy
        import socket
        import pytest

        bootstrap = runpy.run_path("tests/conftest.py")
        seen = []

        def fake_resolver(host, *args, **kwargs):
            seen.append("resolve")
            return []

        def fake_connect(sock, address):
            seen.append("connect")
            return 0

        try:
            with pytest.MonkeyPatch.context() as fake:
                fake.setattr(socket, "getaddrinfo", fake_resolver)
                fake.setattr(socket.socket, "connect", fake_connect)
                fake.setattr(socket.socket, "connect_ex", fake_connect)
                guard = bootstrap["_no_external_network"].__wrapped__()
                next(guard)
                try:
                    with socket.socket() as sock:
                        for operation in (
                            lambda: socket.getaddrinfo("broker.invalid", 443),
                            lambda: sock.connect(("192.0.2.1", 443)),
                            lambda: sock.connect_ex(("192.0.2.1", 443)),
                        ):
                            with pytest.raises(AssertionError, match="external network is disabled"):
                                operation()
                        assert seen == []
                        assert socket.getaddrinfo("127.0.0.1", 8765) == []
                        assert sock.connect(("127.0.0.1", 8765)) == 0
                        assert sock.connect_ex(("127.0.0.1", 8765)) == 0
                        assert seen == ["resolve", "connect", "connect"]
                finally:
                    try:
                        next(guard)
                    except StopIteration:
                        pass
        finally:
            bootstrap["pytest_unconfigure"](None)
    """)
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        env={"HOME": str(tmp_path), "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1"},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
