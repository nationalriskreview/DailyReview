#!/usr/bin/env python3
"""FBI Crime Data Explorer agency sync (official API only), run hourly by
.github/workflows/fbi-agency-sync.yml.

Each calendar month (UTC) starts a pass over a fixed window of the last
WINDOW_MONTHS complete months. A pass has phases, each a deterministic list
of tasks worked through in order, BUDGET calls per run:

  lists      CDE agency list for every state and DC (agency/byStateAbbr)
  agencies   for every selected agency: monthly robbery, aggravated assault
             and homicide counts (summarized/agency/{ori}/{offense}); one
             CSV per agency in data/fbi/agencies/{ST}/{ORI}.csv
  bank       robbery by location (supplemental .../NROB, type=totals) for the
             nation and every state, one request per month: bank robberies
  city_bank  the same for the big-city police departments in
             reference/fbi_agencies.json
  retry      tasks that failed (not rate limits) are retried once
  done

Selection (written to data/fbi/agencies.json at the end of `lists`):
  - every local agency whose county (the first county CDE lists for it) has
    >= COUNTY_MIN_POP people (reference/county_population.json, Census), and
  - every city police department of a city with >= CITY_MIN_POP people
    (reference/places_100k.json), and
  - the agencies in reference/fbi_agencies.json.
State police and other statewide agencies are excluded: their offenses
would all be attributed to their headquarters county.

Progress lives in data/fbi/sync_state.json; a run interrupted by the rate
limit or a timeout resumes at the same task. Bank months already stored are
re-fetched only within the last REFRESH_MONTHS (FBI revisions).

Usage: python scripts/fbi_sync.py [--budget 800]
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import logging
import math
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import monthly_extra as X  # noqa: E402
from build_county_districts import key as county_key  # noqa: E402

log = logging.getLogger("fbi_sync")

REPO = Path(__file__).resolve().parent.parent
REFERENCE = REPO / "reference"
SYNC_DIR = REPO / "data" / "fbi"
OFFENSES = ("robbery", "aggravated-assault", "homicide")
WINDOW_MONTHS = 30
REFRESH_MONTHS = 7
COUNTY_MIN_POP = 150_000
CITY_MIN_POP = 100_000
EXCLUDED_TYPES = {"State Police", "Other State Agency"}
DEFAULT_BUDGET = 800
PHASES = ("lists", "agencies", "bank", "city_bank", "retry", "done")
MAX_FAILED = 2000
STATES = tuple(X.STATE_NAMES)  # 50 states + DC


class BudgetSpent(Exception):
    pass


# ---------------------------------------------------------------------------
# Paths and state
# ---------------------------------------------------------------------------

def paths(base: Path | None = None) -> dict[str, Path]:
    b = base or SYNC_DIR
    return {"base": b, "state": b / "sync_state.json", "selection": b / "agencies.json",
            "lists": b / "lists", "agencies": b / "agencies",
            "bank": b / "bank_robbery.csv", "city_bank": b / "bank_robbery_agency.csv"}


def load_json(p: Path, default):
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return default


def write_text(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, p)


def new_state(now: datetime) -> dict:
    cur = now.strftime("%Y-%m")
    to = X.month_add(cur, -1)
    return {"schema": 1, "pass_month": cur, "window_from": X.month_add(to, -(WINDOW_MONTHS - 1)),
            "window_to": to, "started_at": now.isoformat(timespec="seconds"),
            "completed_at": None, "phase": "lists", "next_index": 0, "phase_tasks": None,
            "calls": 0, "runs": 0, "failed": [], "retried": False, "max_data_date": None,
            "selection_stats": None}


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------

def _counties_by_state() -> tuple[dict, dict]:
    counties = json.loads((REFERENCE / "counties.json").read_text())
    by_state: dict[str, dict[str, str]] = {}
    centroids: dict[str, list] = {}
    for c in counties:
        by_state.setdefault(c["state"], {})[county_key(c["name"])] = c["fips"]
        centroids.setdefault(c["state"], []).append((c["fips"], c["lat"], c["lon"]))
    # Retired county names CDE may still use (e.g. Connecticut's old counties).
    legacy = json.loads((REFERENCE / "legacy_fips.json").read_text())["legacy"]
    for v in legacy.values():
        name, _, st = v["name"].partition(",")
        st = st.strip()[:2]
        by_state.setdefault(st, {}).setdefault(county_key(name), v["to"])
    return by_state, centroids


def agency_county(agency: dict, by_state: dict, centroids: dict) -> tuple[str | None, str]:
    """(county FIPS, how matched) for a CDE agency: its first listed county
    by name, else the county whose centroid is nearest its coordinates."""
    st = agency.get("state_abbr") or ""
    names = [n.strip() for n in (agency.get("counties") or "").split(",")]
    for n in names:
        if n and n.upper() != "NOT SPECIFIED":
            f = by_state.get(st, {}).get(county_key(n))
            if f:
                return f, "county_name"
    lat, lon = agency.get("latitude"), agency.get("longitude")
    if isinstance(lat, (int, float)) and isinstance(lon, (int, float)) and (lat or lon):
        best, bd = None, None
        for fips, clat, clon in centroids.get(st, []):
            d = (clat - lat) ** 2 + ((clon - lon) * math.cos(math.radians(lat))) ** 2
            if bd is None or d < bd:
                best, bd = fips, d
        if best:
            return best, "nearest_centroid"
    return None, "unmatched"


_PLACE_SUFFIX = re.compile(
    r"\s+(?:city and borough|unified government|metropolitan government|"
    r"consolidated government|metro government|municipality|city|town|village|"
    r"borough|urban county)\b.*$", re.I)


def place_base(census_name: str) -> str:
    """'Birmingham city' -> 'birmingham'; 'Nashville-Davidson metropolitan
    government (balance)' -> 'nashville davidson'."""
    base = _PLACE_SUFFIX.sub("", census_name.replace("(balance)", "")).strip()
    return X._norm_agency(base)


def city_agency_names(base: str) -> set[str]:
    return {f"{base} police department", f"{base} police", f"{base} police dept",
            f"{base} department of police", f"{base} division of police",
            f"{base} police bureau", f"{base} metropolitan police department"}


def build_selection(lists: dict[str, dict]) -> tuple[list[dict], dict]:
    by_state, centroids = _counties_by_state()
    pops = json.loads((REFERENCE / "county_population.json").read_text())["counties"]
    places = json.loads((REFERENCE / "places_100k.json").read_text())["places"]
    config = json.loads((REFERENCE / "fbi_agencies.json").read_text())["agencies"]
    sel: dict[str, dict] = {}
    unmatched, excluded = 0, 0
    by_name: dict[tuple[str, str], list[dict]] = {}
    for st, county_lists in lists.items():
        for county_list in county_lists.values():
            for a in county_list:
                ori = a.get("ori")
                if not ori:
                    continue
                by_name.setdefault((st, X._norm_agency(a.get("agency_name", ""))), []).append(a)
                if a.get("agency_type_name") in EXCLUDED_TYPES:
                    excluded += 1
                    continue
                fips, how = agency_county(a, by_state, centroids)
                if fips is None:
                    unmatched += 1
                    continue
                entry = {"ori": ori, "name": a.get("agency_name", ""), "state": st,
                         "type": a.get("agency_type_name", ""), "county_fips": fips,
                         "cde_counties": a.get("counties", ""), "matched_by": how,
                         "reasons": []}
                if pops.get(fips, 0) >= COUNTY_MIN_POP:
                    entry["reasons"].append("county_150k")
                if entry["reasons"]:
                    sel[ori] = entry
                else:
                    sel.setdefault("_pool", {})[ori] = entry  # candidates for the city rule
    pool = sel.pop("_pool", {})

    def promote(ori: str, reason: str) -> bool:
        e = sel.get(ori) or pool.get(ori)
        if e is None:
            return False
        if reason not in e["reasons"]:
            e["reasons"].append(reason)
        sel[ori] = e
        return True

    # Big-city list: pinned ORI, else exact name / alias in the state's list.
    big_unresolved = []
    for c in config:
        oris = [c["ori"]] if c.get("ori") else sorted({
            a["ori"] for n in [c["agency_name"], *c.get("aliases", [])]
            for a in by_name.get((c["state"], X._norm_agency(n)), [])})
        if len(oris) != 1 or not promote(oris[0], "big_city_list"):
            big_unresolved.append(f"{c['state']}: {c['agency_name']} ({len(oris)} matches)")
    cities_matched, cities_unmatched = 0, []
    for p in places:
        if p["population"] < CITY_MIN_POP:
            continue
        base = place_base(p["census_name"])
        hits = [a for n in city_agency_names(base)
                for a in by_name.get((p["state"], n), [])
                if a.get("agency_type_name") == "City"]
        if not hits:
            cities_unmatched.append(f"{p['state']}: {p['census_name']}")
            continue
        cities_matched += 1
        for a in hits:
            promote(a["ori"], "city_100k")
    out = sorted(sel.values(), key=lambda e: (e["state"], e["ori"]))
    stats = {
        "agencies_selected": len(out),
        "by_reason": {r: sum(1 for e in out if r in e["reasons"])
                      for r in ("county_150k", "city_100k", "big_city_list")},
        "city_only": sum(1 for e in out if e["reasons"] == ["city_100k"]),
        "counties_150k": sum(1 for v in pops.values() if v >= COUNTY_MIN_POP),
        "cities_100k_matched": cities_matched,
        "cities_100k_without_own_department": len(cities_unmatched),
        "cities_100k_without_own_department_sample": cities_unmatched[:40],
        "agencies_excluded_statewide": excluded,
        "agencies_unmatched_county": unmatched,
        "matched_by_centroid": sum(1 for e in out if e["matched_by"] == "nearest_centroid"),
        "big_city_list_unresolved": big_unresolved,
    }
    return out, stats


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------

class Client:
    def __init__(self, key: str, budget: int):
        self.key, self.budget, self.calls = key, budget, 0

    def get(self, path: str, params: dict) -> dict:
        if self.calls >= self.budget:
            raise BudgetSpent()
        self.calls += 1
        return X._cde(path, params, self.key)


def _range(state: dict, first: str | None = None, last: str | None = None) -> dict:
    a, b = first or state["window_from"], last or state["window_to"]
    return {"from": f"{a[5:7]}-{a[:4]}", "to": f"{b[5:7]}-{b[:4]}"}


def _note_max_date(state: dict, d: dict) -> None:
    md = ((d.get("cde_properties") or {}).get("max_data_date") or {}).get("UCR")
    if md:
        ym = X._ym(md.replace("/", "-"))
        if not state["max_data_date"] or ym > state["max_data_date"]:
            state["max_data_date"] = ym


def agency_rows(d: dict) -> list[tuple]:
    """Summarized agency response -> [(month, count, reported, population)]."""
    act = (d.get("offenses") or {}).get("actuals") or {}
    names = [k[:-len(" Offenses")] for k in act if k.endswith(" Offenses")
             and not k.startswith("United States") and k[:-len(" Offenses")] not in X.STATE_NAMES.values()]
    if not names:
        return []
    name = names[0]
    counts = act.get(f"{name} Offenses") or {}
    pops = ((d.get("populations") or {}).get("population") or {}).get(name) or {}
    part = ((d.get("populations") or {}).get("participated_population") or {}).get(name) or {}
    months = sorted(set(counts) | set(pops) | set(part))
    rows = []
    for k in months:
        c = counts.get(k)
        rows.append((X._ym(k), int(float(c)) if c not in (None, "") else 0,
                     1 if float(part.get(k) or 0) > 0 and c not in (None, "") else 0,
                     int(float(pops.get(k) or 0))))
    return sorted(rows)


def fetch_agency(client: Client, state: dict, ori: str) -> str:
    """All offenses for one agency -> CSV text (month,offense,count,reported,population)."""
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\n")
    w.writerow(["month", "offense", "count", "reported", "population"])
    for off in OFFENSES:
        d = client.get(f"summarized/agency/{ori}/{off}", _range(state))
        _note_max_date(state, d)
        for m, c, rep, pop in agency_rows(d):
            w.writerow([m, off, c, rep, pop])
    return out.getvalue()


def bank_value(d: dict) -> tuple[int | None, int | None, int | None]:
    """Supplemental robbery totals -> (bank robberies, all robberies by
    location, average bank value)."""
    oa = d.get("offense_analysis") or {}
    loc = oa.get("location_counts")
    if not isinstance(loc, dict) or not loc:
        return None, None, None  # no breakdown: unknown, not zero
    try:
        bank = int(float(loc["Bank"])) if loc.get("Bank") is not None else 0
        total = sum(int(float(v)) for v in loc.values() if v is not None)
    except (TypeError, ValueError):
        return None, None, None
    avg = (oa.get("location_average_value") or {}).get("Bank")
    return bank, total, int(float(avg)) if avg not in (None, "") else None


def _read_csv(p: Path) -> list[dict]:
    if not p.exists():
        return []
    return list(csv.DictReader(io.StringIO(p.read_text())))


def _upsert_csv(p: Path, key_fields: tuple, row: dict, fields: list[str]) -> None:
    rows = {tuple(r[k] for k in key_fields): r for r in _read_csv(p)}
    rows[tuple(str(row[k]) for k in key_fields)] = {k: str(row[k]) if row[k] is not None else ""
                                                    for k in fields}
    out = io.StringIO()
    w = csv.DictWriter(out, fieldnames=fields, lineterminator="\n")
    w.writeheader()
    for k in sorted(rows):
        w.writerow(rows[k])
    write_text(p, out.getvalue())


def _bank_tasks(state: dict, geos: list[str], path: Path, key: str) -> list[str]:
    # Months stored without a breakdown (FBI returned none) are fetched again.
    have = {(r[key], r["month"]) for r in _read_csv(path) if r.get("bank_robberies")}
    refresh_from = X.month_add(state["window_to"], -(REFRESH_MONTHS - 1))
    return [f"{g}|{m}" for g in geos
            for m in X.months_between(state["window_from"], state["window_to"])
            if m >= refresh_from or (g, m) not in have]


def phase_tasks(state: dict, P: dict) -> list[str]:
    ph = state["phase"]
    if ph == "lists":
        return list(STATES)
    if ph == "agencies":
        return [e["ori"] for e in load_json(P["selection"], {"agencies": []})["agencies"]]
    if ph in ("bank", "city_bank", "retry"):
        if state.get("phase_tasks") is None:
            if ph == "bank":
                state["phase_tasks"] = _bank_tasks(state, ["US", *STATES], P["bank"], "geo")
            elif ph == "city_bank":
                big = [e["ori"] for e in load_json(P["selection"], {"agencies": []})["agencies"]
                       if "big_city_list" in e["reasons"]]
                state["phase_tasks"] = _bank_tasks(state, big, P["city_bank"], "ori")
            else:
                state["phase_tasks"] = list(state["failed"])
                state["failed"] = []
        return state["phase_tasks"]
    return []


def run_task(client: Client, state: dict, P: dict, task: str) -> None:
    ph = state["phase"]
    if ph == "retry":
        ph, task = task.split(":", 1)
    if ph == "lists":
        d = client.get(f"agency/byStateAbbr/{task}", {})
        slim = {county: [{k: a.get(k) for k in ("ori", "agency_name", "agency_type_name",
                                                 "counties", "latitude", "longitude",
                                                 "state_abbr", "is_nibrs")} for a in ags]
                for county, ags in (d or {}).items() if isinstance(ags, list)}
        write_text(P["lists"] / f"{task}.json", json.dumps(slim, sort_keys=True) + "\n")
    elif ph == "agencies":
        st = task[:2]
        write_text(P["agencies"] / st / f"{task}.csv", fetch_agency(client, state, task))
    elif ph in ("bank", "city_bank"):
        g, m = task.split("|")
        if ph == "bank":
            path = "supplemental/national/NROB" if g == "US" else f"supplemental/state/{g}/NROB"
        else:
            path = f"supplemental/agency/{g}/NROB"
        d = client.get(path, {"type": "totals", **_range(state, m, m)})
        _note_max_date(state, d)
        bank, total, avg = bank_value(d)
        keyname = "geo" if ph == "bank" else "ori"
        _upsert_csv(P[ph], (keyname, "month"),
                    {keyname: g, "month": m, "bank_robberies": bank,
                     "robberies_by_location": total, "bank_average_value": avg},
                    [keyname, "month", "bank_robberies", "robberies_by_location",
                     "bank_average_value"])


def advance_phase(state: dict, P: dict) -> None:
    i = PHASES.index(state["phase"])
    if state["phase"] == "lists":
        lists = {p.stem: json.loads(p.read_text()) for p in sorted(P["lists"].glob("*.json"))}
        sel, stats = build_selection(lists)
        write_text(P["selection"], json.dumps(
            {"pass_month": state["pass_month"], "stats": stats, "agencies": sel},
            indent=1) + "\n")
        state["selection_stats"] = stats
    nxt = PHASES[i + 1]
    if nxt == "retry" and (state["retried"] or not state["failed"]):
        nxt = "done"
    if nxt == "retry":
        state["retried"] = True
    state.update(phase=nxt, next_index=0, phase_tasks=None)


def sync(key: str, budget: int, now: datetime | None = None, base: Path | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    P = paths(base)
    state = load_json(P["state"], None)
    if not state or state.get("pass_month") != now.strftime("%Y-%m"):
        state = new_state(now)
        log.info("Starting pass %s (window %s .. %s)", state["pass_month"],
                 state["window_from"], state["window_to"])
    elif state["phase"] == "done":
        log.info("Pass %s complete; nothing to do", state["pass_month"])
        return state  # nothing written: no commit while idle
    client = Client(key, budget)
    stop = None
    try:
        while state["phase"] != "done":
            tasks = phase_tasks(state, P)
            while state["next_index"] < len(tasks):
                task = tasks[state["next_index"]]
                try:
                    run_task(client, state, P, task)
                except (BudgetSpent, X.RateLimited):
                    raise
                except Exception as e:  # recorded and retried once at the end
                    log.warning("Task %s/%s failed: %s", state["phase"], task, e)
                    if len(state["failed"]) < MAX_FAILED:
                        state["failed"].append(
                            task if state["phase"] == "retry" else f"{state['phase']}:{task}")
                state["next_index"] += 1
            advance_phase(state, P)
        state["completed_at"] = state["completed_at"] or now.isoformat(timespec="seconds")
    except BudgetSpent:
        stop = "budget"
    except X.RateLimited:
        stop = "rate_limited"
    state["calls"] += client.calls
    state["runs"] += 1
    state["last_run"] = {"at": now.isoformat(timespec="seconds"), "calls": client.calls,
                         "stopped": stop, "phase": state["phase"],
                         "next_index": state["next_index"]}
    write_text(P["state"], json.dumps(state, indent=1) + "\n")
    return state


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--budget", type=int, default=DEFAULT_BUDGET)
    args = ap.parse_args(argv)
    key = os.environ.get("DATADOTGOV_API_KEY", "")
    if not key:
        raise SystemExit("DATADOTGOV_API_KEY not set")
    now = datetime.now(timezone.utc)
    if now.day == 6 and now.hour in (15, 16):
        print("Skipping: the monthly rollup uses the API key around 15:41 UTC on the 6th")
        return 0
    state = sync(key, args.budget, now)
    summary = {k: state.get(k) for k in ("pass_month", "window_from", "window_to", "phase",
                                         "next_index", "calls", "runs", "completed_at",
                                         "max_data_date", "last_run", "selection_stats")}
    summary["failed"] = len(state.get("failed") or [])
    text = json.dumps(summary, indent=1)
    print(text)
    if p := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(p, "a") as f:
            f.write("```json\n" + text + "\n```\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
