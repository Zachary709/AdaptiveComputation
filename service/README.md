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
- `GET /nodes/{alias}/nvitop` — structured GPU and process state. For local
  nodes, `?refresh=1` takes one sample; ordinary reads (including `?retry=1`)
  return the last explicitly collected sample with its original timestamp,
  or 503 if none is available. Remote reads retain the existing cache and retry behavior.
- `GET /nodes/{alias}/nvitop/text` — one-shot nvitop terminal output; local
  nodes require `?refresh=1`. Reading without it returns 503 and does not sample.
- `GET /nodes/{alias}/gpu-state` — per-GPU `idle` or `occupied` state; `idle`
  means every available nvitop sample in the last 30 seconds used at most
  1 GiB of GPU memory. Each local request takes a fresh sample and reports
  `sampling: "on-demand"`. If only one sample exists in the window, it alone
  decides; this does not establish continuous idleness. A failed local reading
  returns 503; it never falls back to inventory data.
- `POST /inventory/refresh`, `GET /jobs/{id}`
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
  `target`; reads local nodes once per claim and uses the monitored state for
  remote nodes. Returns 409 with per-device conflicts when a node is
  unreachable, GPU state is unavailable, a GPU is occupied, or another user holds it.
- `POST /plans/{plan_id}/release` — release the plan's allocations
- `POST /plans/{plan_id}/pause`, `POST /plans/{plan_id}/resume`
- `DELETE /plans/{plan_id}`
- `GET /audit`
- `GET /events` — server-sent snapshot version events

`GET /healthz` is unauthenticated. `GET /nvitop/{alias}` serves the terminal
view. The board displays the last GPU inventory for local nodes. Opening the
local terminal page does not sample; click **刷新** to read once. The board and
terminal views still refresh remote GPUs every five seconds.

常规定时采集、首次启动时的采集和环境报告复核不运行 `nvidia-smi`。GPU 清单、驱动版本及备用 GPU 样本沿用最近一次完整采集，并保留该次采集时间。只在服务器本地时间每天 03:00 自动进行含 `nvidia-smi` 的完整采集；显式调用 `POST /api/v1/inventory/refresh` 仍可手动完整采集。只有在线远端节点会在后台进行 nvitop 采样。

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
可在已安装 nvitop 的 NVIDIA 主机上验证实际按需采样和规划申请，不写入运行中服务的数据库。

Inventory field details are in [`references/inventory-schema.md`](references/inventory-schema.md).
