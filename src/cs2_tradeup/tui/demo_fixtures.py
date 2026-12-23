"""离线冷启动合成库存、固定样例报价与默认演示数据集（无需联网或登录即可完整演示四步闭环）。"""

from __future__ import annotations

from decimal import Decimal

from cs2_tradeup.dictionary.loader import DataDictionary
from cs2_tradeup.domain import Exterior, InventoryAsset, Platform, PriceQuote, Rarity
from cs2_tradeup.storage.repository import FilterConditionSnapshot, TradeUpRepository

DEMO_SNAPSHOT_ID = "snap-demo-20261218"
DEMO_REFERENCE_TIME = "2026-12-18T12:00:00+08:00"


def seed_demo_ColdStart_workspace(
    repo: TradeUpRepository,
    dictionary: DataDictionary,
) -> FilterConditionSnapshot:
    """向 SQLite 业务库装入可离线复算的合成库存快照与固定样例报价（严禁混淆为实盘获利结论）。"""
    repo.sync_dictionary(dictionary)

    fn57_sku = dictionary.lookup_sku("FN57|普通|坠落危险", Exterior.FIELD_TESTED)
    m4_sku = dictionary.lookup_sku("M4A1 消音版|普通|紧迫危机", Exterior.FIELD_TESTED)
    sg_sku = dictionary.lookup_sku("SG 553|普通|狩猎印花", Exterior.FIELD_TESTED)
    ak_xray_sku = dictionary.lookup_sku("AK-47|普通|X 射线", Exterior.FIELD_TESTED)
    vanilla_bfk_sku = dictionary.lookup_sku("蝴蝶刀（★）|普通|", None)
    limited_xm_sku = dictionary.lookup_sku("XM1014|普通|幽独", Exterior.FIELD_TESTED)

    assert fn57_sku and m4_sku and sg_sku and ak_xray_sku and vanilla_bfk_sku and limited_xm_sku

    # 1. 合成库存快照：同时涵盖同款同磨损双实物、合格可用件、冷却锁定件、无高一级产物池件、原版刀、特殊来源件
    existing = repo.conn.execute(
        "SELECT COUNT(*) FROM inventory_items WHERE snapshot_id = ?",
        (DEMO_SNAPSHOT_ID,),
    ).fetchone()[0]
    if existing == 0:
        assets = [
            # 同款同磨损公开反例两件不同实物（SG 553 | 狩猎印花, 0x3E96D941）
            InventoryAsset(
                snapshot_id=DEMO_SNAPSHOT_ID,
                observed_at=DEMO_REFERENCE_TIME,
                source="market_csgo_public_counterexample",
                account_id="demo_user",
                context_id="730_2",
                asset_id="53013162251",
                sku_id=sg_sku.sku_id,
                full_name=sg_sku.full_name,
                paint_seed=836,
                paint_wear=0.29462626576423645,
                paint_wear_hex="0x3E96D941",
                tradable=True,
                acquired_cost=Decimal("1.20"),
            ),
            InventoryAsset(
                snapshot_id=DEMO_SNAPSHOT_ID,
                observed_at=DEMO_REFERENCE_TIME,
                source="market_csgo_public_counterexample",
                account_id="demo_user",
                context_id="730_2",
                asset_id="54280752204",
                sku_id=sg_sku.sku_id,
                full_name=sg_sku.full_name,
                paint_seed=552,
                paint_wear=0.29462626576423645,
                paint_wear_hex="0x3E96D941",
                tradable=True,
                acquired_cost=Decimal("1.20"),
            ),
            # 2021 殒命大厦 FN57 | 坠落危险 已持有 2 件（各磨损 0.20，单件成本 9.00 元）
            InventoryAsset(
                snapshot_id=DEMO_SNAPSHOT_ID,
                observed_at=DEMO_REFERENCE_TIME,
                source="synthetic",
                account_id="demo_user",
                context_id="730_2",
                asset_id="ASSET-VERTIGO-01",
                sku_id=fn57_sku.sku_id,
                full_name=fn57_sku.full_name,
                paint_seed=101,
                paint_wear=0.20,
                tradable=True,
                acquired_cost=Decimal("9.00"),
            ),
            InventoryAsset(
                snapshot_id=DEMO_SNAPSHOT_ID,
                observed_at=DEMO_REFERENCE_TIME,
                source="synthetic",
                account_id="demo_user",
                context_id="730_2",
                asset_id="ASSET-VERTIGO-02",
                sku_id=fn57_sku.sku_id,
                full_name=fn57_sku.full_name,
                paint_seed=205,
                paint_wear=0.20,
                tradable=True,
                acquired_cost=Decimal("9.00"),
            ),
            # 不可选案例 1：处于 7 天交易冷却期的涂装武器
            InventoryAsset(
                snapshot_id=DEMO_SNAPSHOT_ID,
                observed_at=DEMO_REFERENCE_TIME,
                source="synthetic",
                account_id="demo_user",
                context_id="730_2",
                asset_id="ASSET-COOLDOWN-01",
                sku_id=fn57_sku.sku_id,
                full_name=fn57_sku.full_name,
                paint_wear=0.19,
                tradable=False,
                tradable_after="2026-12-23T09:00:00+08:00",
                acquired_cost=Decimal("8.80"),
            ),
            # 不可选案例 2：来源无高一级品质产物池的涂装武器（浩劫收藏品隐秘 AK-47 | X 射线，地图收藏品无 ★ 池）
            InventoryAsset(
                snapshot_id=DEMO_SNAPSHOT_ID,
                observed_at=DEMO_REFERENCE_TIME,
                source="synthetic",
                account_id="demo_user",
                context_id="730_2",
                asset_id="ASSET-NOPOOL-01",
                sku_id=ak_xray_sku.sku_id,
                full_name=ak_xray_sku.full_name,
                paint_wear=0.25,
                tradable=True,
                acquired_cost=Decimal("3500.00"),
            ),
            # 不可选案例 3：无涂装原版刀
            InventoryAsset(
                snapshot_id=DEMO_SNAPSHOT_ID,
                observed_at=DEMO_REFERENCE_TIME,
                source="synthetic",
                account_id="demo_user",
                context_id="730_2",
                asset_id="ASSET-VANILLA-01",
                sku_id=vanilla_bfk_sku.sku_id,
                full_name=vanilla_bfk_sku.full_name,
                tradable=True,
                acquired_cost=Decimal("12000.00"),
            ),
            # 不可选案例 4：特殊来源「限定物品」
            InventoryAsset(
                snapshot_id=DEMO_SNAPSHOT_ID,
                observed_at=DEMO_REFERENCE_TIME,
                source="synthetic",
                account_id="demo_user",
                context_id="730_2",
                asset_id="ASSET-LIMITED-01",
                sku_id=limited_xm_sku.sku_id,
                full_name=limited_xm_sku.full_name,
                paint_wear=0.21,
                tradable=True,
                acquired_cost=Decimal("45.00"),
            ),
        ]
        repo.record_inventory_snapshot(assets, dictionary, reference_time=DEMO_REFERENCE_TIME)

    # 2. 固定样例报价（仅用于验证离线算例与缺价隔离逻辑）
    q_count = repo.conn.execute("SELECT COUNT(*) FROM item_price_quotes").fetchone()[0]
    if q_count == 0:
        quotes = [
            PriceQuote(
                sku_id=fn57_sku.sku_id,
                platform=Platform.BUFF,
                quoted_at=DEMO_REFERENCE_TIME,
                lowest_ask=Decimal("9.00"),
                highest_bid=Decimal("8.60"),
                on_sale_count=142,
                buy_order_count=55,
                recent_turnover=38,
                data_source="fixed_acceptance_fixture",
            ),
            PriceQuote(
                sku_id=m4_sku.sku_id,
                platform=Platform.BUFF,
                quoted_at=DEMO_REFERENCE_TIME,
                lowest_ask=Decimal("100.00"),
                highest_bid=Decimal("95.00"),
                on_sale_count=19,
                buy_order_count=8,
                recent_turnover=6,
                data_source="fixed_acceptance_fixture",
            ),
            PriceQuote(
                sku_id=m4_sku.sku_id,
                platform=Platform.UU,
                quoted_at=DEMO_REFERENCE_TIME,
                lowest_ask=Decimal("101.50"),
                highest_bid=Decimal("94.00"),
                on_sale_count=14,
                buy_order_count=5,
                recent_turnover=4,
                data_source="fixed_acceptance_fixture",
            ),
            PriceQuote(
                sku_id=sg_sku.sku_id,
                platform=Platform.BUFF,
                quoted_at=DEMO_REFERENCE_TIME,
                lowest_ask=Decimal("1.20"),
                on_sale_count=310,
                recent_turnover=95,
                data_source="fixed_acceptance_fixture",
            ),
        ]
        repo.insert_price_quotes(quotes)

    condition = FilterConditionSnapshot(
        condition_id="cond-demo-vertigo-2021",
        created_at=DEMO_REFERENCE_TIME,
        pricing_platform=Platform.BUFF,
        seller_fee_rate=Decimal("0.025"),
        max_cash_topup=Decimal("71.00"),  # 故意设为 71 元以直观展示“待补 72 元、差 1 元”
        rarity=Rarity.CLASSIFIED,
        collections=("2021 殒命大厦收藏品",),
        notes="固定样例价格验收条件（补买预算 71 元对照待补现金 72 元）",
    )
    repo.save_filter_condition(condition)
    return condition
