"""五张原始 UTF-8-BOM CSV 只读加载器、SHA-256 版本指纹与三层索引（单种 / 单款 / 单件映射）。"""

from __future__ import annotations

import csv
import hashlib
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from cs2_tradeup.domain import (
     NEXT_RARITY,
    NO_TRADEUP_POOL_SOURCES,
    NON_STANDARD_SOURCES,
    Category,
    Exterior,
    FloatPolicy,
    MarketSku,
    PaintEntry,
    Platform,
    Rarity,
    StarMappingEntry,
    VanillaEntry,
)

DEFAULT_DICT_DIR = (
    Path(__file__).resolve().parents[3] / "CS2-Forge-接手资料" / "数据字典"
)

CSV_FILENAMES: dict[str, str] = {
    "painted": "有涂装静态字典表.csv",
    "vanilla": "无涂装静态字典表.csv",
    "star_map": "★所属收藏品映射表.csv",
    "primary_key": "各平台主键字典表.csv",
    "collection_detail": "收藏品细表.csv",
}

_EXTERIOR_SUFFIX_RE = re.compile(
    r"[（(](崭新出厂|略有磨损|久经沙场|破损不堪|战痕累累)[)）]\s*$"
)
_EN_EXTERIOR_SUFFIX_RE = re.compile(
    r"\s*\((Factory New|Minimal Wear|Field-Tested|Well-Worn|Battle-Scarred)\)\s*$"
)


def extract_english_species_name(market_hash_name: str) -> str:
    """从 market_hash_name 剥离 ★、类别前缀和英文外观后缀，提取英文单种基准名。

    例如 'StatTrak™ Five-SeveN | Kami (Factory New)' -> 'Five-SeveN | Kami'，
    用于对齐冬季攻势武器箱 FN57「神祗」与「神祇」等异写涂装。
    """
    s = market_hash_name.strip()
    if s.startswith("★ "):
        s = s[2:].strip()
    if s.startswith("StatTrak™ "):
        s = s[len("StatTrak™ ") :].strip()
    elif s.startswith("Souvenir "):
        s = s[len("Souvenir ") :].strip()
    s = _EN_EXTERIOR_SUFFIX_RE.sub("", s).strip()
    return s


def normalize_cn_full_name(name: str) -> str:
    """归一化全角竖线、空格和外观括号，兼容『SG 553｜狩猎印花（久经沙场）』与主键表格式。"""
    s = name.strip().replace("｜", " | ")
    s = re.sub(r"\s*\|\s*", " | ", s)
    s = _EXTERIOR_SUFFIX_RE.sub(lambda m: f" ({m.group(1)})", s)
    s = re.sub(r"\s+", " ", s)
    return s


@dataclass(frozen=True)
class OutcomeCandidateSpec:
    """高一级产物池中的一种候选产物规格（单种+目标类别层，磨损确定后再落到具体单款 SKU）。"""

    dict_key: str  # 如 "M4A1 消音版|普通|紧迫危机" 或原版刀 "蝴蝶刀（★）|普通|"
    item_type: str
    category: Category
    nickname: str
    rarity: Rarity
    is_vanilla: bool
    paint_entry: Optional[PaintEntry] = None
    vanilla_entry: Optional[VanillaEntry] = None


@dataclass(frozen=True)
class CollectionDetailRow:
    """收藏品细表原始行。"""

    csv_line: int
    row_code: str
    english_name: str
    consumer: str
    industrial: str
    mil_spec: str
    restricted: str
    classified: str
    covert: str
    extraordinary: str


class DataDictionary:
    """五张字典表的内存只读索引视图。"""

    def __init__(
        self,
        dict_dir: Path,
        file_hashes: dict[str, str],
        fingerprint: str,
        painted_by_key: dict[str, PaintEntry],
        vanilla_by_type: dict[str, VanillaEntry],
        star_mappings: list[StarMappingEntry],
        skus_by_id: dict[str, MarketSku],
        collection_details: list[CollectionDetailRow],
    ) -> None:
        self.dict_dir = dict_dir
        self.file_hashes = file_hashes
        self.fingerprint = fingerprint
        self.painted_by_key = painted_by_key
        self.vanilla_by_type = vanilla_by_type
        self.star_mappings = star_mappings
        self.skus_by_id = skus_by_id
        self.collection_details = collection_details

        # 多维检索索引
        self.skus_by_full_name: dict[str, MarketSku] = {}
        self.skus_by_norm_name: dict[str, MarketSku] = {}
        self.skus_by_hash_name: dict[str, MarketSku] = {}
        self.skus_by_dict_key: dict[str, list[MarketSku]] = defaultdict(list)
        self.skus_by_platform_id: dict[tuple[Platform, str], MarketSku] = {}

        for sku in self.skus_by_id.values():
            self.skus_by_full_name[sku.full_name] = sku
            self.skus_by_norm_name[normalize_cn_full_name(sku.full_name)] = sku
            if sku.market_hash_name:
                self.skus_by_hash_name[sku.market_hash_name] = sku
            self.skus_by_dict_key[sku.dict_key].append(sku)
            for plat in Platform:
                pid = sku.valid_platform_id(plat)
                if pid is not None:
                    self.skus_by_platform_id[(plat, pid)] = sku

        # 按 (所属收藏品, 品质, 类别) 索引非 ★ 涂装饰品
        self._collection_tier_painted: dict[
            tuple[str, Rarity, Category], list[PaintEntry]
        ] = defaultdict(list)
        self.known_collections: set[str] = set()
        for entry in self.painted_by_key.values():
            if entry.collection:
                self.known_collections.add(entry.collection)
                self._collection_tier_painted[
                    (entry.collection, entry.rarity, entry.category)
                ].append(entry)

        # 按武器箱索引 ★ 映射表，以及按刀/手套反向索引武器箱
        self._star_by_case: dict[str, list[StarMappingEntry]] = defaultdict(list)
        self._cases_by_star_item: dict[tuple[str, str], list[str]] = defaultdict(list)
        for sm in self.star_mappings:
            self.known_collections.add(sm.collection)
            self._star_by_case[sm.collection].append(sm)
            self._cases_by_star_item[(sm.star_type, sm.nickname)].append(sm.collection)

        # 收藏品细表每箱 ★ 数量统计与中英文收藏品双向映射（完整利用第五张静态字典表：收藏品细表.csv）
        self._detail_star_counts_by_en: dict[str, int] = defaultdict(int)
        self._detail_rows_by_en: dict[str, list[CollectionDetailRow]] = defaultdict(list)
        for row in self.collection_details:
            self._detail_rows_by_en[row.english_name].append(row)
            if row.extraordinary:
                self._detail_star_counts_by_en[row.english_name] += 1

        # 通过同单种中文名重合度将《收藏品细表》英文收藏品名与《有涂装表》中文收藏品名自动对齐
        cn_items_by_coll: dict[str, set[str]] = defaultdict(set)
        for pe in self.painted_by_key.values():
            if pe.collection and pe.category == Category.NORMAL:
                cn_items_by_coll[pe.collection].add(
                    normalize_cn_full_name(f"{pe.item_type} | {pe.nickname}")
                )

        self.collection_en_by_cn: dict[str, str] = {}
        self.collection_cn_by_en: dict[str, str] = {}
        for en_coll, drows in self._detail_rows_by_en.items():
            detail_items: set[str] = set()
            for r in drows:
                for cell in (r.consumer, r.industrial, r.mil_spec, r.restricted, r.classified, r.covert):
                    if cell:
                        detail_items.add(normalize_cn_full_name(cell))
            if not detail_items:
                continue
            best_cn = ""
            best_overlap = 0
            for cn_coll, cn_set in cn_items_by_coll.items():
                ov = len(detail_items & cn_set)
                if ov > best_overlap:
                    best_overlap = ov
                    best_cn = cn_coll
            if best_cn and best_overlap >= 2:
                self.collection_en_by_cn[best_cn] = en_coll
                self.collection_cn_by_en[en_coll] = best_cn

    @classmethod
    def load(cls, dict_dir: Optional[Path] = None) -> "DataDictionary":
        """从目录加载全部五张 UTF-8-BOM CSV 并完成交叉索引与版本指纹计算。"""
        target_dir = Path(dict_dir) if dict_dir is not None else DEFAULT_DICT_DIR
        file_hashes: dict[str, str] = {}
        for key, fname in sorted(CSV_FILENAMES.items()):
            fpath = target_dir / fname
            if not fpath.is_file():
                raise FileNotFoundError(f"缺少数据字典文件: {fpath}")
            digest = hashlib.sha256(fpath.read_bytes()).hexdigest()
            file_hashes[fname] = digest

        combined = "\n".join(f"{k}:{v}" for k, v in sorted(file_hashes.items()))
        fingerprint = hashlib.sha256(combined.encode("utf-8")).hexdigest()

        # 1. 先读取各平台主键字典表（15,279 行）
        skus_by_id: dict[str, MarketSku] = {}
        english_by_dict_key: dict[str, str] = {}
        with (target_dir / CSV_FILENAMES["primary_key"]).open(
            "r", encoding="utf-8-sig", newline=""
        ) as f:
            for idx, row in enumerate(csv.DictReader(f), start=2):
                dict_key = row["有涂装字典键"].strip()
                parts = dict_key.split("|")
                if len(parts) != 3:
                    raise ValueError(f"各平台主键字典表第 {idx} 行字典键格式异常: {dict_key}")
                item_type, cat_str, nickname = parts
                category = Category(cat_str)
                is_vanilla = nickname == ""
                exterior: Optional[Exterior] = None
                if not is_vanilla:
                    m = _EXTERIOR_SUFFIX_RE.search(row["完整名称"])
                    if not m:
                        raise ValueError(
                            f"各平台主键字典表第 {idx} 行无法解析外观: {row['完整名称']}"
                        )
                    exterior = Exterior(m.group(1))

                sku_id = f"{dict_key}|{exterior.value if exterior else ''}"
                platform_ids = {
                    Platform.CSQAQ: row["csqaq_goods"].strip(),
                    Platform.BUFF: row["buff_goods"].strip(),
                    Platform.UU: row["uu_goods"].strip(),
                    Platform.C5: row["c5_goods"].strip(),
                    Platform.ECO: row["eco_goods"].strip(),
                }
                mhn = row["market_hash_name"].strip()
                if mhn and dict_key not in english_by_dict_key:
                    english_by_dict_key[dict_key] = extract_english_species_name(mhn)

                skus_by_id[sku_id] = MarketSku(
                    sku_id=sku_id,
                    csv_line=idx,
                    dict_key=dict_key,
                    item_type=item_type,
                    category=category,
                    nickname=nickname,
                    exterior=exterior,
                    is_vanilla=is_vanilla,
                    full_name=row["完整名称"].strip(),
                    market_hash_name=mhn,
                    platform_ids=platform_ids,
                    remark=row["备注"].strip(),
                )

        # 2. 读取有涂装静态字典表（3,379 行），先收集原始行再关联同单种「普通」款真实涂装区间
        raw_painted_rows: list[tuple[int, dict[str, str]]] = []
        normal_range_by_cn: dict[tuple[str, str, str], tuple[float, float]] = {}
        normal_range_by_en: dict[tuple[str, str], tuple[float, float]] = {}

        with (target_dir / CSV_FILENAMES["painted"]).open(
            "r", encoding="utf-8-sig", newline=""
        ) as f:
            for idx, row in enumerate(csv.DictReader(f), start=2):
                raw_painted_rows.append((idx, row))
                if row["类别"].strip() == Category.NORMAL.value:
                    lo = float(row["min_float"].strip())
                    hi = float(row["max_float"].strip())
                    coll = row["所属收藏品"].strip()
                    itype = row["类型"].strip()
                    nick = row["昵称"].strip()
                    normal_range_by_cn[(coll, itype, nick)] = (lo, hi)
                    dk = f"{itype}|{Category.NORMAL.value}|{nick}"
                    en_name = english_by_dict_key.get(dk, "")
                    if en_name:
                        normal_range_by_en[(coll, en_name)] = (lo, hi)

        painted_by_key: dict[str, PaintEntry] = {}
        for idx, row in raw_painted_rows:
            itype = row["类型"].strip()
            cat = Category(row["类别"].strip())
            nick = row["昵称"].strip()
            rar = Rarity(row["品质"].strip())
            min_str = row["min_float"].strip()
            max_str = row["max_float"].strip()
            raw_lo = float(min_str)
            raw_hi = float(max_str)
            coll = row["所属收藏品"].strip()
            dk = f"{itype}|{cat.value}|{nick}"
            en_name = english_by_dict_key.get(dk, "")

            canon_range = normal_range_by_cn.get((coll, itype, nick))
            if canon_range is None and en_name:
                canon_range = normal_range_by_en.get((coll, en_name))
            if canon_range is None:
                canon_lo, canon_hi = raw_lo, raw_hi
                mismatch = False
            else:
                canon_lo, canon_hi = canon_range
                mismatch = (abs(canon_lo - raw_lo) > 1e-12) or (
                    abs(canon_hi - raw_hi) > 1e-12
                )

            ext_ids = {
                Exterior.FACTORY_NEW: row["崭新出厂"].strip(),
                Exterior.MINIMAL_WEAR: row["略有磨损"].strip(),
                Exterior.FIELD_TESTED: row["久经沙场"].strip(),
                Exterior.WELL_WORN: row["破损不堪"].strip(),
                Exterior.BATTLE_SCARRED: row["战痕累累"].strip(),
            }
            painted_by_key[dk] = PaintEntry(
                csv_line=idx,
                item_type=itype,
                category=cat,
                nickname=nick,
                rarity=rar,
                raw_min_float=raw_lo,
                raw_max_float=raw_hi,
                raw_min_str=min_str,
                raw_max_str=max_str,
                exterior_csqaq_ids=ext_ids,
                collection=coll,
                canonical_min_float=canon_lo,
                canonical_max_float=canon_hi,
                float_mismatch_with_normal=mismatch,
                english_species_name=en_name,
            )

        # 3. 读取无涂装静态字典表（20 行）
        vanilla_by_type: dict[str, VanillaEntry] = {}
        with (target_dir / CSV_FILENAMES["vanilla"]).open(
            "r", encoding="utf-8-sig", newline=""
        ) as f:
            for idx, row in enumerate(csv.DictReader(f), start=2):
                ktype = row["类型"].strip()
                vanilla_by_type[ktype] = VanillaEntry(
                    csv_line=idx,
                    knife_type=ktype,
                    rarity=Rarity(row["品质"].strip()),
                    csqaq_normal=row["csqaq_goods_普通"].strip(),
                    csqaq_stattrak=row["csqaq_goods_ST"].strip(),
                )

        # 4. 读取 ★所属收藏品映射表（1,583 行）
        star_mappings: list[StarMappingEntry] = []
        with (target_dir / CSV_FILENAMES["star_map"]).open(
            "r", encoding="utf-8-sig", newline=""
        ) as f:
            for idx, row in enumerate(csv.DictReader(f), start=2):
                star_mappings.append(
                    StarMappingEntry(
                        csv_line=idx,
                        star_type=row["类型"].strip(),
                        nickname=row["昵称"].strip(),
                        collection=row["所属收藏品"].strip(),
                        is_vanilla=(row["是否原版"].strip() == "是"),
                    )
                )

        # 5. 读取收藏品细表（1,837 行）
        collection_details: list[CollectionDetailRow] = []
        with (target_dir / CSV_FILENAMES["collection_detail"]).open(
            "r", encoding="utf-8-sig", newline=""
        ) as f:
            for idx, row in enumerate(csv.DictReader(f), start=2):
                collection_details.append(
                    CollectionDetailRow(
                        csv_line=idx,
                        row_code=row["#"].strip(),
                        english_name=row["收藏品英文名"].strip(),
                        consumer=row["消费"].strip(),
                        industrial=row["工业"].strip(),
                        mil_spec=row["军规"].strip(),
                        restricted=row["受限"].strip(),
                        classified=row["保密"].strip(),
                        covert=row["隐秘"].strip(),
                        extraordinary=row["非凡"].strip(),
                    )
                )

        return cls(
            dict_dir=target_dir,
            file_hashes=file_hashes,
            fingerprint=fingerprint,
            painted_by_key=painted_by_key,
            vanilla_by_type=vanilla_by_type,
            star_mappings=star_mappings,
            skus_by_id=skus_by_id,
            collection_details=collection_details,
        )

    # ------------------------------------------------------------------
    # 查询方法（覆盖用户故事 #1、#2 与汰换产物池构建）
    # ------------------------------------------------------------------

    def lookup_sku_by_full_name(self, full_name: str) -> Optional[MarketSku]:
        """从完整名称查找单款（兼容全角竖线与全角外观括号）。"""
        sku = self.skus_by_full_name.get(full_name.strip())
        if sku is not None:
            return sku
        return self.skus_by_norm_name.get(normalize_cn_full_name(full_name))

    def lookup_sku_by_platform_id(
        self, platform: Platform, goods_id: str
    ) -> Optional[MarketSku]:
        """按指定平台的有效商品号反查单款。"""
        return self.skus_by_platform_id.get((platform, str(goods_id).strip()))

    def lookup_sku(
        self, dict_key: str, exterior: Optional[Exterior] = None
    ) -> Optional[MarketSku]:
        """按 (有涂装字典键, 外观) 精确取单款 SKU。原版刀 exterior 传 None。"""
        sku_id = f"{dict_key}|{exterior.value if exterior else ''}"
        return self.skus_by_id.get(sku_id)

    def get_paint_entry(self, dict_key: str) -> Optional[PaintEntry]:
        return self.painted_by_key.get(dict_key)

    def get_vanilla_entry_for_star_type(self, star_type: str) -> Optional[VanillaEntry]:
        clean = star_type.replace("（★）", "").strip()
        return self.vanilla_by_type.get(clean)

    def get_cases_for_star_item(
        self, star_type_or_knife: str, nickname: str = ""
    ) -> list[str]:
        """用户故事 #2：查询一把刀具或一副手套归属的所有武器箱（兼容输入是否带（★）及原版刀）。"""
        stype = star_type_or_knife.strip()
        if not stype.endswith("（★）"):
            stype = f"{stype}（★）"
        clean_knife = stype.replace("（★）", "")
        nick = nickname.strip() or clean_knife
        return sorted(self._cases_by_star_item.get((stype, nick), []))

    def get_collections_for_sku(self, sku: MarketSku) -> list[str]:
        """返回单款归属的收藏品/武器箱列表（普通武器 1 个，★ 刀/手套可能归属多个箱子）。"""
        if sku.is_vanilla:
            return self.get_cases_for_star_item(sku.item_type, "")
        pe = self.painted_by_key.get(sku.dict_key)
        if pe is None:
            return []
        if pe.collection:
            return [pe.collection]
        return self.get_cases_for_star_item(pe.item_type, pe.nickname)

    def get_next_tier_outcomes(
        self,
        collection: str,
        input_rarity: Rarity,
        output_category: Category,
    ) -> tuple[list[OutcomeCandidateSpec], list[str]]:
        """根据来源收藏品、投入品质与产出类别，构建合法高一级产物池及风险提示。

        严格遵循：
        - 限定物品、猎杀者（违禁绝版）等特殊来源禁止推导产物池；
        - 消费级~保密 10 合 1 查当前收藏品紧邻高一级武器池（不跨档、不借池）；
        - 隐秘 5 合 1 查 ★ 映射表非凡池（普通出刀+手套+原版刀；全暗金只出暗金刀+暗金原版刀，手套无暗金不入池）；
        - 猎杀者武器箱附带「★映射表 25 种 vs 收藏品细表 13 种，清单待核」警告。
        """
        warnings: list[str] = []
        coll = collection.strip()
        if not coll or coll not in self.known_collections:
            return [], [f"未知或缺失的来源收藏品: {coll or '<空>'}"]

        if coll in NO_TRADEUP_POOL_SOURCES:
            return [], [f"来源「{coll}」显式不可参与汰换，禁止按同名字段推造产物池"]

        if input_rarity not in NEXT_RARITY:
            return [], [f"品质「{input_rarity.value}」为终点或违禁，无高一级产物池"]

        target_rarity = NEXT_RARITY[input_rarity]
        if output_category == Category.SOUVENIR:
            return [], ["汰换产物不存在纪念品类别"]

        # 情形 A：十合一（消费级 → 工业级 → 军规级 → 受限 → 保密 → 隐秘）
        if input_rarity != Rarity.COVERT:
            entries = self._collection_tier_painted.get(
                (coll, target_rarity, output_category), []
            )
            specs = [
                OutcomeCandidateSpec(
                    dict_key=e.dict_key,
                    item_type=e.item_type,
                    category=e.category,
                    nickname=e.nickname,
                    rarity=e.rarity,
                    is_vanilla=False,
                    paint_entry=e,
                )
                for e in sorted(entries, key=lambda x: (x.item_type, x.nickname))
            ]
            if not specs and coll in NON_STANDARD_SOURCES:
                warnings.append(f"非 91 标准来源「{coll}」不存在高一级（{target_rarity.value}）产物池")
            return specs, warnings

        # 情形 B：五合一（隐秘 → 非凡 ★ 刀/手套）
        star_rows = self._star_by_case.get(coll, [])
        if not star_rows:
            return [], [f"来源「{coll}」不存在非凡（★）产物池"]

        if coll == "猎杀者武器箱":
            warnings.append(
                "猎杀者武器箱在 ★ 所属收藏品映射表有 25 种、在收藏品细表列 13 种；当前按 ★ 映射表 25 种建池，清单待核"
            )

        specs: list[OutcomeCandidateSpec] = []
        for sm in sorted(star_rows, key=lambda x: (x.star_type, x.nickname)):
            if sm.is_vanilla:
                ve = self.get_vanilla_entry_for_star_type(sm.star_type)
                if ve is None:
                    continue
                specs.append(
                    OutcomeCandidateSpec(
                        dict_key=ve.dict_key_for(output_category),
                        item_type=ve.star_type,
                        category=output_category,
                        nickname="",
                        rarity=ve.rarity,
                        is_vanilla=True,
                        vanilla_entry=ve,
                    )
                )
            else:
                dk = f"{sm.star_type}|{output_category.value}|{sm.nickname}"
                pe = self.painted_by_key.get(dk)
                if pe is not None:
                    specs.append(
                        OutcomeCandidateSpec(
                            dict_key=pe.dict_key,
                            item_type=pe.item_type,
                            category=pe.category,
                            nickname=pe.nickname,
                            rarity=pe.rarity,
                            is_vanilla=False,
                            paint_entry=pe,
                        )
                    )
        return specs, warnings

    def list_collection_summaries(
        self, category: Category = Category.NORMAL
    ) -> list[dict[str, object]]:
        """综合五张静态表返回全部可汰换收藏品/武器箱的七品质阶梯摘要（供多级汰换树选池与拖拽建树）。"""
        from cs2_tradeup.domain import RARITY_ORDER

        summaries: list[dict[str, object]] = []
        for coll in sorted(self.known_collections):
            if coll in NO_TRADEUP_POOL_SOURCES:
                continue
            tier_counts: dict[str, int] = {}
            active_tiers: list[str] = []
            for rar in RARITY_ORDER:
                if rar == Rarity.EXTRAORDINARY:
                    star_specs, _ = self.get_next_tier_outcomes(coll, Rarity.COVERT, category)
                    cnt = len(star_specs)
                else:
                    cnt = len(self._collection_tier_painted.get((coll, rar, category), []))
                tier_counts[rar.value] = cnt
                if cnt > 0:
                    active_tiers.append(rar.value)
            if len(active_tiers) < 2:
                continue
            summaries.append(
                {
                    "collection": coll,
                    "english_name": self.collection_en_by_cn.get(coll, ""),
                    "active_tiers": active_tiers,
                    "depth": len(active_tiers) - 1,
                    "tier_counts": tier_counts,
                    "has_star_pool": tier_counts.get(Rarity.EXTRAORDINARY.value, 0) > 0,
                }
            )
        summaries.sort(key=lambda s: (-int(s["depth"]), str(s["collection"])))  # type: ignore[arg-type]
        return summaries

    def get_collection_rarity_tree(
        self,
        collection: str,
        category: Category = Category.NORMAL,
    ) -> dict[str, object]:
        """构建单个收藏品从最低品质到最高品质（消费→工业→军规→受限→保密→隐秘→★非凡）的完整静态字典阶梯树。"""
        from cs2_tradeup.domain import RARITY_ORDER

        coll = self.collection_cn_by_en.get(collection.strip(), collection.strip())
        en_name = self.collection_en_by_cn.get(coll, "")
        tiers_out: list[dict[str, object]] = []

        for rar in RARITY_ORDER:
            items: list[dict[str, object]] = []
            if rar != Rarity.EXTRAORDINARY:
                entries = sorted(
                    self._collection_tier_painted.get((coll, rar, category), []),
                    key=lambda e: (e.item_type, e.nickname),
                )
                for pe in entries:
                    skus = sorted(
                        self.skus_by_dict_key.get(pe.dict_key, []),
                        key=lambda s: list(Exterior).index(s.exterior) if s.exterior else 9,
                    )
                    items.append(
                        {
                            "dict_key": pe.dict_key,
                            "item_type": pe.item_type,
                            "nickname": pe.nickname,
                            "display_name": f"{pe.item_type} | {pe.nickname}",
                            "rarity": rar.value,
                            "category": category.value,
                            "collection": coll,
                            "min_float": pe.raw_min_str,
                            "max_float": pe.raw_max_str,
                            "is_vanilla": False,
                            "skus": [
                                {
                                    "sku_id": s.sku_id,
                                    "exterior": s.exterior.value if s.exterior else "",
                                    "full_name": s.full_name,
                                    "csqaq_goods": s.platform_ids[Platform.CSQAQ],
                                    "buff_goods": s.platform_ids[Platform.BUFF],
                                }
                                for s in skus
                            ],
                        }
                    )
            else:
                star_specs, _ = self.get_next_tier_outcomes(coll, Rarity.COVERT, category)
                for sp in star_specs:
                    skus = self.skus_by_dict_key.get(sp.dict_key, [])
                    pe = sp.paint_entry
                    items.append(
                        {
                            "dict_key": sp.dict_key,
                            "item_type": sp.item_type,
                            "nickname": sp.nickname or "原版无涂装",
                            "display_name": (
                                f"{sp.item_type} | {sp.nickname}"
                                if sp.nickname
                                else f"{sp.item_type}（原版）"
                            ),
                            "rarity": rar.value,
                            "category": category.value,
                            "collection": coll,
                            "min_float": pe.raw_min_str if pe else "NULL",
                            "max_float": pe.raw_max_str if pe else "NULL",
                            "is_vanilla": sp.is_vanilla,
                            "skus": [
                                {
                                    "sku_id": s.sku_id,
                                    "exterior": s.exterior.value if s.exterior else "无涂装",
                                    "full_name": s.full_name,
                                    "csqaq_goods": s.platform_ids[Platform.CSQAQ],
                                    "buff_goods": s.platform_ids[Platform.BUFF],
                                }
                                for s in skus
                            ],
                        }
                    )
            if items:
                tiers_out.append(
                    {
                        "rarity": rar.value,
                        "contract_in": 5 if rar == Rarity.COVERT else (0 if rar == Rarity.EXTRAORDINARY else 10),
                        "item_count": len(items),
                        "items": items,
                    }
                )

        return {
            "collection": coll,
            "english_name": en_name,
            "category": category.value,
            "tiers": tiers_out,
        }
