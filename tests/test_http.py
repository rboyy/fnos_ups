"""只在回环接口上测试 HTTP。子进程只看得到测试目录里的命令替身。"""

from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from app.bin.main import make_server
from app.bin.configuration import write_json
from app.bin.watchdog import Watchdog


ROOT = Path(__file__).resolve().parents[1]
IP = "192.0.2.1"


class HttpTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        write_json(self.directory / "config.json", {"targets": [IP]})
        self.clock = Mock(return_value=100.0)
        self.runner = Mock()
        self.probe = Mock(return_value={"success": True, "rtt": 1.2, "error": None})
        self.wd = Watchdog(self.directory, clock=self.clock, probe=self.probe,
                           runner=self.runner, command=["test-only"])
        self.server = make_server(self.wd, ("127.0.0.1", 0))
        http = threading.Thread(target=self.server.serve_forever, args=(0.02,))
        http.start()
        self.addCleanup(self.runner.assert_not_called)
        self.addCleanup(self.server.server_close)
        self.addCleanup(http.join)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, body=None, status=200, **headers):
        if body is not None and not isinstance(body, bytes):
            body = json.dumps(body).encode()
            headers.setdefault("Content-Type", "application/json")
        conn = HTTPConnection(*self.server.server_address, timeout=4)
        try:
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            data = response.read()
            if isinstance(status, tuple):
                self.assertIn(response.status, status)
                return response.status
            self.assertEqual(response.status, status, (method, path, data[:200]))
            if response.getheader("Content-Type").startswith("application/json"):
                return json.loads(data)
            return data.decode()
        finally:
            conn.close()

    def test_static_and_logs(self):
        self.assertIn("UPS 看门狗", self.request("GET", "/"))
        self.assertIn("/api/status", self.request("GET", "/static/js/app.js"))
        self.assertIn("status-bar", self.request("GET", "/static/css/style.css"))
        self.request("GET", "/static/../bin/main.py", status=404)
        self.wd.log_path.write_text("one\ntwo\nthree\n")
        self.assertEqual(self.request("GET", "/api/logs?lines=2"),
                         {"lines": ["two", "three"], "total": 3})
        self.request("GET", "/api/logs?lines=bad", status=400)
        self.request("POST", "/api/logs/clear", {})
        self.assertEqual(self.request("GET", "/api/logs")["lines"], [])

    def test_config_api_immediate_reload_and_status_file(self):
        cfg = self.request("GET", "/api/config")
        self.assertEqual(cfg["targets"][0]["ip"], IP)
        self.request("PUT", "/api/config", {"all_must_fail": False, "shutdown_delay": 0})
        self.assertIs(self.wd.config()["all_must_fail"], False)
        self.assertEqual(self.wd.config()["shutdown_delay"], 0)
        status = self.request("GET", "/api/status")
        self.assertEqual(status["state"], "ONLINE")
        self.assertEqual(status, json.loads(self.wd.status_path.read_text()))
        self.assertEqual(self.wd.config(), json.loads(self.wd.config_path.read_text()))
        self.request("PUT", "/api/config", {"targets": []}, 400)
        self.request("PUT", "/api/config", {"failure_threshold": 100}, 400)
        self.request("PUT", "/api/config", {"shutdown_command": "fake-only"}, 400)
        self.request("PUT", "/api/config", {"all_must_fail": 1}, 400)
        self.assertEqual(self.wd.config()["failure_threshold"], cfg["failure_threshold"])
        self.assertEqual(self.wd.config()["targets"], cfg["targets"])

    def test_target_endpoints(self):
        self.request("POST", "/api/targets", {"ip": "not an ip"}, 400)
        self.request("POST", "/api/targets", {"ip": IP}, 409)
        self.request("POST", f"/api/targets/{IP}/toggle", {}, 400)
        self.request("DELETE", f"/api/targets/{IP}", status=400)
        self.request("POST", "/api/targets", {"ip": "192.0.2.2", "name": "路由器"})
        reply = self.request("POST", f"/api/targets/{IP}/ping", {})
        self.assertTrue(reply["ok"])
        self.assertEqual(reply["rtt"], 1.2)
        self.probe.assert_called_once_with(IP, 3)
        self.assertEqual(self.wd.status()["total_checks"], 0)
        self.request("POST", "/api/targets/192.0.2.5/ping", {}, 404)
        self.request("POST", "/api/targets/oops/ping", {}, 400)
        self.request("POST", f"/api/targets/{IP}/toggle", {})
        self.assertFalse(self.wd.config()["targets"][0]["enabled"])
        self.request("DELETE", f"/api/targets/{IP}")
        self.request("DELETE", f"/api/targets/{IP}", status=404)
        self.assertEqual([t["ip"] for t in self.wd.config()["targets"]], ["192.0.2.2"])

    def test_disabled_legacy_list_can_be_repaired_via_web(self):
        write_json(self.wd.config_path, {"targets": [{"ip": IP, "enabled": False}],
                                         "failure_threshold": 20})
        self.server.watchdog = Watchdog(self.directory, probe=self.probe, runner=self.runner,
                                        command=["test-only"])
        self.assertEqual(self.request("GET", "/api/status")["state"], "STOPPED")
        self.assertFalse(self.request("GET", "/api/config")["targets"][0]["enabled"])
        self.request("POST", f"/api/targets/{IP}/toggle", {})
        self.assertEqual(self.request("GET", "/api/status")["state"], "ONLINE")
        self.assertEqual(self.request("GET", "/api/config")["failure_threshold"], 20)

    def test_legacy_and_current_cancel_paths_keep_monitoring(self):
        self.request("POST", "/api/shutdown", {}, 400)
        self.request("POST", "/api/shutdown/cancel", {}, 409)
        self.request("POST", "/api/shutdown", {"confirm": "SHUTDOWN"})
        self.request("POST", "/api/shutdown", {"confirm": "SHUTDOWN"}, 409)
        self.clock.return_value += 1
        self.wd.tick()
        status = self.request("GET", "/api/status")
        self.assertEqual(status["state"], "COUNTDOWN")
        self.assertEqual(status["countdown_remaining"], 29)
        self.assertEqual(status, json.loads(self.wd.status_path.read_text()))
        self.request("POST", "/api/countdown/cancel", {}, 400)
        self.request("POST", "/api/countdown/cancel", {"countdown_id": "stale"}, 409)
        self.request("POST", "/api/countdown/cancel", {"countdown_id": status["countdown_id"]})
        self.assertTrue(self.request("GET", "/api/status")["running"])
        self.request("POST", "/api/shutdown", {"confirm": "SHUTDOWN"})
        self.request("POST", "/api/shutdown/cancel", {})
        self.assertFalse(self.wd.stop.is_set())
        self.clock.return_value += 60
        self.wd.tick()
        self.assertEqual(self.request("GET", "/api/status")["state"], "ONLINE")

    def test_invalid_body_and_origin(self):
        self.request("POST", "/api/shutdown", {"confirm": "SHUTDOWN"}, 403,
                     Origin="https://elsewhere.invalid")
        self.request("POST", "/api/shutdown", {"confirm": "SHUTDOWN"}, 403,
                     **{"Sec-Fetch-Site": "cross-site"})
        self.request("POST", "/api/shutdown", b"{}", 415)
        self.request("PUT", "/api/config", b"{", 400, **{"Content-Type": "application/json"})
        self.request("PUT", "/api/config", ["bad"], 400)
        self.request("PUT", "/api/config", status=413, **{"Content-Length": "65537"})
        self.assertEqual(self.wd.state, "ONLINE")

    def test_concurrent_updates_and_duplicate_requests(self):
        def add(n):
            self.request("POST", "/api/targets", {"ip": f"192.0.2.{n}"})

        def shutdown(_):
            return self.request("POST", "/api/shutdown", {"confirm": "SHUTDOWN"},
                                status=(200, 409)) == 200

        with ThreadPoolExecutor(max_workers=5) as pool:
            list(pool.map(add, range(2, 20)))
            self.assertEqual(len(self.wd.config()["targets"]), 19)
            self.assertEqual(self.wd.config(), json.loads(self.wd.config_path.read_text()))
            self.assertEqual(sum(pool.map(shutdown, range(10))), 1)
        self.assertEqual(self.wd.state, "COUNTDOWN")

    def test_failed_persistence_does_not_publish_config(self):
        before = self.wd.config()
        with patch("app.bin.watchdog.write_json", side_effect=OSError("disk full")), \
             self.assertLogs("ups-watchdog", "ERROR"):
            self.request("PUT", "/api/config", {"failure_threshold": 10}, 500)
        self.assertEqual(self.wd.config(), before)
        self.assertEqual(json.loads(self.wd.config_path.read_text()), before)


class ProcessTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(temp.cleanup)
        self.directory = d = Path(temp.name)
        self.commands = d / "commands"
        # 完全替换 PATH。即使命令配置意外回退也只能执行此处的替身。
        for name in ("ping", "sync", "shutdown", "fake-off"):
            tool = d / name
            tool.write_text(f"#!{sys.executable}\n" + """
from pathlib import Path
import sys
here = Path(__file__).parent
name = Path(__file__).name
if name == "ping":
    if (here / "slow").exists():
        import time
        (here / "probing").touch()
        time.sleep(20)
    if (here / "online").exists():
        print("reply time=1.2 ms")
        sys.exit(0)
    sys.exit(1)
with (here / "commands").open("a") as f:
    print(name, *sys.argv[1:], file=f)
""")
            tool.chmod(0o700)

    def launch(self, delay):
        d = self.directory
        write_json(d / "config.json", {"targets": [IP], "failure_threshold": 1,
                                       "ping_interval": 300, "shutdown_delay": delay})
        env = {"PATH": str(d), "WEB_PORT": "0", "WEB_HOST": "127.0.0.1",
               "UPS_DATA_DIR": str(d), "UPS_SHUTDOWN_CMD": "fake-off test"}
        self.proc = subprocess.Popen([sys.executable, "-B", str(ROOT / "app/bin/main.py")],
                                     env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.addCleanup(self.cleanup_process)

    def cleanup_process(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.communicate(timeout=4)

    def wait_status(self, condition, timeout=5):
        end = time.monotonic() + timeout
        path = self.directory / "status.json"
        while time.monotonic() < end:
            if self.proc.poll() is not None:
                self.fail(self.proc.communicate()[0].decode())
            if path.exists():
                status = json.loads(path.read_text())
                if condition(status):
                    return status
            time.sleep(0.02)
        self.fail(path.read_text() if path.exists() else "status.json 未创建")

    def terminate(self):
        self.proc.send_signal(signal.SIGTERM)
        self.assertEqual(self.proc.wait(timeout=4), 0)
        status = json.loads((self.directory / "status.json").read_text())
        self.assertEqual(status["state"], "STOPPED")
        self.assertFalse(status["running"])
        self.assertEqual(status["countdown_remaining"], 0)
        self.assertFalse((self.directory / "app.pid").exists())

    def test_sigterm_interrupts_countdown_and_cleans_pid(self):
        self.launch(120)
        self.wait_status(lambda s: s["state"] == "COUNTDOWN" and s["countdown_remaining"] == 119)
        self.terminate()
        self.assertFalse(self.commands.exists())

    def test_sigterm_interrupts_a_blocked_probe(self):
        (self.directory / "slow").touch()
        self.launch(30)
        self.wait_status(lambda s: (self.directory / "probing").exists())
        self.terminate()
        self.assertFalse(self.commands.exists())

    def test_recheck_during_countdown_despite_long_normal_interval(self):
        self.launch(10)
        self.wait_status(lambda s: s["state"] == "COUNTDOWN")
        (self.directory / "online").touch()
        self.wait_status(lambda s: s["state"] == "ONLINE" and s["total_checks"] >= 2)
        self.terminate()
        self.assertFalse(self.commands.exists())

    def test_injected_command_runs_once_after_sync(self):
        self.launch(1)
        self.wait_status(lambda s: s["state"] == "COUNTDOWN")
        self.assertFalse(self.commands.exists())
        self.wait_status(lambda s: s["message"] == "已提交关机命令")
        self.terminate()
        self.assertEqual(self.commands.read_text().splitlines(), ["sync", "fake-off test"])
