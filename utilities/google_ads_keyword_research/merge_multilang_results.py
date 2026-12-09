"""
merge_multilang_results.py
--------------------------
Merges the newest multilang results into one workbook (no API calls):
  - output/mictest_multilang_volumes_*.xlsx     (31 languages, primary keyword per page)
  - output/mictest_multilang_alternates_*.xlsx  (weak languages, primary + alternate phrasings)

Keyword Planner returns the same volume for an identical string whatever language is
selected, and for English loanwords ("mic test", "tone generator"), so each keyword is
flagged when its number probably reflects shared/English demand rather than local demand:
  shared-string   an alternate phrasing identical to another language's primary keyword
  =English volume non-English keyword with >=5,000 searches equal to the English keyword's volume for that page
  English term    every word is an English audio term (mic, test, tone, generator, ...)

Usage:  python merge_multilang_results.py [--volumes FILE] [--alternates FILE]
"""

import argparse
import glob
import re
from collections import defaultdict
from datetime import datetime

import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment
from openpyxl.utils import get_column_letter

from google_ads_fetch_volumes_mictest import MICTEST_PAGES, OUTPUT_DIR, log

ENGLISH_WORDS = {
    "mic", "microphone", "test", "check", "tone", "generator", "hearing", "sound", "level", "meter",
    "online", "voice", "recorder", "headphone", "headphones", "speaker", "speakers", "stereo",
    "bass", "echo", "latency", "audio", "frequency", "analyzer", "noise", "background",
}
FLAG_FILL = PatternFill("solid", fgColor="FFF2CC")
HEAD_FILL = PatternFill("solid", fgColor="1F3864")
HEAD_FONT = Font(bold=True, color="FFFFFF")


def norm(t):
    return re.sub(r"\s+", "", str(t).lower())


def latest(pattern):
    files = [f for f in glob.glob(str(OUTPUT_DIR / pattern)) if not f.split("/")[-1].startswith("~$")]
    if not files:
        raise SystemExit(f"No file matching {pattern}")
    return sorted(files)[-1]


def read_detail(path):
    ws = openpyxl.load_workbook(path, data_only=True)["Detail"]
    rows = list(ws.iter_rows(values_only=True))
    hdr = rows[0]
    return [dict(zip(hdr, r)) for r in rows[1:]]


def style_header(ws, widths=None):
    for c in ws[1]:
        c.fill, c.font = HEAD_FILL, HEAD_FONT
        c.alignment = Alignment(wrap_text=True, vertical="center")
    ws.freeze_panes = "B2"
    for i, col in enumerate(ws.columns, 1):
        w = (widths or {}).get(i) or min(max(len(str(c.value or "")) for c in col) + 2, 46)
        ws.column_dimensions[get_column_letter(i)].width = max(w, 8)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--volumes", default=None)
    ap.add_argument("--alternates", default=None)
    a = ap.parse_args()
    vol_path = a.volumes or latest("mictest_multilang_volumes_*.xlsx")
    alt_path = a.alternates or latest("mictest_multilang_alternates_*.xlsx")
    log.info(f"volumes:    {vol_path}\nalternates: {alt_path}")

    # ---- merge detail rows (alternates file supersedes primary rows for its languages)
    merged = {}
    for r in read_detail(vol_path):
        r["variant"] = "primary"
        merged[(r["lang"], r["slug"], norm(r["keyword"]))] = r
    for r in read_detail(alt_path):
        merged[(r["lang"], r["slug"], norm(r["keyword"]))] = r
    rows = list(merged.values())
    for r in rows:
        r["vol"] = r["avg_monthly_searches"] or 0

    # ---- flag shared / English-driven volumes
    # a probe (alternate) variant is "shared" if another language already owns the same string as its primary keyword
    primary_owner = defaultdict(set)
    for r in rows:
        if r["variant"] == "primary":
            primary_owner[norm(r["keyword"])].add(r["lang"])
    en_vol = {r["slug"]: r["vol"] for r in rows if r["lang"] == "en" and r["variant"] == "primary"}
    for r in rows:
        flags = []
        if r["lang"] != "en":
            if r["variant"] != "primary" and (primary_owner[norm(r["keyword"])] - {r["lang"]}):
                flags.append("shared-string")
            if r["vol"] >= 5000 and r["vol"] == en_vol.get(r["slug"]):
                flags.append("=English volume")
            if re.findall(r"[a-z]+", r["keyword"].lower()) and \
               set(re.findall(r"[a-z]+", r["keyword"].lower())) <= ENGLISH_WORDS and \
               not re.search(r"[^\x00-\x7f]", r["keyword"]):
                flags.append("English term")
        r["flag"] = ", ".join(flags)

    slugs = [p["slug"] for p in MICTEST_PAGES]
    name = {p["slug"]: p["name"] for p in MICTEST_PAGES}
    lang_order, language_name = [], {}
    for r in rows:
        if r["lang"] not in language_name:
            lang_order.append(r["lang"])
            language_name[r["lang"]] = r["language"]

    def best(lang, slug, local_only):
        c = [r for r in rows if r["lang"] == lang and r["slug"] == slug and (not local_only or not r["flag"])]
        return max(c, key=lambda r: r["vol"]) if c else None

    primary = {(r["lang"], r["slug"]): r for r in rows if r["variant"] == "primary"}

    # ---- workbook
    wb = openpyxl.Workbook()

    # Sheet: Summary
    ws = wb.active
    ws.title = "Summary"
    ws.append(["Rank (local)", "Lang", "Language", "Primary-keyword total", "Best-variant total (all)",
               "Best-variant total (local only)", "Pages with local volume", "Top local keyword", "Top local volume"])
    summ = []
    for lang in lang_order:
        loc = [best(lang, s, True) for s in slugs]
        loc = [b for b in loc if b]
        top = max(loc, key=lambda r: r["vol"]) if loc else None
        summ.append([lang, language_name[lang],
                     sum(primary[(lang, s)]["vol"] for s in slugs if (lang, s) in primary),
                     sum((best(lang, s, False) or {"vol": 0})["vol"] for s in slugs),
                     sum(b["vol"] for b in loc),
                     sum(1 for b in loc if b["vol"] > 0),
                     top["keyword"] if top and top["vol"] else "", top["vol"] if top else 0])
    for i, row in enumerate(sorted(summ, key=lambda x: -x[4]), 1):
        ws.append([i] + row)
    style_header(ws)
    ws.append([])
    ws.append(["Local only = excludes keywords flagged as shared-string / =English volume / English term (see 'All keywords')."])
    for row in ws.iter_rows(min_row=2, min_col=4, max_col=6):
        for c in row:
            c.number_format = "#,##0"

    # Pivot sheets
    def pivot(title, local_only, text=False):
        w = wb.create_sheet(title)
        w.append(["page"] + lang_order)
        for s in slugs:
            line = [name[s]]
            for lang in lang_order:
                b = best(lang, s, local_only)
                line.append((b["keyword"] if b and b["vol"] else "") if text else (b["vol"] if b else 0))
            w.append(line)
        if not text:
            w.append(["TOTAL"] + [sum(w.cell(r, c).value or 0 for r in range(2, 2 + len(slugs)))
                                  for c in range(2, 2 + len(lang_order))])
            for row in w.iter_rows(min_row=2, min_col=2):
                for c in row:
                    c.number_format = "#,##0"
        style_header(w, {1: 28})
        return w

    pivot("Pivot - all (best)", False)
    pivot("Pivot - local only", True)
    pivot("Best local keyword", True, text=True)

    # By page
    wp = wb.create_sheet("By page")
    wp.append(["Page", "English", "All languages (all variants)", "All languages (local only)", "Best local language"])
    bp = []
    for s in slugs:
        allv = sum((best(l, s, False) or {"vol": 0})["vol"] for l in lang_order)
        loc = {l: (best(l, s, True) or {"vol": 0})["vol"] for l in lang_order}
        nonen = {l: v for l, v in loc.items() if l != "en"}
        bl = max(nonen, key=nonen.get) if nonen and max(nonen.values()) else ""
        bp.append([name[s], (best("en", s, False) or {"vol": 0})["vol"], allv, sum(loc.values()),
                   f"{bl} ({nonen[bl]:,})" if bl else ""])
    for row in sorted(bp, key=lambda x: -x[3]):
        wp.append(row)
    style_header(wp, {1: 28, 5: 22})
    for row in wp.iter_rows(min_row=2, min_col=2, max_col=4):
        for c in row:
            c.number_format = "#,##0"

    # All keywords
    wa = wb.create_sheet("All keywords")
    fields = ["lang", "language", "name", "slug", "variant", "keyword", "vol", "flag",
              "competition", "competition_index", "low_bid", "high_bid"]
    wa.append(["lang", "language", "page", "slug", "variant", "keyword", "avg monthly searches",
               "flag", "competition", "competition index", "low bid", "high bid"])
    order = {l: i for i, l in enumerate(lang_order)}
    for r in sorted(rows, key=lambda r: (order[r["lang"]], slugs.index(r["slug"]), -r["vol"])):
        wa.append([r.get(f) for f in fields])
        if r["flag"]:
            for c in wa[wa.max_row]:
                c.fill = FLAG_FILL
    style_header(wa, {6: 38, 8: 30})
    wa.auto_filter.ref = wa.dimensions
    for row in wa.iter_rows(min_row=2, min_col=7, max_col=7):
        for c in row:
            c.number_format = "#,##0"

    out = OUTPUT_DIR / f"mictest_multilang_MERGED_{datetime.now():%Y%m%d_%H%M%S}.xlsx"
    wb.save(out)
    log.info(f"Saved {len(rows)} keyword rows -> {out}")

    print(f"\n{'#':>2} {'lang':<8}{'primary':>10}{'best(all)':>11}{'best(local)':>12}  top local keyword")
    for i, r in enumerate(sorted(summ, key=lambda x: -x[4]), 1):
        print(f"{i:>2} {r[0]:<8}{r[2]:>10,}{r[3]:>11,}{r[4]:>12,}  {r[6]} {r[7]:,}")
    print("\nBy page (local only):")
    for r in sorted(bp, key=lambda x: -x[3]):
        print(f"  {r[0]:<28}{r[3]:>10,}  all={r[2]:>10,}  best={r[4]}")
    print(f"\nflagged rows: {sum(1 for r in rows if r['flag'])}/{len(rows)}")


if __name__ == "__main__":
    main()
