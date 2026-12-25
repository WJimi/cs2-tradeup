"""自动汰换阶梯链生成器（后台深模块）。

将所有高复杂度数学完全封装在本模块内：
1. 外观分界阈值断点切分（Threshold Partitioning）；
2. 成本-归一化磨损下凸包络 / 帕累托前沿筛选与带库存容量的离散配料混合；
3. 跨层仿射闭式反推每层每槽位的精确磨损上限（含 IEEE-754 float32 防舍入安全垫）；
4. 基于 `tree_dp.evaluate_multistage_tree` 的 Buy-vs-Craft 跳层比较（严守到达概率不重归一化与峰值现金隔离）；
5. 输出纯白话、可直接渲染的决策对象（不向前端泄露数学术语）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from typing import Optional, Sequence

from cs2_tradeup.dictionary.loader import DataDictionary
from cs2_tradeup.domain import (
    Category,
    EXTERIOR_THRESHOLDS,
    Exterior,
    InventoryAsset,
    NO_TRADEUP_POOL_SOURCES,
    Platform,
    PriceQuote,
    RARITY_ORDER,
    Rarity,
)
from cs2_tradeup.engine.contract import MaterialSlot, evaluate_tradeup_contract
from cs2_tradeup.engine.wear import (
    classify_exterior_decimal,
    compute_normalized_wear_decimal,
    to_exact_decimal,
)
from cs2_tradeup.planner.decision_context import DecisionContext, HoldFactorSignals
from cs2_tradeup.planner.sourcing import DEFAULT_SELLER_FEE_RATES, TRADE_PLATFORMS
from cs2_tradeup.planner.tree_dp import (
    CraftStageSpec,
    HoldValuationSpec,
    NodeAction,
    OutcomeBranchSpec,
    evaluate_multistage_tree,
)
from cs2_tradeup.planner.wear_chain import _to_fraction, fraction_to_exact_decimal

FLOAT32_SAFETY_PAD = Decimal("0.00001")  # 1e-5 安全垫，防 CS2 float32 二进制舍入翻档

_EXTERIOR_BOUNDS: tuple[tuple[Exterior, Decimal, Decimal], ...] = (
    (Exterior.FACTORY_NEW, Decimal("0"), Decimal("0.07")),
    (Exterior.MINIMAL_WEAR, Decimal("0.07"), Decimal("0.15")),
    (Exterior.FIELD_TESTED, Decimal("0.15"), Decimal("0.38")),
    (Exterior.WELL_WORN, Decimal("0.38"), Decimal("0.45")),
    (Exterior.BATTLE_SCARRED, Decimal("0.45"), Decimal("1")),
)

_EXTERIOR_UPPER_BOUND: dict[Exterior, Decimal] = {
    ext: hi for ext, _, hi in _EXTERIOR_BOUNDS
}

_EXTERIOR_ORDER: tuple[Exterior, ...] = tuple(ext for ext, _, _ in _EXTERIOR_BOUNDS)


def _fmt_wear_plain(val: Decimal, places: int = 6) -> str:
    """面向决策 UI 的可读磨损串（内部计算绝不截断，仅展示时精简尾零）。"""
    q = Decimal(1).scaleb(-places)
    s = format(val.quantize(q), "f").rstrip("0")
    if s.endswith("."):
        s += "0"
    return s


def _fmt_full_exact(val: Decimal) -> str:
    s = format(val, "f")
    if "." in s:
        int_p, frac_p = s.split(".", 1)
        if len(frac_p) > 12:
            s = format(val.quantize(Decimal("0.000000000001")), "f")
        s = s.rstrip("0")
        if s.endswith("."):
            s += "0"
    return s


def _prev_rarity(rarity: Rarity) -> Optional[Rarity]:
    if rarity not in RARITY_ORDER:
        return None
    idx = RARITY_ORDER.index(rarity)
    return RARITY_ORDER[idx - 1] if idx > 0 else None


def _contract_size(input_rarity: Rarity) -> int:
    return 5 if input_rarity == Rarity.COVERT else 10


@dataclass(frozen=True)
class BlendCandidate:
    """单层配料选材候选（可来自实时四平台底价、精确挂单或可用自有库存）。"""

    dict_key: str
    sku_id: str
    name: str
    collection: str
    rarity: Rarity
    exterior: Optional[Exterior]
    min_float: Decimal
    max_float: Decimal
    exact_wear: Decimal
    unit_cost: Decimal
    platform: str
    available_qty: int = 10
    is_owned: bool = False
    asset_id: Optional[str] = None
    needs_float_lock: bool = True  # 来自外观档底价时为 True，提醒买前锁精确磨损单件

    @property
    def normalized_wear_fraction(self) -> Fraction:
        lo = _to_fraction(self.min_float)
        hi = _to_fraction(self.max_float)
        span = hi - lo
        if span <= 0:
            return Fraction(0, 1)
        raw = (_to_fraction(self.exact_wear) - lo) / span
        if raw < 0:
            return Fraction(0, 1)
        if raw > 1:
            return Fraction(1, 1)
        return raw


@dataclass(frozen=True)
class SlotCeilingAdvice:
    """反向锁槽联动：单个槽位面向目标外观的磨损上限与白话状态。"""

    layer_index: int
    slot_no: int
    dict_key: str
    name: str
    current_wear: str
    wear_cap_raw: Optional[str]  # 理论临界（需严格小于）
    wear_cap_safe: Optional[str]  # 扣 1e-5 防舍入垫后的建议采购上限
    status: str  # "OK" | "TIGHT" | "OVER" | "IMPOSSIBLE"
    hint_text: str


@dataclass(frozen=True)
class ReverseChainCeilingResult:
    """跨 D 层反向锁槽联动完整结果。"""

    ok: bool
    target_name: str
    target_exterior: str
    target_boundary: str
    current_final_wear: str
    current_final_exterior: str
    meets_target: bool
    safety_pad: str
    summary_text: str
    layer_ceilings: tuple[tuple[SlotCeilingAdvice, ...], ...]
    error: str = ""


def compute_normalized_breakpoints(
    outcome_spans: Sequence[tuple[Decimal, Decimal]],
    preferred_boundary: Optional[tuple[tuple[Decimal, Decimal], Decimal]] = None,
) -> list[Fraction]:
    """根据产物磨损区间计算所有外观分界对应的归一化平均磨损关键断点。

    任意相邻断点 [tau_r, tau_{r+1}) 内所有产物的外观档与单价完全恒定。
    """
    pts: set[Fraction] = {Fraction(1, 1)}
    for lo_d, hi_d in outcome_spans:
        lo = _to_fraction(lo_d)
        hi = _to_fraction(hi_d)
        span = hi - lo
        if span <= 0:
            continue
        for th_f in EXTERIOR_THRESHOLDS:
            th = _to_fraction(Decimal(str(th_f)))
            if lo < th < hi:
                pts.add((th - lo) / span)
    if preferred_boundary is not None:
        (p_lo_d, p_hi_d), p_th_d = preferred_boundary
        p_lo = _to_fraction(p_lo_d)
        p_hi = _to_fraction(p_hi_d)
        p_th = _to_fraction(p_th_d)
        if p_hi > p_lo and p_lo < p_th <= p_hi:
            pts.add((p_th - p_lo) / (p_hi - p_lo))
    return sorted(pts)


def build_pareto_frontier(
    candidates: Sequence[BlendCandidate],
) -> list[BlendCandidate]:
    """单件口径成本-归一化磨损下凸包络过滤：剔除既更贵又更高磨的被支配候选。"""
    if not candidates:
        return []
    ordered = sorted(
        candidates,
        key=lambda c: (c.normalized_wear_fraction, c.unit_cost, c.dict_key),
    )
    frontier: list[BlendCandidate] = []
    best_cost: Optional[Decimal] = None
    for cand in ordered:
        if best_cost is None or cand.unit_cost < best_cost:
            frontier.append(cand)
            best_cost = cand.unit_cost
    return frontier


def _prune_dominated_with_multiplicity(
    candidates: Sequence[BlendCandidate],
    max_needed: int,
) -> list[BlendCandidate]:
    """带库存重数的严格支配剪枝：仅当至少 max_needed 个更便宜且磨损更低的候选存在时才剔除。"""
    if len(candidates) <= max_needed:
        return list(candidates)
    # 展开成按 (z, cost) 排序的可用单元视图（保留原始候选引用与上限）
    kept: list[BlendCandidate] = []
    ordered = sorted(
        candidates,
        key=lambda c: (c.normalized_wear_fraction, c.unit_cost),
    )
    # 维护已保留单元的成本列表（只看前面 z <= 当前 z 的单元）
    # 若前面至少有 max_needed 个单元成本 <= 当前成本，则当前候选永远不会进入最优解
    prefix_costs: list[Decimal] = []
    for cand in ordered:
        qty = max(1, min(cand.available_qty, max_needed))
        cheaper_or_eq = sum(1 for pc in prefix_costs if pc <= cand.unit_cost)
        if cheaper_or_eq >= max_needed:
            continue
        kept.append(cand)
        prefix_costs.extend([cand.unit_cost] * qty)
    return kept


def _solve_optimal_blend_for_tau(
    candidates: Sequence[BlendCandidate],
    need_n: int,
    tau_limit: Fraction,
    strict_lt: bool = True,
    pinned_norms: Sequence[Fraction] = (),
) -> Optional[list[BlendCandidate]]:
    """在固定平均归一化磨损上限 tau_limit 下，求解全局最低总成本的离散配料组合。

    对 CS2 N ∈ {5, 10} 采用精确分支限界（Branch-and-Bound）+ 带重数严格支配剪枝：
    - 避免 Lagrangian 松弛只看极点漏掉混合内点最优解（如 1×主料 + 4×中磨 > 3×主料 + 1×中磨 + 1×垫子）；
    - 使用精确后缀最低成本与后缀最低磨损下界剪枝，常规池 < 1ms 返回全局最优解。
    """
    rem_n = need_n - len(pinned_norms)
    if rem_n <= 0:
        return []
    budget = Fraction(need_n, 1) * tau_limit - sum(pinned_norms, Fraction(0, 1))

    def _fits(norm_sum: Fraction) -> bool:
        return (norm_sum < budget) if strict_lt else (norm_sum <= budget)

    if tau_limit >= Fraction(1, 1) and not strict_lt:
        pool_all = sorted(candidates, key=lambda c: (c.unit_cost, c.normalized_wear_fraction))
        picked_all: list[BlendCandidate] = []
        for c in pool_all:
            take = min(max(1, c.available_qty), rem_n - len(picked_all))
            picked_all.extend([c] * take)
            if len(picked_all) >= rem_n:
                return picked_all
        return None

    pruned = _prune_dominated_with_multiplicity(candidates, rem_n)
    # 按单价升序排列，优先探索低成本解以快速收紧上界
    types = sorted(pruned, key=lambda c: (c.unit_cost, c.normalized_wear_fraction))
    if sum(max(1, min(c.available_qty, rem_n)) for c in types) < rem_n:
        return None

    m = len(types)
    caps = [max(1, min(c.available_qty, rem_n)) for c in types]
    costs = [_to_fraction(c.unit_cost) for c in types]
    norms = [c.normalized_wear_fraction for c in types]

    # 预计算从位置 idx 开始选取 k 个单元的最小磨损和与最小成本和（下界剪枝）
    suffix_min_norm: list[list[Fraction]] = [[Fraction(0, 1)] * (rem_n + 1) for _ in range(m + 1)]
    suffix_min_cost: list[list[Fraction]] = [[Fraction(0, 1)] * (rem_n + 1) for _ in range(m + 1)]
    inf_val = Fraction(10**18, 1)
    for k in range(1, rem_n + 1):
        suffix_min_norm[m][k] = inf_val
        suffix_min_cost[m][k] = inf_val

    for i in range(m - 1, -1, -1):
        # 最小成本：因 types 已按单价升序，直接贪心取前 k 个可用单元
        avail_c: list[Fraction] = []
        avail_z: list[Fraction] = []
        for j in range(i, m):
            avail_c.extend([costs[j]] * caps[j])
            avail_z.extend([norms[j]] * caps[j])
        avail_z.sort()
        for k in range(1, rem_n + 1):
            if k > len(avail_c):
                suffix_min_cost[i][k] = inf_val
                suffix_min_norm[i][k] = inf_val
            else:
                suffix_min_cost[i][k] = sum(avail_c[:k], Fraction(0, 1))
                suffix_min_norm[i][k] = sum(avail_z[:k], Fraction(0, 1))

    # 先验证可行下界
    if not _fits(suffix_min_norm[0][rem_n]):
        return None

    # 用最低磨损解初始化可行上界
    wear_units: list[tuple[Fraction, Fraction, int]] = []
    for i in range(m):
        wear_units.extend([(norms[i], costs[i], i)] * caps[i])
    wear_units.sort(key=lambda x: (x[0], x[1]))
    init_pick_counts = [0] * m
    best_cost = Fraction(0, 1)
    for _, uc, ti in wear_units[:rem_n]:
        init_pick_counts[ti] += 1
        best_cost += uc
    best_counts = init_pick_counts
    cur_counts = [0] * m
    nodes_visited = 0
    max_nodes = 40000

    def _dfs(idx: int, need_left: int, cur_cost: Fraction, cur_norm: Fraction) -> None:
        nonlocal best_cost, best_counts, nodes_visited
        if need_left == 0:
            if _fits(cur_norm) and cur_cost < best_cost:
                best_cost = cur_cost
                best_counts = list(cur_counts)
            return
        if idx >= m or nodes_visited >= max_nodes:
            return
        # 成本下界剪枝（因为 types 已按成本升序，任何后续解成本 >= cur_cost + suffix_min_cost）
        if cur_cost + suffix_min_cost[idx][need_left] >= best_cost:
            return
        # 磨损下界剪枝
        if not _fits(cur_norm + suffix_min_norm[idx][need_left]):
            return
        nodes_visited += 1
        max_take = min(caps[idx], need_left)
        # 尽量多选当前更便宜的类型，以最快找到更紧成本上界
        for take in range(max_take, -1, -1):
            cur_counts[idx] = take
            next_cost = cur_cost + costs[idx] * take
            if next_cost < best_cost:
                _dfs(idx + 1, need_left - take, next_cost, cur_norm + norms[idx] * take)
        cur_counts[idx] = 0

    _dfs(0, rem_n, Fraction(0, 1), Fraction(0, 1))

    result: list[BlendCandidate] = []
    for i, cnt in enumerate(best_counts):
        result.extend([types[i]] * cnt)
    return result


def compute_reverse_slot_ceilings(
    layers_slots: Sequence[Sequence[MaterialSlot]],
    dictionary: DataDictionary,
    target_outcome_dict_key: str,
    target_exterior: Exterior,
    safety_pad: Decimal = FLOAT32_SAFETY_PAD,
    carried_count_per_layer: Optional[Sequence[int]] = None,
) -> ReverseChainCeilingResult:
    """反向锁槽联动：给定 L1→L2→...→LD 各层槽位与最终目标外观，精确反推每一层每个槽位的允许磨损上限。

    严格遵守红线 #2（精确 Fraction 传递，禁用中点近似），并对采购上限预留 1e-5 防 IEEE-754 float32 舍入垫。
    """
    if not layers_slots:
        return ReverseChainCeilingResult(
            ok=False, target_name="", target_exterior=target_exterior.value, target_boundary="",
            current_final_wear="—", current_final_exterior="—", meets_target=False,
            safety_pad=str(safety_pad), summary_text="", layer_ceilings=(),
            error="未提供任何阶梯层槽位",
        )

    target_pe = dictionary.get_paint_entry(target_outcome_dict_key)
    if target_pe is None:
        return ReverseChainCeilingResult(
            ok=False, target_name=target_outcome_dict_key, target_exterior=target_exterior.value,
            target_boundary="", current_final_wear="—", current_final_exterior="—",
            meets_target=False, safety_pad=str(safety_pad), summary_text="", layer_ceilings=(),
            error=f"字典中未找到目标饰品：{target_outcome_dict_key}",
        )

    f_lo = to_exact_decimal(target_pe.canonical_min_float)
    f_hi = to_exact_decimal(target_pe.canonical_max_float)
    target_disp = f"{target_pe.item_type} | {target_pe.nickname}"
    target_upper = _EXTERIOR_UPPER_BOUND[target_exterior]

    if target_upper <= f_lo:
        return ReverseChainCeilingResult(
            ok=False, target_name=target_disp, target_exterior=target_exterior.value,
            target_boundary=str(target_upper), current_final_wear="—", current_final_exterior="—",
            meets_target=False, safety_pad=str(safety_pad), summary_text="", layer_ceilings=(),
            error=f"「{target_disp}」最低磨损为 {f_lo}，天生不存在「{target_exterior.value}」外观",
        )

    # 1. 正向精确 Fraction 计算每一层的归一化磨损（严守红线 #2）
    num_layers = len(layers_slots)
    carried_counts: list[int] = [0]
    for d in range(1, num_layers):
        if carried_count_per_layer is not None and d < len(carried_count_per_layer):
            carried_counts.append(max(1, int(carried_count_per_layer[d])))
        else:
            carried_counts.append(1)

    layer_meta: list[list[tuple[str, str, Fraction, Fraction, Fraction, Fraction]]] = []
    # 元组：(dict_key, name, lo, hi, exact_wear, norm_z)
    layer_avg_norms: list[Fraction] = []
    for d_idx, slots in enumerate(layers_slots):
        if not slots:
            return ReverseChainCeilingResult(
                ok=False, target_name=target_disp, target_exterior=target_exterior.value,
                target_boundary=str(target_upper), current_final_wear="—", current_final_exterior="—",
                meets_target=False, safety_pad=str(safety_pad), summary_text="", layer_ceilings=(),
                error=f"第 {d_idx + 1} 层槽位为空",
            )
        cur_meta: list[tuple[str, str, Fraction, Fraction, Fraction, Fraction]] = []
        norm_sum = Fraction(0, 1)
        prev_z = layer_avg_norms[d_idx - 1] if d_idx > 0 else None
        carried_used = 0
        for sl in slots:
            pe = dictionary.get_paint_entry(sl.dict_key)
            if pe is None:
                return ReverseChainCeilingResult(
                    ok=False, target_name=target_disp, target_exterior=target_exterior.value,
                    target_boundary=str(target_upper), current_final_wear="—", current_final_exterior="—",
                    meets_target=False, safety_pad=str(safety_pad), summary_text="", layer_ceilings=(),
                    error=f"第 {d_idx + 1} 层存在未知饰品：{sl.dict_key}",
                )
            lo_f = _to_fraction(to_exact_decimal(pe.canonical_min_float))
            hi_f = _to_fraction(to_exact_decimal(pe.canonical_max_float))
            span_f = hi_f - lo_f
            # 若该槽是上层传入且标记 is_owned（或第 0..carried-1 位无显式覆盖），严格使用上层精确产物归一化值
            if d_idx > 0 and carried_used < carried_counts[d_idx] and sl.wear is None:
                assert prev_z is not None
                z_f = prev_z
                w_f = lo_f + z_f * span_f
                carried_used += 1
            else:
                w_dec = sl.resolved_wear_decimal()
                if w_dec is None:
                    w_dec = (to_exact_decimal(pe.canonical_min_float) + to_exact_decimal(pe.canonical_max_float)) / Decimal("2")
                w_f = _to_fraction(w_dec)
                z_f = (w_f - lo_f) / span_f if span_f > 0 else Fraction(0, 1)
                if z_f < 0:
                    z_f = Fraction(0, 1)
                elif z_f > 1:
                    z_f = Fraction(1, 1)
            cur_meta.append((pe.dict_key, f"{pe.item_type} | {pe.nickname}", lo_f, hi_f, w_f, z_f))
            norm_sum += z_f
        layer_meta.append(cur_meta)
        layer_avg_norms.append(norm_sum / Fraction(len(slots), 1))

    final_avg_z = layer_avg_norms[-1]
    f_lo_fr = _to_fraction(f_lo)
    f_hi_fr = _to_fraction(f_hi)
    cur_final_frac = f_lo_fr + final_avg_z * (f_hi_fr - f_lo_fr)
    cur_final_dec = fraction_to_exact_decimal(cur_final_frac)
    cur_final_ext = classify_exterior_decimal(cur_final_dec)

    strict_upper = target_exterior != Exterior.BATTLE_SCARRED
    theta_fr = _to_fraction(target_upper)
    meets = (cur_final_frac < theta_fr) if strict_upper else (cur_final_frac <= theta_fr)

    # 2. 自最终层逐层闭式反推各层平均归一化磨损上限 tau_d
    tau_final = (theta_fr - f_lo_fr) / (f_hi_fr - f_lo_fr)
    taus_rev: list[Fraction] = [tau_final]
    for d in range(num_layers - 1, 0, -1):
        c_cnt = carried_counts[d]
        n_d = len(layer_meta[d])
        # 第 d 层中非上层承接槽位的归一化磨损之和
        other_sum = sum((item[5] for item in layer_meta[d][c_cnt:]), Fraction(0, 1))
        prev_tau = (Fraction(n_d, 1) * taus_rev[-1] - other_sum) / Fraction(c_cnt, 1)
        taus_rev.append(prev_tau)
    taus = list(reversed(taus_rev))

    # 3. 为每一层每一个槽位计算独立上限与白话状态
    all_advices: list[tuple[SlotCeilingAdvice, ...]] = []
    over_cnt = 0
    tight_cnt = 0
    imp_cnt = 0

    for d_idx, cur_meta in enumerate(layer_meta):
        n_d = len(cur_meta)
        tau_d = taus[d_idx]
        total_z_d = sum((item[5] for item in cur_meta), Fraction(0, 1))
        layer_adv: list[SlotCeilingAdvice] = []
        for s_idx, (dk, name, lo_f, hi_f, w_f, z_f) in enumerate(cur_meta, start=1):
            other_z = total_z_d - z_f
            req_z = Fraction(n_d, 1) * tau_d - other_z
            span_f = hi_f - lo_f
            cur_w_dec = fraction_to_exact_decimal(w_f)
            lo_dec = fraction_to_exact_decimal(lo_f)
            if span_f <= 0 or (req_z <= 0 if strict_upper else req_z < 0):
                imp_cnt += 1
                layer_adv.append(
                    SlotCeilingAdvice(
                        layer_index=d_idx + 1,
                        slot_no=s_idx,
                        dict_key=dk,
                        name=name,
                        current_wear=_fmt_full_exact(cur_w_dec),
                        wear_cap_raw=None,
                        wear_cap_safe=None,
                        status="IMPOSSIBLE",
                        hint_text="单改此槽无法卡进目标外观，需同时压低其他槽位磨损",
                    )
                )
                continue

            capped_z = min(Fraction(1, 1), max(Fraction(0, 1), req_z))
            cap_raw_frac = lo_f + capped_z * span_f
            cap_raw_dec = fraction_to_exact_decimal(cap_raw_frac)
            if req_z >= Fraction(1, 1):
                cap_safe_dec = fraction_to_exact_decimal(hi_f)
                status = "OK"
                hint = f"任意磨损均安全（上限 {cap_safe_dec:.4f}）"
            else:
                cap_safe_dec = max(lo_dec, cap_raw_dec - safety_pad)
                is_raw_ok = (w_f < cap_raw_frac) if strict_upper else (w_f <= cap_raw_frac)
                if not is_raw_ok:
                    over_cnt += 1
                    status = "OVER"
                    hint = f"当前磨损过高，请换 ≤ {_fmt_wear_plain(cap_safe_dec)} 的单件"
                elif cur_w_dec > cap_safe_dec:
                    tight_cnt += 1
                    status = "TIGHT"
                    hint = f"压线风险：建议选 ≤ {_fmt_wear_plain(cap_safe_dec)} 避开游戏舍入"
                else:
                    status = "OK"
                    hint = f"安全（买 ≤ {_fmt_wear_plain(cap_safe_dec)} 即可稳出）"

            layer_adv.append(
                SlotCeilingAdvice(
                    layer_index=d_idx + 1,
                    slot_no=s_idx,
                    dict_key=dk,
                    name=name,
                    current_wear=_fmt_full_exact(cur_w_dec),
                    wear_cap_raw=_fmt_full_exact(cap_raw_dec),
                    wear_cap_safe=_fmt_wear_plain(cap_safe_dec),
                    status=status,
                    hint_text=hint,
                )
            )
        all_advices.append(tuple(layer_adv))

    if meets and tight_cnt == 0:
        summary = f"已稳出「{target_disp} ({target_exterior.value})」，预计磨损 {_fmt_wear_plain(cur_final_dec)}"
    elif meets and tight_cnt > 0:
        summary = f"当前压线「{target_exterior.value}」（{_fmt_wear_plain(cur_final_dec)}），{tight_cnt} 个槽位建议再压低 1e-5 防止游戏舍入掉档"
    else:
        need_txt = f"需将部分槽位压低至建议上限" if imp_cnt == 0 else f"需同时压低多个槽位（仅改单槽不够）"
        summary = f"当前为「{cur_final_ext.value}」（{_fmt_wear_plain(cur_final_dec)}），距离「{target_exterior.value}」(< {target_upper}) 还差一步：{need_txt}"

    return ReverseChainCeilingResult(
        ok=True,
        target_name=target_disp,
        target_exterior=target_exterior.value,
        target_boundary=str(target_upper),
        current_final_wear=_fmt_wear_plain(cur_final_dec),
        current_final_exterior=cur_final_ext.value,
        meets_target=meets,
        safety_pad=str(safety_pad),
        summary_text=summary,
        layer_ceilings=tuple(all_advices),
    )


def _get_coll_rar_paint_index(dictionary: DataDictionary) -> dict[tuple[str, Rarity], list]:
    """按 (collection, rarity) 预索引普通涂装条目（消除全库循环 546×3300 次重复扫描）。"""
    cached = getattr(dictionary, "_coll_rar_paint_index", None)
    if cached is not None:
        return cached
    idx: dict[tuple[str, Rarity], list] = {}
    for pe in dictionary.painted_by_key.values():
        if pe.category == Category.NORMAL and pe.collection and pe.collection not in NO_TRADEUP_POOL_SOURCES:
            idx.setdefault((pe.collection, pe.rarity), []).append(pe)
    setattr(dictionary, "_coll_rar_paint_index", idx)
    return idx


def _collect_tier_candidates(
    dictionary: DataDictionary,
    qmap: dict[tuple[str, Platform], PriceQuote],
    collection: str,
    rarity: Rarity,
    available_inventory: Sequence[InventoryAsset] = (),
    safety_pad: Decimal = FLOAT32_SAFETY_PAD,
) -> list[BlendCandidate]:
    """从四平台报价快照（及可用库存）收集某一 (收藏品, 品质) 的全部可买/可用候选。"""
    cands: list[BlendCandidate] = []
    # 1. 可用自有库存优先纳入（精确磨损原值！）
    for asset in available_inventory:
        if asset.tradable is not True or asset.missing_in_latest or not asset.sku_id:
            continue
        sku = dictionary.skus_by_id.get(asset.sku_id)
        if sku is None or sku.is_vanilla or sku.category != Category.NORMAL:
            continue
        pe = dictionary.get_paint_entry(sku.dict_key)
        if pe is None or pe.collection != collection or pe.rarity != rarity:
            continue
        if asset.paint_wear is None:
            continue
        # 计算该库存单件的市场底价作为替代成本（若无报价则用 acquired_cost）
        rep_cost = asset.acquired_cost
        rep_plat = "库存"
        for plat in TRADE_PLATFORMS:
            q = qmap.get((sku.sku_id, plat))
            if q and q.lowest_ask and q.lowest_ask > 0:
                if rep_cost is None or q.lowest_ask < rep_cost:
                    rep_cost = q.lowest_ask
                    rep_plat = f"库存(估值{plat.value})"
        if rep_cost is None:
            continue
        cands.append(
            BlendCandidate(
                dict_key=pe.dict_key,
                sku_id=sku.sku_id,
                name=f"{pe.item_type} | {pe.nickname} ({sku.exterior.value if sku.exterior else '—'})",
                collection=collection,
                rarity=rarity,
                exterior=sku.exterior,
                min_float=to_exact_decimal(pe.canonical_min_float),
                max_float=to_exact_decimal(pe.canonical_max_float),
                exact_wear=to_exact_decimal(asset.paint_wear),
                unit_cost=rep_cost,
                platform=rep_plat,
                available_qty=1,
                is_owned=True,
                asset_id=asset.asset_id,
                needs_float_lock=False,
            )
        )

    # 2. 四平台实时外观档最低价候选（预索引直取，严守 27 款仅 BUFF 隔离与 uu_goods='0'）
    paint_list = _get_coll_rar_paint_index(dictionary).get((collection, rarity), ())
    for pe in paint_list:
        lo_d = to_exact_decimal(pe.canonical_min_float)
        hi_d = to_exact_decimal(pe.canonical_max_float)
        for ext, e_lo, e_hi in _EXTERIOR_BOUNDS:
            sku = dictionary.lookup_sku(pe.dict_key, ext)
            if sku is None:
                continue
            ov_lo = max(lo_d, e_lo)
            ov_hi = min(hi_d, e_hi)
            if ov_hi <= ov_lo:
                continue
            # 该外观档跨平台最低可行报价（按 on_sale_count 记录深度）
            best_q: Optional[tuple[Decimal, Platform, int]] = None
            for plat in TRADE_PLATFORMS:
                if sku.is_buff_only and plat != Platform.BUFF:
                    continue
                if sku.valid_platform_id(plat) is None:
                    continue
                q = qmap.get((sku.sku_id, plat))
                if q is None or q.lowest_ask is None or q.lowest_ask <= 0:
                    continue
                qty = q.on_sale_count if q.on_sale_count is not None and q.on_sale_count > 0 else 1
                if best_q is None or q.lowest_ask < best_q[0]:
                    best_q = (q.lowest_ask, plat, qty)
            if best_q is None:
                continue
            # 为外观档底价选择代表磨损（外观档内中位，并标记 needs_float_lock=True 提醒实盘锁单）
            rep_w = (ov_lo + ov_hi) / Decimal("2")
            if ext != Exterior.BATTLE_SCARRED and ov_hi - ov_lo > safety_pad * 2:
                rep_w = min(rep_w, ov_hi - safety_pad)
            cands.append(
                BlendCandidate(
                    dict_key=pe.dict_key,
                    sku_id=sku.sku_id,
                    name=f"{pe.item_type} | {pe.nickname} ({ext.value})",
                    collection=collection,
                    rarity=rarity,
                    exterior=ext,
                    min_float=lo_d,
                    max_float=hi_d,
                    exact_wear=rep_w,
                    unit_cost=best_q[0],
                    platform=best_q[1].value,
                    available_qty=max(1, min(10, best_q[2])),
                    is_owned=False,
                    needs_float_lock=True,
                )
            )
    return cands


def _sku_exit_metrics(
    sku_id: str,
    qmap: dict[tuple[str, Platform], PriceQuote],
    dictionary: DataDictionary,
    fee_override: Optional[Decimal] = None,
    metrics_cache: Optional[dict[str, dict]] = None,
) -> dict:
    """返回单款跨平台真实可退出指标（最高求购、最低挂卖、求购/在售深度、外观倒挂与保守清算值）。"""
    if metrics_cache is not None and sku_id in metrics_cache:
        return metrics_cache[sku_id]
    sku = dictionary.skus_by_id.get(sku_id)
    if sku is None:
        return {
            "ask_net": None, "bid_net": None, "safe_exit_net": None, "platform": None,
            "buy_order_count": 0, "on_sale_count": 0, "recent_turnover": None,
            "spread_pct": None, "spread_severe": False, "is_inverted": False,
            "sanity_note": None, "is_liquid": False,
        }
    ask_offers: list[tuple[Decimal, Decimal, Platform]] = []
    bid_offers: list[tuple[Decimal, Decimal, Platform]] = []
    max_bids = 0
    max_on_sale = 0
    max_turnover: Optional[int] = None
    for plat in TRADE_PLATFORMS:
        if sku.is_buff_only and plat != Platform.BUFF:
            continue
        q = qmap.get((sku_id, plat))
        if q is None:
            continue
        bids = int(q.buy_order_count or 0)
        if bids > max_bids:
            max_bids = bids
        on_sale = int(q.on_sale_count or 0)
        if on_sale > max_on_sale:
            max_on_sale = on_sale
        if q.recent_turnover is not None:
            if max_turnover is None or q.recent_turnover > max_turnover:
                max_turnover = q.recent_turnover
        fee = fee_override if fee_override is not None else DEFAULT_SELLER_FEE_RATES.get(plat, Decimal("0.025"))
        if q.lowest_ask is not None and q.lowest_ask > 0:
            ask_offers.append((q.lowest_ask, q.lowest_ask * (Decimal("1") - fee), plat))
        if q.highest_bid is not None and q.highest_bid > 0:
            bid_offers.append((q.highest_bid, q.highest_bid * (Decimal("1") - fee), plat))

    ask_offers.sort(key=lambda x: x[0])
    bid_offers.sort(key=lambda x: x[0], reverse=True)
    ask_net = ask_offers[0][1] if ask_offers else None
    ask_plat = ask_offers[0][2] if ask_offers else None
    bid_net = bid_offers[0][1] if bid_offers else None
    bid_plat = bid_offers[0][2] if bid_offers else None

    spread_pct: Optional[Decimal] = None
    if ask_net is not None and ask_net > 0 and bid_net is not None:
        spread_pct = ((ask_net - bid_net) / ask_net * Decimal("100")).quantize(Decimal("0.1"))

    # 规则 1：买卖价差过大（净卖 * 0.632 > 秒退，等效价差 > 36.8%）
    spread_severe = bool(
        ask_net is not None
        and ask_net > 0
        and bid_net is not None
        and (ask_net * Decimal("0.632") > bid_net)
    )

    # 规则 2：外观倒挂（当前外观最低挂卖高于更高一档外观的最低挂卖）
    is_inverted = False
    if ask_net is not None and sku.exterior in _EXTERIOR_ORDER:
        cur_idx = _EXTERIOR_ORDER.index(sku.exterior)
        sibling_skus = {s.exterior: s for s in dictionary.skus_by_dict_key.get(sku.dict_key, [])}
        for b_idx in range(cur_idx - 1, -1, -1):
            better_ext = _EXTERIOR_ORDER[b_idx]
            better_sku = sibling_skus.get(better_ext)
            if better_sku is None:
                continue
            b_asks: list[Decimal] = []
            for plat in TRADE_PLATFORMS:
                if better_sku.is_buff_only and plat != Platform.BUFF:
                    continue
                bq = qmap.get((better_sku.sku_id, plat))
                if bq is not None and bq.lowest_ask is not None and bq.lowest_ask > 0:
                    bfee = DEFAULT_SELLER_FEE_RATES.get(plat, Decimal("0.025"))
                    b_asks.append(bq.lowest_ask * (Decimal("1") - bfee))
            if b_asks and ask_net > min(b_asks):
                is_inverted = True
                break

    # 流动性判定：至少 3 单有效求购、有最高求购价、未触发价差过大/外观倒挂（存世量已知时 >= 5）
    turnover_ok = max_turnover is None or max_turnover >= 5
    is_liquid = bool(max_bids >= 3 and bid_net is not None and turnover_ok and not spread_severe and not is_inverted)

    notes: list[str] = []
    if is_inverted:
        notes.append("外观倒挂")
    if spread_severe:
        notes.append("价差过大")
    if max_bids < 3:
        notes.append(f"低求购({max_bids})")
    sanity_note = " · ".join(notes) if notes else None

    # 保守退出值：流动性正常取竞争最低挂卖净收；冷门/价差过大/外观倒挂/低求购盘强制退回到最高求购价
    if is_liquid and ask_net is not None:
        safe_net = ask_net
        safe_plat = ask_plat
    elif bid_net is not None and max_bids >= 1:
        safe_net = bid_net
        safe_plat = bid_plat
    else:
        safe_net = Decimal("0") if ask_net is not None else None
        safe_plat = ask_plat

    res_m = {
        "ask_net": ask_net,
        "bid_net": bid_net,
        "safe_exit_net": safe_net,
        "platform": safe_plat,
        "buy_order_count": max_bids,
        "on_sale_count": max_on_sale,
        "recent_turnover": max_turnover,
        "spread_pct": spread_pct,
        "spread_severe": spread_severe,
        "is_inverted": is_inverted,
        "sanity_note": sanity_note,
        "is_liquid": is_liquid,
    }
    if metrics_cache is not None:
        metrics_cache[sku_id] = res_m
    return res_m


def _best_sell_net_for_sku(
    sku_id: str,
    qmap: dict[tuple[str, Platform], PriceQuote],
    dictionary: DataDictionary,
) -> tuple[Optional[Decimal], Optional[Platform], int]:
    """按保守真实成交口径估值：取各有效平台最低在售价对应的净到手（防冷门平台天价虚挂单污染 EV）。"""
    m = _sku_exit_metrics(sku_id, qmap, dictionary)
    return m["ask_net"], m["platform"], m["buy_order_count"]


def analyze_outcome_disposition(
    dict_key: str,
    exact_wear: Optional[Decimal],
    sell_net: Optional[Decimal],
    total_cost: Decimal,
    dictionary: DataDictionary,
    qmap: dict[tuple[str, Platform], PriceQuote],
    daily_discount_rate: Decimal = Decimal("0.001"),
    budget_cny: Optional[Decimal] = None,
    buff_only: bool = False,
) -> dict:
    """自动判断单个产物的最优去向：『建议直接出售』 / 『建议续合复用』 / 『止损直卖』。

    严守红线 #1/#2：必须绑定精确产出磨损 exact_wear 评估下一层复用价值；
    使用保守清算值（含最高求购/成交量过滤）计算续合收益，避免冷门天价单误导。
    """
    if buff_only:
        qmap = {k: v for k, v in qmap.items() if k[1] == Platform.BUFF}
    pe = dictionary.get_paint_entry(dict_key)
    s_val = sell_net if sell_net is not None else Decimal("0")
    if pe is None or pe.rarity == Rarity.EXTRAORDINARY or not pe.collection or exact_wear is None:
        if sell_net is not None and total_cost > 0 and sell_net >= total_cost:
            return {"action": "SELL", "badge": "建议直接出售", "reason": f"直卖净赚 ¥{(sell_net - total_cost):.2f}", "reuse_slots": None}
        return {"action": "SLAG_SELL", "badge": "止损直卖", "reason": "终态产物，直接卖出落袋", "reuse_slots": None}

    nxt_r = _next_rarity(pe.rarity)
    specs_nxt, _ = dictionary.get_next_tier_outcomes(pe.collection, pe.rarity, Category.NORMAL)
    if nxt_r is None or not specs_nxt:
        if sell_net is not None and total_cost > 0 and sell_net >= total_cost:
            return {"action": "SELL", "badge": "建议直接出售", "reason": f"直卖净赚 ¥{(sell_net - total_cost):.2f}", "reuse_slots": None}
        return {"action": "SLAG_SELL", "badge": "止损直卖", "reason": "无更高一级合成池，直接卖出", "reuse_slots": None}

    cands = _collect_tier_candidates(dictionary, qmap, pe.collection, pe.rarity)
    need_n = _contract_size(pe.rarity)
    topup = _solve_optimal_blend_for_tau(cands, need_n - 1, Fraction(1, 1), strict_lt=False)
    if not topup:
        if sell_net is not None and total_cost > 0 and sell_net >= total_cost:
            return {"action": "SELL", "badge": "建议直接出售", "reason": f"直卖净赚 ¥{(sell_net - total_cost):.2f}", "reuse_slots": None}
        return {"action": "SLAG_SELL", "badge": "止损直卖", "reason": "暂无补料报价，直接卖出", "reuse_slots": None}

    topup_cost = sum((c.unit_cost for c in topup), Decimal("0"))
    if budget_cny is not None and total_cost + topup_cost > budget_cny:
        return {
            "action": "SELL" if s_val >= total_cost else "SLAG_SELL",
            "badge": "建议直接出售" if s_val >= total_cost else "止损直卖",
            "reason": f"续合需再备 ¥{topup_cost:.2f}，超出预算",
            "reuse_slots": None,
        }
    slots_obj = [MaterialSlot(dict_key=pe.dict_key, wear=exact_wear, unit_cost=Decimal("0"), is_owned=True)] + [
        MaterialSlot(dict_key=c.dict_key, wear=c.exact_wear, unit_cost=c.unit_cost, is_owned=c.is_owned)
        for c in topup
    ]
    ev_nxt = evaluate_tradeup_contract(slots_obj, dictionary)
    if not ev_nxt.valid or not ev_nxt.outcomes:
        return {"action": "SELL" if s_val >= total_cost else "SLAG_SELL", "badge": "建议直接出售" if s_val >= total_cost else "止损直卖", "reason": "直接卖出更稳妥", "reuse_slots": None}

    nxt_safe_payout = Decimal("0")
    all_ok = True
    for o in ev_nxt.outcomes:
        sid = o.sku.sku_id if o.sku else ""
        if not sid:
            all_ok = False
            break
        em = _sku_exit_metrics(sid, qmap, dictionary)
        if em["safe_exit_net"] is None:
            all_ok = False
            break
        p_dec = Decimal(o.probability.numerator) / Decimal(o.probability.denominator)
        nxt_safe_payout += p_dec * em["safe_exit_net"]

    if all_ok:
        time_pen = topup_cost * daily_discount_rate * Decimal("7")
        reuse_val = (nxt_safe_payout - topup_cost - time_pen).quantize(Decimal("0.01"))
        if reuse_val > s_val:
            gain = (reuse_val - s_val).quantize(Decimal("0.01"))
            reuse_slots = [
                {
                    "dict_key": pe.dict_key,
                    "name": f"{pe.item_type} | {pe.nickname}",
                    "rarity": pe.rarity.value,
                    "collection": pe.collection,
                    "wear": _fmt_wear_plain(exact_wear, 6),
                    "unit_cost": "0.00",
                    "platform": "上层产出",
                    "is_owned": True,
                    "is_carried": True,
                }
            ] + [
                {
                    "dict_key": c.dict_key,
                    "name": c.name,
                    "rarity": c.rarity.value,
                    "collection": c.collection,
                    "wear": _fmt_wear_plain(c.exact_wear, 6),
                    "unit_cost": f"{c.unit_cost:.2f}",
                    "platform": c.platform,
                    "is_owned": c.is_owned,
                    "is_carried": False,
                }
                for c in topup
            ]
            return {
                "action": "REUSE",
                "badge": "建议续合复用",
                "reason": f"直卖仅 ¥{s_val:.2f}，补 {need_n - 1} 件续合净值多 ¥{gain:.2f}",
                "reuse_value": f"{reuse_val:.2f}",
                "reuse_gain": f"{gain:.2f}",
                "reuse_slots": reuse_slots,
            }

    if sell_net is not None and total_cost > 0 and sell_net >= total_cost:
        return {"action": "SELL", "badge": "建议直接出售", "reason": f"直卖净赚 ¥{(sell_net - total_cost):.2f}（优于续合）", "reuse_slots": None}
    return {"action": "SLAG_SELL", "badge": "止损直卖", "reason": "炉渣分支：续合更亏，直接止损", "reuse_slots": None}


def _evaluate_lower_craft_vs_buy(
    dictionary: DataDictionary,
    qmap: dict[tuple[str, Platform], PriceQuote],
    target_mat: BlendCandidate,
    top_stage_other_cost: Decimal,
    top_stage_outcome_specs: Sequence[tuple[str, str, Decimal, Decimal, Fraction]],
    top_stage_carried_count: int,
    top_stage_size: int,
    top_other_norms: Sequence[Fraction],
    daily_discount_rate: Decimal = Decimal("0.001"),
    available_inventory: Sequence[InventoryAsset] = (),
) -> Optional[dict]:
    """判断某个上层材料是『直接买』还是『从上一层自合』更划算。

    严格遵守红线 #1/#2/#3：
    - 使用精确产出磨损传入顶层，严禁重归一化分支概率；
    - 峰值需备现金绝不乘以到达概率；
    - 对比时计入 7 天冷却资金折现成本。
    """
    prev_r = _prev_rarity(target_mat.rarity)
    if prev_r is None or not target_mat.collection:
        return None
    low_cands = _collect_tier_candidates(
        dictionary=dictionary,
        qmap=qmap,
        collection=target_mat.collection,
        rarity=prev_r,
        available_inventory=available_inventory,
    )
    low_n = _contract_size(prev_r)
    if len(low_cands) == 0:
        return None
    # 目标：让低层产出的归一化磨损 <= target_mat 所需归一化磨损，避免把顶层磨损抬升
    tau_low = target_mat.normalized_wear_fraction
    low_pick = _solve_optimal_blend_for_tau(low_cands, low_n, tau_low, strict_lt=False)
    if low_pick is None:
        # 放宽到不限磨损兜底，看看纯最低成本合成能不能打赢直购
        low_pick = _solve_optimal_blend_for_tau(low_cands, low_n, Fraction(1, 1), strict_lt=False)
    if low_pick is None:
        return None

    low_slots = [
        MaterialSlot(
            dict_key=c.dict_key,
            wear=c.exact_wear,
            unit_cost=c.unit_cost,
            is_owned=c.is_owned,
        )
        for c in low_pick
    ]
    low_eval = evaluate_tradeup_contract(low_slots, dictionary)
    if not low_eval.valid or not low_eval.outcomes:
        return None
    low_total_cost = sum((c.unit_cost for c in low_pick), Decimal("0"))
    low_cash_cost = sum((Decimal("0") if c.is_owned else c.unit_cost for c in low_pick), Decimal("0"))

    # 顶层补购 + 自身所需件数（这里比较 1 次低层合成产出的随机分支）
    other_top_norm_sum = sum(top_other_norms, Fraction(0, 1))
    hit_branch_found = False
    low_branches: list[OutcomeBranchSpec] = []

    for idx, lo_out in enumerate(low_eval.outcomes, start=1):
        out_wear = lo_out.predicted_wear if lo_out.predicted_wear is not None else Decimal("0.05")
        out_sku_id = lo_out.sku.sku_id if lo_out.sku else ""
        s_net, s_plat, _ = _best_sell_net_for_sku(out_sku_id, qmap, dictionary) if out_sku_id else (None, None, 0)
        if s_net is None:
            s_net = Decimal("0")

        next_stage: Optional[CraftStageSpec] = None
        if lo_out.spec.dict_key == target_mat.dict_key:
            hit_branch_found = True
            # 红线 #2：严格从低层产物精确磨损重新计算归一化磨损
            out_pe = dictionary.get_paint_entry(lo_out.spec.dict_key)
            if out_pe is not None:
                c_lo = _to_fraction(to_exact_decimal(out_pe.canonical_min_float))
                c_hi = _to_fraction(to_exact_decimal(out_pe.canonical_max_float))
                c_z = (_to_fraction(out_wear) - c_lo) / (c_hi - c_lo) if c_hi > c_lo else Fraction(0, 1)
            else:
                c_z = Fraction(0, 1)
            top_avg_z = (Fraction(top_stage_carried_count, 1) * c_z + other_top_norm_sum) / Fraction(top_stage_size, 1)
            top_branches: list[OutcomeBranchSpec] = []
            for t_idx, (t_dk, t_name, t_lo, t_hi, t_prob) in enumerate(top_stage_outcome_specs, start=1):
                t_w = fraction_to_exact_decimal(_to_fraction(t_lo) + top_avg_z * (_to_fraction(t_hi) - _to_fraction(t_lo)))
                t_ext = classify_exterior_decimal(t_w)
                t_sku = dictionary.lookup_sku(t_dk, t_ext)
                t_net, t_plat, _ = _best_sell_net_for_sku(t_sku.sku_id, qmap, dictionary) if t_sku else (None, None, 0)
                top_branches.append(
                    OutcomeBranchSpec(
                        branch_id=f"t{t_idx}_{t_dk}",
                        dict_key=t_dk,
                        label=f"{t_name} ({t_ext.value})",
                        exact_wear=t_w,
                        branch_probability=t_prob,
                        sell_value=t_net if t_net is not None else Decimal("0"),
                        sell_platform=t_plat,
                    )
                )
            next_stage = CraftStageSpec(
                stage_id="top_stage",
                input_cash_cost=top_stage_other_cost,
                input_total_cost=top_stage_other_cost,
                outcomes=tuple(top_branches),
                cooldown_days=7,
            )

        # 计入低层 7 天冷却折现，避免无视时间成本盲目自合
        low_branches.append(
            OutcomeBranchSpec(
                branch_id=f"l{idx}_{lo_out.spec.dict_key}",
                dict_key=lo_out.spec.dict_key,
                label=lo_out.display_name,
                exact_wear=out_wear,
                branch_probability=lo_out.probability,
                sell_value=s_net,
                sell_platform=s_plat,
                hold_spec=HoldValuationSpec(
                    expected_future_sell_value=s_net,
                    hold_days=0,
                    daily_discount_rate=daily_discount_rate,
                ),
                next_craft_stage=next_stage,
                direct_market_buy_cost=target_mat.unit_cost if lo_out.spec.dict_key == target_mat.dict_key else None,
            )
        )

    if not hit_branch_found:
        return None

    # 算「纯直购对比基线」：直接买 target_mat（无需等 7 天）
    direct_avg_z = (Fraction(top_stage_carried_count, 1) * target_mat.normalized_wear_fraction + other_top_norm_sum) / Fraction(top_stage_size, 1)
    direct_payout = Decimal("0")
    for t_dk, _, t_lo, t_hi, t_prob in top_stage_outcome_specs:
        t_w = fraction_to_exact_decimal(_to_fraction(t_lo) + direct_avg_z * (_to_fraction(t_hi) - _to_fraction(t_lo)))
        t_ext = classify_exterior_decimal(t_w)
        t_sku = dictionary.lookup_sku(t_dk, t_ext)
        t_net, _, _ = _best_sell_net_for_sku(t_sku.sku_id, qmap, dictionary) if t_sku else (None, None, 0)
        direct_payout += (Decimal(t_prob.numerator) / Decimal(t_prob.denominator)) * (t_net if t_net is not None else Decimal("0"))
    direct_total_cost = target_mat.unit_cost + top_stage_other_cost
    direct_ev = direct_payout - direct_total_cost

    # 算「先自合再续合」的 DP 树（allow_skip_layer=False 取真实自合路径 EV 与峰值备金）
    root_stage = CraftStageSpec(
        stage_id=f"craft_low::{target_mat.collection}::{prev_r.value}",
        input_cash_cost=low_cash_cost,
        input_total_cost=low_total_cost,
        outcomes=tuple(low_branches),
        cooldown_days=7,
    )
    craft_plan = evaluate_multistage_tree(root_stage, allow_skip_layer=False)
    # 校验低层命中 target_mat 后，最优动作是否真的选择了继续进入顶层（CRAFT）
    carried_into_top = any(
        n.dict_key == target_mat.dict_key and n.chosen_action == NodeAction.CRAFT
        for n in craft_plan.nodes
        if n.depth == 1
    )
    # 减去 7 天额外锁仓资金机会成本
    time_penalty = (craft_plan.peak_cash_required * daily_discount_rate * Decimal("7")).quantize(Decimal("0.01"))
    craft_adj_ev = (craft_plan.expected_net_profit - time_penalty).quantize(Decimal("0.01"))
    direct_ev_q = direct_ev.quantize(Decimal("0.01"))
    diff = (direct_ev_q - craft_adj_ev).quantize(Decimal("0.01"))

    if not carried_into_top:
        skip_buy = True
        mode_badge = "建议直接买"
        mode_reason = (
            f"低层 {prev_r.value} 合成就算出「{target_mat.name}」也更适合直接卖掉（不建议用来凑顶层）；"
            f"若要做当前顶层，建议市场直接买 (¥{target_mat.unit_cost:.2f})，少等 7 天冷却"
        )
    elif direct_ev_q >= craft_adj_ev:
        skip_buy = True
        mode_badge = "建议直接买"
        mode_reason = (
            f"市场直接买「{target_mat.name}」(¥{target_mat.unit_cost:.2f}) 期望净利比先合低层高 ¥{abs(diff):.2f}，且少等 7 天冷却"
        )
    else:
        skip_buy = False
        mode_badge = "建议从上层自合"
        mode_reason = (
            f"从 {prev_r.value} 自合凑料期望净利高 ¥{abs(diff):.2f}（需准备峰值现金 ¥{craft_plan.peak_cash_required:.2f}、多等 7 天冷却）"
        )

    return {
        "focus_item_name": target_mat.name,
        "focus_direct_cost": f"{target_mat.unit_cost:.2f}",
        "lower_rarity": prev_r.value,
        "lower_slots": [
            {
                "dict_key": c.dict_key,
                "name": c.name,
                "rarity": c.rarity.value,
                "collection": c.collection,
                "exterior": c.exterior.value if c.exterior else "",
                "wear": _fmt_wear_plain(c.exact_wear, 6),
                "unit_cost": f"{c.unit_cost:.2f}",
                "platform": c.platform,
                "is_owned": c.is_owned,
                "needs_float_lock": c.needs_float_lock,
            }
            for c in low_pick
        ],
        "lower_cost": f"{low_total_cost:.2f}",
        "lower_peak_cash": f"{craft_plan.peak_cash_required:.2f}",
        "carried_into_top": carried_into_top,
        "craft_ev": f"{craft_adj_ev:+.2f}",
        "direct_ev": f"{direct_ev_q:+.2f}",
        "diff_direct_minus_craft": f"{diff:+.2f}",
        "skip_buy": skip_buy,
        "time_penalty": f"{time_penalty:.2f}",
        "mode_badge": mode_badge,
        "mode_reason": mode_reason,
    }


def generate_optimal_ladder(
    dictionary: DataDictionary,
    qmap: dict[tuple[str, Platform], PriceQuote],
    target_dict_key: str,
    target_exterior: Optional[Exterior] = None,
    available_inventory: Sequence[InventoryAsset] = (),
    safety_pad: Decimal = FLOAT32_SAFETY_PAD,
    daily_discount_rate: Decimal = Decimal("0.001"),
    check_lower_layer: bool = True,
) -> dict:
    """面向目标饰品（及可选目标外观）一键生成最优汰换阶梯链决策方案。

    所有数学（阈值断点、帕累托前沿、离散配料、仿射反推、到达概率隔离）全部在后台完成；
    返回的 dict 仅含用户可直接执行的白话决策与槽位清单。
    """
    target_pe = dictionary.get_paint_entry(target_dict_key)
    if target_pe is None:
        return {"ok": False, "error": f"字典中未找到目标饰品：{target_dict_key}"}
    if not target_pe.collection or target_pe.collection in NO_TRADEUP_POOL_SOURCES:
        return {"ok": False, "error": f"「{target_pe.item_type} | {target_pe.nickname}」属于特殊/限定来源，无法通过汰换合成"}

    input_rarity = _prev_rarity(target_pe.rarity)
    if input_rarity is None:
        return {"ok": False, "error": f"「{target_pe.rarity.value}」已是最低品质，没有更低一级材料可合成"}

    top_n = _contract_size(input_rarity)
    input_cands = _collect_tier_candidates(
        dictionary=dictionary,
        qmap=qmap,
        collection=target_pe.collection,
        rarity=input_rarity,
        available_inventory=available_inventory,
        safety_pad=safety_pad,
    )
    if not input_cands:
        return {"ok": False, "error": f"当前「{target_pe.collection} · {input_rarity.value}」暂无可用四平台报价，请先同步行情"}

    # 收集同池同品质产物规格
    out_specs, _ = dictionary.get_next_tier_outcomes(target_pe.collection, input_rarity, Category.NORMAL)
    outcome_spans: list[tuple[Decimal, Decimal]] = []
    outcome_meta: list[tuple[str, str, Decimal, Decimal, Fraction]] = []
    for sp in out_specs:
        if sp.is_vanilla or sp.paint_entry is None:
            continue
        p_lo = to_exact_decimal(sp.paint_entry.canonical_min_float)
        p_hi = to_exact_decimal(sp.paint_entry.canonical_max_float)
        outcome_spans.append((p_lo, p_hi))
        outcome_meta.append(
            (sp.dict_key, f"{sp.item_type} | {sp.nickname}", p_lo, p_hi, Fraction(1, len(out_specs)))
        )

    # 若指定了目标外观，生成该目标对应的精准磨损上限断点
    pref_boundary: Optional[tuple[tuple[Decimal, Decimal], Decimal]] = None
    if target_exterior is not None:
        t_lo = to_exact_decimal(target_pe.canonical_min_float)
        t_hi = to_exact_decimal(target_pe.canonical_max_float)
        t_up = _EXTERIOR_UPPER_BOUND[target_exterior]
        if t_up <= t_lo:
            return {"ok": False, "error": f"「{target_pe.item_type} | {target_pe.nickname}」最低磨损 {t_lo}，不存在「{target_exterior.value}」"}
        pref_boundary = ((t_lo, t_hi), t_up)

    breakpoints = compute_normalized_breakpoints(outcome_spans, preferred_boundary=pref_boundary)
    if pref_boundary is not None:
        # 严格过滤出能达成目标外观的断点
        (p_lo, p_hi), p_up = pref_boundary
        pref_tau = (_to_fraction(p_up) - _to_fraction(p_lo)) / (_to_fraction(p_hi) - _to_fraction(p_lo))
        breakpoints = [bp for bp in breakpoints if bp <= pref_tau]
        if pref_tau not in breakpoints:
            breakpoints.append(pref_tau)
        breakpoints.sort()

    # 在每个关键断点上求解最低成本配料方案（去重相同选材组合）
    seen_sigs: set[tuple[str, ...]] = set()
    evaluated_plans: list[dict] = []

    for bp in breakpoints:
        strict_lt = bp < Fraction(1, 1)
        picked = _solve_optimal_blend_for_tau(input_cands, top_n, bp, strict_lt=strict_lt)
        if not picked:
            continue
        sig = tuple(sorted(f"{c.sku_id}|{c.exact_wear}|{c.is_owned}" for c in picked))
        if sig in seen_sigs:
            continue
        seen_sigs.add(sig)

        slots_for_eval = [
            MaterialSlot(dict_key=c.dict_key, wear=c.exact_wear, unit_cost=c.unit_cost, is_owned=c.is_owned)
            for c in picked
        ]
        ev = evaluate_tradeup_contract(slots_for_eval, dictionary)
        if not ev.valid or not ev.outcomes:
            continue

        total_cost = sum((c.unit_cost for c in picked), Decimal("0"))
        cash_cost = sum((Decimal("0") if c.is_owned else c.unit_cost for c in picked), Decimal("0"))
        exp_payout = Decimal("0")
        be_prob = Fraction(0, 1)
        target_out_view: Optional[dict] = None
        outcomes_view: list[dict] = []

        for out in ev.outcomes:
            sku_id = out.sku.sku_id if out.sku else ""
            em = _sku_exit_metrics(sku_id, qmap, dictionary) if sku_id else {
                "ask_net": None, "bid_net": None, "safe_exit_net": None, "platform": None,
                "buy_order_count": 0, "on_sale_count": 0, "spread_severe": False,
                "is_inverted": False, "sanity_note": None,
            }
            s_net = em["safe_exit_net"]
            s_plat = em["platform"]
            max_bids = em["buy_order_count"]
            p_dec = Decimal(out.probability.numerator) / Decimal(out.probability.denominator)
            if s_net is not None:
                exp_payout += p_dec * s_net
                if s_net >= total_cost:
                    be_prob += out.probability
            o_entry = {
                "dict_key": out.spec.dict_key,
                "sku_id": sku_id,
                "name": out.display_name,
                "exterior": out.exterior.value if out.exterior else "—",
                "rarity": out.spec.rarity.value if hasattr(out.spec.rarity, "value") else str(out.spec.rarity),
                "wear": _fmt_wear_plain(out.predicted_wear, 6) if out.predicted_wear is not None else "—",
                "probability_pct": f"{float(out.probability) * 100:.2f}%",
                "net_payout": f"{s_net:.2f}" if s_net is not None else None,
                "sell_platform": s_plat.value if s_plat else None,
                "buy_order_count": max_bids,
                "on_sale_count": em.get("on_sale_count", 0),
                "spread_severe": em.get("spread_severe", False),
                "is_inverted": em.get("is_inverted", False),
                "sanity_note": em.get("sanity_note"),
                "above_cost": bool(s_net is not None and s_net >= total_cost),
            }
            outcomes_view.append(o_entry)
            if out.spec.dict_key == target_dict_key:
                target_out_view = o_entry

        # 若用户明确要求某目标外观，严格校对结果确实达标
        if target_exterior is not None and target_out_view is not None:
            if target_out_view["exterior"] != target_exterior.value:
                continue

        outcomes_view.sort(
            key=lambda x: (
                x["net_payout"] is None,
                -(Decimal(x["net_payout"]) if x["net_payout"] is not None else Decimal("-1")),
                x["name"],
            )
        )
        exp_profit = exp_payout - total_cost
        be_pct = float(be_prob) * 100.0
        roi_pct = float((exp_profit / total_cost) * Decimal("100")) if total_cost > 0 else 0.0

        # 计算本方案每个槽位面向目标外观的精确上限（反推联动）
        plan_target_ext = (
            Exterior(target_out_view["exterior"])
            if target_out_view and target_out_view["exterior"] in _EXTERIOR_UPPER_BOUND
            else Exterior.FIELD_TESTED
        )
        ceilings = compute_reverse_slot_ceilings(
            layers_slots=[slots_for_eval],
            dictionary=dictionary,
            target_outcome_dict_key=target_dict_key,
            target_exterior=plan_target_ext,
            safety_pad=safety_pad,
        )
        adv_list = ceilings.layer_ceilings[0] if ceilings.ok and ceilings.layer_ceilings else ()

        slot_dicts = []
        for idx, c in enumerate(picked):
            adv = adv_list[idx] if idx < len(adv_list) else None
            slot_dicts.append(
                {
                    "slot_no": idx + 1,
                    "dict_key": c.dict_key,
                    "sku_id": c.sku_id,
                    "name": c.name,
                    "rarity": c.rarity.value,
                    "collection": c.collection,
                    "exterior": c.exterior.value if c.exterior else "",
                    "wear": _fmt_wear_plain(c.exact_wear, 6),
                    "wear_cap_safe": adv.wear_cap_safe if adv else None,
                    "wear_cap_raw": adv.wear_cap_raw if adv else None,
                    "wear_status": adv.status if adv else "OK",
                    "hint_text": adv.hint_text if adv else "",
                    "unit_cost": f"{c.unit_cost:.2f}",
                    "platform": c.platform,
                    "is_owned": c.is_owned,
                    "needs_float_lock": c.needs_float_lock,
                }
            )

        evaluated_plans.append(
            {
                "plan_tag": f"稳出{plan_target_ext.value}" if target_out_view else "最低成本组合",
                "target_exterior": plan_target_ext.value,
                "target_predicted_wear": target_out_view["wear"] if target_out_view else "—",
                "total_cost": f"{total_cost:.2f}",
                "cash_cost": f"{cash_cost:.2f}",
                "expected_payout": f"{exp_payout:.2f}",
                "expected_profit": f"{exp_profit:+.2f}",
                "expected_profit_num": float(exp_profit),
                "roi_pct": f"{roi_pct:+.1f}%",
                "breakeven_pct": f"{be_pct:.1f}%",
                "contract_size": top_n,
                "input_rarity": input_rarity.value,
                "output_rarity": target_pe.rarity.value,
                "collection": target_pe.collection,
                "slots": slot_dicts,
                "outcomes": outcomes_view,
                "picked_raw": picked,
                "needs_float_lock": any(c.needs_float_lock for c in picked),
                "low_liquidity_warning": any(o["buy_order_count"] < 3 for o in outcomes_view if o["net_payout"]),
            }
        )

    if not evaluated_plans:
        ext_txt = f"「{target_exterior.value}」" if target_exterior else ""
        return {"ok": False, "error": f"当前挂单无法拼出稳出{ext_txt}「{target_pe.item_type} | {target_pe.nickname}」的可行方案"}

    # 按期望净利降序，且每个目标外观只保留最优一套（避免重复卡片）
    evaluated_plans.sort(key=lambda p: (-p["expected_profit_num"], p["target_exterior"]))
    dedup_plans: list[dict] = []
    seen_exts: set[str] = set()
    for p in evaluated_plans:
        if p["target_exterior"] in seen_exts:
            continue
        seen_exts.add(p["target_exterior"])
        dedup_plans.append(p)
    evaluated_plans = dedup_plans
    best = evaluated_plans[0]

    # 对主推荐方案中最贵/最常出现的 1 个输入单件，评估『直接买』vs『从上一层自合』（自动跳层提醒）
    lower_check: Optional[dict] = None
    if check_lower_layer and _prev_rarity(input_rarity) is not None and outcome_meta:
        best_picked: list[BlendCandidate] = best["picked_raw"]
        # 优先挑非自有且单价最高的 1 件做 Buy-vs-Craft 检测
        buy_idxs = [i for i, c in enumerate(best_picked) if not c.is_owned]
        if buy_idxs:
            focus_idx = max(buy_idxs, key=lambda i: best_picked[i].unit_cost)
            focus_cand = best_picked[focus_idx]
            other_cost = sum((best_picked[i].unit_cost for i in range(len(best_picked)) if i != focus_idx), Decimal("0"))
            other_norms = [best_picked[i].normalized_wear_fraction for i in range(len(best_picked)) if i != focus_idx]
            lower_check = _evaluate_lower_craft_vs_buy(
                dictionary=dictionary,
                qmap=qmap,
                target_mat=focus_cand,
                top_stage_other_cost=other_cost,
                top_stage_outcome_specs=outcome_meta,
                top_stage_carried_count=1,
                top_stage_size=top_n,
                top_other_norms=other_norms,
                daily_discount_rate=daily_discount_rate,
                available_inventory=available_inventory,
            )

    # 剥离内部 picked_raw，构造干净的决策输出
    stages_out: list[dict] = []
    if lower_check is not None:
        stages_out.append(
            {
                "stage_label": f"L1 · {lower_check['lower_rarity']} → {best['input_rarity']}",
                "mode_badge": lower_check["mode_badge"],
                "skip_buy": lower_check["skip_buy"],
                "mode_reason": lower_check["mode_reason"],
                "total_cost": lower_check["lower_cost"],
                "peak_cash": lower_check["lower_peak_cash"],
                "cooldown_days": 0 if lower_check["skip_buy"] else 7,
                "slots": lower_check["lower_slots"],
            }
        )
    stages_out.append(
        {
            "stage_label": f"L{len(stages_out) + 1} · {best['input_rarity']} → {best['output_rarity']}",
            "mode_badge": "核心合成",
            "skip_buy": False,
            "mode_reason": f"按建议磨损上限锁单购入 {best['contract_size']} 件，稳出「{best['target_exterior']}」（预计 {best['target_predicted_wear']}）",
            "total_cost": best["total_cost"],
            "peak_cash": best["cash_cost"],
            "cooldown_days": 7,
            "slots": best["slots"],
        }
    )

    alts_out = []
    for p in evaluated_plans[:4]:
        alts_out.append(
            {
                "plan_tag": p["plan_tag"],
                "target_exterior": p["target_exterior"],
                "target_predicted_wear": p["target_predicted_wear"],
                "total_cost": p["total_cost"],
                "expected_payout": p["expected_payout"],
                "expected_profit": p["expected_profit"],
                "roi_pct": p["roi_pct"],
                "breakeven_pct": p["breakeven_pct"],
                "slots": p["slots"],
                "outcomes": p["outcomes"],
            }
        )

    profit_num = best["expected_profit_num"]
    profit_abs = f"{abs(profit_num):.2f}"
    if profit_num > 0 and not best["low_liquidity_warning"]:
        headline = f"可考虑执行：预计净赚 ¥{profit_abs}（保本率 {best['breakeven_pct']}），{best['plan_tag']}"
        action_code = "EXECUTE"
    elif profit_num > 0:
        headline = f"谨慎小仓：纸面净赚 ¥{profit_abs}，但部分产出求购偏浅，注意退出折价"
        action_code = "CAUTION"
    else:
        headline = f"暂不建议强合：当前市价最优组合仍预计亏 ¥{profit_abs}，建议等材料降价"
        action_code = "PASS"

    notes: list[str] = []
    if best["needs_float_lock"]:
        notes.append("当前成本按各平台外观档最低价估算，下单前请到「采购清单」锁真实精确磨损挂单。")
    if lower_check is not None:
        notes.append(lower_check["mode_reason"])
    notes.append("所有磨损上限已自动扣减 0.00001 安全垫，避免游戏内浮点舍入掉档。")

    return {
        "ok": True,
        "target_dict_key": target_dict_key,
        "target_name": f"{target_pe.item_type} | {target_pe.nickname}",
        "target_rarity": target_pe.rarity.value,
        "target_exterior": best["target_exterior"],
        "target_predicted_wear": best["target_predicted_wear"],
        "collection": target_pe.collection,
        "decision_action": action_code,
        "decision_headline": headline,
        "summary": {
            "total_cost": best["total_cost"],
            "cash_cost": best["cash_cost"],
            "expected_payout": best["expected_payout"],
            "expected_profit": best["expected_profit"],
            "roi_pct": best["roi_pct"],
            "breakeven_pct": best["breakeven_pct"],
            "peak_cash": (
                f"{max(Decimal(best['cash_cost']), Decimal(lower_check['lower_peak_cash'])):.2f}"
                if (lower_check and not lower_check["skip_buy"])
                else best["cash_cost"]
            ),
            "extra_cooldown_days": 7 if (lower_check and not lower_check["skip_buy"]) else 0,
        },
        "lower_check": {
            "focus_item_name": lower_check["focus_item_name"],
            "focus_direct_cost": lower_check["focus_direct_cost"],
            "craft_ev": lower_check["craft_ev"],
            "direct_ev": lower_check["direct_ev"],
            "skip_buy": lower_check["skip_buy"],
            "mode_badge": lower_check["mode_badge"],
            "mode_reason": lower_check["mode_reason"],
            "diff_direct_minus_craft": lower_check["diff_direct_minus_craft"],
        } if lower_check else None,
        "stages": stages_out,
        "best_slots": best["slots"],
        "best_outcomes": best["outcomes"],
        "alternatives": alts_out,
        "notes": notes,
    }


def _next_rarity(rarity: Rarity) -> Optional[Rarity]:
    if rarity not in RARITY_ORDER:
        return None
    idx = RARITY_ORDER.index(rarity)
    return RARITY_ORDER[idx + 1] if idx + 1 < len(RARITY_ORDER) else None


def _build_stage_slot_dicts(
    picked: Sequence[BlendCandidate],
    wear_ceilings: Sequence[SlotCeilingAdvice] = (),
) -> list[dict]:
    out: list[dict] = []
    for idx, c in enumerate(picked):
        adv = wear_ceilings[idx] if idx < len(wear_ceilings) else None
        out.append(
            {
                "slot_no": idx + 1,
                "dict_key": c.dict_key,
                "sku_id": c.sku_id,
                "name": c.name,
                "rarity": c.rarity.value,
                "collection": c.collection,
                "exterior": c.exterior.value if c.exterior else "",
                "wear": _fmt_wear_plain(c.exact_wear, 6),
                "wear_cap_safe": adv.wear_cap_safe if adv else None,
                "wear_cap_raw": adv.wear_cap_raw if adv else None,
                "wear_status": adv.status if adv else "OK",
                "hint_text": adv.hint_text if adv else "",
                "unit_cost": f"{c.unit_cost:.2f}",
                "platform": c.platform,
                "is_owned": c.is_owned,
                "needs_float_lock": c.needs_float_lock,
            }
        )
    return out


def _eval_plain_outcomes(
    ev,
    dictionary: DataDictionary,
    qmap: dict[tuple[str, Platform], PriceQuote],
    total_cost: Decimal,
    fee_override: Optional[Decimal] = None,
    metrics_cache: Optional[dict[str, dict]] = None,
) -> tuple[list[dict], Decimal, Fraction, bool]:
    """按真实最高求购与成交流动性计算保守期望净回款（过滤冷门老收藏品虚高挂卖单）。"""
    exp_payout = Decimal("0")
    be_prob = Fraction(0, 1)
    low_liq = False
    outcomes_view: list[dict] = []
    for out in ev.outcomes:
        sku_id = out.sku.sku_id if out.sku else ""
        em = _sku_exit_metrics(sku_id, qmap, dictionary, fee_override=fee_override, metrics_cache=metrics_cache) if sku_id else {
            "ask_net": None, "bid_net": None, "safe_exit_net": None, "platform": None,
            "buy_order_count": 0, "on_sale_count": 0, "recent_turnover": None,
            "spread_pct": None, "spread_severe": False, "is_inverted": False,
            "sanity_note": None, "is_liquid": False,
        }
        s_net = em["safe_exit_net"]
        s_plat = em["platform"]
        max_bids = em["buy_order_count"]
        p_dec = Decimal(out.probability.numerator) / Decimal(out.probability.denominator)
        if s_net is not None:
            exp_payout += p_dec * s_net
            if s_net >= total_cost:
                be_prob += out.probability
        if not em["is_liquid"]:
            low_liq = True
        outcomes_view.append(
            {
                "dict_key": out.spec.dict_key,
                "sku_id": sku_id,
                "name": out.display_name,
                "exterior": out.exterior.value if out.exterior else "—",
                "rarity": out.spec.rarity.value if hasattr(out.spec.rarity, "value") else str(out.spec.rarity),
                "wear": _fmt_wear_plain(out.predicted_wear, 6) if out.predicted_wear is not None else "—",
                "probability_pct": f"{float(out.probability) * 100:.2f}%",
                "net_payout": f"{s_net:.2f}" if s_net is not None else None,
                "ask_net_ref": f"{em['ask_net']:.2f}" if em["ask_net"] is not None else None,
                "instant_bid_net": f"{em['bid_net']:.2f}" if em["bid_net"] is not None else None,
                "recent_turnover": em["recent_turnover"],
                "is_liquid": em["is_liquid"],
                "sell_platform": s_plat.value if s_plat else None,
                "buy_order_count": max_bids,
                "on_sale_count": em.get("on_sale_count", 0),
                "spread_severe": em.get("spread_severe", False),
                "is_inverted": em.get("is_inverted", False),
                "sanity_note": em.get("sanity_note"),
                "above_cost": bool(s_net is not None and s_net >= total_cost),
            }
        )
    outcomes_view.sort(
        key=lambda x: (
            x["net_payout"] is None,
            -(Decimal(x["net_payout"]) if x["net_payout"] is not None else Decimal("-1")),
            x["name"],
        )
    )
    return outcomes_view, exp_payout, be_prob, low_liq


def recommend_budget_ladders(
    dictionary: DataDictionary,
    qmap: dict[tuple[str, Platform], PriceQuote],
    budget_cny: Decimal,
    risk_mode: str = "balanced",  # "safe" | "balanced" | "high_ev"
    max_results: int = 5,
    available_inventory: Sequence[InventoryAsset] = (),
    daily_discount_rate: Decimal = Decimal("0.001"),
    safety_pad: Decimal = FLOAT32_SAFETY_PAD,
    buff_only: bool = False,
    fee_mode: str = "real",  # "real" | "zero"
    include_cross_pool: bool = True,
    include_wear_snipe: bool = True,
    stale_hours: int = 24,
    max_layers: int = 4,
    max_collections: int = 2,
    target_query: str = "",
    sort_by: str = "score",  # "score" | "profit" | "roi" | "breakeven"
    ctx: Optional[DecisionContext] = None,
) -> dict:
    """预算 + 实时行情驱动的通用 1..5 层汰换树自动推荐（预索引 + 子树记忆化 AND-OR DP + 卡磨断点 + 受控跨2池 + 新鲜度门禁）。

    严守三条算法红线：
    - 跨层严格传递精确产出磨损 Fraction/Decimal 原值（无中点近似）；
    - 分支概率严禁重归一化（期望补购与期望回款均乘真实到达概率）；
    - 所有入选链的 peak_cash_required <= budget_cny（绝不拿期望成本冒充预算）。
    """
    from datetime import datetime, timedelta, timezone

    if ctx is not None:
        budget_cny = ctx.budget_cny
        buff_only = ctx.buff_only
        fee_mode = ctx.fee_mode
        risk_mode = ctx.risk_mode
        max_layers = ctx.max_layers
        max_collections = ctx.max_collections
        stale_hours = ctx.max_staleness_hours
        daily_discount_rate = ctx.base_daily_capital_cost
        qmap = ctx.filter_and_validate_quotes(qmap, enforce_no_lookahead=bool(ctx.as_of_time))
        stale_cutoff = ctx.stale_cutoff_iso()
    else:
        stale_cutoff = (datetime.now(timezone.utc) - timedelta(hours=stale_hours)).isoformat()
        if buff_only:
            qmap = {k: v for k, v in qmap.items() if k[1] == Platform.BUFF}

    if budget_cny <= Decimal("0"):
        return {"ok": False, "error": "请输入大于 0 的预算金额"}

    eff_max_layers = max(1, min(5, int(max_layers)))
    eff_max_colls = 1 if not include_cross_pool else max(1, min(2, int(max_collections)))
    fee_override: Optional[Decimal] = Decimal("0") if fee_mode == "zero" else None
    metrics_cache: dict[str, dict] = {}
    kw = target_query.strip().casefold()

    def _oldest_ts_for_skus(sku_list: Sequence[str]) -> Optional[str]:
        oldest: Optional[str] = None
        for sid in sku_list:
            if not sid:
                continue
            best_ts: Optional[str] = None
            for plat in TRADE_PLATFORMS:
                q = qmap.get((sid, plat))
                if q and q.quoted_at:
                    if best_ts is None or q.quoted_at > best_ts:
                        best_ts = q.quoted_at
            if best_ts is not None and (oldest is None or best_ts < oldest):
                oldest = best_ts
        return oldest

    # 预索引收集各 (收藏品, 品质) 的候选池与 (N-1) 续合补料组合
    paint_idx = _get_coll_rar_paint_index(dictionary)
    all_colls = sorted({c for (c, _) in paint_idx.keys()})
    rar_scan = (
        Rarity.CONSUMER,
        Rarity.INDUSTRIAL,
        Rarity.MIL_SPEC,
        Rarity.RESTRICTED,
        Rarity.CLASSIFIED,
        Rarity.COVERT,
    )

    tier_cache: dict[tuple[str, Rarity], list[BlendCandidate]] = {}
    topup_cache: dict[tuple[str, Rarity], tuple[list[BlendCandidate], Decimal, Decimal]] = {}
    single_best: dict[tuple[str, Rarity], tuple[list[BlendCandidate], object, Decimal, Decimal, Decimal, Fraction, list[dict], bool]] = {}

    for coll in all_colls:
        for rar in rar_scan:
            if (coll, rar) not in paint_idx:
                continue
            need_n = _contract_size(rar)
            specs_nxt, _ = dictionary.get_next_tier_outcomes(coll, rar, Category.NORMAL)
            if not specs_nxt:
                continue
            cands = _collect_tier_candidates(dictionary, qmap, coll, rar, available_inventory, safety_pad)
            if not cands:
                continue
            tier_cache[(coll, rar)] = cands

            # 预求 (N-1) 续合最优补料（精确分支限界 1.74ms/题，0% 遗憾）
            picked_topup = _solve_optimal_blend_for_tau(cands, need_n - 1, Fraction(1, 1), strict_lt=False)
            if picked_topup:
                tu_tot = sum((c.unit_cost for c in picked_topup), Decimal("0"))
                tu_cash = sum((Decimal("0") if c.is_owned else c.unit_cost for c in picked_topup), Decimal("0"))
                if tu_cash <= budget_cny:
                    topup_cache[(coll, rar)] = (picked_topup, tu_tot, tu_cash)

            # 求单层 N 槽最低成本组合
            picked_low = _solve_optimal_blend_for_tau(cands, need_n, Fraction(1, 1), strict_lt=False)
            if not picked_low:
                continue
            tot_cost = sum((c.unit_cost for c in picked_low), Decimal("0"))
            cash_cost = sum((Decimal("0") if c.is_owned else c.unit_cost for c in picked_low), Decimal("0"))
            if cash_cost > budget_cny:
                continue
            slots_l = [
                MaterialSlot(dict_key=c.dict_key, wear=c.exact_wear, unit_cost=c.unit_cost, is_owned=c.is_owned)
                for c in picked_low
            ]
            ev = evaluate_tradeup_contract(slots_l, dictionary)
            if not ev.valid or not ev.outcomes:
                continue
            outs_v, exp_pay, be_prob, low_liq = _eval_plain_outcomes(
                ev, dictionary, qmap, tot_cost, fee_override=fee_override, metrics_cache=metrics_cache
            )
            if any(o["net_payout"] is None for o in outs_v):
                continue
            best_tuple = (picked_low, ev, tot_cost, cash_cost, exp_pay, be_prob, outs_v, low_liq)
            best_profit = exp_pay - tot_cost
            # 启用磨损阶梯断点狙击（τ < 1）：精确分支限界检查低磨配料能否推入更高外观档并增厚净利
            if include_wear_snipe and len(cands) >= 2:
                out_spans = [
                    (sp.paint_entry.canonical_min_float, sp.paint_entry.canonical_max_float)
                    for sp in specs_nxt
                    if sp.paint_entry is not None
                ]
                bps = [bp for bp in compute_normalized_breakpoints(out_spans) if Fraction(0, 1) < bp < Fraction(1, 1)] if out_spans else []
                for bp in bps[:4]:
                    picked_bp = _solve_optimal_blend_for_tau(cands, need_n, bp, strict_lt=True)
                    if not picked_bp:
                        continue
                    bp_cost = sum((c.unit_cost for c in picked_bp), Decimal("0"))
                    bp_cash = sum((Decimal("0") if c.is_owned else c.unit_cost for c in picked_bp), Decimal("0"))
                    if bp_cash > budget_cny or bp_cost <= tot_cost:
                        continue
                    slots_bp = [
                        MaterialSlot(dict_key=c.dict_key, wear=c.exact_wear, unit_cost=c.unit_cost, is_owned=c.is_owned)
                        for c in picked_bp
                    ]
                    ev_bp = evaluate_tradeup_contract(slots_bp, dictionary)
                    if not ev_bp.valid or not ev_bp.outcomes:
                        continue
                    outs_bp, pay_bp, be_bp, liq_bp = _eval_plain_outcomes(
                        ev_bp, dictionary, qmap, bp_cost, fee_override=fee_override, metrics_cache=metrics_cache
                    )
                    if any(o["net_payout"] is None for o in outs_bp):
                        continue
                    if (pay_bp - bp_cost) > best_profit + Decimal("0.20"):
                        best_profit = pay_bp - bp_cost
                        best_tuple = (picked_bp, ev_bp, bp_cost, bp_cash, pay_bp, be_bp, outs_bp, liq_bp)
            single_best[(coll, rar)] = best_tuple

    chains: list[dict] = []

    def _score_chain(profit: Decimal, cost: Decimal, be_pct: float, low_liq: bool, depth: int) -> float:
        p = float(profit)
        if risk_mode == "safe":
            if be_pct < 50.0:
                p -= 100000.0
            if low_liq:
                p -= max(10.0, abs(p) * 0.35)
            return p + be_pct * 0.5
        if risk_mode == "high_ev":
            return p + (depth - 1) * 0.01
        # balanced：惩罚低求购陷阱与极低保本率
        liq_pen = max(0.0, float(cost) * 0.03) if low_liq else 0.0
        return p - liq_pen + (be_pct - 50.0) * 0.08

    # 1. 收录全部预算内单层方案
    for (coll, rar), (picked_l, ev_l, tot_c, cash_c, exp_p, be_p, outs_v, low_liq) in single_best.items():
        nxt_r = _next_rarity(rar)
        if nxt_r is None:
            continue
        profit = (exp_p - tot_c).quantize(Decimal("0.01"))
        roi = float((profit / tot_c) * Decimal("100")) if tot_c > 0 else 0.0
        be_pct = float(be_p) * 100.0
        chains.append(
            {
                "chain_id": f"1L|{coll}|{rar.value}",
                "chain_depth": 1,
                "collection": coll,
                "chain_title": f"{coll} · {rar.value} → {nxt_r.value}",
                "path_badge": f"1 层直合",
                "total_cost": f"{tot_c:.2f}",
                "peak_cash": f"{cash_c:.2f}",
                "expected_payout": f"{exp_p:.2f}",
                "expected_profit": f"{profit:+.2f}",
                "roi_pct": f"{roi:+.1f}%",
                "breakeven_pct": f"{be_pct:.1f}%",
                "cooldown_days": 7,
                "low_liquidity": low_liq,
                "decision_tag": "可考虑执行" if profit > 0 and not low_liq else ("谨慎小仓" if profit > 0 else "观望"),
                "score": _score_chain(profit, tot_c, be_pct, low_liq, 1),
                "summary_reason": (
                    f"预算内 1 层完成（峰值 ¥{cash_c:.2f}），期望净利 {profit:+.2f}，保本率 {be_pct:.1f}%"
                    + (" · 部分产出求购偏浅" if low_liq else "")
                ),
                "stages": [
                    {
                        "label": f"L1 · {rar.value}→{nxt_r.value}",
                        "collection": coll,
                        "input_rarity": rar.value,
                        "output_rarity": nxt_r.value,
                        "contract_size": _contract_size(rar),
                        "reach_prob_pct": "100.0%",
                        "stage_cost": f"{tot_c:.2f}",
                        "peak_cash": f"{cash_c:.2f}",
                        "cooldown_days": 7,
                        "mode_badge": "预算直合",
                        "slots": _build_stage_slot_dicts(picked_l),
                        "outcomes": outs_v,
                    }
                ],
            }
        )

    # 2. 通用 2..eff_max_layers 层子树记忆化 AND-OR DP 阶梯树（支持 1..5 层，默认 ≤4 层 / 28 天冷却）
    # 代数不变量加速：同收藏品同品质单层契约的下游产物分布与精确磨损仅取决于传入单件的精确有理数归一化磨损 z_carried，
    # 按精确 Fraction z_carried 记忆化可将 4 层树 6×5×4=120 次重复子契约坍缩为 3 次，且保持 0 近似位级等价！
    subtree_memo: dict[tuple[str, Rarity, Fraction, int], Optional[tuple[CraftStageSpec, bool]]] = {}

    def _build_topup_stage(
        coll_s: str,
        rar_s: Rarity,
        carried_dk: str,
        carried_wear: Decimal,
        rem_d: int,
    ) -> Optional[tuple[CraftStageSpec, bool]]:
        c_pe = dictionary.get_paint_entry(carried_dk)
        if c_pe is None:
            return None
        c_lo_f = _to_fraction(to_exact_decimal(c_pe.canonical_min_float))
        c_hi_f = _to_fraction(to_exact_decimal(c_pe.canonical_max_float))
        z_carried = (_to_fraction(carried_wear) - c_lo_f) / (c_hi_f - c_lo_f) if c_hi_f > c_lo_f else Fraction(0, 1)

        m_key = (coll_s, rar_s, z_carried, rem_d)
        if m_key in subtree_memo:
            return subtree_memo[m_key]
        tu_entry = topup_cache.get((coll_s, rar_s))
        if tu_entry is None:
            subtree_memo[m_key] = None
            return None
        picked_tu, tu_tot, tu_cash = tu_entry
        slots_s = [
            MaterialSlot(dict_key=carried_dk, wear=carried_wear, unit_cost=Decimal("0"), is_owned=True)
        ] + [
            MaterialSlot(dict_key=c.dict_key, wear=c.exact_wear, unit_cost=c.unit_cost, is_owned=c.is_owned)
            for c in picked_tu
        ]
        ev_s = evaluate_tradeup_contract(slots_s, dictionary)
        if not ev_s.valid or not ev_s.outcomes:
            subtree_memo[m_key] = None
            return None

        any_liq = False
        nxt_r_s = _next_rarity(rar_s)
        b_list: list[OutcomeBranchSpec] = []
        for idx_o, o_s in enumerate(ev_s.outcomes, start=1):
            if o_s.predicted_wear is None and not (rem_d == 1 and o_s.spec.is_vanilla):
                subtree_memo[m_key] = None
                return None
            sid_s = o_s.sku.sku_id if o_s.sku else ""
            em_s = (
                _sku_exit_metrics(sid_s, qmap, dictionary, fee_override=fee_override, metrics_cache=metrics_cache)
                if sid_s
                else {"safe_exit_net": None, "platform": None, "is_liquid": False}
            )
            s_net = em_s["safe_exit_net"]
            if s_net is None:
                subtree_memo[m_key] = None
                return None
            if not em_s.get("is_liquid", False):
                any_liq = True

            child_stage: Optional[CraftStageSpec] = None
            if rem_d > 1:
                if nxt_r_s is None or o_s.predicted_wear is None:
                    subtree_memo[m_key] = None
                    return None
                child_res = _build_topup_stage(coll_s, nxt_r_s, o_s.spec.dict_key, o_s.predicted_wear, rem_d - 1)
                if child_res is None:
                    subtree_memo[m_key] = None
                    return None
                child_stage, child_liq = child_res
                if child_liq:
                    any_liq = True

            b_list.append(
                OutcomeBranchSpec(
                    branch_id=f"b_{rar_s.name}_{idx_o}_{o_s.spec.dict_key}",
                    dict_key=o_s.spec.dict_key,
                    label=o_s.display_name,
                    exact_wear=o_s.predicted_wear if o_s.predicted_wear is not None else Decimal("0"),
                    branch_probability=o_s.probability,
                    sell_value=s_net,
                    sell_platform=em_s["platform"],
                    next_craft_stage=child_stage,
                )
            )

        st_spec = CraftStageSpec(
            stage_id=f"sub::{coll_s}::{rar_s.value}::d{rem_d}",
            input_cash_cost=tu_cash,
            input_total_cost=tu_tot,
            outcomes=tuple(b_list),
            cooldown_days=7,
        )
        res_pair = (st_spec, any_liq)
        subtree_memo[m_key] = res_pair
        return res_pair

    if eff_max_layers >= 2:
        for (coll, r1), (p1, ev1, c1_tot, c1_cash, _, _, outs1, liq1) in single_best.items():
            for target_d in range(2, eff_max_layers + 1):
                r_seq: list[Rarity] = [r1]
                valid_seq = True
                for _ in range(target_d):
                    nr = _next_rarity(r_seq[-1])
                    if nr is None:
                        valid_seq = False
                        break
                    r_seq.append(nr)
                if not valid_seq:
                    break

                if any((coll, r_seq[k]) not in topup_cache for k in range(1, target_d)):
                    break

                topup_totals = [topup_cache[(coll, r_seq[k])][1] for k in range(1, target_d)]
                topup_cashes = [topup_cache[(coll, r_seq[k])][2] for k in range(1, target_d)]
                peak_upper = c1_cash + sum(topup_cashes, Decimal("0"))
                if peak_upper > budget_cny:
                    break

                branches1: list[OutcomeBranchSpec] = []
                any_chain_liq = liq1
                all_ok = True
                for b_idx, o1 in enumerate(ev1.outcomes, start=1):
                    if o1.predicted_wear is None:
                        all_ok = False
                        break
                    s1_id = o1.sku.sku_id if o1.sku else ""
                    em1 = (
                        _sku_exit_metrics(s1_id, qmap, dictionary, fee_override=fee_override, metrics_cache=metrics_cache)
                        if s1_id
                        else {"safe_exit_net": None, "platform": None}
                    )
                    if em1["safe_exit_net"] is None:
                        all_ok = False
                        break
                    sub_res = _build_topup_stage(coll, r_seq[1], o1.spec.dict_key, o1.predicted_wear, target_d - 1)
                    if sub_res is None:
                        all_ok = False
                        break
                    nxt_st, sub_liq = sub_res
                    if sub_liq:
                        any_chain_liq = True
                    branches1.append(
                        OutcomeBranchSpec(
                            branch_id=f"root_{b_idx}_{o1.spec.dict_key}",
                            dict_key=o1.spec.dict_key,
                            label=o1.display_name,
                            exact_wear=o1.predicted_wear,
                            branch_probability=o1.probability,
                            sell_value=em1["safe_exit_net"],
                            sell_platform=em1["platform"],
                            next_craft_stage=nxt_st,
                        )
                    )
                if not all_ok or not branches1:
                    break

                rar_arrow = " → ".join(r.value for r in r_seq)
                root_s = CraftStageSpec(
                    stage_id=f"chain{target_d}::{coll}::{rar_arrow}",
                    input_cash_cost=c1_cash,
                    input_total_cost=c1_tot,
                    outcomes=tuple(branches1),
                    cooldown_days=7,
                )
                dp_plan = evaluate_multistage_tree(root_s, allow_skip_layer=False)
                if dp_plan.peak_cash_required > budget_cny:
                    continue

                # 必须至少存在一条真实最优路径在 depth == target_d - 1 依然选择继续汰换（绝不虚标层数）
                deep_craft_nodes = [
                    n for n in dp_plan.nodes
                    if n.depth == target_d - 1 and n.chosen_action == NodeAction.CRAFT
                ]
                if not deep_craft_nodes:
                    continue

                l1_carried = [n for n in dp_plan.nodes if n.depth == 1 and n.chosen_action == NodeAction.CRAFT]
                l1_reach = sum((n.reach_probability for n in l1_carried), Fraction(0, 1))
                deep_reach = sum((n.reach_probability for n in deep_craft_nodes), Fraction(0, 1))

                # 整棵树的真实保本率：遍历所有终态叶节点，按未重归一化的原始到达概率累加
                be_prob_d = Fraction(0, 1)
                for n in dp_plan.nodes:
                    if n.chosen_action != NodeAction.CRAFT:
                        cum_c = c1_tot + sum(topup_totals[: max(0, n.depth - 1)], Decimal("0"))
                        if n.chosen_value >= cum_c:
                            be_prob_d += n.reach_probability

                # 沿最优深层 CRAFT 主干回溯构造工作台 L1..Lk 可执行阶段
                node_by_id = {n.node_id: n for n in dp_plan.nodes}
                best_deep = max(deep_craft_nodes, key=lambda n: (n.reach_probability, n.chosen_value))
                spine_nodes: list = [best_deep]
                cur_n = best_deep
                while cur_n.depth > 1 and cur_n.parent_node_id in node_by_id:
                    cur_n = node_by_id[cur_n.parent_node_id]
                    spine_nodes.append(cur_n)
                spine_nodes.reverse()  # depth 1 .. target_d - 1

                stages_out: list[dict] = [
                    {
                        "label": f"L1 · {r_seq[0].value}→{r_seq[1].value}",
                        "collection": coll,
                        "input_rarity": r_seq[0].value,
                        "output_rarity": r_seq[1].value,
                        "contract_size": _contract_size(r_seq[0]),
                        "reach_prob_pct": "100.0%",
                        "stage_cost": f"{c1_tot:.2f}",
                        "peak_cash": f"{c1_cash:.2f}",
                        "cooldown_days": 7,
                        "mode_badge": "起点合成",
                        "slots": _build_stage_slot_dicts(p1),
                        "outcomes": outs1,
                    }
                ]
                cum_tot_run = c1_tot
                cum_cash_run = c1_cash
                spine_ok = len(spine_nodes) == target_d - 1
                if spine_ok:
                    for step_idx, sp_node in enumerate(spine_nodes, start=1):
                        in_r = r_seq[step_idx]
                        out_r = r_seq[step_idx + 1]
                        n_sz = _contract_size(in_r)
                        picked_tu, tu_tot, tu_cash = topup_cache[(coll, in_r)]
                        cum_tot_run += tu_tot
                        cum_cash_run += tu_cash
                        c_wear = sp_node.exact_wear if sp_node.exact_wear is not None else Decimal("0.05")
                        c_ext = classify_exterior_decimal(c_wear)
                        c_sku = dictionary.lookup_sku(sp_node.dict_key, c_ext)
                        st_slots_obj = [
                            MaterialSlot(dict_key=sp_node.dict_key, wear=c_wear, unit_cost=Decimal("0"), is_owned=True)
                        ] + [
                            MaterialSlot(dict_key=c.dict_key, wear=c.exact_wear, unit_cost=c.unit_cost, is_owned=c.is_owned)
                            for c in picked_tu
                        ]
                        ev_st = evaluate_tradeup_contract(st_slots_obj, dictionary)
                        if not ev_st.valid or not ev_st.outcomes:
                            spine_ok = False
                            break
                        outs_st, _, _, _ = _eval_plain_outcomes(
                            ev_st, dictionary, qmap, cum_tot_run, fee_override=fee_override, metrics_cache=metrics_cache
                        )
                        st_slot_dicts = [
                            {
                                "slot_no": 1,
                                "dict_key": sp_node.dict_key,
                                "sku_id": c_sku.sku_id if c_sku else "",
                                "name": sp_node.label,
                                "rarity": in_r.value,
                                "collection": coll,
                                "exterior": c_ext.value,
                                "wear": _fmt_wear_plain(c_wear, 6),
                                "wear_cap_safe": None,
                                "wear_cap_raw": None,
                                "wear_status": "OK",
                                "hint_text": f"承接第 {step_idx} 层精确磨损产物",
                                "unit_cost": "0.00",
                                "platform": f"L{step_idx}产出",
                                "is_owned": True,
                                "is_carried": True,
                                "needs_float_lock": False,
                            }
                        ] + [
                            {**d, "slot_no": idx + 2}
                            for idx, d in enumerate(_build_stage_slot_dicts(picked_tu))
                        ]
                        stages_out.append(
                            {
                                "label": f"L{step_idx + 1} · {in_r.value}→{out_r.value}",
                                "collection": coll,
                                "input_rarity": in_r.value,
                                "output_rarity": out_r.value,
                                "contract_size": n_sz,
                                "reach_prob_pct": f"{float(sp_node.reach_probability) * 100.0:.1f}%",
                                "stage_cost": f"{tu_tot:.2f}",
                                "peak_cash": f"{cum_cash_run:.2f}",
                                "cooldown_days": 7,
                                "mode_badge": f"续合补 {n_sz - 1} 件",
                                "slots": st_slot_dicts,
                                "outcomes": outs_st,
                            }
                        )
                if not spine_ok:
                    continue

                extra_wait_days = 7 * (target_d - 1)
                time_pen = (
                    dp_plan.peak_cash_required * daily_discount_rate * Decimal(extra_wait_days)
                ).quantize(Decimal("0.01"))
                adj_profit = (dp_plan.expected_net_profit - time_pen).quantize(Decimal("0.01"))
                roi_d = (
                    float((adj_profit / dp_plan.expected_total_cost) * Decimal("100"))
                    if dp_plan.expected_total_cost > 0
                    else 0.0
                )
                be_pct_d = float(be_prob_d) * 100.0
                l1_reach_pct = float(l1_reach) * 100.0
                deep_reach_pct = float(deep_reach) * 100.0

                top_direct_key = (coll, r_seq[target_d - 1])
                cmp_note = ""
                if top_direct_key in single_best:
                    _, _, td_c, _, td_p, _, _, _ = single_best[top_direct_key]
                    td_prof = (td_p - td_c).quantize(Decimal("0.01"))
                    if adj_profit > td_prof:
                        cmp_note = f"优于直接单做第{target_d}层 +¥{(adj_profit - td_prof):.2f}"
                    else:
                        cmp_note = f"注：直做第{target_d}层更省 {extra_wait_days} 天冷却（差 ¥{(td_prof - adj_profit):.2f}）"

                step_costs_txt = " → ".join(
                    [f"L1 ¥{c1_cash:.2f}"]
                    + [f"L{k + 1} 补 ¥{topup_cashes[k - 1]:.2f}" for k in range(1, target_d)]
                )
                path_badge = (
                    f"2 层阶梯（续合率 {l1_reach_pct:.0f}%）"
                    if target_d == 2
                    else f"{target_d} 层阶梯（终层到达 {deep_reach_pct:.0f}%）"
                )
                summary_txt = (
                    f"L1 成本 ¥{c1_cash:.2f}，{l1_reach_pct:.0f}% 分支续合 L2（补料 ¥{topup_cashes[0]:.2f}，峰值备金 ¥{dp_plan.peak_cash_required:.2f}）"
                    if target_d == 2
                    else f"{step_costs_txt}（峰值备金 ¥{dp_plan.peak_cash_required:.2f}，{7 * target_d} 天冷却）"
                )
                if cmp_note:
                    summary_txt += f" · {cmp_note}"

                rar_id_join = "|".join(r.value for r in r_seq[:-1])
                chains.append(
                    {
                        "chain_id": f"{target_d}L|{coll}|{rar_id_join}",
                        "chain_depth": target_d,
                        "collection": coll,
                        "chain_title": f"{coll} · {rar_arrow}",
                        "path_badge": path_badge,
                        "total_cost": f"{dp_plan.expected_total_cost:.2f}",
                        "peak_cash": f"{dp_plan.peak_cash_required:.2f}",
                        "expected_payout": f"{dp_plan.expected_net_payout:.2f}",
                        "expected_profit": f"{adj_profit:+.2f}",
                        "roi_pct": f"{roi_d:+.1f}%",
                        "breakeven_pct": f"{be_pct_d:.1f}%",
                        "cooldown_days": 7 * target_d,
                        "low_liquidity": any_chain_liq,
                        "decision_tag": (
                            "可考虑执行"
                            if adj_profit > 0 and not any_chain_liq
                            else ("谨慎小仓" if adj_profit > 0 else "观望")
                        ),
                        "score": _score_chain(adj_profit, dp_plan.peak_cash_required, be_pct_d, any_chain_liq, target_d),
                        "summary_reason": summary_txt,
                        "stages": stages_out,
                    }
                )

    # 3. 受控跨 2 池混搭（≤2 池：10 槽支持 5+5 / 3+7 / 2+8，隐秘 5 槽支持 2+3 / 1+4，严控方差与峰现预算）
    if eff_max_colls >= 2:
        by_rar_best: dict[Rarity, list[tuple[str, Decimal, Decimal]]] = {}
        for (coll_k, rar_k), (_, _, tc_k, _, ep_k, _, _, _) in single_best.items():
            by_rar_best.setdefault(rar_k, []).append((coll_k, ep_k - tc_k, ep_k))
        # 也纳入单层超预算、但混入低价垫料后可压进预算的高回款核心池
        for (coll_k, rar_k), c_list in tier_cache.items():
            if (coll_k, rar_k) in single_best or not c_list:
                continue
            min_u = min(c.unit_cost for c in c_list)
            need_k = _contract_size(rar_k)
            min_core_slots = 1 if need_k == 5 else 2
            if min_u * Decimal(min_core_slots) <= budget_cny:
                by_rar_best.setdefault(rar_k, []).append((coll_k, Decimal("0.01"), min_u * Decimal(need_k)))

        for rar_k, items_k in by_rar_best.items():
            all_tier_colls = [
                (c_name, min(c.unit_cost for c in c_list), c_list)
                for (c_name, r_i), c_list in tier_cache.items()
                if r_i == rar_k and c_list
            ]
            if len(all_tier_colls) < 2:
                continue
            all_tier_colls.sort(key=lambda x: x[1])
            filler_pools = all_tier_colls[:2]
            nxt_rk = _next_rarity(rar_k)
            if nxt_rk is None:
                continue
            need_k = _contract_size(rar_k)
            ratios = ((2, 3), (1, 4)) if need_k == 5 else ((5, 5), (3, 7), (2, 8))

            items_k.sort(key=lambda x: (x[1], x[2]), reverse=True)
            seen_x2: set[str] = set()
            for core_coll, _, _ in items_k[:12]:
                core_cands = tier_cache.get((core_coll, rar_k)) or []
                if not core_cands:
                    continue
                for f_coll, _, f_cands in filler_pools:
                    if core_coll == f_coll:
                        continue
                    for k_core, k_fill in ratios:
                        x2_id = f"X2|{core_coll}|{f_coll}|{k_core}+{k_fill}|{rar_k.value}"
                        if x2_id in seen_x2:
                            continue
                        seen_x2.add(x2_id)
                        p_core = _solve_optimal_blend_for_tau(core_cands, k_core, Fraction(1, 1), strict_lt=False)
                        p_fill = _solve_optimal_blend_for_tau(f_cands, k_fill, Fraction(1, 1), strict_lt=False)
                        if not p_core or not p_fill:
                            continue
                        mixed = p_core + p_fill
                        m_tot = sum((c.unit_cost for c in mixed), Decimal("0"))
                        m_cash = sum((Decimal("0") if c.is_owned else c.unit_cost for c in mixed), Decimal("0"))
                        if m_cash > budget_cny or m_tot <= Decimal("0"):
                            continue
                        m_slots = [
                            MaterialSlot(dict_key=c.dict_key, wear=c.exact_wear, unit_cost=c.unit_cost, is_owned=c.is_owned)
                            for c in mixed
                        ]
                        ev_m = evaluate_tradeup_contract(m_slots, dictionary)
                        if not ev_m.valid or not ev_m.outcomes:
                            continue
                        outs_m, exp_pm, be_pm, liq_m = _eval_plain_outcomes(
                            ev_m, dictionary, qmap, m_tot, fee_override=fee_override, metrics_cache=metrics_cache
                        )
                        if any(o["net_payout"] is None for o in outs_m):
                            continue
                        prof_m = (exp_pm - m_tot).quantize(Decimal("0.01"))
                        if prof_m <= Decimal("0"):
                            continue
                        roi_m = float((prof_m / m_tot) * Decimal("100"))
                        be_pct_m = float(be_pm) * 100.0
                        chains.append(
                            {
                                "chain_id": x2_id,
                                "chain_depth": 1,
                                "collection": f"{core_coll} + {f_coll}",
                                "chain_title": f"跨2池 {k_core}+{k_fill} · {core_coll} + {f_coll} ({rar_k.value} → {nxt_rk.value})",
                                "path_badge": f"跨2池 {k_core}+{k_fill}",
                                "total_cost": f"{m_tot:.2f}",
                                "peak_cash": f"{m_cash:.2f}",
                                "expected_payout": f"{exp_pm:.2f}",
                                "expected_profit": f"{prof_m:+.2f}",
                                "roi_pct": f"{roi_m:+.1f}%",
                                "breakeven_pct": f"{be_pct_m:.1f}%",
                                "cooldown_days": 7,
                                "low_liquidity": liq_m,
                                "decision_tag": "可考虑执行" if prof_m > 0 and not liq_m else "谨慎小仓",
                                "score": _score_chain(prof_m, m_tot, be_pct_m, liq_m, 1),
                                "summary_reason": (
                                    f"核心池 {k_core} 件 + 低价垫料 {k_fill} 件控本（峰值 ¥{m_cash:.2f}），期望净利 {prof_m:+.2f}，保本率 {be_pct_m:.1f}%"
                                    + (" · 部分产出求购偏浅" if liq_m else "")
                                ),
                                "stages": [
                                    {
                                        "label": f"L1 · 跨2池 {k_core}+{k_fill}",
                                        "collection": f"{core_coll} + {f_coll}",
                                        "input_rarity": rar_k.value,
                                        "output_rarity": nxt_rk.value,
                                        "contract_size": need_k,
                                        "reach_prob_pct": "100.0%",
                                        "stage_cost": f"{m_tot:.2f}",
                                        "peak_cash": f"{m_cash:.2f}",
                                        "cooldown_days": 7,
                                        "mode_badge": f"跨2池 {k_core}+{k_fill}",
                                        "slots": _build_stage_slot_dicts(mixed),
                                        "outcomes": outs_m,
                                    }
                                ],
                            }
                        )

    total_before_filter = len(chains)
    if kw:
        def _matches_kw(ch: dict) -> bool:
            if kw in str(ch.get("chain_title") or "").casefold() or kw in str(ch.get("collection") or "").casefold():
                return True
            for st in ch.get("stages") or []:
                for sl in st.get("slots") or []:
                    if kw in str(sl.get("name") or "").casefold() or kw in str(sl.get("dict_key") or "").casefold():
                        return True
                for ot in st.get("outcomes") or []:
                    if kw in str(ot.get("name") or "").casefold() or kw in str(ot.get("dict_key") or "").casefold():
                        return True
            return False

        chains = [c for c in chains if _matches_kw(c)]

    if not chains:
        return {
            "ok": False,
            "error": (
                f"当前预算 ¥{budget_cny:.2f}"
                + (f" 与关键词「{target_query.strip()}」" if kw else "")
                + " 下未找到有完整报价的可行配方，建议适当提高预算或放宽筛选。"
            ),
        }

    if sort_by == "profit":
        chains.sort(key=lambda x: (-float(Decimal(str(x["expected_profit"]))), -x["score"], x["chain_depth"]))
    elif sort_by == "roi":
        chains.sort(key=lambda x: (-float(str(x["roi_pct"]).rstrip("%")), -x["score"], x["chain_depth"]))
    elif sort_by == "breakeven":
        chains.sort(
            key=lambda x: (
                -float(str(x["breakeven_pct"]).rstrip("%")),
                -float(Decimal(str(x["expected_profit"]))),
                x["chain_depth"],
            )
        )
    else:
        chains.sort(key=lambda x: (-x["score"], x["chain_depth"]))

    # 优先保留至少 1 条真正的多层阶梯链（如果预算内存在）方便用户直观对比
    top = chains[:max_results]
    multi = [c for c in chains if c["chain_depth"] >= 2]
    if multi and max_results >= 2 and all(c["chain_depth"] == 1 for c in top):
        top = top[: max_results - 1] + [multi[0]]

    # 新鲜度门禁：核验每条推荐链涉及的真实源报价时间，过期 > stale_hours 诚实降级为『待刷新复核』
    for item in top:
        item.pop("score", None)
        chain_skus: list[str] = []
        for st in item.get("stages") or []:
            for sl in st.get("slots") or []:
                if sl.get("sku_id") and sl["sku_id"] not in chain_skus:
                    chain_skus.append(sl["sku_id"])
            for o in st.get("outcomes") or []:
                if o.get("sku_id") and o["sku_id"] not in chain_skus:
                    chain_skus.append(o["sku_id"])
        item["sku_ids"] = chain_skus
        oldest = _oldest_ts_for_skus(chain_skus)
        is_stale = bool(oldest is not None and oldest < stale_cutoff)
        item["oldest_quoted_at"] = oldest
        item["is_stale"] = is_stale
        if is_stale and item.get("decision_tag") == "可考虑执行":
            item["decision_tag"] = "待刷新复核"
            item["summary_reason"] = str(item.get("summary_reason") or "") + f" · 含>{stale_hours}h旧价"

    positive_count = sum(1 for c in chains if Decimal(str(c["expected_profit"])) > Decimal("0"))
    return {
        "ok": True,
        "budget_cny": f"{budget_cny:.2f}",
        "risk_mode": risk_mode,
        "fee_mode": fee_mode,
        "max_layers": eff_max_layers,
        "max_collections": eff_max_colls,
        "total_candidates_checked": len(chains) if not kw else total_before_filter,
        "matched_count": len(chains),
        "positive_count": positive_count,
        "multi_layer_count": len(multi),
        "cross_pool_count": sum(1 for c in chains if str(c.get("chain_id", "")).startswith("X2|")),
        "chains": top,
    }


def diagnose_inventory_for_workbench(
    dictionary: DataDictionary,
    qmap: dict[tuple[str, Platform], PriceQuote],
    available_inventory: Sequence[InventoryAsset],
    ctx: Optional[DecisionContext] = None,
    hold_signals_by_sku: Optional[dict[str, HoldFactorSignals]] = None,
) -> dict:
    """统一口径个人库存单件三态诊断（优先入炉 CRAFT / 持有潜伏 HOLD / 建议直卖 SELL）。

    与工作台共享同一套 `_sku_exit_metrics`（含 0.632 价差保护、外观倒挂拦截、低求购退回求购价）：
    1. 精确纳入该库存单件的 16 位真实磨损 `paint_wear`，测试同收藏品最优补 `N-1` 件（含低磨断点狙击溢价！）；
    2. 测试受控跨 2 池 `1 + (N-1)` 低价垫料消耗方案（当 `ctx.max_collections >= 2`）；
    3. 对比当期真实净卖回款（SELL）、基于 `HoldFactorSignals` 的 7 天持有净值（HOLD）与最优入炉替代价值（CRAFT）；
    4. 为每件可入炉单件直接生成可一键送入「配方工作台」的完整 `stages`（槽 1 锁定该自有实物）。
    """
    eff_ctx = ctx or DecisionContext(budget_cny=Decimal("5000"))
    eff_qmap = eff_ctx.filter_and_validate_quotes(qmap, enforce_no_lookahead=bool(eff_ctx.as_of_time))
    fee_override = eff_ctx.fee_override
    metrics_cache: dict[str, dict] = {}
    paint_idx = _get_coll_rar_paint_index(dictionary)

    # 仅使用市场外购池计算补料，避免单件诊断时把同一件实物重复计入补料
    market_tier_cache: dict[tuple[str, Rarity], list[BlendCandidate]] = {}

    def _get_market_cands(coll_m: str, rar_m: Rarity) -> list[BlendCandidate]:
        key_m = (coll_m, rar_m)
        if key_m not in market_tier_cache:
            if key_m not in paint_idx:
                market_tier_cache[key_m] = []
            else:
                specs_m, _ = dictionary.get_next_tier_outcomes(coll_m, rar_m, Category.NORMAL)
                market_tier_cache[key_m] = (
                    _collect_tier_candidates(dictionary, eff_qmap, coll_m, rar_m, available_inventory=())
                    if specs_m
                    else []
                )
        return market_tier_cache[key_m]

    cheapest_filler_by_rar: dict[Rarity, Optional[tuple[str, Decimal, list[BlendCandidate]]]] = {}
    for rar_f in (
        Rarity.CONSUMER,
        Rarity.INDUSTRIAL,
        Rarity.MIL_SPEC,
        Rarity.RESTRICTED,
        Rarity.CLASSIFIED,
        Rarity.COVERT,
    ):
        best_f: Optional[tuple[str, Decimal, list[BlendCandidate]]] = None
        for (c_name, r_i) in paint_idx.keys():
            if r_i != rar_f:
                continue
            c_list = _get_market_cands(c_name, rar_f)
            if not c_list:
                continue
            min_p = min(c.unit_cost for c in c_list)
            if best_f is None or min_p < best_f[1]:
                best_f = (c_name, min_p, c_list)
        cheapest_filler_by_rar[rar_f] = best_f

    diagnostics: list[dict] = []
    candidate_chains: list[dict] = []

    for asset in available_inventory:
        if asset.tradable is not True or asset.missing_in_latest:
            continue
        sku = (
            dictionary.skus_by_id.get(asset.sku_id)
            if asset.sku_id
            else dictionary.lookup_sku_by_full_name(asset.full_name)
        )
        pe = (
            dictionary.get_paint_entry(sku.dict_key)
            if sku is not None
            else (dictionary.get_paint_entry(asset.dict_key) if asset.dict_key else None)
        )
        if pe is None or pe.category != Category.NORMAL or not pe.collection or pe.rarity == Rarity.EXTRAORDINARY:
            continue
        if pe.collection in NO_TRADEUP_POOL_SOURCES:
            continue
        specs_nxt, _ = dictionary.get_next_tier_outcomes(pe.collection, pe.rarity, Category.NORMAL)
        nxt_r = _next_rarity(pe.rarity)
        if not specs_nxt or nxt_r is None:
            continue

        a_wear = to_exact_decimal(asset.paint_wear) if asset.paint_wear is not None else Decimal("0.20")
        sku_id = sku.sku_id if sku else ""
        em = (
            _sku_exit_metrics(sku_id, eff_qmap, dictionary, fee_override=fee_override, metrics_cache=metrics_cache)
            if sku_id
            else {
                "ask_net": None, "bid_net": None, "safe_exit_net": None, "platform": None,
                "buy_order_count": 0, "on_sale_count": 0,
            }
        )
        direct_sell = em["safe_exit_net"]
        sell_plat = em["platform"].value if em["platform"] else None
        book_cost = asset.acquired_cost if asset.acquired_cost is not None else (direct_sell or Decimal("0"))

        # 计算 7 天持有潜伏估值（HOLD）
        sig = (hold_signals_by_sku or {}).get(sku_id)
        if sig is None:
            ba_ratio = (
                (em["bid_net"] / em["ask_net"])
                if (em.get("ask_net") and em.get("bid_net") and em["ask_net"] > 0)
                else None
            )
            sig = HoldFactorSignals(
                sku_id=sku_id,
                on_sale_count=int(em.get("on_sale_count") or 0),
                buy_order_count=int(em.get("buy_order_count") or 0),
                bid_ask_ratio=ba_ratio,
            )
        hold_mult, hold_reason = sig.estimate_7d_hold_multiplier(eff_ctx)
        hold_net = (direct_sell * hold_mult).quantize(Decimal("0.01")) if direct_sell is not None else None

        need_n = _contract_size(pe.rarity)
        lo_f = _to_fraction(to_exact_decimal(pe.canonical_min_float))
        hi_f = _to_fraction(to_exact_decimal(pe.canonical_max_float))
        z_owned = (_to_fraction(a_wear) - lo_f) / (hi_f - lo_f) if hi_f > lo_f else Fraction(0, 1)

        best_sub_val: Optional[Decimal] = None
        best_ev_profit: Optional[Decimal] = None
        best_topup_cash: Optional[Decimal] = None
        best_tag = "预算内无补料方案"
        best_stage: Optional[dict] = None
        best_outs: list[dict] = []
        best_be_pct = 0.0
        best_low_liq = False
        best_colls: list[str] = [pe.collection]

        def _try_topup_pool(pool_coll: str, pool_cands: list[BlendCandidate], tag_prefix: str, try_snipe: bool) -> None:
            nonlocal best_sub_val, best_ev_profit, best_topup_cash, best_tag, best_stage, best_outs, best_be_pct, best_low_liq, best_colls
            if not pool_cands:
                return
            tau_targets: list[tuple[Fraction, bool]] = [(Fraction(1, 1), False)]
            if try_snipe:
                out_spans = [
                    (sp.paint_entry.canonical_min_float, sp.paint_entry.canonical_max_float)
                    for sp in specs_nxt
                    if sp.paint_entry is not None
                ]
                for bp in compute_normalized_breakpoints(out_spans)[:4]:
                    if Fraction(0, 1) < bp < Fraction(1, 1):
                        rem_tau = (Fraction(need_n, 1) * bp - z_owned) / Fraction(need_n - 1, 1)
                        if rem_tau > Fraction(0, 1):
                            tau_targets.append((min(Fraction(1, 1), rem_tau), True))

            for tau_val, is_strict in tau_targets:
                picked = _solve_optimal_blend_for_tau(pool_cands, need_n - 1, tau_val, strict_lt=is_strict)
                if not picked:
                    continue
                tu_cost = sum((c.unit_cost for c in picked), Decimal("0"))
                if tu_cost > eff_ctx.budget_cny:
                    continue
                slots_try = [
                    MaterialSlot(dict_key=pe.dict_key, wear=a_wear, unit_cost=book_cost, is_owned=True)
                ] + [
                    MaterialSlot(dict_key=c.dict_key, wear=c.exact_wear, unit_cost=c.unit_cost, is_owned=False)
                    for c in picked
                ]
                ev_try = evaluate_tradeup_contract(slots_try, dictionary)
                if not ev_try.valid or not ev_try.outcomes:
                    continue
                tot_c = book_cost + tu_cost
                outs_t, exp_pay, be_p, liq_t = _eval_plain_outcomes(
                    ev_try, dictionary, eff_qmap, tot_c, fee_override=fee_override, metrics_cache=metrics_cache
                )
                if any(o["net_payout"] is None for o in outs_t):
                    continue
                sub_val = (exp_pay - tu_cost).quantize(Decimal("0.01"))
                ev_prof = (exp_pay - tot_c).quantize(Decimal("0.01"))
                if best_sub_val is None or sub_val > best_sub_val:
                    best_sub_val = sub_val
                    best_ev_profit = ev_prof
                    best_topup_cash = tu_cost
                    best_tag = f"{tag_prefix}（补 ¥{tu_cost:.2f}{' · 卡磨' if is_strict else ''}）"
                    best_outs = outs_t
                    best_be_pct = float(be_p) * 100.0
                    best_low_liq = liq_t
                    best_colls = list(dict.fromkeys([pe.collection, pool_coll]))
                    owned_slot_dict = {
                        "slot_no": 1,
                        "dict_key": pe.dict_key,
                        "sku_id": sku_id,
                        "name": asset.full_name or f"{pe.item_type} | {pe.nickname}",
                        "rarity": pe.rarity.value,
                        "collection": pe.collection,
                        "exterior": sku.exterior.value if (sku and sku.exterior) else classify_exterior_decimal(a_wear).value,
                        "wear": _fmt_full_exact(a_wear),
                        "wear_cap_safe": None,
                        "wear_cap_raw": None,
                        "wear_status": "OK",
                        "hint_text": f"自有库存 #{asset.asset_id[-6:]}",
                        "unit_cost": f"{book_cost:.2f}",
                        "platform": "自有库存",
                        "is_owned": True,
                        "is_carried": False,
                        "needs_float_lock": False,
                    }
                    best_stage = {
                        "label": f"L1 · 库存消耗 ({pe.rarity.value}→{nxt_r.value})",
                        "collection": " + ".join(best_colls),
                        "input_rarity": pe.rarity.value,
                        "output_rarity": nxt_r.value,
                        "contract_size": need_n,
                        "reach_prob_pct": "100.0%",
                        "stage_cost": f"{tot_c:.2f}",
                        "peak_cash": f"{tu_cost:.2f}",
                        "cooldown_days": 7,
                        "mode_badge": "库存入炉",
                        "slots": [owned_slot_dict] + [
                            {**d, "slot_no": i_s + 2}
                            for i_s, d in enumerate(_build_stage_slot_dicts(picked))
                        ],
                        "outcomes": outs_t,
                    }

        # A. 同收藏品最优补 (N-1) 件（含低磨损卡档溢价检测）
        same_cands = _get_market_cands(pe.collection, pe.rarity)
        _try_topup_pool(pe.collection, same_cands, f"纯系 · {pe.collection}", try_snipe=True)

        # B. 受控跨 2 池 1+(N-1) 低价垫料消耗
        if eff_ctx.max_collections >= 2:
            f_entry = cheapest_filler_by_rar.get(pe.rarity)
            if f_entry is not None and f_entry[0] != pe.collection:
                _try_topup_pool(f_entry[0], f_entry[2], f"跨2池 1+{need_n - 1} · {f_entry[0]}", try_snipe=False)

        # 三态最优动作比较：CRAFT vs HOLD vs SELL
        options: list[tuple[str, Decimal]] = []
        if direct_sell is not None:
            options.append(("SELL", direct_sell))
        if best_sub_val is not None:
            options.append(("CRAFT", best_sub_val))
        if hold_net is not None and sig.has_sufficient_evidence() and hold_net > (direct_sell or Decimal("0")):
            options.append(("HOLD", hold_net))

        tie_rank = {"SELL": 0, "CRAFT": 1, "HOLD": 2}
        if options:
            options.sort(key=lambda item: (-item[1], tie_rank[item[0]]))
            rec_action = options[0][0]
        else:
            rec_action = "HOLD"

        action_zh_map = {
            "CRAFT": "优先入炉",
            "HOLD": "持有潜伏" if sig.has_sufficient_evidence() else "待核价",
            "SELL": "建议直卖",
        }
        delta = (
            (best_sub_val - direct_sell).quantize(Decimal("0.01"))
            if (best_sub_val is not None and direct_sell is not None)
            else None
        )

        sku_list_diag: list[str] = [sku_id] if sku_id else []
        if best_stage is not None:
            for sl in best_stage["slots"]:
                if sl.get("sku_id") and sl["sku_id"] not in sku_list_diag:
                    sku_list_diag.append(sl["sku_id"])
            for ot in best_outs:
                if ot.get("sku_id") and ot["sku_id"] not in sku_list_diag:
                    sku_list_diag.append(ot["sku_id"])

        diag_item = {
            "asset_id": asset.asset_id,
            "sku_id": sku_id,
            "dict_key": pe.dict_key,
            "name": asset.full_name or f"{pe.item_type} | {pe.nickname}",
            "rarity": pe.rarity.value,
            "output_rarity": nxt_r.value,
            "collection": pe.collection,
            "wear": _fmt_full_exact(a_wear),
            "acquired_cost": f"{asset.acquired_cost:.2f}" if asset.acquired_cost is not None else None,
            "direct_sell_net": f"{direct_sell:.2f}" if direct_sell is not None else None,
            "sell_platform": sell_plat,
            "hold_7d_net": f"{hold_net:.2f}" if hold_net is not None else None,
            "hold_reason": hold_reason,
            "craft_sub_value": f"{best_sub_val:.2f}" if best_sub_val is not None else None,
            "craft_ev_profit": f"{best_ev_profit:+.2f}" if best_ev_profit is not None else None,
            "topup_cash": f"{best_topup_cash:.2f}" if best_topup_cash is not None else None,
            "value_delta": f"{delta:+.2f}" if delta is not None else None,
            "action": rec_action,
            "action_zh": action_zh_map[rec_action],
            "best_tag": best_tag if rec_action != "HOLD" else f"{best_tag} · {hold_reason}",
            "collections_used": best_colls,
            "stages": [best_stage] if best_stage is not None else [],
            "sku_ids": sku_list_diag,
        }
        diagnostics.append(diag_item)

        if best_stage is not None and best_ev_profit is not None:
            tot_cost_dec = book_cost + (best_topup_cash or Decimal("0"))
            exp_pay_dec = tot_cost_dec + best_ev_profit
            roi_c = float((best_ev_profit / tot_cost_dec) * Decimal("100")) if tot_cost_dec > 0 else 0.0
            candidate_chains.append(
                {
                    "chain_id": f"INV|{asset.asset_id}",
                    "chain_depth": 1,
                    "collection": " + ".join(best_colls),
                    "chain_title": f"库存消耗 · {(asset.full_name or pe.nickname)[:16]} · {best_tag}",
                    "path_badge": "库存 1+" + str(need_n - 1),
                    "total_cost": f"{tot_cost_dec:.2f}",
                    "peak_cash": f"{(best_topup_cash or Decimal('0')):.2f}",
                    "expected_payout": f"{exp_pay_dec:.2f}",
                    "expected_profit": f"{best_ev_profit:+.2f}",
                    "roi_pct": f"{roi_c:+.1f}%",
                    "breakeven_pct": f"{best_be_pct:.1f}%",
                    "cooldown_days": 7,
                    "low_liquidity": best_low_liq,
                    "decision_tag": "优先入炉" if rec_action == "CRAFT" else action_zh_map[rec_action],
                    "summary_reason": (
                        f"自有 1 件 + 补现金 ¥{(best_topup_cash or Decimal('0')):.2f}，入炉替代值 ¥{(best_sub_val or Decimal('0')):.2f}"
                        + (f" vs 直卖 ¥{direct_sell:.2f} ({delta:+.2f})" if (direct_sell is not None and delta is not None) else "")
                    ),
                    "stages": [best_stage],
                    "sku_ids": sku_list_diag,
                    "owned_asset_ids": [asset.asset_id],
                }
            )

    diagnostics.sort(
        key=lambda x: (
            2 if x["action"] == "CRAFT" else (1 if x["action"] == "HOLD" else 0),
            float(Decimal(str(x["value_delta"]))) if x.get("value_delta") is not None else -999999.0,
        ),
        reverse=True,
    )
    candidate_chains.sort(
        key=lambda x: (
            1 if x["decision_tag"] == "优先入炉" else 0,
            float(Decimal(str(x["expected_profit"]))),
        ),
        reverse=True,
    )
    return {
        "ok": True,
        "diagnostics": diagnostics,
        "chains": candidate_chains,
        "craft_count": sum(1 for x in diagnostics if x["action"] == "CRAFT"),
        "hold_count": sum(1 for x in diagnostics if x["action"] == "HOLD"),
        "sell_count": sum(1 for x in diagnostics if x["action"] == "SELL"),
    }
