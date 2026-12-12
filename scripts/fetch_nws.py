"""NWS Alerts (bulk) and per-county forecast threshold checks."""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime
from typing import Iterable

import aiohttp

NWS_ALERTS_URL = "https://api.weather.gov/alerts/active"
NWS_POINTS_URL = "https://api.weather.gov/points/{lat},{lon}"
# Human-readable NWS forecast page (with active hazards) for a point; the link
# for synthetic forecast-threshold alerts, which have no NWS alert of their own.
NWS_FORECAST_PAGE_URL = "https://forecast.weather.gov/MapClick.php?lat={lat:.4f}&lon={lon:.4f}"

USER_AGENT = os.environ.get(
    "USER_AGENT",
    "DailyReview/1.0 (https://github.com/nationalriskreview/DailyReview)",
)

WATCH_EVENTS = {
    "Hurricane Watch", "Tropical Storm Watch", "Winter Storm Watch",
    "Hurricane Local Statement",
}
EXTRA_KEYWORDS = ("Hurricane", "Tropical")

PRECIP_THRESHOLD_INCHES = 1.0
SNOW_THRESHOLD_INCHES = 6.0
HEAT_THRESHOLD_F = 105.0
COLD_THRESHOLD_F = 0.0
MM_TO_IN = 0.0393701
KMH_TO_MPH = 0.621371
C_TO_F = lambda c: (c * 9/5) + 32

# Gridpoint fetches retry transient failures (429/5xx/network/timeouts). The
# run-wide retry budget bounds the worst case: at 30s per timed-out request and
# 20 concurrent workers, 1,000 retries add at most ~30 minutes to the job.
NWS_MAX_ATTEMPTS = int(os.environ.get("NWS_MAX_ATTEMPTS", "3"))
NWS_RETRY_BACKOFF_SEC = float(os.environ.get("NWS_RETRY_BACKOFF_SEC", "2"))
NWS_RETRY_BUDGET = int(os.environ.get("NWS_RETRY_BUDGET", "1000"))
# Counties still without data after the first pass are fetched again, at lower
# concurrency after a pause. On 2026-11-10 and 11-28 about 2,000 counties
# failed with no retries used, i.e. with responses the retry loop treats as
# final; a second, gentler pass recovers that whatever the cause.
NWS_SECOND_PASS_DELAY_SEC = float(os.environ.get("NWS_SECOND_PASS_DELAY_SEC", "60"))
NWS_SECOND_PASS_CONCURRENCY = int(os.environ.get("NWS_SECOND_PASS_CONCURRENCY", "5"))

log = logging.getLogger(__name__)


def is_relevant_event(event: str) -> bool:
    if not event:
        return False
    if "Warning" in event:
        return True
    if event in WATCH_EVENTS:
        return True
    return any(k in event for k in EXTRA_KEYWORDS)


async def fetch_active_alerts(session: aiohttp.ClientSession) -> list[dict]:
    headers = {"User-Agent": USER_AGENT, "Accept": "application/geo+json"}
    async with session.get(NWS_ALERTS_URL, headers=headers,
                           timeout=aiohttp.ClientTimeout(total=60)) as r:
        r.raise_for_status()
        payload = await r.json()
    features = payload.get("features", [])
    log.info("NWS active alerts fetched: %d", len(features))
    return features


_SEVERITY_RANK = {"Extreme": 4, "Severe": 3, "Moderate": 2, "Minor": 1, "Unknown": 0, "": 0}
_URGENCY_RANK = {"Immediate": 4, "Expected": 3, "Future": 2, "Past": 1, "Unknown": 0, "": 0}


def _iso_dt(s: str):
    try:
        return datetime.fromisoformat(s)
    except (ValueError, TypeError):
        return None


def _combine_county_alerts(alerts: list[dict]) -> list[dict]:
    """Collapse alerts of the same event type into one entry per county.

    A county spans multiple NWS zones and can border several forecast offices,
    each issuing its own alert-ID with identical content — so a single hazard
    shows up many times. We group by `event`, keep the highest severity/urgency,
    and widen the window to [earliest effective, latest expires]. `count`
    records how many source alerts were merged. `url` is the alert the
    headline was taken from; `urls` lists every merged source alert. `areaDesc`
    is intentionally dropped: the alert is already filed under a specific
    county.
    """
    groups: dict[str, dict] = {}
    order: list[str] = []
    for a in alerts:
        event = a.get("event", "")
        g = groups.get(event)
        if g is None:
            groups[event] = {
                "event": event,
                "headline": a.get("headline", ""),
                "severity": a.get("severity", ""),
                "urgency": a.get("urgency", ""),
                "effective": a.get("effective", ""),
                "expires": a.get("expires", ""),
                "source": a.get("source", "nws_alert"),
                "url": a.get("url", ""),
                "urls": [a["url"]] if a.get("url") else [],
                "count": 1,
            }
            order.append(event)
            continue
        g["count"] += 1
        if a.get("url") and a["url"] not in g["urls"]:
            g["urls"].append(a["url"])
            if not g["url"]:
                g["url"] = a["url"]
        if _SEVERITY_RANK.get(a.get("severity", ""), 0) > _SEVERITY_RANK.get(g["severity"], 0):
            g["severity"] = a.get("severity", "")
        if _URGENCY_RANK.get(a.get("urgency", ""), 0) > _URGENCY_RANK.get(g["urgency"], 0):
            g["urgency"] = a.get("urgency", "")
        a_eff, g_eff = _iso_dt(a.get("effective", "")), _iso_dt(g["effective"])
        if a_eff and (g_eff is None or a_eff < g_eff):
            g["effective"] = a.get("effective", "")
        a_exp, g_exp = _iso_dt(a.get("expires", "")), _iso_dt(g["expires"])
        if a_exp and (g_exp is None or a_exp > g_exp):
            g["expires"] = a.get("expires", "")
    return [groups[e] for e in order]


def bucket_alerts_by_county(features: list[dict]) -> dict[str, list[dict]]:
    """FIPS → list of relevant alerts, deduped by alert-ID then combined by
    event type. SAME codes are 6-digit (leading 0 + FIPS)."""
    by_county: dict[str, list[dict]] = {}
    seen: dict[str, set[str]] = {}
    for feat in features:
        props = feat.get("properties", {})
        event = props.get("event", "")
        if not is_relevant_event(event):
            continue
        alert_id = props.get("id") or feat.get("id", "")
        same = props.get("geocode", {}).get("SAME", []) or []
        for code in same:
            if len(code) < 5:
                continue
            fips = code[-5:]
            by_county.setdefault(fips, [])
            seen.setdefault(fips, set())
            if alert_id in seen[fips]:
                continue
            seen[fips].add(alert_id)
            by_county[fips].append({
                "event": event,
                "headline": props.get("headline", ""),
                "severity": props.get("severity", ""),
                "urgency": props.get("urgency", ""),
                "effective": props.get("effective", ""),
                "expires": props.get("expires", ""),
                "source": "nws_alert",
                # Canonical API URL of this specific alert (CAP detail as JSON).
                "url": props.get("@id") or feat.get("id", ""),
            })
    return {fips: _combine_county_alerts(alerts) for fips, alerts in by_county.items()}


class _RetryBudget:
    """Run-wide cap on retries, shared by every forecast request.

    api.weather.gov has transient bad patches (5xx, resets, 30s timeouts) that
    once dropped ~20% of counties in a single run. Retrying recovers those, but
    during a full NWS outage unbounded retries of 30s timeouts would push the
    job past its Actions timeout, so the total number of retries is capped.
    """

    def __init__(self, retries: int):
        self.remaining = retries
        self.used = 0
        # Final outcome of every request that gave no data, by kind
        # (http_404, http_503, timeout, ...), reported in run health.
        self.errors: dict[str, int] = {}

    def note_error(self, kind: str) -> None:
        self.errors[kind] = self.errors.get(kind, 0) + 1

    def take(self) -> bool:
        if self.remaining <= 0:
            return False
        self.remaining -= 1
        self.used += 1
        return True


async def _fetch_json(
    session: aiohttp.ClientSession, url: str,
    budget: _RetryBudget | None = None,
) -> dict | None:
    """GET JSON; retry 429/5xx/network errors/timeouts while budget allows.

    Other non-200s (e.g. 404 for a point outside NWS grid coverage) are a real
    answer, not a transient failure, and return None without retrying.
    """
    headers = {"User-Agent": USER_AGENT, "Accept": "application/geo+json"}
    last = "unknown"
    for attempt in range(NWS_MAX_ATTEMPTS):
        if attempt:
            if not (budget and budget.take()):
                break
            await asyncio.sleep(NWS_RETRY_BACKOFF_SEC * attempt)
        try:
            async with session.get(url, headers=headers,
                                   timeout=aiohttp.ClientTimeout(total=30)) as r:
                # 403 included: api.weather.gov's CDN answers throttled
                # clients with 403 rather than 429.
                if r.status in (403, 429) or r.status >= 500:
                    last = f"http_{r.status}"
                    continue
                if r.status != 200:
                    if budget:
                        budget.note_error(f"http_{r.status}")
                    return None
                return await r.json(content_type=None)
        except asyncio.TimeoutError:
            last = "timeout"
        except aiohttp.ClientError as e:
            last = type(e).__name__
        except ValueError:
            # A 200 with a truncated/garbled JSON body.
            last = "bad_json"
    if budget:
        budget.note_error(last)
    return None


def _forecast_page_url(pt: dict) -> str:
    return NWS_FORECAST_PAGE_URL.format(lat=pt["lat"], lon=pt["lon"])


async def fetch_county_forecast(
    session: aiohttp.ClientSession, county: dict,
    budget: _RetryBudget | None = None,
) -> dict:
    """Return {"forecast": {...} | None, "alerts": [...]} for a county.

    `forecast` is the raw 24h NWS gridpoint summary (peak precip/snow, high/low
    apparent temperature) — surfaced for every county as ambient conditions.
    `alerts` are the synthetic threshold breaches (>1" rain, >6" snow, >105°F,
    <0°F), surfaced only when a threshold is crossed.
    """
    grid_points = county.get("grid") or [{"lat": county["lat"], "lon": county["lon"]}]

    max_precip_in = 0.0
    max_snow_in = 0.0
    # Grid point that produced each extreme, so a threshold alert links to the
    # NWS forecast page for where it was actually forecast (large counties
    # sample several points). Defaults to the first point / county centroid.
    precip_pt = snow_pt = heat_pt = cold_pt = grid_points[0]
    max_ice_in = 0.0
    highest_temp_f = None
    lowest_temp_f = None
    highest_actual_f = None
    lowest_actual_f = None
    max_precip_prob = None
    max_thunder_prob = None
    max_lightning = None
    max_wind_mph = None
    max_gust_mph = None
    weather_phrases: list[str] = []
    have_grid = False

    def _peak(cur, val):
        if val is None:
            return cur
        return val if cur is None or val > cur else cur

    for pt in grid_points:
        point = await _fetch_json(
            session, NWS_POINTS_URL.format(lat=pt["lat"], lon=pt["lon"]), budget
        )
        if not point:
            continue
        grid_url = point.get("properties", {}).get("forecastGridData")
        if not grid_url:
            continue
        grid = await _fetch_json(session, grid_url, budget)
        if not grid:
            continue

        have_grid = True
        grid_props = grid.get("properties", {})
        precip_mm = _sum_first_24h(grid_props.get("quantitativePrecipitation"))
        snow_mm = _sum_first_24h(grid_props.get("snowfallAmount"))
        ice_mm = _sum_first_24h(grid_props.get("iceAccumulation"))
        max_app_temp_c = _max_first_24h(grid_props.get("apparentTemperature"))
        min_app_temp_c = _min_first_24h(grid_props.get("apparentTemperature"))
        max_temp_c = _max_first_24h(grid_props.get("temperature"))
        min_temp_c = _min_first_24h(grid_props.get("temperature"))
        wind_kmh = _max_first_24h(grid_props.get("windSpeed"))
        gust_kmh = _max_first_24h(grid_props.get("windGust"))

        precip_in = precip_mm * MM_TO_IN
        snow_in = snow_mm * MM_TO_IN
        ice_in = ice_mm * MM_TO_IN
        max_app_temp_f = C_TO_F(max_app_temp_c) if max_app_temp_c is not None else None
        min_app_temp_f = C_TO_F(min_app_temp_c) if min_app_temp_c is not None else None

        if precip_in > max_precip_in:
            max_precip_in = precip_in
            precip_pt = pt
        if snow_in > max_snow_in:
            max_snow_in = snow_in
            snow_pt = pt
        if ice_in > max_ice_in:
            max_ice_in = ice_in
        if max_app_temp_f is not None:
            if highest_temp_f is None or max_app_temp_f > highest_temp_f:
                highest_temp_f = max_app_temp_f
                heat_pt = pt
        if min_app_temp_f is not None:
            if lowest_temp_f is None or min_app_temp_f < lowest_temp_f:
                lowest_temp_f = min_app_temp_f
                cold_pt = pt
        if max_temp_c is not None:
            f = C_TO_F(max_temp_c)
            if highest_actual_f is None or f > highest_actual_f:
                highest_actual_f = f
        if min_temp_c is not None:
            f = C_TO_F(min_temp_c)
            if lowest_actual_f is None or f < lowest_actual_f:
                lowest_actual_f = f
        max_precip_prob = _peak(max_precip_prob, _max_first_24h(grid_props.get("probabilityOfPrecipitation")))
        max_thunder_prob = _peak(max_thunder_prob, _max_first_24h(grid_props.get("probabilityOfThunder")))
        max_lightning = _peak(max_lightning, _max_first_24h(grid_props.get("lightningActivityLevel")))
        max_wind_mph = _peak(max_wind_mph, wind_kmh * KMH_TO_MPH if wind_kmh is not None else None)
        max_gust_mph = _peak(max_gust_mph, gust_kmh * KMH_TO_MPH if gust_kmh is not None else None)
        for phrase in _weather_first_24h(grid_props.get("weather")):
            if phrase not in weather_phrases:
                weather_phrases.append(phrase)

    forecast = None
    if have_grid:
        forecast = {
            "precip_in_24h": round(max_precip_in, 2),
            "precip_probability_pct": round(max_precip_prob) if max_precip_prob is not None else None,
            "snow_in_24h": round(max_snow_in, 2),
            "ice_in_24h": round(max_ice_in, 2),
            "high_temp_f": round(highest_actual_f, 1) if highest_actual_f is not None else None,
            "low_temp_f": round(lowest_actual_f, 1) if lowest_actual_f is not None else None,
            "high_apparent_temp_f": round(highest_temp_f, 1) if highest_temp_f is not None else None,
            "low_apparent_temp_f": round(lowest_temp_f, 1) if lowest_temp_f is not None else None,
            "max_wind_mph": round(max_wind_mph, 1) if max_wind_mph is not None else None,
            "max_wind_gust_mph": round(max_gust_mph, 1) if max_gust_mph is not None else None,
            "thunder_probability_pct": round(max_thunder_prob) if max_thunder_prob is not None else None,
            "lightning_activity_level": round(max_lightning) if max_lightning is not None else None,
            "weather": weather_phrases,
            "window": "next 24h",
            "source": "nws_gridpoint",
        }

    alerts = []
    if max_precip_in > PRECIP_THRESHOLD_INCHES:
        alerts.append({
            "event": "Heavy Precipitation Forecast",
            "headline": f"~{max_precip_in:.1f}\" rain expected in next 24h",
            "severity": "Moderate",
            "source": "nws_forecast",
            "url": _forecast_page_url(precip_pt),
        })
    if max_snow_in > SNOW_THRESHOLD_INCHES:
        alerts.append({
            "event": "Heavy Snow Forecast",
            "headline": f"~{max_snow_in:.1f}\" snow expected in next 24h",
            "severity": "Moderate",
            "source": "nws_forecast",
            "url": _forecast_page_url(snow_pt),
        })
    if highest_temp_f is not None and highest_temp_f > HEAT_THRESHOLD_F:
        alerts.append({
            "event": "Extreme Heat Forecast",
            "headline": f"Apparent temperature expected to reach {highest_temp_f:.1f}°F in next 24h",
            "severity": "Severe",
            "source": "nws_forecast",
            "url": _forecast_page_url(heat_pt),
        })
    if lowest_temp_f is not None and lowest_temp_f < COLD_THRESHOLD_F:
        alerts.append({
            "event": "Extreme Cold Forecast",
            "headline": f"Apparent temperature expected to drop to {lowest_temp_f:.1f}°F in next 24h",
            "severity": "Severe",
            "source": "nws_forecast",
            "url": _forecast_page_url(cold_pt),
        })
    return {"forecast": forecast, "alerts": alerts}


def _sum_first_24h(field: dict | None) -> float:
    """Sum values over the next 24h from an NWS gridpoint time-series field.

    Each entry has validTime like '2026-05-13T09:00:00+00:00/PT6H'. We sum all
    entries whose start is within 24h of the first entry.
    """
    if not field:
        return 0.0
    values = field.get("values", []) or []
    if not values:
        return 0.0
    total = 0.0
    hours_covered = 0.0
    for v in values:
        if hours_covered >= 24:
            break
        valid = v.get("validTime", "")
        if "/PT" not in valid:
            continue
        try:
            duration_str = valid.split("/PT")[1]
            if duration_str.endswith("H"):
                hours = float(duration_str[:-1])
            elif "H" in duration_str:
                hours = float(duration_str.split("H")[0])
            else:
                continue
        except (ValueError, IndexError):
            continue
        value = v.get("value")
        if value is None:
            continue
        portion = min(hours, 24 - hours_covered) / hours
        total += float(value) * portion
        hours_covered += hours
    return total

def _max_first_24h(field: dict | None) -> float | None:
    if not field:
        return None
    values = field.get("values", []) or []
    if not values:
        return None
    max_val = None
    hours_covered = 0.0
    for v in values:
        if hours_covered >= 24:
            break
        valid = v.get("validTime", "")
        if "/PT" not in valid:
            continue
        try:
            duration_str = valid.split("/PT")[1]
            if duration_str.endswith("H"):
                hours = float(duration_str[:-1])
            elif "H" in duration_str:
                hours = float(duration_str.split("H")[0])
            else:
                continue
        except (ValueError, IndexError):
            continue
        value = v.get("value")
        if value is not None:
            val_f = float(value)
            if max_val is None or val_f > max_val:
                max_val = val_f
        hours_covered += hours
    return max_val

def _min_first_24h(field: dict | None) -> float | None:
    if not field:
        return None
    values = field.get("values", []) or []
    if not values:
        return None
    min_val = None
    hours_covered = 0.0
    for v in values:
        if hours_covered >= 24:
            break
        valid = v.get("validTime", "")
        if "/PT" not in valid:
            continue
        try:
            duration_str = valid.split("/PT")[1]
            if duration_str.endswith("H"):
                hours = float(duration_str[:-1])
            elif "H" in duration_str:
                hours = float(duration_str.split("H")[0])
            else:
                continue
        except (ValueError, IndexError):
            continue
        value = v.get("value")
        if value is not None:
            val_f = float(value)
            if min_val is None or val_f < min_val:
                min_val = val_f
        hours_covered += hours
    return min_val


def _weather_first_24h(field: dict | None) -> list[str]:
    """Distinct human-readable weather phrases (e.g. 'light rain', 'patchy fog')
    over the next 24h. The gridpoint `weather` field's value is a list of
    {coverage, weather, intensity} dicts per period; we compose 'intensity
    weather' and dedupe, preserving order."""
    if not field:
        return []
    values = field.get("values", []) or []
    phrases: list[str] = []
    hours_covered = 0.0
    for v in values:
        if hours_covered >= 24:
            break
        valid = v.get("validTime", "")
        hours = 0.0
        if "/PT" in valid:
            try:
                duration_str = valid.split("/PT")[1]
                if duration_str.endswith("H"):
                    hours = float(duration_str[:-1])
                elif "H" in duration_str:
                    hours = float(duration_str.split("H")[0])
            except (ValueError, IndexError):
                hours = 0.0
        entries = v.get("value")
        if isinstance(entries, list):
            for w in entries:
                wx = (w.get("weather") or "").strip().replace("_", " ")
                if not wx:
                    continue
                intensity = (w.get("intensity") or "").strip()
                phrase = f"{intensity} {wx}".strip()
                if phrase not in phrases:
                    phrases.append(phrase)
        hours_covered += hours or 1.0
    return phrases[:5]


async def fetch_forecasts_for_counties(
    counties: Iterable[dict],
    concurrency: int = 20,
    stats: dict | None = None,
) -> dict[str, dict]:
    """FIPS → {"forecast": {...} | None, "alerts": [...]}.

    Included for every county that returned gridpoint data OR crossed a
    threshold; counties with no NWS grid coverage (or whose fetches still
    failed after retries) are simply absent. If `stats` is given, it is filled
    with `retries_used` and `retry_budget_exhausted`.
    """
    counties = list(counties)
    budget = _RetryBudget(NWS_RETRY_BUDGET)
    results: dict[str, dict] = {}

    async def run_pass(batch: list[dict], limit: int) -> None:
        sem = asyncio.Semaphore(limit)
        async with aiohttp.ClientSession() as session:
            async def worker(county):
                async with sem:
                    res = await fetch_county_forecast(session, county, budget)
                    if res["forecast"] is not None or res["alerts"]:
                        results[county["fips"]] = res

            await asyncio.gather(*(worker(c) for c in batch))

    await run_pass(counties, concurrency)
    first_pass_errors = dict(budget.errors)
    missing = [c for c in counties
               if (results.get(c["fips"]) or {}).get("forecast") is None]
    recovered = 0
    if missing:
        log.warning("Forecast: %d/%d counties without data after first pass "
                    "(errors: %s); second pass in %.0fs at concurrency %d",
                    len(missing), len(counties), first_pass_errors,
                    NWS_SECOND_PASS_DELAY_SEC, NWS_SECOND_PASS_CONCURRENCY)
        await asyncio.sleep(NWS_SECOND_PASS_DELAY_SEC)
        await run_pass(missing, NWS_SECOND_PASS_CONCURRENCY)
        recovered = sum(1 for c in missing
                        if (results.get(c["fips"]) or {}).get("forecast") is not None)
        log.info("Forecast: second pass recovered %d/%d counties",
                 recovered, len(missing))
    if budget.used:
        log.info("Forecast: %d transient-failure retries (budget %d)",
                 budget.used, NWS_RETRY_BUDGET)
    if stats is not None:
        stats["retries_used"] = budget.used
        stats["retry_budget_exhausted"] = budget.remaining <= 0
        stats["first_pass_errors"] = first_pass_errors
        stats["second_pass_counties"] = len(missing)
        stats["second_pass_recovered"] = recovered
    return results
