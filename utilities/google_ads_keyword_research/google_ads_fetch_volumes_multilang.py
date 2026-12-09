"""
google_ads_fetch_volumes_multilang.py
-------------------------------------
Fetches Google Ads (Keyword Planner) historical search volumes for the
localized MicTest keywords in keywords_multilang.json -- one API call per
language (15 keywords each), 30 languages.

Language targeting: each request sets the language constant for that
language and, by default, no geo target (all countries speaking that
language). Use --geo to pin a country for every language, or --languages to
fetch only some of them.

Usage:
    python google_ads_fetch_volumes_multilang.py --dry-run
    python google_ads_fetch_volumes_multilang.py --list-languages --customer-id XXXXXXXXXX
    python google_ads_fetch_volumes_multilang.py --customer-id XXXXXXXXXX --languages de,fr
    python google_ads_fetch_volumes_multilang.py --customer-id XXXXXXXXXX
"""

import os
import re
import sys
import json
import time
import argparse
from datetime import datetime

import openpyxl

from google_ads_fetch_volumes_mictest import (
    MICTEST_PAGES, SCRIPT_DIR, YAML_PATH, OUTPUT_DIR,
    RETRY_LIMIT, RETRY_DELAY, competition_label, log,
)

KEYWORDS_PATH = SCRIPT_DIR / "keywords_multilang.json"

# Google's language codes that differ from / alias the hreflang code.
def norm(text):
    """Google returns CJK/Thai text word-segmented (e.g. 'マイク テスト'); compare with whitespace removed."""
    return re.sub(r"\s+", "", text.lower())


CODE_ALIASES = {"iw": ["iw", "he"], "no": ["no", "nb"]}


def load_keywords():
    data = json.loads(KEYWORDS_PATH.read_text(encoding="utf-8"))
    slugs = data["slugs"]
    page_by_slug = {p["slug"]: p for p in MICTEST_PAGES}
    assert slugs == [p["slug"] for p in MICTEST_PAGES], "slug order differs from MICTEST_PAGES"
    langs = {"en": {"name": "English (baseline)", "google_code": "en",
                    "keywords": [p["keyword"] for p in MICTEST_PAGES],
                    "pages": [dict(p) for p in MICTEST_PAGES]}}
    for hreflang, spec in data["languages"].items():
        if len(spec["keywords"]) != len(slugs):
            raise SystemExit(f"{hreflang}: expected {len(slugs)} keywords, got {len(spec['keywords'])}")
        langs[hreflang] = {
            **spec,
            "pages": [
                {**page_by_slug[s], "keyword": kw}
                for s, kw in zip(slugs, spec["keywords"])
            ],
        }
    return langs


def resolve_language_ids(client, customer_id):
    """Map Google language code -> languageConstants/<id> using GAQL (no quota-heavy call)."""
    ga = client.get_service("GoogleAdsService")
    q = "SELECT language_constant.resource_name, language_constant.code FROM language_constant"
    out = {}
    for row in ga.search(customer_id=customer_id, query=q):
        out[row.language_constant.code] = row.language_constant.resource_name
    return out


def fetch_metrics_batch(client, customer_id, keywords, language_rn, geo_id):
    svc = client.get_service("KeywordPlanIdeaService")
    req = client.get_type("GenerateKeywordHistoricalMetricsRequest")
    req.customer_id = customer_id
    req.language = language_rn
    if geo_id:
        req.geo_target_constants.append(
            client.get_service("GeoTargetConstantService").geo_target_constant_path(geo_id)
        )
    req.keyword_plan_network = client.enums.KeywordPlanNetworkEnum.GOOGLE_SEARCH
    req.keywords.extend(keywords)
    resp = svc.generate_keyword_historical_metrics(request=req)

    out = {}
    for r in resp.results:
        m = r.keyword_metrics
        out[norm(r.text)] = {
            "avg_monthly_searches": m.avg_monthly_searches,
            "competition": competition_label(m.competition),
            "competition_index": m.competition_index,
            "low_bid": round(m.low_top_of_page_bid_micros / 1e6, 2) if m.low_top_of_page_bid_micros else None,
            "high_bid": round(m.high_top_of_page_bid_micros / 1e6, 2) if m.high_top_of_page_bid_micros else None,
        }
    return out


def fetch_language(client, customer_id, lang, language_rn, geo_id):
    kws = [p["keyword"] for p in lang["pages"]]
    for attempt in range(1, RETRY_LIMIT + 1):
        try:
            return fetch_metrics_batch(client, customer_id, kws, language_rn, geo_id)
        except Exception as e:
            if attempt < RETRY_LIMIT:
                log.warning(f"  attempt {attempt} failed: {e} -- retrying in {RETRY_DELAY}s")
                time.sleep(RETRY_DELAY)
            else:
                log.error(f"  failed after {RETRY_LIMIT} attempts: {e}")
                return {}


def save_xlsx(rows, langs, path):
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()

    # Sheet 1: pivot -- page x language volume
    ws = wb.active
    ws.title = "Volume by language"
    codes = [c for c in langs if any(r["lang"] == c for r in rows)]
    ws.append(["page"] + codes)
    by = {(r["slug"], r["lang"]): r["avg_monthly_searches"] for r in rows}
    for p in MICTEST_PAGES:
        ws.append([p["name"]] + [by.get((p["slug"], c)) for c in codes])
    ws.append(["TOTAL"] + [sum(v or 0 for (s, l), v in by.items() if l == c) for c in codes])

    # Sheet 2: long format with keywords and competition
    ws2 = wb.create_sheet("Detail")
    fields = ["lang", "language", "name", "cluster", "slug", "keyword",
              "avg_monthly_searches", "competition", "competition_index", "low_bid", "high_bid"]
    ws2.append(fields)
    for r in rows:
        ws2.append([r.get(f) for f in fields])
    wb.save(path)
    log.info(f"Saved {len(rows)} rows -> {path}")


ALT_PATH = SCRIPT_DIR / "keywords_multilang_alt.json"


def expand_with_alternates(langs):
    """Keep only languages that have alternates; each page becomes primary + variants (deduped)."""
    alts = json.loads(ALT_PATH.read_text(encoding="utf-8"))
    alts.pop("_note", None)
    out = {}
    for code, per_slug in alts.items():
        if code not in langs:
            continue
        pages, seen = [], set()
        for p in langs[code]["pages"]:
            for i, kw in enumerate([p["keyword"]] + per_slug.get(p["slug"], [])):
                if (p["slug"], norm(kw)) in seen:
                    continue
                seen.add((p["slug"], norm(kw)))
                pages.append({**p, "keyword": kw, "variant": "primary" if i == 0 else "alt"})
        out[code] = {**langs[code], "pages": pages}
    return out


def save_alt_xlsx(rows, path):
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Best variant per page"
    ws.append(["lang", "language", "page", "primary keyword", "primary volume",
               "best keyword", "best volume", "all variants (volume)"])
    keys = []
    for r in rows:
        k = (r["lang"], r["slug"])
        if k not in keys:
            keys.append(k)
    for lang, slug in keys:
        grp = [r for r in rows if r["lang"] == lang and r["slug"] == slug]
        prim = next(r for r in grp if r["variant"] == "primary")
        best = max(grp, key=lambda r: r["avg_monthly_searches"] or 0)
        ws.append([lang, prim["language"], prim["name"], prim["keyword"], prim["avg_monthly_searches"] or 0,
                   best["keyword"], best["avg_monthly_searches"] or 0,
                   "; ".join(f"{r['keyword']} ({r['avg_monthly_searches'] or 0})" for r in grp)])
    ws2 = wb.create_sheet("Detail")
    fields = ["lang", "language", "name", "slug", "variant", "keyword",
              "avg_monthly_searches", "competition", "competition_index", "low_bid", "high_bid"]
    ws2.append(fields)
    for r in rows:
        ws2.append([r.get(f) for f in fields])
    wb.save(path)
    log.info(f"Saved {len(rows)} rows -> {path}")


def parse_args():
    p = argparse.ArgumentParser(description="Fetch Google Ads volumes for localized MicTest keywords")
    p.add_argument("--customer-id", default=None, help="Google Ads customer ID (or GOOGLE_ADS_CUSTOMER_ID)")
    p.add_argument("--languages", default=None, help="Comma-separated hreflang codes, e.g. de,fr,zh-hans (default: all)")
    p.add_argument("--geo", default=None, help="Geo target ID applied to every language (default: none = global)")
    p.add_argument("--dry-run", action="store_true", help="Print keywords only, no API call")
    p.add_argument("--list-languages", action="store_true",
                   help="Resolve and print language constant IDs for our languages, then exit (cheap GAQL read, no Keyword Planner call)")
    p.add_argument("--alternates", action="store_true",
                   help="Fetch primary + alternate phrasings (keywords_multilang_alt.json) for the languages listed there")
    p.add_argument("--yaml", default=str(YAML_PATH))
    return p.parse_args()


def main():
    args = parse_args()
    langs = load_keywords()
    if args.languages:
        wanted = [c.strip() for c in args.languages.split(",") if c.strip()]
        unknown = [c for c in wanted if c not in langs]
        if unknown:
            raise SystemExit(f"Unknown language(s): {unknown}. Available: {list(langs)}")
        langs = {c: langs[c] for c in wanted}

    if args.alternates:
        langs = expand_with_alternates(langs)

    total = sum(len(l["pages"]) for l in langs.values())
    log.info(f"{len(langs)} languages x {len(MICTEST_PAGES)} pages = {total} keywords "
             f"({len(langs)} Keyword Planner requests)")

    if args.dry_run:
        for code, l in langs.items():
            print(f"\n[{code}] {l['name']}  (google code: {l['google_code']})")
            for p in l["pages"]:
                print(f"   {p['slug']:<28} {p['keyword']}")
        return

    customer_id = (args.customer_id or os.environ.get("GOOGLE_ADS_CUSTOMER_ID", "")).replace("-", "").strip()
    if not customer_id:
        sys.exit("No customer ID. Pass --customer-id or set GOOGLE_ADS_CUSTOMER_ID.")
    try:
        from google.ads.googleads.client import GoogleAdsClient
    except ImportError:
        sys.exit("google-ads not installed. Run: pip install google-ads openpyxl")

    client = GoogleAdsClient.load_from_storage(args.yaml)
    lang_rn = resolve_language_ids(client, customer_id)

    missing = []
    for code, l in langs.items():
        l["rn"] = next((lang_rn[c] for c in CODE_ALIASES.get(l["google_code"], [l["google_code"]]) if c in lang_rn), None)
        if not l["rn"]:
            missing.append(code)
    if args.list_languages:
        for code, l in langs.items():
            print(f"{code:<8} {l['google_code']:<6} {l['rn']}")
        return
    if missing:
        log.warning(f"No Google Ads language constant for: {missing} -- skipping them")

    rows = []
    for code, l in langs.items():
        if not l["rn"]:
            continue
        log.info(f"[{code}] {l['name']} -- {len(l['pages'])} keywords")
        metrics = fetch_language(client, customer_id, l, l["rn"], args.geo)
        for p in l["pages"]:
            m = metrics.get(norm(p["keyword"]), {})
            rows.append({"lang": code, "language": l["name"], **p, **{
                k: m.get(k) for k in ("avg_monthly_searches", "competition", "competition_index", "low_bid", "high_bid")}})
        time.sleep(1)  # be gentle with quota

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    geo = args.geo or "global"
    if args.alternates:
        save_alt_xlsx(rows, OUTPUT_DIR / f"mictest_multilang_alternates_{geo}_{stamp}.xlsx")
        return
    save_xlsx(rows, langs, OUTPUT_DIR / f"mictest_multilang_volumes_{geo}_{stamp}.xlsx")

    top = sorted((r for r in rows if r["avg_monthly_searches"]), key=lambda r: -r["avg_monthly_searches"])[:25]
    print("\nTop 25 localized keywords by volume:")
    for r in top:
        print(f"  {r['lang']:<8} {r['keyword'][:40]:<40} {r['avg_monthly_searches']:>9,}")
    empty = sum(1 for r in rows if not r["avg_monthly_searches"])
    print(f"\n{empty}/{len(rows)} keywords returned no volume (<10/month or not recognised)")


if __name__ == "__main__":
    main()
