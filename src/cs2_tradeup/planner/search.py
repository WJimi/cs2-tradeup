"""行情双向驱动搜索（反向目标驱动 + 正向库存/跌价驱动）、分支限界剪枝与局部增量重算模块。"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from typing import Optional, Sequence

from cs2_tradeup.dictionary.loader import DataDictionary
from cs2_tradeup.domain import (
    Category,
    Exterior,
    FloatPolicy,
    InventoryAsset,
    PaintEntry,
    Platform,
    RARITY_ORDER,
    Rarity,
)
from cs2_tradeup.engine.contract import MaterialSlot, evaluate_tradeup_contract
from cs2_tradeup.engine.wear import classify_exterior_decimal, to_exact_decimal
from cs2_tradeup.planner.sourcing import (
    CrossPlatformSourcingResult,
    MarketListing,
    SourcingSlotRequirement,
    best_net_sell_offer,
    solve_optimal_sourcing,
)
from cs2_tradeup.planner.stress_test import StressTestReport, run_stress_test
from cs2_tradeup.planner.tree_dp import (
    CraftStageSpec,
    NodeAction,
    OutcomeBranchSpec,
    TradeUpTreePlan,
    evaluate_multistage_tree,
)


@dataclass(frozen=True)
class SearchPlanCandidate:
    """双向树搜索返回的一条完整推荐路径（含采购方案、汰换树决策与压力测试）。"""

    plan_id: str
    direction: str  # "backward" | "forward"
    title: str
    root_stage: CraftStageSpec
    sourcing: CrossPlatformSourcingResult
    tree_plan: TradeUpTreePlan
    stress_report: StressTestReport
    pruned_branches: int = 0


@dataclass(frozen=True)
class MarketDeltaEvent:
    """局部行情增量变动事件（新低价挂单或某产物成交量骤降）。"""

    event_type: str  # "new_listing_price" | "turnover_drop" | "sell_price_change"
    dict_key: str
    new_unit_price: Optional[Decimal] = None
    new_platform: Optional[Platform] = None
    new_estimated_exit_days: Optional[int] = None
    notes: str = ""


@dataclass(frozen=True)
class IncrementalRecomputeResult:
    """局部行情变动后的增量重算结果。"""

    event: MarketDeltaEvent
    affected_node_ids: tuple[str, ...]
    before_expected_profit: Decimal
    after_expected_profit: Decimal
    profit_delta: Decimal
    updated_stage: CraftStageSpec
    updated_plan: TradeUpTreePlan
    updated_stress: StressTestReport


def _prev_rarity(rarity: Rarity) -> Optional[Rarity]:
    if rarity not in RARITY_ORDER:
        return None
    idx = RARITY_ORDER.index(rarity)
    return RARITY_ORDER[idx - 1] if idx > 0 else None


def _contract_size_for_rarity(input_rarity: Rarity) -> int:
    return 5 if input_rarity == Rarity.COVERT else 10


def _pick_representative_wear(
    pe: PaintEntry,
    sku_id: str,
    listings: Sequence[MarketListing],
    target_exterior: Optional[Exterior] = None,
) -> Decimal:
    """从挂单中提取最低价有效精确磨损；若无精确磨损则按目标外观档下界附近估算。"""
    cands = [
        lst
        for lst in listings
        if lst.sku_id == sku_id and lst.available_qty > 0 and lst.exact_wear is not None
    ]
    if cands:
        cands.sort(key=lambda x: (x.landed_unit_cost, x.exact_wear))
        assert cands[0].exact_wear is not None
        return cands[0].exact_wear
    lo = to_exact_decimal(pe.canonical_min_float)
    hi = to_exact_decimal(pe.canonical_max_float)
    if target_exterior == Exterior.FACTORY_NEW:
        return min(hi, max(lo, Decimal("0.04")))
    return (lo + hi) / Decimal("2")


def _build_stage_for_materials(
    stage_id: str,
    materials: list[MaterialSlot],
    sourcing: CrossPlatformSourcingResult,
    dictionary: DataDictionary,
    listings: Sequence[MarketListing],
    float_policy: FloatPolicy = FloatPolicy.CANONICAL_NORMAL,
    seller_fee_overrides: Optional[dict[Platform, Decimal]] = None,
    notes: str = "",
) -> Optional[CraftStageSpec]:
    """根据一级复算引擎与跨平台挂单构造 CraftStageSpec（严格使用精确产出磨损）。"""
    if not sourcing.optimal_mixed_plan.feasible or sourcing.optimal_mixed_plan.total_cost is None:
        return None
    eval_res = evaluate_tradeup_contract(materials, dictionary, float_policy=float_policy)
    if not eval_res.valid or not eval_res.outcomes:
        return None

    branches: list[OutcomeBranchSpec] = []
    for idx, out in enumerate(eval_res.outcomes, start=1):
        wear_dec = out.predicted_wear if out.predicted_wear is not None else Decimal("0.05")
        sku_id = out.sku.sku_id if out.sku is not None else ""
        sell_val, sell_plat = (
            best_net_sell_offer(sku_id, listings, dictionary, seller_fee_overrides)
            if sku_id
            else (None, None)
        )
        # 检查是否有同单款直接市场外购价（供 Buy-vs-Craft 跳层剪枝使用）
        direct_cands = [
            lst
            for lst in listings
            if sku_id and lst.sku_id == sku_id and lst.available_qty > 0
            and (lst.exact_wear is None or lst.exact_wear <= wear_dec)
        ]
        direct_cands.sort(key=lambda x: x.landed_unit_cost)
        direct_buy = direct_cands[0].landed_unit_cost if direct_cands else None
        direct_plat = direct_cands[0].platform if direct_cands else None

        # 根据成交量估算变现天数
        turnovers = [
            lst.recent_turnover
            for lst in listings
            if sku_id and lst.sku_id == sku_id and lst.recent_turnover is not None
        ]
        if turnovers and max(turnovers) < 5:
            exit_days = 15
        elif turnovers and max(turnovers) < 20:
            exit_days = 5
        else:
            exit_days = 2

        branches.append(
            OutcomeBranchSpec(
                branch_id=f"b{idx}_{out.spec.dict_key}",
                dict_key=out.spec.dict_key,
                label=out.display_name,
                exact_wear=wear_dec,
                branch_probability=out.probability,
                sell_value=sell_val,
                sell_platform=sell_plat,
                direct_market_buy_cost=direct_buy,
                direct_market_buy_platform=direct_plat,
                estimated_exit_days=exit_days,
            )
        )

    assert sourcing.optimal_mixed_plan.external_cash_cost is not None
    return CraftStageSpec(
        stage_id=stage_id,
        input_cash_cost=sourcing.optimal_mixed_plan.external_cash_cost,
        input_total_cost=sourcing.optimal_mixed_plan.total_cost,
        outcomes=tuple(branches),
        cooldown_days=7,
        notes=notes,
    )


def search_backward_from_target(
    target_dict_key: str,
    dictionary: DataDictionary,
    listings: Sequence[MarketListing],
    available_inventory: Sequence[InventoryAsset] = (),
    claimed_asset_ids: Optional[set[str]] = None,
    reference_time: Optional[str] = None,
    target_exterior: Optional[Exterior] = None,
    top_k: int = 5,
    min_ev_floor: Optional[Decimal] = None,
) -> list[SearchPlanCandidate]:
    """反向搜索（目标驱动）：给定涨价或价差拉大的高阶目标饰品，反查低成本跨平台生产路径与分支限界剪枝。"""
    target_pe = dictionary.get_paint_entry(target_dict_key)
    if target_pe is None or not target_pe.collection:
        return []
    in_rarity = _prev_rarity(target_pe.rarity)
    if in_rarity is None:
        return []

    contract_n = _contract_size_for_rarity(in_rarity)
    collection = target_pe.collection

    # 寻找同收藏品低一品质、同类别的可投入材料
    lower_entries = [
        pe
        for pe in dictionary.painted_by_key.values()
        if pe.collection == collection
        and pe.rarity == in_rarity
        and pe.category == target_pe.category
    ]
    if not lower_entries:
        return []

    # 预估目标产物的最高卖价，用于分支限界上界剪枝
    target_skus = [
        sku
        for sku in dictionary.skus_by_id.values()
        if sku.dict_key == target_dict_key
        and (target_exterior is None or sku.exterior == target_exterior)
    ]
    max_target_sell = Decimal("0")
    for t_sku in target_skus:
        sv, _ = best_net_sell_offer(t_sku.sku_id, listings, dictionary)
        if sv is not None and sv > max_target_sell:
            max_target_sell = sv

    dp_memo: dict[tuple[str, str, int], tuple[NodeAction, Decimal, Decimal]] = {}
    results: list[SearchPlanCandidate] = []
    pruned_count = 0

    for pe in lower_entries:
        # 枚举该材料当前有挂单的外观 SKU
        cand_skus = [
            sku for sku in dictionary.skus_by_id.values() if sku.dict_key == pe.dict_key
        ]
        for sku in cand_skus:
            req = SourcingSlotRequirement(
                requirement_id=sku.sku_id,
                sku_id=sku.sku_id,
                quantity=contract_n,
                label=sku.full_name,
            )
            sourcing = solve_optimal_sourcing(
                requirements=[req],
                listings=listings,
                available_inventory=available_inventory,
                claimed_asset_ids=claimed_asset_ids,
                reference_time=reference_time,
                dictionary=dictionary,
            )
            if not sourcing.optimal_mixed_plan.feasible or sourcing.optimal_mixed_plan.total_cost is None:
                continue

            # 分支限界上界剪枝：即使 100% 产出最高价目标，若 EV 仍低于当前下界则直接剪枝
            upper_bound_ev = max_target_sell - sourcing.optimal_mixed_plan.total_cost
            effective_floor = min_ev_floor
            if len(results) >= top_k:
                kth_ev = results[top_k - 1].tree_plan.expected_net_profit
                effective_floor = (
                    max(effective_floor, kth_ev) if effective_floor is not None else kth_ev
                )
            if max_target_sell > Decimal("0") and effective_floor is not None and upper_bound_ev < effective_floor:
                pruned_count += 1
                continue

            rep_wear = _pick_representative_wear(pe, sku.sku_id, listings, target_exterior)
            materials = [MaterialSlot(dict_key=pe.dict_key, wear=rep_wear) for _ in range(contract_n)]

            stage = _build_stage_for_materials(
                stage_id=f"back::{sku.sku_id}",
                materials=materials,
                sourcing=sourcing,
                dictionary=dictionary,
                listings=listings,
                notes=f"反向目标 {target_dict_key} ← {contract_n}×{sku.full_name}",
            )
            if stage is None:
                continue

            plan = evaluate_multistage_tree(
                root_stage=stage,
                plan_id=f"back_{len(results) + 1}_{sku.sku_id}",
                direction="backward",
                memo=dp_memo,
            )
            stress = run_stress_test(stage, base_plan=plan)
            results.append(
                SearchPlanCandidate(
                    plan_id=plan.plan_id,
                    direction="backward",
                    title=f"{contract_n}×{sku.full_name} → {target_pe.nickname}",
                    root_stage=stage,
                    sourcing=sourcing,
                    tree_plan=plan,
                    stress_report=stress,
                    pruned_branches=pruned_count,
                )
            )
            results.sort(key=lambda r: -r.tree_plan.expected_net_profit)

    return results[:top_k]


def search_forward_from_supply(
    anchor_dict_key: str,
    anchor_wear: Decimal,
    dictionary: DataDictionary,
    listings: Sequence[MarketListing],
    anchor_asset: Optional[InventoryAsset] = None,
    available_inventory: Sequence[InventoryAsset] = (),
    claimed_asset_ids: Optional[set[str]] = None,
    reference_time: Optional[str] = None,
    top_k: int = 5,
) -> list[SearchPlanCandidate]:
    """正向搜索（库存/跌价驱动）：给定手头特定磨损单件或跌价材料，搜索最大化其消耗价值的跨平台补料路径。"""
    anchor_pe = dictionary.get_paint_entry(anchor_dict_key)
    if anchor_pe is None or not anchor_pe.collection:
        return []
    contract_n = _contract_size_for_rarity(anchor_pe.rarity)

    # 寻找同品质同类别可搭配垫子（含自身纯系 + 同品质低价挂单）
    same_tier_skus: list[tuple[Decimal, str, PaintEntry]] = []
    seen_skus: set[str] = set()
    for lst in listings:
        if lst.available_qty <= 0 or lst.sku_id in seen_skus:
            continue
        sku = dictionary.skus_by_id.get(lst.sku_id)
        if sku is None or sku.is_vanilla:
            continue
        pe = dictionary.get_paint_entry(sku.dict_key)
        if pe is None or pe.rarity != anchor_pe.rarity or pe.category != anchor_pe.category:
            continue
        seen_skus.add(lst.sku_id)
        same_tier_skus.append((lst.landed_unit_cost, lst.sku_id, pe))

    same_tier_skus.sort(key=lambda x: x[0])

    anchor_ext = classify_exterior_decimal(anchor_wear)
    anchor_sku = dictionary.lookup_sku(anchor_dict_key, anchor_ext)
    inv_pool = list(available_inventory)
    if anchor_asset is not None and all(a.asset_id != anchor_asset.asset_id for a in inv_pool):
        inv_pool.append(anchor_asset)

    dp_memo: dict[tuple[str, str, int], tuple[NodeAction, Decimal, Decimal]] = {}
    results: list[SearchPlanCandidate] = []

    for _, filler_sku_id, filler_pe in same_tier_skus[: max(top_k * 2, 6)]:
        reqs: list[SourcingSlotRequirement] = []
        if anchor_sku is not None and filler_sku_id == anchor_sku.sku_id:
            reqs.append(
                SourcingSlotRequirement(
                    requirement_id="all_same",
                    sku_id=filler_sku_id,
                    quantity=contract_n,
                    label=anchor_sku.full_name,
                )
            )
        else:
            if anchor_sku is not None:
                reqs.append(
                    SourcingSlotRequirement(
                        requirement_id="anchor",
                        sku_id=anchor_sku.sku_id,
                        quantity=1,
                        max_wear=anchor_wear,
                        label=anchor_sku.full_name,
                    )
                )
            reqs.append(
                SourcingSlotRequirement(
                    requirement_id="filler",
                    sku_id=filler_sku_id,
                    quantity=contract_n - 1,
                    label=filler_pe.dict_key,
                )
            )

        sourcing = solve_optimal_sourcing(
            requirements=reqs,
            listings=listings,
            available_inventory=inv_pool,
            claimed_asset_ids=claimed_asset_ids,
            reference_time=reference_time,
            dictionary=dictionary,
        )
        if not sourcing.optimal_mixed_plan.feasible:
            continue

        filler_wear = _pick_representative_wear(filler_pe, filler_sku_id, listings)
        materials = [MaterialSlot(dict_key=anchor_dict_key, wear=anchor_wear, asset=anchor_asset)]
        materials.extend(
            MaterialSlot(dict_key=filler_pe.dict_key, wear=filler_wear)
            for _ in range(contract_n - 1)
        )

        stage = _build_stage_for_materials(
            stage_id=f"fwd::{anchor_dict_key}+{filler_sku_id}",
            materials=materials,
            sourcing=sourcing,
            dictionary=dictionary,
            listings=listings,
            notes=f"正向消耗 {anchor_dict_key}({anchor_wear}) + {contract_n - 1}×{filler_pe.nickname}",
        )
        if stage is None:
            continue

        plan = evaluate_multistage_tree(
            root_stage=stage,
            plan_id=f"fwd_{len(results) + 1}_{filler_sku_id}",
            direction="forward",
            memo=dp_memo,
        )
        stress = run_stress_test(stage, base_plan=plan)
        results.append(
            SearchPlanCandidate(
                plan_id=plan.plan_id,
                direction="forward",
                title=f"1×{anchor_pe.nickname}({anchor_wear}) + {contract_n - 1}×{filler_pe.nickname}",
                root_stage=stage,
                sourcing=sourcing,
                tree_plan=plan,
                stress_report=stress,
            )
        )

    results.sort(key=lambda r: -r.tree_plan.expected_net_profit)
    return results[:top_k]


def apply_market_delta(
    root_stage: CraftStageSpec,
    base_plan: TradeUpTreePlan,
    event: MarketDeltaEvent,
    allow_skip_layer: bool = True,
) -> IncrementalRecomputeResult:
    """局部行情变动增量重算：仅更新引用受影响 dict_key 的分支节点并重算祖先期望与变现风险。"""
    affected_ids: list[str] = []

    def _patch_stage(stage: CraftStageSpec, prefix: str) -> CraftStageSpec:
        new_outcomes: list[OutcomeBranchSpec] = []
        for b in stage.outcomes:
            node_path = f"{prefix}/{b.branch_id}"
            sell_val = b.sell_value
            sell_plat = b.sell_platform
            direct_buy = b.direct_market_buy_cost
            direct_plat = b.direct_market_buy_platform
            exit_days = b.estimated_exit_days

            if b.dict_key == event.dict_key:
                affected_ids.append(node_path)
                if event.event_type == "new_listing_price" and event.new_unit_price is not None:
                    direct_buy = event.new_unit_price
                    if event.new_platform is not None:
                        direct_plat = event.new_platform
                elif event.event_type == "sell_price_change" and event.new_unit_price is not None:
                    sell_val = event.new_unit_price
                    if event.new_platform is not None:
                        sell_plat = event.new_platform
                elif event.event_type == "turnover_drop" and event.new_estimated_exit_days is not None:
                    exit_days = event.new_estimated_exit_days

            new_next = (
                _patch_stage(b.next_craft_stage, node_path)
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
                    sell_value=sell_val,
                    sell_platform=sell_plat,
                    substitute_value=b.substitute_value,
                    hold_spec=b.hold_spec,
                    next_craft_stage=new_next,
                    direct_market_buy_cost=direct_buy,
                    direct_market_buy_platform=direct_plat,
                    estimated_exit_days=exit_days,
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

    updated_stage = _patch_stage(root_stage, root_stage.stage_id)
    updated_plan = evaluate_multistage_tree(
        root_stage=updated_stage,
        plan_id=f"{base_plan.plan_id}_delta",
        direction=base_plan.direction,
        allow_skip_layer=allow_skip_layer,
    )
    updated_stress = run_stress_test(
        updated_stage,
        base_plan=updated_plan,
        allow_skip_layer=allow_skip_layer,
    )

    return IncrementalRecomputeResult(
        event=event,
        affected_node_ids=tuple(affected_ids),
        before_expected_profit=base_plan.expected_net_profit,
        after_expected_profit=updated_plan.expected_net_profit,
        profit_delta=updated_plan.expected_net_profit - base_plan.expected_net_profit,
        updated_stage=updated_stage,
        updated_plan=updated_plan,
        updated_stress=updated_stress,
    )
