"""Encode and decode spans using the OTLP/HTTP JSON envelope.

The SDK encodes with `encode_spans`; the server decodes with `decode_otlp`. Because the server only needs this envelope,
any stock OpenTelemetry exporter configured for OTLP/HTTP **JSON** can feed it too.

Span dict shape (used everywhere in this package):
    {traceId, spanId, parentSpanId, name, kind, startMs, endMs, attributes, events, status: {code, message}}
"""
from __future__ import annotations

import json
from typing import Any

_KIND = {"internal": 1, "server": 2, "client": 3, "producer": 4, "consumer": 5}
_KIND_BY_NUM = ["internal", "internal", "server", "client", "producer", "consumer"]


def _enc_value(v: Any) -> dict:
    if isinstance(v, bool):
        return {"boolValue": v}
    if isinstance(v, int):
        return {"intValue": str(v)}
    if isinstance(v, float):
        return {"doubleValue": v}
    if isinstance(v, str):
        return {"stringValue": v}
    if isinstance(v, (list, tuple)):
        return {"arrayValue": {"values": [_enc_value(x) for x in v]}}
    return {"stringValue": json.dumps(v, default=str)}


def _enc_attrs(attrs: dict | None) -> list[dict]:
    return [{"key": k, "value": _enc_value(v)} for k, v in (attrs or {}).items() if v is not None]


def _nanos(ms: float | None) -> str:
    return str(int(round((ms or 0) * 1000)) * 1000)


def encode_spans(spans: list[dict], service_name: str = "agent") -> dict:
    """Prepare span records for an OTLP/HTTP JSON exporter.

    Args:
        spans: Plain SDK span records to encode.
        service_name: Service name attached to the resource.

    Returns:
        OTLP JSON request body containing the encoded spans.
    """
    out = []
    for s in spans:
        code = s["status"]["code"]
        enc = {
            "traceId": s["traceId"],
            "spanId": s["spanId"],
            "name": s["name"],
            "kind": _KIND.get(s.get("kind", "internal"), 1),
            "startTimeUnixNano": _nanos(s["startMs"]),
            "endTimeUnixNano": _nanos(s["endMs"]),
            "attributes": _enc_attrs(s.get("attributes")),
            "events": [{"timeUnixNano": _nanos(e["timeMs"]), "name": e["name"], "attributes": _enc_attrs(e.get("attributes"))}
                       for e in s.get("events", [])],
            "status": {"code": 2 if code == "error" else 1 if code == "ok" else 0, "message": s["status"].get("message", "")},
        }
        if s.get("parentSpanId"):
            enc["parentSpanId"] = s["parentSpanId"]
        out.append(enc)
    return {"resourceSpans": [{
        "resource": {"attributes": _enc_attrs({"service.name": service_name})},
        "scopeSpans": [{"scope": {"name": "playback"}, "spans": out}],
    }]}


def _dec_value(v: dict | None) -> Any:
    v = v or {}
    if "stringValue" in v:
        return v["stringValue"]
    if "intValue" in v:
        return int(v["intValue"])
    if "doubleValue" in v:
        return float(v["doubleValue"])
    if "boolValue" in v:
        return bool(v["boolValue"])
    if "arrayValue" in v:
        return [_dec_value(x) for x in (v["arrayValue"].get("values") or [])]
    if "kvlistValue" in v:
        return {kv["key"]: _dec_value(kv.get("value")) for kv in (v["kvlistValue"].get("values") or [])}
    return None


def _dec_attrs(items: list | None) -> dict:
    return {kv["key"]: _dec_value(kv.get("value")) for kv in (items or [])}


def _ms(nanos: Any) -> float:
    return int(nanos or 0) / 1e6


def _kind(k: Any) -> str:
    if isinstance(k, int):
        return _KIND_BY_NUM[k] if 0 <= k < len(_KIND_BY_NUM) else "internal"
    return str(k or "internal").replace("SPAN_KIND_", "").lower()


def _status(st: dict | None) -> dict:
    code = (st or {}).get("code")
    if code in (2, "STATUS_CODE_ERROR"):
        c = "error"
    elif code in (1, "STATUS_CODE_OK"):
        c = "ok"
    else:
        c = "unset"
    return {"code": c, "message": (st or {}).get("message", "") or ""}


def decode_otlp(body: dict | None) -> list[dict]:
    """Convert an OTLP request body to the SDK's flat span representation.

    Args:
        body: OTLP JSON request body from an exporter.

    Returns:
        Flat span records with resource attributes attached.
    """
    out: list[dict] = []
    for rs in (body or {}).get("resourceSpans") or []:
        resource = _dec_attrs((rs.get("resource") or {}).get("attributes"))
        for ss in rs.get("scopeSpans") or rs.get("instrumentationLibrarySpans") or []:
            for s in ss.get("spans") or []:
                out.append({
                    "traceId": s.get("traceId"),
                    "spanId": s.get("spanId"),
                    "parentSpanId": s.get("parentSpanId") or None,
                    "name": s.get("name", ""),
                    "kind": _kind(s.get("kind")),
                    "startMs": _ms(s.get("startTimeUnixNano")),
                    "endMs": _ms(s.get("endTimeUnixNano")),
                    "attributes": _dec_attrs(s.get("attributes")),
                    "events": [{"timeMs": _ms(e.get("timeUnixNano")), "name": e.get("name", ""), "attributes": _dec_attrs(e.get("attributes"))}
                               for e in s.get("events") or []],
                    "status": _status(s.get("status")),
                    "resource": resource,
                })
    return out
