"""Application service for issuing version-bound purchase orders through the existing pipeline.

The service composes the already-existing lexer / recall / gate / IPS ranker / Decimal quota
divider / hash-chained dispatch ledger / policy registry capabilities (the coordinator prepares
the :class:`~truffle_fresh_recall.coordinator._PipelineBundle`), then adds the purchase-order
two-stage constrained allocation, substitution decision, idempotent revision storage and
non-duplicating bookkeeping.
"""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

from ..lot_quota_divider.service import LotQuotaDividerService
from ..sqlite_ledger import SqliteWalLedger
from ..truffle_dispatch_log.service import TruffleDispatchLogService
from .contracts import (
    EVENT_ISSUED,
    EVENT_SUBSTITUTE_INVALIDATED,
    EVENT_SUPERSEDED,
    ORDER_STATUS_ISSUED,
    ROLE_SUBSTITUTE,
    PurchaseOrderDocument,
    PurchaseOrderIssueResult,
    PurchaseOrderLine,
)
from .planner import PurchaseOrderPlan, plan_purchase_order
from .store import PurchaseOrderStore


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class PurchaseOrderService:
    """Issue/retry 采买单 with same-order/same-version reuse and versioned re-issuance."""

    def __init__(
        self,
        ledger: SqliteWalLedger,
        dispatch_log: TruffleDispatchLogService,
        quota_divider: LotQuotaDividerService | None = None,
        store: PurchaseOrderStore | None = None,
    ) -> None:
        self._ledger = ledger
        self._dispatch_log = dispatch_log
        self._divider = quota_divider or LotQuotaDividerService()
        self._store = store or PurchaseOrderStore(ledger)

    @property
    def store(self) -> PurchaseOrderStore:
        return self._store

    @staticmethod
    def _slip_id_for_line(po_id: str, line: PurchaseOrderLine) -> str:
        return f"SLIP-{po_id}-L{line.line_no:03d}"

    @staticmethod
    def _slip_id_for_block(po_id: str, lot_id: str) -> str:
        return f"SLIP-{po_id}-B-{lot_id}"

    def _record_slip_once(self, slip_id: str, **kwargs: Any) -> Any:
        """Append a hash-chained slip unless the deterministic id already exists (crash/race guard)."""
        existing = self._ledger.fetch_dispatch_slip_by_id(slip_id)
        if existing is not None:
            return None
        return self._dispatch_log.record_slip(slip_id=slip_id, **kwargs)

    def _book_ledger(
        self,
        *,
        doc: PurchaseOrderDocument,
        plan: PurchaseOrderPlan,
        record_ledger: bool,
    ) -> tuple[str, ...]:
        """Record one RELEASE slip per allocated line and one INTERCEPT per blocked lot."""
        if not record_ledger:
            return ()
        slip_ids: list[str] = []
        for line in doc.lines:
            slip_id = self._slip_id_for_line(doc.po_id, line)
            self._record_slip_once(
                slip_id,
                request_id=doc.order_id,
                lot_id=line.lot_id,
                decision="RELEASE",
                reason_code=line.reason_code,
                allocated_grams=line.allocated_grams,
                allocated_boxes=line.allocated_boxes,
                config_hash=doc.config_hash,
                payload={
                    "po_id": doc.po_id,
                    "revision_no": doc.revision_no,
                    "line_no": line.line_no,
                    "line_role": line.role,
                    "is_substitution": line.role == ROLE_SUBSTITUTE,
                    "aroma_cosine": line.aroma_cosine,
                    "reason_text": line.reason_text,
                    "policy_version": doc.policy_version,
                },
            )
            slip_ids.append(slip_id)
        for record in doc.blocked_lots:
            slip_id = self._slip_id_for_block(doc.po_id, record.lot_id)
            self._record_slip_once(
                slip_id,
                request_id=doc.order_id,
                lot_id=record.lot_id,
                decision="INTERCEPT",
                reason_code=record.reason_code,
                allocated_grams=0,
                allocated_boxes=0,
                config_hash=doc.config_hash,
                payload={
                    "po_id": doc.po_id,
                    "revision_no": doc.revision_no,
                    "primary_status": record.primary_status,
                    "matched_rules": list(record.matched_rule_ids),
                    "was_prior_substitute_quota": record.was_prior_substitute,
                    "invalidated_substitute_grams": record.invalidated_grams,
                    "policy_version": doc.policy_version,
                },
            )
            slip_ids.append(slip_id)
        return tuple(slip_ids)

    def _result_from_row(self, row: dict[str, Any]) -> PurchaseOrderIssueResult:
        doc = PurchaseOrderDocument.from_dict(row["document"])
        return PurchaseOrderIssueResult(
            order=doc,
            reused=True,
            recorded_slip_ids=tuple(row.get("slip_ids", ())),
            events=(
                {
                    "event_type": "PURCHASE_ORDER_REUSED",
                    "po_id": doc.po_id,
                    "config_hash": doc.config_hash,
                    "reason": "same_order_same_policy_version_reuse_original_allocation",
                },
            ),
        )

    def issue(
        self,
        *,
        bundle: Any,
        policy_override: Any = None,
        record_ledger: bool = True,
    ) -> PurchaseOrderIssueResult:
        """Issue a purchase order for the prepared pipeline bundle, idempotently by order+version."""
        edition = bundle.edition
        intent = bundle.intent
        order_id = str(intent.request_id)
        config_hash = str(edition.config_hash)

        # Same order + same active policy version => reuse the original allocation, no rebooking.
        existing = self._store.find_order(order_id, config_hash)
        if existing is not None:
            self._store.append_reuse_event(order_id, existing["po_id"], config_hash)
            return self._result_from_row(existing)

        plan = plan_purchase_order(
            order_id=order_id,
            edition=edition,
            intent=intent,
            lots=bundle.lots,
            compliant_verdicts=bundle.compliant_verdicts,
            blocked_verdicts=bundle.blocked_verdicts,
            ranked_lots=bundle.rank_result.ranked_lots,
            policy_override=policy_override,
            divider=self._divider,
        )

        previous = self._store.latest_order(order_id)
        prior_document = previous["document"] if previous is not None else None
        prior_po_id = str(prior_document["po_id"]) if prior_document else None
        revision_no = int(previous["revision_no"]) + 1 if previous is not None else 1
        po_prefix = "" if order_id.upper().startswith("PO") else "PO-"
        po_id = f"{po_prefix}{order_id}-V{edition.version}"
        issued_utc = _utc_now()

        # Detect substitute quotas from the prior revision that the new edition now blocks.
        invalidated_lot_ids: list[str] = []
        invalidated_grams = 0
        invalidation_reason = ""
        blocked_by_id = {record.lot_id: record for record in plan.blocked_records}
        enriched_blocked = list(plan.blocked_records)
        if prior_document is not None:
            for line in prior_document.get("lines", ()):  # type: ignore[union-attr]
                if line.get("role") != ROLE_SUBSTITUTE:
                    continue
                grams = int(line.get("allocated_grams", 0))
                if grams <= 0:
                    continue
                lot_id = str(line["lot_id"])
                current = blocked_by_id.get(lot_id)
                if current is not None:
                    invalidated_lot_ids.append(lot_id)
                    invalidated_grams += grams
                    invalidation_reason = current.reason_code
                    enriched_blocked = [
                        replace(
                            record,
                            was_prior_substitute=(record.lot_id == lot_id),
                            invalidated_grams=grams if record.lot_id == lot_id else record.invalidated_grams,
                        )
                        if record.lot_id == lot_id
                        else record
                        for record in enriched_blocked
                    ]

        doc = PurchaseOrderDocument(
            po_id=po_id,
            order_id=order_id,
            revision_no=revision_no,
            status=ORDER_STATUS_ISSUED,
            policy_version=int(edition.version),
            config_hash=config_hash,
            edition_code=str(edition.edition_code),
            issued_utc=issued_utc,
            request_fingerprint=plan.fingerprint,
            chef_id=str(intent.chef_id),
            raw_query=str(intent.raw_query),
            order_utc=str(intent.order_utc),
            target_species=str(intent.species_code),
            target_grade=str(intent.grade_tier),
            target_regions=tuple(intent.origin_regions),
            requested_grams=int(intent.requested_grams),
            primary_grams=plan.primary_grams,
            substituted_grams=plan.substituted_grams,
            allocated_grams=plan.allocated_grams,
            unsubstituted_grams=plan.unsubstituted_grams,
            lines=plan.lines,
            substitution=plan.decision,
            blocked_lots=tuple(enriched_blocked),
            prior_revision_po_id=prior_po_id,
            invalidated_substitute_grams=invalidated_grams,
            invalidated_lot_ids=tuple(invalidated_lot_ids),
            invalidation_reason_code=invalidation_reason,
            slip_ids=(),
        )

        slip_ids = self._book_ledger(doc=doc, plan=plan, record_ledger=record_ledger)
        doc = replace(doc, slip_ids=slip_ids)

        invalidation_detail: dict[str, Any] | None = None
        if invalidated_lot_ids:
            invalidation_detail = {
                "invalidated_lot_ids": list(invalidated_lot_ids),
                "invalidated_substitute_grams": invalidated_grams,
                "reason_code": invalidation_reason,
                "prior_po_id": prior_po_id,
                "new_po_id": po_id,
                "policy_version": int(edition.version),
                "config_hash": config_hash,
                "semantics": "banned_or_noncompliant_batch_substitute_quota_voided_on_new_edition",
            }

        try:
            save_receipt = self._store.save_issue(
                document=doc.to_dict(),
                slip_ids=list(slip_ids),
                invalidation=invalidation_detail,
                recorded_utc=issued_utc,
            )
        except sqlite3.IntegrityError:
            # Concurrent same-version retry won the unique (order_id, config_hash) race.
            winner = self._store.find_order(order_id, config_hash)
            if winner is None:
                raise
            return self._result_from_row(winner)

        events: list[dict[str, Any]] = [
            {
                "event_type": EVENT_ISSUED,
                "po_id": po_id,
                "revision_no": revision_no,
                "policy_version": edition.version,
                "config_hash": config_hash,
                "decision_code": doc.substitution.code,
                "allocated_grams": doc.allocated_grams,
                "unsubstituted_grams": doc.unsubstituted_grams,
            }
        ]
        for prior_po_id in save_receipt["prior_po_ids"]:
            events.append(
                {"event_type": EVENT_SUPERSEDED, "po_id": po_id, "superseded_po_id": prior_po_id}
            )
        if invalidation_detail is not None:
            events.append({"event_type": EVENT_SUBSTITUTE_INVALIDATED, "po_id": po_id, **invalidation_detail})

        return PurchaseOrderIssueResult(order=doc, reused=False, recorded_slip_ids=slip_ids, events=tuple(events))

    def list_orders(self, order_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        return self._store.list_orders(order_id=order_id, limit=limit)

    def list_events(self, order_id: str | None = None, limit: int = 500) -> list[dict[str, Any]]:
        return self._store.list_events(order_id=order_id, limit=limit)
