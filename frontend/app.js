// Global State
let opportunities = [];
let portfolioData = null;
let currentSelectedOpp = null;
let countdownSeconds = 0;
let countdownTimerId = null;
let activeCategory = 'all';
let currentTradingMode = "PAPER";
let tradingModeData = null;

// ==========================================
// SESSION API AUTHENTICATION (NO HARDCODED TOKENS)
// ==========================================
const API_TOKEN_STORAGE_KEY = "pushkar_api_token";
let lastAuthErrorState = null; // null | "401" | "503"
let hasPromptedAuthThisSession = false;

function getApiToken() {
  try {
    return (sessionStorage.getItem(API_TOKEN_STORAGE_KEY) || "").trim();
  } catch (e) {
    return "";
  }
}

function setApiToken(token) {
  try {
    const clean = (token || "").trim();
    if (clean) {
      sessionStorage.setItem(API_TOKEN_STORAGE_KEY, clean);
    } else {
      sessionStorage.removeItem(API_TOKEN_STORAGE_KEY);
    }
  } catch (e) {
    console.warn("sessionStorage unavailable for API token.");
  }
  updateAuthHeaderIndicator();
}

function clearApiToken() {
  setApiToken("");
}

function formatApiError(payload, status) {
  if (!payload) return `Request failed (HTTP ${status}).`;
  const detail = payload.detail;
  if (typeof detail === "string") return detail;
  if (detail && typeof detail === "object") {
    return detail.message || detail.error_code || JSON.stringify(detail);
  }
  if (typeof payload.message === "string") return payload.message;
  return `Request failed (HTTP ${status}).`;
}

function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function updateAuthHeaderIndicator() {
  const btn = document.getElementById("headerAuthBtn");
  const icon = document.getElementById("headerAuthIcon");
  const text = document.getElementById("headerAuthText");
  if (!btn || !icon || !text) return;

  const hasToken = Boolean(getApiToken());
  if (lastAuthErrorState === "503") {
    btn.className = "px-2.5 py-1.5 text-xs font-semibold rounded-lg bg-red-950/50 text-red-300 border border-red-500/50 hover:border-red-400 transition flex items-center";
    icon.className = "fa-solid fa-triangle-exclamation mr-1.5 text-red-400";
    text.textContent = "Server Auth";
  } else if (lastAuthErrorState === "401") {
    btn.className = "px-2.5 py-1.5 text-xs font-semibold rounded-lg bg-amber-950/50 text-amber-300 border border-amber-500/50 hover:border-amber-400 transition flex items-center";
    icon.className = "fa-solid fa-lock mr-1.5 text-amber-400";
    text.textContent = "Auth Needed";
  } else if (hasToken) {
    btn.className = "px-2.5 py-1.5 text-xs font-semibold rounded-lg bg-emerald-950/40 text-emerald-300 border border-emerald-500/40 hover:border-emerald-400 transition flex items-center";
    icon.className = "fa-solid fa-key mr-1.5 text-emerald-400";
    text.textContent = "Auth Set";
  } else {
    btn.className = "px-2.5 py-1.5 text-xs font-semibold rounded-lg bg-slate-800 text-slate-300 border border-slate-700 hover:border-blue-500 transition flex items-center";
    icon.className = "fa-solid fa-key mr-1.5 text-slate-400";
    text.textContent = "Auth";
  }
}

function showAuthBanner(kind, message) {
  lastAuthErrorState = kind;
  const banner = document.getElementById("apiAuthBanner");
  const box = document.getElementById("apiAuthBannerBox");
  const icon = document.getElementById("apiAuthBannerIcon");
  const msgEl = document.getElementById("apiAuthBannerMessage");
  const actionBtn = document.getElementById("apiAuthBannerActionBtn");
  if (banner && box && icon && msgEl) {
    banner.classList.remove("hidden");
    msgEl.textContent = message;
    if (kind === "503") {
      box.className = "rounded-xl border border-red-500/40 bg-red-950/30 px-4 py-2.5 flex items-center justify-between gap-3 text-xs text-red-200";
      icon.className = "fa-solid fa-server text-red-400 flex-shrink-0";
      if (actionBtn) actionBtn.classList.add("hidden");
    } else {
      box.className = "rounded-xl border border-amber-500/40 bg-amber-950/30 px-4 py-2.5 flex items-center justify-between gap-3 text-xs text-amber-200";
      icon.className = "fa-solid fa-lock text-amber-400 flex-shrink-0";
      if (actionBtn) actionBtn.classList.remove("hidden");
    }
  }
  updateAuthHeaderIndicator();
}

function hideAuthBanner() {
  lastAuthErrorState = null;
  const banner = document.getElementById("apiAuthBanner");
  if (banner) banner.classList.add("hidden");
  updateAuthHeaderIndicator();
}

function openApiAuthModal(customMessage) {
  const modal = document.getElementById("apiAuthModal");
  const input = document.getElementById("apiAuthTokenInput");
  const msgEl = document.getElementById("apiAuthModalMessage");
  if (!modal) return;
  if (input) input.value = "";
  if (msgEl) {
    msgEl.className = "text-xs text-slate-400 min-h-[16px]";
    msgEl.textContent = customMessage || (getApiToken()
      ? "A session token is currently saved. Enter a new token to replace it or click Clear Token."
      : "No session token saved yet.");
  }
  modal.classList.remove("hidden");
  if (input) setTimeout(() => input.focus(), 50);
}

function closeApiAuthModal() {
  const modal = document.getElementById("apiAuthModal");
  const input = document.getElementById("apiAuthTokenInput");
  if (input) input.value = "";
  if (modal) modal.classList.add("hidden");
}

async function saveApiAuthToken() {
  const input = document.getElementById("apiAuthTokenInput");
  const msgEl = document.getElementById("apiAuthModalMessage");
  const saveBtn = document.getElementById("apiAuthSaveBtn");
  const token = input ? input.value.trim() : "";

  if (!token) {
    if (msgEl) {
      msgEl.className = "text-xs text-amber-400 min-h-[16px]";
      msgEl.textContent = "Please enter a non-empty API token.";
    }
    return;
  }

  if (saveBtn) saveBtn.disabled = true;
  if (msgEl) {
    msgEl.className = "text-xs text-slate-300 min-h-[16px]";
    msgEl.textContent = "Verifying token...";
  }
  try {
    const res = await fetch("/api/config", {
      method: "GET",
      credentials: "same-origin",
      headers: { "X-API-Token": token },
    });
    if (res.status === 503) {
      showAuthBanner("503", "Server API authentication token (PUSHKAR_API_TOKEN) is not configured on the server (HTTP 503).");
      if (msgEl) {
        msgEl.className = "text-xs text-red-400 min-h-[16px]";
        msgEl.textContent = "Server PUSHKAR_API_TOKEN is not configured (HTTP 503).";
      }
      return;
    }
    if (!res.ok) {
      if (msgEl) {
        msgEl.className = "text-xs text-red-400 min-h-[16px]";
        msgEl.textContent = res.status === 401 ? "Invalid API token (HTTP 401)." : `Verification failed (HTTP ${res.status}).`;
      }
      return;
    }
    setApiToken(token);
    hideAuthBanner();
    closeApiAuthModal();
    await initApp();
  } catch (e) {
    if (msgEl) {
      msgEl.className = "text-xs text-red-400 min-h-[16px]";
      msgEl.textContent = "Network error while verifying token.";
    }
  } finally {
    if (saveBtn) saveBtn.disabled = false;
  }
}

async function clearApiAuthToken() {
  clearApiToken();
  closeApiAuthModal();
  await initApp();
}

async function apiFetch(url, options = {}) {
  const opts = { ...options };
  // Preserve browser-managed credentials (e.g. Caddy Basic Auth) on same-origin requests
  opts.credentials = "same-origin";
  const headers = new Headers(options.headers || {});
  const isSameOriginApi = typeof url === "string" && url.startsWith("/api/");
  const token = getApiToken();
  if (isSameOriginApi && token && !headers.has("X-API-Token")) {
    headers.set("X-API-Token", token);
  }
  opts.headers = headers;

  const res = await fetch(url, opts);
  if (isSameOriginApi) {
    if (res.status === 503) {
      let detail = "Server API authentication token (PUSHKAR_API_TOKEN) is not configured (HTTP 503).";
      try {
        const clone = res.clone();
        const body = await clone.json();
        detail = formatApiError(body, 503);
      } catch (_) {}
      showAuthBanner("503", detail);
    } else if (res.status === 401) {
      showAuthBanner("401", "API authentication required (HTTP 401). Enter PUSHKAR_API_TOKEN or configure Caddy to inject X-API-Token.");
      if (!hasPromptedAuthThisSession) {
        hasPromptedAuthThisSession = true;
      }
    } else if (res.ok && url !== "/api/status" && url !== "/api/health" && !url.startsWith("/api/scanner/") && url !== "/api/fees/live") {
      if (lastAuthErrorState !== null) {
        hideAuthBanner();
      }
    }
  }
  return res;
}

// Initialization
document.addEventListener("DOMContentLoaded", () => {
  updateAuthHeaderIndicator();
  initApp();
  runCalculator();

  // Periodic polling
  setInterval(fetchCountdown, 1000);
  setInterval(fetchTradingMode, 4000);
  setInterval(loadOpportunities, 12000);
  setInterval(loadPortfolio, 8000);
  setInterval(loadLedgerAndJournal, 15000);
  setInterval(fetchBotStatus, 5000);
  setInterval(fetchBrokerStatus, 8000);
  setInterval(fetchBrokerBalances, 15000);
});

async function initApp() {
  // Fire each loader independently to prevent any single promise rejection from halting initialization
  try { fetchTradingMode(); } catch (e) { console.error("fetchTradingMode error", e); }
  try { fetchStatus(); } catch (e) { console.error("fetchStatus error", e); }
  try { fetchBrokerStatus(); } catch (e) { console.error("fetchBrokerStatus error", e); }
  try { fetchBrokerBalances(); } catch (e) { console.error("fetchBrokerBalances error", e); }
  try { fetchCountdown(); } catch (e) { console.error("fetchCountdown error", e); }
  try { loadOpportunities(); } catch (e) { console.error("loadOpportunities error", e); }
  try { loadPortfolio(); } catch (e) { console.error("loadPortfolio error", e); }
  try { loadLedgerAndJournal(); } catch (e) { console.error("loadLedgerAndJournal error", e); }
  try { fetchBotStatus(); } catch (e) { console.error("fetchBotStatus error", e); }
}

async function fetchStatus() {
  try {
    const res = await apiFetch("/api/status");
    const data = await res.json();
    const modeBadge = document.getElementById("modeBadge");
    if (modeBadge) {
      if (data.mode === "LIVE") {
        modeBadge.className = "text-xs px-2 py-0.5 rounded-full font-semibold bg-red-500/10 text-red-400 border border-red-500/30";
        modeBadge.innerHTML = '<i class="fa-solid fa-circle text-[8px] mr-1 animate-pulse"></i> LIVE TRADING';
      } else {
        modeBadge.className = "text-xs px-2 py-0.5 rounded-full font-semibold bg-emerald-500/10 text-emerald-400 border border-emerald-500/30";
        modeBadge.innerHTML = '<i class="fa-solid fa-circle text-[8px] mr-1 animate-pulse"></i> SIMULATION';
      }
    }
  } catch (e) {
    console.error("Status fetch error", e);
  }
}



async function fetchCountdown() {
  try {
    const res = await apiFetch("/api/scanner/countdown");
    const data = await res.json();

    // Main banner countdown elements
    const nextTimeEl = document.getElementById("nextFundingTime");
    if (nextTimeEl) nextTimeEl.innerText = data.next_funding_time_ist;

    const countTimerEl = document.getElementById("countdownTimer");
    if (countTimerEl) countTimerEl.innerText = data.time_remaining_str;

    const ind = document.getElementById("entryWindowIndicator");
    if (ind) {
      if (data.is_entry_window) {
        ind.className = "px-3 py-1.5 rounded-xl text-xs font-semibold bg-emerald-500/20 text-emerald-400 border border-emerald-500/50 sweet-spot-pulse flex items-center shadow";
        ind.innerHTML = '<i class="fa-solid fa-bell mr-1.5 text-emerald-400"></i> SWEET SPOT WINDOW!';
      } else if (data.seconds_remaining < 600) {
        ind.className = "px-3 py-1.5 rounded-xl text-xs font-semibold bg-amber-500/20 text-amber-400 border border-amber-500/40 flex items-center shadow";
        ind.innerHTML = '<i class="fa-solid fa-hourglass-half mr-1.5 text-amber-400"></i> Closing Snapshot Soon';
      } else {
        ind.className = "px-3 py-1.5 rounded-xl text-xs font-semibold bg-slate-800 text-slate-400 border border-slate-700 flex items-center";
        ind.innerHTML = '<i class="fa-regular fa-clock mr-1.5"></i> Waiting Cycle';
      }
    }
  } catch (e) {
    console.error("Countdown fetch error", e);
  }
}



async function loadOpportunities() {
  const icon = document.getElementById("refreshIcon");
  if (icon) icon.classList.add("fa-spin");

  const minSpread = document.getElementById("minSpreadSelect").value;
  try {
    const res = await apiFetch(`/api/scanner/opportunities?min_spread=${minSpread}`);
    const data = await res.json();
    opportunities = data.opportunities || [];
    renderOpportunitiesTable();
    updateSummaryCards();
  } catch (e) {
    console.error("Failed to load opportunities", e);
  } finally {
    if (icon) icon.classList.remove("fa-spin");
  }
}



function updateSummaryCards() {
  if (!opportunities.length) return;
  const top = opportunities[0];
  document.getElementById("topAssetBadge").innerText = top.asset;
  document.getElementById("topSpreadPct").innerText = `${top.spread_8h_pct.toFixed(2)}%`;
  document.getElementById("topDailyPct").innerText = `${top.daily_return_1x_pct.toFixed(1)}%`;
  document.getElementById("topAprPct").innerText = `${Math.round(top.annual_apr_1x).toLocaleString()}%`;
  document.getElementById("pairsMonitored").innerText = `${opportunities.length}`;
  document.getElementById("oppsBadge").innerText = `${opportunities.length}`;

  // Update Category Counts
  const countAll = opportunities.length;
  const countTop = opportunities.filter(o => o.is_major).length;
  const countNegative = opportunities.filter(o => o.delta_fr_pct < 0).length;
  const countMega = opportunities.filter(o => o.spread_8h_pct >= 1.0).length;
  const countVolume = opportunities.filter(o => (o.total_volume_usd || 0) >= 50000 || o.delta_volume_usd >= 50000).length;

  if (document.getElementById("countAll")) document.getElementById("countAll").innerText = countAll;
  if (document.getElementById("countTop")) document.getElementById("countTop").innerText = countTop;
  if (document.getElementById("countNegative")) document.getElementById("countNegative").innerText = countNegative;
  if (document.getElementById("countMega")) document.getElementById("countMega").innerText = countMega;
  if (document.getElementById("countVolume")) document.getElementById("countVolume").innerText = countVolume;
}

function setCategoryFilter(cat) {
  activeCategory = cat;
  const select = document.getElementById("coinCategorySelect");
  if (select) select.value = cat;

  // Update pill styles
  const pills = ['all', 'top', 'negative', 'mega', 'volume'];
  pills.forEach(p => {
    const el = document.getElementById(`pill-${p}`);
    if (!el) return;
    if (p === cat) {
      el.className = "px-3 py-1.5 rounded-xl font-semibold bg-brand-600 text-white shadow-md shadow-brand-500/20 transition flex items-center whitespace-nowrap";
    } else {
      el.className = "px-3 py-1.5 rounded-xl font-semibold bg-slate-800 hover:bg-slate-700 text-slate-300 border border-slate-700 transition flex items-center whitespace-nowrap";
    }
  });

  filterTable();
}

function onCategorySelectChange() {
  const val = document.getElementById("coinCategorySelect").value;
  setCategoryFilter(val);
}

function renderOpportunitiesTable() {
  const tbody = document.getElementById("oppsTableBody");
  const query = (document.getElementById("searchInput").value || "").toUpperCase().trim();
  const sortBy = document.getElementById("sortBySelect") ? document.getElementById("sortBySelect").value : "spread_desc";

  // 1. Filter by search query
  let filtered = opportunities.filter(o => {
    return o.asset.includes(query) || o.delta_symbol.includes(query) || o.cdcx_symbol.includes(query);
  });

  // 2. Filter by Category / Top Coins
  if (activeCategory === "top") {
    filtered = filtered.filter(o => o.is_major);
  } else if (activeCategory === "alt") {
    filtered = filtered.filter(o => !o.is_major);
  } else if (activeCategory === "negative") {
    filtered = filtered.filter(o => o.delta_fr_pct < 0);
  } else if (activeCategory === "positive") {
    filtered = filtered.filter(o => o.delta_fr_pct > 0);
  } else if (activeCategory === "mega") {
    filtered = filtered.filter(o => o.spread_8h_pct >= 1.0);
  } else if (activeCategory === "volume") {
    filtered = filtered.filter(o => (o.total_volume_usd || 0) >= 50000 || o.delta_volume_usd >= 50000);
  }

  // 3. Sort Options
  filtered.sort((a, b) => {
    if (sortBy === "spread_desc") return b.spread_8h_pct - a.spread_8h_pct;
    if (sortBy === "apr_desc") return b.annual_apr_1x - a.annual_apr_1x;
    if (sortBy === "volume_desc") return (b.total_volume_usd || b.delta_volume_usd || 0) - (a.total_volume_usd || a.delta_volume_usd || 0);
    if (sortBy === "delta_fr_asc") return a.delta_fr_pct - b.delta_fr_pct; // Most negative first
    if (sortBy === "asset_asc") return a.asset.localeCompare(b.asset);
    return 0;
  });

  if (!filtered.length) {
    tbody.innerHTML = `<tr><td colspan="11" class="py-8 text-center text-slate-500">No arbitrage pairs matching the selected category and filter.</td></tr>`;
    return;
  }

  tbody.innerHTML = filtered.map(o => {
    // Coloring for negative rates (Longs get paid)
    const deltaFrColor = o.delta_fr_pct < 0 ? "text-cyan-400 font-bold" : (o.delta_fr_pct > 0.1 ? "text-purple-400" : "text-slate-300");
    const cdcxFrColor = o.cdcx_fr_pct < 0 ? "text-cyan-400 font-bold" : "text-slate-300";

    const isLongDelta = o.leg_delta === "LONG";
    const actionBadge = isLongDelta
      ? `<span class="inline-flex items-center px-2 py-0.5 rounded text-[11px] font-semibold bg-emerald-500/10 text-emerald-400 border border-emerald-500/30">
          <i class="fa-solid fa-arrow-up mr-1 text-[9px]"></i> LONG Delta + SHORT CDCX
        </span>`
      : `<span class="inline-flex items-center px-2 py-0.5 rounded text-[11px] font-semibold bg-blue-500/10 text-blue-400 border border-blue-500/30">
          <i class="fa-solid fa-arrow-down mr-1 text-[9px]"></i> SHORT Delta + LONG CDCX
        </span>`;

    const allowedSafetyColors = { emerald: "emerald", blue: "blue", amber: "amber", slate: "slate", red: "red" };
    const safeColor = allowedSafetyColors[o.safety_color] || "slate";
    const safetyBadge = `<span class="px-2 py-0.5 rounded text-[10px] font-semibold bg-${safeColor}-500/10 text-${safeColor}-400 border border-${safeColor}-500/20">${escapeHtml(o.safety_rating)}</span>`;

    const topCoinBadge = o.is_major
      ? `<span class="ml-1.5 px-1.5 py-0.2 rounded text-[9px] font-bold bg-amber-500/20 text-amber-300 border border-amber-500/40 tracking-wider">⭐ TOP COIN</span>`
      : '';

    const roundtripFee = (o.roundtrip_fee_pct || 0.08);
    const netYield = o.net_profit_1_cycle_pct != null ? o.net_profit_1_cycle_pct : (o.spread_8h_pct - roundtripFee);
    const netYieldColor = netYield > 0 ? "text-emerald-400" : "text-amber-400";

    return `
      <tr class="hover:bg-slate-800/40 transition group">
        <td class="py-3 px-4 font-sans">
          <div class="font-bold text-white text-sm flex items-center flex-wrap">
            ${escapeHtml(o.asset)}
            ${topCoinBadge}
            <span class="ml-1.5 text-[10px] text-slate-500 font-mono">${escapeHtml(o.delta_symbol)}</span>
          </div>
          <div class="text-[10px] text-slate-400 font-mono">
            Delta: $${formatPrice(o.delta_price)} | CDCX: $${formatPrice(o.cdcx_price)}
          </div>
        </td>
        <td class="py-3 px-4 ${deltaFrColor}">${o.delta_fr_pct > 0 ? '+' : ''}${o.delta_fr_pct.toFixed(4)}%</td>
        <td class="py-3 px-4 ${cdcxFrColor}">${o.cdcx_fr_pct > 0 ? '+' : ''}${o.cdcx_fr_pct.toFixed(4)}%</td>
        <td class="py-3 px-4 font-bold text-cyan-400 text-sm">${o.spread_8h_pct.toFixed(4)}%</td>
        <td class="py-3 px-4">
          <div class="text-amber-400 font-semibold text-xs flex items-center">
            <i class="fa-solid fa-receipt text-[10px] mr-1 text-amber-500/80"></i>
            ${roundtripFee.toFixed(2)}% RT
          </div>
          <div class="text-[10px] text-slate-400 font-mono">
            D: ${(o.fees?.delta_maker_pct || 0.02).toFixed(2)}% | C: ${(o.fees?.cdcx_maker_pct || 0.02).toFixed(2)}%
          </div>
        </td>
        <td class="py-3 px-4">
          <div class="${netYieldColor} font-bold text-sm">
            ${netYield >= 0 ? '+' : ''}${netYield.toFixed(4)}%
          </div>
          <div class="text-[10px] text-emerald-500/80 font-sans">Pure Net Yield</div>
        </td>
        <td class="py-3 px-4">
          <div class="text-emerald-400 font-semibold">${o.daily_return_1x_pct.toFixed(2)}%</div>
          <div class="text-[10px] text-slate-500">2x: ${o.daily_return_2x_pct.toFixed(2)}%</div>
        </td>
        <td class="py-3 px-4 text-emerald-400 font-semibold">${Math.round(o.annual_apr_1x).toLocaleString()}%</td>
        <td class="py-3 px-4">${actionBadge}</td>
        <td class="py-3 px-4">${safetyBadge}</td>
        <td class="py-3 px-4 text-right">
          <button data-asset="${escapeHtml(o.asset)}" onclick="openTradeModal(this.dataset.asset)" class="px-3 py-1 rounded-lg text-xs font-semibold bg-brand-600 hover:bg-brand-500 text-white transition shadow-md shadow-brand-500/20">
            Hedge
          </button>
        </td>
      </tr>
    `;
  }).join("");
}

function filterTable() {
  renderOpportunitiesTable();
}

function formatPrice(p) {
  if (p >= 100) return p.toFixed(2);
  if (p >= 1) return p.toFixed(4);
  return p.toFixed(6);
}

// Portfolio & Active Positions
async function loadPortfolio() {
  try {
    const res = await apiFetch("/api/portfolio");
    if (!res.ok) return;
    portfolioData = await res.json();
    const s = portfolioData.summary;

    document.getElementById("cashBalance").innerText = `₹${s.cash_balance_inr.toLocaleString('en-IN')}`;
    document.getElementById("lockedMargin").innerText = `₹${s.locked_margin_inr.toLocaleString('en-IN')}`;
    document.getElementById("fundingCollected").innerText = `₹${s.total_funding_collected_inr.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;

    const pnlEl = document.getElementById("netPnl");
    const netPnl = s.all_time_net_pnl_inr !== undefined ? s.all_time_net_pnl_inr : (s.unrealized_pnl_inr + s.total_funding_collected_inr);
    pnlEl.innerText = `₹${netPnl.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
    pnlEl.className = netPnl >= 0 ? "text-2xl font-bold text-emerald-400" : "text-2xl font-bold text-red-400";

    document.getElementById("openPositionsCount").innerText = `${s.open_positions_count}`;
    document.getElementById("activeBadge").innerText = `${s.open_positions_count}`;

    renderPositions();
  } catch (e) {
    console.error("Portfolio load error", e);
  }
}



function renderPositions() {
  const container = document.getElementById("positionsContainer");
  if (!portfolioData || !portfolioData.open_positions || !portfolioData.open_positions.length) {
    container.innerHTML = `
      <div class="bg-[#111827] border border-slate-800 rounded-2xl p-8 text-center text-slate-500">
        <i class="fa-solid fa-shield-halved text-3xl text-slate-600 mb-2 block"></i>
        No active hedged positions open.
        <p class="text-xs text-slate-400 mt-1">Select an opportunity from the Scanner tab and click "Hedge" to execute a market-neutral trade.</p>
      </div>
    `;
    return;
  }

  container.innerHTML = portfolioData.open_positions.map(p => {
    const legD = p.leg_delta;
    const legC = p.leg_cdcx;
    const netPnl = (p.funding_collected_inr || 0) + (p.unrealized_pnl_inr || 0) - (p.fees_paid_inr || 0);

    return `
      <div class="bg-[#111827] border border-slate-800 rounded-2xl p-5 space-y-4 shadow-lg">
        <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-2 border-b border-slate-800 pb-3">
          <div class="flex items-center space-x-3">
            <span class="w-8 h-8 rounded-lg bg-emerald-500/20 text-emerald-400 font-bold flex items-center justify-center font-mono text-xs">
              ${escapeHtml(p.asset)}
            </span>
            <div>
              <div class="font-bold text-white text-sm flex items-center flex-wrap gap-1.5">
                ${escapeHtml(p.asset)} Hedged Arbitrage
                <span class="px-2 py-0.5 rounded text-[10px] font-semibold bg-purple-500/20 text-purple-300">${escapeHtml(p.leverage)}x Leverage</span>
                <span class="px-2 py-0.5 rounded text-[10px] font-bold ${p.mode === 'LIVE' ? 'bg-red-500/20 text-red-400 border border-red-500/40' : 'bg-blue-500/20 text-blue-400 border border-blue-500/40'}">
                  ${p.mode === 'LIVE' ? '● LIVE POSITION' : '○ PAPER POSITION'}
                </span>
              </div>
              <div class="text-[11px] text-slate-400">Entry: ${escapeHtml(p.entry_time)} | Margin: ₹${p.capital_inr.toLocaleString()}</div>
            </div>
          </div>
          <div class="flex items-center space-x-2">
            <button data-position-id="${escapeHtml(p.id)}" onclick="triggerFundingAccrual(this.dataset.positionId)" class="px-3 py-1.5 rounded-lg text-xs font-semibold bg-emerald-600/30 text-emerald-300 hover:bg-emerald-600/50 transition">
              <i class="fa-solid fa-coins mr-1"></i> Accrue 8h Cycle
            </button>
            <button data-position-id="${escapeHtml(p.id)}" onclick="closePosition(this.dataset.positionId)" class="px-3 py-1.5 rounded-lg text-xs font-semibold bg-red-600/20 text-red-300 hover:bg-red-600/40 transition">
              <i class="fa-solid fa-lock-open mr-1"></i> Close & Take Profit
            </button>
          </div>
        </div>

        <!-- 2 Hedged Legs Grid -->
        <div class="grid grid-cols-1 md:grid-cols-2 gap-4 text-xs font-mono">
          <!-- Leg 1: Delta -->
          <div class="bg-slate-900/60 p-3 rounded-xl border border-cyan-900/40 space-y-1">
            <div class="flex justify-between items-center text-cyan-400 font-bold">
              <span>LEG 1: DELTA INDIA</span>
              <span class="px-1.5 py-0.5 rounded text-[10px] ${legD.side === 'LONG' ? 'bg-emerald-500/20 text-emerald-400' : 'bg-red-500/20 text-red-400'}">${escapeHtml(legD.side)}</span>
            </div>
            <div class="flex justify-between text-slate-300">
              <span>Symbol:</span> <span>${escapeHtml(legD.symbol)}</span>
            </div>
            <div class="flex justify-between text-slate-300">
              <span>Entry / Mark Price:</span> <span>$${formatPrice(legD.entry_price)} / $${formatPrice(legD.current_price)}</span>
            </div>
            <div class="flex justify-between text-slate-300">
              <span>Notional / Margin:</span> <span>$${legD.notional_usd.toFixed(1)} / ₹${legD.margin_inr.toLocaleString()}</span>
            </div>
          </div>

          <!-- Leg 2: CoinDCX -->
          <div class="bg-slate-900/60 p-3 rounded-xl border border-purple-900/40 space-y-1">
            <div class="flex justify-between items-center text-purple-400 font-bold">
              <span>LEG 2: COINDCX FUTURES</span>
              <span class="px-1.5 py-0.5 rounded text-[10px] ${legC.side === 'LONG' ? 'bg-emerald-500/20 text-emerald-400' : 'bg-red-500/20 text-red-400'}">${escapeHtml(legC.side)}</span>
            </div>
            <div class="flex justify-between text-slate-300">
              <span>Symbol:</span> <span>${escapeHtml(legC.symbol)}</span>
            </div>
            <div class="flex justify-between text-slate-300">
              <span>Entry / Mark Price:</span> <span>$${formatPrice(legC.entry_price)} / $${formatPrice(legC.current_price)}</span>
            </div>
            <div class="flex justify-between text-slate-300">
              <span>Notional / Margin:</span> <span>$${legC.notional_usd.toFixed(1)} / ₹${legC.margin_inr.toLocaleString()}</span>
            </div>
          </div>
        </div>

        <!-- Position PnL Summary -->
        <div class="bg-slate-900/30 p-3 rounded-xl border border-slate-800 flex flex-wrap items-center justify-between gap-3 text-xs">
          <div>
            <span class="text-slate-400">Cycles Paid:</span>
            <span class="text-white font-bold font-mono ml-1">${p.cycles_completed}</span>
          </div>
          <div>
            <span class="text-slate-400">Funding Collected:</span>
            <span class="text-emerald-400 font-bold font-mono ml-1">₹${(p.funding_collected_inr || 0).toLocaleString()}</span>
          </div>
          <div>
            <span class="text-slate-400">Delta Neutral Drift:</span>
            <span class="text-slate-300 font-mono ml-1">₹${(p.unrealized_pnl_inr || 0).toFixed(2)}</span>
          </div>
          <div>
            <span class="text-slate-400">Fees Paid:</span>
            <span class="text-slate-400 font-mono ml-1">₹${(p.fees_paid_inr || 0).toFixed(2)}</span>
          </div>
          <div>
            <span class="text-slate-400">Net Profit:</span>
            <span class="font-bold font-mono text-sm ml-1 ${netPnl >= 0 ? 'text-emerald-400' : 'text-red-400'}">₹${netPnl.toFixed(2)}</span>
          </div>
        </div>
      </div>
    `;
  }).join("");
}

// Modal and Actions
function openTradeModal(asset) {
  const opp = opportunities.find(o => o.asset === asset);
  if (!opp) return;
  currentSelectedOpp = opp;

  document.getElementById("modalAssetTitle").innerText = `Asset: ${opp.asset} (${opp.delta_symbol} ⟷ ${opp.cdcx_symbol})`;
  document.getElementById("modalAction").innerText = opp.action;
  document.getElementById("modalSpread").innerText = `${opp.spread_8h_pct.toFixed(4)}%`;

  // Update Execution Mode Display in Trade Modal
  const isLive = (currentTradingMode === "LIVE");
  const banner = document.getElementById("modalTradingModeBanner");
  const title = document.getElementById("modalModeTitle");
  const icon = document.getElementById("modalModeIcon");
  const notice = document.getElementById("modalModeNotice");
  const confirmBtn = document.getElementById("confirmTradeBtn");

  if (banner && title) {
    if (isLive) {
      banner.className = "p-2.5 rounded-xl text-xs font-semibold flex items-center justify-between bg-red-500/20 border border-red-500/60 text-red-300";
      title.innerText = "LIVE TRADING (REAL MONEY)";
      if (icon) icon.className = "fa-solid fa-triangle-exclamation text-red-400 animate-pulse";
      if (notice) notice.innerText = "REAL ORDERS ON EXCHANGES";
      if (confirmBtn) {
        confirmBtn.className = "w-full py-2.5 rounded-xl bg-gradient-to-r from-red-600 to-rose-600 hover:from-red-500 hover:to-rose-500 font-bold text-white shadow-lg shadow-red-500/30 transition flex items-center justify-center";
        confirmBtn.innerHTML = '<i class="fa-solid fa-triangle-exclamation mr-2"></i> Submit Real Orders (Live)';
      }
    } else {
      banner.className = "p-2.5 rounded-xl text-xs font-semibold flex items-center justify-between bg-blue-500/15 border border-blue-500/40 text-blue-300";
      title.innerText = "PAPER TRADING (SIMULATION ONLY)";
      if (icon) icon.className = "fa-solid fa-flask text-blue-400";
      if (notice) notice.innerText = "NO REAL RISK";
      if (confirmBtn) {
        confirmBtn.className = "w-full py-2.5 rounded-xl bg-gradient-to-r from-brand-600 to-emerald-600 hover:from-brand-500 hover:to-emerald-500 font-semibold text-white shadow-lg shadow-brand-500/20 transition flex items-center justify-center";
        confirmBtn.innerHTML = '<i class="fa-solid fa-lock mr-2"></i> Open Hedged Position (Paper)';
      }
    }
  }

  document.getElementById("tradeModal").classList.remove("hidden");
  updateModalPreview();
}

function closeTradeModal() {
  document.getElementById("tradeModal").classList.add("hidden");
}

function updateModalPreview() {
  if (!currentSelectedOpp) return;
  const capital = parseFloat(document.getElementById("tradeCapital").value) || 0;
  const leverage = parseInt(document.getElementById("tradeLeverage").value) || 2;

  const half = capital / 2.0;
  document.getElementById("modalDeltaMargin").innerText = `₹${half.toLocaleString('en-IN')}`;
  document.getElementById("modalCdcxMargin").innerText = `₹${half.toLocaleString('en-IN')}`;

  const notional = capital * leverage;
  const grossExpected8h = notional * (currentSelectedOpp.spread_8h_pct / 100.0);
  document.getElementById("modalExpectedPayout").innerText = `₹${grossExpected8h.toFixed(2)}`;

  // Live roundtrip fee calculation (Maker: Delta + CoinDCX)
  const rtFeePct = currentSelectedOpp.roundtrip_fee_pct || 0.08;
  const feeInr = notional * (rtFeePct / 100.0);
  const netInr = grossExpected8h - feeInr;

  const feeEl = document.getElementById("modalLiveFees");
  if (feeEl) feeEl.innerText = `-₹${feeInr.toFixed(2)} (${rtFeePct.toFixed(2)}% RT)`;

  const netEl = document.getElementById("modalNetPayout");
  if (netEl) {
    netEl.innerText = `₹${netInr.toFixed(2)}`;
    netEl.className = netInr >= 0 ? "font-mono text-sm text-emerald-400 font-bold" : "font-mono text-sm text-red-400 font-bold";
  }
}



async function confirmExecuteTrade() {
  if (!currentSelectedOpp) return;
  const isLive = (currentTradingMode === "LIVE");
  if (isLive) {
    const sure = confirm(`⚠️ CAUTION: You are about to place REAL money orders on Delta Exchange India and CoinDCX Futures for ${currentSelectedOpp.asset}!\n\nAre you sure you want to proceed?`);
    if (!sure) return;
  }

  const btn = document.getElementById("confirmTradeBtn");
  btn.disabled = true;
  btn.innerText = isLive ? "Submitting Live Orders..." : "Placing Simulated Orders...";

  const capital = parseFloat(document.getElementById("tradeCapital").value) || 0;
  const leverage = parseInt(document.getElementById("tradeLeverage").value) || 2;

  try {
    const res = await apiFetch("/api/trade/execute", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        asset: currentSelectedOpp.asset,
        capital_inr: capital,
        leverage: leverage,
        live_mode: isLive
      })
    });
    const data = await res.json();
    if (!res.ok) {
      alert(`Trade error: ${data.detail || data.message || "Execution rejected"}`);
      return;
    }
    closeTradeModal();
    await loadPortfolio();
    await fetchTradingMode();
    switchTab("positions");
  } catch (e) {
    alert(`Execution error: ${e}`);
  } finally {
    btn.disabled = false;
    btn.innerHTML = isLive
      ? '<i class="fa-solid fa-triangle-exclamation mr-2"></i> Submit Real Orders (Live)'
      : '<i class="fa-solid fa-lock mr-2"></i> Open Hedged Position (Paper)';
  }
}



async function triggerFundingAccrual(posId) {
  try {
    const res = await apiFetch("/api/trade/accrue-funding", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ position_id: posId })
    });
    const data = await res.json();
    if (data.success) {
      await loadPortfolio();
    }
  } catch (e) {
    console.error(e);
  }
}



async function simulateGlobalFundingCycle() {
  if (!portfolioData || !portfolioData.open_positions || !portfolioData.open_positions.length) {
    alert("ℹ️ Currently no open hedged positions to settle.\n\nOpen an arbitrage position from the Scanner tab or Auto-Bot, then click this button to simulate an 8-hour funding payout (05:30 AM / 01:30 PM / 09:30 PM IST)!");
    return;
  }
  const count = portfolioData.open_positions.length;
  for (const pos of portfolioData.open_positions) {
    await triggerFundingAccrual(pos.id);
  }
  await loadPortfolio();
  if (typeof loadLedgerAndJournal === 'function') {
    await loadLedgerAndJournal();
  }
  alert(`✅ 8-Hour Funding Settlement Cycle Triggered!\n\nSuccessfully processed payouts for ${count} open hedged position(s).\nCheck your updated Available Cash, Funding Collected, and Daily Trading Journal!`);
}

async function closePosition(posId) {
  if (!confirm("Are you sure you want to close this hedged position and take profit?")) return;
  try {
    const res = await apiFetch("/api/trade/close", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ position_id: posId })
    });
    const data = await res.json();
    if (data.success) {
      await loadPortfolio();
    }
  } catch (e) {
    alert(`Failed to close position: ${e}`);
  }
}



async function resetPortfolioModal() {
  if (!confirm("Reset paper trading portfolio balance back to ₹2,00,000 INR?")) return;
  try {
    await apiFetch("/api/portfolio/reset", { method: "POST" });
    await loadPortfolio();
  } catch (e) {
    console.error(e);
  }
}



// Tab Switching
function switchTab(tab) {
  ["scanner", "positions", "ledger", "calculator", "bot"].forEach(t => {
    const pane = document.getElementById(`tab-${t}`);
    const btn = document.getElementById(`tabBtn-${t}`);
    if (pane) pane.classList.add("hidden");
    if (btn) btn.className = "pb-3 text-slate-400 hover:text-slate-200 border-b-2 border-transparent flex items-center whitespace-nowrap";
  });

  const activePane = document.getElementById(`tab-${tab}`);
  const activeBtn = document.getElementById(`tabBtn-${tab}`);
  if (activePane) activePane.classList.remove("hidden");
  if (activeBtn) activeBtn.className = "pb-3 text-brand-500 border-b-2 border-brand-500 font-semibold flex items-center whitespace-nowrap";

  if (tab === "bot") {
    fetchBotStatus();
  } else if (tab === "ledger") {
    loadLedgerAndJournal();
  }
}



// ==========================================
// AUTO-BOT CONTROLLER & LOGIC
// ==========================================
let botState = null;
let botConfigInputsLoaded = false;

async function fetchBotStatus() {
  try {
    const res = await apiFetch("/api/bot/status");
    if (!res.ok) return;
    botState = await res.json();
    renderBotUI();
  } catch (e) {
    console.error("Bot status fetch error", e);
  }
}



function renderBotUI() {
  if (!botState) return;
  const isRunning = !!botState.running;
  const cfg = botState.config || {};
  const stats = botState.stats || {};

  // Header quick button
  const headerBtn = document.getElementById("headerBotBtn");
  const headerText = document.getElementById("headerBotStatusText");
  const headerIcon = document.getElementById("headerBotIcon");
  if (headerBtn && headerText) {
    if (isRunning) {
      headerBtn.className = "px-3 py-1.5 text-xs font-semibold rounded-lg bg-emerald-600/20 text-emerald-300 border border-emerald-500/50 shadow-md shadow-emerald-500/20 transition flex items-center";
      headerText.innerText = "ACTIVE";
      headerText.className = "ml-1 text-emerald-400 font-bold animate-pulse";
      if (headerIcon) headerIcon.className = "fa-solid fa-robot mr-1.5 text-emerald-400 animate-bounce";
    } else {
      headerBtn.className = "px-3 py-1.5 text-xs font-semibold rounded-lg bg-slate-800 text-slate-300 border border-slate-700 hover:border-emerald-500 transition flex items-center";
      headerText.innerText = "OFF";
      headerText.className = "ml-1 text-slate-400 font-bold";
      if (headerIcon) headerIcon.className = "fa-solid fa-robot mr-1.5 text-slate-400";
    }
  }

  // Tab Badge
  const tabPill = document.getElementById("botActivePill");
  if (tabPill) {
    tabPill.innerText = isRunning ? "ACTIVE" : "OFF";
    tabPill.className = isRunning
      ? "ml-2 text-[10px] px-2 py-0.5 rounded-full bg-emerald-500/20 text-emerald-400 font-bold font-mono border border-emerald-500/30 animate-pulse"
      : "ml-2 text-[10px] px-2 py-0.5 rounded-full bg-slate-800 text-slate-400 font-bold font-mono";
  }

  // Tab 4 Elements
  const masterToggle = document.getElementById("botMasterToggle");
  if (masterToggle) masterToggle.checked = isRunning;

  const statusBadge = document.getElementById("botStatusBadge");
  const avatar = document.getElementById("botAvatar");
  const switchLabel = document.getElementById("botSwitchLabel");

  if (statusBadge) {
    statusBadge.className = isRunning
      ? "text-xs px-2.5 py-0.5 rounded-full font-semibold bg-emerald-500/20 text-emerald-400 border border-emerald-500/40"
      : "text-xs px-2.5 py-0.5 rounded-full font-semibold bg-slate-800 text-slate-400 border border-slate-700";
    statusBadge.innerHTML = isRunning
      ? '<i class="fa-solid fa-circle text-[8px] mr-1 animate-pulse"></i> ACTIVE & HEDGING'
      : '<i class="fa-solid fa-circle text-[8px] mr-1"></i> PAUSED';
  }

  if (avatar) {
    avatar.className = isRunning
      ? "w-14 h-14 rounded-2xl bg-gradient-to-tr from-emerald-500/20 to-brand-500/30 border border-emerald-500 text-2xl text-emerald-400 flex items-center justify-center shadow-lg shadow-emerald-500/20 transition-all"
      : "w-14 h-14 rounded-2xl bg-slate-800 border border-slate-700 flex items-center justify-center text-2xl text-slate-400 transition-all";
  }

  if (switchLabel) {
    switchLabel.innerText = isRunning ? "Bot is actively scanning & trading" : "Click toggle to activate";
  }

  // Counters
  if (document.getElementById("botTotalTrades")) document.getElementById("botTotalTrades").innerText = stats.total_trades_opened || 0;
  if (document.getElementById("botProfitCaptured")) document.getElementById("botProfitCaptured").innerText = `₹${(stats.total_funding_captured_inr || 0).toLocaleString()}`;
  if (document.getElementById("botActivePositions")) document.getElementById("botActivePositions").innerText = `${stats.active_positions_count || 0} / ${cfg.max_open_positions || 3}`;
  if (document.getElementById("botLastScan")) document.getElementById("botLastScan").innerText = stats.last_scan_time || "--:--:--";

  // Inputs populate once
  if (!botConfigInputsLoaded) {
    if (document.getElementById("botMinSpread")) document.getElementById("botMinSpread").value = cfg.min_spread_pct ?? 0.30;
    if (document.getElementById("botCapitalPerTrade")) document.getElementById("botCapitalPerTrade").value = cfg.capital_per_trade_inr ?? 25000;
    if (document.getElementById("botMaxPositions")) document.getElementById("botMaxPositions").value = cfg.max_open_positions ?? 3;
    if (document.getElementById("botLeverage")) document.getElementById("botLeverage").value = cfg.leverage ?? 2;
    if (document.getElementById("botEntryTiming")) document.getElementById("botEntryTiming").value = cfg.entry_timing ?? "window_only";
    if (document.getElementById("botOnlyTopCoins")) document.getElementById("botOnlyTopCoins").checked = !!cfg.only_top_coins;
    if (document.getElementById("botAutoClose")) document.getElementById("botAutoClose").checked = (cfg.auto_close_after_cycles ?? 1) > 0;
    botConfigInputsLoaded = true;
  }

  // Logs Console
  renderBotLogs(botState.recent_logs || []);
}

function renderBotLogs(logs) {
  const consoleEl = document.getElementById("botLogsConsole");
  if (!consoleEl) return;

  if (!logs || !logs.length) {
    consoleEl.innerHTML = `<div class="text-slate-500 text-center py-8">Auto-Bot is awaiting initial trigger.</div>`;
    return;
  }

  consoleEl.innerHTML = logs.map(l => {
    let colorClass = "text-slate-300";
    let badgeClass = "bg-slate-800 text-slate-400";
    if (l.level === "SUCCESS") {
      colorClass = "text-emerald-300 font-semibold";
      badgeClass = "bg-emerald-500/20 text-emerald-400 border border-emerald-500/30";
    } else if (l.level === "ACTION") {
      colorClass = "text-cyan-300 font-semibold";
      badgeClass = "bg-cyan-500/20 text-cyan-400 border border-cyan-500/30";
    } else if (l.level === "WARNING") {
      colorClass = "text-amber-300";
      badgeClass = "bg-amber-500/20 text-amber-400 border border-amber-500/30";
    }

    return `
      <div class="flex items-start space-x-2 py-0.5 border-b border-slate-900">
        <span class="text-slate-500 whitespace-nowrap text-[10px]">[${escapeHtml(l.time)}]</span>
        <span class="px-1 py-0.2 rounded text-[9px] font-bold uppercase tracking-wider ${badgeClass}">${escapeHtml(l.level)}</span>
        <span class="${colorClass} flex-1 break-words">${escapeHtml(l.message)}</span>
      </div>
    `;
  }).join("");

  // Auto scroll to bottom
  consoleEl.scrollTop = consoleEl.scrollHeight;
}

async function toggleBot(enable) {
  try {
    const res = await apiFetch("/api/bot/toggle", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled: enable })
    });
    botState = await res.json();
    renderBotUI();
  } catch (e) {
    alert("Error toggling bot: " + e);
  }
}



async function toggleBotQuick() {
  const isRunning = botState ? !!botState.running : false;
  await toggleBot(!isRunning);
  if (!isRunning) {
    switchTab("bot");
  }
}



async function saveBotConfig() {
  const minSpread = parseFloat(document.getElementById("botMinSpread").value) || 0.30;
  const capital = parseFloat(document.getElementById("botCapitalPerTrade").value) || 25000;
  const maxPos = parseInt(document.getElementById("botMaxPositions").value) || 3;
  const leverage = parseInt(document.getElementById("botLeverage").value) || 2;
  const timing = document.getElementById("botEntryTiming").value || "window_only";
  const onlyTop = document.getElementById("botOnlyTopCoins").checked;
  const autoClose = document.getElementById("botAutoClose").checked ? 1 : 0;

  try {
    const res = await apiFetch("/api/bot/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        min_spread_pct: minSpread,
        capital_per_trade_inr: capital,
        max_open_positions: maxPos,
        leverage: leverage,
        entry_timing: timing,
        only_top_coins: onlyTop,
        auto_close_after_cycles: autoClose
      })
    });
    botState = await res.json();
    renderBotUI();
    alert("Auto-Bot rules saved successfully!");
  } catch (e) {
    alert("Error saving bot rules: " + e);
  }
}



// Pushkar Calculator
function runCalculator() {
  const cap = parseFloat(document.getElementById("calcCapital").value) || 0;
  const lev = parseInt(document.getElementById("calcLeverage").value) || 2;
  const spread = parseFloat(document.getElementById("calcSpread").value) || 0;

  const notional = cap * lev;
  const payout8h = notional * (spread / 100.0);
  const daily = payout8h * 3.0;
  const monthly = daily * 30.0;
  const fees = notional * 0.0008; // 0.08% roundtrip maker fee (Delta 0.02% + CDCX 0.02% * 2)

  document.getElementById("calc8hPayout").innerText = `₹${payout8h.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  document.getElementById("calcDailyPayout").innerText = `₹${daily.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  document.getElementById("calcMonthlyPayout").innerText = `₹${monthly.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  document.getElementById("calcFees").innerText = `₹${fees.toFixed(2)}`;
}

// Settings Modal
async function openSettingsModal() {
  const statusEl = document.getElementById("settingsSaveMessage");
  if (statusEl) statusEl.textContent = "Saved API credentials are never displayed. Leave fields blank to keep them.";
  try {
    const res = await apiFetch("/api/config");
    if (!res.ok) throw new Error(`Could not load configuration (HTTP ${res.status}).`);
    const data = await res.json();
    if (statusEl) {
      const configured = [];
      if (data.delta_api_key_set) configured.push("Delta");
      if (data.coindcx_api_key_set) configured.push("CoinDCX");
      statusEl.textContent = configured.length
        ? `${configured.join(" and ")} credentials are saved. Enter both fields for a broker to replace its key pair.`
        : "No broker credentials are saved yet.";
    }
  } catch (e) {
    if (statusEl) statusEl.textContent = e.message || "Could not load current settings.";
  }
  document.getElementById("settingsModal").classList.remove("hidden");
}

function closeSettingsModal() {
  document.getElementById("settingsModal").classList.add("hidden");
  ["settingDeltaKey", "settingDeltaSecret", "settingCdcxKey", "settingCdcxSecret"].forEach(id => {
    document.getElementById(id).value = "";
  });
}

async function saveSettings() {
  const deltaKey = document.getElementById("settingDeltaKey").value.trim();
  const deltaSecret = document.getElementById("settingDeltaSecret").value.trim();
  const cdcxKey = document.getElementById("settingCdcxKey").value.trim();
  const cdcxSecret = document.getElementById("settingCdcxSecret").value.trim();
  const statusEl = document.getElementById("settingsSaveMessage");
  const saveButton = document.getElementById("saveSettingsButton");

  if ((deltaKey && !deltaSecret) || (!deltaKey && deltaSecret)) {
    if (statusEl) statusEl.textContent = "Enter both the Delta API key and secret together, or leave both blank.";
    return;
  }
  if ((cdcxKey && !cdcxSecret) || (!cdcxKey && cdcxSecret)) {
    if (statusEl) statusEl.textContent = "Enter both the CoinDCX API key and secret together, or leave both blank.";
    return;
  }

  const body = {};
  if (deltaKey) body.delta_api_key = deltaKey;
  if (deltaSecret) body.delta_api_secret = deltaSecret;
  if (cdcxKey) body.coindcx_api_key = cdcxKey;
  if (cdcxSecret) body.coindcx_api_secret = cdcxSecret;

  if (saveButton) saveButton.disabled = true;
  if (statusEl) statusEl.textContent = "Saving settings...";
  try {
    const res = await apiFetch("/api/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body)
    });
    const d = await res.json();
    if (!res.ok || !d.success) {
      throw new Error(formatApiError(d, res.status));
    }
    if (statusEl) statusEl.textContent = "Settings saved.";
    document.getElementById("settingDeltaKey").value = "";
    document.getElementById("settingDeltaSecret").value = "";
    document.getElementById("settingCdcxKey").value = "";
    document.getElementById("settingCdcxSecret").value = "";
    await fetchStatus();
    const balances = await fetchBrokerBalances();
    if (statusEl) {
      if (!balances) {
        statusEl.textContent = "Settings saved, but account balances could not be checked. Try again from the broker panel.";
      } else {
        const checks = ["delta", "coindcx"].map(broker => {
          const account = balances[broker] || {};
          const label = broker === "delta" ? "Delta" : "CoinDCX";
          return account.authenticated
            ? `${label}: account connected`
            : `${label}: ${account.message || "authentication failed"}`;
        });
        statusEl.textContent = `Settings saved. ${checks.join(" | ")}`;
      }
    }
  } catch (e) {
    if (statusEl) statusEl.textContent = `Error saving settings: ${e.message || e}`;
  } finally {
    if (saveButton) saveButton.disabled = false;
  }
}



function refreshData() {
  loadOpportunities();
  loadPortfolio();
  fetchCountdown();
  fetchBrokerStatus();
  fetchBrokerBalances();
}

// ==========================================
// BROKER BRIDGE & INDICATOR CONTROLLER
// ==========================================
let brokerData = null;
let brokerBalanceData = null;

async function fetchBrokerStatus() {
  try {
    const res = await apiFetch("/api/brokers/status");
    if (!res.ok) return;
    brokerData = await res.json();
    renderBrokerIndicators();
  } catch (e) {
    console.error("Broker status fetch error", e);
  }
}

async function fetchBrokerBalances() {
  try {
    const res = await apiFetch("/api/brokers/balances");
    if (!res.ok) throw new Error(`Balance request failed (HTTP ${res.status}).`);
    brokerBalanceData = await res.json();
    renderBrokerBalances();
    return brokerBalanceData;
  } catch (e) {
    console.error("Broker balance fetch error", e);
    return null;
  }
}

function formatBrokerBalance(value, currency) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "--";
  const num = Number(value);
  const prefix = currency === "INR" ? "₹" : (currency ? `${currency} ` : "");
  return `${prefix}${num.toLocaleString(currency === "INR" ? "en-IN" : "en-US", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 8
  })}`;
}

function renderBrokerBalances() {
  if (!brokerBalanceData) return;

  const brokerMap = [
    ["delta", "deltaAvailableBalance", "deltaTotalBalance", "deltaBalanceDetails", "deltaBalanceMessage", "deltaAccountAuthStatus"],
    ["coindcx", "cdcxAvailableBalance", "cdcxTotalBalance", "cdcxBalanceDetails", "cdcxBalanceMessage", "cdcxAccountAuthStatus"]
  ];

  brokerMap.forEach(([broker, availableId, totalId, detailsId, messageId, authStatusId]) => {
    const account = brokerBalanceData[broker] || {};
    const availableEl = document.getElementById(availableId);
    const totalEl = document.getElementById(totalId);
    const detailsEl = document.getElementById(detailsId);
    const messageEl = document.getElementById(messageId);
    const authStatusEl = document.getElementById(authStatusId);
    const balances = account.balances || {};
    const error = String(account.message || "");

    if (messageEl) {
      if (error.includes("ip_not_whitelisted")) {
        messageEl.innerText = "This server IP is not allow-listed for the Delta API key. Add the source IP in Delta API settings.";
      } else if (error.includes("UnauthorizedApiAccess")) {
        messageEl.innerText = "The API key is not permitted to read wallet balances. Check its account permissions.";
      } else if (/invalid credentials|invalid_api_key/i.test(error)) {
        messageEl.innerText = "The API key or secret was rejected. Verify or replace the credentials in Settings.";
      } else {
        messageEl.innerText = error ? `Balance unavailable: ${error}` : "";
      }
    }

    if (authStatusEl) {
      authStatusEl.innerText = account.authenticated
        ? "ACCOUNT OK"
        : (error.toLowerCase().includes("not configured") ? "API KEY MISSING" : "AUTH ERROR");
      authStatusEl.className = account.authenticated
        ? "px-2.5 py-0.5 rounded-full text-[10px] font-bold bg-emerald-500/20 text-emerald-400 border border-emerald-500/40 font-mono"
        : "px-2.5 py-0.5 rounded-full text-[10px] font-bold bg-red-500/20 text-red-300 border border-red-500/40 font-mono";
    }

    if (!account.authenticated) {
      if (availableEl) availableEl.innerText = error.toLowerCase().includes("not configured")
        ? "API keys not configured"
        : "Unavailable";
      if (totalEl) totalEl.innerText = "--";
      if (detailsEl) detailsEl.innerText = "";
      return;
    }

    if (availableEl) {
      availableEl.innerText = balances.available !== null
        ? formatBrokerBalance(balances.available, balances.currency)
        : "--";
    }
    if (totalEl) {
      totalEl.innerText = balances.total !== null
        ? formatBrokerBalance(balances.total, balances.currency)
        : "--";
    }
    if (detailsEl) {
      detailsEl.innerText = (balances.items || []).map(item =>
        `${item.asset || "Asset"}: available ${formatBrokerBalance(item.available, item.asset)}, total ${formatBrokerBalance(item.total, item.asset)}`
      ).join("\n");
    }
  });
}



function renderBrokerPill(el, label, info) {
  if (!el) return;
  const connected = Boolean(info && info.connected);
  const statusText = (info && (info.broker_status || info.feed_status)) || (connected ? "CONNECTED" : "DISCONNECTED");
  const latency = (info && typeof info.latency_ms === "number") ? ` ${info.latency_ms}ms` : "";

  if (!connected) {
    el.className = "px-2.5 py-1.5 rounded-xl text-xs font-semibold bg-red-500/15 text-red-400 border border-red-500/40 flex items-center hover:bg-red-500/25 transition cursor-pointer";
    el.innerHTML = `
      <span class="w-2 h-2 rounded-full bg-red-400 mr-1.5"></span>
      <span class="hidden sm:inline font-sans">${escapeHtml(label)}:</span>
      <span class="text-white font-bold font-mono ml-1">${escapeHtml(statusText)}</span>
    `;
    return;
  }

  const isPublicOnly = statusText === "PUBLIC_ONLY";
  const colorClasses = isPublicOnly
    ? "bg-blue-500/15 text-blue-300 border-blue-500/40 hover:bg-blue-500/25"
    : "bg-emerald-500/15 text-emerald-400 border-emerald-500/40 hover:bg-emerald-500/25 shadow-sm shadow-emerald-500/10";
  const dotClass = isPublicOnly ? "bg-blue-400" : "bg-emerald-400 animate-pulse";

  el.className = `px-2.5 py-1.5 rounded-xl text-xs font-semibold ${colorClasses} border flex items-center transition cursor-pointer`;
  el.innerHTML = `
    <span class="w-2 h-2 rounded-full ${dotClass} mr-1.5"></span>
    <span class="hidden sm:inline font-sans">${escapeHtml(label)}:</span>
    <span class="text-white font-bold font-mono ml-1">${escapeHtml(statusText)}${escapeHtml(latency)}</span>
  `;
}

function renderBrokerIndicators() {
  if (!brokerData) return;
  renderBrokerPill(document.getElementById("deltaStatusPill"), "DELTA INDIA", brokerData.delta);
  renderBrokerPill(document.getElementById("coindcxStatusPill"), "COINDCX", brokerData.coindcx);
}



function openBrokerModal(broker) {
  document.getElementById("brokerModal").classList.remove("hidden");
  fetchBrokerBalances();
}

function closeBrokerModal() {
  document.getElementById("brokerModal").classList.add("hidden");
}

async function testBrokerAuth(broker) {
  const msgEl = document.getElementById(broker === "delta" ? "deltaTestMsg" : "cdcxTestMsg");
  if (msgEl) {
    msgEl.className = "text-[11px] text-yellow-400";
    msgEl.textContent = `Verifying with ${broker}...`;
  }

  try {
    const res = await apiFetch("/api/brokers/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ broker: broker })
    });
    const data = await res.json();
    if (msgEl) {
      if (data.success) {
        msgEl.className = "text-[11px] text-emerald-400 font-semibold";
        msgEl.textContent = data.message || "Authentication successful.";
      } else if (data.status === "IP_RESTRICTED") {
        msgEl.className = "text-[11px] text-amber-400 font-semibold";
        msgEl.textContent = `${data.message || "IP is not allow-listed."} ${data.details || ""}`;
      } else {
        msgEl.className = "text-[11px] text-red-400";
        msgEl.textContent = data.message || "Authentication failed.";
      }
    }
  } catch (e) {
    if (msgEl) {
      msgEl.className = "text-[11px] text-red-400";
      msgEl.textContent = `Connection error: ${e}`;
    }
  }
}



// ==========================================
// REAL-TIME EXCHANGE FEES CONTROLLER
// ==========================================
let liveFeeData = null;

async function openFeeModal() {
  document.getElementById("feeModal").classList.remove("hidden");
  await fetchLiveFees();
}

function closeFeeModal() {
  document.getElementById("feeModal").classList.add("hidden");
}

async function fetchLiveFees() {
  try {
    const res = await apiFetch("/api/fees/live");
    liveFeeData = await res.json();
    renderFeeModal();
  } catch (e) {
    console.error("Live fees fetch error", e);
  }
}



function renderFeeModal() {
  if (!liveFeeData) return;
  const d = liveFeeData.delta_exchange_india || {};
  const c = liveFeeData.coindcx_futures || {};

  const dMaker = document.getElementById("feeDeltaMaker");
  if (dMaker) dMaker.innerText = `${(d.maker_commission_rate_pct || 0.02).toFixed(4)}%`;

  const dTaker = document.getElementById("feeDeltaTaker");
  if (dTaker) dTaker.innerText = `${(d.taker_commission_rate_pct || 0.05).toFixed(4)}%`;

  const cMaker = document.getElementById("feeCdcxMaker");
  if (cMaker) cMaker.innerText = `${(c.maker_commission_rate_pct || 0.02).toFixed(4)}%`;

  const cTaker = document.getElementById("feeCdcxTaker");
  if (cTaker) cTaker.innerText = `${(c.taker_commission_rate_pct || 0.05).toFixed(4)}%`;

  const syncBadge = document.getElementById("feeSyncBadge");
  if (syncBadge && liveFeeData.timestamp) {
    syncBadge.innerText = `SYNCED ${new Date(liveFeeData.timestamp).toLocaleTimeString('en-IN')}`;
  }

  // Populate sample contracts
  const tbody = document.getElementById("feeTableBody");
  if (tbody && opportunities.length > 0) {
    const sample = opportunities.slice(0, 10);
    tbody.innerHTML = sample.map(o => {
      const dM = o.fees?.delta_maker_pct || 0.02;
      const dT = o.fees?.delta_taker_pct || 0.05;
      const cM = o.fees?.cdcx_maker_pct || 0.02;
      const rt = o.roundtrip_fee_pct || 0.08;
      return `
        <tr>
          <td class="py-1.5 font-semibold text-white">${escapeHtml(o.asset)} <span class="text-[9px] text-slate-500 font-mono">${escapeHtml(o.delta_symbol)}</span></td>
          <td class="py-1.5 text-emerald-400 font-bold">${dM.toFixed(2)}%</td>
          <td class="py-1.5 text-slate-400">${dT.toFixed(2)}%</td>
          <td class="py-1.5 text-purple-400 font-semibold">${cM.toFixed(2)}%</td>
          <td class="py-1.5 text-right text-amber-400 font-bold">${rt.toFixed(2)}% RT</td>
        </tr>
      `;
    }).join("");
  }
}

// ==========================================
// TRADING MODE (PAPER VS LIVE) CONTROLLER
// ==========================================
async function fetchTradingMode() {
  try {
    const res = await apiFetch("/api/trading/mode");
    if (!res.ok) return;
    const data = await res.json();
    tradingModeData = data;
    currentTradingMode = data.mode || "PAPER";
    updateTradingModeUI(data);
  } catch (e) {
    console.error("Failed to fetch trading mode", e);
  }
}

function updateTradingModeUI(data) {
  const isLive = (data.mode === "LIVE");
  const isLocked = Boolean(data.paper_only_lock);
  const toggle = document.getElementById("tradingModeToggle");
  if (toggle) {
    toggle.checked = isLive && !isLocked;
    toggle.disabled = isLocked;
    toggle.title = isLocked ? "Locked to PAPER-only mode (Phase 2 security policy)" : "Switch trading mode";
  }

  // Header Mode Badge
  const badge = document.getElementById("tradingModeBadge");
  if (badge) {
    if (isLive && !isLocked) {
      badge.className = "text-[11px] px-2.5 py-0.5 rounded-full font-bold bg-red-500/20 text-red-400 border border-red-500/50 flex items-center shadow-lg shadow-red-950 animate-pulse";
      badge.innerHTML = '<i class="fa-solid fa-triangle-exclamation mr-1.5 text-red-400"></i> LIVE TRADING — REAL MONEY';
    } else {
      badge.className = "text-[11px] px-2.5 py-0.5 rounded-full font-bold bg-blue-500/20 text-blue-400 border border-blue-500/40 flex items-center shadow-sm";
      badge.innerHTML = isLocked
        ? '<i class="fa-solid fa-lock mr-1.5 text-blue-400"></i> PAPER-ONLY LOCK — SIMULATION ONLY'
        : '<i class="fa-solid fa-flask mr-1.5 text-blue-400"></i> PAPER TRADING — SIMULATION ONLY';
    }
  }

  // Top Sticky Banner
  const banner = document.getElementById("liveTradingBanner");
  if (banner) {
    if (isLive && !isLocked) {
      banner.classList.remove("hidden");
    } else {
      banner.classList.add("hidden");
    }
  }

  // Circuit Breaker Banner
  const cbBanner = document.getElementById("circuitBreakerBanner");
  const cbReason = document.getElementById("circuitBreakerBannerReason");
  const cbCheck = (data.safety_checks || []).find(c => c.id === "circuit_breaker");
  if (cbBanner) {
    if (cbCheck && !cbCheck.passed) {
      cbBanner.classList.remove("hidden");
      if (cbReason) cbReason.innerText = cbCheck.message || "Daily loss threshold reached. Auto-trading temporarily paused.";
    } else {
      cbBanner.classList.add("hidden");
    }
  }

  // Header Balances & Positions Count
  const balEl = document.getElementById("headerModeBalance");
  if (balEl) {
    const bal = isLive ? (data.live_balance_inr || 0) : (data.paper_balance_inr || 200000);
    balEl.innerText = `₹${Math.round(bal).toLocaleString('en-IN')}`;
    balEl.className = isLive ? "text-red-300 font-bold" : "text-white font-bold";
  }

  const posEl = document.getElementById("headerModePositions");
  if (posEl) {
    posEl.innerText = `${data.active_positions_count || 0}`;
    posEl.className = isLive ? "text-red-300 font-bold" : "text-white font-bold";
  }

  // Header Safety Status Indicator
  const safetyEl = document.getElementById("headerSafetyStatus");
  if (safetyEl) {
    if (isLocked) {
      safetyEl.className = "text-blue-400 hover:text-blue-300 flex items-center transition cursor-pointer font-semibold";
      safetyEl.innerHTML = '<i class="fa-solid fa-lock mr-1 text-blue-400"></i> Safety: PAPER Lock';
    } else if (data.live_eligible) {
      safetyEl.className = "text-emerald-400 hover:text-emerald-300 flex items-center transition cursor-pointer font-semibold";
      safetyEl.innerHTML = '<i class="fa-solid fa-shield-check mr-1 text-emerald-400"></i> Safety: Ready';
    } else {
      const failCount = (data.failed_checks || []).length;
      safetyEl.className = "text-amber-400 hover:text-amber-300 flex items-center transition cursor-pointer font-semibold";
      safetyEl.innerHTML = `<i class="fa-solid fa-shield-halved mr-1 text-amber-400"></i> Safety: ${failCount} Blocked`;
    }
  }
}

function onTradingModeToggleChange(checked) {
  if (tradingModeData && tradingModeData.paper_only_lock) {
    const toggle = document.getElementById("tradingModeToggle");
    if (toggle) toggle.checked = false;
    alert("LIVE trading is disabled by the server-side PAPER-only lock.");
    return;
  }
  if (checked) {
    // Attempting to switch to LIVE
    // Revert visual toggle until explicitly confirmed
    const toggle = document.getElementById("tradingModeToggle");
    if (toggle) toggle.checked = false;
    openLiveConfirmModal();
  } else {
    // Attempting to switch to PAPER
    openLiveToPaperModal();
  }
}

async function openLiveConfirmModal() {
  const modal = document.getElementById("liveModeConfirmModal");
  if (!modal) return;
  modal.classList.remove("hidden");

  // Reset phrase input & button
  const input = document.getElementById("liveConfirmPhraseInput");
  if (input) input.value = "";
  const btn = document.getElementById("confirmLiveSwitchBtn");
  if (btn) btn.disabled = true;

  // Render fresh safety check status
  await renderPreLiveChecks();
}

async function renderPreLiveChecks() {
  const summaryEl = document.getElementById("livePrecheckSummary");
  const listEl = document.getElementById("livePrecheckList");
  const errorAlert = document.getElementById("liveSafetyErrorAlert");
  const errorItems = document.getElementById("liveSafetyErrorItems");

  try {
    const res = await apiFetch("/api/trading/mode");
    if (!res.ok) return;
    const data = await res.json();
    tradingModeData = data;

    if (data.live_eligible && !data.paper_only_lock) {
      if (summaryEl) {
        summaryEl.className = "text-emerald-400 font-mono font-bold text-[11px] flex items-center";
        summaryEl.innerHTML = '<i class="fa-solid fa-circle-check mr-1"></i> ALL 10 SAFETY CHECKS PASSED';
      }
      if (errorAlert) errorAlert.classList.add("hidden");
    } else if (data.paper_only_lock) {
      if (summaryEl) {
        summaryEl.className = "text-blue-400 font-mono font-bold text-[11px] flex items-center";
        summaryEl.innerHTML = '<i class="fa-solid fa-lock mr-1"></i> PAPER-ONLY LOCK ACTIVE';
      }
      if (errorAlert && errorItems) {
        errorAlert.classList.remove("hidden");
        errorItems.innerHTML = '<li><strong>PAPER-Only Lock</strong>: LIVE trading is disabled server-side and cannot be enabled via API.</li>';
      }
    } else {
      if (summaryEl) {
        summaryEl.className = "text-red-400 font-mono font-bold text-[11px] flex items-center";
        summaryEl.innerHTML = `<i class="fa-solid fa-triangle-exclamation mr-1"></i> ${data.failed_checks.length} CHECK(S) FAILED`;
      }
      if (errorAlert && errorItems) {
        errorAlert.classList.remove("hidden");
        errorItems.innerHTML = data.failed_checks.map(c => `<li><strong>${escapeHtml(c.name)}</strong>: ${escapeHtml(c.message || c.details || "")}</li>`).join("");
      }
    }

    if (listEl && data.safety_checks) {
      listEl.innerHTML = data.safety_checks.map(c => `
        <div class="flex items-center justify-between p-1.5 rounded bg-black/40 border ${c.passed ? 'border-emerald-950/60 text-slate-300' : 'border-red-900/60 text-red-300'}">
          <div class="flex items-center space-x-1.5 truncate">
            <i class="fa-solid ${c.passed ? 'fa-check text-emerald-400' : 'fa-xmark text-red-400'} text-xs"></i>
            <span class="truncate">${escapeHtml(c.name)}</span>
          </div>
          <span class="text-[10px] px-1.5 py-0.2 rounded font-mono ${c.passed ? 'bg-emerald-500/10 text-emerald-400' : 'bg-red-500/20 text-red-400'}">
            ${c.passed ? 'PASSED' : 'BLOCKED'}
          </span>
        </div>
      `).join("");
    }
  } catch (e) {
    console.error("Error fetching pre-live checks", e);
  }
}

function checkLiveConfirmPhrase() {
  const input = document.getElementById("liveConfirmPhraseInput");
  const btn = document.getElementById("confirmLiveSwitchBtn");
  if (!input || !btn) return;

  const phraseMatches = (input.value.trim().toUpperCase() === "ENABLE LIVE TRADING");
  const isEligible = Boolean(tradingModeData && tradingModeData.live_eligible && !tradingModeData.paper_only_lock);

  if (phraseMatches && isEligible) {
    btn.disabled = false;
  } else {
    btn.disabled = true;
  }
}

async function submitSwitchToLive() {
  const btn = document.getElementById("confirmLiveSwitchBtn");
  if (btn) {
    btn.disabled = true;
    btn.innerText = "Activating LIVE Trading...";
  }

  try {
    const res = await apiFetch("/api/trading/mode", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        mode: "LIVE",
        confirmation_phrase: "ENABLE LIVE TRADING",
        reason: "User confirmed live trading modal"
      })
    });
    const data = await res.json();
    if (!res.ok) {
      alert(`Failed to activate LIVE mode:\n${formatApiError(data, res.status)}`);
      return;
    }
    cancelLiveModeSwitch();
    await fetchTradingMode();
    await loadPortfolio();
    alert("⚠️ LIVE TRADING MODE ACTIVATED!\nAll subsequent manual and Auto-Bot orders will be placed with real money on Delta Exchange India & CoinDCX Futures.");
  } catch (e) {
    alert(`Error activating LIVE mode: ${e}`);
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.innerHTML = '<i class="fa-solid fa-bolt mr-1.5"></i> Confirm LIVE Mode';
    }
  }
}

function cancelLiveModeSwitch() {
  const modal = document.getElementById("liveModeConfirmModal");
  if (modal) modal.classList.add("hidden");
  const toggle = document.getElementById("tradingModeToggle");
  if (toggle) toggle.checked = (currentTradingMode === "LIVE");
}

function requestSwitchToPaper() {
  openLiveToPaperModal();
}

function openLiveToPaperModal() {
  const modal = document.getElementById("liveToPaperModal");
  if (!modal) return;
  const countEl = document.getElementById("liveToPaperOpenCount");
  if (countEl) countEl.innerText = `${tradingModeData?.live_active_positions || 0}`;
  modal.classList.remove("hidden");
}

function closeLiveToPaperModal() {
  const modal = document.getElementById("liveToPaperModal");
  if (modal) modal.classList.add("hidden");
  const toggle = document.getElementById("tradingModeToggle");
  if (toggle) toggle.checked = (currentTradingMode === "LIVE");
}

async function confirmSwitchToPaper() {
  try {
    const res = await apiFetch("/api/trading/mode", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        mode: "PAPER",
        reason: "User requested switch to paper trading"
      })
    });
    const data = await res.json();
    if (!res.ok) {
      alert(`Error switching to Paper: ${data.detail || data.message}`);
      return;
    }
    closeLiveToPaperModal();
    await fetchTradingMode();
    await loadPortfolio();
  } catch (e) {
    alert(`Failed to switch to paper mode: ${e}`);
  }
}

function openSafetyModal() {
  const modal = document.getElementById("safetyChecksModal");
  if (!modal) return;
  modal.classList.remove("hidden");
  renderFullSafetyModal();
}

function closeSafetyModal() {
  const modal = document.getElementById("safetyChecksModal");
  if (modal) modal.classList.add("hidden");
}

async function renderFullSafetyModal() {
  const statusEl = document.getElementById("safetyModalOverallStatus");
  const listEl = document.getElementById("safetyModalDetailsList");
  if (!listEl) return;

  try {
    const res = await apiFetch("/api/trading/mode");
    const data = await res.json();

    if (statusEl) {
      if (data.live_eligible) {
        statusEl.className = "font-bold font-mono px-2.5 py-0.5 rounded-full bg-emerald-500/20 text-emerald-400 border border-emerald-500/40";
        statusEl.innerText = "PASSED — READY FOR LIVE";
      } else {
        statusEl.className = "font-bold font-mono px-2.5 py-0.5 rounded-full bg-red-500/20 text-red-400 border border-red-500/40";
        statusEl.innerText = `BLOCKED — ${data.failed_checks.length} FAILED`;
      }
    }

    listEl.innerHTML = (data.safety_checks || []).map((c, i) => {
      let extraAction = "";
      if (c.id === "circuit_breaker" && !c.passed) {
        extraAction = `
          <div class="mt-2 pl-7 flex items-center">
            <button onclick="resetCircuitBreaker(); closeSafetyModal();" class="px-2.5 py-1 rounded bg-amber-500 hover:bg-amber-400 text-black text-xs font-bold transition flex items-center shadow">
              <i class="fa-solid fa-rotate-right mr-1.5"></i> Reset Circuit Breaker Now
            </button>
          </div>
        `;
      }
      return `
        <div class="p-3 rounded-xl bg-slate-900/80 border ${c.passed ? 'border-slate-800' : 'border-red-900/60'} space-y-1">
          <div class="flex items-center justify-between">
            <div class="font-bold flex items-center ${c.passed ? 'text-white' : 'text-red-300'}">
              <span class="w-5 h-5 rounded-full flex items-center justify-center mr-2 text-xs ${c.passed ? 'bg-emerald-500/20 text-emerald-400' : 'bg-red-500/20 text-red-400'}">
                ${c.passed ? '✓' : '✕'}
              </span>
              ${i + 1}. ${escapeHtml(c.name)}
            </div>
            <span class="text-[10px] px-2 py-0.5 rounded font-mono ${c.passed ? 'bg-emerald-500/10 text-emerald-400 border border-emerald-500/30' : 'bg-red-500/20 text-red-400 border border-red-500/40'}">
              ${c.passed ? 'PASSED' : 'BLOCKED'}
            </span>
          </div>
          <p class="text-[11px] text-slate-400 pl-7 font-sans">${escapeHtml(c.message || c.details || "")}</p>
          ${extraAction}
        </div>
      `;
    }).join("");
  } catch (e) {
    console.error("Error in renderFullSafetyModal", e);
  }
}

async function resetCircuitBreaker() {
  try {
    const res = await apiFetch("/api/risk/circuit-breaker/reset", { method: "POST" });
    const data = await res.json();
    if (data.success) {
      const banner = document.getElementById("circuitBreakerBanner");
      if (banner) banner.classList.add("hidden");
      alert("Circuit breaker has been reset successfully! Normal trading is now enabled.");
      fetchTradingMode();
      fetchBotStatus();
    } else {
      alert("Failed to reset circuit breaker: " + (data.message || "Unknown error"));
    }
  } catch (e) {
    console.error("Error resetting circuit breaker", e);
    alert("Error resetting circuit breaker: " + e.message);
  }
}

// ==========================================
// TRADE HISTORY LEDGER & DAILY JOURNAL
// ==========================================
let ledgerEvents = [];
let journalDays = [];
let ledgerSummary = null;
let currentLedgerSubView = 'journal';

async function loadLedgerAndJournal() {
  const icon = document.getElementById("ledgerRefreshIcon");
  if (icon) icon.classList.add("fa-spin");

  try {
    const [resLedger, resJournal, resSummary] = await Promise.all([
      apiFetch("/api/ledger/history?limit=300"),
      apiFetch("/api/ledger/journal"),
      apiFetch("/api/ledger/summary")
    ]);

    if (!resLedger.ok || !resJournal.ok || !resSummary.ok) {
      throw new Error(`Server returned HTTP error status (Ledger: ${resLedger.status}, Journal: ${resJournal.status})`);
    }

    const dataLedger = await resLedger.json();
    const dataJournal = await resJournal.json();
    const dataSummary = await resSummary.json();

    ledgerEvents = dataLedger.events || [];
    journalDays = dataJournal.journal || [];
    ledgerSummary = dataSummary || {};

    updateLedgerSummaryCards();
    renderDailyJournal();
    renderLedgerTable();
  } catch (e) {
    console.error("Failed to load ledger and journal", e);
    const container = document.getElementById("journalCardsContainer");
    if (container && (!journalDays || !journalDays.length)) {
      container.innerHTML = `
        <div class="bg-red-950/20 border border-red-800/50 rounded-2xl p-6 text-center text-red-300">
          <i class="fa-solid fa-circle-exclamation text-3xl text-red-400 mb-2 block"></i>
          <p class="font-bold text-sm">Failed to load daily journal records</p>
          <p class="text-xs text-red-400/80 mt-1">${e.message || 'Check server connection'}</p>
          <button onclick="loadLedgerAndJournal()" class="mt-3 px-3 py-1.5 bg-red-800 hover:bg-red-700 text-white rounded-lg text-xs font-semibold inline-flex items-center">
            <i class="fa-solid fa-rotate-right mr-1.5"></i> Retry Fetching Journal
          </button>
        </div>
      `;
    }
  } finally {
    if (icon) icon.classList.remove("fa-spin");
  }
}

function updateLedgerSummaryCards() {
  if (!ledgerSummary) return;

  const netPnlEl = document.getElementById("ledgerSummaryNetPnl");
  if (netPnlEl) {
    const pnl = ledgerSummary.all_time_net_pnl_inr || 0;
    netPnlEl.innerText = `₹${pnl.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
    netPnlEl.className = pnl >= 0 ? "text-2xl font-bold text-emerald-400" : "text-2xl font-bold text-red-400";
  }

  const fundingEl = document.getElementById("ledgerSummaryFunding");
  if (fundingEl) {
    fundingEl.innerText = `₹${(ledgerSummary.total_funding_collected_inr || 0).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  }

  const feesEl = document.getElementById("ledgerSummaryFees");
  if (feesEl) {
    feesEl.innerText = `₹${(ledgerSummary.total_fees_paid_inr || 0).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  }

  const winRateEl = document.getElementById("ledgerSummaryWinRate");
  if (winRateEl) {
    winRateEl.innerText = `${(ledgerSummary.overall_win_rate_pct || 100).toFixed(1)}%`;
  }

  const tradesCountEl = document.getElementById("ledgerSummaryTradesCount");
  if (tradesCountEl) {
    tradesCountEl.innerText = `${ledgerSummary.total_trades_settled || 0}`;
  }

  const daysEl = document.getElementById("ledgerSummaryDays");
  if (daysEl) {
    daysEl.innerText = `${ledgerSummary.profitable_days_count || 0} / ${ledgerSummary.total_trading_days || 0}`;
  }

  const badgeEl = document.getElementById("ledgerBadge");
  if (badgeEl) {
    badgeEl.innerText = `${ledgerEvents.length}`;
  }
}

function setLedgerSubView(view) {
  currentLedgerSubView = view;
  const btnJournal = document.getElementById("btnSubViewJournal");
  const btnLedger = document.getElementById("btnSubViewLedger");
  const paneJournal = document.getElementById("journalSubView");
  const paneLedger = document.getElementById("ledgerTableSubView");

  if (view === 'journal') {
    if (btnJournal) btnJournal.className = "px-4 py-2 rounded-lg text-xs font-bold transition flex items-center bg-brand-600 text-white shadow-md shadow-brand-500/20";
    if (btnLedger) btnLedger.className = "px-4 py-2 rounded-lg text-xs font-bold transition flex items-center text-slate-400 hover:text-white hover:bg-slate-800";
    if (paneJournal) paneJournal.classList.remove("hidden");
    if (paneLedger) paneLedger.classList.add("hidden");
  } else {
    if (btnJournal) btnJournal.className = "px-4 py-2 rounded-lg text-xs font-bold transition flex items-center text-slate-400 hover:text-white hover:bg-slate-800";
    if (btnLedger) btnLedger.className = "px-4 py-2 rounded-lg text-xs font-bold transition flex items-center bg-brand-600 text-white shadow-md shadow-brand-500/20";
    if (paneJournal) paneJournal.classList.add("hidden");
    if (paneLedger) paneLedger.classList.remove("hidden");
  }

  // Auto trigger load if empty
  if (!journalDays || journalDays.length === 0 || !ledgerEvents || ledgerEvents.length === 0) {
    loadLedgerAndJournal();
  }
}

function renderDailyJournal() {
  const container = document.getElementById("journalCardsContainer");
  if (!container) return;

  if (!journalDays || !journalDays.length) {
    container.innerHTML = `
      <div class="bg-[#111827] border border-slate-800 rounded-2xl p-8 text-center text-slate-500">
        <i class="fa-solid fa-book-open text-3xl text-slate-600 mb-2 block"></i>
        No daily journal records logged yet. Open hedged positions to start journal tracking.
      </div>
    `;
    return;
  }

  container.innerHTML = journalDays.map((day) => {
    const netPnl = (typeof day.net_realized_pnl_inr === 'number') ? day.net_realized_pnl_inr : 0;
    const isProfitable = (netPnl >= 0);
    const dailyRoi = (typeof day.daily_roi_pct === 'number') ? day.daily_roi_pct : 0;
    const grossFunding = (typeof day.gross_funding_collected_inr === 'number') ? day.gross_funding_collected_inr : 0;
    const feesPaid = (typeof day.total_fees_paid_inr === 'number') ? day.total_fees_paid_inr : 0;
    const deltaDrift = (typeof day.delta_drift_pnl_inr === 'number') ? day.delta_drift_pnl_inr : 0;
    const winRate = (typeof day.win_rate_pct === 'number') ? day.win_rate_pct : 100;
    const totalDeployed = (typeof day.total_capital_deployed_inr === 'number') ? day.total_capital_deployed_inr : 0;

    const statusBadge = isProfitable
      ? `<span class="px-2.5 py-0.5 rounded-full text-[10px] font-bold bg-emerald-500/15 text-emerald-400 border border-emerald-500/30 font-mono"><i class="fa-solid fa-circle-check mr-1"></i> PROFITABLE DAY (+${dailyRoi.toFixed(2)}% ROI)</span>`
      : `<span class="px-2.5 py-0.5 rounded-full text-[10px] font-bold bg-red-500/15 text-red-400 border border-red-500/30 font-mono"><i class="fa-solid fa-triangle-exclamation mr-1"></i> DRAWDOWN DAY (${dailyRoi.toFixed(2)}% ROI)</span>`;

    const eventsHtml = (day.events || []).map(ev => {
      let icon = '<i class="fa-solid fa-arrow-right-to-bracket text-blue-400"></i>';
      let typeBadge = '<span class="px-1.5 py-0.5 rounded text-[9px] font-mono bg-blue-500/20 text-blue-300">ENTRY</span>';
      const spreadVal = (typeof ev.spread_8h_pct === 'number') ? ev.spread_8h_pct.toFixed(2) : '0.00';
      const capVal = (typeof ev.capital_inr === 'number') ? ev.capital_inr.toLocaleString() : '0';
      let outcome = `Spread: <b class="text-cyan-400">${spreadVal}%</b> | Capital: ₹${capVal}`;

      if (ev.type === "FUNDING") {
        icon = '<i class="fa-solid fa-coins text-amber-400"></i>';
        typeBadge = '<span class="px-1.5 py-0.5 rounded text-[9px] font-mono bg-amber-500/20 text-amber-300">FUNDING</span>';
        const earnedVal = (typeof ev.earned_inr === 'number') ? ev.earned_inr.toFixed(2) : '0.00';
        outcome = `Payout: <b class="text-emerald-400">+₹${earnedVal}</b> (Cycle #${escapeHtml(ev.cycle_number || 1)})`;
      } else if (ev.type === "EXIT") {
        icon = '<i class="fa-solid fa-flag-checkered text-emerald-400"></i>';
        typeBadge = '<span class="px-1.5 py-0.5 rounded text-[9px] font-mono bg-emerald-500/20 text-emerald-300">EXIT</span>';
        const netVal = (typeof ev.net_pnl_inr === 'number') ? ev.net_pnl_inr : 0;
        const retVal = (typeof ev.return_pct === 'number') ? ev.return_pct : 0;
        outcome = `Net Realized: <b class="${netVal >= 0 ? 'text-emerald-400' : 'text-red-400'}">₹${netVal.toLocaleString(undefined, { minimumFractionDigits: 2 })}</b> (${retVal >= 0 ? '+' : ''}${retVal.toFixed(2)}%)`;
      }

      return `
        <div class="flex items-center justify-between p-2 rounded-lg bg-black/40 border border-slate-800/80 text-[11px] font-mono hover:border-slate-700 transition">
          <div class="flex items-center space-x-2 truncate">
            <span class="text-slate-500 text-[10px]">${escapeHtml(ev.time_ist || '')}</span>
            ${icon}
            ${typeBadge}
            <strong class="text-white">${escapeHtml(ev.asset || 'N/A')}</strong>
            <span class="text-[9px] px-1 py-0.2 rounded ${ev.mode === 'LIVE' ? 'bg-red-500/20 text-red-300' : 'bg-blue-500/20 text-blue-300'}">${escapeHtml(ev.mode || 'PAPER')}</span>
          </div>
          <div class="text-right truncate ml-2">
            ${outcome}
          </div>
        </div>
      `;
    }).join("");

    return `
      <div class="bg-[#111827] border border-slate-800 rounded-2xl p-5 space-y-4 shadow-lg hover:border-slate-700/80 transition">
        <!-- Day Card Header -->
        <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-2 border-b border-slate-800 pb-3">
          <div class="flex items-center space-x-3">
            <div class="w-10 h-10 rounded-xl bg-slate-900 border border-slate-700 flex items-center justify-center font-bold text-slate-300">
              <i class="fa-regular fa-calendar text-base text-amber-400"></i>
            </div>
            <div>
              <div class="flex items-center space-x-2">
                <h4 class="font-bold text-white text-base">${escapeHtml(day.date)}</h4>
                <span class="text-xs text-slate-400 font-normal">(${escapeHtml(day.day_name || '')})</span>
                ${statusBadge}
              </div>
              <p class="text-xs text-slate-400">${escapeHtml(day.trades_closed || 0)} closed settlements • ${escapeHtml(day.trades_opened || 0)} trade entries</p>
            </div>
          </div>
          <div class="text-left sm:text-right">
            <div class="text-xs text-slate-400 font-sans">Net Daily Realized PnL</div>
            <div class="text-xl font-bold font-mono ${isProfitable ? 'text-emerald-400' : 'text-red-400'}">
              ${isProfitable ? '+' : ''}₹${netPnl.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
            </div>
          </div>
        </div>

        <!-- Metrics Grid -->
        <div class="grid grid-cols-2 sm:grid-cols-5 gap-2.5 text-xs font-mono">
          <div class="bg-black/30 p-2.5 rounded-xl border border-slate-800/80">
            <span class="text-slate-400 block text-[10px] font-sans">GROSS FUNDING</span>
            <span class="text-emerald-400 font-bold">₹${grossFunding.toLocaleString(undefined, { minimumFractionDigits: 2 })}</span>
          </div>
          <div class="bg-black/30 p-2.5 rounded-xl border border-slate-800/80">
            <span class="text-slate-400 block text-[10px] font-sans">MAKER FEES</span>
            <span class="text-slate-300 font-bold">₹${feesPaid.toFixed(2)}</span>
          </div>
          <div class="bg-black/30 p-2.5 rounded-xl border border-slate-800/80">
            <span class="text-slate-400 block text-[10px] font-sans">DELTA DRIFT PnL</span>
            <span class="${deltaDrift >= 0 ? 'text-emerald-400' : 'text-slate-300'} font-bold">₹${deltaDrift.toFixed(2)}</span>
          </div>
          <div class="bg-black/30 p-2.5 rounded-xl border border-slate-800/80">
            <span class="text-slate-400 block text-[10px] font-sans">WIN RATE</span>
            <span class="text-amber-400 font-bold">${winRate.toFixed(1)}%</span>
          </div>
          <div class="bg-black/30 p-2.5 rounded-xl border border-slate-800/80 col-span-2 sm:col-span-1">
            <span class="text-slate-400 block text-[10px] font-sans">TOTAL DEPLOYED</span>
            <span class="text-white font-bold">₹${totalDeployed.toLocaleString()}</span>
          </div>
        </div>

        <!-- Automated Daily Journal Note -->
        <div class="bg-amber-500/10 border border-amber-500/25 rounded-xl p-3 text-xs text-amber-200/90 leading-relaxed space-y-1">
          <div class="flex items-center text-amber-400 font-bold text-[11px] uppercase tracking-wider">
            <i class="fa-solid fa-pen-fancy mr-1.5"></i> Daily Algorithmic Journal Analysis
          </div>
          <p class="font-sans text-[11px]">${escapeHtml(day.journal_note || 'Delta-neutral funding arbitrage executed smoothly with maker limit fills.')}</p>
        </div>

        <!-- Expandable Events List Accordion -->
        <div class="pt-1">
          <button data-date="${escapeHtml(day.date)}" onclick="toggleDayAccordion(this.dataset.date)" class="text-xs text-blue-400 hover:text-blue-300 font-semibold flex items-center transition">
            <i id="accordionIcon-${escapeHtml(day.date)}" class="fa-solid fa-chevron-right mr-1.5 text-[10px] transition-transform"></i>
            <span>View All Logged Events for ${escapeHtml(day.date)} (${(day.events || []).length} events)</span>
          </button>
          <div id="accordionContent-${escapeHtml(day.date)}" class="hidden mt-3 space-y-1.5 pl-2 border-l-2 border-slate-800">
            ${eventsHtml || '<div class="text-slate-500 text-xs py-2">No individual events logged for this day.</div>'}
          </div>
        </div>
      </div>
    `;
  }).join("");
}

function toggleDayAccordion(dateStr) {
  const content = document.getElementById(`accordionContent-${dateStr}`);
  const icon = document.getElementById(`accordionIcon-${dateStr}`);
  if (!content) return;

  const isHidden = content.classList.contains("hidden");
  if (isHidden) {
    content.classList.remove("hidden");
    if (icon) icon.className = "fa-solid fa-chevron-down mr-1.5 text-[10px] transition-transform text-blue-400";
  } else {
    content.classList.add("hidden");
    if (icon) icon.className = "fa-solid fa-chevron-right mr-1.5 text-[10px] transition-transform";
  }
}

function renderLedgerTable() {
  const tbody = document.getElementById("ledgerTableBody");
  if (!tbody) return;

  const search = (document.getElementById("ledgerSearchInput")?.value || "").toUpperCase().trim();
  const filterMode = document.getElementById("ledgerFilterMode")?.value || "ALL";
  const filterEvent = document.getElementById("ledgerFilterEvent")?.value || "ALL";

  let filtered = ledgerEvents;
  if (search) {
    filtered = filtered.filter(e => (e.asset || "").toUpperCase().includes(search));
  }
  if (filterMode !== "ALL") {
    filtered = filtered.filter(e => (e.mode || "") === filterMode);
  }
  if (filterEvent !== "ALL") {
    filtered = filtered.filter(e => (e.event_type || "") === filterEvent);
  }

  if (!filtered.length) {
    tbody.innerHTML = `
      <tr>
        <td colspan="10" class="py-8 text-center text-slate-500">
          No ledger transactions match the current filters.
        </td>
      </tr>
    `;
    return;
  }

  tbody.innerHTML = filtered.map(e => {
    let typeBadge = "";
    if (e.event_type === "TRADE_ENTRY") {
      typeBadge = '<span class="px-2 py-0.5 rounded text-[10px] font-bold bg-blue-500/20 text-blue-400 border border-blue-500/30 font-mono">ENTRY</span>';
    } else if (e.event_type === "FUNDING_PAYOUT") {
      typeBadge = '<span class="px-2 py-0.5 rounded text-[10px] font-bold bg-amber-500/20 text-amber-300 border border-amber-500/30 font-mono">FUNDING</span>';
    } else if (e.event_type === "TRADE_CLOSE") {
      typeBadge = '<span class="px-2 py-0.5 rounded text-[10px] font-bold bg-emerald-500/20 text-emerald-400 border border-emerald-500/30 font-mono">EXIT</span>';
    } else {
      typeBadge = `<span class="px-2 py-0.5 rounded text-[10px] font-bold bg-slate-800 text-slate-300 font-mono">${escapeHtml(e.event_type)}</span>`;
    }

    const modeBadge = (e.mode === "LIVE")
      ? '<span class="ml-1 px-1.5 py-0.2 rounded text-[9px] font-bold bg-red-500/20 text-red-400 border border-red-500/40">LIVE</span>'
      : '<span class="ml-1 px-1.5 py-0.2 rounded text-[9px] font-bold bg-blue-500/20 text-blue-400 border border-blue-500/40">PAPER</span>';

    const legD = e.leg_delta || {};
    const legC = e.leg_cdcx || {};

    const deltaInfo = legD.symbol ? `
      <div>
        <span class="font-bold text-cyan-400">${escapeHtml(legD.side || '')}</span>
        <span class="text-white ml-1">${escapeHtml(legD.symbol)}</span>
        <div class="text-[10px] text-slate-500">$${formatPrice(legD.entry_price || 0)}</div>
      </div>
    ` : '<span class="text-slate-500">-</span>';

    const cdcxInfo = legC.symbol ? `
      <div>
        <span class="font-bold text-purple-400">${escapeHtml(legC.side || '')}</span>
        <span class="text-white ml-1">${escapeHtml(legC.symbol)}</span>
        <div class="text-[10px] text-slate-500">$${formatPrice(legC.entry_price || 0)}</div>
      </div>
    ` : '<span class="text-slate-500">-</span>';

    const spreadText = e.spread_8h_pct ? `${e.spread_8h_pct.toFixed(2)}%` : '-';
    const feesText = (e.fees_paid_inr || e.total_fees_paid_inr) ? `₹${(e.fees_paid_inr || e.total_fees_paid_inr).toFixed(2)}` : '-';

    let pnlText = '-';
    if (e.event_type === "TRADE_CLOSE") {
      const net = e.net_realized_pnl_inr || 0;
      const ret = e.return_pct || 0;
      pnlText = `
        <span class="font-bold ${net >= 0 ? 'text-emerald-400' : 'text-red-400'}">
          ${net >= 0 ? '+' : ''}₹${net.toLocaleString(undefined, { minimumFractionDigits: 2 })}
        </span>
        <div class="text-[10px] ${ret >= 0 ? 'text-emerald-500' : 'text-red-500'}">(${ret >= 0 ? '+' : ''}${ret.toFixed(2)}%)</div>
      `;
    } else if (e.event_type === "FUNDING_PAYOUT") {
      pnlText = `<span class="font-bold text-emerald-400">+₹${(e.funding_earned_inr || 0).toLocaleString(undefined, { minimumFractionDigits: 2 })}</span>`;
    }

    return `
      <tr class="hover:bg-slate-900/50 transition">
        <td class="py-2.5 px-4 font-mono text-[11px] text-slate-400 whitespace-nowrap">
          <div>${escapeHtml(e.timestamp_ist || e.date)}</div>
          <div class="text-[9px] text-slate-600">${escapeHtml(e.event_id)}</div>
        </td>
        <td class="py-2.5 px-3 whitespace-nowrap">${typeBadge}</td>
        <td class="py-2.5 px-3 whitespace-nowrap">
          <strong class="text-white">${escapeHtml(e.asset)}</strong>
          ${modeBadge}
        </td>
        <td class="py-2.5 px-4 font-mono text-xs whitespace-nowrap">${deltaInfo}</td>
        <td class="py-2.5 px-4 font-mono text-xs whitespace-nowrap">${cdcxInfo}</td>
        <td class="py-2.5 px-3 font-mono text-xs text-right whitespace-nowrap">
          ${e.capital_inr ? `₹${(e.capital_inr).toLocaleString()}` : '-'}
          ${e.leverage ? `<span class="text-purple-400 text-[10px] block">${escapeHtml(e.leverage)}x Lev</span>` : ''}
        </td>
        <td class="py-2.5 px-3 font-mono text-xs text-right text-cyan-400 font-semibold whitespace-nowrap">${spreadText}</td>
        <td class="py-2.5 px-3 font-mono text-xs text-right text-slate-400 whitespace-nowrap">${feesText}</td>
        <td class="py-2.5 px-4 font-mono text-xs text-right whitespace-nowrap">${pnlText}</td>
        <td class="py-2.5 px-3 text-center whitespace-nowrap">
          <button data-event-id="${escapeHtml(e.event_id)}" onclick="openTradeReceiptModal(this.dataset.eventId)" class="px-2 py-1 rounded bg-slate-800 hover:bg-slate-700 text-slate-300 hover:text-white text-[11px] transition" title="View Trade Execution Receipt">
            <i class="fa-regular fa-file-lines mr-1"></i> Receipt
          </button>
        </td>
      </tr>
    `;
  }).join("");
}

function filterLedgerTable() {
  renderLedgerTable();
}

async function downloadLedgerCsv() {
  try {
    const res = await apiFetch("/api/ledger/export");
    if (!res.ok) {
      let msg = `CSV export failed (HTTP ${res.status}).`;
      try {
        const body = await res.json();
        msg = formatApiError(body, res.status);
      } catch (_) {}
      alert(msg);
      return;
    }
    const disposition = res.headers.get("Content-Disposition") || "";
    const match = disposition.match(/filename="?([^";]+)"?/i);
    const filename = (match && match[1]) ? match[1] : "Pushkar_Arbitrage_Trade_Ledger.csv";
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(url);
  } catch (e) {
    alert(`CSV export failed: ${e.message || e}`);
  }
}

function openTradeReceiptModal(eventId) {
  const ev = ledgerEvents.find(e => e.event_id === eventId);
  if (!ev) return;

  const modal = document.getElementById("tradeReceiptModal");
  const posIdEl = document.getElementById("receiptPositionId");
  const content = document.getElementById("receiptContent");
  if (!modal || !content) return;

  if (posIdEl) posIdEl.innerText = `Position Ref: ${ev.position_id || 'N/A'} | Event ID: ${ev.event_id}`;

  const legD = ev.leg_delta || {};
  const legC = ev.leg_cdcx || {};
  const isLive = (ev.mode === "LIVE");

  content.innerHTML = `
    <!-- Top Summary Banner -->
    <div class="bg-black/40 border border-slate-800 p-3.5 rounded-xl flex items-center justify-between">
      <div>
        <span class="text-[10px] text-slate-400 uppercase font-sans">Arbitrage Asset Pair</span>
        <div class="text-base font-bold text-white flex items-center">
          ${escapeHtml(ev.asset)} Hedged Arbitrage
          <span class="ml-2 px-2 py-0.5 rounded text-[10px] font-bold ${isLive ? 'bg-red-500/20 text-red-400 border border-red-500/40' : 'bg-blue-500/20 text-blue-400 border border-blue-500/40'}">
            ${escapeHtml(ev.mode)}
          </span>
        </div>
      </div>
      <div class="text-right">
        <span class="text-[10px] text-slate-400 uppercase font-sans">Event Date & Time (IST)</span>
        <div class="text-xs font-bold text-emerald-400">${escapeHtml(ev.timestamp_ist || ev.date)}</div>
      </div>
    </div>

    <!-- Execution Details Grid -->
    <div class="grid grid-cols-1 sm:grid-cols-2 gap-3 text-xs">
      <!-- Leg 1: Delta India -->
      <div class="bg-slate-900/70 border border-cyan-900/50 p-3 rounded-xl space-y-1.5">
        <div class="flex items-center justify-between text-cyan-400 font-bold border-b border-slate-800 pb-1">
          <span>LEG 1: DELTA EXCHANGE INDIA</span>
          <span class="px-1.5 py-0.2 rounded text-[10px] ${legD.side === 'LONG' ? 'bg-emerald-500/20 text-emerald-400' : 'bg-red-500/20 text-red-400'}">${escapeHtml(legD.side || 'LONG')}</span>
        </div>
        <div class="flex justify-between text-slate-300">
          <span>Symbol:</span> <span class="font-bold text-white">${escapeHtml(legD.symbol || '-')}</span>
        </div>
        <div class="flex justify-between text-slate-300">
          <span>Entry Price:</span> <span>$${formatPrice(legD.entry_price || 0)}</span>
        </div>
        <div class="flex justify-between text-slate-300">
          <span>Margin Allocated:</span> <span>₹${(legD.margin_inr || (ev.capital_inr ? ev.capital_inr / 2 : 0)).toLocaleString()}</span>
        </div>
        <div class="flex justify-between text-slate-400 text-[10px]">
          <span>Order ID:</span> <span class="text-slate-500 font-mono">${escapeHtml(legD.order_id || 'SIM-DEL-' + ev.position_id)}</span>
        </div>
      </div>

      <!-- Leg 2: CoinDCX -->
      <div class="bg-slate-900/70 border border-purple-900/50 p-3 rounded-xl space-y-1.5">
        <div class="flex items-center justify-between text-purple-400 font-bold border-b border-slate-800 pb-1">
          <span>LEG 2: COINDCX FUTURES</span>
          <span class="px-1.5 py-0.2 rounded text-[10px] ${legC.side === 'LONG' ? 'bg-emerald-500/20 text-emerald-400' : 'bg-red-500/20 text-red-400'}">${escapeHtml(legC.side || 'SHORT')}</span>
        </div>
        <div class="flex justify-between text-slate-300">
          <span>Symbol:</span> <span class="font-bold text-white">${escapeHtml(legC.symbol || '-')}</span>
        </div>
        <div class="flex justify-between text-slate-300">
          <span>Entry Price:</span> <span>$${formatPrice(legC.entry_price || 0)}</span>
        </div>
        <div class="flex justify-between text-slate-300">
          <span>Margin Allocated:</span> <span>₹${(legC.margin_inr || (ev.capital_inr ? ev.capital_inr / 2 : 0)).toLocaleString()}</span>
        </div>
        <div class="flex justify-between text-slate-400 text-[10px]">
          <span>Order ID:</span> <span class="text-slate-500 font-mono">${escapeHtml(legC.order_id || 'SIM-CDCX-' + ev.position_id)}</span>
        </div>
      </div>
    </div>

    <!-- PnL & Fee Settlement Box -->
    <div class="bg-black/50 border border-slate-800 p-3.5 rounded-xl space-y-2 text-xs">
      <div class="flex justify-between text-slate-300 pb-1 border-b border-slate-800">
        <span>Capital Deployed & Leverage:</span>
        <span class="font-bold text-white">₹${(ev.capital_inr || 0).toLocaleString()} (${escapeHtml(ev.leverage || 2)}x Leverage)</span>
      </div>
      <div class="flex justify-between text-slate-300">
        <span>8-Hour Funding Rate Spread:</span>
        <span class="text-cyan-400 font-bold">${ev.spread_8h_pct ? ev.spread_8h_pct.toFixed(4) : 0}%</span>
      </div>
      <div class="flex justify-between text-slate-300">
        <span>Gross Funding Collected:</span>
        <span class="text-emerald-400 font-bold">+₹${(ev.funding_collected_inr || ev.funding_earned_inr || 0).toLocaleString(undefined, { minimumFractionDigits: 2 })}</span>
      </div>
      <div class="flex justify-between text-slate-400">
        <span>Maker Fees Paid (Roundtrip 0.08%):</span>
        <span class="text-slate-300">-₹${(ev.total_fees_paid_inr || ev.fees_paid_inr || 0).toFixed(2)}</span>
      </div>
      <div class="flex justify-between text-slate-300 pt-1.5 border-t border-slate-800 text-sm">
        <span class="font-bold text-white">Net Realized PnL:</span>
        <span class="font-bold ${(ev.net_realized_pnl_inr || ev.funding_earned_inr || 0) >= 0 ? 'text-emerald-400' : 'text-red-400'}">
          ₹${(ev.net_realized_pnl_inr || ev.funding_earned_inr || 0).toLocaleString(undefined, { minimumFractionDigits: 2 })}
          ${ev.return_pct ? `(${ev.return_pct >= 0 ? '+' : ''}${ev.return_pct.toFixed(2)}%)` : ''}
        </span>
      </div>
    </div>

    <!-- Audit Note -->
    <div class="text-[11px] text-slate-400 bg-slate-900/40 p-2.5 rounded-lg border border-slate-800/80">
      <i class="fa-solid fa-circle-info text-blue-400 mr-1"></i>
      ${escapeHtml(ev.notes || 'Delta-neutral funding arbitrage transaction verified.')}
    </div>
  `;

  modal.classList.remove("hidden");
}

function closeTradeReceiptModal() {
  const modal = document.getElementById("tradeReceiptModal");
  if (modal) modal.classList.add("hidden");
}
