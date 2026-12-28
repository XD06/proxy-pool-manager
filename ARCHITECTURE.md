# 系统架构全景 (Architecture Overview)

> 真理源：`requirements.txt` / `Dockerfile` / `app/` / `proxycheck-api/go.mod` / `scripts/package-release.py` / `config/app.example.json`（2026-12-28 核验）。
> 历史设计（2026-06-04）与审计（2026-07-21）已移入 `docs/archive/`（本地专用），与本文冲突时以本文 + 代码为准。

## 1. 系统全景

```mermaid
graph TD
    User[账户/浏览器 curl] --> Router[pool-router Go 入口<br/>公网代理端口 8001+]
    User2[本机直连] --> SingBox[sing-box 引擎<br/>mixed inbound 每端口一节点]
    Router --> SingBox
    SingBox --> Nodes[远端代理节点<br/>VLESS/VMess/SS/Trojan/Hysteria2/TUIC/AnyTLS]
    Web[浏览器控制台<br/>4 Tab] --> API[Python FastAPI 管理面<br/>127.0.0.1:9000 本地 / 9100 Docker]
    API --> Gen[配置生成]
    Gen --> SingBox
    API --> Engine[进程管理<br/>engine + pool_router]
    API --> State[(assignments.json<br/>节点/映射/测速缓存)]
    API --> Traffic[(traffic.db<br/>SQLite 流量采样)]
    Test[临时测速引擎<br/>动态端口] --> Nodes
    Check[proxycheck 二进制] --> User
    API -.-> Geo[GeoIP 五源回退<br/>geojs/ipwho/freeipapi/ipinfo/ip-api]
```

核心原则：**Python 永不在正式数据路径上**。代理流量只走 `pool-router（Go）→ sing-box（Go）→ 远端节点`。
Python 只做导入解析、配置生成、进程启停、状态聚合、Web 管理。测速/出口查询是 Python 主动发起的探测流量，不是业务流量。

## 2. 模块划分与依赖边界

- **`main.py`**：唯一入口。自动加载根目录 `.env`、`create_app()` + `uvicorn.run(app, ...)`，支持 `--host`/`--port`/`--open`/`--info`，同时兼容源码运行与 PyInstaller 独立可执行文件，默认单 worker，禁止加 `--workers`（状态/Job/会话/进程句柄全在进程内）。
- **`app/api.py`**（组合根）：装配 `create_app()`（含 `GZipMiddleware` 与 `?v=` 静态资源不可变缓存）、全部 REST 路由（含单次往返聚合首屏接口 `GET /api/bootstrap`）、并发停机（`pool-router` + `sing-box` `asyncio.gather`）、后台循环（订阅刷新 / 定时清理 / 流量采样 / 引擎与路由自愈，周期随 `performance_profile` 自适应）、防抖落盘。路由只读 `app_state` + 调模块函数，禁止在路由里拼 sing-box JSON。
- **`app/settings.py`**：唯一配置源。区分只读资源 `BUNDLE_DIR`（`templates/` / `static/`）与可写数据根目录 `ROOT_DIR`（支持 `PPM_DATA_DIR` 与 PyInstaller 冻结目录，`config/` / `bin/`）+ 读取优先级 `环境变量 > config/app.json > 代码默认` + `normal`/`low`/`ultra_low` 三档性能与 `go_subprocess_env()`（`GOMEMLIMIT`/`GOGC`）。`host/port` 需重启 Web 生效；`proxy_listen_host` / `clash_api_addr` / `domain_resolve_strategy` 在下次生成配置时生效。
- **`app/parser.py`**：订阅/文本 → sing-box outbound 列表。支持 Clash YAML（含 `http`/`socks5`）/ Base64 订阅 / 协议链接（含 `http://`/`https://`/`socks5://`/`socks5h://`/`socks4://`/`socks://`）及六种常见单行代理（`ip:port:user:pass` / `user:pass:ip:port` / `user:pass@ip:port` / `ip:port@user:pass` / `ip:port`）。坏行跳过 + warnings，订阅下载流式限长 32MB 并拦截重定向私有地址。
- **`app/generator.py`**：纯函数，`AppState` → `sing-box.json` / `pool-router.json`。同时负责本地 `mixed` 端口、节点池 `18000+` 内部端口，以及 VPS 中转多协议入站（`vless`/`hysteria2`/`tuic`/`anytls`/`shadowsocks`/`vmess`/`trojan`，按协议注入正确 ALPN `h3`/`h2,http/1.1`、TLS 1.3 `min_version`、TUIC `auth_timeout`/`heartbeat`、Hysteria2 BBR 默认、AnyTLS `padding_scheme` 与生产出站会话池、Reality `max_time_difference: 2m`、TCP/`direct` 出站 `connect_timeout`/`tcp_keep_alive` 且禁止对 UDP/AnyTLS 加 `tcp_fast_open`）、默认 `ipv4_only` DNS + 目的 `::/0` 快速 `reject`（防止 VPS IPv6 路由故障导致 10s 卡死，设 `PPM_DOMAIN_RESOLVE_STRATEGY=prefer_ipv4` 可按需重新放行 IPv6）与 `default_domain_resolver`（纯中转路由跳过无意义 `sniff` 降低首包延迟）、`sing-box 1.14+` 共享 `certificate_providers`（`<1.14` 回退内联 `tls.acme`）、`selector`/`pool` 桥接与 HTTP/Pool 出口 `hijack-dns` + `udp:443 reject` 兼容规则。
- **`app/engine.py` / `app/pool_router.py`**：唯一能 spawn/kill 子进程的模块。启动前必 `sing-box check`，启动后以 40ms 快速端口/控制口探测就绪。Windows 下通过 Win32 `CreateToolhelp32Snapshot` 零开销筛选 `sing-box.exe`/`pool-router.exe` PID 并对命令行做短时 TTL 缓存；复用环回 `httpx.AsyncClient` 连接；进程归属严格按命令行配置文件路径判定，禁止按二进制路径粗暴匹配。
- **`app/tester.py` / `app/proxy_check.py`**：探测面。节点测速用临时引擎 + 动态空闲端口（不再固定 `19001`），`validate_proxy_port` 并发执行连通测速与 3 路出口 IP 竞速，单节点探测跳过子进程 preflight；端口验证走已运行引擎；`proxycheck` 二进制做本地质量检测。测速与正式引擎禁止并发互踩（正式启动时测速运行中返回 409）。
- **`app/traffic.py`**：`traffic.db` 双路增量采样（WAL + `synchronous=NORMAL`/`temp_store=MEMORY`；运行中约 3 秒采样 `pool-router` 端口/节点池计数器 + `sing-box` Clash API `/connections` 追踪 VPS 链式中转与直连端口及短连接汇总），只存增量聚合，不存请求内容。超过 35 天的桶/事件由流量采样循环每小时清理。
- **`app/geoip.py`**：出口 IP 地理缓存，失败 1 小时重试，后台信号量限流。过期条目由任务清理循环每小时淘汰，避免状态文件无限膨胀。
- **`app/ip_intel.py` / `app/iprecon/`**：内置零第三方依赖的 `ip-recon/v2` 多源 IP 体检服务（或可选通过 `IP_RECON_URL` 连接外部实例），聚合 15 路权威/风控/Cloudflare Radar 数据，结合五大 RIR（`ARIN`/`RIPE`/`APNIC`/`LACNIC`/`AFRINIC`）管辖地理、NIR、RDAP 登记国、持有人地址与 ASN 归属国交叉校验精准识别跨区广播与原生 IP，并采用校准连续风控评分模型（0–100 综合投票+第三方分+C段/Radar上下文）与 6 小时 SQLite WAL + LRU 缓存（`config/ip-recon-cache.db`）；启动时后台预热 Tor 出口表并支持 3 秒全局预算、`nocache` 刷新回写缓存、域名服务器回退解析、`.env` 密钥自动加载、批量去重体检 Job 以及持久化节点质量摘要（`ip_recon_summaries`）、质量排序（`sort=ip_quality`）及链式中转可搜索/按质量排序出口选择器。
- **`app/store.py`**：`assignments.json` 原子落盘（tmp + replace），损坏自动备份（`assignments.json.bak-*`），加载失败永不丢弃内存中的可用状态。
- **`app/models.py` / `app/schemas.py`**：数据模型与请求/Job 模型。金额式“禁止裸类型”类规则在此层收敛校验（端口范围、保留端口、tag 存在性）。
- **`app/jobs.py`**：三类后台 Job（节点测速 / 端口验证 / 本地检测），带保留时长与上限，超时清理。
- **`app/httpclient.py`**：共享 httpx SSL 上下文（Windows 证书库加载阻塞事件循环，禁止每请求新建 client）。
- **`app/utils.py`**：无 `create_app()` 闭包依赖的纯工具（端口探测、doctor 命令、默认验证 URL）。
- **`app/routes/auth.py`**：`admin_key`（`config/app.json` 或 `PPM_ADMIN_KEY`）为空即无鉴权；会话 8 小时 TTL，5 次失败锁定 60 秒。
- **`app/relay.py` / `app/routes/relay.py`**：VPS 中转控制面与客户端导出（Reality/自签证书密钥生成且自签默认伪装 SNI `www.bing.com`、随机非常用高端口探测 `/api/relay/suggest-port`（受 `PPM_RELAY_PORT_RANGE` 约束，默认 `20000-59999`）、UFW 放行命令生成、敏感凭据脱敏、Clash API 热切换、单引擎并发批量出口验真 `POST /api/relay/routes/check-batch`、删除路由/入口/节点后立即重载引擎并 `wait_for_ports_released` 等待 TCP/UDP 端口释放、批量 `inspect_tcp_ports`/`inspect_udp_ports` 检测与 `X-Forwarded-Proto` 识别、单节点完整 Clash Meta YAML（含 `keep-alive`、`cache-algorithm: arc`、VLESS `xudp`/禁 `smux`、TUIC/AnyTLS 会话保活）+ `clash://install-config` 扫码导出 `/api/relay/routes/{id}/export`，以及支持 `?routes=` 多节点子集与 `?rule_mode=` 的 Token 订阅 `/api/relay/subscribe/{token}`）。
- **前端（`templates/index.html` + `static/`，无构建）**：统一 54px 单行顶栏 + 4 Tab（`test` / `assign` / `dashboard` / `monitor`，`import` 已并入 `test`，`assign` 包含一键 VPS 链式中转向导），支持 Vitals Bento 5 预设主题色盘（跟随系统 / 浅色 / 纸张 / 深色 / 终端）与 `prefers-reduced-motion`。默认采用 `GET /api/bootstrap` 单请求加载、非活动 Tab 懒渲染、Clash 风格紧凑节点卡片网格（支持网格/列表切换与 `content-visibility: auto`）、500ms 测速流式就地 DOM 补丁、单帧合并滑块及乐观状态切换。`app.js` 引用的 DOM id / `data-tab` / `/api/*` 路径由 `tests/test_frontend_contract.py` 锁定，改 UI 必先跑它。
- **Go（`proxycheck-api/` → 打包/安装后位于 `bin/`）**：`proxycheck`（质量检测）与 `pool-router`（公网入口：普通/加权/固定时间窗轮询、排空、拨号失败跳过，转发使用 128KB `sync.Pool` 缓冲、单后端零分配快路径与 `TCP_NODELAY`/KeepAlive 调优）。运行时优先查找 `bin/`，兼容回退到 `proxycheck-api/`；低内存档位（`low`/`ultra_low`）启动 `sing-box` 与 `pool-router` 时自动注入 `GOMEMLIMIT` 与 `GOGC`。`Dockerfile` 用 `golang:1.22` 构建，`go.mod` 声明 `go 1.21`；`scripts/package-release.py` 支持跨平台静态编译非 Docker 发布版。
- **`proxy-port-api/`**：独立 Node TS 辅助，仅 `scan` 脚本，非运行时依赖，不要把它的依赖并入 Python 运行时。

依赖方向只允许：`Web → API →（parser/generator/engine/tester/traffic/store）→ 二进制/文件`。禁止反向：前端直读 `config/`、generator 启动进程、tester 写正式配置。

## 3. 关键数据流向

- **导入与分组**：`POST /api/import {url|text, group_id?, group_name?}` → `parser.import_nodes`（重定向跟随 + 浏览器 UA）→ 去重（`server:port:credential` + 变体指纹后缀）→ 自动创建/归入目标分组 → `save_later()` 防抖落盘；分组支持重命名（同步订阅源名）与 `POST /api/groups/{id}/members` 增删成员。
- **测速**：`POST /api/test/start` → 建 Job → 临时引擎（预检隔离坏配置）→ 逐节点 HTTP 延迟（默认 gstatic 204，可自定义单 URL）→ 每完成一个即写 Job + 排序（可用优先、延迟升序、失败随后）→ 可选按出口 IP 去重（只保留同 IP 最快）。
- **分配**：`PUT /api/assign` → 校验（1024–65535、tag 存在、保留端口：Web/Clash-API/pool-router 控制口不可占）→ 保存 → 运行中则全量重启引擎 + 路由（已知取舍：会断开所有端口活动连接）。
- **启动**：`POST /api/start` → `generate_config` → `sing-box check` → `stop` 旧进程 → `start` → 等 `runtime_ports()` 全部监听 → 返回 `expected/listening/ready`。
- **状态与首屏**：`GET /api/status` 永不做阻塞式全端口扫描；监听集合由后台循环每 5 秒刷新，前端仅在页面可见时每 15 秒轮询。首屏由 `GET /api/bootstrap` 合并为单次刷新读取，非当前 Tab 延后按需渲染。
- **验证**：`POST /api/test-ports/start` → 逐端口 `validate_proxy_targets`（默认 webshare + google/gstatic + cloudflare，或单一自定义 URL）→ 出口 IP 提取 → GeoIP 富化 → 写 `latency_cache` / `exit_ip_cache`。
- **流量**：运行中每 3 秒并发采样 `pool-router` 与 `sing-box` Clash API `/connections`（兼容 sing-box 1.14 `metadata.type` 与 `rule` 中的 `inbound=relay-in-*` + `auth_user=*` 精准归属多用户中转、基线防尖峰、跳过全 0 空桶）→ `traffic_store` 按端口/链式中转/节点池/节点聚合 → 输出实时活跃连接数与 15 秒滑动速率。
- **订阅**：后台 15 秒 tick，多源独立计时（重启后按 `last_refresh_at + interval` 续算而非归零），支持三种覆盖策略（`smart` 智能同步：空源保护 + 清理退场孤立节点 + 按原名自动迁移已绑定端口/节点池/中转引用并自动重载引擎 + 保护无替代的在用节点；`prune_failed` 仅清失效/未测旧节点；`append` 增量保留）。

## 4. 核心抽象与设计模式

- **一端口一节点**：`port_mappings: {port: {node_tag}}` + `pools: [{listen_port, members, weights}]`，持久化于 `assignments.json`（`version` + `updated_at`）。
- **双模式运行**：router 可用时公网流量走 `pool-router`（`proxy_listen_host:8001+`），`sing-box` 退为内部出站层；router 不可用时 `sing-box` 直接监听代理端口。`config_matches_state`（生成配置端口 vs 内存期望端口）用于发现测试污染或外部改动。
- **Job 轮询**：长任务（测速/验证/检测）一律 `POST .../start → {job_id}` + `GET .../jobs/{id}` 渐进返回，前端逐条渲染，禁止等全量。
- **保留端口**：Web 端口 + Clash API 端口 + pool-router 控制口永不可分配；`POST /api/ports/check` 与保存校验共用同一 `reserved_ports()`。
- **错误风格**：API 返回 `{detail}` 或结构化 `{ok, error, targets[]}`，禁止抛裸异常穿透为 500（订阅下载失败已转译）。

## 5. 外部依赖与集成点

- sing-box releases（`SagerNet/sing-box`，默认 `1.14.8`）：引擎 + `check` 校验 + Clash API（`experimental.clash_api`）。
- GeoIP 五源：`geojs → ipwho → freeipapi → ipinfo → ip-api`，失败项 1 小时后重试。
- IP 深度体检（`app/iprecon/`）：免 Key 直连源（ip-api / ipwho.is / ipinfo / rdap / ripestat / ipok / tor-exitlist / dnsbl 等）与可选 `.env` 免费 Key 源（proxycheck / ipapi.is / ipregistry / abuseipdb / scamalytics / ip2location / Cloudflare Radar）。
- 出口/验证目标：`ipv4.webshare.io` / `api.ipify.org` / `google/gstatic generate_204` / `cloudflare trace`，均可被自定义 URL 替代（单 URL 模式不混入默认目标）。
- **部署与低配档位**：`Dockerfile`（`python:3.12-slim` + Go 构建 + sing-box 下载）与 `docker-compose.yml`（控制台 `127.0.0.1:9100`，反代示例见 `docs/operation.md`）；非 Docker 部署支持 Windows 独立版/便携版（含任务计划程序自启）与 Linux 预构建绿色包（`scripts/package-release.py` + `scripts/install-linux.sh --systemd --profile auto` + `.github/workflows/release.yml`）；`app/settings.py` 区分只读资源 `BUNDLE_DIR` 与可写数据 `ROOT_DIR`/`PPM_DATA_DIR`，提供 `normal`/`low`/`ultra_low` 三档性能配置（`ultra_low` 下自动收紧并发、10s 采样、跳过 Tor 启动预热并向 Go 子进程注入 `GOMEMLIMIT=96MiB` / `GOGC=50`）。

## 6. 技术债务与已知取舍

- 代理端口无认证的开放代理：`mixed` inbound 无 `users`，`0.0.0.0` 监听时必须靠防火墙/安全组/IP 白名单限制，禁止直接裸露公网。
- 本地 `config/app.json` 默认无 `admin_key` 且 `host=127.0.0.1`：本机安全，任何向局域网/公网暴露控制台的行为必须先设强 `admin_key`（或 `PPM_ADMIN_KEY` / `--generate-admin-key`）。
- 任何映射/池变更全量重启：实现简单但会短暂中断活动连接（前端节点池保存已增加代理断连自动重连确认与服务端失败原子回滚）；`selector` 链式中转出口已支持经 Clash API 零重启热切换。
- sing-box 严格 JSON 解码：未知字段即整份配置失败。历史教训（Reality `spider_x`、TUIC `heartbeat` 裸数字）已在解析层清洗，新增协议字段必须先过 `sing-box check` 实测。
- 端口可用性检测有 TOCTOU（检测→关闭→启动窗口），启动前等待 + 明确报错为当前缓解，非根治。
