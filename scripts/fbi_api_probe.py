#!/usr/bin/env python3
"""One-off probe of FBI Crime Data Explorer API endpoints (temporary).

Records, for each call, the HTTP status and the response's structure, and
saves raw responses to probe_out/ (uploaded as a workflow artifact). Never
prints the API key. Run by .github/workflows/fbi-api-probe.yml.
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

API = "https://api.usa.gov/crime/fbi/cde"
KEY = os.environ.get("DATADOTGOV_API_KEY", "")
OUT = Path("probe_out")
UA = "DailyReview (https://github.com/nationalriskreview/DailyReview)"
RANGE = "from=01-2025&to=12-2025"

CALLS = [
    ("supp_national_counts", f"supplemental/national/NROB?type=counts&{RANGE}"),
    ("supp_national_totals", f"supplemental/national/NROB?type=totals&{RANGE}"),
    ("supp_state_IL_counts", f"supplemental/state/IL/NROB?type=counts&{RANGE}"),
    ("supp_agency_chicago_counts", f"supplemental/agency/ILCPD0000/NROB?type=counts&{RANGE}"),
    ("summ_agency_chicago_robbery", f"summarized/agency/ILCPD0000/robbery?{RANGE}"),
    ("summ_agency_chicago_ROB", f"summarized/agency/ILCPD0000/ROB?{RANGE}"),
    ("budquery_one", f"summarized/agency/budquery/ILCPD0000/robbery?{RANGE}"),
    ("budquery_two_comma", f"summarized/agency/budquery/ILCPD0000,TXHPD0000/robbery?{RANGE}"),
    ("budquery_two_comma_ROB", f"summarized/agency/budquery/ILCPD0000,TXHPD0000/ROB?{RANGE}"),
    ("agencies_DC", "agency/byStateAbbr/DC"),
    ("agencies_OR", "agency/byStateAbbr/OR"),
]
for coll in ("srs", "nibrs", "summarized"):
    for q in ("allYears", "byYear"):
        CALLS.append((f"participation_agency_{coll}_{q}",
                      f"participation/agency/ILCPD0000/{coll}/{q}"))
CALLS.append(("participation_national_srs_allYears", "participation/national/srs/allYears"))
CALLS.append(("participation_state_IL_srs_allYears", "participation/state/IL/srs/allYears"))


def shape(x, depth=0, maxd=4):
    """Compact structure description (keys, list lengths, sample scalars)."""
    if depth >= maxd:
        return "..."
    if isinstance(x, dict):
        items = list(x.items())
        d = {k: shape(v, depth + 1, maxd) for k, v in items[:15]}
        if len(items) > 15:
            d["..."] = f"{len(items) - 15} more keys"
        return d
    if isinstance(x, list):
        return [f"list[{len(x)}]"] + ([shape(x[0], depth + 1, maxd)] if x else [])
    s = str(x)
    return s[:60]


def main() -> int:
    if not KEY:
        print("DATADOTGOV_API_KEY not set")
        return 1
    OUT.mkdir(exist_ok=True)
    summary = {}
    for name, path in CALLS:
        sep = "&" if "?" in path else "?"
        url = f"{API}/{path}{sep}API_KEY={KEY}"
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        status, body = None, b""
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                status, body = r.status, r.read()
        except urllib.error.HTTPError as e:
            status, body = e.code, e.read()
        except Exception as e:
            status, body = "error", str(e).encode()
        text = body.decode("utf-8", "replace").replace(KEY, "<key>")
        (OUT / f"{name}.json").write_text(text)
        try:
            parsed = json.loads(text)
            info = shape(parsed)
        except json.JSONDecodeError:
            info = text[:300]
        if name.startswith("agencies_"):
            want = re.compile(r"metropolitan|portland", re.I)
            try:
                hits = [{"ori": a.get("ori"), "agency_name": a.get("agency_name"),
                         "counties": a.get("counties"), "type": a.get("agency_type_name")}
                        for county in parsed.values() for a in county
                        if want.search(a.get("agency_name", ""))]
            except Exception:
                hits = None
            info = {"matching_agencies": hits}
        summary[name] = {"path": path, "status": status, "bytes": len(body), "shape": info}
        print(json.dumps({name: summary[name]})[:3000])
        time.sleep(1)
    (OUT / "_summary.json").write_text(json.dumps(summary, indent=1))
    if p := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(p, "a") as f:
            f.write("```json\n" + json.dumps(summary, indent=1)[:60000] + "\n```\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
