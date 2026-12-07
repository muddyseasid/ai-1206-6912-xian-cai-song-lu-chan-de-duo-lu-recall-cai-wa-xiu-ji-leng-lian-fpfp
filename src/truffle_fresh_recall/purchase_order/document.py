"""Human-readable 采买单 rendering (Markdown) with explicit substitution reasons and shortfall."""

from __future__ import annotations

from typing import Any

from .contracts import (
    DECISION_AROMA_RISK,
    DECISION_DISABLED,
    DECISION_NO_ELIGIBLE,
    DECISION_PRIMARY_SUFFICIENT,
    DECISION_SUBSTITUTION_APPLIED,
    DECISION_SUBSTITUTION_PARTIAL,
    ROLE_SUBSTITUTE,
)

DECISION_CN: dict[str, str] = {
    DECISION_PRIMARY_SUFFICIENT: "特级足量，仅分特级（不替补）",
    DECISION_SUBSTITUTION_APPLIED: "启用替补，缺口全额补足",
    DECISION_SUBSTITUTION_PARTIAL: "启用替补，部分补足（仍有未补克重）",
    DECISION_NO_ELIGIBLE: "无合格替补（未补克重留存）",
    DECISION_AROMA_RISK: "香气风险占优，系统决定不替补",
    DECISION_DISABLED: "替补开关关闭",
}

ROLE_CN: dict[str, str] = {
    "PRIMARY_EXACT_GRADE": "特级正批",
    ROLE_SUBSTITUTE: "邻区低一级替补",
}


def _fmt_cosine(value: Any) -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value):.4f}"
    except (TypeError, ValueError):
        return "—"


def render_purchase_order_markdown(result: dict[str, Any]) -> str:
    """Render a purchase-order result dict (``PurchaseOrderIssueResult.to_dict``) as Markdown."""
    reused = bool(result.get("reused"))
    lines = result.get("lines", ())
    decision = result.get("substitution", {}) or {}
    candidates = decision.get("candidates", ()) or ()
    blocked = result.get("blocked_lots", ()) or ()

    out: list[str] = []
    out.append(f"# 松露采买单 {result.get('po_id', '')}")
    out.append("")
    out.append("## 单据头")
    out.append("")
    out.append(f"- 业务单号（order_id）：`{result.get('order_id', '')}`")
    out.append(f"- 修订版次：R{result.get('revision_no', 1)}"
                f"（策略版本 v{result.get('policy_version', '')}，config_hash `{result.get('config_hash', '')}`，"
                f"版次代码 {result.get('edition_code', '')}）")
    out.append(f"- 出单时间（UTC）：{result.get('issued_utc', '')}")
    out.append(f"- 重试状态：{'**同单同版重试，复用原分货结果，未重复记账**' if reused else '本次按当前生效策略新出单'}")
    if result.get("prior_revision_po_id"):
        out.append(f"- 上一修订：`{result.get('prior_revision_po_id')}`（已随新版策略作废）")
    out.append(f"- 主厨：{result.get('chef_id', '')}")
    out.append(f"- 原始请求：{result.get('raw_query', '')}")
    out.append(f"- 下单时刻（UTC）：{result.get('order_utc', '')}")
    regions = result.get("target_regions", ()) or ()
    out.append(
        f"- 采购标的：{result.get('target_species', '')} / 目标等级 {result.get('target_grade', '')}"
        f"（产区锚点：{'、'.join(regions) if regions else '未指定'}）"
    )
    out.append("")
    out.append("## 克重汇总")
    out.append("")
    out.append(f"| 项目 | 克重（g） |")
    out.append(f"|---|---:|")
    out.append(f"| 需求克重 | {int(result.get('requested_grams', 0))} |")
    out.append(f"| 特级正批分货 | {int(result.get('primary_grams', 0))} |")
    out.append(f"| 邻区低一级替补分货 | {int(result.get('substituted_grams', 0))} |")
    out.append(f"| 实分合计 | {int(result.get('allocated_grams', 0))} |")
    out.append(f"| **未补克重** | **{int(result.get('unsubstituted_grams', 0))}** |")
    out.append("")
    if result.get("invalidated_substitute_grams"):
        out.append(
            f"> 禁采规则换版失效：上一修订中被新版规则拦截批次的替补配额共 "
            f"**{int(result['invalidated_substitute_grams'])}g** 作废"
            f"（批次：{', '.join(result.get('invalidated_lot_ids', ()) or ())}；"
            f"原因码 `{result.get('invalidation_reason_code', '')}`）。"
        )
        out.append("")

    out.append("## 分货明细（含替补理由）")
    out.append("")
    out.append("| 行号 | 角色 | 批次 lot_id | 菌种 | 产区 | 等级 | 分货克重(g) | 盒数 | 香气余弦 | 理由 / 替补理由 |")
    out.append("|---:|---|---|---|---|---|---:|---:|---:|---|")
    for line in lines:
        reason = str(line.get("reason_text", "")).replace("|", "\\|").replace("\n", " ")
        out.append(
            f"| {line.get('line_no', '')} | {ROLE_CN.get(line.get('role'), line.get('role', ''))} "
            f"| `{line.get('lot_id', '')}` | {line.get('species_code', '')} "
            f"| {line.get('origin_region', '')} | {line.get('grade_tier', '')} "
            f"| {int(line.get('allocated_grams', 0))} | {int(line.get('allocated_boxes', 0))} "
            f"| {_fmt_cosine(line.get('aroma_cosine'))} | {reason} |"
        )
    out.append("")

    out.append("## 替补决策（系统何时替补、补多少）")
    out.append("")
    code = decision.get("code", "")
    out.append(f"- 决策码：`{code}` —— {DECISION_CN.get(code, code)}")
    out.append(f"- 是否触发替补：{'是' if decision.get('triggered') else '否'}")
    out.append(f"- 缺口：特级正批 {int(decision.get('primary_grams', 0))}g / 需求 {int(decision.get('requested_grams', 0))}g "
                f"→ 缺口 {int(decision.get('gap_grams', 0))}g")
    out.append(f"- 风险量化：延误压力 delay_pressure={float(decision.get('delay_pressure', 0.0)):.4f}；"
                f"最佳候选香气漂移 aroma_drift={_fmt_cosine(decision.get('aroma_drift_best'))}；"
                f"净收益 net_benefit={_fmt_cosine(decision.get('net_benefit'))}")
    policy = decision.get("policy", {}) or {}
    if policy:
        out.append(
            f"- 决策参数：启用={policy.get('enabled')}，降级级数={policy.get('grade_step_down')}，"
            f"香气下限={policy.get('min_aroma_cosine')}，延误权重={policy.get('delay_risk_weight')}，"
            f"香气权重={policy.get('aroma_risk_weight')}，决策裕度={policy.get('decision_margin')}，"
            f"替补比例上限={policy.get('max_substitution_ratio')}"
        )
    out.append(f"- **替补理由（决策陈述）**：{decision.get('reason', '')}")
    out.append("")
    out.append("### 候选批次评估轨迹")
    out.append("")
    out.append("| 批次 | 产区 | 等级 | 合规 | 同菌种 | 低一级 | 邻产区 | 香气余弦 | 入选 | 实际补(g) | 排除/拦截原因 |")
    out.append("|---|---|---|---|---|---|---|---:|---|---:|---|")
    for cand in candidates:
        exclusions = "；".join(cand.get("exclusion_reasons", ()) or ()) or ("—" if cand.get("eligible") else "")
        out.append(
            f"| `{cand.get('lot_id', '')}` | {cand.get('origin_region', '')} | {cand.get('grade_tier', '')} "
            f"| {'是' if cand.get('compliant') else '否(' + str(cand.get('blocked_reason_code', '')) + ')'} "
            f"| {'是' if cand.get('same_species') else '否'} "
            f"| {'是' if cand.get('grade_is_one_lower') else '否'} "
            f"| {'是' if cand.get('is_neighbor_region') else '否'} "
            f"| {_fmt_cosine(cand.get('aroma_cosine'))} "
            f"| {'✅' if cand.get('eligible') else '❌'} "
            f"| {int(cand.get('allocated_grams', 0))} | {exclusions} |"
        )
    out.append("")

    out.append("## 合规拦截记录")
    out.append("")
    if not blocked:
        out.append("- 本单批次池无拦截记录。")
    else:
        out.append("| 批次 | 菌种 | 产区 | 等级 | 主拦截状态 | 命中规则 | 曾为旧版替补 | 失效配额(g) |")
        out.append("|---|---|---|---|---|---|---|---:|")
        for rec in blocked:
            rules = ", ".join(rec.get("matched_rule_ids", ()) or ())
            out.append(
                f"| `{rec.get('lot_id', '')}` | {rec.get('species_code', '')} "
                f"| {rec.get('origin_region', '')} | {rec.get('grade_tier', '')} "
                f"| `{rec.get('reason_code', rec.get('primary_status', ''))}` | {rules} "
                f"| {'是' if rec.get('was_prior_substitute') else '否'} "
                f"| {int(rec.get('invalidated_grams', 0))} |"
            )
    out.append("")

    out.append("## 记账与幂等")
    out.append("")
    slip_ids = result.get("slip_ids", ()) or result.get("recorded_slip_ids", ()) or ()
    out.append(f"- 本修订台账 slip 数量：{len(slip_ids)}")
    for slip_id in slip_ids:
        out.append(f"  - `{slip_id}`")
    events = result.get("events", ()) or ()
    if events:
        out.append("- 生命周期事件：")
        for event in events:
            out.append(f"  - `{event.get('event_type', '')}` {event.get('po_id', '')}")
    out.append("")
    out.append(
        "> 守恒声明：分货克重合计 = 特级正批 + 替补；需求克重 = 实分合计 + 未补克重。"
        "同单同版重试返回同一 po_id 与同一分货结果，台账不追加重复 slip；"
        "策略换版后同单重试生成新修订，被禁批次替补配额失效并按新版重新分货。"
    )
    out.append("")
    return "\n".join(out)


def render_purchase_order_text(result: dict[str, Any]) -> str:
    """Plain-text fallback (same content hierarchy) for terminals that avoid Markdown."""
    return render_purchase_order_markdown(result)
