"""Contracts for version-bound truffle purchase orders (采买单) and graded substitution.

Business rules encoded here (see docs/SPEC.md §1.6):

* 订特级（Extra）白松露（``tuber_magnatum``）时，跨菌种（跨品种）批次一律不得分货；
* 指定等级的同菌种合规现货足量时，只分配该等级正批，不启用任何替补；
* 特级缺口只能由「同菌种、等级恰好低一级、邻产区、当前策略合规」的白松露批次替补，
  是否替补与替补克重由 :mod:`purchase_order.planner` 的风险权衡决策给出；
* 采买单按 ``(order_id, policy config_hash)`` 幂等：同单同版重试复用原分货结果、
  不重复记账；策略换版（如新增禁采规则）后同单重试按新版重新出单，
  被禁批次的旧替补配额随旧修订作废并留痕。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

#: Grade ladder, larger rank means finer grade. ``低一级`` = rank - 1.
GRADE_LADDER: dict[str, int] = {
    "Extra": 4,
    "First": 3,
    "Second": 2,
    "Pieces": 1,
}

#: Reverse lookup rank -> canonical grade code.
GRADE_NAMES_BY_RANK: dict[int, str] = {rank: grade for grade, rank in GRADE_LADDER.items()}

#: Chinese display names for grade tiers.
GRADE_CN: dict[str, str] = {
    "Extra": "特级",
    "First": "一级",
    "Second": "二级",
    "Pieces": "碎块",
}

#: Chinese display names for supported species codes.
SPECIES_CN: dict[str, str] = {
    "tuber_magnatum": "意大利白松露",
    "tuber_melanosporum": "佩里戈尔黑松露",
    "tuber_uncinatum": "秋季（勃艮第）松露",
    "tuber_aestivum": "夏松露",
    "tuber_indicum": "云南印度块菌（黑松露）",
    "any": "不限菌种",
}

#: Default adjacent production-area map (邻产区). Payload/request overrides merge on top.
DEFAULT_NEIGHBOR_REGIONS: dict[str, tuple[str, ...]] = {
    "piedmont_alba": ("umbria",),
    "umbria": ("piedmont_alba",),
    "perigord": ("burgundy",),
    "burgundy": ("perigord",),
    "yunnan_chuxiong": (),
}

#: Line roles on a purchase order.
ROLE_PRIMARY = "PRIMARY_EXACT_GRADE"
ROLE_SUBSTITUTE = "SUBSTITUTE_NEIGHBOR_LOWER_GRADE"

#: Ledger reason codes used on the hash-chained dispatch book.
REASON_PRIMARY = "PURCHASE_PRIMARY_EXACT_GRADE"
REASON_SUBSTITUTE = "PURCHASE_SUBSTITUTE_NEIGHBOR_LOWER_GRADE"

#: Substitution decision codes written into the purchase order.
DECISION_PRIMARY_SUFFICIENT = "PRIMARY_SUFFICIENT"
DECISION_SUBSTITUTION_APPLIED = "SUBSTITUTION_APPLIED"
DECISION_SUBSTITUTION_PARTIAL = "SUBSTITUTION_PARTIAL"
DECISION_NO_ELIGIBLE = "NO_ELIGIBLE_SUBSTITUTE"
DECISION_AROMA_RISK = "AROMA_RISK_DOMINATES"
DECISION_DISABLED = "SUBSTITUTION_DISABLED"

#: Persisted order revision lifecycle status.
ORDER_STATUS_ISSUED = "ISSUED"
ORDER_STATUS_SUPERSEDED = "SUPERSEDED"

#: Purchase-order event types.
EVENT_ISSUED = "PURCHASE_ORDER_ISSUED"
EVENT_REUSED = "PURCHASE_ORDER_REUSED"
EVENT_SUPERSEDED = "PURCHASE_ORDER_SUPERSEDED"
EVENT_SUBSTITUTE_INVALIDATED = "SUBSTITUTE_QUOTA_INVALIDATED"


@dataclass(frozen=True)
class SubstitutionPolicy:
    """Tunable, fully traceable substitution decision parameters.

    Every field is resolved from (defaults <- active policy payload
    ``purchase_substitution`` <- per-request ``substitution_policy``) so rule updates can
    change both compliance windows and the trade-off thresholds without code changes.
    """

    enabled: bool = True
    #: Only the grade exactly ``step_down`` rungs below the requested grade may substitute.
    grade_step_down: int = 1
    #: Substitute lots must share the requested species (跨品种不得分货).
    require_same_species: bool = True
    #: Substitute lots must sit in a configured neighbor region of the target origin(s).
    require_neighbor_region: bool = True
    #: Anchor region -> allowed neighboring regions.
    neighbor_regions: dict[str, tuple[str, ...]] = field(
        default_factory=lambda: dict(DEFAULT_NEIGHBOR_REGIONS)
    )
    #: Caller-declared extra allowed regions for this single order.
    explicit_allowed_regions: tuple[str, ...] = ()
    #: Hard aroma quality floor (cosine against the dish aroma profile).
    min_aroma_cosine: float = 0.90
    #: Weight of service-delay pressure (shortfall ratio) in the go/no-go net benefit.
    delay_risk_weight: float = 1.0
    #: Weight of aroma drift (1 - best cosine) in the go/no-go net benefit.
    aroma_risk_weight: float = 1.0
    #: Minimum net benefit required to authorize substitution.
    decision_margin: float = 0.0
    #: Maximum substituted grams as a fraction of requested grams.
    max_substitution_ratio: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "grade_step_down": self.grade_step_down,
            "require_same_species": self.require_same_species,
            "require_neighbor_region": self.require_neighbor_region,
            "neighbor_regions": {k: list(v) for k, v in self.neighbor_regions.items()},
            "explicit_allowed_regions": list(self.explicit_allowed_regions),
            "min_aroma_cosine": self.min_aroma_cosine,
            "delay_risk_weight": self.delay_risk_weight,
            "aroma_risk_weight": self.aroma_risk_weight,
            "decision_margin": self.decision_margin,
            "max_substitution_ratio": self.max_substitution_ratio,
        }


@dataclass(frozen=True)
class PurchaseOrderLine:
    """One allocated lot line on the purchase order (primary or substitution)."""

    line_no: int
    lot_id: str
    species_code: str
    origin_region: str
    grade_tier: str
    role: str
    allocated_grams: int
    allocated_boxes: int
    capacity_grams: int
    score_weight: float
    priority_rank: int
    aroma_cosine: float | None
    reason_code: str
    #: Human-readable allocation / substitution rationale (Chinese, numbers included).
    reason_text: str
    matched_rule_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class SubstitutionCandidateTrace:
    """Per-lot evaluation trace making the system's substitution decision auditable."""

    lot_id: str
    species_code: str
    origin_region: str
    grade_tier: str
    compliant: bool
    blocked_reason_code: str = ""
    matched_rule_ids: tuple[str, ...] = ()
    same_species: bool = False
    grade_is_one_lower: bool = False
    is_neighbor_region: bool = False
    aroma_cosine: float | None = None
    eligible: bool = False
    exclusion_reasons: tuple[str, ...] = ()
    target_grams: int = 0
    allocated_grams: int = 0
    chosen: bool = False


@dataclass(frozen=True)
class SubstitutionDecision:
    """The system's when/how-much substitution verdict with full quantitative rationale."""

    code: str
    triggered: bool
    reason: str
    requested_grams: int
    primary_grams: int
    gap_grams: int
    substituted_grams: int
    unsubstituted_grams: int
    delay_pressure: float
    aroma_drift_best: float | None
    net_benefit: float | None
    policy: dict[str, Any]
    candidates: tuple[SubstitutionCandidateTrace, ...] = ()


@dataclass(frozen=True)
class BlockedLotRecord:
    """Compact compliance intercept record attached to a purchase order."""

    lot_id: str
    species_code: str
    origin_region: str
    grade_tier: str
    primary_status: str
    reason_code: str
    matched_rule_ids: tuple[str, ...]
    was_prior_substitute: bool = False
    invalidated_grams: int = 0


@dataclass(frozen=True)
class PurchaseOrderDocument:
    """Immutable, version-bound 采买单 document."""

    po_id: str
    order_id: str
    revision_no: int
    status: str
    policy_version: int
    config_hash: str
    edition_code: str
    issued_utc: str
    request_fingerprint: str
    chef_id: str
    raw_query: str
    order_utc: str
    target_species: str
    target_grade: str
    target_regions: tuple[str, ...]
    requested_grams: int
    primary_grams: int
    substituted_grams: int
    allocated_grams: int
    unsubstituted_grams: int
    lines: tuple[PurchaseOrderLine, ...]
    substitution: SubstitutionDecision
    blocked_lots: tuple[BlockedLotRecord, ...] = ()
    prior_revision_po_id: str | None = None
    invalidated_substitute_grams: int = 0
    invalidated_lot_ids: tuple[str, ...] = ()
    invalidation_reason_code: str = ""
    slip_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Return a fully JSON-native dict (every tuple becomes a list) for API/persistence."""
        from dataclasses import asdict

        return json.loads(json.dumps(asdict(self), ensure_ascii=False))

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PurchaseOrderDocument":
        lines = tuple(PurchaseOrderLine(**_filter_fields(PurchaseOrderLine, row)) for row in data.get("lines", ()))
        decision_raw = dict(data.get("substitution") or {})
        candidates = tuple(
            SubstitutionCandidateTrace(**_filter_fields(SubstitutionCandidateTrace, row))
            for row in decision_raw.get("candidates", ())
        )
        decision = SubstitutionDecision(
            code=str(decision_raw.get("code", "")),
            triggered=bool(decision_raw.get("triggered", False)),
            reason=str(decision_raw.get("reason", "")),
            requested_grams=int(decision_raw.get("requested_grams", 0)),
            primary_grams=int(decision_raw.get("primary_grams", 0)),
            gap_grams=int(decision_raw.get("gap_grams", 0)),
            substituted_grams=int(decision_raw.get("substituted_grams", 0)),
            unsubstituted_grams=int(decision_raw.get("unsubstituted_grams", 0)),
            delay_pressure=float(decision_raw.get("delay_pressure", 0.0)),
            aroma_drift_best=decision_raw.get("aroma_drift_best"),
            net_benefit=decision_raw.get("net_benefit"),
            policy=dict(decision_raw.get("policy", {})),
            candidates=candidates,
        )
        blocked = tuple(
            BlockedLotRecord(**_filter_fields(BlockedLotRecord, row))
            for row in data.get("blocked_lots", ())
        )
        return cls(
            po_id=str(data["po_id"]),
            order_id=str(data["order_id"]),
            revision_no=int(data.get("revision_no", 1)),
            status=str(data.get("status", ORDER_STATUS_ISSUED)),
            policy_version=int(data["policy_version"]),
            config_hash=str(data["config_hash"]),
            edition_code=str(data.get("edition_code", "")),
            issued_utc=str(data.get("issued_utc", "")),
            request_fingerprint=str(data.get("request_fingerprint", "")),
            chef_id=str(data.get("chef_id", "")),
            raw_query=str(data.get("raw_query", "")),
            order_utc=str(data.get("order_utc", "")),
            target_species=str(data.get("target_species", "any")),
            target_grade=str(data.get("target_grade", "First")),
            target_regions=tuple(data.get("target_regions", ())),
            requested_grams=int(data.get("requested_grams", 0)),
            primary_grams=int(data.get("primary_grams", 0)),
            substituted_grams=int(data.get("substituted_grams", 0)),
            allocated_grams=int(data.get("allocated_grams", 0)),
            unsubstituted_grams=int(data.get("unsubstituted_grams", 0)),
            lines=lines,
            substitution=decision,
            blocked_lots=blocked,
            prior_revision_po_id=data.get("prior_revision_po_id"),
            invalidated_substitute_grams=int(data.get("invalidated_substitute_grams", 0)),
            invalidated_lot_ids=tuple(data.get("invalidated_lot_ids", ())),
            invalidation_reason_code=str(data.get("invalidation_reason_code", "")),
            slip_ids=tuple(data.get("slip_ids", ())),
        )


@dataclass(frozen=True)
class PurchaseOrderIssueResult:
    """Outcome of an idempotent purchase-order issue/retry call."""

    order: PurchaseOrderDocument
    reused: bool
    recorded_slip_ids: tuple[str, ...] = ()
    events: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        payload = self.order.to_dict()
        payload["reused"] = self.reused
        payload["recorded_slip_ids"] = list(self.recorded_slip_ids)
        payload["events"] = [dict(event) for event in self.events]
        return payload


def _filter_fields(dataclass_type: type, row: dict[str, Any]) -> dict[str, Any]:
    """Keep only constructor fields so JSON round-trips tolerate added/removed keys."""
    import dataclasses

    known = {field.name for field in dataclasses.fields(dataclass_type)}
    return {key: value for key, value in row.items() if key in known}
