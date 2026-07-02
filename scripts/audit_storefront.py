"""Crawl the live storefront and flag CRO / UX issues.

Uses only ``requests`` + the Python standard library HTML parser. No paid
crawler, no headless-browser service. It fetches the homepage, a product page
(PDP) and the cart page, then checks for the conversion levers that most often
leak revenue:

  - page weight / speed hints (HTML bytes, script + image counts, response time)
  - above-the-fold add-to-cart CTA
  - trust signals (guarantees, secure checkout, reviews, return policy)
  - visible form-field count (friction)
  - mobile viewport meta tag
  - express / accelerated checkout hints (Shop Pay, Apple Pay, PayPal, ...)

Run:
  python scripts/audit_storefront.py --base-url https://shop.example.com \
      --output data/storefront.json
"""
from __future__ import annotations

import argparse
import json
import os
import re
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import requests

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 shopify-cro-agent/1.0"
)
DEFAULT_TIMEOUT = 20

# Thresholds for the "hint" checks (deliberately conservative).
MAX_HTML_KB = 500
MAX_SCRIPTS = 30
MAX_IMAGES = 60
SLOW_TTFB_SECONDS = 1.5
MAX_FORM_FIELDS = 8

TRUST_KEYWORDS = [
    "money-back", "money back", "guarantee", "garantie", "secure checkout",
    "sicherer checkout", "ssl", "verschlüsselt", "encrypted", "trusted",
    "trustpilot", "reviews", "bewertungen", "rating", "sterne", "star rating",
    "free returns", "kostenlose rücksendung", "rückgabe", "return policy",
]
ATC_KEYWORDS = ["add to cart", "in den warenkorb", "add to bag", "buy now", "jetzt kaufen"]
EXPRESS_PAY_KEYWORDS = [
    "shop pay", "shopify-payment-button", "apple pay", "google pay", "gpay",
    "paypal", "amazon pay", "klarna", "dynamic-checkout", "accelerated checkout",
]


class PageAnalyzer(HTMLParser):
    """Collects the structural signals we care about from a single page."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.scripts: List[str] = []
        self.stylesheets: List[str] = []
        self.images: List[str] = []
        self.visible_inputs = 0
        self.selects = 0
        self.textareas = 0
        self.forms = 0
        self.buttons = 0
        self.links: List[str] = []
        self.has_viewport = False
        self.viewport_content = ""
        self.title: Optional[str] = None
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        a = {k: (v or "") for k, v in attrs}
        if tag == "script":
            self.scripts.append(a.get("src", "inline"))
        elif tag == "link" and "stylesheet" in a.get("rel", "").lower():
            self.stylesheets.append(a.get("href", ""))
        elif tag == "img":
            self.images.append(a.get("src", ""))
        elif tag == "input":
            input_type = a.get("type", "text").lower()
            if input_type not in ("hidden", "submit", "button", "image", "reset"):
                self.visible_inputs += 1
        elif tag == "select":
            self.selects += 1
        elif tag == "textarea":
            self.textareas += 1
        elif tag == "form":
            self.forms += 1
        elif tag == "button":
            self.buttons += 1
        elif tag == "a":
            self.links.append(a.get("href", ""))
        elif tag == "meta" and a.get("name", "").lower() == "viewport":
            self.has_viewport = True
            self.viewport_content = a.get("content", "")
        elif tag == "title":
            self._in_title = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title = (self.title or "") + data.strip()

    @property
    def form_field_count(self) -> int:
        return self.visible_inputs + self.selects + self.textareas


def fetch(url: str) -> Dict[str, Any]:
    """Fetch a URL. Returns a dict with status, html, bytes, ttfb and an error field."""
    try:
        resp = requests.get(
            url,
            headers={"User-Agent": USER_AGENT, "Accept-Language": "de,en;q=0.8"},
            timeout=DEFAULT_TIMEOUT,
            allow_redirects=True,
        )
    except requests.RequestException as exc:
        return {"url": url, "ok": False, "error": str(exc), "html": "", "bytes": 0, "status": None, "ttfb": None}
    return {
        "url": resp.url,
        "ok": resp.ok,
        "error": None,
        "status": resp.status_code,
        "html": resp.text,
        "bytes": len(resp.content),
        "ttfb": resp.elapsed.total_seconds(),
    }


def discover_product_url(base_url: str, homepage_html: str) -> Optional[str]:
    """Find the first /products/ link on the homepage."""
    for match in re.finditer(r'href=["\']([^"\']*/products/[^"\'#?]+)', homepage_html, re.IGNORECASE):
        href = match.group(1)
        return urljoin(base_url, href)
    return None


def _contains_any(text: str, needles: List[str]) -> List[str]:
    low = text.lower()
    return [n for n in needles if n in low]


def analyze_page(page: Dict[str, Any], role: str) -> Dict[str, Any]:
    """Parse one fetched page and return structural metrics + role-specific findings."""
    html = page.get("html", "") or ""
    analyzer = PageAnalyzer()
    if html:
        analyzer.feed(html)

    html_kb = round(page.get("bytes", 0) / 1024.0, 1)
    findings: List[Dict[str, str]] = []

    def add(severity: str, area: str, message: str) -> None:
        findings.append({"page": role, "severity": severity, "area": area, "message": message})

    if not page.get("ok"):
        add("high", "availability", f"Page konnte nicht geladen werden (status {page.get('status')}, {page.get('error')}).")
        return {"role": role, "url": page.get("url"), "reachable": False, "findings": findings, "metrics": {}}

    # Mobile viewport (all pages).
    if not analyzer.has_viewport:
        add("high", "mobile", "Kein <meta name=viewport> gefunden -> mobile Darstellung vermutlich kaputt.")

    # Page weight / speed hints (all pages).
    if html_kb > MAX_HTML_KB:
        add("medium", "speed", f"HTML ist {html_kb} KB (> {MAX_HTML_KB} KB) -> langsamer First Paint auf Mobile.")
    if len(analyzer.scripts) > MAX_SCRIPTS:
        add("medium", "speed", f"{len(analyzer.scripts)} <script>-Tags -> Third-party/App-Bloat bremst die Seite.")
    if len(analyzer.images) > MAX_IMAGES:
        add("low", "speed", f"{len(analyzer.images)} Bilder -> Lazy-Loading / Kompression prüfen.")
    ttfb = page.get("ttfb")
    if ttfb and ttfb > SLOW_TTFB_SECONDS:
        add("medium", "speed", f"Antwortzeit {round(ttfb, 2)} s (> {SLOW_TTFB_SECONDS} s) -> Server/Theme zu langsam.")

    # Trust signals (all pages, most important on PDP + cart).
    trust_hits = _contains_any(html, TRUST_KEYWORDS)
    if len(trust_hits) < 2 and role in ("pdp", "cart", "home"):
        add("medium", "trust", "Kaum Trust-Signale erkannt (Garantie, sicherer Checkout, Reviews, Rückgabe).")

    if role == "pdp":
        atc_hits = _contains_any(html, ATC_KEYWORDS)
        if not atc_hits:
            add("high", "cta", "Kein Add-to-Cart-CTA im PDP-HTML gefunden -> Kauf-Button unklar oder JS-only.")
        express_hits = _contains_any(html, EXPRESS_PAY_KEYWORDS)
        if not express_hits:
            add("medium", "express_pay", "Keine Express-Checkout-Buttons (Shop Pay / Apple Pay / PayPal) auf der PDP.")

    if role == "cart":
        express_hits = _contains_any(html, EXPRESS_PAY_KEYWORDS)
        if not express_hits:
            add("high", "express_pay", "Kein Express-Checkout im Warenkorb -> jeder Kauf zwingt durch den vollen Checkout.")
        if analyzer.form_field_count > MAX_FORM_FIELDS:
            add("medium", "friction", f"{analyzer.form_field_count} sichtbare Formularfelder -> Checkout-Reibung reduzieren.")

    metrics = {
        "html_kb": html_kb,
        "ttfb_seconds": None if ttfb is None else round(ttfb, 2),
        "scripts": len(analyzer.scripts),
        "stylesheets": len(analyzer.stylesheets),
        "images": len(analyzer.images),
        "form_fields": analyzer.form_field_count,
        "buttons": analyzer.buttons,
        "has_viewport": analyzer.has_viewport,
        "trust_signals": trust_hits,
        "title": analyzer.title,
    }
    return {"role": role, "url": page.get("url"), "reachable": True, "findings": findings, "metrics": metrics}


def audit_storefront(base_url: str, product_url: Optional[str] = None) -> Dict[str, Any]:
    base_url = base_url.rstrip("/")
    parsed = urlparse(base_url)
    if not parsed.scheme:
        base_url = "https://" + base_url

    pages: Dict[str, Dict[str, Any]] = {}

    home = fetch(base_url)
    pages["home"] = analyze_page(home, "home")

    if not product_url and home.get("ok"):
        product_url = discover_product_url(base_url, home.get("html", ""))

    if product_url:
        pdp = fetch(product_url)
        pages["pdp"] = analyze_page(pdp, "pdp")
    else:
        pages["pdp"] = {
            "role": "pdp",
            "url": None,
            "reachable": False,
            "findings": [{"page": "pdp", "severity": "low", "area": "availability",
                          "message": "Keine Produkt-URL gefunden -> --product-url manuell setzen für PDP-Audit."}],
            "metrics": {},
        }

    cart = fetch(urljoin(base_url + "/", "cart"))
    pages["cart"] = analyze_page(cart, "cart")

    all_findings: List[Dict[str, str]] = []
    for page in pages.values():
        all_findings.extend(page.get("findings", []))

    severity_rank = {"high": 0, "medium": 1, "low": 2}
    all_findings.sort(key=lambda f: severity_rank.get(f["severity"], 3))

    return {
        "base_url": base_url,
        "product_url": product_url,
        "pages": pages,
        "findings": all_findings,
        "summary": {
            "high": sum(1 for f in all_findings if f["severity"] == "high"),
            "medium": sum(1 for f in all_findings if f["severity"] == "medium"),
            "low": sum(1 for f in all_findings if f["severity"] == "low"),
        },
    }


def _derive_base_url(env_path: str) -> str:
    """Pick a storefront URL: explicit env var, or the shop's primary domain, or myshopify."""
    from shopify_client import ShopifyClient, load_env  # local import: audit can run standalone

    load_env(env_path)
    explicit = os.environ.get("SHOPIFY_STOREFRONT_URL")
    if explicit:
        return explicit
    try:
        client = ShopifyClient.from_env(env_path)
        data = client.graphql("{ shop { primaryDomain { url } } }")
        url = ((data.get("shop") or {}).get("primaryDomain") or {}).get("url")
        if url:
            return url
        return f"https://{client.store_domain}"
    except Exception:  # noqa: BLE001 - fall back to the raw myshopify domain
        store = os.environ.get("SHOPIFY_STORE", "").strip()
        store = store.replace("https://", "").replace("http://", "").rstrip("/").split("/")[0]
        if store and not store.endswith(".myshopify.com"):
            store = f"{store}.myshopify.com"
        return f"https://{store}"


def main() -> None:
    parser = argparse.ArgumentParser(description="Crawl the storefront for CRO/UX issues.")
    parser.add_argument("--base-url", default=None, help="Storefront root URL. Auto-detected if omitted.")
    parser.add_argument("--product-url", default=None, help="Specific PDP to audit (else auto-discovered).")
    parser.add_argument("--output", default="data/storefront.json", help="Where to write the JSON result.")
    parser.add_argument("--env", default=".env", help="Path to the .env file.")
    args = parser.parse_args()

    base_url = args.base_url or _derive_base_url(args.env)
    result = audit_storefront(base_url, product_url=args.product_url)

    os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2)

    s = result["summary"]
    print(f"Audited: {result['base_url']}")
    print(f"PDP: {result['product_url']}")
    print(f"Findings -> high: {s['high']}  medium: {s['medium']}  low: {s['low']}")
    print(f"Written: {args.output}")


if __name__ == "__main__":
    main()
