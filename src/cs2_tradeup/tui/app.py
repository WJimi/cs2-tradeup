"""本地终端交互工作台（自动适配 Textual 全屏 TUI 或零额外依赖的 Rich 交互工作台）。"""

from __future__ import annotations

import uuid
from decimal import Decimal
from pathlib import Path

from rich.console import Console
from rich.panel import Panel
from rich.prompt import Prompt

from cs2_tradeup.dictionary.audit import audit_dictionary
from cs2_tradeup.dictionary.loader import DataDictionary
from cs2_tradeup.domain import Platform
from cs2_tradeup.engine.contract import MaterialSlot, evaluate_tradeup_contract
from cs2_tradeup.storage.repository import TradeUpRepository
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


def run_rich_interactive_workbench(db_path: str | Path = ":memory:") -> None:
    """运行零外部安装依赖的 Rich 四步交互式本地终端工作台。"""
    console = Console()
    console.print("[bold cyan]正在加载五张原始 CSV 静态字典与核验 SHA-256 指纹...[/bold cyan]")
    dd = DataDictionary.load()
    repo = TradeUpRepository(db_path)
    default_cond = seed_demo_ColdStart_workspace(repo, dd)
    last_hits = search_candidate_recipes(
        dd, repo, default_cond, snapshot_id=DEMO_SNAPSHOT_ID, include_over_budget=True
    )

    console.print(
        Panel(
            f"字典指纹：[green]{dd.fingerprint[:16]}...[/green] ｜ "
            f"已加载单款：[bold]{len(dd.skus_by_id):,}[/bold] ｜ "
            f"业务库：[bold]{db_path}[/bold]\n"
            "工作台严格按《接手需求》四步顺序组织：\n"
            "  [1] 识别材料（字典反查 / ★刀套跨箱归属 / 库存逐件资格诊断）\n"
            "  [2] 独立计算（输入配方脱离行情复算合法产物、概率拆解、磨损与替换跨档临界值）\n"
            "  [3] 辅助决策（预算与补买现金核对、扣费收益、缺价保护与数字公式展开）\n"
            "  [4] 跟踪结果（采纳当前候选冻结版本与单件占用、查看采购清单）\n"
            "  [5] 查看五张字典预审报告（27 缺号 / 17 零号 / 猎杀者差异 / 384 跨类别磨损区间异常）\n"
            "  [q] 退出工作台",
            title="[bold]CS2 Trade-Up Forge｜本地离线复算与决策工作台[/bold]",
            border_style="cyan",
        )
    )

    while True:
        try:
            choice = Prompt.ask(
                "\n请选择工作台步骤",
                choices=["1", "2", "3", "4", "5", "q"],
                default="1",
            )
        except (EOFError, KeyboardInterrupt):
            break

        if choice == "q":
            break
        elif choice == "1":
            inv = repo.list_snapshot_inventory(
                DEMO_SNAPSHOT_ID, dd, reference_time=DEMO_REFERENCE_TIME
            )
            render_step1_inventory(console, inv, DEMO_SNAPSHOT_ID)
            q_str = Prompt.ask(
                "输入完整名称、BUFF 商品号（如 1133097）或输入刀名查跨箱（留空跳过）",
                default="",
            ).strip()
            if q_str:
                sku = dd.lookup_sku_by_full_name(q_str) or dd.lookup_sku_by_platform_id(
                    Platform.BUFF, q_str
                )
                if sku is not None:
                    render_sku_card(console, sku, dd)
                else:
                    cases = dd.get_cases_for_star_item(q_str)
                    if cases:
                        console.print(
                            Panel(
                                "、".join(cases),
                                title=f"★ 跨箱产出核对：{q_str} 共归属 {len(cases)} 个武器箱",
                                border_style="magenta",
                            )
                        )
                    else:
                        console.print(f"[yellow]未找到匹配项: {q_str}[/yellow]")
        elif choice == "2":
            dk = Prompt.ask(
                "输入材料有涂装字典键（默认演示 2021 殒命大厦 10 件 FN57|普通|坠落危险）",
                default="FN57|普通|坠落危险",
            ).strip()
            cnt = int(Prompt.ask("投入件数 (10 或 5)", default="10"))
            w_str = Prompt.ask("每件磨损值", default="0.20").strip()
            slots = [MaterialSlot(dict_key=dk, wear=w_str) for _ in range(cnt)]
            ev = evaluate_tradeup_contract(slots, dd)
            render_step2_contract(console, ev, show_boundary_hints=True)
        elif choice == "3":
            last_hits = search_candidate_recipes(
                dd,
                repo,
                default_cond,
                snapshot_id=DEMO_SNAPSHOT_ID,
                include_over_budget=True,
            )
            if not last_hits:
                console.print("[yellow]当前筛选条件下未找到可计算的候选配方。[/yellow]")
            else:
                render_step3_valuation(console, last_hits[0].valuation, expand_formulas=True)
        elif choice == "4":
            if last_hits:
                do_adopt = Prompt.ask(
                    f"是否采纳候选版本 {last_hits[0].recipe_version_id} 并认领占用库存实物？",
                    choices=["y", "n"],
                    default="n",
                )
                if do_adopt == "y":
                    oid = f"ORD-{uuid.uuid4().hex[:6].upper()}"
                    claimed = [r.asset for r in last_hits[0].used_inventory_assets]
                    try:
                        repo.adopt_recipe_as_purchase_order(
                            order_id=oid,
                            recipe_version_id=last_hits[0].recipe_version_id,
                            adopted_at="2026-12-18T12:05:00+08:00",
                            claimed_assets=claimed,
                            review_notes="TUI 手动采纳演示",
                        )
                        console.print(
                            f"[bold green]已生成采购单 {oid}，冻结当时配方与报价，并占用 {len(claimed)} 件库存实物！[/bold green]"
                        )
                    except Exception as exc:
                        console.print(f"[bold red]采纳失败：{exc}[/bold red]")
            render_step4_orders(console, repo)
        elif choice == "5":
            rep = audit_dictionary(dd)
            console.print(
                Panel(
                    f"• 五表行数：有涂装 {rep.painted_row_count} | 无涂装 {rep.vanilla_row_count} | "
                    f"★映射 {rep.star_mapping_row_count} | 主键 {rep.primary_key_row_count} | 细表 {rep.collection_detail_row_count}\n"
                    f"• CSQAQ 编号双向对齐：{rep.csqaq_alignment_exact}（15,212 + 40 = {rep.pk_csqaq_id_count}）\n"
                    f"• 仅 BUFF 有号单款：{len(rep.buff_only_skus)} 款（已从跨平台比价隔离）\n"
                    f"• uu_goods='0' 原值保留：{len(rep.uu_zero_skus)} 款 ｜ 有 CSQAQ 缺 ECO：{len(rep.missing_eco_with_csqaq_skus)} 款\n"
                    f"• 猎杀者武器箱 ★ 种数：★映射表 {rep.huntsman_star_map_count} 种 vs 收藏品细表 {rep.huntsman_detail_count} 种（已标待核）\n"
                    f"• 同涂装跨类别磨损区间不一致：{len(rep.float_discrepancies)} 处（269 行纪念品 + 115 行暗金刀，均已保留原值并记录行号）",
                    title="五张原始字典核查摘要",
                    border_style="magenta",
                )
            )

    repo.close()


def launch_tui(
    db_path: str | Path = "forge.db",
    inventory_only: bool = False,
    no_clear: bool = False,
    no_color: bool = False,
) -> None:
    """启动原版风格优化终端工作台（纯标准库实现，保留三行矩阵与两表一结论操作习惯）。"""
    from cs2_tradeup.tui.classic_shell import run_classic_shell

    run_classic_shell(
        db_path=db_path,
        inventory_only=inventory_only,
        no_clear=no_clear,
        no_color=no_color,
    )
