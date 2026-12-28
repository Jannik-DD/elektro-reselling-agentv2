import argparse
import json
import os
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from config import settings
from llm_client import AIRateLimitError, LLMRouter
from notifier import notify_top_deal, should_send_alert

_BUNDLE_PREFIX_RE = re.compile(
    r"(?:\binkl\.?|\binklusive|\bincl\.?|\bmit|\bsamt|\bnebst|\+|&)\s*(?:[\wäöüß0-9\-/]+\s*){0,2}$",
    re.I,
)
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


def normalize_code(code: Optional[str]) -> str:
    """Normalisiert Modellcodes fuer robusten Abgleich (2096 00 == 209600, erhaelt .02/.03)."""
    if not code:
        return ""
    return re.sub(r"[\s_\-]+", "", str(code).strip().lower())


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
    """Prueft Zubehoer-Wort im Titel, ignoriert aber Bundle-Angaben wie 'inkl. Wandhalterung'."""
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
    - Bundle-faehige Begriffe schlagen nur ohne 'inkl./mit/+/&' an.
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

    if verdict == "BUY" and resale > 0 and ask_price < resale * settings.suspicious_price_ratio:
        verdict = "NEGOTIATE"
        suspicious_flag = True
        score = min(score, 48)
        warnings.append(
            f"VERDACHT (< {int(settings.suspicious_price_ratio * 100)} % vom Sicherheits-VK) - "
            f"Fake/Sperre/Defekt/Vollstaendigkeit pruefen!"
        )

    if verdict == "BUY" and settings.require_item_details_for_buy and not details_loaded:
        verdict = "NEGOTIATE"
        suspicious_flag = True
        score = min(score, 55)
        warnings.append("Nur Titel geprueft (keine eBay-Details) - vor Kauf manuell pruefen!")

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


def _build_batch_items_payload(batch: List[Dict]) -> List[Dict[str, Any]]:
    """Erstellt kompakte, gut lesbare Inserats-Objekte fuer einen Batch-Prompt."""
    max_c = max(250, settings.batch_desc_max_chars)
    items_payload: List[Dict[str, Any]] = []
    for idx, listing in enumerate(batch, start=1):
        desc = (listing.get("description") or "").strip()
        if len(desc) > max_c:
            desc = desc[:max_c].rsplit(" ", 1)[0] + "..."
        items_payload.append(
            {
                "item_id": str(idx),
                "title": listing["title"],
                "price_eur": round(float(listing["price"]), 2),
                "mpn": listing.get("mpn") or "",
                "details": desc,
            }
        )
    return items_payload


def _normalize_batch_response(payload: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Mappt die JSON-Antwort `{"results": [...]}` sauber auf `item_id -> dict`."""
    results = payload.get("results")
    if results is None and "items" in payload:
        results = payload.get("items")
    if isinstance(results, dict):
        # Falls ein Modell {"1": {...}, "2": {...}} liefert
        return {str(k): v for k, v in results.items() if isinstance(v, dict)}
    if not isinstance(results, list):
        return {}
    mapped: Dict[str, Dict[str, Any]] = {}
    for entry in results:
        if not isinstance(entry, dict):
            continue
        iid = entry.get("item_id")
        if iid is not None:
            mapped[str(iid).strip()] = entry
    return mapped


def evaluate_reference_batch(
    router: LLMRouter,
    batch: List[Dict],
    candidate_refs: List[Dict],
) -> Tuple[Dict[str, Dict[str, Any]], str]:
    """Bewertet bis zu 8 Referenz-Inserate in einem einzigen strengen KI-Call."""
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
    items_payload = _build_batch_items_payload(batch)
    prompt = f"""
Du bist ein extrem strenger Ankaufs-Pruefer fuer KNX/Smart-Home/PV-Hardware UND gefragte Alltags-Elektronik (Konsolen, Audio, Netzwerk/NAS, Haushalt, Apple, Kameras/Drohnen).
Dein oberstes Ziel: KEINE Fehlkäufe! Lieber 5 gute Deals zu viel ablehnen als 1 Reinfall kaufen.

Pruefe JEDES der {len(items_payload)} Inserate unabhaengig voneinander anhand von Titel, MPN, Zustandsbeschreibung, Artikelmerkmalen UND Beschreibungstext.
Setze `condition_ok: false` oder `is_exact_generation: false`, wenn AUCH NUR EINER dieser Punkte zutrifft:
- es ist nur Zubehoer, ein Kabel, Netzteil (z. B. "12V 0,5A"), Rahmen/Abdeckung, Case/Ladecase, einzelner Kopfhoerer, Controller, Huelle, Aufsatz, Duese, Ersatzakku oder leere OVP
- es ist ein aelteres/anderes/guenstigeres Modell (z. B. alter SV-SERVER, HomeServer 3 statt HS4, LOGO 0BA0-0BA7 statt 8.3/8.4, Loxone Gen. 1 statt Gen. 2, MDT SCN-IP000 statt SCN-IP100.03, Hue Sync Box 4K statt 8K, FRITZ!Box 7590 ohne AX statt 7690, Switch V1/V2/Lite statt OLED, PS5 Digital statt Disc, Steam Deck LCD statt OLED, Sonos Beam Gen 1 statt Gen 2, Meta Quest 2/3S statt Quest 3, Dyson V8/V10 statt V11/V15, iPad Air 4 statt M2, Garmin Fenix 6 statt 7)
- Hinweise auf Defekt, Teildefekt, Bastler, Displayriss, Kratzer im Display, Stick-Drift, Einbrennen, schwachen Akku (< 80%), fehlendes Netzteil/Hauptzubehoer oder ungetestet
- Hinweise auf Sperren (iCloud-Sperre, Wo-ist-Aktiv, Aktivierungssperre, Google FRP, Passwort vergessen, Blacklist, Provider-Branding/Leihgeraet bei FRITZ!Box/Router!)
- Hinweise auf Faelschung/Replik/Nachbau/1:1/unplausibel neu ohne Rechnung/Seriennummer (besonders bei Apple, Sony, Bose, Dyson, JBL!).
- Wenn genaue Variante/Generation, Lieferumfang oder Echtheit nicht klar belegt sind -> setze `confidence: "low"` oder `"medium"`, NIEMALS `"high"`!
- `confidence: "high"` darfst du NUR vergeben, wenn Modellvariante, einwandfreier Zustand, Vollstaendigkeit und fehlende Sperren im Inserat eindeutig erkennbar sind.
- Fuer abgelehnte Inserate (`condition_ok: false` oder `matched_model_code: null`) lasse `negotiation_msg` und `listing_draft` leer `""`.

Referenzliste (JSON):
{json.dumps(compact_refs, ensure_ascii=False)}

Zu pruefende Inserate (JSON):
{json.dumps(items_payload, ensure_ascii=False)}

Antworte ausschliesslich als valides JSON mit exakt einem Eintrag pro `item_id`:
{{
  "results": [
    {{
      "item_id": "1",
      "matched_model_code": "exakter model_code aus der Referenzliste oder null",
      "is_exact_generation": true,
      "condition_ok": true,
      "confidence": "high",
      "risk_note": "knapper technischer Hinweis (max 1 Satz)",
      "target_buy_price": 150,
      "negotiation_msg": "kurze, menschliche Nachricht auf Deutsch (max 3 Saetze, nur wenn condition_ok & matched)",
      "listing_draft": "sachlicher Verkaufstext (Titel + 4 kurze Stichpunkte, nur wenn condition_ok & matched)"
    }}
  ]
}}
"""
    raw_payload, provider = router.generate_json(prompt)
    return _normalize_batch_response(raw_payload), provider


def evaluate_discovery_batch(
    router: LLMRouter,
    batch: List[Dict],
    refs: List[Dict],
) -> Tuple[Dict[str, Dict[str, Any]], str]:
    """Bewertet bis zu 8 Schatzsuche-Inserate in einem einzigen strengen KI-Call."""
    ref_codes = [f"{r.get('brand')} {r.get('model_code')} ({r.get('avg_resale_price')} EUR)" for r in refs[:80]]
    items_payload = _build_batch_items_payload(batch)
    prompt = f"""
Du bist ein extrem konservativer Reselling-Profi fuer KNX/Smart Home/PV UND gefragte Alltags-Elektronik in Deutschland.
Analysiere JEDES der {len(items_payload)} Inserate unabhaengig anhand von Titel, MPN, Details und Beschreibung.

Strenge Regeln pro Inserat:
1. Pruefe zuerst, ob es exakt einem unserer Referenzartikel entspricht: {', '.join(ref_codes)}.
2. Wenn nicht, pruefe ob es ein sehr gefragtes, gut weiterverkaeufliches Produkt fuer Bauherren oder Privatkunden ist (KNX/Smart Home: JUNG, MDT, Gira, ABB, Loxone, Philips Hue; PV/Wallbox: SMA, go-e; Alltag: AVM FRITZ!Box, Synology, Apple, Sony, Bose, Sonos, JBL, Nintendo, PlayStation, Steam Deck, Dyson, Roborock, DeLonghi, KitchenAid, DJI, GoPro, Garmin), das realistisch fuer mindestens {int(settings.min_discovery_resale_eur)} EUR gebraucht verkauft werden kann.
3. Sortiere rigoros aus (`condition_ok: false` oder `is_interesting: false`): Zubehoer, Einzelteile, Defekte, iCloud/FRP/Passwort-Sperren, Provider-Leihgeraete, Faelschungsverdacht, alte Generationen, unklare Konvolute sowie reine Fachbetrieb-Spezialgeraete (VDE-Pruefgeraete, Fluke/Benning/Gossen, Industriesteuerungen/Frequenzumrichter).
4. Schaetze `est_resale_price` SEHR KONSERVATIV (unteres Ende real verkaufter eBay.de-Gebrauchtpreise, NIEMALS UVP!). Wenn unsicher -> `is_interesting: false`.
5. Fuer abgelehnte Inserate lasse `negotiation_msg` und `listing_draft` leer `""`.

Zu pruefende Inserate (JSON):
{json.dumps(items_payload, ensure_ascii=False)}

Antworte ausschliesslich als valides JSON mit exakt einem Eintrag pro `item_id`:
{{
  "results": [
    {{
      "item_id": "1",
      "matched_model_code": "exakter model_code aus Referenzliste oder null",
      "is_exact_generation": true,
      "is_interesting": true,
      "condition_ok": true,
      "confidence": "medium",
      "est_resale_price": 260,
      "risk_note": "knapper technischer Risiko-/Generationshinweis (max 1 Satz)",
      "target_buy_price": 160,
      "negotiation_msg": "kurze, freundliche Nachricht auf Deutsch (max 3 Saetze, nur wenn interessant)",
      "listing_draft": "sachlicher Verkaufstext (Titel + 4 kurze Stichpunkte, nur wenn interessant)"
    }}
  ]
}}
"""
    raw_payload, provider = router.generate_json(prompt)
    return _normalize_batch_response(raw_payload), provider


def _insert_deal_row(sb: Any, row: Dict[str, Any]) -> Dict[str, Any]:
    """Speichert eine Deal-Zeile (mit Fallback auf aeltere Spaltensets)."""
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


def _bulk_insert_ignored(sb: Any, rows: List[Dict[str, Any]]) -> None:
    """Speichert mehrere aussortierte Inserate in einem einzigen DB-Aufruf (ignoriert Duplikate)."""
    if not rows or sb is None:
        return
    chunk_size = 100
    for i in range(0, len(rows), chunk_size):
        chunk = rows[i : i + chunk_size]
        try:
            sb.table("deals").upsert(chunk, on_conflict="external_id", ignore_duplicates=True).execute()
        except Exception:
            for row in chunk:
                try:
                    _insert_deal_row(sb, row)
                except Exception:
                    pass


def _make_ignored_row(listing: Dict, reason: str, confidence: str = "") -> Dict[str, Any]:
    return {
        "external_id": str(listing["id"]),
        "source": listing.get("source", "ebay"),
        "url": listing["url"],
        "title": listing["title"],
        "description": (listing.get("description") or "")[:1500],
        "ask_price": float(listing["price"]),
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
        "discovery_mode": listing.get("discovery_mode", "reference"),
        "confidence": confidence,
        "suspicious_flag": False,
        "item_details_loaded": bool(listing.get("item_details_loaded")),
        "mpn": listing.get("mpn", ""),
    }


def _record_agent_run(sb: Any, telemetry: Dict[str, Any]) -> None:
    """Speichert kompakte Lauf-Telemetrie in `agent_runs`."""
    try:
        sb.table("agent_runs").insert(telemetry).execute()
    except Exception as exc:
        if "agent_runs" not in str(exc).lower() and "does not exist" not in str(exc).lower():
            print(f"[Telemetrie-Hinweis] agent_runs konnte nicht geschrieben werden: {exc}")


def _write_github_summary(telemetry: Dict[str, Any], ai_stats: Dict[str, Any], highlights: List[str]) -> None:
    """Schreibt eine kompakte Uebersicht in das GitHub Actions Job Summary."""
    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    try:
        models_str = ", ".join(ai_stats.get("models_used") or []) or "-"
        lines = [
            "### Elektro-Reselling Agent V5.2 — Lauf-Uebersicht",
            "",
            "| Kennzahl | Wert |",
            "| :--- | :--- |",
            f"| Status | `{telemetry['status']}` |",
            f"| Dauer | {telemetry['duration_sec']:.1f} s |",
            f"| Aktive Referenzen / Queries | {telemetry['refs_active']} Refs / {telemetry['queries_run']} Queries |",
            f"| Gefunden (Gesamt / NEU) | {telemetry['listings_total']} / {telemetry['listings_new']} |",
            f"| Detail-Abrufe (Beschreibung/MPN) | {telemetry['detail_calls']} |",
            f"| KI-Calls (Gemini / OpenRouter) | {telemetry['gemini_calls']} ges. ({ai_stats.get('gemini_calls', 0)} Gemini / {ai_stats.get('openrouter_calls', 0)} OpenRouter) |",
            f"| Verwendete Modelle | `{models_str}` |",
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


def get_hint_refs(listing: Dict, refs_by_norm_code: Dict[str, Dict]) -> List[Dict]:
    codes = listing.get("hint_ref_codes") or (
        [listing["hint_ref_code"]] if listing.get("hint_ref_code") else []
    )
    return [refs_by_norm_code[normalize_code(c)] for c in codes if normalize_code(c) in refs_by_norm_code]


def prefilter_listings(
    listings: List[Dict],
    refs_by_norm_code: Dict[str, Dict],
) -> Tuple[List[Dict], List[Dict], int]:
    """
    V5.2 Vorab-Bereinigung ueber ALLE neuen Inserate (0 KI-Kosten):
      - Titel-Hard-Filter -> `filtered_ignored_rows` (werden bulk-gespeichert -> Backlog schrumpft sofort!)
      - Preis-Schnellcheck -> `price_skip_count` (NICHT gespeichert -> Preisstuerze bleiben erkennbar!)
      - Uebrige -> `ai_candidates` (echte Kandidaten fuer Detail-Abruf + Batch-KI)
    """
    ai_candidates: List[Dict] = []
    filtered_ignored_rows: List[Dict] = []
    price_skip_count = 0

    for listing in listings:
        price = float(listing["price"])
        title = listing["title"]
        desc = listing.get("description", "")
        mode = listing.get("discovery_mode", "reference")
        has_best_offer = bool(listing.get("has_best_offer", False))
        hint_refs = get_hint_refs(listing, refs_by_norm_code)

        ref_excludes = parse_exclude_words(hint_refs[0].get("exclude_words")) if len(hint_refs) == 1 else []

        # 1. Titel-Hard-Filter
        bad_reason = hard_filter(title, desc, price, extra_excludes=ref_excludes)
        if bad_reason:
            filtered_ignored_rows.append(_make_ignored_row(listing, f"Titel-Filter: {bad_reason}"))
            continue

        # 2. Preis-Schnellcheck (nur fuer Referenz-Inserate; keine DB-Sperre!)
        if mode == "reference" and hint_refs:
            best_max_ask = 0.0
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
                raw_r = float(r["avg_resale_price"])
                if raw_r > 0:
                    lowest_min_ask = min(
                        lowest_min_ask,
                        max(settings.ebay_min_price_eur, raw_r * settings.ebay_min_price_ratio),
                    )
            if (lowest_min_ask < float("inf") and price < lowest_min_ask) or price > best_max_ask * 1.03:
                price_skip_count += 1
                continue

        ai_candidates.append(listing)

    return ai_candidates, filtered_ignored_rows, price_skip_count


def apply_eval_result(
    sb: Any,
    listing: Dict,
    eval_data: Optional[Dict[str, Any]],
    refs_by_norm_code: Dict[str, Dict],
    provider_tag: str,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Wendet die strengen V5.2-Regeln auf das KI-Ergebnis eines einzelnen Inserats an."""
    price = float(listing["price"])
    title = listing["title"]
    desc = listing.get("description", "")
    mode = listing.get("discovery_mode", "reference")
    has_best_offer = bool(listing.get("has_best_offer", False))
    detail_used = bool(listing.get("item_details_loaded"))

    confidence = str((eval_data or {}).get("confidence") or "").lower()

    if not eval_data or not eval_data.get("condition_ok"):
        note = (eval_data or {}).get("risk_note", "Zustand/Passung nicht OK")
        print(f"  [NO-MATCH|{provider_tag}] {price:.0f} EUR | {note[:55]} | {title[:52]}")
        return {
            "outcome": "no_match",
            "ignored_row": _make_ignored_row(listing, f"Ausgesiebt: {note}", confidence=confidence),
        }

    if eval_data.get("is_exact_generation") is False:
        note = eval_data.get("risk_note", "Falsche/veraltete Generation")
        print(f"  [NO-MATCH|{provider_tag}] {price:.0f} EUR | Generation: {note[:50]} | {title[:52]}")
        return {
            "outcome": "no_match",
            "ignored_row": _make_ignored_row(listing, f"Falsche Generation: {note}", confidence=confidence),
        }

    raw_code = eval_data.get("matched_model_code")
    ref = refs_by_norm_code.get(normalize_code(raw_code)) if raw_code else None

    if ref:
        resale = apply_resale_safety(float(ref["avg_resale_price"]))
        shipping = float(ref.get("typical_shipping") or settings.default_shipping_eur)
        fee_pct = float(ref.get("platform_fee_pct") or settings.default_fee_pct)
        matched_code = ref["model_code"]
    elif mode == "discovery" and eval_data.get("is_interesting"):
        raw_resale = float(eval_data.get("est_resale_price") or 0)
        if raw_resale < settings.min_discovery_resale_eur:
            print(f"  [NO-MATCH|{provider_tag}] {price:.0f} EUR | Discovery-Wert zu niedrig ({raw_resale:.0f} EUR) | {title[:52]}")
            return {
                "outcome": "no_match",
                "ignored_row": _make_ignored_row(
                    listing, f"Discovery-Marktwert zu niedrig ({raw_resale:.0f} EUR)", confidence=confidence
                ),
            }
        resale = round(raw_resale * settings.discovery_safety_haircut, 2)
        shipping = settings.default_shipping_eur
        fee_pct = settings.default_fee_pct
        matched_code = None
    else:
        print(f"  [NO-MATCH|{provider_tag}] {price:.0f} EUR | Kein Referenz-Treffer ({raw_code}) | {title[:52]}")
        return {
            "outcome": "no_match",
            "ignored_row": _make_ignored_row(
                listing, f"Kein eindeutiger Referenz-Treffer ({raw_code})", confidence=confidence
            ),
        }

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
        details_loaded=detail_used,
        discovery_mode=mode,
    )

    if metrics["warning_prefix"]:
        risk_note = f"{metrics['warning_prefix']} {risk_note}".strip()

    verdict = metrics["verdict"]
    is_candidate = verdict in ("BUY", "NEGOTIATE")
    susp_marker = " [VERDACHT]" if metrics["suspicious_flag"] else ""
    det_marker = "D" if detail_used else "T"

    will_notify = should_send_alert(
        {
            "verdict": verdict,
            "deal_score": metrics["deal_score"],
            "suspicious_flag": metrics["suspicious_flag"],
            "confidence": confidence or "low",
        }
    )
    notify_tag = " [PUSH]" if will_notify else (" [STILL]" if is_candidate else "")

    summary_line = (
        f"[{verdict}{susp_marker}|{provider_tag}]{notify_tag} {det_marker} | Score {metrics['deal_score']}/100 | "
        f"EK {price:.0f} EUR -> SVK {resale:.0f} EUR | "
        f"Gewinn {metrics['est_profit']:+.0f} EUR ({metrics['margin_pct']:.0f}%) | {title[:52]}"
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
        "item_details_loaded": detail_used,
        "mpn": listing.get("mpn", ""),
    }

    if dry_run:
        return {"outcome": verdict.lower(), "highlight": summary_line if is_candidate else None, "row": row}

    if not is_candidate:
        return {"outcome": "pass", "ignored_row": row}

    inserted = _insert_deal_row(sb, row)
    if will_notify:
        notify_top_deal(inserted)

    return {"outcome": verdict.lower(), "highlight": summary_line}


def run_demo() -> None:
    print("=== DEMO-MODUS (Elektro-Reselling Agent V5.2 - Batch + OpenRouter Fallback) ===")
    demos = [
        ("PlayStation 5 Disc Edition inkl. Controller und Kabel", "Voll funktionsfaehig, nicht defekt, keine Sperre.", 220.0, False, "Used", "high", True, 340.0),
        ("Sony WH-1000XM5 Kopfhörer schwarz", "Nur Case / Ladecase leer", 45.0, False, "Used", "high", True, 215.0),
        ("Apple iPad 10. Gen 64GB WiFi", "iCloud-Sperre aktiv, Passwort vergessen", 140.0, False, "Used", "high", True, 260.0),
        ("Apple iPad 10. Gen 64GB WiFi", "Top Zustand, iCloud-Sperre entfernt, OVP.", 150.0, False, "Used", "medium", True, 260.0),
        ("Dyson V15 Detect Akkusauger komplett", "Sehr guenstig, nur heute!", 110.0, False, "Used", "high", True, 370.0),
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
    assert normalize_code("2096 00") == normalize_code("209600")
    print("[DEMO] Modellcode-Normalisierung & Filter OK.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Elektro-Reselling Agent V5.2 (Batch + OpenRouter Fallback)")
    parser.add_argument("--demo", action="store_true", help="Lokaler Offline-Testlauf")
    parser.add_argument("--dry-run", action="store_true", help="Live scannen ohne DB-Insert & Push")
    parser.add_argument("--no-discovery", action="store_true", help="Schatzsuche fuer diesen Lauf deaktivieren")
    args = parser.parse_args()

    if args.demo:
        run_demo()
        return

    t_start = time.time()
    started_iso = datetime.now(timezone.utc).isoformat()

    from supabase import create_client
    from ebay_adapter import EbayBrowseClient, fetch_ebay_listings, fetch_item_details_batch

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

    # --- Phase 1: Komplette Vorab-Bereinigung (0 KI-Kosten) ---
    ai_candidates, title_filtered_rows, price_skip_count = prefilter_listings(new_listings, refs_by_norm_code)

    if title_filtered_rows and settings.save_filtered_titles and not args.dry_run:
        _bulk_insert_ignored(sb, title_filtered_rows)

    # Priorisierung der verbleibenden echten KI-Kandidaten
    def _priority_key(item: Dict) -> Tuple[int, float]:
        price = float(item.get("price") or 0.0)
        if item.get("discovery_mode", "reference") == "reference":
            h_refs = get_hint_refs(item, refs_by_norm_code)
            if h_refs:
                best_profit = None
                for r in h_refs:
                    resale = apply_resale_safety(float(r["avg_resale_price"]))
                    ship = float(r.get("typical_shipping") or settings.default_shipping_eur)
                    fee = float(r.get("platform_fee_pct") or settings.default_fee_pct)
                    if price >= resale * settings.suspicious_price_ratio:
                        prof = resale - price - ship - resale * (fee / 100.0)
                        if best_profit is None or prof > best_profit:
                            best_profit = prof
                if best_profit is not None:
                    return (0, -best_profit)  # 1. Realistische Ref-Deals mit hoechstem Gewinn
                return (1, -price)            # 2. Verdaechtig billige (< 45 %) danach
        return (2, -price)                    # 3. Discovery (hoeherwertige zuerst)

    ai_candidates.sort(key=_priority_key)
    tier_counts = {0: 0, 1: 0, 2: 0}
    for _it in ai_candidates:
        tier_counts[_priority_key(_it)[0]] += 1

    router = LLMRouter()
    print(
        f"[Worker V5.2] Aktiv: {len(active_refs)} Refs | "
        f"Queries: {fetch_stats['ref_queries']} Ref + {fetch_stats['discovery_queries']} Discovery "
        f"({fetch_stats['deduped_queries']} dedupliziert) | "
        f"Gefunden: {len(listings)} ges., {len(new_listings)} NEU -> "
        f"{len(ai_candidates)} KI-Kandidaten ({len(title_filtered_rows)} Titel-Filter, {price_skip_count} Price-Skip) | "
        f"Prio: {tier_counts[0]} Top-Ref, {tier_counts[1]} Verdacht, {tier_counts[2]} Discovery | "
        f"KI: {router.describe_mode()} | Batch: {settings.ai_batch_size} x max. {settings.max_ai_calls_per_run} Calls"
    )

    counters = {
        "buy": 0,
        "negotiate": 0,
        "pass": 0,
        "filtered": len(title_filtered_rows),
        "price_skip": price_skip_count,
        "no_match": 0,
        "errors": fetch_stats["errors"],
    }
    ai_calls = 0
    detail_calls = 0
    evaluated_items = 0
    rate_limited = False
    highlights: List[str] = []
    status_label = "ok"

    # --- Phase 2: Referenz-Batches, dann Discovery-Batches ---
    if ai_candidates:
        ref_queue = [it for it in ai_candidates if it.get("discovery_mode", "reference") == "reference"]
        disc_queue = [it for it in ai_candidates if it.get("discovery_mode", "reference") != "reference"]

        work_batches: List[Tuple[str, List[Dict]]] = []
        bs = settings.ai_batch_size
        for i in range(0, len(ref_queue), bs):
            work_batches.append(("reference", ref_queue[i : i + bs]))
        for i in range(0, len(disc_queue), bs):
            work_batches.append(("discovery", disc_queue[i : i + bs]))

        for mode, raw_batch in work_batches:
            if ai_calls >= settings.max_ai_calls_per_run:
                print(
                    f"[Worker V5.2] KI-Lauf-Limit ({settings.max_ai_calls_per_run} Batches = {evaluated_items} Inserate) "
                    f"erreicht - Rest folgt im naechsten Lauf."
                )
                break

            # 2a. Paralleler eBay-Detail-Abruf fuer den Batch
            det_budget = max(0, settings.item_detail_max_calls_per_run - detail_calls)
            if settings.fetch_item_details and det_budget > 0:
                to_load = raw_batch[:det_budget]
                rest_no_det = raw_batch[det_budget:]
                enriched_part, loaded_n = fetch_item_details_batch(
                    ebay_client, to_load, max_workers=settings.item_detail_max_workers
                )
                detail_calls += loaded_n
                batch = enriched_part + rest_no_det
            else:
                batch = raw_batch

            # 2b. Zweiter Hard-Filter auf den geladenen Beschreibungen (0 KI-Kosten!)
            clean_batch: List[Dict] = []
            detail_filtered_rows: List[Dict] = []
            for item in batch:
                if item.get("item_details_loaded"):
                    hint_refs = get_hint_refs(item, refs_by_norm_code)
                    ref_excludes = parse_exclude_words(hint_refs[0].get("exclude_words")) if len(hint_refs) == 1 else []
                    full_text = item.get("full_text_for_filter") or item.get("description") or ""
                    bad_2 = hard_filter(
                        item["title"],
                        full_text,
                        float(item["price"]),
                        extra_excludes=ref_excludes,
                        check_title_accessories=False,
                    )
                    if bad_2:
                        print(f"  [FILTER-DETAIL] {float(item['price']):.0f} EUR | {bad_2} | {item['title'][:58]}")
                        detail_filtered_rows.append(_make_ignored_row(item, f"Detail-Filter: {bad_2}"))
                        counters["filtered"] += 1
                        continue
                clean_batch.append(item)

            if detail_filtered_rows and settings.save_passed_deals and not args.dry_run:
                _bulk_insert_ignored(sb, detail_filtered_rows)

            if not clean_batch:
                continue

            # 2c. Ein KI-Batch-Aufruf fuer bis zu AI_BATCH_SIZE Inserate
            try:
                if mode == "reference":
                    batch_brands = set()
                    batch_hint_refs: List[Dict] = []
                    for it in clean_batch:
                        for hr in get_hint_refs(it, refs_by_norm_code):
                            batch_brands.add((hr.get("brand") or "").lower())
                            batch_hint_refs.append(hr)
                    same_brand_refs = [r for r in active_refs if (r.get("brand") or "").lower() in batch_brands]
                    eval_map, provider = evaluate_reference_batch(
                        router, clean_batch, same_brand_refs or batch_hint_refs or active_refs
                    )
                else:
                    eval_map, provider = evaluate_discovery_batch(router, clean_batch, active_refs)

                ai_calls += 1
                prov_short = "GEM" if provider == "gemini" else "OR"

                # 2d. Ergebnisse anwenden & Ignored-Rows gebuendelt speichern
                batch_ignored_rows: List[Dict] = []
                for idx, item in enumerate(clean_batch, start=1):
                    evaluated_items += 1
                    ev = eval_map.get(str(idx))
                    if ev is None:
                        counters["errors"] += 1
                        print(f"  [Batch-Luecke|{prov_short}] item_id={idx} fehlte in KI-Antwort -> naechster Lauf | {item['title'][:50]}")
                        continue
                    res = apply_eval_result(
                        sb=sb,
                        listing=item,
                        eval_data=ev,
                        refs_by_norm_code=refs_by_norm_code,
                        provider_tag=prov_short,
                        dry_run=args.dry_run,
                    )
                    out = res.get("outcome", "pass")
                    counters[out] = counters.get(out, 0) + 1
                    if res.get("highlight"):
                        highlights.append(res["highlight"])
                    if res.get("ignored_row"):
                        batch_ignored_rows.append(res["ignored_row"])

                if batch_ignored_rows and settings.save_passed_deals and not args.dry_run:
                    _bulk_insert_ignored(sb, batch_ignored_rows)

            except AIRateLimitError as exc:
                rate_limited = True
                status_label = "rate_limited"
                print(f"  [STOP LIMIT] {exc} - Lauf wird sauber beendet (naechster Lauf setzt fort).")
                break
            except Exception as exc:
                counters["errors"] += 1
                print(f"  [Batch-Fehler] {mode}-Batch ({len(clean_batch)} Inserate): {exc}")
    else:
        print("[Worker V5.2] Keine neuen KI-Kandidaten nach Vorab-Filter.")

    if status_label == "ok" and router.stats["openrouter_calls"] > 0:
        status_label = "ok_openrouter"

    duration_sec = round(time.time() - t_start, 2)
    print(
        f"[Worker V5.2 Fertig] Dauer: {duration_sec:.1f}s | Details: {detail_calls} | "
        f"KI-Calls: {ai_calls} (Gem:{router.stats['gemini_calls']}/OR:{router.stats['openrouter_calls']}) | "
        f"Bewertet: {evaluated_items} | BUY: {counters['buy']} | NEGOTIATE: {counters['negotiate']} | "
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
        "gemini_calls": ai_calls,  # Gesamt-KI-Calls (kompatibel mit agent_runs-Schema)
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
    _write_github_summary(telemetry, router.stats, highlights)


if __name__ == "__main__":
    main()
