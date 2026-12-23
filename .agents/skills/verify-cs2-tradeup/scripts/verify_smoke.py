#!/usr/bin/env python3
"""Read-only doctor and end-to-end API smoke verifier for CS2 Trade-Up Forge."""

from __future__ import annotations

import argparse
import http.client
import json
import sys
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

JARGON_TERMS = ("帕累托", "仿射", "贝尔曼", "τ", "下凸包络", "Lagrangian")


def http_req(
    port: int, method: str, path: str, body: dict[str, Any] | None = None
) -> tuple[int, float, bytes]:
    t0 = time.perf_counter()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=25)
    try:
        headers = {"Content-Type": "application/json"} if body is not None else {}
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        conn.request(method, path, payload, headers)
        resp = conn.getresponse()
        raw = resp.read()
        dt_ms = (time.perf_counter() - t0) * 1000.0
        return resp.status, dt_ms, raw
    finally:
        conn.close()


def run_doctor(port: int) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    ok_all = True

    st_h, dt_h, html_b = http_req(port, "GET", "/")
    html = html_b.decode("utf-8", errors="replace")
    checks.append({
        "check": "GET /",
        "ok": (
            st_h == 200
            and 'id="wb-auto-card"' in html
            and 'id="btn-lad-budget-go"' in html
            and 'id="btn-exec-cooldown-review"' in html
            and 'id="view-analysis"' not in html
            and 'id="btn-trace-float"' not in html
        ),
        "status": st_h,
        "ms": round(dt_h, 1),
    })

    for asset in ("/app.js", "/styles.css"):
        st_a, dt_a, raw_a = http_req(port, "GET", asset)
        checks.append({
            "check": f"GET {asset}",
            "ok": st_a == 200 and len(raw_a) > 1000,
            "status": st_a,
            "ms": round(dt_a, 1),
            "bytes": len(raw_a),
        })

    st_o, dt_o, raw_o = http_req(port, "GET", "/api/home/overview")
    overview = json.loads(raw_o.decode("utf-8")) if st_o == 200 else {}
    counts = overview.get("counts") or {}
    pc = overview.get("platform_counts") or {}
    checks.append({
        "check": "GET /api/home/overview",
        "ok": st_o == 200 and int(counts.get("skus") or 0) >= 15000,
        "status": st_o,
        "ms": round(dt_o, 1),
        "skus": counts.get("skus"),
        "platform_counts": pc,
    })

    ok_all = all(c["ok"] for c in checks)
    return {"ok": ok_all, "port": port, "checks": checks}


def run_full(port: int, evidence_dir: Path | None) -> dict[str, Any]:
    doc = run_doctor(port)
    checks: list[dict[str, Any]] = list(doc["checks"])
    artifacts: dict[str, Any] = {"doctor": doc}

    # 1b. budget-ladders (预算 ¥200 -> 真实多层阶梯链，峰值现金不超预算)
    st_bl, dt_bl, raw_bl = http_req(
        port, "POST", "/api/workbench/budget-ladders",
        {"budget_cny": 200, "risk_mode": "balanced", "max_results": 5, "include_inventory": False},
    )
    bl = json.loads(raw_bl.decode("utf-8")) if raw_bl else {}
    bl_chains = bl.get("chains") or []
    bl_ok = (
        st_bl == 200
        and bl.get("ok") is True
        and len(bl_chains) >= 1
        and all(Decimal(str(c["peak_cash"])) <= Decimal("200") for c in bl_chains)
        and int(bl.get("multi_layer_count") or 0) >= 1
    )
    checks.append({
        "check": "POST /api/workbench/budget-ladders (¥200)",
        "ok": bl_ok,
        "status": st_bl,
        "ms": round(dt_bl, 1),
        "chains": len(bl_chains),
        "multi_layer_count": bl.get("multi_layer_count"),
        "top_chain": bl_chains[0]["chain_title"] if bl_chains else None,
    })
    artifacts["budget_ladders_200"] = bl

    # 1. auto-ladder (AK-47 水栽竹 自动外观)
    st_l1, dt_l1, raw_l1 = http_req(
        port, "POST", "/api/workbench/auto-ladder",
        {"target_query": "水栽竹", "target_exterior": "", "include_inventory": False},
    )
    l1 = json.loads(raw_l1.decode("utf-8")) if raw_l1 else {}
    l1_txt = str(l1.get("decision_headline", "")) + " ".join(l1.get("notes", []))
    has_jargon = any(j in l1_txt for j in JARGON_TERMS)
    alt_exts = [a["target_exterior"] for a in l1.get("alternatives", [])]
    checks.append({
        "check": "POST /api/workbench/auto-ladder (水栽竹)",
        "ok": (
            st_l1 == 200
            and l1.get("ok") is True
            and not has_jargon
            and "¥-" not in l1.get("decision_headline", "")
            and len(alt_exts) == len(set(alt_exts))
        ),
        "status": st_l1,
        "ms": round(dt_l1, 1),
        "alternatives": alt_exts,
        "headline": l1.get("decision_headline"),
    })
    artifacts["auto_ladder_hydroponic"] = l1

    # 2. auto-ladder (M4A1 紧迫危机 崭新出厂)
    st_l2, dt_l2, raw_l2 = http_req(
        port, "POST", "/api/workbench/auto-ladder",
        {"target_dict_key": "M4A1 消音版|普通|紧迫危机", "target_exterior": "崭新出厂", "include_inventory": False},
    )
    l2 = json.loads(raw_l2.decode("utf-8")) if raw_l2 else {}
    l2_sum = l2.get("summary") or {}
    checks.append({
        "check": "POST /api/workbench/auto-ladder (紧迫危机 FN)",
        "ok": (
            st_l2 == 200
            and l2.get("ok") is True
            and l2.get("target_exterior") == "崭新出厂"
            and Decimal(str(l2_sum.get("peak_cash") or "0")) >= Decimal(str(l2_sum.get("cash_cost") or "0"))
        ),
        "status": st_l2,
        "ms": round(dt_l2, 1),
        "summary": l2_sum,
    })
    artifacts["auto_ladder_vertigo_fn"] = l2

    # 3. reverse-ceilings (2-layer Vertigo < 0.0629 / safe 0.06289)
    l1_slots = [{"dict_key": "MAG-7|普通|棱彩阶梯", "wear": "0.0444"} for _ in range(9)]
    l1_slots.append({"dict_key": "MAG-7|普通|棱彩阶梯", "wear": "0.0666"})
    l2_slots = [{"dict_key": "SG 553|普通|玩命职场", "wear": "", "is_carried": True}] + [
        {"dict_key": "SG 553|普通|玩命职场", "wear": "0.04"} for _ in range(9)
    ]
    st_rc, dt_rc, raw_rc = http_req(
        port, "POST", "/api/workbench/reverse-ceilings",
        {
            "layers_slots": [l1_slots, l2_slots],
            "target_outcome_dict_key": "M4A1 消音版|普通|紧迫危机",
            "target_exterior": "崭新出厂",
        },
    )
    rc = json.loads(raw_rc.decode("utf-8")) if raw_rc else {}
    slot10 = ((rc.get("layer_ceilings") or [[]])[0] or [None] * 10)[9] or {}
    checks.append({
        "check": "POST /api/workbench/reverse-ceilings (Vertigo 2-layer)",
        "ok": (
            st_rc == 200
            and rc.get("ok") is True
            and rc.get("current_final_wear") == "0.07008"
            and slot10.get("wear_cap_raw") == "0.0629"
            and slot10.get("wear_cap_safe") == "0.06289"
            and slot10.get("status") == "OVER"
        ),
        "status": st_rc,
        "ms": round(dt_rc, 1),
        "slot10": slot10,
    })
    artifacts["reverse_ceilings"] = rc

    # 4. workbench evaluate sorting + warm cache latency + recipe-analysis sourcing.rows
    st_ev, dt_ev, raw_ev = http_req(
        port, "POST", "/api/workbench/evaluate",
        {"slots": [{"dict_key": "M4A4|普通|黑色魅影", "wear": "0.20"} for _ in range(5)]},
    )
    ev = json.loads(raw_ev.decode("utf-8")) if raw_ev else {}
    payouts = [
        Decimal(o["net_payout"])
        for o in ev.get("outcomes", [])
        if o.get("net_payout") is not None
    ]
    sorted_desc = payouts == sorted(payouts, reverse=True)
    checks.append({
        "check": "POST /api/workbench/evaluate (price desc sort)",
        "ok": st_ev == 200 and ev.get("ok") is True and sorted_desc and len(payouts) > 0,
        "status": st_ev,
        "ms": round(dt_ev, 1),
        "top_payout": str(payouts[0]) if payouts else None,
    })

    rvid = ev.get("recipe_version_id") or ""
    if rvid:
        st_an, dt_an, raw_an = http_req(port, "GET", f"/api/planner/recipe-analysis?recipe_version_id={rvid}")
        an = json.loads(raw_an.decode("utf-8")) if raw_an else {}
        s_rows = (an.get("sourcing") or {}).get("rows") or []
        checks.append({
            "check": "GET /api/planner/recipe-analysis (sourcing.rows)",
            "ok": st_an == 200 and an.get("ok") is True and len(s_rows) == 5,
            "status": st_an,
            "ms": round(dt_an, 1),
            "sourcing_rows": len(s_rows),
        })

    ok_all = all(c["ok"] for c in checks)
    report = {"ok": ok_all, "port": port, "checks": checks}
    if evidence_dir is not None:
        evidence_dir.mkdir(parents=True, exist_ok=True)
        (evidence_dir / "smoke_report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        for name, obj in artifacts.items():
            (evidence_dir / f"{name}.json").write_text(
                json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8"
            )
    return report


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8799)
    ap.add_argument("--mode", choices=("doctor", "full"), default="doctor")
    ap.add_argument("--evidence-dir", type=Path, default=None)
    args = ap.parse_args()

    res = run_doctor(args.port) if args.mode == "doctor" else run_full(args.port, args.evidence_dir)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
