"""离线测试。所有探测、时钟和命令均由测试控制。"""

from concurrent.futures import ThreadPoolExecutor
from itertools import product
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, call, patch

from app.bin.configuration import DEFAULTS, normalize_config, write_json
from app.bin.watchdog import Conflict, State, Watchdog, ping, shutdown_command


A, B, C = "192.0.2.1", "192.0.2.2", "192.0.2.3"


def result(ok):
    return {"success": ok, "rtt": 2.5 if ok else None, "error": None if ok else "timeout"}


class WatchdogTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.path = self.directory / "config.json"
        self.clock = Mock(return_value=100.0)
        self.runner = Mock()
        self.probe = Mock()
        self.pool = ThreadPoolExecutor(max_workers=4)
        self.addCleanup(self.pool.shutdown)

    def start(self, **overrides):
        cfg = dict(DEFAULTS, targets=[A, B, {"ip": C, "enabled": False}], failure_threshold=2)
        write_json(self.path, {**cfg, **overrides})
        self.wd = Watchdog(self.directory, clock=self.clock, probe=self.probe,
                           runner=self.runner, command=["fake-off"])
        return self.wd

    def check(self, a, b=True):
        values = {A: a, B: b}
        self.probe.side_effect = lambda ip, _: result(values[ip])
        self.wd.check_once(self.pool)
        return self.wd.status()

    def advance(self, seconds):
        self.clock.return_value += seconds
        self.wd.tick()
        return self.wd.status()

    def test_jitter_and_recovery_no_serious_log(self):
        wd = self.start()
        with self.assertLogs("ups-watchdog", level="INFO") as logs:
            first = self.check(False, False)
            self.assertEqual(first["state"], "SUSPECT")
            self.assertEqual(first["consecutive_fails"], 1)
            self.assertTrue(first["power_ok"])
            self.assertEqual(first["total_fails"], 1)
            self.assertEqual(len(first["targets"]), 2)
            self.assertEqual(first["targets"][0]["error"], "timeout")
            self.assertIsNone(first["targets"][0]["rtt"])
            self.assertIsNotNone(first["targets"][0]["checked_at"])
            recovered = self.check(True, True)
        self.assertEqual(wd.state, State.ONLINE)
        self.assertEqual(recovered["targets"][0]["rtt"], 2.5)
        self.assertEqual(recovered["consecutive_fails"], 0)
        self.assertEqual(recovered["total_checks"], 2)
        self.assertEqual(recovered["total_fails"], 1)
        self.assertTrue(all(record.levelname == "INFO" for record in logs.records))
        self.assertNotIn(C, [c.args[0] for c in self.probe.call_args_list])
        self.runner.assert_not_called()

    def test_all_requires_each_target_and_cancels_on_one_recovery(self):
        wd = self.start()
        self.check(False, True)
        partial = self.check(False, False)
        self.assertEqual([t["consecutive_fails"] for t in partial["targets"]], [2, 1])
        self.assertEqual(wd.state, "SUSPECT")
        with self.assertLogs("ups-watchdog", level="CRITICAL") as logs:
            countdown = self.check(False, False)
            self.check(False, False)
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(countdown["state"], "COUNTDOWN")
        self.assertFalse(countdown["power_ok"])
        self.assertEqual(countdown["countdown_remaining"], 30)
        self.advance(29.9)
        self.check(False, True)
        self.assertEqual(wd.state, "ONLINE")
        self.assertEqual(self.advance(100)["countdown_remaining"], 0)
        self.runner.assert_not_called()

    def test_any_counts_per_ip_and_requires_last_trigger_to_clear(self):
        wd = self.start(all_must_fail=False)
        self.check(False, True)
        self.check(True, False)
        self.assertEqual(wd.state, "SUSPECT")
        self.assertEqual(self.check(True, False)["state"], "COUNTDOWN")
        self.check(False, False)
        self.check(False, True)
        self.assertEqual(wd.state, "COUNTDOWN")
        self.check(True, True)
        self.assertEqual(wd.state, "ONLINE")
        self.advance(30)
        self.runner.assert_not_called()

    def test_every_two_target_three_round_sequence(self):
        # 直接按最近两轮的布尔值判定，交叉检验连续计数实现。
        for all_must_fail in (True, False):
            policy = all if all_must_fail else any
            for history in product(list(product([True, False], repeat=2)), repeat=3):
                with self.subTest(policy=policy.__name__, history=history):
                    self.start(all_must_fail=all_must_fail, failure_threshold=2)
                    previous = (True, True)
                    active_id = None
                    for online in history:
                        status = self.check(*online)
                        reached = policy(not before and not now for before, now in zip(previous, online))
                        if reached:
                            self.assertEqual(status["state"], "COUNTDOWN")
                            if active_id:
                                self.assertEqual(status["countdown_id"], active_id)
                        elif active_id or not policy(not ok for ok in online):
                            self.assertEqual(status["state"], "ONLINE")
                        else:
                            self.assertEqual(status["state"], "SUSPECT")
                        previous = online
                        active_id = status["countdown_id"]
        self.runner.assert_not_called()

    def test_full_delay_status_file_and_only_one_shutdown(self):
        wd = self.start(failure_threshold=1, shutdown_delay=120)
        self.check(False, False)
        for second in range(1, 120):
            status = self.advance(1)
            self.assertEqual(status["countdown_remaining"], 120 - second)
            self.assertEqual(json.loads(wd.status_path.read_text()), status)
        self.advance(0.999)
        self.runner.assert_not_called()
        self.clock.return_value = 220
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(lambda _: wd.tick(), range(12)))
        self.assertEqual(wd.state, "SHUTTING_DOWN")
        self.assertEqual(wd.status()["countdown_remaining"], 0)
        with self.assertRaises(Conflict):
            wd.request_shutdown()
        with self.assertRaises(Conflict):
            wd.cancel()
        self.check(False, False)
        self.advance(120)
        self.assertEqual(self.runner.call_args_list, [
            call(["sync"], check=True, timeout=10), call(["fake-off"], check=True, timeout=30)
        ])

    def test_cancel_resets_and_rearms_without_stopping(self):
        wd = self.start()
        self.check(False, False)
        first_id = self.check(False, False)["countdown_id"]
        wd.cancel(first_id)
        self.assertFalse(wd.stop.is_set())
        self.assertEqual(wd.state, "ONLINE")
        self.advance(60)
        self.assertEqual(self.check(False, False)["state"], "SUSPECT")
        second_id = self.check(False, False)["countdown_id"]
        self.assertNotEqual(second_id, first_id)
        with self.assertRaises(Conflict):
            wd.cancel(first_id)
        self.assertEqual(wd.state, "COUNTDOWN")
        self.runner.assert_not_called()

    def test_manual_shutdown_not_overridden_by_online_ping(self):
        wd = self.start(shutdown_delay=15)
        wd.request_shutdown()
        with self.assertRaises(Conflict):
            wd.request_shutdown()
        self.check(True, True)
        self.advance(14)
        self.runner.assert_not_called()
        self.advance(1)
        self.assertEqual(self.runner.call_count, 2)

    def test_zero_delay_stop_during_sync_suppresses_shutdown(self):
        wd = self.start(shutdown_delay=0, failure_threshold=1)
        self.runner.side_effect = lambda *a, **kw: wd.stop.set()
        self.check(False, False)
        wd.tick()
        self.runner.assert_called_once_with(["sync"], check=True, timeout=10)

    def test_failed_command_does_not_repeat(self):
        wd = self.start(shutdown_delay=0, failure_threshold=1)
        self.check(False, False)
        self.runner.side_effect = [None, subprocess.CalledProcessError(1, "fake-off")]
        with self.assertLogs("ups-watchdog", level="ERROR"):
            wd.tick()
        self.assertIn("失败", wd.status()["message"])
        self.assertEqual(wd.state, "SHUTDOWN_FAILED")
        self.check(False, False)
        wd.tick()
        self.assertEqual(self.runner.call_count, 2)
        with self.assertRaises(Conflict):
            wd.request_shutdown()
        self.check(True, False)
        self.assertEqual(wd.state, "ONLINE")
        self.check(False, False)
        self.assertEqual(wd.state, "COUNTDOWN")

    def test_recovery_beats_a_slow_unrelated_target(self):
        for all_must_fail in (True, False):
            with self.subTest(all_must_fail=all_must_fail):
                wd = self.start(all_must_fail=all_must_fail)
                for _ in range(2):
                    self.check(False, not all_must_fail)
                self.assertEqual(wd.state, "COUNTDOWN")
                recovered, release = threading.Event(), threading.Event()

                def probe(ip, timeout):
                    if ip == B:
                        release.wait(3)
                        return result(False)
                    return result(True)

                self.probe.side_effect = probe
                with patch.object(wd, "_flush", side_effect=recovered.set):
                    worker = threading.Thread(target=wd.check_once, args=(self.pool,))
                    worker.start()
                    try:
                        self.assertTrue(recovered.wait(2))
                        self.assertEqual(wd.state, "ONLINE")
                        self.assertTrue(wd.status()["targets"][0]["success"])
                        self.advance(31)
                        self.runner.assert_not_called()
                    finally:
                        release.set()
                        worker.join(3)

    def test_stop_before_expiry_never_syncs(self):
        wd = self.start()
        wd.request_shutdown()
        wd.stop.set()
        self.advance(30)
        self.runner.assert_not_called()

    def test_sync_failure_is_logged_but_still_requests_orderly_shutdown(self):
        wd = self.start(shutdown_delay=0)
        wd.request_shutdown()
        self.runner.side_effect = [subprocess.TimeoutExpired("sync", 10), None]
        with self.assertLogs("ups-watchdog", "ERROR"):
            wd.tick()
        self.assertEqual(self.runner.call_args_list[-1].args[0], ["fake-off"])
        self.assertEqual(wd.state, "SHUTTING_DOWN")

    def test_local_probe_error_is_not_power_loss(self):
        wd = self.start(failure_threshold=1)
        self.probe.side_effect = FileNotFoundError("no probe")
        wd.check_once(self.pool)
        self.assertEqual(wd.state, "SUSPECT")
        self.assertEqual(wd.status()["consecutive_fails"], 0)
        self.assertIn("no probe", wd.status()["targets"][0]["error"])
        self.advance(90)
        self.runner.assert_not_called()

    def test_reload_rejects_invalid_then_discards_old_countdown(self):
        wd = self.start(failure_threshold=1)
        self.check(False, False)
        saved = wd.config()
        self.path.write_text("{")
        wd.reload()
        self.assertEqual(wd.config(), saved)
        self.assertEqual(wd.state, "COUNTDOWN")
        self.assertTrue(wd.status()["config_error"])
        write_json(self.path, {"targets": [B]})
        wd.reload()
        self.assertEqual(wd.state, "ONLINE")
        self.assertIsNone(wd.status()["config_error"])
        self.assertEqual([t["ip"] for t in wd.status()["targets"]], [B])
        self.advance(60)
        self.runner.assert_not_called()

    def test_reload_during_ping_does_not_use_stale_results(self):
        wd = self.start(failure_threshold=1)
        started, release = threading.Event(), threading.Event()

        def slow(ip, timeout):
            started.set()
            release.wait(3)
            return result(False)

        self.probe.side_effect = slow
        worker = threading.Thread(target=wd.check_once, args=(self.pool,))
        worker.start()
        try:
            self.assertTrue(started.wait(2))
            wd.update_config(lambda cfg: cfg.update(targets=[C]))
        finally:
            release.set()
            worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(wd.status()["total_checks"], 0)
        self.assertEqual(wd.status()["targets"][0]["ip"], C)
        self.assertEqual(wd.state, "ONLINE")

    def test_legacy_config_migrates_in_place_and_does_not_replay_status(self):
        write_json(self.path, {"targets": [A, {"ip": B, "name": "旧目标", "enabled": 0}],
                               "all_must_fail": "false", "failure_threshold": "3"})
        write_json(self.directory / "status.json", {"state": "COUNTDOWN", "countdown_remaining": 0})
        wd = Watchdog(self.directory, probe=self.probe, runner=self.runner, command=["fake"])
        cfg = wd.config()
        self.assertEqual(cfg["targets"][0], {"ip": A, "name": A, "enabled": True})
        self.assertEqual(cfg["targets"][1], {"ip": B, "name": "旧目标", "enabled": False})
        self.assertIs(cfg["all_must_fail"], False)
        self.assertEqual(cfg["failure_threshold"], 3)
        self.assertEqual(cfg["shutdown_delay"], 30)
        self.assertEqual(json.loads(self.path.read_text()), cfg)
        wd.tick()
        self.assertEqual(wd.state, "ONLINE")
        self.runner.assert_not_called()

    def test_bad_config_start_waits_for_repair(self):
        wd = self.start(targets=["not-an-ip"])
        self.assertEqual(wd.state, "STOPPED")
        wd.check_once(self.pool)
        self.probe.assert_not_called()
        self.assertTrue(wd.status()["config_error"])
        write_json(self.path, {"targets": [A]})
        wd.reload()
        self.assertEqual(wd.state, "ONLINE")

    def test_illegal_config_and_bounds(self):
        for patch_data in [
            {"targets": []}, {"targets": [A, A]}, {"targets": [42]},
            {"targets": [{"ip": A, "enabled": False}]}, {"targets": ["999.1.1.1"]},
            {"targets": [""]}, {"targets": ["router"]}, {"targets": ["-x"]},
            {"all_must_fail": "false"}, {"failure_threshold": True},
            {"failure_threshold": 0}, {"failure_threshold": 61}, {"failure_threshold": 2.2},
            {"ping_interval": 2}, {"ping_interval": 301}, {"ping_timeout": 0},
            {"ping_timeout": 11}, {"shutdown_delay": -1}, {"shutdown_delay": 121},
        ]:
            with self.subTest(patch_data), self.assertRaises(ValueError):
                normalize_config({"targets": [A], **patch_data})
        cfg = normalize_config({"targets": ["2001:db8::1"], "failure_threshold": 60,
                                "shutdown_delay": 0, "ping_interval": 3, "ping_timeout": 10})
        self.assertEqual(cfg["targets"][0]["ip"], "2001:db8::1")

    def test_shutdown_command_defaults_and_injection(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(shutdown_command(), ["shutdown", "-h", "now"])
            os.environ["UPS_SHUTDOWN_CMD"] = 'fake-tool "a b"'
            self.assertEqual(shutdown_command(), ["fake-tool", "a b"])
            os.environ["UPS_SHUTDOWN_CMD"] = ""
            with self.assertRaises(ValueError):
                shutdown_command()

    @patch("app.bin.watchdog.subprocess.Popen")
    def test_ping_parses_rtt_and_handles_command_errors(self, popen):
        proc = popen.return_value.__enter__.return_value
        proc.communicate.return_value = (b"reply time=0.85 ms", b"")
        proc.returncode = 0
        self.assertEqual(ping(A, 3, threading.Event())["rtt"], 0.85)
        proc.returncode = 1
        self.assertIs(ping(A, 3, threading.Event())["success"], False)
        popen.side_effect = FileNotFoundError("missing")
        self.assertIsNone(ping(A, 3, threading.Event())["success"])
