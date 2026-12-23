"""网易 BUFF 个人库存只读采集器（Playwright 持久化登录态）与大商库存导入契约。

设计原则：
- 仅执行只读库存查询，不执行自动下单、自动改价或绕过风控行为；
- 用户首次在可见 Chromium 窗口登录 BUFF 后，登录态持久化于 `.buff_profile/`（已 gitignore）；
- 采集结果严格对齐静态字典（优先 BUFF 商品号，其次 market_hash_name）并保留精确磨损与冷却解锁时间。
"""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

from cs2_tradeup.dictionary.loader import DataDictionary
from cs2_tradeup.domain import InventoryAsset, MarketSku, Platform
from cs2_tradeup.storage.repository import TradeUpRepository

DEFAULT_BUFF_PROFILE_DIR = Path(__file__).resolve().parents[3] / ".buff_profile"
BUFF_INVENTORY_PAGE_URL = "https://buff.163.com/market/steam_inventory?game=csgo"
BUFF_INVENTORY_API_TEMPLATE = (
    "https://buff.163.com/api/market/steam_inventory"
    "?game=csgo&page_num={page_num}&page_size={page_size}&state=all"
)


@dataclass(frozen=True)
class BuffSyncResult:
    ok: bool
    snapshot_id: str
    account_id: str
    items_fetched: int
    items_matched_sku: int
    needs_login: bool = False
    error: str = ""
    assets: tuple[InventoryAsset, ...] = ()


def check_playwright_available() -> tuple[bool, str]:
    """检查当前 Python 环境是否已安装 Playwright。"""
    try:
        import playwright  # noqa: F401
        return True, "playwright_ready"
    except ImportError:
        return False, "当前解释器未安装 playwright（请运行项目 Python 并执行 python -m pip install playwright）"


def _pythonpath_with_src(src_root: str, existing: str = "") -> str:
    """用当前操作系统的路径分隔符把 src 注入 PYTHONPATH（Windows 为 ;，POSIX 为 :）。"""
    return os.pathsep.join(part for part in (src_root, existing) if part)


def _detached_process_options() -> dict[str, Any]:
    """返回跨平台独立子进程参数，供 BUFF 可见登录/关注窗口使用。"""
    import subprocess

    if os.name == "nt":
        return {
            "creationflags": subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NEW_PROCESS_GROUP
        }
    return {"start_new_session": True}


def parse_buff_inventory_api_payload(
    payload: dict[str, Any],
    dictionary: DataDictionary,
    snapshot_id: str,
    observed_at: str,
    account_id: str = "buff_personal",
    repo: Optional[TradeUpRepository] = None,
) -> tuple[list[InventoryAsset], int]:
    """将网易 BUFF `/api/market/steam_inventory` 返回 JSON 解析为标准 `InventoryAsset` 列表。"""
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    raw_items = data.get("items") if isinstance(data.get("items"), list) else []
    goods_infos = data.get("goods_infos") if isinstance(data.get("goods_infos"), dict) else {}

    assets: list[InventoryAsset] = []
    matched_count = 0

    for item in raw_items:
        if not isinstance(item, dict):
            continue
        asset_info = item.get("asset_info") if isinstance(item.get("asset_info"), dict) else {}
        asset_id = str(
            asset_info.get("assetid")
            or item.get("assetid")
            or item.get("id")
            or ""
        ).strip()
        if not asset_id:
            continue

        goods_id = str(item.get("goods_id") or "").strip()
        ginfo = goods_infos.get(goods_id, {}) if goods_id else {}
        market_hash_name = str(
            item.get("market_hash_name")
            or ginfo.get("market_hash_name")
            or ""
        ).replace("☆", "★").strip()
        full_name = str(
            item.get("name")
            or ginfo.get("name")
            or market_hash_name
        ).strip()

        # 按 BUFF 商品号 -> 英文市场名 -> 中文全称 顺序对齐静态字典
        sku: Optional[MarketSku] = None
        if goods_id:
            sku = dictionary.lookup_sku_by_platform_id(Platform.BUFF, goods_id)
        if sku is None and market_hash_name:
            sku = dictionary.skus_by_hash_name.get(market_hash_name)
        if sku is None and full_name:
            sku = dictionary.lookup_sku_by_full_name(full_name)
        if sku is not None:
            matched_count += 1

        # 磨损与模板编号
        wear_raw = asset_info.get("paintwear")
        if wear_raw is None:
            wear_raw = item.get("paintwear")
        paint_wear: Optional[float] = None
        if wear_raw not in (None, ""):
            try:
                paint_wear = float(wear_raw)
            except (TypeError, ValueError):
                paint_wear = None

        info_nested = asset_info.get("info") if isinstance(asset_info.get("info"), dict) else {}
        seed_raw = info_nested.get("paintseed") or asset_info.get("paintseed") or item.get("paintseed")
        paint_seed = int(seed_raw) if seed_raw not in (None, "") else None

        # 可交易状态与 7 天冷却保护期解锁时间（兼容 BUFF 真实字段：state / cool_down_type / tradable_time / tradable_text / contextid）
        state_code = item.get("state")
        state_text = str(item.get("state_text") or "").strip()
        cool_down_type = int(item.get("cool_down_type") or 0) if str(item.get("cool_down_type") or "").isdigit() else 0
        raw_ctx = str(item.get("contextid") or "2").strip()
        tradable_flag = item.get("tradable")
        if tradable_flag is None:
            if state_code == 2 or state_text == "不可出售":
                tradable_flag = False
            elif state_code == 6 or state_text == "保护期中" or cool_down_type > 0:
                tradable_flag = False
            else:
                tradable_flag = True

        tradable_cooldown = (
            item.get("tradable_time")
            or item.get("tradable_cooldown")
            or item.get("tradable_after")
        )
        tradable_after_iso: Optional[str] = None
        if isinstance(tradable_cooldown, (int, float)) and tradable_cooldown > 0:
            tradable_after_iso = datetime.fromtimestamp(
                float(tradable_cooldown), tz=timezone.utc
            ).isoformat()
        elif isinstance(tradable_cooldown, str) and tradable_cooldown.strip():
            raw_cd_s = tradable_cooldown.strip()
            if raw_cd_s.isdigit():
                tradable_after_iso = datetime.fromtimestamp(
                    float(raw_cd_s), tz=timezone.utc
                ).isoformat()
            else:
                tradable_after_iso = raw_cd_s

        # 若 BUFF 明确标记保护期中（state=6 或 contextid=16），但无精确时间戳，标记为需冷却
        if (state_code == 6 or state_text == "保护期中" or raw_ctx == "16" or cool_down_type > 0):
            tradable_flag = False
            if not tradable_after_iso:
                tradable_after_iso = str(item.get("tradable_text") or "保护期中").strip()

        # 若明确标记不可出售（state=2，如服役勋章/工具/不可交易涂鸦），清空误导性冷却时间
        if state_code == 2 or state_text == "不可出售":
            tradable_flag = False
            tradable_after_iso = None

        # 参考买入价：BUFF `/api/market/steam_inventory` 的 buy_price 原始整数以『分』为单位；
        # 若无买入价（来自先前项目或外部转入），自动按填入时该单款实盘最低在售价赋值
        lowest_ref = repo.get_sku_lowest_market_ask(sku.sku_id) if (repo and sku) else None
        acquired_cost: Optional[Decimal] = None
        if item.get("acquired_cost") not in (None, ""):
            try:
                c_val = Decimal(str(item["acquired_cost"]))
                if c_val > Decimal("0"):
                    acquired_cost = c_val
            except Exception:
                acquired_cost = None
        elif item.get("buy_price") not in (None, ""):
            raw_bp = str(item["buy_price"]).strip()
            try:
                if raw_bp.isdigit():
                    fen_dec = (Decimal(raw_bp) / Decimal("100")).quantize(Decimal("0.01"))
                    if fen_dec > Decimal("0"):
                        if fen_dec <= Decimal("0.02") and lowest_ref is not None and lowest_ref >= Decimal("0.08"):
                            acquired_cost = lowest_ref
                        else:
                            acquired_cost = fen_dec
                else:
                    c_val = Decimal(raw_bp)
                    if c_val > Decimal("0"):
                        acquired_cost = c_val
            except Exception:
                acquired_cost = None

        if acquired_cost is None and lowest_ref is not None:
            acquired_cost = lowest_ref

        assets.append(
            InventoryAsset(
                snapshot_id=snapshot_id,
                observed_at=observed_at,
                source="buff_playwright",
                account_id=account_id,
                context_id=f"730_{raw_ctx}",
                asset_id=asset_id,
                sku_id=sku.sku_id if sku else None,
                full_name=sku.full_name if sku else full_name,
                dict_key=sku.dict_key if sku else None,
                paint_seed=paint_seed,
                paint_wear=paint_wear,
                tradable=bool(tradable_flag),
                tradable_after=tradable_after_iso,
                acquired_cost=acquired_cost,
                source_verified=(sku is not None),
            )
        )

    return assets, matched_count


def _run_buff_login_browser_blocking(
    user_data_dir: Path = DEFAULT_BUFF_PROFILE_DIR,
) -> None:
    """独立进程运行可见简体中文 Chromium 窗口：预设 zh-Hans Cookie，绝不自动闪退，直至用户手动关闭窗口。"""
    import time
    from playwright.sync_api import sync_playwright

    user_data_dir.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            str(user_data_dir),
            headless=False,
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
            extra_http_headers={"Accept-Language": "zh-CN,zh;q=0.9"},
            viewport={"width": 1320, "height": 880},
            args=["--lang=zh-CN"],
        )
        try:
            ctx.add_cookies(
                [
                    {
                        "name": "Locale-Supported",
                        "value": "zh-Hans",
                        "domain": ".buff.163.com",
                        "path": "/",
                    },
                    {
                        "name": "game",
                        "value": "csgo",
                        "domain": ".buff.163.com",
                        "path": "/",
                    },
                ]
            )
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto("https://buff.163.com/?game=csgo", wait_until="domcontentloaded", timeout=45000)
            # 持续保持窗口打开供用户从容扫码登录，直到用户主动关闭全部标签页/浏览器窗口
            while len(ctx.pages) > 0:
                time.sleep(0.6)
        except Exception:
            # 用户直接点击右上角 X 关闭浏览器窗口时正常退出并持久化 Cookie
            pass
        finally:
            try:
                ctx.close()
            except Exception:
                pass


def launch_buff_login_session(
    user_data_dir: Path = DEFAULT_BUFF_PROFILE_DIR,
    detached: bool = True,
) -> dict[str, Any]:
    """启动简体中文网易 BUFF 登录窗口（默认独立后台子进程启动，彻底杜绝 HTTP 请求阻塞与导航闪退）。"""
    import subprocess
    import sys

    ok, msg = check_playwright_available()
    if not ok:
        return {"ok": False, "error": msg}

    user_data_dir.mkdir(parents=True, exist_ok=True)
    if not detached:
        _run_buff_login_browser_blocking(user_data_dir)
        return {"ok": True, "profile_dir": str(user_data_dir), "message": "BUFF 登录窗口已关闭，登录态已保存"}

    env = os.environ.copy()
    src_root = str(Path(__file__).resolve().parents[2])
    env["PYTHONPATH"] = _pythonpath_with_src(src_root, env.get("PYTHONPATH", ""))

    subprocess.Popen(
        [
            sys.executable,
            "-m",
            "cs2_tradeup.adapters.buff_inventory",
            "--login-blocking",
            str(user_data_dir),
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **_detached_process_options(),
    )
    return {
        "ok": True,
        "profile_dir": str(user_data_dir),
        "message": "已弹出简体中文 BUFF 登录窗口（不会自动关闭）；扫码登录成功后直接关闭该浏览器窗口，再点「同步 BUFF 个人库存」即可。",
    }


def fetch_buff_personal_inventory(
    dictionary: DataDictionary,
    repo: Optional[TradeUpRepository] = None,
    user_data_dir: Path = DEFAULT_BUFF_PROFILE_DIR,
    account_id: str = "buff_personal",
    snapshot_id: Optional[str] = None,
    headless: bool = True,
    max_pages: int = 10,
) -> BuffSyncResult:
    """使用持久化 Playwright 登录态只读拉取网易 BUFF 个人库存并可选写入 SQLite。"""
    snap_id = snapshot_id or f"buff_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"
    ok, msg = check_playwright_available()
    if not ok:
        return BuffSyncResult(False, snap_id, account_id, 0, 0, False, msg)

    if not user_data_dir.exists():
        return BuffSyncResult(
            ok=False,
            snapshot_id=snap_id,
            account_id=account_id,
            items_fetched=0,
            items_matched_sku=0,
            needs_login=True,
            error="尚未找到 BUFF 本地登录态，请先点击「打开 BUFF 登录」完成一次扫码登录。",
        )

    from playwright.sync_api import sync_playwright

    observed_at = datetime.now(timezone.utc).isoformat()
    all_assets: list[InventoryAsset] = []
    total_matched = 0

    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            str(user_data_dir),
            headless=headless,
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
            extra_http_headers={"Accept-Language": "zh-CN,zh;q=0.9"},
            viewport={"width": 1280, "height": 800},
            args=["--lang=zh-CN"],
        )
        try:
            ctx.add_cookies(
                [
                    {
                        "name": "Locale-Supported",
                        "value": "zh-Hans",
                        "domain": ".buff.163.com",
                        "path": "/",
                    }
                ]
            )
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(BUFF_INVENTORY_PAGE_URL, wait_until="domcontentloaded", timeout=25000)

            for page_num in range(1, max_pages + 1):
                api_url = BUFF_INVENTORY_API_TEMPLATE.format(page_num=page_num, page_size=50)
                payload = page.evaluate(
                    """async (url) => {
                        const r = await fetch(url, { credentials: 'include' });
                        return await r.json();
                    }""",
                    api_url,
                )
                if not isinstance(payload, dict) or payload.get("code") != "OK":
                    code = payload.get("code") if isinstance(payload, dict) else "UNKNOWN"
                    if code in ("Login Required", "Action Forbidden") or page_num == 1:
                        return BuffSyncResult(
                            ok=False,
                            snapshot_id=snap_id,
                            account_id=account_id,
                            items_fetched=0,
                            items_matched_sku=0,
                            needs_login=True,
                            error=f"BUFF 登录态已失效 ({code})，请重新打开 BUFF 登录窗口。",
                        )
                    break

                page_assets, matched = parse_buff_inventory_api_payload(
                    payload=payload,
                    dictionary=dictionary,
                    snapshot_id=snap_id,
                    observed_at=observed_at,
                    account_id=account_id,
                    repo=repo,
                )
                all_assets.extend(page_assets)
                total_matched += matched

                data = payload.get("data") or {}
                total_page = int(data.get("total_page") or 1)
                if page_num >= total_page or not page_assets:
                    break
        finally:
            ctx.close()

    if repo is not None and all_assets:
        # 保留用户手工修改过的到货价；刷新同一账号实时快照时先替换旧记录，防止重复快照报错
        prev_costs = {
            str(r[0]): Decimal(str(r[1]))
            for r in repo.conn.execute(
                "SELECT asset_id, acquired_cost FROM inventory_items WHERE snapshot_id = ? AND account_id = ? AND acquired_cost IS NOT NULL",
                (snap_id, account_id),
            ).fetchall()
        }
        if prev_costs:
            all_assets = [
                InventoryAsset(
                    snapshot_id=a.snapshot_id,
                    observed_at=a.observed_at,
                    source=a.source,
                    account_id=a.account_id,
                    context_id=a.context_id,
                    asset_id=a.asset_id,
                    sku_id=a.sku_id,
                    full_name=a.full_name,
                    dict_key=a.dict_key,
                    paint_seed=a.paint_seed,
                    paint_wear=a.paint_wear,
                    tradable=a.tradable,
                    tradable_after=a.tradable_after,
                    acquired_cost=a.acquired_cost if a.acquired_cost is not None else prev_costs.get(a.asset_id),
                    source_verified=a.source_verified,
                )
                for a in all_assets
            ]
        repo.conn.execute(
            "DELETE FROM inventory_items WHERE snapshot_id = ? AND source = 'buff_playwright' AND account_id = ?",
            (snap_id, account_id),
        )
        repo.conn.commit()
        repo.record_inventory_snapshot(all_assets, dictionary, reference_time=observed_at)

    return BuffSyncResult(
        ok=True,
        snapshot_id=snap_id,
        account_id=account_id,
        items_fetched=len(all_assets),
        items_matched_sku=total_matched,
        needs_login=False,
        assets=tuple(all_assets),
    )


def import_whale_inventory_payload(
    payload: dict[str, Any],
    repo: TradeUpRepository,
    dictionary: DataDictionary,
) -> dict[str, Any]:
    """大商库存标准导入契约（供后续 REA 采集器或外部 JSON 直接推送至 whale_inventory_*）。"""
    whale_id = str(payload.get("whale_id") or f"whale_{uuid.uuid4().hex[:6]}").strip()
    label = str(payload.get("label") or whale_id).strip()
    steam_id = str(payload.get("steam_id") or "").strip()
    provider = str(payload.get("source_provider") or "external_rea").strip()
    tags = payload.get("tags") if isinstance(payload.get("tags"), list) else []
    notes = str(payload.get("notes") or "").strip()

    repo.upsert_whale_account(
        whale_id=whale_id,
        label=label,
        steam_id=steam_id,
        source_provider=provider,
        tags=[str(t) for t in tags],
        notes=notes,
    )

    observed_at = str(payload.get("observed_at") or datetime.now(timezone.utc).isoformat())
    snapshot_id = str(payload.get("snapshot_id") or f"wsnap_{uuid.uuid4().hex[:8]}")
    raw_items = payload.get("items") if isinstance(payload.get("items"), list) else []

    rows: list[dict[str, Any]] = []
    matched = 0
    for idx, it in enumerate(raw_items, start=1):
        if not isinstance(it, dict):
            continue
        name = str(it.get("full_name") or it.get("name") or it.get("market_hash_name") or "").strip()
        sku: Optional[MarketSku] = None
        if it.get("sku_id"):
            sku = dictionary.skus_by_id.get(str(it["sku_id"]))
        if sku is None and it.get("buff_goods"):
            sku = dictionary.lookup_sku_by_platform_id(Platform.BUFF, str(it["buff_goods"]))
        if sku is None and it.get("csqaq_goods"):
            sku = dictionary.lookup_sku_by_platform_id(Platform.CSQAQ, str(it["csqaq_goods"]))
        if sku is None and name:
            sku = dictionary.lookup_sku_by_full_name(name) or dictionary.skus_by_hash_name.get(name)
        if sku is not None:
            matched += 1

        rows.append(
            {
                "snapshot_id": snapshot_id,
                "whale_id": whale_id,
                "observed_at": observed_at,
                "asset_id": str(it.get("asset_id") or f"{whale_id}_{idx}"),
                "sku_id": sku.sku_id if sku else None,
                "dict_key": sku.dict_key if sku else None,
                "full_name": sku.full_name if sku else name,
                "paint_wear_decimal": str(it["wear"]) if it.get("wear") not in (None, "") else None,
                "estimated_unit_price": str(it["unit_price"]) if it.get("unit_price") not in (None, "") else None,
                "quantity": int(it.get("quantity") or 1),
                "change_type": str(it.get("change_type") or "hold"),
            }
        )

    inserted = repo.record_whale_inventory_items(rows)
    return {
        "ok": True,
        "whale_id": whale_id,
        "snapshot_id": snapshot_id,
        "inserted": inserted,
        "matched_sku": matched,
    }


if __name__ == "__main__":
    import sys

    if len(sys.argv) >= 2 and sys.argv[1] == "--login-blocking":
        p_dir = Path(sys.argv[2]) if len(sys.argv) >= 3 else DEFAULT_BUFF_PROFILE_DIR
        _run_buff_login_browser_blocking(p_dir)
