"""Firepulse 开放 API 客户端与双源实时对账适配器（对齐 https://doc.firepulse.com.cn/llms.txt）。

定位：
- Firepulse 免费额度：5,000 次/天、1 次/秒、`/v1/quote/detail` 与 `/v1/wiki/skin_search` 各 60 次/分钟。
- 单次 `/v1/quote/detail` 返回全平台 `platforms[]`（含 BUFF / 悠悠有品 / C5GAME / ECOSteam 的
  `sell_price` / `sell_count` / `buy_price` / `buy_count`）、真实源时间戳 `updated_at` 与独立存世量 `total_supply`。
- 严禁替代 CSQAQ 做全库扫描；专用于热集（工作台 / 推荐 Top 链 / 库存 / 自选）分钟级四平台实时复核与双源交叉校验。
- 严守 `AGENTS.md` 硬约束：仅落盘 BUFF / UU / C5 / ECO，严守 27 款仅 BUFF 号单款隔离与 `uu_goods="0"` 跳过规则，
  绝不打印或提交 `.env` 中的 `FIREPULSE_API_KEY`。
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Optional
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from cs2_tradeup.dictionary.loader import DataDictionary
from cs2_tradeup.domain import MarketSku, Platform, PriceQuote
from cs2_tradeup.storage.repository import TradeUpRepository

FIREPULSE_BASE_URL = "https://open.firepulse.com.cn/open"
DEFAULT_ENV_PATH = Path(__file__).resolve().parents[3] / ".env"
FIREPULSE_DAILY_SOFT_LIMIT = 4800  # 官方 5,000/天，预留 200 安全缓冲

_FP_PLATFORM_MAP: dict[str, Platform] = {
    "BUFF": Platform.BUFF,
    "网易BUFF": Platform.BUFF,
    "悠悠有品": Platform.UU,
    "UU": Platform.UU,
    "YYYP": Platform.UU,
    "C5GAME": Platform.C5,
    "C5": Platform.C5,
    "ECOSTEAM": Platform.ECO,
    "ECO": Platform.ECO,
}


@dataclass(frozen=True)
class FirepulseClientConfig:
    api_key: str = ""
    min_interval_seconds: float = 1.05
    daily_soft_limit: int = FIREPULSE_DAILY_SOFT_LIMIT

    @classmethod
    def from_env(cls, env_path: Path = DEFAULT_ENV_PATH) -> "FirepulseClientConfig":
        key = os.environ.get("FIREPULSE_API_KEY", "").strip()
        if not key and env_path.is_file():
            for raw in env_path.read_text(encoding="utf-8").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                if k.strip() == "FIREPULSE_API_KEY":
                    key = v.strip().strip('"').strip("'")
                    break
        return cls(api_key=key)


def _opt_pos_decimal(val: Any) -> Optional[Decimal]:
    if val is None or val == "":
        return None
    try:
        d = Decimal(str(val))
        return d if d > Decimal("0") else None
    except (InvalidOperation, ValueError):
        return None


def _opt_int(val: Any) -> Optional[int]:
    if val is None or val == "":
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def parse_firepulse_updated_at(raw_ts: Any, fallback_iso: str) -> str:
    """将 Firepulse Unix 秒/毫秒时间戳转换为 UTC ISO-8601 字符串。"""
    if raw_ts is None or raw_ts == "":
        return fallback_iso
    try:
        ts = float(raw_ts)
        if ts > 1e12:
            ts /= 1000.0
        if ts > 1.5e9:
            return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OSError):
        pass
    return fallback_iso


def parse_firepulse_detail_payload(
    detail_data: dict[str, Any],
    sku: MarketSku,
    fallback_iso: Optional[str] = None,
) -> tuple[list[PriceQuote], Optional[int], str]:
    """解析 `/v1/quote/detail` 的 `data` 对象为四平台标准化 `PriceQuote` 列表。

    返回: `(quotes, total_supply, source_quoted_at)`。
    """
    now_iso = fallback_iso or datetime.now(timezone.utc).isoformat()
    quoted_at = parse_firepulse_updated_at(detail_data.get("updated_at"), now_iso)
    total_supply = _opt_int(detail_data.get("total_supply"))
    quotes: list[PriceQuote] = []

    for p_row in detail_data.get("platforms") or []:
        raw_name = str(p_row.get("name") or "").strip().upper()
        plat = _FP_PLATFORM_MAP.get(raw_name) or _FP_PLATFORM_MAP.get(str(p_row.get("name") or "").strip())
        if plat is None:
            continue
        if sku.is_buff_only and plat != Platform.BUFF:
            continue
        if sku.valid_platform_id(plat) is None:
            continue

        on_sale = _opt_int(p_row.get("sell_count"))
        buy_num = _opt_int(p_row.get("buy_count"))
        ask = _opt_pos_decimal(p_row.get("sell_price"))
        bid = _opt_pos_decimal(p_row.get("buy_price"))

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
                platform=plat,
                quoted_at=quoted_at,
                lowest_ask=ask,
                highest_bid=bid,
                on_sale_count=on_sale,
                buy_order_count=buy_num,
                recent_turnover=None,  # 不把 total_supply 冒充成交量！
                currency="CNY",
                quote_status=status,
                data_source="firepulse_api",
                extra_note=f"total_supply={total_supply}" if total_supply is not None else "",
            )
        )

    return quotes, total_supply, quoted_at


def _pick_matching_search_hit(hits: list[dict[str, Any]], sku: MarketSku) -> Optional[str]:
    """从 `/v1/wiki/skin_search` 返回列表中严格匹配目标 SKU（优先 market_hash_name 完全一致）。"""
    target_mhn = (sku.market_hash_name or "").replace("☆", "★").strip().casefold()
    target_full = (sku.full_name or "").replace(" ", "").casefold()

    if target_mhn:
        for it in hits:
            hm = str(it.get("market_hash_name") or "").replace("☆", "★").strip().casefold()
            if hm and hm == target_mhn and it.get("id"):
                return str(it["id"])
    for it in hits:
        nm = str(it.get("name") or it.get("display_name") or "").replace(" ", "").casefold()
        if nm and nm == target_full and it.get("id"):
            return str(it["id"])
    return None


class FirepulseClient:
    """带速率限制与 SQLite 日配额账本护栏的 Firepulse API 客户端。"""

    def __init__(self, config: FirepulseClientConfig) -> None:
        self.config = config
        self._last_req_ts: float = 0.0

    def _wait_rate_limit(self) -> None:
        elapsed = time.monotonic() - self._last_req_ts
        gap = self.config.min_interval_seconds - elapsed
        if gap > 0:
            time.sleep(gap)
        self._last_req_ts = time.monotonic()

    def _post_json(
        self,
        path: str,
        body: dict[str, Any],
        repo: Optional[TradeUpRepository] = None,
        retries: int = 1,
    ) -> dict[str, Any]:
        if not self.config.api_key:
            raise ValueError("缺少 FIREPULSE_API_KEY")
        if repo is not None:
            used = repo.get_api_quota_used("firepulse")
            if used >= self.config.daily_soft_limit:
                raise RuntimeError(
                    f"已触发 Firepulse 日配额保护 ({used}/{self.config.daily_soft_limit})"
                )
        url = f"{FIREPULSE_BASE_URL}{path}"
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {
            "Api-Key": self.config.api_key,
            "Content-Type": "application/json",
            "User-Agent": "cs2-tradeup-forge/0.4",
        }
        for attempt in range(retries + 1):
            self._wait_rate_limit()
            req = Request(url, data=raw, headers=headers, method="POST")
            try:
                if repo is not None:
                    repo.increment_api_quota("firepulse", 1)
                with urlopen(req, timeout=15) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except HTTPError as exc:
                if exc.code in (429, 502, 503, 504) and attempt < retries:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                raise
            except (URLError, TimeoutError, OSError):
                if attempt < retries:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise
        raise RuntimeError("Firepulse 请求重试耗尽")

    def search_skin(self, keyword: str, repo: Optional[TradeUpRepository] = None) -> list[dict[str, Any]]:
        payload = self._post_json("/v1/wiki/skin_search", {"name": keyword}, repo=repo)
        return list((payload.get("data") or {}).get("list") or [])

    def fetch_quote_detail(self, firepulse_id: str, repo: Optional[TradeUpRepository] = None) -> Optional[dict[str, Any]]:
        payload = self._post_json("/v1/quote/detail", {"id": int(firepulse_id)}, repo=repo)
        if int(payload.get("code") or 0) != 200:
            return None
        return payload.get("data") or None


def refresh_skus_via_firepulse(
    dictionary: DataDictionary,
    repo: TradeUpRepository,
    sku_ids: list[str],
    max_items: int = 15,
    env_path: Path = DEFAULT_ENV_PATH,
    divergence_warn_pct: Decimal = Decimal("5.0"),
) -> dict[str, Any]:
    """用 Firepulse 实时复核指定 SKU 列表的四平台底价/求购深度并做双源偏差对账。"""
    cfg = FirepulseClientConfig.from_env(env_path=env_path)
    if not cfg.api_key:
        return {"ok": False, "error": f"未配置 FIREPULSE_API_KEY ({env_path})"}

    targets: list[MarketSku] = []
    seen: set[str] = set()
    for sid in sku_ids:
        s_clean = str(sid or "").strip()
        if not s_clean or s_clean in seen:
            continue
        sku = dictionary.skus_by_id.get(s_clean)
        if sku is None or sku.is_buff_only:
            continue
        seen.add(s_clean)
        targets.append(sku)
        if len(targets) >= max_items:
            break

    if not targets:
        return {"ok": False, "error": "没有可复核的有效目标 SKU"}

    client = FirepulseClient(cfg)
    # 预先读取当前库内 BUFF 价格以便做双源偏差告警
    prev_buff: dict[str, tuple[Optional[Decimal], str]] = {}
    for sku in targets:
        row = repo.conn.execute(
            "SELECT lowest_ask, quoted_at FROM price_quotes_buff WHERE sku_id = ?",
            (sku.sku_id,),
        ).fetchone()
        if row:
            prev_buff[sku.sku_id] = (_opt_pos_decimal(row[0]), str(row[1] or ""))

    quotes_to_save: list[PriceQuote] = []
    refreshed: list[dict[str, Any]] = []
    divergences: list[dict[str, Any]] = []
    errors: list[str] = []

    for sku in targets:
        try:
            fp_id = repo.get_firepulse_id(sku.sku_id)
            if not fp_id:
                kw = (sku.market_hash_name or sku.full_name).replace("★", "").strip()
                hits = client.search_skin(kw, repo=repo)
                fp_id = _pick_matching_search_hit(hits, sku)
                if not fp_id and sku.full_name:
                    hits2 = client.search_skin(sku.full_name, repo=repo)
                    fp_id = _pick_matching_search_hit(hits2, sku)
                if fp_id:
                    repo.upsert_firepulse_id(sku.sku_id, fp_id, sku.market_hash_name or "")
                else:
                    errors.append(f"未匹配到 Firepulse ID: {sku.full_name}")
                    continue

            detail = client.fetch_quote_detail(fp_id, repo=repo)
            if not detail:
                errors.append(f"Firepulse 详情为空: {sku.full_name}")
                continue

            qs, supply, q_at = parse_firepulse_detail_payload(detail, sku)
            if not qs:
                continue
            quotes_to_save.extend(qs)

            new_buff = next((q.lowest_ask for q in qs if q.platform == Platform.BUFF), None)
            old_buff, old_at = prev_buff.get(sku.sku_id, (None, ""))
            diff_pct: Optional[Decimal] = None
            if new_buff is not None and old_buff is not None and max(new_buff, old_buff) > 0:
                diff_pct = (
                    abs(new_buff - old_buff) / max(new_buff, old_buff) * Decimal("100")
                ).quantize(Decimal("0.01"))
                if diff_pct >= divergence_warn_pct:
                    divergences.append({
                        "sku_id": sku.sku_id,
                        "name": sku.full_name,
                        "platform": "BUFF",
                        "old_price": str(old_buff),
                        "old_quoted_at": old_at,
                        "new_price": str(new_buff),
                        "new_quoted_at": q_at,
                        "diff_pct": str(diff_pct),
                    })

            refreshed.append({
                "sku_id": sku.sku_id,
                "name": sku.full_name,
                "firepulse_id": fp_id,
                "quoted_at": q_at,
                "total_supply": supply,
                "platforms_updated": [q.platform.value for q in qs],
                "buff_ask": str(new_buff) if new_buff is not None else None,
                "diff_pct": str(diff_pct) if diff_pct is not None else None,
            })
        except Exception as exc:
            errors.append(f"{sku.full_name}: {exc}")
            if "配额保护" in str(exc):
                break

    if quotes_to_save:
        repo.insert_price_quotes(quotes_to_save)

    used_today = repo.get_api_quota_used("firepulse")
    return {
        "ok": len(refreshed) > 0,
        "skus_refreshed": len(refreshed),
        "quotes_saved": len(quotes_to_save),
        "divergences": divergences,
        "refreshed": refreshed,
        "errors": errors,
        "quota_used_today": used_today,
        "quota_soft_limit": cfg.daily_soft_limit,
        "platform_table_counts": repo.get_platform_quote_table_counts(),
    }
