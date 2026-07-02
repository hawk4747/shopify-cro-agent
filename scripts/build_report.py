"""Turn the funnel pull + storefront audit into a CRO report.

Produces two self-contained deliverables:
  - a dark, professional HTML report (no external assets, inline CSS)
  - a markdown version of the same content

Contents: funnel snapshot table, the biggest leak with its root cause, five
ranked fixes with estimated lift + monthly revenue impact, one "ship this week"
pick, and an attribution table.

The fixes are generated heuristically from the measured data so the script is
self-contained, but a caller (e.g. the agent) can pass its own ``fixes`` list.

Run:
  python scripts/build_report.py --funnel data/funnel.json \
      --audit data/storefront.json --out-dir outputs
"""
from __future__ import annotations

import argparse
import html
import json
import os
from datetime import datetime
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Berlin")
BRAND = "#2EA3A5"

STATUS_LABEL = {
    "critical": ("KRITISCH", "#ff5c72"),
    "below": ("UNTER BENCHMARK", "#ffb454"),
    "on_target": ("IM ZIEL", "#2EA3A5"),
    "above": ("ÜBER BENCHMARK", "#5ad19b"),
    "unknown": ("KEINE DATEN", "#8a94a6"),
}

SEVERITY_RANK = {"critical": 0, "below": 1, "unknown": 2, "on_target": 3, "above": 4}


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------

def esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""))


def fmt_money(amount: float, currency: str = "", decimals: int = 0) -> str:
    try:
        formatted = f"{float(amount):,.{decimals}f}"
    except (TypeError, ValueError):
        formatted = "0"
    return f"{formatted} {currency}".strip()


def fmt_pct(value: Optional[float]) -> str:
    return "n/a" if value is None else f"{value:.1f}%"


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------

def monthly_metrics(funnel: Dict[str, Any]) -> Dict[str, float]:
    window = funnel.get("window_days") or 30
    factor = 30.0 / window if window else 1.0
    orders = funnel.get("orders", {})
    ab = funnel.get("abandoned_checkouts", {})
    fu = funnel.get("funnel", {})
    return {
        "factor": factor,
        "orders": (orders.get("count", 0) or 0) * factor,
        "revenue": (orders.get("revenue", 0.0) or 0.0) * factor,
        "aov": orders.get("aov", 0.0) or 0.0,
        "reached_checkout": (fu.get("reached_checkout", 0) or 0) * factor,
        "still_abandoned": (ab.get("still_abandoned", 0) or 0) * factor,
    }


def identify_biggest_leak(funnel: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Worst stage: most severe status first, then lowest rate."""
    stages = [s for s in funnel.get("stages", []) if s.get("status") != "unknown"]
    if not stages:
        return None
    stages_sorted = sorted(
        stages,
        key=lambda s: (SEVERITY_RANK.get(s["status"], 9), s.get("value") if s.get("value") is not None else 999),
    )
    return stages_sorted[0]


def _fix(title: str, stage: str, root_cause: str, action: str, lift: float,
         effort: str, incremental_orders: float, aov: float) -> Dict[str, Any]:
    impact = incremental_orders * aov
    return {
        "title": title,
        "stage": stage,
        "root_cause": root_cause,
        "action": action,
        "est_lift_pct": round(lift * 100, 1),
        "effort": effort,
        "incremental_orders_monthly": round(incremental_orders, 1),
        "revenue_impact_monthly": round(impact, 2),
    }


def generate_fixes(funnel: Dict[str, Any], audit: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Heuristic fix catalog scored against the measured funnel and storefront audit.

    Revenue model: a relative lift of ``L`` at any single funnel stage lifts total
    orders by ~L (stages are multiplicative), so incremental_orders = monthly_orders * L.
    Cart-recovery fixes instead recover a share of still-abandoned checkouts.
    """
    m = monthly_metrics(funnel)
    aov = m["aov"]
    monthly_orders = m["orders"]
    still_abandoned = m["still_abandoned"]

    stage_status = {s["key"]: s["status"] for s in funnel.get("stages", [])}
    audit_findings = (audit or {}).get("findings", []) if audit else []
    audit_areas = {f["area"] for f in audit_findings}

    candidates: List[Dict[str, Any]] = []

    def bad(stage_key: str) -> bool:
        return stage_status.get(stage_key) in ("critical", "below")

    # --- Checkout -> Purchase leaks -----------------------------------------
    if bad("checkout_to_purchase") or "express_pay" in audit_areas:
        candidates.append(_fix(
            "Express-Checkout aktivieren (Shop Pay, Apple/Google Pay, PayPal)",
            "Checkout -> Purchase",
            "Käufer werden in den vollen, mehrstufigen Checkout gezwungen; jeder Extra-Schritt kostet Conversions.",
            "Accelerated-Checkout-Buttons auf PDP und im Warenkorb aktivieren; Shop Pay als Default.",
            lift=0.10, effort="Low", incremental_orders=monthly_orders * 0.10, aov=aov,
        ))
    if bad("checkout_to_purchase") or "friction" in audit_areas:
        candidates.append(_fix(
            "Checkout-Reibung senken (Felder + Versandkosten-Transparenz)",
            "Checkout -> Purchase",
            "Zu viele Pflichtfelder und späte Versandkosten-Überraschung lassen Käufer abspringen.",
            "Optionale Felder entfernen, Gast-Checkout, Versandkosten früh anzeigen, Adress-Autocomplete.",
            lift=0.08, effort="Medium", incremental_orders=monthly_orders * 0.08, aov=aov,
        ))
    if bad("checkout_to_purchase") or "trust" in audit_areas:
        candidates.append(_fix(
            "Trust-Signale am Checkout platzieren",
            "Checkout -> Purchase",
            "Fehlende Sicherheits- und Garantie-Hinweise erzeugen Zahlungs-Zweifel im letzten Schritt.",
            "Sichere-Zahlung-Badge, Geld-zurück-Garantie und Rückgabe-Policy sichtbar am Checkout zeigen.",
            lift=0.05, effort="Low", incremental_orders=monthly_orders * 0.05, aov=aov,
        ))

    # --- Cart abandonment ----------------------------------------------------
    cart_rate = funnel.get("funnel", {}).get("cart_abandonment_rate")
    if (cart_rate is not None and cart_rate > 65) or still_abandoned > 0:
        candidates.append(_fix(
            "Abandoned-Checkout-Recovery-Flow (E-Mail + SMS)",
            "Cart Recovery",
            f"Aktuell verlassen {fmt_pct(cart_rate)} den Checkout ohne Kauf; ein Recovery-Flow holt einen Teil zurück.",
            "3-stufigen Recovery-Flow (1h / 24h / 72h) mit Incentive über die abandonedCheckoutUrl aufsetzen.",
            lift=0.10, effort="Low", incremental_orders=still_abandoned * 0.10, aov=aov,
        ))

    # --- ATC -> Checkout -----------------------------------------------------
    if bad("atc_to_checkout"):
        candidates.append(_fix(
            "Cart-Drawer + Free-Shipping-Fortschrittsbalken",
            "Add to Cart -> Checkout",
            "Nach dem Add-to-Cart bricht der Weg zum Checkout ab; kein klarer nächster Schritt, keine Motivation.",
            "Slide-out-Cart mit prominentem Checkout-CTA und Free-Shipping-Threshold-Bar einbauen.",
            lift=0.06, effort="Medium", incremental_orders=monthly_orders * 0.06, aov=aov,
        ))

    # --- PDP -> ATC ----------------------------------------------------------
    if bad("pdp_to_atc") or "cta" in audit_areas:
        candidates.append(_fix(
            "Add-to-Cart-Button above the fold + kontrastreich",
            "PDP -> Add to Cart",
            "Der Kauf-Button ist unklar, zu tief oder kontrastarm; Besucher finden den nächsten Schritt nicht sofort.",
            "Sticky ATC-Button in Brand-Kontrastfarbe, Preis + USP-Bullets above the fold.",
            lift=0.12, effort="Medium", incremental_orders=monthly_orders * 0.12, aov=aov,
        ))
    if bad("pdp_to_atc") or "trust" in audit_areas:
        candidates.append(_fix(
            "Produkt-Reviews & Social Proof auf die PDP",
            "PDP -> Add to Cart",
            "Ohne sichtbare Bewertungen fehlt der Vertrauens-Trigger, der die Add-to-Cart-Entscheidung auslöst.",
            "Sterne-Rating oben, Review-Sektion mit Fotos, UGC und Bestseller-Hinweisen ergänzen.",
            lift=0.08, effort="Medium", incremental_orders=monthly_orders * 0.08, aov=aov,
        ))

    # --- Storefront-only issues ---------------------------------------------
    if "mobile" in audit_areas:
        candidates.append(_fix(
            "Mobile-Viewport & responsives Layout reparieren",
            "Site-wide",
            "Fehlender Viewport-Meta-Tag -> mobile Darstellung bricht; der Großteil des Traffics ist mobil.",
            "<meta name=viewport content='width=device-width, initial-scale=1'> setzen und mobil QA-testen.",
            lift=0.15, effort="Low", incremental_orders=monthly_orders * 0.15, aov=aov,
        ))
    if "speed" in audit_areas:
        candidates.append(_fix(
            "Seiten-Performance verbessern (Speed = Conversions)",
            "Site-wide",
            "Schwere Seiten und viele Third-party-Scripts verlangsamen den First Paint; jede Sekunde kostet Umsatz.",
            "Ungenutzte Apps/Scripts entfernen, Bilder komprimieren + lazy-loaden, kritisches CSS inlinen.",
            lift=0.05, effort="Medium", incremental_orders=monthly_orders * 0.05, aov=aov,
        ))

    # Rank by monthly revenue impact, keep the top 5.
    candidates.sort(key=lambda f: f["revenue_impact_monthly"], reverse=True)
    return candidates[:5]


def pick_ship_this_week(fixes: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Best impact-per-effort pick, favouring low-effort wins."""
    if not fixes:
        return None
    effort_weight = {"Low": 1.0, "Medium": 2.0, "High": 3.0}
    return max(fixes, key=lambda f: f["revenue_impact_monthly"] / effort_weight.get(f["effort"], 2.0))


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

CSS = """
:root { color-scheme: dark; }
* { box-sizing: border-box; margin: 0; padding: 0; }
body {
  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Inter, Roboto, sans-serif;
  background: #0b0f14; color: #e6ebf2; line-height: 1.55;
  padding: 48px 20px; -webkit-font-smoothing: antialiased;
}
.wrap { max-width: 960px; margin: 0 auto; }
header { border-bottom: 1px solid #1c2530; padding-bottom: 24px; margin-bottom: 40px; }
.brand { color: #2EA3A5; font-weight: 700; letter-spacing: .08em; text-transform: uppercase; font-size: 12px; }
h1 { font-size: 30px; margin: 8px 0 4px; font-weight: 700; }
h2 { font-size: 19px; margin: 40px 0 16px; font-weight: 600; }
.muted { color: #8a94a6; font-size: 14px; }
.kpis { display: grid; grid-template-columns: repeat(4, 1fr); gap: 14px; margin: 8px 0 8px; }
.kpi { background: #111823; border: 1px solid #1c2530; border-radius: 12px; padding: 18px; }
.kpi .val { font-size: 24px; font-weight: 700; }
.kpi .lbl { color: #8a94a6; font-size: 12px; text-transform: uppercase; letter-spacing: .05em; margin-top: 4px; }
table { width: 100%; border-collapse: collapse; margin-top: 8px; font-size: 14px; }
th, td { text-align: left; padding: 12px 14px; border-bottom: 1px solid #1c2530; }
th { color: #8a94a6; font-weight: 600; font-size: 12px; text-transform: uppercase; letter-spacing: .05em; }
.badge { display: inline-block; padding: 3px 10px; border-radius: 999px; font-size: 11px; font-weight: 700;
  letter-spacing: .04em; }
.leak { background: linear-gradient(135deg, #1a1015, #14181f); border: 1px solid #33212a;
  border-left: 4px solid #ff5c72; border-radius: 12px; padding: 22px 24px; margin-top: 8px; }
.leak h3 { font-size: 17px; margin-bottom: 8px; }
.fix { background: #111823; border: 1px solid #1c2530; border-radius: 12px; padding: 20px 22px; margin-bottom: 14px; }
.fix .row { display: flex; justify-content: space-between; align-items: baseline; gap: 12px; flex-wrap: wrap; }
.fix h3 { font-size: 16px; }
.fix .impact { color: #5ad19b; font-weight: 700; font-size: 16px; white-space: nowrap; }
.fix .meta { color: #8a94a6; font-size: 12px; margin: 6px 0 10px; }
.fix p { font-size: 14px; color: #c4ccd8; }
.fix .action { margin-top: 8px; font-size: 14px; }
.ship { background: linear-gradient(135deg, #10201f, #0f1a1a); border: 1px solid #1f4a48;
  border-left: 4px solid #2EA3A5; border-radius: 12px; padding: 22px 24px; margin-top: 8px; }
.rank { color: #2EA3A5; font-weight: 700; margin-right: 8px; }
footer { margin-top: 48px; padding-top: 20px; border-top: 1px solid #1c2530; color: #8a94a6; font-size: 12px; }
a { color: #2EA3A5; }
"""


def _badge(status: str) -> str:
    label, color = STATUS_LABEL.get(status, STATUS_LABEL["unknown"])
    return f'<span class="badge" style="background:{color}22;color:{color};">{label}</span>'


def _stage_rows(funnel: Dict[str, Any]) -> str:
    rows = []
    for s in funnel.get("stages", []):
        band = f"{s['benchmark_low']:.0f}-{s['benchmark_high']:.0f}%"
        rows.append(
            f"<tr><td>{esc(s['label'])}</td><td>{fmt_pct(s.get('value'))}</td>"
            f"<td class='muted'>{band}</td><td>{_badge(s['status'])}</td></tr>"
        )
    return "\n".join(rows)


def _attribution_rows(attribution: Dict[str, Any], currency: str) -> str:
    rows = []
    for r in (attribution.get("by_source") or [])[:8]:
        rows.append(
            f"<tr><td>{esc(r['key'])}</td><td>{r['orders']}</td>"
            f"<td>{fmt_money(r['revenue'], currency)}</td></tr>"
        )
    return "\n".join(rows) or "<tr><td colspan='3' class='muted'>Keine Attribution verfügbar.</td></tr>"


def _fix_cards(fixes: List[Dict[str, Any]], currency: str) -> str:
    cards = []
    for i, f in enumerate(fixes, 1):
        cards.append(
            f"<div class='fix'>"
            f"<div class='row'><h3><span class='rank'>#{i}</span>{esc(f['title'])}</h3>"
            f"<span class='impact'>+{fmt_money(f['revenue_impact_monthly'], currency)}/Monat</span></div>"
            f"<div class='meta'>Stage: {esc(f['stage'])} &middot; Est. Lift: {f['est_lift_pct']}% &middot; "
            f"Aufwand: {esc(f['effort'])} &middot; +{f['incremental_orders_monthly']:.0f} Orders/Monat</div>"
            f"<p><strong>Root Cause:</strong> {esc(f['root_cause'])}</p>"
            f"<p class='action'><strong>Fix:</strong> {esc(f['action'])}</p>"
            f"</div>"
        )
    return "\n".join(cards)


def render_html(funnel: Dict[str, Any], fixes: List[Dict[str, Any]],
                leak: Optional[Dict[str, Any]], ship: Optional[Dict[str, Any]],
                audit: Optional[Dict[str, Any]]) -> str:
    currency = funnel.get("currency", "")
    orders = funnel.get("orders", {})
    fu = funnel.get("funnel", {})
    generated = funnel.get("generated_at", datetime.now(TZ).isoformat())

    leak_html = (
        f"<div class='leak'><h3>{esc(leak['label'])} &mdash; {fmt_pct(leak.get('value'))} "
        f"(Benchmark {leak['benchmark_low']:.0f}-{leak['benchmark_high']:.0f}%)</h3>"
        f"<p class='muted'>Das ist die größte Conversion-Lücke im gemessenen Funnel. "
        f"Jeder Prozentpunkt hier schlägt am stärksten auf den Umsatz durch.</p></div>"
        if leak else "<p class='muted'>Zu wenig Daten, um einen klaren Leak zu bestimmen.</p>"
    )

    ship_html = (
        f"<div class='ship'><h3>{esc(ship['title'])}</h3>"
        f"<p class='muted'>Stage: {esc(ship['stage'])} &middot; Aufwand: {esc(ship['effort'])} &middot; "
        f"geschätzt +{fmt_money(ship['revenue_impact_monthly'], currency)}/Monat</p>"
        f"<p class='action'>{esc(ship['action'])}</p></div>"
        if ship else "<p class='muted'>Keine Fixes generiert.</p>"
    )

    audit_summary = ""
    if audit:
        s = audit.get("summary", {})
        audit_summary = (
            f"<h2>Storefront UX-Audit</h2>"
            f"<p class='muted'>Gecrawlt: {esc(audit.get('base_url'))} &middot; "
            f"{s.get('high', 0)} hoch / {s.get('medium', 0)} mittel / {s.get('low', 0)} niedrig</p>"
            "<table><thead><tr><th>Seite</th><th>Bereich</th><th>Schweregrad</th><th>Befund</th></tr></thead><tbody>"
            + "\n".join(
                f"<tr><td>{esc(f['page'])}</td><td>{esc(f['area'])}</td>"
                f"<td>{esc(f['severity'])}</td><td>{esc(f['message'])}</td></tr>"
                for f in (audit.get("findings") or [])[:12]
            )
            + "</tbody></table>"
        )

    return f"""<!DOCTYPE html>
<html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CRO Audit &mdash; {esc(funnel.get('store'))}</title>
<style>{CSS}</style></head>
<body><div class="wrap">
<header>
  <div class="brand">eCom OS &middot; Shopify CRO Agent</div>
  <h1>Conversion-Rate-Audit</h1>
  <p class="muted">{esc(funnel.get('store'))} &middot; letzte {esc(funnel.get('window_days'))} Tage &middot;
     erstellt {esc(generated[:16].replace('T', ' '))}</p>
</header>

<div class="kpis">
  <div class="kpi"><div class="val">{orders.get('count', 0)}</div><div class="lbl">Orders</div></div>
  <div class="kpi"><div class="val">{fmt_money(orders.get('aov', 0), currency)}</div><div class="lbl">AOV</div></div>
  <div class="kpi"><div class="val">{fmt_pct(fu.get('checkout_to_purchase_rate'))}</div><div class="lbl">Checkout &rarr; Kauf</div></div>
  <div class="kpi"><div class="val">{fmt_pct(fu.get('cart_abandonment_rate'))}</div><div class="lbl">Cart-Abbruch</div></div>
</div>

<h2>Funnel-Snapshot</h2>
<table><thead><tr><th>Stage</th><th>Rate</th><th>Benchmark</th><th>Status</th></tr></thead>
<tbody>{_stage_rows(funnel)}</tbody></table>

<h2>Größter Leak &amp; Root Cause</h2>
{leak_html}

<h2>5 priorisierte Fixes (nach Umsatz-Impact)</h2>
{_fix_cards(fixes, currency)}

<h2>Diese Woche shippen</h2>
{ship_html}

<h2>Attribution (Umsatz nach Quelle)</h2>
<table><thead><tr><th>Quelle</th><th>Orders</th><th>Umsatz</th></tr></thead>
<tbody>{_attribution_rows(funnel.get('attribution', {}), currency)}</tbody></table>

{audit_summary}

<footer>
  Datenquelle: eigene Shopify Admin API ({esc(funnel.get('api_version'))}) + Live-Storefront-Crawl.
  Umsatz-Impact sind Schätzungen auf Basis der gemessenen Volumina, keine Garantien.<br>
  Erstellt mit dem Shopify CRO Agent &middot; eCom OS / Phillip Pauli &middot;
  <a href="https://www.phillippauli.com">phillippauli.com</a>
</footer>
</div></body></html>"""


def render_markdown(funnel: Dict[str, Any], fixes: List[Dict[str, Any]],
                    leak: Optional[Dict[str, Any]], ship: Optional[Dict[str, Any]],
                    audit: Optional[Dict[str, Any]]) -> str:
    currency = funnel.get("currency", "")
    orders = funnel.get("orders", {})
    fu = funnel.get("funnel", {})
    lines: List[str] = []
    lines.append(f"# Shopify CRO Audit — {funnel.get('store')}")
    lines.append("")
    lines.append(f"_Letzte {funnel.get('window_days')} Tage · erstellt {funnel.get('generated_at', '')[:16]}_")
    lines.append("")
    lines.append(f"- Orders: **{orders.get('count', 0)}**")
    lines.append(f"- AOV: **{fmt_money(orders.get('aov', 0), currency)}**")
    lines.append(f"- Checkout → Kauf: **{fmt_pct(fu.get('checkout_to_purchase_rate'))}**")
    lines.append(f"- Cart-Abbruch: **{fmt_pct(fu.get('cart_abandonment_rate'))}**")
    lines.append("")
    lines.append("## Funnel-Snapshot")
    lines.append("")
    lines.append("| Stage | Rate | Benchmark | Status |")
    lines.append("|---|---|---|---|")
    for s in funnel.get("stages", []):
        band = f"{s['benchmark_low']:.0f}-{s['benchmark_high']:.0f}%"
        status = STATUS_LABEL.get(s["status"], STATUS_LABEL["unknown"])[0]
        lines.append(f"| {s['label']} | {fmt_pct(s.get('value'))} | {band} | {status} |")
    lines.append("")
    lines.append("## Größter Leak & Root Cause")
    lines.append("")
    if leak:
        lines.append(f"**{leak['label']} — {fmt_pct(leak.get('value'))}** "
                     f"(Benchmark {leak['benchmark_low']:.0f}-{leak['benchmark_high']:.0f}%). "
                     "Größte Conversion-Lücke im Funnel; hier hebelt jeder Prozentpunkt den meisten Umsatz.")
    else:
        lines.append("_Zu wenig Daten für einen klaren Leak._")
    lines.append("")
    lines.append("## 5 priorisierte Fixes")
    lines.append("")
    for i, f in enumerate(fixes, 1):
        lines.append(f"### #{i} {f['title']}")
        lines.append(f"- Stage: {f['stage']} · Est. Lift: {f['est_lift_pct']}% · Aufwand: {f['effort']}")
        lines.append(f"- Umsatz-Impact: **+{fmt_money(f['revenue_impact_monthly'], currency)}/Monat** "
                     f"(+{f['incremental_orders_monthly']:.0f} Orders/Monat)")
        lines.append(f"- Root Cause: {f['root_cause']}")
        lines.append(f"- Fix: {f['action']}")
        lines.append("")
    lines.append("## Diese Woche shippen")
    lines.append("")
    if ship:
        lines.append(f"**{ship['title']}** — {ship['action']} "
                     f"(geschätzt +{fmt_money(ship['revenue_impact_monthly'], currency)}/Monat, Aufwand {ship['effort']}).")
    else:
        lines.append("_Keine Fixes generiert._")
    lines.append("")
    lines.append("## Attribution (Umsatz nach Quelle)")
    lines.append("")
    lines.append("| Quelle | Orders | Umsatz |")
    lines.append("|---|---|---|")
    for r in (funnel.get("attribution", {}).get("by_source") or [])[:8]:
        lines.append(f"| {r['key']} | {r['orders']} | {fmt_money(r['revenue'], currency)} |")
    lines.append("")
    if audit:
        s = audit.get("summary", {})
        lines.append("## Storefront UX-Audit")
        lines.append("")
        lines.append(f"Gecrawlt: {audit.get('base_url')} — "
                     f"{s.get('high', 0)} hoch / {s.get('medium', 0)} mittel / {s.get('low', 0)} niedrig")
        lines.append("")
        for f in (audit.get("findings") or [])[:12]:
            lines.append(f"- [{f['severity']}] ({f['page']}/{f['area']}) {f['message']}")
        lines.append("")
    lines.append("---")
    lines.append("Datenquelle: eigene Shopify Admin API + Live-Storefront-Crawl. "
                 "Umsatz-Impact = Schätzung, keine Garantie.")
    lines.append("Erstellt mit dem Shopify CRO Agent · eCom OS / Phillip Pauli · https://www.phillippauli.com")
    return "\n".join(lines)


def build_report(funnel: Dict[str, Any], audit: Optional[Dict[str, Any]] = None,
                 fixes: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    if fixes is None:
        fixes = generate_fixes(funnel, audit)
    leak = identify_biggest_leak(funnel)
    ship = pick_ship_this_week(fixes)
    return {
        "html": render_html(funnel, fixes, leak, ship, audit),
        "markdown": render_markdown(funnel, fixes, leak, ship, audit),
        "fixes": fixes,
        "biggest_leak": leak,
        "ship_this_week": ship,
    }


def _load_json(path: Optional[str]) -> Optional[Dict[str, Any]]:
    if not path or not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def main() -> None:
    parser = argparse.ArgumentParser(description="Build the CRO report (HTML + markdown).")
    parser.add_argument("--funnel", default="data/funnel.json", help="Funnel JSON from pull_funnel.py.")
    parser.add_argument("--audit", default="data/storefront.json", help="Audit JSON from audit_storefront.py.")
    parser.add_argument("--out-dir", default="outputs", help="Output directory.")
    args = parser.parse_args()

    funnel = _load_json(args.funnel)
    if funnel is None:
        raise SystemExit(f"Funnel data not found: {args.funnel} (run pull_funnel.py first).")
    audit = _load_json(args.audit)

    report = build_report(funnel, audit)
    os.makedirs(args.out_dir, exist_ok=True)
    html_path = os.path.join(args.out_dir, "cro-report.html")
    md_path = os.path.join(args.out_dir, "cro-report.md")
    with open(html_path, "w", encoding="utf-8") as fh:
        fh.write(report["html"])
    with open(md_path, "w", encoding="utf-8") as fh:
        fh.write(report["markdown"])

    print(f"HTML report:     {html_path}")
    print(f"Markdown report: {md_path}")
    if report["ship_this_week"]:
        print(f"Ship this week:  {report['ship_this_week']['title']}")


if __name__ == "__main__":
    main()
