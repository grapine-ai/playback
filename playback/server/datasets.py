"""Versioned datasets.

An item's `hash` covers {input, expected}; a version's hash covers every (id, hash). Changing any item's content creates a
new version; attaching metadata such as `traceId` (the link to recorded fixtures) updates the current version in place.
"""
from __future__ import annotations

import time

from ..hashing import hash_json


class DatasetError(ValueError):
    """Report invalid dataset content, such as duplicate normalized item ids."""

    status = 400


def _item_id(value) -> str:
    return f"item-{hash_json(value)[:8]}"


def normalize_item(raw: dict) -> dict:
    """Normalize dataset fields before hashing them for stable versions.

    Args:
        raw: An input mapping containing the item input and expected result.

    Returns:
        A normalized item with its deterministic content hash.
    """
    inp = raw.get("input")
    expected = raw.get("expected")
    out = {"id": raw.get("id") or _item_id(inp), "input": inp, "expected": expected,
           "hash": hash_json({"input": inp, "expected": expected})}
    for k in ("traceId", "tags", "source", "note", "recordError", "agent"):
        if raw.get(k) is not None:
            out[k] = raw[k]
    return out


def latest(ds: dict | None) -> dict | None:
    """Select the final entry in a dataset's versions list.

    Args:
        ds: A dataset mapping, or None when the dataset has not been created.

    Returns:
        The newest version, or None when no versions exist.
    """
    return ds["versions"][-1] if ds and ds.get("versions") else None


def put_dataset(store, name: str, raw_items: list[dict]) -> dict:
    """Replace dataset contents while preserving version identity for metadata-only edits.

    Args:
        store: The server store that owns dataset persistence.
        name: Dataset name to replace.
        raw_items: Items that make up the new dataset contents.

    Returns:
        The current version after the replacement.

    Raises:
        DatasetError: If two normalized items have the same id.
    """
    items = [normalize_item(r) for r in raw_items]
    seen = set()
    for i in items:
        if i["id"] in seen:
            raise DatasetError(f"duplicate item id: {i['id']}")
        seen.add(i["id"])
    ds = store.db["datasets"].setdefault(name, {"versions": []})
    cur = latest(ds)
    vhash = hash_json([[i["id"], i["hash"]] for i in items])[:12]
    if cur and cur["hash"] == vhash:
        cur["items"] = items
        store.save()
        return cur
    v = {"version": (cur["version"] if cur else 0) + 1, "hash": vhash, "createdAt": time.time() * 1000, "items": items}
    ds["versions"].append(v)
    store.save()
    return v


def upsert_items(store, name: str, raw_items: list[dict]) -> dict:
    """Merge item edits before deciding whether a dataset version changed.

    Args:
        store: The server store that owns dataset persistence.
        name: Dataset name to update.
        raw_items: Partial item mappings to insert or merge by id.

    Returns:
        The resulting dataset version.
    """
    cur = latest(store.db["datasets"].get(name))
    by_id = {i["id"]: dict(i) for i in (cur["items"] if cur else [])}
    for raw in raw_items:
        rid = raw.get("id")
        base = by_id.get(rid, {}) if rid else {}
        merged = {**base, **{k: v for k, v in raw.items() if v is not None or k == "expected"}}
        it = normalize_item(merged)
        by_id[it["id"]] = it
    return put_dataset(store, name, list(by_id.values()))


def remove_item(store, name: str, item_id: str) -> dict:
    """Remove one item from the latest version and record a new dataset version.

    Args:
        store: The server store that owns dataset persistence.
        name: Dataset name to update.
        item_id: Identifier of the item to remove.

    Returns:
        The latest version mapping returned by ``put_dataset``.

    Raises:
        DatasetError: If the dataset or item does not exist.
    """
    ds = store.db["datasets"].get(name)
    if not ds or not ds.get("versions"):
        raise DatasetError(f"dataset not found: {name}")
    cur = latest(ds)
    if not any(i["id"] == item_id for i in cur["items"]):
        raise DatasetError(f"item not found: {item_id}")
    return put_dataset(store, name, [dict(i) for i in cur["items"] if i["id"] != item_id])


def summarize_datasets(store) -> list[dict]:
    """Build dashboard rows with version, hash, item, and fixture counts.

    Args:
        store: The server store containing dataset versions.

    Returns:
        Dataset summary mappings for the API response.
    """
    out = []
    for name, ds in store.db["datasets"].items():
        v = latest(ds)
        out.append({"name": name, "versions": len(ds["versions"]), "version": v["version"], "hash": v["hash"],
                    "items": len(v["items"]), "withFixtures": sum(1 for i in v["items"] if i.get("traceId")),
                    "createdAt": v["createdAt"]})
    return out
