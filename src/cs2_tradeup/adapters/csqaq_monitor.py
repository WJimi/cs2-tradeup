"""CSQAQ 官方开放接口库存监控与三态异动采集适配器（合规公开接口）。

使用官方 OpenAPI 端点（不触碰任何第三方付费墙）：
- POST /api/v1/monitor/get_task_list：拉取公开监控的大商 Steam 库存任务列表；
- POST /api/v1/task/get_task_recent：读取任务最近快照与三态异动（卖/存、取出、CD恢复），
  并配对识别同快照内的真实汰换消耗信号（同收藏品低一阶 -10/-5 件 + 高一阶 +1 件 CD），
  汇总写入 `whale_monitor_tasks` 与 `whale_sku_flow_7d`，供 `HoldFactorSignals` 校准使用。
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Mapping, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from cs2_tradeup.adapters.csqaq import CSQAQ_BASE_URL, CsqaqClientConfig
from cs2_tradeup.dictionary.loader import DataDictionary
from cs2_tradeup.domain import Platform, PriceQuote, RARITY_ORDER, Rarity
from cs2_tradeup.planner.decision_context import HoldFactorSignals
from cs2_tradeup.storage.repository import TradeUpRepository

MONITOR_TASK_LIST_URL = f"{CSQAQ_BASE_URL}/monitor/get_task_list"
MONITOR_TASK_RECENT_URL = f"{CSQAQ_BASE_URL}/task/get_task_recent"


def _post_csqaq_json(url: str, body: dict[str, Any], api_token: str, timeout: float = 12.0) -> dict[str, Any]:
    req = Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "ApiToken": api_token,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "CS2-TradeUp-Forge/2.0",
        },
        method="POST",
    )
    with urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def parse_monitor_task_list_payload(payload: dict[str, Any], observed_at: Optional[str] = None) -> list[dict[str, Any]]:
    """解析 `/api/v1/monitor/get_task_list` 返回的任务列表。"""
    now = observed_at or datetime.now(timezone.utc).isoformat()
    data = payload.get("data")
    items: list[Any] = []
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        for key in ("list", "records", "tasks", "data"):
            if isinstance(data.get(key), list):
                items = data[key]
                break

    out: list[dict[str, Any]] = []
    for raw in items:
        if not isinstance(raw, dict) or raw.get("id") is None:
            continue
        out.append(
            {
                "task_id": int(raw["id"]),
                "steam_id": str(raw.get("steam_id") or raw.get("steamId") or ""),
                "steam_name": str(raw.get("steam_name") or raw.get("steamName") or raw.get("name") or ""),
                "item_count": int(raw.get("amount") or raw.get("count") or 0),
                "sum_value": str(raw["sum_value"]) if raw.get("sum_value") is not None else None,
                "traded_at": str(raw.get("traded_at") or raw.get("updated_at") or ""),
                "latest_snapshot_id": int(raw["snapshot_id"]) if raw.get("snapshot_id") is not None else None,
                "subs_count": int(raw.get("subs") or 0),
                "updated_at": now,
            }
        )
    return out


def parse_task_recent_deltas(
    payload: dict[str, Any],
    dictionary: DataDictionary,
) -> tuple[Optional[int], dict[str, dict[str, int]]]:
    """解析 `/api/v1/task/get_task_recent` 中的三态库存变动并推断同快照汰换消耗量。

    返回 `(latest_snapshot_id, flow_by_sku_id)`，其中每个 `sku_id` 聚合：
    - `cd_recover_7d_qty` (`CD恢复` / 冷却解除)
    - `storage_withdraw_7d_qty` (`取出` / 新增可交易供给)
    - `sell_or_store_7d_qty` (`卖/存` / 流出)
    - `inferred_tradeup_burn_7d_qty` (配对检测到同收藏品低阶批量减少 + 高一阶新增冷却单件)
    """
    data = payload.get("data")
    latest_snap_id: Optional[int] = None
    records: list[dict[str, Any]] = []
    if isinstance(data, dict):
        if data.get("snapshot_id") is not None:
            latest_snap_id = int(data["snapshot_id"])
        for k in ("list", "records", "changes", "items", "recent", "snapshots"):
            v = data.get(k)
            if isinstance(v, list):
                records.extend(x for x in v if isinstance(x, dict))
        if not records and isinstance(data.get("data"), list):
            records.extend(x for x in data["data"] if isinstance(x, dict))
    elif isinstance(data, list):
        records.extend(x for x in data if isinstance(x, dict))

    flow: dict[str, dict[str, int]] = {}
    outflow_by_coll_rar: dict[tuple[str, Rarity], list[tuple[str, int]]] = {}
    inflow_cd_by_coll_rar: dict[tuple[str, Rarity], int] = {}

    def _resolve_sku(rec: dict[str, Any]):
        gid = str(rec.get("good_id") or rec.get("goods_id") or rec.get("csqaq_id") or "").strip()
        if gid:
            s = dictionary.lookup_sku_by_platform_id(Platform.CSQAQ, gid)
            if s is not None:
                return s
        mhn = str(rec.get("market_hash_name") or "").strip()
        if mhn and mhn in dictionary.skus_by_hash_name:
            return dictionary.skus_by_hash_name[mhn]
        fname = str(rec.get("name") or rec.get("full_name") or rec.get("good_name") or "").strip()
        if fname:
            return dictionary.lookup_sku_by_full_name(fname)
        return None

    for rec in records:
        if latest_snap_id is None and rec.get("snapshot_id") is not None:
            try:
                latest_snap_id = int(rec["snapshot_id"])
            except (TypeError, ValueError):
                pass
        sku = _resolve_sku(rec)
        if sku is None:
            continue
        qty = abs(int(rec.get("num") or rec.get("count") or rec.get("amount") or rec.get("delta") or 1))
        if qty <= 0:
            continue
        tag = str(rec.get("type_name") or rec.get("change_type") or rec.get("status") or rec.get("tag") or "").strip()
        raw_delta = rec.get("delta") if rec.get("delta") is not None else rec.get("change_num")

        bucket = flow.setdefault(
            sku.sku_id,
            {
                "cd_recover_7d_qty": 0,
                "storage_withdraw_7d_qty": 0,
                "sell_or_store_7d_qty": 0,
                "inferred_tradeup_burn_7d_qty": 0,
            },
        )
        pe = dictionary.get_paint_entry(sku.dict_key)

        if "CD" in tag.upper() or "冷却" in tag or "解禁" in tag:
            bucket["cd_recover_7d_qty"] += qty
            if pe and pe.collection:
                inflow_cd_by_coll_rar[(pe.collection, pe.rarity)] = (
                    inflow_cd_by_coll_rar.get((pe.collection, pe.rarity), 0) + qty
                )
        elif "取出" in tag or "新增" in tag or "购入" in tag or (isinstance(raw_delta, (int, float)) and raw_delta > 0):
            bucket["storage_withdraw_7d_qty"] += qty
            if bool(rec.get("in_cooldown") or rec.get("tradable") is False) and pe and pe.collection:
                inflow_cd_by_coll_rar[(pe.collection, pe.rarity)] = (
                    inflow_cd_by_coll_rar.get((pe.collection, pe.rarity), 0) + qty
                )
        elif "卖" in tag or "存" in tag or "减少" in tag or (isinstance(raw_delta, (int, float)) and raw_delta < 0):
            bucket["sell_or_store_7d_qty"] += qty
            if pe and pe.collection:
                outflow_by_coll_rar.setdefault((pe.collection, pe.rarity), []).append((sku.sku_id, qty))

    # 配对推断真实汰换消耗：同收藏品低一阶流出 >= 10 (或隐秘 >= 5) 且高一阶出现新增冷却单件
    for (coll, rar), out_entries in outflow_by_coll_rar.items():
        if rar not in RARITY_ORDER:
            continue
        idx = RARITY_ORDER.index(rar)
        if idx + 1 >= len(RARITY_ORDER):
            continue
        nxt_rar = RARITY_ORDER[idx + 1]
        cd_higher = inflow_cd_by_coll_rar.get((coll, nxt_rar), 0)
        if cd_higher <= 0:
            continue
        need_n = 5 if rar == Rarity.COVERT else 10
        tot_out = sum(q for _, q in out_entries)
        matched_contracts = min(cd_higher, tot_out // need_n)
        if matched_contracts <= 0:
            continue
        rem_burn = matched_contracts * need_n
        for sid, q in out_entries:
            if rem_burn <= 0:
                break
            take = min(q, rem_burn)
            flow[sid]["inferred_tradeup_burn_7d_qty"] += take
            rem_burn -= take

    return latest_snap_id, flow


def sync_csqaq_whale_monitors(
    dictionary: DataDictionary,
    repo: TradeUpRepository,
    max_tasks_detail: int = 5,
    config: Optional[CsqaqClientConfig] = None,
) -> dict[str, Any]:
    """同步 CSQAQ 官方监控任务列表及前 N 个高关注大商最近三态异动（严守 1.05s/次限流）。"""
    cfg = config or CsqaqClientConfig.from_env(offline_mode=False)
    if not cfg.api_token:
        return {"ok": False, "error": "未配置 CSQAQ_API_TOKEN"}

    now = datetime.now(timezone.utc).isoformat()
    try:
        list_resp = _post_csqaq_json(MONITOR_TASK_LIST_URL, {"page_index": 1, "page_size": 20}, cfg.api_token)
    except (HTTPError, URLError, TimeoutError, OSError) as exc:
        return {"ok": False, "error": f"CSQAQ 监控任务列表请求失败: {exc}"}

    tasks = parse_monitor_task_list_payload(list_resp, observed_at=now)
    saved_tasks = repo.upsert_whale_monitor_tasks(tasks)

    agg_flow: dict[str, dict[str, int]] = {}
    inspected = 0
    for t in tasks[: max(0, int(max_tasks_detail))]:
        time.sleep(max(1.05, cfg.min_interval_seconds))
        try:
            rec_resp = _post_csqaq_json(MONITOR_TASK_RECENT_URL, {"task_id": t["task_id"]}, cfg.api_token)
        except (HTTPError, URLError, TimeoutError, OSError):
            continue
        inspected += 1
        snap_id, task_flow = parse_task_recent_deltas(rec_resp, dictionary)
        if snap_id is not None:
            t["latest_snapshot_id"] = snap_id
        for sid, vals in task_flow.items():
            cur = agg_flow.setdefault(
                sid,
                {
                    "sku_id": sid,
                    "cd_recover_7d_qty": 0,
                    "storage_withdraw_7d_qty": 0,
                    "sell_or_store_7d_qty": 0,
                    "inferred_tradeup_burn_7d_qty": 0,
                    "whale_concentrated_holders": 0,
                },
            )
            cur["cd_recover_7d_qty"] += vals["cd_recover_7d_qty"]
            cur["storage_withdraw_7d_qty"] += vals["storage_withdraw_7d_qty"]
            cur["sell_or_store_7d_qty"] += vals["sell_or_store_7d_qty"]
            cur["inferred_tradeup_burn_7d_qty"] += vals["inferred_tradeup_burn_7d_qty"]
            cur["whale_concentrated_holders"] += 1

    if inspected > 0:
        repo.upsert_whale_monitor_tasks(tasks[:inspected])
    saved_flows = repo.upsert_whale_sku_flow_7d(list(agg_flow.values()))
    return {
        "ok": True,
        "tasks_saved": saved_tasks,
        "tasks_inspected": inspected,
        "sku_flows_updated": saved_flows,
    }


def load_hold_signals_map(
    repo: TradeUpRepository,
    qmap: Mapping[Tuple[str, Platform], PriceQuote],
) -> dict[str, HoldFactorSignals]:
    """将数据库中的 `whale_sku_flow_7d` 与当前四平台盘口合并构造 `HoldFactorSignals` 字典。"""
    flow_map = repo.get_whale_sku_flow_map()
    if not flow_map:
        return {}
    out: dict[str, HoldFactorSignals] = {}
    for sid, f in flow_map.items():
        best_ask: Optional[Decimal] = None
        best_bid: Optional[Decimal] = None
        tot_sale = 0
        tot_bids = 0
        supply: Optional[int] = None
        for plat in (Platform.BUFF, Platform.UU, Platform.C5, Platform.ECO):
            q = qmap.get((sid, plat))
            if q is None:
                continue
            tot_sale = max(tot_sale, int(q.on_sale_count or 0))
            tot_bids = max(tot_bids, int(q.buy_order_count or 0))
            if q.lowest_ask and q.lowest_ask > 0:
                best_ask = q.lowest_ask if best_ask is None else min(best_ask, q.lowest_ask)
            if q.highest_bid and q.highest_bid > 0:
                best_bid = q.highest_bid if best_bid is None else max(best_bid, q.highest_bid)
            if q.extra_note and "supply=" in q.extra_note:
                for seg in q.extra_note.split(";"):
                    if seg.strip().startswith("supply="):
                        try:
                            supply = int(seg.strip().split("=", 1)[1])
                        except ValueError:
                            pass
        ba_ratio = (best_bid / best_ask) if (best_ask and best_bid and best_ask > 0) else None
        out[sid] = HoldFactorSignals(
            sku_id=sid,
            total_supply=supply,
            on_sale_count=tot_sale,
            buy_order_count=tot_bids,
            bid_ask_ratio=ba_ratio,
            cd_recover_7d_qty=int(f.get("cd_recover_7d_qty") or 0),
            storage_withdraw_7d_qty=int(f.get("storage_withdraw_7d_qty") or 0),
            sell_or_store_7d_qty=int(f.get("sell_or_store_7d_qty") or 0),
            inferred_tradeup_burn_7d_qty=int(f.get("inferred_tradeup_burn_7d_qty") or 0),
            whale_concentrated_holders=int(f.get("whale_concentrated_holders") or 0),
        )
    return out
