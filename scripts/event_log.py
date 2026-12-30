"""Permanent incident log and collection coverage for the GDELT categories.

Monthly threat reporting needs counts over time, which the daily snapshots
(today.json / archive) can't give reliably: they are keyed by run, overlap or
leave gaps between runs, and fan one article out to every county it names.
This module keeps instead:

data/events/YYYY-MM.jsonl
    One JSON object per incident, filed by the Pacific date the article was
    first seen (GKG DATE). Fields: see `_incident_row`. An incident merges
    every article judged to report it:
      - same category and a shared source URL (always the same incident), or
      - same category, overlapping counties, first seen within
        SIMILAR_WINDOW_HOURS, compatible subtype and event date, and title
        overlap coefficient >= SIMILARITY_MIN (see `_similar`). Conservative
        on purpose: distinct incidents are never merged silently; the cost is
        that differently-worded reports of one incident may stay separate.
    `merged_by` lists how merged articles were matched.

data/events/coverage.json
    `runs`: one entry per collection (daily, backfill, archive import) with
    its GDELT window [window_start, window_end), categories, statuses and
    counts. Consumers derive which hours of which months were covered, per
    category, from the windows of runs whose gdelt_status is "ok".
    `gdelt_high_water`: end of the latest successful window; the next daily
    window starts there (see next_window), so consecutive runs leave no gaps.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parent.parent
EVENTS_DIR = REPO_ROOT / "data" / "events"
# Incidents reconstructed for the time before daily collection began
# (backfill from GDELT history, import of the old daily archive). Kept apart
# so the backfill job never writes a file the daily job writes.
HISTORY_DIR = EVENTS_DIR / "history"
COVERAGE_FILE = "coverage.json"
COVERAGE_SCHEMA_VERSION = 1
EVENT_SCHEMA_VERSION = 1

PACIFIC = ZoneInfo("America/Los_Angeles")
LIVE_WINDOW = timedelta(hours=24)
MAX_LOOKBACK = timedelta(hours=int(os.environ.get("EVENT_MAX_LOOKBACK_HOURS", "72")))
URL_LOOKBACK_DAYS = 14
SIMILAR_WINDOW_HOURS = 48
SIMILARITY_MIN = 0.5
MIN_SHARED_TOKENS = 3

_STATE_FIPS_TO_POSTAL = {
    "01": "AL", "02": "AK", "04": "AZ", "05": "AR", "06": "CA", "08": "CO",
    "09": "CT", "10": "DE", "11": "DC", "12": "FL", "13": "GA", "15": "HI",
    "16": "ID", "17": "IL", "18": "IN", "19": "IA", "20": "KS", "21": "KY",
    "22": "LA", "23": "ME", "24": "MD", "25": "MA", "26": "MI", "27": "MN",
    "28": "MS", "29": "MO", "30": "MT", "31": "NE", "32": "NV", "33": "NH",
    "34": "NJ", "35": "NM", "36": "NY", "37": "NC", "38": "ND", "39": "OH",
    "40": "OK", "41": "OR", "42": "PA", "44": "RI", "45": "SC", "46": "SD",
    "47": "TN", "48": "TX", "49": "UT", "50": "VT", "51": "VA", "53": "WA",
    "54": "WV", "55": "WI", "56": "WY", "60": "AS", "66": "GU", "69": "MP",
    "72": "PR", "78": "VI",
}

_STOPWORDS = frozenset("""
a an the and or but of in on at to for from by with into onto over under after
before during near about against between amid as is are was were be been being
has have had do does did not no its it this that these those his her their our
your he she they we you i who what when where why how new news update updates
live video watch photos breaking report reports reported says said say police
officials official authorities man woman men women person people suspect
suspects local county city area state officer officers one two three four five
first last week day days today tonight yesterday morning afternoon evening
night more than just still also may could would will can
""".split())


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------

def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def parse_seendate(s: str | int | None) -> datetime | None:
    s = str(s or "")
    if len(s) < 14 or not s[:14].isdigit():
        return None
    try:
        return datetime(int(s[0:4]), int(s[4:6]), int(s[6:8]), int(s[8:10]),
                        int(s[10:12]), int(s[12:14]), tzinfo=timezone.utc)
    except ValueError:
        return None


def pacific_date(dt: datetime) -> str:
    return dt.astimezone(PACIFIC).date().isoformat()


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Coverage
# ---------------------------------------------------------------------------

def load_coverage(events_dir: Path | None = None) -> dict:
    events_dir = events_dir or EVENTS_DIR
    path = events_dir / COVERAGE_FILE
    try:
        cov = json.loads(path.read_text())
        if isinstance(cov, dict) and isinstance(cov.get("runs"), list):
            return cov
    except (OSError, ValueError):
        pass
    return {"schema_version": COVERAGE_SCHEMA_VERSION, "gdelt_high_water": None,
            "runs": []}


def save_coverage(cov: dict, events_dir: Path | None = None) -> None:
    events_dir = events_dir or EVENTS_DIR
    cov["runs"].sort(key=lambda r: (r.get("window_start") or "", r.get("generated_at") or ""))
    _atomic_write(events_dir / COVERAGE_FILE,
                  json.dumps(cov, indent=1, ensure_ascii=False) + "\n")


def next_window(now: datetime, coverage: dict) -> tuple[datetime, datetime, dict]:
    """GDELT window for a daily run at `now`: [start, end).

    end = now (to the minute). start = the earlier of the previous window's
    end (`gdelt_high_water`) and end - 24h — so the window always covers the
    live feed's 24 hours and, when runs were more than 24h apart, also the
    hours in between. It never reaches back more than MAX_LOOKBACK; hours lost
    beyond that are reported as `gap_start`/`gap_end`.
    """
    end = now.astimezone(timezone.utc).replace(second=0, microsecond=0)
    start = end - LIVE_WINDOW
    info: dict = {"high_water": coverage.get("gdelt_high_water"),
                  "gap_start": None, "gap_end": None}
    hw = parse_iso(coverage.get("gdelt_high_water"))
    if hw is not None and hw < start:
        earliest = end - MAX_LOOKBACK
        if hw >= earliest:
            start = hw
        else:
            start = earliest
            info["gap_start"], info["gap_end"] = _iso(hw), _iso(earliest)
    return start, end, info


def first_daily_window_start(coverage: dict) -> datetime | None:
    """Start of the earliest daily-mode window: where live collection begins
    and history (backfill/import) must end."""
    starts = [parse_iso(r.get("window_start")) for r in coverage.get("runs", [])
              if r.get("mode") == "daily"]
    starts = [s for s in starts if s]
    return min(starts) if starts else None


def covered_intervals(coverage: dict, categories) -> list[tuple[datetime, datetime]]:
    """Union of windows of runs that collected all of `categories` with a
    working GDELT fetch and LLM filter (llm_status not failed)."""
    need = set(categories)
    spans = []
    for r in coverage.get("runs", []):
        if r.get("gdelt_status") not in ("ok", "partial"):
            continue
        if r.get("llm_status") == "failed" or not need <= set(r.get("categories") or ()):
            continue
        a, b = parse_iso(r.get("window_start")), parse_iso(r.get("window_end"))
        if a and b and a < b:
            spans.append((a, b))
    spans.sort()
    merged: list[tuple[datetime, datetime]] = []
    for a, b in spans:
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


def is_covered(intervals: list[tuple[datetime, datetime]],
               start: datetime, end: datetime) -> bool:
    return any(a <= start and end <= b for a, b in intervals)


def record_run(coverage: dict, run: dict) -> None:
    """Append a run; advance the high-water mark if its GDELT fetch returned
    data (ok, or partial when the row limit was hit — re-querying the window
    would hit the same limit)."""
    coverage["runs"].append(run)
    if run.get("gdelt_status") in ("ok", "partial") and run.get("mode") == "daily":
        end = parse_iso(run.get("window_end"))
        hw = parse_iso(coverage.get("gdelt_high_water"))
        if end and (hw is None or end > hw):
            coverage["gdelt_high_water"] = _iso(end)


# ---------------------------------------------------------------------------
# Incidents
# ---------------------------------------------------------------------------

def _tokens(title: str) -> frozenset[str]:
    words = re.findall(r"[a-z0-9]+", (title or "").lower())
    return frozenset(w for w in words if len(w) > 2 and w not in _STOPWORDS)


def _event_id(category: str, key: str) -> str:
    return hashlib.sha1(f"{category}|{key}".encode()).hexdigest()[:16]


STATE_KEY_PREFIX = "ST:"  # same as fetch_gdelt.STATE_KEY_PREFIX


def _states(counties: list[str], extra=()) -> list[str]:
    return sorted({_STATE_FIPS_TO_POSTAL.get(f[:2], f[:2]) for f in counties} | set(extra))


def _incident_row(category: str, art: dict, keys: set[str], collected_at: str,
                  source: str) -> dict:
    counties = {k for k in keys if not k.startswith(STATE_KEY_PREFIX)}
    state_only = {k[len(STATE_KEY_PREFIX):] for k in keys if k.startswith(STATE_KEY_PREFIX)}
    seen = parse_seendate(art.get("seendate")) or parse_iso(collected_at)
    sources = [s for s in (art.get("sources") or []) if s.get("url")]
    if art.get("url") and not any(s["url"] == art["url"] for s in sources):
        sources.insert(0, {"url": art["url"], "domain": art.get("domain", "")})
    key = art.get("url") or art.get("title") or ""
    return {
        "schema_version": EVENT_SCHEMA_VERSION,
        "event_id": _event_id(category, key),
        "category": category,
        "subtype": art.get("subtype"),
        "target_type": art.get("target_type"),
        "financial_institution": art.get("financial_institution"),
        "violent": art.get("violent"),
        "fatalities": art.get("fatalities"),
        "injuries": art.get("injuries"),
        "arrest": art.get("arrest"),
        "event_date": art.get("event_date"),
        "event_locations": art.get("event_locations"),
        "llm_verified": art.get("llm_verified"),
        "title": art.get("title", ""),
        "url": art.get("url", ""),
        "domain": art.get("domain", ""),
        "sources": sources,
        "counties": sorted(counties),
        "states": _states(sorted(counties), state_only),
        # "county" when GDELT placed it in at least one county, else "state".
        "geo_precision": "county" if counties else "state",
        "seen_at": _iso(seen) if seen else None,
        "date": pacific_date(seen) if seen else None,
        "first_collected": collected_at,
        "last_collected": collected_at,
        "source": source,
        "articles": 1,
        "merged_by": [],
    }


def incidents_from_gdelt(by_fips: dict[str, dict[str, list[dict]]],
                         collected_at: str, source: str = "daily",
                         categories=None) -> list[dict]:
    """County fan-out -> one row per (category, article), counties merged.
    Keys may be county FIPS or `ST:<postal>` (state-level placement)."""
    grouped: dict[tuple[str, str], dict] = {}
    counties: dict[tuple[str, str], set[str]] = defaultdict(set)
    for fips, buckets in by_fips.items():
        for category, items in buckets.items():
            if categories is not None and category not in categories:
                continue
            for art in items:
                key = (category, art.get("url") or art.get("title") or "")
                if not key[1]:
                    continue
                if key not in grouped:
                    grouped[key] = art
                else:
                    # Same article in another county: union its sources.
                    have = {s.get("url") for s in grouped[key].get("sources") or []}
                    extra = [s for s in art.get("sources") or [] if s.get("url") not in have]
                    if extra:
                        grouped[key] = {**grouped[key],
                                        "sources": (grouped[key].get("sources") or []) + extra}
                counties[key].add(fips)
    return [_incident_row(cat, art, counties[(cat, k)], collected_at, source)
            for (cat, k), art in grouped.items()]


def _urls(row: dict) -> set[str]:
    out = {s.get("url") for s in row.get("sources") or [] if s.get("url")}
    if row.get("url"):
        out.add(row["url"])
    return out


def _similar(a: dict, b: dict) -> bool:
    """Same incident reported by differently-worded articles (see module doc)."""
    if a["category"] != b["category"]:
        return False
    if not set(a["counties"]) & set(b["counties"]):
        # A state-level report (no county) can match a county report in the
        # same state: the same story, one outlet's location just less precise.
        if (a["counties"] and b["counties"]) or not (
                set(a.get("states") or ()) & set(b.get("states") or ())):
            return False
    ta, tb = parse_iso(a.get("seen_at")), parse_iso(b.get("seen_at"))
    if not ta or not tb or abs(ta - tb) > timedelta(hours=SIMILAR_WINDOW_HOURS):
        return False
    sa, sb = a.get("subtype"), b.get("subtype")
    if sa and sb and sa != sb and "other" not in (sa, sb):
        return False
    da, db = a.get("event_date"), b.get("event_date")
    if da and db and da != db:
        try:
            if abs((datetime.fromisoformat(da) - datetime.fromisoformat(db)).days) > 1:
                return False
        except ValueError:
            return False
    ka, kb = _tokens(a.get("title", "")), _tokens(b.get("title", ""))
    if not ka or not kb:
        return False
    shared = len(ka & kb)
    return shared >= MIN_SHARED_TOKENS and shared / min(len(ka), len(kb)) >= SIMILARITY_MIN


_ANNOTATIONS = ("subtype", "target_type", "financial_institution", "violent",
                "fatalities", "injuries", "arrest", "event_date", "event_locations")


def _merge(into: dict, new: dict, how: str) -> None:
    have = _urls(into)
    for s in new.get("sources") or []:
        if s.get("url") and s["url"] not in have:
            into["sources"].append(s)
            have.add(s["url"])
    if new.get("url") and new["url"] not in have:
        into["sources"].append({"url": new["url"], "domain": new.get("domain", "")})
    into["counties"] = sorted(set(into["counties"]) | set(new["counties"]))
    into["states"] = _states(into["counties"], set(into.get("states") or ())
                             | set(new.get("states") or ()))
    into["geo_precision"] = "county" if into["counties"] else "state"
    into["last_collected"] = max(into.get("last_collected") or "",
                                 new.get("last_collected") or "")
    if how == "similar":
        into["articles"] = into.get("articles", 1) + new.get("articles", 1)
    if how not in into.setdefault("merged_by", []):
        into["merged_by"].append(how)
    # A verified judgement replaces an unverified/unknown one.
    if new.get("llm_verified") is True and into.get("llm_verified") is not True:
        into["llm_verified"] = True
        for k in _ANNOTATIONS:
            into[k] = new.get(k)
    else:
        for k in ("fatalities", "injuries"):
            vals = [v for v in (into.get(k), new.get(k)) if isinstance(v, int)]
            into[k] = max(vals) if vals else None
        for k in ("violent", "arrest"):
            if into.get(k) is None and new.get(k) is not None:
                into[k] = new[k]
        if not into.get("event_date") and new.get("event_date"):
            into["event_date"] = new["event_date"]


def _month(date_str: str) -> str:
    return date_str[:7]


def _month_path(events_dir: Path, month: str) -> Path:
    return events_dir / f"{month}.jsonl"


def load_month(month: str, events_dir: Path | None = None) -> list[dict]:
    events_dir = events_dir or EVENTS_DIR
    path = _month_path(events_dir, month)
    if not path.exists():
        return []
    rows = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def _write_month(month: str, rows: list[dict], events_dir: Path) -> None:
    rows.sort(key=lambda r: (r.get("seen_at") or "", r["event_id"]))
    text = "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in rows)
    _atomic_write(_month_path(events_dir, month), text)


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def _months_between(first: str, last: str) -> list[str]:
    y, m = int(first[:4]), int(first[5:7])
    out = []
    while f"{y:04d}-{m:02d}" <= last:
        out.append(f"{y:04d}-{m:02d}")
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return out


def merge_into_log(new_rows: list[dict], events_dir: Path | None = None) -> dict:
    """Merge incidents into the monthly files; returns counts.

    Existing rows from URL_LOOKBACK_DAYS before the earliest new row onward
    are candidates for merging. Rows without a date are dropped (counted).
    """
    events_dir = events_dir or EVENTS_DIR
    rows_in = [r for r in new_rows if r.get("date")]
    stats = {"input": len(new_rows), "undated_dropped": len(new_rows) - len(rows_in),
             "new": 0, "merged_url": 0, "merged_similar": 0,
             "new_by_category": {}}
    if not rows_in:
        return stats
    rows_in.sort(key=lambda r: (r["seen_at"] or "", r["event_id"]))
    first = (datetime.fromisoformat(rows_in[0]["date"])
             - timedelta(days=URL_LOOKBACK_DAYS)).date().isoformat()
    last = rows_in[-1]["date"]
    months = _months_between(_month(first), _month(last))
    existing: dict[str, list[dict]] = {m: load_month(m, events_dir) for m in months}
    touched: set[str] = set()

    by_url: dict[tuple[str, str], tuple[str, dict]] = {}
    by_cat: dict[str, list[tuple[str, dict]]] = defaultdict(list)
    for m, rows in existing.items():
        for r in rows:
            for u in _urls(r):
                by_url[(r["category"], u)] = (m, r)
            by_cat[r["category"]].append((m, r))

    for new in rows_in:
        hit = None
        for u in _urls(new):
            if (new["category"], u) in by_url:
                hit = by_url[(new["category"], u)]
                break
        how = "url" if hit else None
        if hit is None:
            for m, r in by_cat[new["category"]]:
                if _similar(r, new):
                    hit, how = (m, r), "similar"
                    break
        if hit is not None:
            m, r = hit
            _merge(r, new, how)
            touched.add(m)
            stats["merged_url" if how == "url" else "merged_similar"] += 1
        else:
            m = _month(new["date"])
            if m not in existing:
                existing[m] = load_month(m, events_dir)
            existing[m].append(new)
            touched.add(m)
            r = new
            stats["new"] += 1
            stats["new_by_category"][new["category"]] = \
                stats["new_by_category"].get(new["category"], 0) + 1
        for u in _urls(r):
            by_url[(r["category"], u)] = (m, r)
        if how != "similar" and hit is None:
            by_cat[r["category"]].append((m, r))

    for m in sorted(touched):
        _write_month(m, existing[m], events_dir)
    stats["months_written"] = sorted(touched)
    return stats
