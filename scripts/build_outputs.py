"""Assemble per-county / per-state / NYC / national JSON outputs."""

from __future__ import annotations

import json
import logging
import shutil
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fetch_gdelt import GDELT_CATEGORIES

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = REPO_ROOT / "data"
SCHEMA_VERSION = "2.0"
# `date` (and the archive file name) is the Pacific calendar date of the run:
# the workflow collects once per Pacific day, so a UTC date could give two
# runs the same date (one archive overwriting the other) and skip a day.
DATE_TZ = ZoneInfo("America/Los_Angeles")

log = logging.getLogger(__name__)

OUTPUT_NOTES = {
    "transit": (
        "Transit alerts cover severe outages only (GTFS-RT effect=NO_SERVICE "
        "or, for MTA/NJT, a text-based severity heuristic — strike, "
        "system-wide suspension, derailment, etc.), active now, route-level "
        "scope, non-planned. Coverage spans the ~10 major US transit agencies "
        "configured in reference/transit_agencies.json (MTA Subway / LIRR / "
        "Metro-North, MBTA, NJ Transit Rail, PATH, WMATA, BART, CTA, Metra)."
    ),
    "transit_disruption": (
        "GDELT-news transit disruption signal — articles reporting major "
        "transit disruptions (strikes, derailments, system shutdowns, mass "
        "cancellations) in the past 24h. Strict title filter (disruption verb "
        "+ transit noun) plus LLM precision pass. Complements `transit` "
        "(GTFS-RT) by surfacing events that haven't yet been encoded in "
        "structured agency feeds."
    ),
    "threat_categories": (
        "bank_incident, workplace_violence, executive_threat and online_threat "
        "are GDELT-news categories for threat reporting (see README). Each "
        "item carries the LLM's judgement: llm_verified, subtype, target_type, "
        "financial_institution, violent, fatalities, injuries, arrest, "
        "event_date (null when the title doesn't say). The permanent, "
        "de-duplicated incident log for all GDELT categories is "
        "data/events/YYYY-MM.jsonl, with collection coverage in "
        "data/events/coverage.json."
    ),
    "amtrak": (
        "Amtrak service-stoppage and full-station-closure advisories scraped "
        "from amtrak.com/service-alerts-and-notices. Severity-filtered: only "
        "suspensions, cancellations, derailments, strikes, full route "
        "shutdowns, and full station closures are surfaced. Routine schedule "
        "adjustments, accessibility/equipment outages, baggage and waiting-"
        "room issues are dropped. County fan-out via Amtrak's static GTFS "
        "(route stops → nearest county centroid; station code → county). "
        "Each entry has a `kind` field of `service_stoppage` or "
        "`station_closure`. Same list is exposed at `national.amtrak_advisories`."
    ),
    "aviation": (
        "FAA major-airport closures and ground stops from "
        "nasstatus.faa.gov/api/airport-status-information. Allowlisted to "
        "FAA Large Hubs (~30 commercial airports, configured in "
        "reference/airports.json). Closure NOTAMs that restrict only "
        "general-aviation or non-scheduled traffic are filtered out — only "
        "airport-wide closures affecting commercial service are surfaced. "
        "Routine Ground Delay Programs and arrival/departure delays are "
        "skipped entirely. Each entry fans out to the airport's metro "
        "service-area counties — e.g. a JFK closure tags Manhattan even "
        "though JFK is in Queens. `kind` is `airport_closure` or "
        "`ground_stop`. Same list is exposed at `national.faa_advisories`."
    ),
}

DATA_WINDOWS = {
    "weather": "live",
    "protest": "24h",
    "utility_outage": "24h",
    "transit_disruption": "24h",
    "service_provider_outage": "24h",
    "hazmat_incident": "24h",
    "road_closure": "24h",
    "bank_incident": "24h",
    "workplace_violence": "24h",
    "executive_threat": "24h",
    "online_threat": "24h",
    "wildfires": "active (NIFC WFIGS, not fully contained)",
    "transit": "live",
    "amtrak": "active (effective today per Amtrak page)",
    "aviation": "live (FAA NAS status)",
    "fema": "30d",
    "disease": "14d (wastewater)",
    "conditions.forecast": "next 24h (NWS gridpoint)",
    "conditions.air_quality": "current + next 24h peak (Open-Meteo US AQI)",
    "national.cdc_han": "7d",
    "national.cdc_outbreaks": "active (CDC US-based outbreaks, workplace-relevant)",
    "national.notifiable_disease_alerts": "current MMWR week (CDC NNDSS elevation)",
    "national.amtrak_advisories": "active (effective today)",
    "national.faa_advisories": "live",
    "national.service_outages": "live (provider status pages)",
}


def _county_record(
    county: dict,
    weather: list[dict],
    forecast: list[dict],
    gdelt: dict[str, list[dict]] | None,
    wildfires: list[dict] | None,
    transit: list[dict] | None,
    amtrak: list[dict] | None,
    aviation: list[dict] | None,
    fema: list[dict] | None,
    disease: list[dict] | None,
    forecast_conditions: dict | None,
    air_quality: dict | None,
) -> dict:
    alerts = {
        "weather": (weather or []) + (forecast or []),
        **{cat: (gdelt or {}).get(cat, []) for cat in GDELT_CATEGORIES},
        "wildfires": wildfires or [],
        "transit": transit or [],
        "amtrak": amtrak or [],
        "aviation": aviation or [],
        "fema": fema or [],
        "disease": disease or [],
    }
    alert_count = sum(len(v) for v in alerts.values())
    # Ambient conditions — reported for every county regardless of alert state.
    conditions = {
        "forecast": forecast_conditions,
        "air_quality": air_quality,
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "fips": county["fips"],
        "name": county["name"],
        "state": county["state"],
        "centroid": {"lat": county["lat"], "lon": county["lon"]},
        "alerts": alerts,
        "alert_count": alert_count,
        "conditions": conditions,
    }


def _has_link(item) -> bool:
    url = item.get("url") if isinstance(item, dict) else None
    return isinstance(url, str) and url.startswith(("http://", "https://"))


def _warn_missing_links(records: list[dict], national: dict) -> None:
    """Every alert item should carry a source link in `url`. Log any category
    that ships items without one, so a collector regression is visible in the
    run log. Coded service outages carry no URL by design (pseudonymized)."""
    missing: dict[str, int] = defaultdict(int)
    for r in records:
        for cat, items in r["alerts"].items():
            for it in items:
                if not _has_link(it):
                    missing[cat] += 1
    for key, items in national.items():
        for it in items or []:
            if key == "service_outages" and it.get("coded"):
                continue
            if not _has_link(it):
                missing[f"national.{key}"] += 1
    for cat, n in sorted(missing.items()):
        log.warning("Source links: %d %s item(s) have no url", n, cat)


def _reset_dir(path: Path) -> None:
    if path.exists():
        for entry in path.iterdir():
            if entry.name == ".gitkeep":
                continue
            if entry.is_dir():
                shutil.rmtree(entry)
            else:
                entry.unlink()
    else:
        path.mkdir(parents=True)


def _write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n")


def _compute_run_health(data_sources: dict) -> dict:
    """Roll per-collector statuses up into one at-a-glance verdict.

    overall is `ok` only when every collector succeeded, `degraded` when some
    failed, returned partial data, or were skipped while others succeeded, and
    `failed` when nothing succeeded. Lets a consumer (or an alert) judge the
    run without scanning every collector — the green Actions checkmark only
    means the script didn't crash, not that every source worked.

    A skip counts as degraded: an unset API key silently drops a source, and a
    run missing a source is not a healthy run. Skips stay in their own bucket
    (not folded into `partial`) so a monitor can tell "not configured" from
    "tried and broke", but both break `overall == "ok"`.

    `disabled` is different: a collector deliberately switched off because its
    upstream has no usable source (e.g. Amtrak, CDC HAN). It is listed so a
    consumer can see the gap, but doesn't affect `overall`; otherwise a known,
    permanent gap would keep every run "degraded" and hide new failures.
    """
    ok, partial, failed, skipped, disabled = [], [], [], [], []
    for name, info in (data_sources or {}).items():
        status = (info or {}).get("status", "unknown")
        if status == "ok":
            ok.append(name)
        elif status == "partial":
            partial.append(name)
        elif status in ("skipped", "skipped_no_auth"):
            skipped.append(name)
        elif status == "failed":
            failed.append(name)
        elif status == "disabled":
            disabled.append(name)
        else:  # unknown/unexpected — surface it rather than hide it
            partial.append(name)

    if failed and not ok:
        overall = "failed"
    elif failed or partial or skipped:
        overall = "degraded"
    else:
        overall = "ok"

    return {
        "overall": overall,
        "counts": {
            "ok": len(ok), "partial": len(partial),
            "failed": len(failed), "skipped": len(skipped),
            "disabled": len(disabled),
        },
        "failed": sorted(failed),
        "partial": sorted(partial),
        "skipped": sorted(skipped),
        "disabled": sorted(disabled),
    }


def write_all(
    counties: list[dict],
    boroughs: list[dict],
    weather_by_fips: dict[str, list[dict]],
    forecast_by_fips: dict[str, list[dict]],
    forecast_conditions_by_fips: dict[str, dict],
    air_quality_by_fips: dict[str, dict],
    gdelt_by_fips: dict[str, dict[str, list[dict]]],
    wildfires_by_fips: dict[str, list[dict]],
    transit_by_fips: dict[str, list[dict]],
    amtrak_by_fips: dict[str, list[dict]],
    faa_by_fips: dict[str, list[dict]],
    fema_by_fips: dict[str, list[dict]],
    disease_by_fips: dict[str, list[dict]],
    national: dict[str, list[dict]],
    data_sources: dict[str, dict] | None = None,
) -> None:
    data_sources = data_sources or {}
    run_health = _compute_run_health(data_sources)
    now = datetime.now(timezone.utc)
    today = now.astimezone(DATE_TZ).date().isoformat()

    records: list[dict] = []
    by_fips: dict[str, dict] = {}
    for c in counties:
        rec = _county_record(
            c,
            weather_by_fips.get(c["fips"], []),
            forecast_by_fips.get(c["fips"], []),
            gdelt_by_fips.get(c["fips"]),
            wildfires_by_fips.get(c["fips"], []),
            transit_by_fips.get(c["fips"], []),
            amtrak_by_fips.get(c["fips"], []),
            faa_by_fips.get(c["fips"], []),
            fema_by_fips.get(c["fips"], []),
            disease_by_fips.get(c["fips"], []),
            forecast_conditions_by_fips.get(c["fips"]),
            air_quality_by_fips.get(c["fips"]),
        )
        rec["date"] = today
        rec["generated_at"] = now.isoformat()
        records.append(rec)
        by_fips[c["fips"]] = rec

    flagged = [r for r in records if r["alert_count"] > 0]
    _warn_missing_links(records, national)

    full = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": now.isoformat(),
        "date": today,
        "data_windows": DATA_WINDOWS,
        "notes": OUTPUT_NOTES,
        "data_sources": data_sources,
        "run_health": run_health,
        "counties_total": len(records),
        "counties_with_alerts": len(flagged),
        "national": national,
        "counties": {
            r["fips"]: _strip_for_full(r, include_conditions=True, include_centroid=True)
            for r in records
        },
    }
    _write_json(DATA_DIR / "today.json", full)

    summary = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": now.isoformat(),
        "date": today,
        "data_windows": DATA_WINDOWS,
        "notes": OUTPUT_NOTES,
        "data_sources": data_sources,
        "run_health": run_health,
        "counties_total": len(records),
        "counties_with_alerts": len(flagged),
        "national": national,
        "counties": {
            r["fips"]: _strip_for_full(r, include_conditions=True) for r in records
        },
    }
    _write_json(DATA_DIR / "today-summary.json", summary)

    _write_json(DATA_DIR / "national.json", {
        "schema_version": SCHEMA_VERSION,
        "generated_at": now.isoformat(),
        "date": today,
        "data_windows": {
            "national.cdc_han": DATA_WINDOWS["national.cdc_han"],
            "national.cdc_outbreaks": DATA_WINDOWS["national.cdc_outbreaks"],
            "national.notifiable_disease_alerts": DATA_WINDOWS["national.notifiable_disease_alerts"],
            "national.amtrak_advisories": DATA_WINDOWS["national.amtrak_advisories"],
            "national.faa_advisories": DATA_WINDOWS["national.faa_advisories"],
            "national.service_outages": DATA_WINDOWS["national.service_outages"],
        },
        "data_sources": data_sources,
        "run_health": run_health,
        **national,
    })

    counties_dir = DATA_DIR / "counties"
    _reset_dir(counties_dir)
    for r in records:
        _write_json(counties_dir / f"{r['fips']}.json", r)

    states_dir = DATA_DIR / "states"
    _reset_dir(states_dir)
    by_state: dict[str, list[dict]] = defaultdict(list)
    for r in records:
        by_state[r["state"]].append(r)
    for state, rs in by_state.items():
        flagged_in_state = [x for x in rs if x["alert_count"] > 0]
        _write_json(states_dir / f"{state}.json", {
            "schema_version": SCHEMA_VERSION,
            "generated_at": now.isoformat(),
            "date": today,
            "state": state,
            "counties_total": len(rs),
            "counties_with_alerts": len(flagged_in_state),
            "counties": {
                x["fips"]: _strip_for_full(x, include_conditions=True) for x in rs
            },
        })

    nyc_dir = DATA_DIR / "nyc"
    _reset_dir(nyc_dir)
    borough_records: list[dict] = []
    for b in boroughs:
        county_rec = by_fips.get(b["fips"])
        if not county_rec:
            continue
        b_rec = {
            "schema_version": SCHEMA_VERSION,
            "generated_at": now.isoformat(),
            "date": today,
            "borough": b["borough"],
            "slug": b["slug"],
            "fips": b["fips"],
            "county_name": b["county_name"],
            "alerts": county_rec["alerts"],
            "alert_count": county_rec["alert_count"],
            "conditions": county_rec.get("conditions"),
            "note": f"Includes events tagged '{b['borough']}' or '{b['county_name']}'",
        }
        _write_json(nyc_dir / f"{b['slug']}.json", b_rec)
        borough_records.append(b_rec)
    _write_json(nyc_dir / "index.json", {
        "schema_version": SCHEMA_VERSION,
        "generated_at": now.isoformat(),
        "date": today,
        "boroughs": borough_records,
    })

    if flagged:
        # Archive stays lean (alerted counties only) so 365 daily snapshots
        # don't balloon the repo now that today-summary carries all counties.
        archive_obj = {
            **summary,
            "counties": {
                r["fips"]: _strip_for_full(r, include_conditions=True) for r in flagged
            },
        }
        archive_path = DATA_DIR / "archive" / f"{today}.json"
        _write_json(archive_path, archive_obj)


def _strip_for_full(
    rec: dict, include_conditions: bool = False, include_centroid: bool = False
) -> dict:
    out = {
        "fips": rec["fips"],
        "name": rec["name"],
        "state": rec["state"],
    }
    if include_centroid:
        out["centroid"] = rec.get("centroid")
    out["alerts"] = rec["alerts"]
    out["alert_count"] = rec["alert_count"]
    if include_conditions:
        out["conditions"] = rec.get("conditions")
    return out
