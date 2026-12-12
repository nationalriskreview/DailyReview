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
| `archive/{YYYY-MM-DD}.json` | Historical daily snapshot. Written only on days with active alerts. Last 365 days retained. |

## Categories

Each county object exposes alerts in these buckets:

- **`weather`** — NWS Warnings, Hurricane/Tropical/Winter Storm Watches, and 24h gridpoint forecast exceeding 1" rain, 6" snow, >105°F heat, or <0°F cold. Alerts of the same event type are consolidated into one entry per county (a hazard is often issued as many near-identical alerts across a county's NWS zones and neighboring offices): the merged entry keeps the highest severity/urgency, widens the window to `[earliest effective, latest expires]`, and reports `count` of merged source alerts.
- **`protest`** — Protests / demonstrations that are upcoming, ongoing, or occurred within the past 24h (GDELT GKG, protest-event title filter + LLM confirmation). Includes `is_new` flag.

**GDELT category notes:** all GDELT-sourced categories (`protest`, `utility_outage`, `transit_disruption`, `service_provider_outage`, `hazmat_incident`, `road_closure`) are restricted to US locations (query + US-county extraction) and to US news sources (foreign country-code-TLD outlets are dropped). Same-event duplicates (the same story syndicated across outlets) are collapsed into a single entry with a merged `sources` array (`[{url, domain}, ...]`); `url`/`domain` remain the primary source.
- **`utility_outage`** — Significant disruptions to power or water (GDELT GKG, keyword filter + LLM confirmation). Includes `is_new` flag.
- **`transit_disruption`** — Major transit disruptions reported in past-24h news (GDELT GKG, strict disruption-verb + transit-noun title filter, conditional/resolution language rejected, LLM precision pass). Covers strikes, derailments, system shutdowns, mass cancellations, evacuations. Complements `transit` by surfacing events before they are encoded in structured agency feeds.
- **`service_provider_outage`** — Operational outages/disruptions at major cloud, telecom, and SaaS providers (Microsoft/Azure, Google Cloud, AWS, Oracle, Cloudflare, Salesforce, Verizon, AT&T, T-Mobile, Comcast, …) reported in past-24h news (GDELT GKG: provider-organization prefilter + provider-name + outage-word title filter + LLM confirmation). Product launches, earnings, and security-patch stories are rejected. Includes `is_new` flag.
- **`hazmat_incident`** — Hazardous-materials / industrial accidents (chemical spill or leak, plant/refinery explosion, toxic or gas release, pipeline rupture) causing evacuations, shelter-in-place, or closures (GDELT GKG: `MANMADE_DISASTER` theme + hazmat title filter + LLM confirmation). Includes `is_new` flag.
- **`road_closure`** — Major roadway closures — an interstate, highway, freeway, or key bridge/tunnel closed or blocked across all lanes / both directions due to an incident, crash, flooding, or damage (GDELT GKG: transport/infrastructure themes + highway-noun + closure-verb title filter; routine lane/ramp closures and planned construction rejected; LLM confirmation). Includes `is_new` flag.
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
  "items_pre_llm": {"protest": 6, "utility_outage": 4, "transit_disruption": 5, "service_provider_outage": 2, "hazmat_incident": 1, "road_closure": 3}
}
```

## Schedule

Data is collected once per day, normally between **12:00 and 3:00 AM Pacific**. Output `generated_at` timestamp reflects the actual run time.

GitHub starts scheduled workflows late (often by hours) and often drops them, so the workflow is triggered every hour and a lightweight `gate` job (`scripts/schedule_gate.py`) decides whether to collect:

- Collects on the first trigger after midnight Pacific that finds no digest yet for the current Pacific day; later triggers that day do nothing.
- If no trigger lands in the 12–3 AM window, the next one runs a **catch-up** collection (flagged with a notice in the Actions run), since late data beats a missing day.
- A collection that fails before publishing is retried on the next trigger, up to 3 attempts per Pacific day.
- Manual runs (`workflow_dispatch`) always collect.

Most workflow runs in the Actions tab therefore show the `collect` job as skipped — that is expected.

## Data Sources

- [NWS Alerts API](https://api.weather.gov/alerts/active)
- [NWS Forecast API](https://www.weather.gov/documentation/services-web-api)
- [GDELT GKG via BigQuery](https://blog.gdeltproject.org/gdelt-doc-2-0-api-debuts/)
- [NIFC WFIGS Current Incident Locations](https://data-nifc.opendata.arcgis.com/) — ArcGIS feature service; national wildland-fire incidents with size/containment
- [CDC NWSS Wastewater API](https://data.cdc.gov/resource/akvg-8vrb.json)
- [OpenFEMA API](https://www.fema.gov/about/openfema/data-sets)
- [CDC HAN](https://emergency.cdc.gov/han/) (Placeholder)
- [CDC US-Based Outbreaks RSS](https://tools.cdc.gov/api/v2/resources/media/285676.rss)
- [CDC NNDSS Weekly Data](https://data.cdc.gov/resource/x9gk-5huc.json)
- [Amtrak Service Alerts & Notices](https://www.amtrak.com/service-alerts-and-notices) — scraped HTML; route→county mapping derived from Amtrak's [static GTFS](https://content.amtrak.com/content/gtfs/GTFS.zip)
- [FAA NAS Airport Status](https://nasstatus.faa.gov/api/airport-status-information) — XML feed; airport→service-area mapping in `reference/airports.json`
- Provider status pages (Statuspage `/api/v2/summary.json`, Google Cloud `incidents.json`, AWS/Azure RSS, Slack API) — configured in `reference/service_providers.json`

## License

Aggregated data; original source licensing applies per item. Repository code: MIT.
