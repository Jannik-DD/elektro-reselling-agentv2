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


# Globale Sperrwoerter (Titel + Beschreibung).
# V5: Mit Negationsschutz in agent_worker.py ("nicht defekt", "ohne Kratzer", "iCloud-Sperre entfernt")!
DEFAULT_BAD_WORDS = [
    # Defekt / Beschaedigung
    "defekt",
    "teildefekt",
    "bastler",
    "kaputt",
    "wasserschaden",
    "brandschaden",
    "sturzschaden",
    "ersatzteil",
    "ungetestet",
    "displaybruch",
    "displayriss",
    "glasbruch",
    "pixelfehler",
    "einbrennen",
    "burn-in",
    "bootloop",
    "fehlercode",
    "stick drift",
    "joy-con drift",
    "akku defekt",
    "akku schwach",
    # Sperren / Kontobindung / Fake-Risiko (Mainstream-Elektronik!)
    "icloud",
    "aktivierungssperre",
    "frp",
    "blacklisted",
    "gesperrt",
    "passwort vergessen",
    "pin vergessen",
    "wo ist aktiv",
    "find my aktiv",
    "replik",
    "replica",
    "nachbau",
    "clone",
    "klon",
    "1:1",
    "wie original",
    "kein original",
    "nicht original",
    "ohne seriennummer",
    "demogerät",
    "demogeraet",
    # Suche / Leer / Nur Papier
    "suche",
    "gesucht",
    "kaufgesuch",
    "leerpaket",
    "leerkarton",
    "nur karton",
    "nur ovp",
    "leere ovp",
    "nur bedienungsanleitung",
    "nur handbuch",
    "nur schaltplan",
    "nur case",
    "nur ladecase",
    "ladecase einzeln",
    "ersatzcase",
    "nur links",
    "nur rechts",
    "einzelner kopfhörer",
    "einzelner kopfhoerer",
    "nur fernbedienung",
    "nur controller",
    "controller einzeln",
    "nur dock",
    "nur tasche",
    "nur koffer",
    "ohne geraet",
    "ohne gerät",
    "dummy",
    "attrappe",
    # Legacy KNX/LOGO-Altgenerationen (falls Spezialisten-Artikel wieder aktiviert werden)
    "0ba0",
    "0ba3",
    "0ba4",
    "0ba5",
    "0ba6",
    "0ba7",
]

# Eindeutige Zubehoer-/Einzelteil-Begriffe (nur im TITEL geprueft -> schuetzt komplette Sets!)
DEFAULT_TITLE_ACCESSORY_WORDS = [
    # Folien, Hüllen, Kleinteile
    "displayschutz",
    "hybridglas",
    "schutzfolie",
    "panzerglas",
    "hülle",
    "huelle",
    "schutzhülle",
    "schutzhuelle",
    "silikonhülle",
    "silikonhuelle",
    "schutzcase",
    "tragetasche leer",
    "leerkoffer",
    "transporttasche",
    "aufkleber",
    "decal",
    "skin für",
    "skin fuer",
    # Einzelteile Audio / Watch / Konsolen / Haushalt / Drohnen
    "nur case",
    "nur ladecase",
    "ladecase einzeln",
    "ersatzcase",
    "nur links",
    "nur rechts",
    "einzelner kopfhörer",
    "einzelner kopfhoerer",
    "ersatzohrpolster",
    "ohrpolster",
    "ersatzarmband",
    "uhrenarmband",
    "armband für",
    "armband fuer",
    "ersatzakku",
    "akku für",
    "akku fuer",
    "ersatzakkupack",
    "ersatz-akkupack",
    "drittanbieter",
    "ersatznetzteil",
    "nur netzteil",
    "netzteil einzeln",
    "netzteil für",
    "netzteil fuer",
    "ladegerät einzeln",
    "ladegeraet einzeln",
    "nur fernbedienung",
    "ersatzfernbedienung",
    "nur controller",
    "controller einzeln",
    "ersatzcontroller",
    "nur dock",
    "ersatzdock",
    "ladehalterung",
    "wandmontageplatte",
    "montagezubehör",
    "montagezubehoer",
    "kaltgerätestecker",
    "kaltgeraetestecker",
    "ersatzfilter",
    "staubbeutel",
    "wischmop",
    "wischpad",
    "bodendüse",
    "bodenduese",
    "fugendüse",
    "fugenduese",
    "elektrobürste",
    "elektrobuerste",
    "ersatzbürste",
    "ersatzbuerste",
    "ersatzdüse",
    "ersatzduese",
    "ersatzkanne",
    "rührbesen",
    "ruehrbesen",
    "knethaken",
    "schüssel einzeln",
    "schuessel einzeln",
    "ersatzpropeller",
    "nd filter",
    "speicherkarte",
    "nur tasche",
    "nur koffer",
    "flightcase",
    "case für",
    "case fuer",
    "steckereinsätze",
    "steckereinsaetze",
    "steckereinsatz",
    "wippenset",
    "beschreibungsfeld",
    "glasrahmen",
    "schalterrahmen",
    "ersatzdeckel",
    "schutzdeckel",
    "schutzkappe",
    "kühlpad",
]

# Bundle-faehige Zubehoer-Begriffe im TITEL:
# Schlagen NICHT an nach "inkl. / inklusive / mit / + / & / samt / nebst"
DEFAULT_STANDALONE_ACCESSORY_WORDS = [
    "ladecase",
    "ladekabel",
    "hdmi kabel",
    "netzkabel",
    "fernbedienung",
    "wandhalter",
    "wandhalterung",
    "dock",
    "dockingstation",
    "bürste",
    "buerste",
    "düse",
    "duese",
    "prüfspitze",
    "pruefspitze",
    "messspitze",
    "messleitung",
    "tasterwippe",
    "erdungsset",
    "messadapter",
    "akkupack",
    "transportkoffer",
]

# V5.1: 50/50 Mix aus KNX/Smart Home + gefragter Alltags-Elektronik (Discovery loest NIE direkt BUY aus!)
DEFAULT_DISCOVERY_QUERIES = [
    "KNX Restposten",
    "JUNG KNX",
    "MDT KNX",
    "Gira KNX",
    "Loxone Miniserver",
    "FRITZ!Box 7690",
    "Synology DS224+",
    "PlayStation 5 Konsole",
    "Sonos Era 300",
    "Dyson V15 Detect",
]

# V5.2: Kuratierte starke :free-Modelle fuer OpenRouter-Fallback (statt Zufalls-Mini-Modellen)
DEFAULT_OPENROUTER_MODELS = [
    "google/gemma-4-31b-it:free",
    "nvidia/nemotron-3.5-super-vl:free",
    "nvidia/nemotron-3.5-lightning:free",
    "google/gemma-4-26b-a4b-it:free",
    "openrouter/free",
]


@dataclass
class Settings:
    # --- Datenbank (Supabase) ---
    supabase_url: str = _env_str("SUPABASE_URL", "").rstrip("/")
    supabase_key: str = _env_str("SUPABASE_SERVICE_ROLE_KEY", "")

    # --- KI-Router & Batch-Bewertung (V5.2: Gemini primaer + OpenRouter-Fallback) ---
    ai_provider: str = _env_str("AI_PROVIDER", "auto").lower()  # "auto" | "gemini" | "openrouter"
    ai_batch_size: int = max(1, min(12, _env_int("AI_BATCH_SIZE", 8)))
    # Kompatibel mit alter Variable MAX_GEMINI_CALLS_PER_RUN; 10 Calls x 8 Inserate = bis zu 80 Inserate/Lauf!
    max_ai_calls_per_run: int = _env_int(
        "MAX_AI_CALLS_PER_RUN",
        _env_int("MAX_GEMINI_CALLS_PER_RUN", 10),
    )
    max_gemini_calls_per_run: int = _env_int("MAX_GEMINI_CALLS_PER_RUN", 10)
    batch_desc_max_chars: int = _env_int("BATCH_DESC_MAX_CHARS", 650)

    # --- Gemini API (Primaer) ---
    gemini_api_key: str = _env_str("GEMINI_API_KEY", "")
    gemini_model: str = _env_str("GEMINI_MODEL", "gemini-3.5-flash-lite")
    gemini_delay_sec: float = _env_float("GEMINI_DELAY_SEC", 4.5)
    gemini_max_retry_wait_sec: float = _env_float("GEMINI_MAX_RETRY_WAIT_SEC", 65.0)

    # --- OpenRouter API (Automatischer 0-EUR-Fallback) ---
    openrouter_api_key: str = _env_str("OPENROUTER_API_KEY", "")
    openrouter_models: List[str] = field(
        default_factory=lambda: _env_list("OPENROUTER_MODELS", DEFAULT_OPENROUTER_MODELS)
    )
    # Sicherheits-Schloss: verweigert bezahlte Modelle, solange true!
    openrouter_free_only: bool = _env_bool("OPENROUTER_FREE_ONLY", True)
    openrouter_delay_sec: float = _env_float("OPENROUTER_DELAY_SEC", 3.2)
    openrouter_timeout_sec: int = _env_int("OPENROUTER_TIMEOUT_SEC", 50)

    # V5 STRENG: Nur hohe KI-Sicherheit darf BUY ausloesen (kein "low" und kein "medium"!)
    allow_low_confidence_buy: bool = _env_bool("ALLOW_LOW_CONFIDENCE_BUY", False)
    allow_medium_confidence_buy: bool = _env_bool("ALLOW_MEDIUM_CONFIDENCE_BUY", False)

    # --- Offizielle eBay Developer API (Browse API) ---
    ebay_client_id: str = _env_str("EBAY_CLIENT_ID", "")
    ebay_client_secret: str = _env_str("EBAY_CLIENT_SECRET", "")
    ebay_env: str = _env_str("EBAY_ENV", "production").lower()
    ebay_marketplace_id: str = _env_str("EBAY_MARKETPLACE_ID", "EBAY_DE")
    ebay_limit_per_query: int = _env_int("EBAY_LIMIT_PER_QUERY", 25)
    ebay_buying_options: str = _env_str("EBAY_BUYING_OPTIONS", "FIXED_PRICE")
    ebay_include_ending_auctions: bool = _env_bool("EBAY_INCLUDE_ENDING_AUCTIONS", True)
    auction_max_hours_left: float = _env_float("AUCTION_MAX_HOURS_LEFT", 4.0)
    ebay_min_price_eur: float = _env_float("EBAY_MIN_PRICE_EUR", 40.0)
    # V5 STRENG: Mindestpreis = 35 % vom Ref-VK (blockiert Zubehoer & die meisten Fakes/Defekte vorab!)
    ebay_min_price_ratio: float = _env_float("EBAY_MIN_PRICE_RATIO", 0.35)
    ebay_max_price_ratio: float = _env_float("EBAY_MAX_PRICE_RATIO", 1.00)
    ebay_item_location: str = _env_str("EBAY_ITEM_LOCATION", "DE")
    ebay_search_max_workers: int = _env_int("EBAY_SEARCH_MAX_WORKERS", 4)
    ebay_query_delay_sec: float = _env_float("EBAY_QUERY_DELAY_SEC", 0.05)
    exclude_for_parts_condition: bool = _env_bool("EXCLUDE_FOR_PARTS_CONDITION", True)

    # --- Detail-Abruf (Beschreibung + Artikelmerkmale/MPN parallel vor KI) ---
    fetch_item_details: bool = _env_bool("FETCH_ITEM_DETAILS", True)
    require_item_details_for_buy: bool = _env_bool("REQUIRE_ITEM_DETAILS_FOR_BUY", True)
    item_detail_max_calls_per_run: int = _env_int("ITEM_DETAIL_MAX_CALLS_PER_RUN", 40)
    item_detail_max_workers: int = _env_int("ITEM_DETAIL_MAX_WORKERS", 4)
    item_detail_desc_max_chars: int = _env_int("ITEM_DETAIL_DESC_MAX_CHARS", 1200)

    # --- Schatzsuche / Discovery-Modus (V5: deutlich konservativer!) ---
    enable_discovery: bool = _env_bool("ENABLE_DISCOVERY", True)
    allow_discovery_buy: bool = _env_bool("ALLOW_DISCOVERY_BUY", False)
    discovery_limit_per_query: int = _env_int("DISCOVERY_LIMIT_PER_QUERY", 12)
    discovery_min_price_eur: float = _env_float("DISCOVERY_MIN_PRICE_EUR", 80.0)
    discovery_max_price_eur: float = _env_float("DISCOVERY_MAX_PRICE_EUR", 700.0)
    discovery_queries: List[str] = field(
        default_factory=lambda: _env_list("DISCOVERY_QUERIES", DEFAULT_DISCOVERY_QUERIES)
    )
    discovery_safety_haircut: float = _env_float("DISCOVERY_SAFETY_HAIRCUT", 0.80)
    min_discovery_resale_eur: float = _env_float("MIN_DISCOVERY_RESALE_EUR", 190.0)

    # --- Benachrichtigungen (ntfy + E-Mail) ---
    ntfy_topic: str = _env_str("NTFY_TOPIC", "")
    ntfy_server: str = _env_str("NTFY_SERVER", "https://ntfy.sh")
    ntfy_token: str = _env_str("NTFY_TOKEN", "")
    timezone: str = _env_str("TIMEZONE", "Europe/Berlin")
    quiet_hours: str = _env_str("QUIET_HOURS", "22-07")
    quiet_mode: str = _env_str("QUIET_MODE", "silent").lower()  # "silent" | "mute"
    mega_deal_profit_eur: float = _env_float("MEGA_DEAL_PROFIT_EUR", 160.0)

    # V5 STRENG: Nur saubere Deals mit gutem Score pushen (Verdachts-Funde bleiben still im Dashboard!)
    alert_on_verdicts: List[str] = field(
        default_factory=lambda: [x.upper() for x in _env_list("ALERT_ON_VERDICTS", ["BUY", "NEGOTIATE"])]
    )
    min_alert_score: int = _env_int("MIN_ALERT_SCORE", 60)
    push_suspicious_deals: bool = _env_bool("PUSH_SUSPICIOUS_DEALS", False)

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

    # --- V5 STRENGE Geschaeftsregeln ---
    min_profit_eur: float = _env_float("MIN_PROFIT_EUR", 75.0)
    min_margin_pct: float = _env_float("MIN_MARGIN_PCT", 35.0)
    # 8 % Sicherheitsabschlag auf ALLE Referenz-VK-Preise gegen zu optimistische Marktwerte!
    resale_safety_factor: float = _env_float("RESALE_SAFETY_FACTOR", 0.92)
    # Verhandeln nur noch, wenn max. ~22 % Rabatt (26 % bei Preisvorschlag) noetig sind
    negotiate_min_ratio: float = _env_float("NEGOTIATE_MIN_RATIO", 0.78)
    best_offer_min_ratio: float = _env_float("BEST_OFFER_MIN_RATIO", 0.74)
    # Unter 45 % vom Sicherheits-VK -> Verdacht (Fake, Sperre, Defekt, Lockangebot)!
    suspicious_price_ratio: float = _env_float("SUSPICIOUS_PRICE_RATIO", 0.45)
    default_shipping_eur: float = _env_float("DEFAULT_SHIPPING_EUR", 7.0)
    default_fee_pct: float = _env_float("DEFAULT_FEE_PCT", 0.0)
    tax_reserve_rate: float = _env_float("TAX_RESERVE_RATE", 0.35)
    max_working_capital_eur: float = _env_float("MAX_WORKING_CAPITAL_EUR", 1500.0)
    slow_mover_days: int = _env_int("SLOW_MOVER_DAYS", 45)
    save_passed_deals: bool = _env_bool("SAVE_PASSED_DEALS", True)
    # V5.2: Offensichtliche Titel-Filter-Treffer (defekt, Ladecase, Folie...) einmalig als ignored speichern -> killt Backlog!
    save_filtered_titles: bool = _env_bool("SAVE_FILTERED_TITLES", True)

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
