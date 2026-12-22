#!/usr/bin/env python3
"""Reconstruct the incident log for the time before daily collection began.

Writes only to data/events/history/ (YYYY-MM.jsonl + coverage.json), never to
the daily log, and only for time before the first daily-mode window in
data/events/coverage.json, so no incident is counted in both.

Modes
  estimate  BigQuery dry run per chunk: bytes the backfill would scan. Free.
  probe     Run the query and title filters per chunk; print per-category
            counts and sample titles. No LLM calls, nothing written.
            Bills the scanned bytes.
  run       Query, LLM-classify, and merge into the history log, chunk by
            chunk (UTC days). Resumable: chunks already covered (per the
            history coverage file) are skipped. Stops cleanly before a chunk
            whose articles would exceed the remaining LLM budget, when the
            time budget is spent, or when Gemini keeps failing; the summary
            says where to resume.
  compare   Accuracy check for batched classification: classify a sample
            of one window's articles one per call and GEMINI_BATCH_SIZE (or
            --batch-size) per call, and report where the verdicts differ.
            Nothing written. Uses about sample * (1 + 1/batch) LLM calls.
  import-archive
            Import the six original GDELT categories from the old daily
            snapshots in data/archive/ (2026-05-14 onward). Their LLM
            verdicts weren't stored, so llm_verified is null. Windows are
            approximate: each snapshot is taken to cover the 24h before it
            was generated.

Examples
  python scripts/backfill_events.py estimate --start 2025-12-01 --end 2026-12-01
  python scripts/backfill_events.py run --start 2026-11-01 --end 2026-12-01 \\
      --max-llm-calls 900
  python scripts/backfill_events.py import-archive
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import event_log  # noqa: E402
from fetch_gdelt import (  # noqa: E402
    GDELT_CATEGORIES, THREAT_CATEGORIES, apply_threat_precedence,
    collect_gdelt_by_county, estimate_bytes, _build_client,
)

log = logging.getLogger("backfill_events")
REPO_ROOT = Path(__file__).resolve().parent.parent
ARCHIVE_DIR = REPO_ROOT / "data" / "archive"
ARCHIVE_CATEGORIES = ("protest", "utility_outage", "transit_disruption",
                      "service_provider_outage", "hazmat_incident", "road_closure")


def _day(s: str) -> datetime:
    return datetime.combine(date.fromisoformat(s), datetime.min.time(), tzinfo=timezone.utc)


def _chunks(start: datetime, end: datetime, days: int):
    cur = start
    while cur < end:
        nxt = min(cur + timedelta(days=days), end)
        yield cur, nxt
        cur = nxt


def _history_end(requested_end: datetime, required: bool = True) -> datetime:
    """Clamp to the start of live collection (no overlap with the daily log).
    Modes that write history require live collection to have started; the
    read-only modes (estimate, probe) fall back to the requested end."""
    live = event_log.first_daily_window_start(event_log.load_coverage(event_log.EVENTS_DIR))
    if live is None:
        if not required:
            log.info("No daily incident log yet; using the requested end as is")
            return requested_end
        raise SystemExit("No daily-mode run in data/events/coverage.json yet: history "
                         "must end where live collection begins. Run the daily "
                         "collection with this code first.")
    if requested_end > live:
        log.info("End clamped from %s to the start of live collection, %s",
                 requested_end.isoformat(), live.isoformat())
    return min(requested_end, live)


def _summary(obj: dict) -> None:
    text = json.dumps(obj, indent=2, default=str)
    print(text)
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a") as f:
            f.write("```json\n" + text + "\n```\n")


def cmd_estimate(args) -> int:
    start, end = _day(args.start), _history_end(_day(args.end), required=False)
    client = _build_client()
    total = 0
    per = []
    for a, b in _chunks(start, end, args.chunk_days):
        n = estimate_bytes(a, b, args.categories, client=client)
        total += n
        per.append({"start": a.date().isoformat(), "end": b.isoformat(), "gb": round(n / 1e9, 2)})
    _summary({"mode": "estimate", "categories": args.categories,
              "chunks": len(per), "total_gb": round(total / 1e9, 2),
              "max_chunk_gb": max((c["gb"] for c in per), default=0),
              "first_chunks": per[:5]})
    return 0


def cmd_probe(args) -> int:
    start, end = _day(args.start), _history_end(_day(args.end), required=False)
    client = _build_client()
    out = []
    for a, b in _chunks(start, end, args.chunk_days):
        by_fips, stats = collect_gdelt_by_county(a, b, args.categories,
                                                 max_gb=args.max_gb, client=client)
        uniq = {c: len({x.get("url") for bk in by_fips.values() for x in bk.get(c, [])})
                for c in args.categories}
        out.append({"start": a.isoformat(), "end": b.isoformat(),
                    "rows": stats["rows"], "gb": round(stats["bytes_processed"] / 1e9, 2),
                    "titles_passed": {c: stats["titles_passed"][c] for c in args.categories},
                    "unique_articles": uniq})
    _summary({"mode": "probe", "categories": args.categories, "chunks": out})
    return 0


def cmd_run(args) -> int:
    from llm_filter import filter_gdelt_results, calls_needed, API_KEY

    if not API_KEY:
        raise SystemExit("GEMINI_API_KEY is not set: history must be LLM-verified.")
    start, end = _day(args.start), _history_end(_day(args.end))
    hdir = event_log.HISTORY_DIR
    cov = event_log.load_coverage(hdir)
    covered = event_log.covered_intervals(cov, args.categories)
    client = _build_client()
    t0 = time.monotonic()
    calls_left = args.max_llm_calls
    done, skipped, stop_reason, resume_from = [], 0, None, None
    totals = {"new": 0, "merged_url": 0, "merged_similar": 0, "new_by_category": {}}

    work = list(_chunks(start, end, args.chunk_days))
    split = 0
    while work:
        a, b = work.pop(0)
        if event_log.is_covered(covered, a, b):
            skipped += 1
            continue
        if (time.monotonic() - t0) / 60 > args.max_minutes:
            stop_reason, resume_from = "time budget spent", a
            break
        est = estimate_bytes(a, b, args.categories, client=client)
        if est > args.max_gb * 1e9:
            stop_reason, resume_from = f"chunk would scan {est / 1e9:.1f} GB > --max-gb", a
            break
        by_fips, gstats = collect_gdelt_by_county(a, b, args.categories,
                                                  max_gb=args.max_gb, client=client)
        needed = calls_needed(by_fips)
        if needed > args.max_llm_calls and b - a > timedelta(days=1):
            # Can never fit one run's budget: retry it one day at a time
            # (else a scheduled run would stop at this chunk every day).
            log.info("Chunk %s .. %s needs %d calls > the %d budget; splitting into days",
                     a.date(), b.date(), needed, args.max_llm_calls)
            work[:0] = list(_chunks(a, b, 1))
            split += 1
            continue
        if needed > calls_left:
            stop_reason, resume_from = (f"LLM budget: chunk needs {needed} calls, "
                                        f"{calls_left} left"), a
            break
        filtered, lstats = filter_gdelt_results(by_fips, None, max_calls=needed)
        calls_left -= lstats["calls_used"]
        if lstats.get("aborted_after_consecutive_errors"):
            stop_reason, resume_from = (f"Gemini failing: {lstats.get('error_kinds')}"), a
            break
        apply_threat_precedence(filtered)
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        rows = event_log.incidents_from_gdelt(filtered, now_iso, "backfill",
                                              categories=args.categories)
        m = event_log.merge_into_log(rows, hdir)
        unverified = lstats.get("unverified_articles", 0)
        event_log.record_run(cov, {
            "mode": "backfill",
            "generated_at": now_iso,
            "window_start": a.isoformat(),
            "window_end": b.isoformat(),
            "categories": list(args.categories),
            "gdelt_status": "partial" if gstats.get("row_limit_hit") else "ok",
            "llm_status": "partial" if unverified else "ok",
            "llm_model": lstats.get("model"),
            "rows": gstats["rows"],
            "bytes_processed": gstats["bytes_processed"],
            "incidents_in": len(rows),
            "unverified_articles": unverified,
            "new_events": m["new_by_category"],
            "merged_url": m["merged_url"],
            "merged_similar": m["merged_similar"],
        })
        event_log.save_coverage(cov, hdir)
        for k in ("new", "merged_url", "merged_similar"):
            totals[k] += m[k]
        for c, n in m["new_by_category"].items():
            totals["new_by_category"][c] = totals["new_by_category"].get(c, 0) + n
        done.append({"start": a.isoformat(), "end": b.isoformat(),
                     "gb": round(gstats["bytes_processed"] / 1e9, 2),
                     "llm_calls": lstats["calls_used"], "new": m["new"]})
        log.info("Chunk %s .. %s: %d new incidents, %d LLM calls, %d left",
                 a.date(), b.date(), m["new"], lstats["calls_used"], calls_left)

    _summary({"mode": "run", "categories": args.categories,
              "requested": [args.start, args.end], "history_end": end.isoformat(),
              "chunks_done": len(done), "chunks_already_covered": skipped,
              "chunks_split_into_days": split,
              "llm_calls_left": calls_left, "stopped": stop_reason,
              "resume_from": resume_from.date().isoformat() if resume_from else None,
              "totals": totals,
              "total_gb": round(sum(c["gb"] for c in done), 2),
              "chunks": done[-10:]})
    return 0


def cmd_compare(args) -> int:
    import llm_filter as L

    if not L.API_KEY:
        raise SystemExit("GEMINI_API_KEY is not set.")
    batch = args.batch_size or L.BATCH_SIZE
    if batch < 2:
        raise SystemExit("Set --batch-size (or GEMINI_BATCH_SIZE) to 2 or more.")
    start, end = _day(args.start), _history_end(_day(args.end), required=False)
    by_fips, _ = collect_gdelt_by_county(start, end, args.categories,
                                         max_gb=args.max_gb, client=_build_client())
    unique = L._unique_articles(by_fips)
    # An even spread of the sample over the categories, in a stable order.
    per_cat: dict[str, list] = {}
    for k in sorted(unique):
        per_cat.setdefault(k[0], []).append(k)
    sample, i = [], 0
    while len(sample) < args.sample and any(per_cat.values()):
        cat = sorted(per_cat)[i % len(per_cat)]
        if per_cat[cat]:
            sample.append(per_cat[cat].pop(0))
        i += 1
        per_cat = {c: v for c, v in per_cat.items() if v}
        if not per_cat:
            break
    fields = ("match", "subtype", "target_type", "financial_institution", "violent",
              "fatalities", "injuries", "arrest", "event_date")
    single: dict = {}
    for k in sample:
        try:
            single[k] = L.parse_verdict(k[0], L._call_gemini(L._build_prompt(k[0], unique[k])))
        except L.GeminiError as e:
            log.warning("single call failed: %s", e)
        time.sleep(L.DELAY_BETWEEN_CALLS)
    batched: dict = {}
    for unit in L._work_units(sorted(sample, key=lambda k: (L._priority(k[0]), k[1])), batch):
        try:
            text = L._call_gemini(L._build_batch_prompt(unit[0][0], [unique[k] for k in unit]),
                                  schema=L.BATCH_RESPONSE_SCHEMA,
                                  max_tokens=L.MAX_OUTPUT_TOKENS + L.BATCH_TOKENS_PER_ITEM * len(unit))
            for j, v in L.parse_batch(unit[0][0], text, len(unit)).items():
                batched[unit[j - 1]] = v
        except L.GeminiError as e:
            log.warning("batch call failed: %s", e)
        time.sleep(L.DELAY_BETWEEN_CALLS)
    both = [k for k in sample if k in single and k in batched]
    agree = {f: sum(single[k][f] == batched[k][f] for k in both) for f in fields}
    flips = [{"category": k[0], "title": unique[k].get("title"),
              "single": single[k]["match"], "batched": batched[k]["match"]}
             for k in both if single[k]["match"] != batched[k]["match"]]
    kept_single = sum(single[k]["match"] for k in both)
    kept_batched = sum(batched[k]["match"] for k in both)
    _summary({"mode": "compare", "window": [start.isoformat(), end.isoformat()],
              "batch_size": batch, "model": L.MODEL, "sample": len(sample),
              "single_ok": len(single), "batched_ok": len(batched), "compared": len(both),
              "kept_single": kept_single, "kept_batched": kept_batched,
              "agreement_pct": {f: round(100 * n / len(both), 1) if both else None
                                for f, n in agree.items()},
              "match_flips": flips[:40]})
    return 0


def cmd_import_archive(args) -> int:
    """Old daily snapshots -> history log (six original categories)."""
    live = _history_end(datetime.max.replace(tzinfo=timezone.utc))
    hdir = event_log.HISTORY_DIR
    cov = event_log.load_coverage(hdir)
    already = {r.get("generated_at") for r in cov["runs"] if r.get("mode") == "archive_import"}
    files = sorted(p for p in ARCHIVE_DIR.glob("*.json"))
    imported, skipped, dropped_live = 0, 0, 0
    totals = {"new": 0, "merged_url": 0, "merged_similar": 0, "new_by_category": {}}
    for p in files:
        snap = json.loads(p.read_text())
        gen = event_log.parse_iso(snap.get("generated_at"))
        if gen is None or snap.get("generated_at") in already:
            skipped += 1
            continue
        if gen - timedelta(hours=24) >= live:
            skipped += 1
            continue
        by_fips: dict = {}
        for fips, rec in (snap.get("counties") or {}).items():
            buckets = {}
            for cat in ARCHIVE_CATEGORIES:
                items = []
                for a in (rec.get("alerts") or {}).get(cat) or []:
                    seen = event_log.parse_seendate(a.get("seendate"))
                    if seen and seen >= live:
                        dropped_live += 1
                        continue
                    items.append({**a, "llm_verified": None})
                if items:
                    buckets[cat] = items
            if buckets:
                by_fips[fips] = buckets
        rows = event_log.incidents_from_gdelt(by_fips, snap["generated_at"],
                                              "archive_import")
        m = event_log.merge_into_log(rows, hdir)
        cats = [c for c in ARCHIVE_CATEGORIES
                if c in ((snap.get("data_windows") or {}))]
        ds = snap.get("data_sources") or {}
        event_log.record_run(cov, {
            "mode": "archive_import",
            "generated_at": snap["generated_at"],
            "window_start": (gen - timedelta(hours=24)).isoformat(),
            "window_end": min(gen, live).isoformat(),
            "approximate": True,
            "archive_file": p.name,
            "categories": cats,
            "gdelt_status": (ds.get("gdelt") or {}).get("status", "unknown"),
            "llm_status": (ds.get("llm_filter_gemini") or {}).get("status", "unknown"),
            "incidents_in": len(rows),
            "new_events": m["new_by_category"],
            "merged_url": m["merged_url"],
            "merged_similar": m["merged_similar"],
        })
        imported += 1
        for k in ("new", "merged_url", "merged_similar"):
            totals[k] += m[k]
        for c, n in m["new_by_category"].items():
            totals["new_by_category"][c] = totals["new_by_category"].get(c, 0) + n
    event_log.save_coverage(cov, hdir)
    _summary({"mode": "import-archive", "snapshots_imported": imported,
              "snapshots_skipped": skipped, "items_after_live_start_dropped": dropped_live,
              "live_collection_starts": live.isoformat(), "totals": totals})
    return 0


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("mode", choices=["estimate", "probe", "run", "compare", "import-archive"])
    p.add_argument("--start", help="first UTC day, YYYY-MM-DD (inclusive)")
    p.add_argument("--end", help="last UTC day, YYYY-MM-DD (exclusive)")
    p.add_argument("--categories", default=",".join(THREAT_CATEGORIES),
                   help="comma-separated GDELT categories (default: the four threat "
                        "categories)")
    p.add_argument("--chunk-days", type=int, default=1)
    p.add_argument("--max-llm-calls", type=int, default=900)
    p.add_argument("--max-gb", type=float, default=300.0,
                   help="refuse any chunk that would scan more than this")
    p.add_argument("--max-minutes", type=float, default=300.0,
                   help="stop starting new chunks after this long")
    p.add_argument("--sample", type=int, default=120,
                   help="compare: articles to classify both ways")
    p.add_argument("--batch-size", type=int, default=0,
                   help="compare: articles per batched call (default GEMINI_BATCH_SIZE)")
    args = p.parse_args(argv)
    args.categories = [c.strip() for c in args.categories.split(",") if c.strip()]
    bad = [c for c in args.categories if c not in GDELT_CATEGORIES]
    if bad:
        p.error(f"unknown categories: {bad}")
    if args.mode != "import-archive" and not (args.start and args.end):
        p.error("--start and --end are required")
    if args.chunk_days < 1:
        p.error("--chunk-days must be >= 1")
    return {"estimate": cmd_estimate, "probe": cmd_probe, "run": cmd_run,
            "compare": cmd_compare, "import-archive": cmd_import_archive}[args.mode](args)


if __name__ == "__main__":
    sys.exit(main())
