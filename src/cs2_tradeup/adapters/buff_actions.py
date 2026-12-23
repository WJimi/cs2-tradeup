"""网易 BUFF 单件挂单抓取、精确磨损锁定与关注（Bookmark）半自动化执行适配器。

安全与合规设计：
- 复用本地已扫码登录的 `.buff_profile/` Playwright 持久化会话；
- 只使用 BUFF 官方正常页面与接口，遇到未登录/验证码/风控立即中止并返回提示，绝不绕过验证；
- 最终资金支付（手机 App「我的关注」批量结算）、CS2 游戏内合成与上架最终确认始终由用户本人确认；
- 完整保留 BUFF 返回的原始全精度磨损字符串（paintwear，不提前截断）。
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

from cs2_tradeup.adapters.buff_inventory import (
    DEFAULT_BUFF_PROFILE_DIR,
    _detached_process_options,
    _pythonpath_with_src,
    check_playwright_available,
)


@dataclass(frozen=True)
class BuffSellListing:
    goods_id: str
    sell_order_id: str
    asset_id: str
    seller_user_id: str
    price: str
    exact_wear: str
    paint_seed: Optional[int]
    bookmarked: bool
    tradable_cooldown: Optional[int]
    can_bargain: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "goods_id": self.goods_id,
            "sell_order_id": self.sell_order_id,
            "asset_id": self.asset_id,
            "seller_user_id": self.seller_user_id,
            "price": self.price,
            "exact_wear": self.exact_wear,
            "paint_seed": self.paint_seed,
            "bookmarked": self.bookmarked,
            "tradable_cooldown": self.tradable_cooldown,
            "can_bargain": self.can_bargain,
        }


ALLOWED_BUFF_SORTS: tuple[str, ...] = (
    "price.asc",
    "paintwear.asc",
    "paintwear.desc",
    "price.desc",
    "created.desc",
    "heat.desc",
    "default",
)


def fetch_buff_sell_orders_for_goods(
    goods_id: str,
    min_wear: Optional[Decimal] = None,
    max_wear: Optional[Decimal] = None,
    max_price: Optional[Decimal] = None,
    sort_by: str = "price.asc",
    max_pages: int = 3,
    limit: int = 20,
    user_data_dir: Path = DEFAULT_BUFF_PROFILE_DIR,
    headless: bool = True,
) -> dict[str, Any]:
    """按 BUFF 商品号抓取在售具体单件挂单（支持原厂磨损区间筛选与排序，完整保留原始全精度磨损）。"""
    ok, msg = check_playwright_available()
    if not ok:
        return {"ok": False, "error": msg, "listings": []}
    gid = str(goods_id or "").strip()
    if not gid:
        return {"ok": False, "error": "缺少有效的 BUFF goods_id", "listings": []}
    if not user_data_dir.exists():
        return {
            "ok": False,
            "needs_login": True,
            "error": "尚未找到 BUFF 本地登录态，请先在「库存监控」点击「打开 BUFF 登录」扫码登录。",
            "listings": [],
        }
    sort_key = sort_by if sort_by in ALLOWED_BUFF_SORTS else "price.asc"
    min_pw_s = format(min_wear, "f") if min_wear is not None else ""
    max_pw_s = format(max_wear, "f") if max_wear is not None else ""

    from playwright.sync_api import sync_playwright

    collected: list[dict[str, Any]] = []
    total_count = 0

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
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(
                f"https://buff.163.com/goods/{gid}?from=market#tab=selling",
                wait_until="domcontentloaded",
                timeout=30000,
            )
            page.wait_for_timeout(800)

            for page_num in range(1, max_pages + 1):
                res = page.evaluate(
                    """async ([gid, pnum, sortBy, minPw, maxPw]) => {
                        const params = new URLSearchParams({
                            game: 'csgo',
                            goods_id: String(gid),
                            page_num: String(pnum),
                            sort_by: sortBy || 'price.asc',
                        });
                        if (minPw) params.set('min_paintwear', minPw);
                        if (maxPw) params.set('max_paintwear', maxPw);
                        const r = await fetch(
                            `/api/market/goods/sell_order?${params.toString()}`,
                            {credentials: 'include'}
                        );
                        return await r.json();
                    }""",
                    [gid, page_num, sort_key, min_pw_s, max_pw_s],
                )
                code = str(res.get("code") or "")
                if code in ("Login Required", "Unauthorized"):
                    return {
                        "ok": False,
                        "needs_login": True,
                        "error": "BUFF 登录态已失效，请重新点击「打开 BUFF 登录」扫码登录。",
                        "listings": [],
                    }
                if code != "OK":
                    return {
                        "ok": False,
                        "error": f"BUFF sell_order 接口返回异常: {res.get('error') or code}",
                        "listings": [],
                    }
                data = res.get("data") or {}
                total_count = int(data.get("total_count") or 0)
                items = data.get("items") or []
                if not items:
                    break

                for it in items:
                    price_s = str(it.get("price") or "").strip()
                    ai = it.get("asset_info") if isinstance(it.get("asset_info"), dict) else {}
                    wear_s = str(ai.get("paintwear") or "").strip()
                    try:
                        p_dec = Decimal(price_s) if price_s else None
                    except Exception:
                        p_dec = None
                    try:
                        w_dec = Decimal(wear_s) if wear_s else None
                    except Exception:
                        w_dec = None

                    if max_price is not None and p_dec is not None and p_dec > max_price:
                        continue
                    if min_wear is not None and w_dec is not None and w_dec < min_wear:
                        continue
                    if max_wear is not None and w_dec is not None and w_dec > max_wear:
                        continue

                    info_n = ai.get("info") if isinstance(ai.get("info"), dict) else {}
                    seed_raw = info_n.get("paintseed") or ai.get("paintseed")
                    listing = BuffSellListing(
                        goods_id=gid,
                        sell_order_id=str(it.get("id") or ""),
                        asset_id=str(ai.get("assetid") or ""),
                        seller_user_id=str(it.get("user_id") or ""),
                        price=price_s,
                        exact_wear=wear_s,
                        paint_seed=int(seed_raw) if seed_raw not in (None, "") else None,
                        bookmarked=bool(it.get("bookmarked")),
                        tradable_cooldown=it.get("tradable_cooldown"),
                        can_bargain=bool(it.get("can_bargain")),
                    )
                    collected.append(listing.to_dict())
                    if len(collected) >= limit:
                        break
                if len(collected) >= limit or page_num >= int(data.get("total_page") or 1):
                    break
                time.sleep(0.5)
        except Exception as exc:
            return {"ok": False, "error": f"抓取 BUFF 单件挂单失败: {exc}", "listings": []}
        finally:
            try:
                ctx.close()
            except Exception:
                pass

    return {
        "ok": True,
        "goods_id": gid,
        "total_on_sale": total_count,
        "matched_count": len(collected),
        "listings": collected,
    }


def follow_buff_sell_orders(
    targets: list[dict[str, str]],
    user_data_dir: Path = DEFAULT_BUFF_PROFILE_DIR,
    headless: bool = True,
) -> dict[str, Any]:
    """在用户的 BUFF 账号中关注（Bookmark）指定单件挂单（targets: [{goods_id, sell_order_id, min_wear?, max_wear?, sort_by?}]）。

    使用已实测核实的 BUFF 官方单件关注心形按钮：
    `span.add-bookmark[data-target-type="3"][data-target-id="<sell_order_id>"] i.icon_focus`
    （注意区别于 `data-target-type="2"` 的“收藏整款商品”）；先按磨损区间与排序过滤定位到第一页，
    点击后校验 `delete-bookmark` 显示或接口 `bookmarked === true`，绝不虚报关注成功。
    """
    ok, msg = check_playwright_available()
    if not ok:
        return {"ok": False, "error": msg, "results": []}
    if not targets:
        return {"ok": False, "error": "没有需要关注的锁定挂单", "results": []}
    if not user_data_dir.exists():
        return {
            "ok": False,
            "needs_login": True,
            "error": "尚未找到 BUFF 本地登录态，请先扫码登录。",
            "results": [],
        }

    from playwright.sync_api import sync_playwright

    # 按 goods_id 分组减少页面跳转次数
    by_goods: dict[str, list[dict[str, str]]] = {}
    for t in targets:
        gid = str(t.get("goods_id") or "").strip()
        soid = str(t.get("sell_order_id") or "").strip()
        if gid and soid:
            by_goods.setdefault(gid, []).append(t)

    results: list[dict[str, Any]] = []
    followed_ok = 0

    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            str(user_data_dir),
            headless=headless,
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
            extra_http_headers={"Accept-Language": "zh-CN,zh;q=0.9"},
            viewport={"width": 1280, "height": 860},
            args=["--lang=zh-CN"],
        )
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            for gid, items_t in by_goods.items():
                first_t = items_t[0]
                hash_parts = ["tab=selling"]
                if first_t.get("min_wear"):
                    hash_parts.append(f"min_paintwear={first_t['min_wear']}")
                if first_t.get("max_wear"):
                    hash_parts.append(f"max_paintwear={first_t['max_wear']}")
                sort_v = str(first_t.get("sort_by") or "price.asc")
                if sort_v in ALLOWED_BUFF_SORTS and sort_v != "default":
                    hash_parts.append(f"sort_by={sort_v}")
                target_url = f"https://buff.163.com/goods/{gid}?from=market#" + "&".join(hash_parts)
                page.goto(target_url, wait_until="domcontentloaded", timeout=30000)

                # 检测登录失效或验证拦截，立即安全退出不绕过
                cur_url = page.url or ""
                if "login" in cur_url.lower() or "captcha" in cur_url.lower():
                    return {
                        "ok": False,
                        "needs_login": True,
                        "error": "BUFF 页面要求重新登录或完成验证，已安全暂停关注操作。",
                        "results": results,
                    }

                # 关键修复：等待商品表格真实 AJAX 渲染出关注按钮（之前固定 sleep(1600) 时 rowCount=0）
                try:
                    page.wait_for_selector("tr.selling td, span.add-bookmark[data-target-type='3'], span.delete-bookmark[data-target-type='3']", timeout=15000)
                except Exception:
                    pass
                page.wait_for_timeout(400)

                for t in items_t:
                    soid = str(t.get("sell_order_id") or "").strip()
                    min_pw_s = str(t.get("min_wear") or "").strip()
                    max_pw_s = str(t.get("max_wear") or "").strip()
                    try:
                        # 严格限定 data-target-type="3"（单件关注），避免误点商品级“收藏”(type=2)
                        del_sel = f'span.delete-bookmark[data-target-type="3"][data-target-id="{soid}"]'
                        add_sel = f'span.add-bookmark[data-target-type="3"][data-target-id="{soid}"]'
                        icon_sel = f'{add_sel} i.icon_focus'
                        del_btn = page.locator(del_sel)
                        add_btn = page.locator(add_sel)
                        icon_btn = page.locator(icon_sel)

                        if del_btn.count() > 0 and del_btn.first.is_visible():
                            results.append({"sell_order_id": soid, "goods_id": gid, "ok": True, "status": "already_followed"})
                            followed_ok += 1
                            continue

                        if add_btn.count() > 0 and add_btn.first.is_visible():
                            add_btn.first.scroll_into_view_if_needed(timeout=4000)
                            if icon_btn.count() > 0 and icon_btn.first.is_visible():
                                icon_btn.first.click(timeout=5000)
                            else:
                                add_btn.first.click(timeout=5000)
                            # 实盘校验关注状态是否真正变为已关注（绝不虚报）
                            confirmed = False
                            try:
                                del_btn.first.wait_for(state="visible", timeout=4000)
                                confirmed = True
                            except Exception:
                                pass
                            if not confirmed:
                                chk_after = page.evaluate(
                                    """async ([gid, target, sortBy, minPw, maxPw]) => {
                                        const params = new URLSearchParams({
                                            game: 'csgo', goods_id: String(gid), page_num: '1', sort_by: sortBy || 'price.asc'
                                        });
                                        if (minPw) params.set('min_paintwear', minPw);
                                        if (maxPw) params.set('max_paintwear', maxPw);
                                        const r = await fetch(`/api/market/goods/sell_order?${params.toString()}`, {credentials: 'include'});
                                        const j = await r.json();
                                        const items = (j.data && j.data.items) || [];
                                        const hit = items.find(x => String(x.id) === String(target));
                                        return {found: !!hit, bookmarked: !!(hit && hit.bookmarked)};
                                    }""",
                                    [gid, soid, sort_v, min_pw_s, max_pw_s],
                                )
                                confirmed = bool(chk_after.get("bookmarked"))
                            if confirmed:
                                results.append({"sell_order_id": soid, "goods_id": gid, "ok": True, "status": "followed"})
                                followed_ok += 1
                            else:
                                results.append({
                                    "sell_order_id": soid,
                                    "goods_id": gid,
                                    "ok": False,
                                    "status": "click_unconfirmed",
                                    "error": "已点击心形按钮，但 BUFF 未返回已关注状态（可能需在网页完成登录验证或已售出）",
                                })
                            continue

                        # 若不在第一页，检索前 5 页告知准确页码（带磨损筛选参数）
                        check_res = page.evaluate(
                            """async ([gid, target, sortBy, minPw, maxPw]) => {
                                for (let p = 1; p <= 5; p++) {
                                    const params = new URLSearchParams({
                                        game: 'csgo', goods_id: String(gid), page_num: String(p), sort_by: sortBy || 'price.asc'
                                    });
                                    if (minPw) params.set('min_paintwear', minPw);
                                    if (maxPw) params.set('max_paintwear', maxPw);
                                    const r = await fetch(`/api/market/goods/sell_order?${params.toString()}`, {credentials: 'include'});
                                    const j = await r.json();
                                    const items = (j.data && j.data.items) || [];
                                    const hit = items.find(x => String(x.id) === String(target));
                                    if (hit) return {found: true, bookmarked: !!hit.bookmarked, page: p};
                                    if (!items.length || p >= ((j.data && j.data.total_page) || 1)) break;
                                }
                                return {found: false, bookmarked: false, page: 0};
                            }""",
                            [gid, soid, sort_v, min_pw_s, max_pw_s],
                        )
                        if check_res.get("found") and check_res.get("bookmarked"):
                            results.append({"sell_order_id": soid, "goods_id": gid, "ok": True, "status": "already_followed"})
                            followed_ok += 1
                        elif check_res.get("found"):
                            results.append({
                                "sell_order_id": soid,
                                "goods_id": gid,
                                "ok": False,
                                "status": "manual_page_needed",
                                "error": f"该单件在第 {check_res.get('page')} 页，请先用磨损区间筛选缩小范围或打开商品页手动点关注",
                            })
                        else:
                            results.append({
                                "sell_order_id": soid,
                                "goods_id": gid,
                                "ok": False,
                                "status": "not_found",
                                "error": "该挂单可能已售出、下架或超出当前磨损筛选区间，请重新扫描最新挂单",
                            })
                    except Exception as exc:
                        results.append({"sell_order_id": soid, "goods_id": gid, "ok": False, "status": "error", "error": str(exc)})
                time.sleep(0.5)
        finally:
            try:
                ctx.close()
            except Exception:
                pass

    return {
        "ok": followed_ok > 0 or len(results) == 0,
        "followed_count": followed_ok,
        "total_targets": len(targets),
        "results": results,
    }


def open_buff_sell_assist_page(
    user_data_dir: Path = DEFAULT_BUFF_PROFILE_DIR,
    target_url: str = "https://buff.163.com/market/steam_inventory?game=csgo",
) -> dict[str, Any]:
    """在独立简体中文窗口中打开 BUFF 库存/关注页面，供用户本人确认批量购买或确认上架价格（不代点付款/上架）。"""
    import subprocess
    import sys

    ok, msg = check_playwright_available()
    if not ok:
        return {"ok": False, "error": msg}

    env = os.environ.copy()
    src_root = str(Path(__file__).resolve().parents[2])
    env["PYTHONPATH"] = _pythonpath_with_src(src_root, env.get("PYTHONPATH", ""))
    subprocess.Popen(
        [
            sys.executable,
            "-m",
            "cs2_tradeup.adapters.buff_actions",
            "--open-url",
            str(user_data_dir),
            target_url,
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **_detached_process_options(),
    )
    return {"ok": True, "url": target_url, "message": "已打开简体中文 BUFF 页面，请确认支付或核对价格后上架。"}


def _run_open_url_blocking(user_data_dir: Path, target_url: str) -> None:
    from playwright.sync_api import sync_playwright

    user_data_dir.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            str(user_data_dir),
            headless=False,
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
            extra_http_headers={"Accept-Language": "zh-CN,zh;q=0.9"},
            viewport={"width": 1340, "height": 880},
            args=["--lang=zh-CN"],
        )
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(target_url, wait_until="domcontentloaded", timeout=45000)
            while len(ctx.pages) > 0:
                time.sleep(0.6)
        except Exception:
            pass
        finally:
            try:
                ctx.close()
            except Exception:
                pass


if __name__ == "__main__":
    import sys

    if len(sys.argv) >= 4 and sys.argv[1] == "--open-url":
        _run_open_url_blocking(Path(sys.argv[2]), sys.argv[3])
