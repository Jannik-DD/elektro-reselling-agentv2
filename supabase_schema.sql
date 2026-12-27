-- ============================================================
-- Elektro- & Smart-Home-Reselling Agent v2 (Supabase / Postgres)
-- 100 % Telegram-frei: ntfy Push + E-Mail + Web-Dashboard
-- ============================================================

-- 1. Marktpreis-Referenzliste (Basis fuer die automatische Bewertung)
CREATE TABLE IF NOT EXISTS price_reference (
    id UUID DEFAULT gen_random_uuid() PRIMARY KEY,
    brand TEXT NOT NULL,
    model_code TEXT UNIQUE NOT NULL,           -- z. B. '2224 WH', 'DABA1WW', '6ED1052-1MD08-0BA2'
    product_name TEXT NOT NULL,
    avg_resale_price NUMERIC(10,2) NOT NULL,   -- realer erzielbarer Verkaufspreis (konservativ)
    typical_shipping NUMERIC(10,2) DEFAULT 7.00,
    platform_fee_pct NUMERIC(5,2) DEFAULT 0.00,-- 0% Kleinanzeigen, ca. 11% eBay gewerblich
    notes TEXT DEFAULT '',
    updated_at TIMESTAMPTZ DEFAULT now()
);

-- 2. Gefundene & KI-bewertete Inserate
CREATE TABLE IF NOT EXISTS deals (
    id UUID DEFAULT gen_random_uuid() PRIMARY KEY,
    external_id TEXT UNIQUE NOT NULL,          -- Anzeigen-ID gegen Duplikate
    source TEXT NOT NULL,                      -- 'kleinanzeigen' | 'ebay' | 'b2b'
    url TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT DEFAULT '',
    ask_price NUMERIC(10,2) NOT NULL,
    matched_model_code TEXT REFERENCES price_reference(model_code) ON UPDATE CASCADE,
    est_resale_price NUMERIC(10,2),
    est_profit NUMERIC(10,2),
    margin_pct NUMERIC(6,2),
    target_buy_price NUMERIC(10,2),
    risk_note TEXT DEFAULT '',
    negotiation_msg TEXT DEFAULT '',
    listing_draft TEXT DEFAULT '',
    verdict TEXT DEFAULT 'PASS',               -- 'BUY' | 'NEGOTIATE' | 'PASS'
    status TEXT DEFAULT 'new',                 -- 'new' | 'alerted' | 'ignored' | 'bought'
    created_at TIMESTAMPTZ DEFAULT now()
);

-- 3. Bestand & schlanke EUeR (inkl. automatischer 35-%-Steuerruecklage)
CREATE TABLE IF NOT EXISTS inventory (
    id UUID DEFAULT gen_random_uuid() PRIMARY KEY,
    deal_id UUID REFERENCES deals(id) ON DELETE SET NULL,
    item_name TEXT NOT NULL,
    model_code TEXT DEFAULT '',
    buy_price NUMERIC(10,2) NOT NULL,
    buy_date DATE DEFAULT CURRENT_DATE,
    sell_price NUMERIC(10,2),
    sell_date DATE,
    shipping_and_fees NUMERIC(10,2) DEFAULT 0.00,
    listing_draft TEXT DEFAULT '',
    status TEXT DEFAULT 'in_stock',            -- 'in_stock' | 'listed' | 'sold'
    net_profit NUMERIC(10,2) GENERATED ALWAYS AS (
        CASE WHEN sell_price IS NOT NULL
             THEN sell_price - buy_price - COALESCE(shipping_and_fees, 0)
             ELSE NULL END
    ) STORED,
    tax_reserve NUMERIC(10,2) GENERATED ALWAYS AS (
        CASE WHEN sell_price IS NOT NULL
             THEN GREATEST(0, (sell_price - buy_price - COALESCE(shipping_and_fees, 0)) * 0.35)
             ELSE NULL END
    ) STORED,
    created_at TIMESTAMPTZ DEFAULT now()
);

-- 4. Auswertungs-Views fuer Dashboard & Sonntags-Report
CREATE OR REPLACE VIEW v_slow_movers_60d AS
SELECT
    id,
    item_name,
    model_code,
    buy_price,
    buy_date,
    (CURRENT_DATE - buy_date) AS days_in_stock,
    ROUND(buy_price * 1.15, 2) AS quick_exit_price
FROM inventory
WHERE status IN ('in_stock', 'listed')
  AND (CURRENT_DATE - buy_date) >= 60
ORDER BY days_in_stock DESC;

CREATE OR REPLACE VIEW v_monthly_euer AS
SELECT
    date_trunc('month', sell_date)::date AS month,
    COUNT(*) AS sold_count,
    SUM(buy_price) AS total_buy,
    SUM(sell_price) AS total_revenue,
    SUM(shipping_and_fees) AS total_fees,
    SUM(net_profit) AS total_profit,
    SUM(tax_reserve) AS total_tax_reserve,
    SUM(net_profit - tax_reserve) AS total_net_for_etf
FROM inventory
WHERE status = 'sold' AND sell_date IS NOT NULL
GROUP BY 1
ORDER BY 1 DESC;

-- 5. Start-Beispiele fuer price_reference (an eigene Marktpreise anpassen!)
INSERT INTO price_reference (brand, model_code, product_name, avg_resale_price, typical_shipping, platform_fee_pct, notes)
VALUES
    ('JUNG', '2224 WH', 'JUNG KNX Wetterstation Home 2224 WH', 290.00, 7.00, 0.00, 'Auf vollstaendigen Halter und unbeschaedigte Sensorik achten'),
    ('JUNG', 'DABA1WW', 'JUNG Smart Radio DAB+ alpinweiss', 165.00, 6.00, 0.00, 'Pruefen ob Abdeckung und Netzteil dabei sind'),
    ('Siemens', '6ED1052-1MD08-0BA2', 'Siemens LOGO! 8.4 12/24RCE', 135.00, 6.00, 0.00, 'Aktuelle Generation 8.4 deutlich gefragter als alte 0BA6/0BA7'),
    ('MDT', 'AKD-0401.02', 'MDT KNX Dimmaktor 4-fach', 210.00, 6.00, 0.00, 'Hohe Nachfrage, sehr schnelle Drehzahl'),
    ('Gira', '207000', 'Gira X1 Server KNX', 580.00, 7.00, 0.00, 'Pruefen ob Geraet sauber zurueckgesetzt wurde')
ON CONFLICT (model_code) DO NOTHING;
