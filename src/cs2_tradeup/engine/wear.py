"""高精度磨损计算、未提前四舍五入分档与单件替换跨外观分界反推（用户故事 #7）。"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

from cs2_tradeup.domain import EXTERIOR_THRESHOLDS, Exterior, is_exterior_reachable


def to_exact_decimal(val: float | str | Decimal) -> Decimal:
    """将输入数值转为无二进制表示漂移的 Decimal（float 通过 str 转换避免 0.15 -> 0.14999999999999999）。"""
    if isinstance(val, Decimal):
        return val
    if isinstance(val, str):
        return Decimal(val.strip())
    return Decimal(str(val))


def classify_exterior_decimal(wear: Decimal) -> Exterior:
    """严格按未提前四舍五入的精确 Decimal 判定五档外观；恰好 0.07 属略有磨损。"""
    if wear < Decimal("0") or wear > Decimal("1.000000000001"):
        raise ValueError(f"磨损超出 [0, 1] 范围: {wear}")
    if wear < Decimal("0.07"):
        return Exterior.FACTORY_NEW
    if wear < Decimal("0.15"):
        return Exterior.MINIMAL_WEAR
    if wear < Decimal("0.38"):
        return Exterior.FIELD_TESTED
    if wear < Decimal("0.45"):
        return Exterior.WELL_WORN
    return Exterior.BATTLE_SCARRED


def compute_normalized_wear_decimal(
    item_wear: Decimal, min_float: Decimal, max_float: Decimal
) -> Decimal:
    """计算单件归一化磨损：(单件磨损 - 整款下限) / (整款上限 - 整款下限)，限制在 [0, 1]。

    零宽区间按约定取 0 并避免除零。
    """
    span = max_float - min_float
    if span <= Decimal("0"):
        return Decimal("0")
    raw = (item_wear - min_float) / span
    if raw < Decimal("0"):
        return Decimal("0")
    if raw > Decimal("1"):
        return Decimal("1")
    return raw


def compute_output_wear_decimal(
    avg_normalized_wear: Decimal, target_min: Decimal, target_max: Decimal
) -> Decimal:
    """计算有涂装产物预测磨损：目标下限 + 平均值 × (目标上限 - 目标下限)。"""
    return target_min + avg_normalized_wear * (target_max - target_min)


@dataclass(frozen=True)
class ReplacementBoundaryHint:
    """用户故事 #7：替换第 slot_index 件材料以跨过某外观分界线的临界磨损计算结果。"""

    slot_index: int  # 1..N
    current_item_label: str
    current_item_wear: Decimal
    item_min_float: Decimal
    item_max_float: Decimal
    target_boundary: Decimal  # 如 0.07, 0.15, 0.38, 0.45
    direction: str  # "upgrade_better" (使产物 < boundary) | "downgrade_worse" (使产物 >= boundary)
    target_exterior: Exterior
    feasible_with_single_swap: bool
    critical_item_wear: Optional[Decimal]  # 替换该件所需的临界磨损（upgrade 时需严格小于此值）
    explanation: str


def analyze_single_item_boundary_crossings(
    slot_labels: list[str],
    slot_wears: list[Decimal],
    slot_bounds: list[tuple[Decimal, Decimal]],
    slot_norms: list[Decimal],
    target_min: Decimal,
    target_max: Decimal,
    current_output_wear: Decimal,
) -> list[ReplacementBoundaryHint]:
    """针对一种有涂装产物，逐件反推仅替换一件材料能否跨过相邻外观分界及所需临界磨损。"""
    n = len(slot_norms)
    target_span = target_max - target_min
    if n == 0 or target_span <= Decimal("0"):
        return []

    current_ext = classify_exterior_decimal(current_output_wear)
    total_norm = sum(slot_norms, Decimal("0"))
    hints: list[ReplacementBoundaryHint] = []

    for th_float in EXTERIOR_THRESHOLDS:
        theta = Decimal(str(th_float))
        # 只分析落在目标整款可达开区间 (target_min, target_max) 内的外观分界线
        if not (target_min < theta < target_max):
            continue

        needed_total_norm = Decimal(n) * ((theta - target_min) / target_span)
        if current_output_wear >= theta:
            direction = "upgrade_better"
            better_ext = classify_exterior_decimal(theta - Decimal("0.000001"))
            if better_ext == current_ext:
                continue
            target_ext = better_ext
            for idx in range(n):
                other_sum = total_norm - slot_norms[idx]
                req_norm = needed_total_norm - other_sum
                lo_i, hi_i = slot_bounds[idx]
                span_i = hi_i - lo_i
                if req_norm <= Decimal("0") or span_i <= Decimal("0"):
                    hints.append(
                        ReplacementBoundaryHint(
                            slot_index=idx + 1,
                            current_item_label=slot_labels[idx],
                            current_item_wear=slot_wears[idx],
                            item_min_float=lo_i,
                            item_max_float=hi_i,
                            target_boundary=theta,
                            direction=direction,
                            target_exterior=target_ext,
                            feasible_with_single_swap=False,
                            critical_item_wear=None,
                            explanation=(
                                f"仅替换第 {idx + 1} 件无法升至「{target_ext.value}」(< {theta})："
                                f"即使换为最低磨损 {lo_i}，产物磨损仍不低于 {theta}"
                            ),
                        )
                    )
                else:
                    capped_norm = min(Decimal("1"), req_norm)
                    crit_wear = lo_i + capped_norm * span_i
                    hints.append(
                        ReplacementBoundaryHint(
                            slot_index=idx + 1,
                            current_item_label=slot_labels[idx],
                            current_item_wear=slot_wears[idx],
                            item_min_float=lo_i,
                            item_max_float=hi_i,
                            target_boundary=theta,
                            direction=direction,
                            target_exterior=target_ext,
                            feasible_with_single_swap=True,
                            critical_item_wear=crit_wear,
                            explanation=(
                                f"将第 {idx + 1} 件（当前 {slot_wears[idx]}）替换为同区间磨损 < {crit_wear:.6f} 的材料，"
                                f"产物将跨过 {theta} 升档为「{target_ext.value}」"
                            ),
                        )
                    )
        else:
            # 当前磨损 < theta：分析放宽哪件材料到 >= 某阈值会跌入下一档（便于换高磨便宜垫子省成本）
            direction = "downgrade_worse"
            worse_ext = classify_exterior_decimal(theta)
            target_ext = worse_ext
            for idx in range(n):
                other_sum = total_norm - slot_norms[idx]
                req_norm = needed_total_norm - other_sum
                lo_i, hi_i = slot_bounds[idx]
                span_i = hi_i - lo_i
                if req_norm > Decimal("1") or span_i <= Decimal("0"):
                    continue
                crit_wear = lo_i + max(Decimal("0"), req_norm) * span_i
                hints.append(
                    ReplacementBoundaryHint(
                        slot_index=idx + 1,
                        current_item_label=slot_labels[idx],
                        current_item_wear=slot_wears[idx],
                        item_min_float=lo_i,
                        item_max_float=hi_i,
                        target_boundary=theta,
                        direction=direction,
                        target_exterior=target_ext,
                        feasible_with_single_swap=True,
                        critical_item_wear=crit_wear,
                        explanation=(
                            f"第 {idx + 1} 件磨损放宽安全上限：只要保持 < {crit_wear:.6f} 即可维持 < {theta}；"
                            f"若 ≥ {crit_wear:.6f} 产物将降档为「{target_ext.value}」"
                        ),
                    )
                )

    return hints
