---
name: shopify-cro-agent
description: >-
  Runs a conversion-rate-optimization (CRO) audit on a Shopify store using the
  merchant's OWN Shopify Admin API plus a live storefront crawl — no third-party
  tools, no external analytics. Pulls the funnel, scores each stage against
  benchmarks, pinpoints the biggest drop-off, and returns 5 prioritized fixes
  with estimated lift and monthly revenue impact, plus one fix to ship this week.
  Use when the user asks for a "CRO audit", "Shopify funnel analysis",
  "conversion rate audit", "where am I losing sales", "checkout drop-off",
  "cart abandonment analysis", "improve Shopify conversion", or wants to know
  which store fixes will make the most money.
license: MIT
---

# Shopify CRO Agent

A self-contained CRO auditor for any Shopify store. It connects **directly to the
merchant's own Shopify Admin GraphQL API** and crawls the **live storefront** — it
depends on no external service, no third-party integration, and no external
analytics product. Everything comes from data the merchant already owns.

## What it produces

A prioritized, revenue-quantified CRO report:

1. **Funnel pull** — orders, abandoned checkouts, and per-order attribution.
2. **Drop-off scoring** — each funnel stage scored against CRO benchmarks.
3. **Biggest-leak diagnosis** — the single stage bleeding the most revenue, with root cause.
4. **5 prioritized fixes** — each with an estimated conversion lift and a monthly revenue impact.
5. **Report + one fix to ship this week** — a dark, professional HTML report (plus markdown).

## How it works (data sources)

| Layer | Source | Shopify scope |
|---|---|---|
| Orders, revenue, AOV | `orders` GraphQL query | `read_orders` |
| Reached-checkout-but-no-purchase | `abandonedCheckouts` GraphQL query | `read_orders` |
| Traffic-source / UTM attribution | `order.customerJourneySummary` | `read_orders` |
| Upper funnel (sessions, PDP→ATC, ATC→Checkout) | `shopifyqlQuery` (best-effort) | `read_reports` (Advanced/Plus only) |
| Storefront UX (speed, CTA, trust, forms, express pay) | live crawl with `requests` + stdlib | none |

There is intentionally **no** dependency on any analytics platform. The upper
funnel is best-effort: if the plan or scope doesn't allow ShopifyQL, the audit
still runs on the structured Order + AbandonedCheckout data.

## Prerequisites

- The store owner creates a Shopify custom app (see `README.md`) and grants
  **`read_orders`** (required) and optionally **`read_reports`** (upper funnel).
- Credentials go in `.env` (copy from `.env.example`):
  - `SHOPIFY_STORE` — e.g. `my-store` or `my-store.myshopify.com`
  - either `SHOPIFY_ADMIN_TOKEN` (a permanent `shpat_...` token)
  - or `SHOPIFY_CLIENT_ID` + `SHOPIFY_CLIENT_SECRET` (client-credentials, auto-minted each run)
  - optional `SHOPIFY_STOREFRONT_URL` if the public store is on a custom domain

## Workflow

Run these in order (from the skill directory, after `pip install -r requirements.txt`):

### 1. Connect the store & pull the funnel

```bash
python scripts/pull_funnel.py --days 30 --output data/funnel.json
```

Pulls orders + abandoned checkouts for the window, computes:
- **Checkout → Purchase** conversion and **cart-abandonment** rate (from orders vs. still-abandoned checkouts),
- **AOV** and total revenue,
- **attribution** by source and UTM (from `customerJourneySummary`, only when `.ready` is true),
- best-effort **upper funnel** (sessions, PDP→ATC, ATC→Checkout) via ShopifyQL.

Each stage is scored against benchmarks:
| Stage | On target | Flag as critical |
|---|---|---|
| PDP → Add to Cart | 8–12% | < 6% |
| Add to Cart → Checkout | 50–65% | < 40% |
| Checkout → Purchase | 60–75% | < 50% |

### 2. Crawl the storefront for UX leaks

```bash
python scripts/audit_storefront.py --output data/storefront.json
```

Fetches the homepage, a product page, and the cart, then flags: missing mobile
viewport, page weight / speed hints, a missing above-the-fold add-to-cart CTA,
weak trust signals, high form-field counts, and missing express-checkout buttons.
The storefront URL is auto-detected from the store's primary domain (or set
`SHOPIFY_STOREFRONT_URL` / pass `--base-url`).

### 3. Diagnose the biggest leak

The report picks the worst-scoring stage (most severe status, then lowest rate)
as the primary leak and states a plausible root cause. Read the funnel + audit
JSON and, if you want, refine the diagnosis and fixes before building the report.

### 4. Build the prioritized fixes + revenue impact

```bash
python scripts/build_report.py --funnel data/funnel.json --audit data/storefront.json --out-dir outputs
```

Generates 5 fixes ranked by estimated **monthly revenue impact**. The revenue
model is transparent: a relative lift `L` at any single funnel stage lifts total
orders by ~`L` (stages are multiplicative), so incremental orders ≈ monthly orders × `L`;
cart-recovery fixes instead recover a share of still-abandoned checkouts. AOV ×
incremental orders = monthly revenue impact.

To use your own agent-authored fixes instead of the heuristic ones, import
`build_report.build_report(funnel, audit, fixes=[...])`.

### 5. Deliver the report + this week's fix

Outputs `outputs/cro-report.html` (dark, self-contained) and `outputs/cro-report.md`.
The report highlights one **"ship this week"** pick (best impact-per-effort).
Present the biggest leak, the ranked fixes with revenue impact, and the one fix
to ship first.

## Notes & honest limitations

- `abandonedCheckouts` only reflects checkouts Shopify recorded (typically once
  contact info is captured), so cart-abandonment is an approximation, not a
  session-level truth. The upper funnel (ShopifyQL) gives session-based rates
  when available.
- `customerJourneySummary` covers ~a 30-day attribution window and can be null
  for direct/POS traffic; only entries with `ready == true` are trusted.
- Revenue impacts are estimates from the measured volumes, not guarantees.
- Reading `customerJourneySummary` may require the app to be approved for
  protected customer data in the Shopify admin.
