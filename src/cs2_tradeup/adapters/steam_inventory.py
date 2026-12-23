"""公开 SteamID64 / 链接 CS2 库存实时查询与底价估值适配器。

设计原则：
- 仅使用 Steam 官方公开接口（steamcommunity.com/inventory/{steamid64}/730/2），绝不绕过隐私设置或反爬验证；
- 支持输入：SteamID64、steamcommunity.com/profiles/...、steamcommunity.com/id/...、含 partner= 的交易链接；
- 自动对齐本地 5 张静态字典并按 BUFF / 悠悠有品实时底价估值；
- 私有库存 / 限流 / 网络失败均如实返回错误原因。
"""

from __future__ import annotations

import json
import re
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from decimal import Decimal
from typing import Any, Optional

from cs2_tradeup.dictionary.loader import DataDictionary
from cs2_tradeup.domain import MarketSku, Platform
from cs2_tradeup.storage.repository import TradeUpRepository

_STEAM64_RE = re.compile(r"\b(7656119\d{10})\b")
_PROFILE_ID_RE = re.compile(r"steamcommunity\.com/id/([A-Za-z0-9_-]+)")
_PARTNER_RE = re.compile(r"[?&]partner=(\d+)")
_STEAMID64_BASE = 76561197960265728

# 10 分钟内存缓存，大幅降低 Steam 官方公开接口 HTTP 429 触发率
_STEAM_INV_CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
_CACHE_TTL_SEC = 600.0


def resolve_steam_id64(raw_input: str) -> tuple[Optional[str], str]:
    """解析用户输入为标准 17 位 SteamID64。"""
    s = str(raw_input or "").strip()
    if not s:
        return None, "请输入 SteamID64、个人资料链接或交易链接"

    m64 = _STEAM64_RE.search(s)
    if m64:
        return m64.group(1), ""

    mp = _PARTNER_RE.search(s)
    if mp:
        try:
            partner_id = int(mp.group(1))
            return str(_STEAMID64_BASE + partner_id), ""
        except ValueError:
            pass

    mv = _PROFILE_ID_RE.search(s)
    vanity = mv.group(1) if mv else (s if re.fullmatch(r"[A-Za-z0-9_-]{3,40}", s) and not s.isdigit() else None)
    if vanity:
        url = f"https://steamcommunity.com/id/{urllib.parse.quote(vanity)}/?xml=1"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; CS2TradeUpForge/1.0)"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                xml_bytes = resp.read()
            root = ET.fromstring(xml_bytes)
            sid_el = root.find("steamID64")
            if sid_el is not None and sid_el.text and _STEAM64_RE.fullmatch(sid_el.text.strip()):
                return sid_el.text.strip(), ""
            return None, f"未在 Steam 公开资料中找到自定义链接：{vanity}"
        except Exception as exc:
            return None, f"解析 Steam 自定义链接失败：{exc}"

    return None, "无法识别输入格式（支持 17 位 SteamID64、profiles/id 链接或带 partner= 的交易链接）"


def lookup_public_steam_inventory(
    raw_input: str,
    dictionary: DataDictionary,
    repo: TradeUpRepository,
    basis: str = "BUFF",
    count: int = 250,
) -> dict[str, Any]:
    """实时查询 Steam 公开 CS2 库存并按 BUFF / 悠悠底价估值（含 10 分钟缓存防 429）。"""
    steamid64, err = resolve_steam_id64(raw_input)
    if not steamid64:
        return {"ok": False, "error": err}

    basis_norm = "UU" if str(basis).upper() == "UU" else "BUFF"
    cache_key = (steamid64, basis_norm)
    cached = _STEAM_INV_CACHE.get(cache_key)
    if cached and (time.time() - cached[0]) < _CACHE_TTL_SEC:
        return {**cached[1], "from_cache": True}

    inv_url = f"https://steamcommunity.com/inventory/{steamid64}/730/2?l=schinese&count={max(1, min(500, int(count)))}"
    try:
        req = urllib.request.Request(
            inv_url,
            headers={
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
                "Accept": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            status = getattr(resp, "status", 200)
            body = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as he:
        if he.code == 403:
            return {
                "ok": False,
                "steamid64": steamid64,
                "error": "该 Steam 库存设置为私密或不对公开接口开放（HTTP 403）；如查本人隐藏保护期库存，请切换到「我的 BUFF 库存」模式。",
            }
        if he.code == 429:
            return {
                "ok": False,
                "steamid64": steamid64,
                "error": "Steam 公开库存接口触发临时限流（HTTP 429），请稍后再试。",
            }
        return {"ok": False, "steamid64": steamid64, "error": f"Steam 接口返回 HTTP {he.code}"}
    except Exception as exc:
        return {"ok": False, "steamid64": steamid64, "error": f"请求 Steam 公开库存失败：{exc}"}

    try:
        data = json.loads(body)
    except Exception:
        return {"ok": False, "steamid64": steamid64, "error": "Steam 返回非 JSON 数据"}

    assets = data.get("assets") or []
    descriptions = data.get("descriptions") or []
    desc_map: dict[tuple[str, str], dict[str, Any]] = {}
    for d in descriptions:
        desc_map[(str(d.get("classid") or ""), str(d.get("instanceid") or "0"))] = d

    basis_plat = Platform.UU if str(basis).upper() == "UU" else Platform.BUFF
    q_table = "price_quotes_uu" if basis_plat == Platform.UU else "price_quotes_buff"

    # 批量读取本地最新底价表
    price_rows = repo.conn.execute(
        f"SELECT sku_id, lowest_ask FROM {q_table} WHERE lowest_ask IS NOT NULL AND lowest_ask != ''"
    ).fetchall()
    price_by_sku: dict[str, Decimal] = {}
    for r in price_rows:
        try:
            v = Decimal(str(r[1]))
            if v > 0:
                price_by_sku[str(r[0])] = v
        except Exception:
            pass

    total_value = Decimal("0")
    tradable_count = 0
    matched_count = 0
    grouped: dict[str, dict[str, Any]] = {}

    for a in assets:
        aid = str(a.get("assetid") or "")
        key = (str(a.get("classid") or ""), str(a.get("instanceid") or "0"))
        desc = desc_map.get(key) or {}
        mhn = str(desc.get("market_hash_name") or "").replace("☆", "★").strip()
        name = str(desc.get("name") or mhn or aid).strip()
        tradable = bool(desc.get("tradable"))
        if tradable:
            tradable_count += 1

        sku: Optional[MarketSku] = dictionary.skus_by_hash_name.get(mhn) if mhn else None
        if sku is None and name:
            sku = dictionary.lookup_sku_by_full_name(name)
        if sku is not None:
            matched_count += 1

        unit_price = price_by_sku.get(sku.sku_id) if sku else None
        if unit_price is None and sku is not None:
            unit_price = repo.get_sku_lowest_market_ask(sku.sku_id)
        if unit_price is not None:
            total_value += unit_price

        pe = dictionary.get_paint_entry(sku.dict_key) if sku else None
        group_k = sku.sku_id if sku else f"RAW::{name}"
        g = grouped.get(group_k)
        if g is None:
            g = {
                "sku_id": sku.sku_id if sku else "",
                "dict_key": sku.dict_key if sku else "",
                "name": sku.full_name if sku else name,
                "rarity": pe.rarity.value if pe else "",
                "collection": pe.collection if pe else "",
                "count": 0,
                "tradable_count": 0,
                "unit_price": f"{unit_price:.2f}" if unit_price is not None else None,
                "subtotal_dec": Decimal("0"),
                "eligible_for_tradeup": bool(pe is not None and pe.collection and pe.rarity.value != "非凡" and tradable),
                "sample_asset_id": aid,
                "icon_url": f"https://community.cloudflare.steamstatic.com/economy/image/{desc['icon_url']}" if desc.get("icon_url") else "",
            }
            grouped[group_k] = g
        g["count"] += 1
        if tradable:
            g["tradable_count"] += 1
        if unit_price is not None:
            g["subtotal_dec"] += unit_price

    items_out = sorted(
        grouped.values(),
        key=lambda x: (-x["subtotal_dec"], -x["count"], x["name"]),
    )
    for it in items_out:
        it["subtotal"] = f"{it.pop('subtotal_dec'):.2f}"

    result = {
        "ok": True,
        "steamid64": steamid64,
        "basis": basis_plat.value,
        "total_items": len(assets),
        "total_unique": len(items_out),
        "tradable_count": tradable_count,
        "locked_or_untradable_count": len(assets) - tradable_count,
        "matched_sku_count": matched_count,
        "total_value": f"{total_value:.2f}",
        "more_items": bool(data.get("more_items")),
        "items": items_out,
    }
    _STEAM_INV_CACHE[cache_key] = (time.time(), result)
    return result
