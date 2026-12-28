from datetime import date, datetime, timedelta, timezone

from config import settings
from notifier import send_email, send_ntfy


def build_sunday_report() -> tuple[str, str]:
    from supabase import create_client

    sb = create_client(settings.supabase_url, settings.supabase_key)
    today = date.today()
    week_ago = today - timedelta(days=7)
    week_ago_iso = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    month_start = today.replace(day=1)

    sold_month = (
        sb.table("inventory")
        .select("*")
        .eq("status", "sold")
        .gte("sell_date", month_start.isoformat())
        .execute()
        .data
        or []
    )
    sold_week = [
        r for r in sold_month if r.get("sell_date") and r["sell_date"] >= week_ago.isoformat()
    ]

    week_profit = sum(float(r.get("net_profit") or 0) for r in sold_week)
    week_tax = sum(float(r.get("tax_reserve") or 0) for r in sold_week)
    week_etf = week_profit - week_tax

    month_profit = sum(float(r.get("net_profit") or 0) for r in sold_month)
    month_tax = sum(float(r.get("tax_reserve") or 0) for r in sold_month)
    month_etf = month_profit - month_tax

    open_items = (
        sb.table("inventory")
        .select("*")
        .in_("status", ["in_stock", "listed"])
        .execute()
        .data
        or []
    )
    capital_bound = sum(float(r.get("buy_price") or 0) for r in open_items)
    capital_free = max(0.0, settings.max_working_capital_eur - capital_bound)

    slow_movers = []
    for item in open_items:
        buy_dt = date.fromisoformat(item["buy_date"])
        days = (today - buy_dt).days
        if days >= settings.slow_mover_days:
            buy_p = float(item["buy_price"])
            slow_movers.append((item["item_name"], days, buy_p, round(buy_p * 1.15, 0)))

    recent_deals = (
        sb.table("deals")
        .select("title,verdict,status,deal_score,est_profit,suspicious_flag")
        .gte("created_at", week_ago_iso)
        .execute()
        .data
        or []
    )
    buy_cnt = sum(1 for d in recent_deals if d.get("verdict") == "BUY")
    neg_cnt = sum(1 for d in recent_deals if d.get("verdict") == "NEGOTIATE")
    susp_cnt = sum(1 for d in recent_deals if d.get("suspicious_flag"))
    alerted_cnt = sum(1 for d in recent_deals if d.get("status") == "alerted")

    top_open = sorted(
        [
            d for d in recent_deals
            if d.get("verdict") in ("BUY", "NEGOTIATE") and d.get("status") not in ("ignored", "bought")
        ],
        key=lambda x: (int(x.get("deal_score") or 0), float(x.get("est_profit") or 0)),
        reverse=True,
    )[:3]

    refs = sb.table("price_reference").select("active,avg_resale_price").execute().data or []
    active_ref_cnt = sum(1 for r in refs if r.get("active") is not False and float(r.get("avg_resale_price") or 0) > 0)
    paused_ref_cnt = len(refs) - active_ref_cnt

    # Lauf-Telemetrie aus agent_runs (falls vorhanden)
    run_line = ""
    try:
        runs = (
            sb.table("agent_runs")
            .select("duration_sec,gemini_calls,rate_limited,error_count")
            .gte("started_at", week_ago_iso)
            .execute()
            .data
            or []
        )
        if runs:
            avg_s = sum(float(x.get("duration_sec") or 0) for x in runs) / len(runs)
            rl_cnt = sum(1 for x in runs if x.get("rate_limited"))
            billed_est = sum(max(1, int((float(x.get("duration_sec") or 0) + 59) // 60) + 1) for x in runs)
            run_line = (
                f"  Laeufe (7 T.):     {len(runs)} | Schnitt {avg_s:.0f}s | "
                f"429-Stops: {rl_cnt} | ca. {billed_est} GitHub-Min./Woche"
            )
    except Exception:
        pass

    lines = [
        f"SONNTAGS-CHECK RESELLING V5.2 ({today.strftime('%d.%m.%Y')})",
        "=" * 48,
        f"Diese Woche ({len(sold_week)} Verkaeufe):",
        f"  Reingewinn:        {week_profit:,.2f} EUR",
        f"  Steuer-Puffer 35%: {week_tax:,.2f} EUR -> aufs Steuer-Konto",
        f"  Netto fuer ETF:    {week_etf:,.2f} EUR -> ins Hauskauf-Depot",
        "",
        f"Laufender Monat ({len(sold_month)} Verkaeufe):",
        f"  Monatsgewinn:      {month_profit:,.2f} EUR",
        f"  Steuer-Puffer:     {month_tax:,.2f} EUR",
        f"  Netto fuer ETF:    {month_etf:,.2f} EUR",
        "",
        "Lager & Umlaufkapital:",
        f"  Offene Artikel:    {len(open_items)} Stueck",
        f"  Gebundenes Geld:   {capital_bound:,.2f} EUR / {settings.max_working_capital_eur:,.0f} EUR Limit",
        f"  Freies Einkaufsb.: {capital_free:,.2f} EUR",
        "",
        "Agent-Ausbeute (letzte 7 Tage):",
        f"  Referenzliste:     {active_ref_cnt} aktiv ({paused_ref_cnt} pausiert)",
        f"  Deals (7 T.):      {len(recent_deals)} gesamt | {buy_cnt}x BUY | {neg_cnt}x NEG | {alerted_cnt}x Push | {susp_cnt}x Verdacht",
    ]
    if run_line:
        lines.append(run_line)

    if top_open:
        lines.append("")
        lines.append("Top offene Deals:")
        for d in top_open:
            lines.append(
                f"  - [{d.get('verdict')} {d.get('deal_score', 0)}/100] "
                f"{float(d.get('est_profit') or 0):+.0f} EUR | {str(d.get('title', ''))[:50]}"
            )

    if slow_movers:
        lines.append("")
        lines.append(f"ACHTUNG - LADENHUETER >= {settings.slow_mover_days} TAGE:")
        for name, days, buy_p, exit_p in slow_movers:
            lines.append(
                f"  - {name} ({days} T., EK {buy_p:.0f} EUR) -> Preis senken (Quick-Exit ca. {exit_p:.0f} EUR)!"
            )
    else:
        lines.append(f"  Ladenhueter >= {settings.slow_mover_days} Tage: Keine (alles dreht sauber).")

    if settings.dashboard_url:
        lines.append("")
        lines.append(f"Dashboard: {settings.dashboard_url}")

    plain = "\n".join(lines)
    subject = (
        f"Reselling V5.2 Sonntags-Check: +{month_profit:.0f} EUR Monat | "
        f"{buy_cnt} BUY / {neg_cnt} NEG | {len(slow_movers)} Ladenhueter"
    )
    return subject, plain


def main() -> None:
    subject, report_text = build_sunday_report()
    send_ntfy(
        title=subject,
        message=report_text,
        priority="default",
        tags="bar_chart",
        click_url=settings.dashboard_url or None,
        bypass_quiet=True,
    )
    send_email(subject=subject, text_body=report_text)
    print(report_text)


if __name__ == "__main__":
    main()
