"""库存单件汰换资格三条件判定（可交易 + 有涂装 + 有高一级品质产物池）与原因诊断。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Optional

from cs2_tradeup.dictionary.loader import DataDictionary
from cs2_tradeup.domain import (
    NO_TRADEUP_POOL_SOURCES,
    Category,
    InventoryAsset,
    MarketSku,
    PaintEntry,
    Rarity,
)


class EligibilityCode(str, Enum):
    """库存单件资格诊断状态码。"""

    ELIGIBLE = "ELIGIBLE"
    CLAIMED_BY_ORDER = "CLAIMED_BY_ORDER"
    PENDING_VERIFY = "PENDING_VERIFY"
    COOLDOWN_LOCKED = "COOLDOWN_LOCKED"
    NOT_TRADABLE = "NOT_TRADABLE"
    VANILLA_NO_PAINT = "VANILLA_NO_PAINT"
    CONTRABAND_EXCLUDED = "CONTRABAND_EXCLUDED"
    SPECIAL_SOURCE_EXCLUDED = "SPECIAL_SOURCE_EXCLUDED"
    MAX_TIER_ENDPOINT = "MAX_TIER_ENDPOINT"
    SOUVENIR_COVERT_NO_5IN1 = "SOUVENIR_COVERT_NO_5IN1"
    NO_HIGHER_TIER_POOL = "NO_HIGHER_TIER_POOL"


@dataclass(frozen=True)
class AssetEligibilityResult:
    """单件库存饰品的资格判定结果。"""

    asset: InventoryAsset
    eligible: bool
    code: EligibilityCode
    reason: str
    precise_wear_available: bool
    resolved_sku: Optional[MarketSku] = None
    paint_entry: Optional[PaintEntry] = None
    collection: str = ""
    next_pool_count: int = 0
    warnings: tuple[str, ...] = ()


def check_asset_eligibility(
    asset: InventoryAsset,
    dictionary: DataDictionary,
    reference_time: Optional[str] = None,
    claimed_by_order_id: Optional[str] = None,
) -> AssetEligibilityResult:
    """核对单件库存饰品是否满足汰换材料三条件，并给出精确原因说明。

    规则：
    1. 仍保留在库存视图中，不可选时明确给出原因；
    2. 已被有效采购单认领占用时不可重复选材；
    3. 跨快照未见、交易状态未知或来源资料缺失时标为待核（PENDING_VERIFY）；
    4. 同时核对：可交易（含冷却解锁时间）、有涂装、当前来源及类别存在高一级品质产物池；
    5. 仅缺精确磨损时仍具备汰换资格，但标明无法精算确定磨损。
    """
    # 0. 解析 SKU 与涂装字典项
    sku: Optional[MarketSku] = None
    if asset.sku_id:
        sku = dictionary.skus_by_id.get(asset.sku_id)
    if sku is None and asset.full_name:
        sku = dictionary.lookup_sku_by_full_name(asset.full_name)

    paint_entry: Optional[PaintEntry] = None
    if asset.dict_key:
        paint_entry = dictionary.get_paint_entry(asset.dict_key)
    elif sku is not None and not sku.is_vanilla:
        paint_entry = dictionary.get_paint_entry(sku.dict_key)

    is_vanilla = False
    if sku is not None and sku.is_vanilla:
        is_vanilla = True
    elif asset.dict_key and asset.dict_key.endswith("|"):
        is_vanilla = True
    elif asset.full_name and "★" in asset.full_name and "|" not in asset.full_name and "｜" not in asset.full_name:
        is_vanilla = True

    wear_known = (asset.paint_wear is not None) or (asset.paint_wear_hex is not None)

    # 先检查待核与占用状态
    if asset.missing_in_latest:
        return AssetEligibilityResult(
            asset=asset,
            eligible=False,
            code=EligibilityCode.PENDING_VERIFY,
            reason="最新快照中暂时未见该资产，库存状态待核（未直接推断为已售出）",
            precise_wear_available=wear_known,
            resolved_sku=sku,
            paint_entry=paint_entry,
        )

    # 优先判定明确不可交易或 7 天保护期（即使未匹配武器涂装字典，如服役勋章 / 不可交易涂鸦，也必须如实报状态）
    if asset.tradable is False:
        if asset.tradable_after:
            return AssetEligibilityResult(
                asset=asset,
                eligible=False,
                code=EligibilityCode.COOLDOWN_LOCKED,
                reason=f"处于 7 天交易冷却保护期，解锁时间: {asset.tradable_after}",
                precise_wear_available=wear_known,
                resolved_sku=sku,
                paint_entry=paint_entry,
                collection=paint_entry.collection if paint_entry else "",
            )
        return AssetEligibilityResult(
            asset=asset,
            eligible=False,
            code=EligibilityCode.NOT_TRADABLE,
            reason="饰品当前处于不可交易状态（如服役勋章、限制工具或不可出售物品）",
            precise_wear_available=wear_known,
            resolved_sku=sku,
            paint_entry=paint_entry,
            collection=paint_entry.collection if paint_entry else "",
        )

    if not asset.source_verified or asset.tradable is None:
        return AssetEligibilityResult(
            asset=asset,
            eligible=False,
            code=EligibilityCode.PENDING_VERIFY,
            reason="交易状态或来源资料缺失，标记待核",
            precise_wear_available=wear_known,
            resolved_sku=sku,
            paint_entry=paint_entry,
        )

    if not is_vanilla and paint_entry is None:
        return AssetEligibilityResult(
            asset=asset,
            eligible=False,
            code=EligibilityCode.PENDING_VERIFY,
            reason="未能在有涂装静态字典表中核实该饰品来源与涂装资料，标记待核",
            precise_wear_available=wear_known,
            resolved_sku=sku,
        )

    if claimed_by_order_id:
        return AssetEligibilityResult(
            asset=asset,
            eligible=False,
            code=EligibilityCode.CLAIMED_BY_ORDER,
            reason=f"已被有效采购清单 {claimed_by_order_id} 占用，不能重复使用",
            precise_wear_available=wear_known,
            resolved_sku=sku,
            paint_entry=paint_entry,
            collection=paint_entry.collection if paint_entry else "",
        )

    # 条件 1：可交易（结合观察时状态与实际解锁时间 tradable_after）
    in_cooldown = False
    if not asset.tradable:
        if asset.tradable_after:
            in_cooldown = True
        else:
            return AssetEligibilityResult(
                asset=asset,
                eligible=False,
                code=EligibilityCode.NOT_TRADABLE,
                reason="饰品当前处于不可交易状态",
                precise_wear_available=wear_known,
                resolved_sku=sku,
                paint_entry=paint_entry,
                collection=paint_entry.collection if paint_entry else "",
            )
    elif asset.tradable_after and reference_time and asset.tradable_after > reference_time:
        in_cooldown = True

    if in_cooldown:
        return AssetEligibilityResult(
            asset=asset,
            eligible=False,
            code=EligibilityCode.COOLDOWN_LOCKED,
            reason=f"处于 7 天交易冷却保护期，解锁时间: {asset.tradable_after}",
            precise_wear_available=wear_known,
            resolved_sku=sku,
            paint_entry=paint_entry,
            collection=paint_entry.collection if paint_entry else "",
        )

    # 条件 2：有涂装（无涂装原版刀不能作为投入材料）
    if is_vanilla:
        return AssetEligibilityResult(
            asset=asset,
            eligible=False,
            code=EligibilityCode.VANILLA_NO_PAINT,
            reason="无涂装原版刀不能作为汰换投入材料",
            precise_wear_available=False,
            resolved_sku=sku,
        )

    assert paint_entry is not None
    collection = paint_entry.collection

    # 条件 3：有高一级品质产物池
    if paint_entry.rarity == Rarity.CONTRABAND:
        return AssetEligibilityResult(
            asset=asset,
            eligible=False,
            code=EligibilityCode.CONTRABAND_EXCLUDED,
            reason=f"品质为「违禁」（来源：{collection}），不参与汰换",
            precise_wear_available=wear_known,
            resolved_sku=sku,
            paint_entry=paint_entry,
            collection=collection,
        )

    if paint_entry.rarity == Rarity.EXTRAORDINARY or paint_entry.is_star:
        return AssetEligibilityResult(
            asset=asset,
            eligible=False,
            code=EligibilityCode.MAX_TIER_ENDPOINT,
            reason="刀具与手套（非凡品质）已是汰换终点，无更高一级产物池",
            precise_wear_available=wear_known,
            resolved_sku=sku,
            paint_entry=paint_entry,
            collection=collection,
        )

    if collection in NO_TRADEUP_POOL_SOURCES:
        return AssetEligibilityResult(
            asset=asset,
            eligible=False,
            code=EligibilityCode.SPECIAL_SOURCE_EXCLUDED,
            reason=f"来源「{collection}」无合法汰换产物池，不可参与汰换",
            precise_wear_available=wear_known,
            resolved_sku=sku,
            paint_entry=paint_entry,
            collection=collection,
        )

    if paint_entry.rarity == Rarity.COVERT and paint_entry.category == Category.SOUVENIR:
        return AssetEligibilityResult(
            asset=asset,
            eligible=False,
            code=EligibilityCode.SOUVENIR_COVERT_NO_5IN1,
            reason="五合一不接收纪念品类别的隐秘饰品",
            precise_wear_available=wear_known,
            resolved_sku=sku,
            paint_entry=paint_entry,
            collection=collection,
        )

    output_category = (
        Category.STATTRAK
        if paint_entry.category == Category.STATTRAK
        else Category.NORMAL
    )
    outcomes, pool_warnings = dictionary.get_next_tier_outcomes(
        collection=collection,
        input_rarity=paint_entry.rarity,
        output_category=output_category,
    )
    if not outcomes:
        detail_msg = (
            f"来源「{collection}」在类别「{output_category.value}」下无高一级品质产物池"
        )
        if paint_entry.rarity == Rarity.COVERT and output_category == Category.STATTRAK:
            # 区分纯手套箱与无非凡池（如创世终端机）
            normal_star, _ = dictionary.get_next_tier_outcomes(
                collection=collection,
                input_rarity=Rarity.COVERT,
                output_category=Category.NORMAL,
            )
            if normal_star:
                detail_msg = (
                    f"来源「{collection}」非凡池仅有手套（无暗金刀具），全暗金五合一无合格产物池"
                )
        return AssetEligibilityResult(
            asset=asset,
            eligible=False,
            code=EligibilityCode.NO_HIGHER_TIER_POOL,
            reason=detail_msg,
            precise_wear_available=wear_known,
            resolved_sku=sku,
            paint_entry=paint_entry,
            collection=collection,
            warnings=tuple(pool_warnings),
        )

    extra_warnings = list(pool_warnings)
    if paint_entry.float_mismatch_with_normal:
        extra_warnings.append(
            f"字典第 {paint_entry.csv_line} 行区间 [{paint_entry.raw_min_str}, {paint_entry.raw_max_str}] "
            f"与同涂装普通款 [{paint_entry.canonical_min_float:g}, {paint_entry.canonical_max_float:g}] 不一致，待核"
        )

    reason_text = (
        f"合格：可交易、有涂装，来源「{collection}」对应 {len(outcomes)} 种高一级候选产物"
    )
    if not wear_known:
        reason_text += "（缺精确磨损：可判定资格与概率，暂无法精算确定磨损）"

    return AssetEligibilityResult(
        asset=asset,
        eligible=True,
        code=EligibilityCode.ELIGIBLE,
        reason=reason_text,
        precise_wear_available=wear_known,
        resolved_sku=sku,
        paint_entry=paint_entry,
        collection=collection,
        next_pool_count=len(outcomes),
        warnings=tuple(extra_warnings),
    )
