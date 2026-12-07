"""Tests for the version-bound 采买单 purchase-order entry and graded substitution engine.

Covers the task invariants:
* 订特级白松露时跨品种批次不得分货；特级足量时只分特级；
* 系统按延误风险 vs 香气漂移决定是否替补及替补克重，采买单写清替补理由与未补克重；
* 禁采规则换版后被禁批次的替补配额失效，同单重试按新版出单；
* 同单同版重试复用原分货结果且不重复记账（含跨协调器实例持久复用）；
* CLI 与 HTTP 入口可出单并落盘 Markdown/JSON。
"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from truffle_fresh_recall.cli import main as cli_main
from truffle_fresh_recall.coordinator import TruffleRecallCoordinator
from truffle_fresh_recall.http_service import create_server
from truffle_fresh_recall.purchase_order import (
    PurchaseOrderStore,
    render_purchase_order_markdown,
)
from truffle_fresh_recall.sqlite_ledger import SqliteWalLedger
from truffle_fresh_recall.truffle_dispatch_log import TruffleDispatchLogService

ORDER_UTC = "2026-12-10T10:00:00Z"
DESIRED_AROMA = [0.90, 0.85, 0.80, 0.70, 0.90, 0.80, 0.90, 0.70]
CLOSE_AROMA = [0.92, 0.88, 0.82, 0.72, 0.92, 0.82, 0.92, 0.72]
FAR_AROMA = [0.10, 0.90, 0.10, 0.90, 0.10, 0.90, 0.10, 0.90]

NEIGHBOR_POLICY = {"neighbor_regions": {"region_a": ["region_b"]}}


def lot(
    lot_id: str,
    *,
    species: str = "tuber_magnatum",
    region: str = "region_a",
    grade: str = "Extra",
    grams: int = 300,
    temp: float | None = 3.0,
    aroma: list[float] | None = None,
    box: int = 100,
) -> dict:
    return {
        "lot_id": lot_id,
        "species": species,
        "origin_region": region,
        "terroir_tags": [region, species, grade.lower()],
        "grade_tier": grade,
        "available_grams": grams,
        "box_grams": box,
        "harvest_utc": "2026-12-09T05:00:00Z",
        "transit_temp_c": temp,
        "propensity": 0.5,
        "base_logit": 3.5,
        "aroma_vector": aroma if aroma is not None else CLOSE_AROMA,
        "chef_affinity": 0.8,
    }


def base_payload(order_id: str, grams: int, **extra) -> dict:
    payload = {
        "request_id": order_id,
        "chef_id": "CHEF-TEST",
        "raw_query": "特级白松露",
        "order_utc": ORDER_UTC,
        "desired_aroma": DESIRED_AROMA,
        "species_code_override": "tuber_magnatum",
        "grade_tier_override": "Extra",
        "origin_regions_override": ["region_a"],
        "requested_grams_override": grams,
        "substitution_policy": dict(NEIGHBOR_POLICY),
    }
    payload.update(extra)
    return payload


class PurchaseOrderTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "purchase.sqlite3"
        self.export_dir = Path(self.tmpdir.name) / "exports"
        self.coord = TruffleRecallCoordinator(
            db_path=self.db_path,
            export_dir=self.export_dir,
        )

    def tearDown(self) -> None:
        self.coord.ledger.close()
        self.tmpdir.cleanup()

    def slips_for(self, order_id: str, config_hash: str | None = None):
        ledger = SqliteWalLedger(self.db_path)
        try:
            log = TruffleDispatchLogService(ledger)
            slips = log.list_slips(limit=10000)
            return [
                s
                for s in slips
                if s.request_id == order_id and (config_hash is None or s.config_hash == config_hash)
            ]
        finally:
            ledger.close()

    def test_sufficient_extra_allocates_only_extra_and_never_cross_species(self) -> None:
        lots = [
            lot("LOT-EXTRA-A", grams=300),
            lot("LOT-BLACK-EXTRA", species="tuber_melanosporum", region="region_a", grade="Extra", grams=999),
            lot("LOT-FIRST-NB", region="region_b", grade="First", grams=200),
        ]
        result = self.coord.issue_purchase_order(base_payload("PO-SUFF", 250), lots_override=lots)

        self.assertFalse(result["reused"])
        self.assertEqual(result["substitution"]["code"], "PRIMARY_SUFFICIENT")
        self.assertFalse(result["substitution"]["triggered"])
        self.assertEqual(result["requested_grams"], 250)
        self.assertEqual(result["primary_grams"], 250)
        self.assertEqual(result["substituted_grams"], 0)
        self.assertEqual(result["unsubstituted_grams"], 0)
        self.assertEqual(len(result["lines"]), 1)
        line = result["lines"][0]
        self.assertEqual(line["lot_id"], "LOT-EXTRA-A")
        self.assertEqual(line["role"], "PRIMARY_EXACT_GRADE")
        self.assertEqual(line["allocated_grams"], 250)
        # Cross-species and lower-grade lots never appear on the order.
        self.assertEqual({l["lot_id"] for l in result["lines"]}, {"LOT-EXTRA-A"})
        release_slips = [s for s in self.slips_for("PO-SUFF", result["config_hash"]) if s.decision == "RELEASE"]
        self.assertEqual([s.lot_id for s in release_slips], ["LOT-EXTRA-A"])
        self.assertEqual(sum(s.allocated_grams for s in release_slips), 250)
        self.assertTrue(self.coord.dispatch_log.verify_chain().valid)

    def test_shortage_substitutes_neighbor_one_grade_lower_with_reason_and_shortfall(self) -> None:
        lots = [
            lot("LOT-EXTRA-A", grams=300),
            # Same species, one grade lower, neighbor region: the intended substitute (capped at 120g).
            lot("LOT-FIRST-NB", region="region_b", grade="First", grams=120),
            # Same species + one grade lower but NOT a neighbor region.
            lot("LOT-FIRST-FAR", region="region_c", grade="First", grams=500),
            # Same species + neighbor but two grades lower.
            lot("LOT-SECOND-NB", region="region_b", grade="Second", grams=500),
            # Cross-species neighbor First with huge stock: must never be split to this order.
            lot("LOT-BLACK-FIRST-NB", species="tuber_melanosporum", region="region_b", grade="First", grams=999),
            # Neighbor First but cold-chain over temperature -> compliance blocked.
            lot("LOT-FIRST-HOT", region="region_b", grade="First", grams=300, temp=6.5),
        ]
        result = self.coord.issue_purchase_order(base_payload("PO-PART", 500), lots_override=lots)

        self.assertEqual(result["substitution"]["code"], "SUBSTITUTION_PARTIAL")
        self.assertTrue(result["substitution"]["triggered"])
        self.assertEqual(result["primary_grams"], 300)
        self.assertEqual(result["substituted_grams"], 120)
        self.assertEqual(result["allocated_grams"], 420)
        self.assertEqual(result["unsubstituted_grams"], 80)

        by_lot = {line["lot_id"]: line for line in result["lines"]}
        self.assertEqual(set(by_lot), {"LOT-EXTRA-A", "LOT-FIRST-NB"})
        sub_line = by_lot["LOT-FIRST-NB"]
        self.assertEqual(sub_line["role"], "SUBSTITUTE_NEIGHBOR_LOWER_GRADE")
        self.assertEqual(sub_line["allocated_grams"], 120)
        self.assertIn("替补", sub_line["reason_text"])
        self.assertIn("低一级", sub_line["reason_text"])
        self.assertIn("region_b", sub_line["reason_text"])
        self.assertIn("LOT-FIRST-NB", result["substitution"]["reason"])
        self.assertIn("80", result["substitution"]["reason"])

        traces = {c["lot_id"]: c for c in result["substitution"]["candidates"]}
        self.assertTrue(traces["LOT-FIRST-NB"]["eligible"])
        self.assertEqual(traces["LOT-FIRST-NB"]["allocated_grams"], 120)
        self.assertTrue(traces["LOT-FIRST-NB"]["chosen"])
        self.assertIn("CROSS_SPECIES", traces["LOT-BLACK-FIRST-NB"]["exclusion_reasons"])
        self.assertFalse(traces["LOT-BLACK-FIRST-NB"]["eligible"])
        self.assertIn("REGION_NOT_NEIGHBOR", traces["LOT-FIRST-FAR"]["exclusion_reasons"])
        self.assertIn("GRADE_NOT_EXACT_ONE_LOWER", traces["LOT-SECOND-NB"]["exclusion_reasons"])
        self.assertIn("COMPLIANCE_BLOCKED:COLD_CHAIN_OVER_TEMP", traces["LOT-FIRST-HOT"]["exclusion_reasons"])

        markdown = render_purchase_order_markdown(result)
        self.assertIn("采买单", markdown)
        self.assertIn("替补理由", markdown)
        self.assertIn("未补克重", markdown)
        self.assertIn("80", markdown)
        self.assertIn("LOT-FIRST-NB", markdown)

        release_slips = [
            s for s in self.slips_for("PO-PART", result["config_hash"]) if s.decision == "RELEASE"
        ]
        self.assertEqual(
            sorted((s.lot_id, s.allocated_grams, s.reason_code) for s in release_slips),
            [
                ("LOT-EXTRA-A", 300, "PURCHASE_PRIMARY_EXACT_GRADE"),
                ("LOT-FIRST-NB", 120, "PURCHASE_SUBSTITUTE_NEIGHBOR_LOWER_GRADE"),
            ],
        )

    def test_full_substitution_covers_entire_gap(self) -> None:
        lots = [
            lot("LOT-EXTRA-A", grams=300),
            lot("LOT-FIRST-NB", region="region_b", grade="First", grams=200),
        ]
        result = self.coord.issue_purchase_order(base_payload("PO-FULL", 500), lots_override=lots)
        self.assertEqual(result["substitution"]["code"], "SUBSTITUTION_APPLIED")
        self.assertEqual(result["substituted_grams"], 200)
        self.assertEqual(result["unsubstituted_grams"], 0)
        self.assertEqual(result["allocated_grams"], 500)

    def test_aroma_floor_and_risk_tradeoff_can_decline_substitution(self) -> None:
        # Hard aroma floor rejects even a geographically/grade-qualified candidate.
        lots_floor = [
            lot("LOT-EXTRA-A", grams=990),
            lot("LOT-FIRST-NB", region="region_b", grade="First", grams=500, aroma=FAR_AROMA),
        ]
        payload_floor = base_payload(
            "PO-AROMA-FLOOR",
            1000,
            substitution_policy={"neighbor_regions": {"region_a": ["region_b"]}, "min_aroma_cosine": 0.999},
        )
        r_floor = self.coord.issue_purchase_order(payload_floor, lots_override=lots_floor)
        self.assertEqual(r_floor["substitution"]["code"], "NO_ELIGIBLE_SUBSTITUTE")
        self.assertFalse(r_floor["substitution"]["triggered"])
        self.assertEqual(r_floor["unsubstituted_grams"], 10)
        self.assertEqual({l["lot_id"] for l in r_floor["lines"]}, {"LOT-EXTRA-A"})

        # With the floor relaxed, a tiny shortfall versus large aroma drift makes the system
        # decide that aroma-change risk dominates serving-delay risk.
        lots_risk = [
            lot("LOT-EXTRA-A", grams=990),
            lot("LOT-FIRST-NB", region="region_b", grade="First", grams=500, aroma=FAR_AROMA),
        ]
        payload_risk = base_payload(
            "PO-AROMA-RISK",
            1000,
            substitution_policy={
                "neighbor_regions": {"region_a": ["region_b"]},
                "min_aroma_cosine": 0.0,
                "delay_risk_weight": 1.0,
                "aroma_risk_weight": 1.0,
            },
        )
        r_risk = self.coord.issue_purchase_order(payload_risk, lots_override=lots_risk)
        self.assertEqual(r_risk["substitution"]["code"], "AROMA_RISK_DOMINATES")
        self.assertFalse(r_risk["substitution"]["triggered"])
        self.assertEqual(r_risk["substitution"]["gap_grams"], 10)
        self.assertEqual(r_risk["unsubstituted_grams"], 10)
        self.assertEqual(r_risk["substituted_grams"], 0)
        self.assertIn("香气", r_risk["substitution"]["reason"])

    def test_policy_update_voids_banned_substitute_quota_and_retry_issues_new_version(self) -> None:
        lots = [
            lot("LOT-EXTRA-A", grams=300),
            lot("LOT-FIRST-NB", region="region_b", grade="First", grams=200),
        ]
        payload = base_payload("PO-BAN-1", 500)

        v1 = self.coord.issue_purchase_order(payload, lots_override=lots)
        h1 = v1["config_hash"]
        self.assertEqual(v1["policy_version"], 1)
        self.assertEqual(v1["substitution"]["code"], "SUBSTITUTION_APPLIED")
        self.assertEqual(v1["substituted_grams"], 200)
        v1_slips = self.slips_for("PO-BAN-1", h1)
        self.assertEqual(len(v1_slips), 2)  # two RELEASE lines, no blocked lots under v1
        v1_po_id = v1["po_id"]

        # Same-order same-version retry must reuse and book nothing new.
        v1_retry = self.coord.issue_purchase_order(dict(payload), lots_override=lots)
        self.assertTrue(v1_retry["reused"])
        self.assertEqual(v1_retry["po_id"], v1_po_id)
        self.assertEqual(len(self.slips_for("PO-BAN-1", h1)), 2)

        # Publish a new ban edition that outlaws the neighbor substitute batch's region/species
        # at the order timestamp.
        updated_payload = json.loads(json.dumps(self.coord.active_policy().payload))
        updated_payload["season_bans"].append(
            {
                "rule_id": "BAN-REGIONB-MAGNATUM-UPDATE",
                "region": "region_b",
                "species": "tuber_magnatum",
                "ban_start_utc": "2026-12-01T00:00:00Z",
                "ban_end_utc": "2026-12-31T00:00:00Z",
                "authority": "Test Forestry Decree Update",
            }
        )
        publish = self.coord.publish_policy(
            expected_version=1,
            edition_code="2026-WINTER-BAN-UPDATE",
            payload=updated_payload,
            notes="ban neighbor white truffle",
        )
        self.assertEqual(publish["edition"]["version"], 2)

        v2 = self.coord.issue_purchase_order(dict(payload), lots_override=lots)
        self.assertFalse(v2["reused"])
        self.assertEqual(v2["policy_version"], 2)
        self.assertNotEqual(v2["config_hash"], h1)
        self.assertEqual(v2["po_id"], "PO-BAN-1-V2")
        self.assertEqual(v2["prior_revision_po_id"], v1_po_id)
        # The banned substitute quota is voided; the order is re-issued under the new edition.
        self.assertEqual(v2["substitution"]["code"], "NO_ELIGIBLE_SUBSTITUTE")
        self.assertEqual([l["lot_id"] for l in v2["lines"]], ["LOT-EXTRA-A"])
        self.assertEqual(v2["primary_grams"], 300)
        self.assertEqual(v2["substituted_grams"], 0)
        self.assertEqual(v2["unsubstituted_grams"], 200)
        self.assertEqual(v2["invalidated_substitute_grams"], 200)
        self.assertEqual(v2["invalidated_lot_ids"], ["LOT-FIRST-NB"])
        self.assertEqual(v2["invalidation_reason_code"], "CLOSED_SEASON_BAN")

        blocked = {b["lot_id"]: b for b in v2["blocked_lots"]}
        self.assertIn("LOT-FIRST-NB", blocked)
        self.assertEqual(blocked["LOT-FIRST-NB"]["reason_code"], "CLOSED_SEASON_BAN")
        self.assertIn("BAN-REGIONB-MAGNATUM-UPDATE", blocked["LOT-FIRST-NB"]["matched_rule_ids"])
        self.assertTrue(blocked["LOT-FIRST-NB"]["was_prior_substitute"])
        self.assertEqual(blocked["LOT-FIRST-NB"]["invalidated_grams"], 200)

        trace = {c["lot_id"]: c for c in v2["substitution"]["candidates"]}["LOT-FIRST-NB"]
        self.assertFalse(trace["compliant"])
        self.assertIn("BAN-REGIONB-MAGNATUM-UPDATE", trace["matched_rule_ids"])
        self.assertIn("COMPLIANCE_BLOCKED:CLOSED_SEASON_BAN", trace["exclusion_reasons"])

        # Revision store: v1 superseded, v2 issued; invalidation event persisted.
        history = self.coord.list_purchase_orders("PO-BAN-1")
        statuses = {o["po_id"]: o["status"] for o in history["orders"]}
        self.assertEqual(statuses[v1_po_id], "SUPERSEDED")
        self.assertEqual(statuses["PO-BAN-1-V2"], "ISSUED")
        event_types = [e["event_type"] for e in history["events"]]
        self.assertIn("SUBSTITUTE_QUOTA_INVALIDATED", event_types)
        invalidation_event = next(
            e for e in history["events"] if e["event_type"] == "SUBSTITUTE_QUOTA_INVALIDATED"
        )
        self.assertEqual(invalidation_event["detail"]["invalidated_substitute_grams"], 200)

        # New-version retry reuses the v2 allocation and books no duplicate slips.
        h2 = v2["config_hash"]
        v2_retry = self.coord.issue_purchase_order(dict(payload), lots_override=lots)
        self.assertTrue(v2_retry["reused"])
        self.assertEqual(v2_retry["po_id"], "PO-BAN-1-V2")
        v2_slips_before = self.slips_for("PO-BAN-1", h2)
        self.assertEqual(len(v2_slips_before), 2)  # P1 RELEASE + banned S1 INTERCEPT
        self.coord.issue_purchase_order(dict(payload), lots_override=lots)
        self.coord.issue_purchase_order(dict(payload), lots_override=lots)
        v2_slips_after = self.slips_for("PO-BAN-1", h2)
        self.assertEqual(len(v2_slips_after), 2)
        # Old revision is still retrievable by its own hash without rebooking.
        old = self.coord.get_purchase_order("PO-BAN-1", config_hash=h1)
        self.assertTrue(old["reused"])
        self.assertEqual(old["po_id"], v1_po_id)
        self.assertEqual(len(self.slips_for("PO-BAN-1", h1)), 2)
        self.assertTrue(self.coord.dispatch_log.verify_chain().valid)

    def test_same_order_same_version_retry_reuses_across_coordinator_instances(self) -> None:
        lots = [
            lot("LOT-EXTRA-A", grams=300),
            lot("LOT-FIRST-NB", region="region_b", grade="First", grams=120),
        ]
        payload = base_payload("PO-IDEM", 500)
        first = self.coord.issue_purchase_order(payload, lots_override=lots)
        h = first["config_hash"]
        expected_slip_ids = set(first["slip_ids"])
        self.assertTrue(expected_slip_ids)

        for _ in range(3):
            retry = self.coord.issue_purchase_order(dict(payload), lots_override=lots)
            self.assertTrue(retry["reused"])
            self.assertEqual(retry["po_id"], first["po_id"])
            self.assertEqual(retry["lines"], first["lines"])
        slips = self.slips_for("PO-IDEM", h)
        self.assertEqual(len(slips), len(expected_slip_ids))
        self.assertEqual({s.slip_id for s in slips}, expected_slip_ids)

        # A brand-new coordinator pointed at the same SQLite file must reuse the persisted order.
        coord2 = TruffleRecallCoordinator(db_path=self.db_path, export_dir=self.export_dir)
        try:
            reopened = coord2.issue_purchase_order(dict(payload), lots_override=lots)
            self.assertTrue(reopened["reused"])
            self.assertEqual(reopened["po_id"], first["po_id"])
            self.assertEqual(reopened["unsubstituted_grams"], 80)
            self.assertEqual(len(self.slips_for("PO-IDEM", h)), len(expected_slip_ids))
        finally:
            coord2.ledger.close()
        self.assertTrue(self.coord.dispatch_log.verify_chain().valid)

    def test_purchase_order_store_unique_key_and_events(self) -> None:
        store = PurchaseOrderStore(self.coord.ledger)
        self.assertIsNone(store.find_order("MISSING", "hash-x"))
        result = self.coord.issue_purchase_order(
            base_payload("PO-STORE", 250),
            lots_override=[lot("LOT-EXTRA-A", grams=300)],
        )
        row = store.find_order("PO-STORE", result["config_hash"])
        self.assertIsNotNone(row)
        self.assertEqual(row["document"]["po_id"], result["po_id"])
        self.assertEqual(row["slip_ids"], result["slip_ids"])
        events = store.list_events("PO-STORE")
        self.assertTrue(any(e["event_type"] == "PURCHASE_ORDER_ISSUED" for e in events))

    def test_cli_purchase_command_writes_json_and_markdown_and_retry_is_idempotent(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            rc = cli_main(
                [
                    "--db-path", str(self.db_path),
                    "--export-dir", str(self.export_dir),
                    "purchase",
                    "--request-id", "PO-CLI-TEST",
                    "--query", "阿尔巴特级白松露 600g",
                    "--order-utc", "2026-12-07T10:30:00Z",
                ]
            )
        self.assertEqual(rc, 0)
        summary = json.loads(stdout.getvalue())
        self.assertEqual(summary["decision_code"], "SUBSTITUTION_APPLIED")
        self.assertEqual(summary["primary_grams"], 480)
        self.assertEqual(summary["substituted_grams"], 120)
        self.assertEqual(summary["unsubstituted_grams"], 0)
        json_path = Path(summary["written_files"][0])
        md_path = Path(summary["written_files"][1])
        self.assertTrue(json_path.is_file())
        self.assertTrue(md_path.is_file())
        document = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertEqual(
            {l["lot_id"] for l in document["lines"]},
            {"LOT-ALBA-2612-01", "LOT-UMBRIA-2612-05"},
        )
        markdown = md_path.read_text(encoding="utf-8")
        self.assertIn("未补克重", markdown)
        self.assertIn("替补理由", markdown)
        self.assertIn("LOT-UMBRIA-2612-05", markdown)

        # Second CLI invocation with the same order id + active version reuses the order.
        stdout2 = io.StringIO()
        with contextlib.redirect_stdout(stdout2):
            rc2 = cli_main(
                [
                    "--db-path", str(self.db_path),
                    "--export-dir", str(self.export_dir),
                    "purchase",
                    "--request-id", "PO-CLI-TEST",
                    "--query", "阿尔巴特级白松露 600g",
                    "--order-utc", "2026-12-07T10:30:00Z",
                ]
            )
        self.assertEqual(rc2, 0)
        summary2 = json.loads(stdout2.getvalue())
        self.assertTrue(summary2["reused"])
        slips = self.slips_for("PO-CLI-TEST", summary["config_hash"])
        # Canonical catalog v1: 2 release lines + 2 intercepts (Alba First over-temp,
        # Perigord Pieces telemetry missing).
        self.assertEqual(len(slips), 4)

    def test_http_purchase_endpoint_issues_and_reuses(self) -> None:
        server = create_server(host="127.0.0.1", port=0, coordinator=self.coord)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            body = json.dumps(
                {
                    "request_id": "PO-HTTP-1",
                    "raw_query": "阿尔巴特级白松露 500g",
                    "order_utc": "2026-12-07T10:00:00Z",
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/purchase/order",
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                first = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 200)
            self.assertFalse(first["reused"])
            self.assertEqual(first["primary_grams"], 480)
            self.assertEqual(first["substituted_grams"], 20)
            self.assertEqual(first["unsubstituted_grams"], 0)

            with urllib.request.urlopen(req, timeout=5) as resp:
                second = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(second["reused"])
            self.assertEqual(second["po_id"], first["po_id"])

            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/purchase/order?order_id=PO-HTTP-1", timeout=5
            ) as resp:
                fetched = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(fetched["po_id"], first["po_id"])

            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/purchase/orders", timeout=5
            ) as resp:
                listing = json.loads(resp.read().decode("utf-8"))
            self.assertIn("orders", listing)
            self.assertTrue(any(o["order_id"] == "PO-HTTP-1" for o in listing["orders"]))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
