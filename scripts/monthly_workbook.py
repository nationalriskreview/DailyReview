#!/usr/bin/env python3
"""Excel workbook of one month's rollup: data/monthly/YYYY-MM/rollup_YYYY-MM.xlsx.

Built from the month's CSVs and manifest (monthly_rollup.write_month calls
build_workbook after writing them), for review in a spreadsheet:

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
    about = wb.active
    about.title = "About"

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
