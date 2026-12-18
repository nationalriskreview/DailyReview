"""Economic-stress sources for the monthly rollup.

Every connector returns monthly series: {geo_id: {"YYYY-MM": value}} plus a
per-series `period` note where the observation isn't monthly (quarterly
series are reported for every month of their quarter). Each source reports
its own status so one failing source never blocks the others.

National (FRED, keyless CSV download — fred.stlouisfed.org/graph/fredgraph.csv)
  financial_stress_index    STLFSI4    weekly  -> monthly mean (0 = average stress)
  unemployment_rate         UNRATE     monthly, % (seasonally adjusted)
  cpi_inflation_yoy         CPIAUCSL   monthly index -> % change vs 12 months earlier
  consumer_sentiment        UMCSENT    monthly index (U. Michigan)
  initial_jobless_claims    ICSA       weekly  -> monthly mean
  credit_card_delinquency_rate  DRCCLACBS  quarterly, % (all commercial banks)
  consumer_loan_delinquency_rate DRCLACBS  quarterly, %
  mortgage_delinquency_rate DRSFRMACBS quarterly, % (single-family residential)

State (FRED, keyless)
  unemployment_rate         {ST}UR     monthly, % (seasonally adjusted), 50 states + DC + PR

County (BLS Public Data API v2, LAUS)
  unemployment_rate         LAUCN{fips}0000000003  monthly, % (NOT seasonally
                            adjusted: compare year over year, not month to month).
  Needs BLS_API_KEY (free registration: https://data.bls.gov/registrationEngine/):
  ~3,200 series = 65 requests of 50; the keyless limit is 25 requests/day.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import time
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import date

log = logging.getLogger(__name__)

USER_AGENT = os.environ.get(
    "USER_AGENT", "DailyReview (https://github.com/nationalriskreview/DailyReview)")
FRED_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={id}"
FRED_PAGE = "https://fred.stlouisfed.org/series/{id}"
BLS_API = "https://api.bls.gov/publicAPI/v2/timeseries/data/"
BLS_SERIES_PAGE = "https://data.bls.gov/timeseries/{id}"
HTTP_TIMEOUT = 60
BLS_BATCH = 50          # series per request with a key (25 without)
BLS_YEARS = 3           # years of county history requested (with a key: max 20)
# County-equivalents in reference/counties.json for which BLS publishes no
# LAUS estimates; not requested, and not counted as missing.
BLS_UNPUBLISHED = {
    "15005": "Kalawao County, HI: no separate LAUS estimates (included with Maui County)",
}

# measure -> (FRED id, frequency, unit, transform, description)
NATIONAL_SERIES = {
    "financial_stress_index": ("STLFSI4", "weekly", "index", "mean",
                               "St. Louis Fed Financial Stress Index (0 = average)"),
    "unemployment_rate": ("UNRATE", "monthly", "percent", None,
                          "Unemployment rate, seasonally adjusted"),
    "cpi_inflation_yoy": ("CPIAUCSL", "monthly", "percent", "yoy_pct",
                          "CPI-U, % change from 12 months earlier"),
    "consumer_sentiment": ("UMCSENT", "monthly", "index", None,
                           "University of Michigan consumer sentiment"),
    "initial_jobless_claims": ("ICSA", "weekly", "count", "mean",
                               "Initial unemployment claims, weekly average"),
    "credit_card_delinquency_rate": ("DRCCLACBS", "quarterly", "percent", None,
                                     "Credit card delinquency rate, all commercial banks"),
    "consumer_loan_delinquency_rate": ("DRCLACBS", "quarterly", "percent", None,
                                       "Consumer loan delinquency rate, all commercial banks"),
    "mortgage_delinquency_rate": ("DRSFRMACBS", "quarterly", "percent", None,
                                  "Single-family mortgage delinquency rate, all commercial banks"),
}

STATES = ("AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN "
          "MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA PR RI SC SD TN TX UT VT VA "
          "WA WV WI WY").split()


class SourceError(Exception):
    pass


def _get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    last = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            last = e
            if e.code < 500 and e.code != 429:
                break
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = e
        time.sleep(5 * (attempt + 1))
    raise SourceError(f"{url}: {last}")


def parse_fred_csv(text: str) -> dict[str, float]:
    """FRED CSV -> {YYYY-MM-DD: value}; '.' or blank = missing (skipped)."""
    out: dict[str, float] = {}
    rows = csv.reader(io.StringIO(text))
    header = next(rows, None)
    if not header or len(header) < 2:
        raise SourceError("unexpected FRED CSV header")
    for r in rows:
        if len(r) < 2 or r[1] in ("", "."):
            continue
        try:
            out[r[0][:10]] = float(r[1])
        except ValueError:
            continue
    return out


def _month(d: str) -> str:
    return d[:7]


def to_monthly(obs: dict[str, float], frequency: str,
               transform: str | None) -> tuple[dict[str, float], dict[str, str]]:
    """Observations -> ({YYYY-MM: value}, {YYYY-MM: period label}).

    weekly: mean of the weeks dated in the month. quarterly: the quarter's
    value (dated at its first month) for each of its three months, period
    'YYYYQn'. yoy_pct: % change from the same month a year earlier.
    """
    monthly: dict[str, float] = {}
    period: dict[str, str] = {}
    if frequency == "weekly":
        buckets: dict[str, list[float]] = defaultdict(list)
        for d, v in obs.items():
            buckets[_month(d)].append(v)
        monthly = {m: sum(vs) / len(vs) for m, vs in buckets.items()}
        period = {m: f"{m} ({len(buckets[m])} wk)" for m in monthly}
    elif frequency == "quarterly":
        for d, v in obs.items():
            y, mo = int(d[:4]), int(d[5:7])
            q = (mo - 1) // 3 + 1
            for k in range(3):
                m = f"{y:04d}-{(q - 1) * 3 + 1 + k:02d}"
                monthly[m] = v
                period[m] = f"{y}Q{q}"
    else:
        monthly = {_month(d): v for d, v in obs.items()}
        period = {m: m for m in monthly}
    if transform == "yoy_pct":
        out = {}
        for m, v in monthly.items():
            prior = f"{int(m[:4]) - 1:04d}{m[4:]}"
            if prior in monthly and monthly[prior]:
                out[m] = round((v / monthly[prior] - 1) * 100, 3)
        monthly = out
        period = {m: period[m] for m in out}
    return monthly, period


def fetch_fred_series(series_id: str) -> dict[str, float]:
    return parse_fred_csv(_get(FRED_CSV.format(id=series_id)).decode("utf-8", "replace"))


def fetch_national() -> tuple[dict, dict]:
    """-> ({measure: {"series": {m: v}, "period": {m: p}, ...meta}}, status)."""
    out, errors = {}, {}
    for measure, (sid, freq, unit, transform, desc) in NATIONAL_SERIES.items():
        try:
            series, period = to_monthly(fetch_fred_series(sid), freq, transform)
            out[measure] = {"series": series, "period": period, "unit": unit,
                            "source": f"FRED {sid}", "url": FRED_PAGE.format(id=sid),
                            "description": desc, "frequency": freq}
        except SourceError as e:
            errors[measure] = str(e)[:200]
            log.warning("FRED %s (%s) failed: %s", sid, measure, e)
    status = _status(len(out), len(NATIONAL_SERIES), errors)
    status["data_through"] = {m: max(v["series"]) if v["series"] else None
                              for m, v in out.items()}
    return out, status


def fetch_state_unemployment() -> tuple[dict, dict]:
    """-> ({state: {m: rate}}, status)."""
    out, errors = {}, {}
    for st in STATES:
        try:
            series, _ = to_monthly(fetch_fred_series(f"{st}UR"), "monthly", None)
            out[st] = series
        except SourceError as e:
            errors[st] = str(e)[:200]
    status = _status(len(out), len(STATES), errors)
    status["data_through"] = max((max(s) for s in out.values() if s), default=None)
    status["source"] = "FRED {ST}UR (BLS LAUS, seasonally adjusted)"
    return out, status


def bls_county_series_id(fips: str) -> str:
    return f"LAUCN{fips}0000000003"


def parse_bls_response(payload: dict) -> tuple[dict[str, dict[str, float]],
                                                 dict[str, set[str]], list[str]]:
    """BLS API JSON -> ({series_id: {YYYY-MM: value}}, {series_id: preliminary
    months}, messages). Annual averages (M13) and '-' values are skipped."""
    if payload.get("status") != "REQUEST_SUCCEEDED":
        raise SourceError(f"BLS: {payload.get('status')}: {payload.get('message')}")
    values: dict[str, dict[str, float]] = {}
    prelim: dict[str, set[str]] = {}
    for s in (payload.get("Results") or {}).get("series", []):
        sid = s.get("seriesID")
        vals, pre = {}, set()
        for x in s.get("data", []):
            per = x.get("period", "")
            if not (per.startswith("M") and per != "M13"):
                continue
            try:
                v = float(x.get("value"))
            except (TypeError, ValueError):
                continue
            m = f"{x['year']}-{per[1:]}"
            vals[m] = v
            if any((f or {}).get("code") == "P" for f in x.get("footnotes") or []):
                pre.add(m)
        values[sid] = vals
        prelim[sid] = pre
    return values, prelim, [m for m in payload.get("message") or [] if m]


def fetch_county_unemployment(fips_list: list[str], end_year: int,
                              api_key: str | None = None) -> tuple[dict, dict]:
    """-> ({fips: {m: rate}}, status). Skipped without a key unless the list
    fits the keyless allowance (handy for tests and small runs)."""
    api_key = api_key if api_key is not None else os.environ.get("BLS_API_KEY", "")
    not_published = sorted(f for f in fips_list if f in BLS_UNPUBLISHED)
    fips_list = [f for f in fips_list if f not in BLS_UNPUBLISHED]
    batch = BLS_BATCH if api_key else 25
    n_requests = -(-len(fips_list) // batch)
    if not api_key and n_requests > 20:
        return {}, {"status": "skipped_no_auth",
                    "reason": f"BLS_API_KEY not set; {len(fips_list)} counties need "
                              f"{n_requests} requests, over the keyless daily limit"}
    out: dict[str, dict[str, float]] = {}
    preliminary: dict[str, list[str]] = {}
    errors: dict[str, str] = {}
    notes: set[str] = set()
    start_year = end_year - (BLS_YEARS - 1)
    for i in range(0, len(fips_list), batch):
        chunk = fips_list[i:i + batch]
        body = {"seriesid": [bls_county_series_id(f) for f in chunk],
                "startyear": str(start_year), "endyear": str(end_year)}
        if api_key:
            body["registrationkey"] = api_key
        req = urllib.request.Request(
            BLS_API, data=json.dumps(body).encode(), method="POST",
            headers={"Content-Type": "application/json", "User-Agent": USER_AGENT})
        try:
            payload = None
            for attempt in range(3):
                try:
                    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
                        payload = json.loads(r.read())
                    break
                except (urllib.error.URLError, TimeoutError, OSError, ValueError):
                    if attempt == 2:
                        raise
                    time.sleep(5 * (attempt + 1))
            values, prelim, msgs = parse_bls_response(payload)
        except Exception as e:  # one failed batch must not lose the others
            errors[f"batch_{i // batch}"] = str(e)[:200]
            if "threshold" in str(e).lower():
                break  # daily quota spent: later batches would fail too
            continue
        for m in msgs:
            if not m.startswith(("No Data Available", "Series does not exist")):
                notes.add(m[:120])
        for f in chunk:
            sid = bls_county_series_id(f)
            if values.get(sid):
                out[f] = values[sid]
                if prelim.get(sid):
                    preliminary[f] = sorted(prelim[sid])
        time.sleep(0.5)
    status = _status(len(out), len(fips_list), errors)
    status.update({
        "source": "BLS LAUS county unemployment rate (not seasonally adjusted)",
        "data_through": max((max(s) for s in out.values() if s), default=None),
        "counties_without_data": len(fips_list) - len(out),
        "not_published_by_bls": not_published,
        "preliminary_months": sorted({m for ms in preliminary.values() for m in ms}),
    })
    if notes:
        status["notes"] = sorted(notes)[:10]
    return out, status


def _status(n_ok: int, n_total: int, errors: dict) -> dict:
    if n_ok == 0:
        st = "failed"
    elif errors or n_ok < n_total:
        st = "partial"
    else:
        st = "ok"
    out = {"status": st, "ok": n_ok, "total": n_total}
    if errors:
        out["errors"] = dict(list(errors.items())[:10])
    return out
