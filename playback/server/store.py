"""Tiny persistent store: everything lives in memory and is snapshotted to <data_dir>/db.json.

Saves are debounced (500 ms) and atomic (write to a temp file, then os.replace). Good for one node and tens of thousands
of spans. To outgrow it, implement the same small interface (upsert_spans, spans_of, trace_ids, db collections) on
SQLite/Postgres/ClickHouse.
"""
from __future__ import annotations

import json
import os
import sys
import threading


def _empty() -> dict:
    return {
        "spans": {},            # traceId -> {spanId -> span dict}
        "datasets": {},         # name -> {"versions": [{version, hash, createdAt, items: [...]}]}
        "experiments": [],      # experiment records (see evals/runner.py)
        "alerts": [],           # monitor alerts
        "suggestionState": {},  # suggestion id -> "approved" | "dismissed"
    }


class Store:
    """Persist server state while serializing concurrent mutations.

    Args:
        data_dir: Directory for the snapshot file, or None for memory-only state.
        data_lock: Optional lock shared with the application that mutates the store.
    """

    def __init__(self, data_dir: str | None, data_lock: "threading.RLock | None" = None):
        self.dir = data_dir
        self.file = os.path.join(data_dir, "db.json") if data_dir else None
        self.db = _empty()
        self._timer: threading.Timer | None = None
        self._lock = threading.Lock()                       # guards the save timer
        self.data_lock = data_lock or threading.RLock()     # held by whoever mutates self.db (the App's lock)
        if self.file and os.path.exists(self.file) and os.path.getsize(self.file) > 0:
            try:
                with open(self.file, encoding="utf-8") as f:
                    self.db = {**_empty(), **json.load(f)}
            except (OSError, ValueError) as e:
                print(f"[store] could not read {self.file}, starting empty: {e}", file=sys.stderr)

    def save(self) -> None:
        """Schedule a debounced snapshot so request handlers avoid disk latency."""
        if not self.file:
            return
        with self._lock:
            if self._timer is not None:
                return
            self._timer = threading.Timer(0.5, self._fire)
            self._timer.daemon = True
            self._timer.start()

    def _fire(self) -> None:
        with self._lock:
            self._timer = None
        self.save_now()

    def save_now(self) -> None:
        """Write one atomic snapshot after taking a consistent state copy."""
        if not self.file:
            return
        with self.data_lock:  # serialise a consistent snapshot; request handlers mutate db under the same lock
            text = json.dumps(self.db)
        os.makedirs(self.dir, exist_ok=True)
        tmp = self.file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, self.file)

    def upsert_spans(self, spans: list[dict]) -> set[str]:
        """Store spans and return trace ids that need their summaries refreshed.

        Args:
            spans: Span mappings grouped by their trace id and span id.

        Returns:
            The set of trace ids touched by this batch.
        """
        touched = set()
        for s in spans:
            self.db["spans"].setdefault(s["traceId"], {})[s["spanId"]] = s
            touched.add(s["traceId"])
        self.save()
        return touched

    def spans_of(self, trace_id: str) -> list[dict]:
        """Return the stored spans needed to rebuild one trace summary.

        Args:
            trace_id: Trace whose spans should be returned.

        Returns:
            Span mappings in their stored order.
        """
        return list(self.db["spans"].get(trace_id, {}).values())

    def trace_ids(self) -> list[str]:
        """List trace ids so startup can rebuild in-memory summaries.

        Returns:
            Every trace id present in the store.
        """
        return list(self.db["spans"].keys())

    def close(self) -> None:
        """Flush pending state before the server releases its resources."""
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
        self.save_now()
