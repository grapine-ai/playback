"""Bucket production trace summaries into time series for dashboard sparklines."""
from __future__ import annotations

RANGES = {
    "24h": (86_400_000, 3_600_000),
    "7d": (604_800_000, 21_600_000),
    "30d": (2_592_000_000, 86_400_000),
}

_ALL_BUCKETS = 30
_ALL_MIN_BUCKET_MS = 60_000
_ALL_EMPTY_WINDOW_MS = 1_800_000


def _range_window(prod: list[dict], range_name: str, now_ms: float) -> tuple[float, float, float, int]:
    if range_name == "all":
        if not prod:
            return now_ms - _ALL_EMPTY_WINDOW_MS, now_ms, float(_ALL_MIN_BUCKET_MS), _ALL_BUCKETS
        from_ms = min(min(s["startMs"] for s in prod), now_ms)
        bucket_ms = max(_ALL_MIN_BUCKET_MS, (now_ms - from_ms) / _ALL_BUCKETS)
        return from_ms, now_ms, bucket_ms, _ALL_BUCKETS
    window, bucket_ms = RANGES[range_name]
    return now_ms - window, now_ms, bucket_ms, window // bucket_ms


def bucket_series(summaries: list[dict], range_name: str, now_ms: float) -> dict:
    """Bucket production traces into a fixed-shape time series for the overview page.

    Args:
        summaries: Trace summary mappings, including experiment and replayed traces.
        range_name: One of ``"24h"``, ``"7d"``, ``"30d"`` or ``"all"``.
        now_ms: Current epoch time in milliseconds used as the right edge.

    Returns:
        A mapping with ``fromMs``, ``toMs``, ``bucketMs`` and ``points`` where each point has
        ``t``, ``traces``, ``errorRate`` and ``costUsd``.

    Raises:
        ValueError: If ``range_name`` is not a supported range.

    Example:
        ```python
        from playback.server.series import bucket_series

        series = bucket_series([], "24h", 1_700_000_000_000)
        print(len(series["points"]))
        ```
    """
    if range_name not in RANGES and range_name != "all":
        raise ValueError(f"unknown range: {range_name}")
    prod = [s for s in summaries if not s.get("experiment") and not s.get("replayed")]
    from_ms, to_ms, bucket_ms, count = _range_window(prod, range_name, now_ms)
    buckets = [{"traces": 0, "errors": 0, "costUsd": 0.0} for _ in range(count)]
    for summary in prod:
        start_ms = summary["startMs"]
        if start_ms < from_ms or start_ms > to_ms:
            continue
        index = int((start_ms - from_ms) // bucket_ms)
        bucket = buckets[max(0, min(count - 1, index))]
        bucket["traces"] += 1
        if summary["status"] == "error":
            bucket["errors"] += 1
        bucket["costUsd"] += summary.get("costUsd", 0.0)
    points = [{"t": from_ms + index * bucket_ms, "traces": bucket["traces"],
               "errorRate": bucket["errors"] / bucket["traces"] if bucket["traces"] else 0,
               "costUsd": bucket["costUsd"]}
              for index, bucket in enumerate(buckets)]
    return {"fromMs": from_ms, "toMs": to_ms, "bucketMs": bucket_ms, "points": points}
