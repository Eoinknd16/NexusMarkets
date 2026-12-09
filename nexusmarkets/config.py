"""All settings come from environment variables (see .env.example)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def _list(name: str, default: str = "") -> list[str]:
    raw = os.getenv(name, default)
    return [x.strip() for x in raw.split(",") if x.strip()]


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


# Well-known 13F filers. name|CIK. Override with FUNDS in .env.
DEFAULT_FUNDS = (
    "Berkshire Hathaway (Buffett)|0001067983,"
    "Scion Asset Mgmt (Burry)|0001649339,"
    "Pershing Square (Ackman)|0001336528,"
    "Duquesne Family Office (Druckenmiller)|0001536411,"
    "Appaloosa (Tepper)|0001656456,"
    "Bridgewater (Dalio)|0001350694"
)

# Members whose trades get a priority bump. Matched case-insensitively against the member name.
DEFAULT_WATCH_MEMBERS = "Pelosi,Crenshaw,Tuberville,Green,Khanna,Gottheimer,McCormick,Moskowitz"


@dataclass
class Settings:
    api_token: str = field(default_factory=lambda: os.getenv("API_TOKEN", ""))
    db_path: str = field(default_factory=lambda: os.getenv("DB_PATH", "/data/nexusmarkets.db"))

    # SEC asks every automated client to identify itself: "Your Name your@email".
    sec_user_agent: str = field(default_factory=lambda: os.getenv("SEC_USER_AGENT", ""))

    bargo_key: str = field(default_factory=lambda: os.getenv("BARGO_API_KEY", ""))
    finnhub_key: str = field(default_factory=lambda: os.getenv("FINNHUB_API_KEY", ""))
    tiingo_key: str = field(default_factory=lambda: os.getenv("TIINGO_API_KEY", ""))

    t212_key: str = field(default_factory=lambda: os.getenv("T212_API_KEY", ""))
    t212_secret: str = field(default_factory=lambda: os.getenv("T212_API_SECRET", ""))
    t212_env: str = field(default_factory=lambda: os.getenv("T212_ENV", "live"))
    # Your time zone, for the nightly scan's "ready by" time.
    timezone: str = field(default_factory=lambda: os.getenv("TIMEZONE", "Europe/Dublin"))
    # Placing real orders stays off until you set TRADING_ENABLED=true in .env.
    trading_enabled: bool = field(default_factory=lambda: _bool("TRADING_ENABLED", False))
    # Optional ceiling per order, in your T212 account currency. 0 = no limit.
    max_order_value: float = field(default_factory=lambda: float(os.getenv("MAX_ORDER_VALUE", "0") or 0))

    funds: list[tuple[str, str]] = field(default_factory=lambda: [
        (p.split("|")[0].strip(), p.split("|")[1].strip().zfill(10))
        for p in _list("FUNDS", DEFAULT_FUNDS) if "|" in p
    ])
    watch_members: list[str] = field(default_factory=lambda: _list("WATCH_MEMBERS", DEFAULT_WATCH_MEMBERS))

    insider_min_value: float = field(default_factory=lambda: float(os.getenv("INSIDER_MIN_VALUE", "100000")))
    insider_include_sales: bool = field(default_factory=lambda: _bool("INSIDER_INCLUDE_SALES", False))
    insider_pages: int = field(default_factory=lambda: int(os.getenv("INSIDER_PAGES", "3")))

    enable_congress: bool = field(default_factory=lambda: _bool("ENABLE_CONGRESS", True))
    enable_insiders: bool = field(default_factory=lambda: _bool("ENABLE_INSIDERS", True))
    enable_funds: bool = field(default_factory=lambda: _bool("ENABLE_FUNDS", True))
    enable_trump: bool = field(default_factory=lambda: _bool("ENABLE_TRUMP", True))

    # Minutes between runs of each collector.
    every_congress: int = field(default_factory=lambda: int(os.getenv("EVERY_CONGRESS_MIN", "0")) or 0)
    every_insiders: int = field(default_factory=lambda: int(os.getenv("EVERY_INSIDERS_MIN", "15")))
    every_funds: int = field(default_factory=lambda: int(os.getenv("EVERY_FUNDS_MIN", "360")))
    every_trump: int = field(default_factory=lambda: int(os.getenv("EVERY_TRUMP_MIN", "180")))

    def congress_interval(self) -> int:
        if self.every_congress:
            return self.every_congress
        # Free Bargo limits: 30 requests/day without a key, 100 with one.
        return 120 if self.bargo_key else 360

    @property
    def sec_ready(self) -> bool:
        return "@" in self.sec_user_agent


settings = Settings()
