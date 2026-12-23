"""五张 CSV 静态字典完整性与异常核查器（保留原始值，输出行号与证据）。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from cs2_tradeup.dictionary.loader import CSV_FILENAMES, DataDictionary
from cs2_tradeup.domain import Category, Exterior, Platform, is_exterior_reachable


@dataclass(frozen=True)
class FloatDiscrepancyRecord:
    """同涂装跨类别磨损区间不一致证据行。"""

    collection: str
    item_type: str
    nickname: str
    category: Category
    csv_line: int
    raw_min_str: str
    raw_max_str: str
    normal_csv_line: int
    normal_min_str: str
    normal_max_str: str


@dataclass(frozen=True)
class DictionaryAuditReport:
    """字典全量核查报告。"""

    fingerprint: str
    file_hashes: dict[str, str]
    painted_row_count: int
    vanilla_row_count: int
    star_mapping_row_count: int
    primary_key_row_count: int
    collection_detail_row_count: int
    painted_csqaq_id_count: int
    vanilla_csqaq_id_count: int
    pk_csqaq_id_count: int
    csqaq_alignment_exact: bool
    buff_only_skus: list[tuple[int, str, str]]  # (csv_line, full_name, buff_id)
    uu_zero_skus: list[tuple[int, str, str]]  # (csv_line, full_name, csqaq_id)
    missing_eco_with_csqaq_skus: list[tuple[int, str, str]]
    unreachable_with_csqaq_count: int
    huntsman_star_map_count: int
    huntsman_detail_count: int
    kami_variants: list[tuple[int, str, str]]
    float_discrepancies: list[FloatDiscrepancyRecord]


def audit_dictionary(dd: Optional[DataDictionary] = None) -> DictionaryAuditReport:
    """对已加载字典执行全量交叉审计，供启动校验、单测断言与交付报告使用。"""
    dictionary = dd if dd is not None else DataDictionary.load()

    painted_csqaq: set[str] = set()
    unreachable_with_csqaq = 0
    normal_by_species: dict[tuple[str, str], tuple[int, str, str]] = {}

    for pe in dictionary.painted_by_key.values():
        if pe.category == Category.NORMAL:
            normal_by_species[(pe.collection, pe.species_key)] = (
                pe.csv_line,
                pe.raw_min_str,
                pe.raw_max_str,
            )
        for ext, cid in pe.exterior_csqaq_ids.items():
            if cid:
                painted_csqaq.add(cid)
                if not is_exterior_reachable(pe.raw_min_float, pe.raw_max_float, ext):
                    unreachable_with_csqaq += 1

    vanilla_csqaq: set[str] = set()
    for ve in dictionary.vanilla_by_type.values():
        if ve.csqaq_normal:
            vanilla_csqaq.add(ve.csqaq_normal)
        if ve.csqaq_stattrak:
            vanilla_csqaq.add(ve.csqaq_stattrak)

    pk_csqaq: set[str] = set()
    buff_only: list[tuple[int, str, str]] = []
    uu_zero: list[tuple[int, str, str]] = []
    missing_eco: list[tuple[int, str, str]] = []

    for sku in sorted(dictionary.skus_by_id.values(), key=lambda s: s.csv_line):
        cid = sku.platform_ids[Platform.CSQAQ]
        if cid:
            pk_csqaq.add(cid)
        if sku.is_buff_only:
            buff_only.append(
                (sku.csv_line, sku.full_name, sku.platform_ids[Platform.BUFF])
            )
        if sku.platform_ids[Platform.UU] == "0":
            uu_zero.append((sku.csv_line, sku.full_name, cid))
        if cid and not sku.platform_ids[Platform.ECO]:
            missing_eco.append((sku.csv_line, sku.full_name, cid))

    huntsman_star_count = sum(
        1 for sm in dictionary.star_mappings if sm.collection == "猎杀者武器箱"
    )
    huntsman_detail_count = sum(
        1
        for row in dictionary.collection_details
        if row.english_name == "Huntsman Weapon Case" and row.extraordinary
    )

    kami_variants = [
        (pe.csv_line, pe.dict_key, pe.english_species_name)
        for pe in sorted(dictionary.painted_by_key.values(), key=lambda x: x.csv_line)
        if pe.collection == "冬季攻势武器箱" and pe.english_species_name == "Five-SeveN | Kami"
    ]

    discrepancies: list[FloatDiscrepancyRecord] = []
    for pe in sorted(dictionary.painted_by_key.values(), key=lambda x: x.csv_line):
        if pe.float_mismatch_with_normal:
            norm_info = normal_by_species.get(
                (pe.collection, pe.species_key), (0, str(pe.canonical_min_float), str(pe.canonical_max_float))
            )
            discrepancies.append(
                FloatDiscrepancyRecord(
                    collection=pe.collection or "（★跨箱非凡）",
                    item_type=pe.item_type,
                    nickname=pe.nickname,
                    category=pe.category,
                    csv_line=pe.csv_line,
                    raw_min_str=pe.raw_min_str,
                    raw_max_str=pe.raw_max_str,
                    normal_csv_line=norm_info[0],
                    normal_min_str=norm_info[1],
                    normal_max_str=norm_info[2],
                )
            )

    return DictionaryAuditReport(
        fingerprint=dictionary.fingerprint,
        file_hashes=dictionary.file_hashes,
        painted_row_count=len(dictionary.painted_by_key),
        vanilla_row_count=len(dictionary.vanilla_by_type),
        star_mapping_row_count=len(dictionary.star_mappings),
        primary_key_row_count=len(dictionary.skus_by_id),
        collection_detail_row_count=len(dictionary.collection_details),
        painted_csqaq_id_count=len(painted_csqaq),
        vanilla_csqaq_id_count=len(vanilla_csqaq),
        pk_csqaq_id_count=len(pk_csqaq),
        csqaq_alignment_exact=((painted_csqaq | vanilla_csqaq) == pk_csqaq),
        buff_only_skus=buff_only,
        uu_zero_skus=uu_zero,
        missing_eco_with_csqaq_skus=missing_eco,
        unreachable_with_csqaq_count=unreachable_with_csqaq,
        huntsman_star_map_count=huntsman_star_count,
        huntsman_detail_count=huntsman_detail_count,
        kami_variants=kami_variants,
        float_discrepancies=discrepancies,
    )
