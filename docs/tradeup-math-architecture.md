# CS2 Trade-Up Forge · 数学模型与多层阶梯链规划架构

> 定位：本文件是项目的**按需披露长期参考**（由根目录 `AGENTS.md` 指向），记录经代码核实的精确汰换公式、算法红线、自动生成最优汰换阶梯链的设计蓝图，以及专家术语映射。

---

## 一、精确核心公式（对应代码单一事实源）

- 单层概率与校验：`src/cs2_tradeup/engine/contract.py`
- 归一化磨损与分档：`src/cs2_tradeup/engine/wear.py`
- 跨层传递与闭式反推：`src/cs2_tradeup/planner/wear_chain.py`
- 四维决策 DP 与跳层剪枝：`src/cs2_tradeup/planner/tree_dp.py`

### 1. 概率公式（精确有理数 `Fraction`）

设投入 $N$ 件同品质材料（普通/暗金非隐秘 $N=10$，隐秘升非凡 $N=5$），来源收藏品 $c$ 占 $k_c$ 件（$\sum_c k_c = N$），来源 $c$ 在目标品质与类别下的合法产物池大小为 $M_c$：

$$P(\text{产出 } o) = \sum_{c:\, o \in \mathcal{O}_c} \frac{k_c}{N} \cdot \frac{1}{M_c}$$

- 同一款刀/手套跨多个武器箱时（如 `M9 刺刀 | 表面淬火` 跨 11 箱），必须将各来源贡献相加。
- $D$ 层串联的原始到达概率为连乘，**严禁重归一化**：

$$P_{\text{reach}}(v_d) = \prod_{j=1}^{d} P(\text{分支 } b_j \mid v_{j-1})$$

- 期望补购成本与期望净回款均乘以 $P_{\text{reach}}(v_d)$；**峰值需备现金（`peak_cash_required`）绝不按到达概率打折**。

### 2. 磨损公式（无截断 `Decimal` / `Fraction`）

单件材料 $i$（原始磨损 $w_i$，涂装区间 $[\ell_i, u_i]$）先归一化：

$$z_i = \operatorname{clip}_{[0,1]}\!\left(\frac{w_i - \ell_i}{u_i - \ell_i}\right), \qquad \bar{z} = \frac{1}{N}\sum_{i=1}^{N} z_i$$

有涂装产物 $o$（涂装区间 $[\ell_o, u_o]$）的预测磨损与外观档（**左闭右开，严禁提前四舍五入**）：

$$w_o = \ell_o + \bar{z} \cdot (u_o - \ell_o)$$

| 外观 | 磨损区间 | 缩写 |
| --- | --- | --- |
| 崭新出厂 | `[0.00, 0.07)` | FN |
| 略有磨损 | `[0.07, 0.15)` | MW |
| 久经沙场 | `[0.15, 0.38)` | FT |
| 破损不堪 | `[0.38, 0.45)` | WW |
| 战痕累累 | `[0.45, 1.00]` | BS |

---

## 二、三个核心数学洞察

1. **跨层仿射不变性（中间区间约分）**：
   在精确有理数下，第 $k$ 层产物再归一化入第 $k+1$ 层时：
   $$z^{(k)}_{\text{carried}} = \frac{(\ell_k + \bar{z}^{(k-1)}(u_k - \ell_k)) - \ell_k}{u_k - \ell_k} = \bar{z}^{(k-1)}$$
   因此任意 $D$ 层链的终态 $\bar{z}^{(D)}$ 是所有外购件归一化磨损 $z_{d,i}$ 的精确线性加权和；底层单件权重按 $\frac{c}{N}$ 逐层衰减。
2. **唯一非线性源 = 外观分界阶梯 $\theta \in \{0.07, 0.15, 0.38, 0.45\}$**：
   一旦目标产物外观档固定，需求即退化为线性不等式 $\bar{z} < \tau^* = \frac{\theta - \ell_o}{u_o - \ell_o}$。无需枚举连续磨损，只需在有限临界断点上分段求解。
3. **材料性价比度量**：
   同收藏品下，低磨主料按「压低单位归一化磨损的边际成本 $\frac{\Delta\text{price}}{\Delta z}$」筛选；高磨廉价材料充当垫子。

---

## 三、三条算法红线（严禁回退）

1. **禁用外观档最低挂单价粗略替代中间产物复用价值**：继续汰换/替代价值必须绑定该产物的精确产出磨损与下游具体需求。
2. **严禁向下一层传递区间中点或提前截断磨损**：跨层传递必须使用 `Fraction` / 精确 `Decimal` 原值。
3. **严禁重归一化分支到达概率，且严禁混淆期望支出与峰值准备现金**：期望补购费乘 $P_{\text{reach}}$，峰值备金按最坏可达分支全额单列。

---

## 四、最优汰换阶梯链（`L1 → L2 → L3`）自动生成蓝图

目标问题定义：带有精确仿射状态转移（磨损）的**随机多阶段生产与最优停时规划**。

1. **阈值断点切分（Threshold Partitioning）**：
   收集目标池所有产物落在 $(\ell_o, u_o)$ 内的外观分界 $\theta$，映射为 $\bar{z}$ 关键断点 $0 = \tau_0 < \tau_1 < \dots < \tau_m = 1$；每段内外观与单价恒定，转为纯成本最小化。
2. **成本-归一化磨损帕累托前沿（Pareto Frontier）**：
   对每个 `(收藏品, 品质, 类别)` 过滤被支配挂单（又贵又高磨），仅保留下凸包络。将底层合成方案作为虚拟候选 `(成本=合成总成本, z=平均归一化磨损, 冷却=+7d)` 与市场直购单件同台比较，自然导出 **Buy-vs-Craft（`SKIP_BUY`）跳层剪枝**。
3. **逆向闭式反推（Target-Driven）**：
   给定顶层目标阈值 $\tau_D$，沿 $\tau_{d-1} = \frac{N_d \tau_d - \sum z_{\text{other}}}{c_d}$ 逐层反推每层每槽位的允许磨损上限，直连工作台 `L1 → L2 → L3`。
4. **贝尔曼四维决策与停时风控**：
   通过 `tree_dp.py` 对每个随机分支比较 `SELL / SUBSTITUTE / CRAFT / HOLD`，同时输出 `expected_net_profit`、`peak_cash_required`、`breakeven_probability` 与目标价格最大可承受回撤百分比。

---

## 五、实盘工程边界与风险（易忽略）

1. **IEEE-754 Float32 舍入误差**：CS2 实盘磨损为 32 位浮点数；反推临界值距离边界 $< 10^{-7}$ 时，实盘选单需留至少 `1e-5` 安全垫防翻档。
2. **方差与流动性陷阱**：高倍率低保本率跨多池配方即便期望为正也不宜盲目排第一；必须结合 `buy_order_count`（求购深度）、即时秒退折价与峰值资金占用筛选。
3. **平台与数据源事实约束**：
   - 仅接入 **BUFF / UU / C5 / ECO** 四平台（**暂不接入 Steam、IGXE**）。
   - CSQAQ `api-187131776` 批量接口仅返回 `BUFF + UU`；`C5 / ECO` 需走单款 `api-187131780`（~1.05s/次）按需补拉，严禁虚标全站分钟级覆盖。
   - CSQAQ 不返回「最新成交记录日期」字段，仅提供 `updated_at`、`turnover_number`、`statistic`（存世量）。
   - 严守 27 款仅 BUFF 号单款隔离与 `uu_goods="0"` 跳过规则。
4. **大盘指数使用边界**：CSQAQ `饰品指数`（`api-187131779`）不乘入单次配方 EV，仅作为 7 天冷却期内仓位与回撤警戒的风向标。

---

## 六、专家术语对照表（Reframe Glossary）

| 术语 | 在本项目中的含义 | 参考 |
| --- | --- | --- |
| **And–or tree（与/或树）** | 凑齐 10/5 件投入材料为 AND 节点，随机开奖分支为 OR 节点。 | [Wikipedia](https://en.wikipedia.org/wiki/And%E2%80%93or_tree) |
| **Bellman equation（贝尔曼方程）** | `max(SELL, SUBSTITUTE, CRAFT, HOLD)` 有限步回溯决策。 | [Wikipedia](https://en.wikipedia.org/wiki/Bellman_equation) |
| **Stochastic dynamic programming** | 以 `(dict_key, exact_wear, depth)` 记忆化的多阶段随机规划。 | [Wikipedia](https://en.wikipedia.org/wiki/Stochastic_dynamic_programming) |
| **Affine transformation（仿射变换）** | 磨损归一化与还原的线性缩放平移，跨层复合可闭式反推。 | [Wikipedia](https://en.wikipedia.org/wiki/Affine_transformation) |
| **Piecewise linear / step function** | 4 个外观分界处发生的价格阶梯跳变。 | [Wikipedia](https://en.wikipedia.org/wiki/Piecewise_linear_function) |
| **Bill of materials（BOM / Make-or-buy）** | 多层配方即 BOM，决定每层自制（CRAFT）还是直购（SKIP_BUY）。 | [Wikipedia](https://en.wikipedia.org/wiki/Bill_of_materials) |
| **Blending problem（配料混合）** | 固定件数 + 平均归一化磨损上限约束下的最低成本选材。 | [Wikipedia](https://en.wikipedia.org/wiki/Coal_blending) |
| **Multiple-choice knapsack** | 从各平台互斥挂单组里挑选最优精确磨损单件组合。 | [Wikipedia](https://en.wikipedia.org/wiki/List_of_knapsack_problems) |
| **Shadow price（影子价格）** | 自有库存替代价值与单件挂单的最高可接受采购价（Max Bid）。 | [Wikipedia](https://en.wikipedia.org/wiki/Shadow_price) |
| **Optimal stopping（最优停时）** | 权衡立刻卖出落袋与承受 7 天冷却继续持有/合成的临界点。 | [Wikipedia](https://en.wikipedia.org/wiki/Optimal_stopping) |
| **Value at risk（下行风险）** | 与期望收益隔离展示的峰值现金与最大可承受回撤。 | [Wikipedia](https://en.wikipedia.org/wiki/Value_at_risk) |
