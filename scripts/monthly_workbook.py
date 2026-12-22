#!/usr/bin/env python3
"""Excel workbook of one month's rollup: data/monthly/YYYY-MM/rollup_YYYY-MM.xlsx.

Built from the month's CSVs and manifest (monthly_rollup.write_month calls
build_workbook after writing them), for review in a spreadsheet:

  Summary               the month on one sheet: national ratings and key
                        measures per section, how county and state ratings
                        are spread, the top Elevated places per section,
                        incidents by category, and data health
  About                 what the workbook is, source status, thresholds
  Outlook               every rating (Elevated / Stable / Lowered /
                        Insufficient data), colour-coded
  National, State, District, County
                        every measure at that level
  Incidents             the month's verified incidents with source links
  Internal metrics      an empty template for the private local step: our own
                        counts per location, mapped to county and section

The workbook holds only public data. Location and company data are added by
the private local step, which also filters the sheets to our counties.

Usage: python scripts/monthly_workbook.py [YYYY-MM ...]   (default: every month)
"""

from __future__ import annotations

import csv
import json
import logging
import re
import sys
from pathlib import Path

log = logging.getLogger("monthly_workbook")

REPO_ROOT = Path(__file__).resolve().parent.parent
MONTHLY_DIR = REPO_ROOT / "data" / "monthly"

INK, PAPER = "13223A", "F6F5F0"
RATING_FILL = {"Elevated": "F3DCCB", "elevated": "F3DCCB",
               "Lowered": "D8E6F5", "lowered": "D8E6F5",
               "Stable": "E2E7EE", "Insufficient data": "ECE9E1"}
NUMERIC = {"value", "latest_value", "coverage_ratio", "prev_value", "mom_change",
           "yoy_value", "yoy_change", "rolling_12m_mean", "baseline_mean",
           "baseline_sd", "baseline_months", "z_score", "recent_3m_mean",
           "annual_rate", "likelihood_hint", "fatalities", "injuries", "articles"}
# Text that a spreadsheet would read as a formula (news titles are untrusted).
FORMULA_START = ("=", "+", "-", "@")

SHEETS = (  # (sheet, csv, colour column)
    ("Outlook", "outlook.csv", "rating"),
    ("National", "national.csv", "flag"),
    ("State", "state.csv", "flag"),
    ("District", "district.csv", "flag"),
    ("County", "county.csv", "flag"),
    ("Incidents", "incidents.csv", None),
)

SECTIONS = ("Bank robberies & violent incidents", "Workplace violence & active shooters",
            "Threats against executives", "Civil unrest & protests",
            "Online threats & hostile activity", "Economic & financial stress",
            "Operational disruptions (context)")
RATINGS = ("Elevated", "Stable", "Lowered", "Insufficient data")
HOTSPOTS_PER_SECTION = 10

INTERNAL_COLUMNS = ["month", "location_id", "county_fips", "report_section",
                    "metric", "value", "notes"]
INTERNAL_SECTIONS = [
    ("Bank robberies & violent incidents", "Robberies and attempts at our branches"),
    ("Workplace violence & active shooters", "Workplace violence reports to HR and security"),
    ("Threats against executives", "Threats to named executives"),
    ("Civil unrest & protests", "Protests at or near our sites"),
    ("Online threats & hostile activity", "Threatening posts and messages about us"),
    ("Economic & financial stress", "Customer hardship requests"),
]


def _value(col: str, v: str):
    if col in NUMERIC and v not in ("", None):
        try:
            f = float(v)
            return int(f) if f.is_integer() and "." not in v and "e" not in v.lower() else f
        except ValueError:
            return v
    return v


def _header(ws, cols, Font, PatternFill):
    ws.append(cols)
    for c in ws[ws.max_row]:
        c.fill = PatternFill("solid", fgColor=INK)
        c.font = Font(color=PAPER, bold=True)


def _sheet(wb, name: str, path: Path, colour_col: str | None, styles) -> int:
    Font, PatternFill, get_column_letter = styles
    ws = wb.create_sheet(name)
    if not path.exists():
        ws.append([f"{path.name} not found for this month"])
        return 0
    with path.open() as fh:
        reader = csv.DictReader(fh)
        cols = reader.fieldnames or []
        rows = list(reader)
    _header(ws, cols, Font, PatternFill)
    widths = [len(c) for c in cols]
    ci = cols.index(colour_col) if colour_col in cols else None
    fills = {k: PatternFill("solid", fgColor=v) for k, v in RATING_FILL.items()}
    for i, r in enumerate(rows, 2):
        for j, c in enumerate(cols):
            raw = r.get(c, "") or ""
            if len(raw) > widths[j]:
                widths[j] = len(raw)
            cell = ws.cell(row=i, column=j + 1, value=_value(c, raw))
            if isinstance(cell.value, str) and cell.value.startswith(FORMULA_START):
                cell.data_type = "s"  # keep as text, never a formula
            if j == ci and raw in fills:
                cell.fill = fills[raw]
    for j, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(j)].width = min(max(10, w + 2), 60)
    ws.freeze_panes = "A2"
    if rows:
        ws.auto_filter.ref = ws.dimensions
    return len(rows)


def _read(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open() as fh:
        return list(csv.DictReader(fh))


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _basis(r: dict, key: str = "basis") -> str:
    """The rated measure, with its category where the measure name alone is
    ambiguous (incident counts exist for every category)."""
    b = r.get(key, "") or ""
    return f"{r.get('category', '')} · {b}" if b.startswith("incidents") else b


def _rank(r: dict) -> float:
    """Hot-spot rank: the z-score, else the economic rule's change in points."""
    z = _num(r.get("z_score"))
    if z is not None:
        return z
    mt = re.search(r"\(([+-]?\d+(?:\.\d+)?) pts", r.get("reason", "") or "")
    return float(mt.group(1)) if mt else 0.0


def _sec_order(r: dict) -> int:
    s = r.get("report_section", "")
    return SECTIONS.index(s) if s in SECTIONS else len(SECTIONS)


def _summary(ws, month_dir: Path, manifest: dict, styles) -> None:
    """The month on one sheet, computed from the month's CSVs and manifest."""
    Font, PatternFill, get_column_letter = styles
    head_fill, head_font = PatternFill("solid", fgColor=INK), Font(color=PAPER, bold=True)
    fills = {k: PatternFill("solid", fgColor=v) for k, v in RATING_FILL.items()}
    title_font, block_font = Font(bold=True, size=16, color=INK), Font(bold=True, size=13, color="0E7C86")
    note_font = Font(italic=True, color="4A5568")
    m = month_dir.name
    outlook = _read(month_dir / "outlook.csv")
    national = _read(month_dir / "national.csv")
    incidents = _read(month_dir / "incidents.csv")
    row = [1]

    def put(values, font=None, fill_col=None, header=False):
        r = row[0]
        for j, v in enumerate(values, 1):
            c = ws.cell(row=r, column=j, value=_value("value", v) if isinstance(v, str) and _num(v) is not None and j > 1 else v)
            if isinstance(c.value, str) and c.value.startswith(FORMULA_START):
                c.data_type = "s"
            if header:
                c.fill, c.font = head_fill, head_font
            elif font:
                c.font = font
            if fill_col is not None and j - 1 == fill_col and v in fills:
                c.fill = fills[v]
        row[0] += 1

    def block(title, note=None):
        row[0] += 1
        put([title], font=block_font)
        if note:
            put([note], font=note_font)

    put([f"Monthly threat summary — {m}"], font=title_font)
    put([f"National picture from public data, generated {manifest.get('generated_at', '')}. "
         "Our counties and internal metrics are added by the local step."], font=note_font)

    # 1. National ratings per section
    block("1. National ratings by section",
          "Rating = 3-month mean vs the 24 months before it (z of ±2), or the economic rule.")
    put(["Report section", "Basis (measure rated)", "Rating", "3-mo mean", "Baseline",
         "z", "1–5", "Period", "Reason"], header=True)
    nat_out = sorted((r for r in outlook if r.get("geo_level") == "national"),
                     key=lambda r: (_sec_order(r), r.get("basis", "")))
    for r in nat_out:
        put([r.get("report_section", ""), _basis(r), r.get("rating", ""), r.get("recent_3m_mean", ""),
             r.get("baseline_mean", ""), r.get("z_score", ""), r.get("likelihood_hint", ""),
             r.get("period", ""), r.get("reason", "")], fill_col=2)

    # 2. Key national measures
    block("2. Key national measures",
          "Latest published value; change vs a year earlier; z vs its own baseline; flag at |z| ≥ 2.")
    put(["Report section", "Measure", "Latest value", "Period", "Unit", "Change vs year ago",
         "z", "Flag", "Source"], header=True)
    skip = {"incidents"}  # incidents_adjusted is the comparable count
    for r in sorted(national, key=lambda r: (_sec_order(r), r.get("measure", ""))):
        if r.get("measure") in skip:
            continue
        put([r.get("report_section", ""), _basis(r, "measure"), r.get("latest_value", ""),
             r.get("latest_period", ""), r.get("unit", ""), r.get("yoy_change", ""),
             r.get("z_score", ""), r.get("flag", ""), r.get("source", "")], fill_col=7)

    # 3. How ratings are spread
    block("3. How county and state ratings are spread",
          "Number of places with each rating, per section and basis.")
    put(["Level", "Report section", "Basis", *RATINGS, "Total"], header=True)
    dist: dict = {}
    for r in outlook:
        if r.get("geo_level") in ("county", "state"):
            k = (r.get("geo_level"), r.get("report_section", ""), _basis(r))
            dist.setdefault(k, {x: 0 for x in RATINGS})
            if r.get("rating") in RATINGS:
                dist[k][r["rating"]] += 1
    for (lvl, sec, basis), c in sorted(dist.items(), key=lambda kv: (
            kv[0][0] != "state", SECTIONS.index(kv[0][1]) if kv[0][1] in SECTIONS else 99, kv[0][2])):
        put([lvl, sec, basis, *(c[x] for x in RATINGS), sum(c.values())])
        if c["Elevated"]:
            ws.cell(row=row[0] - 1, column=4).fill = fills["Elevated"]
        if c["Lowered"]:
            ws.cell(row=row[0] - 1, column=6).fill = fills["Lowered"]

    # 4. Hot spots
    block(f"4. Hot spots: top {HOTSPOTS_PER_SECTION} Elevated places per section",
          "States first, then counties; ranked by z-score (economic: by the rise in unemployment, in points).")
    put(["Report section", "Level", "Place", "State", "Basis", "z (or change, pts)", "Reason"], header=True)
    any_hot = False
    for sec in SECTIONS:
        for lvl in ("state", "county"):
            hot = [r for r in outlook if r.get("geo_level") == lvl and r.get("report_section", "") == sec
                   and r.get("rating") == "Elevated"]
            hot.sort(key=lambda r: (-_rank(r), r.get("geo_name", "")))
            for r in hot[:HOTSPOTS_PER_SECTION]:
                any_hot = True
                put([sec, lvl, r.get("geo_name", ""), r.get("state", ""), _basis(r),
                     r.get("z_score", "") or _rank(r), r.get("reason", "")])
                ws.cell(row=row[0] - 1, column=3).fill = fills["Elevated"]
    if not any_hot:
        put(["No Elevated state or county this month."], font=note_font)

    # 5. Incidents
    block("5. Verified incidents this month",
          "News incidents confirmed by the AI check; each counted once nationally.")
    put(["Category", "Incidents", "Violent", "Fatalities", "Injuries", "At a bank",
         "Unverified", "Top types"], header=True)
    by: dict = {}
    for r in incidents:
        c = by.setdefault(r.get("category", ""), {"n": 0, "violent": 0, "fat": 0, "inj": 0,
                                                  "fi": 0, "unv": 0, "types": {}})
        c["n"] += 1
        c["violent"] += r.get("violent") in ("True", "true", "1")
        c["fat"] += int(_num(r.get("fatalities")) or 0)
        c["inj"] += int(_num(r.get("injuries")) or 0)
        c["fi"] += r.get("financial_institution") in ("True", "true", "1")
        c["unv"] += r.get("llm_verified") in ("False", "false", "0")
        t = r.get("subtype") or "unspecified"
        c["types"][t] = c["types"].get(t, 0) + 1
    for cat, c in sorted(by.items(), key=lambda kv: -kv[1]["n"]):
        top = ", ".join(f"{t} {n}" for t, n in sorted(c["types"].items(), key=lambda x: -x[1])[:4])
        put([cat, c["n"], c["violent"], c["fat"], c["inj"], c["fi"], c["unv"], top])
    if not by:
        put(["No incidents this month."], font=note_font)
    cov = manifest.get("coverage_ratio") or {}
    low = [k for k, v in cov.items() if isinstance(v, (int, float)) and v < 0.5]
    if low:
        put([f"Not collected for most of the month (coverage under 50%): {', '.join(low)}."],
            font=note_font)

    # 6. Data health
    block("6. Data health", "Each source's status and how recent its data is.")
    put(["Source", "Status", "Data through / detail"], header=True)
    for k, v in (manifest.get("sources") or {}).items():
        if not isinstance(v, dict):
            continue
        dt = v.get("data_through")
        detail = json.dumps(dt) if isinstance(dt, (dict, list)) else (
            dt or v.get("error") or v.get("reason") or "")
        put([k, v.get("status", ""), str(detail)[:300]])
        if v.get("status") in ("partial", "failed"):
            ws.cell(row=row[0] - 1, column=2).fill = fills["Elevated"]
        wh = v.get("withheld_months")
        if wh:
            n = v.get("withheld_series", len(wh))
            put(["", "withheld", f"{n} series have months withheld as incomplete "
                 "(reporting coverage under 85% or under half of a year earlier)"])
    if cov:
        put(["incident_log coverage", "", ", ".join(f"{k} {v:.0%}" for k, v in cov.items()
                                                     if isinstance(v, (int, float)))])

    for j, w in enumerate((36, 34, 16, 14, 14, 18, 12, 18, 80), 1):
        ws.column_dimensions[get_column_letter(j)].width = w
    ws.sheet_view.showGridLines = False


def build_workbook(month_dir: Path) -> Path | None:
    """Write month_dir/rollup_<month>.xlsx; returns its path (None without openpyxl)."""
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter
    except ImportError:
        log.warning("openpyxl not installed: no workbook for %s", month_dir.name)
        return None
    m = month_dir.name
    manifest = {}
    if (month_dir / "manifest.json").exists():
        manifest = json.loads((month_dir / "manifest.json").read_text())
    styles = (Font, PatternFill, get_column_letter)
    wb = Workbook()
    summary = wb.active
    summary.title = "Summary"
    about = wb.create_sheet("About")

    counts = {}
    for name, fname, colour in SHEETS:
        counts[name] = _sheet(wb, name, month_dir / fname, colour, styles)

    # Internal metrics: an empty template the private local step fills in.
    ws = wb.create_sheet("Internal metrics")
    _header(ws, INTERNAL_COLUMNS, Font, PatternFill)
    ws.append([])
    ws.append(["Template only: the public rollup holds no company or location data. "
               "One row per location, month and metric, filled in by the private local step."])
    ws.append([])
    ws.append(["Suggested metric per report section:"])
    for sec, metric in INTERNAL_SECTIONS:
        ws.append(["", "", "", sec, metric])
    for j, w in enumerate((10, 14, 12, 40, 48, 10, 30), 1):
        ws.column_dimensions[get_column_letter(j)].width = w

    title = Font(bold=True, size=14, color=INK)
    bold = Font(bold=True, color=INK)
    about.append([f"Monthly threat rollup — {m}"])
    about["A1"].font = title
    about.append([f"Generated {manifest.get('generated_at', '')} from data/monthly/{m}/ "
                  "(public data only; location and company data are added locally)."])
    about.append([])
    about.append(["Sheet", "Rows", "What it holds"])
    for c in about[about.max_row]:
        c.font = bold
    about.append(["Summary", "", "The month on one sheet: national ratings and measures, "
                  "spread of ratings, hot spots, incidents, data health"])
    desc = {
        "Outlook": "One rating per geography, report section and basis, with the numbers behind it",
        "National": "Every measure nationally", "State": "Every measure per state",
        "District": "DOJ threat prosecutions per federal judicial district",
        "County": "Every measure per county", "Incidents": "Verified incidents of the month, with sources",
    }
    for name, _, _ in SHEETS:
        about.append([name, counts[name], desc[name]])
    about.append(["Internal metrics", 0, "Template for our own figures (filled in locally)"])
    about.append([])
    about.append(["Source", "Status", "Data through / detail"])
    for c in about[about.max_row]:
        c.font = bold
    for k, v in (manifest.get("sources") or {}).items():
        if not isinstance(v, dict):
            continue
        dt = v.get("data_through")
        detail = json.dumps(dt) if isinstance(dt, (dict, list)) else (
            dt or v.get("error") or v.get("reason") or "")
        about.append([k, v.get("status", ""), str(detail)])
        st = about.cell(about.max_row, 2)
        if st.value in ("partial", "failed"):
            st.fill = PatternFill("solid", fgColor=RATING_FILL["Elevated"])
    if manifest.get("thresholds"):
        about.append([])
        about.append(["Threshold", "Value"])
        for c in about[about.max_row]:
            c.font = bold
        for k, v in manifest["thresholds"].items():
            about.append([k, v if isinstance(v, (int, float, str)) else json.dumps(v)])
    about.column_dimensions["A"].width = 34
    about.column_dimensions["B"].width = 14
    about.column_dimensions["C"].width = 90
    for row in about.iter_rows(min_row=2):
        for c in row:
            c.alignment = Alignment(wrap_text=False, vertical="top")

    _summary(summary, month_dir, manifest, styles)

    out = month_dir / f"rollup_{m}.xlsx"
    wb.save(out)
    log.info("Workbook %s: %s", out.name, counts)
    return out


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    months = (argv if argv is not None else sys.argv[1:]) or sorted(
        p.parent.name for p in MONTHLY_DIR.glob("*/manifest.json"))
    for m in months:
        d = MONTHLY_DIR / m
        if not d.is_dir():
            log.error("No rollup for %s", m)
            return 1
        build_workbook(d)
    return 0


if __name__ == "__main__":
    sys.exit(main())
