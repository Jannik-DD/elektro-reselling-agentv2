import base64
import time
from typing import Dict, List, Optional
import requests

from config import settings


class EbayBrowseClient:
    """Offizieller eBay Developer Browse API Client (OAuth 2.0 Client Credentials, EBAY_DE)."""

    def __init__(self) -> None:
        is_sandbox = settings.ebay_env.lower() == "sandbox"
        self.base_url = (
            "https://api.sandbox.ebay.com" if is_sandbox else "https://api.ebay.com"
        )
        self._token: Optional[str] = None
        self._token_expires_at: float = 0.0

    def is_configured(self) -> bool:
        return bool(settings.ebay_client_id and settings.ebay_client_secret)

    def _get_access_token(self) -> str:
        """Holt ein OAuth2 Application Token (gueltig ca. 2 Std.) und cached es."""
        now = time.time()
        if self._token and now < self._token_expires_at - 60:
            return self._token

        creds = f"{settings.ebay_client_id}:{settings.ebay_client_secret}".encode("utf-8")
        b64_creds = base64.b64encode(creds).decode("ascii")

        resp = requests.post(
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
        max_price: Optional[float] = None,
        limit: int = 20,
    ) -> List[Dict]:
        """Sucht aktive Sofort-Kaufen- & Auktions-Angebote auf eBay.de (neu eingestellt zuerst)."""
        token = self._get_access_token()

        filters = [
            "buyingOptions:{FIXED_PRICE|AUCTION}",
            "itemLocationCountry:DE",
        ]
        if max_price and max_price > 15:
            filters.append(f"price:[15..{int(max_price)}]")
            filters.append("priceCurrency:EUR")

        params = {
            "q": query[:100],
            "limit": min(max(1, limit), 200),
            "sort": "newlyListed",
            "filter": ",".join(filters),
        }

        resp = requests.get(
            f"{self.base_url}/buy/browse/v1/item_summary/search",
            headers={
                "Authorization": f"Bearer {token}",
                "X-EBAY-C-MARKETPLACE-ID": settings.ebay_marketplace_id,
                "X-EBAY-C-ENDUSERCTX": "contextualLocation=country=DE",
            },
            params=params,
            timeout=20,
        )
        resp.raise_for_status()
        data = resp.json()
        return self._normalize_summaries(data.get("itemSummaries", []))

    @staticmethod
    def _normalize_summaries(summaries: List[Dict]) -> List[Dict]:
        """Wandelt eBay Browse API Antworten in das einheitliche Worker-Format um."""
        normalized: List[Dict] = []
        for item in summaries:
            price_obj = item.get("price") or item.get("currentBidPrice") or {}
            try:
                base_price = float(price_obj.get("value", 0.0))
            except (TypeError, ValueError):
                continue
            if base_price <= 0:
                continue

            # Versandkosten beim Einkauf direkt mit einrechnen (falls vorhanden)
            ship_cost = 0.0
            ship_opts = item.get("shippingOptions") or []
            if ship_opts:
                sc_obj = (ship_opts[0] or {}).get("shippingCost") or {}
                try:
                    ship_cost = float(sc_obj.get("value", 0.0))
                except (TypeError, ValueError):
                    ship_cost = 0.0

            condition = item.get("condition") or "Unbekannt"
            buying_opts = ", ".join(item.get("buyingOptions") or [])
            seller = (item.get("seller") or {}).get("username", "")
            short_desc = (
                f"Zustand: {condition} | Kaufart: {buying_opts} | "
                f"Einkaufsversand: {ship_cost:.2f} EUR | Verkaeufer: {seller}"
            )

            normalized.append(
                {
                    "id": f"ebay-{item.get('itemId', '')}",
                    "source": "ebay",
                    "url": item.get("itemWebUrl", ""),
                    "title": item.get("title", ""),
                    "description": short_desc,
                    "price": round(base_price + ship_cost, 2),
                }
            )
        return normalized


def fetch_ebay_listings(refs: List[Dict]) -> List[Dict]:
    """
    Fragt automatisch fuer jeden Eintrag in `price_reference` die neuesten eBay.de-Inserate ab.
    Spart API-Calls und KI-Tokens, indem eBay vorab ueber `max_price` filtert.
    """
    client = EbayBrowseClient()
    if not client.is_configured():
        print("[eBay] EBAY_CLIENT_ID / EBAY_CLIENT_SECRET nicht gesetzt - uebersprungen.")
        return []

    all_items: List[Dict] = []
    seen_ids = set()

    for ref in refs:
        brand = (ref.get("brand") or "").strip()
        code = (ref.get("model_code") or "").strip()
        query = f"{brand} {code}".strip()
        if not query:
            continue

        # Vorfilter: nur Angebote bis max. 90 % des erwarteten Verkaufspreises abrufen
        resale = float(ref.get("avg_resale_price") or 0)
        max_price = resale * 0.90 if resale > 0 else None

        try:
            found = client.search_item(
                query=query,
                max_price=max_price,
                limit=settings.ebay_limit_per_query,
            )
            for entry in found:
                if entry["id"] not in seen_ids:
                    seen_ids.add(entry["id"])
                    all_items.append(entry)
        except Exception as exc:
            print(f"[eBay-Fehler] Suche '{query}': {exc}")

    return all_items
