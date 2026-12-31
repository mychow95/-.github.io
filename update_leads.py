#!/usr/bin/env python3
"""Laboratory-8 daily lead update. Standard library only.

What it does each run:
  1. Reads any new leads from incoming/*.csv (see incoming/template.csv).
  2. Reads the discovery agent's leads.md from incoming/ and merges duplicate research leads.
  2b. Appends new neighbourhoods. A code already on the register is updated, not duplicated.
  3. Re-evaluates EVERY lead with the same rules, so a rule change applies to all.
  4. Re-ranks, records how far each lead moved, and logs the run.
  5. Writes leads.json and leads.csv, and refreshes the snapshot inside leads.html.

Run it:  python3 update_leads.py
"""
import ast, csv, json, math, os, re, shutil, sys
from datetime import datetime
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
STORE = os.path.join(HERE, "leads.json")
CSV_OUT = os.path.join(HERE, "leads.csv")
HTML = os.path.join(HERE, "leads.html")
INCOMING = os.path.join(HERE, "incoming")
SNAPSHOT_ROWS = 200          # rows embedded in leads.html as a fallback
MARK_A, MARK_B = "/*LEADS-SNAPSHOT-START*/", "/*LEADS-SNAPSHOT-END*/"

REQUIRED = ["code", "name", "council", "health_rank", "patients_per_gp"]
OPTIONAL = ["ward", "icb", "deprivation_decile", "gp_percentile", "batch"]


def today():
    return datetime.now(ZoneInfo("Europe/London")).strftime("%Y-%m-%d")


def gp_percentile_estimate(rows, ppg):
    """Estimate the patients-per-GP percentile from leads already on the register.
    Only inside the range we have evidence for. Outside it returns None (needs a real value)."""
    pts = sorted({(r["patients_per_gp"], r["gp_percentile"]) for r in rows
                  if r.get("gp_percentile") is not None and r.get("gp_basis") != "estimated"})
    if len(pts) < 2 or ppg < pts[0][0] or ppg > pts[-1][0]:
        return None
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if x0 <= ppg <= x1:
            return y0 if x1 == x0 else y0 + (y1 - y0) * (ppg - x0) / (x1 - x0)
    return None


def evaluate(row, meta, all_rows):
    """Apply the Lab 8 rules to one neighbourhood. Same rules as the Pipeline master sheet:
    access gap score = sqrt(health need percentile x patients-per-GP percentile) x 100."""
    n = meta["total_rows"]
    hr, ppg = row["health_rank"], row["patients_per_gp"]
    health_pct = 1 - (hr - 1) / n
    if ppg >= meta["ppg_placeholder_min"]:
        row.update(status="excluded", score=None, reason="Patients per GP of 10,000 or more looks like a placeholder")
        return
    gpp = row.get("gp_percentile")
    if gpp is None:
        gpp = gp_percentile_estimate(all_rows, ppg)
        if gpp is None:
            row.update(status="review", score=None, reason="Needs a patients-per-GP percentile to be scored")
            return
        row["gp_percentile"], row["gp_basis"] = round(gpp, 4), "estimated"
    row["score"] = round(100 * math.sqrt(health_pct * gpp), 1)
    ok = hr <= meta["threshold_health_rank"] and gpp >= meta["gp_percentile_min"]
    row["status"] = "priority" if ok else "dropped"
    row["reason"] = "" if ok else "No longer in the worst fifth for health and the top fifth for patients per GP"


def parse_leads_md(path):
    """Read the discovery agent's leads.md. Each '## ...' block is one model result."""
    txt = open(path, encoding="utf-8-sig").read()
    out = []
    for block in re.split(r"(?m)^## ", txt)[1:]:
        head, _, body = block.partition("\n")
        parts = [x.strip() for x in head.split("|")]
        if parts and parts[0].lower().startswith("lead"):
            parts = parts[1:]
        m = re.search(r"\{.*\}", body)
        if len(parts) < 3 or not m:
            continue
        try:
            met = ast.literal_eval(m.group(0))
        except (ValueError, SyntaxError):
            continue
        q = re.search(r"[Qq]uestion(?: number)? (\d+)", body)
        out.append(dict(stamp=parts[0], dataset=parts[1], subgroup=parts[2],
                        question=int(q.group(1)) if q else None, metrics=met))
    return out


def evaluate_research(r):
    """Signal strength from the model result alone. Never a claim that the lead is true."""
    if r["test_auc"] < 0.75:
        r["signal"] = "Weak"
    elif r["patients"] < 300:
        r["signal"] = "Small sample"
    else:
        r["signal"] = "Strong"
    r["status"] = "Unverified"


def add_research(db, found, day):
    rs = db.setdefault("research", [])
    by_key = {(r["dataset"], r["subgroup"]): r for r in rs}
    added = 0
    for f in found:
        met = f["metrics"]
        key = (f["dataset"], f["subgroup"])
        cur = by_key.get(key)
        if cur is None:
            cur = dict(id="R%03d" % (len(rs) + 1), dataset=f["dataset"], subgroup=f["subgroup"],
                       dataset_link="https://www.kaggle.com/datasets/" + f["dataset"],
                       first_stamp=f["stamp"], stamps=[])
            rs.append(cur)
            by_key[key] = cur
            added += 1
        cur.update(patients=met["patients"], positive_rate=round(met["positive_rate"], 4),
                   test_auc=round(met["test_auc"], 4),
                   top_features=[[n, round(v, 4)] for n, v in met.get("top_features", [])])
        if f["question"] and not cur.get("question"):
            cur["question"] = f["question"]
        if f["stamp"] not in cur["stamps"]:
            cur["stamps"].append(f["stamp"])
        cur["first_stamp"] = min(cur["stamps"])
        cur["last_stamp"] = max(cur["stamps"])
        cur["first_seen"] = cur["first_stamp"][:10]
        cur["last_seen"] = cur["last_stamp"][:10]
        cur["seen"] = len(cur["stamps"])
    for r in rs:
        evaluate_research(r)
    rs.sort(key=lambda r: (-r["test_auc"], r["id"]))
    return added


def md_files():
    if not os.path.isdir(INCOMING):
        return []
    return sorted(f for f in os.listdir(INCOMING) if f.lower().endswith(".md") and f.lower() != "readme.md")


OPP_COLS = ["name", "sell", "buyer", "demand", "fit", "ease", "entry", "protection", "speed",
            "why_now", "risk", "evidence_label", "evidence_url", "origin"]


def read_incoming():
    """Returns (neighbourhood rows, opportunity rows, files used). A CSV with a 'demand' column is
    treated as opportunities, anything else as neighbourhood leads."""
    if not os.path.isdir(INCOMING):
        return [], [], []
    files = sorted(f for f in os.listdir(INCOMING) if f.lower().endswith(".csv") and f.lower() != "template.csv"
                   and not f.lower().startswith("template"))
    rows, opps, used = [], [], []
    for f in files:
        with open(os.path.join(INCOMING, f), newline="", encoding="utf-8-sig") as fh:
            rd = csv.DictReader(fh)
            is_opp = "demand" in [h.strip().lower() for h in (rd.fieldnames or [])]
            for i, r in enumerate(rd, start=2):
                r = {k.strip().lower(): (v or "").strip() for k, v in r.items() if k}
                if is_opp:
                    try:
                        for k in ("demand", "fit", "ease", "entry", "protection", "speed"):
                            r[k] = float(r[k])
                            if not 1 <= r[k] <= 5:
                                raise ValueError
                        if not r.get("name"):
                            raise ValueError
                    except (ValueError, KeyError):
                        print(f"  skipped {f} line {i}: opportunity needs a name and six scores from 1 to 5")
                        continue
                    opps.append(r)
                    continue
                miss = [c for c in REQUIRED if not r.get(c)]
                if miss:
                    print(f"  skipped {f} line {i}: missing {', '.join(miss)}")
                    continue
                try:
                    r["health_rank"] = int(float(r["health_rank"]))
                    r["patients_per_gp"] = int(float(r["patients_per_gp"].replace(",", "")))
                    r["deprivation_decile"] = int(float(r["deprivation_decile"])) if r.get("deprivation_decile") else None
                    r["gp_percentile"] = float(r["gp_percentile"]) if r.get("gp_percentile") else None
                except ValueError:
                    print(f"  skipped {f} line {i}: a number could not be read")
                    continue
                r["batch"] = r.get("batch") or f
                rows.append(r)
        used.append(f)
    return rows, opps, used


def add_opportunities(db, incoming, day):
    """Append or update opportunities (matched by name), then re-score and re-rank ALL of them
    with the weights in meta, exactly as the Opportunities tab of the Pipeline master sheet does."""
    ops = db.setdefault("opportunities", [])
    by_name = {o["name"].lower(): o for o in ops}
    added = 0
    for r in incoming:
        scores = dict(demand=r["demand"], fit=r["fit"], ease=r["ease"], entry=r["entry"],
                      protection=r["protection"], speed=r["speed"])
        cur = by_name.get(r["name"].lower())
        if cur is None:
            cur = dict(name=r["name"], added=day)
            ops.append(cur)
            by_name[r["name"].lower()] = cur
            added += 1
        cur.update(scores=scores)
        for k in ("sell", "buyer", "why_now", "risk", "origin"):
            if r.get(k):
                cur[k] = r[k]
        if r.get("evidence_url"):
            cur["evidence"] = [dict(label=r.get("evidence_label") or "Evidence", url=r["evidence_url"])]
    w = db["meta"]["weights"]
    for o in ops:
        o["strength"] = round(sum(w[k] * o["scores"][k] for k in w) * 20)
    ops.sort(key=lambda o: (-o["strength"], o["name"]))
    for i, o in enumerate(ops, start=1):
        o["rank"] = i
    return added


def main():
    with open(STORE, encoding="utf-8") as fh:
        db = json.load(fh)
    meta, rows = db["meta"], db["neighbourhoods"]
    day = today()
    by_code = {r["code"]: r for r in rows}
    incoming, opp_in, used = read_incoming()
    md_used = md_files()
    found = []
    for f in md_used:
        found += parse_leads_md(os.path.join(INCOMING, f))
    r_added = add_research(db, found, day)
    o_added = add_opportunities(db, opp_in, day)
    new_files = list(used) + md_used

    added = updated = 0
    for r in incoming:
        cur = by_code.get(r["code"])
        if cur:
            for k in ("name", "ward", "council", "icb", "health_rank", "deprivation_decile", "patients_per_gp"):
                if r.get(k) not in (None, ""):
                    cur[k] = r[k]
            if r.get("gp_percentile") is not None:
                cur["gp_percentile"], cur["gp_basis"] = r["gp_percentile"], "given"
            elif r["patients_per_gp"] != cur.get("patients_per_gp"):
                cur["gp_percentile"] = None
            updated += 1
        else:
            new = dict(code=r["code"], name=r["name"], ward=r.get("ward", ""), council=r["council"], icb=r.get("icb", ""),
                       health_rank=r["health_rank"], deprivation_decile=r.get("deprivation_decile"),
                       patients_per_gp=r["patients_per_gp"], gp_percentile=r.get("gp_percentile"),
                       gp_basis="given" if r.get("gp_percentile") is not None else None,
                       first_seen=day, src=["S002", "S004"], batch=r["batch"])
            rows.append(new)
            by_code[new["code"]] = new
            added += 1

    # Re-evaluate every lead with the current rules
    for r in rows:
        r["last_scored"] = day
        evaluate(r, meta, rows)

    # Re-rank (priority leads only), keep the last rank to show movement
    ranked = sorted([r for r in rows if r["status"] == "priority"], key=lambda r: (-r["score"], r["code"]))
    last_run_day = meta["runs"][-1]["date"] if meta["runs"] else None
    for r in rows:
        if day != last_run_day or "rank_prev" not in r:
            r["rank_prev"] = r.get("rank")
        r["rank"] = None
    for i, r in enumerate(ranked, start=1):
        r["rank"] = i
    for r in rows:
        r["moved"] = None if (r["rank"] is None or r.get("rank_prev") is None) else r["rank_prev"] - r["rank"]
        r["is_new"] = r["first_seen"] == day and r.get("batch") != "Baseline"

    rows.sort(key=lambda r: (r["rank"] is None, r["rank"] or 0, r["code"]))
    same = next((x for x in meta["runs"] if x["date"] == day), None)
    if same:                      # a second run on the same day adds to that day's entry
        added += same.get("added", 0)
        updated += same.get("updated", 0)
        r_added += same.get("research_added", 0)
        o_added += same.get("opportunities_added", 0)
        used = same.get("files", []) + used
    used = list(used) + md_used
    run = dict(date=day, added=added, updated=updated, research_added=r_added, opportunities_added=o_added, total=len(rows), priority=len(ranked),
               files=used, note="" if used else "No new file. Existing leads re-scored.")
    meta["runs"] = [x for x in meta["runs"] if x["date"] != day] + [run]
    meta["runs"] = meta["runs"][-400:]
    meta["updated"] = day
    db["neighbourhoods"] = rows

    # Council figures come from the pipeline sheet. They are not recounted here, because this
    # register holds only the top-ranked neighbourhoods, not every priority neighbourhood.

    with open(STORE, "w", encoding="utf-8") as fh:
        json.dump(db, fh, ensure_ascii=False, separators=(",", ":"))
    with open(CSV_OUT, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["rank", "code", "neighbourhood", "ward", "council", "icb", "health_rank", "deprivation_decile",
                    "patients_per_gp", "gp_percentile", "gp_percentile_basis", "access_gap_score", "status",
                    "first_seen", "last_scored", "moved", "batch"])
        for r in rows:
            w.writerow([r["rank"], r["code"], r["name"], r["ward"], r["council"], r["icb"], r["health_rank"],
                        r["deprivation_decile"], r["patients_per_gp"], r["gp_percentile"], r.get("gp_basis"),
                        r["score"], r["status"], r["first_seen"], r["last_scored"], r["moved"], r["batch"]])

    with open(os.path.join(HERE, "research-leads.csv"), "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "dataset", "subgroup", "patients", "positive_rate", "test_auc", "top_features", "signal",
                    "status", "first_seen", "last_seen", "times_seen", "dataset_link"])
        for r in db.get("research", []):
            w.writerow([r["id"], r["dataset"], r["subgroup"], r["patients"], r["positive_rate"], r["test_auc"],
                        "; ".join(f"{n} ({v})" for n, v in r["top_features"]), r["signal"], r["status"],
                        r["first_seen"], r["last_seen"], r["seen"], r["dataset_link"]])

    with open(os.path.join(HERE, "opportunities.csv"), "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["rank", "opportunity", "buyer", "strength_out_of_100", "demand", "fit", "ease", "entry",
                    "protection", "speed", "why_now", "risk", "evidence", "origin", "added"])
        for o in db.get("opportunities", []):
            sc = o["scores"]
            w.writerow([o["rank"], o["name"], o.get("buyer", ""), o["strength"], sc["demand"], sc["fit"], sc["ease"],
                        sc["entry"], sc["protection"], sc["speed"], o.get("why_now", ""), o.get("risk", ""),
                        "; ".join(e["url"] for e in o.get("evidence", [])), o.get("origin", ""), o.get("added", "")])
    write_xlsx(db)
    refresh_html(db)

    if new_files and os.path.isdir(INCOMING):
        done = os.path.join(INCOMING, "processed")
        os.makedirs(done, exist_ok=True)
        for f in new_files:
            shutil.move(os.path.join(INCOMING, f), os.path.join(done, f"{day}-{f}"))

    print(f"{day}: {added} neighbourhoods added, {updated} updated, {r_added} research leads added, {o_added} opportunities added, {len(rows)} on register, {len(ranked)} priority.")


def write_xlsx(db):
    """One Excel file with every table, for people who prefer a spreadsheet. Needs openpyxl
    (the GitHub Action installs it). Skipped quietly if it is not available."""
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment
    except ImportError:
        print("  openpyxl not installed: Excel file not refreshed")
        return
    wb = Workbook()
    wb.remove(wb.active)

    def sheet(title, head, rows, widths):
        ws = wb.create_sheet(title)
        ws.append(head)
        for c in ws[1]:
            c.font = Font(bold=True, color="FFFFFF")
            c.fill = PatternFill("solid", fgColor="0B1220")
            c.alignment = Alignment(vertical="center", wrap_text=True)
        for r in rows:
            ws.append(r)
        for i, wd in enumerate(widths, start=1):
            ws.column_dimensions[chr(64 + i)].width = wd
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
        return ws

    sheet("Opportunities", ["Rank", "Opportunity", "Likely buyer", "Strength (out of 100)", "Demand", "Fit", "Ease", "Entry",
                            "Protection", "Speed", "Why now", "Main risk", "Evidence", "Origin"],
          [[o["rank"], o["name"], o.get("buyer", ""), o["strength"], *[o["scores"][k] for k in ("demand", "fit", "ease", "entry", "protection", "speed")],
            o.get("why_now", ""), o.get("risk", ""), "; ".join(e["url"] for e in o.get("evidence", [])), o.get("origin", "")]
           for o in db.get("opportunities", [])], [6, 46, 34, 12, 8, 8, 8, 8, 10, 8, 50, 50, 50, 16])
    sheet("Neighbourhoods", ["Rank", "Code", "Neighbourhood", "Ward", "Council", "ICB", "Health rank (1 is worst of 33,755)",
                             "Deprivation decile", "Patients per GP", "Access gap score", "Status", "First seen", "Last scored", "Change"],
          [[r["rank"], r["code"], r["name"], r["ward"], r["council"], r["icb"], r["health_rank"], r["deprivation_decile"],
            r["patients_per_gp"], r["score"], r["status"], r["first_seen"], r["last_scored"], r["moved"]]
           for r in db["neighbourhoods"]], [6, 12, 30, 20, 26, 32, 14, 12, 12, 12, 11, 12, 12, 8])
    sheet("Councils", ["Code", "Council", "Region", "Neighbourhoods", "Priority neighbourhoods", "Priority share",
                       "Patients per GP (residents)", "Patients per GP (practices)", "Confidence"],
          [[c["code"], c["name"], c["region"], c["neighbourhoods"], c["priority"], c["share"], c["ppg_residents"],
            c["ppg_practices"], c["confidence"]] for c in db["councils"]], [12, 28, 24, 14, 14, 12, 14, 14, 20])
    sheet("Research leads", ["Lead", "Dataset", "Group tested", "Patients", "Positive rate", "Test AUC", "Top clues", "Signal",
                             "Status", "First seen", "Times seen", "Link"],
          [[r["id"], r["dataset"], r["subgroup"], r["patients"], r["positive_rate"], r["test_auc"],
            ", ".join(f[0] for f in r["top_features"]), r["signal"], r["status"], r["first_seen"], r["seen"], r["dataset_link"]]
           for r in db.get("research", [])], [7, 36, 34, 10, 12, 10, 40, 14, 12, 12, 10, 60])
    sheet("Sources", ["ID", "Source", "Publisher", "Category", "Licence", "Can we sell work based on it?", "Status", "Value (1 to 5)", "Link"],
          [[x["id"], x["name"], x["publisher"], x["category"], x["licence"], x["commercial"], x["status"], x["value"], x["link"]]
           for x in db["sources"]], [7, 44, 36, 22, 28, 24, 18, 10, 60])
    wb.save(os.path.join(HERE, "lab8-lead-register.xlsx"))


def refresh_html(db):
    if not os.path.exists(HTML):
        return
    snap = dict(meta=db["meta"], neighbourhoods=db["neighbourhoods"][:SNAPSHOT_ROWS],
                councils=db["councils"], sources=db["sources"], research=db.get("research", []),
                opportunities=db.get("opportunities", []))
    blob = json.dumps(snap, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    with open(HTML, encoding="utf-8") as fh:
        html = fh.read()
    pat = re.compile(re.escape(MARK_A) + r".*?" + re.escape(MARK_B), re.S)
    if not pat.search(html):
        print("  leads.html has no snapshot markers; page not refreshed")
        return
    html = pat.sub(lambda m: MARK_A + "window.LEADS_SNAPSHOT=" + blob + ";" + MARK_B, html)
    with open(HTML, "w", encoding="utf-8") as fh:
        fh.write(html)


if __name__ == "__main__":
    sys.exit(main())
