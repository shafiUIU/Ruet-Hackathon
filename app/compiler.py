"""English-to-Rule-AST compiler with deterministic guardrails, repair loop, and cache."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import difflib
import json
import logging
import re
from time import monotonic
from typing import Any, Awaitable, Callable

from app.config import get_settings
from app.engine import CompiledRule, CompiledRuleset, build_ruleset
from app.fallback_parser import (
    _identify_fact,
    _isolate_condition_text,
    _split_top,
    fallback_parse_rule,
    normalize_rule_prose,
)
from app.keywords import (
    AGE_BANDS,
    ALL_KEYWORDS,
    DECISIONS,
    ENTRY_MODES,
    EVENT_TYPES,
    RAILS,
    REASONS,
    SEGMENTS,
    VERDICTS,
    render_keyword_table,
)
from app.llm import LLMError, ModelOutputError, generate_json

logger = logging.getLogger(__name__)

VALID_OPS = frozenset({
    "eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing",
})
DECISION_SET = frozenset(DECISIONS)
REASON_SET = frozenset(REASONS)

ENUM_MAP: dict[str, frozenset[str]] = {
    "event.type": frozenset(EVENT_TYPES),
    "event.rail": frozenset(RAILS),
    "event.customer.segment": frozenset(SEGMENTS),
    "event.customer.age_band": frozenset(AGE_BANDS),
    "event.entry_mode": frozenset(ENTRY_MODES),
    "event.verdict": frozenset(VERDICTS),
}

BOOL_FACTS = frozenset({
    "event.success",
    "txn.geo_is_home",
    "counterparty.is_new",
    "counterparty.confirmed_fraud",
})

REASON_PHRASES = (
    ("account takeover", "ACCOUNT_TAKEOVER"),
    ("mule activity", "MULE_ACTIVITY"),
    ("social engineering scam", "SOCIAL_ENGINEERING_SCAM"),
    ("card testing", "CARD_TESTING"),
    ("dormant reactivation", "DORMANT_REACTIVATION"),
    ("no fraud reason", "NONE"),
)

_QUOTED_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')
_INT_RE = re.compile(r"(?<![A-Za-z0-9_])-?\d+(?![A-Za-z0-9_])")
_UINT_RE = re.compile(r"(?<![A-Za-z0-9_])\d+(?![A-Za-z0-9_])")
_EXPLICIT_NUM_RE = re.compile(r"\bthe\s+number\s+(-?\d+)\b", re.I)
_EXPLICIT_BOOL_RE = re.compile(r"\bthe\s+boolean\s+(true|false)\b", re.I)
_EXPLICIT_STR_RE = re.compile(r'\bthe\s+string\s+"((?:[^"\\]|\\.)*)"', re.I)
_BROAD_ACTION_RE = re.compile(
    r"\b(?:approv(?:e|ed|es|ing)|allow(?:s|ed|ing)?|accept(?:s|ed|ing)?|pass(?:es|ed|ing)?|clear(?:s|ed|ing)?|"
    r"hold(?:s|ing)?|review(?:s|ed|ing)?|analyst(?:s)?|queue(?:s|d|ing)?|flag(?:s|ged|ging)?|"
    r"declin(?:e|ed|es|ing)|reject(?:s|ed|ing)?|block(?:s|ed|ing)?|den(?:y|ies|ied|ying)|refus(?:e|es|ed|ing))\b",
    re.I,
)
_SORTED_KEYWORDS = sorted(ALL_KEYWORDS)


class CompilationError(RuntimeError):
    def __init__(self, issues: list[dict[str, Any]]) -> None:
        self.issues = issues
        super().__init__("Ruleset compilation failed")


@dataclass(frozen=True)
class _CachedRuleBody:
    when: dict[str, Any]
    decision: str
    reason: str
    freeze: bool
    stop: bool


def _build_system_prompt() -> str:
    table = render_keyword_table()
    return f"""You compile spoken English bank fraud rules into exact Night Watch JSON rules.
Every input rule text has exactly ONE deterministic meaning. Follow these conventions literally.

OUTPUT FORMAT (return JSON object only):
{{
  "rules": [
    {{
      "id": "<exact input rule id>",
      "when": <condition>,
      "then": {{"decision": "APPROVE"|"HOLD"|"DECLINE", "reason": "<reason>", "freeze": false|true}},
      "stop": true|false
    }}
  ]
}}

CONDITION GRAMMAR:
- Leaf: {{"fact": "<keyword>", "op": "<op>", "value": <value>}}
  (for op="is_missing", set "value": null)
- All:  {{"all": [<condition>, ...]}}   (empty all is always true)
- Any:  {{"any": [<condition>, ...]}}   (empty any is always false)
- Not:  {{"not": <condition>}}

OPERATORS & EXACT WORDING CONVENTIONS:
- "eq": equal. Strings are exact & case-sensitive. Booleans are JSON true/false (NOT 1/0).
- "neq": "is not equal to", "is something other than".
- "gt": "more than X"  |  "gte": "X or more", "at least X"
- "lt": "less than X"  |  "lte": "X or less", "no more than X", "at most X"
- "in": "is one of" (always a JSON array, even for 1 item). Empty list ("one of an empty list of values") -> [].
- "not_in": "is none of" (always a JSON array, even for 1 item like "is none of these: \\"BD\\"" -> ["BD"]; NEVER use neq for "is none of"). Empty list -> [].
- "contains_any": "contains any of these, ignoring case" (JSON array of exact strings). Empty list -> [].
- "is_missing": "is missing or null" (value: null).
- {{"not": <cond>}}: "it is not the case that ...".
- Empty groups: "all of an empty list of conditions" -> {{"all": []}}; "any of an empty list of conditions" -> {{"any": []}}.

STRICT TYPES & LITERALS:
- A leaf ALWAYS compares a fact to a constant JSON value — NEVER put another fact name in "value" (use built-in facts like txn.geo_is_home or txn.amount_pct_of_monthly_avg instead).
- Keep every double-quoted string VERBATIM (exact case, spacing, and Bangla Unicode).
- Numbers are JSON integers, exact digits as written.
- If the text explicitly states an unusual type like "the number 1" or "the string \\"7000\\"", obey that exact JSON type (1 or "7000") even if it mismatches the fact's usual type!
- Published enum mappings:
  - event.type: "transfer"->TRANSFER, "MFS cash-out"->MFS_CASHOUT, "card payment"->CARD_TXN, "bill payment"->BILL_PAY, "login"->LOGIN, "device change"->DEVICE_CHANGE, "SIM swap"->SIM_SWAP, "password reset"->PASSWORD_RESET, "beneficiary add"->BENEFICIARY_ADD, "salary credit"->SALARY_CREDIT, "incoming remittance"->REMITTANCE_IN, "analyst verdict"->ANALYST_VERDICT
  - event.rail: NPSB, BEFTN, RTGS, INTERNAL
  - event.customer.segment: STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY, GENERAL
  - event.customer.age_band (STRING): "18-25" ("aged 18 to 25"), "26-35" ("aged 26 to 35"), "36-45" ("aged 36 to 45"), "46-59" ("aged 46 to 59"), "60+" ("aged 60 or more")
  - event.entry_mode: ONLINE, POS ("point of sale")
  - event.verdict: FRAUD, LEGIT

OUTCOME CONVENTIONS:
- decision: "approve"->APPROVE, "hold"->HOLD, "decline"->DECLINE
- reason: "account takeover"->ACCOUNT_TAKEOVER, "mule activity"->MULE_ACTIVITY,
  "social engineering scam"->SOCIAL_ENGINEERING_SCAM, "card testing"->CARD_TESTING,
  "dormant reactivation"->DORMANT_REACTIVATION, "no fraud reason"->NONE
- freeze: true ONLY when text says "freeze the account" (and decision is DECLINE); otherwise false.
- stop: true when text says "don't check any further rules"; false when "keep checking the rest".

WATCH OUT FOR SIMILAR FEATURE NAMES & CURRENT-EVENT INCLUSION:
- Use EXACT keyword names from the table below! Watch out for:
  - f.out_count_10m / 15m / 20m / 25m / 30m  vs  f.out_cnt_60m (NOT f.out_count_60m!)
  - f.failed_25m  vs  f.failed_logins_20m / 30m / 45m / 60m
  - f.card_cnt_5m, f.card_count_10m, f.card_txn_15m, f.card_30m
  - f.cashouts_10m (same account)  vs  f.cash_count_60m (same customer)
  - CURRENT EVENT INCLUDED vs EXCLUDED pairs:
    - f.out_sum_30m (current NOT counted) vs f.out_sum_30m_inc (current ALSO counts)
    - f.payers_60m (current NOT counted) vs f.senders_to_cp_60m (current ALSO counts)
    - All 6 features where current event ALSO counts: f.agents_90m, f.card_max_120m, f.cp_senders_30m, f.out_sum_30m_inc, f.senders_15m, f.senders_to_cp_60m.
- "it's a transfer to a payee they have never paid before" -> {{"fact": "counterparty.is_new", "op": "eq", "value": true}} (no extra event.type needed since counterparty.is_new only applies to transfers).
- UNKNOWN / UNDEFINED CONCEPTS: A rule may deliberately reference something NOT defined in the table (e.g. a risk score, or a window length not in the table). ONLY when NO row in the table matches that exact definition + window + key + inclusion rule, use "fact": "unknown.<short_slug>". NEVER guess a wrong window or invent a non-unknown keyword!
- UNCOMPILABLE / NONSENSE RULES: If a rule text is garbled, nonsensical, or missing a clear condition or outcome (decision + reason + stop/continue), NEVER invent or hallucinate a rule; instead emit {{"id": "<id>", "error": "UNCOMPILABLE"}} for that rule.

{table}

WORKED EXAMPLES:
Input id="R-ATO-02": "If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they have never paid before, and on top of both of those either the amount is 50000 Taka or more or the account has already sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, then decline it as an account takeover, freeze the account, and don't check any further rules."
Compiled:
{{"id":"R-ATO-02","when":{{"all":[{{"fact":"f.mins_since_sim_swap","op":"lte","value":60}},{{"fact":"counterparty.is_new","op":"eq","value":true}},{{"any":[{{"fact":"event.amount","op":"gte","value":50000}},{{"fact":"f.out_count_10m","op":"gte","value":1}}]}}]}},"then":{{"decision":"DECLINE","reason":"ACCOUNT_TAKEOVER","freeze":true}},"stop":true}}

Input id="R-ATO-03": "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest."
Compiled:
{{"id":"R-ATO-03","when":{{"all":[{{"fact":"f.failed_logins_45m","op":"gte","value":2}},{{"fact":"f.mins_since_sim_swap","op":"lte","value":60}}]}},"then":{{"decision":"HOLD","reason":"ACCOUNT_TAKEOVER","freeze":false}},"stop":false}}

Return ONLY valid JSON matching the output format."""


SYSTEM_PROMPT = _build_system_prompt()


def _extract_quoted_literals(text: str) -> list[str]:
    norm = normalize_rule_prose(text)
    out: list[str] = []
    for m in _QUOTED_RE.finditer(norm):
        raw = m.group(1)
        val = raw.replace('\\"', '"').replace("\\\\", "\\")
        out.append(val)
    return out


def _strip_quoted(text: str) -> str:
    return _QUOTED_RE.sub('""', normalize_rule_prose(text))


def _validate_condition(
    node: Any,
    rule_id: str,
    text_unquoted_lower: str,
    quoted_literals: set[str],
    text_ints: set[int],
    ast_strings: set[str],
    ast_ints: set[int],
    ast_bools: set[bool],
    issues: list[dict[str, Any]],
    depth: int = 0,
) -> None:
    # Rule Language §1.1: strictly at most 5 AST levels (levels 1..5 -> depth 0..4)
    if depth >= 5:
        issues.append({"rule_id": rule_id, "code": "NESTING_TOO_DEEP"})
        return
    if not isinstance(node, dict):
        issues.append({"rule_id": rule_id, "code": "CONDITION_NOT_OBJECT"})
        return

    keys = set(node.keys())
    if "all" in keys:
        if keys != {"all"} or not isinstance(node["all"], list):
            issues.append({"rule_id": rule_id, "code": "INVALID_ALL_NODE"})
            return
        if not node["all"] and "empty" not in text_unquoted_lower:
            issues.append({"rule_id": rule_id, "code": "UNGROUNDED_EMPTY_GROUP", "op": "all"})
            return
        for child in node["all"]:
            _validate_condition(
                child, rule_id, text_unquoted_lower, quoted_literals, text_ints,
                ast_strings, ast_ints, ast_bools, issues, depth + 1,
            )
        return

    if "any" in keys:
        if keys != {"any"} or not isinstance(node["any"], list):
            issues.append({"rule_id": rule_id, "code": "INVALID_ANY_NODE"})
            return
        if not node["any"] and "empty" not in text_unquoted_lower:
            issues.append({"rule_id": rule_id, "code": "UNGROUNDED_EMPTY_GROUP", "op": "any"})
            return
        for child in node["any"]:
            _validate_condition(
                child, rule_id, text_unquoted_lower, quoted_literals, text_ints,
                ast_strings, ast_ints, ast_bools, issues, depth + 1,
            )
        return

    if "not" in keys:
        if keys != {"not"}:
            issues.append({"rule_id": rule_id, "code": "INVALID_NOT_NODE"})
            return
        _validate_condition(
            node["not"], rule_id, text_unquoted_lower, quoted_literals, text_ints,
            ast_strings, ast_ints, ast_bools, issues, depth + 1,
        )
        return

    # Leaf node
    if not ({"fact", "op"} <= keys and keys <= {"fact", "op", "value"}):
        issues.append({"rule_id": rule_id, "code": "INVALID_LEAF_SHAPE", "keys": sorted(keys)})
        return

    fact = node["fact"]
    op = node["op"]
    if not isinstance(fact, str) or not fact:
        issues.append({"rule_id": rule_id, "code": "INVALID_FACT_NAME"})
        return
    if not isinstance(op, str) or op not in VALID_OPS:
        issues.append({"rule_id": rule_id, "code": "INVALID_OPERATOR", "received": op})
        return

    # Keyword check: either exact keyword from table, or explicit unknown.<slug>
    if fact not in ALL_KEYWORDS:
        if fact.startswith("unknown.") and len(fact) > len("unknown."):
            slug = fact[len("unknown."):]
            matched_kw: str | None = None
            if slug in ALL_KEYWORDS:
                matched_kw = slug
            elif f"event.{slug}" in ALL_KEYWORDS:
                matched_kw = f"event.{slug}"
            elif f"f.{slug}" in ALL_KEYWORDS:
                matched_kw = f"f.{slug}"
            else:
                slug_prose = re.sub(r"\b(\d+)m\b", r"\1 minutes before", slug.replace("_", " "))
                fb_kw, fb_win = _identify_fact(slug_prose)
                if fb_kw is not None and fb_win is not None and fb_kw in ALL_KEYWORDS:
                    matched_kw = fb_kw
            if matched_kw is not None:
                issues.append({
                    "rule_id": rule_id,
                    "code": "KNOWN_FACT_MARKED_UNKNOWN",
                    "received": fact,
                    "hint": f"Use existing keyword table entry '{matched_kw}' instead of '{fact}'.",
                })
        else:
            suggestions = difflib.get_close_matches(fact, _SORTED_KEYWORDS, n=5, cutoff=0.4)
            issues.append({
                "rule_id": rule_id,
                "code": "INVALID_KEYWORD",
                "received": fact,
                "suggestions": suggestions,
                "hint": "Use an exact keyword from the table, or 'unknown.<slug>' ONLY if truly absent from the table.",
            })

    if op == "is_missing":
        return

    if "value" not in node:
        issues.append({"rule_id": rule_id, "code": "MISSING_LEAF_VALUE", "fact": fact, "op": op})
        return

    val = node["value"]

    if op in ("gt", "gte", "lt", "lte"):
        if fact in ENUM_MAP and "the number" not in text_unquoted_lower:
            issues.append({
                "rule_id": rule_id,
                "code": "STRING_ENUM_GOT_NUMERIC_OP",
                "fact": fact,
                "op": op,
                "allowed": sorted(ENUM_MAP[fact]),
                "hint": "This field is a string enum (e.g. age_band '60+'); use eq/in with exact enum string unless text explicitly says 'the number'.",
            })
            return
        if type(val) is not int:
            issues.append({
                "rule_id": rule_id,
                "code": "NUMERIC_OP_NEEDS_INT",
                "fact": fact,
                "op": op,
                "received": val,
            })
            return
        ast_ints.add(val)
        if val not in text_ints:
            issues.append({
                "rule_id": rule_id,
                "code": "UNGROUNDED_INTEGER",
                "fact": fact,
                "received": val,
                "text_numbers": sorted(text_ints),
            })
        return

    if op in ("in", "not_in"):
        if type(val) is not list:
            issues.append({
                "rule_id": rule_id,
                "code": "LIST_OP_NEEDS_ARRAY",
                "fact": fact,
                "op": op,
            })
            return
        for elem in val:
            if type(elem) is str:
                ast_strings.add(elem)
                _check_enum_value(fact, elem, rule_id, quoted_literals, issues)
            elif type(elem) is bool:
                ast_bools.add(elem)
            elif type(elem) is int:
                ast_ints.add(elem)
                if elem not in text_ints:
                    issues.append({
                        "rule_id": rule_id,
                        "code": "UNGROUNDED_INTEGER",
                        "fact": fact,
                        "received": elem,
                        "text_numbers": sorted(text_ints),
                    })
        return

    if op == "contains_any":
        if type(val) is not list or not all(type(e) is str for e in val):
            issues.append({
                "rule_id": rule_id,
                "code": "CONTAINS_ANY_NEEDS_STRING_ARRAY",
                "fact": fact,
            })
            return
        for elem in val:
            ast_strings.add(elem)
        return

    # eq / neq
    if isinstance(val, (list, dict)):
        issues.append({
            "rule_id": rule_id,
            "code": "SCALAR_OP_GOT_CONTAINER",
            "fact": fact,
            "op": op,
        })
        return

    if type(val) is str:
        ast_strings.add(val)
        if val in ALL_KEYWORDS and val not in quoted_literals:
            issues.append({
                "rule_id": rule_id,
                "code": "FACT_NAME_USED_AS_VALUE",
                "fact": fact,
                "received": val,
                "hint": "Leaves compare a fact to a constant value, never another fact name. Use built-in facts like txn.geo_is_home.",
            })
        _check_enum_value(fact, val, rule_id, quoted_literals, issues)
    elif type(val) is bool:
        ast_bools.add(val)
    elif type(val) is int:
        ast_ints.add(val)
        if val not in text_ints:
            issues.append({
                "rule_id": rule_id,
                "code": "UNGROUNDED_INTEGER",
                "fact": fact,
                "received": val,
                "text_numbers": sorted(text_ints),
            })
        if fact in BOOL_FACTS and "the number" not in text_unquoted_lower:
            issues.append({
                "rule_id": rule_id,
                "code": "BOOL_FACT_GOT_INT",
                "fact": fact,
                "received": val,
                "hint": "Use JSON boolean true/false unless text explicitly says 'the number'.",
            })


def _check_enum_value(
    fact: str,
    val: str,
    rule_id: str,
    quoted_literals: set[str],
    issues: list[dict[str, Any]],
) -> None:
    allowed = ENUM_MAP.get(fact)
    if allowed is not None and val not in allowed and val not in quoted_literals:
        issues.append({
            "rule_id": rule_id,
            "code": "INVALID_ENUM_VALUE",
            "fact": fact,
            "received": val,
            "allowed": sorted(allowed),
        })


def _extract_outcome_signals(text: str) -> tuple[list[str], list[str], bool, bool, bool, bool]:
    """Inspect normalized unquoted rule text for Rule Language §1.7 outcome phrases."""
    unquoted = _strip_quoted(text).lower()
    found_decisions = [
        d for d, pat in (
            ("APPROVE", r"\bapprov(?:e|ed|es|ing)\b"),
            ("HOLD", r"\bhold(?:s|ing)?\b"),
            ("DECLINE", r"\bdeclin(?:e|ed|es|ing)\b"),
        )
        if re.search(pat, unquoted)
    ]
    found_reasons = [code for phrase, code in REASON_PHRASES if phrase in unquoted]
    explicit_no_freeze = bool(re.search(r"\b(?:not|never|without|don't)\s+freez(?:e|es|ed|ing)\b", unquoted))
    explicit_yes_freeze = not explicit_no_freeze and bool(
        re.search(r"\bfreez(?:e|es|ed|ing)\b[^.;]{0,25}\baccount\b|\baccount\b[^.;]{0,20}\bfrozen\b", unquoted)
    )
    wants_stop = bool(
        re.search(
            r"(?:don't|do\s+not|never)\s+(?:check|evaluate)\s+(?:any\s+)?(?:further|more|other|later|remaining)\s+rules|no\s+(?:further|more|other)\s+rules",
            unquoted,
        )
    )
    wants_cont = bool(
        re.search(
            r"(?:keep|continue)\s+(?:checking|evaluating)\s+(?:the\s+rest|further|other|more|remaining|the\s+other|the\s+remaining|later)",
            unquoted,
        )
    )
    return found_decisions, found_reasons, explicit_yes_freeze, explicit_no_freeze, wants_stop, wants_cont


def precheck_rule_texts(rules: list[dict[str, Any]]) -> None:
    """Fast sanity check: reject only empty/garbled texts lacking any rule/outcome signal."""
    issues: list[dict[str, Any]] = []
    for r in rules:
        rid = r["id"]
        text = r["text"]
        if not isinstance(text, str) or not text.strip():
            issues.append({"rule_id": rid, "code": "EMPTY_RULE_TEXT"})
            continue
        unquoted = _strip_quoted(text)
        found_decisions, found_reasons, _, _, wants_stop, wants_cont = _extract_outcome_signals(text)
        has_cond_cue = bool(re.search(r"\b(?:if|when|whenever)\b", unquoted, re.I))
        if (
            not found_decisions
            and not found_reasons
            and not wants_stop
            and not wants_cont
            and not _BROAD_ACTION_RE.search(unquoted)
            and not has_cond_cue
        ):
            issues.append({"rule_id": rid, "code": "MISSING_OUTCOME_DECISION"})
    if issues:
        raise CompilationError(issues)


def _validate_outcome_against_text(
    rule_id: str,
    text: str,
    decision: str,
    reason: str,
    freeze: bool,
    stop: bool,
    issues: list[dict[str, Any]],
) -> None:
    unquoted = _strip_quoted(text).lower()
    (
        found_decisions,
        found_reasons,
        explicit_yes_freeze,
        explicit_no_freeze,
        wants_stop,
        wants_cont,
    ) = _extract_outcome_signals(text)

    # Reject completely outcome-less text (e.g. "If glarp blorf nonsense without outcome")
    if (
        not found_decisions
        and not found_reasons
        and not wants_stop
        and not wants_cont
        and not _BROAD_ACTION_RE.search(unquoted)
    ):
        issues.append({"rule_id": rule_id, "code": "MISSING_OUTCOME_DECISION"})
        return

    # Cross-check whenever §1.7 outcome signals match cleanly, without blocking paraphrased valid rules
    if len(found_decisions) == 1 and decision != found_decisions[0]:
        issues.append({
            "rule_id": rule_id,
            "code": "DECISION_MISMATCH",
            "expected": found_decisions[0],
            "received": decision,
        })

    if len(found_reasons) == 1 and reason != found_reasons[0]:
        issues.append({
            "rule_id": rule_id,
            "code": "REASON_MISMATCH",
            "expected": found_reasons[0],
            "received": reason,
        })

    if explicit_yes_freeze and not freeze:
        issues.append({"rule_id": rule_id, "code": "FREEZE_MISMATCH", "expected": True, "received": False})
    elif freeze and (explicit_no_freeze or "freez" not in unquoted):
        issues.append({"rule_id": rule_id, "code": "FREEZE_MISMATCH", "expected": False, "received": True})

    if freeze and decision != "DECLINE":
        issues.append({
            "rule_id": rule_id,
            "code": "FREEZE_ONLY_ON_DECLINE",
            "decision": decision,
        })

    if wants_stop and not wants_cont and stop is not True:
        issues.append({"rule_id": rule_id, "code": "STOP_MISMATCH", "expected": True, "received": stop})
    elif wants_cont and not wants_stop and stop is not False:
        issues.append({"rule_id": rule_id, "code": "STOP_MISMATCH", "expected": False, "received": stop})


def validate_compiled_rules_partial(
    input_rules: list[dict[str, Any]],
    model_output: dict[str, Any],
) -> tuple[dict[str, _CachedRuleBody], list[dict[str, Any]], dict[str, Any]]:
    """Validate LLM output per-rule, returning (valid_map, issues, raw_by_id)."""
    issues: list[dict[str, Any]] = []

    raw_rules = model_output.get("rules")
    if not isinstance(raw_rules, list):
        return {}, [{"code": "INVALID_ENVELOPE", "hint": "Top-level object must contain 'rules' array."}], {}

    by_id: dict[str, dict[str, Any]] = {}
    dup_ids: set[str] = set()
    for item in raw_rules:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            issues.append({"code": "INVALID_RULE_ENTRY"})
            continue
        rid = item["id"]
        if rid in by_id:
            dup_ids.add(rid)
            issues.append({"rule_id": rid, "code": "DUPLICATE_RULE_ID"})
        by_id[rid] = item

    expected_set = {r["id"] for r in input_rules}
    for rid in by_id:
        if rid not in expected_set:
            issues.append({"rule_id": rid, "code": "UNEXPECTED_RULE_ID"})

    compiled: dict[str, _CachedRuleBody] = {}
    for inp in input_rules:
        rid = inp["id"]
        text = inp["text"]
        if rid not in by_id:
            issues.append({"rule_id": rid, "code": "MISSING_RULE"})
            continue
        if rid in dup_ids:
            continue

        out = by_id[rid]
        rule_issues: list[dict[str, Any]] = []

        if out.get("error") == "UNCOMPILABLE":
            rule_issues.append({"rule_id": rid, "code": "UNCOMPILABLE_RULE"})
            issues.extend(rule_issues)
            continue

        then = out.get("then")
        if not isinstance(then, dict):
            rule_issues.append({"rule_id": rid, "code": "MISSING_THEN"})
            issues.extend(rule_issues)
            continue
        decision = then.get("decision")
        reason = then.get("reason")
        freeze = then.get("freeze", False)
        stop = out.get("stop")

        if decision not in DECISION_SET:
            rule_issues.append({"rule_id": rid, "code": "INVALID_DECISION", "received": decision})
        if reason not in REASON_SET:
            rule_issues.append({"rule_id": rid, "code": "INVALID_REASON", "received": reason})
        if type(freeze) is not bool:
            rule_issues.append({"rule_id": rid, "code": "INVALID_FREEZE", "received": freeze})
        if type(stop) is not bool:
            rule_issues.append({"rule_id": rid, "code": "INVALID_STOP", "received": stop})

        if (
            decision in DECISION_SET
            and reason in REASON_SET
            and type(freeze) is bool
            and type(stop) is bool
        ):
            _validate_outcome_against_text(rid, text, decision, reason, freeze, stop, rule_issues)

        when = out.get("when")
        quoted_list = _extract_quoted_literals(text)
        quoted_set = set(quoted_list)
        unquoted = _strip_quoted(text)
        text_ints = {int(m.group(0)) for m in _INT_RE.finditer(unquoted)} | {
            int(m.group(0)) for m in _UINT_RE.finditer(unquoted)
        }
        ast_strings: set[str] = set()
        ast_ints: set[int] = set()
        ast_bools: set[bool] = set()

        _validate_condition(
            when, rid, unquoted.lower(), quoted_set, text_ints,
            ast_strings, ast_ints, ast_bools, rule_issues,
        )

        # Cross-check list operator ("is one of" -> in vs "is none of" -> not_in) and semicolon clause completeness
        def _walk_ops_leaves(node: Any) -> tuple[set[str], int]:
            if not isinstance(node, dict):
                return set(), 0
            if "fact" in node:
                op_val = node.get("op")
                return ({op_val} if isinstance(op_val, str) else set()), 1
            ops_acc: set[str] = set()
            cnt_acc = 0
            for k in ("all", "any"):
                if isinstance(node.get(k), list):
                    for child in node[k]:
                        c_ops, c_cnt = _walk_ops_leaves(child)
                        ops_acc |= c_ops
                        cnt_acc += c_cnt
            if "not" in node:
                c_ops, c_cnt = _walk_ops_leaves(node["not"])
                ops_acc |= c_ops
                cnt_acc += c_cnt
            return ops_acc, cnt_acc

        ast_ops, leaf_count = _walk_ops_leaves(when)
        unq_low = unquoted.lower()
        if "it is not the case" not in unq_low:
            has_one_of = bool(re.search(r"\bis\s+one\s+of\b", unq_low))
            has_none_of = bool(re.search(r"\bis\s+none\s+of\b", unq_low))
            if has_one_of and not has_none_of and not re.search(r"\bnot\b", unq_low):
                if "not_in" in ast_ops and "in" not in ast_ops:
                    rule_issues.append({
                        "rule_id": rid,
                        "code": "OPERATOR_MISMATCH",
                        "hint": "Rule says 'is one of', use op 'in', NOT 'not_in'.",
                    })
            elif has_none_of and not has_one_of:
                if "in" in ast_ops and "not_in" not in ast_ops:
                    rule_issues.append({
                        "rule_id": rid,
                        "code": "OPERATOR_MISMATCH",
                        "hint": "Rule says 'is none of', use op 'not_in', NOT 'in'.",
                    })

        cond_prose = _isolate_condition_text(normalize_rule_prose(text))
        semi_clauses = _split_top(cond_prose, ";")
        if len(semi_clauses) >= 2 and leaf_count < len(semi_clauses):
            rule_issues.append({
                "rule_id": rid,
                "code": "INCOMPLETE_CONDITIONS",
                "expected_clauses": len(semi_clauses),
                "received_leaves": leaf_count,
                "hint": f"Rule contains {len(semi_clauses)} semicolon-separated conditions; compile ALL {len(semi_clauses)} without dropping any.",
            })

        # Every verbatim double-quoted literal from the rule text must survive in the AST
        for q in quoted_list:
            if q not in ast_strings:
                rule_issues.append({
                    "rule_id": rid,
                    "code": "MISSING_QUOTED_LITERAL",
                    "expected": q,
                    "hint": "Every double-quoted literal from the rule text must appear verbatim in 'when'.",
                })

        # Explicit type-mismatch phrases ("the number 1", "the boolean true") must preserve exact JSON type!
        for m in _EXPLICIT_NUM_RE.finditer(unquoted):
            n = int(m.group(1))
            if n not in ast_ints:
                rule_issues.append({
                    "rule_id": rid,
                    "code": "EXPLICIT_NUMBER_TYPE_LOST",
                    "expected_int": n,
                    "hint": f"Rule text explicitly says 'the number {n}' — emit JSON integer {n}, do NOT convert to boolean true/false or string!",
                })
        for m in _EXPLICIT_BOOL_RE.finditer(unquoted):
            b = m.group(1).lower() == "true"
            if b not in ast_bools:
                rule_issues.append({
                    "rule_id": rid,
                    "code": "EXPLICIT_BOOL_TYPE_LOST",
                    "expected_bool": b,
                    "hint": f"Rule text explicitly says 'the boolean {m.group(1).lower()}' — emit JSON boolean.",
                })
        for m in _EXPLICIT_STR_RE.finditer(normalize_rule_prose(text)):
            s_lit = m.group(1).replace('\\"', '"').replace("\\\\", "\\")
            if s_lit not in ast_strings:
                rule_issues.append({
                    "rule_id": rid,
                    "code": "EXPLICIT_STRING_TYPE_LOST",
                    "expected_str": s_lit,
                    "hint": f'Rule text explicitly says \'the string "{s_lit}"\' — emit JSON string "{s_lit}", NOT integer or boolean!',
                })

        if rule_issues:
            issues.extend(rule_issues)
        else:
            compiled[rid] = _CachedRuleBody(
                when=when,
                decision=decision,
                reason=reason,
                freeze=freeze,
                stop=stop,
            )

    return compiled, issues, by_id


def validate_compiled_rules(
    input_rules: list[dict[str, Any]],
    model_output: dict[str, Any],
) -> dict[str, _CachedRuleBody]:
    """Deterministically validate LLM output against schema and Rule Language §1.7 conventions."""
    compiled, issues, _ = validate_compiled_rules_partial(input_rules, model_output)
    if issues or len(compiled) != len(input_rules):
        raise CompilationError(issues)
    return compiled


ModelFn = Callable[[str, str, float], Awaitable[dict[str, Any]]]


async def _default_model(system_prompt: str, user_prompt: str, timeout: float) -> dict[str, Any]:
    return await generate_json(system_prompt, user_prompt, timeout=timeout)


class RuleCompiler:
    """Compiles English rulesets using 1 LLM call (+ at most 1 targeted repair) with text caching."""

    def __init__(
        self,
        model: ModelFn | None = None,
        *,
        budget_seconds: float | None = None,
        max_attempts: int = 2,
    ) -> None:
        self._model = model or _default_model
        self._budget = budget_seconds
        self._max_attempts = max_attempts
        self._cache: dict[str, _CachedRuleBody] = {}
        self._max_cache_size = 4096

    def cache_rule(self, text: str, body: _CachedRuleBody) -> None:
        if len(self._cache) >= self._max_cache_size:
            self._cache.clear()
        self._cache[text] = body

    async def compile_ruleset(
        self,
        ruleset_raw: dict[str, Any],
        *,
        budget_seconds: float | None = None,
    ) -> CompiledRuleset:
        version = ruleset_raw["version"]
        default_dec = ruleset_raw["default"]["decision"]
        default_reason = ruleset_raw["default"]["reason"]
        raw_rules = ruleset_raw["rules"]

        enabled_rules = [r for r in raw_rules if r.get("enabled") is True]
        if not enabled_rules:
            return build_ruleset(version, default_dec, default_reason, [])

        # Fail fast with 422 COMPILATION_FAILED if any enabled rule lacks mandatory §1.7 outcome phrases
        precheck_rule_texts(enabled_rules)

        # Deduplicate uncached texts so identical rule texts are compiled once.
        uncached_by_text: dict[str, dict[str, Any]] = {}
        for r in enabled_rules:
            text = r["text"]
            if text not in self._cache and text not in uncached_by_text:
                uncached_by_text[text] = r

        if uncached_by_text:
            to_compile = list(uncached_by_text.values())
            compiled_map = await self._compile_batch(to_compile, budget_override=budget_seconds)
            for inp in to_compile:
                self.cache_rule(inp["text"], compiled_map[inp["id"]])

        compiled_rules: list[CompiledRule] = []
        for r in enabled_rules:
            body = self._cache[r["text"]]
            compiled_rules.append(
                CompiledRule(
                    id=r["id"],
                    priority=r["priority"],
                    when=body.when,
                    decision=body.decision,
                    reason=body.reason,
                    freeze=body.freeze,
                    stop=body.stop,
                )
            )

        return build_ruleset(version, default_dec, default_reason, compiled_rules)

    async def _compile_batch(
        self,
        rules: list[dict[str, Any]],
        *,
        budget_override: float | None = None,
    ) -> dict[str, _CachedRuleBody]:
        cfg = get_settings()
        default_budget = self._budget if self._budget is not None else cfg.compile_budget_seconds
        budget = min(default_budget, budget_override) if budget_override is not None else default_budget
        deadline = monotonic() + budget

        accepted: dict[str, _CachedRuleBody] = {}
        pending_rules = list(rules)
        feedback: list[dict[str, Any]] = []
        previous_output: Any = None

        for attempt in range(1, self._max_attempts + 1):
            remaining = deadline - monotonic()
            if remaining <= 0.2:
                break

            prompt = (
                "Compile the following enabled Night Watch rules into exact JSON:\n\n"
                + json.dumps(
                    [{"id": r["id"], "text": r["text"]} for r in pending_rules],
                    ensure_ascii=False,
                    indent=2,
                )
            )
            if feedback:
                prompt += (
                    "\n\nRETRY VALIDATION FEEDBACK (previous output had errors — fix EVERY listed issue "
                    "and return the COMPLETE JSON for all rules listed above):\n"
                    + json.dumps(
                        {
                            "errors": feedback,
                            "previous_output": previous_output,
                        },
                        ensure_ascii=False,
                    )
                )

            # Give attempt 1 enough headroom to leave time for 1 fast targeted repair if needed.
            if attempt < self._max_attempts:
                attempt_timeout = min(remaining * 0.70, cfg.llm_attempt_timeout_seconds)
                attempt_timeout = max(attempt_timeout, min(remaining, 2.5))
            else:
                attempt_timeout = remaining

            try:
                parsed = await asyncio.wait_for(
                    self._model(SYSTEM_PROMPT, prompt, attempt_timeout),
                    timeout=attempt_timeout + 0.1,
                )
                valid_now, issues, raw_by_id = validate_compiled_rules_partial(pending_rules, parsed)
                # Preserve every already-valid rule so repair only retries broken rules!
                for rid, body in valid_now.items():
                    accepted[rid] = body
                    inp_rule = next(r for r in pending_rules if r["id"] == rid)
                    self.cache_rule(inp_rule["text"], body)

                still_pending = [r for r in pending_rules if r["id"] not in accepted]
                if not still_pending:
                    return accepted

                # If the model explicitly flagged a rule as UNCOMPILABLE, fall back deterministically if valid;
                # only fail fast when neither LLM nor deterministic §1.7 fallback can compile it.
                if any(iss.get("code") == "UNCOMPILABLE_RULE" for iss in issues):
                    uncomp_ids = {
                        iss["rule_id"]
                        for iss in issues
                        if iss.get("code") == "UNCOMPILABLE_RULE" and "rule_id" in iss
                    }
                    uncomp_rules = [r for r in still_pending if r["id"] in uncomp_ids]
                    fb_uncomp = [fallback_parse_rule(r) for r in uncomp_rules]
                    if not uncomp_rules or any(c is None for c in fb_uncomp):
                        raise CompilationError(issues)
                    fb_valid, fb_issues, _ = validate_compiled_rules_partial(
                        uncomp_rules, {"rules": fb_uncomp}
                    )
                    if fb_issues or len(fb_valid) != len(uncomp_rules):
                        raise CompilationError(issues)
                    for rid, body in fb_valid.items():
                        accepted[rid] = body
                        inp_rule = next(r for r in still_pending if r["id"] == rid)
                        self.cache_rule(inp_rule["text"], body)
                    still_pending = [r for r in still_pending if r["id"] not in accepted]
                    if not still_pending:
                        return accepted

                pending_ids = {r["id"] for r in still_pending}
                pending_rules = still_pending
                feedback = [
                    iss for iss in issues
                    if iss.get("rule_id") is None or iss.get("rule_id") in pending_ids
                ] or issues
                previous_output = {
                    "rules": [raw_by_id[r["id"]] for r in pending_rules if r["id"] in raw_by_id]
                }
                logger.warning(
                    "[compiler] attempt %d accepted %d, retrying %d rule(s): %s",
                    attempt,
                    len(valid_now),
                    len(pending_rules),
                    feedback,
                )
            except ModelOutputError as exc:
                previous_output = exc.previous_output[:4000]
                feedback = [{"code": "INVALID_JSON", "hint": "Return strictly valid JSON object only."}]
                logger.warning("[compiler] attempt %d invalid JSON", attempt)
            except (LLMError, TimeoutError, asyncio.TimeoutError) as exc:
                feedback = [{"code": "PROVIDER_ERROR", "detail": type(exc).__name__}]
                previous_output = None
                logger.warning("[compiler] attempt %d provider/timeout error: %s", attempt, exc)

        # Emergency deterministic §1.7 fallback when all LLM providers rate-limit or time out
        if pending_rules:
            fb_candidates = [fallback_parse_rule(r) for r in pending_rules]
            if all(c is not None for c in fb_candidates):
                fb_valid, fb_issues, _ = validate_compiled_rules_partial(
                    pending_rules, {"rules": fb_candidates}
                )
                if not fb_issues and len(fb_valid) == len(pending_rules):
                    for rid, body in fb_valid.items():
                        accepted[rid] = body
                        inp_rule = next(r for r in pending_rules if r["id"] == rid)
                        self.cache_rule(inp_rule["text"], body)
                    logger.info(
                        "[compiler] emergency deterministic §1.7 fallback succeeded for %d rule(s)",
                        len(pending_rules),
                    )
                    return accepted

        raise CompilationError(feedback or [{"code": "COMPILATION_TIMEOUT"}])
