"""跨平台最优混合采购、单平台成本对照与库存优先核销（替代价值）模块。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Optional, Sequence

from cs2_tradeup.dictionary.loader import DataDictionary
from cs2_tradeup.domain import InventoryAsset, Platform
from cs2_tradeup.engine.wear import to_exact_decimal

TRADE_PLATFORMS: tuple[Platform, ...] = (
    Platform.BUFF,
    Platform.UU,
    Platform.C5,
    Platform.ECO,
)

DEFAULT_SELLER_FEE_RATES: dict[Platform, Decimal] = {
    Platform.BUFF: Decimal("0.025"),
    Platform.UU: Decimal("0.020"),
    Platform.C5: Decimal("0.020"),
    Platform.ECO: Decimal("0.020"),
}


@dataclass(frozen=True)
class MarketListing:
    """四平台单件或外观档深度在售挂单。"""

    listing_uid: str
    sku_id: str
    platform: Platform
    unit_price: Decimal
    exact_wear: Optional[Decimal] = None
    available_qty: int = 1
    buyer_fee_rate: Decimal = Decimal("0")
    seller_fee_rate: Optional[Decimal] = None
    recent_turnover: Optional[int] = None
    observed_at: str = ""

    @property
    def effective_seller_fee_rate(self) -> Decimal:
        if self.seller_fee_rate is not None:
            return self.seller_fee_rate
        return DEFAULT_SELLER_FEE_RATES.get(self.platform, Decimal("0.025"))

    @property
    def landed_unit_cost(self) -> Decimal:
        """含买方费率后的实际落地采购单价。"""
        return self.unit_price * (Decimal("1") + self.buyer_fee_rate)

    @property
    def net_sell_proceeds(self) -> Decimal:
        """扣除该平台卖方费率后的净到手回款。"""
        return self.unit_price * (Decimal("1") - self.effective_seller_fee_rate)


@dataclass(frozen=True)
class SourcingSlotRequirement:
    """配方中对某一单款（及可选磨损上限）的采购数量需求。"""

    requirement_id: str
    sku_id: str
    quantity: int
    max_wear: Optional[Decimal] = None
    label: str = ""


@dataclass(frozen=True)
class SourcedItemAllocation:
    """单条采购或库存核销分配明细。"""

    requirement_id: str
    sku_id: str
    quantity: int
    source_type: str  # "inventory" | "listing"
    platform: Optional[Platform]
    listing_uid: Optional[str]
    asset_id: Optional[str]
    exact_wear: Optional[Decimal]
    unit_cost: Decimal  # 外购为落地单价；库存核销为其替代价值（外购节省成本）
    cash_outlay: Decimal  # 实际需支付现金（库存为 0）
    substitute_value: Optional[Decimal] = None  # 仅库存核销时有值


@dataclass(frozen=True)
class PlatformSourcingPlan:
    """单一平台或跨平台混合的全套采购执行方案。"""

    platform_label: str  # "BUFF" | "UU" | "C5" | "ECO" | "MIXED"
    feasible: bool
    total_cost: Optional[Decimal]  # 含外购现金 + 库存替代成本口径总成本
    external_cash_cost: Optional[Decimal]  # 仅需实际掏出的外购现金
    inventory_substitute_value: Decimal
    allocations: tuple[SourcedItemAllocation, ...]
    shortfall_by_requirement: dict[str, int]
    expected_net_profit: Optional[Decimal] = None
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class CrossPlatformSourcingResult:
    """四单平台对照 + 跨平台最优混合采购 + 库存核销汇总。"""

    single_platform_plans: dict[Platform, PlatformSourcingPlan]
    optimal_mixed_plan: PlatformSourcingPlan
    best_single_platform: Optional[Platform]
    savings_vs_best_single: Optional[Decimal]
    inventory_offset_count: int
    total_inventory_substitute_value: Decimal
    expected_net_payout: Optional[Decimal]
    warnings: tuple[str, ...] = ()


def _parse_iso(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def _is_asset_available(
    asset: InventoryAsset,
    claimed_asset_ids: set[str],
    reference_time: Optional[str],
) -> bool:
    if asset.asset_id in claimed_asset_ids:
        return False
    if asset.missing_in_latest or not asset.source_verified:
        return False
    if asset.tradable is not True:
        return False
    if asset.tradable_after and reference_time:
        t_after = _parse_iso(asset.tradable_after)
        t_ref = _parse_iso(reference_time)
        if t_after is not None and t_ref is not None and t_after > t_ref:
            return False
    return True


def is_listing_allowed_by_dictionary(
    listing: MarketListing,
    dictionary: Optional[DataDictionary],
) -> tuple[bool, Optional[str]]:
    """严格遵循首轮字典约束：27 款仅 BUFF 单款隔离与 uu_goods='0' 跳过。"""
    if dictionary is None:
        return True, None
    sku = dictionary.skus_by_id.get(listing.sku_id)
    if sku is None:
        return True, None
    if sku.is_buff_only and listing.platform != Platform.BUFF:
        return (
            False,
            f"单款 {sku.sku_id} 属 27 款仅 BUFF 号隔离单款，已跳过 {listing.platform.value} 挂单",
        )
    if sku.valid_platform_id(listing.platform) is None:
        return (
            False,
            f"单款 {sku.sku_id} 在 {listing.platform.value} 无有效平台商品号（含 uu_goods='0' 跳过），已隔离",
        )
    return True, None


def _listing_matches_requirement(
    listing: MarketListing,
    req: SourcingSlotRequirement,
) -> bool:
    if listing.sku_id != req.sku_id or listing.available_qty <= 0:
        return False
    if req.max_wear is not None and listing.exact_wear is not None:
        if listing.exact_wear > req.max_wear:
            return False
    return True


def _allocate_for_platforms(
    requirements: Sequence[SourcingSlotRequirement],
    listings: Sequence[MarketListing],
    allowed_platforms: tuple[Platform, ...],
    platform_label: str,
    available_inventory: Sequence[InventoryAsset],
    claimed_asset_ids: set[str],
    reference_time: Optional[str],
    dictionary: Optional[DataDictionary],
    expected_net_payout: Optional[Decimal],
) -> PlatformSourcingPlan:
    warnings: list[str] = []
    allowed_set = set(allowed_platforms)

    # 1. 过滤合规挂单并建立剩余可购量池
    eligible_listings: list[MarketListing] = []
    for lst in listings:
        if lst.platform not in allowed_set or lst.available_qty <= 0:
            continue
        ok, warn = is_listing_allowed_by_dictionary(lst, dictionary)
        if not ok:
            if warn:
                warnings.append(warn)
            continue
        eligible_listings.append(lst)

    remaining_qty: dict[str, int] = {lst.listing_uid: lst.available_qty for lst in eligible_listings}

    # 2. 筛选当前可用未占用库存
    used_asset_ids: set[str] = set()
    usable_assets = [
        a
        for a in available_inventory
        if _is_asset_available(a, claimed_asset_ids, reference_time)
    ]

    allocations: list[SourcedItemAllocation] = []
    shortfall: dict[str, int] = {}
    external_cash_total = Decimal("0")
    inv_sub_total = Decimal("0")

    for req in requirements:
        need = req.quantity
        if need <= 0:
            continue

        # 找出所有满足该需求规格的候选外购挂单（按落地单价升序、磨损升序）
        cand_listings = [
            lst
            for lst in eligible_listings
            if _listing_matches_requirement(lst, req) and remaining_qty[lst.listing_uid] > 0
        ]
        cand_listings.sort(
            key=lambda x: (
                x.landed_unit_cost,
                x.exact_wear if x.exact_wear is not None else Decimal("1"),
                x.listing_uid,
            )
        )

        # 2a. 库存优先核销：匹配同 sku_id 且满足 max_wear 的实物（优先使用低磨损或已持有实物）
        matched_assets: list[InventoryAsset] = []
        for asset in usable_assets:
            if asset.asset_id in used_asset_ids:
                continue
            if asset.sku_id != req.sku_id:
                continue
            if req.max_wear is not None:
                if asset.paint_wear is None:
                    continue
                if to_exact_decimal(asset.paint_wear) > req.max_wear:
                    continue
            matched_assets.append(asset)

        matched_assets.sort(
            key=lambda a: (
                to_exact_decimal(a.paint_wear) if a.paint_wear is not None else Decimal("1"),
                a.asset_id,
            )
        )

        # 为了显式计算每件核销库存的替代价值（若不核销，本需外购的边际挂单落地价），
        # 先构造一份不消费库存时的外购单价序列
        external_unit_prices_for_sub: list[Decimal] = []
        for lst in cand_listings:
            take_cap = min(remaining_qty[lst.listing_uid], need - len(external_unit_prices_for_sub))
            if take_cap <= 0:
                break
            external_unit_prices_for_sub.extend([lst.landed_unit_cost] * take_cap)

        inv_used_here = 0
        for asset in matched_assets[:need]:
            used_asset_ids.add(asset.asset_id)
            # 若存在对应外购替代价，取对应最贵被替代边际单价；若无外部挂单可比，则退回历史取得成本或 0
            if external_unit_prices_for_sub:
                sub_val = external_unit_prices_for_sub.pop()
            elif asset.acquired_cost is not None:
                sub_val = asset.acquired_cost
                warnings.append(
                    f"库存单件 {asset.asset_id} 缺少外部同规格挂单参照，替代价值暂以取得成本 {sub_val} 计"
                )
            else:
                sub_val = Decimal("0")
                warnings.append(
                    f"库存单件 {asset.asset_id} 缺少外部同规格挂单与取得成本，替代价值暂记 0"
                )

            wear_dec = to_exact_decimal(asset.paint_wear) if asset.paint_wear is not None else None
            allocations.append(
                SourcedItemAllocation(
                    requirement_id=req.requirement_id,
                    sku_id=req.sku_id,
                    quantity=1,
                    source_type="inventory",
                    platform=None,
                    listing_uid=None,
                    asset_id=asset.asset_id,
                    exact_wear=wear_dec,
                    unit_cost=sub_val,
                    cash_outlay=Decimal("0"),
                    substitute_value=sub_val,
                )
            )
            inv_sub_total += sub_val
            inv_used_here += 1

        need_buy = need - inv_used_here

        # 2b. 剩余需求按含买方费率落地单价跨允许平台贪心吃单
        for lst in cand_listings:
            if need_buy <= 0:
                break
            avail = remaining_qty[lst.listing_uid]
            if avail <= 0:
                continue
            take = min(avail, need_buy)
            remaining_qty[lst.listing_uid] -= take
            need_buy -= take
            unit_c = lst.landed_unit_cost
            cash_c = unit_c * Decimal(take)
            external_cash_total += cash_c
            allocations.append(
                SourcedItemAllocation(
                    requirement_id=req.requirement_id,
                    sku_id=req.sku_id,
                    quantity=take,
                    source_type="listing",
                    platform=lst.platform,
                    listing_uid=lst.listing_uid,
                    asset_id=None,
                    exact_wear=lst.exact_wear,
                    unit_cost=unit_c,
                    cash_outlay=cash_c,
                    substitute_value=None,
                )
            )

        if need_buy > 0:
            shortfall[req.requirement_id] = need_buy

    feasible = len(shortfall) == 0
    if feasible:
        total_cost = external_cash_total + inv_sub_total
        exp_profit = (
            expected_net_payout - total_cost if expected_net_payout is not None else None
        )
    else:
        total_cost = None
        exp_profit = None

    return PlatformSourcingPlan(
        platform_label=platform_label,
        feasible=feasible,
        total_cost=total_cost,
        external_cash_cost=external_cash_total if feasible else None,
        inventory_substitute_value=inv_sub_total,
        allocations=tuple(allocations),
        shortfall_by_requirement=shortfall,
        expected_net_profit=exp_profit,
        warnings=tuple(dict.fromkeys(warnings)),
    )


def solve_optimal_sourcing(
    requirements: Sequence[SourcingSlotRequirement],
    listings: Sequence[MarketListing],
    available_inventory: Sequence[InventoryAsset] = (),
    claimed_asset_ids: Optional[set[str]] = None,
    reference_time: Optional[str] = None,
    dictionary: Optional[DataDictionary] = None,
    expected_net_payout: Optional[Decimal] = None,
) -> CrossPlatformSourcingResult:
    """同时输出 BUFF/UU/C5/ECO 四单平台全套采购成本与跨平台最优混合采购方案。"""
    claimed = claimed_asset_ids or set()
    single_plans: dict[Platform, PlatformSourcingPlan] = {}
    all_warnings: list[str] = []

    for plat in TRADE_PLATFORMS:
        plan = _allocate_for_platforms(
            requirements=requirements,
            listings=listings,
            allowed_platforms=(plat,),
            platform_label=plat.value,
            available_inventory=available_inventory,
            claimed_asset_ids=claimed,
            reference_time=reference_time,
            dictionary=dictionary,
            expected_net_payout=expected_net_payout,
        )
        single_plans[plat] = plan
        all_warnings.extend(plan.warnings)

    mixed_plan = _allocate_for_platforms(
        requirements=requirements,
        listings=listings,
        allowed_platforms=TRADE_PLATFORMS,
        platform_label="MIXED",
        available_inventory=available_inventory,
        claimed_asset_ids=claimed,
        reference_time=reference_time,
        dictionary=dictionary,
        expected_net_payout=expected_net_payout,
    )
    all_warnings.extend(mixed_plan.warnings)

    feasible_singles = [
        (plat, plan)
        for plat, plan in single_plans.items()
        if plan.feasible and plan.total_cost is not None
    ]
    best_single: Optional[Platform] = None
    savings: Optional[Decimal] = None
    if feasible_singles:
        feasible_singles.sort(key=lambda x: (x[1].total_cost, x[0].value))
        best_single = feasible_singles[0][0]
        if mixed_plan.feasible and mixed_plan.total_cost is not None:
            best_single_cost = feasible_singles[0][1].total_cost
            assert best_single_cost is not None
            savings = best_single_cost - mixed_plan.total_cost

    inv_count = sum(a.quantity for a in mixed_plan.allocations if a.source_type == "inventory")

    return CrossPlatformSourcingResult(
        single_platform_plans=single_plans,
        optimal_mixed_plan=mixed_plan,
        best_single_platform=best_single,
        savings_vs_best_single=savings,
        inventory_offset_count=inv_count,
        total_inventory_substitute_value=mixed_plan.inventory_substitute_value,
        expected_net_payout=expected_net_payout,
        warnings=tuple(dict.fromkeys(all_warnings)),
    )


def best_net_sell_offer(
    sku_id: str,
    listings: Sequence[MarketListing],
    dictionary: Optional[DataDictionary] = None,
    seller_fee_overrides: Optional[dict[Platform, Decimal]] = None,
) -> tuple[Optional[Decimal], Optional[Platform]]:
    """计算某单款在四平台中直接售出的最高扣费后净回款及对应平台。"""
    best_net: Optional[Decimal] = None
    best_plat: Optional[Platform] = None
    for lst in listings:
        if lst.sku_id != sku_id or lst.available_qty <= 0:
            continue
        if lst.platform not in TRADE_PLATFORMS:
            continue
        ok, _ = is_listing_allowed_by_dictionary(lst, dictionary)
        if not ok:
            continue
        fee = (
            seller_fee_overrides[lst.platform]
            if (seller_fee_overrides and lst.platform in seller_fee_overrides)
            else lst.effective_seller_fee_rate
        )
        net = lst.unit_price * (Decimal("1") - fee)
        if best_net is None or net > best_net:
            best_net = net
            best_plat = lst.platform
    return best_net, best_plat
