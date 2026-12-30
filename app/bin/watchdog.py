"""看门狗状态机、独立的探测和倒计时调度。"""

from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from enum import Enum
import json
import logging
import math
import os
from pathlib import Path
import re
import shlex
import subprocess
import threading
import time
from uuid import uuid4

if __package__:
    from .configuration import DEFAULTS, NoEnabledTargets, normalize_config, write_json
else:
    from configuration import DEFAULTS, NoEnabledTargets, normalize_config, write_json


VERSION = "2.0.0"
TZ = timezone(timedelta(hours=8))
log = logging.getLogger("ups-watchdog")
log.addHandler(logging.NullHandler())


class State(str, Enum):
    ONLINE = "ONLINE"
    SUSPECT = "SUSPECT"
    COUNTDOWN = "COUNTDOWN"
    SHUTTING_DOWN = "SHUTTING_DOWN"
    SHUTDOWN_FAILED = "SHUTDOWN_FAILED"
    STOPPED = "STOPPED"


class Conflict(Exception):
    """请求与当前状态冲突。"""


def now_str():
    return datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")


def ping(ip, timeout, stop):
    """探测失败和本机无法执行 ping 必须区分，后者不能作为停电证据。"""
    start = time.monotonic()
    args = ["ping", "-c", "1", "-W", str(timeout), ip]
    try:
        with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              env={**os.environ, "LC_ALL": "C"}) as proc:
            end = start + timeout + 2
            while not stop.is_set():
                try:
                    stdout, stderr = proc.communicate(timeout=0.25)
                    break
                except subprocess.TimeoutExpired:
                    if time.monotonic() >= end:
                        proc.kill()
                        proc.communicate()
                        return {"success": False, "rtt": None, "error": "timeout"}
            else:
                proc.kill()
                proc.communicate()
                return {"success": None, "rtt": None, "error": "已停止"}
    except OSError as exc:
        return {"success": None, "rtt": None, "error": f"ping 不可用：{exc}"}

    output = stdout.decode(errors="replace").strip()
    if proc.returncode:
        return {"success": False if proc.returncode == 1 else None, "rtt": None,
                "error": stderr.decode(errors="replace").strip() or "unreachable",
                "output": output}
    match = re.search(r"time[=<]([0-9.]+)", output)
    rtt = float(match[1]) if match else round((time.monotonic() - start) * 1000, 2)
    return {"success": True, "rtt": rtt, "error": None, "output": output}


def shutdown_command():
    args = shlex.split(os.environ.get("UPS_SHUTDOWN_CMD", "shutdown -h now"))
    if not args or not args[0]:
        raise ValueError("UPS_SHUTDOWN_CMD 不能为空")
    return args


class Watchdog:
    """锁保护配置、状态和文件替换。任何外部命令和等待都在锁外。"""

    def __init__(self, data_dir, *, clock=time.monotonic, probe=None,
                 runner=None, command=None):
        self.directory = Path(data_dir)
        self.directory.mkdir(exist_ok=True, parents=True)
        self.config_path = self.directory / "config.json"
        self.status_path = self.directory / "status.json"
        self.log_path = self.directory / "watchdog.log"
        self.clock = clock
        self.stop = threading.Event()
        self.probe = probe or (lambda ip, timeout: ping(ip, timeout, self.stop))
        self.runner = runner or subprocess.run
        self.command = shutdown_command() if command is None else command

        self.lock = threading.RLock()
        self._rescan = threading.Event()
        self._wake = threading.Event()
        self._generation = 0
        self._signature = None
        self._config = deepcopy(DEFAULTS)
        self._deadline = None
        self._status = {
            "state": State.STOPPED, "running": False, "power_ok": False,
            "countdown_remaining": 0, "countdown_id": None, "manual": False,
            "consecutive_fails": 0, "total_checks": 0, "total_fails": 0,
            "started_at": now_str(), "last_check": None, "last_success": None,
            "last_fail": None, "targets": [], "version": VERSION,
            "message": "请添加监控目标", "config_error": None, "config_revision": 0,
        }
        self.reload()
        self._flush()

    @property
    def state(self):
        return self._status["state"]

    def config(self):
        with self.lock:
            return deepcopy(self._config)

    def status(self):
        with self.lock:
            return deepcopy(self._status)

    def _flush(self):
        try:
            write_json(self.status_path, self._status)
        except OSError:
            log.exception("无法保存 status.json")

    def _transition(self, state, message):
        if self.state != state:
            level = logging.CRITICAL if state == State.COUNTDOWN else logging.INFO
            log.log(level, "%s → %s，%s", self.state.value, state.value, message)
        if state != State.COUNTDOWN:
            self._deadline = None
            self._status.update(countdown_remaining=0, countdown_id=None, manual=False)
        self._status.update(state=state, message=message, running=state != State.STOPPED,
                            power_ok=state in (State.ONLINE, State.SUSPECT))

    def _apply(self, cfg):
        self._status["config_error"] = None
        if cfg != self._config:
            self._generation += 1
            self._config = cfg
            self._status["config_revision"] += 1
            self._status["targets"] = [
                dict(t, success=None, rtt=None, error=None, checked_at=None, consecutive_fails=0)
                for t in cfg["targets"] if t["enabled"]
            ]
            self._status["consecutive_fails"] = 0
            if self.state != State.SHUTDOWN_FAILED:
                self._transition(State.ONLINE, "配置已加载，等待检测")
            self._rescan.set()
            self._wake.set()
        self._flush()

    def _file_signature(self):
        stat = self.config_path.stat()
        return (stat.st_ino, stat.st_mtime_ns, stat.st_size)

    def _save(self, cfg):
        write_json(self.config_path, cfg)
        self._signature = self._file_signature()
        self._apply(cfg)

    def reload(self):
        """外部文件变化时校验整个配置，损坏或不完整的文件不替换有效配置。"""
        with self.lock:
            if self.stop.is_set() or self.state == State.SHUTTING_DOWN:
                return
            try:
                signature = self._file_signature()
                if signature == self._signature:
                    return
                self._signature = signature
                raw = json.loads(self.config_path.read_text("utf-8"))
                cfg = normalize_config(raw, legacy=True)
                # JSON 中的 0/1 与布尔值不同，但 Python 的 == 会认为它们相等。
                if json.dumps(cfg, sort_keys=True) != json.dumps(raw, sort_keys=True):
                    self._save(cfg)
                    log.info("已迁移旧版配置")
                else:
                    self._apply(cfg)
            except (OSError, ValueError, RecursionError) as exc:
                if isinstance(exc, OSError):
                    self._signature = None  # I/O 故障恢复后即使文件未改也要重试。
                if isinstance(exc, NoEnabledTargets) and self.state == State.STOPPED:
                    self._config = exc.config
                    self._status["config_revision"] += 1
                error = "请先添加监控目标" if isinstance(exc, FileNotFoundError) else str(exc)
                if error != self._status["config_error"]:
                    log.warning("未加载配置：%s", error)
                    self._status["config_error"] = error
                    self._flush()

    def update_config(self, edit):
        """将整个读、改、校验、写事务串行化，edit 只修改私有副本。"""
        with self.lock:
            if self.stop.is_set() or self.state == State.SHUTTING_DOWN:
                raise Conflict("关机或停止中，无法修改配置")
            self.reload()
            cfg = deepcopy(self._config)
            edit(cfg)
            self._save(normalize_config(cfg))

    def _begin(self, manual):
        delay = self._config["shutdown_delay"]
        self._deadline = self.clock() + delay
        self._status.update(countdown_remaining=delay, countdown_id=uuid4().hex,
                            manual=manual)
        reason = "手动请求关机" if manual else "连续失败达到阈值，疑似断电"
        self._transition(State.COUNTDOWN, reason)
        self._wake.set()

    def request_shutdown(self):
        with self.lock:
            if self.stop.is_set() or self.state not in (State.ONLINE, State.SUSPECT):
                raise Conflict("当前无法发起关机")
            self._begin(manual=True)
            self._flush()

    def cancel(self, countdown_id=None):
        with self.lock:
            if (self.stop.is_set() or self.state != State.COUNTDOWN
                    or self.clock() >= self._deadline):
                raise Conflict("没有可取消的倒计时")
            if countdown_id is not None and countdown_id != self._status["countdown_id"]:
                raise Conflict("倒计时已变更，请刷新")
            self._generation += 1
            for target in self._status["targets"]:
                target["consecutive_fails"] = 0
            self._status["consecutive_fails"] = 0
            self._transition(State.ONLINE, "已手动取消倒计时，重新计数")
            self._flush()
            self._wake.set()

    def _record(self, results, recovered):
        status = self._status
        status["total_checks"] += 1
        status.update(targets=results, last_check=now_str())
        counts = [r["consecutive_fails"] for r in results]
        # 连续性属于每个 IP。全部达标看最小值，任一达标看最大值。
        streak = (min if self._config["all_must_fail"] else max)(counts)
        status["consecutive_fails"] = streak
        threshold = self._config["failure_threshold"]
        unknown = any(r["success"] is None for r in results)
        if streak:
            status["total_fails"] += 1
            status["last_fail"] = status["last_check"]
        elif not unknown:
            status["last_success"] = status["last_check"]

        if self.state == State.SHUTDOWN_FAILED:
            # 即使命令返回错误也可能已经送达，不能在同一次断电中重试。
            if not streak and not unknown:
                self._transition(State.ONLINE, "市电恢复，重新监控")
        elif status["manual"]:
            pass  # 手动关机与市电无关，仍持续更新检测数据。
        elif streak >= threshold:
            if self.state != State.COUNTDOWN:
                self._begin(manual=False)
        elif recovered:
            # 本轮已经确认恢复，其他目标尚未达标的失败只计数。
            self._transition(State.ONLINE, "已恢复，取消关机倒计时")
        elif unknown:
            self._transition(State.SUSPECT, "探测工具异常，请检查 ping")
        elif streak:
            self._transition(State.SUSPECT, f"网络异常（{streak}/{threshold}）")
        else:
            self._transition(State.ONLINE, "市电正常" if not any(counts) else "部分目标不可达")
            if status["total_checks"] % 5 == 0:
                log.info("检测正常 [%d次] 可达：%s", status["total_checks"],
                         ", ".join(r["ip"] for r in results if r["success"]))
        self._flush()

    def check_once(self, pool):
        with self.lock:
            if self.stop.is_set() or self.state in (State.STOPPED, State.SHUTTING_DOWN):
                return
            generation = self._generation
            targets = deepcopy(self._status["targets"])
            timeout = self._config["ping_timeout"]
            threshold = self._config["failure_threshold"]
        # 即使本轮失败也不可能达标的目标，不应拖延“任一失败”模式下的恢复。
        possible = {t["ip"] for t in targets if t["consecutive_fails"] + 1 >= threshold}
        recovered = False
        pending = {pool.submit(self.probe, t["ip"], timeout): t for t in targets}
        for future in as_completed(pending):
            target = pending[future]
            try:
                result = future.result()
            except Exception as exc:
                result = {"success": None, "error": str(exc)}
            success = result["success"]
            if success:
                possible.discard(target["ip"])
            target.update(success=success, rtt=result.get("rtt"), error=result.get("error"),
                          checked_at=now_str(),
                          consecutive_fails=target["consecutive_fails"] + 1 if success is False else 0)
            with self.lock:
                # 配置变更、手动取消、停止后的旧结果不能重新触发关机。
                if (self.stop.is_set() or generation != self._generation
                        or self.state == State.SHUTTING_DOWN):
                    for job in pending:
                        job.cancel()
                    return
                if (success and self.state == State.COUNTDOWN and not self._status["manual"]
                        and (self._config["all_must_fail"] or not possible)):
                    # 其他目标可能还在等超时，不能为此错过恢复。
                    recovered = True
                    self._status.update(targets=deepcopy(targets), consecutive_fails=0,
                                        last_success=target["checked_at"])
                    self._transition(State.ONLINE, "已恢复，取消关机倒计时")
                    self._flush()
        with self.lock:
            if (not self.stop.is_set() and generation == self._generation
                    and self.state != State.SHUTTING_DOWN):
                self._record(targets, recovered)

    def _probe_loop(self):
        with ThreadPoolExecutor(max_workers=8, thread_name_prefix="ping") as pool:
            while not self.stop.is_set():
                self._rescan.clear()
                start = self.clock()
                self.check_once(pool)
                if self.stop.is_set():
                    return
                with self.lock:
                    interval = 1 if self.state == State.COUNTDOWN else self._config["ping_interval"]
                self._rescan.wait(max(0, start + interval - self.clock()))

    def tick(self):
        """单调时钟决定唯一提交点。提交后拒绝第二次请求和取消。"""
        with self.lock:
            if self.stop.is_set() or self.state != State.COUNTDOWN:
                return
            remaining = math.ceil(self._deadline - self.clock())
            if remaining > 0:
                if remaining != self._status["countdown_remaining"]:
                    self._status["countdown_remaining"] = remaining
                    self._flush()
                return
            self._generation += 1
            self._transition(State.SHUTTING_DOWN, "正在同步磁盘并关机")
            self._flush()

        if self.stop.is_set():
            return
        try:
            self.runner(["sync"], check=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as exc:
            log.error("sync 失败，仍请求系统正常关机：%s", exc)
        if self.stop.is_set():
            return
        try:
            self.runner(self.command, check=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            log.error("关机命令失败：%s", exc)
            with self.lock:
                self._transition(State.SHUTDOWN_FAILED, "关机命令失败，请检查日志。等待市电恢复")
                self._flush()
                self._rescan.set()
        else:
            with self.lock:
                self._status["message"] = "已提交关机命令"
                self._flush()

    def run(self):
        worker = threading.Thread(target=self._probe_loop, name="probe")
        worker.start()
        try:
            while not self.stop.is_set():
                self._wake.clear()
                self.reload()
                self.tick()
                with self.lock:
                    # 与实际到期时间对齐，不累积调度和 I/O 耗时。
                    remaining = self._status["countdown_remaining"]
                    wait = self._deadline - self.clock() - remaining + 1 if remaining else 1
                self._wake.wait(max(0, min(1, wait)))
        finally:
            self.stop.set()
            self._rescan.set()
            worker.join()
            with self.lock:
                self._transition(State.STOPPED, "守护进程已停止")
                self._flush()
