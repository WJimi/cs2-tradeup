from decimal import Decimal
import unittest

from cs2_tradeup.domain import Platform, PriceQuote
from cs2_tradeup.planner.decision_context import (
    DecisionContext,
    HoldFactorSignals,
    LookaheadBiasError,
)


class TestDecisionContextAndHoldSignals(unittest.TestCase):
    def test_no_lookahead_guard_blocks_future_quotes(self) -> None:
        ctx = DecisionContext(
            budget_cny=Decimal("200"),
            buff_only=True,
            as_of_time="2026-12-19T23:59:59+00:00",
        )
        q_past_buff = PriceQuote(
            sku_id="A",
            platform=Platform.BUFF,
            quoted_at="2026-12-19T12:00:00+00:00",
            lowest_ask=Decimal("10.0"),
        )
        q_past_uu = PriceQuote(
            sku_id="A",
            platform=Platform.UU,
            quoted_at="2026-12-19T12:00:00+00:00",
            lowest_ask=Decimal("9.5"),
        )
        q_future_buff = PriceQuote(
            sku_id="B",
            platform=Platform.BUFF,
            quoted_at="2026-12-25T12:00:00+00:00",
            lowest_ask=Decimal("15.0"),
        )
        with self.assertRaises(LookaheadBiasError):
            ctx.filter_and_validate_quotes(
                {
                    ("A", Platform.BUFF): q_past_buff,
                    ("B", Platform.BUFF): q_future_buff,
                },
                enforce_no_lookahead=True,
            )

        filtered = ctx.filter_and_validate_quotes(
            {
                ("A", Platform.BUFF): q_past_buff,
                ("A", Platform.UU): q_past_uu,
                ("B", Platform.BUFF): q_future_buff,
            },
            enforce_no_lookahead=False,
        )
        self.assertEqual(list(filtered.keys()), [("A", Platform.BUFF)])

    def test_hold_factor_signals_falsifiable_rules(self) -> None:
        ctx = DecisionContext(base_daily_capital_cost=Decimal("0.001"))

        # 1) 缺原始异动证据 -> 严格退回基准折现 1 - 0.007 = 0.993
        empty_sig = HoldFactorSignals(sku_id="X")
        m0, note0 = empty_sig.estimate_7d_hold_multiplier(ctx)
        self.assertEqual(m0, Decimal("0.993"))
        self.assertIn("缺少异动", note0)

        # 2) CD恢复 + 组件取出抛压过高 -> 下调持有乘数
        dump_sig = HoldFactorSignals(
            sku_id="X",
            on_sale_count=100,
            buy_order_count=20,
            bid_ask_ratio=Decimal("0.90"),
            cd_recover_7d_qty=30,
            storage_withdraw_7d_qty=20,
        )
        m_dump, note_dump = dump_sig.estimate_7d_hold_multiplier(ctx)
        self.assertLess(m_dump, Decimal("0.993"))
        self.assertIn("抛压偏高", note_dump)

        # 3) 真实汰换消耗活跃 + 盘口紧致 -> 上调持有乘数
        burn_sig = HoldFactorSignals(
            sku_id="X",
            on_sale_count=200,
            buy_order_count=50,
            bid_ask_ratio=Decimal("0.92"),
            inferred_tradeup_burn_7d_qty=80,
        )
        m_burn, note_burn = burn_sig.estimate_7d_hold_multiplier(ctx)
        self.assertGreater(m_burn, Decimal("0.993"))
        self.assertIn("炼金消耗活跃", note_burn)


if __name__ == "__main__":
    unittest.main()
