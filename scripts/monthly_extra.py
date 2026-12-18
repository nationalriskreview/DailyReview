"""Additional public sources for the monthly rollup.

Every fetch_* function returns (series, status):
  series: {(level, geo_id, category, measure): Series}
  status: {"status": ok | partial | failed | skipped, ... detail}
A Series is a dict with "values" ({YYYY-MM: number}), "unit", "source",
"count_like" (trend statistics treat it as a count), optionally "period"
({YYYY-MM: label}) and "outlook" (rate it in outlook.csv).

Sources
  City police (reference/city_crime_sources.json; Socrata)  -> police_reported_crime, county
  DOJ press releases on threat prosecutions                   -> threat_prosecutions, district / state / national
  Crowd Counting Consortium (Harvard Dataverse, CC0)          -> protest (ccc_*), county / state / national
  U.S. Courts Table F-5A, bankruptcy filings by county        -> economic_stress, county / state / national
  FDIC failed banks                                           -> economic_stress, state / national
  DHS National Terrorism Advisory System                      -> terrorism_advisory, national
  reference/annual_context.json (FBI active shooter, BLS CFOI)-> workplace_violence (annual), national
"""

from __future__ import annotations

import csv
import html
import io
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

REPO = Path(__file__).resolve().parent.parent
REFERENCE = REPO / "reference"
USER_AGENT = os.environ.get(
    "USER_AGENT", "DailyReview (https://github.com/nationalriskreview/DailyReview)")
HTTP_TIMEOUT = 120
EASTERN = ZoneInfo("America/New_York")

_STATE_FIPS = {
    "01": "AL", "02": "AK", "04": "AZ", "05": "AR", "06": "CA", "08": "CO", "09": "CT",
    "10": "DE", "11": "DC", "12": "FL", "13": "GA", "15": "HI", "16": "ID", "17": "IL",
    "18": "IN", "19": "IA", "20": "KS", "21": "KY", "22": "LA", "23": "ME", "24": "MD",
    "25": "MA", "26": "MI", "27": "MN", "28": "MS", "29": "MO", "30": "MT", "31": "NE",
    "32": "NV", "33": "NH", "34": "NJ", "35": "NM", "36": "NY", "37": "NC", "38": "ND",
    "39": "OH", "40": "OK", "41": "OR", "42": "PA", "44": "RI", "45": "SC", "46": "SD",
    "47": "TN", "48": "TX", "49": "UT", "50": "VT", "51": "VA", "53": "WA", "54": "WV",
    "55": "WI", "56": "WY", "72": "PR", "78": "VI", "66": "GU", "69": "MP", "60": "AS",
}


class SourceError(Exception):
    pass


def _get(url: str, headers: dict | None = None, data: bytes | None = None,
         attempts: int = 3) -> bytes:
    h = {"User-Agent": USER_AGENT, **(headers or {})}
    last = None
    for attempt in range(attempts):
        try:
            req = urllib.request.Request(url, headers=h, data=data)
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            last = e
            if e.code < 500 and e.code != 429:
                break
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = e
        time.sleep(5 * (attempt + 1))
    raise SourceError(f"{url[:120]}: {last}")


def month_add(m: str, k: int) -> str:
    y, mo = int(m[:4]), int(m[5:7]) - 1 + k
    return f"{y + mo // 12:04d}-{mo % 12 + 1:02d}"


def months_between(first: str, last: str) -> list[str]:
    out, m = [], first
    while m <= last:
        out.append(m)
        m = month_add(m, 1)
    return out


def last_day(m: str) -> date:
    n = month_add(m, 1)
    return date(int(n[:4]), int(n[5:7]), 1) - timedelta(days=1)


def _series(values: dict, unit: str, source: str, count_like: bool = True,
            outlook: bool = False, period: dict | None = None, url: str = "") -> dict:
    s = {"values": dict(values), "unit": unit, "source": source,
         "count_like": count_like, "outlook": outlook}
    if period:
        s["period"] = period
    if url:
        s["url"] = url
    return s


def _status(ok: int, total: int, errors: dict, **extra) -> dict:
    st = "failed" if ok == 0 else ("partial" if errors or ok < total else "ok")
    out = {"status": st, "ok": ok, "total": total, **extra}
    if errors:
        out["errors"] = dict(list(errors.items())[:10])
    return out


# ---------------------------------------------------------------------------
# City police (Socrata)
# ---------------------------------------------------------------------------

POLICE_CATEGORY = "police_reported_crime"


def _soql(url: str, query: str) -> list[dict]:
    qs = urllib.parse.urlencode({"$query": query})
    headers = {}
    if tok := os.environ.get("SOCRATA_APP_TOKEN"):
        headers["X-App-Token"] = tok
    try:
        return json.loads(_get(f"{url}?{qs}", headers))
    except json.JSONDecodeError as e:
        raise SourceError(f"{url}: non-JSON response ({e})") from e


def _ts(d: date) -> str:
    return d.isoformat() + "T00:00:00"


def fetch_city_crime(first_month: str, last_month: str,
                     today: date | None = None) -> tuple[dict, dict]:
    """Monthly police-reported counts per county for each configured city.

    A month is reported only if every dataset that covers it has records on
    or after the month's last day (no zero for 'not yet published').
    """
    today = today or datetime.now(timezone.utc).date()
    cfg = json.loads((REFERENCE / "city_crime_sources.json").read_text())["sources"]
    series: dict = {}
    errors: dict = {}
    detail: dict = {}
    ok = 0
    for src in cfg:
        try:
            got = _fetch_city(src, first_month, last_month, today)
        except Exception as e:  # one city failing must not lose the others
            errors[src["id"]] = str(e)[:200]
            log.warning("City crime %s failed: %s", src["id"], e)
            continue
        ok += 1
        detail[src["id"]] = got["detail"]
        for (fips, measure), vals in got["values"].items():
            series[("county", fips, POLICE_CATEGORY, f"police_{measure}")] = _series(
                vals, "count", f"{src['name']} ({src['jurisdiction']})",
                outlook=True, url=src["page"])
    return series, _status(ok, len(cfg), errors, cities=detail)


_MONTH_NAMES = {n: i for i, n in enumerate(
    ("january february march april may june july august september october "
     "november december").split(), 1)}


def _fetch_city(src: dict, first_month: str, last_month: str, today: date) -> dict:
    """Text-dated datasets (`date_type: text`, ISO strings such as Dallas'
    date1) are bounded with date-only string comparisons and grouped by their
    year / month-name columns instead of date_trunc_ym."""
    df = src["date_field"]
    group = src.get("group_field")
    text_dates = src.get("date_type") == "text"
    bound = (lambda d: d.isoformat()) if text_dates else _ts
    values: dict[tuple[str, str], dict[str, float]] = defaultdict(dict)
    complete: set[str] | None = None
    through = []
    for ds in src["datasets"]:
        ds_from = max(first_month, ds.get("from", "0000-00")[:7])
        ds_until = ds.get("until")  # exclusive date
        last = last_month if not ds_until else min(last_month, month_add(ds_until[:7], -1))
        if ds_from > last:
            continue
        upper = f"{today.isoformat()} 23:59:59" if text_dates else _ts(today + timedelta(days=1))
        latest_rows = _soql(ds["url"], f"SELECT max({df}) AS latest WHERE {df} < '{upper}'")
        latest = (latest_rows[0].get("latest") or "")[:10] if latest_rows else ""
        if not latest:
            raise SourceError(f"{ds['url']}: no dates")
        through.append(latest)
        latest_d = date.fromisoformat(latest)
        covered = {m for m in months_between(ds_from, last) if last_day(m) <= latest_d}
        complete = covered if complete is None else complete | covered
        start, end = date.fromisoformat(ds_from + "-01"), last_day(last) + timedelta(days=1)
        for measure, cond in src["measures"].items():
            if text_dates:
                sel = f"{src['year_field']} AS y, {src['month_field']} AS mo, {src['count']} AS n"
                grp = "y, mo"
            else:
                sel = f"date_trunc_ym({df}) AS m, {src['count']} AS n"
                grp = "m"
            if group:
                sel += f", {group} AS g"
                grp += ", g"
            q = (f"SELECT {sel} WHERE {df} >= '{bound(start)}' AND {df} < '{bound(end)}' "
                 f"AND ({cond}) GROUP BY {grp} LIMIT 50000")
            for r in _soql(ds["url"], q):
                if text_dates:
                    mo = _MONTH_NAMES.get((r.get("mo") or "").strip().lower())
                    m = f"{int(r['y']):04d}-{mo:02d}" if mo and str(r.get("y", "")).isdigit() else ""
                else:
                    m = (r.get("m") or "")[:7]
                if m not in covered:
                    continue
                fips = src["group_county"].get((r.get("g") or "").upper()) if group else src["county_fips"]
                if not fips:
                    continue
                values[(fips, measure)][m] = values[(fips, measure)].get(m, 0) + float(r.get("n") or 0)
    complete = complete or set()
    counties = set(src["group_county"].values()) if group else {src["county_fips"]}
    for fips in counties:
        for measure in src["measures"]:
            v = values[(fips, measure)]
            for m in complete:
                v.setdefault(m, 0.0)
    return {"values": {k: v for k, v in values.items() if v},
            "detail": {"data_through": max(through) if through else None,
                       "months": len(complete), "measures": sorted(src["measures"])}}


# ---------------------------------------------------------------------------
# DOJ threat prosecutions
# ---------------------------------------------------------------------------

DOJ_API = "https://www.justice.gov/api/v1/press_releases.json"
DOJ_CATEGORY = "threat_prosecutions"
DOJ_TITLE_QUERIES = ("threat", "swatting", "cyberstalk")
DOJ_THREAT = re.compile(r"\bthreat(?:s|en|ened|ening)?\b|\bswatt?(?:ing|ed)\b|\bcyberstalk", re.I)
DOJ_EXCLUDE = re.compile(
    r"\bthreat actors?\b|\binsider threat|\bransomware\b|\bsextort|\bhack(?:er|ers|ing|ed)?\b|"
    r"\bdata breach|\bspecies\b|\bthreat assessment\b", re.I)
DOJ_ONLINE = re.compile(
    r"\bsocial media\b|\bfacebook\b|\binstagram\b|\btiktok\b|\bsnapchat\b|\btwitter\b|"
    r"\bx\.com\b|\breddit\b|\bdiscord\b|\btelegram\b|\byoutube\b|\bonline\b|\binternet\b|"
    r"\be-?mails?\b|\btext messages?\b|\bdirect messages?\b|\blivestream|\bchat\b|\bswatt?(?:ing|ed)\b",
    re.I)
DOJ_EXEC = re.compile(
    r"\b(?:ceo|ceos|chief executive|executives?|company president|founder|chairman|"
    r"board members?|business owners?)\b", re.I)
DOJ_OFFICIALS = re.compile(
    r"\b(?:judges?|justices?|members? of congress|congress(?:man|woman)|senators?|"
    r"representatives?|president|governor|mayor|election (?:officials?|workers?)|"
    r"federal (?:officials?|employees?|agents?|officers?)|prosecutors?|police officers?|"
    r"law enforcement)\b", re.I)
DOJ_FINANCIAL = re.compile(r"\b(?:banks?|credit unions?|financial institutions?)\b", re.I)
DOJ_NEW_CASE = re.compile(r"\b(?:charged|charges|indicted|indictment|arrested|arrest|complaint|accused)\b", re.I)
DOJ_LATER_STAGE = re.compile(r"\b(?:sentenced|pleads?|pleaded|convicted|guilty|verdict)\b", re.I)
DOJ_SLUG = re.compile(r"justice\.gov/usao-([a-z]+)/")


def doj_district(url: str) -> str | None:
    """usao-wdtx -> TXW, usao-dco -> CO, usao-dc -> DC; None for Main Justice."""
    m = DOJ_SLUG.search(url or "")
    if not m:
        return None
    s = m.group(1)
    if len(s) == 4 and s[0] in "nsewcm" and s[1] == "d":
        return s[2:].upper() + s[0].upper()
    if len(s) == 3 and s[0] == "d":
        return s[1:].upper()
    if len(s) == 2:
        return s.upper()
    return None


# Standard closing paragraphs (office links, social accounts, program
# descriptions) that mention "online", "Internet", "X", etc. regardless of
# the case. Sentences matching these are dropped before channel detection.
DOJ_BOILERPLATE = re.compile(
    r"https?://|www\.|justice\.gov|formerly known as|follow (?:us|the)|available online|"
    r"project safe childhood|tips\.fbi\.gov|ic3\.gov|for more information|"
    r"additional information about|is part of|nationwide initiative|elder justice|"
    r"report (?:it|tips|information)|hotline", re.I)


def case_text(body: str) -> str:
    """Release body without boilerplate sentences."""
    sentences = re.split(r"(?<=[.!?])\s+", body)
    return " ".join(x for x in sentences if not DOJ_BOILERPLATE.search(x))


def _strip(htmltext: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", htmltext or ""))).strip()


def classify_doj(rel: dict) -> dict | None:
    """Release -> flags, or None if it isn't a threat-prosecution release."""
    title = _strip(rel.get("title", ""))
    teaser = _strip(rel.get("teaser", ""))
    body = _strip(rel.get("body", ""))
    if not DOJ_THREAT.search(title) or DOJ_EXCLUDE.search(f"{title} {teaser}"):
        return None
    head = f"{title} {teaser}"
    return {
        "online": bool(DOJ_ONLINE.search(f"{head} {case_text(body)[:6000]}")),
        "executive": bool(DOJ_EXEC.search(head)),
        "officials": bool(DOJ_OFFICIALS.search(head)),
        "financial": bool(DOJ_FINANCIAL.search(head)),
        "new_case": bool(DOJ_NEW_CASE.search(title)) and not DOJ_LATER_STAGE.search(title),
    }


def _doj_date(rel: dict) -> date | None:
    try:
        return datetime.fromtimestamp(int(rel.get("date")), tz=timezone.utc).astimezone(EASTERN).date()
    except (TypeError, ValueError):
        return None


def fetch_doj_threats(first_month: str, last_month: str,
                      district_state: dict[str, str]) -> tuple[dict, dict]:
    start = date.fromisoformat(first_month + "-01")
    end = last_day(last_month)
    releases: dict[str, dict] = {}
    errors = {}
    for term in DOJ_TITLE_QUERIES:
        page = 0
        while True:
            qs = urllib.parse.urlencode({"pagesize": 50, "page": page, "sort": "date",
                                         "direction": "DESC", "parameters[title]": term})
            try:
                d = json.loads(_get(f"{DOJ_API}?{qs}"))
            except (SourceError, json.JSONDecodeError) as e:
                errors[term] = str(e)[:200]
                break
            results = d.get("results") or []
            if not results:
                break
            oldest = None
            for r in results:
                dt = _doj_date(r)
                oldest = dt if oldest is None or (dt and dt < oldest) else oldest
                if dt and start <= dt <= end:
                    releases[r.get("uuid") or r.get("url")] = r
            if oldest is not None and oldest < start:
                break
            page += 1
            time.sleep(0.5)
    counts: dict[tuple, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    unknown_districts = set()
    flagged = 0
    for r in releases.values():
        f = classify_doj(r)
        if f is None:
            continue
        flagged += 1
        m = _doj_date(r).strftime("%Y-%m")
        dist = doj_district(r.get("url", ""))
        geos = [("national", "US")]
        if dist:
            st = district_state.get(dist)
            if st is None:
                unknown_districts.add(dist)
            else:
                geos += [("district", dist), ("state", st)]
        measures = ["doj_threat_releases"]
        measures += [n for k, n in (("new_case", "doj_threat_new_cases"),
                                    ("online", "doj_online_threat_releases"),
                                    ("executive", "doj_executive_threat_releases"),
                                    ("officials", "doj_official_threat_releases"),
                                    ("financial", "doj_financial_threat_releases")) if f[k]]
        for geo in geos:
            for meas in measures:
                counts[geo + (meas,)][m] += 1
    months = months_between(first_month, last_month)
    series = {}
    for (level, gid, meas), vals in counts.items():
        full = {m: vals.get(m, 0.0) for m in months}
        series[(level, gid, DOJ_CATEGORY, meas)] = _series(
            full, "press releases", "U.S. Department of Justice press releases",
            outlook=(meas == "doj_threat_releases"), url="https://www.justice.gov/news")
    # Every district gets a zero series for the headline measure.
    for dist, st in district_state.items():
        key = ("district", dist, DOJ_CATEGORY, "doj_threat_releases")
        if key not in series:
            series[key] = _series({m: 0.0 for m in months}, "press releases",
                                  "U.S. Department of Justice press releases",
                                  outlook=True, url="https://www.justice.gov/news")
    status = _status(len(DOJ_TITLE_QUERIES) - len(errors), len(DOJ_TITLE_QUERIES), errors,
                     releases_scanned=len(releases), threat_releases=flagged,
                     unknown_districts=sorted(unknown_districts))
    return series, status


# ---------------------------------------------------------------------------
# Crowd Counting Consortium (protests)
# ---------------------------------------------------------------------------

DATAVERSE = "https://dataverse.harvard.edu/api"
CCC_DATASETS = (  # (DOI, file name, first month, last month or None)
    ("doi:10.7910/DVN/9MMYDI", "ccc_compiled_20212024.tab", "2021-01", "2024-12"),
    ("doi:10.7910/DVN/RI9JFU", "ccc-phase3-public.csv", "2025-01", None),
)
CCC_FINANCIAL = re.compile(
    r"\b(?:banks?|banking|credit unions?|financial institutions?|wall street|wells fargo|"
    r"jpmorgan|chase bank|bank of america|citibank|citigroup|goldman sachs|morgan stanley|"
    r"blackrock|lenders?|mortgage)\b", re.I)


def _flag(v) -> bool:
    return str(v).strip() in ("1", "1.0", "TRUE", "True", "true")


def _num(v) -> float | None:
    try:
        x = float(v)
        return x if x == x else None
    except (TypeError, ValueError):
        return None


def ccc_rows(text: str, delimiter: str):
    """Normalized CCC events from either phase's file."""
    for r in csv.DictReader(io.StringIO(text), delimiter=delimiter):
        d = (r.get("date") or "")[:10]
        fips = (r.get("fips_code") or "").strip().strip('"')
        if len(d) != 10:
            continue
        injuries = any(_flag(r.get(k)) for k in (
            "participant_casualties_any", "police_casualties_any",
            "injuries_crowd_any", "injuries_police_any"))
        text_fields = " ".join(r.get(k) or "" for k in ("targets", "claims_summary", "claims"))
        yield {
            "date": d,
            "fips": fips if len(fips) == 5 and fips.isdigit() else None,
            "state": (r.get("resolved_state") or r.get("state") or "").strip()[:2].upper(),
            "arrests": _flag(r.get("arrests_any")),
            "property_damage": _flag(r.get("property_damage_any")),
            "injuries": injuries,
            "size": _num(r.get("size_mean")),
            "financial": bool(CCC_FINANCIAL.search(text_fields)),
        }


def _dataverse_file(doi: str, filename: str) -> tuple[bytes, dict]:
    meta = json.loads(_get(f"{DATAVERSE}/datasets/:persistentId/?persistentId={doi}"))
    v = meta["data"]["latestVersion"]
    for f in v["files"]:
        df = f["dataFile"]
        if df["filename"] == filename:
            return _get(f"{DATAVERSE}/access/datafile/{df['id']}"), {
                "version": f"{v.get('versionNumber')}.{v.get('versionMinorNumber')}",
                "released": v.get("releaseTime"), "file_id": df["id"]}
    raise SourceError(f"{doi}: file {filename} not found")


def fetch_ccc(first_month: str, last_month: str, legacy: dict[str, str]) -> tuple[dict, dict]:
    counts: dict[tuple, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    errors, meta = {}, {}
    latest = None
    used = 0
    for doi, name, f0, f1 in CCC_DATASETS:
        if (f1 and f1 < first_month) or f0 > last_month:
            continue
        used += 1
        try:
            raw, info = _dataverse_file(doi, name)
        except Exception as e:
            errors[name] = str(e)[:200]
            continue
        meta[name] = info
        text = raw.decode("utf-8", "replace")
        for e in ccc_rows(text, "\t" if name.endswith(".tab") else ","):
            m = e["date"][:7]
            latest = max(latest or e["date"], e["date"])
            if not (first_month <= m <= last_month):
                continue
            fips = legacy.get(e["fips"], e["fips"]) if e["fips"] else None
            geos = [("national", "US")]
            st = _STATE_FIPS.get(fips[:2]) if fips else e["state"]
            if st:
                geos.append(("state", st))
            if fips:
                geos.append(("county", fips))
            for g in geos:
                counts[g + ("ccc_events",)][m] += 1
                for flag, meas in (("arrests", "ccc_events_arrests"),
                                   ("property_damage", "ccc_events_property_damage"),
                                   ("injuries", "ccc_events_injuries"),
                                   ("financial", "ccc_events_financial_target")):
                    if e[flag]:
                        counts[g + (meas,)][m] += 1
                if e["size"]:
                    counts[g + ("ccc_participants_reported",)][m] += e["size"]
    # Complete months: through the month of the newest event if that event is
    # on its last day; else through the previous month.
    if latest:
        lm = latest[:7]
        through = lm if date.fromisoformat(latest) == last_day(lm) else month_add(lm, -1)
    else:
        through = None
    months = [m for m in months_between(first_month, last_month) if through and m <= through]
    series = {}
    for (level, gid, meas), vals in counts.items():
        full = {m: vals.get(m, 0.0) for m in months}
        series[(level, gid, "protest", meas)] = _series(
            full, "participants" if meas == "ccc_participants_reported" else "events",
            "Crowd Counting Consortium (Harvard Kennedy School / UConn), CC0",
            outlook=(meas == "ccc_events"),
            url="https://ash.harvard.edu/programs/crowd-counting-consortium/")
    return series, _status(used - len(errors), used, errors, data_through=latest,
                           complete_through=through, files=meta)


# ---------------------------------------------------------------------------
# U.S. Courts: bankruptcy filings by county (Table F-5A)
# ---------------------------------------------------------------------------

# Each quarter's table page links its Excel file; the file's folder varies by
# quarter (data_tables/, 2025-01/, document/), so the link is read from the page.
F5A_PAGE = "https://www.uscourts.gov/data-news/data-tables/{yyyy}/{mm}/{dd}/bankruptcy-filings/f-5a"
F5A_LINK = re.compile(r'href="([^"]*bf_f5a_[0-9]{4}\.[0-9]{4}\.xlsx)"')
QUARTER_ENDS = ("0331", "0630", "0930", "1231")
# U.S. Courts publishes a quarter's tables roughly 6-10 weeks after it ends;
# a quarter not yet published within this many days is not counted missing.
F5A_PUBLICATION_DAYS = 100


def quarter_ends(first_month: str, last_month: str) -> list[date]:
    out = []
    for y in range(int(first_month[:4]), int(last_month[:4]) + 1):
        for q in QUARTER_ENDS:
            d = date(y, int(q[:2]), int(q[2:]))
            if first_month <= d.strftime("%Y-%m") <= last_month:
                out.append(d)
    return out


def parse_f5a(xlsx: bytes) -> dict[str, tuple[float, float, float]]:
    """{county code: (total, business, nonbusiness)} summed over districts."""
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(xlsx), read_only=True, data_only=True)
    ws = wb.worksheets[0]
    out: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])

    def n(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return 0.0
    for row in ws.iter_rows(values_only=True):
        if len(row) < 13 or row[1] is None:
            continue
        code = str(row[1]).strip().rstrip("*").strip()
        if not (len(code) == 5 and code.isdigit()):
            continue
        acc = out[code]
        acc[0] += n(row[2])
        acc[1] += n(row[7])
        acc[2] += n(row[12])
    return {k: tuple(v) for k, v in out.items()}


def fetch_bankruptcy(first_month: str, last_month: str, legacy: dict[str, str],
                     known_fips: set[str], today: date | None = None) -> tuple[dict, dict]:
    today = today or datetime.now(timezone.utc).date()
    vals: dict[tuple, dict[str, float]] = defaultdict(dict)
    period: dict[str, str] = {}
    got, missing, pending, unknown = [], [], [], set()
    errors: dict = {}
    for qe in quarter_ends(first_month, last_month):
        if qe >= today:
            continue
        page = F5A_PAGE.format(yyyy=qe.year, mm=qe.strftime("%m"), dd=qe.strftime("%d"))
        try:
            link = F5A_LINK.search(_get(page, attempts=2).decode("utf-8", "replace"))
            if not link:
                raise SourceError(f"{page}: no xlsx link")
            xlsx = _get(urllib.parse.urljoin(page, link.group(1)), attempts=2)
        except SourceError as e:
            overdue = (today - qe).days > F5A_PUBLICATION_DAYS
            (missing if overdue else pending).append(qe.isoformat())
            log.info("F-5A %s not available: %s", qe, str(e)[:120])
            continue
        try:
            data = parse_f5a(xlsx)
        except Exception as e:  # a published table we can't read is an error, not "missing"
            errors[qe.isoformat()] = f"{type(e).__name__}: {e}"[:200]
            log.error("F-5A %s could not be parsed: %s", qe, e)
            continue
        m = qe.strftime("%Y-%m")
        got.append(qe.isoformat())
        period[m] = f"12 months to {qe.isoformat()}"
        agg: dict[tuple, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
        for code, t in data.items():
            fips = legacy.get(code, code)
            if fips not in known_fips:
                unknown.add(code)
            geos = [("national", "US")]
            if st := _STATE_FIPS.get(fips[:2]):
                geos.append(("state", st))
            if fips in known_fips:
                geos.append(("county", fips))
            for g in geos:
                for i in range(3):
                    agg[g][i] += t[i]
        for g, (tot, bus, non) in agg.items():
            vals[g + ("bankruptcy_filings_12m",)][m] = tot
            vals[g + ("bankruptcy_business_12m",)][m] = bus
            vals[g + ("bankruptcy_nonbusiness_12m",)][m] = non
    series = {}
    for (level, gid, meas), v in vals.items():
        series[(level, gid, "economic_stress", meas)] = _series(
            v, "filings (12 months)", "U.S. Courts Table F-5A (bankruptcy filings by county)",
            count_like=False, period=period,
            url="https://www.uscourts.gov/data-news/reports/statistical-reports/bankruptcy-filings-statistics")
    # Unknown codes are territories (66xxx Guam, 69xxx N. Mariana Is., 78xxx
    # Virgin Islands) and U.S. Courts' 88888/99999 (county unknown); they count
    # in the national total only.
    status = _status(len(got), len(got) + len(missing) + len(errors), errors, quarters=got,
                     missing=missing, not_yet_published=pending,
                     unknown_county_codes=sorted(unknown)[:30])
    if not got:
        status["status"] = "failed"
    return series, status


# ---------------------------------------------------------------------------
# FDIC failed banks
# ---------------------------------------------------------------------------

FDIC_FAILURES = "https://api.fdic.gov/banks/failures"


def fetch_fdic_failures(first_month: str, last_month: str) -> tuple[dict, dict]:
    qs = urllib.parse.urlencode({"fields": "FAILDATE,PSTALP,QBFASSET,NAME,CITYST",
                                 "limit": 10000, "format": "json"})
    try:
        d = json.loads(_get(f"{FDIC_FAILURES}?{qs}"))
    except Exception as e:
        return {}, {"status": "failed", "error": str(e)[:200]}
    counts: dict[tuple, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    recent = []
    for rec in d.get("data", []):
        x = rec.get("data", {})
        try:
            fd = datetime.strptime(x.get("FAILDATE", ""), "%m/%d/%Y").date()
        except ValueError:
            continue
        m = fd.strftime("%Y-%m")
        if not (first_month <= m <= last_month):
            continue
        assets = float(x.get("QBFASSET") or 0)
        recent.append({"date": fd.isoformat(), "name": x.get("NAME"), "city": x.get("CITYST")})
        for g in (("national", "US"), ("state", (x.get("PSTALP") or "").upper())):
            if not g[1]:
                continue
            counts[g + ("bank_failures",)][m] += 1
            counts[g + ("bank_failure_assets_thousands",)][m] += assets
    months = months_between(first_month, last_month)
    series = {}
    for key in list(counts) + [("national", "US", "bank_failures"),
                               ("national", "US", "bank_failure_assets_thousands")]:
        vals = counts.get(key, {})
        level, gid, meas = key
        series[(level, gid, "economic_stress", meas)] = _series(
            {m: vals.get(m, 0.0) for m in months},
            "banks" if meas == "bank_failures" else "USD thousands (total assets)",
            "FDIC failed bank list", url="https://www.fdic.gov/bank-failures/failed-bank-list")
    return series, {"status": "ok", "failures_in_window": len(recent),
                    "failures": sorted(recent, key=lambda r: r["date"])[-10:]}


# ---------------------------------------------------------------------------
# DHS NTAS
# ---------------------------------------------------------------------------

NTAS_FEED = "https://www.dhs.gov/ntas/1.1/feed.xml"


def fetch_ntas(now: datetime | None = None) -> tuple[dict, dict]:
    """Current NTAS bulletins/alerts (the feed lists only active ones)."""
    now = now or datetime.now(timezone.utc)
    try:
        root = ET.fromstring(_get(NTAS_FEED))
    except Exception as e:
        return {}, {"status": "failed", "error": str(e)[:200]}
    alerts = []
    for a in root.iter():
        if a.tag.lower().endswith("alert") and a is not root:
            alerts.append({k: (a.get(k) or "") for k in ("type", "start", "end", "href")}
                          | {"summary": (a.findtext("summary") or "").strip()[:300]})
    as_of = now.date().isoformat()
    return {"as_of": as_of, "active": len(alerts)}, {
        "status": "ok", "as_of": as_of, "active_alerts": len(alerts), "alerts": alerts}


# ---------------------------------------------------------------------------
# Annual context
# ---------------------------------------------------------------------------

def load_annual_context() -> dict:
    return json.loads((REFERENCE / "annual_context.json").read_text())["series"]


# ---------------------------------------------------------------------------
# FBI Crime Data Explorer (monthly, national / state / agency)
# ---------------------------------------------------------------------------

CDE_API = "https://api.usa.gov/crime/fbi/cde"
CDE_OFFENSES = {  # CDE offense slug -> measure
    "robbery": "fbi_robbery",
    "aggravated-assault": "fbi_aggravated_assault",
    "homicide": "fbi_homicide",
    "violent-crime": "fbi_violent_crime",
}
CDE_MIN_COVERAGE = 85.0       # % of population covered by reporting agencies
CDE_MIN_YOY_RATIO = 0.5       # below half of the same month a year earlier: withheld
CDE_MIN_YOY_BASE = 20         # ... when that month had at least this many
CDE_PROVISIONAL_MONTHS = 6    # months before the FBI's latest data date
CDE_DELAY_SEC = 0.4
CDE_PAGE = "https://cde.ucr.cjis.gov/LATEST/webapp/#/pages/explorer/crime/crime-trend"
STATE_NAMES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois",
    "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
    "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
    "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York",
    "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon",
    "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota",
    "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia",
    "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
}


class RateLimited(SourceError):
    pass


def _cde(path: str, params: dict, key: str) -> dict:
    qs = urllib.parse.urlencode({**params, "API_KEY": key})
    try:
        d = json.loads(_get(f"{CDE_API}/{path}?{qs}", attempts=2))
    except json.JSONDecodeError as e:
        raise SourceError(f"{path}: non-JSON ({e})") from e
    err = (d.get("error") or {}) if isinstance(d, dict) else {}
    if err:
        if err.get("code") == "OVER_RATE_LIMIT":
            raise RateLimited(f"{path}: rate limited")
        raise SourceError(f"{path}: {err.get('code')}: {err.get('message', '')[:120]}")
    time.sleep(CDE_DELAY_SEC)
    return d


def _ym(mm_yyyy: str) -> str:
    """'09-2026' -> '2026-09'."""
    return f"{mm_yyyy[3:7]}-{mm_yyyy[0:2]}"


def _cde_series(d: dict, name: str) -> tuple[dict, dict, dict]:
    """(counts, coverage %, participated population) for `name` (e.g.
    'Illinois', 'United States', "Cook County Sheriff's Office")."""
    act = ((d.get("offenses") or {}).get("actuals") or {}).get(f"{name} Offenses") or {}
    cov = ((d.get("tooltips") or {}).get("Percent of Population Coverage") or {}).get(name) or {}
    part = ((d.get("populations") or {}).get("participated_population") or {}).get(name) or {}
    return ({_ym(k): float(v) for k, v in act.items() if v is not None},
            {_ym(k): float(v) for k, v in cov.items() if v is not None},
            {_ym(k): float(v) for k, v in part.items() if v is not None})


def cde_completeness(counts: dict, coverage: dict, participated: dict, months: list[str],
                     is_agency: bool) -> tuple[dict, dict]:
    """Apply the completeness rules; -> (reported values, {month: reason
    withheld}). Rules: coverage >= CDE_MIN_COVERAGE (state/national); the
    agency participated that month (agency); and not below CDE_MIN_YOY_RATIO
    of the same month a year earlier when that was >= CDE_MIN_YOY_BASE."""
    out, withheld = {}, {}
    for m in months:
        if m not in counts:
            continue
        v = counts[m]
        if is_agency:
            if not participated.get(m):
                withheld[m] = "agency did not report"
                continue
        elif coverage.get(m, 0.0) < CDE_MIN_COVERAGE:
            withheld[m] = f"coverage {coverage.get(m, 0.0):.0f}% < {CDE_MIN_COVERAGE:.0f}%"
            continue
        prior = counts.get(month_add(m, -12))
        if prior is not None and prior >= CDE_MIN_YOY_BASE and v < CDE_MIN_YOY_RATIO * prior:
            withheld[m] = f"{v:g} is under half of {prior:g} a year earlier (likely incomplete reporting)"
            continue
        out[m] = v
    return out, withheld


def _norm_agency(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", name.lower().replace("'", "")).strip()


def fetch_fbi_cde(first_month: str, last_month: str, api_key: str | None = None) -> tuple[dict, dict]:
    """National and state monthly offense counts (all reporting agencies,
    summed by the FBI), with coverage and completeness rules."""
    api_key = api_key if api_key is not None else os.environ.get("DATADOTGOV_API_KEY", "")
    if not api_key:
        return {}, {"status": "skipped_no_auth",
                    "reason": "DATADOTGOV_API_KEY not set (free key: https://api.data.gov/signup/)"}
    # Fetch one extra year so the year-over-year completeness rule applies
    # to the first months of the window.
    fetch_from = month_add(first_month, -12)
    params = {"from": f"{fetch_from[5:7]}-{fetch_from[:4]}", "to": f"{last_month[5:7]}-{last_month[:4]}"}
    months = months_between(first_month, last_month)
    series: dict = {}
    errors: dict = {}
    withheld_log: dict = {}
    max_dates = set()
    requests_made = 0
    rate_limited = False

    def provisional_label(m: str) -> str:
        return f"{m} (provisional)" if latest and m > month_add(latest, -CDE_PROVISIONAL_MONTHS) else m

    latest = None
    plan = [("national", "US", "summarized/national/{off}", "United States")]
    plan += [("state", st, f"summarized/state/{st}/{{off}}", name) for st, name in STATE_NAMES.items()]
    raw: dict = {}
    for level, gid, path, name in plan:
        for off in CDE_OFFENSES:
            if rate_limited:
                break
            try:
                d = _cde(path.format(off=off), params, api_key)
                requests_made += 1
            except RateLimited as e:
                rate_limited = True
                errors["rate_limit"] = str(e)
                break
            except Exception as e:
                errors[f"{gid}/{off}"] = str(e)[:150]
                continue
            md = ((d.get("cde_properties") or {}).get("max_data_date") or {}).get("UCR")
            if md:
                max_dates.add(md)
            raw[(level, gid, off)] = (_cde_series(d, name), False)
            if level == "national":
                cov = _cde_series(d, name)[1]
                raw[(level, gid, "_coverage")] = cov
    if max_dates:
        latest = max(_ym(x) for x in max_dates)

    # Agencies are fetched by the hourly FBI agency sync (scripts/fbi_sync.py);
    # see load_fbi_sync.

    for key, val in raw.items():
        if key[2] == "_coverage":
            continue
        (counts, cov, part), is_agency = val
        level, gid, off = key[0], key[1], key[2]
        values, withheld = cde_completeness(counts, cov, part, months, is_agency)
        if withheld:
            withheld_log[f"{level}/{gid}/{off}"] = withheld
        src = "FBI Crime Data Explorer"
        series[(level, gid, "police_reported_crime", CDE_OFFENSES[off])] = _series(
            values, "offenses", src, outlook=True,
            period={m: provisional_label(m) for m in values}, url=CDE_PAGE)
        if level != "county" and off == "robbery":
            series[(level, gid, "police_reported_crime", "fbi_reporting_coverage_pct")] = _series(
                {m: cov[m] for m in months if m in cov}, "% of population covered",
                "FBI Crime Data Explorer", count_like=False,
                period={m: provisional_label(m) for m in months if m in cov}, url=CDE_PAGE)
    status = "failed" if not series else ("partial" if errors else "ok")
    return series, {"status": status, "requests": requests_made, "rate_limited": rate_limited,
                    "max_data_date": latest,
                    "withheld_months": {k: v for k, v in list(withheld_log.items())[:40]},
                    "withheld_series": len(withheld_log),
                    **({"errors": dict(list(errors.items())[:10])} if errors else {})}



# ---------------------------------------------------------------------------
# FBI agency sync output (scripts/fbi_sync.py) -> county series
# ---------------------------------------------------------------------------

FBI_SYNC_DIR = REPO / "data" / "fbi"
SYNC_OFFENSE_MEASURES = {"robbery": "fbi_robbery", "aggravated-assault": "fbi_aggravated_assault",
                         "homicide": "fbi_homicide"}


def _read_rows(p: Path) -> list[dict]:
    try:
        return list(csv.DictReader(io.StringIO(p.read_text())))
    except OSError:
        return []


def load_fbi_sync(first_month: str, last_month: str, sync_dir: Path | None = None) -> tuple[dict, dict]:
    """County totals from the agency sync, plus FBI bank robberies.

    County series (fbi_robbery, fbi_aggravated_assault, fbi_homicide,
    fbi_reporting_coverage_pct): the sum over the county's selected agencies
    that reported that month. Coverage is the population of reporting
    agencies over the population of all selected agencies in the county (by
    CDE's per-agency population). The completeness rules of fetch_fbi_cde
    apply (coverage >= CDE_MIN_COVERAGE; not under half of a year earlier).
    Counties with >= 150,000 people (every local agency selected) are
    complete-county totals; elsewhere only a big city's department is
    selected, and the source says so. An agency serving several counties is
    split among them by its `county_shares` (for a multi-county city, its
    population in each county per the Census; see fbi_sync.county_shares),
    so county figures can carry fractions.

    Bank robberies (fbi_bank_robbery, national and state; and
    fbi_bank_robbery_city_pd for the big-city departments, at their county)
    come from the FBI's robbery-by-location breakdown.
    """
    d = sync_dir or FBI_SYNC_DIR
    state = {}
    try:
        state = json.loads((d / "sync_state.json").read_text())
        selection = json.loads((d / "agencies.json").read_text())["agencies"]
    except (OSError, ValueError, KeyError):
        return {}, {"status": "missing", "reason": "no FBI agency sync data yet"}
    months = months_between(first_month, last_month)
    latest = state.get("max_data_date")

    def label(m: str) -> str:
        return f"{m} (provisional)" if latest and m > month_add(latest, -CDE_PROVISIONAL_MONTHS) else m

    try:
        county_pop = json.loads((REFERENCE / "county_population.json").read_text())["counties"]
    except (OSError, ValueError, KeyError):
        county_pop = {}
    # Distribute each agency's figures over its counties by its shares
    # (a multi-county city's population split; else one county).
    counts: dict[str, dict[str, dict[str, float]]] = defaultdict(
        lambda: {off: defaultdict(float) for off in SYNC_OFFENSE_MEASURES})
    pop_all: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    pop_rep: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    members: dict[str, list[dict]] = defaultdict(list)
    series: dict = {}
    withheld_n = 0
    reported_by_ori: dict[str, dict[str, int]] = {}
    for e in selection:
        shares = e.get("county_shares") or {e["county_fips"]: 1.0}
        rows = _read_rows(d / "agencies" / e["state"] / f"{e['ori']}.csv")
        if not rows:
            continue
        rep: dict[str, int] = {}
        for r in rows:
            m, off = r["month"], r["offense"]
            if off not in SYNC_OFFENSE_MEASURES or m not in months:
                continue
            reported = int(r["reported"] or 0)
            if off == "robbery":
                rep[m] = reported
            for f, sh in shares.items():
                if off == "robbery":
                    pop = float(r["population"] or 0) * sh
                    pop_all[f][m] += pop
                    if reported:
                        pop_rep[f][m] += pop
                if reported:
                    counts[f][off][m] += float(r["count"] or 0) * sh
        reported_by_ori[e["ori"]] = rep
        for f in shares:
            members[f].append(e)
    for fips, ags in members.items():
        coverage = {m: round(100.0 * pop_rep[fips][m] / pop_all[fips][m], 2)
                    for m in months if pop_all[fips].get(m)}
        complete_county = county_pop.get(fips, 0) >= 150_000
        split = sum(1 for e in ags if len(e.get("county_shares") or {}) > 1)
        if complete_county:
            src = f"FBI Crime Data Explorer: all {len(ags)} local agencies in the county"
            if split:
                src += (f", incl. population-apportioned shares of {split} agencies "
                        "serving several counties")
        else:
            src = ("FBI Crime Data Explorer: " + "; ".join(e["name"] for e in ags)
                   + " only (not a county total)")
        for off, meas in SYNC_OFFENSE_MEASURES.items():
            # Months where no agency reported have no count at all.
            raw = {m: round(counts[fips][off].get(m, 0.0), 1) for m in months
                   if pop_rep[fips].get(m)}
            vals, why = cde_completeness(raw, coverage, {}, months, is_agency=False)
            withheld_n += len(why)
            series[("county", fips, "police_reported_crime", meas)] = _series(
                vals, "offenses", src, outlook=True,
                period={m: label(m) for m in vals}, url=CDE_PAGE)
        series[("county", fips, "police_reported_crime", "fbi_reporting_coverage_pct")] = _series(
            coverage, "% of population covered", src, count_like=False,
            period={m: label(m) for m in coverage}, url=CDE_PAGE)

    # Bank robberies.
    bank_rows = _read_rows(d / "bank_robbery.csv")
    for r in bank_rows:
        if r["month"] not in months or r.get("bank_robberies") in (None, ""):
            continue
        level, gid = ("national", "US") if r["geo"] == "US" else ("state", r["geo"])
        key = (level, gid, "police_reported_crime", "fbi_bank_robbery")
        s = series.setdefault(key, {**_series({}, "bank robberies", "FBI Crime Data Explorer "
                                              "(robbery by location: bank)", outlook=True,
                                              url=CDE_PAGE), "period": {}})
        s["values"][r["month"]] = float(r["bank_robberies"])
        s["period"][r["month"]] = label(r["month"])
    sel_by_ori = {e["ori"]: e for e in selection}
    for r in _read_rows(d / "bank_robbery_agency.csv"):
        e = sel_by_ori.get(r["ori"])
        m = r["month"]
        if not e or m not in months or r.get("bank_robberies") in (None, ""):
            continue
        if not reported_by_ori.get(r["ori"], {}).get(m):
            continue  # the department didn't report that month
        key = ("county", e["county_fips"], "police_reported_crime", "fbi_bank_robbery_city_pd")
        s = series.setdefault(key, {**_series({}, "bank robberies",
                                              f"FBI Crime Data Explorer: {e['name']} only",
                                              outlook=True, url=CDE_PAGE), "period": {}})
        s["values"][m] = float(r["bank_robberies"])
        s["period"][m] = label(m)

    complete = state.get("phase") == "done"
    status = {"status": "ok" if complete and not state.get("failed") else "partial",
              "pass_month": state.get("pass_month"), "phase": state.get("phase"),
              "completed_at": state.get("completed_at"), "window": [state.get("window_from"),
                                                                     state.get("window_to")],
              "max_data_date": latest, "agencies_selected": len(selection),
              "counties": len(members), "withheld_county_months": withheld_n,
              "failed_tasks": len(state.get("failed") or []),
              "selection_stats": state.get("selection_stats")}
    if not complete:
        status["note"] = "agency sync pass in progress; county figures may be incomplete"
    return series, status
