import os
from dataclasses import dataclass, field
from typing import List, Tuple


def _env_str(name: str, default: str = "") -> str:
    val = os.getenv(name)
    if val is None or not val.strip():
        return default
    return val.strip()


def _env_float(name: str, default: float) -> float:
    raw = _env_str(name, "")
    if not raw:
        return default
    try:
        return float(raw.replace(",", "."))
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = _env_str(name, "")
    if not raw:
        return default
    try:
        return int(float(raw.replace(",", ".")))
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = _env_str(name, "").lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "ja", "on")


def _env_list(name: str, default: List[str]) -> List[str]:
    raw = _env_str(name, "")
    if not raw:
        return list(default)
    return [part.strip() for part in raw.split(",") if part.strip()]


# Globale Sperrwoerter (Titel UND Beschreibung; ACHTUNG: 0BA1/0BA2 NICHT sperren -> LOGO! 8.3/8.4!)
DEFAULT_BAD_WORDS = [
    "defekt",
    "bastler",
    "suche",
    "kaputt",
    "wasserschaden",
    "ersatzteil",
    "ungetestet",
    "gesucht",
    "kaufgesuch",
    "leerpaket",
    "leerkarton",
    "nur karton",
    "nur ovp",
    "leere ovp",
    "bedienungsanleitung",
    "handbuch",
    "schaltplan",
    "blende einzeln",
    "nur rahmen",
    "abdeckrahmen",
    "klemme einzeln",
    "ersatzklemme",
    "netzteil einzeln",
    "nur netzteil",
    "ersatznetzteil",
    "ohne geraet",
    "ohne gerät",
    "dummy",
    "attrappe",
    "brandschaden",
    "fehlercode",
    "teildefekt",
    "0ba0",
    "0ba3",
    "0ba4",
    "0ba5",
    "0ba6",
    "0ba7",
]

# Eindeutige Zubehoer-Begriffe (nur im TITEL geprueft, damit echte Geraete mit Zubehoer-Liste
# in der Beschreibung nicht versehentlich rausfliegen!)
DEFAULT_TITLE_ACCESSORY_WORDS = [
    "displayschutz",
    "hybridglas",
    "schutzfolie",
    "panzerglas",
    "akku für",
    "akku fuer",
    "ersatzakku",
    "drittanbieter",
    "kaltgerätestecker",
    "kaltgeraetestecker",
    "wippenset",
    "beschreibungsfeld",
    "wandmontageplatte",
    "montagezubehör",
    "montagezubehoer",
    "glasrahmen",
    "schalterrahmen",
    "ersatzdeckel",
    "schutzdeckel",
    "schutzkappe",
    "tragetasche leer",
    "leerkoffer",
]

# Zubehoer-Woerter im TITEL, die bei echten Bundles ("Benning IT 130 inkl. Messleitung")
# NICHT anschlagen sollen -> werden nur blockiert, wenn nicht direkt nach "inkl./mit/+/&"
DEFAULT_STANDALONE_ACCESSORY_WORDS = [
    "prüfspitze",
    "pruefspitze",
    "messspitze",
    "messleitung",
    "netzkabel",
    "tasterwippe",
]

DEFAULT_DISCOVERY_QUERIES = [
    "KNX Restposten",
    "KNX Konvolut",
    "JUNG KNX",
    "MDT KNX",
    "Gira KNX",
    "Siemens LOGO 8",
    "Benning Tester",
    "Fluke Messgerät",
    "Gossen Metrawatt Profitest",
    "Loxone Miniserver",
]


@dataclass
class Settings:
    # --- Datenbank (Supabase) ---
    supabase_url: str = _env_str("SUPABASE_URL", "").rstrip("/")
    supabase_key: str = _env_str("SUPABASE_SERVICE_ROLE_KEY", "")

    # --- KI-Bewertung (Gemini API) ---
    gemini_api_key: str = _env_str("GEMINI_API_KEY", "")
    gemini_model: str = _env_str("GEMINI_MODEL", "gemini-3.5-flash-lite")
    # Free-Tier von gemini-3.5-flash-lite: 15 RPM -> 4.5s Abstand = ~11-13 RPM ohne 429!
    gemini_delay_sec: float = _env_float("GEMINI_DELAY_SEC", 4.5)
    max_gemini_calls_per_run: int = _env_int("MAX_GEMINI_CALLS_PER_RUN", 8)
    gemini_max_retry_wait_sec: float = _env_float("GEMINI_MAX_RETRY_WAIT_SEC", 65.0)
    allow_low_confidence_buy: bool = _env_bool("ALLOW_LOW_CONFIDENCE_BUY", False)

    # --- Offizielle eBay Developer API (Browse API) ---
    ebay_client_id: str = _env_str("EBAY_CLIENT_ID", "")
    ebay_client_secret: str = _env_str("EBAY_CLIENT_SECRET", "")
    ebay_env: str = _env_str("EBAY_ENV", "production").lower()
    ebay_marketplace_id: str = _env_str("EBAY_MARKETPLACE_ID", "EBAY_DE")
    ebay_limit_per_query: int = _env_int("EBAY_LIMIT_PER_QUERY", 25)
    ebay_buying_options: str = _env_str("EBAY_BUYING_OPTIONS", "FIXED_PRICE")
    ebay_include_ending_auctions: bool = _env_bool("EBAY_INCLUDE_ENDING_AUCTIONS", True)
    auction_max_hours_left: float = _env_float("AUCTION_MAX_HOURS_LEFT", 6.0)
    ebay_min_price_eur: float = _env_float("EBAY_MIN_PRICE_EUR", 25.0)
    # NEU V4.1: Dynamischer Mindestpreis = 25 % vom Ref-VK (blockiert 26-EUR-Zubehoer fuer 650-EUR-Tester!)
    ebay_min_price_ratio: float = _env_float("EBAY_MIN_PRICE_RATIO", 0.25)
    ebay_max_price_ratio: float = _env_float("EBAY_MAX_PRICE_RATIO", 1.05)
    ebay_item_location: str = _env_str("EBAY_ITEM_LOCATION", "DE")
    ebay_search_max_workers: int = _env_int("EBAY_SEARCH_MAX_WORKERS", 4)
    ebay_query_delay_sec: float = _env_float("EBAY_QUERY_DELAY_SEC", 0.05)

    # --- Detail-Abruf (Beschreibung + Artikelmerkmale/MPN vor Gemini) ---
    fetch_item_details: bool = _env_bool("FETCH_ITEM_DETAILS", True)
    item_detail_max_calls_per_run: int = _env_int("ITEM_DETAIL_MAX_CALLS_PER_RUN", 14)
    item_detail_desc_max_chars: int = _env_int("ITEM_DETAIL_DESC_MAX_CHARS", 1200)

    # --- Schatzsuche / Discovery-Modus ---
    enable_discovery: bool = _env_bool("ENABLE_DISCOVERY", True)
    discovery_limit_per_query: int = _env_int("DISCOVERY_LIMIT_PER_QUERY", 15)
    discovery_min_price_eur: float = _env_float("DISCOVERY_MIN_PRICE_EUR", 50.0)
    discovery_max_price_eur: float = _env_float("DISCOVERY_MAX_PRICE_EUR", 850.0)
    discovery_queries: List[str] = field(
        default_factory=lambda: _env_list("DISCOVERY_QUERIES", DEFAULT_DISCOVERY_QUERIES)
    )
    discovery_safety_haircut: float = _env_float("DISCOVERY_SAFETY_HAIRCUT", 0.90)
    min_discovery_resale_eur: float = _env_float("MIN_DISCOVERY_RESALE_EUR", 140.0)

    # --- Benachrichtigungen (ntfy + E-Mail) ---
    ntfy_topic: str = _env_str("NTFY_TOPIC", "")
    ntfy_server: str = _env_str("NTFY_SERVER", "https://ntfy.sh")
    ntfy_token: str = _env_str("NTFY_TOKEN", "")
    timezone: str = _env_str("TIMEZONE", "Europe/Berlin")
    quiet_hours: str = _env_str("QUIET_HOURS", "22-07")
    quiet_mode: str = _env_str("QUIET_MODE", "silent").lower()  # "silent" | "mute"
    mega_deal_profit_eur: float = _env_float("MEGA_DEAL_PROFIT_EUR", 150.0)

    resend_api_key: str = _env_str("RESEND_API_KEY", "")
    email_from: str = _env_str("EMAIL_FROM", "")
    email_to: str = _env_str("EMAIL_TO", "")
    smtp_host: str = _env_str("SMTP_HOST", "smtp.gmail.com")
    smtp_port: int = _env_int("SMTP_PORT", 587)
    smtp_user: str = _env_str("SMTP_USER", "")
    smtp_pass: str = _env_str("SMTP_PASS", "")
    send_mail_on: List[str] = field(
        default_factory=lambda: [x.upper() for x in _env_list("SEND_MAIL_ON", ["BUY"])]
    )
    dashboard_url: str = _env_str("DASHBOARD_URL", "")

    # --- Harte Geschaeftsregeln & Verdachts-Bremse ---
    min_profit_eur: float = _env_float("MIN_PROFIT_EUR", 60.0)
    min_margin_pct: float = _env_float("MIN_MARGIN_PCT", 25.0)
    negotiate_min_ratio: float = _env_float("NEGOTIATE_MIN_RATIO", 0.72)
    best_offer_min_ratio: float = _env_float("BEST_OFFER_MIN_RATIO", 0.68)
    suspicious_price_ratio: float = _env_float("SUSPICIOUS_PRICE_RATIO", 0.35)
    default_shipping_eur: float = _env_float("DEFAULT_SHIPPING_EUR", 7.0)
    default_fee_pct: float = _env_float("DEFAULT_FEE_PCT", 0.0)
    tax_reserve_rate: float = _env_float("TAX_RESERVE_RATE", 0.35)
    max_working_capital_eur: float = _env_float("MAX_WORKING_CAPITAL_EUR", 1500.0)
    slow_mover_days: int = _env_int("SLOW_MOVER_DAYS", 60)
    save_passed_deals: bool = _env_bool("SAVE_PASSED_DEALS", True)

    # --- Filter-Listen ---
    bad_words: List[str] = field(
        default_factory=lambda: sorted(
            set(
                DEFAULT_BAD_WORDS
                + [w.lower() for w in _env_list("EXTRA_BAD_WORDS", [])]
            )
        )
    )
    title_accessory_words: List[str] = field(
        default_factory=lambda: sorted(
            set(
                DEFAULT_TITLE_ACCESSORY_WORDS
                + [w.lower() for w in _env_list("EXTRA_TITLE_BAD_WORDS", [])]
            )
        )
    )
    standalone_accessory_words: List[str] = field(
        default_factory=lambda: list(DEFAULT_STANDALONE_ACCESSORY_WORDS)
    )

    def parse_quiet_hours(self) -> Tuple[int, int] | None:
        raw = (self.quiet_hours or "").strip().lower()
        if not raw or raw in ("off", "none", "false", "0"):
            return None
        if "-" not in raw:
            return None
        try:
            start_s, end_s = raw.split("-", 1)
            start_h = int(start_s.strip()) % 24
            end_h = int(end_s.strip()) % 24
            return (start_h, end_h)
        except ValueError:
            return None


settings = Settings()
