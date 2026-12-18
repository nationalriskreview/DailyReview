#!/usr/bin/env python3
"""Build reference/county_population.json and reference/places_100k.json from
the U.S. Census Bureau's Population Estimates flat files (no key needed).

  counties: https://www2.census.gov/programs-surveys/popest/datasets/2020-{V}/counties/totals/co-est{V}-alldata.csv
  places:   https://www2.census.gov/programs-surveys/popest/datasets/2020-{V}/cities/totals/sub-est{V}.csv

Uses the newest vintage V available (tries the current year back three
years). Places are incorporated places (SUMLEV 162) with POPESTIMATE{V} >=
100,000. Puerto Rico's municipios are not in these files.

These drive which police agencies the FBI agency sync covers (counties of
>= 150,000 people and cities of >= 100,000; see scripts/fbi_sync.py), and
reference/place_county_parts.json (places spanning several counties, with
population by county) apportions a multi-county city's police figures.

Run: python scripts/build_population_reference.py
"""

from __future__ import annotations

import csv
import io
import json
import sys
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
REF = REPO / "reference"
BASE = "https://www2.census.gov/programs-surveys/popest/datasets/2020-{v}"
COUNTY_URL = BASE + "/counties/totals/co-est{v}-alldata.csv"
PLACE_URL = BASE + "/cities/totals/sub-est{v}.csv"
USER_AGENT = "DailyReview (https://github.com/nationalriskreview/DailyReview)"
CITY_MIN = 100_000

STATE_FIPS_POSTAL = {
    "01": "AL", "02": "AK", "04": "AZ", "05": "AR", "06": "CA", "08": "CO", "09": "CT",
    "10": "DE", "11": "DC", "12": "FL", "13": "GA", "15": "HI", "16": "ID", "17": "IL",
    "18": "IN", "19": "IA", "20": "KS", "21": "KY", "22": "LA", "23": "ME", "24": "MD",
    "25": "MA", "26": "MI", "27": "MN", "28": "MS", "29": "MO", "30": "MT", "31": "NE",
    "32": "NV", "33": "NH", "34": "NJ", "35": "NM", "36": "NY", "37": "NC", "38": "ND",
    "39": "OH", "40": "OK", "41": "OR", "42": "PA", "44": "RI", "45": "SC", "46": "SD",
    "47": "TN", "48": "TX", "49": "UT", "50": "VT", "51": "VA", "53": "WA", "54": "WV",
    "55": "WI", "56": "WY",
}


def _get(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read().decode("latin-1")


def parse_counties(text: str, vintage: int) -> dict[str, int]:
    col = f"POPESTIMATE{vintage}"
    return {r["STATE"] + r["COUNTY"]: int(r[col])
            for r in csv.DictReader(io.StringIO(text)) if r["SUMLEV"] == "050"}


def parse_places(text: str, vintage: int, minimum: int = CITY_MIN) -> list[dict]:
    col = f"POPESTIMATE{vintage}"
    out = []
    for r in csv.DictReader(io.StringIO(text)):
        if r["SUMLEV"] != "162" or int(r[col] or 0) < minimum:
            continue
        st = STATE_FIPS_POSTAL.get(r["STATE"])
        if not st:
            continue
        out.append({"state": st, "place_fips": r["STATE"] + r["PLACE"],
                    "census_name": r["NAME"], "population": int(r[col])})
    return sorted(out, key=lambda p: (p["state"], p["census_name"]))


def parse_place_parts(text: str, vintage: int) -> dict[str, dict]:
    """Incorporated places that span several counties -> population by
    county (place parts, SUMLEV 157). Used to apportion a multi-county city's
    police figures among its counties."""
    col = f"POPESTIMATE{vintage}"
    parts: dict[str, dict] = {}
    for r in csv.DictReader(io.StringIO(text)):
        if r["SUMLEV"] != "157":
            continue
        st = STATE_FIPS_POSTAL.get(r["STATE"])
        if not st:
            continue
        p = parts.setdefault(r["STATE"] + r["PLACE"], {
            "state": st, "census_name": r["NAME"].replace(" (pt.)", ""), "parts": {}})
        p["parts"][r["STATE"] + r["COUNTY"]] = int(r[col] or 0)
    return {k: v for k, v in sorted(parts.items())
            if len(v["parts"]) > 1 and sum(v["parts"].values()) > 0}


def build() -> tuple[dict, dict, dict]:
    for v in range(date.today().year, date.today().year - 4, -1):
        try:
            counties = parse_counties(_get(COUNTY_URL.format(v=v)), v)
            place_text = _get(PLACE_URL.format(v=v))
            places = parse_places(place_text, v)
            parts = parse_place_parts(place_text, v)
        except (urllib.error.URLError, KeyError):
            continue
        meta = {"source": "U.S. Census Bureau, Population Estimates Program",
                "vintage": v, "county_url": COUNTY_URL.format(v=v),
                "place_url": PLACE_URL.format(v=v)}
        return ({**meta, "counties": dict(sorted(counties.items()))},
                {**meta, "minimum_population": CITY_MIN, "places": places},
                {**meta, "places": parts})
    raise SystemExit("No Census population estimates vintage found")


def main() -> int:
    counties, places, parts = build()
    (REF / "county_population.json").write_text(json.dumps(counties, indent=1) + "\n")
    (REF / "places_100k.json").write_text(json.dumps(places, indent=1) + "\n")
    (REF / "place_county_parts.json").write_text(json.dumps(parts, indent=1) + "\n")
    print(f"vintage {counties['vintage']}: {len(counties['counties'])} counties, "
          f"{len(places['places'])} places >= {CITY_MIN:,}, "
          f"{len(parts['places'])} places spanning several counties")
    return 0


if __name__ == "__main__":
    sys.exit(main())
