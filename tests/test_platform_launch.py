from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cs2_tradeup.adapters import buff_actions, buff_inventory


class TestPlatformLaunch(unittest.TestCase):
    def test_pythonpath_uses_native_separator(self) -> None:
        existing = os.pathsep.join(["first", "second"])
        merged = buff_inventory._pythonpath_with_src("src-root", existing)
        self.assertEqual(merged, os.pathsep.join(["src-root", existing]))
        self.assertEqual(buff_inventory._pythonpath_with_src("src-root", ""), "src-root")

    def test_detached_process_options_match_current_platform(self) -> None:
        options = buff_inventory._detached_process_options()
        if os.name == "nt":
            self.assertIn("creationflags", options)
            self.assertNotIn("start_new_session", options)
        else:
            self.assertEqual(options, {"start_new_session": True})

    def test_buff_background_launchers_use_portable_environment(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(buff_inventory, "check_playwright_available", return_value=(True, "ok")), patch(
                "subprocess.Popen"
            ) as popen:
                result = buff_inventory.launch_buff_login_session(Path(tmpdir), detached=True)
            self.assertTrue(result["ok"])
            _args, kwargs = popen.call_args
            self.assertIn(os.pathsep, kwargs["env"]["PYTHONPATH"])
            if os.name == "nt":
                self.assertIn("creationflags", kwargs)
            else:
                self.assertTrue(kwargs["start_new_session"])

            with patch.object(buff_inventory, "check_playwright_available", return_value=(True, "ok")), patch(
                "subprocess.Popen"
            ) as popen_action:
                result_action = buff_actions.open_buff_sell_assist_page(Path(tmpdir))
            self.assertTrue(result_action["ok"])
            _args, kwargs_action = popen_action.call_args
            self.assertIn(os.pathsep, kwargs_action["env"]["PYTHONPATH"])
            if os.name == "nt":
                self.assertIn("creationflags", kwargs_action)
            else:
                self.assertTrue(kwargs_action["start_new_session"])


if __name__ == "__main__":
    unittest.main()
