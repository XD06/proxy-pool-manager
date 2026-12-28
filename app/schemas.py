"""Pydantic request/response models and job models extracted from api.py."""

from __future__ import annotations

import time

from typing import Literal

from pydantic import BaseModel, Field

from .models import PoolMember


# ── Request models ──────────────────────────────────────────────────────────


class ImportRequest(BaseModel):
    url: str | None = None
    text: str | None = None
    raw_proxy_protocol: Literal["http", "socks5"] = "http"
    group_id: str | None = None
    group_name: str | None = None


class LoginRequest(BaseModel):
    key: str


class SubscriptionConfigRequest(BaseModel):
    url: str | None = None
    refresh_interval_minutes: int = 0
    sync_mode: Literal["smart", "prune_failed", "append"] = "smart"


class SubscriptionSourceRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    url: str = Field(min_length=1)
    refresh_interval_minutes: int = Field(default=0, ge=0, le=10_080)
    sync_mode: Literal["smart", "prune_failed", "append"] = "smart"


class NodeGroupRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    kind: str = "manual"
    node_tags: list[str] = Field(default_factory=list)


class NodeGroupMembersRequest(BaseModel):
    add_tags: list[str] = Field(default_factory=list)
    remove_tags: list[str] = Field(default_factory=list)


class NodeRenameRequest(BaseModel):
    tag: str = Field(min_length=1, max_length=128)
    name: str = Field(default="", max_length=120)


class AssignRequest(BaseModel):
    mappings: dict[str, str]


class PoolUpsertRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    listen_port: int = Field(ge=1024, le=65535)
    policy: str = "weighted_round_robin"
    rotation_interval_seconds: int = Field(default=600, ge=10, le=86_400)
    enabled: bool = True
    members: list[PoolMember] = Field(default_factory=list)


class PoolEnabledRequest(BaseModel):
    enabled: bool


class PoolDrainRequest(BaseModel):
    draining: bool


class DeleteNodesRequest(BaseModel):
    node_tags: list[str] | None = None
    all: bool = False


class TestRequest(BaseModel):
    node_tags: list[str] | None = None
    prune_same_ip: bool = False
    include_geoip: bool = False
    target_url: str | None = None
    target_urls: list[str] | None = None


class PortTestRequest(BaseModel):
    ports: list[int] | None = None
    urls: list[str] | None = None


class PortAvailabilityRequest(BaseModel):
    ports: list[int]
    ignore_ports: list[int] = Field(default_factory=list)


class PortAllocateRequest(BaseModel):
    start_port: int = 8001
    count: int
    exclude: list[int] = Field(default_factory=list)
    ignore_ports: list[int] = Field(default_factory=list)


class LocalProxyCheckRequest(BaseModel):
    port: int | None = None
    proxy_url: str | None = None
    timeout: int = 30


class LocalProxyCheckStartRequest(BaseModel):
    ports: list[int] | None = None
    timeout: int = 30
    concurrency: int = 3


class IpReconNodeRequest(BaseModel):
    node_tag: str = Field(min_length=1)
    force_probe: bool = False
    fast: bool = False
    nocache: bool = False
    fallback_server: bool = True
    tz: str | None = None


class IpReconBatchStartRequest(BaseModel):
    node_tags: list[str] | None = None
    only_alive: bool = False
    force_probe: bool = False
    nocache: bool = False
    fast: bool = False
    fallback_server: bool = True
    tz: str | None = None


class GeoIpConfig(BaseModel):
    enabled: bool = True
    cache_ttl_hours: int = 168
    concurrency: int = 4


class DoctorRequest(BaseModel):
    timeout: int = 30


class TlsProfileUpsertRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    mode: Literal["acme_cloudflare", "self_signed", "custom_files"] = "self_signed"
    domain: str = ""
    cloudflare_api_token: str = ""
    acme_email: str = ""
    cert_path: str = ""
    key_path: str = ""


class RelayListenerUpsertRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    enabled: bool = True
    protocol: Literal["vless", "hysteria2", "tuic", "anytls", "shadowsocks", "vmess", "trojan"]
    listen_host: str = ""
    listen_port: int = Field(ge=1024, le=65535)
    public_host: str = ""
    public_port: int | None = Field(default=None, ge=1, le=65535)
    single_user: bool = False
    tls_mode: Literal["none", "reality", "tls"] | None = None
    tls_profile_id: str = ""
    reality_server_name: str = "www.microsoft.com"
    reality_handshake_port: int = Field(default=443, ge=1, le=65535)
    flow: str = "xtls-rprx-vision"
    transport_type: Literal["tcp", "ws", "grpc"] = "tcp"
    ws_path: str = "/ws"
    ws_host: str = ""
    grpc_service_name: str = "grpc"
    up_mbps: int = Field(default=0, ge=0, le=100_000)
    down_mbps: int = Field(default=0, ge=0, le=100_000)
    obfs_type: Literal["none", "salamander"] = "none"
    obfs_password: str = ""
    congestion_control: Literal["bbr", "cubic", "new_reno"] = "bbr"
    zero_rtt_handshake: bool = False
    ss_method: str = "2022-blake3-aes-128-gcm"


class RelayRouteUpsertRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    enabled: bool = True
    listener_id: str
    uuid: str = ""
    password: str = ""
    target_type: Literal["direct", "node", "pool", "selector"] = "direct"
    target_node_tag: str = ""
    target_pool_id: str = ""
    selector_node_tags: list[str] = Field(default_factory=list)
    selector_include_direct: bool = False
    selector_default_tag: str = ""
    remark: str = ""


class RelaySwitchExitRequest(BaseModel):
    target_tag: str = Field(min_length=1)


class RelayBatchCheckRequest(BaseModel):
    route_ids: list[str] | None = None


# ── Job models ──────────────────────────────────────────────────────────────


class TestJob(BaseModel):
    id: str
    status: str = "running"
    total: int = 0
    completed: int = 0
    results: dict[str, dict] = {}
    details: dict[str, dict] = {}
    removed: list[str] = []
    error: str | None = None
    revision: int = 0
    result_revisions: dict[str, int] = Field(default_factory=dict, exclude=True)
    touched_at: float = Field(default_factory=time.monotonic, exclude=True)


class PortTestJob(BaseModel):
    id: str
    status: str = "running"
    total: int = 0
    completed: int = 0
    results: dict[str, dict] = {}
    details: dict[str, dict] = {}
    error: str | None = None
    touched_at: float = Field(default_factory=time.monotonic, exclude=True)


class LocalProxyCheckJob(BaseModel):
    id: str
    status: str = "running"
    total: int = 0
    completed: int = 0
    results: dict[str, dict] = {}
    error: str | None = None
    touched_at: float = Field(default_factory=time.monotonic, exclude=True)


class IpReconBatchJob(BaseModel):
    id: str
    status: str = "running"
    total: int = 0
    completed: int = 0
    succeeded: int = 0
    failed: int = 0
    current_node: str | None = None
    results: dict[str, dict] = {}
    errors: dict[str, str] = {}
    error: str | None = None
    touched_at: float = Field(default_factory=time.monotonic, exclude=True)
