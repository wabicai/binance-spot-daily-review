#!/usr/bin/env python3
"""Collect pre-review crypto sentiment, derivatives funding/OI, and news feeds.

Designed to run with stdlib only and short per-source timeouts so a single
unreachable upstream never blocks or fails the Codex review pipeline.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import re
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "reports" / "latest_market_intel.json"
DEFAULT_CACHE = ROOT / "cache" / "latest.json"

USER_AGENT = "binance-spot-daily-review/1.0"
HTTP_TIMEOUT = 8
BENCHMARK_FUTURES_SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT")
MACRO_KEYWORDS = (
    "fed", "fomc", "cpi", "ppi", "etf", "sec", "tariff", "inflation",
    "rate cut", "rate hike", "hack", "exploit", "delist", "listing",
    "binance", "unlock", "liquidation", "whale", "stablecoin", "regulation",
)


def _http_get_text(url: str, timeout: float = HTTP_TIMEOUT) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json, application/xml, text/xml, */*",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _http_get_json(url: str, timeout: float = HTTP_TIMEOUT) -> Any:
    return json.loads(_http_get_text(url, timeout=timeout))


def fetch_fear_and_greed() -> dict[str, Any]:
    """Fetch Alternative.me Crypto Fear & Greed Index (last 7 days)."""
    raw = _http_get_json("https://api.alternative.me/fng/?limit=7")
    rows = raw.get("data") or []
    if not rows:
        return {"error": "empty_response"}
    latest = rows[0]
    values = [int(item["value"]) for item in rows if str(item.get("value", "")).isdigit()]
    val = int(latest["value"])
    prev = values[1] if len(values) > 1 else None
    ts = int(latest.get("timestamp", 0) or 0)
    as_of = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds") if ts else ""
    return {
        "source": "alternative.me/fng",
        "value": val,
        "classification": str(latest.get("value_classification", "")),
        "prev_1d": prev,
        "change_1d": None if prev is None else val - prev,
        "avg_7d": round(sum(values) / len(values), 1) if values else None,
        "as_of": as_of,
    }


def fetch_funding_rates(symbols: list[str]) -> dict[str, Any]:
    """Fetch Binance USDT-M perpetual funding rates & mark/index basis."""
    raw = _http_get_json("https://fapi.binance.com/fapi/v1/premiumIndex")
    if not isinstance(raw, list):
        return {"error": "unexpected_payload"}
    symbol_set = {s.upper() for s in symbols} | set(BENCHMARK_FUTURES_SYMBOLS)
    matched: dict[str, dict[str, Any]] = {}
    for item in raw:
        sym = str(item.get("symbol", "")).upper()
        if sym not in symbol_set:
            continue
        try:
            funding = float(item.get("lastFundingRate", 0) or 0)
            mark = float(item.get("markPrice", 0) or 0)
            index = float(item.get("indexPrice", 0) or 0)
        except (TypeError, ValueError):
            continue
        basis_bps = round(((mark - index) / index) * 10000, 2) if index > 0 else 0.0
        matched[sym] = {
            "funding_rate_pct": round(funding * 100, 4),
            "annualized_pct": round(funding * 3 * 365 * 100, 1),
            "basis_bps": basis_bps,
        }

    # Keep benchmarks + most extreme funding symbols to keep prompt concise
    ordered: dict[str, dict[str, Any]] = {}
    for sym in BENCHMARK_FUTURES_SYMBOLS:
        if sym in matched:
            ordered[sym] = matched[sym]
    others = sorted(
        ((s, v) for s, v in matched.items() if s not in ordered),
        key=lambda kv: abs(kv[1]["funding_rate_pct"]),
        reverse=True,
    )
    for sym, val in others[:12]:
        ordered[sym] = val

    rates = [v["funding_rate_pct"] for v in matched.values()]
    return {
        "source": "binance_fapi/premiumIndex",
        "avg_funding_rate_pct": round(sum(rates) / len(rates), 4) if rates else None,
        "symbols": ordered,
    }


def fetch_positioning() -> dict[str, Any]:
    """Fetch Binance Futures global long/short ratio & 4h open interest change."""
    result: dict[str, dict[str, Any]] = {}
    for sym in BENCHMARK_FUTURES_SYMBOLS:
        entry: dict[str, Any] = {}
        try:
            ls_raw = _http_get_json(
                f"https://fapi.binance.com/futures/data/globalLongShortAccountRatio?symbol={sym}&period=4h&limit=1"
            )
            if isinstance(ls_raw, list) and ls_raw:
                entry["long_short_ratio"] = round(float(ls_raw[-1].get("longShortRatio", 0)), 3)
                entry["long_pct"] = round(float(ls_raw[-1].get("longAccount", 0)) * 100, 1)
        except Exception:
            pass
        try:
            oi_raw = _http_get_json(
                f"https://fapi.binance.com/futures/data/openInterestHist?symbol={sym}&period=4h&limit=2"
            )
            if isinstance(oi_raw, list) and oi_raw:
                latest_oi = float(oi_raw[-1].get("sumOpenInterestValue", 0) or 0)
                entry["oi_usdt_m"] = round(latest_oi / 1_000_000, 1)
                if len(oi_raw) >= 2:
                    prev_oi = float(oi_raw[-2].get("sumOpenInterestValue", 0) or 0)
                    if prev_oi > 0:
                        entry["oi_change_4h_pct"] = round(((latest_oi - prev_oi) / prev_oi) * 100, 2)
        except Exception:
            pass
        if entry:
            result[sym] = entry
    return {
        "source": "binance_fapi/futures_data",
        "benchmarks": result,
    }


def _clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def fetch_rss_news(source_name: str, url: str, limit: int = 8) -> list[dict[str, str]]:
    xml_text = _http_get_text(url)
    root = ET.fromstring(xml_text)
    items: list[dict[str, str]] = []
    for node in root.findall(".//item")[:limit]:
        title = _clean_text(node.findtext("title") or "")
        link = _clean_text(node.findtext("link") or "")
        pub_date = _clean_text(node.findtext("pubDate") or "")
        if not title:
            continue
        items.append({
            "source": source_name,
            "title": title[:140],
            "published": pub_date[:32],
            "url": link,
        })
    return items


def fetch_binance_announcements(limit: int = 8) -> list[dict[str, str]]:
    url = "https://www.binance.com/bapi/composite/v1/public/cms/article/list/query?type=1&pageNo=1&pageSize=6"
    raw = _http_get_json(url)
    catalogs = (raw.get("data") or {}).get("catalogs") or []
    items: list[dict[str, str]] = []
    # Prioritize New Listing (48), Delisting (161), Latest Binance News (49), Latest Activities (93)
    priority_catalogs = {48, 49, 161}
    ordered_catalogs = sorted(
        catalogs,
        key=lambda c: (0 if c.get("catalogId") in priority_catalogs else 1, c.get("catalogId", 999)),
    )
    for cat in ordered_catalogs:
        cat_name = str(cat.get("catalogName", "Binance"))
        for art in (cat.get("articles") or [])[:3]:
            title = _clean_text(art.get("title") or "")
            code = str(art.get("code") or "")
            rel_ms = int(art.get("releaseDate", 0) or 0)
            published = (
                datetime.fromtimestamp(rel_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                if rel_ms else ""
            )
            if not title:
                continue
            items.append({
                "source": f"Binance/{cat_name}",
                "title": title[:140],
                "published": published,
                "url": f"https://www.binance.com/en/support/announcement/{code}" if code else "",
            })
            if len(items) >= limit:
                return items
    return items


def _score_headline(title: str, base_assets: set[str]) -> int:
    lower = title.lower()
    score = 0
    for asset in base_assets:
        if len(asset) >= 3 and re.search(rf"\b{re.escape(asset.lower())}\b", lower):
            score += 3
    for kw in MACRO_KEYWORDS:
        if kw in lower:
            score += 2
    return score


def collect_market_intel(
    symbols: list[str] | None = None,
    *,
    out_path: Path | None = None,
    max_news_items: int = 16,
) -> dict[str, Any]:
    """Collect sentiment, funding/positioning, and crypto news in parallel."""
    symbols = [s.upper() for s in (symbols or []) if isinstance(s, str)]
    base_assets = {s.removesuffix("USDT") for s in symbols if s.endswith("USDT")} | {"BTC", "ETH", "SOL", "BNB", "XRP"}

    tasks = {
        "fear_greed": fetch_fear_and_greed,
        "funding": lambda: fetch_funding_rates(symbols),
        "positioning": fetch_positioning,
        "news_binance": lambda: fetch_binance_announcements(limit=6),
        "news_coindesk": lambda: fetch_rss_news("CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/", limit=8),
        "news_cointelegraph": lambda: fetch_rss_news("CoinTelegraph", "https://cointelegraph.com/rss", limit=8),
    }

    results: dict[str, Any] = {}
    errors: dict[str, str] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        future_map = {pool.submit(fn): name for name, fn in tasks.items()}
        for fut, name in future_map.items():
            try:
                results[name] = fut.result(timeout=HTTP_TIMEOUT + 3)
            except Exception as exc:
                errors[name] = f"{type(exc).__name__}: {str(exc)[:120]}"

    # Combine, deduplicate, and prioritize news headlines
    raw_news: list[dict[str, str]] = []
    for key in ("news_binance", "news_coindesk", "news_cointelegraph"):
        raw_news.extend(results.get(key) or [])

    seen_titles: set[str] = set()
    unique_news: list[dict[str, str]] = []
    for item in raw_news:
        norm = item["title"].lower()
        if norm in seen_titles:
            continue
        seen_titles.add(norm)
        unique_news.append(item)

    # Keep top Binance announcements + highest-relevance headlines
    binance_items = [i for i in unique_news if i["source"].startswith("Binance/")][:5]
    other_items = [i for i in unique_news if not i["source"].startswith("Binance/")]
    other_items.sort(key=lambda i: _score_headline(i["title"], base_assets), reverse=True)
    selected_news = (binance_items + other_items)[:max_news_items]

    payload: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "sentiment": results.get("fear_greed") or {"error": errors.get("fear_greed", "unavailable")},
        "derivatives": {
            "funding": results.get("funding") or {"error": errors.get("funding", "unavailable")},
            "positioning": results.get("positioning") or {"error": errors.get("positioning", "unavailable")},
        },
        "news": selected_news,
        "news_count": len(selected_news),
        "errors": errors,
    }

    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description="Collect crypto sentiment, derivatives, and news")
    parser.add_argument("--cache", default=str(DEFAULT_CACHE))
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    args = parser.parse_args()

    symbols: list[str] = []
    cache_path = Path(args.cache)
    if cache_path.exists():
        try:
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
            symbols = list((cache.get("market_data") or {}).keys())
        except Exception:
            pass

    out_path = Path(args.out)
    if not out_path.is_absolute():
        out_path = ROOT / out_path

    payload = collect_market_intel(symbols, out_path=out_path)
    fg = payload.get("sentiment", {})
    print(
        f"Wrote {out_path} "
        f"(F&G={fg.get('value')} {fg.get('classification')}, "
        f"funding_symbols={len((payload.get('derivatives', {}).get('funding', {}).get('symbols') or {}))}, "
        f"news={payload.get('news_count')}, errors={len(payload.get('errors') or {})})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
