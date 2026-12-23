"""《接手需求》第五节全部 8 个离线验收场景端到端独立断言测试。

所有预期值均在测试中按游戏规则与数学公式独立写出，无需真实采购、联网或登录。
"""

from __future__ import annotations

import unittest
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

from cs2_tradeup.adapters import parse_csqaq_good_info_dict
from cs2_tradeup.dictionary import DataDictionary
from cs2_tradeup.domain import (
    Category,
    Exterior,
    InventoryAsset,
    MarketSku,
    PaintEntry,
    Platform,
    PriceQuote,
    Rarity,
    StarMappingEntry,
)
from cs2_tradeup.engine import (
    EligibilityCode,
    MaterialSlot,
    evaluate_tradeup_contract,
)
from cs2_tradeup.storage import (
    DuplicateAssetInSnapshotError,
    FilterConditionSnapshot,
    TradeUpRepository,
)
from cs2_tradeup.valuation import (
    persist_valuation_as_candidate,
    search_candidate_recipes,
    valuate_contract,
)


def _build_mini_5in1_dictionary() -> DataDictionary:
    """构造用于验收场景 4（五合一 3+2，非凡池分别为 2 种和 4 种且共享 1 把刀）的隔离合成字典。"""
    painted = {
        "AK-47|普通|甲箱隐秘": PaintEntry(
            csv_line=1,
            item_type="AK-47",
            category=Category.NORMAL,
            nickname="甲箱隐秘",
            rarity=Rarity.COVERT,
            raw_min_float=0.0,
            raw_max_float=1.0,
            raw_min_str="0",
            raw_max_str="1",
            exterior_csqaq_ids={},
            collection="合成甲武器箱",
            canonical_min_float=0.0,
            canonical_max_float=1.0,
        ),
        "M4A4|普通|乙箱隐秘": PaintEntry(
            csv_line=2,
            item_type="M4A4",
            category=Category.NORMAL,
            nickname="乙箱隐秘",
            rarity=Rarity.COVERT,
            raw_min_float=0.0,
            raw_max_float=1.0,
            raw_min_str="0",
            raw_max_str="1",
            exterior_csqaq_ids={},
            collection="合成乙武器箱",
            canonical_min_float=0.0,
            canonical_max_float=1.0,
        ),
    }
    knife_defs = [
        ("蝴蝶刀（★）", "渐变之色"),  # 两箱共享刀
        ("蝴蝶刀（★）", "屠夫"),  # 仅甲箱
        ("爪子刀（★）", "多普勒"),  # 仅乙箱
        ("爪子刀（★）", "虎牙"),  # 仅乙箱
        ("M9 刺刀（★）", "传说"),  # 仅乙箱
    ]
    skus: dict[str, MarketSku] = {}
    for idx, (ktype, knick) in enumerate(knife_defs, start=10):
        dk = f"{ktype}|普通|{knick}"
        painted[dk] = PaintEntry(
            csv_line=idx,
            item_type=ktype,
            category=Category.NORMAL,
            nickname=knick,
            rarity=Rarity.EXTRAORDINARY,
            raw_min_float=0.0,
            raw_max_float=0.08,
            raw_min_str="0",
            raw_max_str="0.08",
            exterior_csqaq_ids={},
            collection="",
            canonical_min_float=0.0,
            canonical_max_float=0.08,
        )
        sku_id = f"{dk}|崭新出厂"
        skus[sku_id] = MarketSku(
            sku_id=sku_id,
            csv_line=idx,
            dict_key=dk,
            item_type=ktype,
            category=Category.NORMAL,
            nickname=knick,
            exterior=Exterior.FACTORY_NEW,
            is_vanilla=False,
            full_name=f"{ktype} | {knick} (崭新出厂)",
            market_hash_name=f"★ {ktype} | {knick} (Factory New)",
            platform_ids={p: str(idx * 10 + i) for i, p in enumerate(Platform)},
            remark="",
        )

    star_map = [
        # 合成甲武器箱：2 种刀（含共享刀「蝴蝶刀（★）|渐变之色」）
        StarMappingEntry(1, "蝴蝶刀（★）", "渐变之色", "合成甲武器箱", False),
        StarMappingEntry(2, "蝴蝶刀（★）", "屠夫", "合成甲武器箱", False),
        # 合成乙武器箱：4 种刀（含共享刀「蝴蝶刀（★）|渐变之色」）
        StarMappingEntry(3, "蝴蝶刀（★）", "渐变之色", "合成乙武器箱", False),
        StarMappingEntry(4, "爪子刀（★）", "多普勒", "合成乙武器箱", False),
        StarMappingEntry(5, "爪子刀（★）", "虎牙", "合成乙武器箱", False),
        StarMappingEntry(6, "M9 刺刀（★）", "传说", "合成乙武器箱", False),
    ]
    return DataDictionary(
        dict_dir=Path("."),
        file_hashes={},
        fingerprint="synthetic-mini-5in1",
        painted_by_key=painted,
        vanilla_by_type={},
        star_mappings=star_map,
        skus_by_id=skus,
        collection_details=[],
    )


class TestAcceptanceEightScenarios(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.dd = DataDictionary.load()

    def test_scenario_1_same_sku_same_wear_distinct_assets_and_duplicate_detection(self) -> None:
        """场景 1（同款同磨损）：SG 553 反例两不同资产编号独立保留；选走一件另一件仍可用；同快照同号报错。"""
        repo = TradeUpRepository(":memory:")
        repo.sync_dictionary(self.dd)

        sg_sku = self.dd.lookup_sku_by_platform_id(Platform.BUFF, "1133097")
        assert sg_sku is not None
        asset_a = InventoryAsset(
            snapshot_id="snap-1",
            observed_at="2026-12-18T12:00:00+08:00",
            source="steam",
            account_id="user1",
            context_id="730_2",
            asset_id="53013162251",
            sku_id=sg_sku.sku_id,
            full_name=sg_sku.full_name,
            paint_seed=836,
            paint_wear=0.29462626576423645,
            paint_wear_hex="0x3E96D941",
            acquired_cost=Decimal("1.00"),
        )
        asset_b = InventoryAsset(
            snapshot_id="snap-1",
            observed_at="2026-12-18T12:00:00+08:00",
            source="steam",
            account_id="user1",
            context_id="730_2",
            asset_id="54280752204",
            sku_id=sg_sku.sku_id,
            full_name=sg_sku.full_name,
            paint_seed=552,
            paint_wear=0.29462626576423645,
            paint_wear_hex="0x3E96D941",
            acquired_cost=Decimal("1.00"),
        )

        # 1) 同一快照放入两件同款同磨损不同资产编号，库存保留两件且均可选
        res = repo.record_inventory_snapshot([asset_a, asset_b], self.dd)
        self.assertEqual(len(res), 2)
        self.assertTrue(all(r.eligible for r in res))

        # 2) 只认领占用其中一件（asset_a）进采购单，另一件（asset_b）仍保持可用
        slots = [MaterialSlot(dict_key=sg_sku.dict_key, wear_hex="0x3E96D941", asset=asset_a, unit_cost=Decimal("1.00"), is_owned=True)] + [
            MaterialSlot(dict_key=sg_sku.dict_key, wear="0.25", unit_cost=Decimal("1.00"))
            for _ in range(9)
        ]
        ev = evaluate_tradeup_contract(slots, self.dd)
        val = valuate_contract(ev, self.dd, {})
        cond = FilterConditionSnapshot("c-sg", "2026-12-18T12:00:00+08:00")
        hit = persist_valuation_as_candidate(repo, self.dd, cond, val)
        repo.adopt_recipe_as_purchase_order(
            order_id="ORD-SG-1",
            recipe_version_id=hit.recipe_version_id,
            adopted_at="2026-12-18T12:01:00+08:00",
            claimed_assets=[asset_a],
        )

        after_claim = repo.list_snapshot_inventory("snap-1", self.dd)
        by_id = {r.asset.asset_id: r for r in after_claim}
        self.assertFalse(by_id["53013162251"].eligible)
        self.assertEqual(by_id["53013162251"].code, EligibilityCode.CLAIMED_BY_ORDER)
        self.assertTrue(by_id["54280752204"].eligible)
        self.assertEqual(by_id["54280752204"].code, EligibilityCode.ELIGIBLE)

        # 3) 同一快照重复同一资产编号应立即报告重复错误
        with self.assertRaises(DuplicateAssetInSnapshotError):
            repo.record_inventory_snapshot([asset_b], self.dd)
        repo.close()

    def test_scenario_2_eligibility_scope_and_ineligible_reasons(self) -> None:
        """场景 2（资格范围）：冷却涂装武器、无高一级产物池涂装武器、无涂装原版刀均留在库存中并各自显示原因。"""
        repo = TradeUpRepository(":memory:")
        repo.sync_dictionary(self.dd)

        cooldown_item = InventoryAsset(
            snapshot_id="snap-2",
            observed_at="2026-12-18T12:00:00+08:00",
            source="steam",
            account_id="u1",
            context_id="730_2",
            asset_id="ITEM-COOL",
            full_name="FN57 | 坠落危险 (久经沙场)",
            paint_wear=0.20,
            tradable=False,
            tradable_after="2026-12-24T12:00:00+08:00",
        )
        no_pool_item = InventoryAsset(
            snapshot_id="snap-2",
            observed_at="2026-12-18T12:00:00+08:00",
            source="steam",
            account_id="u1",
            context_id="730_2",
            asset_id="ITEM-NOPOOL",
            full_name="AK-47 | X 射线 (久经沙场)",  # 浩劫收藏品隐秘，无非凡池
            paint_wear=0.22,
            tradable=True,
        )
        vanilla_knife = InventoryAsset(
            snapshot_id="snap-2",
            observed_at="2026-12-18T12:00:00+08:00",
            source="steam",
            account_id="u1",
            context_id="730_2",
            asset_id="ITEM-VANILLA",
            full_name="蝴蝶刀（★）",
            tradable=True,
        )

        repo.record_inventory_snapshot(
            [cooldown_item, no_pool_item, vanilla_knife],
            self.dd,
            reference_time="2026-12-18T12:00:00+08:00",
        )
        stored = repo.list_snapshot_inventory(
            "snap-2", self.dd, reference_time="2026-12-18T12:00:00+08:00"
        )
        # 三件均保留在库存中
        self.assertEqual(len(stored), 3)
        self.assertEqual(stored[0].code, EligibilityCode.COOLDOWN_LOCKED)
        self.assertIn("冷却", stored[0].reason)
        self.assertEqual(stored[1].code, EligibilityCode.NO_HIGHER_TIER_POOL)
        self.assertIn("无高一级品质产物池", stored[1].reason)
        self.assertEqual(stored[2].code, EligibilityCode.VANILLA_NO_PAINT)
        self.assertIn("原版刀", stored[2].reason)
        repo.close()

    def test_scenario_3_ten_in_one_7_plus_3_probabilities(self) -> None:
        """场景 3（十合一）：两个互不重叠来源投入 7 件与 3 件，池分别为 4 种与 2 种 -> 4×17.5% + 2×15% = 100%。"""
        # 真实字典数据：“凤凰大行动”武器箱军规级（受限池 4 种）× 7 + 古堡激战收藏品军规级（受限池 2 种）× 3
        slots = [
            MaterialSlot(dict_key="UMP-45|普通|下士", wear="0.20") for _ in range(7)
        ] + [
            MaterialSlot(dict_key="MP9|普通|黑暗时代", wear="0.20") for _ in range(3)
        ]
        ev = evaluate_tradeup_contract(slots, self.dd)
        self.assertTrue(ev.valid)
        self.assertEqual(ev.contract_type, "10-in-1")
        self.assertEqual(len(ev.outcomes), 6)
        self.assertEqual(ev.total_probability, Fraction(1, 1))

        pcts = [o.probability_pct for o in ev.outcomes]
        self.assertEqual(pcts.count(Decimal("17.5")), 4)
        self.assertEqual(pcts.count(Decimal("15")), 2)
        self.assertEqual(sum(pcts), Decimal("100"))

    def test_scenario_4_five_in_one_shared_knife_and_stattrak_glove_rejection(self) -> None:
        """场景 4（五合一）：3+2 隐秘，池分别 2 种与 4 种且共享 1 把刀 -> 40%, 30%, 10%, 10%, 10%；全暗金遇纯手套来源拒绝。"""
        mini_dd = _build_mini_5in1_dictionary()
        slots = [
            MaterialSlot(dict_key="AK-47|普通|甲箱隐秘", wear="0.10") for _ in range(3)
        ] + [
            MaterialSlot(dict_key="M4A4|普通|乙箱隐秘", wear="0.10") for _ in range(2)
        ]
        ev = evaluate_tradeup_contract(slots, mini_dd)
        self.assertTrue(ev.valid)
        self.assertEqual(ev.contract_type, "5-in-1")
        self.assertEqual(len(ev.outcomes), 5)
        self.assertEqual(ev.total_probability, Fraction(1, 1))

        by_key = {o.spec.dict_key: o for o in ev.outcomes}
        shared = by_key["蝴蝶刀（★）|普通|渐变之色"]
        # 3/5 * 1/2 + 2/5 * 1/4 = 30% + 10% = 40%
        self.assertEqual(shared.probability, Fraction(2, 5))
        self.assertEqual(shared.probability_pct, Decimal("40"))
        self.assertEqual(len(shared.source_contributions), 2)
        self.assertEqual(
            [c.contribution_pct for c in shared.source_contributions],
            [Decimal("30"), Decimal("10")],
        )

        other_pcts = sorted(
            o.probability_pct
            for k, o in by_key.items()
            if k != "蝴蝶刀（★）|普通|渐变之色"
        )
        self.assertEqual(
            other_pcts,
            [Decimal("10"), Decimal("10"), Decimal("10"), Decimal("30")],
        )

        # 全暗金遇到只有手套的真实来源（如变革武器箱 / 命悬一线武器箱）必须拒绝配方
        st_glove_slots = [
            MaterialSlot(dict_key="AK-47|StatTrak™|一发入魂", wear="0.15")
            for _ in range(5)
        ]
        rejected = evaluate_tradeup_contract(st_glove_slots, self.dd)
        self.assertFalse(rejected.valid)
        self.assertTrue(any("手套" in e for e in rejected.errors))

    def test_scenario_5_wear_boundaries_and_exact_007_rule(self) -> None:
        """场景 5（磨损分界）：整款 0–1，目标 0–0.50，前 9 件 0.15，末件 0.15/0.06/0 -> 0.0750(略磨)/0.0705(略磨)/0.0675(崭新)，恰好 0.07 属略磨。"""
        # 真实字典数据：平面设计收藏品 MP7|普通|星盘（工业级 0–1） -> AK-47|普通|交叉渐变（军规级 0–0.5）
        cases = [
            ("0.15", Decimal("0.0750"), Exterior.MINIMAL_WEAR),
            ("0.06", Decimal("0.0705"), Exterior.MINIMAL_WEAR),
            ("0", Decimal("0.0675"), Exterior.FACTORY_NEW),
            ("0.05", Decimal("0.0700"), Exterior.MINIMAL_WEAR),  # 恰好 0.07 属略磨（无 float64 二进制漂移）
        ]
        for tenth_wear, expected_wear, expected_ext in cases:
            slots = [
                MaterialSlot(dict_key="MP7|普通|星盘", wear="0.15") for _ in range(9)
            ] + [MaterialSlot(dict_key="MP7|普通|星盘", wear=tenth_wear)]
            ev = evaluate_tradeup_contract(slots, self.dd)
            self.assertTrue(ev.valid)
            target = next(
                o for o in ev.outcomes if o.spec.dict_key == "AK-47|普通|交叉渐变"
            )
            self.assertEqual(target.predicted_wear, expected_wear)
            self.assertEqual(target.exterior, expected_ext)

            # 同时核对用户故事 #7：当末件为 0.15 时，单件替换跨 0.07 升崭新的临界磨损恰好为 < 0.05
            if tenth_wear == "0.15":
                upgrade_hints = [
                    h
                    for h in target.boundary_hints
                    if h.slot_index == 10
                    and h.target_boundary == Decimal("0.07")
                    and h.direction == "upgrade_better"
                ]
                self.assertEqual(len(upgrade_hints), 1)
                self.assertTrue(upgrade_hints[0].feasible_with_single_swap)
                self.assertEqual(upgrade_hints[0].critical_item_wear, Decimal("0.05"))

    def test_scenario_6_known_prices_2021_vertigo_fn57(self) -> None:
        """场景 6（已知价格）：2021 殒命大厦 10 件普通 FN57 坠落危险(0.20, 9元) -> M4A1 紧迫危机 100%, ≈0.345455(久经), 售价100扣2.5% -> 净回款97.50, 净收益7.50, ROI≈8.33%。"""
        slots = [
            MaterialSlot(
                dict_key="FN57|普通|坠落危险", wear="0.20", unit_cost=Decimal("9.00")
            )
            for _ in range(10)
        ]
        ev = evaluate_tradeup_contract(slots, self.dd)
        self.assertTrue(ev.valid)
        self.assertEqual(len(ev.outcomes), 1)
        only = ev.outcomes[0]
        self.assertEqual(only.spec.dict_key, "M4A1 消音版|普通|紧迫危机")
        self.assertEqual(only.probability_pct, Decimal("100"))
        self.assertAlmostEqual(float(only.predicted_wear), 19.0 / 55.0, places=9)
        self.assertEqual(round(only.predicted_wear, 6), Decimal("0.345455"))
        self.assertEqual(only.exterior, Exterior.FIELD_TESTED)
        assert only.sku is not None

        quotes = {
            (only.sku.sku_id, Platform.BUFF): PriceQuote(
                sku_id=only.sku.sku_id,
                platform=Platform.BUFF,
                quoted_at="2026-12-18T12:00:00+08:00",
                lowest_ask=Decimal("100.00"),
                on_sale_count=15,
            )
        }
        val = valuate_contract(
            contract=ev,
            dictionary=self.dd,
            quotes_by_sku_platform=quotes,
            pricing_platform=Platform.BUFF,
            seller_fee_rate=Decimal("0.025"),
        )
        self.assertTrue(val.complete_pricing)
        self.assertEqual(val.total_cost, Decimal("90.00"))
        self.assertEqual(val.expected_net_payout, Decimal("97.50"))
        self.assertEqual(val.expected_net_profit, Decimal("7.50"))
        self.assertEqual(round(val.roi_pct, 2), Decimal("8.33"))
        self.assertEqual(val.breakeven_probability_pct, Decimal("100"))

    def test_scenario_7_inventory_and_budget_shortfall(self) -> None:
        """场景 7（库存与预算）：沿用上例，已持有 2 件(@9元)，应补 8 件，待补现金 72 元，总成本仍 90 元；补买预算 71 元时明确差 1 元。"""
        repo = TradeUpRepository(":memory:")
        repo.sync_dictionary(self.dd)

        fn57_sku = self.dd.lookup_sku("FN57|普通|坠落危险", Exterior.FIELD_TESTED)
        m4_sku = self.dd.lookup_sku("M4A1 消音版|普通|紧迫危机", Exterior.FIELD_TESTED)
        assert fn57_sku and m4_sku

        repo.insert_price_quotes(
            [
                PriceQuote(
                    fn57_sku.sku_id,
                    Platform.BUFF,
                    "2026-12-18T12:00:00+08:00",
                    Decimal("9.00"),
                    on_sale_count=50,
                ),
                PriceQuote(
                    m4_sku.sku_id,
                    Platform.BUFF,
                    "2026-12-18T12:00:00+08:00",
                    Decimal("100.00"),
                    on_sale_count=10,
                ),
            ]
        )
        repo.record_inventory_snapshot(
            [
                InventoryAsset(
                    "snap-7",
                    "2026-12-18T12:00:00+08:00",
                    "synthetic",
                    "u1",
                    "730_2",
                    "OWN-1",
                    sku_id=fn57_sku.sku_id,
                    paint_wear=0.20,
                    acquired_cost=Decimal("9.00"),
                ),
                InventoryAsset(
                    "snap-7",
                    "2026-12-18T12:00:00+08:00",
                    "synthetic",
                    "u1",
                    "730_2",
                    "OWN-2",
                    sku_id=fn57_sku.sku_id,
                    paint_wear=0.20,
                    acquired_cost=Decimal("9.00"),
                ),
            ],
            self.dd,
        )

        cond = FilterConditionSnapshot(
            condition_id="cond-7",
            created_at="2026-12-18T12:00:00+08:00",
            pricing_platform=Platform.BUFF,
            seller_fee_rate=Decimal("0.025"),
            max_cash_topup=Decimal("71.00"),
            rarity=Rarity.CLASSIFIED,
            collections=("2021 殒命大厦收藏品",),
        )
        # 严格过滤预算时返回空；开启 include_over_budget=True 时返回候选并明确差 1.00 元
        strict_hits = search_candidate_recipes(
            self.dd, repo, cond, snapshot_id="snap-7", include_over_budget=False
        )
        self.assertEqual(len(strict_hits), 0)

        hits = search_candidate_recipes(
            self.dd, repo, cond, snapshot_id="snap-7", include_over_budget=True
        )
        self.assertEqual(len(hits), 1)
        v = hits[0].valuation
        self.assertEqual(v.owned_total_count, 2)
        self.assertEqual(v.need_buy_total_count, 8)
        self.assertEqual(v.owned_cost, Decimal("18.00"))
        self.assertEqual(v.cash_topup_needed, Decimal("72.00"))
        self.assertEqual(v.total_cost, Decimal("90.00"))
        self.assertFalse(v.within_cash_budget)
        self.assertEqual(v.cash_budget_shortfall, Decimal("1.00"))
        repo.close()

    def test_scenario_8_missing_price_and_27_buff_only_isolation(self) -> None:
        """场景 8（缺价与缺号）：7+3 十合一去掉一种 17.5% 产物报价，总概率仍 100%，未定价占 17.5%，完整收益待定；仅 BUFF 号的 27 款不混入跨平台比价。"""
        slots = [
            MaterialSlot(
                dict_key="UMP-45|普通|下士", wear="0.20", unit_cost=Decimal("5.00")
            )
            for _ in range(7)
        ] + [
            MaterialSlot(
                dict_key="MP9|普通|黑暗时代", wear="0.20", unit_cost=Decimal("20.00")
            )
            for _ in range(3)
        ]
        ev = evaluate_tradeup_contract(slots, self.dd)
        self.assertTrue(ev.valid)

        # 给其中 5 种产物提供报价，故意去掉第 1 种 17.5% 产物的报价
        seventeen_five_outcomes = [
            o for o in ev.outcomes if o.probability_pct == Decimal("17.5")
        ]
        dropped_sku_id = seventeen_five_outcomes[0].sku.sku_id
        quotes: dict[tuple[str, Platform], PriceQuote] = {}
        for o in ev.outcomes:
            assert o.sku is not None
            if o.sku.sku_id == dropped_sku_id:
                continue
            quotes[(o.sku.sku_id, Platform.BUFF)] = PriceQuote(
                sku_id=o.sku.sku_id,
                platform=Platform.BUFF,
                quoted_at="2026-12-18T12:00:00+08:00",
                lowest_ask=Decimal("120.00"),
                on_sale_count=20,
            )

        val = valuate_contract(
            contract=ev,
            dictionary=self.dd,
            quotes_by_sku_platform=quotes,
        )
        self.assertEqual(val.contract.total_probability, Fraction(1, 1))
        self.assertEqual(val.unpriced_probability_pct, Decimal("17.5"))
        self.assertFalse(val.complete_pricing)
        self.assertIsNone(val.expected_net_profit)
        self.assertIsNone(val.expected_net_payout)
        self.assertIsNone(val.roi)
        self.assertIsNone(val.breakeven_probability)

        # 验证仅有 BUFF 号的 27 款不会混入跨平台比价，也不会被 CSQAQ 解析器误关联
        buff_only_skus = [s for s in self.dd.skus_by_id.values() if s.is_buff_only]
        self.assertEqual(len(buff_only_skus), 27)

        # 取其中一款「M4A1 消音版|普通|紧迫危机」之外的真实 BUFF-only 款（如 CZ75 自动手枪|普通|毒镖 破损不堪，BUFF=34311）
        poison_ww = self.dd.lookup_sku_by_platform_id(Platform.BUFF, "34311")
        assert poison_ww is not None and poison_ww.is_buff_only
        # 即使伪造含 market_hash_name 的 CSQAQ 数据包，适配器也绝不为其生成跨平台报价
        parsed = parse_csqaq_good_info_dict(
            {
                "market_hash_name": poison_ww.market_hash_name,
                "buff_sell_price": 50.0,
                "buff_sell_num": 3,
                "yyyp_sell_price": 48.0,
                "yyyp_sell_num": 2,
            },
            self.dd,
            "2026-12-18T12:00:00+08:00",
        )
        self.assertEqual(parsed, [])


if __name__ == "__main__":
    unittest.main()
