#!/usr/bin/env python3
"""
Build bursaMY/dashboard/data.json from the CSVs written by bursa_notifier.py.

The historical CSV has two layouts (both are handled here):
  * PDF era  (Jan 2020 - Nov 2025): one row per company with market, stage ticks,
    trading status and the list "as of" date in the `Status` column.
  * HTML era (Apr 2026 onward)    : rows were appended with shifted columns:
    run date | list-updated date | company | type (PN17 / GN3).

Output is one JSON document that the static dashboard (dashboard/index.html)
reads. Pure standard library - no pandas needed.
"""
import csv
import json
import os
import re
import sys
from collections import Counter, OrderedDict, defaultdict
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).parent
HIST = ROOT / "pn17_gn3_historical.csv"
SUMMARY = ROOT / "summary-reportPN17.csv"
OUT = ROOT / "dashboard" / "data.json"

ISO = re.compile(r"^\d{4}-\d{2}-\d{2}$")
DATE_RE = re.compile(r"(?<![\w])(\d{1,2})\s+([A-Z][a-z]+)\s+(\d{4})")
STAGE_COLS = [
    "Pending submission to authorities",
    "Submitted, pending authorities’ approval",
    "Approval obtained, pending implementation",
    "Implemented, pending compliance with Paragraph 5.2(c) of PN17",
]
# Bursa used four stage columns in the PDF lists (to Nov 2025) and three since 2026.
# Both are put on the three-stage scale: the old "approval obtained, pending implementation"
# and "implemented, pending compliance" stages both fold into stage 3.
STAGE_LABELS = [
    "Pending submission of regularisation plan",
    "Regularisation plan under review",
    "Plan approved, pending upliftment",
]
PDF_STAGE_TO_SCALE = {1: 1, 2: 2, 3: 3, 4: 3}
STAGE_KEYS = [
    ("pending submission", 1),
    ("under authorities", 2), ("review", 2), ("submitted", 2),
    ("approved by authorities", 3), ("approval obtained", 3), ("implemented", 3), ("upliftment", 3),
]
GAP_DAYS = 75  # snapshots further apart than this => event date is a range
GAP_FILE = ROOT / "gap_events.json"


# ── helpers ───────────────────────────────────────────────────────────────────
def clean(s) -> str:
    return re.sub(r"\s+", " ", (s or "")).strip()


def parse_date(s):
    m = DATE_RE.search(clean(s))
    if not m:
        return None
    for fmt in ("%d %B %Y", "%d %b %Y"):
        try:
            return datetime.strptime(" ".join(m.groups()), fmt).date()
        except ValueError:
            pass
    return None


def stage_no(label: str):
    low = clean(label).lower()
    return next((n for key, n in STAGE_KEYS if key in low), None)


def norm(name: str) -> str:
    n = clean(name).lower().replace("’", "").replace("'", "")
    n = re.sub(r"\bbhd\b", "berhad", n)
    n = re.sub(r"[^a-z0-9 ]", " ", n)
    return re.sub(r"\s+", " ", n).strip()


def strip_parens(name: str) -> str:
    return clean(re.sub(r"\(.*?\)", "", clean(name)))


def iso(d):
    return d.isoformat() if d else None


# ── load ──────────────────────────────────────────────────────────────────────
def load_rows():
    with open(HIST, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def load_summary():
    by_file, by_date = {}, {}
    with open(SUMMARY, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            d = parse_date(r["Report Date"])
            by_file[clean(r.get("Source File"))] = r
            if d:
                by_date[d] = r
    return by_file, by_date


def pct_float(s):
    try:
        return float(str(s).replace("%", ""))
    except (TypeError, ValueError):
        return None


def to_int(s):
    try:
        return int(str(s).replace(",", ""))
    except (TypeError, ValueError):
        return None


def build_snapshots(rows, sum_file, sum_date):
    """Return OrderedDict date -> {'entries': [...], 'src': ..., 'summary': row|None}."""
    snaps = {}

    # PDF era: group by source file, as-of date = most common parsed `Status` date
    pdf_groups = OrderedDict()
    html_rows = []
    for r in rows:
        if ISO.match(r[""] or ""):
            html_rows.append(r)
        else:
            pdf_groups.setdefault(clean(r["Source File"]), []).append(r)

    for sf, rs in pdf_groups.items():
        dates = Counter(
            parse_date(r["Status"])
            for r in rs
            if clean(r["Status"])
            and not clean(r["Status"]).startswith(("Announcement", "Hyperlink", "Note", "October"))
        )
        dates.pop(None, None)
        if not dates:
            continue
        asof = dates.most_common(1)[0][0]
        entries = []
        for r in rs:
            name, market = clean(r["Company name"]), clean(r["Market"])
            if not name or not market:
                continue  # continuation / note lines from the PDF parse
            stage = next((i + 1 for i, c in enumerate(STAGE_COLS) if clean(r.get(c))), None)
            stage = PDF_STAGE_TO_SCALE.get(stage)
            entries.append(
                {
                    "name": name,
                    "type": "PN17" if "PN17" in market.upper() else "GN3",
                    "stage": stage,
                    "stage_label": STAGE_LABELS[stage - 1] if stage else None,
                    "trading": clean(r["Trading status of listed securities"]) or None,
                }
            )
        snaps[asof] = {"entries": entries, "src": "pdf", "summary": sum_file.get(sf), "file": sf}

    # HTML era: run date | list-updated date | company | type
    by_list = defaultdict(list)
    for r in html_rows:
        asof = parse_date(r["Company name"])
        name, typ = clean(r["Market"]), clean(r["Pending submission to authorities"]).upper()
        if asof and name and typ in ("PN17", "GN3"):
            by_list[asof].append((r[""], name, typ, r.get("Stage") or "", r.get("Trading") or ""))
    for asof, items in by_list.items():
        latest_run = max(i[0] for i in items)  # if a list date was scraped twice, keep the latest run
        items = [i for i in items if i[0] == latest_run]
        run = datetime.strptime(latest_run, "%Y-%m-%d").date()
        snaps[asof] = {
            "entries": [
                {
                    "name": n,
                    "type": t,
                    "stage": stage_no(st),
                    "stage_label": (STAGE_LABELS[stage_no(st) - 1] if stage_no(st) else clean(st)) or None,
                    "trading": clean(tr) or None,
                }
                for _, n, t, st, tr in items
            ],
            "src": "html",
            "summary": sum_date.get(run),
        }
    return OrderedDict(sorted(snaps.items()))


def build_aliases(snaps):
    """'X (formerly known as Y)' => key(Y) maps to key(X)."""
    alias = {}
    pat = re.compile(r"^(.*?)\s*\(formerly known as (.*?)\)\s*$", re.I)
    for s in snaps.values():
        for e in s["entries"]:
            m = pat.match(clean(e["name"]))
            if m:
                alias[norm(m.group(2))] = norm(m.group(1))
    # resolve chains
    for k in list(alias):
        seen = {k}
        while alias[k] in alias and alias[k] not in seen:
            seen.add(alias[k])
            alias[k] = alias[alias[k]]
    return alias


def add_reconstructed(snaps, gap_events, key_of):
    """Insert snapshots inside gaps longer than GAP_DAYS by applying the dated, sourced entries and
    exits in gap_events.json to the earlier list. This is done only when those changes turn the
    earlier official list into the later one *exactly*; otherwise the gap is left as it was, so a
    missing or wrong event can never invent a company list. Inserted snapshots have src
    "reconstructed" and no Bursa summary row. An exit keeps the stage / trading status last known
    for that company; an entry carries no stage (it is not known for that date).

    A change dated on the later list's own date is applied when it fits, but needs no point of its
    own, since that list already shows it. Companies that joined and left inside one gap are not
    visible in either list, so a reconstructed count is a lower bound for those years.

    Returns (snapshots, [(gap_start, gap_end, n_inserted)])."""
    out, notes = list(snaps[:1]), []
    for a, b in zip(snaps, snaps[1:]):
        if (b["date"] - a["date"]).days > GAP_DAYS:
            lo, hi = a["date"].isoformat(), b["date"].isoformat()
            evs = sorted((g for g in gap_events if lo < g["date"] <= hi), key=lambda g: g["date"])
            members, steps, ok = dict(a["members"]), [], bool(evs)
            for i, g in enumerate(evs):
                k = key_of(g["company"])
                if g["kind"] == "exited" and k in members:
                    del members[k]
                elif g["kind"] == "entered" and k not in members and k in b["members"]:
                    members[k] = {**b["members"][k], "stage": None, "stage_label": None, "trading": None}
                elif g["date"] == hi:
                    continue  # already shown by the later list; the final check below still has to pass
                else:
                    ok = False
                    break
                if g["date"] < hi and (i + 1 == len(evs) or evs[i + 1]["date"] != g["date"]):
                    steps.append((g["date"], dict(members)))
            if ok and steps and set(members) == set(b["members"]):
                out += [{"date": date.fromisoformat(d), "members": m, "src": "reconstructed", "summary": None}
                        for d, m in steps]
                notes.append((a["date"], b["date"], len(steps)))
        out.append(b)
    return out, notes


# ── main ──────────────────────────────────────────────────────────────────────
def main():
    rows = load_rows()
    sum_file, sum_date = load_summary()
    snaps = build_snapshots(rows, sum_file, sum_date)
    alias = build_aliases(snaps)

    def key_of(name):
        k = norm(strip_parens(name))
        return alias.get(k, k)

    # per-snapshot normalised membership, deduped by company key
    snap_list = []  # [{date, members: {key: entry}, ...}]
    display = {}    # key -> most recent display name
    for d, s in snaps.items():
        members = {}
        for e in s["entries"]:
            k = key_of(e["name"])
            members[k] = e
            display[k] = strip_parens(e["name"])
        snap_list.append({"date": d, "members": members, "src": s["src"], "summary": s["summary"]})

    gap_data = json.loads(GAP_FILE.read_text(encoding="utf-8")) if GAP_FILE.exists() else {"events": []}
    official = snap_list  # published Bursa lists only
    snap_list, recon_gaps = add_reconstructed(official, gap_data.get("events", []), key_of)
    recon_dates = {iso(s["date"]) for s in snap_list if s["src"] == "reconstructed"}

    warnings = []

    # ── series ──
    series = []
    for i, s in enumerate(snap_list):
        pn17 = sum(1 for e in s["members"].values() if e["type"] == "PN17")
        gn3 = len(s["members"]) - pn17
        sm = s["summary"]
        total_listed = to_int(sm["Total_Listed_Companies"]) if sm else None
        pct = pct_float(sm["Percentage_of_Total"]) if sm else None
        if sm and to_int(sm["PN17_GN3_Count"]) not in (None, len(s["members"])):
            warnings.append(
                f"{s['date']}: scraped {len(s['members'])} companies but Bursa summary says "
                f"{to_int(sm['PN17_GN3_Count'])} (parsing quirk in source)"
            )
        row = {
            "date": iso(s["date"]),
            "pn17": pn17,
            "gn3": gn3,
            "total": pn17 + gn3,
            "listed": total_listed,
            "pct": pct,
        }
        if s["src"] == "reconstructed":
            row["reconstructed"] = True
        series.append(row)

    # ── events between consecutive snapshots ──
    events = []
    for a, b in zip(snap_list, snap_list[1:]):
        gap = (b["date"] - a["date"]).days
        ka, kb = set(a["members"]), set(b["members"])
        for k in sorted(kb - ka):
            events.append((b["date"], a["date"], gap, "entered", k, b["members"][k]["type"]))
        for k in sorted(ka - kb):
            events.append((b["date"], a["date"], gap, "exited", k, a["members"][k]["type"]))
    events_json = [
        {
            "date": iso(d),
            "from": iso(prev),
            "gap_days": gap,
            "approx": gap > GAP_DAYS,
            "kind": kind,
            "company": display[k],
            "type": typ,
        }
        for d, prev, gap, kind, k, typ in events
    ]
    # Resolve range-dated events using sourced facts (gap_events.json; not official list data)
    gap_stage_changes = {}
    if GAP_FILE.exists():
        known = {(g["company"], g["kind"]): g for g in gap_data["events"]}
        for sc in gap_data.get("stage_changes", []):
            gap_stage_changes.setdefault(sc["company"], []).append(sc)
        for e in events_json:
            g = known.get((e["company"], e["kind"]))
            if g and e["approx"] and e["from"] < g["date"] <= e["date"]:
                e.update(date=g["date"], approx=False, sourced=True, note=g["how"], source=g["source"])
            elif g and e["date"] == g["date"]:  # dated by a reconstructed snapshot, or by a list that shows the same day
                e.update(sourced=True, note=g["how"], source=g["source"])
    events_json.sort(key=lambda e: (e["date"], e["company"]), reverse=True)

    # entries / exits per calendar year (year the change was observed)
    # Only changes seen between regular snapshots (gap <= GAP_DAYS) are dated precisely;
    # changes detected across long gaps are counted separately as "approx".
    yearly = defaultdict(lambda: {"entered": 0, "exited": 0, "approx": 0})
    for e in events_json:
        if e["approx"]:
            yearly[e["date"][:4]]["approx"] += 1
        else:
            yearly[e["date"][:4]][e["kind"]] += 1
    yearly_json = [{"year": y, **v} for y, v in sorted(yearly.items())]

    # ── companies ──
    latest = official[-1]
    first_date = official[0]["date"]
    companies = []
    all_keys = set().union(*(set(s["members"]) for s in official))
    for k in all_keys:
        present = [k in s["members"] for s in official]
        n_present = sum(present)
        in_now = present[-1]
        # start of the run that ends at the last snapshot the company appeared in
        last_i = max(i for i, p in enumerate(present) if p)
        start_i = last_i
        while start_i > 0 and present[start_i - 1]:
            start_i -= 1
        since = official[start_i]["date"]
        end = latest["date"] if in_now else official[last_i]["date"]
        last_entry = official[last_i]["members"][k]
        # latest snapshot that carried a stage, and (separately) a trading status
        stage = stage_label = trading = stage_asof = trading_asof = None
        for i in range(last_i, -1, -1):
            m = official[i]["members"].get(k)
            if not m:
                continue
            if stage_label is None and m.get("stage_label"):
                stage, stage_label, stage_asof = m["stage"], m["stage_label"], official[i]["date"]
            if trading is None and m.get("trading"):
                trading, trading_asof = m["trading"], official[i]["date"]
            if stage_label and trading:
                break
        # a sourced stage change newer than the last scraped stage supersedes it
        for sc in sorted(gap_stage_changes.get(display[k], []), key=lambda x: x["date"]):
            if stage_asof is None or sc["date"] > iso(stage_asof):
                stage = sc["to_stage"]
                stage_label = STAGE_LABELS[stage - 1]
                stage_asof = date.fromisoformat(sc["date"])
        companies.append(
            {
                "name": display[k],
                "type": last_entry["type"],
                "current": in_now,
                "since": iso(since),
                "since_censored": start_i == 0,  # already listed at first snapshot => "at least"
                "last_seen": iso(official[last_i]["date"]),
                "tenure_days": (end - since).days,
                "snapshots": n_present,
                "stage": stage,
                "stage_label": stage_label,
                "stage_asof": iso(stage_asof),
                "trading": trading,
                "trading_asof": iso(trading_asof),
                "stage_changes": gap_stage_changes.get(display[k], []),
            }
        )
    companies.sort(key=lambda c: (not c["current"], -c["tenure_days"], c["name"]))

    # ── KPIs / insights ──
    published = [x for x in series if not x.get("reconstructed")]
    cur, prev = published[-1], published[-2] if len(published) > 1 else None
    year_ago = None
    target = latest["date"].toordinal() - 365
    cands = [s for s in published if datetime.strptime(s["date"], "%Y-%m-%d").toordinal() <= target + 60]
    if cands:
        year_ago = min(cands, key=lambda s: abs(datetime.strptime(s["date"], "%Y-%m-%d").toordinal() - target))

    def fmt(d):
        d = datetime.strptime(d, "%Y-%m-%d").date() if isinstance(d, str) else d
        return f"{d.day} {d.strftime('%b %Y')}"

    insights = []
    if prev:
        d = cur["total"] - prev["total"]
        delta = " (unchanged since the previous update)" if d == 0 else f" ({d:+d} since the previous update)"
    else:
        delta = ""
    insights.append(
        f"{cur['total']} companies on the list as of {fmt(cur['date'])}: "
        f"{cur['pn17']} PN17 and {cur['gn3']} GN3{delta}."
    )
    if year_ago and year_ago["date"] != cur["date"]:
        insights.append(
            f"A year earlier ({fmt(year_ago['date'])}) there were {year_ago['total']}, "
            f"a net change of {cur['total'] - year_ago['total']:+d}.".replace("-", "\u2212")
        )
    def names(xs, n=3):
        return ", ".join(xs[:n]) + (f" and {len(xs) - n} more" if len(xs) > n else "")

    recent = [e for e in events_json if e["date"] >= iso(date.fromordinal(latest["date"].toordinal() - 120))]
    ex = [e["company"] for e in recent if e["kind"] == "exited"]
    en = [e["company"] for e in recent if e["kind"] == "entered"]
    if ex:
        insights.append(f"{len(ex)} left the list in the last 4 months: {names(ex)}.")
    if en:
        insights.append(f"{len(en)} joined in the last 4 months: {names(en)}.")
    curr = [c for c in companies if c["current"]]
    if curr:
        longest = max(curr, key=lambda c: c["tenure_days"])
        yrs = longest["tenure_days"] / 365.25
        insights.append(
            f"Longest on the list: {longest['name']} — {'at least ' if longest['since_censored'] else ''}"
            f"{yrs:.1f} years (since {fmt(longest['since'])})."
        )
    # biggest data gap
    gaps = [(b["date"] - a["date"]).days for a, b in zip(official, official[1:])]
    recon_by_gap = {(x, y): n for x, y, n in recon_gaps}
    recent_gaps = [(i, g) for i, g in enumerate(gaps) if g > 120]
    for i, g in recent_gaps:
        start, end = official[i]["date"], official[i + 1]["date"]
        n = recon_by_gap.get((start, end))
        if n:
            warnings.append(
                f"No published Bursa list between {fmt(start)} and {fmt(end)} ({g} days). The {n} points in "
                f"between are reconstructed from dated news and company filings (gap_events.json), not Bursa data."
            )
        else:
            warnings.append(
                f"No snapshots between {fmt(start)} and {fmt(end)} "
                f"({g} days) - changes in that window are shown as date ranges."
            )

    # Freshness: the workflow passes the scrape outcome (success / failure). When the scrape
    # failed the CSVs are unchanged, so keep the previous "last success" time and let the
    # dashboard say so instead of looking fresh.
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    status = (os.environ.get("SCRAPE_OUTCOME") or "unknown").lower()
    last_success = now_iso
    if status == "failure":
        try:
            last_success = json.loads(OUT.read_text(encoding="utf-8")).get("last_success_at")
        except (OSError, ValueError):
            last_success = None

    latest_members = list(latest["members"].values())
    with_stage = sum(1 for e in latest_members if e.get("stage_label"))
    with_trading = sum(1 for e in latest_members if e.get("trading"))
    if latest_members and (with_stage < len(latest_members) or with_trading < len(latest_members)):
        warnings.append(
            f"Latest list ({fmt(latest['date'])}): stage known for {with_stage}/{len(latest_members)} companies, "
            f"trading status for {with_trading}/{len(latest_members)}; missing values show the last known one."
        )

    out = {
        "generated_at": now_iso,
        "last_check": {"at": now_iso, "status": status},
        "last_success_at": last_success,
        "source": "Bursa Malaysia - PN17 and GN3 companies (listing directory)",
        "first_snapshot": iso(first_date),
        "latest_snapshot": iso(latest["date"]),
        "n_snapshots": len(official),
        "n_reconstructed": len(snap_list) - len(official),
        "kpi": {
            "current": cur,
            "previous": prev,
            "year_ago": year_ago,
        },
        "insights": insights,
        "series": series,
        "snapshots": [
            {
                "date": iso(sn["date"]),
                "source": sn["src"],
                "companies": [
                    {"name": display[k], "type": e["type"], "stage": e["stage"], "stage_label": e.get("stage_label"), "trading": e["trading"]}
                    for k, e in sorted(sn["members"].items(), key=lambda kv: display[kv[0]])
                ],
            }
            for sn in snap_list
        ],
        "yearly": yearly_json,
        "events": events_json,
        "companies": companies,
        "stage_labels": STAGE_LABELS,
        "data_quality": warnings,
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"[dashboard] {len(official)} snapshots (+{len(snap_list) - len(official)} reconstructed), {len(companies)} companies "
          f"({len(curr)} current), {len(events_json)} events -> {OUT.relative_to(ROOT.parent)}")
    for w in warnings:
        print(f"[dashboard] note: {w}", file=sys.stderr)


if __name__ == "__main__":
    main()
