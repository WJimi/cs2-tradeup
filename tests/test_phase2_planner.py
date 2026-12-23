"""二期离线确定性验收算例与算法红线回归测试（零联网）。"""

from __future__ import annotations

import json
import unittest
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

from cs2_tradeup.dictionary import DataDictionary
from cs2_tradeup.domain import Exterior, InventoryAsset, Platform
from cs2_tradeup.planner import (
    CandidateSlotListing,
    CraftStageSpec,
    HoldValuationSpec,
    MarketDeltaEvent,
    MarketListing,
    NodeAction,
    OutcomeBranchSpec,
    OutcomeFloatSpec,
    SourcingSlotRequirement,
    WearChainLayer,
    WearSlotSpec,
    apply_market_delta,
    evaluate_candidate_bids,
    evaluate_multistage_tree,
    propagate_multilayer_wear,
    run_stress_test,
    search_backward_from_target,
    search_forward_from_supply,
    solve_layer1_critical_wear,
    solve_optimal_sourcing,
)
from cs2_tradeup.storage.repository import TradeUpRepository

DICT_DIR = Path(__file__).resolve().parents[1] / "CS2-Forge-接手资料" / "数据字典"


class TestPhase2Planner(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.dictionary = DataDictionary.load(DICT_DIR)

    # ------------------------------------------------------------------
    # 验收算例 1：跨平台混合采购盈亏反转 + 库存核销与字典隔离
    # ------------------------------------------------------------------

    def test_case1_cross_platform_sourcing_profit_flip(self) -> None:
        requirements = [
            SourcingSlotRequirement("A", "SKU_A", quantity=4, label="材料A"),
            SourcingSlotRequirement("B", "SKU_B", quantity=3, label="材料B"),
            SourcingSlotRequirement("C", "SKU_C", quantity=3, label="材料C"),
        ]
        quotes = {
            "SKU_A": {
                Platform.BUFF: Decimal("10.2"),
                Platform.UU: Decimal("9.8"),
                Platform.C5: Decimal("10.5"),
                Platform.ECO: Decimal("10.1"),
            },
            "SKU_B": {
                Platform.BUFF: Decimal("15.0"),
                Platform.UU: Decimal("15.3"),
                Platform.C5: Decimal("14.2"),
                Platform.ECO: Decimal("14.8"),
            },
            "SKU_C": {
                Platform.BUFF: Decimal("8.5"),
                Platform.UU: Decimal("8.8"),
                Platform.C5: Decimal("8.6"),
                Platform.ECO: Decimal("7.9"),
            },
        }
        listings = [
            MarketListing(
                listing_uid=f"{sku}_{plat.value}",
                sku_id=sku,
                platform=plat,
                unit_price=price,
                available_qty=10,
                buyer_fee_rate=Decimal("0"),
            )
            for sku, plat_map in quotes.items()
            for plat, price in plat_map.items()
        ]

        res = solve_optimal_sourcing(
            requirements=requirements,
            listings=listings,
            expected_net_payout=Decimal("110.00"),
        )

        # 单一平台总成本与期望净利断言
        self.assertEqual(res.single_platform_plans[Platform.BUFF].total_cost, Decimal("111.3"))
        self.assertEqual(res.single_platform_plans[Platform.BUFF].expected_net_profit, Decimal("-1.30"))
        self.assertEqual(res.single_platform_plans[Platform.UU].total_cost, Decimal("111.5"))
        self.assertEqual(res.single_platform_plans[Platform.C5].total_cost, Decimal("110.4"))
        self.assertEqual(res.single_platform_plans[Platform.ECO].total_cost, Decimal("108.5"))

        # 跨平台最优混合（A 选悠悠 + B 选 C5 + C 选 ECO）总成本 105.50，期望净利反转为 +4.50
        self.assertTrue(res.optimal_mixed_plan.feasible)
        self.assertEqual(res.optimal_mixed_plan.total_cost, Decimal("105.5"))
        self.assertEqual(res.optimal_mixed_plan.expected_net_profit, Decimal("4.50"))
        self.assertEqual(res.best_single_platform, Platform.ECO)
        self.assertEqual(res.savings_vs_best_single, Decimal("3.0"))

        chosen_platforms = {a.requirement_id: a.platform for a in res.optimal_mixed_plan.allocations}
        self.assertEqual(
            chosen_platforms,
            {"A": Platform.UU, "B": Platform.C5, "C": Platform.ECO},
        )

    def test_case1_inventory_offset_and_dictionary_isolation(self) -> None:
        # 找一款 27 仅 BUFF 号单款 & 一款 uu_goods='0' 单款，验证严守首轮字典约束
        buff_only_sku = next(s for s in self.dictionary.skus_by_id.values() if s.is_buff_only)
        uu_zero_sku = next(
            s
            for s in self.dictionary.skus_by_id.values()
            if s.platform_ids[Platform.UU].strip() == "0"
        )

        listings = [
            MarketListing("l_buff_only_uu", buff_only_sku.sku_id, Platform.UU, Decimal("5.0"), available_qty=5),
            MarketListing("l_buff_only_buff", buff_only_sku.sku_id, Platform.BUFF, Decimal("9.0"), available_qty=5),
            MarketListing("l_uu_zero_uu", uu_zero_sku.sku_id, Platform.UU, Decimal("4.0"), available_qty=5),
            MarketListing("l_uu_zero_buff", uu_zero_sku.sku_id, Platform.BUFF, Decimal("8.0"), available_qty=5),
        ]
        # 另提供 1 件可用库存和 1 件冷却中库存
        inv = [
            InventoryAsset(
                snapshot_id="s1",
                observed_at="2026-12-18T10:00:00Z",
                source="buff",
                account_id="acc1",
                context_id="730_2",
                asset_id="asset_avail",
                sku_id=buff_only_sku.sku_id,
                paint_wear=0.03,
                tradable=True,
                tradable_after="2026-12-17T00:00:00Z",
            ),
            InventoryAsset(
                snapshot_id="s1",
                observed_at="2026-12-18T10:00:00Z",
                source="buff",
                account_id="acc1",
                context_id="730_2",
                asset_id="asset_locked",
                sku_id=buff_only_sku.sku_id,
                paint_wear=0.02,
                tradable=True,
                tradable_after="2026-12-25T00:00:00Z",
            ),
        ]

        res = solve_optimal_sourcing(
            requirements=[
                SourcingSlotRequirement("r1", buff_only_sku.sku_id, quantity=2, max_wear=Decimal("0.05")),
                SourcingSlotRequirement("r2", uu_zero_sku.sku_id, quantity=1),
            ],
            listings=listings,
            available_inventory=inv,
            reference_time="2026-12-18T12:00:00Z",
            dictionary=self.dictionary,
        )

        # UU 伪挂单被完全隔离，必须全部走 BUFF；同时核销 1 件可用库存（替代价值 = ¥9.0）
        self.assertFalse(res.single_platform_plans[Platform.UU].feasible)
        self.assertTrue(res.optimal_mixed_plan.feasible)
        self.assertEqual(res.inventory_offset_count, 1)
        self.assertEqual(res.total_inventory_substitute_value, Decimal("9.0"))
        # 现金支出仅需 1×9.0 + 1×8.0 = 17.0，经济总成本 26.0
        self.assertEqual(res.optimal_mixed_plan.external_cash_cost, Decimal("17.0"))
        self.assertEqual(res.optimal_mixed_plan.total_cost, Decimal("26.0"))

    # ------------------------------------------------------------------
    # 验收算例 2：2021 殒命大厦两层跨级磨损传递、临界磨损反推与单件最高可接受采购价
    # ------------------------------------------------------------------

    def test_case2_vertigo_2layer_wear_chain_and_max_bid(self) -> None:
        mag7 = self.dictionary.get_paint_entry("MAG-7|普通|棱彩阶梯")
        fn57 = self.dictionary.get_paint_entry("FN57|普通|坠落危险")
        sg553 = self.dictionary.get_paint_entry("SG 553|普通|玩命职场")
        m4a1 = self.dictionary.get_paint_entry("M4A1 消音版|普通|紧迫危机")
        self.assertIsNotNone(mag7)
        self.assertIsNotNone(fn57)
        self.assertIsNotNone(sg553)
        self.assertIsNotNone(m4a1)
        assert mag7 and fn57 and sg553 and m4a1

        l1_fixed_9 = tuple(
            WearSlotSpec(
                dict_key=mag7.dict_key,
                min_float=Decimal(str(mag7.canonical_min_float)),
                max_float=Decimal(str(mag7.canonical_max_float)),
                wear=Decimal("0.0444"),
            )
            for _ in range(9)
        )
        l2_fixed_9 = tuple(
            WearSlotSpec(
                dict_key=sg553.dict_key,
                min_float=Decimal(str(sg553.canonical_min_float)),
                max_float=Decimal(str(sg553.canonical_max_float)),
                wear=Decimal("0.04"),
            )
            for _ in range(9)
        )

        layers = (
            WearChainLayer(
                layer_index=1,
                contract_size=10,
                carried_count=0,
                other_slots=l1_fixed_9,
                outcomes=(
                    OutcomeFloatSpec(
                        dict_key=fn57.dict_key,
                        min_float=Decimal(str(fn57.canonical_min_float)),
                        max_float=Decimal(str(fn57.canonical_max_float)),
                        probability=Fraction(1, 2),
                    ),
                    OutcomeFloatSpec(
                        dict_key=sg553.dict_key,
                        min_float=Decimal(str(sg553.canonical_min_float)),
                        max_float=Decimal(str(sg553.canonical_max_float)),
                        probability=Fraction(1, 2),
                    ),
                ),
            ),
            WearChainLayer(
                layer_index=2,
                contract_size=10,
                carried_count=1,
                other_slots=l2_fixed_9,
                outcomes=(
                    OutcomeFloatSpec(
                        dict_key=m4a1.dict_key,
                        min_float=Decimal(str(m4a1.canonical_min_float)),
                        max_float=Decimal(str(m4a1.canonical_max_float)),
                        probability=Fraction(1, 1),
                    ),
                ),
            ),
        )

        # 方案 A：第 10 件 MAG-7 磨损 0.0666
        slot_a = WearSlotSpec(
            dict_key=mag7.dict_key,
            min_float=Decimal("0"),
            max_float=Decimal("0.37"),
            wear=Decimal("0.0666"),
        )
        eval_a = propagate_multilayer_wear(layers, layer1_target_slot=slot_a)
        self.assertEqual(eval_a.layer_results[0][0].exact_wear, Decimal("0.06544"))
        self.assertEqual(eval_a.layer_results[0][0].exterior, Exterior.FACTORY_NEW)
        self.assertEqual(eval_a.layer_results[0][1].exact_wear, Decimal("0.06048"))
        self.assertEqual(eval_a.layer_results[0][1].exterior, Exterior.FACTORY_NEW)
        self.assertEqual(eval_a.final_outcomes[0].exact_wear, Decimal("0.07008"))
        self.assertEqual(eval_a.final_outcomes[0].exterior, Exterior.MINIMAL_WEAR)

        # 方案 B：第 10 件 MAG-7 磨损 0.0592
        slot_b = WearSlotSpec(
            dict_key=mag7.dict_key,
            min_float=Decimal("0"),
            max_float=Decimal("0.37"),
            wear=Decimal("0.0592"),
        )
        eval_b = propagate_multilayer_wear(layers, layer1_target_slot=slot_b)
        self.assertEqual(eval_b.layer_results[0][0].exact_wear, Decimal("0.06456"))
        self.assertEqual(eval_b.layer_results[0][0].exterior, Exterior.FACTORY_NEW)
        self.assertEqual(eval_b.layer_results[0][1].exact_wear, Decimal("0.05952"))
        self.assertEqual(eval_b.layer_results[0][1].exterior, Exterior.FACTORY_NEW)
        self.assertEqual(eval_b.final_outcomes[0].exact_wear, Decimal("0.06992"))
        self.assertEqual(eval_b.final_outcomes[0].exterior, Exterior.FACTORY_NEW)

        # 跨层阈值反推：必须严格 < 0.0629 才能使最终 M4A1 卡进崭新 (< 0.07)
        threshold = solve_layer1_critical_wear(
            layers=layers,
            target_slot_min_float=Decimal("0"),
            target_slot_max_float=Decimal("0.37"),
            target_boundary=Decimal("0.07"),
        )
        self.assertTrue(threshold.feasible)
        self.assertEqual(threshold.critical_slot_wear, Decimal("0.0629"))

        # 单件最高可接受采购价（Max Acceptable Bid）对比测试
        # 假设 M4A1 崭新净回款 ¥2600，略磨净回款 ¥1400；其余 9 件 MAG-7 + 9 件 SG553 总成本 ¥2500
        def payout_by_ext(ev):
            return (
                Decimal("2600.00")
                if ev.final_outcomes[0].exterior == Exterior.FACTORY_NEW
                else Decimal("1400.00")
            )

        bid_rows = evaluate_candidate_bids(
            layers=layers,
            target_slot_dict_key=mag7.dict_key,
            target_slot_min_float=Decimal("0"),
            target_slot_max_float=Decimal("0.37"),
            candidates=[
                CandidateSlotListing("cand_fn_good", Platform.UU, Decimal("0.0592"), Decimal("75.00"), label="低磨0.0592"),
                CandidateSlotListing("cand_fn_high", Platform.BUFF, Decimal("0.0620"), Decimal("100.00"), label="卡线0.0620"),
                CandidateSlotListing("cand_mw_trap", Platform.C5, Decimal("0.0666"), Decimal("45.00"), label="超线0.0666"),
            ],
            other_total_expected_cost=Decimal("2500.00"),
            downstream_expected_payout_fn=payout_by_ext,
            preferred_exterior=Exterior.FACTORY_NEW,
        )
        by_id = {r.listing_uid: r for r in bid_rows}
        self.assertEqual(by_id["cand_fn_good"].max_acceptable_bid, Decimal("100.00"))
        self.assertEqual(by_id["cand_fn_good"].decision, "优先")
        self.assertEqual(by_id["cand_fn_high"].max_acceptable_bid, Decimal("100.00"))
        self.assertEqual(by_id["cand_fn_high"].decision, "备选")
        # 0.0666 导致二层跌入略磨，最高可接受采购价暴跌至 -1100，果断放弃
        self.assertEqual(by_id["cand_mw_trap"].max_acceptable_bid, Decimal("-1100.00"))
        self.assertEqual(by_id["cand_mw_trap"].decision, "放弃")

    # ------------------------------------------------------------------
    # 验收算例 3：多层分支概率传递、峰值资金隔离与 Buy-vs-Craft 跳层剪枝
    # ------------------------------------------------------------------

    def test_case3_branch_prob_peak_cash_isolation_and_skip_layer(self) -> None:
        # 第 2 层：需补购现金 ¥100，100% 产出终态净回款 ¥300
        layer2 = CraftStageSpec(
            stage_id="L2",
            input_cash_cost=Decimal("100.00"),
            input_total_cost=Decimal("100.00"),
            cooldown_days=7,
            outcomes=(
                OutcomeBranchSpec(
                    branch_id="final_red",
                    dict_key="M4A1 消音版|普通|紧迫危机",
                    label="终态隐秘 (FN)",
                    exact_wear=Decimal("0.065"),
                    branch_probability=Fraction(1, 1),
                    sell_value=Decimal("300.00"),
                    sell_platform=Platform.BUFF,
                    estimated_exit_days=3,
                ),
            ),
        )

        # 第 1 层：花费 ¥50，30% 出分支 A（进入第 2 层），70% 出分支 B（直接卖出 ¥40）
        def make_layer1(direct_buy_a: Decimal | None) -> CraftStageSpec:
            return CraftStageSpec(
                stage_id="L1",
                input_cash_cost=Decimal("50.00"),
                input_total_cost=Decimal("50.00"),
                cooldown_days=7,
                outcomes=(
                    OutcomeBranchSpec(
                        branch_id="branch_A",
                        dict_key="SG 553|普通|玩命职场",
                        label="中间保密 A (30%)",
                        exact_wear=Decimal("0.05952"),
                        branch_probability=Fraction(3, 10),
                        sell_value=Decimal("80.00"),
                        sell_platform=Platform.BUFF,
                        next_craft_stage=layer2,
                        direct_market_buy_cost=direct_buy_a,
                        direct_market_buy_platform=Platform.UU if direct_buy_a else None,
                    ),
                    OutcomeBranchSpec(
                        branch_id="branch_B",
                        dict_key="FN57|普通|坠落危险",
                        label="中间保密 B (70%)",
                        exact_wear=Decimal("0.06456"),
                        branch_probability=Fraction(7, 10),
                        sell_value=Decimal("40.00"),
                        sell_platform=Platform.C5,
                        estimated_exit_days=2,
                    ),
                ),
            )

        # 情景 3a：市场直购价 ¥180 较贵（跳层净利 300 - 280 = +20 < 底层合成 +38），不跳层
        stage_craft = make_layer1(direct_buy_a=Decimal("180.00"))
        plan_craft = evaluate_multistage_tree(stage_craft, plan_id="case3_craft")

        self.assertFalse(plan_craft.skipped_lower_layer)
        # 严守红线 #3：30% 分支补购 ¥100 -> 期望补购成本 ¥30，但峰值需备补购现金仍为 ¥100！
        self.assertEqual(plan_craft.expected_topup_cost, Decimal("30.00"))
        self.assertEqual(plan_craft.peak_topup_cash, Decimal("100.00"))
        # 期望总成本 = 50 + 30 = 80；峰值需备现金 = 50 + 100 = 150
        self.assertEqual(plan_craft.expected_total_cost, Decimal("80.00"))
        self.assertEqual(plan_craft.peak_cash_required, Decimal("150.00"))
        # 期望净回款 = 0.30*300 + 0.70*40 = 118；期望净利 = 38
        self.assertEqual(plan_craft.expected_net_payout, Decimal("118.00"))
        self.assertEqual(plan_craft.expected_net_profit, Decimal("38.00"))

        # 验证压力测试与双回撤临界点
        stress = run_stress_test(stage_craft, base_plan=plan_craft)
        self.assertEqual(len(stress.scenarios), 5)
        # 资金占用天数：0.30*(7+7+3) + 0.70*(7+2) = 5.1 + 6.3 = 11.40 天，峰值 17 天
        self.assertEqual(stress.expected_lockup_days, Decimal("11.40"))
        self.assertEqual(stress.peak_lockup_days, 17)
        # 盈亏平衡回撤：终态目标回款 90，总净利 38 -> 38/90 = 42.22%
        self.assertEqual(stress.breakeven_max_drawdown_pct, Decimal("42.22"))
        # 策略翻转回撤：分支 A craft_value=200 vs sell_value=80，下游产出 300 -> (200-80)/300 = 40.00%
        self.assertEqual(stress.strategy_flip_drawdown_pct, Decimal("40.00"))

        # 情景 3b：调低中间产物 A 市场直购价至 ¥140（跳层净利 300 - 240 = +60 > +38），自动触发跳层外购！
        stage_skip = make_layer1(direct_buy_a=Decimal("140.00"))
        plan_skip = evaluate_multistage_tree(stage_skip, plan_id="case3_skip")
        self.assertTrue(plan_skip.skipped_lower_layer)
        self.assertEqual(plan_skip.nodes[0].chosen_action, NodeAction.SKIP_BUY)
        self.assertEqual(plan_skip.expected_total_cost, Decimal("240.00"))
        self.assertEqual(plan_skip.expected_net_payout, Decimal("300.00"))
        self.assertEqual(plan_skip.expected_net_profit, Decimal("60.00"))
        self.assertEqual(plan_skip.peak_cash_required, Decimal("240.00"))

        # 增量重算测试：将情景 3a 中间产物 A 的直购价通过 MarketDeltaEvent 降至 ¥140，验证秒级翻转
        delta_res = apply_market_delta(
            root_stage=stage_craft,
            base_plan=plan_craft,
            event=MarketDeltaEvent(
                event_type="new_listing_price",
                dict_key="SG 553|普通|玩命职场",
                new_unit_price=Decimal("140.00"),
                new_platform=Platform.ECO,
            ),
        )
        self.assertTrue(delta_res.updated_plan.skipped_lower_layer)
        self.assertEqual(delta_res.profit_delta, Decimal("22.00"))
        self.assertTrue(len(delta_res.affected_node_ids) >= 1)

    # ------------------------------------------------------------------
    # 双向搜索 + SQLite 二期四张扩展表持久化验证
    # ------------------------------------------------------------------

    def test_bidirectional_search_and_sqlite_persistence(self) -> None:
        mag7_sku = self.dictionary.lookup_sku("MAG-7|普通|棱彩阶梯", Exterior.FACTORY_NEW)
        fn57_sku = self.dictionary.lookup_sku("FN57|普通|坠落危险", Exterior.FACTORY_NEW)
        sg553_sku = self.dictionary.lookup_sku("SG 553|普通|玩命职场", Exterior.FACTORY_NEW)
        self.assertIsNotNone(mag7_sku)
        self.assertIsNotNone(fn57_sku)
        self.assertIsNotNone(sg553_sku)
        assert mag7_sku and fn57_sku and sg553_sku

        listings = [
            MarketListing("m1", mag7_sku.sku_id, Platform.UU, Decimal("12.00"), Decimal("0.0444"), available_qty=15),
            MarketListing("m2", mag7_sku.sku_id, Platform.BUFF, Decimal("13.00"), Decimal("0.0444"), available_qty=15),
            MarketListing("f1", fn57_sku.sku_id, Platform.BUFF, Decimal("160.00"), Decimal("0.05"), available_qty=5, recent_turnover=30),
            MarketListing("s1", sg553_sku.sku_id, Platform.BUFF, Decimal("150.00"), Decimal("0.05"), available_qty=5, recent_turnover=25),
        ]

        back_plans = search_backward_from_target(
            target_dict_key="FN57|普通|坠落危险",
            dictionary=self.dictionary,
            listings=listings,
            target_exterior=Exterior.FACTORY_NEW,
            top_k=3,
        )
        self.assertGreaterEqual(len(back_plans), 1)
        self.assertGreater(back_plans[0].tree_plan.expected_net_profit, Decimal("0"))

        fwd_plans = search_forward_from_supply(
            anchor_dict_key="MAG-7|普通|棱彩阶梯",
            anchor_wear=Decimal("0.0444"),
            dictionary=self.dictionary,
            listings=listings,
            top_k=3,
        )
        self.assertGreaterEqual(len(fwd_plans), 1)

        # 验证 SQLite 二期四表读写
        repo = TradeUpRepository(":memory:")
        try:
            repo.insert_platform_listings(
                [
                    {
                        "listing_uid": lst.listing_uid,
                        "snapshot_id": "snap_p2",
                        "sku_id": lst.sku_id,
                        "platform": lst.platform.value,
                        "exact_wear": str(lst.exact_wear) if lst.exact_wear is not None else None,
                        "unit_price": str(lst.unit_price),
                        "available_qty": lst.available_qty,
                        "buyer_fee_rate": str(lst.buyer_fee_rate),
                        "seller_fee_rate": str(lst.effective_seller_fee_rate),
                        "recent_turnover": lst.recent_turnover,
                        "observed_at": "2026-12-18T12:00:00Z",
                    }
                    for lst in listings
                ]
            )
            saved_listings = repo.list_platform_listings(snapshot_id="snap_p2")
            self.assertEqual(len(saved_listings), 4)

            best = back_plans[0]
            repo.save_tree_plan_bundle(
                plan_row={
                    "plan_id": best.plan_id,
                    "direction": best.direction,
                    "dict_fingerprint": self.dictionary.fingerprint,
                    "expected_total_cost": str(best.tree_plan.expected_total_cost),
                    "expected_net_payout": str(best.tree_plan.expected_net_payout),
                    "expected_net_profit": str(best.tree_plan.expected_net_profit),
                    "peak_cash_required": str(best.tree_plan.peak_cash_required),
                    "expected_lockup_days": str(best.stress_report.expected_lockup_days),
                    "annualized_turnover_roi": str(best.stress_report.annualized_turnover_roi),
                    "breakeven_max_drawdown_pct": str(best.stress_report.breakeven_max_drawdown_pct),
                    "strategy_flip_drawdown_pct": (
                        str(best.stress_report.strategy_flip_drawdown_pct)
                        if best.stress_report.strategy_flip_drawdown_pct is not None
                        else None
                    ),
                    "stress_scenarios_json": json.dumps(
                        [
                            {
                                "scenario_name": sc.scenario_name,
                                "expected_net_profit": str(sc.expected_net_profit),
                            }
                            for sc in best.stress_report.scenarios
                        ],
                        ensure_ascii=False,
                    ),
                    "created_at": "2026-12-18T12:00:00Z",
                },
                node_rows=[
                    {
                        "plan_id": best.plan_id,
                        "node_id": n.node_id,
                        "parent_node_id": n.parent_node_id,
                        "depth": n.depth,
                        "dict_key": n.dict_key,
                        "exact_wear_decimal": str(n.exact_wear) if n.exact_wear is not None else None,
                        "reach_prob_num": n.reach_probability.numerator,
                        "reach_prob_den": n.reach_probability.denominator,
                        "sell_value": str(n.sell_value) if n.sell_value is not None else None,
                        "substitute_value": str(n.substitute_value) if n.substitute_value is not None else None,
                        "craft_value": str(n.craft_value) if n.craft_value is not None else None,
                        "hold_value": str(n.hold_value) if n.hold_value is not None else None,
                        "chosen_action": n.chosen_action.value,
                        "node_peak_cash": str(n.node_peak_cash),
                    }
                    for n in best.tree_plan.nodes
                ],
                allocation_rows=[
                    {
                        "plan_id": best.plan_id,
                        "node_id": best.tree_plan.nodes[0].node_id,
                        "slot_no": idx,
                        "source_type": a.source_type,
                        "platform": a.platform.value if a.platform else None,
                        "asset_id": a.asset_id,
                        "listing_uid": a.listing_uid,
                        "exact_wear": str(a.exact_wear) if a.exact_wear is not None else None,
                        "current_price": str(a.unit_cost),
                        "max_acceptable_bid": None,
                        "decision_tag": "优先",
                    }
                    for idx, a in enumerate(best.sourcing.optimal_mixed_plan.allocations, start=1)
                ],
            )

            bundle = repo.get_tree_plan_bundle(best.plan_id)
            self.assertEqual(bundle["plan"]["plan_id"], best.plan_id)
            self.assertEqual(len(bundle["nodes"]), len(best.tree_plan.nodes))
            self.assertGreaterEqual(len(bundle["allocations"]), 1)
        finally:
            repo.close()

    def test_web_planner_overview_endpoint(self) -> None:
        import http.client
        import tempfile
        import threading
        from cs2_tradeup.domain import PriceQuote
        from cs2_tradeup.web.server import create_web_server

        with tempfile.TemporaryDirectory() as tmp:
            server, ctx = create_web_server(
                host="127.0.0.1",
                port=0,
                db_path=Path(tmp) / "p2.db",
                filters_path=Path(tmp) / "filters.json",
            )
            # 在测试临时库写入真实 SKU 的最小报价（绝不使用 server.py 硬编码假数据）
            repo = ctx.open_repo()
            try:
                quotes = []
                for dk, price in (
                    ("MAG-7|普通|棱彩阶梯", Decimal("12.00")),
                    ("FN57|普通|坠落危险", Decimal("160.00")),
                    ("SG 553|普通|玩命职场", Decimal("150.00")),
                ):
                    sku = ctx.dd.lookup_sku(dk, Exterior.FACTORY_NEW)
                    if sku is not None:
                        quotes.append(
                            PriceQuote(
                                sku_id=sku.sku_id,
                                platform=Platform.BUFF,
                                quoted_at="2026-12-19T00:00:00+00:00",
                                lowest_ask=price,
                                highest_bid=price - Decimal("1.00"),
                                on_sale_count=20,
                                buy_order_count=10,
                                recent_turnover=15,
                                data_source="unit_test_seed",
                            )
                        )
                        quotes.append(
                            PriceQuote(
                                sku_id=sku.sku_id,
                                platform=Platform.UU,
                                quoted_at="2026-12-19T00:00:00+00:00",
                                lowest_ask=price - Decimal("0.50"),
                                highest_bid=price - Decimal("1.20"),
                                on_sale_count=15,
                                buy_order_count=8,
                                recent_turnover=12,
                                data_source="unit_test_seed",
                            )
                        )
                repo.insert_price_quotes(quotes)
            finally:
                repo.close()

            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                conn.request("GET", "/api/planner/search-options")
                r_opt = conn.getresponse()
                self.assertEqual(r_opt.status, 200)
                opt_data = json.loads(r_opt.read().decode("utf-8"))
                self.assertIn("inventory_assets", opt_data)
                self.assertIn("hot_targets", opt_data)

                conn.request("GET", "/api/catalog/search?q=FN57")
                r_cat = conn.getresponse()
                self.assertEqual(r_cat.status, 200)
                cat_data = json.loads(r_cat.read().decode("utf-8"))
                self.assertTrue(len(cat_data["items"]) >= 1)

                conn.request(
                    "POST",
                    "/api/planner/search",
                    body=json.dumps(
                        {
                            "direction": "backward",
                            "target_query": "FN57|普通|坠落危险",
                            "target_exterior": "崭新出厂",
                            "include_cross_collection": True,
                            "top_k": 5,
                        }
                    ),
                    headers={"Content-Type": "application/json"},
                )
                r_srch = conn.getresponse()
                self.assertEqual(r_srch.status, 200)
                srch_data = json.loads(r_srch.read().decode("utf-8"))
                self.assertTrue(srch_data["ok"])
                self.assertGreaterEqual(len(srch_data["candidates"]), 1)
                first_rvid = srch_data["candidates"][0]["recipe_version_id"]

                conn.request("GET", f"/api/planner/recipe-analysis?recipe_version_id={first_rvid}")
                r_ana = conn.getresponse()
                self.assertEqual(r_ana.status, 200)
                ana_data = json.loads(r_ana.read().decode("utf-8"))
                self.assertTrue(ana_data["ok"])
                self.assertEqual(ana_data["recipe_version_id"], first_rvid)
                self.assertEqual(len(ana_data["sourcing"]["rows"]), 5)  # 4单平台 + 跨平台混合
                self.assertEqual(len(ana_data["stress"]["scenarios"]), 5)
                self.assertIn("c5_covered", ana_data["sourcing"])

                conn.request("GET", f"/api/planner/overview?recipe_version_id={first_rvid}")
                r_ov = conn.getresponse()
                self.assertEqual(r_ov.status, 200)
                ov_data = json.loads(r_ov.read().decode("utf-8"))
                self.assertEqual(ov_data["recipe_version_id"], first_rvid)
                conn.close()
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
