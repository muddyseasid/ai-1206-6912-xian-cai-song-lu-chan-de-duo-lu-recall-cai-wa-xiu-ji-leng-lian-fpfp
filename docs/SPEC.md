# truffle_fresh_recall 规格与数据契约文档

## 1. 核心数据契约与字段定义

### 1.1 请求解析输出（`ParsedTruffleIntent`）
| 字段 | 类型 | 单位/取值域 | 缺省兜底 | 说明 |
|---|---|---|---|---|
| `raw_query` | `str` | UTF-8 文本 | 必填 | 主厨原始输入字符串 |
| `normalized_query` | `str` | NFKC 规范化 | `""` | 剔除零宽字符并统一全半角后的规范查询串 |
| `token_spans` | `tuple[TruffleTokenSpan, ...]` | `[char_start, char_end)` | `()` | 原文字符与 UTF-8 字节区间精确映射 |
| `species_code` | `str` | `tuber_magnatum` / `tuber_melanosporum` / `tuber_uncinatum` / `tuber_aestivum` / `tuber_indicum` / `any` | `any` | 规范松露菌种编码 |
| `origin_regions` | `tuple[str, ...]` | `piedmont_alba` / `perigord` / `umbria` / `burgundy` / `yunnan_chuxiong` 等 | `()` | 目标产区集合 |
| `requested_grams` | `int` | `> 0` 整数克 | `250` | 换算统一后的采购克重（支持 `kg`/`oz`/`lb`/`g`） |
| `grade_tier` | `str` | `Extra` / `First` / `Second` / `Pieces` | `First` | 目标分级 |
| `max_temp_c` | `float` | `(-2.0, 10.0]` ℃ | `4.0` | 允许最高冷链温度阈值 |
| `order_utc` | `str` | ISO-8601 UTC | 系统当前 UTC | 采挖/下单基准时刻 |

### 1.2 多路召回融合公式（`forage_multi_hit`）
- **通道 1（产地与风土词项 BM25）**：
  $$\text{BM25}(q, d) = \sum_{t \in q} \text{IDF}(t) \cdot \frac{f(t, d) \cdot (k_1 + 1)}{f(t, d) + k_1 \cdot \left(1 - b + b \cdot \frac{|d|}{\text{avgdl}}\right)}, \quad k_1 = 1.5,\; b = 0.75$$
- **通道 2（8 维鲜度香气余弦相似度）**：
  $$\text{Cos}(v_q, v_d) = \frac{v_q \cdot v_d}{\max(\|v_q\|_2 \cdot \|v_d\|_2, \varepsilon)}, \quad \varepsilon = 10^{-12}$$
- **通道 3（主厨复购协同信号）**：基于历史主厨-产区/采挖人共现强度做平滑得分归一化。
- **多路融合（RRF，默认 $k_{\text{rrf}} = 60$）**：
  $$\text{RRF}(d) = \sum_{c \in \{\text{bm25}, \text{aroma}, \text{cf}\}} \frac{w_c}{k_{\text{rrf}} + \text{rank}_c(d)}$$
  仅按通道内有效排名融合，任一通道原始分整体乘以任意正数常数不改变最终排序。

### 1.3 合规门禁优先级与半开区间约定（`closed_season_gate`）
- 休季时间窗严格采用左闭右开半开区间：$[\text{ban\_start\_utc}, \text{ban\_end\_utc})$，即 `ban_start <= ts < ban_end` 判定为处于休季内。
- 规则仲裁固定优先级：
  1. `CLOSED_SEASON_BAN`（优先级 `100`）：产区与菌种落入生效休季区间；
  2. `COLD_CHAIN_OVER_TEMP`（优先级 `80`）：冷链实测温度严格大于 `max_cold_temp_c`（默认 `4.0℃`）；
  3. `SENSOR_TELEMETRY_MISSING`（优先级 `60`）：冷链探头缺失或温度为非有限数值（`NaN`/`Inf`/`None`）；
  4. `PASS_DIRECT_FORAGE`（优先级 `0`）：合规直采放行。

### 1.4 IPS 去偏与数值稳定打分（`aroma_ips_ranker`）
- 逆倾向权重：$w_{\text{ips}}(p) = \frac{1}{\max(p_{\text{propensity}}, p_{\min})}$，上限截断为 `cap_weight`（默认 `10.0`），避免极小倾向引发方差爆炸。
- 极端 Logit 稳定校准：
  $$\text{LogSumExp}(x) = m + \log \sum_i \exp(x_i - m), \quad m = \max_i x_i$$
  $$\text{Softmax}_i(x) = \frac{\exp(x_i - m)}{\sum_j \exp(x_j - m)}$$
  相对高精度 `Decimal` 参考值最大绝对误差严格满足 `< 1e-6`。
- 批不变性：单条打分（`batch=1`）与多条混合填充拼批（`batch>=2`）对同一候选输出差异 `< 1e-9`。

### 1.5 最大余额法配额守恒（`lot_quota_divider`）
- 全过程使用 `decimal.Decimal` 计算各合格批次理论配额 $q_i = Q_{\text{eff}} \cdot \frac{s_i}{\sum_j s_j}$，受单批库存上限 $c_i$ 约束。
- 对超上限批次锁定 $a_i = c_i$ 后，将剩余配额按最大余额法（整数下取整 + 小数余数降序逐单位分配，同余数按 `(-priority_rank, lot_id)` 确定性打破平局）分配至未达上限的批次。
- 不变量断言：$\sum_i a_i = \min(Q_{\text{req}}, \sum_i c_i)$，且 $0 \le a_i \le c_i$。

### 1.6 采买单两级分货与分级替补决策（`purchase_order`）
- **入口**：`TruffleRecallCoordinator.issue_purchase_order(payload, lots_override=None)`（CLI `purchase` 子命令、`POST /api/purchase/order` 同源）。该入口复用 `_prepare_pipeline`（词法解析 → 三路召回 → 门禁仲裁 → IPS 排名）与 `LotQuotaDividerService`，不另建检索/合规链路。
- **等级阶梯**：`Extra=4 > First=3 > Second=2 > Pieces=1`；题面「低一级」硬约束为候选等级秩恰为 `target_rank - grade_step_down`（默认步长 1）。
- **第一级（指定正批）**：仅取「菌种 `species_code` 相等（`any` 除外）且 `grade_tier` 恰等于目标等级、当前策略门禁放行」的批次，按 IPS `calibrated_prob` 权重走 §1.5 最大余额法分配 `requested_grams`；设 `primary_grams` 为其实分合计，缺口 `gap = max(0, requested - primary_grams)`。
- **跨品种禁分货**：不同 `species` 的批次（如订 `tuber_magnatum` 特级白松露时的 `tuber_melanosporum`/`tuber_uncinatum`/`tuber_indicum`）在任何阶段都不得进入采买单行或释放台账，无论其库存/香气多优。
- **特级足量**：`gap == 0` 时决策码 `PRIMARY_SUFFICIENT`，只分特级，不评估替补，`unsubstituted_grams=0`。
- **第二级（替补资格硬过滤）**：仅当 `gap > 0` 且 `SubstitutionPolicy.enabled` 时评估；候选必须同时满足：同菌种、等级恰低一级、位于目标产区锚点（请求 `origin_regions`，缺省取正批产区）的 `neighbor_regions` 邻区映射（或请求显式 `explicit_allowed_regions`）、门禁 `PASS`、香气余弦 $\cos(v_{\text{lot}}, v_{\text{dish}}) \ge \text{min\_aroma\_cosine}$（默认 0.90）且库存 > 0。任一不满足即写入候选轨迹的 `exclusion_reasons`（`CROSS_SPECIES` / `GRADE_NOT_EXACT_ONE_LOWER` / `REGION_NOT_NEIGHBOR` / `COMPLIANCE_BLOCKED:<code>` / `AROMA_SIMILARITY_BELOW_FLOOR` 等）。
- **系统何时替补（风险权衡）**：令 `delay_pressure = gap / requested`（缺货耽误上菜的风险比例），`aroma_drift = 1 - best_cosine`（最佳合格候选相对菜品香气剖面的漂移），净收益
  $$\text{net\_benefit} = w_{\text{delay}}\cdot\text{delay\_pressure} - w_{\text{aroma}}\cdot\text{aroma\_drift}$$
  当存在合格候选且 `net_benefit >= decision_margin`（默认 0）时决策 `SUBSTITUTION_APPLIED`/`SUBSTITUTION_PARTIAL` 并启用替补；否则分别落 `NO_ELIGIBLE_SUBSTITUTE`（无通过硬过滤候选）或 `AROMA_RISK_DOMINATES`（香气改变代价高于延误代价），缺口全部计入 `unsubstituted_grams`。阈值与邻区映射可由策略载荷 `purchase_substitution` 与请求 `substitution_policy` 分层覆盖（默认值 ← 策略版 ← 单次请求）。
- **补多少**：替补目标 `sub_target = min(gap, floor(requested * max_substitution_ratio))`（默认比例 1.0），在合格替补桶间以香气余弦为权重、按候选排序定 `priority_rank`，再次调用最大余额法并受单批库存上限约束；`substituted_grams` 为替补实分，`unsubstituted_grams = requested - primary_grams - substituted_grams`，恒非负且满足克重守恒。
- **采买单文档**（`PurchaseOrderDocument`，JSON 原生 dict 输出）必须包含：`po_id/order_id/revision_no/policy_version/config_hash`、目标菌种/等级/产区、`requested_grams/primary_grams/substituted_grams/allocated_grams/unsubstituted_grams`、逐行 `lines`（角色 `PRIMARY_EXACT_GRADE`/`SUBSTITUTE_NEIGHBOR_LOWER_GRADE`、克重、盒数、香气余弦、中文 `reason_text` 替补理由）、`substitution` 决策块（决策码、风险量化、参数快照、全部候选轨迹与排除原因、中文决策陈述）、`blocked_lots` 拦截记录，以及 Markdown 渲染器 `render_purchase_order_markdown`（含「替补理由」与「未补克重」专章）。
- **版本绑定与幂等**：采买单修订持久化于 SQLite 表 `purchase_orders`，唯一键 `(order_id, config_hash)`；`purchase_order_events` 记录 `PURCHASE_ORDER_ISSUED/REUSED/SUPERSEDED` 与 `SUBSTITUTE_QUOTA_INVALIDATED`。同 `order_id` + 同生效策略 `config_hash` 的重试直接返回原文档（`reused=true`），不新增任何 `dispatch_slips`（释放 slip 使用确定性 ID `SLIP-<po_id>-L<line_no>`、拦截 slip `SLIP-<po_id>-B<lot_id>` 并做存在性去重）。策略发布/回滚产生新 `config_hash` 后，同单重试生成 `revision_no+1` 的新修订（`po_id=<order_id>-V<version>`），旧修订置 `SUPERSEDED`；若上一修订的某替补批次在新版门禁中被拦截（典型为新增 `CLOSED_SEASON_BAN`），其旧替补克重汇总为 `invalidated_substitute_grams`/`invalidated_lot_ids` 并落 `SUBSTITUTE_QUOTA_INVALIDATED` 事件，新单按新版规则重新分货。
- **记账口径**：每个新修订对每条正分货行记一条 `RELEASE`（原因码 `PURCHASE_PRIMARY_EXACT_GRADE` 或 `PURCHASE_SUBSTITUTE_NEIGHBOR_LOWER_GRADE`，payload 含 `po_id/line_role/aroma_cosine/reason_text`），对批次池每个拦截批次记一条 `INTERCEPT`；全部 slip 仍进入既有 SHA-256 哈希链，`verify_chain()` 必须保持有效。

## 2. 退化样本与错误码表
| 状态/错误码 | 触发条件 | 处理语义 |
|---|---|---|
| `CLOSED_SEASON_BAN` | 下单/采挖时刻落入产区休季 `[start, end)` | 直接拦截禁售并写入台账，禁止进入可配额批池 |
| `COLD_CHAIN_OVER_TEMP` | 冷链实测温度 `> 4.0℃`（或策略设定上限） | 判定冷链超温变质禁售并拦截 |
| `SENSOR_TELEMETRY_MISSING` | 冷链温度字段缺失、空值或非有限数 | 拦截并提示补传冷链探头记录 |
| `STALE_POLICY_VERSION` | 策略提交的 `expected_version != active_version` | SQLite 事务回滚，HTTP 返回 `409 Conflict` |
| `EMPTY_PREDICTIONS` | 离线评测某查询推荐结果为空列表 | 指标安全返回 `0.0`，计入空预测桶 |
| `EMPTY_RELEVANT_SET` | 离线评测某查询真实正样本集合为空 | 跳过除零风险，返回 `0.0` 并标记状态码 |
| `ALL_NEGATIVE_BUCKET` | 候选池全部为负样本或无正例命中 | 区分无正例情况，避免虚高指标误导 |
| `NO_BANNED_LOTS` | 离线评测样本集不含需拦截的休季/超温批次 | 拦截率标为 `0.0` 并附带 `NO_BANNED_LOTS` 状态码 |
| `PRIMARY_SUFFICIENT` | 特级（指定等级）同菌种合规现货 ≥ 需求 | 只分特级正批，不启用替补，`unsubstituted_grams=0` |
| `SUBSTITUTION_APPLIED` | 特级缺口经风险权衡后由合格邻区低一级白松露全额补足 | 采买单逐行写明替补理由与香气/风险量化，未补克重 0 |
| `SUBSTITUTION_PARTIAL` | 已启用替补但受候选库存/比例上限限制未能补足缺口 | 写明实际替补克重与剩余 `unsubstituted_grams` |
| `NO_ELIGIBLE_SUBSTITUTE` | 缺口存在但无同时满足同菌种/低一级/邻区/合规/香气下限的候选 | 不替补，缺口全部计为未补克重并附候选排除轨迹 |
| `AROMA_RISK_DOMINATES` | 净收益 `delay_pressure·w_delay - aroma_drift·w_aroma < margin` | 系统判定香气改变代价高于延误代价，主动不替补并写明权衡数值 |
| `SUBSTITUTION_DISABLED` | 请求或策略显式关闭替补 | 仅出特级正批，缺口计未补克重 |
| `SUBSTITUTE_QUOTA_INVALIDATED` | 换版后上一修订的替补批次被新禁采/合规规则拦截 | 旧替补配额作废并写审计事件；同单重试按新版生成新修订 |
| `PURCHASE_ORDER_REUSED` | 同 `order_id` + 同 `config_hash` 重试 | 返回原分货文档，`reused=true`，不追加台账 slip |
