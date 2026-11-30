# BTCPERP.OS — 5-Minute 24/7 Cloud + Google Sheets Setup

## 1. Connect Google Sheets in 2 Minutes (Zero GCP, Free Forever)

1. Create a new Google Sheet (e.g., `BTCPERP.OS Paper Log`).
2. Click **Extensions → Apps Script**.
3. Delete the placeholder code and paste the entire contents of `scripts/google_apps_script.gs`.
4. Change `SECRET_TOKEN` on line 15 to any random password (e.g. `my-secret-4h-key`).
5. Click **Deploy → New deployment → Select type: Web app**:
   - **Execute as**: `Me`
   - **Who has access**: `Anyone`
6. Click **Deploy**, authorize it once, and copy the **Web app URL** (`https://script.google.com/macros/s/.../exec`).
7. Copy `.env.example` → `.env` and paste:
   ```env
   GOOGLE_SHEETS_WEBHOOK_URL=https://script.google.com/macros/s/.../exec
   GOOGLE_SHEETS_WEBHOOK_SECRET=my-secret-4h-key
   ```
8. Verify live from your laptop right now:
   ```powershell
   cd c:\Users\Admin\AIOS\ATV\btc-perp-aios
   python -m engine.reporting.sheets_reporter --test
   ```
   A `Daily_Summary` tab with a test row will appear in your Google Sheet immediately!

---

## 2. Run 24/7 on a \$5/mo VPS (Laptop Turned Off)

1. Spin up a tiny **Ubuntu 24.04** VM (1 vCPU / 1–2 GB RAM) in **Singapore, Tokyo, or Germany/Finland** (avoid US regions so Binance `fapi.binance.com` doesn't return `HTTP 451`).
   - Good options: **Vultr (Singapore/Tokyo)**, **DigitalOcean (Singapore)**, **Hetzner (Falkenstein/Helsinki)**, or **Oracle Cloud Always-Free (Singapore/Tokyo, \$0/mo)**.
2. Copy `btc-perp-aios/` (including your `.env`) to the VPS via `git clone` or `scp`.
3. SSH into the VPS and run:
   ```bash
   chmod +x deploy/setup-vps.sh
   ./deploy/setup-vps.sh
   ```
4. Done!
   - `btcperp-engine` runs **5 minutes after every Binance `4H` candle close** (`00:05, 04:05, 08:05, 12:05, 16:05, 20:05 UTC`) and pushes every closed trade to Google Sheets.
   - `btcperp-web` serves your `BTCPERP.OS` Live Paper Desk at `http://<your-vps-ip>:3001`.
   - Check logs anytime: `docker logs -f btcperp-engine` or `tail -f data/cron.log`.
