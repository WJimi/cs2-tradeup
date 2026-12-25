"""统一 4 层决策引擎、M2 小时级 OHLC 增量归档、CSQAQ 监控异动解析与库存三态诊断单测。"""

from __future__ import annotations

import unittest
from decimal import Decimal

from cs2_tradeup.adapters.csqaq_monitor import (
    load_hold_signals_map,
    parse_monitor_task_list_payload,
    parse_task_recent_deltas,
)
from cs2_tradeup.dictionary.loader import DataDictionary
from cs2_tradeup.domain import Category, Exterior, InventoryAsset, Platform, PriceQuote, Rarity
from cs2_tradeup.planner.decision_context import DecisionContext
from cs2_tradeup.planner.ladder import (
    diagnose_inventory_for_workbench,
    recommend_budget_ladders,
)
from cs2_tradeup.storage.repository import TradeUpRepository


class UnifiedEngineAndM2Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.dd = DataDictionary.load()

    def test_m2_change_delta_dedup_and_hourly_ohlc_rollup(self) -> None:
        repo = TradeUpRepository(":memory:")
        self.addCleanup(repo.close)
        repo.sync_dictionary(self.dd)

        sample_sku = next(iter(self.dd.skus_by_id.values())).sku_id
        q1 = PriceQuote(
            sku_id=sample_sku,
            platform=Platform.BUFF,
            quoted_at="2026-12-25T10:05:00+00:00",
            lowest_ask=Decimal("12.50"),
            highest_bid=Decimal("11.80"),
            on_sale_count=50,
            buy_order_count=12,
            data_source="csqaq_api",
        )
        # 同一小时内价格与求购完全未变的重复采样 -> 不应膨胀 item_price_quotes，但应更新热表时间与 OHLC sample_count
        q2_same = PriceQuote(
            sku_id=sample_sku,
            platform=Platform.BUFF,
            quoted_at="2026-12-25T10:25:00+00:00",
            lowest_ask=Decimal("12.50"),
            highest_bid=Decimal("11.80"),
            on_sale_count=48,
            buy_order_count=14,
            data_source="csqaq_api",
        )
        # 同一小时内价格上涨 -> 应写入 item_price_quotes 并刷新 OHLC max_ask / close_ask
        q3_changed = PriceQuote(
            sku_id=sample_sku,
            platform=Platform.BUFF,
            quoted_at="2026-12-25T10:45:00+00:00",
            lowest_ask=Decimal("13.20"),
            highest_bid=Decimal("12.10"),
            on_sale_count=40,
            buy_order_count=18,
            data_source="firepulse_api",
        )

        repo.insert_price_quotes([q1])
        repo.insert_price_quotes([q2_same])
        cnt_after_dup = repo.conn.execute(
            "SELECT COUNT(*) FROM item_price_quotes WHERE sku_id = ? AND platform = 'BUFF'",
            (sample_sku,),
        ).fetchone()[0]
        self.assertEqual(cnt_after_dup, 1, "未发生价格/求购变化的重复快照不应追加膨胀 item_price_quotes")

        hot_ts = repo.conn.execute(
            "SELECT quoted_at FROM price_quotes_buff WHERE sku_id = ?",
            (sample_sku,),
        ).fetchone()[0]
        self.assertEqual(hot_ts, "2026-12-25T10:25:00+00:00", "热表 quoted_at 必须刷新至最新采样时刻")

        repo.insert_price_quotes([q3_changed])
        cnt_after_chg = repo.conn.execute(
            "SELECT COUNT(*) FROM item_price_quotes WHERE sku_id = ? AND platform = 'BUFF'",
            (sample_sku,),
        ).fetchone()[0]
        self.assertEqual(cnt_after_chg, 2)

        ohlc = repo.get_hourly_ohlc(sample_sku, Platform.BUFF)
        self.assertEqual(len(ohlc), 1)
        self.assertEqual(ohlc[0]["min_ask"], "12.50")
        self.assertEqual(ohlc[0]["max_ask"], "13.20")
        self.assertEqual(ohlc[0]["close_ask"], "13.20")
        self.assertEqual(ohlc[0]["close_bid"], "12.10")
        self.assertEqual(ohlc[0]["sample_count"], 3)

    def test_csqaq_monitor_parser_and_tradeup_burn_inference(self) -> None:
        tasks_payload = {
            "code": 200,
            "data": {
                "list": [
                    {
                        "id": 101,
                        "steam_id": "76561198000000001",
                        "steam_name": "WhaleAlpha",
                        "amount": 950,
                        "sum_value": "128500.5",
                        "traded_at": "2026-12-25 14:00:00",
                        "subs": 42,
                        "snapshot_id": 8801,
                    }
                ]
            },
        }
        tasks = parse_monitor_task_list_payload(tasks_payload)
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["task_id"], 101)
        self.assertEqual(tasks[0]["subs_count"], 42)

        # 构造 2021 殒命大厦收藏品：受限 -10 件 (卖/存) + 保密 +1 件 (CD恢复/冷却新增) -> 自动识别 10 件炼金消耗
        mag7_sku = self.dd.lookup_sku("MAG-7|普通|棱彩阶梯", Exterior.FACTORY_NEW)
        sg_sku = self.dd.lookup_sku("SG 553|普通|玩命职场", Exterior.FACTORY_NEW)
        self.assertIsNotNone(mag7_sku)
        self.assertIsNotNone(sg_sku)

        recent_payload = {
            "code": 200,
            "data": {
                "snapshot_id": 8802,
                "list": [
                    {
                        "good_id": mag7_sku.platform_ids[Platform.CSQAQ],
                        "type_name": "卖/存",
                        "num": 25,
                    },
                    {
                        "good_id": sg_sku.platform_ids[Platform.CSQAQ],
                        "type_name": "CD恢复",
                        "num": 2,
                    },
                ],
            },
        }
        snap_id, flow = parse_task_recent_deltas(recent_payload, self.dd)
        self.assertEqual(snap_id, 8802)
        self.assertEqual(flow[mag7_sku.sku_id]["sell_or_store_7d_qty"], 25)
        self.assertEqual(flow[mag7_sku.sku_id]["inferred_tradeup_burn_7d_qty"], 20)
        self.assertEqual(flow[sg_sku.sku_id]["cd_recover_7d_qty"], 2)

        repo = TradeUpRepository(":memory:")
        self.addCleanup(repo.close)
        repo.upsert_whale_sku_flow_7d([{"sku_id": mag7_sku.sku_id, **flow[mag7_sku.sku_id]}])
        qmap = {
            (mag7_sku.sku_id, Platform.BUFF): PriceQuote(
                sku_id=mag7_sku.sku_id,
                platform=Platform.BUFF,
                quoted_at="2026-12-25T12:00:00+00:00",
                lowest_ask=Decimal("100.00"),
                highest_bid=Decimal("92.00"),
                on_sale_count=80,
                buy_order_count=30,
                data_source="firepulse_api",
            )
        }
        hold_map = load_hold_signals_map(repo, qmap)
        self.assertIn(mag7_sku.sku_id, hold_map)
        mult, reason = hold_map[mag7_sku.sku_id].estimate_7d_hold_multiplier(DecisionContext())
        self.assertGreater(mult, Decimal("1.00"))
        self.assertIn("炼金消耗活跃", reason)

    def test_4_layer_general_dp_and_inventory_diagnosis(self) -> None:
        # 使用 2021 殒命大厦收藏品构造 4 层阶梯（消费级 -> 工业级 -> 军规级 -> 受限 -> 保密），验证 4L 精确求解与峰值备金约束
        coll = "2021 殒命大厦收藏品"
        qmap: dict[tuple[str, Platform], PriceQuote] = {}
        tier_prices = {
            Rarity.CONSUMER: (Decimal("1.00"), Decimal("0.90")),
            Rarity.INDUSTRIAL: (Decimal("1.50"), Decimal("1.35")),
            Rarity.MIL_SPEC: (Decimal("3.00"), Decimal("2.70")),
            Rarity.RESTRICTED: (Decimal("8.00"), Decimal("7.20")),
            Rarity.CLASSIFIED: (Decimal("180.00"), Decimal("165.00")),
        }
        for pe in self.dd.painted_by_key.values():
            if pe.collection != coll or pe.category != Category.NORMAL or pe.rarity not in tier_prices:
                continue
            ask_p, bid_p = tier_prices[pe.rarity]
            for ext in Exterior:
                sku = self.dd.lookup_sku(pe.dict_key, ext)
                if sku is None:
                    continue
                qmap[(sku.sku_id, Platform.BUFF)] = PriceQuote(
                    sku_id=sku.sku_id,
                    platform=Platform.BUFF,
                    quoted_at="2026-12-25T14:00:00+00:00",
                    lowest_ask=ask_p,
                    highest_bid=bid_p,
                    on_sale_count=100,
                    buy_order_count=25,
                    data_source="firepulse_api",
                )

        # 峰值现金 = L1(10*1=10) + L2(9*1.5=13.5) + L3(9*3=27) + L4(9*8=72) = ¥122.50
        ctx_4l = DecisionContext(
            budget_cny=Decimal("150"),
            buff_only=True,
            max_layers=4,
            max_collections=1,
            as_of_time="2026-12-25T15:00:00+00:00",
        )
        res = recommend_budget_ladders(
            dictionary=self.dd,
            qmap=qmap,
            budget_cny=Decimal("150"),
            max_results=20,
            include_cross_pool=False,
            ctx=ctx_4l,
        )
        self.assertTrue(res["ok"])
        depths = {c["chain_depth"] for c in res["chains"]}
        self.assertIn(4, depths, f"应生成真实 4 层阶梯链，实际深度集合: {depths}")
        chain_4l = next(c for c in res["chains"] if c["chain_depth"] == 4)
        self.assertEqual(chain_4l["cooldown_days"], 28)
        self.assertEqual(Decimal(chain_4l["peak_cash"]), Decimal("122.50"))
        self.assertEqual(len(chain_4l["stages"]), 4)
        for step_i in (1, 2, 3):
            self.assertTrue(chain_4l["stages"][step_i]["slots"][0]["is_carried"])

        # 验证库存三态诊断：持有一件受限材料时，补 9 件 (¥72) 冲 ¥180 保密产物 -> 必须判定为 CRAFT (优先入炉) 并附带完整 stages
        owned_sku = self.dd.lookup_sku("MAG-7|普通|棱彩阶梯", Exterior.FIELD_TESTED)
        self.assertIsNotNone(owned_sku)
        owned_asset = InventoryAsset(
            snapshot_id="snap-test",
            observed_at="2026-12-25T14:00:00+00:00",
            source="buff",
            account_id="personal",
            context_id="730_2",
            asset_id="ASSET-VERTIGO-001",
            sku_id=owned_sku.sku_id,
            dict_key=owned_sku.dict_key,
            full_name=owned_sku.full_name,
            paint_wear=0.18123456789,
            tradable=True,
            acquired_cost=Decimal("8.00"),
        )
        diag = diagnose_inventory_for_workbench(
            dictionary=self.dd,
            qmap=qmap,
            available_inventory=[owned_asset],
            ctx=ctx_4l,
        )
        self.assertTrue(diag["ok"])
        self.assertEqual(diag["craft_count"], 1)
        d0 = diag["diagnostics"][0]
        self.assertEqual(d0["action"], "CRAFT")
        self.assertEqual(d0["action_zh"], "优先入炉")
        self.assertEqual(len(d0["stages"]), 1)
        self.assertEqual(len(d0["stages"][0]["slots"]), 10)
        self.assertTrue(d0["stages"][0]["slots"][0]["is_owned"])
        self.assertIn("0.18123456789", d0["stages"][0]["slots"][0]["wear"])


if __name__ == "__main__":
    unittest.main()
