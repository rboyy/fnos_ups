#!/usr/bin/env python3
"""UPS 看门狗入口和同源 Web 管理界面。导入模块不会接触运行数据。"""

from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import signal
import sys
import threading
from urllib.parse import parse_qs, unquote, urlsplit

if __package__:
    from .configuration import DEFAULTS, normalize_ip
    from .watchdog import Conflict, VERSION, Watchdog, log
else:
    from configuration import DEFAULTS, normalize_ip
    from watchdog import Conflict, VERSION, Watchdog, log


WEB_DIR = Path(__file__).resolve().parents[1] / "www"
STATIC = {
    "": ("index.html", "text/html"),
    "/static/index.html": ("index.html", "text/html"),
    "/static/css/style.css": ("css/style.css", "text/css"),
    "/static/js/app.js": ("js/app.js", "application/javascript"),
}


class APIError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class Handler(BaseHTTPRequestHandler):
    timeout = 10

    def log_message(self, fmt, *args):
        pass

    def _send(self, status, data, mime="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, data, status=200):
        self._send(status, json.dumps(data, ensure_ascii=False).encode())

    def _read_body(self):
        origin = self.headers.get("Origin")
        if origin:
            url = urlsplit(origin)
            if url.scheme not in ("http", "https") or url.netloc != self.headers.get("Host"):
                raise APIError(403, "拒绝跨站请求")
        if self.headers.get("Sec-Fetch-Site", "none") not in ("same-origin", "none"):
            raise APIError(403, "拒绝跨站请求")
        if "Transfer-Encoding" in self.headers or len(self.headers.get_all("Content-Length", [])) > 1:
            raise ValueError("不支持此请求格式")
        length = int(self.headers.get("Content-Length", 0))
        if length < 0 or length > 65536:
            raise APIError(413, "请求长度超出限制")
        if not length:
            return {}
        if self.headers.get_content_type() != "application/json":
            raise APIError(415, "请使用 application/json")
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, RecursionError):
            raise ValueError("JSON 格式错误") from None
        if not isinstance(body, dict):
            raise ValueError("请求体必须为 JSON 对象")
        return body

    def _logs(self, query):
        count = int(parse_qs(query).get("lines", ["100"])[0])
        if count < 1:
            raise ValueError("lines 必须为正数")
        lines = deque(maxlen=min(count, 500))
        total = 0
        try:
            with self.server.watchdog.log_path.open(encoding="utf-8", errors="replace") as stream:
                for total, line in enumerate(stream, 1):
                    lines.append(line.rstrip("\n"))
        except FileNotFoundError:
            pass
        return {"lines": list(lines), "total": total}

    def _api(self, method, path, query):
        wd = self.server.watchdog
        if method == "GET":
            if path == "/api/status":
                return wd.status()
            if path == "/api/config":
                return wd.config()
            if path == "/api/logs":
                return self._logs(query)
            raise APIError(404, "未找到接口")

        body = self._read_body()
        if method == "PUT" and path == "/api/config":
            if not body or body.keys() - DEFAULTS.keys():
                raise ValueError("请提交有效的配置字段")
            wd.update_config(lambda cfg: cfg.update(body))
            return {"ok": True, "message": "配置已保存"}

        if method == "POST":
            if path == "/api/shutdown":
                if body.get("confirm") != "SHUTDOWN":
                    raise ValueError("需确认关机")
                wd.request_shutdown()
                return {"ok": True, "message": "已开始关机倒计时"}
            if path in ("/api/shutdown/cancel", "/api/countdown/cancel"):
                if path == "/api/countdown/cancel" and not body.get("countdown_id"):
                    raise ValueError("请提供当前 countdown_id")
                wd.cancel(body.get("countdown_id"))
                return {"ok": True, "message": "已取消倒计时，继续监控"}
            if path == "/api/logs/clear":
                wd.log_path.write_text("", "utf-8")
                return {"ok": True}
            if path == "/api/targets":
                ip = normalize_ip(body.get("ip"))

                def add(cfg):
                    if any(t["ip"] == ip for t in cfg["targets"]):
                        raise Conflict(f"{ip} 已存在")
                    cfg["targets"].append({"ip": ip, "name": body.get("name", ip)})

                wd.update_config(add)
                return {"ok": True, "message": f"已添加 {ip}"}

        parts = path.split("/")
        if parts[:3] == ["", "api", "targets"] and len(parts) in (4, 5):
            ip = normalize_ip(unquote(parts[3]))
            if method == "POST" and parts[4:] == ["ping"]:
                cfg = wd.config()
                if not any(t["ip"] == ip for t in cfg["targets"]):
                    raise APIError(404, "未找到目标")
                result = wd.probe(ip, cfg["ping_timeout"])
                return {"ok": bool(result["success"]), "output": result.get("output", ""),
                        "error": result.get("error"), "rtt": result.get("rtt")}

            def edit(cfg):
                for target in cfg["targets"]:
                    if target["ip"] == ip:
                        if method == "DELETE":
                            cfg["targets"].remove(target)
                        else:
                            target["enabled"] = not target["enabled"]
                        return
                raise APIError(404, "未找到目标")

            if method == "DELETE" and len(parts) == 4:
                wd.update_config(edit)
                return {"ok": True, "message": f"已删除 {ip}"}
            if method == "POST" and parts[4:] == ["toggle"]:
                wd.update_config(edit)
                return {"ok": True, "message": f"已切换 {ip} 的监控状态"}
        raise APIError(404, "未找到接口")

    def _handle(self):
        try:
            url = urlsplit(self.path)
            path = url.path.rstrip("/")
            if self.command == "GET" and path in STATIC:
                name, mime = STATIC[path]
                return self._send(200, (WEB_DIR / name).read_bytes(), mime)
            self._json(self._api(self.command, path, url.query))
        except (APIError, ValueError, Conflict) as exc:
            code = 409 if isinstance(exc, Conflict) else getattr(exc, "code", 400)
            self._json({"error": str(exc)}, code)
        except (ConnectionError, TimeoutError):
            pass
        except OSError:
            log.exception("读写文件失败")
            self._json({"error": "读写文件失败"}, 500)

    do_GET = do_POST = do_PUT = do_DELETE = _handle


def make_server(watchdog, address):
    server = ThreadingHTTPServer(address, Handler)
    server.watchdog = watchdog
    return server


def main():
    directory = Path(os.environ.get("UPS_DATA_DIR", "/vol2/@appdata/ups-watchdog/data"))
    directory.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO, format="[%(asctime)s] %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[logging.FileHandler(directory / "watchdog.log", encoding="utf-8"),
                  logging.StreamHandler(sys.stdout)],
    )
    wd = Watchdog(directory)
    pid_path = directory / "app.pid"
    address = (os.environ.get("WEB_HOST", "0.0.0.0"), int(os.environ.get("WEB_PORT", 5080)))

    def shutdown(signum, frame):
        # 信号处理器只通知主循环，绝不在 serve_forever 所在线程调用 shutdown。
        wd.stop.set()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    with make_server(wd, address) as server:
        http = threading.Thread(target=server.serve_forever, args=(0.1,), name="http")
        http.start()
        try:
            pid_path.write_text(str(os.getpid()), "ascii")
            log.info("UPS 看门狗 v%s 启动，Web 端口 %d", VERSION, server.server_port)
            wd.run()
        finally:
            wd.stop.set()
            server.shutdown()
            http.join()
            pid_path.unlink(missing_ok=True)
            log.info("UPS 看门狗已退出")


if __name__ == "__main__":
    main()
