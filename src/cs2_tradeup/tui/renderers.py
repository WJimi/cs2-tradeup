"""本地 TUI 四步顺序展示渲染组件（基于 Rich 构建，严格按《接手需求》第二节四步顺序输出）。"""

from __future__ import annotations

from decimal import Decimal

from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from cs2_tradeup.dictionary.links import build_platform_links
from cs2_tradeup.dictionary.loader import DataDictionary
from cs2_tradeup.domain import MarketSku
from cs2_tradeup.engine.contract import ContractEvaluation
from cs2_tradeup.engine.eligibility import AssetEligibilityResult
from cs2_tradeup.storage.repository import TradeUpRepository
from cs2_tradeup.valuation.calculator import RecipeValuation


def render_sku_card(console: Console, sku: MarketSku, dictionary: DataDictionary) -> None:
    """渲染单款三层识别卡片（单种 / 单款 / 归属收藏品或跨箱列表 / 五平台直达链接）。"""
    pe = dictionary.get_paint_entry(sku.dict_key)
    colls = dictionary.get_collections_for_sku(sku)
    links = build_platform_links(sku)

    tbl = Table(show_header=False, box=box.SIMPLE, pad_edge=False)
    tbl.add_column("字段", style="bold cyan", width=18)
    tbl.add_column("内容")

    species_txt = (
        f"{sku.item_type}（原版无涂装）"
        if sku.is_vanilla
        else f"{sku.item_type} | {sku.nickname}  [dim](英文基准: {pe.english_species_name if pe else '-'})[/dim]"
    )
    tbl.add_row("层级 1 · 单种", species_txt)
    tbl.add_row("层级 2 · 单款", f"{sku.full_name}  [dim]({sku.market_hash_name})[/dim]")
    tbl.add_row("内部单款编号", sku.sku_id)
    tbl.add_row("类别 / 外观", f"{sku.category.value} / {sku.exterior.value if sku.exterior else '不适用'}")
    if pe is not None:
        range_txt = f"[{pe.raw_min_str}, {pe.raw_max_str}]"
        if pe.float_mismatch_with_normal:
            range_txt += (
                f"  [yellow]⚠ 与普通款真实区间 [{pe.canonical_min_float:g}, {pe.canonical_max_float:g}] 不一致（CSV 第 {pe.csv_line} 行待核）[/yellow]"
            )
        tbl.add_row("品质 / 整款磨损", f"{pe.rarity.value} / {range_txt}")
    else:
        tbl.add_row("品质 / 整款磨损", "非凡 / 原版刀磨损不适用")

    tbl.add_row(
        f"归属来源 ({len(colls)})",
        "、".join(colls) if colls else "[yellow]无归属记录[/yellow]",
    )
    if sku.is_buff_only:
        tbl.add_row("跨平台比价隔离", "[yellow]仅有 BUFF 商品号（27 款特殊项），不参与跨平台比价[/yellow]")
    for plat, url in links.items():
        pid = sku.valid_platform_id(plat)
        tbl.add_row(f"{plat.value} ({pid})", url)

    console.print(Panel(tbl, title="[bold]步骤 1A｜字典三层识别与跨箱/平台核对[/bold]", border_style="cyan"))


def render_step1_inventory(
    console: Console,
    inv_results: list[AssetEligibilityResult],
    snapshot_id: str,
) -> None:
    """步骤 1：识别材料（区分单种、单款、单件，核对个人库存状态、来源及不可选原因）。"""
    tbl = Table(
        title=f"步骤 1｜识别材料 — 库存快照 [{snapshot_id}] 逐件资格核对",
        box=box.ROUNDED,
        show_lines=True,
    )
    tbl.add_column("资产编号 (单件)", style="bold")
    tbl.add_column("单款完整名称")
    tbl.add_column("来源收藏品")
    tbl.add_column("模板 / 精确磨损")
    tbl.add_column("持有成本", justify="right")
    tbl.add_column("汰换资格")
    tbl.add_column("判定依据与不可选原因")

    for r in inv_results:
        a = r.asset
        wear_str = "-"
        if a.paint_wear_hex and a.paint_wear is not None:
            wear_str = f"seed={a.paint_seed or '-'}\n{a.paint_wear_hex} ({a.paint_wear:.8f})"
        elif a.paint_wear is not None:
            wear_str = f"seed={a.paint_seed or '-'} / {a.paint_wear:.6f}"
        cost_str = f"¥{a.acquired_cost:.2f}" if a.acquired_cost is not None else "待核"
        badge = "[bold green]✔ 可选[/bold green]" if r.eligible else f"[bold red]✘ {r.code.value}[/bold red]"
        tbl.add_row(
            f"{a.source}:{a.asset_id}",
            a.full_name or (r.resolved_sku.full_name if r.resolved_sku else a.dict_key or "-"),
            r.collection or "（无/跨箱★）",
            wear_str,
            cost_str,
            badge,
            r.reason,
        )
    console.print(tbl)


def render_step2_contract(
    console: Console,
    contract: ContractEvaluation,
    show_boundary_hints: bool = True,
) -> None:
    """步骤 2：独立计算（无需行情即可列全合法产物、来源概率拆解、磨损预测与跨档替换临界值）。"""
    if not contract.valid:
        err_txt = "\n".join(f"• {e}" for e in contract.errors)
        console.print(
            Panel(
                f"[bold red]配方校验未通过：[/bold red]\n{err_txt}",
                title="步骤 2｜独立计算（校验拒绝）",
                border_style="red",
            )
        )
        return

    avg_txt = (
        f"{contract.average_normalized_wear:.8f}"
        if contract.average_normalized_wear is not None
        else f"区间 [{contract.normalized_wear_interval[0]:.4f}, {contract.normalized_wear_interval[1]:.4f}]（缺精确磨损）"
    )
    header = (
        f"模式：[bold]{contract.contract_type}[/bold] ｜ 投入品质：[cyan]{contract.input_rarity.value}[/cyan] "
        f"→ 产出品质：[magenta]{contract.output_rarity.value}[/magenta]（{contract.output_category.value}）｜ "
        f"平均归一化磨损：[bold yellow]{avg_txt}[/bold yellow] ｜ "
        f"总概率：[bold green]{contract.total_probability} (100.00%)[/bold green]"
    )

    out_tbl = Table(
        title="步骤 2｜独立计算 — 合法产物池、来源权重拆解与预测磨损（无行情亦可独立复算）",
        box=box.ROUNDED,
        show_lines=True,
    )
    out_tbl.add_column("可能产物 (单款)", style="bold")
    out_tbl.add_column("整款磨损区间", justify="center")
    out_tbl.add_column("来源权重 → 池内分配 → 合计依据")
    out_tbl.add_column("精确概率", justify="right", style="bold green")
    out_tbl.add_column("预测磨损 (未四舍五入分档)", justify="right")
    out_tbl.add_column("外观档位", justify="center")

    for o in contract.outcomes:
        contrib_lines = [
            f"{c.collection}: ({c.input_count}/{c.total_inputs}) ÷ {c.pool_size} = {c.contribution} ({c.contribution_pct:.2f}%)"
            for c in o.source_contributions
        ]
        rng_str = (
            "不适用（原版刀）"
            if o.spec.is_vanilla
            else f"[{o.target_min_float:g}, {o.target_max_float:g}]"
        )
        wear_str = (
            "留空"
            if o.spec.is_vanilla
            else (
                f"{o.predicted_wear:.6f}"
                if o.predicted_wear is not None
                else f"[{o.wear_range_estimate[0]:.4f}, {o.wear_range_estimate[1]:.4f}]"
            )
        )
        ext_str = o.exterior.value if o.exterior else ("-" if o.spec.is_vanilla else "待定")
        out_tbl.add_row(
            o.display_name,
            rng_str,
            "\n".join(contrib_lines),
            f"{o.probability} ({o.probability_pct:.2f}%)",
            wear_str,
            ext_str,
        )

    console.print(Panel(header, title="步骤 2｜配方独立复算摘要", border_style="green"))
    console.print(out_tbl)

    if show_boundary_hints:
        hints_shown = []
        for o in contract.outcomes:
            for h in o.boundary_hints[:2]:
                hints_shown.append((o.display_name, h))
        if hints_shown:
            htbl = Table(
                title="用户故事 #7｜单件材料替换跨外观分界临界磨损提示（前排样本）",
                box=box.SIMPLE_HEAD,
            )
            htbl.add_column("目标产物")
            htbl.add_column("分界线", justify="right")
            htbl.add_column("方向")
            htbl.add_column("单件替换结论与临界磨损")
            for dname, h in hints_shown[:6]:
                dir_txt = "升档优化" if h.direction == "upgrade_better" else "放宽省成本"
                htbl.add_row(dname, str(h.target_boundary), dir_txt, h.explanation)
            console.print(htbl)


def render_step3_valuation(
    console: Console,
    valuation: RecipeValuation,
    expand_formulas: bool = True,
) -> None:
    """步骤 3：辅助决策（补买需求、扣费净回款、保本概率、未定价隔离、7天冷却与数字依据展开）。"""
    req_tbl = Table(
        title="步骤 3A｜材料库存核销与待补现金明细",
        box=box.ROUNDED,
    )
    req_tbl.add_column("行号", justify="right")
    req_tbl.add_column("来源收藏品")
    req_tbl.add_column("材料规格")
    req_tbl.add_column("需求件数", justify="right")
    req_tbl.add_column("已持有可用", justify="right", style="green")
    req_tbl.add_column("他单占用", justify="right", style="yellow")
    req_tbl.add_column("需补买", justify="right", style="cyan")
    req_tbl.add_column("补买参考单价", justify="right")
    req_tbl.add_column("待补现金小计", justify="right", style="bold")

    for r in valuation.requirements:
        req_tbl.add_row(
            str(r.req_line_no),
            r.collection,
            r.representative_sku.full_name if r.representative_sku else r.dict_key,
            str(r.required_count),
            str(r.owned_used_count),
            str(r.claimed_by_other_orders_count),
            str(r.need_buy_count),
            f"¥{r.reference_buy_unit_price:.2f}" if r.reference_buy_unit_price is not None else "缺价",
            f"¥{r.cash_topup_subtotal:.2f}" if r.cash_topup_subtotal is not None else "待定",
        )
    console.print(req_tbl)

    val_tbl = Table(
        title=f"步骤 3B｜产物平台报价、扣费净回款与流动性核对（计价平台: {valuation.pricing_platform.value}，费率: {valuation.seller_fee_rate*100:.2f}%）",
        box=box.ROUNDED,
        show_lines=True,
    )
    val_tbl.add_column("可能产物")
    val_tbl.add_column("概率", justify="right")
    val_tbl.add_column("平台商品号 / 采集时间")
    val_tbl.add_column("在售量 / 成交量", justify="right")
    val_tbl.add_column("参考售价", justify="right")
    val_tbl.add_column("扣费净回款", justify="right", style="bold")
    val_tbl.add_column("保本判定 / 跨平台状态")

    for vo in valuation.valued_outcomes:
        sku = vo.outcome.sku
        pid = sku.valid_platform_id(vo.pricing_platform) if sku else None
        q = vo.primary_quote
        q_meta = f"ID={pid or '无'}\n{q.quoted_at if q else '-'}"
        depth_str = (
            f"在售 {q.on_sale_count if q and q.on_sale_count is not None else '-'} / "
            f"成交 {q.recent_turnover if q and q.recent_turnover is not None else '-'}"
        )
        if vo.is_priced and vo.reference_ask_price is not None and vo.net_payout is not None:
            ask_str = f"¥{vo.reference_ask_price:.2f}"
            net_str = f"¥{vo.net_payout:.2f}"
            be_str = (
                "[green]≥ 总成本 (保本)[/green]"
                if vo.meets_breakeven
                else "[red]< 总成本 (亏损)[/red]"
            )
        else:
            ask_str = "[yellow]未定价[/yellow]"
            net_str = "[yellow]待定[/yellow]"
            be_str = f"[yellow]{vo.missing_price_reason}[/yellow]"

        if vo.excluded_from_cross_platform:
            be_str += "\n[dim]（仅BUFF号/无跨平台比价）[/dim]"
        elif len(vo.cross_platform_quotes) > 1:
            others = [
                f"{p.value}:¥{cq.lowest_ask:.2f}"
                for p, cq in vo.cross_platform_quotes.items()
                if p != vo.pricing_platform and cq.lowest_ask is not None
            ]
            if others:
                be_str += "\n[dim]跨平台: " + ", ".join(others) + "[/dim]"

        val_tbl.add_row(
            vo.outcome.display_name,
            f"{vo.outcome.probability_pct:.2f}%",
            q_meta,
            depth_str,
            ask_str,
            net_str,
            be_str,
        )
    console.print(val_tbl)

    summary_lines = [
        f"• 材料总成本：[bold]¥{valuation.total_cost:.2f}[/bold]（已持有成本 ¥{valuation.owned_cost:.2f} + 待补现金 ¥{valuation.cash_topup_needed:.2f}）"
        if valuation.total_cost is not None and valuation.cash_topup_needed is not None
        else "• 材料总成本：[yellow]待定（缺材料报价）[/yellow]",
    ]
    if valuation.cash_budget is not None and valuation.cash_budget_shortfall is not None:
        if valuation.within_cash_budget:
            summary_lines.append(f"• 补买预算核对：[green]补买预算 ¥{valuation.cash_budget:.2f} 充足[/green]")
        else:
            summary_lines.append(
                f"• 补买预算核对：[bold red]补买预算 ¥{valuation.cash_budget:.2f} 不足，明确差 ¥{valuation.cash_budget_shortfall:.2f}[/bold red]"
            )

    if valuation.complete_pricing and valuation.expected_net_profit is not None:
        roi_str = f"{valuation.roi_pct:.2f}%" if valuation.roi_pct is not None else "不适用"
        summary_lines.append(
            f"• 预计净回款：[bold]¥{valuation.expected_net_payout:.2f}[/bold] ｜ "
            f"预计净收益：[bold green]¥{valuation.expected_net_profit:.2f}[/bold green] ｜ "
            f"投资回报率 (ROI)：[bold]{roi_str}[/bold] ｜ "
            f"保本概率：[bold cyan]{valuation.breakeven_probability_pct:.2f}%[/bold cyan]"
        )
    else:
        summary_lines.append(
            f"• 完整性保护：[bold yellow]未定价概率占 {valuation.unpriced_probability_pct:.2f}% — 严禁分摊概率，完整收益与保本结论待定[/bold yellow]"
        )

    summary_lines.append(
        f"• 资金占用与变现：预计冷却解锁时间 [cyan]{valuation.cooldown_unlock_at}[/cyan] ｜ 成交等待估计：{valuation.estimated_exit_wait_desc}"
    )

    if expand_formulas:
        summary_lines.append("\n[bold underline]数字复算依据展开：[/bold underline]")
        for k, expr in valuation.formula_breakdown.items():
            summary_lines.append(f"  - [cyan]{k}[/cyan]: {expr}")

    console.print(
        Panel(
            "\n".join(summary_lines),
            title="步骤 3C｜辅助决策总览与每个数字的复算依据（样例价格演示，非实盘获利承诺）",
            border_style="yellow",
        )
    )


def render_step4_orders(console: Console, repo: TradeUpRepository) -> None:
    """步骤 4：跟踪结果（展示已采纳冻结的采购清单、单件实物占用状态与实盘复盘槽位）。"""
    rows = repo.conn.execute(
        """
        SELECT po.*,
               (SELECT COUNT(*) FROM purchase_asset_claims pac WHERE pac.order_id = po.order_id AND pac.is_active = 1) AS active_claims
        FROM purchase_orders po
        ORDER BY po.adopted_at DESC
        """
    ).fetchall()

    tbl = Table(
        title="步骤 4｜跟踪结果 — 已采纳采购清单（冻结采纳时配方版本与报价，隔离后续价格波动）",
        box=box.ROUNDED,
    )
    tbl.add_column("采购单号", style="bold")
    tbl.add_column("绑定配方版本")
    tbl.add_column("采纳时间 (adopted_at)")
    tbl.add_column("冻结总成本 / 待补现金", justify="right")
    tbl.add_column("冻结预计净收益 / 保本率", justify="right")
    tbl.add_column("当前占用实物数", justify="right")
    tbl.add_column("实盘复盘 (实付 / 成交时间 / 净回款)")

    if not rows:
        console.print(Panel("[dim]当前暂无已采纳的采购清单。[/dim]", title="步骤 4｜跟踪结果"))
        return

    for r in rows:
        frozen_profit = (
            f"¥{Decimal(r['frozen_expected_profit']):.2f} / {Decimal(r['frozen_breakeven_prob']):.2f}%"
            if r["frozen_expected_profit"] is not None and r["frozen_breakeven_prob"] is not None
            else "含缺价待定"
        )
        if r["status"] == "completed" and r["actual_net_proceeds"] is not None:
            review_str = (
                f"实付 ¥{Decimal(r['actual_paid_total']):.2f} | {r['settled_at']} | "
                f"实收 ¥{Decimal(r['actual_net_proceeds']):.2f}"
            )
        else:
            review_str = f"[cyan]{r['status']}[/cyan]（待合成/出售后录入复盘）"

        tbl.add_row(
            r["order_id"],
            r["recipe_version_id"],
            r["adopted_at"],
            f"¥{Decimal(r['frozen_total_cost']):.2f} / ¥{Decimal(r['frozen_cash_topup']):.2f}",
            frozen_profit,
            str(r["active_claims"]),
            review_str,
        )
    console.print(tbl)
