"""多层汰换树实盘基准测试探针（量化耗时、内存、跨2池/卡磨断点/费率影响）。"""

from __future__ import annotations

from decimal import Decimal
import time
import tracemalloc

from cs2_tradeup.dictionary.loader import DataDictionary
from cs2_tradeup.planner.ladder import recommend_budget_ladders
from cs2_tradeup.storage.repository import TradeUpRepository
from cs2_tradeup.valuation.candidate_search import load_quotes_map_from_repo


def run_benchmark(db_path: str = "forge.db") -> None:
    dd = DataDictionary.load()
    repo = TradeUpRepository(db_path)
    try:
        t0 = time.perf_counter()
        qmap = load_quotes_map_from_repo(repo, as_of=None)
        load_ms = (time.perf_counter() - t0) * 1000
        print(f"Loaded {len(dd.skus_by_id)} SKUs, {len(qmap)} quotes in {load_ms:.1f} ms")
        print(
            f"{'Budget':>8} | {'Mode':<22} | {'Fee':<4} | {'Time(ms)':>8} | {'PeakMB':>6} | {'Chains':>6} | {'Multi':>5} | {'X2':>4} | Top1 Profit / Tag"
        )
        print("-" * 112)
        for budget in (50, 200, 500, 2000):
            configs = [
                ("pure_only", False, False, "real"),
                ("cross2+wear_snipe", True, True, "real"),
                ("cross2+wear_snipe", True, True, "zero"),
            ]
            for label, xp, ws, fee_m in configs:
                tracemalloc.start()
                ts = time.perf_counter()
                res = recommend_budget_ladders(
                    dd,
                    qmap,
                    Decimal(str(budget)),
                    risk_mode="balanced",
                    max_results=5,
                    fee_mode=fee_m,
                    include_cross_pool=xp,
                    include_wear_snipe=ws,
                )
                elapsed_ms = (time.perf_counter() - ts) * 1000
                _, peak_bytes = tracemalloc.get_traced_memory()
                tracemalloc.stop()
                top1 = res["chains"][0] if res.get("chains") else None
                top_txt = (
                    f"{top1['expected_profit']} [{top1['decision_tag']}] {top1['chain_title'][:32]}"
                    if top1
                    else "NONE"
                )
                print(
                    f"¥{budget:>7} | {label:<22} | {fee_m:<4} | {elapsed_ms:>8.1f} | {peak_bytes/1048576:>6.2f} | "
                    f"{res.get('total_candidates_checked', 0):>6} | {res.get('multi_layer_count', 0):>5} | {res.get('cross_pool_count', 0):>4} | {top_txt}"
                )
    finally:
        repo.close()


if __name__ == "__main__":
    run_benchmark()
