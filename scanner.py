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


def extract_next_cursor(payload: Dict[str, Any]) -> Optional[str]:
    """Data API v2 nests next_cursor under `pagination`; keep legacy fallback for mocks."""
    pagination = payload.get("pagination")
    if isinstance(pagination, dict) and pagination.get("next_cursor"):
        return str(pagination["next_cursor"])
    top = payload.get("next_cursor")
    return str(top) if top else None


def normal_cdf(x: float) -> float:
    return 0.5 * math.erfc(-x / math.sqrt(2.0))


def posterior_prob_positive_ev(
    returns: List[float],
    prior_mean: float = -0.05,
    prior_kappa: float = 8.0,
    prior_var: float = 0.25,
) -> float:
    """Conjugate Normal-Normal posterior P(E[copy return] > 0), stdlib-only."""
    vals = [float(r) for r in returns if math.isfinite(float(r))]
    n = len(vals)
    prec0 = prior_kappa / prior_var
    if n == 0:
        mean_n, prec_n = prior_mean, prec0
    else:
        var_r = statistics.variance(vals) if n > 1 else prior_var
        var_r = max(var_r, 1e-4)
        prec_n = prec0 + n / var_r
        mean_n = (prec0 * prior_mean + sum(vals) / var_r) / prec_n
    sd_n = math.sqrt(1.0 / prec_n)
    if sd_n <= 0:
        return 1.0 if mean_n > 0 else 0.0
    return 1.0 - normal_cdf((0.0 - mean_n) / sd_n)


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

    def post(self, url: str, body: Any) -> Any:
        last_error: Optional[str] = None
        for attempt in range(self.max_retries):
            self.limiter.wait()
            try:
                with self._count_lock:
                    self.request_count += 1
                response = self.session().post(url, json=body, timeout=self.timeout)
                if response.status_code == 200:
                    return response.json()
                if response.status_code == 429 or 500 <= response.status_code < 600:
                    time.sleep(min(20.0, 1.5 * (2**attempt)) + 0.2)
                    last_error = f"HTTP {response.status_code}: {response.text[:200]}"
                    continue
                last_error = f"HTTP {response.status_code}: {response.text[:300]}"
                break
            except requests.RequestException as exc:
                last_error = repr(exc)
                time.sleep(min(20.0, 1.5 * (2**attempt)) + 0.2)
        raise RuntimeError(last_error or "post failed")

    def books(self, token_ids: List[str]) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        ids = list(dict.fromkeys(t for t in token_ids if t))
        for i in range(0, len(ids), 200):
            chunk = ids[i : i + 200]
            rows = self.post(f"{self.clob_base}/books", [{"token_id": t} for t in chunk])
            for row in rows or []:
                if row.get("asset_id"):
                    out[str(row["asset_id"])] = row
        return out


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
            # v2 requires restating identical filters; cursor-only re-anchors the feed.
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
        cursor = extract_next_cursor(payload)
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

    # Early Bayesian / loss-streak stop on individual PMCW copy returns:
    # do not wait for 5 closed copies when posterior edge is already negative.
    early = cfg.get("early_bayes") or {}
    if early.get("enabled"):
        early_min = max(2, int(early.get("min_closed_copies", 2)))
        max_p_ev = float(early.get("max_prob_positive_ev", 0.15))
        max_streak = max(2, int(early.get("max_consecutive_losses", 3)))
        returns_by_wallet: Dict[str, List[Dict[str, Any]]] = collections.defaultdict(list)
        known_prefixes = [
            str(r.get("address") or "").lower()
            for r in rows
            if str(r.get("address") or "").startswith("0x")
        ]
        for pos in payload.get("closed_positions") or []:
            if str(pos.get("sleeve") or "").upper() != "PMCW":
                continue
            cost = fnum(pos.get("cost_usd"))
            realized = fnum(pos.get("realized_pnl_usd"))
            if not cost or cost <= 0 or realized is None:
                continue
            ref = str(pos.get("source_ref") or "").lower()
            addr = next((a for a in known_prefixes if a[:8] in ref), None)
            if not addr:
                continue
            returns_by_wallet[addr].append(
                {"closed_at": int(fnum(pos.get("closed_at")) or 0), "ret": realized / cost}
            )
        for addr, items in returns_by_wallet.items():
            if addr in blocked:
                continue
            items.sort(key=lambda x: x["closed_at"])
            rets = [x["ret"] for x in items]
            if len(rets) >= max_streak and all(r <= -0.10 for r in rets[-max_streak:]):
                blocked[addr] = (
                    f"Early PMCW copy block: {max_streak} consecutive losses <= -10% "
                    f"(last returns {', '.join(f'{r:.0%}' for r in rets[-max_streak:])})"
                )
                continue
            if len(rets) >= early_min:
                p_ev = posterior_prob_positive_ev(rets)
                if p_ev < max_p_ev:
                    blocked[addr] = (
                        f"Early Bayesian PMCW block: {len(rets)} closed copies, "
                        f"posterior P(EV>0)={p_ev:.1%} < {max_p_ev:.0%}"
                    )
    return blocked, None

def position_cost_basis_usd(row: Dict[str, Any]) -> Optional[float]:
    """Episode entry cost in Data API v2: `total_size * avg_price`.

    Never use `total_cost_usdc` on a CLOSED row: once `current_size == 0` it holds
    only residual fees (~$0.0004), not what the wallet paid for the episode.
    """
    total_size = fnum(row.get("total_size") if row.get("total_size") is not None else row.get("totalSize"))
    avg_px = fnum(row.get("avg_price") if row.get("avg_price") is not None else row.get("avgPrice"))
    if total_size is not None and avg_px is not None and total_size > 0 and avg_px > 0:
        return total_size * avg_px
    cur_size = fnum(row.get("current_size") if row.get("current_size") is not None else row.get("size"))
    entry_cost = fnum(row.get("entry_cost_usdc"))
    if cur_size and cur_size > 0 and entry_cost is not None and entry_cost > 1.0:
        return entry_cost
    return None


def position_return(row: Dict[str, Any]) -> Optional[float]:
    """Net episode return as a fraction (+0.15 = +15%, -1.0 = -100%)."""
    pnl = fnum(row.get("total_pnl"))
    if pnl is None:
        pnl = fnum(row.get("realized_pnl"))
    if pnl is None or not math.isfinite(pnl):
        return None
    cost = position_cost_basis_usd(row)
    if cost is not None and cost > 0:
        ret = pnl / cost
        return max(-1.0, ret) if ret < 0 else ret
    pct = fnum(row.get("percent_realized_pnl"))
    if pct is None:
        pct = fnum(row.get("percent_pnl"))
    if pct is not None and math.isfinite(pct):
        ret = pct / 100.0
        return max(-1.0, ret) if ret < 0 else ret
    return None


def estimate_conservative_copy_ev_pct(
    closed: Dict[str, Any],
    econ: Optional[Dict[str, Any]] = None,
) -> Optional[float]:
    """Median source return minus +2c copy slippage (scaled by entry) and fee buffer.

    Uses the median, not the mean, so one +300% outlier cannot hide a stream of
    +1% scalps at 95c where +2c slippage alone costs >2.1% of stake.
    """
    econ = econ or {}
    med_ret = closed.get("median_closed_return")
    entry = closed.get("median_entry_price")
    if med_ret is None or entry is None or float(entry) <= 0:
        return None
    stress_c = float(econ.get("stress_slippage_cents", 2.0)) / 100.0
    fee_buf = float(econ.get("fee_buffer_rate", 0.003))
    net = float(med_ret) - stress_c / float(entry) - fee_buf
    return round(net * 100.0, 2)


def closed_position_metrics(
    rows: List[Dict[str, Any]],
    tiny_return: float = 0.05,
) -> Dict[str, Any]:
    """Качество завершённых сделок (exited + settled unredeemed losers) в $ и в %.

    Для непогашенных рассчитанных лузеров `realized_pnl` часто равен ~0 (их не
    redeem'ят за $0), а реальный убыток сидит в `total_pnl`. Поэтому `total_pnl`
    имеет приоритет, если он присутствует; иначе берём `realized_pnl`.
    """
    pnls = []
    rets: List[float] = []
    entries: List[float] = []
    for row in rows:
        value = fnum(row.get("total_pnl"))
        if value is None:
            value = fnum(row.get("realized_pnl"))
        if value is not None and math.isfinite(value):
            pnls.append(value)
        ret = position_return(row)
        if ret is not None and math.isfinite(ret):
            rets.append(ret)
        avg_px = fnum(row.get("avg_price") if row.get("avg_price") is not None else row.get("avgPrice"))
        if avg_px is not None and 0.001 <= avg_px < 1.0:
            entries.append(avg_px)
    med_ret = median(rets) if rets else None
    med_entry = median(entries) if entries else None
    ret_fields = {
        "return_sample_size": len(rets),
        "return_coverage": round(len(rets) / len(pnls), 4) if pnls else 0.0,
        "median_closed_return": round(med_ret, 4) if med_ret is not None else None,
        "median_closed_return_pct": round(med_ret * 100.0, 2) if med_ret is not None else None,
        "mean_closed_return_pct": (
            round(sum(max(-1.0, min(3.0, r)) for r in rets) / len(rets) * 100.0, 2) if rets else None
        ),
        "tiny_gain_share": (
            round(sum(1 for r in rets if 0.0 < r < tiny_return) / len(rets), 4) if rets else None
        ),
        "median_entry_price": round(med_entry, 4) if med_entry is not None else None,
        "median_payoff_multiple": round(1.0 / med_entry, 2) if med_entry else None,
    }
    if not pnls:
        return {
            "closed_sample_size": 0,
            "closed_win_rate": None,
            "avg_closed_pnl_usd": None,
            "median_closed_pnl_usd": None,
            "profit_factor": None,
            "gross_win_usd": 0.0,
            "gross_loss_usd": 0.0,
            **ret_fields,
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
        **ret_fields,
    }

def fetch_position_pages(
    client: ApiClient,
    address: str,
    status: str,
    limit: int,
    sort_by: str = "TIMESTAMP",
) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    cursor = None
    while len(rows) < limit:
        params: Dict[str, Any] = {
            "user": address,
            "status": status,
            "limit": min(500, limit - len(rows)),
            "sort_by": sort_by,
            "sort_direction": "DESC",
        }
        if cursor:
            params["cursor"] = cursor
        payload = client.api("positions", params)
        batch = payload.get("data") or []
        if not batch:
            break
        rows.extend(batch)
        cursor = extract_next_cursor(payload)
        if not cursor:
            break
    return rows[:limit]


def fetch_settled_closed_positions(
    client: ApiClient,
    address: str,
    limit: int,
    include_unredeemed_losers: bool = True,
) -> tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Объединяет CLOSED и REDEEMABLE_LOST без двойного счёта.

    Проигравшие токены стоят $0 и почти никогда не redeem'ятся, поэтому без
    REDEEMABLE_LOST win rate систематически завышен (наблюдалось 68–90% вместо ~35%).
    """
    closed = fetch_position_pages(client, address, "CLOSED", limit, sort_by="TIMESTAMP")
    for r in closed:
        r["_pos_status"] = "CLOSED"
    lost: List[Dict[str, Any]] = []
    lost_error = None
    if include_unredeemed_losers:
        try:
            lost = fetch_position_pages(client, address, "REDEEMABLE_LOST", limit, sort_by="TIMESTAMP")
            for r in lost:
                r["_pos_status"] = "REDEEMABLE_LOST"
        except Exception as exc:
            lost_error = str(exc)
            print(f"[settled] {address[:10]} REDEEMABLE_LOST unavailable: {exc}", file=sys.stderr)

    exited_pnls = [fnum(r.get("total_pnl")) if fnum(r.get("total_pnl")) is not None else fnum(r.get("realized_pnl")) for r in closed]
    exited_vals = [v for v in exited_pnls if v is not None]
    exited_wr = round(sum(1 for v in exited_vals if v > 0) / len(exited_vals), 4) if exited_vals else None
    lost_pnls = [fnum(r.get("total_pnl")) or 0.0 for r in lost]

    by_key: Dict[tuple, Dict[str, Any]] = {}
    for r in closed + lost:
        key = (r.get("condition_id"), r.get("token_id"))
        prev = by_key.get(key)
        # Settled remainder row (REDEEMABLE_LOST) already includes earlier partial sells in total_pnl.
        if prev is None or (prev["_pos_status"] == "CLOSED" and r["_pos_status"] != "CLOSED"):
            by_key[key] = r
    merged = sorted(
        by_key.values(),
        key=lambda r: int(fnum(r.get("last_event_at")) or 0),
        reverse=True,
    )[:limit]
    diag = {
        "exited_only_win_rate": exited_wr,
        "unredeemed_lost_count": sum(
            1
            for r in merged
            if r.get("_pos_status") == "REDEEMABLE_LOST"
            and (fnum(r.get("total_pnl")) or 0.0) < 0
        ),
        "unredeemed_lost_pnl_usd": round(sum(lost_pnls), 2),
        "settled_metrics_error": lost_error,
    }
    return merged, diag


def orderbook_metrics(
    client: ApiClient,
    trades: List[Dict[str, Any]],
    cfg: Dict[str, Any],
    live_token_ids: Optional[List[str]] = None,
) -> Dict[str, Any]:
    if not cfg.get("enabled"):
        return {}
    result: Dict[str, Any] = {"checked_markets": 0, "spreads": [], "ask_depths_usdc": []}
    # Check currently live positions FIRST: recent taker trades often point to
    # already settled matches whose books are empty.
    ordered_ids: List[str] = []
    seen = set()
    for tid in list(live_token_ids or []) + [t.get("token_id") for t in trades]:
        if tid and tid not in seen:
            seen.add(tid)
            ordered_ids.append(str(tid))
    max_markets = int(cfg.get("latest_markets", 3))
    candidate_ids = ordered_ids[: max_markets * 3]
    books: Dict[str, Dict[str, Any]] = {}
    if candidate_ids and hasattr(client, "books"):
        try:
            books = client.books(candidate_ids)
        except Exception:
            books = {}

    for token_id in candidate_ids:
        book = books.get(token_id)
        if book is None:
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
        if best_ask <= best_bid:
            continue
        spread = best_ask - best_bid
        # For copying BUY signals ask-side depth near the touch is what we consume.
        depth_ask = sum(size * price for price, size in asks if price <= best_ask + 0.02)
        result["spreads"].append(spread)
        result["ask_depths_usdc"].append(depth_ask)
        result["checked_markets"] += 1
        if result["checked_markets"] >= max_markets:
            break
    spreads = result.pop("spreads", [])
    depths = result.pop("ask_depths_usdc", [])
    result["median_spread"] = round(median(spreads), 4) if spreads else None
    result["min_depth_2c_usdc"] = round(min(depths), 2) if depths else None
    return result



def fetch_open_position_metrics(
    client: ApiClient,
    address: str,
    econ: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Все открытые позиции: отсекаем истёкшие и нулевую пыль, считаем горизонт."""
    econ = econ or {}
    min_live_val = float(econ.get("min_live_position_value_usd", 1.0))
    dust_px = float(econ.get("dust_price_ceiling", 0.02))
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
        cursor = extract_next_cursor(payload)
        if not cursor:
            break

    now = now_ts()
    horizons = []
    live_value = 0.0
    expired = 0
    dust = 0
    event_counts: Dict[str, int] = collections.Counter()
    live_tokens: List[Dict[str, Any]] = []
    for row in rows:
        # v2 OPEN includes settled-but-unredeemed rows; they are not live risk.
        if row.get("redeemable") is True:
            expired += 1
            continue
        end = row.get("end_date") or row.get("endDate")
        if not end:
            expired += 1
            continue
        try:
            end_str = str(end).strip()
            if len(end_str) == 10 and end_str[4] == "-" and end_str[7] == "-":
                # Date-only daily sports markets expire at end of that UTC day,
                # not 00:00 UTC (which would mark today's evening games expired).
                end_dt = dt.datetime.fromisoformat(end_str).replace(tzinfo=UTC) + dt.timedelta(hours=23, minutes=59, seconds=59)
            else:
                end_dt = dt.datetime.fromisoformat(end_str.replace("Z", "+00:00"))
                if end_dt.tzinfo is None:
                    end_dt = end_dt.replace(tzinfo=UTC)
            hours = (end_dt.timestamp() - now) / 3600.0
        except (TypeError, ValueError):
            expired += 1
            continue
        if hours > 0:
            cur_val = fnum(row.get("current_value") if row.get("current_value") is not None else row.get("currentValue"))
            cur_px = next(
                (v for v in (fnum(row.get("current_price")), fnum(row.get("curPrice")), fnum(row.get("cur_price"))) if v is not None),
                None,
            )
            cur_sz = fnum(row.get("current_size") if row.get("current_size") is not None else row.get("size"))
            if cur_val is None and cur_sz is not None and cur_px is not None:
                cur_val = cur_sz * cur_px
            is_dust = (
                bool(row.get("market_closed"))
                or (cur_val is not None and cur_val <= 0.01)
                or (cur_val is not None and cur_val < min_live_val and cur_px is not None and cur_px <= dust_px)
            )
            if is_dust:
                dust += 1
                continue
            horizons.append(hours)
            live_value += float(cur_val or 0.0)
            ev_id = row.get("event_id")
            if ev_id is not None:
                event_counts[str(ev_id)] += 1
            if row.get("token_id"):
                live_tokens.append({"token_id": str(row["token_id"]), "hours": hours})
        else:
            expired += 1

    live_tokens.sort(key=lambda x: x["hours"])
    return {
        "open_positions_api": len(rows),
        "open_positions_live": len(horizons),
        "open_positions_expired": expired,
        "open_positions_dust": dust,
        "open_positions_value_usd": round(live_value, 2),
        "same_event_live_legs_max": max(event_counts.values()) if event_counts else 0,
        "live_token_ids": [x["token_id"] for x in live_tokens[:6]],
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

    open_metrics = fetch_open_position_metrics(client, address, config.get("copy_economics"))
    early_failed = []
    if int(open_metrics["open_positions_live"]) < int(filters.get("min_open_positions", 1)):
        early_failed.append("no_live_open_positions")
    if int(open_metrics["open_positions_live"]) > int(filters.get("max_open_positions", 4)):
        early_failed.append("too_many_open_positions")
    max_open_horizon = filters.get("max_open_position_horizon_days")
    if max_open_horizon is not None and open_metrics["max_open_horizon_hours"] is not None:
        if float(open_metrics["max_open_horizon_hours"]) > float(max_open_horizon) * 24.0:
            early_failed.append("long_open_position")
    # Моментальный снимок 0/5 живых позиций НЕ обнуляет экономику действующего
    # кошелька. Ранний выход оставляем только для явных крайностей у новичков
    # (>max(20, 5*max_open) позиций или горизонт >30д), экономя API-запросы.
    is_tracked = candidate.get("discovery_source") == "previous_watchlist" or candidate.get("previous_score") is not None
    max_open_n = int(filters.get("max_open_positions", 4))
    extreme_open = (
        int(open_metrics["open_positions_live"]) > max(20, max_open_n * 5)
        or (open_metrics.get("max_open_horizon_hours") is not None and float(open_metrics["max_open_horizon_hours"]) > 30 * 24.0)
    )
    if early_failed and extreme_open and not is_tracked:
        name = (candidate.get("names") or [address[:10]])[0]
        return {
            "address": address,
            "name": name,
            "profile_url": f"https://polymarket.com/profile/{address}",
            "passed": False,
            "score": round(float(candidate.get("previous_score") or 0.0), 2),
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
    settled_cfg = config.get("settled_metrics") or {}
    closed_positions, settled_diag = fetch_settled_closed_positions(
        client,
        address,
        positions_limit,
        include_unredeemed_losers=bool(settled_cfg.get("include_unredeemed_losers", True)),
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
    econ = config.get("copy_economics") or {}
    tiny_return = float(econ.get("tiny_win_return_pct", 5.0)) / 100.0
    closed_metrics = closed_position_metrics(closed_positions, tiny_return=tiny_return)
    closed_metrics["all_time_pnl_to_volume_pct"] = (
        round(realized / volume * 100.0, 2)
        if realized is not None and volume is not None and volume > 0
        else None
    )
    closed_metrics["conservative_net_ev_pct"] = estimate_conservative_copy_ev_pct(closed_metrics, econ)

    max_drawdown, max_drawdown_pct = drawdown_from_points(pnl_points)
    live_token_ids = open_metrics.pop("live_token_ids", [])
    book = orderbook_metrics(
        client, taker_trades, config.get("orderbook_check", {}), live_token_ids=live_token_ids
    )

    failed: List[str] = list(early_failed)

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
    # Net % per trade gates: fail closed when cost basis is missing.
    min_ret_n = filters.get("min_return_sample_size")
    if min_ret_n is not None:
        require(
            int(closed_metrics.get("return_sample_size") or 0) >= int(min_ret_n),
            "return_sample_too_small",
        )
    min_ret_cov = filters.get("min_return_coverage")
    if min_ret_cov is not None:
        require(
            float(closed_metrics.get("return_coverage") or 0.0) >= float(min_ret_cov),
            "return_history_incomplete",
        )
    min_ret_pct = filters.get("min_median_closed_return_pct")
    if min_ret_pct is not None:
        require(
            closed_metrics.get("median_closed_return_pct") is not None
            and float(closed_metrics["median_closed_return_pct"]) >= float(min_ret_pct),
            "low_return_per_trade",
        )
    max_tiny = filters.get("max_tiny_gain_share")
    if max_tiny is not None:
        require(
            closed_metrics.get("tiny_gain_share") is not None
            and float(closed_metrics["tiny_gain_share"]) <= float(max_tiny),
            "scalp_tiny_gains",
        )
    min_ptv = filters.get("min_pnl_to_volume_pct")
    if min_ptv is not None:
        require(
            closed_metrics.get("all_time_pnl_to_volume_pct") is not None
            and float(closed_metrics["all_time_pnl_to_volume_pct"]) >= float(min_ptv),
            "low_pnl_to_volume",
        )
    min_net_ev = filters.get("min_conservative_net_ev_pct")
    if min_net_ev is not None:
        require(
            closed_metrics.get("conservative_net_ev_pct") is not None
            and float(closed_metrics["conservative_net_ev_pct"]) >= float(min_net_ev),
            "non_positive_stress_ev",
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

    ptv_frac = (float(closed_metrics["all_time_pnl_to_volume_pct"]) / 100.0) if closed_metrics.get("all_time_pnl_to_volume_pct") is not None else 0.0
    edge_score = (
        0.25 * clip01((realized or 0.0) / 100000.0)
        + 0.25 * clip01(ptv_frac / 0.20)
        + 0.25 * (1.0 if ex_best is not None and ex_best > 0 else 0.0)
        + 0.25 * (1.0 if month_pnl is not None and month_pnl > 0 else 0.0)
    )
    repeat_score = (
        0.40 * clip01(markets / 500.0)
        + 0.30 * clip01(trade_count / 5000.0)
        + 0.30 * clip01(age_days / 365.0)
    )
    # Не премируем голую частоту скальпа: вместо fills/hour учитываем потенциал
    # цены входа (95c -> ~5% потолка даёт 0 баллов; <=50c -> >=100% даёт максимум).
    hold = median_hold_hours or 0.0
    hold_score = clip01(min(hold, 72.0) / 12.0) * (1.0 - clip01((hold - 72.0) / 96.0))
    med_entry_px = closed_metrics.get("median_entry_price")
    payoff = (1.0 / float(med_entry_px) - 1.0) if med_entry_px else 0.0
    upside_score = clip01((payoff - 0.10) / 0.90)

    def clean_share_reward(val: Optional[float], scale: float) -> float:
        # 0.0 — честный ноль (нет MM/ребейтов/просадки), а не «нет данных».
        # None остаётся консервативным 0 баллов; сам None уже ловится require().
        return 0.0 if val is None else 1.0 - clip01(max(0.0, float(val)) / scale)

    copy_score = (
        0.20 * clean_share_reward(short_market_share, 0.5)
        + 0.15 * clean_share_reward(both_outcome_ratio, 0.5)
        + 0.15 * clean_share_reward(maker_share, 0.8)
        + 0.20 * hold_score
        + 0.20 * upside_score
        + 0.10 * (1.0 if last_trade_age_hours is not None and last_trade_age_hours <= 72 else 0.0)
    )
    risk_score = (
        0.40 * clean_share_reward(top1_share, 0.5)
        + 0.30 * clean_share_reward(rebate_share, 0.5)
        + 0.30 * clean_share_reward(max_drawdown_pct, 0.5)
    )
    freshness_score = 0.60 * (1.0 if week_pnl is not None and week_pnl > 0 else 0.0) + 0.40 * (
        1.0 if last_trade_age_hours is not None and last_trade_age_hours <= 24 else 0.0
    )
    quality_score = (
        0.25 * clip01((closed_metrics["closed_win_rate"] or 0.0) / 0.70)
        + 0.25 * clip01((closed_metrics["profit_factor"] or 0.0) / 2.5)
        + 0.50 * clip01(max(0.0, closed_metrics.get("median_closed_return") or 0.0) / 0.30)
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
            **settled_diag,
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
    max_per_day = max(1, int(policy.get("max_changes_per_day", 2)))
    cooldown_sec = max(0.0, float(policy.get("readd_cooldown_hours", 24.0))) * 3600.0
    snap_need = max(1, int(policy.get("snapshot_confirm_scans", 3)))
    hard_filter_codes = set(policy.get("hard_filter_codes") or [])
    snapshot_codes = set(policy.get("snapshot_filter_codes") or [])

    def parse_ts(value: Any) -> Optional[float]:
        if not value:
            return None
        try:
            parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            return parsed.timestamp()
        except (TypeError, ValueError):
            return None

    changes_today = 0
    for entry in (previous or {}).get("change_log") or []:
        ts = parse_ts((entry or {}).get("ts"))
        if ts is not None and 0 <= now - ts < 86400 and ((entry.get("added") or []) or (entry.get("removed") or [])):
            changes_today += 1
    run_budget = max(0, min(max_changes, max_per_day - changes_today))

    recently_removed = (previous or {}).get("recently_removed") or {}

    def in_cooldown(address: str) -> bool:
        ts = parse_ts(recently_removed.get(address.lower()))
        return ts is not None and 0 <= now - ts < cooldown_sec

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
        reasons = list(fresh.get("failed_reasons") or [])
        failed_scans = int(old.get("consecutive_failed_scans") or 0) + 1
        grace_since = old.get("grace_since") or iso_utc(now)
        row.update(
            watchlist_state="GRACE",
            grace_since=grace_since,
            consecutive_failed_scans=failed_scans,
            failed_reasons=reasons,
        )
        if any(code in hard_filter_codes for code in reasons):
            # Доказанная экономическая/блок причина (например, копеечный скальп
            # с минусовым EV или минус наших копий) убирает адрес сразу.
            continue
        snapshot_only = bool(reasons) and set(reasons) <= snapshot_codes
        if snapshot_only:
            # Мигание счётчика открытых позиций требует N подряд подтверждений,
            # затем замену всё равно ограничивают гистерезис, cooldown и лимит/сутки.
            if failed_scans >= snap_need and run_budget > 0:
                expired.append(row)
            else:
                kept[address] = row
            continue
        try:
            grace_started = parse_ts(grace_since) or now
        except (TypeError, ValueError):
            grace_started = now
        if now - grace_started >= grace_days * 86400:
            expired.append(row)
        else:
            kept[address] = row

    candidates = sorted(
        [
            row for address, row in observed.items()
            if address not in current and address not in kept and row.get("passed") and not in_cooldown(address)
        ],
        key=lambda row: float(row.get("score") or 0),
        reverse=True,
    )
    additions = 0
    # Expired-grace entries are provisionally retained unless properly replaced.
    # Count them when calculating genuinely free slots to avoid evicting them by
    # truncation, while still admitting qualified candidates to empty slots.
    vacancies = max(0, limit - len(kept) - len(expired))
    for candidate in candidates:
        if additions >= run_budget:
            break
        if vacancies > 0:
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
    now = now_ts()
    now_iso = iso_utc(now)
    passed = stabilize_watchlist(evaluated, previous, config, now=now)

    policy = config.get("watchlist_policy") or {}
    cooldown_sec = max(0.0, float(policy.get("readd_cooldown_hours", 24.0))) * 3600.0
    prev_rows = {str(w.get("address") or "").lower(): w for w in (previous or {}).get("wallets") or [] if w.get("address")}
    new_rows = {str(w.get("address") or "").lower(): w for w in passed if w.get("address")}
    added_addrs = sorted(set(new_rows) - set(prev_rows))
    removed_addrs = sorted(set(prev_rows) - set(new_rows))

    def _p_ts(v: Any) -> Optional[float]:
        if not v:
            return None
        try:
            d = dt.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
            return (d if d.tzinfo else d.replace(tzinfo=UTC)).timestamp()
        except (TypeError, ValueError):
            return None

    recently_removed: Dict[str, str] = {}
    for addr, ts_s in ((previous or {}).get("recently_removed") or {}).items():
        ts = _p_ts(ts_s)
        if ts is not None and 0 <= now - ts < cooldown_sec and addr not in new_rows:
            recently_removed[str(addr).lower()] = str(ts_s)
    for addr in removed_addrs:
        recently_removed[addr] = now_iso

    change_log = [
        e for e in ((previous or {}).get("change_log") or [])
        if isinstance(e, dict) and (_p_ts(e.get("ts")) is not None and now - float(_p_ts(e.get("ts"))) < 7 * 86400)
    ]
    summary: List[str] = []
    if added_addrs or removed_addrs:
        change_log.append({"ts": now_iso, "added": added_addrs, "removed": removed_addrs})

        def short(w: Dict[str, Any]) -> str:
            addr = str(w.get("address") or "")
            return f"{w.get('name') or addr[:10]} ({addr[:8]}…)" if addr else str(w.get("name") or "?")

        paired = min(len(added_addrs), len(removed_addrs))
        for i in range(paired):
            out_w, in_w = prev_rows[removed_addrs[i]], new_rows[added_addrs[i]]
            st = in_w.get("stats") or {}
            ret = st.get("median_closed_return_pct")
            ev = st.get("conservative_net_ev_pct")
            ret_s = f"медиана {float(ret):+.1f}%" if ret is not None else "медиана —"
            ev_s = f"нетто-EV {float(ev):+.1f}%" if ev is not None else "нетто-EV —"
            summary.append(f"{short(out_w)} → {short(in_w)} · {ret_s} · {ev_s}")
        for addr in added_addrs[paired:]:
            in_w = new_rows[addr]
            st = in_w.get("stats") or {}
            ret = st.get("median_closed_return_pct")
            summary.append(f"+ {short(in_w)} · " + (f"медиана {float(ret):+.1f}%" if ret is not None else "медиана —"))
        for addr in removed_addrs[paired:]:
            out_w = prev_rows[addr]
            obs = next((x for x in evaluated if str(x.get("address") or "").lower() == addr), {})
            why = ",".join(obs.get("failed_reasons") or []) or "вне shortlist"
            summary.append(f"− {short(out_w)} · {why}")

    filters = config.get("filters") or {}
    max_h_days = float(filters.get("max_open_position_horizon_days", 7))
    watchlist = {
        "generated_at": now_iso,
        "source": "Polymarket Data API v2",
        "schema_version": 3,
        "change_summary_ru": summary[:2],
        "recently_removed": recently_removed,
        "change_log": change_log[-60:],
        "execution_guardrails": {
            "max_signal_horizon_hours": max_h_days * 24.0,
            "max_legs_per_event": 1,
            "price_min": 0.30,
            "price_max": 0.90,
            "max_spread_cents": 2.5,
            "min_depth_2c_usd": 100.0,
            "note": (
                "Enforce on EVERY new copy signal on Railway (pmcw_max_horizon_hours <= "
                f"{max_h_days * 24.0:.0f}), not only in daily scanner."
            ),
        },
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
        "generated_at": now_iso,
        "stats": stats,
        "filters": config["filters"],
        "change_summary_ru": summary[:2],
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
        "| # | Wallet | Score | Медиана % | Нетто-EV % | PnL/оборот | All-time PnL | Hold h | State / reasons |",
        "|---:|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    for index, wallet in enumerate(passed, 1):
        s = wallet["stats"]
        c = wallet["copyability"]
        label = wallet.get("name") or wallet["address"][:10]
        prof = wallet.get("profile_url") or f"https://polymarket.com/profile/{wallet['address']}"
        med_r = f"{s['median_closed_return_pct']:+.1f}%" if s.get("median_closed_return_pct") is not None else "—"
        net_ev = f"{s['conservative_net_ev_pct']:+.1f}%" if s.get("conservative_net_ev_pct") is not None else "—"
        ptv = f"{s['all_time_pnl_to_volume_pct']:.2f}%" if s.get("all_time_pnl_to_volume_pct") is not None else "—"
        st_txt = wallet.get("watchlist_state") or "ACTIVE"
        why = ", ".join(wallet.get("failed_reasons") or [])
        lines.append(
            f"| {index} | [{label}]({prof}) | {wallet['score']:.1f} | {med_r} | {net_ev} | {ptv} | "
            f"${s.get('realized_pnl_usdc') or 0:,.0f} | {c.get('median_hold_hours') or 0:.1f} | "
            f"{st_txt}{(': ' + why) if why else ''} |"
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
        if not address:
            continue
        if address not in merged:
            merged[address] = {
                "address": address,
                "names": [old.get("name")] if old.get("name") else [],
                "discovery_source": "previous_watchlist",
                "previous_score": old.get("score"),
            }
        else:
            merged[address].setdefault("previous_score", old.get("score"))
            if not merged[address].get("names") and old.get("name"):
                merged[address]["names"] = [old.get("name")]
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
