import base64
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

import requests

from config import settings


class EbayBrowseClient:
    """
    Offizieller eBay Developer Browse API Client (OAuth 2.0 Client Credentials, EBAY_DE).
    100 % Exemption-konform: speichert keinerlei eBay-Nutzerdaten (keine Seller-Usernames).
    """

    def __init__(self) -> None:
        is_sandbox = settings.ebay_env == "sandbox"
        self.base_url = (
            "https://api.sandbox.ebay.com" if is_sandbox else "https://api.ebay.com"
        )
        self._token: Optional[str] = None
        self._token_expires_at: float = 0.0
        self.session = requests.Session()

    def is_configured(self) -> bool:
        return bool(settings.ebay_client_id and settings.ebay_client_secret)

    def _get_access_token(self) -> str:
        now = time.time()
        if self._token and now < self._token_expires_at - 60:
            return self._token

        creds = f"{settings.ebay_client_id}:{settings.ebay_client_secret}".encode("utf-8")
        b64_creds = base64.b64encode(creds).decode("ascii")

        resp = self.session.post(
            f"{self.base_url}/identity/v1/oauth2/token",
            headers={
                "Authorization": f"Basic {b64_creds}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={
                "grant_type": "client_credentials",
                "scope": "https://api.ebay.com/oauth/api_scope",
            },
            timeout=15,
        )
        resp.raise_for_status()
        payload = resp.json()
        self._token = payload["access_token"]
        self._token_expires_at = now + int(payload.get("expires_in", 7200))
        return self._token

    def search_item(
        self,
        query: str,
        min_price: Optional[float] = None,
        max_price: Optional[float] = None,
        limit: int = 25,
        buying_options_override: Optional[str] = None,
        sort: str = "newlyListed",
    ) -> List[Dict]:
        """Sucht Angebote auf eBay.de mit einfachem Retry bei Rate-Limits."""
        token = self._get_access_token()
        buying_opt = (buying_options_override or settings.ebay_buying_options).strip()
        if settings.ebay_include_ending_auctions and "AUCTION" not in buying_opt:
            buying_opt = f"{buying_opt}|AUCTION"

        filters = [f"buyingOptions:{{{buying_opt}}}"]
        if settings.ebay_item_location:
            filters.append(f"itemLocationCountry:{settings.ebay_item_location}")

        lo = int(max(1, min_price if min_price is not None else settings.ebay_min_price_eur))
        if max_price and max_price > lo:
            filters.append(f"price:[{lo}..{int(max_price)}]")
            filters.append("priceCurrency:EUR")
        elif lo > 1:
            filters.append(f"price:[{lo}..]")
            filters.append("priceCurrency:EUR")

        params = {
            "q": query[:100],
            "limit": min(max(1, limit), 200),
            "sort": sort,
            "filter": ",".join(filters),
        }

        headers = {
            "Authorization": f"Bearer {token}",
            "X-EBAY-C-MARKETPLACE-ID": settings.ebay_marketplace_id,
            "X-EBAY-C-ENDUSERCTX": f"contextualLocation=country={settings.ebay_item_location or 'DE'}",
        }

        last_exc: Optional[Exception] = None
        for attempt in range(3):
            try:
                resp = self.session.get(
                    f"{self.base_url}/buy/browse/v1/item_summary/search",
                    headers=headers,
                    params=params,
                    timeout=20,
                )
                if resp.status_code in (429, 500, 502, 503, 504):
                    time.sleep(1.5 * (attempt + 1))
                    continue
                resp.raise_for_status()
                data = resp.json()
                return self._normalize_summaries(data.get("itemSummaries", []))
            except Exception as exc:
                last_exc = exc
                time.sleep(1.0 * (attempt + 1))

        if last_exc:
            raise last_exc
        return []

    @staticmethod
    def _hours_until_end(item_end_date: Optional[str]) -> Optional[float]:
        if not item_end_date:
            return None
        try:
            dt = datetime.fromisoformat(item_end_date.replace("Z", "+00:00"))
            diff = (dt - datetime.now(timezone.utc)).total_seconds() / 3600.0
            return round(diff, 2)
        except Exception:
            return None

    @classmethod
    def _normalize_summaries(cls, summaries: List[Dict]) -> List[Dict]:
        """Wandelt eBay Browse API Antworten in das einheitliche Worker-Format um."""
        normalized: List[Dict] = []
        for item in summaries:
            buying_opts_list = [str(x).upper() for x in (item.get("buyingOptions") or [])]
            is_fixed = "FIXED_PRICE" in buying_opts_list
            is_auction = "AUCTION" in buying_opts_list
            has_best_offer = "BEST_OFFER" in buying_opts_list

            item_end = item.get("itemEndDate")
            hours_left = cls._hours_until_end(item_end)

            # Reine Auktionen nur beruecksichtigen, wenn sie bald enden (vermeidet 1-EUR-Fehlalarme)
            if is_auction and not is_fixed:
                if not settings.ebay_include_ending_auctions:
                    continue
                if hours_left is None or hours_left < 0 or hours_left > settings.auction_max_hours_left:
                    continue

            # Preis ermitteln (bei Sofort-Kaufen + Auktion den Sofort-Kaufen-Preis bevorzugen)
            price_obj = item.get("price") or item.get("currentBidPrice") or {}
            try:
                base_price = float(price_obj.get("value", 0.0))
            except (TypeError, ValueError):
                continue
            if base_price <= 0:
                continue

            # Versandkosten einrechnen
            ship_cost = 0.0
            ship_opts = item.get("shippingOptions") or []
            if ship_opts:
                sc_obj = (ship_opts[0] or {}).get("shippingCost") or {}
                try:
                    ship_cost = float(sc_obj.get("value", 0.0))
                except (TypeError, ValueError):
                    ship_cost = 0.0

            condition = item.get("condition") or "Unbekannt"
            buying_str = ", ".join(buying_opts_list) or "FIXED_PRICE"
            extra_auction = (
                f" | Endet in {hours_left:.1f}h"
                if (is_auction and not is_fixed and hours_left is not None)
                else ""
            )
            offer_hint = " | Preisvorschlag aktiv" if has_best_offer else ""

            # KEIN seller.username -> 100 % eBay-Exemption-konform!
            short_desc = (
                f"Zustand: {condition} | Kaufart: {buying_str}{offer_hint}{extra_auction} | "
                f"Artikelpreis: {base_price:.2f} EUR | Einkaufsversand: {ship_cost:.2f} EUR"
            )

            normalized.append(
                {
                    "id": f"ebay-{item.get('itemId', '')}",
                    "source": "ebay",
                    "url": item.get("itemWebUrl", ""),
                    "title": item.get("title", ""),
                    "description": short_desc,
                    "price": round(base_price + ship_cost, 2),
                    "base_price": round(base_price, 2),
                    "buy_shipping": round(ship_cost, 2),
                    "condition_label": condition,
                    "buying_options": buying_str,
                    "has_best_offer": has_best_offer,
                    "item_end_date": item_end,
                }
            )
        return normalized


def build_queries_for_ref(ref: Dict) -> List[str]:
    """Erzeugt 1-3 clevere Suchbegriffe pro Referenzartikel."""
    custom = (ref.get("search_queries") or "").strip()
    if custom:
        queries = [q.strip() for q in custom.split(",") if q.strip()]
        if queries:
            return queries[:3]

    brand = (ref.get("brand") or "").strip()
    code = (ref.get("model_code") or "").strip()
    queries: List[str] = []
    if brand and code:
        queries.append(f"{brand} {code}")
        compact_code = code.replace(" ", "")
        if compact_code != code:
            queries.append(f"{brand} {compact_code}")
    elif code:
        queries.append(code)
    elif brand:
        queries.append(brand)
    return queries


def fetch_ebay_listings(
    refs: List[Dict],
    enable_discovery: Optional[bool] = None,
) -> Tuple[List[Dict], Dict[str, int]]:
    """
    Sammelt eBay.de-Inserate ueber zwei Kanaele:
      1) Multi-Query Referenz-Suche ueber alle aktiven Eintraege in `price_reference`
      2) Optionale Schatzsuche (`DISCOVERY_QUERIES`) fuer Restposten & Marken-Schnaeppchen
    """
    client = EbayBrowseClient()
    stats = {"ref_queries": 0, "discovery_queries": 0, "ref_hits": 0, "discovery_hits": 0, "errors": 0}

    if not client.is_configured():
        print("[eBay] EBAY_CLIENT_ID / EBAY_CLIENT_SECRET nicht gesetzt - uebersprungen.")
        return [], stats

    all_items: List[Dict] = []
    seen_ids = set()

    # --- Kanal 1: Referenzartikel ---
    for ref in refs:
        if ref.get("active") is False:
            continue
        resale = float(ref.get("avg_resale_price") or 0)
        max_price = resale * settings.ebay_max_price_ratio if resale > 0 else None
        queries = build_queries_for_ref(ref)

        for query in queries:
            stats["ref_queries"] += 1
            try:
                found = client.search_item(
                    query=query,
                    min_price=settings.ebay_min_price_eur,
                    max_price=max_price,
                    limit=settings.ebay_limit_per_query,
                )
                for entry in found:
                    if entry["id"] not in seen_ids:
                        seen_ids.add(entry["id"])
                        entry["discovery_mode"] = "reference"
                        entry["hint_ref_code"] = ref.get("model_code")
                        entry["matched_query"] = query
                        all_items.append(entry)
                        stats["ref_hits"] += 1
            except Exception as exc:
                stats["errors"] += 1
                print(f"[eBay-Fehler] Ref-Suche '{query}': {exc}")

    # --- Kanal 2: Schatzsuche (Discovery) ---
    run_discovery = settings.enable_discovery if enable_discovery is None else enable_discovery
    if run_discovery and settings.discovery_queries:
        for query in settings.discovery_queries:
            stats["discovery_queries"] += 1
            try:
                found = client.search_item(
                    query=query,
                    min_price=settings.discovery_min_price_eur,
                    max_price=settings.discovery_max_price_eur,
                    limit=settings.discovery_limit_per_query,
                )
                for entry in found:
                    if entry["id"] not in seen_ids:
                        seen_ids.add(entry["id"])
                        entry["discovery_mode"] = "discovery"
                        entry["hint_ref_code"] = None
                        entry["matched_query"] = query
                        all_items.append(entry)
                        stats["discovery_hits"] += 1
            except Exception as exc:
                stats["errors"] += 1
                print(f"[eBay-Fehler] Discovery '{query}': {exc}")

    return all_items, stats
