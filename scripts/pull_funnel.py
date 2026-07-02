"""Pull the conversion funnel straight from the merchant's Shopify Admin API.

Structured data (works on ALL Shopify plans, scope: read_orders):
  - orders            -> purchases, revenue, AOV, attribution
  - abandonedCheckouts-> reached-checkout-but-did-not-buy (recovered vs. still open)
  - order.customerJourneySummary -> traffic source / UTM attribution per order

Upper funnel (BEST-EFFORT, Advanced/Plus plan + scope: read_reports):
  - shopifyqlQuery    -> sessions, conversion_rate, PDP->ATC, ATC->Checkout
  If the plan/scope does not allow it, this degrades gracefully and never blocks.

Funnel math from structured data:
  reached_checkout        = orders + still-abandoned checkouts
  checkout -> purchase    = orders / reached_checkout
  cart abandonment        = still-abandoned / reached_checkout

Run:
  python scripts/pull_funnel.py --days 30 --output data/funnel.json
"""
from __future__ import annotations

import argparse
import json
import os
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from shopify_client import ShopifyClient, ShopifyError

TZ = ZoneInfo("Europe/Berlin")

# Benchmark bands (percent) and the "flag as critical below" threshold.
BENCHMARKS = {
    "pdp_to_atc": {"label": "PDP -> Add to Cart", "low": 8.0, "high": 12.0, "flag": 6.0},
    "atc_to_checkout": {"label": "Add to Cart -> Checkout", "low": 50.0, "high": 65.0, "flag": 40.0},
    "checkout_to_purchase": {"label": "Checkout -> Purchase", "low": 60.0, "high": 75.0, "flag": 50.0},
}

ORDERS_QUERY = """
query Orders($first: Int!, $cursor: String, $query: String) {
  orders(first: $first, after: $cursor, sortKey: CREATED_AT, query: $query) {
    edges {
      node {
        id
        name
        createdAt
        processedAt
        displayFinancialStatus
        currentTotalPriceSet { shopMoney { amount currencyCode } }
        totalPriceSet { shopMoney { amount currencyCode } }
        customer { id displayName }
        customerJourneySummary {
          ready
          firstVisit {
            source
            sourceType
            referrerUrl
            landingPage
            utmParameters { source medium campaign term content }
          }
          lastVisit {
            source
            sourceType
            referrerUrl
            landingPage
            utmParameters { source medium campaign term content }
          }
        }
      }
    }
    pageInfo { hasNextPage endCursor }
  }
}
"""

ABANDONED_QUERY = """
query AbandonedCheckouts($first: Int!, $cursor: String, $query: String) {
  abandonedCheckouts(first: $first, after: $cursor, sortKey: CREATED_AT, query: $query) {
    edges {
      node {
        id
        name
        abandonedCheckoutUrl
        createdAt
        completedAt
        totalPriceSet { shopMoney { amount currencyCode } }
        customer { id }
        lineItems(first: 50) {
          edges { node { title quantity } }
        }
      }
    }
    pageInfo { hasNextPage endCursor }
  }
}
"""

SHOPIFYQL_QUERY = """
query ShopifyQL($query: String!) {
  shopifyqlQuery(query: $query) {
    __typename
    parseErrors { code message }
    tableData {
      columns { name dataType displayName }
      rowData
    }
  }
}
"""


def _to_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _order_amount(order: Dict[str, Any]) -> float:
    amount = _dig_money(order.get("currentTotalPriceSet"))
    if amount is None:
        amount = _dig_money(order.get("totalPriceSet"))
    return _to_float(amount)


def _dig_money(price_set: Optional[Dict[str, Any]]) -> Optional[str]:
    if not price_set:
        return None
    shop_money = price_set.get("shopMoney") or {}
    return shop_money.get("amount")


def _order_currency(order: Dict[str, Any]) -> Optional[str]:
    for key in ("currentTotalPriceSet", "totalPriceSet"):
        shop_money = (order.get(key) or {}).get("shopMoney") or {}
        code = shop_money.get("currencyCode")
        if code:
            return code
    return None


def _score_stage(key: str, value: Optional[float]) -> Dict[str, Any]:
    band = BENCHMARKS[key]
    if value is None:
        status = "unknown"
    elif value < band["flag"]:
        status = "critical"
    elif value < band["low"]:
        status = "below"
    elif value <= band["high"]:
        status = "on_target"
    else:
        status = "above"
    return {
        "key": key,
        "label": band["label"],
        "value": None if value is None else round(value, 2),
        "benchmark_low": band["low"],
        "benchmark_high": band["high"],
        "flag_below": band["flag"],
        "status": status,
    }


# ---------------------------------------------------------------------------
# Structured pulls
# ---------------------------------------------------------------------------

def pull_orders(client: ShopifyClient, query_filter: str) -> List[Dict[str, Any]]:
    return list(client.paginate(ORDERS_QUERY, "orders", variables={"query": query_filter}))


def pull_abandoned(client: ShopifyClient, query_filter: str) -> List[Dict[str, Any]]:
    return list(client.paginate(ABANDONED_QUERY, "abandonedCheckouts", variables={"query": query_filter}))


def build_attribution(orders: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Break down orders + revenue by traffic source and UTM (last touch)."""
    by_source: Dict[str, Dict[str, float]] = defaultdict(lambda: {"orders": 0.0, "revenue": 0.0})
    by_utm_source: Dict[str, Dict[str, float]] = defaultdict(lambda: {"orders": 0.0, "revenue": 0.0})
    by_utm_campaign: Dict[str, Dict[str, float]] = defaultdict(lambda: {"orders": 0.0, "revenue": 0.0})
    ready_count = 0

    for order in orders:
        amount = _order_amount(order)
        journey = order.get("customerJourneySummary") or {}
        ready = bool(journey.get("ready"))
        last = journey.get("lastVisit") or {}
        if ready and last:
            ready_count += 1
            source = last.get("source") or last.get("sourceType") or "unknown"
            utm = last.get("utmParameters") or {}
            utm_source = utm.get("source") or "(none)"
            utm_campaign = utm.get("campaign") or "(none)"
        else:
            # No trusted journey (direct, POS, or outside the ~30-day window).
            source = "direct / unknown"
            utm_source = "(none)"
            utm_campaign = "(none)"

        for bucket, key in (
            (by_source, source),
            (by_utm_source, utm_source),
            (by_utm_campaign, utm_campaign),
        ):
            bucket[key]["orders"] += 1
            bucket[key]["revenue"] += amount

    def _sorted(bucket: Dict[str, Dict[str, float]]) -> List[Dict[str, Any]]:
        rows = [
            {"key": k, "orders": int(v["orders"]), "revenue": round(v["revenue"], 2)}
            for k, v in bucket.items()
        ]
        return sorted(rows, key=lambda r: r["revenue"], reverse=True)

    total = len(orders)
    return {
        "ready_ratio": round(ready_count / total, 3) if total else 0.0,
        "by_source": _sorted(by_source),
        "by_utm_source": _sorted(by_utm_source),
        "by_utm_campaign": _sorted(by_utm_campaign),
    }


# ---------------------------------------------------------------------------
# Upper funnel (best-effort ShopifyQL)
# ---------------------------------------------------------------------------

def _parse_table(response: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Turn a shopifyqlQuery tableData block into a list of row dicts."""
    parse_errors = response.get("parseErrors")
    if parse_errors:
        raise ShopifyError(f"ShopifyQL parse errors: {parse_errors}")
    table = response.get("tableData") or {}
    columns = [c.get("name") for c in (table.get("columns") or [])]
    rows: List[Dict[str, Any]] = []
    for raw in table.get("rowData") or []:
        rows.append({col: raw[i] if i < len(raw) else None for i, col in enumerate(columns)})
    return rows


def run_shopifyql(client: ShopifyClient, query: str) -> List[Dict[str, Any]]:
    data = client.graphql(SHOPIFYQL_QUERY, {"query": query})
    response = data.get("shopifyqlQuery") or {}
    return _parse_table(response)


def pull_upper_funnel(client: ShopifyClient, days: int) -> Dict[str, Any]:
    """Best-effort upper funnel via ShopifyQL. Never raises; degrades to unavailable."""
    window = f"SINCE -{days}d UNTIL today"
    try:
        overall = run_shopifyql(client, f"FROM sessions SHOW sessions, conversion_rate {window}")
        products = run_shopifyql(
            client,
            "FROM products SHOW view_sessions, view_cart_sessions, view_cart_checkout_sessions "
            f"{window} GROUP BY product_title",
        )
    except Exception as exc:  # noqa: BLE001 - best-effort, must never block the run
        return {"available": False, "reason": str(exc)}

    sessions = None
    conversion_rate = None
    if overall:
        sessions = _to_float(overall[0].get("sessions"))
        conversion_rate = _to_float(overall[0].get("conversion_rate"))
        # ShopifyQL may express conversion_rate as a fraction (0-1); normalise to %.
        if conversion_rate <= 1.0:
            conversion_rate *= 100.0

    total_view = total_cart = total_checkout = 0.0
    for row in products:
        total_view += _to_float(row.get("view_sessions"))
        total_cart += _to_float(row.get("view_cart_sessions"))
        total_checkout += _to_float(row.get("view_cart_checkout_sessions"))

    pdp_to_atc = (total_cart / total_view * 100.0) if total_view else None
    atc_to_checkout = (total_checkout / total_cart * 100.0) if total_cart else None

    return {
        "available": True,
        "sessions": sessions,
        "conversion_rate": conversion_rate,
        "pdp_to_atc": None if pdp_to_atc is None else round(pdp_to_atc, 2),
        "atc_to_checkout": None if atc_to_checkout is None else round(atc_to_checkout, 2),
        "products_measured": len(products),
    }


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

def pull_funnel(client: ShopifyClient, days: int = 30) -> Dict[str, Any]:
    now = datetime.now(TZ)
    since = now - timedelta(days=days)
    query_filter = f"created_at:>={since.date().isoformat()}"

    orders = pull_orders(client, query_filter)
    abandoned = pull_abandoned(client, query_filter)

    orders_count = len(orders)
    revenue = round(sum(_order_amount(o) for o in orders), 2)
    aov = round(revenue / orders_count, 2) if orders_count else 0.0
    currency = next((c for c in (_order_currency(o) for o in orders) if c), "")

    still_abandoned = sum(1 for c in abandoned if not c.get("completedAt"))
    recovered = sum(1 for c in abandoned if c.get("completedAt"))

    reached_checkout = orders_count + still_abandoned
    checkout_to_purchase = (orders_count / reached_checkout * 100.0) if reached_checkout else None
    cart_abandonment = (still_abandoned / reached_checkout * 100.0) if reached_checkout else None

    upper = pull_upper_funnel(client, days)

    stages: List[Dict[str, Any]] = []
    if upper.get("available"):
        stages.append(_score_stage("pdp_to_atc", upper.get("pdp_to_atc")))
        stages.append(_score_stage("atc_to_checkout", upper.get("atc_to_checkout")))
    stages.append(_score_stage("checkout_to_purchase", checkout_to_purchase))

    return {
        "generated_at": now.isoformat(),
        "store": client.store_domain,
        "api_version": client.api_version,
        "window_days": days,
        "since": since.date().isoformat(),
        "currency": currency,
        "orders": {"count": orders_count, "revenue": revenue, "aov": aov},
        "abandoned_checkouts": {
            "total_records": len(abandoned),
            "still_abandoned": still_abandoned,
            "recovered": recovered,
        },
        "funnel": {
            "reached_checkout": reached_checkout,
            "purchases": orders_count,
            "checkout_to_purchase_rate": None if checkout_to_purchase is None else round(checkout_to_purchase, 2),
            "cart_abandonment_rate": None if cart_abandonment is None else round(cart_abandonment, 2),
        },
        "stages": stages,
        "attribution": build_attribution(orders),
        "upper_funnel": upper,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Pull the Shopify conversion funnel.")
    parser.add_argument("--days", type=int, default=30, help="Look-back window in days (default 30).")
    parser.add_argument("--output", default="data/funnel.json", help="Where to write the JSON result.")
    parser.add_argument("--env", default=".env", help="Path to the .env file.")
    args = parser.parse_args()

    client = ShopifyClient.from_env(args.env)
    result = pull_funnel(client, days=args.days)

    os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2)

    funnel = result["funnel"]
    print(f"Store: {result['store']}  window: last {result['window_days']} days")
    print(f"Orders: {result['orders']['count']}  AOV: {result['orders']['aov']} {result['currency']}")
    print(f"Reached checkout: {funnel['reached_checkout']}  ->  purchases: {funnel['purchases']}")
    print(f"Checkout -> Purchase: {funnel['checkout_to_purchase_rate']}%")
    print(f"Cart abandonment: {funnel['cart_abandonment_rate']}%")
    print(f"Upper funnel available: {result['upper_funnel'].get('available')}")
    print(f"Written: {args.output}")


if __name__ == "__main__":
    main()
