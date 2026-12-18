"""End-to-end pieces with BigQuery/Gemini mocked: the collector's GDELT
section, output writing, backfill/import, and the schedule gate."""

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import build_outputs  # noqa: E402
import collect_digest  # noqa: E402
import event_log  # noqa: E402
import llm_filter  # noqa: E402
import backfill_events  # noqa: E402
import schedule_gate  # noqa: E402

UTC = timezone.utc


def _art(url, title, seen):
    return {"url": url, "title": title, "domain": "news.com",
            "seendate": seen.strftime("%Y%m%d%H%M%S"), "is_new": False,
            "sources": [{"url": url, "domain": "news.com"}]}


class TempEvents(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.events = Path(self.tmp.name) / "events"
        self.p = [mock.patch.object(event_log, "EVENTS_DIR", self.events),
                  mock.patch.object(event_log, "HISTORY_DIR", self.events / "history"),
                  mock.patch.object(llm_filter, "API_KEY", "k"),
                  mock.patch.object(llm_filter, "DELAY_BETWEEN_CALLS", 0)]
        for x in self.p:
            x.start()

    def tearDown(self):
        for x in self.p:
            x.stop()
        self.tmp.cleanup()


class CollectSection(TempEvents):
    def test_daily_section(self):
        now = datetime.now(UTC)
        recent = now - timedelta(hours=2)
        old = now - timedelta(hours=30)
        by_fips = {
            "08031": {"bank_incident": [_art("b1", "Man robs bank in Denver", recent)],
                      "online_threat": [_art("o1", "Threats posted online at bank", recent)],
                      "protest": [_art("p-old", "Rally downtown", old)]},
        }
        calls = {}

        def fake_collect(start, end):
            calls["window"] = (start, end)
            return json.loads(json.dumps(by_fips)), {
                "rows": 3, "bytes_processed": 123, "row_limit_hit": False,
                "window_start": start.isoformat(), "window_end": end.isoformat(),
                "titles_passed": {}, "counties_by_category": {}}

        def fake_gemini(prompt):
            return json.dumps({"match": True, "subtype": "other",
                               "target_type": "financial_institution",
                               "financial_institution": True, "violent": False,
                               "fatalities": None, "injuries": None, "arrest": None,
                               "event_date": None})
        ds = {}
        with mock.patch.object(collect_digest, "collect_gdelt_by_county", fake_collect), \
             mock.patch.object(llm_filter, "_call_gemini_once", fake_gemini):
            live = collect_digest._collect_gdelt_section([], False, ds)

        start, end = calls["window"]
        self.assertEqual(end - start, timedelta(hours=24))
        self.assertEqual(ds["gdelt"]["status"], "ok")
        self.assertEqual(ds["llm_filter_gemini"]["status"], "ok")
        self.assertEqual(ds["event_log"]["status"], "ok")
        self.assertEqual(ds["event_log"]["new"], 3)
        # Live feed: 24h only; the 30h-old protest is in the log, not the feed.
        self.assertEqual(live["08031"]["protest"], [])
        self.assertEqual(len(live["08031"]["bank_incident"]), 1)
        cov = event_log.load_coverage()
        self.assertEqual(len(cov["runs"]), 1)
        self.assertEqual(cov["gdelt_high_water"], cov["runs"][0]["window_end"])
        self.assertEqual(cov["runs"][0]["mode"], "daily")
        rows = [r for m in sorted(self.events.glob("*.jsonl"))
                for r in event_log.load_month(m.stem)]
        self.assertEqual({r["category"] for r in rows},
                         {"bank_incident", "online_threat", "protest"})
        self.assertTrue(all(r["llm_verified"] for r in rows))

        # Second run 1h later: overlapping window, same articles -> no new rows.
        with mock.patch.object(collect_digest, "collect_gdelt_by_county", fake_collect), \
             mock.patch.object(llm_filter, "_call_gemini_once", fake_gemini):
            ds2 = {}
            collect_digest._collect_gdelt_section([], False, ds2)
        self.assertEqual(ds2["event_log"]["new"], 0)
        self.assertEqual(ds2["event_log"]["merged_url"], 3)

    def test_gdelt_failure_recorded_without_advancing(self):
        def boom(start, end):
            raise RuntimeError("bq down")
        ds = {}
        with mock.patch.object(collect_digest, "collect_gdelt_by_county", boom):
            live = collect_digest._collect_gdelt_section([], False, ds)
        self.assertEqual(live, {})
        self.assertEqual(ds["gdelt"]["status"], "failed")
        cov = event_log.load_coverage()
        self.assertEqual(cov["runs"][0]["gdelt_status"], "failed")
        self.assertIsNone(cov["gdelt_high_water"])

    def test_skip(self):
        ds = {}
        self.assertEqual(collect_digest._collect_gdelt_section([], True, ds), {})
        self.assertEqual(ds["event_log"]["status"], "skipped")
        self.assertFalse((self.events / "coverage.json").exists())


class Outputs(unittest.TestCase):
    def test_write_all_pacific_date_and_buckets(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(build_outputs, "DATA_DIR", Path(d)):
            county = {"fips": "06037", "name": "Los Angeles", "state": "CA",
                      "lat": 34.0, "lon": -118.2}
            gd = {"06037": {"bank_incident": [{"title": "t", "url": "https://x/1"}]}}
            # 2026-12-18 06:00 UTC = 2026-12-17 22:00 Pacific.
            fixed = datetime(2026, 12, 18, 6, 0, tzinfo=UTC)

            class FakeDT(datetime):
                @classmethod
                def now(cls, tz=None):
                    return fixed if tz else fixed.replace(tzinfo=None)
            with mock.patch.object(build_outputs, "datetime", FakeDT):
                build_outputs.write_all(
                    counties=[county], boroughs=[], weather_by_fips={}, forecast_by_fips={},
                    forecast_conditions_by_fips={}, air_quality_by_fips={},
                    gdelt_by_fips=gd, wildfires_by_fips={}, transit_by_fips={},
                    amtrak_by_fips={}, faa_by_fips={}, fema_by_fips={}, disease_by_fips={},
                    national={}, data_sources={})
            nat = json.loads((Path(d) / "national.json").read_text())
            self.assertEqual(nat["date"], "2026-12-17")
            self.assertEqual(nat["schema_version"], "2.0")
            self.assertTrue((Path(d) / "archive" / "2026-12-17.json").exists())
            c = json.loads((Path(d) / "counties" / "06037.json").read_text())
            for cat in ("bank_incident", "workplace_violence", "executive_threat",
                        "online_threat", "protest", "weather"):
                self.assertIn(cat, c["alerts"])
            self.assertEqual(c["alert_count"], 1)
            summ = json.loads((Path(d) / "today-summary.json").read_text())
            self.assertIn("bank_incident", summ["data_windows"])


class Backfill(TempEvents):
    def _live_start(self, when):
        cov = event_log.load_coverage()
        event_log.record_run(cov, {"mode": "daily", "gdelt_status": "ok", "llm_status": "ok",
                                   "categories": ["x"], "window_start": when.isoformat(),
                                   "window_end": (when + timedelta(hours=24)).isoformat()})
        event_log.save_coverage(cov)

    def test_requires_live_start(self):
        with self.assertRaises(SystemExit):
            backfill_events._history_end(datetime(2026, 12, 1, tzinfo=UTC))
        # Read-only modes may run before live collection starts.
        d = datetime(2026, 12, 1, tzinfo=UTC)
        self.assertEqual(backfill_events._history_end(d, required=False), d)

    def test_estimate_before_launch(self):
        with mock.patch.object(backfill_events, "estimate_bytes", return_value=2_500_000_000), \
             mock.patch.object(backfill_events, "_build_client", return_value=None), \
             redirect_stdout(io.StringIO()) as out:
            backfill_events.main(["estimate", "--start", "2026-11-01", "--end", "2026-11-04"])
        s = json.loads(out.getvalue())
        self.assertEqual(s["chunks"], 3)
        self.assertEqual(s["total_gb"], 7.5)

    def test_run_chunks_budget_and_resume(self):
        self._live_start(datetime(2026, 12, 3, 12, 0, tzinfo=UTC))
        seen_windows = []

        def fake_collect(a, b, cats, max_gb=None, client=None):
            seen_windows.append((a, b))
            t = a + timedelta(hours=6)
            return ({"08031": {"bank_incident": [_art(f"b{a.day}", "Bank robbed in Denver", t),
                                                 _art(f"c{a.day}", "Credit union held up", t)]}},
                    {"rows": 2, "bytes_processed": 10, "row_limit_hit": False})
        verdict = json.dumps({"match": True, "subtype": "robbery",
                              "target_type": "financial_institution",
                              "financial_institution": True, "violent": False,
                              "fatalities": None, "injuries": None, "arrest": None,
                              "event_date": None})
        with mock.patch.object(backfill_events, "collect_gdelt_by_county", fake_collect), \
             mock.patch.object(backfill_events, "estimate_bytes", return_value=10), \
             mock.patch.object(backfill_events, "_build_client", return_value=None), \
             mock.patch.object(llm_filter, "_call_gemini_once", return_value=verdict), \
             redirect_stdout(io.StringIO()) as out:
            backfill_events.main(["run", "--start", "2026-12-01", "--end", "2026-12-10",
                                  "--categories", "bank_incident", "--max-llm-calls", "3"])
        summary = json.loads(out.getvalue())
        # End clamped to live start (Dec 3 12:00) -> chunks Dec1, Dec2, Dec3 00-12.
        self.assertEqual(summary["history_end"], "2026-12-03T12:00:00+00:00")
        # 3 calls: chunk 1 uses 2, chunk 2 needs 2 > 1 left -> stop at Dec 2.
        self.assertEqual(summary["chunks_done"], 1)
        self.assertEqual(summary["resume_from"], "2026-12-02")
        self.assertIn("LLM budget", summary["stopped"])
        # Seen 2026-12-01 06:00 UTC = Nov 30 Pacific -> filed in 2026-11.
        hist = [r for m in ("2026-11", "2026-12")
                for r in event_log.load_month(m, self.events / "history")]
        self.assertEqual(len(hist), 2)
        self.assertEqual({r["date"] for r in hist}, {"2026-11-30"})
        self.assertTrue(all(r["source"] == "backfill" for r in hist))
        self.assertFalse(any(p.name.endswith(".jsonl") for p in self.events.glob("*.jsonl")))

        # Resume: chunk 1 is covered and skipped; the rest completes.
        with mock.patch.object(backfill_events, "collect_gdelt_by_county", fake_collect), \
             mock.patch.object(backfill_events, "estimate_bytes", return_value=10), \
             mock.patch.object(backfill_events, "_build_client", return_value=None), \
             mock.patch.object(llm_filter, "_call_gemini_once", return_value=verdict), \
             redirect_stdout(io.StringIO()) as out:
            backfill_events.main(["run", "--start", "2026-12-01", "--end", "2026-12-10",
                                  "--categories", "bank_incident", "--max-llm-calls", "50"])
        s2 = json.loads(out.getvalue())
        self.assertEqual(s2["chunks_already_covered"], 1)
        self.assertEqual(s2["chunks_done"], 2)
        self.assertIsNone(s2["stopped"])
        self.assertEqual(seen_windows[-1], (datetime(2026, 12, 3, tzinfo=UTC),
                                            datetime(2026, 12, 3, 12, 0, tzinfo=UTC)))

    def test_oversized_chunk_split_into_days(self):
        self._live_start(datetime(2026, 12, 20, tzinfo=UTC))
        windows = []

        def fake_collect(a, b, cats, max_gb=None, client=None):
            windows.append((a, b))
            days = (b - a).days
            arts = [_art(f"b{a.day}-{i}", f"Bank robbed number {i}", a + timedelta(hours=6))
                    for i in range(2 * days)]
            return ({"08031": {"bank_incident": arts}},
                    {"rows": len(arts), "bytes_processed": 10, "row_limit_hit": False})
        verdict = json.dumps({"match": True, "subtype": "robbery",
                              "target_type": "financial_institution",
                              "financial_institution": True, "violent": False,
                              "fatalities": None, "injuries": None, "arrest": None,
                              "event_date": None})
        with mock.patch.object(backfill_events, "collect_gdelt_by_county", fake_collect), \
             mock.patch.object(backfill_events, "estimate_bytes", return_value=10), \
             mock.patch.object(backfill_events, "_build_client", return_value=None), \
             mock.patch.object(llm_filter, "_call_gemini_once", return_value=verdict), \
             redirect_stdout(io.StringIO()) as out:
            # A 3-day chunk needs 6 calls > budget 5: split; days need 2 each.
            backfill_events.main(["run", "--start", "2026-12-01", "--end", "2026-12-04",
                                  "--categories", "bank_incident", "--chunk-days", "3",
                                  "--max-llm-calls", "5"])
        s = json.loads(out.getvalue())
        self.assertEqual(s["chunks_split_into_days"], 1)
        self.assertEqual(s["chunks_done"], 2)          # Dec 1, Dec 2 (4 calls)
        self.assertEqual(s["resume_from"], "2026-12-03")
        self.assertEqual(windows[0], (datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 4, tzinfo=UTC)))
        self.assertEqual(windows[1], (datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 2, tzinfo=UTC)))

    def test_import_archive(self):
        live = datetime(2026, 12, 18, 8, 0, tzinfo=UTC)
        self._live_start(live)
        arch = Path(self.tmp.name) / "archive"
        arch.mkdir()

        def snap(gen, items):
            return {"generated_at": gen.isoformat(), "data_windows": {"protest": "24h"},
                    "data_sources": {"gdelt": {"status": "ok"},
                                     "llm_filter_gemini": {"status": "ok"}},
                    "counties": {"06037": {"alerts": {"protest": items, "weather": [{}]}}}}
        g1 = datetime(2026, 12, 16, 9, 0, tzinfo=UTC)
        g2 = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
        (arch / "2026-12-16.json").write_text(json.dumps(snap(g1, [
            _art("p1", "Rally at city hall", g1 - timedelta(hours=3))])))
        (arch / "2026-12-18.json").write_text(json.dumps(snap(g2, [
            _art("p1", "Rally at city hall", g1 - timedelta(hours=3)),
            _art("p2", "March downtown", g2 - timedelta(hours=10)),
            _art("p3", "Vigil tonight", g2 - timedelta(minutes=30))])))
        with mock.patch.object(backfill_events, "ARCHIVE_DIR", arch), \
                redirect_stdout(io.StringIO()) as out:
            backfill_events.main(["import-archive"])
        s = json.loads(out.getvalue())
        self.assertEqual(s["snapshots_imported"], 2)
        self.assertEqual(s["items_after_live_start_dropped"], 1)  # p3 seen after live start
        hist = event_log.load_month("2026-12", self.events / "history")
        self.assertEqual(sorted(r["url"] for r in hist), ["p1", "p2"])
        self.assertTrue(all(r["llm_verified"] is None for r in hist))
        cov = event_log.load_coverage(self.events / "history")
        self.assertTrue(all(r["approximate"] for r in cov["runs"]))
        self.assertEqual(cov["runs"][-1]["window_end"], live.isoformat())
        # Idempotent.
        with mock.patch.object(backfill_events, "ARCHIVE_DIR", arch), \
                redirect_stdout(io.StringIO()) as out:
            backfill_events.main(["import-archive"])
        self.assertEqual(json.loads(out.getvalue())["snapshots_imported"], 0)


class Gate(unittest.TestCase):
    def test_counts_only_this_branch(self):
        urls = []

        def fake_get(url, token):
            urls.append(url)
            return {"workflow_runs": []}
        env = {"GH_TOKEN": "t", "GITHUB_REPOSITORY": "o/r", "GITHUB_RUN_ID": "1",
               "GITHUB_WORKFLOW_REF": "o/r/.github/workflows/daily-digest.yml@refs/heads/main",
               "GITHUB_REF_NAME": "feat/x"}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(schedule_gate, "_gh_get", fake_get):
            n = schedule_gate.count_attempts_today(datetime.now(UTC))
        self.assertEqual(n, 0)
        self.assertIn("&branch=feat%2Fx", urls[0])
        self.assertIn("/workflows/daily-digest.yml/runs", urls[0])


if __name__ == "__main__":
    unittest.main()
