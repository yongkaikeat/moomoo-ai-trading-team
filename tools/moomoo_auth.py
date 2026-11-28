"""Re-authorise the Moomoo MCP with `trade:write`, reusing the registered client.

The grant on disk reads `quote:read trade:read accid:*` — read access to trades, not
placement — so `sim_trade_input_order` is rejected server-side (verified in
`docs/MCP_CAPABILITIES.md`). This runs the same OAuth 2.1 authorization-code + PKCE (S256)
flow the MCP itself uses, asking for `trade:write` as well, and rewrites the token file the
broker already reads.

    python -m tools.moomoo_auth            # prints the URL, waits for the callback
    python -m tools.moomoo_auth --open     # same, and opens it in the default browser
    python -m tools.moomoo_auth --status   # is the broker connected? no browser, read-only

What it never does: print, log or store an access or refresh token anywhere except the
token file itself (mode 0600, outside the repository). The browser consent is yours to
approve; the only thing this tool decides is which scope to ask for.

`client_id`, `mcp_url` and `redirect_uri` are read from the existing token file, so the
machine keeps one registered client rather than accumulating consent screens. The
endpoints and the scope to request come from `moomoo.oauth` in config.yaml, which records
what the server's own metadata documents publish.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

# Fallbacks only: `moomoo.oauth` in config.yaml supplies these, transcribed from the
# server's published metadata. They stay so the tool still works against a checkout
# whose config predates that block.
AUTHORIZE_ENDPOINT = "https://webapi.moomoo.com/oauth2/authorize/confirm"
TOKEN_ENDPOINT = "https://webapi.moomoo.com/oauth2/token"
DEFAULT_SCOPE = "quote:read trade:read trade:write accid:*"
DEFAULT_TOKEN_FILE = "~/.qoder/moomoo-mcp/token.json"


def _oauth_metadata() -> dict:
    """The `moomoo.oauth` block from config.yaml, plus the MCP URL, or {} if unreadable."""
    try:
        import settings

        cfg = settings.get()
    except Exception:  # a broken config must not block the consent flow itself
        return {}
    block = dict(cfg.get("moomoo.oauth", {}) or {})
    block.setdefault("mcp_url", cfg.get("moomoo.mcp_url", ""))
    block.setdefault("token_file", cfg.get("moomoo.token_file", ""))
    return block


def _token_path(cli_value: str) -> Path:
    """The token file the broker reads: `--token-file`, then `MOOMOO_TOKEN_FILE`, then config.

    Same precedence as `broker.moomoo_mcp_client.token_file_path`. Without this the tool
    would write a grant to the default path while the broker read a configured one, and
    the failure would look like "the authorisation did not take".
    """
    chosen = (
        cli_value
        or os.environ.get("MOOMOO_TOKEN_FILE", "")
        or str(_oauth_metadata().get("token_file") or "")
        or DEFAULT_TOKEN_FILE
    )
    return Path(os.path.expanduser(chosen))


def _check_scope(scope: str, supported: list[str]) -> None:
    """Refuse to ask for a scope the server does not advertise.

    A server silently narrows an unknown scope rather than failing the consent, so an
    unasked-for typo would surface later as a refused tool call, not as a bad request.
    """
    if not supported:
        return
    unknown = [s for s in scope.split() if s not in supported]
    if unknown:
        raise SystemExit(f"! scope(s) {unknown} are not advertised by the server: {supported}")


def _expiry(token: dict) -> tuple[float, bool]:
    """(absolute expiry, whether the refresh skew has been reached), from `_obtained_at`."""
    obtained = float(token.get("_obtained_at") or 0)
    if not obtained:
        return 0.0, False
    expires_at = obtained + float(token.get("expires_in") or 3600)
    return expires_at, time.time() > expires_at - 60


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def pkce_pair() -> tuple[str, str]:
    """(verifier, challenge) per RFC 7636 §4.1-4.2: 43-128 chars, S256."""
    verifier = secrets.token_urlsafe(64)
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge


def authorize_url(
    *,
    endpoint: str,
    client_id: str,
    redirect_uri: str,
    scope: str,
    state: str,
    challenge: str,
    resource: str = "",
) -> str:
    """The URL the operator approves. `resource` is RFC 8707, required by MCP 2025-06-18."""
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": scope,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    if resource:
        params["resource"] = resource
    query = urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
    return f"{endpoint}?{query}"


def parse_callback(query: str) -> dict:
    """The query string the server sends back, refusing an error reply."""
    params = {k: v for k, v in urllib.parse.parse_qsl(query or "")}
    if params.get("error"):
        description = params.get("error_description") or "no description"
        raise SystemExit(f"! authorisation refused: {params['error']} ({description})")
    if not params.get("code"):
        raise SystemExit("! the callback carried no authorisation code")
    return params


def check_state(expected: str, seen: str) -> None:
    """A mismatched `state` is a redirect we did not start; refuse it."""
    if not secrets.compare_digest(expected, seen or ""):
        raise SystemExit("! state mismatch: this callback did not come from the URL this tool printed")


def exchange_code(
    *,
    code: str,
    verifier: str,
    client_id: str,
    redirect_uri: str,
    scope: str,
    resource: str,
    endpoint: str = TOKEN_ENDPOINT,
) -> dict:
    """Trade the code for a token. JSON first (what `_refresh` uses), form as a fallback."""
    body = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": client_id,
        "code_verifier": verifier,
        "scope": scope,
    }
    if resource:
        body["resource"] = resource
    attempts = (
        (json.dumps(body).encode(), "application/json"),
        (urllib.parse.urlencode(body).encode(), "application/x-www-form-urlencoded"),
    )
    failure = ""
    for payload, content_type in attempts:
        request = urllib.request.Request(
            endpoint,
            data=payload,
            headers={"Content-Type": content_type},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.loads(response.read().decode())
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            failure = f"HTTP {exc.code}: {detail}"
            if exc.code not in (400, 415):
                break
        except urllib.error.URLError as exc:
            raise SystemExit(f"! cannot reach the token endpoint: {exc.reason}") from None
    raise SystemExit(f"! token exchange failed ({failure or 'no reply'})")


def write_token(
    path: Path,
    *,
    client_id: str,
    mcp_url: str,
    redirect_uri: str,
    scope: str,
    token: dict,
) -> dict:
    """Rewrite the token file in the shape `broker/moomoo_mcp_client.py` reads, mode 0600."""
    if not token.get("access_token"):
        raise SystemExit("! the token endpoint returned no access token")
    stored = {
        "client_id": client_id,
        "mcp_url": mcp_url,
        "redirect_uri": redirect_uri,
        "scope": scope,
        "token": dict(token, _obtained_at=time.time()),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    # Create with 0600 rather than chmod after writing: an existing file keeps its old
    # mode through O_CREAT, and a token must never be readable by another local user,
    # not even for the microseconds between write and chmod.
    handle = os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8")
    with handle:
        handle.write(json.dumps(stored, indent=2))
    os.chmod(path, 0o600)
    return stored


def _serve_once(redirect_uri: str, timeout: float) -> dict:
    """Listen on loopback only, for exactly one callback, until the deadline."""
    parts = urllib.parse.urlparse(redirect_uri)
    host, port = (parts.hostname or "127.0.0.1"), (parts.port or 80)
    if host not in {"127.0.0.1", "localhost", "::1"}:
        # A redirect_uri read from the token file is not trusted input: binding a
        # non-loopback host would expose the callback port to the network. PKCE still
        # protects the code, but there is no reason to listen where nobody asked.
        raise SystemExit(
            f"! redirect_uri host {host!r} is not loopback: refusing to listen outside this machine"
        )
    wanted = parts.path or "/"

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server's spelling
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != wanted:
                self.send_error(404)
                return
            self.server.result = parsed.query  # type: ignore[attr-defined]
            body = (
                b"<html><body style='font:16px system-ui;margin:4rem'>"
                b"<h2>Authorised.</h2><p>You can close this tab and return to the terminal.</p>"
                b"</body></html>"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_: object) -> None:
            pass

    httpd = HTTPServer((host, port), Handler)
    httpd.result = ""  # type: ignore[attr-defined]
    httpd.timeout = 1
    deadline = time.time() + timeout
    try:
        while time.time() < deadline and not httpd.result:  # type: ignore[attr-defined]
            httpd.handle_request()
        return parse_callback(httpd.result)  # type: ignore[attr-defined]
    finally:
        httpd.server_close()


def status(path: Path, oauth: dict) -> int:
    """Is the broker connected? Endpoint, grant, token life, and the accounts it can see.

    Read-only and offline-safe apart from one `sim_trade_account_list`. It never prints a
    token: only the scope, the expiry and the account titles the grant resolves to.
    """
    if not path.exists():
        print(f"! no token file at {path}: run without --status to authorise", file=sys.stderr)
        return 2
    stored = json.loads(path.read_text(encoding="utf-8"))
    token = stored.get("token") or {}
    expires_at, stale = _expiry(token)

    print(f"endpoint        : {oauth.get('mcp_url') or stored.get('mcp_url')}")
    print(f"token endpoint  : {oauth.get('token_url') or TOKEN_ENDPOINT}")
    print(f"token file      : {path} (mode {0o600:o}, outside the repository)")
    if expires_at:
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(expires_at))
        print(f"token expires   : {when} ({'stale, will refresh' if stale else 'valid'})")
    else:
        print("token expires   : unknown (_obtained_at missing)")
    print(f"granted scope   : {stored.get('scope') or token.get('scope')}")
    print(f"refresh token   : {'present' if token.get('refresh_token') else 'ABSENT'}")

    import settings
    from broker.moomoo_mcp_client import MoomooMcpClient

    cfg = settings.get()
    client = MoomooMcpClient.from_config(cfg)
    print(f"venue           : {client.venue} (the only value this transport orders under)")
    try:
        rows = client.accounts()
    except Exception as exc:  # a refused call is the answer, not a crash
        print(f"\n! sim_trade_account_list failed: {type(exc).__name__}: {exc}")
        return 1

    want_id = str(cfg.get("moomoo.acc_id"))
    want_label = cfg.get("account.competition_account_label")
    print(f"\naccounts visible: {len(rows)} (configured moomoo.acc_id = {want_id})")
    seen: str | None = None
    for row in rows:
        acc_id = str(row.get("account_id"))
        label = str(row.get("account_title") or row.get("acc_name") or "")
        market = row.get("market") or row.get("market_id")
        mark = "  <- moomoo.acc_id" if acc_id == want_id else ""
        if acc_id == want_id:
            seen = label
        print(f"  {acc_id:>8}  market {market!s:<4} {label}{mark}")

    if seen is None:
        print(f"! moomoo.acc_id {want_id} is not in the list: every session is refused")
        return 1
    print(f"\nlabel at moomoo.acc_id : {seen!r}")
    print(f"competition label      : {want_label!r}")
    if seen == want_label:
        print("labels agree: A2 and K_not_competition are satisfied")
        return 0
    print("! labels differ: a plain run engages K_not_competition and latches the kill switch")
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Re-authorise the Moomoo MCP with trade:write.")
    parser.add_argument("--token-file", default="", help="default: MOOMOO_TOKEN_FILE, then moomoo.token_file")
    parser.add_argument("--scope", default="", help="default: moomoo.oauth.request_scope")
    parser.add_argument(
        "--client-id",
        default="",
        help="authorise as this registered client instead of the one in the token file "
        "(a client registered without trade:write caps the grant, however it is asked)",
    )
    parser.add_argument(
        "--authorize-url", default="", help="default: moomoo.oauth.authorize_url"
    )
    parser.add_argument("--timeout", type=float, default=300.0, help="seconds to wait for the callback")
    parser.add_argument("--open", action="store_true", help="open the URL in the default browser")
    parser.add_argument(
        "--status",
        action="store_true",
        help="report the connection and the accounts the grant sees, then exit (no consent)",
    )
    args = parser.parse_args(argv)

    oauth = _oauth_metadata()
    path = _token_path(args.token_file)
    if args.status:
        return status(path, oauth)
    if not path.exists():
        print(f"! no token file at {path}: register the MCP client first", file=sys.stderr)
        return 2
    existing = json.loads(path.read_text(encoding="utf-8"))
    client_id = str(args.client_id or existing.get("client_id") or "")
    mcp_url = str(existing.get("mcp_url") or oauth.get("mcp_url") or "")
    redirect_uri = str(existing.get("redirect_uri") or "")
    if not (client_id and redirect_uri):
        print("! the token file holds no client_id/redirect_uri to reuse", file=sys.stderr)
        return 2

    scope = args.scope or str(oauth.get("request_scope") or DEFAULT_SCOPE)
    authorize_endpoint = args.authorize_url or str(oauth.get("authorize_url") or AUTHORIZE_ENDPOINT)
    token_endpoint = str(oauth.get("token_url") or TOKEN_ENDPOINT)
    _check_scope(scope, oauth.get("scopes_supported") or [])

    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(24)
    url = authorize_url(
        endpoint=authorize_endpoint,
        client_id=client_id,
        redirect_uri=redirect_uri,
        scope=scope,
        state=state,
        challenge=challenge,
        resource=mcp_url,
    )

    print(f"scope requested : {scope}")
    print(f"was granted     : {existing.get('scope')}")
    print(f"listening       : {redirect_uri}  (timeout {args.timeout:.0f}s)")
    print(f"approve in a browser:\n\n{url}\n")
    if args.open:
        import webbrowser

        webbrowser.open(url)

    callback = _serve_once(redirect_uri, args.timeout)
    check_state(state, callback.get("state", ""))

    token = exchange_code(
        code=callback["code"],
        verifier=verifier,
        client_id=client_id,
        redirect_uri=redirect_uri,
        scope=scope,
        resource=mcp_url,
        endpoint=token_endpoint,
    )
    granted = str(token.get("scope") or scope)
    stored = write_token(
        path,
        client_id=client_id,
        mcp_url=mcp_url,
        redirect_uri=redirect_uri,
        scope=granted,
        token=token,
    )
    print(f"granted scope   : {granted}")
    print(f"token type      : {token.get('token_type', '?')}, expires in {token.get('expires_in', '?')}s")
    print(f"token file      : {path} (0600, {'written' if stored else 'unchanged'})")
    if "trade:write" not in granted:
        print("! the server did not include trade:write in the grant; orders will still be refused")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
