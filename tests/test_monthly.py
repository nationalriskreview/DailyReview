"""Monthly rollup and economic sources (network mocked)."""

import csv
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import monthly_rollup as R  # noqa: E402
import monthly_sources as S  # noqa: E402
import event_log as E  # noqa: E402

UTC = timezone.utc


def _row(eid, cat, date, counties=(), states=None, verified=True, **kw):
    states = states if states is not None else sorted({E._STATE_FIPS_TO_POSTAL[c[:2]] for c in counties})
    r = {"event_id": eid, "category": cat, "date": date, "counties": list(counties),
         "states": states, "llm_verified": verified, "subtype": None,
         "financial_institution": False, "violent": None, "fatalities": None,
         "injuries": None, "title": eid, "url": f"https://x/{eid}", "sources": [],
         "source": "daily"}
    r.update(kw)
    return r


def _full_coverage(months, cats=("protest", "bank_incident")):
    runs = []
    for m in months:
        a, b = R.month_bounds_utc(m)
        runs.append({"mode": "daily", "gdelt_status": "ok", "llm_status": "ok",
                     "categories": list(cats), "window_start": a.isoformat(),
                     "window_end": b.isoformat()})
    return {"runs": runs}


class Months(unittest.TestCase):
    def test_add(self):
        self.assertEqual(R.month_add("2026-01", -1), "2025-12")
        self.assertEqual(R.month_add("2026-12", 1), "2027-01")
        self.assertEqual(R.month_add("2026-05", -24), "2024-05")

    def test_bounds_pacific(self):
        a, b = R.month_bounds_utc("2026-11")
        self.assertEqual(a, datetime(2026, 11, 1, 7, 0, tzinfo=UTC))   # PDT
        self.assertEqual(b, datetime(2026, 12, 1, 8, 0, tzinfo=UTC))   # PST

    def test_latest_complete(self):
        now = datetime(2026, 12, 1, 7, 30, tzinfo=UTC)  # Nov 30 23:30 Pacific
        self.assertEqual(R.latest_complete_months(now), ["2026-10", "2026-09"])
        now = datetime(2026, 12, 1, 8, 30, tzinfo=UTC)  # Dec 1 00:30 Pacific
        self.assertEqual(R.latest_complete_months(now), ["2026-11", "2026-10"])


class Coverage(unittest.TestCase):
    def test_partial_and_merged(self):
        a, b = R.month_bounds_utc("2026-11")
        half = a + (b - a) / 2
        cov1 = {"runs": [{"mode": "daily", "gdelt_status": "ok", "llm_status": "ok",
                          "categories": ["protest"], "window_start": a.isoformat(),
                          "window_end": half.isoformat()}]}
        # Overlapping history window must not double count.
        cov2 = {"runs": [{"mode": "archive_import", "gdelt_status": "ok", "llm_status": "ok",
                          "categories": ["protest"],
                          "window_start": (half - timedelta(days=2)).isoformat(),
                          "window_end": half.isoformat()}]}
        c = R.coverage_by_month([cov1, cov2], ["2026-11", "2026-10"])
        self.assertAlmostEqual(c["protest"]["2026-11"], 0.5, places=3)
        self.assertEqual(c["protest"]["2026-10"], 0.0)
        self.assertEqual(c["bank_incident"]["2026-11"], 0.0)


class IncidentCounting(unittest.TestCase):
    def test_series(self):
        cs = {"06037": "CA", "06059": "CA", "48201": "TX"}
        rows = [_row("a", "bank_incident", "2026-11-03", ["06037", "06059"],
                     financial_institution=True, violent=True, fatalities=1, subtype="robbery"),
                _row("b", "bank_incident", "2026-11-04", ["06037"], verified=False),
                _row("c", "bank_incident", "2026-11-05", [], states=["TX"]),
                _row("d", "bank_incident", "2026-11-06", ["99999"], states=["XX"]),
                _row("e", "bank_incident", "2026-10-30", ["06037"], verified=None)]
        s = R.incident_series(rows, cs)
        self.assertEqual(s[("county", "06037", "bank_incident", "incidents")],
                         {"2026-11": 1, "2026-10": 1})
        self.assertEqual(s[("county", "06037", "bank_incident", "incidents_unverified")]["2026-11"], 1)
        # Multi-county incident counted once in its state.
        self.assertEqual(s[("state", "CA", "bank_incident", "incidents")]["2026-11"], 1)
        self.assertEqual(s[("state", "TX", "bank_incident", "incidents")]["2026-11"], 1)
        self.assertEqual(s[("national", "US", "bank_incident", "incidents")]["2026-11"], 3)
        self.assertEqual(s[("national", "US", "bank_incident", "fatalities")]["2026-11"], 1)
        self.assertEqual(s[("national", "US", "bank_incident", "incidents:robbery")]["2026-11"], 1)
        self.assertNotIn(("county", "99999", "bank_incident", "incidents"), s)


class Trend(unittest.TestCase):
    def test_basic(self):
        s = {R.month_add("2026-11", -k): 2.0 for k in range(1, 25)}
        s["2026-11"] = 9.0
        t = R.trend(s, "2026-11", count_like=True)
        self.assertEqual(t["prev_value"], 2.0)
        self.assertEqual(t["mom_change"], 7.0)
        self.assertEqual(t["baseline_months"], 24)
        self.assertEqual(t["baseline_sd"], round(2 ** 0.5, 4))  # Poisson fallback
        self.assertEqual(t["flag"], "elevated")

    def test_min_count_and_history(self):
        s = {R.month_add("2026-11", -k): 0.2 for k in range(1, 25)}
        s["2026-11"] = 2.0
        self.assertIsNone(R.trend(s, "2026-11", True)["flag"])  # below FLAG_MIN_COUNT
        short = {"2026-10": 1.0, "2026-11": 5.0}
        t = R.trend(short, "2026-11", True)
        self.assertIsNone(t["z_score"])
        self.assertEqual(t["baseline_months"], 1)

    def test_empty_baseline_then_spike(self):
        s = {R.month_add("2026-11", -k): 0.0 for k in range(1, 13)}
        s["2026-11"] = 4.0
        self.assertEqual(R.trend(s, "2026-11", True)["flag"], "elevated")


class Outlook(unittest.TestCase):
    def _series(self, base, recent):
        s = {R.month_add("2026-11", -k): base for k in range(3, 27)}
        for k, v in enumerate(recent):
            s[R.month_add("2026-11", -k)] = v
        return s

    def test_elevated_stable_lowered(self):
        self.assertEqual(R.incident_outlook(self._series(1.0, [5, 4, 6]), "2026-11")["rating"], "Elevated")
        self.assertEqual(R.incident_outlook(self._series(4.0, [4, 5, 3]), "2026-11")["rating"], "Stable")
        self.assertEqual(R.incident_outlook(self._series(9.0, [1, 0, 2]), "2026-11")["rating"], "Lowered")

    def test_insufficient(self):
        s = {"2026-11": 1.0, "2026-10": 1.0, "2026-09": 1.0}
        o = R.incident_outlook(s, "2026-11")
        self.assertEqual(o["rating"], "Insufficient data")
        self.assertEqual(R.incident_outlook({"2026-11": 1.0}, "2026-11")["rating"],
                         "Insufficient data")

    def test_likelihood(self):
        o = R.incident_outlook(self._series(1.0, [1, 1, 1]), "2026-11")
        self.assertEqual((o["likelihood_hint"], o["likelihood_label"]), (5, "Expected"))
        self.assertEqual(R.likelihood(0.25), (3, "Possible"))
        self.assertEqual(R.likelihood(0.05), (1, "Rare"))
        self.assertEqual(R.likelihood(1 / 3), (4, "Likely"))
        self.assertEqual(R.likelihood(None), (None, None))

    def test_economic(self):
        u = {R.month_add("2026-10", -k): 4.0 for k in range(12, 16)}
        u.update({R.month_add("2026-10", -k): 4.8 for k in range(0, 3)})
        o = R.economic_outlook(u, "2026-11")  # latest data <= Nov is Oct
        self.assertEqual(o["rating"], "Elevated")
        self.assertEqual(o["period"], "2026-10")
        o = R.economic_outlook({"2026-10": 4.0}, "2026-11")
        self.assertEqual(o["rating"], "Insufficient data")
        stable = {R.month_add("2026-11", -k): 4.0 for k in range(0, 16)}
        self.assertEqual(R.economic_outlook(stable, "2026-11", {"2026-11": 1.5})["rating"], "Elevated")
        self.assertEqual(R.economic_outlook(stable, "2026-11", {"2026-11": -0.5})["rating"], "Stable")


class Fixes(unittest.TestCase):
    def test_avg3_tolerates_one_gap(self):
        u = {R.month_add("2026-11", -k): 4.0 for k in range(0, 16)}
        del u["2025-10"]  # BLS published no October 2025 data
        sig, reason, period = R.unemployment_signal(u, "2026-11")
        self.assertEqual((sig, period), ("stable", "2026-11"))
        del u["2025-11"]
        self.assertEqual(R.unemployment_signal(u, "2026-11")[0], "insufficient")

    def test_latest_at_or_before(self):
        q, p = S.to_monthly({"2026-07-01": 2.5, "2026-04-01": 2.4}, "quarterly", None)
        self.assertEqual(R.latest_at_or_before(q, "2026-11", p), (2.5, "2026Q3"))
        self.assertEqual(R.latest_at_or_before(q, "2026-03", p), (None, ""))

    def test_partial_months_excluded_from_trend(self):
        cs = {"06037": "CA"}
        months = [R.month_add("2026-11", -k) for k in range(12)]
        rows = [_row(f"{m}-a", "protest", f"{m}-10", ["06037"]) for m in months]
        cov = {"protest": {m: 1.0 for m in months}}
        cov["protest"]["2026-08"] = 0.2           # badly covered month
        cov["protest"]["2026-11"] = 0.3           # target month itself
        for c in R.GDELT_CATEGORIES:
            cov.setdefault(c, {})
        counties = {"06037": {"fips": "06037", "name": "Los Angeles County", "state": "CA"}}
        t = R.rollup_month("2026-11", rows, cov, counties, {})
        inc = [r for r in t["county"] if r["measure"] == "incidents"][0]
        self.assertEqual(inc["value"], 1.0)          # reported despite low coverage
        self.assertEqual(inc["baseline_months"], 10)  # 11 earlier months minus August
        self.assertIsNone(inc["z_score"])             # target month not comparable
        adj = [r for r in t["county"] if r["measure"] == "incidents_adjusted"]
        self.assertTrue(adj and adj[0]["value"] is None)


class Sources(unittest.TestCase):
    def test_parse_fred(self):
        t = "observation_date,X\n2026-01-01,1.5\n2026-02-01,.\n2026-03-01,\n2026-04-01,2\n"
        self.assertEqual(S.parse_fred_csv(t), {"2026-01-01": 1.5, "2026-04-01": 2.0})

    def test_to_monthly(self):
        w = {"2026-11-06": 1.0, "2026-11-13": 3.0, "2026-12-04": 5.0}
        m, p = S.to_monthly(w, "weekly", "mean")
        self.assertEqual(m, {"2026-11": 2.0, "2026-12": 5.0})
        self.assertEqual(p["2026-11"], "2026-11 (2 wk)")
        q, p = S.to_monthly({"2026-07-01": 2.5}, "quarterly", None)
        self.assertEqual(q, {"2026-07": 2.5, "2026-08": 2.5, "2026-09": 2.5})
        self.assertEqual(p["2026-09"], "2026Q3")
        y, _ = S.to_monthly({"2025-11-01": 100.0, "2026-11-01": 103.0}, "monthly", "yoy_pct")
        self.assertEqual(y, {"2026-11": 3.0})

    def test_parse_bls(self):
        payload = {"status": "REQUEST_SUCCEEDED", "message": ["No Data Available for Series X"],
                   "Results": {"series": [{"seriesID": "LAUCN060370000000003", "data": [
                       {"year": "2026", "period": "M10", "value": "4.6", "footnotes": [{"code": "P"}]},
                       {"year": "2026", "period": "M09", "value": "4.5", "footnotes": [{}]},
                       {"year": "2025", "period": "M13", "value": "5.0", "footnotes": []},
                       {"year": "2025", "period": "M12", "value": "-", "footnotes": []}]}]}}
        v, pre, msgs = S.parse_bls_response(payload)
        self.assertEqual(v["LAUCN060370000000003"], {"2026-10": 4.6, "2026-09": 4.5})
        self.assertEqual(pre["LAUCN060370000000003"], {"2026-10"})
        with self.assertRaises(S.SourceError):
            S.parse_bls_response({"status": "REQUEST_NOT_PROCESSED",
                                  "message": ["daily threshold reached"]})

    def test_county_needs_key(self):
        data, st = S.fetch_county_unemployment([f"{i:05d}" for i in range(3000)], 2026, api_key="")
        self.assertEqual(st["status"], "skipped_no_auth")
        self.assertEqual(data, {})

    def test_unpublished_county_not_requested(self):
        sent = []

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({"status": "REQUEST_SUCCEEDED", "message": [], "Results": {
                    "series": [{"seriesID": sid, "data": [{"year": "2026", "period": "M10",
                                                           "value": "4.0", "footnotes": []}]}
                               for sid in sent[-1]]}}).encode()

        def fake(req, timeout):
            sent.append(json.loads(req.data)["seriesid"])
            return Resp()
        with mock.patch.object(S.urllib.request, "urlopen", side_effect=fake), \
                mock.patch.object(S.time, "sleep"):
            data, st = S.fetch_county_unemployment(["06037", "15005"], 2026, api_key="k")
        self.assertEqual(sent, [["LAUCN060370000000003"]])
        self.assertEqual(st["status"], "ok")
        self.assertEqual(st["not_published_by_bls"], ["15005"])

    def test_county_batches(self):
        sent = []

        class Resp:
            def __init__(self, body):
                self.body = body

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps(self.body).encode()

        def fake(req, timeout):
            body = json.loads(req.data)
            sent.append(body)
            return Resp({"status": "REQUEST_SUCCEEDED", "message": [], "Results": {"series": [
                {"seriesID": sid, "data": [{"year": "2026", "period": "M10", "value": "4.0",
                                            "footnotes": []}]} for sid in body["seriesid"]]}})
        with mock.patch.object(S.urllib.request, "urlopen", side_effect=fake), \
                mock.patch.object(S.time, "sleep"):
            data, st = S.fetch_county_unemployment([f"{i:05d}" for i in range(120)], 2026,
                                                   api_key="k")
        self.assertEqual([len(b["seriesid"]) for b in sent], [50, 50, 20])
        self.assertEqual(sent[0]["registrationkey"], "k")
        self.assertEqual(sent[0]["startyear"], str(2026 - S.BLS_YEARS + 1))
        self.assertEqual(st["status"], "ok")
        self.assertEqual(len(data), 120)


class EndToEnd(unittest.TestCase):
    def test_run(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            ev, hist, out = d / "events", d / "events" / "history", d / "monthly"
            hist.mkdir(parents=True)
            months = [R.month_add("2026-11", -k) for k in range(0, 12)]
            E.save_coverage(_full_coverage(months[:6]), ev)
            E.save_coverage(_full_coverage(months[6:]), hist)
            rows = []
            for k, m in enumerate(months):
                n = 6 if m == "2026-11" else 1
                for i in range(n):
                    rows.append(_row(f"{m}-{i}", "bank_incident", f"{m}-1{i}", ["06037"],
                                     financial_institution=True, subtype="robbery"))
            rows.append(_row("u1", "bank_incident", "2026-11-20", ["06037"], verified=False))
            for m in sorted({r["date"][:7] for r in rows}):
                target = ev if m >= months[5] else hist
                with open(target / f"{m}.jsonl", "a") as f:
                    for r in rows:
                        if r["date"][:7] == m:
                            f.write(json.dumps(r) + "\n")
            econ = {"national": {"unemployment_rate": {
                        "series": {m: 4.0 for m in months}, "period": {m: m for m in months},
                        "unit": "percent", "source": "FRED UNRATE"},
                        "financial_stress_index": {
                        "series": {m: 0.1 for m in months}, "period": {m: m for m in months},
                        "unit": "index", "source": "FRED STLFSI4"}},
                    "state": {"CA": {m: 5.0 for m in months}},
                    "county": {"06037": {**{R.month_add("2026-11", -k): 4.0 for k in range(3, 16)},
                                         **{R.month_add("2026-11", -k): 4.9 for k in range(3)}}}}

            def fake_fetch(*a, **k):
                raise AssertionError("no network in tests")
            with mock.patch.object(R, "MONTHLY_DIR", out):
                R.run(["2026-11"], with_econ=False, with_extra=False, out_dir=out, events_dirs=[ev, hist],
                      now=datetime(2026, 12, 18, tzinfo=UTC))
                # Economic tables via rollup_month directly with fake econ.
                counties = {c["fips"]: c for c in R.load_counties()}
                cov = R.coverage_by_month([E.load_coverage(ev), E.load_coverage(hist)],
                                          [R.month_add("2026-11", -k) for k in range(27)])
                tables = R.rollup_month("2026-11", R.load_incidents([ev, hist]), cov,
                                        counties, econ)

            mdir = out / "2026-11"
            for f in ("county.csv", "state.csv", "national.csv", "outlook.csv",
                      "incidents.csv", "manifest.json"):
                self.assertTrue((mdir / f).exists(), f)
            county = list(csv.DictReader((mdir / "county.csv").read_text().splitlines()))
            inc = [r for r in county if r["geo_id"] == "06037" and r["measure"] == "incidents"]
            self.assertEqual(len(inc), 1)
            self.assertEqual(inc[0]["value"], "6")
            self.assertEqual(inc[0]["coverage_ratio"], "1")
            self.assertEqual(inc[0]["baseline_months"], "11")
            self.assertEqual(inc[0]["flag"], "elevated")
            self.assertEqual(inc[0]["geo_name"], "Los Angeles County")
            unv = [r for r in county if r["measure"] == "incidents_unverified"]
            self.assertEqual(unv[0]["value"], "1")
            outlook = list(csv.DictReader((mdir / "outlook.csv").read_text().splitlines()))
            la = [r for r in outlook if r["geo_id"] == "06037" and r["category"] == "bank_incident"]
            self.assertEqual(la[0]["rating"], "Elevated")
            self.assertEqual(la[0]["likelihood_label"], "Expected")
            incidents = list(csv.DictReader((mdir / "incidents.csv").read_text().splitlines()))
            self.assertEqual(len(incidents), 7)
            man = json.loads((mdir / "manifest.json").read_text())
            self.assertEqual(man["coverage_ratio"]["bank_incident"], 1.0)
            self.assertEqual(man["sources"]["incident_log"]["unverified"], 1)
            self.assertEqual(man["sources"]["economic"]["status"], "skipped")
            idx = json.loads((out / "index.json").read_text())
            self.assertEqual(idx["latest"], "2026-11")

            # Economic rows and outlooks.
            nat = {r["measure"]: r for r in tables["national"] if r["category"] == "economic_stress"}
            self.assertEqual(nat["unemployment_rate"]["value"], 4.0)
            cty = [r for r in tables["county"] if r["category"] == "economic_stress"]
            self.assertEqual(cty[0]["yoy_change"], 0.9)
            self.assertEqual(cty[0]["flag"], "elevated")
            o = {(r["geo_level"], r["category"]): r for r in tables["outlook"]
                 if r["geo_id"] in ("06037", "US", "CA")}
            self.assertEqual(o[("county", "economic_stress")]["rating"], "Elevated")
            self.assertEqual(o[("national", "economic_stress")]["rating"], "Stable")

    def test_refuses_incomplete_month(self):
        with self.assertRaises(SystemExit):
            R.run(["2026-12"], with_econ=False, with_extra=False, out_dir=Path(tempfile.mkdtemp()),
                  events_dirs=[], now=datetime(2026, 12, 18, tzinfo=UTC))


if __name__ == "__main__":
    unittest.main()
