"""Thin client for the Diavgeia OpenData REST API.

Docs: https://diavgeia.gov.gr/api/help  (base: https://diavgeia.gov.gr/opendata)

Only public, unauthenticated endpoints are used.  The client is polite by
default (delay between calls, retries with back-off) and pages through
search results in date windows so that no single query gets too large.
"""
from __future__ import annotations

import datetime as dt
import logging
import time
from typing import Any, Iterator

import requests

log = logging.getLogger(__name__)

BASE_URL = "https://diavgeia.gov.gr/opendata"
MAX_PAGE_SIZE = 500


class DiavgeiaError(RuntimeError):
    pass


class DiavgeiaClient:
    def __init__(
        self,
        base_url: str = BASE_URL,
        delay: float = 0.5,
        timeout: float = 60,
        retries: int = 5,
        session: requests.Session | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.delay = delay
        self.timeout = timeout
        self.retries = retries
        self.session = session or requests.Session()
        self.session.headers.update(
            {"Accept": "application/json", "User-Agent": "diavgeia-kg/0.1 (research client)"}
        )
        self._last_call = 0.0

    # ------------------------------------------------------------------ http
    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        url = f"{self.base_url}/{path.lstrip('/')}"
        for attempt in range(1, self.retries + 1):
            wait = self.delay - (time.monotonic() - self._last_call)
            if wait > 0:
                time.sleep(wait)
            self._last_call = time.monotonic()
            try:
                resp = self.session.get(url, params=params, timeout=self.timeout)
            except requests.RequestException as exc:
                err: Exception = exc
            else:
                if resp.status_code == 200:
                    return resp.json()
                if resp.status_code == 404:
                    return None
                err = DiavgeiaError(f"HTTP {resp.status_code} for {resp.url}: {resp.text[:200]}")
                if resp.status_code < 500 and resp.status_code != 429:
                    raise err
            backoff = min(60, 2 ** attempt)
            log.warning("attempt %d/%d failed (%s); retrying in %ss", attempt, self.retries, err, backoff)
            time.sleep(backoff)
        raise DiavgeiaError(f"giving up on {url}")

    # ------------------------------------------------------------ reference
    def organizations(self, status: str | None = "active", category: str | None = None) -> list[dict]:
        params = {k: v for k, v in {"status": status, "category": category}.items() if v}
        data = self.get("organizations", params) or {}
        return data.get("organizations", [])

    def organization(self, uid: str) -> dict | None:
        return self.get(f"organizations/{uid}")

    def units(self, org_uid: str) -> list[dict]:
        return (self.get(f"organizations/{org_uid}/units") or {}).get("units", [])

    def signers(self, org_uid: str) -> list[dict]:
        return (self.get(f"organizations/{org_uid}/signers") or {}).get("signers", [])

    def decision_types(self) -> list[dict]:
        return (self.get("types") or {}).get("decisionTypes", [])

    def decision(self, ada: str) -> dict | None:
        return self.get(f"decisions/{ada}")

    # --------------------------------------------------------------- search
    def search_page(self, page: int = 0, size: int = MAX_PAGE_SIZE, **filters: Any) -> dict:
        params: dict[str, Any] = {"page": page, "size": min(size, MAX_PAGE_SIZE)}
        for key, value in filters.items():
            if value is None:
                continue
            if isinstance(value, (dt.date, dt.datetime)):
                value = value.strftime("%Y-%m-%d")
            params[key] = value
        return self.get("search", params) or {}

    def search(self, **filters: Any) -> Iterator[dict]:
        """Yield every decision matching the filters, following pagination.

        Useful filters: org, type, unit, signer, from_issue_date,
        to_issue_date, from_date, to_date (publication), status.
        """
        page = 0
        while True:
            data = self.search_page(page=page, **filters)
            decisions = data.get("decisions") or []
            yield from decisions
            info = data.get("info") or {}
            total = int(info.get("total") or 0)
            size = int(info.get("size") or MAX_PAGE_SIZE)
            page += 1
            if not decisions or page * size >= total:
                break

    def search_windowed(
        self,
        start: dt.date,
        end: dt.date,
        window_days: int = 31,
        **filters: Any,
    ) -> Iterator[tuple[dt.date, dt.date, list[dict]]]:
        """Split [start, end] into windows and search each one.

        Yields (window_start, window_end, decisions) so callers can
        checkpoint progress per window.
        """
        cur = start
        while cur <= end:
            w_end = min(end, cur + dt.timedelta(days=window_days - 1))
            decisions = list(self.search(from_issue_date=cur, to_issue_date=w_end, **filters))
            yield cur, w_end, decisions
            cur = w_end + dt.timedelta(days=1)
