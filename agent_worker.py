import argparse
import json
from typing import Dict, List, Optional
from typing import Any

from config import settings
from notifier import notify_top_deal


def hard_filter(title: str, desc: str, price: float) -> bool:
    """Filtert offensichtliche Nieten ohne KI-Kosten sofort aus."""
    text = f"{title} {desc}".lower()
    if price <= 15.0:
        return False
    if any(bad in text for bad in settings.bad_words):
        return False
    return True


def get_working_capital_used(sb: Any) -> float:
    """Berechnet das aktuell im offenen Lager gebundene Kapital."""
    res = sb.table("inventory").select("buy_price").in_("status", ["in_stock", "listed"]).execute()
    return sum(float(row["buy_price"]) for row in (res.data or []))


def evaluate_with_gemini(title: str, desc: str, ask_price: float, ref_list: List[Dict]) -> Dict:
    """Bewertet das Inserat strukturiert ueber Gemini und liefert fertige Texte mit."""
    from google import genai
    client = genai.Client(api_key=settings.gemini_api_key)
    prompt = f"""
Du bist ein nuechterner, praeziser Ankaufs-Bewerter fuer Elektro- und Smart-Home-Hardware.
Analysiere das Inserat und pruefe, ob es eindeutig einem Artikel aus der Referenzliste entspricht.

Inserat:
- Titel: {title}
- Beschreibung: {desc}
- Angebotspreis: {ask_price:.2f} EUR

Referenzliste (JSON):
{json.dumps(ref_list, ensure_ascii=False)}

Antworte ausschliesslich als valides JSON mit genau diesen Feldern:
{{
  "matched_model_code": "exakter model_code aus der Referenzliste oder null",
  "condition_ok": true,
  "risk_note": "knapper technischer Hinweis auf fehlendes Zubehoer oder Risiko (max 1 Satz)",
  "target_buy_price": 150,
  "negotiation_msg": "kurze, freundliche Nachricht auf Deutsch ohne KI-Floskeln (max 3 Saetze)",
  "listing_draft": "sachlicher Verkaufstext fuer Kleinanzeigen/eBay (Titel + 4 kurze Stichpunkte)"
}}
"""
    response = client.models.generate_content(
        model=settings.gemini_model,
        contents=prompt,
        config={"response_mime_type": "application/json"},
    )
    return json.loads(response.text)


def calculate_deal_metrics(ask_price: float, target_buy_price: float, ref: Dict) -> Dict:
    """Berechnet Gewinn, Marge und Ampel-Urteil (BUY / NEGOTIATE / PASS)."""
    resale = float(ref["avg_resale_price"])
    shipping = float(ref.get("typical_shipping", 7.0))
    fee_pct = float(ref.get("platform_fee_pct", 0.0))
    fees = resale * (fee_pct / 100.0)

    profit_at_ask = resale - ask_price - shipping - fees
    margin_at_ask = (profit_at_ask / ask_price) * 100.0 if ask_price > 0 else 0.0

    # Maximal sinnvoller Einkaufspreis fuer >= MIN_PROFIT und >= MIN_MARGIN
    max_buy_for_profit = resale - shipping - fees - settings.min_profit_eur
    max_buy_for_margin = (resale - shipping - fees) / (1.0 + settings.min_margin_pct / 100.0)
    hard_max_buy = round(min(max_buy_for_profit, max_buy_for_margin), 0)

    if profit_at_ask >= settings.min_profit_eur and margin_at_ask >= settings.min_margin_pct:
        verdict = "BUY"
        final_target = min(ask_price, max(target_buy_price, hard_max_buy * 0.9))
    elif hard_max_buy >= ask_price * 0.72 and hard_max_buy > 20:
        # Mit realistischer Verhandlung (bis ca. 28 % unter VB) profitabel
        verdict = "NEGOTIATE"
        final_target = hard_max_buy
    else:
        verdict = "PASS"
        final_target = hard_max_buy

    return {
        "est_resale_price": round(resale, 2),
        "est_profit": round(profit_at_ask, 2),
        "margin_pct": round(margin_at_ask, 2),
        "target_buy_price": round(final_target, 2),
        "verdict": verdict,
    }


def process_listing(sb: Any, listing: Dict, refs: List[Dict], dry_run: bool = False) -> Optional[Dict]:
    # 1. Duplikat-Pruefung
    existing = sb.table("deals").select("id").eq("external_id", str(listing["id"])).execute()
    if existing.data:
        return None

    # 2. Hard-Filter
    price = float(listing["price"])
    if not hard_filter(listing["title"], listing.get("description", ""), price):
        return None

    # 3. KI-Bewertung
    eval_data = evaluate_with_gemini(
        listing["title"], listing.get("description", ""), price, refs
    )
    code = eval_data.get("matched_model_code")
    if not code or not eval_data.get("condition_ok"):
        return None

    ref = next((r for r in refs if r["model_code"] == code), None)
    if not ref:
        return None

    # 4. Harte Kennzahlen & Urteil
    metrics = calculate_deal_metrics(price, float(eval_data.get("target_buy_price", price)), ref)
    should_alert = metrics["verdict"] in ("BUY", "NEGOTIATE")

    row = {
        "external_id": str(listing["id"]),
        "source": listing.get("source", "kleinanzeigen"),
        "url": listing["url"],
        "title": listing["title"],
        "description": listing.get("description", "")[:1500],
        "ask_price": price,
        "matched_model_code": code,
        "est_resale_price": metrics["est_resale_price"],
        "est_profit": metrics["est_profit"],
        "margin_pct": metrics["margin_pct"],
        "target_buy_price": metrics["target_buy_price"],
        "risk_note": eval_data.get("risk_note", ""),
        "negotiation_msg": eval_data.get("negotiation_msg", ""),
        "listing_draft": eval_data.get("listing_draft", ""),
        "verdict": metrics["verdict"],
        "status": "alerted" if should_alert else "ignored",
    }

    if dry_run:
        print("[DRY-RUN] Bewertet:", json.dumps(row, ensure_ascii=False, indent=2))
        return row

    inserted = sb.table("deals").insert(row).execute().data[0]
    if should_alert:
        notify_top_deal(inserted, send_mail_too=(metrics["verdict"] == "BUY"))
    return inserted


def fetch_listings(refs: List[Dict]) -> List[Dict]:
    """
    Sammelt neue Inserate aus allen aktivierten Quellen:
    1) Offizielle eBay Developer Browse API (automatisch ueber alle Artikel in `price_reference`)
    2) Optional: eigener Kleinanzeigen-Adapter (z. B. Scrappa) hier ergaenzen
    """
    from ebay_adapter import fetch_ebay_listings

    listings: List[Dict] = []
    listings.extend(fetch_ebay_listings(refs))
    # Optional: listings.extend(fetch_kleinanzeigen_listings(refs))
    return listings


def demo_listings() -> List[Dict]:
    return [
        {
            "id": "demo-2224-wh-001",
            "source": "kleinanzeigen",
            "url": "https://www.kleinanzeigen.de/s-anzeige/demo-jung-2224-wh/123456",
            "title": "JUNG KNX Wetterstation Home 2224 WH neu aus Bauvorhaben",
            "description": "Uebrig geblieben aus Hausbau, OVP geoeffnet aber unbenutzt, Wandhalter dabei. VB 185 EUR.",
            "price": 185.0,
        },
        {
            "id": "demo-logo-002",
            "source": "kleinanzeigen",
            "url": "https://www.kleinanzeigen.de/s-anzeige/demo-logo-defekt/123457",
            "title": "Siemens LOGO 8.4 defekt fuer Bastler",
            "description": "Display bleibt dunkel, fuer Bastler.",
            "price": 40.0,
        },
    ]


def main():
    parser = argparse.ArgumentParser(description="Autonomer Elektro-Reselling-Agent (ohne Telegram)")
    parser.add_argument("--demo", action="store_true", help="Testlauf mit Beispiel-Inseraten (Dry-Run)")
    args = parser.parse_args()

    if args.demo:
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
        for item in demo_listings():
            if not hard_filter(item["title"], item["description"], item["price"]):
                print(f"[Hard-Filter] Aussortiert: {item['title']}")
                continue
            m = calculate_deal_metrics(item["price"], item["price"] - 15, refs[0])
            print(f"[Demo-Check] {item['title']} -> {m}")
        return

    from supabase import create_client
    sb = create_client(settings.supabase_url, settings.supabase_key)

    # Umlaufkapital-Deckel pruefen
    used_capital = get_working_capital_used(sb)
    if used_capital >= settings.max_working_capital_eur:
        print(
            f"[Budget-Deckel] Gebundenes Kapital ({used_capital:.2f} EUR) >= "
            f"Limit ({settings.max_working_capital_eur:.2f} EUR). Erst Abverkauf!"
        )
        return

    refs = sb.table("price_reference").select("*").execute().data or []
    listings = fetch_listings(refs)
    print(f"[Worker] Pruefe {len(listings)} Inserate gegen {len(refs)} Referenzartikel...")

    for item in listings:
        try:
            process_listing(sb, item, refs)
        except Exception as exc:
            print(f"[Fehler] Inserat {item.get('id')}: {exc}")


if __name__ == "__main__":
    main()
