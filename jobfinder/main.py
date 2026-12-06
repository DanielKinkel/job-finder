"""Daily run: collect -> de-duplicate -> pre-filter -> score new -> save state -> render dashboard -> email."""
import datetime as dt
import json
import os
import re
import sys
import traceback
from pathlib import Path

from . import sources, score, render, notify

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / "data" / "jobs.json"
SOURCES_LOG = ROOT / "data" / "sources.json"
MIN_SCORE = int(os.environ.get("MIN_SCORE", "70"))
MAX_SCORE_PER_RUN = int(os.environ.get("MAX_SCORE_PER_RUN", "150"))
EXPIRE_DAYS = 4

# Titles that are never a fit; dropped before scoring to save cost.
EXCLUDE = re.compile(
    r"\b(Arzt|Ärztin|Fachärzt|Physician|Pflegefach|Pflegehelfer|Krankenpfleg|Notfallsanit|Rettungssanit|"
    r"Apothek|Pharmazeut|PTA\b|MTA\b|MTR|Radiolog|Logopäd|Physiotherap|Ergotherap|Zahnmediz|ZMP|"
    r"Ingenieur|Engineer|Techniker|Mechatron|Elektron|Mechanik|SAP\b|Developer|Entwickler|Programmer|Architect|"
    r"DevOps|Administrator|IT-|Cloud|Software|Data Scientist|Biostatistic|Statistical Programmer|"
    r"Buchhalt|Accountant|Steuer|Tax\b|Finance|Controller|Jurist|Lawyer|Legal Counsel|Rechtsanw|"
    r"Lager|Warehouse|Produktion|Production|Operator|Chemikant|Hausmeister|Reinigung|Küche|Koch\b|"
    r"Fahrer|Driver|Courier|Kurier|Vertrieb|Sales Rep|Pharmaberater|Außendienst|Werkstudent|Ausbildung zum|"
    r"Praktikum Internal|Director|Vice President|Head of|Chief|Leitung des|Amtsarzt|Postdoc|PhD|Doktorand)",
    re.I,
)
STRIP = re.compile(r"\((?:[mwfdxgn]\s*[/|,]?\s*){2,}\)|\b[mwfd]/[mwfd](?:/[mwfdx])*\b|all genders|\*in|:in|_in", re.I)


def norm(s):
    s = STRIP.sub(" ", s or "").lower()
    s = re.sub(r"[^a-zäöüß0-9 ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def key_for(job):
    return (norm(job["title"])[:90] + "|" + norm(job["employer"])[:40]).strip("|")


def today():
    return dt.date.today().isoformat()


def load(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def collect():
    jobs, log = [], {}
    for name, fn in sources.ALL.items():
        try:
            got = fn()
            jobs.extend(got)
            log[name] = {"ok": True, "count": len(got), "error": ""}
            print(f"{name}: {len(got)} postings")
        except Exception as e:  # one broken source must not stop the run
            log[name] = {"ok": False, "count": 0, "error": f"{type(e).__name__}: {e}"[:300]}
            print(f"{name}: FAILED", file=sys.stderr)
            traceback.print_exc()
    return jobs, log


def run():
    state = load(STATE, {})
    first_run = not state
    jobs, log = collect()
    now = today()

    # De-duplicate: same normalised title + employer = one job (locations merged).
    merged = {}
    for j in jobs:
        k = key_for(j)
        if k in merged:
            m = merged[k]
            if j.get("location") and j["location"] not in m["locations"]:
                m["locations"].append(j["location"])
            if j["source"] not in m["sources"]:
                m["sources"].append(j["source"])
            if j.get("hint") == "ph":
                m["hint"] = "ph"
            if j.get("deadline") and not m.get("deadline"):
                m["deadline"] = j["deadline"]
        else:
            merged[k] = {**j, "key": k, "locations": [j["location"]] if j.get("location") else [], "sources": [j["source"]]}

    to_score = []
    by_url = {r.get("url"): kk for kk, r in state.items() if r.get("url")}
    for k, j in merged.items():
        old = state.get(k)
        if old is None and j["url"] in by_url and by_url[j["url"]] != k:
            # Same posting under a new key (e.g. employer name now known): keep its history, re-score it.
            prev = state.pop(by_url[j["url"]])
            old = {kk: v for kk, v in prev.items() if kk in ("first_seen", "status_hint")}
        rec = old or {"first_seen": now, "status_hint": "new"}
        rec.update({
            "title": j["title"], "employer": j["employer"], "url": j["url"],
            "location": ", ".join(j["locations"][:3]) + (f" (+{len(j['locations']) - 3} more)" if len(j["locations"]) > 3 else ""),
            "sources": j["sources"], "hint": j.get("hint", "ph"), "deadline": j.get("deadline", rec.get("deadline", "")),
            "last_seen": now, "active": True,
        })
        excluded = bool(EXCLUDE.search(j["title"])) and not j.get("page_hash")
        rec["excluded"] = excluded
        if j.get("page_hash"):
            changed = old is not None and old.get("page_hash") != j["page_hash"]
            rec["page_hash"] = j["page_hash"]
            if changed:
                rec["first_seen"] = now  # surface it as new
                rec.pop("score", None)
        if not excluded and "score" not in rec:
            to_score.append({**j, "key": k})
        state[k] = rec

    # Expire postings not seen for a few days.
    for k, rec in state.items():
        if rec.get("last_seen", now) < (dt.date.today() - dt.timedelta(days=EXPIRE_DAYS)).isoformat():
            rec["active"] = False

    # Score new ones (capped per run; the rest are picked up next day).
    to_score.sort(key=lambda j: 0 if j.get("hint") == "ph" else 1)
    profile = (ROOT / "profile.md").read_text(encoding="utf-8")
    results = score.score(to_score[:MAX_SCORE_PER_RUN], profile)
    new_hits = []
    for k, r in results.items():
        if k not in state:
            continue
        state[k].update({"score": r["score"], "track": r["track"], "german": r["german"], "reason": r["reason"], "scored_on": now})
        if r["score"] >= MIN_SCORE and r["track"] != "none" and state[k].get("first_seen") == now:
            new_hits.append(state[k])

    STATE.parent.mkdir(exist_ok=True)
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    SOURCES_LOG.write_text(json.dumps({"run": dt.datetime.now(dt.timezone.utc).isoformat(timespec="minutes"), "sources": log,
                                       "scored_this_run": len(results), "waiting_for_score": max(0, len(to_score) - len(results))},
                                      ensure_ascii=False, indent=1), encoding="utf-8")

    render.render(state, load(SOURCES_LOG, {}), ROOT / "site" / "index.html")

    new_hits.sort(key=lambda r: -r["score"])
    if first_run:
        print(f"First run: {len(new_hits)} matches found, not emailing (baseline).")
    elif os.environ.get("SKIP_EMAIL") == "true":
        print(f"Email skipped for this run ({len(new_hits)} matches).")
    elif new_hits:
        try:
            notify.send(new_hits)
        except Exception as e:  # keep scores and dashboard even if email fails; workflow flags it at the end
            print(f"EMAIL FAILED: {e}")
            (ROOT / "email_failed.txt").write_text(str(e), encoding="utf-8")
    else:
        print("No new matches above threshold today.")


if __name__ == "__main__":
    run()
