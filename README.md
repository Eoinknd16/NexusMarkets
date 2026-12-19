# NexusMarkets

The server behind the **Markets** section of ClashPoint Nexus. It tracks notable stock trades, scores stocks, keeps a trade journal and tells you when a position looks ready to sell.

## What it does

- **Signals:** trades by US politicians, company insiders, big funds and Trump, taken from public filings
- **Scores:** every stock gets 0-100, with the reason for each point
- **Daily picks:** a short list in four styles, from high-risk bets to long-term holds
- **Portfolio:** a paper account, and your Trading 212 account if you add an API key
- **When to sell:** checks every position every 15 minutes and alerts you when a trade looks finished
- **Journal:** tracks your trades against the S&P 500 and shows which signals work

Orders are only sent to Trading 212 if you switch trading on, and each one is confirmed on your phone. Nothing here is financial advice.

## Install

You need a server with Docker.

```
git clone https://github.com/Eoinknd16/NexusMarkets.git
cd NexusMarkets
cp .env.example .env
docker compose up -d --build
```

Fill in `.env` before starting it. Each setting is explained in the file; the main ones are:

| Setting | What it's for |
| --- | --- |
| `API_TOKEN` | Password the app uses. Make one with `openssl rand -hex 24` |
| `SEC_USER_AGENT` | A name and email, which the SEC requires for its data |
| `T212_API_KEY`, `T212_API_SECRET` | Optional: your Trading 212 account |
| `TRADING_ENABLED` | Optional: allow orders from the app (off by default) |

Put the server behind HTTPS, then enter its address and token in Nexus under Markets settings.

To update: `git pull && docker compose up -d --build`. Your data is kept.

## Good to know

- Politicians and funds can disclose trades weeks after making them.
- Trump's reports are scanned documents, so check the original before relying on one.
- Sell alerts can arrive late. They don't replace a stop-loss order.
- Congress data is provided by [Bargo](https://www.bargo.ai/free-apis/congress).

## Development

```
pip install -r requirements.txt pytest
pytest
uvicorn nexusmarkets.app:app --reload --port 8787
```
