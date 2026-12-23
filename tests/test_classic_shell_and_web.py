"""原稿七表风格终端 (shell.py) 与极简独立 Web 前端 API 双端自动化回归测试。"""

from __future__ import annotations

import http.client
import io
import json
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from cs2_tradeup.tui.classic_shell import run_classic_shell
from cs2_tradeup.web.server import create_web_server


class TestClassicShellAndSevenTableWeb(unittest.TestCase):
    def test_classic_shell_three_col_conditions_and_eight_col_candidates(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = Path(tmpdir) / "test_forge.db"
            flt_file = Path(tmpdir) / "filters.json"

            # 1) 只读库存面板 (--inventory)
            inv_inputs = iter(["q"])
            buf_inv = io.StringIO()
            with patch("builtins.input", side_effect=lambda *_: next(inv_inputs)), redirect_stdout(buf_inv):
                rc = run_classic_shell(
                    db_path=db_file, inventory_only=True, no_clear=True, no_color=True, filters_path=flt_file
                )
            self.assertEqual(rc, 0)
            out_inv = buf_inv.getvalue()
            self.assertIn("库存单件表", out_inv)
            self.assertIn("53013162251", out_inv)
            self.assertIn("54280752204", out_inv)

            # 2) 主循环：查看三列条件表 + 八列候选表 -> v1 看双子表 -> e 展开依据 -> r 采纳 -> y 确认 -> q 退出
            main_inputs = iter(["v1", "e", "r", "y", "q"])
            buf_main = io.StringIO()
            with patch("builtins.input", side_effect=lambda *_: next(main_inputs)), redirect_stdout(buf_main):
                rc2 = run_classic_shell(
                    db_path=db_file, inventory_only=False, no_clear=True, no_color=True, filters_path=flt_file
                )
            self.assertEqual(rc2, 0)
            out_main = buf_main.getvalue()
            self.assertIn("条件状态表", out_main)
            self.assertIn("功能状态表", out_main)
            self.assertIn("候选配方表", out_main)
            self.assertIn("配方材料需求表", out_main)
            self.assertIn("配方可能产物表", out_main)
            self.assertIn("已采纳至采购清单表", out_main)

    def test_seven_table_web_api_and_bidirectional_binding(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = Path(tmpdir) / "web_forge.db"
            flt_file = Path(tmpdir) / "filters.json"
            server, _ = create_web_server(
                host="127.0.0.1", port=0, db_path=db_file, filters_path=flt_file
            )
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()

            def http_get(path: str) -> str:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("GET", path)
                resp = conn.getresponse()
                body = resp.read().decode("utf-8")
                conn.close()
                self.assertEqual(resp.status, 200)
                return body

            def http_post(path: str, payload: dict) -> dict:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request(
                    "POST",
                    path,
                    body=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                resp = conn.getresponse()
                body = resp.read().decode("utf-8")
                conn.close()
                return json.loads(body)

            try:
                html = http_get("/")
                self.assertIn("配方工作台", html)
                self.assertIn("机会榜与诊断", html)
                self.assertIn("库存查询", html)
                self.assertIn("采购清单与关注", html)
                self.assertNotIn("模拟行情暴跌", html)

                st = json.loads(http_get("/api/state"))
                self.assertEqual(st["counts"]["skus"], 15279)

                # 修改条件表并持久化 filters.json
                f_res = http_post("/api/filters", {"budget": "95", "rarity": "保密"})
                self.assertTrue(f_res["ok"])
                self.assertTrue(flt_file.is_file())

                cands = json.loads(http_get("/api/candidates"))["candidates"]
                self.assertGreaterEqual(len(cands), 1)
                c0 = cands[0]
                self.assertEqual(c0["rarity"], "保密")
                self.assertEqual(c0["pairing"], "10")
                self.assertEqual(c0["cost"], "90.00")

                # 采纳进采购清单表 -> 绑定库存单件 -> 库存单件表可见 order_id 双向关联
                adopt = http_post("/api/orders/adopt", {"recipe_version_id": c0["recipe_version_id"]})
                self.assertTrue(adopt["ok"])
                oid = adopt["order_id"]

                bind = http_post("/api/orders/bind-asset", {"order_id": oid, "asset_id": "ASSET-VERTIGO-01"})
                self.assertTrue(bind["ok"])

                inv = json.loads(http_get("/api/inventory"))["items"]
                bound_item = next(x for x in inv if x["asset_id"] == "ASSET-VERTIGO-01")
                self.assertEqual(bound_item["order_id"], oid)

                # 饰品数据表浮层查询
                card = json.loads(http_get("/api/catalog/item?key=1133097"))
                self.assertEqual(card["csqaq_goods"], "24976")
                self.assertIn("BUFF", card["platform_links"])

                # 导入兼容原项目 sample-inventory.json 格式
                imp = http_post(
                    "/api/inventory/import-json",
                    {
                        "source": "manual",
                        "account": "acc_import",
                        "pages": [
                            {
                                "items": [
                                    {"assetid": "IMP-901", "goods_id": "1133097", "wear": "0.21"}
                                ]
                            }
                        ],
                    },
                )
                self.assertTrue(imp["ok"])
                self.assertEqual(imp["imported"], 1)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
