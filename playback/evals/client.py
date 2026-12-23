"""Call the Playback server REST API using only the Python standard library."""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from urllib.parse import quote


class ServerError(RuntimeError):
    """Report a failed request to the Playback server.

    Example:
        ```python
        from playback.evals import ServerError

        try:
            raise ServerError("server unavailable")
        except ServerError as error:
            print(error)
        ```
    """


class ServerClient:
    """Send JSON requests to the Playback server.

    Args:
        base_url: Server URL; defaults to PLAYBACK_INGEST_URL or localhost.
        api_key: Request key; defaults to PLAYBACK_API_KEY or the development key.

    Example:
        ```python
        from playback.evals import ServerClient

        client = ServerClient(base_url="http://localhost:4318", api_key="pb_dev")
        ```
    """

    def __init__(self, base_url: str | None = None, api_key: str | None = None):
        """Create a client using explicit values or the standard Playback defaults.

        Args:
            base_url: Server URL; defaults to PLAYBACK_INGEST_URL or localhost.
            api_key: Request key; defaults to PLAYBACK_API_KEY or the development key.
        """
        self.base = (base_url or os.environ.get("PLAYBACK_INGEST_URL") or "http://localhost:4318").rstrip("/")
        self.key = api_key or os.environ.get("PLAYBACK_API_KEY") or "pb_dev"

    def call(self, method: str, path: str, body=None):
        """Send one JSON request and decode its response.

        Args:
            method: HTTP method to send.
            path: API path relative to the configured server.
            body: Optional JSON-compatible request body.

        Returns:
            The decoded JSON response, or an empty dictionary for an empty body.

        Raises:
            ServerError: If the server cannot be reached or rejects the request.
        """
        data = None if body is None else json.dumps(body, default=str).encode()
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"content-type": "application/json", "x-playback-key": self.key})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                msg = json.loads(raw).get("error")
            except ValueError:
                msg = raw[:200]
            hint = ""
            if e.code == 401:
                hint = " (the server has auth on: set PLAYBACK_API_KEY or pass --key to the CLI)"
            raise ServerError(f"{method} {path} -> {e.code}: {msg}{hint}") from None
        except urllib.error.URLError as e:
            raise ServerError(f"cannot reach the playback server at {self.base} ({e.reason}). Is it running? Start it "
                              f"with `python -m playback.server`, or point PLAYBACK_INGEST_URL / --server at it.") from None
        return json.loads(raw) if raw else {}

    def get(self, path: str):
        """Fetch one API resource.

        Args:
            path: API path relative to the configured server.

        Returns:
            The decoded JSON response.
        """
        return self.call("GET", path)

    def post(self, path: str, body=None):
        """Create or submit a JSON resource.

        Args:
            path: API path relative to the configured server.
            body: Optional JSON-compatible request body.

        Returns:
            The decoded JSON response.
        """
        return self.call("POST", path, body if body is not None else {})

    def put(self, path: str, body):
        """Replace a JSON resource.

        Args:
            path: API path relative to the configured server.
            body: JSON-compatible replacement body.

        Returns:
            The decoded JSON response.
        """
        return self.call("PUT", path, body)

    # conveniences
    def dataset(self, name: str) -> dict:
        """Fetch a dataset by name.

        Args:
            name: Dataset name to retrieve.

        Returns:
            The dataset resource.
        """
        return self.get(f"/api/datasets/{quote(name, safe='')}")

    def put_dataset(self, name: str, items: list[dict]) -> dict:
        """Replace the items in a named dataset.

        Args:
            name: Dataset name to replace.
            items: Dataset items to store.

        Returns:
            The updated dataset resource.
        """
        return self.put(f"/api/datasets/{quote(name, safe='')}", {"items": items})

    def upsert_items(self, name: str, items: list[dict]) -> dict:
        """Insert or update items in a named dataset.

        Args:
            name: Dataset name to update.
            items: Dataset items to insert or replace.

        Returns:
            The updated dataset resource.
        """
        return self.post(f"/api/datasets/{quote(name, safe='')}/items", {"items": items})

    def fixtures(self, trace_id: str) -> list[dict]:
        """Fetch HTTP fixtures from a trace.

        Args:
            trace_id: Identifier of the trace to read.

        Returns:
            HTTP fixtures in the trace. Use recording() for tool fixtures too.
        """
        return self.get(f"/api/traces/{trace_id}/fixtures")["fixtures"]

    def recording(self, trace_id: str) -> tuple[list[dict], list[dict]]:
        """Fetch HTTP and recorded-tool fixtures from a trace.

        Args:
            trace_id: Identifier of the trace to read.

        Returns:
            A pair of HTTP fixtures and tool fixtures; older servers return no tool fixtures.
        """
        r = self.get(f"/api/traces/{trace_id}/fixtures")
        return r["fixtures"], r.get("toolFixtures") or []
