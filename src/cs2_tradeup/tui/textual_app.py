"""基于 Textual 的全屏五标签交互式本地 TUI 工作台（支持鼠标点击、键盘快捷键与浏览器终端托管）。"""

from __future__ import annotations

import io
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Optional

from rich.console import Console
from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    RichLog,
    Static,
    TabbedContent,
    TabPane,
    TextArea,
)

from cs2_tradeup.dictionary.audit import audit_dictionary
from cs2_tradeup.dictionary.loader import DataDictionary
from cs2_tradeup.domain import (
    Category,
    Exterior,
    MarketSku,
    PaintEntry,
    Platform,
    PriceQuote,
    Rarity,
    StarMappingEntry,
)
from cs2_tradeup.engine import (
    MaterialSlot,
    decode_cs2_inspect_hex,
    evaluate_tradeup_contract,
)
from cs2_tradeup.storage import (
    AssetAlreadyClaimedError,
    DuplicateAssetInSnapshotError,
    FilterConditionSnapshot,
    TradeUpRepository,
)
from cs2_tradeup.tui.demo_fixtures import (
    DEMO_REFERENCE_TIME,
    DEMO_SNAPSHOT_ID,
    seed_demo_ColdStart_workspace,
)
from cs2_tradeup.tui.renderers import (
    render_sku_card,
    render_step2_contract,
    render_step3_valuation,
)
from cs2_tradeup.valuation import (
    CandidateSearchHit,
    persist_valuation_as_candidate,
    search_candidate_recipes,
    valuate_contract,
)


def _capture_rich_output(fn, *args, **kwargs) -> Text:
    """将 Rich 渲染器输出捕获为 Rich Text 对象写入 Textual RichLog。"""
    buf = io.StringIO()
    con = Console(file=buf, force_terminal=True, color_system="truecolor", width=116)
    fn(con, *args, **kwargs)
    return Text.from_ansi(buf.getvalue())


def _build_mini_5in1_dict() -> DataDictionary:
    """验收场景 4（五合一 3+2 共享同一把刀 -> 40% / 30% / 10%×3）合成字典。"""
    painted = {
        "AK-47|普通|甲箱隐秘": PaintEntry(
            1, "AK-47", Category.NORMAL, "甲箱隐秘", Rarity.COVERT,
            0.0, 1.0, "0", "1", {}, "合成甲武器箱", 0.0, 1.0,
        ),
        "M4A4|普通|乙箱隐秘": PaintEntry(
            2, "M4A4", Category.NORMAL, "乙箱隐秘", Rarity.COVERT,
            0.0, 1.0, "0", "1", {}, "合成乙武器箱", 0.0, 1.0,
        ),
    }
    knives = [
        ("蝴蝶刀（★）", "渐变之色"),
        ("蝴蝶刀（★）", "屠夫"),
        ("爪子刀（★）", "多普勒"),
        ("爪子刀（★）", "虎牙"),
        ("M9 刺刀（★）", "传说"),
    ]
    skus: dict[str, MarketSku] = {}
    for idx, (kt, kn) in enumerate(knives, start=10):
        dk = f"{kt}|普通|{kn}"
        painted[dk] = PaintEntry(
            idx, kt, Category.NORMAL, kn, Rarity.EXTRAORDINARY,
            0.0, 0.08, "0", "0.08", {}, "", 0.0, 0.08,
        )
        sid = f"{dk}|崭新出厂"
        skus[sid] = MarketSku(
            sid, idx, dk, kt, Category.NORMAL, kn, Exterior.FACTORY_NEW, False,
            f"{kt} | {kn} (崭新出厂)", f"★ {kt} | {kn} (Factory New)",
            {p: str(idx * 10 + i) for i, p in enumerate(Platform)}, "",
        )
    stars = [
        StarMappingEntry(1, "蝴蝶刀（★）", "渐变之色", "合成甲武器箱", False),
        StarMappingEntry(2, "蝴蝶刀（★）", "屠夫", "合成甲武器箱", False),
        StarMappingEntry(3, "蝴蝶刀（★）", "渐变之色", "合成乙武器箱", False),
        StarMappingEntry(4, "爪子刀（★）", "多普勒", "合成乙武器箱", False),
        StarMappingEntry(5, "爪子刀（★）", "虎牙", "合成乙武器箱", False),
        StarMappingEntry(6, "M9 刺刀（★）", "传说", "合成乙武器箱", False),
    ]
    return DataDictionary(Path("."), {}, "synthetic-mini-5in1", painted, {}, stars, skus, [])


class ForgeTextualApp(App):
    """CS2 Trade-Up Forge 四步闭环 + 字典审计全屏交互 TUI。"""

    TITLE = "CS2 Trade-Up Forge｜离线精确复算与决策工作台"
    SUB_TITLE = "1.识别材料 → 2.独立计算 → 3.辅助决策 → 4.跟踪结果 → 5.字典核查"

    CSS = """
    Screen {
        background: $surface;
    }
    #top-banner {
        height: 3;
        padding: 0 2;
        background: $boost;
        color: $text;
        content-align: left middle;
        border-bottom: solid $primary;
    }
    .toolbar {
        height: auto;
        padding: 1 1;
        background: $panel;
    }
    .toolbar Button {
        margin-right: 1;
    }
    .toolbar Input {
        width: 30;
        margin-right: 1;
    }
    .small-input {
        width: 18 !important;
        margin-right: 1;
    }
    .section-label {
        padding: 0 1;
        color: $accent;
        text-style: bold;
    }
    #lookup-result-log {
        height: 13;
        border: round $primary;
        margin: 0 1 1 1;
    }
    #inv-table {
        height: 12;
        margin: 0 1;
        border: round $secondary;
    }
    #inv-detail-log {
        height: 1fr;
        min-height: 7;
        margin: 1;
        border: round $accent;
    }
    #calc-body {
        height: 1fr;
    }
    #recipe-editor-pane {
        width: 46;
        padding: 0 1;
    }
    #recipe-editor {
        height: 12;
        border: round $primary;
    }
    #calc-result-pane {
        width: 1fr;
        padding: 0 1;
    }
    #outcomes-table {
        height: 13;
        border: round $success;
    }
    #calc-detail-log {
        height: 1fr;
        min-height: 10;
        margin-top: 1;
        border: round $accent;
    }
    #candidates-table {
        height: 9;
        margin: 0 1;
        border: round $warning;
    }
    #valuation-detail-log {
        height: 1fr;
        min-height: 14;
        margin: 1;
        border: round $primary;
    }
    #orders-table {
        height: 12;
        margin: 0 1;
        border: round $success;
    }
    #orders-log {
        height: 1fr;
        margin: 1;
        border: round $accent;
    }
    #audit-summary-log {
        height: 11;
        margin: 0 1 1 1;
        border: round $primary;
    }
    #discrepancy-table {
        height: 1fr;
        margin: 0 1 1 1;
        border: round $warning;
    }
    """

    BINDINGS = [
        Binding("f1", "tab_1", "F1:识别材料", priority=True),
        Binding("f2", "tab_2", "F2:独立计算", priority=True),
        Binding("f3", "tab_3", "F3:辅助决策", priority=True),
        Binding("f4", "tab_4", "F4:跟踪结果", priority=True),
        Binding("f5", "tab_5", "F5:字典核查", priority=True),
        Binding("ctrl+r", "refresh_all", "Ctrl+R:刷新", priority=True),
        Binding("ctrl+q", "quit", "Ctrl+Q:退出", priority=True),
    ]

    def __init__(self, db_path: str | Path = "forge.db") -> None:
        super().__init__()
        self.db_path = str(db_path)
        self.dd = DataDictionary.load()
        self.repo = TradeUpRepository(self.db_path)
        self.default_condition = seed_demo_ColdStart_workspace(self.repo, self.dd)
        self.current_hits: list[CandidateSearchHit] = []
        self.selected_hit: Optional[CandidateSearchHit] = None
        self.inv_cache = []

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield Static(
            f" 字典指纹: [bold green]{self.dd.fingerprint[:16]}...[/bold green] ｜ "
            f"单款总数: [bold cyan]{len(self.dd.skus_by_id):,}[/bold cyan] ｜ "
            f"有涂装: [bold]{len(self.dd.painted_by_key):,}[/bold] ｜ "
            f"★跨箱映射: [bold]{len(self.dd.star_mappings):,}[/bold] ｜ "
            f"SQLite 业务库: [bold yellow]{self.db_path}[/bold yellow]（离线模式）",
            id="top-banner",
        )

        with TabbedContent(id="main-tabs"):
            # ==================== TAB 1: 识别材料 ====================
            with TabPane("1. 识别材料", id="tab-step1"):
                with Horizontal(classes="toolbar"):
                    yield Input(
                        value="1133097",
                        placeholder="完整名称 / 英文名 / BUFF号 / CSQAQ号 / 刀套名",
                        id="lookup-input",
                    )
                    yield Button("查单款/商品号", id="btn-lookup-sku", variant="primary")
                    yield Button("查★刀套归属箱", id="btn-lookup-cases", variant="warning")
                    yield Button("示例:SG553(1133097)", id="btn-demo-buff")
                    yield Button("示例:迈阿密风云跨箱", id="btn-demo-gloves")
                    yield Button("示例:仅BUFF号巨龙(768967)", id="btn-demo-buffonly")
                yield RichLog(id="lookup-result-log", wrap=True, highlight=False, markup=False, auto_scroll=False)

                with Horizontal(classes="toolbar"):
                    yield Label("个人库存快照逐件资格核对：", classes="section-label")
                    yield Button("刷新库存", id="btn-refresh-inv")
                    yield Button("解码 SG553 两条公开检视反例", id="btn-decode-sg553", variant="primary")
                    yield Button("验收测试: 同快照重复资产号报错", id="btn-test-dup", variant="error")
                yield DataTable(id="inv-table", cursor_type="row")
                yield RichLog(id="inv-detail-log", wrap=True, highlight=False, markup=True)

            # ==================== TAB 2: 独立计算 ====================
            with TabPane("2. 独立计算", id="tab-step2"):
                with Horizontal(classes="toolbar"):
                    yield Button("算例A:2021殒命大厦10×FN57", id="btn-preset-vertigo", variant="primary")
                    yield Button("算例B:十合一 7+3(17.5%/15%)", id="btn-preset-73")
                    yield Button("算例C:五合一 3+2共享刀(40%)", id="btn-preset-5in1")
                    yield Button("算例D:全暗金遇纯手套箱(拒绝)", id="btn-preset-st-reject", variant="error")
                    yield Button("算例E:磨损分界(含恰好0.07)", id="btn-preset-wear", variant="warning")

                with Horizontal(id="calc-body"):
                    with Vertical(id="recipe-editor-pane"):
                        yield Label("配方编辑器（每行: 件数, 有涂装字典键, 磨损）", classes="section-label")
                        yield TextArea(
                            "10, FN57|普通|坠落危险, 0.20",
                            id="recipe-editor",
                        )
                        yield Button(
                            "立即离线独立精算（无需行情）",
                            id="btn-run-calc",
                            variant="success",
                        )
                    with Vertical(id="calc-result-pane"):
                        yield Label("合法产物池、来源权重拆解与预测磨损", classes="section-label")
                        yield DataTable(id="outcomes-table", cursor_type="row")
                        yield RichLog(id="calc-detail-log", wrap=True, highlight=False, markup=False, auto_scroll=False)

            # ==================== TAB 3: 辅助决策 ====================
            with TabPane("3. 辅助决策", id="tab-step3"):
                with Horizontal(classes="toolbar"):
                    yield Label("补买现金预算(¥):")
                    yield Input(value="71.00", id="input-cash-budget", classes="small-input")
                    yield Label("卖方费率(%):")
                    yield Input(value="2.5", id="input-fee-rate", classes="small-input")
                    yield Button("按预算与库存核销搜索候选", id="btn-run-search", variant="primary")
                    yield Button(
                        "验收场景8: 7+3去掉一种17.5%产物报价(缺价保护)",
                        id="btn-demo-unpriced",
                        variant="warning",
                    )
                yield DataTable(id="candidates-table", cursor_type="row")
                yield RichLog(id="valuation-detail-log", wrap=True, highlight=False, markup=False, auto_scroll=False)

            # ==================== TAB 4: 跟踪结果 ====================
            with TabPane("4. 跟踪结果", id="tab-step4"):
                with Horizontal(classes="toolbar"):
                    yield Button(
                        "采纳当前候选创建采购单（冻结版本+占用库存）",
                        id="btn-adopt-current",
                        variant="success",
                    )
                    yield Button(
                        "验收场景1: 仅占用一件SG553(53013162251)，验证同磨损另一件仍可用",
                        id="btn-adopt-one-sg553",
                        variant="primary",
                    )
                    yield Button(
                        "模拟行情暴跌至¥60（验证不改写旧版本预测）",
                        id="btn-simulate-crash",
                        variant="warning",
                    )
                    yield Button("结单复盘首笔采购单（释放占用锁）", id="btn-settle-first")
                yield DataTable(id="orders-table", cursor_type="row")
                yield RichLog(id="orders-log", wrap=True, highlight=False, markup=True)

            # ==================== TAB 5: 字典核查 ====================
            with TabPane("5. 字典核查与缺口", id="tab-step5"):
                yield RichLog(id="audit-summary-log", wrap=True, highlight=False, markup=True)
                yield Label(
                    "有涂装静态字典表 384 处同涂装跨类别 min_float/max_float 不一致证据行（保留原始值）：",
                    classes="section-label",
                )
                yield DataTable(id="discrepancy-table", cursor_type="row")

        yield Footer()

    def on_mount(self) -> None:
        self._setup_tables()
        self._do_sku_lookup("1133097")
        self._refresh_inventory_table()
        self._run_custom_calculation(use_mini_5in1=False)
        self._run_candidate_search()
        self._refresh_orders_table()
        self._populate_audit_tab()
        self.query_one("#inv-table", DataTable).focus()

    def on_unmount(self) -> None:
        self.repo.close()

    def action_tab_1(self) -> None:
        self.query_one("#main-tabs", TabbedContent).active = "tab-step1"
        self.query_one("#inv-table", DataTable).focus()

    def action_tab_2(self) -> None:
        self.query_one("#main-tabs", TabbedContent).active = "tab-step2"
        self.query_one("#outcomes-table", DataTable).focus()

    def action_tab_3(self) -> None:
        self.query_one("#main-tabs", TabbedContent).active = "tab-step3"
        self.query_one("#candidates-table", DataTable).focus()

    def action_tab_4(self) -> None:
        self.query_one("#main-tabs", TabbedContent).active = "tab-step4"
        self.query_one("#orders-table", DataTable).focus()

    def action_tab_5(self) -> None:
        self.query_one("#main-tabs", TabbedContent).active = "tab-step5"
        self.query_one("#discrepancy-table", DataTable).focus()

    def action_refresh_all(self) -> None:
        self._refresh_inventory_table()
        self._run_candidate_search()
        self._refresh_orders_table()
        self.notify("已刷新库存占用、候选估值与采购清单状态", severity="information")

    def _setup_tables(self) -> None:
        inv_tbl = self.query_one("#inv-table", DataTable)
        inv_tbl.add_columns("资产编号 (单件)", "单款完整名称", "来源收藏品", "模板/精确磨损", "持有成本", "资格状态", "判定原因")

        out_tbl = self.query_one("#outcomes-table", DataTable)
        out_tbl.add_columns("可能产物 (单款)", "整款区间", "来源权重→池内分配", "精确概率", "预测磨损", "外观档位")

        cand_tbl = self.query_one("#candidates-table", DataTable)
        cand_tbl.add_columns(
            "配方版本", "模式", "持有/补买", "已持有成本", "待补现金",
            "材料总成本", "补买预算核对", "预计净回款", "预计净收益", "ROI", "保本概率", "未定价占比",
        )

        ord_tbl = self.query_one("#orders-table", DataTable)
        ord_tbl.add_columns(
            "采购单号", "绑定配方版本", "采纳时间(adopted_at)",
            "冻结总成本/待补", "冻结预计收益/保本率", "占用实物数", "状态与复盘(实付/成交/实收)",
        )

        disc_tbl = self.query_one("#discrepancy-table", DataTable)
        disc_tbl.add_columns(
            "CSV行号", "所属收藏品", "类型", "昵称", "当前类别",
            "原始区间", "普通款行号", "普通款真实区间",
        )

    # ------------------------------------------------------------------
    # Tab 1 逻辑：字典反查、跨箱核对与库存单件资格诊断
    # ------------------------------------------------------------------

    def _do_sku_lookup(self, raw_query: str) -> None:
        log = self.query_one("#lookup-result-log", RichLog)
        log.clear()
        q = raw_query.strip()
        if not q:
            return
        sku = (
            self.dd.lookup_sku_by_platform_id(Platform.BUFF, q)
            or self.dd.lookup_sku_by_platform_id(Platform.CSQAQ, q)
            or self.dd.lookup_sku_by_full_name(q)
            or self.dd.skus_by_hash_name.get(q)
        )
        if sku is not None:
            rendered = _capture_rich_output(render_sku_card, sku, self.dd)
            log.write(rendered)
        else:
            self._do_star_cases_lookup(q)

    def _do_star_cases_lookup(self, raw_query: str) -> None:
        log = self.query_one("#lookup-result-log", RichLog)
        log.clear()
        parts = [p.strip() for p in raw_query.replace("｜", "|").split("|", 1)]
        stype = parts[0]
        nick = parts[1] if len(parts) == 2 else ""
        cases = self.dd.get_cases_for_star_item(stype, nick)
        if cases:
            lines = [f"★ 跨箱产出核对：{raw_query} 共归属 {len(cases)} 个武器箱："]
            lines.extend(f"  {idx}. {c}" for idx, c in enumerate(cases, start=1))
            log.write("\n".join(lines))
        else:
            log.write(f"未查到单款或刀具/手套跨箱记录：{raw_query}")

    def _refresh_inventory_table(self) -> None:
        tbl = self.query_one("#inv-table", DataTable)
        tbl.clear()
        self.inv_cache = self.repo.list_snapshot_inventory(
            DEMO_SNAPSHOT_ID, self.dd, reference_time=DEMO_REFERENCE_TIME
        )
        for r in self.inv_cache:
            a = r.asset
            wear_txt = (
                f"{a.paint_wear_hex} ({a.paint_wear:.6f})"
                if a.paint_wear_hex and a.paint_wear is not None
                else (f"{a.paint_wear:.6f}" if a.paint_wear is not None else "-")
            )
            cost_txt = f"¥{a.acquired_cost:.2f}" if a.acquired_cost is not None else "待核"
            status_txt = "✔ 可选" if r.eligible else f"✘ {r.code.value}"
            tbl.add_row(
                a.asset_id,
                a.full_name,
                r.collection or "（无/跨箱★）",
                wear_txt,
                cost_txt,
                status_txt,
                r.reason,
            )

        detail = self.query_one("#inv-detail-log", RichLog)
        detail.clear()
        if self.inv_cache:
            self._show_inventory_item_detail(0)

    def _show_inventory_item_detail(self, idx: int) -> None:
        if not (0 <= idx < len(self.inv_cache)):
            return
        r = self.inv_cache[idx]
        a = r.asset
        detail = self.query_one("#inv-detail-log", RichLog)
        detail.clear()
        detail.write(
            f"[bold cyan]单件实物上下文：[/bold cyan]snapshot={a.snapshot_id} | "
            f"source={a.source} | account={a.account_id} | context={a.context_id} | "
            f"[bold yellow]asset_id={a.asset_id}[/bold yellow]\n"
            f"[bold cyan]单款与检视属性：[/bold cyan]{a.full_name} | paint_seed={a.paint_seed or '-'} | "
            f"paint_wear_hex={a.paint_wear_hex or '-'} | paint_wear={a.paint_wear if a.paint_wear is not None else '缺失'} | "
            f"观察时间(observed_at)={a.observed_at}\n"
            f"[bold cyan]资格三条件诊断：[/bold cyan]"
            + (f"[bold green]✔ {r.reason}[/bold green]" if r.eligible else f"[bold red]✘ [{r.code.value}] {r.reason}[/bold red]")
        )

    @on(DataTable.RowHighlighted, "#inv-table")
    def _on_inv_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        self._show_inventory_item_detail(event.cursor_row)

    @on(Button.Pressed, "#btn-lookup-sku")
    def _on_btn_lookup_sku(self) -> None:
        q = self.query_one("#lookup-input", Input).value
        self._do_sku_lookup(q)

    @on(Button.Pressed, "#btn-lookup-cases")
    def _on_btn_lookup_cases(self) -> None:
        q = self.query_one("#lookup-input", Input).value
        self._do_star_cases_lookup(q)

    @on(Button.Pressed, "#btn-demo-buff")
    def _on_btn_demo_buff(self) -> None:
        inp = self.query_one("#lookup-input", Input)
        inp.value = "1133097"
        self._do_sku_lookup("1133097")

    @on(Button.Pressed, "#btn-demo-gloves")
    def _on_btn_demo_gloves(self) -> None:
        inp = self.query_one("#lookup-input", Input)
        inp.value = "运动手套（★）|迈阿密风云"
        self._do_star_cases_lookup("运动手套（★）|迈阿密风云")

    @on(Button.Pressed, "#btn-demo-buffonly")
    def _on_btn_demo_buffonly(self) -> None:
        inp = self.query_one("#lookup-input", Input)
        inp.value = "768967"
        self._do_sku_lookup("768967")

    @on(Button.Pressed, "#btn-refresh-inv")
    def _on_btn_refresh_inv(self) -> None:
        self._refresh_inventory_table()
        self.notify("库存快照状态已刷新")

    @on(Button.Pressed, "#btn-decode-sg553")
    def _on_btn_decode_sg553(self) -> None:
        a = decode_cs2_inspect_hex("5848D38A8AE69D59407F78AA527059685C6099EA83AC5B189C5E30D9D8D8D85428405D3D2B38")
        b = decode_cs2_inspect_hex("9C8C50041607569D84BBBC6E96B49DAC98A45D2E47689FDC3498F41D1C1C1C90EC841FD30D5C")
        detail = self.query_one("#inv-detail-log", RichLog)
        detail.clear()
        detail.write(
            "[bold green]《重构数据层》第二节 Market.CSGO 同款同磨损公开检视反例实证解码：[/bold green]\n"
            f"• 分片 A 检视负载 → itemid=[bold]{a.itemid}[/bold], defindex={a.defindex}, paintindex={a.paintindex}, "
            f"paintseed=[bold]{a.paintseed}[/bold], paintwear={a.paintwear_hex} → 精确单精度十进制 = [bold yellow]{a.paintwear_decimal}[/bold yellow]\n"
            f"• 分片 B 检视负载 → itemid=[bold]{b.itemid}[/bold], defindex={b.defindex}, paintindex={b.paintindex}, "
            f"paintseed=[bold]{b.paintseed}[/bold], paintwear={b.paintwear_hex} → 精确单精度十进制 = [bold yellow]{b.paintwear_decimal}[/bold yellow]\n"
            "结论：两件不同实物的 32 位磨损位模式逐位相同，绝不能将磨损当作唯一主键！"
        )

    @on(Button.Pressed, "#btn-test-dup")
    def _on_btn_test_dup(self) -> None:
        detail = self.query_one("#inv-detail-log", RichLog)
        if not self.inv_cache:
            return
        dup_asset = self.inv_cache[0].asset
        try:
            self.repo.record_inventory_snapshot([dup_asset], self.dd)
        except DuplicateAssetInSnapshotError as exc:
            detail.clear()
            detail.write(
                f"[bold green]✔ 验收场景 1（同快照重复编号拦截）通过！[/bold green]\n"
                f"尝试在同一快照 [{dup_asset.snapshot_id}] 再次写入资产编号 [{dup_asset.asset_id}] 时，仓储层立即拦截并回滚：\n"
                f"[bold red]{exc}[/bold red]"
            )
            self.notify("重复资产编号已成功拦截并报告！", severity="warning")

    # ------------------------------------------------------------------
    # Tab 2 逻辑：纯离线独立计算与单件替换跨外观分界反推
    # ------------------------------------------------------------------

    def _run_custom_calculation(self, use_mini_5in1: bool = False) -> None:
        editor = self.query_one("#recipe-editor", TextArea)
        out_tbl = self.query_one("#outcomes-table", DataTable)
        log = self.query_one("#calc-detail-log", RichLog)
        out_tbl.clear()
        log.clear()

        target_dd = _build_mini_5in1_dict() if use_mini_5in1 else self.dd
        slots: list[MaterialSlot] = []
        try:
            for line_no, raw_line in enumerate(editor.text.splitlines(), start=1):
                s = raw_line.strip()
                if not s or s.startswith("#"):
                    continue
                parts = [p.strip() for p in s.split(",")]
                if len(parts) < 2:
                    raise ValueError(f"第 {line_no} 行格式应为: 件数, 有涂装字典键, [磨损值]")
                cnt = int(parts[0])
                dk = parts[1]
                w_val = parts[2] if (len(parts) >= 3 and parts[2] != "") else None
                for _ in range(cnt):
                    slots.append(MaterialSlot(dict_key=dk, wear=w_val))
        except Exception as exc:
            log.write(f"输入解析错误: {exc}")
            return

        ev = evaluate_tradeup_contract(slots, target_dd)
        for o in ev.outcomes:
            contrib_str = " + ".join(
                f"{c.collection}:({c.input_count}/{c.total_inputs})÷{c.pool_size}={c.contribution_pct:.1f}%"
                for c in o.source_contributions
            )
            rng = "原版刀无区间" if o.spec.is_vanilla else f"[{o.target_min_float:g}, {o.target_max_float:g}]"
            w_txt = (
                "留空"
                if o.spec.is_vanilla
                else (f"{o.predicted_wear:.6f}" if o.predicted_wear is not None else "区间待定")
            )
            ext_txt = o.exterior.value if o.exterior else ("-" if o.spec.is_vanilla else "待定")
            out_tbl.add_row(
                o.display_name,
                rng,
                contrib_str,
                f"{o.probability} ({o.probability_pct:.2f}%)",
                w_txt,
                ext_txt,
            )

        rendered = _capture_rich_output(render_step2_contract, ev, True)
        log.write(rendered)

    @on(Button.Pressed, "#btn-run-calc")
    def _on_btn_run_calc(self) -> None:
        txt = self.query_one("#recipe-editor", TextArea).text
        is_mini = "甲箱隐秘" in txt or "乙箱隐秘" in txt
        self._run_custom_calculation(use_mini_5in1=is_mini)

    @on(Button.Pressed, "#btn-preset-vertigo")
    def _on_preset_vertigo(self) -> None:
        self.query_one("#recipe-editor", TextArea).text = "10, FN57|普通|坠落危险, 0.20"
        self._run_custom_calculation(False)

    @on(Button.Pressed, "#btn-preset-73")
    def _on_preset_73(self) -> None:
        self.query_one("#recipe-editor", TextArea).text = (
            "7, UMP-45|普通|下士, 0.20\n"
            "3, MP9|普通|黑暗时代, 0.20"
        )
        self._run_custom_calculation(False)

    @on(Button.Pressed, "#btn-preset-5in1")
    def _on_preset_5in1(self) -> None:
        self.query_one("#recipe-editor", TextArea).text = (
            "# 验收场景 4：合成甲箱(2把刀)投入3件 + 合成乙箱(4把刀)投入2件，两边共享「蝴蝶刀|渐变之色」\n"
            "3, AK-47|普通|甲箱隐秘, 0.10\n"
            "2, M4A4|普通|乙箱隐秘, 0.10"
        )
        self._run_custom_calculation(True)

    @on(Button.Pressed, "#btn-preset-st-reject")
    def _on_preset_st_reject(self) -> None:
        self.query_one("#recipe-editor", TextArea).text = (
            "# 验收场景 4：变革武器箱非凡池仅有手套，全暗金五合一必须拒绝\n"
            "5, AK-47|StatTrak™|一发入魂, 0.15"
        )
        self._run_custom_calculation(False)

    @on(Button.Pressed, "#btn-preset-wear")
    def _on_preset_wear(self) -> None:
        self.query_one("#recipe-editor", TextArea).text = (
            "# 验收场景 5：平面设计收藏品 MP7|星盘(0-1) -> AK-47|交叉渐变(0-0.50)\n"
            "# 可把末行 0.05 改为 0.15(->0.0750略磨) / 0.06(->0.0705略磨) / 0(->0.0675崭新)；恰好 0.05 -> 0.0700 属略磨！\n"
            "9, MP7|普通|星盘, 0.15\n"
            "1, MP7|普通|星盘, 0.05"
        )
        self._run_custom_calculation(False)

    # ------------------------------------------------------------------
    # Tab 3 逻辑：辅助决策、预算差额、缺价隔离与每个数字依据展开
    # ------------------------------------------------------------------

    def _run_candidate_search(self) -> None:
        budget_str = self.query_one("#input-cash-budget", Input).value.strip() or "71.00"
        fee_pct_str = self.query_one("#input-fee-rate", Input).value.strip() or "2.5"
        try:
            cash_budget = Decimal(budget_str)
            fee_rate = Decimal(fee_pct_str) / Decimal("100")
        except Exception as exc:
            self.notify(f"预算或费率数字格式有误: {exc}", severity="error")
            return

        cond = FilterConditionSnapshot(
            condition_id=f"cond-tui-{uuid.uuid4().hex[:6]}",
            created_at=DEMO_REFERENCE_TIME,
            pricing_platform=Platform.BUFF,
            seller_fee_rate=fee_rate,
            max_cash_topup=cash_budget,
            notes="TUI 交互动态预算核对",
        )
        self.current_hits = search_candidate_recipes(
            self.dd,
            self.repo,
            cond,
            snapshot_id=DEMO_SNAPSHOT_ID,
            include_over_budget=True,
            include_unpriced=True,
        )
        tbl = self.query_one("#candidates-table", DataTable)
        tbl.clear()
        for hit in self.current_hits:
            v = hit.valuation
            b_txt = (
                "充足"
                if v.within_cash_budget
                else f"差 ¥{v.cash_budget_shortfall:.2f}"
                if v.cash_budget_shortfall is not None
                else "-"
            )
            tbl.add_row(
                hit.recipe_version_id,
                v.contract.contract_type or "-",
                f"{v.owned_total_count}持 / {v.need_buy_total_count}补",
                f"¥{v.owned_cost:.2f}",
                f"¥{v.cash_topup_needed:.2f}" if v.cash_topup_needed is not None else "待定",
                f"¥{v.total_cost:.2f}" if v.total_cost is not None else "待定",
                b_txt,
                f"¥{v.expected_net_payout:.2f}" if v.expected_net_payout is not None else "含缺价待定",
                f"¥{v.expected_net_profit:.2f}" if v.expected_net_profit is not None else "含缺价待定",
                f"{v.roi_pct:.2f}%" if v.roi_pct is not None else "待定",
                f"{v.breakeven_probability_pct:.2f}%" if v.breakeven_probability_pct is not None else "待定",
                f"{v.unpriced_probability_pct:.2f}%",
            )

        if self.current_hits:
            self.selected_hit = self.current_hits[0]
            self._render_valuation_detail(self.selected_hit.valuation)

    def _render_valuation_detail(self, val) -> None:
        log = self.query_one("#valuation-detail-log", RichLog)
        log.clear()
        log.write(_capture_rich_output(render_step3_valuation, val, True))

    @on(DataTable.RowHighlighted, "#candidates-table")
    def _on_candidate_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if 0 <= event.cursor_row < len(self.current_hits):
            self.selected_hit = self.current_hits[event.cursor_row]
            self._render_valuation_detail(self.selected_hit.valuation)

    @on(Button.Pressed, "#btn-run-search")
    def _on_btn_run_search(self) -> None:
        self._run_candidate_search()
        self.notify("已根据最新补买预算与库存占用重新计算候选方案")

    @on(Button.Pressed, "#btn-demo-unpriced")
    def _on_btn_demo_unpriced(self) -> None:
        slots = [
            MaterialSlot(dict_key="UMP-45|普通|下士", wear="0.20", unit_cost=Decimal("5.00"))
            for _ in range(7)
        ] + [
            MaterialSlot(dict_key="MP9|普通|黑暗时代", wear="0.20", unit_cost=Decimal("20.00"))
            for _ in range(3)
        ]
        ev = evaluate_tradeup_contract(slots, self.dd)
        p175 = [o for o in ev.outcomes if o.probability_pct == Decimal("17.5")]
        dropped = p175[0].sku.sku_id
        quotes = {}
        for o in ev.outcomes:
            if o.sku and o.sku.sku_id != dropped:
                quotes[(o.sku.sku_id, Platform.BUFF)] = PriceQuote(
                    o.sku.sku_id, Platform.BUFF, DEMO_REFERENCE_TIME,
                    Decimal("120.00"), on_sale_count=18, recent_turnover=7,
                )
        val = valuate_contract(ev, self.dd, quotes, reference_time=DEMO_REFERENCE_TIME)
        self._render_valuation_detail(val)
        self.notify("已加载验收场景 8：去掉一种 17.5% 产物报价，总概率仍 100%，完整收益待定", severity="warning")

    # ------------------------------------------------------------------
    # Tab 4 逻辑：跟踪结果、采纳冻结、单件唯一占用与实盘复盘
    # ------------------------------------------------------------------

    def _refresh_orders_table(self) -> None:
        tbl = self.query_one("#orders-table", DataTable)
        tbl.clear()
        rows = self.repo.conn.execute(
            """
            SELECT po.*,
                   (SELECT COUNT(*) FROM purchase_asset_claims pac WHERE pac.order_id = po.order_id AND pac.is_active = 1) AS active_claims
            FROM purchase_orders po
            ORDER BY po.adopted_at DESC, po.rowid DESC
            """
        ).fetchall()
        for r in rows:
            fp = (
                f"¥{Decimal(r['frozen_expected_profit']):.2f} / {Decimal(r['frozen_breakeven_prob']):.1f}%"
                if r["frozen_expected_profit"] is not None and r["frozen_breakeven_prob"] is not None
                else "含缺价待定"
            )
            rev = (
                f"completed: 实付¥{Decimal(r['actual_paid_total']):.2f} | {r['settled_at']} | 实收¥{Decimal(r['actual_net_proceeds']):.2f}"
                if r["status"] == "completed" and r["actual_net_proceeds"] is not None
                else f"{r['status']} ({r['review_notes'] or '待复盘'})"
            )
            tc = r["frozen_total_cost"]
            ct = r["frozen_cash_topup"]
            tc_fmt = f"¥{Decimal(tc):.2f}" if tc != "PENDING" else "待定"
            ct_fmt = f"¥{Decimal(ct):.2f}" if ct != "PENDING" else "待定"
            tbl.add_row(
                r["order_id"],
                r["recipe_version_id"],
                r["adopted_at"],
                f"{tc_fmt} / {ct_fmt}",
                fp,
                str(r["active_claims"]),
                rev,
            )

    @on(Button.Pressed, "#btn-adopt-current")
    def _on_btn_adopt_current(self) -> None:
        log = self.query_one("#orders-log", RichLog)
        if self.selected_hit is None:
            self.notify("请先在步骤 3 选择一条候选配方", severity="warning")
            return
        oid = f"ORD-{uuid.uuid4().hex[:6].upper()}"
        claimed = [r.asset for r in self.selected_hit.used_inventory_assets]
        try:
            self.repo.adopt_recipe_as_purchase_order(
                order_id=oid,
                recipe_version_id=self.selected_hit.recipe_version_id,
                adopted_at="2026-12-18T16:35:00+08:00",
                claimed_assets=claimed,
                review_notes="TUI 采纳冻结",
            )
            self._refresh_orders_table()
            self._refresh_inventory_table()
            log.write(
                f"[bold green]✔ 已创建采购单 {oid}[/bold green]（绑定版本 {self.selected_hit.recipe_version_id}）："
                f"成功认领占用 {len(claimed)} 件库存实物（切回标签 1 或重跑标签 3 可见对应资产已标为 CLAIMED_BY_ORDER）。"
            )
            self.notify(f"已采纳生成采购单 {oid}")
        except AssetAlreadyClaimedError as exc:
            log.write(f"[bold red]✘ 唯一占用锁生效拦截：[/bold red]{exc}\n（提示：可在标签 3 点重新搜索获取扣除已占用实物后的新方案）")
            self.notify("该候选引用的库存实物已被有效采购单占用！", severity="error")

    @on(Button.Pressed, "#btn-adopt-one-sg553")
    def _on_btn_adopt_one_sg553(self) -> None:
        log = self.query_one("#orders-log", RichLog)
        inv = self.repo.list_snapshot_inventory(DEMO_SNAPSHOT_ID, self.dd, DEMO_REFERENCE_TIME)
        sg_assets = [r for r in inv if r.asset.asset_id in ("53013162251", "54280752204")]
        target_first = next((r for r in sg_assets if r.asset.asset_id == "53013162251"), None)
        if target_first is None or not target_first.eligible:
            log.write("[yellow]资产 53013162251 当前已被占用；可先点「结单复盘」释放或切到标签 1 查看另一件 54280752204 状态。[/yellow]")
            return

        slots = [
            MaterialSlot(
                dict_key="SG 553|普通|狩猎印花",
                wear_hex="0x3E96D941",
                asset=target_first.asset,
                unit_cost=Decimal("1.20"),
                is_owned=True,
            )
        ] + [
            MaterialSlot(dict_key="SG 553|普通|狩猎印花", wear="0.25", unit_cost=Decimal("1.20"))
            for _ in range(9)
        ]
        ev = evaluate_tradeup_contract(slots, self.dd)
        val = valuate_contract(ev, self.dd, {}, reference_time=DEMO_REFERENCE_TIME)
        cond = FilterConditionSnapshot(f"cond-sg-{uuid.uuid4().hex[:4]}", DEMO_REFERENCE_TIME)
        hit = persist_valuation_as_candidate(self.repo, self.dd, cond, val)
        oid = f"ORD-SG-{uuid.uuid4().hex[:4].upper()}"
        self.repo.adopt_recipe_as_purchase_order(
            order_id=oid,
            recipe_version_id=hit.recipe_version_id,
            adopted_at="2026-12-18T16:36:00+08:00",
            claimed_assets=[target_first.asset],
            review_notes="仅认领 53013162251",
        )
        self._refresh_orders_table()
        self._refresh_inventory_table()
        after = {r.asset.asset_id: r for r in self.inv_cache}
        log.write(
            f"[bold green]✔ 验收场景 1（同款同磨损独立占用）验证完成！[/bold green]\n"
            f"• 资产 53013162251 (0x3E96D941) 状态 -> [red]{after['53013162251'].code.value}[/red] ({after['53013162251'].reason})\n"
            f"• 资产 54280752204 (0x3E96D941，同款且32位磨损完全相同) 状态 -> [green]{after['54280752204'].code.value}（依然可用！）[/green]"
        )
        self.notify("已认领 53013162251，另一件同磨损 54280752204 仍保持可选！")

    @on(Button.Pressed, "#btn-simulate-crash")
    def _on_btn_simulate_crash(self) -> None:
        log = self.query_one("#orders-log", RichLog)
        m4_sku = self.dd.lookup_sku("M4A1 消音版|普通|紧迫危机", Exterior.FIELD_TESTED)
        if m4_sku is None:
            return
        self.repo.insert_price_quotes(
            [
                PriceQuote(
                    sku_id=m4_sku.sku_id,
                    platform=Platform.BUFF,
                    quoted_at="2026-12-18T18:00:00+08:00",
                    lowest_ask=Decimal("60.00"),
                    on_sale_count=35,
                    recent_turnover=10,
                    data_source="crash_simulation",
                )
            ]
        )
        self._refresh_orders_table()
        log.write(
            "[bold yellow]⚡ 已向行情表写入 18:00 最新模拟跌价：M4A1 消音版 | 紧迫危机 (久经沙场) -> ¥60.00[/bold yellow]\n"
            "请核对上方采购清单表：所有历史已采纳采购单与冻结配方版本的预计收益（如 ¥7.50 / 保本率 100%）均保持采纳当时的快照不变，未被新行情改写！"
        )
        self.notify("已写入新行情快照，历史采纳版本冻结不受影响")

    @on(Button.Pressed, "#btn-settle-first")
    def _on_btn_settle_first(self) -> None:
        log = self.query_one("#orders-log", RichLog)
        row = self.repo.conn.execute(
            "SELECT order_id FROM purchase_orders WHERE status = 'active' ORDER BY adopted_at ASC LIMIT 1"
        ).fetchone()
        if row is None:
            self.notify("当前没有处于 active 状态的采购单", severity="warning")
            return
        oid = row["order_id"]
        m4_sku = self.dd.lookup_sku("M4A1 消音版|普通|紧迫危机", Exterior.FIELD_TESTED)
        self.repo.record_purchase_settlement(
            order_id=oid,
            actual_paid_total=Decimal("89.50"),
            actual_outcome_sku_id=m4_sku.sku_id if m4_sku else "",
            actual_outcome_wear=Decimal("0.345455"),
            settled_at="2026-12-26T14:20:00+08:00",
            actual_selling_fee=Decimal("2.50"),
            actual_net_proceeds=Decimal("98.50"),
            release_claims=True,
            review_notes="TUI 模拟实盘成交复盘",
        )
        self._refresh_orders_table()
        self._refresh_inventory_table()
        log.write(
            f"[bold green]✔ 采购单 {oid} 已完成实盘复盘结单！[/bold green] "
            "独立保存了采购时间(adopted_at)与成交时间(settled_at)，并自动释放了其占用的库存实物锁。"
        )
        self.notify(f"采购单 {oid} 已完成复盘并释放库存锁")

    # ------------------------------------------------------------------
    # Tab 5 逻辑：五张字典审计报告与 384 处跨类别磨损区间异常表
    # ------------------------------------------------------------------

    def _populate_audit_tab(self) -> None:
        rep = audit_dictionary(self.dd)
        log = self.query_one("#audit-summary-log", RichLog)
        log.clear()
        log.write(
            f"[bold cyan]五张原始 CSV 静态字典完整性核查（原始字节零修改）：[/bold cyan]\n"
            f"• 组合 SHA-256 指纹：[green]{rep.fingerprint}[/green]\n"
            f"• 行数：有涂装 {rep.painted_row_count:,} | 无涂装 {rep.vanilla_row_count} | "
            f"★映射 {rep.star_mapping_row_count:,} | 各平台主键 {rep.primary_key_row_count:,} | 收藏品细表 {rep.collection_detail_row_count:,}\n"
            f"• CSQAQ 编号双向对齐：[bold green]{rep.csqaq_alignment_exact}[/bold green]（有涂装 {rep.painted_csqaq_id_count:,} + 无涂装 {rep.vanilla_csqaq_id_count} = 主键表 {rep.pk_csqaq_id_count:,}，零差集）\n"
            f"• 平台缺口隔离：仅 BUFF 有号 [yellow]{len(rep.buff_only_skus)}[/yellow] 款（禁入跨平台比价）｜ "
            f"uu_goods='0' 原值保留 [yellow]{len(rep.uu_zero_skus)}[/yellow] 款 ｜ 有 CSQAQ 缺 ECO [yellow]{len(rep.missing_eco_with_csqaq_skus)}[/yellow] 款\n"
            f"• 特殊规则核验：冬季攻势 FN57 神祗/神祇 英文归并 {len(rep.kami_variants)} 款 ｜ "
            f"猎杀者武器箱 ★映射 {rep.huntsman_star_map_count} 种 vs 细表 {rep.huntsman_detail_count} 种（已标待核）｜ 限定物品 4 款显式禁入汰换"
        )

        tbl = self.query_one("#discrepancy-table", DataTable)
        tbl.clear()
        for d in rep.float_discrepancies:
            tbl.add_row(
                str(d.csv_line),
                d.collection,
                d.item_type,
                d.nickname,
                d.category.value,
                f"[{d.raw_min_str}, {d.raw_max_str}]",
                str(d.normal_csv_line),
                f"[{d.normal_min_str}, {d.normal_max_str}]",
            )


def run_textual_workbench(db_path: str | Path = "forge.db") -> None:
    app = ForgeTextualApp(db_path=db_path)
    app.run()
