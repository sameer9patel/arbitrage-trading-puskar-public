import { useCallback, useEffect, useState } from "react";
import {
  explainSymbol, fetchOpportunities, fetchPaperPortfolio, fetchSystemHealth,
  getToken, placePaperPair, runBacktest, setKillSwitch, setToken,
} from "./api";

const NAV = [
  "Dashboard", "Market Overview", "Live Arbitrage Scanner", "Spot-Futures Arbitrage",
  "Funding Arbitrage", "Combined Arbitrage", "Trading Terminal", "Order Management System",
  "Portfolio", "Positions", "Strategy Builder", "Backtesting", "Paper Trading",
  "Risk Management", "Analytics", "AI Trading Assistant", "Notifications",
  "Exchange Management", "API Management", "System Health", "Settings",
] as const;

type View = (typeof NAV)[number];

const fmt = (n: number | undefined, d = 2) =>
  typeof n === "number" && Number.isFinite(n) ? n.toFixed(d) : "—";
const pnlClass = (n: number | undefined) => (n ?? 0) >= 0 ? "text-up" : "text-down";

function Panel({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <section className="rounded border border-terminal-border bg-terminal-panel p-4">
      <h2 className="mb-3 text-sm font-semibold uppercase tracking-wide text-terminal-muted">{title}</h2>
      {children}
    </section>
  );
}

function Stat({ label, value, className = "" }: { label: string; value: string; className?: string }) {
  return (
    <div className="rounded border border-terminal-border bg-terminal-bg p-3">
      <div className="text-[11px] uppercase text-terminal-muted">{label}</div>
      <div className={`mt-1 text-lg font-semibold ${className}`}>{value}</div>
    </div>
  );
}

export default function App() {
  const [view, setView] = useState<View>("Dashboard");
  const [collapsed, setCollapsed] = useState(false);
  const [opps, setOpps] = useState<any[]>([]);
  const [error, setError] = useState("");
  const [portfolio, setPortfolio] = useState<any>(null);
  const [health, setHealth] = useState<any>(null);
  const [symbol, setSymbol] = useState("BTCUSDT");
  const [notional, setNotional] = useState(10000);
  const [explanation, setExplanation] = useState("");
  const [backtest, setBacktest] = useState<any>(null);
  const [token, setTokenState] = useState(getToken());
  const [strategy, setStrategy] = useState(() => {
    try { return JSON.parse(localStorage.getItem("aat_strategy") ?? "{}"); } catch { return {}; }
  });

  const refresh = useCallback(async () => {
    setError("");
    try {
      const [o, p, h] = await Promise.all([
        fetchOpportunities("BTCUSDT,ETHUSDT,SOLUSDT", notional),
        fetchPaperPortfolio(), fetchSystemHealth(),
      ]);
      setOpps(o.opportunities ?? []); setPortfolio(p); setHealth(h);
    } catch (e: any) {
      setError(`Backend unreachable (${e.message}). Start the AAT backend on :18101 — no data is faked.`);
    }
  }, [notional]);

  useEffect(() => { refresh(); const id = setInterval(refresh, 20_000); return () => clearInterval(id); }, [refresh]);

  const good = opps.filter((o) => !o.error);
  const best = good[0];

  const scannerTable = (rows: any[]) => (
    <div className="overflow-x-auto">
      <table className="w-full text-left text-[13px]">
        <thead className="text-terminal-muted">
          <tr>{["Symbol", "Scenario", "Net USD", "Net bps", "Break-even bps", "Funding", "Exec qty", "Score"].map((h) => <th key={h} className="py-1 pr-3 font-medium">{h}</th>)}</tr>
        </thead>
        <tbody>
          {rows.length === 0 && <tr><td colSpan={8} className="py-3 text-terminal-muted">No executable opportunities returned by the backend.</td></tr>}
          {rows.map((o, i) => o.error ? (
            <tr key={i} className="border-t border-terminal-border"><td className="py-1 pr-3">{o.symbol}</td><td colSpan={7} className="py-1 text-warn">{o.error}</td></tr>
          ) : (
            <tr key={i} className="border-t border-terminal-border">
              <td className="py-1 pr-3">{o.symbol}</td><td className="py-1 pr-3">{o.scenario}</td>
              <td className={`py-1 pr-3 ${pnlClass(o.net_expected_profit_usd)}`}>{fmt(o.net_expected_profit_usd)}</td>
              <td className="py-1 pr-3">{fmt(o.net_bps, 1)}</td><td className="py-1 pr-3">{fmt(o.break_even_spread_bps, 1)}</td>
              <td className="py-1 pr-3">{(o.funding_rate * 100).toFixed(4)}%</td>
              <td className="py-1 pr-3">{fmt(o.executable_qty, 4)}</td><td className="py-1 pr-3">{fmt(o.score, 0)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );

  const body: Record<string, React.ReactNode> = {
    Dashboard: (<>
      <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
        <Stat label="Paper balance" value={`$${fmt(portfolio?.balance_usd)}`} />
        <Stat label="Realized PnL" value={`$${fmt(portfolio?.realized_pnl_usd)}`} className={pnlClass(portfolio?.realized_pnl_usd)} />
        <Stat label="Funding received" value={`$${fmt(portfolio?.funding_received_usd)}`} className="text-up" />
        <Stat label="Fees paid" value={`$${fmt(portfolio?.fees_paid_usd)}`} className="text-down" />
      </div>
      <Panel title="Top ranked opportunity (PAPER analysis only)">{best ? scannerTable([best]) : <p className="text-terminal-muted">No data — see Scanner. Nothing is simulated here.</p>}</Panel>
    </>),
    "Market Overview": <Panel title="Live public market data via AAT backend">{scannerTable(opps)}</Panel>,
    "Live Arbitrage Scanner": <Panel title="Live Arbitrage Scanner — depth-based, cost-adjusted">{scannerTable(opps)}</Panel>,
    "Spot-Futures Arbitrage": <Panel title="Scenario A: buy spot / sell perpetual (scenario B requires verified spot borrowing — currently off)">{scannerTable(good.filter((o) => o.scenario?.startsWith("A_")))}</Panel>,
    "Funding Arbitrage": <Panel title="Funding-ranked (predicted funding is never treated as guaranteed)">{scannerTable([...good].sort((a, b) => Math.abs(b.funding_rate) - Math.abs(a.funding_rate)))}</Panel>,
    "Combined Arbitrage": <Panel title="Combined: spread + funding − fees − slippage − borrow − financing">{scannerTable(good)}</Panel>,
    "Trading Terminal": (
      <Panel title="Paper Trading Terminal (live execution disabled)">
        <div className="flex flex-wrap gap-2">
          <input className="rounded bg-terminal-bg px-2 py-1 text-terminal-text" value={symbol} onChange={(e) => setSymbol(e.target.value.toUpperCase())} />
          <input type="number" className="rounded bg-terminal-bg px-2 py-1 text-terminal-text" value={notional} onChange={(e) => setNotional(Number(e.target.value))} />
          <button className="rounded bg-sky-700 px-3 py-1" onClick={async () => {
            try { const r = await placePaperPair({ client_order_id: `ui-${Date.now()}`, symbol, notional_usd: notional }); setExplanation(JSON.stringify(r, null, 2)); refresh(); }
            catch (e: any) { setExplanation(e.message); }
          }}>Execute PAPER pair</button>
        </div>
        {explanation && <pre className="mt-3 max-h-72 overflow-auto whitespace-pre-wrap text-xs">{explanation}</pre>}
      </Panel>),
    "Order Management System": <Panel title="OMS — paper fills & reconciliation"><pre className="text-xs">{JSON.stringify(portfolio?.reconciliation ?? {}, null, 2)}</pre></Panel>,
    Portfolio: <Panel title="Paper portfolio (isolated from live and from the Pushkar engine)"><pre className="max-h-96 overflow-auto text-xs">{JSON.stringify(portfolio, null, 2)}</pre></Panel>,
    Positions: <Panel title="Open paper positions"><pre className="text-xs">{JSON.stringify(portfolio?.positions ?? [], null, 2)}</pre></Panel>,
    "Strategy Builder": (
      <Panel title="Strategy Builder — saved locally, applied to scanner/backtest parameters">
        <div className="grid grid-cols-2 gap-2 md:grid-cols-4">
          {["entry_spread_bps", "exit_spread_bps", "min_expected_profit_usd", "stop_loss_bps"].map((k) => (
            <label key={k} className="text-xs text-terminal-muted">{k}
              <input type="number" className="mt-1 w-full rounded bg-terminal-bg px-2 py-1 text-terminal-text" value={strategy[k] ?? ""}
                onChange={(e) => setStrategy((s: any) => ({ ...s, [k]: Number(e.target.value) }))} /></label>
          ))}
        </div>
        <button className="mt-3 rounded bg-sky-700 px-3 py-1" onClick={() => localStorage.setItem("aat_strategy", JSON.stringify(strategy))}>Save locally</button>
      </Panel>),
    Backtesting: (
      <Panel title="Backtesting — historical simulation, never live performance">
        <button className="rounded bg-sky-700 px-3 py-1" onClick={async () => {
          const bars = Array.from({ length: 30 }, (_, i) => ({
            ts_ms: i * 3_600_000, spot_price: 100, perp_price: i === 0 ? 101 : 100 + Math.max(0, 1 - i * 0.1),
            funding_rate: i === 1 ? 0.001 : 0, price_kind: "mid",
          }));
          setBacktest(await runBacktest({ bars, entry_spread_bps: strategy.entry_spread_bps ?? 15, exit_spread_bps: strategy.exit_spread_bps ?? 10 }));
        }}>Run sample-series backtest</button>
        <p className="mt-1 text-xs text-terminal-muted">Sample series is labelled <b>mid</b> prices. Supply real bid/ask + funding history for a production run.</p>
        {backtest && <pre className="mt-3 text-xs">{JSON.stringify(backtest, null, 2)}</pre>}
      </Panel>),
    "Paper Trading": <Panel title="Paper Trading environment"><p className="text-sm text-terminal-muted">Virtual balance, depth-walked fills, fees, slippage buffer, partial fills and simulated funding settlements. Use the Trading Terminal.</p><pre className="mt-2 text-xs">{JSON.stringify({ balance: portfolio?.balance_usd, realized: portfolio?.realized_pnl_usd }, null, 2)}</pre></Panel>,
    "Risk Management": (
      <Panel title="Risk Management">
        <pre className="text-xs">{JSON.stringify({ limits: health?.limits, kill_switch: health?.kill_switch, circuit_breaker: health?.circuit_breaker_tripped, pnl_today: health?.realized_pnl_today_usd }, null, 2)}</pre>
        <div className="mt-3 flex gap-2">
          <button className="rounded bg-red-700 px-3 py-1" onClick={async () => { await setKillSwitch(true); refresh(); }}>Trip kill switch</button>
          <button className="rounded bg-terminal-border px-3 py-1" onClick={async () => { await setKillSwitch(false); refresh(); }}>Reset (operator)</button>
        </div>
      </Panel>),
    Analytics: <Panel title="Analytics (from paper ledger)"><Stat label="Net paper PnL incl. funding" value={`$${fmt((portfolio?.realized_pnl_usd ?? 0) + (portfolio?.funding_received_usd ?? 0))}`} /></Panel>,
    "AI Trading Assistant": (
      <Panel title="AI Trading Assistant — explainable analysis only; cannot authorise trades">
        <button className="rounded bg-sky-700 px-3 py-1" onClick={async () => {
          const r = await explainSymbol(symbol); setExplanation(`${r.verdict}: ${r.explanation}`); refresh();
        }}>Explain {symbol}</button>
        {explanation && <p className="mt-3 whitespace-pre-wrap text-sm">{explanation}</p>}
      </Panel>),
    Notifications: <Panel title="Notifications"><p className="text-sm text-terminal-muted">Deployments alerts belong in the VPS log pipeline (see README). No fake notifications are shown.</p></Panel>,
    "Exchange Management": <Panel title="Exchange Management"><p className="text-sm">Adapters: <b>Binance</b> (public spot + perp depth/funding), <b>Bybit</b> (public top-of-book/funding). CoinDCX/Delta declared-only. Spot borrowing: <b>not verified anywhere → Scenario B off</b>.</p></Panel>,
    "API Management": <Panel title="API Management"><p className="text-sm text-terminal-muted">This build uses no exchange API keys. Live order placement is disabled. Keys, if ever added, stay server-side only.</p></Panel>,
    "System Health": <Panel title="System Health"><pre className="text-xs">{JSON.stringify(health ?? "unavailable", null, 2)}</pre></Panel>,
    Settings: (
      <Panel title="Settings">
        <label className="text-xs text-terminal-muted">AAT admin token (for mutating actions; stored only in this browser)
          <input className="mt-1 w-full rounded bg-terminal-bg px-2 py-1 text-terminal-text" value={token}
            onChange={(e) => { setTokenState(e.target.value); setToken(e.target.value); }} /></label>
        <p className="mt-2 text-xs text-terminal-muted">Mode: PAPER (hard-coded in this build). Refresh interval 20s.</p>
      </Panel>),
  };

  return (
    <div className="flex min-h-screen text-[14px]">
      <aside className={`${collapsed ? "w-14" : "w-60"} shrink-0 border-r border-terminal-border bg-terminal-panel p-2`}>
        <div className="mb-1 flex items-center justify-between px-1">
          {!collapsed && <div><div className="font-bold">Advanced Arbitrage</div><div className="text-[11px] text-warn">PAPER • LIVE DISABLED</div></div>}
          <button className="rounded bg-terminal-border px-2" onClick={() => setCollapsed(!collapsed)} aria-label="Toggle sidebar">☰</button>
        </div>
        {NAV.map((n) => (
          <button key={n} onClick={() => setView(n)} title={collapsed ? n : undefined}
            className={`block w-full truncate rounded px-2 py-1 text-left ${view === n ? "bg-sky-800" : "hover:bg-terminal-bg"}`}>
            {collapsed ? n[0] : n}
          </button>
        ))}
      </aside>
      <main className="min-w-0 flex-1 space-y-3 p-4">
        <header className="flex flex-wrap items-center justify-between gap-2">
          <h1 className="text-lg font-semibold">{view}</h1>
          <span className="text-xs text-terminal-muted">advanced-arbitrage.akpterminal.tech (not yet deployed) • backend :18101</span>
        </header>
        {error && <div className="rounded border border-warn p-3 text-warn">{error}</div>}
        {body[view]}
      </main>
    </div>
  );
}
