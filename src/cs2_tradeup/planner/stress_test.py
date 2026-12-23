"""冷却时间资金占用周转率、五情景压力测试与回撤临界点反推模块。"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

from cs2_tradeup.planner.tree_dp import (
    CraftStageSpec,
    HoldValuationSpec,
    NodeAction,
    OutcomeBranchSpec,
    TradeUpTreePlan,
    TreeNodeDecision,
    _frac_to_decimal,
    evaluate_multistage_tree,
)


@dataclass(frozen=True)
class StressScenarioResult:
    """单个行情/变现压力测试情景输出。"""

    scenario_name: str
    price_shock_pct: Decimal  # 如 0, +10, -10, -20
    exit_days_override: Optional[int]
    expected_total_cost: Decimal
    expected_net_payout: Decimal
    expected_net_profit: Decimal
    peak_cash_required: Decimal
    expected_lockup_days: Decimal
    daily_turnover_roi: Optional[Decimal]
    annualized_turnover_roi: Optional[Decimal]


@dataclass(frozen=True)
class StressTestReport:
    """完整资金周转效率、五情景压力测试与双回撤临界点报告。"""

    plan_id: str
    expected_lockup_days: Decimal
    peak_lockup_days: int
    daily_turnover_roi: Optional[Decimal]
    annualized_turnover_roi: Optional[Decimal]
    breakeven_max_drawdown_pct: Optional[Decimal]  # 整条路径由盈转亏的目标最大可承受回撤 %
    strategy_flip_drawdown_pct: Optional[Decimal]  # 「继续汰换」首次劣于「直接卖出」的回撤临界点 %
    scenarios: tuple[StressScenarioResult, ...]


def compute_lockup_metrics(
    plan: TradeUpTreePlan,
    root_unlock_wait_days: int = 0,
    exit_days_override: Optional[int] = None,
) -> tuple[Decimal, int, Optional[Decimal], Optional[Decimal]]:
    """计算期望资金占用天数、峰值占用天数、日均资金收益率与年化资金周转率。"""
    node_by_id: dict[str, TreeNodeDecision] = {n.node_id: n for n in plan.nodes}
    terminal_actions = {NodeAction.SELL, NodeAction.SUBSTITUTE, NodeAction.HOLD}

    expected_days = Decimal("0")
    peak_days = 0

    for node in plan.nodes:
        if node.chosen_action not in terminal_actions:
            continue
        # 沿祖先链叠加每层 7 天交易冷却
        cooldown_sum = 0
        cur_id = node.parent_node_id
        while cur_id is not None and cur_id in node_by_id:
            anc = node_by_id[cur_id]
            cooldown_sum += anc.cooldown_days
            cur_id = anc.parent_node_id

        if exit_days_override is not None and node.chosen_action in (NodeAction.SELL, NodeAction.HOLD):
            exit_days = exit_days_override
        else:
            exit_days = node.estimated_exit_days

        total_path_days = root_unlock_wait_days + cooldown_sum + exit_days
        if total_path_days > peak_days:
            peak_days = total_path_days
        expected_days += _frac_to_decimal(node.reach_probability) * Decimal(total_path_days)

    expected_days = expected_days.quantize(Decimal("0.01"))

    daily_roi: Optional[Decimal] = None
    annual_roi: Optional[Decimal] = None
    if plan.expected_total_cost > Decimal("0") and expected_days > Decimal("0"):
        daily_roi = (
            plan.expected_net_profit / (plan.expected_total_cost * expected_days)
        ).quantize(Decimal("0.000001"))
        annual_roi = (daily_roi * Decimal("365")).quantize(Decimal("0.0001"))

    return expected_days, peak_days, daily_roi, annual_roi


def _scale_stage_prices(
    stage: CraftStageSpec,
    factor: Decimal,
    scale_final_only: bool = False,
    exit_days_override: Optional[int] = None,
    extra_wait_discount_rate: Decimal = Decimal("0.001"),
) -> CraftStageSpec:
    """按目标价格冲击系数 factor 构造情景下的合成树副本。"""
    new_outcomes: list[OutcomeBranchSpec] = []
    for b in stage.outcomes:
        is_leaf = b.next_craft_stage is None
        apply_factor = factor if (not scale_final_only or is_leaf) else Decimal("1")

        # 若变现延长至 30 天，按资金日折现率反映额外等待成本
        wait_discount = Decimal("1")
        if exit_days_override is not None and exit_days_override > b.estimated_exit_days:
            extra_days = exit_days_override - b.estimated_exit_days
            wait_discount = Decimal("1") / ((Decimal("1") + extra_wait_discount_rate) ** extra_days)

        new_sell = (
            (b.sell_value * apply_factor * wait_discount).quantize(Decimal("0.0001"))
            if b.sell_value is not None
            else None
        )
        new_hold = None
        if b.hold_spec is not None:
            new_hold = HoldValuationSpec(
                expected_future_sell_value=(
                    b.hold_spec.expected_future_sell_value * apply_factor
                ).quantize(Decimal("0.0001")),
                hold_days=exit_days_override if exit_days_override is not None else b.hold_spec.hold_days,
                daily_discount_rate=b.hold_spec.daily_discount_rate,
            )

        new_next = (
            _scale_stage_prices(
                stage=b.next_craft_stage,
                factor=factor,
                scale_final_only=scale_final_only,
                exit_days_override=exit_days_override,
                extra_wait_discount_rate=extra_wait_discount_rate,
            )
            if b.next_craft_stage is not None
            else None
        )

        new_outcomes.append(
            OutcomeBranchSpec(
                branch_id=b.branch_id,
                dict_key=b.dict_key,
                label=b.label,
                exact_wear=b.exact_wear,
                branch_probability=b.branch_probability,
                sell_value=new_sell,
                sell_platform=b.sell_platform,
                substitute_value=b.substitute_value,
                hold_spec=new_hold,
                next_craft_stage=new_next,
                direct_market_buy_cost=b.direct_market_buy_cost,
                direct_market_buy_platform=b.direct_market_buy_platform,
                estimated_exit_days=(
                    exit_days_override if exit_days_override is not None else b.estimated_exit_days
                ),
            )
        )

    return CraftStageSpec(
        stage_id=stage.stage_id,
        input_cash_cost=stage.input_cash_cost,
        input_total_cost=stage.input_total_cost,
        outcomes=tuple(new_outcomes),
        cooldown_days=stage.cooldown_days,
        unlock_wait_days=stage.unlock_wait_days,
        notes=stage.notes,
    )


def _compute_critical_drawdowns(
    plan: TradeUpTreePlan,
) -> tuple[Optional[Decimal], Optional[Decimal]]:
    """解析反推：1) 整条路径盈亏平衡最大回撤 %；2) 中间层「继续汰换」首次劣于「直接卖出」的回撤 %。"""
    max_depth = max((n.depth for n in plan.nodes), default=0)

    # 1. 盈亏平衡最大可承受回撤 %（按最终层目标产物价格回落口径；单层即全部终态回款）
    target_payout = sum(
        (
            n.expected_branch_payout_contribution
            for n in plan.nodes
            if n.depth == max_depth and n.expected_branch_payout_contribution > Decimal("0")
        ),
        Decimal("0"),
    )
    if target_payout <= Decimal("0"):
        target_payout = plan.expected_net_payout

    breakeven_dd: Optional[Decimal] = None
    if target_payout > Decimal("0"):
        if plan.expected_net_profit <= Decimal("0"):
            breakeven_dd = Decimal("0.00")
        else:
            raw_pct = (plan.expected_net_profit / target_payout) * Decimal("100")
            breakeven_dd = raw_pct.quantize(Decimal("0.01"))

    # 2. 策略翻转临界点 %：找到所有中间层选择了 CRAFT 且有 sell_value 参照的节点
    # 在本节点条件下：craft_value = cond_payout - topup_cost；当目标价跌去 d 时：
    # (1 - d) * cond_payout - topup_cost = sell_value => d = (craft_value - sell_value) / cond_payout
    flip_candidates: list[Decimal] = []
    for node in plan.nodes:
        if node.depth <= 0 or node.chosen_action != NodeAction.CRAFT:
            continue
        if node.sell_value is None or node.craft_value is None:
            continue
        # 计算本节点下游在条件概率=1 下的期望产出 cond_payout = craft_value + topup_cost
        # 其中 expected_branch_cost_contribution = reach_prob * topup_cost
        reach_dec = _frac_to_decimal(node.reach_probability)
        if reach_dec <= Decimal("0"):
            continue
        topup_cost = node.expected_branch_cost_contribution / reach_dec
        cond_payout = node.craft_value + topup_cost
        if cond_payout <= Decimal("0"):
            continue
        diff = node.craft_value - node.sell_value
        if diff <= Decimal("0"):
            flip_candidates.append(Decimal("0.00"))
        else:
            flip_pct = ((diff / cond_payout) * Decimal("100")).quantize(Decimal("0.01"))
            flip_candidates.append(flip_pct)

    strategy_flip_dd = min(flip_candidates) if flip_candidates else None
    return breakeven_dd, strategy_flip_dd


def run_stress_test(
    root_stage: CraftStageSpec,
    base_plan: Optional[TradeUpTreePlan] = None,
    allow_skip_layer: bool = False,
) -> StressTestReport:
    """输出资金占用周期、周转率、五组固定压力测试情景及双回撤临界点。"""
    plan = base_plan or evaluate_multistage_tree(
        root_stage=root_stage,
        allow_skip_layer=allow_skip_layer,
    )
    exp_days, peak_days, daily_roi, annual_roi = compute_lockup_metrics(
        plan=plan,
        root_unlock_wait_days=root_stage.unlock_wait_days,
    )
    be_dd, flip_dd = _compute_critical_drawdowns(plan)

    scenario_defs: tuple[tuple[str, Decimal, Optional[int]], ...] = (
        ("行情维持 (0%)", Decimal("0"), None),
        ("目标涨 10%", Decimal("10"), None),
        ("目标回落 10%", Decimal("-10"), None),
        ("目标回落 20%", Decimal("-20"), None),
        ("变现延长至 30 天", Decimal("0"), 30),
    )

    scenario_results: list[StressScenarioResult] = []
    for name, shock_pct, exit_override in scenario_defs:
        factor = Decimal("1") + shock_pct / Decimal("100")
        if shock_pct == Decimal("0") and exit_override is None:
            sc_plan = plan
        else:
            shocked_stage = _scale_stage_prices(
                stage=root_stage,
                factor=factor,
                scale_final_only=False,
                exit_days_override=exit_override,
            )
            sc_plan = evaluate_multistage_tree(
                root_stage=shocked_stage,
                plan_id=f"{plan.plan_id}::{name}",
                direction=plan.direction,
                allow_skip_layer=allow_skip_layer,
            )
        sc_days, _, sc_daily, sc_annual = compute_lockup_metrics(
            plan=sc_plan,
            root_unlock_wait_days=root_stage.unlock_wait_days,
            exit_days_override=exit_override,
        )
        scenario_results.append(
            StressScenarioResult(
                scenario_name=name,
                price_shock_pct=shock_pct,
                exit_days_override=exit_override,
                expected_total_cost=sc_plan.expected_total_cost.quantize(Decimal("0.01")),
                expected_net_payout=sc_plan.expected_net_payout.quantize(Decimal("0.01")),
                expected_net_profit=sc_plan.expected_net_profit.quantize(Decimal("0.01")),
                peak_cash_required=sc_plan.peak_cash_required.quantize(Decimal("0.01")),
                expected_lockup_days=sc_days,
                daily_turnover_roi=sc_daily,
                annualized_turnover_roi=sc_annual,
            )
        )

    return StressTestReport(
        plan_id=plan.plan_id,
        expected_lockup_days=exp_days,
        peak_lockup_days=peak_days,
        daily_turnover_roi=daily_roi,
        annualized_turnover_roi=annual_roi,
        breakeven_max_drawdown_pct=be_dd,
        strategy_flip_drawdown_pct=flip_dd,
        scenarios=tuple(scenario_results),
    )
