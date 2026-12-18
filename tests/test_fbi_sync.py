"""FBI agency sync (scripts/fbi_sync.py) and its rollup loader (API mocked)."""

import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import fbi_sync as F  # noqa: E402
import monthly_extra as X  # noqa: E402

UTC = timezone.utc


def _ref(d: Path) -> Path:
    """A small reference set: two CA counties (one large, one small) and
    Connecticut's Western planning region."""
    r = d / "reference"
    r.mkdir()
    (r / "counties.json").write_text(json.dumps([
        {"fips": "06037", "name": "Los Angeles County", "state": "CA", "lat": 34.3, "lon": -118.2},
        {"fips": "06003", "name": "Alpine County", "state": "CA", "lat": 38.6, "lon": -119.8},
        {"fips": "09190", "name": "Western Connecticut Planning Region", "state": "CT",
         "lat": 41.3, "lon": -73.4},
        {"fips": "11001", "name": "District of Columbia", "state": "DC", "lat": 38.9, "lon": -77.0},
        {"fips": "36061", "name": "New York County", "state": "NY", "lat": 40.78, "lon": -73.97},
        {"fips": "36047", "name": "Kings County", "state": "NY", "lat": 40.64, "lon": -73.95},
    ]))
    (r / "place_county_parts.json").write_text(json.dumps({"places": {
        "3651000": {"state": "NY", "census_name": "New York city",
                    "parts": {"36061": 1_600_000, "36047": 2_400_000}}}}))
    (r / "legacy_fips.json").write_text(json.dumps({"legacy": {
        "09001": {"name": "Fairfield County, CT", "to": "09190"}}}))
    (r / "county_population.json").write_text(json.dumps({"counties": {
        "06037": 9_600_000, "06003": 1_200, "09190": 620_000, "11001": 700_000,
        "36061": 1_600_000, "36047": 2_600_000}}))
    (r / "places_100k.json").write_text(json.dumps({"places": [
        {"state": "CA", "census_name": "Alpineville city", "population": 120_000},
        {"state": "CA", "census_name": "Nowhere city", "population": 150_000}]}))
    (r / "fbi_agencies.json").write_text(json.dumps({"agencies": [
        {"state": "CA", "agency_name": "Los Angeles Police Department", "county_fips": "06037"},
        {"state": "DC", "agency_name": "Washington Police Department", "county_fips": "11001",
         "ori": "DCMPD0000"}]}))
    return r


LISTS = {
    "CA": {"LOS ANGELES": [
        {"ori": "CA0194200", "agency_name": "Los Angeles Police Department", "agency_type_name": "City",
         "counties": "LOS ANGELES", "latitude": 34.05, "longitude": -118.24, "state_abbr": "CA"},
        {"ori": "CA0190000", "agency_name": "Los Angeles County Sheriff's Office",
         "agency_type_name": "County", "counties": "LOS ANGELES", "latitude": 34.0,
         "longitude": -118.1, "state_abbr": "CA"},
        {"ori": "CAHP00000", "agency_name": "California Highway Patrol",
         "agency_type_name": "State Police", "counties": "LOS ANGELES", "state_abbr": "CA"}],
        "ALPINE": [
        {"ori": "CA0020000", "agency_name": "Alpine County Sheriff's Office",
         "agency_type_name": "County", "counties": "ALPINE", "state_abbr": "CA"},
        {"ori": "CA0020100", "agency_name": "Alpineville Police Department",
         "agency_type_name": "City", "counties": "ALPINE, LOS ANGELES", "state_abbr": "CA"}]},
    "CT": {"FAIRFIELD": [
        {"ori": "CT0011000", "agency_name": "Stamford Police Department", "agency_type_name": "City",
         "counties": "FAIRFIELD", "state_abbr": "CT"}]},
    "NY": {"NOT SPECIFIED": [
        {"ori": "NY0303000", "agency_name": "New York City Police Department", "agency_type_name": "City",
         "counties": "NOT SPECIFIED", "latitude": 40.71, "longitude": -74.0, "state_abbr": "NY"}]},
    "DC": {"NOT SPECIFIED": [
        {"ori": "DCMPD0000", "agency_name": "Washington Police Department", "agency_type_name": "City",
         "counties": "NOT SPECIFIED", "latitude": 38.89, "longitude": -77.01, "state_abbr": "DC"}]},
}


def _agency_resp(name, months, reported=True):
    act = {f"{m[5:7]}-{m[:4]}": 10 for m in months}
    pop = {f"{m[5:7]}-{m[:4]}": 1000 for m in months}
    part = {k: (1000 if reported else 0) for k in pop}
    return {"offenses": {"actuals": {f"{name} Offenses": act, f"{name} Clearances": {}}},
            "populations": {"population": {name: pop}, "participated_population": {name: part}},
            "cde_properties": {"max_data_date": {"UCR": "11/2026"}}}


# Census Geocoder stand-in: point -> county by nearest of a few known points.
GEO = {(34.05, -118.24): "06037", (38.89, -77.01): "11001", (40.71, -74.0): "36061",
       (35.0, -119.0): "06003"}


def fake_get(url, *a, **k):
    if "geocoding.geo.census.gov" not in url:
        raise AssertionError(url)
    import re
    x = float(re.search(r"x=([-0-9.]+)", url).group(1))
    y = float(re.search(r"y=([-0-9.]+)", url).group(1))
    f = GEO.get((round(y, 2), round(x, 2)))
    cs = [{"GEOID": f}] if f else []
    return json.dumps({"result": {"geographies": {"Counties": cs}}}).encode()


class Selection(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ref = _ref(Path(self.tmp.name))
        self.p = [mock.patch.object(F, "REFERENCE", self.ref),
                  mock.patch.object(X, "_get", side_effect=fake_get)]
        for x in self.p:
            x.start()

    def tearDown(self):
        for x in self.p:
            x.stop()
        self.tmp.cleanup()

    def test_agency_county(self):
        bs, cen = F._counties_by_state()
        a = LISTS["CT"]["FAIRFIELD"][0]
        self.assertEqual(F.agency_county(a, bs, cen), ("09190", "county_name"))  # legacy name
        a = LISTS["DC"]["NOT SPECIFIED"][0]
        self.assertEqual(F.agency_county(a, bs, cen), ("11001", "census_geocoder"))
        a = LISTS["CA"]["ALPINE"][1]  # multi-county: first listed
        self.assertEqual(F.agency_county(a, bs, cen)[0], "06003")
        self.assertEqual(F.agency_county({"state_abbr": "CA", "counties": "NOT SPECIFIED"}, bs, cen),
                         (None, "unmatched"))

    def test_place_base(self):
        self.assertEqual(F.place_base("Birmingham city"), "birmingham")
        self.assertEqual(F.place_base("Anchorage municipality"), "anchorage")
        self.assertEqual(F.place_base("Nashville-Davidson metropolitan government (balance)"),
                         "nashville davidson")
        self.assertEqual(F.place_base("Oklahoma City city"), "oklahoma city")
        self.assertEqual(F.place_base("Daly City city"), "daly city")
        self.assertEqual(F.place_bases("San Buenaventura (Ventura) city"),
                         ["san buenaventura", "ventura"])
        self.assertEqual(F.place_bases("Urban Honolulu CDP"), ["urban honolulu", "honolulu"])
        self.assertIn("birmingham police department", F.city_agency_names("birmingham"))
        self.assertIn("new york city police department", F.city_agency_names("new york"))
        self.assertIn("pittsburgh bureau of police", F.city_agency_names("pittsburgh"))

    def test_county_shares(self):
        bs, cen = F._counties_by_state()
        parts = json.loads((self.ref / "place_county_parts.json").read_text())["places"]
        idx = F._place_index(list(parts.values()))
        nypd = LISTS["NY"]["NOT SPECIFIED"][0]
        sh, how = F.county_shares(nypd, bs, cen, idx, {})
        self.assertEqual(how, "census_place_parts")
        self.assertEqual(sh, {"36061": 0.4, "36047": 0.6})
        lapd = LISTS["CA"]["LOS ANGELES"][0]
        self.assertEqual(F.county_shares(lapd, bs, cen, idx, {}), ({"06037": 1.0}, "county_name"))
        # Listed in two counties, not a multi-county place: the county holding
        # its location (Census Geocoder), not the first listed.
        multi = {"ori": "CA9", "agency_name": "Border Police Department", "agency_type_name": "City",
                 "counties": "ALPINE, LOS ANGELES", "latitude": 34.05, "longitude": -118.24,
                 "state_abbr": "CA"}
        cache = {}
        self.assertEqual(F.county_shares(multi, bs, cen, idx, cache), ({"06037": 1.0}, "census_geocoder"))
        self.assertEqual(cache, {"34.05000,-118.24000": "06037"})
        # Geocoder gives nothing: nearest listed centroid.
        multi2 = dict(multi, latitude=38.5, longitude=-119.7)
        self.assertEqual(F.county_shares(multi2, bs, cen, idx, {}), ({"06003": 1.0}, "nearest_centroid"))

    def test_build_selection(self):
        sel, st = F.build_selection(LISTS)
        by = {e["ori"]: e for e in sel}
        self.assertEqual(set(by), {"CA0194200", "CA0190000", "CA0020100", "CT0011000", "DCMPD0000",
                                   "NY0303000"})
        self.assertEqual(by["NY0303000"]["county_shares"], {"36061": 0.4, "36047": 0.6})
        self.assertEqual(by["NY0303000"]["county_fips"], "36047")
        self.assertEqual(st["multi_county_split"], 1)
        self.assertNotIn("CAHP00000", by)          # state police excluded
        self.assertNotIn("CA0020000", by)          # small county, not a big city
        self.assertEqual(by["CA0020100"]["reasons"], ["city_100k"])
        self.assertEqual(set(by["CA0194200"]["reasons"]), {"county_150k", "big_city_list"})
        self.assertIn("big_city_list", by["DCMPD0000"]["reasons"])
        self.assertEqual(st["agencies_excluded_statewide"], 1)
        self.assertEqual(st["cities_100k_without_own_department_list"], ["CA: Nowhere city"])
        self.assertEqual(st["big_city_list_unresolved"], [])
        self.assertEqual(st["city_only"], 1)


class Parsing(unittest.TestCase):
    def test_agency_rows(self):
        d = _agency_resp("Los Angeles Police Department", ["2026-01", "2026-02"])
        d["populations"]["participated_population"]["Los Angeles Police Department"]["02-2026"] = 0
        self.assertEqual(F.agency_rows(d), [("2026-01", 10, 1, 1000), ("2026-02", 10, 0, 1000)])
        self.assertEqual(F.agency_rows({"offenses": {"actuals": {}}}), [])

    def test_bank_value(self):
        d = {"offense_analysis": {"location_counts": {"Bank": 3, "Highway": 10},
                                  "location_average_value": {"Bank": 6482}}}
        self.assertEqual(F.bank_value(d), (3, 13, 6482))
        self.assertEqual(F.bank_value({"offense_analysis": {"location_counts": None}}),
                         (None, None, None))


class SyncRun(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.ref = _ref(base)
        self.out = base / "data" / "fbi"
        self.p = [mock.patch.object(F, "REFERENCE", self.ref),
                  mock.patch.object(F, "WINDOW_MONTHS", 3),
                  mock.patch.object(F, "REFRESH_MONTHS", 1),
                  mock.patch.object(X, "_get", side_effect=fake_get)]
        for x in self.p:
            x.start()
        self.calls = []
        self.fail_once = set()

    def tearDown(self):
        for x in self.p:
            x.stop()
        self.tmp.cleanup()

    def fake(self, path, params, key):
        self.calls.append(path)
        if path in self.fail_once:
            self.fail_once.discard(path)
            raise X.SourceError("boom")
        if path.startswith("agency/byStateAbbr/"):
            return LISTS.get(path.rsplit("/", 1)[1], {})
        if path.startswith("summarized/agency/"):
            return _agency_resp("Agency X", ["2026-09", "2026-10", "2026-11"])
        if path.startswith("supplemental/"):
            return {"offense_analysis": {"location_counts": {"Bank": 2, "Highway": 5}},
                    "cde_properties": {"max_data_date": {"UCR": "11/2026"}}}
        raise AssertionError(path)

    def run_sync(self, budget, now=datetime(2026, 12, 18, 9, tzinfo=UTC)):
        with mock.patch.object(X, "_cde", side_effect=self.fake):
            return F.sync("k", budget, now, self.out)

    def test_full_pass_with_budget_resume_and_retry(self):
        self.fail_once.add("summarized/agency/CT0011000/homicide")
        st = self.run_sync(30)
        self.assertEqual(st["last_run"]["stopped"], "budget")
        self.assertEqual(st["phase"], "lists")
        self.assertEqual(st["next_index"], 30)          # 30 state lists fetched
        n = 0
        while st["phase"] != "done" and n < 20:
            st = self.run_sync(30)
            n += 1
        self.assertEqual(st["phase"], "done")
        self.assertEqual(st["window_from"], "2026-09")
        self.assertEqual(st["window_to"], "2026-11")
        self.assertEqual(st["failed"], [])            # retried successfully
        sel = json.loads((self.out / "agencies.json").read_text())["agencies"]
        self.assertEqual(len(sel), 6)
        csv_text = (self.out / "agencies" / "CA" / "CA0194200.csv").read_text().splitlines()
        self.assertEqual(csv_text[0], "month,offense,count,reported,population")
        self.assertEqual(len(csv_text), 1 + 3 * 3)
        bank = (self.out / "bank_robbery.csv").read_text().splitlines()
        self.assertEqual(len(bank), 1 + (1 + len(F.STATES)) * 3)  # first pass: all months
        city = (self.out / "bank_robbery_agency.csv").read_text().splitlines()
        self.assertEqual(len(city), 1 + 2 * 3)        # LAPD + DC, 3 months
        self.assertEqual(json.loads((self.out / "geocode_cache.json").read_text()),
                         {"38.89000,-77.01000": "11001"})
        self.assertEqual(st["max_data_date"], "2026-11")

        # Done: a further run makes no calls and writes nothing.
        before = (self.out / "sync_state.json").read_text()
        self.calls.clear()
        self.run_sync(30)
        self.assertEqual(self.calls, [])
        self.assertEqual((self.out / "sync_state.json").read_text(), before)

        # New month: new pass; bank refreshes only REFRESH_MONTHS + new months.
        st = self.run_sync(10_000, now=datetime(2027, 1, 2, tzinfo=UTC))
        self.assertEqual(st["phase"], "done")
        self.assertEqual((st["window_from"], st["window_to"]), ("2026-10", "2026-12"))
        bank_calls = [c for c in self.calls if c.startswith("supplemental/state/")
                      or c.startswith("supplemental/national")]
        # 2026-10 and 2026-11 are stored; only 2026-12 (also the refresh month).
        self.assertEqual(len(bank_calls), 1 + len(F.STATES))

    def test_selection_rebuild_mid_pass(self):
        st = self.run_sync(10_000)
        self.assertEqual(st["phase"], "done")
        fetched = [c for c in self.calls if c.startswith("summarized/agency/")]
        self.assertEqual(len(fetched), 6 * 3)
        # Rules change (version bump) and a new agency qualifies.
        LISTS["CA"]["LOS ANGELES"].append(
            {"ori": "CA0199999", "agency_name": "New Agency", "agency_type_name": "City",
             "counties": "LOS ANGELES", "state_abbr": "CA"})
        try:
            for p in (self.out / "lists").glob("*.json"):
                p.unlink()
            for stn, lst in LISTS.items():
                (self.out / "lists" / f"{stn}.json").write_text(json.dumps(lst))
            self.calls.clear()
            with mock.patch.object(F, "SELECTION_VERSION", F.SELECTION_VERSION + 1):
                st = self.run_sync(10_000)
            fetched = [c for c in self.calls if c.startswith("summarized/agency/")]
            self.assertEqual(fetched, [f"summarized/agency/CA0199999/{o}" for o in F.OFFENSES])
            self.assertEqual(st["phase"], "done")
            self.assertIn("CA0199999", st["done_oris"])
        finally:
            LISTS["CA"]["LOS ANGELES"].pop()

    def test_rate_limit_stops_and_resumes(self):
        n = {"c": 0}

        def limited(path, params, key):
            n["c"] += 1
            if n["c"] == 5:
                raise X.RateLimited("429")
            return self.fake(path, params, key)
        with mock.patch.object(X, "_cde", side_effect=limited):
            st = F.sync("k", 100, datetime(2026, 12, 18, tzinfo=UTC), self.out)
        self.assertEqual(st["last_run"]["stopped"], "rate_limited")
        self.assertEqual(st["next_index"], 4)
        st = self.run_sync(10_000)
        self.assertEqual(st["phase"], "done")


class Loader(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        (self.d / "sync_state.json").write_text(json.dumps({
            "phase": "done", "pass_month": "2026-12", "window_from": "2025-11",
            "window_to": "2026-11", "max_data_date": "2026-12", "failed": [],
            "completed_at": "2026-12-19T00:00:00+00:00"}))
        sel = [
            {"ori": "A1", "name": "City PD", "state": "CA", "county_fips": "06037",
             "reasons": ["county_150k", "big_city_list"]},
            {"ori": "A2", "name": "Sheriff", "state": "CA", "county_fips": "06037",
             "reasons": ["county_150k"]},
            {"ori": "B1", "name": "Smalltown PD", "state": "CA", "county_fips": "06003",
             "reasons": ["city_100k"]},
        ]
        (self.d / "agencies.json").write_text(json.dumps({"agencies": sel}))
        months = [X.month_add("2026-11", -k) for k in range(13)]

        def write(ori, count, pop, reported):
            p = self.d / "agencies" / "CA" / f"{ori}.csv"
            p.parent.mkdir(parents=True, exist_ok=True)
            lines = ["month,offense,count,reported,population"]
            for m in months:
                for off in ("robbery", "aggravated-assault", "homicide"):
                    lines.append(f"{m},{off},{count(m)},{reported(m)},{pop}")
            p.write_text("\n".join(lines) + "\n")
        write("A1", lambda m: 100, 900_000, lambda m: 1)
        # The sheriff misses November: coverage 90% (900k of 1M) -> still reported.
        write("A2", lambda m: 10, 100_000, lambda m: 0 if m == "2026-11" else 1)
        write("B1", lambda m: 5, 120_000, lambda m: 0 if m == "2026-10" else 1)
        (self.d / "bank_robbery.csv").write_text(
            "geo,month,bank_robberies,robberies_by_location,bank_average_value\n"
            "US,2026-11,120,12000,6000\nCA,2026-11,15,1500,\n")
        (self.d / "bank_robbery_agency.csv").write_text(
            "ori,month,bank_robberies,robberies_by_location,bank_average_value\n"
            "A1,2026-11,3,100,\nB1,2026-10,1,5,\nB1,2026-11,2,5,\n")

    def tearDown(self):
        self.tmp.cleanup()

    def test_county_totals(self):
        s, st = X.load_fbi_sync("2026-09", "2026-11", self.d)
        self.assertEqual(st["status"], "ok")
        rob = s[("county", "06037", "police_reported_crime", "fbi_robbery")]
        self.assertEqual(rob["values"], {"2026-09": 110.0, "2026-10": 110.0, "2026-11": 100.0})
        self.assertEqual(rob["period"]["2026-11"], "2026-11 (provisional)")
        self.assertIn("all 2 local agencies", rob["source"])
        cov = s[("county", "06037", "police_reported_crime", "fbi_reporting_coverage_pct")]
        self.assertEqual(cov["values"]["2026-11"], 90.0)
        small = s[("county", "06003", "police_reported_crime", "fbi_robbery")]
        self.assertEqual(small["values"], {"2026-09": 5.0, "2026-11": 5.0})  # Oct: not reported
        self.assertIn("Smalltown PD only (not a county total)", small["source"])
        nat = s[("national", "US", "police_reported_crime", "fbi_bank_robbery")]
        self.assertEqual(nat["values"], {"2026-11": 120.0})
        city = s[("county", "06037", "police_reported_crime", "fbi_bank_robbery_city_pd")]
        self.assertEqual(city["values"], {"2026-11": 3.0})
        sm = s[("county", "06003", "police_reported_crime", "fbi_bank_robbery_city_pd")]
        self.assertEqual(sm["values"], {"2026-11": 2.0})   # October not reported: dropped

    def test_low_coverage_withheld(self):
        # Sheriff carries most of the population and misses November.
        sel = json.loads((self.d / "agencies.json").read_text())
        p = self.d / "agencies" / "CA" / "A1.csv"
        p.write_text(p.read_text().replace(",900000", ",50000"))
        s, _ = X.load_fbi_sync("2026-09", "2026-11", self.d)
        rob = s[("county", "06037", "police_reported_crime", "fbi_robbery")]
        self.assertNotIn("2026-11", rob["values"])       # coverage 33% < 85%
        self.assertEqual(sel["agencies"][0]["ori"], "A1")

    def test_apportioned_agency(self):
        sel = json.loads((self.d / "agencies.json").read_text())
        sel["agencies"][0]["county_shares"] = {"06037": 0.75, "06003": 0.25}
        (self.d / "agencies.json").write_text(json.dumps(sel))
        with mock.patch.object(X, "REFERENCE", self.d):
            (self.d / "county_population.json").write_text(json.dumps(
                {"counties": {"06037": 9_600_000, "06003": 1_200}}))
            s, _ = X.load_fbi_sync("2026-09", "2026-11", self.d)
        la = s[("county", "06037", "police_reported_crime", "fbi_robbery")]
        self.assertEqual(la["values"]["2026-09"], 85.0)     # 75 (City PD) + 10 (Sheriff)
        self.assertIn("apportioned shares of 1 agencies", la["source"])
        al = s[("county", "06003", "police_reported_crime", "fbi_robbery")]
        self.assertEqual(al["values"]["2026-09"], 30.0)     # 25 + Smalltown 5
        self.assertIn("not a county total", al["source"])

    def test_missing(self):
        s, st = X.load_fbi_sync("2026-09", "2026-11", self.d / "nope")
        self.assertEqual((s, st["status"]), ({}, "missing"))


if __name__ == "__main__":
    unittest.main()
