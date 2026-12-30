"""GDELT via BigQuery — precision-focused collection.

One BigQuery scan per run over the GKG rows of the collection window, then,
per category, a theme/organization prefilter and a strict title filter in
Python, then an LLM precision pass (llm_filter.py).

The query pushes each category's prefilter and coarse title gates down to SQL
(see CATEGORY_SPECS and build_query), so only candidate rows leave BigQuery.
Each category's exact filter then runs in Python.

Categories:
- protest: GKG PROTEST theme + protest-event title filter.
- utility_outage: POWER_OUTAGE / WATER_SHORTAGE themes + utility title filter.
- transit_disruption: STRIKE / TRANSPORT / INFRASTRUCTURE / MANMADE_DISASTER
  themes + disruption-verb + transit-noun title filter.
- service_provider_outage: major cloud/telecom/SaaS org mentions + provider
  name + outage-word title filter.
- hazmat_incident: MANMADE_DISASTER / ENV_OIL / HAZMAT themes + hazmat title
  filter.
- road_closure: TRANSPORT / INFRASTRUCTURE / MANMADE_DISASTER themes +
  highway-noun + closure-verb title filter.
- bank_incident: robberies and violent incidents at banks, credit unions,
  ATMs and armored cars (title: financial-institution noun + incident word).
- workplace_violence: workplace violence and active-shooter / mass-shooting
  events (title: active-shooter phrase, or violence word + workplace noun).
- executive_threat: threats or attacks against corporate executives (title:
  executive noun + threat/attack word).
- online_threat: threats of physical violence made online, swatting and
  doxxing (title: threat word + online channel). Cyber attacks are out of
  scope and rejected.
The four new categories reject court/aftermath stories (sentenced, trial,
verdict, ...) at the title stage: they report incidents, not proceedings.

Collection window: [start, end) on the GKG `DATE` field (UTC,
YYYYMMDDHHMMSS). The caller chooses it (see event_log.next_window); the
partition filter is derived from it so BigQuery prunes to the days spanned.

Auth: service-account JSON in GCP_SA_KEY_JSON env var.
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable

log = logging.getLogger(__name__)

SERVICE_ACCOUNT_ENV = "GCP_SA_KEY_JSON"
# Hard cap on bytes billed per query (GB); BigQuery fails the job instead of
# scanning past it. Override with GDELT_MAX_GB.
DEFAULT_MAX_GB = float(os.environ.get("GDELT_MAX_GB", "500"))
# Safety LIMIT on rows returned; hitting it is logged and reported.
ROW_LIMIT = int(os.environ.get("GDELT_ROW_LIMIT", "200000"))
# Titles per category logged after the title filter (public news headlines),
# so a category that keeps coming back empty or noisy can be diagnosed.
LOG_SAMPLES = int(os.environ.get("GDELT_LOG_SAMPLES", "5"))

STATE_POSTAL_TO_FIPS = {
    "AL": "01", "AK": "02", "AZ": "04", "AR": "05", "CA": "06", "CO": "08",
    "CT": "09", "DE": "10", "DC": "11", "FL": "12", "GA": "13", "HI": "15",
    "ID": "16", "IL": "17", "IN": "18", "IA": "19", "KS": "20", "KY": "21",
    "LA": "22", "ME": "23", "MD": "24", "MA": "25", "MI": "26", "MN": "27",
    "MS": "28", "MO": "29", "MT": "30", "NE": "31", "NV": "32", "NH": "33",
    "NJ": "34", "NM": "35", "NY": "36", "NC": "37", "ND": "38", "OH": "39",
    "OK": "40", "OR": "41", "PA": "42", "RI": "44", "SC": "45", "SD": "46",
    "TN": "47", "TX": "48", "UT": "49", "VT": "50", "VA": "51", "WA": "53",
    "WV": "54", "WI": "55", "WY": "56",
    "PR": "72", "VI": "78", "GU": "66", "AS": "60", "MP": "69",
}

US_ADM2_PATTERN = re.compile(r"3#[^#]*#US#US[A-Z]{2}#([A-Z]{2})(\d{3})#")
PAGE_TITLE_PATTERN = re.compile(r"<PAGE_TITLE>(.*?)</PAGE_TITLE>", re.DOTALL)

# --- Service-provider outage (cloud / telecom / SaaS) ---
SERVICE_PROVIDER_NAMES = (
    "microsoft", "azure", "office 365", "microsoft 365", "outlook", "teams",
    "google", "gmail", "google cloud", "youtube", "amazon", "aws",
    "amazon web services", "oracle", "cloudflare", "salesforce", "verizon",
    "at&t", "at t ", "t-mobile", "comcast", "xfinity", "cisco", "akamai",
    "fastly", "okta", "zoom", "slack", "github", "datadog",
)
SERVICE_OUTAGE_WORDS = (
    "outage", "outages", " down ", " down.", " down,", "goes down", "went down",
    "is down", "was down", "offline", "disruption", "disruptions", "not working",
    "unavailable", "service interruption", "widespread", "users report",
    "reports of issues", "major outage", "nationwide outage", "crashes", "crashed",
)

# --- Hazmat / industrial accidents ---
HAZMAT_KEYWORDS = (
    "chemical spill", "chemical leak", "chemical fire", "hazmat",
    "toxic spill", "toxic leak", "toxic release", "industrial accident",
    "plant explosion", "explosion at", "refinery fire", "refinery explosion",
    "chemical plant", "gas leak", "ammonia leak", "chlorine leak",
    "chlorine gas", "oil spill", "shelter in place", "shelter-in-place",
    "evacuated after", "evacuation ordered", "pipeline explosion",
    "pipeline rupture", "train carrying chemicals", "derailment spill",
)

# --- Road / highway closures ---
ROAD_NOUNS = (
    "highway", "interstate", "freeway", "expressway", "turnpike", "thruway",
    "parkway", "beltway", "motorway", " i-", "u.s. route", "us route",
    " route ", "bridge", "tunnel", "overpass", "on-ramp", "off-ramp",
)
ROAD_CLOSURE_WORDS = (
    "closed", "closure", "shut down", "shutdown", "shuts down", "blocked",
    "all lanes", "both directions", "impassable", "washed out",
)
ROAD_CLOSURE_REJECT = (
    "could", "may ", "might", "scheduled", "planned", "will close",
    "construction", "reopen", "reopens", "reopened", "back open", "cleared",
    "lane closure", "single lane", "ramp closure",  # minor/partial, not major
)

PROTEST_FORWARD_KEYWORDS = (
    "planned", "planning", "plans to",
    "scheduled", "schedule for",
    "tomorrow", "tonight",
    "this weekend", "this saturday", "this sunday", "this friday",
    "this monday", "this tuesday", "this wednesday", "this thursday",
    "upcoming", "set for", "set to",
    "expected to", "ahead of",
    "announces", "announced",
    "will rally", "will gather", "will march", "will protest", "will demonstrate",
    "to rally", "to gather", "to march", "to protest", "to demonstrate",
    "to take place", "to begin",
    "later today", "this afternoon", "this evening", "this morning",
    "next week",
)

# Present/past protest-event indicators. Combined with PROTEST_FORWARD_KEYWORDS,
# the title gate now admits protests that are upcoming, ongoing, OR just
# happened (past 24h). The LLM pass confirms timing, reality, and location.
PROTEST_EVENT_KEYWORDS = (
    "protest", "protester", "protesters", "protestor", "protestors",
    "demonstration", "demonstrations", "demonstrator", "demonstrators",
    "rally", "rallies", "rallied",
    "march ", "marches", "marched", "marching",
    "sit-in", "walkout", "walk-out",
    "picket", "picketing", "picket line",
    "vigil",
    "riot", "rioting", "rioters",
    "unrest", "civil unrest",
    "clash", "clashes", "clashed",
    "took to the streets", "take to the streets",
    "staged a", "stage a protest",
    "uprising",
)

UTILITY_KEYWORDS = (
    "power outage", "power outages", "blackout", "blackouts", "grid failure",
    "without power", "lost power", "losing power",
    "boil water", "water main break", "water shortage", "no water"
)

# Transit disruption — title must contain both a disruption phrase AND a
# transit noun. LLM pass downstream rejects remaining false positives.
TRANSIT_DISRUPTION_VERBS = (
    " strike", "strikes ", "striking",  # leading/trailing space avoids "struck", "strike out"
    "shutdown", "shut down", "shuts down", "shutting down",
    "service suspended", "suspends service", "suspending service",
    "service halted", "service halt",
    "no service",
    "service shutdown",
    "derail", "derails", "derailed", "derailment",
    "evacuat",
    "all service",
    "halt service", "halts service",
    "trains halted", "trains canceled", "trains cancelled",
    "out of service",
)
TRANSIT_DISRUPTION_NOUNS = (
    "lirr", "long island rail", "long island railroad",
    " mta ", "metro-north", "metro north", " mnr ",
    " bart ", " mbta ", "njt ", "nj transit", "nj-transit",
    "amtrak", "caltrain", "septa", "marc train",
    "subway", "subways",
    "transit",
    "railway", "railroad", "rail line", "rail service", "commuter rail",
    "rail strike", "train strike",
    " train ", " trains ",
    "light rail",
    "streetcar", "trolley",
    "metro rail", "metrorail",
    "commuter train",
)

TRANSIT_DISRUPTION_CONDITIONAL = (
    "could be", "could cause", "could halt", "could suspend",
    "may be ", "may cause", "may halt", "may suspend", "may impact",
    "might be ", "might cause",
    "possibly",
    "threatens to", "threatening to",
    " if ", "would ",
    "averted", "avoided",
    "deal reached", "agreement reached", "tentative agreement",
    " ends", " ended", " resolved", "back on track",
    " is over", " was over",
)


def _build_client():
    from google.cloud import bigquery
    from google.oauth2 import service_account

    raw = os.environ.get(SERVICE_ACCOUNT_ENV)
    if not raw:
        raise RuntimeError(
            f"{SERVICE_ACCOUNT_ENV} env var is empty — workflow must inject the "
            f"service-account JSON from the GCP_SA_KEY secret."
        )
    info = json.loads(raw)
    creds = service_account.Credentials.from_service_account_info(info)
    return bigquery.Client(credentials=creds, project=info["project_id"])


def _county_fips(state_postal: str, county_3digit: str) -> str | None:
    state_fips = STATE_POSTAL_TO_FIPS.get(state_postal)
    if not state_fips:
        return None
    return f"{state_fips}{county_3digit}"


_REFERENCE_DIR = Path(__file__).resolve().parent.parent / "reference"
# Legacy county codes GDELT still emits (pre-2022 Connecticut counties,
# renamed/merged counties) -> current code in reference/counties.json.
LEGACY_FIPS = {k: v["to"] for k, v in json.loads(
    (_REFERENCE_DIR / "legacy_fips.json").read_text())["legacy"].items()}
KNOWN_FIPS = frozenset(c["fips"] for c in json.loads(
    (_REFERENCE_DIR / "counties.json").read_text()))
# Pseudo-key prefix for articles GDELT places in a US state but no county.
# They are carried alongside county FIPS keys (`ST:TX`) so the LLM pass and
# the incident log see them; the county outputs only look up real FIPS.
STATE_KEY_PREFIX = "ST:"
US_ADM1_PATTERN = re.compile(r"#US#US([A-Z]{2})#")


def _extract_counties_from_locations(locations: str) -> set[str]:
    """County FIPS named in GKG V2Locations, legacy codes mapped to current."""
    if not locations:
        return set()
    found: set[str] = set()
    for m in US_ADM2_PATTERN.finditer(locations):
        fips = _county_fips(m.group(1), m.group(2))
        if fips:
            found.add(LEGACY_FIPS.get(fips, fips))
    return found


US_ADM2_NAMED = re.compile(r"[1-5]#([^#]*)#US#US[A-Z]{2}#([A-Z]{2})(\d{3})#")


def _county_places(locations: str) -> dict[str, str]:
    """County FIPS -> the place names GDELT resolved to it ("Portland, Oregon,
    United States"), so a later step can tell which county a named city is in."""
    out: dict[str, set[str]] = {}
    for m in US_ADM2_NAMED.finditer(locations or ""):
        fips = _county_fips(m.group(2), m.group(3))
        if fips:
            out.setdefault(LEGACY_FIPS.get(fips, fips), set()).add(m.group(1))
    return {k: "; ".join(sorted(v)) for k, v in out.items()}


def _extract_states_from_locations(locations: str) -> set[str]:
    """US state postal codes named anywhere in GKG V2Locations."""
    if not locations:
        return set()
    return {m.group(1) for m in US_ADM1_PATTERN.finditer(locations)
            if m.group(1) in STATE_POSTAL_TO_FIPS}


def is_state_key(key: str) -> bool:
    return key.startswith(STATE_KEY_PREFIX)


def _extract_title(extras: str) -> str:
    if not extras:
        return ""
    m = PAGE_TITLE_PATTERN.search(extras)
    if not m:
        return ""
    return m.group(1).strip()[:300]


def _title_passes_service_outage(title: str) -> bool:
    """Title names a major service provider AND an outage/disruption word."""
    if not title:
        return False
    t = " " + title.lower() + " "
    return (any(p in t for p in SERVICE_PROVIDER_NAMES)
            and any(w in t for w in SERVICE_OUTAGE_WORDS))


def _title_passes_hazmat(title: str) -> bool:
    if not title:
        return False
    t = title.lower()
    return any(k in t for k in HAZMAT_KEYWORDS)


def _title_passes_road_closure(title: str) -> bool:
    """Title has a highway/road noun AND a closure word, with planned/partial/
    resolved language rejected so only major active closures pass."""
    if not title:
        return False
    t = " " + title.lower() + " "
    if any(k in t for k in ROAD_CLOSURE_REJECT):
        return False
    return (any(n in t for n in ROAD_NOUNS)
            and any(w in t for w in ROAD_CLOSURE_WORDS))


def _title_is_protest_event(title: str) -> bool:
    """Title indicates a protest/demonstration event — upcoming, ongoing, or
    just-occurred (past 24h). The LLM pass downstream confirms timing, reality,
    and location. Strictly broader than the old forward-looking-only gate."""
    if not title:
        return False
    t = title.lower()
    return (any(k in t for k in PROTEST_EVENT_KEYWORDS)
            or any(k in t for k in PROTEST_FORWARD_KEYWORDS))

def _title_is_utility(title: str) -> bool:
    if not title:
        return False
    t = title.lower()
    return any(k in t for k in UTILITY_KEYWORDS)


def _title_passes_transit_disruption(title: str) -> bool:
    """Strict filter: title needs disruption verb AND transit noun, no
    conditional/forward-looking/resolution language. LLM does precision pass."""
    if not title:
        return False
    t = " " + title.lower() + " "
    if any(k in t for k in TRANSIT_DISRUPTION_CONDITIONAL):
        return False
    if not any(v in t for v in TRANSIT_DISRUPTION_VERBS):
        return False
    if not any(n in t for n in TRANSIT_DISRUPTION_NOUNS):
        return False
    return True


# ---------------------------------------------------------------------------
# New categories (monthly threat reporting). Regexes are written to be valid
# in both Python `re` and BigQuery RE2 (no lookarounds/backreferences): the
# same "required" pattern of each category is pushed to SQL as its gate.
# ---------------------------------------------------------------------------

# Court/aftermath coverage of an older incident — not a new incident.
_LEGAL_AFTERMATH = (
    r"\b(?:sentence|sentences|sentenced|sentencing|pleads?|pleaded|convicted|"
    r"conviction|verdict|trial|jury|lawsuit|sues|sued|settlement|anniversary|"
    r"years after|years ago|life in prison|years in prison|prison sentence|"
    r"learns? (?:his |her |their )?fate|gets \d+ years|documentary|podcast|"
    r"movie|film)\b"
)

# --- bank_incident ---
BANK_NOUN = (
    r"\b(?:banks?|credit unions?|atms?|tellers?|armou?red (?:car|truck|vehicle)s?|"
    r"wells fargo|jpmorgan|bank of america)\b"
)
BANK_INCIDENT = (
    r"\b(?:rob|robs|robbed|robbing|robber|robbers|robbery|robberies|heist|heists|"
    r"hold-?up|held up|armed|gunm[ae]n|gunpoint|shoot|shoots|shooting|shootings|"
    r"shooter|shot|stab|stabs|stabbed|stabbing|assault|assaulted|attack|attacked|"
    r"bomb|bombs|bombing|bomb threat|explosive|explosives|explosion|"
    r"suspicious (?:package|device)|hostage|hostages|standoff|barricaded|"
    r"smash-and-grab|ram-raid|rammed|ripped out|stole|stolen|steal|theft|thief|"
    r"thieves|burglar|burglars|burglary|burglarized|break-in|broke into|killed|"
    r"murder|murdered|carjack|carjacked|carjacking|kidnap|kidnapped|kidnapping|"
    r"threat|threats|threatened|evacuated|lockdown)\b"
)
BANK_REJECT = (
    r"\b(?:food banks?|blood banks?|west bank|river ?banks?|piggy banks?|"
    r"world bank|central banks?|federal reserve|bank holiday|snow ?banks?|"
    r"data ?banks?|memory banks?|sperm banks?|milk banks?|diaper banks?|"
    r"clothing banks?|seed banks?|tissue banks?|bank shot|banking on|bank on|"
    r"left bank|south bank|outer banks|identity theft|fraud|scam|scams|"
    r"embezzle|embezzled|embezzlement|cyber ?attacks?|ransomware|hack|hacked|"
    r"hackers?|data breach|phishing)\b|" + _LEGAL_AFTERMATH
)

# --- workplace_violence ---
WV_ACTIVE = (
    r"\b(?:active[- ]shooter|active[- ]shooters|mass shootings?|"
    r"shooting spree|rampage|opened fire|open fire)\b"
)
WV_VIOLENCE = (
    r"\b(?:shoot|shoots|shooting|shootings|shooter|shot|gunm[ae]n|gunfire|"
    r"stab|stabs|stabbed|stabbing|stabbings|killed|kills|killing|murder|"
    r"murdered|murders|attack|attacked|attacks|assault|assaulted|assaults|"
    r"hostage|hostages|standoff|barricaded|bomb threat|"
    r"threatened to (?:shoot|kill|bomb)|workplace violence|violent incident)\b"
)
WV_PLACE = (
    r"\b(?:workplace|workplaces|worksite|work site|jobsite|job site|at work|"
    r"office|offices|office building|warehouse|factory|plant|"
    r"distribution center|fulfillment center|headquarters|hq|hospital|"
    r"clinic|medical center|nursing home|company|corporate|facility|"
    r"coworker|coworkers|co-worker|co-workers|employee|employees|employer|"
    r"worker|workers|staffer|staffers|former employee|ex-employee|manager|"
    r"supervisor|nurse|nurses|security guard|bank|banks)\b"
)
WV_REJECT = (
    r"\b(?:police shooting|officer-involved|officer involved|shot by police|"
    r"shot by (?:a |an )?(?:officer|deputy|trooper)|police shot|deputies shot|"
    r"video game)\b|" + _LEGAL_AFTERMATH
)

# --- executive_threat ---
EXEC_NOUN = (
    r"\b(?:ceo|ceos|chief executive|chief executives|chief executive officer|"
    r"executive|executives|exec|execs|c-suite|cfo|cfos|coo|coos|"
    r"company president|bank president|founder|founders|co-founder|chairman|"
    r"chairwoman|board member|board members|billionaire|billionaires|"
    r"business leader|business leaders|corporate leader|corporate leaders)\b"
)
EXEC_THREAT = (
    r"\b(?:threat|threats|threaten|threatened|threatening|death threat|"
    r"death threats|attack|attacked|assault|assaulted|shot|shooting|shoot|"
    r"gunman|killed|killing|murder|murdered|assassinate|assassinated|"
    r"assassination|stab|stabbed|stabbing|stalk|stalked|stalker|stalkers|"
    r"stalking|harass|harassed|harassment|harassing|swatted|swatting|doxed|"
    r"doxxed|doxing|doxxing|kidnap|kidnapped|kidnapping|plot|plotted|"
    r"plotting|targeted|bomb|explosive|arrested|charged|indicted)\b"
)
# Reject only unambiguous business/cyber coverage: a reject runs before the
# LLM, so a false reject loses an incident silently (e.g. "CEO receives death
# threats after layoffs" must survive, so layoffs/resignations aren't here).
EXEC_REJECT = (
    r"\b(?:earnings|quarterly|revenue|profit|profits|pay package|compensation|"
    r"salary|bonus|tariff|tariffs|merger|acquisition|ipo|stock price|"
    r"insider trading|securities fraud|cyber ?attacks?|cybersecurity|ransomware|"
    r"phishing)\b|" + _LEGAL_AFTERMATH
)

# --- online_threat ---
ONLINE_STANDALONE = (
    r"\b(?:online threats?|threatening (?:post|posts|message|messages|comment|"
    r"comments|video|videos)|social media threats?|swatted|swatting|"
    r"swatting calls?|doxed|doxxed|doxing|doxxing)\b"
)
ONLINE_THREAT = (
    r"\b(?:threat|threats|threatened|threatening|death threat|death threats|"
    r"hoax|incite|incited|inciting|incitement|calls? for violence|"
    r"called for violence|terroristic|kill|shoot|bomb|mass shooting)\b"
)
ONLINE_CHANNEL = (
    r"\b(?:online|social media|facebook|instagram|tiktok|snapchat|twitter|"
    r"reddit|discord|telegram|youtube|4chan|8kun|x post|on x|post|posts|posted|"
    r"posting|message board|group chat|livestream|livestreamed|email|emails|"
    r"e-mail|e-mails|emailed|texted|text message|text messages|voicemail|"
    r"voicemails|comment section|forum)\b"
)
# Cyber activity is out of scope; only clearly-cyber terms are rejected here
# (fraud, misinformation or AI-made content can still carry a real threat).
ONLINE_REJECT = (
    r"\b(?:data breach|ransomware|hack|hacked|hacker|hackers|hacking|phishing|"
    r"malware|cyber ?attacks?|cybersecurity|robocall|robocalls|spam|"
    r"threat actors?|threat intelligence)\b|" + _LEGAL_AFTERMATH
)

_RX = {name: re.compile(pat) for name, pat in {
    "bank_noun": BANK_NOUN, "bank_incident": BANK_INCIDENT,
    "bank_reject": BANK_REJECT,
    "wv_active": WV_ACTIVE, "wv_violence": WV_VIOLENCE, "wv_place": WV_PLACE,
    "wv_reject": WV_REJECT,
    "exec_noun": EXEC_NOUN, "exec_threat": EXEC_THREAT, "exec_reject": EXEC_REJECT,
    "online_standalone": ONLINE_STANDALONE, "online_threat": ONLINE_THREAT,
    "online_channel": ONLINE_CHANNEL, "online_reject": ONLINE_REJECT,
}.items()}


def _title_passes_bank_incident(title: str) -> bool:
    if not title:
        return False
    t = title.lower()
    if _RX["bank_reject"].search(t):
        return False
    return bool(_RX["bank_noun"].search(t) and _RX["bank_incident"].search(t))


def _title_passes_workplace_violence(title: str) -> bool:
    if not title:
        return False
    t = title.lower()
    if _RX["wv_reject"].search(t):
        return False
    if _RX["wv_active"].search(t):
        return True
    return bool(_RX["wv_violence"].search(t) and _RX["wv_place"].search(t))


def _title_passes_executive_threat(title: str) -> bool:
    if not title:
        return False
    t = title.lower()
    if _RX["exec_reject"].search(t):
        return False
    return bool(_RX["exec_noun"].search(t) and _RX["exec_threat"].search(t))


def _title_passes_online_threat(title: str) -> bool:
    if not title:
        return False
    t = title.lower()
    if _RX["online_reject"].search(t):
        return False
    if _RX["online_standalone"].search(t):
        return True
    return bool(_RX["online_threat"].search(t) and _RX["online_channel"].search(t))


# ---------------------------------------------------------------------------
# Category registry
# ---------------------------------------------------------------------------

def _rx_escape(s: str) -> str:
    """Escape a literal for a regex valid in both Python `re` and RE2.
    (re.escape also escapes spaces, '&' and '-', which RE2 rejects.)"""
    return re.sub(r"([.^$|?*+()\[\]{}\\])", r"\\\1", s)


def _literal_gate(*keyword_lists: Iterable[str]) -> str:
    words = sorted({k for lst in keyword_lists for k in lst}, key=lambda k: (-len(k), k))
    return "(?:" + "|".join(_rx_escape(w) for w in words) + ")"


# Each category: GKG theme / organization prefilter (substring match, same as
# the former per-category SQL `LIKE '%X%'`; None = no prefilter), the exact
# Python title filter, `gate`: regexes that every title passing the filter
# must ALL match, and optionally `reject`: a regex no passing title matches.
# Gates and reject are pushed to SQL so only candidate rows leave BigQuery;
# tests/test_gdelt_filters.py checks that the filter implies them.
CATEGORY_SPECS: dict[str, dict] = {
    "protest": {
        "themes": ("PROTEST",), "orgs": None,
        "title": _title_is_protest_event,
        "gate": (_literal_gate(PROTEST_EVENT_KEYWORDS, PROTEST_FORWARD_KEYWORDS),),
    },
    "utility_outage": {
        "themes": ("POWER_OUTAGE", "WATER_SHORTAGE"), "orgs": None,
        "title": _title_is_utility,
        "gate": (_literal_gate(UTILITY_KEYWORDS),),
    },
    "transit_disruption": {
        "themes": ("STRIKE", "TRANSPORT", "INFRASTRUCTURE", "MANMADE_DISASTER"),
        "orgs": None,
        "title": _title_passes_transit_disruption,
        "gate": (_literal_gate(TRANSIT_DISRUPTION_VERBS),),
    },
    "service_provider_outage": {
        "themes": None,
        "orgs": ("microsoft", "google", "amazon", "oracle", "cloudflare",
                 "salesforce", "verizon", "at&t", "t-mobile", "comcast",
                 "akamai", "fastly", "cisco", "okta"),
        "title": _title_passes_service_outage,
        "gate": (_literal_gate(SERVICE_OUTAGE_WORDS),),
    },
    "hazmat_incident": {
        "themes": ("MANMADE_DISASTER", "ENV_OIL", "HAZMAT"), "orgs": None,
        "title": _title_passes_hazmat,
        "gate": (_literal_gate(HAZMAT_KEYWORDS),),
    },
    "road_closure": {
        "themes": ("TRANSPORT", "INFRASTRUCTURE", "MANMADE_DISASTER"), "orgs": None,
        "title": _title_passes_road_closure,
        "gate": (_literal_gate(ROAD_CLOSURE_WORDS),),
    },
    "bank_incident": {
        "themes": None, "orgs": None,
        "title": _title_passes_bank_incident,
        "gate": (BANK_NOUN, BANK_INCIDENT),
        "reject": BANK_REJECT,
    },
    "workplace_violence": {
        "themes": None, "orgs": None,
        "title": _title_passes_workplace_violence,
        # active OR (violence AND place)  =>  (active OR violence) AND (active OR place)
        "gate": ("(?:" + WV_ACTIVE + "|" + WV_VIOLENCE + ")",
                 "(?:" + WV_ACTIVE + "|" + WV_PLACE + ")"),
        "reject": WV_REJECT,
    },
    "executive_threat": {
        "themes": None, "orgs": None,
        "title": _title_passes_executive_threat,
        "gate": (EXEC_NOUN, EXEC_THREAT),
        "reject": EXEC_REJECT,
    },
    "online_threat": {
        "themes": None, "orgs": None,
        "title": _title_passes_online_threat,
        "gate": ("(?:" + ONLINE_STANDALONE + "|" + ONLINE_THREAT + ")",
                 "(?:" + ONLINE_STANDALONE + "|" + ONLINE_CHANNEL + ")"),
        "reject": ONLINE_REJECT,
    },
}

GDELT_CATEGORIES = tuple(CATEGORY_SPECS)
# Categories added for monthly threat reporting.
THREAT_CATEGORIES = ("bank_incident", "workplace_violence",
                     "executive_threat", "online_threat")
# When one article is confirmed in several threat categories, it is kept only
# in the first of these (threat-type categories before place-type ones): an
# online threat against an executive is an executive_threat; a shooting at a
# bank is a bank_incident, not workplace_violence.
THREAT_PRECEDENCE = ("executive_threat", "online_threat",
                     "bank_incident", "workplace_violence")


def _prefilter_passes(spec: dict, themes: str, orgs_lower: str) -> bool:
    if spec["themes"] is None and spec["orgs"] is None:
        return True
    if spec["themes"] and any(t in themes for t in spec["themes"]):
        return True
    if spec["orgs"] and any(o in orgs_lower for o in spec["orgs"]):
        return True
    return False


def categorize(title: str, themes: str, orgs: str,
               categories: Iterable[str] = GDELT_CATEGORIES) -> list[str]:
    """Categories whose prefilter and title filter this row passes."""
    orgs_lower = (orgs or "").lower()
    out = []
    for cat in categories:
        spec = CATEGORY_SPECS[cat]
        if _prefilter_passes(spec, themes or "", orgs_lower) and spec["title"](title):
            out.append(cat)
    return out


def clean_title(raw: str | None) -> str:
    """Page title as stored: HTML entities decoded, whitespace collapsed,
    truncated to 300 chars."""
    if not raw:
        return ""
    t = html.unescape(raw)
    t = re.sub(r"\s+", " ", t).strip()
    return t[:300]



# Foreign country-code TLDs — GDELT already restricts to US *locations*, but
# foreign outlets reporting on US events slip through (e.g. a Mexican paper on a
# US protest). Drop sources on a clear foreign ccTLD; keep .com/.org/.net/.gov/
# .edu/.us and generic gTLDs (a US outlet's default).
_FOREIGN_TLDS = (
    ".mx", ".uk", ".ca", ".au", ".in", ".de", ".fr", ".es", ".it", ".br",
    ".ru", ".cn", ".jp", ".kr", ".za", ".ng", ".pk", ".ph", ".id", ".my",
    ".sg", ".ae", ".ie", ".nz", ".nl", ".se", ".no", ".fi", ".dk", ".pl",
    ".tr", ".ar", ".cl", ".pe", ".ve", ".ec", ".gt", ".bo", ".py", ".uy",
    ".pt", ".gr", ".cz", ".ro", ".hu", ".ua", ".il", ".sa", ".qa", ".lk",
    ".bd", ".np", ".vn", ".th", ".hk", ".tw", ".ke", ".gh", ".tz", ".ug",
    ".zw", ".et", ".dz", ".ma", ".eg", ".jo", ".lb", ".kw", ".om", ".bh",
)


def _is_us_source(domain: str) -> bool:
    d = (domain or "").strip().lower().rstrip("/")
    if not d:
        return True  # unknown domain — don't drop
    return not any(d.endswith(tld) for tld in _FOREIGN_TLDS)


def _norm_title(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()


def _merge_us_sources(articles: list[dict]) -> list[dict]:
    """Drop foreign-outlet articles, then collapse same-event duplicates (same
    normalized title) into one entry with a merged `sources` list. `url`/`domain`
    stay as the primary (first) source for prompt/back-compat."""
    groups: dict[str, dict] = {}
    order: list[str] = []
    for a in articles:
        if not _is_us_source(a.get("domain", "")):
            continue
        key = _norm_title(a.get("title", ""))
        src = {"url": a.get("url", ""), "domain": a.get("domain", "")}
        g = groups.get(key)
        if g is None:
            merged = dict(a)
            merged["sources"] = [src] if src["url"] else []
            groups[key] = merged
            order.append(key)
        else:
            if a.get("is_new"):
                g["is_new"] = True
            if src["url"] and src not in g["sources"]:
                g["sources"].append(src)
    return [groups[k] for k in order]


# ---------------------------------------------------------------------------
# Query
# ---------------------------------------------------------------------------

def _sql_prefilter(spec: dict) -> str:
    """SQL form of a category's theme/org prefilter (same substring semantics
    as _prefilter_passes); TRUE when the category has none."""
    conds = [f"V2Themes LIKE '%{t}%'" for t in (spec["themes"] or ())]
    conds += [f"LOWER(V2Organizations) LIKE '%{o}%'" for o in (spec["orgs"] or ())]
    return "(" + " OR ".join(conds) + ")" if conds else "TRUE"


def _sql_category_condition(cat: str) -> str:
    spec = CATEGORY_SPECS[cat]
    parts = [_sql_prefilter(spec)] if (spec["themes"] or spec["orgs"]) else []
    parts += [f"REGEXP_CONTAINS(t, @gate_{cat}_{i})" for i in range(len(spec["gate"]))]
    if spec.get("reject"):
        parts.append(f"NOT REGEXP_CONTAINS(t, @reject_{cat})")
    return "(" + " AND ".join(parts) + ")"


def build_query(categories: Iterable[str] = GDELT_CATEGORIES) -> str:
    """One GKG scan for all categories over [@start_ts, @end_ts).

    Window: GKG `DATE` (YYYYMMDDHHMMSS, UTC) in [@start_int, @end_int). The
    `_PARTITIONTIME` bounds cover every daily partition that can hold such a
    row (a row is loaded at or after its DATE, so the upper bound extends to
    the end of @end_ts's day) and let BigQuery prune the rest.

    Row gate: US location AND, for at least one category, that category's
    theme/org prefilter AND all its title gates (`@gate_<category>_<i>`) AND
    not its reject pattern (`@reject_<category>`), as RE2 on
    ' ' + lower(title) + ' '. Each category's exact filter then runs in
    Python (categorize); the SQL conditions only have to be implied by it.
    """
    categories = list(categories)
    per_cat = "\n     OR ".join(_sql_category_condition(c) for c in categories)
    return f"""
WITH base AS (
  SELECT
    DocumentIdentifier AS url,
    SourceCommonName   AS domain,
    V2Themes,
    V2Organizations,
    V2Locations        AS locations,
    DATE               AS date_int,
    REGEXP_EXTRACT(Extras, r'(?s)<PAGE_TITLE>(.*?)</PAGE_TITLE>') AS title
  FROM `gdelt-bq.gdeltv2.gkg_partitioned`
  WHERE _PARTITIONTIME >= TIMESTAMP_TRUNC(@start_ts, DAY)
    AND _PARTITIONTIME <  TIMESTAMP_ADD(TIMESTAMP_TRUNC(@end_ts, DAY), INTERVAL 1 DAY)
    AND DATE >= @start_int
    AND DATE <  @end_int
    AND V2Locations LIKE '%#US#%'
),
titled AS (
  SELECT *, CONCAT(' ', LOWER(title), ' ') AS t
  FROM base
  WHERE title IS NOT NULL
)
SELECT url, domain, V2Themes AS themes, V2Organizations AS orgs, locations,
       date_int, title
FROM titled
WHERE {per_cat}
LIMIT {ROW_LIMIT}
"""


def _date_int(dt: datetime) -> int:
    return int(dt.astimezone(timezone.utc).strftime("%Y%m%d%H%M%S"))


def parse_seendate(s: str | int | None) -> datetime | None:
    """GKG DATE (YYYYMMDDHHMMSS, UTC) -> aware datetime, or None."""
    s = str(s or "")
    if len(s) < 14:
        return None
    try:
        return datetime(int(s[0:4]), int(s[4:6]), int(s[6:8]),
                        int(s[8:10]), int(s[10:12]), int(s[12:14]),
                        tzinfo=timezone.utc)
    except ValueError:
        return None


def _query_params(start: datetime, end: datetime, categories: Iterable[str]):
    from google.cloud import bigquery
    start = start.astimezone(timezone.utc)
    end = end.astimezone(timezone.utc)
    return [
        bigquery.ScalarQueryParameter("start_ts", "TIMESTAMP", start),
        bigquery.ScalarQueryParameter("end_ts", "TIMESTAMP", end),
        bigquery.ScalarQueryParameter("start_int", "INT64", _date_int(start)),
        bigquery.ScalarQueryParameter("end_int", "INT64", _date_int(end)),
    ] + [
        bigquery.ScalarQueryParameter(f"gate_{c}_{i}", "STRING", g)
        for c in categories for i, g in enumerate(CATEGORY_SPECS[c]["gate"])
    ] + [
        bigquery.ScalarQueryParameter(f"reject_{c}", "STRING", CATEGORY_SPECS[c]["reject"])
        for c in categories if CATEGORY_SPECS[c].get("reject")
    ]


def estimate_bytes(start: datetime, end: datetime,
                   categories: Iterable[str] = GDELT_CATEGORIES,
                   client=None) -> int:
    """Bytes the query would scan (BigQuery dry run; free, nothing billed)."""
    from google.cloud import bigquery
    categories = list(categories)
    client = client or _build_client()
    cfg = bigquery.QueryJobConfig(dry_run=True, use_query_cache=False,
                                  query_parameters=_query_params(start, end, categories))
    job = client.query(build_query(categories), job_config=cfg)
    return int(job.total_bytes_processed or 0)


def _shape_article(row, title: str, now: datetime) -> dict:
    seen = parse_seendate(row.date_int)
    return {
        "title": title,
        "url": row.url or "",
        "domain": row.domain or "",
        "seendate": str(row.date_int) if row.date_int else "",
        "is_new": bool(seen and (now - seen) < timedelta(hours=12)),
    }


def collect_gdelt_by_county(
    start: datetime | None = None,
    end: datetime | None = None,
    categories: Iterable[str] = GDELT_CATEGORIES,
    max_gb: float | None = None,
    client=None,
) -> tuple[dict[str, dict[str, list[dict]]], dict]:
    """Run the GKG query for [start, end); return (key -> {category:
    [articles]}, stats). Keys are county FIPS, or `ST:<postal>` for articles
    GDELT places in a state but no county.

    Defaults to the 24 hours before now. Articles are US-sourced and
    same-title duplicates are merged (`sources`). `stats` reports rows
    returned, bytes processed, whether the row limit was hit, and per
    category the titles that passed its filter and the counties matched.
    """
    from google.cloud import bigquery

    categories = list(categories)
    end = end or datetime.now(timezone.utc)
    start = start or end - timedelta(hours=24)
    client = client or _build_client()
    max_bytes = int((max_gb if max_gb is not None else DEFAULT_MAX_GB) * 1e9)
    cfg = bigquery.QueryJobConfig(
        query_parameters=_query_params(start, end, categories),
        maximum_bytes_billed=max_bytes,
    )
    job = client.query(build_query(categories), job_config=cfg)
    rows = list(job.result())
    bytes_processed = int(job.total_bytes_processed or 0)
    log.info("GDELT GKG %s .. %s: %d rows, scanned %.2f GB",
             start.isoformat(timespec="minutes"), end.isoformat(timespec="minutes"),
             len(rows), bytes_processed / 1e9)
    if not rows:
        log.warning("GDELT GKG: 0 rows — possible partition lag or quiet window.")
    if len(rows) >= ROW_LIMIT:
        log.warning("GDELT GKG: hit row limit %d; some candidates were dropped", ROW_LIMIT)

    now = datetime.now(timezone.utc)
    per_cat: dict[str, dict[str, list[dict]]] = {c: defaultdict(list) for c in categories}
    seen: dict[tuple[str, str], set[str]] = defaultdict(set)
    passed = {c: 0 for c in categories}
    no_location = {c: 0 for c in categories}
    unknown_fips: set[str] = set()
    samples: dict[str, list[str]] = {c: [] for c in categories}
    for row in rows:
        title = clean_title(row.title)
        if not title:
            continue
        cats = categorize(title, row.themes or "", row.orgs or "", categories)
        if not cats:
            continue
        counties = _extract_counties_from_locations(row.locations or "")
        unknown = counties - KNOWN_FIPS
        if unknown:
            unknown_fips.update(unknown)
        keys = counties
        if not keys:
            # No county: keep it at state level when GDELT names a US state.
            keys = {STATE_KEY_PREFIX + st
                    for st in _extract_states_from_locations(row.locations or "")}
        for cat in cats:
            passed[cat] += 1
            if len(samples[cat]) < LOG_SAMPLES and title not in samples[cat]:
                samples[cat].append(title)
            if not keys:
                no_location[cat] += 1
                continue
            article = _shape_article(row, title, now)
            url = article["url"]
            places = _county_places(row.locations or "")
            for fips in keys:
                if url and url in seen[(cat, fips)]:
                    continue
                seen[(cat, fips)].add(url)
                a = dict(article)
                if fips in places:
                    a["gdelt_place"] = places[fips]
                per_cat[cat][fips].append(a)

    by_county: dict[str, dict[str, list[dict]]] = defaultdict(
        lambda: {cat: [] for cat in GDELT_CATEGORIES}
    )
    for category, results in per_cat.items():
        for fips, arts in results.items():
            # US-source filter + same-event dedupe with merged source links.
            merged = _merge_us_sources(arts)
            if merged:
                by_county[fips][category] = merged
    out = {k: v for k, v in by_county.items() if any(v.values())}

    stats = {
        "window_start": start.isoformat(),
        "window_end": end.isoformat(),
        "rows": len(rows),
        "row_limit_hit": len(rows) >= ROW_LIMIT,
        "bytes_processed": bytes_processed,
        "titles_passed": passed,
        "counties_by_category": {
            c: sum(1 for k, v in out.items() if v.get(c) and not is_state_key(k))
            for c in categories},
        "state_only_by_category": {
            c: sum(1 for k, v in out.items() if v.get(c) and is_state_key(k))
            for c in categories},
        "no_us_location": no_location,
        "unknown_fips": sorted(unknown_fips)[:50],
    }
    if unknown_fips:
        log.warning("GDELT: %d county code(s) not in reference/counties.json: %s",
                    len(unknown_fips), sorted(unknown_fips)[:20])
    for c in categories:
        log.info("GDELT %s: %d titles passed filter, %d counties",
                 c, passed[c], stats["counties_by_category"][c])
        for t in samples[c]:
            log.info("GDELT %s sample: %s", c, t)
    return out, stats


def apply_threat_precedence(by_fips: dict[str, dict[str, list[dict]]]) -> int:
    """Keep an article (by url) in only its highest-precedence threat
    category (THREAT_PRECEDENCE), in place. Returns the number of county
    items removed."""
    best: dict[str, int] = {}
    for buckets in by_fips.values():
        for rank, cat in enumerate(THREAT_PRECEDENCE):
            for a in buckets.get(cat, []):
                u = a.get("url")
                if u and rank < best.get(u, len(THREAT_PRECEDENCE)):
                    best[u] = rank
    removed = 0
    for buckets in by_fips.values():
        for rank, cat in enumerate(THREAT_PRECEDENCE):
            items = buckets.get(cat)
            if not items:
                continue
            kept = [a for a in items if best.get(a.get("url"), rank) >= rank]
            removed += len(items) - len(kept)
            buckets[cat] = kept
    return removed


def restrict_to_since(by_fips: dict[str, dict[str, list[dict]]],
                      since: datetime) -> dict[str, dict[str, list[dict]]]:
    """Copy keeping only articles seen at/after `since` (the live 24h feed);
    counties left with nothing are dropped. Undated articles are kept."""
    out: dict[str, dict[str, list[dict]]] = {}
    for fips, buckets in by_fips.items():
        nb = {}
        for cat, items in buckets.items():
            nb[cat] = [a for a in items
                       if (parse_seendate(a.get("seendate")) or since) >= since]
        if any(nb.values()):
            out[fips] = nb
    return out



def merge_borough_into_county(
    county_results: dict[str, dict[str, list[dict]]],
    boroughs: Iterable[dict],
) -> dict[str, dict[str, list[dict]]]:
    """No-op — GKG location tagging already attributes events to NYC county FIPS."""
    return county_results
