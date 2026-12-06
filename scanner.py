#!/usr/bin/env python3
"""Daily Polymarket wallet scanner.

Discovers wallets outside the top PnL leaderboard, checks whether their edge is
repeatable and copyable, and writes watchlist.json for a separate trading bot.

No API keys, private keys, or Railway credentials are required.
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import datetime as dt
import json
import math
import os
import statistics
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

import requests

UTC = dt.timezone.utc


def now_ts() -> int:
    return int(time.time())


def iso_utc(ts: Optional[int] = None) -> str:
    return dt.datetime.fromtimestamp(ts or now_ts(), UTC).isoformat().replace("+00:00", "Z")


def fnum(value: Any) -> Optional[float]:
    try:
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def clip01(value: float) -> float:
    return max(0.0, min(1.0, value))


def median(values: Iterable[float]) -> Optional[float]:
    vals = [float(v) for v in values if v is not None and math.isfinite(float(v))]
    return statistics.median(vals) if vals else None


class RateLimiter:
    """Small global limiter so GitHub Actions does not burst the public API."""

    def __init__(self, min_interval: float = 0.12) -> None:
        self.min_interval = min_interval
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self) -> None:
        with self._lock:
            current = time.monotonic()
            wait = self._next - current
            if wait > 0:
                time.sleep(wait)
            self._next = time.monotonic() + self.min_interval


class ApiClient:
    def __init__(self, config: Dict[str, Any]) -> None:
        self.base = config["api_base"].rstrip("/")
        self.clob_base = config.get("clob_base", "https://clob.polymarket.com").rstrip("/")
        self.timeout = int(config.get("request_timeout_seconds", 25))
        self.max_retries = int(config.get("max_retries", 5))
        self.limiter = RateLimiter(0.12)
        self._local = threading.local()
        self._count_lock = threading.Lock()
        self.request_count = 0

    def session(self) -> requests.Session:
        if not hasattr(self._local, "session"):
            session = requests.Session()
            session.headers.update(
                {
                    "User-Agent": "pmcw/1.0 (+github-actions)",
                    "Accept": "application/json",
                }
            )
            self._local.session = session
        return self._local.session

    def get(self, url: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        last_error: Optional[str] = None
        for attempt in range(self.max_retries):
            self.limiter.wait()
            try:
                with self._count_lock:
                    self.request_count += 1
                response = self.session().get(url, params=params, timeout=self.timeout)
                if response.status_code == 200:
                    return response.json()
                if response.status_code == 429:
                    retry_after = response.headers.get("Retry-After", "2")
                    try:
                        delay = float(retry_after)
                    except ValueError:
                        delay = 2.0
                    time.sleep(min(30.0, max(1.0, delay)) + 0.2)
                    last_error = f"HTTP 429: {response.text[:200]}"
                    continue
                if 500 <= response.status_code < 600:
                    time.sleep(min(20.0, 1.5 * (2**attempt)) + 0.2)
                    last_error = f"HTTP {response.status_code}: {response.text[:200]}"
                    continue
                last_error = f"HTTP {response.status_code}: {response.text[:300]}"
                break
            except requests.RequestException as exc:
                last_error = repr(exc)
                time.sleep(min(20.0, 1.5 * (2**attempt)) + 0.2)
        raise RuntimeError(last_error or "request failed")

    def api(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self.get(f"{self.base}/{path.lstrip('/')}", params)

    def book(self, token_id: str) -> Dict[str, Any]:
        return self.get(f"{self.clob_base}/book", {"token_id": token_id})


def dedupe_trades(rows: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen = set()
    out = []
    for row in rows:
        key = (
            row.get("transaction_hash"),
            row.get("token_id"),
            row.get("side"),
            row.get("size"),
            row.get("price"),
            row.get("timestamp"),
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return out


def discover_candidates(client: ApiClient, config: Dict[str, Any]) -> List[Dict[str, Any]]:
    aggregate: Dict[str, Dict[str, Any]] = collections.defaultdict(
        lambda: {
            "wins": 0,
            "win_sum": 0.0,
            "best_win": 0.0,
            "periods": set(),
            "categories": set(),
            "names": set(),
        }
    )

    for category in config["categories"]:
        for period in config["periods"]:
            try:
                payload = client.api(
                    "biggest-winners",
                    {
                        "time_period": period,
                        "category": category,
                        "limit": int(config.get("discovery_limit_per_board", 100)),
                    },
                )
            except Exception as exc:
                print(f"[discover] {category}/{period}: {exc}", file=sys.stderr)
                continue
            for row in payload.get("data", []) or []:
                wallet = row.get("user_id")
                pnl = fnum(row.get("pnl"))
                if not wallet or pnl is None or pnl <= 0:
                    continue
                item = aggregate[wallet]
                item["wins"] += 1
                item["win_sum"] += pnl
                item["best_win"] = max(item["best_win"], pnl)
                item["periods"].add(period)
                item["categories"].add(category)
                if row.get("user_name"):
                    item["names"].add(row["user_name"])

    candidates = []
    for wallet, item in aggregate.items():
        recent = bool(item["periods"] & {"month", "week"})
        best_share = item["best_win"] / item["win_sum"] if item["win_sum"] else 1.0
        if (
            recent
            and item["wins"] >= int(config.get("min_repeated_wins", 3))
            and item["win_sum"] >= float(config.get("min_win_sum_usdc", 10000))
            and best_share <= float(config.get("max_best_win_share_of_wins", 0.7))
        ):
            candidates.append(
                {
                    "address": wallet,
                    "names": sorted(item["names"]),
                    "discovery_wins": item["wins"],
                    "discovery_win_sum": round(item["win_sum"], 2),
                    "discovery_best_win": round(item["best_win"], 2),
                    "discovery_periods": sorted(item["periods"]),
                    "discovery_categories": sorted(item["categories"]),
                }
            )

    candidates.sort(key=lambda x: x["discovery_win_sum"], reverse=True)
    return candidates[: int(config.get("max_candidates", 120))]



def discover_recent_traders(client: ApiClient, config: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Кандидаты из свежего потока крупных BUY: короткие активные трейдеры."""
    cfg = config.get("recent_trader_discovery") or {}
    aggregate = collections.defaultdict(lambda: {"buys": 0, "volume": 0.0, "tokens": set(), "names": set()})
    cursor = None
    for _ in range(int(cfg.get("pages", 5))):
        params = {
            "limit": int(cfg.get("limit", 500)),
            "taker_only": "true",
            "filter_type": "CASH",
            "filter_amount": int(cfg.get("min_trade_usdc", 1000)),
        }
        if cursor:
            params["cursor"] = cursor
        try:
            payload = client.api("trades", params)
        except Exception as exc:
            print(f"[recent-discover] {exc}", file=sys.stderr)
            break
        for row in payload.get("data") or []:
            if row.get("side") != "BUY":
                continue
            wallet = row.get("proxy_wallet")
            if not wallet:
                continue
            usdc = (fnum(row.get("size")) or 0.0) * (fnum(row.get("price")) or 0.0)
            item = aggregate[wallet]
            item["buys"] += 1
            item["volume"] += usdc
            item["tokens"].add(row.get("token_id") or row.get("condition_id"))
            if row.get("name"):
                item["names"].add(row["name"])
        cursor = payload.get("next_cursor")
        if not cursor:
            break

    out = []
    for wallet, item in aggregate.items():
        if item["buys"] < int(cfg.get("min_buys", 3)) or item["volume"] < float(cfg.get("min_volume_usdc", 10000)):
            continue
        out.append({
            "address": wallet,
            "names": sorted(item["names"]),
            "discovery_source": "recent_buy_flow",
            "discovery_buys": item["buys"],
            "discovery_win_sum": round(item["volume"], 2),
        })
    out.sort(key=lambda row: row["discovery_win_sum"], reverse=True)
    return out[: int(cfg.get("max_candidates", 800))]


def discover_short_horizon_traders(client: ApiClient, config: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Кошельки из активных рынков, которые истекают в ближайшие 7 дней.

    Gamma отдаёт ликвидные короткие рынки, Data API — их свежие сделки. Такой
    discovery напрямую ищет трейдеров с коротким горизонтом, а не только крупных
    победителей старого leaderboard.
    """
    cfg = config.get("short_horizon_discovery") or {}
    gamma_base = config.get("gamma_base", "https://gamma-api.polymarket.com").rstrip("/")
    now = now_ts()
    markets: List[Dict[str, Any]] = []
    for page in range(int(cfg.get("pages", 2))):
        params = {
            "end_date_min": iso_utc(now),
            "end_date_max": iso_utc(now + int(float(cfg.get("horizon_days", 7)) * 86400)),
            "closed": "false",
            "active": "true",
            "limit": int(cfg.get("markets_limit", 300)),
            "offset": page * int(cfg.get("markets_limit", 300)),
            "order": str(cfg.get("order", "volume24hr")),
            "ascending": "false",
        }
        try:
            payload = client.get(f"{gamma_base}/markets", params)
        except Exception as exc:
            print(f"[short-discover] markets page {page}: {exc}", file=sys.stderr)
            break
        if not isinstance(payload, list):
            break
        markets.extend(payload)
        if len(payload) < int(cfg.get("markets_limit", 300)):
            break

    aggregate = collections.defaultdict(
        lambda: {"buys": 0, "volume": 0.0, "markets": set(), "names": set()}
    )
    for market in markets:
        condition = market.get("conditionId") or market.get("condition_id")
        if not condition:
            continue
        try:
            payload = client.api(
                "trades",
                {
                    "condition": condition,
                    "taker_only": "true",
                    "limit": int(cfg.get("trades_per_market", 100)),
                },
            )
        except Exception as exc:
            print(f"[short-discover] trades {condition[:10]}: {exc}", file=sys.stderr)
            continue
        for row in payload.get("data") or []:
            if row.get("side") != "BUY":
                continue
            wallet = row.get("proxy_wallet")
            if not wallet:
                continue
            usdc = (fnum(row.get("size")) or 0.0) * (fnum(row.get("price")) or 0.0)
            item = aggregate[wallet]
            item["buys"] += 1
            item["volume"] += usdc
            item["markets"].add(condition)
            if row.get("name"):
                item["names"].add(row["name"])

    out = []
    for wallet, item in aggregate.items():
        if (
            item["buys"] < int(cfg.get("min_buys", 5))
            or len(item["markets"]) < int(cfg.get("min_markets", 2))
            or item["volume"] < float(cfg.get("min_volume_usdc", 5000))
        ):
            continue
        out.append({
            "address": wallet,
            "names": sorted(item["names"]),
            "discovery_source": "short_horizon_markets",
            "discovery_buys": item["buys"],
            "discovery_markets": len(item["markets"]),
            "discovery_win_sum": round(item["volume"], 2),
        })
    out.sort(key=lambda row: row["discovery_win_sum"], reverse=True)
    return out[: int(cfg.get("max_candidates", 1500))]

def pnl_window(points: List[Dict[str, Any]], days: int) -> Optional[float]:
    if not points:
        return None
    latest = points[-1]
    target = int(latest.get("timestamp") or now_ts()) - days * 86400
    baseline = None
    for point in points:
        if int(point.get("timestamp") or 0) <= target:
            baseline = point
        else:
            break
    if baseline is None:
        return None
    return (fnum(latest.get("realized_pnl")) or 0.0) - (fnum(baseline.get("realized_pnl")) or 0.0)


def drawdown_from_points(points: List[Dict[str, Any]]) -> tuple[Optional[float], Optional[float]]:
    if not points:
        return None, None
    equities = [
        (fnum(point.get("realized_pnl")) or 0.0) + (fnum(point.get("unrealized_pnl")) or 0.0)
        for point in points
    ]
    peak = 0.0
    max_dd = 0.0
    for equity in equities:
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    max_equity = max(abs(min(equities)), abs(max(equities)), 1.0)
    max_dd_pct = max_dd / max_equity
    return round(max_dd, 2), round(max_dd_pct, 4)




def fetch_copy_performance_blocks(config: Dict[str, Any]) -> tuple[Dict[str, str], Optional[str]]:
    """Блокируем кошельки по реальному paper/L2 результату копий.

    Lifetime-метрики источника не видят разницу между его удержанием убытка
    и нашим стопом. Поэтому отрицательная доходность уже закрытых копий
    является самостоятельным жёстким фильтром.
    """
    cfg = config.get("copy_performance_feedback") or {}
    if not cfg.get("enabled"):
        return {}, None
    url = str(cfg.get("state_url") or "").strip()
    if not url:
        return {}, "copy_performance_feedback.state_url is empty"
    try:
        response = requests.get(
            url,
            headers={"User-Agent": "pmcw-scanner/1.0", "Accept": "application/json"},
            timeout=float(cfg.get("request_timeout_seconds", 15)),
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        return {}, f"copy performance unavailable: {exc}"

    pmcw = payload.get("pmcw") or {}
    rows = list(pmcw.get("wallets") or []) + list(pmcw.get("retired_wallets") or [])
    min_closed = int(cfg.get("min_closed_copies", 5))
    clip_usd = float(cfg.get("clip_usd", 10.0))
    max_return = float(cfg.get("max_return_pct", -0.10))
    blocked: Dict[str, str] = {}
    for row in rows:
        address = str(row.get("address") or "").lower()
        closed = int(fnum(row.get("bot_closed_count")) or 0)
        pnl = fnum(row.get("bot_pnl_usd"))
        if not address or closed < min_closed or pnl is None or clip_usd <= 0:
            continue
        return_pct = pnl / (closed * clip_usd)
        if return_pct <= max_return:
            blocked[address] = (
                f"Poor PMCW paper/L2 copy performance: {closed} closed copies, "
                f"PnL ${pnl:.2f}, return {return_pct:.1%}"
            )
    return blocked, None

def closed_position_metrics(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Качество закрытых сделок, а не только суммарный PnL кошелька."""
    pnls = []
    for row in rows:
        value = fnum(row.get("realized_pnl"))
        if value is None:
            value = fnum(row.get("total_pnl"))
        if value is not None and math.isfinite(value):
            pnls.append(value)
    if not pnls:
        return {
            "closed_sample_size": 0,
            "closed_win_rate": None,
            "avg_closed_pnl_usd": None,
            "median_closed_pnl_usd": None,
            "profit_factor": None,
            "gross_win_usd": 0.0,
            "gross_loss_usd": 0.0,
        }
    wins = [value for value in pnls if value > 0]
    losses = [value for value in pnls if value < 0]
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    return {
        "closed_sample_size": len(pnls),
        "closed_win_rate": round(len(wins) / len(pnls), 4),
        "avg_closed_pnl_usd": round(sum(pnls) / len(pnls), 2),
        "median_closed_pnl_usd": round(median(pnls), 2),
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss else (99.0 if gross_win else 0.0),
        "gross_win_usd": round(gross_win, 2),
        "gross_loss_usd": round(gross_loss, 2),
    }

def orderbook_metrics(client: ApiClient, trades: List[Dict[str, Any]], cfg: Dict[str, Any]) -> Dict[str, Any]:
    if not cfg.get("enabled"):
        return {}
    result: Dict[str, Any] = {"checked_markets": 0, "spreads": [], "min_depths_usdc": []}
    seen = set()
    for trade in trades:
        token_id = trade.get("token_id")
        if not token_id or token_id in seen:
            continue
        seen.add(token_id)
        try:
            book = client.book(token_id)
        except Exception:
            continue
        bids = sorted(
            [(float(x["price"]), float(x["size"])) for x in book.get("bids", []) if x.get("price") is not None],
            reverse=True,
        )
        asks = sorted(
            [(float(x["price"]), float(x["size"])) for x in book.get("asks", []) if x.get("price") is not None]
        )
        if not bids or not asks:
            continue
        best_bid = bids[0][0]
        best_ask = asks[0][0]
        spread = best_ask - best_bid
        depth_bid = sum(size * price for price, size in bids if price >= best_bid - 0.02)
        depth_ask = sum(size * price for price, size in asks if price <= best_ask + 0.02)
        result["spreads"].append(spread)
        result["min_depths_usdc"].append(min(depth_bid, depth_ask))
        result["checked_markets"] += 1
        if result["checked_markets"] >= int(cfg.get("latest_markets", 3)):
            break
    spreads = result.pop("spreads", [])
    depths = result.pop("min_depths_usdc", [])
    result["median_spread"] = median(spreads)
    result["min_depth_2c_usdc"] = min(depths) if depths else None
    return result



def fetch_open_position_metrics(client: ApiClient, address: str) -> Dict[str, Any]:
    """Все открытые позиции: отсекаем истёкшие и считаем реальный горизонт."""
    rows: List[Dict[str, Any]] = []
    cursor = None
    for _ in range(20):
        params = {
            "user": address,
            "status": "OPEN",
            "limit": 500,
            "include_archived": "true",
        }
        if cursor:
            params["cursor"] = cursor
        payload = client.api("positions", params)
        rows.extend(payload.get("data") or [])
        cursor = payload.get("next_cursor")
        if not cursor:
            break

    now = now_ts()
    horizons = []
    live_value = 0.0
    expired = 0
    for row in rows:
        end = row.get("end_date") or row.get("endDate")
        if not end:
            expired += 1
            continue
        try:
            end_dt = dt.datetime.fromisoformat(str(end).replace("Z", "+00:00"))
            if end_dt.tzinfo is None:
                end_dt = end_dt.replace(tzinfo=UTC)
            hours = (end_dt.timestamp() - now) / 3600.0
        except (TypeError, ValueError):
            expired += 1
            continue
        if hours > 0:
            horizons.append(hours)
            live_value += float(row.get("current_value") or 0.0)
        else:
            expired += 1

    return {
        "open_positions_api": len(rows),
        "open_positions_live": len(horizons),
        "open_positions_expired": expired,
        "open_positions_value_usd": round(live_value, 2),
        "median_open_horizon_hours": round(median(horizons), 2) if horizons else None,
        "max_open_horizon_hours": round(max(horizons), 2) if horizons else None,
        "min_open_horizon_hours": round(min(horizons), 2) if horizons else None,
    }

def evaluate_candidate(client: ApiClient, candidate: Dict[str, Any], config: Dict[str, Any]) -> Dict[str, Any]:
    address = candidate["address"]
    filters = config["filters"]
    sample = config.get("sample", {})
    trades_limit = int(sample.get("trades_limit", 300))
    positions_limit = int(sample.get("positions_limit", 100))

    blocked_reason = (config.get("blocked_addresses") or {}).get(address.lower())
    if blocked_reason:
        name = (candidate.get("names") or [address[:10]])[0]
        return {
            "address": address,
            "name": name,
            "profile_url": f"https://polymarket.com/profile/{address}",
            "passed": False,
            "score": 0.0,
            "failed_reasons": ["blocked_address"],
            "blocked_reason": blocked_reason,
            "discovery": {
                "wins": candidate.get("discovery_wins"),
                "win_sum_usdc": candidate.get("discovery_win_sum"),
                "best_win_usdc": candidate.get("discovery_best_win"),
                "periods": candidate.get("discovery_periods"),
                "categories": candidate.get("discovery_categories"),
                "buys": candidate.get("discovery_buys"),
                "markets": candidate.get("discovery_markets"),
                "source": candidate.get("discovery_source"),
            },
            "stats": {},
            "copyability": {},
        }

    open_metrics = fetch_open_position_metrics(client, address)
    early_failed = []
    if int(open_metrics["open_positions_live"]) < int(filters.get("min_open_positions", 1)):
        early_failed.append("no_live_open_positions")
    if int(open_metrics["open_positions_live"]) > int(filters.get("max_open_positions", 4)):
        early_failed.append("too_many_open_positions")
    max_open_horizon = filters.get("max_open_position_horizon_days")
    if max_open_horizon is not None and open_metrics["max_open_horizon_hours"] is not None:
        if float(open_metrics["max_open_horizon_hours"]) > float(max_open_horizon) * 24.0:
            early_failed.append("long_open_position")
    if early_failed:
        name = (candidate.get("names") or [address[:10]])[0]
        return {
            "address": address,
            "name": name,
            "profile_url": f"https://polymarket.com/profile/{address}",
            "passed": False,
            "score": 0.0,
            "failed_reasons": early_failed,
            "discovery": {
                "wins": candidate.get("discovery_wins"),
                "win_sum_usdc": candidate.get("discovery_win_sum"),
                "best_win_usdc": candidate.get("discovery_best_win"),
                "periods": candidate.get("discovery_periods"),
                "categories": candidate.get("discovery_categories"),
                "buys": candidate.get("discovery_buys"),
                "markets": candidate.get("discovery_markets"),
                "source": candidate.get("discovery_source"),
            },
            "stats": {},
            "copyability": open_metrics,
        }

    stats_payload = client.api("user-stats", {"user": address})
    stats = stats_payload.get("data") or {}
    pnl = stats.get("all_time_pnl") or {}

    ranks: Dict[str, Optional[Dict[str, Any]]] = {}
    for period in ("all", "month", "week"):
        payload = client.api("leaderboard", {"user": address, "time_period": period})
        ranks[period] = payload.get("data")

    pnl_payload = client.api("user-pnl", {"user": address, "interval": "all", "fidelity": "1d"})
    pnl_points = ((pnl_payload.get("data") or {}).get("points") or [])

    taker_trades = dedupe_trades(
        client.api("trades", {"user": address, "limit": trades_limit, "taker_only": "true"}).get("data", [])
        or []
    )
    all_trades = dedupe_trades(
        client.api("trades", {"user": address, "limit": trades_limit, "taker_only": "false"}).get("data", [])
        or []
    )
    closed_positions = (
        client.api(
            "positions",
            {
                "user": address,
                "status": "CLOSED",
                "limit": positions_limit,
                "sort_by": "TIMESTAMP",
                "sort_direction": "DESC",
            },
        ).get("data", [])
        or []
    )

    realized = fnum(pnl.get("realized_pnl"))
    volume = fnum(pnl.get("volume_usdc"))
    trade_count = int(fnum(pnl.get("trade_count")) or 0)
    markets = int(fnum(stats.get("trades")) or 0)
    biggest_win = fnum(pnl.get("biggest_win")) or fnum(stats.get("biggest_win")) or 0.0
    wallet_income = fnum(pnl.get("wallet_income")) or 0.0
    join_date = int(fnum(stats.get("join_date")) or now_ts())
    age_days = max(0.0, (now_ts() - join_date) / 86400)

    all_rank = (ranks.get("all") or {}).get("rank_pnl") if ranks.get("all") else None
    month_pnl = (ranks.get("month") or {}).get("pnl") if ranks.get("month") else None
    week_pnl = (ranks.get("week") or {}).get("pnl") if ranks.get("week") else None

    top1_share = biggest_win / realized if realized and realized > 0 else None
    ex_best = realized - biggest_win if realized is not None else None
    rebate_share = wallet_income / realized if realized and realized > 0 else None

    maker_share = None
    if all_trades:
        maker_share = max(0.0, min(1.0, 1.0 - len(taker_trades) / len(all_trades)))

    by_market: Dict[str, set] = collections.defaultdict(set)
    for trade in taker_trades:
        by_market[trade.get("condition_id")].add(trade.get("outcome_index"))
    both_outcome_ratio = (
        sum(1 for outcomes in by_market.values() if len(outcomes) > 1) / len(by_market) if by_market else None
    )
    short_market_share = (
        sum(1 for t in taker_trades if "up or down" in (t.get("title") or "").lower()) / len(taker_trades)
        if taker_trades
        else None
    )

    trade_sizes = [
        (fnum(t.get("size")) or 0.0) * (fnum(t.get("price")) or 0.0)
        for t in taker_trades
        if fnum(t.get("size")) is not None and fnum(t.get("price")) is not None
    ]
    timestamps = [int(t.get("timestamp") or 0) for t in taker_trades if t.get("timestamp")]
    span_hours = (max(timestamps) - min(timestamps)) / 3600 if timestamps else 0.0
    fills_per_hour = len(timestamps) / span_hours if span_hours and span_hours > 0 else None
    last_trade_age_hours = (now_ts() - max(timestamps)) / 3600 if timestamps else None

    holds = []
    for position in closed_positions:
        first = int(fnum(position.get("first_entry_at")) or 0)
        last = int(fnum(position.get("last_event_at")) or 0)
        if first and last and last >= first:
            holds.append((last - first) / 3600)
    median_hold_hours = median(holds)
    closed_metrics = closed_position_metrics(closed_positions)

    max_drawdown, max_drawdown_pct = drawdown_from_points(pnl_points)
    book = orderbook_metrics(client, taker_trades, config.get("orderbook_check", {}))

    failed: List[str] = []

    def require(condition: bool, reason: str) -> None:
        if not condition:
            failed.append(reason)

    require(age_days >= float(filters["min_age_days"]), "too_young")
    max_drawdown_limit = filters.get("max_drawdown_pct")
    if max_drawdown_limit is not None:
        require(
            max_drawdown_pct is not None and max_drawdown_pct <= float(max_drawdown_limit),
            "high_drawdown",
        )
    require(
        int(closed_metrics["closed_sample_size"]) >= int(filters.get("min_closed_sample_size", 30)),
        "closed_sample_too_small",
    )
    min_win_rate = filters.get("min_closed_win_rate")
    if min_win_rate is not None:
        require(
            closed_metrics["closed_win_rate"] is not None
            and closed_metrics["closed_win_rate"] >= float(min_win_rate),
            "low_closed_win_rate",
        )
    min_pf = filters.get("min_profit_factor")
    if min_pf is not None:
        require(
            closed_metrics["profit_factor"] is not None
            and closed_metrics["profit_factor"] >= float(min_pf),
            "low_profit_factor",
        )
    min_median_pnl = filters.get("min_median_closed_pnl_usd")
    if min_median_pnl is not None:
        require(
            closed_metrics["median_closed_pnl_usd"] is not None
            and closed_metrics["median_closed_pnl_usd"] >= float(min_median_pnl),
            "non_positive_median_trade",
        )
    require(realized is not None and realized >= float(filters["min_realized_pnl_usdc"]), "low_pnl")
    require(volume is not None and volume >= float(filters["min_volume_usdc"]), "low_volume")
    require(markets >= int(filters["min_markets"]), "few_markets")
    require(trade_count >= int(filters["min_trade_count"]), "few_fills")
    require(all_rank is None or all_rank >= int(filters["min_all_time_rank"]), "in_top_leaderboard")
    if filters.get("require_month_pnl_positive"):
        require(month_pnl is not None and month_pnl > 0, "month_not_positive")
    if filters.get("require_ex_best_positive"):
        require(ex_best is not None and ex_best > 0, "depends_on_best_trade")
    require(top1_share is not None and top1_share <= float(filters["max_top1_share"]), "top1_too_large")
    require(rebate_share is not None and rebate_share <= float(filters["max_rebate_share"]), "rebate_dependent")
    require(
        short_market_share is not None and short_market_share <= float(filters["max_short_market_share"]),
        "too_many_short_markets",
    )
    require(
        both_outcome_ratio is not None and both_outcome_ratio <= float(filters["max_both_outcome_ratio"]),
        "too_many_both_outcome_markets",
    )
    require(maker_share is not None and maker_share <= float(filters["max_maker_share"]), "market_maker_like")
    require(
        median_hold_hours is not None and median_hold_hours >= float(filters["min_median_hold_hours"]),
        "holding_period_too_short",
    )
    require(
        fills_per_hour is not None and fills_per_hour <= float(filters["max_fills_per_hour"]),
        "too_high_frequency",
    )
    require(
        last_trade_age_hours is not None and last_trade_age_hours <= float(filters["max_last_trade_age_hours"]),
        "stale_wallet",
    )
    max_hold = filters.get("max_median_hold_hours")
    if max_hold is not None:
        require(
            median_hold_hours is not None and median_hold_hours <= float(max_hold),
            "holding_period_too_long",
        )
    if config.get("orderbook_check", {}).get("enabled"):
        require(int(book.get("checked_markets") or 0) >= 1, "orderbook_unavailable")
    if book.get("median_spread") is not None:
        require(
            book["median_spread"] <= float(config["orderbook_check"]["max_spread"]),
            "spread_too_wide",
        )
    if book.get("min_depth_2c_usdc") is not None:
        require(
            book["min_depth_2c_usdc"] >= float(config["orderbook_check"]["min_depth_2c_usdc"]),
            "depth_too_low",
        )

    edge_score = (
        0.40 * clip01((realized or 0.0) / 100000.0)
        + 0.30 * (1.0 if ex_best is not None and ex_best > 0 else 0.0)
        + 0.30 * (1.0 if month_pnl is not None and month_pnl > 0 else 0.0)
    )
    repeat_score = (
        0.40 * clip01(markets / 500.0)
        + 0.30 * clip01(trade_count / 5000.0)
        + 0.30 * clip01(age_days / 365.0)
    )
    # Предпочитаем частые короткие циклы: рост до 12 заполнений/час и
    # удержание 12–72 часа. Долгие позиции ближе к 7 дням теряют баллы.
    hold = median_hold_hours or 0.0
    hold_score = clip01(min(hold, 72.0) / 12.0) * (1.0 - clip01((hold - 72.0) / 96.0))
    frequency_score = clip01((fills_per_hour or 0.0) / 12.0)
    copy_score = (
        0.20 * (1.0 - clip01((short_market_share or 1.0) / 0.5))
        + 0.15 * (1.0 - clip01((both_outcome_ratio or 1.0) / 0.5))
        + 0.15 * (1.0 - clip01((maker_share or 1.0) / 0.8))
        + 0.20 * hold_score
        + 0.20 * frequency_score
        + 0.10 * (1.0 if last_trade_age_hours is not None and last_trade_age_hours <= 72 else 0.0)
    )
    risk_score = (
        0.40 * (1.0 - clip01((top1_share or 1.0) / 0.5))
        + 0.30 * (1.0 - clip01((rebate_share or 1.0) / 0.5))
        + 0.30 * (1.0 - clip01((max_drawdown_pct or 1.0) / 0.5))
    )
    freshness_score = 0.60 * (1.0 if week_pnl is not None and week_pnl > 0 else 0.0) + 0.40 * (
        1.0 if last_trade_age_hours is not None and last_trade_age_hours <= 24 else 0.0
    )
    quality_score = (
        0.40 * clip01((closed_metrics["closed_win_rate"] or 0.0) / 0.65)
        + 0.30 * clip01((closed_metrics["profit_factor"] or 0.0) / 2.5)
        + 0.30 * clip01(max(0.0, closed_metrics["median_closed_pnl_usd"] or 0.0) / 100.0)
    )
    score = (
        20 * edge_score
        + 15 * repeat_score
        + 25 * copy_score
        + 15 * risk_score
        + 10 * freshness_score
        + 15 * quality_score
    )

    if not failed and score < float(filters.get("min_score", 0)):
        failed.append("low_score")
    passed = not failed

    name = (candidate.get("names") or [None])[0]
    if not name:
        name = (ranks.get("all") or {}).get("user_name") if ranks.get("all") else None

    return {
        "address": address,
        "name": name,
        "profile_url": f"https://polymarket.com/profile/{address}",
        "passed": passed,
        "score": round(score, 2),
        "failed_reasons": failed,
        "discovery": {
            "wins": candidate.get("discovery_wins"),
            "win_sum_usdc": candidate.get("discovery_win_sum"),
            "best_win_usdc": candidate.get("discovery_best_win"),
            "periods": candidate.get("discovery_periods"),
            "categories": candidate.get("discovery_categories"),
            "buys": candidate.get("discovery_buys"),
            "markets": candidate.get("discovery_markets"),
            "source": candidate.get("discovery_source"),
        },
        "stats": {
            "age_days": round(age_days, 1),
            "realized_pnl_usdc": round(realized, 2) if realized is not None else None,
            "volume_usdc": round(volume, 2) if volume is not None else None,
            "markets": markets,
            "trade_count": trade_count,
            "all_time_rank": all_rank,
            "month_pnl_usdc": round(month_pnl, 2) if month_pnl is not None else None,
            "week_pnl_usdc": round(week_pnl, 2) if week_pnl is not None else None,
            "pnl_30d_usdc": round(pnl_window(pnl_points, 30), 2) if pnl_window(pnl_points, 30) is not None else None,
            "pnl_90d_usdc": round(pnl_window(pnl_points, 90), 2) if pnl_window(pnl_points, 90) is not None else None,
            "pnl_180d_usdc": round(pnl_window(pnl_points, 180), 2) if pnl_window(pnl_points, 180) is not None else None,
            "biggest_win_usdc": round(biggest_win, 2),
            "top1_share": round(top1_share, 4) if top1_share is not None else None,
            "ex_best_pnl_usdc": round(ex_best, 2) if ex_best is not None else None,
            "rebate_share": round(rebate_share, 4) if rebate_share is not None else None,
            "max_drawdown_usdc": max_drawdown,
            "max_drawdown_pct": max_drawdown_pct,
            **closed_metrics,
        },
        "copyability": {
            "sample_trades": len(taker_trades),
            "maker_share": round(maker_share, 4) if maker_share is not None else None,
            "short_market_share": round(short_market_share, 4) if short_market_share is not None else None,
            "both_outcome_ratio": round(both_outcome_ratio, 4) if both_outcome_ratio is not None else None,
            "median_trade_usdc": round(median(trade_sizes), 2) if median(trade_sizes) is not None else None,
            "fills_per_hour": round(fills_per_hour, 2) if fills_per_hour is not None else None,
            "last_trade_age_hours": round(last_trade_age_hours, 2) if last_trade_age_hours is not None else None,
            "median_hold_hours": round(median_hold_hours, 2) if median_hold_hours is not None else None,
            **open_metrics,
            **book,
        },
    }


def stabilize_watchlist(
    evaluated: List[Dict[str, Any]],
    previous: Optional[Dict[str, Any]],
    config: Dict[str, Any],
    now: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Устойчивый shortlist: grace period и замена только при заметном преимуществе.

    Нет оценки адреса в этом прогоне != провал: при отсутствии данных сохраняем
    старую запись. Прошедшие фильтры не выселяются новым кандидатом. Новый адрес
    занимает место просевшего только после grace period и с преимуществом и в
    абсолютных баллах, и в процентах.
    """
    now = now if now is not None else now_ts()
    limit = max(0, int(config.get("max_watchlist", 5)))
    if not limit:
        return []
    policy = config.get("watchlist_policy") or {}
    grace_days = max(1, int(policy.get("grace_days", 10)))
    min_gain = max(0.1, float(policy.get("replacement_min_score_gain", 5.0)))
    min_relative = max(0.0, float(policy.get("replacement_min_relative_gain_pct", 10.0))) / 100.0
    max_changes = max(1, int(policy.get("max_new_per_run", 2)))
    hard_filter_codes = set(policy.get("hard_filter_codes") or [])

    current = {}
    for row in (previous or {}).get("wallets", []):
        address = str(row.get("address") or "").lower()
        if address:
            current[address] = dict(row)
    observed = {str(row.get("address") or "").lower(): row for row in evaluated}

    kept: Dict[str, Dict[str, Any]] = {}
    expired: List[Dict[str, Any]] = []
    for address, old in current.items():
        fresh = observed.get(address)
        if fresh is None:
            kept[address] = old
            continue
        if fresh.get("passed"):
            row = dict(fresh)
            row.update(watchlist_state="ACTIVE", grace_since=None, consecutive_failed_scans=0)
            kept[address] = row
            continue
        row = dict(fresh)
        failed_scans = int(old.get("consecutive_failed_scans") or 0) + 1
        grace_since = old.get("grace_since") or iso_utc(now)
        row.update(
            watchlist_state="GRACE",
            grace_since=grace_since,
            consecutive_failed_scans=failed_scans,
            failed_reasons=fresh.get("failed_reasons") or [],
        )
        if any(code in hard_filter_codes for code in (fresh.get("failed_reasons") or [])):
            # Структурное несоответствие (сотни позиций/долгий срок) не лечится
            # ожиданием: такой кошелёк убираем сразу, без grace period.
            continue
        try:
            grace_started = dt.datetime.fromisoformat(str(grace_since).replace("Z", "+00:00")).timestamp()
        except (TypeError, ValueError):
            grace_started = now
        if now - grace_started >= grace_days * 86400:
            expired.append(row)
        else:
            kept[address] = row

    candidates = sorted(
        [row for address, row in observed.items() if address not in current and row.get("passed")],
        key=lambda row: float(row.get("score") or 0),
        reverse=True,
    )
    additions = 0
    vacancies = max(0, limit - len(kept))
    for candidate in candidates:
        if additions >= max_changes:
            break
        if vacancies > 0 and not expired:
            row = dict(candidate)
            row.update(watchlist_state="ACTIVE", grace_since=None, consecutive_failed_scans=0)
            kept[row["address"].lower()] = row
            vacancies -= 1
            additions += 1
            continue
        if not expired:
            break
        # Самое слабое место из отслуживших grace — первый кандидат на замену.
        victim = min(expired, key=lambda row: float(row.get("score") or 0))
        new_score = float(candidate.get("score") or 0)
        old_score = float(victim.get("score") or 0)
        advantage = new_score - old_score
        if advantage < min_gain or new_score < old_score * (1.0 + min_relative):
            continue
        expired.remove(victim)
        row = dict(candidate)
        row.update(watchlist_state="ACTIVE", grace_since=None, consecutive_failed_scans=0)
        kept[row["address"].lower()] = row
        additions += 1

    # Grace — минимальный срок, а не приказ выкинуть адрес любой ценой. Если
    # сильного кандидата нет, сохраняем просевшего до реального превосходства:
    # иначе следующий прогон заполнит освободившийся слот слабым новичком.
    for row in expired:
        kept[row["address"].lower()] = row
    return sorted(kept.values(), key=lambda row: float(row.get("score") or 0), reverse=True)[:limit]


def write_outputs(
    output_dir: Path,
    evaluated: List[Dict[str, Any]],
    stats: Dict[str, Any],
    config: Dict[str, Any],
    previous: Optional[Dict[str, Any]] = None,
) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    passed = stabilize_watchlist(evaluated, previous, config)

    watchlist = {
        "generated_at": iso_utc(),
        "source": "Polymarket Data API v2",
        "schema_version": 2,
        "stats": stats,
        "wallets": passed,
    }
    (output_dir / "watchlist.json").write_text(json.dumps(watchlist, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    hard_codes = set((config.get("watchlist_policy") or {}).get("hard_filter_codes") or [])
    near_misses = [
        x for x in sorted(evaluated, key=lambda z: z["score"], reverse=True)
        if not x["passed"] and not (set(x["failed_reasons"]) & hard_codes)
    ][:50]
    source_counts = collections.Counter(
        (x.get("discovery") or {}).get("source") or "leaderboard" for x in evaluated
    )
    stats["discovery_sources"] = dict(source_counts)
    scan_stats = {
        "generated_at": iso_utc(),
        "stats": stats,
        "filters": config["filters"],
        "near_misses": near_misses,
        "rejected": [
            {
                "address": x["address"],
                "name": x["name"],
                "score": x["score"],
                "failed_reasons": x["failed_reasons"],
            }
            for x in sorted(evaluated, key=lambda z: z["score"], reverse=True)
            if not x["passed"]
        ],
    }
    (output_dir / "scan_stats.json").write_text(json.dumps(scan_stats, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    lines = [
        "# Polymarket wallet watchlist",
        "",
        f"Generated: `{iso_utc()}`",
        "",
        f"Evaluated: **{stats.get('evaluated', 0)}**; passed: **{stats.get('passed', 0)}**; API requests: **{stats.get('api_requests', 0)}**.",
        "",
        "| # | Wallet | Score | All-time PnL | 30d | 7d | Markets | Hold h | Failed reasons |",
        "|---:|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    for index, wallet in enumerate(passed, 1):
        s = wallet["stats"]
        c = wallet["copyability"]
        label = wallet.get("name") or wallet["address"][:10]
        lines.append(
            f"| {index} | [{label}]({wallet['profile_url']}) | {wallet['score']:.1f} | "
            f"${s.get('realized_pnl_usdc') or 0:,.0f} | ${s.get('month_pnl_usdc') or 0:,.0f} | "
            f"${s.get('week_pnl_usdc') or 0:,.0f} | {s.get('markets') or 0} | "
            f"{c.get('median_hold_hours') or 0:.1f} | {', '.join(wallet['failed_reasons']) or '-'} |"
        )
    if not passed:
        lines.extend(["", "No wallets passed the filters in this run."])
    (output_dir / "watchlist.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="config.json")
    parser.add_argument("--output-dir", default=".")
    parser.add_argument("--max-candidates", type=int, default=None)
    parser.add_argument("--categories", default=None, help="Comma-separated override")
    parser.add_argument("--periods", default=None, help="Comma-separated override")
    parser.add_argument("--previous-watchlist", default=None, help="Private previous watchlist for stability/grace policy")
    args = parser.parse_args()

    config_path = Path(args.config)
    config = json.loads(config_path.read_text(encoding="utf-8"))
    if args.max_candidates is not None:
        config["max_candidates"] = args.max_candidates
    if args.categories:
        config["categories"] = [x.strip() for x in args.categories.split(",") if x.strip()]
    if args.periods:
        config["periods"] = [x.strip() for x in args.periods.split(",") if x.strip()]

    feedback_blocks, feedback_error = fetch_copy_performance_blocks(config)
    blocked_addresses = dict(config.get("blocked_addresses") or {})
    blocked_addresses.update(feedback_blocks)
    config["blocked_addresses"] = blocked_addresses

    previous = None
    if args.previous_watchlist:
        previous_path = Path(args.previous_watchlist)
        if previous_path.exists():
            previous = json.loads(previous_path.read_text(encoding="utf-8"))

    started = time.monotonic()
    client = ApiClient(config)
    candidates = discover_candidates(client, config)
    merged = {row["address"]: row for row in candidates}
    # Активные кошельки должны перепроверяться каждый прогон, даже если в этот
    # день они не попали в discovery. Иначе старый snapshot может жить вечно.
    for old in (previous or {}).get("wallets", []):
        address = str(old.get("address") or "").lower()
        if address and address not in merged:
            merged[address] = {
                "address": address,
                "names": [old.get("name")] if old.get("name") else [],
                "discovery_source": "previous_watchlist",
            }
    if config.get("recent_trader_discovery", {}).get("enabled", True):
        for row in discover_recent_traders(client, config):
            merged.setdefault(row["address"], row)
    if config.get("short_horizon_discovery", {}).get("enabled", True):
        for row in discover_short_horizon_traders(client, config):
            existing = merged.get(row["address"])
            if existing is None:
                merged[row["address"]] = row
            else:
                existing["discovery_source"] = "short_horizon_markets"
                existing["discovery_buys"] = row.get("discovery_buys")
                existing["discovery_markets"] = row.get("discovery_markets")
    candidates = sorted(
        merged.values(),
        key=lambda row: (
            1 if row.get("discovery_source") == "short_horizon_markets" else 0,
            float(row.get("discovery_win_sum") or 0),
        ),
        reverse=True,
    )
    candidates = candidates[: int(config.get("max_candidates", 3000))]
    print(f"Discovered {len(candidates)} candidates", flush=True)

    evaluated = []
    failures = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=int(config.get("concurrency", 4))) as executor:
        future_map = {executor.submit(evaluate_candidate, client, c, config): c for c in candidates}
        for index, future in enumerate(concurrent.futures.as_completed(future_map), 1):
            candidate = future_map[future]
            try:
                evaluated.append(future.result())
            except Exception as exc:
                failures.append({"address": candidate["address"], "error": str(exc)})
                print(f"[evaluate] {candidate['address']}: {exc}", file=sys.stderr)
            if index % 10 == 0 or index == len(candidates):
                print(f"Evaluated {index}/{len(candidates)}", flush=True)

    stats = {
        "generated_at": iso_utc(),
        "candidates": len(candidates),
        "evaluated": len(evaluated),
        "passed": sum(1 for x in evaluated if x["passed"]),
        "failed_requests": len(failures),
        "api_requests": client.request_count,
        "duration_seconds": round(time.monotonic() - started, 1),
        "copy_performance_feedback": {
            "dynamic_blocked_count": len(feedback_blocks),
            "dynamic_blocked_addresses": sorted(feedback_blocks),
            "error": feedback_error,
        },
    }
    write_outputs(Path(args.output_dir), evaluated, stats, config, previous=previous)
    print(json.dumps(stats, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
