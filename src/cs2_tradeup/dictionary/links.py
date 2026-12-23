"""单款各平台商品链接生成器（严格遵循《重构数据层》第五节模板与编码约定）。"""

from __future__ import annotations

from typing import Optional
from urllib.parse import quote

from cs2_tradeup.domain import MarketSku, Platform


def build_single_platform_link(sku: MarketSku, platform: Platform) -> Optional[str]:
    """根据当前单款的有效平台商品号生成直达链接；无有效编号时返回 None，绝不跨平台借号。"""
    goods_id = sku.valid_platform_id(platform)
    if goods_id is None:
        return None

    if platform == Platform.CSQAQ:
        return f"https://csqaq.com/goods/{goods_id}"
    if platform == Platform.BUFF:
        return f"https://buff.163.com/goods/{goods_id}?from=market#tab=selling"
    if platform == Platform.UU:
        return f"https://www.youpin898.com/market/goods-list?templateId={goods_id}"
    if platform == Platform.C5:
        if not sku.market_hash_name:
            return None
        encoded_hash = quote(sku.market_hash_name, safe="")
        return f"https://www.c5game.com/csgo/{goods_id}/{encoded_hash}/sell"
    if platform == Platform.ECO:
        return f"https://www.ecosteam.cn/goods/730-{goods_id}-1-laypagesale-0-1.html"
    return None


def build_platform_links(sku: MarketSku) -> dict[Platform, str]:
    """返回该单款所有具备有效商品号的平台链接字典。"""
    links: dict[Platform, str] = {}
    for platform in Platform:
        url = build_single_platform_link(sku, platform)
        if url is not None:
            links[platform] = url
    return links
