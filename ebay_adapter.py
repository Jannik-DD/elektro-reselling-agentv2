import base64
import html as html_lib
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote

import requests

from config import settings

_TAG_RE = re.compile(r"<[^>]+>")
_STYLE_SCRIPT_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.I | re.S)
_WS_RE = re.compile(r"\s+")


def strip_html(raw: str, max_chars: int = 1200) -> str:
    """Entfernt HTML-Tags/Scripts aus eBay-Beschreibungen und kuerzt sauber."""
    if not raw:
        return ""
    cleaned = _STYLE_SCRIPT_RE.sub(" ", raw)
    cleaned = _TAG_RE.sub(" ", cleaned)
    cleaned = html_lib.unescape(cleaned)
    cleaned = _WS_RE.sub(" ", cleaned).strip()
    if len(cleaned) > max_chars:
        return cleaned[:max_chars].rsplit(" ", 1)[0] + "..."
    return cleaned


class EbayBrowseClient:
    """
    Offizieller eBay Developer Browse API Client (OAuth 2.0 Client Credentials, EBAY_DE).
    100 % Exemption-konform: keinerlei eBay-Nutzerdaten (seller-Feld wird komplett ignoriert).
    """

    def __init__(self) -> None:
        is_sandbox = settings.ebay_env == "sandbox"
        self.base_url = (
            "https://api.sandbox.ebay.com" if is_sandbox else "https://api.ebay.com"
        )
        self._token: Optional[str] = None
        self._token_expires_at: float = 0.0
        self._token_lock = threading.Lock()
        self._local = threading.local()

    def _get_session(self) -> requests.Session:
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            self._local.session = sess
        return sess

    def is_configured(self) -> bool:
        return bool(settings.ebay_client_id and settings.ebay_client_secret)

    def _get_access_token(self) -> str:
        now = time.time()
        if self._token and now < self._token_expires_at - 60:
            return self._token

        with self._token_lock:
            now = time.time()
            if self._token and now < self._token_expires_at - 60:
                return self._token

            creds = f"{settings.ebay_client_id}:{settings.ebay_client_secret}".encode("utf-8")
            b64_creds = base64.b64encode(creds).decode("ascii")

            resp = self._get_session().post(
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

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self._get_access_token()}",
            "X-EBAY-C-MARKETPLACE-ID": settings.ebay_marketplace_id,
            "X-EBAY-C-ENDUSERCTX": f"contextualLocation=country={settings.ebay_item_location or 'DE'}",
        }

    def search_item(
        self,
        query: str,
        min_price: Optional[float] = None,
        max_price: Optional[float] = None,
        limit: int = 25,
        buying_options_override: Optional[str] = None,
        sort: str = "newlyListed",
    ) -> List[Dict]:
        """Sucht Angebote auf eBay.de mit Retry bei 429/5xx."""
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

        last_exc: Optional[Exception] = None
        for attempt in range(3):
            try:
                resp = self._get_session().get(
                    f"{self.base_url}/buy/browse/v1/item_summary/search",
                    headers=self._headers(),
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

    def get_item_details(self, listing: Dict) -> Dict:
        """
        Laedt Artikelbeschreibung, conditionDescription, MPN/Marke und localizedAspects
        fuer einen einzelnen Kandidaten nach. Ignoriert seller komplett (Exemption-konform).
        """
        item_href = (listing.get("item_href") or "").strip()
        raw_id = (listing.get("raw_item_id") or "").strip()
        if item_href and item_href.startswith(self.base_url):
            url = item_href
        elif raw_id:
            url = f"{self.base_url}/buy/browse/v1/item/{quote(raw_id, safe='')}"
        else:
            return listing

        params = {"fieldgroups": "PRODUCT"}
        resp = self._get_session().get(url, headers=self._headers(), params=params, timeout=15)
        if resp.status_code == 404:
            return listing
        resp.raise_for_status()
        data = resp.json()

        desc_plain = strip_html(
            data.get("description") or data.get("shortDescription") or "",
            max_chars=settings.item_detail_desc_max_chars,
        )
        cond_desc = (data.get("conditionDescription") or "").strip()
        brand = (data.get("brand") or "").strip()
        mpn = (data.get("mpn") or "").strip()
        gtin = (data.get("gtin") or "").strip()

        aspects_parts: List[str] = []
        important_keys = (
            "herstellernummer", "modell", "produktart", "marke", "mpn",
            "farbe", "serie", "speicher", "kapazität", "kapazitaet",
            "generation", "edition", "spannung", "anschluss",
            "ausführung", "ausfuehrung", "konnektivität", "konnektivitaet",
            "schnittstelle", "kompatibilität", "kompatibilitaet", "zustand",
        )
        for asp in (data.get("localizedAspects") or [])[:30]:
            k = str(asp.get("name") or "").strip()
            v = str(asp.get("value") or "").strip()
            if not k or not v:
                continue
            if any(ik in k.lower() for ik in important_keys) or len(aspects_parts) < 12:
                aspects_parts.append(f"{k}: {v}")

        # Ergaenze Produkt-MPN falls im Hauptobjekt leer
        product_info = data.get("product") or {}
        if not mpn and product_info.get("mpns"):
            mpn = str(product_info["mpns"][0])
        if not brand and product_info.get("brand"):
            brand = str(product_info["brand"])

        extra_blocks = [listing.get("description", "")]
        if brand or mpn or gtin:
            ids = " | ".join(
                x for x in [
                    f"Marke: {brand}" if brand else "",
                    f"MPN: {mpn}" if mpn else "",
                    f"GTIN: {gtin}" if gtin else "",
                ] if x
            )
            extra_blocks.append(ids)
        if cond_desc:
            extra_blocks.append(f"Zustandsbeschreibung: {cond_desc[:300]}")
        if aspects_parts:
            extra_blocks.append("Artikelmerkmale: " + "; ".join(aspects_parts[:14]))
        if desc_plain:
            extra_blocks.append(f"Beschreibung: {desc_plain}")

        enriched = dict(listing)
        enriched["description"] = "\n".join(b for b in extra_blocks if b)
        enriched["item_details_loaded"] = True
        enriched["mpn"] = mpn
        enriched["brand_detail"] = brand
        enriched["full_text_for_filter"] = (
            f"{listing.get('title', '')} {cond_desc} {' '.join(aspects_parts)} {desc_plain}"
        )
        return enriched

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

            # Reine Auktionen nur beruecksichtigen, wenn sie bald enden (keine 1-EUR-Fehlalarme)
            if is_auction and not is_fixed:
                if not settings.ebay_include_ending_auctions:
                    continue
                if hours_left is None or hours_left < 0 or hours_left > settings.auction_max_hours_left:
                    continue

            price_obj = item.get("price") or item.get("currentBidPrice") or {}
            try:
                base_price = float(price_obj.get("value", 0.0))
            except (TypeError, ValueError):
                continue
            if base_price <= 0:
                continue

            ship_cost = 0.0
            ship_opts = item.get("shippingOptions") or []
            if ship_opts:
                sc_obj = (ship_opts[0] or {}).get("shippingCost") or {}
                try:
                    ship_cost = float(sc_obj.get("value", 0.0))
                except (TypeError, ValueError):
                    ship_cost = 0.0

            raw_id = str(item.get("itemId", ""))
            condition = item.get("condition") or "Unbekannt"
            condition_id = str(item.get("conditionId") or "").strip()
            cond_l = condition.lower()
            if settings.exclude_for_parts_condition and (
                condition_id == "7000"
                or any(k in cond_l for k in ("for parts", "not working", "ersatzteil", "defekt"))
            ):
                continue
            buying_str = ", ".join(buying_opts_list) or "FIXED_PRICE"
            extra_auction = (
                f" | Endet in {hours_left:.1f}h"
                if (is_auction and not is_fixed and hours_left is not None)
                else ""
            )
            offer_hint = " | Preisvorschlag aktiv" if has_best_offer else ""

            # KEIN seller.* Feld -> 100 % eBay-Exemption-konform!
            short_desc = (
                f"Zustand: {condition} | Kaufart: {buying_str}{offer_hint}{extra_auction} | "
                f"Artikelpreis: {base_price:.2f} EUR | Einkaufsversand: {ship_cost:.2f} EUR"
            )

            normalized.append(
                {
                    "id": f"ebay-{raw_id}",
                    "raw_item_id": raw_id,
                    "item_href": item.get("itemHref", ""),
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
                    "item_details_loaded": False,
                    "mpn": "",
                }
            )
        return normalized


def build_queries_for_ref(ref: Dict) -> List[str]:
    """Erzeugt 1-3 clevere, deduplizierte Suchbegriffe pro Referenzartikel."""
    custom = (ref.get("search_queries") or "").strip()
    raw_queries: List[str] = []
    if custom:
        raw_queries = [q.strip() for q in custom.split(",") if q.strip()][:3]
    else:
        brand = (ref.get("brand") or "").strip()
        code = (ref.get("model_code") or "").strip()
        if brand and code:
            raw_queries.append(f"{brand} {code}")
            compact_code = code.replace(" ", "")
            if compact_code != code:
                raw_queries.append(f"{brand} {compact_code}")
        elif code:
            raw_queries.append(code)
        elif brand:
            raw_queries.append(brand)

    # Normalisierte Deduplizierung innerhalb der Referenz
    seen = set()
    out: List[str] = []
    for q in raw_queries:
        key = _WS_RE.sub(" ", q).strip().lower()
        if key and key not in seen:
            seen.add(key)
            out.append(q)
    return out


def fetch_ebay_listings(
    refs: List[Dict],
    enable_discovery: Optional[bool] = None,
    client: Optional[EbayBrowseClient] = None,
) -> Tuple[List[Dict], Dict[str, int]]:
    """
    Sammelt eBay.de-Inserate parallel und dedupliziert ueber zwei Kanaele:
      1) Multi-Query Referenz-Suche ueber alle aktiven Eintraege in `price_reference`
      2) Optionale Schatzsuche (`DISCOVERY_QUERIES`) fuer Restposten & Marken-Schnaeppchen
    """
    ebay = client or EbayBrowseClient()
    stats = {
        "ref_queries": 0,
        "discovery_queries": 0,
        "ref_hits": 0,
        "discovery_hits": 0,
        "deduped_queries": 0,
        "errors": 0,
    }

    if not ebay.is_configured():
        print("[eBay] EBAY_CLIENT_ID / EBAY_CLIENT_SECRET nicht gesetzt - uebersprungen.")
        return [], stats

    # Query-Plan erstellen & identische Suchstrings zusammenfuehren (z.B. "Gira X1 KNX" bei 207000 + 209600!)
    query_tasks: Dict[str, Dict] = {}
    for ref in refs:
        if ref.get("active") is False:
            continue
        resale = float(ref.get("avg_resale_price") or 0)
        min_price = (
            max(settings.ebay_min_price_eur, resale * settings.ebay_min_price_ratio)
            if resale > 0
            else settings.ebay_min_price_eur
        )
        max_price = resale * settings.ebay_max_price_ratio if resale > 0 else None
        for q in build_queries_for_ref(ref):
            qkey = _WS_RE.sub(" ", q).strip().lower()
            if qkey in query_tasks:
                stats["deduped_queries"] += 1
                t = query_tasks[qkey]
                t["hint_ref_codes"].append(ref.get("model_code"))
                t["min_price"] = min(t["min_price"], min_price)
                if max_price is not None:
                    t["max_price"] = max(t["max_price"] or 0.0, max_price)
            else:
                query_tasks[qkey] = {
                    "query": q,
                    "mode": "reference",
                    "min_price": min_price,
                    "max_price": max_price,
                    "limit": settings.ebay_limit_per_query,
                    "hint_ref_codes": [ref.get("model_code")],
                }
                stats["ref_queries"] += 1

    run_discovery = settings.enable_discovery if enable_discovery is None else enable_discovery
    if run_discovery and settings.discovery_queries:
        for q in settings.discovery_queries:
            qkey = _WS_RE.sub(" ", q).strip().lower()
            if qkey in query_tasks:
                stats["deduped_queries"] += 1
                continue
            query_tasks[qkey] = {
                "query": q,
                "mode": "discovery",
                "min_price": settings.discovery_min_price_eur,
                "max_price": settings.discovery_max_price_eur,
                "limit": settings.discovery_limit_per_query,
                "hint_ref_codes": [],
            }
            stats["discovery_queries"] += 1

    def _run_one(task: Dict) -> Tuple[Dict, List[Dict]]:
        if settings.ebay_query_delay_sec > 0:
            time.sleep(settings.ebay_query_delay_sec)
        items = ebay.search_item(
            query=task["query"],
            min_price=task["min_price"],
            max_price=task["max_price"],
            limit=task["limit"],
        )
        return task, items

    all_items: List[Dict] = []
    seen_ids = set()
    max_workers = max(1, min(6, settings.ebay_search_max_workers))

    # Referenz-Queries zuerst priorisieren
    ordered_tasks = sorted(query_tasks.values(), key=lambda t: 0 if t["mode"] == "reference" else 1)

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        future_map = {pool.submit(_run_one, task): task["query"] for task in ordered_tasks}
        for fut in as_completed(future_map):
            q_label = future_map[fut]
            try:
                task, found = fut.result()
                for entry in found:
                    if entry["id"] not in seen_ids:
                        seen_ids.add(entry["id"])
                        entry["discovery_mode"] = task["mode"]
                        entry["hint_ref_codes"] = [c for c in task["hint_ref_codes"] if c]
                        entry["hint_ref_code"] = entry["hint_ref_codes"][0] if entry["hint_ref_codes"] else None
                        entry["matched_query"] = task["query"]
                        all_items.append(entry)
                        if task["mode"] == "reference":
                            stats["ref_hits"] += 1
                        else:
                            stats["discovery_hits"] += 1
            except Exception as exc:
                stats["errors"] += 1
                print(f"[eBay-Fehler] Suche '{q_label}': {exc}")

    # Referenz-Treffer vor Discovery-Treffern (hoeherwertige zuerst; exakte Gewinn-Prio in agent_worker.py)
    all_items.sort(key=lambda x: (0 if x.get("discovery_mode") == "reference" else 1, -float(x.get("price") or 0)))
    return all_items, stats
def fetch_item_details_batch(
    client: Optional[EbayBrowseClient],
    listings: List[Dict],
    max_workers: int = 4,
) -> Tuple[List[Dict], int]:
    """Laedt eBay-Artikeldetails (Beschreibung + MPN) fuer einen Batch parallel nach."""
    if not client or not listings or not settings.fetch_item_details:
        return listings, 0

    workers = max(1, min(6, max_workers))
    results: List[Optional[Dict]] = [None] * len(listings)
    loaded_count = 0

    def _load_one(idx: int, item: Dict) -> Tuple[int, Dict]:
        try:
            enriched = client.get_item_details(item)
            return idx, enriched
        except Exception as exc:
            print(f"  [Detail-Hinweis] {item.get('id')}: {exc}")
            return idx, item

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(_load_one, i, it) for i, it in enumerate(listings)]
        for fut in as_completed(futs):
            idx, enriched = fut.result()
            results[idx] = enriched
            if enriched.get("item_details_loaded"):
                loaded_count += 1

    return [r if r is not None else listings[i] for i, r in enumerate(results)], loaded_count
