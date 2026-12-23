"""跨层级精确磨损传递（严禁中点近似）、底层临界磨损闭式反推与单件最高可接受采购价模块。"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from typing import Callable, Optional, Sequence

from cs2_tradeup.domain import Exterior, Platform
from cs2_tradeup.engine.wear import classify_exterior_decimal, to_exact_decimal


def _to_fraction(val: Decimal | float | str | int | Fraction) -> Fraction:
    if isinstance(val, Fraction):
        return val
    if isinstance(val, Decimal):
        return Fraction(val)
    if isinstance(val, int):
        return Fraction(val, 1)
    return Fraction(to_exact_decimal(val))


def fraction_to_exact_decimal(frac: Fraction, max_places: int = 12) -> Decimal:
    """将精确有理数转为 Decimal；若为有限小数（分母仅含 2/5 因子）则完全精确无截断。"""
    num, den = frac.numerator, frac.denominator
    # 检查是否为有限十进制小数
    d = den
    c2 = 0
    while d % 2 == 0:
        d //= 2
        c2 += 1
    c5 = 0
    while d % 5 == 0:
        d //= 5
        c5 += 1
    if d == 1:
        places = max(c2, c5)
        scale = 10**places
        scaled = (num * scale) // den
        val = Decimal(scaled).scaleb(-places)
        return val.normalize() if val != 0 else Decimal("0")
    # 非有限小数按高精度 Decimal 除法保留
    quant = Decimal(1).scaleb(-max_places)
    return (Decimal(num) / Decimal(den)).quantize(quant)


@dataclass(frozen=True)
class WearSlotSpec:
    """单层合同中一件固定配料的精确磨损与涂装区间规格。"""

    dict_key: str
    min_float: Decimal
    max_float: Decimal
    wear: Decimal
    label: str = ""

    @property
    def normalized_fraction(self) -> Fraction:
        lo = _to_fraction(self.min_float)
        hi = _to_fraction(self.max_float)
        span = hi - lo
        if span <= 0:
            return Fraction(0, 1)
        raw = (_to_fraction(self.wear) - lo) / span
        if raw < 0:
            return Fraction(0, 1)
        if raw > 1:
            return Fraction(1, 1)
        return raw


@dataclass(frozen=True)
class OutcomeFloatSpec:
    """单层合同的一种可能产物及其涂装磨损区间与概率。"""

    dict_key: str
    min_float: Decimal
    max_float: Decimal
    probability: Fraction
    label: str = ""


@dataclass(frozen=True)
class WearChainLayer:
    """多层汰换链中的单层结构定义。

    第 1 层 carried_count = 0；第 d >= 2 层 carried_count 为承接上一层产物的槽位数（通常为 1）。
    """

    layer_index: int  # 1..D
    contract_size: int  # 10 或 5
    carried_count: int  # 0 (layer 1) 或 >= 1 (layer >= 2)
    other_slots: tuple[WearSlotSpec, ...]  # 本层其余已知配料（数量应为 contract_size - carried_count，或第1层扣除待求解槽位后的件数）
    outcomes: tuple[OutcomeFloatSpec, ...]  # 本层产物规格


@dataclass(frozen=True)
class LayerOutcomeWearResult:
    """单层产物经精确传递后的磨损与外观结果。"""

    layer_index: int
    dict_key: str
    label: str
    probability: Fraction
    exact_wear: Decimal
    exact_wear_fraction: Fraction
    exterior: Exterior


@dataclass(frozen=True)
class CrossLayerEvaluation:
    """整条多层汰换链的正向精确磨损传递结果（严守红线 #2：无中点替换、无提前截断）。"""

    layer_results: tuple[tuple[LayerOutcomeWearResult, ...], ...]
    final_outcomes: tuple[LayerOutcomeWearResult, ...]
    layer_avg_normalized: tuple[Fraction, ...]


@dataclass(frozen=True)
class CrossLayerThresholdResult:
    """跨层级底层第 k 件材料临界磨损反推结果。"""

    feasible: bool
    target_boundary: Decimal
    target_exterior: Exterior
    critical_slot_wear: Optional[Decimal]  # 需严格小于该值 (< critical_slot_wear)
    critical_slot_wear_fraction: Optional[Fraction]
    layer_avg_norm_thresholds: tuple[Decimal, ...]
    explanation: str


@dataclass(frozen=True)
class CandidateSlotListing:
    """候选单件挂单（用于单件最高可接受采购价评估）。"""

    listing_uid: str
    platform: Platform
    exact_wear: Decimal
    current_price: Decimal
    buyer_fee_rate: Decimal = Decimal("0")
    label: str = ""


@dataclass(frozen=True)
class BidEvaluationRow:
    """单件边际定价（Max Acceptable Bid）决策对比表行。"""

    listing_uid: str
    platform: Platform
    label: str
    exact_wear: Decimal
    current_price: Decimal
    max_acceptable_bid: Decimal
    margin: Decimal  # max_acceptable_bid - current_price
    final_wear: Decimal
    final_exterior: Exterior
    decision: str  # "优先" | "备选" | "放弃"
    reason: str


def propagate_multilayer_wear(
    layers: Sequence[WearChainLayer],
    layer1_target_slot: Optional[WearSlotSpec] = None,
) -> CrossLayerEvaluation:
    """沿 D 层汰换链精确传递磨损原值（红线 #2：严格传递上层精确产物磨损，禁止区间中点）。"""
    if not layers:
        raise ValueError("多层汰换链不能为空")

    layer_results: list[tuple[LayerOutcomeWearResult, ...]] = []
    layer_avg_norms: list[Fraction] = []

    prev_carried_norm: Optional[Fraction] = None

    for idx, layer in enumerate(layers):
        if idx == 0:
            slots = list(layer.other_slots)
            if layer1_target_slot is not None:
                slots.append(layer1_target_slot)
            if len(slots) != layer.contract_size:
                raise ValueError(
                    f"第 1 层槽位数 ({len(slots)}) 与合同要求 ({layer.contract_size}) 不一致"
                )
            norm_sum = sum((s.normalized_fraction for s in slots), Fraction(0, 1))
            avg_norm = norm_sum / Fraction(layer.contract_size, 1)
        else:
            if prev_carried_norm is None:
                raise ValueError(f"第 {layer.layer_index} 层缺少上一层传递的精确磨损")
            expected_other = layer.contract_size - layer.carried_count
            if len(layer.other_slots) != expected_other:
                raise ValueError(
                    f"第 {layer.layer_index} 层补料数 ({len(layer.other_slots)}) "
                    f"与预期 ({expected_other}) 不一致"
                )
            # 红线 #2 校验：从上一层实际精确产物磨损重新计算归一化磨损（验证与 prev_carried_norm 完全一致）
            prev_outcomes = layer_results[-1]
            carried_norms = []
            for prev_out, prev_spec in zip(prev_outcomes, layers[idx - 1].outcomes):
                p_lo = _to_fraction(prev_spec.min_float)
                p_hi = _to_fraction(prev_spec.max_float)
                p_span = p_hi - p_lo
                c_norm = (
                    (prev_out.exact_wear_fraction - p_lo) / p_span
                    if p_span > 0
                    else Fraction(0, 1)
                )
                carried_norms.append(c_norm)
            # 同一层产物的归一化磨损均等于上一层 avg_norm
            carried_norm = carried_norms[0] if carried_norms else prev_carried_norm
            other_sum = sum((s.normalized_fraction for s in layer.other_slots), Fraction(0, 1))
            avg_norm = (
                Fraction(layer.carried_count, 1) * carried_norm + other_sum
            ) / Fraction(layer.contract_size, 1)

        layer_avg_norms.append(avg_norm)

        cur_outcomes: list[LayerOutcomeWearResult] = []
        for out_spec in layer.outcomes:
            o_lo = _to_fraction(out_spec.min_float)
            o_hi = _to_fraction(out_spec.max_float)
            out_wear_frac = o_lo + avg_norm * (o_hi - o_lo)
            out_wear_dec = fraction_to_exact_decimal(out_wear_frac)
            ext = classify_exterior_decimal(out_wear_dec)
            cur_outcomes.append(
                LayerOutcomeWearResult(
                    layer_index=layer.layer_index,
                    dict_key=out_spec.dict_key,
                    label=out_spec.label or out_spec.dict_key,
                    probability=out_spec.probability,
                    exact_wear=out_wear_dec,
                    exact_wear_fraction=out_wear_frac,
                    exterior=ext,
                )
            )
        layer_results.append(tuple(cur_outcomes))
        prev_carried_norm = avg_norm

    return CrossLayerEvaluation(
        layer_results=tuple(layer_results),
        final_outcomes=layer_results[-1],
        layer_avg_normalized=tuple(layer_avg_norms),
    )


def solve_layer1_critical_wear(
    layers: Sequence[WearChainLayer],
    target_slot_min_float: Decimal,
    target_slot_max_float: Decimal,
    target_boundary: Decimal = Decimal("0.07"),
    final_outcome_index: int = 0,
) -> CrossLayerThresholdResult:
    """跨 D 层精确反推：为使最终层指定产物磨损严格小于 target_boundary，第 1 层待选槽位的临界磨损上限。

    layer[0].other_slots 应包含第 1 层其余 (contract_size - 1) 件固定材料。
    """
    if not layers:
        raise ValueError("多层汰换链不能为空")

    final_layer = layers[-1]
    if final_outcome_index < 0 or final_outcome_index >= len(final_layer.outcomes):
        raise IndexError("final_outcome_index 超出最终层产物范围")

    final_spec = final_layer.outcomes[final_outcome_index]
    f_lo = _to_fraction(final_spec.min_float)
    f_hi = _to_fraction(final_spec.max_float)
    f_span = f_hi - f_lo
    theta = _to_fraction(target_boundary)
    target_ext = classify_exterior_decimal(target_boundary - Decimal("0.000001"))

    if f_span <= 0 or theta <= f_lo:
        return CrossLayerThresholdResult(
            feasible=False,
            target_boundary=target_boundary,
            target_exterior=target_ext,
            critical_slot_wear=None,
            critical_slot_wear_fraction=None,
            layer_avg_norm_thresholds=(),
            explanation=f"最终产物区间 [{final_spec.min_float}, {final_spec.max_float}] 无法低于 {target_boundary}",
        )

    # 自最终层向第 1 层逐层闭式反推平均归一化磨损阈值 tau_d
    tau = (theta - f_lo) / f_span
    taus_reversed: list[Fraction] = [tau]

    for layer in reversed(layers[1:]):
        if layer.carried_count <= 0:
            raise ValueError(f"第 {layer.layer_index} 层 carried_count 必须 >= 1")
        other_sum = sum((s.normalized_fraction for s in layer.other_slots), Fraction(0, 1))
        tau = (Fraction(layer.contract_size, 1) * tau - other_sum) / Fraction(
            layer.carried_count, 1
        )
        taus_reversed.append(tau)

    taus = tuple(reversed(taus_reversed))
    tau_layer1 = taus[0]

    # 第 1 层反推待选槽位归一化磨损上限
    l1 = layers[0]
    if len(l1.other_slots) != l1.contract_size - 1:
        raise ValueError(
            f"反推第 1 层临界磨损时，layer[0].other_slots 应为 {l1.contract_size - 1} 件，当前为 {len(l1.other_slots)} 件"
        )
    l1_other_sum = sum((s.normalized_fraction for s in l1.other_slots), Fraction(0, 1))
    req_slot_norm = Fraction(l1.contract_size, 1) * tau_layer1 - l1_other_sum

    slot_lo = _to_fraction(target_slot_min_float)
    slot_hi = _to_fraction(target_slot_max_float)
    slot_span = slot_hi - slot_lo

    if req_slot_norm <= 0 or slot_span <= 0:
        return CrossLayerThresholdResult(
            feasible=False,
            target_boundary=target_boundary,
            target_exterior=target_ext,
            critical_slot_wear=None,
            critical_slot_wear_fraction=None,
            layer_avg_norm_thresholds=tuple(fraction_to_exact_decimal(t) for t in taus),
            explanation=(
                f"即使第 1 层待选件取最低磨损 {target_slot_min_float}，"
                f"最终产物磨损仍无法低于 {target_boundary}（{target_ext.value}）"
            ),
        )

    capped_norm = min(Fraction(1, 1), req_slot_norm)
    crit_frac = slot_lo + capped_norm * slot_span
    crit_dec = fraction_to_exact_decimal(crit_frac)

    return CrossLayerThresholdResult(
        feasible=True,
        target_boundary=target_boundary,
        target_exterior=target_ext,
        critical_slot_wear=crit_dec,
        critical_slot_wear_fraction=crit_frac,
        layer_avg_norm_thresholds=tuple(fraction_to_exact_decimal(t) for t in taus),
        explanation=(
            f"为使第 {len(layers)} 层最终产物「{final_spec.label or final_spec.dict_key}」"
            f"卡进 {target_ext.value} (< {target_boundary})，"
            f"第 1 层待选件磨损必须严格小于 {crit_dec}"
        ),
    )


def evaluate_candidate_bids(
    layers: Sequence[WearChainLayer],
    target_slot_dict_key: str,
    target_slot_min_float: Decimal,
    target_slot_max_float: Decimal,
    candidates: Sequence[CandidateSlotListing],
    other_total_expected_cost: Decimal,
    downstream_expected_payout_fn: Callable[[CrossLayerEvaluation], Decimal],
    target_min_profit: Decimal = Decimal("0"),
    preferred_exterior: Optional[Exterior] = None,
) -> list[BidEvaluationRow]:
    """对多个候选挂单逐件精确传递磨损并反推最高可接受采购价（Max Acceptable Bid）与决策建议。"""
    rows: list[BidEvaluationRow] = []

    for cand in candidates:
        slot_spec = WearSlotSpec(
            dict_key=target_slot_dict_key,
            min_float=target_slot_min_float,
            max_float=target_slot_max_float,
            wear=cand.exact_wear,
            label=cand.label or target_slot_dict_key,
        )
        chain_eval = propagate_multilayer_wear(layers, layer1_target_slot=slot_spec)
        final_out = chain_eval.final_outcomes[0]
        expected_payout = downstream_expected_payout_fn(chain_eval)

        fee_factor = Decimal("1") + cand.buyer_fee_rate
        raw_max_landed = expected_payout - other_total_expected_cost - target_min_profit
        max_bid = (raw_max_landed / fee_factor).quantize(Decimal("0.01"))
        margin = (max_bid - cand.current_price).quantize(Decimal("0.01"))

        hits_preferred = (
            preferred_exterior is None or final_out.exterior == preferred_exterior
        )

        if cand.current_price <= max_bid:
            if hits_preferred and margin > Decimal("0"):
                decision = "优先"
                reason = (
                    f"卡进{final_out.exterior.value}({final_out.exact_wear})，"
                    f"当前价低于最高可接受价 ¥{margin}"
                )
            else:
                decision = "备选"
                reason = (
                    f"产出{final_out.exterior.value}({final_out.exact_wear})，"
                    f"满足保本但安全边际 ¥{margin} 偏窄"
                )
        else:
            decision = "放弃"
            reason = (
                f"产出{final_out.exterior.value}({final_out.exact_wear})，"
                f"当前价超出最高可接受价 ¥{abs(margin)}"
            )

        rows.append(
            BidEvaluationRow(
                listing_uid=cand.listing_uid,
                platform=cand.platform,
                label=cand.label or cand.listing_uid,
                exact_wear=cand.exact_wear,
                current_price=cand.current_price,
                max_acceptable_bid=max_bid,
                margin=margin,
                final_wear=final_out.exact_wear,
                final_exterior=final_out.exterior,
                decision=decision,
                reason=reason,
            )
        )

    rank_order = {"优先": 0, "备选": 1, "放弃": 2}
    rows.sort(key=lambda r: (rank_order.get(r.decision, 9), -r.margin, r.current_price))
    return rows
