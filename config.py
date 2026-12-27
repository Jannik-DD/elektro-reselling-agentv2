import os
from dataclasses import dataclass, field
from typing import List


@dataclass
class Settings:
    # Datenbank (Supabase)
    supabase_url: str = os.getenv("SUPABASE_URL", "")
    supabase_key: str = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")

    # KI-Bewertung (Gemini API)
    gemini_api_key: str = os.getenv("GEMINI_API_KEY", "")
    gemini_model: str = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")

    # Offizielle eBay Developer API (Browse API)
    ebay_client_id: str = os.getenv("EBAY_CLIENT_ID", "")
    ebay_client_secret: str = os.getenv("EBAY_CLIENT_SECRET", "")
    ebay_env: str = os.getenv("EBAY_ENV", "production")  # 'production' oder 'sandbox'
    ebay_marketplace_id: str = os.getenv("EBAY_MARKETPLACE_ID", "EBAY_DE")
    ebay_limit_per_query: int = int(os.getenv("EBAY_LIMIT_PER_QUERY", "20"))

    # Benachrichtigung 1: ntfy.sh (kostenlose Android/iOS Push-App, kein Telegram)
    ntfy_topic: str = os.getenv("NTFY_TOPIC", "")
    ntfy_server: str = os.getenv("NTFY_SERVER", "https://ntfy.sh")
    ntfy_token: str = os.getenv("NTFY_TOKEN", "")

    # Benachrichtigung 2: E-Mail (Resend API oder Standard-SMTP wie Gmail)
    resend_api_key: str = os.getenv("RESEND_API_KEY", "")
    email_from: str = os.getenv("EMAIL_FROM", "")
    email_to: str = os.getenv("EMAIL_TO", "")
    smtp_host: str = os.getenv("SMTP_HOST", "smtp.gmail.com")
    smtp_port: int = int(os.getenv("SMTP_PORT", "587"))
    smtp_user: str = os.getenv("SMTP_USER", "")
    smtp_pass: str = os.getenv("SMTP_PASS", "")

    # Dashboard-Link fuer Klick-Buttons in Push & E-Mail
    dashboard_url: str = os.getenv("DASHBOARD_URL", "https://dein-dashboard.example")

    # Harte Geschaeftsregeln (6-Stunden-Wochenplan)
    min_profit_eur: float = float(os.getenv("MIN_PROFIT_EUR", "60.0"))
    min_margin_pct: float = float(os.getenv("MIN_MARGIN_PCT", "25.0"))
    tax_reserve_rate: float = float(os.getenv("TAX_RESERVE_RATE", "0.35"))
    max_working_capital_eur: float = float(os.getenv("MAX_WORKING_CAPITAL_EUR", "1500.0"))
    slow_mover_days: int = int(os.getenv("SLOW_MOVER_DAYS", "60"))

    bad_words: List[str] = field(default_factory=lambda: [
        "defekt", "bastler", "suche", "kaputt", "wasserschaden",
        "ersatzteil", "ungetestet", "gesucht", "kaufgesuch", "leerpaket"
    ])


settings = Settings()
