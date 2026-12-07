# 松露采买单 PO-ALBA-EXTRA-600-V1

## 单据头

- 业务单号（order_id）：`PO-ALBA-EXTRA-600`
- 修订版次：R1（策略版本 v1，config_hash `1c01cb5c738965fa2a33f0dc`，版次代码 2026-WINTER-STD）
- 出单时间（UTC）：2026-12-07T20:18:39Z
- 重试状态：本次按当前生效策略新出单
- 主厨：CHEF-MILAN-03
- 原始请求：阿尔巴特级白松露 600g
- 下单时刻（UTC）：2026-12-07T10:30:00Z
- 采购标的：tuber_magnatum / 目标等级 Extra（产区锚点：piedmont_alba）

## 克重汇总

| 项目 | 克重（g） |
|---|---:|
| 需求克重 | 600 |
| 特级正批分货 | 480 |
| 邻区低一级替补分货 | 120 |
| 实分合计 | 600 |
| **未补克重** | **0** |

## 分货明细（含替补理由）

| 行号 | 角色 | 批次 lot_id | 菌种 | 产区 | 等级 | 分货克重(g) | 盒数 | 香气余弦 | 理由 / 替补理由 |
|---:|---|---|---|---|---|---:|---:|---:|---|
| 1 | 特级正批 | `LOT-ALBA-2612-01` | tuber_magnatum | piedmont_alba | Extra | 480 | 4 | 0.9997 | 本单目标为意大利白松露「特级（Extra）」；LOT-ALBA-2612-01 是同菌种、同目标等级的合规正批（产区 piedmont_alba，冷链实测 2.4℃），在现行策略 v1（config 1c01cb5c7389…）下门禁放行；同品种同等级合格批次共 1 个，按 IPS 校准概率权重经最大余额法分得 480g（该批库存上限 480g）。 |
| 2 | 邻区低一级替补 | `LOT-UMBRIA-2612-05` | tuber_magnatum | umbria | First | 120 | 1 | 0.9983 | 特级（Extra）意大利白松露正批缺口 120g，系统风险权衡后决定替补：候选 LOT-UMBRIA-2612-05 与订单指定菌种相同（tuber_magnatum / 意大利白松露）、等级恰好低一级（Extra→First「一级」）、产区 umbria 属于目标产区（piedmont_alba）的邻产区、现行策略门禁合规，香气余弦 0.9983 ≥ 阈值 0.90；延误压力 0.200 对香气漂移 0.0017 的净收益 0.198 ≥ 阈值 0.000。按香气相似度权重与最大余额法补分 120g（库存上限 360g）。 |

## 替补决策（系统何时替补、补多少）

- 决策码：`SUBSTITUTION_APPLIED` —— 启用替补，缺口全额补足
- 是否触发替补：是
- 缺口：特级正批 480g / 需求 600g → 缺口 120g
- 风险量化：延误压力 delay_pressure=0.2000；最佳候选香气漂移 aroma_drift=0.0017；净收益 net_benefit=0.1983
- 决策参数：启用=True，降级级数=1，香气下限=0.9，延误权重=1.0，香气权重=1.0，决策裕度=0.0，替补比例上限=1.0
- **替补理由（决策陈述）**：特级正批可供 480g，缺口 120g（缺口率 20.0%）。系统权衡上菜延误风险（压力分 0.200）与邻区低一级白松露的香气改变风险（最佳候选 LOT-UMBRIA-2612-05 香气余弦 0.9983（漂移 0.0017），漂移分 0.002，净收益 0.198 ≥ 0.000），决定启用替补，替补目标 120g，实际补分 120g；缺口已全部由邻区低一级白松露补足，未补克重 0g。

### 候选批次评估轨迹

| 批次 | 产区 | 等级 | 合规 | 同菌种 | 低一级 | 邻产区 | 香气余弦 | 入选 | 实际补(g) | 排除/拦截原因 |
|---|---|---|---|---|---|---|---:|---|---:|---|
| `LOT-UMBRIA-2612-05` | umbria | First | 是 | 是 | 是 | 是 | 0.9983 | ✅ | 120 | — |
| `LOT-ALBA-2612-02` | piedmont_alba | First | 否(COLD_CHAIN_OVER_TEMP) | 是 | 是 | 否 | 0.9999 | ❌ | 0 | REGION_NOT_NEIGHBOR；COMPLIANCE_BLOCKED:COLD_CHAIN_OVER_TEMP |
| `LOT-ALBA-2612-01` | piedmont_alba | Extra | 是 | 是 | 否 | 否 | 0.9997 | ❌ | 0 | GRADE_NOT_EXACT_ONE_LOWER；REGION_NOT_NEIGHBOR |
| `LOT-PERIGORD-2612-04` | perigord | First | 是 | 否 | 是 | 否 | 0.9772 | ❌ | 0 | CROSS_SPECIES；REGION_NOT_NEIGHBOR |
| `LOT-PERIGORD-2612-08` | perigord | Pieces | 否(SENSOR_TELEMETRY_MISSING) | 否 | 否 | 否 | 0.9762 | ❌ | 0 | CROSS_SPECIES；GRADE_NOT_EXACT_ONE_LOWER；REGION_NOT_NEIGHBOR；COMPLIANCE_BLOCKED:SENSOR_TELEMETRY_MISSING |
| `LOT-PERIGORD-2612-03` | perigord | Extra | 是 | 否 | 否 | 否 | 0.9731 | ❌ | 0 | CROSS_SPECIES；GRADE_NOT_EXACT_ONE_LOWER；REGION_NOT_NEIGHBOR |
| `LOT-YUNNAN-2612-07` | yunnan_chuxiong | Second | 是 | 否 | 否 | 否 | 0.9670 | ❌ | 0 | CROSS_SPECIES；GRADE_NOT_EXACT_ONE_LOWER；REGION_NOT_NEIGHBOR |
| `LOT-BURGUNDY-2612-06` | burgundy | First | 是 | 否 | 是 | 否 | 0.9640 | ❌ | 0 | CROSS_SPECIES；REGION_NOT_NEIGHBOR |

## 合规拦截记录

| 批次 | 菌种 | 产区 | 等级 | 主拦截状态 | 命中规则 | 曾为旧版替补 | 失效配额(g) |
|---|---|---|---|---|---|---|---:|
| `LOT-ALBA-2612-02` | tuber_magnatum | piedmont_alba | First | `COLD_CHAIN_OVER_TEMP` | COLD-CHAIN-THERMAL-LIMIT | 否 | 0 |
| `LOT-PERIGORD-2612-08` | tuber_melanosporum | perigord | Pieces | `SENSOR_TELEMETRY_MISSING` | COLD-SENSOR-TELEMETRY | 否 | 0 |

## 记账与幂等

- 本修订台账 slip 数量：4
  - `SLIP-PO-ALBA-EXTRA-600-V1-L001`
  - `SLIP-PO-ALBA-EXTRA-600-V1-L002`
  - `SLIP-PO-ALBA-EXTRA-600-V1-B-LOT-ALBA-2612-02`
  - `SLIP-PO-ALBA-EXTRA-600-V1-B-LOT-PERIGORD-2612-08`
- 生命周期事件：
  - `PURCHASE_ORDER_ISSUED` PO-ALBA-EXTRA-600-V1

> 守恒声明：分货克重合计 = 特级正批 + 替补；需求克重 = 实分合计 + 未补克重。同单同版重试返回同一 po_id 与同一分货结果，台账不追加重复 slip；策略换版后同单重试生成新修订，被禁批次替补配额失效并按新版重新分货。

