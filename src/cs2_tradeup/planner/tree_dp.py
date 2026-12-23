"""中间产物四维价值评估（卖/替代/汰换/持）、动态规划、Buy-vs-Craft 跳层剪枝与峰值现金隔离模块。"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from fractions import Fraction
from typing import Optional

from cs2_tradeup.domain import Exterior, Platform
from cs2_tradeup.engine.wear import classify_exterior_decimal


class NodeAction(str, Enum):
    """汰换树节点可执行动作。"""

    SELL = "SELL"  # 直接在最优净到手平台卖出
    SUBSTITUTE = "SUBSTITUTE"  # 留作其他已规划配方材料，按替代价值核销
    CRAFT = "CRAFT"  # 补购配料继续投入下一层汰换
    HOLD = "HOLD"  # 承担冷却与资金时间折现持有等待
    SKIP_BUY = "SKIP_BUY"  # 跳层剪枝：跳过本层底层合成，直接跨平台外购中间产物进入下一层


def _frac_to_decimal(f: Fraction) -> Decimal:
    return Decimal(f.numerator) / Decimal(f.denominator)


@dataclass(frozen=True)
class HoldValuationSpec:
    """持有价值折现参数。"""

    expected_future_sell_value: Decimal
    hold_days: int
    daily_discount_rate: Decimal = Decimal("0.001")  # 日资金机会成本（默认 0.1%/天）

    def discounted_value(self) -> Decimal:
        if self.hold_days <= 0:
            return self.expected_future_sell_value
        factor = (Decimal("1") + self.daily_discount_rate) ** self.hold_days
        return (self.expected_future_sell_value / factor).quantize(Decimal("0.0001"))


@dataclass(frozen=True)
class CraftStageSpec:
    """一次汰换合成步骤的定义（用于构建任意 D 层分支树）。

    严守红线 #1/#2：每个子分支 OutcomeBranchSpec 必须携带精确产出磨损 exact_wear，
    下游价值与继续汰换均严格绑定该精确磨损原值。
    """

    stage_id: str
    input_cash_cost: Decimal  # 本层需实际掏出的补购现金（库存核销部分为 0）
    input_total_cost: Decimal  # 本层总经济成本（含库存替代价值 + 外购现金）
    outcomes: tuple[OutcomeBranchSpec, ...]
    cooldown_days: int = 7  # 合成产物交易冷却天数（CS2 标准 7 天）
    unlock_wait_days: int = 0  # 投入材料解锁/凑单等待天数
    notes: str = ""


@dataclass(frozen=True)
class OutcomeBranchSpec:
    """某次合成步骤的一个随机分支产物规格。"""

    branch_id: str
    dict_key: str
    label: str
    exact_wear: Decimal  # 精确产出磨损（红线 #2：不可替换为区间中点）
    branch_probability: Fraction  # 本层内条件概率（所有兄弟分支之和严格为 1）
    sell_value: Optional[Decimal] = None  # 四维 #1：基于精确磨损的最优净到手卖出回款
    sell_platform: Optional[Platform] = None
    substitute_value: Optional[Decimal] = None  # 四维 #2：留作其他配方材料的精确磨损替代价值
    hold_spec: Optional[HoldValuationSpec] = None  # 四维 #4：持有折现估值规格
    next_craft_stage: Optional[CraftStageSpec] = None  # 四维 #3：继续汰换进入下一层
    direct_market_buy_cost: Optional[Decimal] = None  # 跳层外购参考价（跨平台直接买同磨损该单件落地价）
    direct_market_buy_platform: Optional[Platform] = None
    estimated_exit_days: int = 2  # 卖出预计变现天数（低流动性产物可设为 10~30 天）


@dataclass(frozen=True)
class TreeNodeDecision:
    """汰换树单个节点的四维价值评估与最优动作决策结果。"""

    node_id: str
    parent_node_id: Optional[str]
    depth: int
    dict_key: str
    label: str
    exact_wear: Optional[Decimal]
    exterior: Optional[Exterior]
    reach_probability: Fraction  # 原始累计到达概率（红线 #3：严禁重归一化）
    sell_value: Optional[Decimal]
    substitute_value: Optional[Decimal]
    craft_value: Optional[Decimal]  # 下一层净期望价值（已扣本节点补购总成本）
    hold_value: Optional[Decimal]
    chosen_action: NodeAction
    chosen_value: Decimal  # 在本节点条件下的最优期望净值
    node_cash_outlay: Decimal  # 若本节点发生采购/补购，实际单次需掏出的现金
    node_peak_cash: Decimal  # 从本节点出发沿最坏现金分支所需的峰值现金
    expected_branch_cost_contribution: Decimal  # reach_prob * 本节点新增总成本
    expected_branch_payout_contribution: Decimal  # reach_prob * 终态回款（仅叶节点非 0）
    sell_platform: Optional[Platform] = None
    estimated_exit_days: int = 0
    cooldown_days: int = 0
    reason: str = ""


@dataclass(frozen=True)
class SkipLayerAlternative:
    """Buy-vs-Craft 跳层剪枝评估结果。"""

    target_branch_id: str
    target_label: str
    direct_buy_cost: Decimal
    direct_buy_platform: Optional[Platform]
    downstream_expected_payout: Decimal
    downstream_topup_cost: Decimal
    skip_total_cost: Decimal
    skip_expected_profit: Decimal
    skip_peak_cash: Decimal
    beats_crafting_root: bool


@dataclass(frozen=True)
class TradeUpTreePlan:
    """多层汰换树全局规划完整输出（严格分离期望支出与峰值需备现金）。"""

    plan_id: str
    direction: str  # "backward" | "forward" | "direct"
    skipped_lower_layer: bool
    skip_alternative: Optional[SkipLayerAlternative]
    expected_total_cost: Decimal  # 含按原始到达概率加权的各层补购期望成本
    expected_cash_cost: Decimal  # 按原始到达概率加权的期望现金流出
    expected_net_payout: Decimal  # 按原始到达概率加权的期望净回款
    expected_net_profit: Decimal  # expected_net_payout - expected_total_cost
    peak_cash_required: Decimal  # 峰值需准备现金（红线 #3：绝不按到达概率打折！）
    expected_topup_cost: Decimal  # 第 2 层及以后按到达概率加权的期望补购成本
    peak_topup_cash: Decimal  # 第 2 层及以后最坏分支需准备的峰值补购现金
    nodes: tuple[TreeNodeDecision, ...]
    memo_hits: int = 0
    warnings: tuple[str, ...] = ()


def evaluate_multistage_tree(
    root_stage: CraftStageSpec,
    plan_id: str = "plan-1",
    direction: str = "direct",
    allow_skip_layer: bool = True,
    memo: Optional[dict[tuple[str, str, int], tuple[NodeAction, Decimal, Decimal]]] = None,
) -> TradeUpTreePlan:
    """对多层汰换树执行四维价值 DP 评估、Buy-vs-Craft 跳层剪枝与到达概率/峰值现金隔离核算。"""
    prob_sum = sum((b.branch_probability for b in root_stage.outcomes), Fraction(0, 1))
    if prob_sum != Fraction(1, 1):
        raise ValueError(f"根层分支概率之和必须严格等于 1，当前为 {prob_sum}")

    dp_memo = memo if memo is not None else {}
    memo_hits = 0
    nodes: list[TreeNodeDecision] = []
    warnings: list[str] = []

    def _eval_branch(
        branch: OutcomeBranchSpec,
        parent_id: str,
        depth: int,
        parent_reach: Fraction,
    ) -> tuple[Decimal, Decimal, Decimal, Decimal, Decimal, Decimal]:
        """返回 (node_best_value, exp_add_cost, exp_add_cash, exp_payout, peak_cash_from_here, exp_topup_cost)。"""
        nonlocal memo_hits
        reach_prob = parent_reach * branch.branch_probability
        reach_dec = _frac_to_decimal(reach_prob)
        ext = classify_exterior_decimal(branch.exact_wear)
        node_id = f"{parent_id}/{branch.branch_id}"

        sell_val = branch.sell_value
        sub_val = branch.substitute_value
        hold_val = branch.hold_spec.discounted_value() if branch.hold_spec is not None else None

        craft_val: Optional[Decimal] = None
        craft_child_nodes: list[TreeNodeDecision] = []
        craft_exp_add_cost = Decimal("0")
        craft_exp_add_cash = Decimal("0")
        craft_exp_payout = Decimal("0")
        craft_peak_cash = Decimal("0")
        craft_exp_topup = Decimal("0")

        if branch.next_craft_stage is not None:
            nxt = branch.next_craft_stage
            nxt_prob_sum = sum((cb.branch_probability for cb in nxt.outcomes), Fraction(0, 1))
            if nxt_prob_sum != Fraction(1, 1):
                raise ValueError(f"子层 {nxt.stage_id} 分支概率之和必须为 1，当前为 {nxt_prob_sum}")

            # 评估下一层条件期望产出（在到达本节点条件下）
            cond_child_val = Decimal("0")
            max_child_peak = Decimal("0")
            sub_exp_cost = reach_dec * nxt.input_total_cost
            sub_exp_cash = reach_dec * nxt.input_cash_cost
            sub_exp_topup = reach_dec * nxt.input_total_cost
            sub_exp_payout = Decimal("0")

            # 暂存子节点列表，若最终选 CRAFT 才挂入全局 nodes
            before_len = len(nodes)
            for child_b in nxt.outcomes:
                c_val, c_cost, c_cash, c_pay, c_peak, c_top = _eval_branch(
                    branch=child_b,
                    parent_id=node_id,
                    depth=depth + 1,
                    parent_reach=reach_prob,
                )
                cond_child_val += _frac_to_decimal(child_b.branch_probability) * c_val
                sub_exp_cost += c_cost
                sub_exp_cash += c_cash
                sub_exp_payout += c_pay
                sub_exp_topup += c_top
                if c_peak > max_child_peak:
                    max_child_peak = c_peak

            craft_child_nodes = nodes[before_len:]
            del nodes[before_len:]

            # 本节点继续汰换的条件净值 = 下一层条件期望产出 - 下一层补购成本
            craft_val = cond_child_val - nxt.input_total_cost
            craft_exp_add_cost = sub_exp_cost
            craft_exp_add_cash = sub_exp_cash
            craft_exp_payout = sub_exp_payout
            craft_exp_topup = sub_exp_topup
            # 红线 #3：峰值需备现金 = 本节点补购现金 + 子分支最坏峰值现金（不乘 reach_prob！）
            craft_peak_cash = nxt.input_cash_cost + max_child_peak

        # 比较四维价值：SELL / SUBSTITUTE / CRAFT / HOLD
        candidates: list[tuple[NodeAction, Decimal]] = []
        if sell_val is not None:
            candidates.append((NodeAction.SELL, sell_val))
        if sub_val is not None:
            candidates.append((NodeAction.SUBSTITUTE, sub_val))
        if craft_val is not None:
            candidates.append((NodeAction.CRAFT, craft_val))
        if hold_val is not None:
            candidates.append((NodeAction.HOLD, hold_val))

        if not candidates:
            chosen_action = NodeAction.HOLD
            chosen_val = Decimal("0")
            warnings.append(f"节点 {node_id} 缺少任何可用四维报价，暂记价值 0")
        else:
            # 按价值降序；价值相同时优先 SELL > SUBSTITUTE > CRAFT > HOLD（减少资金占用风险）
            tie_order = {
                NodeAction.SELL: 0,
                NodeAction.SUBSTITUTE: 1,
                NodeAction.CRAFT: 2,
                NodeAction.HOLD: 3,
            }
            candidates.sort(key=lambda item: (-item[1], tie_order[item[0]]))
            chosen_action, chosen_val = candidates[0]

        memo_key = (branch.dict_key, str(branch.exact_wear), depth)
        if memo_key in dp_memo:
            memo_hits += 1
        dp_memo[memo_key] = (chosen_action, chosen_val, craft_peak_cash if chosen_action == NodeAction.CRAFT else Decimal("0"))

        if chosen_action == NodeAction.CRAFT and branch.next_craft_stage is not None:
            node_cash = branch.next_craft_stage.input_cash_cost
            node_decision = TreeNodeDecision(
                node_id=node_id,
                parent_node_id=parent_id,
                depth=depth,
                dict_key=branch.dict_key,
                label=branch.label,
                exact_wear=branch.exact_wear,
                exterior=ext,
                reach_probability=reach_prob,
                sell_value=sell_val,
                substitute_value=sub_val,
                craft_value=craft_val,
                hold_value=hold_val,
                chosen_action=chosen_action,
                chosen_value=chosen_val,
                node_cash_outlay=node_cash,
                node_peak_cash=craft_peak_cash,
                expected_branch_cost_contribution=reach_dec * branch.next_craft_stage.input_total_cost,
                expected_branch_payout_contribution=Decimal("0"),
                sell_platform=branch.sell_platform,
                estimated_exit_days=0,
                cooldown_days=branch.next_craft_stage.cooldown_days,
                reason=f"继续汰换净值 ¥{craft_val:.2f} 优于直接卖出",
            )
            nodes.append(node_decision)
            nodes.extend(craft_child_nodes)
            return (
                chosen_val,
                craft_exp_add_cost,
                craft_exp_add_cash,
                craft_exp_payout,
                craft_peak_cash,
                craft_exp_topup,
            )

        # 终态叶节点（SELL / SUBSTITUTE / HOLD）：按原始到达概率计入全局期望净回款
        leaf_payout = reach_dec * chosen_val
        action_desc = {
            NodeAction.SELL: f"在最优平台直接卖出净到手 ¥{chosen_val:.2f}",
            NodeAction.SUBSTITUTE: f"留作其他配方材料核销，替代价值 ¥{chosen_val:.2f}",
            NodeAction.HOLD: f"持有等待折现预期价值 ¥{chosen_val:.2f}",
        }.get(chosen_action, "")
        nodes.append(
            TreeNodeDecision(
                node_id=node_id,
                parent_node_id=parent_id,
                depth=depth,
                dict_key=branch.dict_key,
                label=branch.label,
                exact_wear=branch.exact_wear,
                exterior=ext,
                reach_probability=reach_prob,
                sell_value=sell_val,
                substitute_value=sub_val,
                craft_value=craft_val,
                hold_value=hold_val,
                chosen_action=chosen_action,
                chosen_value=chosen_val,
                node_cash_outlay=Decimal("0"),
                node_peak_cash=Decimal("0"),
                expected_branch_cost_contribution=Decimal("0"),
                expected_branch_payout_contribution=leaf_payout,
                sell_platform=branch.sell_platform if chosen_action == NodeAction.SELL else None,
                estimated_exit_days=branch.estimated_exit_days if chosen_action == NodeAction.SELL else (
                    branch.hold_spec.hold_days if (chosen_action == NodeAction.HOLD and branch.hold_spec) else 0
                ),
                cooldown_days=0,
                reason=action_desc,
            )
        )
        return chosen_val, Decimal("0"), Decimal("0"), leaf_payout, Decimal("0"), Decimal("0")

    # 1. 评估根层合成完整树
    root_id = root_stage.stage_id
    exp_total_cost = root_stage.input_total_cost
    exp_cash_cost = root_stage.input_cash_cost
    exp_net_payout = Decimal("0")
    exp_topup_cost = Decimal("0")
    max_branch_peak_cash = Decimal("0")

    for branch in root_stage.outcomes:
        _, b_cost, b_cash, b_pay, b_peak, b_top = _eval_branch(
            branch=branch,
            parent_id=root_id,
            depth=1,
            parent_reach=Fraction(1, 1),
        )
        exp_total_cost += b_cost
        exp_cash_cost += b_cash
        exp_net_payout += b_pay
        exp_topup_cost += b_top
        if b_peak > max_branch_peak_cash:
            max_branch_peak_cash = b_peak

    peak_cash_required = root_stage.input_cash_cost + max_branch_peak_cash
    exp_net_profit = exp_net_payout - exp_total_cost

    root_node = TreeNodeDecision(
        node_id=root_id,
        parent_node_id=None,
        depth=0,
        dict_key=root_stage.stage_id,
        label=root_stage.notes or f"第 1 层合成 ({root_stage.stage_id})",
        exact_wear=None,
        exterior=None,
        reach_probability=Fraction(1, 1),
        sell_value=None,
        substitute_value=None,
        craft_value=exp_net_profit,
        hold_value=None,
        chosen_action=NodeAction.CRAFT,
        chosen_value=exp_net_profit,
        node_cash_outlay=root_stage.input_cash_cost,
        node_peak_cash=peak_cash_required,
        expected_branch_cost_contribution=root_stage.input_total_cost,
        expected_branch_payout_contribution=Decimal("0"),
        cooldown_days=root_stage.cooldown_days,
        reason=f"根层合成期望净利 ¥{exp_net_profit:.2f}，峰值需备现金 ¥{peak_cash_required:.2f}",
    )
    all_nodes = [root_node, *nodes]

    # 2. Buy-vs-Craft 跳层剪枝检查：
    # 若某个可继续汰换的中间产物在市场直接外购并直接进入下一层，其期望净利严格高于从底层合成，则自动跳层外购
    best_skip: Optional[SkipLayerAlternative] = None
    best_skip_plan: Optional[TradeUpTreePlan] = None

    if allow_skip_layer:
        for branch in root_stage.outcomes:
            if branch.next_craft_stage is None or branch.direct_market_buy_cost is None:
                continue
            # 构造「跳层直接外购该中间产物 + 执行其下一层」的子树计划
            nxt = branch.next_craft_stage
            direct_stage = CraftStageSpec(
                stage_id=f"skip_buy::{branch.branch_id}->{nxt.stage_id}",
                input_cash_cost=branch.direct_market_buy_cost + nxt.input_cash_cost,
                input_total_cost=branch.direct_market_buy_cost + nxt.input_total_cost,
                outcomes=nxt.outcomes,
                cooldown_days=nxt.cooldown_days,
                unlock_wait_days=nxt.unlock_wait_days,
                notes=f"跳层直购 {branch.label} (@¥{branch.direct_market_buy_cost}) + {nxt.stage_id}",
            )
            sub_plan = evaluate_multistage_tree(
                root_stage=direct_stage,
                plan_id=plan_id,
                direction=direction,
                allow_skip_layer=False,
                memo=dp_memo,
            )
            alt = SkipLayerAlternative(
                target_branch_id=branch.branch_id,
                target_label=branch.label,
                direct_buy_cost=branch.direct_market_buy_cost,
                direct_buy_platform=branch.direct_market_buy_platform,
                downstream_expected_payout=sub_plan.expected_net_payout,
                downstream_topup_cost=nxt.input_total_cost,
                skip_total_cost=sub_plan.expected_total_cost,
                skip_expected_profit=sub_plan.expected_net_profit,
                skip_peak_cash=sub_plan.peak_cash_required,
                beats_crafting_root=sub_plan.expected_net_profit > exp_net_profit,
            )
            if alt.beats_crafting_root and (
                best_skip is None or alt.skip_expected_profit > best_skip.skip_expected_profit
            ):
                best_skip = alt
                # 将根节点动作标记为 SKIP_BUY
                skip_root = sub_plan.nodes[0]
                tagged_root = TreeNodeDecision(
                    node_id=skip_root.node_id,
                    parent_node_id=None,
                    depth=0,
                    dict_key=branch.dict_key,
                    label=f"跳层直购 {branch.label} 进入下层",
                    exact_wear=branch.exact_wear,
                    exterior=classify_exterior_decimal(branch.exact_wear),
                    reach_probability=Fraction(1, 1),
                    sell_value=branch.sell_value,
                    substitute_value=branch.substitute_value,
                    craft_value=sub_plan.expected_net_profit,
                    hold_value=None,
                    chosen_action=NodeAction.SKIP_BUY,
                    chosen_value=sub_plan.expected_net_profit,
                    node_cash_outlay=direct_stage.input_cash_cost,
                    node_peak_cash=sub_plan.peak_cash_required,
                    expected_branch_cost_contribution=direct_stage.input_total_cost,
                    expected_branch_payout_contribution=Decimal("0"),
                    cooldown_days=nxt.cooldown_days,
                    reason=(
                        f"市场直购 {branch.label} (¥{branch.direct_market_buy_cost}) "
                        f"跳层净利 ¥{sub_plan.expected_net_profit:.2f} 优于底层合成 ¥{exp_net_profit:.2f}，已自动跳层"
                    ),
                )
                best_skip_plan = TradeUpTreePlan(
                    plan_id=plan_id,
                    direction=direction,
                    skipped_lower_layer=True,
                    skip_alternative=alt,
                    expected_total_cost=sub_plan.expected_total_cost,
                    expected_cash_cost=sub_plan.expected_cash_cost,
                    expected_net_payout=sub_plan.expected_net_payout,
                    expected_net_profit=sub_plan.expected_net_profit,
                    peak_cash_required=sub_plan.peak_cash_required,
                    expected_topup_cost=sub_plan.expected_topup_cost,
                    peak_topup_cash=sub_plan.peak_topup_cash,
                    nodes=(tagged_root, *sub_plan.nodes[1:]),
                    memo_hits=memo_hits + sub_plan.memo_hits,
                    warnings=tuple(dict.fromkeys([*warnings, *sub_plan.warnings])),
                )

    if best_skip_plan is not None:
        return best_skip_plan

    return TradeUpTreePlan(
        plan_id=plan_id,
        direction=direction,
        skipped_lower_layer=False,
        skip_alternative=best_skip,
        expected_total_cost=exp_total_cost,
        expected_cash_cost=exp_cash_cost,
        expected_net_payout=exp_net_payout,
        expected_net_profit=exp_net_profit,
        peak_cash_required=peak_cash_required,
        expected_topup_cost=exp_topup_cost,
        peak_topup_cash=max_branch_peak_cash,
        nodes=tuple(all_nodes),
        memo_hits=memo_hits,
        warnings=tuple(dict.fromkeys(warnings)),
    )
