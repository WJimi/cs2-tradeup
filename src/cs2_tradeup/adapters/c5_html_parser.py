"""C5GAME 离线商品页 HTML 解析器（严格遵守中国大陆外 IP 限制，零网络绕过）。

基于用户本地保存的 C5GAME 网页快照（含 `class="abrasion-value"` 与
`view/2d?id=<listing_id>` 结构），提取最多前 N 条单件挂单的精确磨损、
挂单 ID 与售价，用于热集挂单深度缓存与人工核对。

收藏操作备注（仅供大陆本地人工/合规环境参考）：
1. 先点击目标行饰品缩略图打开详情弹窗；
2. 再点击 `<i class="iconfont icon-wodeshoucang mr5 f16"></i> 收藏`。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import html as _html
from pathlib import Path
import re
from typing import Optional


@dataclass(frozen=True)
class C5ListingSnapshot:
    listing_id: str
    exact_wear: Decimal
    price_cny: Decimal
    rank: int
    delivery_hint: str = ""
    inspect_2d_url: str = ""


@dataclass(frozen=True)
class C5ParsedPage:
    title: str
    goods_id: Optional[str]
    listings: list[C5ListingSnapshot]
    total_rows_seen: int


_TITLE_RE = re.compile(r"<title>(.*?)</title>", re.S | re.I)
_GOODS_ID_RE = re.compile(r"c5game\.com/csgo/(\d+)/")
_FLOAT_RE = re.compile(r"\b(0\.\d{12,18})\b")
_VIEW_ID_RE = re.compile(r"view/2d\?id=(\d+)")
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_PRICE_NEAR_BUY_RE = re.compile(r"(\d+(?:\s*\.\s*\d+)?)\s*(?:还价\s*)?购买")
_PRICE_YUAN_RE = re.compile(r"[¥￥]\s*(\d+(?:\s*\.\s*\d+)?)")


def _parse_decimal_clean(raw: str) -> Optional[Decimal]:
    cleaned = raw.replace(" ", "").replace(",", "")
    try:
        val = Decimal(cleaned)
        return val if val > 0 else None
    except (InvalidOperation, ValueError):
        return None


def parse_c5_sell_html(html: str, max_listings: int = 10) -> C5ParsedPage:
    """从 C5GAME 离线保存的商品出售页 HTML 中提取精确磨损与价格挂单。"""
    m_title = _TITLE_RE.search(html)
    title = _WS_RE.sub(" ", m_title.group(1)).strip() if m_title else ""

    m_gid = _GOODS_ID_RE.search(html)
    goods_id = m_gid.group(1) if m_gid else None

    parts = html.split('class="abrasion-value"')
    total_rows = max(0, len(parts) - 1)
    listings: list[C5ListingSnapshot] = []

    for idx in range(1, len(parts)):
        chunk = parts[idx]
        m_f = _FLOAT_RE.search(chunk)
        if not m_f:
            continue
        wear = _parse_decimal_clean(m_f.group(1))
        if wear is None:
            continue

        m_id = _VIEW_ID_RE.search(chunk)
        listing_id = m_id.group(1) if m_id else f"c5_row_{idx}"

        plain = _WS_RE.sub(" ", _html.unescape(_TAG_RE.sub(" ", chunk)))
        m_p = _PRICE_YUAN_RE.search(plain) or _PRICE_NEAR_BUY_RE.search(plain)
        price = _parse_decimal_clean(m_p.group(1)) if m_p else None
        if price is None:
            continue

        delivery_hint = "自动发货" if "自动发货" in plain else ("人工发货" if "人工发货" in plain else "")
        inspect_url = f"https://www.c5game.com/view/2d?id={m_id.group(1)}" if m_id else ""

        listings.append(
            C5ListingSnapshot(
                listing_id=listing_id,
                exact_wear=wear,
                price_cny=price,
                rank=len(listings) + 1,
                delivery_hint=delivery_hint,
                inspect_2d_url=inspect_url,
            )
        )
        if len(listings) >= max_listings:
            break

    return C5ParsedPage(
        title=title,
        goods_id=goods_id,
        listings=listings,
        total_rows_seen=total_rows,
    )


def parse_c5_sell_html_file(path: str | Path, max_listings: int = 10) -> C5ParsedPage:
    p = Path(path)
    raw = p.read_text(encoding="utf-8", errors="ignore")
    return parse_c5_sell_html(raw, max_listings=max_listings)
