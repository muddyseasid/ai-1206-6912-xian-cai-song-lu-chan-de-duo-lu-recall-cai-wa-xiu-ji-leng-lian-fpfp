"""Command-line entrypoint for truffle_fresh_recall workflows and HTTP server."""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Sequence

from .coordinator import TruffleRecallCoordinator
from .http_service import create_server
from .purchase_order import render_purchase_order_markdown


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="truffle_fresh_recall",
        description="Fresh truffle origin multi-path recall, closed-season gating, and IPS ranking CLI.",
    )
    parser.add_argument("--db-path", help="Override SQLite WAL ledger path")
    parser.add_argument("--export-dir", help="Override atomic JSON export directory")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run full sample procurement, compliance, quota, eval, and export demo")
    sub.add_parser("degraded", help="Run degraded and boundary invariant demonstrations")

    search_p = sub.add_parser("search", help="Run procurement recall and compliance flow for a raw query")
    search_p.add_argument("--query", required=True, help="Executive chef search query string")
    search_p.add_argument("--chef-id", default="CHEF-PARIS-09", help="Chef identifier for CF signal")
    search_p.add_argument("--order-utc", default="2026-12-05T10:30:00Z", help="Order UTC timestamp")
    search_p.add_argument("--unit-mode", choices=("grams", "boxes"), default="grams")

    purchase_p = sub.add_parser(
        "purchase",
        help="Issue a version-bound 采买单 (purchase order) with graded substitution decision",
    )
    purchase_p.add_argument("--query", default="", help="Chef raw query, e.g. '阿尔巴特级白松露 600g'")
    purchase_p.add_argument("--request-file", help="JSON file with the full purchase request payload")
    purchase_p.add_argument("--request-id", default="PO-CLI", help="Business order id (same id+version retries reuse)")
    purchase_p.add_argument("--chef-id", default="CHEF-PARIS-09", help="Chef identifier")
    purchase_p.add_argument("--order-utc", default="2026-12-07T10:30:00Z", help="Order UTC timestamp")
    purchase_p.add_argument("--grams", type=int, default=None, help="Requested grams override")
    purchase_p.add_argument("--species", default=None, help="Species code/alias override, e.g. tuber_magnatum or 白松露")
    purchase_p.add_argument("--grade", default=None, help="Grade override, e.g. Extra or 特级")
    purchase_p.add_argument("--origin", action="append", default=None, help="Origin region override (repeatable)")
    purchase_p.add_argument("--lots-file", help="Optional JSON lots catalog override")
    purchase_p.add_argument(
        "--substitution-policy-file",
        help="Optional JSON substitution policy overrides (thresholds / neighbor map)",
    )
    purchase_p.add_argument("--out-dir", help="Directory for the 采买单 JSON/Markdown files")
    purchase_p.add_argument("--no-ledger", action="store_true", help="Compute the order without booking ledger slips")

    policy_p = sub.add_parser("policy", help="Inspect, publish, or roll back season ban policies")
    policy_sub = policy_p.add_subparsers(dest="policy_action", required=True)
    policy_sub.add_parser("active", help="Show active policy edition")
    pub_p = policy_sub.add_parser("publish", help="Publish policy JSON file with optimistic lock")
    pub_p.add_argument("--expected-version", type=int, required=True)
    pub_p.add_argument("--edition-code", required=True)
    pub_p.add_argument("--payload-file", required=True)
    rb_p = policy_sub.add_parser("rollback", help="Roll back to a prior policy version")
    rb_p.add_argument("--expected-version", type=int, required=True)
    rb_p.add_argument("--target-version", type=int, required=True)

    eval_p = sub.add_parser("eval", help="Run offline Recall@K, NDCG@K, MRR, and ban intercept probe")
    eval_p.add_argument("--cases-file", default="sample_data/eval_benchmark_mixed.json")
    eval_p.add_argument("--top-k", type=int, default=3)

    serve_p = sub.add_parser("serve", help="Start standard-library ThreadingHTTPServer")
    serve_p.add_argument("--host", default="0.0.0.0")
    serve_p.add_argument("--port", type=int, default=8000)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Dispatch CLI subcommands and emit JSON summaries."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    coord = TruffleRecallCoordinator(
        db_path=args.db_path,
        export_dir=args.export_dir,
    )

    if args.command == "demo":
        result = coord.run_demo_suite()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "degraded":
        result = coord.run_degraded_suite()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "search":
        result = coord.run_procurement_flow(
            {
                "request_id": "REQ-CLI",
                "chef_id": args.chef_id,
                "raw_query": args.query,
                "order_utc": args.order_utc,
            },
            unit_mode=args.unit_mode,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "purchase":
        if args.request_file:
            payload = json.loads(Path(args.request_file).read_text(encoding="utf-8"))
        else:
            payload = {
                "request_id": args.request_id,
                "chef_id": args.chef_id,
                "raw_query": args.query,
                "order_utc": args.order_utc,
            }
            if args.grams is not None:
                payload["requested_grams_override"] = args.grams
            if args.species:
                payload["species_code_override"] = args.species
            if args.grade:
                payload["grade_tier_override"] = args.grade
            if args.origin:
                payload["origin_regions_override"] = args.origin
        lots_override = None
        if args.lots_file:
            lots_override = json.loads(Path(args.lots_file).read_text(encoding="utf-8"))
        if args.substitution_policy_file:
            payload["substitution_policy"] = json.loads(
                Path(args.substitution_policy_file).read_text(encoding="utf-8")
            )

        result = coord.issue_purchase_order(
            payload,
            lots_override=lots_override,
            record_ledger=not args.no_ledger,
        )

        out_dir = Path(args.out_dir) if args.out_dir else Path(coord._export_dir) / "purchase_orders"
        out_dir.mkdir(parents=True, exist_ok=True)
        safe_order = re.sub(r"[^A-Za-z0-9._-]+", "_", str(result.get("order_id", "PO"))).strip("_") or "PO"
        json_path = out_dir / f"{safe_order}__v{result.get('policy_version', 1)}.json"
        md_path = out_dir / f"{safe_order}__v{result.get('policy_version', 1)}.md"
        json_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        md_path.write_text(render_purchase_order_markdown(result) + "\n", encoding="utf-8")

        print(
            json.dumps(
                {
                    "po_id": result.get("po_id"),
                    "order_id": result.get("order_id"),
                    "reused": result.get("reused"),
                    "policy_version": result.get("policy_version"),
                    "config_hash": result.get("config_hash"),
                    "decision_code": result.get("substitution", {}).get("code"),
                    "requested_grams": result.get("requested_grams"),
                    "primary_grams": result.get("primary_grams"),
                    "substituted_grams": result.get("substituted_grams"),
                    "unsubstituted_grams": result.get("unsubstituted_grams"),
                    "line_count": len(result.get("lines", ())),
                    "written_files": [str(json_path), str(md_path)],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "policy":
        if args.policy_action == "active":
            print(json.dumps(asdict(coord.active_policy()), ensure_ascii=False, indent=2))
            return 0
        if args.policy_action == "publish":
            payload = json.loads(Path(args.payload_file).read_text(encoding="utf-8"))
            res = coord.publish_policy(
                expected_version=args.expected_version,
                edition_code=args.edition_code,
                payload=payload,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if args.policy_action == "rollback":
            res = coord.rollback_policy(
                expected_version=args.expected_version,
                target_version=args.target_version,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

    if args.command == "eval":
        cases = json.loads(Path(args.cases_file).read_text(encoding="utf-8"))
        report = coord.run_eval_from_payload(cases, top_k=args.top_k)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    if args.command == "serve":
        server = create_server(host=args.host, port=args.port, coordinator=coord)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return 0

    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
