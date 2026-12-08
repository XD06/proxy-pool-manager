#!/usr/bin/env python3
"""
recon.py — 可直接嵌入任何 Python 项目的 ip-recon 核心 SDK

用法:
    from recon import IpRecon, check_ip

    # 单次查询（零依赖，可传自定义 proxy 与 keys）
    res = check_ip("1.1.1.1", proxy="http://127.0.0.1:10808", view="summary")

    # 复用实例（带线程安全 LRU + 可选 SQLite 持久化缓存）
    client = IpRecon(
        proxy="http://127.0.0.1:10808",
        keys={"ipapi_is": "..."},
        cache_db=".ip-recon-cache.db",
        warmup_tor=True,
    )
    report = client.check("195.72.60.122", view="full")
    batch = client.check_batch(["1.1.1.1", "8.8.8.8"], view="summary")
"""

from collections import OrderedDict
import copy
import ipaddress
import json
import os
import sqlite3
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait

from . import merge
from .sources import (
    FAST_SKIP_SOURCES,
    GEO_ORDER,
    REGISTRY,
    TIMEOUT,
    fetch_cloudflare_radar_asn,
    fetch_ippure_self,
    get_keys,
    resolve_proxy,
    safe,
    tor_is_warm,
    warmup_tor_async,
)

SCHEMA_VERSION = "ip-recon/v2"
DEFAULT_CACHE_TTL = 21600
DEFAULT_MAX_WORKERS = 14


def is_private_ip(ip):
    try:
        a = ipaddress.ip_address(str(ip).strip())
    except ValueError:
        return True
    return a.is_private or a.is_loopback or a.is_link_local or a.is_reserved


def validate_ip(ip):
    """严格校验 IPv4/IPv6，返回规范化字符串；非法抛出 ValueError。"""
    return str(ipaddress.ip_address(str(ip).strip()))


# ─────────────────────── 线程安全缓存（LRU + 可选 SQLite） ───────────────────────

class TTLCache:
    """有界 LRU 内存缓存 + 可选 SQLite 持久化；读写均做深拷贝，彻底避免引用污染。"""

    def __init__(self, ttl=DEFAULT_CACHE_TTL, max_entries=2048, db_path=None):
        self.ttl = max(0, int(ttl))
        self.max_entries = max(1, int(max_entries))
        self.db_path = db_path
        self._lock = threading.Lock()
        self._mem = OrderedDict()  # key -> (expires_at, payload)
        self._conn = None
        if self.db_path:
            self._init_db()

    def _init_db(self):
        parent = os.path.dirname(os.path.abspath(self.db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=5.0)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA busy_timeout=3000")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS ip_cache ("
            "cache_key TEXT PRIMARY KEY, "
            "expires_at REAL NOT NULL, "
            "payload_json TEXT NOT NULL)"
        )
        self._conn.execute(
            "DELETE FROM ip_cache WHERE expires_at <= ?", (time.time(),)
        )
        self._conn.commit()

    def get(self, key):
        if self.ttl <= 0:
            return None, 0
        now = time.time()
        with self._lock:
            item = self._mem.get(key)
            if item is not None:
                exp, payload = item
                if exp > now:
                    self._mem.move_to_end(key)
                    return copy.deepcopy(payload), max(0, int(exp - now))
                del self._mem[key]

            if self._conn is not None:
                row = self._conn.execute(
                    "SELECT expires_at, payload_json FROM ip_cache WHERE cache_key = ?",
                    (key,),
                ).fetchone()
                if row:
                    exp, raw = row
                    if exp > now:
                        payload = json.loads(raw)
                        self._put_mem(key, exp, payload)
                        return copy.deepcopy(payload), max(0, int(exp - now))
                    self._conn.execute("DELETE FROM ip_cache WHERE cache_key = ?", (key,))
                    self._conn.commit()
        return None, 0

    def _put_mem(self, key, exp, payload):
        self._mem[key] = (exp, payload)
        self._mem.move_to_end(key)
        while len(self._mem) > self.max_entries:
            self._mem.popitem(last=False)

    def set(self, key, payload):
        if self.ttl <= 0:
            return
        exp = time.time() + self.ttl
        snap = copy.deepcopy(payload)
        with self._lock:
            self._put_mem(key, exp, snap)
            if self._conn is not None:
                self._conn.execute(
                    "INSERT OR REPLACE INTO ip_cache (cache_key, expires_at, payload_json) "
                    "VALUES (?, ?, ?)",
                    (key, exp, json.dumps(snap, ensure_ascii=False)),
                )
                self._conn.commit()

    def size(self):
        with self._lock:
            return len(self._mem)

    def close(self):
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None


# ─────────────────────── 环境自洽与视图裁剪 ───────────────────────

def check_consistency(fields, client_tz=None, client_lang=None):
    tz = (fields.get("timezone") or {}).get("value")
    cc = (fields.get("countryCode") or {}).get("value")
    if not cc:
        c = (fields.get("country") or {}).get("value")
        cc = merge.country_to_code(c) if c else None
    out = {
        "ipTimezone": tz,
        "clientTimezone": client_tz,
        "clientLanguage": client_lang,
        "timezoneMatches": None,
        "languageRegionMatches": None,
        "note": None,
    }
    if tz and client_tz:
        out["timezoneMatches"] = tz.lower() == client_tz.lower()
        out["note"] = ("时区一致" if out["timezoneMatches"]
                       else "浏览器时区与 IP 时区不一致 —— 风控常见命中点")
    else:
        out["note"] = "未提供 X-Client-Timezone，跳过时区比对"
    if cc and client_lang:
        parts = client_lang.split("-")
        if len(parts) >= 2 and len(parts[-1]) == 2:
            out["languageRegionMatches"] = parts[-1].upper() == str(cc).upper()
    return out


def build_summary(p):
    """精简视图：结论、位置、网络、命中风险、关键扩展情报（风控分/纯净度/共享人数/C段）。"""
    f = p["fields"]

    def v(name):
        return (f.get(name) or {}).get("value")

    def vcc():
        cc = v("countryCode")
        if cc:
            return str(cc).upper()
        c = v("country")
        return merge.country_to_code(c) if c else None

    sec = p["security"]
    active = {
        k: {"state": d["state"], "value": d["value"],
            "by": [x["source"] for x in d["positives"]]}
        for k, d in sec.items()
        if d["state"] in ("confirmed", "likely", "suspect")
    }
    uncovered = [k for k, d in sec.items() if d["coverage"] == "none"]

    degraded = []
    for name, m in p["sources"].items():
        if m["status"] != "ok" and not (m.get("error") or "").startswith("未配置"):
            degraded.append({"source": name, "error": m.get("error")})
    for fname in ("asn", "asnName", "registeredCountry"):
        fx = p["fields"].get(fname) or {}
        if fx.get("fallbackUsed"):
            degraded.append({"source": fx.get("primary"),
                             "error": "%s 回退到 %s" % (fname, fx.get("sources"))})

    ins = p.get("insights") or {}
    pur = ins.get("purity") or {}
    reg_cc = v("registeredCountry")
    loc_cc = vcc()

    return {
        "schema": p["schema"],
        "ip": p["query"]["ip"],
        "mode": p["query"].get("mode"),
        "asOf": p["query"]["asOf"],
        "verdict": {
            "riskBand": p["verdict"]["riskBand"],
            "score": p["verdict"]["score"],
            "reasons": p["verdict"]["reasons"],
        },
        "location": {
            "country": loc_cc,
            "region": v("region"),
            "city": v("city"),
            "timezone": v("timezone"),
        },
        "network": {
            "asn": v("asn"),
            "asnName": v("asnName"),
            "isp": v("ispName") or v("isp"),
            "reverse": v("reverse"),
            "registeredCountry": reg_cc,
            "isBroadcast": pur.get("isBroadcast"),
            "type": p["classification"].get("value"),
        },
        "risks": active,
        "unknown": uncovered,
        "insights": {
            "riskScores": ins.get("riskScores"),
            "purity": {
                "band": pur.get("band"),
                "tone": pur.get("tone"),
                "sharedUsers": pur.get("sharedUsers"),
                "cBlock": pur.get("cBlock"),
                "blocklist": pur.get("blocklist"),
            },
            "asnTraffic": ins.get("asnTraffic"),
            "scenarios": ins.get("scenarios") or [],
            "services": ins.get("services") or [],
            "media": ins.get("media") or [],
        },
        "signals": [{"key": s["key"], "severity": s["severity"], "detail": s["detail"]}
                    for s in p["signals"]],
        "consistency": p.get("consistency"),
        "coverage": {
            "sourcesOk": p["coverage"]["sourcesOk"],
            "sourcesSelected": p["coverage"]["sourcesSelected"],
            "fieldsConflict": p["coverage"]["fieldsConflict"],
        },
        "degraded": degraded,
        "cache": p.get("cache"),
        "note": p["verdict"].get("caveat"),
    }


def build_full(p):
    """完整视图：保留全部审计字段与多值并列，裁掉过程性冗余字段。"""
    INTERNAL = {"ipTypeRaw", "aggregateRisk", "purityBand",
                "sharedUsersRange", "segmentFlagged", "segmentTotal"}

    def slim_field(f):
        out = {"value": f.get("value"), "status": f.get("status")}
        if f.get("mode"):
            out["mode"] = f["mode"]
        if f.get("sources"):
            out["sources"] = f["sources"]
        vals = f.get("values") or []
        if len(vals) > 1:
            out["values"] = [{"value": v["value"], "sources": v["sources"]}
                             for v in vals]
        if f.get("note"):
            out["note"] = f["note"]
        if f.get("fallbackUsed"):
            out["fallbackUsed"] = True
        if f.get("divergentCount"):
            out["divergentCount"] = f["divergentCount"]
        return out

    def slim_risk(d):
        out = {"state": d["state"], "confidence": d["confidence"],
               "value": d["value"], "coverage": d["coverage"]}
        if d.get("positives"):
            out["positives"] = [{"source": x["source"], "tier": x["tier"]}
                                for x in d["positives"]]
        if d.get("negatives"):
            out["negatives"] = d["negatives"]
        if d.get("silent"):
            out["silentCount"] = len(d["silent"])
        return out

    out = dict(p)
    out["fields"] = {k: slim_field(x) for k, x in p["fields"].items()
                     if k not in INTERNAL}
    out["security"] = {k: slim_risk(v) for k, v in p["security"].items()}
    out["sources"] = {n: {k: m[k] for k in ("tier", "status", "latencyMs")}
                      for n, m in p["sources"].items()}
    out["sourcesErrors"] = {n: m["error"] for n, m in p["sources"].items()
                            if m["status"] != "ok"}
    out["_internal"] = {k: p["fields"][k]["value"] for k in INTERNAL
                        if k in p["fields"] and p["fields"][k].get("value") is not None}
    return out


# ─────────────────────── 文本渲染 ───────────────────────

def _fmt_field(name, f, width=20):
    st = f.get("status")
    mode = f.get("mode")
    if st == "absent":
        return "  %-*s —  (absent)" % (width, name)

    if mode == "authority":
        v = f.get("value")
        src = ",".join(f.get("sources") or [])
        extra = ""
        if f.get("fallbackUsed"):
            extra = "  ⤶回退自 %s" % f.get("primary")
        elif f.get("divergentCount"):
            extra = "  (另有%d源写法不同)" % f["divergentCount"]
        return "  %-*s ★ %s  [%s]%s" % (width, name, v, src, extra)

    if st == "conflict":
        vals = " | ".join("%s ← %s" % (v["value"], ",".join(v["sources"]))
                          for v in f.get("values", []))
        return "  %-*s ⚠ CONFLICT  %s" % (width, name, vals)
    v = f.get("value")
    src = ",".join(f.get("sources") or []) or "?"
    tag = {"agreed": "✓", "majority": "~", "single": "·"}.get(st, "?")
    if name == "country" and v:
        v = merge.country_to_code(v)
    return "  %-*s %s %s  [%s]" % (width, name, tag, v, src)


def render_text(p):
    L = []
    a = L.append
    v = p["verdict"]
    a("=" * 74)
    a(" IP 体检  %s   [%s]   schema=%s" % (p["query"]["ip"], p["query"]["asOf"], p["schema"]))
    a("=" * 74)
    a("结论    %s  (score=%s, 有效源 %d/%d)"
      % (v["riskBand"].upper(), v["score"], p["coverage"]["sourcesOk"],
         p["coverage"]["sourcesSelected"]))
    for r in v["reasons"]:
        a("        · %s" % r)

    ins = p.get("insights") or {}
    pur = ins.get("purity") or {}
    rs = ins.get("riskScores") or {}
    a("")
    a("── 扩展风控情报 ──")
    score_parts = []
    if rs.get("ipok"):
        score_parts.append("ipok=%s(%s)" % (rs["ipok"].get("score"), rs["ipok"].get("band") or "-"))
    if rs.get("proxycheck"):
        score_parts.append("proxycheck=%s(%s)" % (rs["proxycheck"].get("score"), rs["proxycheck"].get("type") or "-"))
    if rs.get("scamalytics"):
        score_parts.append("scamalytics=%s" % rs["scamalytics"].get("score"))
    if rs.get("abuseipdb"):
        score_parts.append("abuseipdb=%s" % rs["abuseipdb"].get("confidenceScore"))
    if rs.get("ippure"):
        score_parts.append("ippure=%s" % rs["ippure"].get("fraudScore"))
    a("  第三方评分          %s" % (", ".join(score_parts) or "-"))
    a("  共享人数            %s" % (pur.get("sharedUsers") or "-"))
    cb = pur.get("cBlock")
    a("  C段(/24)连坐        %s" % (("%s/%s [%s]" % (cb.get("flagged"), cb.get("total"), cb.get("verdict"))) if cb else "-"))
    a("  是否广播IP          %s" % ("是 (登记=%s / 定位=%s)" % (pur.get("registeredCountry"), pur.get("locatedCountry"))
                                   if pur.get("isBroadcast") is True else
                                   "否 (原生登记一致)" if pur.get("isBroadcast") is False else "-"))
    if ins.get("asnTraffic"):
        at = ins["asnTraffic"]
        a("  ASN人机流量比(7d)   Human %s%% / Bot %s%% (%s)" % (at.get("humanPercent"), at.get("botPercent"), at.get("asn")))
    if ins.get("scenarios"):
        sc_str = "  ".join("%s:%s★(%s)" % (s.get("key"), s.get("stars"), s.get("verdict"))
                           for s in ins["scenarios"][:6])
        a("  适用场景            %s" % sc_str)

    if p["signals"]:
        a("")
        a("── 派生信号 ──")
        for s in p["signals"]:
            a("  [%s] %s" % (s["severity"].upper(), s["key"]))
            a("        %s" % s["detail"])
    a("")
    a("── 字段 ──")
    a("  ★=权威直显（其他源仅兜底）  ✓=一致  ~=多数  ·=单源  ⚠=争议未定")
    a("  ── 权威字段（事实，直接采用）──")
    for f in ("asn", "asnName", "reverse", "registeredCountry", "registeredName"):
        a(_fmt_field(f, p["fields"].get(f, {"status": "absent"})))
    a("  ── 争议字段（推算，多源并列）──")
    for f in ("country", "countryCode", "region", "city", "timezone", "lat", "lon",
              "isp", "ispName", "org"):
        a(_fmt_field(f, p["fields"].get(f, {"status": "absent"})))
    a("")
    c = p["classification"]
    a("  %-20s %s  [%s]  原始枚举: %s"
      % ("ipType", c.get("value"), c.get("status"),
         ",".join(c.get("rawValues", {}).keys()) or "-"))
    a("")
    a("── 风险标记（阳性凑票 / 阴性不算清白） ──")
    for f in merge.RISK_FLAGS:
        d = p["security"][f]
        mark = {"confirmed": "✗ 确认", "likely": "! 倾向", "suspect": "? 可疑",
                "no_signal": "· 无信号", "negative": "○ 明确否定"}[d["state"]]
        pos = ",".join(x["source"] for x in d["positives"]) or "-"
        a("  %-18s %-10s 报警:%-22s 否定:%-2d 未涉及:%d  覆盖:%s"
          % (f, mark, pos, len(d["negatives"]), len(d["silent"]), d["coverage"]))
    a("")
    a("── 数据源 ──")
    for n, m in sorted(p["sources"].items(), key=lambda kv: (kv[1]["tier"], kv[0])):
        a("  %-8s %-16s %-6s %5sms x%d %s"
          % (m["tier"], n, m["status"], m["latencyMs"] or 0, m["attempts"] or 1,
             "" if m["status"] == "ok" else (m["error"] or "")[:40]))
    if p["warnings"]:
        a("")
        a("── 提示 ──")
        for w in p["warnings"]:
            a("  · %s" % w)
    if v.get("caveat"):
        a("")
        a("  ⚠ %s" % v["caveat"])
    return "\n".join(L)


# ─────────────────────── 自描述 / Schema ───────────────────────

FIELD_DOC = {
    "country": "国家名（定位）。多源不一致时保留全部于 values。",
    "countryCode": "ISO 国家码（定位）。用于 geo_mismatch 判断。",
    "region": "一级行政区。", "city": "城市。",
    "postal": "邮编。", "timezone": "IANA 时区，用于与浏览器时区比对。",
    "lat": "纬度，比较时按 2 位小数对齐（~1km 城市级精度，避免假冲突）。",
    "lon": "经度，同上。",
    "isp": "运营商/组织名（各源口径不一，可能是品牌名也可能是 AS 名）。需要品牌名请用 ispName。",
    "ispName": "运营商品牌名（已排除 AS 名/网络名写法）。多源不一致时保留全部于 values。",
    "org": "组织名。",
    "asn": "AS 号，权威源 RIPEstat（BGP 公告）。",
    "asnName": "AS 名称，权威源 RIPEstat。",
    "reverse": "反向解析主机名。",
    "registeredCountry": "网段登记国，权威源 RDAP(RIR)。与 countryCode 不同 = 广播 IP。",
    "registeredName": "网段登记名（如 HINET-NET），非运营商品牌。",
    "ipType": "归一化类型：residential/hosting/business/mobile/education/government。",
    "security.*": "风险标记（confirmed/likely/suspect/no_signal/negative）。",
    "insights.*": "扩展情报：riskScores / purity(纯净度、共享人数、C段连坐、黑名单) / asnTraffic / scenarios / services / media。",
}

STATUS_DOC = {
    "authority": "权威源直显。其他源仅作兜底（权威源挂掉才回退），分歧只记 divergentCount 不展开。",
    "agreed": "所有表态源一致。",
    "majority": "多数票过半，少数派保留在 values。",
    "conflict": "无法确定，value=null，全部值见 values —— 请按场景自行判断。",
    "single": "仅 1 个源表态，无交叉验证。",
    "absent": "无源提供该字段。",
}

FIELD_MODE_DOC = {
    "authority": ("客观事实字段（ASN/BGP、RIR 登记、PTR 反解）。只有一个源说真话，"
                  "其余源仅兜底，不并列展示 —— 展示它们只是噪音。"),
    "consensus": ("推算/口径不一字段（定位、经纬度、isp/org）。各库算法与数据源不同，"
                  "不一致是常态，必须多值并列 + 逐值标源。"),
}

RISK_STATE_DOC = {
    "confirmed": "≥2 专源或多源权重足够，判定成立。",
    "likely": "仅 1 个专源报警，倾向成立。",
    "suspect": "仅非专源报警，证据不足需人工复核。",
    "no_signal": "所有表态源均为否 —— 只代表无已知记录，不等于清白。",
    "negative": "权威源（如 Tor 官方列表）明确否定。",
}


def build_schema():
    return {
        "schema": SCHEMA_VERSION,
        "endpoints": {
            "GET /": "自描述",
            "GET /schema": "完整字段字典",
            "GET /health": "存活与缓存/预热状态检查",
            "GET /ip": "查本次请求来源 IP（支持自查专用的 IPPure）",
            "GET /ip/<addr>": "查指定 IP",
            "GET /?ip=<addr>": "别名",
            "POST /ip/batch": "批量查询，JSON body: {\"ips\": [...], \"view\": \"summary\", \"fast\": true}",
        },
        "params": {
            "format": "json|text",
            "view": "summary|full|raw",
            "sources": "逗号分隔源名",
            "tier": "T0|T1|T0,T1",
            "fast": "1（跳过 ipok/rdap 及未预热 tor-exitlist，超时收紧到 4s，不重试）",
            "budget": "秒数上限（如 budget=2.0），到点即返回已完成的源结果，不被慢源拖尾阻塞",
            "nocache": "1",
            "retries": "整数 0-3，默认 1",
        },
        "headers": {
            "X-Client-Timezone": "如 Asia/Taipei",
            "X-Client-Language": "如 zh-TW",
            "X-API-Key": "当服务端配置了 IP_RECON_API_KEY 时用于鉴权（或 Authorization: Bearer）",
        },
        "fieldDictionary": FIELD_DOC,
        "fieldModeDictionary": FIELD_MODE_DOC,
        "fieldPolicies": {k: v for k, v in merge.FIELD_POLICY.items()},
        "statusVocabulary": STATUS_DOC,
        "riskStateVocabulary": RISK_STATE_DOC,
        "riskFlags": merge.RISK_FLAGS,
        "sources": {
            n: {
                "tier": s["tier"], "weight": s["weight"],
                "caps": s["caps"], "limit": s["limit"],
                "needsKey": s.get("needs_key"),
                "optionalKey": s.get("optional_key"),
            }
            for n, s in REGISTRY.items()
        },
        "enrichmentSources": {
            "ippure": "T0 · 仅 mode=self（my.ippure.com/v1/info）",
            "cloudflare-radar": "T1 · 需 CLOUDFLARE_RADAR_TOKEN，按 ASN 拉取 7d 人机流量比",
        },
        "specials": {k: v for k, v in merge.SPECIALIST.items()},
        "geoOrder": list(GEO_ORDER),
        "conflictPolicy": [
            "T0(免 key 直连) 无条件调用；T1(免费 key) 有 key 才调用；T2(付费) 不接入",
            "字段值不唯一时全部保留于 values[]，每个值附 sources[] —— 不静默丢弃",
            "status=conflict 时 value=null，明确表示「无法确定」而非强选一个",
            "风险阳性需凑票：≥2 专源=confirmed，1 专源=likely，弱源单报=suspect",
            "风险阴性不算清白：negatives(明确 false) 与 silent(未查) 分开记录",
            "权威只在自身字段生效：RIPEstat→asn/asnName；RDAP→registeredCountry",
            "RDAP 登记国不覆盖定位国；两者不一致打 geo_mismatch / isBroadcast",
            "机房保守优先：任一专源确认 datacenter 即判 hosting",
        ],
        "stability": {
            "cacheTTLSeconds": DEFAULT_CACHE_TTL,
            "maxWorkers": DEFAULT_MAX_WORKERS,
            "perSourceRetry": "默认 1 次，退避 0.4s；明确拒绝(401/403/未配置)不重试",
            "degradesGracefully": "单源失败只标记 error；tor-exitlist 异步并发执行并带失败冷却",
        },
    }


# ─────────────────────── 核心客户端 SDK ───────────────────────

class IpRecon:
    """线程安全、可嵌入的 IP 多源体检客户端。"""

    def __init__(
        self,
        *,
        keys=None,
        proxy=None,
        timeout=TIMEOUT,
        retries=0,
        budget=None,
        cache_ttl=DEFAULT_CACHE_TTL,
        cache_max_entries=2048,
        cache_db=None,
        max_workers=DEFAULT_MAX_WORKERS,
        warmup_tor=False,
    ):
        self.keys = dict(keys) if keys else None
        self.proxy = proxy
        self.timeout = float(timeout)
        self.retries = max(0, min(3, int(retries)))
        self.budget = float(budget) if budget is not None else None
        self.max_workers = max(1, int(max_workers))
        self.cache = TTLCache(ttl=cache_ttl, max_entries=cache_max_entries, db_path=cache_db)
        self._egress_lock = threading.Lock()
        self._egress = {"ts": 0.0, "ip": None, "err": None}
        if warmup_tor:
            self.warmup()

    def warmup(self):
        """后台预热 Tor 出口列表，不阻塞主线程。"""
        return warmup_tor_async(proxy=self.proxy, timeout=self.timeout)

    def resolve_egress_ip(self):
        """解析本机/当前代理的公网出口 IP，缓存 5 分钟。"""
        now = time.time()
        with self._egress_lock:
            if self._egress["ip"] and now - self._egress["ts"] < 300:
                return self._egress["ip"], None
            for url in ("http://ip-api.com/json/?fields=query",
                        "https://api.ipify.org?format=json"):
                d, err = safe(url, timeout=min(self.timeout, 6.0), proxy=self.proxy)
                if d:
                    ip = d.get("query") or d.get("ip")
                    if ip and not is_private_ip(ip):
                        self._egress.update(ts=now, ip=ip, err=None)
                        return ip, None
            self._egress["err"] = "无法解析公网出口 IP"
            return None, self._egress["err"]

    def _call_source(self, name, ip, retries, timeout):
        spec = REGISTRY[name]
        t0 = time.time()
        attempts = 0
        last = None
        for i in range(retries + 1):
            attempts += 1
            try:
                r = spec["fn"](ip, proxy=self.proxy, timeout=timeout, keys=self.keys)
            except Exception as e:
                r = {"ok": False, "err": "%s: %s" % (type(e).__name__, e),
                     "fields": {}, "sec": {}}
            last = r
            if r.get("ok"):
                break
            err = str(r.get("err") or "")
            if any(t in err for t in ("未配置", "401", "403", "404", "invalid", "429")):
                break
            if i < retries:
                time.sleep(0.4 * (i + 1))
        last["attempts"] = attempts
        last["latencyMs"] = int((time.time() - t0) * 1000)
        return last

    def _select_sources(self, only=None, tiers=None, fast=False):
        names = list(REGISTRY)
        if only:
            names = [n for n in names if n in only]
        if tiers:
            names = [n for n in names if REGISTRY[n]["tier"] in tiers]
        if fast and not only:
            names = [n for n in names
                     if n not in FAST_SKIP_SOURCES and (n != "tor-exitlist" or tor_is_warm())]
        return names

    def _gather_core(self, ip, *, only=None, tiers=None, fast=False, retries=0,
                     budget=None, use_cache=True, is_self=False):
        mode_tag = "self" if is_self else "explicit"
        eff_budget = float(budget) if budget is not None else self.budget
        budget_tag = ("b%.2f" % eff_budget) if eff_budget else "nobudget"
        cache_key = "ip:v3:%s:%s:%s:%s:%s:%s:%d" % (
            ip,
            mode_tag,
            sorted(only) if only else "all",
            sorted(tiers) if tiers else "all",
            "fast" if fast else "std",
            budget_tag,
            retries,
        )
        if use_cache:
            cached, ttl_left = self.cache.get(cache_key)
            if cached is not None:
                cached["cache"] = {"hit": True, "ttlSeconds": ttl_left}
                return cached

        plan = self._select_sources(only=only, tiers=tiers, fast=fast)
        per_timeout = min(self.timeout, 4.0) if fast else self.timeout
        if eff_budget:
            per_timeout = min(per_timeout, max(1.0, eff_budget))
        eff_keys = get_keys(self.keys)

        results = {}
        ippure_res = None
        radar_res = None
        run_ippure = is_self and (not only or "ippure" in only) and (not tiers or "T0" in tiers)
        want_radar = bool(eff_keys.get("cloudflare_radar")) and (not tiers or "T1" in tiers)

        pool = ThreadPoolExecutor(max_workers=self.max_workers)
        t_start = time.monotonic()
        deadline = (t_start + eff_budget) if eff_budget else None
        radar_submitted = False
        futs = {}
        try:
            for n in plan:
                futs[pool.submit(self._call_source, n, ip, retries, per_timeout)] = ("src", n)
            if run_ippure:
                futs[pool.submit(fetch_ippure_self, proxy=self.proxy, timeout=per_timeout)] = ("ippure", "ippure")

            pending = set(futs.keys())
            while pending:
                wait_timeout = None
                if deadline is not None:
                    wait_timeout = max(0.0, deadline - time.monotonic())
                    if wait_timeout <= 0:
                        break
                done, pending = wait(pending, timeout=wait_timeout, return_when=FIRST_COMPLETED)
                if not done:
                    break
                for fut in done:
                    kind, name = futs[fut]
                    try:
                        res = fut.result()
                    except Exception as e:
                        res = {"ok": False, "err": "%s: %s" % (type(e).__name__, e),
                               "fields": {}, "sec": {}, "latencyMs": 0, "attempts": 1}
                    if kind == "ippure":
                        ippure_res = res
                    elif kind == "radar":
                        radar_res = res
                    else:
                        results[name] = res
                        # 只要任一快源先解析出 ASN，立即在池内并发触发 Cloudflare Radar，避免串行等待慢源
                        if want_radar and not radar_submitted and res.get("ok"):
                            asn_cand = (res.get("fields") or {}).get("asn")
                            if asn_cand:
                                radar_submitted = True
                                rf = pool.submit(
                                    fetch_cloudflare_radar_asn,
                                    asn_cand,
                                    proxy=self.proxy,
                                    timeout=min(per_timeout, 5.0),
                                    keys=self.keys,
                                )
                                futs[rf] = ("radar", "cloudflare-radar")
                                pending.add(rf)

            if pending:
                elapsed_ms = int((time.monotonic() - t_start) * 1000)
                for fut in pending:
                    kind, name = futs[fut]
                    if kind == "src" and name not in results:
                        results[name] = {
                            "ok": False,
                            "err": "budget exceeded (%.1fs)" % eff_budget,
                            "fields": {}, "sec": {},
                            "latencyMs": elapsed_ms, "attempts": 1,
                        }
        finally:
            pool.shutdown(wait=(deadline is None))

        # 合并字段
        fields = {}
        for f in merge.GEO_FIELDS + ["registeredCountry", "registeredName", "rir",
                                     "registrantCountryRaw", "asnCountry",
                                     "ipTypeRaw", "aggregateRisk", "purityBand",
                                     "sharedUsersRange", "segmentFlagged", "segmentTotal"]:
            fields[f] = merge.build_field(f, results, merge._authority_source(f, results))
        fields["ispName"] = merge.build_isp_name(fields.get("isp"))

        risks = {flag: merge.build_risk_flag(flag, results) for flag in merge.RISK_FLAGS}
        classification = merge.merge_ip_type(results)
        signals = merge.detect_signals(fields, risks, results=results)

        sources_meta = {}
        for n in plan:
            r = results.get(n) or {}
            sources_meta[n] = {
                "tier": REGISTRY[n]["tier"],
                "status": "ok" if r.get("ok") else "error",
                "error": r.get("err"),
                "latencyMs": r.get("latencyMs"),
                "attempts": r.get("attempts"),
                "note": r.get("note"),
                "caps": REGISTRY[n]["caps"],
                "weight": REGISTRY[n]["weight"],
            }

        verdict = merge.compute_verdict(
            risks,
            signals,
            sources_meta,
            results=results,
            fields=fields,
            radar=radar_res,
        )
        insights = merge.build_insights(
            results, fields, verdict, radar=radar_res, ippure=ippure_res
        )

        warnings = []
        tor_meta = sources_meta.get("tor-exitlist")
        if tor_meta and tor_meta["status"] != "ok":
            warnings.append("Tor 出口列表获取失败，tor 判定可能缺源: %s" % tor_meta.get("error"))
        for n, m in sources_meta.items():
            if m["status"] != "ok" and REGISTRY[n].get("needs_key"):
                warnings.append("%s 未生效（%s）—— 相关判定缺源：%s"
                                % (n, m["error"], ",".join(REGISTRY[n]["caps"])))
        if risks["residentialProxy"]["coverage"] == "none":
            warnings.append("住宅代理隧道（residentialProxy）无可用源 —— "
                            "该项「无信号」不代表干净。免费源只有 ipregistry 能给，"
                            "真正可靠需付费的 Spur/Synthient。")
        if risks["abuser"]["coverage"] == "none":
            warnings.append("滥用记录（abuser）无可用源 —— 未命中不等于清白。")

        ok_count = sum(1 for m in sources_meta.values() if m["status"] == "ok")
        conflict_count = sum(1 for f in fields.values() if f.get("status") == "conflict")

        payload = {
            "schema": SCHEMA_VERSION,
            "query": {
                "ip": ip,
                "mode": mode_tag,
                "asOf": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "tiers": sorted(tiers) if tiers else ["T0", "T1"],
                "fast": bool(fast),
                "retries": retries,
            },
            "verdict": verdict,
            "signals": signals,
            "fields": fields,
            "classification": classification,
            "security": risks,
            "insights": insights,
            "coverage": {
                "sourcesSelected": len(plan),
                "sourcesOk": ok_count,
                "sourcesError": len(plan) - ok_count,
                "fieldsConflict": conflict_count,
                "fieldsAbsent": sum(1 for f in fields.values() if f.get("status") == "absent"),
                "byTier": {t: sum(1 for n in plan if REGISTRY[n]["tier"] == t)
                           for t in ("T0", "T1")},
            },
            "sources": sources_meta,
            "warnings": warnings,
            "cache": {"hit": False, "ttlSeconds": self.cache.ttl},
        }
        if self.cache.ttl > 0 and ok_count > 0:
            self.cache.set(cache_key, payload)
        return copy.deepcopy(payload)

    def check(
        self,
        ip=None,
        *,
        sources=None,
        tiers=None,
        fast=False,
        budget=None,
        nocache=False,
        retries=None,
        client_timezone=None,
        client_language=None,
        view="full",
        mode=None,
    ):
        """执行单个 IP 检查并返回指定视图（summary | full | raw | text）。"""
        eff_mode = mode or ("self" if not ip else "explicit")
        if ip:
            target_ip = validate_ip(ip)
        else:
            pub, err = self.resolve_egress_ip()
            if not pub:
                raise RuntimeError(err or "无法解析公网出口 IP")
            target_ip = pub

        if retries is None:
            eff_retries = 0 if fast else self.retries
        else:
            eff_retries = max(0, min(3, int(retries)))
        only_set = ({x.strip() for x in sources if x.strip()}
                    if isinstance(sources, (list, set, tuple))
                    else {x.strip() for x in str(sources).split(",") if x.strip()}
                    if sources else None)
        tier_set = ({x.strip() for x in tiers if x.strip()}
                    if isinstance(tiers, (list, set, tuple))
                    else {x.strip() for x in str(tiers).split(",") if x.strip()}
                    if tiers else None)

        payload = self._gather_core(
            target_ip,
            only=only_set,
            tiers=tier_set,
            fast=fast,
            retries=eff_retries,
            budget=budget,
            use_cache=not nocache,
            is_self=(eff_mode == "self"),
        )
        payload["query"]["mode"] = eff_mode
        payload["consistency"] = check_consistency(
            payload["fields"], client_timezone, client_language
        )

        if view == "text":
            return render_text(payload)
        if view == "raw":
            return payload
        if view == "summary":
            return build_summary(payload)
        return build_full(payload)

    def check_batch(self, ips, *, max_workers=4, **kwargs):
        """并发批量查询多个 IP（保持输入顺序，单条失败不拖垮整批）。"""
        if not isinstance(ips, (list, tuple)):
            raise ValueError("ips must be a list")
        results = {}
        errors = {}
        with ThreadPoolExecutor(max_workers=max(1, min(int(max_workers), 8))) as pool:
            futs = {pool.submit(self.check, ip, **kwargs): str(ip) for ip in ips}
            for fut in as_completed(futs):
                raw_ip = futs[fut]
                try:
                    results[raw_ip] = fut.result()
                except Exception as e:
                    errors[raw_ip] = "%s: %s" % (type(e).__name__, e)
        return {"results": results, "errors": errors}

    def health(self):
        eff_keys = get_keys(self.keys)
        return {
            "ok": True,
            "schema": SCHEMA_VERSION,
            "torLoaded": tor_is_warm(),
            "cacheEntries": self.cache.size(),
            "proxyConfigured": bool(resolve_proxy(self.proxy)),
            "keysConfigured": [k for k, v in eff_keys.items() if v],
        }

    def schema(self):
        return build_schema()

    def close(self):
        self.cache.close()


def check_ip(ip=None, **kwargs):
    """一次性便捷调用接口（适合快速脚本/单次嵌入式调用）。"""
    client_keys = kwargs.pop("keys", None)
    proxy = kwargs.pop("proxy", None)
    timeout = kwargs.pop("timeout", TIMEOUT)
    client = IpRecon(keys=client_keys, proxy=proxy, timeout=timeout, cache_ttl=0)
    try:
        return client.check(ip, **kwargs)
    finally:
        client.close()
