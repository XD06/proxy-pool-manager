# Proxy Pool Manager

![Python](https://img.shields.io/badge/Python-3.12+-blue?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-009688?logo=fastapi&logoColor=white)
![sing-box](https://img.shields.io/badge/sing-box-1.13+-orange?logo=singbox&logoColor=white)
![License](https://img.shields.io/badge/license-MIT-green)
![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20Linux%20%7C%20Docker-lightgrey)
![PRs Welcome](https://img.shields.io/badge/PRs-welcome-brightgreen)

> 本地代理端口管理工具 · 导入订阅/测速去重/端口固定映射/sing-box 引擎/AI 连通性检测

## 界面预览

### 节点导入与测速

![节点导入、测速与筛选界面](assets/节点.png)

### 固定端口映射

![节点与本地端口映射界面](assets/映射.png)

### 运行验证

![引擎状态、连通性检测与端口验证界面](assets/运行.png)

本项目是一个本地代理端口管理工具。它把多个代理节点固定绑定到不同本地 SOCKS5 端口，让不同账户可以稳定使用不同出口 IP。

## 特性

- **高密度 Vitals Bento 5 主题控制台**：统一 54px 单行毛玻璃顶栏与顶部色盘切换（支持 **跟随系统 / 浅色 / 纸张 / 深色 / 终端** 5 套预设主题）；默认多列 Clash 风格紧凑节点卡片网格（可一键切换列表视图）+ 单节点快测 + 扁平工作集侧栏 + 横排订阅来源
- **4 Tab 控制台**：节点（导入+测速+分组）/ 中转与端口（本地端口映射 + VPS 链式中转一键向导）/ 运行（引擎+验真+节点池）/ 监控（流量+事件），统一微动效并尊重 `prefers-reduced-motion`
- **极致全栈响应**：`GET /api/bootstrap` 单请求聚合加载、`GZip` 与静态资源 `?v=` 长缓存、懒渲染按需刷新、测速就地增量 DOM 补丁、Win32 快照零衍生进程查存及 `sing-box`/`pool-router` 并发启停与毫秒级端口轮询
- **多协议导入**：VLESS / VMess / Shadowsocks / Trojan / Hysteria2 / TUIC / AnyTLS / Clash YAML / Base64 订阅
- **测速去重**：临时启动 sing-box 验证延迟和出口 IP，同 IP 自动保留最快节点
- **端口固定映射**：一端口一节点，sing-box `mixed` inbound 同时支持 HTTP + SOCKS5
- **GeoIP 多源回退**：geojs → ipwho → freeipapi → ipinfo → ip-api，失败 1h 自动重试
- **AI 连通性检测**：通过代理端口测试 GPT / Claude / Gemini 可达性
- **sing-box 更新管理**：自动识别运行平台与 CPU 架构，控制台检测更新、下载替换及一键回退
- **可视化管理**：可用率圆环、协议分色 chip、延迟进度条、地区 flag chip
- **流量监控**：按公开端口、节点池、节点统计上下行流量、实时连接、历史趋势和安全运行事件
- **节点池轮询**：HTTP/SOCKS5 TCP 连接级普通/加权轮询、手动前进、成员排空和拨号失败跳过

## 核心原则

- 每个本地端口固定对应一个节点。
- 正式代理流量只经过 Go edge router 和 sing-box。
- Python 只负责导入、解析、生成配置、启动进程、统计聚合和 Web 管理。
- 状态和映射持久化到 `config/assignments.json`。

## 功能清单

| 功能 | 状态 |
|------|------|
| FastAPI 管理服务 | ✅ |
| 纯 HTML/CSS/JS Web UI（4 Tab：监控/节点/分配/运行） | ✅ |
| 节点导入（VLESS/VMess/Shadowsocks/Trojan/Hysteria2/TUIC/AnyTLS/Clash/Base64） | ✅ |
| 端口映射保存 | ✅ |
| sing-box 配置生成 + 自动下载 + check 校验 | ✅ |
| 出口 IP 查询 | ✅ |
| GeoIP 多源回退（geojs/ipwho/freeipapi/ipinfo/ip-api） | ✅ |
| 节点测速 + 同 IP 去重 | ✅ |
| 运行后端口验证 | ✅ |
| AI 连通性检测（GPT/Claude/Gemini） | ✅ |
| HTTP + SOCKS5 混合代理端口 | ✅ |
| 单元测试 + API smoke + 前端契约测试（已修复前端引擎开关契约测试；当前共 186 项测试） | ✅ |
| 流量统计 / 节点池轮询（HTTP + SOCKS5 TCP） | ✅ |
| SSR / 多订阅合并 / TUN 模式 / 节点池 UDP | ❌ |

## 快速安装

Windows：

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install-windows.ps1
.\scripts\start-service.ps1
```

如果已经手动下载了 sing-box Windows 压缩包：

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install-windows.ps1 -SingBoxZip "C:\Users\dsk\Downloads\sing-box-1.14.8-windows-amd64.zip"
```

Linux：

```bash
chmod +x scripts/*.sh
sudo bash scripts/install-linux.sh --systemd --start
```

安装脚本会创建 `.venv`、安装 Python 依赖、下载对应平台的 sing-box 核心，构建 `proxycheck-api/pool-router`，生成默认 `config/app.json`，并注册 `proxy-pool-manager` systemd 服务为开机自启。节点池与按端口流量统计依赖 Go；Docker 镜像会自动构建该二进制。

后续更新：

```bash
bash scripts/update-linux.sh
```

这会执行 `git pull --ff-only`、同步 Python 依赖，并重启 systemd 服务。没有 systemd 的环境仍可手动运行：

```bash
./scripts/install-linux.sh
./scripts/start-service.sh
```

Docker / VPS：

```bash
cp config/app.docker.example.json config/app.json
sed -i 's/change-this-admin-key/你的强管理密钥/' config/app.json
docker compose up -d --build
```

默认 compose 只把控制台绑定到宿主机 `127.0.0.1:9100`，适合在 VPS 上用 Nginx/Caddy 反代 HTTPS。代理端口需要给外部用户使用时，再在 `docker-compose.yml` 里打开对应端口范围（默认 `8001-8300`）。

如果你要把 `9100:9100` 直接暴露到公网，必须设置 `admin_key` 或环境变量 `PPM_ADMIN_KEY`，否则控制台没有登录保护。
前端样式或登录页改动后，记得 `docker compose up -d --build`，并确认页面底部资源版本号已经更新。

如果 Linux 服务器没有安装 Go，本地 proxycheck 检测会不可用。安装 Go 后执行：

```bash
cd proxycheck-api
go build -o proxycheck ./cmd/proxycheck
```

环境自检：

```bash
./scripts/doctor.sh
```

Windows：

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\doctor.ps1
```

手动安装依赖也可以：

```powershell
python -m pip install -r requirements.txt
```

## 启动

```powershell
python main.py
```

然后打开：

```text
http://127.0.0.1:9000
```

Windows 使用脚本（支持直接双击 `.bat` 或在命令行运行）：

```bat
.\scripts\start-service.bat
.\scripts\status-service.bat
.\scripts\stop-service.bat
```

或使用 PowerShell 脚本：

```powershell
.\scripts\start-service.ps1
.\scripts\status-service.ps1
.\scripts\stop-service.ps1
```

Linux 使用脚本：

```bash
sudo systemctl start proxy-pool-manager
sudo systemctl status proxy-pool-manager
sudo systemctl stop proxy-pool-manager
journalctl -u proxy-pool-manager -f
```

Web 端口和监听地址在这里改：

```text
config/app.json
```

详细运行、关闭、服务器部署说明见：

```text
docs/operation.md
```

## sing-box 路径

按以下顺序寻找：环境变量 `SING_BOX_PATH` → `bin/sing-box.exe` → 系统 PATH → 自动从 [SagerNet/sing-box](https://github.com/SagerNet/sing-box/releases) 下载。

> 已安装 v2rayN 可直接复用其 sing-box：
> ```powershell
> $env:SING_BOX_PATH="路径\v2rayN\bin\sing_box\sing-box.exe"
> python main.py
> ```

## 使用流程

1. **导入** → 「节点」页粘贴订阅 URL 或节点文本
2. **测速** → 点击「测速选中」，可选展开「测速选项」设目标 URL / 出口查询
3. **去重** → 点击「去重」自动按出口 IP 保留最快节点
4. **分配** → 「分配」页勾选节点 → 填端口 → 保存映射
5. **启动** → 顶栏「启动」按钮
6. **验证** → 「运行」页「验证全部端口」
7. **使用** → 本地 SOCKS5 / HTTP 端口：

```powershell
curl.exe --socks5 127.0.0.1:8001 https://api.ipify.org
```

```powershell
# SOCKS5
curl.exe --socks5 127.0.0.1:8001 https://api.ipify.org

# HTTP proxy
curl.exe --proxy "http://127.0.0.1:8001/" https://ipv4.webshare.io/
```

> 运行页支持单端口「查出口」「验证」，以及导出为代理列表 / CSV / JSON / curl 命令。验证目标默认 `webshare.io` / `google/gstatic 204` / `cloudflare trace`，也可自定义 URL。

## 技术栈

- Python 3.12+（`Dockerfile` 用 `python:3.12-slim`）+ FastAPI + uvicorn + httpx（含 socks）+ PyYAML + pydantic（见 `requirements.txt`）
- sing-box 1.14.x 引擎（`Dockerfile` 默认 `1.14.8`，`bin/` 放各平台二进制，`SING_BOX_PATH` 可覆盖）
- Go 1.21+：`proxycheck-api/` 构建 `proxycheck`（连通质量检测）与 `pool-router`（节点池轮询入口），`Dockerfile` 用 `golang:1.22` 构建
- 前端无构建：`templates/index.html` + `static/app.js` / `helpers.js` / `style.css`
- 状态：`config/assignments.json`（节点/映射/测速缓存）+ `config/traffic.db`（SQLite 流量采样）；`config/sing-box.json` / `config/pool-router.json` 为生成配置，不要手改
- `proxy-port-api/` 为独立 Node TS 辅助（仅 `scan` 脚本），非运行时依赖

## 项目结构

```text
main.py               # 入口：create_app() + uvicorn（默认 127.0.0.1:9000）
app/                  # FastAPI 管理面（见 ARCHITECTURE.md 各模块职责）
config/               # app.json / assignments.json / sing-box.json / traffic.db / ip-recon-cache.db（不提交）
bin/                  # sing-box 各平台二进制（不提交，见 .gitignore）
static/ templates/    # 无构建前端（4 Tab：monitor / test / assign / dashboard）
proxycheck-api/       # Go：proxycheck + pool-router
tests/                # pytest（conftest 隔离真实 config/ 与进程，见 AGENTS.md）
scripts/              # install / start / status / stop / doctor / update（分 .ps1 / .bat / .sh）
docs/operation.md     # 安装/运行/部署/排障手册（SETUP 复杂故独立）
```

## API

| 方法 | 路径 | 说明 |
|------|------|------|
| `GET` | `/` | Web UI |
| `GET` | `/api/bootstrap` | 控制台聚合首屏数据（状态 / 分页节点 / 端口 / 池 / 分组 / 订阅 / 中转） |
| `GET` | `/api/status` | 服务和引擎状态 |
| `POST` | `/api/import` | 导入订阅 URL 或文本（支持 `group_id` 归入已有分组或 `group_name` 自定义新分组名） |
| `GET/POST/PUT/DELETE` | `/api/groups` | 节点分组管理（重命名自动同步订阅源名称、`POST /api/groups/{id}/members` 批量增删成员） |
| `GET/POST/PUT/DELETE` | `/api/pools` | 节点池管理（`GET /api/pools/suggest-port` 推荐空闲端口、冲突精确报错、重启失败自动回滚） |
| `GET` | `/api/nodes` | 节点列表 |
| `POST` | `/api/nodes/rename` | 自定义节点备注名或恢复原名（订阅刷新后自动保留自定义名称） |
| `POST` | `/api/nodes/delete` | 删除选中节点或清空节点 |
| `POST` | `/api/test` | 临时启动 sing-box 测试导入节点，可选按出口 IP 去重 |
| `POST` | `/api/test-ports` | 对已映射端口做运行后验证 |
| `PUT` | `/api/assign` | 保存端口映射 |
| `GET` | `/api/ports` | 查询端口映射 |
| `GET` | `/api/ports/{port}/ip` | 查询端口出口 IP |
| `GET` | `/api/proxy/fastest` | 返回最快可用代理；可加 `check=true` 做实时验证 |
| `POST` | `/api/start` | 启动 sing-box |
| `POST` | `/api/stop` | 停止 sing-box |
| `GET/POST` | `/api/relay/tls-profiles` | 管理 TLS 证书（自签 / Cloudflare DNS-01 ACME / 本地证书路径） |
| `GET` | `/api/relay/suggest-port` | 随机/按起点探测非常用高端口（默认 `PPM_RELAY_PORT_RANGE=20000-59999`）并返回 `ufw_command` 放行命令 |
| `GET/POST` | `/api/relay/listeners` | 管理公网协议接入入口（VLESS Reality / Hysteria2 / TUIC / AnyTLS / SS-2022 / VMess / Trojan） |
| `GET/POST` | `/api/relay/routes` | 编排对外直连/链式节点（`direct` / 单节点 / `selector` 热切换 / `pool`） |
| `POST` | `/api/relay/routes/{id}/switch-exit` | 通过 Clash API 零重启热切换 `selector` 出口 |
| `POST` | `/api/relay/routes/check-batch` | 单临时引擎并发验真多条已启用中转出口（并并发富化 GeoIP） |
| `POST` | `/api/relay/apply` | 预检配置并应用重载 VPS 中转引擎 |
| `GET` | `/api/relay/routes/{id}/export` | 生成单节点分享 URI、`clash://` 扫码链接、完整 Clash Meta / FlClash (Mihomo 1.19+) YAML（含 `GLOBAL`/`PROXY`/`AUTO` 策略组、`fake-ip-filter-mode: blacklist`、`keep-alive`、`cache-algorithm: arc`、支持 `cn_direct`/`global_proxy`/`strict_global` 三模式）与 sing-box JSON |
| `GET` | `/api/relay/subscribe/{token}` | 免后台 Cookie 的 Token 鉴权客户端订阅（支持 `?routes=` 多节点过滤与 `?rule_mode=cn_direct\|global_proxy\|strict_global`；适配最新 FlClash / Mihomo 1.19+ 内核） |
| `GET` | `/api/ip-recon/status` | IP 深度体检服务状态（运行模式 / 已配源脱敏列表 / 代理可达性与缓存条目） |
| `GET` | `/api/ip-recon/lookup` | 对指定公网 IPv4/IPv6 执行多源风控、纯净度（5 大 RIR 跨区 + NIR + ASN + 持有人交叉判别原生/广播）、C 段、DNSBL 与解锁体检 |
| `POST` | `/api/ip-recon/node` | 查询指定节点出口 IP（优先最近缓存，缺失/强制时临时引擎拨测或回退服务器 IP）深度体检 |
| `POST` | `/api/ip-recon/batch/start` | 批量后台体检节点出口 IP（自动按出口 IP 去重并持久化摘要，支持 `GET /api/nodes?sort=ip_quality` 及链式中转出口检索排序） |
| `GET` | `/api/ip-recon/batch/jobs/{job_id}` | 轮询批量 IP 体检任务进度与结果（另提供 `POST /api/ip-recon/batch/jobs/{job_id}/cancel` 取消任务） |

## 测试

```powershell
python -m compileall -q main.py app tests
python -m pytest -q
```

全量测试见 `tests/`（含前端契约 `test_frontend_contract.py` 与 VPS 中转 `test_relay_api.py` 等共 186 项；已知 `tests/test_traffic.py::test_traffic_prune_removes_only_rows_older_than_retention` 在 `int(time.time()) % 60 >= 30` 时因分钟桶边界存在既有偶发抖动）。
断言 `static/app.js` 含 `running ? "/api/stop" : "/api/start"`，实际已演进为
`needsRecovery || !running ? "/api/start" : "/api/stop"`（`static/app.js:2447`）。
HTML 开关契约（`engineToggleBtn` / `role="switch"` / 无 `startBtn`/`stopBtn`）仍通过。

快速子集（0.3 秒）：

```powershell
python -m pytest tests/test_parser.py tests/test_generator.py tests/test_store.py -q
# 50 passed
```

```powershell
node --check static/app.js
```

当前测试覆盖：

- 单节点链接解析。
- Clash YAML 解析。
- Hysteria2 链接解析。
- sing-box 配置生成。
- 状态持久化。
- API 导入、分配、状态查询 smoke test。
- 同出口 IP 去重逻辑。
- GeoIP 多源回退查询（geojs / ipwho / freeipapi / ipinfo / ip-api）。
- 前端 DOM 契约锁定（`app.js` 引用的 `id` / `data-tab` / API 路径必须在 `index.html` 和后端路由中存在）。

## 安全说明

- Web 服务默认只监听 `127.0.0.1:9000`。
- sing-box inbound 默认只监听 `127.0.0.1`。
- `config/assignments.json` 会保存代理凭据，不要提交到 git。
- 本项目不记录代理请求内容。

## 相关文档

- 架构说明：`ARCHITECTURE.md`
- 更新日志：`CHANGELOG.md`
- AI 协作规范：`AGENTS.md`（本地专用，不提交）
- 运行/部署/排障：`docs/operation.md`
- 历史归档：`docs/archive/`（本地专用，不提交）

## License

MIT
