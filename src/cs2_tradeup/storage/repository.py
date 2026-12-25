"""SQLite 七张逻辑表业务仓储（含字典指纹核验、同快照资产去重、配方版本冻结与单件占用锁）。"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

from cs2_tradeup.dictionary.loader import DataDictionary
from cs2_tradeup.domain import InventoryAsset, Platform, PriceQuote, Rarity
from cs2_tradeup.engine.eligibility import AssetEligibilityResult, check_asset_eligibility


class DictionaryVersionMismatchError(RuntimeError):
    """数据库已绑定的字典版本与当前加载的五张 CSV 指纹不一致。"""


class DuplicateAssetInSnapshotError(ValueError):
    """同一库存快照中出现了重复的 (source, account_id, context_id, asset_id)。"""


class AssetAlreadyClaimedError(ValueError):
    """某件库存实物已被另一笔有效采购清单占用，不能重复认领。"""


@dataclass(frozen=True)
class FilterConditionSnapshot:
    """条件状态表实体。"""

    condition_id: str
    created_at: str
    pricing_platform: Platform = Platform.BUFF
    seller_fee_rate: Decimal = Decimal("0.025")
    max_total_cost: Optional[Decimal] = None
    max_cash_topup: Optional[Decimal] = None
    min_breakeven_prob: Optional[Decimal] = None
    min_expected_profit: Optional[Decimal] = None
    min_roi: Optional[Decimal] = None
    rarity: Optional[Rarity] = None
    category: Optional[str] = None
    target_exterior: Optional[str] = None
    collections: tuple[str, ...] = ()
    sort_by: str = "expected_net_profit"
    notes: str = ""


class TradeUpRepository:
    """SQLite 七表业务库访问门面。"""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = str(db_path)
        self.conn = sqlite3.connect(self.db_path, timeout=15.0)
        self.conn.row_factory = sqlite3.Row
        if self.db_path != ":memory:":
            self.conn.execute("PRAGMA journal_mode = WAL;")
            self.conn.execute("PRAGMA synchronous = NORMAL;")
        self.conn.execute("PRAGMA foreign_keys = ON;")
        self._init_schema()

    def _init_schema(self) -> None:
        schema_path = Path(__file__).with_name("schema.sql")
        self.conn.executescript(schema_path.read_text(encoding="utf-8"))
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # ------------------------------------------------------------------
    # 字典同步与版本一致性校验
    # ------------------------------------------------------------------

    def sync_dictionary(
        self, dictionary: DataDictionary, allow_upgrade: bool = False
    ) -> None:
        """核对并同步五张静态字典表到饰品数据主表（catalog_items），防止跨版本混用。"""
        cur = self.conn.execute("SELECT fingerprint FROM dictionary_meta LIMIT 1")
        existing = cur.fetchone()
        if existing is not None and existing["fingerprint"] != dictionary.fingerprint:
            if not allow_upgrade:
                raise DictionaryVersionMismatchError(
                    f"数据库字典指纹 ({existing['fingerprint'][:12]}) 与当前交付 CSV 指纹 "
                    f"({dictionary.fingerprint[:12]}) 不一致，拒绝混用不同版本数据"
                )
            self.conn.execute("DELETE FROM dictionary_meta")

        now_iso = datetime.now(timezone.utc).isoformat()
        row_counts = {
            "painted": len(dictionary.painted_by_key),
            "vanilla": len(dictionary.vanilla_by_type),
            "star_map": len(dictionary.star_mappings),
            "primary_key": len(dictionary.skus_by_id),
            "collection_detail": len(dictionary.collection_details),
        }
        self.conn.execute(
            """
            INSERT OR REPLACE INTO dictionary_meta(fingerprint, loaded_at, file_hashes_json, row_counts_json)
            VALUES (?, ?, ?, ?)
            """,
            (
                dictionary.fingerprint,
                now_iso,
                json.dumps(dictionary.file_hashes, ensure_ascii=False, sort_keys=True),
                json.dumps(row_counts, ensure_ascii=False, sort_keys=True),
            ),
        )

        rows_to_upsert: list[tuple[Any, ...]] = []
        for sku in dictionary.skus_by_id.values():
            if sku.is_vanilla:
                ve = dictionary.get_vanilla_entry_for_star_type(sku.item_type)
                rarity_str = ve.rarity.value if ve else Rarity.EXTRAORDINARY.value
                colls = ",".join(dictionary.get_collections_for_sku(sku))
                raw_min = raw_max = canon_min = canon_max = None
                mismatch = 0
            else:
                pe = dictionary.get_paint_entry(sku.dict_key)
                rarity_str = pe.rarity.value if pe else ""
                colls = (
                    pe.collection
                    if (pe and pe.collection)
                    else ",".join(dictionary.get_collections_for_sku(sku))
                )
                raw_min = pe.raw_min_str if pe else None
                raw_max = pe.raw_max_str if pe else None
                canon_min = str(pe.canonical_min_float) if pe else None
                canon_max = str(pe.canonical_max_float) if pe else None
                mismatch = 1 if (pe and pe.float_mismatch_with_normal) else 0

            rows_to_upsert.append(
                (
                    sku.sku_id,
                    sku.dict_key,
                    sku.item_type,
                    sku.category.value,
                    sku.nickname,
                    sku.exterior.value if sku.exterior else None,
                    rarity_str,
                    colls,
                    1 if sku.is_vanilla else 0,
                    raw_min,
                    raw_max,
                    canon_min,
                    canon_max,
                    mismatch,
                    sku.full_name,
                    sku.market_hash_name,
                    sku.platform_ids[Platform.CSQAQ],
                    sku.platform_ids[Platform.BUFF],
                    sku.platform_ids[Platform.UU],
                    sku.platform_ids[Platform.C5],
                    sku.platform_ids[Platform.ECO],
                    1 if sku.is_buff_only else 0,
                    sku.remark,
                )
            )

        self.conn.executemany(
            """
            INSERT OR REPLACE INTO catalog_items(
                sku_id, dict_key, item_type, category, nickname, exterior,
                rarity, collection, is_vanilla, raw_min_float, raw_max_float,
                canonical_min_float, canonical_max_float, float_mismatch,
                full_name, market_hash_name, csqaq_goods, buff_goods, uu_goods,
                c5_goods, eco_goods, is_buff_only, remark
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows_to_upsert,
        )
        self.conn.commit()

    # ------------------------------------------------------------------
    # 逻辑表 1（行情部分）：报价写入与按时点/平台读取
    # ------------------------------------------------------------------

    def insert_price_quotes(self, quotes: list[PriceQuote]) -> None:
        """批量保存行情快照（变更增量写入 item_price_quotes + 小时 OHLC 归档 + 热表刷新）。"""
        if not quotes:
            return
        hot_table_map = {
            Platform.BUFF: "price_quotes_buff",
            Platform.UU: "price_quotes_uu",
            Platform.C5: "price_quotes_c5",
            Platform.ECO: "price_quotes_eco",
        }
        prev_hot: dict[tuple[str, str], tuple[Optional[str], Optional[str], str, str]] = {}
        plats_present = {q.platform for q in quotes if q.platform in hot_table_map}
        unique_skus = list({q.sku_id for q in quotes})
        for plat_p in plats_present:
            tbl = hot_table_map[plat_p]
            if len(unique_skus) <= 400:
                ph = ",".join("?" for _ in unique_skus)
                cur = self.conn.execute(
                    f"SELECT sku_id, lowest_ask, highest_bid, quote_status, quoted_at FROM {tbl} WHERE sku_id IN ({ph})",
                    unique_skus,
                )
            else:
                cur = self.conn.execute(
                    f"SELECT sku_id, lowest_ask, highest_bid, quote_status, quoted_at FROM {tbl}"
                )
            for r in cur.fetchall():
                prev_hot[(r["sku_id"], plat_p.value)] = (
                    r["lowest_ask"],
                    r["highest_bid"],
                    r["quote_status"] or "ok",
                    r["quoted_at"] or "",
                )

        delta_payload = []
        ohlc_payload = []
        for q in quotes:
            lowest = q.lowest_ask
            status = q.quote_status
            if q.on_sale_count is not None and q.on_sale_count == 0:
                lowest = None
                if status == "ok":
                    status = "zero_on_sale"
            low_s = str(lowest) if lowest is not None else None
            bid_s = str(q.highest_bid) if q.highest_bid is not None else None
            key_sp = (q.sku_id, q.platform.value)
            prev = prev_hot.get(key_sp)

            # 仅当首次出现、价格/求购/状态发生真实变化，或回填更早历史时，才追加进 item_price_quotes
            should_append = (
                prev is None
                or (q.quoted_at and prev[3] and q.quoted_at < prev[3])
                or (low_s, bid_s, status) != (prev[0], prev[1], prev[2])
            )
            if should_append:
                delta_payload.append(
                    (
                        q.sku_id,
                        q.platform.value,
                        q.quoted_at,
                        low_s,
                        bid_s,
                        q.on_sale_count,
                        q.buy_order_count,
                        q.recent_turnover,
                        q.currency,
                        status,
                        q.data_source,
                        q.extra_note,
                    )
                )
            if prev is None or not prev[3] or q.quoted_at >= prev[3]:
                prev_hot[key_sp] = (low_s, bid_s, status, q.quoted_at)

            hb = (q.quoted_at[:13] + ":00:00Z") if (q.quoted_at and len(q.quoted_at) >= 13) else (q.quoted_at or "")
            if hb:
                ohlc_payload.append(
                    (
                        q.sku_id,
                        q.platform.value,
                        hb,
                        low_s,
                        low_s,
                        low_s,
                        low_s,
                        bid_s,
                        q.on_sale_count,
                        q.buy_order_count,
                        q.quoted_at,
                    )
                )

        if delta_payload:
            self.conn.executemany(
                """
                INSERT INTO item_price_quotes(
                    sku_id, platform, quoted_at, lowest_ask, highest_bid,
                    on_sale_count, buy_order_count, recent_turnover,
                    currency, quote_status, data_source, extra_note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                delta_payload,
            )
        if ohlc_payload:
            self.conn.executemany(
                """
                INSERT INTO quote_hourly_ohlc(
                    sku_id, platform, hour_bucket,
                    open_ask, min_ask, max_ask, close_ask, close_bid,
                    on_sale_count, buy_order_count, sample_count, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(sku_id, platform, hour_bucket) DO UPDATE SET
                    min_ask = CASE
                        WHEN excluded.min_ask IS NULL THEN quote_hourly_ohlc.min_ask
                        WHEN quote_hourly_ohlc.min_ask IS NULL
                             OR CAST(excluded.min_ask AS REAL) < CAST(quote_hourly_ohlc.min_ask AS REAL)
                        THEN excluded.min_ask
                        ELSE quote_hourly_ohlc.min_ask
                    END,
                    max_ask = CASE
                        WHEN excluded.max_ask IS NULL THEN quote_hourly_ohlc.max_ask
                        WHEN quote_hourly_ohlc.max_ask IS NULL
                             OR CAST(excluded.max_ask AS REAL) > CAST(quote_hourly_ohlc.max_ask AS REAL)
                        THEN excluded.max_ask
                        ELSE quote_hourly_ohlc.max_ask
                    END,
                    close_ask = COALESCE(excluded.close_ask, quote_hourly_ohlc.close_ask),
                    close_bid = COALESCE(excluded.close_bid, quote_hourly_ohlc.close_bid),
                    on_sale_count = COALESCE(excluded.on_sale_count, quote_hourly_ohlc.on_sale_count),
                    buy_order_count = COALESCE(excluded.buy_order_count, quote_hourly_ohlc.buy_order_count),
                    sample_count = quote_hourly_ohlc.sample_count + 1,
                    updated_at = CASE
                        WHEN excluded.updated_at >= quote_hourly_ohlc.updated_at THEN excluded.updated_at
                        ELSE quote_hourly_ohlc.updated_at
                    END
                """,
                ohlc_payload,
            )
        self.conn.commit()
        self.upsert_platform_quote_tables(quotes)

    def get_latest_quote(
        self,
        sku_id: str,
        platform: Platform,
        as_of: Optional[str] = None,
    ) -> Optional[PriceQuote]:
        """读取指定单款在某平台不晚于 as_of（若指定）的最新一条行情记录。"""
        if as_of is not None:
            cur = self.conn.execute(
                """
                SELECT * FROM item_price_quotes
                WHERE sku_id = ? AND platform = ? AND quoted_at <= ?
                ORDER BY quoted_at DESC, quote_id DESC LIMIT 1
                """,
                (sku_id, platform.value, as_of),
            )
        else:
            cur = self.conn.execute(
                """
                SELECT * FROM item_price_quotes
                WHERE sku_id = ? AND platform = ?
                ORDER BY quoted_at DESC, quote_id DESC LIMIT 1
                """,
                (sku_id, platform.value),
            )
        row = cur.fetchone()
        if row is None:
            return None
        return PriceQuote(
            sku_id=row["sku_id"],
            platform=Platform(row["platform"]),
            quoted_at=row["quoted_at"],
            lowest_ask=Decimal(row["lowest_ask"]) if row["lowest_ask"] is not None else None,
            highest_bid=Decimal(row["highest_bid"]) if row["highest_bid"] is not None else None,
            on_sale_count=row["on_sale_count"],
            buy_order_count=row["buy_order_count"],
            recent_turnover=row["recent_turnover"],
            currency=row["currency"],
            quote_status=row["quote_status"],
            data_source=row["data_source"],
            extra_note=row["extra_note"],
        )

    # ------------------------------------------------------------------
    # 逻辑表 2：条件状态表
    # ------------------------------------------------------------------

    def save_filter_condition(self, cond: FilterConditionSnapshot) -> None:
        self.conn.execute(
            """
            INSERT OR REPLACE INTO filter_conditions(
                condition_id, created_at, max_total_cost, max_cash_topup,
                min_breakeven_prob, min_expected_profit, min_roi,
                rarity, category, target_exterior, collections_json,
                pricing_platform, seller_fee_rate, sort_by, notes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cond.condition_id,
                cond.created_at,
                str(cond.max_total_cost) if cond.max_total_cost is not None else None,
                str(cond.max_cash_topup) if cond.max_cash_topup is not None else None,
                str(cond.min_breakeven_prob) if cond.min_breakeven_prob is not None else None,
                str(cond.min_expected_profit) if cond.min_expected_profit is not None else None,
                str(cond.min_roi) if cond.min_roi is not None else None,
                cond.rarity.value if cond.rarity else None,
                cond.category,
                cond.target_exterior,
                json.dumps(list(cond.collections), ensure_ascii=False),
                cond.pricing_platform.value,
                str(cond.seller_fee_rate),
                cond.sort_by,
                cond.notes,
            ),
        )
        self.conn.commit()

    # ------------------------------------------------------------------
    # 逻辑表 3：库存单件表与跨采购占用查询
    # ------------------------------------------------------------------

    def get_active_asset_claims(self) -> dict[tuple[str, str, str, str], str]:
        """返回当前所有有效采购单占用的实物映射：(source, account_id, context_id, asset_id) -> order_id。"""
        cur = self.conn.execute(
            """
            SELECT source, account_id, context_id, asset_id, order_id
            FROM purchase_asset_claims
            WHERE is_active = 1
            """
        )
        return {
            (r["source"], r["account_id"], r["context_id"], r["asset_id"]): r["order_id"]
            for r in cur.fetchall()
        }

    def get_active_asset_order_details(self) -> dict[str, dict[str, str]]:
        """返回当前已占用单件 asset_id -> {order_id, recipe_version_id} 映射，用于库存单件表双向跳转采购单。"""
        cur = self.conn.execute(
            """
            SELECT pac.asset_id, pac.order_id, po.recipe_version_id
            FROM purchase_asset_claims pac
            JOIN purchase_orders po ON po.order_id = pac.order_id
            WHERE pac.is_active = 1
            """
        )
        return {
            r["asset_id"]: {
                "order_id": r["order_id"],
                "recipe_version_id": r["recipe_version_id"],
            }
            for r in cur.fetchall()
        }

    def bind_asset_to_order(self, order_id: str, asset: InventoryAsset) -> None:
        """将一件未占用的库存实物双向绑定到指定采购单（写入唯一有效认领锁）。"""
        try:
            with self.conn:
                self.conn.execute(
                    """
                    INSERT INTO purchase_asset_claims(
                        order_id, snapshot_id, source, account_id, context_id, asset_id, is_active
                    ) VALUES (?, ?, ?, ?, ?, ?, 1)
                    """,
                    (
                        order_id,
                        asset.snapshot_id,
                        asset.source,
                        asset.account_id,
                        asset.context_id,
                        asset.asset_id,
                    ),
                )
        except sqlite3.IntegrityError as exc:
            raise AssetAlreadyClaimedError(
                f"资产 {asset.asset_id} 已被其他有效采购单占用: {exc}"
            ) from exc

    def unbind_asset_from_order(self, order_id: str, asset_id: str) -> None:
        """解除某件库存实物与采购单的绑定占用。"""
        with self.conn:
            self.conn.execute(
                """
                UPDATE purchase_asset_claims
                SET is_active = 0
                WHERE order_id = ? AND asset_id = ? AND is_active = 1
                """,
                (order_id, asset_id),
            )

    def record_inventory_snapshot(
        self,
        assets: list[InventoryAsset],
        dictionary: DataDictionary,
        reference_time: Optional[str] = None,
    ) -> list[AssetEligibilityResult]:
        """将一批库存快照逐件核验资格后写入库存单件表。同一快照重复资产编号立即报错回滚。"""
        active_claims = self.get_active_asset_claims()
        results: list[AssetEligibilityResult] = []

        try:
            with self.conn:
                for asset in assets:
                    claim_key = (
                        asset.source,
                        asset.account_id,
                        asset.context_id,
                        asset.asset_id,
                    )
                    res = check_asset_eligibility(
                        asset=asset,
                        dictionary=dictionary,
                        reference_time=reference_time or asset.observed_at,
                        claimed_by_order_id=active_claims.get(claim_key),
                    )
                    results.append(res)
                    sku_id = res.resolved_sku.sku_id if res.resolved_sku else asset.sku_id
                    dict_key = (
                        res.paint_entry.dict_key
                        if res.paint_entry
                        else (res.resolved_sku.dict_key if res.resolved_sku else asset.dict_key)
                    )
                    wear_dec_str = (
                        str(asset.paint_wear) if asset.paint_wear is not None else None
                    )
                    self.conn.execute(
                        """
                        INSERT INTO inventory_items(
                            snapshot_id, observed_at, source, account_id, context_id, asset_id,
                            sku_id, dict_key, full_name, paint_seed, paint_wear_hex, paint_wear_decimal,
                            tradable, tradable_after, acquired_cost, source_verified, missing_in_latest,
                            eligibility_code, eligibility_reason
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            asset.snapshot_id,
                            asset.observed_at,
                            asset.source,
                            asset.account_id,
                            asset.context_id,
                            asset.asset_id,
                            sku_id,
                            dict_key,
                            asset.full_name
                            or (res.resolved_sku.full_name if res.resolved_sku else ""),
                            asset.paint_seed,
                            asset.paint_wear_hex,
                            wear_dec_str,
                            None if asset.tradable is None else (1 if asset.tradable else 0),
                            asset.tradable_after,
                            str(asset.acquired_cost)
                            if asset.acquired_cost is not None
                            else None,
                            1 if asset.source_verified else 0,
                            1 if asset.missing_in_latest else 0,
                            res.code.value,
                            res.reason,
                        ),
                    )
        except sqlite3.IntegrityError as exc:
            raise DuplicateAssetInSnapshotError(
                f"同一库存快照中存在重复的资产编号记录: {exc}"
            ) from exc

        return results

    def list_snapshot_inventory(
        self,
        snapshot_id: str,
        dictionary: DataDictionary,
        reference_time: Optional[str] = None,
    ) -> list[AssetEligibilityResult]:
        """读取指定快照的全部库存实物并结合最新采购占用状态返回资格诊断。"""
        active_claims = self.get_active_asset_claims()
        cur = self.conn.execute(
            "SELECT * FROM inventory_items WHERE snapshot_id = ? ORDER BY id ASC",
            (snapshot_id,),
        )
        results: list[AssetEligibilityResult] = []
        for r in cur.fetchall():
            asset = InventoryAsset(
                snapshot_id=r["snapshot_id"],
                observed_at=r["observed_at"],
                source=r["source"],
                account_id=r["account_id"],
                context_id=r["context_id"],
                asset_id=r["asset_id"],
                sku_id=r["sku_id"],
                full_name=r["full_name"],
                dict_key=r["dict_key"],
                paint_seed=r["paint_seed"],
                paint_wear=float(r["paint_wear_decimal"])
                if r["paint_wear_decimal"] is not None
                else None,
                paint_wear_hex=r["paint_wear_hex"],
                tradable=None if r["tradable"] is None else bool(r["tradable"]),
                tradable_after=r["tradable_after"],
                acquired_cost=Decimal(r["acquired_cost"])
                if r["acquired_cost"] is not None
                else None,
                source_verified=bool(r["source_verified"]),
                missing_in_latest=bool(r["missing_in_latest"]),
            )
            claim_key = (
                asset.source,
                asset.account_id,
                asset.context_id,
                asset.asset_id,
            )
            results.append(
                check_asset_eligibility(
                    asset=asset,
                    dictionary=dictionary,
                    reference_time=reference_time or asset.observed_at,
                    claimed_by_order_id=active_claims.get(claim_key),
                )
            )
        return results

    # ------------------------------------------------------------------
    # 逻辑表 4、5、6、7：候选配方冻结保存、采购单多次采纳与单件占用
    # ------------------------------------------------------------------

    def save_candidate_bundle(
        self,
        candidate_row: dict[str, Any],
        requirement_rows: list[dict[str, Any]],
        outcome_rows: list[dict[str, Any]],
    ) -> None:
        """原子保存一份候选配方版本及其材料需求表、可能产物表。"""
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO candidate_recipes(
                    candidate_id, search_id, condition_id, recipe_version_id,
                    dict_fingerprint, generated_at, contract_type, input_rarity,
                    output_rarity, output_category, avg_normalized_wear,
                    total_cost, owned_cost, cash_topup_needed,
                    pricing_platform, seller_fee_rate, quote_timestamp_ref,
                    expected_net_payout, expected_net_profit, roi,
                    breakeven_prob, unpriced_prob, complete_pricing,
                    cooldown_unlock_at, estimated_exit_days, pending_verify, warnings_json
                ) VALUES (
                    :candidate_id, :search_id, :condition_id, :recipe_version_id,
                    :dict_fingerprint, :generated_at, :contract_type, :input_rarity,
                    :output_rarity, :output_category, :avg_normalized_wear,
                    :total_cost, :owned_cost, :cash_topup_needed,
                    :pricing_platform, :seller_fee_rate, :quote_timestamp_ref,
                    :expected_net_payout, :expected_net_profit, :roi,
                    :breakeven_prob, :unpriced_prob, :complete_pricing,
                    :cooldown_unlock_at, :estimated_exit_days, :pending_verify, :warnings_json
                )
                """,
                candidate_row,
            )
            self.conn.executemany(
                """
                INSERT INTO recipe_requirements(
                    recipe_version_id, req_line_no, collection, dict_key, sku_id,
                    required_count, owned_count, need_buy_count, max_wear_limit,
                    sample_wears_json, reference_unit_price, reference_platform, reference_quoted_at
                ) VALUES (
                    :recipe_version_id, :req_line_no, :collection, :dict_key, :sku_id,
                    :required_count, :owned_count, :need_buy_count, :max_wear_limit,
                    :sample_wears_json, :reference_unit_price, :reference_platform, :reference_quoted_at
                )
                """,
                requirement_rows,
            )
            self.conn.executemany(
                """
                INSERT INTO recipe_outcomes(
                    recipe_version_id, outcome_key, sku_id, display_name,
                    source_contributions_json, probability_num, probability_den, probability_pct,
                    predicted_wear, exterior, reference_ask_price, seller_fee_rate,
                    net_payout, reference_platform, reference_quoted_at,
                    on_sale_count, recent_turnover, is_priced
                ) VALUES (
                    :recipe_version_id, :outcome_key, :sku_id, :display_name,
                    :source_contributions_json, :probability_num, :probability_den, :probability_pct,
                    :predicted_wear, :exterior, :reference_ask_price, :seller_fee_rate,
                    :net_payout, :reference_platform, :reference_quoted_at,
                    :on_sale_count, :recent_turnover, :is_priced
                )
                """,
                outcome_rows,
            )

    def adopt_recipe_as_purchase_order(
        self,
        order_id: str,
        recipe_version_id: str,
        adopted_at: str,
        claimed_assets: Optional[list[InventoryAsset]] = None,
        review_notes: str = "",
    ) -> None:
        """采纳指定配方版本创建采购单，冻结采纳当时的预测成本/报价并认领占用库存实物。"""
        cur = self.conn.execute(
            "SELECT * FROM candidate_recipes WHERE recipe_version_id = ?",
            (recipe_version_id,),
        )
        cand = cur.fetchone()
        if cand is None:
            raise KeyError(f"未找到配方版本: {recipe_version_id}")

        try:
            with self.conn:
                self.conn.execute(
                    """
                    INSERT INTO purchase_orders(
                        order_id, recipe_version_id, adopted_at, status,
                        frozen_total_cost, frozen_cash_topup, frozen_expected_profit,
                        frozen_breakeven_prob, frozen_quote_time, review_notes
                    ) VALUES (?, ?, ?, 'active', ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        order_id,
                        recipe_version_id,
                        adopted_at,
                        cand["total_cost"],
                        cand["cash_topup_needed"],
                        cand["expected_net_profit"],
                        cand["breakeven_prob"],
                        cand["quote_timestamp_ref"],
                        review_notes,
                    ),
                )
                for asset in claimed_assets or []:
                    self.conn.execute(
                        """
                        INSERT INTO purchase_asset_claims(
                            order_id, snapshot_id, source, account_id, context_id, asset_id, is_active
                        ) VALUES (?, ?, ?, ?, ?, ?, 1)
                        """,
                        (
                            order_id,
                            asset.snapshot_id,
                            asset.source,
                            asset.account_id,
                            asset.context_id,
                            asset.asset_id,
                        ),
                    )
        except sqlite3.IntegrityError as exc:
            raise AssetAlreadyClaimedError(
                f"认领库存单件失败，存在已被其他有效采购单占用的实物: {exc}"
            ) from exc

    def record_purchase_settlement(
        self,
        order_id: str,
        actual_paid_total: Decimal,
        actual_outcome_sku_id: str,
        actual_outcome_wear: Optional[Decimal],
        settled_at: str,
        actual_selling_fee: Decimal,
        actual_net_proceeds: Decimal,
        release_claims: bool = True,
        review_notes: str = "",
    ) -> None:
        """记录实付、实际产物、成交时间、费用和净回款以支持复盘（用户故事 #14）。"""
        with self.conn:
            self.conn.execute(
                """
                UPDATE purchase_orders
                SET status = 'completed',
                    actual_paid_total = ?,
                    actual_outcome_sku_id = ?,
                    actual_outcome_wear = ?,
                    settled_at = ?,
                    actual_selling_fee = ?,
                    actual_net_proceeds = ?,
                    review_notes = CASE WHEN ? != '' THEN ? ELSE review_notes END
                WHERE order_id = ?
                """,
                (
                    str(actual_paid_total),
                    actual_outcome_sku_id,
                    str(actual_outcome_wear) if actual_outcome_wear is not None else None,
                    settled_at,
                    str(actual_selling_fee),
                    str(actual_net_proceeds),
                    review_notes,
                    review_notes,
                    order_id,
                ),
            )
            if release_claims:
                self.conn.execute(
                    "UPDATE purchase_asset_claims SET is_active = 0 WHERE order_id = ?",
                    (order_id,),
                )

    def get_frozen_recipe_snapshot(self, recipe_version_id: str) -> dict[str, Any]:
        """读取已保存的配方版本完整冻结快照（验证后续行情变动不会改写旧预测）。"""
        cand = self.conn.execute(
            "SELECT * FROM candidate_recipes WHERE recipe_version_id = ?",
            (recipe_version_id,),
        ).fetchone()
        if cand is None:
            raise KeyError(f"不存在的配方版本: {recipe_version_id}")
        reqs = self.conn.execute(
            "SELECT * FROM recipe_requirements WHERE recipe_version_id = ? ORDER BY req_line_no",
            (recipe_version_id,),
        ).fetchall()
        outs = self.conn.execute(
            "SELECT * FROM recipe_outcomes WHERE recipe_version_id = ? ORDER BY probability_num * 1.0 / probability_den DESC, outcome_key",
            (recipe_version_id,),
        ).fetchall()
        return {
            "candidate": dict(cand),
            "requirements": [dict(r) for r in reqs],
            "outcomes": [dict(o) for o in outs],
        }

    # ------------------------------------------------------------------
    # 二期扩展表：跨平台挂单深度快照、多层汰换树计划、决策节点与槽位分配
    # ------------------------------------------------------------------

    def insert_platform_listings(self, listings: list[dict[str, Any]]) -> None:
        """批量保存四平台单件挂单深度快照。"""
        with self.conn:
            self.conn.executemany(
                """
                INSERT OR REPLACE INTO platform_market_listings(
                    listing_uid, snapshot_id, sku_id, platform, exact_wear,
                    unit_price, available_qty, buyer_fee_rate, seller_fee_rate,
                    recent_turnover, observed_at
                ) VALUES (
                    :listing_uid, :snapshot_id, :sku_id, :platform, :exact_wear,
                    :unit_price, :available_qty, :buyer_fee_rate, :seller_fee_rate,
                    :recent_turnover, :observed_at
                )
                """,
                listings,
            )

    def list_platform_listings(
        self,
        snapshot_id: Optional[str] = None,
        sku_id: Optional[str] = None,
        platform: Optional[Platform] = None,
    ) -> list[dict[str, Any]]:
        """查询多平台挂单深度快照。"""
        clauses: list[str] = []
        params: list[Any] = []
        if snapshot_id is not None:
            clauses.append("snapshot_id = ?")
            params.append(snapshot_id)
        if sku_id is not None:
            clauses.append("sku_id = ?")
            params.append(sku_id)
        if platform is not None:
            clauses.append("platform = ?")
            params.append(platform.value)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        cur = self.conn.execute(
            f"SELECT * FROM platform_market_listings {where} ORDER BY CAST(unit_price AS REAL) ASC, listing_uid ASC",
            params,
        )
        return [dict(r) for r in cur.fetchall()]

    def save_tree_plan_bundle(
        self,
        plan_row: dict[str, Any],
        node_rows: list[dict[str, Any]],
        allocation_rows: list[dict[str, Any]],
    ) -> None:
        """原子保存一份多层汰换树全局规划结果及其分支节点与槽位采购分配。"""
        with self.conn:
            self.conn.execute(
                """
                INSERT OR REPLACE INTO tradeup_tree_plans(
                    plan_id, direction, dict_fingerprint,
                    expected_total_cost, expected_net_payout, expected_net_profit,
                    peak_cash_required, expected_lockup_days, annualized_turnover_roi,
                    breakeven_max_drawdown_pct, strategy_flip_drawdown_pct,
                    stress_scenarios_json, created_at
                ) VALUES (
                    :plan_id, :direction, :dict_fingerprint,
                    :expected_total_cost, :expected_net_payout, :expected_net_profit,
                    :peak_cash_required, :expected_lockup_days, :annualized_turnover_roi,
                    :breakeven_max_drawdown_pct, :strategy_flip_drawdown_pct,
                    :stress_scenarios_json, :created_at
                )
                """,
                plan_row,
            )
            self.conn.execute(
                "DELETE FROM tradeup_tree_nodes WHERE plan_id = ?",
                (plan_row["plan_id"],),
            )
            self.conn.execute(
                "DELETE FROM tradeup_sourcing_allocations WHERE plan_id = ?",
                (plan_row["plan_id"],),
            )
            if node_rows:
                self.conn.executemany(
                    """
                    INSERT INTO tradeup_tree_nodes(
                        plan_id, node_id, parent_node_id, depth, dict_key,
                        exact_wear_decimal, reach_prob_num, reach_prob_den,
                        sell_value, substitute_value, craft_value, hold_value,
                        chosen_action, node_peak_cash
                    ) VALUES (
                        :plan_id, :node_id, :parent_node_id, :depth, :dict_key,
                        :exact_wear_decimal, :reach_prob_num, :reach_prob_den,
                        :sell_value, :substitute_value, :craft_value, :hold_value,
                        :chosen_action, :node_peak_cash
                    )
                    """,
                    node_rows,
                )
            if allocation_rows:
                self.conn.executemany(
                    """
                    INSERT INTO tradeup_sourcing_allocations(
                        plan_id, node_id, slot_no, source_type, platform,
                        asset_id, listing_uid, exact_wear, current_price,
                        max_acceptable_bid, decision_tag
                    ) VALUES (
                        :plan_id, :node_id, :slot_no, :source_type, :platform,
                        :asset_id, :listing_uid, :exact_wear, :current_price,
                        :max_acceptable_bid, :decision_tag
                    )
                    """,
                    allocation_rows,
                )

    def get_tree_plan_bundle(self, plan_id: str) -> dict[str, Any]:
        """读取指定多层汰换树计划的完整记录（主表 + 分支节点 + 采购分配）。"""
        plan = self.conn.execute(
            "SELECT * FROM tradeup_tree_plans WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
        if plan is None:
            raise KeyError(f"未找到汰换树规划记录: {plan_id}")
        nodes = self.conn.execute(
            "SELECT * FROM tradeup_tree_nodes WHERE plan_id = ? ORDER BY depth ASC, node_id ASC",
            (plan_id,),
        ).fetchall()
        allocs = self.conn.execute(
            "SELECT * FROM tradeup_sourcing_allocations WHERE plan_id = ? ORDER BY node_id ASC, slot_no ASC",
            (plan_id,),
        ).fetchall()
        return {
            "plan": dict(plan),
            "nodes": [dict(n) for n in nodes],
            "allocations": [dict(a) for a in allocs],
        }

    def list_tree_plans(self, limit: int = 20) -> list[dict[str, Any]]:
        """按创建时间倒序列出已保存的多层汰换树规划摘要。"""
        cur = self.conn.execute(
            "SELECT * FROM tradeup_tree_plans ORDER BY created_at DESC LIMIT ?",
            (limit,),
        )
        return [dict(r) for r in cur.fetchall()]

    # ------------------------------------------------------------------
    # 三期实盘接入：大商库存契约、四平台分表动态价位、跨平台最低价索引与大盘情绪
    # ------------------------------------------------------------------

    _PLATFORM_TABLE_MAP: dict[Platform, tuple[str, Decimal]] = {
        Platform.BUFF: ("price_quotes_buff", Decimal("0.025")),
        Platform.UU: ("price_quotes_uu", Decimal("0.020")),
        Platform.C5: ("price_quotes_c5", Decimal("0.020")),
        Platform.ECO: ("price_quotes_eco", Decimal("0.020")),
    }

    def upsert_platform_quote_tables(self, quotes: list[PriceQuote]) -> None:
        """将行情同步写入四张分平台最新价位表（buff/uu/c5/eco），并刷新受影响 SKU 的跨平台最低价索引。"""
        affected_skus: set[str] = set()
        grouped: dict[str, list[tuple[Any, ...]]] = {}
        for q in quotes:
            entry = self._PLATFORM_TABLE_MAP.get(q.platform)
            if entry is None:
                continue
            table_name, fee_rate = entry
            ask = None if (q.on_sale_count is not None and q.on_sale_count == 0) else q.lowest_ask
            bid = q.highest_bid
            spread_abs: Optional[Decimal] = None
            spread_pct: Optional[Decimal] = None
            if ask is not None and bid is not None and ask > Decimal("0"):
                spread_abs = (ask - bid).quantize(Decimal("0.01"))
                spread_pct = (((ask - bid) / ask) * Decimal("100")).quantize(Decimal("0.01"))
            instant_exit_net = (
                (bid * (Decimal("1") - fee_rate)).quantize(Decimal("0.01"))
                if bid is not None and bid > Decimal("0")
                else None
            )
            status = "zero_on_sale" if (q.on_sale_count == 0 and q.quote_status == "ok") else q.quote_status
            grouped.setdefault(table_name, []).append(
                (
                    q.sku_id,
                    str(ask) if ask is not None else None,
                    str(bid) if bid is not None else None,
                    q.on_sale_count,
                    q.buy_order_count,
                    q.recent_turnover,
                    str(spread_abs) if spread_abs is not None else None,
                    str(spread_pct) if spread_pct is not None else None,
                    str(instant_exit_net) if instant_exit_net is not None else None,
                    q.quoted_at,
                    status,
                    q.data_source,
                )
            )
            affected_skus.add(q.sku_id)

        if not grouped:
            return

        with self.conn:
            for table_name, rows in grouped.items():
                self.conn.executemany(
                    f"""
                    INSERT OR REPLACE INTO {table_name}(
                        sku_id, lowest_ask, highest_bid, on_sale_count, buy_order_count,
                        recent_turnover, spread_abs, spread_pct, instant_exit_net,
                        quoted_at, quote_status, data_source
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )

        if affected_skus:
            self.rebuild_cross_platform_best_index(sorted(affected_skus))

    def rebuild_cross_platform_best_index(
        self, sku_ids: Optional[list[str]] = None
    ) -> int:
        """从四张分平台表批量聚合计算每款饰品的跨平台最低买价、最优卖价与求购秒退净价索引（全内存向量化聚合）。"""
        plat_maps: dict[Platform, dict[str, sqlite3.Row]] = {}
        all_seen: set[str] = set()
        sku_filter = set(sku_ids) if sku_ids is not None else None

        for plat, (tbl, _) in self._PLATFORM_TABLE_MAP.items():
            rows = self.conn.execute(
                f"SELECT sku_id, lowest_ask, highest_bid, recent_turnover, quoted_at FROM {tbl}"
            ).fetchall()
            m: dict[str, sqlite3.Row] = {}
            for r in rows:
                sid = r["sku_id"]
                if sku_filter is None or sid in sku_filter:
                    m[sid] = r
                    all_seen.add(sid)
            plat_maps[plat] = m

        target_skus = sorted(all_seen) if sku_filter is None else [s for s in dict.fromkeys(sku_ids or []) if s in all_seen]
        if not target_skus:
            return 0

        upsert_rows: list[tuple[Any, ...]] = []

        for sku_id in target_skus:
            best_buy_plat: Optional[str] = None
            best_buy_price: Optional[Decimal] = None
            best_sell_plat: Optional[str] = None
            best_sell_net: Optional[Decimal] = None
            best_bid_plat: Optional[str] = None
            best_bid_net: Optional[Decimal] = None
            max_turnover = 0
            source_quoted_at = ""

            for plat, (_, fee_rate) in self._PLATFORM_TABLE_MAP.items():
                r = plat_maps[plat].get(sku_id)
                if r is None:
                    continue
                q_ts = str(r["quoted_at"] or "")
                if q_ts and q_ts > source_quoted_at:
                    source_quoted_at = q_ts
                if r["recent_turnover"] is not None and r["recent_turnover"] > max_turnover:
                    max_turnover = int(r["recent_turnover"])
                if r["lowest_ask"] is not None:
                    ask = Decimal(r["lowest_ask"])
                    if best_buy_price is None or ask < best_buy_price:
                        best_buy_price = ask
                        best_buy_plat = plat.value
                    sell_net = (ask * (Decimal("1") - fee_rate)).quantize(Decimal("0.01"))
                    if best_sell_net is None or sell_net < best_sell_net:
                        best_sell_net = sell_net
                        best_sell_plat = plat.value
                if r["highest_bid"] is not None:
                    bid = Decimal(r["highest_bid"])
                    bid_net = (bid * (Decimal("1") - fee_rate)).quantize(Decimal("0.01"))
                    if best_bid_net is None or bid_net > best_bid_net:
                        best_bid_net = bid_net
                        best_bid_plat = plat.value

            exit_disc: Optional[Decimal] = None
            if best_sell_net is not None and best_bid_net is not None and best_sell_net > Decimal("0"):
                exit_disc = (
                    ((best_sell_net - best_bid_net) / best_sell_net) * Decimal("100")
                ).quantize(Decimal("0.01"))

            if max_turnover >= 30:
                hot_tier = "hot"
            elif max_turnover >= 5:
                hot_tier = "warm"
            else:
                hot_tier = "cold"

            upsert_rows.append(
                (
                    sku_id,
                    best_buy_plat,
                    str(best_buy_price) if best_buy_price is not None else None,
                    best_sell_plat,
                    str(best_sell_net) if best_sell_net is not None else None,
                    best_bid_plat,
                    str(best_bid_net) if best_bid_net is not None else None,
                    str(exit_disc) if exit_disc is not None else None,
                    hot_tier,
                    source_quoted_at or datetime.now(timezone.utc).isoformat(),
                )
            )

        with self.conn:
            self.conn.executemany(
                """
                INSERT OR REPLACE INTO cross_platform_best_prices(
                    sku_id, best_buy_platform, best_buy_price,
                    best_sell_platform, best_sell_net,
                    best_instant_bid_platform, best_instant_bid_net,
                    exit_discount_pct, hot_tier, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                upsert_rows,
            )
        return len(upsert_rows)

    def purge_synthetic_quotes(self) -> int:
        """彻底清理实盘库中任何测试/演示合成假报价（防止假价格污染真实配方估值）。"""
        bad_where = (
            "WHERE data_source IN ('synthetic', 'fixed_acceptance_fixture') "
            "OR data_source LIKE 'synthetic%' OR data_source LIKE '%demo%' OR data_source LIKE '%fixture%'"
        )
        with self.conn:
            c1 = self.conn.execute(f"DELETE FROM item_price_quotes {bad_where}").rowcount
            for _, (tbl, _) in self._PLATFORM_TABLE_MAP.items():
                self.conn.execute(f"DELETE FROM {tbl} {bad_where}")
            self.conn.execute("DELETE FROM cross_platform_best_prices")
        self.rebuild_cross_platform_best_index()
        return c1

    def purge_demo_inventory_if_real_exists(self) -> int:
        """若库中已同步真实个人库存（如 buff_playwright / manual），自动清理 demo_user 演示假库存。"""
        real_cnt = self.conn.execute(
            "SELECT COUNT(*) FROM inventory_items WHERE account_id != 'demo_user' AND source NOT IN ('synthetic', 'market_csgo_public_counterexample')"
        ).fetchone()[0]
        if real_cnt <= 0:
            return 0
        with self.conn:
            self.conn.execute(
                "DELETE FROM purchase_asset_claims WHERE account_id = 'demo_user'"
            )
            deleted = self.conn.execute(
                "DELETE FROM inventory_items WHERE account_id = 'demo_user' OR source IN ('synthetic', 'market_csgo_public_counterexample')"
            ).rowcount
        return deleted

    def get_sku_lowest_market_ask(self, sku_id: Optional[str]) -> Optional[Decimal]:
        """获取指定单款当前实盘最低在售价（优先跨平台最低价索引，其次 BUFF 在售价）。"""
        if not sku_id:
            return None
        r = self.conn.execute(
            "SELECT best_buy_price FROM cross_platform_best_prices WHERE sku_id = ?",
            (sku_id,),
        ).fetchone()
        if r and r["best_buy_price"] is not None:
            return Decimal(str(r["best_buy_price"]))
        r2 = self.conn.execute(
            "SELECT lowest_ask FROM price_quotes_buff WHERE sku_id = ?",
            (sku_id,),
        ).fetchone()
        if r2 and r2["lowest_ask"] is not None:
            return Decimal(str(r2["lowest_ask"]))
        return None

    def update_inventory_item_cost(
        self,
        asset_id: str,
        acquired_cost: Optional[Decimal],
        account_id: Optional[str] = None,
    ) -> int:
        """允许用户在界面直接修改某件库存实物的到货价（单位：人民币元）。"""
        cost_str = f"{acquired_cost:.2f}" if acquired_cost is not None else None
        with self.conn:
            if account_id:
                return self.conn.execute(
                    "UPDATE inventory_items SET acquired_cost = ? WHERE asset_id = ? AND account_id = ?",
                    (cost_str, asset_id, account_id),
                ).rowcount
            return self.conn.execute(
                "UPDATE inventory_items SET acquired_cost = ? WHERE asset_id = ?",
                (cost_str, asset_id),
            ).rowcount

    def repair_buff_inventory_costs(self) -> int:
        """修正 BUFF 接口返回『分』为单位的历史到货价，并对缺到货价（来自旧项目/掉落）单件按当前单款最低报价回填。"""
        rows = self.conn.execute(
            "SELECT id, sku_id, acquired_cost FROM inventory_items WHERE source = 'buff_playwright'"
        ).fetchall()
        updates: list[tuple[Optional[str], int]] = []
        for r in rows:
            raw_c = r["acquired_cost"]
            lowest = self.get_sku_lowest_market_ask(r["sku_id"])
            new_dec: Optional[Decimal] = None
            if raw_c is not None and str(raw_c).strip() != "":
                s = str(raw_c).strip()
                # BUFF buy_price 原始整数单位为『分』（无小数点纯数字）
                if s.isdigit():
                    fen_val = Decimal(s) / Decimal("100")
                    # 若 BUFF 返回 1分/2分 占位符而真实市价显著更高（来自外部交易/先前项目），取单款最低报价
                    if fen_val <= Decimal("0.02") and lowest is not None and lowest >= Decimal("0.08"):
                        new_dec = lowest
                    else:
                        new_dec = fen_val
                else:
                    new_dec = Decimal(s)
            else:
                new_dec = lowest

            if new_dec is not None:
                formatted = f"{new_dec:.2f}"
                if formatted != raw_c:
                    updates.append((formatted, int(r["id"])))

        if updates:
            with self.conn:
                self.conn.executemany(
                    "UPDATE inventory_items SET acquired_cost = ? WHERE id = ?",
                    updates,
                )
        return len(updates)

    def batch_delete_purchase_orders(self, order_ids: list[str]) -> int:
        """批量删除采购清单并自动释放其关联的所有库存单件占用锁。"""
        clean_ids = [str(x).strip() for x in order_ids if str(x).strip()]
        if not clean_ids:
            return 0
        placeholders = ",".join("?" for _ in clean_ids)
        with self.conn:
            self.conn.execute(
                f"DELETE FROM purchase_asset_claims WHERE order_id IN ({placeholders})",
                clean_ids,
            )
            deleted = self.conn.execute(
                f"DELETE FROM purchase_orders WHERE order_id IN ({placeholders})",
                clean_ids,
            ).rowcount
        return deleted

    def recommend_selling_platform(self, sku_id: Optional[str]) -> dict[str, Any]:
        """综合四平台在售最低报价、扣费净回款、在售量、近期成交量与最新行情时间，给出推荐出售平台。"""
        if not sku_id:
            return {"platform": "—", "summary": "缺单款号", "quotes": []}
        candidates: list[dict[str, Any]] = []
        for plat, (tbl, fee_rate) in self._PLATFORM_TABLE_MAP.items():
            r = self.conn.execute(
                f"SELECT lowest_ask, highest_bid, on_sale_count, buy_order_count, recent_turnover, quoted_at FROM {tbl} WHERE sku_id = ?",
                (sku_id,),
            ).fetchone()
            if r is None or r["lowest_ask"] is None:
                continue
            ask = Decimal(str(r["lowest_ask"]))
            if ask <= Decimal("0"):
                continue
            net = (ask * (Decimal("1") - fee_rate)).quantize(Decimal("0.01"))
            on_sale = int(r["on_sale_count"] or 0)
            turnover = int(r["recent_turnover"] or 0)
            q_time = str(r["quoted_at"] or "")[:16].replace("T", " ")
            # 综合评分：优先保证在售深度/流通性（避免有价无市虚高孤品），同流通档取最高净到手，BUFF 主平台同分微优
            liq_factor = Decimal("1.0")
            if on_sale < 3:
                liq_factor = Decimal("0.88")
            elif on_sale >= 20:
                liq_factor = Decimal("1.02")
            if plat == Platform.BUFF:
                liq_factor += Decimal("0.01")
            score = net * liq_factor
            candidates.append(
                {
                    "platform": plat.value,
                    "lowest_ask": f"{ask:.2f}",
                    "net_payout": f"{net:.2f}",
                    "net_dec": net,
                    "on_sale_count": on_sale,
                    "recent_turnover": turnover,
                    "quoted_at": q_time,
                    "score": score,
                }
            )
        if not candidates:
            return {"platform": "—", "summary": "暂无各平台在售数据", "quotes": []}

        candidates.sort(key=lambda x: (-x["score"], -x["on_sale_count"]))
        best = candidates[0]
        liq_tag = "流通极佳" if best["on_sale_count"] >= 50 else ("流通正常" if best["on_sale_count"] >= 10 else "盘口偏浅")
        summary = (
            f"荐 {best['platform']} (挂¥{best['lowest_ask']}→净¥{best['net_payout']} · "
            f"在售{best['on_sale_count']} · {liq_tag})"
        )
        return {
            "platform": best["platform"],
            "lowest_ask": best["lowest_ask"],
            "net_payout": best["net_payout"],
            "on_sale_count": best["on_sale_count"],
            "recent_turnover": best["recent_turnover"],
            "quoted_at": best["quoted_at"],
            "summary": summary,
            "quotes": [
                {k: v for k, v in c.items() if k not in ("net_dec", "score")}
                for c in candidates
            ],
        }

    def get_platform_quote_table_counts(self) -> dict[str, int]:
        """返回四张分平台价位表及跨平台最低价索引的行数统计。"""
        counts: dict[str, int] = {}
        for plat, (tbl, _) in self._PLATFORM_TABLE_MAP.items():
            counts[plat.value] = int(self.conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
        counts["CROSS_INDEX"] = int(
            self.conn.execute("SELECT COUNT(*) FROM cross_platform_best_prices").fetchone()[0]
        )
        return counts

    def list_cross_platform_best_prices(
        self,
        hot_tier: Optional[str] = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        if hot_tier:
            cur = self.conn.execute(
                """
                SELECT * FROM cross_platform_best_prices
                WHERE hot_tier = ?
                ORDER BY updated_at DESC, sku_id ASC LIMIT ?
                """,
                (hot_tier, limit),
            )
        else:
            cur = self.conn.execute(
                """
                SELECT * FROM cross_platform_best_prices
                ORDER BY updated_at DESC, sku_id ASC LIMIT ?
                """,
                (limit,),
            )
        return [dict(r) for r in cur.fetchall()]

    # ---- 大商库存契约读写 ----

    def upsert_whale_account(
        self,
        whale_id: str,
        label: str,
        steam_id: str = "",
        source_provider: str = "external_rea",
        tags: Optional[list[str]] = None,
        notes: str = "",
    ) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT OR REPLACE INTO whale_inventory_accounts(
                    whale_id, label, steam_id, source_provider, tags_json, enabled, last_synced_at, notes
                ) VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    whale_id,
                    label,
                    steam_id,
                    source_provider,
                    json.dumps(tags or [], ensure_ascii=False),
                    datetime.now(timezone.utc).isoformat(),
                    notes,
                ),
            )

    def record_whale_inventory_items(self, items: list[dict[str, Any]]) -> int:
        if not items:
            return 0
        with self.conn:
            self.conn.executemany(
                """
                INSERT OR REPLACE INTO whale_inventory_items(
                    snapshot_id, whale_id, observed_at, asset_id, sku_id, dict_key,
                    full_name, paint_wear_decimal, estimated_unit_price, quantity, change_type
                ) VALUES (
                    :snapshot_id, :whale_id, :observed_at, :asset_id, :sku_id, :dict_key,
                    :full_name, :paint_wear_decimal, :estimated_unit_price, :quantity, :change_type
                )
                """,
                items,
            )
        return len(items)

    def list_whale_inventory(
        self, whale_id: Optional[str] = None, limit: int = 200
    ) -> dict[str, Any]:
        accounts = [
            dict(r)
            for r in self.conn.execute(
                "SELECT * FROM whale_inventory_accounts ORDER BY enabled DESC, whale_id ASC"
            ).fetchall()
        ]
        if whale_id:
            cur = self.conn.execute(
                """
                SELECT w.*, a.label AS whale_label
                FROM whale_inventory_items w
                JOIN whale_inventory_accounts a ON a.whale_id = w.whale_id
                WHERE w.whale_id = ?
                ORDER BY w.observed_at DESC, w.id DESC LIMIT ?
                """,
                (whale_id, limit),
            )
        else:
            cur = self.conn.execute(
                """
                SELECT w.*, a.label AS whale_label
                FROM whale_inventory_items w
                JOIN whale_inventory_accounts a ON a.whale_id = w.whale_id
                ORDER BY w.observed_at DESC, w.id DESC LIMIT ?
                """,
                (limit,),
            )
        return {"accounts": accounts, "items": [dict(r) for r in cur.fetchall()]}

    # ---- 大盘市场情绪读写 ----

    def save_market_sentiment(self, row: dict[str, Any]) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT OR REPLACE INTO market_sentiment_snapshots(
                    snapshot_id, observed_at, main_index_name, main_index_value,
                    main_chg_rate, sentiment_regime, sentiment_score, sub_indices_json, raw_source
                ) VALUES (
                    :snapshot_id, :observed_at, :main_index_name, :main_index_value,
                    :main_chg_rate, :sentiment_regime, :sentiment_score, :sub_indices_json, :raw_source
                )
                """,
                row,
            )

    def get_latest_market_sentiment(self) -> Optional[dict[str, Any]]:
        r = self.conn.execute(
            "SELECT * FROM market_sentiment_snapshots ORDER BY observed_at DESC LIMIT 1"
        ).fetchone()
        if r is None:
            return None
        d = dict(r)
        d["sub_indices"] = json.loads(d.get("sub_indices_json") or "[]")
        return d

    # ---- 闭环执行层：锁定单件挂单 & 5 阶段流转读写 ----

    def upsert_locked_listing(self, row: dict[str, Any]) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO order_locked_listings(
                    order_id, slot_no, sku_id, dict_key, platform, goods_id,
                    sell_order_id, asset_id, seller_user_id, exact_wear, paint_seed,
                    listing_price, max_acceptable_bid, target_wear_max,
                    watch_status, follow_error, locked_at, followed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(order_id, slot_no) DO UPDATE SET
                    sku_id=excluded.sku_id,
                    dict_key=excluded.dict_key,
                    platform=excluded.platform,
                    goods_id=excluded.goods_id,
                    sell_order_id=excluded.sell_order_id,
                    asset_id=excluded.asset_id,
                    seller_user_id=excluded.seller_user_id,
                    exact_wear=excluded.exact_wear,
                    paint_seed=excluded.paint_seed,
                    listing_price=excluded.listing_price,
                    max_acceptable_bid=excluded.max_acceptable_bid,
                    target_wear_max=excluded.target_wear_max,
                    watch_status=excluded.watch_status,
                    follow_error=excluded.follow_error,
                    locked_at=excluded.locked_at,
                    followed_at=excluded.followed_at
                """,
                (
                    str(row["order_id"]),
                    int(row["slot_no"]),
                    str(row["sku_id"]),
                    str(row["dict_key"]),
                    str(row.get("platform") or "BUFF"),
                    str(row.get("goods_id") or ""),
                    str(row["sell_order_id"]),
                    str(row.get("asset_id") or ""),
                    str(row.get("seller_user_id") or ""),
                    str(row.get("exact_wear") or ""),
                    int(row["paint_seed"]) if row.get("paint_seed") not in (None, "") else None,
                    str(row.get("listing_price") or ""),
                    str(row.get("max_acceptable_bid") or ""),
                    str(row.get("target_wear_max") or ""),
                    str(row.get("watch_status") or "LOCKED"),
                    str(row.get("follow_error") or ""),
                    str(row.get("locked_at") or now),
                    row.get("followed_at"),
                ),
            )

    def list_locked_listings(self, order_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM order_locked_listings WHERE order_id = ? ORDER BY slot_no ASC",
            (order_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def update_locked_listing_status(
        self,
        order_id: str,
        sell_order_id: str,
        watch_status: str,
        follow_error: str = "",
        followed_at: Optional[str] = None,
    ) -> None:
        with self.conn:
            self.conn.execute(
                """
                UPDATE order_locked_listings
                SET watch_status = ?, follow_error = ?, followed_at = COALESCE(?, followed_at)
                WHERE order_id = ? AND sell_order_id = ?
                """,
                (watch_status, follow_error, followed_at, order_id, sell_order_id),
            )

    def delete_locked_listing(self, order_id: str, slot_no: int) -> None:
        with self.conn:
            self.conn.execute(
                "DELETE FROM order_locked_listings WHERE order_id = ? AND slot_no = ?",
                (order_id, int(slot_no)),
            )

    def upsert_order_execution_state(self, order_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        now = datetime.now(timezone.utc).isoformat()
        cur = self.get_order_execution_state(order_id) or {"order_id": order_id, "stage": "FROZEN"}
        merged = {
            "order_id": order_id,
            "stage": updates.get("stage", cur.get("stage") or "FROZEN"),
            "actual_outcome_sku_id": updates.get("actual_outcome_sku_id", cur.get("actual_outcome_sku_id")),
            "actual_outcome_name": updates.get("actual_outcome_name", cur.get("actual_outcome_name")),
            "actual_outcome_asset_id": updates.get("actual_outcome_asset_id", cur.get("actual_outcome_asset_id")),
            "actual_outcome_wear": updates.get("actual_outcome_wear", cur.get("actual_outcome_wear")),
            "actual_outcome_unlock_at": updates.get("actual_outcome_unlock_at", cur.get("actual_outcome_unlock_at")),
            "target_sell_platform": updates.get("target_sell_platform", cur.get("target_sell_platform")),
            "target_sell_price": updates.get("target_sell_price", cur.get("target_sell_price")),
            "actual_sell_net": updates.get("actual_sell_net", cur.get("actual_sell_net")),
            "notes": updates.get("notes", cur.get("notes")),
            "updated_at": now,
        }
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO order_execution_state(
                    order_id, stage, actual_outcome_sku_id, actual_outcome_name,
                    actual_outcome_asset_id, actual_outcome_wear, actual_outcome_unlock_at,
                    target_sell_platform, target_sell_price, actual_sell_net, notes, updated_at
                ) VALUES (
                    :order_id, :stage, :actual_outcome_sku_id, :actual_outcome_name,
                    :actual_outcome_asset_id, :actual_outcome_wear, :actual_outcome_unlock_at,
                    :target_sell_platform, :target_sell_price, :actual_sell_net, :notes, :updated_at
                )
                ON CONFLICT(order_id) DO UPDATE SET
                    stage=excluded.stage,
                    actual_outcome_sku_id=excluded.actual_outcome_sku_id,
                    actual_outcome_name=excluded.actual_outcome_name,
                    actual_outcome_asset_id=excluded.actual_outcome_asset_id,
                    actual_outcome_wear=excluded.actual_outcome_wear,
                    actual_outcome_unlock_at=excluded.actual_outcome_unlock_at,
                    target_sell_platform=excluded.target_sell_platform,
                    target_sell_price=excluded.target_sell_price,
                    actual_sell_net=excluded.actual_sell_net,
                    notes=excluded.notes,
                    updated_at=excluded.updated_at
                """,
                merged,
            )
        return merged

    def get_order_execution_state(self, order_id: str) -> Optional[dict[str, Any]]:
        r = self.conn.execute(
            "SELECT * FROM order_execution_state WHERE order_id = ?",
            (order_id,),
        ).fetchone()
        return dict(r) if r else None

    # ---------- P0/P1: 持久化游标、Firepulse ID 映射、配额账本与真实新鲜度统计 ----------

    def get_sync_state(self, state_key: str, default: Optional[str] = None) -> Optional[str]:
        r = self.conn.execute(
            "SELECT state_value FROM sync_state WHERE state_key = ?",
            (state_key,),
        ).fetchone()
        return str(r[0]) if r else default

    def set_sync_state(self, state_key: str, state_value: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO sync_state(state_key, state_value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(state_key) DO UPDATE SET
                    state_value = excluded.state_value,
                    updated_at = excluded.updated_at
                """,
                (state_key, str(state_value), now),
            )

    def get_firepulse_id(self, sku_id: str) -> Optional[str]:
        r = self.conn.execute(
            "SELECT firepulse_id FROM firepulse_sku_map WHERE sku_id = ?",
            (sku_id,),
        ).fetchone()
        return str(r[0]) if r else None

    def upsert_firepulse_id(self, sku_id: str, firepulse_id: str, market_hash_name: str = "") -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO firepulse_sku_map(sku_id, firepulse_id, market_hash_name, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(sku_id) DO UPDATE SET
                    firepulse_id = excluded.firepulse_id,
                    market_hash_name = excluded.market_hash_name,
                    updated_at = excluded.updated_at
                """,
                (sku_id, str(firepulse_id), market_hash_name, now),
            )

    def get_api_quota_used(self, provider: str, quota_date: Optional[str] = None) -> int:
        day = quota_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        r = self.conn.execute(
            "SELECT calls_used FROM api_quota_ledger WHERE provider = ? AND quota_date = ?",
            (provider, day),
        ).fetchone()
        return int(r[0]) if r else 0

    def increment_api_quota(self, provider: str, delta: int = 1, quota_date: Optional[str] = None) -> int:
        day = quota_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        now = datetime.now(timezone.utc).isoformat()
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO api_quota_ledger(provider, quota_date, calls_used, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(provider, quota_date) DO UPDATE SET
                    calls_used = api_quota_ledger.calls_used + excluded.calls_used,
                    updated_at = excluded.updated_at
                """,
                (provider, day, int(delta), now),
            )
        return self.get_api_quota_used(provider, day)

    def get_quote_freshness_summary(self, stale_hours: int = 24) -> dict[str, Any]:
        """诚实统计四平台动态表的真实源时间分布（绝不用 MAX(quoted_at) 粉饰过期占比）。"""
        from datetime import timedelta

        cutoff = (datetime.now(timezone.utc) - timedelta(hours=stale_hours)).isoformat()
        row = self.conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN quoted_at >= ? THEN 1 ELSE 0 END) AS fresh_cnt,
                SUM(CASE WHEN quoted_at < ? OR quoted_at IS NULL OR quoted_at = '' THEN 1 ELSE 0 END) AS stale_cnt,
                MIN(quoted_at) AS oldest_at,
                MAX(quoted_at) AS newest_at
            FROM price_quotes_buff
            """,
            (cutoff, cutoff),
        ).fetchone()
        total = int(row["total"] or 0)
        fresh = int(row["fresh_cnt"] or 0)
        stale = int(row["stale_cnt"] or 0)
        stale_pct = round((stale / total * 100.0), 1) if total > 0 else 100.0
        fp_cnt = int(
            self.conn.execute(
                "SELECT COUNT(*) FROM price_quotes_buff WHERE data_source = 'firepulse_api'"
            ).fetchone()[0]
        )
        return {
            "stale_hours": stale_hours,
            "total_buff": total,
            "fresh_24h": fresh,
            "stale_24h": stale,
            "stale_pct": stale_pct,
            "oldest_quoted_at": row["oldest_at"],
            "newest_quoted_at": row["newest_at"],
            "firepulse_verified_skus": fp_cnt,
            "firepulse_used_today": self.get_api_quota_used("firepulse"),
            "firepulse_daily_limit": 4800,
            "sync_cursor_page": int(self.get_sync_state("csqaq_rolling_page", "1") or 1),
            "last_sync_error": self.get_sync_state("last_sync_error", "") or "",
            "last_fp_sync_at": self.get_sync_state("last_fp_sync_at", "") or "",
        }

    def prune_old_price_history(self, keep_per_sku_platform: int = 5) -> int:
        """安全瘦身 `item_price_quotes` 膨胀历史（按 (sku_id, platform) 仅保留最新 N 条）。"""
        with self.conn:
            deleted = self.conn.execute(
                """
                DELETE FROM item_price_quotes
                WHERE quote_id NOT IN (
                    SELECT quote_id FROM (
                        SELECT quote_id,
                               ROW_NUMBER() OVER (
                                   PARTITION BY sku_id, platform
                                   ORDER BY quoted_at DESC, quote_id DESC
                               ) AS rn
                        FROM item_price_quotes
                    )
                    WHERE rn <= ?
                )
                """,
                (max(1, int(keep_per_sku_platform)),),
            ).rowcount
        return int(deleted or 0)

    # ---------- M2: 小时级 OHLC 归档读取与 CSQAQ 官方库存监控异动存储 ----------

    def get_hourly_ohlc(
        self, sku_id: str, platform: Platform, limit: int = 168
    ) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT * FROM quote_hourly_ohlc
            WHERE sku_id = ? AND platform = ?
            ORDER BY hour_bucket DESC LIMIT ?
            """,
            (sku_id, platform.value, max(1, int(limit))),
        ).fetchall()
        return [dict(r) for r in rows]

    def upsert_whale_monitor_tasks(self, rows: list[dict[str, Any]]) -> int:
        if not rows:
            return 0
        now = datetime.now(timezone.utc).isoformat()
        payload = [
            (
                int(r["task_id"]),
                str(r.get("steam_id") or ""),
                str(r.get("steam_name") or ""),
                int(r.get("item_count") or 0),
                str(r["sum_value"]) if r.get("sum_value") is not None else None,
                str(r.get("traded_at") or ""),
                int(r["latest_snapshot_id"]) if r.get("latest_snapshot_id") is not None else None,
                int(r.get("subs_count") or 0),
                str(r.get("updated_at") or now),
            )
            for r in rows
        ]
        with self.conn:
            self.conn.executemany(
                """
                INSERT INTO whale_monitor_tasks(
                    task_id, steam_id, steam_name, item_count, sum_value,
                    traded_at, latest_snapshot_id, subs_count, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    steam_id = excluded.steam_id,
                    steam_name = excluded.steam_name,
                    item_count = excluded.item_count,
                    sum_value = excluded.sum_value,
                    traded_at = excluded.traded_at,
                    latest_snapshot_id = COALESCE(excluded.latest_snapshot_id, whale_monitor_tasks.latest_snapshot_id),
                    subs_count = excluded.subs_count,
                    updated_at = excluded.updated_at
                """,
                payload,
            )
        return len(payload)

    def list_whale_monitor_tasks(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT * FROM whale_monitor_tasks
            ORDER BY subs_count DESC, item_count DESC, task_id ASC
            LIMIT ?
            """,
            (max(1, int(limit)),),
        ).fetchall()
        return [dict(r) for r in rows]

    def upsert_whale_sku_flow_7d(self, rows: list[dict[str, Any]]) -> int:
        if not rows:
            return 0
        now = datetime.now(timezone.utc).isoformat()
        payload = [
            (
                str(r["sku_id"]),
                int(r.get("cd_recover_7d_qty") or 0),
                int(r.get("storage_withdraw_7d_qty") or 0),
                int(r.get("sell_or_store_7d_qty") or 0),
                int(r.get("inferred_tradeup_burn_7d_qty") or 0),
                int(r.get("whale_concentrated_holders") or 0),
                str(r.get("updated_at") or now),
            )
            for r in rows
            if r.get("sku_id")
        ]
        if not payload:
            return 0
        with self.conn:
            self.conn.executemany(
                """
                INSERT INTO whale_sku_flow_7d(
                    sku_id, cd_recover_7d_qty, storage_withdraw_7d_qty,
                    sell_or_store_7d_qty, inferred_tradeup_burn_7d_qty,
                    whale_concentrated_holders, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sku_id) DO UPDATE SET
                    cd_recover_7d_qty = excluded.cd_recover_7d_qty,
                    storage_withdraw_7d_qty = excluded.storage_withdraw_7d_qty,
                    sell_or_store_7d_qty = excluded.sell_or_store_7d_qty,
                    inferred_tradeup_burn_7d_qty = excluded.inferred_tradeup_burn_7d_qty,
                    whale_concentrated_holders = excluded.whale_concentrated_holders,
                    updated_at = excluded.updated_at
                """,
                payload,
            )
        return len(payload)

    def get_whale_sku_flow_map(self) -> dict[str, dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM whale_sku_flow_7d").fetchall()
        return {str(r["sku_id"]): dict(r) for r in rows}
