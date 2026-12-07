"""SQLite persistence for version-bound purchase order revisions and invalidation events.

The store is the idempotency backbone of the purchase-order entry:

* ``(order_id, config_hash)`` is the same-order/same-version reuse key; a retry with the
  active policy edition returns the stored document and books no new ledger slips;
* a new policy ``config_hash`` for the same ``order_id`` creates a new monotonically
  numbered revision and marks the previous revision ``SUPERSEDED``;
* substitute quotas tied to lots that the new policy blocks are recorded as
  ``SUBSTITUTE_QUOTA_INVALIDATED`` events with the voided grams.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from ..sqlite_ledger import SqliteWalLedger
from .contracts import (
    EVENT_ISSUED,
    EVENT_REUSED,
    EVENT_SUBSTITUTE_INVALIDATED,
    EVENT_SUPERSEDED,
    ORDER_STATUS_ISSUED,
    ORDER_STATUS_SUPERSEDED,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class PurchaseOrderStore:
    """Thin repository over the shared SQLite WAL ledger for purchase order documents."""

    def __init__(self, ledger: SqliteWalLedger) -> None:
        self._ledger = ledger
        self._bootstrap()

    def _bootstrap(self) -> None:
        with self._ledger.immediate_tx() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS purchase_orders (
                    po_id TEXT PRIMARY KEY,
                    order_id TEXT NOT NULL,
                    revision_no INTEGER NOT NULL,
                    policy_version INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    edition_code TEXT NOT NULL,
                    status TEXT NOT NULL,
                    request_fingerprint TEXT NOT NULL,
                    document_json TEXT NOT NULL,
                    slip_ids_json TEXT NOT NULL,
                    created_utc TEXT NOT NULL,
                    UNIQUE(order_id, config_hash)
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS purchase_order_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    order_id TEXT NOT NULL,
                    po_id TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    detail_json TEXT NOT NULL,
                    recorded_utc TEXT NOT NULL
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_purchase_orders_order ON purchase_orders(order_id, revision_no);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_purchase_events_order ON purchase_order_events(order_id);"
            )

    @staticmethod
    def _row_to_order(row: Any) -> dict[str, Any]:
        return {
            "po_id": str(row["po_id"]),
            "order_id": str(row["order_id"]),
            "revision_no": int(row["revision_no"]),
            "policy_version": int(row["policy_version"]),
            "config_hash": str(row["config_hash"]),
            "edition_code": str(row["edition_code"]),
            "status": str(row["status"]),
            "request_fingerprint": str(row["request_fingerprint"]),
            "document": json.loads(str(row["document_json"])),
            "slip_ids": list(json.loads(str(row["slip_ids_json"]))),
            "created_utc": str(row["created_utc"]),
        }

    def find_order(self, order_id: str, config_hash: str) -> dict[str, Any] | None:
        """Return the stored revision for exactly (order_id, policy config_hash)."""
        with self._ledger.read_conn() as conn:
            row = conn.execute(
                """
                SELECT po_id, order_id, revision_no, policy_version, config_hash, edition_code,
                       status, request_fingerprint, document_json, slip_ids_json, created_utc
                FROM purchase_orders
                WHERE order_id = ? AND config_hash = ?;
                """,
                (order_id, config_hash),
            ).fetchone()
            return self._row_to_order(row) if row is not None else None

    def latest_order(self, order_id: str) -> dict[str, Any] | None:
        """Return the newest revision ever issued for an order (any policy version)."""
        with self._ledger.read_conn() as conn:
            row = conn.execute(
                """
                SELECT po_id, order_id, revision_no, policy_version, config_hash, edition_code,
                       status, request_fingerprint, document_json, slip_ids_json, created_utc
                FROM purchase_orders
                WHERE order_id = ?
                ORDER BY revision_no DESC, po_id DESC
                LIMIT 1;
                """,
                (order_id,),
            ).fetchone()
            return self._row_to_order(row) if row is not None else None

    def list_orders(self, order_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """List order revision metadata (without full documents unless needed)."""
        with self._ledger.read_conn() as conn:
            if order_id is None:
                rows = conn.execute(
                    """
                    SELECT po_id, order_id, revision_no, policy_version, config_hash, edition_code,
                           status, request_fingerprint, document_json, slip_ids_json, created_utc
                    FROM purchase_orders
                    ORDER BY revision_no DESC, po_id DESC
                    LIMIT ?;
                    """,
                    (max(1, int(limit)),),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT po_id, order_id, revision_no, policy_version, config_hash, edition_code,
                           status, request_fingerprint, document_json, slip_ids_json, created_utc
                    FROM purchase_orders
                    WHERE order_id = ?
                    ORDER BY revision_no DESC
                    LIMIT ?;
                    """,
                    (order_id, max(1, int(limit))),
                ).fetchall()
            return [self._row_to_order(row) for row in rows]

    def list_events(self, order_id: str | None = None, limit: int = 500) -> list[dict[str, Any]]:
        """Read purchase-order lifecycle / invalidation audit events."""
        with self._ledger.read_conn() as conn:
            if order_id is None:
                rows = conn.execute(
                    """
                    SELECT event_id, order_id, po_id, config_hash, event_type, detail_json, recorded_utc
                    FROM purchase_order_events
                    ORDER BY event_id ASC
                    LIMIT ?;
                    """,
                    (max(1, int(limit)),),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT event_id, order_id, po_id, config_hash, event_type, detail_json, recorded_utc
                    FROM purchase_order_events
                    WHERE order_id = ?
                    ORDER BY event_id ASC
                    LIMIT ?;
                    """,
                    (order_id, max(1, int(limit))),
                ).fetchall()
            events = []
            for row in rows:
                events.append(
                    {
                        "event_id": int(row["event_id"]),
                        "order_id": str(row["order_id"]),
                        "po_id": str(row["po_id"]),
                        "config_hash": str(row["config_hash"]),
                        "event_type": str(row["event_type"]),
                        "detail": json.loads(str(row["detail_json"])),
                        "recorded_utc": str(row["recorded_utc"]),
                    }
                )
            return events

    def save_issue(
        self,
        document: dict[str, Any],
        slip_ids: list[str],
        invalidation: dict[str, Any] | None = None,
        recorded_utc: str | None = None,
    ) -> dict[str, Any]:
        """Atomically insert the new revision, supersede prior revisions, and append events.

        Raises ``sqlite3.IntegrityError`` on the ``(order_id, config_hash)`` unique key when a
        concurrent same-version retry already won; callers then re-read via ``find_order``.
        """
        now_utc = recorded_utc or _utc_now()
        order_id = str(document["order_id"])
        po_id = str(document["po_id"])
        config_hash = str(document["config_hash"])
        revision_no = int(document["revision_no"])

        with self._ledger.immediate_tx() as conn:
            prior_rows = conn.execute(
                "SELECT po_id, revision_no FROM purchase_orders WHERE order_id = ? AND po_id <> ?;",
                (order_id, po_id),
            ).fetchall()
            prior_po_ids = [str(row["po_id"]) for row in prior_rows]

            conn.execute(
                """
                INSERT INTO purchase_orders (
                    po_id, order_id, revision_no, policy_version, config_hash, edition_code,
                    status, request_fingerprint, document_json, slip_ids_json, created_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    po_id,
                    order_id,
                    revision_no,
                    int(document["policy_version"]),
                    config_hash,
                    str(document.get("edition_code", "")),
                    ORDER_STATUS_ISSUED,
                    str(document.get("request_fingerprint", "")),
                    json.dumps(document, ensure_ascii=False, sort_keys=True),
                    json.dumps(list(slip_ids), ensure_ascii=False),
                    now_utc,
                ),
            )
            # Any earlier revision of the same business order is now superseded by this edition.
            conn.execute(
                "UPDATE purchase_orders SET status = ? WHERE order_id = ? AND po_id <> ?;",
                (ORDER_STATUS_SUPERSEDED, order_id, po_id),
            )

            def append_event(event_type: str, detail: dict[str, Any]) -> None:
                conn.execute(
                    """
                    INSERT INTO purchase_order_events
                        (order_id, po_id, config_hash, event_type, detail_json, recorded_utc)
                    VALUES (?, ?, ?, ?, ?, ?);
                    """,
                    (
                        order_id,
                        po_id,
                        config_hash,
                        event_type,
                        json.dumps(detail, ensure_ascii=False, sort_keys=True),
                        now_utc,
                    ),
                )

            append_event(
                EVENT_ISSUED,
                {
                    "revision_no": revision_no,
                    "policy_version": int(document["policy_version"]),
                    "allocated_grams": int(document["allocated_grams"]),
                    "substituted_grams": int(document["substituted_grams"]),
                    "unsubstituted_grams": int(document["unsubstituted_grams"]),
                    "decision_code": document["substitution"]["code"],
                    "slip_count": len(slip_ids),
                },
            )
            for prior_po_id in prior_po_ids:
                append_event(
                    EVENT_SUPERSEDED,
                    {"superseded_po_id": prior_po_id, "by_po_id": po_id},
                )
            if invalidation:
                append_event(EVENT_SUBSTITUTE_INVALIDATED, invalidation)

        return {"po_id": po_id, "prior_po_ids": prior_po_ids, "recorded_utc": now_utc}

    def append_reuse_event(self, order_id: str, po_id: str, config_hash: str) -> None:
        """Record a same-order/same-version retry that reused the original allocation."""
        with self._ledger.immediate_tx() as conn:
            conn.execute(
                """
                INSERT INTO purchase_order_events
                    (order_id, po_id, config_hash, event_type, detail_json, recorded_utc)
                VALUES (?, ?, ?, ?, ?, ?);
                """,
                (
                    order_id,
                    po_id,
                    config_hash,
                    EVENT_REUSED,
                    json.dumps({"reused": True, "reason": "same_order_same_policy_version"}, ensure_ascii=False),
                    _utc_now(),
                ),
            )
