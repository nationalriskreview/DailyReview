# Daily Review

Daily national risk feed covering all ~3,143 US counties. Static JSON, updated once per day via GitHub Actions.

NYC's five boroughs are also exposed as first-class units alongside their county roll-ups.

## Endpoints

Base URL: `https://nationalriskreview.github.io/DailyReview/data/`
CDN alternative: `https://cdn.jsdelivr.net/gh/nationalriskreview/DailyReview@main/data/`

| Endpoint | Description |
|---|---|
| `today-summary.json` | All counties — compact per-county record (`fips`, `name`, `state`, `alerts`, `alert_count`, `conditions`). Filter on `alert_count` for alerted counties. |
| `today.json` | Full national snapshot — all 3,143 counties, same as `today-summary.json` **plus** each county's `centroid` (lat/lon), so it doubles as a single-file map source. |
| `national.json` | US disease/outbreak signals (CDC outbreaks + NNDSS elevation), transit advisories, and major service-provider outages. |
| `counties/{fips}.json` | Single county detail (5-digit FIPS, e.g. `06037` for Los Angeles County, CA). |
| `states/{abbr}.json` | State-level roll-up (e.g. `CA`, `NY`, `TX`). |
| `nyc/index.json` | All five NYC boroughs in one file. |
| `nyc/{borough}.json` | Single borough: `manhattan`, `brooklyn`, `queens`, `bronx`, `staten-island`. |
| `archive/{YYYY-MM-DD}.json` | Historical daily snapshot (alerted counties only), named by the run's Pacific date. Kept indefinitely (nothing prunes them). |
| `events/{YYYY-MM}.jsonl` | Permanent incident log for every GDELT category, one incident per line, from the start of the incident log (schema 2.0) onward. See [Incident log](#incident-log-dataevents). |
| `events/coverage.json` | Which time windows each collection covered, per category, with statuses. |
| `events/history/…` | The same, reconstructed for the time before the incident log began (GDELT backfill and an import of the old archive). |
| `monthly/{YYYY-MM}/county.csv` · `state.csv` · `district.csv` · `national.csv` | Monthly rollup per county / state / federal judicial district / nation: incident counts (coverage-adjusted) and economic-stress measures, with month-on-month, year-on-year and baseline trend columns. See [Monthly rollup](#monthly-rollup-datamonthly). |
| `monthly/{YYYY-MM}/outlook.csv` | Outlook rating per geography and category (Elevated / Stable / Lowered / Insufficient data) with the numbers behind it. |
| `monthly/{YYYY-MM}/incidents.csv` · `manifest.json` | The month's incidents (one row each); sources, data-through dates, coverage and thresholds. |
| `monthly/{YYYY-MM}/rollup_{YYYY-MM}.xlsx` | All of the month's files in one workbook: About (source status, thresholds), Outlook (colour-coded ratings), National, State, District, County, Incidents, and an empty Internal metrics template. |
| `monthly/index.json` | Months available. |
| `fbi/…` | FBI agency sync: selected agencies (`agencies.json`), per-agency monthly offenses (`agencies/{ST}/{ORI}.csv`), bank robberies (`bank_robbery.csv`, `bank_robbery_agency.csv`), progress (`sync_state.json`). See [FBI agency sync](#monthly-rollup-datamonthly). |

## Categories

Each county object exposes alerts in these buckets:

- **`weather`** — NWS Warnings, Hurricane/Tropical/Winter Storm Watches, and 24h gridpoint forecast exceeding 1" rain, 6" snow, >105°F heat, or <0°F cold. Alerts of the same event type are consolidated into one entry per county (a hazard is often issued as many near-identical alerts across a county's NWS zones and neighboring offices): the merged entry keeps the highest severity/urgency, widens the window to `[earliest effective, latest expires]`, and reports `count` of merged source alerts.
- **`protest`** — Protests / demonstrations that are upcoming, ongoing, or occurred within the past 24h (GDELT GKG, protest-event title filter + LLM confirmation). Includes `is_new` flag.

**GDELT category notes:** all GDELT-sourced categories (`protest`, `utility_outage`, `transit_disruption`, `service_provider_outage`, `hazmat_incident`, `road_closure`, `bank_incident`, `workplace_violence`, `executive_threat`, `online_threat`) come from one BigQuery scan of GDELT GKG per run, restricted to US locations (query + US-county extraction) and to US news sources (foreign country-code-TLD outlets are dropped). The live feed reports articles first seen in the 24 hours before the run (GKG `DATE`). Same-event duplicates (the same story syndicated across outlets) are collapsed into a single entry with a merged `sources` array (`[{url, domain}, ...]`); `url`/`domain` remain the primary source. Every GDELT item also carries the LLM's judgement (see [LLM fields](#llm-fields-on-gdelt-items)).
- **`utility_outage`** — Significant disruptions to power or water (GDELT GKG, keyword filter + LLM confirmation). Includes `is_new` flag.
- **`transit_disruption`** — Major transit disruptions reported in past-24h news (GDELT GKG, strict disruption-verb + transit-noun title filter, conditional/resolution language rejected, LLM precision pass). Covers strikes, derailments, system shutdowns, mass cancellations, evacuations. Complements `transit` by surfacing events before they are encoded in structured agency feeds.
- **`service_provider_outage`** — Operational outages/disruptions at major cloud, telecom, and SaaS providers (Microsoft/Azure, Google Cloud, AWS, Oracle, Cloudflare, Salesforce, Verizon, AT&T, T-Mobile, Comcast, …) reported in past-24h news (GDELT GKG: provider-organization prefilter + provider-name + outage-word title filter + LLM confirmation). Product launches, earnings, and security-patch stories are rejected. Includes `is_new` flag.
- **`hazmat_incident`** — Hazardous-materials / industrial accidents (chemical spill or leak, plant/refinery explosion, toxic or gas release, pipeline rupture) causing evacuations, shelter-in-place, or closures (GDELT GKG: `MANMADE_DISASTER` theme + hazmat title filter + LLM confirmation). Includes `is_new` flag.
- **`road_closure`** — Major roadway closures — an interstate, highway, freeway, or key bridge/tunnel closed or blocked across all lanes / both directions due to an incident, crash, flooding, or damage (GDELT GKG: transport/infrastructure themes + highway-noun + closure-verb title filter; routine lane/ramp closures and planned construction rejected; LLM confirmation). Includes `is_new` flag.

Threat categories (GDELT GKG, title filter + LLM confirmation; no GKG theme prefilter). Their title filters reject court and aftermath coverage of older incidents (sentenced, trial, verdict, anniversary, …): they count incidents, not proceedings.

- **`bank_incident`** — Robberies, attempted robberies and violent or threatening incidents at or against banks, credit unions, ATMs and armored cash vehicles: robbery, takeover robbery, ATM theft/attack, assault, shooting, hostage situation, bomb threat, suspicious device. Title needs a financial-institution noun and an incident word; food/blood banks, the West Bank, central banks, fraud, scams and cyber incidents are rejected.
- **`workplace_violence`** — Violence or credible threats of violence at a workplace (by a current/former employee, customer, or an employee's domestic partner), and active-shooter / mass-shooting events at any venue. Title needs an active-shooter phrase, or a violence word plus a workplace word; police shootings are rejected.
- **`executive_threat`** — Threats, attacks, plots, stalking/harassment, swatting or doxxing directed at corporate executives, founders, board members and similar business leaders, including arrests or charges for them. Title needs an executive noun and a threat/attack word; earnings/pay/deal coverage and cyber incidents are rejected.
- **`online_threat`** — Threats of physical violence made online or by electronic message, swatting and doxxing, and online calls to violence, including arrests or charges for them. Physical-world threats only: cyber attacks, hacking and phishing are out of scope and rejected.

When one article is confirmed in several threat categories it is kept only in the first of `executive_threat`, `online_threat`, `bank_incident`, `workplace_violence` (an online threat against an executive is an `executive_threat`; a shooting at a bank is a `bank_incident`). `financial_institution` still flags, for example, an online threat against a bank.

### LLM fields on GDELT items

Each GDELT item is classified once by Gemini from its title, domain, URL and publication time, and carries:

| Field | Meaning |
|---|---|
| `llm_verified` | `true`: the model confirmed it. `false`: no verdict (Gemini error, call cap, or no key) — passed through unfiltered, may be a false positive. |
| `subtype` | Incident type within the category, e.g. `robbery`, `takeover_robbery`, `atm_attack`, `bomb_threat` (bank_incident); `active_shooter`, `mass_shooting`, `stabbing` (workplace_violence); `threat`, `physical_attack`, `swatting`, `doxxing` (executive_threat); `threat_post`, `swatting`, `incitement` (online_threat); `riot`, `strike_picket`, `vigil` (protest). `other` when none fits. Lists: `SUBTYPES` in `scripts/llm_filter.py`. |
| `target_type` | `financial_institution`, `corporate_office`, `retail`, `healthcare`, `school`, `government`, `industrial`, `transportation`, `residential`, `public_space`, `religious`, `individual`, `other`, `unknown`. |
| `financial_institution` | A bank, credit union, ATM, armored cash vehicle or other financial institution (or its staff) is the location or target. |
| `violent` | Anyone physically attacked or weapons used (`null` if the title doesn't say). |
| `fatalities`, `injuries` | Counts stated in the title, else `null`. |
| `arrest` | An arrest or charge is reported, else `null`. |
| `event_date` | Event date (`YYYY-MM-DD`) when determinable, else `null`. |

The model is told to use `null` rather than guess; all fields come from the headline only, so treat counts as indicative.

**Old incidents are not new incidents.** Coverage of an arrest, charge, court hearing or sentencing for an incident more than 7 days older than the article is rejected (the incident was counted when it happened). This is enforced three ways: title filters reject trial/sentencing wording for the threat categories; the prompt defines `event_date` as the date of the underlying incident and says to answer no when it is over 7 days old; and any match whose `event_date` is more than 14 days before publication is rejected as stale (`rejected_stale` in `llm_filter_gemini`).
- **`wildfires`** — Active wildfires within 50 miles, sourced from **NIFC WFIGS** (the authoritative national wildland-fire feed). Surfaces incidents of type Wildfire or Complex that are ≥100 acres (`WILDFIRE_MIN_ACRES`) and not yet fully contained; prescribed/controlled burns are excluded. Categorized by `threat_level` (`Immediate` <15mi, `Vicinity` <50mi). Each entry includes `acreage`, `containment_pct`, `cause`, `incident_type` (`Wildfire`/`Complex`), `date` (discovery), the origin `state`, and a `source_url` (IRWIN incident record). Note: evacuation orders (mandatory/voluntary) are **not** included — there is no clean national machine-readable evacuation feed; NIFC carries containment/size but not evac status.
- **`transit`** — Severe mass-transit outages from structured agency feeds: GTFS-Realtime alerts with `effect=NO_SERVICE` (active now, route-level scope, non-planned). Covers ~12 major US transit agency feeds (configured in `reference/transit_agencies.json`) — MTA NYC Subway, LIRR, and Metro-North; MBTA; NJ Transit Rail (public Rail Advisories RSS); PATH; WMATA; BART; Caltrain (via 511 SF Bay); CTA; Metra. MTA feeds tag every alert as `UNKNOWN_EFFECT`, so a text-based severity heuristic is used in their place (matches strike/system-wide/full-suspension language, rejects planned work and conditional notices). NJ Transit's RSS is filtered to strike/derailment/system-wide severity only; elevator/escalator/track-work entries are dropped. `system_outage: true` flags agency-wide shutdowns.
- **`amtrak`** — Active Amtrak service-stoppage and full-station-closure advisories scraped from `amtrak.com/service-alerts-and-notices`, filtered to severity-only and fanned out per-county via Amtrak's static GTFS (passenger advisories → route stops → nearest county centroid; station advisories → station code → county). Surfaces only items where (a) the title indicates a service stoppage (strike/derailment/suspension/cancellation/shutdown) or full station closure, (b) the effective date range includes today, and (c) the route or station code can be matched in the GTFS map. Routine schedule adjustments, boarding changes, modified schedules, accessibility/equipment outages, baggage policy changes, and construction/renovation entries are dropped. Each entry has a `kind` field of `service_stoppage` or `station_closure`. The same severity-filtered list is exposed at `national.amtrak_advisories`. **Currently disabled:** amtrak.com blocks automated access to this page (HTTP 403, Akamai bot protection), and Amtrak publishes no official alerts feed, so the collector is switched off and `data_sources.amtrak` reports `disabled` with the reason. Set `AMTRAK_ENABLED=true` in the workflow to collect again once a sanctioned source exists.
- **`aviation`** — FAA airport closures and ground stops at major commercial hubs from `nasstatus.faa.gov/api/airport-status-information`. Allowlisted to FAA Large Hubs (~30 airports configured in `reference/airports.json`). Closure NOTAMs that only restrict general-aviation or non-scheduled traffic (`CLSD TO NON SKED`, `CLSD TO ... GA ACFT`, `CLSD TO TRANSIENT`) are dropped — only airport-wide closures affecting commercial service are surfaced. Ground Delay Programs and routine arrival/departure delays are skipped entirely. Each advisory fans out to the airport's metro service-area counties, not just the physical county — so a JFK closure tags Manhattan even though the airport is in Queens. Each entry has a `kind` field of `airport_closure` or `ground_stop`. Same list is exposed at `national.faa_advisories`.
- **`fema`** — Active FEMA disaster declarations (DR / EM / FM) in the last 30 days. Includes `is_new_today` flag for declarations issued in the past 24 hours.
- **`disease`** — Measles virus detected in wastewater, sourced from the CDC National Wastewater Surveillance System. The 14-day window ends at the newest sample in CDC's dataset rather than today, because CDC publishes with a lag of days (a window counted from today drained to zero between refreshes); `data_sources.disease_wastewater` reports `data_through`, `window_start` and `lag_days`, and is `partial` when the data is more than 14 days old. One entry per county: `sampling_date` is the most recent positive sample, `count` the number of positive samples in the window, and `urls` links every sample record (newest first). A sewershed serving several counties counts toward each of them.

## Source links

Every alert item, in every category and in the `national.json` lists, carries a `url` linking to its source. Where the upstream feed publishes a link for the specific event, `url` points there; where it doesn't, `url` falls back to the most specific public page available. Legacy link fields (`source_url`, and `source` where it held a link) are kept unchanged for compatibility.

| Category | `url` points to |
|---|---|
| `weather` (NWS alert) | The specific NWS alert (`api.weather.gov/alerts/urn:oid:…`, CAP detail as JSON). Consolidated entries also list every merged source alert in `urls`. |
| `weather` (forecast threshold) | The NWS forecast page (`forecast.weather.gov/MapClick.php`) for the grid point where the threshold was forecast. |
| GDELT categories | The news article (all syndicated copies in `sources`). |
| `wildfires` | The incident's IRWIN record (same as `source_url`). |
| `fema` | The disaster's FEMA page (same as `source`). |
| `transit` | The alert's own link when the agency publishes one (NJ Transit, CTA, any GTFS-RT alert with a `url`); otherwise the agency's public alerts page (`alerts_page_url` in `reference/transit_agencies.json`). `source` now holds the same human-readable link — previously it could be empty, the agency's API endpoint, or (CTA) a wrapped object. |
| `amtrak` | The specific Amtrak advisory; the service-alerts page if it has no link. |
| `aviation` / `faa_advisories` | The FAA NAS Status page — the FAA feed has no per-event link. |
| `disease` | The most recent positive CDC NWSS sample record (data.cdc.gov); `urls` lists every positive sample in the window. |
| `cdc_outbreaks` | The CDC outbreak item. |
| `notifiable_disease_alerts` | A CDC open-data query returning exactly the NNDSS rows the alert's numbers were computed from. |
| `service_outages` | The provider's incident page, or its status page when there is no incident page. Coded providers have no `url` by design. |

A run that ships any item without a `url` logs a `Source links:` warning naming the category.

## Conditions (every county)

Separate from `alerts`, each county carries an always-on `conditions` object with ambient readings — present whether or not the county has any active alert. Exposed for **all** ~3,143 counties in `today.json`, `today-summary.json`, `states/{abbr}.json`, `counties/{fips}.json`, and the NYC borough files. (Historical `archive/{date}.json` snapshots stay lean — alerted counties only — to bound repo growth.)

- **`conditions.forecast`** — NWS gridpoint next-24h summary for every county (`null` where NWS has no grid coverage, or where its API still failed after retries — `data_sources.weather_nws_forecast` reports coverage and `retries_used`). Fields: `precip_in_24h`, `precip_probability_pct`, `snow_in_24h`, `ice_in_24h`, `high_temp_f` / `low_temp_f` (actual air temp), `high_apparent_temp_f` / `low_apparent_temp_f`, `max_wind_mph`, `max_wind_gust_mph`, `thunder_probability_pct`, `lightning_activity_level`, and `weather` (list of human-readable condition phrases, e.g. `["thunderstorms", "heavy rain showers"]`). Accumulations (precip/snow/ice) are 24h sums; temps/wind/probabilities are 24h peaks. Individual fields are `null` when NWS doesn't publish that variable for the gridpoint. The precip/snow/apparent-temp values still drive `alerts.weather` threshold entries (>1" rain, >6" snow, >105°F, <0°F).
- **`conditions.air_quality`** — Current US EPA AQI and pollutant concentrations from the Open-Meteo Air Quality API (keyless): `us_aqi`, `category`, next-24h peak (`aqi_24h_max` / `aqi_24h_max_category`), plus `pm2_5`, `pm10`, `ozone`, `nitrogen_dioxide` (µg/m³) and `observed_at`.

**Note on Geographic Precision:** For massive counties (>4,000 sq miles), weather forecasts and wildfire distances are evaluated against a 5-point bounding grid rather than a single centroid to ensure large jurisdictions do not miss border events.

National alerts in `national.json`:

- **CDC HAN** — Health Alert Network notices at Alert/Advisory level. **Disabled:** CDC retired the HAN landing page; `data_sources.disease_cdc_han` reports `disabled` until `CDC_HAN_URL` is set to a new target.
- **CDC US-based outbreaks** (`cdc_outbreaks`) — Named US outbreaks from CDC's "US-Based Outbreaks" RSS feed, filtered to the person-to-person communicable diseases that disrupt a workplace (measles, TB, meningococcal, Legionellosis). Foodborne/enteric outbreaks (Listeria, Salmonella, E. coli, etc.) are dropped, as are items published more than 90 days ago (`CDC_OUTBREAK_MAX_AGE_DAYS`; the feed carries evergreen pages such as "Measles Outbreaks 2025"). A failed or unparseable feed reports `failed`, not an empty `ok`. This is the authoritative "CDC has named a US outbreak" layer.
- **Notifiable-disease elevation** (`notifiable_disease_alerts`) — State-level early-warning signal derived from CDC NNDSS weekly surveillance. A state+disease pair (measles, TB, meningococcal, Legionellosis) is surfaced **only when it breaks its own baseline** — either the current week exceeds the state's previous-52-week maximum (`spike`), or year-to-date cases run ≥2× last year over a floor (`elevated_vs_last_year`). Routine case counts are not surfaced; an empty list means nothing is heating up. Each entry carries `this_week`, `prev_52wk_max`, `ytd`, and `ytd_last_year`. Replaces the earlier WHO / CDC Travel Health Notices sections, which were global/foreign and not US-workplace-relevant.
- **`amtrak_advisories`** — Active Amtrak service-stoppage and station-closure advisories from amtrak.com/service-alerts-and-notices. Severity-filtered; routine schedule changes and equipment-level station issues are excluded. Currently disabled (empty list); see `amtrak` above.
- **`faa_advisories`** — FAA Large-Hub airport closures and ground stops, severity-filtered to exclude GA-only NOTAMs. From nasstatus.faa.gov/api/airport-status-information.
- **`service_outages`** — Active operational incidents at major cloud/SaaS providers, polled directly from their **official status pages** (not news) — AWS, Azure, Google Cloud, Cloudflare, GitHub, Datadog (via its `history.atom` feed; its JSON status API returns 403), Zoom, OpenAI, Anthropic, Oracle Cloud (OCI), Slack, Dropbox, Atlassian, DocuSign, Cisco Meraki, Palo Alto Networks, Rapid7, ServiceNow, Switch, and Broadcom. Each incident reports an `impact` (`minor`/`major`/`critical`/`maintenance`); only unresolved/ongoing incidents are surfaced. Providers configured in `reference/service_providers.json`, with per-provider status in `data_sources.service_status.providers`. This is the reliable, direct complement to the GDELT `service_provider_outage` news signal.
  - **Coded providers:** an optional private allowlist (configured out-of-repo via the `PRIVATE_PROVIDERS_JSON` secret) is polled the same way but pseudonymized — each surfaces only as `{"provider": "<4-char code>", "impact": ..., "active_incidents": N, "coded": true}`, with the real name, service names, titles, and URLs stripped. The code→identity mapping never enters the repo, the feed, or the logs.

## Run health (`data_sources`)

Each top-level output (`today.json`, `today-summary.json`, `national.json`) includes a `data_sources` object reporting per-collector status for the current run, plus a `run_health` rollup for an at-a-glance verdict. Use them to see which fetches worked and which silently returned empty — the green GitHub Actions checkmark only means the script didn't crash, not that every source succeeded.

`run_health` summarizes the whole run: `overall` is `ok` (every collector succeeded), `degraded` (some failed, returned partial data, or were skipped while others succeeded), or `failed` (nothing succeeded). It also carries `counts` and the names of the `failed`, `partial`, `skipped` and `disabled` collectors, so a downstream monitor can alert on `overall != "ok"`.

**`disabled` does not affect `overall`.** A collector is `disabled` when it is deliberately switched off because its upstream has no usable source (currently `amtrak` and `disease_cdc_han`). It is listed so the gap stays visible, but a known, permanent gap would otherwise keep every run `degraded` and hide new failures.

**A skip counts as degraded.** An unset API key silently drops a source, and a run missing a source is not a healthy run — so a skip breaks `overall == "ok"` exactly as a failure does. Skips keep their own bucket rather than being folded into `partial`, so a monitor can still tell "not configured" from "tried and broke".

```json
"run_health": {
  "overall": "degraded",
  "counts": {"ok": 12, "partial": 1, "failed": 0, "skipped": 1, "disabled": 2},
  "failed": [], "partial": ["air_quality_open_meteo"], "skipped": ["gdelt"],
  "disabled": ["amtrak", "disease_cdc_han"]
}
```

Per source: `status` is one of `ok`, `failed`, `skipped`, `partial`, `disabled`. `ok` means the fetch and parse succeeded (zero items is still `ok`). `failed` includes a truncated `error` string. `partial` is used for air quality and the NWS forecast (coverage below 95%; a forecast run with no coverage at all is `failed`) transit (some agencies succeeded while others failed *or* were skipped for a missing key), Amtrak when enabled (one advisory section missing from the page, or the GTFS county mapping unavailable; the reason is in `error`), wastewater (CDC data more than 14 days old), and the Gemini filter (some articles passed through unverified because of the per-run call cap or Gemini errors; `failed` when none could be verified).

`llm_filter_gemini` reports `errors`, `error_kinds` (e.g. `{"http_429": 10}`), `verified_articles` and `unverified_articles`. The filter fails open: an article Gemini could not judge is kept, so unverified articles may include false positives. Rate limits, 5xx and network errors are retried; after 10 consecutive failures the rest of the run's articles are not attempted. `weather_nws_forecast` reports `first_pass_errors` (why requests failed, by kind) and `second_pass_counties` / `second_pass_recovered` (counties retried at lower concurrency after the first pass).

Transit additionally exposes a per-agency `agencies` array — each with `id`, `name`, `status`, and `items`. Per-agency status values:

- `ok` — fetched and parsed
- `skipped_no_auth` — agency requires an API key env var that wasn't set. This degrades the transit collector to `partial` (or `skipped`, if every agency is unconfigured): a missing or expired key leaves the feed blind to that agency, which should never pass as healthy.
- `fetch_failed` — HTTP fetch returned an error or timed out
- `config_error` — agency config is malformed (`auth.env` missing)
- `error` — unhandled exception during parse (also has truncated `error` text)

Examples:

```json
"transit": {
  "status": "partial",
  "agencies_total": 11,
  "agencies_ok": 10,
  "agencies_skipped": 1,
  "items_total": 1,
  "counties_with_alerts": 6,
  "agencies": [
    {"id": "mta-lirr", "name": "MTA Long Island Rail Road", "status": "ok", "items": 1},
    {"id": "caltrain", "name": "Caltrain", "status": "skipped_no_auth", "items": 0},
    ...
  ]
}
```

```json
"gdelt": {
  "status": "ok",
  "counties_with_matches": 12,
  "items_pre_llm": {"protest": 6, "utility_outage": 4, "...": 0, "bank_incident": 2},
  "window_start": "2026-12-18T08:17:00+00:00",
  "window_end": "2026-12-19T08:17:00+00:00",
  "rows": 4210,
  "row_limit_hit": false,
  "bytes_processed": 61234567890,
  "titles_passed": {"protest": 310, "bank_incident": 14, "...": 0},
  "counties_by_category": {"protest": 40, "bank_incident": 9, "...": 0},
  "gap_before_window": null
}
```

`gdelt` is `partial` if the safety row limit was hit. `llm_filter_gemini` reports `calls_used`, `cap`, `cap_hit`, `errors`, `error_kinds`, `verified_articles`, `unverified_articles`, `rejected_articles`, `by_category` (`unique`, `verified_kept`, `rejected`, `unverified` per category), `precedence_removed` and `model`. `event_log` reports `incidents_in`, `new`, `new_by_category`, `merged_url`, `merged_similar` and `months_written`.

## Incident log (`data/events/`)

The daily snapshots are not a reliable basis for counting over time: consecutive runs overlap or leave gaps, and one article is repeated in every county it names. The incident log is built for monthly and trend reporting:

- **`events/{YYYY-MM}.jsonl`** — one JSON object per incident, filed by the Pacific date the article was first seen. Fields: `event_id`, `category`, the LLM fields above, `title`, `url`, `domain`, `sources`, `counties` (FIPS), `states`, `geo_precision` (`county`, or `state` when GDELT placed the article in a state but no county — such incidents count toward state and national totals only), `seen_at` (UTC), `date` (Pacific), `first_collected` / `last_collected`, `source` (`daily`, `backfill`, `archive_import`), `articles` (reports merged into it) and `merged_by`.
- **County codes.** GDELT still geocodes with retired county codes — notably Connecticut's eight pre-2022 counties, replaced by planning regions (09110–09190) in `reference/counties.json`, BLS and Census data. `reference/legacy_fips.json` maps each retired code to one current county-equivalent (for Connecticut, the planning region holding most of the old county's towns, per the Census Bureau crosswalk); the overlaps are listed there. Before this mapping, Connecticut GDELT items matched no county and were missing from the county outputs.
- **De-duplication.** A report merges into an existing incident when it shares a source URL in the same category, or — conservatively — when it is in the same category, names an overlapping county, was first seen within 48 hours, has a compatible subtype and event date, and its title shares at least 3 significant words and half of the shorter title's significant words. Differently-worded reports of one incident can therefore stay separate; distinct incidents are not merged.
- **Windows without gaps.** Each run's GDELT window starts where the previous successful window ended (and always covers the last 24 hours), up to 72 hours back. Hours lost beyond that are reported as `gap_before` in `coverage.json` and `gdelt.gap_before_window` in `data_sources`.
- **`events/coverage.json`** — one entry per collection: `mode`, `window_start` / `window_end` (UTC, end exclusive), `categories`, `gdelt_status`, `llm_status`, rows and bytes scanned, new and merged incidents per category, and `gap_before`. To compute rates, count only incidents in windows whose `gdelt_status` is `ok`/`partial` and whose `categories` include the category; `llm_status: partial` means some incidents in that window are `llm_verified: false`.
- **`events/history/`** — the same format for the time before the incident log began (it ends exactly where the daily log's first window starts, so nothing is counted twice):
  - `source: backfill` — the threat categories reconstructed from GDELT history (see below), LLM-verified like the daily run.
  - `source: archive_import` — the six original categories imported from `archive/` (from 2026-05-14). Those runs didn't store LLM verdicts, so `llm_verified` is `null` and the LLM fields are empty; each snapshot's window is approximated as the 24 hours before it was generated (`approximate: true`).

### Backfill (`.github/workflows/backfill-events.yml`)

Manual workflow running `scripts/backfill_events.py`:

| Mode | What it does | Cost |
|---|---|---|
| `estimate` | BigQuery dry run for each day in the range: GB that would be scanned. | Free |
| `probe` | Runs the query and title filters per day and reports counts and sample titles; no LLM, nothing written. | Bills the scanned bytes |
| `run` | Query + Gemini classification + merge into `events/history/`, one UTC day at a time. Resumable: covered days are skipped. Stops cleanly before a day that would exceed `max_llm_calls`, a day that would scan more than `max_gb`, after 300 minutes, or if Gemini keeps failing; the run summary gives `resume_from`. | BigQuery bytes + Gemini calls |
| `import-archive` | Imports `archive/` snapshots into `events/history/` (idempotent). | Free |

Backfill and the daily run share the Gemini key's daily quota; keep `max_llm_calls` below the quota minus the daily run's usage (`llm_filter_gemini.calls_used`). The range end is clamped to the start of the daily incident log.

**Scheduled continuation.** The workflow also runs daily at 11:07 Pacific (after the daily collection, whose Gemini quota resets at midnight Pacific) in `run` mode for the four threat categories from `SCHEDULE_START` (2025-12-01) to today, using up to `SCHEDULE_MAX_LLM_CALLS` (700) Gemini calls. Covered chunks are skipped, so it picks up where the previous day stopped; once history is complete it finds nothing to do. Both values are set at the top of the workflow.

**Chunk size.** Each chunk also reads the GDELT partition of the day after it (rows are loaded just after their timestamp), so one-day chunks scan about twice the bytes of the days they cover. The default is 7-day chunks (`chunk_days`): the 12-month estimate drops from about 465 GB to about 270 GB. A chunk that needs more Gemini calls than a whole run's budget is retried one day at a time, so a busy week can't stall the schedule.

## Monthly rollup (`data/monthly/`)

`.github/workflows/monthly-rollup.yml` runs `scripts/monthly_rollup.py` on the 6th of each month for the two latest complete months (so every month is rolled up twice — the second pass picks up late economic data), and on demand for any months. It writes only `data/monthly/`. Months are Pacific calendar months; a re-run overwrites the month.

Everything is at county, federal-district, state and national level — no site or company data. To report on specific locations, filter `county.csv` to their county FIPS (`reference/counties.json`) and `district.csv` to their federal judicial districts (`reference/county_districts.json`).

**Report sections.** Every row and outlook carries `report_section`, mapping it to one of the six monthly-report sections:

| `report_section` | Categories / measures | Sources |
|---|---|---|
| Bank robberies & violent incidents | `bank_incident`; `police_reported_crime` (`police_*` from city portals; `fbi_robbery`, `fbi_aggravated_assault`, `fbi_homicide`, `fbi_violent_crime`, `fbi_reporting_coverage_pct`, `fbi_bank_robbery`, `fbi_bank_robbery_city_pd` from the FBI) | GDELT news + Gemini; city police open data; FBI Crime Data Explorer |
| Workplace violence & active shooters | `workplace_violence`; annual `fbi_active_shooter_incidents`, `cfoi_workplace_homicides` | GDELT news + Gemini; FBI; BLS CFOI |
| Threats against executives | `executive_threat`; `doj_executive_threat_releases` | GDELT news + Gemini; DOJ press releases |
| Civil unrest & protests | `protest` (`incidents*` from GDELT; `ccc_*` from the Crowd Counting Consortium) | GDELT news + Gemini; Crowd Counting Consortium |
| Online threats & hostile activity | `online_threat`; `threat_prosecutions` (other `doj_*`); `terrorism_advisory` | GDELT news + Gemini; DOJ press releases; DHS NTAS |
| Economic & financial stress | `economic_stress` | FRED, BLS, U.S. Courts, FDIC |

The other GDELT categories (utility, transit, service-provider, hazmat, road) are reported as `Operational disruptions (context)`.

**Files per month**

- `county.csv`, `state.csv`, `district.csv`, `national.csv` — long format, one row per geography × category × measure: `month, geo_level, geo_id, geo_name, state, report_section, category, measure, value, latest_value, latest_period, unit, period, coverage_ratio, prev_value, mom_change, yoy_value, yoy_change, rolling_12m_mean, baseline_mean, baseline_sd, baseline_months, z_score, flag, source`.
  - Incident rows are written only when the measure is non-zero this month or in the baseline; a missing county row means zero for that category (check `coverage_ratio` in the manifest).
  - `value` is this month's value (blank if not yet published); `latest_value` / `latest_period` give the most recent published value up to this month (e.g. last quarter for quarterly series).
- `outlook.csv` — one row per geography × category × `basis` (the measure rated: `incidents_adjusted`, `ccc_events`, `police_*`, `doj_threat_releases`, `unemployment_rate`): `rating`, `reason`, `recent_3m_mean`, `baseline_mean`, `baseline_sd`, `baseline_months`, `z_score`, `annual_rate`, `likelihood_hint`, `likelihood_label`, `period`.
- `incidents.csv` — the month's incidents, one row each (category, subtype, target, LLM fields, counties, states, title, url, number of sources).
- `rollup_{YYYY-MM}.xlsx` — the same data as one Excel workbook for review (`scripts/monthly_workbook.py`, built by the rollup; rebuild a month with `python scripts/monthly_workbook.py 2026-11`). Public data only; the Internal metrics sheet is an empty template.
- `manifest.json` — each source's status and data-through dates, incident-log coverage per category, verification counts, unknown county codes, thresholds and row counts.

**Incident measures** (per category): `incidents` (confirmed: `llm_verified` true, or null for the archive import, whose verdicts weren't kept), `incidents_adjusted` (`incidents / coverage_ratio`; blank below 50% coverage), `incidents_unverified` (excluded from `incidents`), `incidents_financial_institution`, `incidents_violent`, `fatalities`, `injuries`, and `incidents:<subtype>`. A multi-county incident counts once in each county it names, once per state, and once nationally. `coverage_ratio` is the fraction of the month's hours covered by successful collections of that category (`events/coverage.json`, `events/history/coverage.json`).

**Economic stress measures** (`category = economic_stress`):

| Level | Measure | Source |
|---|---|---|
| national | `financial_stress_index` (monthly mean; 0 = average), `unemployment_rate`, `cpi_inflation_yoy`, `consumer_sentiment`, `initial_jobless_claims` (weekly average), `credit_card_delinquency_rate`, `consumer_loan_delinquency_rate`, `mortgage_delinquency_rate` (quarterly) | FRED (STLFSI4, UNRATE, CPIAUCSL, UMCSENT, ICSA, DRCCLACBS, DRCLACBS, DRSFRMACBS) |
| state | `unemployment_rate` (seasonally adjusted) | FRED `{ST}UR` |
| county | `unemployment_rate` (not seasonally adjusted — flagged on the year-over-year change only) | BLS LAUS via the BLS API; needs the `BLS_API_KEY` secret (free registration at https://data.bls.gov/registrationEngine/). Without it the county measure is skipped and the manifest says so. BLS publishes no estimate for Kalawao County, HI (15005); it is listed as `not_published_by_bls`, not as missing. |

| county / state / national | `bankruptcy_filings_12m`, `bankruptcy_business_12m`, `bankruptcy_nonbusiness_12m` — filings in the 12 months to each quarter-end, reported at the quarter-end month (`latest_value` carries it to later months) | U.S. Courts Table F-5A (county of the first debtor's residence; a county's filings are summed across districts; Connecticut's pre-2022 county codes are mapped as in `reference/legacy_fips.json`; territories and unknown counties count nationally only) |
| state / national | `bank_failures`, `bank_failure_assets_thousands` | FDIC failed bank list |

BLS county data trails by about 1–2 months; U.S. Courts publishes a quarter about 6–10 weeks after it ends. The second roll-up of each month fills these in.

**Police-reported crime** (`category = police_reported_crime`, county level only): monthly `police_robbery`, `police_bank_robbery` (robberies at banks, savings and loans, credit unions, ATMs, check cashers), `police_aggravated_assault`, `police_homicide`, from city open-data portals configured in `reference/city_crime_sources.json` — Chicago, New York City (by borough), Los Angeles, San Francisco, Seattle (no bank robbery: no premise field), Austin, Dallas. Each covers only the city's own police jurisdiction, attributed to its county. A month is reported only once the portal has records through its last day (New York's current-year file is quarterly, so it lags most). Definitions per city are the SoQL conditions in the config file; adding a city is a config entry.

**FBI Crime Data Explorer** (`category = police_reported_crime`; official FBI CDE API only, key `DATADOTGOV_API_KEY` from api.data.gov):

- **National and state** (fetched by the rollup; every reporting agency, summed by the FBI): monthly `fbi_robbery`, `fbi_aggravated_assault`, `fbi_homicide`, `fbi_violent_crime`, and `fbi_reporting_coverage_pct` — the share of the population covered by agencies that reported that month.
- **County** (from the FBI agency sync, below): `fbi_robbery`, `fbi_aggravated_assault`, `fbi_homicide` summed over the county's agencies that reported, and `fbi_reporting_coverage_pct` = population of reporting agencies ÷ population of all the county's selected agencies (by the FBI's per-agency population). In counties of 150,000+ people every local agency is included, so the figure is a **county total** (`source` says "all N local agencies in the county"); elsewhere only a big city's police department is included and `source` says "… only (not a county total)".
- **Bank robberies**: `fbi_bank_robbery` (nation and every state) and `fbi_bank_robbery_city_pd` (the big-city departments in `reference/fbi_agencies.json`, at their county) from the FBI's robbery-by-location breakdown (supplemental `NROB`, location "Bank"). A month withheld for the matching robbery series is withheld for bank robberies too; a city department's month is dropped if it didn't report.
- **Completeness.** The FBI's monthly figures fill in over many months as agencies submit, and a high coverage percentage doesn't guarantee a big agency has reported (in December 2026, Illinois showed 90% coverage while its May–November robbery counts were about a quarter of the year before). So a value is **withheld** (blank; counts in the manifest) when coverage is under 85% or the count is under half of the same month a year earlier (with at least 20 then), and the six months before the FBI's latest data date are labelled `(provisional)` in `period`. Re-runs pick up the FBI's revisions.

**FBI agency sync** (`.github/workflows/fbi-agency-sync.yml`, `scripts/fbi_sync.py`, hourly): the FBI publishes no county totals and no documented bulk layout, so county figures are built from individual agencies through the API. Each calendar month starts a pass over the last 30 complete months:

1. agency lists for every state and DC (`agency/byStateAbbr`);
2. **selection** (`data/fbi/agencies.json`): every local agency serving a county with ≥ 150,000 people (`reference/county_population.json`, Census Population Estimates, vintage 2025: 465 counties), plus the police department of every city of ≥ 100,000 (`reference/places_100k.json`: 343 cities), plus `reference/fbi_agencies.json`. State police and other statewide agencies are excluded (their offenses would all land in their headquarters county). Each agency gets `county_shares`, how its figures are attributed: a city police department whose city spans several counties is **split by the city's population in each county** (Census place parts, `reference/place_county_parts.json` — e.g. NYPD 30.9% Kings, 27.5% Queens, 19.4% New York, 16.4% Bronx, 5.8% Richmond; Atlanta PD 91.8% Fulton, 8.2% DeKalb); an agency the FBI lists in one county goes to that county (matched by name to `reference/counties.json`, Connecticut's old county names via `reference/legacy_fips.json`); an agency listed in several counties or none goes to the county containing its location (U.S. Census Geocoder, cached in `data/fbi/geocode_cache.json`), failing that the nearest county centroid. County figures can therefore carry fractions. Agencies whose county can't be determined, and cities of 100,000+ without their own department (county-policed or consolidated governments), are listed in the selection stats;
3. monthly robbery, aggravated assault and homicide per selected agency (`data/fbi/agencies/{ST}/{ORI}.csv`: month, offense, count, reported, population);
4. bank robberies per month for the nation, every state (`data/fbi/bank_robbery.csv`) and the big-city departments (`data/fbi/bank_robbery_agency.csv`); stored months are re-fetched only within the last 7;
5. failed tasks are retried once.

About 800 calls per run (under api.data.gov's ~1,000/hour, leaving room for the rollup on the same key; the sync skips 15:00–16:59 UTC on the 6th). Progress is in `data/fbi/sync_state.json`, so an interrupted run resumes where it stopped; a finished pass makes no calls and no commits until the next month. The selection rule is a population threshold, not a list of places. The population references are rebuilt with `scripts/build_population_reference.py` (Census flat files, no key).

**Threat prosecutions** (`category = threat_prosecutions`, district / state / national): U.S. Department of Justice press releases whose title reports a threat, swatting or cyberstalking case (title search for "threat", "swatting", "cyberstalk"; cyber/ransomware/sextortion releases excluded). The U.S. Attorney's office in the release URL gives the district (e.g. `usao-wdtx` → `TXW`); Main Justice releases count nationally only. Measures: `doj_threat_releases`, `doj_threat_new_cases` (charged / indicted / arrested, not sentencing), `doj_online_threat_releases` (social media, email, text, online — standard closing paragraphs are ignored), `doj_executive_threat_releases`, `doj_official_threat_releases` (judges, members of Congress, election and federal officials, law enforcement), `doj_financial_threat_releases`. These count press releases, so one case can appear more than once (charge, plea, sentence).

**Protest events** (`category = protest`, `ccc_*` measures): the Crowd Counting Consortium's curated event data (Harvard Dataverse, CC0; 2021–2024 compiled file and the 2025– file), by the county FIPS it assigns: `ccc_events`, `ccc_events_arrests`, `ccc_events_injuries`, `ccc_events_property_damage`, `ccc_events_financial_target` (targets or claims naming banks or financial firms), `ccc_participants_reported` (sum of reported crowd-size means; only about a third of events report a size). The data is released monthly with a lag of several months, so it supplies history and baselines while the GDELT `incidents*` measures cover recent months.

**National context**: `terrorism_advisory` / `ntas_active_bulletins` — NTAS bulletins and alerts active when the rollup ran (the feed lists only current ones; reported for the month just ended); and the annual `fbi_active_shooter_incidents` and `cfoi_workplace_homicides` from `reference/annual_context.json` (`latest_value` / `latest_period` = the latest year, `yoy_change` vs the year before), updated by hand when the FBI and BLS publish. These two are annual because their sources are: the FBI publishes active-shooter incidents only as a yearly report, and BLS's census of fatal work injuries is annual. (Monthly FBI crime counts come from the Crime Data Explorer above.)

**Trends and flags.** Trend statistics compare only months with at least 50% coverage. The baseline is the previous up-to-24 months (at least 5). `flag` is `elevated` when `z_score` ≥ 2 (and, for counts, the value is ≥ 3), or when ≥ 3 incidents follow an all-zero baseline; `lowered` when `z_score` ≤ −2. Flat count baselines use a Poisson spread (√mean).

**Outlook ratings**

- Incident categories: the last 3 months' mean of `incidents_adjusted` against the baseline before them (z of the 3-month mean ≥ 2 and ≥ 3 incidents → **Elevated**; ≤ −2 → **Lowered**; else **Stable**; fewer than 5 baseline months or incomplete recent coverage → **Insufficient data**). The same rule rates the other count measures marked by `basis` (`ccc_events`, `police_*`, `doj_threat_releases`). `likelihood_hint` maps the annualized incident rate to a 1–5 return-period likelihood scale: ≥ 1/yr → 5 Expected, ≥ 1/3 → 4 Likely, ≥ 1/6 → 3 Possible, ≥ 1/10 → 2 Unlikely, else 1 Rare.
- `economic_stress`: unemployment's 3-month average against the same 3 months a year earlier (≥ +0.5 pts → Elevated, ≤ −0.5 → Lowered; one missing month tolerated, e.g. October 2025, which BLS never published). Nationally, a financial stress index above 1.0 also makes it Elevated.

All thresholds are constants at the top of `scripts/monthly_rollup.py` and are recorded in each manifest. History matters: a rating needs 8 months of data (3 recent + 5 baseline). These are this project's conventions, not an external standard. With the incident log starting 2026-05-14, GDELT-based ratings begin with the December 2026 rollup; the city police, DOJ and Crowd Counting Consortium series have longer histories and are rated immediately (CCC only for months it has published).

## Schedule

Data is collected once per day, normally between **12:00 and 3:00 AM Pacific**. Output `generated_at` timestamp reflects the actual run time; `date` (and the archive file name) is the Pacific calendar date of the run. (Before schema 2.0 it was the UTC date, which let a late-evening Pacific run and the next day's run share a date, the second overwriting the first's archive file.)

GitHub starts scheduled workflows late (often by hours) and often drops them, so the workflow is triggered every hour and a lightweight `gate` job (`scripts/schedule_gate.py`) decides whether to collect:

- Collects on the first trigger after midnight Pacific that finds no digest yet for the current Pacific day; later triggers that day do nothing.
- If no trigger lands in the 12–3 AM window, the next one runs a **catch-up** collection (flagged with a notice in the Actions run), since late data beats a missing day.
- A collection that fails before publishing is retried on the next trigger, up to 3 attempts per Pacific day.
- Manual runs (`workflow_dispatch`) always collect. With `publish` unticked, a manual run commits nothing and uploads `national.json`, `today-summary.json` and `events/` as a workflow artifact instead — use this to test a branch.
- Only runs on the same branch count toward the 3 attempts, so test runs on other branches don't use up `main`'s.

Most workflow runs in the Actions tab therefore show the `collect` job as skipped — that is expected.

## Data Sources

- [NWS Alerts API](https://api.weather.gov/alerts/active)
- [NWS Forecast API](https://www.weather.gov/documentation/services-web-api)
- [GDELT GKG via BigQuery](https://blog.gdeltproject.org/gdelt-doc-2-0-api-debuts/) — one scan per run of `gdelt-bq.gdeltv2.gkg_partitioned`; bytes scanned are reported in `data_sources.gdelt.bytes_processed` (hard cap per query: `GDELT_MAX_GB`, default 500)
- [NIFC WFIGS Current Incident Locations](https://data-nifc.opendata.arcgis.com/) — ArcGIS feature service; national wildland-fire incidents with size/containment
- [CDC NWSS Wastewater API](https://data.cdc.gov/resource/akvg-8vrb.json)
- [OpenFEMA API](https://www.fema.gov/about/openfema/data-sets)
- [CDC HAN](https://emergency.cdc.gov/han/) (Placeholder)
- [CDC US-Based Outbreaks RSS](https://tools.cdc.gov/api/v2/resources/media/285676.rss)
- [CDC NNDSS Weekly Data](https://data.cdc.gov/resource/x9gk-5huc.json)
- [Amtrak Service Alerts & Notices](https://www.amtrak.com/service-alerts-and-notices) — scraped HTML; route→county mapping derived from Amtrak's [static GTFS](https://content.amtrak.com/content/gtfs/GTFS.zip)
- [FAA NAS Airport Status](https://nasstatus.faa.gov/api/airport-status-information) — XML feed; airport→service-area mapping in `reference/airports.json`
- Provider status pages (Statuspage `/api/v2/summary.json`, Google Cloud `incidents.json`, AWS/Azure RSS, Slack API) — configured in `reference/service_providers.json`
- [Gemini API](https://ai.google.dev/) — classification of GDELT articles (`GEMINI_MODEL`, default `gemini-3.1-flash-lite`)
- [FRED](https://fred.stlouisfed.org/) — national and state economic series (keyless CSV download)
- [BLS Public Data API](https://www.bls.gov/developers/) — county unemployment (LAUS)
- [Census Bureau Connecticut crosswalk](https://www2.census.gov/geo/docs/reference/ct_change/) — legacy county → planning region (`reference/legacy_fips.json`)
- City police open data (Socrata): [Chicago](https://data.cityofchicago.org/d/ijzp-q8t2), [New York](https://data.cityofnewyork.us/d/qgea-i56i), [Los Angeles](https://data.lacity.org/d/k7nn-b2ep), [San Francisco](https://data.sf.gov/d/wg3w-h783), [Seattle](https://data.seattle.gov/d/tazs-3rd5), [Austin](https://data.austintexas.gov/d/fdj4-gpfu), [Dallas](https://www.dallasopendata.com/d/qv6i-rri7)
- [FBI Crime Data Explorer API](https://cde.ucr.cjis.gov/) via api.data.gov — monthly offense counts, reporting coverage, robbery by location
- [Census Bureau Population Estimates](https://www2.census.gov/programs-surveys/popest/datasets/) — county and city populations for the FBI agency selection
- [DOJ press releases API](https://www.justice.gov/developer) — threat prosecutions
- [Crowd Counting Consortium](https://ash.harvard.edu/programs/crowd-counting-consortium/) via Harvard Dataverse (CC0)
- [U.S. Courts Table F-5A](https://www.uscourts.gov/data-news/reports/statistical-reports/bankruptcy-filings-statistics) — bankruptcy filings by county
- [FDIC failed bank list API](https://api.fdic.gov/banks/failures)
- [DHS NTAS feed](https://www.dhs.gov/ntas/1.1/feed.xml)
- County → federal district: [U.S. Trustee Program lookup](https://www.justice.gov/ust/locate-your-judicial-district/Alaska-Wyoming) and 28 U.S.C. §§ 81, 113 (`reference/county_districts.json`, rebuilt by `scripts/build_county_districts.py`)

## Tests

`python -m unittest discover -s tests` (needs `scripts/requirements.txt`). BigQuery and Gemini are mocked; the filter tests also run every headline in `data/archive/` through the filters and check that each category's SQL gate is implied by its Python filter.

## License

Aggregated data; original source licensing applies per item. Repository code: MIT.
