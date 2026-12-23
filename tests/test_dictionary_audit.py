"""字典完整性、五表行数、主键双向零差集、特殊来源与平台链接编码自动化测试。"""

from __future__ import annotations

import unittest
from decimal import Decimal

from cs2_tradeup.dictionary import (
    DataDictionary,
    audit_dictionary,
    build_platform_links,
)
from cs2_tradeup.domain import Category, Platform, Rarity
from cs2_tradeup.engine import decode_cs2_inspect_hex


class TestDictionaryAuditAndLookups(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.dd = DataDictionary.load()
        cls.report = audit_dictionary(cls.dd)

    def test_five_csv_exact_row_counts_and_csqaq_bijection(self) -> None:
        self.assertEqual(self.report.painted_row_count, 3379)
        self.assertEqual(self.report.vanilla_row_count, 20)
        self.assertEqual(self.report.star_mapping_row_count, 1583)
        self.assertEqual(self.report.primary_key_row_count, 15279)
        self.assertEqual(self.report.collection_detail_row_count, 1837)

        self.assertEqual(self.report.painted_csqaq_id_count, 15212)
        self.assertEqual(self.report.vanilla_csqaq_id_count, 40)
        self.assertEqual(self.report.pk_csqaq_id_count, 15252)
        self.assertTrue(self.report.csqaq_alignment_exact)
        self.assertEqual(self.report.unreachable_with_csqaq_count, 0)

    def test_known_dictionary_exceptions_preserved(self) -> None:
        # 27 行仅有 BUFF 号
        self.assertEqual(len(self.report.buff_only_skus), 27)
        # 17 行 uu_goods 为文本 "0"，保留原值且 valid_platform_id(UU) 为 None（不合并）
        self.assertEqual(len(self.report.uu_zero_skus), 17)
        for _, full_name, _ in self.report.uu_zero_skus:
            sku = self.dd.lookup_sku_by_full_name(full_name)
            self.assertIsNotNone(sku)
            assert sku is not None
            self.assertEqual(sku.platform_ids[Platform.UU], "0")
            self.assertIsNone(sku.valid_platform_id(Platform.UU))

        # 2 行有 CSQAQ 号但缺 ECO 号
        self.assertEqual(len(self.report.missing_eco_with_csqaq_skus), 2)

        # 冬季攻势武器箱 FN57 神祗 / 神祇 按英文 Five-SeveN | Kami 对齐单种，各自保留类别键
        self.assertEqual(len(self.report.kami_variants), 2)
        pe_norm = self.dd.get_paint_entry("FN57|普通|神祗")
        pe_st = self.dd.get_paint_entry("FN57|StatTrak™|神祇")
        self.assertIsNotNone(pe_norm)
        self.assertIsNotNone(pe_st)
        assert pe_norm and pe_st
        self.assertEqual(pe_norm.species_key, pe_st.species_key)

        # 猎杀者武器箱 ★ 映射表 25 种 vs 细表 13 种，建池带警告
        self.assertEqual(self.report.huntsman_star_map_count, 25)
        self.assertEqual(self.report.huntsman_detail_count, 13)
        specs, warns = self.dd.get_next_tier_outcomes(
            "猎杀者武器箱", Rarity.COVERT, Category.NORMAL
        )
        self.assertEqual(len(specs), 25)
        self.assertTrue(any("25" in w and "13" in w for w in warns))

        # 384 处同涂装跨类别磨损区间不一致已全部识别并保留 CSV 原值
        self.assertEqual(len(self.report.float_discrepancies), 384)

    def test_special_sources_prevent_hallucinated_pools(self) -> None:
        # 限定物品下虽同时有受限(幽独)、保密(幽独/热处理)、隐秘(爱神)，严禁误推汰换池
        for rar in (Rarity.RESTRICTED, Rarity.CLASSIFIED, Rarity.COVERT):
            specs, warns = self.dd.get_next_tier_outcomes(
                "限定物品", rar, Category.NORMAL
            )
            self.assertEqual(specs, [])
            self.assertTrue(warns)

        # 封装的创世终端机没有非凡池
        specs_gen, _ = self.dd.get_next_tier_outcomes(
            "封装的创世终端机", Rarity.COVERT, Category.NORMAL
        )
        self.assertEqual(specs_gen, [])

    def test_user_story_1_and_2_lookups_and_platform_links(self) -> None:
        # 《重构数据层》第一节查询示例：BUFF 1133097 -> SG 553｜狩猎印花（久经沙场） -> CSQAQ 24976
        sku = self.dd.lookup_sku_by_platform_id(Platform.BUFF, "1133097")
        self.assertIsNotNone(sku)
        assert sku is not None
        self.assertEqual(sku.platform_ids[Platform.CSQAQ], "24976")
        # 兼容全角竖线与全角外观括号检索
        sku_fw = self.dd.lookup_sku_by_full_name("SG 553｜狩猎印花（久经沙场）")
        self.assertEqual(sku_fw, sku)

        pe = self.dd.get_paint_entry(sku.dict_key)
        assert pe is not None
        self.assertEqual(pe.rarity, Rarity.CONSUMER)
        self.assertEqual(pe.collection, "哈乐昆收藏品")
        self.assertEqual((pe.raw_min_float, pe.raw_max_float), (0.0, 0.7))

        links = build_platform_links(sku)
        self.assertEqual(links[Platform.CSQAQ], "https://csqaq.com/goods/24976")
        self.assertEqual(
            links[Platform.BUFF],
            "https://buff.163.com/goods/1133097?from=market#tab=selling",
        )
        self.assertIn("SG%20553%20%7C%20Safari%20Print%20%28Field-Tested%29/sell", links[Platform.C5])

        # 用户故事 #2：跨箱刀具/手套归属核对
        m9_cases = self.dd.get_cases_for_star_item("M9 刺刀")
        self.assertEqual(len(m9_cases), 11)
        vice_cases = self.dd.get_cases_for_star_item("运动手套（★）", "迈阿密风云")
        self.assertEqual(vice_cases, ["变革武器箱", "命悬一线武器箱"])

        # AWP（纪念品）｜巨龙传说（破损不堪）仅 BUFF 768967，无 CSQAQ 链接
        dlore_ww = self.dd.lookup_sku_by_platform_id(Platform.BUFF, "768967")
        assert dlore_ww is not None
        self.assertTrue(dlore_ww.is_buff_only)
        dlore_links = build_platform_links(dlore_ww)
        self.assertEqual(list(dlore_links.keys()), [Platform.BUFF])

    def test_sg553_public_counterexample_inspect_decoding(self) -> None:
        # 复核《重构数据层》第二节分片 A 与分片 B 的两条原始检视十六进制负载
        rec_a = decode_cs2_inspect_hex(
            "5848D38A8AE69D59407F78AA527059685C6099EA83AC5B189C5E30D9D8D8D85428405D3D2B38"
        )
        rec_b = decode_cs2_inspect_hex(
            "9C8C50041607569D84BBBC6E96B49DAC98A45D2E47689FDC3498F41D1C1C1C90EC841FD30D5C"
        )
        self.assertEqual(rec_a.itemid, 53013162251)
        self.assertEqual(rec_b.itemid, 54280752204)
        self.assertEqual(rec_a.defindex, 39)
        self.assertEqual(rec_b.defindex, 39)
        self.assertEqual(rec_a.paintindex, 1394)
        self.assertEqual(rec_b.paintindex, 1394)
        self.assertEqual(rec_a.paintseed, 836)
        self.assertEqual(rec_b.paintseed, 552)
        self.assertEqual(rec_a.paintwear_uint32, 1050073409)
        self.assertEqual(rec_b.paintwear_uint32, 1050073409)
        self.assertEqual(rec_a.paintwear_hex, "0x3E96D941")
        self.assertEqual(
            rec_a.paintwear_decimal,
            Decimal("0.2946262657642364501953125"),
        )
        self.assertEqual(rec_a.paintwear_decimal, rec_b.paintwear_decimal)


if __name__ == "__main__":
    unittest.main()
