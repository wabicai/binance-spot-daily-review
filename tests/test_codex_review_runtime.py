import json
import subprocess
from pathlib import Path

import pytest

from scripts import codex_review


def _decision_payload() -> dict:
    return {
        "as_of": "2026-07-27T10:00:00+08:00",
        "summary": "测试",
        "decisions": [],
    }


def test_build_prompt_compacts_history_and_bounds_tools():
    cache = {
        "generated_at": "2026-07-27T10:00:00+08:00",
        "source": "binance_spot",
        "benchmark": "BTCUSDT",
        "quote_asset": "USDT",
        "market_data": {
            "BTCUSDT": {
                "name": "Bitcoin",
                "snapshot": {"price": 65000},
                "history": {"sentinel": "不应进入提示词"},
            },
            "ETHUSDT": {
                "name": "Ethereum",
                "snapshot": {"price": 1900},
                "history": {"sentinel": "也不应进入提示词"},
            },
        },
    }

    prompt = codex_review.build_prompt(
        cache,
        {"rows": []},
        {"positions": {}},
        20,
        80,
        market="futures",
    )

    assert "不应进入提示词" not in prompt
    assert '"BTCUSDT"' in prompt
    assert '"ETHUSDT"' in prompt
    assert "最多进行一轮内置联网搜索" in prompt
    assert "禁止执行 shell、curl" in prompt


def test_run_codex_degrades_to_deterministic_hold(monkeypatch, tmp_path):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 1, stdout="正在搜索新闻", stderr="")

    monkeypatch.setattr(codex_review, "_run_codex_process", fake_run)

    result = codex_review.run_codex("测试提示词", tmp_path / "decision.json")

    assert result["decisions"] == []
    assert "保持全部仓位不变" in result["summary"]
    assert len(calls) == len(codex_review.CODEX_MODELS)
    assert "--search" in calls[0][0]
    assert "--ephemeral" in calls[0][0]
    assert "--ignore-rules" in calls[0][0]
    assert "--output-schema" in calls[0][0]
    assert calls[0][1]["timeout"] == codex_review.CODEX_TIMEOUT_SECONDS
    assert calls[0][1]["env"]["CODEX_HOME"].endswith(".codex-review")


def test_run_codex_retries_transient_provider_failure(monkeypatch, tmp_path):
    payload = _decision_payload()
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if len(calls) == 1:
            return subprocess.CompletedProcess(
                cmd,
                1,
                stdout="",
                stderr="unexpected status 503 Service Unavailable: server_is_overloaded",
            )
        raw_path = cmd[cmd.index("--output-last-message") + 1]
        with open(raw_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(codex_review, "_run_codex_process", fake_run)
    monkeypatch.setattr(codex_review.time, "sleep", lambda seconds: None)

    assert codex_review.run_codex("测试提示词", tmp_path / "decision.json") == payload
    assert len(calls) == 2


def test_run_codex_prefers_last_message_file(monkeypatch, tmp_path):
    payload = _decision_payload()

    def fake_run(cmd, **kwargs):
        raw_path = cmd[cmd.index("--output-last-message") + 1]
        with open(raw_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
        return subprocess.CompletedProcess(cmd, 0, stdout="中间进度文本", stderr="")

    monkeypatch.setattr(codex_review, "_run_codex_process", fake_run)

    assert codex_review.run_codex("测试提示词", tmp_path / "decision.json") == payload


def test_run_codex_degrades_when_model_returns_invalid_decision(monkeypatch, tmp_path):
    payload = {
        "as_of": "2026-08-06T08:01:36Z",
        "summary": "测试无效信心字段",
        "decisions": [
            {
                "symbol": "BNBUSDT",
                "action": "build",
                "target_weight_pct": 30,
                "max_order_usdt": 14.2,
                "stop_loss_price": 577,
                "side": "long",
                "confidence": "medium",
                "technical_reason": "测试",
                "fundamental_reason": "",
                "news_reason": "",
                "sources": ["技术预筛"],
            }
        ],
    }

    def fake_run(cmd, **kwargs):
        raw_path = cmd[cmd.index("--output-last-message") + 1]
        with open(raw_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(codex_review, "_run_codex_process", fake_run)

    result = codex_review.run_codex("测试提示词", tmp_path / "decision.json")

    assert result["decisions"] == []
    assert "保持全部仓位不变" in result["summary"]
    assert "confidence must be numeric" in result["summary"]


@pytest.mark.parametrize("error", [
    "ERROR: Selected model is at capacity. Please try a different model.",
    "ERROR: unexpected status 429 Too Many Requests",
    "ERROR: unexpected status 503 Service Unavailable: auth_unavailable",
])
def test_busy_model_switches_before_retrying(monkeypatch, tmp_path, error):
    models = []
    def fake_run(cmd, **kwargs):
        models.append(cmd[cmd.index("--model") + 1])
        if len(models) == 1:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=error)
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(_decision_payload()), stderr="")
    monkeypatch.setattr(codex_review, "_run_codex_process", fake_run)
    monkeypatch.setattr(codex_review.time, "sleep", lambda _: pytest.fail("must switch before waiting"))
    assert codex_review.run_codex("probe", tmp_path / "decision.json") == _decision_payload()
    assert models == list(codex_review.CODEX_MODELS[:2])


def test_all_providers_retry_once_then_hold(monkeypatch, tmp_path):
    models, delays = [], []
    def fake_run(cmd, **kwargs):
        models.append(cmd[cmd.index("--model") + 1])
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="ERROR: model at capacity")
    monkeypatch.setattr(codex_review, "_run_codex_process", fake_run)
    monkeypatch.setattr(codex_review.time, "sleep", delays.append)
    result = codex_review.run_codex("probe", tmp_path / "decision.json")
    assert result["decisions"] == []
    assert models == list(codex_review.CODEX_MODELS) * 2
    assert len(delays) == len(codex_review.CODEX_MODELS)
    assert len(result["summary"]) <= 300
    assert len(list(tmp_path.glob("decision_raw_*.txt"))) == len(models)


def test_search_error_retries_with_search_explicitly_disabled(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(codex_review, "CODEX_MODELS", ("test-model",))
    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if "--search" in cmd:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="ERROR: web_search tool unavailable")
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(_decision_payload()), stderr="")
    monkeypatch.setattr(codex_review, "_run_codex_process", fake_run)
    monkeypatch.setattr(codex_review.time, "sleep", lambda _: None)
    assert codex_review.run_codex("probe", tmp_path / "decision.json") == _decision_payload()
    assert len(calls) == 2
    assert 'web_search="disabled"' in calls[1]
    assert "禁止 build/add" in calls[1][-1]


def test_offline_fallback_rejects_increased_exposure(monkeypatch, tmp_path):
    monkeypatch.setattr(codex_review, "CODEX_MODELS", ("test-model",))
    payload = _decision_payload()
    payload["decisions"] = [{
        "symbol": "BTCUSDT", "action": "build", "target_weight_pct": 1,
        "max_order_usdt": 10, "stop_loss_price": 1, "confidence": 0.5,
        "sources": ["https://example.com/fabricated-news"],
    }]
    def fake_run(cmd, **kwargs):
        if "--search" in cmd:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="ERROR: web_search unavailable")
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
    monkeypatch.setattr(codex_review, "_run_codex_process", fake_run)
    monkeypatch.setattr(codex_review.time, "sleep", lambda _: None)
    result = codex_review.run_codex("probe", tmp_path / "decision.json")
    assert result["decisions"] == []
    assert "offline fallback cannot build/add" in result["summary"]


def test_timeout_tries_other_model_and_preserves_diagnostic(monkeypatch, tmp_path):
    calls = []
    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"], output=b"partial", stderr=b"timeout")
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(_decision_payload()), stderr="")
    monkeypatch.setattr(codex_review, "_run_codex_process", fake_run)
    assert codex_review.run_codex("probe", tmp_path / "decision.json") == _decision_payload()
    assert calls[0][calls[0].index("--model") + 1] != calls[1][calls[1].index("--model") + 1]
    assert "partial" in (tmp_path / "decision_raw_online_1.txt").read_text()


def test_total_deadline_stops_attempts(monkeypatch, tmp_path):
    clock = [0.0]
    calls = []
    monkeypatch.setattr(codex_review, "CODEX_TOTAL_TIMEOUT_SECONDS", 5)
    monkeypatch.setattr(codex_review.time, "monotonic", lambda: clock[0])
    def fake_run(cmd, **kwargs):
        calls.append(kwargs["timeout"])
        clock[0] += kwargs["timeout"]
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
    monkeypatch.setattr(codex_review, "_run_codex_process", fake_run)
    result = codex_review.run_codex("probe", tmp_path / "decision.json")
    assert calls == [5]
    assert result["decisions"] == []
    assert "total review timeout" in result["summary"]


def test_missing_codex_returns_safe_hold(monkeypatch, tmp_path):
    def fake_run(cmd, **kwargs):
        raise FileNotFoundError("codex")
    monkeypatch.setattr(codex_review, "_run_codex_process", fake_run)
    result = codex_review.run_codex("probe", tmp_path / "decision.json")
    assert result["decisions"] == []
    assert "Codex CLI unavailable" in result["summary"]



def test_timeout_kills_launcher_and_child_process_group(tmp_path):
    import os
    import sys
    import time
    pid_file = tmp_path / "child.pid"
    child_code = "import os,time; from pathlib import Path; Path(" + repr(str(pid_file)) + ").write_text(str(os.getpid())); time.sleep(30)"
    launcher_code = "import subprocess,sys,time; subprocess.Popen([sys.executable, '-c', " + repr(child_code) + "]); time.sleep(30)"
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        codex_review._run_codex_process(
            [sys.executable, "-c", launcher_code], timeout=1, env=os.environ.copy(),
        )
    assert time.monotonic() - started < 5
    child_pid = int(pid_file.read_text())
    stat = Path(f"/proc/{child_pid}/stat")
    assert not stat.exists() or stat.read_text().split()[2] == "Z"
