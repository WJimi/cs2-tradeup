"""条件状态表（条件表 1 / 2 / 3 共 15 项）持久化到 filters.json，Web 与终端共享同一份配置。"""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

from cs2_tradeup.domain import Platform, Rarity
from cs2_tradeup.storage.repository import FilterConditionSnapshot

DEFAULT_FILTERS_PATH = Path(__file__).resolve().parents[3] / "filters.json"

DEFAULT_FILTERS: dict[str, Any] = {
    # 条件表 1：今日 / 预算 / 在途(自动算) / 排序 / 拉取
    "budget": "120",
    "sort_by": "expected_net_profit",
    "page_size": 20,
    # 条件表 2：成本 / 倍率 / 保本 / 头号 / ROI（均支持 "下限-上限" 或 "下限" 或 "-上限"，空=不限）
    "cost": "",
    "multiple": "",
    "breakeven": "",
    "head": "",
    "roi": "",
    # 条件表 3：品质 / 类别 / 类型 / 外观 / 收藏品
    "rarity": "",
    "category": "",
    "item_type": "",
    "exterior": "",
    "collection": "",
    # 计价参数（次要，默认 BUFF 2.5%）
    "platform": "BUFF",
    "fee_pct": "2.5",
}


def parse_range(raw: str) -> tuple[Optional[Decimal], Optional[Decimal]]:
    """将 '10-50' / '50' / '-80' 解析为 (下限, 上限)。"""
    s = str(raw or "").strip().replace("~", "-").replace("～", "-")
    if not s or s in ("不限", "—"):
        return None, None
    if "-" in s:
        lo_s, _, hi_s = s.partition("-")
        lo = Decimal(lo_s.strip()) if lo_s.strip() else None
        hi = Decimal(hi_s.strip()) if hi_s.strip() else None
        return lo, hi
    return Decimal(s), None


def load_filters(path: Path = DEFAULT_FILTERS_PATH) -> dict[str, Any]:
    conf = dict(DEFAULT_FILTERS)
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                for k in conf:
                    if k in loaded and loaded[k] is not None:
                        conf[k] = loaded[k]
        except Exception:
            pass
    return conf


def save_filters(conf: dict[str, Any], path: Path = DEFAULT_FILTERS_PATH) -> dict[str, Any]:
    cleaned = {k: conf.get(k, v) for k, v in DEFAULT_FILTERS.items()}
    path.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return cleaned


def filters_to_snapshot(conf: dict[str, Any], created_at: str) -> FilterConditionSnapshot:
    cost_lo, cost_hi = parse_range(str(conf.get("cost") or ""))
    be_lo, _ = parse_range(str(conf.get("breakeven") or ""))
    roi_lo, _ = parse_range(str(conf.get("roi") or ""))
    budget_s = str(conf.get("budget") or "").strip()
    plat_s = str(conf.get("platform") or "BUFF").strip().upper()
    plat = Platform(plat_s) if plat_s in Platform.__members__ else Platform.BUFF
    fee_pct = Decimal(str(conf.get("fee_pct") or "2.5"))

    rar = None
    rar_s = str(conf.get("rarity") or "").strip()
    if rar_s:
        for r in Rarity:
            if r.value == rar_s or rar_s in r.value:
                rar = r
                break

    colls = tuple(
        c.strip() for c in str(conf.get("collection") or "").split("|") if c.strip()
    )
    return FilterConditionSnapshot(
        condition_id=f"cond-{date.today().isoformat()}",
        created_at=created_at,
        pricing_platform=plat,
        seller_fee_rate=fee_pct / Decimal("100"),
        max_total_cost=cost_hi,
        max_cash_topup=Decimal(budget_s) if budget_s else None,
        min_breakeven_prob=be_lo,
        min_roi=(roi_lo / Decimal("100")) if roi_lo is not None else None,
        rarity=rar,
        category=str(conf.get("category") or "").strip() or None,
        target_exterior=str(conf.get("exterior") or "").strip() or None,
        collections=colls,
        sort_by=str(conf.get("sort_by") or "expected_net_profit"),
    )
