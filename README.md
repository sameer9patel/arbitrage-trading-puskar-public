# Pushkar Arbitrage Trading Suite (Delta-Neutral Funding Rate Hedger)

Automated Crypto Funding Rate Arbitrage trading platform based on the strategy demonstrated by **Pushkar Raj Thakur** using **Delta Exchange India** and **CoinDCX Futures**.

---

## 🌟 How the Strategy Works

Perpetual Futures do not have an expiry date. To keep the perpetual contract price aligned with the spot index price, exchanges use **Funding Rates** that settle periodically (every 8 hours on Delta Exchange India at **05:30 AM**, **01:30 PM**, and **09:30 PM IST**):

1. **Negative Funding Rate (e.g. -0.7% on Delta):**
   - Shorts pay Longs.
   - If you **BUY (LONG)** on Delta Exchange, you **receive +0.7%** funding directly credited to your account every 8 hours.
2. **Delta-Neutral Hedging:**
   - To eliminate price crash/volatility risk, you simultaneously **SELL (SHORT)** the same coin on another exchange (e.g., **CoinDCX Futures**) where the funding rate is ~0% or standard.
   - If the coin drops 30%, the loss on Delta is offset by the 30% gain on CoinDCX.
   - If the coin pumps 30%, the loss on CoinDCX is offset by the 30% gain on Delta.
   - **Net Market Exposure: Zero.**
   - **Net Profit:** You pocket the **funding rate spread** every 8 hours!
3. **Low Leverage (1x to 2x):**
   - Keeps liquidation risk practically zero while doubling the funding yield (e.g. 0.7% × 2x = 1.4% per 8 hours = 4.2% daily = 126% monthly return).
4. **Maker Fee Orders:**
   - Always place Limit orders (Best Bid / Ask) to pay the Maker fee of ~0.02% instead of Taker fees.

---

## 🚀 Quick Start (1-Click Run on Windows)

Simply double-click the included batch script:

```
run.bat
```

*(Or right-click `run.ps1` -> Run with PowerShell)*

This script automatically:
1. Creates the Python virtual environment (`.venv`).
2. Installs required dependencies (`fastapi`, `uvicorn`, `requests`, `pydantic`, `python-dotenv`).
3. Starts the local server at `http://localhost:8888`.
4. Opens your default web browser directly to the interactive dashboard!

---

## ☁️ Publish securely with Cloudflare Tunnel

This project is a persistent FastAPI application with background workers and JSON files in `data/`. Cloudflare Pages/Workers do not run this project as-is. Use Cloudflare Tunnel to publish an always-on Windows PC or VPS that runs the app. The computer must remain powered on and connected for the dashboard to be available.

> **Security:** The dashboard has no application-level login. Its API can change broker credentials and trading settings, including live mode. Do not publish it without a Cloudflare Access application that allows only your own identity. Keep live trading disabled unless you intentionally need it.

1. In the [Cloudflare dashboard](https://dash.cloudflare.com/), make sure your domain is active on Cloudflare. In **Zero Trust → Access controls → Applications**, create a **Self-hosted** application for each private hostname you plan to use (for example, `trade.akparbitragepusk.trade` or `crypto.akparbitragepusk.trade`). Add an **Allow** policy restricted to your email or identity provider; Access denies other users by default.
2. In **Networking → Tunnels**, create a tunnel. Install `cloudflared` on the computer that will run this app, using the install command shown by Cloudflare for Windows, and connect the tunnel.
3. Before starting the server for the first time, set `data/bot_config.json`'s `enabled` value to `false` if you do not want the paper bot to start automatically. Keep the trading mode set to **PAPER**.
4. Open PowerShell in the project folder and start the app bound to localhost:

   ```powershell
   $env:HOST = "127.0.0.1"
   .\run.ps1
   ```

   The app listens on `http://127.0.0.1:8888` by default. Keep this terminal running.
5. In the tunnel's **Routes** tab, add a **Published application** route for each hostname and use its local service URL. This setup uses `trade.akparbitragepusk.trade` → `http://localhost:8888` and `crypto.akparbitragepusk.trade` → `http://localhost:5175`. Keep the crypto project running on port 5175 on the same host as `cloudflared`; Tunnel forwards traffic to it, but does not upload or deploy the project. The setup script creates the local routes in `cloudflared/config.yml`. Add Cloudflare Access for any hostname that should be private.
6. Visit the hostname in a private browser window. Confirm Cloudflare Access requires your login before the dashboard appears, then verify the app status shows **PAPER**.

For a locally managed tunnel, the setup script writes `cloudflared/config.yml` with your tunnel ID, credential path, and hostnames. This machine-specific file is excluded from Git. After running the setup script, start the tunnel with:

```powershell
cloudflared tunnel --config "$PWD\cloudflared\config.yml" run arbitrage-trading
```

To create the tunnel and DNS route automatically, complete Cloudflare sign-in in the browser when prompted, then run:

```powershell
.\setup-cloudflare-tunnel.ps1
```

`HOST` can be set to `127.0.0.1` as above; its default remains `0.0.0.0` for existing local-network use. The project keeps portfolio and log data in `data/` on the origin computer, so back up that directory and do not move the deployment to an ephemeral filesystem.

Cloudflare Tunnel exposes the app running on your computer; it does not deploy the Python process onto Cloudflare's own servers. See Cloudflare's guides for [creating a tunnel](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/get-started/create-remote-tunnel/) and [protecting a self-hosted application with Access](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/self-hosted-public-app/).

---

## 🖥️ Platform Features

- **Live Arbitrage Scanner:** Scans 200+ matched perpetual pairs across Delta Exchange India and CoinDCX in real-time.
- **Funding Countdown Clock:** Real-time countdown to the next 8-hour funding settlement (05:30, 13:30, 21:30 IST) with a sweet-spot indicator (15-30 mins before snapshot).
- **Paper Trading Portfolio (Simulation Mode):** Start with ₹2,00,000 virtual balance to test hedged strategies with zero risk.
- **One-Click 8h Cycle Simulator:** Test and verify the funding reward accrual immediately with the click of a button.
- **Pushkar Profit Calculator:** Interactive simulator calculating 8h, daily, and monthly returns based on capital, leverage, and spread %.
- **Dual-Leg Hedged Position Tracker:** Shows Leg 1 (Delta), Leg 2 (CoinDCX), delta-neutral price drift, funding collected, and net PnL.
- **Broker Account Balances:** View available and total wallet balances by currency for Delta Exchange India and CoinDCX in the Broker Connections modal. Requires valid API credentials with account-read access.
- **Live Trading API Ready:** Easily plug in Delta Exchange and CoinDCX API keys in the Settings modal or `.env` file to switch from Simulation to Live execution.

---

## 📁 Project Structure

```
d:\AI AGENTS\ARBITRAGE TRADING-PUSKAR\
├── backend/
│   ├── delta_client.py       # Live client for Delta Exchange India
│   ├── coindcx_client.py     # Live client for CoinDCX Futures
│   ├── scanner.py            # Arbitrage detection, fee & yield calculator
│   ├── portfolio.py          # Paper trading & position manager (INR/USDT)
│   ├── executor.py           # Trade execution engine (Simulation & Live API)
│   └── scheduler.py          # Background funding cycle monitor & auto-settler
├── frontend/
│   ├── index.html            # Modern Tailwind CSS Dark Theme Dashboard UI
│   ├── app.js                # REST polling state & interactive logic
│   └── style.css             # Glassmorphism & pulse animations
├── server.py                 # FastAPI application & REST endpoints
├── run.bat                   # 1-click Windows launcher
├── run.ps1                   # 1-click PowerShell launcher
├── requirements.txt          # Python dependencies
├── .env.example              # Configuration template
└── README.md                 # Documentation
```

---

## ⚙️ Configuration (.env)

If you wish to configure live trading, update `.env` or use the dashboard Settings menu:

```env
LIVE_TRADING_ENABLED=false
DELTA_API_KEY=your_delta_key
DELTA_API_SECRET=your_delta_secret
COINDCX_API_KEY=your_coindcx_key
COINDCX_API_SECRET=your_coindcx_secret
PORT=8888
HOST=127.0.0.1
```
