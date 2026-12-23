"""独立 Web 前端后端 HTTP + JSON API 服务（严格按七张业务表与 filters.json 组织，共享 SQLite WAL 库）。"""

from __future__ import annotations

import json
import mimetypes
import traceback
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

from cs2_tradeup.dictionary.links import build_platform_links
from cs2_tradeup.dictionary.loader import DataDictionary
from cs2_tradeup.domain import (
    Category,
    Exterior,
    InventoryAsset,
    MarketSku,
    Platform,
    PriceQuote,
    Rarity,
)
from cs2_tradeup.engine import (
    EligibilityCode,
    MaterialSlot,
    evaluate_tradeup_contract,
)
from cs2_tradeup.storage import (
    AssetAlreadyClaimedError,
    DuplicateAssetInSnapshotError,
    TradeUpRepository,
)
from cs2_tradeup.storage.filters_store import (
    DEFAULT_FILTERS_PATH,
    filters_to_snapshot,
    load_filters,
    parse_range,
    save_filters,
)
from cs2_tradeup.tui.demo_fixtures import (
    DEMO_REFERENCE_TIME,
    DEMO_SNAPSHOT_ID,
    seed_demo_ColdStart_workspace,
)
from cs2_tradeup.valuation import (
    RecipeValuation,
    search_candidate_recipes,
)

STATIC_DIR = Path(__file__).with_name("static")


def _fmt_ts_code(iso_ts: str, suffix: str = "") -> str:
    """按东八区时间格式化为 YYMMDD-HHMM-xxxx（如 261219-0035-1c94）。"""
    from datetime import timedelta

    cst = timezone(timedelta(hours=8))
    dt_obj: Optional[datetime] = None
    if iso_ts:
        try:
            dt_obj = datetime.fromisoformat(iso_ts.replace("Z", "+00:00")).astimezone(cst)
        except Exception:
            dt_obj = None
    if dt_obj is None:
        dt_obj = datetime.now(cst)
    base = dt_obj.strftime("%y%m%d-%H%M")
    clean_sfx = "".join(ch for ch in suffix.lower() if ch in "0123456789abcdef")[-4:]
    if not clean_sfx:
        clean_sfx = uuid.uuid4().hex[:4]
    return f"{base}-{clean_sfx}"


def _fmt_full_wear(val: Optional[Decimal | float | str]) -> str:
    """完整输出精确磨损十进制小数（严禁 .4f/.6f 截断 BUFF / IEEE-754 原始磨损位数）。"""
    if val is None or val == "":
        return "—"
    if isinstance(val, float):
        d = Decimal(str(val))
    elif isinstance(val, Decimal):
        d = val
    else:
        try:
            d = Decimal(str(val))
        except Exception:
            return str(val)
    # 28位无限循环小数（如 1/3）最多保留 17 位有效 IEEE-754 精度，有限小数完整保留原位
    s = format(d, "f")
    if "." in s:
        int_p, frac_p = s.split(".", 1)
        if len(frac_p) > 17:
            d = d.quantize(Decimal("0.00000000000000001"))
            s = format(d, "f")
        s = s.rstrip("0")
        if s.endswith("."):
            s += "0"
    return s


def _build_collection_multitier_tree(
    ctx: "ForgeWebContext",
    repo: TradeUpRepository,
    collections: list[str],
    pruned_keys: set[str],
    custom_slots: dict[str, int],
    exterior_pref: str = "",
) -> dict[str, Any]:
    """基于五张静态表 + 实盘四平台报价构建真正的多品质阶梯汰换树，并由未裁剪分支生成每一层的候选配方。

    核心数学规则：
    - 一阶一品质（消费级 → 工业级 → 军规级 → 受限 → 保密 → 隐秘 → ★非凡）；
    - 相邻两阶之间的一次合成即为一个候选配方（一层汰换 = 一个配方）；
    - 裁剪掉某单种（pruned_keys）或拖拽修改投入配比（custom_slots）会实时重算各层候选配方与整条多层树 EV。
    """
    from fractions import Fraction

    from cs2_tradeup.domain import RARITY_ORDER
    from cs2_tradeup.planner import (
        CraftStageSpec,
        OutcomeBranchSpec,
        evaluate_multistage_tree,
        run_stress_test,
    )
    from cs2_tradeup.valuation.calculator import valuate_contract
    from cs2_tradeup.valuation.candidate_search import (
        _pick_representative_wear,
        load_quotes_map_from_repo,
    )

    use_live = ctx.has_live_quotes
    now_ref = datetime.now(timezone.utc).isoformat() if use_live else DEMO_REFERENCE_TIME
    quotes_map = load_quotes_map_from_repo(repo, as_of=None if use_live else DEMO_REFERENCE_TIME)

    clean_colls = [c.strip() for c in collections if c.strip() in ctx.dd.known_collections]
    if not clean_colls:
        clean_colls = ["2021 殒命大厦收藏品"]

    ext_order = (
        [Exterior(exterior_pref)]
        if exterior_pref in {e.value for e in Exterior}
        else [
            Exterior.FIELD_TESTED,
            Exterior.MINIMAL_WEAR,
            Exterior.FACTORY_NEW,
            Exterior.WELL_WORN,
            Exterior.BATTLE_SCARRED,
        ]
    )

    def _best_sku_quote(dict_key: str, is_vanilla: bool) -> dict[str, Any]:
        if is_vanilla:
            sku = ctx.dd.lookup_sku(dict_key, None)
            if not sku:
                return {"sku_id": "", "exterior": "无涂装", "buff_ask": None, "uu_ask": None, "best_ask": None, "best_plat": None, "best_net": None}
            qb = quotes_map.get((sku.sku_id, Platform.BUFF))
            qu = quotes_map.get((sku.sku_id, Platform.UU))
            b_ask = qb.lowest_ask if (qb and qb.lowest_ask) else None
            u_ask = qu.lowest_ask if (qu and qu.lowest_ask) else None
            cands = [(p, a) for p, a in (("BUFF", b_ask), ("UU", u_ask)) if a is not None]
            cands.sort(key=lambda x: x[1])
            best_plat, best_ask = cands[0] if cands else (None, None)
            fee = Decimal("0.025") if best_plat == "BUFF" else Decimal("0.020")
            return {
                "sku_id": sku.sku_id,
                "exterior": "无涂装",
                "ext_enum": None,
                "buff_ask": b_ask,
                "uu_ask": u_ask,
                "best_ask": best_ask,
                "best_plat": best_plat,
                "best_net": (best_ask * (Decimal("1") - fee)).quantize(Decimal("0.01")) if best_ask else None,
            }

        chosen_sku: Optional[MarketSku] = None
        chosen_ext: Optional[Exterior] = None
        b_ask: Optional[Decimal] = None
        u_ask: Optional[Decimal] = None
        best_ask: Optional[Decimal] = None
        best_plat: Optional[str] = None

        for ext in ext_order:
            sku = ctx.dd.lookup_sku(dict_key, ext)
            if sku is None:
                continue
            qb = quotes_map.get((sku.sku_id, Platform.BUFF))
            qu = quotes_map.get((sku.sku_id, Platform.UU))
            ba = qb.lowest_ask if (qb and qb.lowest_ask) else None
            ua = qu.lowest_ask if (qu and qu.lowest_ask) else None
            if chosen_sku is None:
                chosen_sku, chosen_ext = sku, ext
            if ba is not None or ua is not None:
                chosen_sku, chosen_ext = sku, ext
                b_ask, u_ask = ba, ua
                cands = [(p, a) for p, a in (("BUFF", ba), ("UU", ua)) if a is not None]
                cands.sort(key=lambda x: x[1])
                best_plat, best_ask = cands[0]
                break

        fee = Decimal("0.025") if best_plat == "BUFF" else Decimal("0.020")
        return {
            "sku_id": chosen_sku.sku_id if chosen_sku else "",
            "exterior": chosen_ext.value if chosen_ext else "—",
            "ext_enum": chosen_ext,
            "buff_ask": b_ask,
            "uu_ask": u_ask,
            "best_ask": best_ask,
            "best_plat": best_plat,
            "best_net": (best_ask * (Decimal("1") - fee)).quantize(Decimal("0.01")) if best_ask else None,
        }

    # 1. 聚合所选全部收藏品的 7 层品质节点
    merged_by_rarity: dict[str, list[dict[str, Any]]] = {r.value: [] for r in RARITY_ORDER}
    english_names: list[str] = []
    for coll in clean_colls:
        raw_tree = ctx.dd.get_collection_rarity_tree(coll, Category.NORMAL)
        if raw_tree.get("english_name"):
            english_names.append(str(raw_tree["english_name"]))
        for t in raw_tree["tiers"]:  # type: ignore[index]
            r_name = str(t["rarity"])
            for it in t["items"]:
                dk = str(it["dict_key"])
                node_id = f"{coll}::{dk}"
                qinfo = _best_sku_quote(dk, bool(it["is_vanilla"]))
                merged_by_rarity[r_name].append(
                    {
                        **it,
                        "node_id": node_id,
                        "pruned": dk in pruned_keys,
                        "custom_count": int(custom_slots.get(dk, 0)),
                        "best_sku_id": qinfo["sku_id"],
                        "best_exterior": qinfo["exterior"],
                        "ext_enum": qinfo.get("ext_enum"),
                        "buff_ask": f"{qinfo['buff_ask']:.2f}" if qinfo["buff_ask"] is not None else None,
                        "uu_ask": f"{qinfo['uu_ask']:.2f}" if qinfo["uu_ask"] is not None else None,
                        "best_ask_dec": qinfo["best_ask"],
                        "best_ask": f"{qinfo['best_ask']:.2f}" if qinfo["best_ask"] is not None else None,
                        "best_plat": qinfo["best_plat"],
                        "best_net_dec": qinfo["best_net"],
                        "best_net": f"{qinfo['best_net']:.2f}" if qinfo["best_net"] is not None else None,
                    }
                )

    # 汇总每个武器箱的 ★非凡 聚合池（避免展开 1,583 项挤爆画布）
    star_pools: dict[str, dict[str, Any]] = {}
    for st_it in merged_by_rarity.get(Rarity.EXTRAORDINARY.value, []):
        c_name = str(st_it["collection"])
        sp = star_pools.setdefault(
            c_name,
            {
                "collection": c_name,
                "count": 0,
                "priced_count": 0,
                "min_ask": None,
                "max_ask": None,
                "top_name": "",
                "top_sku_id": "",
                "items": [],
            },
        )
        sp["count"] += 1
        ask_d = st_it.get("best_ask_dec")
        if ask_d is not None:
            sp["priced_count"] += 1
            if sp["min_ask"] is None or ask_d < sp["min_ask"]:
                sp["min_ask"] = ask_d
            if sp["max_ask"] is None or ask_d > sp["max_ask"]:
                sp["max_ask"] = ask_d
                sp["top_name"] = str(st_it.get("display_name") or st_it.get("dict_key"))
                sp["top_sku_id"] = str(st_it.get("best_sku_id") or "")
        sp["items"].append(
            {
                "node_id": st_it["node_id"],
                "dict_key": st_it["dict_key"],
                "display_name": st_it["display_name"],
                "best_sku_id": st_it["best_sku_id"],
                "best_exterior": st_it["best_exterior"],
                "best_ask": st_it["best_ask"],
                "best_plat": st_it["best_plat"],
                "best_net": st_it["best_net"],
                "min_float": st_it["min_float"],
                "max_float": st_it["max_float"],
            }
        )
    star_pools_out: list[dict[str, Any]] = []
    for sp in star_pools.values():
        sp["items"].sort(key=lambda x: -(Decimal(x["best_ask"]) if x["best_ask"] else Decimal("-1")))
        star_pools_out.append(
            {
                "collection": sp["collection"],
                "count": sp["count"],
                "priced_count": sp["priced_count"],
                "min_ask": f"{sp['min_ask']:.2f}" if sp["min_ask"] is not None else None,
                "max_ask": f"{sp['max_ask']:.2f}" if sp["max_ask"] is not None else None,
                "top_name": sp["top_name"],
                "top_sku_id": sp["top_sku_id"],
                "items": sp["items"][:60],
            }
        )

    tiers_view: list[dict[str, Any]] = []
    for rar in RARITY_ORDER:
        items_list = merged_by_rarity[rar.value]
        if not items_list:
            continue
        # 按是否有价、价格升序排列，便于一眼看出每层最便宜垫子与最贵头号产物
        if rar == Rarity.EXTRAORDINARY:
            items_list.sort(
                key=lambda x: -(x["best_ask_dec"] or Decimal("-1"))
            )
        else:
            items_list.sort(
                key=lambda x: (x["best_ask_dec"] is None, x["best_ask_dec"] or Decimal("9999999"))
            )
        tiers_view.append(
            {
                "rarity": rar.value,
                "contract_in": 5 if rar == Rarity.COVERT else (0 if rar == Rarity.EXTRAORDINARY else 10),
                "total_count": len(items_list),
                "active_count": sum(1 for x in items_list if not x["pruned"]),
                "items": [
                    {k: v for k, v in it.items() if k not in ("best_ask_dec", "best_net_dec", "ext_enum")}
                    for it in items_list
                ],
                "_raw_items": items_list,
            }
        )

    # 2. 生成有向边 & 由未裁剪节点生成每一层的候选配方（一层汰换 = 一个配方）
    edges: list[dict[str, Any]] = []
    tree_recipes: list[dict[str, Any]] = []
    layer_valuations: list[tuple[str, str, RecipeValuation]] = []

    for idx in range(len(tiers_view) - 1):
        cur_t = tiers_view[idx]
        nxt_t = tiers_view[idx + 1]
        cur_rar = Rarity(cur_t["rarity"])
        nxt_rar = Rarity(nxt_t["rarity"])
        # 必须为紧邻品质才存在直接汰换关系
        if RARITY_ORDER.index(nxt_rar) != RARITY_ORDER.index(cur_rar) + 1:
            continue

        need_n = 5 if cur_rar == Rarity.COVERT else 10
        active_inputs = [x for x in cur_t["_raw_items"] if not x["pruned"]]
        nxt_by_coll: dict[str, list[dict[str, Any]]] = {}
        for out_it in nxt_t["_raw_items"]:
            nxt_by_coll.setdefault(str(out_it["collection"]), []).append(out_it)

        for inp in active_inputs:
            outs_same_coll = nxt_by_coll.get(str(inp["collection"]), [])
            pool_sz = len(outs_same_coll)
            if pool_sz == 0:
                continue
            edge_limit = 6 if len(clean_colls) > 4 else 12
            if nxt_rar == Rarity.EXTRAORDINARY:
                # ★非凡层聚合为单箱汇总节点，只连 1 条汇总边，避免 1,583 条边卡死浏览器
                edges.append(
                    {
                        "from_key": inp["dict_key"],
                        "to_key": f"__STAR_POOL__::{inp['collection']}",
                        "from_node_id": inp["node_id"],
                        "to_node_id": f"{inp['collection']}::__STAR_POOL__",
                        "from_rarity": cur_rar.value,
                        "to_rarity": nxt_rar.value,
                        "collection": inp["collection"],
                        "pool_size": pool_sz,
                        "is_cross_collection": False,
                        "is_star_pool": True,
                    }
                )
                continue
            for out_it in outs_same_coll[:edge_limit]:
                edges.append(
                    {
                        "from_key": inp["dict_key"],
                        "to_key": out_it["dict_key"],
                        "from_node_id": inp["node_id"],
                        "to_node_id": out_it["node_id"],
                        "from_rarity": cur_rar.value,
                        "to_rarity": nxt_rar.value,
                        "collection": inp["collection"],
                        "pool_size": pool_sz,
                        "is_cross_collection": str(inp["collection"]) != str(out_it["collection"]),
                        "is_star_pool": False,
                    }
                )

        # 2a. 若用户在该层通过拖拽配置了 custom_slots，优先生成用户的自定义配比配方
        dragged_inputs = [x for x in active_inputs if x["custom_count"] > 0]
        recipe_slot_groups: list[tuple[str, list[tuple[dict[str, Any], int]]]] = []

        if dragged_inputs:
            tot_drag = sum(x["custom_count"] for x in dragged_inputs)
            if tot_drag == need_n:
                recipe_slot_groups.append(
                    ("拖拽自定义配比", [(x, x["custom_count"]) for x in dragged_inputs])
                )
            elif tot_drag < need_n:
                # 不足件数用该层最便宜有价材料自动补齐
                priced_fillers = [x for x in active_inputs if x["best_ask_dec"] is not None]
                if priced_fillers:
                    recipe_slot_groups.append(
                        (
                            "拖拽主料+低价垫子补齐",
                            [(x, x["custom_count"]) for x in dragged_inputs]
                            + [(priced_fillers[0], need_n - tot_drag)],
                        )
                    )

        # 2b. 为活跃收藏品生成该层最低成本纯系配方（超过 8 个收藏品时限流保护，避免同步压测阻塞）
        by_coll_priced: dict[str, list[dict[str, Any]]] = {}
        for x in active_inputs:
            if x["best_ask_dec"] is not None:
                by_coll_priced.setdefault(str(x["collection"]), []).append(x)

        coll_items_for_recipes = list(by_coll_priced.items())
        if len(clean_colls) > 8:
            coll_items_for_recipes.sort(key=lambda kv: kv[1][0]["best_ask_dec"])
            coll_items_for_recipes = coll_items_for_recipes[:6]

        for coll_name, p_list in coll_items_for_recipes:
            p_list.sort(key=lambda x: x["best_ask_dec"])
            cheapest = p_list[0]
            recipe_slot_groups.append((f"{coll_name}·纯系最低成本", [(cheapest, need_n)]))
            # 若同收藏品该层有第 2 款低磨损/不同区间材料且未裁剪，再生成一份 5+5 同池混搭备选
            if len(clean_colls) <= 6 and len(p_list) >= 2 and need_n == 10:
                recipe_slot_groups.append(
                    (f"{coll_name}·双材料混搭", [(p_list[0], 5), (p_list[1], 5)])
                )

        # 2c. 若选中了 ≥2 个收藏品，生成跨池混搭配方（最多展示 2 池与 3 池；>3 池会提示方差过高）
        if len(by_coll_priced) >= 2:
            colls_sorted = sorted(
                by_coll_priced.values(), key=lambda lst: lst[0]["best_ask_dec"]
            )
            c_cheap = colls_sorted[0][0]
            c_target = colls_sorted[1][0]
            n_a, n_b = (3, 2) if need_n == 5 else (7, 3)
            recipe_slot_groups.append(
                ("双收藏品混搭", [(c_cheap, n_a), (c_target, n_b)])
            )
            if len(colls_sorted) >= 3:
                k_pools = min(len(colls_sorted), 3)
                base_q = need_n // k_pools
                rem = need_n % k_pools
                multi_grp = [
                    (colls_sorted[i][0], base_q + (1 if i < rem else 0))
                    for i in range(k_pools)
                ]
                recipe_slot_groups.append((f"{k_pools}收藏品联合混搭", multi_grp))

        for tag_label, grp in recipe_slot_groups:
            slots: list[MaterialSlot] = []
            in_keys: list[str] = []
            for item_d, cnt in grp:
                pe = ctx.dd.get_paint_entry(str(item_d["dict_key"]))
                if pe is None:
                    continue
                ext_e = item_d.get("ext_enum") or Exterior.FIELD_TESTED
                rep_w = _pick_representative_wear(pe.canonical_min_float, pe.canonical_max_float, ext_e)
                u_cost = item_d.get("best_ask_dec")
                in_keys.append(pe.dict_key)
                for _ in range(cnt):
                    slots.append(MaterialSlot(dict_key=pe.dict_key, wear=rep_w, unit_cost=u_cost))

            if len(slots) != need_n:
                continue
            ev = evaluate_tradeup_contract(slots, ctx.dd)
            if not ev.valid:
                continue
            val = valuate_contract(
                contract=ev,
                dictionary=ctx.dd,
                quotes_by_sku_platform=quotes_map,
                pricing_platform=Platform.BUFF,
                seller_fee_rate=Decimal("0.025"),
                reference_time=now_ref,
            )
            rvid = _fmt_ts_code(now_ref, uuid.uuid4().hex[:4])
            with ctx._lock:
                ctx.cached_candidates[rvid] = val
            row_dict = _serialize_candidate_row(val, rvid, [])
            row_dict["layer_title"] = f"{cur_rar.value} → {nxt_rar.value}"
            row_dict["from_rarity"] = cur_rar.value
            row_dict["to_rarity"] = nxt_rar.value
            row_dict["recipe_tag"] = tag_label
            row_dict["input_dict_keys"] = list(dict.fromkeys(in_keys))
            row_dict["output_dict_keys"] = [o.spec.dict_key for o in ev.outcomes]
            row_dict["expected_profit"] = (
                f"{val.expected_net_profit:+.2f}" if val.expected_net_profit is not None else None
            )
            tree_recipes.append(row_dict)
            layer_valuations.append((cur_rar.value, nxt_rar.value, val))

    # 3. 串联各层最优配方计算多层路径全局资金与 5 情景压力测试
    best_by_layer: dict[str, RecipeValuation] = {}
    for f_rar, _t_rar, v in layer_valuations:
        prev = best_by_layer.get(f_rar)
        if prev is None or (
            (v.expected_net_profit or Decimal("-999999"))
            > (prev.expected_net_profit or Decimal("-999999"))
        ):
            best_by_layer[f_rar] = v

    multistage_summary: dict[str, Any] = {
        "active_layers": len(best_by_layer),
        "expected_total_cost": "0.00",
        "peak_cash_required": "0.00",
        "expected_net_profit": "+0.00",
        "breakeven_drawdown_pct": "—",
        "lockup_days": "0",
        "scenarios": [],
    }
    if best_by_layer:
        # 自顶向下链接有价相邻层构造真实 CraftStageSpec 链
        ordered_vals = [
            best_by_layer[t["rarity"]]
            for t in tiers_view
            if t["rarity"] in best_by_layer
        ]
        next_stage_obj: Optional[CraftStageSpec] = None
        for depth_rev, v in enumerate(reversed(ordered_vals)):
            cost_v = v.total_cost or Decimal("0")
            b_specs: list[OutcomeBranchSpec] = []
            for idx_b, vo in enumerate(v.valued_outcomes, start=1):
                w_dec = vo.outcome.predicted_wear if vo.outcome.predicted_wear is not None else Decimal("0.20")
                s_net = vo.net_payout or Decimal("0")
                # 最优路径中第 1 个可升级分支串联下一层
                attach_next = next_stage_obj if idx_b == 1 else None
                b_specs.append(
                    OutcomeBranchSpec(
                        branch_id=f"b_{depth_rev}_{idx_b}",
                        dict_key=vo.outcome.spec.dict_key,
                        label=vo.outcome.display_name,
                        exact_wear=w_dec,
                        branch_probability=vo.outcome.probability,
                        sell_value=s_net,
                        sell_platform=Platform.BUFF,
                        next_craft_stage=attach_next,
                        estimated_exit_days=2,
                    )
                )
            if b_specs:
                next_stage_obj = CraftStageSpec(
                    stage_id=f"stage_{len(ordered_vals) - depth_rev}",
                    input_cash_cost=cost_v,
                    input_total_cost=cost_v,
                    outcomes=tuple(b_specs),
                    cooldown_days=7,
                )
        if next_stage_obj is not None:
            t_plan = evaluate_multistage_tree(next_stage_obj, plan_id="coll_tree", allow_skip_layer=False)
            st_rep = run_stress_test(next_stage_obj, base_plan=t_plan)
            multistage_summary = {
                "active_layers": len(ordered_vals),
                "expected_total_cost": f"{t_plan.expected_total_cost:.2f}",
                "peak_cash_required": f"{t_plan.peak_cash_required:.2f}",
                "expected_net_profit": f"{t_plan.expected_net_profit:+.2f}",
                "breakeven_drawdown_pct": (
                    f"{st_rep.breakeven_max_drawdown_pct}%"
                    if st_rep.breakeven_max_drawdown_pct is not None
                    else "—"
                ),
                "strategy_flip_drawdown_pct": (
                    f"{st_rep.strategy_flip_drawdown_pct}%"
                    if st_rep.strategy_flip_drawdown_pct is not None
                    else "—"
                ),
                "lockup_days": str(st_rep.expected_lockup_days),
                "peak_lockup_days": st_rep.peak_lockup_days,
                "scenarios": [
                    {
                        "name": sc.scenario_name,
                        "payout": f"{sc.expected_net_payout:.2f}",
                        "profit": f"{sc.expected_net_profit:+.2f}",
                        "lockup_days": str(sc.expected_lockup_days),
                    }
                    for sc in st_rep.scenarios
                ],
            }

    # 4. 为每张树节点卡片附加真实的四维决策标签（卖 SELL / 继续汰换 CRAFT / 跳层直购 SKIP_BUY / 持有 HOLD）
    node_decisions: dict[str, dict[str, Any]] = {}
    layer_min_craft_cost: dict[str, Decimal] = {}
    for idx_t in range(len(tiers_view) - 1):
        cur_t = tiers_view[idx_t]
        nxt_t = tiers_view[idx_t + 1]
        cur_rar = Rarity(cur_t["rarity"])
        nxt_rar = Rarity(nxt_t["rarity"])
        if RARITY_ORDER.index(nxt_rar) != RARITY_ORDER.index(cur_rar) + 1:
            continue
        need_n = 5 if cur_rar == Rarity.COVERT else 10
        for raw_it in cur_t["_raw_items"]:
            dk = str(raw_it["dict_key"])
            if raw_it["pruned"]:
                node_decisions[dk] = {"action": "PRUNED", "action_zh": "已裁剪", "craft_net": None, "sell_net": raw_it["best_net"]}
                continue
            # 估算单件直接卖出净收 vs 用作本层材料继续合成的均摊期望净值
            sell_net = raw_it.get("best_net_dec")
            # 查找本层包含该材料的最优配方
            best_rec_profit: Optional[Decimal] = None
            for rec in tree_recipes:
                if dk in (rec.get("input_dict_keys") or []):
                    ep = Decimal(str(rec["expected_profit"])) if rec.get("expected_profit") is not None else None
                    if ep is not None and (best_rec_profit is None or ep > best_rec_profit):
                        best_rec_profit = ep
            if best_rec_profit is not None and best_rec_profit > Decimal("0"):
                act, act_zh = "CRAFT", "继续汰换"
                # 跳层检查：若某节点直接外购成本 < 同收藏品下一层合成该节点所需的最低期望成本
                prev_cost = layer_min_craft_cost.get(f"{raw_it['collection']}::{cur_rar.value}")
                if prev_cost is not None and raw_it.get("best_ask_dec") is not None and raw_it["best_ask_dec"] < prev_cost:
                    act, act_zh = "SKIP_BUY", "跳层直购"
            elif sell_net is not None:
                act, act_zh = "SELL", "直接卖出"
            else:
                act, act_zh = "HOLD", "缺价待核"
            node_decisions[dk] = {
                "action": act,
                "action_zh": act_zh,
                "craft_net": f"{best_rec_profit:+.2f}" if best_rec_profit is not None else None,
                "sell_net": f"{sell_net:.2f}" if sell_net is not None else None,
            }
        # 记录本层每个收藏品纯系合成 1 件下一层产物的参考成本（用于下一层 SKIP_BUY 对比）
        by_c_min: dict[str, Decimal] = {}
        for raw_it in cur_t["_raw_items"]:
            if not raw_it["pruned"] and raw_it.get("best_ask_dec") is not None:
                c_name = str(raw_it["collection"])
                c_total = raw_it["best_ask_dec"] * Decimal(need_n)
                if c_name not in by_c_min or c_total < by_c_min[c_name]:
                    by_c_min[c_name] = c_total
        for c_name, c_tot in by_c_min.items():
            layer_min_craft_cost[f"{c_name}::{nxt_rar.value}"] = c_tot

    if tiers_view:
        last_t = tiers_view[-1]
        for raw_it in last_t["_raw_items"]:
            dk = str(raw_it["dict_key"])
            sell_net = raw_it.get("best_net_dec")
            node_decisions[dk] = {
                "action": "SELL" if sell_net is not None else "HOLD",
                "action_zh": "终态卖出" if sell_net is not None else "缺价待核",
                "craft_net": None,
                "sell_net": f"{sell_net:.2f}" if sell_net is not None else None,
            }

    for t in tiers_view:
        for it in t["items"]:
            it["decision"] = node_decisions.get(
                str(it["dict_key"]),
                {"action": "HOLD", "action_zh": "待定", "craft_net": None, "sell_net": None},
            )
        t.pop("_raw_items", None)

    return {
        "ok": True,
        "collections": clean_colls,
        "cross_pool_warning": len(clean_colls) > 3,
        "tiers": tiers_view,
        "star_pools": star_pools_out,
        "edges": edges,
        "tree_recipes": tree_recipes,
        "summary": multistage_summary,
    }


def _short_collection_label(name: str) -> str:
    s = str(name or "").strip()
    for suf in ("收藏品", "武器箱", "收藏包"):
        if s.endswith(suf) and len(s) > len(suf) + 1:
            s = s[: -len(suf)].strip()
    return s.replace("“", "").replace("”", "")


def _build_global_radial_map(
    ctx: "ForgeWebContext",
    repo: TradeUpRepository,
    exterior_pref: str = "",
) -> dict[str, Any]:
    """全库 91 收藏品轻量化同心圆环宏观拓扑数据（外环消费级 → 圆心★非凡）。

    设计约束：
    1. 基础扇区权重只统计枪皮款数（排除 ★非凡，避免 43 个武器箱 1,583 项挤压地图收藏品）；
    2. ★非凡按武器箱聚合统计，不展开明细节点；
    3. 为每个收藏品计算纯系快速 ROI 热度代理值，供宏观弧段着色。
    """
    from cs2_tradeup.domain import RARITY_ORDER
    from cs2_tradeup.valuation.candidate_search import load_quotes_map_from_repo

    use_live = ctx.has_live_quotes
    quotes_map = load_quotes_map_from_repo(repo, as_of=None if use_live else DEMO_REFERENCE_TIME)

    ext_order = (
        [Exterior(exterior_pref)]
        if exterior_pref in {e.value for e in Exterior}
        else [
            Exterior.FIELD_TESTED,
            Exterior.MINIMAL_WEAR,
            Exterior.FACTORY_NEW,
            Exterior.WELL_WORN,
            Exterior.BATTLE_SCARRED,
        ]
    )

    def _quick_best_ask(dict_key: str, is_vanilla: bool) -> tuple[Optional[Decimal], Optional[str]]:
        if is_vanilla:
            sku = ctx.dd.lookup_sku(dict_key, None)
            if not sku:
                return None, None
            qb = quotes_map.get((sku.sku_id, Platform.BUFF))
            qu = quotes_map.get((sku.sku_id, Platform.UU))
            cands = [(p, q.lowest_ask) for p, q in (("BUFF", qb), ("UU", qu)) if q and q.lowest_ask and q.lowest_ask > 0]
            if not cands:
                return None, None
            cands.sort(key=lambda x: x[1])
            return cands[0][1], cands[0][0]
        for ext in ext_order:
            sku = ctx.dd.lookup_sku(dict_key, ext)
            if sku is None:
                continue
            qb = quotes_map.get((sku.sku_id, Platform.BUFF))
            qu = quotes_map.get((sku.sku_id, Platform.UU))
            cands = [(p, q.lowest_ask) for p, q in (("BUFF", qb), ("UU", qu)) if q and q.lowest_ask and q.lowest_ask > 0]
            if cands:
                cands.sort(key=lambda x: x[1])
                return cands[0][1], cands[0][0]
        return None, None

    summaries = ctx.dd.list_collection_summaries()
    global_tier_totals: dict[str, int] = {r.value: 0 for r in RARITY_ORDER}
    global_tier_colls: dict[str, int] = {r.value: 0 for r in RARITY_ORDER}
    sectors: list[dict[str, Any]] = []

    for s in summaries:
        cname = str(s["collection"])
        if cname in ("限定物品", "猎杀者（违禁绝版）"):
            continue
        raw_tree = ctx.dd.get_collection_rarity_tree(cname, Category.NORMAL)
        tier_map: dict[str, dict[str, Any]] = {}
        gun_count = 0
        star_count = 0
        min_ask_by_rar: dict[str, Decimal] = {}
        avg_net_by_rar: dict[str, Decimal] = {}

        for t in raw_tree["tiers"]:  # type: ignore[index]
            r_name = str(t["rarity"])
            items = t["items"]
            cnt = len(items)
            if cnt == 0:
                continue
            global_tier_totals[r_name] = global_tier_totals.get(r_name, 0) + cnt
            global_tier_colls[r_name] = global_tier_colls.get(r_name, 0) + 1
            if r_name == Rarity.EXTRAORDINARY.value:
                star_count = cnt
            else:
                gun_count += cnt

            asks: list[Decimal] = []
            nets: list[Decimal] = []
            for it in items:
                ask, plat = _quick_best_ask(str(it["dict_key"]), bool(it["is_vanilla"]))
                if ask is not None:
                    asks.append(ask)
                    fee = Decimal("0.025") if plat == "BUFF" else Decimal("0.020")
                    nets.append(ask * (Decimal("1") - fee))
            min_a = min(asks) if asks else None
            max_a = max(asks) if asks else None
            avg_n = (sum(nets) / Decimal(len(nets))) if nets else None
            if min_a is not None:
                min_ask_by_rar[r_name] = min_a
            if avg_n is not None:
                avg_net_by_rar[r_name] = avg_n
            tier_map[r_name] = {
                "count": cnt,
                "priced": len(asks),
                "min_ask": f"{min_a:.2f}" if min_a is not None else None,
                "max_ask": f"{max_a:.2f}" if max_a is not None else None,
                "avg_net": f"{avg_n:.2f}" if avg_n is not None else None,
            }

        # 快速纯系 ROI 代理值（不跑全合同，毫秒级用于扇区热度着色与排序）
        best_roi_pct: Optional[float] = None
        best_roi_tier: Optional[str] = None
        for idx in range(len(RARITY_ORDER) - 1):
            r_in = RARITY_ORDER[idx]
            r_out = RARITY_ORDER[idx + 1]
            if r_in.value not in min_ask_by_rar or r_out.value not in avg_net_by_rar:
                continue
            need_n = Decimal(5 if r_in == Rarity.COVERT else 10)
            cost_est = min_ask_by_rar[r_in.value] * need_n
            if cost_est <= 0:
                continue
            roi = float((avg_net_by_rar[r_out.value] - cost_est) / cost_est * Decimal("100"))
            if best_roi_pct is None or roi > best_roi_pct:
                best_roi_pct = round(roi, 1)
                best_roi_tier = f"{r_in.value}→{r_out.value}"

        if best_roi_pct is None:
            heat = "none"
        elif best_roi_pct >= 0:
            heat = "hot"
        elif best_roi_pct >= -25:
            heat = "warm"
        else:
            heat = "cold"

        sectors.append(
            {
                "collection": cname,
                "short_name": _short_collection_label(cname),
                "is_case": bool(s.get("has_star_pool")),
                "active_tiers": list(tier_map.keys()),
                "gun_count": gun_count,
                "star_count": star_count,
                "tiers": tier_map,
                "best_roi_pct": best_roi_pct,
                "best_roi_tier": best_roi_tier,
                "heat": heat,
            }
        )

    # 非武器箱（含消费/工业级地图收藏品）排在一起，武器箱排在一起，内部按热度与深度排序
    sectors.sort(
        key=lambda x: (
            1 if x["is_case"] else 0,
            -(x["best_roi_pct"] if x["best_roi_pct"] is not None else -9999.0),
            -len(x["active_tiers"]),
            x["collection"],
        )
    )

    return {
        "ok": True,
        "exterior": exterior_pref,
        "ring_order": [r.value for r in RARITY_ORDER],
        "total_collections": len(sectors),
        "global_tier_totals": global_tier_totals,
        "global_tier_colls": global_tier_colls,
        "sectors": sectors,
    }


def _collect_repo_listings_for_skus(
    repo: TradeUpRepository,
    sku_ids: set[str],
) -> list[Any]:
    """从四张分平台实盘表按 SKU 集合构造真实 MarketListing 列表（零虚构、保留真实在售数量与报价时间）。"""
    from cs2_tradeup.planner import MarketListing

    if not sku_ids:
        return []
    listings: list[MarketListing] = []
    plat_tables = (
        (Platform.BUFF, "price_quotes_buff", Decimal("0.025")),
        (Platform.UU, "price_quotes_uu", Decimal("0.020")),
        (Platform.C5, "price_quotes_c5", Decimal("0.020")),
        (Platform.ECO, "price_quotes_eco", Decimal("0.020")),
    )
    placeholders = ",".join("?" for _ in sku_ids)
    params = tuple(sku_ids)
    for plat, tbl, fee_rate in plat_tables:
        rows = repo.conn.execute(
            f"SELECT sku_id, lowest_ask, highest_bid, on_sale_count, recent_turnover, quoted_at FROM {tbl} WHERE sku_id IN ({placeholders}) AND lowest_ask IS NOT NULL",
            params,
        ).fetchall()
        for r in rows:
            ask = Decimal(str(r["lowest_ask"]))
            if ask <= Decimal("0"):
                continue
            qty = int(r["on_sale_count"] or 0)
            if qty <= 0:
                continue
            listings.append(
                MarketListing(
                    listing_uid=f"{plat.value}:{r['sku_id']}",
                    sku_id=r["sku_id"],
                    platform=plat,
                    unit_price=ask,
                    exact_wear=None,
                    available_qty=qty,
                    buyer_fee_rate=Decimal("0"),
                    seller_fee_rate=fee_rate,
                    recent_turnover=int(r["recent_turnover"]) if r["recent_turnover"] is not None else None,
                    observed_at=str(r["quoted_at"] or ""),
                )
            )
    return listings


def _resolve_recipe_valuation(
    ctx: "ForgeWebContext",
    repo: TradeUpRepository,
    recipe_version_id: str = "",
) -> tuple[str, Optional[RecipeValuation]]:
    """从内存缓存、已冻结候选表或实时库首个可估配方中定位真实 RecipeValuation（绝不使用硬编码假配方）。"""
    rvid = recipe_version_id.strip()
    with ctx._lock:
        if rvid and rvid in ctx.cached_candidates:
            return rvid, ctx.cached_candidates[rvid]
        if not rvid and ctx.cached_candidates:
            first_k = next(iter(ctx.cached_candidates))
            return first_k, ctx.cached_candidates[first_k]

    # 尝试从 SQLite candidate_recipes 还原
    if rvid:
        row = repo.conn.execute(
            "SELECT recipe_version_id FROM candidate_recipes WHERE recipe_version_id = ?",
            (rvid,),
        ).fetchone()
    else:
        row = repo.conn.execute(
            "SELECT recipe_version_id FROM candidate_recipes ORDER BY generated_at DESC LIMIT 1"
        ).fetchone()

    if row is not None:
        from cs2_tradeup.valuation.calculator import valuate_contract
        from cs2_tradeup.valuation.candidate_search import (
            _pick_representative_wear,
            load_quotes_map_from_repo,
        )

        target_id = row["recipe_version_id"]
        frozen = repo.get_frozen_recipe_snapshot(target_id)
        slots: list[MaterialSlot] = []
        for rq in frozen["requirements"]:
            pe = ctx.dd.get_paint_entry(rq["dict_key"])
            if pe is None:
                continue
            w = (
                Decimal(rq["max_wear_limit"])
                if rq.get("max_wear_limit")
                else _pick_representative_wear(pe.canonical_min_float, pe.canonical_max_float, Exterior.FIELD_TESTED)
            )
            u_c = Decimal(rq["reference_unit_price"]) if rq.get("reference_unit_price") else None
            for _ in range(int(rq["required_count"])):
                slots.append(MaterialSlot(dict_key=rq["dict_key"], wear=w, unit_cost=u_c))
        if slots:
            ev = evaluate_tradeup_contract(slots, ctx.dd)
            if ev.valid:
                qmap = load_quotes_map_from_repo(repo, as_of=None)
                val = valuate_contract(
                    contract=ev,
                    dictionary=ctx.dd,
                    quotes_by_sku_platform=qmap,
                    pricing_platform=Platform.BUFF,
                    seller_fee_rate=Decimal("0.025"),
                    reference_time=datetime.now(timezone.utc).isoformat(),
                )
                with ctx._lock:
                    ctx.cached_candidates[target_id] = val
                return target_id, val

    # 若缓存和 DB 均无候选，实时用《2021 殒命大厦》军规级→受限构造真实行情配方
    tree = _build_collection_multitier_tree(
        ctx=ctx,
        repo=repo,
        collections=["2021 殒命大厦收藏品"],
        pruned_keys=set(),
        custom_slots={},
        exterior_pref="",
    )
    recs = tree.get("tree_recipes") or []
    if recs:
        pick = next((r for r in recs if r.get("from_rarity") == "军规级"), recs[0])
        pk = str(pick["recipe_version_id"])
        with ctx._lock:
            return pk, ctx.cached_candidates.get(pk)
    return "", None


def _build_real_recipe_analysis(
    ctx: "ForgeWebContext",
    repo: TradeUpRepository,
    recipe_version_id: str = "",
) -> dict[str, Any]:
    """针对当前选中的真实配方计算：四平台混合采购对照、库存抵扣、跨层临界磨损反推、单件最高可接受出价与 5 情景压测。"""
    from fractions import Fraction

    from cs2_tradeup.domain import NEXT_RARITY
    from cs2_tradeup.engine.wear import classify_exterior_decimal
    from cs2_tradeup.planner import (
        CandidateSlotListing,
        CraftStageSpec,
        OutcomeBranchSpec,
        OutcomeFloatSpec,
        SourcingSlotRequirement,
        TRADE_PLATFORMS,
        WearChainLayer,
        WearSlotSpec,
        evaluate_candidate_bids,
        evaluate_multistage_tree,
        run_stress_test,
        solve_layer1_critical_wear,
        solve_optimal_sourcing,
    )

    rvid, val = _resolve_recipe_valuation(ctx, repo, recipe_version_id)
    if val is None or not val.contract.valid:
        return {"ok": False, "error": "当前暂无可分析的真实配方，请先在「多级汰换树」或「双向搜索」中选中一条配方。"}

    c = val.contract
    now_iso = datetime.now(timezone.utc).isoformat()

    # 1. 收集配方涉及的全部 SKU（材料 + 产物）并从四平台实盘表构建真实 MarketListing
    req_sku_ids: set[str] = set()
    sourcing_reqs: list[SourcingSlotRequirement] = []
    req_names: dict[str, str] = {}
    for rq in val.requirements:
        sid = rq.representative_sku.sku_id if rq.representative_sku else ""
        if not sid:
            continue
        req_sku_ids.add(sid)
        full_n = rq.representative_sku.full_name if rq.representative_sku else rq.dict_key
        req_names[sid] = full_n
        sourcing_reqs.append(
            SourcingSlotRequirement(
                requirement_id=sid,
                sku_id=sid,
                quantity=rq.required_count,
                label=f"{full_n} ×{rq.required_count}",
            )
        )

    out_sku_ids = {vo.outcome.sku.sku_id for vo in val.valued_outcomes if vo.outcome.sku is not None}
    all_sku_ids = req_sku_ids | out_sku_ids
    listings = _collect_repo_listings_for_skus(repo, all_sku_ids)

    # 读取真实可用库存（非冷却、未占用）
    inv_results = repo.list_snapshot_inventory(DEMO_SNAPSHOT_ID, ctx.dd, now_iso)
    avail_inv = [r.asset for r in inv_results if r.eligible]
    claimed_ids = {aid for (_, _, _, aid) in repo.get_active_asset_claims().keys()}

    # 统计 C5 / ECO 在本配方材料上的真实覆盖情况
    covered_by_plat: dict[str, set[str]] = {p.value: set() for p in TRADE_PLATFORMS}
    for lst in listings:
        if lst.sku_id in req_sku_ids:
            covered_by_plat[lst.platform.value].add(lst.sku_id)

    expected_payout = val.expected_net_payout
    src_res = solve_optimal_sourcing(
        requirements=sourcing_reqs,
        listings=listings,
        available_inventory=avail_inv,
        claimed_asset_ids=claimed_ids,
        reference_time=now_iso,
        dictionary=ctx.dd,
        expected_net_payout=expected_payout,
    )

    sourcing_rows: list[dict[str, Any]] = []
    for plat in TRADE_PLATFORMS:
        sp = src_res.single_platform_plans[plat]
        miss_cnt = len(req_sku_ids - covered_by_plat[plat.value])
        if sp.feasible:
            alloc_str = f"全部在 {plat.value} 采购（已核销库存 {sum(a.quantity for a in sp.allocations if a.source_type == 'inventory')} 件）"
        else:
            short_tot = sum(sp.shortfall_by_requirement.values())
            alloc_str = (
                f"缺 {miss_cnt} 款实盘报价（可点右侧「补拉 C5/ECO」）"
                if plat in (Platform.C5, Platform.ECO) and miss_cnt > 0
                else f"在售挂单不足，缺 {short_tot} 件"
            )
        sourcing_rows.append(
            {
                "label": plat.value,
                "is_mixed": False,
                "feasible": sp.feasible,
                "total_cost": f"{sp.total_cost:.2f}" if sp.total_cost is not None else "—",
                "cash_cost": f"{sp.external_cash_cost:.2f}" if sp.external_cash_cost is not None else "—",
                "expected_profit": f"{sp.expected_net_profit:+.2f}" if sp.expected_net_profit is not None else "—",
                "allocation": alloc_str,
            }
        )

    mp = src_res.optimal_mixed_plan
    slot_alloc_details: list[dict[str, Any]] = []
    for a in mp.allocations:
        slot_alloc_details.append(
            {
                "sku_id": a.sku_id,
                "name": req_names.get(a.sku_id, a.sku_id),
                "quantity": a.quantity,
                "source_type": "inventory" if a.source_type == "inventory" else "listing",
                "platform": a.platform.value if a.platform else "个人库存",
                "unit_cost": f"{a.unit_cost:.2f}",
                "subtotal": f"{(a.unit_cost * Decimal(a.quantity)):.2f}",
                "cash_outlay": f"{a.cash_outlay:.2f}",
                "exact_wear": _fmt_full_wear(a.exact_wear) if a.exact_wear is not None else "—",
            }
        )

    mix_summary = " + ".join(
        f"{d['name']}×{d['quantity']}@{d['platform']}(¥{d['unit_cost']})"
        for d in slot_alloc_details
    )
    sourcing_rows.append(
        {
            "label": "跨平台最优混合",
            "is_mixed": True,
            "feasible": mp.feasible,
            "total_cost": f"{mp.total_cost:.2f}" if mp.total_cost is not None else "—",
            "cash_cost": f"{mp.external_cash_cost:.2f}" if mp.external_cash_cost is not None else "—",
            "expected_profit": f"{mp.expected_net_profit:+.2f}" if mp.expected_net_profit is not None else "—",
            "allocation": mix_summary or "当前实盘在售数据不足以凑齐整套材料",
        }
    )

    # 2. 基于当前真实配方的磨损边界反推 & 单件最高可接受采购价（Max Acceptable Bid）
    primary_req = val.requirements[0]
    primary_pe = ctx.dd.get_paint_entry(primary_req.dict_key)
    wear_chain_payload: dict[str, Any] = {
        "target_slot_name": primary_pe.dict_key if primary_pe else primary_req.dict_key,
        "target_boundary": "—",
        "target_exterior": "—",
        "critical_wear": "—",
        "chain_depth": 1,
        "explanation": "当前配方材料缺少涂装磨损区间",
        "bids": [],
    }

    if primary_pe is not None and c.outcomes and c.input_details:
        first_slot_in = c.input_details[0]
        other_slots_list = [
            WearSlotSpec(
                dict_key=inp.dict_key,
                min_float=inp.min_float,
                max_float=inp.max_float,
                wear=inp.input_wear if inp.input_wear is not None else (inp.min_float + inp.max_float) / Decimal("2"),
            )
            for inp in c.input_details[1:]
        ]
        l1_outcomes_spec = tuple(
            OutcomeFloatSpec(
                dict_key=vo.outcome.spec.dict_key,
                min_float=vo.outcome.target_min_float or Decimal("0"),
                max_float=vo.outcome.target_max_float or Decimal("1"),
                probability=vo.outcome.probability,
                label=vo.outcome.display_name,
            )
            for vo in val.valued_outcomes
            if not vo.outcome.spec.is_vanilla
        )
        if l1_outcomes_spec:
            layers: tuple[WearChainLayer, ...] = (
                WearChainLayer(
                    layer_index=1,
                    contract_size=len(c.input_details),
                    carried_count=0,
                    other_slots=tuple(other_slots_list),
                    outcomes=l1_outcomes_spec,
                ),
            )
            # 优先反推该层首个产物的紧邻更好外观分界线（如 0.07 崭新 / 0.15 略磨 / 0.38 久经）
            lead_out = val.valued_outcomes[0].outcome
            o_lo = lead_out.target_min_float or Decimal("0")
            o_hi = lead_out.target_max_float or Decimal("1")
            cur_w = lead_out.predicted_wear if lead_out.predicted_wear is not None else (o_lo + o_hi) / Decimal("2")
            candidate_thetas = [
                Decimal(str(th)) for th in (0.07, 0.15, 0.38, 0.45) if o_lo < Decimal(str(th)) < o_hi
            ]
            # 选最接近 cur_w 下方的分界线（跨进更好外观），否则选首个可达分界线
            below = [th for th in candidate_thetas if th <= cur_w]
            chosen_theta = below[-1] if below else (candidate_thetas[0] if candidate_thetas else Decimal("0.15"))

            thresh = solve_layer1_critical_wear(
                layers=layers,
                target_slot_min_float=first_slot_in.min_float,
                target_slot_max_float=first_slot_in.max_float,
                target_boundary=chosen_theta,
                final_outcome_index=0,
            )

            # 计算其余 (N-1) 件材料总成本，反推第 1 件不同磨损挂单的最高可接受采购价
            total_c = mp.total_cost if (mp.feasible and mp.total_cost is not None) else (val.total_cost or Decimal("0"))
            slot1_unit = (
                first_slot_in.unit_cost
                if first_slot_in.unit_cost is not None
                else (total_c / Decimal(len(c.input_details)))
            )
            other_cost = max(Decimal("0"), total_c - slot1_unit)
            best_buy_plat = Platform.BUFF
            for d in slot_alloc_details:
                if d["sku_id"] == (primary_req.representative_sku.sku_id if primary_req.representative_sku else ""):
                    if d["platform"] in ("BUFF", "UU", "C5", "ECO"):
                        best_buy_plat = Platform(d["platform"])
                    break

            # 按实际磨损分档计算下游期望净回款（真实查询 forge.db 对应外观 SKU 实盘净价！）
            def _real_downstream_payout(chain_ev) -> Decimal:
                total_ev = Decimal("0")
                for out_res in chain_ev.final_outcomes:
                    out_sku = ctx.dd.lookup_sku(out_res.dict_key, out_res.exterior)
                    if out_sku is not None:
                        rec_p = repo.recommend_selling_platform(out_sku.sku_id)
                        if rec_p.get("net_payout"):
                            total_ev += Decimal(str(out_res.probability.numerator)) / Decimal(str(out_res.probability.denominator)) * Decimal(str(rec_p["net_payout"]))
                            continue
                    # 无实盘价回退当前配方对应估值
                    vo_match = next((v for v in val.valued_outcomes if v.outcome.spec.dict_key == out_res.dict_key), None)
                    if vo_match and vo_match.net_payout is not None:
                        total_ev += Decimal(str(out_res.probability.numerator)) / Decimal(str(out_res.probability.denominator)) * vo_match.net_payout
                return total_ev

            # 构造候选磨损单件：真实库存单件 + 临界线两侧典型磨损 + 当前参考磨损
            cand_listings: list[CandidateSlotListing] = []
            for a_res in inv_results:
                if a_res.eligible and a_res.paint_entry and a_res.paint_entry.dict_key == primary_pe.dict_key and a_res.asset.paint_wear is not None:
                    cand_listings.append(
                        CandidateSlotListing(
                            listing_uid=f"inv_{a_res.asset.asset_id}",
                            platform=Platform.BUFF,
                            exact_wear=Decimal(str(a_res.asset.paint_wear)),
                            current_price=a_res.asset.acquired_cost or slot1_unit,
                            label=f"库存 #{a_res.asset.asset_id[-6:]}",
                        )
                    )

            lo_f = first_slot_in.min_float
            hi_f = first_slot_in.max_float
            probe_wears: list[tuple[str, Decimal]] = []
            if thresh.feasible and thresh.critical_slot_wear is not None:
                cw = thresh.critical_slot_wear
                probe_wears.append(("卡线低磨 (临界-5%)", max(lo_f, (cw * Decimal("0.95")).quantize(Decimal("0.0001")))))
                probe_wears.append(("贴线临界 (临界-0.5%)", max(lo_f, (cw * Decimal("0.995")).quantize(Decimal("0.0001")))))
                probe_wears.append(("超线高磨 (临界+5%)", min(hi_f, (cw * Decimal("1.05")).quantize(Decimal("0.0001")))))
            else:
                probe_wears.append(("区间低磨 (20%位)", (lo_f + (hi_f - lo_f) * Decimal("0.20")).quantize(Decimal("0.0001"))))
                probe_wears.append(("区间中磨 (50%位)", (lo_f + (hi_f - lo_f) * Decimal("0.50")).quantize(Decimal("0.0001"))))
                probe_wears.append(("区间高磨 (80%位)", (lo_f + (hi_f - lo_f) * Decimal("0.80")).quantize(Decimal("0.0001"))))

            for p_label, p_wear in probe_wears:
                p_ext = classify_exterior_decimal(p_wear)
                p_sku = ctx.dd.lookup_sku(primary_pe.dict_key, p_ext)
                p_ask = slot1_unit
                p_plat = best_buy_plat
                if p_sku is not None:
                    q_row = repo.conn.execute(
                        "SELECT best_buy_platform, best_buy_price FROM cross_platform_best_prices WHERE sku_id = ?",
                        (p_sku.sku_id,),
                    ).fetchone()
                    if q_row and q_row["best_buy_price"] is not None:
                        p_ask = Decimal(str(q_row["best_buy_price"]))
                        if q_row["best_buy_platform"] in ("BUFF", "UU", "C5", "ECO"):
                            p_plat = Platform(q_row["best_buy_platform"])
                cand_listings.append(
                    CandidateSlotListing(
                        listing_uid=f"probe_{p_wear}",
                        platform=p_plat,
                        exact_wear=p_wear,
                        current_price=p_ask,
                        label=f"{primary_pe.nickname} · {p_label}",
                    )
                )

            bid_rows = evaluate_candidate_bids(
                layers=layers,
                target_slot_dict_key=primary_pe.dict_key,
                target_slot_min_float=lo_f,
                target_slot_max_float=hi_f,
                candidates=cand_listings,
                other_total_expected_cost=other_cost,
                downstream_expected_payout_fn=_real_downstream_payout,
                preferred_exterior=thresh.target_exterior if thresh.feasible else None,
            )

            wear_chain_payload = {
                "target_slot_name": f"{primary_pe.item_type} | {primary_pe.nickname} [{lo_f}, {hi_f}]",
                "target_outcome_name": lead_out.display_name,
                "target_boundary": str(chosen_theta),
                "target_exterior": thresh.target_exterior.value,
                "critical_wear": str(thresh.critical_slot_wear) if thresh.critical_slot_wear is not None else "不可达",
                "chain_depth": 1,
                "explanation": thresh.explanation,
                "bids": [
                    {
                        "label": b.label,
                        "platform": b.platform.value,
                        "exact_wear": _fmt_full_wear(b.exact_wear),
                        "current_price": f"{b.current_price:.2f}",
                        "max_acceptable_bid": f"{b.max_acceptable_bid:.2f}",
                        "margin": f"{b.margin:+.2f}",
                        "final_wear": f"{float(b.final_wear):.5f}",
                        "final_exterior": b.final_exterior.value,
                        "decision": b.decision,
                        "reason": b.reason,
                    }
                    for b in bid_rows
                ],
            }

    # 3. 真实 5 情景压力测试与双回撤临界点
    root_cost = mp.total_cost if (mp.feasible and mp.total_cost is not None) else (val.total_cost or Decimal("0"))
    root_cash = mp.external_cash_cost if (mp.feasible and mp.external_cash_cost is not None) else root_cost
    branches = tuple(
        OutcomeBranchSpec(
            branch_id=f"b{i}",
            dict_key=vo.outcome.spec.dict_key,
            label=vo.outcome.display_name,
            exact_wear=vo.outcome.predicted_wear if vo.outcome.predicted_wear is not None else Decimal("0.20"),
            branch_probability=vo.outcome.probability,
            sell_value=vo.net_payout or Decimal("0"),
            sell_platform=Platform.BUFF,
            estimated_exit_days=2,
        )
        for i, vo in enumerate(val.valued_outcomes, start=1)
    )
    stage = CraftStageSpec(
        stage_id="L1",
        input_cash_cost=root_cash,
        input_total_cost=root_cost,
        outcomes=branches,
        cooldown_days=7,
    )
    tree_plan = evaluate_multistage_tree(stage, plan_id=rvid, allow_skip_layer=False)
    stress = run_stress_test(stage, base_plan=tree_plan)

    return {
        "ok": True,
        "recipe_version_id": rvid,
        "recipe_title": f"{val.pairing_str} · {c.input_rarity.value if c.input_rarity else ''}→{c.output_rarity.value if c.output_rarity else ''} · {' + '.join(dict.fromkeys(r.collection for r in val.requirements))}",
        "all_sku_ids": sorted(all_sku_ids),
        "req_sku_ids": sorted(req_sku_ids),
        "sourcing": {
            "expected_payout": f"{expected_payout:.2f}" if expected_payout is not None else "—",
            "savings_vs_best_single": f"{src_res.savings_vs_best_single:.2f}" if src_res.savings_vs_best_single is not None else "0.00",
            "inventory_offset_count": src_res.inventory_offset_count,
            "inventory_substitute_value": f"{src_res.total_inventory_substitute_value:.2f}",
            "rows": sourcing_rows,
            "slot_allocations": slot_alloc_details,
            "c5_covered": len(covered_by_plat["C5"]),
            "eco_covered": len(covered_by_plat["ECO"]),
            "total_req_skus": len(req_sku_ids),
        },
        "wear_chain": wear_chain_payload,
        "stress": {
            "expected_lockup_days": str(stress.expected_lockup_days),
            "peak_lockup_days": stress.peak_lockup_days,
            "annualized_roi_pct": f"{float(stress.annualized_turnover_roi) * 100:.1f}%" if stress.annualized_turnover_roi is not None else "—",
            "breakeven_drawdown_pct": f"{stress.breakeven_max_drawdown_pct}%" if stress.breakeven_max_drawdown_pct is not None else "—",
            "strategy_flip_drawdown_pct": f"{stress.strategy_flip_drawdown_pct}%" if stress.strategy_flip_drawdown_pct is not None else "—",
            "scenarios": [
                {
                    "name": sc.scenario_name,
                    "payout": f"{sc.expected_net_payout:.2f}",
                    "profit": f"{sc.expected_net_profit:+.2f}",
                    "lockup_days": str(sc.expected_lockup_days),
                    "annual_roi": f"{float(sc.annualized_turnover_roi) * 100:.1f}%" if sc.annualized_turnover_roi is not None else "—",
                }
                for sc in stress.scenarios
            ],
        },
    }


def _run_real_bidirectional_search(
    ctx: "ForgeWebContext",
    repo: TradeUpRepository,
    direction: str,
    target_query: str = "",
    target_exterior: str = "",
    anchor_asset_id: str = "",
    anchor_query: str = "",
    anchor_wear: Optional[Decimal] = None,
    include_cross_collection: bool = True,
    max_collections: int = 2,
    budget_max: Optional[Decimal] = None,
    min_roi_pct: Optional[Decimal] = None,
    top_k: int = 20,
) -> dict[str, Any]:
    """真正接入双向搜索内核的实盘机会检索（反向涨价目标 / 正向库存或跌价材料 + 跨收藏品混搭）。"""
    from cs2_tradeup.domain import RARITY_ORDER
    from cs2_tradeup.valuation.calculator import valuate_contract
    from cs2_tradeup.valuation.candidate_search import (
        _pick_representative_wear,
        load_quotes_map_from_repo,
    )

    now_iso = datetime.now(timezone.utc).isoformat()
    qmap = load_quotes_map_from_repo(repo, as_of=None)
    inv_results = repo.list_snapshot_inventory(DEMO_SNAPSHOT_ID, ctx.dd, now_iso)
    eligible_assets = {r.asset.asset_id: r for r in inv_results if r.eligible}

    def _find_paint_entry(q: str):
        qq = q.strip()
        if not qq:
            return None
        pe = ctx.dd.get_paint_entry(qq)
        if pe is not None:
            return pe
        sku = (
            ctx.dd.skus_by_id.get(qq)
            or ctx.dd.lookup_sku_by_full_name(qq)
            or ctx.dd.skus_by_hash_name.get(qq)
        )
        if sku is not None:
            return ctx.dd.get_paint_entry(sku.dict_key)
        qq_cf = qq.casefold()
        for entry in ctx.dd.painted_by_key.values():
            if entry.category == Category.NORMAL and (
                qq_cf in entry.dict_key.casefold() or qq_cf in f"{entry.item_type} | {entry.nickname}".casefold()
            ):
                return entry
        return None

    def _best_buy_for_pe(pe, preferred_ext: Optional[Exterior] = None):
        exts = (
            [preferred_ext]
            if preferred_ext is not None
            else [Exterior.FIELD_TESTED, Exterior.MINIMAL_WEAR, Exterior.FACTORY_NEW, Exterior.WELL_WORN, Exterior.BATTLE_SCARRED]
        )
        for ext in exts:
            sku = ctx.dd.lookup_sku(pe.dict_key, ext)
            if sku is None:
                continue
            cands = []
            for plat in (Platform.BUFF, Platform.UU, Platform.C5, Platform.ECO):
                q = qmap.get((sku.sku_id, plat))
                if q and q.lowest_ask is not None and q.lowest_ask > Decimal("0") and (q.on_sale_count is None or q.on_sale_count > 0):
                    cands.append((q.lowest_ask, plat, sku, ext))
            if cands:
                cands.sort(key=lambda x: x[0])
                return cands[0]
        return None

    def _best_sell_net_for_sku(sku_id: str) -> tuple[Optional[Decimal], Optional[str]]:
        cands = []
        for plat in (Platform.BUFF, Platform.UU, Platform.C5, Platform.ECO):
            q = qmap.get((sku_id, plat))
            if q and q.lowest_ask is not None and q.lowest_ask > Decimal("0"):
                fee = Decimal("0.025") if plat == Platform.BUFF else Decimal("0.020")
                cands.append((q.lowest_ask * (Decimal("1") - fee), plat.value))
        if not cands:
            return None, None
        cands.sort(key=lambda x: x[0])
        return cands[0][0].quantize(Decimal("0.01")), cands[0][1]

    ext_enum = Exterior(target_exterior) if target_exterior in {e.value for e in Exterior} else None
    results_rows: list[dict[str, Any]] = []
    search_label = ""
    anchor_collections: list[str] = []

    if direction == "batch_backward":
        max_c = max(1, min(3, int(max_collections if include_cross_collection else 1)))
        kw = target_query.strip().casefold()
        cheapest_by_rar_coll: dict[Rarity, dict[str, tuple[Decimal, Platform, Any, Exterior]]] = {}
        for pe in ctx.dd.painted_by_key.values():
            if pe.category != Category.NORMAL or not pe.collection or pe.rarity == Rarity.EXTRAORDINARY:
                continue
            if pe.collection in ("限定物品", "猎杀者（违禁绝版）"):
                continue
            specs, _ = ctx.dd.get_next_tier_outcomes(pe.collection, pe.rarity, pe.category)
            if not specs:
                continue
            best = _best_buy_for_pe(pe, ext_enum)
            if best is None:
                continue
            b_map = cheapest_by_rar_coll.setdefault(pe.rarity, {})
            prev = b_map.get(pe.collection)
            if prev is None or best[0] < prev[0]:
                b_map[pe.collection] = (best[0], best[1], pe, best[3])

        evaluated_count = 0
        for rar in RARITY_ORDER[:-1]:
            coll_map = cheapest_by_rar_coll.get(rar, {})
            if not coll_map:
                continue
            need_n = 5 if rar == Rarity.COVERT else 10
            idx_r = RARITY_ORDER.index(rar)
            nxt_rar = RARITY_ORDER[idx_r + 1]
            sorted_colls = sorted(coll_map.items(), key=lambda kv: kv[1][0])
            top_fillers = sorted_colls[:2]

            for cname, (m_price, _m_plat, m_pe, m_ext) in sorted_colls:
                if kw and kw not in cname.casefold() and kw not in f"{m_pe.item_type} {m_pe.nickname}".casefold():
                    out_specs, _ = ctx.dd.get_next_tier_outcomes(cname, rar, Category.NORMAL)
                    if not any(kw in f"{os_.item_type} {os_.nickname}".casefold() for os_ in out_specs):
                        continue
                if budget_max is not None and m_price * Decimal(need_n) > budget_max * Decimal("1.8"):
                    continue

                m_wear = _pick_representative_wear(m_pe.canonical_min_float, m_pe.canonical_max_float, m_ext)
                combos: list[tuple[str, list[MaterialSlot], list[str]]] = [
                    (
                        f"纯系 · {cname}",
                        [MaterialSlot(m_pe.dict_key, wear=m_wear, unit_cost=m_price) for _ in range(need_n)],
                        [cname],
                    )
                ]
                if max_c >= 2:
                    for f_name, (f_price, _f_plat, f_pe, f_ext) in top_fillers[:1]:
                        if f_name == cname:
                            continue
                        f_wear = _pick_representative_wear(f_pe.canonical_min_float, f_pe.canonical_max_float, f_ext)
                        for n_m, n_f in (((2, 3), (1, 4)) if need_n == 5 else ((5, 5), (3, 7))):
                            combos.append(
                                (
                                    f"跨2池 {n_m}+{n_f} · {_short_collection_label(cname)} + {_short_collection_label(f_name)}",
                                    [MaterialSlot(m_pe.dict_key, wear=m_wear, unit_cost=m_price) for _ in range(n_m)]
                                    + [MaterialSlot(f_pe.dict_key, wear=f_wear, unit_cost=f_price) for _ in range(n_f)],
                                    [cname, f_name],
                                )
                            )
                if max_c >= 3 and len(top_fillers) >= 2:
                    f1_name, (f1_p, _, f1_pe, f1_ext) = top_fillers[0]
                    f2_name, (f2_p, _, f2_pe, f2_ext) = top_fillers[1]
                    if len({cname, f1_name, f2_name}) == 3:
                        f1_w = _pick_representative_wear(f1_pe.canonical_min_float, f1_pe.canonical_max_float, f1_ext)
                        f2_w = _pick_representative_wear(f2_pe.canonical_min_float, f2_pe.canonical_max_float, f2_ext)
                        if need_n == 10:
                            slots3 = (
                                [MaterialSlot(m_pe.dict_key, wear=m_wear, unit_cost=m_price) for _ in range(4)]
                                + [MaterialSlot(f1_pe.dict_key, wear=f1_w, unit_cost=f1_p) for _ in range(3)]
                                + [MaterialSlot(f2_pe.dict_key, wear=f2_w, unit_cost=f2_p) for _ in range(3)]
                            )
                        else:
                            slots3 = (
                                [MaterialSlot(m_pe.dict_key, wear=m_wear, unit_cost=m_price) for _ in range(2)]
                                + [MaterialSlot(f1_pe.dict_key, wear=f1_w, unit_cost=f1_p) for _ in range(2)]
                                + [MaterialSlot(f2_pe.dict_key, wear=f2_w, unit_cost=f2_p)]
                            )
                        combos.append(
                            (
                                f"跨3池 · {_short_collection_label(cname)}+{_short_collection_label(f1_name)}+{_short_collection_label(f2_name)}",
                                slots3,
                                [cname, f1_name, f2_name],
                            )
                        )

                for tag, slots, colls_used in combos:
                    est_cost = sum((s.unit_cost or Decimal("0")) for s in slots)
                    if budget_max is not None and est_cost > budget_max:
                        continue
                    ev = evaluate_tradeup_contract(slots, ctx.dd)
                    if not ev.valid:
                        continue
                    evaluated_count += 1
                    val = valuate_contract(ev, ctx.dd, qmap, Platform.BUFF, Decimal("0.025"), reference_time=now_iso)
                    if not val.complete_pricing or val.expected_net_profit is None:
                        continue
                    if min_roi_pct is not None and val.roi is not None and (val.roi * Decimal("100")) < min_roi_pct:
                        continue
                    rvid = _fmt_ts_code(now_iso, uuid.uuid4().hex[:4])
                    with ctx._lock:
                        ctx.cached_candidates[rvid] = val
                    row = _serialize_candidate_row(val, rvid, [])
                    # 有效求购与流动性卫生标注（蒸馏自 CS2OP「只算有效求购 / 防虚假 EV」）
                    min_bid_cnt: Optional[int] = None
                    for o in ev.outcomes:
                        osku = o.sku
                        if osku is None:
                            continue
                        qb = qmap.get((osku.sku_id, Platform.BUFF))
                        qu = qmap.get((osku.sku_id, Platform.UU))
                        bc = max(
                            int(qb.buy_order_count or 0) if qb else 0,
                            int(qu.buy_order_count or 0) if qu else 0,
                        )
                        if min_bid_cnt is None or bc < min_bid_cnt:
                            min_bid_cnt = bc
                    if min_bid_cnt is not None and min_bid_cnt < 3:
                        row["liq_flag"] = "低求购"
                    elif min_bid_cnt is not None and min_bid_cnt >= 20:
                        row["liq_flag"] = "高流动"
                    else:
                        row["liq_flag"] = "正常"
                    row["recipe_tag"] = tag
                    row["layer_title"] = f"{rar.value} → {nxt_rar.value}"
                    row["from_rarity"] = rar.value
                    row["to_rarity"] = nxt_rar.value
                    row["collections_used"] = colls_used
                    row["input_dict_keys"] = list(dict.fromkeys(s.dict_key for s in slots))
                    row["output_dict_keys"] = [o.spec.dict_key for o in ev.outcomes]
                    row["expected_profit"] = f"{val.expected_net_profit:+.2f}"
                    results_rows.append(row)

        results_rows.sort(
            key=lambda r: Decimal(str(r["expected_profit"])) if r.get("expected_profit") is not None else Decimal("-999999"),
            reverse=True,
        )
        top_rows = results_rows[:top_k]
        if top_rows:
            anchor_collections = list(dict.fromkeys(top_rows[0].get("collections_used") or []))
        pos_cnt = sum(1 for r in results_rows if Decimal(str(r["expected_profit"])) > 0)
        return {
            "ok": True,
            "direction": direction,
            "label": f"全库机会榜 (≤{max_c}池{' · 词:' + target_query.strip() if target_query.strip() else ''}) · 评估 {evaluated_count} 组，正EV {pos_cnt} 组",
            "anchor_collections": anchor_collections,
            "total_found": len(results_rows),
            "positive_count": pos_cnt,
            "candidates": top_rows,
        }

    if direction == "batch_forward":
        cheapest_fillers: dict[tuple[Rarity, Category], list[tuple[Decimal, Platform, Any, Exterior]]] = {}
        by_rc_coll: dict[tuple[Rarity, Category], dict[str, tuple[Decimal, Platform, Any, Exterior]]] = {}
        for pe in ctx.dd.painted_by_key.values():
            if not pe.collection or pe.rarity == Rarity.EXTRAORDINARY or pe.collection in ("限定物品", "猎杀者（违禁绝版）"):
                continue
            specs, _ = ctx.dd.get_next_tier_outcomes(pe.collection, pe.rarity, pe.category)
            if not specs:
                continue
            best = _best_buy_for_pe(pe, ext_enum)
            if best is None:
                continue
            m = by_rc_coll.setdefault((pe.rarity, pe.category), {})
            prev = m.get(pe.collection)
            if prev is None or best[0] < prev[0]:
                m[pe.collection] = (best[0], best[1], pe, best[3])
        for k_rc, m in by_rc_coll.items():
            cheapest_fillers[k_rc] = sorted(m.values(), key=lambda x: x[0])[:3]

        asset_diagnostics: list[dict[str, Any]] = []
        grouped_assets: dict[tuple[Rarity, Category], list[Any]] = {}
        for er in eligible_assets.values():
            a = er.asset
            pe = er.paint_entry
            if pe is None or not pe.collection or pe.rarity == Rarity.EXTRAORDINARY:
                continue
            grouped_assets.setdefault((pe.rarity, pe.category), []).append(er)

            sku = ctx.dd.lookup_sku_by_full_name(a.full_name)
            direct_sell, sell_plat = _best_sell_net_for_sku(sku.sku_id) if sku else (None, None)
            a_wear = Decimal(str(a.paint_wear)) if a.paint_wear is not None else Decimal("0.20")
            a_cost = a.acquired_cost if a.acquired_cost is not None else (direct_sell or Decimal("0"))
            need_n = 5 if pe.rarity == Rarity.COVERT else 10
            fillers = cheapest_fillers.get((pe.rarity, pe.category), [])

            best_ev_profit: Optional[Decimal] = None
            best_sub_val: Optional[Decimal] = None
            best_tag = "无可用配方"
            best_rvid = ""
            best_colls: list[str] = [pe.collection]

            for f_price, _f_plat, f_pe, f_ext in fillers[:2]:
                f_wear = _pick_representative_wear(f_pe.canonical_min_float, f_pe.canonical_max_float, f_ext)
                slots = [MaterialSlot(pe.dict_key, wear=a_wear, unit_cost=a_cost, is_owned=True)] + [
                    MaterialSlot(f_pe.dict_key, wear=f_wear, unit_cost=f_price) for _ in range(need_n - 1)
                ]
                ev = evaluate_tradeup_contract(slots, ctx.dd)
                if not ev.valid:
                    continue
                val = valuate_contract(ev, ctx.dd, qmap, Platform.BUFF, Decimal("0.025"), reference_time=now_iso)
                if val.expected_net_profit is None or val.expected_net_payout is None:
                    continue
                filler_cost = f_price * Decimal(need_n - 1)
                sub_val = (val.expected_net_payout - filler_cost).quantize(Decimal("0.01"))
                if best_ev_profit is None or val.expected_net_profit > best_ev_profit:
                    best_ev_profit = val.expected_net_profit
                    best_sub_val = sub_val
                    is_same = f_pe.collection == pe.collection
                    best_tag = f"纯系 {pe.collection}" if is_same else f"跨池 1+{need_n - 1} ({_short_collection_label(f_pe.collection)})"
                    best_colls = list(dict.fromkeys([pe.collection, f_pe.collection]))
                    best_rvid = _fmt_ts_code(now_iso, uuid.uuid4().hex[:4])
                    with ctx._lock:
                        ctx.cached_candidates[best_rvid] = val
                    if val.complete_pricing:
                        idx_r = RARITY_ORDER.index(pe.rarity)
                        nxt_l = RARITY_ORDER[idx_r + 1].value if idx_r + 1 < len(RARITY_ORDER) else "—"
                        row = _serialize_candidate_row(val, best_rvid, [a.asset_id])
                        row["recipe_tag"] = f"单件消耗 · {a.full_name[:12]} · {best_tag}"
                        row["layer_title"] = f"{pe.rarity.value} → {nxt_l}"
                        row["from_rarity"] = pe.rarity.value
                        row["to_rarity"] = nxt_l
                        row["collections_used"] = best_colls
                        row["input_dict_keys"] = list(dict.fromkeys(s.dict_key for s in slots))
                        row["output_dict_keys"] = [o.spec.dict_key for o in ev.outcomes]
                        row["expected_profit"] = f"{val.expected_net_profit:+.2f}"
                        results_rows.append(row)

            delta = (best_sub_val - direct_sell) if (best_sub_val is not None and direct_sell is not None) else None
            rec_action = "CRAFT" if (delta is not None and delta > Decimal("0")) else ("SELL" if direct_sell is not None else "HOLD")
            asset_diagnostics.append(
                {
                    "asset_id": a.asset_id,
                    "name": a.full_name,
                    "rarity": pe.rarity.value,
                    "collection": pe.collection,
                    "wear": _fmt_full_wear(a_wear),
                    "acquired_cost": f"{a.acquired_cost:.2f}" if a.acquired_cost is not None else None,
                    "direct_sell_net": f"{direct_sell:.2f}" if direct_sell is not None else None,
                    "sell_platform": sell_plat,
                    "craft_sub_value": f"{best_sub_val:.2f}" if best_sub_val is not None else None,
                    "craft_ev_profit": f"{best_ev_profit:+.2f}" if best_ev_profit is not None else None,
                    "value_delta": f"{delta:+.2f}" if delta is not None else None,
                    "action": rec_action,
                    "action_zh": "优先入炉" if rec_action == "CRAFT" else ("建议直卖" if rec_action == "SELL" else "待核价"),
                    "best_tag": best_tag,
                    "recipe_version_id": best_rvid,
                    "collections_used": best_colls,
                }
            )

        combo_rows: list[dict[str, Any]] = []
        for (rar, cat), ers in grouped_assets.items():
            if len(ers) < 2:
                continue
            need_n = 5 if rar == Rarity.COVERT else 10
            ers_sorted = sorted(
                ers,
                key=lambda x: (x.asset.acquired_cost if x.asset.acquired_cost is not None else Decimal("999999")),
            )
            take = ers_sorted[:need_n]
            slots_c: list[MaterialSlot] = []
            owned_ids: list[str] = []
            colls_c: list[str] = []
            for er in take:
                pe = er.paint_entry
                w = Decimal(str(er.asset.paint_wear)) if er.asset.paint_wear is not None else Decimal("0.20")
                c_val = er.asset.acquired_cost if er.asset.acquired_cost is not None else Decimal("0")
                slots_c.append(MaterialSlot(pe.dict_key, wear=w, unit_cost=c_val, is_owned=True))
                owned_ids.append(er.asset.asset_id)
                if pe.collection not in colls_c:
                    colls_c.append(pe.collection)
            rem = need_n - len(slots_c)
            if rem > 0:
                fillers = cheapest_fillers.get((rar, cat), [])
                if not fillers:
                    continue
                f_price, _f_plat, f_pe, f_ext = fillers[0]
                f_wear = _pick_representative_wear(f_pe.canonical_min_float, f_pe.canonical_max_float, f_ext)
                for _ in range(rem):
                    slots_c.append(MaterialSlot(f_pe.dict_key, wear=f_wear, unit_cost=f_price))
                if f_pe.collection not in colls_c:
                    colls_c.append(f_pe.collection)

            ev = evaluate_tradeup_contract(slots_c, ctx.dd)
            if not ev.valid:
                continue
            val = valuate_contract(ev, ctx.dd, qmap, Platform.BUFF, Decimal("0.025"), reference_time=now_iso)
            rvid = _fmt_ts_code(now_iso, uuid.uuid4().hex[:4])
            with ctx._lock:
                ctx.cached_candidates[rvid] = val
            idx_r = RARITY_ORDER.index(rar)
            nxt_l = RARITY_ORDER[idx_r + 1].value if idx_r + 1 < len(RARITY_ORDER) else "—"
            row = _serialize_candidate_row(val, rvid, owned_ids)
            row["recipe_tag"] = f"★打包消耗 {len(take)} 件库存 + 补{rem}件"
            row["layer_title"] = f"{rar.value} → {nxt_l}"
            row["from_rarity"] = rar.value
            row["to_rarity"] = nxt_l
            row["collections_used"] = colls_c[:3]
            row["input_dict_keys"] = list(dict.fromkeys(s.dict_key for s in slots_c))
            row["output_dict_keys"] = [o.spec.dict_key for o in ev.outcomes]
            row["expected_profit"] = f"{val.expected_net_profit:+.2f}" if val.expected_net_profit is not None else None
            combo_rows.append(row)

        asset_diagnostics.sort(
            key=lambda x: (
                1 if x["action"] == "CRAFT" else 0,
                Decimal(str(x["value_delta"])) if x.get("value_delta") is not None else Decimal("-999999"),
            ),
            reverse=True,
        )
        results_rows.sort(
            key=lambda r: Decimal(str(r["expected_profit"])) if r.get("expected_profit") is not None else Decimal("-999999"),
            reverse=True,
        )
        merged_cands = combo_rows + results_rows[: max(1, top_k - len(combo_rows))]
        craft_cnt = sum(1 for x in asset_diagnostics if x["action"] == "CRAFT")
        sell_cnt = sum(1 for x in asset_diagnostics if x["action"] == "SELL")
        if merged_cands:
            anchor_collections = list(dict.fromkeys((merged_cands[0].get("collections_used") or [])[:3]))
        return {
            "ok": True,
            "direction": direction,
            "label": f"全库存诊断 {len(asset_diagnostics)} 件：建议入炉 {craft_cnt} · 建议直卖 {sell_cnt} · 打包 {len(combo_rows)} 组",
            "anchor_collections": anchor_collections,
            "total_found": len(merged_cands),
            "total_assets": len(asset_diagnostics),
            "craft_recommended_count": craft_cnt,
            "sell_recommended_count": sell_cnt,
            "combo_count": len(combo_rows),
            "asset_diagnostics": asset_diagnostics,
            "candidates": merged_cands,
        }

    if direction == "backward":
        t_pe = _find_paint_entry(target_query)
        if t_pe is None or not t_pe.collection:
            return {"ok": False, "error": f"未找到可反向构建的目标饰品：{target_query}"}
        idx_r = RARITY_ORDER.index(t_pe.rarity) if t_pe.rarity in RARITY_ORDER else 0
        if idx_r <= 0:
            return {"ok": False, "error": f"{t_pe.dict_key} 为消费级，无法再向上反向推导配方"}
        in_rar = RARITY_ORDER[idx_r - 1]
        need_n = 5 if in_rar == Rarity.COVERT else 10
        anchor_collections = [t_pe.collection]
        search_label = f"反向目标：{t_pe.item_type} | {t_pe.nickname} ({t_pe.collection})"

        # 同收藏品上一阶全部候选主料
        main_entries = [
            pe for pe in ctx.dd.painted_by_key.values()
            if pe.collection == t_pe.collection and pe.rarity == in_rar and pe.category == t_pe.category
        ]
        # 跨收藏品最便宜同品质垫子（Top 2 不同收藏品）
        cheapest_fillers = []
        if include_cross_collection:
            by_other_coll: dict[str, tuple[Decimal, Platform, Any, Exterior, Any]] = {}
            for pe in ctx.dd.painted_by_key.values():
                if pe.collection == t_pe.collection or pe.rarity != in_rar or pe.category != t_pe.category or not pe.collection:
                    continue
                if pe.collection in ("限定物品", "猎杀者（违禁绝版）"):
                    continue
                # 确认该垫子来源有合法高一级产物池
                specs, _ = ctx.dd.get_next_tier_outcomes(pe.collection, in_rar, t_pe.category)
                if not specs:
                    continue
                best = _best_buy_for_pe(pe, ext_enum)
                if best is None:
                    continue
                prev = by_other_coll.get(pe.collection)
                if prev is None or best[0] < prev[0]:
                    by_other_coll[pe.collection] = (best[0], best[1], pe, best[3], best[2])
            cheapest_fillers = sorted(by_other_coll.values(), key=lambda x: x[0])[:2]

        for m_pe in main_entries:
            m_best = _best_buy_for_pe(m_pe, ext_enum)
            if m_best is None:
                continue
            m_price, m_plat, m_sku, m_ext = m_best
            m_wear = _pick_representative_wear(m_pe.canonical_min_float, m_pe.canonical_max_float, m_ext)

            combos: list[tuple[str, list[MaterialSlot], list[str]]] = [
                (
                    f"纯系 {m_pe.collection}",
                    [MaterialSlot(m_pe.dict_key, wear=m_wear, unit_cost=m_price) for _ in range(need_n)],
                    [m_pe.collection],
                )
            ]
            splits = ((3, 2), (2, 3), (1, 4)) if need_n == 5 else ((7, 3), (5, 5), (3, 7), (1, 9))
            for f_price, _f_plat, f_pe, f_ext, _f_sku in cheapest_fillers[:1]:
                f_wear = _pick_representative_wear(f_pe.canonical_min_float, f_pe.canonical_max_float, f_ext)
                for n_main, n_fill in splits:
                    slots = [
                        MaterialSlot(m_pe.dict_key, wear=m_wear, unit_cost=m_price) for _ in range(n_main)
                    ] + [
                        MaterialSlot(f_pe.dict_key, wear=f_wear, unit_cost=f_price) for _ in range(n_fill)
                    ]
                    combos.append((f"跨池 {n_main}+{n_fill} ({f_pe.collection})", slots, [m_pe.collection, f_pe.collection]))

            for tag, slots, colls_used in combos:
                ev = evaluate_tradeup_contract(slots, ctx.dd)
                if not ev.valid:
                    continue
                val = valuate_contract(ev, ctx.dd, qmap, Platform.BUFF, Decimal("0.025"), reference_time=now_iso)
                rvid = _fmt_ts_code(now_iso, uuid.uuid4().hex[:4])
                with ctx._lock:
                    ctx.cached_candidates[rvid] = val
                row = _serialize_candidate_row(val, rvid, [])
                row["recipe_tag"] = tag
                row["layer_title"] = f"{in_rar.value} → {t_pe.rarity.value}"
                row["from_rarity"] = in_rar.value
                row["to_rarity"] = t_pe.rarity.value
                row["collections_used"] = colls_used
                row["input_dict_keys"] = list(dict.fromkeys(s.dict_key for s in slots))
                row["output_dict_keys"] = [o.spec.dict_key for o in ev.outcomes]
                row["expected_profit"] = f"{val.expected_net_profit:+.2f}" if val.expected_net_profit is not None else None
                results_rows.append(row)

    else:
        # 正向搜索：从真实库存单件 OR 指定材料出发
        anchor_asset: Optional[InventoryAsset] = None
        if anchor_asset_id and anchor_asset_id in eligible_assets:
            er = eligible_assets[anchor_asset_id]
            anchor_asset = er.asset
            a_pe = er.paint_entry
            a_wear = Decimal(str(anchor_asset.paint_wear)) if anchor_asset.paint_wear is not None else Decimal("0.20")
            search_label = f"正向库存：{anchor_asset.full_name} (资产#{anchor_asset.asset_id[-6:]} · 磨损{_fmt_full_wear(a_wear)})"
        else:
            a_pe = _find_paint_entry(anchor_query)
            if a_pe is None:
                return {"ok": False, "error": f"未找到正向起始材料：{anchor_query or anchor_asset_id}"}
            a_wear = anchor_wear if anchor_wear is not None else _pick_representative_wear(a_pe.canonical_min_float, a_pe.canonical_max_float, ext_enum or Exterior.FIELD_TESTED)
            search_label = f"正向材料：{a_pe.item_type} | {a_pe.nickname} (磨损{_fmt_full_wear(a_wear)})"

        if a_pe is None or not a_pe.collection:
            return {"ok": False, "error": "起始单件无有效收藏品归属，无法构建汰换路径"}
        need_n = 5 if a_pe.rarity == Rarity.COVERT else 10
        idx_r = RARITY_ORDER.index(a_pe.rarity) if a_pe.rarity in RARITY_ORDER else 0
        nxt_rar_label = RARITY_ORDER[idx_r + 1].value if idx_r + 1 < len(RARITY_ORDER) else "—"
        anchor_collections = [a_pe.collection]

        a_best = _best_buy_for_pe(a_pe, ext_enum)
        a_unit_cost = (
            anchor_asset.acquired_cost
            if (anchor_asset and anchor_asset.acquired_cost is not None)
            else (a_best[0] if a_best else Decimal("0"))
        )

        # 查找同品质最便宜 3 个跨收藏品垫子
        by_coll_filler: dict[str, tuple[Decimal, Platform, Any, Exterior]] = {}
        for pe in ctx.dd.painted_by_key.values():
            if pe.rarity != a_pe.rarity or pe.category != a_pe.category or not pe.collection:
                continue
            if pe.collection in ("限定物品", "猎杀者（违禁绝版）"):
                continue
            specs, _ = ctx.dd.get_next_tier_outcomes(pe.collection, a_pe.rarity, a_pe.category)
            if not specs:
                continue
            best = _best_buy_for_pe(pe, ext_enum)
            if best is None:
                continue
            prev = by_coll_filler.get(pe.collection)
            if prev is None or best[0] < prev[0]:
                by_coll_filler[pe.collection] = (best[0], best[1], pe, best[3])

        top_fillers = sorted(by_coll_filler.values(), key=lambda x: x[0])[:4]
        for f_price, _f_plat, f_pe, f_ext in top_fillers:
            f_wear = _pick_representative_wear(f_pe.canonical_min_float, f_pe.canonical_max_float, f_ext)
            is_same = f_pe.collection == a_pe.collection
            splits = ((need_n, 0),) if is_same else (((1, 4), (2, 3)) if need_n == 5 else ((1, 9), (3, 7), (5, 5)))
            for n_a, n_f in splits:
                slots = [
                    MaterialSlot(a_pe.dict_key, wear=a_wear, unit_cost=a_unit_cost, is_owned=(anchor_asset is not None and i == 0))
                    for i in range(n_a)
                ] + [
                    MaterialSlot(f_pe.dict_key, wear=f_wear, unit_cost=f_price) for _ in range(n_f)
                ]
                ev = evaluate_tradeup_contract(slots, ctx.dd)
                if not ev.valid:
                    continue
                val = valuate_contract(ev, ctx.dd, qmap, Platform.BUFF, Decimal("0.025"), reference_time=now_iso)
                rvid = _fmt_ts_code(now_iso, uuid.uuid4().hex[:4])
                with ctx._lock:
                    ctx.cached_candidates[rvid] = val
                row = _serialize_candidate_row(val, rvid, [anchor_asset.asset_id] if anchor_asset else [])
                row["recipe_tag"] = (
                    f"纯系 {a_pe.collection}"
                    if is_same
                    else f"跨池 {n_a}+{n_f} ({f_pe.collection})"
                )
                row["layer_title"] = f"{a_pe.rarity.value} → {nxt_rar_label}"
                row["from_rarity"] = a_pe.rarity.value
                row["to_rarity"] = nxt_rar_label
                row["collections_used"] = list(dict.fromkeys([a_pe.collection, f_pe.collection]))
                row["input_dict_keys"] = list(dict.fromkeys(s.dict_key for s in slots))
                row["output_dict_keys"] = [o.spec.dict_key for o in ev.outcomes]
                row["expected_profit"] = f"{val.expected_net_profit:+.2f}" if val.expected_net_profit is not None else None
                results_rows.append(row)

    results_rows.sort(
        key=lambda r: (
            1 if r.get("complete_pricing") else 0,
            Decimal(str(r["expected_profit"])) if r.get("expected_profit") is not None else Decimal("-999999"),
        ),
        reverse=True,
    )
    top_rows = results_rows[:top_k]
    return {
        "ok": True,
        "direction": direction,
        "label": search_label,
        "anchor_collections": anchor_collections,
        "total_found": len(results_rows),
        "candidates": top_rows,
    }


def _build_linked_recipe_tree(
    ctx: "ForgeWebContext",
    repo: TradeUpRepository,
    recipe_version_id: str = "",
    wear_override: Optional[Decimal] = None,
    skip_buy_price: Optional[Decimal] = None,
) -> dict[str, Any]:
    """将候选配方表中的真实配方实时映射为可交互多层数学汰换树（供 Web SVG 树画布与压测面板驱动）。"""
    from fractions import Fraction

    from cs2_tradeup.domain import NEXT_RARITY
    from cs2_tradeup.engine.wear import classify_exterior_decimal, to_exact_decimal
    from cs2_tradeup.planner import (
        CraftStageSpec,
        OutcomeBranchSpec,
        evaluate_multistage_tree,
        run_stress_test,
    )
    from cs2_tradeup.valuation.market_sentiment import analyze_sku_exit_cost

    # 从缓存候选配方中定位对应 recipe_version_id（未传时取首条）
    cand_val = None
    with ctx._lock:
        if recipe_version_id and recipe_version_id in ctx.cached_candidates:
            cand_val = ctx.cached_candidates[recipe_version_id]
        elif ctx.cached_candidates:
            first_key = next(iter(ctx.cached_candidates))
            recipe_version_id = first_key
            cand_val = ctx.cached_candidates[first_key]

    if cand_val is None:
        return {"ok": False, "error": "当前暂无候选配方可供建模，请先加载候选配方表"}

    c = cand_val.contract
    # 若用户拖动 Web 交互式磨损滑块，则按新磨损实时重算合同
    if wear_override is not None:
        new_slots = [
            MaterialSlot(
                dict_key=inp.dict_key,
                wear=wear_override,
                is_owned=inp.is_owned,
                unit_cost=inp.unit_cost,
            )
            for inp in c.input_details
        ]
        c_eval = evaluate_tradeup_contract(new_slots, ctx.dd)
        if c_eval.valid:
            c = c_eval

    root_cost = cand_val.total_cost or Decimal("0")
    root_cash = cand_val.cash_topup_needed if cand_val.cash_topup_needed is not None else root_cost
    base_wear = (
        c.input_details[0].input_wear
        if (c.input_details and c.input_details[0].input_wear is not None)
        else Decimal("0.05")
    )

    def _quote_for_sku(sku_id: Optional[str]) -> tuple[Optional[Decimal], Optional[Decimal], Optional[Decimal], Optional[Platform], str]:
        """返回 (挂卖净回款, 秒抛求购净回款, 求购折价%, 最优平台, 流动性等级)。"""
        if not sku_id:
            return None, None, None, None, "缺价"
        best_ask_net: Optional[Decimal] = None
        best_bid_net: Optional[Decimal] = None
        best_disc: Optional[Decimal] = None
        best_plat: Optional[Platform] = None
        best_grade = "缺买盘"
        for plat in (Platform.BUFF, Platform.UU, Platform.C5, Platform.ECO):
            q = repo.get_latest_quote(sku_id, plat)
            if q is None:
                continue
            ex = analyze_sku_exit_cost(q)
            if ex.normal_sell_net is not None and (best_ask_net is None or ex.normal_sell_net > best_ask_net):
                best_ask_net = ex.normal_sell_net
                best_bid_net = ex.instant_exit_net
                best_disc = ex.instant_exit_discount_pct
                best_plat = plat
                best_grade = ex.liquidity_grade
        return best_ask_net, best_bid_net, best_disc, best_plat, best_grade

    branches: list[OutcomeBranchSpec] = []
    exit_meta: dict[str, dict[str, Any]] = {}

    for idx, out in enumerate(c.outcomes, start=1):
        sku_id = out.sku.sku_id if out.sku else None
        wear_dec = out.predicted_wear if out.predicted_wear is not None else Decimal("0.05")
        sell_net, bid_net, disc_pct, sell_plat, liq_grade = _quote_for_sku(sku_id)
        if sell_net is None:
            # 兜底使用估值器参考价
            matched_ov = next((o for o in cand_val.valued_outcomes if o.outcome.spec.dict_key == out.spec.dict_key), None)
            if matched_ov and matched_ov.net_payout is not None:
                sell_net = matched_ov.net_payout

        # 检查是否可继续进入第 2 层汰换（同收藏品存在更高品质产物）
        next_stage: Optional[CraftStageSpec] = None
        if not out.spec.is_vanilla and out.spec.paint_entry is not None:
            pe = out.spec.paint_entry
            nxt_rarity = NEXT_RARITY.get(pe.rarity)
            if nxt_rarity is not None and pe.collection:
                next_specs, _ = ctx.dd.get_next_tier_outcomes(pe.collection, pe.rarity, pe.category)
                if next_specs:
                    l2_n = 5 if pe.rarity == Rarity.COVERT else 10
                    l2_slots = [MaterialSlot(dict_key=pe.dict_key, wear=wear_dec) for _ in range(l2_n)]
                    l2_eval = evaluate_tradeup_contract(l2_slots, ctx.dd)
                    if l2_eval.valid and l2_eval.outcomes:
                        # 估算补购 (l2_n - 1) 件同款成本
                        unit_buy = (sell_net / Decimal("0.975")).quantize(Decimal("0.01")) if sell_net else Decimal("10.00")
                        l2_topup = (unit_buy * Decimal(l2_n - 1)).quantize(Decimal("0.01"))
                        l2_branches: list[OutcomeBranchSpec] = []
                        for j, o2 in enumerate(l2_eval.outcomes, start=1):
                            s2_id = o2.sku.sku_id if o2.sku else None
                            w2 = o2.predicted_wear if o2.predicted_wear is not None else Decimal("0.05")
                            s2_net, b2_net, d2_pct, p2_plat, g2 = _quote_for_sku(s2_id)
                            if s2_net is None:
                                s2_net = (unit_buy * Decimal(l2_n) * Decimal("1.12")).quantize(Decimal("0.01"))
                            b2_id = f"l2_{idx}_{j}"
                            exit_meta[f"L1/b{idx}/{b2_id}"] = {
                                "instant_exit_net": f"{b2_net:.2f}" if b2_net is not None else None,
                                "exit_discount_pct": f"{d2_pct}%" if d2_pct is not None else None,
                                "liquidity_grade": g2,
                                "sku_id": s2_id or "",
                            }
                            l2_branches.append(
                                OutcomeBranchSpec(
                                    branch_id=b2_id,
                                    dict_key=o2.spec.dict_key,
                                    label=o2.display_name,
                                    exact_wear=w2,
                                    branch_probability=o2.probability,
                                    sell_value=s2_net,
                                    sell_platform=p2_plat or Platform.BUFF,
                                    estimated_exit_days=3,
                                )
                            )
                        next_stage = CraftStageSpec(
                            stage_id=f"L2_{idx}",
                            input_cash_cost=l2_topup,
                            input_total_cost=l2_topup,
                            outcomes=tuple(l2_branches),
                            cooldown_days=7,
                        )

        b_id = f"b{idx}"
        exit_meta[f"L1/{b_id}"] = {
            "instant_exit_net": f"{bid_net:.2f}" if bid_net is not None else None,
            "exit_discount_pct": f"{disc_pct}%" if disc_pct is not None else None,
            "liquidity_grade": liq_grade,
            "sku_id": sku_id or "",
        }
        branches.append(
            OutcomeBranchSpec(
                branch_id=b_id,
                dict_key=out.spec.dict_key,
                label=out.display_name,
                exact_wear=wear_dec,
                branch_probability=out.probability,
                sell_value=sell_net or Decimal("0"),
                sell_platform=sell_plat or Platform.BUFF,
                next_craft_stage=next_stage,
                direct_market_buy_cost=skip_buy_price if (idx == 1 and next_stage is not None) else None,
                direct_market_buy_platform=Platform.UU if (idx == 1 and next_stage is not None and skip_buy_price is not None) else None,
                estimated_exit_days=2,
            )
        )

    root_stage = CraftStageSpec(
        stage_id="L1",
        input_cash_cost=root_cash,
        input_total_cost=root_cost,
        outcomes=tuple(branches),
        cooldown_days=7,
        notes=f"{cand_val.pairing_str} · {c.input_rarity.value if c.input_rarity else ''}→{c.output_rarity.value if c.output_rarity else ''}",
    )
    tree_plan = evaluate_multistage_tree(root_stage, plan_id=recipe_version_id, direction="linked")
    stress = run_stress_test(root_stage, base_plan=tree_plan, allow_skip_layer=tree_plan.skipped_lower_layer)

    nodes_out = []
    for n in tree_plan.nodes:
        meta = exit_meta.get(n.node_id, {})
        nodes_out.append(
            {
                "node_id": n.node_id,
                "parent_node_id": n.parent_node_id,
                "depth": n.depth,
                "dict_key": n.dict_key,
                "label": n.label,
                "exact_wear": str(n.exact_wear) if n.exact_wear is not None else "—",
                "exterior": n.exterior.value if n.exterior else "—",
                "reach_prob": float(n.reach_probability),
                "reach_pct": f"{float(n.reach_probability) * 100:.1f}%",
                "sell_value": f"{n.sell_value:.2f}" if n.sell_value is not None else None,
                "craft_value": f"{n.craft_value:.2f}" if n.craft_value is not None else None,
                "chosen_action": n.chosen_action.value,
                "chosen_value": f"{n.chosen_value:.2f}",
                "node_cash_outlay": f"{n.node_cash_outlay:.2f}",
                "node_peak_cash": f"{n.node_peak_cash:.2f}",
                "instant_exit_net": meta.get("instant_exit_net"),
                "exit_discount_pct": meta.get("exit_discount_pct"),
                "liquidity_grade": meta.get("liquidity_grade", "—"),
                "sku_id": meta.get("sku_id", ""),
            }
        )

    return {
        "ok": True,
        "recipe_version_id": recipe_version_id,
        "title": root_stage.notes,
        "base_wear": f"{base_wear:.4f}",
        "avg_normalized_wear": f"{c.average_normalized_wear:.6f}" if c.average_normalized_wear is not None else "—",
        "skipped_lower_layer": tree_plan.skipped_lower_layer,
        "expected_total_cost": f"{tree_plan.expected_total_cost:.2f}",
        "expected_topup_cost": f"{tree_plan.expected_topup_cost:.2f}",
        "peak_cash_required": f"{tree_plan.peak_cash_required:.2f}",
        "expected_net_payout": f"{tree_plan.expected_net_payout:.2f}",
        "expected_net_profit": f"{tree_plan.expected_net_profit:+.2f}",
        "nodes": nodes_out,
        "stress": {
            "expected_lockup_days": str(stress.expected_lockup_days),
            "peak_lockup_days": stress.peak_lockup_days,
            "annualized_roi_pct": f"{float(stress.annualized_turnover_roi) * 100:.1f}%" if stress.annualized_turnover_roi is not None else "—",
            "breakeven_drawdown_pct": f"{stress.breakeven_max_drawdown_pct}%" if stress.breakeven_max_drawdown_pct is not None else "—",
            "strategy_flip_drawdown_pct": f"{stress.strategy_flip_drawdown_pct}%" if stress.strategy_flip_drawdown_pct is not None else "—",
            "scenarios": [
                {
                    "name": sc.scenario_name,
                    "profit": f"{sc.expected_net_profit:+.2f}",
                    "payout": f"{sc.expected_net_payout:.2f}",
                    "lockup_days": str(sc.expected_lockup_days),
                    "annual_roi": f"{float(sc.annualized_turnover_roi) * 100:.1f}%" if sc.annualized_turnover_roi is not None else "—",
                }
                for sc in stress.scenarios
            ],
        },
    }


def _serialize_sku_card(sku: MarketSku, dd: DataDictionary, repo: TradeUpRepository) -> dict[str, Any]:
    pe = dd.get_paint_entry(sku.dict_key)
    quotes: dict[str, Any] = {}
    for plat in Platform:
        q = repo.get_latest_quote(sku.sku_id, plat)
        if q is not None:
            quotes[plat.value] = {
                "lowest_ask": f"{q.lowest_ask:.2f}" if q.lowest_ask is not None else None,
                "highest_bid": f"{q.highest_bid:.2f}" if q.highest_bid is not None else None,
                "on_sale_count": q.on_sale_count,
                "recent_turnover": q.recent_turnover,
                "quoted_at": q.quoted_at,
                "status": q.quote_status,
            }
    return {
        "sku_id": sku.sku_id,
        "dict_key": sku.dict_key,
        "csqaq_goods": sku.platform_ids[Platform.CSQAQ],
        "full_name": sku.full_name,
        "market_hash_name": sku.market_hash_name,
        "item_type": sku.item_type,
        "category": sku.category.value,
        "nickname": sku.nickname or "无涂装（原版）",
        "exterior": sku.exterior.value if sku.exterior else "无涂装",
        "rarity": pe.rarity.value if pe else Rarity.EXTRAORDINARY.value,
        "float_range": f"{pe.raw_min_str} – {pe.raw_max_str}" if pe else "NULL",
        "collections": dd.get_collections_for_sku(sku),
        "platform_ids": {p.value: v for p, v in sku.platform_ids.items() if v},
        "platform_links": {p.value: u for p, u in build_platform_links(sku).items()},
        "is_buff_only": sku.is_buff_only,
        "quotes": quotes,
    }


def _passes_extra_filters(val: RecipeValuation, conf: dict[str, Any]) -> bool:
    """校验条件表 2（成本/倍率/保本/头号/ROI 上下限）与条件表 3（类型/外观）。"""
    c_lo, c_hi = parse_range(str(conf.get("cost") or ""))
    if val.total_cost is not None:
        if c_lo is not None and val.total_cost < c_lo:
            return False
        if c_hi is not None and val.total_cost > c_hi:
            return False

    m_lo, m_hi = parse_range(str(conf.get("multiple") or ""))
    if (m_lo is not None or m_hi is not None):
        if val.max_multiple is None:
            return False
        if m_lo is not None and val.max_multiple < m_lo:
            return False
        if m_hi is not None and val.max_multiple > m_hi:
            return False

    b_lo, b_hi = parse_range(str(conf.get("breakeven") or ""))
    if (b_lo is not None or b_hi is not None):
        if val.breakeven_probability_pct is None:
            return False
        if b_lo is not None and val.breakeven_probability_pct < b_lo:
            return False
        if b_hi is not None and val.breakeven_probability_pct > b_hi:
            return False

    h_lo, h_hi = parse_range(str(conf.get("head") or ""))
    if (h_lo is not None or h_hi is not None):
        if val.head_probability_pct is None:
            return False
        if h_lo is not None and val.head_probability_pct < h_lo:
            return False
        if h_hi is not None and val.head_probability_pct > h_hi:
            return False

    r_lo, r_hi = parse_range(str(conf.get("roi") or ""))
    if (r_lo is not None or r_hi is not None):
        if val.roi_pct is None:
            return False
        if r_lo is not None and val.roi_pct < r_lo:
            return False
        if r_hi is not None and val.roi_pct > r_hi:
            return False

    itype = str(conf.get("item_type") or "").strip()
    if itype:
        if not any(
            itype.casefold() in (req.dict_key.casefold())
            for req in val.requirements
        ):
            return False
    return True


def _serialize_candidate_row(
    val: RecipeValuation,
    recipe_version_id: str,
    used_asset_ids: list[str],
) -> dict[str, Any]:
    c = val.contract
    materials = []
    for req in val.requirements:
        sku = req.representative_sku
        materials.append(
            {
                "req_line_no": req.req_line_no,
                "csqaq_goods": sku.platform_ids[Platform.CSQAQ] if sku else "",
                "sku_id": sku.sku_id if sku else "",
                "dict_key": req.dict_key,
                "name": sku.full_name if sku else req.dict_key,
                "collection": req.collection,
                "wear": (
                    _fmt_full_wear(max(req.sample_wears))
                    if (req.sample_wears and req.owned_used_count > 0)
                    else (f"{float(max(req.sample_wears)):.3f}" if req.sample_wears else "—")
                ),
                "is_estimated_wear": req.owned_used_count == 0,
                "count": req.required_count,
                "owned_count": req.owned_used_count,
                "need_buy_count": req.need_buy_count,
                "quote_price": f"{req.reference_buy_unit_price:.2f}"
                if req.reference_buy_unit_price is not None
                else None,
            }
        )

    outcomes = []
    for vo in val.valued_outcomes:
        o = vo.outcome
        sku = o.sku
        outcomes.append(
            {
                "csqaq_goods": sku.platform_ids[Platform.CSQAQ] if sku else "",
                "sku_id": sku.sku_id if sku else "",
                "name": o.display_name,
                "wear": _fmt_full_wear(o.predicted_wear)
                if o.predicted_wear is not None
                else ("—" if o.spec.is_vanilla else "待定"),
                "exterior": o.exterior.value if o.exterior else "—",
                "probability_pct": f"{o.probability_pct:.2f}%",
                "source_breakdown": " + ".join(
                    f"{sc.collection}({sc.input_count}/{sc.total_inputs}÷{sc.pool_size})"
                    for sc in o.source_contributions
                ),
                "quote_price": f"{vo.reference_ask_price:.2f}"
                if vo.is_priced and vo.reference_ask_price is not None
                else None,
                "net_payout": f"{vo.net_payout:.2f}"
                if vo.is_priced and vo.net_payout is not None
                else None,
                "above_cost": bool(vo.meets_breakeven),
                "is_priced": vo.is_priced,
                "missing_reason": vo.missing_price_reason,
                "boundary_hints": [h.explanation for h in o.boundary_hints[:3]],
            }
        )

    return {
        "recipe_version_id": recipe_version_id,
        "recipe_ts": _fmt_ts_code(val.reference_time, recipe_version_id[-4:]),
        "rarity": c.input_rarity.value if c.input_rarity else "—",
        "pairing": val.pairing_str,
        "cost": f"{val.total_cost:.2f}" if val.total_cost is not None else None,
        "owned_cost": f"{val.owned_cost:.2f}",
        "cash_topup": f"{val.cash_topup_needed:.2f}"
        if val.cash_topup_needed is not None
        else None,
        "multiple": f"{val.max_multiple:.2f}×" if val.max_multiple is not None else None,
        "breakeven": f"{val.breakeven_probability_pct:.1f}%"
        if val.breakeven_probability_pct is not None
        else None,
        "head": f"{val.head_probability_pct:.1f}%"
        if val.head_probability_pct is not None
        else None,
        "roi": f"{val.roi_pct:.2f}%" if val.roi_pct is not None else None,
        "unpriced_pct": f"{val.unpriced_probability_pct:.1f}%"
        if val.unpriced_probability_pct > 0
        else None,
        "complete_pricing": val.complete_pricing,
        "used_asset_ids": used_asset_ids,
        "materials": materials,
        "outcomes": outcomes,
        "formulas": val.formula_breakdown,
    }


def _import_inventory_json_payload(
    payload: dict[str, Any],
    repo: TradeUpRepository,
    dd: DataDictionary,
) -> dict[str, Any]:
    """兼容导入原项目 sample-inventory.json / BUFF 导出 JSON 与扁平数组。"""
    source = str(payload.get("source") or "json_import")
    account = str(payload.get("account") or payload.get("account_id") or "personal_1")
    context_id = f"{payload.get('appid', '730')}_{payload.get('contextid', '2')}"
    observed_at = str(
        payload.get("observed_at") or datetime.now(timezone.utc).isoformat()
    )
    snapshot_id = str(payload.get("snapshot_id") or DEMO_SNAPSHOT_ID)

    raw_items: list[dict[str, Any]] = []
    if isinstance(payload.get("pages"), list):
        for page in payload["pages"]:
            if isinstance(page, dict) and isinstance(page.get("items"), list):
                raw_items.extend(page["items"])
    elif isinstance(payload.get("items"), list):
        raw_items.extend(payload["items"])
    elif isinstance(payload, list):
        raw_items.extend(payload)

    imported = 0
    skipped_dup = 0
    for item in raw_items:
        aid = str(item.get("assetid") or item.get("asset_id") or "").strip()
        if not aid:
            continue
        name = str(item.get("name") or item.get("full_name") or "").strip()
        goods_id = str(item.get("csqaq_goods") or item.get("goods_id") or "").strip()
        sku = (
            dd.lookup_sku_by_platform_id(Platform.CSQAQ, goods_id)
            or dd.lookup_sku_by_platform_id(Platform.BUFF, goods_id)
            or dd.lookup_sku_by_full_name(name)
        )
        wear_raw = item.get("wear") or item.get("paint_wear")
        wear_val = float(wear_raw) if wear_raw not in (None, "", "null") else None
        restriction = str(item.get("restriction") or item.get("restricted_until") or "").strip()
        cost_raw = item.get("acquired_cost") or item.get("price")
        cost_val = Decimal(str(cost_raw)) if cost_raw not in (None, "") else None

        asset = InventoryAsset(
            snapshot_id=snapshot_id,
            observed_at=observed_at,
            source=source,
            account_id=account,
            context_id=context_id,
            asset_id=aid,
            sku_id=sku.sku_id if sku else None,
            full_name=sku.full_name if sku else name,
            dict_key=sku.dict_key if sku else None,
            paint_wear=wear_val,
            tradable=not bool(restriction),
            tradable_after=restriction or None,
            acquired_cost=cost_val,
            source_verified=(sku is not None),
        )
        try:
            repo.record_inventory_snapshot([asset], dd, reference_time=observed_at)
            imported += 1
        except DuplicateAssetInSnapshotError:
            skipped_dup += 1

    return {"imported": imported, "skipped_duplicate": skipped_dup, "total_in_file": len(raw_items)}


class ForgeWebContext:
    """进程级共享字典、filters.json 路径与 SQLite WAL 数据库路径。"""

    def __init__(
        self,
        db_path: str | Path = "forge.db",
        filters_path: str | Path = DEFAULT_FILTERS_PATH,
    ) -> None:
        import threading

        self.db_path = str(db_path)
        self.filters_path = Path(filters_path)
        self.dd = DataDictionary.load()
        self._lock = threading.Lock()
        self.cached_candidates: dict[str, RecipeValuation] = {}
        self.has_live_quotes: bool = False
        self._rolling_page: int = 1
        self._qmap_cache: Optional[dict[tuple[str, Platform], PriceQuote]] = None
        self._qmap_cache_ts: float = 0.0

        repo = self.open_repo()
        try:
            if self.db_path != ":memory:":
                repo.conn.execute("PRAGMA journal_mode = WAL;")
            live_cnt = repo.conn.execute(
                "SELECT COUNT(*) FROM item_price_quotes WHERE data_source = 'csqaq_api'"
            ).fetchone()[0]
            if live_cnt > 0:
                self.has_live_quotes = True
                repo.purge_synthetic_quotes()
                repo.purge_demo_inventory_if_real_exists()
                repo.repair_buff_inventory_costs()
                repo.sync_dictionary(self.dd)
            else:
                seed_demo_ColdStart_workspace(repo, self.dd)
        finally:
            repo.close()

    def start_minute_level_daemon(self, interval_seconds: int = 60) -> None:
        """后台分钟级行情守护线程：每分钟自动更新大盘情绪与滚动刷新一页 500 款实盘报价。"""
        import threading
        import time

        from cs2_tradeup.adapters.csqaq import CsqaqClientConfig, sync_bulk_quotes_via_rank_list
        from cs2_tradeup.valuation.market_sentiment import fetch_and_store_market_sentiment

        cfg = CsqaqClientConfig.from_env(offline_mode=False)
        if not cfg.api_token:
            return

        def _worker() -> None:
            while True:
                time.sleep(interval_seconds)
                repo = self.open_repo()
                try:
                    fetch_and_store_market_sentiment(repo)
                    p = self._rolling_page
                    res = sync_bulk_quotes_via_rank_list(
                        self.dd, repo, start_page=p, max_pages=p, page_size=500
                    )
                    if res.get("skus_updated", 0) > 0:
                        self.has_live_quotes = True
                        self.invalidate_quotes_cache()
                        self._rolling_page = (p % 35) + 1
                    else:
                        self._rolling_page = 1
                except Exception:
                    pass
                finally:
                    repo.close()

        t = threading.Thread(target=_worker, name="csqaq-minute-daemon", daemon=True)
        t.start()

    def get_live_quotes_map(
        self, repo: TradeUpRepository, ttl_seconds: float = 20.0
    ) -> dict[tuple[str, Platform], PriceQuote]:
        """缓存全量最新四平台报价快照（避免补满空槽/工作台每次重扫 30,000+ 行 SQLite）。"""
        import time

        from cs2_tradeup.valuation.candidate_search import load_quotes_map_from_repo

        now_m = time.monotonic()
        with self._lock:
            if self._qmap_cache is not None and (now_m - self._qmap_cache_ts) < ttl_seconds:
                return self._qmap_cache
        fresh = load_quotes_map_from_repo(repo, as_of=None)
        with self._lock:
            self._qmap_cache = fresh
            self._qmap_cache_ts = time.monotonic()
            return fresh

    def invalidate_quotes_cache(self) -> None:
        with self._lock:
            self._qmap_cache = None
            self._qmap_cache_ts = 0.0

    def open_repo(self) -> TradeUpRepository:
        repo = TradeUpRepository(self.db_path)
        if self.db_path != ":memory:":
            repo.conn.execute("PRAGMA busy_timeout = 5000;")
        return repo


def _make_handler(ctx: ForgeWebContext):
    class ForgeRequestHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, data: Any, status: int = 200) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> Any:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0:
                return {}
            body = self.rfile.read(length).decode("utf-8")
            return json.loads(body) if body.strip() else {}

        def _serve_static(self, rel_path: str) -> None:
            clean = rel_path.lstrip("/") or "index.html"
            target = (STATIC_DIR / clean).resolve()
            if not str(target).startswith(str(STATIC_DIR.resolve())) or not target.is_file():
                self.send_error(HTTPStatus.NOT_FOUND, "Not Found")
                return
            mime, _ = mimetypes.guess_type(str(target))
            ctype = mime or "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
                ctype += "; charset=utf-8"
            data = target.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            try:
                if not path.startswith("/api/"):
                    self._serve_static(path)
                    return

                if path in ("/api/state", "/api/overview"):
                    repo = ctx.open_repo()
                    try:
                        conf = load_filters(ctx.filters_path)
                        inv = repo.list_snapshot_inventory(
                            DEMO_SNAPSHOT_ID, ctx.dd, DEMO_REFERENCE_TIME
                        )
                        active_orders = repo.conn.execute(
                            "SELECT frozen_cash_topup, status FROM purchase_orders WHERE status IN ('pending', 'active')"
                        ).fetchall()
                        in_transit = Decimal("0")
                        for r in active_orders:
                            v = r["frozen_cash_topup"]
                            if v and v != "PENDING":
                                in_transit += Decimal(v)
                        order_total = repo.conn.execute(
                            "SELECT COUNT(*) FROM purchase_orders"
                        ).fetchone()[0]
                        quote_cnt = repo.conn.execute(
                            "SELECT COUNT(DISTINCT sku_id) FROM item_price_quotes WHERE lowest_ask IS NOT NULL"
                        ).fetchone()[0]
                        self._send_json(
                            {
                                "today": date.today().isoformat(),
                                "in_transit": f"{in_transit:.2f}",
                                "filters": conf,
                                "filters_path": str(ctx.filters_path),
                                "db_path": ctx.db_path,
                                "fingerprint": ctx.dd.fingerprint,
                                "counts": {
                                    "skus": len(ctx.dd.skus_by_id),
                                    "priced_skus": quote_cnt,
                                    "orders": order_total,
                                    "inventory_total": len(inv),
                                    "inventory_eligible": sum(1 for r in inv if r.eligible),
                                },
                            }
                        )
                    finally:
                        repo.close()
                    return

                if path == "/api/candidates":
                    repo = ctx.open_repo()
                    try:
                        from cs2_tradeup.valuation.candidate_search import persist_valuation_as_candidate

                        conf = load_filters(ctx.filters_path)
                        use_live = ctx.has_live_quotes
                        ref_ts = (
                            datetime.now(timezone.utc).isoformat()
                            if use_live
                            else DEMO_REFERENCE_TIME
                        )
                        snap = filters_to_snapshot(conf, ref_ts)
                        hits = search_candidate_recipes(
                            ctx.dd,
                            repo,
                            snap,
                            snapshot_id=DEMO_SNAPSHOT_ID,
                            include_over_budget=True,
                            include_unpriced=not use_live,
                            persist_results=not use_live,
                            use_latest_quotes=use_live,
                        )
                        filtered_hits = [
                            h for h in hits if _passes_extra_filters(h.valuation, conf)
                        ][: int(conf.get("page_size") or 20)]
                        if use_live:
                            for h in filtered_hits:
                                persist_valuation_as_candidate(
                                    repo,
                                    ctx.dd,
                                    snap,
                                    h.valuation,
                                    h.search_id,
                                    h.recipe_version_id,
                                    h.candidate_id,
                                )
                        with ctx._lock:
                            for h in filtered_hits:
                                ctx.cached_candidates[h.recipe_version_id] = h.valuation
                        rows = [
                            _serialize_candidate_row(
                                h.valuation,
                                h.recipe_version_id,
                                [r.asset.asset_id for r in h.used_inventory_assets],
                            )
                            for h in filtered_hits
                        ]
                        self._send_json({"candidates": rows})
                    finally:
                        repo.close()
                    return

                if path == "/api/orders":
                    repo = ctx.open_repo()
                    try:
                        order_rows = repo.conn.execute(
                            """
                            SELECT po.*, cr.input_rarity, cr.contract_type, cr.cooldown_unlock_at
                            FROM purchase_orders po
                            LEFT JOIN candidate_recipes cr ON cr.recipe_version_id = po.recipe_version_id
                            ORDER BY CASE po.status WHEN 'pending' THEN 0 WHEN 'active' THEN 1 ELSE 2 END,
                                     po.adopted_at DESC
                            """
                        ).fetchall()
                        inv = repo.list_snapshot_inventory(
                            DEMO_SNAPSHOT_ID, ctx.dd, DEMO_REFERENCE_TIME
                        )
                        bound_map = repo.get_active_asset_order_details()

                        orders_out = []
                        for r in order_rows:
                            rvid = r["recipe_version_id"]
                            oid = r["order_id"]
                            frozen = repo.get_frozen_recipe_snapshot(rvid)
                            cand = frozen["candidate"]
                            reqs = frozen["requirements"]
                            outs = frozen["outcomes"]

                            # 配对串、倍率与头号概率从冻结产物还原
                            src_cnts: dict[str, int] = {}
                            for rq in reqs:
                                src_cnts[rq["collection"]] = src_cnts.get(rq["collection"], 0) + int(rq["required_count"])
                            pairing = "+".join(str(v) for v in sorted(src_cnts.values()))

                            tc = Decimal(cand["total_cost"]) if cand["total_cost"] != "PENDING" else None
                            max_mult = None
                            head_pct = Decimal("0")
                            all_priced = bool(cand["complete_pricing"])
                            if all_priced and tc and tc > 0:
                                nets = [Decimal(o["net_payout"]) for o in outs if o["net_payout"] is not None]
                                if nets:
                                    max_mult = max(nets) / tc
                                for o in outs:
                                    if o["net_payout"] is not None:
                                        np_val = Decimal(o["net_payout"])
                                        if np_val >= tc * 2 or (np_val - tc) >= Decimal("5"):
                                            head_pct += Decimal(o["probability_pct"])

                            # 收集此采购单已绑定的实物与可勾选匹配实物（保留原始全精度 BUFF 磨损）
                            bound_assets = [
                                {
                                    "asset_id": a.asset.asset_id,
                                    "dict_key": a.paint_entry.dict_key if a.paint_entry else a.asset.dict_key,
                                    "name": a.asset.full_name,
                                    "wear": _fmt_full_wear(a.asset.paint_wear),
                                    "raw_wear": a.asset.paint_wear,
                                    "cost": f"{a.asset.acquired_cost:.2f}" if a.asset.acquired_cost is not None else None,
                                }
                                for a in inv
                                if bound_map.get(a.asset.asset_id, {}).get("order_id") == oid
                            ]

                            mat_rows = []
                            exact_slots = []
                            slot_idx = 1
                            for rq in reqs:
                                sku = ctx.dd.skus_by_id.get(rq["sku_id"]) if rq["sku_id"] else None
                                matching_avail = [
                                    {
                                        "asset_id": a.asset.asset_id,
                                        "name": a.asset.full_name,
                                        "wear": _fmt_full_wear(a.asset.paint_wear),
                                        "cost": f"{a.asset.acquired_cost:.2f}" if a.asset.acquired_cost is not None else None,
                                    }
                                    for a in inv
                                    if a.eligible
                                    and (a.paint_entry and a.paint_entry.dict_key == rq["dict_key"])
                                ]
                                bound_for_line = [
                                    b for b in bound_assets if b["dict_key"] == rq["dict_key"]
                                ]
                                candidates_merged = [
                                    {**b, "checked": True} for b in bound_for_line
                                ] + [
                                    {**m, "checked": False} for m in matching_avail
                                ]
                                req_cnt = int(rq["required_count"])
                                target_w_txt = (
                                    f"{float(rq['max_wear_limit']):.3f}"
                                    if rq["max_wear_limit"]
                                    else "—"
                                )
                                for k_i in range(req_cnt):
                                    b_item = bound_for_line[k_i] if k_i < len(bound_for_line) else None
                                    exact_slots.append(
                                        {
                                            "slot_no": slot_idx,
                                            "dict_key": rq["dict_key"],
                                            "sku_id": rq["sku_id"] or "",
                                            "name": sku.full_name if sku else rq["dict_key"],
                                            "target_wear": target_w_txt,
                                            "bound_asset_id": b_item["asset_id"] if b_item else None,
                                            "exact_wear": b_item["wear"] if b_item else None,
                                            "actual_cost": b_item["cost"] if b_item else rq["reference_unit_price"],
                                            "available_assets": matching_avail,
                                        }
                                    )
                                    slot_idx += 1

                                mat_rows.append(
                                    {
                                        "req_line_no": rq["req_line_no"],
                                        "csqaq_goods": sku.platform_ids[Platform.CSQAQ] if sku else "",
                                        "sku_id": rq["sku_id"] or "",
                                        "dict_key": rq["dict_key"],
                                        "name": sku.full_name if sku else rq["dict_key"],
                                        "wear": target_w_txt,
                                        "count": req_cnt,
                                        "quote_price": rq["reference_unit_price"],
                                        "bound_assets": bound_for_line,
                                        "available_assets": matching_avail,
                                        "candidates": candidates_merged,
                                    }
                                )

                            # 若 10 件（或 5 件）实物已全部绑定精确磨损，按真实精确磨损重算产物最终磨损！
                            total_req_slots = len(exact_slots)
                            live_outcome_wear_by_key: dict[str, str] = {}
                            if total_req_slots in (5, 10) and len(bound_assets) == total_req_slots and all(b["raw_wear"] is not None for b in bound_assets):
                                live_slots = [
                                    MaterialSlot(dict_key=str(b["dict_key"]), wear=b["raw_wear"])
                                    for b in bound_assets
                                ]
                                live_ev = evaluate_tradeup_contract(live_slots, ctx.dd)
                                if live_ev.valid:
                                    for lo_out in live_ev.outcomes:
                                        if lo_out.predicted_wear is not None:
                                            live_outcome_wear_by_key[lo_out.spec.dict_key] = _fmt_full_wear(lo_out.predicted_wear)

                            out_rows = []
                            for o in outs:
                                sku = ctx.dd.skus_by_id.get(o["sku_id"]) if o["sku_id"] else None
                                above = (
                                    tc is not None
                                    and o["net_payout"] is not None
                                    and Decimal(o["net_payout"]) >= tc
                                )
                                rec_plat = repo.recommend_selling_platform(o["sku_id"])
                                exact_pred = live_outcome_wear_by_key.get(o["outcome_key"])
                                out_rows.append(
                                    {
                                        "csqaq_goods": sku.platform_ids[Platform.CSQAQ] if sku else "",
                                        "sku_id": o["sku_id"] or "",
                                        "name": o["display_name"],
                                        "wear": exact_pred or (_fmt_full_wear(o["predicted_wear"]) if o["predicted_wear"] else "—"),
                                        "is_live_exact": exact_pred is not None,
                                        "probability_pct": f"{Decimal(o['probability_pct']):.2f}%",
                                        "quote_price": o["reference_ask_price"],
                                        "net_payout": o["net_payout"],
                                        "above_cost": above,
                                        "is_priced": bool(o["is_priced"]),
                                        "rec_platform": rec_plat["platform"],
                                        "rec_summary": rec_plat["summary"],
                                    }
                                )

                            # 规范化展示配方版本号为 YYMMDD-HHMM-xxxx
                            disp_ts = (
                                rvid
                                if (len(rvid) == 16 and rvid[6] == "-" and rvid[11] == "-")
                                else _fmt_ts_code(r["adopted_at"], rvid[-4:])
                            )

                            orders_out.append(
                                {
                                    "order_id": oid,
                                    "recipe_version_id": rvid,
                                    "recipe_ts": disp_ts,
                                    "rarity": r["input_rarity"] or "—",
                                    "pairing": pairing,
                                    "cost": cand["total_cost"] if cand["total_cost"] != "PENDING" else None,
                                    "multiple": f"{max_mult:.2f}×" if max_mult is not None else None,
                                    "breakeven": f"{Decimal(cand['breakeven_prob']):.1f}%"
                                    if cand["breakeven_prob"] is not None
                                    else None,
                                    "head": f"{head_pct:.1f}%" if all_priced else None,
                                    "roi": f"{Decimal(cand['roi']) * 100:.2f}%"
                                    if cand["roi"] is not None
                                    else None,
                                    "status": r["status"],
                                    "adopted_at": r["adopted_at"],
                                    "cooldown_unlock_at": r["cooldown_unlock_at"],
                                    "actual_paid_total": r["actual_paid_total"],
                                    "actual_outcome_sku_id": r["actual_outcome_sku_id"],
                                    "actual_net_proceeds": r["actual_net_proceeds"],
                                    "settled_at": r["settled_at"],
                                    "bound_count": len(bound_assets),
                                    "total_required_slots": total_req_slots,
                                    "exact_slots": exact_slots,
                                    "materials": mat_rows,
                                    "outcomes": out_rows,
                                }
                            )
                        self._send_json({"orders": orders_out})
                    finally:
                        repo.close()
                    return

                if path == "/api/inventory":
                    acc_filter = (qs.get("account", [""])[0]).strip()
                    repo = ctx.open_repo()
                    try:
                        now_utc = datetime.now(timezone.utc).isoformat()
                        inv = repo.list_snapshot_inventory(
                            DEMO_SNAPSHOT_ID, ctx.dd, now_utc
                        )
                        bound_map = repo.get_active_asset_order_details()
                        accounts = sorted({r.asset.account_id for r in inv})
                        items = []
                        for r in inv:
                            a = r.asset
                            if acc_filter and a.account_id != acc_filter:
                                continue
                            b = bound_map.get(a.asset_id)
                            # 严格真实状态映射（绝不把不可交易 / 非汰换 / 待核物品误报为「可交易」）
                            if r.code == EligibilityCode.COOLDOWN_LOCKED:
                                status_zh = "保护期中"
                                raw_cd = a.tradable_after or ""
                                try:
                                    dt_cd = datetime.fromisoformat(raw_cd.replace("Z", "+00:00"))
                                    limit_txt = dt_cd.astimezone(timezone(timedelta(hours=8))).strftime("%y-%m-%d %H:%M")
                                except Exception:
                                    limit_txt = raw_cd[:16].replace("T", " ") or "冷却中"
                            elif r.code == EligibilityCode.NOT_TRADABLE or a.tradable is False:
                                status_zh = "不可交易"
                                limit_txt = "永久/受限"
                            elif b or r.code == EligibilityCode.CLAIMED_BY_ORDER:
                                status_zh = "已绑定采购单"
                                limit_txt = "—"
                            elif r.code == EligibilityCode.PENDING_VERIFY:
                                status_zh = "非汰换/待核"
                                limit_txt = "—"
                            elif r.code in (
                                EligibilityCode.VANILLA_NO_PAINT,
                                EligibilityCode.CONTRABAND_EXCLUDED,
                                EligibilityCode.SPECIAL_SOURCE_EXCLUDED,
                                EligibilityCode.MAX_TIER_ENDPOINT,
                                EligibilityCode.SOUVENIR_COVERT_NO_5IN1,
                                EligibilityCode.NO_HIGHER_TIER_POOL,
                            ):
                                status_zh = "不可入炉"
                                limit_txt = "—"
                            else:
                                status_zh = "可交易"
                                limit_txt = "—"
                            items.append(
                                {
                                    "account_id": a.account_id,
                                    "source": a.source,
                                    "asset_id": a.asset_id,
                                    "sku_id": r.resolved_sku.sku_id if r.resolved_sku else (a.sku_id or ""),
                                    "csqaq_goods": r.resolved_sku.platform_ids[Platform.CSQAQ]
                                    if r.resolved_sku
                                    else "",
                                    "name": a.full_name,
                                    "wear": _fmt_full_wear(a.paint_wear),
                                    "acquired_cost": f"{a.acquired_cost:.2f}"
                                    if a.acquired_cost is not None
                                    else None,
                                    "observed_at": a.observed_at[:16].replace("T", " "),
                                    "order_id": b["order_id"] if b else None,
                                    "recipe_version_id": b["recipe_version_id"] if b else None,
                                    "status_zh": status_zh,
                                    "limit": limit_txt,
                                    "eligible": r.eligible,
                                    "code": r.code.value,
                                    "reason": r.reason,
                                    "dict_key": r.resolved_sku.dict_key if r.resolved_sku else (a.dict_key or ""),
                                    "rarity": r.paint_entry.rarity.value if r.paint_entry else "",
                                    "collection": r.collection or (r.paint_entry.collection if r.paint_entry else ""),
                                    "exterior": r.resolved_sku.exterior.value if (r.resolved_sku and r.resolved_sku.exterior) else "",
                                }
                            )
                        self._send_json({"accounts": accounts, "items": items})
                    finally:
                        repo.close()
                    return

                if path == "/api/catalog/item":
                    key = (qs.get("key", [""])[0]).strip()
                    repo = ctx.open_repo()
                    try:
                        sku = (
                            ctx.dd.skus_by_id.get(key)
                            or ctx.dd.lookup_sku_by_platform_id(Platform.CSQAQ, key)
                            or ctx.dd.lookup_sku_by_platform_id(Platform.BUFF, key)
                            or ctx.dd.lookup_sku_by_full_name(key)
                            or ctx.dd.skus_by_hash_name.get(key)
                        )
                        if sku is None:
                            self._send_json({"error": f"未在饰品数据表中找到: {key}"}, status=404)
                            return
                        self._send_json(_serialize_sku_card(sku, ctx.dd, repo))
                    finally:
                        repo.close()
                    return

                if path in ("/api/planner/overview", "/api/planner/recipe-analysis"):
                    rvid = (qs.get("recipe_version_id", [""])[0]).strip()
                    repo = ctx.open_repo()
                    try:
                        self._send_json(_build_real_recipe_analysis(ctx=ctx, repo=repo, recipe_version_id=rvid))
                    finally:
                        repo.close()
                    return

                if path == "/api/planner/search-options":
                    repo = ctx.open_repo()
                    try:
                        now_iso = datetime.now(timezone.utc).isoformat()
                        inv_res = repo.list_snapshot_inventory(DEMO_SNAPSHOT_ID, ctx.dd, now_iso)
                        inv_opts = [
                            {
                                "asset_id": r.asset.asset_id,
                                "name": r.asset.full_name,
                                "dict_key": r.paint_entry.dict_key if r.paint_entry else "",
                                "rarity": r.paint_entry.rarity.value if r.paint_entry else "",
                                "wear": _fmt_full_wear(r.asset.paint_wear),
                                "cost": f"{r.asset.acquired_cost:.2f}" if r.asset.acquired_cost is not None else "",
                            }
                            for r in inv_res
                            if r.eligible and r.paint_entry is not None
                        ]
                        # 从实盘表取出热门高阶可反向推导目标（保密/隐秘普通款，按最低价降序）
                        hot_targets = []
                        seen_dk: set[str] = set()
                        rows_q = repo.conn.execute(
                            "SELECT sku_id, best_buy_price, best_buy_platform FROM cross_platform_best_prices WHERE best_buy_price IS NOT NULL ORDER BY CAST(best_buy_price AS REAL) DESC LIMIT 400"
                        ).fetchall()
                        for rq in rows_q:
                            sku = ctx.dd.skus_by_id.get(rq["sku_id"])
                            if sku is None or sku.is_vanilla or sku.dict_key in seen_dk:
                                continue
                            pe = ctx.dd.get_paint_entry(sku.dict_key)
                            if pe is None or pe.category != Category.NORMAL or not pe.collection:
                                continue
                            if pe.rarity not in (Rarity.COVERT, Rarity.CLASSIFIED, Rarity.RESTRICTED):
                                continue
                            seen_dk.add(sku.dict_key)
                            hot_targets.append(
                                {
                                    "dict_key": pe.dict_key,
                                    "label": f"{pe.item_type} | {pe.nickname}",
                                    "rarity": pe.rarity.value,
                                    "collection": pe.collection,
                                    "ref_price": rq["best_buy_price"],
                                    "ref_plat": rq["best_buy_platform"],
                                }
                            )
                            if len(hot_targets) >= 35:
                                break
                        self._send_json({"inventory_assets": inv_opts, "hot_targets": hot_targets})
                    finally:
                        repo.close()
                    return

                if path == "/api/catalog/search":
                    q = (qs.get("q", [""])[0]).strip().casefold()
                    hits = []
                    if q:
                        for pe in ctx.dd.painted_by_key.values():
                            if pe.category != Category.NORMAL:
                                continue
                            disp = f"{pe.item_type} | {pe.nickname}"
                            if q in disp.casefold() or q in pe.collection.casefold():
                                hits.append(
                                    {
                                        "dict_key": pe.dict_key,
                                        "label": disp,
                                        "rarity": pe.rarity.value,
                                        "collection": pe.collection,
                                    }
                                )
                                if len(hits) >= 25:
                                    break
                    self._send_json({"items": hits})
                    return

                if path == "/api/planner/recipe-tree":
                    rvid = (qs.get("recipe_version_id", [""])[0]).strip()
                    wear_shift_s = (qs.get("wear_override", [""])[0]).strip()
                    skip_price_s = (qs.get("skip_buy_price", [""])[0]).strip()
                    repo = ctx.open_repo()
                    try:
                        self._send_json(
                            _build_linked_recipe_tree(
                                ctx=ctx,
                                repo=repo,
                                recipe_version_id=rvid,
                                wear_override=Decimal(wear_shift_s) if wear_shift_s else None,
                                skip_buy_price=Decimal(skip_price_s) if skip_price_s else None,
                            )
                        )
                    finally:
                        repo.close()
                    return

                if path == "/api/sentiment":
                    repo = ctx.open_repo()
                    try:
                        latest = repo.get_latest_market_sentiment()
                        counts = repo.get_platform_quote_table_counts()
                        self._send_json({"sentiment": latest, "platform_counts": counts})
                    finally:
                        repo.close()
                    return

                if path == "/api/quotes/platforms":
                    tier = (qs.get("tier", [""])[0]).strip() or None
                    repo = ctx.open_repo()
                    try:
                        counts = repo.get_platform_quote_table_counts()
                        rows = repo.list_cross_platform_best_prices(hot_tier=tier, limit=80)
                        for r in rows:
                            sku = ctx.dd.skus_by_id.get(r["sku_id"])
                            r["full_name"] = sku.full_name if sku else r["sku_id"]
                        self._send_json({"counts": counts, "rows": rows})
                    finally:
                        repo.close()
                    return

                if path == "/api/collections":
                    self._send_json({"collections": ctx.dd.list_collection_summaries()})
                    return

                if path == "/api/planner/radial-map":
                    ext_pref = (qs.get("exterior", [""])[0]).strip()
                    repo = ctx.open_repo()
                    try:
                        self._send_json(
                            _build_global_radial_map(
                                ctx=ctx,
                                repo=repo,
                                exterior_pref=ext_pref,
                            )
                        )
                    finally:
                        repo.close()
                    return

                if path == "/api/planner/collection-tree":
                    colls_s = (qs.get("collections", ["2021 殒命大厦收藏品"])[0]).strip()
                    colls = [x.strip() for x in colls_s.split("|") if x.strip()]
                    ext_pref = (qs.get("exterior", [""])[0]).strip()
                    repo = ctx.open_repo()
                    try:
                        self._send_json(
                            _build_collection_multitier_tree(
                                ctx=ctx,
                                repo=repo,
                                collections=colls,
                                pruned_keys=set(),
                                custom_slots={},
                                exterior_pref=ext_pref,
                            )
                        )
                    finally:
                        repo.close()
                    return

                if path == "/api/inventory/whale":
                    wid = (qs.get("whale_id", [""])[0]).strip() or None
                    repo = ctx.open_repo()
                    try:
                        self._send_json(repo.list_whale_inventory(whale_id=wid))
                    finally:
                        repo.close()
                    return

                if path == "/api/orders/execution":
                    oid = (qs.get("order_id", [""])[0]).strip()
                    if not oid:
                        self._send_json({"ok": False, "error": "缺少 order_id"}, status=400)
                        return
                    repo = ctx.open_repo()
                    try:
                        locked = repo.list_locked_listings(oid)
                        exec_state = repo.get_order_execution_state(oid) or {"order_id": oid, "stage": "FROZEN"}
                        # 同步附上动态推荐出售平台（若已记录产出 SKU）
                        sell_rec = None
                        if exec_state.get("actual_outcome_sku_id"):
                            sell_rec = repo.recommend_selling_platform(str(exec_state["actual_outcome_sku_id"]))
                        self._send_json({
                            "ok": True,
                            "order_id": oid,
                            "execution": exec_state,
                            "locked_listings": locked,
                            "sell_recommendation": sell_rec,
                        })
                    finally:
                        repo.close()
                    return

                if path == "/api/intel/unlock-calendar":
                    from cs2_tradeup.valuation.whale_intel import build_unlock_calendar

                    repo = ctx.open_repo()
                    try:
                        days = int((qs.get("days", ["8"])[0]) or 8)
                        self._send_json(build_unlock_calendar(repo, days=max(3, min(14, days))))
                    finally:
                        repo.close()
                    return

                if path == "/api/intel/trace-float":
                    from cs2_tradeup.valuation.whale_intel import trace_exact_float_provenance

                    prefix = (qs.get("wear", [""])[0]).strip()
                    seed_raw = (qs.get("seed", [""])[0]).strip()
                    seed_val = int(seed_raw) if seed_raw.isdigit() else None
                    repo = ctx.open_repo()
                    try:
                        res = trace_exact_float_provenance(repo, wear_prefix=prefix, paint_seed=seed_val)
                        self._send_json(res, status=200 if res.get("ok") else 400)
                    finally:
                        repo.close()
                    return

                if path == "/api/home/overview":
                    repo = ctx.open_repo()
                    try:
                        now_utc = datetime.now(timezone.utc).isoformat()
                        counts = {
                            "skus": len(ctx.dd.skus_by_id),
                            "priced_skus": repo.conn.execute(
                                "SELECT COUNT(DISTINCT sku_id) FROM cross_platform_best_prices WHERE best_buy_price IS NOT NULL"
                            ).fetchone()[0],
                            "orders": repo.conn.execute(
                                "SELECT COUNT(*) FROM purchase_orders WHERE status IN ('pending', 'active')"
                            ).fetchone()[0],
                        }
                        inv = repo.list_snapshot_inventory(DEMO_SNAPSHOT_ID, ctx.dd, now_utc)
                        inv_val = Decimal("0")
                        trad_cnt = 0
                        cd_cnt = 0
                        non_cnt = 0
                        for r in inv:
                            if r.asset.acquired_cost:
                                inv_val += r.asset.acquired_cost
                            if r.code == EligibilityCode.ELIGIBLE:
                                trad_cnt += 1
                            elif r.code == EligibilityCode.COOLDOWN_LOCKED:
                                cd_cnt += 1
                            else:
                                non_cnt += 1
                        sent = repo.get_latest_market_sentiment()
                        plat_counts = repo.get_platform_quote_table_counts()
                        orders_n = int(counts.get("orders") or 0)
                        self._send_json({
                            "ok": True,
                            "counts": counts,
                            "platform_counts": plat_counts,
                            "inventory": {
                                "total": len(inv),
                                "eligible": trad_cnt,
                                "cooldown": cd_cnt,
                                "other": non_cnt,
                                "est_value": f"{inv_val:.2f}",
                            },
                            "orders_count": orders_n,
                            "sentiment": sent,
                            "unlock_next_7d": repo.conn.execute(
                                "SELECT COUNT(*) FROM inventory_items WHERE tradable_after IS NOT NULL AND tradable_after != ''"
                            ).fetchone()[0],
                        })
                    finally:
                        repo.close()
                    return

                if path == "/api/workbench/materials":
                    rar_s = (qs.get("rarity", [""])[0]).strip()
                    coll_s = (qs.get("collection", [""])[0]).strip()
                    q_s = (qs.get("q", [""])[0]).strip().casefold()
                    ext_s = (qs.get("exterior", [""])[0]).strip()
                    limit_n = max(1, min(120, int((qs.get("limit", ["60"])[0]) or 60)))
                    repo = ctx.open_repo()
                    try:
                        qmap = ctx.get_live_quotes_map(repo)
                        ext_order = (
                            [Exterior(ext_s)]
                            if ext_s in {e.value for e in Exterior}
                            else [Exterior.FIELD_TESTED, Exterior.MINIMAL_WEAR, Exterior.FACTORY_NEW, Exterior.WELL_WORN, Exterior.BATTLE_SCARRED]
                        )
                        rows = []
                        for pe in ctx.dd.painted_by_key.values():
                            if pe.category != Category.NORMAL or not pe.collection:
                                continue
                            if pe.rarity == Rarity.EXTRAORDINARY:
                                continue
                            if rar_s and pe.rarity.value != rar_s:
                                continue
                            if coll_s and pe.collection != coll_s:
                                continue
                            disp = f"{pe.item_type} | {pe.nickname}"
                            if q_s and q_s not in disp.casefold() and q_s not in pe.collection.casefold():
                                continue
                            best_price: Optional[Decimal] = None
                            best_plat = ""
                            best_sku = ""
                            best_ext = ""
                            for ex in ext_order:
                                sku = ctx.dd.lookup_sku(pe.dict_key, ex)
                                if not sku:
                                    continue
                                cands = []
                                for plat in (Platform.BUFF, Platform.UU, Platform.C5, Platform.ECO):
                                    q = qmap.get((sku.sku_id, plat))
                                    if q and q.lowest_ask and q.lowest_ask > 0:
                                        cands.append((q.lowest_ask, plat.value, sku.sku_id, ex.value))
                                if cands:
                                    cands.sort(key=lambda x: x[0])
                                    best_price, best_plat, best_sku, best_ext = cands[0]
                                    break
                            specs_nxt, _ = ctx.dd.get_next_tier_outcomes(pe.collection, pe.rarity, pe.category)
                            eligible = bool(specs_nxt) and pe.collection not in ("限定物品", "猎杀者（违禁绝版）")
                            in_reason = "" if eligible else ("限定/违禁来源无汰换池" if pe.collection in ("限定物品", "猎杀者（违禁绝版）") else "无高一级产物池")
                            rows.append({
                                "dict_key": pe.dict_key,
                                "name": disp,
                                "rarity": pe.rarity.value,
                                "collection": pe.collection,
                                "min_float": str(pe.canonical_min_float),
                                "max_float": str(pe.canonical_max_float),
                                "sku_id": best_sku,
                                "exterior": best_ext,
                                "price": f"{best_price:.2f}" if best_price is not None else None,
                                "platform": best_plat,
                                "eligible": eligible,
                                "ineligible_reason": in_reason,
                            })
                        rows.sort(key=lambda x: (not x["eligible"], x["price"] is None, Decimal(x["price"]) if x["price"] else Decimal("999999"), x["name"]))
                        self._send_json({"ok": True, "materials": rows[:limit_n]})
                    finally:
                        repo.close()
                    return

                self._send_json({"error": f"未知接口: {path}"}, status=404)
            except Exception as exc:
                self._send_json({"error": str(exc), "trace": traceback.format_exc()}, status=500)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            try:
                payload = self._read_json_body()

                if path == "/api/filters":
                    cur = load_filters(ctx.filters_path)
                    if isinstance(payload, dict):
                        for k, v in payload.items():
                            if k in cur:
                                cur[k] = v
                    saved = save_filters(cur, ctx.filters_path)
                    self._send_json({"ok": True, "filters": saved})
                    return

                if path == "/api/orders/adopt":
                    repo = ctx.open_repo()
                    try:
                        from cs2_tradeup.valuation.candidate_search import persist_valuation_as_candidate

                        rvid = str(payload["recipe_version_id"])
                        exists = repo.conn.execute(
                            "SELECT 1 FROM candidate_recipes WHERE recipe_version_id = ?",
                            (rvid,),
                        ).fetchone()
                        if exists is None:
                            with ctx._lock:
                                cached_val = ctx.cached_candidates.get(rvid)
                            if cached_val is not None:
                                conf = load_filters(ctx.filters_path)
                                snap = filters_to_snapshot(conf, datetime.now(timezone.utc).isoformat())
                                persist_valuation_as_candidate(
                                    repo, ctx.dd, snap, cached_val, recipe_version_id=rvid
                                )
                        oid = f"BUY-{uuid.uuid4().hex[:6].upper()}"
                        now_iso = datetime.now(timezone.utc).isoformat()
                        repo.adopt_recipe_as_purchase_order(
                            order_id=oid,
                            recipe_version_id=rvid,
                            adopted_at=now_iso,
                            claimed_assets=[],
                            review_notes="待购买/对单",
                        )
                        repo.conn.execute(
                            "UPDATE purchase_orders SET status = 'pending' WHERE order_id = ?",
                            (oid,),
                        )
                        repo.conn.commit()
                        self._send_json({"ok": True, "order_id": oid})
                    finally:
                        repo.close()
                    return

                if path == "/api/orders/batch-delete":
                    repo = ctx.open_repo()
                    try:
                        ids = payload.get("order_ids") if isinstance(payload.get("order_ids"), list) else []
                        deleted = repo.batch_delete_purchase_orders([str(x) for x in ids])
                        self._send_json({"ok": True, "deleted": deleted})
                    finally:
                        repo.close()
                    return

                if path == "/api/orders/auto-bind":
                    repo = ctx.open_repo()
                    try:
                        oid = str(payload["order_id"])
                        row = repo.conn.execute(
                            "SELECT recipe_version_id FROM purchase_orders WHERE order_id = ?",
                            (oid,),
                        ).fetchone()
                        if row is None:
                            self._send_json({"ok": False, "error": "未找到该采购单"}, status=404)
                            return
                        frozen = repo.get_frozen_recipe_snapshot(row["recipe_version_id"])
                        inv = repo.list_snapshot_inventory(DEMO_SNAPSHOT_ID, ctx.dd, DEMO_REFERENCE_TIME)
                        bound_map = repo.get_active_asset_order_details()
                        bound_now = 0
                        for rq in frozen["requirements"]:
                            dk = rq["dict_key"]
                            need = int(rq["required_count"])
                            already = sum(
                                1
                                for a in inv
                                if bound_map.get(a.asset.asset_id, {}).get("order_id") == oid
                                and (a.paint_entry and a.paint_entry.dict_key == dk)
                            )
                            avail = sorted(
                                [
                                    a.asset
                                    for a in inv
                                    if a.eligible
                                    and a.asset.asset_id not in bound_map
                                    and (a.paint_entry and a.paint_entry.dict_key == dk)
                                ],
                                key=lambda x: x.paint_wear if x.paint_wear is not None else 1.0,
                            )
                            for asset in avail[: max(0, need - already)]:
                                repo.bind_asset_to_order(oid, asset)
                                bound_map[asset.asset_id] = {"order_id": oid, "recipe_version_id": row["recipe_version_id"]}
                                bound_now += 1
                        self._send_json({"ok": True, "bound_added": bound_now})
                    finally:
                        repo.close()
                    return

                if path == "/api/inventory/update-cost":
                    repo = ctx.open_repo()
                    try:
                        aid = str(payload["asset_id"]).strip()
                        acc = str(payload.get("account_id") or "").strip() or None
                        cost_raw = str(payload.get("cost") or "").strip()
                        cost_dec = Decimal(cost_raw) if cost_raw else None
                        updated = repo.update_inventory_item_cost(aid, cost_dec, account_id=acc)
                        self._send_json({"ok": True, "updated": updated, "cost": f"{cost_dec:.2f}" if cost_dec is not None else None})
                    finally:
                        repo.close()
                    return

                if path == "/api/orders/confirm":
                    repo = ctx.open_repo()
                    try:
                        oid = str(payload["order_id"])
                        repo.conn.execute(
                            "UPDATE purchase_orders SET status = 'active' WHERE order_id = ? AND status = 'pending'",
                            (oid,),
                        )
                        repo.conn.commit()
                        self._send_json({"ok": True, "order_id": oid})
                    finally:
                        repo.close()
                    return

                if path == "/api/orders/bind-asset":
                    repo = ctx.open_repo()
                    try:
                        oid = str(payload["order_id"])
                        aid = str(payload["asset_id"])
                        inv = repo.list_snapshot_inventory(
                            DEMO_SNAPSHOT_ID, ctx.dd, DEMO_REFERENCE_TIME
                        )
                        match = next((r.asset for r in inv if r.asset.asset_id == aid), None)
                        if match is None:
                            self._send_json({"ok": False, "error": "未找到对应库存单件"}, status=404)
                            return
                        repo.bind_asset_to_order(oid, match)
                        self._send_json({"ok": True})
                    except AssetAlreadyClaimedError as exc:
                        self._send_json({"ok": False, "error": str(exc)}, status=409)
                    finally:
                        repo.close()
                    return

                if path == "/api/orders/unbind-asset":
                    repo = ctx.open_repo()
                    try:
                        repo.unbind_asset_from_order(
                            str(payload["order_id"]), str(payload["asset_id"])
                        )
                        self._send_json({"ok": True})
                    finally:
                        repo.close()
                    return

                if path == "/api/orders/settle":
                    repo = ctx.open_repo()
                    try:
                        oid = str(payload["order_id"])
                        repo.record_purchase_settlement(
                            order_id=oid,
                            actual_paid_total=Decimal(str(payload.get("actual_paid") or "0")),
                            actual_outcome_sku_id=str(payload.get("actual_outcome") or ""),
                            actual_outcome_wear=Decimal(str(payload["actual_wear"]))
                            if payload.get("actual_wear")
                            else None,
                            settled_at=datetime.now(timezone.utc).isoformat(),
                            actual_selling_fee=Decimal(str(payload.get("actual_fee") or "0")),
                            actual_net_proceeds=Decimal(str(payload.get("actual_net") or "0")),
                            release_claims=True,
                        )
                        self._send_json({"ok": True})
                    finally:
                        repo.close()
                    return

                if path == "/api/inventory/import-json":
                    repo = ctx.open_repo()
                    try:
                        res = _import_inventory_json_payload(payload, repo, ctx.dd)
                        self._send_json({"ok": True, **res})
                    finally:
                        repo.close()
                    return

                if path == "/api/inventory/add-item":
                    repo = ctx.open_repo()
                    try:
                        name = str(payload.get("name") or "").strip()
                        sku = (
                            ctx.dd.lookup_sku_by_full_name(name)
                            or ctx.dd.lookup_sku_by_platform_id(Platform.CSQAQ, name)
                            or ctx.dd.lookup_sku_by_platform_id(Platform.BUFF, name)
                        )
                        aid = str(payload.get("asset_id") or f"MANUAL-{uuid.uuid4().hex[:6].upper()}").strip()
                        wear_s = str(payload.get("wear") or "").strip()
                        cost_s = str(payload.get("cost") or "").strip()
                        account = str(payload.get("account_id") or "personal_1").strip()
                        default_cost = (
                            Decimal(cost_s)
                            if cost_s
                            else (repo.get_sku_lowest_market_ask(sku.sku_id) if sku else None)
                        )
                        asset = InventoryAsset(
                            snapshot_id=DEMO_SNAPSHOT_ID,
                            observed_at=datetime.now(timezone.utc).isoformat(),
                            source="manual",
                            account_id=account,
                            context_id="730_2",
                            asset_id=aid,
                            sku_id=sku.sku_id if sku else None,
                            full_name=sku.full_name if sku else name,
                            dict_key=sku.dict_key if sku else None,
                            paint_wear=float(wear_s) if wear_s else None,
                            tradable=True,
                            acquired_cost=default_cost,
                            source_verified=(sku is not None),
                        )
                        repo.record_inventory_snapshot([asset], ctx.dd)
                        self._send_json({"ok": True, "asset_id": aid})
                    except DuplicateAssetInSnapshotError as exc:
                        self._send_json({"ok": False, "error": str(exc)}, status=409)
                    finally:
                        repo.close()
                    return

                if path == "/api/quotes/refresh":
                    from cs2_tradeup.adapters.csqaq import refresh_tiered_quotes_via_csqaq

                    repo = ctx.open_repo()
                    try:
                        collections = payload.get("collections") or None
                        max_batches = int(payload.get("max_batches") or 2)
                        tiers = tuple(payload.get("tiers") or ("hot", "warm"))
                        res = refresh_tiered_quotes_via_csqaq(
                            dictionary=ctx.dd,
                            repo=repo,
                            tiers=tiers,
                            hot_collections=collections,
                            max_batches=max_batches,
                            force_refresh=bool(payload.get("force")),
                        )
                        self._send_json(res, status=200 if res.get("ok") else 400)
                    finally:
                        repo.close()
                    return

                if path == "/api/sentiment/refresh":
                    from cs2_tradeup.valuation.market_sentiment import fetch_and_store_market_sentiment

                    repo = ctx.open_repo()
                    try:
                        res = fetch_and_store_market_sentiment(repo)
                        self._send_json(res, status=200 if res.get("ok") else 400)
                    finally:
                        repo.close()
                    return

                if path == "/api/planner/collection-tree":
                    colls = payload.get("collections") if isinstance(payload.get("collections"), list) else []
                    pruned = set(str(x) for x in (payload.get("pruned_keys") or []))
                    custom_raw = payload.get("custom_slots") if isinstance(payload.get("custom_slots"), dict) else {}
                    custom_slots = {str(k): int(v) for k, v in custom_raw.items() if int(v) > 0}
                    ext_pref = str(payload.get("exterior") or "").strip()
                    repo = ctx.open_repo()
                    try:
                        self._send_json(
                            _build_collection_multitier_tree(
                                ctx=ctx,
                                repo=repo,
                                collections=[str(c) for c in colls],
                                pruned_keys=pruned,
                                custom_slots=custom_slots,
                                exterior_pref=ext_pref,
                            )
                        )
                    finally:
                        repo.close()
                    return

                if path == "/api/planner/search":
                    repo = ctx.open_repo()
                    try:
                        direction = str(payload.get("direction") or "batch_backward").strip()
                        wear_raw = str(payload.get("anchor_wear") or "").strip()
                        b_raw = str(payload.get("budget_max") or "").strip()
                        r_raw = str(payload.get("min_roi_pct") or "").strip()
                        res = _run_real_bidirectional_search(
                            ctx=ctx,
                            repo=repo,
                            direction=direction,
                            target_query=str(payload.get("target_query") or ""),
                            target_exterior=str(payload.get("target_exterior") or ""),
                            anchor_asset_id=str(payload.get("anchor_asset_id") or ""),
                            anchor_query=str(payload.get("anchor_query") or ""),
                            anchor_wear=Decimal(wear_raw) if wear_raw else None,
                            include_cross_collection=bool(payload.get("include_cross_collection", True)),
                            max_collections=int(payload.get("max_collections") or 2),
                            budget_max=Decimal(b_raw) if b_raw else None,
                            min_roi_pct=Decimal(r_raw) if r_raw else None,
                            top_k=int(payload.get("top_k") or 25),
                        )
                        self._send_json(res, status=200 if res.get("ok") else 400)
                    finally:
                        repo.close()
                    return

                if path == "/api/quotes/enrich-c5-eco":
                    from cs2_tradeup.adapters.csqaq import enrich_c5_eco_for_skus

                    repo = ctx.open_repo()
                    try:
                        sku_ids = payload.get("sku_ids") if isinstance(payload.get("sku_ids"), list) else []
                        if not sku_ids:
                            rvid = str(payload.get("recipe_version_id") or "").strip()
                            _, val = _resolve_recipe_valuation(ctx, repo, rvid)
                            if val is not None:
                                sku_ids = [
                                    rq.representative_sku.sku_id
                                    for rq in val.requirements
                                    if rq.representative_sku is not None
                                ] + [
                                    vo.outcome.sku.sku_id
                                    for vo in val.valued_outcomes
                                    if vo.outcome.sku is not None
                                ]
                        res = enrich_c5_eco_for_skus(
                            dictionary=ctx.dd,
                            repo=repo,
                            sku_ids=[str(s) for s in sku_ids],
                            max_items=int(payload.get("max_items") or 10),
                        )
                        if res.get("ok"):
                            ctx.invalidate_quotes_cache()
                        self._send_json(res, status=200 if res.get("ok") else 400)
                    finally:
                        repo.close()
                    return

                if path == "/api/quotes/sync-bulk":
                    from cs2_tradeup.adapters.csqaq import sync_bulk_quotes_via_rank_list

                    repo = ctx.open_repo()
                    try:
                        start_p = int(payload.get("start_page") or 1)
                        pages = int(payload.get("pages") or 6)
                        res = sync_bulk_quotes_via_rank_list(
                            ctx.dd, repo, start_page=start_p, max_pages=start_p + pages - 1, page_size=500
                        )
                        if res.get("skus_updated", 0) > 0:
                            ctx.has_live_quotes = True
                            ctx.invalidate_quotes_cache()
                        self._send_json(res, status=200 if res.get("ok") else 400)
                    finally:
                        repo.close()
                    return

                if path == "/api/inventory/buff/login":
                    from cs2_tradeup.adapters.buff_inventory import launch_buff_login_session

                    res = launch_buff_login_session(detached=True)
                    self._send_json(res, status=200 if res.get("ok") else 400)
                    return

                if path == "/api/inventory/buff/sync":
                    from cs2_tradeup.adapters.buff_inventory import fetch_buff_personal_inventory

                    repo = ctx.open_repo()
                    try:
                        account_id = str(payload.get("account_id") or "buff_personal").strip()
                        res = fetch_buff_personal_inventory(
                            dictionary=ctx.dd,
                            repo=repo,
                            account_id=account_id,
                            snapshot_id=DEMO_SNAPSHOT_ID,
                            headless=True,
                        )
                        if res.ok:
                            repo.purge_demo_inventory_if_real_exists()
                            repo.repair_buff_inventory_costs()
                        self._send_json(
                            {
                                "ok": res.ok,
                                "snapshot_id": res.snapshot_id,
                                "account_id": res.account_id,
                                "items_fetched": res.items_fetched,
                                "items_matched_sku": res.items_matched_sku,
                                "needs_login": res.needs_login,
                                "error": res.error,
                            },
                            status=200 if res.ok else 400,
                        )
                    finally:
                        repo.close()
                    return

                if path == "/api/inventory/whale/import":
                    from cs2_tradeup.adapters.buff_inventory import import_whale_inventory_payload

                    repo = ctx.open_repo()
                    try:
                        res = import_whale_inventory_payload(payload, repo, ctx.dd)
                        self._send_json(res)
                    finally:
                        repo.close()
                    return

                if path == "/api/orders/fetch-buff-listings":
                    from cs2_tradeup.adapters.buff_actions import fetch_buff_sell_orders_for_goods

                    sku_id = str(payload.get("sku_id") or "").strip()
                    goods_id = str(payload.get("goods_id") or "").strip()
                    if not goods_id and sku_id:
                        sku = ctx.dd.skus_by_id.get(sku_id)
                        if sku:
                            goods_id = str(sku.platform_ids.get(Platform.BUFF) or "").strip()
                    min_w_raw = str(payload.get("min_wear") or "").strip()
                    mw_raw = str(payload.get("max_wear") or "").strip()
                    mp_raw = str(payload.get("max_price") or "").strip()
                    sort_by = str(payload.get("sort_by") or "price.asc").strip()
                    res = fetch_buff_sell_orders_for_goods(
                        goods_id=goods_id,
                        min_wear=Decimal(min_w_raw) if min_w_raw else None,
                        max_wear=Decimal(mw_raw) if mw_raw else None,
                        max_price=Decimal(mp_raw) if mp_raw else None,
                        sort_by=sort_by,
                        max_pages=int(payload.get("max_pages") or 3),
                        limit=int(payload.get("limit") or 18),
                    )
                    self._send_json(res, status=200 if res.get("ok") else 400)
                    return

                if path == "/api/orders/lock-listing":
                    repo = ctx.open_repo()
                    try:
                        oid = str(payload.get("order_id") or "").strip()
                        soid = str(payload.get("sell_order_id") or "").strip()
                        if not oid or not soid:
                            self._send_json({"ok": False, "error": "缺少 order_id 或 sell_order_id"}, status=400)
                            return
                        sku_id = str(payload.get("sku_id") or "").strip()
                        sku = ctx.dd.skus_by_id.get(sku_id)
                        goods_id = str(payload.get("goods_id") or (sku.platform_ids.get(Platform.BUFF) if sku else "") or "")
                        repo.upsert_locked_listing(
                            {
                                "order_id": oid,
                                "slot_no": int(payload.get("slot_no") or 1),
                                "sku_id": sku_id,
                                "dict_key": str(payload.get("dict_key") or (sku.dict_key if sku else "")),
                                "platform": str(payload.get("platform") or "BUFF"),
                                "goods_id": goods_id,
                                "sell_order_id": soid,
                                "asset_id": str(payload.get("asset_id") or ""),
                                "seller_user_id": str(payload.get("seller_user_id") or ""),
                                "exact_wear": str(payload.get("exact_wear") or ""),
                                "paint_seed": payload.get("paint_seed"),
                                "listing_price": str(payload.get("listing_price") or ""),
                                "max_acceptable_bid": str(payload.get("max_acceptable_bid") or ""),
                                "target_wear_max": str(payload.get("target_wear_max") or ""),
                                "watch_status": "FOLLOWED" if payload.get("bookmarked") else "LOCKED",
                            }
                        )
                        repo.upsert_order_execution_state(oid, {"stage": "LISTINGS_LOCKED"})
                        self._send_json({"ok": True, "locked_listings": repo.list_locked_listings(oid)})
                    finally:
                        repo.close()
                    return

                if path == "/api/orders/unlock-listing":
                    repo = ctx.open_repo()
                    try:
                        oid = str(payload.get("order_id") or "").strip()
                        slot_no = int(payload.get("slot_no") or 0)
                        repo.delete_locked_listing(oid, slot_no)
                        self._send_json({"ok": True, "locked_listings": repo.list_locked_listings(oid)})
                    finally:
                        repo.close()
                    return

                if path == "/api/orders/follow-locked":
                    from cs2_tradeup.adapters.buff_actions import follow_buff_sell_orders

                    repo = ctx.open_repo()
                    try:
                        oid = str(payload.get("order_id") or "").strip()
                        locked = repo.list_locked_listings(oid)
                        targets = [
                            {
                                "goods_id": r["goods_id"],
                                "sell_order_id": r["sell_order_id"],
                                "min_wear": str(payload.get("min_wear") or "").strip(),
                                "max_wear": str(r.get("target_wear_max") or payload.get("max_wear") or "").strip(),
                                "sort_by": str(payload.get("sort_by") or "paintwear.asc").strip(),
                            }
                            for r in locked
                            if r.get("goods_id") and r.get("sell_order_id") and r.get("watch_status") != "FOLLOWED"
                        ]
                        if not targets:
                            self._send_json({"ok": True, "followed_count": 0, "message": "全部锁定单件已处于关注状态", "locked_listings": locked})
                            return
                        res = follow_buff_sell_orders(targets)
                        now_iso = datetime.now(timezone.utc).isoformat()
                        for r in res.get("results") or []:
                            if r.get("ok"):
                                repo.update_locked_listing_status(oid, r["sell_order_id"], "FOLLOWED", "", now_iso)
                            else:
                                repo.update_locked_listing_status(oid, r["sell_order_id"], "FAILED", str(r.get("error") or ""))
                        if res.get("followed_count", 0) > 0:
                            repo.upsert_order_execution_state(oid, {"stage": "BUFF_FOLLOWED"})
                        self._send_json({**res, "locked_listings": repo.list_locked_listings(oid)}, status=200 if res.get("ok") else 400)
                    finally:
                        repo.close()
                    return

                if path == "/api/orders/record-outcome":
                    repo = ctx.open_repo()
                    try:
                        oid = str(payload.get("order_id") or "").strip()
                        sku_id = str(payload.get("sku_id") or "").strip()
                        sku = ctx.dd.skus_by_id.get(sku_id)
                        rec = repo.recommend_selling_platform(sku_id) if sku_id else {"platform": "BUFF", "summary": ""}
                        unlock_at = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
                        st = repo.upsert_order_execution_state(
                            oid,
                            {
                                "stage": "CRAFTED",
                                "actual_outcome_sku_id": sku_id,
                                "actual_outcome_name": str(payload.get("name") or (sku.full_name if sku else sku_id)),
                                "actual_outcome_asset_id": str(payload.get("asset_id") or ""),
                                "actual_outcome_wear": str(payload.get("exact_wear") or ""),
                                "actual_outcome_unlock_at": str(payload.get("unlock_at") or unlock_at),
                                "target_sell_platform": str(payload.get("target_sell_platform") or rec.get("platform") or "BUFF"),
                                "target_sell_price": str(payload.get("target_sell_price") or ""),
                                "notes": str(payload.get("notes") or ""),
                            },
                        )
                        self._send_json({"ok": True, "execution": st, "sell_recommendation": rec})
                    finally:
                        repo.close()
                    return

                if path == "/api/orders/mark-sold":
                    repo = ctx.open_repo()
                    try:
                        oid = str(payload.get("order_id") or "").strip()
                        st = repo.upsert_order_execution_state(
                            oid,
                            {
                                "stage": "SOLD",
                                "actual_sell_net": str(payload.get("actual_sell_net") or ""),
                                "notes": str(payload.get("notes") or ""),
                            },
                        )
                        self._send_json({"ok": True, "execution": st})
                    finally:
                        repo.close()
                    return

                if path == "/api/orders/open-buff-page":
                    from cs2_tradeup.adapters.buff_actions import open_buff_sell_assist_page

                    url = str(payload.get("url") or "https://buff.163.com/market/steam_inventory?game=csgo").strip()
                    if not url.startswith("https://buff.163.com/"):
                        self._send_json({"ok": False, "error": "仅允许打开官方 https://buff.163.com/ 页面"}, status=400)
                        return
                    self._send_json(open_buff_sell_assist_page(target_url=url))
                    return

                if path == "/api/inventory/steam-lookup":
                    from cs2_tradeup.adapters.steam_inventory import lookup_public_steam_inventory

                    repo = ctx.open_repo()
                    try:
                        raw_inp = str(payload.get("steam_input") or payload.get("steam_id") or "").strip()
                        basis = str(payload.get("basis") or "BUFF").upper()
                        res = lookup_public_steam_inventory(raw_inp, ctx.dd, repo, basis=basis)
                        self._send_json(res, status=200 if res.get("ok") else 400)
                    finally:
                        repo.close()
                    return

                if path == "/api/workbench/evaluate":
                    from cs2_tradeup.planner.ladder import _sku_exit_metrics, analyze_outcome_disposition
                    from cs2_tradeup.valuation.calculator import valuate_contract
                    from cs2_tradeup.valuation.candidate_search import (
                        _pick_representative_wear,
                    )

                    repo = ctx.open_repo()
                    try:
                        raw_slots = payload.get("slots") if isinstance(payload.get("slots"), list) else []
                        if not raw_slots:
                            self._send_json({"ok": False, "error": "请至少放入 1 件投入材料"}, status=400)
                            return
                        now_iso = datetime.now(timezone.utc).isoformat()
                        qmap = ctx.get_live_quotes_map(repo)
                        slots: list[MaterialSlot] = []
                        slot_views: list[dict[str, Any]] = []
                        for idx, sl in enumerate(raw_slots, start=1):
                            dk = str(sl.get("dict_key") or "").strip()
                            pe = ctx.dd.get_paint_entry(dk)
                            if pe is None:
                                return self._send_json({"ok": False, "error": f"未知饰品键：{dk}"}, status=400)
                            w_raw = str(sl.get("wear") or "").strip()
                            ext_str = str(sl.get("exterior") or "").strip()
                            if w_raw:
                                w_dec = Decimal(w_raw)
                            elif ext_str in {e.value for e in Exterior}:
                                w_dec = _pick_representative_wear(pe.canonical_min_float, pe.canonical_max_float, Exterior(ext_str))
                            else:
                                w_dec = _pick_representative_wear(pe.canonical_min_float, pe.canonical_max_float, Exterior.FIELD_TESTED)
                            c_raw = str(sl.get("unit_cost") or "").strip()
                            u_cost = Decimal(c_raw) if c_raw else None
                            plat_lbl = str(sl.get("platform") or "BUFF")
                            if u_cost is None:
                                for ex in (Exterior.FIELD_TESTED, Exterior.MINIMAL_WEAR, Exterior.FACTORY_NEW, Exterior.WELL_WORN, Exterior.BATTLE_SCARRED):
                                    sku = ctx.dd.lookup_sku(pe.dict_key, ex)
                                    if sku:
                                        qb = qmap.get((sku.sku_id, Platform.BUFF))
                                        qu = qmap.get((sku.sku_id, Platform.UU))
                                        cands = [(q.lowest_ask, p) for p, q in (("BUFF", qb), ("UU", qu)) if q and q.lowest_ask and q.lowest_ask > 0]
                                        if cands:
                                            cands.sort(key=lambda x: x[0])
                                            u_cost, plat_lbl = cands[0]
                                            break
                            slots.append(MaterialSlot(dict_key=pe.dict_key, wear=w_dec, unit_cost=u_cost, is_owned=bool(sl.get("is_owned"))))
                            slot_views.append({
                                "slot_no": idx,
                                "dict_key": pe.dict_key,
                                "name": f"{pe.item_type} | {pe.nickname}",
                                "rarity": pe.rarity.value,
                                "collection": pe.collection,
                                "wear": _fmt_full_wear(w_dec),
                                "min_float": str(pe.canonical_min_float),
                                "max_float": str(pe.canonical_max_float),
                                "unit_cost": f"{u_cost:.2f}" if u_cost is not None else None,
                                "platform": plat_lbl,
                                "is_owned": bool(sl.get("is_owned")),
                            })

                        need_n = 5 if slot_views[0]["rarity"] == Rarity.COVERT.value else 10
                        if len(slots) != need_n:
                            self._send_json({
                                "ok": True,
                                "ready": False,
                                "need_n": need_n,
                                "current_n": len(slots),
                                "message": f"当前已放 {len(slots)}/{need_n} 件，再补 {need_n - len(slots)} 件即可精确计算概率与预测磨损",
                                "slots": slot_views,
                                "outcomes": [],
                                "edges": [],
                            })
                            return

                        ev = evaluate_tradeup_contract(slots, ctx.dd)
                        if not ev.valid:
                            self._send_json({"ok": False, "error": "；".join(ev.errors) or "配方组合不符合 CS2 汰换规则", "slots": slot_views}, status=400)
                            return

                        val = valuate_contract(ev, ctx.dd, qmap, Platform.BUFF, Decimal("0.025"), reference_time=now_iso)
                        rvid = _fmt_ts_code(now_iso, uuid.uuid4().hex[:4])
                        with ctx._lock:
                            ctx.cached_candidates[rvid] = val

                        total_cost = val.total_cost or Decimal("0")
                        outcomes_out = []
                        edges_out = []
                        for vo in val.valued_outcomes:
                            o = vo.outcome
                            sku_id = o.sku.sku_id if o.sku else ""
                            qb = qmap.get((sku_id, Platform.BUFF)) if sku_id else None
                            qu = qmap.get((sku_id, Platform.UU)) if sku_id else None
                            best_bid_net = None
                            bid_cnt = max(int(qb.buy_order_count or 0) if qb else 0, int(qu.buy_order_count or 0) if qu else 0)
                            bid_cands = []
                            for p_l, q_o, f_r in (("BUFF", qb, Decimal("0.025")), ("UU", qu, Decimal("0.020"))):
                                if q_o and q_o.highest_bid and q_o.highest_bid > 0:
                                    bid_cands.append((q_o.highest_bid * (Decimal("1") - f_r), p_l))
                            if bid_cands:
                                bid_cands.sort(key=lambda x: x[0], reverse=True)
                                best_bid_net = bid_cands[0][0].quantize(Decimal("0.01"))
                            pe_out = ctx.dd.get_paint_entry(o.spec.dict_key)
                            can_chain = bool(pe_out and pe_out.rarity != Rarity.EXTRAORDINARY and pe_out.collection)
                            recent_turn = max(
                                [int(q_o.recent_turnover or 0) for q_o in (qb, qu) if q_o and q_o.recent_turnover is not None],
                                default=0,
                            )
                            em_out = _sku_exit_metrics(sku_id, qmap, ctx.dd) if sku_id else {
                                "ask_net": vo.net_payout, "bid_net": best_bid_net, "safe_exit_net": vo.net_payout,
                                "buy_order_count": bid_cnt, "on_sale_count": 0, "spread_severe": False,
                                "is_inverted": False, "sanity_note": None, "is_liquid": True,
                            }
                            safe_net_out = em_out["safe_exit_net"] if em_out["safe_exit_net"] is not None else vo.net_payout
                            b_dec = analyze_outcome_disposition(
                                dict_key=o.spec.dict_key,
                                exact_wear=o.predicted_wear,
                                sell_net=safe_net_out,
                                total_cost=total_cost,
                                dictionary=ctx.dd,
                                qmap=qmap,
                            )
                            outcomes_out.append({
                                "dict_key": o.spec.dict_key,
                                "sku_id": sku_id,
                                "name": o.display_name,
                                "collection": pe_out.collection if pe_out else "",
                                "rarity": o.spec.rarity.value if hasattr(o.spec.rarity, "value") else str(o.spec.rarity),
                                "wear": _fmt_full_wear(o.predicted_wear),
                                "exterior": o.exterior.value if o.exterior else "—",
                                "probability_pct": f"{float(o.probability) * 100:.2f}%",
                                "probability_num": round(float(o.probability) * 100, 2),
                                "net_payout": f"{vo.net_payout:.2f}" if vo.net_payout is not None else None,
                                "safe_exit_net": f"{safe_net_out:.2f}" if safe_net_out is not None else None,
                                "instant_bid_net": f"{best_bid_net:.2f}" if best_bid_net is not None else None,
                                "buy_order_count": em_out["buy_order_count"],
                                "on_sale_count": em_out["on_sale_count"],
                                "spread_severe": em_out["spread_severe"],
                                "is_inverted": em_out["is_inverted"],
                                "sanity_note": em_out["sanity_note"],
                                "is_liquid": em_out["is_liquid"],
                                "recent_turnover": recent_turn,
                                "above_cost": bool(safe_net_out is not None and total_cost > 0 and safe_net_out >= total_cost),
                                "can_chain_next": can_chain,
                                "branch_decision": b_dec,
                                "source_breakdown": f"来自 {', '.join(o.source_collections) if hasattr(o, 'source_collections') and o.source_collections else '同池'}",
                            })
                            # 仅连接真实存在同收藏品贡献关系的槽位 -> 产物
                            for sv in slot_views:
                                if pe_out and sv["collection"] == pe_out.collection:
                                    edges_out.append({
                                        "from_slot": sv["slot_no"],
                                        "to_dict_key": o.spec.dict_key,
                                        "probability_pct": f"{float(o.probability) * 100:.1f}%",
                                    })

                        # 按当前净卖报价降序排序（无报价排最后，同价按概率降序、名称升序）
                        outcomes_out.sort(
                            key=lambda x: (
                                x["net_payout"] is None,
                                -(Decimal(x["net_payout"]) if x["net_payout"] is not None else Decimal("-1")),
                                -x["probability_num"],
                                x["name"],
                            )
                        )

                        self._send_json({
                            "ok": True,
                            "ready": True,
                            "recipe_version_id": rvid,
                            "need_n": need_n,
                            "current_n": len(slots),
                            "summary": {
                                "total_cost": f"{total_cost:.2f}",
                                "expected_payout": f"{val.expected_net_payout:.2f}" if val.expected_net_payout is not None else None,
                                "expected_profit": f"{val.expected_net_profit:+.2f}" if val.expected_net_profit is not None else None,
                                "roi_pct": f"{val.roi_pct:+.2f}%" if val.roi_pct is not None else None,
                                "multiple": f"{val.max_multiple:.2f}×" if val.max_multiple is not None else "—",
                                "breakeven_pct": f"{val.breakeven_probability_pct:.1f}%" if val.breakeven_probability_pct is not None else "—",
                                "head_pct": f"{val.head_probability_pct:.1f}%" if val.head_probability_pct is not None else "—",
                                "complete_pricing": val.complete_pricing,
                            },
                            "slots": slot_views,
                            "outcomes": outcomes_out,
                            "edges": edges_out,
                        })
                    finally:
                        repo.close()
                    return

                if path == "/api/workbench/budget-ladders":
                    from cs2_tradeup.planner.ladder import recommend_budget_ladders

                    repo = ctx.open_repo()
                    try:
                        b_raw = str(payload.get("budget_cny") or "200").strip()
                        budget_d = Decimal(b_raw)
                        risk_m = str(payload.get("risk_mode") or "balanced").strip()
                        include_inv = bool(payload.get("include_inventory", True))
                        qmap = ctx.get_live_quotes_map(repo)
                        avail_inv = []
                        if include_inv:
                            now_iso = datetime.now(timezone.utc).isoformat()
                            claimed = {aid for (_, _, _, aid) in repo.get_active_asset_claims().keys()}
                            inv_rows = repo.list_snapshot_inventory(DEMO_SNAPSHOT_ID, ctx.dd, now_iso)
                            avail_inv = [
                                r.asset for r in inv_rows if r.eligible and r.asset.asset_id not in claimed
                            ]
                        res = recommend_budget_ladders(
                            dictionary=ctx.dd,
                            qmap=qmap,
                            budget_cny=budget_d,
                            risk_mode=risk_m,
                            max_results=int(payload.get("max_results") or 5),
                            buff_only=bool(payload.get("buff_only", False)),
                            available_inventory=avail_inv,
                        )
                        self._send_json(res, status=200 if res.get("ok") else 400)
                    finally:
                        repo.close()
                    return

                if path == "/api/workbench/auto-ladder":
                    from cs2_tradeup.planner.ladder import generate_optimal_ladder

                    repo = ctx.open_repo()
                    try:
                        target_dk = str(payload.get("target_dict_key") or "").strip()
                        target_q = str(payload.get("target_query") or "").strip().casefold()
                        ext_s = str(payload.get("target_exterior") or "").strip()
                        include_inv = bool(payload.get("include_inventory", True))

                        if not target_dk and target_q:
                            for pe in ctx.dd.painted_by_key.values():
                                if pe.category != Category.NORMAL or not pe.collection:
                                    continue
                                if pe.rarity == Rarity.CONSUMER:
                                    continue
                                disp = f"{pe.item_type} | {pe.nickname}"
                                if target_q in disp.casefold() or target_q in pe.nickname.casefold():
                                    target_dk = pe.dict_key
                                    break
                        if not target_dk:
                            self._send_json({"ok": False, "error": "请选择或输入一个目标饰品（如：M4A1 消音版 | 紧迫危机）"}, status=400)
                            return

                        target_ext = Exterior(ext_s) if ext_s in {e.value for e in Exterior} else None
                        qmap = ctx.get_live_quotes_map(repo)
                        avail_inv = []
                        if include_inv:
                            now_iso = datetime.now(timezone.utc).isoformat()
                            claimed = {aid for (_, _, _, aid) in repo.get_active_asset_claims().keys()}
                            inv_rows = repo.list_snapshot_inventory(DEMO_SNAPSHOT_ID, ctx.dd, now_iso)
                            avail_inv = [
                                r.asset for r in inv_rows if r.eligible and r.asset.asset_id not in claimed
                            ]

                        res = generate_optimal_ladder(
                            dictionary=ctx.dd,
                            qmap=qmap,
                            target_dict_key=target_dk,
                            target_exterior=target_ext,
                            available_inventory=avail_inv,
                            check_lower_layer=True,
                        )
                        self._send_json(res, status=200 if res.get("ok") else 400)
                    finally:
                        repo.close()
                    return

                if path == "/api/workbench/reverse-ceilings":
                    from cs2_tradeup.planner.ladder import compute_reverse_slot_ceilings

                    raw_layers = payload.get("layers_slots") if isinstance(payload.get("layers_slots"), list) else []
                    target_dk = str(payload.get("target_outcome_dict_key") or "").strip()
                    ext_s = str(payload.get("target_exterior") or "崭新出厂").strip()
                    carried_counts = payload.get("carried_count_per_layer")
                    if ext_s not in {e.value for e in Exterior}:
                        self._send_json({"ok": False, "error": f"不支持的目标外观：{ext_s}"}, status=400)
                        return

                    layers_slots: list[list[MaterialSlot]] = []
                    for d_idx, raw_sl_list in enumerate(raw_layers):
                        if not isinstance(raw_sl_list, list):
                            continue
                        sl_objs: list[MaterialSlot] = []
                        for sl in raw_sl_list:
                            if not isinstance(sl, dict):
                                continue
                            dk = str(sl.get("dict_key") or "").strip()
                            is_carried = bool(sl.get("is_carried")) and d_idx > 0
                            w_raw = None if is_carried else (str(sl.get("wear") or "").strip() or None)
                            sl_objs.append(
                                MaterialSlot(
                                    dict_key=dk,
                                    wear=Decimal(w_raw) if w_raw is not None else None,
                                    is_owned=bool(sl.get("is_owned")),
                                )
                            )
                        if sl_objs:
                            layers_slots.append(sl_objs)

                    c_list = (
                        [int(x) for x in carried_counts]
                        if isinstance(carried_counts, list)
                        else None
                    )
                    res_c = compute_reverse_slot_ceilings(
                        layers_slots=layers_slots,
                        dictionary=ctx.dd,
                        target_outcome_dict_key=target_dk,
                        target_exterior=Exterior(ext_s),
                        carried_count_per_layer=c_list,
                    )
                    self._send_json(
                        {
                            "ok": res_c.ok,
                            "error": res_c.error,
                            "target_name": res_c.target_name,
                            "target_exterior": res_c.target_exterior,
                            "target_boundary": res_c.target_boundary,
                            "current_final_wear": res_c.current_final_wear,
                            "current_final_exterior": res_c.current_final_exterior,
                            "meets_target": res_c.meets_target,
                            "safety_pad": res_c.safety_pad,
                            "summary_text": res_c.summary_text,
                            "layer_ceilings": [
                                [
                                    {
                                        "layer_index": a.layer_index,
                                        "slot_no": a.slot_no,
                                        "dict_key": a.dict_key,
                                        "name": a.name,
                                        "current_wear": a.current_wear,
                                        "wear_cap_raw": a.wear_cap_raw,
                                        "wear_cap_safe": a.wear_cap_safe,
                                        "status": a.status,
                                        "hint_text": a.hint_text,
                                    }
                                    for a in layer_adv
                                ]
                                for layer_adv in res_c.layer_ceilings
                            ],
                        },
                        status=200 if res_c.ok else 400,
                    )
                    return

                self._send_json({"error": f"未知接口: {path}"}, status=404)
            except Exception as exc:
                self._send_json({"error": str(exc), "trace": traceback.format_exc()}, status=500)

    return ForgeRequestHandler


def create_web_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    db_path: str | Path = "forge.db",
    filters_path: str | Path = DEFAULT_FILTERS_PATH,
) -> tuple[ThreadingHTTPServer, ForgeWebContext]:
    ctx = ForgeWebContext(db_path=db_path, filters_path=filters_path)
    server = ThreadingHTTPServer((host, port), _make_handler(ctx))
    return server, ctx


def run_web_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    db_path: str | Path = "forge.db",
    filters_path: str | Path = DEFAULT_FILTERS_PATH,
    open_browser: bool = False,
) -> None:
    server, ctx = create_web_server(
        host=host, port=port, db_path=db_path, filters_path=filters_path
    )
    ctx.start_minute_level_daemon(interval_seconds=60)
    print(
        f"CS2 Trade-Up Forge Web 已启动: http://{host}:{port} "
        f"(业务库: {ctx.db_path}, 条件文件: {ctx.filters_path.name})"
    )
    if open_browser:
        import threading
        import webbrowser

        threading.Timer(0.6, lambda: webbrowser.open(f"http://{host}:{port}/")).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
