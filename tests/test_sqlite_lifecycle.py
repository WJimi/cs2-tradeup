"""SQLite 七张逻辑表关联、字典版本一致性校验、配方版本冻结与多次采纳单件占用锁测试。"""

from __future__ import annotations

import dataclasses
import unittest
from decimal import Decimal

from cs2_tradeup.dictionary import DataDictionary
from cs2_tradeup.domain import Exterior, InventoryAsset, Platform, PriceQuote
from cs2_tradeup.engine import MaterialSlot, evaluate_tradeup_contract
from cs2_tradeup.storage import (
    AssetAlreadyClaimedError,
    DictionaryVersionMismatchError,
    FilterConditionSnapshot,
    TradeUpRepository,
)
from cs2_tradeup.valuation import persist_valuation_as_candidate, valuate_contract


class TestSqliteSevenTablesLifecycle(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.dd = DataDictionary.load()

    def test_dictionary_fingerprint_mismatch_guard(self) -> None:
        repo = TradeUpRepository(":memory:")
        repo.sync_dictionary(self.dd)

        tampered_dd = DataDictionary(
            dict_dir=self.dd.dict_dir,
            file_hashes=self.dd.file_hashes,
            fingerprint="0000000000000000000000000000000000000000000000000000000000000000",
            painted_by_key=self.dd.painted_by_key,
            vanilla_by_type=self.dd.vanilla_by_type,
            star_mappings=self.dd.star_mappings,
            skus_by_id=self.dd.skus_by_id,
            collection_details=self.dd.collection_details,
        )
        with self.assertRaises(DictionaryVersionMismatchError):
            repo.sync_dictionary(tampered_dd, allow_upgrade=False)
        repo.close()

    def test_frozen_recipe_immutability_and_exclusive_asset_claims(self) -> None:
        repo = TradeUpRepository(":memory:")
        repo.sync_dictionary(self.dd)

        fn57_sku = self.dd.lookup_sku("FN57|普通|坠落危险", Exterior.FIELD_TESTED)
        m4_sku = self.dd.lookup_sku("M4A1 消音版|普通|紧迫危机", Exterior.FIELD_TESTED)
        assert fn57_sku and m4_sku

        # 初始报价：M4A1 售价 100 元
        repo.insert_price_quotes(
            [
                PriceQuote(
                    m4_sku.sku_id,
                    Platform.BUFF,
                    "2026-12-18T10:00:00+08:00",
                    Decimal("100.00"),
                    on_sale_count=10,
                )
            ]
        )
        slots = [
            MaterialSlot(
                dict_key="FN57|普通|坠落危险", wear="0.20", unit_cost=Decimal("9.00")
            )
            for _ in range(10)
        ]
        ev = evaluate_tradeup_contract(slots, self.dd)
        val = valuate_contract(
            ev,
            self.dd,
            {(m4_sku.sku_id, Platform.BUFF): repo.get_latest_quote(m4_sku.sku_id, Platform.BUFF)},
            reference_time="2026-12-18T10:05:00+08:00",
        )
        cond = FilterConditionSnapshot("cond-freeze", "2026-12-18T10:05:00+08:00")
        hit = persist_valuation_as_candidate(repo, self.dd, cond, val)

        asset_1 = InventoryAsset(
            "snap-claim",
            "2026-12-18T10:00:00+08:00",
            "steam",
            "u1",
            "730_2",
            "ASSET-1001",
            sku_id=fn57_sku.sku_id,
            paint_wear=0.20,
            acquired_cost=Decimal("9.00"),
        )
        asset_2 = dataclasses.replace(asset_1, asset_id="ASSET-1002")
        repo.record_inventory_snapshot([asset_1, asset_2], self.dd)

        # 第一次采纳：占用 ASSET-1001
        repo.adopt_recipe_as_purchase_order(
            order_id="ORD-001",
            recipe_version_id=hit.recipe_version_id,
            adopted_at="2026-12-18T10:10:00+08:00",
            claimed_assets=[asset_1],
        )

        # 另一笔采购单尝试重复占用同一件 ASSET-1001 必须失败
        with self.assertRaises(AssetAlreadyClaimedError):
            repo.adopt_recipe_as_purchase_order(
                order_id="ORD-002-CONFLICT",
                recipe_version_id=hit.recipe_version_id,
                adopted_at="2026-12-18T10:11:00+08:00",
                claimed_assets=[asset_1],
            )

        # 同一配方版本可第二次采纳（占用另一件实物 ASSET-1002）
        repo.adopt_recipe_as_purchase_order(
            order_id="ORD-002-OK",
            recipe_version_id=hit.recipe_version_id,
            adopted_at="2026-12-18T10:12:00+08:00",
            claimed_assets=[asset_2],
        )

        # 后续行情大跌至 60 元，写入新报价绝不改写旧配方版本和已采纳采购单冻结预测
        repo.insert_price_quotes(
            [
                PriceQuote(
                    m4_sku.sku_id,
                    Platform.BUFF,
                    "2026-12-18T11:00:00+08:00",
                    Decimal("60.00"),
                    on_sale_count=20,
                )
            ]
        )
        frozen = repo.get_frozen_recipe_snapshot(hit.recipe_version_id)
        self.assertEqual(Decimal(frozen["candidate"]["expected_net_profit"]), Decimal("7.50"))
        self.assertEqual(Decimal(frozen["outcomes"][0]["reference_ask_price"]), Decimal("100.00"))

        # 完成结算复盘后释放单件占用锁，分离保存采购时间、行情时间、库存观察时间与成交时间
        repo.record_purchase_settlement(
            order_id="ORD-001",
            actual_paid_total=Decimal("89.50"),
            actual_outcome_sku_id=m4_sku.sku_id,
            actual_outcome_wear=Decimal("0.345455"),
            settled_at="2026-12-26T15:00:00+08:00",
            actual_selling_fee=Decimal("2.55"),
            actual_net_proceeds=Decimal("99.45"),
        )
        ord_row = repo.conn.execute(
            "SELECT * FROM purchase_orders WHERE order_id = 'ORD-001'"
        ).fetchone()
        self.assertEqual(ord_row["status"], "completed")
        self.assertEqual(ord_row["adopted_at"], "2026-12-18T10:10:00+08:00")
        self.assertEqual(ord_row["settled_at"], "2026-12-26T15:00:00+08:00")
        self.assertEqual(Decimal(ord_row["frozen_expected_profit"]), Decimal("7.50"))
        self.assertEqual(Decimal(ord_row["actual_net_proceeds"]), Decimal("99.45"))
        repo.close()


if __name__ == "__main__":
    unittest.main()
