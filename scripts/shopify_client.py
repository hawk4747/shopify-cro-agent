"""Shopify Admin GraphQL API client.

Talks directly to the merchant's OWN Shopify store. No third-party services,
no external analytics, no middleman API. Everything runs against
https://{store}.myshopify.com/admin/api/{version}/graphql.json

Auth (both supported):
  1. Permanent Admin API access token, prefix ``shpat_`` (from a legacy custom
     app under Settings > Apps and sales channels > Develop apps, if the store
     already has one).
  2. Custom app via client credentials grant (the 2026 Dev-Dashboard flow):
     POST /admin/oauth/access_token with grant_type=client_credentials to mint a
     short-lived token (~24h). The client re-mints automatically.

API version is pinned to 2026-07.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional

import requests

API_VERSION = "2026-07"
DEFAULT_TIMEOUT = 30
# Below this many available cost points we pause and let the bucket refill.
COST_BUFFER = 100


class ShopifyError(RuntimeError):
    """Raised when the Shopify Admin API returns an error we cannot recover from."""


def load_env(path: str = ".env") -> None:
    """Minimal .env loader. Sets keys into os.environ only if not already set.

    Avoids a hard dependency on python-dotenv so the client stays self-contained.
    """
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


def _dig(data: Optional[Dict[str, Any]], path: str) -> Any:
    """Walk a dotted path through nested dicts. Returns None if any hop is missing."""
    cur: Any = data
    for part in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
        if cur is None:
            return None
    return cur


@dataclass
class ShopifyClient:
    store: str
    access_token: Optional[str] = None
    client_id: Optional[str] = None
    client_secret: Optional[str] = None
    api_version: str = API_VERSION
    session: requests.Session = field(default_factory=requests.Session)
    store_domain: str = field(init=False, default="")
    _token_minted_at: float = field(init=False, default=0.0)

    def __post_init__(self) -> None:
        self.store_domain = self._normalize_domain(self.store)
        if not self.access_token:
            if self.client_id and self.client_secret:
                self._mint_token()
            else:
                raise ShopifyError(
                    "No auth provided. Set SHOPIFY_ADMIN_TOKEN (shpat_...) or "
                    "SHOPIFY_CLIENT_ID + SHOPIFY_CLIENT_SECRET."
                )

    # -- construction -----------------------------------------------------

    @classmethod
    def from_env(cls, env_path: str = ".env") -> "ShopifyClient":
        load_env(env_path)
        store = os.environ.get("SHOPIFY_STORE")
        if not store:
            raise ShopifyError("SHOPIFY_STORE is not set (e.g. 'my-store' or 'my-store.myshopify.com').")
        return cls(
            store=store,
            access_token=os.environ.get("SHOPIFY_ADMIN_TOKEN") or None,
            client_id=os.environ.get("SHOPIFY_CLIENT_ID") or None,
            client_secret=os.environ.get("SHOPIFY_CLIENT_SECRET") or None,
        )

    @staticmethod
    def _normalize_domain(store: str) -> str:
        s = store.strip().lower().replace("https://", "").replace("http://", "").rstrip("/")
        # Strip any path if a full URL was pasted.
        s = s.split("/")[0]
        if not s.endswith(".myshopify.com"):
            s = f"{s}.myshopify.com"
        return s

    @property
    def endpoint(self) -> str:
        return f"https://{self.store_domain}/admin/api/{self.api_version}/graphql.json"

    def _can_mint(self) -> bool:
        return bool(self.client_id and self.client_secret)

    def _headers(self) -> Dict[str, str]:
        return {
            "X-Shopify-Access-Token": self.access_token or "",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    # -- auth -------------------------------------------------------------

    def _mint_token(self) -> None:
        """Exchange client credentials for a short-lived (~24h) Admin API token."""
        url = f"https://{self.store_domain}/admin/oauth/access_token"
        resp = self.session.post(
            url,
            data={
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            },
            timeout=DEFAULT_TIMEOUT,
        )
        resp.raise_for_status()
        body = resp.json()
        token = body.get("access_token")
        if not token:
            raise ShopifyError(f"client_credentials grant returned no access_token: {body}")
        self.access_token = token
        self._token_minted_at = time.time()

    # -- transport --------------------------------------------------------

    def _post(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        resp = self.session.post(
            self.endpoint, headers=self._headers(), json=payload, timeout=DEFAULT_TIMEOUT
        )
        # Token expired mid-run: re-mint once (only possible with client creds).
        if resp.status_code == 401 and self._can_mint():
            self._mint_token()
            resp = self.session.post(
                self.endpoint, headers=self._headers(), json=payload, timeout=DEFAULT_TIMEOUT
            )
        # Hard HTTP rate limit (rare on GraphQL, which prefers cost-based throttling).
        if resp.status_code == 429:
            retry_after = float(resp.headers.get("Retry-After", "2") or 2)
            time.sleep(min(retry_after, 10.0))
            return {"errors": [{"message": "HTTP 429", "extensions": {"code": "THROTTLED"}}]}
        resp.raise_for_status()
        return resp.json()

    @staticmethod
    def _is_throttled(errors: List[Dict[str, Any]]) -> bool:
        for err in errors:
            code = (err.get("extensions") or {}).get("code")
            if code == "THROTTLED":
                return True
        return False

    def _pace(self, body: Dict[str, Any]) -> None:
        """Pause proactively when the cost bucket runs low.

        Reads extensions.cost.throttleStatus.currentlyAvailable / restoreRate and
        sleeps just long enough to refill a safe buffer before the next call.
        """
        cost = _dig(body, "extensions.cost") or {}
        throttle = cost.get("throttleStatus") or {}
        available = throttle.get("currentlyAvailable")
        restore = throttle.get("restoreRate")
        if available is None or not restore:
            return
        if available < COST_BUFFER:
            need = COST_BUFFER - available
            time.sleep(min(need / restore, 5.0))

    def _throttle_wait(self, body: Dict[str, Any], attempt: int) -> None:
        """Wait for enough cost points to become available after a THROTTLED error."""
        cost = _dig(body, "extensions.cost") or {}
        throttle = cost.get("throttleStatus") or {}
        available = throttle.get("currentlyAvailable") or 0
        restore = throttle.get("restoreRate") or 50
        requested = cost.get("requestedQueryCost") or COST_BUFFER
        deficit = max(requested - available, restore)
        wait = min(deficit / restore, 10.0)
        # Back off a bit more on repeated throttling.
        time.sleep(wait + attempt)

    # -- GraphQL ----------------------------------------------------------

    def graphql(
        self,
        query: str,
        variables: Optional[Dict[str, Any]] = None,
        max_retries: int = 5,
    ) -> Dict[str, Any]:
        """Run a GraphQL query and return the ``data`` object.

        Retries on THROTTLED responses using cost-based backoff. Raises
        ShopifyError on any other GraphQL error.
        """
        payload = {"query": query, "variables": variables or {}}
        last_errors: Any = None
        for attempt in range(max_retries):
            body = self._post(payload)
            errors = body.get("errors")
            if errors:
                last_errors = errors
                if self._is_throttled(errors):
                    self._throttle_wait(body, attempt)
                    continue
                raise ShopifyError(f"GraphQL error: {errors}")
            self._pace(body)
            return body.get("data") or {}
        raise ShopifyError(f"Exceeded {max_retries} retries after THROTTLED responses: {last_errors}")

    def paginate(
        self,
        query: str,
        node_path: str,
        variables: Optional[Dict[str, Any]] = None,
        page_size: int = 250,
        max_pages: int = 400,
    ) -> Iterator[Dict[str, Any]]:
        """Yield nodes from a cursor-paginated connection.

        The query MUST accept ``$first: Int!`` and ``$cursor: String`` and return
        the connection at ``node_path`` (dotted) with
        ``edges { node { ... } } pageInfo { hasNextPage endCursor }``.
        """
        variables = dict(variables or {})
        cursor: Optional[str] = None
        for _ in range(max_pages):
            variables["first"] = page_size
            variables["cursor"] = cursor
            data = self.graphql(query, variables)
            conn = _dig(data, node_path)
            if not conn:
                return
            for edge in conn.get("edges", []):
                node = edge.get("node")
                if node is not None:
                    yield node
            page_info = conn.get("pageInfo") or {}
            if not page_info.get("hasNextPage"):
                return
            cursor = page_info.get("endCursor")
