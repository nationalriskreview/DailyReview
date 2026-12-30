"""Incident log merging, month filing, windows and coverage (event_log)."""

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import event_log as E  # noqa: E402

UTC = timezone.utc


def _art(url, title, seen, **kw):
    a = {"url": url, "title": title, "domain": "news.com",
         "seendate": seen.strftime("%Y%m%d%H%M%S"),
         "sources": [{"url": url, "domain": "news.com"}],
         "llm_verified": True, "subtype": "robbery", "target_type": "financial_institution",
         "financial_institution": True, "violent": None, "fatalities": None,
         "injuries": None, "arrest": None, "event_date": None}
    a.update(kw)
    return a


class Windows(unittest.TestCase):
    now = datetime(2026, 12, 18, 9, 30, 41, tzinfo=UTC)

    def test_first_run(self):
        s, e, info = E.next_window(self.now, {"runs": []})
        self.assertEqual(e, datetime(2026, 12, 18, 9, 30, tzinfo=UTC))
        self.assertEqual(e - s, timedelta(hours=24))
        self.assertIsNone(info["gap_start"])

    def test_recent_high_water_keeps_24h(self):
        hw = (self.now - timedelta(hours=5)).isoformat()
        s, e, _ = E.next_window(self.now, {"gdelt_high_water": hw, "runs": []})
        self.assertEqual(e - s, timedelta(hours=24))

    def test_long_gap_extends_window(self):
        hw = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)
        s, e, info = E.next_window(self.now, {"gdelt_high_water": hw.isoformat(), "runs": []})
        self.assertEqual(s, hw)
        self.assertIsNone(info["gap_start"])

    def test_gap_beyond_lookback(self):
        hw = self.now - timedelta(hours=100)
        s, e, info = E.next_window(self.now, {"gdelt_high_water": hw.isoformat(), "runs": []})
        self.assertEqual(e - s, E.MAX_LOOKBACK)
        self.assertEqual(info["gap_start"], E._iso(hw))
        self.assertEqual(info["gap_end"], E._iso(s))

    def test_record_run_high_water(self):
        cov = {"gdelt_high_water": None, "runs": []}
        E.record_run(cov, {"mode": "daily", "gdelt_status": "failed",
                           "window_end": "2026-12-18T09:30:00+00:00"})
        self.assertIsNone(cov["gdelt_high_water"])
        E.record_run(cov, {"mode": "backfill", "gdelt_status": "ok",
                           "window_end": "2026-12-18T09:30:00+00:00"})
        self.assertIsNone(cov["gdelt_high_water"])
        E.record_run(cov, {"mode": "daily", "gdelt_status": "partial",
                           "window_end": "2026-12-18T09:30:00+00:00"})
        self.assertEqual(cov["gdelt_high_water"], "2026-12-18T09:30:00+00:00")
        E.record_run(cov, {"mode": "daily", "gdelt_status": "ok",
                           "window_end": "2026-12-17T09:30:00+00:00"})
        self.assertEqual(cov["gdelt_high_water"], "2026-12-18T09:30:00+00:00")

    def test_coverage_intervals(self):
        cov = {"runs": [
            {"mode": "daily", "gdelt_status": "ok", "llm_status": "ok",
             "categories": ["a", "b"], "window_start": "2026-12-01T00:00:00+00:00",
             "window_end": "2026-12-02T00:00:00+00:00"},
            {"mode": "daily", "gdelt_status": "ok", "llm_status": "partial",
             "categories": ["a", "b"], "window_start": "2026-12-01T20:00:00+00:00",
             "window_end": "2026-12-03T00:00:00+00:00"},
            {"mode": "daily", "gdelt_status": "failed", "categories": ["a"],
             "window_start": "2026-12-03T00:00:00+00:00",
             "window_end": "2026-12-04T00:00:00+00:00"},
            {"mode": "daily", "gdelt_status": "ok", "llm_status": "failed",
             "categories": ["a"], "window_start": "2026-12-04T00:00:00+00:00",
             "window_end": "2026-12-05T00:00:00+00:00"},
        ]}
        iv = E.covered_intervals(cov, ["a"])
        self.assertEqual(iv, [(datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 3, tzinfo=UTC))])
        self.assertTrue(E.is_covered(iv, datetime(2026, 12, 2, tzinfo=UTC), datetime(2026, 12, 3, tzinfo=UTC)))
        self.assertFalse(E.is_covered(iv, datetime(2026, 12, 2, tzinfo=UTC), datetime(2026, 12, 4, tzinfo=UTC)))
        self.assertEqual(E.covered_intervals(cov, ["c"]), [])
        self.assertEqual(E.first_daily_window_start(cov), datetime(2026, 12, 1, tzinfo=UTC))


class Incidents(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.t = datetime(2026, 12, 17, 18, 0, tzinfo=UTC)

    def tearDown(self):
        self.tmp.cleanup()

    def _rows(self, by_fips, when="2026-12-17T19:00:00+00:00"):
        return E.incidents_from_gdelt(by_fips, when, "daily")

    def test_group_counties(self):
        a = _art("u1", "Man robs Wells Fargo bank in Denver", self.t)
        b = dict(a, sources=a["sources"] + [{"url": "u1b", "domain": "other.com"}])
        rows = self._rows({"08031": {"bank_incident": [a]}, "08005": {"bank_incident": [b]}})
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["counties"], ["08005", "08031"])
        self.assertEqual(r["states"], ["CO"])
        self.assertEqual({s["url"] for s in r["sources"]}, {"u1", "u1b"})
        self.assertEqual(r["date"], "2026-12-17")
        self.assertEqual(r["seen_at"], "2026-12-17T18:00:00+00:00")

    def test_merge_idempotent_by_url(self):
        rows = self._rows({"08031": {"bank_incident": [_art("u1", "Bank robbed", self.t)]}})
        st1 = E.merge_into_log(rows, self.dir)
        st2 = E.merge_into_log(self._rows(
            {"08031": {"bank_incident": [_art("u1", "Bank robbed", self.t)]}},
            when="2026-12-18T19:00:00+00:00"), self.dir)
        self.assertEqual((st1["new"], st2["new"], st2["merged_url"]), (1, 0, 1))
        stored = E.load_month("2026-12", self.dir)
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["last_collected"], "2026-12-18T19:00:00+00:00")
        self.assertEqual(stored[0]["articles"], 1)

    def test_similar_merge(self):
        a = _art("u1", "Suspect robs Wells Fargo bank branch in Aurora", self.t)
        b = _art("u2", "Wells Fargo branch in Aurora robbed; suspect sought",
                 self.t + timedelta(hours=3), injuries=1)
        E.merge_into_log(self._rows({"08005": {"bank_incident": [a]}}), self.dir)
        st = E.merge_into_log(self._rows({"08005": {"bank_incident": [b]}}), self.dir)
        self.assertEqual(st["merged_similar"], 1)
        stored = E.load_month("2026-12", self.dir)
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["articles"], 2)
        self.assertEqual(stored[0]["injuries"], 1)
        self.assertEqual(stored[0]["merged_by"], ["similar"])

    def test_no_similar_merge_across_counties_or_time(self):
        a = _art("u1", "Suspect robs Wells Fargo bank branch in Aurora", self.t)
        b = _art("u2", "Suspect robs Wells Fargo bank branch in Aurora", self.t)
        c = _art("u3", "Suspect robs Wells Fargo bank branch in Aurora",
                 self.t + timedelta(hours=60))
        E.merge_into_log(self._rows({"08005": {"bank_incident": [a]}}), self.dir)
        E.merge_into_log(self._rows({"06037": {"bank_incident": [b]}}), self.dir)
        E.merge_into_log(self._rows({"08005": {"bank_incident": [c]}}), self.dir)
        self.assertEqual(len(E.load_month("2026-12", self.dir)), 3)

    def test_state_level_report_merges_with_county_in_same_state(self):
        a = _art("u1", "Bradley Airport confirms power outage amid long lines", self.t)
        b = _art("u2", "Power outage amid long lines confirmed by Bradley Airport", self.t)
        c = _art("u3", "Power outage amid long lines confirmed by Bradley Airport", self.t)
        E.merge_into_log(self._rows({"09110": {"utility_outage": [a]}}), self.dir)
        st = E.merge_into_log(self._rows({"ST:CT": {"utility_outage": [b]}}), self.dir)
        self.assertEqual(st["merged_similar"], 1)
        E.merge_into_log(self._rows({"ST:MA": {"utility_outage": [c]}}), self.dir)
        self.assertEqual(len(E.load_month("2026-12", self.dir)), 2)  # other state: separate

    def test_no_similar_merge_different_subtype_or_category(self):
        a = _art("u1", "Bank robbery suspect arrested in Aurora shooting", self.t)
        b = _art("u2", "Bank robbery suspect arrested in Aurora shooting", self.t,
                 subtype="shooting")
        E.merge_into_log(self._rows({"08005": {"bank_incident": [a]}}), self.dir)
        st = E.merge_into_log(self._rows({"08005": {"bank_incident": [b],
                                                    "workplace_violence": [dict(a)]}}), self.dir)
        self.assertEqual(st["new"], 2)

    def test_pacific_month_filing(self):
        # 2026-12-01 05:00 UTC is still Nov 30 in California.
        t = datetime(2026, 12, 1, 5, 0, tzinfo=UTC)
        E.merge_into_log(self._rows({"06037": {"protest": [_art("p", "Rally", t)]}}), self.dir)
        self.assertEqual(len(E.load_month("2026-11", self.dir)), 1)
        self.assertEqual(E.load_month("2026-11", self.dir)[0]["date"], "2026-11-30")
        self.assertFalse((self.dir / "2026-12.jsonl").exists())

    def test_verified_replaces_unverified(self):
        a = _art("u1", "Bank robbed", self.t, llm_verified=False, subtype=None)
        b = _art("u1", "Bank robbed", self.t, subtype="robbery", violent=False)
        E.merge_into_log(self._rows({"08031": {"bank_incident": [a]}}), self.dir)
        E.merge_into_log(self._rows({"08031": {"bank_incident": [b]}}), self.dir)
        r = E.load_month("2026-12", self.dir)[0]
        self.assertTrue(r["llm_verified"])
        self.assertEqual(r["subtype"], "robbery")
        self.assertFalse(r["violent"])

    def test_file_format_sorted_jsonl(self):
        arts = [_art(f"u{i}", f"Distinct title number {i} here", self.t - timedelta(hours=i))
                for i in range(3)]
        E.merge_into_log(self._rows({"08031": {"protest": arts}}), self.dir)
        lines = (self.dir / "2026-12.jsonl").read_text().splitlines()
        seen = [json.loads(x)["seen_at"] for x in lines]
        self.assertEqual(seen, sorted(seen))
        self.assertFalse(list(self.dir.glob("*.tmp")))

    def test_state_level_incident(self):
        a = _art("s1", "Man arrested for threatening CEO in Texas", self.t)
        rows = self._rows({"ST:TX": {"executive_threat": [a]}, "48201": {"executive_threat": []}})
        self.assertEqual(rows[0]["counties"], [])
        self.assertEqual(rows[0]["states"], ["TX"])
        self.assertEqual(rows[0]["geo_precision"], "state")
        E.merge_into_log(rows, self.dir)
        # The same URL later placed in a county: merged, precision upgraded.
        b = dict(a)
        st = E.merge_into_log(self._rows({"48201": {"executive_threat": [b]}}), self.dir)
        self.assertEqual(st["merged_url"], 1)
        r = E.load_month("2026-12", self.dir)[0]
        self.assertEqual(r["counties"], ["48201"])
        self.assertEqual(r["states"], ["TX"])
        self.assertEqual(r["geo_precision"], "county")

    def test_coverage_roundtrip(self):
        cov = E.load_coverage(self.dir)
        self.assertEqual(cov["runs"], [])
        E.record_run(cov, {"mode": "daily", "gdelt_status": "ok",
                           "window_start": "2026-12-17T09:00:00+00:00",
                           "window_end": "2026-12-18T09:00:00+00:00"})
        E.save_coverage(cov, self.dir)
        again = E.load_coverage(self.dir)
        self.assertEqual(again["gdelt_high_water"], "2026-12-18T09:00:00+00:00")
        self.assertEqual(len(again["runs"]), 1)


if __name__ == "__main__":
    unittest.main()
