"""蒸馏自大商库存监控系统的事件卫生分类、7 天解禁抛压日历与精确磨损溯源模块。

说明：
- 仅使用本地已采集的真实数据（个人库存 / 锁定挂单 / 执行记录 / 后续 REA 导入的大商快照）；
- 绝不伪造虚构大商记录；无大商数据时仅展示个人真实解锁日历与空态提示；
- 事件分类严格区分：买入(带CD) / 取出或合成或掉落(无CD) / 被撤回(CD内消失) / 卖出或存入组件(解锁后消失) / CD解禁。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional

from cs2_tradeup.storage.repository import TradeUpRepository


def classify_inventory_diff_events(
    prev_items: list[dict[str, Any]],
    curr_items: list[dict[str, Any]],
    ref_time_iso: Optional[str] = None,
) -> list[dict[str, Any]]:
    """对比前后两份库存快照，按交易保护期(黄盾/CD)特征严谨分类库存异动事件。"""
    ref_dt = _parse_iso(ref_time_iso) or datetime.now(timezone.utc)
    prev_by_aid = {str(x.get("asset_id") or ""): x for x in prev_items if x.get("asset_id")}
    curr_by_aid = {str(x.get("asset_id") or ""): x for x in curr_items if x.get("asset_id")}

    events: list[dict[str, Any]] = []

    def _is_cd_locked(item: dict[str, Any]) -> bool:
        if item.get("tradable") is True:
            return False
        cd_dt = _parse_iso(item.get("tradable_after"))
        if cd_dt is not None:
            return cd_dt > ref_dt
        return bool(item.get("tradable_after"))

    # 1. 新进入库存的资产
    for aid, cur in curr_by_aid.items():
        if aid not in prev_by_aid:
            if _is_cd_locked(cur):
                ev_type, ev_zh = "BUY_CD", "买入(带保护期)"
            else:
                ev_type, ev_zh = "CRAFT_OR_WITHDRAW", "取出/汰换/掉落(无CD)"
            events.append(
                {
                    "event_type": ev_type,
                    "event_zh": ev_zh,
                    "asset_id": aid,
                    "sku_id": cur.get("sku_id") or "",
                    "name": cur.get("full_name") or cur.get("sku_id") or aid,
                    "wear": cur.get("paint_wear_decimal") or cur.get("exact_wear") or "",
                    "tradable_after": cur.get("tradable_after"),
                }
            )
        else:
            prev = prev_by_aid[aid]
            was_locked = prev.get("tradable") is False and bool(prev.get("tradable_after"))
            if was_locked and not _is_cd_locked(cur) and cur.get("tradable") is not False:
                events.append(
                    {
                        "event_type": "CD_UNLOCKED",
                        "event_zh": "黄盾/CD解禁",
                        "asset_id": aid,
                        "sku_id": cur.get("sku_id") or "",
                        "name": cur.get("full_name") or cur.get("sku_id") or aid,
                        "wear": cur.get("paint_wear_decimal") or "",
                        "tradable_after": None,
                    }
                )

    # 2. 离开库存的资产
    for aid, prev in prev_by_aid.items():
        if aid not in curr_by_aid:
            if _is_cd_locked(prev):
                ev_type, ev_zh = "REVERSED_CD", "保护期内消失(疑似撤回)"
            else:
                ev_type, ev_zh = "SELL_OR_STORE", "卖出/存入组件"
            events.append(
                {
                    "event_type": ev_type,
                    "event_zh": ev_zh,
                    "asset_id": aid,
                    "sku_id": prev.get("sku_id") or "",
                    "name": prev.get("full_name") or prev.get("sku_id") or aid,
                    "wear": prev.get("paint_wear_decimal") or "",
                    "tradable_after": prev.get("tradable_after"),
                }
            )

    return events


def build_unlock_calendar(
    repo: TradeUpRepository,
    days: int = 8,
    reference_time: Optional[str] = None,
) -> dict[str, Any]:
    """聚合未来 N 天内即将解除 7 天保护期(黄盾/CD)的真实资产（个人库存 + 合成产出 + 大商监控）。"""
    ref_dt = _parse_iso(reference_time) or datetime.now(timezone.utc)
    bjt = timezone(timedelta(hours=8))
    ref_bjt = ref_dt.astimezone(bjt)

    buckets: dict[str, dict[str, Any]] = {}
    for offset in range(days):
        day_dt = (ref_bjt + timedelta(days=offset)).date()
        key = day_dt.isoformat()
        buckets[key] = {
            "date": key,
            "label": "今日" if offset == 0 else ("明日" if offset == 1 else f"{day_dt.month:02d}-{day_dt.day:02d}"),
            "count": 0,
            "est_value": Decimal("0"),
            "items": [],
        }

    # 1. 个人库存中的冷却解锁时间
    inv_rows = repo.conn.execute(
        """
        SELECT account_id, asset_id, sku_id, full_name, paint_wear_decimal, acquired_cost, tradable_after
        FROM inventory_items
        WHERE tradable_after IS NOT NULL AND tradable_after != ''
        """
    ).fetchall()
    for r in inv_rows:
        cd_dt = _parse_iso(r["tradable_after"])
        if cd_dt is None:
            continue
        day_key = cd_dt.astimezone(bjt).date().isoformat()
        if day_key not in buckets:
            continue
        val = _safe_decimal(r["acquired_cost"])
        b = buckets[day_key]
        b["count"] += 1
        b["est_value"] += val
        b["items"].append(
            {
                "source": "个人库存",
                "account_id": r["account_id"],
                "name": r["full_name"],
                "asset_id": r["asset_id"],
                "wear": r["paint_wear_decimal"] or "—",
                "unlock_bjt": cd_dt.astimezone(bjt).strftime("%m-%d %H:%M"),
                "est_value": f"{val:.2f}" if val > 0 else "—",
            }
        )

    # 2. 闭环执行记录中的游戏内汰换产出冷却
    exec_rows = repo.conn.execute(
        """
        SELECT order_id, actual_outcome_name, actual_outcome_asset_id, actual_outcome_wear, actual_outcome_unlock_at
        FROM order_execution_state
        WHERE actual_outcome_unlock_at IS NOT NULL AND actual_outcome_unlock_at != ''
          AND stage != 'SOLD'
        """
    ).fetchall()
    for r in exec_rows:
        cd_dt = _parse_iso(r["actual_outcome_unlock_at"])
        if cd_dt is None:
            continue
        day_key = cd_dt.astimezone(bjt).date().isoformat()
        if day_key not in buckets:
            continue
        b = buckets[day_key]
        b["count"] += 1
        b["items"].append(
            {
                "source": f"汰换产出({r['order_id']})",
                "account_id": "self_craft",
                "name": r["actual_outcome_name"] or r["order_id"],
                "asset_id": r["actual_outcome_asset_id"] or "",
                "wear": r["actual_outcome_wear"] or "—",
                "unlock_bjt": cd_dt.astimezone(bjt).strftime("%m-%d %H:%M"),
                "est_value": "—",
            }
        )

    out_days = []
    total_locked = 0
    for key in sorted(buckets.keys()):
        b = buckets[key]
        total_locked += b["count"]
        out_days.append(
            {
                "date": b["date"],
                "label": b["label"],
                "count": b["count"],
                "est_value": f"{b['est_value']:.2f}",
                "items": b["items"],
            }
        )

    return {
        "ok": True,
        "total_upcoming": total_locked,
        "days": out_days,
    }


def trace_exact_float_provenance(
    repo: TradeUpRepository,
    wear_prefix: str,
    paint_seed: Optional[int] = None,
    limit: int = 30,
) -> dict[str, Any]:
    """按精确磨损前缀（至少 4 位小数）与可选图案模板检索本地全库资产归属轨迹。"""
    prefix = str(wear_prefix or "").strip()
    if len(prefix) < 4:
        return {"ok": False, "error": "请输入至少 4 位磨损前缀（如 0.4135 或 0.13004）", "matches": []}

    matches: list[dict[str, Any]] = []
    like_pat = f"{prefix}%"

    # 1. 个人库存
    sql_inv = """
        SELECT account_id, asset_id, sku_id, full_name, paint_wear_decimal, paint_seed, tradable, tradable_after, observed_at
        FROM inventory_items
        WHERE paint_wear_decimal LIKE ?
    """
    params_inv: list[Any] = [like_pat]
    if paint_seed is not None:
        sql_inv += " AND paint_seed = ?"
        params_inv.append(int(paint_seed))
    sql_inv += " LIMIT ?"
    params_inv.append(limit)
    for r in repo.conn.execute(sql_inv, params_inv).fetchall():
        matches.append(
            {
                "layer": "个人库存",
                "owner": r["account_id"],
                "name": r["full_name"],
                "asset_id": r["asset_id"],
                "exact_wear": r["paint_wear_decimal"],
                "paint_seed": r["paint_seed"],
                "observed_at": (r["observed_at"] or "")[:16].replace("T", " "),
            }
        )

    # 2. 锁定中的 BUFF 挂单
    sql_lock = """
        SELECT order_id, seller_user_id, asset_id, sku_id, exact_wear, paint_seed, watch_status, locked_at
        FROM order_locked_listings
        WHERE exact_wear LIKE ?
    """
    params_lock: list[Any] = [like_pat]
    if paint_seed is not None:
        sql_lock += " AND paint_seed = ?"
        params_lock.append(int(paint_seed))
    sql_lock += " LIMIT ?"
    params_lock.append(limit)
    for r in repo.conn.execute(sql_lock, params_lock).fetchall():
        matches.append(
            {
                "layer": f"锁定挂单({r['watch_status']})",
                "owner": r["seller_user_id"] or r["order_id"],
                "name": r["sku_id"],
                "asset_id": r["asset_id"],
                "exact_wear": r["exact_wear"],
                "paint_seed": r["paint_seed"],
                "observed_at": (r["locked_at"] or "")[:16].replace("T", " "),
            }
        )

    # 3. 大商库存快照
    sql_w = """
        SELECT whale_id, asset_id, sku_id, full_name, paint_wear_decimal, observed_at, change_type
        FROM whale_inventory_items
        WHERE paint_wear_decimal LIKE ?
        LIMIT ?
    """
    for r in repo.conn.execute(sql_w, (like_pat, limit)).fetchall():
        matches.append(
            {
                "layer": f"大商快照({r['change_type']})",
                "owner": r["whale_id"],
                "name": r["full_name"] or r["sku_id"],
                "asset_id": r["asset_id"],
                "exact_wear": r["paint_wear_decimal"],
                "paint_seed": None,
                "observed_at": (r["observed_at"] or "")[:16].replace("T", " "),
            }
        )

    return {
        "ok": True,
        "wear_prefix": prefix,
        "paint_seed": paint_seed,
        "count": len(matches),
        "matches": matches[:limit],
    }


def _parse_iso(val: Any) -> Optional[datetime]:
    if not val or not isinstance(val, str):
        return None
    try:
        dt = datetime.fromisoformat(val.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def _safe_decimal(val: Any) -> Decimal:
    try:
        d = Decimal(str(val))
        return d if d > 0 else Decimal("0")
    except Exception:
        return Decimal("0")
