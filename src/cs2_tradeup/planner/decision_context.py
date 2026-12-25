"""统一决策上下文（DecisionContext）与可证伪持有因子契约（HoldFactorSignals）。

职责：
1. 收口预算推荐、工作台单层评估、机会扫描器、采购清单四处的口径分裂：
   统一管理 `budget_cny`、`buff_only`、`fee_mode`、`max_staleness_hours`、
   `max_layers (1..5)`、`max_collections (1..2)`、`risk_mode` 与 `as_of_time`（回测防未来函数）。
2. 将从公开监控情报（Firepulse 集中持仓 + CSQAQ 官方库存监控 3 态事件 `卖/存` / `取出` / `CD恢复` + 双源存世量）
   蒸馏出的原始观测字段定义为严格可证伪的 `HoldFactorSignals` 数据契约，替代拍脑袋固定折现常量。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Mapping, Optional, Tuple

from cs2_tradeup.domain import Platform, PriceQuote


class LookaheadBiasError(ValueError):
    """回测时若读取了 `quoted_at > as_of_time` 的未来报价，立即抛错阻断。"""


@dataclass(frozen=True)
class DecisionContext:
    """贯穿多层汰换树搜索、分支去向判定与样本外回放的不可变上下文。"""

    budget_cny: Decimal = Decimal("200")
    buff_only: bool = False
    fee_mode: str = "real"  # "real" | "zero"
    risk_mode: str = "balanced"  # "safe" | "balanced" | "high_ev"
    max_layers: int = 4  # 1..5
    max_collections: int = 2  # 1..2
    max_staleness_hours: int = 24
    base_daily_capital_cost: Decimal = Decimal("0.001")
    as_of_time: Optional[str] = None  # ISO-8601 UTC；非空时启用严格无未来函数校验

    @property
    def fee_override(self) -> Optional[Decimal]:
        return Decimal("0") if self.fee_mode == "zero" else None

    def stale_cutoff_iso(self) -> str:
        ref = (
            datetime.fromisoformat(self.as_of_time.replace("Z", "+00:00"))
            if self.as_of_time
            else datetime.now(timezone.utc)
        )
        return (ref - timedelta(hours=self.max_staleness_hours)).isoformat()

    def filter_and_validate_quotes(
        self,
        qmap: Mapping[Tuple[str, Platform], PriceQuote],
        enforce_no_lookahead: bool = False,
    ) -> dict[Tuple[str, Platform], PriceQuote]:
        """按执行平台约束与 `as_of_time` 过滤快照；回测模式下硬阻断任何未来报价。"""
        out: dict[Tuple[str, Platform], PriceQuote] = {}
        for (sid, plat), q in qmap.items():
            if self.buff_only and plat != Platform.BUFF:
                continue
            if self.as_of_time and q.quoted_at and q.quoted_at > self.as_of_time:
                if enforce_no_lookahead:
                    raise LookaheadBiasError(
                        f"检测到未来函数泄漏：SKU={sid} ({plat.value}) quoted_at={q.quoted_at} > as_of_time={self.as_of_time}"
                    )
                continue
            out[(sid, plat)] = q
        return out


@dataclass(frozen=True)
class HoldFactorSignals:
    """单款饰品进入『持有潜伏（HOLD）』评估所需的原始可观测因子契约。

    字段直接对应合规公开数据源：
    - `total_supply` / `week_ratio_pct` / `month_ratio_pct`: Firepulse `/v1/quote/detail`
    - `on_sale_count` / `buy_order_count` / `bid_ask_ratio`: 四平台实时盘口
    - `cd_recover_7d_qty`: CSQAQ 库存监控 `CD恢复`（7天冷却到期解禁量 → 短期抛压）
    - `storage_withdraw_7d_qty`: CSQAQ 库存监控 `取出`（组件唤醒量 → 潜在挂卖供给）
    - `sell_or_store_7d_qty`: CSQAQ 库存监控 `卖/存`（流出/存入组件或被炼金消耗）
    - `inferred_tradeup_burn_7d_qty`: 同账号 `-10 件低一阶 + +1 件高一阶 CD` 配对识别出的真实汰换消耗量
    - `whale_concentrated_holders`: Firepulse/CSQAQ 高集中度持仓大户数（如单户持有 >= 50 件同系列材料）
    """

    sku_id: str
    total_supply: Optional[int] = None
    on_sale_count: int = 0
    buy_order_count: int = 0
    bid_ask_ratio: Optional[Decimal] = None  # highest_bid / lowest_ask
    week_ratio_pct: Optional[Decimal] = None
    month_ratio_pct: Optional[Decimal] = None
    cd_recover_7d_qty: int = 0
    storage_withdraw_7d_qty: int = 0
    sell_or_store_7d_qty: int = 0
    inferred_tradeup_burn_7d_qty: int = 0
    whale_concentrated_holders: int = 0

    def has_sufficient_evidence(self) -> bool:
        """只有具备盘口深度与至少一项供给/异动原始信号时，才允许偏离基准资金成本。"""
        return bool(
            self.on_sale_count > 0
            and self.bid_ask_ratio is not None
            and (
                self.cd_recover_7d_qty > 0
                or self.storage_withdraw_7d_qty > 0
                or self.inferred_tradeup_burn_7d_qty > 0
                or self.week_ratio_pct is not None
            )
        )

    def unlock_dump_pressure_ratio(self) -> Decimal:
        """短期解禁+组件取出抛压占当前在售盘口的比例。"""
        denom = max(1, self.on_sale_count)
        return Decimal(self.cd_recover_7d_qty + self.storage_withdraw_7d_qty) / Decimal(denom)

    def estimate_7d_hold_multiplier(self, ctx: DecisionContext) -> tuple[Decimal, str]:
        """保守、可回测校准的 7 天持有净值乘数估计（缺原始证据时严格退回纯资金占用折现）。"""
        base_disc = Decimal("1") - ctx.base_daily_capital_cost * Decimal("7")
        if not self.has_sufficient_evidence():
            return base_disc, "缺少异动/趋势原始样本，按基准 7 天资金占用折现 (-0.70%)"

        adj = Decimal("0")
        reasons: list[str] = []

        # 1. 解禁+组件唤醒抛压惩罚（CD恢复 + 取出 相对于在售量过高 -> 不宜持仓硬扛解禁潮）
        dump_ratio = self.unlock_dump_pressure_ratio()
        if dump_ratio >= Decimal("0.25"):
            pen = min(Decimal("0.06"), dump_ratio * Decimal("0.10"))
            adj -= pen
            reasons.append(f"7d解禁/取出抛压偏高({dump_ratio:.2f}x在售)")

        # 2. 真实汰换消耗信号（低阶材料被批量消耗且盘口求购紧致）
        if self.inferred_tradeup_burn_7d_qty >= 20 and (self.bid_ask_ratio or Decimal("0")) >= Decimal("0.82"):
            bonus = min(Decimal("0.035"), Decimal(self.inferred_tradeup_burn_7d_qty) / Decimal("2000"))
            adj += bonus
            reasons.append(f"炼金消耗活跃({self.inferred_tradeup_burn_7d_qty}件)")

        # 3. 买卖价差过宽惩罚（退出摩擦大，不支持短线潜伏）
        if self.bid_ask_ratio is not None and self.bid_ask_ratio < Decimal("0.632"):
            adj -= Decimal("0.04")
            reasons.append("买卖价差>36.8%")

        mult = max(Decimal("0.80"), min(Decimal("1.08"), (base_disc + adj).quantize(Decimal("0.0001"))))
        note = "；".join(reasons) if reasons else "盘口平稳，按基准资金成本计"
        return mult, note
