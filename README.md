<p align="center">
  <img src="ICON_256.PNG" alt="UPS 看门狗" width="128" />
</p>

<h1 align="center">UPS 看门狗 v2.0.0</h1>

适用于飞牛 fnOS 和没有通讯接口的 UPS。看门狗通过 Ping 局域网内的设备推断是否断电，连续失败达标后开始可取消的关机倒计时。应用和测试使用 Python 3.9+ 标准库，无需 pip、Docker 或前端框架。

**先确认供电拓扑。** NAS 应由 UPS 供电，监控目标应在市电中断时断电，平时能稳定响应 Ping。若路由器也接在 UPS 上，停电时它可能仍然可达。网线松动、交换机故障和 ICMP 过滤也可能造成误判。请按实际 UPS 续航为检测、倒计时、磁盘同步和系统关机留足时间。

## v2 的判定与恢复

每个启用的 IP 单独累计连续失败次数，成功即清零。禁用的目标不参与判定。找不到 ping、权限不足等本机工具故障显示为检测异常，不累计为断电证据。页面上的手动 Ping 仅用于诊断。

| `all_must_fail` | 进入自动倒计时 | 自动取消条件 | 总览连续次数 |
| --- | --- | --- | --- |
| `true`（默认） | 所有启用目标各自连续失败达到阈值 | 任意目标恢复 | 各目标最小值 |
| `false` | 任一启用目标连续失败达到阈值 | 已无目标达到阈值 | 各目标最大值 |

例如阈值为 2，A、B 交替掉线且下一次均恢复，两种策略都不会倒计时。如果只有 A 连续失败两次，仅关闭“全部目标失败”时触发。**从 v1 升级后请复核这一开关**，旧版实际一直按全部失败处理。

| 状态 | 含义和后续行为 |
| --- | --- |
| `ONLINE` | 已加载配置、正常或恢复。全部失败策略允许部分设备离线。 |
| `SUSPECT` | 出现异常，等待下一轮检测。瞬时抖动不会触发严重日志。 |
| `COUNTDOWN` | 进入时记录一次 CRITICAL。剩余秒数按单调时钟计算，每秒刷新。自动倒计时期间加快复检，恢复后回到 `ONLINE`。 |
| `SHUTTING_DOWN` | 到期后先执行 `sync`，再提交一次关机命令。此时无法取消，成功提交后锁定，避免重复关机。 |
| `SHUTDOWN_FAILED` | 命令失败或超时，检查日志和权限。本轮不重试，检测到恢复后重新监控。 |
| `STOPPED` | 收到停止信号，或启动时没有合法可用的配置。后者保留 Web 服务供修复。 |

- **手动取消**会清零连续失败计数并回到 `ONLINE`。如果故障持续，需要重新达到阈值才再次倒计时。
- **手动关机 API** 保留显式确认，共用配置的关机延迟和防重复逻辑。手动请求不随目标恢复自动取消，可以点击页面上的取消按钮。
- **实际延迟**不再截断为 10 秒。设为 0 时立即提交，没有取消窗口。探测最多 8 个并发，常规检测按轮次起点计时，倒计时期间约每秒启动一轮，上一轮未完成时不会重叠。只有提交前已检测到的恢复才可阻止关机。
- 单独的 `sync` 失败或 10 秒超时会写入错误日志，仍会请求系统正常关机。关机命令等待上限为 30 秒，超时后也不会在同一次断电中重试。
- SIGTERM 或 SIGINT 中断等待，退出时写入 `STOPPED` 并清理 PID。停止信号到达同步期间时，返回后跳过关机。已交给系统的关机命令无法撤回。应用重启后从新检测开始，不重放旧状态文件。

## 安装和配置

在 fnOS 应用中心使用本地安装，选择从 [Releases](https://github.com/rboyy/fnos_ups/releases) 获取或自行打包的 fpk。安装向导填写目标 IP、检测间隔和阈值。访问 `http://NAS_IP:5080/` 查看每个目标的状态、RTT、最近错误和检测时间。运行环境需提供 Linux `ping`、`sync`、`shutdown` 及相应权限。

**只向受信任的管理员开放该端口。** 服务默认监听所有接口，无内置登录和 TLS。写请求会检查浏览器来源和 JSON 格式，这些检查不提供身份认证。请限制访问来源，勿直接暴露到公网。

| config.json 字段 | 默认值 | 有效值 |
| --- | --- | --- |
| `targets` | 安装向导填写 | 至少一个启用目标，IPv4 或 IPv6 字面地址，IP 不可重复 |
| `ping_interval` | 10 | 3～300 秒 |
| `ping_timeout` | 3 | 1～10 秒 |
| `failure_threshold` | 6 | 1～60 次 |
| `shutdown_delay` | 30 | 0～120 秒 |
| `all_must_fail` | true | JSON 布尔值 |

配置示例使用文档保留地址，实际安装须换成能响应的本地设备。

```json
{
  "targets": [
    {"ip": "192.0.2.1", "name": "路由器", "enabled": true},
    {"ip": "192.0.2.2", "name": "交换机", "enabled": true}
  ],
  "ping_interval": 10,
  "ping_timeout": 3,
  "failure_threshold": 6,
  "shutdown_delay": 30,
  "all_must_fail": true
}
```

## 升级、热重载与回滚

1. 升级前停止旧服务，保留当前版本的安装包和数据目录备份，尤其是 `config.json`。fnOS 启动脚本将 `UPS_DATA_DIR` 指向 `${TRIM_PKGVAR}/data`。直接启动未指定目录时沿用 `/vol2/@appdata/ups-watchdog/data`。
2. v2 保留现有目录、配置键和向导字段。首次读取自动补默认值，将旧 IP 字符串列表、缺少名称或启用标记的对象、旧数字字符串和布尔值规范化，并原子替换有效配置。空列表或全禁用时可在页面添加或重新启用目标。非法配置不会自动覆盖原文件。
3. 升级后核对页面版本、策略、阈值、延迟及各目标的检测结果。Web 修改校验通过即生效，外部修改约每秒检查一次。有效配置发生变化时丢弃旧检测结果、清零计数并取消尚未提交的倒计时。无效的热重载保留上一份有效配置，页面显示 `config_error`。外部编辑建议以完整文件原子替换。
4. 回滚时先停用 v2，使用升级前保留的版本和配置备份恢复，启动后核对目标与日志。源码基线为 `v1.0.3`（`48ee7de`）。旧版仍有延迟截断和取消失效的问题。

## 接口和运行文件

`status.json` 和 `GET /api/status` 保留原有字段，增加 `state`、`countdown_remaining`（秒，非倒计时为 0）、`countdown_id`、`manual`、`config_revision`、`config_error`。每个启用目标包含 `success`、`rtt`（毫秒）、`error`、`checked_at` 和 `consecutive_fails`。未检测或探测工具异常时 `success` 为 null。总览失败数按策略判定的异常轮次累计。

| 请求 | 用途 |
| --- | --- |
| `GET /api/config`、`PUT /api/config` | 获取配置或提交部分字段，修改串行校验并原子保存 |
| `POST /api/targets`、`DELETE /api/targets/{ip}` | 添加或删除目标，不能删除最后一个启用目标 |
| `POST /api/targets/{ip}/toggle`、`POST /api/targets/{ip}/ping` | 切换启用或测试已配置的 IP |
| `GET /api/logs?lines=100`、`POST /api/logs/clear` | 读取最多 500 行或清空 `watchdog.log` |
| `POST /api/countdown/cancel` | 发送当前状态中的 `{"countdown_id":"当前编号"}`，过期或无可取消的倒计时返回 409 |
| `POST /api/shutdown/cancel` | 兼容旧路径，允许空对象，只取消当前倒计时 |
| `POST /api/shutdown` | 保留手动关机接口，须显式提供 `confirm` 值 `SHUTDOWN`，重复请求返回 409 |

带请求体时使用 `Content-Type: application/json`，最大 64 KiB。可用进程环境变量 `WEB_HOST`、`WEB_PORT` 调整监听地址。默认关机命令为 `shutdown -h now`，只允许通过进程环境 `UPS_SHUTDOWN_CMD` 替换，按参数拆分且不经过 shell。单独替换关机命令仍会进行真实探测和同步，离线验证请使用下方测试。

## 离线验证

从仓库根目录运行，无需安装依赖或启动正式服务。

```bash
python3 -m unittest discover -s tests -v
```

测试使用模拟时钟、探测和命令执行器。进程测试仅监听回环地址，使用临时数据目录和只含测试替身的 PATH，验证真实 SIGTERM、PID 清理、状态落盘及命令顺序。HTTP 测试覆盖并发写入、错误输入、目标管理和取消。安装回调在临时目录验证，不访问 NAS。

## 自动构建与发布

`.github/workflows/build.yml` 在推送到 `main`、Pull Request 和手动触发时运行：先用 Python 3.9 与 3.13 跑离线单测，再分别构建 `x86`、`arm`、`all` 三份 fpk 并作为 Actions 产物上传。推送 `v*` 标签时，工作流会先校验标签与 `manifest` 的 `version` 一致，通过后创建一个 GitHub Release，附上三份安装包和 `SHA256SUMS`。

应用只包含 Python 标准库、Web 静态资源和 fnOS 元数据，没有特定架构的二进制，三份安装包的代码完全相同，只是 `manifest` 的 `platform` 不同：

| 安装包 | `platform` | 适用设备 |
| --- | --- | --- |
| `ups-watchdog-<version>-x86.fpk` | `x86` | x86_64 飞牛 NAS |
| `ups-watchdog-<version>-arm.fpk` | `arm` | ARM64（aarch64）飞牛 NAS |
| `ups-watchdog-<version>-all.fpk` | `all` | 两种架构都能装，适合不确定架构时使用 |

本地构建（Linux 或 macOS，只需要 bash 和 tar），产物默认写到 `dist/`：

```bash
bash scripts/build_fpk.sh x86
bash scripts/build_fpk.sh arm
bash scripts/build_fpk.sh all
```

发布新版本：先改 `manifest` 的 `version` 并提交到 `main`，再打同名标签推送，例如版本 `2.0.0`：

```bash
git tag v2.0.0
git push origin v2.0.0
```

标签与 `manifest` 版本不一致时工作流会直接失败，不会发布。发布后到仓库 Releases 下载对应架构的 fpk 和校验和即可。

## 致谢

灵感来源于飞牛社区帖子 [《开发非智能交互UPS自动关机套件》](https://club.fnnas.com/forum.php?mod=viewthread&tid=14656)。感谢原作者的分享。

[RBoy 博客](https://rboyy.github.io/) · [飞牛 fnOS](https://www.fnnas.com/) · [飞牛社区](https://club.fnnas.com/) · [MIT License](LICENSE)
