# VPS 链式代理与多协议中转节点设计方案（VPS Relay & Chained Proxy）

- **状态**：待确认（Draft for Review）
- **日期**：2026-12-07
- **关联目标**：将 `proxy-pool-manager` 扩展为可部署于 VPS 的「多协议防封锁接入 + 多出口IP（直连 / 家宽 HTTP & SOCKS5 / 机场节点 / 池化与热切换组）自由编排」控制面

---

## 1. 背景与核心问题

### 1.1 为什么客户端直接做链式代理经常只对 Shadowsocks 有效
用户常见的跨区链路需求为：`中国大陆客户端 -> 可直连海外 VPS 节点 -> 住宅/家宽代理（HTTP/SOCKS5）或落地机场节点`。在本地客户端直接串接代理时，经常遇到以下兼容性问题：

1. **UDP 协议栈断层**：多数商业/家宽 HTTP 代理只实现 TCP `CONNECT`，不支持 UDP；如果客户端尝试经由 HTTP 代理建立 Hysteria2 / TUIC（基于 QUIC/UDP）或将 UDP DNS / HTTP3 流量直通链路，连接会直接超时或静默丢包。
2. **外层与内层隧道嵌套兼容性限制**：部分客户端实现对 `VLESS-Reality / Vision`、`AnyTLS` 等带有流控或内层 TLS 接管的协议做二次 `dialer-proxy` 时存在握手或 Mux 限制，仅传统 Shadowsocks 能较稳定地被当作裸字节流转发器。

### 1.2 本方案的解决思路
让 **VPS 上的单一 `sing-box` 引擎（实测已升级至 `sing-box 1.14.8`）** 承担「外层隧道终结 + 内层按用户/按端口出站路由」：

- **外层接入（Client ↔ VPS）**：使用稳定抗封锁的协议终结客户端连接（`VLESS Reality/TLS`、`Hysteria2`、`TUIC`、`AnyTLS`、`Shadowsocks-2022`、`Shadowsocks`、`VMess`、`Trojan`）。
- **内层出站（VPS ↔ 最终出口）**：`sing-box` 解开外层后直接按规则路由到 `direct`（VPS 原生 IP）、导入的 `HTTP/HTTPS/SOCKS5` 家宽节点、机场节点、`selector` 热切换组，或桥接至本机 `pool-router` 节点池。
- **HTTP 出口兼容保护**：当出口指向纯 TCP 型 HTTP 代理（或经由 TCP 层的 `pool-router` 池）时，生成配置自动对该路由生效 `sniff`、`hijack-dns` 与 `udp:443 -> reject`（迫使浏览器/应用降级走 TCP HTTPS/HTTP2），从根源解决“一链就断/UDP 卡死”问题。

---

## 2. 设计原则与边界（Non-Goals）

1. **单核架构（仅 `sing-box`）**：不引入 Xray/Mihomo 等第二套代理内核。本地二进制与项目构建参数已验证包含 `with_quic,with_utls,with_acme,with_clash_api,with_gvisor` 等特性且支持 `generate reality-keypair / tls-keypair / uuid / rand`，足够覆盖全部接入与出站协议及证书自动化。
2. **Python 永不在业务数据路径上**：管理面板仅负责配置校验、状态持久化、生成 `sing-box.json` / `pool-router.json`、子进程生命周期管理及调用 Clash API 热切换；实际流量 100% 由 `sing-box`（及可选 `pool-router`）转发。
3. **100% 兼容现有本地模式**：现有的 `8001+` 本地无认证 `mixed` 端口映射、节点测速去重、节点池与 `TrafficStore` 统计、`GET /api/status` 契约与 `tests/test_frontend_contract.py` 冻结规则完全保留，VPS 既可纯跑 Relay 模式，也可同时开启本地测试端口。
4. **本期明确不做（YAGNI 边界）**：
   - 不在服务端自动执行 `iptables` / `nftables` 的 Hysteria2 端口跳跃脚本（在 UI 与运维文档中说明宿主机端口映射即可）。
   - 不修改 `pool-router` 为全协议 UDP 路由器；Relay 路由指向节点池时，由 `sing-box` 通过内部 `socks` 出站接入本机 `pool-router` 端口，零改动复用现有轮换/权重/时间窗策略。

---

## 3. 整体架构设计

采用**双层中转模型（入口层 `RelayListener` + 出口节点层 `RelayRoute`）**，同时支持「单端口多用户复用」与「一出口一独立端口」两种部署习惯：

```text
+--------------------+      抗封锁协议 (VLESS/Hy2/TUIC/AnyTLS/SS2022/VMess/Trojan)
|  大陆客户端设备     | ============================================================> +
|  - 直连节点 (Direct)|                                                               |
|  - 家宽节点 A (HTTP)|                                                               v
|  - 家宽节点 B (SOCKS)|                                                  +--------------------------+
|  - 热切换组节点     |                                                  |   VPS sing-box 1.13.x    |
+--------------------+                                                   |  relay-in-{listener.id}  |
                                                                         |  (TCP / UDP / QUIC 监听) |
                                                                         +------------+-------------+
                                                                                      |
                                                     按 (inbound, auth_user) 或单用户端口路由匹配
                                                                                      |
                 +---------------------+----------------------+-----------------------+----------------------+
                 |                     |                      |                       |                      |
                 v                     v                      v                       v                      v
         +---------------+     +---------------+     +----------------+     +------------------+     +-----------------+
         |   direct      |     | node (ProxyNode)|   | selector 出站  |     | pool 内部出站     |     | HTTP 出口保护链 |
         | VPS 本机 IP   |     | http/socks5/  |     | 零重启 Clash   |     | socks -> 127.0.0.1|     | sniff +         |
         | 直接出海       |     | vless/hy2/... |     | API 热切换出口 |     | :{pool.listen_port}|    | hijack-dns +    |
         +---------------+     +---------------+     +--------+-------+     +--------+---------+     | udp:443 reject  |
                                                              |                      |               +-----------------+
                                                              v                      v
                                                     候选 ProxyNode 列表    pool-router -> 18000+ sing-box 成员节点
```

### 3.1 为什么推荐“双层模型”兼顾单端口多用户与独立端口

| 模式 | 适用协议 | 工作方式 | 优缺点与适用场景 |
| :--- | :--- | :--- | :--- |
| **单端口多用户（默认推荐）** | `vless`、`hysteria2`、`tuic`、`anytls`、`shadowsocks (2022)`、`vmess`、`trojan` | 同一个 `RelayListener`（如 `443/tcp` VLESS-Reality 或 `8443/udp` Hysteria2）可挂多个 `RelayRoute`，每个节点拥有独立 `uuid/password`（对应 `auth_user`），`sing-box` 依据入站凭证分别路由到直连或不同家宽出口。 | 极省公网端口、防火墙只需放行 1~2 个端口；不同出口在客户端看来依然是完全独立的节点。 |
| **独立单端口模式（`single_user = true`）** | 全部协议；**传统 AEAD `shadowsocks` 强制开启** | 一个 `RelayListener` 仅绑定 1 条 `RelayRoute`，按 `inbound` 标签直接匹配路由，不依赖多用户 `auth_user`。 | 适配传统 `ss`（不支持多用户密码路由），或满足需要按端口级做流量隔离/端口限速的场景。 |

---

## 4. 数据模型与状态持久化

在 `app/models.py` 的 `AppState` 中新增以下模型，统一随 `config/assignments.json`（由 `StateStore` 原子落盘与损坏备份）持久化：

### 4.1 `TlsProfile`（TLS 证书配置）
```python
class TlsProfile(BaseModel):
    id: str
    name: str
    mode: Literal["acme_cloudflare", "self_signed", "custom_files"]
    domain: str = ""                     # acme_cloudflare 必填；self_signed 可选 SAN/CN（默认 "localhost"）
    cloudflare_api_token: str = ""       # 仅 acme_cloudflare 使用（需 Cloudflare Zone:DNS:Edit 权限）
    acme_email: str = ""                 # 可选 ACME 联系邮箱
    cert_pem: str = ""                   # self_signed 模式内联证书 PEM
    key_pem: str = ""                    # self_signed 模式内联私钥 PEM
    cert_path: str = ""                  # custom_files 模式服务器证书路径
    key_path: str = ""                   # custom_files 模式服务器私钥路径
    fingerprint_sha256: str = ""         # 展示用证书指纹
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)
```

### 4.2 `RelayListener`（公网协议接入入口）
```python
class RelayListener(BaseModel):
    id: str
    name: str
    enabled: bool = True
    protocol: Literal["vless", "hysteria2", "tuic", "anytls", "shadowsocks", "vmess", "trojan"]
    listen_host: str = ""                # 空值沿用 settings.get_proxy_listen_host()
    listen_port: int
    public_host: str = ""                # 导出链接域名/IP 覆盖；空值按：acme域名 > proxy_connect_host
    public_port: int | None = None       # NAT/端口转发 VPS 场景下公网映射端口覆盖
    single_user: bool = False            # 传统 AEAD ss 强制 True

    # TLS / Reality 配置
    tls_mode: Literal["none", "reality", "tls"] = "reality"
    tls_profile_id: str = ""             # tls_mode == "tls" 时必填
    reality_server_name: str = "www.microsoft.com"
    reality_handshake_port: int = 443
    reality_private_key: str = ""        # sing-box generate reality-keypair 自动生成
    reality_public_key: str = ""
    reality_short_ids: list[str] = Field(default_factory=list)
    flow: str = "xtls-rprx-vision"       # 仅 VLESS TCP Reality/TLS 可选

    # 传输层与协议专属参数
    transport_type: Literal["tcp", "ws", "grpc"] = "tcp"
    ws_path: str = "/ws"
    ws_host: str = ""
    grpc_service_name: str = "grpc"
    up_mbps: int = 100                   # hysteria2
    down_mbps: int = 200                 # hysteria2
    obfs_type: Literal["none", "salamander"] = "none"
    obfs_password: str = ""
    congestion_control: Literal["bbr", "cubic", "new_reno"] = "bbr"  # tuic
    zero_rtt_handshake: bool = False     # tuic
    ss_method: str = "2022-blake3-aes-128-gcm"  # shadowsocks
    ss_server_password: str = ""         # SS-2022 服务主密钥（16/32 字节 Base64）
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)
```

### 4.3 `RelayRoute`（对外中转/直连节点）
```python
class RelayRoute(BaseModel):
    id: str
    name: str                            # 导出给客户端显示的节点名（如 "VPS-直连" / "US-家宽-01"）
    enabled: bool = True
    listener_id: str
    auth_user: str                       # 唯一路由用户标识，如 u_<shortid>
    uuid: str = ""                       # vless / tuic / vmess 使用
    password: str = ""                   # hy2 / anytls / trojan / tuic / ss 使用（SS-2022 为单用户密钥）

    # 出口目标
    target_type: Literal["direct", "node", "pool", "selector"] = "direct"
    target_node_tag: str = ""            # target_type == "node" 时指向 ProxyNode.tag
    target_pool_id: str = ""             # target_type == "pool" 时指向 ProxyPool.id
    selector_node_tags: list[str] = Field(default_factory=list)  # target_type == "selector" 候选节点 tag
    selector_include_direct: bool = False                        # 是否将 VPS direct 纳入热切换候选
    selector_default_tag: str = ""       # 持久化当前选中出口（支持热切换后写回）
    remark: str = ""
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)
```

### 4.4 `AppState` 扩展字段
在 `AppState` 新增：
- `tls_profiles: list[TlsProfile] = Field(default_factory=list)`
- `relay_listeners: list[RelayListener] = Field(default_factory=list)`
- `relay_routes: list[RelayRoute] = Field(default_factory=list)`
- `relay_subscription_token: str = ""`（首次读取或触发生成 32 字节安全随机 URL-safe token）

### 4.5 密钥与凭据安全边界
1. **默认脱敏**：API 列表与详情响应默认隐藏 `cloudflare_api_token`（仅返回 `has_token: bool` 与脱敏尾号）、`key_pem`、`reality_private_key`、`ss_server_password`（在只读/前端表格视图不回传私钥明文，更新时留空表示保持原值）。
2. **日志禁敏**：生成临时检测日志或启动失败报告时，过滤/禁止将 `api_token`、用户 `uuid`/`password`、`relay_subscription_token` 写入普通日志。
3. **ACME 状态持久化目录**：每个 `acme_cloudflare` 配置固定落盘到 `CONFIG_DIR / "acme" / profile.id`（即与 `config/assignments.json` 同处于受持久化卷保护的 `config/` 目录，避免容器重建重复向 Let's Encrypt 申请导致触碰速率限制）。

---

## 5. 解析器扩展（支持 HTTP/HTTPS/SOCKS5 家宽代理导入）

当前 `app/parser.py` 的 `SUPPORTED_LINK_SCHEMES` 仅包含 `{"vless", "vmess", "ss", "trojan", "hysteria2", "hy2", "tuic", "anytls"}`。为直接纳管家宽/住宅代理与商业代理池，扩展如下：

### 5.1 URI 与纯文本格式扩展
1. **`SUPPORTED_LINK_SCHEMES` 新增**：`"http"`, `"https"`, `"socks"`, `"socks5"`。
2. **标准代理 URL 解析**：
   - `http://[user[:pass]@]host:port[#name]` -> `sing-box` `"type": "http"` 出站。
   - `https://[user[:pass]@]host:port[?sni=...&insecure=1][#name]` -> `"type": "http"` + `"tls": {"enabled": true, ...}`。
   - `socks://...` 与 `socks5://[user[:pass]@]host:port[#name]` -> `"type": "socks"`, `"version": "5"`。兼容常见工具导出的 `socks://base64(user:pass)@host:port` 及 `socks://base64(user:pass@host:port)` 编码格式。
3. **商家裸文本格式解析**（粘贴家宽批量列表常用）：
   - `ip:port`
   - `ip:port:user:pass`（注意口令中可能含 `:`，按最多 3 次切分 `split(":", 3)` 并严格校验第 2 段为合法整数端口，IPv6 采用 `[addr]:port...` 格式识别）
   - `user:pass@ip:port`
   - 在 `ImportRequest` 中新增 `raw_proxy_protocol: Literal["http", "socks5"] = "http"` 参数，供用户在导入面板一键指定无协议头裸行按 HTTP 还是 SOCKS5 入库。
4. **Clash YAML 节点解析扩展**：
   - 支持 `type: http` / `type: socks5`（映射 `server`、`port`、`username`、`password`、`tls`、`skip-cert-verify`、`sni`）。

### 5.2 节点兼容标签与测速支持
- 导入后的 `http` / `socks` `ProxyNode` 直接进入现有节点库，**无缝支持现有 `tester.py` 临时引擎批量测真延迟、获取出口 IP、GeoIP 归属地与同 IP 去重**，让用户在编排链式节点前先用现有能力把真可用、不重复的家宽出口筛出来。
- 为 `http` 类型节点标注只读特征标志（如前端渲染 `HTTP · 仅TCP` 标识），提示用户：单独直连本地测试或用于链式路由时，系统已对其启用 DNS 劫持与 QUIC 拦截兼容策略。

---

## 6. `sing-box 1.14.8` 配置生成与实测约束规范

以下所有 `sing-box` 配置格式均已在本机 `bin/sing-box.exe`（`1.14.8`）上通过 `sing-box check` 实测验证：

### 6.1 密钥与自签证书自动生成
- **Reality 密钥对**：调用 `sing-box generate reality-keypair` 解析 `PrivateKey` / `PublicKey`，并生成 16 字符 hex `short_id`。
- **自签 TLS 证书**：调用 `sing-box generate tls-keypair <domain> -m 120`（若不传 `-m` 默认有效期仅 1 个月，因此显式指定 `120` 个月即 10 年；同时其输出顺序为先 `PRIVATE KEY` 后 `CERTIFICATE`，实现时按 PEM 头标 `BEGIN CERTIFICATE` / `BEGIN ... PRIVATE KEY` 显式分类解析，不硬编码块顺序）。

### 6.2 三种 TLS 配置生成格式（`certificate_providers` / `inbound.tls`）
1. **`acme_cloudflare`（强烈推荐有 Cloudflare 域名时使用）**：
   - 在 `sing-box 1.14+` 下优先生成顶层共享 **`certificate_providers`** 并在对应 `inbound.tls` 中通过 `certificate_provider` 引用（多监听端口可安全共享同一张域名证书，无 ACME 锁冲突；并向后支持若外部传入自定义 `1.13.x` 内核版本号时回退到内联 `inbound.tls.acme`）：
     ```json
     "certificate_providers": [
       {
         "type": "acme",
         "tag": "cert-<profile_id>",
         "domain": ["relay.example.com"],
         "data_directory": "/app/config/acme/<profile_id>",
         "email": "<optional>",
         "provider": "letsencrypt",
         "disable_http_challenge": true,
         "disable_tls_alpn_challenge": true,
         "dns01_challenge": {
           "provider": "cloudflare",
           "api_token": "<cf_api_token>"
         }
       }
     ],
     "inbounds": [
       {
         "tls": {
           "enabled": true,
           "certificate_provider": "cert-<profile_id>"
         }
       }
     ]
     ```
   - 优点：**无需开放 VPS 的 80 端口**，通过 Cloudflare DNS-01 验证签发可信 Let's Encrypt 证书，客户端导出无需 `insecure=1`，且 `1.14.8` 多协议同域名共享零冲突。
2. **`self_signed`（无域名零门槛模式）**：
   - 将生成的 `cert_pem` / `key_pem` 直接内联数组写入：
     ```json
     "tls": {
       "enabled": true,
       "certificate": ["-----BEGIN CERTIFICATE-----..."],
       "key": ["-----BEGIN PRIVATE KEY-----..."]
     }
     ```
   - 适配 `Hysteria2`、`TUIC`、`AnyTLS`、`Trojan` 等需要 TLS 的协议；导出分享链接时自动携带 `insecure=1` / `allowInsecure=1`。
3. **`custom_files`**：
   - 写入 `"certificate_path": "<cert_path>", "key_path": "<key_path>"`。

### 6.3 各协议 `inbound` 与路由匹配生成细节
1. **入站标签与用户标识**：
   - 每个启用的 `RelayListener` 生成入站 `"tag": f"relay-in-{listener.id}"`。
   - `auth_user` 使用路由唯一名称（如 `route.auth_user = f"u_{route.id}"`），在 `users` 列表中全部赋值为 `"name": route.auth_user`。
2. **协议多用户支持矩阵（已通过 `sing-box check` 验证）**：
   - `vless`（Reality + `flow: "xtls-rprx-vision"` / TLS / WS / gRPC）：`users: [{"name": ..., "uuid": ..., "flow": ...}]`。
   - `hysteria2`：`users: [{"name": ..., "password": ...}]`，支持 `obfs: {"type": "salamander", "password": ...}` 与 `up_mbps`/`down_mbps`（缺省或 0 时忽略客户端带宽限制字段）。
   - `tuic`：`users: [{"name": ..., "uuid": ..., "password": ...}]`，`congestion_control: "bbr" | "cubic" | "new_reno"`。
   - `anytls`：`users: [{"name": ..., "password": ...}]` + `tls`。
   - `shadowsocks`：
     - **2022 系列**（如 `2022-blake3-aes-128-gcm`、`2022-blake3-aes-256-gcm`）：写入监听主密钥 `"password": listener.ss_server_password` + `"users": [{"name": route.auth_user, "password": route.password}]`。
     - **传统 AEAD 系列**（如 `aes-128-gcm`、`chacha20-ietf-poly1305`）：协议本身不支持 `users` 路由数组，强制 `single_user = true`，仅写单 `"password": route.password`，路由规则按 `inbound` 单一匹配。
   - `vmess`：`users: [{"name": ..., "uuid": ...}]` + 可选 `ws` / `tls`。
   - `trojan`：`users: [{"name": ..., "password": ...}]` + `tls`。
3. **内层流量嗅探、DNS 与 HTTP 出口保护规则**：
   - 当存在启用的 `RelayRoute` 需要 DNS 劫持/域名解析时，自动注入 `sing-box 1.13.x` 格式 `dns` 配置及 `route.default_domain_resolver`：
     - `"dns": {"servers": [{"tag": "dns-direct", "type": "udp", "server": "1.1.1.1"}], "final": "dns-direct"}`
     - `"route": {"default_domain_resolver": "dns-direct", ...}`
   - 全局路由首条对 Relay 入站注入非侵入式嗅探：
     `{"inbound": active_relay_inbound_tags, "action": "sniff"}`（提取客户端真实访问域名，使 HTTP `CONNECT` 能把原始域名交给家宽代理本地解析）。
   - 对指向 `http` 类型节点或 `pool` 类型（经 TCP `pool-router`）的 `RelayRoute`，先命中保护规则再进入出站：
     - `{"inbound": [listener_tag], "auth_user": [...], "protocol": "dns", "action": "hijack-dns"}`（接管客户端 UDP DNS 请求）；
     - `{"inbound": [listener_tag], "auth_user": [...], "network": "udp", "port": 443, "action": "reject"}`（强制拦截 QUIC UDP 443，让客户端秒切 TCP HTTP/2，彻底消除卡顿）。
   - 随后写入出口转发规则：
     - 多用户监听：`{"inbound": [listener_tag], "auth_user": [route.auth_user], "outbound": target_outbound_tag}`
     - 单用户监听：`{"inbound": [listener_tag], "outbound": target_outbound_tag}`
4. **四种出口目标对应的 `outbound` 生成**：
   - `direct`：若当前配置尚未包含 `"direct"` 出站则自动生成 `{"type": "direct", "tag": "direct"}` 复用；`"direct"` 作为保留标签供直连路由与可选热切换组使用。
   - `node`：输出对应的 `ProxyNode` 出站；即使该 `ProxyNode` 未被任何 `8001+` 本地端口映射，只要被启用中的 `RelayRoute` 或 `selector` 引用，也自动包含进 `outbounds`。
   - `selector`：生成 `{"type": "selector", "tag": f"relay-sel-{route.id}", "outbounds": candidate_tags, "default": default_tag}`，同时确保所有候选节点及可选 `"direct"` 存在于 `outbounds`。
   - `pool`：生成内部 SOCKS5 桥接出站：
     `{"type": "socks", "tag": f"relay-pool-{pool.id}", "server": bridge_host, "server_port": pool.listen_port, "version": "5"}`（当 `pool.listen_host` 为空、`0.0.0.0` 或 `::` 时 `bridge_host` 固定为 `127.0.0.1`），并触发启动对应的 `PoolRouterManager` 监听。

---

## 7. 端口分层、混合生命周期与健康就绪

### 7.1 端口保留与冲突校验
保留原有 `reserved_ports()` 逻辑（Web 端口 + Clash API 端口 + `pool-router` 控制端口）不变，并扩展全局端口占用校验：

- **禁止冲突集合**：`reserved_ports()` ∪ 已占用本地映射端口（`8001+`） ∪ 已占用节点池监听端口 ∪ `sing-box` 内部池成员端口（`18000+`） ∪ 其他启用的 `RelayListener.listen_port`。
- **同端口双协议约束**：不同协议的 `RelayListener` 之间不允许共享同一端口（即便一个是 TCP 如 VLESS、另一个是 UDP 如 Hysteria2，亦避免混淆与端口探测复杂性，强制 1 监听 = 1 独占端口；同协议多节点则推荐通过单 `RelayListener` 下挂多条 `RelayRoute` 实现单端口复用）。

### 7.2 TCP 与 UDP 双协议栈就绪探测（关键修复点）
现有 `EngineManager.wait_until_ready()` 与 `GET /api/status` 仅通过 TCP `connect` 探测 `expected_ports`。若用户在 VPS 上仅启用了 `Hysteria2` 或 `TUIC`（纯 UDP QUIC 监听，无 TCP socket），原有 TCP 探测会误判未就绪并导致启动超时。

**设计改动**：
1. 在 `EngineManager` 中按协议区分待探测端口集合：
   - **TCP 监听协议**：`vless`、`anytls`、`vmess`、`trojan`、`shadowsocks`
   - **UDP 监听协议**：`hysteria2`、`tuic`、`shadowsocks`（SS 同时检查 TCP 与 UDP）
2. 新增 UDP 就绪与占用检查辅助函数（Linux 优先解析 `/proc/net/udp` + `/proc/net/udp6` 联合 UDP bind 探测；Windows 采用 `iphlpapi.dll` `GetExtendedUdpTable` 联合 UDP bind 探测），在 `wait_until_ready()` 中分别等待 `expected_tcp_ports` 与 `expected_udp_ports` 全部进入监听状态。
3. **`GET /api/status` 契约零破坏**：
   - 完整保留 `tests/test_frontend_contract.py` 锁定的全部 14 个必需字段（`running`、`pid`、`ready`、`node_count`、`mapping_count`、`pool_count`、`expected_ports`、`listening_ports`、`missing_ports`、`config_ports`、`config_matches_state`、`proxy_connect_host`、`web`、`subscription`）；
   - 将监听结果合入 `expected_ports` / `listening_ports` / `missing_ports`，并**增量追加** `relay_listener_count`、`relay_route_count`、`expected_udp_ports`、`listening_udp_ports`、`missing_udp_ports` 供 Relay 面板展示精准传输层状态。

### 7.3 启停与热切换生命周期
1. **无本地端口也可启动**：只要 `port_mappings`、`active_pools` 或启用中的 `active_relay_listeners` 任一非空，即可执行 `POST /api/start` / `POST /api/relay/apply`。
2. **Relay 引用 Pool 时同步启动 `pool-router`**：即使没有任何 `8001+` 本地端口映射到该池，只要存在已启用的 `RelayRoute(target_type="pool")`，生成计划自动保留该池并将其加入 `PoolRouterManager` 托管生命周期。
3. **Selector 零重启热切换**：调用 `POST /api/relay/routes/{id}/switch-exit` 时，后端先写回 `route.selector_default_tag` 到 `AppState`（防止未来重启后重置），若引擎运行中则直接向 Clash API 发送 `PUT /proxies/relay-sel-{route.id}`（payload `{"name": target_tag}`），毫秒级生效，客户端现有其他端口连接完全不受影响。

---

## 8. REST API 与客户端订阅导出设计

### 8.1 管理 API（复用既有会话 / `admin_key` 鉴权）

| 分类 | 方法与路径 | 说明 |
| :--- | :--- | :--- |
| TLS 证书 | `GET /api/relay/tls-profiles` | 列出所有证书配置（敏感字段脱敏，附引用计数） |
| TLS 证书 | `POST /api/relay/tls-profiles` | 创建 CF DNS-01 / 自签（自动生成 PEM）/ 自定义路径 |
| TLS 证书 | `PUT /api/relay/tls-profiles/{id}` | 更新证书配置 |
| TLS 证书 | `DELETE /api/relay/tls-profiles/{id}` | 删除（仍被监听引用则返回 409） |
| TLS 证书 | `POST /api/relay/tls-profiles/{id}/regenerate` | 重新签发自签证书 |
| 接入监听 | `GET /api/relay/listeners` | 列出接入端口、协议参数、端口占用探测与下属节点数 |
| 接入监听 | `POST /api/relay/listeners` | 创建接入入口（自动生成 Reality 密钥对/ShortID 或 SS-2022 主密钥并校验端口冲突） |
| 接入监听 | `PUT /api/relay/listeners/{id}` | 更新监听配置（端口校验同上） |
| 接入监听 | `DELETE /api/relay/listeners/{id}` | 删除（若下属仍有节点且未传 `?cascade=true` 返回 409） |
| 接入监听 | `POST /api/relay/listeners/{id}/keygen` | 重置 Reality 密钥对或 SS-2022 主密钥 |
| 中转节点 | `GET /api/relay/routes` | 列出全部对外节点，含出口摘要、当前激活标签与导出预览 |
| 中转节点 | `POST /api/relay/routes` | 新建中转/直连节点（自动生成 UUID/Password；`single_user` 冲突返回 409） |
| 中转节点 | `PUT /api/relay/routes/{id}` | 编辑节点与出口绑定 |
| 中转节点 | `DELETE /api/relay/routes/{id}` | 删除节点 |
| 中转节点 | `POST /api/relay/routes/{id}/switch-exit` | 热切换 `selector` 当前出口并持久化默认选择 |
| 中转节点 | `POST /api/relay/routes/{id}/check-exit` | 端到端链路验证：通过临时本地 `sing-box` 客户端实际拨号当前运行中的 Relay 入口，测得真实端到端延迟与最终公网出口 IP/归属地 |
| 中转节点 | `GET /api/relay/routes/{id}/export` | 返回单节点分享 URI、Clash Proxy 条目及 sing-box Outbound JSON |
| 应用生效 | `POST /api/relay/apply` | 生成配置 -> `sing-box check` 预校验 -> 重启/拉起引擎与按需 `pool-router` -> 等待 TCP/UDP 就绪 |
| 订阅管理 | `GET /api/relay/subscription-info` | 返回带 Token 的 Base64 / Clash Meta / sing-box 订阅链接 |
| 订阅管理 | `POST /api/relay/subscription-token/rotate` | 立即轮换订阅 Token，使旧订阅地址失效 |

### 8.2 免 Cookie 登录订阅拉取接口（独立 Token 鉴权）
- **路径**：`GET /api/relay/subscribe/{token}`（可选查询参数 `?format=base64|clash|singbox`）
- **鉴权方式**：在 `auth.py` 白名单放行 `/api/relay/subscribe/` 前缀（免后台登录 Cookie），由路由函数严格使用 `hmac.compare_digest` 校验 `token == state.relay_subscription_token`（Token 为空或校验不匹配统一返回 403/404，防止遍历）。
- **三种输出格式**：
  1. `base64`（默认 / v2rayN / Shadowrocket）：全部启用中 `RelayRoute` 的标准分享链接按行拼接后再 Base64 编码：
     - `vless://...`、`hysteria2://...`、`tuic://...`、`anytls://...`、`vmess://...`、`trojan://...`、`ss://...`
     - **Shadowsocks-2022 导出特别处理**：`sing-box` 服务端开启 2022 多用户时，客户端密码必须是 `<ss_server_password>:<route.password>` 冒号拼接格式，导出模块自动按 `<method>:<ss_server_password>:<route.password>` 进行 Base64 编码，避免连上后认证失败；传统 AEAD 单用户模式则只导出 `<route.password>`。
     - 当监听使用 `self_signed` 证书时，自动在 `vless`/`hy2`/`tuic`/`anytls`/`trojan` 链接上附加 `insecure=1`（及 `allowInsecure=1` 兼容字段，按客户端主流格式生成）。
  2. `clash`（Clash Meta / Mihomo）：生成含 `proxies`、`proxy-groups`（自动带一个 `🚀 节点选择` `select` 组，将全部 VPS 中转节点纳入）及常用分流规则的 YAML。
  3. `singbox`：生成标准 `sing-box` 客户端配置 JSON（含 `tun` / `mixed` 本地入站 + 全部中转节点 `outbounds` + `selector` 分组）。

---

## 9. 前端 UI/UX 设计与前端合同兼容

### 9.1 导航与布局集成（零破坏 4-Tab 合同）
为遵守 `tests/test_frontend_contract.py` 对顶层 4 Tab（`monitor` / `test` / `assign` / `dashboard`）的锁定约定，同时不让两个差异很大的工作台互相挤占：

1. **保留顶层 4 个 Tab 结构不变**，将原 `assign` Tab 文案升级为 **`分配与中转`**（panel ID 与 `data-tab="assign"` 完全不变）。
2. 在 `assign` 面板顶部增加醒目的**分段模式切换器（Segmented Control）**：
   - **`本地端口映射`**（原有本机 `8001+` 固定端口表 + 池化模式，行为 100% 保持原样）
   - **`VPS 链式中转`**（本次新增完整 VPS 控制工作台）
3. 辅助升级（`monitor` & `test` Tab）：
   - 在导入区域新增可选「无协议头裸行默认类型：`HTTP` / `SOCKS5`」小开关，方便一键粘贴 `ip:port:user:pass` 家宽代理列表。
   - 节点表格中为 `http` / `socks` 节点展示清晰的协议徽标。

### 9.2 `VPS 链式中转` 工作台分区设计

1. **顶部状态与快速行动栏**：
   - 显示当前导出主机（`proxy_connect_host`）与一键前往配置提示、配置变更待应用提示（`配置已修改，点击生效`）、`应用并重载引擎` 主按钮、`导出总订阅` 按钮、以及 **`Cloudflare 与防火墙新手指南` 弹窗触发按钮**。
   - 新手指南明确提示两条高频踩坑点：
     - Cloudflare 域名解析记录务必设为 **灰色云朵（仅 DNS / DNS Only）**，切勿开启橙色代理云朵；
     - 容器或云服务器安全组需同时放行协议对应的 **TCP 或 UDP** 端口（`Hysteria2`/`TUIC` 为 UDP）。
2. **分区 A：TLS 证书与接入监听（协议入口层）**：
   - 折叠式 **TLS 证书卡片条**：支持一键生成自签证书、配置 Cloudflare DNS-01（Domain + API Token 输入即用）或填写服务器本地证书路径。
   - **接入监听条/表格**：
     - 提供常用场景快捷预设（如「一键添加 `VLESS-Reality`（免域名抗封锁）」、「一键添加 `Hysteria2`（高速 UDP）」）。
     - 展示每条监听的协议、传输层（`TCP` / `UDP`）、端口绑定探测状态（正常/冲突原因）、模式徽标（`多用户复用` / `独立端口`）、TLS/Reality 摘要，以及密钥重置/编辑/删除按钮。
3. **分区 B：对外节点编排表（核心控盘视图）**：
   - 一张面向操作效率的高密度表格，一行代表客户端里看到的「一个可用节点」：
     - **节点名称**：就地可读/编辑；
     - **接入入口**：下拉切换所属 `RelayListener`（如 `443 · VLESS-Reality`）；
     - **出口模式与目标**：支持 4 选 1：
       - `VPS 直连 (Direct)`：展示绿色 `本机 IP 直出` 徽章；
       - `单节点 (家宽/机场)`：按测速/归属地排序下拉选择任意已导入节点（含 HTTP/SOCKS5 家宽）；
       - `池化轮换 (Pool)`：选择已有 `ProxyPool`；
       - `热切换组 (Selector)`：弹窗多选候选出口，同时在表格行内直接渲染 **即时出口下拉框**，选中即触发 `switch-exit` 热切换；
     - **实测出口 IP / 状态**：展示最近一次实测的公网 IP + 国旗/ASN，旁附 `端到端验真` 小按钮（点击调用 `check-exit` 从外部连入验证链路真实连通性）；
     - **客户端操作**：`复制链接`、`二维码`（由 `static/` 下内置零外部 CDN 依赖的纯前端轻量 SVG 二维码模块渲染，确保离线/受限网络环境完全可用）、`编辑/删`。

---

## 10. 部署、Docker 与安全规范

### 10.1 `docker-compose.yml` 适配要点
现有 `docker-compose.yml` 仅映射 `"8001-8300:8001-8300"`（默认仅 TCP），无法直接承载 VPS 上的 `Hysteria2` / `TUIC` UDP 流量或 `443` 等常见中转端口：
- 提供清晰的 VPS 部署模板说明（同步更新到 `docs/operation.md` 与 `docker-compose.yml` 注释/样例）：
  - **推荐方案 A（Linux VPS `network_mode: host` + UFW 防火墙）**：宿主机内核直接处理 TCP/UDP 转发，零 Docker NAT 性能损耗与端口映射烦恼；配合 `PPM_ADMIN_KEY` 与防火墙仅开放控制台反代口 + 指定的 Relay TCP/UDP 端口。
  - **方案 B（继续 bridge 模式）**：在 `ports` 中为计划使用的 Relay 端口显式添加 `/tcp` 与 `/udp` 映射（如 `"8443:8443/tcp"`, `"8443:8443/udp"`，避免大规模 `iptables` 端口段映射导致 Docker 启动暴涨内存）。
- 明确持久化挂载 `./config:/app/config` 对保存 `assignments.json`（Reality 私钥、客户端凭据）与 `config/acme/`（Let's Encrypt 证书缓存）至关重要。

### 10.2 公网部署安全基线
1. 启动前如暴露至公网，**必须配置强 `admin_key`**（`PPM_ADMIN_KEY` 或 `config/app.json`），否则后台接口与密钥生成处于未鉴权状态。
2. `GET /api/relay/subscribe/{token}` 不暴露控制台任何写入权限或节点原始上游密码，仅输出经由用户鉴权过的外部接入凭证，且随时可一键轮换失效旧链接。

---

## 11. 错误处理与关键边界

| 场景 | 预期行为与处理 |
| :--- | :--- |
| 端口与现有服务/映射/池或系统占用冲突 | 保存或启动前校验返回 HTTP 409，并附带 `diagnose_bind_failure` 具体占用进程或系统保留原因 |
| 删除仍被 `RelayRoute` 使用的 `ProxyNode` / `ProxyPool` | 删除 `ProxyNode` 时自动将引用它的单节点路由置为 `enabled=False`（或从 `selector` 候选列表剔除，若列表为空则禁用），禁止向 `sing-box` 输出悬空出站标签；删除 `ProxyPool` 时若仍被启用的路由引用则返回 409 |
| 传统 AEAD `ss` 监听尝试添加第 2 条路由 | 后端接口与前端下拉双重拦截，明确提示传统 SS 协议不支持多用户路由，建议切换为 `ss2022` 或新建独立端口监听 |
| Cloudflare Token 无效或域名解析失败导致 `sing-box` 启动超时 | 引擎启动异常时截断并展示具体 `sing-box` stderr 中的 ACME 错误段落，保留既有配置文件便于排错，不静默吞错 |
| Relay 启动自检或全停 | 停止引擎时同步清理可能关联启动的 `PoolRouterManager` 实例，并等待 TCP 与 UDP 端口完全释放 |

---

## 12. 测试与验证计划

后续实现阶段将按以下分层补齐自动化测试并运行全套门禁：

1. **解析器单测（`tests/test_parser.py`）**：覆盖 `http://`、`https://`、`socks://`、`socks5://`（明文与 Base64）、`ip:port:user:pass`（含密码含冒号、IPv6、非法端口回退警告）、Clash YAML `http`/`socks5` 节点解析。
2. **配置生成与真实内核验证（`tests/test_generator.py`）**：
   - 验证 7 种入站协议（含 `ss2022` 多用户与传统 `ss` 单用户）、3 种 TLS 模式（`acme_cloudflare` / 内联 `self_signed` / `custom_files`）、4 种路由目标（`direct` / `node` / `pool` / `selector`）及 HTTP/Pool 出口注入 `sniff` + `hijack-dns` + `udp:443 reject` 的生成准确性。
   - 引入调用真实 `sing-box check -c <tmp>` 的测试矩阵，保证生成的每套多协议配置 100% 通过当前版本内核语法与语义校验。
3. **引擎与端口探测单测（`tests/test_engine.py`）**：验证 TCP/UDP 分层端口监听就绪判定（含纯 UDP 协议 `hysteria2` 不卡 TCP 检查）、无本地端口映射仅启用 Relay 时的启动、Relay 引用节点池时自动联动启动 `pool-router`。
4. **API 与订阅导出测试（`tests/test_api.py`）**：验证 TLS/监听/路由完整 CRUD、敏感字段脱敏、SS 传统协议单用户 409 拦截、端口冲突校验、Clash API 热切换 `selector`（mock 局部控制请求并断言持久化写回）、`/api/relay/subscribe/{token}` 免 Cookie token 鉴权与 `base64`/`clash`/`singbox` 三格式正确性（含 SS-2022 双密钥拼接）。
5. **前端合同与语法校验（`tests/test_frontend_contract.py` & `node --check`）**：验证新增全部 DOM ID、分段切换控制与 `/api/relay/*` 路由字面量完全通过前端合同检查。
