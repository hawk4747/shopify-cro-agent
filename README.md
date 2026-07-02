# Shopify CRO Agent

Ein eigenständiger CRO-Audit (Conversion Rate Optimization = mehr Käufe aus dem
vorhandenen Traffic) für jeden Shopify-Store. Der Agent zieht die Daten **direkt
aus dem eigenen Shopify-Store des Händlers** über die Shopify Admin GraphQL API
und crawlt zusätzlich den **Live-Storefront**. Er braucht **kein** Drittanbieter-Tool,
kein externes Analytics-Produkt und keine fremde Schnittstelle.

Ergebnis: ein priorisierter, umsatz-quantifizierter Report — wo der Funnel leckt
und welche 5 Fixes am meisten Umsatz bringen, inklusive einem Fix zum sofortigen
Umsetzen diese Woche.

Von Phillip Pauli / eCom OS — https://www.phillippauli.com

---

## Was der Agent misst

- **Orders, Umsatz, AOV** (Average Order Value) aus der `orders`-Query
- **Checkout → Kauf** und **Cart-Abbruch** aus Orders vs. noch offenen `abandonedCheckouts`
- **Attribution** (Traffic-Quelle + UTM) aus `order.customerJourneySummary`
- **Upper Funnel** (Sessions, PDP→ATC, ATC→Checkout) via ShopifyQL — best-effort,
  nur auf Advanced/Plus mit `read_reports`; fehlt das, läuft der Rest normal weiter
- **Storefront-UX** (Speed, CTA, Trust-Signale, Formularfelder, Express-Checkout)
  aus einem eigenen Crawl (`requests` + Standardbibliothek)

---

## Installation

```bash
pip install -r requirements.txt
cp .env.example .env
# .env mit den eigenen Store-Daten befüllen
```

---

## Custom App im Shopify-Admin anlegen (Zugang erstellen)

Der Store-Besitzer legt einmalig eine App an und vergibt die Leserechte. Es gibt
seit 2026 zwei Wege — der Agent unterstützt beide.

### Wichtige Änderung 2026

Seit dem **1. Januar 2026** kann man im Shopify-Admin unter *Settings > Apps and
sales channels > Develop apps* **keine neuen** Custom Apps mehr erstellen. Neue
Custom Apps werden jetzt über das **Shopify Dev Dashboard** angelegt und
authentifizieren sich per **Client-Credentials-Grant** (Client ID + Secret →
kurzlebiger Token, ~24h gültig). Bereits vorhandene Legacy-Apps mit permanentem
`shpat_`-Token funktionieren weiterhin.

### Weg A — vorhandene Legacy-App (permanenter Token)

1. Shopify-Admin → *Settings* → *Apps and sales channels* → *Develop apps*.
2. App öffnen → *API credentials* → *Admin API access token* anzeigen (`shpat_...`).
3. Unter *Configuration* die Admin-API-Scopes prüfen:
   - **`read_orders`** (Pflicht)
   - **`read_reports`** (optional, für den Upper Funnel via ShopifyQL)
4. Token in `.env` als `SHOPIFY_ADMIN_TOKEN` eintragen.

### Weg B — neue App über das Dev Dashboard (Client Credentials)

1. Auf [Shopify Dev Dashboard](https://dev.shopify.com) → neue App anlegen.
2. Die App am Ziel-Store installieren und die Admin-API-Scopes vergeben:
   - **`read_orders`** (Pflicht)
   - **`read_reports`** (optional)
3. **Client ID** und **Client Secret** kopieren.
4. In `.env` als `SHOPIFY_CLIENT_ID` und `SHOPIFY_CLIENT_SECRET` eintragen
   (`SHOPIFY_ADMIN_TOKEN` leer lassen). Der Agent tauscht die Credentials bei
   jedem Lauf automatisch gegen einen frischen ~24h-Token.

> Hinweis: Für `order.customerJourneySummary` (Attribution) muss die App ggf.
> für **Protected Customer Data** freigegeben sein (im App-Setup beantragen).

---

## Verwendung

Alle drei Schritte laufen aus dem Skill-Verzeichnis:

```bash
# 1) Funnel aus der Admin API ziehen
python scripts/pull_funnel.py --days 30 --output data/funnel.json

# 2) Storefront crawlen (URL wird aus der Primary Domain erkannt)
python scripts/audit_storefront.py --output data/storefront.json

# 3) Report bauen (HTML + Markdown)
python scripts/build_report.py --funnel data/funnel.json --audit data/storefront.json --out-dir outputs
```

Ergebnis:
- `outputs/cro-report.html` — dunkler, professioneller Report (self-contained, ohne externe Assets)
- `outputs/cro-report.md` — dieselbe Analyse als Markdown

---

## Benchmarks

| Stage | Im Ziel | Kritisch unter |
|---|---|---|
| PDP → Add to Cart | 8–12 % | 6 % |
| Add to Cart → Checkout | 50–65 % | 40 % |
| Checkout → Purchase | 60–75 % | 50 % |

---

## Dateien

```
shopify-cro-agent/
├── SKILL.md                    # Skill-Definition + Workflow
├── README.md                   # diese Datei
├── .env.example                # Vorlage für Zugangsdaten
├── requirements.txt            # nur "requests"
├── LICENSE                     # MIT
└── scripts/
    ├── shopify_client.py       # Admin-API-Client (Auth + GraphQL + Rate-Limit-Pacing)
    ├── pull_funnel.py          # Orders + Abandoned Checkouts + Attribution + Upper Funnel
    ├── audit_storefront.py     # Live-Storefront-Crawl (CRO/UX-Checks)
    └── build_report.py         # HTML- + Markdown-Report mit priorisierten Fixes
```

---

## Grenzen (ehrlich benannt)

- `abandonedCheckouts` erfasst nur die von Shopify protokollierten Checkouts
  (meist ab erfasster Kontaktinfo) — die Cart-Abbruch-Rate ist damit eine
  Näherung, keine Session-Wahrheit. Der Upper Funnel (ShopifyQL) liefert
  session-basierte Raten, wo verfügbar.
- `customerJourneySummary` deckt ein ~30-Tage-Attributionsfenster ab und ist bei
  Direkt-/POS-Traffic teils null; nur Einträge mit `ready == true` werden genutzt.
- Die Umsatz-Impacts sind Schätzungen aus den gemessenen Volumina — keine Garantie.
