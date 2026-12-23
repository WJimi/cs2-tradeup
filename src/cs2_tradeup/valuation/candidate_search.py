"""结合条件快照、可用库存与平台报价的离线候选配方搜索与落库冻结服务（用户故事 #8、#10、#11）。"""

from __future__ import annotations

import json
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional

from cs2_tradeup.dictionary.loader import DataDictionary
from cs2_tradeup.domain import Category, Exterior, Platform, PriceQuote, Rarity
from cs2_tradeup.engine.contract import MaterialSlot, evaluate_tradeup_contract
from cs2_tradeup.engine.eligibility import AssetEligibilityResult, EligibilityCode
from cs2_tradeup.storage.repository import FilterConditionSnapshot, TradeUpRepository
from cs2_tradeup.valuation.calculator import RecipeValuation, valuate_contract

_DEFAULT_REP_WEAR_FOR_EXTERIOR: dict[Exterior, Decimal] = {
    Exterior.FACTORY_NEW: Decimal("0.035"),
    Exterior.MINIMAL_WEAR: Decimal("0.11"),
    Exterior.FIELD_TESTED: Decimal("0.22"),
    Exterior.WELL_WORN: Decimal("0.41"),
    Exterior.BATTLE_SCARRED: Decimal("0.65"),
}


@dataclass(frozen=True)
class CandidateSearchHit:
    """一次本地候选查询得到的一份可复算方案。"""

    candidate_id: str
    search_id: str
    condition_id: str
    recipe_version_id: str
    valuation: RecipeValuation
    used_inventory_assets: tuple[AssetEligibilityResult, ...]


def _pick_representative_wear(min_f: float, max_f: float, ext: Exterior) -> Decimal:
    """在没有指定单件精确磨损的补买槽位上，取该外观档与整款区间交集的精确中点（不提前四位截断）。"""
    bounds = {
        Exterior.FACTORY_NEW: (Decimal("0"), Decimal("0.07")),
        Exterior.MINIMAL_WEAR: (Decimal("0.07"), Decimal("0.15")),
        Exterior.FIELD_TESTED: (Decimal("0.15"), Decimal("0.38")),
        Exterior.WELL_WORN: (Decimal("0.38"), Decimal("0.45")),
        Exterior.BATTLE_SCARRED: (Decimal("0.45"), Decimal("1.0")),
    }
    lo_b, hi_b = bounds[ext]
    lo = max(Decimal(str(min_f)), lo_b)
    hi = min(Decimal(str(max_f)), hi_b)
    if hi <= lo:
        return _DEFAULT_REP_WEAR_FOR_EXTERIOR[ext]
    return (lo + hi) / Decimal("2")


def load_quotes_map_from_repo(
    repo: TradeUpRepository,
    as_of: Optional[str] = None,
) -> dict[tuple[str, Platform], PriceQuote]:
    """从业务库批量加载各单款在各平台的最新报价快照（as_of=None 时直接走四平台最新分表极速读取）。"""
    qmap: dict[tuple[str, Platform], PriceQuote] = {}
    if as_of is None:
        plat_tables = (
            (Platform.BUFF, "price_quotes_buff"),
            (Platform.UU, "price_quotes_uu"),
            (Platform.C5, "price_quotes_c5"),
            (Platform.ECO, "price_quotes_eco"),
        )
        for plat, tbl in plat_tables:
            for row in repo.conn.execute(f"SELECT * FROM {tbl}").fetchall():
                qmap[(row["sku_id"], plat)] = PriceQuote(
                    sku_id=row["sku_id"],
                    platform=plat,
                    quoted_at=row["quoted_at"],
                    lowest_ask=Decimal(row["lowest_ask"]) if row["lowest_ask"] is not None else None,
                    highest_bid=Decimal(row["highest_bid"]) if row["highest_bid"] is not None else None,
                    on_sale_count=row["on_sale_count"],
                    buy_order_count=row["buy_order_count"],
                    recent_turnover=row["recent_turnover"],
                    currency="CNY",
                    quote_status=row["quote_status"],
                    data_source=row["data_source"],
                )
        if qmap:
            return qmap

    if as_of is not None:
        cur = repo.conn.execute(
            """
            SELECT * FROM item_price_quotes
            WHERE quoted_at <= ?
            ORDER BY quoted_at ASC, quote_id ASC
            """,
            (as_of,),
        )
    else:
        cur = repo.conn.execute(
            "SELECT * FROM item_price_quotes ORDER BY quoted_at ASC, quote_id ASC"
        )
    for row in cur.fetchall():
        plat = Platform(row["platform"])
        qmap[(row["sku_id"], plat)] = PriceQuote(
            sku_id=row["sku_id"],
            platform=plat,
            quoted_at=row["quoted_at"],
            lowest_ask=Decimal(row["lowest_ask"])
            if row["lowest_ask"] is not None
            else None,
            highest_bid=Decimal(row["highest_bid"])
            if row["highest_bid"] is not None
            else None,
            on_sale_count=row["on_sale_count"],
            buy_order_count=row["buy_order_count"],
            recent_turnover=row["recent_turnover"],
            currency=row["currency"],
            quote_status=row["quote_status"],
            data_source=row["data_source"],
            extra_note=row["extra_note"],
        )
    return qmap


def make_version_ts_id(suffix_hex: Optional[str] = None) -> str:
    """按东八区本地时间生成可读配方版本名：YYMMDD-HHMM-xxxx（如 261219-0035-1c94）。"""
    cst = timezone(timedelta(hours=8))
    now_local = datetime.now(cst)
    sfx = (suffix_hex or uuid.uuid4().hex[:4]).lower()[:4]
    return f"{now_local.strftime('%y%m%d-%H%M')}-{sfx}"


def persist_valuation_as_candidate(
    repo: TradeUpRepository,
    dictionary: DataDictionary,
    condition: FilterConditionSnapshot,
    valuation: RecipeValuation,
    search_id: Optional[str] = None,
    recipe_version_id: Optional[str] = None,
    candidate_id: Optional[str] = None,
) -> CandidateSearchHit:
    """将一份已计算的配方估值结果冻结写入候选配方表、材料需求表和可能产物表。"""
    repo.save_filter_condition(condition)
    sid = search_id or f"search-{uuid.uuid4().hex[:8]}"
    rvid = recipe_version_id or make_version_ts_id()
    cid = candidate_id or f"cand-{uuid.uuid4().hex[:10]}"

    contract = valuation.contract
    assert contract.valid and contract.contract_type and contract.input_rarity and contract.output_rarity and contract.output_category

    be_pct = valuation.breakeven_probability_pct
    cand_row = {
        "candidate_id": cid,
        "search_id": sid,
        "condition_id": condition.condition_id,
        "recipe_version_id": rvid,
        "dict_fingerprint": dictionary.fingerprint,
        "generated_at": valuation.reference_time,
        "contract_type": contract.contract_type,
        "input_rarity": contract.input_rarity.value,
        "output_rarity": contract.output_rarity.value,
        "output_category": contract.output_category.value,
        "avg_normalized_wear": str(contract.average_normalized_wear)
        if contract.average_normalized_wear is not None
        else None,
        "total_cost": str(valuation.total_cost)
        if valuation.total_cost is not None
        else "PENDING",
        "owned_cost": str(valuation.owned_cost),
        "cash_topup_needed": str(valuation.cash_topup_needed)
        if valuation.cash_topup_needed is not None
        else "PENDING",
        "pricing_platform": valuation.pricing_platform.value,
        "seller_fee_rate": str(valuation.seller_fee_rate),
        "quote_timestamp_ref": valuation.quote_timestamp_ref,
        "expected_net_payout": str(valuation.expected_net_payout)
        if valuation.expected_net_payout is not None
        else None,
        "expected_net_profit": str(valuation.expected_net_profit)
        if valuation.expected_net_profit is not None
        else None,
        "roi": str(valuation.roi) if valuation.roi is not None else None,
        "breakeven_prob": str(be_pct) if be_pct is not None else None,
        "unpriced_prob": str(valuation.unpriced_probability_pct),
        "complete_pricing": 1 if valuation.complete_pricing else 0,
        "cooldown_unlock_at": valuation.cooldown_unlock_at,
        "estimated_exit_days": None,
        "pending_verify": 1 if contract.pending_verify else 0,
        "warnings_json": json.dumps(
            list(contract.warnings) + list(valuation.liquidity_warnings),
            ensure_ascii=False,
        ),
    }

    req_rows = []
    for req in valuation.requirements:
        req_rows.append(
            {
                "recipe_version_id": rvid,
                "req_line_no": req.req_line_no,
                "collection": req.collection,
                "dict_key": req.dict_key,
                "sku_id": req.representative_sku.sku_id
                if req.representative_sku
                else None,
                "required_count": req.required_count,
                "owned_count": req.owned_used_count,
                "need_buy_count": req.need_buy_count,
                "max_wear_limit": str(max(req.sample_wears))
                if req.sample_wears
                else None,
                "sample_wears_json": json.dumps(
                    [str(w) for w in req.sample_wears], ensure_ascii=False
                ),
                "reference_unit_price": str(req.reference_buy_unit_price)
                if req.reference_buy_unit_price is not None
                else None,
                "reference_platform": valuation.pricing_platform.value,
                "reference_quoted_at": req.reference_buy_quoted_at,
            }
        )

    out_rows = []
    for vo in valuation.valued_outcomes:
        out = vo.outcome
        contrib_dicts = [
            {
                "collection": c.collection,
                "input_count": c.input_count,
                "total_inputs": c.total_inputs,
                "source_weight": f"{c.source_weight.numerator}/{c.source_weight.denominator}",
                "pool_size": c.pool_size,
                "contribution": f"{c.contribution.numerator}/{c.contribution.denominator}",
            }
            for c in out.source_contributions
        ]
        out_rows.append(
            {
                "recipe_version_id": rvid,
                "outcome_key": out.spec.dict_key,
                "sku_id": out.sku.sku_id if out.sku else None,
                "display_name": out.display_name,
                "source_contributions_json": json.dumps(
                    contrib_dicts, ensure_ascii=False
                ),
                "probability_num": out.probability.numerator,
                "probability_den": out.probability.denominator,
                "probability_pct": str(out.probability_pct),
                "predicted_wear": str(out.predicted_wear)
                if out.predicted_wear is not None
                else None,
                "exterior": out.exterior.value if out.exterior else None,
                "reference_ask_price": str(vo.reference_ask_price)
                if vo.reference_ask_price is not None
                else None,
                "seller_fee_rate": str(vo.seller_fee_rate),
                "net_payout": str(vo.net_payout) if vo.net_payout is not None else None,
                "reference_platform": vo.pricing_platform.value,
                "reference_quoted_at": vo.primary_quote.quoted_at
                if vo.primary_quote
                else None,
                "on_sale_count": vo.primary_quote.on_sale_count
                if vo.primary_quote
                else None,
                "recent_turnover": vo.primary_quote.recent_turnover
                if vo.primary_quote
                else None,
                "is_priced": 1 if vo.is_priced else 0,
            }
        )

    repo.save_candidate_bundle(cand_row, req_rows, out_rows)
    return CandidateSearchHit(
        candidate_id=cid,
        search_id=sid,
        condition_id=condition.condition_id,
        recipe_version_id=rvid,
        valuation=valuation,
        used_inventory_assets=(),
    )


def search_candidate_recipes(
    dictionary: DataDictionary,
    repo: TradeUpRepository,
    condition: FilterConditionSnapshot,
    snapshot_id: Optional[str] = None,
    include_over_budget: bool = False,
    include_unpriced: bool = True,
    persist_results: bool = True,
    buy_wear_overrides: Optional[dict[str, Decimal | str | float]] = None,
    use_latest_quotes: bool = False,
) -> list[CandidateSearchHit]:
    """基于当前行情表、可选库存快照及筛选条件搜索可离线复算的候选配方。

    搜索策略：
    1. 加载最新有效报价快照与指定库存快照（区分 ELIGIBLE 可用件与 CLAIMED_BY_ORDER 占用件）；
    2. 对每个满足筛选条件（收藏品、品质、类别）且在当前平台已有材料报价（或已有可用库存）的单款，
       优先使用已持有可用库存实物，不足部分按当前平台在售价补齐至 10 件（或隐秘 5 件）；
    3. 独立计算产物概率与磨损、执行估值与风控，并按预算、保本概率、收益筛选和排序。
    """
    repo.save_filter_condition(condition)
    quotes_map = load_quotes_map_from_repo(
        repo, as_of=None if use_latest_quotes else condition.created_at
    )

    eligible_by_dict_key: dict[str, list[AssetEligibilityResult]] = defaultdict(list)
    claimed_counts: Counter[str] = Counter()
    if snapshot_id is not None:
        inv_results = repo.list_snapshot_inventory(
            snapshot_id=snapshot_id,
            dictionary=dictionary,
            reference_time=condition.created_at,
        )
        for r in inv_results:
            dk = r.paint_entry.dict_key if r.paint_entry else (r.asset.dict_key or "")
            if r.eligible:
                eligible_by_dict_key[dk].append(r)
            elif r.code == EligibilityCode.CLAIMED_BY_ORDER and dk:
                claimed_counts[dk] += 1

    # 筛选候选投入单款
    allowed_colls = set(condition.collections) if condition.collections else None
    search_id = f"search-{uuid.uuid4().hex[:8]}"
    hits: list[CandidateSearchHit] = []

    for sku in sorted(dictionary.skus_by_id.values(), key=lambda s: s.sku_id):
        if sku.is_vanilla or sku.exterior is None:
            continue
        pe = dictionary.get_paint_entry(sku.dict_key)
        if pe is None or not pe.collection:
            continue
        if allowed_colls is not None and pe.collection not in allowed_colls:
            continue
        if condition.rarity is not None and pe.rarity != condition.rarity:
            continue
        if condition.category is not None and pe.category.value != condition.category:
            continue
        if pe.rarity in (Rarity.EXTRAORDINARY, Rarity.CONTRABAND):
            continue

        # 需要么在定价平台有可用在售价，要么库存已持有足够数量
        q = quotes_map.get((sku.sku_id, condition.pricing_platform))
        has_buy_quote = (
            q is not None and q.quote_status == "ok" and q.lowest_ask is not None
        )
        owned_for_sku = [
            r
            for r in eligible_by_dict_key.get(sku.dict_key, [])
            if (r.resolved_sku is None or r.resolved_sku.exterior == sku.exterior)
        ]
        n_needed = 5 if pe.rarity == Rarity.COVERT else 10
        if not has_buy_quote and len(owned_for_sku) < n_needed:
            continue

        # 组装材料槽位：先放入已持有可用库存，再补买剩余件数
        used_owned = owned_for_sku[:n_needed]
        need_buy = n_needed - len(used_owned)
        if buy_wear_overrides and sku.sku_id in buy_wear_overrides:
            rep_wear = Decimal(str(buy_wear_overrides[sku.sku_id]))
        elif buy_wear_overrides and sku.dict_key in buy_wear_overrides:
            rep_wear = Decimal(str(buy_wear_overrides[sku.dict_key]))
        elif used_owned and all(r.asset.paint_wear is not None for r in used_owned):
            # 若已持有同外观样本且未显式指定补买磨损上限，默认按同档位已持有均值磨损作为补买磨损基准
            avg_owned_w = sum(Decimal(str(r.asset.paint_wear)) for r in used_owned) / Decimal(len(used_owned))
            rep_wear = avg_owned_w
        else:
            rep_wear = _pick_representative_wear(
                pe.canonical_min_float, pe.canonical_max_float, sku.exterior
            )

        slots: list[MaterialSlot] = []
        unlock_times: list[str] = []
        for r in used_owned:
            slots.append(
                MaterialSlot(
                    dict_key=pe.dict_key,
                    wear=r.asset.paint_wear if r.asset.paint_wear is not None else rep_wear,
                    wear_hex=r.asset.paint_wear_hex,
                    asset=r.asset,
                    unit_cost=r.asset.acquired_cost,
                    is_owned=True,
                )
            )
            if r.asset.tradable_after:
                unlock_times.append(r.asset.tradable_after)

        for _ in range(need_buy):
            slots.append(
                MaterialSlot(
                    dict_key=pe.dict_key,
                    wear=rep_wear,
                    unit_cost=q.lowest_ask if q is not None else None,
                    is_owned=False,
                )
            )

        contract = evaluate_tradeup_contract(slots, dictionary)
        if not contract.valid:
            continue

        if condition.target_exterior:
            if not any(
                o.exterior and o.exterior.value == condition.target_exterior
                for o in contract.outcomes
            ):
                continue

        val = valuate_contract(
            contract=contract,
            dictionary=dictionary,
            quotes_by_sku_platform=quotes_map,
            pricing_platform=condition.pricing_platform,
            seller_fee_rate=condition.seller_fee_rate,
            reference_time=condition.created_at,
            cash_budget=condition.max_cash_topup,
            max_total_cost_budget=condition.max_total_cost,
            claimed_counts_by_dict_key=dict(claimed_counts),
            asset_unlock_times=unlock_times,
        )

        # 条件过滤
        if not include_unpriced and not val.complete_pricing:
            continue
        if not include_over_budget:
            if val.within_cash_budget is False:
                continue
            if val.within_total_cost_budget is False:
                continue
        if condition.min_breakeven_prob is not None and val.complete_pricing:
            if (
                val.breakeven_probability_pct is None
                or val.breakeven_probability_pct < condition.min_breakeven_prob
            ):
                continue
        if condition.min_expected_profit is not None and val.complete_pricing:
            if (
                val.expected_net_profit is None
                or val.expected_net_profit < condition.min_expected_profit
            ):
                continue
        if condition.min_roi is not None and val.complete_pricing:
            if val.roi is None or val.roi < condition.min_roi:
                continue

        rvid = make_version_ts_id()
        cid = f"cand-{uuid.uuid4().hex[:10]}"
        if persist_results:
            saved = persist_valuation_as_candidate(
                repo=repo,
                dictionary=dictionary,
                condition=condition,
                valuation=val,
                search_id=search_id,
                recipe_version_id=rvid,
                candidate_id=cid,
            )
            hits.append(
                CandidateSearchHit(
                    candidate_id=saved.candidate_id,
                    search_id=saved.search_id,
                    condition_id=saved.condition_id,
                    recipe_version_id=saved.recipe_version_id,
                    valuation=val,
                    used_inventory_assets=tuple(used_owned),
                )
            )
        else:
            hits.append(
                CandidateSearchHit(
                    candidate_id=cid,
                    search_id=search_id,
                    condition_id=condition.condition_id,
                    recipe_version_id=rvid,
                    valuation=val,
                    used_inventory_assets=tuple(used_owned),
                )
            )

    # 补充双来源（1+9 / 3+7 / 五合一 1+4 / 2+3）与三来源（1+2+7）主料+最便宜垫子组合搜索
    priced_by_tier: dict[tuple[Rarity, Category], list[tuple[Decimal, Any, Any, Decimal]]] = defaultdict(list)
    for sku in dictionary.skus_by_id.values():
        if sku.is_vanilla or sku.exterior is None:
            continue
        pe = dictionary.get_paint_entry(sku.dict_key)
        if pe is None or not pe.collection or pe.rarity in (Rarity.EXTRAORDINARY, Rarity.CONTRABAND):
            continue
        if allowed_colls is not None and pe.collection not in allowed_colls:
            continue
        if condition.rarity is not None and pe.rarity != condition.rarity:
            continue
        if condition.category is not None and pe.category.value != condition.category:
            continue
        q = quotes_map.get((sku.sku_id, condition.pricing_platform))
        if q is None or q.quote_status != "ok" or q.lowest_ask is None:
            continue
        rep_w = _pick_representative_wear(pe.canonical_min_float, pe.canonical_max_float, sku.exterior)
        priced_by_tier[(pe.rarity, pe.category)].append((q.lowest_ask, sku, pe, rep_w))

    for (rar, _cat), entries in priced_by_tier.items():
        # 每个收藏品仅保留最便宜的 1 个代表单款作为垫子候选，避免组合爆炸
        cheapest_by_coll: dict[str, tuple[Decimal, Any, Any, Decimal]] = {}
        for item in sorted(entries, key=lambda x: x[0]):
            coll = item[2].collection
            if coll not in cheapest_by_coll:
                cheapest_by_coll[coll] = item
        if len(cheapest_by_coll) < 2:
            continue
        ordered_colls = sorted(cheapest_by_coll.values(), key=lambda x: x[0])
        filler_a = ordered_colls[0]  # 最便宜垫子收藏品
        filler_b = ordered_colls[1] if len(ordered_colls) >= 2 else None

        splits = ((1, 4), (2, 3)) if rar == Rarity.COVERT else ((1, 9), (3, 7))
        for target_item in ordered_colls[1:6]:
            for n_main, n_fill in splits:
                mix_slots = [
                    MaterialSlot(target_item[2].dict_key, wear=target_item[3], unit_cost=target_item[0])
                    for _ in range(n_main)
                ] + [
                    MaterialSlot(filler_a[2].dict_key, wear=filler_a[3], unit_cost=filler_a[0])
                    for _ in range(n_fill)
                ]
                mix_ev = evaluate_tradeup_contract(mix_slots, dictionary)
                if not mix_ev.valid:
                    continue
                mix_val = valuate_contract(
                    contract=mix_ev,
                    dictionary=dictionary,
                    quotes_by_sku_platform=quotes_map,
                    pricing_platform=condition.pricing_platform,
                    seller_fee_rate=condition.seller_fee_rate,
                    reference_time=condition.created_at,
                    cash_budget=condition.max_cash_topup,
                    max_total_cost_budget=condition.max_total_cost,
                )
                if not include_unpriced and not mix_val.complete_pricing:
                    continue
                if not include_over_budget and (mix_val.within_cash_budget is False or mix_val.within_total_cost_budget is False):
                    continue
                rvid = make_version_ts_id()
                cid = f"cand-{uuid.uuid4().hex[:10]}"
                if persist_results:
                    saved = persist_valuation_as_candidate(repo, dictionary, condition, mix_val, search_id, rvid, cid)
                    hits.append(saved)
                else:
                    hits.append(CandidateSearchHit(cid, search_id, condition.condition_id, rvid, mix_val, ()))

        # 三来源 1+2+7（当存在 ≥3 个有价收藏品且为十合一时）
        if rar != Rarity.COVERT and len(ordered_colls) >= 3 and filler_b is not None:
            third = ordered_colls[2]
            tri_slots = (
                [MaterialSlot(third[2].dict_key, wear=third[3], unit_cost=third[0])]
                + [MaterialSlot(filler_b[2].dict_key, wear=filler_b[3], unit_cost=filler_b[0]) for _ in range(2)]
                + [MaterialSlot(filler_a[2].dict_key, wear=filler_a[3], unit_cost=filler_a[0]) for _ in range(7)]
            )
            tri_ev = evaluate_tradeup_contract(tri_slots, dictionary)
            if tri_ev.valid:
                tri_val = valuate_contract(
                    tri_ev,
                    dictionary,
                    quotes_map,
                    pricing_platform=condition.pricing_platform,
                    seller_fee_rate=condition.seller_fee_rate,
                    reference_time=condition.created_at,
                    cash_budget=condition.max_cash_topup,
                    max_total_cost_budget=condition.max_total_cost,
                )
                if (include_unpriced or tri_val.complete_pricing) and (
                    include_over_budget or (tri_val.within_cash_budget is not False and tri_val.within_total_cost_budget is not False)
                ):
                    rvid = f"ver-{uuid.uuid4().hex[:10]}"
                    cid = f"cand-{uuid.uuid4().hex[:10]}"
                    if persist_results:
                        hits.append(persist_valuation_as_candidate(repo, dictionary, condition, tri_val, search_id, rvid, cid))
                    else:
                        hits.append(CandidateSearchHit(cid, search_id, condition.condition_id, rvid, tri_val, ()))

    def _sort_key(hit: CandidateSearchHit):
        v = hit.valuation
        complete_rank = 1 if v.complete_pricing else 0
        if condition.sort_by == "breakeven_prob":
            primary = v.breakeven_probability_pct or Decimal("-999999")
        elif condition.sort_by == "roi":
            primary = v.roi_pct or Decimal("-999999")
        elif condition.sort_by == "lowest_cash_topup":
            primary = -(v.cash_topup_needed or Decimal("999999"))
        else:
            primary = v.expected_net_profit or Decimal("-999999")
        return (-complete_rank, -primary, hit.recipe_version_id)

    hits.sort(key=_sort_key)
    return hits
