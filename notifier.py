import smtplib
from email.message import EmailMessage
from typing import Optional
import requests
from config import settings


def send_ntfy(
    title: str,
    message: str,
    priority: str = "default",
    tags: str = "moneybag",
    click_url: Optional[str] = None,
    actions: Optional[str] = None,
) -> bool:
    """Sendet eine direkte Push-Nachricht auf Android/iOS via ntfy.sh (ohne Telegram)."""
    if not settings.ntfy_topic:
        print("[ntfy] NTFY_TOPIC nicht gesetzt - Push uebersprungen.")
        return False

    url = f"{settings.ntfy_server.rstrip('/')}/{settings.ntfy_topic}"
    headers = {
        "Title": title.encode("utf-8").decode("latin-1", errors="ignore"),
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
    """Sendet E-Mail ueber Resend API (bevorzugt) oder Standard-SMTP (z. B. Gmail App-Passwort)."""
    if not settings.email_to:
        print("[email] EMAIL_TO nicht gesetzt - E-Mail uebersprungen.")
        return False

    # Option A: Resend API (sehr zuverlaessig auf Railway)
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

    # Option B: Standard-SMTP (z. B. Gmail mit 16-stelligem App-Passwort)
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


def notify_top_deal(deal: dict, send_mail_too: bool = True) -> None:
    """Alarmiert sofort per ntfy-Push (+ optional E-Mail) bei einem Deal ueber Mindestmarge."""
    verdict_label = "KAUFEN" if deal["verdict"] == "BUY" else "VERHANDELN"
    profit = float(deal["est_profit"])
    margin = float(deal["margin_pct"])

    title = f"[{verdict_label}] +{profit:.0f} EUR ({margin:.0f}%) - {deal['title'][:45]}"
    push_body = (
        f"Preis: {deal['ask_price']:.0f} EUR | Ziel-Gebot: {deal['target_buy_price']:.0f} EUR\n"
        f"Marktwert: {deal['est_resale_price']:.0f} EUR | Gewinn: +{profit:.0f} EUR\n"
        f"Hinweis: {deal['risk_note']}\n\n"
        f"Nachricht zum Kopieren:\n{deal['negotiation_msg']}"
    )
    actions = (
        f"view, Inserat oeffnen, {deal['url']}; "
        f"view, Dashboard, {settings.dashboard_url}"
    )

    send_ntfy(
        title=title,
        message=push_body,
        priority="high" if deal["verdict"] == "BUY" else "default",
        tags="zap,euro" if deal["verdict"] == "BUY" else "speech_balloon",
        click_url=deal["url"],
        actions=actions,
    )

    if send_mail_too:
        html = f"""
        <div style="font-family: system-ui, -apple-system, sans-serif; max-width: 620px; color: #111;">
          <h2 style="margin: 0 0 8px;">{verdict_label}: {deal['title']}</h2>
          <table style="border-collapse: collapse; width: 100%; margin: 12px 0; font-size: 14px;">
            <tr><td style="padding: 6px; border-bottom: 1px solid #ddd;"><b>Angebotspreis</b></td><td style="padding: 6px; border-bottom: 1px solid #ddd;">{deal['ask_price']:.2f} EUR</td></tr>
            <tr><td style="padding: 6px; border-bottom: 1px solid #ddd;"><b>Ziel-Gegenangebot</b></td><td style="padding: 6px; border-bottom: 1px solid #ddd;">{deal['target_buy_price']:.2f} EUR</td></tr>
            <tr><td style="padding: 6px; border-bottom: 1px solid #ddd;"><b>Ref.-Verkaufspreis</b></td><td style="padding: 6px; border-bottom: 1px solid #ddd;">{deal['est_resale_price']:.2f} EUR</td></tr>
            <tr><td style="padding: 6px; border-bottom: 1px solid #ddd;"><b>Geschaetzter Gewinn</b></td><td style="padding: 6px; border-bottom: 1px solid #ddd; color: #0a7b34;"><b>+{profit:.2f} EUR ({margin:.1f} %)</b></td></tr>
            <tr><td style="padding: 6px; border-bottom: 1px solid #ddd;"><b>Risiko-Check</b></td><td style="padding: 6px; border-bottom: 1px solid #ddd;">{deal['risk_note']}</td></tr>
          </table>
          <p><b>Fertige Verhandlungsnachricht:</b></p>
          <pre style="background: #f4f5f7; padding: 12px; border-radius: 6px; white-space: pre-wrap;">{deal['negotiation_msg']}</pre>
          <p>
            <a href="{deal['url']}" style="display:inline-block;padding:10px 16px;background:#111;color:#fff;text-decoration:none;border-radius:4px;">Inserat oeffnen</a>
            <a href="{settings.dashboard_url}" style="display:inline-block;padding:10px 16px;background:#e5e7eb;color:#111;text-decoration:none;border-radius:4px;margin-left:8px;">Im Dashboard verbuchen</a>
          </p>
        </div>
        """
        send_email(subject=title, text_body=push_body + f"\n\nLink: {deal['url']}", html_body=html)
