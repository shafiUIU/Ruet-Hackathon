"""Strict JSON parsing and event schema validation (Problem Statement §7 & §8.4).

Every invalid request maps to the exact HTTP status and {"error": "<CODE>"}
specified in §8.4 without touching session state or taking a seq's turn.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import re
from typing import Any

from app.keywords import (
    AGE_BANDS,
    DECISIONS,
    ENTRY_MODES,
    EVENT_TYPES,
    RAILS,
    REASONS,
    SEGMENTS,
    VERDICTS,
)

DHAKA_TZ = timezone(timedelta(hours=6))

# §7.2: Timestamps are always sent as YYYY-MM-DDTHH:MM:SS+06:00 (whole seconds, Bangladesh time).
_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_EVENT_TYPE_SET = frozenset(EVENT_TYPES)
_RAIL_SET = frozenset(RAILS)
_SEGMENT_SET = frozenset(SEGMENTS)
_AGE_BAND_SET = frozenset(AGE_BANDS)
_ENTRY_MODE_SET = frozenset(ENTRY_MODES)
_VERDICT_SET = frozenset(VERDICTS)
_DECISION_SET = frozenset(DECISIONS)
_REASON_SET = frozenset(REASONS)


class ApiError(Exception):
    def __init__(self, status_code: int, code: str) -> None:
        self.status_code = status_code
        self.code = code
        super().__init__(f"{status_code} {code}")


def parse_json_object(raw: bytes) -> dict[str, Any]:
    """Parse raw bytes as a JSON object; reject duplicate keys, non-finite numbers, and non-objects."""
    def _no_dup_pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in items:
            if k in out:
                raise ValueError(f"Duplicate JSON key: {k}")
            out[k] = v
        return out

    def _reject_constant(_val: str) -> Any:
        raise ValueError("Non-finite JSON constant")

    try:
        text = raw.decode("utf-8")
        data = json.loads(
            text,
            object_pairs_hook=_no_dup_pairs,
            parse_constant=_reject_constant,
        )
        # Reject lone UTF-16 surrogates (e.g. "\ud800") that json.loads accepts
        # but UTF-8 response serialization cannot encode.
        json.dumps(data, ensure_ascii=False).encode("utf-8")
    except (UnicodeDecodeError, UnicodeEncodeError, ValueError, TypeError, RecursionError):
        raise ApiError(400, "MALFORMED_JSON") from None

    if not isinstance(data, dict):
        raise ApiError(400, "MALFORMED_JSON")
    return data


def parse_timestamp(value: Any) -> datetime:
    if not isinstance(value, str) or not _TS_RE.match(value):
        raise ApiError(400, "INVALID_FIELD")
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        raise ApiError(400, "INVALID_FIELD") from None
    return dt.astimezone(DHAKA_TZ)


def parse_date(value: Any) -> date:
    if not isinstance(value, str) or not _DATE_RE.match(value):
        raise ApiError(400, "INVALID_FIELD")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ApiError(400, "INVALID_FIELD") from None


def _req(obj: dict[str, Any], key: str) -> Any:
    if key not in obj or obj[key] is None:
        raise ApiError(400, "MISSING_FIELD")
    return obj[key]


def _req_str(obj: dict[str, Any], key: str, *, non_empty: bool = False) -> str:
    val = _req(obj, key)
    if not isinstance(val, str):
        raise ApiError(400, "INVALID_FIELD")
    if non_empty and not val.strip():
        raise ApiError(400, "INVALID_FIELD")
    return val


def _req_enum(obj: dict[str, Any], key: str, allowed: frozenset[str]) -> str:
    val = _req_str(obj, key)
    if val not in allowed:
        raise ApiError(400, "INVALID_FIELD")
    return val


def _req_int(obj: dict[str, Any], key: str, *, min_val: int | None = None) -> int:
    val = _req(obj, key)
    if type(val) is not int:
        raise ApiError(400, "INVALID_FIELD")
    if min_val is not None and val < min_val:
        raise ApiError(400, "INVALID_FIELD")
    return val


def _req_bool(obj: dict[str, Any], key: str) -> bool:
    val = _req(obj, key)
    if type(val) is not bool:
        raise ApiError(400, "INVALID_FIELD")
    return val


def _req_dict(obj: dict[str, Any], key: str) -> dict[str, Any]:
    val = _req(obj, key)
    if not isinstance(val, dict):
        raise ApiError(400, "INVALID_FIELD")
    return val


def _opt_memo(obj: dict[str, Any]) -> None:
    if "memo" in obj and obj["memo"] is not None:
        if not isinstance(obj["memo"], str):
            raise ApiError(400, "INVALID_FIELD")


def _validate_customer(obj: dict[str, Any]) -> None:
    c = _req_dict(obj, "customer")
    _req_str(c, "id", non_empty=True)
    _req_enum(c, "segment", _SEGMENT_SET)
    _req_enum(c, "age_band", _AGE_BAND_SET)
    _req_int(c, "account_age_days", min_val=0)
    _req_int(c, "last_active_days", min_val=0)
    _req_int(c, "avg_monthly_out", min_val=0)
    _req_str(c, "home_geo", non_empty=True)


def _validate_counterparty(obj: dict[str, Any]) -> None:
    cp = _req_dict(obj, "counterparty")
    _req_str(cp, "account_id", non_empty=True)
    _req_str(cp, "bank")
    _req_str(cp, "name")
    # §7.6: first_seen may be null, but the key itself is required.
    if "first_seen" not in cp:
        raise ApiError(400, "MISSING_FIELD")
    if cp["first_seen"] is not None:
        parse_date(cp["first_seen"])


def _validate_beneficiary(obj: dict[str, Any]) -> None:
    b = _req_dict(obj, "beneficiary")
    _req_str(b, "account_id", non_empty=True)
    _req_str(b, "bank")
    _req_str(b, "name")


def _validate_merchant(obj: dict[str, Any]) -> None:
    m = _req_dict(obj, "merchant")
    _req_str(m, "id", non_empty=True)
    _req_str(m, "category")
    _req_str(m, "country")


def _validate_ruleset(rules_obj: Any) -> None:
    if not isinstance(rules_obj, dict):
        raise ApiError(400, "INVALID_FIELD")
    _req_str(rules_obj, "version")
    default = _req_dict(rules_obj, "default")
    _req_enum(default, "decision", _DECISION_SET)
    _req_enum(default, "reason", _REASON_SET)
    rules = _req(rules_obj, "rules")
    if not isinstance(rules, list):
        raise ApiError(400, "INVALID_FIELD")
    seen_ids: set[str] = set()
    for r in rules:
        if not isinstance(r, dict):
            raise ApiError(400, "INVALID_FIELD")
        rid = _req_str(r, "id", non_empty=True)
        if rid in seen_ids:
            raise ApiError(400, "INVALID_FIELD")
        seen_ids.add(rid)
        _req_int(r, "priority")
        _req_bool(r, "enabled")
        _req_str(r, "text")


def _validate_config(obj: dict[str, Any]) -> None:
    cfg = _req_dict(obj, "config")
    night_start = parse_timestamp(_req(cfg, "night_start"))
    night_end = parse_timestamp(_req(cfg, "night_end"))
    if night_end <= night_start:
        raise ApiError(400, "INVALID_FIELD")
    _req_int(cfg, "hold_capacity_per_hour", min_val=0)
    _req_int(cfg, "gap_timeout_ms", min_val=0)
    accounts = _req(cfg, "accounts")
    if not isinstance(accounts, list):
        raise ApiError(400, "INVALID_FIELD")
    seen_accounts: set[str] = set()
    for acc in accounts:
        if not isinstance(acc, dict):
            raise ApiError(400, "INVALID_FIELD")
        aid = _req_str(acc, "account_id", non_empty=True)
        if aid in seen_accounts:
            raise ApiError(400, "INVALID_FIELD")
        seen_accounts.add(aid)
        _req_str(acc, "customer_id", non_empty=True)
        _req_int(acc, "balance", min_val=0)
    _validate_ruleset(_req(cfg, "rules"))


def validate_event(event: dict[str, Any]) -> datetime:
    """Validate envelope and type-specific schema; returns parsed Dhaka `ts`."""
    _req_str(event, "session_id", non_empty=True)
    seq = _req_int(event, "seq", min_val=1)
    ev_type = _req_str(event, "type")
    if ev_type not in _EVENT_TYPE_SET:
        raise ApiError(400, "UNKNOWN_TYPE")

    ts = parse_timestamp(_req(event, "ts"))
    parse_timestamp(_req(event, "received_at"))

    if ev_type == "SESSION_START":
        _validate_config(event)
        if seq != 1:
            raise ApiError(400, "INVALID_FIELD")
    elif ev_type == "SESSION_END":
        pass
    elif ev_type == "RULES_UPDATE":
        _validate_ruleset(_req(event, "rules"))
    elif ev_type == "ANALYST_VERDICT":
        _req_int(event, "ref_seq", min_val=1)
        _req_enum(event, "verdict", _VERDICT_SET)
    elif ev_type == "BENEFICIARY_ADD":
        _validate_customer(event)
        _validate_beneficiary(event)
    elif ev_type == "BILL_PAY":
        _validate_customer(event)
        _req_str(event, "account_id", non_empty=True)
        _req_int(event, "amount", min_val=1)
        _req_str(event, "biller_category")
    elif ev_type == "CARD_TXN":
        _validate_customer(event)
        _req_str(event, "account_id", non_empty=True)
        _req_int(event, "amount", min_val=1)
        _req_str(event, "card_id", non_empty=True)
        _validate_merchant(event)
        _req_enum(event, "entry_mode", _ENTRY_MODE_SET)
    elif ev_type == "DEVICE_CHANGE":
        _validate_customer(event)
        _req_str(event, "old_device_id", non_empty=True)
        _req_str(event, "new_device_id", non_empty=True)
    elif ev_type == "LOGIN":
        _validate_customer(event)
        _req_str(event, "device_id", non_empty=True)
        _req_str(event, "geo")
        _req_bool(event, "success")
    elif ev_type == "MFS_CASHOUT":
        _validate_customer(event)
        _req_str(event, "account_id", non_empty=True)
        _req_int(event, "amount", min_val=1)
        _req_str(event, "agent_id", non_empty=True)
        _req_str(event, "geo")
        _opt_memo(event)
    elif ev_type == "PASSWORD_RESET":
        _validate_customer(event)
        _req_str(event, "device_id", non_empty=True)
        _req_str(event, "method")
    elif ev_type == "REMITTANCE_IN":
        _validate_customer(event)
        _req_str(event, "account_id", non_empty=True)
        _req_int(event, "amount", min_val=1)
        _req_str(event, "source_country")
    elif ev_type == "SALARY_CREDIT":
        _validate_customer(event)
        _req_str(event, "account_id", non_empty=True)
        _req_int(event, "amount", min_val=1)
        _req_str(event, "source")
    elif ev_type == "SIM_SWAP":
        _validate_customer(event)
    elif ev_type == "TRANSFER":
        _validate_customer(event)
        _req_str(event, "account_id", non_empty=True)
        _req_int(event, "amount", min_val=1)
        _req_enum(event, "rail", _RAIL_SET)
        _req_str(event, "device_id", non_empty=True)
        _req_str(event, "geo")
        _validate_counterparty(event)
        _opt_memo(event)

    return ts


_CUSTOMER_KEYS = (
    "id", "segment", "age_band", "account_age_days",
    "last_active_days", "avg_monthly_out", "home_geo",
)
_COUNTERPARTY_KEYS = ("account_id", "bank", "name", "first_seen")
_BENEFICIARY_KEYS = ("account_id", "bank", "name")
_MERCHANT_KEYS = ("id", "category", "country")
_TYPE_TOP_KEYS: dict[str, tuple[str, ...]] = {
    "SESSION_START": ("config",),
    "SESSION_END": (),
    "RULES_UPDATE": ("rules",),
    "ANALYST_VERDICT": ("ref_seq", "verdict"),
    "BENEFICIARY_ADD": ("customer", "beneficiary"),
    "BILL_PAY": ("customer", "account_id", "amount", "biller_category"),
    "CARD_TXN": ("customer", "account_id", "amount", "card_id", "merchant", "entry_mode"),
    "DEVICE_CHANGE": ("customer", "old_device_id", "new_device_id"),
    "LOGIN": ("customer", "device_id", "geo", "success"),
    "MFS_CASHOUT": ("customer", "account_id", "amount", "agent_id", "geo", "memo"),
    "PASSWORD_RESET": ("customer", "device_id", "method"),
    "REMITTANCE_IN": ("customer", "account_id", "amount", "source_country"),
    "SALARY_CREDIT": ("customer", "account_id", "amount", "source"),
    "SIM_SWAP": ("customer",),
    "TRANSFER": ("customer", "account_id", "amount", "rail", "device_id", "geo", "counterparty", "memo"),
}


def _canon_ruleset(rs: dict[str, Any]) -> dict[str, Any]:
    return {
        "version": rs["version"],
        "default": {
            "decision": rs["default"]["decision"],
            "reason": rs["default"]["reason"],
        },
        "rules": [
            {
                "id": r["id"],
                "priority": r["priority"],
                "enabled": r["enabled"],
                "text": r["text"],
            }
            for r in rs["rules"]
        ],
    }


def _canon_config(cfg: dict[str, Any]) -> dict[str, Any]:
    return {
        "night_start": cfg["night_start"],
        "night_end": cfg["night_end"],
        "hold_capacity_per_hour": cfg["hold_capacity_per_hour"],
        "gap_timeout_ms": cfg["gap_timeout_ms"],
        "accounts": [
            {
                "account_id": a["account_id"],
                "customer_id": a["customer_id"],
                "balance": a["balance"],
            }
            for a in cfg["accounts"]
        ],
        "rules": _canon_ruleset(cfg["rules"]),
    }


def sanitize_event(event: dict[str, Any]) -> dict[str, Any]:
    """Strip `received_at` and all unlisted extra fields from top-level and nested blocks (§7.2).

    Preserves exact `"memo"` key presence (omitted vs `"memo": null`) so `PAYLOAD_MISMATCH`
    keeps strict JSON parity while features and `event.<path>` never see stray unlisted fields.
    """
    ev_type = event["type"]
    content: dict[str, Any] = {
        "session_id": event["session_id"],
        "seq": event["seq"],
        "type": ev_type,
        "ts": event["ts"],
    }
    for k in _TYPE_TOP_KEYS.get(ev_type, ()):
        if k == "customer":
            src = event["customer"]
            content[k] = {ck: src[ck] for ck in _CUSTOMER_KEYS}
        elif k == "counterparty":
            src = event["counterparty"]
            content[k] = {ck: src[ck] for ck in _COUNTERPARTY_KEYS}
        elif k == "beneficiary":
            src = event["beneficiary"]
            content[k] = {ck: src[ck] for ck in _BENEFICIARY_KEYS}
        elif k == "merchant":
            src = event["merchant"]
            content[k] = {ck: src[ck] for ck in _MERCHANT_KEYS}
        elif k == "rules":
            content[k] = _canon_ruleset(event["rules"])
        elif k == "config":
            content[k] = _canon_config(event["config"])
        elif k == "memo":
            if "memo" in event:
                content["memo"] = event["memo"]
        else:
            content[k] = event[k]
    return content


def canonical_payload(event: dict[str, Any]) -> str:
    """Canonical JSON representation for duplicate / PAYLOAD_MISMATCH comparison.

    Per organizer clarification #3: a duplicate has the exact same session_id, seq,
    and payload, except that `received_at` may differ.
    """
    content = {k: v for k, v in event.items() if k != "received_at"}
    return json.dumps(
        content,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
