"""原稿七表极简终端工作台（严格对齐《重构数据层.md》三列条件状态表、功能状态表与八列单行主表）。

零第三方依赖（仅 Python 标准库 + SQLite），与独立 Web 前端共享 filters.json 与 forge.db。
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

from cs2_tradeup.dictionary.links import build_platform_links
from cs2_tradeup.dictionary.loader import DataDictionary
from cs2_tradeup.domain import Platform
from cs2_tradeup.engine import EligibilityCode
from cs2_tradeup.storage import (
    AssetAlreadyClaimedError,
    TradeUpRepository,
)
from cs2_tradeup.storage.filters_store import (
    DEFAULT_FILTERS_PATH,
    filters_to_snapshot,
    load_filters,
    save_filters,
)
from cs2_tradeup.tui import classic_ui as ui
from cs2_tradeup.tui.demo_fixtures import (
    DEMO_REFERENCE_TIME,
    DEMO_SNAPSHOT_ID,
    seed_demo_ColdStart_workspace,
)
from cs2_tradeup.valuation import CandidateSearchHit, search_candidate_recipes

SORT_ZH = {
    "expected_net_profit": "预期净收益 ↓",
    "breakeven_prob": "保本率 ↓",
    "roi": "ROI ↓",
    "lowest_cash_topup": "最低待补 ↑",
}


def _pause(msg: str = "按回车继续 ...") -> None:
    try:
        input(ui.dim(msg))
    except (EOFError, KeyboardInterrupt):
        print()


def _fmt_ts(iso_ts: str, tail: str = "") -> str:
    d = "".join(ch for ch in iso_ts if ch.isdigit())
    base = f"{d[:8]}-{d[8:14]}" if len(d) >= 14 else iso_ts[:16]
    return f"{base}-{tail}" if tail else base


def _in_transit_amount(repo: TradeUpRepository) -> Decimal:
    rows = repo.conn.execute(
        "SELECT frozen_cash_topup FROM purchase_orders WHERE status IN ('pending', 'active')"
    ).fetchall()
    total = Decimal("0")
    for r in rows:
        v = r["frozen_cash_topup"]
        if v and v != "PENDING":
            total += Decimal(v)
    return total


def _render_three_col_conditions(conf: dict[str, Any], repo: TradeUpRepository) -> None:
    """严格按《重构数据层.md》还原三列『条件状态表』与『功能状态表』。"""
    in_transit = _in_transit_amount(repo)
    val = lambda k, suf="": (f"{conf[k]}{suf}" if str(conf.get(k) or "").strip() else ui.dim("不限"))
    rows = [
        [
            ui.dim("今日"), date.today().isoformat(),
            ui.cyan("1") + " 成本", val("cost"),
            ui.cyan("6") + " 品质", val("rarity"),
        ],
        [
            ui.cyan("0") + " 预算", f"¥{conf['budget']}" if conf.get("budget") else ui.dim("不限"),
            ui.cyan("2") + " 倍率", val("multiple"),
            ui.cyan("7") + " 类别", val("category"),
        ],
        [
            ui.dim("在途"), ui.money(in_transit),
            ui.cyan("3") + " 保本", val("breakeven", "%"),
            ui.cyan("8") + " 类型", val("item_type"),
        ],
        [
            ui.cyan("s") + " 排序", SORT_ZH.get(str(conf.get("sort_by")), "预期净收益 ↓"),
            ui.cyan("4") + " 头号", val("head", "%"),
            ui.cyan("9") + " 外观", val("exterior"),
        ],
        [
            ui.cyan("n") + " 拉取", f"{conf.get('page_size', 20)} 份",
            ui.cyan("5") + " ROI", val("roi", "%"),
            ui.cyan("c") + " 收藏品", val("collection"),
        ],
    ]
    print(ui.bold("条件状态表"))
    print(
        ui.table(
            ["条件表1", "状态", "条件表2", "状态", "条件表3", "状态"],
            rows,
            ["<", "<", "<", "<", "<", "<"],
        )
    )


def _render_func_bar(active_view: str) -> None:
    mark = lambda v, txt: ui.green(f"[{txt}]") if active_view == v else txt
    cols = [
        {"name": mark("candidates", "候选配方表"), "key": ui.cyan("l"), "value": ui.dim("v<序>/r<序>")},
        {"name": mark("orders", "采购清单表"), "key": ui.cyan("p"), "value": ui.dim("y/w<序>")},
        {"name": mark("inventory", "库存单件表"), "key": ui.cyan("i"), "value": ui.dim("对单/导入")},
        {"name": "改条件", "key": ui.cyan("0-9/s/n/c"), "value": ui.dim("自动存盘")},
        {"name": "查饰品", "key": ui.cyan("d <名/号>"), "value": ui.dim("数据表")},
        {"name": "拉行情", "key": ui.cyan("u"), "value": ui.dim("CSQAQ")},
        {"name": "重读", "key": ui.cyan("f"), "value": ui.dim("filters")},
        {"name": "帮助/退出", "key": ui.cyan("h / q"), "value": ui.dim("—")},
    ]
    print()
    print(ui.render_matrix(cols, title="功能状态表"))


def _render_candidate_subtables(hit: CandidateSearchHit, show_formula: bool = False) -> None:
    v = hit.valuation
    c = v.contract
    print()
    print(
        ui.bold(f"配方详情  {_fmt_ts(v.reference_time, hit.recipe_version_id[-4:])}")
        + ui.dim(f"  {c.input_rarity.value} · 配对 {v.pairing_str} · 总成本 {ui.money(v.total_cost)}（待补 {ui.money(v.cash_topup_needed)}）")
    )
    print()
    print(ui.bold("配方材料需求表"))
    m_rows = []
    for req in v.requirements:
        sku = req.representative_sku
        cid = sku.platform_ids[Platform.CSQAQ] if sku else "—"
        name = sku.full_name if sku else req.dict_key
        w = f"{max(req.sample_wears):.4f}" if req.sample_wears else "—"
        m_rows.append([cid or "—", name, w, f"×{req.required_count} (持{req.owned_used_count}/补{req.need_buy_count})", ui.money(req.reference_buy_unit_price)])
    print(ui.table(["csqaq_goods", "饰品名称", "精确磨损", "数量", "配方时间戳报价"], m_rows, [">", "<", ">", ">", ">"]))

    print()
    print(ui.bold("配方可能产物表") + ui.dim("（高于总成本标绿；缺价标 —）"))
    o_rows = []
    for vo in v.valued_outcomes:
        o = vo.outcome
        sku = o.sku
        cid = sku.platform_ids[Platform.CSQAQ] if sku else "—"
        w = f"{o.predicted_wear:.6f}" if o.predicted_wear is not None else "—"
        p_cell = ui.price(vo.reference_ask_price, over=v.total_cost) if vo.is_priced else ui.dim("—")
        o_rows.append([cid or "—", o.display_name, w, f"{o.probability_pct:.2f}%", p_cell])
    print(ui.table(["csqaq_goods", "饰品名称", "精确磨损", "概率", "配方时间戳报价"], o_rows, [">", "<", ">", ">", ">"]))

    if show_formula:
        print()
        print(ui.dim("复算依据："))
        for k, expr in v.formula_breakdown.items():
            print(ui.dim(f"  {k}：{expr}"))


def _lookup_catalog_item(dd: DataDictionary, repo: TradeUpRepository, query: str) -> None:
    sku = (
        dd.lookup_sku_by_platform_id(Platform.CSQAQ, query)
        or dd.lookup_sku_by_platform_id(Platform.BUFF, query)
        or dd.lookup_sku_by_full_name(query)
        or dd.skus_by_hash_name.get(query)
    )
    if sku is None:
        print(ui.yellow(f"饰品数据表未找到：{query}"))
        return
    pe = dd.get_paint_entry(sku.dict_key)
    colls = dd.get_collections_for_sku(sku)
    links = build_platform_links(sku)
    print(ui.bold(f"\n饰品数据表 · {sku.full_name}"))
    print(f"  英文名：{sku.market_hash_name}  ｜  csqaq_goods：{sku.platform_ids[Platform.CSQAQ] or '缺号(仅BUFF)'}")
    if pe:
        print(f"  品质：{pe.rarity.value}  ｜  整款磨损：{pe.raw_min_str} – {pe.raw_max_str}  ｜  归属：{'、'.join(colls)}")
    for p, u in links.items():
        q = repo.get_latest_quote(sku.sku_id, p)
        q_txt = f"  [最低在售 {ui.money(q.lowest_ask)}]" if (q and q.lowest_ask is not None) else ""
        print(f"  {p.value:<6} {u}{q_txt}")


def run_inventory_panel(repo: TradeUpRepository, dd: DataDictionary) -> None:
    """简洁单行库存单件表（对应《重构数据层.md》个人库存监控表）。"""
    query = ""
    page = 0
    page_size = 15
    while True:
        items = repo.list_snapshot_inventory(DEMO_SNAPSHOT_ID, dd, DEMO_REFERENCE_TIME)
        bound = repo.get_active_asset_order_details()
        filtered = [
            r
            for r in items
            if not query
            or query.casefold() in f"{r.asset.asset_id} {r.asset.full_name} {r.asset.account_id}".casefold()
        ]
        pages = max(1, (len(filtered) + page_size - 1) // page_size)
        page = max(0, min(pages - 1, page))
        part = filtered[page * page_size : (page + 1) * page_size]

        elig = sum(1 for r in items if r.eligible)
        print(ui.bold(f"\n库存单件表 · 个人库存监控（共 {len(items)} 件，可汰换 {elig} 件，第 {page+1}/{pages} 页）"))
        _SHORT_STATUS = {
            EligibilityCode.NO_HIGHER_TIER_POOL: "无产物池",
            EligibilityCode.VANILLA_NO_PAINT: "原版刀",
            EligibilityCode.SPECIAL_SOURCE_EXCLUDED: "限定禁入",
            EligibilityCode.CONTRABAND_EXCLUDED: "违禁禁入",
            EligibilityCode.MAX_TIER_ENDPOINT: "非凡终点",
            EligibilityCode.NOT_TRADABLE: "不可交易",
            EligibilityCode.PENDING_VERIFY: "待核",
        }
        rows = []
        for idx, r in enumerate(part, start=page * page_size + 1):
            a = r.asset
            b = bound.get(a.asset_id)
            if r.code == EligibilityCode.COOLDOWN_LOCKED:
                st = ui.yellow("保护期中")
                lim = (a.tradable_after or "")[:16].replace("T", " ")
            elif b:
                st = ui.cyan("已绑定")
                lim = "—"
            elif r.eligible:
                st = ui.green("可交易")
                lim = "—"
            else:
                st = ui.dim(_SHORT_STATUS.get(r.code, r.code.value))
                lim = "—"
            rows.append(
                [
                    str(idx),
                    a.asset_id,
                    ui.clip(a.full_name or "—", 24),
                    f"{a.paint_wear:.6f}" if a.paint_wear is not None else "—",
                    ui.money(a.acquired_cost),
                    ui.cyan(b["order_id"]) if b else ui.dim("NULL"),
                    st,
                    lim,
                ]
            )
        print(
            ui.table(
                ["#", "单件ID", "饰品", "精确磨损", "到货价", "配方时间戳", "状态", "限制"],
                rows,
                [">", "<", "<", ">", ">", "<", "<", "<"],
                optional=[4, 7],
            )
        )
        print(ui.dim("/ 筛选 ｜ n/p 翻页 ｜ b 返回"))
        try:
            cmd = input(ui.bold("库存 > ")).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        low = cmd.lower()
        if low in ("b", "q"):
            return
        if low == "/":
            query = input("关键词或单件 ID（回车=全部）：").strip()
            page = 0
        elif low in ("n", "p"):
            page += 1 if low == "n" else -1


def run_classic_shell(
    db_path: str | Path = "forge.db",
    inventory_only: bool = False,
    no_clear: bool = False,
    no_color: bool = False,
    filters_path: Path = DEFAULT_FILTERS_PATH,
) -> int:
    if no_clear:
        ui.set_clear(False)
    if no_color:
        ui.set_color(False)

    dd = DataDictionary.load()
    repo = TradeUpRepository(db_path)
    seed_demo_ColdStart_workspace(repo, dd)

    if inventory_only:
        try:
            run_inventory_panel(repo, dd)
        finally:
            repo.close()
        return 0

    conf = load_filters(filters_path)
    view = "candidates"  # candidates | orders
    hits: list[CandidateSearchHit] = []
    notice = ""

    def _refresh_candidates() -> list[CandidateSearchHit]:
        snap = filters_to_snapshot(conf, DEMO_REFERENCE_TIME)
        found = search_candidate_recipes(
            dd, repo, snap, snapshot_id=DEMO_SNAPSHOT_ID, include_over_budget=True
        )
        return found[: int(conf.get("page_size") or 20)]

    hits = _refresh_candidates()

    try:
        while True:
            ui.scroll_off(ui.terminal_rows() - 1)
            if notice:
                print(notice)
                notice = ""

            _render_three_col_conditions(conf, repo)
            _render_func_bar(view)
            print()

            if view == "candidates":
                print(ui.bold(f"候选配方表（{len(hits)} 份）"))
                if not hits:
                    print(ui.dim("  当前条件下无候选配方。"))
                else:
                    c_rows = []
                    for i, h in enumerate(hits, 1):
                        v = h.valuation
                        c_rows.append(
                            [
                                str(i),
                                _fmt_ts(v.reference_time, h.recipe_version_id[-4:]),
                                v.contract.input_rarity.value if v.contract.input_rarity else "—",
                                v.pairing_str,
                                ui.money(v.total_cost),
                                f"{v.max_multiple:.2f}×" if v.max_multiple is not None else ui.dim("—"),
                                ui.green(f"{v.breakeven_probability_pct:.1f}%")
                                if v.breakeven_probability_pct is not None
                                else ui.dim("—"),
                                f"{v.head_probability_pct:.1f}%"
                                if v.head_probability_pct is not None
                                else ui.dim("—"),
                                ui.green(f"{v.roi_pct:.2f}%")
                                if (v.roi_pct is not None and v.roi_pct >= 0)
                                else (f"{v.roi_pct:.2f}%" if v.roi_pct is not None else ui.dim("—")),
                            ]
                        )
                    print(
                        ui.table(
                            ["#", "配方时间戳", "材料品质", "配对", "成本", "倍率", "保本", "头号", "ROI"],
                            c_rows,
                            [">", "<", "<", "^", ">", ">", ">", ">", ">"],
                        )
                    )
            else:
                orders = repo.conn.execute(
                    """
                    SELECT po.*, cr.input_rarity, cr.total_cost AS cand_cost, cr.breakeven_prob, cr.roi
                    FROM purchase_orders po
                    LEFT JOIN candidate_recipes cr ON cr.recipe_version_id = po.recipe_version_id
                    ORDER BY po.adopted_at DESC
                    """
                ).fetchall()
                print(ui.bold(f"采购清单表（{len(orders)} 份）"))
                if not orders:
                    print(ui.dim("  暂无采购清单（按 l 回候选配方表，输入 r<序号> 采纳）。"))
                else:
                    o_rows = []
                    for i, r in enumerate(orders, 1):
                        st = (
                            ui.cyan("待购买")
                            if r["status"] == "pending"
                            else (ui.yellow("冷却中") if r["status"] == "active" else ui.green(f"已售 {ui.money(r['actual_net_proceeds'])}"))
                        )
                        o_rows.append(
                            [
                                str(i),
                                _fmt_ts(r["adopted_at"], r["order_id"][-4:]),
                                r["input_rarity"] or "—",
                                ui.money(r["frozen_total_cost"]),
                                f"{Decimal(r['breakeven_prob']):.1f}%" if r["breakeven_prob"] is not None else "—",
                                f"{Decimal(r['roi'])*100:.2f}%" if r["roi"] is not None else "—",
                                st,
                            ]
                        )
                    print(ui.table(["#", "配方时间戳", "材料品质", "成本", "保本", "ROI", "状态"], o_rows, [">", "<", "<", ">", ">", ">", "<"]))

            print()
            try:
                cmd = input(ui.bold("> ")).strip()
            except (EOFError, KeyboardInterrupt):
                print()
                return 0
            if not cmd:
                continue
            low = cmd.lower().replace(" ", "")

            if low == "q":
                return 0
            if low == "h":
                print(ui.dim("\n  l 候选配方表 ｜ p 采购清单表 ｜ i 库存单件表 ｜ v<序> 查两张子表 ｜ r<序> 采纳 ｜ d <名/号> 查饰品数据表 ｜ u 拉取CSQAQ行情 ｜ 0-9/s/n/c 改条件 ｜ f 重读条件 ｜ q 退出"))
                _pause()
                continue
            if low == "l":
                view = "candidates"
                hits = _refresh_candidates()
                continue
            if low == "p":
                view = "orders"
                continue
            if low == "i":
                run_inventory_panel(repo, dd)
                continue
            if low == "f":
                conf = load_filters(filters_path)
                hits = _refresh_candidates()
                notice = ui.green("已重读 filters.json")
                continue
            if low == "u":
                from cs2_tradeup.adapters.csqaq import refresh_quotes_via_csqaq

                res = refresh_quotes_via_csqaq(dd, repo, max_batches=3)
                notice = ui.green(f"✔ 更新 {res.get('quotes_saved', 0)} 条报价") if res.get("ok") else ui.yellow(str(res.get("error")))
                hits = _refresh_candidates()
                continue
            if cmd.lower().startswith("d "):
                _lookup_catalog_item(dd, repo, cmd[2:].strip())
                _pause()
                continue

            if low.startswith("v") and low[1:].isdigit():
                idx = int(low[1:])
                if 1 <= idx <= len(hits):
                    show_f = False
                    while True:
                        _render_candidate_subtables(hits[idx - 1], show_formula=show_f)
                        act = input(ui.bold("\n回车返回 ｜ e 展开/收起复算依据 ｜ r 采纳 > ")).strip().lower()
                        if act == "e":
                            show_f = not show_f
                            continue
                        if act == "r":
                            low = f"r{idx}"
                        break
                if not low.startswith("r"):
                    continue

            if low.startswith("r") and low[1:].isdigit():
                idx = int(low[1:])
                if 1 <= idx <= len(hits):
                    h = hits[idx - 1]
                    oid = f"BUY-{uuid.uuid4().hex[:6].upper()}"
                    repo.adopt_recipe_as_purchase_order(
                        order_id=oid,
                        recipe_version_id=h.recipe_version_id,
                        adopted_at=datetime.now(timezone.utc).isoformat(),
                        claimed_assets=[],
                    )
                    repo.conn.execute("UPDATE purchase_orders SET status = 'pending' WHERE order_id = ?", (oid,))
                    repo.conn.commit()
                    notice = ui.green(f"✔ 已采纳至采购清单表 ({oid})")
                    view = "orders"
                continue

            if low == "y":
                repo.conn.execute("UPDATE purchase_orders SET status = 'active' WHERE status = 'pending'")
                repo.conn.commit()
                notice = ui.green("✔ 已确认待购买清单")
                continue

            # 单键或带值修改条件表 1/2/3（如 `0 100`, `1 10-80`, `6 保密`, `c 2021 殒命大厦收藏品`）
            head = re.split(r"[ =]", cmd, maxsplit=1)
            key_map = {
                "0": ("budget", "预算"),
                "1": ("cost", "成本区间"),
                "2": ("multiple", "倍率区间"),
                "3": ("breakeven", "保本区间(%)"),
                "4": ("head", "头号区间(%)"),
                "5": ("roi", "ROI区间(%)"),
                "6": ("rarity", "品质"),
                "7": ("category", "类别"),
                "8": ("item_type", "类型"),
                "9": ("exterior", "外观"),
                "c": ("collection", "收藏品"),
                "n": ("page_size", "拉取条数"),
            }
            hk = head[0].lower()
            if hk in key_map:
                ckey, clabel = key_map[hk]
                val_str = head[1].strip() if len(head) > 1 else input(f"  {clabel}（当前={conf.get(ckey) or '不限'}，回车=不限）：").strip()
                conf[ckey] = int(val_str) if (ckey == "page_size" and val_str.isdigit()) else val_str
                save_filters(conf, filters_path)
                hits = _refresh_candidates()
                notice = ui.green(f"已更新 {clabel} 并保存至 {filters_path.name}")
                continue

            notice = ui.yellow(f"不认识的命令：{cmd}（按 h 查看帮助）")
    finally:
        repo.close()
