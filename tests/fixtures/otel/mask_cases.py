"""Per-record, per-field masking cases for the pc Hub collector replay (dotfiles-v2 #285, blocker 6).

Each case sends ONE OTLP request holding one or more records. A record has a unique `case.id`
attribute (the tag), so the sink record can be located whatever the scope name, resource or
metric name became. Every record is described by a normalized `spec` dict; the expected sink
record is derived from the same spec (secrets become the mask marker, nested attribute values
are flattened). The comparison is whole-record equality, so a vanished field, a vanished
control value, an overwritten attribute or a leaked secret each fail with a named field.

Policy drops are separate and counted: a drop case always carries a sibling record in the same
request that must reach the sink, so a drop is distinguishable from a failed request (non-200
status) and from a request that was lost altogether.

Secrets are assembled from pieces so secret scanners do not flag this file.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

MARKER = "[REDACTED-SECRET]"
# Attribute set by the collector's transform when a key mask would overwrite another attribute.
COLLISION_KEY = "pc_hub.mask_collision"
IDENT = "replay-user@example.invalid"
PLAIN = "ordinary-value-7731"
LOOKALIKE = "gh" + "p_short"

_NOT_TOKEN = r"(?:[^A-Za-z0-9_\-]|$)"


class Secrets:
    """Registry of the synthetic secrets of one variant, with the masking model derived from it."""

    def __init__(self, variant: str) -> None:
        self.variant = variant
        self.items: list[tuple[str, bool]] = []
        self._n = 0

    def _digest(self, tag: str) -> str:
        self._n += 1
        return hashlib.sha1(f"{self.variant}/{tag}/{self._n}".encode()).hexdigest()

    def make(self, kind: str, tag: str) -> str:
        h = self._digest(tag)
        consumes = False
        if kind == "gh":
            value = "gh" + "p_" + h[:36]
        elif kind == "aws":
            b32 = base64.b32encode(bytes.fromhex(h)).decode()
            value = "AK" + "IA" + b32[:16]
        elif kind == "npm":
            value = "np" + "m_" + h[:36]
            consumes = True
        elif kind == "jwt":
            value = "ey" + "J" + h[:20] + "." + "ey" + "J" + h[20:40] + "." + h[:12]
            consumes = True
        elif kind == "pem":
            head = "-----BEGIN " + "PRIVATE KEY-----"
            tail = "-----END " + "PRIVATE KEY-----"
            body = (h + "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC" * 4)[:128]
            value = f"{head}\n{body[:64]}\n{body[64:]}\n{tail}"
        else:
            raise ValueError(kind)
        self.items.append((value, consumes))
        return value

    def mask(self, text: str) -> str:
        for value, consumes in sorted(self.items, key=lambda i: -len(i[0])):
            if consumes:
                text = re.sub(re.escape(value) + _NOT_TOKEN, MARKER, text)
            else:
                text = text.replace(value, MARKER)
        return text

    def raws(self) -> list[str]:
        return [value for value, _ in self.items]


def probe(raw: str) -> str:
    """The distinctive line of a secret (the PEM body line) used for leak scanning."""
    return raw.splitlines()[1] if "\n" in raw else raw


def flatten(value: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    """OTTL flatten(resolveConflicts=true), observed on 0.166.0.

    Nested maps join with `.`. A list of scalars expands under its own key: the first element keeps
    the key and later elements get numeric suffixes (`k`, `k.0`, `k.1`), so no element is lost.
    """
    out: dict[str, Any] = {}
    for k, v in value.items():
        key = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict):
            out.update(flatten(v, key))
        elif isinstance(v, list) and v:
            out[key] = v[0]
            for i, item in enumerate(v[1:]):
                out[f"{key}.{i}"] = item
        else:
            out[key] = v
    return out


# ---- OTLP/JSON encoding of specs ---------------------------------------------------------------


def enc(value: Any) -> dict:
    if isinstance(value, bytes):
        return {"bytesValue": base64.b64encode(value).decode()}
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, str):
        return {"stringValue": value}
    if isinstance(value, dict):
        return {"kvlistValue": {"values": enc_attrs(value)}}
    if isinstance(value, list):
        return {"arrayValue": {"values": [enc(v) for v in value]}}
    raise TypeError(type(value))


def enc_attrs(attrs: dict[str, Any]) -> list[dict]:
    return [{"key": k, "value": enc(v)} for k, v in attrs.items()]


def dec(value: dict | None) -> Any:
    if not value:
        return ""
    if "stringValue" in value:
        return value["stringValue"]
    if "boolValue" in value:
        return value["boolValue"]
    if "bytesValue" in value:
        # Shown as text so a body the collector failed to decode reads as the raw token in a verdict.
        return {"bytes": base64.b64decode(value["bytesValue"]).decode("latin-1")}
    if "kvlistValue" in value:
        return dec_attrs(value["kvlistValue"].get("values", []))
    if "arrayValue" in value:
        return [dec(v) for v in value["arrayValue"].get("values", [])]
    return {"other": sorted(value)}


def dec_attrs(items: list[dict] | None) -> dict[str, Any]:
    return {kv["key"]: dec(kv.get("value")) for kv in items or []}


TRACE_ID = "5b8efff798038103d269b633813fc60c"
SPAN_ID = "eee19b7ec3c1b174"


def span_kv(rec: dict, now_ns: int) -> dict:
    item = rec["item"]
    out = {
        "traceId": TRACE_ID,
        "spanId": SPAN_ID,
        "name": item["name"],
        "kind": 1,
        "startTimeUnixNano": str(now_ns - 1_000_000),
        "endTimeUnixNano": str(now_ns),
        "attributes": enc_attrs(item["attrs"]),
        "events": [
            {
                "timeUnixNano": str(now_ns),
                "name": e["name"],
                "attributes": enc_attrs(e["attrs"]),
            }
            for e in item["events"]
        ],
        "links": [
            {
                "traceId": "0af7651916cd43dd8448eb211c80319c",
                "spanId": "b7ad6b7169203331",
                "traceState": lk["trace_state"],
                "attributes": enc_attrs(lk["attrs"]),
            }
            for lk in item["links"]
        ],
    }
    if item["trace_state"]:
        out["traceState"] = item["trace_state"]
    if item["status_message"]:
        out["status"] = {"code": 2, "message": item["status_message"]}
    return out


def scope_kv(rec: dict) -> dict:
    sc = rec["scope"]
    out = {"name": sc["name"], "attributes": enc_attrs(sc["attrs"])}
    if sc["version"]:
        out["version"] = sc["version"]
    return out


def res_kv(rec: dict) -> dict:
    return {"attributes": enc_attrs(rec["res"]["attrs"])}


def encode(signal: str, records: list[dict], now_ns: int) -> dict:
    """One OTLP/JSON request: each record becomes its own resource and scope block."""
    blocks = []
    for rec in records:
        block: dict[str, Any] = {"resource": res_kv(rec)}
        if rec["res"]["schema_url"]:
            block["schemaUrl"] = rec["res"]["schema_url"]
        scope_block: dict[str, Any] = {"scope": scope_kv(rec)}
        if rec["scope"]["schema_url"]:
            scope_block["schemaUrl"] = rec["scope"]["schema_url"]
        item = rec["item"]
        if signal == "traces":
            scope_block["spans"] = [span_kv(rec, now_ns)]
            block["scopeSpans"] = [scope_block]
        elif signal == "logs":
            lr: dict[str, Any] = {
                "timeUnixNano": str(now_ns),
                "severityNumber": 9,
                **({"body": enc(item["body"])} if item["body"] is not None else {}),
                "attributes": enc_attrs(item["attrs"]),
            }
            if item["severity_text"]:
                lr["severityText"] = item["severity_text"]
            if item["event_name"]:
                lr["eventName"] = item["event_name"]
            scope_block["logRecords"] = [lr]
            block["scopeLogs"] = [scope_block]
        else:
            metric = item["metric"]
            dp = item["dp"]
            point: dict[str, Any] = {
                "timeUnixNano": str(now_ns),
                "asInt": "1",
                "attributes": enc_attrs(dp["attrs"]),
            }
            if dp["exemplars"]:
                point["exemplars"] = [
                    {
                        "timeUnixNano": str(now_ns),
                        "asInt": "1",
                        "traceId": TRACE_ID,
                        "spanId": SPAN_ID,
                        "filteredAttributes": enc_attrs(ex),
                    }
                    for ex in dp["exemplars"]
                ]
            m: dict[str, Any] = {
                "name": metric["name"],
                "gauge": {"dataPoints": [point]},
            }
            if metric["description"]:
                m["description"] = metric["description"]
            if metric["unit"]:
                m["unit"] = metric["unit"]
            if metric["metadata"]:
                m["metadata"] = enc_attrs(metric["metadata"])
            scope_block["metrics"] = [m]
            block["scopeMetrics"] = [scope_block]
        blocks.append(block)
    key = {
        "traces": "resourceSpans",
        "logs": "resourceLogs",
        "metrics": "resourceMetrics",
    }
    return {key[signal]: blocks}


# ---- normalization of sink lines back into specs ------------------------------------------------


def sink_records(signal: str, lines: list[dict]) -> list[dict]:
    """Flatten every sink line into per-record specs in the same shape as the input specs."""
    out: list[dict] = []
    top = {
        "traces": "resourceSpans",
        "logs": "resourceLogs",
        "metrics": "resourceMetrics",
    }[signal]
    inner = {"traces": "scopeSpans", "logs": "scopeLogs", "metrics": "scopeMetrics"}[
        signal
    ]
    for line in lines:
        for rs in line.get(top, []):
            res = {
                "schema_url": rs.get("schemaUrl", ""),
                "attrs": dec_attrs(rs.get("resource", {}).get("attributes")),
            }
            for ss in rs.get(inner, []):
                sc = ss.get("scope", {})
                scope = {
                    "name": sc.get("name", ""),
                    "version": sc.get("version", ""),
                    "schema_url": ss.get("schemaUrl", ""),
                    "attrs": dec_attrs(sc.get("attributes")),
                }
                if signal == "traces":
                    for sp in ss.get("spans", []):
                        item = {
                            "name": sp.get("name", ""),
                            "trace_state": sp.get("traceState", ""),
                            "status_message": sp.get("status", {}).get("message", ""),
                            "attrs": dec_attrs(sp.get("attributes")),
                            "events": [
                                {
                                    "name": e.get("name", ""),
                                    "attrs": dec_attrs(e.get("attributes")),
                                }
                                for e in sp.get("events", [])
                            ],
                            "links": [
                                {
                                    "trace_state": lk.get("traceState", ""),
                                    "attrs": dec_attrs(lk.get("attributes")),
                                }
                                for lk in sp.get("links", [])
                            ],
                        }
                        out.append({"res": res, "scope": scope, "item": item})
                elif signal == "logs":
                    for lr in ss.get("logRecords", []):
                        item = {
                            "body": dec(lr.get("body")),
                            "severity_text": lr.get("severityText", ""),
                            "event_name": lr.get("eventName", ""),
                            "attrs": dec_attrs(lr.get("attributes")),
                        }
                        out.append({"res": res, "scope": scope, "item": item})
                else:
                    for m in ss.get("metrics", []):
                        if "gauge" not in m:
                            continue
                        for dp in m["gauge"].get("dataPoints", []):
                            item = {
                                "metric": {
                                    "name": m.get("name", ""),
                                    "description": m.get("description", ""),
                                    "unit": m.get("unit", ""),
                                    "metadata": dec_attrs(m.get("metadata")),
                                },
                                "dp": {
                                    "attrs": dec_attrs(dp.get("attributes")),
                                    "exemplars": [
                                        dec_attrs(e.get("filteredAttributes"))
                                        for e in dp.get("exemplars", [])
                                    ],
                                },
                            }
                            out.append({"res": res, "scope": scope, "item": item})
    return out


def tag_of(signal: str, rec: dict) -> str | None:
    attrs = rec["item"]["dp"]["attrs"] if signal == "metrics" else rec["item"]["attrs"]
    tag = attrs.get("case.id")
    return tag if isinstance(tag, str) else None


# ---- expected sink record from an input spec ---------------------------------------------------


def expected(signal: str, rec: dict, sec: Secrets) -> dict:
    """What the collector must store for `rec`: flattened attribute maps, every string masked."""

    def m(value: Any) -> Any:
        if isinstance(value, bytes):
            # A bytes log body is decoded as UTF-8 (invalid bytes become U+FFFD) and then masked.
            return sec.mask(value.decode("utf-8", errors="replace"))
        if isinstance(value, str):
            return sec.mask(value)
        if isinstance(value, list):
            return [m(v) for v in value]
        if isinstance(value, dict):
            return {sec.mask(k): m(v) for k, v in value.items()}
        return value

    def attrs(d: dict[str, Any]) -> dict[str, Any]:
        return {sec.mask(k): m(v) for k, v in flatten(d).items()}

    out = copy.deepcopy(rec)
    out["res"]["schema_url"] = m(rec["res"]["schema_url"])
    out["res"]["attrs"] = attrs(rec["res"]["attrs"])
    out["scope"]["name"] = m(rec["scope"]["name"])
    out["scope"]["version"] = m(rec["scope"]["version"])
    out["scope"]["schema_url"] = m(rec["scope"]["schema_url"])
    out["scope"]["attrs"] = attrs(rec["scope"]["attrs"])
    item = out["item"]
    if signal == "traces":
        for key in ("name", "trace_state", "status_message"):
            item[key] = m(item[key])
        item["attrs"] = attrs(rec["item"]["attrs"])
        item["events"] = [
            {"name": m(e["name"]), "attrs": attrs(e["attrs"])}
            for e in rec["item"]["events"]
        ]
    elif signal == "logs":
        for key in ("severity_text", "event_name"):
            item[key] = m(item[key])
        body = rec["item"]["body"]
        if isinstance(body, list):
            body = {"items": body}
        item["body"] = (
            attrs(body) if isinstance(body, dict) else m("" if body is None else body)
        )
        item["attrs"] = attrs(rec["item"]["attrs"])
    else:
        for key in ("name", "description", "unit"):
            item["metric"][key] = m(item["metric"][key])
        item["metric"]["metadata"] = attrs(rec["item"]["metric"]["metadata"])
        item["dp"]["attrs"] = attrs(rec["item"]["dp"]["attrs"])
        item["dp"]["exemplars"] = [attrs(e) for e in rec["item"]["dp"]["exemplars"]]
    return out


# ---- case catalogue ------------------------------------------------------------------------------

Rec = dict[str, Any]


def new(signal: str, tag: str) -> Rec:
    rec: Rec = {
        "res": {
            "schema_url": "",
            "attrs": {"service.name": "replay-harness", "user.email": IDENT},
        },
        # Varied scope names: a record is never found by a constant scope.
        "scope": {
            "name": f"replay-scope-{tag}",
            "version": "1.0.0",
            "schema_url": "",
            "attrs": {},
        },
    }
    control = {"case.id": tag, "plain": PLAIN, "lookalike": LOOKALIKE}
    if signal == "traces":
        rec["item"] = {
            "name": f"op-{tag}",
            "trace_state": "",
            "status_message": "",
            "attrs": control,
            "events": [],
            "links": [],
        }
    elif signal == "logs":
        rec["item"] = {
            "body": f"body-{tag}",
            "severity_text": "INFO",
            "event_name": "",
            "attrs": control,
        }
    else:
        rec["item"] = {
            "metric": {
                "name": f"replay.m.{tag}",
                "description": "",
                "unit": "",
                "metadata": {},
            },
            "dp": {"attrs": control, "exemplars": []},
        }
    return rec


def leaf(signal: str, rec: Rec) -> dict[str, Any]:
    return rec["item"]["dp"]["attrs"] if signal == "metrics" else rec["item"]["attrs"]


@dataclass
class Expectation:
    """One record the case sends and what must become of it."""

    signal: str
    tag: str
    spec: Rec
    policy: str = "mask"  # mask | drop
    override: Callable[[Rec], None] | None = None  # edits the derived expected record


@dataclass
class Case:
    cid: str
    signal: str
    records: list[Expectation] = field(default_factory=list)
    # Why the drop is expected (reported); only for cases with a drop record.
    reason: str = ""


Builder = Callable[[Rec, str, Callable[..., str]], None]


def sibling(signal: str, tag: str) -> Expectation:
    return Expectation(signal, f"{tag}-sibling", new(signal, f"{tag}-sibling"))


def key_pair(t: str, s: Callable[..., str]) -> dict[str, str]:
    """Two keys that each embed a different secret and mask to the same string."""
    first = f"k-{t}-{s()}"
    second = f"k-{t}-{s()}"
    return {first: "first", second: "second"}


def build_cases(variant: str) -> tuple[list[Case], Secrets]:
    sec = Secrets(variant)
    cases: list[Case] = []

    def field_case(signal: str, cid: str, edit: Builder) -> None:
        tag = f"{variant}-{cid}"

        def s(kind: str = "gh") -> str:
            return sec.make(kind, tag)

        rec = new(signal, tag)
        edit(rec, tag, s)
        cases.append(Case(cid, signal, [Expectation(signal, tag, rec)]))

    def edit_all(signal: str, entries: dict[str, Builder]) -> None:
        for cid, edit in entries.items():
            field_case(signal, f"{signal[0]}-{cid}", edit)

    # Shared Resource / InstrumentationScope fields, once per signal (each signal has its own
    # transform context, so each must be proven).
    def common(signal: str) -> dict[str, Builder]:
        def a(rec: Rec) -> dict[str, Any]:
            return leaf(signal, rec)

        return {
            "res-schema-url": lambda r, t, s: r["res"].update(
                schema_url=f"https://schemas.example.invalid/{t}/{s()}"
            ),
            "res-attr-value": lambda r, t, s: r["res"]["attrs"].update(
                {"token.res": f"pre-{t} {s()} post-{t}"}
            ),
            "res-attr-key": lambda r, t, s: r["res"]["attrs"].update(
                {f"k-{t}-{s()}": f"v-{t}"}
            ),
            "res-attr-nested": lambda r, t, s: r["res"]["attrs"].update(
                {"nested": {"inner": f"pre-{t} {s()} post-{t}"}}
            ),
            "scope-name": lambda r, t, s: r["scope"].update(name=f"scope-{t}-{s()}"),
            "scope-version": lambda r, t, s: r["scope"].update(
                version=f"1.0-{s('aws')}"
            ),
            "scope-schema-url": lambda r, t, s: r["scope"].update(
                schema_url=f"https://schemas.example.invalid/{t}/{s()}"
            ),
            "scope-attr-value": lambda r, t, s: r["scope"]["attrs"].update(
                {"token.scope": f"pre-{t} {s()} post-{t}"}
            ),
            "scope-attr-key": lambda r, t, s: r["scope"]["attrs"].update(
                {f"k-{t}-{s()}": f"v-{t}"}
            ),
            "leaf-attr-value": lambda r, t, s: a(r).update(
                {"token": f"pre-{t} {s()} post-{t}"}
            ),
            "leaf-attr-nested": lambda r, t, s: a(r).update(
                {
                    "nested": {
                        "inner": f"pre-{t} {s()} post-{t}",
                        "aws": f"key {s('aws')} end",
                    }
                }
            ),
            "leaf-attr-list": lambda r, t, s: a(r).update(
                {"listed": [f"keep-{t}", f"pre-{t} {s()} post-{t}"]}
            ),
            "leaf-attr-key": lambda r, t, s: a(r).update({f"k-{t}-{s()}": f"v-{t}"}),
            "leaf-attr-reserved-key": lambda r, t, s: a(r).update(
                {"redaction.masked.keys": f"pre-{t} {s()} post-{t}"}
            ),
            "leaf-attr-jwt-comma": lambda r, t, s: a(r).update(
                {"auth": f"(auth {s('jwt')})"}
            ),
        }

    for signal in ("traces", "logs", "metrics"):
        edit_all(signal, common(signal))

    # -- traces
    def span(r: Rec) -> dict[str, Any]:
        return r["item"]

    edit_all(
        "traces",
        {
            "name": lambda r, t, s: span(r).update(name=f"op-{t} {s()} {s('aws')} end"),
            "trace-state": lambda r, t, s: span(r).update(
                trace_state=f"ctl={t},vendor={s()}"
            ),
            "status-message": lambda r, t, s: span(r).update(
                status_message=f"failed {s()} (npm {s('npm')}), retry"
            ),
            "event-name": lambda r, t, s: span(r)["events"].append(
                {"name": f"ev-{t} {s()}", "attrs": {"ctl": f"v-{t}"}}
            ),
            "event-attr-value": lambda r, t, s: span(r)["events"].append(
                {"name": f"ev-{t}", "attrs": {"token.event": f"pre-{t} {s()} post-{t}"}}
            ),
            "event-attr-key": lambda r, t, s: span(r)["events"].append(
                {"name": f"ev-{t}", "attrs": {f"k-{t}-{s()}": f"v-{t}"}}
            ),
            "event-attr-nested": lambda r, t, s: span(r)["events"].append(
                {"name": f"ev-{t}", "attrs": {"nested": {"inner": f"{t} {s()}"}}}
            ),
        },
    )

    # -- logs
    def logitem(r: Rec) -> dict[str, Any]:
        return r["item"]

    def absent_body(r: Rec, t: str, s: Callable[..., str]) -> None:
        logitem(r)["body"] = None
        logitem(r)["attrs"]["tok"] = f"pre-{t} {s()}"

    edit_all(
        "logs",
        {
            "body-string": lambda r, t, s: logitem(r).update(
                body=f"tool output {s()} {PLAIN} ctl-{t}"
            ),
            "body-bytes": lambda r, t, s: logitem(r).update(
                body=f"pre-{t} {s()} post-{t}".encode()
            ),
            "body-bytes-binary": lambda r, t, s: logitem(r).update(
                body=b"\xff\xfe" + t.encode() + b" " + s().encode() + b"\x80\x81"
            ),
            # No body at all: the bytes elimination must leave a missing body alone (it is stored as is).
            "body-absent": absent_body,
            "body-pem": lambda r, t, s: logitem(r).update(
                body=f"pre-{t}\n{s('pem')}\npost-{t}"
            ),
            "body-map": lambda r, t, s: logitem(r).update(
                body={"tool.args": f"pre-{t} {s()} post-{t}", "ctl": f"c-{t}"}
            ),
            "body-map-key": lambda r, t, s: logitem(r).update(
                body={f"k-{t}-{s()}": f"v-{t}"}
            ),
            "body-list": lambda r, t, s: logitem(r).update(
                body=["argv", f"pre-{t} {s()} post-{t}"]
            ),
            "severity-text": lambda r, t, s: logitem(r).update(
                severity_text=f"WARN-{t}-{s()}"
            ),
            "event-name": lambda r, t, s: logitem(r).update(
                event_name=f"evt.{t}.{s()}"
            ),
        },
    )

    # -- metrics
    def mt(r: Rec) -> dict[str, Any]:
        return r["item"]["metric"]

    def dp(r: Rec) -> dict[str, Any]:
        return r["item"]["dp"]

    edit_all(
        "metrics",
        {
            "name": lambda r, t, s: mt(r).update(name=f"replay.names.{t}.{s()}"),
            "description": lambda r, t, s: mt(r).update(description=f"desc-{t} {s()}"),
            "unit": lambda r, t, s: mt(r).update(unit="{" + s() + "}"),
            "metadata-value": lambda r, t, s: mt(r)["metadata"].update(
                {"md": f"pre-{t} {s()} post-{t}", "ctl": f"c-{t}"}
            ),
            "metadata-key": lambda r, t, s: mt(r)["metadata"].update(
                {f"k-{t}-{s()}": f"v-{t}"}
            ),
            "exemplar-value": lambda r, t, s: dp(r)["exemplars"].append(
                {"token.ex": f"pre-{t} {s()} post-{t}", "ctl": f"c-{t}"}
            ),
            "exemplar-key": lambda r, t, s: dp(r)["exemplars"].append(
                {f"k-{t}-{s()}": f"v-{t}"}
            ),
            "exemplar-nested": lambda r, t, s: dp(r)["exemplars"].append(
                {"nested": {"inner": f"{t} {s()}"}}
            ),
        },
    )

    # -- unmaskable: span links (OTTL has no span-link context; link attributes and trace state
    #    cannot be reached). The carrier is dropped, its sibling in the same request is stored.
    tag = f"{variant}-t-links"
    carrier = new("traces", f"{tag}-carrier")
    carrier["item"]["links"].append(
        {
            "trace_state": f"k={sec.make('gh', tag)}",
            "attrs": {"token.link": sec.make("gh", tag)},
        }
    )
    cases.append(
        Case(
            "t-links",
            "traces",
            [
                Expectation("traces", f"{tag}-carrier", carrier, policy="drop"),
                sibling("traces", tag),
            ],
            reason="span-links",
        )
    )

    # -- key collisions
    def collide_case(
        signal: str, cid: str, edit: Builder, *, drop: bool, override=None
    ) -> None:
        tag = f"{variant}-{cid}"
        rec = new(signal, tag)
        edit(rec, tag, lambda kind="gh": sec.make(kind, tag))
        exp = Expectation(
            signal, tag, rec, policy="drop" if drop else "mask", override=override
        )
        cases.append(
            Case(
                cid,
                signal,
                [exp, sibling(signal, tag)] if drop else [exp],
                reason="key-collision" if drop else "",
            )
        )

    def two_secret_keys(attrs_of: Callable[[Rec], dict]) -> Builder:
        def edit(r: Rec, t: str, s: Callable[..., str]) -> None:
            a = attrs_of(r)
            a[f"k-{t}-{s()}"] = "first"
            a[f"k-{t}-{s()}"] = "second"

        return edit

    def secret_key_vs_literal(attrs_of: Callable[[Rec], dict]) -> Builder:
        def edit(r: Rec, t: str, s: Callable[..., str]) -> None:
            a = attrs_of(r)
            a[f"k-{t}-{MARKER}"] = "literal"
            a[f"k-{t}-{s()}"] = "secret"

        return edit

    def dotted_vs_nested(attrs_of: Callable[[Rec], dict]) -> Builder:
        def edit(r: Rec, t: str, s: Callable[..., str]) -> None:
            a = attrs_of(r)
            a["a.b"] = f"top-{t}"
            a["a"] = {"b": f"nested-{t}"}

        return edit

    for signal, getter in (
        ("traces", lambda r: r["item"]["attrs"]),
        ("logs", lambda r: r["item"]["attrs"]),
        ("metrics", lambda r: r["item"]["dp"]["attrs"]),
    ):
        letter = signal[0]
        collide_case(
            signal, f"{letter}-collide-secret-keys", two_secret_keys(getter), drop=True
        )
        collide_case(
            signal,
            f"{letter}-collide-secret-vs-literal",
            secret_key_vs_literal(getter),
            drop=True,
        )

        def keep_both(r: Rec, getter=getter) -> None:
            """Both values survive: the nested one takes a numeric suffix (flatten resolveConflicts)."""
            attrs = getter(r)
            tag = attrs["case.id"]
            attrs.clear()
            attrs.update(
                {
                    "case.id": tag,
                    "plain": PLAIN,
                    "lookalike": LOOKALIKE,
                    "a.b": f"top-{tag}",
                    "a.b.0": f"nested-{tag}",
                }
            )

        collide_case(
            signal,
            f"{letter}-collide-dotted-nested",
            dotted_vs_nested(getter),
            drop=False,
        )
        cases[-1].records[0].override = keep_both

    # The same shapes at the shared and sub-record levels.
    for signal, letter in (("traces", "t"), ("logs", "l"), ("metrics", "m")):
        collide_case(
            signal,
            f"{letter}-collide-resource-keys",
            lambda r, t, s: r["res"]["attrs"].update(key_pair(t, s)),
            drop=True,
        )
        collide_case(
            signal,
            f"{letter}-collide-scope-keys",
            lambda r, t, s: r["scope"]["attrs"].update(key_pair(t, s)),
            drop=True,
        )
    collide_case(
        "logs",
        "l-collide-body-keys",
        lambda r, t, s: r["item"].update(body=key_pair(t, s)),
        drop=True,
    )
    collide_case(
        "metrics",
        "m-collide-metadata-keys",
        lambda r, t, s: r["item"]["metric"]["metadata"].update(key_pair(t, s)),
        drop=True,
    )

    def event_collision(r: Rec, t: str, s: Callable[..., str]) -> None:
        r["item"]["events"].append({"name": f"ev-{t}", "attrs": key_pair(t, s)})

    def event_dropped(exp: Rec) -> None:
        exp["item"]["events"] = []

    collide_case(
        "traces",
        "t-collide-event-keys",
        event_collision,
        drop=False,
        override=event_dropped,
    )

    def exemplar_collision(r: Rec, t: str, s: Callable[..., str]) -> None:
        r["item"]["dp"]["exemplars"].append(key_pair(t, s))

    def exemplar_marked(exp: Rec) -> None:
        exp["item"]["dp"]["exemplars"] = [{COLLISION_KEY: True}]

    collide_case(
        "metrics",
        "m-collide-exemplar-keys",
        exemplar_collision,
        drop=False,
        override=exemplar_marked,
    )
    return cases, sec
