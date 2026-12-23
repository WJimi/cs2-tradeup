"""三期实盘适配层离线确定性回归测试：BUFF 库存解析、大商契约、四平台分表索引、大盘情绪与买卖价差退出成本模型。"""

from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from decimal import Decimal
from pathlib import Path

from cs2_tradeup.adapters.buff_inventory import (
    import_whale_inventory_payload,
    parse_buff_inventory_api_payload,
)
from cs2_tradeup.dictionary import DataDictionary
from cs2_tradeup.domain import Exterior, Platform, PriceQuote
from cs2_tradeup.storage import TradeUpRepository
from cs2_tradeup.valuation.market_sentiment import (
    analyze_sku_exit_cost,
    is_tradeup_relevant_index,
    parse_csqaq_current_data_payload,
)
from cs2_tradeup.web.server import _fmt_full_wear, create_web_server


class TestLiveAdaptersAndLinkedTree(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.dd = DataDictionary.load()

    def test_buff_inventory_parser_and_whale_contract(self) -> None:
        fn57 = self.dd.lookup_sku("FN57|普通|坠落危险", Exterior.FACTORY_NEW)
        self.assertIsNotNone(fn57)
        assert fn57 is not None
        buff_gid = fn57.platform_ids[Platform.BUFF]

        mock_buff_payload = {
            "code": "OK",
            "data": {
                "items": [
                    {
                        "goods_id": buff_gid,
                        "tradable": True,
                        "tradable_cooldown": 1798000000,
                        "buy_price": "155.5",
                        "asset_info": {
                            "assetid": "BUFF_ASSET_9901",
                            "paintwear": "0.04215",
                            "info": {"paintseed": 661},
                        },
                    }
                ],
                "goods_infos": {
                    buff_gid: {
                        "name": fn57.full_name,
                        "market_hash_name": fn57.market_hash_name,
                    }
                },
            },
        }

        assets, matched = parse_buff_inventory_api_payload(
            payload=mock_buff_payload,
            dictionary=self.dd,
            snapshot_id="snap_buff_1",
            observed_at="2026-12-18T12:00:00Z",
            account_id="my_buff_main",
        )
        self.assertEqual(len(assets), 1)
        self.assertEqual(matched, 1)
        self.assertEqual(assets[0].sku_id, fn57.sku_id)
        self.assertAlmostEqual(assets[0].paint_wear or 0.0, 0.04215, places=5)
        self.assertEqual(assets[0].paint_seed, 661)

        # 大商库存表契约写入与查询
        repo = TradeUpRepository(":memory:")
        try:
            res = import_whale_inventory_payload(
                {
                    "whale_id": "whale_001",
                    "label": "头部大商A",
                    "steam_id": "76561198000000001",
                    "items": [
                        {
                            "asset_id": "W_1001",
                            "buff_goods": buff_gid,
                            "wear": "0.0312",
                            "unit_price": "160.00",
                            "change_type": "buy_in",
                        }
                    ],
                },
                repo,
                self.dd,
            )
            self.assertEqual(res["inserted"], 1)
            self.assertEqual(res["matched_sku"], 1)
            whale_view = repo.list_whale_inventory("whale_001")
            self.assertEqual(len(whale_view["accounts"]), 1)
            self.assertEqual(len(whale_view["items"]), 1)
            self.assertEqual(whale_view["items"][0]["change_type"], "buy_in")
        finally:
            repo.close()

    def test_four_platform_tables_cross_index_sentiment_and_exit_spread(self) -> None:
        mag7 = self.dd.lookup_sku("MAG-7|普通|棱彩阶梯", Exterior.FACTORY_NEW)
        self.assertIsNotNone(mag7)
        assert mag7 is not None

        repo = TradeUpRepository(":memory:")
        try:
            repo.sync_dictionary(self.dd)
            ts = "2026-12-18T12:00:00Z"
            quotes = [
                PriceQuote(mag7.sku_id, Platform.BUFF, ts, Decimal("166.00"), Decimal("153.00"), 39, 6, 40),
                PriceQuote(mag7.sku_id, Platform.UU, ts, Decimal("157.43"), Decimal("137.00"), 30, 5, 35),
                PriceQuote(mag7.sku_id, Platform.C5, ts, Decimal("160.28"), Decimal("150.00"), 46, 4, 20),
                PriceQuote(mag7.sku_id, Platform.ECO, ts, Decimal("162.00"), Decimal("145.00"), 12, 2, 10),
            ]
            repo.insert_price_quotes(quotes)

            counts = repo.get_platform_quote_table_counts()
            self.assertEqual(counts["BUFF"], 1)
            self.assertEqual(counts["UU"], 1)
            self.assertEqual(counts["C5"], 1)
            self.assertEqual(counts["ECO"], 1)
            self.assertEqual(counts["CROSS_INDEX"], 1)

            idx = repo.list_cross_platform_best_prices(hot_tier="hot")
            self.assertEqual(len(idx), 1)
            self.assertEqual(idx[0]["best_buy_platform"], "UU")
            self.assertEqual(idx[0]["best_buy_price"], "157.43")

            # 单款买卖价差与求购秒退退出成本
            ex = analyze_sku_exit_cost(quotes[0])
            self.assertEqual(ex.spread_abs, Decimal("13.00"))
            self.assertEqual(ex.normal_sell_net, Decimal("161.85"))
            self.assertEqual(ex.instant_exit_net, Decimal("149.18"))
            self.assertEqual(ex.instant_exit_discount_pct, Decimal("7.83"))

            # 大盘情绪解析与落库
            sent = parse_csqaq_current_data_payload(
                {
                    "code": 200,
                    "data": {
                        "sub_index_data": [
                            {"id": 1, "name": "饰品指数", "name_key": "init", "market_index": 1219.0, "chg_num": 13.01, "chg_rate": 1.08},
                            {"id": 2, "name": "租赁指数", "name_key": "lease", "market_index": 645.9, "chg_num": 11.89, "chg_rate": 1.88},
                        ]
                    },
                }
            )
            self.assertEqual(sent.sentiment_regime, "温和偏多")
            self.assertEqual(sent.sentiment_score, Decimal("63.0"))
        finally:
            repo.close()

    def test_linked_candidate_recipe_tree_api(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server, _ = create_web_server(
                host="127.0.0.1",
                port=0,
                db_path=Path(tmp) / "linked.db",
                filters_path=Path(tmp) / "filters.json",
            )
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("GET", "/api/candidates")
                c_data = json.loads(conn.getresponse().read().decode("utf-8"))
                self.assertGreaterEqual(len(c_data["candidates"]), 1)
                rvid = c_data["candidates"][0]["recipe_version_id"]

                conn.request("GET", f"/api/planner/recipe-tree?recipe_version_id={rvid}&wear_override=0.05")
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                t_data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(t_data["ok"])
                self.assertGreaterEqual(len(t_data["nodes"]), 2)
                self.assertEqual(len(t_data["stress"]["scenarios"]), 5)

                # 验证多品质阶梯收藏品树、裁剪与拖拽配比生成候选配方
                conn.request("GET", "/api/collections")
                colls_data = json.loads(conn.getresponse().read().decode("utf-8"))
                self.assertGreaterEqual(len(colls_data["collections"]), 80)

                conn.request(
                    "POST",
                    "/api/planner/collection-tree",
                    body=json.dumps(
                        {
                            "collections": ["2021 殒命大厦收藏品"],
                            "pruned_keys": [],
                            "custom_slots": {"FN57|普通|坠落危险": 10},
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                ct_resp = conn.getresponse()
                self.assertEqual(ct_resp.status, 200)
                ct_data = json.loads(ct_resp.read().decode("utf-8"))
                self.assertTrue(ct_data["ok"])
                # 2021 殒命大厦具备 消费->工业->军规->受限->保密->隐秘 共 6 阶品质
                self.assertEqual(len(ct_data["tiers"]), 6)
                self.assertGreaterEqual(len(ct_data["tree_recipes"]), 1)
                conn.close()
            finally:
                server.shutdown()
                server.server_close()

    def test_full_wear_precision_and_noise_index_filtering(self) -> None:
        # 严禁将 0.29462626576423645 截断为 0.2946
        self.assertEqual(_fmt_full_wear(0.29462626576423645), "0.29462626576423645")
        self.assertFalse(is_tradeup_relevant_index("探员指数"))
        self.assertFalse(is_tradeup_relevant_index("印花指数"))
        self.assertTrue(is_tradeup_relevant_index("百元主战"))


    def test_buff_cooldown_untradable_and_execution_pipeline_tables(self) -> None:
        """验证真实 BUFF state=6/tradable_time 保护期、state=2 服役勋章不可交易，以及 5 阶段锁单执行表。"""
        from cs2_tradeup.adapters.buff_inventory import parse_buff_inventory_api_payload
        from cs2_tradeup.engine.eligibility import EligibilityCode, check_asset_eligibility
        from cs2_tradeup.storage.repository import TradeUpRepository

        dd = self.dd
        payload = {
            "code": "OK",
            "data": {
                "items": [
                    {
                        "assetid": "9990001",
                        "goods_id": "1133262",
                        "name": "P2000 | 防滑胶带 (破损不堪)",
                        "market_hash_name": "P2000 | Grip Tape (Well-Worn)",
                        "contextid": 16,
                        "state": 6,
                        "state_text": "保护期中",
                        "cool_down_type": 1,
                        "tradable": False,
                        "tradable_time": 1797825600,
                        "tradable_text": "1天19小时",
                        "buy_price": 76,
                        "asset_info": {"assetid": "9990001", "paintwear": "0.4135987162590027"},
                    },
                    {
                        "assetid": "9990002",
                        "goods_id": "999999",
                        "name": "2026 Service Medal",
                        "market_hash_name": "2026 Service Medal",
                        "contextid": 2,
                        "state": 2,
                        "state_text": "不可出售",
                        "cool_down_type": 0,
                        "tradable": False,
                        "tradable_time": None,
                        "asset_info": {"assetid": "9990002", "paintwear": ""},
                    },
                ],
                "goods_infos": {},
            },
        }
        assets, _ = parse_buff_inventory_api_payload(
            payload, dd, snapshot_id="t_snap", observed_at="2026-12-19T08:00:00+00:00"
        )
        self.assertEqual(len(assets), 2)
        d0 = check_asset_eligibility(assets[0], dd, reference_time="2026-12-19T08:00:00+00:00")
        d1 = check_asset_eligibility(assets[1], dd, reference_time="2026-12-19T08:00:00+00:00")
        self.assertEqual(d0.code, EligibilityCode.COOLDOWN_LOCKED)
        self.assertEqual(d0.asset.tradable_after, "2026-12-21T04:00:00+00:00")
        self.assertEqual(d1.code, EligibilityCode.NOT_TRADABLE)
        self.assertFalse(d1.eligible)

        # 测试 5 阶段锁单执行表 CRUD
        repo = TradeUpRepository(":memory:")
        try:
            repo.upsert_locked_listing(
                {
                    "order_id": "ORD-T1",
                    "slot_no": 1,
                    "sku_id": "P2000|普通|防滑胶带|破损不堪",
                    "dict_key": "P2000|普通|防滑胶带",
                    "platform": "BUFF",
                    "goods_id": "1133262",
                    "sell_order_id": "4202199856-BACE-166244602",
                    "asset_id": "54831000966",
                    "exact_wear": "0.4084179997444153",
                    "paint_seed": 634,
                    "listing_price": "0.72",
                }
            )
            lst = repo.list_locked_listings("ORD-T1")
            self.assertEqual(len(lst), 1)
            self.assertEqual(lst[0]["exact_wear"], "0.4084179997444153")
            repo.update_locked_listing_status("ORD-T1", "4202199856-BACE-166244602", "FOLLOWED", "", "2026-12-19T08:10:00+00:00")
            self.assertEqual(repo.list_locked_listings("ORD-T1")[0]["watch_status"], "FOLLOWED")
            repo.upsert_order_execution_state("ORD-T1", {"stage": "CRAFTED", "actual_outcome_wear": "0.0699234"})
            repo.upsert_order_execution_state("ORD-T1", {"stage": "SOLD", "actual_sell_net": "98.50"})
            st = repo.get_order_execution_state("ORD-T1")
            self.assertEqual(st["stage"], "SOLD")
            self.assertEqual(st["actual_outcome_wear"], "0.0699234")
            self.assertEqual(st["actual_sell_net"], "98.50")
            repo.delete_locked_listing("ORD-T1", 1)
            self.assertEqual(len(repo.list_locked_listings("ORD-T1")), 0)
        finally:
            repo.close()

    def test_whale_intel_diff_unlock_calendar_and_float_trace(self) -> None:
        """验证蒸馏自 CS2OP 的事件卫生分类、解禁日历与精确磨损溯源。"""
        from cs2_tradeup.storage.repository import TradeUpRepository
        from cs2_tradeup.valuation.whale_intel import (
            build_unlock_calendar,
            classify_inventory_diff_events,
            trace_exact_float_provenance,
        )

        prev = [
            {"asset_id": "a1", "full_name": "AK-47 | 燃料喷射器", "tradable": False, "tradable_after": "2026-12-25T00:00:00+00:00"},
            {"asset_id": "a2", "full_name": "M4A4 | 主机", "tradable": True, "tradable_after": None},
            {"asset_id": "a3", "full_name": "P2000 | 防滑胶带", "tradable": False, "tradable_after": "2026-12-21T04:00:00+00:00"},
        ]
        curr = [
            # a1 disappeared inside CD -> REVERSED_CD
            # a2 disappeared unlocked -> SELL_OR_STORE
            {"asset_id": "a3", "full_name": "P2000 | 防滑胶带", "tradable": True, "tradable_after": None},  # CD_UNLOCKED
            {"asset_id": "a4", "full_name": "AWP | 二西莫夫", "tradable": False, "tradable_after": "2026-12-26T00:00:00+00:00"},  # BUY_CD
            {"asset_id": "a5", "full_name": "USP | 脑洞大开", "tradable": True, "tradable_after": None},  # CRAFT_OR_WITHDRAW
        ]
        evs = {e["asset_id"]: e["event_type"] for e in classify_inventory_diff_events(prev, curr, "2026-12-22T00:00:00+00:00")}
        self.assertEqual(evs["a1"], "REVERSED_CD")
        self.assertEqual(evs["a2"], "SELL_OR_STORE")
        self.assertEqual(evs["a3"], "CD_UNLOCKED")
        self.assertEqual(evs["a4"], "BUY_CD")
        self.assertEqual(evs["a5"], "CRAFT_OR_WITHDRAW")

        repo = TradeUpRepository(":memory:")
        try:
            repo.conn.execute(
                """INSERT INTO inventory_items(
                    snapshot_id, observed_at, source, account_id, context_id, asset_id, sku_id, full_name,
                    paint_wear_decimal, paint_seed, tradable, tradable_after, acquired_cost, source_verified,
                    eligibility_code, eligibility_reason
                ) VALUES ('s1', '2026-12-19T08:00:00+00:00', 'buff_playwright', 'acc', '730_16', '777', 'sku', 'P2000 | 防滑胶带',
                    '0.4135987162590027', 634, 0, '2026-12-21T04:00:00+00:00', '0.76', 1, 'COOLDOWN_LOCKED', '保护期中')"""
            )
            repo.conn.commit()
            cal = build_unlock_calendar(repo, days=8, reference_time="2026-12-19T08:00:00+00:00")
            self.assertEqual(cal["total_upcoming"], 1)
            day_21 = [d for d in cal["days"] if d["date"] == "2026-12-21"][0]
            self.assertEqual(day_21["count"], 1)
            tr = trace_exact_float_provenance(repo, "0.4135", paint_seed=634)
            self.assertTrue(tr["ok"])
            self.assertEqual(tr["count"], 1)
            self.assertEqual(tr["matches"][0]["exact_wear"], "0.4135987162590027")
        finally:
            repo.close()


if __name__ == "__main__":
    unittest.main()
