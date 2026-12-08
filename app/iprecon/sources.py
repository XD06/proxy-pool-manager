#!/usr/bin/env python3
"""
sources.py — 数据源注册表 + 适配器

渠道分级（按项目约束：可靠的优先、直连优先、免费 key 次之、付费不接）:

    T0  免 key 直连         无条件调用，永远是最低依赖
    T1  免费 key（注册即得） 有 env/传入 key 才调用，没有则跳过并记录
    T2  付费                 本期不接入（Spur / Synthient / IPQS 详细 / MaxMind）

每个适配器只负责「翻译」，不做裁决 —— 裁决在 merge.py。
适配器返回:
    {
      "ok": bool, "err": str|None,
      "fields": {字段名: 值},        # 本源的原始断言，未归一化
      "sec":    {标记名: bool},       # 只放本源「明确」断言的风险标记
      "authority": [本源的权威字段],   # 仅在该字段上有一票定音权
      "extra":  {...},               # 结构化扩展情报（纯净度、共享人数、场景星级等）
      "note": str,
    }

原则：源没提的字段就不要放 key —— 留空 = 未观测，不是 false。
"""

from collections import defaultdict, deque
import gzip
import http.client
import io
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

TIMEOUT = float(os.environ.get("IP_RECON_TIMEOUT", "8"))
UA = "ip-recon/2.1 (multi-source aggregator)"


def load_dotenv(path=None):
    """若存在 .env 文件，将其尚未设置的环境变量注入 os.environ（不覆盖已有值）。"""
    candidates = [path] if path else [
        os.path.join(os.getcwd(), ".env"),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"),
    ]
    seen = set()
    for p in candidates:
        if not p:
            continue
        ap = os.path.abspath(p)
        if ap in seen or not os.path.isfile(ap):
            continue
        seen.add(ap)
        try:
            with open(ap, "r", encoding="utf-8") as f:
                for raw in f:
                    line = raw.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k = k.strip()
                    v = v.strip()
                    if len(v) >= 2 and ((v[0] == v[-1] == '"') or (v[0] == v[-1] == "'")):
                        v = v[1:-1]
                    if k and k not in os.environ:
                        os.environ[k] = v
        except OSError:
            pass


load_dotenv()


# ───────────────────────── 动态密钥与代理 ─────────────────────────

KEY_ENV_MAP = {
    "ipapi_is":         "IPAPI_IS_KEY",
    "ipregistry":       "IPREGISTRY_KEY",
    "abuseipdb":        "ABUSEIPDB_KEY",
    "scamalytics":      "SCAMALYTICS_KEY",
    "proxycheck":       "PROXYCHECK_KEY",
    "ip2location":      "IP2LOCATION_KEY",
    "cloudflare_radar": "CLOUDFLARE_RADAR_TOKEN",
}


def get_keys(overrides=None):
    """动态读取 API Keys，支持环境变量与运行时覆盖。"""
    out = {k: os.environ.get(env_name, "").strip() for k, env_name in KEY_ENV_MAP.items()}
    if overrides:
        for k, v in overrides.items():
            if v is not None:
                out[k] = str(v).strip()
    return out


# 兼容旧代码直接访问 KEYS
KEYS = get_keys()


def resolve_proxy(proxy=None):
    """解析代理地址：
    - proxy="" / "direct" / "none" → 强制直连（绕过环境代理）
    - proxy="http://..." 或 "127.0.0.1:10808" → 规范化为代理 URL
    - proxy=None → 读取 IP_RECON_PROXY / HTTPS_PROXY / HTTP_PROXY；若均未设置返回 None
    """
    if proxy is not None:
        p = str(proxy).strip()
        if p.lower() in ("", "direct", "none"):
            return ""
        return p if "://" in p else ("http://" + p)
    for name in ("IP_RECON_PROXY", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        v = os.environ.get(name, "").strip()
        if v:
            return v if "://" in v else ("http://" + v)
    return None


def _build_opener(proxy=None):
    p = resolve_proxy(proxy)
    if p is None:
        return None
    if p == "":
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(urllib.request.ProxyHandler({"http": p, "https": p}))


# ─────────────────────── HTTP Keep-Alive 连接池 ───────────────────────

class _ConnPool:
    """线程安全的 HTTP/HTTPS Keep-Alive 连接池，支持直连与 HTTP 代理隧道。"""

    def __init__(self, max_per_key=4, idle_ttl=55.0):
        self.max_per_key = max_per_key
        self.idle_ttl = idle_ttl
        self._lock = threading.Lock()
        self._pool = defaultdict(deque)  # key -> deque[(ts, conn)]

    def _make_conn(self, scheme, host, port, proxy_url, timeout):
        if proxy_url:
            pu = urllib.parse.urlparse(proxy_url)
            phost = pu.hostname
            pport = pu.port or (443 if pu.scheme == "https" else 80)
            if scheme == "https":
                conn = http.client.HTTPSConnection(phost, pport, timeout=timeout)
                conn.set_tunnel(host, port)
                return conn
            return http.client.HTTPConnection(phost, pport, timeout=timeout)
        if scheme == "https":
            return http.client.HTTPSConnection(host, port, timeout=timeout)
        return http.client.HTTPConnection(host, port, timeout=timeout)

    def acquire(self, scheme, host, port, proxy_url, timeout):
        key = (proxy_url or "", scheme, host, port)
        now = time.time()
        with self._lock:
            q = self._pool[key]
            while q:
                ts, conn = q.pop()
                if now - ts <= self.idle_ttl and conn.sock is not None:
                    conn.timeout = timeout
                    try:
                        conn.sock.settimeout(timeout)
                        return conn, True
                    except OSError:
                        try:
                            conn.close()
                        except Exception:
                            pass
                else:
                    try:
                        conn.close()
                    except Exception:
                        pass
        return self._make_conn(scheme, host, port, proxy_url, timeout), False

    def release(self, scheme, host, port, proxy_url, conn):
        key = (proxy_url or "", scheme, host, port)
        with self._lock:
            q = self._pool[key]
            if len(q) >= self.max_per_key:
                try:
                    conn.close()
                except Exception:
                    pass
                return
            q.append((time.time(), conn))


_CONN_POOL = _ConnPool()


def _urllib_get(url, headers, timeout, proxy):
    req = urllib.request.Request(url, headers=headers)
    opener = _build_opener(proxy)
    open_fn = opener.open if opener is not None else urllib.request.urlopen
    with open_fn(req, timeout=timeout) as r:
        raw = r.read()
        if (r.headers.get("Content-Encoding") or "").lower() == "gzip":
            raw = gzip.decompress(raw)
        return raw


def _pooled_http_get(url, headers, timeout, proxy_url):
    """使用连接池执行 GET（支持 301/302/303/307/308 重定向与 gzip 解压）。"""
    cur_url = url
    for _ in range(5):
        u = urllib.parse.urlparse(cur_url)
        scheme = u.scheme.lower()
        host = u.hostname
        port = u.port or (443 if scheme == "https" else 80)
        path = (u.path or "/") + (("?" + u.query) if u.query else "")
        target = cur_url if (proxy_url and scheme == "http") else path

        for attempt in range(2):
            conn, from_pool = _CONN_POOL.acquire(scheme, host, port, proxy_url, timeout)
            try:
                conn.request("GET", target, headers=headers)
                resp = conn.getresponse()
                raw = resp.read()
                status = resp.status
                will_close = resp.will_close
                loc = resp.getheader("Location")
                enc = (resp.getheader("Content-Encoding") or "").lower()
                if will_close or status >= 500:
                    conn.close()
                else:
                    _CONN_POOL.release(scheme, host, port, proxy_url, conn)
                break
            except (http.client.HTTPException, OSError):
                try:
                    conn.close()
                except Exception:
                    pass
                if from_pool and attempt == 0:
                    continue
                raise

        if status in (301, 302, 303, 307, 308) and loc:
            cur_url = urllib.parse.urljoin(cur_url, loc)
            continue
        if status >= 400:
            raise urllib.error.HTTPError(cur_url, status, "", None, io.BytesIO(raw))
        if enc == "gzip":
            raw = gzip.decompress(raw)
        return raw
    raise RuntimeError("too many redirects")


def http_get(url, headers=None, timeout=TIMEOUT, as_text=False, proxy=None):
    h = {"User-Agent": UA, "Accept": "application/json, */*", "Accept-Encoding": "gzip"}
    if headers:
        h.update(headers)
    p = resolve_proxy(proxy)
    # 若显式或环境配置为 socks 代理，或者未配环境变量但系统存在注册表代理，则回退 urllib
    if p and not p.startswith(("http://", "https://")):
        raw = _urllib_get(url, h, timeout, proxy)
    elif p is None and urllib.request.getproxies():
        raw = _urllib_get(url, h, timeout, proxy)
    else:
        raw = _pooled_http_get(url, h, timeout, p or None)

    txt = raw.decode("utf-8", "replace")
    if as_text:
        return txt, None
    try:
        return json.loads(txt), None
    except json.JSONDecodeError:
        return None, "not-json (%dB)" % len(raw)


def safe(url, headers=None, timeout=TIMEOUT, as_text=False, proxy=None):
    """返回 (data, err)，永不抛异常。"""
    try:
        return http_get(url, headers=headers, timeout=timeout, as_text=as_text, proxy=proxy)
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")[:120]
        except Exception:
            pass
        return None, "HTTP %d %s" % (e.code, body).strip()
    except Exception as e:
        return None, "%s: %s" % (type(e).__name__, e)


def empty(err=None, note=None):
    return {"ok": False, "err": err, "fields": {}, "sec": {}, "note": note}


# ────────────────────────── 类型归一化 ──────────────────────────

# 各源枚举五花八门，统一成 6 类。归一只为「能比较」，不丢弃原始值。
IP_TYPE_MAP = {
    "isp": "residential", "residential": "residential", "consumer": "residential",
    "hosting": "hosting", "datacenter": "hosting", "data center": "hosting",
    "cloud": "hosting", "server": "hosting", "cdn": "hosting",
    "business": "business", "enterprise": "business", "organization": "business",
    "mobile": "mobile", "wireless": "mobile", "cellular": "mobile",
    "education": "education", "government": "government",
    "vpn": "vpn", "proxy": "proxy", "tor": "tor",
}


def norm_type(v):
    if not v:
        return None
    return IP_TYPE_MAP.get(str(v).strip().lower())


# ─────────────────────── 各源适配器 ───────────────────────

def src_ip_api(ip, *, proxy=None, timeout=TIMEOUT, keys=None):
    """T0 · 免 key · 45 req/min。最轻量的 proxy/hosting/mobile 三布尔。"""
    url = ("http://ip-api.com/json/%s?fields=status,message,country,countryCode,region,"
           "regionName,city,zip,lat,lon,timezone,isp,org,as,asname,reverse,"
           "mobile,proxy,hosting" % ip)
    d, err = safe(url, timeout=timeout, proxy=proxy)
    if err or not d:
        return empty(err)
    if d.get("status") != "success":
        return empty(d.get("message") or "status != success")
    asn = (d.get("as") or "").split(" ")[0] or None
    return {
        "ok": True, "err": None,
        "fields": {
            "country": d.get("country"), "countryCode": d.get("countryCode"),
            "region": d.get("regionName"), "city": d.get("city"),
            "postal": d.get("zip"), "timezone": d.get("timezone"),
            "lat": d.get("lat"), "lon": d.get("lon"),
            "isp": d.get("isp"), "org": d.get("org"),
            "asn": asn, "asnName": d.get("asname"), "reverse": d.get("reverse"),
            "ipTypeRaw": ("hosting" if d.get("hosting")
                          else "mobile" if d.get("mobile") else None),
        },
        "sec": {"proxy": d.get("proxy"), "datacenter": d.get("hosting"),
                "mobile": d.get("mobile")},
    }


def src_ipwho_is(ip, *, proxy=None, timeout=TIMEOUT, keys=None):
    """T0 · 免 key。归属地 + ASN，无风险字段。"""
    d, err = safe("https://ipwho.is/%s" % ip, timeout=timeout, proxy=proxy)
    if err or not d:
        return empty(err)
    if not d.get("success"):
        return empty(d.get("message") or "success=false")
    c = d.get("connection") or {}
    tz = d.get("timezone") or {}
    return {
        "ok": True, "err": None,
        "fields": {
            "country": d.get("country"), "countryCode": d.get("country_code"),
            "region": d.get("region"), "city": d.get("city"),
            "postal": d.get("postal"), "timezone": tz.get("id"),
            "lat": d.get("latitude"), "lon": d.get("longitude"),
            "isp": c.get("isp"), "org": c.get("org"),
            "asn": ("AS%s" % c["asn"]) if c.get("asn") else None,
            "asnName": c.get("org"), "reverse": None,
        },
        "sec": {},
    }


def src_ipinfo(ip, *, proxy=None, timeout=TIMEOUT, keys=None):
    """T0 · 免 token 仅基础字段。privacy 模块需付费，不接。"""
    d, err = safe("https://ipinfo.io/%s/json" % ip, timeout=timeout, proxy=proxy)
    if err or not d:
        return empty(err)
    if d.get("error"):
        return empty(str(d.get("error")))
    loc = (d.get("loc") or "").split(",")
    org = d.get("org") or ""
    return {
        "ok": True, "err": None,
        "fields": {
            "country": d.get("country"), "countryCode": d.get("country"),
            "region": d.get("region"), "city": d.get("city"),
            "postal": d.get("postal"), "timezone": d.get("timezone"),
            "lat": float(loc[0]) if len(loc) == 2 else None,
            "lon": float(loc[1]) if len(loc) == 2 else None,
            "isp": org or None, "org": org or None,
            "asn": org.split(" ")[0] if org.startswith("AS") else None,
            "asnName": None, "reverse": d.get("hostname"),
        },
        "sec": {},
    }


def _detect_rdap_rir(d):
    port43 = str(d.get("port43") or "").lower()
    links = [lk for lk in (d.get("links") or []) if isinstance(lk, dict)]
    self_hrefs = " ".join(str(lk.get("href") or "").lower() for lk in links if str(lk.get("rel") or "").lower() == "self")
    all_hrefs = " ".join(str(lk.get("href") or "").lower() for lk in links)
    for hay in (port43, self_hrefs, all_hrefs):
        if not hay:
            continue
        for rir in ("arin", "ripe", "apnic", "lacnic", "afrinic"):
            if rir in hay:
                return rir.upper()
    return None


def _extract_rdap_registrant_country(entities):
    ordered = sorted(
        entities or [],
        key=lambda e: 0 if "registrant" in (e.get("roles") or []) else 1,
    )
    for e in ordered:
        v = (e.get("vcardArray") or [None, None])[1]
        if not v:
            continue
        for item in v:
            if not item or item[0] != "adr":
                continue
            if len(item) > 3 and isinstance(item[3], list) and len(item[3]) > 6 and str(item[3][6]).strip():
                return str(item[3][6]).strip()
            if len(item) > 1 and isinstance(item[1], dict):
                label = str(item[1].get("label") or "").strip()
                if label:
                    lines = [ln.strip() for ln in label.splitlines() if ln.strip()]
                    if lines:
                        return lines[-1]
    return None


def src_rdap(ip, *, proxy=None, timeout=TIMEOUT, keys=None):
    """T0 · 完全免费 · 权威(仅限「网段登记」相关字段)。
    注意：不提供 isp/org —— entity fn 是网络登记名(如 'HINET Network-Adm')，
    不是运营商品牌，用它覆盖 IP 库会得出错误结论。"""
    d, err = safe("https://rdap.org/ip/%s" % ip, timeout=timeout, proxy=proxy)
    if err or not d:
        return empty(err)
    if not d.get("handle"):
        return empty("no handle")
    names = []
    for e in d.get("entities") or []:
        v = (e.get("vcardArray") or [None, None])[1]
        if not v:
            continue
        for item in v:
            if item and item[0] == "fn" and len(item) > 3 and item[3]:
                names.append(item[3])
    rir = _detect_rdap_rir(d)
    reg_country_raw = _extract_rdap_registrant_country(d.get("entities") or [])
    return {
        "ok": True, "err": None,
        "authority": ["registeredCountry", "registeredName", "registeredHandle", "rir", "registrantCountryRaw"],
        "fields": {
            # 登记国 ≠ 定位国。分开存，由 merge 层判 geo_mismatch。
            "registeredCountry": d.get("country"),
            "registeredName": d.get("name"),
            "registeredHandle": d.get("handle"),
            "registeredType": d.get("type"),
            "registeredEntities": names[:3],
            "rir": rir,
            "registrantCountryRaw": reg_country_raw,
        },
        "sec": {},
        "note": "RIR 网段登记，非实时定位",
    }


def src_ripestat(ip, *, proxy=None, timeout=TIMEOUT, keys=None):
    """T0 · 完全免费 · 权威(BGP 公告 / ASN 归属)。"""
    d, err = safe("https://stat.ripe.net/data/prefix-overview/data.json?resource=%s" % ip,
                  timeout=timeout, proxy=proxy)
    if err or not d:
        return empty(err)
    if d.get("status") != "ok":
        return empty(str(d.get("status")))
    data = d.get("data") or {}
    asns = data.get("asns") or []
    first = asns[0] if asns else {}
    return {
        "ok": True, "err": None,
        "authority": ["asn", "asnName"],
        "fields": {
            "asn": ("AS%s" % first["asn"]) if first.get("asn") else None,
            "asnName": first.get("holder"),
            "announcedPrefix": data.get("resource"),
            "isAnnounced": data.get("announced"),
            "allAsns": [{"asn": a.get("asn"), "holder": a.get("holder")} for a in asns[:3]],
        },
        "sec": {},
        "note": "BGP 路由公告",
    }


def src_stopforumspam(ip, *, proxy=None, timeout=TIMEOUT, keys=None):
    """T0 · 免费。论坛/评论垃圾信息滥用记录。"""
    d, err = safe("https://api.stopforumspam.org/api?ip=%s&json" % ip,
                  timeout=timeout, proxy=proxy)
    if err or not d:
        return empty(err)
    if not d.get("success"):
        return empty("success=false")
    ipd = d.get("ip") or {}
    appears = ipd.get("appears", 0) or 0
    return {
        "ok": True, "err": None,
        "fields": {"abuseReports": appears,
                   "abuseLastSeen": ipd.get("lastseen")},
        "sec": {"abuser": appears > 0},
    }


def src_blocklist_de(ip, *, proxy=None, timeout=TIMEOUT, keys=None):
    """T0 · 免费。返回 HTML 文本(attacks: N<br />reports: N)，不是 JSON。"""
    txt, err = safe("https://api.blocklist.de/api.php?ip=%s" % ip,
                    as_text=True, timeout=timeout, proxy=proxy)
    if err or not txt or "attacks" not in txt:
        return empty(err or "unparsable")
    m = re.search(r"attacks:\s*(\d+)", txt)
    n = int(m.group(1)) if m else 0
    r = re.search(r"reports:\s*(\d+)", txt)
    return {
        "ok": True, "err": None,
        "fields": {"attackReports": n,
                   "abuseReportsTotal": int(r.group(1)) if r else None},
        "sec": {"abuser": n > 0},
    }


_TOR_LOCK = threading.Lock()
_TOR = {"ts": 0.0, "err_ts": 0.0, "set": set(), "err": None}
TOR_CACHE_TTL = 3600
TOR_ERR_COOLDOWN = 60


def tor_exit_set(force=False, proxy=None, timeout=TIMEOUT):
    """T0 · 免费 · 权威。Tor 官方出口节点全量列表，缓存 1h，失败冷却 60s。
    加锁防并发雪崩；绝不在调用线程外阻塞其他数据源。"""
    now = time.time()
    if not force:
        if _TOR["set"] and now - _TOR["ts"] < TOR_CACHE_TTL:
            return _TOR["set"], None
        if not _TOR["set"] and _TOR["err"] and now - _TOR["err_ts"] < TOR_ERR_COOLDOWN:
            return _TOR["set"], _TOR["err"]

    with _TOR_LOCK:
        now = time.time()
        if not force:
            if _TOR["set"] and now - _TOR["ts"] < TOR_CACHE_TTL:
                return _TOR["set"], None
            if not _TOR["set"] and _TOR["err"] and now - _TOR["err_ts"] < TOR_ERR_COOLDOWN:
                return _TOR["set"], _TOR["err"]

        txt, err = safe("https://check.torproject.org/torbulkexitlist",
                        as_text=True, timeout=timeout, proxy=proxy)
        if not err and txt:
            s = {ln.strip() for ln in txt.splitlines() if ln.strip() and not ln.startswith("#")}
            if s:
                _TOR.update(ts=now, err_ts=0.0, set=s, err=None)
                return s, None
            err = "empty list"
        _TOR["err"] = err
        _TOR["err_ts"] = now
        return _TOR["set"], _TOR["err"]


def tor_is_warm():
    return bool(_TOR["set"]) and (time.time() - _TOR["ts"] < TOR_CACHE_TTL)


def warmup_tor_async(proxy=None, timeout=TIMEOUT):
    """后台预热 Tor 出口列表（守护线程，不阻塞启动）。"""
    def _run():
        tor_exit_set(proxy=proxy, timeout=timeout)
    t = threading.Thread(target=_run, name="tor-warmup", daemon=True)
    t.start()
    return t


def src_tor(ip, exits=None, *, proxy=None, timeout=TIMEOUT, keys=None):
    """T0 · 权威判定：命中即确认，未命中即明确否定。"""
    err = None
    if exits is None:
        exits, err = tor_exit_set(proxy=proxy, timeout=timeout)
    if not exits:
        return empty(err or "tor exit list unavailable")
    hit = ip in exits
    return {
        "ok": True, "err": None, "authority": ["tor"],
        "fields": {"isTorExit": hit, "torListSize": len(exits)},
        "sec": {"tor": hit},
        "note": "Tor 官方出口列表",
    }


def src_ipok(ip, *, proxy=None, timeout=TIMEOUT, keys=None):
    """T0 · 免 key（查指定 IP 15 次/UTC日）。聚合站，输出风控值/纯净度/共享人数/C段/场景星级。"""
    d, err = safe("https://ipok.io/api/ip?ip=%s" % ip, timeout=timeout, proxy=proxy)
    if err or not d:
        return empty(err)
    g = d.get("geo") or {}
    if not g:
        return empty("no geo")
    pb = d.get("purityBand") or {}
    su = d.get("sharedUsers") or {}
    seg = d.get("segment") or {}
    bl = d.get("blocklist") or {}
    return {
        "ok": True, "err": None,
        "fields": {
            "country": g.get("country"), "countryCode": g.get("countryCode"),
            "region": g.get("region"), "city": g.get("city"),
            "timezone": g.get("timezone"),
            "lat": g.get("lat"), "lon": g.get("lon"),
            "isp": g.get("isp"), "org": g.get("org"),
            "asn": g.get("asn"), "asnName": g.get("asName"),
            "reverse": g.get("reverse"),
            "ipTypeRaw": d.get("ipType"),
            "usageTypeRaw": d.get("usageType"),
            "nativeRaw": d.get("nativeType"),
            "aggregateRisk": d.get("risk"),
            "purityBand": pb.get("label"),
            "sharedUsersRange": su.get("range"),
            "segmentFlagged": seg.get("flagged"),
            "segmentTotal": seg.get("total"),
        },
        "sec": {"datacenter": (d.get("ipType") == "hosting") if d.get("ipType") else None},
        "extra": {
            "risk": d.get("risk"),
            "purityBand": {
                "label": pb.get("label"),
                "labelEn": pb.get("labelEn"),
                "tone": pb.get("tone"),
                "datacenterCapped": pb.get("datacenterCapped"),
            } if pb else None,
            "sharedUsers": {
                "range": su.get("range"),
                "quality": su.get("quality"),
            } if su else None,
            "segment": {
                "flagged": seg.get("flagged"),
                "total": seg.get("total"),
                "verdict": seg.get("verdict"),
            } if seg else None,
            "blocklist": {
                "listed": bl.get("listed") or [],
                "checked": bl.get("checked"),
                "total": bl.get("total"),
            } if bl else None,
            "nativeType": d.get("nativeType"),
            "scenarios": d.get("scenarios") or [],
            "services": d.get("services") or [],
            "media": d.get("media") or [],
            "asnHistoryCount": len(d.get("asnHistory") or []),
            "upstream": d.get("upstream"),
        },
        "note": "第三方聚合站，单源意见（%s）" % (d.get("upstream") or "live"),
    }


def src_proxycheck(ip, *, proxy=None, timeout=TIMEOUT, keys=None):
    """T0(免 key 100/天) / T1(免费 key 1000/天)。专注 proxy / VPN / risk 评分。"""
    k = get_keys(keys)["proxycheck"]
    url = "https://proxycheck.io/v2/%s?vpn=1&asn=1&risk=1" % ip
    if k:
        url += "&key=" + k
    d, err = safe(url, timeout=timeout, proxy=proxy)
    if err or not d:
        return empty(err)
    status = d.get("status")
    if status not in ("ok", "warning"):
        return empty(d.get("message") or str(status))
    ipd = d.get(ip)
    if not isinstance(ipd, dict):
        return empty("missing ip payload")

    pflag = ipd.get("proxy")
    is_proxy = True if pflag == "yes" else (False if pflag == "no" else None)
    ptype = str(ipd.get("type") or "").strip()
    ptype_low = ptype.lower()

    sec = {}
    if is_proxy is not None:
        sec["proxy"] = is_proxy
        if is_proxy and ptype_low == "vpn":
            sec["vpn"] = True
        elif not is_proxy:
            sec["vpn"] = False
    if ptype_low in ("hosting", "datacenter", "server", "cloud"):
        sec["datacenter"] = True

    asn_raw = ipd.get("asn")
    asn = ("AS%s" % asn_raw) if asn_raw and not str(asn_raw).upper().startswith("AS") else asn_raw
    return {
        "ok": True, "err": None,
        "fields": {
            "country": ipd.get("country"),
            "countryCode": ipd.get("isocode"),
            "region": ipd.get("region"),
            "city": ipd.get("city"),
            "postal": ipd.get("postcode"),
            "timezone": ipd.get("timezone"),
            "lat": ipd.get("latitude"),
            "lon": ipd.get("longitude"),
            "isp": ipd.get("provider"),
            "org": ipd.get("organisation"),
            "asn": asn,
            "reverse": ipd.get("hostname"),
            "ipTypeRaw": ptype or None,
            "proxycheckRisk": ipd.get("risk"),
        },
        "sec": sec,
        "extra": {
            "risk": ipd.get("risk"),
            "proxy": pflag,
            "type": ptype or None,
            "range": ipd.get("range"),
            "devices": ipd.get("devices"),
        },
        "note": "proxycheck.io v2（%s）" % ("带 key" if k else "免 key 100/天"),
    }


def src_ip2location(ip, *, proxy=None, timeout=TIMEOUT, keys=None):
    """T0(免 key 1000/天) / T1(免费 key 50,000/月)。基础定位 + 开放代理判断。"""
    k = get_keys(keys)["ip2location"]
    url = "https://api.ip2location.io/?ip=%s" % ip
    if k:
        url += "&key=" + k
    d, err = safe(url, timeout=timeout, proxy=proxy)
    if err or not d:
        return empty(err)
    if d.get("error"):
        e = d["error"]
        return empty(e.get("error_message") if isinstance(e, dict) else str(e))
    if not d.get("country_code"):
        return empty("empty payload")
    asn_raw = d.get("asn")
    asn = ("AS%s" % asn_raw) if asn_raw and not str(asn_raw).upper().startswith("AS") else asn_raw
    sec = {}
    if isinstance(d.get("is_proxy"), bool):
        sec["proxy"] = d["is_proxy"]
    return {
        "ok": True, "err": None,
        "fields": {
            "country": d.get("country_name"),
            "countryCode": d.get("country_code"),
            "region": d.get("region_name"),
            "city": d.get("city_name"),
            "postal": d.get("zip_code"),
            # 注意: ip2location 返回 "+01:00" 偏移而非 IANA 时区，不写入 timezone
            "lat": d.get("latitude"),
            "lon": d.get("longitude"),
            "isp": d.get("as"),
            "asn": asn,
            "asnName": d.get("as"),
        },
        "sec": sec,
        "note": "ip2location.io（%s）" % ("免费 key 5万/月" if k else "免 key 1000/天"),
    }


def src_ipapi_is(ip, *, proxy=None, timeout=TIMEOUT, keys=None):
    """T0(11字段) / T1(完整，需免费 key 1000/天含商用)。
    免费模式 company 是字符串，带 key 是对象 —— 两种都能吃。"""
    k = get_keys(keys)["ipapi_is"]
    url = "https://api.ipapi.is?q=%s" % ip
    if k:
        url += "&key=" + k
    d, err = safe(url, timeout=timeout, proxy=proxy)
    if err or not d:
        return empty(err)
    if d.get("error"):
        return empty(str(d.get("error")))

    comp_raw = d.get("company")
    comp = comp_raw if isinstance(comp_raw, dict) else {"name": comp_raw}
    asn = d.get("asn") if isinstance(d.get("asn"), dict) else {}
    loc = d.get("location") if isinstance(d.get("location"), dict) else {}
    full = bool(k)
    rir = (str(d.get("rir") or "").strip().upper()) or None
    asn_country = (str(asn.get("country") or "").strip().upper()) or None

    fields = {
        "country": loc.get("country") or d.get("country"),
        "countryCode": loc.get("country_code") or d.get("country_code"),
        "region": loc.get("state") or d.get("region"),
        "city": loc.get("city") or d.get("city"),
        "timezone": loc.get("timezone") or d.get("timezone"),
        "lat": loc.get("latitude") if loc.get("latitude") is not None else d.get("lat"),
        "lon": loc.get("longitude") if loc.get("longitude") is not None else d.get("lon"),
        "isp": comp.get("name"), "org": comp.get("name"),
        "asn": ("AS%s" % asn["asn"]) if asn.get("asn") else None,
        "asnName": asn.get("descr"), "reverse": d.get("hostname"),
        "rir": rir,
        "asnCountry": asn_country,
    }
    sec = {}
    if full:
        fields["ipTypeRaw"] = comp.get("type")
        sec = {"datacenter": d.get("is_datacenter"), "proxy": d.get("is_proxy"),
               "vpn": d.get("is_vpn"), "tor": d.get("is_tor"),
               "abuser": d.get("is_abuser"),
               "cloudProvider": d.get("is_crawler")}
        fields["asnAbuserScore"] = asn.get("abuser_score")
    return {
        "ok": True, "err": None, "fields": fields, "sec": sec,
        "extra": {"rir": rir, "asnCountry": asn_country},
        "note": "完整字段" if full else "免 key 模式仅 11 字段，风险标记缺源",
    }


def src_ipregistry(ip, *, proxy=None, timeout=TIMEOUT, keys=None):
    """T1 · 需免费 key（官方明确说明 tryout 被重度限流）。
    免费源里唯一提供 is_residential_proxy 的 —— 关键但脆弱。"""
    key = get_keys(keys)["ipregistry"]
    if not key:
        return empty("未配置 IPREGISTRY_KEY（tryout 被官方重度限流，不可靠）",
                     note="住宅代理判定缺源")
    d, err = safe("https://api.ipregistry.co/%s?key=%s" % (ip, key),
                  timeout=timeout, proxy=proxy)
    if err or not d:
        return empty(err, note="住宅代理判定缺源")
    if d.get("code"):
        return empty("%s: %s" % (d.get("code"), d.get("message")),
                     note="住宅代理判定缺源")
    loc = d.get("location") or {}
    conn = d.get("connection") or {}
    comp = d.get("company") or {}
    sec = d.get("security") or {}
    return {
        "ok": True, "err": None,
        "fields": {
            "country": (loc.get("country") or {}).get("name"),
            "countryCode": (loc.get("country") or {}).get("code"),
            "region": (loc.get("region") or {}).get("name"),
            "city": loc.get("city"),
            "lat": loc.get("latitude"), "lon": loc.get("longitude"),
            "isp": conn.get("organization") or comp.get("name"),
            "org": comp.get("name"),
            "asn": ("AS%s" % conn["asn"]) if conn.get("asn") else None,
            "asnName": conn.get("organization"),
            "ipTypeRaw": comp.get("type"),
            "usageTypeRaw": conn.get("type"),
        },
        "sec": {
            "datacenter": sec.get("is_cloud_provider"),
            "proxy": sec.get("is_proxy"),
            "vpn": sec.get("is_vpn"),
            "tor": sec.get("is_tor"),
            "residentialProxy": sec.get("is_residential_proxy"),
            "relay": sec.get("is_relay"),
            "abuser": bool(sec.get("is_abuser") or sec.get("is_attacker")),
            "anonymous": sec.get("is_anonymous"),
        },
    }


def src_abuseipdb(ip, *, proxy=None, timeout=TIMEOUT, keys=None):
    """T1 · 免费 key 1000/天。滥用举报库，最权威的「案底」。"""
    key = get_keys(keys)["abuseipdb"]
    if not key:
        return empty("未配置 ABUSEIPDB_KEY（免费 1000/天）")
    d, err = safe("https://api.abuseipdb.com/api/v2/check?ipAddress=%s&maxAgeInDays=90" % ip,
                  headers={"Key": key, "Accept": "application/json"},
                  timeout=timeout, proxy=proxy)
    if err or not d:
        return empty(err)
    dt = d.get("data") or {}
    score = dt.get("abuseConfidenceScore", 0) or 0
    return {
        "ok": True, "err": None,
        "fields": {"abuseConfidenceScore": score,
                   "abuseReports": dt.get("totalReports"),
                   "abuseLastSeen": dt.get("lastReportedAt"),
                   "usageTypeRaw": dt.get("usageType"),
                   "domain": dt.get("domain"),
                   "isWhitelisted": dt.get("isWhitelisted")},
        "sec": {"abuser": score >= 25},
        "extra": {
            "confidenceScore": score,
            "totalReports": dt.get("totalReports"),
            "lastReportedAt": dt.get("lastReportedAt"),
            "isWhitelisted": dt.get("isWhitelisted"),
        },
        "note": "阈值 abuseConfidenceScore >= 25 判为 abuser",
    }


def src_scamalytics(ip, *, proxy=None, timeout=TIMEOUT, keys=None):
    """T1 · 免费 key 5000/月。欺诈分，银行/支付业广泛采用。"""
    key = get_keys(keys)["scamalytics"]
    if not key:
        return empty("未配置 SCAMALYTICS_KEY（免费 5000/月）")
    d, err = safe("https://api11.scamalytics.com/v3/?key=%s&ip=%s" % (key, ip),
                  timeout=timeout, proxy=proxy)
    if err or not d:
        return empty(err)
    if d.get("status") != "ok":
        return empty(str(d.get("status")))
    scam = d.get("scamalytics") or {}
    score = scam.get("scamalytics_ip_score")
    try:
        score = int(score)
    except (TypeError, ValueError):
        pass
    risk = scam.get("scamalytics_ip_risk")
    return {
        "ok": True, "err": None,
        "fields": {"fraudScore": score, "fraudRisk": risk},
        "sec": {"proxy": d.get("proxy") == "yes" if d.get("proxy") else None,
                "datacenter": bool(d.get("is_datacenter"))},
        "extra": {"score": score, "risk": risk},
        "note": "欺诈分 0-100，越低越干净",
    }


# ─────────────────────── 补充级接口（自查 / ASN） ───────────────────────

def fetch_ippure_self(*, proxy=None, timeout=TIMEOUT):
    """T0 · 免 key · 仅支持自查当前出口 IP（my.ippure.com/v1/info 忽略 ?ip= 参数）。"""
    d, err = safe("https://my.ippure.com/v1/info", timeout=timeout, proxy=proxy)
    if err or not d:
        return {"ok": False, "err": err or "empty"}
    if not d.get("ip"):
        return {"ok": False, "err": "missing ip"}
    return {
        "ok": True,
        "err": None,
        "ip": d.get("ip"),
        "asn": ("AS%s" % d["asn"]) if d.get("asn") else None,
        "fraudScore": d.get("fraudScore"),
        "isResidential": d.get("isResidential"),
        "isBroadcast": d.get("isBroadcast"),
        "countryCode": d.get("countryCode"),
        "city": d.get("city"),
    }


_RADAR_LOCK = threading.Lock()
_RADAR_CACHE = {}  # asn_num -> (expires_at, data)
RADAR_CACHE_TTL = 3600


def fetch_cloudflare_radar_asn(asn, *, proxy=None, timeout=TIMEOUT, keys=None):
    """T1 · 完全免费 Token · 按 ASN 查询 Cloudflare 全球边缘观测到的人机流量比（缓存 1h）。"""
    token = get_keys(keys)["cloudflare_radar"]
    if not token:
        return {"ok": False, "err": "未配置 CLOUDFLARE_RADAR_TOKEN（免费申请 Radar Read Token）"}
    if not asn:
        return {"ok": False, "err": "missing asn"}
    num = re.sub(r"[^0-9]", "", str(asn))
    if not num:
        return {"ok": False, "err": "invalid asn: %s" % asn}

    now = time.time()
    with _RADAR_LOCK:
        hit = _RADAR_CACHE.get(num)
        if hit and hit[0] > now:
            return dict(hit[1])

    url = ("https://api.cloudflare.com/client/v4/radar/http/summary/bot_class"
           "?asn=%s&dateRange=7d" % num)
    d, err = safe(url, headers={"Authorization": "Bearer " + token},
                  timeout=timeout, proxy=proxy)
    if err or not d:
        return {"ok": False, "err": err or "empty"}
    if not d.get("success"):
        errs = d.get("errors") or []
        msg = errs[0].get("message") if errs and isinstance(errs[0], dict) else str(errs)
        return {"ok": False, "err": msg or "success=false"}

    summary = (d.get("result") or {}).get("summary_0") or {}
    human = summary.get("human") or summary.get("LIKELY_HUMAN")
    bot = summary.get("bot") or summary.get("LIKELY_AUTOMATED")
    try:
        human_pct = round(float(human), 2) if human is not None else None
        bot_pct = round(float(bot), 2) if bot is not None else None
    except (TypeError, ValueError):
        human_pct, bot_pct = None, None
    res = {
        "ok": True,
        "err": None,
        "asn": "AS" + num,
        "dateRange": "7d",
        "humanPercent": human_pct,
        "botPercent": bot_pct,
        "raw": summary,
    }
    with _RADAR_LOCK:
        _RADAR_CACHE[num] = (time.time() + RADAR_CACHE_TTL, dict(res))
    return res


# ─────────────────────── 源注册表 ───────────────────────
# tier: T0 免 key 直连 / T1 免费 key / T2 付费（不接）
# weight: 冲突时的采信权重（仅用于同 tier 内排序，不跨级压过 T0）
# caps: 本源能提供什么，便于 /schema 与调试

REGISTRY = {
    "ip-api": {
        "tier": "T0", "weight": 0.70, "fn": src_ip_api,
        "caps": ["geo", "proxy", "hosting", "mobile"],
        "limit": "45 req/min，免 key",
    },
    "ipwho.is": {
        "tier": "T0", "weight": 0.55, "fn": src_ipwho_is,
        "caps": ["geo", "asn"],
        "limit": "免 key",
    },
    "ipinfo": {
        "tier": "T0", "weight": 0.70, "fn": src_ipinfo,
        "caps": ["geo", "asn"],
        "limit": "免 token 仅基础字段；privacy 模块付费不接",
    },
    "rdap": {
        "tier": "T0", "weight": 1.00, "fn": src_rdap,
        "caps": ["registeredCountry", "registeredName"],
        "limit": "完全免费；权威但仅限登记信息",
    },
    "ripestat": {
        "tier": "T0", "weight": 1.00, "fn": src_ripestat,
        "caps": ["asn", "asnName", "bgp"],
        "limit": "完全免费；权威 BGP",
    },
    "stopforumspam": {
        "tier": "T0", "weight": 0.65, "fn": src_stopforumspam,
        "caps": ["abuser"],
        "limit": "免费",
    },
    "blocklist.de": {
        "tier": "T0", "weight": 0.65, "fn": src_blocklist_de,
        "caps": ["abuser"],
        "limit": "免费；返回 HTML 需解析",
    },
    "tor-exitlist": {
        "tier": "T0", "weight": 1.00, "fn": src_tor,
        "caps": ["tor"],
        "limit": "免费；Tor 官方列表，权威",
    },
    "ipok": {
        "tier": "T0", "weight": 0.75, "fn": src_ipok,
        "caps": ["geo", "aggregate", "purity", "sharedUsers", "segment", "scenarios"],
        "limit": "免 key；查指定 IP 15 次/UTC日",
    },
    "proxycheck": {
        "tier": "T0", "weight": 0.80, "fn": src_proxycheck,
        "caps": ["geo", "proxy", "vpn", "risk"],
        "limit": "免 key 100/天；免费 key(PROXYCHECK_KEY) 1000/天",
        "optional_key": "PROXYCHECK_KEY",
    },
    "ip2location": {
        "tier": "T0", "weight": 0.65, "fn": src_ip2location,
        "caps": ["geo", "asn", "proxy"],
        "limit": "免 key 1000/天；免费 key(IP2LOCATION_KEY) 50000/月",
        "optional_key": "IP2LOCATION_KEY",
    },
    "ipapi.is": {
        "tier": "T1", "weight": 0.90, "fn": src_ipapi_is,
        "caps": ["geo", "proxy", "vpn", "tor", "datacenter", "abuser"],
        "limit": "免 key 仅 11 字段；免费 key 1000/天含商用",
        "needs_key": "IPAPI_IS_KEY",
    },
    "ipregistry": {
        "tier": "T1", "weight": 0.90, "fn": src_ipregistry,
        "caps": ["geo", "residentialProxy", "relay", "cloudProvider"],
        "limit": "免费 key；官方明示 tryout 被重度限流",
        "needs_key": "IPREGISTRY_KEY",
    },
    "abuseipdb": {
        "tier": "T1", "weight": 0.85, "fn": src_abuseipdb,
        "caps": ["abuser"],
        "limit": "免费 key 1000/天",
        "needs_key": "ABUSEIPDB_KEY",
    },
    "scamalytics": {
        "tier": "T1", "weight": 0.85, "fn": src_scamalytics,
        "caps": ["fraudScore", "proxy", "datacenter"],
        "limit": "免费 key 5000/月",
        "needs_key": "SCAMALYTICS_KEY",
    },
}

TIER_RANK = {"T0": 0, "T1": 1, "T2": 2}

# 快速模式跳过的高耗时/低配额源（仍保留本地已预热的 tor-exitlist）
FAST_SKIP_SOURCES = {"ipok", "rdap"}

# 谁在哪类判断上是「专源」（冲突时的凑票依据）
SPECIALIST = {
    "proxy":            ["ipregistry", "ipapi.is", "proxycheck", "scamalytics", "ip-api"],
    "vpn":              ["ipregistry", "ipapi.is", "proxycheck"],
    "tor":              ["tor-exitlist", "ipregistry", "ipapi.is"],
    "datacenter":       ["ipapi.is", "ipregistry", "ip-api", "scamalytics", "ipok", "proxycheck"],
    "residentialProxy": ["ipregistry"],
    "abuser":           ["abuseipdb", "stopforumspam", "blocklist.de", "ipregistry"],
    "relay":            ["ipregistry"],
}

# 定位字段的来源优先级（同票时按此顺序；T0 天然在前，T1 补位）
GEO_ORDER = ["ip-api", "ipwho.is", "ipinfo", "proxycheck", "ip2location", "ipok", "ipregistry", "ipapi.is"]
