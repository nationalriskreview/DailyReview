"""Gemini Flash final-pass classifier for GDELT articles.

Takes the GDELT bucketed output and asks, once per unique (category,
article): does this article report a real event of this category? The model
answers with a small JSON object (see RESPONSE_SCHEMA) that also carries the
details the monthly threat reporting needs: incident subtype, target type,
whether a financial institution is involved, violence, casualties, arrest,
and the event date. Articles the model rejects are dropped; kept articles are
annotated with those fields (see ANNOTATION_FIELDS).

Sized for Gemini Flash free tier:
  - 15 RPM   (we sleep ~4.5s between calls)
  - a daily request cap (we cap at MAX_CALLS_PER_RUN)
The free tier limits requests, not tokens, so GEMINI_BATCH_SIZE > 1 classifies
that many articles of one category per call (one JSON result per article, by
id). An article missing from a batch reply is left unverified, like a failed
call. GEMINI_BATCH_SIZE=1 (the default) keeps one call per article.

Gracefully degrades: if GEMINI_API_KEY is unset or a call fails (after
retrying 429/5xx/network errors), that article is passed through unchanged
(fail-open) and annotated `llm_verified: false`. The pipeline never fails
because of this filter, but every unverified article is counted (`errors`,
`unverified_articles`, `error_kinds`) so run health shows partial/failed
instead of a clean "ok" over unfiltered output. After MAX_CONSECUTIVE_ERRORS
failures in a row (quota exhausted, model retired, key revoked) the remaining
articles are not attempted.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from datetime import date

log = logging.getLogger(__name__)

API_KEY = os.environ.get("GEMINI_API_KEY", "")
MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.1-flash-lite")
ENDPOINT = (
    f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent"
)
DELAY_BETWEEN_CALLS = float(os.environ.get("GEMINI_DELAY_SEC", "4.5"))
MAX_CALLS_PER_RUN = int(os.environ.get("GEMINI_MAX_CALLS", "300"))
HTTP_TIMEOUT = 30
MAX_ATTEMPTS = int(os.environ.get("GEMINI_MAX_ATTEMPTS", "3"))
RETRY_BACKOFF_SEC = float(os.environ.get("GEMINI_RETRY_BACKOFF_SEC", "10"))
MAX_CONSECUTIVE_ERRORS = int(os.environ.get("GEMINI_MAX_CONSECUTIVE_ERRORS", "10"))
MAX_OUTPUT_TOKENS = int(os.environ.get("GEMINI_MAX_OUTPUT_TOKENS", "256"))
BATCH_SIZE = max(1, int(os.environ.get("GEMINI_BATCH_SIZE", "1")))
# Parallel calls per wave (paid tier only; the free tier allows ~15 a minute).
# With CONCURRENCY > 1, DELAY_BETWEEN_CALLS is the pause between waves.
CONCURRENCY = max(1, int(os.environ.get("GEMINI_CONCURRENCY", "1")))
# Output budget per article in a batch reply (one verdict object is ~60-90 tokens).
BATCH_TOKENS_PER_ITEM = int(os.environ.get("GEMINI_BATCH_TOKENS_PER_ITEM", "160"))
LOG_SAMPLES = int(os.environ.get("GDELT_LOG_SAMPLES", "5"))
# A "match" whose event_date is more than this many days before publication
# is coverage of an old incident (arrest, trial, sentencing): rejected as stale.
STALE_EVENT_DAYS = int(os.environ.get("GEMINI_STALE_EVENT_DAYS", "14"))

CATEGORY_DEFINITIONS = {
    "protest": (
        "a public protest, demonstration, march, rally, strike picket, vigil, "
        "or civil-unrest event that is either currently happening, happened in "
        "the past 24h, or is announced/scheduled for the next few days at a "
        "specific named location"
    ),
    "utility_outage": (
        "a significant, currently ongoing or very recent (past 24h) disruption "
        "to public utilities such as a power grid failure, major blackout, "
        "water main break causing a boil water advisory, or severe water shortage"
    ),
    "transit_disruption": (
        "a major, currently active disruption to mass-transit service such as "
        "a transit-worker strike, train derailment, full line or system "
        "shutdown, mass cancellation of trains, or evacuation of a transit "
        "facility. Routine delays, single-train mechanical issues, planned "
        "weekend track work, and station-level accessibility outages do NOT "
        "qualify."
    ),
    "service_provider_outage": (
        "a significant operational outage or service disruption at a major "
        "technology, cloud, or telecom provider (e.g. Microsoft/Azure, Google "
        "Cloud, AWS, Oracle, Cloudflare, Salesforce, Verizon, AT&T, T-Mobile, "
        "Comcast) that is currently affecting users — not a product launch, "
        "earnings, security-patch, or business-deal story"
    ),
    "hazmat_incident": (
        "a hazardous-materials or industrial accident such as a chemical "
        "spill/leak, plant or refinery explosion, gas or toxic release, or "
        "pipeline rupture, that is causing evacuations, shelter-in-place, or "
        "area closures at a specific named location"
    ),
    "road_closure": (
        "a major roadway closure — an interstate, highway, freeway, key bridge "
        "or tunnel closed or blocked in both directions or across all lanes due "
        "to an incident, crash, flooding, or damage. Routine lane closures, "
        "single-lane or ramp closures, and planned construction do NOT qualify."
    ),
    "bank_incident": (
        "a robbery, attempted robbery, or violent or threatening incident "
        "(shooting, assault, hostage situation, bomb threat, suspicious device, "
        "ATM theft or attack, armored-car robbery) at or against a bank, credit "
        "union, ATM, or armored cash vehicle. Fraud, scams, embezzlement, "
        "cyber attacks, and court or sentencing news about an older incident "
        "do NOT qualify."
    ),
    "workplace_violence": (
        "a violent incident or credible threat of violence at a workplace — "
        "by a current or former employee, a customer or client, or a "
        "domestic partner of an employee — or an active-shooter or mass-"
        "shooting event at any public venue. Ordinary street crime, robberies "
        "without an active shooter, police shootings, and court or sentencing "
        "news about an older incident do NOT qualify."
    ),
    "executive_threat": (
        "a threat, attack, plot, stalking, harassment, swatting, or doxxing "
        "directed at a named corporate executive, company founder, board "
        "member, or similar business leader, including arrests or charges for "
        "such threats. Business news (earnings, layoffs, pay), criticism, "
        "cyber attacks, fraud, and court or sentencing news about an older "
        "incident do NOT qualify."
    ),
    "online_threat": (
        "a threat of physical violence made online or by electronic message "
        "(social media post, video, email, text, forum), a swatting or "
        "doxxing incident, or an online call to violence against people or "
        "places, including arrests or charges for such threats. Cyber attacks, "
        "hacking, scams, fraud, misinformation, and court or sentencing news "
        "about an older incident do NOT qualify."
    ),
}

# Allowed `subtype` values per category (anything else is stored as "other").
SUBTYPES = {
    "protest": ["demonstration", "march", "rally", "strike_picket", "vigil",
                "sit_in", "riot", "counter_protest", "other"],
    "utility_outage": ["power_outage", "water_outage", "boil_water_advisory",
                       "gas_outage", "other"],
    "transit_disruption": ["strike", "derailment", "shutdown", "mass_cancellation",
                           "evacuation", "other"],
    "service_provider_outage": ["cloud", "telecom", "saas", "other"],
    "hazmat_incident": ["chemical_spill", "gas_leak", "explosion", "fire",
                        "toxic_release", "pipeline", "other"],
    "road_closure": ["crash", "flooding", "damage", "police_activity", "weather", "other"],
    "bank_incident": ["robbery", "takeover_robbery", "attempted_robbery", "atm_attack",
                      "armored_car_robbery", "assault", "shooting", "hostage",
                      "bomb_threat", "suspicious_device", "other"],
    "workplace_violence": ["active_shooter", "mass_shooting", "shooting", "stabbing",
                           "assault", "hostage", "threat", "other"],
    "executive_threat": ["threat", "physical_attack", "plot", "stalking_harassment",
                         "swatting", "doxxing", "other"],
    "online_threat": ["threat_post", "threat_message", "swatting", "doxxing",
                      "incitement", "hoax_threat", "other"],
}

TARGET_TYPES = ["financial_institution", "corporate_office", "retail", "healthcare",
                "school", "government", "industrial", "transportation", "residential",
                "public_space", "religious", "individual", "other", "unknown"]

# Gemini structured output (OpenAPI subset). Nullable fields may be null when
# the title doesn't say.
RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "match": {"type": "BOOLEAN"},
        "subtype": {"type": "STRING", "nullable": True},
        "target_type": {"type": "STRING"},
        "financial_institution": {"type": "BOOLEAN"},
        "violent": {"type": "BOOLEAN", "nullable": True},
        "fatalities": {"type": "INTEGER", "nullable": True},
        "injuries": {"type": "INTEGER", "nullable": True},
        "arrest": {"type": "BOOLEAN", "nullable": True},
        "event_date": {"type": "STRING", "nullable": True},
        "event_locations": {"type": "ARRAY", "items": {"type": "STRING"}},
    },
    "required": ["match", "subtype", "target_type", "financial_institution",
                 "violent", "fatalities", "injuries", "arrest", "event_date",
                 "event_locations"],
}
BATCH_RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "results": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {"id": {"type": "INTEGER"}, **RESPONSE_SCHEMA["properties"]},
                "required": ["id", *RESPONSE_SCHEMA["required"]],
            },
        },
    },
    "required": ["results"],
}
# Set to False for the rest of the run if the API rejects the schema (HTTP 400
# naming it); the prompt still asks for the same JSON object.
_use_schema = True

# Fields added to every article that leaves this filter.
ANNOTATION_FIELDS = ("llm_verified", "subtype", "target_type", "financial_institution",
                     "violent", "fatalities", "injuries", "arrest", "event_date",
                     "event_locations")

# Classification order when the per-run cap may be reached: the threat
# categories feed monthly reporting, so they are classified first.
CATEGORY_PRIORITY = ("bank_incident", "workplace_violence", "executive_threat",
                     "online_threat", "protest", "utility_outage", "transit_disruption",
                     "service_provider_outage", "hazmat_incident", "road_closure")


def _published(article: dict) -> str:
    s = article.get("seendate") or ""
    if len(s) >= 12 and s[:8].isdigit():
        return f"{s[0:4]}-{s[4:6]}-{s[6:8]} {s[8:10]}:{s[10:12]} UTC"
    return "unknown"


def _build_prompt(category: str, article: dict) -> str:
    """Location-agnostic event-type classification. We ask only whether the
    article reports a real event of this category — geographic attribution to
    counties is GDELT's job (V2Locations), so the same article is classified
    once and the verdict is applied to every county it was tagged to."""
    definition = CATEGORY_DEFINITIONS.get(category, category)
    title = article.get("title") or "(no title)"
    domain = article.get("domain") or ""
    url = article.get("url") or ""
    subtypes = ", ".join(SUBTYPES.get(category, ["other"]))
    return (
        "You are evaluating news articles to identify real-world events.\n"
        "Consider the domain's reputation. Prioritize local news, .gov, or .edu. "
        "Be highly skeptical of generic content aggregator sites.\n\n"
        f'Category "{category}" means: {definition}.\n\n'
        "Article:\n"
        f"  Title: {title}\n"
        f"  Domain: {domain}\n"
        f"  URL: {url}\n"
        f"  Published: {_published(article)}\n\n"
        "Decide whether this article reports a real event matching that "
        "definition, at a specific location in the United States, whose "
        "underlying incident is recent relative to the publication time "
        "(happening now, within the past 7 days, or scheduled for the next few "
        "days). An arrest, charge, court hearing, or sentencing for an incident "
        "that happened more than 7 days before publication is NOT a match — "
        "the incident was already counted when it happened. match=false also "
        "for opinion/analysis, historical retrospectives, anniversaries, "
        "planned-then-cancelled or resolved events, fiction, or unrelated topics.\n\n"
        "Reply with a JSON object only:\n"
        '  "match": true or false\n'
        f'  "subtype": one of [{subtypes}], or null when match is false\n'
        f'  "target_type": one of [{", ".join(TARGET_TYPES)}]\n'
        '  "financial_institution": true if a bank, credit union, ATM, armored '
        "cash vehicle, or other financial institution or its staff is the "
        "location or target, else false\n"
        '  "violent": true if anyone was physically attacked or weapons were '
        "used, false if not, null if unknown\n"
        '  "fatalities": number killed if the title states it, else null\n'
        '  "injuries": number injured if the title states it, else null\n'
        '  "arrest": true if an arrest or charge is reported, else null\n'
        '  "event_date": the date the underlying incident occurred (or is '
        "scheduled), as YYYY-MM-DD, if it can be determined — for arrests or "
        "court news, the date of the original incident, not of the arrest or "
        "hearing; else null\n"
        + LOCATION_SPEC +
        "Base every field only on the title, domain, and URL; use null rather "
        "than guessing."
    )


LOCATION_SPEC = (
    '  "event_locations": where in the United States the incident physically '
    'happens or happened, as a list of "City, ST" (or "ST" when no city is '
    "named) with two-letter state codes, at most 5. NOT places only mentioned "
    "for context: other regions affected by something else, places bracing "
    "for a different event, where reactions or comments came from. [] when "
    "the incident is outside the United States or no US place can be "
    "determined\n"
)

_FIELDS_SPEC = (
    '  "target_type": one of [{targets}]\n'
    '  "financial_institution": true if a bank, credit union, ATM, armored '
    "cash vehicle, or other financial institution or its staff is the "
    "location or target, else false\n"
    '  "violent": true if anyone was physically attacked or weapons were '
    "used, false if not, null if unknown\n"
    '  "fatalities": number killed if the title states it, else null\n'
    '  "injuries": number injured if the title states it, else null\n'
    '  "arrest": true if an arrest or charge is reported, else null\n'
    '  "event_date": the date the underlying incident occurred (or is '
    "scheduled), as YYYY-MM-DD, if it can be determined — for arrests or "
    "court news, the date of the original incident, not of the arrest or "
    "hearing; else null\n"
) + LOCATION_SPEC


def _build_batch_prompt(category: str, articles: list[dict]) -> str:
    """The single-article prompt's rules, applied to several articles of one
    category at once; each is judged on its own and answered by its id."""
    definition = CATEGORY_DEFINITIONS.get(category, category)
    subtypes = ", ".join(SUBTYPES.get(category, ["other"]))
    listing = "".join(
        f"[{i}] Title: {a.get('title') or '(no title)'}\n"
        f"    Domain: {a.get('domain') or ''}\n"
        f"    URL: {a.get('url') or ''}\n"
        f"    Published: {_published(a)}\n"
        for i, a in enumerate(articles, 1))
    return (
        "You are evaluating news articles to identify real-world events.\n"
        "Consider the domain's reputation. Prioritize local news, .gov, or .edu. "
        "Be highly skeptical of generic content aggregator sites.\n\n"
        f'Category "{category}" means: {definition}.\n\n'
        f"Articles ({len(articles)}):\n{listing}\n"
        "Judge EACH article independently. For each, decide whether it reports "
        "a real event matching that definition, at a specific location in the "
        "United States, whose underlying incident is recent relative to its "
        "publication time (happening now, within the past 7 days, or scheduled "
        "for the next few days). An arrest, charge, court hearing, or sentencing "
        "for an incident that happened more than 7 days before publication is "
        "NOT a match — the incident was already counted when it happened. "
        "match=false also for opinion/analysis, historical retrospectives, "
        "anniversaries, planned-then-cancelled or resolved events, fiction, or "
        "unrelated topics. Several articles may describe the same incident: "
        "judge each one on its own anyway.\n\n"
        'Reply with a JSON object only: {"results": [...]}, one entry per '
        "article, each with:\n"
        '  "id": the article\'s number in brackets\n'
        '  "match": true or false\n'
        f'  "subtype": one of [{subtypes}], or null when match is false\n'
        + _FIELDS_SPEC.format(targets=", ".join(TARGET_TYPES))
        + "Base every field only on that article's title, domain, and URL; use "
        "null rather than guessing."
    )


class GeminiError(Exception):
    """A call that produced no usable verdict; `kind` is a short label for stats."""

    def __init__(self, kind: str, detail: str = ""):
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind = kind


def _call_gemini_once(prompt: str, schema: dict | None = None,
                      max_tokens: int | None = None) -> str:
    gen = {
        "temperature": 0.0,
        "maxOutputTokens": max_tokens or MAX_OUTPUT_TOKENS,
        "responseMimeType": "application/json",
    }
    if _use_schema:
        gen["responseSchema"] = schema or RESPONSE_SCHEMA
    body = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": gen}
    url = f"{ENDPOINT}?key={API_KEY}"
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            payload = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        body_text = e.read().decode("utf-8", errors="replace")[:300]
        raise GeminiError(f"http_{e.code}", body_text) from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise GeminiError("network", str(e)) from e
    except json.JSONDecodeError as e:
        raise GeminiError("bad_json", str(e)) from e

    candidates = payload.get("candidates") or []
    if not candidates:
        reason = (payload.get("promptFeedback") or {}).get("blockReason", "")
        raise GeminiError("no_candidates", reason)
    parts = (candidates[0].get("content") or {}).get("parts") or []
    text = "".join((p.get("text") or "") for p in parts).strip()
    if not text:
        raise GeminiError("empty_response", candidates[0].get("finishReason", ""))
    return text


def _retryable(err: GeminiError) -> bool:
    return err.kind in ("http_429", "network", "bad_json") or (
        err.kind.startswith("http_5"))


def _schema_rejected(err: GeminiError) -> bool:
    msg = str(err).lower()
    return err.kind == "http_400" and any(
        k in msg for k in ("schema", "response_mime_type", "responsemimetype",
                           "generation_config", "generationconfig"))


def _call_gemini(prompt: str, schema: dict | None = None,
                 max_tokens: int | None = None) -> str:
    """Raw model text; retries rate limits, 5xx and network errors.
    Raises GeminiError when no response could be obtained."""
    global _use_schema
    kw = {}
    if schema is not None:
        kw["schema"] = schema
    if max_tokens is not None:
        kw["max_tokens"] = max_tokens
    for attempt in range(MAX_ATTEMPTS):
        try:
            return _call_gemini_once(prompt, **kw)
        except GeminiError as e:
            if _use_schema and _schema_rejected(e):
                log.warning("Gemini rejected the response schema (%s); "
                            "continuing without it", e)
                _use_schema = False
                try:
                    return _call_gemini_once(prompt, **kw)
                except GeminiError as e2:
                    e = e2
                    if attempt + 1 >= MAX_ATTEMPTS or not _retryable(e):
                        raise
                    time.sleep(RETRY_BACKOFF_SEC * (attempt + 1))
                    continue
            if attempt + 1 >= MAX_ATTEMPTS or not _retryable(e):
                log.warning("Gemini call failed (%s), attempt %d/%d",
                            e, attempt + 1, MAX_ATTEMPTS)
                raise
            time.sleep(RETRY_BACKOFF_SEC * (attempt + 1))
    raise GeminiError("unreachable")


def _opt_bool(v):
    return v if isinstance(v, bool) else None


def _opt_count(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)) and v >= 0 and float(v).is_integer():
        return int(v)
    if isinstance(v, str) and v.strip().isdigit():
        return int(v.strip())
    return None


def _opt_date(v):
    if not isinstance(v, str):
        return None
    v = v.strip()[:10]
    try:
        return date.fromisoformat(v).isoformat()
    except ValueError:
        return None


def parse_verdict(category: str, text: str) -> dict:
    """Model text -> normalized verdict dict (keys: match + ANNOTATION_FIELDS
    minus llm_verified). Raises GeminiError('bad_output') if no usable
    `match` can be read. A bare YES/NO reply is accepted (match only)."""
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
    try:
        obj = json.loads(t)
    except json.JSONDecodeError:
        word = t.upper()
        if word.startswith(("YES", "NO")):
            obj = {"match": word.startswith("YES")}
        else:
            raise GeminiError("bad_output", t[:80])
    if not isinstance(obj, dict) or not isinstance(obj.get("match"), bool):
        raise GeminiError("bad_output", t[:80])
    return _normalize(category, obj)


def parse_batch(category: str, text: str, n: int) -> dict[int, dict]:
    """Batch reply -> {id (1..n): verdict}. Entries with a bad id or no usable
    `match` are skipped (those articles stay unverified); a reply that is not a
    results object raises GeminiError('bad_output')."""
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    try:
        obj = json.loads(t)
    except json.JSONDecodeError:
        raise GeminiError("bad_output", t[:80])
    results = obj.get("results") if isinstance(obj, dict) else obj
    if not isinstance(results, list):
        raise GeminiError("bad_output", t[:80])
    out: dict[int, dict] = {}
    for r in results:
        if not isinstance(r, dict) or not isinstance(r.get("match"), bool):
            continue
        i = r.get("id")
        if isinstance(i, str) and i.strip().isdigit():
            i = int(i.strip())
        if isinstance(i, bool) or not isinstance(i, int) or not 1 <= i <= n or i in out:
            continue
        out[i] = _normalize(category, r)
    return out


def _normalize(category: str, obj: dict) -> dict:
    match = obj["match"]
    subtype = obj.get("subtype")
    allowed = SUBTYPES.get(category, ["other"])
    if not match:
        subtype = None
    elif not isinstance(subtype, str) or subtype not in allowed:
        subtype = "other"
    target = obj.get("target_type")
    if target not in TARGET_TYPES:
        target = "unknown"
    fi = obj.get("financial_institution")
    return {
        "match": match,
        "subtype": subtype,
        "target_type": target,
        "financial_institution": bool(fi) if isinstance(fi, bool) else (
            category == "bank_incident"),
        "violent": _opt_bool(obj.get("violent")),
        "fatalities": _opt_count(obj.get("fatalities")),
        "injuries": _opt_count(obj.get("injuries")),
        "arrest": _opt_bool(obj.get("arrest")),
        "event_date": _opt_date(obj.get("event_date")),
        "event_locations": _opt_locations(obj.get("event_locations")),
    }


_US_STATES = frozenset(
    "AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO "
    "MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY "
    "PR GU VI AS MP".split())


def _opt_locations(v):
    """["City, ST" | "ST", ...] with valid state codes; None when the model gave
    no list (then no location filtering applies)."""
    if not isinstance(v, list):
        return None
    out = []
    for item in v[:5]:
        if not isinstance(item, str):
            continue
        parts = [p.strip() for p in item.split(",") if p.strip()]
        if not parts:
            continue
        st = parts[-1].upper()
        if st not in _US_STATES:
            continue
        city = ", ".join(parts[:-1])
        loc = f"{city}, {st}" if city else st
        if loc not in out:
            out.append(loc)
    return out


def _states_and_cities(locs: list[str]) -> tuple[set[str], dict[str, list[str]]]:
    states, cities = set(), {}
    for loc in locs:
        city, _, st = loc.rpartition(", ")
        st = st or loc
        states.add(st)
        if city:
            cities.setdefault(st, []).append(city.lower())
    return states, cities


def _key_state(key: str) -> str | None:
    from fetch_gdelt import STATE_KEY_PREFIX, STATE_POSTAL_TO_FIPS
    if key.startswith(STATE_KEY_PREFIX):
        return key[len(STATE_KEY_PREFIX):]
    if not hasattr(_key_state, "_fips"):
        _key_state._fips = {v: k for k, v in STATE_POSTAL_TO_FIPS.items()}
    return _key_state._fips.get(key[:2])


def place_keys(verdict: dict, arts_by_key: dict[str, dict]) -> dict[str, dict]:
    """The county (or ST:) keys an article belongs to, given where the model
    says the incident happened. GDELT tags every place an article mentions
    ("outages in the Northeast as California braces for floods" lands in
    California), so a key is kept only in a state the model names, and, when
    it names a city there, only counties whose GDELT place matches that city
    (if any does). A named state with no kept key gets a state-level key.
    An empty list (outside the US / no place) keeps nothing; no list keeps all."""
    locs = verdict.get("event_locations")
    if locs is None:
        return arts_by_key
    from fetch_gdelt import STATE_KEY_PREFIX
    states, cities = _states_and_cities(locs)
    keep: dict[str, dict] = {}
    for st in states:
        in_state = {k: a for k, a in arts_by_key.items() if _key_state(k) == st}
        named = cities.get(st) or []
        if named:
            hit = {k: a for k, a in in_state.items()
                   if any(c in (a.get("gdelt_place") or "").lower() for c in named)}
            if hit:
                in_state = hit
        if not in_state and arts_by_key:
            any_art = next(iter(arts_by_key.values()))
            in_state = {STATE_KEY_PREFIX + st: {k: v for k, v in any_art.items()
                                                if k != "gdelt_place"}}
        keep.update(in_state)
    return keep


def dedupe_articles(articles: list[dict]) -> tuple[list[dict], int]:
    """Collapse differently-worded reports of one story (same rule as the
    incident log: >= 3 shared title words and overlap >= 50%%, compatible
    subtype and event date) into the first, merging `sources`."""
    from event_log import MIN_SHARED_TOKENS, SIMILARITY_MIN, _tokens
    out: list[dict] = []
    toks: list[frozenset] = []
    merged = 0
    for a in articles:
        ta = _tokens(a.get("title", ""))
        hit = None
        for i, b in enumerate(out):
            tb = toks[i]
            if not ta or not tb:
                continue
            shared = len(ta & tb)
            if shared < MIN_SHARED_TOKENS or shared / min(len(ta), len(tb)) < SIMILARITY_MIN:
                continue
            sa, sb = a.get("subtype"), b.get("subtype")
            if sa and sb and sa != sb and "other" not in (sa, sb):
                continue
            da, db = a.get("event_date"), b.get("event_date")
            if da and db and da != db:
                try:
                    if abs((date.fromisoformat(da) - date.fromisoformat(db)).days) > 1:
                        continue
                except ValueError:
                    continue
            hit = b
            break
        if hit is None:
            out.append({**a, "sources": list(a.get("sources") or (
                [{"url": a["url"], "domain": a.get("domain", "")}] if a.get("url") else []))})
            toks.append(ta)
            continue
        merged += 1
        have = {s.get("url") for s in hit["sources"]}
        for s in (a.get("sources") or [{"url": a.get("url"), "domain": a.get("domain", "")}]):
            if s.get("url") and s["url"] not in have:
                hit["sources"].append(s)
                have.add(s["url"])
        if a.get("is_new"):
            hit["is_new"] = True
    return out, merged


def _published_date(article: dict):
    s = article.get("seendate") or ""
    try:
        return date(int(s[0:4]), int(s[4:6]), int(s[6:8]))
    except (ValueError, IndexError):
        return None


def is_stale(verdict: dict, article: dict) -> bool:
    """True when the model matched an article whose underlying incident
    (event_date) is more than STALE_EVENT_DAYS before publication."""
    if not verdict.get("match") or not verdict.get("event_date"):
        return False
    pub = _published_date(article)
    if pub is None:
        return False
    return (pub - date.fromisoformat(verdict["event_date"])).days > STALE_EVENT_DAYS


def unverified_annotation(category: str) -> dict:
    return {
        "llm_verified": False,
        "subtype": None,
        "target_type": "unknown",
        "financial_institution": category == "bank_incident",
        "violent": None,
        "fatalities": None,
        "injuries": None,
        "arrest": None,
        "event_date": None,
        "event_locations": None,
    }


def _article_key(category: str, art: dict) -> tuple[str, str]:
    """Dedup key: an article is the same classification everywhere it is tagged.
    Keyed by (category, url); falls back to title so url-less articles are still
    classified individually rather than collapsing together."""
    return (category, art.get("url") or art.get("title") or "")


def _priority(category: str) -> int:
    try:
        return CATEGORY_PRIORITY.index(category)
    except ValueError:
        return len(CATEGORY_PRIORITY)


def _unique_articles(gdelt_by_fips) -> dict[tuple[str, str], dict]:
    unique: dict[tuple[str, str], dict] = {}
    for buckets in gdelt_by_fips.values():
        for category, articles in buckets.items():
            for art in articles:
                unique.setdefault(_article_key(category, art), art | {"_category": category})
    return unique


def _work_units(keys: list[tuple[str, str]], batch_size: int) -> list[list[tuple[str, str]]]:
    """Ordered keys -> call units: single keys, or up to batch_size keys of
    one category."""
    if batch_size <= 1:
        return [[k] for k in keys]
    units: list[list[tuple[str, str]]] = []
    for k in keys:
        if units and units[-1][0][0] == k[0] and len(units[-1]) < batch_size:
            units[-1].append(k)
        else:
            units.append([k])
    return units


def calls_needed(gdelt_by_fips, batch_size: int | None = None) -> int:
    """Gemini calls filter_gdelt_results needs to classify every article."""
    unique = _unique_articles(gdelt_by_fips)
    order = sorted(unique, key=lambda k: (_priority(k[0]), k[1]))
    return len(_work_units(order, BATCH_SIZE if batch_size is None else batch_size))


def filter_gdelt_results(
    gdelt_by_fips: dict[str, dict[str, list[dict]]],
    counties_by_fips: dict[str, dict] | None = None,
    max_calls: int | None = None,
) -> tuple[dict[str, dict[str, list[dict]]], dict]:
    """Return (filtered, stats). Kept articles carry ANNOTATION_FIELDS.

    stats: unique_articles, calls_used, cap, cap_hit, errors, error_kinds,
    aborted_after_consecutive_errors, verified_articles, unverified_articles,
    rejected_articles, and by_category {category: {unique, verified_kept,
    rejected, unverified}}. `counties_by_fips` is unused (kept for the
    caller's signature).
    """
    cap = MAX_CALLS_PER_RUN if max_calls is None else max_calls
    # 1. Collect each unique (category, article) once — an article tagged to N
    #    counties would otherwise be classified N times with the same answer.
    unique = _unique_articles(gdelt_by_fips)
    order = sorted(unique, key=lambda k: (_priority(k[0]), k[1]))

    by_cat: dict[str, dict[str, int]] = {}
    for cat, _ in unique:
        by_cat.setdefault(cat, {"unique": 0, "verified_kept": 0, "rejected": 0,
                                "rejected_stale": 0, "unverified": 0})["unique"] += 1

    # 2. Classify each unique article once, up to the per-run cap (fail-open:
    #    an article with no verdict is kept, and counted as unverified).
    verdicts: dict[tuple[str, str], dict] = {}
    calls_used = 0
    cap_hit = False
    errors = 0
    consecutive_errors = 0
    aborted = False
    error_kinds: dict[str, int] = {}
    skipped_reason = None if API_KEY else "no_api_key"
    if skipped_reason:
        log.info("LLM filter: GEMINI_API_KEY not set, passing %d articles through "
                 "unverified", len(unique))
    else:
        log.info("LLM filter: %d unique articles to classify (model=%s, cap=%d)",
                 len(unique), MODEL, cap)
    def classify(unit):
        """One call -> ({key: verdict}, articles missing from a batch reply)."""
        category = unit[0][0]
        if len(unit) == 1 and BATCH_SIZE <= 1:
            key = unit[0]
            return {key: parse_verdict(category, _call_gemini(
                _build_prompt(category, unique[key])))}, 0
        text = _call_gemini(
            _build_batch_prompt(category, [unique[k] for k in unit]),
            schema=BATCH_RESPONSE_SCHEMA,
            max_tokens=MAX_OUTPUT_TOKENS + BATCH_TOKENS_PER_ITEM * len(unit))
        by_id = parse_batch(category, text, len(unit))
        got = {unit[i - 1]: v for i, v in by_id.items()}
        if not got:
            raise GeminiError("bad_output", "no usable results in batch reply")
        return got, len(unit) - len(got)

    def run_one(unit):
        try:
            return unit, classify(unit), None
        except GeminiError as e:
            return unit, None, e
        finally:
            if CONCURRENCY <= 1:
                time.sleep(DELAY_BETWEEN_CALLS)

    units = [] if skipped_reason else _work_units(order, BATCH_SIZE)
    if len(units) > cap:
        cap_hit = True
        units = units[:cap]
    # Waves of CONCURRENCY parallel calls (1 = sequential, the free-tier pace).
    wave = max(1, CONCURRENCY)
    pool = None
    if wave > 1:
        from concurrent.futures import ThreadPoolExecutor
        pool = ThreadPoolExecutor(max_workers=wave)
    try:
        for i in range(0, len(units), wave):
            if aborted:
                break
            batch_units = units[i:i + wave]
            calls_used += len(batch_units)
            results = (list(pool.map(run_one, batch_units)) if pool
                       else [run_one(u) for u in batch_units])
            for unit, res, err in results:
                if err is None:
                    got, missing = res
                    if missing:
                        error_kinds["batch_missing"] = error_kinds.get("batch_missing", 0) + missing
                    for key, v in got.items():
                        if is_stale(v, unique[key]):
                            v = {**v, "match": False, "stale": True}
                        verdicts[key] = v
                    consecutive_errors = 0
                    continue
                errors += 1
                consecutive_errors += 1
                error_kinds[err.kind] = error_kinds.get(err.kind, 0) + 1
                if consecutive_errors >= MAX_CONSECUTIVE_ERRORS and not aborted:
                    aborted = True
                    log.error("LLM filter: %d consecutive Gemini failures (last: %s); "
                              "passing the remaining articles through unverified",
                              consecutive_errors, err)
            if pool and DELAY_BETWEEN_CALLS:
                time.sleep(DELAY_BETWEEN_CALLS)
    finally:
        if pool:
            pool.shutdown(wait=True)

    logged: dict[tuple[str, bool], int] = {}
    for key in unique:
        v = verdicts.get(key)
        s = by_cat[key[0]]
        if v is None:
            s["unverified"] += 1
            continue
        s["verified_kept" if v["match"] else "rejected"] += 1
        if v.get("stale"):
            s["rejected_stale"] += 1
        # A few kept and rejected headlines per category, for tuning.
        n = logged.get((key[0], v["match"]), 0)
        if n < LOG_SAMPLES:
            logged[(key[0], v["match"])] = n + 1
            log.info("LLM %s %s: %s | %s", key[0],
                     "kept" if v["match"] else ("rejected (stale)" if v.get("stale") else "rejected"),
                     unique[key].get("title", ""),
                     {k: v[k] for k in ("subtype", "target_type", "financial_institution",
                                        "violent", "fatalities", "event_date")})

    # 3. Place each verified article where the incident happened (see
    #    place_keys), then rebuild the per-county structure with annotations.
    arts_by_akey: dict[tuple[str, str], dict[str, dict]] = {}
    for fips, buckets in gdelt_by_fips.items():
        for category, articles in buckets.items():
            for art in articles:
                arts_by_akey.setdefault(_article_key(category, art), {})[fips] = art
    placed: dict[str, dict[str, list[dict]]] = {}
    total_in = sum(len(v) for v in arts_by_akey.values())
    relocated = 0
    for akey, by_key in arts_by_akey.items():
        category = akey[0]
        v = verdicts.get(akey)
        if v is None:
            keep = {k: {**a, **unverified_annotation(category)} for k, a in by_key.items()}
        elif not v["match"]:
            continue
        else:
            ann = {k: v[k] for k in ANNOTATION_FIELDS if k != "llm_verified"}
            where = place_keys(v, by_key)
            relocated += len(set(by_key) ^ set(where))
            keep = {k: {**a, "llm_verified": True, **ann} for k, a in where.items()}
        for k, a in keep.items():
            placed.setdefault(k, {}).setdefault(category, []).append(a)
    filtered: dict[str, dict[str, list[dict]]] = {}
    total_kept = 0
    duplicates = 0
    for fips, buckets in placed.items():
        new_buckets: dict[str, list[dict]] = {}
        for category, articles in buckets.items():
            kept, n = dedupe_articles(articles)
            duplicates += n
            new_buckets[category] = kept
            total_kept += len(kept)
        if any(new_buckets.values()):
            filtered[fips] = new_buckets
    if relocated or duplicates:
        log.info("LLM filter: %d county placements changed by event location, "
                 "%d near-duplicate reports merged", relocated, duplicates)

    unverified = sum(s["unverified"] for s in by_cat.values())
    pass_rate = (100 * total_kept / total_in) if total_in else 0
    log.info(
        "LLM filter: %d unique classified (%d calls), %d county-items in -> %d kept (%.0f%%)",
        len(unique), calls_used, total_in, total_kept, pass_rate,
    )
    for cat in sorted(by_cat, key=_priority):
        log.info("LLM filter %s: %s", cat, by_cat[cat])
    if cap_hit:
        log.warning("LLM filter: hit the per-run cap of %d calls", cap)
    if unverified:
        log.warning("LLM filter: %d of %d unique articles passed through unverified "
                    "(errors: %s)", unverified, len(unique), error_kinds or "none")
    stats = {
        "unique_articles": len(unique),
        "calls_used": calls_used,
        "cap": cap,
        "cap_hit": cap_hit,
        "errors": errors,
        "error_kinds": error_kinds,
        "aborted_after_consecutive_errors": aborted,
        "unverified_articles": unverified,
        "verified_articles": len(unique) - unverified,
        "rejected_articles": sum(s["rejected"] for s in by_cat.values()),
        "rejected_stale": sum(s["rejected_stale"] for s in by_cat.values()),
        "by_category": by_cat,
        "model": MODEL,
        "batch_size": BATCH_SIZE,
        "concurrency": CONCURRENCY,
        "placements_changed": relocated,
        "duplicates_merged": duplicates,
    }
    if skipped_reason:
        stats["skipped_reason"] = skipped_reason
    if not _use_schema:
        stats["response_schema"] = "rejected_by_api"
    return filtered, stats
