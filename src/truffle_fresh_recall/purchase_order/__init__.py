"""Version-bound truffle purchase orders (采买单) with graded neighbor substitution.

Public entry points:

* :class:`PurchaseOrderService` — idempotent issue/retry use case over the existing pipeline;
* :class:`PurchaseOrderStore` — SQLite revision/event persistence keyed by ``(order_id, config_hash)``;
* :func:`plan_purchase_order` — pure two-stage allocation + substitution risk decision engine;
* :func:`render_purchase_order_markdown` — human-readable 采买单 with reasons and unsubstituted grams.
"""

from .contracts import (
    DECISION_AROMA_RISK,
    DECISION_DISABLED,
    DECISION_NO_ELIGIBLE,
    DECISION_PRIMARY_SUFFICIENT,
    DECISION_SUBSTITUTION_APPLIED,
    DECISION_SUBSTITUTION_PARTIAL,
    EVENT_ISSUED,
    EVENT_REUSED,
    EVENT_SUBSTITUTE_INVALIDATED,
    EVENT_SUPERSEDED,
    GRADE_LADDER,
    ROLE_PRIMARY,
    ROLE_SUBSTITUTE,
    BlockedLotRecord,
    PurchaseOrderDocument,
    PurchaseOrderIssueResult,
    PurchaseOrderLine,
    SubstitutionCandidateTrace,
    SubstitutionDecision,
    SubstitutionPolicy,
)
from .document import render_purchase_order_markdown, render_purchase_order_text
from .planner import PurchaseOrderPlan, cosine_similarity, plan_purchase_order, resolve_substitution_policy
from .service import PurchaseOrderService
from .store import PurchaseOrderStore

__all__ = [
    "BlockedLotRecord",
    "DECISION_AROMA_RISK",
    "DECISION_DISABLED",
    "DECISION_NO_ELIGIBLE",
    "DECISION_PRIMARY_SUFFICIENT",
    "DECISION_SUBSTITUTION_APPLIED",
    "DECISION_SUBSTITUTION_PARTIAL",
    "EVENT_ISSUED",
    "EVENT_REUSED",
    "EVENT_SUBSTITUTE_INVALIDATED",
    "EVENT_SUPERSEDED",
    "GRADE_LADDER",
    "PurchaseOrderDocument",
    "PurchaseOrderIssueResult",
    "PurchaseOrderLine",
    "PurchaseOrderPlan",
    "PurchaseOrderService",
    "PurchaseOrderStore",
    "ROLE_PRIMARY",
    "ROLE_SUBSTITUTE",
    "SubstitutionCandidateTrace",
    "SubstitutionDecision",
    "SubstitutionPolicy",
    "cosine_similarity",
    "plan_purchase_order",
    "render_purchase_order_markdown",
    "render_purchase_order_text",
    "resolve_substitution_policy",
]
