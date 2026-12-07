"""Pure substitution decision engine and two-stage constrained allocation for purchase orders.

Stage 1 allocates the exact requested species + grade ("特级正批") with the existing
Decimal largest-remainder divider. Stage 2 only runs on the residual gap and decides, under a
transparent delay-vs-aroma risk trade-off, whether same-species / one-grade-lower /
neighbor-region / policy-compliant lots may substitute and how many grams each gets.

The module has no SQLite or ledger dependency; the orchestrating service persists the
result and books the hash-chained slips.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field, replace
from typing import Any, Sequence

from ..closed_season_gate.contracts import GateVerdict
from ..lot_quota_divider import LotQuotaDividerService, LotSupplyBucket, QuotaAllocationRequest
from ..aroma_ips_ranker.contracts import RankedTruffleLot
from ..season_ban_registry.contracts import PolicyEdition
from ..truffle_intent_lexer.contracts import ParsedTruffleIntent
from ..forage_multi_hit.contracts import TruffleLotFeature
from .contracts import (
    DECISION_AROMA_RISK,
    DECISION_DISABLED,
    DECISION_NO_ELIGIBLE,
    DECISION_PRIMARY_SUFFICIENT,
    DECISION_SUBSTITUTION_APPLIED,
    DECISION_SUBSTITUTION_PARTIAL,
    GRADE_CN,
    GRADE_LADDER,
    GRADE_NAMES_BY_RANK,
    REASON_PRIMARY,
    REASON_SUBSTITUTE,
    ROLE_PRIMARY,
    ROLE_SUBSTITUTE,
    SPECIES_CN,
    BlockedLotRecord,
    PurchaseOrderLine,
    SubstitutionCandidateTrace,
    SubstitutionDecision,
    SubstitutionPolicy,
)

#: Exclusion reason codes surfaced in candidate traces.
EX_CROSS_SPECIES = "CROSS_SPECIES"
EX_GRADE = "GRADE_NOT_EXACT_ONE_LOWER"
EX_REGION = "REGION_NOT_NEIGHBOR"
EX_ZERO_STOCK = "ZERO_AVAILABLE_GRAMS"
EX_AROMA_FLOOR = "AROMA_SIMILARITY_BELOW_FLOOR"
EX_AROMA_MISSING = "AROMA_PROFILE_MISSING"


@dataclass(frozen=True)
class PurchaseOrderPlan:
    """Computed allocation + decision before identity/persistence is assigned."""

    fingerprint: str
    lines: tuple[PurchaseOrderLine, ...]
    decision: SubstitutionDecision
    blocked_records: tuple[BlockedLotRecord, ...]
    primary_grams: int
    substituted_grams: int
    allocated_grams: int
    unsubstituted_grams: int
    anchor_regions: tuple[str, ...]
    expected_substitute_grade: str | None
    primary_lot_ids: tuple[str, ...]
    substitute_lot_ids: tuple[str, ...]
    receipts: dict[str, Any] = field(default_factory=dict)


def cosine_similarity(vector_a: Sequence[float], vector_b: Sequence[float]) -> float | None:
    """Cosine similarity over the shared prefix; returns None when a profile is empty."""
    if not vector_a or not vector_b:
        return None
    dim = min(len(vector_a), len(vector_b))
    if dim <= 0:
        return None
    dot = sum(float(vector_a[i]) * float(vector_b[i]) for i in range(dim))
    norm_a = math.sqrt(sum(float(vector_a[i]) ** 2 for i in range(dim)))
    norm_b = math.sqrt(sum(float(vector_b[i]) ** 2 for i in range(dim)))
    eps = 1e-12
    if norm_a <= eps or norm_b <= eps:
        return None
    return max(-1.0, min(1.0, dot / (norm_a * norm_b)))


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def resolve_substitution_policy(
    explicit: SubstitutionPolicy | dict[str, Any] | None,
    edition_payload: dict[str, Any] | None,
) -> SubstitutionPolicy:
    """Merge defaults <- policy ``purchase_substitution`` <- per-request override."""
    raw: dict[str, Any] = {}
    if isinstance(edition_payload, dict):
        policy_block = edition_payload.get("purchase_substitution")
        if isinstance(policy_block, dict):
            raw.update(policy_block)
    if isinstance(explicit, SubstitutionPolicy):
        return explicit
    if isinstance(explicit, dict):
        raw.update(explicit)

    neighbor_regions: dict[str, tuple[str, ...]] = {
        key: tuple(value) for key, value in SubstitutionPolicy().neighbor_regions.items()
    }
    supplied_neighbors = raw.get("neighbor_regions")
    if isinstance(supplied_neighbors, dict):
        for region, neighbors in supplied_neighbors.items():
            if isinstance(neighbors, str):
                neighbors = (neighbors,)
            if isinstance(neighbors, (list, tuple)):
                neighbor_regions[str(region)] = tuple(str(item) for item in neighbors)

    allowed_regions = raw.get("explicit_allowed_regions", raw.get("allowed_regions", ()))
    if isinstance(allowed_regions, str):
        allowed_regions = (allowed_regions,)
    explicit_allowed = tuple(str(item) for item in allowed_regions) if isinstance(allowed_regions, (list, tuple)) else ()

    return SubstitutionPolicy(
        enabled=bool(raw.get("enabled", True)),
        grade_step_down=max(0, int(raw.get("grade_step_down", 1))),
        require_same_species=bool(raw.get("require_same_species", True)),
        require_neighbor_region=bool(raw.get("require_neighbor_region", True)),
        neighbor_regions=neighbor_regions,
        explicit_allowed_regions=explicit_allowed,
        min_aroma_cosine=_clamp(float(raw.get("min_aroma_cosine", 0.90)), -1.0, 1.0),
        delay_risk_weight=max(0.0, float(raw.get("delay_risk_weight", 1.0))),
        aroma_risk_weight=max(0.0, float(raw.get("aroma_risk_weight", 1.0))),
        decision_margin=float(raw.get("decision_margin", 0.0)),
        max_substitution_ratio=_clamp(float(raw.get("max_substitution_ratio", 1.0)), 0.0, 1.0),
    )


def compute_request_fingerprint(
    *,
    order_id: str,
    intent: ParsedTruffleIntent,
    lots: Sequence[TruffleLotFeature],
) -> str:
    """Stable fingerprint of the demand + catalog state used by an order revision."""
    canonical = json.dumps(
        {
            "order_id": order_id,
            "raw_query": intent.raw_query,
            "species_code": intent.species_code,
            "grade_tier": intent.grade_tier,
            "origin_regions": list(intent.origin_regions),
            "requested_grams": intent.requested_grams,
            "order_utc": intent.order_utc,
            "desired_aroma": [round(float(v), 6) for v in intent.desired_aroma],
            "max_temp_c": intent.max_temp_c,
            "lots": [
                [
                    lot.lot_id,
                    lot.species,
                    lot.origin_region,
                    lot.grade_tier,
                    int(lot.available_grams),
                    lot.transit_temp_c,
                ]
                for lot in sorted(lots, key=lambda item: item.lot_id)
            ],
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


def _species_cn(code: str) -> str:
    return SPECIES_CN.get(code, code)


def _grade_cn(code: str) -> str:
    return GRADE_CN.get(code, code)


def _verdict_index(
    compliant: Sequence[GateVerdict],
    blocked: Sequence[GateVerdict],
) -> tuple[dict[str, GateVerdict], set[str]]:
    verdict_by_lot: dict[str, GateVerdict] = {}
    compliant_ids: set[str] = set()
    for verdict in compliant:
        verdict_by_lot[verdict.lot_id] = verdict
        compliant_ids.add(verdict.lot_id)
    for verdict in blocked:
        verdict_by_lot[verdict.lot_id] = verdict
    return verdict_by_lot, compliant_ids


def plan_purchase_order(
    *,
    order_id: str,
    edition: PolicyEdition,
    intent: ParsedTruffleIntent,
    lots: Sequence[TruffleLotFeature],
    compliant_verdicts: Sequence[GateVerdict],
    blocked_verdicts: Sequence[GateVerdict],
    ranked_lots: Sequence[RankedTruffleLot],
    policy_override: SubstitutionPolicy | dict[str, Any] | None = None,
    divider: LotQuotaDividerService | None = None,
) -> PurchaseOrderPlan:
    """Run the two-stage constrained allocation and produce the auditable decision plan."""
    divider_service = divider or LotQuotaDividerService()
    policy = resolve_substitution_policy(policy_override, edition.payload)
    lot_map = {lot.lot_id: lot for lot in lots}
    ranked_map = {ranked.lot_id: ranked for ranked in ranked_lots}
    verdict_by_lot, compliant_ids = _verdict_index(compliant_verdicts, blocked_verdicts)

    target_species = intent.species_code or "any"
    target_grade = intent.grade_tier or "First"
    requested_grams = max(1, int(intent.requested_grams))
    target_rank = GRADE_LADDER.get(target_grade)
    step_rank = (target_rank - policy.grade_step_down) if target_rank is not None else None
    expected_sub_grade = GRADE_NAMES_BY_RANK.get(step_rank) if step_rank is not None and step_rank >= 1 else None

    fingerprint = compute_request_fingerprint(order_id=order_id, intent=intent, lots=lots)

    # ------------------------------------------------------------------ Stage 1
    # Exact species + exact grade primary pool, ordered by IPS rank position.
    primary_ids_in_rank_order: list[str] = []
    for ranked in ranked_lots:
        lot = lot_map.get(ranked.lot_id)
        if lot is None or ranked.lot_id not in compliant_ids:
            continue
        species_ok = (not policy.require_same_species) or target_species == "any" or lot.species == target_species
        if species_ok and lot.grade_tier == target_grade:
            primary_ids_in_rank_order.append(lot.lot_id)
    for lot in lots:  # defensive: compliant but absent from rank output
        if lot.lot_id in compliant_ids and lot.lot_id not in primary_ids_in_rank_order:
            species_ok = (not policy.require_same_species) or target_species == "any" or lot.species == target_species
            if species_ok and lot.grade_tier == target_grade:
                primary_ids_in_rank_order.append(lot.lot_id)

    primary_buckets: list[LotSupplyBucket] = []
    for lot_id in primary_ids_in_rank_order:
        lot = lot_map[lot_id]
        ranked = ranked_map.get(lot_id)
        primary_buckets.append(
            LotSupplyBucket(
                lot_id=lot_id,
                origin_region=lot.origin_region,
                grade_tier=lot.grade_tier,
                available_grams=int(lot.available_grams),
                box_grams=max(1, int(lot.box_grams)),
                score_weight=max(1e-6, float(ranked.calibrated_prob if ranked else 0.5)),
                priority_rank=int(ranked.rank_position if ranked else len(primary_buckets) + 1),
            )
        )

    primary_receipt = divider_service.allocate(
        QuotaAllocationRequest(
            request_id=f"{order_id}:PRIMARY:v{edition.version}",
            target_total_units=requested_grams,
            unit_mode="grams",
            buckets=tuple(primary_buckets),
        )
    )
    primary_alloc_by_id = {row.lot_id: row for row in primary_receipt.allocations}

    lines: list[PurchaseOrderLine] = []
    line_no = 0
    for bucket in primary_buckets:
        alloc = primary_alloc_by_id.get(bucket.lot_id)
        grams = int(alloc.allocated_grams if alloc else 0)
        if grams <= 0:
            continue
        line_no += 1
        lot = lot_map[bucket.lot_id]
        cosine = cosine_similarity(lot.aroma_vector, intent.desired_aroma)
        rule_ids = tuple(m.rule_id for m in verdict_by_lot.get(lot.lot_id).matched_rules or ()) if lot.lot_id in verdict_by_lot else ()
        reason_text = (
            f"本单目标为{_species_cn(lot.species)}「{_grade_cn(target_grade)}（{target_grade}）」；"
            f"{lot.lot_id} 是同菌种、同目标等级的合规正批（产区 {lot.origin_region}，"
            f"冷链实测 {lot.transit_temp_c if lot.transit_temp_c is not None else '缺失'}℃），"
            f"在现行策略 v{edition.version}（config {edition.config_hash[:12]}…）下门禁放行；"
            f"同品种同等级合格批次共 {len(primary_buckets)} 个，按 IPS 校准概率权重经最大余额法分得 {grams}g"
            f"（该批库存上限 {int(lot.available_grams)}g）。"
        )
        lines.append(
            PurchaseOrderLine(
                line_no=line_no,
                lot_id=lot.lot_id,
                species_code=lot.species,
                origin_region=lot.origin_region,
                grade_tier=lot.grade_tier,
                role=ROLE_PRIMARY,
                allocated_grams=grams,
                allocated_boxes=int(alloc.allocated_boxes if alloc else 0),
                capacity_grams=int(lot.available_grams),
                score_weight=float(bucket.score_weight),
                priority_rank=int(bucket.priority_rank),
                aroma_cosine=cosine,
                reason_code=REASON_PRIMARY,
                reason_text=reason_text,
                matched_rule_ids=rule_ids,
            )
        )

    primary_grams = sum(line.allocated_grams for line in lines if line.role == ROLE_PRIMARY)
    gap_grams = max(0, requested_grams - primary_grams)

    # Anchor regions for the neighbor rule: explicit intent origins, else regions of primary lots.
    anchor_regions = tuple(intent.origin_regions)
    if not anchor_regions:
        anchor_regions = tuple(dict.fromkeys(lot_map[lid].origin_region for lid in primary_ids_in_rank_order))

    allowed_regions: set[str] = set(policy.explicit_allowed_regions)
    if policy.require_neighbor_region:
        for region in anchor_regions:
            allowed_regions.update(policy.neighbor_regions.get(region, ()))

    # ------------------------------------------------------------- Stage 2 eval
    traces: list[SubstitutionCandidateTrace] = []
    for lot in lots:
        verdict = verdict_by_lot.get(lot.lot_id)
        is_compliant = lot.lot_id in compliant_ids
        blocked_code = "" if is_compliant else str(verdict.reason_code if verdict else "UNKNOWN")
        matched = tuple(m.rule_id for m in verdict.matched_rules) if verdict is not None else ()

        same_species = (not policy.require_same_species) or target_species == "any" or lot.species == target_species
        grade_lower = expected_sub_grade is not None and lot.grade_tier == expected_sub_grade
        is_neighbor = (not policy.require_neighbor_region) or lot.origin_region in allowed_regions
        cosine = cosine_similarity(lot.aroma_vector, intent.desired_aroma)

        exclusions: list[str] = []
        if not same_species:
            exclusions.append(EX_CROSS_SPECIES)
        if not grade_lower:
            exclusions.append(EX_GRADE)
        if not is_neighbor:
            exclusions.append(EX_REGION)
        if int(lot.available_grams) <= 0:
            exclusions.append(EX_ZERO_STOCK)
        if not is_compliant:
            exclusions.append(f"COMPLIANCE_BLOCKED:{blocked_code}")
        if cosine is None:
            exclusions.append(EX_AROMA_MISSING)
        elif cosine < policy.min_aroma_cosine:
            exclusions.append(EX_AROMA_FLOOR)

        traces.append(
            SubstitutionCandidateTrace(
                lot_id=lot.lot_id,
                species_code=lot.species,
                origin_region=lot.origin_region,
                grade_tier=lot.grade_tier,
                compliant=is_compliant,
                blocked_reason_code=blocked_code,
                matched_rule_ids=matched,
                same_species=same_species,
                grade_is_one_lower=grade_lower,
                is_neighbor_region=is_neighbor,
                aroma_cosine=cosine,
                eligible=not exclusions,
                exclusion_reasons=tuple(exclusions),
            )
        )

    # Deterministic trace ordering: eligible by best aroma then lot id, then rejected by lot id.
    traces.sort(
        key=lambda t: (
            0 if t.eligible else 1,
            -(t.aroma_cosine if t.aroma_cosine is not None else -1.0),
            t.lot_id,
        )
    )
    eligible_traces = [t for t in traces if t.eligible]
    best_trace = max(
        eligible_traces,
        key=lambda t: (t.aroma_cosine if t.aroma_cosine is not None else -1.0,),
        default=None,
    )

    delay_pressure = round(gap_grams / requested_grams, 6) if requested_grams > 0 else 0.0
    best_drift = (
        round(1.0 - float(best_trace.aroma_cosine), 6)
        if best_trace is not None and best_trace.aroma_cosine is not None
        else None
    )
    net_benefit = (
        round(
            delay_pressure * policy.delay_risk_weight - (best_drift or 1.0) * policy.aroma_risk_weight,
            6,
        )
        if best_drift is not None
        else None
    )

    substituted_lines: list[PurchaseOrderLine] = []
    substituted_grams = 0
    decision_code = DECISION_PRIMARY_SUFFICIENT
    triggered = False
    decision_reason = ""
    sub_receipt = None
    sub_target = 0
    final_traces: tuple[SubstitutionCandidateTrace, ...] = tuple(traces)

    target_desc = f"{_species_cn(target_species)} {_grade_cn(target_grade)}（{target_grade}）"
    anchor_desc = "、".join(anchor_regions) if anchor_regions else "未指定产区"

    if gap_grams == 0:
        decision_code = DECISION_PRIMARY_SUFFICIENT
        decision_reason = (
            f"订购 {target_desc} {requested_grams}g，现行策略下同菌种同等级（{target_grade}）合规批次合计可供 "
            f"{primary_grams}g ≥ 需求 {requested_grams}g；按业务规则「特级足量时只分特级」，仅分配特级正批，"
            f"不启用跨等级/跨产区替补，未补克重为 0。"
        )
    elif not policy.enabled:
        decision_code = DECISION_DISABLED
        decision_reason = (
            f"特级正批缺口 {gap_grams}g（缺口率 {delay_pressure:.1%}），但本单替补开关为关闭状态，"
            f"系统不安排替补，未补克重 {gap_grams}g。"
        )
    elif not eligible_traces:
        decision_code = DECISION_NO_ELIGIBLE
        blocked_lower = [
            t for t in traces
            if t.same_species and t.grade_is_one_lower and t.is_neighbor_region and not t.compliant
        ]
        parts = [
            f"特级正批仅分得 {primary_grams}g，缺口 {gap_grams}g（缺口率 {delay_pressure:.1%}）。"
            f"按「同菌种、低一级、邻产区、合规、香气余弦≥{policy.min_aroma_cosine:.2f}」筛选后无合格替补批次。"
        ]
        if blocked_lower:
            detail = "；".join(
                f"{t.lot_id}（{t.origin_region}/{t.grade_tier}）被门禁拦截 {t.blocked_reason_code}"
                f"，命中规则 {','.join(t.matched_rule_ids) or '无'}"
                for t in blocked_lower
            )
            parts.append(f"邻区低一级白松露候选当前不可用：{detail}；其替补配额在新版禁采/合规规则下失效。")
        aroma_rejects = [
            t for t in traces
            if t.same_species and t.grade_is_one_lower and t.is_neighbor_region and t.compliant
            and EX_AROMA_FLOOR in t.exclusion_reasons
        ]
        if aroma_rejects:
            detail = "；".join(
                f"{t.lot_id} 香气余弦 {t.aroma_cosine:.4f}" if t.aroma_cosine is not None else t.lot_id
                for t in aroma_rejects
            )
            parts.append(f"香气相似度低于安全阈值：{detail}，为避免改变菜品香气不予替补。")
        parts.append(f"本次未补克重 {gap_grams}g，需追单或等待特级新货。")
        decision_reason = "".join(parts)
    elif net_benefit is not None and net_benefit < policy.decision_margin:
        decision_code = DECISION_AROMA_RISK
        triggered = False
        assert best_trace is not None and best_drift is not None and net_benefit is not None
        decision_reason = (
            f"特级缺口 {gap_grams}g（缺口率 {delay_pressure:.1%}）意味着上菜延误风险分 "
            f"{delay_pressure * policy.delay_risk_weight:.3f}；最佳邻区低一级候选 {best_trace.lot_id} 的香气余弦 "
            f"{best_trace.aroma_cosine:.4f}，香气漂移风险分 {best_drift * policy.aroma_risk_weight:.3f}；"
            f"净收益 {net_benefit:.3f} < 决策阈值 {policy.decision_margin:.3f}，"
            f"系统判定当前替补对菜品香气的改变代价高于缺货延误代价，本单不启用替补，未补克重 {gap_grams}g。"
        )
    else:
        triggered = True
        ratio_cap = int(math.floor(requested_grams * policy.max_substitution_ratio + 1e-9))
        sub_target = max(0, min(gap_grams, ratio_cap))
        chosen_traces = list(eligible_traces)
        sub_buckets: list[LotSupplyBucket] = []
        rank_by_lot: dict[str, int] = {}
        for rank_index, trace in enumerate(chosen_traces, start=1):
            lot = lot_map[trace.lot_id]
            cosine = trace.aroma_cosine if trace.aroma_cosine is not None else 0.0
            rank_by_lot[trace.lot_id] = rank_index
            sub_buckets.append(
                LotSupplyBucket(
                    lot_id=trace.lot_id,
                    origin_region=lot.origin_region,
                    grade_tier=lot.grade_tier,
                    available_grams=int(lot.available_grams),
                    box_grams=max(1, int(lot.box_grams)),
                    score_weight=max(1e-6, float(cosine)),
                    priority_rank=rank_index,
                )
            )
        sub_receipt = divider_service.allocate(
            QuotaAllocationRequest(
                request_id=f"{order_id}:SUBSTITUTE:v{edition.version}",
                target_total_units=sub_target,
                unit_mode="grams",
                buckets=tuple(sub_buckets),
            )
        )
        sub_alloc_by_id = {row.lot_id: row for row in sub_receipt.allocations}
        trace_updates: dict[str, dict[str, Any]] = {}
        for trace in traces:
            if not trace.eligible:
                continue
            alloc = sub_alloc_by_id.get(trace.lot_id)
            grams = int(alloc.allocated_grams if alloc else 0)
            trace_updates[trace.lot_id] = {
                "target_grams": sub_target,
                "allocated_grams": grams,
                "chosen": grams > 0,
            }
        final_traces = tuple(
            replace(trace, **trace_updates.get(trace.lot_id, {})) for trace in traces
        )
        for bucket in sub_buckets:
            alloc = sub_alloc_by_id.get(bucket.lot_id)
            grams = int(alloc.allocated_grams if alloc else 0)
            if grams <= 0:
                continue
            line_no += 1
            lot = lot_map[bucket.lot_id]
            trace = next(t for t in traces if t.lot_id == bucket.lot_id)
            cosine = trace.aroma_cosine
            reason_text = (
                f"特级（{target_grade}）{_species_cn(target_species)}正批缺口 {gap_grams}g，系统风险权衡后决定替补："
                f"候选 {lot.lot_id} 与订单指定菌种相同（{lot.species} / {_species_cn(lot.species)}）、"
                f"等级恰好低一级（{target_grade}→{lot.grade_tier}「{_grade_cn(lot.grade_tier)}」）、"
                f"产区 {lot.origin_region} 属于目标产区（{anchor_desc}）的邻产区、现行策略门禁合规，"
                f"香气余弦 {cosine:.4f} ≥ 阈值 {policy.min_aroma_cosine:.2f}；"
                f"延误压力 {delay_pressure:.3f} 对香气漂移 {1 - (cosine or 0.0):.4f} 的净收益 "
                f"{net_benefit:.3f} ≥ 阈值 {policy.decision_margin:.3f}。"
                f"按香气相似度权重与最大余额法补分 {grams}g（库存上限 {int(lot.available_grams)}g）。"
            )
            substituted_lines.append(
                PurchaseOrderLine(
                    line_no=line_no,
                    lot_id=lot.lot_id,
                    species_code=lot.species,
                    origin_region=lot.origin_region,
                    grade_tier=lot.grade_tier,
                    role=ROLE_SUBSTITUTE,
                    allocated_grams=grams,
                    allocated_boxes=int(alloc.allocated_boxes if alloc else 0),
                    capacity_grams=int(lot.available_grams),
                    score_weight=float(bucket.score_weight),
                    priority_rank=int(bucket.priority_rank),
                    aroma_cosine=cosine,
                    reason_code=REASON_SUBSTITUTE,
                    reason_text=reason_text,
                    matched_rule_ids=(),
                )
            )
        lines.extend(substituted_lines)
        substituted_grams = sum(line.allocated_grams for line in substituted_lines)
        unsub_after_sub = max(0, requested_grams - primary_grams - substituted_grams)
        if unsub_after_sub == 0:
            decision_code = DECISION_SUBSTITUTION_APPLIED
        else:
            decision_code = DECISION_SUBSTITUTION_PARTIAL
        best_desc = (
            f"{best_trace.lot_id} 香气余弦 {best_trace.aroma_cosine:.4f}（漂移 {best_drift:.4f}）"
            if best_trace is not None and best_trace.aroma_cosine is not None
            else "无"
        )
        decision_reason = (
            f"特级正批可供 {primary_grams}g，缺口 {gap_grams}g（缺口率 {delay_pressure:.1%}）。"
            f"系统权衡上菜延误风险（压力分 {delay_pressure * policy.delay_risk_weight:.3f}）与邻区低一级白松露的"
            f"香气改变风险（最佳候选 {best_desc}，漂移分 {best_drift * policy.aroma_risk_weight if best_drift is not None else 1.0:.3f}，"
            f"净收益 {net_benefit:.3f} ≥ {policy.decision_margin:.3f}），决定启用替补，"
            f"替补目标 {sub_target}g，实际补分 {substituted_grams}g；"
            + (
                f"缺口已全部由邻区低一级白松露补足，未补克重 0g。"
                if unsub_after_sub == 0
                else f"受合格替补库存/比例上限限制，仍有未补克重 {unsub_after_sub}g。"
            )
        )

    unsubstituted_grams = max(0, requested_grams - primary_grams - substituted_grams)
    decision = SubstitutionDecision(
        code=decision_code,
        triggered=triggered,
        reason=decision_reason,
        requested_grams=requested_grams,
        primary_grams=primary_grams,
        gap_grams=gap_grams,
        substituted_grams=substituted_grams,
        unsubstituted_grams=unsubstituted_grams,
        delay_pressure=delay_pressure,
        aroma_drift_best=best_drift,
        net_benefit=net_benefit,
        policy=policy.to_dict(),
        candidates=final_traces,
    )

    blocked_records: list[BlockedLotRecord] = []
    for verdict in blocked_verdicts:
        lot = lot_map.get(verdict.lot_id)
        blocked_records.append(
            BlockedLotRecord(
                lot_id=verdict.lot_id,
                species_code=lot.species if lot else "",
                origin_region=lot.origin_region if lot else "",
                grade_tier=lot.grade_tier if lot else "",
                primary_status=str(verdict.primary_status.value if hasattr(verdict.primary_status, "value") else verdict.primary_status),
                reason_code=str(verdict.reason_code),
                matched_rule_ids=tuple(m.rule_id for m in verdict.matched_rules),
            )
        )

    return PurchaseOrderPlan(
        fingerprint=fingerprint,
        lines=tuple(lines),
        decision=decision,
        blocked_records=tuple(blocked_records),
        primary_grams=primary_grams,
        substituted_grams=substituted_grams,
        allocated_grams=primary_grams + substituted_grams,
        unsubstituted_grams=unsubstituted_grams,
        anchor_regions=anchor_regions,
        expected_substitute_grade=expected_sub_grade,
        primary_lot_ids=tuple(line.lot_id for line in lines if line.role == ROLE_PRIMARY),
        substitute_lot_ids=tuple(line.lot_id for line in lines if line.role == ROLE_SUBSTITUTE),
        receipts={"primary": asdict_safe(primary_receipt), "substitute": asdict_safe(sub_receipt)},
    )


def asdict_safe(obj: Any) -> dict[str, Any] | None:
    from dataclasses import asdict, is_dataclass

    if obj is None:
        return None
    if is_dataclass(obj):
        return asdict(obj)
    return {"repr": repr(obj)}
