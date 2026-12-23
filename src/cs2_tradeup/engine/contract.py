"""十合一与五合一配方校验、跨来源概率合并与产物磨损/单款解析核心引擎（无需行情即可独立完成）。"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from typing import Optional

from cs2_tradeup.dictionary.loader import DataDictionary, OutcomeCandidateSpec
from cs2_tradeup.domain import (
    NO_TRADEUP_POOL_SOURCES,
    Category,
    Exterior,
    FloatPolicy,
    InventoryAsset,
    MarketSku,
    PaintEntry,
    Rarity,
    is_exterior_reachable,
)
from cs2_tradeup.engine.inspect_proto import hex_to_float32_decimal
from cs2_tradeup.engine.wear import (
    ReplacementBoundaryHint,
    analyze_single_item_boundary_crossings,
    classify_exterior_decimal,
    compute_normalized_wear_decimal,
    compute_output_wear_decimal,
    to_exact_decimal,
)


@dataclass(frozen=True)
class MaterialSlot:
    """配方中的一件投入材料规格（可来自实际库存单件，也可来自离线手工/搜索构造）。"""

    dict_key: str  # 如 "FN57|普通|坠落危险"
    wear: Optional[Decimal | float | str] = None
    wear_hex: Optional[str] = None
    wear_interval: Optional[tuple[Decimal | float | str, Decimal | float | str]] = None
    asset: Optional[InventoryAsset] = None
    unit_cost: Optional[Decimal] = None
    is_owned: bool = False
    custom_collection_override: Optional[str] = None  # 仅用于纯抽象算例测试时覆盖

    def resolved_wear_decimal(self) -> Optional[Decimal]:
        if self.wear_hex:
            return hex_to_float32_decimal(self.wear_hex)
        if self.wear is not None:
            return to_exact_decimal(self.wear)
        if self.asset is not None:
            if self.asset.paint_wear_hex:
                return hex_to_float32_decimal(self.asset.paint_wear_hex)
            if self.asset.paint_wear is not None:
                return to_exact_decimal(self.asset.paint_wear)
        return None


@dataclass(frozen=True)
class SourceContribution:
    """用户故事 #6：单个来源对某一产物的概率贡献拆解。"""

    collection: str
    input_count: int
    total_inputs: int
    source_weight: Fraction  # input_count / total_inputs
    pool_size: int  # 该来源符合类别条件的产物池种数
    contribution: Fraction  # source_weight / pool_size

    @property
    def source_weight_pct(self) -> Decimal:
        return (Decimal(self.source_weight.numerator) * Decimal(100)) / Decimal(
            self.source_weight.denominator
        )

    @property
    def contribution_pct(self) -> Decimal:
        return (Decimal(self.contribution.numerator) * Decimal(100)) / Decimal(
            self.contribution.denominator
        )


@dataclass(frozen=True)
class EvaluatedOutcome:
    """合并后的单个可能产物结果（含跨来源概率明细、磨损与对应的单款 SKU）。"""

    spec: OutcomeCandidateSpec
    probability: Fraction
    source_contributions: tuple[SourceContribution, ...]
    predicted_wear: Optional[Decimal]  # 原版刀或缺失精确输入磨损时为 None
    wear_range_estimate: Optional[tuple[Decimal, Decimal]]  # 输入仅为区间/缺磨损时的估计范围
    exterior: Optional[Exterior]
    target_min_float: Optional[Decimal]
    target_max_float: Optional[Decimal]
    sku: Optional[MarketSku]
    boundary_hints: tuple[ReplacementBoundaryHint, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def probability_pct(self) -> Decimal:
        return (Decimal(self.probability.numerator) * Decimal(100)) / Decimal(
            self.probability.denominator
        )

    @property
    def display_name(self) -> str:
        if self.sku is not None:
            return self.sku.full_name
        if self.spec.is_vanilla:
            if self.spec.category == Category.STATTRAK:
                base = self.spec.item_type.replace("（★）", "")
                return f"{base}（★ StatTrak™）"
            return self.spec.item_type
        ext_txt = f" ({self.exterior.value})" if self.exterior else " (外观待定)"
        cat_txt = (
            ""
            if self.spec.category == Category.NORMAL
            else f"（{self.spec.category.value}）"
        )
        return f"{self.spec.item_type}{cat_txt} | {self.spec.nickname}{ext_txt}"


@dataclass(frozen=True)
class EvaluatedInputDetail:
    """逐件投入材料的归一化磨损复算依据。"""

    slot_index: int
    dict_key: str
    collection: str
    rarity: Rarity
    category: Category
    min_float: Decimal
    max_float: Decimal
    input_wear: Optional[Decimal]
    normalized_wear: Optional[Decimal]
    asset_id: Optional[str] = None
    is_owned: bool = False
    unit_cost: Optional[Decimal] = None
    float_mismatch_warning: Optional[str] = None


@dataclass(frozen=True)
class ContractEvaluation:
    """整批配方的离线独立计算完整结果。"""

    valid: bool
    contract_type: Optional[str]  # "10-in-1" | "5-in-1" | None
    input_rarity: Optional[Rarity]
    output_rarity: Optional[Rarity]
    output_category: Optional[Category]
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    pending_verify: bool = False
    precise_wear_available: bool = False
    average_normalized_wear: Optional[Decimal] = None
    normalized_wear_interval: Optional[tuple[Decimal, Decimal]] = None
    input_details: tuple[EvaluatedInputDetail, ...] = ()
    outcomes: tuple[EvaluatedOutcome, ...] = ()
    total_probability: Fraction = Fraction(0, 1)


def evaluate_tradeup_contract(
    materials: list[MaterialSlot],
    dictionary: DataDictionary,
    float_policy: FloatPolicy = FloatPolicy.CANONICAL_NORMAL,
) -> ContractEvaluation:
    """执行十合一或五合一整批校验、跨来源概率合并、磨损分档与单件替换敏感度计算。"""
    if not materials:
        return ContractEvaluation(
            valid=False,
            contract_type=None,
            input_rarity=None,
            output_rarity=None,
            output_category=None,
            errors=("未提供任何投入材料",),
        )

    errors: list[str] = []
    warnings: list[str] = []
    pending_verify = False

    # 1. 逐件识别涂装字典条目与资产重复检查
    seen_assets: set[tuple[str, str, str, str]] = set()
    resolved_entries: list[PaintEntry] = []
    for idx, slot in enumerate(materials, start=1):
        if slot.asset is not None:
            akey = (
                slot.asset.source,
                slot.asset.account_id,
                slot.asset.context_id,
                slot.asset.asset_id,
            )
            if akey in seen_assets:
                errors.append(
                    f"第 {idx} 件材料重复使用了同一库存实物资产编号 {slot.asset.asset_id}"
                )
            seen_assets.add(akey)
            if not slot.asset.source_verified or slot.asset.tradable is None or slot.asset.missing_in_latest:
                pending_verify = True
                warnings.append(f"第 {idx} 件库存资产 ({slot.asset.asset_id}) 状态或来源待核")

        if slot.dict_key.endswith("|"):
            errors.append(f"第 {idx} 件材料（{slot.dict_key}）为无涂装原版刀，不能参与汰换")
            continue

        pe = dictionary.get_paint_entry(slot.dict_key)
        if pe is None:
            pending_verify = True
            errors.append(f"第 {idx} 件材料（{slot.dict_key}）在有涂装静态字典表中缺失，资料待核")
            continue
        resolved_entries.append(pe)

    if errors:
        return ContractEvaluation(
            valid=False,
            contract_type=None,
            input_rarity=None,
            output_rarity=None,
            output_category=None,
            errors=tuple(errors),
            warnings=tuple(warnings),
            pending_verify=pending_verify,
        )

    # 2. 校验品质一致性与十合一 / 五合一件数规则
    rarities = {pe.rarity for pe in resolved_entries}
    if len(rarities) > 1:
        r_names = "、".join(sorted(r.value for r in rarities))
        return ContractEvaluation(
            valid=False,
            contract_type=None,
            input_rarity=None,
            output_rarity=None,
            output_category=None,
            errors=(f"投入材料品质不一致（混有：{r_names}），必须全部同品质",),
        )

    input_rarity = next(iter(rarities))
    n_total = len(resolved_entries)

    if input_rarity in (Rarity.CONTRABAND, Rarity.EXTRAORDINARY):
        return ContractEvaluation(
            valid=False,
            contract_type=None,
            input_rarity=input_rarity,
            output_rarity=None,
            output_category=None,
            errors=(f"品质「{input_rarity.value}」不能作为汰换投入材料",),
        )

    if input_rarity == Rarity.COVERT:
        contract_type = "5-in-1"
        if n_total != 5:
            if n_total == 10:
                errors.append("隐秘品质饰品不能进入十合一，必须采用 5 件隐秘进行五合一")
            else:
                errors.append(f"五合一必须恰好投入 5 件隐秘材料，当前为 {n_total} 件")
    else:
        contract_type = "10-in-1"
        if n_total != 10:
            errors.append(
                f"十合一（{input_rarity.value}）必须恰好投入 10 件同品质材料，当前为 {n_total} 件"
            )

    # 3. 校验类别规则（禁止暗金与其他类别混用；五合一拒收纪念品；普通+纪念品十合一产普通）
    categories = {pe.category for pe in resolved_entries}
    output_category: Optional[Category] = None
    if Category.STATTRAK in categories and len(categories) > 1:
        errors.append("禁止 StatTrak™（暗金）与普通或纪念品类别混用")
    elif contract_type == "5-in-1" and Category.SOUVENIR in categories:
        errors.append("五合一不接收纪念品类别材料")
    else:
        output_category = (
            Category.STATTRAK if categories == {Category.STATTRAK} else Category.NORMAL
        )

    if errors or output_category is None:
        return ContractEvaluation(
            valid=False,
            contract_type=contract_type,
            input_rarity=input_rarity,
            output_rarity=None,
            output_category=output_category,
            errors=tuple(errors),
            warnings=tuple(warnings),
            pending_verify=pending_verify,
        )

    # 4. 构建各来源产物池并校验每个来源是否都有合法产物
    source_counts: Counter[str] = Counter()
    for slot, pe in zip(materials, resolved_entries):
        coll = slot.custom_collection_override or pe.collection
        source_counts[coll] += 1

    pools_by_source: dict[str, list[OutcomeCandidateSpec]] = {}
    for coll in sorted(source_counts.keys()):
        if not coll or coll not in dictionary.known_collections:
            pending_verify = True
            errors.append(f"来源「{coll or '<缺失>'}」资料缺失，标记待核")
            continue
        if coll in NO_TRADEUP_POOL_SOURCES:
            errors.append(f"来源「{coll}」显式无合格汰换产物池，拒绝配方")
            continue
        specs, pool_warns = dictionary.get_next_tier_outcomes(
            collection=coll,
            input_rarity=input_rarity,
            output_category=output_category,
        )
        warnings.extend(pool_warns)
        if not specs:
            if contract_type == "5-in-1" and output_category == Category.STATTRAK:
                normal_specs, _ = dictionary.get_next_tier_outcomes(
                    collection=coll,
                    input_rarity=Rarity.COVERT,
                    output_category=Category.NORMAL,
                )
                if normal_specs:
                    errors.append(
                        f"全暗金五合一遇到只有手套（无暗金刀具）的来源「{coll}」，拒绝配方"
                    )
                else:
                    errors.append(f"来源「{coll}」没有非凡（★）产物池，拒绝配方")
            else:
                errors.append(f"来源「{coll}」确无对应高一级品质合法产物，拒绝配方")
            continue
        pools_by_source[coll] = specs

    if errors:
        return ContractEvaluation(
            valid=False,
            contract_type=contract_type,
            input_rarity=input_rarity,
            output_rarity=None,
            output_category=output_category,
            errors=tuple(errors),
            warnings=tuple(dict.fromkeys(warnings)),
            pending_verify=pending_verify,
        )

    # 5. 逐件计算归一化磨损（精确值或区间）
    input_details: list[EvaluatedInputDetail] = []
    all_wears_exact = True
    slot_labels: list[str] = []
    slot_wears: list[Decimal] = []
    slot_bounds: list[tuple[Decimal, Decimal]] = []
    slot_norms: list[Decimal] = []
    norm_min_sum = Decimal("0")
    norm_max_sum = Decimal("0")

    for idx, (slot, pe) in enumerate(zip(materials, resolved_entries), start=1):
        coll = slot.custom_collection_override or pe.collection
        eff_lo_f, eff_hi_f = pe.effective_float_range(float_policy)
        lo_dec = to_exact_decimal(eff_lo_f)
        hi_dec = to_exact_decimal(eff_hi_f)

        mismatch_warn: Optional[str] = None
        if pe.float_mismatch_with_normal:
            mismatch_warn = (
                f"第 {idx} 件（{pe.dict_key}，CSV 第 {pe.csv_line} 行）原始区间 "
                f"[{pe.raw_min_str}, {pe.raw_max_str}] 与同涂装普通款 "
                f"[{pe.canonical_min_float:g}, {pe.canonical_max_float:g}] 不一致（当前策略：{float_policy.value}，待核）"
            )
            warnings.append(mismatch_warn)

        w_dec = slot.resolved_wear_decimal()
        norm_dec: Optional[Decimal] = None
        if w_dec is not None:
            if w_dec < lo_dec - Decimal("0.000001") or w_dec > hi_dec + Decimal("0.000001"):
                warnings.append(
                    f"第 {idx} 件输入磨损 {w_dec} 超出整款区间 [{lo_dec}, {hi_dec}]，归一化已按 [0, 1] 截断并待核"
                )
            norm_dec = compute_normalized_wear_decimal(w_dec, lo_dec, hi_dec)
            slot_labels.append(pe.dict_key)
            slot_wears.append(w_dec)
            slot_bounds.append((lo_dec, hi_dec))
            slot_norms.append(norm_dec)
            norm_min_sum += norm_dec
            norm_max_sum += norm_dec
        else:
            all_wears_exact = False
            if slot.wear_interval is not None:
                iv_lo = compute_normalized_wear_decimal(
                    to_exact_decimal(slot.wear_interval[0]), lo_dec, hi_dec
                )
                iv_hi = compute_normalized_wear_decimal(
                    to_exact_decimal(slot.wear_interval[1]), lo_dec, hi_dec
                )
                norm_min_sum += min(iv_lo, iv_hi)
                norm_max_sum += max(iv_lo, iv_hi)
            else:
                norm_min_sum += Decimal("0")
                norm_max_sum += Decimal("1")

        input_details.append(
            EvaluatedInputDetail(
                slot_index=idx,
                dict_key=pe.dict_key,
                collection=coll,
                rarity=pe.rarity,
                category=pe.category,
                min_float=lo_dec,
                max_float=hi_dec,
                input_wear=w_dec,
                normalized_wear=norm_dec,
                asset_id=slot.asset.asset_id if slot.asset else None,
                is_owned=slot.is_owned or (slot.asset is not None),
                unit_cost=slot.unit_cost
                if slot.unit_cost is not None
                else (slot.asset.acquired_cost if slot.asset else None),
                float_mismatch_warning=mismatch_warn,
            )
        )

    avg_norm: Optional[Decimal] = None
    norm_interval = (norm_min_sum / Decimal(n_total), norm_max_sum / Decimal(n_total))
    if all_wears_exact:
        avg_norm = sum(slot_norms, Decimal("0")) / Decimal(n_total)
    else:
        warnings.append("部分投入材料缺少精确磨损，仅输出可能产物概率与磨损估计区间")

    # 6. 合并跨来源概率并为每种产物计算磨损、分档、单款 SKU 与单件替换临界值
    spec_by_key: dict[str, OutcomeCandidateSpec] = {}
    contribs_by_key: dict[str, list[SourceContribution]] = defaultdict(list)

    for coll, k_count in sorted(source_counts.items()):
        specs = pools_by_source[coll]
        pool_sz = len(specs)
        src_weight = Fraction(k_count, n_total)
        per_item = src_weight / pool_sz
        for sp in specs:
            spec_by_key[sp.dict_key] = sp
            contribs_by_key[sp.dict_key].append(
                SourceContribution(
                    collection=coll,
                    input_count=k_count,
                    total_inputs=n_total,
                    source_weight=src_weight,
                    pool_size=pool_sz,
                    contribution=per_item,
                )
            )

    evaluated_outcomes: list[EvaluatedOutcome] = []
    total_prob = Fraction(0, 1)

    for dk, sp in spec_by_key.items():
        contribs = tuple(
            sorted(
                contribs_by_key[dk],
                key=lambda c: (-c.contribution, c.collection),
            )
        )
        prob = sum((c.contribution for c in contribs), Fraction(0, 1))
        total_prob += prob
        out_warns: list[str] = []

        if sp.is_vanilla:
            sku = dictionary.lookup_sku(sp.dict_key, None)
            evaluated_outcomes.append(
                EvaluatedOutcome(
                    spec=sp,
                    probability=prob,
                    source_contributions=contribs,
                    predicted_wear=None,
                    wear_range_estimate=None,
                    exterior=None,
                    target_min_float=None,
                    target_max_float=None,
                    sku=sku,
                )
            )
            continue

        assert sp.paint_entry is not None
        t_pe = sp.paint_entry
        t_lo_f, t_hi_f = t_pe.effective_float_range(float_policy)
        t_lo = to_exact_decimal(t_lo_f)
        t_hi = to_exact_decimal(t_hi_f)
        if t_pe.float_mismatch_with_normal:
            msg = (
                f"产物（{t_pe.dict_key}，CSV 第 {t_pe.csv_line} 行）原始区间 "
                f"[{t_pe.raw_min_str}, {t_pe.raw_max_str}] 与同涂装普通款 "
                f"[{t_pe.canonical_min_float:g}, {t_pe.canonical_max_float:g}] 不一致（待核）"
            )
            out_warns.append(msg)
            warnings.append(msg)

        est_lo = compute_output_wear_decimal(norm_interval[0], t_lo, t_hi)
        est_hi = compute_output_wear_decimal(norm_interval[1], t_lo, t_hi)

        if avg_norm is not None:
            pred_wear = compute_output_wear_decimal(avg_norm, t_lo, t_hi)
            ext = classify_exterior_decimal(pred_wear)
            if not is_exterior_reachable(float(t_lo), float(t_hi), ext):
                out_warns.append(
                    f"预测外观「{ext.value}」与整款区间 [{t_lo}, {t_hi}] 边界重合或不可达，待核"
                )
            sku = dictionary.lookup_sku(sp.dict_key, ext)
            hints = tuple(
                analyze_single_item_boundary_crossings(
                    slot_labels=slot_labels,
                    slot_wears=slot_wears,
                    slot_bounds=slot_bounds,
                    slot_norms=slot_norms,
                    target_min=t_lo,
                    target_max=t_hi,
                    current_output_wear=pred_wear,
                )
            )
        else:
            pred_wear = None
            lo_ext = classify_exterior_decimal(est_lo)
            hi_ext = classify_exterior_decimal(est_hi)
            ext = lo_ext if lo_ext == hi_ext else None
            sku = dictionary.lookup_sku(sp.dict_key, ext) if ext is not None else None
            hints = ()

        evaluated_outcomes.append(
            EvaluatedOutcome(
                spec=sp,
                probability=prob,
                source_contributions=contribs,
                predicted_wear=pred_wear,
                wear_range_estimate=(est_lo, est_hi),
                exterior=ext,
                target_min_float=t_lo,
                target_max_float=t_hi,
                sku=sku,
                boundary_hints=hints,
                warnings=tuple(out_warns),
            )
        )

    # 按概率降序、字典键升序稳定排列
    evaluated_outcomes.sort(key=lambda o: (-o.probability, o.spec.dict_key))
    sample_out_rarity = evaluated_outcomes[0].spec.rarity if evaluated_outcomes else None

    return ContractEvaluation(
        valid=True,
        contract_type=contract_type,
        input_rarity=input_rarity,
        output_rarity=sample_out_rarity,
        output_category=output_category,
        errors=(),
        warnings=tuple(dict.fromkeys(warnings)),
        pending_verify=pending_verify,
        precise_wear_available=all_wears_exact,
        average_normalized_wear=avg_norm,
        normalized_wear_interval=norm_interval,
        input_details=tuple(input_details),
        outcomes=tuple(evaluated_outcomes),
        total_probability=total_prob,
    )
