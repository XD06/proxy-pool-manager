#!/usr/bin/env python3
"""
merge.py — 多源合并与冲突裁决

三条硬约束（来自项目要求）:
  1. 可靠优先：T0(免 key 直连) 先调用；T1(免费 key) 补位；T2(付费) 不接
  2. 无法确定就都留：同一字段多源不一致时，「全部保留 + 逐值标源」，
     不静默丢弃、不强选一个假装确定
  3. 每个值必须可溯源：任何返回的数据都带 sources 列表

输出模型（关键设计）:

  字段 = {
    "value":    <裁决值> 或 None,      # 仅当能确定时给出
    "status":   "agreed" | "majority" | "conflict" | "single" | "absent",
    "values":   [ {value, sources[], tier, weight} ],   # 全部值，含分歧
    "sources":  [采信该 value 的源],   # 与 value 对应
    "note":     str|None,
  }

  status 语义:
    agreed   → 所有表态源一致，可信
    majority → 票数过半，但仍记录少数派
    conflict → 无法确定，value=None，请自行判断（这是诚实）
    single   → 只有 1 个源表态，无交叉验证
    absent   → 无源提供
"""

from collections import defaultdict
import re

from .sources import (
    REGISTRY, SPECIALIST, GEO_ORDER, TIER_RANK, norm_type,
)

# 风险标记：只在这几个上做裁决
RISK_FLAGS = ["proxy", "vpn", "tor", "datacenter", "residentialProxy", "abuser", "relay"]

# 定位与归属字段
GEO_FIELDS = ["country", "countryCode", "region", "city", "postal", "timezone",
              "lat", "lon", "isp", "org", "asn", "asnName", "reverse"]

# 权威字段集合由各适配器在返回里声明（results[src]["authority"]），
# 此处不再从 REGISTRY 推导 —— 避免两处定义不一致。


def _tier_of(name):
    return REGISTRY.get(name, {}).get("tier", "T2")


def _weight_of(name):
    return REGISTRY.get(name, {}).get("weight", 0.5)


# ─────────────────── 国家名 ↔ 代码 归一 ───────────────────
# 各源给 country 有的是全名（Japan），有的是代码（JP）。
# 不归一就会把「Japan vs JP」判成国家分歧 —— 这是假分歧，会污染 low_consensus。
COUNTRY_ALIASES = {
    "united states": "US", "united states of america": "US", "usa": "US", "us": "US",
    "united kingdom": "GB", "great britain": "GB", "uk": "GB", "gb": "GB",
    "china": "CN", "cn": "CN",
    "hong kong": "HK", "hong kong sar": "HK", "hk": "HK",
    "macau": "MO", "macao": "MO", "mo": "MO",
    "taiwan": "TW", "taiwan, province of china": "TW", "tw": "TW",
    "japan": "JP", "jp": "JP",
    "korea": "KR", "south korea": "KR", "republic of korea": "KR", "kr": "KR",
    "singapore": "SG", "sg": "SG",
    "germany": "DE", "de": "DE",
    "france": "FR", "fr": "FR",
    "netherlands": "NL", "nl": "NL",
    "canada": "CA", "ca": "CA",
    "australia": "AU", "au": "AU",
    "india": "IN", "in": "IN",
    "russia": "RU", "russian federation": "RU", "ru": "RU",
    "brazil": "BR", "br": "BR",
    "vietnam": "VN", "viet nam": "VN", "vn": "VN",
    "thailand": "TH", "th": "TH",
    "malaysia": "MY", "my": "MY",
    "indonesia": "ID", "id": "ID",
    "philippines": "PH", "ph": "PH",
    "turkey": "TR", "tr": "TR",
    "spain": "ES", "es": "ES",
    "italy": "IT", "it": "IT",
    "poland": "PL", "pl": "PL",
    "sweden": "SE", "se": "SE",
    "switzerland": "CH", "ch": "CH",
    "ireland": "IE", "ie": "IE",
    "mexico": "MX", "mx": "MX",
    "argentina": "AR", "ar": "AR",
    "south africa": "ZA", "za": "ZA",
    "uae": "AE", "united arab emirates": "AE", "ae": "AE",
    "israel": "IL", "il": "IL",
    "ukraine": "UA", "ua": "UA",
    "finland": "FI", "fi": "FI",
    "norway": "NO", "no": "NO",
    "denmark": "DK", "dk": "DK",
    "austria": "AT", "at": "AT",
    "belgium": "BE", "be": "BE",
    "portugal": "PT", "pt": "PT",
    "czechia": "CZ", "czech republic": "CZ", "cz": "CZ",
    "new zealand": "NZ", "nz": "NZ",
    "romania": "RO", "ro": "RO",
    "lithuania": "LT", "lt": "LT",
    "latvia": "LV", "lv": "LV",
    "estonia": "EE", "ee": "EE",
    "bulgaria": "BG", "bg": "BG",
    "hungary": "HU", "hu": "HU",
    "greece": "GR", "gr": "GR",
    "egypt": "EG", "eg": "EG",
    "saudi arabia": "SA", "sa": "SA",
    "pakistan": "PK", "pk": "PK",
    "bangladesh": "BD", "bd": "BD",
    "sri lanka": "LK", "lk": "LK",
    "nepal": "NP", "np": "NP",
    "mongolia": "MN", "mn": "MN",
    "kazakhstan": "KZ", "kz": "KZ",
    "chile": "CL", "cl": "CL",
    "colombia": "CO", "co": "CO",
    "peru": "PE", "pe": "PE",
    "venezuela": "VE", "ve": "VE",
    "nigeria": "NG", "ng": "NG",
    "kenya": "KE", "ke": "KE",
}


def country_to_code(v):
    """国家名/代码 → ISO2。认不出来就原样返回大写，不猜。"""
    if v is None:
        return None
    s = str(v).strip().lower()
    if s in COUNTRY_ALIASES:
        return COUNTRY_ALIASES[s]
    if len(s) == 2:
        return s.upper()
    return str(v).strip().upper()


def _norm_value(field, v):
    """比较前归一化：只影响「是否相等」的判断，不改变对外返回的原始值。"""
    if v is None:
        return None
    if field == "countryCode":
        return str(v).strip().upper()
    if field == "country":
        return country_to_code(v)      # Japan / JP → JP，消除假分歧
    if field in ("lat", "lon"):
        try:
            # 2 位小数 ≈ 1km，城市级足够；3 位会把 35.6893 / 35.6895 判成分歧
            return round(float(v), 2)
        except (TypeError, ValueError):
            return None
    if field == "postal":
        return "".join(str(v).upper().split())
    if field in ("isp", "org", "asnName", "city", "region"):
        return " ".join(str(v).lower().split())
    return str(v).strip()


# ─────────────────── 字段策略：权威直显 vs 多源并列 ───────────────────
#
# 判断依据：这个字段是「客观事实」还是「推算/各库口径不同的估计」？
#
#   authority  → 事实。只有一个源说真话，其余源仅作兜底（权威挂了才用）。
#                分歧不展开，只记 divergentCount 供审计。
#   consensus  → 推算。各库算法/数据源不同，不一致是常态，必须多值并列。

FIELD_POLICY = {
    # ── 权威直显 ──
    "asn":               {"mode": "authority",
                          "chain": ["ripestat", "ip-api", "ipapi.is", "proxycheck",
                                    "ip2location", "ipwho.is", "ipinfo", "ipok"]},
    "asnName":           {"mode": "authority",
                          "chain": ["ripestat", "ip-api", "ipapi.is", "ip2location",
                                    "ipwho.is", "ipok"]},
    "registeredCountry": {"mode": "authority", "chain": ["rdap"]},
    "registeredName":    {"mode": "authority", "chain": ["rdap"]},
    "rir":               {"mode": "authority", "chain": ["rdap", "ipapi.is"]},
    "registrantCountryRaw": {"mode": "authority", "chain": ["rdap"]},
    "asnCountry":        {"mode": "authority", "chain": ["ipapi.is"]},
    "reverse":           {"mode": "authority",
                          "chain": ["ip-api", "ipinfo", "ipapi.is", "proxycheck", "ipok"]},

    # ── 多源并列（推算类，各库本来就不一致）──
    "country":     {"mode": "consensus"},
    "countryCode": {"mode": "consensus"},   # 定位国，geo_mismatch 用
    "region":      {"mode": "consensus"},   # 粒度差异大：国家/省/市
    "city":        {"mode": "consensus"},
    "postal":      {"mode": "consensus"},
    "timezone":    {"mode": "consensus"},   # 由经纬度推算
    "lat":         {"mode": "consensus"},
    "lon":         {"mode": "consensus"},
    # isp/org 是真争议：有的库给品牌名，有的给 AS 名或登记主体
    "isp":         {"mode": "consensus"},
    "ispName":     {"mode": "consensus"},
    "org":         {"mode": "consensus"},
}

DEFAULT_POLICY = {"mode": "consensus"}


def policy_of(field):
    return FIELD_POLICY.get(field, DEFAULT_POLICY)


# 文本类字段：比较时忽略大小写/标点差异；homogeneity 提示只对这类有意义
TEXT_FIELDS = ("isp", "org", "asnName", "city", "region", "country")


def _related(a, b):
    """两个文本值是否「可能指同一实体」—— 仅用于给用户一个提示，
    绝不用于合并源列表。判断不可靠，所以只做 note，不改事实。"""
    if not a or not b:
        return False
    a, b = str(a), str(b)
    if a == b:
        return True
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    if len(shorter) >= 4 and shorter in longer:
        return True
    sa = re.sub(r"[^a-z0-9 ]", "", a).strip()
    sb = re.sub(r"[^a-z0-9 ]", "", b).strip()
    if sa and sb and len(min(sa, sb, key=len)) >= 4:
        return sa in sb or sb in sa
    return False


def _homogeneity(keys):
    """所有值是否两两「疑似同一实体」。只作为提示，不改写任何事实。"""
    if len(keys) < 2:
        return True
    for i in range(len(keys)):
        for j in range(i + 1, len(keys)):
            if not _related(keys[i], keys[j]):
                return False
    return True


def _authority_source(field, results):
    """返回在该字段上有权威权的源名（可能多个，取 tier 最高者）。"""
    cands = [(TIER_RANK[_tier_of(n)], n)
             for n, r in results.items()
             if r.get("ok") and field in (r.get("authority") or [])]
    if not cands:
        return None
    cands.sort()
    return cands[0][1]


def build_authoritative(field, results, policy):
    """权威字段：按 chain 取第一个成功源的值直接显示。
    其余源只在「权威挂掉」时兜底，不并列展示 —— 但有分歧就记数，供审计。"""
    chain = policy.get("chain") or []
    picked, picked_src = None, None
    chain_status = []
    for name in chain:
        r = results.get(name) or {}
        ok = bool(r.get("ok"))
        v = (r.get("fields") or {}).get(field) if ok else None
        has = v not in (None, "")
        chain_status.append({"source": name, "ok": ok, "hasValue": has})
        if picked is None and has:
            picked, picked_src = v, name

    if picked is None:
        return {"value": None, "mode": "authority", "status": "absent",
                "values": [], "sources": [],
                "note": "所有源均无该字段值（非失败，是源本身不提供）",
                "chain": chain_status}

    # 探测分歧：只计数，不展开
    key0 = _norm_value(field, picked)
    divergent = []
    for name, r in results.items():
        if name == picked_src or not r.get("ok"):
            continue
        v = (r.get("fields") or {}).get(field)
        if v in (None, ""):
            continue
        if _norm_value(field, v) != key0:
            divergent.append(name)

    primary = chain[0] if chain else picked_src
    fallback_used = picked_src != primary
    note = None
    if fallback_used:
        note = "权威源 %s 不可用，已回退到 %s" % (primary, picked_src)
    if divergent:
        note = (note + "；" if note else "") + \
            ("另有 %d 个源写法/数值不同（已忽略，非事实分歧）" % len(divergent)
             if field in ("asnName", "reverse") else
             "另有 %d 个源给出不同值" % len(divergent))

    return {
        "value": picked,
        "mode": "authority",
        "status": "authority",
        "sources": [picked_src],
        "primary": primary,
        "fallbackUsed": fallback_used,
        "divergentCount": len(divergent),
        "divergentSources": sorted(divergent),
        "note": note,
        "chain": chain_status,
    }


def build_field(field, results, authority=None):
    """按字段策略分发：权威字段直显，争议字段多值并列。"""
    policy = policy_of(field)
    if policy["mode"] == "authority":
        return build_authoritative(field, results, policy)
    return build_consensus(field, results, authority)


def build_consensus(field, results, authority=None):
    """争议字段：多值并列 + 逐值标源。无法确定就全部保留。"""
    votes = defaultdict(list)      # 归一化值 -> [源名]
    raws = {}                      # 归一化值 -> 原始值（对外返回原始）
    for name, r in results.items():
        if not r.get("ok"):
            continue
        v = (r.get("fields") or {}).get(field)
        if v is None or v == "":
            continue
        k = _norm_value(field, v)
        if k is None:
            continue
        votes[k].append(name)
        raws.setdefault(k, v)

    if not votes:
        return {"value": None, "mode": "consensus", "status": "absent",
                "values": [], "sources": [], "note": "无源提供该字段"}

    def rank(item):
        k, srcs = item
        best_tier = min(TIER_RANK[_tier_of(s)] for s in srcs)
        best_w = max(_weight_of(s) for s in srcs)
        return (-len(srcs), best_tier, -best_w)

    ordered = sorted(votes.items(), key=rank)

    values = []
    for k, srcs in ordered:
        srcs_sorted = sorted(srcs, key=lambda s: (TIER_RANK[_tier_of(s)], -_weight_of(s)))
        values.append({
            "value": raws[k],
            "sources": srcs_sorted,
            "tiers": sorted({_tier_of(s) for s in srcs}),
            "weightSum": round(sum(_weight_of(s) for s in srcs), 2),
        })

    top_k, top_srcs = ordered[0]
    total_votes = sum(len(s) for _, s in ordered)
    top_share = len(top_srcs) / total_votes

    if authority:
        auth_r = results.get(authority) or {}
        av = (auth_r.get("fields") or {}).get(field)
        if av is not None:
            ak = _norm_value(field, av)
            others = [x for x in ordered if x[0] != ak]
            if others:
                return {
                    "value": raws.get(ak, av),
                    "mode": "consensus",
                    "status": "conflict",
                    "values": values,
                    "sources": [authority],
                    "authorityOverride": True,
                    "note": ("权威源 %s 在该字段上一票定音（%s），但 %d 个其它源给出不同值 "
                             "—— 见 values，请结合场景判断。"
                             % (authority, av, len(others))),
                }
            return {"value": raws.get(ak, av), "mode": "consensus", "status": "agreed",
                    "values": values, "sources": [authority],
                    "note": "权威源与其它源一致"}

    if len(ordered) == 1:
        status = "agreed" if len(top_srcs) >= 2 else "single"
        note = ("%d 个源完全一致" % len(top_srcs) if len(top_srcs) >= 2
                else "仅 1 个源表态，无交叉验证")
        return {"value": raws[top_k], "mode": "consensus", "status": status,
                "values": values, "sources": top_srcs, "note": note}

    if top_share > 0.5:
        homog = _homogeneity([str(k) for k, _ in ordered]) if field in TEXT_FIELDS else False
        note = "多数票 %d/%d" % (len(top_srcs), total_votes)
        if homog:
            note += "；其余写法疑似同一实体的不同粒度/缩写，但已原样保留在 values 供核对"
        else:
            note += "；少数派 %s 已保留" % [v["value"] for v in values[1:]]
        return {
            "value": raws[top_k], "mode": "consensus", "status": "majority",
            "values": values, "sources": top_srcs, "note": note,
        }

    return {
        "value": None, "mode": "consensus", "status": "conflict",
        "values": values, "sources": [],
        "note": ("无法确定：最大票仅 %d/%d，未过半。全部值已保留在 values，"
                 "请按业务场景自行判断（例如注册场景更信定位国而非登记国）。"
                 % (len(top_srcs), total_votes)),
    }


def build_isp_name(isp_field):
    """从 isp 候选中过滤掉 AS/网络名写法，提取运营商品牌名，保持统一字段契约。"""
    candidates = []
    for v in (isp_field or {}).get("values") or []:
        raw = str(v["value"]).strip()
        up = raw.upper()
        if up.startswith("AS") and up[2:3].isdigit():
            continue
        if up in ("HINET", "CHINANET", "CLOUDFLARENET"):
            continue
        candidates.append(v)

    if not candidates:
        return {
            "value": None, "mode": "consensus", "status": "absent",
            "values": [], "sources": [],
            "note": "所有源给出的 isp 都是 AS/网络名写法，无品牌名",
        }

    top = candidates[0]
    total = sum(len(c["sources"]) for c in candidates)
    top_count = len(top["sources"])
    if len(candidates) == 1:
        status = "agreed" if top_count >= 2 else "single"
    elif top_count / total > 0.5:
        status = "majority"
    else:
        status = "conflict"

    return {
        "value": top["value"] if status != "conflict" else None,
        "mode": "consensus",
        "status": status,
        "values": candidates,
        "sources": top["sources"] if status != "conflict" else [],
        "note": "运营商品牌候选（已排除 AS 名/网络名写法）",
    }


def build_risk_flag(flag, results):
    """风险标记裁决：阳性凑票，阴性不算清白。

    与普通字段的区别：这里「false」是明确断言，「没提」是未观测。
    两者必须分开 —— 否则会把「没查」误读成「干净」。
    """
    positives, negatives, silent = [], [], []
    for name, r in results.items():
        if not r.get("ok"):
            continue
        v = (r.get("sec") or {}).get(flag)
        if v is None:
            silent.append(name)
            continue
        if v is True:
            positives.append(name)
        else:
            negatives.append(name)

    auth = _authority_source(flag, results)
    auth_r = results.get(auth) or {}
    auth_val = (auth_r.get("sec") or {}).get(flag) if auth else None

    pos_detail = [{"source": s, "tier": _tier_of(s), "weight": _weight_of(s),
                   "specialist": s in SPECIALIST.get(flag, [])} for s in
                  sorted(positives, key=lambda x: (TIER_RANK[_tier_of(x)], -_weight_of(x)))]
    spec_pos = [p for p in pos_detail if p["specialist"]]
    wsum = round(sum(p["weight"] for p in pos_detail), 2)

    if auth_val is True:
        state, conf = "confirmed", "authority"
        note = "权威源 %s 命中，判定成立" % auth
    elif auth_val is False:
        state, conf = "negative", "authority"
        note = "权威源 %s 明确否定" % auth
    elif not positives:
        state, conf = "no_signal", "none"
        note = ("所有表态源均为否 —— 但这只代表「无已知记录」，不等于清白。"
                if negatives else "无源就此项表态")
    elif len(spec_pos) >= 2 or wsum >= 1.6:
        state, conf = "confirmed", "multi"
        note = "≥2 个专源或多源权重足够，判定成立"
    elif len(spec_pos) == 1:
        state, conf = "likely", "single"
        note = "仅 1 个专源报警，倾向成立"
    else:
        state, conf = "suspect", "weak"
        note = "仅非专源报警，证据不足，需人工复核"

    return {
        "state": state,
        "confidence": conf,
        "value": {"confirmed": True, "likely": True, "suspect": None,
                  "no_signal": None, "negative": False}[state],
        "positives": pos_detail,
        "negatives": sorted(negatives, key=lambda s: TIER_RANK[_tier_of(s)]),
        "silent": sorted(silent),
        "weightSum": wsum,
        "note": note,
        "coverage": ("none" if not positives and not negatives
                     else "partial" if len(positives) + len(negatives) < 2
                     else "ok"),
    }


def merge_ip_type(results):
    """ipType：归一化后投票，机房保守优先。"""
    raw_votes, norm_votes = defaultdict(list), defaultdict(list)
    for name, r in results.items():
        if not r.get("ok"):
            continue
        v = (r.get("fields") or {}).get("ipTypeRaw")
        if not v:
            continue
        raw_votes[v].append(name)
        n = norm_type(v)
        if n:
            norm_votes[n].append(name)

    if not norm_votes:
        return {"value": None, "status": "absent", "values": [], "sources": [],
                "note": "无源提供 IP 类型", "rawValues": {}}

    ordered = sorted(norm_votes.items(), key=lambda kv: -len(kv[1]))
    values = [{"value": k, "sources": sorted(v, key=lambda s: TIER_RANK[_tier_of(s)]),
               "weightSum": round(sum(_weight_of(s) for s in v), 2)}
              for k, v in ordered]

    dc_confirmers = [s for s in norm_votes.get("hosting", [])
                     if s in SPECIALIST.get("datacenter", [])]
    if dc_confirmers:
        return {"value": "hosting", "status": "majority" if len(ordered) > 1 else "agreed" if len(norm_votes["hosting"]) >= 2 else "single",
                "values": values, "sources": norm_votes["hosting"],
                "rawValues": {k: v for k, v in raw_votes.items()},
                "note": ("机房保守优先：%s 判定 hosting%s" %
                         (",".join(dc_confirmers),
                          "；其它源见 values" if len(ordered) > 1 else ""))}

    top_k, top_srcs = ordered[0]
    status = ("agreed" if len(ordered) == 1 and len(top_srcs) >= 2
              else "single" if len(top_srcs) < 2
              else "majority" if len(top_srcs) > sum(len(v) for _, v in ordered) / 2
              else "conflict")
    return {"value": top_k if status != "conflict" else None, "status": status,
            "values": values, "sources": top_srcs,
            "rawValues": {k: v for k, v in raw_votes.items()},
            "note": "各源原始枚举见 rawValues（已归一化为 6 类）"}


_NON_COUNTRY_CODES = frozenset({"EU", "AP", "ZZ", "XX", "A1", "A2", "O1"})

ARIN_COUNTRIES = frozenset({
    "US", "CA", "PR", "VI", "GU", "AS", "MP", "UM", "BM", "BS", "BB", "JM",
    "KY", "VG", "TC", "AG", "AI", "DM", "GD", "KN", "LC", "MF", "PM", "VC",
    "BQ", "CW", "SX", "GP", "MQ", "BL",
})

RIR_COUNTRIES = {
    "ARIN": ARIN_COUNTRIES,
    "RIPE": frozenset({
        "AL", "AD", "AM", "AT", "AZ", "BA", "BE", "BG", "BH", "BY", "CH", "CY",
        "CZ", "DE", "DK", "EE", "ES", "FI", "FO", "FR", "GB", "GE", "GG", "GI",
        "GL", "GR", "HR", "HU", "IE", "IL", "IM", "IQ", "IR", "IS", "IT", "JE",
        "JO", "KG", "KW", "KZ", "LB", "LI", "LT", "LU", "LV", "MC", "MD", "ME",
        "MK", "MT", "NL", "NO", "OM", "PL", "PS", "PT", "QA", "RO", "RS", "RU",
        "SA", "SE", "SI", "SJ", "SK", "SM", "SY", "TJ", "TM", "TR", "UA", "UZ",
        "VA", "XK", "YE", "AE",
    }),
    "APNIC": frozenset({
        "AF", "AS", "AU", "BD", "BN", "BT", "CC", "CK", "CN", "CX", "FJ", "FM",
        "GU", "HK", "ID", "IN", "IO", "JP", "KH", "KI", "KP", "KR", "LA", "LK",
        "MH", "MM", "MN", "MO", "MP", "MV", "MY", "NC", "NF", "NP", "NR", "NU",
        "NZ", "PF", "PG", "PH", "PK", "PW", "SB", "SG", "TH", "TK", "TL", "TO",
        "TV", "TW", "VN", "VU", "WF", "WS",
    }),
    "LACNIC": frozenset({
        "AR", "AW", "BO", "BQ", "BR", "BZ", "CL", "CO", "CR", "CU", "CW", "DO",
        "EC", "FK", "GF", "GT", "GY", "HN", "HT", "MX", "NI", "PA", "PE", "PY",
        "SR", "SV", "SX", "TT", "UY", "VE",
    }),
    "AFRINIC": frozenset({
        "AO", "BF", "BI", "BJ", "BW", "CD", "CF", "CG", "CI", "CM", "CV", "DJ",
        "DZ", "EG", "EH", "ER", "ET", "GA", "GH", "GM", "GN", "GQ", "GW", "KE",
        "KM", "LR", "LS", "LY", "MA", "MG", "ML", "MR", "MU", "MW", "MZ", "NA",
        "NE", "NG", "RE", "RW", "SC", "SD", "SH", "SL", "SN", "SO", "SS", "ST",
        "SZ", "TD", "TG", "TN", "TZ", "UG", "YT", "ZA", "ZM", "ZW",
    }),
}

NIR_TO_RIR_COUNTRY = {
    "JPNIC": ("APNIC", "JP"),
    "KRNIC": ("APNIC", "KR"),
    "TWNIC": ("APNIC", "TW"),
    "CNNIC": ("APNIC", "CN"),
    "IDNIC": ("APNIC", "ID"),
    "VNNIC": ("APNIC", "VN"),
    "IRINN": ("APNIC", "IN"),
    "NIC.BR": ("LACNIC", "BR"),
    "NIC.MX": ("LACNIC", "MX"),
}

_REGISTRANT_LOCATION_HINTS = (
    ("united states", "US"),
    ("united kingdom", "GB"),
    ("hong kong", "HK"),
    ("south africa", "ZA"),
    ("singapore", "SG"),
    ("netherlands", "NL"),
    ("australia", "AU"),
    ("germany", "DE"),
    ("france", "FR"),
    ("canada", "CA"),
    ("london", "GB"),
    ("japan", "JP"),
    ("korea", "KR"),
    ("taiwan", "TW"),
)


def _clean_iso2(val):
    if not val:
        return None
    s = str(val).strip().upper()
    if len(s) == 2 and s.isascii() and s.isalpha() and s not in _NON_COUNTRY_CODES:
        return s
    return None


def _parse_registrant_country(raw):
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None
    direct = _clean_iso2(country_to_code(text))
    if direct:
        return direct
    for part in reversed([seg.strip() for seg in re.split(r"[,;\n]+", text) if seg.strip()]):
        cand = _clean_iso2(country_to_code(part))
        if cand:
            return cand
        stripped = re.sub(r"\b\d[\d\-]*\b", "", part).strip()
        if stripped:
            cand2 = _clean_iso2(country_to_code(stripped))
            if cand2:
                return cand2
    lowered = text.lower()
    for kw, cc in _REGISTRANT_LOCATION_HINTS:
        if re.search(r"(?<![a-z])" + re.escape(kw) + r"(?![a-z])", lowered):
            return cc
    return None


def resolve_native_broadcast(fields, results=None, ippure=None):
    """判定原生 vs 广播 IP，返回 `(is_broadcast, reg_cc, loc_cc)`。"""
    fields = fields or {}
    results = results or {}

    def _fv(key: str):
        entry = fields.get(key)
        if isinstance(entry, dict):
            return entry.get("value")
        return entry

    loc_cc = _clean_iso2(_fv("countryCode")) or _clean_iso2(country_to_code(_fv("country")))
    reg_cc = _clean_iso2(_fv("registeredCountry"))

    rdap_fields = (results.get("rdap") or {}).get("fields") or {}
    ipapi_extra = (results.get("ipapi.is") or {}).get("extra") or {}
    rdap_rir_raw = str(rdap_fields.get("rir") or "").strip().upper() or None
    ipapi_rir_raw = str(ipapi_extra.get("rir") or "").strip().upper() or None
    field_rir_raw = str(_fv("rir") or "").strip().upper() or None

    nir_cc = None
    mapped_rir = None
    for cand_rir in (ipapi_rir_raw, field_rir_raw, rdap_rir_raw):
        if cand_rir in NIR_TO_RIR_COUNTRY:
            parent_rir, n_cc = NIR_TO_RIR_COUNTRY[cand_rir]
            mapped_rir = mapped_rir or parent_rir
            nir_cc = nir_cc or n_cc

    rir = rdap_rir_raw if rdap_rir_raw in RIR_COUNTRIES else None
    if not rir:
        for cand_rir in (field_rir_raw, ipapi_rir_raw, mapped_rir):
            if cand_rir in RIR_COUNTRIES:
                rir = cand_rir
                break
    if not rir and mapped_rir in RIR_COUNTRIES:
        rir = mapped_rir

    asn_cc = _clean_iso2(_fv("asnCountry") or ipapi_extra.get("asnCountry"))
    reg_adr_cc = _parse_registrant_country(_fv("registrantCountryRaw") or rdap_fields.get("registrantCountryRaw"))

    ipok_ex = ((results.get("ipok") or {}).get("extra") or {}) if (results.get("ipok") or {}).get("ok") else {}
    ipok_native = str(ipok_ex.get("nativeType") or "").strip().lower()
    ippure_bc = (
        ippure.get("isBroadcast")
        if ippure and ippure.get("ok") and isinstance(ippure.get("isBroadcast"), bool)
        else None
    )

    mismatch_origin = None
    for cand in (reg_cc, nir_cc, reg_adr_cc, asn_cc):
        if cand and (not loc_cc or cand != loc_cc):
            mismatch_origin = cand
            break
    if not mismatch_origin:
        mismatch_origin = "US" if rir == "ARIN" else rir

    if rir in RIR_COUNTRIES and loc_cc and loc_cc not in RIR_COUNTRIES[rir]:
        return True, (mismatch_origin or rir), loc_cc
    if nir_cc and loc_cc and nir_cc != loc_cc:
        return True, nir_cc, loc_cc
    if reg_cc and loc_cc and reg_cc != loc_cc:
        return True, reg_cc, loc_cc
    if asn_cc and loc_cc and asn_cc != loc_cc:
        return True, asn_cc, loc_cc
    if reg_adr_cc and loc_cc and reg_adr_cc != loc_cc:
        return True, reg_adr_cc, loc_cc
    if ippure_bc is True or ipok_native == "broadcast":
        return True, (mismatch_origin or reg_cc or reg_adr_cc or asn_cc), loc_cc

    eff_reg = reg_cc or nir_cc or asn_cc or reg_adr_cc
    if ippure_bc is False or ipok_native == "native":
        return False, (eff_reg or loc_cc), loc_cc
    if loc_cc and any(cand == loc_cc for cand in (reg_cc, nir_cc, asn_cc, reg_adr_cc)):
        return False, (eff_reg or loc_cc), loc_cc

    return None, eff_reg, loc_cc


def detect_signals(fields, risks, results=None):
    """跨字段派生信号 —— 这些往往比任何单一分数更有判断价值。"""
    out = []

    reg = fields.get("registeredCountry") or {}
    loc = fields.get("countryCode") or {}
    is_broadcast, eff_reg_cc, eff_loc_cc = resolve_native_broadcast(fields, results)
    if is_broadcast is True and eff_loc_cc:
        out.append({
            "key": "geo_mismatch",
            "severity": "warn",
            "detail": ("网段登记在 %s，但定位在 %s。常见于把网段广播到别国，"
                       "平台通常会以定位国为准，但这是需要留意的信号。"
                       % (eff_reg_cc or "RIR", eff_loc_cc)),
            "sources": sorted(set(reg.get("sources", []) + loc.get("sources", []))),
        })

    if risks["datacenter"]["state"] in ("confirmed", "likely"):
        extra = [f for f in ("proxy", "vpn", "residentialProxy", "relay")
                 if risks[f]["state"] in ("confirmed", "likely")]
        if extra:
            out.append({
                "key": "dc_plus_anonymizer",
                "severity": "high",
                "detail": ("机房出口且同时命中 %s —— 这类组合在多数平台风险最高"
                           % ", ".join(extra)),
                "sources": sorted({p["source"] for f in extra for p in risks[f]["positives"]}),
            })

    if risks["residentialProxy"]["coverage"] == "none":
        out.append({
            "key": "residential_proxy_uncovered",
            "severity": "info",
            "detail": ("没有任何已配置的源能判断住宅代理隧道（需 ipregistry key，"
                       "或付费的 Spur/Halios）。该项「无信号」不代表干净。"),
            "sources": [],
        })

    KEY_FIELDS = ("country", "countryCode", "isp", "city")
    key_conf = [k for k in KEY_FIELDS
                if (fields.get(k) or {}).get("status") == "conflict"]
    if len(key_conf) >= 2:
        out.append({
            "key": "low_consensus",
            "severity": "warn",
            "detail": ("争议字段 %s 无法取得共识，整体结论可靠性下降"
                       % ", ".join(key_conf)),
            "sources": [],
        })
    return out


def compute_verdict(risks, signals, sources_meta, results=None, *, fields=None, radar=None):
    """基于多源风险投票、第三方评分与上下文流量校准 0..100 连续风险分。"""
    raw_score, reasons = 0.0, []

    def hit(flag):
        return risks[flag]["state"] in ("confirmed", "likely")

    def vote_ratio(flag):
        entry = risks.get(flag) or {}
        pos = len(entry.get("positives") or [])
        neg = len(entry.get("negatives") or [])
        return pos / max(1, pos + neg)

    if hit("tor"):
        raw_score = max(raw_score, 95.0)
        reasons.append("Tor 出口（权威列表命中）")
    if hit("residentialProxy"):
        raw_score += 52.0
        reasons.append("疑似住宅代理隧道")
    if hit("datacenter"):
        raw_score += 24.0
        reasons.append("机房/数据中心出口")
    if hit("proxy"):
        raw_score += 16.0 + round(18.0 * vote_ratio("proxy"))
        reasons.append("代理标记成立")
    elif risks["proxy"]["state"] == "suspect":
        raw_score += 10.0
        reasons.append("单源报代理（未确认）")
    if hit("vpn"):
        raw_score += 10.0 if hit("proxy") else (16.0 + round(14.0 * vote_ratio("vpn")))
        reasons.append("VPN 标记成立")
    if hit("abuser"):
        raw_score += 26.0
        reasons.append("存在滥用记录")
    if hit("relay"):
        raw_score += 18.0
        reasons.append("匿名中继/Apple Private Relay")

    if results:
        ipok_ex = ((results.get("ipok") or {}).get("extra") or {}) if (results.get("ipok") or {}).get("ok") else {}
        ipok_risk = ipok_ex.get("risk")
        if isinstance(ipok_risk, (int, float)):
            raw_score += max(-6.0, min(18.0, round((ipok_risk - 25.0) * 0.25)))

        pc_ex = ((results.get("proxycheck") or {}).get("extra") or {}) if (results.get("proxycheck") or {}).get("ok") else {}
        pc_risk = pc_ex.get("risk")
        if isinstance(pc_risk, (int, float)):
            raw_score += max(-5.0, min(12.0, round((pc_risk - 30.0) * 0.16)))
            if pc_risk >= 75:
                reasons.append("ProxyCheck 风险分偏高 (%s)" % pc_risk)

        ab_ex = ((results.get("abuseipdb") or {}).get("extra") or {}) if (results.get("abuseipdb") or {}).get("ok") else {}
        ab_conf = ab_ex.get("confidenceScore")
        if isinstance(ab_conf, (int, float)) and ab_conf > 0:
            raw_score += min(22.0, round(ab_conf * 0.22))

        scam_ex = ((results.get("scamalytics") or {}).get("extra") or {}) if (results.get("scamalytics") or {}).get("ok") else {}
        scam_score = scam_ex.get("score")
        if isinstance(scam_score, (int, float)) and scam_score >= 40:
            raw_score += min(14.0, round((scam_score - 30.0) * 0.20))
            if scam_score >= 75:
                reasons.append("Scamalytics 欺诈分偏高 (%s)" % scam_score)

        seg = ipok_ex.get("segment") or {}
        flagged = seg.get("flagged")
        total = seg.get("total")
        if isinstance(flagged, (int, float)) and isinstance(total, (int, float)) and flagged > 0 and total > 0:
            raw_score += min(14.0, max(3.0, round((flagged / total) * 45.0)))

    is_broadcast, _, _ = resolve_native_broadcast(fields, results)
    if is_broadcast is True:
        raw_score += 5.0

    if radar and radar.get("ok"):
        bot_pct = radar.get("botPercent")
        human_pct = radar.get("humanPercent")
        if isinstance(bot_pct, (int, float)):
            if bot_pct >= 80:
                raw_score += 5.0
            elif bot_pct >= 55:
                raw_score += 2.0
        if isinstance(human_pct, (int, float)) and human_pct >= 75:
            raw_score -= 5.0

    score = max(0, min(100, int(round(raw_score))))
    if hit("tor"):
        score = max(score, 95)

    band = (
        "critical" if score >= 85
        else "high" if score >= 60
        else "medium" if score >= 35
        else "low" if score > 0
        else "clean"
    )

    ok_sources = [n for n, m in sources_meta.items() if m["status"] == "ok"]
    if band == "clean":
        any_pos = any(risks[f]["positives"] for f in RISK_FLAGS)
        if not any_pos and len(ok_sources) < 3:
            band = "unknown"
            reasons.append("有效源仅 %d 个，不足以给出结论" % len(ok_sources))

    return {
        "riskBand": band,
        "score": score,
        "reasons": reasons,
        "okSourceCount": len(ok_sources),
        "caveat": ("clean/low 只表示「本次各源均无已知不良记录」，"
                   "不代表目标平台会放行。注册环节请以目标平台实测为准。"
                   if band in ("clean", "low") else None),
    }


def build_insights(results, fields, verdict, *, radar=None, ippure=None):
    """汇总扩展风控情报：各源风控分、纯净度、共享人数、C段连坐、适用场景、ASN 人机比。"""
    ipok_ex = ((results.get("ipok") or {}).get("extra") or {}) if (results.get("ipok") or {}).get("ok") else {}
    pc_ex = ((results.get("proxycheck") or {}).get("extra") or {}) if (results.get("proxycheck") or {}).get("ok") else {}
    scam_ex = ((results.get("scamalytics") or {}).get("extra") or {}) if (results.get("scamalytics") or {}).get("ok") else {}
    ab_ex = ((results.get("abuseipdb") or {}).get("extra") or {}) if (results.get("abuseipdb") or {}).get("ok") else {}

    pb = ipok_ex.get("purityBand") or {}
    su = ipok_ex.get("sharedUsers") or {}

    is_broadcast, reg_cc, loc_cc = resolve_native_broadcast(fields, results, ippure=ippure)

    return {
        "riskScores": {
            "unified": verdict.get("score"),
            "ipok": {
                "score": ipok_ex.get("risk"),
                "band": pb.get("label"),
                "bandEn": pb.get("labelEn"),
                "tone": pb.get("tone"),
                "upstream": ipok_ex.get("upstream"),
            } if ipok_ex else None,
            "proxycheck": {
                "score": pc_ex.get("risk"),
                "proxy": pc_ex.get("proxy"),
                "type": pc_ex.get("type"),
            } if pc_ex else None,
            "scamalytics": {
                "score": scam_ex.get("score"),
                "risk": scam_ex.get("risk"),
            } if scam_ex else None,
            "abuseipdb": {
                "confidenceScore": ab_ex.get("confidenceScore"),
                "totalReports": ab_ex.get("totalReports"),
            } if ab_ex else None,
            "ippure": {
                "fraudScore": ippure.get("fraudScore"),
                "isResidential": ippure.get("isResidential"),
                "isBroadcast": ippure.get("isBroadcast"),
            } if ippure and ippure.get("ok") else None,
        },
        "purity": {
            "band": pb.get("label"),
            "bandEn": pb.get("labelEn"),
            "tone": pb.get("tone"),
            "sharedUsers": su.get("range"),
            "sharedUsersQuality": su.get("quality"),
            "cBlock": ipok_ex.get("segment"),
            "blocklist": ipok_ex.get("blocklist"),
            "registeredCountry": reg_cc,
            "locatedCountry": str(loc_cc).upper() if loc_cc else None,
            "isBroadcast": is_broadcast,
        },
        "asnTraffic": {
            "asn": radar.get("asn"),
            "dateRange": radar.get("dateRange"),
            "humanPercent": radar.get("humanPercent"),
            "botPercent": radar.get("botPercent"),
        } if radar and radar.get("ok") else None,
        "scenarios": ipok_ex.get("scenarios") or [],
        "services": ipok_ex.get("services") or [],
        "media": ipok_ex.get("media") or [],
    }
