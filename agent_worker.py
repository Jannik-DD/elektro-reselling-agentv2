import argparse
import json
import time
from typing import Any, Dict, List, Optional, Set

from config import settings
from notifier import notify_top_deal


def hard_filter(title: str, desc: str, price: float) -> Optional[str]:
    """
    Prueft offensichtliche Ausschlusskriterien ohne KI-Kosten.
    Gibt None zurueck wenn OK, sonst den kurzen Ablehnungsgrund.
    """
    if price < settings.ebay_min_price_eur:
        return f"Preis {price:.0f} EUR < Minimum {settings.ebay_min_price_eur:.0f} EUR"
    text = f"{title} {desc}".lower()
    for bad in settings.bad_words:
        if bad in text:
            return f"Bad-Word '{bad}'"
    return None


def get_working_capital_used(sb: Any) -> float:
    res = sb.table("inventory").select("buy_price").in_("status", ["in_stock", "listed"]).execute()
    return sum(float(row["buy_price"]) for row in (res.data or []))


def get_existing_external_ids(sb: Any) -> Set[str]:
    """Laedt alle bereits bekannten Inserats-IDs in einem einzigen DB-Call."""
    existing: Set[str] = set()
    page_size = 1000
    offset = 0
    while True:
        res = (
            sb.table("deals")
            .select("external_id")
            .range(offset, offset + page_size - 1)
            .execute()
        )
        rows = res.data or []
        for r in rows:
            if r.get("external_id"):
                existing.add(str(r["external_id"]))
        if len(rows) < page_size:
            break
        offset += page_size
    return existing


def compute_hard_max_buy(resale: float, shipping: float, fee_pct: float) -> float:
    """Maximaler Einkaufspreis fuer >= MIN_PROFIT_EUR UND >= MIN_MARGIN_PCT."""
    fees = resale * (fee_pct / 100.0)
    net_proceeds = resale - shipping - fees
    max_buy_profit = net_proceeds - settings.min_profit_eur
    max_buy_margin = net_proceeds / (1.0 + settings.min_margin_pct / 100.0)
    return max(0.0, round(min(max_buy_profit, max_buy_margin), 0))


def calculate_deal_metrics(
    ask_price: float,
    target_buy_price: float,
    resale: float,
    shipping: float,
    fee_pct: float,
    has_best_offer: bool = False,
    condition_label: str = "",
    risk_note: str = "",
) -> Dict[str, Any]:
    """Berechnet Gewinn, Marge, Ziel-Gebot, Ampel-Urteil und Deal-Score (0-100)."""
    fees = resale * (fee_pct / 100.0)
    profit_at_ask = resale - ask_price - shipping - fees
    margin_at_ask = (profit_at_ask / ask_price) * 100.0 if ask_price > 0 else 0.0
    hard_max_buy = compute_hard_max_buy(resale, shipping, fee_pct)

    min_ratio = settings.best_offer_min_ratio if has_best_offer else settings.negotiate_min_ratio

    if profit_at_ask >= settings.min_profit_eur and margin_at_ask >= settings.min_margin_pct:
        verdict = "BUY"
        final_target = min(ask_price, max(target_buy_price, hard_max_buy * 0.90))
    elif hard_max_buy >= ask_price * min_ratio and hard_max_buy >= 25:
        verdict = "NEGOTIATE"
        final_target = hard_max_buy
    else:
        verdict = "PASS"
        final_target = hard_max_buy

    # Deal-Score (0 bis 100) fuer schnelle Priorisierung im Dashboard & Push
    effective_profit = profit_at_ask if verdict == "BUY" else (resale - final_target - shipping - fees)
    effective_margin = margin_at_ask if verdict == "BUY" else (
        (effective_profit / final_target) * 100.0 if final_target > 0 else 0.0
    )

    score = 0
    if verdict == "BUY":
        score += 55
    elif verdict == "NEGOTIATE":
        score += 32
    else:
        score += 5

    # Gewinn- & Margen-Punkte
    score += min(25, max(0, int((effective_profit - 40) / 6)))
    score += min(15, max(0, int((effective_margin - 20) / 4)))

    # Zustands- & Verhandlungs-Boni
    cond_l = (condition_label or "").lower()
    if any(k in cond_l for k in ("new", "neu", "ovp", "open box")):
        score += 7
    if has_best_offer and verdict == "NEGOTIATE":
        score += 8

    # Risiko-Abzug
    risk_l = (risk_note or "").lower()
    if any(k in risk_l for k in ("fehlt", "ohne", "unklar", "pruefen", "prüfen", "alt", "gebrauchsspur")):
        score -= 6

    score = max(0, min(100, score))

    return {
        "est_resale_price": round(resale, 2),
        "est_profit": round(profit_at_ask, 2),
        "margin_pct": round(margin_at_ask, 2),
        "target_buy_price": round(final_target, 2),
        "verdict": verdict,
        "deal_score": score,
    }


def _call_gemini_json(client: Any, prompt: str) -> Dict[str, Any]:
    """Ruft Gemini mit einfachem Retry/Backoff auf und gibt geparstes JSON zurueck."""
    last_exc: Optional[Exception] = None
    for attempt in range(3):
        try:
            response = client.models.generate_content(
                model=settings.gemini_model,
                contents=prompt,
                config={"response_mime_type": "application/json"},
            )
            return json.loads(response.text)
        except Exception as exc:
            last_exc = exc
            msg = str(exc).lower()
            if any(code in msg for code in ("429", "503", "500", "resource_exhausted", "unavailable")):
                time.sleep(2.0 * (attempt + 1))
                continue
            raise
    if last_exc:
        raise last_exc
    return {}


def evaluate_reference_listing(
    client: Any,
    listing: Dict,
    candidate_refs: List[Dict],
) -> Dict[str, Any]:
    """Bewertet ein Inserat streng gegen die passenden Referenzartikel."""
    compact_refs = [
        {
            "brand": r.get("brand"),
            "model_code": r.get("model_code"),
            "product_name": r.get("product_name"),
            "avg_resale_price": float(r.get("avg_resale_price") or 0),
            "notes": r.get("notes", ""),
        }
        for r in candidate_refs
    ]
    prompt = f"""
Du bist ein sehr kritischer, technischer Ankaufs-Bewerter fuer Elektro-, KNX-, Smart-Home-, Messtechnik- und Profi-Werkzeug-Hardware (Handwerksmeister-Niveau).

Pruefe streng, ob dieses eBay-Inserat EINDEUTIG einem Artikel aus der Referenzliste entspricht.
Sortiere gnadenlos aus (`condition_ok: false` oder `matched_model_code: null`), wenn:
- es nur Zubehoer, ein Rahmen, eine Abdeckung, ein Kabel, ein Netzteil oder eine leere OVP ist
- es eine aeltere/schwaechere Generation ist (z. B. Siemens LOGO 0BA6/0BA7 statt 8.4, altes Modell statt Nachfolger)
- ein Defekt, Bastlerzustand, ungetestet oder fehlende Hauptkomponente erkennbar ist.

Inserat:
- Titel: {listing['title']}
- Details: {listing.get('description', '')}
- Gesamtpreis inkl. Einkaufsversand: {float(listing['price']):.2f} EUR

Referenzliste (JSON):
{json.dumps(compact_refs, ensure_ascii=False)}

Antworte ausschliesslich als valides JSON:
{{
  "matched_model_code": "exakter model_code aus der Referenzliste oder null",
  "condition_ok": true,
  "risk_note": "knapper technischer Hinweis zu Zustand/Zubehoer/Generation (max 1 Satz)",
  "target_buy_price": 150,
  "negotiation_msg": "kurze, menschliche Nachricht auf Deutsch ohne KI-Floskeln (max 3 Saetze, konkreter Preisvorschlag)",
  "listing_draft": "sachlicher Verkaufstext fuer Kleinanzeigen/eBay (Titel + 4 kurze Stichpunkte inkl. Fachpruefung & Lieferumfang)"
}}
"""
    return _call_gemini_json(client, prompt)


def evaluate_discovery_listing(
    client: Any,
    listing: Dict,
    refs: List[Dict],
) -> Dict[str, Any]:
    """
    Schatzsuche-Modus: Erkennt sowohl Treffer aus der Referenzliste als auch
    andere hochliquide Marken-Schnaeppchen (KNX, JUNG, MDT, Gira, Siemens, Fluke, Benning, Gossen Metrawatt, Loxone, Klauke, Knipex, SMA).
    """
    ref_codes = [f"{r.get('brand')} {r.get('model_code')} ({r.get('avg_resale_price')} EUR)" for r in refs[:40]]
    prompt = f"""
Du bist ein sehr konservativer Elektro-Reselling-Profi (Elektromeister).
Analysiere dieses Inserat aus der breiten Schatzsuche.

Regeln:
1. Pruefe zuerst, ob es exakt einem unserer Referenzartikel entspricht: {', '.join(ref_codes)}.
2. Wenn nicht, pruefe ob es ein hochwertiges, gefragtes Markenprodukt oder Marken-Konvolut aus Elektro/KNX/Smart-Home/Messtechnik/Werkzeug ist, das realistisch und schnell fuer mindestens 140 EUR gebraucht weiterverkauft werden kann.
3. Schaetze `est_resale_price` SEHR KONSERVATIV (realer verkaufter Gebrauchtpreis auf eBay/Kleinanzeigen, NIEMALS UVP/Listenpreis!). Wenn du den realen Marktpreis nicht sicher kennst oder das Teil unklar/Zubehoer/alt ist, setze `is_interesting: false`.

Inserat:
- Titel: {listing['title']}
- Details: {listing.get('description', '')}
- Gesamtpreis inkl. Einkaufsversand: {float(listing['price']):.2f} EUR

Antworte ausschliesslich als valides JSON:
{{
  "matched_model_code": "exakter model_code aus Referenzliste oder null",
  "is_interesting": true,
  "condition_ok": true,
  "est_resale_price": 260,
  "risk_note": "knapper technischer Risiko-/Vollstaendigkeitshinweis (max 1 Satz)",
  "target_buy_price": 160,
  "negotiation_msg": "kurze, freundliche Nachricht auf Deutsch (max 3 Saetze)",
  "listing_draft": "sachlicher Verkaufstext fuer Kleinanzeigen/eBay (Titel + 4 kurze Stichpunkte)"
}}
"""
    return _call_gemini_json(client, prompt)


def _insert_deal_row(sb: Any, row: Dict[str, Any]) -> Dict[str, Any]:
    """Speichert Deal-Zeile; faellt sauber auf V2-Spalten zurueck, falls SQL-Upgrade noch aussteht."""
    try:
        return sb.table("deals").insert(row).execute().data[0]
    except Exception as exc:
        if "column" in str(exc).lower() and "does not exist" in str(exc).lower():
            v2_keys = {
                "external_id", "source", "url", "title", "description", "ask_price",
                "matched_model_code", "est_resale_price", "est_profit", "margin_pct",
                "target_buy_price", "risk_note", "negotiation_msg", "listing_draft",
                "verdict", "status",
            }
            slim_row = {k: v for k, v in row.items() if k in v2_keys}
            return sb.table("deals").insert(slim_row).execute().data[0]
        raise


def process_listing(
    sb: Any,
    gemini_client: Any,
    listing: Dict,
    refs: List[Dict],
    refs_by_code: Dict[str, Dict],
    dry_run: bool = False,
) -> Dict[str, Any]:
    """
    Verarbeitet ein einzelnes Inserat.
    Gibt ein Status-Objekt zurueck: {'outcome': ..., 'gemini_used': bool, 'verdict': ...}
    """
    price = float(listing["price"])
    title = listing["title"]
    desc = listing.get("description", "")
    mode = listing.get("discovery_mode", "reference")
    has_best_offer = bool(listing.get("has_best_offer", False))

    # 1. Hard-Filter (0 KI-Kosten)
    bad_reason = hard_filter(title, desc, price)
    if bad_reason:
        print(f"  [FILTER] {price:.0f} EUR | {bad_reason} | {title[:65]}")
        return {"outcome": "filtered", "gemini_used": False}

    # 2. Preis-Schnellcheck fuer Referenz-Inserate (spart Gemini-Tokens!)
    hint_code = listing.get("hint_ref_code")
    hint_ref = refs_by_code.get(hint_code) if hint_code else None
    if mode == "reference" and hint_ref:
        ref_resale = float(hint_ref["avg_resale_price"])
        ref_ship = float(hint_ref.get("typical_shipping") or settings.default_shipping_eur)
        ref_fee = float(hint_ref.get("platform_fee_pct") or settings.default_fee_pct)
        hard_max = compute_hard_max_buy(ref_resale, ref_ship, ref_fee)
        min_ratio = settings.best_offer_min_ratio if has_best_offer else settings.negotiate_min_ratio
        max_viable_ask = (hard_max / min_ratio) if min_ratio > 0 else hard_max
        if price > max_viable_ask * 1.03:  # 3 % Puffer
            print(
                f"  [PRICE-SKIP] {price:.0f} EUR > max. sinnvoll {max_viable_ask:.0f} EUR "
                f"(Ref {hint_code}: {ref_resale:.0f} EUR) | {title[:55]}"
            )
            return {"outcome": "price_skip", "gemini_used": False}

    # 3. KI-Bewertung
    if mode == "reference" and hint_ref:
        # Uebergib Primaer-Ref + gleiche Marke fuer saubere Abgrenzung
        same_brand = [r for r in refs if (r.get("brand") or "").lower() == (hint_ref.get("brand") or "").lower()]
        eval_data = evaluate_reference_listing(gemini_client, listing, same_brand or [hint_ref])
    else:
        eval_data = evaluate_discovery_listing(gemini_client, listing, refs)

    if settings.gemini_delay_sec > 0:
        time.sleep(settings.gemini_delay_sec)

    def _save_ignored(reason: str) -> None:
        if dry_run or not settings.save_passed_deals:
            return
        _insert_deal_row(
            sb,
            {
                "external_id": str(listing["id"]),
                "source": listing.get("source", "ebay"),
                "url": listing["url"],
                "title": title,
                "description": desc[:1500],
                "ask_price": price,
                "matched_model_code": None,
                "est_resale_price": 0,
                "est_profit": 0,
                "margin_pct": 0,
                "target_buy_price": 0,
                "risk_note": reason[:300],
                "negotiation_msg": "",
                "listing_draft": "",
                "verdict": "PASS",
                "status": "ignored",
                "deal_score": 0,
                "buying_options": listing.get("buying_options", ""),
                "condition_label": listing.get("condition_label", ""),
                "discovery_mode": mode,
            },
        )

    if not eval_data or not eval_data.get("condition_ok"):
        note = (eval_data or {}).get("risk_note", "Zustand/Passung nicht OK")
        print(f"  [NO-MATCH] {price:.0f} EUR | {note[:55]} | {title[:55]}")
        _save_ignored(f"Ausgesiebt: {note}")
        return {"outcome": "no_match", "gemini_used": True}

    code = eval_data.get("matched_model_code")
    ref = refs_by_code.get(code) if code else None

    if ref:
        resale = float(ref["avg_resale_price"])
        shipping = float(ref.get("typical_shipping") or settings.default_shipping_eur)
        fee_pct = float(ref.get("platform_fee_pct") or settings.default_fee_pct)
        matched_code = ref["model_code"]
    elif mode == "discovery" and eval_data.get("is_interesting"):
        raw_resale = float(eval_data.get("est_resale_price") or 0)
        if raw_resale < 130:
            print(f"  [NO-MATCH] {price:.0f} EUR | Discovery-Wert zu niedrig ({raw_resale:.0f} EUR) | {title[:55]}")
            _save_ignored(f"Discovery-Marktwert zu niedrig ({raw_resale:.0f} EUR)")
            return {"outcome": "no_match", "gemini_used": True}
        # Sicherheitsabschlag auf KI-Schaetzung im offenen Modus
        resale = round(raw_resale * settings.discovery_safety_haircut, 2)
        shipping = settings.default_shipping_eur
        fee_pct = settings.default_fee_pct
        matched_code = None
    else:
        print(f"  [NO-MATCH] {price:.0f} EUR | Kein Referenz-Treffer | {title[:55]}")
        _save_ignored("Kein eindeutiger Referenz-Treffer")
        return {"outcome": "no_match", "gemini_used": True}

    # 4. Harte Kennzahlen & Deal-Score
    ai_target = float(eval_data.get("target_buy_price") or price)
    metrics = calculate_deal_metrics(
        ask_price=price,
        target_buy_price=ai_target,
        resale=resale,
        shipping=shipping,
        fee_pct=fee_pct,
        has_best_offer=has_best_offer,
        condition_label=listing.get("condition_label", ""),
        risk_note=eval_data.get("risk_note", ""),
    )

    verdict = metrics["verdict"]
    risk_note = eval_data.get("risk_note", "")

    # Verdachts-Bremse: < 35 % vom Ref-Wert ist oft Altgeraet, Zubehoer oder Defekt
    if verdict == "BUY" and resale > 0 and price < resale * 0.35:
        verdict = "NEGOTIATE"
        metrics["deal_score"] = min(metrics["deal_score"], 55)
        risk_note = (
            f"VERDACHT (< 35 % vom Ref-Wert) - Generation/Zubehoer/Defekt pruefen! "
            f"{risk_note}"
        ).strip()

    should_alert = verdict in ("BUY", "NEGOTIATE")

    print(
        f"  [{verdict}] Score {metrics['deal_score']}/100 | "
        f"EK {price:.0f} EUR -> VK {resale:.0f} EUR | "
        f"Gewinn {metrics['est_profit']:+.0f} EUR ({metrics['margin_pct']:.0f}%) | {title[:55]}"
    )

    row = {
        "external_id": str(listing["id"]),
        "source": listing.get("source", "ebay"),
        "url": listing["url"],
        "title": title,
        "description": desc[:1500],
        "ask_price": price,
        "matched_model_code": matched_code,
        "est_resale_price": metrics["est_resale_price"],
        "est_profit": metrics["est_profit"],
        "margin_pct": metrics["margin_pct"],
        "target_buy_price": metrics["target_buy_price"],
        "risk_note": risk_note,
        "negotiation_msg": eval_data.get("negotiation_msg", ""),
        "listing_draft": eval_data.get("listing_draft", ""),
        "verdict": verdict,
        "status": "alerted" if should_alert else "ignored",
        "deal_score": metrics["deal_score"],
        "buying_options": listing.get("buying_options", ""),
        "condition_label": listing.get("condition_label", ""),
        "discovery_mode": mode,
    }

    if dry_run:
        return {"outcome": verdict.lower(), "gemini_used": True, "row": row}

    if should_alert or settings.save_passed_deals:
        inserted = _insert_deal_row(sb, row)
        if should_alert:
            notify_top_deal(inserted)

    return {"outcome": verdict.lower(), "gemini_used": True}


def run_demo() -> None:
    print("=== DEMO-MODUS (Elektro-Reselling Agent V3) ===")
    refs = [
        {
            "brand": "JUNG",
            "model_code": "2224 WH",
            "product_name": "JUNG KNX Wetterstation Home 2224 WH",
            "avg_resale_price": 290.0,
            "typical_shipping": 7.0,
            "platform_fee_pct": 0.0,
        }
    ]
    demos = [
        {
            "title": "JUNG KNX Wetterstation Home 2224 WH neu aus Bauvorhaben",
            "description": "OVP geoeffnet, unbenutzt, Wandhalter dabei.",
            "price": 185.0,
            "has_best_offer": False,
            "condition_label": "New other",
        },
        {
            "title": "JUNG KNX Wetterstation Home 2224 WH gebraucht",
            "description": "Guter Zustand, Preisvorschlag moeglich.",
            "price": 245.0,
            "has_best_offer": True,
            "condition_label": "Used",
        },
        {
            "title": "Siemens LOGO 8.4 defekt fuer Bastler",
            "description": "Display bleibt dunkel.",
            "price": 40.0,
            "has_best_offer": False,
            "condition_label": "For parts",
        },
    ]
    for item in demos:
        bad = hard_filter(item["title"], item["description"], item["price"])
        if bad:
            print(f"[FILTER] {item['title']} -> {bad}")
            continue
        m = calculate_deal_metrics(
            ask_price=item["price"],
            target_buy_price=item["price"] - 20,
            resale=refs[0]["avg_resale_price"],
            shipping=refs[0]["typical_shipping"],
            fee_pct=refs[0]["platform_fee_pct"],
            has_best_offer=item["has_best_offer"],
            condition_label=item["condition_label"],
        )
        print(f"[DEMO] {item['title']} -> {m}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Elektro-Reselling Agent V3 (Pro Edition)")
    parser.add_argument("--demo", action="store_true", help="Lokaler Offline-Testlauf")
    parser.add_argument("--dry-run", action="store_true", help="Live scannen ohne DB-Insert & Push")
    parser.add_argument("--no-discovery", action="store_true", help="Schatzsuche fuer diesen Lauf deaktivieren")
    args = parser.parse_args()

    if args.demo:
        run_demo()
        return

    from google import genai
    from supabase import create_client
    from ebay_adapter import fetch_ebay_listings

    sb = create_client(settings.supabase_url, settings.supabase_key)

    # 1. Umlaufkapital-Deckel pruefen
    used_capital = get_working_capital_used(sb)
    if used_capital >= settings.max_working_capital_eur:
        print(
            f"[Budget-Deckel] Gebundenes Kapital ({used_capital:.2f} EUR) >= "
            f"Limit ({settings.max_working_capital_eur:.2f} EUR). Erst Abverkauf!"
        )
        return

    # 2. Aktive Referenzartikel & bekannte IDs in 2 schnellen Queries laden
    refs = sb.table("price_reference").select("*").execute().data or []
    active_refs = [r for r in refs if r.get("active") is not False]
    refs_by_code = {r["model_code"]: r for r in active_refs if r.get("model_code")}
    existing_ids = get_existing_external_ids(sb)

    # 3. eBay.de scannen (Referenz + optionale Schatzsuche)
    enable_disc = False if args.no_discovery else settings.enable_discovery
    listings, fetch_stats = fetch_ebay_listings(active_refs, enable_discovery=enable_disc)
    new_listings = [item for item in listings if str(item["id"]) not in existing_ids]

    print(
        f"[Worker V3] Aktiv: {len(active_refs)} Refs | "
        f"Queries: {fetch_stats['ref_queries']} Ref + {fetch_stats['discovery_queries']} Discovery | "
        f"Gefunden: {len(listings)} gesamt, {len(new_listings)} NEU | "
        f"Kapital: {used_capital:.0f}/{settings.max_working_capital_eur:.0f} EUR | "
        f"Modell: {settings.gemini_model}"
    )

    if not new_listings:
        print("[Worker V3] Keine neuen Inserate seit dem letzten Lauf.")
        return

    gemini_client = genai.Client(api_key=settings.gemini_api_key)
    counters = {"buy": 0, "negotiate": 0, "pass": 0, "filtered": 0, "price_skip": 0, "no_match": 0, "errors": 0}
    gemini_calls = 0

    for item in new_listings:
        if gemini_calls >= settings.max_gemini_calls_per_run:
            print(
                f"[Worker V3] Gemini-Tages/Lauf-Limit ({settings.max_gemini_calls_per_run}) erreicht - "
                f"Rest folgt im naechsten Lauf."
            )
            break
        try:
            res = process_listing(
                sb=sb,
                gemini_client=gemini_client,
                listing=item,
                refs=active_refs,
                refs_by_code=refs_by_code,
                dry_run=args.dry_run,
            )
            if res.get("gemini_used"):
                gemini_calls += 1
            out = res.get("outcome", "pass")
            counters[out] = counters.get(out, 0) + 1
        except Exception as exc:
            counters["errors"] += 1
            print(f"  [Fehler] Inserat {item.get('id')}: {exc}")

    print(
        f"[Worker V3 Fertig] Gemini-Calls: {gemini_calls} | "
        f"BUY: {counters['buy']} | NEGOTIATE: {counters['negotiate']} | PASS: {counters['pass']} | "
        f"Price-Skip: {counters['price_skip']} | Filter: {counters['filtered']} | "
        f"No-Match: {counters['no_match']} | Fehler: {counters['errors']}"
    )


if __name__ == "__main__":
    main()
