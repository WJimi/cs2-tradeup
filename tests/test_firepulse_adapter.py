from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

from cs2_tradeup.adapters.firepulse import (
    _pick_matching_search_hit,
    parse_firepulse_detail_payload,
    parse_firepulse_updated_at,
)
from cs2_tradeup.dictionary.loader import DataDictionary
from cs2_tradeup.domain import Platform
from cs2_tradeup.storage.repository import TradeUpRepository


class TestFirepulseAdapterAndFreshness(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.dd = DataDictionary.load()

    def test_parse_detail_payload_filters_platforms_and_preserves_real_timestamp(self) -> None:
        sku = next(
            s for s in self.dd.skus_by_id.values()
            if not s.is_buff_only and s.valid_platform_id(Platform.UU) and s.valid_platform_id(Platform.C5) and s.valid_platform_id(Platform.ECO)
        )
        detail = {
            "id": 123456789,
            "total_supply": 9840,
            "updated_at": 1798203751,
            "platforms": [
                {"name": "Steam", "sell_price": 8.56, "sell_count": 46, "buy_price": 0, "buy_count": 0},
                {"name": "IGXE", "sell_price": 9.0, "sell_count": 13, "buy_price": 6.5, "buy_count": 7},
                {"name": "BUFF", "sell_price": 8.83, "sell_count": 48, "buy_price": 6.5, "buy_count": 7},
                {"name": "悠悠有品", "sell_price": 7.95, "sell_count": 58, "buy_price": 7.4, "buy_count": 6},
                {"name": "C5GAME", "sell_price": 6.97, "sell_count": 45, "buy_price": 6.7, "buy_count": 3},
                {"name": "ECOSteam", "sell_price": 7.08, "sell_count": 154, "buy_price": 5.9, "buy_count": 15},
            ],
        }
        qs, supply, q_at = parse_firepulse_detail_payload(detail, sku)
        plats = {q.platform for q in qs}
        self.assertEqual(plats, {Platform.BUFF, Platform.UU, Platform.C5, Platform.ECO})
        self.assertEqual(supply, 9840)
        self.assertTrue(q_at.startswith("2026-12-25T"))
        buff_q = next(q for q in qs if q.platform == Platform.BUFF)
        self.assertEqual(buff_q.lowest_ask, Decimal("8.83"))
        self.assertEqual(buff_q.highest_bid, Decimal("6.5"))
        self.assertEqual(buff_q.on_sale_count, 48)
        self.assertEqual(buff_q.buy_order_count, 7)
        self.assertIsNone(buff_q.recent_turnover)  # total_supply 不冒充成交量
        self.assertEqual(buff_q.data_source, "firepulse_api")

    def test_buff_only_isolation_and_exact_hash_match(self) -> None:
        buff_only_sku = next(s for s in self.dd.skus_by_id.values() if s.is_buff_only)
        detail = {
            "updated_at": 1798203751,
            "platforms": [
                {"name": "BUFF", "sell_price": 10.0, "sell_count": 5, "buy_price": 8.0, "buy_count": 2},
                {"name": "悠悠有品", "sell_price": 9.0, "sell_count": 5, "buy_price": 7.0, "buy_count": 2},
            ],
        }
        qs, _, _ = parse_firepulse_detail_payload(detail, buff_only_sku)
        self.assertEqual([q.platform for q in qs], [Platform.BUFF])

        sku = self.dd.skus_by_id["新星|普通|香肠地狱|战痕累累"]
        hits = [
            {"id": "111", "market_hash_name": "Nova | Toy Soldier (Battle-Scarred)", "name": "x"},
            {"id": "222", "market_hash_name": "Nova | Wurst Hölle (Battle-Scarred)", "name": "新星 | 香肠地狱 (战痕累累)"},
        ]
        self.assertEqual(_pick_matching_search_hit(hits, sku), "222")
        self.assertTrue(parse_firepulse_updated_at(1798203751, "fallback").startswith("2026-12-25"))

    def test_sync_state_quota_ledger_and_honest_index_timestamp(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = TradeUpRepository(Path(td) / "test.db")
            repo.sync_dictionary(self.dd)
            try:
                repo.set_sync_state("csqaq_rolling_page", "17")
                self.assertEqual(repo.get_sync_state("csqaq_rolling_page"), "17")
                self.assertEqual(repo.increment_api_quota("firepulse", 3), 3)
                self.assertEqual(repo.increment_api_quota("firepulse", 2), 5)
                repo.upsert_firepulse_id("新星|普通|香肠地狱|战痕累累", "999888", "Nova | Wurst Hölle (Battle-Scarred)")
                self.assertEqual(repo.get_firepulse_id("新星|普通|香肠地狱|战痕累累"), "999888")

                sku = self.dd.skus_by_id["新星|普通|香肠地狱|战痕累累"]
                old_ts = "2026-12-18T14:55:24+00:00"
                qs, _, _ = parse_firepulse_detail_payload(
                    {
                        "updated_at": old_ts,
                        "platforms": [{"name": "BUFF", "sell_price": 0.81, "sell_count": 100, "buy_price": 0.62, "buy_count": 20}],
                    },
                    sku,
                    fallback_iso=old_ts,
                )
                repo.insert_price_quotes(qs)
                idx_ts = repo.conn.execute(
                    "SELECT updated_at FROM cross_platform_best_prices WHERE sku_id = ?",
                    (sku.sku_id,),
                ).fetchone()[0]
                self.assertEqual(idx_ts, old_ts)
                fr = repo.get_quote_freshness_summary(stale_hours=24)
                self.assertEqual(fr["stale_24h"], 1)
                self.assertEqual(fr["firepulse_used_today"], 5)
                self.assertEqual(fr["sync_cursor_page"], 17)
            finally:
                repo.close()


if __name__ == "__main__":
    unittest.main()
