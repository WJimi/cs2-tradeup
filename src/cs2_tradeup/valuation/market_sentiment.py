"""大盘市场情绪（CSQAQ api-187131779）与单款买卖价差/求购折价退出成本模型。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional
from urllib.error import HTTPError, URLError

from cs2_tradeup.adapters.csqaq import (
    DEFAULT_ENV_PATH,
    CsqaqClient,
    CsqaqClientConfig,
)
from cs2_tradeup.domain import Platform, PriceQuote
from cs2_tradeup.planner.sourcing import DEFAULT_SELLER_FEE_RATES
from cs2_tradeup.storage.repository import TradeUpRepository


@dataclass(frozen=True)
class SubIndexPoint:
    id: int
    name: str
    name_key: str
    market_index: Decimal
    chg_num: Decimal
    chg_rate: Decimal
    updated_at: str


@dataclass(frozen=True)
class MarketSentimentSummary:
    snapshot_id: str
    observed_at: str
    main_index_name: str
    main_index_value: Decimal
    main_chg_rate: Decimal
    sentiment_regime: str  # 过热强多 / 温和偏多 / 震荡中性 / 偏弱回调 / 恐慌下跌
    sentiment_score: Decimal  # 0..100
    sub_indices: tuple[SubIndexPoint, ...]
    raw_source: str = "csqaq_api"


@dataclass(frozen=True)
class SkuExitCostAnalysis:
    """单款买卖价差与求购秒抛折价退出成本模型。"""

    sku_id: str
    platform: Platform
    lowest_ask: Optional[Decimal]
    highest_bid: Optional[Decimal]
    seller_fee_rate: Decimal
    spread_abs: Optional[Decimal]
    spread_pct: Optional[Decimal]
    normal_sell_net: Optional[Decimal]  # 正常挂卖（最低在售价）扣费净回款
    instant_exit_net: Optional[Decimal]  # 直接抛给最高求购单扣费净回款
    instant_exit_discount_pct: Optional[Decimal]  # 求购秒退相对挂卖的额外折价成本 %
    liquidity_grade: str  # 高流动 / 中流动 / 低流动宽价差 / 缺买盘


def classify_sentiment_regime(chg_rate: Decimal) -> tuple[str, Decimal]:
    """根据饰品大盘指数涨跌幅映射市场情绪状态与 0~100 情绪分。"""
    score = Decimal("50") + chg_rate * Decimal("12")
    if score < Decimal("5"):
        score = Decimal("5")
    elif score > Decimal("95"):
        score = Decimal("95")
    score = score.quantize(Decimal("0.1"))

    if chg_rate >= Decimal("1.5"):
        return "过热强多", score
    if chg_rate >= Decimal("0.3"):
        return "温和偏多", score
    if chg_rate > Decimal("-0.3"):
        return "震荡中性", score
    if chg_rate > Decimal("-1.5"):
        return "偏弱回调", score
    return "恐慌下跌", score


# 与武器汰换合同无关的噪音板块关键字（探员/音乐盒/印花/贴纸/挂件/布章/涂鸦等均不可参与汰换）
NON_TRADEUP_INDEX_KEYWORDS: tuple[str, ...] = (
    "探员",
    "租赁",
    "音乐盒",
    "印花",
    "贴纸",
    "挂件",
    "布章",
    "涂鸦",
    "通行证",
    "徽章",
    "纪念包",
    "武器箱",
)


def is_tradeup_relevant_index(name: str) -> bool:
    """仅保留与枪械/隐秘/刀套汰换行情直接相关的指数，剔除探员、印花、挂件等噪音指标。"""
    return not any(kw in name for kw in NON_TRADEUP_INDEX_KEYWORDS)


def parse_csqaq_current_data_payload(
    payload: dict[str, Any],
    observed_at: Optional[str] = None,
) -> MarketSentimentSummary:
    """解析 CSQAQ api-187131779 (`/api/v1/current_data?type=init`) 返回的大盘与汰换相关板块指数。"""
    ts = observed_at or datetime.now(timezone.utc).isoformat()
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    raw_list = data.get("sub_index_data") if isinstance(data.get("sub_index_data"), list) else []

    points: list[SubIndexPoint] = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("name_key") or "指数")
        if not is_tradeup_relevant_index(name):
            continue
        try:
            idx_val = Decimal(str(item.get("market_index") or "0"))
            chg_num = Decimal(str(item.get("chg_num") or "0"))
            chg_rate = Decimal(str(item.get("chg_rate") or "0"))
        except Exception:
            continue
        points.append(
            SubIndexPoint(
                id=int(item.get("id") or 0),
                name=name,
                name_key=str(item.get("name_key") or ""),
                market_index=idx_val,
                chg_num=chg_num,
                chg_rate=chg_rate,
                updated_at=str(item.get("updated_at") or ts),
            )
        )

    # 优先取饰品总指数（id=1 或 name_key=init）
    main = next(
        (p for p in points if p.name_key == "init" or p.id == 1 or "饰品指数" in p.name),
        points[0]
        if points
        else SubIndexPoint(0, "饰品指数", "init", Decimal("0"), Decimal("0"), Decimal("0"), ts),
    )
    regime, score = classify_sentiment_regime(main.chg_rate)
    snap_id = f"sent_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"
    return MarketSentimentSummary(
        snapshot_id=snap_id,
        observed_at=ts,
        main_index_name=main.name,
        main_index_value=main.market_index,
        main_chg_rate=main.chg_rate,
        sentiment_regime=regime,
        sentiment_score=score,
        sub_indices=tuple(points),
    )


def analyze_sku_exit_cost(
    quote: PriceQuote,
    seller_fee_rate: Optional[Decimal] = None,
) -> SkuExitCostAnalysis:
    """计算单款在指定平台的买卖价差与求购秒退折价退出成本。"""
    fee = (
        seller_fee_rate
        if seller_fee_rate is not None
        else DEFAULT_SELLER_FEE_RATES.get(quote.platform, Decimal("0.025"))
    )
    ask = None if (quote.on_sale_count is not None and quote.on_sale_count == 0) else quote.lowest_ask
    bid = quote.highest_bid

    normal_net = (
        (ask * (Decimal("1") - fee)).quantize(Decimal("0.01"))
        if ask is not None and ask > Decimal("0")
        else None
    )
    instant_net = (
        (bid * (Decimal("1") - fee)).quantize(Decimal("0.01"))
        if bid is not None and bid > Decimal("0")
        else None
    )

    spread_abs: Optional[Decimal] = None
    spread_pct: Optional[Decimal] = None
    exit_disc_pct: Optional[Decimal] = None

    if ask is not None and bid is not None and ask > Decimal("0"):
        spread_abs = (ask - bid).quantize(Decimal("0.01"))
        spread_pct = (((ask - bid) / ask) * Decimal("100")).quantize(Decimal("0.01"))
    if normal_net is not None and instant_net is not None and normal_net > Decimal("0"):
        exit_disc_pct = (((normal_net - instant_net) / normal_net) * Decimal("100")).quantize(
            Decimal("0.01")
        )

    turnover = quote.recent_turnover or 0
    if bid is None or ask is None:
        grade = "缺买盘"
    elif spread_pct is not None and spread_pct <= Decimal("5.00") and turnover >= 20:
        grade = "高流动"
    elif spread_pct is not None and spread_pct <= Decimal("12.00"):
        grade = "中流动"
    else:
        grade = "低流动宽价差"

    return SkuExitCostAnalysis(
        sku_id=quote.sku_id,
        platform=quote.platform,
        lowest_ask=ask,
        highest_bid=bid,
        seller_fee_rate=fee,
        spread_abs=spread_abs,
        spread_pct=spread_pct,
        normal_sell_net=normal_net,
        instant_exit_net=instant_net,
        instant_exit_discount_pct=exit_disc_pct,
        liquidity_grade=grade,
    )


def fetch_and_store_market_sentiment(
    repo: TradeUpRepository,
    env_path: Path = DEFAULT_ENV_PATH,
) -> dict[str, Any]:
    """实盘拉取 CSQAQ api-187131779 大盘情绪数据并落库。"""
    cfg = CsqaqClientConfig.from_env(offline_mode=False, env_path=env_path)
    if not cfg.api_token:
        return {"ok": False, "error": f"未配置 CSQAQ_API_TOKEN ({env_path})"}

    client = CsqaqClient(cfg)
    try:
        client.bind_local_ip()
        raw = client.fetch_current_market_data()
    except (URLError, HTTPError, OSError) as exc:
        return {"ok": False, "error": f"请求 CSQAQ 大盘情绪接口失败：{exc}"}

    summary = parse_csqaq_current_data_payload(raw)
    sub_list = [
        {
            "id": p.id,
            "name": p.name,
            "name_key": p.name_key,
            "market_index": str(p.market_index),
            "chg_num": str(p.chg_num),
            "chg_rate": str(p.chg_rate),
            "updated_at": p.updated_at,
        }
        for p in summary.sub_indices
    ]
    repo.save_market_sentiment(
        {
            "snapshot_id": summary.snapshot_id,
            "observed_at": summary.observed_at,
            "main_index_name": summary.main_index_name,
            "main_index_value": str(summary.main_index_value),
            "main_chg_rate": str(summary.main_chg_rate),
            "sentiment_regime": summary.sentiment_regime,
            "sentiment_score": str(summary.sentiment_score),
            "sub_indices_json": json.dumps(sub_list, ensure_ascii=False),
            "raw_source": summary.raw_source,
        }
    )
    return {
        "ok": True,
        "snapshot_id": summary.snapshot_id,
        "observed_at": summary.observed_at,
        "main_index_name": summary.main_index_name,
        "main_index_value": str(summary.main_index_value),
        "main_chg_rate": str(summary.main_chg_rate),
        "sentiment_regime": summary.sentiment_regime,
        "sentiment_score": str(summary.sentiment_score),
        "sub_indices": sub_list,
    }
