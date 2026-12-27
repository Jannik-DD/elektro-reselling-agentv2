# Elektro-Reselling Agent v2 + Offizielle eBay Developer API (ohne Telegram)

Komplettpaket fuer deinen 6-Stunden-Wochenplan:
- **Offizielle eBay Browse API (`ebay_adapter.py`):** Liest automatisch alle Artikel aus deiner Supabase-Tabelle `price_reference` und sucht alle 20 Minuten nach neuen Angeboten auf `eBay.de` (bis 5.000 kostenlose Calls/Tag).
- **Kein Telegram:** Handy-Pushs ueber **ntfy** (kostenlose Android/iOS-App) + HTML-E-Mails (Resend oder Gmail SMTP).
- **Web-Dashboard (`dashboard.html`):** Laeuft lokal im Browser oder live angebunden an Supabase (Top-Deals, Lager + 60-Tage-Check, EUeR, 35-%-Steuer-Ruecklage, Referenzpreise, CSV-Export).
- **Sonntags-Report (`sunday_report.py`):** Woechentliche EUeR, Steuer-Umbuchung und 60-Tage-Ladenhueter-Warnung.

## 10-Minuten-Setup mit eBay Developer Account

1. **eBay Developer Account anlegen (kostenlos):**
   - Auf `developer.ebay.com` registrieren (Freischaltung meist ~1 Werktag).
   - Unter *Application Keys* ein neues Keyset erstellen und `App ID (Client ID)` + `Cert ID (Client Secret)` kopieren.
   - Zum sofortigen Testen kannst du `EBAY_ENV=sandbox` nutzen; fuer echte eBay.de-Angebote `EBAY_ENV=production` (falls eBay fuer Buy/Browse Production eine Freigabe verlangt, kurzen Use-Case "private/commercial price comparison & sourcing tool" einreichen).
2. **Supabase einrichten:** `supabase_schema.sql` im Supabase SQL-Editor ausfuehren.
3. **Referenzpreise pflegen:** Im `dashboard.html` unter Tab 4 reale Gebraucht-Verkaufspreise eintragen (diese pruefst du einmalig ueber den eBay-Filter "Verkaufte Artikel" oder im eBay Verkaeufer-Cockpit/Terapeak, weil eBay die alte Finding-API abgeschaltet hat). Jeder neue Eintrag wird automatisch vom Worker auf eBay gesucht!
4. **Handy-Push ohne Telegram:** Kostenlose App **ntfy** installieren, geheimen Topic-Namen waehlen und als `NTFY_TOPIC` in Railway eintragen.
5. **Auf Railway deployen:** Variablen aus `.env.example` setzen und 2 Cron-Services anlegen:
   - `python agent_worker.py` (`*/20 * * * *`)
   - `python sunday_report.py` (`0 17 * * 0`)
