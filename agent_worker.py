import argparse
import json
import os
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from config import settings
from notifier import notify_top_deal

_RETRY_IN_RE = re.compile(r"retry\s+in\s+([0-9]+(?:\.[0-9]+)?)\s*s", re.I)
_BUNDLE_PREFIX_RE = re.compile(
    r"(?:\binkl\.?|\binklusive|\bincl\.?|\bmit|\bsamt|\bnebst|\+|&)\s*(?:[\wäöüß0-9\-/]+\s*){0,2}$",
    re.I,
)
_LAST_GEMINI_CALL_TS: float = 0.0


class GeminiRateLimitError(RuntimeError):
    """Signalisiert ein erschöpftes Gemini-Minuten/Tageskontingent (429)."""


def normalize_code(code: Optional[str]) -> str:
    """Normalisiert Modellcodes fuer robusten Abgleich (2096 00 == 209600, erhaelt .02/.03)."""
    if not code:
        return ""
    return re.sub(r"[\s_\-]+", "", str(code).strip().lower())


_NEG_PREFIX_RE = re.compile(
    r"(?:\bnicht\b|\bkein|\boh(?:ne)\b|\bfrei\s+von\b|\bkeinerlei\b|\bnie\b)\s*(?:[wäöüßa-z0-9\-]+\s+){0,2}$",
    re.I,
)
_NEG_SUFFIX_RE = re.compile(
    r"^\s*(?:[-–—:,]?\s*)(?:(?:sperre|lock|konto|account|aktivierung|fehler|modus|protection|passwort)\s*[-–—:,]?\s*){0,2}(?:entfernt|aufgehoben|deaktiviert|gelöscht|geloescht|zurückgesetzt|zurueckgesetzt|frei|nicht\s+vorhanden|ausgeschaltet|abgemeldet|raus|gelöst|geloest)\b",
    re.I,
)
_NEGATION_SAFE_TERMS = {
    "defekt", "teildefekt", "bastler", "kaputt", "wasserschaden", "brandschaden",
    "sturzschaden", "pixelfehler", "einbrennen", "burn-in", "bootloop", "fehlercode",
    "displaybruch", "displayriss", "glasbruch", "stick drift", "joy-con drift",
    "icloud", "aktivierungssperre", "frp", "blacklisted", "gesperrt", "wo ist aktiv",
    "find my aktiv", "ungetestet",
}


def _term_matches(term: str, text_lower: str, allow_negation_guard: bool = False) -> bool:
    """Prueft Begriffe wortgrenzen-sicher und ignoriert verneinte Aussagen ('nicht defekt', 'iCloud entfernt')."""
    t = term.strip().lower()
    if not t:
        return False
    if " " in t or "," in t:
        pattern = re.escape(t)
    else:
        pattern = rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])"
    for m in re.finditer(pattern, text_lower):
        if allow_negation_guard and t in _NEGATION_SAFE_TERMS:
            prefix = text_lower[max(0, m.start() - 32):m.start()]
            suffix = text_lower[m.end():min(len(text_lower), m.end() + 36)]
            if _NEG_PREFIX_RE.search(prefix) or _NEG_SUFFIX_RE.search(suffix):
                continue
        return True
    return False


def parse_exclude_words(raw: Optional[str]) -> List[str]:
    if not raw:
        return []
    return [part.strip().lower() for part in str(raw).split(",") if part.strip()]


def _standalone_title_match(term: str, title_lower: str) -> bool:
    """Prueft Zubehoer-Wort im Titel, ignoriert aber Bundle-Angaben wie 'inkl. Messleitung'."""
    t = term.strip().lower()
    if not t:
        return False
    pattern = rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])"
    for match in re.finditer(pattern, title_lower):
        prefix = title_lower[max(0, match.start() - 32):match.start()]
        if _BUNDLE_PREFIX_RE.search(prefix):
            continue
        return True
    return False


def hard_filter(
    title: str,
    desc: str,
    price: float,
    extra_excludes: Optional[List[str]] = None,
    check_title_accessories: bool = True,
) -> Optional[str]:
    """
    Prueft offensichtliche Ausschlusskriterien ohne KI-Kosten.
    - Eindeutige Zubehoer-Woerter werden nur im TITEL geprueft (kein Fehlfilter bei realen Lieferumfaengen).
    - Bundle-faehige Begriffe (Pruefspitze, Messleitung ...) schlagen nur ohne 'inkl./mit/+/&' an.
    Gibt None zurueck wenn OK, sonst den kurzen Ablehnungsgrund.
    """
    if price < settings.ebay_min_price_eur:
        return f"Preis {price:.0f} EUR < Minimum {settings.ebay_min_price_eur:.0f} EUR"

    if check_title_accessories:
        title_lower = (title or "").lower()
        for acc in settings.title_accessory_words:
            if _term_matches(acc, title_lower):
                return f"Titel-Zubehoer '{acc}'"
        for acc_sa in settings.standalone_accessory_words:
            if _standalone_title_match(acc_sa, title_lower):
                return f"Titel-Einzelzubehoer '{acc_sa}'"

    text_lower = f"{title} {desc}".lower()
    for bad in settings.bad_words:
        if _term_matches(bad, text_lower, allow_negation_guard=True):
            return f"Bad-Word '{bad}'"
    for ex in (extra_excludes or []):
        if _term_matches(ex, text_lower):
            return f"Ref-Sperrwort '{ex}'"
    return None


def get_working_capital_used(sb: Any) -> float:
    res = sb.table("inventory").select("buy_price").in_("status", ["in_stock", "listed"]).execute()
    return sum(float(row["buy_price"]) for row in (res.data or []))


def get_existing_external_ids(sb: Any) -> Set[str]:
    """Laedt alle bereits bekannten Inserats-IDs in Batches."""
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


def apply_resale_safety(raw_resale: float) -> float:
    """Zieht den globalen V5-Sicherheitsabschlag (Standard 8 % -> 0.92) vom Referenz-VK ab."""
    factor = max(0.5, min(1.0, settings.resale_safety_factor))
    return round(float(raw_resale) * factor, 2)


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
    confidence: str = "high",
    details_loaded: bool = True,
    discovery_mode: str = "reference",
) -> Dict[str, Any]:
    """Berechnet Gewinn, Marge, Ziel-Gebot, Verdachts-Bremse, Urteil und Score (0-100)."""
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

    effective_profit = profit_at_ask if verdict == "BUY" else (resale - final_target - shipping - fees)
    effective_margin = margin_at_ask if verdict == "BUY" else (
        (effective_profit / final_target) * 100.0 if final_target > 0 else 0.0
    )

    score = 55 if verdict == "BUY" else (32 if verdict == "NEGOTIATE" else 5)
    score += min(25, max(0, int((effective_profit - 40) / 6)))
    score += min(15, max(0, int((effective_margin - 20) / 4)))

    cond_l = (condition_label or "").lower()
    if any(k in cond_l for k in ("new", "neu", "ovp", "open box")):
        score += 7
    if has_best_offer and verdict == "NEGOTIATE":
        score += 8

    risk_l = (risk_note or "").lower()
    if any(k in risk_l for k in ("fehlt", "ohne", "unklar", "pruefen", "prüfen", "alt", "gebrauchsspur", "netzteil")):
        score -= 6

    suspicious_flag = False
    warnings: List[str] = []

    # V5 Verdachts-Bremse: < 45 % vom Sicherheits-VK = oft Fake, Sperre, Defekt oder Lockangebot!
    if verdict == "BUY" and resale > 0 and ask_price < resale * settings.suspicious_price_ratio:
        verdict = "NEGOTIATE"
        suspicious_flag = True
        score = min(score, 48)
        warnings.append(
            f"VERDACHT (< {int(settings.suspicious_price_ratio * 100)} % vom Sicherheits-VK) - "
            f"Fake/Sperre/Defekt/Vollstaendigkeit pruefen!"
        )

    # V5 Detail-Pflicht: Ohne geladene Artikeldetails kein BUY!
    if verdict == "BUY" and settings.require_item_details_for_buy and not details_loaded:
        verdict = "NEGOTIATE"
        suspicious_flag = True
        score = min(score, 55)
        warnings.append("Nur Titel geprueft (keine eBay-Details) - vor Kauf manuell pruefen!")

    # V5 Confidence-Pflicht: Nur 'high' darf BUY ausloesen ('medium' & 'low' werden gedeckelt!)
    conf_l = (confidence or "low").lower()
    if verdict == "BUY" and conf_l == "low" and not settings.allow_low_confidence_buy:
        verdict = "NEGOTIATE"
        suspicious_flag = True
        score = min(score, 46)
        warnings.append("KI-Sicherheit NIEDRIG - Modellvariante/Authentizitaet pruefen!")
    elif verdict == "BUY" and conf_l == "medium" and not settings.allow_medium_confidence_buy:
        verdict = "NEGOTIATE"
        score = min(score, 62)
        warnings.append("KI-Sicherheit MITTEL - vor Direktkauf Details/Zustand kurz pruefen.")

    # V5 Discovery-Sperre: Offene Schatzsuche darf kein direktes BUY ausloesen!
    if verdict == "BUY" and discovery_mode == "discovery" and not settings.allow_discovery_buy:
        verdict = "NEGOTIATE"
        score = min(score, 62)
        warnings.append("SCHATZSUCHE: Reale eBay-Verkaufspreise manuell gegenpruefen!")

    if conf_l == "low":
        score -= 12
    elif conf_l == "medium":
        score -= 4

    score = max(0, min(100, score))

    return {
        "est_resale_price": round(resale, 2),
        "est_profit": round(profit_at_ask, 2),
        "margin_pct": round(margin_at_ask, 2),
        "target_buy_price": round(final_target, 2),
        "verdict": verdict,
        "deal_score": score,
        "suspicious_flag": suspicious_flag,
        "warning_prefix": " ".join(warnings),
    }


def _call_gemini_json(client: Any, prompt: str) -> Dict[str, Any]:
    """Ruft Gemini mit intelligenter RPM-Taktung (kein totes Warten nach dem letzten Call) und 429-Retry auf."""
    global _LAST_GEMINI_CALL_TS
    if _LAST_GEMINI_CALL_TS > 0 and settings.gemini_delay_sec > 0:
        elapsed = time.monotonic() - _LAST_GEMINI_CALL_TS
        wait_gap = settings.gemini_delay_sec - elapsed
        if wait_gap > 0:
            time.sleep(wait_gap)

    last_exc: Optional[Exception] = None
    for attempt in range(2):
        try:
            response = client.models.generate_content(
                model=settings.gemini_model,
                contents=prompt,
                config={"response_mime_type": "application/json"},
            )
            _LAST_GEMINI_CALL_TS = time.monotonic()
            return json.loads(response.text)
        except Exception as exc:
            last_exc = exc
            msg = str(exc)
            msg_l = msg.lower()
            is_429 = "429" in msg_l or "resource_exhausted" in msg_l
            is_transient = any(code in msg_l for code in ("503", "500", "unavailable"))

            _LAST_GEMINI_CALL_TS = time.monotonic()
            if is_429:
                # Tageslimit nicht unnoetig warten!
                if "per day" in msg_l or "perday" in msg_l:
                    raise GeminiRateLimitError(f"Gemini Tageslimit erreicht: {msg[:180]}") from exc
                match = _RETRY_IN_RE.search(msg)
                wait_s = float(match.group(1)) + 2.0 if match else 18.0
                if attempt == 0 and wait_s <= settings.gemini_max_retry_wait_sec:
                    print(f"  [Gemini 429] Warte {wait_s:.0f}s vor erneutem Versuch...")
                    time.sleep(wait_s)
                    continue
                raise GeminiRateLimitError(f"Gemini Rate-Limit (429): {msg[:180]}") from exc

            if is_transient and attempt == 0:
                time.sleep(3.0)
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
    """Strenge V4-Bewertung inklusive Artikelbeschreibung, MPN & Generationen-Check."""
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
Du bist ein extrem strenger Ankaufs-Pruefer fuer KNX/Smart-Home/PV-Hardware UND gefragte Alltags-Elektronik (Konsolen, Audio, Netzwerk/NAS, Haushalt, Apple, Kameras/Drohnen).
Dein oberstes Ziel: KEINE Fehlkäufe! Lieber 5 gute Deals zu viel ablehnen als 1 Reinfall kaufen.

PRUEFE Titel, Zustandsbeschreibung, Artikelmerkmale (MPN/Speicher/Edition) UND Beschreibungstext gnadenlos.
Setze `condition_ok: false` oder `is_exact_generation: false`, wenn AUCH NUR EINER dieser Punkte zutrifft:
- es ist nur Zubehoer, ein Kabel, Netzteil (z. B. "12V 0,5A"), Rahmen/Abdeckung, Case/Ladecase, einzelner Kopfhoerer, Controller, Huelle, Aufsatz, Duese, Ersatzakku oder leere OVP
- es ist ein aelteres/anderes/guenstigeres Modell (z. B. alter SV-SERVER, HomeServer 3 statt HS4, LOGO 0BA0-0BA7 statt 8.3/8.4, Loxone Miniserver Gen. 1 statt Gen. 2, MDT SCN-IP000 statt SCN-IP100.03, Hue Sync Box 4K statt 8K, FRITZ!Box 7590 ohne AX statt 7690, Switch V1/V2/Lite statt OLED, PS5 Digital statt Disc, Steam Deck LCD statt OLED, Sonos Beam Gen 1 statt Gen 2, Meta Quest 2/3S statt Quest 3, Dyson V8/V10 statt V11/V15, iPad Air 4 statt M2, Garmin Fenix 6 statt 7)
- Hinweise auf Defekt, Teildefekt, Bastler, Displayriss, Kratzer im Display, Stick-Drift, Einbrennen, schwachen Akku (< 80%), fehlendes Netzteil/Hauptzubehoer oder ungetestet
- Hinweise auf Sperren (iCloud-Sperre, Wo-ist-Aktiv, Aktivierungssperre, Google FRP, Passwort vergessen, Blacklist, Provider-Branding/Leihgeraet bei FRITZ!Box/Router!)
- Hinweise auf Faelschung/Replik/Nachbau/1:1/unplausibel neu ohne Rechnung/Seriennummer (besonders bei Apple, Sony, Bose, Dyson, JBL!).
- Wenn genaue Variante/Generation, Lieferumfang oder Echtheit nicht klar belegt sind -> setze `confidence: "low"` oder `"medium"`, NIEMALS `"high"`!
- `confidence: "high"` darfst du NUR vergeben, wenn Modellvariante, einwandfreier Zustand, Vollstaendigkeit und fehlende Sperren im Inserat eindeutig erkennbar sind.

Inserat:
- Titel: {listing['title']}
- Details & Beschreibung:
{listing.get('description', '')}
- Gesamtpreis inkl. Einkaufsversand: {float(listing['price']):.2f} EUR

Referenzliste (JSON):
{json.dumps(compact_refs, ensure_ascii=False)}

Antworte ausschliesslich als valides JSON:
{{
  "matched_model_code": "exakter model_code aus der Referenzliste oder null",
  "is_exact_generation": true,
  "condition_ok": true,
  "confidence": "high",
  "risk_note": "knapper technischer Hinweis zu Generation/MPN/Zubehoer/Zustand (max 1 Satz)",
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
    """Strenger V4-Schatzsuche-Modus mit Detailbeschreibung & MPN-Check."""
    ref_codes = [f"{r.get('brand')} {r.get('model_code')} ({r.get('avg_resale_price')} EUR)" for r in refs[:80]]
    prompt = f"""
Du bist ein extrem konservativer Reselling-Profi fuer KNX/Smart Home/PV UND gefragte Alltags-Elektronik in Deutschland.
Analysiere dieses Inserat inklusive Beschreibung und Artikelmerkmalen.

Strenge Regeln:
1. Pruefe zuerst, ob es exakt einem unserer Referenzartikel entspricht: {', '.join(ref_codes)}.
2. Wenn nicht, pruefe ob es ein sehr gefragtes, gut weiterverkaeufliches Produkt fuer Bauherren oder Privatkunden ist (KNX/Smart Home: JUNG, MDT, Gira, ABB, Loxone, Philips Hue; PV/Wallbox: SMA, go-e; Alltag: AVM FRITZ!Box, Synology, Apple, Sony, Bose, Sonos, JBL, Nintendo, PlayStation, Steam Deck, Dyson, Roborock, DeLonghi, KitchenAid, DJI, GoPro, Garmin), das realistisch fuer mindestens {int(settings.min_discovery_resale_eur)} EUR gebraucht verkauft werden kann.
3. Sortiere rigoros aus (`condition_ok: false` oder `is_interesting: false`): Zubehoer, Einzelteile, Defekte, iCloud/FRP/Passwort-Sperren, Provider-Leihgeraete, Faelschungsverdacht, alte Generationen, unklare Konvolute sowie reine Fachbetrieb-Spezialgeraete (VDE-Pruefgeraete, Fluke/Benning/Gossen, Industriesteuerungen/Frequenzumrichter).
4. Schaetze `est_resale_price` SEHR KONSERVATIV (unteres Ende real verkaufter eBay.de-Gebrauchtpreise, NIEMALS Neupreis/UVP!). Wenn unsicher -> `is_interesting: false`.

Inserat:
- Titel: {listing['title']}
- Details & Beschreibung:
{listing.get('description', '')}
- Gesamtpreis inkl. Einkaufsversand: {float(listing['price']):.2f} EUR

Antworte ausschliesslich als valides JSON:
{{
  "matched_model_code": "exakter model_code aus Referenzliste oder null",
  "is_exact_generation": true,
  "is_interesting": true,
  "condition_ok": true,
  "confidence": "medium",
  "est_resale_price": 260,
  "risk_note": "knapper technischer Risiko-/Generations-/Vollstaendigkeitshinweis (max 1 Satz)",
  "target_buy_price": 160,
  "negotiation_msg": "kurze, freundliche Nachricht auf Deutsch (max 3 Saetze)",
  "listing_draft": "sachlicher Verkaufstext fuer Kleinanzeigen/eBay (Titel + 4 kurze Stichpunkte)"
}}
"""
    return _call_gemini_json(client, prompt)


def _insert_deal_row(sb: Any, row: Dict[str, Any]) -> Dict[str, Any]:
    """Speichert Deal-Zeile; faellt sauber auf V3/V2-Spalten zurueck, falls SQL-Upgrade noch aussteht."""
    try:
        return sb.table("deals").insert(row).execute().data[0]
    except Exception as exc:
        msg_l = str(exc).lower()
        if "column" in msg_l and "does not exist" in msg_l:
            v3_keys = {
                "external_id", "source", "url", "title", "description", "ask_price",
                "matched_model_code", "est_resale_price", "est_profit", "margin_pct",
                "target_buy_price", "risk_note", "negotiation_msg", "listing_draft",
                "verdict", "status", "deal_score", "buying_options", "condition_label",
                "discovery_mode",
            }
            try:
                return sb.table("deals").insert({k: v for k, v in row.items() if k in v3_keys}).execute().data[0]
            except Exception:
                v2_keys = v3_keys - {"deal_score", "buying_options", "condition_label", "discovery_mode"}
                return sb.table("deals").insert({k: v for k, v in row.items() if k in v2_keys}).execute().data[0]
        raise


def _record_agent_run(sb: Any, telemetry: Dict[str, Any]) -> None:
    """Speichert kompakte Lauf-Telemetrie in `agent_runs` (ignoriert fehlende Tabelle sauber)."""
    try:
        sb.table("agent_runs").insert(telemetry).execute()
    except Exception as exc:
        if "agent_runs" not in str(exc).lower() and "does not exist" not in str(exc).lower():
            print(f"[Telemetrie-Hinweis] agent_runs konnte nicht geschrieben werden: {exc}")


def _write_github_summary(telemetry: Dict[str, Any], highlights: List[str]) -> None:
    """Schreibt eine kompakte Uebersicht in das GitHub Actions Job Summary."""
    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    try:
        lines = [
            "### Elektro-Reselling Agent V5.1 — Lauf-Uebersicht",
            "",
            "| Kennzahl | Wert |",
            "| :--- | :--- |",
            f"| Status | `{telemetry['status']}` |",
            f"| Dauer | {telemetry['duration_sec']:.1f} s |",
            f"| Aktive Referenzen / Queries | {telemetry['refs_active']} Refs / {telemetry['queries_run']} Queries |",
            f"| Gefunden (Gesamt / NEU) | {telemetry['listings_total']} / {telemetry['listings_new']} |",
            f"| Detail-Abrufe (Beschreibung/MPN) | {telemetry['detail_calls']} |",
            f"| Gemini-Calls | {telemetry['gemini_calls']} |",
            f"| **BUY / NEGOTIATE** | **{telemetry['buy_count']} BUY / {telemetry['negotiate_count']} NEGOTIATE** |",
            f"| PASS / Price-Skip / Filter / No-Match | {telemetry['pass_count']} / {telemetry['price_skip_count']} / {telemetry['filter_count']} / {telemetry['no_match_count']} |",
            f"| Fehler / Rate-Limited | {telemetry['error_count']} / {telemetry['rate_limited']} |",
        ]
        if highlights:
            lines.extend(["", "#### Top-Funde in diesem Lauf"])
            lines.extend([f"- {h}" for h in highlights[:10]])
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except Exception:
        pass


def process_listing(
    sb: Any,
    ebay_client: Any,
    gemini_client: Any,
    listing: Dict,
    refs: List[Dict],
    refs_by_norm_code: Dict[str, Dict],
    detail_budget_left: int,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """
    Verarbeitet ein einzelnes Inserat in 5 Stufen:
      1. Titel-Hard-Filter (0 Kosten)
      2. Preis-Schnellcheck (0 Kosten, KEIN DB-Lock -> Preisstuerze werden spaeter erneut erkannt!)
      3. eBay Detail-Abruf (Beschreibung + Artikelmerkmale/MPN) + 2. Hard-Filter
      4. Gemini-Bewertung (mit MPN & Generationen-Pruefung)
      5. Harte Kalkulation + Verdachts-Bremse (< 45 % / low/medium confidence / Details) + Alert-Gatekeeper
    """
    price = float(listing["price"])
    title = listing["title"]
    desc = listing.get("description", "")
    mode = listing.get("discovery_mode", "reference")
    has_best_offer = bool(listing.get("has_best_offer", False))

    # Hint-Referenzen sammeln
    hint_codes = listing.get("hint_ref_codes") or ([listing["hint_ref_code"]] if listing.get("hint_ref_code") else [])
    hint_refs = [refs_by_norm_code[normalize_code(c)] for c in hint_codes if normalize_code(c) in refs_by_norm_code]
    primary_ref = hint_refs[0] if hint_refs else None

    # Ref-spezifische Sperrwoerter zusammenfuehren (nur bei eindeutigem Hint)
    ref_excludes: List[str] = []
    if len(hint_refs) == 1:
        ref_excludes = parse_exclude_words(hint_refs[0].get("exclude_words"))

    # 1. Titel-Hard-Filter (0 KI-Kosten)
    bad_reason = hard_filter(title, desc, price, extra_excludes=ref_excludes)
    if bad_reason:
        print(f"  [FILTER] {price:.0f} EUR | {bad_reason} | {title[:65]}")
        return {"outcome": "filtered", "gemini_used": False, "detail_used": False}

    # 2. Preis-Schnellcheck fuer Referenz-Inserate (untere & obere Grenze, KEIN DB-Lock)
    if mode == "reference" and hint_refs:
        best_max_ask = 0.0
        best_resale = 0.0
        best_code = ""
        lowest_min_ask = float("inf")
        min_ratio = settings.best_offer_min_ratio if has_best_offer else settings.negotiate_min_ratio
        for r in hint_refs:
            r_resale = apply_resale_safety(float(r["avg_resale_price"]))
            r_ship = float(r.get("typical_shipping") or settings.default_shipping_eur)
            r_fee = float(r.get("platform_fee_pct") or settings.default_fee_pct)
            h_max = compute_hard_max_buy(r_resale, r_ship, r_fee)
            m_ask = (h_max / min_ratio) if min_ratio > 0 else h_max
            if m_ask > best_max_ask:
                best_max_ask = m_ask
                best_resale = r_resale
                best_code = r["model_code"]
            raw_r = float(r["avg_resale_price"])
            if raw_r > 0:
                lowest_min_ask = min(
                    lowest_min_ask,
                    max(settings.ebay_min_price_eur, raw_r * settings.ebay_min_price_ratio),
                )
        if lowest_min_ask < float("inf") and price < lowest_min_ask:
            print(
                f"  [PRICE-SKIP] {price:.0f} EUR < Min. {lowest_min_ask:.0f} EUR "
                f"(Zubehoer-Schutz {int(settings.ebay_min_price_ratio * 100)}%) | {title[:55]}"
            )
            return {"outcome": "price_skip", "gemini_used": False, "detail_used": False}
        if price > best_max_ask * 1.03:
            print(
                f"  [PRICE-SKIP] {price:.0f} EUR > max. sinnvoll {best_max_ask:.0f} EUR "
                f"(Ref {best_code}: {best_resale:.0f} EUR) | {title[:55]}"
            )
            return {"outcome": "price_skip", "gemini_used": False, "detail_used": False}

    # 3. eBay Detail-Abruf (nur fuer echte Kandidaten!)
    detail_used = False
    if settings.fetch_item_details and detail_budget_left > 0 and ebay_client is not None:
        try:
            listing = ebay_client.get_item_details(listing)
            detail_used = bool(listing.get("item_details_loaded"))
            desc = listing.get("description", desc)
        except Exception as exc:
            print(f"  [Detail-Hinweis] {listing.get('id')}: {exc}")

    # Zweiter Hard-Filter auf voller Beschreibung & Artikelmerkmalen!
    if detail_used:
        full_text = listing.get("full_text_for_filter", desc)
        bad_reason_2 = hard_filter(title, full_text, price, extra_excludes=ref_excludes, check_title_accessories=False)
        if bad_reason_2:
            print(f"  [FILTER-DETAIL] {price:.0f} EUR | {bad_reason_2} | {title[:60]}")
            # Auch in deals als ignored sichern? Ja, sonst laden wir Details beim naechsten Mal wieder!
            if not dry_run and settings.save_passed_deals:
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
                        "risk_note": f"Detail-Filter: {bad_reason_2}",
                        "negotiation_msg": "",
                        "listing_draft": "",
                        "verdict": "PASS",
                        "status": "ignored",
                        "deal_score": 0,
                        "buying_options": listing.get("buying_options", ""),
                        "condition_label": listing.get("condition_label", ""),
                        "discovery_mode": mode,
                        "confidence": "",
                        "suspicious_flag": False,
                        "item_details_loaded": True,
                        "mpn": listing.get("mpn", ""),
                    },
                )
            return {"outcome": "filtered", "gemini_used": False, "detail_used": True}

    def _save_ignored(reason: str, confidence: str = "") -> None:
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
                "confidence": confidence,
                "suspicious_flag": False,
                "item_details_loaded": bool(listing.get("item_details_loaded")),
                "mpn": listing.get("mpn", ""),
            },
        )

    # 4. KI-Bewertung (mit sauberem Rate-Limit-Abstand)
    if mode == "reference" and primary_ref:
        brands = {(r.get("brand") or "").lower() for r in hint_refs}
        same_brand = [r for r in refs if (r.get("brand") or "").lower() in brands]
        eval_data = evaluate_reference_listing(gemini_client, listing, same_brand or hint_refs)
    else:
        eval_data = evaluate_discovery_listing(gemini_client, listing, refs)

    confidence = str((eval_data or {}).get("confidence") or "").lower()

    if not eval_data or not eval_data.get("condition_ok"):
        note = (eval_data or {}).get("risk_note", "Zustand/Passung nicht OK")
        print(f"  [NO-MATCH] {price:.0f} EUR | {note[:55]} | {title[:55]}")
        _save_ignored(f"Ausgesiebt: {note}", confidence=confidence)
        return {"outcome": "no_match", "gemini_used": True, "detail_used": detail_used}

    if eval_data.get("is_exact_generation") is False:
        note = eval_data.get("risk_note", "Falsche/veraltete Generation")
        print(f"  [NO-MATCH] {price:.0f} EUR | Generation: {note[:50]} | {title[:55]}")
        _save_ignored(f"Falsche Generation: {note}", confidence=confidence)
        return {"outcome": "no_match", "gemini_used": True, "detail_used": detail_used}

    raw_code = eval_data.get("matched_model_code")
    ref = refs_by_norm_code.get(normalize_code(raw_code)) if raw_code else None

    if ref:
        raw_resale = float(ref["avg_resale_price"])
        resale = apply_resale_safety(raw_resale)
        shipping = float(ref.get("typical_shipping") or settings.default_shipping_eur)
        fee_pct = float(ref.get("platform_fee_pct") or settings.default_fee_pct)
        matched_code = ref["model_code"]
    elif mode == "discovery" and eval_data.get("is_interesting"):
        raw_resale = float(eval_data.get("est_resale_price") or 0)
        if raw_resale < settings.min_discovery_resale_eur:
            print(f"  [NO-MATCH] {price:.0f} EUR | Discovery-Wert zu niedrig ({raw_resale:.0f} EUR) | {title[:55]}")
            _save_ignored(f"Discovery-Marktwert zu niedrig ({raw_resale:.0f} EUR)", confidence=confidence)
            return {"outcome": "no_match", "gemini_used": True, "detail_used": detail_used}
        resale = round(raw_resale * settings.discovery_safety_haircut, 2)
        shipping = settings.default_shipping_eur
        fee_pct = settings.default_fee_pct
        matched_code = None
    else:
        print(f"  [NO-MATCH] {price:.0f} EUR | Kein Referenz-Treffer ({raw_code}) | {title[:55]}")
        _save_ignored(f"Kein eindeutiger Referenz-Treffer ({raw_code})", confidence=confidence)
        return {"outcome": "no_match", "gemini_used": True, "detail_used": detail_used}

    # 5. Harte Kennzahlen, Verdachts-Bremse & Deal-Score
    ai_target = float(eval_data.get("target_buy_price") or price)
    risk_note = (eval_data.get("risk_note") or "").strip()
    metrics = calculate_deal_metrics(
        ask_price=price,
        target_buy_price=ai_target,
        resale=resale,
        shipping=shipping,
        fee_pct=fee_pct,
        has_best_offer=has_best_offer,
        condition_label=listing.get("condition_label", ""),
        risk_note=risk_note,
        confidence=confidence or "low",
        details_loaded=bool(listing.get("item_details_loaded")),
        discovery_mode=mode,
    )

    if metrics["warning_prefix"]:
        risk_note = f"{metrics['warning_prefix']} {risk_note}".strip()

    verdict = metrics["verdict"]
    is_candidate = verdict in ("BUY", "NEGOTIATE")
    susp_marker = " [VERDACHT]" if metrics["suspicious_flag"] else ""
    det_marker = "D" if detail_used else "T"

    from notifier import should_send_alert
    will_notify = should_send_alert({
        "verdict": verdict,
        "deal_score": metrics["deal_score"],
        "suspicious_flag": metrics["suspicious_flag"],
        "confidence": confidence or "low",
    })
    notify_tag = " [PUSH]" if will_notify else (" [STILL]" if is_candidate else "")

    summary_line = (
        f"[{verdict}{susp_marker}]{notify_tag} {det_marker} | Score {metrics['deal_score']}/100 | "
        f"EK {price:.0f} EUR -> SVK {resale:.0f} EUR | "
        f"Gewinn {metrics['est_profit']:+.0f} EUR ({metrics['margin_pct']:.0f}%) | {title[:55]}"
    )
    print("  " + summary_line)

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
        "risk_note": risk_note[:400],
        "negotiation_msg": eval_data.get("negotiation_msg", ""),
        "listing_draft": eval_data.get("listing_draft", ""),
        "verdict": verdict,
        "status": "alerted" if will_notify else ("review" if is_candidate else "ignored"),
        "deal_score": metrics["deal_score"],
        "buying_options": listing.get("buying_options", ""),
        "condition_label": listing.get("condition_label", ""),
        "discovery_mode": mode,
        "confidence": confidence or "medium",
        "suspicious_flag": metrics["suspicious_flag"],
        "item_details_loaded": bool(listing.get("item_details_loaded")),
        "mpn": listing.get("mpn", ""),
    }

    if dry_run:
        return {"outcome": verdict.lower(), "gemini_used": True, "detail_used": detail_used, "highlight": summary_line if is_candidate else None, "row": row}

    if is_candidate or settings.save_passed_deals:
        inserted = _insert_deal_row(sb, row)
        if will_notify:
            notify_top_deal(inserted)

    return {
        "outcome": verdict.lower(),
        "gemini_used": True,
        "detail_used": detail_used,
        "highlight": summary_line if is_candidate else None,
    }


def run_demo() -> None:
    print("=== DEMO-MODUS (Elektro-Reselling Agent V5.1 - KNX/Smart Home + Alltags-Elektronik) ===")
    demos = [
        ("PlayStation 5 Disc Edition inkl. Controller und Kabel", "Voll funktionsfaehig, nicht defekt, keine Sperre.", 220.0, False, "Used", "high", True, 340.0),
        ("Sony WH-1000XM5 Kopfhörer schwarz", "Nur Case / Ladecase leer", 45.0, False, "Used", "high", True, 215.0),
        ("Apple iPad 10. Gen 64GB WiFi", "iCloud-Sperre aktiv, Passwort vergessen", 140.0, False, "Used", "high", True, 260.0),
        ("Apple iPad 10. Gen 64GB WiFi", "Top Zustand, iCloud-Sperre entfernt, OVP.", 150.0, False, "Used", "medium", True, 260.0),
        ("Dyson V15 Detect Akkusauger komplett", "Sehr guenstig, nur heute!", 110.0, False, "Used", "high", True, 370.0),
        ("AVM FRITZ!Box 7690 Wi-Fi 7", "Nur Titel sichtbar", 125.0, False, "Used", "high", False, 230.0),
        ("Synology DiskStation DS224+ ohne HDD", "Voll funktionsfaehig, OVP, inkl. Netzteil.", 165.0, False, "Used", "high", True, 280.0),
        ("Sony WH-1000XM5 Bluetooth Kopfhörer", "Original, mit Tasche und Ladekabel, inkl. Handbuch.", 120.0, True, "Used", "high", True, 215.0),
        ("Gira X1 KNX Server 2096 00", "Werksreset durchgefuehrt, voll funktionsfaehig, nicht defekt.", 380.0, False, "Used", "high", True, 580.0),
        ("go-e Charger Gemini 11kW inkl. Wandhalterung", "Komplett mit Reset-Karte, voll funktionsfaehig.", 260.0, False, "Used", "high", True, 430.0),
        ("go-e Wandhalterung Gemini", "Ersatzhalterung ohne Wallbox.", 45.0, False, "New", "high", True, 430.0),
    ]
    for title, desc, price, best_offer, cond, conf, det, raw_resale in demos:
        bad = hard_filter(title, desc, price)
        if bad:
            print(f"[FILTER] {price:.0f} EUR | {bad} | {title}")
            continue
        safe_vk = apply_resale_safety(raw_resale)
        m = calculate_deal_metrics(price, price - 10, safe_vk, 7.0, 0.0, best_offer, cond, "", conf, details_loaded=det)
        print(f"[DEMO] {price:.0f} EUR -> SVK {safe_vk:.0f} EUR | {m['verdict']} (Score {m['deal_score']}, Verdacht={m['suspicious_flag']}) | {title}")
    # Normalize-Check
    assert normalize_code("2096 00") == normalize_code("209600")
    assert normalize_code("AKD-0401.02") != normalize_code("AKD-0401.03")
    print("[DEMO] Modellcode-Normalisierung OK.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Elektro-Reselling Agent V5.1 (Strict KNX + Mainstream Edition)")
    parser.add_argument("--demo", action="store_true", help="Lokaler Offline-Testlauf")
    parser.add_argument("--dry-run", action="store_true", help="Live scannen ohne DB-Insert & Push")
    parser.add_argument("--no-discovery", action="store_true", help="Schatzsuche fuer diesen Lauf deaktivieren")
    args = parser.parse_args()

    if args.demo:
        run_demo()
        return

    t_start = time.time()
    started_iso = datetime.now(timezone.utc).isoformat()

    from google import genai
    from supabase import create_client
    from ebay_adapter import EbayBrowseClient, fetch_ebay_listings

    sb = create_client(settings.supabase_url, settings.supabase_key)

    used_capital = get_working_capital_used(sb)
    if used_capital >= settings.max_working_capital_eur:
        print(
            f"[Budget-Deckel] Gebundenes Kapital ({used_capital:.2f} EUR) >= "
            f"Limit ({settings.max_working_capital_eur:.2f} EUR). Erst Abverkauf!"
        )
        return

    refs = sb.table("price_reference").select("*").execute().data or []
    active_refs = [r for r in refs if r.get("active") is not False and float(r.get("avg_resale_price") or 0) > 0]
    refs_by_norm_code = {normalize_code(r["model_code"]): r for r in active_refs if r.get("model_code")}
    existing_ids = get_existing_external_ids(sb)

    ebay_client = EbayBrowseClient()
    enable_disc = False if args.no_discovery else settings.enable_discovery
    listings, fetch_stats = fetch_ebay_listings(active_refs, enable_discovery=enable_disc, client=ebay_client)
    new_listings = [item for item in listings if str(item["id"]) not in existing_ids]

    # V5.1 Priorisierung: Realistische Top-Gewinn-Deals ZUERST statt billigstes Zubehoer!
    def _priority_key(item: Dict) -> Tuple[int, float]:
        price = float(item.get("price") or 0.0)
        if item.get("discovery_mode", "reference") == "reference":
            codes = item.get("hint_ref_codes") or (
                [item["hint_ref_code"]] if item.get("hint_ref_code") else []
            )
            h_refs = [
                refs_by_norm_code[normalize_code(c)]
                for c in codes
                if normalize_code(c) in refs_by_norm_code
            ]
            if h_refs:
                min_ratio = (
                    settings.best_offer_min_ratio
                    if item.get("has_best_offer")
                    else settings.negotiate_min_ratio
                )
                best_profit = None
                has_suspicious = False
                for r in h_refs:
                    resale = apply_resale_safety(float(r["avg_resale_price"]))
                    ship = float(r.get("typical_shipping") or settings.default_shipping_eur)
                    fee = float(r.get("platform_fee_pct") or settings.default_fee_pct)
                    h_max = compute_hard_max_buy(resale, ship, fee)
                    max_ask = (h_max / min_ratio) if min_ratio > 0 else h_max
                    raw_r = float(r["avg_resale_price"])
                    min_ask = max(settings.ebay_min_price_eur, raw_r * settings.ebay_min_price_ratio)
                    if min_ask <= price <= max_ask * 1.03:
                        if price >= resale * settings.suspicious_price_ratio:
                            prof = resale - price - ship - resale * (fee / 100.0)
                            if best_profit is None or prof > best_profit:
                                best_profit = prof
                        else:
                            has_suspicious = True
                if best_profit is not None:
                    return (0, -best_profit)  # 1. Realistische Deals mit hoechstem Gewinn zuerst
                if has_suspicious:
                    return (1, -price)        # 2. Verdaechtig billige (< 45 %) danach
                return (3, price)             # 3. Price-Skip-Kandidaten ganz ans Ende
        return (2, -price)                    # Discovery: hoeherwertige Artikel zuerst

    new_listings.sort(key=_priority_key)
    tier_counts = {0: 0, 1: 0, 2: 0, 3: 0}
    for _it in new_listings:
        tier_counts[_priority_key(_it)[0]] += 1

    print(
        f"[Worker V5.1] Aktiv: {len(active_refs)} Refs | "
        f"Queries: {fetch_stats['ref_queries']} Ref + {fetch_stats['discovery_queries']} Discovery "
        f"({fetch_stats['deduped_queries']} dedupliziert) | "
        f"Gefunden: {len(listings)} gesamt, {len(new_listings)} NEU | "
        f"Prio: {tier_counts[0]} Top-Ref, {tier_counts[1]} Verdacht, {tier_counts[2]} Discovery, {tier_counts[3]} Skip | "
        f"Min-Ratio: {int(settings.ebay_min_price_ratio * 100)}% | "
        f"Kapital: {used_capital:.0f}/{settings.max_working_capital_eur:.0f} EUR | "
        f"Modell: {settings.gemini_model} (Gap {settings.gemini_delay_sec}s, Limit {settings.max_gemini_calls_per_run})"
    )

    counters = {
        "buy": 0, "negotiate": 0, "pass": 0,
        "filtered": 0, "price_skip": 0, "no_match": 0, "errors": fetch_stats["errors"],
    }
    gemini_calls = 0
    detail_calls = 0
    rate_limited = False
    highlights: List[str] = []
    status_label = "ok"

    if new_listings:
        gemini_client = genai.Client(api_key=settings.gemini_api_key)
        for item in new_listings:
            if gemini_calls >= settings.max_gemini_calls_per_run:
                print(
                    f"[Worker V5.1] Gemini-Lauf-Limit ({settings.max_gemini_calls_per_run}) erreicht - "
                    f"Rest folgt im naechsten Lauf."
                )
                break
            try:
                res = process_listing(
                    sb=sb,
                    ebay_client=ebay_client,
                    gemini_client=gemini_client,
                    listing=item,
                    refs=active_refs,
                    refs_by_norm_code=refs_by_norm_code,
                    detail_budget_left=max(0, settings.item_detail_max_calls_per_run - detail_calls),
                    dry_run=args.dry_run,
                )
                if res.get("gemini_used"):
                    gemini_calls += 1
                if res.get("detail_used"):
                    detail_calls += 1
                if res.get("highlight"):
                    highlights.append(res["highlight"])
                out = res.get("outcome", "pass")
                counters[out] = counters.get(out, 0) + 1
            except GeminiRateLimitError as exc:
                rate_limited = True
                status_label = "rate_limited"
                print(f"  [STOP 429] {exc} - Lauf wird sauber beendet (naechster Lauf setzt fort).")
                break
            except Exception as exc:
                counters["errors"] += 1
                print(f"  [Fehler] Inserat {item.get('id')}: {exc}")
    else:
        print("[Worker V5.1] Keine neuen Inserate seit dem letzten Lauf.")

    duration_sec = round(time.time() - t_start, 2)
    print(
        f"[Worker V5.1 Fertig] Dauer: {duration_sec:.1f}s | Details: {detail_calls} | "
        f"Gemini-Calls: {gemini_calls} | BUY: {counters['buy']} | NEGOTIATE: {counters['negotiate']} | "
        f"PASS: {counters['pass']} | Price-Skip: {counters['price_skip']} | "
        f"Filter: {counters['filtered']} | No-Match: {counters['no_match']} | Fehler: {counters['errors']}"
    )

    telemetry = {
        "started_at": started_iso,
        "duration_sec": duration_sec,
        "refs_active": len(active_refs),
        "queries_run": fetch_stats["ref_queries"] + fetch_stats["discovery_queries"],
        "listings_total": len(listings),
        "listings_new": len(new_listings),
        "detail_calls": detail_calls,
        "gemini_calls": gemini_calls,
        "buy_count": counters["buy"],
        "negotiate_count": counters["negotiate"],
        "pass_count": counters["pass"],
        "price_skip_count": counters["price_skip"],
        "filter_count": counters["filtered"],
        "no_match_count": counters["no_match"],
        "error_count": counters["errors"],
        "rate_limited": rate_limited,
        "status": "dry_run" if args.dry_run else status_label,
    }

    if not args.dry_run:
        _record_agent_run(sb, telemetry)
    _write_github_summary(telemetry, highlights)


if __name__ == "__main__":
    main()
