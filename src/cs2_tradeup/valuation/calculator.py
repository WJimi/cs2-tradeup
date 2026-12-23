"""同一成本口径估值、缺价概率隔离、补买预算差额、跨平台比价隔离与 7 天冷却资金占用计算器。"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from fractions import Fraction
from typing import Optional

from cs2_tradeup.dictionary.links import build_platform_links
from cs2_tradeup.dictionary.loader import DataDictionary
from cs2_tradeup.domain import Exterior, MarketSku, Platform, PriceQuote
from cs2_tradeup.engine.contract import ContractEvaluation, EvaluatedOutcome
from cs2_tradeup.engine.wear import classify_exterior_decimal


@dataclass(frozen=True)
class RequirementAllocationLine:
    """用户故事 #8：配方材料需求与库存持有/占用/补买拆分明细行。"""

    req_line_no: int
    collection: str
    dict_key: str
    representative_sku: Optional[MarketSku]
    required_count: int
    owned_used_count: int
    claimed_by_other_orders_count: int
    need_buy_count: int
    owned_subtotal_cost: Decimal
    reference_buy_unit_price: Optional[Decimal]
    reference_buy_quoted_at: Optional[str]
    cash_topup_subtotal: Optional[Decimal]
    sample_wears: tuple[Decimal, ...]
    missing_buy_price: bool


@dataclass(frozen=True)
class ValuedOutcome:
    """用户故事 #9、#11：单个可能产物的报价、扣费净回款、流动性与多平台对照信息。"""

    outcome: EvaluatedOutcome
    pricing_platform: Platform
    primary_quote: Optional[PriceQuote]
    is_priced: bool
    missing_price_reason: str
    reference_ask_price: Optional[Decimal]
    seller_fee_rate: Decimal
    selling_fee_amount: Optional[Decimal]
    net_payout: Optional[Decimal]
    meets_breakeven: Optional[bool]
    platform_links: dict[Platform, str]
    cross_platform_quotes: dict[Platform, PriceQuote]
    excluded_from_cross_platform: bool
    liquidity_warning: str = ""


@dataclass(frozen=True)
class RecipeValuation:
    """整份配方的成本、收益、保本概率、缺价风险、资金占用与每个数字的计算依据。"""

    contract: ContractEvaluation
    pricing_platform: Platform
    seller_fee_rate: Decimal
    reference_time: str
    requirements: tuple[RequirementAllocationLine, ...]
    valued_outcomes: tuple[ValuedOutcome, ...]
    owned_total_count: int
    need_buy_total_count: int
    claimed_elsewhere_total_count: int
    owned_cost: Decimal
    cash_topup_needed: Optional[Decimal]
    total_cost: Optional[Decimal]
    cost_complete: bool
    cash_budget: Optional[Decimal]
    within_cash_budget: Optional[bool]
    cash_budget_shortfall: Optional[Decimal]
    max_total_cost_budget: Optional[Decimal]
    within_total_cost_budget: Optional[bool]
    complete_pricing: bool
    priced_probability: Fraction
    unpriced_probability: Fraction
    expected_net_payout: Optional[Decimal]
    expected_net_profit: Optional[Decimal]
    roi: Optional[Decimal]  # 比例值，如 0.083333...（即 8.33%）
    breakeven_probability: Optional[Fraction]
    partial_breakeven_lower_bound: Fraction
    pairing_str: str = "10"  # 配对结构，如 "10" / "1+9" / "7+3" / "1+4" / "1+2+7"
    max_multiple: Optional[Decimal] = None  # 最高倍率 = 最高净回款 / 总成本
    head_probability: Optional[Fraction] = None  # 头号概率 = 净回款 ≥ 2×成本 或 单件净赚 ≥ ¥5 的概率和
    quote_timestamp_ref: Optional[str] = None
    cooldown_unlock_at: Optional[str] = None
    estimated_exit_wait_desc: str = ""
    liquidity_warnings: tuple[str, ...] = ()
    formula_breakdown: dict[str, str] = None  # type: ignore[assignment]

    @property
    def head_probability_pct(self) -> Optional[Decimal]:
        if self.head_probability is None:
            return None
        return (
            Decimal(self.head_probability.numerator) * Decimal(100)
        ) / Decimal(self.head_probability.denominator)

    @property
    def unpriced_probability_pct(self) -> Decimal:
        return (
            Decimal(self.unpriced_probability.numerator) * Decimal(100)
        ) / Decimal(self.unpriced_probability.denominator)

    @property
    def breakeven_probability_pct(self) -> Optional[Decimal]:
        if self.breakeven_probability is None:
            return None
        return (
            Decimal(self.breakeven_probability.numerator) * Decimal(100)
        ) / Decimal(self.breakeven_probability.denominator)

    @property
    def roi_pct(self) -> Optional[Decimal]:
        if self.roi is None:
            return None
        return self.roi * Decimal(100)


def _add_seven_days_iso(iso_ts: str) -> str:
    try:
        cleaned = iso_ts.replace("Z", "+00:00")
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (dt + timedelta(days=7)).isoformat()
    except ValueError:
        return f"{iso_ts} (+7d交易冷却)"


def _explain_missing_quote(sku: Optional[MarketSku], platform: Platform, quote: Optional[PriceQuote]) -> str:
    if sku is None:
        return "产物外观未定或未匹配到单款记录"
    if sku.valid_platform_id(platform) is None:
        return f"该单款在 {platform.value} 无有效商品号（跳过该平台寻址）"
    if quote is None:
        return f"{platform.value} 暂无该单款报价记录"
    if quote.on_sale_count is not None and quote.on_sale_count == 0:
        return f"{platform.value} 当次在售量为 0，最低在售价留空"
    if quote.quote_status == "expired":
        return f"{platform.value} 报价已过期（采集于 {quote.quoted_at}）"
    if quote.quote_status == "api_error":
        return f"{platform.value} 接口获取失败"
    return f"{platform.value} 市场价格缺失"


def valuate_contract(
    contract: ContractEvaluation,
    dictionary: DataDictionary,
    quotes_by_sku_platform: dict[tuple[str, Platform], PriceQuote],
    pricing_platform: Platform = Platform.BUFF,
    seller_fee_rate: Decimal | str | float = Decimal("0.025"),
    reference_time: str = "2026-12-18T12:00:00+08:00",
    cash_budget: Optional[Decimal | str | float] = None,
    max_total_cost_budget: Optional[Decimal | str | float] = None,
    claimed_counts_by_dict_key: Optional[dict[str, int]] = None,
    asset_unlock_times: Optional[list[str]] = None,
) -> RecipeValuation:
    """结合同一时点报价、已持有库存成本和预算约束，对一份合法配方执行估值与风控计算。

    核心铁律：
    1. 所有投入按同一口径计入总成本（总成本 = 已持有成本 + 待补现金），预算不足明确给出差额；
    2. 单款缺价或当次在售量为 0 时，保留该产物原概率，绝不把概率分给其余产物，不输出看似完整的收益或保本结论；
    3. 仅有 BUFF 号的 27 款单款严格标记 excluded_from_cross_platform=True，绝不混入跨平台比价；
    4. 冷却解锁时间（买入后 7 天或实际解锁时间）与等待成交时间分别展示。
    """
    if not contract.valid:
        raise ValueError(f"无法对未通过校验的配方估值: {contract.errors}")

    fee_rate = Decimal(str(seller_fee_rate))
    cash_b = Decimal(str(cash_budget)) if cash_budget is not None else None
    total_b = (
        Decimal(str(max_total_cost_budget))
        if max_total_cost_budget is not None
        else None
    )
    claimed_map = claimed_counts_by_dict_key or {}

    # 1. 按 (所属收藏品, dict_key, 代表外观) 聚合材料需求行并拆分已持有 vs 需补买
    grouped_inputs: dict[tuple[str, str, Optional[Exterior]], list] = defaultdict(list)
    for item in contract.input_details:
        ext = (
            classify_exterior_decimal(item.input_wear)
            if item.input_wear is not None
            else None
        )
        grouped_inputs[(item.collection, item.dict_key, ext)].append(item)

    req_lines: list[RequirementAllocationLine] = []
    owned_total_count = 0
    need_buy_total_count = 0
    claimed_elsewhere_total = sum(claimed_map.values())
    owned_cost = Decimal("0")
    cash_topup = Decimal("0")
    cost_complete = True
    quote_timestamps: list[str] = []

    for line_no, ((coll, dk, ext), items) in enumerate(grouped_inputs.items(), start=1):
        rep_sku = dictionary.lookup_sku(dk, ext) if ext is not None else None
        if rep_sku is None:
            candidates = dictionary.skus_by_dict_key.get(dk, [])
            rep_sku = candidates[0] if candidates else None

        req_cnt = len(items)
        owned_items = [x for x in items if x.is_owned]
        buy_items = [x for x in items if not x.is_owned]
        owned_cnt = len(owned_items)
        buy_cnt = len(buy_items)
        owned_total_count += owned_cnt
        need_buy_total_count += buy_cnt

        buy_quote = (
            quotes_by_sku_platform.get((rep_sku.sku_id, pricing_platform))
            if rep_sku is not None
            else None
        )
        ref_buy_price = (
            buy_quote.lowest_ask
            if (buy_quote is not None and buy_quote.quote_status == "ok")
            else None
        )
        ref_buy_time = buy_quote.quoted_at if buy_quote is not None else None
        if ref_buy_time:
            quote_timestamps.append(ref_buy_time)

        # 已持有成本：优先用单件记录的持有成本，未提供时回退到同一时点参考单价
        owned_sub = Decimal("0")
        for oi in owned_items:
            c = oi.unit_cost if oi.unit_cost is not None else ref_buy_price
            if c is None:
                cost_complete = False
            else:
                owned_sub += c
        owned_cost += owned_sub

        # 待补现金：逐件优先取槽位指定单价，未指定时取平台参考在售价
        buy_sub = Decimal("0")
        missing_buy = False
        for bi in buy_items:
            c = bi.unit_cost if bi.unit_cost is not None else ref_buy_price
            if c is None:
                missing_buy = True
                cost_complete = False
            else:
                buy_sub += c
                if ref_buy_price is None:
                    ref_buy_price = c
        if not missing_buy:
            cash_topup += buy_sub

        wears_tuple = tuple(x.input_wear for x in items if x.input_wear is not None)
        req_lines.append(
            RequirementAllocationLine(
                req_line_no=line_no,
                collection=coll,
                dict_key=dk,
                representative_sku=rep_sku,
                required_count=req_cnt,
                owned_used_count=owned_cnt,
                claimed_by_other_orders_count=claimed_map.get(dk, 0),
                need_buy_count=buy_cnt,
                owned_subtotal_cost=owned_sub,
                reference_buy_unit_price=ref_buy_price,
                reference_buy_quoted_at=ref_buy_time,
                cash_topup_subtotal=None if missing_buy else buy_sub,
                sample_wears=wears_tuple,
                missing_buy_price=missing_buy,
            )
        )

    eff_cash_topup = cash_topup if cost_complete else None
    eff_total_cost = (owned_cost + cash_topup) if cost_complete else None

    within_cash: Optional[bool] = None
    cash_shortfall: Optional[Decimal] = None
    if cash_b is not None and eff_cash_topup is not None:
        within_cash = eff_cash_topup <= cash_b
        cash_shortfall = max(Decimal("0"), eff_cash_topup - cash_b)

    within_total: Optional[bool] = None
    if total_b is not None and eff_total_cost is not None:
        within_total = eff_total_cost <= total_b

    # 2. 对每个可能产物核算报价、扣费净回款、跨平台隔离与流动性提示
    valued_outcomes: list[ValuedOutcome] = []
    priced_prob = Fraction(0, 1)
    unpriced_prob = Fraction(0, 1)
    partial_ev_num = Decimal("0")
    partial_breakeven = Fraction(0, 1)
    liquidity_warnings: list[str] = []

    for out in contract.outcomes:
        sku = out.sku
        links = build_platform_links(sku) if sku is not None else {}
        excluded_cross = bool(sku.is_buff_only) if sku is not None else True

        # 收集跨平台报价（仅有 BUFF 号的 27 款绝不混入跨平台比价）
        cross_quotes: dict[Platform, PriceQuote] = {}
        if sku is not None and not excluded_cross:
            for plat in Platform:
                if sku.valid_platform_id(plat) is not None:
                    q = quotes_by_sku_platform.get((sku.sku_id, plat))
                    if q is not None:
                        cross_quotes[plat] = q

        p_quote: Optional[PriceQuote] = None
        if sku is not None and sku.valid_platform_id(pricing_platform) is not None:
            p_quote = quotes_by_sku_platform.get((sku.sku_id, pricing_platform))

        if (
            p_quote is not None
            and p_quote.quote_status == "ok"
            and p_quote.lowest_ask is not None
            and (p_quote.on_sale_count is None or p_quote.on_sale_count > 0)
        ):
            is_priced = True
            miss_reason = ""
            ask = p_quote.lowest_ask
            fee_amt = ask * fee_rate
            net_pay = ask - fee_amt
            priced_prob += out.probability
            prob_dec = Decimal(out.probability.numerator) / Decimal(
                out.probability.denominator
            )
            partial_ev_num += prob_dec * net_pay
            if p_quote.quoted_at:
                quote_timestamps.append(p_quote.quoted_at)

            meets_be: Optional[bool] = None
            if eff_total_cost is not None:
                meets_be = net_pay >= eff_total_cost
                if meets_be:
                    partial_breakeven += out.probability

            liq_warn = ""
            if p_quote.recent_turnover is not None and p_quote.recent_turnover < 3:
                liq_warn = (
                    f"{out.display_name} 近期成交稀少（成交量={p_quote.recent_turnover}），存在慢成交变现折价风险"
                )
                liquidity_warnings.append(liq_warn)
        else:
            is_priced = False
            miss_reason = _explain_missing_quote(sku, pricing_platform, p_quote)
            ask = None
            fee_amt = None
            net_pay = None
            meets_be = None
            unpriced_prob += out.probability
            liq_warn = f"{out.display_name} 未定价：{miss_reason}"
            liquidity_warnings.append(liq_warn)

        valued_outcomes.append(
            ValuedOutcome(
                outcome=out,
                pricing_platform=pricing_platform,
                primary_quote=p_quote,
                is_priced=is_priced,
                missing_price_reason=miss_reason,
                reference_ask_price=ask,
                seller_fee_rate=fee_rate,
                selling_fee_amount=fee_amt,
                net_payout=net_pay,
                meets_breakeven=meets_be,
                platform_links=links,
                cross_platform_quotes=cross_quotes,
                excluded_from_cross_platform=excluded_cross,
                liquidity_warning=liq_warn,
            )
        )

    complete_pricing = (unpriced_prob == Fraction(0, 1)) and cost_complete
    # 计算配对结构（如 10 / 7+3 / 1+4 / 1+2+7）、最高倍率、头号概率
    src_counter = Counter(item.collection for item in contract.input_details)
    pairing_str = "+".join(str(v) for v in sorted(src_counter.values()))
    max_multiple: Optional[Decimal] = None
    head_prob: Optional[Fraction] = None

    if complete_pricing and eff_total_cost is not None:
        exp_payout = partial_ev_num
        exp_profit = exp_payout - eff_total_cost
        roi = (exp_profit / eff_total_cost) if eff_total_cost > Decimal("0") else None
        breakeven_prob = partial_breakeven
        net_payouts = [vo.net_payout for vo in valued_outcomes if vo.net_payout is not None]
        if net_payouts and eff_total_cost > Decimal("0"):
            max_multiple = max(net_payouts) / eff_total_cost
        head_prob = sum(
            (
                vo.outcome.probability
                for vo in valued_outcomes
                if vo.net_payout is not None
                and (
                    vo.net_payout >= eff_total_cost * Decimal("2")
                    or (vo.net_payout - eff_total_cost) >= Decimal("5")
                )
            ),
            Fraction(0, 1),
        )
    else:
        exp_payout = None
        exp_profit = None
        roi = None
        breakeven_prob = None

    # 3. 资金占用规划：优先使用实际解锁时间，需补买时计入买入后 7 天交易冷却；另计等待成交时间
    unlock_candidates: list[str] = list(asset_unlock_times or [])
    if need_buy_total_count > 0:
        unlock_candidates.append(_add_seven_days_iso(reference_time))
    cooldown_unlock_at = max(unlock_candidates) if unlock_candidates else reference_time

    has_slow_turnover = any(
        vo.primary_quote is not None
        and vo.primary_quote.recent_turnover is not None
        and vo.primary_quote.recent_turnover < 3
        for vo in valued_outcomes
    )
    if not complete_pricing:
        exit_wait_desc = "存在未定价产物，流动性与成交等待时间待核"
    elif has_slow_turnover:
        exit_wait_desc = "含低流动性产物（近期成交 < 3），预计解锁后另需 3~14 天等待成交"
    else:
        exit_wait_desc = "主流流动性正常，预计冷却解锁后 1~2 天内可成交"

    quote_ts_ref = max(quote_timestamps) if quote_timestamps else None

    # 4. 生成每个数字的可展开复算公式依据
    formulas: dict[str, str] = {
        "材料总成本": (
            f"已持有成本 {owned_cost:.2f} + 待补现金 {eff_cash_topup:.2f} = {eff_total_cost:.2f} 元"
            if eff_total_cost is not None
            else "部分材料缺参考单价，总成本待定"
        ),
        "待补现金": (
            f"需补买 {need_buy_total_count} 件（已持有可用 {owned_total_count} 件"
            + (
                f"，另有 {claimed_elsewhere_total} 件被其他采购单占用"
                if claimed_elsewhere_total
                else ""
            )
            + (
                f"），合计需投入现金 {eff_cash_topup:.2f} 元"
                if eff_cash_topup is not None
                else "），补买单价缺失"
            )
        ),
        "概率总和与未定价占比": (
            f"总概率 = {contract.total_probability} (100.00%)；"
            f"已定价概率 = {Decimal(priced_prob.numerator)*100/Decimal(priced_prob.denominator):.2f}%，"
            f"未定价概率 = {Decimal(unpriced_prob.numerator)*100/Decimal(unpriced_prob.denominator):.2f}%"
        ),
    }
    if cash_b is not None and eff_cash_topup is not None:
        formulas["补买预算核对"] = (
            f"补买预算 {cash_b:.2f} 元 vs 待补现金 {eff_cash_topup:.2f} 元 -> "
            + (
                "预算充足"
                if within_cash
                else f"预算不足，明确差 {cash_shortfall:.2f} 元"
            )
        )
    if complete_pricing and eff_total_cost is not None and exp_payout is not None and exp_profit is not None:
        terms = " + ".join(
            f"({vo.outcome.probability} × {vo.net_payout:.2f})"
            for vo in valued_outcomes
            if vo.net_payout is not None
        )
        formulas["预计净回款"] = (
            f"按平台 {pricing_platform.value} 卖方费率 {fee_rate*100:.2f}% 扣费加权：{terms} = {exp_payout:.2f} 元"
        )
        formulas["预计净收益与回报率"] = (
            f"预计净回款 {exp_payout:.2f} - 材料总成本 {eff_total_cost:.2f} = {exp_profit:.2f} 元"
            + (
                f"；ROI = {exp_profit:.2f} ÷ {eff_total_cost:.2f} = {roi*100:.2f}%"
                if roi is not None
                else "；总成本为 0 不报比率"
            )
        )
        be_pct = (
            Decimal(breakeven_prob.numerator) * Decimal(100) / Decimal(breakeven_prob.denominator)
            if breakeven_prob is not None
            else Decimal("0")
        )
        formulas["保本概率"] = (
            f"净回款 ≥ 总成本 ({eff_total_cost:.2f} 元) 的产物概率之和 = {breakeven_prob} ({be_pct:.2f}%)"
        )
    else:
        formulas["预计净收益与保本结论"] = (
            f"存在 {Decimal(unpriced_prob.numerator)*100/Decimal(unpriced_prob.denominator):.2f}% 未定价产物（或材料缺价），"
            "不把缺价概率分摊给其余产物，完整收益与保本结论标为待定"
        )

    return RecipeValuation(
        contract=contract,
        pricing_platform=pricing_platform,
        seller_fee_rate=fee_rate,
        reference_time=reference_time,
        requirements=tuple(req_lines),
        valued_outcomes=tuple(valued_outcomes),
        owned_total_count=owned_total_count,
        need_buy_total_count=need_buy_total_count,
        claimed_elsewhere_total_count=claimed_elsewhere_total,
        owned_cost=owned_cost,
        cash_topup_needed=eff_cash_topup,
        total_cost=eff_total_cost,
        cost_complete=cost_complete,
        cash_budget=cash_b,
        within_cash_budget=within_cash,
        cash_budget_shortfall=cash_shortfall,
        max_total_cost_budget=total_b,
        within_total_cost_budget=within_total,
        complete_pricing=complete_pricing,
        priced_probability=priced_prob,
        unpriced_probability=unpriced_prob,
        expected_net_payout=exp_payout,
        expected_net_profit=exp_profit,
        roi=roi,
        breakeven_probability=breakeven_prob,
        partial_breakeven_lower_bound=partial_breakeven,
        pairing_str=pairing_str,
        max_multiple=max_multiple,
        head_probability=head_prob,
        quote_timestamp_ref=quote_ts_ref,
        cooldown_unlock_at=cooldown_unlock_at,
        estimated_exit_wait_desc=exit_wait_desc,
        liquidity_warnings=tuple(liquidity_warnings),
        formula_breakdown=formulas,
    )
