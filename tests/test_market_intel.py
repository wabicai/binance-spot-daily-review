import json
from scripts import codex_review, market_intel


def test_codex_models_excludes_dead_devin_fallbacks():
    assert all(not m.startswith("devin/") for m in codex_review.CODEX_MODELS)
    assert "gpt-6.1-sol" in codex_review.CODEX_MODELS
    assert "deepseek-v4.1-flash" in codex_review.CODEX_MODELS


def test_build_prompt_injects_market_intel():
    intel = {
        "generated_at": "2026-12-08T03:00:00+00:00",
        "sentiment": {"value": 7, "classification": "Extreme Fear"},
        "derivatives": {
            "funding": {"avg_funding_rate_pct": 0.001, "symbols": {"BTCUSDT": {"funding_rate_pct": 0.0001}}},
            "positioning": {"benchmarks": {"BTCUSDT": {"long_short_ratio": 2.13}}},
        },
        "news": [
            {"source": "CoinDesk", "title": "Bitcoin drops amid macro fear", "published": "Tue", "url": "https://coindesk.com/a"}
        ],
        "news_count": 1,
    }
    prompt = codex_review.build_prompt(
        {"market_data": {}},
        {"rows": []},
        {"positions": {}},
        20,
        80,
        market="spot",
        market_intel=intel,
    )
    assert "Extreme Fear" in prompt
    assert "Bitcoin drops amid macro fear" in prompt
    assert "2.13" in prompt


def test_collect_market_intel_handles_partial_failures(monkeypatch, tmp_path):
    monkeypatch.setattr(market_intel, "fetch_fear_and_greed", lambda: {"value": 12, "classification": "Extreme Fear"})
    monkeypatch.setattr(market_intel, "fetch_funding_rates", lambda syms: {"avg_funding_rate_pct": -0.005, "symbols": {"BTCUSDT": {"funding_rate_pct": -0.005}}})
    monkeypatch.setattr(market_intel, "fetch_positioning", lambda: (_ for _ in ()).throw(RuntimeError("timeout")))
    monkeypatch.setattr(market_intel, "fetch_binance_announcements", lambda limit=6: [
        {"source": "Binance/Listing", "title": "Binance Lists NEWCOIN", "published": "2026-12-08", "url": "https://binance.com/1"}
    ])
    monkeypatch.setattr(market_intel, "fetch_rss_news", lambda src, url, limit=8: [
        {"source": src, "title": "BTC ETF sees inflows", "published": "Tue", "url": f"https://{src.lower()}.com/1"}
    ])

    out_file = tmp_path / "latest_market_intel.json"
    result = market_intel.collect_market_intel(["BTCUSDT", "ETHUSDT"], out_path=out_file)

    assert result["sentiment"]["value"] == 12
    assert "positioning" in result["errors"]
    # Duplicate "BTC ETF sees inflows" from CoinDesk + CoinTelegraph should be deduped to 1
    assert result["news_count"] == 2
    assert out_file.exists()
    saved = json.loads(out_file.read_text(encoding="utf-8"))
    assert saved["news_count"] == 2
