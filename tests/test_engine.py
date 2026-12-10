"""Unit tests for all 8 built-ins, 49 features, strict operators, and multi-rule evaluation."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.engine import (
    CompiledRule,
    HistoryEntry,
    build_ruleset,
    compute_facts,
    eval_condition,
    evaluate_ruleset,
)
from app.keywords import BUILTINS, FEATURES

DHAKA = timezone(timedelta(hours=6))


def _ts(hhmm: str, day: int = 10) -> tuple[datetime, int]:
    h, m = map(int, hhmm.split(":"))
    dt = datetime(2026, 12, day, h, m, 0, tzinfo=DHAKA)
    return dt, int(dt.timestamp())


def _cust(cid="C-1", avg=20000, home="Dhaka"):
    return {
        "id": cid,
        "segment": "SALARIED",
        "age_band": "26-35",
        "account_age_days": 500,
        "last_active_days": 2,
        "avg_monthly_out": avg,
        "home_geo": home,
    }


def _transfer(
    seq: int,
    hhmm: str,
    amount: int = 5000,
    acc: str = "A-1",
    cid: str = "C-1",
    cp: str = "X-1",
    first_seen: str | None = None,
    geo: str = "Dhaka",
    dev: str = "D-1",
    memo: str | None = "test",
    day: int = 10,
) -> tuple[dict, datetime, int]:
    dt, sec = _ts(hhmm, day)
    ev = {
        "session_id": "S-1",
        "seq": seq,
        "type": "TRANSFER",
        "ts": dt.isoformat(),
        "received_at": dt.isoformat(),
        "customer": _cust(cid=cid),
        "account_id": acc,
        "amount": amount,
        "rail": "NPSB",
        "device_id": dev,
        "geo": geo,
        "counterparty": {
            "account_id": cp,
            "bank": "Bank B",
            "name": "Payee",
            "first_seen": first_seen,
        },
        "memo": memo,
    }
    return ev, dt, sec


def test_strict_operators_and_missing_semantics():
    ev, _, _ = _transfer(1, "22:00", amount=1000, memo="জরুরি Cash payment")
    facts = {"counterparty.is_new": True, "f.mins_since_sim_swap": None}

    # Strict types: bool != int
    assert eval_condition({"fact": "counterparty.is_new", "op": "eq", "value": True}, ev, facts) is True
    assert eval_condition({"fact": "counterparty.is_new", "op": "eq", "value": 1}, ev, facts) is False
    # neq with type mismatch -> False!
    assert eval_condition({"fact": "counterparty.is_new", "op": "neq", "value": 1}, ev, facts) is False
    assert eval_condition({"fact": "counterparty.is_new", "op": "neq", "value": False}, ev, facts) is True

    # Missing fact: all ops except is_missing return False (including neq & not_in)
    assert eval_condition({"fact": "f.mins_since_sim_swap", "op": "is_missing", "value": None}, ev, facts) is True
    assert eval_condition({"fact": "f.mins_since_sim_swap", "op": "neq", "value": 10}, ev, facts) is False
    assert eval_condition({"fact": "f.mins_since_sim_swap", "op": "not_in", "value": [10]}, ev, facts) is False
    assert eval_condition({"fact": "f.mins_since_sim_swap", "op": "not_in", "value": []}, ev, facts) is False
    # Surrounding not turns False into True
    assert eval_condition({"not": {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}}, ev, facts) is True

    # Unknown keyword -> missing
    assert eval_condition({"fact": "unknown.risk_score", "op": "is_missing"}, ev, facts) is True
    assert eval_condition({"fact": "unknown.risk_score", "op": "gt", "value": 0}, ev, facts) is False

    # Empty string is present, not missing
    ev_empty_memo = dict(ev, memo="")
    assert eval_condition({"fact": "event.memo", "op": "is_missing"}, ev_empty_memo, facts) is False
    assert eval_condition({"fact": "event.memo", "op": "contains_any", "value": [""]}, ev_empty_memo, facts) is True

    # in / not_in empty arrays and mixed types
    assert eval_condition({"fact": "event.rail", "op": "in", "value": []}, ev, facts) is False
    assert eval_condition({"fact": "event.rail", "op": "not_in", "value": []}, ev, facts) is True
    assert eval_condition({"fact": "event.amount", "op": "in", "value": ["1000", True]}, ev, facts) is False
    assert eval_condition({"fact": "event.amount", "op": "not_in", "value": ["1000", True]}, ev, facts) is True

    # contains_any: Unicode NFC + lowercasing + Bangla
    # Decomposed NFD vs NFC
    assert eval_condition({"fact": "event.memo", "op": "contains_any", "value": ["cash"]}, ev, facts) is True
    assert eval_condition({"fact": "event.memo", "op": "contains_any", "value": ["জরুরি"]}, ev, facts) is True
    assert eval_condition({"fact": "event.memo", "op": "contains_any", "value": []}, ev, facts) is False
    assert eval_condition({"fact": "event.amount", "op": "contains_any", "value": ["1000"]}, ev, facts) is False

    # Empty all -> True, empty any -> False
    assert eval_condition({"all": []}, ev, facts) is True
    assert eval_condition({"any": []}, ev, facts) is False


def test_all_8_builtins_and_large_integers():
    # Midnight rollover on Dhaka calendar (2026-12-11 00:15 +06:00)
    ev, dt, sec = _transfer(
        5, "00:15", amount=10**12, first_seen="2026-12-09", geo="Rajshahi", day=11
    )
    ev["customer"]["avg_monthly_out"] = 0  # max(1, 0) = 1
    _, ben_sec = _ts("00:02", day=11)

    facts = compute_facts(
        tuple(BUILTINS.keys()),
        ev,
        dt,
        sec,
        available_balance=5 * 10**12,
        history=[],
        confirmed_fraud_payees={"X-1"},
        last_beneficiary_add={("C-1", "X-1"): ben_sec},
    )
    assert facts["account.balance"] == 5 * 10**12
    assert facts["txn.hour"] == 0
    assert facts["txn.geo_is_home"] is False
    assert facts["txn.amount_pct_of_monthly_avg"] == (10**12) * 100
    assert facts["counterparty.is_new"] is False
    assert facts["counterparty.first_seen_days"] == 2
    assert facts["counterparty.confirmed_fraud"] is True
    assert facts["counterparty.mins_since_beneficiary_add"] == 13

    # Non-transfer (BILL_PAY): counterparty.* and txn.geo_is_home must be None
    bill = {
        "session_id": "S-1",
        "seq": 6,
        "type": "BILL_PAY",
        "ts": dt.isoformat(),
        "received_at": dt.isoformat(),
        "customer": _cust(avg=1000),
        "account_id": "A-1",
        "amount": 250,
        "biller_category": "ELECTRICITY",
    }
    bf = compute_facts(tuple(BUILTINS.keys()), bill, dt, sec, 5000, [], {"X-1"}, {})
    assert bf["account.balance"] == 5000
    assert bf["txn.hour"] == 0
    assert bf["txn.geo_is_home"] is None
    assert bf["txn.amount_pct_of_monthly_avg"] == 25
    assert bf["counterparty.is_new"] is None
    assert bf["counterparty.first_seen_days"] is None
    assert bf["counterparty.confirmed_fraud"] is None
    assert bf["counterparty.mins_since_beneficiary_add"] is None


def test_all_49_features_semantics_and_include_current():
    assert len(FEATURES) == 49

    history: list[HistoryEntry] = []

    def push(ev, sec):
        history.append(HistoryEntry(ev["seq"], sec, ev))

    # Build a rich history between 22:00 and 22:55
    _, t_2200 = _ts("22:00")
    push({"seq": 2, "type": "LOGIN", "customer": _cust(), "device_id": "D-1", "geo": "Dhaka", "success": False}, t_2200)
    _, t_2220 = _ts("22:20")
    push({"seq": 3, "type": "LOGIN", "customer": _cust(), "device_id": "D-2", "geo": "Dhaka", "success": True}, t_2220)
    _, t_2230 = _ts("22:30")
    push({"seq": 4, "type": "DEVICE_CHANGE", "customer": _cust(), "old_device_id": "D-1", "new_device_id": "D-2"}, t_2230)
    _, t_2235 = _ts("22:35")
    push({"seq": 5, "type": "PASSWORD_RESET", "customer": _cust(), "device_id": "D-2", "method": "CALL_CENTER"}, t_2235)
    _, t_2240 = _ts("22:40")
    push({"seq": 6, "type": "SIM_SWAP", "customer": _cust()}, t_2240)

    tr1, _, t_2245 = _transfer(7, "22:45", amount=12000, acc="A-1", cp="X-9", first_seen=None, dev="D-2", memo="first")
    push(tr1, t_2245)
    # Latest transfer has memo=None -> f.last_memo MUST be None (not "first"!)
    tr2, _, t_2250 = _transfer(8, "22:50", amount=4000, acc="A-1", cp="X-9", first_seen="2026-12-01", dev="D-2", memo=None)
    push(tr2, t_2250)
    tr_other, _, t_2252 = _transfer(9, "22:52", amount=3000, acc="A-2", cid="C-2", cp="X-9", first_seen=None, dev="D-2", memo="hi")
    push(tr_other, t_2252)

    _, t_2254 = _ts("22:54")
    push({"seq": 10, "type": "MFS_CASHOUT", "customer": _cust(), "account_id": "A-1", "amount": 2000, "agent_id": "AG-1", "geo": "Dhaka", "memo": "cash"}, t_2254)
    _, t_2255 = _ts("22:55")
    push({"seq": 11, "type": "CARD_TXN", "customer": _cust(), "account_id": "A-1", "amount": 80, "card_id": "CARD-1", "merchant": {"id": "M-1", "category": "GROCERY", "country": "BD"}, "entry_mode": "ONLINE"}, t_2255)
    push({"seq": 12, "type": "BILL_PAY", "customer": _cust(), "account_id": "A-1", "amount": 500, "biller_category": "GAS"}, t_2255)

    # Evaluate a TRANSFER at 23:00 (acc A-3 -> X-9, amount 7000) to check current-inclusive vs exclusive
    cur_tr, cur_dt, cur_sec = _transfer(13, "23:00", amount=7000, acc="A-1", cp="X-9", first_seen=None, dev="D-2", memo="now")
    all_f = compute_facts(tuple(FEATURES.keys()), cur_tr, cur_dt, cur_sec, 50000, history, set(), {})

    # f.out_sum_30m (excludes cur): 12000 + 4000 + 2000 + 80 + 500 = 18580
    assert all_f["f.out_sum_30m"] == 18580
    # f.out_sum_30m_inc (includes cur +7000): 25580
    assert all_f["f.out_sum_30m_inc"] == 25580
    assert all_f["f.out_count_15m"] == 5  # tr1(22:45 inclusive!), tr2, cashout, card, bill
    assert all_f["f.out_count_10m"] == 4  # tr2(22:50 inclusive!), cashout, card, bill
    assert all_f["f.out_cnt_60m"] == 5
    assert all_f["f.out_new_sum_90m"] == 12000  # only tr1 had first_seen=None for A-1
    assert all_f["f.tr_max_60m"] == 12000

    # Payee distinct senders: history has A-1 (22:45, 22:50) and A-2 (22:52); cur is A-1 -> still 2
    assert all_f["f.payers_60m"] == 2
    assert all_f["f.senders_to_cp_60m"] == 2
    # Try with a BRAND NEW sender A-3 -> payers_60m=2, senders_to_cp_60m=3, cp_senders_30m=3, senders_15m=3!
    cur_tr_a3, _, _ = _transfer(13, "23:00", amount=1000, acc="A-3", cid="C-3", cp="X-9")
    f_a3 = compute_facts(("f.payers_60m", "f.senders_to_cp_60m", "f.cp_senders_30m", "f.senders_15m"), cur_tr_a3, cur_dt, cur_sec, 50000, history, set(), {})
    assert f_a3["f.payers_60m"] == 2
    assert f_a3["f.senders_to_cp_60m"] == 3
    assert f_a3["f.cp_senders_30m"] == 3
    assert f_a3["f.senders_15m"] == 3

    # Missing key -> None (cur_tr has no card_id!)
    assert all_f["f.card_count_10m"] is None
    assert all_f["f.small_card_10m"] is None
    assert all_f["f.card_max_120m"] is None

    # Last memo semantics: latest TRANSFER (seq 8) had memo=None -> f.last_memo is None!
    # Latest TRANSFER/MFS_CASHOUT (seq 10) had memo="cash" -> f.last_out_memo == "cash"!
    assert all_f["f.last_memo"] is None
    assert all_f["f.last_out_memo"] == "cash"
    assert all_f["f.last_reset_method"] == "CALL_CENTER"
    assert all_f["f.new_device"] == "D-2"

    # Since features
    assert all_f["f.mins_since_fail"] == 60
    assert all_f["f.mins_since_login"] == 40
    assert all_f["f.mins_since_device_change"] == 30
    assert all_f["f.mins_since_reset"] == 25
    assert all_f["f.mins_since_sim_swap"] == 20
    assert all_f["f.mins_since_out"] == 5

    # Login/device features
    assert all_f["f.failed_logins_60m"] == 1  # 22:00 is exactly 60m before 23:00 (inclusive!)
    assert all_f["f.failed_logins_45m"] == 0
    assert all_f["f.devices_60m"] == 2  # D-1 and D-2
    assert all_f["f.dev_people_60m"] == 2  # C-1 and C-2 on D-2
    assert all_f["f.dev_big_60m"] == 1  # tr1 >= 10000 on D-2
    assert all_f["f.cust_amt_60m"] == 16000  # tr1(12000) + tr2(4000); LOGIN skipped!
    assert all_f["f.bills_20m"] == 1
    assert all_f["f.cashouts_10m"] == 1
    assert all_f["f.cash_count_60m"] == 1
    assert all_f["f.cash_max_45m"] == 2000
    assert all_f["f.agents_90m"] == 1  # cur is TRANSFER, doesn't qualify, 1 earlier MFS_CASHOUT

    # Card features on a CARD_TXN
    cur_card = {
        "session_id": "S-1", "seq": 13, "type": "CARD_TXN", "ts": cur_dt.isoformat(),
        "received_at": cur_dt.isoformat(), "customer": _cust(), "account_id": "A-1",
        "amount": 500, "card_id": "CARD-1",
        "merchant": {"id": "M-1", "category": "GROCERY", "country": "BD"}, "entry_mode": "POS",
    }
    cf = compute_facts(("f.card_cnt_5m", "f.card_count_10m", "f.small_card_10m", "f.card_max_30m", "f.card_max_120m"), cur_card, cur_dt, cur_sec, 50000, history, set(), {})
    assert cf["f.card_cnt_5m"] == 1  # 22:55 is 5m before 23:00 (inclusive!)
    assert cf["f.card_count_10m"] == 1
    assert cf["f.small_card_10m"] == 1
    assert cf["f.card_max_30m"] == 80
    assert cf["f.card_max_120m"] == 500  # includes current card txn!


def test_multi_rule_priority_tiebreak_stop_and_severity():
    ev, dt, sec = _transfer(1, "23:00", amount=60000)
    r_b = CompiledRule("R-B", 10, {"fact": "event.amount", "op": "gte", "value": 1000}, "HOLD", "MULE_ACTIVITY", False, False)
    r_a = CompiledRule("R-A", 10, {"fact": "account.balance", "op": "gte", "value": 1000}, "APPROVE", "NONE", False, False)
    r_c = CompiledRule("R-C", 20, {"fact": "event.amount", "op": "gte", "value": 50000}, "DECLINE", "ACCOUNT_TAKEOVER", True, True)
    r_d = CompiledRule("R-D", 30, {"fact": "txn.hour", "op": "eq", "value": 23}, "HOLD", "CARD_TESTING", False, False)

    rs = build_ruleset("V-1", "APPROVE", "NONE", [r_d, r_b, r_c, r_a])
    # Priority 10 tie broken by code-point order: R-A before R-B, then R-C (stop=True), R-D never evaluated
    res = evaluate_ruleset(rs, ev, dt, sec, 100000, [], set(), {})
    assert res.matched_rules == ["R-A", "R-B", "R-C"]
    assert res.decision == "DECLINE"
    # Clarification #2: only reasons from matched rules with the winning decision (DECLINE -> R-C only)
    assert res.reason_codes == ["ACCOUNT_TAKEOVER"]
    assert res.should_freeze is True
    # facts includes txn.hour from enabled rule R-D even though R-C stopped evaluation!
    assert set(res.facts.keys()) == {"account.balance", "txn.hour"}
    assert res.facts["txn.hour"] == 23

    # Multiple matched rules sharing the winning decision collect unique reasons in evaluation order
    r_c1 = CompiledRule("R-C1", 15, {"fact": "event.amount", "op": "gte", "value": 1000}, "DECLINE", "MULE_ACTIVITY", False, False)
    rs2 = build_ruleset("V-2", "APPROVE", "NONE", [r_b, r_c1, r_c])
    res2 = evaluate_ruleset(rs2, ev, dt, sec, 100000, [], set(), {})
    assert res2.matched_rules == ["R-B", "R-C1", "R-C"]
    assert res2.decision == "DECLINE"
    assert res2.reason_codes == ["MULE_ACTIVITY", "ACCOUNT_TAKEOVER"]

    # Multiple winning-decision rules including NONE omit NONE; a lone NONE rule keeps ["NONE"]
    r_c_none = CompiledRule("R-C0", 12, {"fact": "event.amount", "op": "gte", "value": 1000}, "DECLINE", "NONE", False, False)
    rs3 = build_ruleset("V-3", "APPROVE", "NONE", [r_c_none, r_c])
    res3 = evaluate_ruleset(rs3, ev, dt, sec, 100000, [], set(), {})
    assert res3.matched_rules == ["R-C0", "R-C"]
    assert res3.reason_codes == ["ACCOUNT_TAKEOVER"]

    rs4 = build_ruleset("V-4", "APPROVE", "NONE", [r_b, r_c_none])
    res4 = evaluate_ruleset(rs4, ev, dt, sec, 100000, [], set(), {})
    assert res4.decision == "DECLINE"
    assert res4.reason_codes == ["NONE"]
