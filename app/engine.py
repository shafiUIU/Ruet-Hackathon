"""Deterministic Night Watch rule engine: built-in facts, 49 features, strict AST evaluator."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
import json
from typing import Any
import unicodedata

from app.keywords import (
    BUILTINS,
    EVENT_FIELDS,
    FACT_KEYWORDS,
    FEATURES,
    Feature,
    MONEY_OUT,
)

SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}
_MONEY_OUT_SET = frozenset(MONEY_OUT)


@dataclass(frozen=True)
class HistoryEntry:
    seq: int
    ts_sec: int
    event: dict[str, Any]


@dataclass(frozen=True)
class CompiledRule:
    id: str
    priority: int
    when: dict[str, Any]
    decision: str
    reason: str
    freeze: bool
    stop: bool


@dataclass(frozen=True)
class CompiledRuleset:
    version: str
    default_decision: str
    default_reason: str
    rules: tuple[CompiledRule, ...]
    required_facts: tuple[str, ...]


@dataclass(frozen=True)
class EvalResult:
    decision: str
    reason_codes: list[str]
    matched_rules: list[str]
    should_freeze: bool
    facts: dict[str, Any]


def collect_facts(condition: dict[str, Any], out: list[str], seen: set[str]) -> None:
    """Collect every built-in fact and feature keyword referenced in a condition AST."""
    if "fact" in condition:
        name = condition["fact"]
        if isinstance(name, str) and name in FACT_KEYWORDS and name not in seen:
            seen.add(name)
            out.append(name)
    elif "all" in condition:
        for child in condition["all"]:
            collect_facts(child, out, seen)
    elif "any" in condition:
        for child in condition["any"]:
            collect_facts(child, out, seen)
    elif "not" in condition:
        collect_facts(condition["not"], out, seen)


def build_ruleset(
    version: str,
    default_decision: str,
    default_reason: str,
    compiled_rules: list[CompiledRule],
) -> CompiledRuleset:
    ordered = tuple(sorted(compiled_rules, key=lambda r: (r.priority, r.id)))
    req_facts: list[str] = []
    seen: set[str] = set()
    for rule in ordered:
        collect_facts(rule.when, req_facts, seen)
    return CompiledRuleset(
        version=version,
        default_decision=default_decision,
        default_reason=default_reason,
        rules=ordered,
        required_facts=tuple(req_facts),
    )


def get_path(obj: dict[str, Any], path: str) -> Any:
    """Read a dotted path from a dict; absent, null, or non-dict intermediate -> None."""
    cur: Any = obj
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _jtype(value: Any) -> str:
    if value is None:
        return "null"
    if type(value) is bool:
        return "bool"
    if type(value) in (int, float):
        return "num"
    if type(value) is str:
        return "str"
    if type(value) is list:
        return "list"
    if type(value) is dict:
        return "dict"
    return type(value).__name__


def _strict_eq(a: Any, b: Any) -> bool:
    return _jtype(a) == _jtype(b) and a == b


def compute_builtin(
    name: str,
    event: dict[str, Any],
    ts_dhaka: datetime,
    ts_sec: int,
    available_balance: int,
    confirmed_fraud_payees: set[str],
    last_beneficiary_add: dict[tuple[str, str], int],
) -> Any:
    ev_type = event["type"]
    is_money_out = ev_type in _MONEY_OUT_SET
    is_transfer = ev_type == "TRANSFER"

    if name == "account.balance":
        return available_balance if is_money_out else None

    if name == "txn.hour":
        return ts_dhaka.hour if is_money_out else None

    if name == "txn.geo_is_home":
        if not is_money_out:
            return None
        geo = event.get("geo")
        if geo is None:
            return None
        home_geo = get_path(event, "customer.home_geo")
        if home_geo is None:
            return None
        return geo == home_geo

    if name == "txn.amount_pct_of_monthly_avg":
        if not is_money_out:
            return None
        amount = event["amount"]
        avg_out = event["customer"]["avg_monthly_out"]
        return (amount * 100) // max(1, avg_out)

    if name == "counterparty.is_new":
        if not is_transfer:
            return None
        return event["counterparty"]["first_seen"] is None

    if name == "counterparty.first_seen_days":
        if not is_transfer:
            return None
        first_seen = event["counterparty"]["first_seen"]
        if first_seen is None:
            return None
        return (ts_dhaka.date() - date.fromisoformat(first_seen)).days

    if name == "counterparty.confirmed_fraud":
        if not is_transfer:
            return None
        return event["counterparty"]["account_id"] in confirmed_fraud_payees

    if name == "counterparty.mins_since_beneficiary_add":
        if not is_transfer:
            return None
        pair = (event["customer"]["id"], event["counterparty"]["account_id"])
        add_ts = last_beneficiary_add.get(pair)
        if add_ts is None:
            return None
        return (ts_sec - add_ts) // 60

    return None


def compute_feature(
    feat: Feature,
    event: dict[str, Any],
    ts_sec: int,
    history: list[HistoryEntry],
) -> Any:
    cur_key = get_path(event, feat.key)
    if cur_key is None:
        return None
    cur_key_type = _jtype(cur_key)

    if feat.kind == "since":
        for entry in reversed(history):
            e = entry.event
            if e["type"] not in feat.types:
                continue
            ek = get_path(e, feat.key)
            if ek is None or _jtype(ek) != cur_key_type or ek != cur_key:
                continue
            if feat.filt is not None and not feat.filt(e):
                continue
            return (ts_sec - entry.ts_sec) // 60
        return None

    if feat.kind == "last":
        for entry in reversed(history):
            e = entry.event
            if e["type"] not in feat.types:
                continue
            ek = get_path(e, feat.key)
            if ek is None or _jtype(ek) != cur_key_type or ek != cur_key:
                continue
            if feat.filt is not None and not feat.filt(e):
                continue
            return get_path(e, feat.field) if feat.field else None
        return None

    # Windowed aggregations: count, distinct, sum, max
    assert feat.window is not None
    cutoff = ts_sec - feat.window * 60
    matched_events: list[dict[str, Any]] = []

    for entry in reversed(history):
        if entry.ts_sec < cutoff:
            continue
        if entry.ts_sec > ts_sec:
            continue
        e = entry.event
        if e["type"] not in feat.types:
            continue
        ek = get_path(e, feat.key)
        if ek is None or _jtype(ek) != cur_key_type or ek != cur_key:
            continue
        if feat.filt is not None and not feat.filt(e):
            continue
        matched_events.append(e)

    if feat.include_current:
        if event["type"] in feat.types and (feat.filt is None or feat.filt(event)):
            matched_events.append(event)

    if feat.kind == "count":
        return len(matched_events)

    if feat.kind == "distinct":
        seen: set[tuple[str, Any]] = set()
        assert feat.field is not None
        for e in matched_events:
            v = get_path(e, feat.field)
            if v is not None:
                seen.add((_jtype(v), v))
        return len(seen)

    if feat.kind == "sum":
        total = 0
        assert feat.field is not None
        for e in matched_events:
            v = get_path(e, feat.field)
            if type(v) is int:
                total += v
        return total

    if feat.kind == "max":
        assert feat.field is not None
        best: int | None = None
        for e in matched_events:
            v = get_path(e, feat.field)
            if type(v) is int:
                if best is None or v > best:
                    best = v
        return best

    return None


def compute_facts(
    required_facts: tuple[str, ...],
    event: dict[str, Any],
    ts_dhaka: datetime,
    ts_sec: int,
    available_balance: int,
    history: list[HistoryEntry],
    confirmed_fraud_payees: set[str],
    last_beneficiary_add: dict[tuple[str, str], int],
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name in required_facts:
        if name in BUILTINS:
            out[name] = compute_builtin(
                name,
                event,
                ts_dhaka,
                ts_sec,
                available_balance,
                confirmed_fraud_payees,
                last_beneficiary_add,
            )
        elif name in FEATURES:
            out[name] = compute_feature(FEATURES[name], event, ts_sec, history)
    return out


def _resolve_fact(fact_name: str, event: dict[str, Any], facts: dict[str, Any]) -> Any:
    if fact_name in facts:
        return facts[fact_name]
    if fact_name in EVENT_FIELDS:
        return get_path(event, fact_name[len("event."):])
    return None


def _eval_leaf(fact_val: Any, op: str, expected: Any) -> bool:
    if op == "is_missing":
        return fact_val is None

    # Rule Language §1.4: for every operator except is_missing, missing/null -> False
    if fact_val is None:
        return False

    ft = _jtype(fact_val)

    if op == "eq":
        return ft == _jtype(expected) and fact_val == expected

    if op == "neq":
        if ft != _jtype(expected):
            return False
        return fact_val != expected

    if op in ("gt", "gte", "lt", "lte"):
        if ft != "num" or _jtype(expected) != "num":
            return False
        if op == "gt":
            return fact_val > expected
        if op == "gte":
            return fact_val >= expected
        if op == "lt":
            return fact_val < expected
        return fact_val <= expected

    if op == "in":
        if type(expected) is not list:
            return False
        return any(_strict_eq(fact_val, elem) for elem in expected)

    if op == "not_in":
        if type(expected) is not list:
            return False
        return not any(_strict_eq(fact_val, elem) for elem in expected)

    if op == "contains_any":
        if ft != "str" or type(expected) is not list:
            return False
        haystack = unicodedata.normalize("NFC", fact_val).lower()
        for elem in expected:
            if type(elem) is str:
                needle = unicodedata.normalize("NFC", elem).lower()
                if needle in haystack:
                    return True
        return False

    return False


def eval_condition(
    condition: dict[str, Any],
    event: dict[str, Any],
    facts: dict[str, Any],
) -> bool:
    if "fact" in condition:
        val = _resolve_fact(condition["fact"], event, facts)
        return _eval_leaf(val, condition["op"], condition.get("value"))
    if "all" in condition:
        return all(eval_condition(c, event, facts) for c in condition["all"])
    if "any" in condition:
        return any(eval_condition(c, event, facts) for c in condition["any"])
    if "not" in condition:
        return not eval_condition(condition["not"], event, facts)
    return False


def evaluate_ruleset(
    ruleset: CompiledRuleset,
    event: dict[str, Any],
    ts_dhaka: datetime,
    ts_sec: int,
    available_balance: int,
    history: list[HistoryEntry],
    confirmed_fraud_payees: set[str],
    last_beneficiary_add: dict[tuple[str, str], int],
) -> EvalResult:
    facts = compute_facts(
        ruleset.required_facts,
        event,
        ts_dhaka,
        ts_sec,
        available_balance,
        history,
        confirmed_fraud_payees,
        last_beneficiary_add,
    )

    matched: list[CompiledRule] = []
    for rule in ruleset.rules:
        if eval_condition(rule.when, event, facts):
            matched.append(rule)
            if rule.stop:
                break

    if not matched:
        return EvalResult(
            decision=ruleset.default_decision,
            reason_codes=[ruleset.default_reason],
            matched_rules=[],
            should_freeze=False,
            facts=facts,
        )

    matched_ids = [r.id for r in matched]
    decision = max((r.decision for r in matched), key=lambda d: SEVERITY[d])

    # Clarification #2: reason_codes contains reasons ONLY from matched rules
    # whose decision equals the winning rule-engine decision.
    reasons: list[str] = []
    for r in matched:
        if r.decision == decision and r.reason != "NONE" and r.reason not in reasons:
            reasons.append(r.reason)
    reason_codes = reasons if reasons else ["NONE"]

    should_freeze = (decision == "DECLINE") and any(
        r.decision == "DECLINE" and r.freeze for r in matched
    )

    return EvalResult(
        decision=decision,
        reason_codes=reason_codes,
        matched_rules=matched_ids,
        should_freeze=should_freeze,
        facts=facts,
    )


def format_explanation(
    decision: str,
    reason_codes: list[str],
    matched_rules: list[str],
    facts: dict[str, Any] | None = None,
) -> str:
    reasons_str = ", ".join(reason_codes)
    if matched_rules:
        head = f"{decision} by {', '.join(matched_rules)} ({reasons_str})"
    else:
        head = f"{decision} ({reasons_str})"
    if facts:
        facts_str = ", ".join(
            f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in facts.items()
        )
        return f"{head}; facts: {facts_str}."
    return f"{head}."
