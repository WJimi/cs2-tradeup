"""CS2 Trade-Up Forge 离线命令行入口（支持 showcase 四步全流程演示、audit 字典核查、lookup 检索与 tui 交互工作台）。"""

from __future__ import annotations

import argparse
import sys
from typing import Optional

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from cs2_tradeup.dictionary.audit import audit_dictionary
from cs2_tradeup.dictionary.loader import DataDictionary
from cs2_tradeup.domain import Platform
from cs2_tradeup.storage.repository import TradeUpRepository
from cs2_tradeup.tui.app import launch_tui
from cs2_tradeup.tui.demo_fixtures import (
    DEMO_REFERENCE_TIME,
    DEMO_SNAPSHOT_ID,
    seed_demo_ColdStart_workspace,
)
from cs2_tradeup.tui.renderers import (
    render_sku_card,
    render_step1_inventory,
    render_step2_contract,
    render_step3_valuation,
    render_step4_orders,
)
from cs2_tradeup.valuation.candidate_search import search_candidate_recipes


def cmd_audit(console: Console) -> int:
    dd = DataDictionary.load()
    rep = audit_dictionary(dd)
    tbl = Table(title="五张原始 CSV 静态字典核查报告")
    tbl.add_column("核查项", style="cyan")
    tbl.add_column("实测结果", style="bold")
    tbl.add_column("状态与说明")

    tbl.add_row("字典组合 SHA-256 指纹", rep.fingerprint[:24] + "...", "用于数据库与配方版本绑定")
    tbl.add_row(
        "五表精确行数",
        f"{rep.painted_row_count} / {rep.vanilla_row_count} / {rep.star_mapping_row_count} / {rep.primary_key_row_count} / {rep.collection_detail_row_count}",
        "与《重构数据层》完全一致",
    )
    tbl.add_row(
        "CSQAQ 编号双向对齐",
        f"{rep.painted_csqaq_id_count} + {rep.vanilla_csqaq_id_count} = {rep.pk_csqaq_id_count}",
        "零差集通过" if rep.csqaq_alignment_exact else "存在偏差",
    )
    tbl.add_row("仅 BUFF 有号特殊单款", f"{len(rep.buff_only_skus)} 款", "已标记禁止混入跨平台比价")
    tbl.add_row("uu_goods == '0' 记录", f"{len(rep.uu_zero_skus)} 款", "保留原始字符串，不合并")
    tbl.add_row("具备 CSQAQ 号但缺 ECO 号", f"{len(rep.missing_eco_with_csqaq_skus)} 款", "跳过 ECO 平台寻址")
    tbl.add_row(
        "猎杀者武器箱 ★ 池差异",
        f"★映射表 {rep.huntsman_star_map_count} 种 vs 细表 {rep.huntsman_detail_count} 种",
        "按 ★ 映射表建池并附清单待核提示",
    )
    tbl.add_row(
        "跨类别 min/max_float 不一致",
        f"{len(rep.float_discrepancies)} 处",
        "保留原始值；默认对齐同涂装普通款区间并标待核",
    )
    console.print(tbl)
    return 0


def cmd_lookup(
    console: Console,
    query: Optional[str],
    buff_id: Optional[str],
    csqaq_id: Optional[str],
    star_cases: Optional[str],
) -> int:
    dd = DataDictionary.load()
    if star_cases:
        parts = [p.strip() for p in star_cases.replace("｜", "|").split("|", 1)]
        stype = parts[0]
        nick = parts[1] if len(parts) == 2 else ""
        cases = dd.get_cases_for_star_item(stype, nick)
        if not cases:
            console.print(f"[red]未查到刀具或手套跨箱记录: {star_cases}[/red]")
            return 1
        console.print(
            Panel(
                "\n".join(f"{i}. {c}" for i, c in enumerate(cases, start=1)),
                title=f"★ 归属武器箱列表：{star_cases}（共 {len(cases)} 个箱子）",
                border_style="magenta",
            )
        )
        return 0

    sku = None
    if buff_id:
        sku = dd.lookup_sku_by_platform_id(Platform.BUFF, buff_id)
    elif csqaq_id:
        sku = dd.lookup_sku_by_platform_id(Platform.CSQAQ, csqaq_id)
    elif query:
        sku = dd.lookup_sku_by_full_name(query) or dd.skus_by_hash_name.get(query.strip())

    if sku is None:
        console.print("[red]未找到对应单款，请核对完整名称或商品号。[/red]")
        return 1
    render_sku_card(console, sku, dd)
    return 0


def cmd_showcase(console: Console, db_path: str) -> int:
    """一次性在终端按顺序完整输出《接手需求》四步闭环离线复算结果。"""
    dd = DataDictionary.load()
    repo = TradeUpRepository(db_path)
    cond = seed_demo_ColdStart_workspace(repo, dd)

    # 步骤 1：识别材料（含 BUFF 1133097 查询示例 + 合成库存快照逐件资格诊断）
    sample_sku = dd.lookup_sku_by_platform_id(Platform.BUFF, "1133097")
    if sample_sku is not None:
        render_sku_card(console, sample_sku, dd)
    inv_res = repo.list_snapshot_inventory(
        DEMO_SNAPSHOT_ID, dd, reference_time=DEMO_REFERENCE_TIME
    )
    render_step1_inventory(console, inv_res, DEMO_SNAPSHOT_ID)

    # 步骤 2 & 步骤 3：本地候选查询（2021 殒命大厦 2 件已持有 + 8 件补买，固定样例价格）
    hits = search_candidate_recipes(
        dd, repo, cond, snapshot_id=DEMO_SNAPSHOT_ID, include_over_budget=True
    )
    hit = hits[0]
    render_step2_contract(console, hit.valuation.contract, show_boundary_hints=True)
    render_step3_valuation(console, hit.valuation, expand_formulas=True)

    # 步骤 4：采纳冻结该候选版本并认领占用已持有的 2 件 FN57 实物
    existing_order = repo.conn.execute(
        "SELECT COUNT(*) FROM purchase_orders WHERE order_id = 'ORD-DEMO-001'"
    ).fetchone()[0]
    if existing_order == 0:
        repo.adopt_recipe_as_purchase_order(
            order_id="ORD-DEMO-001",
            recipe_version_id=hit.recipe_version_id,
            adopted_at="2026-12-18T12:05:00+08:00",
            claimed_assets=[r.asset for r in hit.used_inventory_assets],
            review_notes="冷启动离线验收采纳快照（占用 2 件已持有 FN57）",
        )
    render_step4_orders(console, repo)
    repo.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cs2-forge",
        description="CS2 Trade-Up Forge — 离线精确复算、库存核对与本地 TUI 决策系统",
    )
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("audit", help="核查五张原始 CSV 字典表完整性、特殊来源与异常行号")

    p_lookup = sub.add_parser("lookup", help="从完整名称、商品号反查三层属性或查刀具/手套归属武器箱")
    p_lookup.add_argument("query", nargs="?", default=None, help="完整名称或英文市场名")
    p_lookup.add_argument("--buff", default=None, help="按 BUFF 商品号查询（如 1133097）")
    p_lookup.add_argument("--csqaq", default=None, help="按 CSQAQ 商品号查询（如 24976）")
    p_lookup.add_argument(
        "--star-cases",
        default=None,
        help="查询刀具或手套归属的所有武器箱，如 'M9 刺刀' 或 '运动手套（★）|迈阿密风云'",
    )

    p_show = sub.add_parser("showcase", help="按四步顺序离线输出完整冷启动配方复算与决策报告")
    p_show.add_argument("--db", default=":memory:", help="SQLite 业务库路径（默认内存库，可传文件路径备份）")

    p_tui = sub.add_parser("tui", help="启动原版风格轻量终端工作台（等价 ./run.sh 或 run.ps1）")
    p_tui.add_argument("--db", default="forge.db", help="SQLite 业务库路径（默认 forge.db）")
    p_tui.add_argument("--inventory", action="store_true", help="直接进入只读库存核对面板")
    p_tui.add_argument("--no-clear", action="store_true", help="不顶屏，保留完整平铺历史")
    p_tui.add_argument("--no-color", action="store_true", help="关闭 ANSI 颜色")

    p_web = sub.add_parser("web", help="启动独立现代 Web 前端界面与本地 REST API 服务")
    p_web.add_argument("--db", default="forge.db", help="共享 SQLite 业务库路径（默认 forge.db）")
    p_web.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    p_web.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    p_web.add_argument(
        "--open-browser",
        action="store_true",
        help="服务启动后自动用系统默认浏览器打开本地工作台",
    )

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    console = Console()

    if args.command == "audit":
        return cmd_audit(console)
    if args.command == "lookup":
        return cmd_lookup(
            console,
            query=args.query,
            buff_id=args.buff,
            csqaq_id=args.csqaq,
            star_cases=args.star_cases,
        )
    if args.command == "tui":
        launch_tui(
            db_path=args.db,
            inventory_only=args.inventory,
            no_clear=args.no_clear,
            no_color=args.no_color,
        )
        return 0
    if args.command in ("web", "serve"):
        from cs2_tradeup.web.server import run_web_server

        run_web_server(
            host=args.host,
            port=args.port,
            db_path=args.db,
            open_browser=bool(getattr(args, "open_browser", False)),
        )
        return 0
    if args.command == "showcase" or args.command is None:
        db_target = getattr(args, "db", ":memory:")
        return cmd_showcase(console, db_path=db_target)

    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
