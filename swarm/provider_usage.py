"""Subscription usage for every LLM provider, normalized to percent USED.

Each provider reports differently -- MiniMax's coding-plan row gives percent
REMAINING (and its usage_count field is remaining too), OpenCode Go and
Mistral give percent used -- so everything here is converted to
``used_percent`` with a reset time. /api/provider-usage serves it.

OpenCode Go (/zen/go/v1/usage) and Mistral (/v1/billing/budget, the route
Mistral's Vibe CLI uses) are undocumented endpoints; a failure is reported per
provider instead of raising.
"""
from __future__ import annotations

import os
import time
from datetime import datetime, timezone

_CACHE_SECONDS = 60
_cache: dict = {"at": 0.0, "value": None}
USER_AGENT = "shrimphub-swarm/1.0"


def _window(name: str, used: float, resets_at) -> dict:
    return {"window": name, "used_percent": round(float(used), 1), "resets_at": resets_at}


def _ms_to_iso(ms) -> str | None:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).isoformat()
    except (TypeError, ValueError):
        return None


def _interval_remaining_percent(row: dict):
    """Percent REMAINING for the 5h interval, or None when the row carries no
    usage at all. The new response has current_interval_remaining_percent; the
    legacy one has only the counts, where current_interval_usage_count counts
    what is left -- the same reading orchestrator.check_quota_limit uses."""
    pct = row.get("current_interval_remaining_percent")
    if pct is not None:
        return pct
    total = row.get("current_interval_total_count") or 0
    remaining = row.get("current_interval_usage_count")
    if total > 0 and remaining is not None and 0 <= remaining <= total:
        return 100.0 * remaining / total
    return None


def minimax(get, key: str) -> dict:
    data = get("https://www.minimax.io/v1/api/openplatform/coding_plan/remains",
               headers={"Authorization": f"Bearer {key}"}).json()
    row = next((m for m in data.get("model_remains", []) if m.get("model_name") == "general"), None)
    if row is None:
        return {"error": "no 'general' row in the coding-plan response"}
    remaining = _interval_remaining_percent(row)
    if remaining is None:
        return {"error": "coding-plan row has no interval percent or counts"}
    windows = [_window("5h", 100 - remaining, _ms_to_iso(row.get("end_time")))]
    if row.get("current_weekly_remaining_percent") is not None:
        windows.append(_window("weekly", 100 - row["current_weekly_remaining_percent"],
                               _ms_to_iso(row.get("weekly_end_time"))))
    return {"windows": windows}


def opencode_go(get, key: str) -> dict:
    data = get("https://opencode.ai/zen/go/v1/usage",
               headers={"Authorization": f"Bearer {key}", "User-Agent": USER_AGENT,
                        "x-opencode-session": "swarm-usage"}).json()
    usage = data.get("usage", data)
    names = {"rolling": "5h", "weekly": "weekly", "monthly": "monthly"}
    return {"windows": [_window(names[k], usage[k]["percent"], usage[k].get("resetsAt"))
                        for k in ("rolling", "weekly", "monthly") if isinstance(usage.get(k), dict)]}


def mistral(get, key: str) -> dict:
    data = get("https://api.mistral.ai/v1/billing/budget",
               headers={"Authorization": f"Bearer {key}", "User-Agent": USER_AGENT}).json()
    windows = []
    # vibe_budget: keys issued through a Mistral subscription sign-in draw on it.
    for field, name in (("vibe_budget", "vibe_monthly"), ("api_budget", "api_monthly")):
        b = data.get(field)
        if isinstance(b, dict):
            w = _window(name, b["usage_percentage"], b.get("reset_at"))
            w.update(budget=b.get("initial_budget"), currency=b.get("currency"), payg=b.get("payg_enabled"))
            windows.append(w)
    return {"windows": windows}


PROVIDERS = {
    "minimax": ("MINIMAX_API_KEY", minimax),
    "opencode-go": ("OPENCODE_API_KEY", opencode_go),
    "mistral": ("MISTRAL_API_KEY", mistral),
}


def collect(get=None, env=None) -> dict:
    """{provider: {"windows": [...]} | {"error": "..."}} for providers with a key."""
    if get is None:
        import certifi
        import requests

        def get(url, headers):
            resp = requests.get(url, headers=headers, timeout=10, verify=certifi.where())
            resp.raise_for_status()
            return resp
    env = os.environ if env is None else env
    out = {}
    for name, (key_env, fetch) in PROVIDERS.items():
        key = env.get(key_env)
        if not key:
            continue
        try:
            out[name] = fetch(get, key)
        except Exception as e:  # one provider's outage must not hide the others
            out[name] = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
    return out


FALLBACKS = ("opencode-go", "mistral")


def fallback_available(providers: dict, names=FALLBACKS) -> bool:
    """True while any fallback provider has room in every window. A provider
    whose usage cannot be read counts as available -- an unreadable usage
    endpoint must not freeze the swarm; the router still sees real 429s."""
    for name in names:
        got = providers.get(name)
        if got is None:
            continue  # no key: not a fallback here
        if "error" in got or all(w["used_percent"] < 100 for w in got.get("windows", [])):
            return True
    return False


def cached_collect() -> dict:
    now = time.time()
    if _cache["value"] is None or now - _cache["at"] >= _CACHE_SECONDS:
        _cache.update(at=now, value={"checked_at": datetime.now(timezone.utc).isoformat(),
                                     "providers": collect()})
    return _cache["value"]
