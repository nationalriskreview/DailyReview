#!/usr/bin/env python3
"""Build reference/county_districts.json: county FIPS -> federal judicial district.

Sources
  - U.S. Trustee Program, "Locate your judicial district"
    (https://www.justice.gov/ust/locate-your-judicial-district/Alaska-Wyoming):
    every county of the 50 states' UST regions, DC, PR and VI with its
    district code (e.g. CAC = Central District of California; CO = the single
    District of Colorado).
  - Alabama and North Carolina are not in the U.S. Trustee Program; their
    districts come from the statute, 28 U.S.C. § 81 and § 113
    (https://www.law.cornell.edu/uscode/text/28/81, .../113).

District codes are the state's postal code plus N/S/E/W/C/M for multi-district
states (Northern, Southern, Eastern, Western, Central, Middle), the postal code
alone for single-district states. The DOJ press-release URL slug maps to the
same code (usao-wdtx -> TXW, usao-dco -> CO; see monthly_extra.doj_district).

Run: python scripts/build_county_districts.py   (rewrites the reference file)
"""

from __future__ import annotations

import html
import json
import re
import sys
import unicodedata
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
OUT = REPO / "reference" / "county_districts.json"
UST_URL = "https://www.justice.gov/ust/locate-your-judicial-district/Alaska-Wyoming"
# Names in the sources for county-equivalents that no longer exist.
RETIRED = {("VA", "Bedford city"), ("VA", "Clifton Forge city")}
USC_URL = "https://www.law.cornell.edu/uscode/text/28/{section}"
USER_AGENT = "DailyReview (https://github.com/nationalriskreview/DailyReview)"
CODE_RE = re.compile(r"^[A-Z]{2}[NSEWCM]?$")
DIRS = {"Northern": "N", "Southern": "S", "Eastern": "E", "Western": "W",
        "Central": "C", "Middle": "M"}


def _get(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode("utf-8", "replace")


def norm(name: str) -> str:
    """Comparable county name: no accents/punctuation, 'saint' -> 'st',
    without the trailing county-type word."""
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    s = s.replace("&", " and ").replace("'", "").replace(".", " ")
    s = re.sub(r"\bsaint\b", "st", s)
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    s = re.sub(r"\b(county|parish|borough|census area|municipality|city and borough|"
               r"municipio|planning region)\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def key(name: str) -> str:
    """Matching key: normalized name without spaces ('La Salle' == 'LaSalle')."""
    return norm(name).replace(" ", "")


def parse_ust(page: str) -> dict[str, list[tuple[str, str]]]:
    """{state: [(county name, district code)]}; ('All Counties', code) for
    single-district states."""
    page = html.unescape(page)
    out: dict[str, list[tuple[str, str]]] = {}
    parts = re.split(r'id="([A-Z]{2})"', page)
    for i in range(1, len(parts), 2):
        st, body = parts[i], parts[i + 1]
        cells = [c.strip() for c in re.sub(r"<[^>]+>", "|", body).split("|")]
        cells = [c for c in cells if c and c not in ("\xa0", ">")]
        pairs = []
        for a, b in zip(cells, cells[1:]):
            if CODE_RE.match(b) and not CODE_RE.match(a) and len(a) > 2:
                pairs.append((a, b))
            if a.startswith("<a") and pairs:
                break
        out[st] = pairs
    return out


def parse_statute(page: str, state: str) -> list[tuple[str, str]]:
    """28 U.S.C. section text -> [(county name, district code)]."""
    t = html.unescape(re.sub(r"<script.*?</script>|<style.*?</style>", " ", page, flags=re.S))
    t = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", t))
    start = t.find("is divided into")
    # The current text ends where the enactment credits / notes begin; the
    # notes quote superseded versions, which must not be parsed.
    ends = [i for i in (t.find(k, start) for k in (
        "( June 25, 1948", "(June 25, 1948", "Editorial Notes", "Historical and Revision Notes",
        "U.S. Code Toolbox")) if i > 0]
    t = t[start:min(ends) if ends else None]
    # Sections start with "<Dir> District (a)".
    heads = list(re.finditer(r"\b(Northern|Southern|Eastern|Western|Middle) District \([a-z]\)", t))
    pairs = []
    for k, h in enumerate(heads):
        seg = t[h.start(): heads[k + 1].start() if k + 1 < len(heads) else len(t)]
        code = state + DIRS[h.group(1)]
        for m in re.finditer(r"comprises the count(?:y|ies) of ([^.]+(?:\([^)]*\)[^.]*)*)\.", seg):
            text = m.group(1)
            # Drop parenthetical exceptions ("(excluding that portion of ...)")
            # and partial-county clauses ("those portions of Hoke and Richmond
            # counties encompassing ..."): the county belongs to the district
            # that lists it whole.
            while re.search(r"\([^()]*\)", text):
                text = re.sub(r"\([^()]*\)", "", text)
            # Partial-county clauses always end a district's list (28 U.S.C.
            # § 113(a): "..., those portions of Hoke, Moore, ... encompassing
            # the Fort Bragg Military Reservation ..."): cut the list there.
            text = re.split(r",?\s*(?:and\s+)?(?:those|that) portions? of ", text)[0]
            names = re.split(r",\s*(?:and\s+)?|\s+and\s+", text)
            pairs += [(n.strip(), code) for n in names
                      if n.strip() and not n.strip().lower().startswith(("that ", "those "))]
    return pairs


def build() -> dict:
    counties = json.loads((REPO / "reference" / "counties.json").read_text())
    by_state: dict[str, dict[str, str]] = {}
    for c in counties:
        by_state.setdefault(c["state"], {})[key(c["name"])] = c["fips"]

    ust = parse_ust(_get(UST_URL))
    ust["AL"] = parse_statute(_get(USC_URL.format(section=81)), "AL")
    ust["NC"] = parse_statute(_get(USC_URL.format(section=113)), "NC")

    mapping: dict[str, str] = {}
    unmatched: list[str] = []
    for st, pairs in ust.items():
        names = by_state.get(st, {})
        for name, code in pairs:
            if name.lower() == "all counties":
                for fips in names.values():
                    mapping[fips] = code
                continue
            fips = names.get(key(name))
            if fips is None and (st, name) in RETIRED:
                continue
            if fips is None:
                unmatched.append(f"{st}: {name} ({code})")
                continue
            if fips in mapping and mapping[fips] != code:
                unmatched.append(f"{st}: {name} listed in {mapping[fips]} and {code}")
            mapping[fips] = code
    missing = sorted(c["fips"] + " " + c["name"] + ", " + c["state"]
                     for c in counties if c["fips"] not in mapping)
    return {
        "_about": ("County FIPS -> federal judicial district code (state postal code + "
                   "N/S/E/W/C/M, or the postal code alone for single-district states). "
                   "Built by scripts/build_county_districts.py from the U.S. Trustee "
                   "Program's county lookup and, for Alabama and North Carolina (not in "
                   "the Trustee Program), 28 U.S.C. §§ 81 and 113."),
        "sources": [UST_URL, USC_URL.format(section=81), USC_URL.format(section=113)],
        "districts": sorted(set(mapping.values())),
        "county_district": dict(sorted(mapping.items())),
        "unmatched_source_names": unmatched,
        "counties_without_district": missing,
    }


def main() -> int:
    ref = build()
    OUT.write_text(json.dumps(ref, indent=1, ensure_ascii=False) + "\n")
    print(f"{len(ref['county_district'])} counties, {len(ref['districts'])} districts; "
          f"unmatched names: {len(ref['unmatched_source_names'])}; "
          f"counties without district: {len(ref['counties_without_district'])}")
    for x in ref["unmatched_source_names"][:40]:
        print("  unmatched:", x)
    for x in ref["counties_without_district"][:40]:
        print("  no district:", x)
    return 0


if __name__ == "__main__":
    sys.exit(main())
