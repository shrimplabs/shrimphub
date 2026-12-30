"""Regression tests for provider_usage's accounting edges.

Offline: every provider response here is a local fake, so no network, no
requests and no real credentials are involved.
"""
from swarm import provider_usage

MINIMAX_URL = "https://www.minimax.io/v1/api/openplatform/coding_plan/remains"


class _Resp:
    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


def _get_returning(payload):
    def get(url, headers):
        assert url == MINIMAX_URL
        assert headers["Authorization"].endswith("test-key")
        return _Resp(payload)
    return get


def _report(payload):
    return provider_usage.collect(get=_get_returning(payload), env={"MINIMAX_API_KEY": "test-key"})


def _used(report):
    return {w["window"]: w["used_percent"] for w in report["minimax"]["windows"]}


def test_legacy_counts_only_row_still_reports_the_five_hour_window():
    """A coding-plan row may carry only the interval counts, no
    current_interval_remaining_percent. orchestrator.check_quota_limit reads
    that legacy shape; provider_usage raised KeyError on it, so the whole
    provider came back as an error and /api/provider-usage lost MiniMax."""
    payload = {"model_remains": [{
        "model_name": "general",
        "current_interval_total_count": 4500,
        "current_interval_usage_count": 495,  # remaining, not used
        "end_time": 1794477600000,
    }]}
    report = _report(payload)
    assert "error" not in report["minimax"]
    assert _used(report) == {"5h": 89.0}  # 495 of 4500 left -> 89% used
    assert report["minimax"]["windows"][0]["resets_at"].startswith("2026-")


def test_remaining_percent_field_wins_over_the_counts():
    """New format: the percent field is authoritative even when the counts
    disagree, and the weekly window still comes from its own percent."""
    payload = {"model_remains": [{
        "model_name": "general",
        "current_interval_remaining_percent": 88,
        "current_interval_total_count": 4500,
        "current_interval_usage_count": 4500,  # would read as 100% remaining
        "current_weekly_remaining_percent": 100,
        "end_time": 1794477600000,
        "weekly_end_time": 1794787200000,
    }]}
    assert _used(_report(payload)) == {"5h": 12.0, "weekly": 0.0}


def test_row_with_no_usage_reports_an_error_instead_of_raising():
    payload = {"model_remains": [{"model_name": "general", "end_time": 1794477600000}]}
    report = _report(payload)
    assert "windows" not in report["minimax"]
    assert "error" in report["minimax"]


def test_zero_total_count_is_not_read_as_a_percentage():
    """total_count 0 with no percent field means unreadable, not 0% used --
    reading usage_count as a raw percent would show a bogus 0% bar."""
    payload = {"model_remains": [{
        "model_name": "general",
        "current_interval_total_count": 0,
        "current_interval_usage_count": 495,
    }]}
    assert "error" in _report(payload)["minimax"]


def test_incomplete_counts_are_unknown_but_zero_remaining_is_exhausted():
    row = {"model_name": "general", "current_interval_total_count": 20}
    payload = {"model_remains": [row]}
    assert "error" in _report(payload)["minimax"]
    row["current_interval_usage_count"] = 0
    assert _used(_report(payload)) == {"5h": 100.0}
