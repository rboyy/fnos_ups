"""v1/v2 共用的配置格式。只有读取旧文件时才转换旧类型。"""

import ipaddress
import json
import os
from pathlib import Path
import tempfile


DEFAULTS = {
    "targets": [],
    "ping_interval": 10,
    "ping_timeout": 3,
    "failure_threshold": 6,
    "shutdown_delay": 30,
    "all_must_fail": True,
}

LIMITS = {
    "ping_interval": (3, 300),
    "ping_timeout": (1, 10),
    "failure_threshold": (1, 60),
    "shutdown_delay": (0, 120),
}


class NoEnabledTargets(ValueError):
    """旧版允许空列表或全部禁用，保留其余设置以便在界面修复。"""

    def __init__(self, config):
        super().__init__("请至少保留一个启用的目标")
        self.config = config


def normalize_ip(value):
    if not isinstance(value, str) or "%" in value:
        raise ValueError("请输入有效的 IP 地址")
    try:
        return str(ipaddress.ip_address(value.strip()))
    except ValueError:
        raise ValueError("请输入有效的 IP 地址") from None


def _boolean(value, legacy):
    if legacy and type(value) in (int, str):
        value = {"1": True, "0": False, "true": True, "false": False}.get(
            str(value).strip().lower()
        )
    if type(value) is not bool:
        raise ValueError("enabled 和 all_must_fail 必须是布尔值")
    return value


def normalize_config(data, *, legacy=False):
    if not isinstance(data, dict):
        raise ValueError("配置必须为 JSON 对象")
    cfg = {**DEFAULTS, **data}
    for key, (low, high) in LIMITS.items():
        value = cfg[key]
        if legacy and isinstance(value, str) and value.strip().isdecimal():
            value = int(value.strip())
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"{key} 必须是 {low} 到 {high} 之间的整数")
        cfg[key] = value
    cfg["all_must_fail"] = _boolean(cfg["all_must_fail"], legacy)

    if not isinstance(cfg["targets"], list):
        raise ValueError("targets 必须为列表")
    targets = []
    seen = set()
    for item in cfg["targets"]:
        if isinstance(item, str):
            item = {"ip": item}
        if not isinstance(item, dict):
            raise ValueError("目标必须是 IP 地址或对象")
        ip = normalize_ip(item.get("ip"))
        if ip in seen:
            raise ValueError(f"目标 IP 重复：{ip}")
        seen.add(ip)
        name = item.get("name", ip)
        if name is None or name == "":
            name = ip
        if not isinstance(name, str) or not name.isprintable() or len(name) > 128:
            raise ValueError("名称限 128 个可打印字符")
        enabled = _boolean(item.get("enabled", True), legacy)
        targets.append({"ip": ip, "name": name.strip() or ip, "enabled": enabled})
    cfg["targets"] = targets
    if not any(t["enabled"] for t in targets):
        raise NoEnabledTargets(cfg)
    return cfg


def write_json(path: Path, value):
    """同目录替换，读者只能读到完整的旧版或新版。"""
    payload = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    stream = tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.name + ".", delete=False)
    tmp = Path(stream.name)
    try:
        with stream:
            stream.write(payload.encode("utf-8"))
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
