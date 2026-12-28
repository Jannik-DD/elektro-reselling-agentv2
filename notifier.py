import html as html_lib
import smtplib
from datetime import datetime
from email.message import EmailMessage
from typing import Optional
from zoneinfo import ZoneInfo

import requests

from config import settings


def is_quiet_time(now_hour: Optional[int] = None) -> bool:
    """Prueft, ob gerade Nachtruhe (QUIET_HOURS in TIMEZONE) aktiv ist."""
    window = settings.parse_quiet_hours()
    if not window:
        return False
    start_h, end_h = window
    if now_hour is None:
        try:
            tz = ZoneInfo(settings.timezone)
            now_hour = datetime.now(tz).hour
        except Exception:
            now_hour = datetime.now().hour
    if start_h == end_h:
        return False
    if start_h < end_h:
        return start_h <= now_hour < end_h
    return now_hour >= start_h or now_hour < end_h


def send_ntfy(
    title: str,
    message: str,
    priority: str = "default",
    tags: str = "moneybag",
    click_url: Optional[str] = None,
    actions: Optional[str] = None,
    bypass_quiet: bool = False,
) -> bool:
    """Sendet eine direkte Push-Nachricht auf Android/iOS via ntfy.sh."""
    if not settings.ntfy_topic:
        print("[ntfy] NTFY_TOPIC nicht gesetzt - Push uebersprungen.")
        return False

    if not bypass_quiet and is_quiet_time():
        if settings.quiet_mode == "mute":
            print(f"[ntfy] Nachtruhe aktiv ({settings.quiet_hours}) - Push stumm unterdrueckt.")
            return False
        priority = "min"

    url = f"{settings.ntfy_server.rstrip('/')}/{settings.ntfy_topic}"
    safe_title = (
        title.replace("€", "EUR")
        .replace("ä", "ae")
        .replace("ö", "oe")
        .replace("ü", "ue")
        .replace("ß", "ss")
        .encode("ascii", errors="ignore")
        .decode("ascii")
    )
    headers = {
        "Title": safe_title[:120],
        "Priority": priority,
        "Tags": tags,
    }
    if settings.ntfy_token:
        headers["Authorization"] = f"Bearer {settings.ntfy_token}"
    if click_url:
        headers["Click"] = click_url
    if actions:
        headers["Actions"] = actions

    resp = requests.post(url, data=message.encode("utf-8"), headers=headers, timeout=15)
    resp.raise_for_status()
    return True


def send_email(subject: str, text_body: str, html_body: Optional[str] = None) -> bool:
    """Sendet E-Mail ueber Resend API oder Standard-SMTP (z. B. Gmail App-Passwort)."""
    if not settings.email_to:
        print("[email] EMAIL_TO nicht gesetzt - E-Mail uebersprungen.")
        return False

    if settings.resend_api_key and settings.email_from:
        payload = {
            "from": settings.email_from,
            "to": [settings.email_to],
            "subject": subject,
            "text": text_body,
        }
        if html_body:
            payload["html"] = html_body
        resp = requests.post(
            "https://api.resend.com/emails",
            headers={
                "Authorization": f"Bearer {settings.resend_api_key}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=15,
        )
        resp.raise_for_status()
        return True

    if settings.smtp_user and settings.smtp_pass:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = settings.email_from or settings.smtp_user
        msg["To"] = settings.email_to
        msg.set_content(text_body)
        if html_body:
            msg.add_alternative(html_body, subtype="html")
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=20) as server:
            server.starttls()
            server.login(settings.smtp_user, settings.smtp_pass)
            server.send_message(msg)
        return True

    print("[email] Weder RESEND_API_KEY noch SMTP_USER/SMTP_PASS gesetzt.")
    return False


def should_send_alert(deal: dict) -> bool:
    """V5 Gatekeeper: Nur saubere Deals oberhalb von MIN_ALERT_SCORE loesen einen Push/Mail aus."""
    verdict = str(deal.get("verdict", "PASS")).upper()
    if verdict not in settings.alert_on_verdicts:
        return False
    score = int(deal.get("deal_score") or 0)
    suspicious = bool(deal.get("suspicious_flag"))
    if suspicious and not settings.push_suspicious_deals:
        return False
    if verdict == "NEGOTIATE" and score < settings.min_alert_score:
        return False
    if verdict == "BUY" and (suspicious or str(deal.get("confidence") or "").lower() != "high"):
        return False
    return True


def notify_top_deal(deal: dict) -> bool:
    """Alarmiert nur bei streng freigegebenen Deals per ntfy-Push (+ ggf. E-Mail)."""
    if not should_send_alert(deal):
        return False
    verdict = str(deal.get("verdict", "PASS")).upper()
    verdict_label = "KAUFEN" if verdict == "BUY" else "VERHANDELN"
    profit = float(deal.get("est_profit") or 0)
    margin = float(deal.get("margin_pct") or 0)
    score = int(deal.get("deal_score") or 0)
    ask = float(deal.get("ask_price") or 0)
    target = float(deal.get("target_buy_price") or ask)
    resale = float(deal.get("est_resale_price") or 0)
    suspicious = bool(deal.get("suspicious_flag"))
    confidence = str(deal.get("confidence") or "").lower()
    details_ok = "Ja" if deal.get("item_details_loaded") else "Nur Titel"
    mode_tag = " [SCHATZSUCHE]" if deal.get("discovery_mode") == "discovery" else ""
    susp_tag = " [PRUEFEN!]" if suspicious else ""
    buying_opts = deal.get("buying_options") or ""

    title = f"[{verdict_label} {score}/100]{susp_tag} +{profit:.0f} EUR ({margin:.0f}%){mode_tag} - {deal['title'][:36]}"
    push_body = (
        f"{deal['title']}\n"
        f"Preis: {ask:.0f} EUR | Ziel-Gebot: {target:.0f} EUR\n"
        f"Sicherheits-VK: {resale:.0f} EUR | Gewinn: +{profit:.0f} EUR ({margin:.0f} %)\n"
        f"Details geladen: {details_ok} | Sicherheit: {confidence or '-'}\n"
        f"Kaufart: {buying_opts or 'Standard'} | Risiko: {deal.get('risk_note', '-')}\n\n"
        f"Nachricht:\n{deal.get('negotiation_msg', '')}"
    )

    action_parts = [f"view, Inserat oeffnen, {deal['url']}"]
    if settings.dashboard_url:
        action_parts.append(f"view, Dashboard, {settings.dashboard_url}")
    actions = "; ".join(action_parts)

    # Mega-Deal-Nachtruhe-Durchbruch NUR wenn nicht verdaechtig und hohe Sicherheit!
    is_mega = (
        verdict == "BUY"
        and profit >= settings.mega_deal_profit_eur
        and not suspicious
        and confidence != "low"
    )
    send_ntfy(
        title=title,
        message=push_body,
        priority="urgent" if is_mega else ("high" if verdict == "BUY" else ("low" if suspicious else "default")),
        tags="warning,mag" if suspicious else ("fire,euro" if is_mega else ("zap,euro" if verdict == "BUY" else "speech_balloon")),
        click_url=deal["url"],
        actions=actions,
        bypass_quiet=is_mega,
    )

    if verdict in settings.send_mail_on:
        esc = html_lib.escape
        dash_btn = (
            f' <a href="{esc(settings.dashboard_url)}" style="display:inline-block;padding:10px 16px;'
            f'background:#0f172a;color:#fff;text-decoration:none;border-radius:6px;margin-left:8px;">'
            f'Im Dashboard verbuchen</a>'
            if settings.dashboard_url
            else ""
        )
        warn_banner = (
            '<div style="background:#fef3c7;border:1px solid #f59e0b;color:#92400e;padding:10px 12px;'
            'border-radius:6px;margin-bottom:12px;"><b>Verdachts-Hinweis:</b> Preis/Sicherheit bitte '
            'vor dem Kauf genau auf Hardware-Generation, MPN und Lieferumfang pruefen!</div>'
            if (suspicious or confidence == "low")
            else ""
        )
        html = f"""
        <div style="font-family:Arial,sans-serif;max-width:620px;color:#0f172a;">
          <h2 style="margin:0 0 12px;">{esc(verdict_label)} (Score {score}/100){esc(mode_tag)}: {esc(deal['title'])}</h2>
          {warn_banner}
          <table style="border-collapse:collapse;width:100%;margin-bottom:14px;">
            <tr><td style="padding:6px 8px;border-bottom:1px solid #e2e8f0;"><b>Angebotspreis (inkl. Versand)</b></td><td style="padding:6px 8px;border-bottom:1px solid #e2e8f0;">{ask:.2f} EUR</td></tr>
            <tr><td style="padding:6px 8px;border-bottom:1px solid #e2e8f0;"><b>Ziel-Gegenangebot</b></td><td style="padding:6px 8px;border-bottom:1px solid #e2e8f0;">{target:.2f} EUR</td></tr>
            <tr><td style="padding:6px 8px;border-bottom:1px solid #e2e8f0;"><b>Sicherheits-Marktwert (nach Abschlag)</b></td><td style="padding:6px 8px;border-bottom:1px solid #e2e8f0;">{resale:.2f} EUR</td></tr>
            <tr><td style="padding:6px 8px;border-bottom:1px solid #e2e8f0;"><b>Geschaetzter Reingewinn</b></td><td style="padding:6px 8px;border-bottom:1px solid #e2e8f0;color:#15803d;"><b>+{profit:.2f} EUR ({margin:.1f} %)</b></td></tr>
            <tr><td style="padding:6px 8px;border-bottom:1px solid #e2e8f0;"><b>Netto nach 35 % Steuer</b></td><td style="padding:6px 8px;border-bottom:1px solid #e2e8f0;">+{profit * (1 - settings.tax_reserve_rate):.2f} EUR fuer ETF</td></tr>
            <tr><td style="padding:6px 8px;border-bottom:1px solid #e2e8f0;"><b>Details / Sicherheit / MPN</b></td><td style="padding:6px 8px;border-bottom:1px solid #e2e8f0;">{esc(details_ok)} | {esc(confidence or '-')} | {esc(deal.get('mpn') or '-')}</td></tr>
            <tr><td style="padding:6px 8px;border-bottom:1px solid #e2e8f0;"><b>Kaufart / Zustand</b></td><td style="padding:6px 8px;border-bottom:1px solid #e2e8f0;">{esc(buying_opts)} | {esc(deal.get('condition_label', '-'))}</td></tr>
            <tr><td style="padding:6px 8px;border-bottom:1px solid #e2e8f0;"><b>Risiko-Check</b></td><td style="padding:6px 8px;border-bottom:1px solid #e2e8f0;">{esc(deal.get('risk_note', '-'))}</td></tr>
          </table>
          <p style="margin:0 0 6px;"><b>Fertige Verhandlungsnachricht:</b></p>
          <pre style="background:#f8fafc;border:1px solid #cbd5e1;padding:10px;border-radius:6px;white-space:pre-wrap;">{esc(deal.get('negotiation_msg', ''))}</pre>
          <p style="margin:14px 0 6px;"><b>Verkaufstext-Entwurf:</b></p>
          <pre style="background:#f8fafc;border:1px solid #cbd5e1;padding:10px;border-radius:6px;white-space:pre-wrap;">{esc(deal.get('listing_draft', ''))}</pre>
          <p style="margin-top:16px;">
            <a href="{esc(deal['url'])}" style="display:inline-block;padding:10px 16px;background:#16a34a;color:#fff;text-decoration:none;border-radius:6px;">Inserat auf eBay oeffnen</a>{dash_btn}
          </p>
        </div>
        """
        send_email(
            subject=title,
            text_body=push_body + f"\n\nLink: {deal['url']}",
            html_body=html,
        )
    return True
