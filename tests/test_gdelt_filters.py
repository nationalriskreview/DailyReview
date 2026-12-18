"""Title filters, SQL gates, query shape and post-LLM helpers (fetch_gdelt)."""

import json
import re
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import fetch_gdelt as g  # noqa: E402

POSITIVE = {
    "bank_incident": [
        "Man robs Wells Fargo bank in downtown Denver, police say",
        "Armed robbery at Chase bank branch; suspect fled on foot",
        "FBI seeks suspect in Riverside credit union robbery",
        "Thieves rip ATM from wall in overnight smash-and-grab",
        "Bomb threat forces evacuation of Bank of America branch",
        "Armored truck robbed outside mall; guard shot",
        "Police: gunman held bank tellers hostage for two hours",
    ],
    "workplace_violence": [
        "Active shooter reported at Texas warehouse; 3 dead",
        "Mass shooting at Ohio factory leaves two dead",
        "Former employee opens fire at office building, killing one",
        "Nurse stabbed by patient at county hospital",
        "Coworker shot during dispute at distribution center",
        "Gunman opened fire inside supermarket",
    ],
    "executive_threat": [
        "Man arrested for threatening to kill insurance CEO",
        "Tech CEO receives death threats after layoffs announcement video",
        "Police probe plot to kidnap bank president",
        "Billionaire founder swatted at Florida home",
        "Executive stalked by former contractor, police say",
        "CEO shares death threats he received after resigning",
    ],
    "online_threat": [
        "Teen arrested over threatening social media post about school",
        "Man charged after posting threats against mosque on Facebook",
        "Swatting calls target several Ohio homes",
        "Woman doxxed after viral video; family receives threats",
        "Police investigate online threats against city hall",
        "Man posted AI-generated video threatening to shoot up concert",
    ],
}

NEGATIVE = {
    "bank_incident": [
        "Food bank sees record demand this holiday season",
        "West Bank clashes leave several injured",
        "Central bank raises interest rates amid inflation",
        "Bank of America reports record quarterly profit",
        "Man sentenced to 10 years for 2024 bank robbery",
        "Kent man gets 50 years for leading armed cannabis shop, bank robberies",
        "Bank customers targeted by phishing scam",
        "Credit union opens new branch in Austin",
    ],
    "workplace_violence": [
        "Officer-involved shooting leaves suspect dead",
        "Company announces new office in Chicago",
        "Jury convicts man in 2023 warehouse shooting",
        "Workers rally for higher wages",
        "New video game lets players run a factory",
    ],
    "executive_threat": [
        "CEO steps down after earnings miss",
        "Executive compensation under shareholder scrutiny",
        "Ransomware attack hits company; CEO apologizes",
        "Founder's new startup targeted for acquisition",
        "Luigi Mangione to learn fate for NYC killing of UnitedHealthcare CEO Brian Thompson",
        "Judge could sentence Luigi Mangione to life in prison for killing UnitedHealthcare CEO",
        "Bank CEO targeted by activist investors over quarterly results",
    ],
    "online_threat": [
        "Ransomware gang posts stolen data online",
        "Phishing emails threaten account suspension",
        "City posts new parking rules online",
        "Man pleads guilty to posting threats in 2023",
        "Judge could sentence man who posted threats online",
        "Hackers threaten to leak data",
    ],
}


def _gate_text(title: str) -> str:
    # The SQL evaluates gates on CONCAT(' ', LOWER(raw_title), ' ').
    return " " + title.lower() + " "


def _sql_conditions_hold(cat: str, title: str) -> bool:
    spec = g.CATEGORY_SPECS[cat]
    t = _gate_text(title)
    if not all(re.search(p, t) for p in spec["gate"]):
        return False
    if spec.get("reject") and re.search(spec["reject"], t):
        return False
    return True


def _archive_titles() -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for p in sorted((ROOT / "data" / "archive").glob("*.json")):
        snap = json.loads(p.read_text())
        for rec in (snap.get("counties") or {}).values():
            for cat, items in (rec.get("alerts") or {}).items():
                for a in items or []:
                    if isinstance(a, dict) and a.get("title"):
                        out.setdefault(cat, set()).add(a["title"])
    return out


class TitleFilters(unittest.TestCase):
    def test_positive(self):
        for cat, titles in POSITIVE.items():
            f = g.CATEGORY_SPECS[cat]["title"]
            for t in titles:
                self.assertTrue(f(t), f"{cat} should pass: {t}")

    def test_negative(self):
        for cat, titles in NEGATIVE.items():
            f = g.CATEGORY_SPECS[cat]["title"]
            for t in titles:
                self.assertFalse(f(t), f"{cat} should reject: {t}")

    def test_old_categories_unchanged(self):
        # Spot checks that the original filters behave as before.
        self.assertTrue(g._title_is_protest_event("Hundreds rally outside city hall"))
        self.assertTrue(g._title_passes_transit_disruption("LIRR service suspended after derailment"))
        self.assertFalse(g._title_passes_transit_disruption("Strike could halt NJ Transit trains"))
        self.assertTrue(g._title_passes_road_closure("I-10 closed in both directions after crash"))
        self.assertFalse(g._title_passes_road_closure("I-10 will close for planned construction"))
        self.assertTrue(g._title_passes_service_outage("Verizon outage leaves thousands offline"))


class SqlGates(unittest.TestCase):
    """Every title a category's Python filter accepts must satisfy the SQL
    conditions pushed to BigQuery for that category (else SQL drops it)."""

    def _check_corpus(self, titles):
        for cat in g.GDELT_CATEGORIES:
            f = g.CATEGORY_SPECS[cat]["title"]
            for raw in titles:
                t = g.clean_title(raw)
                if f(t):
                    self.assertTrue(_sql_conditions_hold(cat, t),
                                    f"{cat}: filter passes but SQL gate fails: {t!r}")

    def test_handwritten_corpus(self):
        corpus = [t for d in (POSITIVE, NEGATIVE) for ts in d.values() for t in ts]
        self._check_corpus(corpus)

    def test_archive_corpus(self):
        titles = set().union(*_archive_titles().values()) if _archive_titles() else set()
        self.assertGreater(len(titles), 1000)
        self._check_corpus(titles)

    def test_archive_titles_still_pass_their_category(self):
        # Titles the old pipeline published per category must still pass that
        # category's filter (filters for these categories are unchanged).
        archive = _archive_titles()
        for cat in ("protest", "utility_outage", "transit_disruption",
                    "service_provider_outage", "hazmat_incident", "road_closure"):
            f = g.CATEGORY_SPECS[cat]["title"]
            titles = archive.get(cat, set())
            failing = [t for t in titles if not f(g.clean_title(t))]
            # html.unescape can only change a handful of titles.
            self.assertLessEqual(len(failing), max(3, len(titles) // 200),
                                 f"{cat}: {failing[:5]}")

    def test_gates_are_re2_safe(self):
        for cat, spec in g.CATEGORY_SPECS.items():
            pats = list(spec["gate"]) + ([spec["reject"]] if spec.get("reject") else [])
            for p in pats:
                re.compile(p)
                # RE2 rejects escaped spaces/& and lookarounds/backreferences.
                for bad in ("\\ ", "\\&", "(?=", "(?!", "(?<", "\\1"):
                    self.assertNotIn(bad, p, f"{cat}: {bad!r} in pattern")

    def test_rx_escape(self):
        self.assertEqual(g._rx_escape("at&t"), "at&t")
        self.assertEqual(g._rx_escape("u.s. route"), "u\\.s\\. route")
        self.assertEqual(g._rx_escape("sit-in"), "sit-in")
        self.assertEqual(g._rx_escape("(x)"), "\\(x\\)")


class Query(unittest.TestCase):
    def test_parameters_referenced(self):
        q = g.build_query()
        for cat, spec in g.CATEGORY_SPECS.items():
            for i in range(len(spec["gate"])):
                self.assertIn(f"@gate_{cat}_{i}", q)
            self.assertEqual(f"@reject_{cat}" in q, bool(spec.get("reject")))
        for p in ("@start_ts", "@end_ts", "@start_int", "@end_int"):
            self.assertIn(p, q)
        self.assertIn("LIMIT", q)

    def test_prefilter_in_sql_matches_python(self):
        q = g.build_query()
        self.assertIn("(V2Themes LIKE '%PROTEST%') AND REGEXP_CONTAINS(t, @gate_protest_0)", q)
        self.assertIn("LOWER(V2Organizations) LIKE '%cloudflare%'", q)

    def test_subset_query(self):
        q = g.build_query(["bank_incident"])
        self.assertIn("@gate_bank_incident_0", q)
        self.assertNotIn("@gate_protest_0", q)

    def test_date_int(self):
        dt = datetime(2026, 12, 18, 7, 5, 9, tzinfo=timezone.utc)
        self.assertEqual(g._date_int(dt), 20261218070509)
        self.assertEqual(g.parse_seendate("20261218070509"), dt)
        self.assertIsNone(g.parse_seendate("2026"))


class Categorize(unittest.TestCase):
    def test_prefilter(self):
        t = "Hundreds rally outside city hall"
        self.assertIn("protest", g.categorize(t, "PROTEST;", ""))
        self.assertNotIn("protest", g.categorize(t, "TAX_FNCACT;", ""))

    def test_threat_categories_need_no_theme(self):
        t = "Man robs Wells Fargo bank in downtown Denver"
        self.assertEqual(g.categorize(t, "", ""), ["bank_incident"])

    def test_clean_title(self):
        self.assertEqual(g.clean_title("A &amp; B  &#x2013;\n C"), "A & B – C")
        self.assertEqual(len(g.clean_title("x" * 400)), 300)
        self.assertEqual(g.clean_title(None), "")


class PostLlmHelpers(unittest.TestCase):
    def test_precedence(self):
        a = {"url": "u1", "title": "t"}
        by = {"01001": {"executive_threat": [dict(a)], "online_threat": [dict(a)],
                        "bank_incident": [], "workplace_violence": [{"url": "u2"}]},
              "01003": {"online_threat": [dict(a)], "workplace_violence": [dict(a)]}}
        removed = g.apply_threat_precedence(by)
        self.assertEqual(removed, 3)
        self.assertEqual(len(by["01001"]["executive_threat"]), 1)
        self.assertEqual(by["01001"]["online_threat"], [])
        self.assertEqual(by["01003"]["online_threat"], [])
        self.assertEqual(by["01003"]["workplace_violence"], [])
        self.assertEqual(by["01001"]["workplace_violence"], [{"url": "u2"}])

    def test_bank_beats_workplace(self):
        a = {"url": "u"}
        by = {"x": {"bank_incident": [dict(a)], "workplace_violence": [dict(a)]}}
        g.apply_threat_precedence(by)
        self.assertEqual(len(by["x"]["bank_incident"]), 1)
        self.assertEqual(by["x"]["workplace_violence"], [])

    def test_restrict_to_since(self):
        since = datetime(2026, 12, 18, 0, 0, tzinfo=timezone.utc)
        old = (since - timedelta(hours=1)).strftime("%Y%m%d%H%M%S")
        new = (since + timedelta(hours=1)).strftime("%Y%m%d%H%M%S")
        by = {"a": {"protest": [{"seendate": old}]},
              "b": {"protest": [{"seendate": new}, {"seendate": ""}]}}
        out = g.restrict_to_since(by, since)
        self.assertNotIn("a", out)
        self.assertEqual(len(out["b"]["protest"]), 2)


if __name__ == "__main__":
    unittest.main()


class CollectWithFakeClient(unittest.TestCase):
    """collect_gdelt_by_county row processing, with a fake BigQuery client."""

    def test_rows_to_counties(self):
        from types import SimpleNamespace as NS
        end = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
        seen = (end - timedelta(hours=2)).strftime("%Y%m%d%H%M%S")
        loc_denver = "1#United States#US#US##39.8#-98.5#US#;3#Denver, Colorado, United States#US#USCO#CO031#39.7#-104.9#123#"
        loc_two = loc_denver + ";3#Aurora, Colorado, United States#US#USCO#CO005#39.7#-104.8#456#"
        rows = [
            NS(url="https://a.com/1", domain="a.com", themes="", orgs="", locations=loc_two,
               date_int=seen, title="Man robs Wells Fargo bank in Denver"),
            # Same title from a second outlet -> merged into `sources`.
            NS(url="https://b.com/1", domain="b.com", themes="", orgs="", locations=loc_denver,
               date_int=seen, title="Man robs Wells Fargo bank in Denver"),
            # Foreign outlet -> dropped.
            NS(url="https://c.co.uk/1", domain="c.co.uk", themes="", orgs="", locations=loc_denver,
               date_int=seen, title="Man robs Wells Fargo bank in Denver"),
            # Protest title without PROTEST theme -> not a protest.
            NS(url="https://d.com/1", domain="d.com", themes="TAX_FNCACT;", orgs="",
               locations=loc_denver, date_int=seen, title="Hundreds rally downtown"),
            NS(url="https://e.com/1", domain="e.com", themes="PROTEST;", orgs="",
               locations=loc_denver, date_int=seen, title="Hundreds rally downtown &amp; march"),
            # No county-level location -> counted as passed, not placed.
            NS(url="https://f.com/1", domain="f.com", themes="", orgs="",
               locations="1#United States#US#US##39.8#-98.5#US#", date_int=seen,
               title="Credit union robbed at gunpoint"),
        ]
        captured = {}

        class Job:
            total_bytes_processed = 5_000_000_000

            def result(self):
                return rows

        class Client:
            def query(self, sql, job_config=None):
                captured["sql"] = sql
                captured["cfg"] = job_config
                return Job()

        out, st = g.collect_gdelt_by_county(end - timedelta(hours=24), end, client=Client())
        self.assertEqual(set(out), {"08031", "08005"})
        bank = out["08031"]["bank_incident"]
        self.assertEqual(len(bank), 1)
        self.assertEqual([s["url"] for s in bank[0]["sources"]],
                         ["https://a.com/1", "https://b.com/1"])
        self.assertEqual(len(out["08005"]["bank_incident"]), 1)
        self.assertEqual([a["title"] for a in out["08031"]["protest"]],
                         ["Hundreds rally downtown & march"])
        self.assertEqual(st["titles_passed"]["bank_incident"], 4)
        self.assertEqual(st["bytes_processed"], 5_000_000_000)
        self.assertFalse(st["row_limit_hit"])
        cfg = captured["cfg"]
        self.assertEqual(cfg.maximum_bytes_billed, int(g.DEFAULT_MAX_GB * 1e9))
        params = {p.name: p.value for p in cfg.query_parameters}
        self.assertEqual(params["start_int"], 20261217120000)
        self.assertEqual(params["end_int"], 20261218120000)
        for name in params:
            if name.startswith(("gate_", "reject_")):
                self.assertIn("@" + name, captured["sql"])


class Locations(unittest.TestCase):
    def test_legacy_ct_county_mapped(self):
        loc = "3#Stamford, Connecticut, United States#US#USCT#CT001#41.05#-73.54#123#"
        self.assertEqual(g._extract_counties_from_locations(loc), {"09190"})
        self.assertIn("09190", g.KNOWN_FIPS)
        for old, new in g.LEGACY_FIPS.items():
            self.assertIn(new, g.KNOWN_FIPS, old)
            self.assertNotIn(old, g.KNOWN_FIPS)

    def test_states(self):
        loc = ("2#Texas, United States#US#USTX##31.1#-97.6#TX#;"
               "1#United States#US#US##39.8#-98.5#US#")
        self.assertEqual(g._extract_states_from_locations(loc), {"TX"})
        self.assertEqual(g._extract_counties_from_locations(loc), set())

    def test_state_only_article_kept_under_state_key(self):
        from types import SimpleNamespace as NS
        end = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
        seen = (end - timedelta(hours=1)).strftime("%Y%m%d%H%M%S")
        rows = [NS(url="https://a.com/1", domain="a.com", themes="", orgs="",
                   locations="2#Texas, United States#US#USTX##31.1#-97.6#TX#",
                   date_int=seen, title="Man arrested for threatening CEO in Texas"),
                NS(url="https://a.com/2", domain="a.com", themes="", orgs="",
                   locations="1#United States#US#US##39.8#-98.5#US#",
                   date_int=seen, title="Man arrested for threatening bank CEO")]

        class Job:
            total_bytes_processed = 1

            def result(self):
                return rows

        class Client:
            def query(self, sql, job_config=None):
                return Job()
        out, st = g.collect_gdelt_by_county(end - timedelta(hours=24), end, client=Client())
        self.assertEqual(list(out), ["ST:TX"])
        self.assertEqual(st["state_only_by_category"]["executive_threat"], 1)
        self.assertEqual(st["counties_by_category"]["executive_threat"], 0)
        self.assertEqual(st["no_us_location"]["executive_threat"], 1)
