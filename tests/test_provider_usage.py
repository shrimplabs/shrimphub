"""Provider usage normalizes every subscription to percent USED (MiniMax
reports remaining; OpenCode Go and Mistral report used)."""
from swarm import provider_usage


class _Resp:
    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


RESPONSES = {
    "minimax.io": {"model_remains": [{"model_name": "general", "current_interval_remaining_percent": 88,
                                      "current_weekly_remaining_percent": 100,
                                      "end_time": 1794477600000, "weekly_end_time": 1794787200000}]},
    "opencode.ai": {"usage": {"rolling": {"status": "ok", "percent": 0, "resetsAt": "2026-11-12T12:22:01.000Z"},
                              "weekly": {"status": "ok", "percent": 0, "resetsAt": "2026-11-16T00:00:00.000Z"},
                              "monthly": {"status": "ok", "percent": 3, "resetsAt": "2026-12-03T19:55:45.000Z"}}},
    "mistral.ai": {"vibe_budget": {"usage_percentage": 4.016, "initial_budget": 300.0, "currency": "USD",
                                   "reset_at": "2026-12-01T00:00:00Z", "payg_enabled": False},
                   "api_budget": {"usage_percentage": 13.75, "initial_budget": 30.0, "currency": "USD",
                                  "reset_at": "2026-12-01T00:00:00Z", "payg_enabled": False}},
}


def _get(url, headers):
    if "opencode.ai" in url:
        assert headers.get("x-opencode-session")  # Go rejects requests without it
    return _Resp(next(v for k, v in RESPONSES.items() if k in url))


def _used(report, provider):
    return {w["window"]: w["used_percent"] for w in report[provider]["windows"]}


def test_all_providers_report_percent_used():
    env = {"MINIMAX_API_KEY": "a", "OPENCODE_API_KEY": "b", "MISTRAL_API_KEY": "c"}
    report = provider_usage.collect(get=_get, env=env)
    assert _used(report, "minimax") == {"5h": 12.0, "weekly": 0.0}  # 88% remaining -> 12% used
    assert _used(report, "opencode-go") == {"5h": 0.0, "weekly": 0.0, "monthly": 3.0}
    assert _used(report, "mistral") == {"vibe_monthly": 4.0, "api_monthly": 13.8}
    assert report["mistral"]["windows"][0]["budget"] == 300.0


def test_a_failing_provider_does_not_hide_the_others():
    def get(url, headers):
        if "mistral.ai" in url:
            raise ConnectionError("down")
        return _get(url, headers)
    report = provider_usage.collect(get=get, env={"OPENCODE_API_KEY": "b", "MISTRAL_API_KEY": "c"})
    assert "error" in report["mistral"] and "windows" in report["opencode-go"]
    assert "minimax" not in report  # no key, not queried


def _w(*used):
    return {"windows": [{"window": f"w{i}", "used_percent": u, "resets_at": None} for i, u in enumerate(used)]}


def test_fallback_available_until_every_fallback_is_used_up():
    """quota_router_cutover keeps the swarm running on fallbacks past the
    MiniMax limit, and freezes it only when they are spent too (2026-11-12)."""
    from swarm.provider_usage import fallback_available
    assert fallback_available({"opencode-go": _w(0, 3), "mistral": _w(100)})
    assert fallback_available({"opencode-go": _w(100, 3), "mistral": _w(40)})
    assert not fallback_available({"opencode-go": _w(10, 100), "mistral": _w(100)})
    assert not fallback_available({"minimax": _w(95)})  # no fallback keys configured
    assert fallback_available({"opencode-go": {"error": "timeout"}, "mistral": _w(100)})
