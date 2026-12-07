#!/usr/bin/env python3
"""Reproducible end-to-end 采买单 scenario for the Extra white-truffle substitution rules.

Scenario (matches the procurement brief):
  1. Chef orders 600g 特级 (Extra) Alba white truffle at 2026-12-07.
     Compliant Extra (tuber_magnatum) stock is only LOT-ALBA-2612-01 @ 480g;
     the Alba First lot is cold-chain blocked (5.8C). The system decides to
     substitute 120g with the neighboring-region, one-grade-lower Umbria First lot
     LOT-UMBRIA-2612-05 (aroma cosine ~0.998) and records the reason + 0g shortfall.
  2. Same order + same policy version retry reuses the allocation and books no new slips.
  3. A new ban-rule edition (v2) prohibits Umbria tuber_magnatum in December; the
     old substitute quota (120g) is voided with an audit event.
  4. Retry the same order under v2 issues a new revision: only the 480g Extra primary
     line remains and 120g is reported as 未补克重.
  5. Repeating the v2 retry reuses the v2 result with no duplicate bookkeeping.

Outputs (JSON + Markdown 采买单) are written under <work-dir>/orders.

Run:
    python3 scripts/run_purchase_scenario.py
or:
    PYTHONPATH=src python3 scripts/run_purchase_scenario.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from truffle_fresh_recall.coordinator import TruffleRecallCoordinator  # noqa: E402
from truffle_fresh_recall.purchase_order import render_purchase_order_markdown  # noqa: E402

ORDER_ID = "PO-ALBA-EXTRA-600"
PAYLOAD = {
    "request_id": ORDER_ID,
    "chef_id": "CHEF-MILAN-03",
    "raw_query": "阿尔巴特级白松露 600g",
    "order_utc": "2026-12-07T10:30:00Z",
    "desired_aroma": [0.95, 0.88, 0.75, 0.60, 0.96, 0.85, 0.95, 0.72],
}
NEW_BAN = {
    "rule_id": "BAN-UMBRIA-MAGNATUM-DEC-UPDATE",
    "region": "umbria",
    "species": "tuber_magnatum",
    "ban_start_utc": "2026-12-01T00:00:00Z",
    "ban_end_utc": "2026-12-31T00:00:00Z",
    "authority": "Umbria Forestale Calendar (purchase-scenario update)",
}


def write_order_files(out_dir: Path, result: dict) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    version = result["policy_version"]
    json_path = out_dir / f"{ORDER_ID}__v{version}.json"
    md_path = out_dir / f"{ORDER_ID}__v{version}.md"
    json_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    md_path.write_text(render_purchase_order_markdown(result) + "\n", encoding="utf-8")
    return json_path, md_path


def count_order_slips(coord: TruffleRecallCoordinator, order_id: str, config_hash: str) -> int:
    return sum(
        1
        for slip in coord.dispatch_log.list_slips(limit=10000)
        if slip.request_id == order_id and slip.config_hash == config_hash
    )


def main() -> int:
    work_dir = ROOT / "tmp" / "purchase_scenario"
    orders_dir = work_dir / "orders"
    db_path = work_dir / "ledger.sqlite3"
    work_dir.mkdir(parents=True, exist_ok=True)
    # Fresh scenario ledger so the narrative starts from policy v1 every run.
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(db_path) + suffix)
        if candidate.exists():
            candidate.unlink()

    coord = TruffleRecallCoordinator(db_path=db_path, export_dir=work_dir / "exports")
    try:
        # ---- Step 1: issue the Extra white-truffle purchase order under policy v1 ----
        v1 = coord.issue_purchase_order(dict(PAYLOAD))
        assert v1["policy_version"] == 1, v1["policy_version"]
        assert v1["reused"] is False
        assert v1["substitution"]["code"] == "SUBSTITUTION_APPLIED", v1["substitution"]["code"]
        assert v1["primary_grams"] == 480, v1["primary_grams"]
        assert v1["substituted_grams"] == 120, v1["substituted_grams"]
        assert v1["unsubstituted_grams"] == 0, v1["unsubstituted_grams"]
        v1_lots = {line["lot_id"]: line["allocated_grams"] for line in v1["lines"]}
        assert v1_lots == {"LOT-ALBA-2612-01": 480, "LOT-UMBRIA-2612-05": 120}, v1_lots
        v1_files = write_order_files(orders_dir, v1)
        v1_slip_count = count_order_slips(coord, ORDER_ID, v1["config_hash"])

        # ---- Step 2: same order + same version retry reuses, no duplicate booking ----
        v1_retry = coord.issue_purchase_order(dict(PAYLOAD))
        assert v1_retry["reused"] is True
        assert v1_retry["po_id"] == v1["po_id"]
        assert count_order_slips(coord, ORDER_ID, v1["config_hash"]) == v1_slip_count

        # ---- Step 3: publish the updated ban rule edition (v2) ----
        active_version = coord.active_policy().version
        updated_payload = json.loads(json.dumps(coord.active_policy().payload))
        updated_payload["season_bans"].append(NEW_BAN)
        publish = coord.publish_policy(
            expected_version=active_version,
            edition_code="2026-WINTER-BAN-UPDATE",
            payload=updated_payload,
            notes="scenario: December Umbria magnatum ban voids substitute quota",
        )
        assert publish["edition"]["version"] == active_version + 1

        # ---- Step 4: retry same order -> new revision under the new version ----
        v2 = coord.issue_purchase_order(dict(PAYLOAD))
        assert v2["policy_version"] == publish["edition"]["version"]
        assert v2["reused"] is False
        assert v2["config_hash"] != v1["config_hash"]
        assert v2["substitution"]["code"] == "NO_ELIGIBLE_SUBSTITUTE", v2["substitution"]["code"]
        assert [line["lot_id"] for line in v2["lines"]] == ["LOT-ALBA-2612-01"]
        assert v2["primary_grams"] == 480
        assert v2["substituted_grams"] == 0
        assert v2["unsubstituted_grams"] == 120
        assert v2["invalidated_substitute_grams"] == 120
        assert v2["invalidated_lot_ids"] == ["LOT-UMBRIA-2612-05"]
        assert v2["invalidation_reason_code"] == "CLOSED_SEASON_BAN"
        v2_files = write_order_files(orders_dir, v2)
        v2_slip_count = count_order_slips(coord, ORDER_ID, v2["config_hash"])

        # ---- Step 5: repeated v2 retry reuses the new allocation without rebooking ----
        v2_retry = coord.issue_purchase_order(dict(PAYLOAD))
        assert v2_retry["reused"] is True
        assert v2_retry["po_id"] == v2["po_id"]
        coord.issue_purchase_order(dict(PAYLOAD))
        assert count_order_slips(coord, ORDER_ID, v2["config_hash"]) == v2_slip_count

        chain = coord.dispatch_log.verify_chain()
        assert chain.valid, chain.detail

        history = coord.list_purchase_orders(ORDER_ID)
        event_types = [event["event_type"] for event in history["events"]]
        assert "SUBSTITUTE_QUOTA_INVALIDATED" in event_types
        statuses = {order["po_id"]: order["status"] for order in history["orders"]}
        assert statuses[v1["po_id"]] == "SUPERSEDED"
        assert statuses[v2["po_id"]] == "ISSUED"

        report = {
            "scenario": "extra_white_truffle_substitution_version_idempotency",
            "order_id": ORDER_ID,
            "v1": {
                "po_id": v1["po_id"],
                "policy_version": v1["policy_version"],
                "decision": v1["substitution"]["code"],
                "lines": v1_lots,
                "unsubstituted_grams": v1["unsubstituted_grams"],
                "slip_count": v1_slip_count,
                "files": [str(v1_files[0]), str(v1_files[1])],
            },
            "v2": {
                "po_id": v2["po_id"],
                "policy_version": v2["policy_version"],
                "decision": v2["substitution"]["code"],
                "lines": {line["lot_id"]: line["allocated_grams"] for line in v2["lines"]},
                "unsubstituted_grams": v2["unsubstituted_grams"],
                "invalidated_substitute_grams": v2["invalidated_substitute_grams"],
                "slip_count": v2_slip_count,
                "files": [str(v2_files[0]), str(v2_files[1])],
            },
            "retry_idempotency": "same order+version retries reused; dispatch slip counts stable",
            "hash_chain_valid": chain.valid,
            "events": event_types,
        }
        report_path = orders_dir / "scenario_report.json"
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(report, ensure_ascii=False, indent=2))
        print(f"\n采买单 Markdown:\n  {v1_files[1]}\n  {v2_files[1]}")
        return 0
    finally:
        coord.ledger.close()


if __name__ == "__main__":
    raise SystemExit(main())
