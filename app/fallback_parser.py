"""Emergency deterministic Rule Language §1.7 parser.

Used ONLY as a last-resort fallback when all external LLM providers time out or
rate-limit, preventing avoidable 422 COMPILATION_FAILED responses on standard
§1.7 English rules while still returning None on nonsensical/uncompilable text.
"""
from __future__ import annotations

import re
from typing import Any

from app.keywords import AGE_BANDS, ENTRY_MODES, RAILS, SEGMENTS, VERDICTS

_QUOTED_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')

_REASON_MAP = (
    ("account takeover", "ACCOUNT_TAKEOVER"),
    ("mule activity", "MULE_ACTIVITY"),
    ("social engineering scam", "SOCIAL_ENGINEERING_SCAM"),
    ("card testing", "CARD_TESTING"),
    ("dormant reactivation", "DORMANT_REACTIVATION"),
    ("no fraud reason", "NONE"),
)

_TYPE_SYNONYMS = (
    ("incoming remittance", "REMITTANCE_IN"),
    ("remittance", "REMITTANCE_IN"),
    ("salary credit", "SALARY_CREDIT"),
    ("mfs cash-out", "MFS_CASHOUT"),
    ("mfs cashout", "MFS_CASHOUT"),
    ("cash-out", "MFS_CASHOUT"),
    ("card payment", "CARD_TXN"),
    ("bill payment", "BILL_PAY"),
    ("beneficiary add", "BENEFICIARY_ADD"),
    ("password reset", "PASSWORD_RESET"),
    ("device change", "DEVICE_CHANGE"),
    ("sim swap", "SIM_SWAP"),
    ("analyst verdict", "ANALYST_VERDICT"),
    ("transfer", "TRANSFER"),
    ("login", "LOGIN"),
)

_SEGMENT_SYNONYMS = (
    ("expat family", "EXPAT_FAMILY"),
    ("expat_family", "EXPAT_FAMILY"),
    ("elderly", "ELDERLY"),
    ("student", "STUDENT"),
    ("salaried", "SALARIED"),
    ("business", "BUSINESS"),
    ("general", "GENERAL"),
)

_AGE_SYNONYMS = (
    ("60 or more", "60+"),
    ("60+", "60+"),
    ("18 to 25", "18-25"),
    ("18-25", "18-25"),
    ("26 to 35", "26-35"),
    ("26-35", "26-35"),
    ("36 to 45", "36-45"),
    ("36-45", "36-45"),
    ("46 to 59", "46-59"),
    ("46-59", "46-59"),
)


def normalize_rule_prose(text: str) -> str:
    """Normalize smart quotes, curly apostrophes, and NBSP outside quoted literals.

    Converts outer typographic quotes (“...”) to straight ASCII quotes ("...") while
    preserving every character inside quoted literals 100% verbatim.
    """
    out: list[str] = []
    quote_end: str | None = None
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if quote_end is not None:
            if ch == "\\" and i + 1 < n:
                out.append(ch)
                out.append(text[i + 1])
                i += 2
                continue
            if ch == quote_end:
                out.append('"')
                quote_end = None
            elif quote_end == "\u201d" and ch == '"':
                out.append('\\"')
            else:
                out.append(ch)
        else:
            if ch == '"':
                out.append('"')
                quote_end = '"'
            elif ch == "\u201c":
                out.append('"')
                quote_end = "\u201d"
            elif ch in ("\u2018", "\u2019", "\u02bc"):
                out.append("'")
            elif ch in ("\u00a0", "\u202f", "\u2009"):
                out.append(" ")
            elif ch in ("\u2013", "\u2014"):
                out.append("-")
            else:
                out.append(ch)
        i += 1
    return "".join(out)


def _strip_quotes(text: str) -> str:
    return _QUOTED_RE.sub('""', normalize_rule_prose(text))


def _extract_quotes(text: str) -> list[str]:
    norm = normalize_rule_prose(text)
    return [
        m.group(1).replace('\\"', '"').replace("\\\\", "\\")
        for m in _QUOTED_RE.finditer(norm)
    ]


def _parse_outcome(text: str) -> tuple[str, str, bool, bool] | None:
    unq = _strip_quotes(text).lower()
    decisions = [
        d for d, pat in (
            ("APPROVE", r"\bapprov(?:e|ed|es|ing)\b"),
            ("HOLD", r"\bhold(?:s|ing)?\b"),
            ("DECLINE", r"\bdeclin(?:e|ed|es|ing)\b"),
        )
        if re.search(pat, unq)
    ]
    if len(decisions) != 1:
        return None
    decision = decisions[0]

    reasons = [code for phrase, code in _REASON_MAP if phrase in unq]
    if len(reasons) != 1:
        return None
    reason = reasons[0]

    freeze = bool(re.search(r"\bfreez(?:e|ing)\s+(?:the|their|this|that)\s+account\b", unq))
    if freeze and decision != "DECLINE":
        return None

    wants_stop = bool(
        re.search(
            r"(?:don['’]?t|do\s+not|never)\s+(?:check|evaluate)\s+(?:any\s+)?(?:further|more|other|later|remaining)\s+rules|no\s+(?:further|more|other)\s+rules",
            unq,
        )
    )
    wants_cont = bool(
        re.search(
            r"(?:keep|continue)\s+(?:checking|evaluating)\s+(?:the\s+rest|further|other|more|remaining|the\s+other|the\s+remaining|later)",
            unq,
        )
    )
    if wants_stop == wants_cont:
        return None

    return decision, reason, freeze, wants_stop


def _isolate_condition_text(text: str) -> str:
    s = text.strip()
    # Remove trailing stop sentence: "Once that matches, don't check..."
    s = re.sub(
        r"[.;]\s*(?:once\s+that\s+matches,?\s*)?(?:(?:don['’]?t|do\s+not|never)\s+(?:check|evaluate)[^.]*|(?:keep|continue)\s+(?:checking|evaluating)[^.]*)\.?\s*$",
        "",
        s,
        flags=re.I,
    )
    # Outcome-first pattern: "Decline it as ... when/if <cond>"
    m_lead = re.match(
        r"^(?:approve|hold|decline)\s+it\b.*?\b(?:when|if)\s+(.*)$",
        s,
        flags=re.I | re.S,
    )
    if m_lead:
        s = m_lead.group(1).strip()
    else:
        # Condition-first pattern: "If/When <cond>, then approve/hold/decline it ..."
        s = re.sub(r"^(?:if|when)\s+", "", s, flags=re.I)
        s = re.sub(
            r",?\s*(?:then\s+)?(?:approve|hold|decline)\s+it\b.*$",
            "",
            s,
            flags=re.I | re.S,
        )
    return s.strip(" .,;")


def _identify_fact(clause_low: str) -> tuple[str | None, int | None]:
    """Identify a §2 keyword from a lowercase unquoted clause, plus window minutes if matched."""
    c = clause_low
    inc = bool(
        re.search(
            r"including\s+(?:this|the\s+current)|(?:this|the\s+current)\s+(?:event|payment|transfer)\s+also\s+counts|"
            r"counting\s+this\s+(?:event|payment|transfer|one)(?:\s+too|\s+if\s+it\s+qualifies)?",
            c,
        )
    )
    wm = re.search(r"\b(\d+)\s+minutes\s+before\b", c)
    win = int(wm.group(1)) if wm else None

    # --- Windowed features (check outgoing / customer-composite sums BEFORE card/bill/cash-out substrings) ---
    if win is not None:
        has_sum = "sum" in c or "total" in c
        if has_sum and "customer" in c and "login" in c and win == 60:
            return "f.cust_amt_60m", win
        if has_sum and ("never paid" in c or "first_seen" in c or "new payee" in c) and win == 90:
            return "f.out_new_sum_90m", win
        if "outgoing" in c or ("transfer" in c and "bill" in c and "cash" in c):
            if has_sum:
                if win == 30 and inc:
                    return "f.out_sum_30m_inc", win
                if win in (15, 30, 60, 90) and not inc:
                    return f"f.out_sum_{win}m", win
            if win == 60 and not inc:
                return "f.out_cnt_60m", win
            if win in (10, 15, 20, 25, 30) and not inc:
                return f"f.out_count_{win}m", win
        if "agent" in c and win == 90:
            return "f.agents_90m", win
        if "bill" in c and "outgoing" not in c and win == 20:
            return "f.bills_20m", win
        if ("small" in c or "100" in c) and "card" in c and "outgoing" not in c and win == 10:
            return "f.small_card_10m", win
        if ("largest" in c or "maximum" in c or "highest" in c) and "card" in c and "outgoing" not in c:
            if win == 120:
                return "f.card_max_120m", win
            if win == 30 and not inc:
                return "f.card_max_30m", win
        if "card" in c and "outgoing" not in c:
            cmap = {5: "f.card_cnt_5m", 10: "f.card_count_10m", 15: "f.card_txn_15m", 30: "f.card_30m"}
            if win in cmap:
                return cmap[win], win
        if ("largest" in c or "maximum" in c or "highest" in c) and ("cash-out" in c or "cashout" in c) and "outgoing" not in c and win == 45:
            return "f.cash_max_45m", win
        if ("cash-out" in c or "cashout" in c) and "outgoing" not in c:
            if win == 10:
                return "f.cashouts_10m", win
            if win == 60 and "customer" in c:
                return "f.cash_count_60m", win
        if ("different" in c or "distinct" in c) and ("payee" in c or "counterparty" in c):
            if win == 15:
                return "f.senders_15m", win
            if win == 30:
                return "f.cp_senders_30m", win
            if win == 60:
                return ("f.senders_to_cp_60m" if inc else "f.payers_60m"), win
        if "device" in c:
            if ("different" in c or "distinct" in c) and ("customer" in c or "people" in c) and "same device" in c and win == 60:
                return "f.dev_people_60m", win
            if ("different" in c or "distinct" in c) and win == 60:
                return "f.devices_60m", win
            if ("fail" in c or "unsuccessful" in c) and win == 30:
                return "f.dev_fail_30m", win
            if "10000" in c and win == 60:
                return "f.dev_big_60m", win
        if "fail" in c and "log" in c:
            if win == 25:
                return "f.failed_25m", win
            if win in (20, 30, 45, 60):
                return f"f.failed_logins_{win}m", win
        if ("largest" in c or "maximum" in c or "highest" in c) and "transfer" in c and win == 60:
            return "f.tr_max_60m", win
        return None, win

    # --- "Minutes since" & "latest earlier" features / built-ins ---
    if "beneficiary" in c and ("minute" in c or "ago" in c or "since" in c):
        return "counterparty.mins_since_beneficiary_add", None
    if "sim" in c and "swap" in c and ("minute" in c or "ago" in c or "since" in c):
        return "f.mins_since_sim_swap", None
    if "device" in c and "change" in c and ("minute" in c or "ago" in c or "since" in c):
        return "f.mins_since_device_change", None
    if "password" in c and "reset" in c and ("minute" in c or "ago" in c or "since" in c):
        return "f.mins_since_reset", None
    if "password" in c and "reset" in c and "method" in c and ("latest" in c or "last" in c or "earlier" in c):
        return "f.last_reset_method", None
    if "new device" in c and ("latest" in c or "last" in c or "change" in c):
        return "f.new_device", None
    if "memo" in c and ("latest" in c or "last" in c or "previous" in c or "earlier" in c):
        if "cash-out" in c or "cashout" in c:
            return "f.last_out_memo", None
        return "f.last_memo", None
    if ("outgoing" in c or ("transfer" in c and "bill" in c)) and ("minute" in c or "ago" in c or "since" in c):
        return "f.mins_since_out", None
    if "log" in c and ("minute" in c or "ago" in c or "since" in c):
        if "fail" in c:
            return "f.mins_since_fail", None
        return "f.mins_since_login", None

    # --- Built-in facts ---
    if "confirmed" in c and "fraud" in c:
        return "counterparty.confirmed_fraud", None
    if "never paid" in c or ("payee" in c and "new" in c):
        return "counterparty.is_new", None
    if ("days ago" in c or "how many days" in c) and ("first paid" in c or "payee" in c):
        return "counterparty.first_seen_days", None
    if ("percentage" in c or "percent" in c) and ("monthly" in c or "average" in c):
        return "txn.amount_pct_of_monthly_avg", None
    if ("usual city" in c or "home city" in c or "usual district" in c or "home district" in c) and (
        "made" in c or "same" in c or "place" in c or "where" in c or "home" in c or "exactly" in c or "geo of the event" in c
    ):
        return "txn.geo_is_home", None
    if "hour" in c and "dhaka" in c:
        return "txn.hour", None
    if ("available balance" in c or "could still spend" in c or "spendable" in c):
        return "account.balance", None

    # --- Event fields ---
    if "average monthly" in c:
        return "event.customer.avg_monthly_out", None
    if "last active" in c:
        return "event.customer.last_active_days", None
    if ("account" in c and "opened" in c) or "account age" in c:
        return "event.customer.account_age_days", None
    if "age band" in c or "aged " in c:
        return "event.customer.age_band", None
    if "segment" in c or any(s in c for s in ("elderly customer", "student customer", "salaried customer", "business customer")):
        return "event.customer.segment", None
    if "usual city" in c or "home city" in c or "usual district" in c or "home district" in c:
        return "event.customer.home_geo", None
    if "merchant" in c and "country" in c:
        return "event.merchant.country", None
    if "merchant" in c and ("category" in c or "sells" in c):
        return "event.merchant.category", None
    if "merchant" in c:
        return "event.merchant.id", None
    if "entry mode" in c or "point of sale" in c or "card was used" in c:
        return "event.entry_mode", None
    if "card" in c:
        return "event.card_id", None
    if "biller" in c or "kind of bill" in c:
        return "event.biller_category", None
    if "rail" in c or "sent by " in c:
        return "event.rail", None
    if "memo" in c:
        return "event.memo", None
    if "agent" in c:
        return "event.agent_id", None
    if "source country" in c or "remittance came from" in c:
        return "event.source_country", None
    if "paid the salary" in c or "salary source" in c:
        return "event.source", None
    if "reset" in c and "method" in c:
        return "event.method", None
    if "login" in c and ("worked" in c or "succeed" in c):
        return "event.success", None
    if "payee" in c and "bank" in c:
        return "event.counterparty.bank", None
    if "payee" in c and "name" in c:
        return "event.counterparty.name", None
    if "payee" in c and "account" in c:
        return "event.counterparty.account_id", None
    if "device" in c:
        return "event.device_id", None
    if "where this event" in c or "city or district where" in c:
        return "event.geo", None
    if "amount" in c:
        return "event.amount", None
    if "event is " in c or "it's a " in c or "it is a " in c or "it's an " in c or "it is an " in c or "event type" in c:
        return "event.type", None
    return None, None


def _infer_unknown_fact(low: str, win: int | None) -> str | None:
    """Emit an explicit unknown.<slug> only for structured §1.7 clauses lacking a table keyword."""
    if win is not None and "minutes before" in low:
        return f"unknown.window_{win}m"
    m = re.match(
        r"^(?:the\s+(?:customer'?s|payee'?s|account'?s|merchant'?s|card'?s|transaction'?s)\s+([a-z][a-z0-9_ ]{1,40}?))"
        r"\s+(?:is\s+(?:missing\s+or\s+null|more\s+than|less\s+than|at\s+(?:least|most)|not\s+equal|something\s+other|(?:one|none)\s+of)|equals\b)",
        low,
    )
    if m:
        slug = re.sub(r"[^a-z0-9]+", "_", m.group(1).strip()).strip("_")
        if slug:
            return f"unknown.{slug}"
    return None


def _parse_leaf(clause: str) -> dict[str, Any] | None:
    raw = clause.strip(" .,;:")
    if not raw:
        return None
    unq = _strip_quotes(raw)
    low = unq.lower()
    quotes = _extract_quotes(raw)

    # Negation wrapper: "it is not the case that ..."
    m_not = re.match(r"^it\s+is\s+not\s+the\s+case\s+that\s+(.*)$", raw, flags=re.I | re.S)
    if m_not:
        inner = _parse_group(m_not.group(1))
        return {"not": inner} if inner is not None else None

    if "all of an empty list of conditions" in low:
        return {"all": []}
    if "empty list of conditions" in low:
        return {"any": []}

    fact, win = _identify_fact(low)
    if fact is None:
        fact = _infer_unknown_fact(low, win)
        if fact is None:
            return None

    # Special shorthand boolean facts
    if (
        fact == "counterparty.is_new"
        and "the number" not in low
        and "the string" not in low
        and not quotes
    ):
        if re.search(r"\bequals\s+false\b|\bis\s+false\b|\bthe\s+boolean\s+false\b", low) or "not" in low:
            return {"fact": "counterparty.is_new", "op": "eq", "value": False}
        if (
            re.search(r"\bequals\s+true\b|\bis\s+true\b|\bthe\s+boolean\s+true\b|\bnever\s+paid\b", low)
            or "is new" in low
            or "new payee" in low
        ):
            return {"fact": "counterparty.is_new", "op": "eq", "value": True}
        return {"fact": "counterparty.is_new", "op": "eq", "value": False}

    if fact == "txn.geo_is_home" and "the number" not in low and not quotes:
        val = not bool(re.search(r"\bnot\b|\boutside\b|\bdifferent\b", low))
        return {"fact": "txn.geo_is_home", "op": "eq", "value": val}

    if fact == "counterparty.confirmed_fraud" and "the number" not in low and not quotes:
        val = not bool(re.search(r"\bnot\b|\bfalse\b", low))
        return {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": val}

    # is_missing
    if "missing or null" in low:
        return {"fact": fact, "op": "is_missing", "value": None}

    # contains_any
    if "contains any of these" in low:
        if "empty list" in low:
            return {"fact": fact, "op": "contains_any", "value": []}
        return {"fact": fact, "op": "contains_any", "value": quotes}

    # Empty list in / not_in
    if "none of an empty list" in low:
        return {"fact": fact, "op": "not_in", "value": []}
    if "one of an empty list" in low:
        return {"fact": fact, "op": "in", "value": []}

    # Explicit typed mismatch values ("the number 1", 'the string "7000"')
    m_num_type = re.search(r"\bthe\s+number\s+(-?\d+)\b", low)
    if m_num_type:
        op = "neq" if ("not equal" in low or "something other than" in low) else "eq"
        return {"fact": fact, "op": op, "value": int(m_num_type.group(1))}

    m_str_type = re.search(r'\bthe\s+string\s+"((?:[^"\\]|\\.)*)"', raw, flags=re.I)
    if m_str_type:
        op = "neq" if ("not equal" in low or "something other than" in low) else "eq"
        val = m_str_type.group(1).replace('\\"', '"').replace("\\\\", "\\")
        return {"fact": fact, "op": op, "value": val}

    # List operators: is one of / is none of
    if "none of" in low or "one of" in low:
        op = "not_in" if "none of" in low else "in"
        if quotes:
            return {"fact": fact, "op": op, "value": quotes}
        vals = _extract_enum_values(fact, low)
        if vals:
            return {"fact": fact, "op": op, "value": vals}
        nums = _extract_threshold_ints(low, win)
        if nums:
            return {"fact": fact, "op": op, "value": nums}
        return None

    # Numeric comparisons (gt, gte, lt, lte, eq, neq)
    nums = _extract_threshold_ints(low, win)
    if nums and not quotes and fact != "event.customer.age_band":
        target = nums[-1]
        if "not equal to" in low or "something other than" in low:
            return {"fact": fact, "op": "neq", "value": target}
        if re.search(r"\bat\s+least\b|\bor\s+more\b", low):
            return {"fact": fact, "op": "gte", "value": target}
        if re.search(r"\bno\s+more\s+than\b|\bat\s+most\b|\bor\s+less\b", low):
            return {"fact": fact, "op": "lte", "value": target}
        if re.search(r"\bmore\s+than\b", low):
            return {"fact": fact, "op": "gt", "value": target}
        if re.search(r"\bless\s+than\b", low):
            return {"fact": fact, "op": "lt", "value": target}
        return {"fact": fact, "op": "eq", "value": target}

    # Quoted scalar string eq / neq
    if len(quotes) == 1:
        op = "neq" if ("not equal to" in low or "something other than" in low) else "eq"
        return {"fact": fact, "op": op, "value": quotes[0]}

    # Boolean eq / neq
    if re.search(r"\btrue\b|\bfalse\b", low):
        bval = "true" in low
        op = "neq" if ("not equal to" in low or "something other than" in low) else "eq"
        return {"fact": fact, "op": op, "value": bval}

    # Enum scalar eq / neq
    evals = _extract_enum_values(fact, low)
    if len(evals) == 1:
        op = "neq" if ("not equal to" in low or "something other than" in low) else "eq"
        return {"fact": fact, "op": op, "value": evals[0]}

    return None


def _extract_threshold_ints(low: str, win: int | None) -> list[int]:
    all_nums = [int(m.group(0)) for m in re.finditer(r"(?<![A-Za-z0-9_])-?\d+(?![A-Za-z0-9_])", low)]
    # Remove the window length (e.g. "in the 10 minutes before") and feature-definition constants (10000 in dev_big_60m, 100 in small_card_10m)
    out = list(all_nums)
    if win is not None and win in out and len(out) > 1:
        out.remove(win)
    return out


def _extract_enum_values(fact: str, low: str) -> list[str]:
    out: list[str] = []
    if fact == "event.type":
        for phrase, code in _TYPE_SYNONYMS:
            if phrase in low and code not in out:
                out.append(code)
    elif fact == "event.rail":
        for r in RAILS:
            if r.lower() in low and r not in out:
                out.append(r)
    elif fact == "event.customer.segment":
        for phrase, code in _SEGMENT_SYNONYMS:
            if phrase in low and code not in out:
                out.append(code)
    elif fact == "event.customer.age_band":
        for phrase, code in _AGE_SYNONYMS:
            if phrase in low and code not in out:
                out.append(code)
    elif fact == "event.entry_mode":
        if "online" in low:
            out.append("ONLINE")
        if "pos" in low or "point of sale" in low:
            out.append("POS")
    elif fact == "event.verdict":
        for v in VERDICTS:
            if v.lower() in low:
                out.append(v)
    return out


def _parse_group(cond_text: str, depth: int = 0) -> dict[str, Any] | None:
    if depth >= 5:
        return None
    s = cond_text.strip(" .,;")
    if not s:
        return None
    low = _strip_quotes(s).lower()

    # Strip leading group introducers ("any one of these is the case:", "all of these:", "three things come together:")
    m_any_hdr = re.match(
        r"^(?:any\s+one\s+of\s+these(?:\s+is\s+the\s+case)?|either\s+of\s+these|at\s+least\s+one\s+of\s+these)\s*:\s*(.*)$",
        s,
        flags=re.I | re.S,
    )
    if m_any_hdr:
        body = m_any_hdr.group(1)
        parts = _split_top(body, ";")
        if len(parts) < 2:
            parts = _split_top(body, "or")
        parsed = [_parse_group(p, depth + 1) for p in parts]
        return {"any": parsed} if parsed and all(parsed) else None

    m_all_hdr = re.match(
        r"^(?:(?:two|three|four|five|\d+)\s+things(?:\s+come\s+together)?|all\s+of\s+these(?:\s+are\s+the\s+case)?)\s*:\s*(.*)$",
        s,
        flags=re.I | re.S,
    )
    if m_all_hdr:
        s = m_all_hdr.group(1)

    semi_parts = _split_top(s, ";")
    if len(semi_parts) >= 2:
        parsed = [_parse_group(p, depth + 1) for p in semi_parts]
        if all(parsed):
            return {"all": parsed}

    # Check "either <A> or <B>" when entire group starts with either
    m_either = re.match(r"^either\s+(.*)$", s, flags=re.I | re.S)
    if m_either and ", and " not in low:
        or_parts = _split_top(m_either.group(1), "or")
        if len(or_parts) >= 2:
            parsed = [_parse_group(p, depth + 1) for p in or_parts]
            if all(parsed):
                return {"any": parsed}

    # Split on ", and " / " and on top of ... "
    and_parts = re.split(
        r",\s+and\s+(?:on\s+top\s+of\s+(?:both|all)\s+of\s+those\s*,?\s*)?|\s+and\s+on\s+top\s+of\s+(?:both|all)\s+of\s+those\s*,?\s*",
        s,
        flags=re.I,
    )
    if len(and_parts) == 1 and " and " in low and "between " not in low:
        # Try plain " and " split ONLY if every resulting piece parses cleanly as a clause/group
        cand_parts = re.split(r"\s+and\s+", s, flags=re.I)
        if len(cand_parts) >= 2:
            parsed = [_parse_group(p, depth + 1) for p in cand_parts]
            if all(parsed):
                return {"all": parsed}
    elif len(and_parts) >= 2:
        # Note: the first pieces before ", and " might themselves be comma-separated items in a 3-item list ("A, B, and C")
        expanded: list[str] = []
        for idx, chunk in enumerate(and_parts):
            if idx == 0 and ", " in chunk and "ignoring case" not in chunk.lower() and "one of" not in chunk.lower() and "none of" not in chunk.lower():
                sub = [p.strip() for p in chunk.split(", ") if p.strip()]
                if len(sub) >= 2 and all(_parse_group(p, depth + 1) is not None for p in sub):
                    expanded.extend(sub)
                    continue
            expanded.append(chunk)
        parsed = [_parse_group(p, depth + 1) for p in expanded]
        if all(parsed):
            return {"all": parsed}

    # Split on ", or " / " or "
    or_parts = _split_top(s, "or")
    if len(or_parts) >= 2:
        parsed = [_parse_group(p, depth + 1) for p in or_parts]
        if all(parsed):
            return {"any": parsed}

    return _parse_leaf(s)


def _split_top(text: str, conj: str) -> list[str]:
    if conj not in ("or", ";"):
        return [text]
    # Mask parenthetical explanations (...) and double-quoted strings "..." so we never split inside them
    masked = list(text)
    in_quote = False
    paren_depth = 0
    i = 0
    while i < len(masked):
        ch = masked[i]
        if ch == "\\" and in_quote and i + 1 < len(masked):
            masked[i] = "_"
            masked[i + 1] = "_"
            i += 2
            continue
        if ch == '"':
            in_quote = not in_quote
            masked[i] = "_"
        elif in_quote:
            masked[i] = "_"
        elif ch == "(":
            paren_depth += 1
            masked[i] = "_"
        elif ch == ")" and paren_depth > 0:
            paren_depth -= 1
            masked[i] = "_"
        elif paren_depth > 0:
            masked[i] = "_"
        i += 1
    mask_str = "".join(masked)

    if conj == ";":
        spans = [m.span() for m in re.finditer(r"\s*;\s*", mask_str)]
    else:
        pattern = re.compile(
            r",\s+or\s+|\s+or\s+(?!more\b|less\b|null\b|bill\s+payments?\b|card\s+payments?\b|mfs\s+cash-outs?\b|logins?\b|transfers?\b|district\b|at\s+another\b|a\s+point\s+of\s+sale\b)",
            flags=re.I,
        )
        spans = [m.span() for m in pattern.finditer(mask_str)]
    if not spans:
        return [text]
    out: list[str] = []
    prev = 0
    for start, end in spans:
        piece = text[prev:start].strip()
        if conj == "or":
            piece = re.sub(r"^either\s+", "", piece, flags=re.I)
        if piece:
            out.append(piece)
        prev = end
    tail = text[prev:].strip()
    if conj == "or":
        tail = re.sub(r"^either\s+", "", tail, flags=re.I)
    if tail:
        out.append(tail)
    return out


def fallback_parse_rule(rule: dict[str, Any]) -> dict[str, Any] | None:
    """Attempt deterministic §1.7 compilation of one rule; returns compiled dict or None."""
    raw_text = rule.get("text")
    rid = rule.get("id")
    if not isinstance(raw_text, str) or not isinstance(rid, str):
        return None
    text = normalize_rule_prose(raw_text)
    outcome = _parse_outcome(text)
    if outcome is None:
        return None
    decision, reason, freeze, stop = outcome
    cond_str = _isolate_condition_text(text)
    when = _parse_group(cond_str)
    if when is None:
        return None
    return {
        "id": rid,
        "when": when,
        "then": {"decision": decision, "reason": reason, "freeze": freeze},
        "stop": stop,
    }
