"""自动汰换阶梯链生成器离线确定性测试（阈值断点 / 帕累托前沿 / 跨层反推 / 跳层剪枝 / 防舍入垫）。"""

from __future__ import annotations

import unittest
from decimal import Decimal
from fractions import Fraction
from itertools import combinations_with_replacement

from cs2_tradeup.dictionary.loader import DataDictionary
from cs2_tradeup.domain import Exterior, Platform, PriceQuote, Rarity
from cs2_tradeup.engine.contract import MaterialSlot
from cs2_tradeup.planner.ladder import (
    BlendCandidate,
    FLOAT32_SAFETY_PAD,
    _solve_optimal_blend_for_tau,
    build_pareto_frontier,
    compute_normalized_breakpoints,
    compute_reverse_slot_ceilings,
    generate_optimal_ladder,
    recommend_budget_ladders,
)


class TestLadderGenerator(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.dd = DataDictionary.load()

    def test_breakpoints_partition_exact_fractions(self) -> None:
        # M4A1 紧迫危机 [0, 0.80] -> 0.07/0.80 = 7/80, 0.15/0.80 = 3/16, 0.38/0.80 = 19/40, 0.45/0.80 = 9/16
        bps = compute_normalized_breakpoints([(Decimal("0"), Decimal("0.80"))])
        self.assertEqual(
            bps,
            [
                Fraction(7, 80),
                Fraction(3, 16),
                Fraction(19, 40),
                Fraction(9, 16),
                Fraction(1, 1),
            ],
        )

    def test_pareto_frontier_prunes_dominated_and_matches_bruteforce_blend(self) -> None:
        raw = [
            BlendCandidate("a", "s1", "超低磨贵", "c", Rarity.CLASSIFIED, Exterior.FACTORY_NEW, Decimal("0"), Decimal("0.50"), Decimal("0.02"), Decimal("100"), "BUFF", available_qty=10),
            BlendCandidate("b", "s2", "被支配高磨高价", "c", Rarity.CLASSIFIED, Exterior.FACTORY_NEW, Decimal("0"), Decimal("0.50"), Decimal("0.05"), Decimal("120"), "BUFF", available_qty=10),
            BlendCandidate("c", "s3", "性价比中磨", "c", Rarity.CLASSIFIED, Exterior.MINIMAL_WEAR, Decimal("0"), Decimal("0.50"), Decimal("0.10"), Decimal("40"), "UU", available_qty=10),
            BlendCandidate("d", "s4", "廉价高磨垫子", "c", Rarity.CLASSIFIED, Exterior.FIELD_TESTED, Decimal("0"), Decimal("0.50"), Decimal("0.25"), Decimal("10"), "C5", available_qty=10),
        ]
        frontier = build_pareto_frontier(raw)
        self.assertEqual([c.dict_key for c in frontier], ["a", "c", "d"])

        # 与穷举解严格对比（N=5, 平均磨损上限 0.09 -> avg_z < 0.18）
        tau = Fraction(18, 100)
        picked = _solve_optimal_blend_for_tau(raw, 5, tau, strict_lt=True)
        self.assertIsNotNone(picked)
        assert picked is not None
        got_cost = sum(c.unit_cost for c in picked)
        got_avg_z = sum((c.normalized_wear_fraction for c in picked), Fraction(0, 1)) / 5
        self.assertLess(got_avg_z, tau)

        # 穷举验证全局最优
        best_bf = None
        for comb in combinations_with_replacement(raw, 5):
            az = sum((c.normalized_wear_fraction for c in comb), Fraction(0, 1)) / 5
            if az < tau:
                cs = sum(c.unit_cost for c in comb)
                if best_bf is None or cs < best_bf:
                    best_bf = cs
        self.assertEqual(got_cost, best_bf)

    def test_reverse_ceilings_vertigo_2layer_exact_critical_and_safety_pad(self) -> None:
        # 2021 殒命大厦 2 层算例：第 1 层 9×MAG-7(0.0444) + 1×MAG-7(0.0666) -> 传第 2 层 + 9×SG553(0.04) -> M4A1 紧迫危机
        l1_a = [MaterialSlot(dict_key="MAG-7|普通|棱彩阶梯", wear=Decimal("0.0444")) for _ in range(9)]
        l1_a.append(MaterialSlot(dict_key="MAG-7|普通|棱彩阶梯", wear=Decimal("0.0666")))
        # 第 2 层第 1 槽设为 wear=None，要求引擎从 L1 精确产物磨损动态传递（红线 #2）
        l2_a = [MaterialSlot(dict_key="SG 553|普通|玩命职场", wear=None)] + [
            MaterialSlot(dict_key="SG 553|普通|玩命职场", wear=Decimal("0.04")) for _ in range(9)
        ]

        res_a = compute_reverse_slot_ceilings(
            layers_slots=[l1_a, l2_a],
            dictionary=self.dd,
            target_outcome_dict_key="M4A1 消音版|普通|紧迫危机",
            target_exterior=Exterior.FACTORY_NEW,
            safety_pad=FLOAT32_SAFETY_PAD,
            carried_count_per_layer=[0, 1],
        )
        self.assertTrue(res_a.ok)
        self.assertFalse(res_a.meets_target)
        self.assertEqual(res_a.current_final_wear, "0.07008")
        self.assertEqual(res_a.current_final_exterior, "略有磨损")
        # 第 1 层第 10 槽临界必须精确为 0.0629，扣 1e-5 安全垫为 0.06289
        slot10 = res_a.layer_ceilings[0][9]
        self.assertEqual(slot10.wear_cap_raw, "0.0629")
        self.assertEqual(slot10.wear_cap_safe, "0.06289")
        self.assertEqual(slot10.status, "OVER")

        # 压线情形：0.062895（理论 < 0.0629，但距边界 < 1e-5 -> 必须告警 TIGHT）
        l1_tight = list(l1_a[:9]) + [MaterialSlot(dict_key="MAG-7|普通|棱彩阶梯", wear=Decimal("0.062895"))]
        res_t = compute_reverse_slot_ceilings(
            layers_slots=[l1_tight, l2_a],
            dictionary=self.dd,
            target_outcome_dict_key="M4A1 消音版|普通|紧迫危机",
            target_exterior=Exterior.FACTORY_NEW,
            safety_pad=FLOAT32_SAFETY_PAD,
        )
        self.assertTrue(res_t.meets_target)
        self.assertEqual(res_t.layer_ceilings[0][9].status, "TIGHT")

        # 安全达标：0.0592 -> 最终磨损 0.06992（崭新）
        l1_b = list(l1_a[:9]) + [MaterialSlot(dict_key="MAG-7|普通|棱彩阶梯", wear=Decimal("0.0592"))]
        res_b = compute_reverse_slot_ceilings(
            layers_slots=[l1_b, l2_a],
            dictionary=self.dd,
            target_outcome_dict_key="M4A1 消音版|普通|紧迫危机",
            target_exterior=Exterior.FACTORY_NEW,
            safety_pad=FLOAT32_SAFETY_PAD,
        )
        self.assertTrue(res_b.meets_target)
        self.assertEqual(res_b.current_final_wear, "0.06992")
        self.assertEqual(res_b.current_final_exterior, "崭新出厂")
        self.assertEqual(res_b.layer_ceilings[0][9].status, "OK")

    def test_generate_optimal_ladder_skip_buy_and_no_double_minus(self) -> None:
        # 构造 2021 殒命大厦确定性行情：
        # 1) 受限层（MAG-7 便宜且低磨）合成 FN57 成本极低 vs FN57 市价 1500（应当提示从上层自合? 或反之）
        qmap: dict[tuple[str, Platform], PriceQuote] = {}
        ts = "2026-12-19T00:00:00+00:00"

        def put_q(dk: str, ext: Exterior, plat: Platform, ask: str, qty: int = 20, bid_cnt: int = 10) -> None:
            sku = self.dd.lookup_sku(dk, ext)
            assert sku is not None
            qmap[(sku.sku_id, plat)] = PriceQuote(
                sku_id=sku.sku_id, platform=plat, quoted_at=ts,
                lowest_ask=Decimal(ask), highest_bid=Decimal(ask) * Decimal("0.9"),
                on_sale_count=qty, buy_order_count=bid_cnt, recent_turnover=50,
                data_source="unit_test",
            )

        # 保密材料 FN57（市场直购 ¥100 vs 另一场景）
        put_q("FN57|普通|坠落危险", Exterior.FACTORY_NEW, Platform.BUFF, "100.00")
        put_q("FN57|普通|坠落危险", Exterior.MINIMAL_WEAR, Platform.BUFF, "90.00")
        put_q("SG 553|普通|玩命职场", Exterior.FACTORY_NEW, Platform.UU, "120.00")
        # 终态隐秘 M4A1
        put_q("M4A1 消音版|普通|紧迫危机", Exterior.FACTORY_NEW, Platform.BUFF, "900.00")
        put_q("M4A1 消音版|普通|紧迫危机", Exterior.MINIMAL_WEAR, Platform.BUFF, "400.00")
        # 低层受限材料（每件 ¥30 -> 10 件 ¥300，远高于直购 FN57 ¥100，应触发 skip_buy=True！）
        put_q("MAG-7|普通|棱彩阶梯", Exterior.FACTORY_NEW, Platform.BUFF, "30.00")
        put_q("P250|普通|数字架构师", Exterior.FACTORY_NEW, Platform.BUFF, "35.00")
        put_q("加利尔 AR|普通|警告！", Exterior.FACTORY_NEW, Platform.BUFF, "40.00")

        res = generate_optimal_ladder(
            dictionary=self.dd,
            qmap=qmap,
            target_dict_key="M4A1 消音版|普通|紧迫危机",
            target_exterior=Exterior.FACTORY_NEW,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["target_exterior"], "崭新出厂")
        self.assertNotIn("¥-", res["decision_headline"])
        self.assertIsNotNone(res["lower_check"])
        self.assertTrue(res["lower_check"]["skip_buy"])
        self.assertEqual(res["lower_check"]["mode_badge"], "建议直接买")
        # 确认 UI 文案不包含晦涩术语
        joined = str(res["decision_headline"]) + " ".join(res["notes"])
        for jargon in ("帕累托", "仿射", "贝尔曼", "τ", "下凸包络"):
            self.assertNotIn(jargon, joined)

        # 反例验证 1：若低层材料极便宜（每件 ¥2 -> 10 件 ¥20），且顶层卖出价不足以覆盖补购（900 < 9*120 + 980），
        # 就算低层合出 FN57 也应直接卖掉而非硬上顶层，所以对“做顶层”仍返回 skip_buy=True（绝不谎报自合更优）
        put_q("FN57|普通|坠落危险", Exterior.FACTORY_NEW, Platform.BUFF, "1000.00")
        put_q("MAG-7|普通|棱彩阶梯", Exterior.FACTORY_NEW, Platform.BUFF, "2.00")
        put_q("P250|普通|数字架构师", Exterior.FACTORY_NEW, Platform.BUFF, "2.00")
        put_q("加利尔 AR|普通|警告！", Exterior.FACTORY_NEW, Platform.BUFF, "2.00")
        res_sell_mid = generate_optimal_ladder(
            dictionary=self.dd,
            qmap=qmap,
            target_dict_key="M4A1 消音版|普通|紧迫危机",
            target_exterior=Exterior.FACTORY_NEW,
        )
        self.assertTrue(res_sell_mid["ok"])
        self.assertTrue(res_sell_mid["lower_check"]["skip_buy"])
        self.assertIn("直接卖掉", res_sell_mid["lower_check"]["mode_reason"])

        # 反例验证 2：若顶层 M4A1 紧迫危机崭新值 ¥2500，且保密材料（FN57/SG 553）直购均贵达 ¥1000、低层仅需 ¥20，
        # 则继续合成净值高于直卖且低层自合期望远超直购，真正触发「建议从上层自合」(skip_buy=False)
        put_q("FN57|普通|坠落危险", Exterior.MINIMAL_WEAR, Platform.BUFF, "1000.00")
        put_q("SG 553|普通|玩命职场", Exterior.FACTORY_NEW, Platform.UU, "1000.00")
        put_q("M4A1 消音版|普通|紧迫危机", Exterior.FACTORY_NEW, Platform.BUFF, "12000.00")
        res2 = generate_optimal_ladder(
            dictionary=self.dd,
            qmap=qmap,
            target_dict_key="M4A1 消音版|普通|紧迫危机",
            target_exterior=Exterior.FACTORY_NEW,
        )
        self.assertTrue(res2["ok"])
        self.assertIsNotNone(res2["lower_check"])
        self.assertFalse(res2["lower_check"]["skip_buy"])
        self.assertEqual(res2["lower_check"]["mode_badge"], "建议从上层自合")
        self.assertEqual(res2["summary"]["extra_cooldown_days"], 7)

    def test_conservative_exit_pricing_blocks_phantom_uu_ask(self) -> None:
        # 复现真实行情异常：BUFF 正常挂 ¥20，UU 天价虚挂 ¥499.5（0 求购）
        # _best_sell_net_for_sku 必须以最低竞争在售价（BUFF ¥20）净到手为基准，绝不被 ¥499.5 污染
        from cs2_tradeup.planner.ladder import _best_sell_net_for_sku

        sku = self.dd.lookup_sku("SG 553|普通|沙漠之花", Exterior.BATTLE_SCARRED)
        assert sku is not None
        ts = "2026-12-19T00:00:00+00:00"
        qmap = {
            (sku.sku_id, Platform.BUFF): PriceQuote(
                sku_id=sku.sku_id, platform=Platform.BUFF, quoted_at=ts,
                lowest_ask=Decimal("20.0"), highest_bid=Decimal("3.1"),
                on_sale_count=8, buy_order_count=4, recent_turnover=10, data_source="t",
            ),
            (sku.sku_id, Platform.UU): PriceQuote(
                sku_id=sku.sku_id, platform=Platform.UU, quoted_at=ts,
                lowest_ask=Decimal("499.5"), highest_bid=None,
                on_sale_count=5, buy_order_count=0, recent_turnover=0, data_source="t",
            ),
        }
        net, plat, bids = _best_sell_net_for_sku(sku.sku_id, qmap, self.dd)
        self.assertEqual(plat, Platform.BUFF)
        self.assertEqual(net, Decimal("19.500"))
        self.assertEqual(bids, 4)

    def test_recommend_budget_ladders_enforces_peak_cash_cap(self) -> None:
        qmap: dict[tuple[str, Platform], PriceQuote] = {}
        ts = "2026-12-19T00:00:00+00:00"

        def put_q(dk: str, ext: Exterior, plat: Platform, ask: str, qty: int = 20, bid_cnt: int = 10) -> None:
            sku = self.dd.lookup_sku(dk, ext)
            assert sku is not None
            qmap[(sku.sku_id, plat)] = PriceQuote(
                sku_id=sku.sku_id, platform=plat, quoted_at=ts,
                lowest_ask=Decimal(ask), highest_bid=Decimal(ask) * Decimal("0.9"),
                on_sale_count=qty, buy_order_count=bid_cnt, recent_turnover=50, data_source="t",
            )

        # 构造 2021 殒命大厦 2 层：受限(¥5×10=¥50) -> 保密(直购¥100, 补9件=¥900) -> 隐秘(¥3000)
        put_q("MAG-7|普通|棱彩阶梯", Exterior.FACTORY_NEW, Platform.BUFF, "5.00")
        put_q("FN57|普通|坠落危险", Exterior.FACTORY_NEW, Platform.BUFF, "100.00")
        put_q("SG 553|普通|玩命职场", Exterior.FACTORY_NEW, Platform.BUFF, "100.00")
        put_q("M4A1 消音版|普通|紧迫危机", Exterior.FACTORY_NEW, Platform.BUFF, "3000.00")
        put_q("M4A1 消音版|普通|紧迫危机", Exterior.MINIMAL_WEAR, Platform.BUFF, "1500.00")

        # 预算 ¥1000 >= L1(50) + L2补购(900) = ¥950 -> 应包含 2 层阶梯链且所有结果 peak_cash <= 1000
        res = recommend_budget_ladders(self.dd, qmap, Decimal("1000"), risk_mode="balanced", max_results=5)
        self.assertTrue(res["ok"])
        self.assertGreaterEqual(res["multi_layer_count"], 1)
        for ch in res["chains"]:
            self.assertLessEqual(Decimal(ch["peak_cash"]), Decimal("1000"))

        # 预算 ¥60 < ¥950 -> 仅允许 1 层（绝不允许拿期望成本偷渡预算）
        res_small = recommend_budget_ladders(self.dd, qmap, Decimal("60"), risk_mode="balanced", max_results=5)
        self.assertTrue(res_small["ok"])
        self.assertEqual(res_small["multi_layer_count"], 0)
        for ch in res_small["chains"]:
            self.assertLessEqual(Decimal(ch["peak_cash"]), Decimal("60"))


if __name__ == "__main__":
    unittest.main()
