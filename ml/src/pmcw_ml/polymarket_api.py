"""Rate-limited, cached Polymarket Data API v2 + Gamma + CLOB read-only client.

All endpoints used here are public (no API key required). Data API v1 is
retired (HTTP 410); every Data API call uses /v2 with cursor pagination.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urlencode

import requests

DATA_API = "https://data-api.polymarket.com"
GAMMA_API = "https://gamma-api.polymarket.com"
CLOB_API = "https://clob.polymarket.com"


class RateLimiter:
    def __init__(self, rps: float) -> None:
        self.min_interval = 1.0 / max(rps, 0.1)
        self._lock = threading.Lock()
        self._next_at = 0.0

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            sleep_for = self._next_at - now
            if sleep_for > 0:
                time.sleep(sleep_for)
                now = time.monotonic()
            self._next_at = max(now, self._next_at) + self.min_interval


class SQLiteCache:
    def __init__(self, path: str | Path | None) -> None:
        self.enabled = bool(path)
        self._lock = threading.Lock()
        self._local = threading.local()
        self.path = str(path) if path else ""
        if self.enabled:
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            with self._conn() as conn:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS http_cache ("
                    " cache_key TEXT PRIMARY KEY,"
                    " payload TEXT NOT NULL,"
                    " stored_at REAL NOT NULL,"
                    " ttl_s REAL NOT NULL)"
                )
                conn.commit()

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30.0)
            self._local.conn = conn
        return conn

    @staticmethod
    def make_key(url: str, body: Any = None) -> str:
        raw = url if body is None else url + "|" + json.dumps(body, sort_keys=True)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def get(self, key: str) -> Any | None:
        if not self.enabled:
            return None
        with self._lock:
            row = self._conn().execute(
                "SELECT payload, stored_at, ttl_s FROM http_cache WHERE cache_key = ?", (key,)
            ).fetchone()
        if row is None:
            return None
        payload, stored_at, ttl_s = row
        if ttl_s > 0 and (time.time() - stored_at) > ttl_s:
            return None
        return json.loads(payload)

    def set(self, key: str, payload: Any, ttl_s: float = 0.0) -> None:
        if not self.enabled:
            return
        with self._lock:
            self._conn().execute(
                "INSERT OR REPLACE INTO http_cache (cache_key, payload, stored_at, ttl_s)"
                " VALUES (?, ?, ?, ?)",
                (key, json.dumps(payload), time.time(), ttl_s),
            )
            self._conn().commit()


class PolymarketClient:
    def __init__(
        self,
        cache_path: str | Path | None = None,
        data_rps: float = 15.0,
        gamma_rps: float = 8.0,
        clob_rps: float = 12.0,
        timeout_s: float = 20.0,
        max_retries: int = 5,
        price_history_rps: float = 12.0,
    ) -> None:
        self.cache = SQLiteCache(cache_path)
        self.timeout_s = timeout_s
        self.max_retries = max_retries
        self._limiters = {
            DATA_API: RateLimiter(data_rps),
            "prices-history": RateLimiter(price_history_rps),
            GAMMA_API: RateLimiter(gamma_rps),
            CLOB_API: RateLimiter(clob_rps),
        }
        self._local = threading.local()
        self.stats = {"requests": 0, "cache_hits": 0, "retries": 0}

    def _session(self) -> requests.Session:
        s = getattr(self._local, "session", None)
        if s is None:
            s = requests.Session()
            s.headers.update({"User-Agent": "pmcw-ml/0.1 (+read-only research)"})
            self._local.session = s
        return s

    def _limiter_for(self, base: str, path: str) -> RateLimiter:
        if path.startswith("/v2/prices-history"):
            return self._limiters["prices-history"]
        return self._limiters[base]

    def _request_json(
        self,
        method: str,
        base: str,
        path: str,
        params: dict[str, Any] | None = None,
        body: Any = None,
        ttl_s: float = 0.0,
        use_cache: bool = True,
    ) -> Any:
        query = f"{path}?{urlencode(params, doseq=True)}" if params else path
        url = base + query
        key = self.cache.make_key(url, body)
        if use_cache and method == "GET":
            cached = self.cache.get(key)
            if cached is not None:
                self.stats["cache_hits"] += 1
                return cached

        last_err: Exception | None = None
        for attempt in range(self.max_retries):
            self._limiter_for(base, path).wait()
            try:
                self.stats["requests"] += 1
                resp = self._session().request(
                    method,
                    base + path,
                    params=params,
                    json=body,
                    timeout=self.timeout_s,
                )
                if resp.status_code in (429, 500, 502, 503, 504):
                    raise requests.HTTPError(f"HTTP {resp.status_code}", response=resp)
                if resp.status_code == 410:
                    raise RuntimeError(
                        f"Retired Polymarket v1 endpoint hit at {url}; migrate caller to /v2."
                    )
                resp.raise_for_status()
                data = resp.json()
                if base == GAMMA_API and path == "/events" and isinstance(data, list):
                    # Gamma embeds full `markets` arrays (up to 15 MB per batch).
                    # Keep only scheduling & taxonomy fields we actually use.
                    data = [slim_event(ev) for ev in data if isinstance(ev, dict)]
                if use_cache and method == "GET":
                    self.cache.set(key, data, ttl_s=ttl_s)
                return data
            except (requests.RequestException, ValueError) as exc:
                last_err = exc
                status_code = getattr(getattr(exc, "response", None), "status_code", None)
                if status_code is not None and 400 <= status_code < 500 and status_code != 429:
                    # Client error (bad param / unknown id): retrying won't help.
                    break
                self.stats["retries"] += 1
                backoff = min(20.0, (2**attempt) * 0.8)
                if status_code == 429:
                    retry_after = exc.response.headers.get("Retry-After")
                    if retry_after and retry_after.isdigit():
                        backoff = max(backoff, float(retry_after))
                time.sleep(backoff)
        raise RuntimeError(f"Polymarket request failed after {self.max_retries} tries: {url}: {last_err}")

    @staticmethod
    def _chunks(seq: list[str], size: int) -> Iterable[list[str]]:
        for i in range(0, len(seq), size):
            yield seq[i : i + size]

    # ---------- Discovery ----------
    def leaderboard(self, time_period: str = "MONTH", limit: int = 100) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        cursor: str | None = None
        while len(out) < limit:
            page_size = min(100, limit - len(out))
            params: dict[str, Any] = {"time_period": time_period, "limit": page_size}
            if cursor:
                params["cursor"] = cursor  # restate identical filters on every page (v2 contract)
            res = self._request_json("GET", DATA_API, "/v2/leaderboard", params=params, ttl_s=3600)
            rows = res.get("data") or []
            if not rows:
                break
            out.extend(rows)
            cursor = (res.get("pagination") or {}).get("next_cursor")
            if not cursor:
                break
        return out[:limit]

    def discover_large_buyers(
        self, min_notional_usd: float = 500.0, pages: int = 3
    ) -> dict[str, str]:
        found: dict[str, str] = {}
        cursor: str | None = None
        for _ in range(pages):
            params: dict[str, Any] = {"limit": 1000, "side": "BUY"}
            if cursor:
                params["cursor"] = cursor  # keep side filter; cursor-only re-anchors feed!
            res = self._request_json("GET", DATA_API, "/v2/trades", params=params, use_cache=False)
            for t in res.get("data") or []:
                notional = float(t.get("size") or 0) * float(t.get("price") or 0)
                if t.get("side") == "BUY" and notional >= min_notional_usd and t.get("proxy_wallet"):
                    name = t.get("name") or t.get("pseudonym") or t["proxy_wallet"]
                    found[t["proxy_wallet"]] = name
            cursor = (res.get("pagination") or {}).get("next_cursor")
            if not cursor:
                break
        return found

    # ---------- Feeds ----------
    def get_user_trades(
        self,
        user: str,
        max_rows: int = 3000,
        since_ts: int | None = None,
        taker_only: bool = False,
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        cursor: str | None = None
        while len(out) < max_rows:
            page_size = min(1000, max_rows - len(out))
            params: dict[str, Any] = {
                "user": user,
                "limit": page_size,
                "taker_only": str(taker_only).lower(),
            }
            if cursor:
                # v2 requires restating identical filters with cursor; dropping `user`
                # silently re-anchors into the global trade feed after the anchor row.
                params["cursor"] = cursor
            res = self._request_json("GET", DATA_API, "/v2/trades", params=params, use_cache=False)
            rows = res.get("data") or []
            if not rows:
                break
            stop = False
            user_l = user.lower()
            for r in rows:
                if str(r.get("proxy_wallet") or "").lower() != user_l:
                    # Defensive guard: never admit global-feed rows into a wallet history.
                    continue
                if since_ts is not None and int(r.get("timestamp") or 0) < since_ts:
                    stop = True
                    break
                out.append(r)
            if stop:
                break
            cursor = (res.get("pagination") or {}).get("next_cursor")
            if not cursor:
                break
        # Cursor carries the first page's size; trim overflow past max_rows.
        return out[:max_rows]

    def paginate_positions(
        self,
        user: str,
        status: str,
        sort_by: str = "TIMESTAMP",
        limit_cap: int = 1000,
    ) -> tuple[list[dict[str, Any]], bool]:
        out: list[dict[str, Any]] = []
        cursor: str | None = None
        hit_cap = False
        while len(out) < limit_cap:
            page_size = min(500, limit_cap - len(out))
            params: dict[str, Any] = {
                "user": user,
                "status": status,
                "sort_by": sort_by,
                "sort_direction": "DESC",
                "limit": page_size,
            }
            if cursor:
                params["cursor"] = cursor
            res = self._request_json("GET", DATA_API, "/v2/positions", params=params, use_cache=False)
            rows = res.get("data") or []
            if not rows:
                break
            out.extend(rows)
            cursor = (res.get("pagination") or {}).get("next_cursor")
            if not cursor:
                break
        if cursor and len(out) >= limit_cap:
            hit_cap = True
        return out, hit_cap

    # ---------- Market metadata & resolution (immutable once resolved) ----------
    def get_tokens(self, token_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        ids = list(dict.fromkeys(str(t) for t in token_ids if t))
        result: dict[str, dict[str, Any]] = {}
        for chunk in self._chunks(ids, 50):
            res = self._request_json(
                "GET", DATA_API, "/v2/tokens", params={"token_id": ",".join(chunk)}, ttl_s=86400
            )
            for row in res.get("data") or []:
                # Once resolved & closed, token metadata is immutable -> cache forever.
                if row.get("resolved") and row.get("closed"):
                    self.cache.set(
                        self.cache.make_key(
                            f"{DATA_API}/v2/tokens?{urlencode({'token_id': ','.join(chunk)})}"
                        ),
                        res,
                        ttl_s=0,
                    )
                result[str(row["token_id"])] = row
        return result

    def get_resolutions(self, condition_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        cids = list(dict.fromkeys(str(c).lower() for c in condition_ids if c))
        result: dict[str, dict[str, Any]] = {}
        for chunk in self._chunks(cids, 20):
            params = {"condition": ",".join(chunk)}
            res = self._request_json(
                "GET", DATA_API, "/v2/resolutions", params=params, ttl_s=3600
            )
            rows = res.get("data") or []
            for row in rows:
                cid = str(row.get("condition_id") or "").lower()
                result[cid] = row
            if rows and all(r.get("status") == "resolved" and r.get("resolved_at") for r in rows):
                self.cache.set(
                    self.cache.make_key(f"{DATA_API}/v2/resolutions?{urlencode(params)}"),
                    res,
                    ttl_s=0,
                )
        return result

    def get_events(self, event_ids: Iterable[str | int]) -> dict[str, dict[str, Any]]:
        ids = list(dict.fromkeys(str(e) for e in event_ids if e is not None and str(e) != ""))
        result: dict[str, dict[str, Any]] = {}
        for chunk in self._chunks(ids, 20):
            params = [("id", e) for e in chunk]
            rows = self._request_json("GET", GAMMA_API, "/events", params=params, ttl_s=86400)
            for row in rows or []:
                result[str(row["id"])] = row
        return result

    def get_price_history(
        self,
        token_id: str,
        start_ts: int,
        end_ts: int,
        bucket_seconds: int = 300,
    ) -> list[dict[str, Any]]:
        if end_ts <= start_ts:
            return []
        # API caps custom start/end windows at 15 days per request.
        max_span = 14 * 86400
        out: list[dict[str, Any]] = []
        cur = int(start_ts)
        while cur < end_ts:
            nxt = min(int(end_ts), cur + max_span)
            # Historical closed windows never change -> cache forever if fully in the past.
            immutable = nxt < (int(time.time()) - 3600)
            res = self._request_json(
                "GET",
                DATA_API,
                "/v2/prices-history",
                params={
                    "token_id": str(token_id),
                    "start": cur,
                    "end": nxt,
                    "bucket_seconds": bucket_seconds,
                },
                ttl_s=0 if immutable else 900,
            )
            out.extend(res.get("data") or [])
            cur = nxt + bucket_seconds
        return out

    # ---------- Live order books ----------
    def get_books(self, token_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        ids = list(dict.fromkeys(str(t) for t in token_ids if t))
        result: dict[str, dict[str, Any]] = {}
        for chunk in self._chunks(ids, 200):
            body = [{"token_id": t} for t in chunk]
            rows = self._request_json("POST", CLOB_API, "/books", body=body, use_cache=False)
            for row in rows or []:
                result[str(row.get("asset_id"))] = row
        return result

    def map_parallel(
        self, fn: Callable[[Any], Any], items: list[Any], max_workers: int = 6
    ) -> list[Any]:
        if not items:
            return []
        out: list[Any] = [None] * len(items)
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {pool.submit(fn, item): idx for idx, item in enumerate(items)}
            for fut in as_completed(futures):
                out[futures[fut]] = fut.result()
        return out


_EVENT_KEEP_KEYS = (
    "id", "title", "slug", "startTime", "startDate", "eventStartTime",
    "endDate", "closedTime", "live",
)


def slim_event(ev: dict[str, Any]) -> dict[str, Any]:
    slim = {k: ev.get(k) for k in _EVENT_KEEP_KEYS if k in ev}
    slim["tags"] = [
        {k: t.get(k) for k in ("id", "slug", "label") if k in t}
        for t in (ev.get("tags") or [])
        if isinstance(t, dict)
    ]
    return slim


def parse_iso_ts(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return int(value)
    from datetime import datetime

    try:
        return int(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def summarize_book(book: dict[str, Any], band_cents: float = 2.0) -> dict[str, float | None]:
    """Best bid/ask + depth within `band_cents` of mid; never trusts array order."""
    bids = [(float(b["price"]), float(b["size"])) for b in (book.get("bids") or []) if float(b["size"]) > 0]
    asks = [(float(a["price"]), float(a["size"])) for a in (book.get("asks") or []) if float(a["size"]) > 0]
    if not bids or not asks:
        return {
            "best_bid": max((p for p, _ in bids), default=None),
            "best_ask": min((p for p, _ in asks), default=None),
            "mid": None,
            "spread_c": None,
            "bid_depth_band_usd": 0.0,
            "ask_depth_band_usd": 0.0,
        }
    best_bid = max(p for p, _ in bids)
    best_ask = min(p for p, _ in asks)
    mid = (best_bid + best_ask) / 2.0
    band = band_cents / 100.0
    bid_depth = sum(p * s for p, s in bids if p >= mid - band)
    ask_depth = sum(p * s for p, s in asks if p <= mid + band)
    return {
        "best_bid": best_bid,
        "best_ask": best_ask,
        "mid": mid,
        "spread_c": (best_ask - best_bid) * 100.0,
        "bid_depth_band_usd": bid_depth,
        "ask_depth_band_usd": ask_depth,
    }
