"""Additional monthly sources (network mocked) and their reference data."""

import io
import json
import sys
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import monthly_extra as X  # noqa: E402
import monthly_rollup as R  # noqa: E402
import build_county_districts as B  # noqa: E402


class References(unittest.TestCase):
    def test_every_county_has_a_district(self):
        ref = json.loads((ROOT / "reference" / "county_districts.json").read_text())
        counties = {c["fips"] for c in json.loads((ROOT / "reference" / "counties.json").read_text())}
        self.assertEqual(set(ref["county_district"]), counties)
        self.assertEqual(ref["counties_without_district"], [])
        self.assertEqual(ref["unmatched_source_names"], [])
        self.assertEqual(len(ref["districts"]), 91)  # 94 minus GU, MP, VI
        cd = ref["county_district"]
        for fips, code in {"06037": "CAC", "36061": "NYS", "37063": "NCM", "37051": "NCE",
                           "01073": "ALN", "17099": "ILN", "09110": "CT", "72127": "PR",
                           "11001": "DC", "48113": "TXN", "53033": "WAW"}.items():
            self.assertEqual(cd[fips], code, fips)
        for code in ref["districts"]:
            self.assertEqual(code[:2], cd[next(f for f in cd if cd[f] == code)][:2])

    def test_city_config(self):
        cfg = json.loads((ROOT / "reference" / "city_crime_sources.json").read_text())["sources"]
        counties = {c["fips"] for c in json.loads((ROOT / "reference" / "counties.json").read_text())}
        allowed = {"robbery", "bank_robbery", "aggravated_assault", "homicide"}
        for src in cfg:
            fips = set(src["group_county"].values()) if src.get("group_field") else {src["county_fips"]}
            self.assertTrue(fips <= counties, src["id"])
            self.assertTrue(set(src["measures"]) <= allowed, src["id"])
            self.assertIn("robbery", src["measures"])
            if src.get("date_type") == "text":
                self.assertIn("year_field", src)
                self.assertIn("month_field", src)

    def test_annual_context(self):
        a = X.load_annual_context()
        self.assertEqual(sum(a["fbi_active_shooter_incidents"]["values"].values()), 223)
        self.assertEqual(a["cfoi_workplace_homicides"]["values"]["2024"], 470)


class DistrictParsing(unittest.TestCase):
    def test_statute(self):
        page = ("<p>North Carolina is divided into three judicial districts. "
                "Eastern District (a) The Eastern District comprises the counties of Wake, "
                "Cumberland, those portions of Hoke, Moore, and Richmond counties encompassing "
                "the Fort Bragg Military Reservation, and that portion of Durham County "
                "encompassing the Federal Correctional Institution, Butner, North Carolina. "
                "Middle District (b) The Middle District comprises the counties of Durham "
                "(excluding that portion of Durham County encompassing the Federal Correctional "
                "Institution, Butner, North Carolina), Hoke (excluding that portion), and Moore. "
                "(June 25, 1948, ch. 646) Southern District (c) The Southern District comprises "
                "the counties of Nowhere.</p>")
        pairs = B.parse_statute(page, "NC")
        self.assertEqual(pairs, [("Wake", "NCE"), ("Cumberland", "NCE"), ("Durham", "NCM"),
                                 ("Hoke", "NCM"), ("Moore", "NCM")])

    def test_ust(self):
        page = ('<h2 id="CA">California</h2><table><tr><td>Alameda County</td><td>CAN</td></tr>'
                '<tr><td>Los Angeles County</td><td>CAC</td></tr></table><a href="#">top</a>'
                '<h2 id="CO">Colorado</h2><table><tr><td>All Counties</td><td>CO</td></tr></table>')
        got = B.parse_ust(page)
        self.assertEqual(got["CA"], [("Alameda County", "CAN"), ("Los Angeles County", "CAC")])
        self.assertEqual(got["CO"], [("All Counties", "CO")])

    def test_key(self):
        self.assertEqual(B.key("La Salle County"), B.key("LaSalle County"))
        self.assertEqual(B.key("Saint Clair"), B.key("St. Clair County"))
        self.assertEqual(B.key("Doña Ana County"), B.key("Dona Ana"))


class Doj(unittest.TestCase):
    def test_district(self):
        self.assertEqual(X.doj_district("https://www.justice.gov/usao-wdtx/pr/x"), "TXW")
        self.assertEqual(X.doj_district("https://www.justice.gov/usao-dco/pr/x"), "CO")
        self.assertEqual(X.doj_district("https://www.justice.gov/usao-dc/pr/x"), "DC")
        self.assertEqual(X.doj_district("https://www.justice.gov/usao-mdfl/pr/x"), "FLM")
        self.assertIsNone(X.doj_district("https://www.justice.gov/opa/pr/x"))

    def test_classify(self):
        base = {"teaser": "", "body": ""}
        self.assertIsNone(X.classify_doj({**base, "title": "Man Sentenced for Wire Fraud"}))
        self.assertIsNone(X.classify_doj({**base, "title": "Ransomware actor threatened to leak data"}))
        f = X.classify_doj({**base, "title": "Man Charged with Threatening Bank CEO on Facebook"})
        self.assertTrue(f["online"] and f["executive"] and f["financial"] and f["new_case"])
        f = X.classify_doj({**base, "title": "Man Sentenced for Threatening a Federal Judge"})
        self.assertTrue(f["officials"])
        self.assertFalse(f["new_case"])
        self.assertFalse(f["online"])

    def test_boilerplate_not_online(self):
        body = ("The defendant mailed a letter threatening the victim. "
                "Follow the office on X (formerly known as Twitter). "
                "More information is available online at https://www.justice.gov/usao.")
        f = X.classify_doj({"title": "Man Charged with Mailing Threats", "teaser": "", "body": body})
        self.assertFalse(f["online"])
        f = X.classify_doj({"title": "Man Charged with Threats", "teaser": "",
                            "body": "He sent threatening emails to the victim."})
        self.assertTrue(f["online"])

    def test_fetch_paginates_and_counts(self):
        def rel(day, title, slug="usao-wdtx"):
            ts = int(datetime(2026, 11, day, 5, tzinfo=timezone.utc).timestamp())
            return {"uuid": f"{day}{title}", "date": str(ts), "title": title, "teaser": "",
                    "body": "", "url": f"https://www.justice.gov/{slug}/pr/{day}"}
        pages = {
            ("threat", 0): [rel(20, "Man Charged with Threats"), rel(10, "Woman Sentenced for Threats")],
            ("threat", 1): [{"uuid": "old", "date": "1700000000", "title": "Old threat case",
                             "url": "https://www.justice.gov/usao-wdtx/pr/o"}],
        }

        def fake_get(url, *a, **k):
            from urllib.parse import parse_qs, urlparse
            q = parse_qs(urlparse(url).query)
            key = (q["parameters[title]"][0], int(q["page"][0]))
            return json.dumps({"results": pages.get(key, [])}).encode()
        with mock.patch.object(X, "_get", side_effect=fake_get), mock.patch.object(X.time, "sleep"):
            s, st = X.fetch_doj_threats("2026-11", "2026-11", {"TXW": "TX", "CO": "CO"})
        self.assertEqual(st["threat_releases"], 2)
        self.assertEqual(s[("national", "US", "threat_prosecutions", "doj_threat_releases")]["values"],
                         {"2026-11": 2.0})
        self.assertEqual(s[("district", "TXW", "threat_prosecutions", "doj_threat_new_cases")]["values"],
                         {"2026-11": 1.0})
        self.assertEqual(s[("district", "CO", "threat_prosecutions", "doj_threat_releases")]["values"],
                         {"2026-11": 0.0})
        self.assertEqual(s[("state", "TX", "threat_prosecutions", "doj_threat_releases")]["values"],
                         {"2026-11": 2.0})


class Ccc(unittest.TestCase):
    def test_rows_both_phases(self):
        p2 = ("date\tstate\tclaims\tclaims_summary\tarrests_any\tinjuries_crowd_any\t"
              "injuries_police_any\tproperty_damage_any\tsize_mean\tresolved_state\tfips_code\n"
              '2024-12-05\t"NY"\t"against Wells Fargo"\t"NA"\t1\t0\t0\t0\t50\t"NY"\t"36061"\n')
        p3 = ("date,state,resolved_state,fips_code,targets,claims_summary,arrests_any,"
              "participant_casualties_any,police_casualties_any,property_damage_any,size_mean\n"
              "2026-05-31,CA,CA,06037,city council,for housing,0,0,1,1,NA\n"
              "2026-05-02,CA,CA,NA,NA,NA,0,0,0,0,10\n")
        a = list(X.ccc_rows(p2, "\t"))[0]
        self.assertEqual((a["fips"], a["arrests"], a["financial"], a["size"]), ("36061", True, True, 50.0))
        b, c = list(X.ccc_rows(p3, ","))
        self.assertEqual((b["fips"], b["injuries"], b["property_damage"], b["size"]),
                         ("06037", True, True, None))
        self.assertIsNone(c["fips"])
        self.assertEqual(c["state"], "CA")

    def test_complete_through(self):
        p3 = ("date,state,resolved_state,fips_code,targets,claims_summary,arrests_any,"
              "participant_casualties_any,police_casualties_any,property_damage_any,size_mean\n"
              "2026-05-30,CA,CA,06037,NA,NA,0,0,0,0,NA\n")
        with mock.patch.object(X, "_dataverse_file", return_value=(p3.encode(), {})):
            s, st = X.fetch_ccc("2026-04", "2026-06", {})
        # Newest event 05-30 is not May's last day: May isn't complete.
        self.assertEqual(st["complete_through"], "2026-04")
        self.assertEqual(s[("county", "06037", "protest", "ccc_events")]["values"], {"2026-04": 0.0})


class Bankruptcy(unittest.TestCase):
    def _xlsx(self):
        import openpyxl
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["Report F-5A"])
        ws.append(["Circuit, District, and County", "County Code", "Total", "Ch7", "Ch11", "Ch13",
                   "Other", "Business", None, None, None, None, "Nonbusiness"])
        ws.append(["Total", None, 115, 0, 0, 0, 0, 15, 0, 0, 0, 0, 100, 0, 0, 0])
        ws.append(["LOS ANGELES", "06037", 100, 0, 0, 0, 0, 10, 0, 0, 0, 0, 90, 0, 0, 0])
        ws.append(["LOS ANGELES", "06037*", 5, 0, 0, 0, 0, "0", 0, 0, 0, 0, 5, 0, 0, 0])
        ws.append(["FAIRFIELD", "09001", 10, 0, 0, 0, 0, 5, 0, 0, 0, 0, 5, 0, 0, 0])
        ws.append(["CA", None, 105])
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()

    def test_parse_and_fetch(self):
        parsed = X.parse_f5a(self._xlsx())
        self.assertEqual(parsed["06037"], (105.0, 10.0, 95.0))
        page = b'<a href="/sites/default/files/document/bf_f5a_0930.2026.xlsx">Excel</a>'
        urls = []

        def fake_get(url, *a, **k):
            urls.append(url)
            return page if url.endswith("/f-5a") else self._xlsx()
        with mock.patch.object(X, "_get", side_effect=fake_get):
            s, st = X.fetch_bankruptcy("2026-07", "2026-09", {"09001": "09190"},
                                       {"06037", "09190"}, today=date(2026, 12, 18))
        self.assertEqual(st["quarters"], ["2026-09-30"])
        self.assertEqual(urls, [
            "https://www.uscourts.gov/data-news/data-tables/2026/09/30/bankruptcy-filings/f-5a",
            "https://www.uscourts.gov/sites/default/files/document/bf_f5a_0930.2026.xlsx"])
        self.assertEqual(s[("county", "09190", "economic_stress", "bankruptcy_filings_12m")]["values"],
                         {"2026-09": 10.0})
        self.assertEqual(s[("national", "US", "economic_stress", "bankruptcy_filings_12m")]["values"],
                         {"2026-09": 115.0})
        self.assertEqual(s[("state", "CA", "economic_stress", "bankruptcy_nonbusiness_12m")]["period"]
                         ["2026-09"], "12 months to 2026-09-30")

    def test_parse_error_is_an_error(self):
        page = b'<a href="/x/bf_f5a_0930.2026.xlsx">Excel</a>'
        with mock.patch.object(X, "_get", side_effect=lambda url, *a, **k: page
                               if url.endswith("/f-5a") else b"not a workbook"):
            s, st = X.fetch_bankruptcy("2026-07", "2026-09", {}, set(), today=date(2026, 12, 18))
        self.assertEqual(st["status"], "failed")
        self.assertIn("2026-09-30", st["errors"])
        self.assertEqual(st["not_yet_published"], [])

    def test_requirements_cover_imports(self):
        req = (ROOT / "scripts" / "requirements.txt").read_text().lower()
        self.assertIn("openpyxl", req)

    def test_unpublished_recent_quarter_not_missing(self):
        def boom(*a, **k):
            raise X.SourceError("404")
        with mock.patch.object(X, "_get", side_effect=boom):
            _, st = X.fetch_bankruptcy("2026-10", "2026-12", {}, set(), today=date(2027, 1, 10))
        self.assertEqual(st["not_yet_published"], ["2026-12-31"])
        self.assertEqual(st["missing"], [])


class CityCrime(unittest.TestCase):
    def test_timestamp_and_completeness(self):
        src = {"id": "c", "name": "PD", "jurisdiction": "City", "page": "p", "county_fips": "17031",
               "datasets": [{"url": "u"}], "date_field": "d", "count": "count(*)",
               "measures": {"robbery": "x", "bank_robbery": "y"}}
        calls = []

        def fake(url, q):
            calls.append(q)
            if "max(" in q:
                return [{"latest": "2026-11-15T00:00:00.000"}]
            if "(x)" in q:
                return [{"m": "2026-09-01T00:00:00.000", "n": "7"},
                        {"m": "2026-11-01T00:00:00.000", "n": "3"}]
            return []
        with mock.patch.object(X, "_soql", side_effect=fake):
            got = X._fetch_city(src, "2026-09", "2026-11", date(2026, 12, 18))
        # November isn't complete (data through 11-15): not reported.
        self.assertEqual(got["values"][("17031", "robbery")], {"2026-09": 7.0, "2026-10": 0.0})
        self.assertEqual(got["values"][("17031", "bank_robbery")], {"2026-09": 0.0, "2026-10": 0.0})
        self.assertIn("date_trunc_ym(d)", calls[1])

    def test_text_dates_and_groups(self):
        src = {"id": "c", "name": "PD", "jurisdiction": "City", "page": "p", "county_fips": None,
               "group_field": "boro", "group_county": {"BRONX": "36005"},
               "datasets": [{"url": "u"}], "date_field": "date1", "date_type": "text",
               "year_field": "year1", "month_field": "month1", "count": "count(*)",
               "measures": {"robbery": "x"}}
        calls = []

        def fake(url, q):
            calls.append(q)
            if "max(" in q:
                return [{"latest": "2026-12-01 00:00:00.000"}]
            return [{"y": "2026", "mo": "November", "g": "BRONX", "n": "4"},
                    {"y": "2026", "mo": "November", "g": "UNKNOWN", "n": "9"}]
        with mock.patch.object(X, "_soql", side_effect=fake):
            got = X._fetch_city(src, "2026-11", "2026-11", date(2026, 12, 18))
        self.assertEqual(got["values"][("36005", "robbery")], {"2026-11": 4.0})
        self.assertIn("date1 >= '2026-11-01'", calls[1])
        self.assertIn("year1 AS y, month1 AS mo", calls[1])


class FdicNtas(unittest.TestCase):
    def test_fdic(self):
        payload = {"data": [
            {"data": {"FAILDATE": "11/20/2026", "PSTALP": "IN", "QBFASSET": 5915451,
                      "NAME": "B", "CITYST": "EVANSVILLE, IN"}},
            {"data": {"FAILDATE": "01/17/2020", "PSTALP": "IL", "QBFASSET": 1, "NAME": "Old",
                      "CITYST": "X"}}]}
        with mock.patch.object(X, "_get", return_value=json.dumps(payload).encode()):
            s, st = X.fetch_fdic_failures("2026-10", "2026-11")
        self.assertEqual(s[("national", "US", "economic_stress", "bank_failures")]["values"],
                         {"2026-10": 0.0, "2026-11": 1.0})
        self.assertEqual(s[("state", "IN", "economic_stress", "bank_failures")]["values"]["2026-11"], 1.0)
        self.assertEqual(st["failures_in_window"], 1)

    def test_ntas(self):
        xml = (b'<?xml version="1.0"?><alerts><alert type="Bulletin" start="2026/12/01" '
               b'end="2027/03/01" href="https://www.dhs.gov/ntas/x"><summary>Heightened threat'
               b'</summary></alert></alerts>')
        with mock.patch.object(X, "_get", return_value=xml):
            n, st = X.fetch_ntas(datetime(2026, 12, 18, tzinfo=timezone.utc))
        self.assertEqual(n, {"as_of": "2026-12-18", "active": 1})
        self.assertEqual(st["alerts"][0]["type"], "Bulletin")
        with mock.patch.object(X, "_get", return_value=b'<?xml version="1.0"?><alerts>\n</alerts>'):
            n, _ = X.fetch_ntas(datetime(2026, 12, 18, tzinfo=timezone.utc))
        self.assertEqual(n["active"], 0)


class RollupIntegration(unittest.TestCase):
    def test_extra_rows_sections_outlook(self):
        months = [R.month_add("2026-11", -k) for k in range(8)]
        extra = {
            ("district", "TXW", "threat_prosecutions", "doj_threat_releases"):
                X._series({m: (6.0 if m == "2026-11" else 1.0) for m in months}, "press releases",
                          "DOJ", outlook=True),
            ("county", "48113", "police_reported_crime", "police_bank_robbery"):
                X._series({m: 0.0 for m in months}, "count", "Dallas PD", outlook=True),
            ("national", "US", "economic_stress", "bankruptcy_filings_12m"):
                X._series({"2026-09": 621111.0}, "filings (12 months)", "U.S. Courts",
                          count_like=False, period={"2026-09": "12 months to 2026-09-30"}),
        }
        ctx = {"ntas": {"as_of": "2026-12-18", "active": 0},
               "annual": {"fbi_active_shooter_incidents": {
                   "category": "workplace_violence", "unit": "incidents per year", "source": "FBI",
                   "values": {"2023": 48, "2024": 24}}}}
        counties = {"48113": {"fips": "48113", "name": "Dallas County", "state": "TX"}}
        cov = {c: {} for c in R.GDELT_CATEGORIES}
        t = R.rollup_month("2026-11", [], cov, counties, {}, extra, ctx)
        d = t["district"][0]
        self.assertEqual((d["geo_name"], d["state"], d["report_section"]),
                         ("Western District of Texas", "TX", R.SECTION_ONLINE))
        self.assertEqual(d["value"], 6.0)
        self.assertFalse(any(r["measure"] == "police_bank_robbery" for r in t["county"]))
        nat = {r["measure"]: r for r in t["national"]}
        self.assertEqual(nat["bankruptcy_filings_12m"]["latest_value"], 621111.0)
        self.assertEqual(nat["bankruptcy_filings_12m"]["latest_period"], "12 months to 2026-09-30")
        self.assertIsNone(nat["bankruptcy_filings_12m"]["value"])
        self.assertEqual(nat["ntas_active_bulletins"]["value"], 0)
        self.assertEqual(nat["fbi_active_shooter_incidents"]["yoy_change"], -24)
        self.assertEqual(nat["fbi_active_shooter_incidents"]["report_section"], R.SECTION_WORKPLACE)
        o = [r for r in t["outlook"] if r["basis"] == "doj_threat_releases"][0]
        self.assertEqual(o["rating"], "Elevated")   # 8 months suffice: 3 recent + 5 baseline
        self.assertEqual(o["baseline_months"], 5)
        self.assertEqual(o["report_section"], R.SECTION_ONLINE)

    def test_ntas_not_reported_for_old_months(self):
        t = R.rollup_month("2026-08", [], {c: {} for c in R.GDELT_CATEGORIES}, {}, {}, {},
                           {"ntas": {"as_of": "2026-12-18", "active": 2}})
        r = [x for x in t["national"] if x["measure"] == "ntas_active_bulletins"][0]
        self.assertIsNone(r["value"])
        self.assertEqual(r["latest_value"], 2)

    def test_sections(self):
        self.assertEqual(R.report_section("threat_prosecutions", "doj_executive_threat_releases"),
                         R.SECTION_EXECUTIVE)
        self.assertEqual(R.report_section("bank_incident"), R.SECTION_BANK)
        self.assertEqual(R.report_section("road_closure"), R.SECTION_OTHER)
        self.assertEqual(R.district_name("CO"), "District of Colorado")
        self.assertEqual(R.district_name("NCM"), "Middle District of North Carolina")


if __name__ == "__main__":
    unittest.main()


class FbiCde(unittest.TestCase):
    @staticmethod
    def _resp(name, counts, coverage=None, participated=None, max_date="12/2026"):
        actuals = {"United States Offenses": {}, f"{name} Offenses": counts}
        return {"offenses": {"actuals": actuals},
                "tooltips": {"Percent of Population Coverage": {name: coverage or {}}},
                "populations": {"participated_population": {name: participated or {}}},
                "cde_properties": {"max_data_date": {"UCR": max_date}}}

    def test_config(self):
        cfg = json.loads((ROOT / "reference" / "fbi_agencies.json").read_text())["agencies"]
        counties = {c["fips"]: c["state"] for c in
                    json.loads((ROOT / "reference" / "counties.json").read_text())}
        fips = [a["county_fips"] for a in cfg]
        self.assertEqual(len(fips), len(set(fips)), "one agency per county (series key)")
        for a in cfg:
            self.assertEqual(counties[a["county_fips"]], a["state"], a["agency_name"])
            self.assertIn(a["state"], X.STATE_NAMES)

    def test_parse(self):
        d = self._resp("Illinois", {"01-2026": 490, "05-2026": 129}, {"01-2026": 92.49},
                       {"01-2026": 11764195})
        counts, cov, part = X._cde_series(d, "Illinois")
        self.assertEqual(counts, {"2026-01": 490.0, "2026-05": 129.0})
        self.assertEqual(cov, {"2026-01": 92.49})
        self.assertEqual(part, {"2026-01": 11764195.0})

    def test_completeness(self):
        counts = {"2025-05": 470.0, "2026-04": 465.0, "2026-05": 129.0, "2026-06": 400.0,
                  "2026-07": 10.0, "2025-07": 12.0}
        cov = {"2026-04": 91.8, "2026-05": 90.4, "2026-06": 80.0, "2026-07": 90.0}
        vals, why = X.cde_completeness(counts, cov, {}, ["2026-04", "2026-05", "2026-06", "2026-07"],
                                       is_agency=False)
        self.assertEqual(vals, {"2026-04": 465.0, "2026-07": 10.0})  # small base: no YoY rule
        self.assertIn("under half", why["2026-05"])
        self.assertIn("coverage 80%", why["2026-06"])
        vals, why = X.cde_completeness({"2026-04": 5.0, "2026-05": 6.0}, {},
                                       {"2026-04": 1000.0, "2026-05": 0.0},
                                       ["2026-04", "2026-05"], is_agency=True)
        self.assertEqual(vals, {"2026-04": 5.0})
        self.assertEqual(why["2026-05"], "agency did not report")

    def test_fetch(self):
        calls = []
        ag_list = {"COOK": [{"ori": "ILCPD0000", "agency_name": "Chicago Police Department"}],
                   "HARRIS": [{"ori": "TXHPD0000", "agency_name": "Houston Police Dept."}]}
        cfg = {"agencies": [
            {"state": "IL", "agency_name": "Chicago Police Department", "county_fips": "17031",
             "ori": "ILCPD0000"},
            {"state": "TX", "agency_name": "Houston Police Department", "county_fips": "48201",
             "aliases": ["Houston Police Dept"]},
            {"state": "TX", "agency_name": "Nowhere Police Department", "county_fips": "48113"}]}
        months = {f"{m:02d}-2026": 100 for m in range(1, 12)}
        full_cov = {f"{m:02d}-2026": 95.0 for m in range(1, 12)}

        def fake(path, params, key):
            calls.append(path)
            if path.startswith("agency/byStateAbbr/"):
                return ag_list if path.endswith("TX") else {}
            if path.startswith("summarized/national"):
                return self._resp("United States", months, full_cov, max_date="11/2026")
            if path.startswith("summarized/state/"):
                st = path.split("/")[2]
                return self._resp(X.STATE_NAMES[st], months, full_cov)
            if path.startswith("summarized/agency/"):
                ori = path.split("/")[2]
                name = "Chicago Police Department" if ori == "ILCPD0000" else "Houston Police Dept."
                return self._resp(name, months, participated={k: 1.0 for k in months})
            raise AssertionError(path)
        with mock.patch.object(X, "_cde", side_effect=fake), \
                mock.patch.object(X, "REFERENCE", ROOT / "reference"), \
                mock.patch("monthly_extra.json.loads", wraps=json.loads), \
                mock.patch.object(X.Path, "read_text", lambda self: json.dumps(cfg)
                                  if self.name == "fbi_agencies.json" else open(self).read()):
            s, st = X.fetch_fbi_cde("2026-09", "2026-11", api_key="k")
        self.assertEqual(st["status"], "partial")  # one agency unresolved
        self.assertEqual(st["agencies_resolved"], 2)
        self.assertEqual(st["agencies_unresolved"], ["TX: Nowhere Police Department (0 matches)"])
        self.assertEqual(st["max_data_date"], "2026-12")
        nat = s[("national", "US", "police_reported_crime", "fbi_robbery")]
        self.assertEqual(nat["values"], {"2026-09": 100.0, "2026-10": 100.0, "2026-11": 100.0})
        self.assertEqual(nat["period"]["2026-11"], "2026-11 (provisional)")
        self.assertIn(("county", "48201", "police_reported_crime", "fbi_homicide"), s)
        self.assertIn(("state", "WY", "police_reported_crime", "fbi_reporting_coverage_pct"), s)
        self.assertNotIn(("county", "48201", "police_reported_crime", "fbi_reporting_coverage_pct"), s)
        # Every state and the nation, for each offense, plus one agency list
        # (TX; Chicago has a pinned ORI) and two agencies.
        self.assertEqual(len([c for c in calls if c.startswith("summarized/state/")]),
                         len(X.STATE_NAMES) * len(X.CDE_OFFENSES))
        self.assertEqual([c for c in calls if c.startswith("agency/")], ["agency/byStateAbbr/TX"])

    def test_rate_limit_stops(self):
        n = {"calls": 0}

        def fake(path, params, key):
            n["calls"] += 1
            if n["calls"] > 3:
                raise X.RateLimited("rate limited")
            return self._resp("United States", {"10-2026": 5}, {"10-2026": 95.0})
        with mock.patch.object(X, "_cde", side_effect=fake):
            s, st = X.fetch_fbi_cde("2026-10", "2026-10", api_key="k")
        self.assertTrue(st["rate_limited"])
        self.assertEqual(st["status"], "partial")
        self.assertEqual(n["calls"], 4)

    def test_no_key(self):
        s, st = X.fetch_fbi_cde("2026-10", "2026-10", api_key="")
        self.assertEqual((s, st["status"]), ({}, "skipped_no_auth"))
