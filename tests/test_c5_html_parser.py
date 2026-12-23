from decimal import Decimal
from pathlib import Path
import unittest

from cs2_tradeup.adapters.c5_html_parser import parse_c5_sell_html_file

C5_SAMPLE = (
    Path(__file__).resolve().parents[1]
    / "沙漠之鹰 _ 机械工业 (崭新出厂)_csgo饰品交易-C5GAME饰品交易平台.htm"
)


class TestC5HtmlParser(unittest.TestCase):
    def test_parses_real_saved_c5_sell_page_top10(self) -> None:
        if not C5_SAMPLE.exists():
            self.skipTest("C5 sample HTML not present in cwd")
        parsed = parse_c5_sell_html_file(C5_SAMPLE, max_listings=10)
        self.assertIn("沙漠之鹰", parsed.title)
        self.assertEqual(parsed.goods_id, "553480462")
        self.assertEqual(len(parsed.listings), 10)
        first = parsed.listings[0]
        self.assertEqual(first.listing_id, "1606129844578918413")
        self.assertEqual(first.exact_wear, Decimal("0.0695981383323669"))
        self.assertEqual(first.price_cny, Decimal("280.88"))
        self.assertEqual(first.delivery_hint, "自动发货")
        # 校验价格单调非降（列表按最低价排序）
        prices = [x.price_cny for x in parsed.listings]
        self.assertEqual(prices, sorted(prices))


if __name__ == "__main__":
    unittest.main()
