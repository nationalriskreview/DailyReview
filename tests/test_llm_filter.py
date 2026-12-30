"""LLM verdict parsing, annotation, fail-open accounting (Gemini mocked)."""

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import llm_filter as L  # noqa: E402


def _verdict(match=True, **kw):
    base = {"match": match, "subtype": "robbery", "target_type": "financial_institution",
            "financial_institution": True, "violent": False, "fatalities": None,
            "injuries": None, "arrest": True, "event_date": "2026-12-17"}
    base.update(kw)
    return json.dumps(base)


class ParseVerdict(unittest.TestCase):
    def test_full(self):
        v = L.parse_verdict("bank_incident", _verdict())
        self.assertEqual(v["subtype"], "robbery")
        self.assertTrue(v["match"])
        self.assertEqual(v["event_date"], "2026-12-17")

    def test_code_fence(self):
        v = L.parse_verdict("bank_incident", "```json\n" + _verdict() + "\n```")
        self.assertTrue(v["match"])

    def test_yes_no_fallback(self):
        self.assertTrue(L.parse_verdict("protest", "YES")["match"])
        self.assertFalse(L.parse_verdict("protest", "no.")["match"])

    def test_bad_output(self):
        with self.assertRaises(L.GeminiError) as cm:
            L.parse_verdict("protest", "maybe")
        self.assertEqual(cm.exception.kind, "bad_output")
        with self.assertRaises(L.GeminiError):
            L.parse_verdict("protest", '{"match": "yes"}')

    def test_normalization(self):
        v = L.parse_verdict("bank_incident", _verdict(
            subtype="heist", target_type="moon", fatalities="2", injuries=-1,
            violent="yes", event_date="12/17/2026"))
        self.assertEqual(v["subtype"], "other")
        self.assertEqual(v["target_type"], "unknown")
        self.assertEqual(v["fatalities"], 2)
        self.assertIsNone(v["injuries"])
        self.assertIsNone(v["violent"])
        self.assertIsNone(v["event_date"])

    def test_no_match_clears_subtype(self):
        v = L.parse_verdict("bank_incident", _verdict(match=False))
        self.assertIsNone(v["subtype"])

    def test_fi_default(self):
        v = L.parse_verdict("bank_incident", '{"match": true}')
        self.assertTrue(v["financial_institution"])
        v = L.parse_verdict("protest", '{"match": true}')
        self.assertFalse(v["financial_institution"])

    def test_prompt(self):
        p = L._build_prompt("bank_incident", {"title": "T", "domain": "d.com",
                                              "url": "https://d.com/x",
                                              "seendate": "20261217093000"})
        self.assertIn("Published: 2026-12-17 09:30 UTC", p)
        self.assertIn("takeover_robbery", p)
        for cat in L.CATEGORY_PRIORITY:
            self.assertIn(cat, L.CATEGORY_DEFINITIONS)
            self.assertIn("other", L.SUBTYPES[cat])


class FilterRun(unittest.TestCase):
    def setUp(self):
        self.patches = [mock.patch.object(L, "API_KEY", "k"),
                        mock.patch.object(L, "DELAY_BETWEEN_CALLS", 0),
                        mock.patch.object(L, "RETRY_BACKOFF_SEC", 0),
                        mock.patch.object(L, "_use_schema", True)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def _data(self):
        art = lambda u, t: {"url": u, "title": t, "domain": "x.com", "seendate": "20261217000000"}
        return {
            "01001": {"bank_incident": [art("b1", "bank robbed")],
                      "protest": [art("p1", "rally"), art("p2", "march")]},
            "01003": {"bank_incident": [art("b1", "bank robbed")]},
        }

    def test_annotations_and_rejection(self):
        def fake(prompt):
            if "Title: rally" in prompt:
                return '{"match": false}'
            return _verdict()
        with mock.patch.object(L, "_call_gemini_once", side_effect=fake):
            out, st = L.filter_gdelt_results(self._data())
        self.assertEqual(st["calls_used"], 3)  # b1 classified once for 2 counties
        self.assertEqual(st["rejected_articles"], 1)
        self.assertEqual(st["unverified_articles"], 0)
        b = out["01003"]["bank_incident"][0]
        self.assertTrue(b["llm_verified"])
        self.assertEqual(b["subtype"], "robbery")
        self.assertEqual([a["url"] for a in out["01001"]["protest"]], ["p2"])
        for f in L.ANNOTATION_FIELDS:
            self.assertIn(f, b)

    def test_fail_open_unverified(self):
        with mock.patch.object(L, "_call_gemini_once",
                               side_effect=L.GeminiError("http_503")):
            out, st = L.filter_gdelt_results(self._data())
        self.assertEqual(st["unverified_articles"], 3)
        self.assertEqual(st["verified_articles"], 0)
        self.assertEqual(st["error_kinds"], {"http_503": 3})
        self.assertFalse(out["01001"]["protest"][0]["llm_verified"])
        self.assertTrue(out["01001"]["bank_incident"][0]["financial_institution"])

    def test_bad_output_counts_as_error(self):
        with mock.patch.object(L, "_call_gemini_once", return_value="garbage"):
            out, st = L.filter_gdelt_results(self._data())
        self.assertEqual(st["error_kinds"], {"bad_output": 3})
        self.assertEqual(st["unverified_articles"], 3)

    def test_cap_prioritizes_threat_categories(self):
        calls = []
        def fake(prompt):
            calls.append(prompt)
            return _verdict()
        with mock.patch.object(L, "_call_gemini_once", side_effect=fake):
            out, st = L.filter_gdelt_results(self._data(), max_calls=1)
        self.assertTrue(st["cap_hit"])
        self.assertIn("bank_incident", calls[0])
        self.assertTrue(out["01001"]["bank_incident"][0]["llm_verified"])
        self.assertFalse(out["01001"]["protest"][0]["llm_verified"])
        self.assertEqual(st["by_category"]["protest"]["unverified"], 2)

    def test_consecutive_abort(self):
        with mock.patch.object(L, "MAX_CONSECUTIVE_ERRORS", 2), \
             mock.patch.object(L, "_call_gemini_once",
                               side_effect=L.GeminiError("http_404")) as m:
            _, st = L.filter_gdelt_results(self._data())
        self.assertTrue(st["aborted_after_consecutive_errors"])
        self.assertEqual(m.call_count, 2)
        self.assertEqual(st["unverified_articles"], 3)

    def test_schema_rejected_fallback(self):
        seen_schema = []

        def fake(prompt):
            seen_schema.append(L._use_schema)
            if L._use_schema:
                raise L.GeminiError("http_400", "Invalid JSON payload: responseSchema")
            return _verdict()
        with mock.patch.object(L, "_call_gemini_once", side_effect=fake):
            out, st = L.filter_gdelt_results(self._data())
        self.assertEqual(st["unverified_articles"], 0)
        self.assertEqual(st.get("response_schema"), "rejected_by_api")
        self.assertEqual(seen_schema[:2], [True, False])

    def test_stale_event_rejected(self):
        old = _verdict(event_date="2024-12-04")
        recent = _verdict(event_date="2026-12-15")
        future = _verdict(event_date="2026-12-20")
        art = {"seendate": "20261217000000"}
        self.assertTrue(L.is_stale(L.parse_verdict("bank_incident", old), art))
        self.assertFalse(L.is_stale(L.parse_verdict("bank_incident", recent), art))
        self.assertFalse(L.is_stale(L.parse_verdict("bank_incident", future), art))
        self.assertFalse(L.is_stale(L.parse_verdict("bank_incident", _verdict(event_date=None)), art))

        def fake(prompt):
            return old if "Title: bank robbed" in prompt else _verdict()
        with mock.patch.object(L, "_call_gemini_once", side_effect=fake):
            out, st = L.filter_gdelt_results(self._data())
        self.assertEqual(st["rejected_stale"], 1)
        self.assertEqual(st["by_category"]["bank_incident"]["rejected_stale"], 1)
        self.assertNotIn("bank_incident", {c for b in out.values() for c, xs in b.items() if xs})

    def test_no_api_key(self):
        with mock.patch.object(L, "API_KEY", ""):
            out, st = L.filter_gdelt_results(self._data())
        self.assertEqual(st["skipped_reason"], "no_api_key")
        self.assertEqual(st["calls_used"], 0)
        self.assertFalse(out["01001"]["protest"][0]["llm_verified"])

    def test_request_body(self):
        captured = {}

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({"candidates": [{"content": {"parts": [
                    {"text": _verdict()}]}}]}).encode()

        def fake_urlopen(req, timeout):
            captured["body"] = json.loads(req.data)
            return Resp()
        with mock.patch.object(L.urllib.request, "urlopen", side_effect=fake_urlopen):
            text = L._call_gemini_once("p")
        gen = captured["body"]["generationConfig"]
        self.assertEqual(gen["responseMimeType"], "application/json")
        self.assertIn("responseSchema", gen)
        self.assertEqual(gen["maxOutputTokens"], L.MAX_OUTPUT_TOKENS)
        self.assertTrue(json.loads(text)["match"])


if __name__ == "__main__":
    unittest.main()


class Batching(unittest.TestCase):
    def setUp(self):
        self.patches = [mock.patch.object(L, "API_KEY", "k"),
                        mock.patch.object(L, "DELAY_BETWEEN_CALLS", 0),
                        mock.patch.object(L, "RETRY_BACKOFF_SEC", 0),
                        mock.patch.object(L, "_use_schema", True),
                        mock.patch.object(L, "BATCH_SIZE", 2)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def _data(self):
        art = lambda u, t: {"url": u, "title": t, "domain": "x.com", "seendate": "20261217000000"}
        return {"01001": {"protest": [art("p1", "rally"), art("p2", "march"), art("p3", "vigil")],
                          "bank_incident": [art("b1", "bank robbed")]}}

    def test_parse_batch(self):
        text = json.dumps({"results": [
            {"id": 2, "match": True, "subtype": "march", "target_type": "public_space"},
            {"id": 1, "match": False},
            {"id": 9, "match": True},          # out of range: skipped
            {"id": 2, "match": False},         # duplicate: first wins
            {"id": 3}]})                        # no match: skipped
        out = L.parse_batch("protest", text, 3)
        self.assertEqual(sorted(out), [1, 2])
        self.assertTrue(out[2]["match"])
        self.assertEqual(out[2]["subtype"], "march")
        with self.assertRaises(L.GeminiError):
            L.parse_batch("protest", "nope", 3)

    def test_units_stay_within_category(self):
        keys = [("bank_incident", "b1"), ("protest", "p1"), ("protest", "p2"), ("protest", "p3")]
        self.assertEqual(L._work_units(keys, 2),
                         [[keys[0]], [keys[1], keys[2]], [keys[3]]])
        self.assertEqual(L.calls_needed(self._data()), 3)
        self.assertEqual(L.calls_needed(self._data(), batch_size=1), 4)

    def test_batched_filter(self):
        calls = []

        def fake(prompt, schema=None, max_tokens=None):
            calls.append((prompt, schema, max_tokens))
            n = prompt.count("    URL: ")
            # The reply omits "march" so it stays unverified; "rally" is rejected.
            res = []
            for i in range(1, n + 1):
                line = prompt.split(f"[{i}] Title: ")[1].split("\n")[0]
                if line == "march":
                    continue
                res.append({"id": i, "match": line != "rally", "subtype": None,
                            "target_type": "unknown"})
            return json.dumps({"results": res})
        with mock.patch.object(L, "_call_gemini_once", side_effect=fake):
            out, st = L.filter_gdelt_results(self._data())
        self.assertEqual(st["calls_used"], 3)
        self.assertTrue(all(c[1] is L.BATCH_RESPONSE_SCHEMA for c in calls))
        self.assertEqual(st["error_kinds"].get("batch_missing"), 1)
        self.assertEqual(st["unverified_articles"], 1)
        kept = {a["title"]: a["llm_verified"] for a in out["01001"]["protest"]}
        self.assertEqual(kept, {"march": False, "vigil": True})
        self.assertEqual(st["batch_size"], 2)


class Concurrency(unittest.TestCase):
    def test_parallel_matches_sequential(self):
        art = lambda u: {"url": u, "title": u, "domain": "x.com", "seendate": "20261217000000"}
        data = {"01001": {"protest": [art(f"p{i}") for i in range(10)],
                          "bank_incident": [art("b1"), art("b2")]}}

        def fake(prompt, schema=None, max_tokens=None):
            return '{"match": false}' if "Title: p3" in prompt else _verdict()
        with mock.patch.object(L, "API_KEY", "k"), \
             mock.patch.object(L, "DELAY_BETWEEN_CALLS", 0), \
             mock.patch.object(L, "CONCURRENCY", 4), \
             mock.patch.object(L, "_call_gemini_once", side_effect=fake):
            out, st = L.filter_gdelt_results(data, max_calls=11)
        self.assertEqual(st["calls_used"], 11)
        self.assertTrue(st["cap_hit"])            # 12 articles, cap 11
        self.assertEqual(st["unverified_articles"], 1)
        self.assertEqual(st["rejected_articles"], 1)
        self.assertEqual(st["concurrency"], 4)


class Placement(unittest.TestCase):
    def test_context_state_dropped_city_picks_county(self):
        art = lambda place: {"url": "u", "title": "t", "gdelt_place": place}
        by_key = {"06073": art("San Diego, California, United States"),
                  "41051": art("Portland, Oregon, United States"),
                  "41027": art("Hood River, Oregon, United States"),
                  "11001": art("White House, District of Columbia, United States")}
        v = {"event_locations": ["Portland, OR"]}
        self.assertEqual(sorted(L.place_keys(v, by_key)), ["41051"])
        # State named but no county of it tagged: kept at state level.
        v = {"event_locations": ["Boston, MA", "NY"]}
        self.assertEqual(sorted(L.place_keys(v, by_key)), ["ST:MA", "ST:NY"])
        # Outside the US: nowhere. No list (old verdict): unchanged.
        self.assertEqual(L.place_keys({"event_locations": []}, by_key), {})
        self.assertEqual(L.place_keys({}, by_key), by_key)

    def test_opt_locations(self):
        self.assertEqual(L._opt_locations(["Portland, or", "XX", "Havana, Cuba", "TX", 3]),
                         ["Portland, OR", "TX"])
        self.assertIsNone(L._opt_locations(None))

    def test_dedupe(self):
        a = lambda t, u: {"title": t, "url": u, "domain": u}
        arts = [a("5 dead, more than 570,000 without power in Northeast as storm hits", "x.com"),
                a("5 dead, more than 570,000 without power in Northeast", "y.com"),
                a("More than 500,000 without power in Northeast as storm hits", "z.com"),
                a("Bank robbed on Main Street", "w.com")]
        out, n = L.dedupe_articles(arts)
        self.assertEqual(n, 2)
        self.assertEqual(len(out), 2)
        self.assertEqual([s["url"] for s in out[0]["sources"]], ["x.com", "y.com", "z.com"])

    def test_filter_places_and_merges(self):
        art = lambda u, t, place: {"url": u, "title": t, "domain": u, "seendate": "20261229000000",
                                   "gdelt_place": place}
        data = {
            "06073": {"utility_outage": [art("a", "570,000 without power in Northeast as California braces", "San Diego, California")]},
            "36061": {"utility_outage": [art("a", "570,000 without power in Northeast as California braces", "New York, New York"),
                                         art("b", "More than 570,000 without power in Northeast", "New York, New York")]},
        }

        def fake(prompt):
            return json.dumps({"match": True, "subtype": "power_outage", "target_type": "other",
                               "event_locations": ["New York, NY", "Boston, MA"]})
        with mock.patch.object(L, "API_KEY", "k"), \
             mock.patch.object(L, "DELAY_BETWEEN_CALLS", 0), \
             mock.patch.object(L, "_call_gemini_once", side_effect=fake):
            out, st = L.filter_gdelt_results(data)
        self.assertNotIn("06073", out)                       # California was context only
        self.assertEqual(len(out["36061"]["utility_outage"]), 1)   # two reports, one entry
        self.assertIn("ST:MA", out)
        self.assertEqual(st["duplicates_merged"], 2)        # in 36061 and in ST:MA
        self.assertEqual(out["36061"]["utility_outage"][0]["event_locations"],
                         ["New York, NY", "Boston, MA"])
