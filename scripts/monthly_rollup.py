#!/usr/bin/env python3
"""Monthly county / state / national rollup for threat reporting.

Reads the incident log (data/events/ and data/events/history/) and the
economic sources (monthly_sources.py) and writes, per month:

data/monthly/YYYY-MM/
  county.csv     every measure for every county with anything to report
  state.csv      the same per state (incidents counted once per state)
  national.csv   the same nationally (each incident counted once)
  outlook.csv    a rating per geography and category (Elevated / Stable /
                 Lowered / Insufficient data) with the numbers behind it
  incidents.csv  every incident of the month, one row per incident
  manifest.json  sources and their data-through dates, incident-log
                 coverage per category, thresholds, row counts
  rollup_YYYY-MM.xlsx  all of the above in one workbook (monthly_workbook.py)
data/monthly/index.json  months available

Months are Pacific calendar months (the incident log's `date`). Only complete
months are rolled up. Re-running a month overwrites it (late data, revisions).

Incident measures (per geography, category):
  incidents              confirmed incidents (llm_verified true, or null for
                         the pre-2.0 archive import whose verdicts weren't kept)
  incidents_adjusted     incidents / coverage_ratio — the count expected had
                         every hour of the month been collected; blank when
                         coverage_ratio < MIN_COVERAGE
  incidents_unverified   llm_verified false (Gemini gave no verdict); excluded
                         from `incidents`
  incidents_financial_institution, incidents_violent, fatalities, injuries
  incidents:<subtype>    per incident subtype
Counts are zero-filled for covered months when computing trends; rows are
written only for measures that are non-zero this month or in the baseline.

`value` is this month's value (blank if not yet published); `latest_value` /
`latest_period` give the most recent published value up to this month (e.g.
the last quarter for quarterly series).

Trend columns (all measures): prev_value / mom_change (vs previous month),
yoy_value / yoy_change (vs same month last year), rolling_12m_mean,
baseline_mean / baseline_sd / baseline_months (the previous up-to-24 months,
excluding this one), z_score, flag (elevated / lowered, see FLAG_*).
Incident trends compare only months with coverage_ratio >= MIN_COVERAGE.

Usage:
  python scripts/monthly_rollup.py                  # the two latest complete months
  python scripts/monthly_rollup.py --months 2026-11 2026-10
  python scripts/monthly_rollup.py --no-econ        # incident measures only
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import math
import os
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean, pstdev
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))

import event_log  # noqa: E402
from fetch_gdelt import GDELT_CATEGORIES  # noqa: E402
from geography import load_counties, state_full  # noqa: E402

log = logging.getLogger("monthly_rollup")

REPO_ROOT = Path(__file__).resolve().parent.parent
MONTHLY_DIR = REPO_ROOT / "data" / "monthly"
SCHEMA_VERSION = "1.0"
PACIFIC = ZoneInfo("America/Los_Angeles")

# --- thresholds (also written to the manifest) ---
MIN_COVERAGE = 0.5          # below this, incidents_adjusted is blank
BASELINE_MONTHS = 24        # baseline: up to this many months before the target
MIN_BASELINE_MONTHS = 5     # fewer -> no z-score, no flag, outlook "Insufficient data"
                            # (an outlook needs 3 recent + 5 baseline = 8 months)
FLAG_Z = 2.0                # |z| at or above this flags elevated / lowered
FLAG_MIN_COUNT = 3          # an incident count must be at least this to flag elevated
OUTLOOK_Z = 2.0             # z of the 3-month mean vs baseline
OUTLOOK_MIN_COUNT = 3       # incidents in the 3 months needed for Elevated
UNEMPLOYMENT_SHIFT = 0.5    # pts, 3-month average vs the same 3 months a year earlier
STRESS_INDEX_HIGH = 1.0     # STLFSI4 monthly mean above this = elevated stress
STRESS_INDEX_LOW = 0.0

# 1-5 likelihood scale (return-period basis) from the annualized incident rate.
LIKELIHOOD_SCALE = [(1.0, 5, "Expected"), (1 / 3, 4, "Likely"), (1 / 6, 3, "Possible"),
                    (1 / 10, 2, "Unlikely"), (0.0, 1, "Rare")]

INCIDENT_MEASURES = ("incidents", "incidents_adjusted", "incidents_unverified",
                     "incidents_financial_institution", "incidents_violent",
                     "fatalities", "injuries")

CSV_COLUMNS = ["month", "geo_level", "geo_id", "geo_name", "state", "report_section",
               "category", "measure",
               "value", "latest_value", "latest_period", "unit", "period", "coverage_ratio", "prev_value", "mom_change",
               "yoy_value", "yoy_change", "rolling_12m_mean", "baseline_mean",
               "baseline_sd", "baseline_months", "z_score", "flag", "source"]
OUTLOOK_COLUMNS = ["month", "geo_level", "geo_id", "geo_name", "state", "report_section",
                   "category", "basis", "rating", "reason", "recent_3m_mean", "baseline_mean", "baseline_sd",
                   "baseline_months", "z_score", "annual_rate", "likelihood_hint",
                   "likelihood_label", "period"]
INCIDENT_COLUMNS = ["event_id", "date", "category", "subtype", "target_type",
                    "financial_institution", "violent", "fatalities", "injuries", "arrest",
                    "event_date", "llm_verified", "geo_precision", "counties", "states",
                    "title", "url", "sources", "articles", "source"]


# The six monthly-report sections; every row carries one.
SECTION_BANK = "Bank robberies & violent incidents"
SECTION_WORKPLACE = "Workplace violence & active shooters"
SECTION_EXECUTIVE = "Threats against executives"
SECTION_UNREST = "Civil unrest & protests"
SECTION_ONLINE = "Online threats & hostile activity"
SECTION_ECONOMIC = "Economic & financial stress"
SECTION_OTHER = "Operational disruptions (context)"


def report_section(category: str, measure: str = "") -> str:
    if category in ("bank_incident", "police_reported_crime"):
        return SECTION_BANK
    if category == "workplace_violence":
        return SECTION_WORKPLACE
    if category == "executive_threat" or measure == "doj_executive_threat_releases":
        return SECTION_EXECUTIVE
    if category in ("online_threat", "threat_prosecutions", "terrorism_advisory"):
        return SECTION_ONLINE
    if category == "protest":
        return SECTION_UNREST
    if category == "economic_stress":
        return SECTION_ECONOMIC
    return SECTION_OTHER


_DIRECTIONS = {"N": "Northern", "S": "Southern", "E": "Eastern", "W": "Western",
               "C": "Central", "M": "Middle"}


def district_name(code: str) -> str:
    st = state_full(code[:2])
    return f"{_DIRECTIONS[code[2]]} District of {st}" if len(code) == 3 else f"District of {st}"


# ---------------------------------------------------------------------------
# Months
# ---------------------------------------------------------------------------

def month_add(m: str, k: int) -> str:
    y, mo = int(m[:4]), int(m[5:7]) - 1 + k
    return f"{y + mo // 12:04d}-{mo % 12 + 1:02d}"


def month_bounds_utc(m: str) -> tuple[datetime, datetime]:
    """[start, end) of a Pacific calendar month, in UTC."""
    y, mo = int(m[:4]), int(m[5:7])
    a = datetime(y, mo, 1, tzinfo=PACIFIC)
    n = month_add(m, 1)
    b = datetime(int(n[:4]), int(n[5:7]), 1, tzinfo=PACIFIC)
    return a.astimezone(timezone.utc), b.astimezone(timezone.utc)


def latest_complete_months(now: datetime, n: int = 2) -> list[str]:
    cur = now.astimezone(PACIFIC).strftime("%Y-%m")
    return [month_add(cur, -k) for k in range(1, n + 1)]


# ---------------------------------------------------------------------------
# Incident log
# ---------------------------------------------------------------------------

def load_incidents(events_dirs) -> list[dict]:
    rows = []
    for d in events_dirs:
        for p in sorted(Path(d).glob("*.jsonl")):
            for line in p.read_text().splitlines():
                if line.strip():
                    rows.append(json.loads(line))
    return rows


def coverage_by_month(coverages: list[dict], months: list[str]) -> dict[str, dict[str, float]]:
    """{category: {month: covered fraction of the month's hours}}."""
    out: dict[str, dict[str, float]] = {}
    for cat in GDELT_CATEGORIES:
        spans = []
        for cov in coverages:
            spans += event_log.covered_intervals(cov, [cat])
        spans.sort()
        merged: list[list[datetime]] = []
        for a, b in spans:
            if merged and a <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        out[cat] = {}
        for m in months:
            ms, me = month_bounds_utc(m)
            covered = sum(max(0.0, (min(b, me) - max(a, ms)).total_seconds())
                          for a, b in merged)
            out[cat][m] = round(covered / (me - ms).total_seconds(), 4)
    return out


def _counted(r: dict) -> bool:
    return r.get("llm_verified") is not False


def incident_series(rows: list[dict], county_state: dict[str, str]) -> dict:
    """{(level, geo_id, category, measure): {month: value}} (raw, unfilled).
    Counties not in the reference list are skipped (state/national still
    count the incident)."""
    s: dict[tuple, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for r in rows:
        m = (r.get("date") or "")[:7]
        cat = r.get("category")
        if not m or cat not in GDELT_CATEGORIES:
            continue
        geos = [("county", f) for f in r.get("counties") or [] if f in county_state]
        geos += [("state", st) for st in r.get("states") or []]
        geos.append(("national", "US"))
        for level, gid in geos:
            if not _counted(r):
                s[(level, gid, cat, "incidents_unverified")][m] += 1
                continue
            s[(level, gid, cat, "incidents")][m] += 1
            if r.get("financial_institution"):
                s[(level, gid, cat, "incidents_financial_institution")][m] += 1
            if r.get("violent"):
                s[(level, gid, cat, "incidents_violent")][m] += 1
            for k in ("fatalities", "injuries"):
                if isinstance(r.get(k), int) and r[k] > 0:
                    s[(level, gid, cat, k)][m] += r[k]
            if r.get("subtype"):
                s[(level, gid, cat, f"incidents:{r['subtype']}")][m] += 1
    return s


# ---------------------------------------------------------------------------
# Trend statistics
# ---------------------------------------------------------------------------

def _r(x, nd=4):
    return None if x is None else round(x, nd)


def trend(series: dict[str, float], m: str, count_like: bool) -> dict:
    """Trend columns for month m of a {month: value} series (missing months =
    no data, not zero; callers zero-fill where zero is known)."""
    v = series.get(m)
    prev = series.get(month_add(m, -1))
    yoy = series.get(month_add(m, -12))
    last12 = [series[x] for x in (month_add(m, -k) for k in range(12)) if x in series]
    base = [series[x] for x in (month_add(m, -k) for k in range(1, BASELINE_MONTHS + 1))
            if x in series]
    out = {
        "prev_value": _r(prev), "mom_change": _r(v - prev) if None not in (v, prev) else None,
        "yoy_value": _r(yoy), "yoy_change": _r(v - yoy) if None not in (v, yoy) else None,
        "rolling_12m_mean": _r(mean(last12)) if len(last12) >= 6 else None,
        "baseline_mean": None, "baseline_sd": None, "baseline_months": len(base),
        "z_score": None, "flag": None,
    }
    if len(base) < MIN_BASELINE_MONTHS:
        return out
    bm, bsd = mean(base), pstdev(base)
    if count_like and bsd == 0 and bm > 0:
        bsd = math.sqrt(bm)  # Poisson spread when the baseline is flat
    out["baseline_mean"], out["baseline_sd"] = _r(bm), _r(bsd)
    if v is None:
        return out  # baseline reported; no z-score without this month's value
    if bsd > 0:
        z = (v - bm) / bsd
        out["z_score"] = _r(z, 3)
        if z >= FLAG_Z and (not count_like or v >= FLAG_MIN_COUNT):
            out["flag"] = "elevated"
        elif z <= -FLAG_Z:
            out["flag"] = "lowered"
    elif count_like and bm == 0 and v >= FLAG_MIN_COUNT:
        out["flag"] = "elevated"   # first incidents after an empty baseline
    return out


def likelihood(annual_rate: float | None) -> tuple[int | None, str | None]:
    if annual_rate is None:
        return None, None
    for threshold, score, label in LIKELIHOOD_SCALE:
        if annual_rate >= threshold:
            return score, label
    return 1, "Rare"


def incident_outlook(adjusted: dict[str, float], m: str) -> dict:
    """Rating from the 3-month mean (m-2..m) vs the baseline before it."""
    recent_months = [month_add(m, -k) for k in range(3)]
    if any(x not in adjusted for x in recent_months):
        return {"rating": "Insufficient data", "reason": "incomplete coverage in the last 3 months"}
    recent = [adjusted[x] for x in recent_months]
    base = [adjusted[x] for x in (month_add(m, -k) for k in range(3, 3 + BASELINE_MONTHS))
            if x in adjusted]
    history = recent + base
    annual = mean(history) * 12 if len(history) >= MIN_BASELINE_MONTHS else None
    score, label = likelihood(annual)
    out = {"recent_3m_mean": _r(mean(recent)), "baseline_months": len(base),
           "annual_rate": _r(annual), "likelihood_hint": score, "likelihood_label": label,
           "baseline_mean": None, "baseline_sd": None, "z_score": None}
    if len(base) < MIN_BASELINE_MONTHS:
        out.update(rating="Insufficient data",
                   reason=f"{len(base)} baseline months (need {MIN_BASELINE_MONTHS})")
        return out
    bm, bsd = mean(base), pstdev(base)
    if bsd == 0:
        bsd = math.sqrt(bm) if bm > 0 else 0.0
    out["baseline_mean"], out["baseline_sd"] = _r(bm), _r(bsd)
    recent_total = sum(recent)
    if bsd > 0:
        z = (mean(recent) - bm) / (bsd / math.sqrt(3))
        out["z_score"] = _r(z, 3)
        if z >= OUTLOOK_Z and recent_total >= OUTLOOK_MIN_COUNT:
            out.update(rating="Elevated",
                       reason=f"3-month mean {mean(recent):.2f} vs baseline {bm:.2f} (z={z:.1f})")
        elif z <= -OUTLOOK_Z and bm * 3 >= OUTLOOK_MIN_COUNT:
            out.update(rating="Lowered",
                       reason=f"3-month mean {mean(recent):.2f} vs baseline {bm:.2f} (z={z:.1f})")
        else:
            out.update(rating="Stable",
                       reason=f"3-month mean {mean(recent):.2f} vs baseline {bm:.2f} (z={z:.1f})")
    elif recent_total >= OUTLOOK_MIN_COUNT:
        out.update(rating="Elevated", reason=f"{recent_total:g} incidents after none in baseline")
    else:
        out.update(rating="Stable", reason="no or few incidents in baseline and recent months")
    return out


def _avg3(series: dict[str, float], end: str) -> float | None:
    """Mean of the 3 months ending at `end`; tolerates one missing month
    (e.g. BLS published no October 2025 data during the federal shutdown)."""
    vals = [series[x] for x in (month_add(end, -k) for k in range(3)) if x in series]
    return mean(vals) if len(vals) >= 2 else None


def unemployment_signal(series: dict[str, float], m: str) -> tuple[str, str, str]:
    """(signal, reason, period) from the latest month <= m with data."""
    avail = sorted(x for x in series if x <= m)
    if not avail:
        return "insufficient", "no unemployment data", ""
    last = avail[-1]
    now3, then3 = _avg3(series, last), _avg3(series, month_add(last, -12))
    if now3 is None or then3 is None:
        return "insufficient", "need 2 of 3 months now and a year earlier", last
    d = now3 - then3
    txt = f"unemployment 3-mo avg {now3:.1f}% vs {then3:.1f}% a year earlier ({d:+.1f} pts, through {last})"
    if d >= UNEMPLOYMENT_SHIFT:
        return "elevated", txt, last
    if d <= -UNEMPLOYMENT_SHIFT:
        return "lowered", txt, last
    return "stable", txt, last


def economic_outlook(unemp: dict[str, float], m: str,
                     stress: dict[str, float] | None = None) -> dict:
    sig, reason, period = unemployment_signal(unemp, m)
    reasons = [reason]
    stress_sig = None
    if stress is not None:
        sv = stress.get(m)
        if sv is not None:
            stress_sig = ("elevated" if sv > STRESS_INDEX_HIGH else
                          "low" if sv < STRESS_INDEX_LOW else "normal")
            reasons.append(f"financial stress index {sv:.2f} ({stress_sig})")
    if sig == "elevated" or stress_sig == "elevated":
        rating = "Elevated"
    elif sig == "lowered" and stress_sig in (None, "low", "normal"):
        rating = "Lowered"
    elif sig == "insufficient" and stress_sig is None:
        rating = "Insufficient data"
    else:
        rating = "Stable"
    return {"rating": rating, "reason": "; ".join(reasons), "period": period}


# ---------------------------------------------------------------------------
# Rollup
# ---------------------------------------------------------------------------

def latest_at_or_before(series: dict[str, float], m: str,
                        period: dict[str, str] | None = None) -> tuple[float | None, str]:
    """Most recent published value for a month <= m, and its period label."""
    avail = [x for x in series if x <= m]
    if not avail:
        return None, ""
    x = max(avail)
    return series[x], (period or {}).get(x, x)


def _geo_name(level: str, gid: str, counties: dict) -> tuple[str, str]:
    if level == "county":
        c = counties.get(gid, {})
        return c.get("name", gid), c.get("state", "")
    if level == "state":
        return state_full(gid), gid
    if level == "district":
        return district_name(gid), gid[:2]
    return "United States", ""


def _fmt(v):
    if v is None:
        return ""
    if isinstance(v, float):
        return f"{v:.4f}".rstrip("0").rstrip(".") if not v.is_integer() else str(int(v))
    return v


def rollup_month(m: str, rows: list[dict], coverage: dict, counties: dict,
                 econ: dict, extra: dict | None = None, context: dict | None = None) -> dict:
    """Compute every table for month m. Returns {table: [row dicts]}.

    `extra`: {(level, geo_id, category, measure): Series} from monthly_extra.
    `context`: {"ntas": {...}, "annual": {...}} national context rows."""
    county_state = {f: c["state"] for f, c in counties.items()}
    raw = incident_series(rows, county_state)
    # Months considered: up to BASELINE_MONTHS+3 back (outlook baseline).
    months = [month_add(m, -k) for k in range(BASELINE_MONTHS + 3)]
    tables = {"county": [], "state": [], "district": [], "national": [], "outlook": []}

    # Zero-fill counts over adequately covered months (coverage >=
    # MIN_COVERAGE): trend statistics compare only months collected well
    # enough to be comparable. The month's own value is reported regardless.
    def filled(series: dict[str, float], cat: str) -> dict[str, float]:
        return {x: series.get(x, 0.0) for x in months
                if coverage[cat].get(x, 0) >= MIN_COVERAGE}

    def adjusted_of(counts: dict[str, float], cat: str) -> dict[str, float]:
        return {x: v / coverage[cat][x] for x, v in counts.items()
                if coverage[cat].get(x, 0) >= MIN_COVERAGE}

    keys_by_geo = defaultdict(set)
    for (level, gid, cat, measure) in raw:
        keys_by_geo[(level, gid, cat)].add(measure)

    for (level, gid, cat), measures in keys_by_geo.items():
        name, st = _geo_name(level, gid, counties)
        counts = filled(raw.get((level, gid, cat, "incidents"), {}), cat)
        adj = adjusted_of(counts, cat)
        for measure in sorted(measures | {"incidents", "incidents_adjusted"}):
            if measure == "incidents_adjusted":
                series = adj
                v = adj.get(m)
            else:
                rawm = raw.get((level, gid, cat, measure), {})
                series = filled(rawm, cat)
                v = rawm.get(m, 0.0) if coverage[cat].get(m, 0) > 0 else None
            t = trend(series, m, count_like=True)
            if not v and not t.get("baseline_mean"):
                continue  # nothing this month nor in the baseline: implied zero
            tables[level].append({
                "month": m, "geo_level": level, "geo_id": gid, "geo_name": name,
                "state": st, "category": cat, "measure": measure, "value": _r(v),
                "latest_value": _r(v), "latest_period": m if v is not None else "",
                "unit": "count", "period": m, "coverage_ratio": coverage[cat].get(m),
                **t, "source": "DailyReview incident log (GDELT + Gemini)"})
        if counts.get(m, 0) or any(counts.values()):
            o = incident_outlook(adj, m)
            tables["outlook"].append({
                "month": m, "geo_level": level, "geo_id": gid, "geo_name": name,
                "state": st, "category": cat, "basis": "incidents_adjusted",
                "period": m, **o})

    # Economic measures.
    nat = econ.get("national") or {}
    for measure, meta in nat.items():
        s = meta["series"]
        t = trend(s, m, count_like=False)
        lv, lp = latest_at_or_before(s, m, meta["period"])
        tables["national"].append({
            "month": m, "geo_level": "national", "geo_id": "US", "geo_name": "United States",
            "state": "", "category": "economic_stress", "measure": measure,
            "value": _r(s.get(m)), "latest_value": _r(lv), "latest_period": lp,
            "unit": meta["unit"], "period": meta["period"].get(m, ""),
            "coverage_ratio": None, **t, "source": meta["source"]})
    for level, data, src in (("state", econ.get("state") or {},
                              "FRED {ST}UR (BLS LAUS, seasonally adjusted)"),
                             ("county", econ.get("county") or {},
                              "BLS LAUS LAUCN{fips}0000000003 (not seasonally adjusted)")):
        for gid, s in data.items():
            name, st = _geo_name(level, gid, counties)
            t = trend(s, m, count_like=False)
            if level == "county":
                # Not seasonally adjusted: month-to-month and baseline z-scores
                # mostly measure the season; flag on the year-over-year change.
                t["flag"] = None
                if t["yoy_change"] is not None:
                    if t["yoy_change"] >= UNEMPLOYMENT_SHIFT:
                        t["flag"] = "elevated"
                    elif t["yoy_change"] <= -UNEMPLOYMENT_SHIFT:
                        t["flag"] = "lowered"
            lv, lp = latest_at_or_before(s, m)
            tables[level].append({
                "month": m, "geo_level": level, "geo_id": gid, "geo_name": name,
                "state": st, "category": "economic_stress", "measure": "unemployment_rate",
                "value": _r(s.get(m)), "latest_value": _r(lv), "latest_period": lp,
                "unit": "percent", "period": m if m in s else "",
                "coverage_ratio": None, **t, "source": src})
            o = economic_outlook(s, m)
            tables["outlook"].append({
                "month": m, "geo_level": level, "geo_id": gid, "geo_name": name, "state": st,
                "category": "economic_stress", "basis": "unemployment_rate", **o})
    if nat:
        unemp = (nat.get("unemployment_rate") or {}).get("series", {})
        stress = (nat.get("financial_stress_index") or {}).get("series", {})
        o = economic_outlook(unemp, m, stress)
        tables["outlook"].append({
            "month": m, "geo_level": "national", "geo_id": "US", "geo_name": "United States",
            "state": "", "category": "economic_stress",
            "basis": "unemployment_rate + financial_stress_index", **o})

    # Additional sources (city police, DOJ, CCC, bankruptcy, FDIC).
    for (level, gid, cat, measure), ser in sorted((extra or {}).items()):
        vals = ser["values"]
        name, st = _geo_name(level, gid, counties)
        t = trend(vals, m, count_like=ser.get("count_like", True))
        v = vals.get(m)
        lv, lp = latest_at_or_before(vals, m, ser.get("period"))
        if not v and not t.get("baseline_mean") and lv is None:
            continue
        if ser.get("count_like", True) and not v and not t.get("baseline_mean") and not lv:
            continue  # all-zero count series: implied zero
        tables[level].append({
            "month": m, "geo_level": level, "geo_id": gid, "geo_name": name, "state": st,
            "category": cat, "measure": measure, "value": _r(v),
            "latest_value": _r(lv), "latest_period": lp, "unit": ser["unit"],
            "period": (ser.get("period") or {}).get(m, m if v is not None else ""),
            "coverage_ratio": None, **t, "source": ser["source"]})
        if ser.get("outlook") and any(vals.get(x) for x in months):
            o = incident_outlook(vals, m)
            tables["outlook"].append({
                "month": m, "geo_level": level, "geo_id": gid, "geo_name": name, "state": st,
                "category": cat, "basis": measure, "period": m, **o})

    # National context: NTAS (as of the run) and annual figures.
    ctx = context or {}
    if ntas := ctx.get("ntas"):
        as_of = ntas["as_of"]
        current = as_of[:7] in (m, month_add(m, 1))  # only describes a recent month
        tables["national"].append({
            "month": m, "geo_level": "national", "geo_id": "US", "geo_name": "United States",
            "state": "", "category": "terrorism_advisory", "measure": "ntas_active_bulletins",
            "value": ntas["active"] if current else None, "latest_value": ntas["active"],
            "latest_period": f"as of {as_of}", "unit": "bulletins",
            "period": f"as of {as_of}" if current else "", "coverage_ratio": None,
            "source": "DHS National Terrorism Advisory System"})
    for measure, a in (ctx.get("annual") or {}).items():
        years = sorted(a["values"])
        last = years[-1]
        prev = years[-2] if len(years) > 1 else None
        tables["national"].append({
            "month": m, "geo_level": "national", "geo_id": "US", "geo_name": "United States",
            "state": "", "category": a["category"], "measure": measure, "value": None,
            "latest_value": a["values"][last], "latest_period": last, "unit": a["unit"],
            "period": "", "coverage_ratio": None,
            "yoy_value": a["values"][prev] if prev else None,
            "yoy_change": a["values"][last] - a["values"][prev] if prev else None,
            "source": a["source"]})

    for k in ("county", "state", "district", "national"):
        for r in tables[k]:
            r["report_section"] = report_section(r["category"], r["measure"])
        tables[k].sort(key=lambda r: (r["geo_id"], r["category"], r["measure"]))
    for r in tables["outlook"]:
        r["report_section"] = report_section(r["category"], r.get("basis", ""))
    tables["outlook"].sort(key=lambda r: (r["geo_level"], r["geo_id"], r["category"],
                                          r.get("basis", "")))

    tables["incidents"] = sorted(
        ({"event_id": r["event_id"], "date": r["date"], "category": r["category"],
          "subtype": r.get("subtype"), "target_type": r.get("target_type"),
          "financial_institution": r.get("financial_institution"),
          "violent": r.get("violent"), "fatalities": r.get("fatalities"),
          "injuries": r.get("injuries"), "arrest": r.get("arrest"),
          "event_date": r.get("event_date"), "llm_verified": r.get("llm_verified"),
          "geo_precision": r.get("geo_precision", "county" if r.get("counties") else "state"),
          "counties": ";".join(r.get("counties") or []), "states": ";".join(r.get("states") or []),
          "title": r.get("title"), "url": r.get("url"),
          "sources": len(r.get("sources") or []), "articles": r.get("articles", 1),
          "source": r.get("source")}
         for r in rows if (r.get("date") or "")[:7] == m),
        key=lambda r: (r["date"], r["category"], r["event_id"]))
    return tables


def _write_csv(path: Path, columns: list[str], rows: list[dict]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore", lineterminator="\n")
        w.writeheader()
        for r in rows:
            w.writerow({k: _fmt(r.get(k)) for k in columns})
    os.replace(tmp, path)


def write_month(m: str, tables: dict, manifest: dict, out_dir: Path) -> None:
    d = out_dir / m
    d.mkdir(parents=True, exist_ok=True)
    for name in ("county", "state", "district", "national"):
        _write_csv(d / f"{name}.csv", CSV_COLUMNS, tables[name])
    _write_csv(d / "outlook.csv", OUTLOOK_COLUMNS, tables["outlook"])
    _write_csv(d / "incidents.csv", INCIDENT_COLUMNS, tables["incidents"])
    (d / "manifest.json").write_text(json.dumps(manifest, indent=2, default=str) + "\n")
    try:
        from monthly_workbook import build_workbook
        build_workbook(d)
    except Exception as e:  # the CSVs are the product; a workbook failure must not lose them
        log.warning("Workbook for %s failed: %s", m, e)


def update_index(out_dir: Path) -> None:
    months = []
    for p in sorted(out_dir.glob("*/manifest.json")):
        man = json.loads(p.read_text())
        months.append({"month": man["month"], "generated_at": man["generated_at"],
                       "complete_sources": [k for k, v in man["sources"].items()
                                            if v.get("status") == "ok"]})
    (out_dir / "index.json").write_text(json.dumps(
        {"schema_version": SCHEMA_VERSION, "latest": months[-1]["month"] if months else None,
         "months": months}, indent=2) + "\n")


def fetch_extras(first: str, last: str, counties: dict, now: datetime) -> tuple[dict, dict, dict]:
    """All monthly_extra sources -> (series, context, statuses)."""
    import monthly_extra as X
    ref = REPO_ROOT / "reference"
    legacy = {k: v["to"] for k, v in json.loads(
        (ref / "legacy_fips.json").read_text())["legacy"].items()}
    districts = json.loads((ref / "county_districts.json").read_text())["districts"]
    district_state = {d: d[:2] for d in districts}
    # Territorial districts with no county in reference/counties.json still
    # count at district / state / national level (DOJ's usao-gu also covers
    # the Northern Mariana Islands).
    district_state.update({"VI": "VI", "GU": "GU", "MP": "MP"})
    series: dict = {}
    statuses: dict = {}
    today = now.astimezone(PACIFIC).date()
    for name, fn in (
            ("city_police", lambda: X.fetch_city_crime(first, last, today=today)),
            ("doj_threat_prosecutions", lambda: X.fetch_doj_threats(first, last, district_state)),
            ("crowd_counting_consortium", lambda: X.fetch_ccc(first, last, legacy)),
            ("uscourts_bankruptcy", lambda: X.fetch_bankruptcy(first, last, legacy,
                                                               set(counties), today=today)),
            ("fdic_failures", lambda: X.fetch_fdic_failures(first, last)),
            ("fbi_crime_data_explorer", lambda: X.fetch_fbi_cde(first, last)),
            ("fbi_agency_sync", lambda: X.load_fbi_sync(first, last))):
        try:
            s, st = fn()
        except Exception as e:  # a broken source must not stop the rollup
            log.exception("Source %s failed", name)
            s, st = {}, {"status": "failed", "error": f"{type(e).__name__}: {e}"[:200]}
        series.update(s)
        statuses[name] = st
    # FBI bank robberies follow the robbery series' completeness: a month
    # withheld for state / national robbery is withheld for bank robbery too.
    for key in [k for k in series if k[3] == "fbi_bank_robbery"]:
        rob = series.get((key[0], key[1], key[2], "fbi_robbery"))
        if rob is not None:
            ser = series[key]
            ser["values"] = {m: v for m, v in ser["values"].items() if m in rob["values"]}
    context: dict = {}
    try:
        ntas, statuses["dhs_ntas"] = X.fetch_ntas(now)
        if ntas:
            context["ntas"] = ntas
    except Exception as e:
        statuses["dhs_ntas"] = {"status": "failed", "error": str(e)[:200]}
    try:
        context["annual"] = X.load_annual_context()
        statuses["annual_context"] = {"status": "ok", "series": sorted(context["annual"])}
    except Exception as e:
        statuses["annual_context"] = {"status": "failed", "error": str(e)[:200]}
    return series, context, statuses


def run(months: list[str], with_econ: bool = True, out_dir: Path | None = None,
        events_dirs=None, now: datetime | None = None, with_extra: bool = True) -> dict:
    out_dir = out_dir or MONTHLY_DIR
    now = now or datetime.now(timezone.utc)
    current = now.astimezone(PACIFIC).strftime("%Y-%m")
    bad = [m for m in months if m >= current]
    if bad:
        raise SystemExit(f"Not a complete month yet: {bad}")
    events_dirs = events_dirs or [event_log.EVENTS_DIR, event_log.HISTORY_DIR]
    counties = {c["fips"]: c for c in load_counties()}
    rows = load_incidents(events_dirs)
    coverages = [event_log.load_coverage(Path(d)) for d in events_dirs]
    span = sorted({month_add(m, -k) for m in months for k in range(BASELINE_MONTHS + 3)})
    coverage = coverage_by_month(coverages, span)

    econ: dict = {}
    sources: dict = {}
    if with_econ:
        import monthly_sources as S
        econ["national"], sources["fred_national"] = S.fetch_national()
        econ["state"], sources["fred_state_unemployment"] = S.fetch_state_unemployment()
        end_year = int(max(months)[:4])
        econ["county"], sources["bls_county_unemployment"] = S.fetch_county_unemployment(
            sorted(counties), end_year)
    else:
        sources["economic"] = {"status": "skipped", "reason": "--no-econ"}

    extra, context = {}, {}
    if with_extra:
        first = month_add(min(months), -(BASELINE_MONTHS + 2))
        extra, context, extra_status = fetch_extras(first, max(months), counties, now)
        sources.update(extra_status)
    else:
        sources["extra_sources"] = {"status": "skipped", "reason": "--no-extra"}

    unknown = sorted({f for r in rows for f in r.get("counties") or [] if f not in counties})
    summary = {}
    for m in months:
        tables = rollup_month(m, rows, coverage, counties, econ, extra, context)
        month_rows = [r for r in rows if (r.get("date") or "")[:7] == m]
        cov_m = {c: coverage[c].get(m, 0.0) for c in GDELT_CATEGORIES}
        manifest = {
            "schema_version": SCHEMA_VERSION,
            "month": m,
            "month_bounds_utc": [x.isoformat() for x in month_bounds_utc(m)],
            "generated_at": now.isoformat(timespec="seconds"),
            "code_commit": os.environ.get("GITHUB_SHA"),
            "sources": {**sources, "incident_log": {
                "status": "ok" if any(cov_m.values()) else "no_coverage",
                "incidents": len(month_rows),
                "unverified": sum(1 for r in month_rows if r.get("llm_verified") is False),
                "legacy_unknown_verification": sum(
                    1 for r in month_rows if r.get("llm_verified") is None),
                "state_level_only": sum(1 for r in month_rows if not r.get("counties")),
                "by_source": _count(month_rows, "source"),
                "by_category": _count(month_rows, "category"),
            }},
            "coverage_ratio": cov_m,
            "unknown_county_codes": unknown[:50],
            "thresholds": {
                "min_coverage": MIN_COVERAGE, "baseline_months": BASELINE_MONTHS,
                "min_baseline_months": MIN_BASELINE_MONTHS, "flag_z": FLAG_Z,
                "flag_min_count": FLAG_MIN_COUNT, "outlook_z": OUTLOOK_Z,
                "outlook_min_count": OUTLOOK_MIN_COUNT,
                "unemployment_shift_pts": UNEMPLOYMENT_SHIFT,
                "stress_index_high": STRESS_INDEX_HIGH, "stress_index_low": STRESS_INDEX_LOW,
                "likelihood_scale": [{"annual_rate_at_least": round(t, 4), "score": s, "label": lab}
                                     for t, s, lab in LIKELIHOOD_SCALE],
            },
            "rows": {k: len(v) for k, v in tables.items()},
        }
        write_month(m, tables, manifest, out_dir)
        summary[m] = {"rows": manifest["rows"], "coverage_ratio": cov_m,
                      "incidents": len(month_rows)}
        log.info("Month %s: %s", m, manifest["rows"])
    update_index(out_dir)
    return {"months": summary, "sources": {k: v.get("status") for k, v in sources.items()}}


def _count(rows, key):
    out: dict = {}
    for r in rows:
        out[r.get(key)] = out.get(r.get(key), 0) + 1
    return out


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--months", nargs="*", help="YYYY-MM (default: two latest complete months)")
    p.add_argument("--no-econ", action="store_true", help="skip FRED and BLS")
    p.add_argument("--no-extra", action="store_true",
                   help="skip city police, DOJ, CCC, U.S. Courts, FDIC, NTAS, annual context")
    args = p.parse_args(argv)
    months = args.months or latest_complete_months(datetime.now(timezone.utc))
    for m in months:
        try:
            datetime.strptime(m, "%Y-%m")
        except ValueError:
            p.error(f"bad month {m!r}")
    result = run(sorted(set(months)), with_econ=not args.no_econ, with_extra=not args.no_extra)
    text = json.dumps(result, indent=2)
    print(text)
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a") as f:
            f.write("```json\n" + text + "\n```\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
