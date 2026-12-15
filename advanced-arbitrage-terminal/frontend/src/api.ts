/** API client for the AAT backend only. No exchange secrets are handled here. */
const TOKEN_KEY = "aat_admin_token";

export const getToken = () => localStorage.getItem(TOKEN_KEY) ?? "";
export const setToken = (t: string) =>
  t ? localStorage.setItem(TOKEN_KEY, t) : localStorage.removeItem(TOKEN_KEY);

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  const headers: Record<string, string> = { "Content-Type": "application/json", ...(init?.headers as any) };
  const token = getToken();
  if (token) headers["X-AAT-Token"] = token;
  const res = await fetch(path, { ...init, headers });
  if (!res.ok) {
    const body = await res.text().catch(() => "");
    throw new Error(`${res.status} ${body.slice(0, 300)}`);
  }
  return res.json() as Promise<T>;
}

export const fetchOpportunities = (symbols = "BTCUSDT,ETHUSDT", notional = 10000, settlements = 1) =>
  call<any>(`/api/opportunities?symbols=${encodeURIComponent(symbols)}&notional_usd=${notional}&settlements=${settlements}`);

export const fetchPaperPortfolio = () => call<any>("/api/paper/portfolio");
export const fetchSystemHealth = () => call<any>("/api/system/health");

export const placePaperPair = (payload: { client_order_id: string; symbol: string; notional_usd: number }) =>
  call<any>("/api/paper/orders/pair", { method: "POST", body: JSON.stringify(payload) });

export const setKillSwitch = (enabled: boolean) =>
  call<any>("/api/risk/kill-switch", { method: "POST", body: JSON.stringify({ enabled }) });

export const explainSymbol = (symbol: string) =>
  call<any>("/api/analysis/explain", { method: "POST", body: JSON.stringify({ symbol }) });

export const runBacktest = (payload: any) =>
  call<any>("/api/backtest/runs", { method: "POST", body: JSON.stringify(payload) });
