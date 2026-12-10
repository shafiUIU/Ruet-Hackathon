"""The Rule Language keyword table (Rule Language §2), as data.

One source of truth: the feature engine computes from FEATURES, and the LLM
prompt is rendered from the same entries, so the two can never disagree.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

OUT4 = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")
MONEY_IN = ("SALARY_CREDIT", "REMITTANCE_IN")
MONEY_OUT = OUT4
MONEY = MONEY_IN + MONEY_OUT

EVENT_TYPES = (
    "ANALYST_VERDICT", "BENEFICIARY_ADD", "BILL_PAY", "CARD_TXN", "DEVICE_CHANGE",
    "LOGIN", "MFS_CASHOUT", "PASSWORD_RESET", "REMITTANCE_IN", "RULES_UPDATE",
    "SALARY_CREDIT", "SESSION_END", "SESSION_START", "SIM_SWAP", "TRANSFER",
)

RAILS = ("NPSB", "BEFTN", "RTGS", "INTERNAL")
SEGMENTS = ("STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL")
AGE_BANDS = ("18-25", "26-35", "36-45", "46-59", "60+")
ENTRY_MODES = ("ONLINE", "POS")
VERDICTS = ("FRAUD", "LEGIT")
DECISIONS = ("APPROVE", "HOLD", "DECLINE")
REASONS = (
    "ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM",
    "CARD_TESTING", "DORMANT_REACTIVATION", "NONE",
)
ENUM_STRINGS = frozenset(
    EVENT_TYPES + RAILS + SEGMENTS + AGE_BANDS + ENTRY_MODES + VERDICTS
)

PLAIN_TYPE = {
    "TRANSFER": "transfer", "MFS_CASHOUT": "MFS cash-out", "CARD_TXN": "card payment",
    "BILL_PAY": "bill payment", "LOGIN": "login", "DEVICE_CHANGE": "device change",
    "SIM_SWAP": "SIM swap", "PASSWORD_RESET": "password reset",
    "BENEFICIARY_ADD": "beneficiary add", "SALARY_CREDIT": "salary credit",
    "REMITTANCE_IN": "incoming remittance", "ANALYST_VERDICT": "analyst verdict",
}

# --------------------------------------------------------------------------- event fields
EVENT_FIELDS = {
    "event.type": "the event type (TRANSFER, MFS_CASHOUT, CARD_TXN, BILL_PAY, LOGIN, ...)",
    "event.amount": "the amount in whole Taka (money events)",
    "event.account_id": "the customer's own account (money events)",
    "event.customer.id": "the customer",
    "event.customer.segment": "segment: STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY or GENERAL",
    "event.customer.age_band": "age band STRING: \"18-25\",\"26-35\",\"36-45\",\"46-59\",\"60+\"",
    "event.customer.account_age_days": "days since the account was opened",
    "event.customer.last_active_days": "days since the customer was last active before tonight",
    "event.customer.avg_monthly_out": "customer's average monthly outgoing amount in Taka",
    "event.customer.home_geo": "customer's usual city or district",
    "event.geo": "where this event was made (transfer, MFS cash-out, login)",
    "event.device_id": "the device used (transfer, login, password reset)",
    "event.rail": "transfer rail: NPSB, BEFTN, RTGS or INTERNAL",
    "event.memo": "free text the customer wrote on a transfer or MFS cash-out",
    "event.counterparty.account_id": "the payee's account (transfer)",
    "event.counterparty.bank": "the payee's bank (transfer)",
    "event.counterparty.name": "the payee's name (transfer)",
    "event.counterparty.first_seen": "date this customer first paid this payee, or null (transfer)",
    "event.agent_id": "the MFS agent who paid the cash out",
    "event.card_id": "the card used (card payment)",
    "event.merchant.id": "the merchant (card payment)",
    "event.merchant.category": "what the merchant sells, e.g. GROCERY (card payment)",
    "event.merchant.country": "merchant's country, e.g. BD (card payment)",
    "event.entry_mode": "how the card was used: ONLINE or POS",
    "event.biller_category": "kind of bill, e.g. ELECTRICITY (bill payment)",
    "event.source": "who paid the salary (salary credit)",
    "event.source_country": "where the remittance came from",
    "event.success": "whether the login worked (login)",
    "event.old_device_id": "device before the change",
    "event.new_device_id": "device after the change",
    "event.method": "how the password was reset, e.g. SMS_OTP, CALL_CENTER",
    "event.beneficiary.account_id": "account saved as a payee (beneficiary add)",
    "event.beneficiary.bank": "saved payee's bank",
    "event.beneficiary.name": "saved payee's name",
    "event.ref_seq": "seq of the earlier event a verdict is about",
    "event.verdict": "FRAUD or LEGIT (analyst verdict)",
}

# --------------------------------------------------------------------------- built-in facts
BUILTINS = {
    "account.balance": "what the customer could still spend from account_id just before this event (money-out only)",
    "txn.hour": "hour on a Dhaka clock when the event happened, 0-23 (money-out only)",
    "txn.geo_is_home": "boolean: geo is exactly customer.home_geo (money-out events with a geo)",
    "txn.amount_pct_of_monthly_avg": "floor(amount*100/max(1,avg_monthly_out)) (money-out only)",
    "counterparty.is_new": "boolean: a transfer to a payee this customer has never paid before (first_seen is null). Transfers only",
    "counterparty.first_seen_days": "days ago (Dhaka calendar) the customer first paid this payee; missing if never. Transfers only",
    "counterparty.confirmed_fraud": "boolean: analysts confirmed this payee as a fraudster (FRAUD verdict on an earlier transfer to it). Transfers only",
    "counterparty.mins_since_beneficiary_add": "full minutes since this customer last added this payee as a beneficiary; missing if never. Transfers only",
}


# --------------------------------------------------------------------------- features
@dataclass(frozen=True)
class Feature:
    name: str
    kind: str                      # count | distinct | sum | max | last | since
    types: tuple
    key: str                       # account_id | customer.id | card_id | device_id | counterparty.account_id
    window: int | None = None      # minutes; None = whole night so far
    include_current: bool = False
    field: str | None = None       # value read for distinct / sum / max / last
    filt: Callable[[dict], bool] | None = None
    filt_text: str = ""

    @property
    def default(self):
        return 0 if self.kind in ("count", "distinct", "sum") else None


def _get(e: dict, path: str):
    cur = e
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _failed(e):
    return e.get("success") is False


def _succeeded(e):
    return e.get("success") is True


FEATURES: dict[str, Feature] = {}


def _add(f: Feature):
    FEATURES[f.name] = f


_add(Feature("f.agents_90m", "distinct", ("MFS_CASHOUT",), "account_id", 90, True, "agent_id"))
_add(Feature("f.bills_20m", "count", ("BILL_PAY",), "account_id", 20))
_add(Feature("f.card_30m", "count", ("CARD_TXN",), "card_id", 30))
_add(Feature("f.card_cnt_5m", "count", ("CARD_TXN",), "card_id", 5))
_add(Feature("f.card_count_10m", "count", ("CARD_TXN",), "card_id", 10))
_add(Feature("f.card_max_120m", "max", ("CARD_TXN",), "card_id", 120, True, "amount"))
_add(Feature("f.card_max_30m", "max", ("CARD_TXN",), "card_id", 30, False, "amount"))
_add(Feature("f.card_txn_15m", "count", ("CARD_TXN",), "card_id", 15))
_add(Feature("f.cash_count_60m", "count", ("MFS_CASHOUT",), "customer.id", 60))
_add(Feature("f.cash_max_45m", "max", ("MFS_CASHOUT",), "account_id", 45, False, "amount"))
_add(Feature("f.cashouts_10m", "count", ("MFS_CASHOUT",), "account_id", 10))
_add(Feature("f.cp_senders_30m", "distinct", ("TRANSFER",), "counterparty.account_id", 30, True, "account_id"))
_add(Feature("f.cust_amt_60m", "sum", ("TRANSFER", "LOGIN"), "customer.id", 60, False, "amount"))
_add(Feature("f.dev_big_60m", "count", ("TRANSFER", "MFS_CASHOUT"), "device_id", 60,
             filt=lambda e: isinstance(e.get("amount"), int) and not isinstance(e.get("amount"), bool) and e["amount"] >= 10000,
             filt_text="whose amount is at least 10000"))
_add(Feature("f.dev_fail_30m", "count", ("LOGIN",), "device_id", 30, filt=_failed, filt_text="whose success is false"))
_add(Feature("f.dev_people_60m", "distinct", ("LOGIN", "TRANSFER"), "device_id", 60, False, "customer.id"))
_add(Feature("f.devices_60m", "distinct", ("LOGIN",), "customer.id", 60, False, "device_id"))
_add(Feature("f.failed_25m", "count", ("LOGIN",), "customer.id", 25, filt=_failed, filt_text="whose success is false (failed logins)"))
for _n in (20, 30, 45, 60):
    _add(Feature(f"f.failed_logins_{_n}m", "count", ("LOGIN",), "customer.id", _n, filt=_failed,
                 filt_text="whose success is false (failed logins)"))
_add(Feature("f.last_memo", "last", ("TRANSFER",), "account_id", None, False, "memo"))
_add(Feature("f.last_out_memo", "last", ("TRANSFER", "MFS_CASHOUT"), "account_id", None, False, "memo"))
_add(Feature("f.last_reset_method", "last", ("PASSWORD_RESET",), "customer.id", None, False, "method"))
_add(Feature("f.mins_since_device_change", "since", ("DEVICE_CHANGE",), "customer.id"))
_add(Feature("f.mins_since_fail", "since", ("LOGIN",), "customer.id", filt=_failed, filt_text="whose success is false (failed login)"))
_add(Feature("f.mins_since_login", "since", ("LOGIN",), "customer.id", filt=_succeeded, filt_text="whose success is true (successful login)"))
_add(Feature("f.mins_since_out", "since", OUT4, "account_id"))
_add(Feature("f.mins_since_reset", "since", ("PASSWORD_RESET",), "customer.id"))
_add(Feature("f.mins_since_sim_swap", "since", ("SIM_SWAP",), "customer.id"))
_add(Feature("f.new_device", "last", ("DEVICE_CHANGE",), "customer.id", None, False, "new_device_id"))
_add(Feature("f.out_cnt_60m", "count", OUT4, "account_id", 60))
for _n in (10, 15, 20, 25, 30):
    _add(Feature(f"f.out_count_{_n}m", "count", OUT4, "account_id", _n))
_add(Feature("f.out_new_sum_90m", "sum", ("TRANSFER",), "account_id", 90, False, "amount",
             filt=lambda e: _get(e, "counterparty.first_seen") is None,
             filt_text="whose counterparty.first_seen is missing or null (payee never paid before)"))
_add(Feature("f.out_sum_30m_inc", "sum", OUT4, "account_id", 30, True, "amount"))
for _n in (15, 30, 60, 90):
    _add(Feature(f"f.out_sum_{_n}m", "sum", OUT4, "account_id", _n, False, "amount"))
_add(Feature("f.payers_60m", "distinct", ("TRANSFER",), "counterparty.account_id", 60, False, "account_id"))
_add(Feature("f.senders_15m", "distinct", ("TRANSFER",), "counterparty.account_id", 15, True, "account_id"))
_add(Feature("f.senders_to_cp_60m", "distinct", ("TRANSFER",), "counterparty.account_id", 60, True, "account_id"))
_add(Feature("f.small_card_10m", "count", ("CARD_TXN",), "card_id", 10,
             filt=lambda e: isinstance(e.get("amount"), int) and not isinstance(e.get("amount"), bool) and e["amount"] <= 100,
             filt_text="whose amount is at most 100"))
_add(Feature("f.tr_max_60m", "max", ("TRANSFER",), "account_id", 60, False, "amount"))

KEY_TEXT = {
    "account_id": "the same account (account_id)",
    "customer.id": "the same customer (customer.id)",
    "card_id": "the same card (card_id)",
    "device_id": "the same device (device_id)",
    "counterparty.account_id": "the same payee account (counterparty.account_id)",
}
KIND_TEXT = {
    "count": "Number of",
    "distinct": "Number of different values of event.{field} among",
    "sum": "Sum of event.{field} over",
    "max": "Largest event.{field} among",
    "last": "The event.{field} of the latest earlier event among",
    "since": "Whole minutes since the latest earlier event among",
}


def describe_feature(f: Feature) -> str:
    types = ", ".join(f"{PLAIN_TYPE[t]}s ({t})" for t in f.types)
    head = KIND_TEXT[f.kind].format(field=f.field)
    if f.kind in ("last", "since"):
        parts = [f"{head} {types} of {KEY_TEXT[f.key]}"]
    else:
        parts = [f"{head} earlier {types} of {KEY_TEXT[f.key]}"]
    if f.filt_text:
        parts.append(f.filt_text)
    if f.window is not None:
        parts.append(f"in the {f.window} minutes before this event (both ends included)")
        parts.append(
            "CURRENT EVENT ALSO COUNTS if it qualifies"
            if f.include_current
            else "current event does NOT count"
        )
    if f.kind == "last":
        parts.append(f"missing if none or if that event has no event.{f.field}")
    else:
        parts.append(f"{f.default if f.default is not None else 'missing'} if none")
    return "; ".join(parts) + "."


FACT_KEYWORDS = frozenset(BUILTINS) | frozenset(FEATURES)  # names echoed in `facts`
ALL_KEYWORDS = FACT_KEYWORDS | frozenset(EVENT_FIELDS)


def render_keyword_table() -> str:
    """Compact token-efficient keyword table for the LLM compiler prompt."""
    lines = ["EVENT FIELDS (event.<path>; absent/null=missing):"]
    lines += [f"{k}: {v}" for k, v in EVENT_FIELDS.items()]
    lines.append("\nBUILT-IN FACTS:")
    lines += [f"{k}: {v}" for k, v in BUILTINS.items()]
    lines.append(
        "\nFEATURES (OUT4=TRANSFER,MFS_CASHOUT,CARD_TXN,BILL_PAY; win_m=inclusive [t-W,t]; inc=Y means current event ALSO counts):"
    )
    lines.append("name|kind|types|key|win_m|inc|field|filter|empty")
    for f in FEATURES.values():
        t_str = "OUT4" if f.types == OUT4 else ",".join(f.types)
        w_str = "" if f.window is None else str(f.window)
        inc_str = "Y" if f.include_current else "N"
        fld = f.field or ""
        flt = f.filt_text or ""
        emp = "0" if f.default == 0 else "missing"
        lines.append(f"{f.name}|{f.kind}|{t_str}|{f.key}|{w_str}|{inc_str}|{fld}|{flt}|{emp}")
    return "\n".join(lines)
