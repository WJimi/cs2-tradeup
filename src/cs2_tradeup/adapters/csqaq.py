"""CSQAQ 开放接口客户端与响应解析适配器（对齐 https://docs.csqaq.com/llms.txt）。

支持：
- 从环境变量或项目根目录 `.env` 读取 `CSQAQ_API_TOKEN`（绝不硬编码密钥）；
- 自动绑定本机白名单 IP（POST /api/v1/sys/bind_local_ip）；
- 令牌桶 1 次/秒限流 + 429 指数退避；
- 批量获取饰品出售价格数据（POST /api/v1/goods/get_price_by_market_hash_name）；
- 严格遵循零在售留空与 27 款仅 BUFF 号单款跨平台隔离规则。
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from cs2_tradeup.dictionary.loader import DataDictionary
from cs2_tradeup.domain import MarketSku, Platform, PriceQuote
from cs2_tradeup.storage.repository import TradeUpRepository

CSQAQ_BASE_URL = "https://api.csqaq.com/api/v1"
DEFAULT_ENV_PATH = Path(__file__).resolve().parents[3] / ".env"

CSQAQ_ENDPOINTS: dict[str, tuple[str, str]] = {
    "bind_local_ip": ("POST", f"{CSQAQ_BASE_URL}/sys/bind_local_ip"),  # api-342090738
    "current_data": ("GET", f"{CSQAQ_BASE_URL}/current_data?type=init"),  # api-187131779
    "single_good_detail": ("GET", f"{CSQAQ_BASE_URL}/info/good"),  # api-187131780
    "batch_sell_prices": ("POST", f"{CSQAQ_BASE_URL}/goods/getPriceByMarketHashName"),  # api-283470032 (camelCase!)
    "page_list": ("POST", f"{CSQAQ_BASE_URL}/info/get_page_list"),  # api-187131775 (500/page)
    "rank_list": ("POST", f"{CSQAQ_BASE_URL}/info/get_rank_list"),  # api-187131776 (500/page with BUFF+UU ask/bid)
    "good_chart": ("POST", f"{CSQAQ_BASE_URL}/info/chart"),  # api-187131781
    "enterprise_all_prices": ("POST", f"{CSQAQ_BASE_URL}/goods/get_all_goods_info"),  # api-327138094
}

_PLATFORM_FIELD_MAP: tuple[tuple[Platform, tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]], ...] = (
    (
        Platform.BUFF,
        ("buff_sell_price", "buffSellPrice"),
        ("buff_buy_price", "buffBuyPrice"),
        ("buff_sell_num", "buffSellNum"),
        ("buff_buy_num", "buffBuyNum"),
    ),
    (
        Platform.UU,
        ("yyyp_sell_price", "yyypSellPrice"),
        ("yyyp_buy_price", "yyypBuyPrice"),
        ("yyyp_sell_num", "yyypSellNum"),
        ("yyyp_buy_num", "yyypBuyNum"),
    ),
    (
        Platform.C5,
        ("c5_sell_price", "c5SellPrice"),
        ("c5_buy_price", "c5BuyPrice"),
        ("c5_sell_num", "c5SellNum"),
        ("c5_buy_num", "c5BuyNum"),
    ),
    (
        Platform.ECO,
        ("eco_sell_price", "ecoSellPrice"),
        ("eco_buy_price", "ecoBuyPrice"),
        ("eco_sell_num", "ecoSellNum"),
        ("eco_buy_num", "ecoBuyNum"),
    ),
)


@dataclass(frozen=True)
class CsqaqClientConfig:
    """CSQAQ 客户端配置（ApiToken 请求头 + 单 IP 1 次/秒限流）。"""

    api_token: str = ""
    min_interval_seconds: float = 1.05
    offline_mode: bool = True

    @classmethod
    def from_env(cls, offline_mode: bool = True, env_path: Path = DEFAULT_ENV_PATH) -> "CsqaqClientConfig":
        token = os.environ.get("CSQAQ_API_TOKEN", "").strip()
        if not token and env_path.is_file():
            for raw in env_path.read_text(encoding="utf-8").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                if k.strip() == "CSQAQ_API_TOKEN":
                    token = v.strip().strip('"').strip("'")
                    break
        return cls(
            api_token=token,
            min_interval_seconds=1.05,
            offline_mode=offline_mode,
        )


def _opt_decimal(val: Any) -> Optional[Decimal]:
    if val is None or val == "":
        return None
    d = Decimal(str(val))
    return d if d > Decimal("0") else None


def _opt_int(val: Any) -> Optional[int]:
    if val is None or val == "":
        return None
    return int(val)


def _first_present(d: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return None


def parse_csqaq_good_info_dict(
    goods_info: dict[str, Any],
    dictionary: DataDictionary,
    quoted_at: str,
) -> list[PriceQuote]:
    """将 CSQAQ 单件/批量/排行榜返回记录（兼容 snake_case 与 camelCase）转换为多平台标准化 `PriceQuote`。"""
    sku: Optional[MarketSku] = None
    good_id = goods_info.get("id") or goods_info.get("good_id") or goods_info.get("goodId")
    if good_id is not None:
        sku = dictionary.lookup_sku_by_platform_id(Platform.CSQAQ, str(good_id))
    mhn_raw = goods_info.get("market_hash_name") or goods_info.get("marketHashName")
    if sku is None and mhn_raw:
        mhn = str(mhn_raw).replace("☆", "★")
        sku = dictionary.skus_by_hash_name.get(mhn)
    if sku is None and goods_info.get("name"):
        sku = dictionary.lookup_sku_by_full_name(str(goods_info["name"]))
    if sku is None or sku.is_buff_only:
        return []

    turnover = _opt_int(
        goods_info.get("turnover_number")
        or goods_info.get("turnoverNumber")
        or goods_info.get("statistic")
    )
    quotes: list[PriceQuote] = []

    for platform, sell_p_keys, buy_p_keys, sell_n_keys, buy_n_keys in _PLATFORM_FIELD_MAP:
        if sku.valid_platform_id(platform) is None:
            continue
        has_any = any(
            k in goods_info
            for k in (*sell_p_keys, *buy_p_keys, *sell_n_keys)
        )
        if not has_any:
            continue

        on_sale = _opt_int(_first_present(goods_info, sell_n_keys))
        buy_num = _opt_int(_first_present(goods_info, buy_n_keys))
        ask = _opt_decimal(_first_present(goods_info, sell_p_keys))
        bid = _opt_decimal(_first_present(goods_info, buy_p_keys))

        if on_sale == 0:
            ask = None
            status = "zero_on_sale"
        elif ask is None:
            status = "missing"
        else:
            status = "ok"

        quotes.append(
            PriceQuote(
                sku_id=sku.sku_id,
                platform=platform,
                quoted_at=quoted_at,
                lowest_ask=ask,
                highest_bid=bid,
                on_sale_count=on_sale,
                buy_order_count=buy_num,
                recent_turnover=turnover,
                currency="CNY",
                quote_status=status,
                data_source="csqaq_api",
            )
        )

    return quotes


class CsqaqClient:
    """个人 ApiToken 限流客户端（自动白名单 IP + 批量查价 + 429 退避）。"""

    def __init__(self, config: CsqaqClientConfig) -> None:
        self.config = config
        self._last_req_ts: float = 0.0

    def _wait_rate_limit(self) -> None:
        elapsed = time.monotonic() - self._last_req_ts
        gap = self.config.min_interval_seconds - elapsed
        if gap > 0:
            time.sleep(gap)
        self._last_req_ts = time.monotonic()

    def _post_json(self, url: str, body: dict[str, Any], retries: int = 2) -> dict[str, Any]:
        if not self.config.api_token:
            raise ValueError("缺少 CSQAQ_API_TOKEN")
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {
            "ApiToken": self.config.api_token,
            "Content-Type": "application/json",
            "User-Agent": "cs2-tradeup-forge/0.2",
        }
        for attempt in range(retries + 1):
            self._wait_rate_limit()
            req = Request(url, data=raw, headers=headers, method="POST")
            try:
                with urlopen(req, timeout=30) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except HTTPError as exc:
                if exc.code in (429, 502, 503, 504) and attempt < retries:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                raise
            except (URLError, TimeoutError, OSError):
                if attempt < retries:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                raise
        raise RuntimeError("CSQAQ 请求重试耗尽")

    def _get_json(self, url: str, retries: int = 2) -> dict[str, Any]:
        if not self.config.api_token:
            raise ValueError("缺少 CSQAQ_API_TOKEN")
        headers = {
            "ApiToken": self.config.api_token,
            "User-Agent": "cs2-tradeup-forge/0.3",
        }
        for attempt in range(retries + 1):
            self._wait_rate_limit()
            req = Request(url, headers=headers, method="GET")
            try:
                with urlopen(req, timeout=15) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except HTTPError as exc:
                if exc.code == 429 and attempt < retries:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                raise
        raise RuntimeError("CSQAQ GET 请求重试耗尽")

    def bind_local_ip(self) -> dict[str, Any]:
        _, url = CSQAQ_ENDPOINTS["bind_local_ip"]
        return self._post_json(url, {})

    def fetch_current_market_data(self) -> dict[str, Any]:
        """调用 CSQAQ api-187131779 获取大盘指数与各板块子指数（市场情绪数据源）。"""
        _, url = CSQAQ_ENDPOINTS["current_data"]
        return self._get_json(url)

    def fetch_single_good_detail(self, csqaq_good_id: str) -> Optional[dict[str, Any]]:
        """调用 CSQAQ 个人可用接口 api-187131780 (`/api/v1/info/good?id=...`) 拉取单款多平台价位。"""
        _, base_url = CSQAQ_ENDPOINTS["single_good_detail"]
        res = self._get_json(f"{base_url}?id={csqaq_good_id}")
        data = res.get("data")
        if isinstance(data, dict):
            gi = data.get("goods_info")
            if isinstance(gi, dict):
                return gi
            return data
        return None

    def fetch_rank_list_page(
        self, page_index: int = 1, page_size: int = 500
    ) -> list[dict[str, Any]]:
        """调用 CSQAQ api-187131776 (`/api/v1/info/get_rank_list`) 单次拉取最多 500 款含 BUFF/悠悠 在售与求购全量报价。"""
        _, url = CSQAQ_ENDPOINTS["rank_list"]
        res = self._post_json(
            url,
            {
                "page_index": page_index,
                "page_size": min(500, max(1, page_size)),
                "filter": {"排序": ["价格_升序(BUFF)"]},
            },
        )
        data = res.get("data")
        if isinstance(data, dict) and isinstance(data.get("data"), list):
            return [x for x in data["data"] if isinstance(x, dict)]
        return []

    def fetch_batch_prices(self, market_hash_names: list[str]) -> list[dict[str, Any]]:
        _, url = CSQAQ_ENDPOINTS["batch_sell_prices"]
        res = self._post_json(url, {"marketHashNameList": market_hash_names})
        data = res.get("data")
        if isinstance(data, dict):
            # 兼容返回 {marketHashName: {...}} 或 {"success": {...}}
            success = data.get("success") if isinstance(data.get("success"), dict) else data
            items = []
            for mhn, info in success.items():
                if isinstance(info, dict):
                    items.append({"market_hash_name": mhn, **info})
            return items
        if isinstance(data, list):
            return [x for x in data if isinstance(x, dict)]
        return []


def refresh_quotes_via_csqaq(
    dictionary: DataDictionary,
    repo: TradeUpRepository,
    collections: Optional[list[str]] = None,
    max_batches: int = 3,
    batch_size: int = 50,
    env_path: Path = DEFAULT_ENV_PATH,
) -> dict[str, Any]:
    """按批拉取 CSQAQ 多平台行情并落入 SQLite 动态价位表（支持断点与离线优雅降级）。"""
    cfg = CsqaqClientConfig.from_env(offline_mode=False, env_path=env_path)
    if not cfg.api_token:
        return {
            "ok": False,
            "error": f"未配置 CSQAQ_API_TOKEN：请在 {env_path} 中写入 CSQAQ_API_TOKEN=你的个人令牌 后再拉取行情",
        }

    client = CsqaqClient(cfg)
    try:
        client.bind_local_ip()
    except (URLError, HTTPError, OSError) as exc:
        return {"ok": False, "error": f"绑定本机白名单 IP 失败：{exc}"}

    # 筛选目标单款（跳过 27 款缺 csqaq_goods 的仅 BUFF 单款）
    target_skus: list[MarketSku] = []
    coll_set = set(collections) if collections else None
    for sku in dictionary.skus_by_id.values():
        if sku.is_buff_only or not sku.market_hash_name:
            continue
        if coll_set is not None:
            sku_colls = set(dictionary.get_collections_for_sku(sku))
            if not (sku_colls & coll_set):
                continue
        target_skus.append(sku)

    quoted_at = datetime.now(timezone.utc).isoformat()
    quotes_saved = 0
    skus_updated: set[str] = set()
    batches_run = 0

    for i in range(0, len(target_skus), batch_size):
        if batches_run >= max_batches:
            break
        batch = target_skus[i : i + batch_size]
        names = [s.market_hash_name for s in batch]
        try:
            records = client.fetch_batch_prices(names)
        except Exception as exc:
            return {
                "ok": False,
                "error": f"第 {batches_run + 1} 批查价中断：{exc}",
                "quotes_saved": quotes_saved,
                "skus_updated": len(skus_updated),
            }
        parsed_quotes: list[PriceQuote] = []
        for rec in records:
            parsed_quotes.extend(parse_csqaq_good_info_dict(rec, dictionary, quoted_at))
        if parsed_quotes:
            repo.insert_price_quotes(parsed_quotes)
            quotes_saved += len(parsed_quotes)
            skus_updated.update(q.sku_id for q in parsed_quotes)
        batches_run += 1

    return {
        "ok": True,
        "batches_run": batches_run,
        "quotes_saved": quotes_saved,
        "skus_updated": len(skus_updated),
        "quoted_at": quoted_at,
    }


TIER_TTL_SECONDS: dict[str, int] = {
    "hot": 5 * 60,     # 热层（活跃收藏品/库存关联/高成交）：5 分钟
    "warm": 30 * 60,   # 温层（常规汰换池）：30 分钟
    "cold": 240 * 60,  # 冷层（低成交/冷门池）：4 小时
}

DEFAULT_HOT_COLLECTIONS: tuple[str, ...] = (
    "2021 殒命大厦收藏品",
    "2021 荒漠迷城收藏品",
    "2021 列车停放站收藏品",
    "千瓦武器箱",
    "变革武器箱",
    "梦魇武器箱",
)


def classify_sku_refresh_tiers(
    dictionary: DataDictionary,
    repo: TradeUpRepository,
    hot_collections: Optional[list[str]] = None,
) -> dict[str, list[MarketSku]]:
    """将全量可查价单款按热/温/冷三层分桶（严格跳过 27 款仅 BUFF 单款）。"""
    hot_colls = set(hot_collections or DEFAULT_HOT_COLLECTIONS)
    # 已入库或已有跨平台索引标注 hot/warm 的单款优先识别
    idx_rows = repo.list_cross_platform_best_prices(limit=20000)
    idx_tier_map = {r["sku_id"]: r["hot_tier"] for r in idx_rows}

    inv_cur = repo.conn.execute("SELECT DISTINCT sku_id FROM inventory_items WHERE sku_id IS NOT NULL")
    inv_skus = {r[0] for r in inv_cur.fetchall()}

    buckets: dict[str, list[MarketSku]] = {"hot": [], "warm": [], "cold": []}
    for sku in dictionary.skus_by_id.values():
        if sku.is_buff_only or not sku.market_hash_name:
            continue
        colls = set(dictionary.get_collections_for_sku(sku))
        if sku.sku_id in inv_skus or (colls & hot_colls) or idx_tier_map.get(sku.sku_id) == "hot":
            buckets["hot"].append(sku)
        elif idx_tier_map.get(sku.sku_id) == "warm" or bool(colls):
            buckets["warm"].append(sku)
        else:
            buckets["cold"].append(sku)
    return buckets


def refresh_tiered_quotes_via_csqaq(
    dictionary: DataDictionary,
    repo: TradeUpRepository,
    tiers: tuple[str, ...] = ("hot", "warm"),
    hot_collections: Optional[list[str]] = None,
    max_batches: int = 3,
    batch_size: int = 50,
    max_single_fallback_items: int = 8,
    force_refresh: bool = False,
    env_path: Path = DEFAULT_ENV_PATH,
) -> dict[str, Any]:
    """冷热分层实盘刷新调度器：优先批量查价；个人 Token 返回 401/403 时自动降级单款查价（api-187131780），写入四平台分表与跨平台最低价索引。"""
    cfg = CsqaqClientConfig.from_env(offline_mode=False, env_path=env_path)
    if not cfg.api_token:
        return {"ok": False, "error": f"未配置 CSQAQ_API_TOKEN ({env_path})"}

    client = CsqaqClient(cfg)
    try:
        bind_res = client.bind_local_ip()
    except (URLError, HTTPError, OSError) as exc:
        return {"ok": False, "error": f"绑定本机白名单 IP 失败：{exc}"}

    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()

    updated_map: dict[str, datetime] = {}
    if not force_refresh:
        for r in repo.conn.execute("SELECT sku_id, updated_at FROM cross_platform_best_prices").fetchall():
            try:
                updated_map[r["sku_id"]] = datetime.fromisoformat(r["updated_at"].replace("Z", "+00:00"))
            except ValueError:
                pass

    buckets = classify_sku_refresh_tiers(dictionary, repo, hot_collections=hot_collections)
    queue: list[tuple[str, MarketSku]] = []
    skipped_fresh = 0
    for tier in tiers:
        ttl = TIER_TTL_SECONDS.get(tier, 1800)
        for sku in buckets.get(tier, []):
            prev_ts = updated_map.get(sku.sku_id)
            if prev_ts is not None and (now_dt - prev_ts).total_seconds() < ttl:
                skipped_fresh += 1
                continue
            queue.append((tier, sku))

    quotes_saved = 0
    skus_updated: set[str] = set()
    batches_run = 0
    tier_counts = {"hot": 0, "warm": 0, "cold": 0}
    fetch_mode = "batch"

    for i in range(0, len(queue), batch_size):
        if batches_run >= max_batches:
            break
        chunk = queue[i : i + batch_size]
        names = [s.market_hash_name for _, s in chunk]
        try:
            records = client.fetch_batch_prices(names)
        except HTTPError as exc:
            if exc.code in (401, 403):
                # 个人 Token 无批量查价权限时自动降级到单款接口 api-187131780
                fetch_mode = "single_good_personal"
                fallback_chunk = queue[:max_single_fallback_items]
                for t, sku in fallback_chunk:
                    gid = sku.valid_platform_id(Platform.CSQAQ)
                    if not gid:
                        continue
                    try:
                        rec = client.fetch_single_good_detail(gid)
                    except Exception:
                        continue
                    if rec:
                        parsed = parse_csqaq_good_info_dict(rec, dictionary, now_iso)
                        if parsed:
                            repo.insert_price_quotes(parsed)
                            quotes_saved += len(parsed)
                            skus_updated.add(sku.sku_id)
                            tier_counts[t] = tier_counts.get(t, 0) + 1
                batches_run = len(fallback_chunk)
                break
            return {
                "ok": False,
                "error": f"第 {batches_run + 1} 批冷热刷新中断：{exc}",
                "batches_run": batches_run,
                "quotes_saved": quotes_saved,
                "skus_updated": len(skus_updated),
            }
        except Exception as exc:
            return {
                "ok": False,
                "error": f"第 {batches_run + 1} 批冷热刷新中断：{exc}",
                "batches_run": batches_run,
                "quotes_saved": quotes_saved,
                "skus_updated": len(skus_updated),
            }

        parsed_batch: list[PriceQuote] = []
        for rec in records:
            parsed_batch.extend(parse_csqaq_good_info_dict(rec, dictionary, now_iso))
        if parsed_batch:
            repo.insert_price_quotes(parsed_batch)
            quotes_saved += len(parsed_batch)
            skus_updated.update(q.sku_id for q in parsed_batch)
        for t, _ in chunk:
            tier_counts[t] = tier_counts.get(t, 0) + 1
        batches_run += 1

    table_counts = repo.get_platform_quote_table_counts()
    return {
        "ok": True,
        "fetch_mode": fetch_mode,
        "bind_msg": bind_res.get("msg", "OK") if isinstance(bind_res, dict) else "OK",
        "batches_run": batches_run,
        "quotes_saved": quotes_saved,
        "skus_updated": len(skus_updated),
        "skipped_fresh": skipped_fresh,
        "tier_processed": tier_counts,
        "platform_table_counts": table_counts,
        "quoted_at": now_iso,
    }


def sync_bulk_quotes_via_rank_list(
    dictionary: DataDictionary,
    repo: TradeUpRepository,
    start_page: int = 1,
    max_pages: int = 36,
    page_size: int = 500,
    env_path: Path = DEFAULT_ENV_PATH,
) -> dict[str, Any]:
    """分钟级全量实盘拉价：通过 `api-187131776` 每页 500 款拉取全站 BUFF+悠悠 挂卖/求购报价（约 35 页即可覆盖全字典）。"""
    cfg = CsqaqClientConfig.from_env(offline_mode=False, env_path=env_path)
    if not cfg.api_token:
        return {"ok": False, "error": f"未配置 CSQAQ_API_TOKEN ({env_path})"}

    client = CsqaqClient(cfg)
    try:
        client.bind_local_ip()
    except (URLError, HTTPError, OSError) as exc:
        return {"ok": False, "error": f"绑定本机白名单 IP 失败：{exc}"}

    now_iso = datetime.now(timezone.utc).isoformat()
    pages_fetched = 0
    quotes_saved = 0
    skus_updated: set[str] = set()
    all_parsed: list[PriceQuote] = []

    for page_idx in range(max(1, start_page), max_pages + 1):
        try:
            rows = client.fetch_rank_list_page(page_index=page_idx, page_size=page_size)
        except Exception as exc:
            if all_parsed:
                repo.insert_price_quotes(all_parsed)
                quotes_saved += len(all_parsed)
            return {
                "ok": len(skus_updated) > 0,
                "partial": True,
                "error": f"第 {page_idx} 页拉取中断：{exc}",
                "pages_fetched": pages_fetched,
                "quotes_saved": quotes_saved,
                "skus_updated": len(skus_updated),
                "platform_table_counts": repo.get_platform_quote_table_counts(),
                "quoted_at": now_iso,
            }
        if not rows:
            break
        pages_fetched += 1
        for rec in rows:
            qs = parse_csqaq_good_info_dict(rec, dictionary, now_iso)
            if qs:
                all_parsed.extend(qs)
                skus_updated.update(q.sku_id for q in qs)
        # 每 5 页批量刷一次库，保证前端实时可见覆盖率增长
        if len(all_parsed) >= 4000:
            repo.insert_price_quotes(all_parsed)
            quotes_saved += len(all_parsed)
            all_parsed.clear()
        if len(rows) < page_size:
            break

    if all_parsed:
        repo.insert_price_quotes(all_parsed)
        quotes_saved += len(all_parsed)

    return {
        "ok": True,
        "fetch_mode": "rank_list_500",
        "pages_fetched": pages_fetched,
        "quotes_saved": quotes_saved,
        "skus_updated": len(skus_updated),
        "platform_table_counts": repo.get_platform_quote_table_counts(),
        "quoted_at": now_iso,
    }


def enrich_c5_eco_for_skus(
    dictionary: DataDictionary,
    repo: TradeUpRepository,
    sku_ids: list[str],
    max_items: int = 12,
    env_path: Path = DEFAULT_ENV_PATH,
) -> dict[str, Any]:
    """按需通过 CSQAQ 个人可用单款详情接口（api-187131780）为当前候选/热点单款补拉 C5 与 ECO 实时报价。"""
    cfg = CsqaqClientConfig.from_env(offline_mode=False, env_path=env_path)
    if not cfg.api_token:
        return {"ok": False, "error": f"未配置 CSQAQ_API_TOKEN ({env_path})"}

    targets: list[MarketSku] = []
    seen: set[str] = set()
    for sid in sku_ids:
        if sid in seen:
            continue
        seen.add(sid)
        sku = dictionary.skus_by_id.get(sid)
        if sku is None or sku.is_buff_only:
            continue
        if sku.valid_platform_id(Platform.CSQAQ) is None:
            continue
        targets.append(sku)
        if len(targets) >= max_items:
            break

    if not targets:
        return {"ok": False, "error": "没有符合补采条件的有效单款（已跳过 27 款仅 BUFF 独立单款）"}

    client = CsqaqClient(cfg)
    try:
        client.bind_local_ip()
    except (URLError, HTTPError, OSError) as exc:
        return {"ok": False, "error": f"绑定本机白名单 IP 失败：{exc}"}

    now_iso = datetime.now(timezone.utc).isoformat()
    all_quotes: list[PriceQuote] = []
    c5_updated = 0
    eco_updated = 0
    buff_uu_updated = 0
    errors: list[str] = []

    for sku in targets:
        gid = sku.valid_platform_id(Platform.CSQAQ)
        if not gid:
            continue
        try:
            rec = client.fetch_single_good_detail(gid)
        except Exception as exc:
            errors.append(f"{sku.full_name}: {exc}")
            continue
        if not rec:
            continue
        parsed = parse_csqaq_good_info_dict(rec, dictionary, now_iso)
        if parsed:
            all_quotes.extend(parsed)
            for q in parsed:
                if q.platform == Platform.C5 and q.lowest_ask is not None:
                    c5_updated += 1
                elif q.platform == Platform.ECO and q.lowest_ask is not None:
                    eco_updated += 1
                elif q.platform in (Platform.BUFF, Platform.UU) and q.lowest_ask is not None:
                    buff_uu_updated += 1

    if all_quotes:
        repo.insert_price_quotes(all_quotes)

    return {
        "ok": True,
        "requested": len(targets),
        "quotes_saved": len(all_quotes),
        "c5_updated": c5_updated,
        "eco_updated": eco_updated,
        "buff_uu_updated": buff_uu_updated,
        "errors": errors,
        "platform_table_counts": repo.get_platform_quote_table_counts(),
        "quoted_at": now_iso,
    }
