# Proxy Pool Manager

![Python](https://img.shields.io/badge/Python-3.12+-blue?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-009688?logo=fastapi&logoColor=white)
![sing-box](https://img.shields.io/badge/sing-box-1.14.8-orange?logo=singbox&logoColor=white)
![Go](https://img.shields.io/badge/Go-1.21+-00ADD8?logo=go&logoColor=white)
![License](https://img.shields.io/badge/license-MIT-green)
![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20Linux%20%7C%20Low--Spec%20VPS%20%7C%20Docker-lightgrey)

> 多节点固定绑定本地端口 & VPS 链式中转管理台 · 订阅同步 / 并发测速 / IP 深度体检 / 分组与节点池 / 实时监控 / 非 Docker 跨平台绿色打包

## 界面预览

### 节点导入与测速

![节点导入、测速与筛选界面](assets/节点.png)

### 固定端口映射

![节点与本地端口映射界面](assets/映射.png)

### 运行验证

![引擎状态、连通性检测与端口验证界面](assets/运行.png)

## 核心特性

- **双模式代理引擎（Python 永不在数据路径上）**：正式转发流量只经过 Go 编写的 `pool-router` 与 `sing-box 1.14.x`，Python 仅负责管理台、解析、探测与统计聚合。
- **VPS 链式中转与多客户端导出**：一键搭建 `VLESS Reality` / `Hysteria2` / `TUIC` / `AnyTLS` / `Shadowsocks-2022` / `VMess` / `Trojan` 接入入口，支持 VPS 直连、单节点链式出口、热切换组（Clash API 零重启切出口）与节点池轮换；一键导出分享链接、二维码及兼容 **FlClash / Mihomo 1.19+** 的完整 Clash Meta YAML（含 `cn_direct` / `global_proxy` / `strict_global` 三模式分流）与 sing-box 配置。
- **多协议导入、自定义命名与完整分组管理**：支持 VLESS / VMess / SS / Trojan / Hysteria2 / TUIC / AnyTLS / Clash YAML / Base64 订阅及多格式家宽 HTTP/SOCKS5 代理；支持节点自定义备注名（订阅刷新自动保留）、订阅三模式智能同步（自动清理失效节点并迁移已绑定引用）、分组重命名（同步订阅源名称）、手动增删分组成员，以及导入代理/订阅时直接指定目标分组。
- **IP 深度体检与原生/广播识别**：内置多源风控与纯净度检测（结合 5 大 RIR/NIR/ASN/持有人交叉判别原生与广播 IP），支持单节点深检与一键批量检 IP 并按「低风险 / 家宽 / 原生」优先排序。
- **固定端口映射与节点池轮询**：本地端口 `mixed` inbound 同时支持 HTTP + SOCKS5；节点池支持普通/加权轮询、固定时间窗出口、排空、一键推荐空闲端口、冲突精确诊断与重载失败原子回滚。
- **精准监控总览**：兼容 `sing-box 1.14` Clash API 多用户入站归属，跳过全零空桶，提供自适应时间窗平滑趋势曲线、实时活跃连接数与速率、占比环形图及中文化运行动态。
- **极低配置 VPS & Windows 非 Docker 原生运行**：内置 `ultra_low` 低内存档位（`GOMEMLIMIT=96MiB`、`GOGC=50`、降低后台采样频率），提供跨平台绿色打包脚本与 GitHub Actions 自动构建，无需 Docker、无需在 VPS 上装 Go 编译器即可秒级部署。

## 部署方式选择

| 部署方式 | 适用场景 | 目标机器依赖 | 预估内存占用 | 推荐命令 |
|----------|----------|--------------|--------------|----------|
| **Windows 独立免安装版** (`*-windows-amd64-standalone.zip`) | Windows 个人电脑 / 办公机 | **零依赖**（免 Python/Go/Docker） | ~70–110 MB | 解压后双击 `start.bat` |
| **Windows 源码 / 便携版** (`*-windows-amd64-portable.zip`) | Windows 日常使用 / 二次开发 | Python 3.12+（二进制已内置） | ~70–110 MB | 双击 `scripts\install-windows.bat` → `start-service.bat` |
| **Linux 极低配 VPS 非 Docker 版** (`*-linux-amd64/arm64-portable.tar.gz`) | **256MB–512MB RAM / 1 vCPU VPS** | 仅 Python 3.12+（免 Docker / 免 Go） | **~55–85 MB** | `sudo bash install.sh --systemd --start --profile auto --generate-admin-key` |
| **Linux 零依赖独立版** (`*-linux-amd64-standalone.tar.gz`) | 无 Python 环境的精简 Linux 服务器 | **零依赖**（免 Python/Go/Docker） | ~65–95 MB | `sudo bash install.sh --systemd --start --profile auto --generate-admin-key` |
| **Docker Compose** | 1GB+ RAM VPS / 容器化运维 | Docker + Compose | ~180–280 MB（含 Docker 开销） | `docker compose up -d --build` |

> 完整部署、反向代理、防火墙、Windows 开机自启与故障排障步骤请见 [docs/operation.md](docs/operation.md)。

---

## 快速开始

### 1. Windows 运行与部署（非 Docker）

#### 方式 A：下载绿色独立版（最简单，零环境依赖）

从 GitHub Releases 下载 `proxy-pool-manager-*-windows-amd64-standalone.zip` 解压到任意目录（例如 `D:\ProxyPoolManager`）：

- 双击 **`start.bat`**：后台启动并自动打开浏览器 `http://127.0.0.1:9000`
- 双击 **`status.bat`**：查看 Web 与 `sing-box` / `pool-router` 运行状态
- 双击 **`stop.bat`**：一键停止 Web 与代理引擎
- 双击 **`doctor.bat`**：环境与端口自检

#### 方式 B：源码 / 便携版安装

```powershell
# 一键安装 .venv、下载 sing-box、编译 pool-router.exe 与 proxycheck.exe、生成 config/app.json
powershell -ExecutionPolicy Bypass -File .\scripts\install-windows.ps1

# 启动并自动打开控制台（也可直接双击 .\scripts\start-service.bat）
.\scripts\start-service.ps1 -Open
```

已有本地 `sing-box` 压缩包（适合离线/慢网环境）：

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install-windows.ps1 -SingBoxZip "C:\Downloads\sing-box-1.14.8-windows-amd64.zip"
```

设置 **Windows 开机自启**（基于任务计划程序，默认当前用户登录静默启动，无需管理员权限）：

```powershell
.\scripts\install-windows-task.ps1            # 注册开机自启
.\scripts\uninstall-windows-task.ps1          # 取消开机自启
.\scripts\update-windows.ps1                  # 一键拉取更新并重启
```

---

### 2. 极低配置 Linux VPS 部署（非 Docker，256MB–512MB RAM）

无需安装 Docker，也无需在 VPS 上安装 600MB 的 Go 编译器——直接上传预构建的绿色包（或从 GitHub Releases 下载）：

```bash
# 1. 解压绿色包（amd64 或 arm64）
mkdir -p /opt/proxy-pool-manager
tar -xzf proxy-pool-manager-*-linux-amd64-portable.tar.gz -C /opt/proxy-pool-manager --strip-components=1
cd /opt/proxy-pool-manager

# 2. 一键安装 systemd 服务（自动识别低内存启用 ultra_low + GOMEMLIMIT=96MiB + LimitNOFILE=65535 + 随机强密钥）
sudo bash install.sh --systemd --start --profile auto --generate-admin-key
```

如果是源码 clone 安装：

```bash
git clone https://github.com/XD06/proxy-pool-manager.git /opt/proxy-pool-manager
cd /opt/proxy-pool-manager
chmod +x scripts/*.sh
sudo bash scripts/install-linux.sh --systemd --start --profile auto --generate-admin-key
```

常用运维命令：

```bash
sudo systemctl status proxy-pool-manager      # 服务状态
sudo systemctl restart proxy-pool-manager     # 重启服务
journalctl -u proxy-pool-manager -f           # 实时日志
bash scripts/doctor.sh                        # 内存 / Swap / ulimit / 进程自检
bash scripts/update-linux.sh                  # 拉取最新代码并重启
```

没有 `systemd`（如 OpenVZ / LXC 极简容器）时可直接运行：

```bash
./scripts/start-service.sh
./scripts/status-service.sh
./scripts/stop-service.sh
```

> 默认控制台监听 `127.0.0.1:9100`，强烈建议配合 Nginx / Caddy 反代 HTTPS 访问；如果指定 `--host 0.0.0.0` 直接公网访问，务必使用 `--generate-admin-key` 或 `--admin-key` 设置强管理密钥。

---

### 3. Docker 部署（1GB+ RAM VPS）

```bash
cp config/app.docker.example.json config/app.json
sed -i 's/change-this-admin-key/你的强管理密钥/' config/app.json
docker compose up -d --build
```

- 默认绑定宿主机 `127.0.0.1:9100`，交由 Nginx / Caddy 做 HTTPS 反代。
- 如需使用 VPS 链式中转（含 Hysteria2 / TUIC UDP 端口），推荐在 `docker-compose.override.yml` 中启用 `network_mode: host` 并通过宿主机 UFW 放行对应端口（详见 [docs/operation.md](docs/operation.md)）。
- 可选 IP 体检 API 密钥请放在同目录 `.env`（参考 `.env.example`，禁止提交到 Git）。

---

## 非 Docker 跨平台打包与发布

项目内置零外部依赖的打包脚本 [scripts/package-release.py](scripts/package-release.py) 与自动化工作流 [.github/workflows/release.yml](.github/workflows/release.yml)：

```powershell
# 在任意装有 Go 的机器上一次跨平台打出 Windows + Linux amd64 + Linux arm64 全部便携包
python scripts/package-release.py --target all --mode portable

# 复用本机 bin/sing-box.exe 加速打包
python scripts/package-release.py --target windows-amd64 --mode portable --use-local-sing-box

# 打包当前平台的零 Python 独立版（需先 pip install pyinstaller）
python scripts/package-release.py --mode standalone
```

产物输出至 `dist/` 并自动生成 `SHA256SUMS.txt`：
- 所有 Go 二进制（`pool-router`、`proxycheck`）均采用 `CGO_ENABLED=0 -trimpath -ldflags="-s -w"` 静态编译并去除符号表，放于 `bin/`。
- Linux `.tar.gz` 即使在 Windows 上打包也会自动强制 `.sh` 为 LF 换行并写入 `0755` 可执行权限。
- 严格过滤 `.env`、`config/app.json`、`config/assignments.json`、`*.db`、`AGENTS.md` 等敏感与运行态文件。
- 推送 `v*` 标签（如 `git tag v1.5.0 && git push origin v1.5.0`）或在 GitHub Actions 手动触发，即可自动构建 Windows / Linux 独立版与便携版并发布到 GitHub Releases。

---

## 性能档位说明（面向极低配 VPS）

通过 `config/app.json` 中的 `"performance_profile"` 或环境变量 `PPM_PERFORMANCE_PROFILE` 切换：

| 参数 | `normal`（默认） | `low`（1GB RAM） | `ultra_low`（256–512MB RAM） |
|------|------------------|------------------|------------------------------|
| 节点测速并发 / 批大小 | 64 / 100 | 16 / 50 | **6 / 20** |
| 端口验证并发 | 32 | 8 | **4** |
| proxycheck / GeoIP 并发 | 10 / 4 | 2 / 2 | **1 / 1** |
| 状态防抖落盘 | 500 ms | 1000 ms | **2000 ms** |
| 流量采样 / 状态巡检周期 | 3 s / 5 s | 5 s / 5 s | **10 s / 10 s** |
| 子进程 `GOMEMLIMIT` / `GOGC` | Go 默认 | `192MiB` / `75` | **`96MiB` / `50`** |
| 启动 Tor 列表预热 | 开启 | 开启 | **关闭（按需加载）** |

预置低配模板见 [config/app.lowspec.example.json](config/app.lowspec.example.json)。

---

## 常用配置与 CLI 参数

- 配置优先级始终为：**环境变量 (`PPM_*`) > `config/app.json` > 代码默认值**。
- `main.py` 自动加载根目录 `.env`（不覆盖已有环境变量），并支持参数：

```powershell
python main.py --info                       # 查看解析后的路径、版本与性能档位
python main.py --host 127.0.0.1 --port 9000 --open
```

- `PPM_DATA_DIR`：可选环境变量，把 `config/`、`bin/`、`tmp/` 与 `.env` 重定向到自定义数据目录。
- `SING_BOX_PATH`：覆盖 `sing-box` 二进制路径（例如复用已有 v2rayN 的 `sing-box.exe`）。

## 项目结构

```text
main.py                    # 入口：.env 加载 + CLI + FastAPI/uvicorn（兼容源码与 PyInstaller 独立包）
app/                       # FastAPI 管理面（解析 / 生成 / 引擎 / 路由 / 测速 / IP 体检 / 流量 / 鉴权）
config/                    # app.example.json / app.lowspec.example.json / app.docker.example.json（运行态文件不提交）
bin/                       # sing-box、pool-router、proxycheck 平台二进制（不提交）
static/ templates/         # 无构建前端（4 Tab：监控 / 节点 / 中转与端口 / 运行）
proxycheck-api/            # Go 源码：pool-router + proxycheck
scripts/                   # Windows (.ps1/.bat)、Linux (.sh)、以及跨平台打包器 package-release.py
.github/workflows/         # GitHub Actions 非 Docker 跨平台自动发布工作流
tests/                     # pytest 全量测试（conftest 严格隔离真实配置与进程）
docs/operation.md          # 完整安装、Windows/低配 VPS 部署、反代与排障手册
```

## API 速查

| 方法 | 路径 | 说明 |
|------|------|------|
| `GET` | `/` | Web UI |
| `GET` | `/api/bootstrap` | 控制台聚合首屏数据（状态 / 分页节点 / 端口 / 池 / 分组 / 订阅 / 中转） |
| `GET` | `/api/status` | 服务与引擎状态（关注 `ready` 与 `listening_ports`） |
| `POST` | `/api/import` | 导入订阅 URL 或文本（支持 `group_id` 并入已有分组或 `group_name` 自定义新分组名） |
| `GET/POST/PUT/DELETE` | `/api/groups` | 节点分组管理（重命名自动同步订阅源名、`POST /api/groups/{id}/members` 批量增删成员） |
| `GET/POST/PUT/DELETE` | `/api/pools` | 节点池管理（`GET /api/pools/suggest-port` 推荐空闲端口、冲突精确报错、重启失败自动回滚） |
| `GET` | `/api/nodes` | 节点列表（支持分页、分组、状态、搜索与 `quality`/`ip_quality`/`name` 排序） |
| `POST` | `/api/nodes/rename` | 自定义节点备注名或恢复原名（订阅刷新后自动保留） |
| `POST` | `/api/nodes/delete` | 删除选中节点或清空节点 |
| `POST` | `/api/test/start` | 后台批量测速任务（配合 `GET /api/test/jobs/{id}` 轮询，可选同出口 IP 去重） |
| `PUT` | `/api/assign` | 保存本地端口映射（`GET /api/ports` 查询，`GET /api/ports/{port}/ip` 查出口） |
| `POST` | `/api/test-ports/start` | 后台验证已映射端口（配合 `GET /api/test-ports/jobs/{id}` 轮询） |
| `GET` | `/api/proxy/fastest` | 返回最快可用代理（可加 `check=true` 实时验证） |
| `POST` | `/api/start` / `/api/stop` | 启动 / 停止运行引擎（sing-box + pool-router） |
| `GET` | `/api/traffic/overview` | 流量总览、实时活跃连接与滑动速率（`/api/traffic/entities` 按维度明细） |
| `GET/POST` | `/api/relay/tls-profiles` | 管理 TLS 证书（自签 / Cloudflare DNS-01 ACME / 本地证书路径） |
| `GET` | `/api/relay/suggest-port` | 随机/按起点探测非常用高端口并返回 `ufw_command` |
| `GET/POST` | `/api/relay/listeners` | 管理公网协议接入入口（VLESS Reality / Hysteria2 / TUIC / AnyTLS / SS-2022 / VMess / Trojan） |
| `GET/POST` | `/api/relay/routes` | 编排对外直连/链式节点（`direct` / 单节点 / `selector` 热切换 / `pool`） |
| `POST` | `/api/relay/routes/{id}/switch-exit` | 通过 Clash API 零重启热切换 `selector` 出口 |
| `POST` | `/api/relay/routes/check-batch` | 单临时引擎并发验真多条已启用中转出口 |
| `POST` | `/api/relay/apply` | 预检配置并应用重载 VPS 中转引擎 |
| `GET` | `/api/relay/routes/{id}/export` | 生成分享 URI、二维码、FlClash/Mihomo 1.19+ YAML 与 sing-box JSON |
| `GET` | `/api/relay/subscribe/{token}` | Token 鉴权客户端聚合订阅（支持 `?routes=` 过滤与 `cn_direct`/`global_proxy`/`strict_global`） |
| `GET/POST` | `/api/ip-recon/*` | 单 IP / 节点 / 批量出口 IP 深度风控体检（原生/广播、家宽、C 段与 DNSBL） |

## 开发与测试

```powershell
python -m compileall -q main.py app tests scripts/package-release.py
python -m pytest -q
node --check static/app.js
```

全量测试覆盖导入解析、sing-box / pool-router 配置生成、持久化与原子回滚、sing-box 1.14 多用户流量归属、IP 深度体检、VPS 中转与 FlClash 导出、低配性能档位以及前端 DOM/API 契约（220+ 项测试，全部在隔离临时目录运行，不触碰真实配置与进程）。

快速子集（< 1 秒）：

```powershell
python -m pytest tests/test_parser.py tests/test_generator.py tests/test_store.py tests/test_settings.py -q
```

## 安全说明

- Web 管理台默认仅监听 `127.0.0.1`；任何对公网开放控制台的部署都必须设置强 `admin_key`（`config/app.json` 或 `PPM_ADMIN_KEY`）并配合 HTTPS 反代。
- 本地代理端口无认证，使用 `0.0.0.0` 监听时必须配合防火墙 / 安全组限制来源 IP。
- `config/assignments.json` 与 `.env` 包含凭据与密钥，`.gitignore` 与打包脚本均已严格排除。
- 流量监控仅聚合字节计数与活跃连接数，绝不记录请求 URL、域名或正文内容。

## 相关文档

- 运行、部署与排障手册：[docs/operation.md](docs/operation.md)
- 系统架构与模块职责：[ARCHITECTURE.md](ARCHITECTURE.md)
- 更新日志：[CHANGELOG.md](CHANGELOG.md)

## License

MIT
