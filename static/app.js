let nodes = [];
let ports = {};
let statusSnapshot = {};
let testingTags = new Set();
let validationDetails = {};
let autoSelectAliveForAssign = true;
let assignFilterTags = null;
let validatingPorts = new Set();
let nodeSearchQuery = "";
let nodeStatusFilter = "all";
let nodeSortMode = "quality";
let _nodeTableFingerprint = "";
let singBoxInfoLoaded = false;
let localProxyCheckResults = {};
let localProxyCheckingPorts = new Set();
let activeNodeTestJobId = null;
let nodeTestProgress = null;
let nodeTestRevision = 0;
let activeBatchIpReconJobId = null;
let activePortValidationJobId = null;
let activeLocalProxyCheckJobId = null;
let pools = [];
let trafficRange = localStorage.getItem("proxyPoolManager.trafficRange") || "24h";
let trafficEntityType = "port";
let _trafficEntityUserPicked = false;
let trafficSearchQuery = "";
let poolEditorMembers = new Map();
let poolMemberSearchQuery = "";
let poolMemberGroupFilter = "";
let _poolSubmitting = false;
let _poolPortCheckSeq = 0;
let _groupEditorState = null;
let _addToGroupTags = [];
let nodeGroups = [];
let subscriptionSources = [];
let nodePageItems = [];
let nodePagination = { page: 1, page_size: 50, total: 0, total_pages: 1 };
let activeNodeGroupId = "";
let nodeWorkspaceView = "nodes";
let selectedNodePageTags = new Set();
let trafficDisplayLimit = 10;
let trafficEntities = [];
let _trafficReqSeq = 0;
const ACTIVE_TAB_KEY = "proxyPoolManager.activeTab";
const THEME_KEY = "proxyPoolManager.theme";
const NODE_LAYOUT_KEY = "proxyPoolManager.nodeLayout";
let nodeLayoutMode = localStorage.getItem(NODE_LAYOUT_KEY) === "table" ? "table" : "grid";
const dirtyTabs = new Set(["monitor", "test", "assign", "dashboard"]);
let _bootstrapped = false;
let authState = { enabled: false, authenticated: true };
const PORT_CHECK_CACHE_TTL_MS = 2000;
let portAvailabilityCache = {};
const ASSIGN_VIEW_KEY = "proxyPoolManager.assignView";
let relayTlsProfiles = [];
let relayListeners = [];
let relayRoutes = [];
let relayCheckResults = {};
const _portCheckSeqByTag = new Map();

function clearPortAvailabilityCache() {
  portAvailabilityCache = {};
}

const DEFAULT_VALIDATION_URLS = [
  "https://www.google.com/generate_204",
  "https://www.gstatic.com/generate_204",
  "http://cp.cloudflare.com/generate_204",
  "https://www.cloudflare.com/cdn-cgi/trace"
];
const EXIT_IP_CHECK_URL = "https://ipv4.webshare.io/";

async function request(path, options = {}) {
  const response = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options
  });
  const data = await response.json().catch(() => ({}));
  if (response.status === 401) {
    showAuthGate(data.detail || "需要登录");
    throw new Error(data.detail || "需要登录");
  }
  if (!response.ok) throw new Error(data.detail || JSON.stringify(data));
  return data;
}

// Job polling helpers: a transient network hiccup must not abort progress
// tracking of a running job. fetch rejects with TypeError on network errors,
// while HTTP errors surface as plain Error and should fail fast.
async function requestJobWithRetry(path, maxAttempts = 6) {
  for (let attempt = 1; ; attempt += 1) {
    try {
      return await request(path);
    } catch (error) {
      if (!(error instanceof TypeError) || attempt >= maxAttempts) throw error;
      await new Promise((resolve) => setTimeout(resolve, Math.min(1000 * attempt, 5000)));
    }
  }
}

function pollDelay(ms) {
  // Hidden tabs poll slower to save server round-trips.
  return new Promise((resolve) => setTimeout(resolve, document.hidden ? Math.max(ms * 4, 3000) : ms));
}

let _noticeTimer = null;
let _lastModalTrigger = null;
let _activeConfirmResolver = null;
const _PREFERS_REDUCED_MOTION = () => Boolean(window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches);

function syncIndicatorIn(container, activeSelector, indicatorSelector) {
  if (!container) return;
  const indicator = container.querySelector(indicatorSelector);
  const active = container.querySelector(activeSelector);
  if (!indicator || !active) {
    if (indicator) indicator.style.opacity = "0";
    return;
  }
  const x = active.offsetLeft;
  const w = active.offsetWidth;
  const firstSync = !indicator.dataset.synced
    || indicator.style.opacity === "0"
    || parseFloat(indicator.style.width || "0") === 0;
  if (firstSync && w > 0) {
    indicator.style.transition = "none";
    indicator.style.width = `${w}px`;
    indicator.style.transform = `translateX(${x}px)`;
    indicator.style.opacity = "1";
    void indicator.offsetWidth;
    indicator.dataset.synced = "1";
    indicator.style.transition = "";
    return;
  }
  indicator.style.width = `${w}px`;
  indicator.style.transform = `translateX(${x}px)`;
  indicator.style.opacity = w > 0 ? "1" : "0";
}

let _indicatorRaf = 0;

function syncSlidingIndicators() {
  syncIndicatorIn(document.querySelector(".tabs"), ".tab.active", ".tab-indicator");
  syncIndicatorIn(document.querySelector(".assign-subtabs"), ".assign-subtab.active", ".seg-indicator");
  syncIndicatorIn(document.querySelector(".run-subtabs"), ".run-subtab.active", ".seg-indicator");
  syncIndicatorIn(document.querySelector(".node-view-tabs"), ".node-view-tab.active", ".seg-indicator");
  syncIndicatorIn(document.querySelector(".range-switch"), ".traffic-range.active", ".seg-indicator");
  syncIndicatorIn(document.querySelector(".entity-switch"), ".traffic-entity.active", ".seg-indicator");
}

function scheduleIndicatorSync() {
  if (_indicatorRaf) return;
  _indicatorRaf = requestAnimationFrame(() => {
    _indicatorRaf = 0;
    syncSlidingIndicators();
  });
}

window.addEventListener("resize", scheduleIndicatorSync);
if (typeof ResizeObserver === "function") {
  const _tabRo = new ResizeObserver(scheduleIndicatorSync);
  [".tabs", ".assign-subtabs", ".run-subtabs", ".node-view-tabs", ".range-switch", ".entity-switch"].forEach((sel) => {
    const el = document.querySelector(sel);
    if (el) _tabRo.observe(el);
  });
}

const THEME_OPTIONS = ["auto", "light", "paper", "dark", "terminal"];
const THEME_LABELS = {
  auto: "跟随系统",
  light: "Vitals 浅色",
  paper: "暖纸张 Paper",
  dark: "午夜 Midnight",
  terminal: "终端 Terminal"
};

function getThemePreference() {
  const raw = localStorage.getItem(THEME_KEY);
  return THEME_OPTIONS.includes(raw) ? raw : "auto";
}

function updateThemeButtonUi(mode) {
  const btn = $("themeToggleBtn");
  if (!btn) return;
  const label = `Vitals 主题色盘（当前：${THEME_LABELS[mode] || "跟随系统"}）`;
  const svg = `<svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
    <circle cx="4.75" cy="4.75" r="2.25" fill="#3987e5"/>
    <circle cx="11.25" cy="4.75" r="2.25" fill="#7c6ee6"/>
    <circle cx="4.75" cy="11.25" r="2.25" fill="#199e70"/>
    <circle cx="11.25" cy="11.25" r="2.25" fill="#c98500"/>
  </svg>`;
  btn.title = label;
  btn.setAttribute("aria-label", label);
  btn.innerHTML = svg;
  document.querySelectorAll("#themeSwatchMenu [data-theme-pick]").forEach((opt) => {
    opt.setAttribute("aria-checked", String(opt.dataset.themePick === mode));
  });
}

function applyThemePreference(mode, persist = true) {
  const normalized = THEME_OPTIONS.includes(mode) ? mode : "auto";
  if (normalized === "auto") {
    delete document.documentElement.dataset.theme;
    if (persist) localStorage.removeItem(THEME_KEY);
  } else {
    document.documentElement.dataset.theme = normalized;
    if (persist) localStorage.setItem(THEME_KEY, normalized);
  }
  updateThemeButtonUi(normalized);
}

function toggleThemeSwatchMenu(open) {
  const menu = $("themeSwatchMenu");
  const btn = $("themeToggleBtn");
  if (!menu || !btn) return;
  const show = typeof open === "boolean" ? open : menu.classList.contains("hidden");
  menu.classList.toggle("hidden", !show);
  btn.setAttribute("aria-expanded", String(show));
}

applyThemePreference(getThemePreference(), false);
$("themeToggleBtn")?.addEventListener("click", (event) => {
  event.stopPropagation();
  toggleThemeSwatchMenu();
});
$("themeSwatchMenu")?.addEventListener("click", (event) => {
  const pick = event.target.closest("[data-theme-pick]")?.dataset.themePick;
  if (!pick) return;
  applyThemePreference(pick, true);
  toggleThemeSwatchMenu(false);
  showNotice(`已切换为「${THEME_LABELS[pick] || pick}」主题`, "info");
});
document.addEventListener("pointerdown", (event) => {
  if (event.target instanceof Element && event.target.closest(".theme-picker")) return;
  toggleThemeSwatchMenu(false);
});

function animateNumber(el, targetVal, formatter) {
  if (!el) return;
  const next = Number(targetVal || 0);
  const prev = el.dataset.animValue !== undefined ? Number(el.dataset.animValue) : NaN;
  el.dataset.animValue = String(next);
  if (!Number.isFinite(prev) || prev === next || _PREFERS_REDUCED_MOTION()) {
    el.textContent = formatter(next);
    return;
  }
  const start = performance.now();
  const duration = 240;
  const seq = Number(el.dataset.animSeq || 0) + 1;
  el.dataset.animSeq = String(seq);
  const step = (now) => {
    if (Number(el.dataset.animSeq) !== seq) return;
    const t = Math.min(1, (now - start) / duration);
    const eased = 1 - Math.pow(1 - t, 3);
    el.textContent = formatter(prev + (next - prev) * eased);
    if (t < 1) requestAnimationFrame(step);
    else el.textContent = formatter(next);
  };
  requestAnimationFrame(step);
}

function showNotice(message, tone = "info") {
  const notice = $("notice");
  if (!notice) return;
  if (_noticeTimer) {
    clearTimeout(_noticeTimer);
    _noticeTimer = null;
  }
  if (!message) {
    notice.className = "notice hidden";
    notice.textContent = "";
    notice.removeAttribute("title");
    notice.removeAttribute("data-tone");
    return;
  }
  const visible = !notice.classList.contains("hidden");
  notice.className = `notice ${tone}${visible ? "" : " hidden"}`;
  notice.textContent = tone === "bad" ? compactCheckMessage(message) : message;
  notice.title = String(message || "");
  notice.dataset.tone = tone;
  if (!visible) requestAnimationFrame(() => notice.classList.remove("hidden"));
  const ms = tone === "bad" ? 6000 : 3500;
  _noticeTimer = setTimeout(() => {
    if (notice.textContent) {
      showNotice("");
    }
    _noticeTimer = null;
  }, ms);
}

function showAuthGate(message = "") {
  const gate = $("authGate");
  const error = $("authError");
  document.body.classList.add("auth-locked");
  document.body.classList.remove("auth-pending");
  if (gate) gate.classList.remove("hidden");
  if (error) error.textContent = message;
}

function hideAuthGate() {
  const gate = $("authGate");
  const error = $("authError");
  document.body.classList.remove("auth-pending", "auth-locked");
  if (gate) gate.classList.add("hidden");
  if (error) error.textContent = "";
}

async function loadAuthState() {
  const response = await fetch("/api/auth/status");
  authState = await response.json();
  if (authState.enabled && !authState.authenticated) {
    showAuthGate();
    return false;
  }
  hideAuthGate();
  return true;
}

async function loginWithAdminKey(key) {
  const result = await request("/api/auth/login", {
    method: "POST",
    body: JSON.stringify({ key })
  });
  authState = result;
  hideAuthGate();
  await refresh();
}

function nodeStatusBadge(node) {
  if (testingTags.has(node.tag)) return `<span class="badge testing">测速中</span>`;
  return statusBadge(node.latency);
}

function nodeHealthCellHtml(node) {
  return `<div>${nodeStatusBadge(node)}</div>${latencyBarHtml(node.latency)}`;
}

function nodeIpIntelChipsHtml(node) {
  const intel = node?.ip_intel;
  if (!intel) return "";
  const tag = escapeHtml(node.tag);
  const score = Number.isFinite(Number(intel.score)) ? Number(intel.score) : 0;
  const riskCls = score >= 60 ? "bad" : score >= 35 ? "warn" : "ok";
  const typeMap = {
    residential: { text: "家宽", cls: "ok" },
    mobile: { text: "移动", cls: "ok" },
    business: { text: "商宽", cls: "info" },
    hosting: { text: "机房", cls: "violet" },
    education: { text: "教育", cls: "info" },
    government: { text: "政府", cls: "info" },
  };
  const typeInfo = typeMap[String(intel.ip_type || "").toLowerCase()] || null;
  const chips = [
    `<span class="node-intel-chip ${riskCls}" data-ip-recon-node="${tag}" title="出口 ${escapeHtml(intel.ip || "")} 综合风控分 ${score}（点击查看详情）">风控 ${score}</span>`,
  ];
  if (typeInfo) {
    chips.push(`<span class="node-intel-chip ${typeInfo.cls}" data-ip-recon-node="${tag}">${typeInfo.text}</span>`);
  }
  if (intel.is_broadcast === false) {
    chips.push(`<span class="node-intel-chip ok" data-ip-recon-node="${tag}" title="${intel.registered_country ? `登记 ${escapeHtml(intel.registered_country)}` : "原生 IP"}">原生</span>`);
  } else if (intel.is_broadcast === true) {
    const tip = intel.registered_country && intel.located_country
      ? `广播 ${escapeHtml(intel.registered_country)} → ${escapeHtml(intel.located_country)}`
      : "广播 IP";
    chips.push(`<span class="node-intel-chip warn" data-ip-recon-node="${tag}" title="${tip}">广播</span>`);
  }
  return chips.join("");
}

const RELAY_IP_TYPE_LABELS = {
  residential: "家宽",
  mobile: "移动",
  business: "商宽",
  hosting: "机房",
  education: "教育",
  government: "政府",
};

function relayIpCompositeRank(node) {
  const intel = node?.ip_intel;
  const lat = node?.latency;
  const dead = Boolean(lat && !lat.alive);
  const delay = lat?.alive && lat.delay !== null && lat.delay !== undefined ? Number(lat.delay) : 1e9;
  if (intel) {
    const score = Number.isFinite(Number(intel.score)) ? Number(intel.score) : 0;
    const highRisk = score >= 60 ? 1 : 0;
    const t = String(intel.ip_type || "").toLowerCase();
    const typeBonus = (t === "residential" || t === "mobile") ? -28 : (t === "business" || t === "education" || t === "government") ? -12 : 0;
    const nativeBonus = intel.is_broadcast === false ? -14 : intel.is_broadcast === true ? 6 : 0;
    return [dead ? 3 : 0, highRisk, score + typeBonus + nativeBonus, score, delay, String(node?.name || "").toLowerCase()];
  }
  if (lat?.alive) return [1, 0, 500, 500, delay, String(node?.name || "").toLowerCase()];
  return [dead ? 4 : 2, 1, 999, 999, delay, String(node?.name || "").toLowerCase()];
}

function sortRelayExitNodes(list, mode = "ip_quality") {
  const copy = [...(list || [])];
  if (mode === "latency") {
    return copy.sort((a, b) => {
      const aAlive = a?.latency?.alive ? 0 : (a?.latency && !a.latency.alive ? 2 : 1);
      const bAlive = b?.latency?.alive ? 0 : (b?.latency && !b.latency.alive ? 2 : 1);
      if (aAlive !== bAlive) return aAlive - bAlive;
      const ad = a?.latency?.alive && a.latency.delay !== null ? Number(a.latency.delay) : 1e9;
      const bd = b?.latency?.alive && b.latency.delay !== null ? Number(b.latency.delay) : 1e9;
      if (ad !== bd) return ad - bd;
      return String(a?.name || "").localeCompare(String(b?.name || ""), "zh-Hans-CN");
    });
  }
  return copy.sort((a, b) => {
    const ka = relayIpCompositeRank(a);
    const kb = relayIpCompositeRank(b);
    for (let i = 0; i < ka.length; i += 1) {
      if (ka[i] < kb[i]) return -1;
      if (ka[i] > kb[i]) return 1;
    }
    return 0;
  });
}

function nodeIpIntelPlainTag(node) {
  const intel = node?.ip_intel;
  if (!intel) return "";
  const parts = [];
  if (Number.isFinite(Number(intel.score))) parts.push(`${Number(intel.score)}分`);
  const tLabel = RELAY_IP_TYPE_LABELS[String(intel.ip_type || "").toLowerCase()];
  if (tLabel) parts.push(tLabel);
  if (intel.is_broadcast === false) parts.push("原生");
  else if (intel.is_broadcast === true) parts.push("广播");
  if (intel.located_country) parts.push(intel.located_country);
  return parts.length ? ` · ${parts.join(" ")}` : "";
}

function nodeRelaySearchText(node) {
  const intel = node?.ip_intel;
  const geo = geoContextForNode(node)?.geoip;
  const parts = [
    node?.name, node?.tag, node?.type, node?.server,
    node?.latency?.exit_ip, node?.latency?.alive ? "可用 alive" : (node?.latency ? "失败 不可用 dead" : "未测"),
    geo?.country, geo?.country_code,
  ];
  if (intel) {
    const score = Number.isFinite(Number(intel.score)) ? Number(intel.score) : 0;
    const t = String(intel.ip_type || "").toLowerCase();
    parts.push(
      intel.ip, intel.isp, intel.located_country, intel.registered_country,
      `${score}`, `${score}分`,
      score < 35 ? "低风险 纯净 clean low" : (score >= 60 ? "高风险 high critical" : "中风险 medium"),
      t, RELAY_IP_TYPE_LABELS[t],
      t === "residential" ? "住宅" : "",
      intel.is_broadcast === false ? "原生 native" : (intel.is_broadcast === true ? "广播 broadcast" : "来源未知"),
    );
  } else {
    parts.push("未检 未测ip");
  }
  return parts.filter(Boolean).join(" ").toLowerCase();
}

function nodeRelaySelectedSummaryText(node) {
  if (!node) return "未选择出口";
  const delay = node.latency?.alive && node.latency.delay !== null ? ` · ${node.latency.delay}ms` : (node.latency && !node.latency.alive ? " · 失败" : "");
  const ip = node.latency?.exit_ip ? ` · ${node.latency.exit_ip}` : "";
  return `[${String(node.type || "").toUpperCase()}] ${node.name}${ip}${delay}${nodeIpIntelPlainTag(node)}`;
}

function nodeEgressCellHtml(node) {
  return `<div class="port-egress-stack"><span class="mono">${escapeHtml(node.latency?.exit_ip || "-")}</span>${geoChipHtml(geoContextForNode(node))}<div class="node-card-intel" data-node-slot="intel">${nodeIpIntelChipsHtml(node)}</div><button type="button" class="node-list-ip-btn" data-ip-recon-node="${escapeHtml(node.tag)}" title="查询该节点出口 IP 深度体检 (ip-recon)">IP 体检</button></div>`;
}

function nodeTargetResultCellHtml(node) {
  return escapeHtml(targetResponsePreview(node.latency));
}

function updateNodeLatency(tag, result) {
  const node = nodes.find((item) => item.tag === tag);
  if (node) node.latency = result;
  const visibleNode = nodePageItems.find((item) => item.tag === tag);
  if (visibleNode) visibleNode.latency = result;
}

function updateNodeIpIntel(tag, intel) {
  const node = nodes.find((item) => item.tag === tag);
  if (node) node.ip_intel = intel;
  const visibleNode = nodePageItems.find((item) => item.tag === tag);
  if (visibleNode) visibleNode.ip_intel = intel;
}

function nodeLatencyCompactHtml(node) {
  if (testingTags.has(node.tag)) {
    return `<span class="node-card-latency testing" data-node-slot="latency">测速中</span>`;
  }
  return `<span class="node-card-latency ${latencyClass(node.latency)}" data-node-slot="latency" title="${escapeHtml(latencyTitle(node.latency))}">${escapeHtml(latencyText(node.latency))}</span>`;
}

function nodeCardRegionText(node) {
  const geo = geoIpText(geoContextForNode(node));
  if (geo && geo !== "-") return geo;
  return node.latency?.exit_ip || (node.latency?.alive ? "204 OK" : node.latency ? "不可用" : "未测");
}

function nodeIdentityTitle(node) {
  return node.custom_name && node.original_name
    ? `${node.name}（原名: ${node.original_name} · ${node.tag}）`
    : `${node.name} (${node.tag})`;
}

function nodeCardHtml(node) {
  const testing = testingTags.has(node.tag);
  const aliveAttr = node.latency ? String(Boolean(node.latency.alive)) : "unknown";
  const serverPort = `${node.server}:${Number(node.server_port)}`;
  const region = nodeCardRegionText(node);
  return `
    <article class="node-card" data-node-tag="${escapeHtml(node.tag)}" data-alive="${aliveAttr}" data-testing="${testing ? "true" : "false"}">
      <div class="node-card-top">
        <input type="checkbox" name="node_select" class="node-check" data-tag="${escapeHtml(node.tag)}" aria-label="选择节点 ${escapeHtml(node.name)}" ${selectedNodePageTags.has(node.tag) ? "checked" : ""}>
        <span class="node-identity" title="${escapeHtml(nodeIdentityTitle(node))}">${escapeHtml(node.name)}</span>
        <button type="button" class="node-rename-btn" data-rename-node="${escapeHtml(node.tag)}" title="自定义节点名称">✎</button>
        ${protocolChip(node.type)}
      </div>
      <div class="node-card-bottom">
        <span class="mono server-address" title="${escapeHtml(serverPort)}">${escapeHtml(serverPort)}</span>
        <span class="node-card-region node-target-result" data-node-slot="region" title="${escapeHtml(targetResponseText(node.latency))}">${escapeHtml(region)}</span>
        ${nodeLatencyCompactHtml(node)}
        <button type="button" class="node-card-ip-btn" data-ip-recon-node="${escapeHtml(node.tag)}" title="IP 深度体检（多源风控 / 纯净度 / 人机流量 / 解锁评分）">IP</button>
        <button type="button" class="node-card-test-btn" data-test-single-node="${escapeHtml(node.tag)}" title="仅测速此节点">测速</button>
      </div>
      <div class="node-card-intel" data-node-slot="intel">${nodeIpIntelChipsHtml(node)}</div>
    </article>`;
}

function patchNodeElement(tag) {
  const container = $("nodeTable");
  const node = nodePageItems.find((item) => item.tag === tag) || nodes.find((item) => item.tag === tag);
  if (!container || !node) return;
  const escaped = CSS.escape(tag);
  const el = container.querySelector(`[data-node-tag="${escaped}"]`);
  if (!el) return;
  if (el.tagName === "TR") {
    const idStrong = el.querySelector("td.node-identity strong");
    if (idStrong) {
      idStrong.textContent = node.name;
      idStrong.title = nodeIdentityTitle(node);
    }
    const h = el.querySelector('[data-node-cell="health"]');
    const e = el.querySelector('[data-node-cell="egress"]');
    const t = el.querySelector('[data-node-cell="target"]');
    if (h) h.innerHTML = nodeHealthCellHtml(node);
    if (e) e.innerHTML = nodeEgressCellHtml(node);
    if (t) {
      t.innerHTML = nodeTargetResultCellHtml(node);
      t.title = targetResponseText(node.latency);
    }
    return;
  }
  const idSpan = el.querySelector(".node-identity");
  if (idSpan) {
    idSpan.textContent = node.name;
    idSpan.title = nodeIdentityTitle(node);
  }
  el.dataset.alive = node.latency ? String(Boolean(node.latency.alive)) : "unknown";
  el.dataset.testing = testingTags.has(tag) ? "true" : "false";
  const regEl = el.querySelector('[data-node-slot="region"]');
  if (regEl) {
    regEl.textContent = nodeCardRegionText(node);
    regEl.title = targetResponseText(node.latency);
  }
  const latEl = el.querySelector('[data-node-slot="latency"]');
  if (latEl) latEl.outerHTML = nodeLatencyCompactHtml(node);
  const intelEl = el.querySelector('[data-node-slot="intel"]');
  if (intelEl) intelEl.innerHTML = nodeIpIntelChipsHtml(node);
}

function localProxyCheckForNodeTag(tag) {
  if (!tag) return null;
  for (const [port, item] of Object.entries(ports || {})) {
    if (item?.node_tag !== tag) continue;
    return item.local_proxy_check || localProxyCheckResults[String(port)] || null;
  }
  return null;
}

function geoContextForNode(node) {
  return {
    latency: node?.latency || null,
    geoip: node?.latency?.geoip || null,
    local_proxy_check: localProxyCheckForNodeTag(node?.tag)
  };
}

function geoContextForPort(port, item) {
  return {
    latency: item?.latency || null,
    geoip: item?.geoip || item?.latency?.geoip || null,
    local_proxy_check: item?.local_proxy_check || localProxyCheckResults[String(port)] || null
  };
}

function nodeTestStats() {
  const total = nodes.length;
  const testing = testingTags.size;
  const alive = nodes.filter((node) => node.latency?.alive).length;
  const failed = nodes.filter((node) => node.latency && !node.latency.alive).length;
  const untested = Math.max(total - alive - failed, 0);
  const delays = nodes
    .map((node) => node.latency?.delay)
    .filter((delay) => typeof delay === "number");
  const avgDelay = delays.length ? Math.round(delays.reduce((sum, delay) => sum + delay, 0) / delays.length) : null;
  return { total, testing, alive, failed, untested, avgDelay };
}

function renderNodeTestOverview() {
  const box = $("nodeTestOverview");
  if (!box) return;
  const stats = nodeTestStats();
  const targetUrls = selectedNodeTestUrls();
  const targetText = targetUrls?.length
    ? targetUrls.map(compactUrl).join(" / ")
    : "Google 204";
  const geoText = $("nodeTestGeo")?.checked ? "查出口/地区" : "只测速";
  const alivePct = stats.total ? Math.round((stats.alive / stats.total) * 100) : 0;
  const pctCls = alivePct >= 75 ? "ok" : alivePct >= 40 ? "warn" : (stats.alive ? "bad" : "");
  const avgCls = stats.avgDelay === null ? "" : stats.avgDelay < 600 ? "tone-ok" : stats.avgDelay <= 1500 ? "tone-warn" : "tone-bad";
  box.innerHTML = `
    <div class="node-health-line">
      <div class="node-health-primary"><strong>${stats.total}</strong><span>节点</span></div>
      <div><b class="ok">${stats.alive}</b><span>可用</span></div>
      <div><b class="bad">${stats.failed}</b><span>失败</span></div>
      <div><b class="${stats.untested ? "warn" : ""}">${stats.untested}</b><span>未测</span></div>
      ${stats.testing ? `<div><b class="warn">${stats.testing}</b><span>测速中</span></div>` : ""}
      ${nodeTestProgress ? `<div><b class="info">${nodeTestProgress.completed}/${nodeTestProgress.total}</b><span>进度</span></div>` : ""}
      <div class="node-health-quality"><b class="${pctCls}">${alivePct}%</b><span>可用率</span>${stats.avgDelay === null ? "" : `<i class="${avgCls}">平均 ${stats.avgDelay}ms</i>`}</div>
      <small>${escapeHtml(targetText)} · ${geoText}</small>
    </div>
  `;
  // target line stays compact under filter via title on overview container
  box.title = `${targetText} · ${geoText}${stats.avgDelay === null ? "" : ` · 平均 ${stats.avgDelay}ms`}`;
}

// function renderSummary() {
//   if (!statusSnapshot.running) {
//     $("engineState").textContent = "未运行";
//   } else if (statusSnapshot.config_matches_state === false) {
//     const configured = statusSnapshot.config_ports?.length || 0;
//     const expected = statusSnapshot.expected_ports?.length || 0;
//     $("engineState").textContent = `配置不一致 #${statusSnapshot.pid} ${configured}/${expected}`;
//   } else if (statusSnapshot.ready === false) {
//     const listening = statusSnapshot.listening_ports?.length || 0;
//     const expected = statusSnapshot.expected_ports?.length || 0;
//     $("engineState").textContent = `启动中 #${statusSnapshot.pid} ${listening}/${expected}`;
//   } else {
//     $("engineState").textContent = `运行中 #${statusSnapshot.pid}`;
//   }
//   $("nodeCount").textContent = String(statusSnapshot.node_count ?? nodes.length);
//   $("mappingCount").textContent = String(statusSnapshot.mapping_count ?? Object.keys(ports).length);
// }


function setTone(id, tone) {
  const element = $(id);
  if (!element) return;
  element.classList.remove("tone-ok", "tone-bad", "tone-warn", "tone-muted", "tone-info");
  element.classList.add(`tone-${tone}`);
}

function renderSummary() {
  const expectedPorts = statusSnapshot.expected_ports || [];
  const listeningPorts = statusSnapshot.listening_ports || [];
  const missingPorts = statusSnapshot.missing_ports || expectedPorts.filter((port) => !listeningPorts.includes(port));
  let tone = "muted";
  if (!statusSnapshot.running) {
    $("engineState").textContent = "未运行";
  } else if (statusSnapshot.config_matches_state === false) {
    const configured = statusSnapshot.config_ports?.length || 0;
    const expected = statusSnapshot.expected_ports?.length || 0;
    $("engineState").textContent = `需重启 #${statusSnapshot.pid} ${configured}/${expected}`;
    tone = "bad";
  } else if (statusSnapshot.ready === false) {
    const listening = statusSnapshot.listening_ports?.length || 0;
    const expected = statusSnapshot.expected_ports?.length || 0;
    $("engineState").textContent = `启动中 #${statusSnapshot.pid} ${listening}/${expected}`;
    tone = "info";
  } else {
    $("engineState").textContent = `运行中 #${statusSnapshot.pid}`;
    tone = "ok";
  }
  $("engineState").title = $("engineState").textContent;
  setTone("engineState", tone);
  const engineToggle = $("engineToggleBtn");
  const engineHint = $("engineActionHint");
  const engineRunning = Boolean(statusSnapshot.running);
  const engineNeedsRecovery = engineRunning && (
    statusSnapshot.config_matches_state === false
    || statusSnapshot.ready === false
    || (statusSnapshot.failed_listeners || []).length > 0
  );
  engineToggle.classList.toggle("on", engineRunning);
  engineToggle.setAttribute("aria-checked", String(engineRunning));
  engineToggle.setAttribute("aria-label", engineNeedsRecovery ? "修复 sing-box" : engineRunning ? "暂停 sing-box" : "启动 sing-box");
  engineToggle.title = engineToggle.getAttribute("aria-label");
  const mappedCount = Number(statusSnapshot.mapping_count ?? Object.keys(ports).length);
  const relayRouteCount = Number(statusSnapshot.relay_route_count ?? relayRoutes.length);
  const poolCount = Number(statusSnapshot.pool_count ?? pools.length);
  if (engineHint) {
    let hintText = "待配置服务";
    let hintCls = "engine-hint";
    if (!engineRunning) {
      if (expectedPorts.length) {
        hintText = "点击开启";
      }
    } else if (engineNeedsRecovery) {
      hintText = "待重载修复";
      hintCls = "engine-hint warn";
    } else {
      hintText = "运行中";
      hintCls = "engine-hint ok";
    }
    engineHint.textContent = hintText;
    engineHint.className = hintCls;
  }
  $("nodeCount").textContent = String(statusSnapshot.node_count ?? nodes.length);
  $("mappingCount").textContent = relayRouteCount > 0 && mappedCount === 0
    ? `${relayRouteCount} 中转`
    : relayRouteCount > 0
      ? `${mappedCount} 端口 · ${relayRouteCount} 中转`
      : String(mappedCount);
  $("mappingCount").title = `本地端口 ${mappedCount} · 节点池 ${poolCount} · 中转节点 ${relayRouteCount}`;
  $("listeningCount").textContent = `${listeningPorts.length}/${expectedPorts.length}`;
  setTone("nodeCount", (statusSnapshot.node_count ?? nodes.length) > 0 ? "blue" : "muted");
  setTone("mappingCount", (mappedCount + poolCount + relayRouteCount) > 0 ? "violet" : "muted");
  setTone("listeningCount", missingPorts.length ? "bad" : (listeningPorts.length > 0 ? "emerald" : "muted"));
  const failedListeners = statusSnapshot.failed_listeners || [];
  if (failedListeners.length) {
    const detail = failedListeners
      .map((item) => {
        const port = String(item.listen || "").split(":").pop();
        return `${port}（${item.error || "不可用"}）`;
      })
      .join("，");
    $("listeningCount").title = `端口监听 ${listeningPorts.length}/${expectedPorts.length}，被跳过：${detail}`;
  } else if (missingPorts.length) {
    $("listeningCount").title = `异常端口：${missingPorts.join(", ")}`;
  } else {
    $("listeningCount").title = "所有映射端口均在监听";
  }
  renderEngineHealth(expectedPorts, listeningPorts, missingPorts);
}

function renderSubscription(subscription) {
  const data = subscription || statusSnapshot.subscription || {};
  const urlInput = $("urlInput");
  const intervalInput = $("subscriptionInterval");
  const syncModeSelect = $("subscriptionSyncMode");
  const summary = $("subscriptionSummary");
  if (!summary) return;
  if (urlInput && document.activeElement !== urlInput) {
    urlInput.value = data.url || "";
  }
  if (intervalInput && document.activeElement !== intervalInput) {
    intervalInput.value = Number(data.refresh_interval_minutes || 0);
  }
  if (syncModeSelect && document.activeElement !== syncModeSelect) {
    syncModeSelect.value = data.sync_mode || "smart";
  }
  if (!data.url) {
    summary.textContent = "未配置";
    summary.className = "local-check-result muted";
    summary.title = "";
    return;
  }
  if (data.last_error) {
    summary.textContent = "刷新失败";
    summary.className = "local-check-result bad";
    summary.title = data.last_error;
    return;
  }
  const interval = Number(data.refresh_interval_minutes || 0);
  const nextText = data.next_refresh_in_seconds === null || data.next_refresh_in_seconds === undefined
    ? ""
    : `；下次 ${Math.ceil(Number(data.next_refresh_in_seconds || 0) / 60)} 分钟`;
  const lastText = data.last_refresh_at ? `；上次 ${data.last_count || 0} 个${data.last_sync_summary ? ` (${data.last_sync_summary})` : ""}` : "";
  summary.textContent = interval > 0 ? `每 ${interval} 分钟${lastText}${nextText}` : `已保存${lastText}`;
  summary.className = "local-check-result ok";
  summary.title = data.url;
}

function renderEngineHealth(expectedPorts, listeningPorts, missingPorts) {
  const box = $("engineHealth");
  if (!box) return;
  const configMismatch = statusSnapshot.config_matches_state === false;
  const hasIssue = configMismatch || missingPorts.length > 0 || (statusSnapshot.running && statusSnapshot.ready === false);

  let statusText = "未运行";
  let tone = "idle";
  if (statusSnapshot.running && configMismatch) {
    statusText = "需重启";
    tone = "bad";
  } else if (statusSnapshot.running && statusSnapshot.ready === false) {
    statusText = "启动中";
    tone = "bad";
  } else if (statusSnapshot.running) {
    statusText = "运行中";
    tone = hasIssue ? "bad" : "ok";
  }
  if (missingPorts.length) tone = "bad";

  const listen = `${listeningPorts.length}/${expectedPorts.length}`;
  const bits = [
    `<span class="eh-status">${escapeHtml(statusText)}</span>`,
    `<span>监听 <strong>${escapeHtml(listen)}</strong></span>`,
  ];
  if (missingPorts.length) {
    const missingText = missingPorts.join(", ");
    bits.push(`<span class="eh-issue" title="${escapeHtml(missingText)}">缺失 ${missingPorts.length}</span>`);
  } else if (configMismatch) {
    bits.push(`<span class="eh-issue">配置不一致</span>`);
  }
  const failedListeners = statusSnapshot.failed_listeners || [];
  if (failedListeners.length) {
    const skippedText = failedListeners.map((item) => {
      const port = String(item.listen || "").split(":").pop();
      return `${port}`;
    }).join(", ");
    bits.push(`<span class="eh-issue" title="${escapeHtml(skippedText)}">跳过 ${failedListeners.length}</span>`);
  }
  const lastError = statusSnapshot.last_error || (statusSnapshot.pool_router || {}).last_error;
  if (lastError) {
    bits.push(`<span class="eh-issue" title="${escapeHtml(lastError)}">错误</span>`);
  }
  box.className = `engine-health ${tone}`;
  box.innerHTML = bits.join("");
  box.title = missingPorts.length
    ? `异常端口：${missingPorts.join(", ")}`
    : (statusSnapshot.pid ? `PID #${statusSnapshot.pid}` : "");
}

function renderDoctorResult(result) {
  const box = $("doctorResult");
  const summary = $("doctorSummary");
  if (!box || !summary) return;
  if (!result) {
    box.className = "doctor-result hidden";
    box.innerHTML = "";
    summary.textContent = "未运行";
    return;
  }
  const tone = result.fail ? "fail" : result.warn ? "warn" : "ok";
  const summaryText = result.summary || `ok=${result.ok || 0} warn=${result.warn || 0} fail=${result.fail || 0}`;
  summary.textContent = result.timed_out ? "超时" : tone === "ok" ? "通过" : tone === "warn" ? "有警告" : "需处理";
  summary.className = `tool-state ${tone === "ok" ? "ok" : tone === "warn" ? "warn" : "bad"}`;
  const lines = (result.lines || [])
    .filter((line) => /^\[(OK|WARN|FAIL)\]/.test(line) || /^status:|^missing ports:|^config:/.test(line))
    .slice(0, 12);
  const chips = [
    `<span class="${tone}" title="${escapeHtml(summaryText)}">自检 ${escapeHtml(summaryText)}</span>`,
    `<span class="ok">OK ${Number(result.ok || 0)}</span>`,
    `<span class="warn">WARN ${Number(result.warn || 0)}</span>`,
    `<span class="fail">FAIL ${Number(result.fail || 0)}</span>`,
    ...lines.map((line) => {
      const cls = line.startsWith("[FAIL]") ? "fail" : line.startsWith("[WARN]") ? "warn" : "ok";
      return `<span class="${cls}" title="${escapeHtml(line)}">${escapeHtml(compactCheckMessage(line))}</span>`;
    })
  ];
  box.className = "doctor-result";
  box.innerHTML = chips.join("");
}

function proxyConnectHost() {
  return statusSnapshot.proxy_connect_host || window.location.hostname || "127.0.0.1";
}

function proxyAuthority(port) {
  const host = proxyConnectHost();
  const formattedHost = host.includes(":") && !host.startsWith("[") ? `[${host}]` : host;
  return `${formattedHost}:${port}`;
}

function groupKindLabel(kind) {
  return ({ subscription: "订阅", import_batch: "导入批次", manual: "手动", quality_snapshot: "质量快照" })[kind] || "分组";
}

function groupHealthText(group) {
  const tested = Number(group.healthy_count || 0) + Number(group.failed_count || 0);
  const availability = tested ? `${Math.round((Number(group.healthy_count || 0) / tested) * 100)}% 可用` : "未测速";
  const delay = group.average_delay === null || group.average_delay === undefined ? "—" : `${group.average_delay}ms`;
  return `${availability} · ${delay}`;
}

function syncGroupSelectionHighlight() {
  const allItem = document.querySelector('#nodeCollections .node-collection-item[data-node-group=""]');
  if (allItem) allItem.classList.toggle("active", !activeNodeGroupId);
  document.querySelectorAll("#nodeGroupList .node-group-flat").forEach((row) => {
    const id = row.querySelector("[data-node-group]")?.dataset.nodeGroup || "";
    row.classList.toggle("active", Boolean(id) && id === activeNodeGroupId);
  });
}

function renderNodeGroups() {
  const target = $("nodeGroupList");
  if (!target) return;
  $("nodeGroupTotal").textContent = String(nodes.length);
  const allItem = document.querySelector('#nodeCollections .node-collection-item[data-node-group=""]');
  if (allItem) allItem.classList.toggle("active", !activeNodeGroupId);
  target.innerHTML = nodeGroups.length ? nodeGroups.map((group) => {
    const active = group.id === activeNodeGroupId;
    const delayLabel = group.average_delay === null || group.average_delay === undefined
      ? `${group.node_count}`
      : `${group.node_count} · ${group.average_delay}ms`;
    return `
      <div class="node-group-flat${active ? " active" : ""}">
        <button type="button" class="node-group-flat-btn" data-node-group="${escapeHtml(group.id)}" data-node-group-open="${escapeHtml(group.id)}" title="${escapeHtml(group.name)} (${escapeHtml(groupKindLabel(group.kind))} · ${escapeHtml(groupHealthText(group))})">
          <span>${escapeHtml(group.name)}</span>
          <small>${escapeHtml(delayLabel)}</small>
        </button>
        <button type="button" class="node-group-edit-icon" data-node-group-edit="${escapeHtml(group.id)}" aria-label="编辑分组 ${escapeHtml(group.name)}" title="重命名与管理成员">
          <svg width="12" height="12" viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="M4 20h4l10.5-10.5a2.1 2.1 0 0 0-3-3L5 17v3z" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/></svg>
        </button>
        ${group.kind !== "subscription" ? `<button type="button" class="node-group-del-icon" data-node-group-delete="${escapeHtml(group.id)}" aria-label="删除分组 ${escapeHtml(group.name)}" title="删除分组">×</button>` : ""}
      </div>`;
  }).join("") : `<div class="node-group-empty">导入后自动生成分组</div>`;
  populateImportGroupSelectors();
}

function populateImportGroupSelectors() {
  const textSel = $("importTextGroupSelect");
  if (textSel) {
    const prev = textSel.value || "__new__";
    const opts = [
      `<option value="__new__">新建分组（自动或自定义命名）</option>`,
      ...nodeGroups.map((g) => `<option value="${escapeHtml(g.id)}">加入已有：${escapeHtml(g.name)} (${g.node_count})</option>`)
    ];
    textSel.innerHTML = opts.join("");
    if (prev !== "__new__" && nodeGroups.some((g) => g.id === prev)) {
      textSel.value = prev;
    } else {
      textSel.value = "__new__";
    }
    $("importTextGroupNameWrap")?.classList.toggle("hidden", textSel.value !== "__new__");
  }
  const urlSel = $("importUrlTargetGroup");
  if (urlSel) {
    const prev = urlSel.value || "";
    const manualGroups = nodeGroups.filter((g) => g.kind !== "subscription");
    const opts = [
      `<option value="">仅归入独立订阅分组</option>`,
      ...manualGroups.map((g) => `<option value="${escapeHtml(g.id)}">同时并入：${escapeHtml(g.name)} (${g.node_count})</option>`)
    ];
    urlSel.innerHTML = opts.join("");
    if (prev && manualGroups.some((g) => g.id === prev)) {
      urlSel.value = prev;
    } else {
      urlSel.value = "";
    }
  }
}

function renderNodePagination() {
  const target = $("nodePagination");
  if (!target) return;
  if (nodeWorkspaceView !== "nodes" || nodePagination.total <= nodePagination.page_size) {
    target.innerHTML = "";
    return;
  }
  const start = (nodePagination.page - 1) * nodePagination.page_size + 1;
  const end = Math.min(nodePagination.total, nodePagination.page * nodePagination.page_size);
  target.innerHTML = `<span>${start}–${end} / ${nodePagination.total}</span><div><button type="button" data-node-page="${nodePagination.page - 1}" ${nodePagination.page <= 1 ? "disabled" : ""} aria-label="上一页">上一页</button><strong>${nodePagination.page} / ${nodePagination.total_pages}</strong><button type="button" data-node-page="${nodePagination.page + 1}" ${nodePagination.page >= nodePagination.total_pages ? "disabled" : ""} aria-label="下一页">下一页</button></div>`;
}

function renderGroupManager() {
  _nodeTableFingerprint = "";
  const target = $("nodeTable");
  const headBar = `
    <div class="group-manager-toolbar">
      <div>
        <strong>节点分组</strong>
        <span class="muted">共 ${nodeGroups.length} 个分组 · 支持重命名、自由增删成员及导入直归分组</span>
      </div>
      <button type="button" class="primary" data-group-create-modal="1">+ 新建分组</button>
    </div>`;
  target.innerHTML = `${headBar}${nodeGroups.length ? `<div class="group-manager-list">${nodeGroups.map((group) => `
    <article class="group-manager-card">
      <header class="group-card-head">
        <div class="group-card-title">
          <strong title="${escapeHtml(group.name)}">${escapeHtml(group.name)}</strong>
          <span class="group-kind-pill">${groupKindLabel(group.kind)} · ${group.node_count} 个节点</span>
        </div>
        <span class="group-card-date mono">${group.created_at ? new Date(group.created_at).toLocaleDateString() : "—"}</span>
      </header>
      <div class="group-card-stats">
        <div><b class="ok">${group.healthy_count}</b><span>可用</span></div>
        <div><b class="bad">${group.failed_count}</b><span>失败</span></div>
        <div><b>${group.average_delay === null ? "—" : `${group.average_delay}ms`}</b><span>平均延迟</span></div>
      </div>
      <footer class="group-card-foot">
        <span class="muted">${group.pool_count ? `已被 ${group.pool_count} 个节点池引用` : "尚未加入节点池"}</span>
        <div class="group-card-actions">
          <button type="button" data-node-group-edit="${escapeHtml(group.id)}">编辑 / 成员</button>
          <button type="button" data-node-group-open="${escapeHtml(group.id)}">打开节点</button>
          <button type="button" data-node-group-assign="${escapeHtml(group.id)}">分配端口</button>
          ${group.kind !== "subscription" ? `<button type="button" class="danger-soft" data-node-group-delete="${escapeHtml(group.id)}">删除</button>` : ""}
        </div>
      </footer>
    </article>`).join("")}</div>` : `<div class="empty"><strong>还没有分组</strong><span>点击右上角「+ 新建分组」自由归类节点，或在导入代理/订阅时直接指定分组。</span></div>`}`;
}

function renderSubscriptionSources() {
  _nodeTableFingerprint = "";
  const target = $("nodeTable");
  target.innerHTML = subscriptionSources.length ? `<div class="source-list">${subscriptionSources.map((source) => {
    const next = source.next_refresh_in_seconds === null || source.next_refresh_in_seconds === undefined ? "手动刷新" : `${Math.ceil(source.next_refresh_in_seconds / 60)} 分钟后`;
    const status = source.last_error ? "失败" : source.last_refresh_at ? "正常" : "未刷新";
    const statusCls = source.last_error ? "bad" : source.last_refresh_at ? "ok" : "idle";
    const syncMode = source.sync_mode || "smart";
    return `<article class="source-row" data-source-card="${escapeHtml(source.id)}">
      <header class="source-card-head">
        <div class="source-card-title">
          <span class="ico" aria-hidden="true"><svg width="14" height="14" viewBox="0 0 24 24" fill="none"><path d="M10 14a5 5 0 0 0 7.07 0l2.83-2.83a5 5 0 0 0-7.07-7.07L11 5.93M14 10a5 5 0 0 0-7.07 0L4.1 12.83a5 5 0 0 0 7.07 7.07L13 18.07" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg></span>
          <strong>${escapeHtml(source.name)}</strong>
        </div>
        <span class="badge ${statusCls}" title="${escapeHtml(source.last_error || source.last_sync_summary || "")}">${status}</span>
      </header>
      <div class="source-url-box mono" title="${escapeHtml(source.url)}">${escapeHtml(source.url)}</div>
      <div class="source-card-metrics">
        <div><b>${source.last_count || 0}</b><span>最新节点</span></div>
        <div><b>${source.refresh_interval_minutes ? `${source.refresh_interval_minutes}m` : "手动"}</b><span>刷新周期</span></div>
        <div><b>${escapeHtml(next)}</b><span>下次更新</span></div>
      </div>
      ${source.last_sync_summary ? `<div class="source-sync-summary mono">最近同步：${escapeHtml(source.last_sync_summary)}</div>` : ""}
      <div class="source-inline-config">
        <label class="inline-field">
          <span>周期(分)</span>
          <input type="number" min="0" max="10080" value="${Number(source.refresh_interval_minutes || 0)}" data-source-interval="${escapeHtml(source.id)}" style="width:76px">
        </label>
        <label class="inline-field">
          <span>覆盖策略</span>
          <select data-source-sync-mode="${escapeHtml(source.id)}">
            <option value="smart" ${syncMode === "smart" ? "selected" : ""}>智能覆盖（保护+迁移）</option>
            <option value="prune_failed" ${syncMode === "prune_failed" ? "selected" : ""}>仅清失效旧节点</option>
            <option value="append" ${syncMode === "append" ? "selected" : ""}>增量保留旧节点</option>
          </select>
        </label>
        <button type="button" data-source-save="${escapeHtml(source.id)}">保存策略</button>
      </div>
      <footer class="source-actions">
        <button type="button" data-source-refresh="${escapeHtml(source.id)}">刷新</button>
        <button type="button" data-source-open="${escapeHtml(source.group_id || "")}">查看节点</button>
        <button type="button" data-source-delete="${escapeHtml(source.id)}">移除</button>
      </footer>
    </article>`;
  }).join("")}</div>` : `<div class="empty"><strong>还没有订阅来源</strong><span>通过上方导入订阅 URL 后，它会单独保存、刷新并形成一个分组。</span></div>`;
}

function syncNodePrimaryActionButton() {
  const btn = $("testSelectedBtn");
  if (!btn) return;
  const label = btn.querySelector("span") || btn;
  if (!nodes.length) {
    label.textContent = "导入节点";
    return;
  }
  const checked = selectedNodeTags().length;
  if (checked > 0) {
    label.textContent = `测速已选 (${checked})`;
  } else if (nodePageItems.length > 0) {
    label.textContent = `测速本页 (${nodePageItems.length})`;
  } else {
    label.textContent = "测速本页";
  }
}

function syncNodeWorkspaceChrome() {
  const emptyGuide = $("nodeEmptyGuide");
  const nextBar = $("nodeNextStepBar");
  const hasNodes = nodes.length > 0;
  const hasUsage = Object.keys(ports).length > 0 || relayRoutes.length > 0 || pools.length > 0;
  $("testSelectedBtn")?.classList.toggle("hidden", !hasNodes);
  document.querySelector("#test .node-action-menu")?.classList.toggle("hidden", !hasNodes);
  document.querySelector("#test > .test-options")?.classList.toggle("hidden", !hasNodes);
  document.querySelector("#test .node-view-tabs")?.classList.toggle("hidden", !hasNodes);
  document.querySelector("#test .node-workspace")?.classList.toggle("hidden", !hasNodes);
  if (emptyGuide) emptyGuide.classList.toggle("hidden", hasNodes);
  if (nextBar) {
    nextBar.classList.toggle("hidden", !hasNodes || hasUsage || nodeWorkspaceView !== "nodes");
    if (hasNodes && !hasUsage) {
      const stats = nodeTestStats();
      $("nodeNextStepSummary").textContent = stats.alive > 0
        ? `已有 ${stats.alive} 个可用节点，可立即搭建链式中转或绑定本地端口：`
        : `已导入 ${nodes.length} 个节点，建议先测速筛选可用节点，再搭建中转或映射端口：`;
    }
  }
  syncNodePrimaryActionButton();
}

function syncNodeLayoutButtons() {
  document.querySelectorAll("#nodeLayoutToggle .node-layout-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.nodeLayout === nodeLayoutMode);
  });
}

syncNodeLayoutButtons();

function renderNodeTable() {
  const table = $("nodeTable");
  const filters = document.querySelector(".node-filter-bar");
  const overview = $("nodeTestOverview");
  const workspace = document.querySelector("#test .node-workspace");
  const isWideSubview = nodeWorkspaceView !== "nodes";
  workspace?.classList.toggle("is-subview-wide", isWideSubview);
  table?.classList.toggle("is-bento-host", isWideSubview);
  syncNodeWorkspaceChrome();
  syncNodeLayoutButtons();
  if (nodeWorkspaceView === "groups") {
    filters?.classList.add("hidden");
    overview?.classList.add("hidden");
    renderGroupManager();
    renderNodePagination();
    return;
  }
  if (nodeWorkspaceView === "sources") {
    filters?.classList.add("hidden");
    overview?.classList.add("hidden");
    renderSubscriptionSources();
    renderNodePagination();
    return;
  }
  filters?.classList.remove("hidden");
  overview?.classList.remove("hidden");
  renderNodeTestOverview();
  const visible = nodePageItems;
  $("nodeFilterCount").textContent = nodePagination.total ? `${nodePagination.total} 个结果` : "";
  if (!visible.length) {
    _nodeTableFingerprint = "";
    table.innerHTML = `<div class="empty"><strong>${nodes.length ? "没有匹配节点" : "还没有节点"}</strong><span>${nodes.length ? "调整分组、状态或关键词后再试。" : "导入订阅 URL 或粘贴节点链接后，节点会显示在这里。"}</span></div>`;
    renderNodePagination();
    return;
  }
  const fingerprint = `${nodeLayoutMode}|${nodeWorkspaceView}|${activeNodeGroupId}|${nodePagination.page}|${visible.map((n) => `${n.tag}:${n.latency?.alive ?? ""}:${n.latency?.delay ?? ""}:${n.latency?.exit_ip ?? ""}:${testingTags.has(n.tag) ? "1" : "0"}`).join(",")}`;
  if (fingerprint === _nodeTableFingerprint) return;
  _nodeTableFingerprint = fingerprint;
  // Do not auto-select visible nodes on render: selection is owned by the
  // checkbox change handlers and cleared on page change.
  const allChecked = visible.every((node) => selectedNodePageTags.has(node.tag));
  const activeGroupObj = activeNodeGroupId ? nodeGroups.find((g) => g.id === activeNodeGroupId) : null;
  const bulkGroupBtns = `
    <div class="node-grid-bulk-actions">
      <button type="button" class="node-bulk-btn" data-open-add-to-group="1">加入分组</button>
      ${activeGroupObj ? `<button type="button" class="node-bulk-btn" data-remove-from-active-group="1" title="仅从当前分组移出，不会删除节点">移出此分组</button>` : ""}
    </div>`;
  if (nodeLayoutMode === "grid") {
    table.innerHTML = `
      <div class="node-grid-bar">
        <div class="node-grid-bar-left">
          <label class="node-grid-select-all"><input id="checkAllNodes" type="checkbox" aria-label="选择本页全部节点" ${allChecked ? "checked" : ""}><span>全选本页 (${visible.length})</span></label>
          ${bulkGroupBtns}
        </div>
        <span class="node-grid-hint">点击节点卡片「测速」可单测 · 勾选后可批量加入分组</span>
      </div>
      <div class="node-grid">${visible.map(nodeCardHtml).join("")}</div>`;
    renderNodePagination();
    return;
  }
  table.innerHTML = `
    <div class="node-grid-bar">
      <div class="node-grid-bar-left">
        <label class="node-grid-select-all"><input id="checkAllNodes" type="checkbox" aria-label="选择本页全部节点" ${allChecked ? "checked" : ""}><span>全选本页 (${visible.length})</span></label>
        ${bulkGroupBtns}
      </div>
      <span class="node-grid-hint">双击节点名称可快速重命名</span>
    </div>
    <table class="node-data-table">
      <thead><tr><th>选</th><th>节点</th><th>协议</th><th>服务器</th><th>健康</th><th>出口与地区</th><th>测试结果</th></tr></thead>
      <tbody>${visible.map((node) => `
        <tr data-node-tag="${escapeHtml(node.tag)}">
          <td data-label="选择"><input type="checkbox" name="node_select" class="node-check" data-tag="${escapeHtml(node.tag)}" aria-label="选择节点 ${escapeHtml(node.name)}" ${selectedNodePageTags.has(node.tag) ? "checked" : ""}></td>
          <td data-label="节点" class="node-identity"><div class="node-table-name-row"><strong title="${escapeHtml(nodeIdentityTitle(node))}">${escapeHtml(node.name)}</strong><button type="button" class="node-rename-btn" data-rename-node="${escapeHtml(node.tag)}" title="自定义节点名称">✎</button></div><small class="mono" title="${escapeHtml(node.tag)}">${escapeHtml(node.tag)}</small></td>
          <td data-label="协议">${protocolChip(node.type)}</td>
          <td data-label="服务器"><span class="mono server-address" title="${escapeHtml(node.server)}:${Number(node.server_port)}">${escapeHtml(node.server)}:${Number(node.server_port)}</span></td>
          <td data-label="健康" class="node-health-cell" data-node-cell="health">${nodeHealthCellHtml(node)}</td>
          <td data-label="出口与地区" class="node-egress-cell" data-node-cell="egress">${nodeEgressCellHtml(node)}</td>
          <td data-label="目标结果" class="result-preview node-target-result" data-node-cell="target" title="${escapeHtml(targetResponseText(node.latency))}">${nodeTargetResultCellHtml(node)}</td>
        </tr>`).join("")}</tbody>
    </table>`;
  renderNodePagination();
}

// Unsaved edits in the assign table. Live speed-test polling re-renders this
// table every second; without these drafts the user's in-progress checkbox
// and port edits would be silently wiped by the innerHTML replacement.
const assignDraftPorts = new Map();
const assignDraftChecks = new Map();
let _assignTableHtml = "";

function clearAssignDrafts() {
  assignDraftPorts.clear();
  assignDraftChecks.clear();
}

let assignViewFilter = "all";

function renderAssignTable() {
  const sourceNodes = assignFilterTags ? nodes.filter((node) => assignFilterTags.has(node.tag)) : nodes;
  const allAssignNodes = sourceNodes
    .map((node, index) => {
      const assignedPort = Object.entries(ports).find(([, item]) => item.node_tag === node.tag)?.[0] || "";
      return { node, index, assignedPort };
    })
    .sort((left, right) => {
      const leftPort = left.assignedPort ? Number(left.assignedPort) : Number.MAX_SAFE_INTEGER;
      const rightPort = right.assignedPort ? Number(right.assignedPort) : Number.MAX_SAFE_INTEGER;
      if (leftPort !== rightPort) return leftPort - rightPort;
      return left.index - right.index;
    });
  const isSelected = ({ node, assignedPort }) => (assignDraftChecks.has(node.tag)
    ? assignDraftChecks.get(node.tag)
    : Boolean(assignedPort || (autoSelectAliveForAssign && node.latency?.alive)));
  const portValue = ({ node, assignedPort }) => (assignDraftPorts.has(node.tag)
    ? assignDraftPorts.get(node.tag)
    : assignedPort);
  const assignNodes = allAssignNodes.filter((entry) => {
    if (assignViewFilter === "assigned") return Boolean(entry.assignedPort || portValue(entry));
    if (assignViewFilter === "alive") return Boolean(entry.node.latency?.alive);
    return true;
  });
  const selectedCount = allAssignNodes.filter(isSelected).length;
  const assignedCount = allAssignNodes.filter((entry) => Boolean(entry.assignedPort)).length;
  const aliveCount = allAssignNodes.filter((entry) => Boolean(entry.node.latency?.alive)).length;
  const allSelected = assignNodes.length > 0 && assignNodes.every(isSelected);
  if (!allAssignNodes.length) {
    _assignTableHtml = "";
    $("assignTable").innerHTML = `<div class="empty"><strong>没有可分配节点</strong><span>先到节点页导入并测速，再回来分配端口。</span></div>`;
    return;
  }
  const html = `
    <div class="assign-grid-bar">
      <div class="assign-grid-left">
        <label class="assign-select-all" title="选择当前分配视图中的全部节点">
          <input id="checkAllAssign" type="checkbox" aria-label="全选当前分配视图" ${allSelected ? "checked" : ""}>
          <span data-assign-select-all-label>${allSelected ? "全不选" : "全选"}</span>
        </label>
        <span class="assign-count-pill mono">已选 ${selectedCount} · 已绑 ${assignedCount} / ${allAssignNodes.length}</span>
      </div>
      <div class="assign-filter-group" role="group" aria-label="筛选可分配节点">
        <button type="button" class="assign-filter-btn ${assignViewFilter === "all" ? "active" : ""}" data-assign-filter="all">全部 (${allAssignNodes.length})</button>
        <button type="button" class="assign-filter-btn ${assignViewFilter === "assigned" ? "active" : ""}" data-assign-filter="assigned">已分配 (${assignedCount})</button>
        <button type="button" class="assign-filter-btn ${assignViewFilter === "alive" ? "active" : ""}" data-assign-filter="alive">可用 (${aliveCount})</button>
      </div>
    </div>
    ${assignNodes.length ? `<div class="assign-card-grid">${assignNodes.map((entry) => {
      const { node } = entry;
      const checked = isSelected(entry);
      const val = String(portValue(entry));
      const aliveState = node.latency ? (node.latency.alive ? "true" : "false") : "unknown";
      const latLabel = node.latency
        ? (node.latency.alive ? `${escapeHtml(String(node.latency.delay))}ms` : "失败")
        : "未测";
      const latClass = node.latency ? (node.latency.alive ? "ok" : "bad") : "idle";
      const geoCtx = geoContextForNode(node);
      const regionText = geoIpText(geoCtx);
      const regionLabel = regionText && regionText !== "-" ? regionText : "";
      const regionTitle = geoIpTitle(geoCtx) || node.name;
      const exitIp = node.latency?.exit_ip || "";
      const actionHtml = entry.assignedPort
        ? `<button type="button" class="assign-row-btn" data-assign-release="${escapeHtml(entry.assignedPort)}" data-tag="${escapeHtml(node.tag)}" title="释放端口 ${escapeHtml(entry.assignedPort)}">释放</button>`
        : (val || checked
          ? `<button type="button" class="assign-row-btn" data-assign-clear-row="${escapeHtml(node.tag)}" title="清除当前行选择与端口">清除</button>`
          : "");
      return `
        <article class="assign-card" data-tag="${escapeHtml(node.tag)}" data-checked="${checked ? "true" : "false"}" data-assigned="${entry.assignedPort ? "true" : "false"}" data-alive="${aliveState}">
          <div class="assign-card-top">
            <input type="checkbox" name="assign_select" class="assign-check" data-tag="${escapeHtml(node.tag)}" aria-label="分配节点 ${escapeHtml(node.name)}" ${checked ? "checked" : ""}>
            <strong class="assign-card-name" title="${escapeHtml(node.name)}">${escapeHtml(node.name)}</strong>
            <span class="assign-card-lat ${latClass}">${latLabel}</span>
          </div>
          <div class="assign-card-bottom">
            <div class="assign-port-field">
              <span class="assign-port-colon" aria-hidden="true">:</span>
              <input class="port-input" name="assign_port" type="number" placeholder="端口" aria-label="${escapeHtml(node.name)} 本地端口" data-port-for="${escapeHtml(node.tag)}" value="${escapeHtml(val)}" min="1024" max="65535">
            </div>
            <div class="assign-card-meta">
              ${protocolChip(node.type || "-")}
              ${regionLabel ? `<span class="assign-meta-region" title="${escapeHtml(regionTitle)}">${escapeHtml(regionLabel)}</span>` : ""}
              ${exitIp ? `<span class="assign-meta-ip mono">${escapeHtml(exitIp)}</span>` : ""}
            </div>
            ${actionHtml ? `<div class="assign-card-act">${actionHtml}</div>` : ""}
          </div>
        </article>`;
    }).join("")}</div>` : `<div class="empty"><strong>当前筛选条件下无节点</strong><span>切换上方「全部」查看所有已导入节点。</span></div>`}`;
  if (html === _assignTableHtml) {
    syncAssignSelectionControl();
    return;
  }
  _assignTableHtml = html;
  // Preserve keyboard focus on a port input across the innerHTML swap.
  const active = document.activeElement;
  const focusTag = active?.classList?.contains("port-input") && $("assignTable").contains(active)
    ? active.dataset.portFor
    : null;
  $("assignTable").innerHTML = html;
  if (focusTag) {
    document.querySelector(`[data-port-for="${CSS.escape(focusTag)}"]`)?.focus();
  }
  syncAssignSelectionControl();
  attachPortInputListeners();
}

function syncAssignSelectionControl() {
  const control = $("checkAllAssign");
  if (!control) return;
  const boxes = [...document.querySelectorAll(".assign-check")];
  const selected = boxes.filter((box) => box.checked).length;
  const allSelected = boxes.length > 0 && selected === boxes.length;
  control.checked = allSelected;
  control.indeterminate = selected > 0 && !allSelected;
  control.title = allSelected ? "取消选择当前分配视图中的全部节点" : "选择当前分配视图中的全部节点";
  const label = control.closest(".assign-select-all")?.querySelector("[data-assign-select-all-label]");
  if (label) label.textContent = allSelected ? "全不选" : "全选";
}

let _portsTableHtml = "";
let runRuntimeKind = "all";
let runRuntimeSearch = "";

function renderPortsTable() {
  const entries = sortedPortEntries();
  const hasPorts = entries.length > 0;
  const hasRelays = relayRoutes.length > 0;
  if (!hasPorts && !hasRelays) {
    _portsTableHtml = "";
    $("portsTable").innerHTML = `<div class="empty"><strong>还没有运行中的本地端口或链式中转</strong><span>到「中转与端口」选择节点映射端口，或一键新建 VPS 链式中转。</span><div class="actions" style="justify-content:center;margin-top:10px"><button type="button" class="primary" data-go-relay="1">去配置链式中转</button><button type="button" data-go-local="1">去分配本地端口</button></div></div>`;
    return;
  }

  if (runRuntimeKind === "relay" && !hasRelays && hasPorts) runRuntimeKind = "all";
  if (runRuntimeKind === "local" && !hasPorts && hasRelays) runRuntimeKind = "all";

  const query = runRuntimeSearch.trim().toLowerCase();
  const filteredRelays = hasRelays
    ? relayRoutes.filter((route) => {
      if (!query) return true;
      const pubPort = route.public_port || route.listener_port || "";
      return `${pubPort} ${route.name || ""} ${route.listener_protocol || ""} ${route.target_summary || ""}`.toLowerCase().includes(query);
    })
    : [];
  const filteredPorts = hasPorts
    ? entries.filter(([port, item]) => {
      if (!query) return true;
      const ipValue = item.exit_ip || item.latency?.exit_ip || localProxyCheckResults[String(port)]?.exit_ip || "";
      return `${port} ${item.node_name || ""} ${item.node_tag || ""} ${item.type || ""} ${ipValue}`.toLowerCase().includes(query);
    })
    : [];

  const showRelaySection = hasRelays && (runRuntimeKind === "all" || runRuntimeKind === "relay");
  const showLocalSection = hasPorts && (runRuntimeKind === "all" || runRuntimeKind === "local");

  const relayCardsHtml = filteredRelays.map((route) => {
    const live = relayCheckResults[route.id];
    const pubPort = route.public_port || route.listener_port || "-";
    const statusHtml = !route.enabled
      ? '<span class="badge idle">已停用</span>'
      : live
        ? (live.alive
          ? `<span class="latency-pill ${latencyClass({ alive: true, delay: live.delay })}">${Number(live.delay || 0)}ms</span>`
          : `<span class="badge bad" title="${escapeHtml(live.error || "失败")}">失败</span>`)
        : '<span class="badge idle">未验真</span>';
    const exitText = live?.alive && live.exit_ip
      ? `出口 ${escapeHtml(live.exit_ip)} · ${escapeHtml(route.target_summary || "-")}`
      : `出口去向 · ${escapeHtml(route.target_summary || "-")}`;
    return `
      <article class="run-card is-relay">
        <div class="run-card-top">
          <button type="button" class="port-pill relay mono" data-copy="${escapeHtml(route.share_uri || "")}" data-copy-label="分享链接" title="点击复制分享链接">:${escapeHtml(String(pubPort))}</button>
          <span class="run-kind-pill relay">中转</span>
          ${protocolChip(route.listener_protocol || "-")}
          ${statusHtml}
        </div>
        <div class="run-card-name" title="${escapeHtml(route.name)}">${escapeHtml(route.name)}</div>
        <div class="run-card-meta">
          <div class="run-card-sub" title="${escapeHtml(exitText)}">${exitText}</div>
        </div>
        <div class="run-card-foot">
          <div class="port-btn-group">
            <button type="button" data-relay-dash-check="${escapeHtml(route.id)}">验真</button>
            <button type="button" data-relay-dash-export="${escapeHtml(route.id)}">二维码</button>
            <button type="button" data-copy="${escapeHtml(route.share_uri || "")}" data-copy-label="${escapeHtml(route.name)}">复制链接</button>
          </div>
          <div class="port-btn-group">
            <button type="button" data-go-relay="1">管理</button>
          </div>
        </div>
      </article>`;
  }).join("");

  const portCardsHtml = filteredPorts.map(([port, item]) => {
    const authority = proxyAuthority(port);
    const httpProxy = `http://${authority}/`;
    const socksProxy = `socks5://${authority}`;
    const curlCommand = `curl --proxy "http://${authority}/" https://ipv4.webshare.io`;
    const nodeLabel = item.node_name || item.node_tag || "-";
    const ipValue = item.exit_ip || item.latency?.exit_ip || localProxyCheckResults[String(port)]?.exit_ip || "-";
    const healthHtml = validatingPorts.has(String(port))
      ? '<span class="badge testing">验证中</span>'
      : latencyBarHtml(item.latency);
    const checkHtml = localProxyPortSummary(port) || "";
    return `
      <article class="run-card is-local">
        <div class="run-card-top">
          <button type="button" class="port-pill mono" data-copy="${escapeHtml(httpProxy)}" data-copy-label="HTTP 代理" title="点击复制 HTTP 代理：${escapeHtml(httpProxy)}">:${port}</button>
          <span class="run-kind-pill local">本地</span>
          ${protocolChip(item.type || "-")}
          ${healthHtml}
        </div>
        <div class="run-card-name" title="${escapeHtml(nodeLabel)}">${escapeHtml(nodeLabel)}</div>
        <div class="run-card-meta">
          <div class="run-card-meta-row">
            <span class="mono copyable port-ip-text" id="ip-${port}" data-copy="${escapeHtml(ipValue)}" data-copy-label="出口 IP">${escapeHtml(ipValue)}</span>
            <span id="geo-${port}" class="port-geo-line">${geoChipHtml(geoContextForPort(port, item))}</span>
          </div>
          ${checkHtml ? `<div class="run-card-meta-row">${checkHtml}</div>` : ""}
        </div>
        <div class="run-card-foot">
          <div class="port-btn-group">
            <button type="button" class="copy-command" data-copy="${escapeHtml(curlCommand)}" data-copy-label="curl 命令" title="${escapeHtml(curlCommand)}" aria-label="复制端口 ${port} 的 curl 验证命令">复制 curl</button>
            <button type="button" class="copy-command" data-copy="${escapeHtml(socksProxy)}" data-copy-label="标准 SOCKS5" title="复制 SOCKS5 代理 ${escapeHtml(socksProxy)}" aria-label="复制端口 ${port} 的 SOCKS5 代理">SOCKS</button>
          </div>
          <div class="port-btn-group">
            <button type="button" data-validate-port="${port}" title="验证端口 ${port}">验证</button>
            <button type="button" data-ip-port="${port}" title="查询端口 ${port} 出口 IP" aria-label="查询端口 ${port} 出口 IP">出口</button>
            <button type="button" class="btn-del-ghost" data-remove-port="${port}" title="移除端口 ${port} 映射" aria-label="移除端口 ${port} 映射">移除</button>
          </div>
        </div>
      </article>`;
  }).join("");

  const totalCount = relayRoutes.length + entries.length;
  const html = `
    <div class="run-ports-toolbar">
      <div class="run-filter-pills" role="group" aria-label="运行条目筛选">
        <button type="button" class="run-filter-pill ${runRuntimeKind === "all" ? "active" : ""}" data-run-kind="all">全部 (${totalCount})</button>
        ${hasRelays ? `<button type="button" class="run-filter-pill ${runRuntimeKind === "relay" ? "active" : ""}" data-run-kind="relay">链式中转 (${relayRoutes.length})</button>` : ""}
        ${hasPorts ? `<button type="button" class="run-filter-pill ${runRuntimeKind === "local" ? "active" : ""}" data-run-kind="local">本地端口 (${entries.length})</button>` : ""}
      </div>
      <label class="inline-field"><span class="sr-only">筛选运行条目</span><input type="search" class="run-search-input" data-run-search value="${escapeHtml(runRuntimeSearch)}" placeholder="筛选端口 / 名称 / IP"></label>
    </div>
    ${showRelaySection ? `
      <section class="run-section-block">
        <header class="run-section-title">
          <strong><span class="run-kind-pill relay">VPS 中转</span> 链式中转入口 (${filteredRelays.length})</strong>
          <button type="button" data-go-relay="1">前往管理中转</button>
        </header>
        ${filteredRelays.length ? `<div class="run-bento-grid">${relayCardsHtml}</div>` : `<div class="empty"><strong>没有匹配的链式中转</strong><span>更换筛选关键字后再试。</span></div>`}
      </section>
    ` : ""}
    ${showLocalSection ? `
      <section class="run-section-block">
        <header class="run-section-title">
          <strong><span class="run-kind-pill local">本地映射</span> 固定 SOCKS5 / HTTP 端口 (${filteredPorts.length})</strong>
          <button type="button" data-go-local="1">前往调整映射</button>
        </header>
        ${filteredPorts.length ? `<div class="run-bento-grid">${portCardsHtml}</div>` : `<div class="empty"><strong>没有匹配的本地端口</strong><span>更换筛选关键字后再试。</span></div>`}
      </section>
    ` : ""}`;

  // Skip identical re-renders when search input is focused or DOM matches
  if (html !== _portsTableHtml) {
    const searchActive = document.activeElement?.matches?.("[data-run-search]");
    _portsTableHtml = html;
    $("portsTable").innerHTML = html;
    if (searchActive) {
      const box = $("portsTable").querySelector("[data-run-search]");
      if (box) {
        box.focus();
        box.setSelectionRange(box.value.length, box.value.length);
      }
    }
  }
  renderValidationResults();
}

$("portsTable").addEventListener("input", (event) => {
  const input = event.target.closest("[data-run-search]");
  if (!input) return;
  runRuntimeSearch = input.value;
  renderPortsTable();
});

// Event delegation for ports table — avoids re-attaching listeners on every render
$("portsTable").addEventListener("click", async (event) => {
  const button = event.target.closest("button");
  if (!button) {
    const copyEl = event.target.closest("[data-copy]");
    if (copyEl) {
      copyText(copyEl.dataset.copy, copyEl.dataset.copyLabel || "内容");
    }
    return;
  }
  if (button.dataset.ipPort) {
    const port = button.dataset.ipPort;
    await runTask(`查询端口 ${port} 出口 IP`, async () => {
      const result = await request(`/api/ports/${port}/ip`);
      $("ip-" + port).textContent = result.exit_ip || result.error || "失败";
      const geoCell = $("geo-" + port);
      if (geoCell) {
        const compact = result.geoip_compact || geoIpCompact(result.geoip) || "-";
        const summary = result.geoip_summary || geoIpSummary(result.geoip) || compact;
        const code = String(result.geoip?.country_code || compact).slice(0, 2).toLowerCase();
        const flagCls = ["hk", "jp", "us", "tw", "sg", "de", "kr", "gb", "uk", "cn"].includes(code) ? code : "";
        geoCell.innerHTML = compact === "-"
          ? `<span class="badge idle">—</span>`
          : `<span class="geoip-chip" title="${escapeHtml(summary)}"><span class="flag ${flagCls}"></span>${escapeHtml(compact)}</span>`;
      }
      if (result.exit_ip) clearQuickResult();
      else showQuickResult(`端口 ${port}`, `失败：${result.error || "未知错误"}`, false);
      await refresh();
    });
  } else if (button.dataset.validatePort) {
    await runSinglePortValidation(Number(button.dataset.validatePort));
  } else if (button.dataset.removePort) {
    await removePortMapping(button.dataset.removePort);
  } else if (button.dataset.copy) {
    copyText(button.dataset.copy, button.dataset.copyLabel || "内容", button);
  } else if (button.dataset.runKind) {
    runRuntimeKind = button.dataset.runKind;
    renderPortsTable();
  } else if (button.dataset.relayDashExport) {
    const id = button.dataset.relayDashExport;
    runTask("生成节点二维码与配置", async () => {
      const data = await request(`/api/relay/routes/${encodeURIComponent(id)}/export`);
      _routeExportState = {
        routeId: id,
        data,
        tab: "uri",
        ruleMode: data.rule_mode || "cn_direct",
        qrMode: "install",
      };
      openRelayModal(`客户端导出 · ${data.route_name || id}`, "");
      renderRouteExportModalBody();
      return "节点导出详情已打开";
    });
  } else if (button.dataset.relayDashCheck) {
    const routeId = button.dataset.relayDashCheck;
    runTask("端到端验真", async () => {
      const res = await request(`/api/relay/routes/${encodeURIComponent(routeId)}/check-exit`, { method: "POST", body: "{}" });
      relayCheckResults[routeId] = res;
      renderPortsTable();
      renderRelayRouteTable();
      return res.alive ? `验真通过：${res.delay}ms · 出口 ${res.exit_ip || "-"}` : `验真失败：${res.error || "连接失败"}`;
    });
  } else if (button.dataset.goRelay) {
    activateTab("assign");
    activateAssignView("relay");
  } else if (button.dataset.goLocal) {
    activateTab("assign");
    activateAssignView("local");
  }
});

function renderLocalProxyCheckPorts() {
  const select = $("localProxyCheckPort");
  if (!select) return;
  const selected = select.value;
  const portEntries = Object.keys(ports).sort((left, right) => Number(left) - Number(right));
  select.innerHTML = portEntries.length
    ? portEntries.map((port) => `<option value="${escapeHtml(port)}">${escapeHtml(port)}</option>`).join("")
    : '<option value="">无端口</option>';
  if (selected && portEntries.includes(selected)) select.value = selected;
}


function renderLocalProxyCheckProgress(message = "", tone = "muted") {
  const box = $("localProxyCheckResult");
  if (!box) return;
  if (!message) {
    box.className = "tool-progress hidden";
    box.textContent = "";
    box.title = "";
    return;
  }
  box.className = `tool-progress ${tone}`;
  box.textContent = message;
  box.title = message;
}

function setCancelButton(id, visible) {
  const button = $(id);
  if (button) button.classList.toggle("hidden", !visible);
}

async function runLocalProxyCheckForPort(port) {
  localProxyCheckingPorts.add(String(port));
  renderPortsTable();
  
  try {
    const result = await request("/api/proxy-check", {
      method: "POST",
      body: JSON.stringify({ port: Number(port), timeout: 30 })
    });
    localProxyCheckResults[String(port)] = result;
    return result;
  } catch (error) {
    const result = {
      id: Number(port),
      score: 0,
      grade: "ERR",
      exit_ip: "",
      country: "",
      error: error.message,
      items: [{ target: "base_connectivity", status: "fail", message: error.message }]
    };
    localProxyCheckResults[String(port)] = result;
    return result;
  } finally {
    localProxyCheckingPorts.delete(String(port));
    renderPortsTable();
    
  }
}

async function runLocalProxyCheckForPorts(portList, concurrency = 3) {
  portList.forEach((port) => localProxyCheckingPorts.add(String(port)));
  renderPortsTable();
  
  const started = await request("/api/proxy-check/start", {
    method: "POST",
    body: JSON.stringify({ ports: portList.map(Number), timeout: 30, concurrency })
  });
  activeLocalProxyCheckJobId = started.id;
  setCancelButton("cancelLocalProxyCheckBtn", true);
  return pollLocalProxyCheckJob(started.id, portList);
}

async function pollLocalProxyCheckJob(jobId, portList) {
  let finalJob = null;
  try {
    for (;;) {
      const job = await requestJobWithRetry(`/api/proxy-check/jobs/${jobId}`);
      finalJob = job;
      Object.entries(job.results || {}).forEach(([port, result]) => {
        localProxyCheckResults[String(port)] = result;
        localProxyCheckingPorts.delete(String(port));
      });
      if (job.status === "done" || job.status === "error" || job.status === "canceled") {
        portList.forEach((port) => localProxyCheckingPorts.delete(String(port)));
      }
      renderPortsTable();

      renderLocalProxyCheckProgress(`检测中 ${job.completed}/${job.total}`);
      if (job.status === "done") break;
      if (job.status === "canceled") break;
      if (job.status === "error") {
        const message = job.error || "本地检测任务失败";
        renderLocalProxyCheckProgress(message, "bad");
        throw new Error(message);
      }
      await pollDelay(700);
    }
  } catch (error) {
    // Network drop / job error: release checking state so the UI can recover.
    portList.forEach((port) => localProxyCheckingPorts.delete(String(port)));
    activeLocalProxyCheckJobId = null;
    setCancelButton("cancelLocalProxyCheckBtn", false);
    renderPortsTable();
    throw error;
  }
  activeLocalProxyCheckJobId = null;
  setCancelButton("cancelLocalProxyCheckBtn", false);
  renderLocalProxyCheckProgress();
  const results = Object.values(finalJob?.results || {});
  return {
    passed: results.filter((result) => !localProxyCheckFailed(result)).length,
    failed: results.filter((result) => localProxyCheckFailed(result)).length
  };
}

function localProxyPortSummary(port) {
  if (localProxyCheckingPorts.has(String(port))) {
    return '<div class="proxy-admin-inline local"><span class="badge testing">本地检测中</span></div>';
  }
  const result = localProxyCheckResults[String(port)];
  if (!result) return "";
  const failed = localProxyCheckFailed(result);
  const items = result.items || [];
  const failedMessage = result.error || items.find((item) => item.status === "fail")?.message || "";
  const compactFailedMessage = compactCheckMessage(failedMessage || result.summary || "失败");
  const title = items
    .map((item) => `${item.target}: ${item.status} ${item.http_status || "-"} ${item.latency_ms || "-"}ms ${item.message || ""}`)
    .join("\n");
  const targetChips = items
    .filter((item) => item.target !== "base_connectivity")
    .slice(0, 4)
    .map((item) => `<b class="${escapeHtml(item.status || "err")}">${escapeHtml(shortTargetName(item.target))}</b>`)
    .join("");
  return `
    <div class="proxy-admin-inline local" title="${escapeHtml(title || failedMessage || result.summary || "")}">
      <span class="badge ${failed ? "bad" : "ok"}">本地 ${escapeHtml(result.grade || "-")} · ${escapeHtml(result.score ?? "-")}</span>
      ${failed ? `<span>${escapeHtml(compactFailedMessage)}</span>` : `
        <span class="proxy-admin-mini-targets">${targetChips}</span>
      `}
    </div>
  `;
}

function shortTargetName(target) {
  const names = {
    base_connectivity: "base",
    openai: "gpt",
    anthropic: "claude",
    gemini: "gemini"
  };
  return names[target] || target || "-";
}

function qualityFromResult(result) {
  if (!result) return { bucket: 1, gradeRank: 99, score: -1 };
  if (result?.grade === "ERR" || (result?.items || []).some((item) => item.status === "fail")) return { bucket: 2, gradeRank: 99, score: Number(result.score || 0) };
  const gradeOrder = { A: 0, B: 1, C: 2, D: 3, F: 4 };
  return {
    bucket: 0,
    gradeRank: gradeOrder[String(result.grade || "").toUpperCase()] ?? 50,
    score: Number(result.score || 0)
  };
}

function latencySortValue(latency) {
  const rank = !latency ? 2 : (latency.alive ? 0 : 1);
  const delay = latency?.delay ?? Number.MAX_SAFE_INTEGER;
  return { rank, delay };
}

function sortedPortEntries() {
  const hasLocalProxyResults = Object.keys(localProxyCheckResults).length > 0;
  return Object.entries(ports).sort(([leftPort, left], [rightPort, right]) => {
    if (hasLocalProxyResults) {
      const leftQuality = qualityFromResult(localProxyCheckResults[String(leftPort)]);
      const rightQuality = qualityFromResult(localProxyCheckResults[String(rightPort)]);
      if (leftQuality.bucket !== rightQuality.bucket) return leftQuality.bucket - rightQuality.bucket;
      if (leftQuality.gradeRank !== rightQuality.gradeRank) return leftQuality.gradeRank - rightQuality.gradeRank;
      if (leftQuality.score !== rightQuality.score) return rightQuality.score - leftQuality.score;
    }
    const leftLatency = latencySortValue(left.latency);
    const rightLatency = latencySortValue(right.latency);
    if (leftLatency.rank !== rightLatency.rank) return leftLatency.rank - rightLatency.rank;
    if (leftLatency.delay !== rightLatency.delay) return leftLatency.delay - rightLatency.delay;
    return Number(leftPort) - Number(rightPort);
  });
}

function showQuickResult(title, body, ok = true) {
  const box = $("quickResult");
  box.className = `quick-result ${ok ? "ok" : "bad"}`;
  box.innerHTML = `<strong>${escapeHtml(title)}</strong><span>${escapeHtml(body)}</span>`;
}

function clearQuickResult() {
  const box = $("quickResult");
  if (!box) return;
  box.className = "quick-result hidden";
  box.innerHTML = "";
}

async function copyText(text, label = "内容", triggerBtn = null) {
  if (!text) {
    showNotice(`没有可复制的${label}`, "bad");
    return;
  }
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
    } else {
      const textarea = document.createElement("textarea");
      textarea.value = text;
      textarea.setAttribute("readonly", "");
      textarea.style.position = "fixed";
      textarea.style.left = "-9999px";
      document.body.appendChild(textarea);
      textarea.select();
      document.execCommand("copy");
      textarea.remove();
    }
    showNotice(`已复制 ${label}`, "ok");
    if (triggerBtn && triggerBtn.isConnected) {
      const orig = triggerBtn.dataset.origLabel || triggerBtn.textContent;
      triggerBtn.dataset.origLabel = orig;
      triggerBtn.textContent = "已复制 ✓";
      clearTimeout(Number(triggerBtn.dataset.copyTimer || 0));
      triggerBtn.dataset.copyTimer = String(setTimeout(() => {
        if (triggerBtn.isConnected) triggerBtn.textContent = triggerBtn.dataset.origLabel || orig;
      }, 1400));
    }
  } catch (error) {
    showNotice(`复制失败：${error.message || "浏览器拒绝访问剪贴板"}`, "bad");
  }
}

function renderValidationResults() {
  const entries = Object.entries(validationDetails || {});
  if (!entries.length) {
    $("validationResults").innerHTML = "";
    return;
  }
  $("validationResults").innerHTML = entries.map(([port, detail]) => `
    <article class="validation-card">
      <header>
        <strong>端口 ${port}</strong>
        <span class="mono">${escapeHtml(detail.exit_ip || "-")}</span>
        <button data-remove-port="${port}">移除映射</button>
      </header>
      <div class="validation-chips">${(detail.targets || []).map((target) => `
        <span class="target-chip ${target.ok ? "ok" : "bad"}" title="${escapeHtml(target.error || target.body_preview || "")}">
          ${escapeHtml(compactUrl(target.url))}
          <b>${target.ok ? "成功" : "失败"}</b>
          <small>${escapeHtml(target.ok ? `${target.status_code || "-"} · ${target.elapsed_ms || "-"}ms` : compactCheckMessage(target.error || target.body_preview || "失败"))}</small>
        </span>
      `).join("")}</div>
    </article>
  `).join("");
  document.querySelectorAll("#validationResults [data-remove-port]").forEach((button) => {
    button.addEventListener("click", async () => {
      await removePortMapping(button.dataset.removePort);
    });
  });
}

function shortAssetVersion(version) {
  const text = String(version || "");
  const withoutDate = text.replace(/^\d{8}-/, "");
  return withoutDate || text || "-";
}

function renderSingBoxInfo(info) {
  const current = info.current_version ? `v${info.current_version}` : "未安装";
  const latest = info.latest_version ? ` · 最新 v${info.latest_version}` : "";
  const backup = info.backup_version ? ` · 备份 v${info.backup_version}` : "";
  const platform = `${info.platform || "-"}/${info.architecture || "-"}`;
  const summaryText = `${current}${latest}${backup} · ${platform}`;
  const summaryEl = $("singBoxVersionSummary");
  summaryEl.textContent = summaryText;
  summaryEl.title = info.path ? `${summaryText}\n${info.path}` : summaryText;
  $("updateSingBoxBtn").disabled = !info.managed || !info.update_available;
  $("rollbackSingBoxBtn").disabled = !info.rollback_available;
}

async function loadSingBoxInfo(checkLatest = false) {
  const info = await request(`/api/engine/version?check_latest=${checkLatest ? "true" : "false"}`);
  singBoxInfoLoaded = true;
  renderSingBoxInfo(info);
  return info;
}

function formatTraffic(value) {
  const amount = Number(value || 0);
  const units = ["B", "KB", "MB", "GB", "TB"];
  let unit = 0;
  let display = amount;
  while (display >= 1024 && unit < units.length - 1) {
    display /= 1024;
    unit += 1;
  }
  return `${display >= 100 || unit === 0 ? Math.round(display) : display.toFixed(1)} ${units[unit]}`;
}

function formatTrafficRate(value) {
  return `${formatTraffic(value)}/s`;
}

function aggregateTrafficSeries(rawSeries = [], range = "24h") {
  if (!Array.isArray(rawSeries) || !rawSeries.length) {
    return { bins: [], stepSec: 60 };
  }
  const sorted = [...rawSeries]
    .map((item) => ({
      t: Number(item.bucket_start || 0),
      download: Math.max(0, Number(item.download || 0)),
      upload: Math.max(0, Number(item.upload || 0)),
    }))
    .filter((item) => item.t > 0)
    .sort((a, b) => a.t - b.t);
  if (!sorted.length) return { bins: [], stepSec: 60 };

  const firstT = sorted[0].t;
  const lastT = sorted[sorted.length - 1].t;
  const spanSec = Math.max(0, lastT - firstT);

  let stepSec = 60;
  if (range === "30d") stepSec = spanSec > 3 * 86400 ? 12 * 3600 : (spanSec > 6 * 3600 ? 3600 : 300);
  else if (range === "7d") stepSec = spanSec > 86400 ? 3 * 3600 : (spanSec > 3 * 3600 ? 1800 : 300);
  else if (range === "24h") stepSec = spanSec > 4 * 3600 ? 1800 : (spanSec > 3600 ? 300 : 60);
  else stepSec = spanSec > 1800 ? 120 : 60;

  const map = new Map();
  for (const item of sorted) {
    const key = item.t - (item.t % stepSec);
    const cur = map.get(key) || { bucket_start: key, bucket_end: key + stepSec, download: 0, upload: 0 };
    cur.download += item.download;
    cur.upload += item.upload;
    map.set(key, cur);
  }

  const startKey = firstT - (firstT % stepSec);
  const endKey = lastT - (lastT % stepSec);
  const maxBins = 96;
  const expectedBins = Math.floor((endKey - startKey) / stepSec) + 1;
  if (expectedBins > maxBins) {
    const scale = Math.ceil(expectedBins / 64);
    const biggerStep = stepSec * scale;
    const coarse = new Map();
    for (const item of sorted) {
      const key = item.t - (item.t % biggerStep);
      const cur = coarse.get(key) || { bucket_start: key, bucket_end: key + biggerStep, download: 0, upload: 0 };
      cur.download += item.download;
      cur.upload += item.upload;
      coarse.set(key, cur);
    }
    stepSec = biggerStep;
    map.clear();
    coarse.forEach((v, k) => map.set(k, v));
  }

  const alignedStart = firstT - (firstT % stepSec);
  const alignedEnd = lastT - (lastT % stepSec);
  const bins = [];
  for (let ts = alignedStart; ts <= alignedEnd; ts += stepSec) {
    bins.push(map.get(ts) || { bucket_start: ts, bucket_end: ts + stepSec, download: 0, upload: 0 });
  }
  return { bins, stepSec };
}

function trafficChartGeometry(bins, maxValue, width = 660, height = 184) {
  const padL = 8;
  const padR = 56;
  const padT = 18;
  const padB = 26;
  const plotW = Math.max(40, width - padL - padR);
  const plotH = Math.max(40, height - padT - padB);
  const baseY = padT + plotH;
  const toPoints = (key) => bins.map((item, idx) => ({
    x: bins.length === 1 ? padL + plotW / 2 : padL + (idx / (bins.length - 1)) * plotW,
    y: baseY - (Math.min(maxValue, Number(item[key] || 0)) / maxValue) * plotH,
  }));
  return { padL, padR, padT, padB, plotW, plotH, baseY, downPts: toPoints("download"), upPts: toPoints("upload") };
}

// Fritsch-Carlson monotone cubic spline: silky smooth and never dips below baseline or overshoots peaks.
function monotoneTrafficPath(points) {
  const n = points.length;
  if (!n) return "";
  if (n === 1) return `M${points[0].x.toFixed(1)},${points[0].y.toFixed(1)}`;
  if (n === 2) return `M${points[0].x.toFixed(1)},${points[0].y.toFixed(1)} L${points[1].x.toFixed(1)},${points[1].y.toFixed(1)}`;
  const d = [];
  const dx = [];
  for (let i = 0; i < n - 1; i += 1) {
    const h = Math.max(0.0001, points[i + 1].x - points[i].x);
    dx.push(h);
    d.push((points[i + 1].y - points[i].y) / h);
  }
  const m = new Array(n).fill(0);
  m[0] = d[0];
  m[n - 1] = d[n - 2];
  for (let i = 1; i < n - 1; i += 1) {
    if (d[i - 1] * d[i] <= 0) m[i] = 0;
    else m[i] = (d[i - 1] + d[i]) / 2;
  }
  for (let i = 0; i < n - 1; i += 1) {
    if (Math.abs(d[i]) < 1e-6) {
      m[i] = 0;
      m[i + 1] = 0;
      continue;
    }
    const a = m[i] / d[i];
    const b = m[i + 1] / d[i];
    const s = a * a + b * b;
    if (s > 9) {
      const t = 3 / Math.sqrt(s);
      m[i] = t * a * d[i];
      m[i + 1] = t * b * d[i];
    }
  }
  let path = `M${points[0].x.toFixed(1)},${points[0].y.toFixed(1)}`;
  for (let i = 0; i < n - 1; i += 1) {
    const h = dx[i] / 3;
    const c1x = points[i].x + h;
    const c1y = points[i].y + m[i] * h;
    const c2x = points[i + 1].x - h;
    const c2y = points[i + 1].y - m[i + 1] * h;
    path += ` C${c1x.toFixed(1)},${c1y.toFixed(1)} ${c2x.toFixed(1)},${c2y.toFixed(1)} ${points[i + 1].x.toFixed(1)},${points[i + 1].y.toFixed(1)}`;
  }
  return path;
}

function trafficPoints(values, key, maxValue, width = 620, height = 150) {
  const plotBottom = height - 26;
  const plotSpan = Math.max(20, height - 38);
  return values.map((item, index) => ({
    x: values.length === 1 ? width / 2 : (index / (values.length - 1)) * width,
    y: plotBottom - ((Number(item[key] || 0) / maxValue) * plotSpan)
  }));
}

let _trafficChartSeries = [];
let _trafficChartGeom = null;
let _trafficChartStepSec = 60;
let _selectedTrafficId = "";

function formatCompactTime(epochSeconds) {
  const num = Number(epochSeconds || 0);
  if (!num) return "—";
  const d = new Date(num * 1000);
  const now = new Date();
  const diffSec = Math.max(0, Math.floor((now.getTime() - d.getTime()) / 1000));
  if (diffSec < 90) return "刚刚";
  if (diffSec < 3600) return `${Math.floor(diffSec / 60)} 分钟前`;
  const sameDay = d.getFullYear() === now.getFullYear() && d.getMonth() === now.getMonth() && d.getDate() === now.getDate();
  if (sameDay) return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  return `${d.getMonth() + 1}/${d.getDate()} ${d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`;
}

function formatStepLabel(stepSec) {
  if (stepSec >= 3600) return `每 ${Math.round(stepSec / 3600)} 小时`;
  return `每 ${Math.max(1, Math.round(stepSec / 60))} 分钟`;
}

function formatAxisTick(epochSeconds, range) {
  const d = new Date(Number(epochSeconds) * 1000);
  if (range === "7d" || range === "30d") {
    return `${d.getMonth() + 1}/${d.getDate()} ${String(d.getHours()).padStart(2, "0")}:00`;
  }
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

function renderTrafficChart(series = []) {
  const chart = $("trafficChart");
  if (!chart) return;
  const { bins, stepSec } = aggregateTrafficSeries(series, trafficRange);
  _trafficChartSeries = bins;
  _trafficChartStepSec = stepSec;
  if (!bins.length) {
    _trafficChartGeom = null;
    if ($("trafficChartSummary")) $("trafficChartSummary").textContent = `暂无采样 · ${trafficRange}`;
    chart.innerHTML = `<div class="empty"><strong>暂无流量数据</strong><span>启动引擎并产生代理连接后，每 3 秒实时聚合一次吞吐趋势。</span></div>`;
    return;
  }
  const hasTraffic = bins.some((item) => item.download > 0 || item.upload > 0);
  const peakDown = Math.max(0, ...bins.map((item) => item.download));
  const peakUp = Math.max(0, ...bins.map((item) => item.upload));
  const maxValue = Math.max(1, peakDown, peakUp);
  const geom = trafficChartGeometry(bins, maxValue, 660, 184);
  _trafficChartGeom = geom;

  if ($("trafficChartSummary")) {
    const peakText = hasTraffic ? ` · 峰值 ${formatTraffic(Math.max(peakDown, peakUp))}` : "";
    $("trafficChartSummary").textContent = `${bins.length} 时段 (${formatStepLabel(stepSec)})${peakText}`;
  }

  const downloadPath = monotoneTrafficPath(geom.downPts);
  const uploadPath = monotoneTrafficPath(geom.upPts);
  const downloadArea = bins.length > 1
    ? `${downloadPath} L${geom.downPts.at(-1).x.toFixed(1)},${geom.baseY.toFixed(1)} L${geom.downPts[0].x.toFixed(1)},${geom.baseY.toFixed(1)} Z`
    : "";
  const uploadArea = bins.length > 1
    ? `${uploadPath} L${geom.upPts.at(-1).x.toFixed(1)},${geom.baseY.toFixed(1)} L${geom.upPts[0].x.toFixed(1)},${geom.baseY.toFixed(1)} Z`
    : "";
  const first = new Date(bins[0].bucket_start * 1000).toLocaleString();
  const last = new Date(bins[bins.length - 1].bucket_start * 1000).toLocaleString();

  const tickIndices = bins.length === 1
    ? [0]
    : bins.length <= 4
      ? [0, bins.length - 1]
      : [0, Math.floor((bins.length - 1) * 0.33), Math.floor((bins.length - 1) * 0.66), bins.length - 1];
  const axisHtml = tickIndices.map((idx, pos) => {
    const x = geom.downPts[idx].x;
    const anchor = tickIndices.length === 1 ? "middle" : pos === 0 ? "start" : pos === tickIndices.length - 1 ? "end" : "middle";
    return `<text x="${x.toFixed(1)}" y="${(geom.baseY + 17).toFixed(1)}" text-anchor="${anchor}">${escapeHtml(formatAxisTick(bins[idx].bucket_start, trafficRange))}</text>`;
  }).join("");

  const midY = geom.padT + geom.plotH / 2;
  const gridRight = geom.padL + geom.plotW;
  const yTopLabel = hasTraffic ? formatTraffic(maxValue) : "0 B";
  const yMidLabel = hasTraffic ? formatTraffic(maxValue / 2) : "";
  const singleDots = bins.length === 1
    ? `<circle cx="${geom.downPts[0].x.toFixed(1)}" cy="${geom.downPts[0].y.toFixed(1)}" r="4.5" fill="var(--chart-down)"/><circle cx="${geom.upPts[0].x.toFixed(1)}" cy="${geom.upPts[0].y.toFixed(1)}" r="3.5" fill="var(--chart-up)"/>`
    : "";

  chart.innerHTML = `<svg viewBox="0 0 660 184" preserveAspectRatio="none" role="img" aria-labelledby="trafficChartTitle trafficChartDesc">
    <title id="trafficChartTitle">流量趋势</title>
    <desc id="trafficChartDesc">范围从 ${escapeHtml(first)} 到 ${escapeHtml(last)}。下载总量 ${formatTraffic(bins.reduce((sum, item) => sum + item.download, 0))}，上传总量 ${formatTraffic(bins.reduce((sum, item) => sum + item.upload, 0))}。</desc>
    <defs>
      <linearGradient id="ppmDownGrad" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="var(--chart-down)" stop-opacity="0.24"/>
        <stop offset="100%" stop-color="var(--chart-down)" stop-opacity="0.01"/>
      </linearGradient>
      <linearGradient id="ppmUpGrad" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="var(--chart-up)" stop-opacity="0.18"/>
        <stop offset="100%" stop-color="var(--chart-up)" stop-opacity="0.01"/>
      </linearGradient>
    </defs>
    <g class="traffic-grid">
      <path d="M${geom.padL} ${geom.padT}H${gridRight}M${geom.padL} ${midY.toFixed(1)}H${gridRight}" stroke-dasharray="3 3"/>
      <path d="M${geom.padL} ${geom.baseY}H${gridRight}" class="traffic-baseline"/>
    </g>
    <g class="traffic-axis">
      <text x="${(gridRight + 6).toFixed(1)}" y="${(geom.padT + 3).toFixed(1)}" text-anchor="start">${escapeHtml(yTopLabel)}</text>
      ${yMidLabel ? `<text x="${(gridRight + 6).toFixed(1)}" y="${(midY + 3).toFixed(1)}" text-anchor="start">${escapeHtml(yMidLabel)}</text>` : ""}
      <text x="${(gridRight + 6).toFixed(1)}" y="${(geom.baseY + 3).toFixed(1)}" text-anchor="start">0 B</text>
    </g>
    ${downloadArea ? `<path class="traffic-area download" d="${downloadArea}" style="fill:url(#ppmDownGrad)"/>` : ""}
    ${uploadArea ? `<path class="traffic-area upload" d="${uploadArea}" style="fill:url(#ppmUpGrad)"/>` : ""}
    <path class="traffic-line download" d="${downloadPath}"/>
    <path class="traffic-line upload" d="${uploadPath}"/>
    ${singleDots}
    <line class="traffic-crosshair hidden" x1="0" y1="${geom.padT}" x2="0" y2="${geom.baseY}"/>
    <circle class="traffic-hover-dot download hidden" cx="0" cy="0" r="4"/>
    <circle class="traffic-hover-dot upload hidden" cx="0" cy="0" r="3.5"/>
    <g class="traffic-axis">${axisHtml}</g>
  </svg>
  <div class="traffic-chart-tip hidden" aria-hidden="true"></div>`;
}

function renderTrafficDonut(items = []) {
  const box = $("trafficDonut");
  const meta = $("trafficDonutMeta");
  if (!box) return;
  const palette = ["#199e70", "#3987e5", "#7c6ee6", "#c98500", "#94a3b8"];
  const ranked = [...items]
    .map((item) => ({
      id: String(item.entity_id || ""),
      label: item.name && item.name !== item.entity_id ? item.name : (trafficEntityType === "port" ? `:${item.entity_id}` : String(item.entity_id || "-")),
      bytes: Number(item.download || 0) + Number(item.upload || 0)
    }))
    .filter((row) => row.bytes > 0)
    .sort((a, b) => b.bytes - a.bytes);
  const total = ranked.reduce((sum, row) => sum + row.bytes, 0);
  if (meta) {
    meta.textContent = total > 0 ? `${ranked.length} 活跃 / 共 ${items.length}` : `共 ${items.length} · 待流量`;
  }
  if (!total) {
    box.innerHTML = `
      <div class="donut-empty">
        <svg viewBox="0 0 100 100" class="donut-svg" aria-hidden="true">
          <circle cx="50" cy="50" r="38" fill="none" stroke="var(--soft-hover)" stroke-width="11"/>
          <text x="50" y="49" text-anchor="middle" class="donut-total">0 B</text>
          <text x="50" y="63" text-anchor="middle" class="donut-sub">等待流量</text>
        </svg>
        <p class="muted">当前时间窗内暂无流量分布，开启引擎并产生连接后自动绘制。</p>
      </div>`;
    return;
  }
  const top = ranked.slice(0, 4);
  const restBytes = ranked.slice(4).reduce((sum, row) => sum + row.bytes, 0);
  if (restBytes > 0) top.push({ id: "", label: "其他", bytes: restBytes });
  const r = 38;
  const circ = 2 * Math.PI * r;
  const gap = top.length > 1 ? 1.8 : 0;
  let offset = 0;
  const arcs = top.map((seg, idx) => {
    const frac = seg.bytes / total;
    const rawLen = frac * circ;
    const len = Math.max(2, rawLen - gap);
    const dashOffset = -offset;
    offset += rawLen;
    return `<circle cx="50" cy="50" r="${r}" fill="none" stroke="${palette[idx % palette.length]}" stroke-width="11" stroke-dasharray="${len.toFixed(2)} ${(circ - len).toFixed(2)}" stroke-dashoffset="${dashOffset.toFixed(2)}" transform="rotate(-90 50 50)"/>`;
  }).join("");
  box.innerHTML = `
    <div class="donut-layout">
      <svg viewBox="0 0 100 100" class="donut-svg" role="img" aria-label="流量分布环形图">
        <circle cx="50" cy="50" r="${r}" fill="none" stroke="var(--soft)" stroke-width="11"/>
        ${arcs}
        <text x="50" y="48" text-anchor="middle" class="donut-total">${escapeHtml(formatTraffic(total))}</text>
        <text x="50" y="62" text-anchor="middle" class="donut-sub">总吞吐</text>
      </svg>
      <ul class="traffic-donut-legend">${top.map((seg, idx) => {
        const pct = (seg.bytes / total) * 100;
        const pctText = pct < 1 ? "<1%" : `${Math.round(pct)}%`;
        const clickable = seg.id ? ` data-traffic-detail="${escapeHtml(seg.id)}" class="legend-clickable"` : "";
        return `<li${clickable}><i style="background:${palette[idx % palette.length]}"></i><span class="legend-name" title="${escapeHtml(seg.label)}">${escapeHtml(seg.label)}</span><b class="mono">${pctText}</b><small class="mono">${escapeHtml(formatTraffic(seg.bytes))}</small></li>`;
      }).join("")}</ul>
    </div>`;
}

const TRAFFIC_EVENT_META = {
  subscription_migrate: { label: "订阅迁移", tone: "info" },
  pool_created: { label: "新建节点池", tone: "ok" },
  pool_updated: { label: "更新节点池", tone: "info" },
  pool_deleted: { label: "删除节点池", tone: "warn" },
  pool_enabled: { label: "启用节点池", tone: "ok" },
  pool_disabled: { label: "停用节点池", tone: "idle" },
  pool_advanced: { label: "轮询切换", tone: "info" },
  pool_member_state: { label: "成员状态", tone: "info" },
};

function formatTrafficEventMessage(rawMsg) {
  const text = String(rawMsg || "-");
  return text
    .replace(/\s*\(node-[a-z0-9_-]+\s*->\s*node-[a-z0-9_-]+\)/gi, "")
    .replace(/^Created pool\s+/i, "创建节点池 ")
    .replace(/^Updated pool\s+/i, "更新节点池 ")
    .replace(/^Deleted pool\s+/i, "删除节点池 ")
    .replace(/^Enabled pool\s+/i, "启用节点池 ")
    .replace(/^Disabled pool\s+/i, "停用节点池 ")
    .replace(/^Advanced next selection for\s+/i, "切换下一出口：")
    .trim();
}

function renderTrafficEvents(items = []) {
  const target = $("trafficEvents");
  if (!target) return;
  target.innerHTML = items.length
    ? items.slice(0, 6).map((item) => {
      const meta = TRAFFIC_EVENT_META[item.event_type] || { label: item.event_type || "运行事件", tone: "idle" };
      const cleanMsg = formatTrafficEventMessage(item.message);
      return `<article class="traffic-event-item">
        <div class="traffic-event-top">
          <span class="traffic-event-badge tone-${meta.tone}">${escapeHtml(meta.label)}</span>
          <small class="mono">${escapeHtml(formatCompactTime(item.created_at))}</small>
        </div>
        <p title="${escapeHtml(item.message || "")}">${escapeHtml(cleanMsg)}</p>
      </article>`;
    }).join("")
    : `<div class="traffic-events-ok"><i aria-hidden="true"></i><span>运行平稳 · 暂无节点池或订阅变更事件</span></div>`;
}

function trafficEntityLabel(type) {
  if (type === "port") return "端口";
  if (type === "relay") return "链式中转";
  if (type === "pool") return "节点池";
  return "节点";
}

let trafficIdleExpanded = false;

function renderTrafficTable(items = []) {
  const target = $("trafficTable");
  if (!target) return;
  const search = trafficSearchQuery.trim().toLowerCase();
  const filtered = items.filter((item) => `${item.entity_id || ""} ${item.name || ""} ${item.port || ""} ${item.protocol || ""} ${item.target_label || ""}`.toLowerCase().includes(search));
  if (!filtered.length) {
    target.innerHTML = `<div class="empty"><strong>暂无${trafficEntityLabel(trafficEntityType)}流量</strong><span>${trafficEntityType === "relay" ? "启用链式中转并开启引擎产生请求后自动采集流量。" : "等待对应实体产生连接流量，或调整上方维度与筛选条件。"}</span></div>`;
    return;
  }
  const activeItems = [];
  const idleItems = [];
  filtered.forEach((item) => {
    const total = Number(item.download || 0) + Number(item.upload || 0);
    const act = statusSnapshot.running ? Number(item.active || 0) : 0;
    if (total > 0 || act > 0) activeItems.push(item);
    else idleItems.push(item);
  });
  activeItems.sort((a, b) => (Number(b.download || 0) + Number(b.upload || 0)) - (Number(a.download || 0) + Number(a.upload || 0)) || Number(b.active || 0) - Number(a.active || 0));

  const visibleActive = activeItems.slice(0, trafficDisplayLimit);
  const idlePreviewLimit = search ? idleItems.length : (activeItems.length > 0 ? 0 : 8);
  const showAllIdle = trafficIdleExpanded || idleItems.length <= idlePreviewLimit;
  const visibleIdle = showAllIdle ? idleItems : idleItems.slice(0, idlePreviewLimit);
  const maxTotal = Math.max(1, ...visibleActive.map((item) => Number(item.download || 0) + Number(item.upload || 0)));

  const displayParts = (item) => {
    const id = String(item.entity_id || "");
    const name = String(item.name || "");
    const hasDistinctName = Boolean(name && name !== id);
    const portBadge = trafficEntityType === "port"
      ? `:${id}`
      : item.port
        ? `:${item.port}`
        : "";
    const protoHtml = trafficEntityType === "relay" && item.protocol ? protocolChip(item.protocol) : "";
    const title = hasDistinctName ? name : (trafficEntityType === "port" ? `端口 ${id}` : id);
    const subtitle = trafficEntityType === "relay" && item.target_label ? `→ ${item.target_label}` : "";
    return { id, portBadge, protoHtml, title, subtitle, hasDistinctName };
  };

  const activeHtml = visibleActive.length ? `
    <div class="traffic-rank-list">${visibleActive.map((item) => {
      const { id, portBadge, protoHtml, title, subtitle, hasDistinctName } = displayParts(item);
      const down = Number(item.download || 0);
      const up = Number(item.upload || 0);
      const total = down + up;
      const barPct = total > 0 ? Math.max(3, Math.round((total / maxTotal) * 100)) : 0;
      const downShare = total > 0 ? Math.round((down / total) * 100) : 100;
      const actCount = statusSnapshot.running ? Number(item.active || 0) : 0;
      const selected = _selectedTrafficId === id ? " is-selected" : "";
      const timeText = item.last_activity ? formatCompactTime(item.last_activity) : (actCount > 0 ? "连接中" : "—");
      return `
        <button type="button" class="traffic-rank-row${selected}" data-traffic-detail="${escapeHtml(id)}">
          <div class="rank-row-main">
            <div class="rank-row-titleline">
              ${protoHtml}
              ${portBadge ? `<span class="rank-id-pill mono">${escapeHtml(portBadge)}</span>` : ""}
              <span class="rank-row-name" title="${escapeHtml(hasDistinctName ? `${title} (${id})` : title)}">${escapeHtml(title)}</span>
              ${actCount > 0 ? `<span class="rank-active-pill">${actCount} 连接</span>` : ""}
            </div>
            <div class="rank-row-subline">
              ${subtitle ? `<span class="rank-row-target" title="${escapeHtml(subtitle)}">${escapeHtml(subtitle)}</span>` : ""}
              <small class="rank-row-time mono">${escapeHtml(timeText)}</small>
            </div>
          </div>
          <div class="rank-row-metrics">
            <div class="rank-row-bytes mono">
              <span class="b-down">↓ ${escapeHtml(formatTraffic(down))}</span>
              <span class="b-up">↑ ${escapeHtml(formatTraffic(up))}</span>
            </div>
            <div class="traffic-dual-bar" aria-hidden="true">
              <span class="dual-fill" style="width:${barPct}%">
                <i class="seg-down" style="width:${downShare}%"></i><i class="seg-up" style="width:${100 - downShare}%"></i>
              </span>
            </div>
          </div>
          <span class="rank-row-chev" aria-hidden="true">›</span>
        </button>`;
    }).join("")}</div>` : "";

  const hiddenIdleCount = Math.max(0, idleItems.length - visibleIdle.length);
  const idleToggleBtn = (!search && idleItems.length > idlePreviewLimit)
    ? `<button type="button" class="traffic-idle-toggle" data-traffic-idle-toggle>${showAllIdle ? "收起空闲" : (activeItems.length > 0 ? `查看空闲 (${idleItems.length})` : `展开全部 (${idleItems.length})`)}</button>`
    : "";

  const idleHtml = idleItems.length ? `
    <div class="traffic-idle-section">
      <header class="traffic-idle-head">
        <strong>${visibleActive.length ? `空闲${trafficEntityLabel(trafficEntityType)} (${idleItems.length})` : `当前时间窗暂无流量 (${idleItems.length})`}</strong>
        <div class="traffic-idle-actions">
          ${visibleIdle.length ? `<span class="muted">${hiddenIdleCount ? `已折叠 ${hiddenIdleCount} 项` : "点击查看明细"}</span>` : ""}
          ${idleToggleBtn}
        </div>
      </header>
      ${visibleIdle.length ? `<div class="traffic-idle-grid">${visibleIdle.map((item) => {
        const { id, portBadge, title, hasDistinctName } = displayParts(item);
        const selected = _selectedTrafficId === id ? " is-selected" : "";
        const protoLabel = trafficEntityType === "relay" && item.protocol ? `${String(item.protocol).toUpperCase()} ` : "";
        const subLeft = `${protoLabel}${portBadge}`.trim();
        const statusText = item.enabled === false ? "已停用" : "无流量";
        return `
          <button type="button" class="traffic-idle-chip${selected}${item.enabled === false ? " is-disabled" : ""}" data-traffic-detail="${escapeHtml(id)}" title="${escapeHtml(hasDistinctName ? `${title} (${id})` : title)}">
            <div class="idle-chip-top">
              <span class="idle-chip-name">${escapeHtml(trafficEntityType === "port" && !hasDistinctName ? portBadge : title)}</span>
              <span class="idle-chip-bytes mono">${statusText}</span>
            </div>
            <div class="idle-chip-sub mono">${escapeHtml(subLeft || "待流量")}</div>
          </button>`;
      }).join("")}</div>` : ""}
    </div>` : "";

  const moreHtml = activeItems.length > trafficDisplayLimit
    ? `<div class="traffic-table-more"><span>活跃条目显示前 ${trafficDisplayLimit} / ${activeItems.length} 条</span><button type="button" data-traffic-show-more>展开全部</button></div>`
    : "";

  target.innerHTML = `${activeHtml}${idleHtml}${moreHtml}`;
}

async function openTrafficDetail(entityId) {
  _selectedTrafficId = String(entityId || "");
  document.querySelectorAll("#trafficTable [data-traffic-detail]").forEach((el) => {
    el.classList.toggle("is-selected", el.dataset.trafficDetail === _selectedTrafficId);
  });
  const target = $("trafficDetail");
  target.classList.remove("hidden");
  target.innerHTML = `<div class="traffic-drawer-head"><strong>正在读取详情…</strong><button type="button" data-close-traffic-detail>关闭</button></div>`;
  try {
    const detail = await request(`/api/traffic/entities/${encodeURIComponent(trafficEntityType)}/${encodeURIComponent(entityId)}?range=${trafficRange}`);
    const { bins: s } = aggregateTrafficSeries(detail.series || [], trafficRange);
    const maxV = Math.max(1, ...s.flatMap((pt) => [Number(pt.download || 0), Number(pt.upload || 0)]));
    let sparkHtml = `<div class="traffic-drawer-empty muted">${s.length ? "暂无波动记录" : "当前时间窗无历史流量"}</div>`;
    if (s.length >= 2) {
      const dPts = trafficPoints(s, "download", maxV, 260, 58).map((p) => ({ x: p.x, y: p.y + 8 }));
      const uPts = trafficPoints(s, "upload", maxV, 260, 58).map((p) => ({ x: p.x, y: p.y + 8 }));
      sparkHtml = `<svg viewBox="0 0 260 58" preserveAspectRatio="none" class="traffic-drawer-mini-svg" aria-hidden="true"><path d="${monotoneTrafficPath(dPts)}" fill="none" stroke="var(--chart-down)" stroke-width="2" stroke-linecap="round"/><path d="${monotoneTrafficPath(uPts)}" fill="none" stroke="var(--chart-up)" stroke-width="1.6" stroke-linecap="round" opacity="0.85"/></svg>`;
    }
    const matchedRow = trafficEntities.find((row) => String(row.entity_id || "") === String(entityId));
    const drawerTitle = matchedRow?.name && matchedRow.name !== entityId ? matchedRow.name : (trafficEntityType === "port" ? `:${entityId}` : entityId);
    target.innerHTML = `
      <div class="traffic-drawer-head">
        <div><strong>${escapeHtml(drawerTitle)}</strong><span>${trafficEntityLabel(trafficEntityType)}明细 (${escapeHtml(trafficRange)})</span></div>
        <button type="button" data-close-traffic-detail>关闭</button>
      </div>
      <div class="traffic-drawer-kpis">
        <span>下载 <b>${escapeHtml(formatTraffic(detail.download))}</b></span>
        <span>上传 <b>${escapeHtml(formatTraffic(detail.upload))}</b></span>
        ${matchedRow?.active ? `<span>实时 <b>${Number(matchedRow.active)} 连接</b></span>` : ""}
      </div>
      <div class="traffic-drawer-chart">${sparkHtml}</div>`;
  } catch (error) {
    target.innerHTML = `<div class="traffic-drawer-head"><strong>详情不可用</strong><button type="button" data-close-traffic-detail>关闭</button></div><p>${escapeHtml(error.message)}</p>`;
  }
}

function nextFreePoolPort(startPort = 8201) {
  const used = new Set([
    ...Object.keys(ports || {}).map(Number),
    ...pools.map((p) => Number(p.listen_port)),
    ...relayListeners.map((l) => Number(l.listen_port)),
  ]);
  let candidate = Math.max(1024, Number(startPort) || 8201);
  while (used.has(candidate) && candidate < 65535) candidate += 1;
  return candidate;
}

function nextDefaultPoolName() {
  const existing = new Set(pools.map((p) => p.name));
  for (let i = 1; i <= 99; i += 1) {
    const candidate = `轮询池 ${i}`;
    if (!existing.has(candidate)) return candidate;
  }
  return `轮询池 ${pools.length + 1}`;
}

function renderPools() {
  const list = $("poolList");
  const routerNotice = $("poolRouterNotice");
  if (!list || !routerNotice) return;
  const router = statusSnapshot.pool_router || {};
  $("createPoolBtn").disabled = !router.available;
  $("createPoolBtn").title = router.available ? "" : "先运行安装脚本构建 Pool Router";
  routerNotice.className = `pool-router-notice ${router.available ? (router.running ? "ok" : "warn") : "bad"}`;
  routerNotice.textContent = router.available
    ? (router.running ? `Pool Router 运行中（共 ${pools.length} 个节点池，支持加权轮询与连接级无损切换）。` : `Pool Router 已就绪（共 ${pools.length} 个节点池）；启用节点池并开启引擎后即对外提供服务。`)
    : "Pool Router 未安装：固定端口仍可使用；节点池需要安装脚本构建 Go Router。";
  if (!pools.length) {
    list.innerHTML = `<div class="empty"><strong>还没有节点池</strong><span>点击右上角「+ 新建节点池」，系统会自动推荐空闲端口并精选健康节点。</span></div>`;
    return;
  }
  list.innerHTML = pools.map((pool) => {
    const active = pool.members.filter((member) => member.enabled && !member.draining).length;
    const healthy = pool.members.filter((member) => member.enabled && !member.draining && member.alive !== false).length;
    const preview = pool.members.slice(0, 8);
    const remaining = pool.members.length - preview.length;
    const policy = pool.policy === "time_window" ? `固定 ${pool.rotation_interval_seconds || 600}s 窗口` : pool.policy === "weighted_round_robin" ? "加权轮询" : "逐连接轮询";
    const switchLabel = `${pool.enabled ? "停用" : "启用"}节点池 ${pool.name}`;
    return `<article class="pool-card" data-enabled="${pool.enabled ? "true" : "false"}">
      <header>
        <div class="pool-card-title">
          <strong title="${escapeHtml(pool.name)}">${escapeHtml(pool.name)}</strong>
          <span class="pool-port-badge mono">:${pool.listen_port}</span>
          <span class="pool-policy-pill">${escapeHtml(policy)}</span>
        </div>
        <button type="button" class="pool-toggle ${pool.enabled ? "on" : ""}" role="switch" aria-checked="${pool.enabled ? "true" : "false"}" aria-label="${escapeHtml(switchLabel)}" title="${escapeHtml(switchLabel)}" data-pool-toggle="${escapeHtml(pool.id)}"><span class="pool-toggle-knob" aria-hidden="true"></span></button>
      </header>
      <div class="pool-card-meta">
        <span class="mono">${escapeHtml(pool.http_proxy || `:${pool.listen_port}`)}</span>
        <b>${healthy}/${active} 可用 · 共 ${pool.members.length} 成员</b>
      </div>
      <div class="pool-member-chips">${preview.map((member) => `<span class="${member.draining ? "draining" : member.alive === false ? "unhealthy" : ""}">${escapeHtml(member.node_name || member.node_tag)} ×${member.weight}${member.draining ? " · 排空" : ""}</span>`).join("")}${remaining ? `<span class="member-overflow">+ ${remaining} 个成员</span>` : ""}</div>
      <footer>
        <button type="button" data-copy="${escapeHtml(pool.http_proxy)}" data-copy-label="节点池 HTTP 地址">复制 HTTP</button>
        <button type="button" data-copy="${escapeHtml(pool.socks5_proxy)}" data-copy-label="节点池 SOCKS5 地址">复制 SOCKS5</button>
        <button type="button" data-pool-advance="${escapeHtml(pool.id)}">切换下一节点</button>
        <button type="button" data-pool-edit="${escapeHtml(pool.id)}">编辑</button>
        <button type="button" class="danger-soft" data-pool-delete="${escapeHtml(pool.id)}">删除</button>
      </footer>
    </article>`;
  }).join("");
}

function poolUpdatePayload(pool, enabled = pool.enabled) {
  return {
    name: pool.name,
    listen_port: Number(pool.listen_port),
    policy: pool.policy,
    rotation_interval_seconds: Number(pool.rotation_interval_seconds || 600),
    enabled,
    members: (pool.members || []).map((member) => ({
      node_tag: member.node_tag,
      weight: Number(member.weight || 1),
      enabled: member.enabled !== false,
      draining: Boolean(member.draining)
    }))
  };
}

function renderPoolPolicyHint() {
  const policy = $("poolPolicy")?.value || "weighted_round_robin";
  const isWindow = policy === "time_window";
  $("poolRotationIntervalField")?.classList.toggle("hidden", !isWindow);
  const hint = isWindow
    ? "窗口内的所有新连接复用同一出口；窗口结束或成员拨号失败后才切换。已建立连接始终保持原出口。"
    : policy === "round_robin"
      ? "每条新的 TCP 代理连接按成员顺序切换；连接建立后不会中途换 IP。"
      : "每条新的 TCP 代理连接按权重选择成员；连接建立后不会中途换 IP。";
  $("poolPolicyHint").textContent = hint;
}

function setPoolPortHint(text = "", tone = "muted") {
  const el = $("poolPortHint");
  const input = $("poolPort");
  if (el) {
    el.textContent = text;
    el.className = `pool-port-hint ${tone}`;
  }
  if (input) {
    input.classList.toggle("port-busy", tone === "bad");
  }
}

async function checkPoolPortInput() {
  const seq = ++_poolPortCheckSeq;
  const raw = ($("poolPort")?.value || "").trim();
  if (!raw) {
    setPoolPortHint("请输入 1024-65535 端口", "warn");
    return false;
  }
  const port = Number(raw);
  if (!Number.isInteger(port) || port < 1024 || port > 65535) {
    setPoolPortHint("端口范围须在 1024-65535", "bad");
    return false;
  }
  const editingId = $("poolId")?.value || "";
  const editingPool = editingId ? pools.find((p) => p.id === editingId) : null;
  if (editingPool && Number(editingPool.listen_port) === port) {
    setPoolPortHint("当前节点池正在使用此端口", "ok");
    return true;
  }
  const otherPool = pools.find((p) => p.id !== editingId && Number(p.listen_port) === port);
  if (otherPool) {
    setPoolPortHint(`已被节点池「${otherPool.name}」占用`, "bad");
    return false;
  }
  if (ports && ports[String(port)]) {
    setPoolPortHint("已被本地端口映射占用", "bad");
    return false;
  }
  const relayHit = relayListeners.find((l) => Number(l.listen_port) === port);
  if (relayHit) {
    setPoolPortHint(`已被中转入口「${relayHit.name}」占用`, "bad");
    return false;
  }
  setPoolPortHint("检测端口可用性…", "muted");
  try {
    const res = await request("/api/ports/check", {
      method: "POST",
      body: JSON.stringify({ ports: [port], ignore_ports: [] }),
    });
    if (seq !== _poolPortCheckSeq) return true;
    const info = res.ports?.[String(port)];
    if (info && !info.available) {
      setPoolPortHint(info.label || "端口不可用", "bad");
      return false;
    }
    setPoolPortHint("端口可用", "ok");
    return true;
  } catch {
    if (seq === _poolPortCheckSeq) setPoolPortHint("", "muted");
    return true;
  }
}

async function applySuggestedPoolPort(startPort = 8201) {
  const localFallback = nextFreePoolPort(startPort);
  $("poolPort").value = String(localFallback);
  try {
    const res = await request(`/api/pools/suggest-port?start_port=${encodeURIComponent(startPort)}`);
    if (res?.port) {
      $("poolPort").value = String(res.port);
      setPoolPortHint("已自动分配空闲端口", "ok");
      return res.port;
    }
  } catch {
    await checkPoolPortInput();
  }
  return localFallback;
}

function openPoolEditor(pool = null) {
  $("poolEditor").classList.remove("hidden");
  $("poolEditorTitle").textContent = pool ? `编辑节点池 · ${pool.name}` : "新建节点池";
  $("poolId").value = pool?.id || "";
  $("poolName").value = pool?.name || nextDefaultPoolName();
  $("poolPolicy").value = pool?.policy || "weighted_round_robin";
  $("poolRotationInterval").value = pool?.rotation_interval_seconds || 600;
  $("poolEnabled").checked = pool?.enabled ?? true;
  const selected = new Map((pool?.members || []).map((member) => [member.node_tag, member]));
  let initialAlivePick = new Set();
  if (!pool) {
    const aliveSorted = nodes
      .filter((n) => n.latency?.alive)
      .sort((a, b) => Number(a.latency?.delay ?? 99999) - Number(b.latency?.delay ?? 99999));
    initialAlivePick = new Set(aliveSorted.slice(0, 10).map((n) => n.tag));
  }
  poolEditorMembers = new Map(nodes.map((node) => {
    const member = selected.get(node.tag);
    return [node.tag, {
      enabled: pool ? Boolean(member) : initialAlivePick.has(node.tag),
      weight: member?.weight || 1,
      draining: Boolean(member?.draining)
    }];
  }));
  poolMemberSearchQuery = "";
  poolMemberGroupFilter = "";
  renderPoolPolicyHint();
  renderPoolMembers(true);
  if (pool) {
    $("poolPort").value = String(pool.listen_port);
    setPoolPortHint("当前节点池正在使用此端口", "ok");
  } else {
    applySuggestedPoolPort(8201);
  }
  $("poolEditor").scrollIntoView({ behavior: "smooth", block: "nearest" });
}

function hidePoolEditor() {
  $("poolEditor").classList.add("hidden");
  poolEditorMembers = new Map();
  poolMemberSearchQuery = "";
  poolMemberGroupFilter = "";
  setPoolPortHint("", "muted");
}

function poolEditorVisibleNodes() {
  let list = nodes;
  if (poolMemberGroupFilter) {
    const grp = nodeGroups.find((g) => g.id === poolMemberGroupFilter);
    const allowed = new Set(grp?.node_tags || []);
    list = list.filter((node) => allowed.has(node.tag));
  }
  const query = poolMemberSearchQuery.trim().toLowerCase();
  if (!query) return list;
  return list.filter((node) => {
    const status = node.latency?.alive ? "可用" : node.latency?.alive === false ? "不可用" : "未测速";
    return `${node.name} ${node.type} ${node.tag} ${status} ${node.latency?.exit_ip || ""}`.toLowerCase().includes(query);
  });
}

function syncPoolEditorMembers() {
  document.querySelectorAll("[data-pool-member]").forEach((input) => {
    const member = poolEditorMembers.get(input.dataset.poolMember);
    if (member) member.enabled = input.checked;
  });
  document.querySelectorAll("[data-pool-weight]").forEach((input) => {
    const member = poolEditorMembers.get(input.dataset.poolWeight);
    if (member) member.weight = Math.max(1, Math.min(100, Number(input.value) || 1));
  });
  document.querySelectorAll("[data-pool-draining]").forEach((input) => {
    const member = poolEditorMembers.get(input.dataset.poolDraining);
    if (member) member.draining = input.checked;
  });
}

function updatePoolMemberSummaryUi() {
  const selectedCount = [...poolEditorMembers.values()].filter((member) => member.enabled).length;
  const counter = document.querySelector("#poolMembers [data-pool-member-count]");
  if (counter) counter.textContent = `已选 ${selectedCount} / ${nodes.length}`;
  const statusEl = $("poolEditorStatusHint");
  if (statusEl) {
    if (selectedCount === 0) {
      statusEl.textContent = "请至少选择 1 个节点作为池成员";
      statusEl.className = "pool-editor-hint warn";
    } else if (selectedCount > 30) {
      statusEl.textContent = `已选 ${selectedCount} 个成员（成员较多会略微拉长重载时间，建议按需精选 5–20 个）`;
      statusEl.className = "pool-editor-hint warn";
    } else {
      statusEl.textContent = `已精选 ${selectedCount} 个成员，可快速生效`;
      statusEl.className = "pool-editor-hint muted";
    }
  }
}

function renderPoolMemberRowsHtml() {
  const visible = poolEditorVisibleNodes();
  return visible.map((node) => {
    const member = poolEditorMembers.get(node.tag) || { enabled: false, weight: 1, draining: false };
    const state = node.latency?.alive
      ? (node.latency.delay ? `可用 · ${node.latency.delay}ms` : "可用")
      : node.latency?.alive === false
        ? "不可用"
        : "未测速";
    const stateCls = node.latency?.alive ? "ok" : node.latency?.alive === false ? "bad" : "";
    const disabled = member.enabled ? "" : "disabled";
    return `<div class="pool-member-row" data-enabled="${member.enabled ? "true" : "false"}"><label class="pool-member-check"><input type="checkbox" data-pool-member="${escapeHtml(node.tag)}" ${member.enabled ? "checked" : ""}><span>${escapeHtml(node.name)}</span></label><small class="pool-member-state ${stateCls}">${escapeHtml(node.type)} · ${state}</small><label class="pool-weight-box"><span>权重</span><input type="number" data-pool-weight="${escapeHtml(node.tag)}" value="${member.weight}" min="1" max="100" aria-label="${escapeHtml(node.name)} 权重" ${disabled}></label><label class="pool-drain-toggle"><input type="checkbox" data-pool-draining="${escapeHtml(node.tag)}" ${member.draining ? "checked" : ""} ${disabled}>排空</label></div>`;
  }).join("") || `<div class="empty"><strong>没有匹配的节点</strong><span>更换筛选条件或分组后再试。</span></div>`;
}

function renderPoolMembers(rebuildShell = false) {
  const target = $("poolMembers");
  if (!target) return;
  if (!nodes.length) {
    target.innerHTML = `<div class="empty"><strong>没有可用节点</strong><span>请先到「节点」页导入节点。</span></div>`;
    return;
  }
  const existingList = target.querySelector("[data-pool-member-list]");
  if (!rebuildShell && existingList) {
    existingList.innerHTML = renderPoolMemberRowsHtml();
    updatePoolMemberSummaryUi();
    return;
  }
  const groupOpts = [
    `<option value="">全部分组 (${nodes.length})</option>`,
    ...nodeGroups.map((g) => `<option value="${escapeHtml(g.id)}" ${g.id === poolMemberGroupFilter ? "selected" : ""}>${escapeHtml(g.name)} (${g.node_count})</option>`)
  ].join("");
  target.innerHTML = `
    <div class="pool-members-head">
      <h3>成员与权重</h3>
      <span data-pool-member-count aria-live="polite">已选 0 / ${nodes.length}</span>
      <select class="pool-member-group-select" data-pool-member-group aria-label="按分组筛选成员">${groupOpts}</select>
      <label class="pool-member-search"><span class="sr-only">筛选节点池成员</span><input data-pool-member-search type="search" value="${escapeHtml(poolMemberSearchQuery)}" placeholder="搜索成员名称 / 协议 / IP…"></label>
      <div class="pool-member-actions">
        <button type="button" data-pool-members-action="add-top10">优选 Top 10</button>
        <button type="button" data-pool-members-action="add-healthy">当前可用</button>
        <button type="button" data-pool-members-action="select-visible">全选当前</button>
        <button type="button" data-pool-members-action="clear">清空</button>
      </div>
    </div>
    <div class="pool-member-list" data-pool-member-list>${renderPoolMemberRowsHtml()}</div>`;
  updatePoolMemberSummaryUi();
}

function syncTrafficEntityButtons() {
  document.querySelectorAll(".traffic-entity").forEach((item) => {
    item.classList.toggle("active", item.dataset.entity === trafficEntityType);
  });
}

async function refreshTraffic() {
  if (!_trafficEntityUserPicked) {
    const hasPorts = Object.keys(ports || {}).length > 0;
    const hasRelays = relayRoutes.length > 0;
    const hasPools = pools.length > 0;
    if (!hasPorts && hasRelays && trafficEntityType === "port") {
      trafficEntityType = "relay";
      syncTrafficEntityButtons();
    } else if (!hasPorts && !hasRelays && hasPools && trafficEntityType === "port") {
      trafficEntityType = "pool";
      syncTrafficEntityButtons();
    }
  }
  const seq = ++_trafficReqSeq;
  try {
    const [overview, entityData, eventData] = await Promise.all([
      request(`/api/traffic/overview?range=${trafficRange}`),
      request(`/api/traffic/entities?type=${trafficEntityType}&range=${trafficRange}`),
      request("/api/traffic/events?limit=6")
    ]);
    if (seq !== _trafficReqSeq) return;
    animateNumber($("trafficDownload"), Number(overview.download || 0), formatTraffic);
    animateNumber($("trafficUpload"), Number(overview.upload || 0), formatTraffic);
    $("trafficDownloadRate").textContent = statusSnapshot.running ? `实时 ${formatTrafficRate(overview.download_rate)}` : "引擎已停止";
    $("trafficDownloadRate").classList.toggle("is-live", Boolean(statusSnapshot.running && Number(overview.download_rate || 0) > 0));
    $("trafficUploadRate").textContent = statusSnapshot.running ? `实时 ${formatTrafficRate(overview.upload_rate)}` : "引擎已停止";
    $("trafficUploadRate").classList.toggle("is-live", Boolean(statusSnapshot.running && Number(overview.upload_rate || 0) > 0));
    const activeCount = statusSnapshot.running ? Number(overview.active || 0) : 0;
    animateNumber($("trafficActive"), activeCount, (val) => String(Math.round(val)));
    const router = overview.router || {};
    const hasRelay = relayRoutes.some((r) => r.enabled);
    const hasLocal = Object.keys(ports).length > 0 || pools.some((p) => p.enabled);
    const relayOnlyActive = statusSnapshot.running && hasRelay && !hasLocal;
    $("trafficRouterState").textContent = !statusSnapshot.running
      ? "等待引擎启动"
      : relayOnlyActive
        ? "Clash API 中转采样"
        : (router.running && hasRelay)
          ? "Router + Clash 双路"
          : router.running
            ? "Pool Router 采样"
            : "Clash API 采样";
    const attention = Number(Boolean(statusSnapshot.running && !relayOnlyActive && hasLocal && router.available && !router.running));
    $("trafficAttention").textContent = attention ? `${attention} 项需关注` : (statusSnapshot.running ? "正常" : "已暂停");
    setTone("trafficAttention", attention ? "warn" : (statusSnapshot.running ? "ok" : "idle"));
    if ($("trafficSampleHint")) {
      $("trafficSampleHint").textContent = overview.active_peak ? `窗内峰值 ${overview.active_peak} 连接` : "每 3 秒采样";
    }
    renderTrafficChart(overview.series || []);
    trafficEntities = entityData.items || [];
    renderTrafficDonut(trafficEntities);
    renderTrafficEvents(eventData.items || []);
    renderTrafficTable(trafficEntities);
  } catch (error) {
    if (seq !== _trafficReqSeq) return;
    $("trafficChart").innerHTML = `<div class="empty"><strong>监控暂不可用</strong><span>${escapeHtml(error.message)}</span></div>`;
  }
}

function nodeWorkspaceQuery() {
  const params = new URLSearchParams({
    page: String(nodePagination.page || 1),
    page_size: String(nodePagination.page_size || 50),
    sort: nodeSortMode || "quality"
  });
  if (activeNodeGroupId) params.set("group_id", activeNodeGroupId);
  if (nodeStatusFilter !== "all") params.set("status", nodeStatusFilter);
  if (nodeSearchQuery.trim()) params.set("query", nodeSearchQuery.trim());
  return params.toString();
}

let _nodeWorkspaceReqSeq = 0;

async function refreshNodeWorkspace() {
  const seq = ++_nodeWorkspaceReqSeq;
  const data = await request(`/api/nodes?${nodeWorkspaceQuery()}`);
  // A newer request superseded this one; drop the stale response.
  if (seq !== _nodeWorkspaceReqSeq) return;
  nodePageItems = data.nodes || [];
  nodePagination = { ...nodePagination, ...(data.pagination || {}) };
  renderNodeGroups();
  renderNodeTable();
}

function activeTabId() {
  return document.querySelector(".panel.active")?.id || localStorage.getItem(ACTIVE_TAB_KEY) || "monitor";
}

function markAllTabsDirty() {
  dirtyTabs.add("monitor");
  dirtyTabs.add("test");
  dirtyTabs.add("assign");
  dirtyTabs.add("dashboard");
}

async function renderTabPanel(tabId) {
  dirtyTabs.delete(tabId);
  if (tabId === "test") {
    renderSubscription(statusSnapshot.subscription);
    renderNodeGroups();
    renderNodeTable();
    scheduleIndicatorSync();
    return;
  }
  if (tabId === "assign") {
    renderAssignTable();
    renderRelayWorkspace();
    scheduleIndicatorSync();
    return;
  }
  if (tabId === "dashboard") {
    renderLocalProxyCheckPorts();
    renderPortsTable();
    renderPools();
    scheduleIndicatorSync();
    if (!singBoxInfoLoaded) {
      loadSingBoxInfo(false).catch((error) => {
        const el = $("singBoxVersionSummary");
        if (el) {
          el.textContent = `检测失败：${error.message}`;
          el.title = `检测失败：${error.message}`;
        }
      });
    }
    return;
  }
  if (tabId === "monitor") {
    await refreshTraffic();
    scheduleIndicatorSync();
  }
}

async function refresh() {
  const snap = await request(`/api/bootstrap?${nodeWorkspaceQuery()}`);
  statusSnapshot = snap.status || {};
  nodes = snap.nodes?.nodes || [];
  ports = snap.ports?.ports || {};
  if (Object.keys(ports).length > 0) {
    autoSelectAliveForAssign = false;
  }
  clearPortAvailabilityCache();
  localProxyCheckResults = snap.ports?.local_proxy_checks || {};
  pools = snap.pools?.pools || [];
  relayTlsProfiles = snap.relay?.tls_profiles || [];
  relayListeners = snap.relay?.listeners || [];
  relayRoutes = snap.relay?.routes || [];
  nodeGroups = snap.groups?.groups || [];
  subscriptionSources = snap.subscriptions?.sources || [];
  nodePageItems = snap.node_page?.nodes || [];
  nodePagination = { ...nodePagination, ...(snap.node_page?.pagination || {}) };
  _nodeTableFingerprint = "";
  _bootstrapped = true;
  renderSummary();
  markAllTabsDirty();
  if (!localStorage.getItem(ASSIGN_VIEW_KEY)) {
    const preferRelay = (relayRoutes.length > 0 || relayListeners.length > 0) && Object.keys(ports).length === 0;
    activateAssignView(preferRelay ? "relay" : "local", false);
  }
  if (!localStorage.getItem(ACTIVE_TAB_KEY) && !nodes.length && !Object.keys(ports).length && !relayRoutes.length && !pools.length) {
    activateTab("test", false);
  }
  await renderTabPanel(activeTabId());
}

async function refreshRelayScoped() {
  const [status, tlsData, listenerData, routeData] = await Promise.all([
    request("/api/status"),
    request("/api/relay/tls-profiles"),
    request("/api/relay/listeners"),
    request("/api/relay/routes")
  ]);
  statusSnapshot = status;
  relayTlsProfiles = tlsData.profiles || [];
  relayListeners = listenerData.listeners || [];
  relayRoutes = routeData.routes || [];
  renderSummary();
  dirtyTabs.add("dashboard");
  if (activeTabId() === "assign") {
    dirtyTabs.delete("assign");
    renderRelayWorkspace();
  } else {
    dirtyTabs.add("assign");
  }
}

async function refreshPoolsScoped() {
  const [status, poolData] = await Promise.all([
    request("/api/status"),
    request("/api/pools")
  ]);
  statusSnapshot = status;
  pools = poolData.pools || [];
  renderSummary();
  dirtyTabs.add("assign");
  if (activeTabId() === "dashboard") {
    dirtyTabs.delete("dashboard");
    renderPools();
  } else {
    dirtyTabs.add("dashboard");
  }
}

async function refreshStatusOnly() {
  statusSnapshot = await request("/api/status");
  renderSummary();
  if (activeTabId() === "assign") renderRelayStatusBar();
  else dirtyTabs.add("assign");
  if (activeTabId() === "monitor") await refreshTraffic();
  else dirtyTabs.add("monitor");
}

const _runningTaskLabels = new Set();

async function runTask(label, task) {
  // Guard against double-clicks: the same action must not run concurrently.
  if (_runningTaskLabels.has(label)) {
    showNotice(`「${label}」正在执行中，请稍候`, "info");
    return;
  }
  _runningTaskLabels.add(label);
  showNotice(`${label}...`);
  try {
    const message = await task();
    showNotice(message || `${label}完成`, "ok");
  } catch (error) {
    showNotice(error.message, "bad");
  } finally {
    _runningTaskLabels.delete(label);
  }
}

function confirmDialog({ title = "确认操作", message = "", confirmLabel = "确认", danger = false } = {}) {
  return new Promise((resolve) => {
    const html = `
      <div class="relay-confirm-box">
        <p>${escapeHtml(message)}</p>
        <div class="modal-actions">
          <button type="button" data-confirm-choice="cancel">取消</button>
          <button type="button" class="${danger ? "danger-soft" : "primary"}" data-confirm-choice="ok">${escapeHtml(confirmLabel)}</button>
        </div>
      </div>
    `;
    openRelayModal(title, html, {
      initialFocusSelector: danger ? '[data-confirm-choice="cancel"]' : '[data-confirm-choice="ok"]'
    });
    _activeConfirmResolver = resolve;
  });
}

async function confirmTask(label, message, task, options = {}) {
  const ok = await confirmDialog({
    title: label,
    message,
    confirmLabel: options.confirmLabel || "确认执行",
    danger: options.danger !== false
  });
  if (!ok) return;
  await runTask(label, task);
}

async function runNodeTest(pruneSameIp, overrideTags = null) {
  let tags = overrideTags || selectedNodeTags();
  if (!tags.length && !overrideTags && nodePageItems.length) {
    tags = nodePageItems.map((node) => node.tag);
  }
  if (!tags.length) {
    if (!nodes.length) {
      $("import").open = true;
      setTimeout(() => $("urlInput")?.focus(), 20);
      showNotice("请先导入订阅或粘贴节点链接", "info");
      return;
    }
    showNotice("没有需要测速的节点", "ok");
    return;
  }
  const targetUrls = selectedNodeTestUrls();
  testingTags = new Set(tags);
  nodeTestProgress = { completed: 0, total: tags.length };
  renderNodeTable();
  showNotice(targetUrls?.length ? `已开始测速目标：${targetUrls.join("，")}` : `已开始测速默认目标：${DEFAULT_VALIDATION_URLS[0]}`);
  try {
    const started = await request("/api/test/start", {
      method: "POST",
      body: JSON.stringify({ node_tags: tags, prune_same_ip: pruneSameIp, include_geoip: Boolean($("nodeTestGeo")?.checked), target_urls: targetUrls })
    });
    activeNodeTestJobId = started.id;
    nodeTestRevision = Number(started.revision || 0);
    setCancelButton("cancelNodeTestBtn", true);
    await pollTestJob(started.id);
  } catch (error) {
    activeNodeTestJobId = null;
    setCancelButton("cancelNodeTestBtn", false);
    testingTags.clear();
    nodeTestProgress = null;
    renderNodeTable();
    showNotice(error.message, "bad");
  }
}

function selectedNodeTestUrls() {
  const urls = Array.from(document.querySelectorAll(".node-target-check:checked"))
    .map((option) => option.value)
    .filter(Boolean);
  const custom = $("nodeTestUrl").value.trim();
  if (custom) urls.push(custom);
  return urls.length ? Array.from(new Set(urls)) : null;
}

async function pollTestJob(jobId) {
  while (true) {
    const job = await requestJobWithRetry(`/api/test/jobs/${jobId}?since=${nodeTestRevision}`);
    const updatedTags = [];
    Object.entries(job.results || {}).forEach(([tag, result]) => {
      updateNodeLatency(tag, result);
      testingTags.delete(tag);
      updatedTags.push(tag);
    });
    nodeTestRevision = Number(job.revision || nodeTestRevision);
    nodeTestProgress = { completed: job.completed, total: job.total };
    if ($("test")?.classList.contains("active") && nodeWorkspaceView === "nodes") {
      if (updatedTags.length) {
        updatedTags.forEach(patchNodeElement);
        _nodeTableFingerprint = "";
      }
      renderNodeTestOverview();
    } else {
      dirtyTabs.add("test");
    }
    if ($("assign")?.classList.contains("active")) renderAssignTable();
    else dirtyTabs.add("assign");
    if (job.status === "done") {
      testingTags.clear();
      nodeTestProgress = null;
      activeNodeTestJobId = null;
      nodeTestRevision = 0;
      setCancelButton("cancelNodeTestBtn", false);
      await refresh();
      const removed = job.removed?.length ? `；已去重：${job.removed.join("；")}` : "";
      showNotice(`测速完成：${job.completed}/${job.total}${removed}`, "ok");
      return;
    }
    if (job.status === "canceled") {
      testingTags.clear();
      nodeTestProgress = null;
      activeNodeTestJobId = null;
      nodeTestRevision = 0;
      setCancelButton("cancelNodeTestBtn", false);
      renderNodeTable();
      showNotice(`测速已取消：${job.completed}/${job.total}`, "bad");
      return;
    }
    if (job.status === "error") {
      testingTags.clear();
      nodeTestProgress = null;
      activeNodeTestJobId = null;
      nodeTestRevision = 0;
      setCancelButton("cancelNodeTestBtn", false);
      renderNodeTable();
      showNotice(job.error || "测速失败", "bad");
      return;
    }
    await pollDelay(500);
  }
}
function selectedNodeTags() {
  return nodePageItems.filter((node) => selectedNodePageTags.has(node.tag)).map((node) => node.tag);
}

function workspaceNodeTags() {
  const group = activeNodeGroupId ? nodeGroups.find((item) => item.id === activeNodeGroupId) : null;
  const candidates = group ? nodes.filter((node) => group.node_tags.includes(node.tag)) : nodes;
  return candidates
    .filter((node) => {
      if (nodeStatusFilter === "alive") return Boolean(node.latency?.alive);
      if (nodeStatusFilter === "failed") return Boolean(node.latency && !node.latency.alive);
      if (nodeStatusFilter === "untested") return !node.latency;
      return true;
    })
    .filter((node) => {
      const query = nodeSearchQuery.trim().toLowerCase();
      return !query || `${node.name} ${node.tag} ${node.type} ${node.server}`.toLowerCase().includes(query);
    })
    .map((node) => node.tag);
}

function collectMappings() {
  const entries = [];
  document.querySelectorAll(".assign-check").forEach((box) => {
    if (!box.checked) return;
    const tag = box.dataset.tag;
    const port = document.querySelector(`[data-port-for="${CSS.escape(tag)}"]`).value;
    if (port) entries.push([String(port), tag]);
  });
  const mappings = {};
  entries
    .sort(([leftPort], [rightPort]) => Number(leftPort) - Number(rightPort))
    .forEach(([port, tag]) => {
      mappings[port] = tag;
    });
  return mappings;
}

async function saveMappings(mappings) {
  const result = await request("/api/assign", { method: "PUT", body: JSON.stringify({ mappings }) });
  // Server state is now the source of truth; stale drafts and availability
  // cache would otherwise shadow freshly saved/released ports on re-render.
  autoSelectAliveForAssign = false;
  clearAssignDrafts();
  clearPortAvailabilityCache();
  return result;
}

function compactPortMappings(startPort) {
  const entries = Object.entries(ports)
    .sort(([leftPort], [rightPort]) => Number(leftPort) - Number(rightPort));
  const mappings = {};
  entries.forEach(([, item], index) => {
    mappings[String(startPort + index)] = item.node_tag;
  });
  return mappings;
}

async function assertCompactPortsAvailable(mappings) {
  clearPortAvailabilityCache();
  const currentPorts = Object.keys(ports).map(Number);
  const targetPorts = Object.keys(mappings).map(Number);
  const checked = await request("/api/ports/check", {
    method: "POST",
    body: JSON.stringify({ ports: targetPorts, ignore_ports: currentPorts })
  });
  const checkedPorts = Object.entries(checked.ports || {}).map(([port, item]) => ({
    port: Number(port),
    ...item
  }));
  const blocked = checkedPorts.filter((item) => !item.available);
  if (blocked.length) {
    const detail = blocked
      .slice(0, 6)
      .map((item) => `${item.port} ${item.label || item.reason || "不可用"}`)
      .join("，");
    throw new Error(`目标端口不可用：${detail}`);
  }
}

async function removePortMapping(port) {
  await runTask(`释放端口 ${port}`, async () => {
    const mappings = {};
    let removedTag = null;
    Object.entries(ports).forEach(([existingPort, item]) => {
      if (String(existingPort) === String(port)) {
        removedTag = item.node_tag;
      } else {
        mappings[existingPort] = item.node_tag;
      }
    });
    const result = await saveMappings(mappings);
    if (removedTag) {
      assignDraftPorts.delete(removedTag);
      assignDraftChecks.set(removedTag, false);
    }
    delete ports[String(port)];
    delete validationDetails[String(port)];
    validatingPorts.delete(String(port));
    await refresh();
    if (result.engine_restarted) return `端口 ${port} 已释放，已自动重启引擎`;
    if (result.engine_stopped) return `端口 ${port} 已释放，已停止引擎`;
    return `端口 ${port} 已释放`;
  });
}

function validationUrls() {
  const custom = $("customTestUrl").value.trim();
  if (custom) return [custom];
  return DEFAULT_VALIDATION_URLS;
}

function activeValidationUrl() {
  return $("customTestUrl").value.trim() || DEFAULT_VALIDATION_URLS[0];
}

async function runSinglePortValidation(port) {
  showQuickResult(`端口 ${port}`, "验证中...");
  validatingPorts = new Set([String(port)]);
  renderPortsTable();
  try {
    const result = await request("/api/test-ports", {
      method: "POST",
      body: JSON.stringify({ ports: [port], urls: validationUrls() })
    });
    applyPortValidationResults(result);
    validatingPorts.delete(String(port));
    renderPortsTable();
    renderValidationResults();
    clearQuickResult();
  } catch (error) {
    validatingPorts.delete(String(port));
    renderPortsTable();
    showQuickResult(`端口 ${port}`, error.message, false);
  }
}

function applyPortValidationResults(result) {
  validationDetails = { ...validationDetails, ...(result.details || {}) };
  Object.entries(result.results || {}).forEach(([tag, latency]) => {
    const entry = Object.values(ports).find((item) => item.node_tag === tag);
    if (entry) entry.latency = latency;
  });
  Object.entries(result.details || {}).forEach(([port, detail]) => {
    validatingPorts.delete(String(port));
    if (ports[port] && detail.exit_ip) ports[port].exit_ip = detail.exit_ip;
    if (ports[port] && detail.geoip) ports[port].geoip = detail.geoip;
  });
}

async function runAllPortValidation() {
  setPortValidationRunning(true);
  try {
    validationDetails = {};
    renderValidationResults();
    validatingPorts = new Set(Object.keys(ports));
    renderPortsTable();
    const urls = validationUrls();
    showQuickResult("验证全部端口", `验证中；目标：${urls.join("，")}；进度 0/${Object.keys(ports).length}`);
    const started = await request("/api/test-ports/start", {
      method: "POST",
      body: JSON.stringify({ urls })
    });
    activePortValidationJobId = started.id;
    setCancelButton("cancelPortValidationBtn", true);
    await pollPortTestJob(started.id, urls);
  } finally {
    activePortValidationJobId = null;
    setCancelButton("cancelPortValidationBtn", false);
    setPortValidationRunning(false);
  }
}

async function pollPortTestJob(jobId, urls) {
  while (true) {
    const job = await requestJobWithRetry(`/api/test-ports/jobs/${jobId}`);
    applyPortValidationResults(job);
    renderPortsTable();
    renderValidationResults();
    showQuickResult("验证全部端口", `验证中；目标：${urls.join("，")}；进度 ${job.completed}/${job.total}`);
    if (job.status === "done") {
      validatingPorts.clear();
      renderPortsTable();
      renderValidationResults();
      clearQuickResult();
      return;
    }
    if (job.status === "canceled") {
      validatingPorts.clear();
      renderPortsTable();
      renderValidationResults();
      showQuickResult("验证全部端口", `已取消；完成 ${job.completed}/${job.total}`, false);
      return;
    }
    if (job.status === "error") {
      validatingPorts.clear();
      renderPortsTable();
      showQuickResult("验证全部端口", job.error || "验证失败", false);
      return;
    }
    await pollDelay(800);
  }
}

function setPortValidationRunning(isRunning) {
  const button = $("testPortsBtn");
  button.disabled = isRunning;
  button.textContent = isRunning ? "验证中..." : "验证全部端口";
}

function exportRows() {
  const target = activeValidationUrl();
  return Object.entries(ports).map(([port, item]) => ({
    host: proxyConnectHost(),
    port,
    node: item.node_name || item.node_tag,
    type: item.type || "",
    exit_ip: item.exit_ip || item.latency?.exit_ip || "",
    geoip: geoIpText(item),
    http_proxy: `http://${proxyAuthority(port)}`,
    socks5_proxy: `socks5://${proxyAuthority(port)}`,
    socks5h_proxy: `socks5h://${proxyAuthority(port)}`,
    curl: `curl --proxy "http://${proxyAuthority(port)}/" ${target}`
  }));
}

function csvCell(value) {
  let text = String(value ?? "");
  // Prevent CSV formula injection: a leading = + - @ (or tab/CR) makes Excel
  // and other spreadsheets evaluate the cell as a formula. Prefix a single
  // quote to neutralise it, then escape embedded double quotes.
  if (/^[=+\-@\t\r]/.test(text)) text = `'${text}`;
  return text.replace(/"/g, '""');
}

function generateExport() {
  const rows = exportRows();
  const format = $("exportFormat").value;
  if (!rows.length) throw new Error("没有可导出的端口映射");
  if (format === "json") return JSON.stringify(rows, null, 2);
  if (format === "curl") return rows.map((row) => row.curl).join("\n");
  if (format === "socks-list") return rows.map((row) => row.socks5_proxy).join("\n");
  if (format === "mixed-list") {
    return rows.flatMap((row) => [row.http_proxy, row.socks5_proxy]).join("\n");
  }
  if (format === "csv") {
    const header = ["host", "port", "node", "type", "exit_ip", "geoip", "http_proxy", "socks5_proxy", "socks5h_proxy"];
    const lines = rows.map((row) => header.map((key) => `"${csvCell(row[key])}"`).join(","));
    return [header.join(","), ...lines].join("\n");
  }
  return rows.map((row) => row.http_proxy).join("\n");
}

function activateTab(tabId, persist = true) {
  // ponytail: import merged into nodes (test); keep old localStorage keys working
  if (tabId === "import") tabId = "test";
  const button = document.querySelector(`.tab[data-tab="${CSS.escape(tabId)}"]`);
  const panel = $(tabId);
  if (!button || !panel) return false;
  const prevActive = document.querySelector(".panel.active")?.id;
  document.querySelectorAll(".tab").forEach((item) => {
    const active = item === button;
    item.classList.toggle("active", active);
    item.setAttribute("aria-selected", String(active));
  });
  document.querySelectorAll(".panel").forEach((item) => item.classList.remove("active"));
  button.classList.add("active");
  panel.classList.add("active");
  if (_bootstrapped && dirtyTabs.has(tabId)) {
    renderTabPanel(tabId).catch(() => {});
  } else if (_bootstrapped && tabId === "assign" && activeNodeTestJobId) {
    renderAssignTable();
  }
  if (prevActive && prevActive !== tabId && window.scrollY > 80) {
    window.scrollTo({ top: 0, behavior: "instant" });
  }
  if (persist) localStorage.setItem(ACTIVE_TAB_KEY, tabId);
  syncSlidingIndicators();
  return true;
}

function wireExclusiveNodeActionMenus() {
  const menus = [...document.querySelectorAll("#test .test-actions > details")];
  menus.forEach((menu) => {
    menu.addEventListener("toggle", () => {
      if (!menu.open) return;
      menus.forEach((other) => {
        if (other !== menu) other.open = false;
      });
    });
  });
  document.addEventListener("pointerdown", (event) => {
    if (event.target instanceof Element && event.target.closest("#test .test-actions")) return;
    if (event.target instanceof Element && event.target.closest("#nodeEmptyGuide")) return;
    menus.forEach((menu) => { menu.open = false; });
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    const modal = $("relayModal");
    if (modal && !modal.classList.contains("hidden")) {
      closeRelayModal();
      return;
    }
    const drawer = $("relayDrawer");
    if (drawer && !drawer.classList.contains("hidden")) {
      closeRelayDrawer();
      return;
    }
    const openMenu = menus.find((menu) => menu.open);
    if (openMenu) {
      openMenu.open = false;
      openMenu.querySelector("summary")?.focus();
    }
  });
}

wireExclusiveNodeActionMenus();

document.querySelectorAll(".tab").forEach((button) => {
  button.addEventListener("click", () => {
    activateTab(button.dataset.tab);
  });
});

activateTab(localStorage.getItem(ACTIVE_TAB_KEY) || "monitor", false);

document.querySelectorAll(".traffic-range").forEach((button) => {
  button.classList.toggle("active", button.dataset.range === trafficRange);
  button.addEventListener("click", async () => {
    trafficRange = button.dataset.range;
    localStorage.setItem("proxyPoolManager.trafficRange", trafficRange);
    document.querySelectorAll(".traffic-range").forEach((item) => item.classList.toggle("active", item === button));
    requestAnimationFrame(syncSlidingIndicators);
    await refreshTraffic();
  });
});

document.querySelectorAll(".traffic-entity").forEach((button) => {
  button.addEventListener("click", async () => {
    _trafficEntityUserPicked = true;
    trafficEntityType = button.dataset.entity;
    trafficIdleExpanded = false;
    syncTrafficEntityButtons();
    requestAnimationFrame(syncSlidingIndicators);
    await refreshTraffic();
  });
});

$("trafficRefreshBtn")?.addEventListener("click", () => {
  refreshTraffic().catch((err) => showNotice(err.message, "bad"));
});

$("trafficDonut")?.addEventListener("click", (event) => {
  const row = event.target.closest("[data-traffic-detail]");
  if (row?.dataset.trafficDetail) openTrafficDetail(row.dataset.trafficDetail);
});

$("trafficSearch").addEventListener("input", () => {
  trafficSearchQuery = $("trafficSearch").value;
  renderTrafficTable(trafficEntities);
});

$("trafficTable").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-traffic-detail]");
  if (button) openTrafficDetail(button.dataset.trafficDetail);
  if (event.target.closest("[data-traffic-idle-toggle]")) {
    trafficIdleExpanded = !trafficIdleExpanded;
    renderTrafficTable(trafficEntities);
  }
  if (event.target.closest("[data-traffic-show-more]")) {
    trafficDisplayLimit = 500;
    renderTrafficTable(trafficEntities);
  }
});

$("trafficDetail").addEventListener("click", (event) => {
  if (event.target.closest("[data-close-traffic-detail]")) {
    $("trafficDetail").classList.add("hidden");
    _selectedTrafficId = "";
    document.querySelectorAll("#trafficTable [data-traffic-detail].is-selected").forEach((el) => el.classList.remove("is-selected"));
  }
});

$("trafficChart")?.addEventListener("pointermove", (event) => {
  const series = _trafficChartSeries;
  const geom = _trafficChartGeom;
  const chart = $("trafficChart");
  if (!chart || !series.length || !geom) return;
  const rect = chart.getBoundingClientRect();
  if (!rect.width) return;
  const svgX = ((event.clientX - rect.left) / rect.width) * 660;
  const ratio = Math.max(0, Math.min(1, (svgX - geom.padL) / geom.plotW));
  const idx = series.length === 1 ? 0 : Math.min(series.length - 1, Math.round(ratio * (series.length - 1)));
  const item = series[idx];
  const dPt = geom.downPts[idx];
  const uPt = geom.upPts[idx];
  const tip = chart.querySelector(".traffic-chart-tip");
  const line = chart.querySelector(".traffic-crosshair");
  const dDot = chart.querySelector(".traffic-hover-dot.download");
  const uDot = chart.querySelector(".traffic-hover-dot.upload");
  if (line) {
    line.setAttribute("x1", dPt.x.toFixed(1));
    line.setAttribute("x2", dPt.x.toFixed(1));
    line.classList.remove("hidden");
  }
  if (dDot) {
    dDot.setAttribute("cx", dPt.x.toFixed(1));
    dDot.setAttribute("cy", dPt.y.toFixed(1));
    dDot.classList.remove("hidden");
  }
  if (uDot) {
    uDot.setAttribute("cx", uPt.x.toFixed(1));
    uDot.setAttribute("cy", uPt.y.toFixed(1));
    uDot.classList.remove("hidden");
  }
  if (tip) {
    tip.classList.remove("hidden");
    const tsStart = formatAxisTick(item.bucket_start, trafficRange);
    const tsEnd = _trafficChartStepSec > 60 ? `–${new Date((item.bucket_start + _trafficChartStepSec) * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}` : "";
    const total = Number(item.download || 0) + Number(item.upload || 0);
    tip.textContent = `${tsStart}${tsEnd} · ↓ ${formatTraffic(item.download)}  ↑ ${formatTraffic(item.upload)}  (共 ${formatTraffic(total)})`;
    const leftPct = (dPt.x / 660) * 100;
    tip.style.left = `${Math.max(22, Math.min(76, leftPct)).toFixed(1)}%`;
  }
});

$("trafficChart")?.addEventListener("pointerleave", () => {
  const chart = $("trafficChart");
  chart?.querySelector(".traffic-crosshair")?.classList.add("hidden");
  chart?.querySelector(".traffic-hover-dot.download")?.classList.add("hidden");
  chart?.querySelector(".traffic-hover-dot.upload")?.classList.add("hidden");
  chart?.querySelector(".traffic-chart-tip")?.classList.add("hidden");
});

document.querySelectorAll(".run-subtab").forEach((button) => {
  button.addEventListener("click", () => {
    const poolsView = button.dataset.runView === "pools";
    document.querySelectorAll(".run-subtab").forEach((item) => {
      const active = item === button;
      item.classList.toggle("active", active);
      item.setAttribute("aria-selected", String(active));
    });
    $("dashboardRunTools").classList.toggle("hidden", poolsView);
    $("poolManager").classList.toggle("hidden", !poolsView);
    if (poolsView) refreshPoolsScoped().catch(() => {});
    syncSlidingIndicators();
  });
});

$("refreshPoolsBtn")?.addEventListener("click", () => runTask("刷新节点池", async () => {
  await refreshPoolsScoped();
  return `节点池已同步（共 ${pools.length} 个）`;
}));
$("createPoolBtn").addEventListener("click", () => openPoolEditor());
$("cancelPoolEditBtn").addEventListener("click", hidePoolEditor);
$("cancelPoolEditFooterBtn")?.addEventListener("click", hidePoolEditor);
$("poolSuggestPortBtn")?.addEventListener("click", async () => {
  const p = await applySuggestedPoolPort(Number($("poolPort")?.value || 8201) + 1);
  if (p) showNotice(`已推荐可用端口 :${p}`, "ok");
});
$("poolPort")?.addEventListener("blur", () => { checkPoolPortInput(); });
$("poolPort")?.addEventListener("input", () => {
  $("poolPort")?.classList.remove("port-busy");
  if ($("poolPortHint")) $("poolPortHint").textContent = "";
});

async function recoverPoolAfterProxyDrop(targetPort, targetName, editingId) {
  showNotice("引擎重载中，正在重新连接并确认节点池状态…");
  for (let attempt = 0; attempt < 4; attempt += 1) {
    await new Promise((resolve) => setTimeout(resolve, attempt === 0 ? 1500 : 1200));
    try {
      await refreshPoolsScoped();
      const hit = pools.find((p) => (editingId ? p.id === editingId : Number(p.listen_port) === Number(targetPort) && p.name === targetName));
      if (hit) return hit;
    } catch {
      /* keep retrying while sing-box reloads */
    }
  }
  return null;
}

$("poolEditor").addEventListener("submit", (event) => {
  event.preventDefault();
  if (_poolSubmitting) return;
  runTask("保存节点池", async () => {
    syncPoolEditorMembers();
    const name = ($("poolName").value || "").trim();
    if (!name) throw new Error("请输入节点池名称");
    const port = Number($("poolPort").value);
    if (!Number.isInteger(port) || port < 1024 || port > 65535) {
      setPoolPortHint("端口须在 1024-65535 之间", "bad");
      throw new Error("公开端口无效，请输入 1024-65535 之间的整数");
    }
    const members = nodes
      .filter((node) => poolEditorMembers.get(node.tag)?.enabled)
      .map((node) => {
        const member = poolEditorMembers.get(node.tag);
        return { node_tag: node.tag, weight: member.weight, enabled: true, draining: member.draining };
      });
    const enabled = $("poolEnabled").checked;
    if (enabled && !members.some((m) => !m.draining)) {
      throw new Error("启用的节点池至少需要选择 1 个非排空的成员节点");
    }
    const payload = {
      name,
      listen_port: port,
      policy: $("poolPolicy").value,
      rotation_interval_seconds: Number($("poolRotationInterval").value || 600),
      enabled,
      members,
    };
    const id = $("poolId").value;
    const btn = $("savePoolBtn");
    _poolSubmitting = true;
    if (btn) {
      btn.disabled = true;
      btn.textContent = "保存并重载中…";
      btn.setAttribute("aria-busy", "true");
    }
    try {
      await request(id ? `/api/pools/${encodeURIComponent(id)}` : "/api/pools", {
        method: id ? "PUT" : "POST",
        body: JSON.stringify(payload),
      });
      hidePoolEditor();
      await refresh();
      return id ? `节点池「${name}」已更新` : `节点池「${name}」(:${port}) 创建成功`;
    } catch (error) {
      if (error instanceof TypeError) {
        // When managing the VPS through its own sing-box relay, restarting sing-box can
        // drop the in-flight HTTP response right after the pool is saved on the server.
        const confirmed = await recoverPoolAfterProxyDrop(port, name, id);
        if (confirmed) {
          hidePoolEditor();
          await refresh().catch(() => {});
          return `节点池「${confirmed.name}」(:${confirmed.listen_port}) 已保存并完成重载`;
        }
      }
      refreshPoolsScoped().catch(() => {});
      throw error;
    } finally {
      _poolSubmitting = false;
      if (btn) {
        btn.disabled = false;
        btn.textContent = "保存节点池";
        btn.setAttribute("aria-busy", "false");
      }
    }
  });
});

$("poolPolicy").addEventListener("change", renderPoolPolicyHint);

$("poolMembers").addEventListener("click", (event) => {
  const action = event.target.closest("button[data-pool-members-action]")?.dataset.poolMembersAction;
  if (!action) return;
  syncPoolEditorMembers();
  const visible = poolEditorVisibleNodes();
  if (action === "add-top10") {
    poolEditorMembers.forEach((member) => { member.enabled = false; });
    visible
      .filter((node) => node.latency?.alive)
      .sort((a, b) => Number(a.latency?.delay ?? 99999) - Number(b.latency?.delay ?? 99999))
      .slice(0, 10)
      .forEach((node) => {
        if (poolEditorMembers.has(node.tag)) poolEditorMembers.get(node.tag).enabled = true;
      });
  } else if (action === "add-healthy") {
    visible.filter((node) => node.latency?.alive).forEach((node) => {
      if (poolEditorMembers.has(node.tag)) poolEditorMembers.get(node.tag).enabled = true;
    });
  } else if (action === "select-visible") {
    visible.forEach((node) => {
      if (poolEditorMembers.has(node.tag)) poolEditorMembers.get(node.tag).enabled = true;
    });
  } else if (action === "clear") {
    poolEditorMembers.forEach((member) => { member.enabled = false; });
  }
  renderPoolMembers(false);
});

$("poolMembers").addEventListener("change", (event) => {
  const target = event.target;
  if (target.matches("[data-pool-member-group]")) {
    syncPoolEditorMembers();
    poolMemberGroupFilter = target.value || "";
    renderPoolMembers(false);
    return;
  }
  const tag = target.dataset.poolMember || target.dataset.poolDraining;
  if (!tag || !poolEditorMembers.has(tag)) return;
  const member = poolEditorMembers.get(tag);
  if (target.dataset.poolMember) {
    member.enabled = target.checked;
    const row = target.closest(".pool-member-row");
    if (row) {
      row.setAttribute("data-enabled", String(member.enabled));
      row.querySelectorAll("[data-pool-weight], [data-pool-draining]").forEach((el) => {
        el.disabled = !member.enabled;
      });
    }
  }
  if (target.dataset.poolDraining) member.draining = target.checked;
  updatePoolMemberSummaryUi();
});

$("poolMembers").addEventListener("input", (event) => {
  const target = event.target;
  if (target.matches("[data-pool-member-search]")) {
    syncPoolEditorMembers();
    poolMemberSearchQuery = target.value;
    renderPoolMembers(false);
    return;
  }
  if (target.dataset.poolWeight && poolEditorMembers.has(target.dataset.poolWeight)) {
    poolEditorMembers.get(target.dataset.poolWeight).weight = Math.max(1, Math.min(100, Number(target.value) || 1));
  }
});

$("poolList").addEventListener("click", (event) => {
  const button = event.target.closest("button");
  if (!button) return;
  if (button.dataset.copy) {
    copyText(button.dataset.copy, button.dataset.copyLabel || "地址");
    return;
  }
  const id = button.dataset.poolEdit || button.dataset.poolAdvance || button.dataset.poolDelete || button.dataset.poolToggle;
  if (!id) return;
  const pool = pools.find((item) => item.id === id);
  if (button.dataset.poolToggle) runTask(pool?.enabled ? "停用节点池" : "启用节点池", async () => {
    if (!pool) throw new Error("节点池已不存在，请刷新页面后重试");
    // PUT is supported by both the running legacy backend and the upgraded
    // backend, so the quick switch remains usable during a rolling update.
    const enabled = !pool.enabled;
    button.classList.toggle("on", enabled);
    button.setAttribute("aria-checked", String(enabled));
    button.closest(".pool-card")?.setAttribute("data-enabled", String(enabled));
    try {
      await request(`/api/pools/${encodeURIComponent(id)}`, { method: "PUT", body: JSON.stringify(poolUpdatePayload(pool, enabled)) });
      await refreshPoolsScoped();
      return enabled ? `节点池「${pool.name}」已启用` : `节点池「${pool.name}」已停用`;
    } catch (error) {
      button.classList.toggle("on", Boolean(pool.enabled));
      button.setAttribute("aria-checked", String(Boolean(pool.enabled)));
      button.closest(".pool-card")?.setAttribute("data-enabled", String(Boolean(pool.enabled)));
      throw error;
    }
  });
  if (button.dataset.poolEdit) openPoolEditor(pool);
  if (button.dataset.poolAdvance) runTask("切换下一节点", async () => {
    await request(`/api/pools/${encodeURIComponent(id)}/advance`, { method: "POST", body: "{}" });
    await refresh();
    return "下一条新连接将从后续成员开始选择";
  });
  if (button.dataset.poolDelete) confirmTask("删除节点池", `将删除节点池「${pool?.name || id}」及其公开端口。`, async () => {
    await request(`/api/pools/${encodeURIComponent(id)}`, { method: "DELETE", body: "{}" });
    hidePoolEditor();
    await refresh();
    return "节点池已删除";
  });
});

document.querySelectorAll(".node-target-check").forEach((item) => {
  item.addEventListener("change", renderNodeTestOverview);
});

$("nodeTestUrl").addEventListener("input", renderNodeTestOverview);

$("nodeTestGeo").addEventListener("change", renderNodeTestOverview);

function setImportMode(mode = "text") {
  const root = $("import");
  if (!root) return;
  const activeMode = mode === "url" ? "url" : "text";
  root.querySelectorAll("[data-import-mode]").forEach((btn) => {
    const match = btn.dataset.importMode === activeMode;
    btn.classList.toggle("active", match);
    btn.setAttribute("aria-selected", String(match));
  });
  $("importPaneText")?.classList.toggle("hidden", activeMode !== "text");
  $("importPaneUrl")?.classList.toggle("hidden", activeMode !== "url");
}

function detectImportLineSummary(text) {
  const lines = String(text || "")
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => line && !line.startsWith("#"));
  if (!lines.length) {
    return { text: "一行一条，自动识别", cls: "muted" };
  }
  const normalized = lines.join("\n");
  if (/^\s*proxies\s*:/m.test(normalized)) {
    return { text: `检测到 Clash YAML（${lines.length} 行配置）`, cls: "ok" };
  }
  const tags = new Set();
  for (const line of lines.slice(0, 80)) {
    const clean = line.split("#")[0].trim();
    if (/^(vless|vmess|trojan|hy2|hysteria2|ss|ssr|tuic|anytls):\/\//i.test(clean)) {
      tags.add("分享链接");
    } else if (/^(https?|socks5h?|socks5|socks4|socks):\/\//i.test(clean)) {
      tags.add("URL 代理");
    } else if (clean.includes("@")) {
      const [left] = clean.split("@", 1);
      tags.add(/:\d{1,5}$/.test(left.trim()) ? "ip:port@user:pass" : "user:pass@ip:port");
    } else {
      const parts = clean.split(":");
      if (parts.length === 2 && /^\d{1,5}$/.test(parts[1])) {
        tags.add("ip:port");
      } else if (parts.length >= 4 && /^\d{1,5}$/.test(parts[1])) {
        tags.add("ip:port:user:pass");
      } else if (parts.length >= 4 && /^\d{1,5}$/.test(parts[parts.length - 1])) {
        tags.add("user:pass:ip:port");
      }
    }
  }
  const summary = [...tags].slice(0, 3).join(" · ");
  return {
    text: summary ? `共 ${lines.length} 行 · ${summary}` : `共 ${lines.length} 行，点击下方直接解析`,
    cls: tags.size ? "ok" : "muted"
  };
}

function updateImportDetectBadge() {
  const badge = $("importDetectBadge");
  if (!badge) return;
  const { text, cls } = detectImportLineSummary($("textInput")?.value || "");
  badge.textContent = text;
  badge.className = `import-detect-badge ${cls}`;
}

function openImportPopover(mode = "text") {
  const root = $("import");
  if (!root) return;
  setImportMode(mode);
  root.open = true;
  updateImportDetectBadge();
  setTimeout(() => {
    if (mode === "url") $("urlInput")?.focus();
    else $("textInput")?.focus();
  }, 20);
}

$("import")?.addEventListener("click", (event) => {
  const modeBtn = event.target.closest("[data-import-mode]");
  if (modeBtn) {
    setImportMode(modeBtn.dataset.importMode);
    setTimeout(() => {
      if (modeBtn.dataset.importMode === "url") $("urlInput")?.focus();
      else $("textInput")?.focus();
    }, 10);
    return;
  }
  if (event.target.closest("[data-close-import]")) {
    $("import").open = false;
    $("import").querySelector("summary")?.focus();
    return;
  }
  const sampleBtn = event.target.closest("[data-insert-sample]");
  if (sampleBtn) {
    const input = $("textInput");
    const sample = sampleBtn.dataset.insertSample || "";
    if (input && sample) {
      const existing = input.value.trim();
      const lines = existing ? existing.split(/\r?\n/).map((line) => line.trim()) : [];
      if (!lines.includes(sample)) {
        input.value = existing ? `${existing}\n${sample}` : sample;
      }
      updateImportDetectBadge();
      input.focus();
    }
  }
});

$("import")?.addEventListener("toggle", () => {
  if ($("import").open) {
    populateImportGroupSelectors();
    updateImportDetectBadge();
  }
});

$("importTextGroupSelect")?.addEventListener("change", () => {
  const isNew = ($("importTextGroupSelect")?.value || "__new__") === "__new__";
  $("importTextGroupNameWrap")?.classList.toggle("hidden", !isNew);
});

$("textInput")?.addEventListener("input", updateImportDetectBadge);

$("importUrlBtn").addEventListener("click", () => runTask("导入订阅", async () => {
  const url = $("urlInput").value.trim();
  if (!url) throw new Error("请先输入订阅链接");
  const groupName = ($("importUrlGroupName")?.value || "").trim();
  const groupId = ($("importUrlTargetGroup")?.value || "").trim();
  const payload = { url };
  if (groupName) payload.group_name = groupName;
  if (groupId) payload.group_id = groupId;
  const res = await request("/api/import", { method: "POST", body: JSON.stringify(payload) });
  if ($("importUrlGroupName")) $("importUrlGroupName").value = "";
  $("import").open = false;
  await refresh();
  const count = res.added ?? res.count ?? (res.nodes || []).length;
  return `导入完成：新增/更新 ${count} 个节点（总计 ${nodes.length}）`;
}));

$("saveSubscriptionBtn").addEventListener("click", () => runTask("保存订阅", async () => {
  const result = await request("/api/subscription", {
    method: "PUT",
    body: JSON.stringify({
      url: $("urlInput").value,
      refresh_interval_minutes: Number($("subscriptionInterval").value || 0),
      sync_mode: $("subscriptionSyncMode")?.value || "smart"
    })
  });
  renderSubscription(result);
  await refresh();
  return "订阅设置已保存";
}));

$("refreshSubscriptionBtn").addEventListener("click", () => runTask("刷新订阅", async () => {
  const result = await request("/api/subscription/refresh", {
    method: "POST",
    body: "{}"
  });
  renderSubscription(result);
  await refresh();
  const extra = [
    result.removed ? `清理 ${result.removed}` : "",
    result.migrated ? `自动迁移引用 ${result.migrated}` : "",
    result.retained_in_use ? `保护在用 ${result.retained_in_use}` : "",
    result.engine_reloaded ? "已自动重载引擎" : ""
  ].filter(Boolean).join("，");
  return `订阅刷新完成：新增 ${result.added || 0}，更新 ${result.updated || 0}${extra ? `，${extra}` : ""}，总节点 ${result.total_nodes || 0}`;
}));

$("importTextBtn").addEventListener("click", () => runTask("解析文本", async () => {
  const rawProtocol = $("rawProxyProtocol")?.value || "http";
  const text = $("textInput").value.trim();
  if (!text) throw new Error("请先粘贴节点链接或文本");
  const targetVal = $("importTextGroupSelect")?.value || "__new__";
  const payload = { text, raw_proxy_protocol: rawProtocol };
  if (targetVal && targetVal !== "__new__") {
    payload.group_id = targetVal;
  } else {
    const customName = ($("importTextGroupName")?.value || "").trim();
    if (customName) payload.group_name = customName;
  }
  const res = await request("/api/import", {
    method: "POST",
    body: JSON.stringify(payload)
  });
  $("textInput").value = "";
  if ($("importTextGroupName")) $("importTextGroupName").value = "";
  updateImportDetectBadge();
  $("import").open = false;
  await refresh();
  const count = res.added ?? res.count ?? (res.nodes || []).length;
  const gName = res.group_name ? `，已归入「${res.group_name}」` : "";
  return `解析导入成功：${count} 个节点${gName}（总计 ${nodes.length}）`;
}));

$("nodeEmptyGuide").addEventListener("click", (event) => {
  const action = event.target.closest("[data-empty-action]")?.dataset.emptyAction;
  if (!action) return;
  if (action === "open-import-url") {
    openImportPopover("url");
  } else if (action === "open-import-text") {
    openImportPopover("text");
  } else if (action === "go-relay") {
    activateTab("assign");
    activateAssignView("relay");
    openRelayWizard("vless");
  }
});

$("nodeNextStepBar").addEventListener("click", (event) => {
  const action = event.target.closest("[data-next-action]")?.dataset.nextAction;
  if (!action) return;
  if (action === "test-all") {
    runNodeTest(false);
  } else if (action === "go-relay") {
    activateTab("assign");
    activateAssignView("relay");
  } else if (action === "go-local") {
    activateTab("assign");
    activateAssignView("local");
  }
});

$("testSelectedBtn").addEventListener("click", () => runNodeTest(false));

$("nodeIpLookupBtn")?.addEventListener("click", () => {
  const selected = selectedNodeTags();
  if (selected.length === 1) {
    openNodeIpRecon(selected[0]);
    return;
  }
  const firstWithExit = nodes.find((item) => item.latency?.exit_ip);
  if (firstWithExit) {
    openNodeIpRecon(firstWithExit.tag);
    return;
  }
  openManualIpRecon("1.1.1.1");
});

$("batchIpReconBtn")?.addEventListener("click", () => runBatchIpRecon());
$("cancelBatchIpReconBtn")?.addEventListener("click", () => cancelBatchIpRecon());

$("nodeSortSelect")?.addEventListener("change", (event) => {
  nodeSortMode = event.target.value || "quality";
  nodePagination.page = 1;
  refreshNodeWorkspace().catch((error) => showNotice(error.message, "bad"));
});

$("testWorkspaceBtn").addEventListener("click", () => {
  const tags = workspaceNodeTags();
  if (!tags.length) {
    showNotice("当前分组没有可测速节点", "ok");
    return;
  }
  runNodeTest(false, tags);
});

$("testUntestedBtn").addEventListener("click", () => {
  const tags = nodes.filter((node) => !node.latency).map((node) => node.tag);
  if (!tags.length) {
    showNotice("没有未测速节点", "ok");
    return;
  }
  runNodeTest(false, tags);
});

$("testFailedOnlyBtn").addEventListener("click", () => {
  const tags = nodes.filter((node) => node.latency && !node.latency.alive).map((node) => node.tag);
  if (!tags.length) {
    showNotice("没有测试失败节点", "ok");
    return;
  }
  runNodeTest(false, tags);
});

$("testPruneBtn").addEventListener("click", () => runNodeTest(true));

$("selectAliveBtn").addEventListener("click", () => {
  const aliveTags = nodes.filter((node) => node.latency?.alive).map((node) => node.tag);
  document.querySelectorAll(".node-check").forEach((box) => {
    const node = nodes.find((item) => item.tag === box.dataset.tag);
    box.checked = Boolean(node?.latency?.alive);
  });
  assignFilterTags = new Set(aliveTags);
  autoSelectAliveForAssign = true;
  renderAssignTable();
  activateTab("assign");
  showNotice(`已筛选可用节点：${aliveTags.length} 个`, aliveTags.length ? "ok" : "bad");
});

let _nodeSearchTimer = null;
$("nodeSearchInput").addEventListener("input", (event) => {
  clearTimeout(_nodeSearchTimer);
  _nodeSearchTimer = setTimeout(() => {
    nodeSearchQuery = event.target.value;
    nodePagination.page = 1;
    refreshNodeWorkspace().catch((error) => showNotice(error.message, "bad"));
  }, 200);
});

document.querySelectorAll(".node-filter-tab").forEach((tab) => {
  tab.addEventListener("click", () => {
    document.querySelectorAll(".node-filter-tab").forEach((t) => t.classList.remove("active"));
    tab.classList.add("active");
    nodeStatusFilter = tab.dataset.filter;
    nodePagination.page = 1;
    refreshNodeWorkspace().catch((error) => showNotice(error.message, "bad"));
  });
});

$("nodePageSize").addEventListener("change", () => {
  nodePagination.page_size = Number($("nodePageSize").value || 50);
  nodePagination.page = 1;
  refreshNodeWorkspace().catch((error) => showNotice(error.message, "bad"));
});

document.querySelectorAll("#nodeLayoutToggle .node-layout-btn").forEach((button) => {
  button.addEventListener("click", () => {
    const next = button.dataset.nodeLayout === "table" ? "table" : "grid";
    if (next === nodeLayoutMode) return;
    nodeLayoutMode = next;
    localStorage.setItem(NODE_LAYOUT_KEY, nodeLayoutMode);
    _nodeTableFingerprint = "";
    renderNodeTable();
  });
});

document.querySelectorAll(".node-view-tab").forEach((button) => {
  button.addEventListener("click", () => {
    nodeWorkspaceView = button.dataset.nodeView;
    document.querySelectorAll(".node-view-tab").forEach((item) => {
      const active = item === button;
      item.classList.toggle("active", active);
      item.setAttribute("aria-selected", String(active));
    });
    renderNodeTable();
    scheduleIndicatorSync();
  });
});

$("nodeCollections").addEventListener("click", (event) => {
  const groupButton = event.target.closest("[data-node-group]");
  if (!groupButton) return;
  activeNodeGroupId = groupButton.dataset.nodeGroup || "";
  nodePagination.page = 1;
  nodeWorkspaceView = "nodes";
  document.querySelectorAll(".node-view-tab").forEach((item) => {
    const active = item.dataset.nodeView === "nodes";
    item.classList.toggle("active", active);
    item.setAttribute("aria-selected", String(active));
  });
  syncGroupSelectionHighlight();
  scheduleIndicatorSync();
  refreshNodeWorkspace().catch((error) => showNotice(error.message, "bad"));
});

function openNodeGroup(groupId) {
  if (!groupId) return;
  activeNodeGroupId = groupId;
  nodePagination.page = 1;
  nodeWorkspaceView = "nodes";
  document.querySelectorAll(".node-view-tab").forEach((item) => {
    const active = item.dataset.nodeView === "nodes";
    item.classList.toggle("active", active);
    item.setAttribute("aria-selected", String(active));
  });
  syncGroupSelectionHighlight();
  scheduleIndicatorSync();
  refreshNodeWorkspace().catch((error) => showNotice(error.message, "bad"));
}

function assignNodeGroup(groupId) {
  const group = nodeGroups.find((item) => item.id === groupId);
  if (!group) return;
  assignFilterTags = new Set(group.node_tags || []);
  autoSelectAliveForAssign = true;
  renderAssignTable();
  activateTab("assign");
  showNotice(`已载入分组「${group.name}」的 ${group.node_count} 个节点`, "ok");
}

function filteredGroupEditorNodes() {
  if (!_groupEditorState) return [];
  const kw = (_groupEditorState.search || "").trim().toLowerCase();
  const filter = _groupEditorState.filter || "all";
  return nodes.filter((node) => {
    const checked = _groupEditorState.selectedTags.has(node.tag);
    if (filter === "selected" && !checked) return false;
    if (filter === "alive" && !node.latency?.alive) return false;
    if (filter === "native" && node.ip_intel?.is_broadcast !== false) return false;
    if (!kw) return true;
    return `${node.name} ${node.tag} ${node.type} ${node.server} ${node.latency?.exit_ip || ""} ${node.latency?.geoip?.country || ""}`.toLowerCase().includes(kw);
  });
}

function renderGroupEditorListOnly() {
  if (!_groupEditorState) return;
  const listEl = $("relayModalBody")?.querySelector("[data-group-editor-list]");
  const countEl = $("relayModalBody")?.querySelector("[data-group-editor-count]");
  if (countEl) countEl.textContent = `已选 ${_groupEditorState.selectedTags.size} / ${nodes.length}`;
  if (!listEl) return;
  const visible = filteredGroupEditorNodes();
  listEl.innerHTML = visible.length
    ? visible.map((node) => {
      const checked = _groupEditorState.selectedTags.has(node.tag);
      const lat = node.latency?.alive ? `${node.latency.delay ?? "-"}ms` : node.latency?.alive === false ? "失败" : "未测";
      const latCls = node.latency?.alive ? "ok" : node.latency?.alive === false ? "bad" : "idle";
      return `<label class="group-picker-row${checked ? " is-checked" : ""}">
        <input type="checkbox" data-group-pick-tag="${escapeHtml(node.tag)}" ${checked ? "checked" : ""}>
        <span class="group-picker-name" title="${escapeHtml(node.name)}">${escapeHtml(node.name)}</span>
        ${protocolChip(node.type || "-")}
        <small class="group-picker-lat ${latCls} mono">${escapeHtml(lat)}</small>
      </label>`;
    }).join("")
    : `<div class="empty"><strong>没有匹配的节点</strong><span>调整筛选条件或关键词后再试。</span></div>`;
}

function openGroupEditorModal(group = null, preselectedTags = null) {
  const initialTags = group
    ? new Set(group.node_tags || [])
    : new Set(Array.isArray(preselectedTags) ? preselectedTags : []);
  _groupEditorState = {
    id: group?.id || "",
    kind: group?.kind || "manual",
    name: group?.name || "",
    selectedTags: initialTags,
    search: "",
    filter: "all",
  };
  const isEdit = Boolean(group);
  const isSub = group?.kind === "subscription";
  const html = `
    <form class="group-editor-form" data-group-editor-form="1">
      <div class="group-editor-top">
        <label>
          <span>分组名称</span>
          <input type="text" data-group-editor-name required maxlength="80" value="${escapeHtml(_groupEditorState.name)}" placeholder="例如：美国家宽 / 低延迟 API 节点">
        </label>
        ${!isEdit ? `<label>
          <span>分组类型</span>
          <select data-group-editor-kind>
            <option value="manual">手动分组</option>
            <option value="quality_snapshot">质量快照</option>
          </select>
        </label>` : ""}
      </div>
      ${isSub ? `<p class="group-editor-note muted">此分组关联机场订阅：修改名称会同步更新对应订阅来源名称，自动刷新时不会覆盖自定义名称。</p>` : ""}
      <div class="group-editor-picker-bar">
        <div class="group-editor-picker-head">
          <strong>分组成员</strong>
          <span class="mono" data-group-editor-count>已选 ${initialTags.size} / ${nodes.length}</span>
        </div>
        <div class="group-editor-picker-controls">
          <input type="search" data-group-editor-search placeholder="搜索节点名称 / 协议 / IP / 国家…" autocomplete="off">
          <div class="group-editor-filters" role="group" aria-label="成员筛选">
            <button type="button" class="active" data-group-editor-filter="all">全部</button>
            <button type="button" data-group-editor-filter="selected">已选</button>
            <button type="button" data-group-editor-filter="alive">可用</button>
            <button type="button" data-group-editor-filter="native">原生</button>
          </div>
          <div class="group-editor-quick">
            <button type="button" data-group-editor-action="select-visible">全选当前</button>
            <button type="button" data-group-editor-action="select-alive">仅选可用</button>
            <button type="button" data-group-editor-action="clear">清空</button>
          </div>
        </div>
      </div>
      <div class="group-editor-list" data-group-editor-list></div>
      <div class="modal-actions">
        <button type="button" data-group-editor-cancel="1">取消</button>
        <button type="submit" class="primary">${isEdit ? "保存分组修改" : "创建分组"}</button>
      </div>
    </form>`;
  openRelayModal(isEdit ? `编辑分组 · ${group.name}` : "新建节点分组", html, {
    initialFocusSelector: "[data-group-editor-name]",
  });
  renderGroupEditorListOnly();
}

function openAddNodesToGroupModal(tags = null) {
  const chosen = Array.isArray(tags) ? tags : selectedNodeTags();
  if (!chosen.length) {
    showNotice("请先在列表中勾选要加入分组的节点", "warn");
    return;
  }
  _addToGroupTags = [...new Set(chosen)];
  const groupsHtml = nodeGroups.length
    ? `<div class="add-to-group-list">${nodeGroups.map((g) => `
      <button type="button" class="add-to-group-item" data-append-to-group="${escapeHtml(g.id)}">
        <div>
          <strong>${escapeHtml(g.name)}</strong>
          <small class="muted">${groupKindLabel(g.kind)} · 当前 ${g.node_count} 个节点</small>
        </div>
        <span class="add-to-group-cta">+ 加入</span>
      </button>`).join("")}</div>`
    : `<p class="muted" style="margin:0;font-size:12.5px">当前还没有已有分组，可直接在下方新建分组并加入。</p>`;
  const html = `
    <div class="add-to-group-modal">
      <p class="muted" style="margin:0;font-size:12.5px">已选择 <strong class="mono">${_addToGroupTags.length}</strong> 个节点，点击下方已有分组即可追加，或新建一个分组：</p>
      ${groupsHtml}
      <form class="add-to-group-create" data-quick-create-group-form="1">
        <input type="text" data-quick-group-name required maxlength="80" placeholder="或输入新分组名称，一键创建并加入…">
        <button type="submit" class="primary">新建并加入</button>
      </form>
    </div>`;
  openRelayModal("将节点加入分组", html, { initialFocusSelector: "[data-quick-group-name]" });
}

function showNodeGroupForm() {
  openGroupEditorModal(null, selectedNodeTags());
}

$("addSelectedToGroupBtn")?.addEventListener("click", () => {
  const menu = $("addSelectedToGroupBtn")?.closest("details");
  if (menu) menu.open = false;
  openAddNodesToGroupModal();
});

$("createNodeGroupBtn").addEventListener("click", showNodeGroupForm);
$("cancelNodeGroupBtn").addEventListener("click", () => $("nodeGroupForm").classList.add("hidden"));
$("nodeGroupForm").addEventListener("submit", (event) => {
  event.preventDefault();
  runTask("保存分组", async () => {
    const tags = selectedNodeTags();
    await request("/api/groups", {
      method: "POST",
      body: JSON.stringify({ name: $("nodeGroupName").value.trim(), kind: $("nodeGroupKind").value, node_tags: tags })
    });
    $("nodeGroupForm").reset();
    $("nodeGroupForm").classList.add("hidden");
    await refresh();
    return `已创建分组，包含 ${tags.length} 个节点`;
  });
});

async function refreshSource(sourceId) {
  const res = await request(`/api/subscriptions/${encodeURIComponent(sourceId)}/refresh`, { method: "POST", body: "{}" });
  await refresh();
  return res;
}

$("nodeGroupList").addEventListener("click", (event) => {
  const edit = event.target.closest("[data-node-group-edit]");
  if (edit) {
    const grp = nodeGroups.find((g) => g.id === edit.dataset.nodeGroupEdit);
    if (grp) openGroupEditorModal(grp);
    return;
  }
  const open = event.target.closest("[data-node-group-open]");
  if (open) return openNodeGroup(open.dataset.nodeGroupOpen);
  const remove = event.target.closest("[data-node-group-delete]");
  if (remove) confirmTask("删除分组", "删除分组不会删除其中的节点。", async () => {
    await request(`/api/groups/${encodeURIComponent(remove.dataset.nodeGroupDelete)}`, { method: "DELETE", body: "{}" });
    if (activeNodeGroupId === remove.dataset.nodeGroupDelete) activeNodeGroupId = "";
    await refresh();
  });
});

$("nodeTable").addEventListener("dblclick", (event) => {
  if (!event.target.closest(".node-identity")) return;
  const holder = event.target.closest("[data-node-tag]");
  if (holder?.dataset.nodeTag) {
    openNodeRenameModal(holder.dataset.nodeTag);
  }
});

$("nodeTable").addEventListener("click", (event) => {
  if (event.target.closest("[data-group-create-modal]")) {
    openGroupEditorModal(null, selectedNodeTags());
    return;
  }
  const editGroup = event.target.closest("[data-node-group-edit]");
  if (editGroup) {
    const grp = nodeGroups.find((g) => g.id === editGroup.dataset.nodeGroupEdit);
    if (grp) openGroupEditorModal(grp);
    return;
  }
  if (event.target.closest("[data-open-add-to-group]")) {
    openAddNodesToGroupModal();
    return;
  }
  if (event.target.closest("[data-remove-from-active-group]")) {
    const tags = selectedNodeTags();
    if (!tags.length) {
      showNotice("请先勾选要从当前分组移出的节点", "warn");
      return;
    }
    const grp = nodeGroups.find((g) => g.id === activeNodeGroupId);
    if (!grp) return;
    runTask("移出分组成员", async () => {
      const res = await request(`/api/groups/${encodeURIComponent(grp.id)}/members`, {
        method: "POST",
        body: JSON.stringify({ remove_tags: tags }),
      });
      selectedNodePageTags.clear();
      await refresh();
      return `已从「${grp.name}」移出 ${res.removed || tags.length} 个节点（节点本体保留）`;
    });
    return;
  }
  const renameBtn = event.target.closest("[data-rename-node]");
  if (renameBtn) {
    openNodeRenameModal(renameBtn.dataset.renameNode);
    return;
  }
  const ipReconBtn = event.target.closest("[data-ip-recon-node]");
  if (ipReconBtn) {
    openNodeIpRecon(ipReconBtn.dataset.ipReconNode);
    return;
  }
  const singleTestBtn = event.target.closest("[data-test-single-node]");
  if (singleTestBtn) {
    return runNodeTest(false, [singleTestBtn.dataset.testSingleNode]);
  }
  const open = event.target.closest("[data-node-group-open]");
  if (open) return openNodeGroup(open.dataset.nodeGroupOpen);
  const assignGroup = event.target.closest("[data-node-group-assign]");
  if (assignGroup) return assignNodeGroup(assignGroup.dataset.nodeGroupAssign);
  const removeGroup = event.target.closest("[data-node-group-delete]");
  if (removeGroup) return confirmTask("删除分组", "删除分组不会删除其中的节点。", async () => {
    await request(`/api/groups/${encodeURIComponent(removeGroup.dataset.nodeGroupDelete)}`, { method: "DELETE", body: "{}" });
    await refresh();
  });
  const saveSourceBtn = event.target.closest("[data-source-save]");
  if (saveSourceBtn) {
    const sourceId = saveSourceBtn.dataset.sourceSave;
    const source = subscriptionSources.find((item) => item.id === sourceId);
    if (!source) return;
    const card = saveSourceBtn.closest("[data-source-card]");
    const intervalVal = Math.max(0, Math.min(10080, Number(card?.querySelector(`[data-source-interval="${CSS.escape(sourceId)}"]`)?.value || 0)));
    const syncModeVal = card?.querySelector(`[data-source-sync-mode="${CSS.escape(sourceId)}"]`)?.value || "smart";
    return runTask("保存订阅策略", async () => {
      await request(`/api/subscriptions/${encodeURIComponent(sourceId)}`, {
        method: "PUT",
        body: JSON.stringify({
          name: source.name,
          url: source.url,
          refresh_interval_minutes: intervalVal,
          sync_mode: syncModeVal,
        })
      });
      await refresh();
      return intervalVal > 0 ? `已保存：每 ${intervalVal} 分钟自动刷新` : "已保存（手动刷新）";
    });
  }
  const refreshButton = event.target.closest("[data-source-refresh]");
  if (refreshButton) return runTask("刷新订阅", async () => {
    const res = await refreshSource(refreshButton.dataset.sourceRefresh);
    const extra = [
      res?.removed ? `清理 ${res.removed}` : "",
      res?.migrated ? `迁移 ${res.migrated}` : "",
      res?.retained_in_use ? `保护在用 ${res.retained_in_use}` : "",
      res?.engine_reloaded ? "已重载引擎" : ""
    ].filter(Boolean).join("，");
    return `订阅已刷新：+${res?.added || 0} / ~${res?.updated || 0}${extra ? `（${extra}）` : ""}`;
  });
  const openSource = event.target.closest("[data-source-open]");
  if (openSource) return openNodeGroup(openSource.dataset.sourceOpen);
  const deleteSource = event.target.closest("[data-source-delete]");
  if (deleteSource) return confirmTask("移除订阅来源", "移除来源不会删除已经导入的节点。", async () => {
    await request(`/api/subscriptions/${encodeURIComponent(deleteSource.dataset.sourceDelete)}`, { method: "DELETE", body: "{}" });
    await refresh();
  });
});

$("nodePagination").addEventListener("click", (event) => {
  const pageButton = event.target.closest("[data-node-page]");
  if (!pageButton || pageButton.disabled) return;
  const targetPage = Math.max(1, Math.min(Number(nodePagination.total_pages || 1), Number(pageButton.dataset.nodePage) || 1));
  if (targetPage === nodePagination.page) return;
  nodePagination.page = targetPage;
  selectedNodePageTags.clear();
  refreshNodeWorkspace()
    .then(() => {
      $("nodeTable")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
    })
    .catch((error) => showNotice(error.message, "bad"));
});

// Event delegation for node table — avoids re-attaching listeners on every render
$("nodeTable").addEventListener("change", (event) => {
  const target = event.target;
  if (target.id === "checkAllNodes") {
    document.querySelectorAll(".node-check").forEach((box) => {
      box.checked = target.checked;
      if (target.checked) selectedNodePageTags.add(box.dataset.tag);
      else selectedNodePageTags.delete(box.dataset.tag);
    });
  }
  if (target.classList.contains("node-check")) {
    if (target.checked) selectedNodePageTags.add(target.dataset.tag);
    else selectedNodePageTags.delete(target.dataset.tag);
  }
  syncNodePrimaryActionButton();
});

$("assignTable").addEventListener("change", (event) => {
  const target = event.target;
  if (target.id === "checkAllAssign") {
    autoSelectAliveForAssign = false;
    document.querySelectorAll(".assign-check").forEach((box) => {
      box.checked = target.checked;
      assignDraftChecks.set(box.dataset.tag, target.checked);
      box.closest(".assign-card")?.setAttribute("data-checked", String(target.checked));
      if (!target.checked) {
        const input = document.querySelector(`[data-port-for="${CSS.escape(box.dataset.tag)}"]`);
        if (input) {
          input.classList.remove("port-busy");
          input.parentElement.querySelector(".port-hint")?.remove();
        }
      }
    });
  }
  if (target.classList.contains("assign-check")) {
    autoSelectAliveForAssign = false;
    assignDraftChecks.set(target.dataset.tag, target.checked);
    target.closest(".assign-card")?.setAttribute("data-checked", String(target.checked));
    const input = document.querySelector(`[data-port-for="${CSS.escape(target.dataset.tag)}"]`);
    if (input) {
      if (target.checked && input.value.trim()) {
        checkPortInputAvailability(input);
      } else if (!target.checked) {
        input.classList.remove("port-busy");
        input.parentElement.querySelector(".port-hint")?.remove();
      }
    }
  }
  if (target.id === "checkAllAssign" || target.classList.contains("assign-check")) {
    syncAssignSelectionControl();
  }
});

$("assignTable").addEventListener("click", async (event) => {
  const filterBtn = event.target.closest("[data-assign-filter]");
  if (filterBtn) {
    assignViewFilter = filterBtn.dataset.assignFilter || "all";
    renderAssignTable();
    return;
  }
  const releaseBtn = event.target.closest("[data-assign-release]");
  if (releaseBtn) {
    const port = releaseBtn.dataset.assignRelease;
    const tag = releaseBtn.dataset.tag;
    if (tag) {
      assignDraftPorts.delete(tag);
      assignDraftChecks.set(tag, false);
    }
    await removePortMapping(port);
    return;
  }
  const clearRowBtn = event.target.closest("[data-assign-clear-row]");
  if (clearRowBtn) {
    const tag = clearRowBtn.dataset.assignClearRow;
    autoSelectAliveForAssign = false;
    assignDraftPorts.set(tag, "");
    assignDraftChecks.set(tag, false);
    const box = document.querySelector(`.assign-check[data-tag="${CSS.escape(tag)}"]`);
    const input = document.querySelector(`[data-port-for="${CSS.escape(tag)}"]`);
    if (box) box.checked = false;
    if (input) {
      input.value = "";
      input.classList.remove("port-busy");
      input.parentElement.querySelector(".port-hint")?.remove();
    }
    syncAssignSelectionControl();
    renderAssignTable();
  }
});

$("deleteSelectedBtn").addEventListener("click", () => confirmTask("删除选中节点", `将删除 ${selectedNodeTags().length} 个选中节点，此操作不可撤销。`, async () => {
  const tags = selectedNodeTags();
  if (!tags.length) throw new Error("没有选中节点");
  await request("/api/nodes/delete", {
    method: "POST",
    body: JSON.stringify({ node_tags: tags })
  });
  await refresh();
}));

$("deleteFailedBtn").addEventListener("click", () => confirmTask("删除测试失败节点", `将删除所有测试失败的节点，此操作不可撤销。`, async () => {
  const tags = nodes.filter((node) => node.latency && !node.latency.alive).map((node) => node.tag);
  if (!tags.length) throw new Error("没有测试失败节点");
  await request("/api/nodes/delete", {
    method: "POST",
    body: JSON.stringify({ node_tags: tags })
  });
  await refresh();
}));

$("clearNodesBtn").addEventListener("click", () => confirmTask("清空节点", `将删除所有已导入的节点（共 ${nodes.length} 个），此操作不可撤销。`, async () => {
  await request("/api/nodes/delete", {
    method: "POST",
    body: JSON.stringify({ all: true })
  });
  await refresh();
}));

function visibleAssignTags() {
  return new Set([...document.querySelectorAll(".assign-check")].map((box) => box.dataset.tag));
}

function visibleMappedPortsForAssign() {
  const visible = visibleAssignTags();
  return Object.entries(ports)
    .filter(([, item]) => visible.has(item.node_tag))
    .map(([port]) => Number(port))
    .filter((port) => Number.isInteger(port) && port >= 1024 && port <= 65535);
}

function checkedPortDraftSet() {
  const used = new Set();
  const visible = visibleAssignTags();
  Object.entries(ports).forEach(([port, item]) => {
    if (!visible.has(item.node_tag)) used.add(Number(port));
  });
  pools.forEach((pool) => {
    if (pool?.listen_port) used.add(Number(pool.listen_port));
  });
  relayListeners.forEach((listener) => {
    if (listener?.listen_port) used.add(Number(listener.listen_port));
  });
  document.querySelectorAll(".assign-check").forEach((box) => {
    if (!box.checked) return;
    const input = document.querySelector(`[data-port-for="${CSS.escape(box.dataset.tag)}"]`);
    const val = Number(input?.value || 0);
    if (Number.isInteger(val) && val >= 1024 && val <= 65535) {
      used.add(val);
    }
  });
  return used;
}

function pendingReleasePortsForAssign() {
  const keep = checkedPortDraftSet();
  return Object.keys(ports)
    .map(Number)
    .filter((port) => !keep.has(port));
}

$("autoAssignBtn").addEventListener("click", () => runTask("自动分配可用端口", async () => {
  clearPortAvailabilityCache();
  let nextPort = Number($("startPort").value || 8001);
  if (!Number.isInteger(nextPort) || nextPort < 1024 || nextPort > 65535) {
    throw new Error("起始端口无效（需在 1024-65535 之间）");
  }
  const usedPorts = checkedPortDraftSet();
  const ignorePorts = pendingReleasePortsForAssign();

  let targets = [...document.querySelectorAll(".assign-check")].filter((box) => {
    if (!box.checked) return false;
    const input = document.querySelector(`[data-port-for="${CSS.escape(box.dataset.tag)}"]`);
    return !String(input?.value || "").trim();
  });
  if (!targets.length) {
    const visibleBoxes = [...document.querySelectorAll(".assign-check")];
    const aliveBoxes = visibleBoxes.filter((box) => {
      const node = nodes.find((item) => item.tag === box.dataset.tag);
      return Boolean(node?.latency?.alive);
    });
    targets = aliveBoxes.length ? aliveBoxes : visibleBoxes;
    targets.forEach((box) => {
      const input = document.querySelector(`[data-port-for="${CSS.escape(box.dataset.tag)}"]`);
      if (!String(input?.value || "").trim()) {
        box.checked = true;
        assignDraftChecks.set(box.dataset.tag, true);
      }
    });
    targets = targets.filter((box) => {
      const input = document.querySelector(`[data-port-for="${CSS.escape(box.dataset.tag)}"]`);
      return !String(input?.value || "").trim();
    });
  }
  if (!targets.length) return "没有需要分配的新节点";
  const allocation = await request("/api/ports/allocate", {
    method: "POST",
    body: JSON.stringify({
      start_port: nextPort,
      count: targets.length,
      exclude: [...usedPorts],
      ignore_ports: ignorePorts
    })
  });
  const newlyAssigned = new Set(allocation.ports.map(Number));
  // Clear stale port text on unchecked rows if that port was reallocated.
  document.querySelectorAll(".assign-check").forEach((box) => {
    if (box.checked) return;
    const tag = box.dataset.tag;
    const input = document.querySelector(`[data-port-for="${CSS.escape(tag)}"]`);
    if (input && newlyAssigned.has(Number(input.value))) {
      input.value = "";
      assignDraftPorts.set(tag, "");
      input.classList.remove("port-busy");
      input.parentElement.querySelector(".port-hint")?.remove();
    }
  });
  targets.forEach((box, index) => {
    const input = document.querySelector(`[data-port-for="${CSS.escape(box.dataset.tag)}"]`);
    const assigned = String(allocation.ports[index]);
    input.value = assigned;
    assignDraftPorts.set(box.dataset.tag, assigned);
    input.classList.remove("port-busy");
    input.parentElement.querySelector(".port-hint")?.remove();
    usedPorts.add(allocation.ports[index]);
  });
  syncAssignSelectionControl();
  const skipped = allocation.skipped || {};
  const skippedEntries = Object.entries(skipped);
  if (skippedEntries.length) {
    const detail = skippedEntries
      .slice(0, 5)
      .map(([port, info]) => `${port}（${info.label || info.reason || "不可用"}）`)
      .join("、");
    const more = skippedEntries.length > 5 ? `等 ${skippedEntries.length} 个` : "";
    return `已分配 ${targets.length} 个可用端口，已跳过 ${detail}${more}`;
  }
  return `已分配 ${targets.length} 个可用端口`;
}));

$("compactPortsBtn").addEventListener("click", () => runTask("重排端口", async () => {
  const entries = Object.entries(ports);
  if (!entries.length) throw new Error("没有可重排的端口映射");
  const startPort = Number($("startPort").value || 8001);
  if (!Number.isInteger(startPort) || startPort < 1024 || startPort > 65535) {
    throw new Error("起始端口无效");
  }
  const endPort = startPort + entries.length - 1;
  if (endPort > 65535) throw new Error(`端口范围超过 65535：${startPort}-${endPort}`);
  const mappings = compactPortMappings(startPort);
  const before = Object.keys(ports).sort((left, right) => Number(left) - Number(right)).join(",");
  const after = Object.keys(mappings).sort((left, right) => Number(left) - Number(right)).join(",");
  if (before === after) return `端口已经集中：${after}`;
  await assertCompactPortsAvailable(mappings);
  const result = await saveMappings(mappings);
  validationDetails = {};
  validatingPorts.clear();
  localProxyCheckResults = {};
  await refresh();
  if (result.engine_restarted) return `端口已重排为 ${after}，已自动重启引擎`;
  if (result.engine_stopped) return `端口已重排为 ${after}，已停止引擎`;
  return `端口已重排为 ${after}`;
}));

$("clearAssignBtn").addEventListener("click", () => confirmTask("清空端口分配", `将清空所有端口映射（共 ${Object.keys(ports).length} 个），此操作不可撤销。`, async () => {
  autoSelectAliveForAssign = false;
  assignFilterTags = null;
  clearAssignDrafts();
  clearPortAvailabilityCache();
  document.querySelectorAll(".assign-check").forEach((box) => {
    box.checked = false;
  });
  document.querySelectorAll(".port-input").forEach((input) => {
    input.value = "";
    input.classList.remove("port-busy");
    input.parentElement.querySelector(".port-hint")?.remove();
  });
  const result = await saveMappings({});
  ports = {};
  validationDetails = {};
  validatingPorts.clear();
  localProxyCheckResults = {};
  await refresh();
  if (result.engine_stopped) return "端口分配已清空，已停止引擎并释放端口";
  if (result.engine_restarted) return "端口分配已清空，已重启节点池路由";
  return "端口分配已清空";
}));

function attachPortInputListeners() {
  document.querySelectorAll(".port-input").forEach((input) => {
    input.addEventListener("blur", () => checkPortInputAvailability(input));
    input.addEventListener("input", () => {
      const tag = input.dataset.portFor;
      const raw = input.value.trim();
      // Record the draft so poll-driven re-renders keep the user's edit.
      assignDraftPorts.set(tag, input.value);
      // Typing a port automatically checks the row so saving won't silently drop it.
      if (raw) {
        const box = document.querySelector(`.assign-check[data-tag="${CSS.escape(tag)}"]`);
        if (box && !box.checked) {
          box.checked = true;
          assignDraftChecks.set(tag, true);
          syncAssignSelectionControl();
        }
      }
      input.classList.remove("port-busy");
      const hint = input.parentElement.querySelector(".port-hint");
      if (hint) hint.remove();
    });
  });
}

function findDuplicateCheckedInput(targetInput, port) {
  const targetTag = targetInput.dataset.portFor;
  for (const box of document.querySelectorAll(".assign-check")) {
    if (!box.checked || box.dataset.tag === targetTag) continue;
    const otherInput = document.querySelector(`[data-port-for="${CSS.escape(box.dataset.tag)}"]`);
    if (otherInput && Number(otherInput.value) === port) {
      return otherInput;
    }
  }
  return null;
}

async function checkPortInputAvailability(input) {
  const tag = input.dataset.portFor;
  const seq = (_portCheckSeqByTag.get(tag) || 0) + 1;
  _portCheckSeqByTag.set(tag, seq);

  const raw = input.value.trim();
  if (!raw) {
    input.classList.remove("port-busy");
    input.parentElement.querySelector(".port-hint")?.remove();
    return;
  }
  const port = Number(raw);
  if (!Number.isInteger(port) || port < 1024 || port > 65535) {
    applyPortAvailability(input, port, { available: false, reason: "invalid", label: "端口需在 1024-65535" });
    return;
  }
  const box = document.querySelector(`.assign-check[data-tag="${CSS.escape(tag)}"]`);
  if (box?.checked && findDuplicateCheckedInput(input, port)) {
    applyPortAvailability(input, port, { available: false, reason: "duplicate", label: "当前列表中端口重复" });
    return;
  }
  const cached = portAvailabilityCache[port];
  if (cached && (Date.now() - cached.checkedAt) < PORT_CHECK_CACHE_TTL_MS) {
    applyPortAvailability(input, port, cached.info);
    return;
  }
  input.classList.remove("port-busy");
  input.parentElement.querySelector(".port-hint")?.remove();
  try {
    const result = await request("/api/ports/check", {
      method: "POST",
      body: JSON.stringify({
        ports: [port],
        ignore_ports: visibleMappedPortsForAssign()
      }),
    });
    if (_portCheckSeqByTag.get(tag) !== seq) return;
    const info = result.ports?.[String(port)];
    if (info) {
      portAvailabilityCache[port] = { info, checkedAt: Date.now() };
      applyPortAvailability(input, port, info);
    }
  } catch (e) { /* ignore */ }
}

function applyPortAvailability(input, port, info) {
  const hint = input.parentElement.querySelector(".port-hint");
  if (info.available) {
    input.classList.remove("port-busy");
    if (hint) hint.remove();
    return;
  }
  input.classList.add("port-busy");
  const label = info.label || info.reason || "不可用";
  if (hint) {
    hint.textContent = label;
  } else {
    const el = document.createElement("span");
    el.className = "port-hint";
    el.textContent = label;
    input.parentElement.appendChild(el);
  }
}

async function preCheckAllPorts() {
  clearPortAvailabilityCache();
  document.querySelectorAll(".port-input").forEach((input) => {
    input.classList.remove("port-busy");
    input.parentElement.querySelector(".port-hint")?.remove();
  });

  const seenByPort = new Map();
  const invalidEntries = [];
  document.querySelectorAll(".assign-check").forEach((box) => {
    if (!box.checked) return;
    const tag = box.dataset.tag;
    const input = document.querySelector(`[data-port-for="${CSS.escape(tag)}"]`);
    const raw = String(input?.value || "").trim();
    if (!raw) return;
    const port = Number(raw);
    if (!Number.isInteger(port) || port < 1024 || port > 65535) {
      invalidEntries.push({ input, raw });
      return;
    }
    if (!seenByPort.has(port)) seenByPort.set(port, []);
    seenByPort.get(port).push(input);
  });

  if (invalidEntries.length) {
    invalidEntries.forEach(({ input }) => applyPortAvailability(input, 0, { available: false, label: "端口需在 1024-65535" }));
    return {
      ok: false,
      error: `存在无效端口：${invalidEntries.map((item) => item.raw).join("，")}（需在 1024-65535 之间）`,
      busyPorts: []
    };
  }

  const duplicatePorts = [];
  for (const [port, inputs] of seenByPort.entries()) {
    if (inputs.length > 1) {
      duplicatePorts.push(port);
      inputs.forEach((input) => applyPortAvailability(input, port, { available: false, label: "当前列表中端口重复" }));
    }
  }
  if (duplicatePorts.length) {
    return {
      ok: false,
      error: `存在重复端口：${duplicatePorts.join("，")}。请为每个勾选节点分配不同端口。`,
      busyPorts: []
    };
  }

  const mappings = collectMappings();
  const portList = Object.keys(mappings).map(Number);
  if (!portList.length) return { ok: true, mappings };
  try {
    const result = await request("/api/ports/check", {
      method: "POST",
      body: JSON.stringify({
        ports: portList,
        ignore_ports: visibleMappedPortsForAssign()
      }),
    });
    const busyPorts = [];
    for (const [portText, info] of Object.entries(result.ports || {})) {
      portAvailabilityCache[Number(portText)] = { info, checkedAt: Date.now() };
      if (info.available) continue;
      busyPorts.push({ port: Number(portText), ...info });
    }
    if (busyPorts.length) {
      const detail = busyPorts
        .slice(0, 10)
        .map((item) => `${item.port}（${item.label || item.reason}）`)
        .join("，");
      return { ok: false, error: `以下端口不可用：${detail}。请更换后再保存。`, busyPorts };
    }
  } catch (e) {
    /* 如果检查接口本身异常，继续交由保存接口兜底校验 */
  }
  return { ok: true, mappings };
}

$("saveAssignBtn").addEventListener("click", () => runTask("保存端口映射", async () => {
  const check = await preCheckAllPorts();
  if (!check.ok) {
    document.querySelectorAll(".port-input").forEach((input) => {
      const port = parseInt(input.value, 10);
      if (port && check.busyPorts.some((item) => item.port === port)) {
        const info = check.busyPorts.find((item) => item.port === port);
        applyPortAvailability(input, port, info);
      }
    });
    throw new Error(check.error);
  }
  const result = await saveMappings(check.mappings);
  await refresh();
  if (result.engine_restarted) return "保存端口映射完成，已自动重启引擎";
  if (result.engine_stopped) return "保存端口映射完成，已停止引擎";
  return "保存端口映射完成";
}));

$("engineToggleBtn").addEventListener("click", () => {
  const running = Boolean(statusSnapshot.running);
  const expected = statusSnapshot.expected_ports || [];
  if (!running && !expected.length) {
    showNotice("尚未配置端口映射或启用的中转节点，已为您跳转中转配置", "info");
    activateTab("assign");
    activateAssignView("relay");
    return;
  }
  const needsRecovery = running && (
    statusSnapshot.config_matches_state === false
    || statusSnapshot.ready === false
    || (statusSnapshot.failed_listeners || []).length > 0
  );
  const btn = $("engineToggleBtn");
  const hint = $("engineActionHint");
  const targetOn = needsRecovery || !running;
  return runTask(needsRecovery ? "修复引擎" : running ? "暂停引擎" : "启动引擎", async () => {
    btn.classList.toggle("on", targetOn);
    btn.setAttribute("aria-checked", String(targetOn));
    btn.setAttribute("aria-busy", "true");
    if (hint) {
      hint.textContent = needsRecovery ? "修复中…" : running ? "正在停止…" : "正在启动…";
      hint.className = "engine-hint";
    }
    try {
      clearPortAvailabilityCache();
      try {
        await request(needsRecovery ? "/api/start" : (running ? "/api/stop" : "/api/start"), { method: "POST", body: "{}" });
      } catch (reqError) {
        if (!(reqError instanceof TypeError) || !targetOn) throw reqError;
        const recovered = await recoverAfterEngineRestart("引擎重启中，正在自动重连确认状态…");
        if (!recovered) {
          throw new Error("引擎正在重启导致连接短暂中断，请稍后刷新确认状态");
        }
      }
      await refresh();
    } catch (error) {
      renderSummary();
      throw error;
    } finally {
      btn.setAttribute("aria-busy", "false");
    }
  });
});

$("checkSingBoxUpdateBtn").addEventListener("click", () => runTask("检测 sing-box 更新", async () => {
  const info = await loadSingBoxInfo(true);
  return info.update_available
    ? `发现新版本 v${info.latest_version}`
    : `当前已是最新版本 v${info.current_version}`;
}));

$("updateSingBoxBtn").addEventListener("click", async () => {
  const ok = await confirmDialog({
    title: "升级 sing-box",
    message: "更新期间会短暂重启运行中的 sing-box，更新完成自动恢复服务，是否继续？",
    confirmLabel: "开始升级"
  });
  if (!ok) return;
  await runTask("更新 sing-box", async () => {
    const result = await request("/api/engine/update", { method: "POST", body: "{}" });
    await loadSingBoxInfo(true);
    await refreshStatusOnly();
    return result.updated
      ? `sing-box 已从 v${result.previous_version} 更新到 v${result.current_version}`
      : `当前已是最新版本 v${result.current_version}`;
  });
});

$("rollbackSingBoxBtn").addEventListener("click", async () => {
  const ok = await confirmDialog({
    title: "回退 sing-box",
    message: "将当前 sing-box 与上一备份版本交换并重启生效，是否继续？",
    confirmLabel: "确认回退",
    danger: true
  });
  if (!ok) return;
  await runTask("回退 sing-box", async () => {
    const result = await request("/api/engine/rollback", { method: "POST", body: "{}" });
    await loadSingBoxInfo(true);
    await refreshStatusOnly();
    return `sing-box 已回退到 v${result.current_version}`;
  });
});

$("testPortsBtn").addEventListener("click", () => runTask("验证全部端口", runAllPortValidation));

$("cancelNodeTestBtn").addEventListener("click", () => runTask("取消测速", async () => {
  if (!activeNodeTestJobId) throw new Error("没有正在运行的节点测速任务");
  await request(`/api/test/jobs/${activeNodeTestJobId}/cancel`, { method: "POST", body: "{}" });
  return "已发送取消测速请求";
}));

$("cancelPortValidationBtn").addEventListener("click", () => runTask("取消端口验证", async () => {
  if (!activePortValidationJobId) throw new Error("没有正在运行的端口验证任务");
  await request(`/api/test-ports/jobs/${activePortValidationJobId}/cancel`, { method: "POST", body: "{}" });
  return "已发送取消端口验证请求";
}));

$("customTestUrl").addEventListener("input", () => {
  renderPortsTable();
});

$("exportBtn").addEventListener("click", () => {
  try {
    const output = generateExport();
    const box = $("exportOutput");
    box.value = output;
    box.classList.remove("hidden");
    showQuickResult("导出已生成", `${$("exportFormat").selectedOptions[0].textContent}，共 ${Object.keys(ports).length} 条`, true);
  } catch (error) {
    showQuickResult("导出失败", error.message, false);
  }
});

$("refreshBtn").addEventListener("click", () => runTask("刷新", refresh));

$("doctorBtn").addEventListener("click", () => runTask("系统自检", async () => {
  $("doctorSummary").textContent = "运行中";
  renderDoctorResult(null);
  $("doctorSummary").textContent = "运行中";
  const result = await request("/api/doctor", {
    method: "POST",
    body: JSON.stringify({ timeout: 30 })
  });
  renderDoctorResult(result);
  return result.fail ? `自检发现 ${result.fail} 个失败项` : "自检完成";
}));

$("localProxyCheckBtn").addEventListener("click", () => runTask("本地检测", async () => {
  const port = Number($("localProxyCheckPort").value || 0);
  if (!port) throw new Error("没有可检测端口");
  renderLocalProxyCheckProgress(`检测端口 ${port}`);
  await runLocalProxyCheckForPort(port);
  renderLocalProxyCheckProgress();
  return `本地检测完成：${port}`;
}));

$("localProxyCheckAllBtn").addEventListener("click", () => runTask("全部检测", async () => {
  const portList = Object.keys(ports).sort((left, right) => Number(left) - Number(right));
  if (!portList.length) throw new Error("没有可检测端口");
  renderLocalProxyCheckProgress(`检测中 0/${portList.length}`);
  const result = await runLocalProxyCheckForPorts(portList, 3);
  return `一键本地检测完成：通过 ${result.passed}，失败 ${result.failed}`;
}));

$("cancelLocalProxyCheckBtn").addEventListener("click", () => runTask("取消本地检测", async () => {
  if (!activeLocalProxyCheckJobId) throw new Error("没有正在运行的本地检测任务");
  await request(`/api/proxy-check/jobs/${activeLocalProxyCheckJobId}/cancel`, { method: "POST", body: "{}" });
  return "已发送取消本地检测请求";
}));

$("authForm")?.addEventListener("submit", async (event) => {
  event.preventDefault();
  const input = $("adminKeyInput");
  const error = $("authError");
  if (error) {
    error.textContent = "";
    error.classList.remove("shake");
  }
  try {
    await loginWithAdminKey(input?.value || "");
    if (input) input.value = "";
  } catch (exc) {
    if (error) {
      error.textContent = exc.message || "登录失败";
      error.classList.remove("shake");
      void error.offsetWidth;
      error.classList.add("shake");
    }
  }
});

function activateAssignView(view, persist = true) {
  const isRelay = view === "relay";
  document.querySelectorAll(".assign-subtab").forEach((button) => {
    const active = button.dataset.assignView === (isRelay ? "relay" : "local");
    button.classList.toggle("active", active);
    button.setAttribute("aria-selected", String(active));
  });
  $("assignLocalView").classList.toggle("hidden", isRelay);
  $("assignRelayView").classList.toggle("hidden", !isRelay);
  if (persist) localStorage.setItem(ASSIGN_VIEW_KEY, isRelay ? "relay" : "local");
  syncSlidingIndicators();
}

document.querySelectorAll(".assign-subtab").forEach((button) => {
  button.addEventListener("click", () => activateAssignView(button.dataset.assignView));
});
activateAssignView(localStorage.getItem(ASSIGN_VIEW_KEY) || "local", false);

function nextFreeRelayPort(startPort = null) {
  const used = new Set([
    ...Object.keys(ports || {}).map(Number),
    ...pools.map((p) => Number(p.listen_port)),
    ...relayListeners.map((l) => Number(l.listen_port))
  ]);
  if (startPort === null || startPort === undefined) {
    for (let i = 0; i < 120; i += 1) {
      const candidate = 20000 + Math.floor(Math.random() * 40000);
      if (!used.has(candidate)) return candidate;
    }
    startPort = 20100;
  }
  let candidate = startPort;
  while (used.has(candidate) && candidate < 65535) candidate += 1;
  return candidate;
}

function ufwCommandForProtocol(protocol, port) {
  const p = Number(port);
  if (!Number.isInteger(p) || p < 1024 || p > 65535) return "";
  if (protocol === "hysteria2" || protocol === "tuic") return `sudo ufw allow ${p}/udp`;
  if (protocol === "shadowsocks") return `sudo ufw allow ${p}/tcp && sudo ufw allow ${p}/udp`;
  return `sudo ufw allow ${p}/tcp`;
}

function renderRelayStatusBar() {
  $("relayConnectHost").textContent = proxyConnectHost();
  const drift = $("relayDriftBadge");
  const summary = $("relayStatusSummary");
  const applyBtn = $("relayApplyBtn");
  const hasEnabledRoute = relayRoutes.some((r) => r.enabled);
  if (!relayListeners.length || !hasEnabledRoute) {
    drift.textContent = "未配置节点";
    drift.className = "badge idle";
    summary.textContent = "点击「+ 一键新建中转」即可快速搭建";
    applyBtn?.classList.remove("primary");
    return;
  }
  const running = Boolean(statusSnapshot.running);
  const matches = statusSnapshot.config_matches_state !== false;
  if (!running) {
    drift.textContent = "待启动应用";
    drift.className = "badge warn";
  } else if (!matches) {
    drift.textContent = "配置待重载";
    drift.className = "badge bad";
  } else if (statusSnapshot.ready === false) {
    drift.textContent = "启动中";
    drift.className = "badge testing";
  } else {
    drift.textContent = "已应用运行";
    drift.className = "badge ok";
  }
  applyBtn?.classList.toggle("primary", !running || !matches);
  const udpExpected = (statusSnapshot.expected_udp_ports || []).length;
  const udpListening = (statusSnapshot.listening_udp_ports || []).length;
  const activeRoutes = relayRoutes.filter((r) => r.enabled).length;
  summary.textContent = `启用中转 ${activeRoutes}/${relayRoutes.length} · 入口 ${relayListeners.length}${udpExpected ? ` · UDP ${udpListening}/${udpExpected}` : ""}`;
}

function tlsModeLabel(mode) {
  return ({
    self_signed: "一键自签 (insecure=1)",
    acme_cloudflare: "Cloudflare DNS-01 ACME",
    custom_files: "本地证书文件"
  })[mode] || mode;
}

function renderRelayTlsList() {
  $("relayTlsCount").textContent = `${relayTlsProfiles.length} 个证书`;
  const box = $("relayTlsList");
  if (!relayTlsProfiles.length) {
    box.innerHTML = `<div class="empty"><strong>暂无 TLS 证书</strong><span>使用 Hysteria2 / TUIC / AnyTLS / Trojan 时可新建自签或 Cloudflare 自动证书；VLESS Reality 无需证书。</span></div>`;
    return;
  }
  box.innerHTML = relayTlsProfiles.map((profile) => `
    <article class="relay-mini-card">
      <header>
        <strong>${escapeHtml(profile.name)}</strong>
        <span class="badge ${profile.mode === "acme_cloudflare" ? "ok" : "idle"}">${escapeHtml(tlsModeLabel(profile.mode))}</span>
      </header>
      <div class="relay-meta-line">
        <span>域名：${escapeHtml(profile.domain || "localhost")}</span>
        <span>引用：${Number(profile.ref_count || 0)}</span>
        ${profile.has_token ? `<span class="mono">Token ${escapeHtml(profile.cloudflare_api_token_masked || "****")}</span>` : ""}
      </div>
      ${profile.fingerprint_sha256 ? `<div class="relay-meta-line mono" title="${escapeHtml(profile.fingerprint_sha256)}">SHA256: ${escapeHtml(profile.fingerprint_sha256.slice(0, 23))}…</div>` : ""}
      <footer>
        <button type="button" data-tls-edit="${escapeHtml(profile.id)}">编辑</button>
        ${profile.mode === "self_signed" ? `<button type="button" data-tls-regen="${escapeHtml(profile.id)}">重签</button>` : ""}
        <button type="button" data-tls-del="${escapeHtml(profile.id)}">删除</button>
      </footer>
    </article>`).join("");
}

function renderRelayListeners() {
  const box = $("relayListenerList");
  if (!relayListeners.length) {
    box.innerHTML = `<div class="empty"><strong>暂无接入入口</strong><span>点击页面顶部「+ 一键新建中转」或右侧「+ 新建入口」即可创建 VPS 公网接入入口。</span></div>`;
    return;
  }
  box.innerHTML = relayListeners.map((item) => {
    const stack = [item.uses_tcp ? "TCP" : "", item.uses_udp ? "UDP" : ""].filter(Boolean).join("+");
    const statusOk = item.port_status?.ok !== false;
    return `
    <article class="relay-mini-card">
      <header>
        <div>
          <strong>${escapeHtml(item.name)}</strong>
          <span class="mono">:${Number(item.listen_port)} (${stack})</span>
        </div>
        <span class="badge ${item.enabled ? (statusOk ? "ok" : "bad") : "idle"}">${item.enabled ? escapeHtml(item.port_status?.label || "可用") : "停用"}</span>
      </header>
      <div class="relay-meta-line">
        ${protocolChip(item.protocol)}
        <span>${escapeHtml(item.tls_mode === "reality" ? `Reality (${item.reality_server_name})` : item.tls_mode === "tls" ? `TLS (${item.tls_profile_name || item.tls_profile_id})` : "Plain")}</span>
        <span>${item.effective_single_user ? "独立单端口" : "单端口多用户"}</span>
        <span>挂载节点：${Number(item.route_count || 0)}</span>
      </div>
      <footer>
        <button type="button" data-listener-edit="${escapeHtml(item.id)}">编辑</button>
        ${(item.tls_mode === "reality" || (item.protocol === "shadowsocks" && !item.effective_single_user)) ? `<button type="button" data-listener-keygen="${escapeHtml(item.id)}">重置密钥</button>` : ""}
        <button type="button" data-listener-del="${escapeHtml(item.id)}">删除</button>
      </footer>
    </article>`;
  }).join("");
}

let _flashRouteId = "";
let _relayRouteFilter = "all";
let _relayRouteQuery = "";
let _relayBatchChecking = false;

function relayRouteModeLabel(route) {
  if (route.target_type === "direct") return "VPS 直连";
  if (route.target_type === "selector") {
    const count = (route.selector_candidates || []).length;
    return count ? `热切换组 (${count})` : "热切换组";
  }
  if (route.target_type === "pool") return "节点池轮换";
  return "单节点出站";
}

function getFilteredRelayRoutes() {
  const kw = (_relayRouteQuery || "").trim().toLowerCase();
  return relayRoutes.filter((route) => {
    if (_relayRouteFilter === "enabled" && !route.enabled) return false;
    if (_relayRouteFilter === "disabled" && route.enabled) return false;
    if (!kw) return true;
    const live = relayCheckResults[route.id];
    const targetNode = route.target_type === "node" ? nodes.find((n) => n.tag === route.target_node_tag) : null;
    const hay = [
      route.name,
      route.listener_protocol,
      route.listener_port,
      route.public_port,
      route.public_host,
      route.remark,
      route.target_summary,
      live?.exit_ip || route.exit_ip,
      live?.geoip?.country || route.geoip?.country,
      live?.geoip?.city || route.geoip?.city,
      targetNode ? nodeRelaySearchText(targetNode) : "",
    ].filter(Boolean).join(" ").toLowerCase();
    return hay.includes(kw);
  });
}

function renderRelayRouteTable() {
  const box = $("relayRouteTable");
  const toolbar = $("relayRouteToolbar");
  const hasRoutes = relayRoutes.length > 0;
  toolbar?.classList.toggle("hidden", !hasRoutes);
  document.querySelectorAll("#relayRouteFilterGroup [data-relay-route-filter]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.relayRouteFilter === _relayRouteFilter);
  });
  if (!hasRoutes) {
    box.innerHTML = `
      <div class="relay-empty-presets">
        <button type="button" class="relay-preset-card preset-vless" data-wizard-preset="vless">
          <div class="preset-top">
            <span class="ico"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="M12 3l8 4v5c0 5-3.5 8-8 9-4.5-1-8-4-8-9V7l8-4z" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"/></svg></span>
            <span class="preset-badge">TCP · 推荐</span>
          </div>
          <strong>VLESS Reality 直连</strong>
          <span>免域名、免证书、TCP Vision 伪装，随机高位端口一键直出。</span>
          <div class="preset-flow mono">客户端 → 随机端口 → VPS 直连</div>
          <span class="preset-cta">立即搭建 →</span>
        </button>
        <button type="button" class="relay-preset-card preset-hy2" data-wizard-preset="hysteria2">
          <div class="preset-top">
            <span class="ico"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="M13 2L4 14h7l-1 8 9-12h-7l1-8z" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"/></svg></span>
            <span class="preset-badge">UDP · QUIC</span>
          </div>
          <strong>Hysteria2 高速通道</strong>
          <span>QUIC 拥塞控制，弱网/跨海吞吐极佳，自动签发 10 年证书。</span>
          <div class="preset-flow mono">客户端 → 随机 UDP → VPS/代理</div>
          <span class="preset-cta">立即搭建 →</span>
        </button>
        <button type="button" class="relay-preset-card preset-chain" data-wizard-preset="custom">
          <div class="preset-top">
            <span class="ico"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="M4 7h11l-3-3m3 3-3 3M20 17H9l3-3m-3 3 3 3" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg></span>
            <span class="preset-badge">链式 / 热切换</span>
          </div>
          <strong>自定义链式出口</strong>
          <span>接入家宽 HTTP/SOCKS5 或多节点热切换组，1 步创建并启动。</span>
          <div class="preset-flow mono">客户端 → 中转 → 热切出口</div>
          <span class="preset-cta">自定义编排 →</span>
        </button>
      </div>`;
    return;
  }

  const visibleRoutes = getFilteredRelayRoutes();
  if (!visibleRoutes.length) {
    box.innerHTML = `<div class="empty"><strong>没有匹配的中转节点</strong><span>当前搜索或状态筛选条件下无匹配条目。</span><button type="button" data-reset-relay-filter="1">重置筛选</button></div>`;
    return;
  }

  box.innerHTML = `
    <div class="relay-route-grid">${visibleRoutes.map((route) => {
      const live = relayCheckResults[route.id];
      const targetNode = route.target_type === "node" ? nodes.find((n) => n.tag === route.target_node_tag) : null;
      const exitIp = live?.exit_ip || route.exit_ip || "";
      const geo = live?.geoip || route.geoip || null;
      let exitControlHtml = `<span class="relay-exit-pill" title="${escapeHtml(route.target_summary)}">${escapeHtml(route.target_summary)}</span>`;
      if (route.target_type === "selector" && (route.selector_candidates || []).length) {
        const orderedCandidates = [...route.selector_candidates].sort((a, b) => {
          if (a.tag === "direct") return -1;
          if (b.tag === "direct") return 1;
          const na = nodes.find((n) => n.tag === a.tag);
          const nb = nodes.find((n) => n.tag === b.tag);
          if (!na && !nb) return 0;
          if (!na) return 1;
          if (!nb) return -1;
          const ka = relayIpCompositeRank(na);
          const kb = relayIpCompositeRank(nb);
          for (let i = 0; i < ka.length; i += 1) {
            if (ka[i] < kb[i]) return -1;
            if (ka[i] > kb[i]) return 1;
          }
          return 0;
        });
        exitControlHtml = `
          <select class="relay-inline-select" data-relay-switch-route="${escapeHtml(route.id)}" aria-label="热切换 ${escapeHtml(route.name)} 出口">
            ${orderedCandidates.map((c) => {
              const candNode = c.tag === "direct" ? null : nodes.find((n) => n.tag === c.tag);
              const suffix = candNode ? nodeIpIntelPlainTag(candNode) : "";
              return `<option value="${escapeHtml(c.tag)}" ${c.tag === route.active_exit_tag ? "selected" : ""}>${escapeHtml(c.label)}${escapeHtml(suffix)}</option>`;
            }).join("")}
          </select>`;
      }
      const liveHtml = live
        ? (live.alive ? `<span class="badge ok">${Number(live.delay || 0)}ms</span>` : `<span class="badge bad" title="${escapeHtml(live.error || "失败")}">失败</span>`)
        : `<span class="badge idle">未验真</span>`;
      const flashAttr = _flashRouteId === route.id ? ' data-flash="ok"' : "";
      const hostPort = `${route.public_host || "-"}:${route.public_port || route.listener_port || "-"}`;
      return `
      <article class="relay-route-card" data-enabled="${route.enabled ? "true" : "false"}"${flashAttr}>
        <div class="relay-route-head">
          <div class="relay-route-title">
            ${protocolChip(route.listener_protocol || "-")}
            <strong title="${escapeHtml(route.name)}">${escapeHtml(route.name)}</strong>
            ${route.remark ? `<small class="muted">${escapeHtml(route.remark)}</small>` : ""}
          </div>
          <div class="relay-route-mini-actions">
            <button type="button" class="relay-route-toggle" data-route-toggle="${escapeHtml(route.id)}" data-active="${route.enabled ? "true" : "false"}" title="${route.enabled ? "点击停用此中转" : "点击启用此中转"}">${route.enabled ? "已启用" : "已停用"}</button>
            <button type="button" data-route-edit="${escapeHtml(route.id)}">编辑</button>
            <button type="button" class="danger-soft" data-route-del="${escapeHtml(route.id)}">删除</button>
          </div>
        </div>
        <div class="relay-chain-well">
          <div class="relay-chain-row">
            <span class="relay-hop-label">接入</span>
            <button type="button" class="relay-hop-addr mono" data-route-copy="${escapeHtml(route.id)}" title="点击复制节点链接">${escapeHtml(hostPort)}</button>
            ${route.ufw_command ? `<button type="button" class="relay-ufw-chip" data-copy-ufw="${escapeHtml(route.ufw_command)}" title="点击复制放行命令：${escapeHtml(route.ufw_command)}">放行:${escapeHtml(String(route.listener_port || ""))}</button>` : ""}
          </div>
          <div class="relay-chain-row">
            <span class="relay-hop-label">出口</span>
            ${exitControlHtml}
            ${route.http_udp_protected ? `<span class="relay-quic-badge" title="已启用 sniff + hijack-dns + udp:443 reject">QUIC 保护</span>` : ""}
          </div>
        </div>
        <div class="relay-route-telemetry">
          ${liveHtml}
          ${exitIp ? `<span class="mono">${escapeHtml(exitIp)}</span>` : ""}
          ${geo ? geoChipHtml({ geoip: geo }) : ""}
          ${targetNode?.ip_intel ? `<span class="node-card-intel">${nodeIpIntelChipsHtml(targetNode)}</span>` : ""}
        </div>
        <div class="relay-route-foot">
          <span class="relay-route-foot-meta">${escapeHtml(relayRouteModeLabel(route))}</span>
          <div class="port-btn-group">
            <button type="button" data-route-check="${escapeHtml(route.id)}">验真</button>
            <button type="button" data-route-export="${escapeHtml(route.id)}">二维码</button>
            <button type="button" class="primary-soft" data-route-copy="${escapeHtml(route.id)}">复制链接</button>
          </div>
        </div>
      </article>`;
    }).join("")}</div>`;
  _flashRouteId = "";
}

function renderRelayWorkspace() {
  renderRelayStatusBar();
  renderRelayTlsList();
  renderRelayListeners();
  renderRelayRouteTable();
}

function syncTlsFormVisibility() {
  const mode = $("relayTlsMode").value;
  $("relayTlsDomainWrap").classList.toggle("hidden", mode === "custom_files");
  $("relayTlsAcmeWrap").classList.toggle("hidden", mode !== "acme_cloudflare");
  $("relayTlsFilesWrap").classList.toggle("hidden", mode !== "custom_files");
}

const RELAY_DRAWER_FORM_IDS = ["relayWizardForm", "relayRouteForm", "relayListenerForm", "relayTlsForm"];
let _lastDrawerTrigger = null;

function syncOverlayInert() {
  const modalOpen = !$("relayModal")?.classList.contains("hidden");
  const drawerOpen = !$("relayDrawer")?.classList.contains("hidden");
  const appShell = document.querySelector(".app-shell");
  if (appShell && "inert" in appShell) appShell.inert = modalOpen || drawerOpen;
}

function openRelayDrawer(formId) {
  const drawer = $("relayDrawer");
  if (!drawer) return;
  const wasHidden = drawer.classList.contains("hidden");
  if (wasHidden && document.activeElement instanceof HTMLElement && !drawer.contains(document.activeElement)) {
    _lastDrawerTrigger = document.activeElement;
  }
  RELAY_DRAWER_FORM_IDS.forEach((id) => {
    $(id)?.classList.toggle("hidden", id !== formId);
  });
  drawer.classList.remove("hidden");
  document.body.classList.add("drawer-open");
  syncOverlayInert();
  const form = $(formId);
  const body = form?.querySelector(".relay-drawer-body");
  if (body) body.scrollTop = 0;
  requestAnimationFrame(() => {
    const firstFocus = form?.querySelector('input:not([type="hidden"]):not([disabled]), select:not([disabled]), button:not([disabled])');
    firstFocus?.focus();
  });
}

function closeRelayDrawer() {
  _wizardPortReqSeq += 1;
  const drawer = $("relayDrawer");
  if (!drawer) return;
  drawer.classList.add("hidden");
  RELAY_DRAWER_FORM_IDS.forEach((id) => $(id)?.classList.add("hidden"));
  document.body.classList.remove("drawer-open");
  syncOverlayInert();
  if (_lastDrawerTrigger && _lastDrawerTrigger.isConnected) {
    _lastDrawerTrigger.focus();
  }
  _lastDrawerTrigger = null;
}

function openTlsForm(profile = null) {
  $("relayTlsFormTitle").textContent = profile ? "编辑 TLS 证书" : "新建 TLS 证书";
  $("relayTlsId").value = profile?.id || "";
  $("relayTlsName").value = profile?.name || "";
  $("relayTlsMode").value = profile?.mode || "self_signed";
  $("relayTlsDomain").value = profile?.domain || "";
  $("relayTlsToken").value = "";
  $("relayTlsEmail").value = profile?.acme_email || "";
  $("relayTlsCertPath").value = profile?.cert_path || "";
  $("relayTlsKeyPath").value = profile?.key_path || "";
  syncTlsFormVisibility();
  openRelayDrawer("relayTlsForm");
}

function syncListenerFormVisibility() {
  const proto = $("relayListenerProtocol").value;
  const tlsSelect = $("relayListenerTlsMode");
  if (proto === "vless" && !["reality", "tls"].includes(tlsSelect.value)) tlsSelect.value = "reality";
  else if (["hysteria2", "tuic", "anytls", "trojan"].includes(proto)) tlsSelect.value = "tls";
  else if (proto === "shadowsocks") tlsSelect.value = "none";

  const tlsMode = tlsSelect.value;
  const isReality = proto === "vless" && tlsMode === "reality";
  const allowTransport = ["vless", "vmess", "trojan"].includes(proto) && !isReality;
  const transport = $("relayListenerTransport").value;
  const obfsType = $("relayListenerObfsType").value;

  $("relayListenerTlsProfileWrap").classList.toggle("hidden", tlsMode !== "tls");
  $("relayListenerRealityWrap").classList.toggle("hidden", !isReality);
  $("relayListenerTransportWrap").classList.toggle("hidden", !allowTransport);
  $("relayListenerWsPathWrap").classList.toggle("hidden", !(allowTransport && transport === "ws"));
  $("relayListenerWsHostWrap").classList.toggle("hidden", !(allowTransport && transport === "ws"));
  $("relayListenerGrpcWrap").classList.toggle("hidden", !(allowTransport && transport === "grpc"));
  $("relayListenerHy2Wrap").classList.toggle("hidden", proto !== "hysteria2");
  $("relayListenerObfsPassWrap").classList.toggle("hidden", !(proto === "hysteria2" && obfsType === "salamander"));
  $("relayListenerTuicWrap").classList.toggle("hidden", proto !== "tuic");
  $("relayListenerSsWrap").classList.toggle("hidden", proto !== "shadowsocks");

  const profileSelect = $("relayListenerTlsProfile");
  const prev = profileSelect.value;
  profileSelect.innerHTML = relayTlsProfiles.length
    ? relayTlsProfiles.map((p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)} (${escapeHtml(p.mode)})</option>`).join("")
    : `<option value="">请先在下方创建 TLS 证书</option>`;
  if (prev && relayTlsProfiles.some((p) => p.id === prev)) profileSelect.value = prev;
}

function openListenerForm(listener = null, preset = null) {
  $("relayListenerFormTitle").textContent = listener ? "编辑协议入口" : "新建协议入口";
  $("relayListenerId").value = listener?.id || "";
  $("relayListenerName").value = listener?.name || preset?.name || "";
  $("relayListenerProtocol").value = listener?.protocol || preset?.protocol || "vless";
  $("relayListenerPort").value = String(listener?.listen_port || preset?.port || nextFreeRelayPort(8443));
  $("relayListenerListenHost").value = listener?.listen_host || "";
  $("relayListenerPublicHost").value = listener?.public_host || "";
  $("relayListenerPublicPort").value = listener?.public_port ? String(listener.public_port) : "";
  $("relayListenerEnabled").checked = listener ? Boolean(listener.enabled) : true;
  $("relayListenerSingleUser").checked = Boolean(listener?.single_user);
  $("relayListenerTlsMode").value = listener?.tls_mode || preset?.tlsMode || (listener?.protocol === "vless" || preset?.protocol === "vless" ? "reality" : "tls");
  $("relayListenerRealitySni").value = listener?.reality_server_name || "www.microsoft.com";
  $("relayListenerRealityPort").value = String(listener?.reality_handshake_port || 443);
  $("relayListenerFlow").value = listener?.flow || "xtls-rprx-vision";
  $("relayListenerTransport").value = listener?.transport_type || "tcp";
  $("relayListenerWsPath").value = listener?.ws_path || "/ws";
  $("relayListenerWsHost").value = listener?.ws_host || "";
  $("relayListenerGrpcService").value = listener?.grpc_service_name || "grpc";
  $("relayListenerUpMbps").value = String(listener?.up_mbps ?? 0);
  $("relayListenerDownMbps").value = String(listener?.down_mbps ?? 0);
  $("relayListenerObfsType").value = listener?.obfs_type || "none";
  $("relayListenerObfsPass").value = listener?.obfs_password || "";
  $("relayListenerCongestion").value = listener?.congestion_control || "bbr";
  $("relayListenerZeroRtt").checked = Boolean(listener?.zero_rtt_handshake);
  $("relayListenerSsMethod").value = listener?.ss_method || "2022-blake3-aes-128-gcm";
  syncListenerFormVisibility();
  const desiredTlsProfile = listener?.tls_profile_id || preset?.tlsProfileId;
  if (desiredTlsProfile && relayTlsProfiles.some((p) => p.id === desiredTlsProfile)) {
    $("relayListenerTlsProfile").value = desiredTlsProfile;
  }
  openRelayDrawer("relayListenerForm");
}

const RELAY_WIZARD_PICKER_CFG = {
  hiddenId: "relayWizardNodeTag",
  selectedId: "relayWizardNodeSelected",
  searchId: "relayWizardNodeSearch",
  sortId: "relayWizardNodeSort",
  filtersId: "relayWizardNodeFilters",
  listId: "relayWizardNodeList",
  activeFilter: "all",
};

const RELAY_ROUTE_PICKER_CFG = {
  hiddenId: "relayRouteNodeTag",
  selectedId: "relayRouteNodeSelected",
  searchId: "relayRouteNodeSearch",
  sortId: "relayRouteNodeSort",
  filtersId: "relayRouteNodeFilters",
  listId: "relayRouteNodeList",
  activeFilter: "all",
};

function matchesRelayPickerFilter(node, filter) {
  if (!filter || filter === "all") return true;
  if (filter === "native") return node?.ip_intel?.is_broadcast === false;
  if (filter === "residential") return ["residential", "mobile"].includes(String(node?.ip_intel?.ip_type || "").toLowerCase());
  if (filter === "low_risk") return Boolean(node?.ip_intel) && Number(node.ip_intel.score) < 35;
  if (filter === "alive") return Boolean(node?.latency?.alive);
  return true;
}

function renderRelayExitPicker(cfg, { autoPickFirst = false, scrollSelected = false } = {}) {
  const hiddenEl = $(cfg.hiddenId);
  const listEl = $(cfg.listId);
  const selectedEl = $(cfg.selectedId);
  if (!hiddenEl || !listEl || !selectedEl) return;

  const filterHost = $(cfg.filtersId);
  if (filterHost) {
    filterHost.querySelectorAll("[data-picker-filter]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.pickerFilter === (cfg.activeFilter || "all"));
    });
  }

  const sortMode = $(cfg.sortId)?.value || "ip_quality";
  const keyword = ($(cfg.searchId)?.value || "").trim().toLowerCase();
  const sorted = sortRelayExitNodes(nodes, sortMode);

  let currentTag = hiddenEl.value || "";
  if (autoPickFirst && (!currentTag || !sorted.some((n) => n.tag === currentTag))) {
    currentTag = sorted[0]?.tag || "";
    hiddenEl.value = currentTag;
  }

  const currentNode = sorted.find((n) => n.tag === currentTag) || nodes.find((n) => n.tag === currentTag) || null;
  selectedEl.textContent = nodeRelaySelectedSummaryText(currentNode);

  if (!sorted.length) {
    listEl.innerHTML = `<div class="muted" style="padding:10px 6px;font-size:12px">节点库为空，请先去「节点」页导入节点（也可先用 VPS 直连模式）。</div>`;
    return;
  }

  const filtered = sorted.filter((n) => {
    if (!matchesRelayPickerFilter(n, cfg.activeFilter)) return false;
    return !keyword || nodeRelaySearchText(n).includes(keyword);
  });
  if (!filtered.length) {
    listEl.innerHTML = `<div class="muted" style="padding:10px 6px;font-size:12px">未找到符合当前筛选条件的出口节点。</div>`;
    return;
  }

  listEl.innerHTML = filtered.map((node) => {
    const selected = node.tag === currentTag;
    const delayHtml = node.latency?.alive && node.latency.delay !== null
      ? `<span class="badge ok">${Number(node.latency.delay)}ms</span>`
      : (node.latency && !node.latency.alive ? `<span class="badge bad">失败</span>` : `<span class="badge idle">未测</span>`);
    const exitIp = node.latency?.exit_ip ? `<span class="relay-exit-option-meta mono">${escapeHtml(node.latency.exit_ip)}</span>` : "";
    const intelHtml = node.ip_intel
      ? nodeIpIntelChipsHtml(node)
      : `<span class="node-intel-chip">未检 IP</span>`;
    return `
      <button type="button" class="relay-exit-option" role="option" data-relay-pick-tag="${escapeHtml(node.tag)}" aria-selected="${selected ? "true" : "false"}">
        <span class="relay-exit-option-main">
          ${protocolChip(node.type || "-")}
          <span class="relay-exit-option-name" title="${escapeHtml(node.name)}">${escapeHtml(node.name)}</span>
          ${exitIp}
          ${delayHtml}
        </span>
        <span class="relay-exit-option-intel">${intelHtml}</span>
      </button>`;
  }).join("");

  if (scrollSelected) {
    requestAnimationFrame(() => {
      listEl.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: "nearest" });
    });
  }
}

function wireRelayExitPicker(cfg) {
  $(cfg.searchId)?.addEventListener("input", () => renderRelayExitPicker(cfg, { autoPickFirst: false }));
  $(cfg.sortId)?.addEventListener("change", () => renderRelayExitPicker(cfg, { autoPickFirst: false }));
  $(cfg.filtersId)?.addEventListener("click", (event) => {
    const chip = event.target.closest("[data-picker-filter]");
    if (!chip) return;
    cfg.activeFilter = chip.dataset.pickerFilter || "all";
    renderRelayExitPicker(cfg, { autoPickFirst: false });
  });
  $(cfg.listId)?.addEventListener("click", (event) => {
    const optionBtn = event.target.closest("[data-relay-pick-tag]");
    if (!optionBtn) return;
    $(cfg.hiddenId).value = optionBtn.dataset.relayPickTag;
    renderRelayExitPicker(cfg, { autoPickFirst: false });
  });
}

function renderRelaySelectorCandidatesList({ containerId, searchId, selectedTagsSet, emptyHtml }) {
  const box = $(containerId);
  if (!box) return;
  const sorted = sortRelayExitNodes(nodes, "ip_quality");
  if (!sorted.length) {
    box.innerHTML = emptyHtml;
    return;
  }
  box.innerHTML = sorted.map((n) => {
    const ip = n.latency?.exit_ip ? ` (${n.latency.exit_ip})` : "";
    const delay = n.latency?.alive && n.latency.delay !== null ? ` · ${n.latency.delay}ms` : "";
    const checked = selectedTagsSet.has(n.tag) ? "checked" : "";
    const intel = n.ip_intel ? `<span class="relay-exit-option-intel">${nodeIpIntelChipsHtml(n)}</span>` : "";
    return `<label data-search-text="${escapeHtml(nodeRelaySearchText(n))}"><input type="checkbox" value="${escapeHtml(n.tag)}" ${checked}><span>[${escapeHtml(n.type.toUpperCase())}] ${escapeHtml(n.name)}${escapeHtml(ip)}${escapeHtml(delay)}</span>${intel}</label>`;
  }).join("");
  filterRelaySelectorCandidates(containerId, searchId);
}

function filterRelaySelectorCandidates(containerId, searchId) {
  const kw = ($(searchId)?.value || "").trim().toLowerCase();
  const box = $(containerId);
  if (!box) return;
  box.querySelectorAll("label").forEach((lbl) => {
    const hay = lbl.dataset.searchText || lbl.textContent.toLowerCase();
    lbl.classList.toggle("hidden", Boolean(kw && !hay.includes(kw)));
  });
}

function syncRelaySelectorDefaultSelect({ selectId, includeDirectId, candidatesId, preferredDefault = "" }) {
  const select = $(selectId);
  if (!select) return;
  const prev = preferredDefault || select.value;
  const options = [];
  if ($(includeDirectId)?.checked) {
    options.push({ tag: "direct", label: "VPS 直连本机 IP (direct)" });
  }
  document.querySelectorAll(`#${candidatesId} input[type='checkbox']:checked`).forEach((box) => {
    const node = nodes.find((n) => n.tag === box.value);
    const label = node
      ? `[${node.type.toUpperCase()}] ${node.name}${nodeIpIntelPlainTag(node)}`
      : box.value;
    options.push({ tag: box.value, label });
  });
  select.innerHTML = options.length
    ? options.map((opt) => `<option value="${escapeHtml(opt.tag)}">${escapeHtml(opt.label)}</option>`).join("")
    : `<option value="">请至少勾选 1 个候选出口</option>`;
  if (prev && options.some((o) => o.tag === prev)) select.value = prev;
}

function syncRouteSelectorDefaultOptions(preferredDefault = "") {
  syncRelaySelectorDefaultSelect({
    selectId: "relayRouteSelectorDefault",
    includeDirectId: "relayRouteSelectorIncludeDirect",
    candidatesId: "relayRouteSelectorCandidates",
    preferredDefault,
  });
}

function syncRouteFormVisibility() {
  const targetType = $("relayRouteTargetType").value;
  const poolOpt = $("relayRouteTargetType").querySelector('option[value="pool"]');
  if (poolOpt) {
    poolOpt.classList.toggle("hidden", pools.length === 0);
    poolOpt.hidden = pools.length === 0;
    poolOpt.disabled = pools.length === 0;
  }
  if (targetType === "pool" && !pools.length) {
    $("relayRouteTargetType").value = "direct";
  }
  const activeType = $("relayRouteTargetType").value;
  $("relayRouteNodeWrap").classList.toggle("hidden", activeType !== "node");
  $("relayRoutePoolWrap").classList.toggle("hidden", activeType !== "pool");
  $("relayRouteSelectorWrap").classList.toggle("hidden", activeType !== "selector");
}

function openRouteForm(route = null) {
  if (!relayListeners.length) {
    openRelayWizard("vless");
    showNotice("已为您打开一键向导，创建时将自动配套监听入口", "info");
    return;
  }
  $("relayRouteFormTitle").textContent = route ? `编辑中转节点 · ${route.name}` : "新建独立路由";
  $("relayRouteId").value = route?.id || "";
  $("relayRouteName").value = route?.name || "";
  $("relayRouteListener").innerHTML = relayListeners.map((l) => `<option value="${escapeHtml(l.id)}">${escapeHtml(l.name)} (:${l.listen_port} ${l.protocol})</option>`).join("");
  if (route?.listener_id) $("relayRouteListener").value = route.listener_id;
  $("relayRouteTargetType").value = route?.target_type || "direct";
  $("relayRouteEnabled").checked = route ? Boolean(route.enabled) : true;
  $("relayRouteRemark").value = route?.remark || "";
  $("relayRouteApplyNow").checked = true;

  RELAY_ROUTE_PICKER_CFG.activeFilter = "all";
  $("relayRouteNodeSearch").value = "";
  $("relayRouteNodeSort").value = "ip_quality";
  $("relayRouteNodeTag").value = route?.target_node_tag || "";
  renderRelayExitPicker(RELAY_ROUTE_PICKER_CFG, { autoPickFirst: true, scrollSelected: true });

  $("relayRoutePoolId").innerHTML = pools.length
    ? pools.map((p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)} (:${p.listen_port}${p.enabled ? "" : " · 未启用"})</option>`).join("")
    : `<option value="">暂无节点池</option>`;
  if (route?.target_pool_id) $("relayRoutePoolId").value = route.target_pool_id;

  const selectedSet = new Set(route?.selector_node_tags || []);
  $("relayRouteSelectorIncludeDirect").checked = Boolean(route?.selector_include_direct);
  $("relayRouteSelectorSearch").value = "";
  renderRelaySelectorCandidatesList({
    containerId: "relayRouteSelectorCandidates",
    searchId: "relayRouteSelectorSearch",
    selectedTagsSet: selectedSet,
    emptyHtml: `<span class="muted">请先去「节点」页导入节点</span>`,
  });
  syncRouteSelectorDefaultOptions(route?.selector_default_tag || "");
  syncRouteFormVisibility();
  openRelayDrawer("relayRouteForm");
}

function openRelayModal(title, bodyHtml, { initialFocusSelector = "", wide = false } = {}) {
  const modal = $("relayModal");
  if (_activeConfirmResolver) {
    const resolve = _activeConfirmResolver;
    _activeConfirmResolver = null;
    resolve(false);
  }
  const wasHidden = modal.classList.contains("hidden");
  if (wasHidden && document.activeElement instanceof HTMLElement && !modal.contains(document.activeElement)) {
    _lastModalTrigger = document.activeElement;
  }
  modal.querySelector(".relay-modal-card")?.classList.toggle("is-wide", Boolean(wide));
  $("relayModalTitle").textContent = title;
  $("relayModalBody").innerHTML = bodyHtml;
  modal.classList.remove("hidden");
  document.body.classList.add("modal-open");
  syncOverlayInert();
  requestAnimationFrame(() => {
    const target = (initialFocusSelector ? modal.querySelector(initialFocusSelector) : null)
      || modal.querySelector("#relayModalBody button, #relayModalBody input, #relayModalBody select, #relayModalBody textarea")
      || $("relayModalCloseBtn");
    target?.focus();
  });
}

function closeRelayModal() {
  if (_activeConfirmResolver) {
    const resolve = _activeConfirmResolver;
    _activeConfirmResolver = null;
    resolve(false);
  }
  _ipReconState = null;
  _subModalState = null;
  _routeExportState = null;
  $("relayModal").classList.add("hidden");
  $("relayModal").querySelector(".relay-modal-card")?.classList.remove("is-wide");
  $("relayModalBody").innerHTML = "";
  document.body.classList.remove("modal-open");
  syncOverlayInert();
  if (_lastModalTrigger && _lastModalTrigger.isConnected) {
    _lastModalTrigger.focus();
  }
  _lastModalTrigger = null;
}

$("relayModal").addEventListener("keydown", (event) => {
  if (event.key !== "Tab") return;
  const focusable = Array.from(
    $("relayModal").querySelectorAll('button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])')
  ).filter((el) => el.offsetParent !== null);
  if (!focusable.length) return;
  const first = focusable[0];
  const last = focusable[focusable.length - 1];
  if (event.shiftKey && (document.activeElement === first || !$("relayModal").contains(document.activeElement))) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && document.activeElement === last) {
    event.preventDefault();
    first.focus();
  }
});

let _wizardPortReqSeq = 0;
let _wizardPortTouched = false;
let _wizardSubmitting = false;

function renderWizardFirewallHint() {
  const box = $("relayWizardFirewallHint");
  if (!box) return;
  const proto = $("relayWizardProtocol")?.value || "vless";
  const port = Number($("relayWizardPort")?.value || 0);
  const cmd = ufwCommandForProtocol(proto, port);
  if (!cmd) {
    box.classList.add("hidden");
    box.innerHTML = "";
    return;
  }
  box.classList.remove("hidden");
  box.innerHTML = `<span>若服务端开启了 UFW 防火墙，创建后请放行端口：<code class="mono">${escapeHtml(cmd)}</code></span><button type="button" data-copy-ufw="${escapeHtml(cmd)}">复制命令</button>`;
}

async function applyWizardSuggestedPort({ protocol, startPort = null, force = false } = {}) {
  const seq = ++_wizardPortReqSeq;
  const port = await fetchSuggestedRelayPort(protocol, startPort);
  if (seq !== _wizardPortReqSeq) return null;
  const form = $("relayWizardForm");
  if (!form || form.classList.contains("hidden")) return null;
  if ($("relayWizardProtocol")?.value !== protocol) return null;
  if (!force && _wizardPortTouched) return null;
  $("relayWizardPort").value = String(port);
  renderWizardFirewallHint();
  return port;
}

async function fetchSuggestedRelayPort(protocol = "vless", startPort = null) {
  try {
    const query = startPort !== null && startPort !== undefined
      ? `/api/relay/suggest-port?protocol=${encodeURIComponent(protocol)}&start_port=${Number(startPort)}`
      : `/api/relay/suggest-port?protocol=${encodeURIComponent(protocol)}`;
    const res = await request(query);
    if (res?.port) return Number(res.port);
  } catch (e) {
    /* fallback cleanly */
  }
  return nextFreeRelayPort(startPort);
}

function syncWizardSelectorDefaultOptions(preferredDefault = "") {
  syncRelaySelectorDefaultSelect({
    selectId: "relayWizardSelectorDefault",
    includeDirectId: "relayWizardSelectorIncludeDirect",
    candidatesId: "relayWizardSelectorCandidates",
    preferredDefault,
  });
}

function syncWizardVisibility() {
  const proto = $("relayWizardProtocol").value;
  const needTls = ["hysteria2", "tuic", "anytls", "trojan"].includes(proto);
  $("relayWizardTlsProfileWrap").classList.toggle("hidden", !needTls);
  const hintMap = {
    vless: "VLESS Reality 自动生成 X25519 密钥对并伪装目标站点，无需域名或 TLS 证书。",
    hysteria2: "Hysteria2 (UDP QUIC) 需配合 TLS 证书；选「自动」将自动签发 10 年自签证书。",
    tuic: "TUIC (QUIC BBR) 需配合 TLS 证书；选「自动」将自动签发 10 年自签证书。",
    anytls: "AnyTLS 需配合 TLS 证书；选「自动」将自动签发 10 年自签证书。",
    trojan: "Trojan 需配合 TLS 证书；选「自动」将自动签发 10 年自签证书。",
    shadowsocks: "Shadowsocks 2022 自动生成加密主密钥，支持单端口多用户独立密钥。",
    vmess: "VMess 使用原生 AEAD 传输，自动生成客户端 UUID。"
  };
  $("relayWizardTlsHint").textContent = hintMap[proto] || "";

  const targetSelect = $("relayWizardTargetType");
  const poolOpt = targetSelect.querySelector('option[value="pool"]');
  if (poolOpt) {
    poolOpt.classList.toggle("hidden", pools.length === 0);
    poolOpt.hidden = pools.length === 0;
    poolOpt.disabled = pools.length === 0;
  }
  if (targetSelect.value === "pool" && pools.length === 0) targetSelect.value = "direct";

  const targetType = targetSelect.value;
  $("relayWizardNodeWrap").classList.toggle("hidden", targetType !== "node");
  $("relayWizardPoolWrap").classList.toggle("hidden", targetType !== "pool");
  $("relayWizardSelectorWrap").classList.toggle("hidden", targetType !== "selector");
}

async function openRelayWizard(preset = "vless") {
  const proto = preset === "custom" ? "vless" : preset;
  $("relayWizardProtocol").value = proto;
  $("relayWizardName").value = "";

  const tlsSelect = $("relayWizardTlsProfile");
  tlsSelect.innerHTML = [
    `<option value="__auto__">自动（优先复用或签发 10 年自签证书）</option>`,
    ...relayTlsProfiles.map((p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)} (${escapeHtml(p.mode)})</option>`)
  ].join("");
  tlsSelect.value = relayTlsProfiles[0]?.id || "__auto__";

  const sortedNodes = sortRelayExitNodes(nodes, "ip_quality");
  RELAY_WIZARD_PICKER_CFG.activeFilter = "all";
  $("relayWizardNodeSearch").value = "";
  $("relayWizardNodeSort").value = "ip_quality";
  $("relayWizardNodeTag").value = "";
  renderRelayExitPicker(RELAY_WIZARD_PICKER_CFG, { autoPickFirst: true, scrollSelected: true });

  $("relayWizardPoolId").innerHTML = pools.length
    ? pools.map((p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)} (:${p.listen_port}${p.enabled ? "" : " · 未启用"})</option>`).join("")
    : `<option value="">暂无节点池</option>`;

  const aliveTopTags = new Set(sortedNodes.filter((n) => !(n.latency && !n.latency.alive)).slice(0, 3).map((n) => n.tag));
  $("relayWizardSelectorIncludeDirect").checked = true;
  $("relayWizardSelectorSearch").value = "";
  renderRelaySelectorCandidatesList({
    containerId: "relayWizardSelectorCandidates",
    searchId: "relayWizardSelectorSearch",
    selectedTagsSet: aliveTopTags,
    emptyHtml: `<span class="muted">当前节点库为空；可直接勾选「包含 VPS 直连」</span>`,
  });

  $("relayWizardTargetType").value = preset === "custom" && sortedNodes.length ? "node" : "direct";
  $("relayWizardApplyNow").checked = true;
  syncWizardSelectorDefaultOptions("direct");
  syncWizardVisibility();
  renderWizardFirewallHint();
  openRelayDrawer("relayWizardForm");

  _wizardPortTouched = false;
  await applyWizardSuggestedPort({ protocol: proto, startPort: null, force: true });
}

let _subModalState = null;
let _routeExportState = null;
let _ipReconState = null;
let _ipReconShowAllScenes = false;
const IP_RECON_CLIENT_CACHE_TTL_MS = 5 * 60 * 1000;
const _ipReconClientCache = new Map();

function formatShortDuration(seconds) {
  const s = Math.max(0, Math.round(Number(seconds) || 0));
  if (s >= 3600) {
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    return m ? `${h}h${m}m` : `${h}h`;
  }
  if (s >= 60) {
    const m = Math.floor(s / 60);
    const rem = s % 60;
    return rem ? `${m}m${rem}s` : `${m}m`;
  }
  return `${s}s`;
}

function getClientIpReconCache(key) {
  const entry = _ipReconClientCache.get(key);
  if (!entry) return null;
  if (Date.now() - entry.ts > IP_RECON_CLIENT_CACHE_TTL_MS) {
    _ipReconClientCache.delete(key);
    return null;
  }
  return entry.payload;
}

function setClientIpReconCache(key, payload) {
  if (!key || !payload?.recon) return;
  if (_ipReconClientCache.size > 120) {
    const oldestKey = _ipReconClientCache.keys().next().value;
    if (oldestKey) _ipReconClientCache.delete(oldestKey);
  }
  _ipReconClientCache.set(key, { ts: Date.now(), payload });
}

function browserTimezoneName() {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "";
  } catch {
    return "";
  }
}

function ipReconBandMeta(band) {
  const key = String(band || "unknown").toLowerCase();
  if (key === "clean") return { label: "极纯净", cls: "ok", tone: "ok", summary: "多源未检出明显代理或风险特征" };
  if (key === "low") return { label: "低风险", cls: "ok", tone: "ok", summary: "风险迹象较低，接近常规网络出口" };
  if (key === "medium") return { label: "中风险", cls: "warn", tone: "warn", summary: "存在部分疑点特征，部分敏感业务可能受限" };
  if (key === "high") return { label: "高风险", cls: "bad", tone: "bad", summary: "风险特征明显，代理或机房出口容易触发风控" };
  if (key === "critical") return { label: "极高危", cls: "bad", tone: "bad", summary: "高危出口节点（Tor/高危滥用），建议更换" };
  return { label: "源覆盖不足", cls: "muted", tone: "muted", summary: "部分上游源未能完成检测，请重查确认" };
}

function ipReconTypeLabel(type) {
  const map = {
    residential: { label: "住宅家宽", cls: "ok" },
    hosting: { label: "机房 IDC", cls: "violet" },
    business: { label: "商业宽带", cls: "info" },
    mobile: { label: "移动网络", cls: "ok" },
    education: { label: "教育科研", cls: "info" },
    government: { label: "政府机构", cls: "info" },
  };
  return map[String(type || "").toLowerCase()] || { label: type ? String(type) : "类型未知", cls: "" };
}

function ipReconScenarioLabel(key) {
  const labels = {
    tiktok: "TikTok",
    ecommerce: "跨境电商",
    social: "社媒矩阵",
    ai: "AI 工具",
    netflix: "Netflix",
    paypal: "PayPal",
    stripe: "Stripe",
    prolific: "Prolific 问卷",
    steam: "Steam",
    google: "Google",
    telegram: "Telegram",
  };
  return labels[String(key || "").toLowerCase()] || key || "-";
}

function ipReconFieldVal(report, name) {
  const field = report?.fields?.[name];
  if (field && typeof field === "object") return field.value;
  if (report?.location && name in report.location) return report.location[name];
  if (report?.network && name in report.network) return report.network[name];
  return null;
}

function renderIpReconLoading(title, subtitle) {
  openRelayModal(title, `
    <div class="iprecon-shell">
      <div class="iprecon-banner">
        <strong>${escapeHtml(subtitle)}</strong>
        <span class="badge testing">多源探测中…</span>
      </div>
      <div class="skeleton-grid">
        <div class="skeleton-line"></div>
        <div class="skeleton-line"></div>
        <div class="skeleton-line"></div>
      </div>
    </div>
  `, { wide: true });
}

function renderIpReconModalBody(payload, { resetScenes = true } = {}) {
  if (resetScenes) _ipReconShowAllScenes = false;
  _ipReconState = payload;
  const r = payload?.recon || {};
  const verdict = r.verdict || {};
  const score = Number.isFinite(Number(verdict.score)) ? Math.max(0, Math.min(100, Number(verdict.score))) : 0;
  const bandMeta = ipReconBandMeta(verdict.riskBand);
  const ipTypeRaw = r.classification?.value || r.network?.type || "";
  const typeMeta = ipReconTypeLabel(ipTypeRaw);
  const targetIp = payload?.target_ip || r.query?.ip || r.ip || "-";
  const ipVer = targetIp.includes(":") ? "IPv6" : "IPv4";

  const sourceBannerMap = {
    cached_exit: { text: "测速缓存出口", cls: "ok" },
    probed_exit: { text: "实时拨测出口", cls: "ok" },
    server_fallback: { text: `接入 IP 回退（${payload.probe_error || "超时"}）`, cls: "warn" },
    manual: { text: "手动指定查询", cls: "" },
  };
  const srcMeta = sourceBannerMap[payload?.target_source] || { text: "IP 体检", cls: "" };

  const cc = ipReconFieldVal(r, "countryCode") || r.location?.country || "";
  const country = ipReconFieldVal(r, "country") || cc || "-";
  const region = ipReconFieldVal(r, "region") || "";
  const city = ipReconFieldVal(r, "city") || "";
  const tz = ipReconFieldVal(r, "timezone") || "-";
  const lat = ipReconFieldVal(r, "lat");
  const lon = ipReconFieldVal(r, "lon");
  const asn = ipReconFieldVal(r, "asn") || r.network?.asn || "-";
  const asnName = ipReconFieldVal(r, "asnName") || r.network?.asnName || "";
  const isp = ipReconFieldVal(r, "ispName") || ipReconFieldVal(r, "isp") || r.network?.isp || "-";
  const regName = ipReconFieldVal(r, "registeredName") || "";
  const reverse = ipReconFieldVal(r, "reverse") || r.network?.reverse || "-";
  const regCc = r.insights?.purity?.registeredCountry || ipReconFieldVal(r, "registeredCountry") || r.network?.registeredCountry || "";

  const ins = r.insights || {};
  const pur = ins.purity || {};
  const isBroadcast = pur.isBroadcast;
  const broadcastPill = isBroadcast === true
    ? `<span class="iprecon-pill warn">广播 IP${regCc && cc ? `（${escapeHtml(regCc)} → ${escapeHtml(cc)}）` : ""}</span>`
    : isBroadcast === false
      ? `<span class="iprecon-pill ok">原生 IP${regCc ? `（${escapeHtml(regCc)}）` : ""}</span>`
      : `<span class="iprecon-pill">${regCc ? `登记国 ${escapeHtml(regCc)}` : "来源未知"}</span>`;

  const cons = r.consistency || {};
  const tzChip = cons.timezoneMatches === true
    ? `<span class="iprecon-pill ok">时区一致</span>`
    : cons.timezoneMatches === false
      ? `<span class="iprecon-pill warn" title="${escapeHtml(cons.note || "")}">与当前浏览器时区不同</span>`
      : "";

  const rs = ins.riskScores || {};
  const extraScoreBits = [
    rs.proxycheck ? `ProxyCheck ${rs.proxycheck.score}${rs.proxycheck.type ? ` (${rs.proxycheck.type})` : ""}` : null,
    rs.abuseipdb ? `AbuseIPDB ${rs.abuseipdb.confidenceScore} (${rs.abuseipdb.totalReports || 0}次举报)` : null,
    rs.scamalytics ? `Scamalytics ${rs.scamalytics.score}` : null,
    rs.ippure ? `IPPure ${rs.ippure.fraudScore}` : null,
  ].filter(Boolean);

  const cb = pur.cBlock;
  const bl = pur.blocklist;
  const at = ins.asnTraffic;
  const hasRadar = at && at.humanPercent !== null && at.humanPercent !== undefined;
  const cov = r.coverage || {};
  const cacheHit = r.cache?.hit;
  const okCount = cov.sourcesOk || verdict.okSourceCount || 0;
  const selCount = cov.sourcesSelected || 15;
  const confLabel = okCount >= 11 ? "置信度 高" : okCount >= 6 ? "置信度 中" : "置信度 低";
  const confCls = okCount >= 11 ? "ok" : okCount >= 6 ? "warn" : "muted";

  const secObj = r.security || {};
  const renderVoteTile = ([key, label]) => {
    const entry = secObj[key] || r.risks?.[key] || {};
    const state = entry.state || (entry.coverage === "none" ? "unknown" : "no_signal");
    const positives = entry.positives ? entry.positives.map((p) => p.source) : (entry.by || []);
    const negatives = entry.negatives || [];
    const posCount = positives.length;
    const totalVotes = posCount + negatives.length;
    let tileCls = "";
    let resCls = "ok";
    let resText = "未命中";
    if (state === "confirmed" || state === "likely" || state === "suspect") {
      tileCls = state === "confirmed" ? "hit-bad" : "hit-warn";
      resCls = state === "confirmed" ? "bad" : "warn";
      resText = totalVotes > 1 ? `${posCount}/${totalVotes} 命中` : "已命中";
    } else if (state === "negative") {
      resCls = "ok";
      resText = "权威排除";
    } else if (state === "unknown") {
      resCls = "muted";
      resText = "未覆盖";
    }
    const tip = positives.length ? `命中源: ${positives.join(", ")}` : (negatives.length ? `否定源: ${negatives.join(", ")}` : "本次未见异常信号");
    return `
      <div class="iprecon-vote-tile ${tileCls}" title="${escapeHtml(tip)}">
        <strong>${escapeHtml(label)}</strong>
        <span class="iprecon-vote-res ${resCls}">${escapeHtml(resText)}</span>
      </div>`;
  };

  const anonGroup = [
    ["proxy", "代理 Proxy"],
    ["vpn", "VPN"],
    ["tor", "Tor 出口"],
    ["residentialProxy", "住宅代理"],
    ["relay", "隐私中继"],
  ].map(renderVoteTile).join("");

  const infraGroup = [
    ["datacenter", "机房 / 服务器"],
    ["abuser", "滥用记录"],
  ].map(renderVoteTile).join("");

  const sourcesObj = r.sources || {};
  const abuserPositives = new Set((secObj.abuser?.positives || []).map((p) => p.source));
  const blChips = [];
  if (bl) {
    if (bl.listed?.length) {
      blChips.push(`<span class="iprecon-bl-chip hit">✕ DNSBL 命中 ${bl.listed.length} 项</span>`);
    } else {
      blChips.push(`<span class="iprecon-bl-chip">✓ DNSBL (${bl.checked}/${bl.total})</span>`);
    }
  }
  if (sourcesObj.stopforumspam?.status === "ok") {
    const hit = abuserPositives.has("stopforumspam");
    blChips.push(`<span class="iprecon-bl-chip ${hit ? "hit" : ""}">${hit ? "✕" : "✓"} StopForumSpam</span>`);
  }
  if (sourcesObj["blocklist.de"]?.status === "ok") {
    const hit = abuserPositives.has("blocklist.de");
    blChips.push(`<span class="iprecon-bl-chip ${hit ? "hit" : ""}">${hit ? "✕" : "✓"} Blocklist.de</span>`);
  }
  if (sourcesObj["tor-exitlist"]?.status === "ok") {
    const hit = secObj.tor?.state === "confirmed" || secObj.tor?.state === "likely";
    blChips.push(`<span class="iprecon-bl-chip ${hit ? "hit" : ""}">${hit ? "✕" : "✓"} Tor ExitList</span>`);
  }
  if (rs.abuseipdb) {
    const rep = Number(rs.abuseipdb.totalReports || 0);
    blChips.push(`<span class="iprecon-bl-chip ${rep > 0 ? "hit" : ""}">${rep > 0 ? "✕" : "✓"} AbuseIPDB (${rep} 举报)</span>`);
  }

  const sceneOrder = ["tiktok", "ecommerce", "social", "ai", "netflix", "google", "paypal", "stripe", "steam", "prolific", "telegram"];
  const rawScenarios = [...(ins.scenarios || [])].sort((a, b) => {
    const ia = sceneOrder.indexOf(String(a.key || "").toLowerCase());
    const ib = sceneOrder.indexOf(String(b.key || "").toLowerCase());
    return (ia === -1 ? 99 : ia) - (ib === -1 ? 99 : ib);
  });
  const visibleScenarios = _ipReconShowAllScenes ? rawScenarios : rawScenarios.slice(0, 6);
  const serviceBadges = [...(ins.services || []), ...(ins.media || [])];
  const signals = r.signals || [];
  const reasonItems = [
    ...(verdict.reasons || []).map((txt) => ({ hit: true, text: txt })),
    ...signals.map((sig) => ({ hit: true, text: sig.detail || sig.key })),
  ];
  const sourceEntries = Object.entries(sourcesObj).sort((a, b) => String(a[1]?.tier || "").localeCompare(String(b[1]?.tier || "")) || a[0].localeCompare(b[0]));

  const locLine = [cc, country !== cc ? country : "", region, city].filter((x) => x && x !== "-").join(" · ") || "-";
  const asnLine = asn && asn !== "-" ? `${asn}${asnName ? ` · ${asnName}` : ""}` : "-";
  const coordLine = [tz !== "-" ? tz : "", lat !== null && lat !== undefined && lon !== null && lon !== undefined ? `${Number(lat).toFixed(3)}, ${Number(lon).toFixed(3)}` : ""].filter(Boolean).join(" · ");

  $("relayModalBody").innerHTML = `
    <div class="iprecon-shell">
      <div class="iprecon-toolbar">
        <form class="iprecon-search-form" data-iprecon-form>
          <input type="text" name="ip" autocomplete="off" data-iprecon-input value="${escapeHtml(targetIp)}" placeholder="输入任意公网 IPv4 / IPv6">
          <button type="submit" class="primary">查询此 IP</button>
        </form>
        <div class="iprecon-toolbar-actions">
          ${payload?.node?.tag ? `<button type="button" data-iprecon-reprobe title="重新用临时引擎拨测该节点真实出口 IP 并查详情">重新探测出口</button>` : ""}
          <button type="button" data-iprecon-refresh="full" title="跳过 6 小时缓存强制深查全源">深度重查</button>
          <button type="button" data-iprecon-refresh="fast" title="跳过慢尾源约 1 秒返回">极速重查</button>
        </div>
      </div>

      <section class="iprecon-card iprecon-master-card">
        <div class="iprecon-master-head">
          <div class="iprecon-identity-left">
            <span class="iprecon-proto-tag">${ipVer}</span>
            <span class="iprecon-ip-title" data-modal-copy="${escapeHtml(targetIp)}" data-modal-label="出口 IP" title="点击复制 IP">${escapeHtml(targetIp)}</span>
            <button type="button" class="iprecon-copy-btn" data-modal-copy="${escapeHtml(targetIp)}" data-modal-label="出口 IP">复制</button>
            ${broadcastPill}
            <span class="iprecon-pill ${typeMeta.cls}">${escapeHtml(typeMeta.label)}</span>
          </div>
          <div class="iprecon-identity-meta">
            <span>${escapeHtml(srcMeta.text)}${payload?.node?.name ? ` · ${escapeHtml(payload.node.name)}` : ""}</span>
            <span class="badge ${cacheHit ? "idle" : "ok"}">${cacheHit ? `缓存 ${formatShortDuration(r.cache?.ttlSeconds || 0)}` : `实时 ${okCount}/${selCount} 源`}</span>
          </div>
        </div>

        <div class="iprecon-master-split">
          <div class="iprecon-score-pane">
            <div class="iprecon-card-head">
              <strong>综合风控分（越低越纯净）</strong>
              <span class="iprecon-pill ${confCls}">${confLabel} (${okCount}/${selCount})</span>
            </div>

            <div class="iprecon-score-hero">
              <span class="iprecon-big-score ${bandMeta.tone}">${score}</span>
              <div class="iprecon-score-summary">
                <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                  <span class="iprecon-pill ${bandMeta.cls}">${escapeHtml(bandMeta.label)}</span>
                </div>
                <span class="iprecon-score-desc">${escapeHtml(bandMeta.summary)}</span>
              </div>
            </div>

            <div class="iprecon-ruler-wrap" title="当前综合风控分 ${score} / 100">
              <div class="iprecon-ruler-track">
                <span class="iprecon-ruler-pin" style="left:clamp(3%, ${score}%, 97%)"></span>
              </div>
              <div class="iprecon-ruler-ticks">
                <span>0 极纯净</span>
                <span>25 较低</span>
                <span>50 中等</span>
                <span>70 高危</span>
                <span>100</span>
              </div>
            </div>

            <ul class="iprecon-reasons">
              ${reasonItems.length ? reasonItems.slice(0, 3).map((item) => `<li><span class="${item.hit ? "tone-bad" : "tone-ok"}">${item.hit ? "⊗" : "✓"}</span><span>${escapeHtml(item.text)}</span></li>`).join("") : `<li><span class="tone-ok">✓</span><span>本次多源核验未命中高风险代理/滥用标记</span></li>`}
            </ul>

            <div class="iprecon-stat-strip">
              <div class="iprecon-stat-cell">
                <span>IPOK 风险分</span>
                <strong title="${escapeHtml(rs.ipok?.band || "")}">${rs.ipok ? `${rs.ipok.score} / 100` : "未检出"}</strong>
              </div>
              <div class="iprecon-stat-cell">
                <span>共享人数</span>
                <strong>${escapeHtml(pur.sharedUsers || "未检出")}</strong>
              </div>
              <div class="iprecon-stat-cell">
                <span>C 段 (/24) 污染</span>
                <strong>${cb ? `${cb.flagged ?? 0} / ${cb.total ?? 256}` : "未检出"}</strong>
              </div>
            </div>
          </div>

          <div class="iprecon-spec-pane">
            <div class="iprecon-spec-row">
              <span class="iprecon-spec-label">地理位置</span>
              <div class="iprecon-spec-val">
                <span>${escapeHtml(locLine)}</span>
                ${tzChip}
              </div>
            </div>
            <div class="iprecon-spec-row">
              <span class="iprecon-spec-label">ASN 自治域</span>
              <div class="iprecon-spec-val mono">${escapeHtml(asnLine)}</div>
            </div>
            <div class="iprecon-spec-row">
              <span class="iprecon-spec-label">运营商 / 企业</span>
              <div class="iprecon-spec-val">
                <span>${escapeHtml(isp)}${regName && regName !== isp ? ` · ${escapeHtml(regName)}` : ""}</span>
              </div>
            </div>
            <div class="iprecon-spec-row">
              <span class="iprecon-spec-label">反向域名 PTR</span>
              <div class="iprecon-spec-val mono">${escapeHtml(reverse)}</div>
            </div>
            <div class="iprecon-spec-row">
              <span class="iprecon-spec-label">人机流量比</span>
              <div class="iprecon-spec-val">
                ${hasRadar ? `
                  <div class="iprecon-radar-split">
                    <div class="iprecon-radar-bar">
                      <span class="iprecon-radar-human" style="width:${Math.max(4, Number(at.humanPercent))}%">${Number(at.humanPercent) >= 18 ? `真人 ${Number(at.humanPercent).toFixed(1)}%` : ""}</span>
                      <span class="iprecon-radar-bot" style="width:${Math.max(4, Number(at.botPercent || 0))}%">${Number(at.botPercent || 0) >= 18 ? `脚本 ${Number(at.botPercent || 0).toFixed(1)}%` : ""}</span>
                    </div>
                    <div class="iprecon-radar-meta">
                      <span class="tone-emerald">真人 Human ${Number(at.humanPercent).toFixed(1)}%</span>
                      <span class="tone-bad">脚本 Bot ${Number(at.botPercent || 0).toFixed(1)}%</span>
                    </div>
                  </div>
                ` : `<span class="muted">暂无 Cloudflare Radar 7 日流量分布数据</span>`}
              </div>
            </div>
            ${(coordLine || extraScoreBits.length) ? `
              <div class="iprecon-spec-row">
                <span class="iprecon-spec-label">时区与辅源分</span>
                <div class="iprecon-spec-val mono" style="font-size:12px">
                  <span>${escapeHtml([coordLine, ...extraScoreBits].filter(Boolean).join(" · "))}</span>
                </div>
              </div>
            ` : ""}
          </div>
        </div>
      </section>

      ${(rawScenarios.length || serviceBadges.length) ? `
        <section class="iprecon-card">
          <div class="iprecon-card-head">
            <div>
              <strong>场景适配</strong>
              <small style="margin-left:8px">按已知风险估算适配度，非平台实测</small>
            </div>
            ${rawScenarios.length > 6 ? `<button type="button" class="iprecon-scene-toggle" data-iprecon-toggle-scenes>${_ipReconShowAllScenes ? "收起至 6 项" : `展开全部 (${rawScenarios.length})`}</button>` : ""}
          </div>
          ${visibleScenarios.length ? `
            <div class="iprecon-scene-grid">
              ${visibleScenarios.map((sc) => {
                const stars = Math.max(0, Math.min(5, Number(sc.stars || 0)));
                const pct = Math.round((stars / 5) * 100);
                const rScene = 14;
                const cScene = 2 * Math.PI * rScene;
                const dashScene = ((pct / 100) * cScene).toFixed(1);
                const isOk = sc.verdict === "ok";
                const isTry = sc.verdict === "try";
                const stroke = isOk ? "var(--cat-emerald)" : isTry ? "var(--warn)" : "var(--bad)";
                const verdictText = isOk ? "推荐" : isTry ? "一般" : (stars <= 1 ? "不推荐" : "较差");
                const txtCls = isOk ? "tone-ok" : isTry ? "tone-warn" : "tone-bad";
                return `
                  <div class="iprecon-scene-card">
                    <span class="iprecon-scene-title">${escapeHtml(ipReconScenarioLabel(sc.key))}</span>
                    <div class="iprecon-scene-body">
                      <svg viewBox="0 0 38 38" class="iprecon-scene-ring" aria-label="${escapeHtml(ipReconScenarioLabel(sc.key))} ${pct}分">
                        <circle cx="19" cy="19" r="${rScene}" fill="none" stroke="var(--line-strong)" stroke-width="4"/>
                        <circle cx="19" cy="19" r="${rScene}" fill="none" stroke="${stroke}" stroke-width="4" stroke-linecap="round" stroke-dasharray="${dashScene} ${cScene.toFixed(1)}" transform="rotate(-90 19 19)"/>
                        <text x="19" y="23" text-anchor="middle" class="iprecon-scene-num">${pct}</text>
                      </svg>
                      <div class="iprecon-scene-verdict">
                        <b class="${txtCls}">${verdictText}</b>
                        <small>${stars}/5 ★</small>
                      </div>
                    </div>
                  </div>`;
              }).join("")}
            </div>
          ` : ""}
          ${serviceBadges.length ? `
            <div class="iprecon-media-row">
              <small class="muted" style="font-size:12px">AI / 流媒体预估：</small>
              ${serviceBadges.map((sv) => {
                const st = String(sv.status || "");
                const ok = /ok|unlock|allow/i.test(st);
                const bad = /restrict|block|deny/i.test(st);
                const icon = ok ? "✓" : bad ? "✕" : "•";
                const cls = ok ? "ok" : bad ? "bad" : "";
                return `<span class="iprecon-pill ${cls}">${icon} ${escapeHtml(sv.name || sv.key)}</span>`;
              }).join("")}
            </div>
          ` : ""}
        </section>
      ` : ""}

      <section class="iprecon-card">
        <div class="iprecon-card-head">
          <strong>风险检测</strong>
          <small>多源投票 · 命中数 / 有效来源数</small>
        </div>
        <div class="iprecon-risk-groups">
          <div class="iprecon-risk-group">
            <span class="iprecon-risk-group-title">匿名性</span>
            <div class="iprecon-vote-grid">${anonGroup}</div>
          </div>
          <div class="iprecon-risk-group">
            <span class="iprecon-risk-group-title">滥用与基础设施</span>
            <div class="iprecon-vote-grid">${infraGroup}</div>
          </div>
        </div>
        ${blChips.length ? `
          <div class="iprecon-bl-strip">
            <small class="muted" style="font-size:12px;margin-right:4px">黑名单检查</small>
            ${blChips.join("")}
          </div>
        ` : ""}
      </section>

      <details class="iprecon-details">
        <summary>上游 15 源探测耗时与字段冲突明细（${okCount} 成功 / ${selCount} 选择 · 字段冲突 ${cov.fieldsConflict || 0} 处）</summary>
        <div class="iprecon-sources-grid">
          ${sourceEntries.map(([srcName, meta]) => {
            const ok = meta?.status === "ok";
            return `
              <div class="iprecon-source-chip" title="${escapeHtml(meta?.error || meta?.note || "")}">
                <span><b>${escapeHtml(srcName)}</b> <small class="muted">${escapeHtml(meta?.tier || "")}</small></span>
                <span class="mono ${ok ? "tone-ok" : "tone-warn"}">${ok ? `${meta?.latencyMs ?? 0}ms` : "降级/跳过"}</span>
              </div>`;
          }).join("")}
        </div>
      </details>
    </div>
  `;
}

function applyRenamedNodeState(updatedNode) {
  if (!updatedNode?.tag) return;
  const syncList = (list) => {
    const idx = list.findIndex((item) => item.tag === updatedNode.tag);
    if (idx !== -1) list[idx] = { ...list[idx], ...updatedNode };
  };
  syncList(nodes);
  syncList(nodePageItems);
  patchNodeElement(updatedNode.tag);
  dirtyTabs.add("assign");
  dirtyTabs.add("dashboard");
  dirtyTabs.add("monitor");
}

function openNodeRenameModal(tag) {
  const node = nodePageItems.find((item) => item.tag === tag) || nodes.find((item) => item.tag === tag);
  if (!node) return;
  const canReset = Boolean(node.custom_name && node.original_name);
  openRelayModal(`重命名节点 · ${node.name}`, `
    <form class="node-rename-form" data-node-rename-form="${escapeHtml(node.tag)}">
      <label style="display:grid;gap:6px">
        <span style="font-size:12.5px;font-weight:600">自定义名称（订阅刷新后自动保留）</span>
        <input type="text" name="node_name" autocomplete="off" maxlength="120" data-node-rename-input value="${escapeHtml(node.name)}" placeholder="输入自定义节点备注名">
      </label>
      ${canReset ? `<span class="muted" style="font-size:12px">订阅原始名称：${escapeHtml(node.original_name)}</span>` : ""}
      <div class="node-rename-actions">
        <div>
          ${canReset ? `<button type="button" data-node-rename-reset="${escapeHtml(node.tag)}">恢复原名</button>` : ""}
        </div>
        <div style="display:flex;gap:8px">
          <button type="submit" class="primary">保存名称</button>
        </div>
      </div>
    </form>
  `, { initialFocusSelector: "[data-node-rename-input]" });
  const input = $("relayModalBody")?.querySelector("[data-node-rename-input]");
  input?.select();
}

async function submitNodeRename(tag, name) {
  const res = await request("/api/nodes/rename", {
    method: "POST",
    body: JSON.stringify({ tag, name }),
  });
  if (res?.node) {
    applyRenamedNodeState(res.node);
    closeRelayModal();
    showNotice(res.node.custom_name ? `已重命名为「${res.node.name}」` : `已恢复原名「${res.node.name}」`, "ok");
  }
}

async function openNodeIpRecon(nodeTag, { forceProbe = false, fast = false, nocache = false } = {}) {
  const node = nodes.find((item) => item.tag === nodeTag) || nodePageItems.find((item) => item.tag === nodeTag);
  const title = `IP 节点深度体检 · ${node?.name || nodeTag}`;
  const cacheKey = `node:${nodeTag}`;
  if (!forceProbe && !fast && !nocache) {
    const cached = getClientIpReconCache(cacheKey);
    if (cached) {
      const displayPayload = cached.node ? { ...cached, node: { ...cached.node, name: node?.name || cached.node.name } } : cached;
      openRelayModal(title, "", { wide: true });
      renderIpReconModalBody(displayPayload);
      return;
    }
  }
  renderIpReconLoading(title, node?.latency?.exit_ip ? `正在体检出口 IP ${node.latency.exit_ip}` : `正在拨测节点「${node?.name || nodeTag}」出口 IP 并体检…`);
  try {
    const res = await request("/api/ip-recon/node", {
      method: "POST",
      body: JSON.stringify({
        node_tag: nodeTag,
        force_probe: forceProbe,
        fast,
        nocache,
        fallback_server: true,
        tz: browserTimezoneName() || null,
      }),
    });
    if (res.probed_latency) {
      updateNodeLatency(nodeTag, res.probed_latency);
    }
    if (res.ip_intel) {
      updateNodeIpIntel(nodeTag, res.ip_intel);
    }
    if (res.probed_latency || res.ip_intel) {
      patchNodeElement(nodeTag);
    }
    if (!fast) {
      setClientIpReconCache(cacheKey, res);
      if (res.target_ip) setClientIpReconCache(`ip:${res.target_ip}`, res);
    }
    if ($("relayModal")?.classList.contains("hidden")) return;
    renderIpReconModalBody(res);
  } catch (error) {
    if ($("relayModal")?.classList.contains("hidden")) return;
    $("relayModalBody").innerHTML = `
      <div class="iprecon-shell">
        <div class="iprecon-banner warn"><strong>IP 体检失败：${escapeHtml(error.message)}</strong></div>
        <form class="iprecon-search-form" data-iprecon-form>
          <input type="text" name="ip" autocomplete="off" data-iprecon-input placeholder="可在此直接输入公网 IPv4 / IPv6 手动体检">
          <button type="submit" class="primary">查询 IP</button>
        </form>
      </div>`;
  }
}

async function openManualIpRecon(ip, { fast = false, nocache = false } = {}) {
  const clean = String(ip || "").trim();
  if (!clean) return;
  const title = `IP 深度体检 · ${clean}`;
  const cacheKey = `ip:${clean}`;
  if (!fast && !nocache) {
    const cached = getClientIpReconCache(cacheKey);
    if (cached) {
      openRelayModal(title, "", { wide: true });
      renderIpReconModalBody(cached);
      return;
    }
  }
  renderIpReconLoading(title, `正在体检 ${clean}`);
  try {
    const params = new URLSearchParams({ ip: clean });
    if (fast) params.set("fast", "1");
    if (nocache) params.set("nocache", "1");
    const tz = browserTimezoneName();
    if (tz) params.set("tz", tz);
    const res = await request(`/api/ip-recon/lookup?${params.toString()}`);
    if (!fast) {
      setClientIpReconCache(cacheKey, res);
    }
    if ($("relayModal")?.classList.contains("hidden")) return;
    renderIpReconModalBody(res);
  } catch (error) {
    if ($("relayModal")?.classList.contains("hidden")) return;
    $("relayModalBody").innerHTML = `
      <div class="iprecon-shell">
        <div class="iprecon-banner warn"><strong>查询失败：${escapeHtml(error.message)}</strong></div>
        <form class="iprecon-search-form" data-iprecon-form>
          <input type="text" name="ip" autocomplete="off" data-iprecon-input value="${escapeHtml(clean)}" placeholder="输入公网 IPv4 / IPv6">
          <button type="submit" class="primary">重试</button>
        </form>
      </div>`;
  }
}

function setBatchIpReconUi(running, labelText = "一键检 IP") {
  const btn = $("batchIpReconBtn");
  if (btn) {
    btn.disabled = running;
    btn.textContent = labelText;
  }
  setCancelButton("cancelBatchIpReconBtn", running);
}

async function cancelBatchIpRecon() {
  if (!activeBatchIpReconJobId) return;
  try {
    await request(`/api/ip-recon/batch/jobs/${encodeURIComponent(activeBatchIpReconJobId)}/cancel`, {
      method: "POST",
      body: "{}",
    });
    showNotice("正在停止批量 IP 检测…", "ok");
  } catch (error) {
    showNotice(error.message, "bad");
  }
}

async function runBatchIpRecon() {
  if (activeBatchIpReconJobId) return;
  const selected = selectedNodeTags();
  const targetTags = selected.length ? selected : nodePageItems.map((item) => item.tag);
  if (!targetTags.length) {
    showNotice("当前列表没有可检测节点", "warn");
    return;
  }
  setBatchIpReconUi(true, `检 IP 0/${targetTags.length}…`);
  try {
    const job = await request("/api/ip-recon/batch/start", {
      method: "POST",
      body: JSON.stringify({
        node_tags: targetTags,
        fallback_server: true,
        tz: browserTimezoneName() || null,
      }),
    });
    activeBatchIpReconJobId = job.id;
    const seenTags = new Set();
    while (activeBatchIpReconJobId === job.id) {
      await new Promise((r) => setTimeout(r, 800));
      const snap = await request(`/api/ip-recon/batch/jobs/${encodeURIComponent(job.id)}`);
      const results = snap.results || {};
      for (const [tag, summary] of Object.entries(results)) {
        if (!seenTags.has(tag)) {
          seenTags.add(tag);
          updateNodeIpIntel(tag, summary);
          patchNodeElement(tag);
        }
      }
      setBatchIpReconUi(true, `检 IP ${snap.completed || 0}/${snap.total || targetTags.length}…`);
      if (snap.status !== "running") {
        activeBatchIpReconJobId = null;
        setBatchIpReconUi(false, "一键检 IP");
        if (snap.status === "done") {
          nodeSortMode = "ip_quality";
          if ($("nodeSortSelect")) $("nodeSortSelect").value = "ip_quality";
          nodePagination.page = 1;
          await refreshNodeWorkspace();
          showNotice(`IP 检测完成：成功 ${snap.succeeded || 0} 个${snap.failed ? `，失败 ${snap.failed} 个` : ""}（已按 IP 质量排序）`, "ok");
        } else if (snap.status === "canceled") {
          await refreshNodeWorkspace();
          showNotice(`已取消批量检测，已完成 ${snap.succeeded || 0} 个`, "warn");
        } else {
          showNotice(`批量检测异常：${snap.error || "未知错误"}`, "bad");
        }
        return;
      }
    }
  } catch (error) {
    activeBatchIpReconJobId = null;
    setBatchIpReconUi(false, "一键检 IP");
    showNotice(`启动批量 IP 检测失败：${error.message}`, "bad");
  }
}

function downloadTextFile(filename, content, mimeType = "text/plain;charset=utf-8") {
  const blob = new Blob([content], { type: mimeType });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function enabledSubscriptionRoutes() {
  const activeListeners = new Map(relayListeners.map((item) => [item.id, item]));
  return relayRoutes.filter((route) => route.enabled && activeListeners.get(route.listener_id)?.enabled);
}

function buildSubscriptionEndpointUrl() {
  if (!_subModalState) return "";
  const { info, selectedIds, allEnabledIds, format, ruleMode } = _subModalState;
  const fallbackBase = info?.base_url || String(info?.urls?.base64 || "").split("?")[0] || "";
  if (!fallbackBase) return "";
  const params = new URLSearchParams({ format });
  if (selectedIds.size > 0 && selectedIds.size < allEnabledIds.length) {
    const ordered = allEnabledIds.filter((id) => selectedIds.has(id));
    if (ordered.length) params.set("routes", ordered.join(","));
  }
  if (format === "clash") {
    params.set("rule_mode", ruleMode || "cn_direct");
  }
  return `${fallbackBase}?${params.toString()}`;
}

function refreshSubscriptionModalOutputs() {
  if (!_subModalState) return;
  const body = $("relayModalBody");
  if (!body) return;
  const { selectedIds, allEnabledIds, format, ruleMode, qrMode } = _subModalState;
  const subUrl = buildSubscriptionEndpointUrl();
  const noneSelected = allEnabledIds.length > 0 && selectedIds.size === 0;
  const countEl = body.querySelector("[data-sub-count]");
  if (countEl) {
    countEl.textContent = allEnabledIds.length
      ? `已选 ${selectedIds.size} / ${allEnabledIds.length} 个节点${selectedIds.size === allEnabledIds.length ? "（全部）" : ""}`
      : "暂无已启用节点";
  }
  body.querySelectorAll("[data-sub-route]").forEach((input) => {
    const checked = selectedIds.has(input.dataset.subRoute);
    input.checked = checked;
    input.closest(".relay-sub-route-chip")?.setAttribute("data-selected", String(checked));
  });
  body.querySelectorAll("[data-sub-format]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.subFormat === format);
  });
  body.querySelectorAll("[data-sub-rule]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.subRule === ruleMode);
  });
  const ruleWrap = body.querySelector("[data-sub-rule-wrap]");
  ruleWrap?.classList.toggle("hidden", format !== "clash");
  const qrModeWrap = body.querySelector("[data-sub-qrmode-wrap]");
  qrModeWrap?.classList.toggle("hidden", format !== "clash");
  body.querySelectorAll("[data-sub-qrmode]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.subQrmode === qrMode);
  });

  const urlInput = body.querySelector("[data-sub-url-input]");
  if (urlInput) urlInput.value = noneSelected ? "" : subUrl;
  const copyBtn = body.querySelector("[data-sub-copy-btn]");
  if (copyBtn) {
    copyBtn.dataset.modalCopy = noneSelected ? "" : subUrl;
    copyBtn.disabled = noneSelected || !subUrl;
  }
  const dlBtn = body.querySelector("[data-sub-download]");
  if (dlBtn) dlBtn.disabled = noneSelected || !subUrl;

  const qrHost = body.querySelector("[data-sub-qr-box]");
  const qrLabel = body.querySelector("[data-sub-qr-label]");
  const loopNote = body.querySelector("[data-sub-loopback-note]");
  const isLoopback = /^https?:\/\/(127\.0\.0\.1|localhost)(:|\/|$)/i.test(subUrl);
  if (loopNote) loopNote.classList.toggle("hidden", !isLoopback || noneSelected);

  if (qrHost) {
    if (noneSelected || !subUrl) {
      qrHost.innerHTML = `<span class="muted">请至少勾选 1 个节点生成订阅与二维码</span>`;
      if (qrLabel) qrLabel.textContent = "等待选择节点";
    } else {
      const qrPayload = format === "clash" && qrMode === "install"
        ? `clash://install-config?url=${encodeURIComponent(subUrl)}&name=${encodeURIComponent("VPS-Proxy-Pool")}`
        : subUrl;
      if (qrLabel) {
        qrLabel.textContent = format === "clash"
          ? (qrMode === "install"
            ? "手机 Clash / FlClash / Stash 扫码一键导入完整 YAML 配置（含 DNS 与分流规则）"
            : "直接 HTTPS 订阅地址二维码（适合在客户端订阅框扫码识别）")
          : format === "singbox"
            ? "sing-box 客户端配置 JSON 订阅二维码"
            : "v2rayN / Shadowrocket / NekoBox Base64 订阅二维码";
      }
      try {
        qrHost.innerHTML = `<div class="relay-qr-wrap">${window.renderQrSvg(qrPayload, 168)}</div>`;
      } catch (err) {
        qrHost.innerHTML = `<p class="muted">${escapeHtml(err.message)}</p>`;
      }
    }
  }
}

function renderSubscriptionModalBody(info, { resetSelection = false } = {}) {
  const enabled = enabledSubscriptionRoutes();
  const listenerMap = new Map(relayListeners.map((item) => [item.id, item]));
  const allEnabledIds = enabled.map((item) => item.id);
  const disabledCount = Math.max(0, relayRoutes.length - enabled.length);
  if (!_subModalState || resetSelection) {
    _subModalState = {
      info,
      allEnabledIds,
      selectedIds: new Set(allEnabledIds),
      format: "clash",
      ruleMode: "cn_direct",
      qrMode: "install",
    };
  } else {
    _subModalState.info = info;
    _subModalState.allEnabledIds = allEnabledIds;
    _subModalState.selectedIds = new Set([..._subModalState.selectedIds].filter((id) => allEnabledIds.includes(id)));
  }

  $("relayModalBody").innerHTML = `
    <div class="relay-sub-picker">
      <div class="relay-sub-picker-head">
        <strong data-sub-count>已选 ${allEnabledIds.length} / ${allEnabledIds.length} 个节点</strong>
        <div class="relay-sub-picker-actions">
          <button type="button" data-sub-routes-action="all">全选</button>
          <button type="button" data-sub-routes-action="invert">反选</button>
          <button type="button" data-sub-routes-action="clear">清空</button>
        </div>
      </div>
      ${enabled.length ? `
        <div class="relay-sub-route-list">
          ${enabled.map((route) => {
            const l = listenerMap.get(route.listener_id);
            const checked = _subModalState.selectedIds.has(route.id);
            const meta = l ? `${l.protocol.toUpperCase()} :${l.public_port || l.listen_port}` : "";
            return `<label class="relay-sub-route-chip" data-selected="${checked ? "true" : "false"}"><input type="checkbox" data-sub-route="${escapeHtml(route.id)}" ${checked ? "checked" : ""}><span>${escapeHtml(route.name || route.auth_user || route.id)}</span><small>${escapeHtml(meta)}</small></label>`;
          }).join("")}
        </div>
      ` : `<div class="relay-clash-note warn">暂无已启用的对外节点，请先在列表中添加并启用至少一条线路。</div>`}
      ${disabledCount ? `<span class="muted">另有 ${disabledCount} 条已停用节点未列入聚合订阅。</span>` : ""}
    </div>

    <div class="relay-sub-options">
      <div class="relay-export-tabs" role="tablist" aria-label="客户端格式">
        <button type="button" class="relay-export-tab active" data-sub-format="clash">Clash Meta / Mihomo</button>
        <button type="button" class="relay-export-tab" data-sub-format="base64">v2rayN / Shadowrocket</button>
        <button type="button" class="relay-export-tab" data-sub-format="singbox">sing-box JSON</button>
      </div>
      <div class="relay-export-tabs" data-sub-rule-wrap role="group" aria-label="Clash 分流规则">
        <button type="button" class="relay-export-tab active" data-sub-rule="cn_direct">CN 智能分流（推荐）</button>
        <button type="button" class="relay-export-tab" data-sub-rule="global_proxy">全局代理（绕过局域网）</button>
        <button type="button" class="relay-export-tab" data-sub-rule="strict_global">纯全局（FlClash Global）</button>
      </div>
    </div>

    <div class="relay-sub-row">
      <strong>订阅链接（勾选任意多节点实时生成）</strong>
      <div>
        <input type="text" data-sub-url-input readonly value="">
        <button type="button" data-sub-copy-btn data-modal-copy="" data-modal-label="聚合订阅链接">复制链接</button>
        <button type="button" data-sub-download="1">下载配置</button>
      </div>
    </div>

    <div class="relay-qr-stage compact">
      <div data-sub-qr-box></div>
      <div class="relay-qr-meta">
        <p class="muted" data-sub-qr-label style="margin:0;font-size:12px;line-height:1.55"></p>
        <div class="relay-export-tabs" data-sub-qrmode-wrap>
          <button type="button" class="relay-export-tab active" data-sub-qrmode="install">clash:// 一键扫码导入</button>
          <button type="button" class="relay-export-tab" data-sub-qrmode="direct">纯 HTTPS URL 码</button>
        </div>
        <div class="relay-clash-note warn hidden" data-sub-loopback-note>
          当前控制台为本机调试地址，手机无法通过扫码拉取；请点击上方「下载配置」将完整 YAML 文件导入 Clash。
        </div>
      </div>
    </div>

    <div class="relay-code-actions">
      <button type="button" data-rotate-sub-token="1">重置订阅 Token（使旧订阅失效）</button>
    </div>
  `;
  refreshSubscriptionModalOutputs();
}

function renderRouteExportModalBody() {
  if (!_routeExportState) return;
  const { data, tab, qrMode, ruleMode } = _routeExportState;
  const body = $("relayModalBody");
  if (!body) return;
  const safeName = String(data.route_name || "relay-node").replace(/[\\/:*?"<>|\s]+/g, "-");

  let panelHtml = "";
  if (tab === "clash") {
    const qrPayload = qrMode === "install" ? (data.clash_install_uri || data.clash_subscribe_url || "") : (data.clash_subscribe_url || "");
    let qrSvgHtml = "";
    try {
      qrSvgHtml = qrPayload ? `<div class="relay-qr-wrap">${window.renderQrSvg(qrPayload, 176)}</div>` : "";
    } catch (err) {
      qrSvgHtml = `<p class="muted">${escapeHtml(err.message)}</p>`;
    }
    panelHtml = `
      <div class="relay-clash-note">
        Clash / Mihomo 无法直接导入单条 <code>vless://</code> 等裸链接，必须使用完整配置文件（含 DNS、节点组与分流规则）或专属订阅扫码导入：
      </div>
      <div class="relay-sub-options">
        <div class="relay-export-tabs" role="group" aria-label="Clash 分流模式">
          <button type="button" class="relay-export-tab ${ruleMode === "cn_direct" ? "active" : ""}" data-export-rule="cn_direct">CN 智能分流（推荐）</button>
          <button type="button" class="relay-export-tab ${ruleMode === "global_proxy" ? "active" : ""}" data-export-rule="global_proxy">全局代理（绕过局域网）</button>
          <button type="button" class="relay-export-tab ${ruleMode === "strict_global" ? "active" : ""}" data-export-rule="strict_global">纯全局（FlClash Global）</button>
        </div>
        <div class="relay-export-tabs" role="group" aria-label="扫码协议">
          <button type="button" class="relay-export-tab ${qrMode === "install" ? "active" : ""}" data-export-qrmode="install">clash:// 一键导入</button>
          <button type="button" class="relay-export-tab ${qrMode === "direct" ? "active" : ""}" data-export-qrmode="direct">HTTPS 订阅 URL</button>
        </div>
      </div>
      <div class="relay-qr-stage compact">
        ${qrSvgHtml}
        <div class="relay-qr-meta">
          <strong style="font-size:12.5px">单节点 Clash Meta 扫码配置</strong>
          <p class="muted" style="margin:0;font-size:12px;line-height:1.5">适用于 Clash Verge / FlClash / Stash / CMFA 扫码拉取单节点完整配置。</p>
          <div class="relay-code-actions">
            <button type="button" data-modal-copy="${escapeHtml(data.clash_subscribe_url || "")}" data-modal-label="Clash 单节点订阅链接">复制订阅 URL</button>
          </div>
          ${data.is_loopback_host ? `<div class="relay-clash-note warn">本机 127.0.0.1 无法被手机扫码拉取，请直接复制或下载下方 YAML 文件导入。</div>` : ""}
        </div>
      </div>
      <label style="display:grid;gap:6px">
        <span style="font-size:12.5px;font-weight:600">完整 Clash Meta YAML 配置文件（可直接导入使用）</span>
        <textarea class="relay-code-box" style="min-height:168px" readonly>${escapeHtml(data.clash_profile || "")}</textarea>
      </label>
      <div class="relay-code-actions">
        <button type="button" class="primary" data-modal-copy="${escapeHtml(data.clash_profile || "")}" data-modal-label="完整 Clash 配置 YAML">复制完整 Clash 配置</button>
        <button type="button" data-export-download="clash" data-export-filename="${escapeHtml(safeName)}.yaml">下载 ${escapeHtml(safeName)}.yaml</button>
      </div>
    `;
  } else if (tab === "singbox") {
    panelHtml = `
      <label style="display:grid;gap:6px">
        <span style="font-size:12.5px;font-weight:600">完整 sing-box 客户端配置 JSON</span>
        <textarea class="relay-code-box" style="min-height:180px" readonly>${escapeHtml(data.singbox_config || "")}</textarea>
      </label>
      <div class="relay-code-actions">
        <button type="button" class="primary" data-modal-copy="${escapeHtml(data.singbox_config || "")}" data-modal-label="完整 sing-box 配置">复制完整 JSON</button>
        <button type="button" data-export-download="singbox" data-export-filename="${escapeHtml(safeName)}-singbox.json">下载 .json</button>
        <button type="button" data-modal-copy="${escapeHtml(data.singbox_subscribe_url || "")}" data-modal-label="sing-box 单节点订阅 URL">复制订阅 URL</button>
      </div>
      <details>
        <summary>仅查看 Outbound 节点片段 JSON</summary>
        <textarea class="relay-code-box" readonly>${escapeHtml(JSON.stringify(data.singbox_outbound || {}, null, 2))}</textarea>
      </details>
    `;
  } else {
    let qrSvgHtml = "";
    try {
      qrSvgHtml = `<div class="relay-qr-wrap">${window.renderQrSvg(data.uri || "", 200)}</div>`;
    } catch (err) {
      qrSvgHtml = `<p class="muted">${escapeHtml(err.message)}</p>`;
    }
    panelHtml = `
      <div class="relay-qr-stage">
        ${qrSvgHtml}
        <span class="muted" style="font-size:12px">适用于 v2rayN / Shadowrocket / NekoBox；Clash 客户端请切换上方「Clash Meta」标签</span>
      </div>
      <label style="display:grid;gap:6px">
        <span style="font-size:12.5px;font-weight:600">分享链接 URI</span>
        <textarea class="relay-code-box" readonly>${escapeHtml(data.uri || "")}</textarea>
      </label>
      <div class="relay-code-actions">
        <button type="button" class="primary" data-modal-copy="${escapeHtml(data.uri || "")}" data-modal-label="分享链接">复制链接</button>
      </div>
    `;
  }

  body.innerHTML = `
    <div class="relay-export-tabs" role="tablist" aria-label="导出格式">
      <button type="button" class="relay-export-tab ${tab === "uri" ? "active" : ""}" data-export-tab="uri">通用链接 QR（v2rayN）</button>
      <button type="button" class="relay-export-tab ${tab === "clash" ? "active" : ""}" data-export-tab="clash">Clash Meta（扫码 / YAML）</button>
      <button type="button" class="relay-export-tab ${tab === "singbox" ? "active" : ""}" data-export-tab="singbox">sing-box 完整配置</button>
    </div>
    ${panelHtml}
  `;
}

$("relayModalCloseBtn").addEventListener("click", closeRelayModal);
$("relayModal").addEventListener("submit", (event) => {
  const groupEditorForm = event.target.closest("[data-group-editor-form]");
  if (groupEditorForm && _groupEditorState) {
    event.preventDefault();
    const name = (groupEditorForm.querySelector("[data-group-editor-name]")?.value || "").trim();
    if (!name) {
      showNotice("分组名称不能为空", "warn");
      return;
    }
    const kind = groupEditorForm.querySelector("[data-group-editor-kind]")?.value || _groupEditorState.kind || "manual";
    const id = _groupEditorState.id;
    const node_tags = [..._groupEditorState.selectedTags];
    runTask(id ? "保存分组" : "创建分组", async () => {
      await request(id ? `/api/groups/${encodeURIComponent(id)}` : "/api/groups", {
        method: id ? "PUT" : "POST",
        body: JSON.stringify({ name, kind, node_tags }),
      });
      _groupEditorState = null;
      closeRelayModal();
      await refresh();
      return id ? `分组「${name}」已更新（${node_tags.length} 个节点）` : `已创建分组「${name}」（${node_tags.length} 个节点）`;
    });
    return;
  }
  const quickGroupForm = event.target.closest("[data-quick-create-group-form]");
  if (quickGroupForm) {
    event.preventDefault();
    const name = (quickGroupForm.querySelector("[data-quick-group-name]")?.value || "").trim();
    if (!name) {
      showNotice("请输入新分组名称", "warn");
      return;
    }
    const tags = [..._addToGroupTags];
    runTask("新建分组并加入", async () => {
      await request("/api/groups", {
        method: "POST",
        body: JSON.stringify({ name, kind: "manual", node_tags: tags }),
      });
      _addToGroupTags = [];
      closeRelayModal();
      await refresh();
      return `已创建分组「${name}」并加入 ${tags.length} 个节点`;
    });
    return;
  }
  const renameForm = event.target.closest("[data-node-rename-form]");
  if (renameForm) {
    event.preventDefault();
    const tag = renameForm.dataset.nodeRenameForm;
    const rawName = renameForm.querySelector("[data-node-rename-input]")?.value || "";
    if (!rawName.trim()) {
      showNotice("节点名称不能为空（如需还原请点击「恢复原名」）", "warn");
      return;
    }
    submitNodeRename(tag, rawName.trim()).catch((err) => showNotice(err.message, "bad"));
    return;
  }
  const form = event.target.closest("[data-iprecon-form]");
  if (!form) return;
  event.preventDefault();
  const input = form.querySelector("[data-iprecon-input]");
  const ip = input?.value.trim();
  if (ip) openManualIpRecon(ip);
});
$("relayModal").addEventListener("input", (event) => {
  if (event.target.matches("[data-group-editor-search]") && _groupEditorState) {
    _groupEditorState.search = event.target.value || "";
    renderGroupEditorListOnly();
  }
});
$("relayModal").addEventListener("change", (event) => {
  const groupPick = event.target.closest("[data-group-pick-tag]");
  if (groupPick && _groupEditorState) {
    const tag = groupPick.dataset.groupPickTag;
    if (groupPick.checked) _groupEditorState.selectedTags.add(tag);
    else _groupEditorState.selectedTags.delete(tag);
    groupPick.closest(".group-picker-row")?.classList.toggle("is-checked", groupPick.checked);
    const countEl = $("relayModalBody")?.querySelector("[data-group-editor-count]");
    if (countEl) countEl.textContent = `已选 ${_groupEditorState.selectedTags.size} / ${nodes.length}`;
    return;
  }
  const routeCheck = event.target.closest("[data-sub-route]");
  if (routeCheck && _subModalState) {
    const routeId = routeCheck.dataset.subRoute;
    if (routeCheck.checked) _subModalState.selectedIds.add(routeId);
    else _subModalState.selectedIds.delete(routeId);
    refreshSubscriptionModalOutputs();
  }
});
$("relayModal").addEventListener("click", (event) => {
  if (event.target === $("relayModal")) {
    closeRelayModal();
    return;
  }
  if (event.target.closest("[data-group-editor-cancel]")) {
    _groupEditorState = null;
    closeRelayModal();
    return;
  }
  const groupFilterBtn = event.target.closest("[data-group-editor-filter]");
  if (groupFilterBtn && _groupEditorState) {
    _groupEditorState.filter = groupFilterBtn.dataset.groupEditorFilter || "all";
    $("relayModalBody")?.querySelectorAll("[data-group-editor-filter]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.groupEditorFilter === _groupEditorState.filter);
    });
    renderGroupEditorListOnly();
    return;
  }
  const groupActionBtn = event.target.closest("[data-group-editor-action]");
  if (groupActionBtn && _groupEditorState) {
    const act = groupActionBtn.dataset.groupEditorAction;
    if (act === "select-visible") {
      filteredGroupEditorNodes().forEach((n) => _groupEditorState.selectedTags.add(n.tag));
    } else if (act === "select-alive") {
      filteredGroupEditorNodes().filter((n) => n.latency?.alive).forEach((n) => _groupEditorState.selectedTags.add(n.tag));
    } else if (act === "clear") {
      _groupEditorState.selectedTags.clear();
    }
    renderGroupEditorListOnly();
    return;
  }
  const appendGroupBtn = event.target.closest("[data-append-to-group]");
  if (appendGroupBtn) {
    const gid = appendGroupBtn.dataset.appendToGroup;
    const grp = nodeGroups.find((g) => g.id === gid);
    const tags = [..._addToGroupTags];
    runTask("加入分组", async () => {
      const res = await request(`/api/groups/${encodeURIComponent(gid)}/members`, {
        method: "POST",
        body: JSON.stringify({ add_tags: tags }),
      });
      _addToGroupTags = [];
      closeRelayModal();
      await refresh();
      return `已将 ${res.added ?? tags.length} 个节点加入「${grp?.name || gid}」`;
    });
    return;
  }
  const confirmChoice = event.target.closest("[data-confirm-choice]");
  if (confirmChoice) {
    const resolve = _activeConfirmResolver;
    _activeConfirmResolver = null;
    const accepted = confirmChoice.dataset.confirmChoice === "ok";
    closeRelayModal();
    if (resolve) resolve(accepted);
    return;
  }
  const subAction = event.target.closest("[data-sub-routes-action]")?.dataset.subRoutesAction;
  if (subAction && _subModalState) {
    const all = _subModalState.allEnabledIds;
    if (subAction === "all") _subModalState.selectedIds = new Set(all);
    else if (subAction === "clear") _subModalState.selectedIds = new Set();
    else if (subAction === "invert") {
      const next = new Set(all.filter((id) => !_subModalState.selectedIds.has(id)));
      _subModalState.selectedIds = next;
    }
    refreshSubscriptionModalOutputs();
    return;
  }
  const subFmt = event.target.closest("[data-sub-format]")?.dataset.subFormat;
  if (subFmt && _subModalState) {
    _subModalState.format = subFmt;
    refreshSubscriptionModalOutputs();
    return;
  }
  const subRule = event.target.closest("[data-sub-rule]")?.dataset.subRule;
  if (subRule && _subModalState) {
    _subModalState.ruleMode = subRule;
    refreshSubscriptionModalOutputs();
    return;
  }
  const subQrMode = event.target.closest("[data-sub-qrmode]")?.dataset.subQrmode;
  if (subQrMode && _subModalState) {
    _subModalState.qrMode = subQrMode;
    refreshSubscriptionModalOutputs();
    return;
  }
  if (event.target.closest("[data-sub-download]") && _subModalState) {
    const subUrl = buildSubscriptionEndpointUrl();
    const fmt = _subModalState.format;
    runTask("下载聚合配置文件", async () => {
      const resp = await fetch(subUrl);
      if (!resp.ok) throw new Error(`拉取配置失败 (${resp.status})`);
      const content = await resp.text();
      const ext = fmt === "clash" ? "yaml" : fmt === "singbox" ? "json" : "txt";
      downloadTextFile(`proxy-pool-relay.${ext}`, content);
      return `已下载 proxy-pool-relay.${ext}`;
    });
    return;
  }
  const expTab = event.target.closest("[data-export-tab]")?.dataset.exportTab;
  if (expTab && _routeExportState) {
    _routeExportState.tab = expTab;
    renderRouteExportModalBody();
    return;
  }
  const expQrMode = event.target.closest("[data-export-qrmode]")?.dataset.exportQrmode;
  if (expQrMode && _routeExportState) {
    _routeExportState.qrMode = expQrMode;
    renderRouteExportModalBody();
    return;
  }
  const expRule = event.target.closest("[data-export-rule]")?.dataset.exportRule;
  if (expRule && _routeExportState) {
    const targetId = _routeExportState.routeId;
    runTask("切换分流规则并刷新配置", async () => {
      const refreshed = await request(`/api/relay/routes/${encodeURIComponent(targetId)}/export?rule_mode=${encodeURIComponent(expRule)}`);
      _routeExportState.ruleMode = expRule;
      _routeExportState.data = refreshed;
      renderRouteExportModalBody();
      if (expRule === "strict_global") return "已切换为纯全局模式（FlClash Global）";
      return expRule === "global_proxy" ? "已切换为全局代理（绕过局域网）" : "已切换为国内直连分流";
    });
    return;
  }
  const expDlBtn = event.target.closest("[data-export-download]");
  if (expDlBtn && _routeExportState) {
    const kind = expDlBtn.dataset.exportDownload;
    const filename = expDlBtn.dataset.exportFilename || (kind === "clash" ? "relay-node.yaml" : "relay-node.json");
    const content = kind === "clash" ? (_routeExportState.data.clash_profile || "") : (_routeExportState.data.singbox_config || "");
    downloadTextFile(filename, content, kind === "clash" ? "application/yaml;charset=utf-8" : "application/json;charset=utf-8");
    showNotice(`已下载 ${filename}`, "ok");
    return;
  }
  const copyBtn = event.target.closest("[data-modal-copy]");
  if (copyBtn) {
    copyText(copyBtn.dataset.modalCopy, copyBtn.dataset.modalLabel || "内容", copyBtn);
    return;
  }
  const rotateBtn = event.target.closest("[data-rotate-sub-token]");
  if (rotateBtn) {
    runTask("重置订阅 Token", async () => {
      const info = await request("/api/relay/subscription-token/rotate", { method: "POST", body: "{}" });
      renderSubscriptionModalBody(info, { resetSelection: false });
      return "订阅链接已重置，旧地址已失效";
    });
    return;
  }
  const reconRefresh = event.target.closest("[data-iprecon-refresh]")?.dataset.ipreconRefresh;
  if (reconRefresh && _ipReconState) {
    const fast = reconRefresh === "fast";
    if (_ipReconState.node?.tag && _ipReconState.target_source !== "manual") {
      openNodeIpRecon(_ipReconState.node.tag, { forceProbe: false, fast, nocache: true });
    } else if (_ipReconState.target_ip) {
      openManualIpRecon(_ipReconState.target_ip, { fast, nocache: true });
    }
    return;
  }
  if (event.target.closest("[data-iprecon-reprobe]") && _ipReconState?.node?.tag) {
    openNodeIpRecon(_ipReconState.node.tag, { forceProbe: true, fast: false, nocache: true });
    return;
  }
  const resetRenameTag = event.target.closest("[data-node-rename-reset]")?.dataset.nodeRenameReset;
  if (resetRenameTag) {
    submitNodeRename(resetRenameTag, "").catch((err) => showNotice(err.message, "bad"));
    return;
  }
  if (event.target.closest("[data-iprecon-toggle-scenes]") && _ipReconState) {
    _ipReconShowAllScenes = !_ipReconShowAllScenes;
    renderIpReconModalBody(_ipReconState, { resetScenes: false });
  }
});

$("relayDrawer")?.addEventListener("click", (event) => {
  if (event.target.closest("[data-close-relay-drawer]")) closeRelayDrawer();
});
$("relayConnectHost")?.addEventListener("click", () => {
  const host = proxyConnectHost();
  if (host) copyText(host, "导出主机地址", $("relayConnectHost"));
});
$("relayRouteSearch")?.addEventListener("input", () => {
  _relayRouteQuery = $("relayRouteSearch").value || "";
  renderRelayRouteTable();
});
$("relayRouteFilterGroup")?.addEventListener("click", (event) => {
  const btn = event.target.closest("[data-relay-route-filter]");
  if (!btn) return;
  _relayRouteFilter = btn.dataset.relayRouteFilter || "all";
  renderRelayRouteTable();
});
$("relayCheckAllBtn")?.addEventListener("click", () => {
  if (_relayBatchChecking) return;
  const targets = getFilteredRelayRoutes().filter((r) => r.enabled);
  if (!targets.length) {
    showNotice("当前没有已启用的中转节点可验真", "warn");
    return;
  }
  runTask("批量验真中转出口", async () => {
    const btn = $("relayCheckAllBtn");
    _relayBatchChecking = true;
    btn.disabled = true;
    btn.textContent = `并发验真 ${targets.length} 项…`;
    try {
      const res = await request("/api/relay/routes/check-batch", {
        method: "POST",
        body: JSON.stringify({ route_ids: targets.map((r) => r.id) }),
      });
      const results = res.results || {};
      let okCount = 0;
      let failCount = 0;
      for (const route of targets) {
        const item = results[route.id] || { alive: false, error: "未返回验真结果" };
        relayCheckResults[route.id] = item;
        if (item.alive) okCount += 1;
        else failCount += 1;
      }
      renderRelayRouteTable();
      return `全部验真完成：通过 ${okCount}，失败 ${failCount}`;
    } finally {
      _relayBatchChecking = false;
      btn.disabled = false;
      btn.textContent = "验真全部";
    }
  });
});

$("relayGuideBtn").addEventListener("click", () => $("relayGuideDrawer").classList.toggle("hidden"));
$("relayGuideCloseBtn").addEventListener("click", () => $("relayGuideDrawer").classList.add("hidden"));

$("relayOpenSubBtn").addEventListener("click", () => runTask("获取聚合订阅", async () => {
  const info = await request("/api/relay/subscription-info");
  openRelayModal("客户端聚合订阅导出", "");
  renderSubscriptionModalBody(info, { resetSelection: true });
  return "订阅地址已就绪";
}));

async function recoverAfterEngineRestart(noticeText = "引擎重载中，正在自动重连确认状态…") {
  showNotice(noticeText, "info");
  let lastStatus = null;
  for (let attempt = 0; attempt < 5; attempt += 1) {
    await new Promise((resolve) => setTimeout(resolve, attempt === 0 ? 1500 : 1200));
    try {
      const status = await request("/api/status");
      lastStatus = status;
      const expected = status.expected_ports || [];
      if (!expected.length || (status.running && status.config_matches_state !== false && status.ready !== false)) {
        return status;
      }
    } catch {
      /* sing-box is still restarting over the user's proxy connection */
    }
  }
  return lastStatus;
}

async function applyRelayWithRecovery() {
  try {
    return await request("/api/relay/apply", { method: "POST", body: "{}" });
  } catch (error) {
    if (!(error instanceof TypeError)) throw error;
    const status = await recoverAfterEngineRestart("中转引擎重载中，正在自动重连确认状态…");
    if (status) {
      return {
        ok: true,
        recovered: true,
        engine_stopped: !status.running && !(status.expected_ports || []).length,
        engine_ready: Boolean(status.running && status.config_matches_state !== false),
        engine: status,
      };
    }
    throw new Error("中转引擎重载导致代理连接短暂中断，请稍后刷新页面确认状态");
  }
}

$("relayApplyBtn").addEventListener("click", () => runTask("应用并重载中转引擎", async () => {
  const res = await applyRelayWithRecovery();
  await refresh().catch(() => {});
  if (res.engine_stopped) return "中转引擎已停止（无启用节点）";
  if (res.recovered && res.engine_ready === false) {
    throw new Error("引擎已重新连接但尚未完全就绪，请检查状态或重试「应用并重载」");
  }
  return "中转配置校验通过并已启动生效";
}));

$("relayCreateTlsBtn").addEventListener("click", () => openTlsForm());
$("relayTlsCancelBtn").addEventListener("click", () => closeRelayDrawer());
$("relayTlsMode").addEventListener("change", syncTlsFormVisibility);
$("relayTlsForm").addEventListener("submit", (event) => {
  event.preventDefault();
  runTask("保存 TLS 证书", async () => {
    const saveBtn = $("relayTlsSaveBtn");
    const prevLabel = saveBtn?.textContent || "保存证书";
    if (saveBtn) {
      saveBtn.disabled = true;
      saveBtn.textContent = "保存中…";
      saveBtn.setAttribute("aria-busy", "true");
    }
    try {
      const id = $("relayTlsId").value;
      const payload = {
        name: $("relayTlsName").value.trim(),
        mode: $("relayTlsMode").value,
        domain: $("relayTlsDomain").value.trim(),
        cloudflare_api_token: $("relayTlsToken").value.trim(),
        acme_email: $("relayTlsEmail").value.trim(),
        cert_path: $("relayTlsCertPath").value.trim(),
        key_path: $("relayTlsKeyPath").value.trim()
      };
      await request(id ? `/api/relay/tls-profiles/${encodeURIComponent(id)}` : "/api/relay/tls-profiles", {
        method: id ? "PUT" : "POST",
        body: JSON.stringify(payload)
      });
      closeRelayDrawer();
      await refresh();
      return "TLS 证书已保存";
    } finally {
      if (saveBtn) {
        saveBtn.disabled = false;
        saveBtn.textContent = prevLabel;
        saveBtn.setAttribute("aria-busy", "false");
      }
    }
  });
});

$("relayTlsList").addEventListener("click", (event) => {
  const btn = event.target.closest("button");
  if (!btn) return;
  if (btn.dataset.tlsEdit) {
    const profile = relayTlsProfiles.find((p) => p.id === btn.dataset.tlsEdit);
    if (profile) openTlsForm(profile);
  } else if (btn.dataset.tlsRegen) {
    runTask("重签自签证书", async () => {
      await request(`/api/relay/tls-profiles/${encodeURIComponent(btn.dataset.tlsRegen)}/regenerate`, { method: "POST", body: "{}" });
      await refresh();
      return "自签证书已重新生成";
    });
  } else if (btn.dataset.tlsDel) {
    confirmTask("删除 TLS 证书", "确定删除该 TLS 证书配置？", async () => {
      await request(`/api/relay/tls-profiles/${encodeURIComponent(btn.dataset.tlsDel)}`, { method: "DELETE", body: "{}" });
      await refresh();
      return "证书已删除";
    });
  }
});

$("relayQuickSetupBtn").addEventListener("click", () => openRelayWizard("vless"));
$("relayWizardCancelBtn").addEventListener("click", () => closeRelayDrawer());
$("relayWizardPort").addEventListener("input", () => {
  _wizardPortTouched = true;
  renderWizardFirewallHint();
});
$("relayWizardProtocol").addEventListener("change", () => {
  syncWizardVisibility();
  renderWizardFirewallHint();
  _wizardPortTouched = false;
  applyWizardSuggestedPort({ protocol: $("relayWizardProtocol").value, startPort: null, force: false });
});
$("relayWizardSuggestPortBtn").addEventListener("click", async () => {
  const proto = $("relayWizardProtocol").value;
  _wizardPortTouched = false;
  const next = await applyWizardSuggestedPort({ protocol: proto, startPort: null, force: true });
  if (next) showNotice(`已随机生成可用高端口 :${next}`, "ok");
});
$("relayWizardFirewallHint")?.addEventListener("click", (event) => {
  const ufwBtn = event.target.closest("[data-copy-ufw]");
  if (ufwBtn) copyText(ufwBtn.dataset.copyUfw, "UFW 防火墙放行命令", ufwBtn);
});
$("relayWizardTargetType").addEventListener("change", syncWizardVisibility);
wireRelayExitPicker(RELAY_WIZARD_PICKER_CFG);
$("relayWizardSelectorSearch")?.addEventListener("input", () => filterRelaySelectorCandidates("relayWizardSelectorCandidates", "relayWizardSelectorSearch"));
$("relayWizardSelectorIncludeDirect").addEventListener("change", () => syncWizardSelectorDefaultOptions());
$("relayWizardSelectorCandidates").addEventListener("change", () => syncWizardSelectorDefaultOptions());

$("relayWizardForm").addEventListener("submit", (event) => {
  event.preventDefault();
  if (_wizardSubmitting) return;

  const snap = {
    proto: $("relayWizardProtocol").value,
    port: Number($("relayWizardPort").value),
    targetType: $("relayWizardTargetType").value,
    customName: $("relayWizardName").value.trim(),
    pickedTls: $("relayWizardTlsProfile").value,
    nodeTag: $("relayWizardNodeTag").value,
    poolId: $("relayWizardPoolId").value,
    selectorTags: Array.from(document.querySelectorAll("#relayWizardSelectorCandidates input[type='checkbox']:checked")).map((box) => box.value),
    includeDirect: $("relayWizardSelectorIncludeDirect").checked,
    selectorDefault: $("relayWizardSelectorDefault").value,
    applyNow: $("relayWizardApplyNow").checked
  };

  runTask("创建链式中转", async () => {
    if (!Number.isInteger(snap.port) || snap.port < 1024 || snap.port > 65535) {
      throw new Error("监听端口必须在 1024 到 65535 之间");
    }
    if (snap.targetType === "node" && !snap.nodeTag) {
      throw new Error("请先导入可用节点，或改为 VPS 直连模式");
    }
    if (snap.targetType === "pool" && !snap.poolId) {
      throw new Error("当前没有可用节点池");
    }
    if (snap.targetType === "selector" && !snap.includeDirect && !snap.selectorTags.length) {
      throw new Error("热切换组至少需要勾选 1 个候选出口");
    }

    const saveBtn = $("relayWizardSaveBtn");
    const prevLabel = saveBtn.textContent;
    _wizardSubmitting = true;
    saveBtn.disabled = true;
    saveBtn.textContent = snap.applyNow ? "创建并启动中…" : "创建中…";
    saveBtn.setAttribute("aria-busy", "true");
    let routeCreated = false;
    let routeName = "";
    try {
      const tlsMode = snap.proto === "vless" ? "reality" : (["hysteria2", "tuic", "anytls", "trojan"].includes(snap.proto) ? "tls" : "none");
      let tlsProfileId = "";
      if (tlsMode === "tls") {
        if (snap.pickedTls && snap.pickedTls !== "__auto__") {
          tlsProfileId = snap.pickedTls;
        } else if (relayTlsProfiles.length) {
          tlsProfileId = relayTlsProfiles[0].id;
        } else {
          const createdTls = await request("/api/relay/tls-profiles", {
            method: "POST",
            body: JSON.stringify({ name: "默认自签证书 (10年)", mode: "self_signed", domain: "www.bing.com" })
          });
          tlsProfileId = createdTls.profile?.id || "";
        }
      }

      let listenerId = relayListeners.find(
        (item) => item.enabled && item.listen_port === snap.port && item.protocol === snap.proto && !item.effective_single_user
      )?.id || "";
      if (!listenerId) {
        const createdListener = await request("/api/relay/listeners", {
          method: "POST",
          body: JSON.stringify({
            name: `${snap.proto.toUpperCase()}-${snap.port}`,
            enabled: true,
            protocol: snap.proto,
            listen_port: snap.port,
            tls_mode: tlsMode,
            tls_profile_id: tlsProfileId
          })
        });
        listenerId = createdListener.listener?.id || "";
      }

      const defaultSuffix = snap.targetType === "direct" ? "直连" : snap.targetType === "selector" ? "热切组" : "中转";
      routeName = snap.customName || `${snap.proto.toUpperCase()}-${defaultSuffix}-${snap.port}`;
      const routeRes = await request("/api/relay/routes", {
        method: "POST",
        body: JSON.stringify({
          name: routeName,
          enabled: true,
          listener_id: listenerId,
          target_type: snap.targetType,
          target_node_tag: snap.targetType === "node" ? snap.nodeTag : "",
          target_pool_id: snap.targetType === "pool" ? snap.poolId : "",
          selector_node_tags: snap.targetType === "selector" ? snap.selectorTags : [],
          selector_include_direct: snap.targetType === "selector" ? snap.includeDirect : false,
          selector_default_tag: snap.targetType === "selector" ? snap.selectorDefault : ""
        })
      });
      routeCreated = true;
      _flashRouteId = routeRes.route?.id || "";

      if (snap.applyNow) {
        saveBtn.textContent = "重载引擎中…";
        try {
          const applyRes = await applyRelayWithRecovery();
          if (applyRes?.recovered && applyRes.engine_ready === false) {
            throw new Error("引擎重连后尚未完全就绪，请点击顶部「应用并重载」重试");
          }
        } catch (applyErr) {
          throw new Error(`节点「${routeName}」已创建，但应用重载失败：${applyErr.message}`);
        }
      }
      closeRelayDrawer();
      await refresh().catch(() => {});
      return snap.applyNow
        ? `已创建「${routeName}」(:${snap.port}) 并启动生效`
        : `已创建「${routeName}」，请点击「应用并重载」使其生效`;
    } catch (error) {
      if (routeCreated) {
        closeRelayDrawer();
        await refresh().catch(() => {});
      }
      throw error;
    } finally {
      _wizardSubmitting = false;
      saveBtn.disabled = false;
      saveBtn.textContent = prevLabel;
      saveBtn.setAttribute("aria-busy", "false");
    }
  });
});

$("relayCreateListenerBtn").addEventListener("click", async () => {
  const port = await fetchSuggestedRelayPort("vless", 8443);
  openListenerForm(null, { port });
});
$("relayListenerCancelBtn").addEventListener("click", () => closeRelayDrawer());
$("relayListenerProtocol").addEventListener("change", syncListenerFormVisibility);
$("relayListenerTlsMode").addEventListener("change", syncListenerFormVisibility);
$("relayListenerTransport").addEventListener("change", syncListenerFormVisibility);
$("relayListenerObfsType").addEventListener("change", syncListenerFormVisibility);
$("relayListenerForm").addEventListener("submit", (event) => {
  event.preventDefault();
  runTask("保存协议入口", async () => {
    const saveBtn = $("relayListenerSaveBtn");
    const prevLabel = saveBtn?.textContent || "保存接入入口";
    if (saveBtn) {
      saveBtn.disabled = true;
      saveBtn.textContent = "保存中…";
      saveBtn.setAttribute("aria-busy", "true");
    }
    try {
      const id = $("relayListenerId").value;
      const pubPort = $("relayListenerPublicPort").value.trim();
      const payload = {
        name: $("relayListenerName").value.trim(),
        enabled: $("relayListenerEnabled").checked,
        protocol: $("relayListenerProtocol").value,
        listen_host: $("relayListenerListenHost").value.trim(),
        listen_port: Number($("relayListenerPort").value),
        public_host: $("relayListenerPublicHost").value.trim(),
        public_port: pubPort ? Number(pubPort) : null,
        single_user: $("relayListenerSingleUser").checked,
        tls_mode: $("relayListenerTlsMode").value,
        tls_profile_id: $("relayListenerTlsProfile").value,
        reality_server_name: $("relayListenerRealitySni").value.trim(),
        reality_handshake_port: Number($("relayListenerRealityPort").value || 443),
        flow: $("relayListenerFlow").value.trim(),
        transport_type: $("relayListenerTransport").value,
        ws_path: $("relayListenerWsPath").value.trim(),
        ws_host: $("relayListenerWsHost").value.trim(),
        grpc_service_name: $("relayListenerGrpcService").value.trim(),
        up_mbps: Number($("relayListenerUpMbps").value || 0),
        down_mbps: Number($("relayListenerDownMbps").value || 0),
        obfs_type: $("relayListenerObfsType").value,
        obfs_password: $("relayListenerObfsPass").value.trim(),
        congestion_control: $("relayListenerCongestion").value,
        zero_rtt_handshake: $("relayListenerZeroRtt").checked,
        ss_method: $("relayListenerSsMethod").value
      };
      await request(id ? `/api/relay/listeners/${encodeURIComponent(id)}` : "/api/relay/listeners", {
        method: id ? "PUT" : "POST",
        body: JSON.stringify(payload)
      });
      closeRelayDrawer();
      await refresh();
      return "协议接入入口已保存（请点击「应用并重载」使新端口生效）";
    } finally {
      if (saveBtn) {
        saveBtn.disabled = false;
        saveBtn.textContent = prevLabel;
        saveBtn.setAttribute("aria-busy", "false");
      }
    }
  });
});

$("relayListenerList").addEventListener("click", (event) => {
  const btn = event.target.closest("button");
  if (!btn) return;
  if (btn.dataset.listenerEdit) {
    const item = relayListeners.find((l) => l.id === btn.dataset.listenerEdit);
    if (item) openListenerForm(item);
  } else if (btn.dataset.listenerKeygen) {
    confirmTask("重置服务端密钥", "重置后旧客户端链接将失效，确认继续？", async () => {
      await request(`/api/relay/listeners/${encodeURIComponent(btn.dataset.listenerKeygen)}/keygen`, { method: "POST", body: "{}" });
      await refresh();
      return "服务端密钥已重置，请应用重载引擎并重新导出链接";
    });
  } else if (btn.dataset.listenerDel) {
    const item = relayListeners.find((l) => l.id === btn.dataset.listenerDel);
    const hasRoutes = Number(item?.route_count || 0) > 0;
    confirmTask("删除协议入口", hasRoutes ? `该入口下挂有 ${item.route_count} 条节点，删除将同时级联移除它们！` : "确认删除该接入入口？", async () => {
      try {
        await request(`/api/relay/listeners/${encodeURIComponent(btn.dataset.listenerDel)}?cascade=true`, { method: "DELETE", body: "{}" });
      } catch (error) {
        if (!(error instanceof TypeError)) throw error;
        const recovered = await recoverAfterEngineRestart("协议入口已删除，引擎重载重连中…");
        if (!recovered) throw new Error("协议入口删除时引擎重载导致连接中断，请刷新确认");
      }
      await refresh().catch(() => {});
      return "协议入口已删除";
    });
  }
});

$("relayCreateRouteBtn").addEventListener("click", () => {
  try {
    openRouteForm();
  } catch (err) {
    showNotice(err.message, "bad");
  }
});
$("relayRouteCancelBtn").addEventListener("click", () => closeRelayDrawer());
$("relayRouteTargetType").addEventListener("change", syncRouteFormVisibility);
wireRelayExitPicker(RELAY_ROUTE_PICKER_CFG);
$("relayRouteSelectorSearch")?.addEventListener("input", () => filterRelaySelectorCandidates("relayRouteSelectorCandidates", "relayRouteSelectorSearch"));
$("relayRouteSelectorIncludeDirect").addEventListener("change", () => syncRouteSelectorDefaultOptions());
$("relayRouteSelectorCandidates").addEventListener("change", () => syncRouteSelectorDefaultOptions());
let _routeSubmitting = false;
$("relayRouteForm").addEventListener("submit", (event) => {
  event.preventDefault();
  if (_routeSubmitting) return;
  runTask("保存对外节点", async () => {
    const saveBtn = $("relayRouteSaveBtn");
    const prevLabel = saveBtn?.textContent || "保存并生效";
    const id = $("relayRouteId").value;
    const applyNow = Boolean($("relayRouteApplyNow")?.checked);
    const selectorTags = Array.from(document.querySelectorAll("#relayRouteSelectorCandidates input[type='checkbox']:checked"))
      .map((box) => box.value);
    const payload = {
      name: $("relayRouteName").value.trim(),
      enabled: $("relayRouteEnabled").checked,
      listener_id: $("relayRouteListener").value,
      target_type: $("relayRouteTargetType").value,
      target_node_tag: $("relayRouteNodeTag").value,
      target_pool_id: $("relayRoutePoolId").value,
      selector_node_tags: selectorTags,
      selector_include_direct: $("relayRouteSelectorIncludeDirect").checked,
      selector_default_tag: $("relayRouteSelectorDefault").value,
      remark: $("relayRouteRemark").value.trim()
    };
    _routeSubmitting = true;
    if (saveBtn) {
      saveBtn.disabled = true;
      saveBtn.textContent = applyNow ? "保存并重载中…" : "保存中…";
      saveBtn.setAttribute("aria-busy", "true");
    }
    let routeSaved = false;
    try {
      const saved = await request(id ? `/api/relay/routes/${encodeURIComponent(id)}` : "/api/relay/routes", {
        method: id ? "PUT" : "POST",
        body: JSON.stringify(payload)
      });
      routeSaved = true;
      _flashRouteId = saved.route?.id || id || "";
      if (applyNow) {
        if (saveBtn) saveBtn.textContent = "重载引擎中…";
        try {
          const applyRes = await applyRelayWithRecovery();
          if (applyRes?.recovered && applyRes.engine_ready === false) {
            throw new Error("引擎重连后尚未完全就绪，请点击顶部「应用并重载」重试");
          }
        } catch (applyErr) {
          throw new Error(`「${payload.name}」已保存，但重载失败：${applyErr.message}`);
        }
      }
      closeRelayDrawer();
      await refresh().catch(() => {});
      return applyNow
        ? `「${payload.name}」已保存并重载生效`
        : `「${payload.name}」已保存（请点击顶部「应用并重载」生效）`;
    } catch (error) {
      if (routeSaved) {
        closeRelayDrawer();
        await refresh().catch(() => {});
      }
      throw error;
    } finally {
      _routeSubmitting = false;
      if (saveBtn) {
        saveBtn.disabled = false;
        saveBtn.textContent = prevLabel;
        saveBtn.setAttribute("aria-busy", "false");
      }
    }
  });
});

$("relayRouteTable").addEventListener("change", (event) => {
  const select = event.target.closest("[data-relay-switch-route]");
  if (!select) return;
  const routeId = select.dataset.relaySwitchRoute;
  const route = relayRoutes.find((r) => r.id === routeId);
  const prevTag = route?.active_exit_tag || "";
  runTask("热切换节点出口", async () => {
    try {
      const res = await request(`/api/relay/routes/${encodeURIComponent(routeId)}/switch-exit`, {
        method: "POST",
        body: JSON.stringify({ target_tag: select.value })
      });
      if (res.route) {
        const idx = relayRoutes.findIndex((r) => r.id === routeId);
        if (idx >= 0) relayRoutes[idx] = res.route;
        _flashRouteId = routeId;
        renderRelayRouteTable();
        _flashRouteId = "";
        refreshStatusOnly().catch(() => {});
      } else {
        await refreshRelayScoped();
      }
      return "出口已热切换生效";
    } catch (error) {
      if (prevTag) select.value = prevTag;
      throw error;
    }
  });
});

$("relayRouteTable").addEventListener("click", (event) => {
  const ipReconBtn = event.target.closest("[data-ip-recon-node]");
  if (ipReconBtn) {
    openNodeIpRecon(ipReconBtn.dataset.ipReconNode);
    return;
  }
  const presetBtn = event.target.closest("[data-wizard-preset]");
  if (presetBtn) {
    openRelayWizard(presetBtn.dataset.wizardPreset);
    return;
  }
  const btn = event.target.closest("button");
  if (!btn) return;
  if (btn.dataset.resetRelayFilter) {
    _relayRouteFilter = "all";
    _relayRouteQuery = "";
    if ($("relayRouteSearch")) $("relayRouteSearch").value = "";
    renderRelayRouteTable();
    return;
  }
  if (btn.dataset.routeToggle) {
    const route = relayRoutes.find((r) => r.id === btn.dataset.routeToggle);
    if (!route) return;
    const nextEnabled = !route.enabled;
    runTask(nextEnabled ? "启用中转节点" : "停用中转节点", async () => {
      await request(`/api/relay/routes/${encodeURIComponent(route.id)}`, {
        method: "PUT",
        body: JSON.stringify({
          name: route.name,
          enabled: nextEnabled,
          listener_id: route.listener_id,
          target_type: route.target_type,
          target_node_tag: route.target_node_tag || "",
          target_pool_id: route.target_pool_id || "",
          selector_node_tags: route.selector_node_tags || [],
          selector_include_direct: Boolean(route.selector_include_direct),
          selector_default_tag: route.selector_default_tag || "",
          remark: route.remark || ""
        })
      });
      _flashRouteId = route.id;
      if (statusSnapshot.running) {
        await applyRelayWithRecovery();
      }
      await refresh().catch(() => {});
      return nextEnabled ? `已启用「${route.name}」` : `已停用「${route.name}」`;
    });
    return;
  }
  if (btn.dataset.copyUfw) {
    copyText(btn.dataset.copyUfw, "UFW 放行命令", btn);
    return;
  }
  if (btn.dataset.routeCopy) {
    const route = relayRoutes.find((r) => r.id === btn.dataset.routeCopy);
    if (route?.share_uri) copyText(route.share_uri, `${route.name} 分享链接`, btn);
    else showNotice("请检查关联接入入口及导出主机设置", "bad");
  } else if (btn.dataset.routeExport) {
    const id = btn.dataset.routeExport;
    runTask("生成节点二维码与配置", async () => {
      const data = await request(`/api/relay/routes/${encodeURIComponent(id)}/export`);
      _routeExportState = {
        routeId: id,
        data,
        tab: "uri",
        ruleMode: data.rule_mode || "cn_direct",
        qrMode: "install",
      };
      openRelayModal(`客户端导出 · ${data.route_name || id}`, "");
      renderRouteExportModalBody();
      return "节点导出详情已打开";
    });
  } else if (btn.dataset.routeCheck) {
    const id = btn.dataset.routeCheck;
    runTask("端到端验真", async () => {
      const res = await request(`/api/relay/routes/${encodeURIComponent(id)}/check-exit`, { method: "POST", body: "{}" });
      relayCheckResults[id] = res;
      renderRelayRouteTable();
      return res.alive ? `验真通过：${res.delay}ms · 出口 ${res.exit_ip || "-"}` : `验真失败：${res.error || "连接失败"}`;
    });
  } else if (btn.dataset.routeEdit) {
    const route = relayRoutes.find((r) => r.id === btn.dataset.routeEdit);
    if (route) {
      try { openRouteForm(route); } catch (err) { showNotice(err.message, "bad"); }
    }
  } else if (btn.dataset.routeDel) {
    confirmTask("删除对外节点", "删除后客户端对应凭据即刻失效；若入口无其他路由将自动清理并立即释放端口，确认删除？", async () => {
      clearPortAvailabilityCache();
      try {
        await request(`/api/relay/routes/${encodeURIComponent(btn.dataset.routeDel)}?cleanup_empty_listener=true`, { method: "DELETE", body: "{}" });
      } catch (error) {
        if (!(error instanceof TypeError)) throw error;
        const recovered = await recoverAfterEngineRestart("节点已删除，引擎重载重连中…");
        if (!recovered) throw new Error("节点删除时引擎重载导致连接中断，请刷新确认");
      }
      await refresh().catch(() => {});
      return "节点已删除并已释放端口";
    });
  }
});

async function bootstrap() {
  try {
    const ready = await loadAuthState();
    if (ready) {
      await refresh();
      requestAnimationFrame(syncSlidingIndicators);
    }
  } catch (error) {
    document.body.classList.remove("auth-pending", "auth-locked");
    throw error;
  }
}

bootstrap().catch((error) => showNotice(error.message, "bad"));
setInterval(() => {
  if (document.hidden) return;
  if (authState.enabled && !authState.authenticated) return;
  refreshStatusOnly().catch(() => {});
}, 15000);
