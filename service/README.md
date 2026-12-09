# Resource board service

The service collects read-only inventory over SSH, stores snapshots,
environment records, GPU allocations, and audit events, and serves the HTTP API
and web board.

仓库层面的三部分划分见 [`../docs/`](../docs/)：服务的代码、服务启动的约束、使用方法。本文件只保留服务自身的启动参数与接口清单。

## Start

```bash
uv sync
tailscale up
sudo tailscale set --operator=$USER   # once, so the service can manage serve config
service/scripts/adaptive-service \
  --state-dir ~/.adaptive-computation \
  --ssh-config ~/.ssh/config \
  --interval 60
```

The service publishes itself with `tailscale serve`. It listens only on
`127.0.0.1`, and tailnet devices reach it through the HTTPS endpoint that
Tailscale provides for this machine. Tailscale Serve is limited to tailnet
devices; this project never enables Funnel.

The service validates no bearer token because the board is read-only for
ordinary viewers and is reachable only by tailnet devices through
`tailscale serve`. Clients may set `ADAPTIVE_SERVER` when the default local
listener is not the right address.

The startup output shows the tailnet URL, for example
`https://<controller>.<tailnet>.ts.net/`. The local listener stays on
`127.0.0.1:8765`.

Use `--tailscale-port` when port 443 already serves another application:

```bash
service/scripts/adaptive-service --tailscale-port 8443
```

The board is then available at `https://<machine>.<tailnet>.ts.net:8443/`. A
conflicting proxy target on the same port stops startup with the existing
target. When the service exits, it removes its own serve rule.

Use `--no-tailscale` only for local development; that mode does not create a
serve rule and does not provide HTTPS.

## Local defaults

Real plan names, node aliases, and device indices belong in `service/local.json`
next to this file. The file is listed in `.gitignore` and must never be
committed; start from `service/local.example.json`. When the file exists, its
`default_plans` array is seeded on the first start instead of the committed
placeholder examples. `ADAPTIVE_SERVICE_LOCAL` points at another file. An
existing database keeps its plans because seeding runs once per database.

After a `git pull`, run `development/update.sh` to fetch the private config
repository and copy both `local.json` files into place. The startup line
`local plans:` reports which file was loaded.

## Build the board

```bash
npm ci --prefix service/frontend
npm run build --prefix service/frontend
```

The build output is written to `service/adaptive_service/static/` and served by
the service at `/`. The directory is ignored by git.

## systemd user service

The service runs under a systemd user unit so it starts on boot:

```ini
[Unit]
Description=Adaptive resource board service
After=network-online.target

[Service]
Type=simple
ExecStart=/absolute/path/to/AdaptiveComputation/service/scripts/adaptive-service --tailscale-port 8443
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now adaptive-service.service
```

## HTTP API

All endpoints are under `/api/v1` and require no bearer token. Only tailnet
devices can reach the service through `tailscale serve`:

- `GET /snapshot` — current snapshot with nodes, environment records,
  allocations, and policy
- `GET /snapshot/{id}` — a specific snapshot
- `GET /nodes`, `GET /nodes/{alias}`, `GET /nodes/{alias}/series`
- `GET /nodes/{alias}/work-path`, `POST /nodes/{alias}/work-path`
- `GET /nodes/{alias}/paths/{kind}`, `POST /nodes/{alias}/paths/{kind}` —
  `kind` is `work`, `data`, or `model`
- `GET /nodes/{alias}/directories/{kind}` — immediate child directories and
  sizes for a registered `data` or `model` path
- `GET /nodes/{alias}/uv-cache` — uv cache packages, Python versions, and project lock files
- `GET /nodes/{alias}/nvitop` — live measurements and five-minute history.
  Each node uses a resident NVML session. `?refresh=1` takes an extra sample
  using the same handles. Responses include `sampling: "nvml"`, CPU and RAM,
  and `processes: []`; `nvml_read_ms` measures the four GPU queries for that node.
- `GET /nodes/{alias}/nvitop/text?refresh=1` — one-shot nvitop output including
  process details. A request without `refresh=1` does not run nvitop.
- `GET /nodes/{alias}/gpu-state` — per-GPU `idle` or `occupied` state; `idle`
  means every available sample in the last 30 seconds used at most 1 GiB of GPU
  memory. Local requests reuse the NVML history and take one sample only if
  the cache is empty. An unavailable local sampler returns HTTP 503; inventory
  data is not used in place of a live state.
- `POST /inventory/refresh`, `GET /jobs/{id}`
- `POST /inventory/recheck-disconnected` — 手动检测当前断连设备，返回可通过
  `GET /jobs/{id}` 查询的任务；重复点击复用正在运行的检测任务
- `GET /environments`, `POST /environments`
- `GET /allocations`, `POST /allocations`, `DELETE /allocations/{alias}/{gpu}`
- `POST /plans` — create a plan with `name`, `owner`, `scope` (`static` or
  `all`), and `devices`; `scope=all` follows every reachable GPU in the latest
  snapshot, while `static` keeps the listed devices
- `PUT /plans/{plan_id}` — replace the plan name, scope, and devices
- `GET /plans` — plan summaries with expanded devices, filterable by `status`
  and `owner`
- `GET /plans/{plan_id}` — plan summary with expanded devices
- `POST /plans/{plan_id}/claim` — check the devices and reserve them for
  `target`; uses the same monitored state as `/gpu-state` for both local and
  remote nodes. Returns 409 with per-device conflicts when a node is
  unreachable, GPU state is unavailable, a GPU is occupied, or another user holds it.
- `POST /plans/{plan_id}/release` — release the plan's allocations
- `POST /plans/{plan_id}/pause`, `POST /plans/{plan_id}/resume`
- `DELETE /plans/{plan_id}`
- `GET /audit`
- `GET /events` — server-sent snapshot version events

`GET /healthz` is unauthenticated. The board refreshes local and remote
telemetry every five seconds. `GET /nvitop/{alias}` serves the terminal view.
Terminal pages only read full GPU and process details when **刷新** is clicked.

网页的快照事件流在网络异常、正常断流或服务重启后自动重连，连接恢复后重新读取快照
并清除断连提示。页面重新可见或网络恢复时会重建订阅，页面卸载后停止连接和重试。
权限错误或无效事件数据会直接显示错误。服务端使用标准 SSE 组件发送保活注释，并在
收到 Uvicorn 停机通知后按原有检查周期结束事件流，不等待应用的 lifespan 关闭阶段。

常规定时采集、首次启动时的采集和断连重检不运行 `nvidia-smi`。GPU 清单、驱动版本及备用 GPU 样本沿用最近一次完整采集，并保留该次采集时间。只在服务器本地时间每天 03:00 自动进行含 `nvidia-smi` 的完整采集；显式调用 `POST /api/v1/inventory/refresh` 仍可手动完整采集。

本机在服务进程内使用专用线程，远端使用一条 SSH 采样连接和已有 nvitop 的 Python 环境（需要 `psutil` 和 `nvidia-ml-py`）。采样程序随 SSH 连接断开或空闲超时而退出，不在远端写文件。健康运行时每个会话只初始化一次 NVML 并缓存设备句柄。实时采样只读利用率、显存、温度、功率及 CPU、内存，不枚举 GPU 进程。GPU 曲线和空闲判定使用 NVML v2 的 `used`，不计入驱动预留显存。

采样失败时清除节点缓存和历史；会话失效时先释放旧句柄，下次采样重建会话。相同的连续错误只记录一次。本机后台从 5 秒开始退避重试，最长等待 60 秒，成功后恢复 5 秒采样。`?refresh=1` 或本机缺少样本时的 GPU 状态查询可立即重试。服务不修改 Persistence Mode。

定时采集和 nvitop 监控跳过已断连设备。点击设备选择区的“重新检测断连设备”后，
服务仅检测当前断连设备，保留正常设备的已有结果。检测完成后看板更新设备状态；
仍然断连的设备留待下一次手动检测。若旧采集进程尚未退出，本次检测保留暂停状态，
不会启动新的硬件查询。

设备通过 FRP 保持在线时，正常采集周期继续检查其 Tailscale 入口。若该入口因旧采集
进程清理未确认而暂停，服务先验证记录的旧进程组已退出，再恢复 Tailscale 采集。
Tailscale 采集成功后自动优先使用该连接，实时 nvitop 监控跟随新快照切换；检查或采集
失败时继续使用可用的 FRP 入口。此恢复流程不扫描整体断连的设备，也不直接清除未确认
的进程清理暂停状态。

## 库存历史与磁盘空间

- `snapshots` 最多保留 500 个版本。节点可达性、连接、资产、配置等实质状态变化，或真实采集到新的 GPU 样本时，新增版本。仅采集时间、CPU 频率和负载、可用内存或磁盘用量变化时，更新最新版本的完整内容和时间，不增加历史行。`/events` 同时跟踪 `snapshot_id` 和 `generated_at`；快照 ID 未变时看板仍会更新。已裁剪版本的详情返回 404。
- `gpu_samples` 每节点最多保留 2000 条设备样本，使用实际采集时间。GPU 曲线不依赖快照仍在保留范围内；继承上次 GPU 结果的常规刷新或发布操作不会写入重复样本。
- `audit_log` 最多保留最新 1000 条审计事件。这三个上限分别取自现有历史接口的查询上限。`node_states` 没有读取方，旧表保留为空，服务不再写入。节点、规划、分配、环境记录、路径和设置均不在裁剪范围内。
- 新库启用 `auto_vacuum=INCREMENTAL`。每轮常规采集结束后最多回收 1000 个空闲页，并执行 `PASSIVE` WAL checkpoint；5 秒远端 GPU 监控不会触发 SQLite 整理。SQLite 可以复用旧库释放的页，但已有库从 `auto_vacuum=NONE` 启用增量回收需要一次离线 `VACUUM`。大库维护时停服务、在有足够空间的磁盘上备份并压缩副本，通过 SQLite 完整性检查并核对配置数据后再替换。服务启动不会执行全库 `VACUUM`。

## Tests

```bash
uv run python -m pytest -q service/tests
```

`test_local_nvitop.py` 使用真实本机清单和临时 SQLite 数据库。设置 `ADAPTIVE_TEST_REAL_GPU=1`
可在已安装 nvitop 的 NVIDIA 主机上验证常驻 NVML、缓存、规划申请和按需进程查看，不写入运行中服务的数据库。

`test_route_recovery_live.py` 使用真实快照和 SSH 配置执行只读采集验证，默认跳过。
设置 `ADAPTIVE_ROUTE_RECOVERY_SNAPSHOT` 为真实 FRP 在线设备快照的路径，并通过
`ADAPTIVE_ROUTE_RECOVERY_ALIAS` 明确指定待验证设备的 SSH 主别名后，可单独运行该测试。
该测试检查恢复标志和实际连接选择，不修改网络配置或生产服务的暂停状态。

事件流生命周期测试使用真实 Uvicorn 子进程、SQLite 数据库和 HTTP 连接，检查保活、
多条活动连接的停机收尾。前端连接测试使用真实 Chromium 与本机服务，检查正常断流、
TCP 中断、服务恢复及取消订阅，不替换网络实现或构造设备数据：

```bash
mkdir -p .work/browser-tests/tmp .work/browser-tests/cache
export PLAYWRIGHT_BROWSERS_PATH="$PWD/.work/browser-tests/browsers"
export TMPDIR="$PWD/.work/browser-tests/tmp"
export XDG_CACHE_HOME="$PWD/.work/browser-tests/cache"
node service/frontend/node_modules/playwright/cli.js install chromium --only-shell
npm --prefix service/frontend run test:connections
```

Inventory field details are in [`references/inventory-schema.md`](references/inventory-schema.md).
