"""Per-session sequencer, ledger, holds, freezes, idempotency, and decision pipeline."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date, datetime
import logging
from time import monotonic
from typing import Any

from app.compiler import CompilationError, RuleCompiler
from app.config import get_settings
from app.engine import (
    CompiledRuleset,
    HistoryEntry,
    build_ruleset,
    evaluate_ruleset,
    format_explanation,
)
from app.keywords import MONEY, MONEY_IN
from app.validation import ApiError, canonical_payload, sanitize_event

logger = logging.getLogger(__name__)

_MONEY_SET = frozenset(MONEY)
_MONEY_IN_SET = frozenset(MONEY_IN)


def _ack() -> dict[str, Any]:
    return {
        "decision": "ACK",
        "reason_codes": ["NONE"],
        "matched_rules": [],
        "actions": [],
    }


@dataclass(frozen=True)
class StoredResult:
    canonical: str
    status_code: int
    body: dict[str, Any]


@dataclass(frozen=True)
class OpenHold:
    account_id: str
    amount: int
    is_internal: bool
    cp_account_id: str | None


@dataclass
class PendingEntry:
    canonical: str
    event: dict[str, Any]
    ts_dhaka: datetime
    ts_sec: int
    arrived_at: float
    future: asyncio.Future[tuple[int, dict[str, Any]]]


class NightSession:
    """Isolated state and strict seq-order sequencer for one simulated night."""

    def __init__(
        self,
        session_id: str,
        config: dict[str, Any],
        compiler: RuleCompiler,
    ) -> None:
        self.session_id = session_id
        self._compiler = compiler
        # Cap gap_timeout_s at 5.5s so adversarial huge values (e.g. 60000ms) never breach the 8s SLA
        self.gap_timeout_s = min(config["gap_timeout_ms"] / 1000.0, 5.5)
        self.hold_capacity_per_hour: int = config["hold_capacity_per_hour"]

        self.balances: dict[str, int] = {
            acc["account_id"]: acc["balance"] for acc in config["accounts"]
        }
        self.frozen_accounts: set[str] = set()
        self.confirmed_fraud_payees: set[str] = set()
        self.open_holds: dict[int, OpenHold] = {}
        self.holds_per_hour: dict[tuple[date, int], int] = {}
        self.last_beneficiary_add: dict[tuple[str, str], int] = {}

        self.history: list[HistoryEntry] = []
        self.events_by_seq: dict[int, dict[str, Any]] = {}

        # Default fallback ruleset if initial SESSION_START compilation fails (Rule Language §1.8)
        initial_rules = config["rules"]
        self.active_ruleset: CompiledRuleset = build_ruleset(
            initial_rules["version"],
            initial_rules["default"]["decision"],
            initial_rules["default"]["reason"],
            [],
        )

        self.next_seq: int = 1
        self.ended: bool = False
        self.processed: dict[int, StoredResult] = {}
        self.pending: dict[int, PendingEntry] = {}
        self._wakeup = asyncio.Event()
        self._worker_task: asyncio.Task[None] | None = None

    def _check_known_accounts(self, event: dict[str, Any]) -> None:
        ev_type = event["type"]
        if ev_type in _MONEY_SET:
            if event["account_id"] not in self.balances:
                raise ApiError(400, "UNKNOWN_ACCOUNT")
            if ev_type == "TRANSFER" and event["rail"] == "INTERNAL":
                if event["counterparty"]["account_id"] not in self.balances:
                    raise ApiError(400, "UNKNOWN_ACCOUNT")

    async def submit(
        self,
        event: dict[str, Any],
        ts_dhaka: datetime,
        *,
        canonical: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        self._check_known_accounts(event)

        seq: int = event["seq"]
        canon = canonical if canonical is not None else canonical_payload(event)

        # 1. Duplicate or conflict against an already-processed seq
        existing = self.processed.get(seq)
        if existing is not None:
            if existing.canonical == canon:
                return existing.status_code, existing.body
            raise ApiError(409, "PAYLOAD_MISMATCH")

        # 2. Late copy of a seq that was already skipped after gap timeout
        if seq < self.next_seq:
            raise ApiError(409, "STALE_SEQ")

        # 3. Duplicate or conflict against an in-flight / buffered pending seq
        inflight = self.pending.get(seq)
        if inflight is not None:
            if inflight.canonical == canon:
                return await asyncio.shield(inflight.future)
            raise ApiError(409, "PAYLOAD_MISMATCH")

        # 4. Queue new event and wake this session's sequential worker
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[tuple[int, dict[str, Any]]] = loop.create_future()
        self.pending[seq] = PendingEntry(
            canonical=canon,
            event=event,
            ts_dhaka=ts_dhaka,
            ts_sec=int(ts_dhaka.timestamp()),
            arrived_at=monotonic(),
            future=fut,
        )
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(self._run_worker())
        self._wakeup.set()

        return await asyncio.shield(fut)

    async def _run_worker(self) -> None:
        while self.pending:
            if self.next_seq in self.pending:
                seq = self.next_seq
                entry = self.pending[seq]
                try:
                    status, body = await self._process_in_order(entry)
                except asyncio.CancelledError:
                    self.pending.pop(seq, None)
                    if not entry.future.done():
                        entry.future.cancel()
                    raise
                except Exception:
                    logger.exception(
                        "[session %s] unexpected error processing seq %d; advancing cursor",
                        self.session_id,
                        seq,
                    )
                    status, body = 500, {"error": "INTERNAL_ERROR"}
                    self.pending.pop(seq, None)
                    self.next_seq = seq + 1
                    if not entry.future.done():
                        entry.future.set_result((status, body))
                    continue

                # Atomically commit result and advance sequence cursor
                self.processed[seq] = StoredResult(entry.canonical, status, body)
                self.pending.pop(seq, None)
                self.next_seq = seq + 1
                if not entry.future.done():
                    entry.future.set_result((status, body))
                continue

            # Gap at self.next_seq: wait until next_seq arrives or gap timeout elapses
            min_seq = min(self.pending)
            deadline = self.pending[min_seq].arrived_at + self.gap_timeout_s
            remaining = deadline - monotonic()
            if remaining <= 0:
                logger.info(
                    "[session %s] gap timeout: skipping seq %d..%d",
                    self.session_id,
                    self.next_seq,
                    min_seq - 1,
                )
                self.next_seq = min_seq
                continue

            self._wakeup.clear()
            try:
                await asyncio.wait_for(self._wakeup.wait(), timeout=remaining)
            except TimeoutError:
                pass

    def _record_history(self, entry: PendingEntry) -> None:
        seq = entry.event["seq"]
        self.history.append(HistoryEntry(seq, entry.ts_sec, entry.event))
        self.events_by_seq[seq] = entry.event

    async def _process_in_order(
        self, entry: PendingEntry
    ) -> tuple[int, dict[str, Any]]:
        ev = entry.event
        ev_type = ev["type"]

        if ev_type == "SESSION_START":
            rem_budget = max(0.0, 6.4 - (monotonic() - entry.arrived_at))
            try:
                self.active_ruleset = await self._compiler.compile_ruleset(
                    ev["config"]["rules"],
                    budget_seconds=rem_budget,
                )
            except CompilationError as exc:
                logger.error(
                    "[session %s] SESSION_START compilation failed: %s",
                    self.session_id,
                    exc.issues,
                )
                self._record_history(entry)
                return 422, {"error": "COMPILATION_FAILED"}
            self._record_history(entry)
            return 200, _ack()

        if ev_type == "RULES_UPDATE":
            rem_budget = max(0.0, 6.4 - (monotonic() - entry.arrived_at))
            try:
                self.active_ruleset = await self._compiler.compile_ruleset(
                    ev["rules"],
                    budget_seconds=rem_budget,
                )
            except CompilationError as exc:
                logger.error(
                    "[session %s] RULES_UPDATE compilation failed: %s",
                    self.session_id,
                    exc.issues,
                )
                self._record_history(entry)
                return 422, {"error": "COMPILATION_FAILED"}
            self._record_history(entry)
            return 200, _ack()

        if ev_type == "SESSION_END":
            self.ended = True
            self._record_history(entry)
            return 200, _ack()

        if ev_type == "ANALYST_VERDICT":
            self._apply_analyst_verdict(ev)
            self._record_history(entry)
            return 200, _ack()

        if ev_type == "BENEFICIARY_ADD":
            key = (ev["customer"]["id"], ev["beneficiary"]["account_id"])
            self.last_beneficiary_add[key] = entry.ts_sec
            self._record_history(entry)
            return 200, _ack()

        if ev_type not in _MONEY_SET:
            self._record_history(entry)
            return 200, _ack()

        # ----- Money event decision pipeline (§10.2) -----
        account_id: str = ev["account_id"]
        amount: int = ev["amount"]

        # Step 1: Money coming in
        if ev_type in _MONEY_IN_SET:
            self.balances[account_id] += amount
            bal = self.balances[account_id]
            self._record_history(entry)
            return 200, {
                "decision": "APPROVE",
                "reason_codes": ["NONE"],
                "matched_rules": [],
                "actions": [],
                "balance_after": bal,
                "explanation": format_explanation("APPROVE", ["NONE"], []),
            }

        # Step 2: Frozen account
        if account_id in self.frozen_accounts:
            bal = self.balances[account_id]
            self._record_history(entry)
            return 200, {
                "decision": "DECLINE",
                "reason_codes": ["ACCOUNT_FROZEN"],
                "matched_rules": [],
                "actions": [],
                "balance_after": bal,
                "explanation": format_explanation("DECLINE", ["ACCOUNT_FROZEN"], []),
            }

        # Step 3: Insufficient funds
        if self.balances[account_id] < amount:
            bal = self.balances[account_id]
            self._record_history(entry)
            return 200, {
                "decision": "DECLINE",
                "reason_codes": ["INSUFFICIENT_FUNDS"],
                "matched_rules": [],
                "actions": [],
                "balance_after": bal,
                "explanation": format_explanation("DECLINE", ["INSUFFICIENT_FUNDS"], []),
            }

        # Step 4: Rule engine (evaluated against history BEFORE appending current event)
        res = evaluate_ruleset(
            self.active_ruleset,
            ev,
            entry.ts_dhaka,
            entry.ts_sec,
            self.balances[account_id],
            self.history,
            self.confirmed_fraud_payees,
            self.last_beneficiary_add,
        )
        decision = res.decision
        reason_codes = res.reason_codes
        matched_rules = res.matched_rules
        should_freeze = res.should_freeze
        facts = res.facts

        # Step 5: Hold capacity
        if decision == "HOLD":
            bucket = (entry.ts_dhaka.date(), entry.ts_dhaka.hour)
            used = self.holds_per_hour.get(bucket, 0)
            if used >= self.hold_capacity_per_hour:
                decision = "APPROVE"
                reason_codes = ["HOLD_CAPACITY_EXCEEDED"]
                should_freeze = False
            else:
                self.holds_per_hour[bucket] = used + 1

        # Step 6: Freeze
        if decision == "DECLINE" and should_freeze:
            actions = [{"type": "FREEZE", "account_id": account_id}]
            self.frozen_accounts.add(account_id)
        else:
            actions = []

        # Step 7: Apply money effect, record history, return
        if decision == "APPROVE":
            self.balances[account_id] -= amount
            if ev_type == "TRANSFER" and ev["rail"] == "INTERNAL":
                self.balances[ev["counterparty"]["account_id"]] += amount
        elif decision == "HOLD":
            self.balances[account_id] -= amount
            is_internal = ev_type == "TRANSFER" and ev["rail"] == "INTERNAL"
            cp_acc = ev["counterparty"]["account_id"] if is_internal else None
            self.open_holds[ev["seq"]] = OpenHold(
                account_id=account_id,
                amount=amount,
                is_internal=is_internal,
                cp_account_id=cp_acc,
            )

        bal = self.balances[account_id]
        self._record_history(entry)
        return 200, {
            "decision": decision,
            "reason_codes": reason_codes,
            "matched_rules": matched_rules,
            "actions": actions,
            "balance_after": bal,
            "facts": facts,
            "explanation": format_explanation(decision, reason_codes, matched_rules, facts),
        }

    def _apply_analyst_verdict(self, ev: dict[str, Any]) -> None:
        ref_seq: int = ev["ref_seq"]
        verdict: str = ev["verdict"]

        ref_event = self.events_by_seq.get(ref_seq)
        if ref_event is None:
            return

        # §10.4: FRAUD verdict on a TRANSFER marks payee as confirmed fraudster regardless of decision
        if ref_event["type"] == "TRANSFER" and verdict == "FRAUD":
            self.confirmed_fraud_payees.add(ref_event["counterparty"]["account_id"])

        hold = self.open_holds.pop(ref_seq, None)
        if hold is None:
            return

        if verdict == "FRAUD":
            self.balances[hold.account_id] += hold.amount
        elif verdict == "LEGIT":
            if hold.is_internal and hold.cp_account_id is not None:
                self.balances[hold.cp_account_id] += hold.amount


class SessionManager:
    """Manages all isolated NightSession instances in memory."""

    def __init__(self, compiler: RuleCompiler | None = None) -> None:
        self.compiler = compiler or RuleCompiler()
        self._sessions: dict[str, NightSession] = {}

    def _maybe_evict(self) -> None:
        # max_sessions <= 0 (the default) disables eviction so late duplicates after
        # SESSION_END always return their stored responses.
        limit = get_settings().max_sessions
        if limit <= 0 or len(self._sessions) <= limit:
            return
        for sid in list(self._sessions):
            sess = self._sessions[sid]
            if sess.ended and not sess.pending:
                del self._sessions[sid]
                if len(self._sessions) <= limit:
                    break

    async def handle_event(
        self, event: dict[str, Any], ts_dhaka: datetime
    ) -> tuple[int, dict[str, Any]]:
        # Compute canonical payload from raw event (excluding only received_at per clarification #3),
        # then sanitize unlisted extra fields before storage, history, or rule evaluation (§7.2).
        canon = canonical_payload(event)
        clean_event = sanitize_event(event)
        session_id: str = clean_event["session_id"]
        ev_type: str = clean_event["type"]

        session = self._sessions.get(session_id)
        if ev_type == "SESSION_START":
            if session is None:
                self._maybe_evict()
                session = NightSession(session_id, clean_event["config"], self.compiler)
                self._sessions[session_id] = session
        elif session is None:
            raise ApiError(400, "UNKNOWN_SESSION")

        return await session.submit(clean_event, ts_dhaka, canonical=canon)
