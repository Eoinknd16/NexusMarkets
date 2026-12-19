# NexusMarkets

A small server for the **Markets** section of ClashPoint Nexus. It watches who's been buying what and keeps your own trade journal:

| Signal | Where it comes from | How fresh |
| --- | --- | --- |
| **Congress** (Pelosi & co.) | [Bargo Congress Trades API](https://www.bargo.ai/free-apis/congress), built from official House/Senate STOCK Act filings | Members get up to 45 days to disclose |
| **Company insiders** buying their own shares | SEC EDGAR Form 4, straight from sec.gov | Filed within 2 business days |
| **Big funds** (Buffett, Burry, Ackman, Druckenmiller, Tepper, Dalio) | SEC EDGAR 13F, compared with the previous quarter | Up to 45 days after each quarter |
| **Trump** | OGE Form 278-T transaction reports | Batches, weeks to months later |
| Prices, headlines | Yahoo Finance (free), plus Finnhub if you add a key | Live-ish |
| On Trading 212? | T212's instrument list, read-only key | Daily |

Every item gets an **interest score** (0-100) built from plain facts: trade size, who traded, whether it's a buy, whether several groups bought the same stock, how late it was disclosed. The reasons are shown with it. It's a way to sort the pile, **not a prediction or advice**.

**Trade journal:** you log your own T212 trades from Nexus. The server matches buys and sells (first in, first out), tracks each position against the S&P 500 over the same days, and breaks your results down by which kind of signal prompted the trade. It also measures how every signal did 30 and 90 days after it was disclosed, whether you traded it or not, so you can see which sources are worth following.

**When to sell:** every 15 minutes, each stock you hold (paper and Trading 212) is checked against the plan for its kind of trade: stop and target, giving back profit after a good run, time limit, serious filings, trend, falling score and results dates. The result is Hold, Getting close, Take profit or Time to sell, with every reason listed, and Nexus notifies you when one changes. The rules are in `nexusmarkets/exits.py`. Insider selling only counts if `INSIDER_INCLUDE_SALES=true`. It never sells anything itself, and alerts can arrive late, so it doesn't replace a stop-loss order.

Orders are only placed on Trading 212 if you switch trading on (`TRADING_ENABLED`) and confirm each one on your phone.

---

## Quick install (one command)

From PowerShell on your PC:

```
ssh -t -i C:\Users\ekennedy\Documents\oracle\<your-key-file> ubuntu@130.162.188.190 "curl -fsSL https://raw.githubusercontent.com/Eoinknd16/NexusMarkets/main/scripts/install.sh | bash -s -- clashpointgames.com"
```

It installs the code, makes a `.env` with a random token (asking for your email for SEC), starts it in Docker on `127.0.0.1:8787`, and adds `https://clashpointgames.com/markets/` to the web server that already runs your site. No new port is needed. Config backups go in `~/NexusMarkets/backups`; if the web server rejects the change, the old config is put back. At the end it prints the address and token to enter in Nexus.

The manual steps below do the same with a public port instead.

## Set it up on the Oracle VPS (manual)

You already have Docker on the server. About 10 minutes.

### 1. Get the code onto the server

SSH in from your PC (PowerShell):

```
ssh -i C:\Users\ekennedy\Documents\oracle\<your-key-file> ubuntu@130.162.188.190
```

Then on the server:

```
git clone https://github.com/Eoinknd16/NexusMarkets.git
cd NexusMarkets
cp .env.example .env
```

### 2. Fill in `.env`

```
nano .env
```

- `API_TOKEN`: make one with `openssl rand -hex 24` and paste it in. Nexus needs this too.
- `SEC_USER_AGENT`: your name and email, e.g. `Eoin Kennedy you@example.com`. SEC blocks anonymous tools, so insiders and funds won't load without it.
- `BARGO_API_KEY` (recommended): free at <https://www.bargo.ai/free-apis/dash>. Without it you get 100 Congress trades a day; with it, 1,000.
- `T212_API_KEY` / `T212_API_SECRET` (optional): in the Trading 212 app, go to Settings > API (Beta) and generate a key with read access to instrument metadata, account data, portfolio and order history. It shows whether a stock is on T212 and your real portfolio.
- `TRADING_ENABLED` (default `false`): set to `true`, with a key that has order-execution permission, to buy and sell from the app. Each order is checked by the server (`/api/orders/preview`), reviewed on the phone, confirmed with fingerprint or PIN, and sent once (`/api/orders/confirm`; a review can't be sent twice and expires after 2 minutes). A buy with a stop-loss gets a sell-stop order once it fills, and filled orders are logged in the journal as real trades. `MAX_ORDER_VALUE` optionally caps each order. Set `T212_ENV=demo` to try it on T212's practice account first.

Save with Ctrl+O, Enter, Ctrl+X.

### 3. Start it

```
docker compose up -d --build
docker compose logs -f
```

You should see `congress: … rows` within a minute, then insiders, funds and Trump. Press Ctrl+C to stop watching the logs; the server keeps running.

### 4. Open the port

Oracle blocks ports in two places:

1. **Oracle Cloud console**: Networking > Virtual cloud networks > your VCN > Security Lists > Default > *Add Ingress Rule*: Source `0.0.0.0/0`, TCP, destination port `8787`.
2. **On the server:**
   ```
   sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 8787 -j ACCEPT
   sudo netfilter-persistent save
   ```

Check it from your phone's browser: `http://130.162.188.190:8787/api/health` should show `"ok": true`.

### 5. Connect Nexus

In Nexus, add the **Markets** block in edit mode, or open Markets from a tile. Tap the gear and enter:

- Server address: `http://130.162.188.190:8787`
- API token: the one from `.env`

Pick a notification level (70+ is a good start) and tap *Test connection*.

> The token travels over plain HTTP. That's fine to start with, but if you put the server behind your web-hosting reverse proxy with HTTPS (e.g. `markets.drakkon-hosting.com`), use that address instead.

### Updating

```
cd NexusMarkets && git pull && docker compose up -d --build
```

Your data lives in `NexusMarkets/data/` and survives updates.

---

## API

All endpoints except `/api/health` need `Authorization: Bearer <API_TOKEN>`.

| | |
| --- | --- |
| `GET /api/feed?limit=40&source=insider&min_score=70` | Newest signals, with T212 availability and the move since disclosure |
| `GET /api/summary` | Top signals this week, counts, and "hot" tickers bought by more than one group |
| `GET /api/ticker/NVDA` | Price history, every signal for that stock, headlines, T212 |
| `GET /api/signals/stats` | How each source, score band and politician/fund did 30/90 days after disclosure |
| `GET/POST /api/journal/trades`, `PUT/DELETE /api/journal/trades/{id}` | Your trade log |
| `GET /api/journal/report` | Positions, returns vs the S&P 500, stats by signal, plain-language insights |
| `POST /api/refresh/{congress,insiders,funds,trump,t212,signal_stats}` | Run a collector now |

## Tuning (`.env`)

- `WATCH_MEMBERS`: names that get a score bump (default Pelosi, Crenshaw, Tuberville, Green, Khanna, Gottheimer, McCormick, Moskowitz).
- `FUNDS`: `Name|CIK` pairs, comma separated. Find a fund's CIK on [EDGAR](https://www.sec.gov/edgar/search/).
- `INSIDER_MIN_VALUE`: ignore insider buys under this many dollars (default 100,000).
- `INSIDER_INCLUDE_SALES=true`: also list insider sales (mostly noise: tax, pre-planned sales).

## Good to know

- **Congress data is credited to Bargo**, as their free licence requires. Nexus shows the credit under the feed.
- **Trump's reports are scanned PDFs.** Each new report is an alert with a link. The server also tries to read the stock trades out of the scan, but OCR is patchy, so check the PDF before acting on any of them.
- **Returns in the journal are in the stock's own currency.** On a euro T212 account, EUR/USD moves aren't included.
- **Ticker matching for funds and Trump** works from company names, so the odd one will be missing or wrong.

## Development

```
pip install -r requirements.txt pytest
pytest
uvicorn nexusmarkets.app:app --reload --port 8787
```
