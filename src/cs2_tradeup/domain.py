"""核心不可变领域模型、品质/外观枚举与分档规则定义。"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Optional


class Rarity(str, Enum):
    """CS2 饰品品质（消费级 → 非凡，违禁不参与汰换）。"""

    CONSUMER = "消费级"
    INDUSTRIAL = "工业级"
    MIL_SPEC = "军规级"
    RESTRICTED = "受限"
    CLASSIFIED = "保密"
    COVERT = "隐秘"
    EXTRAORDINARY = "非凡"
    CONTRABAND = "违禁"


RARITY_ORDER: tuple[Rarity, ...] = (
    Rarity.CONSUMER,
    Rarity.INDUSTRIAL,
    Rarity.MIL_SPEC,
    Rarity.RESTRICTED,
    Rarity.CLASSIFIED,
    Rarity.COVERT,
    Rarity.EXTRAORDINARY,
)

NEXT_RARITY: dict[Rarity, Rarity] = {
    Rarity.CONSUMER: Rarity.INDUSTRIAL,
    Rarity.INDUSTRIAL: Rarity.MIL_SPEC,
    Rarity.MIL_SPEC: Rarity.RESTRICTED,
    Rarity.RESTRICTED: Rarity.CLASSIFIED,
    Rarity.CLASSIFIED: Rarity.COVERT,
    Rarity.COVERT: Rarity.EXTRAORDINARY,
}


class Category(str, Enum):
    """饰品类别。"""

    NORMAL = "普通"
    STATTRAK = "StatTrak™"
    SOUVENIR = "纪念品"


class Exterior(str, Enum):
    """五档外观及半开区间分界（未提前四舍五入）。"""

    FACTORY_NEW = "崭新出厂"
    MINIMAL_WEAR = "略有磨损"
    FIELD_TESTED = "久经沙场"
    WELL_WORN = "破损不堪"
    BATTLE_SCARRED = "战痕累累"


# 外观半开区间：(外观, 下界含, 上界不含；战痕累累包含 1.0)
EXTERIOR_BOUNDS: tuple[tuple[Exterior, float, float], ...] = (
    (Exterior.FACTORY_NEW, 0.0, 0.07),
    (Exterior.MINIMAL_WEAR, 0.07, 0.15),
    (Exterior.FIELD_TESTED, 0.15, 0.38),
    (Exterior.WELL_WORN, 0.38, 0.45),
    (Exterior.BATTLE_SCARRED, 0.45, 1.0),
)

EXTERIOR_THRESHOLDS: tuple[float, ...] = (0.07, 0.15, 0.38, 0.45)


def classify_exterior(wear_value: float) -> Exterior:
    """按未提前四舍五入的磨损值分档。恰好 0.07 属略有磨损。"""
    if wear_value < 0.0 or wear_value > 1.0 + 1e-12:
        raise ValueError(f"磨损值超出 [0, 1] 范围: {wear_value}")
    if wear_value < 0.07:
        return Exterior.FACTORY_NEW
    if wear_value < 0.15:
        return Exterior.MINIMAL_WEAR
    if wear_value < 0.38:
        return Exterior.FIELD_TESTED
    if wear_value < 0.45:
        return Exterior.WELL_WORN
    return Exterior.BATTLE_SCARRED


def is_exterior_reachable(min_float: float, max_float: float, exterior: Exterior) -> bool:
    """判断整款磨损区间 [min_float, max_float] 与指定外观档是否有有效交集。

    注意：如 P250 | 伦琴射线 整款区间为 [0, 0.07]，上界恰好 0.07 时，
    [0, 0.07) 为崭新出厂，字典中仅有崭新出厂号而无略有磨损号；采用严格区间交集判定，
    并对整款零宽退化点（min_float == max_float）用 classify_exterior 兜底。
    """
    if min_float == max_float:
        return classify_exterior(min_float) == exterior
    for ext, lo, hi in EXTERIOR_BOUNDS:
        if ext == exterior:
            if ext == Exterior.BATTLE_SCARRED:
                return max(min_float, lo) <= min(max_float, hi) and max_float > lo
            return max(min_float, lo) < min(max_float, hi)
    return False


class FloatPolicy(str, Enum):
    """跨类别磨损区间不一致时的取值策略。"""

    CANONICAL_NORMAL = "canonical_normal"  # 优先对照同单种「普通」款真实涂装区间并打待核标记
    RAW_ROW = "raw_row"  # 严格采用当前类别行 CSV 原始 min_float/max_float


class Platform(str, Enum):
    """支持寻址与报价的平台。"""

    CSQAQ = "CSQAQ"
    BUFF = "BUFF"
    UU = "UU"
    C5 = "C5"
    ECO = "ECO"


# 5 个不在 91 收藏品列表中的特殊来源
NON_STANDARD_SOURCES: frozenset[str] = frozenset(
    {
        "限定物品",
        "X 射线",
        "黑站收藏品",
        "武库通行证",
        "猎杀者（违禁绝版）",
    }
)

# 显式禁止通过同名「所属收藏品」构建汰换池的来源（如武库通行证限定物品）
NO_TRADEUP_POOL_SOURCES: frozenset[str] = frozenset(
    {
        "限定物品",
        "猎杀者（违禁绝版）",
    }
)


@dataclass(frozen=True)
class PaintEntry:
    """有涂装静态字典行（按 类型|类别|昵称 唯一）。"""

    csv_line: int
    item_type: str
    category: Category
    nickname: str
    rarity: Rarity
    raw_min_float: float
    raw_max_float: float
    raw_min_str: str
    raw_max_str: str
    exterior_csqaq_ids: dict[Exterior, str]
    collection: str  # ★ 非凡物品在有涂装表中此列为空字符串，通过 ★ 映射表归属多个箱子
    canonical_min_float: float
    canonical_max_float: float
    float_mismatch_with_normal: bool = False
    english_species_name: str = ""

    @property
    def dict_key(self) -> str:
        return f"{self.item_type}|{self.category.value}|{self.nickname}"

    @property
    def species_key(self) -> str:
        """单种标识（优先合并冬季攻势 FN57 神祗/神祇 等同英文涂装异写）。"""
        if self.english_species_name:
            return f"{self.collection}::{self.english_species_name}"
        return f"{self.collection}::{self.item_type}|{self.nickname}"

    @property
    def is_glove(self) -> bool:
        return "手套" in self.item_type or "裹手" in self.item_type

    @property
    def is_star(self) -> bool:
        return "★" in self.item_type or self.rarity == Rarity.EXTRAORDINARY

    def effective_float_range(self, policy: FloatPolicy = FloatPolicy.CANONICAL_NORMAL) -> tuple[float, float]:
        if policy == FloatPolicy.CANONICAL_NORMAL:
            return (self.canonical_min_float, self.canonical_max_float)
        return (self.raw_min_float, self.raw_max_float)


@dataclass(frozen=True)
class VanillaEntry:
    """无涂装原版刀静态字典行（共 20 种原版刀型）。"""

    csv_line: int
    knife_type: str  # 如 "蝴蝶刀"（不含 ★）
    rarity: Rarity
    csqaq_normal: str
    csqaq_stattrak: str

    @property
    def star_type(self) -> str:
        return f"{self.knife_type}（★）"

    def dict_key_for(self, category: Category) -> str:
        return f"{self.star_type}|{category.value}|"


@dataclass(frozen=True)
class StarMappingEntry:
    """★所属收藏品映射表行（刀/手套 ↔ 武器箱多对多）。"""

    csv_line: int
    star_type: str  # 如 "M9 刺刀（★）"
    nickname: str
    collection: str
    is_vanilla: bool


@dataclass(frozen=True)
class MarketSku:
    """单款：各平台主键字典表中的一款可定位/可报价商品（共 15,279 款）。"""

    sku_id: str  # 唯一内部单款编号: "{有涂装字典键}|{外观或空}"
    csv_line: int
    dict_key: str
    item_type: str
    category: Category
    nickname: str
    exterior: Optional[Exterior]  # 原版刀为 None
    is_vanilla: bool
    full_name: str
    market_hash_name: str
    platform_ids: dict[Platform, str]  # 仅保留原始字符串（含空串与 "0"）
    remark: str

    def valid_platform_id(self, platform: Platform) -> Optional[str]:
        """获取已确认有效的平台商品号（过滤空值、横线；UU 的 '0' 标记无效不合并）。"""
        raw = self.platform_ids.get(platform, "").strip()
        if not raw or raw == "-":
            return None
        if platform == Platform.UU and raw == "0":
            return None
        return raw

    @property
    def is_buff_only(self) -> bool:
        """是否属于仅有 BUFF 号、无 CSQAQ 及其他平台号的 27 款特殊单款。"""
        return (
            self.valid_platform_id(Platform.BUFF) is not None
            and self.valid_platform_id(Platform.CSQAQ) is None
            and self.valid_platform_id(Platform.UU) is None
            and self.valid_platform_id(Platform.C5) is None
            and self.valid_platform_id(Platform.ECO) is None
        )


@dataclass(frozen=True)
class InventoryAsset:
    """单件：某次库存快照观察到的一件实际资产。"""

    snapshot_id: str
    observed_at: str
    source: str  # 如 "steam" / "synthetic"
    account_id: str
    context_id: str  # 如 "730_2"
    asset_id: str  # 资产编号字符串
    sku_id: Optional[str] = None
    full_name: str = ""
    dict_key: Optional[str] = None
    paint_seed: Optional[int] = None
    paint_wear: Optional[float] = None
    paint_wear_hex: Optional[str] = None
    tradable: Optional[bool] = True  # None 表示无法核实状态 -> 待核
    tradable_after: Optional[str] = None  # ISO 解锁时间（处于 7 天冷却期时提供）
    acquired_cost: Optional[Decimal] = None  # 已持有单件成本
    source_verified: bool = True  # False 表示来源资料待核
    missing_in_latest: bool = False  # 跨快照暂时未见 -> 标记待核而非直接推断卖出


@dataclass(frozen=True)
class PriceQuote:
    """单款在某一平台特定采集时点的行情快照。"""

    sku_id: str
    platform: Platform
    quoted_at: str
    lowest_ask: Optional[Decimal]  # 最低在售价（当 on_sale_count == 0 时必须为 None）
    highest_bid: Optional[Decimal] = None
    on_sale_count: Optional[int] = None
    buy_order_count: Optional[int] = None
    recent_turnover: Optional[int] = None  # 近期/日成交量（辅助识别慢成交变现风险）
    currency: str = "CNY"
    quote_status: str = "ok"  # "ok" | "zero_on_sale" | "expired" | "api_error" | "missing"
    data_source: str = "synthetic"
    extra_note: str = ""
