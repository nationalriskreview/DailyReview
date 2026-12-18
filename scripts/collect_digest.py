#!/usr/bin/env python3
"""Daily collection orchestrator — fetches all sources, writes data/*.json.

Each fetch is wrapped to populate a `data_sources` health dict that flows
into the output, so consumers can see at a glance which collectors worked
on the current run.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import aiohttp

sys.path.insert(0, str(Path(__file__).resolve().parent))

from geography import load_counties, load_boroughs, index_by_fips
from fetch_nws import (
    fetch_active_alerts, bucket_alerts_by_county, fetch_forecasts_for_counties,
)
from fetch_airquality import fetch_air_quality_for_counties
from fetch_gdelt import (
    collect_gdelt_by_county, GDELT_CATEGORIES, apply_threat_precedence,
    restrict_to_since, is_state_key,
)
import event_log
from fetch_wildfires import fetch_wildfires_by_county
from fetch_transit import fetch_transit_by_county
from fetch_fema import fetch_fema_by_county
from fetch_disease import (
    fetch_national, fetch_county_disease, cdc_han_enabled, NWSS_MAX_LAG_DAYS,
)
from fetch_nndss import fetch_notifiable_disease_alerts
from fetch_amtrak import fetch_amtrak_advisories
from fetch_faa import fetch_faa_advisories
from fetch_service_status import fetch_service_outages, fetch_coded_service_outages
from llm_filter import filter_gdelt_results, unverified_annotation
from build_outputs import write_all


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("collect_digest")


def _truncate_error(e: Exception, n: int = 200) -> str:
    return f"{type(e).__name__}: {e}"[:n]


def _collect_gdelt_section(counties: list[dict], skip_gdelt: bool,
                           data_sources: dict) -> dict:
    """GDELT news categories for the live feed, plus the incident log.

    The window comes from data/events/coverage.json (event_log.next_window):
    it covers the last 24h and, if the previous run was longer ago, the hours
    since then (up to 72h), so the incident log has no gaps between runs.
    Every confirmed (or, on LLM failure, unverified) article in the window is
    merged into data/events/; the live feed keeps the last 24h only.
    Fills data_sources gdelt / llm_filter_gemini / event_log; returns the
    live FIPS -> {category: [articles]} map.
    """
    if skip_gdelt:
        log.info("GDELT: skipped (--skip-gdelt)")
        data_sources["gdelt"] = {"status": "skipped", "reason": "--skip-gdelt flag"}
        data_sources["llm_filter_gemini"] = {"status": "skipped", "reason": "gdelt skipped"}
        data_sources["event_log"] = {"status": "skipped", "reason": "gdelt skipped"}
        return {}

    coverage = event_log.load_coverage()
    now = datetime.now(timezone.utc)
    start, end, win = event_log.next_window(now, coverage)
    if win["gap_start"]:
        log.warning("GDELT: previous window ended %s; hours before %s are not "
                    "collected (beyond the %s lookback)", win["gap_start"],
                    win["gap_end"], event_log.MAX_LOOKBACK)
    log.info("GDELT: querying BigQuery (one GKG scan) for %s .. %s",
             start.isoformat(timespec="minutes"), end.isoformat(timespec="minutes"))

    gdelt_by_fips: dict = {}
    gdelt_stats: dict = {}
    try:
        gdelt_by_fips, gdelt_stats = collect_gdelt_by_county(start, end)
        log.info("GDELT: %d counties (+%d state-level keys) had matches",
                 _county_count(gdelt_by_fips), len(gdelt_by_fips) - _county_count(gdelt_by_fips))
        data_sources["gdelt"] = {
            "status": "ok",
            "counties_with_matches": _county_count(gdelt_by_fips),
            "items_pre_llm": _category_totals(gdelt_by_fips),
            **gdelt_stats,
            "gap_before_window": ({"start": win["gap_start"], "end": win["gap_end"]}
                                  if win["gap_start"] else None),
        }
        if gdelt_stats.get("row_limit_hit"):
            data_sources["gdelt"]["status"] = "partial"
            data_sources["gdelt"]["error"] = "row limit hit; some candidates dropped"
    except Exception as e:
        log.error("GDELT BigQuery failed (continuing with empty): %s", e)
        gdelt_by_fips = {}
        data_sources["gdelt"] = {
            "status": "failed", "error": _truncate_error(e),
            "window_start": start.isoformat(), "window_end": end.isoformat(),
        }

    llm_stats: dict = {}
    if gdelt_by_fips:
        try:
            gdelt_by_fips, llm_stats = filter_gdelt_results(
                gdelt_by_fips, index_by_fips(counties))
            removed = apply_threat_precedence(gdelt_by_fips)
            gdelt_by_fips = {f: b for f, b in gdelt_by_fips.items() if any(b.values())}
            log.info("GDELT (post-LLM): %d counties remain; %d county items "
                     "dropped by threat-category precedence",
                     len(gdelt_by_fips), removed)
            # Unverified articles (call cap, Gemini errors) were passed
            # through unfiltered: partial, or failed if none was verified.
            unverified = llm_stats.get("unverified_articles", 0)
            if llm_stats.get("skipped_reason"):
                llm_status = "skipped"
            elif unverified and not llm_stats.get("verified_articles"):
                llm_status = "failed"
            elif unverified:
                llm_status = "partial"
            else:
                llm_status = "ok"
            data_sources["llm_filter_gemini"] = {
                "status": llm_status,
                "counties_with_matches": _county_count(gdelt_by_fips),
                "items_post_llm": _category_totals(gdelt_by_fips),
                "precedence_removed": removed,
                **llm_stats,
            }
        except Exception as e:
            log.error("LLM filter failed (continuing with unfiltered): %s", e)
            gdelt_by_fips = {
                f: {c: [{**a, **unverified_annotation(c)} for a in items]
                    for c, items in b.items()}
                for f, b in gdelt_by_fips.items()}
            data_sources["llm_filter_gemini"] = {
                "status": "failed", "error": _truncate_error(e),
            }
    else:
        data_sources["llm_filter_gemini"] = {
            "status": "skipped", "reason": "no gdelt rows to filter",
        }

    # Incident log + coverage. A failed GDELT fetch is still recorded (so the
    # gap is visible) but doesn't advance the high-water mark.
    generated_at = now.isoformat(timespec="seconds")
    try:
        rows = event_log.incidents_from_gdelt(gdelt_by_fips, generated_at, "daily")
        merge_stats = event_log.merge_into_log(rows)
        event_log.record_run(coverage, {
            "mode": "daily",
            "generated_at": generated_at,
            "collection_date": event_log.pacific_date(now),
            "window_start": start.isoformat(),
            "window_end": end.isoformat(),
            "categories": list(GDELT_CATEGORIES),
            "gdelt_status": data_sources["gdelt"]["status"],
            "llm_status": data_sources["llm_filter_gemini"]["status"],
            "llm_model": llm_stats.get("model"),
            "rows": gdelt_stats.get("rows"),
            "bytes_processed": gdelt_stats.get("bytes_processed"),
            "incidents_in": len(rows),
            "unverified_articles": llm_stats.get("unverified_articles", 0),
            "new_events": merge_stats["new_by_category"],
            "merged_url": merge_stats["merged_url"],
            "merged_similar": merge_stats["merged_similar"],
            "gap_before": ({"start": win["gap_start"], "end": win["gap_end"]}
                           if win["gap_start"] else None),
        })
        event_log.save_coverage(coverage)
        data_sources["event_log"] = {
            "status": "ok",
            "incidents_in": len(rows),
            "new": merge_stats["new"],
            "new_by_category": merge_stats["new_by_category"],
            "merged_url": merge_stats["merged_url"],
            "merged_similar": merge_stats["merged_similar"],
            "months_written": merge_stats.get("months_written", []),
        }
        log.info("Event log: %d incidents in, %d new %s, %d merged by url, %d similar",
                 len(rows), merge_stats["new"], merge_stats["new_by_category"],
                 merge_stats["merged_url"], merge_stats["merged_similar"])
    except Exception as e:
        log.error("Event log update failed: %s", e)
        data_sources["event_log"] = {"status": "failed", "error": _truncate_error(e)}

    # The live feed reports the last 24h only.
    return restrict_to_since(gdelt_by_fips, end - event_log.LIVE_WINDOW)


def _county_count(by_fips: dict) -> int:
    """Keys that are counties (not `ST:` state-level placements)."""
    return sum(1 for k in by_fips if not is_state_key(k))


def _category_totals(by_fips: dict) -> dict[str, int]:
    totals = {c: 0 for c in GDELT_CATEGORIES}
    for buckets in by_fips.values():
        for k in totals:
            totals[k] += len(buckets.get(k, []))
    return totals


async def run(limit: int | None = None, skip_gdelt: bool = False) -> int:
    t0 = time.time()
    counties = load_counties()
    boroughs = load_boroughs()
    if limit:
        counties = counties[:limit]
    log.info("Loaded %d counties, %d boroughs", len(counties), len(boroughs))

    data_sources: dict[str, dict] = {}

    # --- Weather (NWS active alerts) ---
    try:
        async with aiohttp.ClientSession() as session:
            alerts_features = await fetch_active_alerts(session)
        weather_by_fips = bucket_alerts_by_county(alerts_features)
        log.info("Weather: %d counties with active warnings/watches",
                 len(weather_by_fips))
        data_sources["weather_nws_alerts"] = {
            "status": "ok",
            "counties_with_alerts": len(weather_by_fips),
        }
    except Exception as e:
        log.error("Weather alerts fetch failed (continuing with empty): %s", e)
        weather_by_fips = {}
        data_sources["weather_nws_alerts"] = {
            "status": "failed", "error": _truncate_error(e),
        }

    # --- Forecast (NWS gridpoint) ---
    # Queried for ALL counties so every county carries forecast conditions.
    # Synthetic threshold *alerts* are still suppressed for counties that
    # already have an active NWS warning, to avoid double-surfacing.
    log.info("Forecast: querying %d counties for conditions + thresholds",
             len(counties))
    try:
        forecast_stats: dict = {}
        forecast_results = await fetch_forecasts_for_counties(
            counties, concurrency=20, stats=forecast_stats
        )
        forecast_conditions_by_fips = {
            f: r["forecast"] for f, r in forecast_results.items()
            if r.get("forecast")
        }
        forecast_by_fips = {
            f: r["alerts"] for f, r in forecast_results.items()
            if r.get("alerts") and f not in weather_by_fips
        }
        # NWS grids cover every county, so missing conditions mean failed
        # fetches. Flag silent under-coverage (as for air quality) rather than
        # masking it as "ok".
        with_conditions = len(forecast_conditions_by_fips)
        if with_conditions == 0:
            fc_status = "failed"
        elif with_conditions >= 0.95 * len(counties):
            fc_status = "ok"
        else:
            fc_status = "partial"
        log.info("Forecast: %d/%d counties with conditions (%s), %d over threshold",
                 with_conditions, len(counties), fc_status, len(forecast_by_fips))
        data_sources["weather_nws_forecast"] = {
            "status": fc_status,
            "counties_queried": len(counties),
            "counties_with_conditions": with_conditions,
            "counties_over_threshold": len(forecast_by_fips),
            "retries_used": forecast_stats.get("retries_used", 0),
            "retry_budget_exhausted": forecast_stats.get("retry_budget_exhausted", False),
            "first_pass_errors": forecast_stats.get("first_pass_errors", {}),
            "second_pass_counties": forecast_stats.get("second_pass_counties", 0),
            "second_pass_recovered": forecast_stats.get("second_pass_recovered", 0),
        }
        if fc_status == "failed":
            data_sources["weather_nws_forecast"]["error"] = \
                "no county returned NWS gridpoint data"
    except Exception as e:
        log.error("Forecast fetch failed (continuing with empty): %s", e)
        forecast_by_fips = {}
        forecast_conditions_by_fips = {}
        data_sources["weather_nws_forecast"] = {
            "status": "failed", "error": _truncate_error(e),
        }

    # --- Air quality (Open-Meteo, US AQI + pollutants), all counties ---
    log.info("Air quality: querying %d counties", len(counties))
    try:
        air_quality_by_fips = await fetch_air_quality_for_counties(counties)
        readings = len(air_quality_by_fips)
        # Flag silent under-coverage (e.g. rate-limiting) rather than masking it as "ok".
        aq_status = "ok" if readings >= 0.95 * len(counties) else "partial"
        log.info("Air quality: %d/%d counties with readings (%s)",
                 readings, len(counties), aq_status)
        data_sources["air_quality_open_meteo"] = {
            "status": aq_status,
            "counties_queried": len(counties),
            "counties_with_readings": readings,
        }
    except Exception as e:
        log.error("Air quality fetch failed (continuing with empty): %s", e)
        air_quality_by_fips = {}
        data_sources["air_quality_open_meteo"] = {
            "status": "failed", "error": _truncate_error(e),
        }

    # --- GDELT (news categories) + LLM filter + incident log ---
    gdelt_by_fips = await asyncio.get_event_loop().run_in_executor(
        None, _collect_gdelt_section, counties, skip_gdelt, data_sources
    )

    # --- NIFC wildfires ---
    log.info("NIFC: fetching active wildfires")
    try:
        wildfires_by_fips = await asyncio.get_event_loop().run_in_executor(
            None, fetch_wildfires_by_county, counties
        )
        log.info("NIFC: %d counties within wildfire radius", len(wildfires_by_fips))
        data_sources["wildfires_nifc"] = {
            "status": "ok",
            "counties_with_alerts": len(wildfires_by_fips),
        }
    except Exception as e:
        log.error("NIFC fetch failed (continuing with empty): %s", e)
        wildfires_by_fips = {}
        data_sources["wildfires_nifc"] = {
            "status": "failed", "error": _truncate_error(e),
        }

    # --- Transit (per-agency stats baked in) ---
    log.info("Transit: fetching severe-outage alerts")
    try:
        transit_by_fips, transit_agency_stats = await asyncio.get_event_loop().run_in_executor(
            None, fetch_transit_by_county
        )
        log.info("Transit: %d counties had severe outages", len(transit_by_fips))
        ok_count = sum(1 for s in transit_agency_stats if s["status"] == "ok")
        items_total = sum(s["items"] for s in transit_agency_stats)
        # Derive overall status. A skipped agency (unset API key) counts against
        # the run just like a failed one: the feed is silently blind to that
        # agency either way, and an expired key would otherwise never surface.
        skipped = [s for s in transit_agency_stats
                   if s["status"] == "skipped_no_auth"]
        broken = [s for s in transit_agency_stats
                  if s["status"] not in ("ok", "skipped_no_auth")]
        if not broken and not skipped:
            overall = "ok"
        elif ok_count == 0:
            overall = "failed" if broken else "skipped"
        else:
            overall = "partial"
        data_sources["transit"] = {
            "status": overall,
            "agencies_total": len(transit_agency_stats),
            "agencies_ok": ok_count,
            "agencies_skipped": len(skipped),
            "items_total": items_total,
            "counties_with_alerts": len(transit_by_fips),
            "agencies": transit_agency_stats,
        }
    except Exception as e:
        log.error("Transit fetch failed (continuing with empty): %s", e)
        transit_by_fips = {}
        data_sources["transit"] = {
            "status": "failed", "error": _truncate_error(e),
        }

    # --- FEMA ---
    log.info("FEMA: fetching disaster declarations")
    try:
        fema_by_fips = await asyncio.get_event_loop().run_in_executor(
            None, fetch_fema_by_county
        )
        log.info("FEMA: %d counties have active declarations", len(fema_by_fips))
        data_sources["fema"] = {
            "status": "ok",
            "counties_with_alerts": len(fema_by_fips),
        }
    except Exception as e:
        log.error("FEMA fetch failed (continuing with empty): %s", e)
        fema_by_fips = {}
        data_sources["fema"] = {
            "status": "failed", "error": _truncate_error(e),
        }

    # --- Disease (CDC HAN + CDC US outbreaks + NNDSS elevation + Wastewater) ---
    log.info("Disease: fetching CDC HAN + CDC outbreaks + NNDSS + Wastewater")
    # Gathered with return_exceptions so one source failing doesn't mark the
    # others failed.
    ww_stats: dict = {}
    national_res, ww_res = await asyncio.gather(
        fetch_national(), fetch_county_disease(stats=ww_stats),
        return_exceptions=True,
    )
    if isinstance(national_res, BaseException):
        national_res = {"cdc_han": national_res, "cdc_outbreaks": national_res}
    national = {}
    for key, source in (("cdc_han", "disease_cdc_han"),
                        ("cdc_outbreaks", "disease_cdc_outbreaks")):
        res = national_res.get(key, [])
        if key == "cdc_han" and not cdc_han_enabled():
            # CDC retired the HAN landing page; no replacement target is set.
            national[key] = []
            data_sources[source] = {
                "status": "disabled",
                "reason": "CDC_HAN_URL not set (CDC retired the HAN landing page)",
            }
        elif isinstance(res, BaseException):
            log.error("%s fetch failed (continuing with empty): %s", source, res)
            national[key] = []
            data_sources[source] = {"status": "failed", "error": _truncate_error(res)}
        else:
            national[key] = res
            data_sources[source] = {"status": "ok", "items": len(res)}
    if isinstance(ww_res, BaseException):
        log.error("Wastewater fetch failed (continuing with empty): %s", ww_res)
        disease_by_fips = {}
        data_sources["disease_wastewater"] = {
            "status": "failed", "error": _truncate_error(ww_res),
        }
    else:
        disease_by_fips = ww_res
        lag = ww_stats.get("lag_days")
        stale = lag is not None and lag > NWSS_MAX_LAG_DAYS
        data_sources["disease_wastewater"] = {
            "status": "partial" if stale else "ok",
            "positive_samples": ww_stats.get("positive_samples", 0),
            "counties_with_detections": len(disease_by_fips),
            "data_through": ww_stats.get("data_through"),
            "window_start": ww_stats.get("window_start"),
            "lag_days": lag,
        }
        if stale:
            data_sources["disease_wastewater"]["error"] = (
                f"CDC NWSS data is {lag} days old (limit {NWSS_MAX_LAG_DAYS})")
    log.info("Disease: %d HAN, %d CDC outbreaks, %d counties with detections",
             len(national.get("cdc_han", [])),
             len(national.get("cdc_outbreaks", [])),
             len(disease_by_fips))

    # --- NNDSS notifiable-disease elevation (state-level) ---
    log.info("NNDSS: computing state-level notifiable-disease elevation")
    try:
        nndss_alerts = await asyncio.get_event_loop().run_in_executor(
            None, fetch_notifiable_disease_alerts
        )
        log.info("NNDSS: %d elevated state+disease alert(s)", len(nndss_alerts))
        data_sources["nndss_notifiable"] = {
            "status": "ok", "alerts": len(nndss_alerts),
        }
    except Exception as e:
        log.error("NNDSS fetch failed (continuing with empty): %s", e)
        nndss_alerts = []
        data_sources["nndss_notifiable"] = {
            "status": "failed", "error": _truncate_error(e),
        }
    national["notifiable_disease_alerts"] = nndss_alerts

    # --- Amtrak ---
    # Off by default: amtrak.com blocks automated access (HTTP 403, bot
    # protection) and Amtrak publishes no official alerts feed. Reporting it as
    # failed every day kept run_health permanently "degraded", which hid new
    # failures. Set AMTRAK_ENABLED=true to collect again once a sanctioned
    # source exists.
    amtrak_enabled = os.environ.get("AMTRAK_ENABLED", "").lower() in ("1", "true", "yes")
    if not amtrak_enabled:
        log.info("Amtrak: disabled (AMTRAK_ENABLED not set)")
        amtrak_national, amtrak_by_fips = [], {}
        data_sources["amtrak"] = {
            "status": "disabled",
            "reason": "amtrak.com blocks automated access (HTTP 403) and Amtrak "
                      "publishes no official alerts feed",
        }
    else:
        log.info("Amtrak: scraping passenger advisories + building route map")
        try:
            amtrak_stats: dict = {}
            amtrak_national, amtrak_by_fips = await asyncio.get_event_loop().run_in_executor(
                None, lambda: fetch_amtrak_advisories(counties, stats=amtrak_stats)
            )
            log.info("Amtrak: %d active advisor(y/ies), %d counties tagged",
                     len(amtrak_national), len(amtrak_by_fips))
            data_sources["amtrak"] = {
                "status": "partial" if amtrak_stats.get("partial") else "ok",
                "national_items": len(amtrak_national),
                "counties_with_alerts": len(amtrak_by_fips),
            }
            if amtrak_stats.get("partial"):
                data_sources["amtrak"]["error"] = amtrak_stats["partial"]
        except Exception as e:
            log.error("Amtrak fetch failed (continuing with empty): %s", e)
            amtrak_national, amtrak_by_fips = [], {}
            data_sources["amtrak"] = {
                "status": "failed", "error": _truncate_error(e),
            }
    national["amtrak_advisories"] = amtrak_national

    # --- FAA ---
    log.info("FAA: fetching major-hub closures and ground stops")
    try:
        faa_national, faa_by_fips = await asyncio.get_event_loop().run_in_executor(
            None, fetch_faa_advisories
        )
        log.info("FAA: %d advisor(y/ies), %d counties tagged",
                 len(faa_national), len(faa_by_fips))
        data_sources["aviation_faa"] = {
            "status": "ok",
            "national_items": len(faa_national),
            "counties_with_alerts": len(faa_by_fips),
        }
    except Exception as e:
        log.error("FAA fetch failed (continuing with empty): %s", e)
        faa_national, faa_by_fips = [], {}
        data_sources["aviation_faa"] = {
            "status": "failed", "error": _truncate_error(e),
        }
    national["faa_advisories"] = faa_national

    # --- Service-provider outages (official status pages) ---
    # Public providers (real names) + coded providers from the
    # PRIVATE_PROVIDERS_JSON secret (pseudonymized: code + impact only). Both
    # ride in the same public feed; coded entries never reveal identity.
    log.info("Service status: polling major-provider status pages")
    try:
        (service_outages, service_stats), (coded_outages, coded_stats) = \
            await asyncio.get_event_loop().run_in_executor(
                None, lambda: (fetch_service_outages(), fetch_coded_service_outages())
            )
        service_outages = service_outages + coded_outages
        service_stats = service_stats + coded_stats
        ok_count = sum(1 for s in service_stats if s["status"] == "ok")
        failed = [s for s in service_stats
                  if s["status"] in ("fetch_failed", "config_error")]
        overall = "ok" if not failed else ("failed" if ok_count == 0 else "partial")
        log.info("Service status: %d active incident(s) (%d coded), %d/%d providers ok",
                 len(service_outages), len(coded_outages), ok_count, len(service_stats))
        data_sources["service_status"] = {
            "status": overall,
            "active_incidents": len(service_outages),
            "providers_ok": ok_count,
            "providers_total": len(service_stats),
            "providers": service_stats,
        }
    except Exception as e:
        log.error("Service status fetch failed (continuing with empty): %s", e)
        service_outages = []
        data_sources["service_status"] = {
            "status": "failed", "error": _truncate_error(e),
        }
    national["service_outages"] = service_outages

    log.info("Writing outputs")
    write_all(
        counties=counties,
        boroughs=boroughs,
        weather_by_fips=weather_by_fips,
        forecast_by_fips=forecast_by_fips,
        forecast_conditions_by_fips=forecast_conditions_by_fips,
        air_quality_by_fips=air_quality_by_fips,
        gdelt_by_fips=gdelt_by_fips,
        wildfires_by_fips=wildfires_by_fips,
        transit_by_fips=transit_by_fips,
        amtrak_by_fips=amtrak_by_fips,
        faa_by_fips=faa_by_fips,
        fema_by_fips=fema_by_fips,
        disease_by_fips=disease_by_fips,
        national=national,
        data_sources=data_sources,
    )

    elapsed = time.time() - t0
    log.info("Done in %.1fs", elapsed)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=None,
                        help="Limit to N counties (for local testing)")
    parser.add_argument("--skip-gdelt", action="store_true",
                        help="Skip GDELT queries (for fast local testing)")
    args = parser.parse_args()
    return asyncio.run(run(limit=args.limit, skip_gdelt=args.skip_gdelt))


if __name__ == "__main__":
    sys.exit(main())
