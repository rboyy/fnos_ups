"""在仓库临时目录重放安装向导回调，不启动 fnOS 服务。"""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from app.bin.watchdog import VERSION


ROOT = Path(__file__).resolve().parents[1]


class InstallTest(unittest.TestCase):
    def test_version_and_wizard_compatibility(self):
        manifest = dict(line.split("=", 1) for line in (ROOT / "manifest").read_text().splitlines())
        self.assertEqual(next(v.strip() for k, v in manifest.items() if k.strip() == "version"), VERSION)
        self.assertEqual(VERSION, "2.0.0")
        self.assertIn("v" + VERSION, (ROOT / "app/www/index.html").read_text())
        wizard = json.loads((ROOT / "wizard/install").read_text())
        fields = {item["field"]: item["initValue"] for step in wizard for item in step["items"]
                  if "field" in item}
        with tempfile.TemporaryDirectory(dir=ROOT) as directory:
            env = {"TRIM_APPDEST": str(ROOT / "app"), "TRIM_PKGVAR": directory,
                   "PATH": os.environ["PATH"], **fields}
            subprocess.run([ROOT / "cmd/install_init"], check=True, env=env)
            path = Path(directory) / "data/config.json"
            callback = [ROOT / "cmd/install_callback"]
            env["wizard_default_target_name"] = "小明的 '路由器'"
            subprocess.run(callback, check=True, env=env)
            cfg = json.loads(path.read_text())
            self.assertEqual(cfg["targets"], [{"name": env["wizard_default_target_name"],
                                              "ip": fields["wizard_default_target"], "enabled": True}])
            self.assertEqual(cfg["failure_threshold"], 6)
            self.assertTrue(cfg["all_must_fail"])
            for field, value in [("wizard_default_target", "bad"), ("wizard_default_target", ""),
                                 ("wizard_failure_threshold", "0"), ("wizard_ping_interval", "301")]:
                with self.subTest(field=field, value=value):
                    failed = subprocess.run(callback, env={**env, field: value}, capture_output=True)
                    self.assertNotEqual(failed.returncode, 0)
                    self.assertEqual(json.loads(path.read_text()), cfg)
