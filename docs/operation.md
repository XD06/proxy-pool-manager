# Proxy Pool Manager 运行、部署与打包手册

本文档覆盖 **Windows 本地与服务器运行**、**极低配置 Linux VPS 非 Docker 部署**、**非 Docker 跨平台绿色打包**、**Docker VPS 部署** 以及 **日常运维排障**。

---

## 一、配置文件与目录布局

主要文件位置（均在项目根目录，或由环境变量 `PPM_DATA_DIR` 指定）：

- `config/app.json`：Web 端口、监听地址、代理监听/公开地址、性能档位（`normal`/`low`/`ultra_low`）、管理密钥 `admin_key`。
- `config/assignments.json`：导入节点、分组、订阅来源、测速/IP 体检缓存、端口映射、节点池与链式中转配置（由 Web UI 自动维护）。
- `config/sing-box.json` / `config/pool-router.json`：引擎启动时自动生成，**禁止手改**。
- `config/traffic.db` / `config/ip-recon-cache.db`：SQLite 流量聚合与 IP 体检缓存（不记录请求内容）。
- `bin/`：运行所需的原生二进制（`sing-box`、`pool-router`、`proxycheck`；源码开发模式下也兼容读取 `proxycheck-api/` 下的 Go 二进制）。
- `.env`（可选）：存放 `PPM_*` 或 IP 体检第三方 API Key（参考 `.env.example`，不要提交到 Git）。
- `tmp/server.out.log` / `tmp/server.err.log` / `tmp/server.pid`：非 Docker 服务日志与 PID 文件。

配置优先级永远为：**环境变量 (`PPM_*`) > `config/app.json` > 代码默认值**。

`config/app.json` 常用字段说明：

```json
{
  "host": "127.0.0.1",
  "port": 9000,
  "proxy_listen_host": "127.0.0.1",
  "proxy_public_host": "",
  "clash_api_addr": "127.0.0.1:9090",
  "pool_router_control_addr": "127.0.0.1:9091",
  "domain_resolve_strategy": "ipv4_only",
  "performance_profile": "normal",
  "admin_key": ""
}
```

- `host` / `port`：Web 控制台监听地址与端口（修改后需重启 Web 服务）。
- `proxy_listen_host`：代理端口监听网卡。本机填 `127.0.0.1`，供局域网/外网连接填 `0.0.0.0`。
- `proxy_public_host`：复制链接、聚合订阅、二维码和 curl 命令中显示的连接地址（公网 IP 或域名；留空时自动从访问控制台的 Host 推断）。
- `domain_resolve_strategy`：默认 `ipv4_only`（避免海外 VPS 劣质 IPv6 导致超时/重置；留空则交给 sing-box 默认策略）。
- `performance_profile`：`normal` / `low` / `ultra_low`（低配 VPS 推荐 `ultra_low`）。
- `go_memlimit` / `go_gc`（可选）：手动覆盖传给 `sing-box` 与 `pool-router` 的 `GOMEMLIMIT` / `GOGC`。
- `admin_key`：控制台登录密钥；留空为无鉴权（仅限本机 `127.0.0.1`），对外开放时必须设置强密钥。

---

## 二、Windows 运行与部署（非 Docker）

### 方式 1：使用独立免安装绿色版（推荐普通用户，零环境依赖）

从 Releases 下载 `proxy-pool-manager-*-windows-amd64-standalone.zip` 解压至不含特殊字符的目录（如 `D:\ProxyPoolManager`）：

- 无需安装 Python、Go 或 Docker，包内已包含 `ProxyPoolManager.exe` 与 `bin\sing-box.exe`、`bin\pool-router.exe`、`bin\proxycheck.exe`。
- 双击根目录 `start.bat` 即可后台启动并自动打开浏览器 `http://127.0.0.1:9000`。
- 双击 `status.bat` 查看状态，双击 `stop.bat` 停止全部进程，双击 `doctor.bat` 一键自检。

### 方式 2：源码 / 便携版安装

首次安装（自动跳过损坏的 Microsoft Store `WindowsApps\python.exe` 占位符，创建 `.venv`，下载对应 `amd64`/`arm64` 的 `sing-box.exe`，并在安装有 Go 时自动把 `pool-router.exe` 与 `proxycheck.exe` 编译到 `bin\`）：

```powershell
# PowerShell 安装
powershell -ExecutionPolicy Bypass -File .\scripts\install-windows.ps1

# 或直接双击批处理（无需手动处理 ExecutionPolicy）
.\scripts\install-windows.bat
```

如果已手动下载 `sing-box` Windows 压缩包：

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install-windows.ps1 -SingBoxZip "C:\Downloads\sing-box-1.14.8-windows-amd64.zip"
```

### 日常启停、状态与更新

```bat
.\scripts\start-service.bat          :: 后台启动（双击可用）
.\scripts\status-service.bat         :: 查看 Web / sing-box / pool-router 状态
.\scripts\stop-service.bat           :: 停止 Web 与全部代理引擎
.\scripts\doctor.bat                 :: 环境、依赖、二进制与 API 连通自检
```

PowerShell 进阶用法：

```powershell
.\scripts\start-service.ps1 -Open                           # 启动后自动打开浏览器
.\scripts\start-service.ps1 -ProxyListenHost 0.0.0.0        # 允许局域网其他设备连接代理端口
.\scripts\stop-service.ps1 -KeepEngine                      # 仅重启/关闭 Web，不中断正在转发的 sing-box 与 pool-router
.\scripts\update-windows.ps1                                # 一键 git pull + 更新依赖 + 重启服务
```

### Windows 开机自启（任务计划程序）

无需安装 NSSM 等第三方服务工具，直接利用系统自带任务计划程序静默后台自启：

```powershell
# 当前用户登录时静默启动（无需管理员权限）
.\scripts\install-windows-task.ps1

# 或开机未登录即以 SYSTEM 启动（需管理员 PowerShell）
.\scripts\install-windows-task.ps1 -AtStartup

# 随时取消开机自启
.\scripts\uninstall-windows-task.ps1
```

也可以在首次安装时加 `-AutoStart` 一步完成：`.\scripts\install-windows.ps1 -AutoStart`。

### Windows 防火墙放行（仅需给局域网/外部设备连接时）

在管理员 PowerShell 中按需放行对应代理端口（例如 `8001-8020`）：

```powershell
New-NetFirewallRule -DisplayName "ProxyPoolManager Proxies" -Direction Inbound -Protocol TCP -LocalPort 8001-8020 -Action Allow
```

---

## 三、极低配置 Linux VPS 部署（非 Docker，256MB–512MB RAM）

在 256MB / 512MB RAM、1 vCPU、小硬盘（5–10GB）的廉价 VPS 上，Docker 守护进程本身会吃掉 200MB+ 内存与 1GB+ 磁盘，而在 VPS 上编译 Go 二进制也极易触发 OOM。**强烈推荐使用非 Docker 预构建绿色包 + `ultra_low` 档位**：

### 内存与磁盘占用对比

- **Docker 方案**：Dockerd + 容器 + 镜像构建缓存 ≈ 220–350 MB RAM，1.5–2.5 GB 磁盘。
- **非 Docker 绿色包 + `ultra_low`**：Python 管理台（~32 MB）+ `sing-box`（`GOMEMLIMIT=96MiB`，日常 ~22–45 MB）+ 按需 `pool-router`（~8 MB）≈ **55–85 MB 总内存**，**< 120 MB 总磁盘**！

### 1. 准备 Swap（强烈建议 256MB/512MB VPS 先加 512MB–1GB Swap）

```bash
if [ ! -f /swapfile ]; then
  fallocate -l 1G /swapfile || dd if=/dev/zero of=/swapfile bs=1M count=1024
  chmod 600 /swapfile
  mkswap /swapfile
  swapon /swapfile
  echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi
```

### 2. 上传并解压绿色包（无需 Go、无需 Docker）

- **便携版**（~18MB，适合已有 `python3` + `python3-venv` 的 Debian/Ubuntu）：`proxy-pool-manager-*-linux-amd64-portable.tar.gz`（ARM64 选 `linux-arm64`）
- **零依赖独立版**（连 `python3` / `pip` 都不需要）：`proxy-pool-manager-*-linux-amd64-standalone.tar.gz`

```bash
mkdir -p /opt/proxy-pool-manager
tar -xzf proxy-pool-manager-*-linux-amd64-portable.tar.gz -C /opt/proxy-pool-manager --strip-components=1
cd /opt/proxy-pool-manager
```

### 3. 一键注册 systemd 服务并启动

```bash
# --profile auto 会自动检测总内存：<=768MB 启用 ultra_low，<=1536MB 启用 low
# --generate-admin-key 会自动生成 32 位随机强密钥并打印出来
sudo bash install.sh \
  --systemd \
  --start \
  --profile auto \
  --proxy-public 你的VPS公网IP或域名 \
  --generate-admin-key
```

`install-linux.sh` 在极低配 VPS 上会自动完成以下优化：
1. 检测到 `bin/sing-box`、`bin/pool-router`、`bin/proxycheck` 已存在时**跳过下载与 Go 编译**；
2. 检测到独立二进制 `./proxy-pool-manager` 时**跳过 `.venv` 与 `pip`**；
3. `pip install` 启用 `--no-cache-dir`，避免下载缓存撑爆小磁盘/tmpfs；
4. 自动写入 systemd 单元：
   - `LimitNOFILE=65535`（解决默认 1024 FD 导致的并发连接失败）；
   - `EnvironmentFile=-/opt/proxy-pool-manager/.env`（自动加载可选 IP 体检 API 密钥）；
   - `ultra_low` 档位下注入 `GOMEMLIMIT=96MiB`、`GOGC=50`、`MemoryHigh=220M`、`MemoryMax=320M`，防止瞬时流量尖峰导致整机卡死。

### 4. 日常运维与无 systemd 兜底

```bash
sudo systemctl status proxy-pool-manager
sudo systemctl restart proxy-pool-manager
journalctl -u proxy-pool-manager -n 100 -f
bash scripts/doctor.sh
```

在无 systemd 环境（如精简容器 / OpenVZ）下：

```bash
./start.sh
./status.sh
./stop.sh
./doctor.sh
```

离线环境指定本地 `sing-box` 压缩包：

```bash
sudo bash scripts/install-linux.sh --systemd --start --sing-box-archive /tmp/sing-box-1.14.8-linux-amd64.tar.gz
```

### 5. 反代 HTTPS 访问控制台（推荐）

`install-linux.sh` 默认把 Web 控制台安全绑定在 `127.0.0.1:9100`。配合 Caddy 或 Nginx 反代即可 HTTPS 访问：

Caddy 示例：

```text
proxy.example.com {
  reverse_proxy 127.0.0.1:9100
}
```

Nginx 示例：

```nginx
server {
    listen 443 ssl http2;
    server_name proxy.example.com;

    location / {
        proxy_pass http://127.0.0.1:9100;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 120s;
    }
}
```

若启用 HTTPS 反代，可在 `.env` 中写入 `PPM_COOKIE_SECURE=1` 与 `PPM_TRUST_PROXY=1`。

---

## 四、非 Docker 跨平台打包与自动发布

### 本地打包（`scripts/package-release.py`）

在任何装有 Python 3.12+ 与 Go 1.21+ 的开发机（Windows 或 Linux）上即可跨平台生成所有目标包：

```powershell
# 同时打包 Windows amd64 + Linux amd64 + Linux arm64 全部便携包
python scripts/package-release.py --target all --mode portable

# 指定版本号与 sing-box 版本，并复用本地已下载的 sing-box
python scripts/package-release.py --target windows-amd64 --target linux-amd64 --mode portable --version v1.5.0 --sing-box-version 1.14.8 --use-local-sing-box

# 打包当前系统零 Python 独立版（先 pip install pyinstaller）
python scripts/package-release.py --mode standalone --version v1.5.0
```

脚本保证：
- 使用 `CGO_ENABLED=0 -trimpath -ldflags="-s -w"` 静态编译精简 Go 二进制；
- 即使在 Windows 上打 Linux `.tar.gz`，也会自动转换 `.sh` 为 LF 换行并赋予 `0755` 执行权限；
- 自动产出 `dist/SHA256SUMS.txt` 校验文件；
- 绝不会把本机 `config/app.json`、`config/assignments.json`、`.env`、`*.db`、`AGENTS.md` 打进发布包。

### GitHub Actions 自动构建发布

工作流位于 `.github/workflows/release.yml`：
- 推送 `v*` 标签（如 `git tag v1.5.0 && git push origin v1.5.0`）自动在 `windows-latest` 与 `ubuntu-latest` 上并行打包：
  - `proxy-pool-manager-v*-windows-amd64-standalone.zip`
  - `proxy-pool-manager-v*-windows-amd64-portable.zip`
  - `proxy-pool-manager-v*-linux-amd64-standalone.tar.gz`
  - `proxy-pool-manager-v*-linux-amd64-portable.tar.gz`
  - `proxy-pool-manager-v*-linux-arm64-portable.tar.gz`
  - `SHA256SUMS.txt`
- 也可在 GitHub Actions 页面点击 **Run workflow** 手动触发预构建测试。

---

## 五、Docker 部署到 VPS（1GB+ RAM）

```bash
cp config/app.docker.example.json config/app.json
sed -i 's/change-this-admin-key/你的强管理密钥/' config/app.json
docker compose up -d --build
```

- 默认仅暴露 `127.0.0.1:9100` 给本机 Nginx / Caddy 反代。
- 若需开启 VPS 链式中转（尤其是 Hysteria2 / TUIC UDP 端口），推荐创建 `docker-compose.override.yml` 使用 `network_mode: host` + `ulimits.nofile: 65535` 并通过宿主机 UFW 放行对应端口：

```yaml
services:
  proxy-pool-manager:
    network_mode: host
    ports: !reset []
    environment:
      PPM_HOST: "127.0.0.1"
      PPM_PORT: "9100"
      PPM_PROXY_LISTEN_HOST: "0.0.0.0"
      PPM_PROXY_PUBLIC_HOST: "你的VPS公网IP或域名"
      PPM_CLASH_API_ADDR: "127.0.0.1:19090"
      PPM_POOL_ROUTER_CONTROL_ADDR: "127.0.0.1:19091"
      PPM_COOKIE_SECURE: "1"
      PPM_TRUST_PROXY: "1"
    ulimits:
      nofile:
        soft: 65535
        hard: 65535
```

- 务必持久化 `./config:/app/config`（保留 Reality 私钥、节点映射、ACME 证书与流量库）。

---

## 六、VPS 链式中转与 Cloudflare 证书要点

1. **VLESS Reality**：免域名、免证书，自动生成密钥对与高位随机端口，最抗封锁。
2. **Hysteria2 / TUIC / AnyTLS / Trojan**：可选择**一键 10 年自签**（客户端自动携带 `insecure=1`）或 **Cloudflare DNS-01 ACME**（无需 80 端口，需提供具备 `Zone:DNS:Edit` 权限的 API Token）。
3. **Cloudflare DNS 必须使用「灰色云朵（仅 DNS）」**：橙色代理云朵会拦截非标准 TCP/UDP 端口。
4. **防火墙放行**：VLESS / AnyTLS / Trojan / VMess 放行 TCP；Hysteria2 / TUIC 放行 UDP；Shadowsocks 同时放行 TCP + UDP。面板内每条中转卡片可直接一键复制对应 `ufw allow` 命令。

---

## 七、常见排障速查

### 1. VPS 上 IP 查询成功，但访问 Google/AI 出现 `Connection reset` 或超时
- 确认 `config/app.json` 中 `"domain_resolve_strategy": "ipv4_only"` 已启用（新版本默认开启，自动快速拒绝 `::/0` 避免劣质 IPv6 卡死 10 秒以上）。
- 用本机 `curl -v --proxy "http://127.0.0.1:端口/" https://www.google.com/generate_204 --max-time 15` 区分是上游出口节点问题还是客户端到 VPS 链路问题。

### 2. 低配 VPS 出现 `too many open files` 或内存飙升
- 运行 `bash scripts/doctor.sh` 检查 `ulimit_n` 与 `ram`/`swap`。
- 确认使用 `systemd` 启动（已设 `LimitNOFILE=65535`），并在 `config/app.json` 设置 `"performance_profile": "ultra_low"` 与 `"go_memlimit": "96MiB"`，再重启服务。

### 3. Windows 双击 `start-service.bat` 提示找不到 Python
- 若你使用源码/便携版且系统只装了微软商店的 `python.exe` 空壳，请从 [python.org](https://www.python.org/downloads/windows/) 安装 Python 3.12+（勾选 `Add python.exe to PATH`），或直接改用**零依赖 Windows 独立版**（`*-windows-amd64-standalone.zip`）。

### 4. 修改了前端页面后浏览器仍是旧界面
- 检查响应 HTML 中 `/static/app.js?v=...` 的版本参数，或按 `Ctrl+F5` 强制刷新；Docker 部署时可更新 `PPM_ASSET_VERSION`。

## 安全提醒

- **本地代理端口无认证**：将 `proxy_listen_host` 设为 `0.0.0.0` 时，必须通过防火墙 / 安全组限制来源 IP，切勿裸露公网。
- **管理控制台鉴权**：公网可访问的控制台必须配置强 `admin_key`（`config/app.json` 或 `PPM_ADMIN_KEY`）。
