"""Writes the dashboard: template/dashboard.html with the data embedded as JSON."""
import datetime as dt
import json
import os
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Sources the daily run cannot read (JavaScript-only or login), shown so nobody assumes they are covered.
NOT_AUTOMATED = [
    ["IQVIA", "Not automated: the site loads jobs only through JavaScript. Check jobs.iqvia.com now and then."],
    ["WHO", "Not automated: the WHO careers site needs a browser. Check careers.who.int (Bonn) now and then."],
    ["GIZ", "Not automated: the portal needs a browser. GIZ currently posts almost only internships; a free 'Job Abo' on jobs.giz.de sends alerts."],
    ["Global Health Hub", "Not automated: needs a login."],
    ["EMBL, J&J, Bayer (Workday)", "Tried daily, but Workday often blocks GitHub's servers. If the sources table shows it failed, check embl.org/jobs, jnj.com/careers and career.bayer.com directly."],
]


APPS = ROOT / "applications"


def _docs(key, out_path):
    """Copy a job's tailored files into the site and return their links (only when PUBLISH_DOCS=true)."""
    if os.environ.get("PUBLISH_DOCS", "").lower() != "true":
        return None
    import hashlib
    folder = APPS / hashlib.sha1(key.encode()).hexdigest()[:10]
    meta_path = folder / "meta.json"
    if not meta_path.exists():
        return None
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    dest = out_path.parent / "apps" / folder.name
    dest.mkdir(parents=True, exist_ok=True)
    for name in meta["files"]:
        shutil.copy2(folder / name, dest / name)
    rv = meta.get("review", {})
    return {"files": [f"apps/{folder.name}/{n}" for n in meta["files"]], "lang": meta.get("language", ""),
            "fit": rv.get("fit_summary", ""), "gaps": rv.get("requirements_not_met", []), "check": rv.get("please_check", [])}


def render(state, sources_log, out_path):
    rows = []
    for k, r in state.items():
        if not r.get("active") or r.get("excluded") or "score" not in r or r.get("track") == "none":
            continue
        rows.append({
            "id": k, "title": r["title"], "emp": r["employer"], "loc": r.get("location", ""),
            "url": r["url"], "src": ", ".join(r.get("sources", [])), "s": r["score"], "t": r.get("track", "ph"),
            "de": r.get("german", "mittel"), "why": r.get("reason", ""), "first": r.get("first_seen", ""),
            "deadline": r.get("deadline", ""), "docs": _docs(k, out_path),
        })
    rows.sort(key=lambda x: -x["s"])
    payload = {
        "jobs": rows,
        "generated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="minutes"),
        "screened": sum(1 for r in state.values() if r.get("active")),
        "waiting": sources_log.get("waiting_for_score", 0),
        "sources": [[name, v["ok"], v["count"], v["error"]] for name, v in sources_log.get("sources", {}).items()],
        "manual": NOT_AUTOMATED,
    }
    html = (ROOT / "template" / "dashboard.html").read_text(encoding="utf-8")
    data = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html.replace("/*__DATA__*/null", data), encoding="utf-8")
    print(f"Dashboard written: {len(rows)} jobs")


if __name__ == "__main__":
    render(json.loads((ROOT / "data" / "jobs.json").read_text(encoding="utf-8")),
           json.loads((ROOT / "data" / "sources.json").read_text(encoding="utf-8")), ROOT / "site" / "index.html")
