"""QCA-native state transport. No broker calls, implicit bootstrap, or secret storage.

Memory content is versioned remotely. Conditional manifest updates are the only
commit point; immutable chunks uploaded before a failed commit are harmless orphans.
All network failures and ambiguous writes fail closed. No mutation is retried.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

BASE_URL = "https://api.qoder.com/api/v1/cloud"
# QCA_API_BASE may point only at a local fake (tools/agent_local), so a token never leaves for another host.
LOCAL_BASES = ("http://127.0.0.1:", "http://host.docker.internal:")
MAX_CONTENT_BYTES = 90_000
GET_RETRY_DELAYS = (1.0, 3.0)  # three tries for a read; seen failing ~1 in a few hundred in the e2e
# A read can lag a committed write: on 25 Nov 03:30 ET the read-back after a release did not match it,
# though the store held the release. Only an older version than the one written is read again.
READ_LAG_DELAYS = (1.0, 2.0, 4.0, 8.0)
ID_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{1,127}$")
SECRET_KEY = re.compile(r'(?i)["\'](?:access_token|refresh_token|client_secret|secret_value|password)["\']\s*:')


class PersistenceError(RuntimeError):
    """Execution must stop; the authoritative state may not have been committed."""


class Conflict(PersistenceError):
    """Conditional write failed or the resource is archived; do not overwrite."""


def encode(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def digest(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def identifier(value: str, prefix: str) -> str:
    if not isinstance(value, str) or not value.startswith(prefix) or not ID_PATTERN.fullmatch(value):
        raise PersistenceError(f"invalid {prefix} identifier")
    return value


def public_content(content: str) -> None:
    if not isinstance(content, str) or not content or len(content.encode("utf-8")) >= MAX_CONTENT_BYTES:
        raise PersistenceError("memory content is empty or exceeds the 90 KB safety limit")
    reject_secrets(content)


def reject_secrets(content: str) -> None:
    if SECRET_KEY.search(content):
        raise PersistenceError("credential-shaped content cannot enter a Memory Store")
    secrets = [os.environ.get(key, "") for key in ("QODER_ACCESS_TOKEN", "QCA_STATE_API_TOKEN", "MOOMOO_TOKEN_JSON",
                                                       "SLACK_WEBHOOK_URL", "GH_TOKEN", "DASHBOARD_PUSH_TOKEN",
                                                       "SLACK_BOT_TOKEN")]
    inline = os.environ.get("MOOMOO_TOKEN_JSON", "")
    if inline:
        try:
            token = json.loads(inline).get("token", {})
            secrets.extend(token.get(key, "") for key in ("access_token", "refresh_token", "client_secret"))
        except (ValueError, TypeError, AttributeError):
            raise PersistenceError("malformed inline credential; refuse persistence") from None
    if any(secret and secret in content for secret in secrets):
        raise PersistenceError("secret detected in memory content")


@dataclass(frozen=True)
class Memory:
    id: str
    path: str
    content: str
    sha256: str
    version: int

    @classmethod
    def parse(cls, raw: dict) -> "Memory":
        try:
            content = raw["content"]
            result = cls(identifier(raw["id"], "mem_"), raw["path"], content,
                         raw["content_sha256"], raw["version"])
            if not isinstance(content, str) or digest(content) != result.sha256:
                raise PersistenceError("memory checksum mismatch")
            if type(result.version) is not int or result.version < 1:
                raise PersistenceError("invalid memory version")
            return result
        except (KeyError, TypeError) as exc:
            raise PersistenceError("invalid memory response") from None


class QcaApi:
    """Personal-workspace REST client; secrets never enter errors or return values."""

    def __init__(self, token: str | None = None, *, opener=None):
        self._token = token if token is not None else (
            os.environ.get("QCA_STATE_API_TOKEN") or os.environ.get("QODER_ACCESS_TOKEN", "")
        )
        if not self._token:
            raise PersistenceError("QCA_STATE_API_TOKEN or QODER_ACCESS_TOKEN must be supplied securely")
        self._opener = opener or urllib.request.urlopen
        self._base = os.environ.get("QCA_API_BASE") or BASE_URL
        if self._base != BASE_URL and not self._base.startswith(LOCAL_BASES):
            raise PersistenceError("QCA_API_BASE may only name a local test server")

    def request(self, method: str, path: str, body: dict | None = None) -> dict:
        if not path.startswith("/") or ".." in path or "#" in path:
            raise PersistenceError("invalid QCA API path")
        payload = encode(body).encode() if body is not None else None
        request = urllib.request.Request(
            self._base + path, data=payload, method=method,
            headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"},
        )
        # A read changes nothing, so a failed GET is retried; a write never is (its outcome is uncertain).
        delays = GET_RETRY_DELAYS if method == "GET" else ()
        for delay in (*delays, None):
            try:
                with self._opener(request, timeout=30) as response:
                    raw = response.read(2_000_001)
                if len(raw) > 2_000_000:
                    raise PersistenceError("oversized QCA response")
                result = json.loads(raw)
                if not isinstance(result, dict):
                    raise PersistenceError("invalid QCA response envelope")
                return result
            except urllib.error.HTTPError as exc:
                if exc.code == 409:
                    raise Conflict("QCA conditional write conflict or archived resource") from None
                raise PersistenceError(f"QCA HTTP {exc.code}; operation stopped") from None
            except (OSError, ValueError) as exc:
                if delay is None:
                    raise PersistenceError(f"QCA request failed or returned invalid JSON ({type(exc).__name__}); "
                                           "outcome may be uncertain") from None
                time.sleep(delay)
        raise AssertionError("unreachable")

    def pages(self, path: str, **filters):
        """Every item of a list endpoint. Some lists page by `next_page`; others, such as a
        store's memories, return no `next_page` and page by `last_id`, sent back as `after_id`."""
        cursor = {}
        seen = set()
        while True:
            query = {**filters, "limit": 100, **cursor}
            page = self.request("GET", path + "?" + urllib.parse.urlencode(query))
            if not isinstance(page.get("data"), list) or type(page.get("has_more")) is not bool:
                raise PersistenceError("invalid QCA pagination response")
            yield from page["data"]
            if not page["has_more"]:
                return
            cursor = {"page": page["next_page"]} if page.get("next_page") else {"after_id": page.get("last_id")}
            value = next(iter(cursor.values()))
            if not isinstance(value, str) or not value or value in seen:
                raise PersistenceError("missing or repeated QCA pagination cursor")
            seen.add(value)

    def create_store(self, name: str, *, purpose: str) -> str:
        response = self.request("POST", "/memory_stores", {
            "name": name, "metadata": {"purpose": purpose},
        })
        return identifier(response.get("id"), "memstore_")

    def update_grant(self, vault_id: str, credential_id: str, grant: dict) -> None:
        """Write-only credential rotation. Never return or log the response body."""
        vault_id = identifier(vault_id, "vault_")
        credential_id = identifier(credential_id, "vcred_")
        response = self.request("POST", f"/vaults/{vault_id}/credentials/{credential_id}", {
            "auth": {"type": "environment_variable", "secret_value": encode(grant)},
        })
        if (response.get("id") != credential_id or response.get("vault_id") != vault_id
                or response.get("auth", {}).get("type") != "environment_variable"):
            raise PersistenceError("Vault rotation acknowledgement is invalid; outcome uncertain")


class MemoryStore:
    def __init__(self, api: QcaApi, store_id: str):
        self.api = api
        self.id = identifier(store_id, "memstore_")
        self.path = f"/memory_stores/{self.id}/memories"

    def get(self, memory_id: str, min_version: int = 0) -> Memory:
        """The memory; while its version is older than min_version (a version this run wrote), read again."""
        memory_id = identifier(memory_id, "mem_")
        for delay in (*READ_LAG_DELAYS, None):
            memory = Memory.parse(self.api.request("GET", f"{self.path}/{memory_id}"))
            if memory.version >= min_version or delay is None:
                return memory
            time.sleep(delay)
        raise AssertionError("unreachable")

    def list(self):
        return self.api.pages(self.path)

    def create(self, path: str, content: str) -> Memory:
        public_content(content)
        if not path or path.startswith("/") or ".." in path.split("/") or "\\" in path:
            raise PersistenceError("invalid memory path")
        result = Memory.parse(self.api.request("POST", self.path, {"path": path, "content": content}))
        if result.content != content or result.path != path:
            raise PersistenceError("created memory differs from submitted content")
        verified = self.get(result.id)
        if verified != result:
            raise PersistenceError("memory read-back mismatch")
        return result

    def replace(self, previous: Memory, content: str) -> Memory:
        public_content(content)
        result = Memory.parse(self.api.request("POST", f"{self.path}/{previous.id}", {
            "content": content, "content_sha256": previous.sha256,
        }))
        if (result.id != previous.id or result.path != previous.path or result.content != content
                or result.version <= previous.version):
            raise PersistenceError("conditional update returned inconsistent metadata")
        verified = self.get(result.id, result.version)
        if verified != result:  # versions only: content never enters an error
            raise PersistenceError(f"conditional update read-back mismatch (wrote version {result.version}, "
                                   f"read {verified.version})")
        return result


def probe(api: QcaApi, store_id: str) -> dict:
    """Isolated synthetic write/CAS/read test; never reads a trading store's state.

    The caller must supply a dedicated acceptance store. No cleanup is automatic,
    so failed probes retain their evidence and cannot conceal an uncertain write.
    """
    import uuid

    store = MemoryStore(api, store_id)
    original = store.create(f"acceptance/{uuid.uuid4().hex}.json", encode({"probe": 1}))
    updated = store.replace(original, encode({"probe": 2}))
    try:
        store.replace(original, encode({"probe": 3}))
    except Conflict:
        pass
    else:
        raise PersistenceError("HARD GATE FAILED: server accepted a stale conditional write")
    if store.get(updated.id) != updated:
        raise PersistenceError("HARD GATE FAILED: rejected write changed stored content")
    return {"store_id": store.id, "memory_id": updated.id, "version": updated.version,
            "sha256": updated.sha256, "cas_conflict_verified": True}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list-stores", action="store_true")
    parser.add_argument("--probe-store", help="isolated acceptance store only")
    args = parser.parse_args()
    try:
        api = QcaApi()
        if args.list_stores:
            print(encode({"stores": [{"id": s["id"], "name": s["name"]}
                                     for s in api.pages("/memory_stores")]}))
        elif args.probe_store:
            print(encode(probe(api, args.probe_store)))
        else:
            parser.error("choose --list-stores or --probe-store")
        return 0
    except PersistenceError as exc:
        print(f"BLOCKED: {exc}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
