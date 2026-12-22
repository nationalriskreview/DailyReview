import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import monthly_workbook as W  # noqa: E402


class Workbook(unittest.TestCase):
    def test_build(self):
        from openpyxl import load_workbook
        with tempfile.TemporaryDirectory() as t:
            d = Path(t) / "2026-11"
            d.mkdir()
            def write(name, cols, rows):
                with (d / name).open("w", newline="") as f:
                    w = csv.DictWriter(f, fieldnames=cols)
                    w.writeheader()
                    w.writerows(rows)
            write("outlook.csv", ["geo_id", "rating", "z_score"],
                  [{"geo_id": "06059", "rating": "Elevated", "z_score": "2.5"}])
            write("county.csv", ["geo_id", "measure", "value", "flag"],
                  [{"geo_id": "06059", "measure": "incidents", "value": "3", "flag": ""}])
            write("incidents.csv", ["title", "url"],
                  [{"title": "=HYPERLINK(\"http://x\")", "url": "https://x"}])
            (d / "manifest.json").write_text(json.dumps({
                "generated_at": "2026-12-06T15:00:00+00:00",
                "sources": {"fred": {"status": "ok", "data_through": "2026-11"},
                            "fbi": {"status": "partial", "error": "x"}},
                "thresholds": {"flag_z": 2.0}}))
            out = W.build_workbook(d)
            self.assertEqual(out.name, "rollup_2026-11.xlsx")
            wb = load_workbook(out)
            self.assertEqual(wb.sheetnames, ["Summary", "About", "Outlook", "National", "State", "District",
                                             "County", "Incidents", "Internal metrics"])
            self.assertEqual(wb["Outlook"]["C2"].value, 2.5)
            self.assertEqual(wb["Outlook"]["B2"].fill.fgColor.rgb[-6:], "F3DCCB")
            self.assertEqual(wb["County"]["C2"].value, 3)
            cell = wb["Incidents"]["A2"]
            self.assertEqual(cell.data_type, "s")  # a title is never a formula
            self.assertIn("not found", wb["National"]["A1"].value)
            self.assertEqual(wb["Internal metrics"]["A1"].value, "month")
            text = [c for r in wb["Summary"].iter_rows(values_only=True) for c in r if c is not None]
            self.assertIn("Monthly threat summary — 2026-11", text)
            self.assertIn("fbi", text)          # data health lists every source
            self.assertIn("partial", text)
            sections = [r[3] for r in wb["Internal metrics"].iter_rows(values_only=True) if r[3:4] and r[3]]
            self.assertEqual(len(sections), 7)  # header + six report sections


if __name__ == "__main__":
    unittest.main()
