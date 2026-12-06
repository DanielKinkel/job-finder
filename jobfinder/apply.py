"""Tailored CV and cover letter for every strong match.

For each active job with score >= MIN_SCORE that has no documents yet:
  1. fetch the full job description,
  2. ask Claude to select and phrase facts from applicant/master.json for that description
     (it may not add facts: roles, employers, dates and contact details always come from master.json),
  3. render an ATS-friendly .docx CV and letter, and convert both to PDF with LibreOffice when available.
Output goes to applications/<app_id>/ (committed, so each job is generated once).

Run as `python -m jobfinder.apply` (after jobfinder.main), or `--pending` to print how many jobs need documents.
"""
import base64
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import anthropic
from bs4 import BeautifulSoup

from .sources import _get, _clean

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / "data" / "jobs.json"
MASTER = ROOT / "applicant" / "master.json"
OUT = ROOT / "applications"
MODEL = os.environ.get("CLAUDE_MODEL", "claude-opus-5-5")
MIN_SCORE = int(os.environ.get("MIN_SCORE", "70") or 70)
MAX_PER_RUN = int(os.environ.get("MAX_APPLICATIONS_PER_RUN", "8") or 8)


def app_id(key):
    return hashlib.sha1(key.encode()).hexdigest()[:10]


def _norm(s):
    from .main import norm
    return norm(s)


def pending(state):
    out, seen = [], []
    done = [(_norm(r["title"]), _norm(r.get("employer"))) for k, r in state.items() if (OUT / app_id(k) / "meta.json").exists()]
    for k, r in sorted(state.items(), key=lambda kr: -kr[1].get("score", 0)):
        if r.get("active") and not r.get("excluded") and r.get("score", 0) >= MIN_SCORE and r.get("track") in ("ph", "ub") \
                and not r.get("page_hash") and not (OUT / app_id(k) / "meta.json").exists():
            t, e = _norm(r["title"]), _norm(r.get("employer"))
            # Same job listed on two portals with differently written employer names: tailor it once.
            if any(t == t2 and e and e2 and (e in e2 or e2 in e) for t2, e2 in done + seen):
                continue
            seen.append((t, e))
            out.append((k, r))
    out.sort(key=lambda kr: -kr[1]["score"])
    return out


# ---------------------------------------------------------------- job description
def fetch_description(rec):
    url = rec["url"]
    m = re.search(r"arbeitsagentur\.de/jobsuche/jobdetail/(.+)$", url)
    if m:
        ref = base64.b64encode(m.group(1).encode()).decode()
        r = _get(f"https://rest.arbeitsagentur.de/jobboerse/jobsuche-service/pc/v4/jobdetails/{ref}",
                 headers={"X-API-Key": "jobboerse-jobsuche", "Accept": "application/json"})
        d = r.json()
        parts = [d.get("stellenangebotsTitel", ""), d.get("firma", ""), d.get("stellenangebotsBeschreibung", "")]
        locs = d.get("stellenlokationen") or []
        if locs:
            a = locs[0].get("adresse") or {}
            parts.append("Arbeitsort / employer address: " + ", ".join(
                x for x in [f"{a.get('strasse', '')} {a.get('hausnummer', '')}".strip(), f"{a.get('plz', '')} {a.get('ort', '')}".strip()] if x))
        text = "\n\n".join(p for p in parts if p)
        if len(d.get("stellenangebotsBeschreibung", "")) > 300:
            return text
        # Short teaser only: follow the employer's own posting if there is one.
        if d.get("externeURL"):
            try:
                return text + "\n\n" + _page_text(d["externeURL"])
            except Exception as e:
                print("external posting not readable:", e)
        return text
    return _page_text(url)


def _page_text(url):
    soup = BeautifulSoup(_get(url).text, "html.parser")
    for t in soup(["script", "style", "nav", "footer", "header", "noscript", "form"]):
        t.decompose()
    main = soup.select_one("main, article, #content, .content") or soup.body or soup
    return _clean(main.get_text(" "))[:15000]


# ---------------------------------------------------------------- Claude
SCHEMA = {
    "type": "object",
    "properties": {
        "language": {"type": "string", "enum": ["de", "en"]},
        "employer_name": {"type": "string"},
        "employer_address_lines": {"type": "array", "items": {"type": "string"}},
        "contact_person": {"type": "string"},
        "job_reference": {"type": "string"},
        "cv": {
            "type": "object",
            "properties": {
                "headline": {"type": "string"},
                "summary": {"type": "string"},
                "competencies": {"type": "array", "items": {"type": "string"}},
                "experience": {"type": "array", "items": {
                    "type": "object",
                    "properties": {"id": {"type": "string"}, "bullets": {"type": "array", "items": {"type": "string"}}},
                    "required": ["id", "bullets"], "additionalProperties": False}},
                "volunteer": {"type": "array", "items": {
                    "type": "object",
                    "properties": {"id": {"type": "string"}, "bullets": {"type": "array", "items": {"type": "string"}}},
                    "required": ["id", "bullets"], "additionalProperties": False}},
                "volunteer_first": {"type": "boolean"},
            },
            "required": ["headline", "summary", "competencies", "experience", "volunteer", "volunteer_first"],
            "additionalProperties": False,
        },
        "letter": {
            "type": "object",
            "properties": {
                "subject": {"type": "string"},
                "salutation": {"type": "string"},
                "paragraphs": {"type": "array", "items": {"type": "string"}},
                "closing": {"type": "string"},
            },
            "required": ["subject", "salutation", "paragraphs", "closing"],
            "additionalProperties": False,
        },
        "review": {
            "type": "object",
            "properties": {
                "fit_summary": {"type": "string"},
                "keywords_mirrored": {"type": "array", "items": {"type": "string"}},
                "requirements_not_met": {"type": "array", "items": {"type": "string"}},
                "please_check": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["fit_summary", "keywords_mirrored", "requirements_not_met", "please_check"],
            "additionalProperties": False,
        },
    },
    "required": ["language", "employer_name", "employer_address_lines", "contact_person", "job_reference", "cv", "letter", "review"],
    "additionalProperties": False,
}

INSTRUCTIONS = """You tailor one applicant's CV and cover letter to one specific job description.
The applicant's facts are in MASTER (JSON). The job description is in JOB.

Hard rules (truthfulness):
- Use only facts from MASTER. Never invent employers, titles, dates, numbers, tools, certificates, licences,
  languages or degrees, and never add frequencies, durations or intensity words that MASTER does not support
  (e.g. "daily", "for years", "extensive"). You may rephrase, reorder, merge, shorten and translate facts, and choose which to show.
- State German exactly at the level given in MASTER languages; never higher. Do not claim a qualification the job requires but MASTER lacks
  (e.g. staatlich anerkannte Erzieherin, Approbation, systemische Ausbildung); list it under review.requirements_not_met.
- experience must contain every MASTER experience id exactly once, in MASTER order, each with 2-5 bullets.
  volunteer must contain every MASTER volunteer id. Set volunteer_first true only if the volunteer role is clearly
  the most relevant evidence for this job (e.g. German community health work).

Language:
- language = the language of the job description. German posting: write CV and letter in natural, correct,
  professional German (as a native German HR writer would), using the posting's own terms. English posting: English.
- Mirror the posting's form of address in the letter (Sie or du). Use gender-inclusive forms the way the posting does.

Screening software (ATS) and human readers:
- Mirror the exact key terms and phrases from the job description wherever MASTER truthfully supports them,
  including both the full term and the acronym once (e.g. "Betriebliches Gesundheitsmanagement (BGM)").
  Put the most important terms in the headline, summary, competencies and first bullet of each role.
- headline: the target role phrased like the posting's job title family, truthful (e.g. "Public Health (MPH) |
  Gesundheitskoordination und Prävention"). No job title she never held as a claim of past employment.
- summary: 3-4 sentences, max ~80 words, first sentence answers "why her for this role"; mention native English,
  her German level from MASTER and the 2025 relocation to Germany in one natural clause. Write it without "I"/"ich" (implicit first
  person, as usual in CVs; German: Nominalstil or verbs without pronoun).
- competencies: 8-10 short noun phrases drawn from the posting's requirements that MASTER supports.
- bullets: start with a strong verb, lead with the result or scope, keep numbers from MASTER, max ~30 words each.
- No tables, no columns, no graphics: the renderer handles layout.

Cover letter:
- 250-380 words in 4-5 paragraphs; must fit one page with the letter head.
- Opening: name the exact position (and reference number if given) and one concrete reason this employer/role
  fits her, drawn from the posting. No clichés ("I am excited to apply", "aligns perfectly", "passionate",
  "hiermit bewerbe ich mich").
- Middle: 2 paragraphs mapping the 2-3 most important requirements to specific evidence from MASTER.
- If the posting expects strong German, state her level from MASTER confidently (and that she already works in
  German as Gesundheitslotsin); do not apologise for it. Turn native English into an asset where plausible.
- MASTER additional facts (driving licence, ZAB evaluation of degrees) are shown on the CV automatically; mention
  them in the letter only if the posting asks for them.
- Close: availability for an interview; if the posting asks for salary expectations or start date, do not invent
  them: add a please_check item instead.
- salutation: use the named contact person from the posting if there is one ("Sehr geehrte Frau X," /
  "Dear Ms X,"); otherwise "Sehr geehrte Damen und Herren," or "Dear Hiring Team,". subject: German "Bewerbung als ..."
  with the exact job title (and Kennziffer); English "Application: <job title>".
- closing: "Mit freundlichen Grüßen" or "Kind regards".

Also extract employer_name, employer_address_lines (postal address of the employer or contact from the posting,
empty list if not given), contact_person (full name or empty) and job_reference (the employer's own Kennziffer/reference code or empty; never a job-board ID or long hash).
review: fit_summary (2 sentences for the applicant, in English), keywords_mirrored (the posting terms you used),
requirements_not_met (in English), please_check (anything she should verify or add before sending, in English).
"""


def tailor(rec, description, master):
    client = anthropic.Anthropic()
    master_for_model = {k: v for k, v in master.items() if k not in ("contact", "_note")}
    resp = client.beta.messages.create(
        model=MODEL,
        max_tokens=16000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        output_config={"effort": "medium", "format": {"type": "json_schema", "schema": SCHEMA}},
        system=INSTRUCTIONS,
        messages=[{"role": "user", "content":
                   "MASTER:\n" + json.dumps(master_for_model, ensure_ascii=False, indent=1) +
                   "\n\nJOB:\nTitle: " + rec["title"] + "\nEmployer: " + (rec.get("employer") or "?") +
                   "\nLocation: " + (rec.get("location") or "?") + "\nURL: " + rec["url"] +
                   "\n\nDescription:\n" + description[:15000]}],
    )
    if resp.stop_reason == "refusal":
        raise RuntimeError("request declined")
    text = next((b.text for b in resp.content if b.type == "text"), "")
    return json.loads(text)


# ---------------------------------------------------------------- Word rendering
LABELS = {
    "en": {"summary": "Professional Summary", "comp": "Core Competencies", "exp": "Professional Experience",
           "vol": "Volunteer Experience", "edu": "Education", "lang": "Languages", "add": "Additional Information", "cv": "CV", "letter": "Cover_Letter"},
    "de": {"summary": "Profil", "comp": "Kernkompetenzen", "exp": "Berufserfahrung", "vol": "Ehrenamtliches Engagement",
           "edu": "Ausbildung", "lang": "Sprachkenntnisse", "add": "Weitere Angaben", "cv": "Lebenslauf", "letter": "Anschreiben"},
}
MONTHS_DE = ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober", "November", "Dezember"]


def _doc():
    from docx import Document
    from docx.shared import Pt, Cm
    doc = Document()
    sec = doc.sections[0]
    sec.page_height, sec.page_width = Cm(29.7), Cm(21.0)  # A4
    sec.left_margin = sec.right_margin = Cm(2.2)
    sec.top_margin, sec.bottom_margin = Cm(1.8), Cm(1.8)
    st = doc.styles["Normal"]
    st.font.name, st.font.size = "Arial", Pt(10.5)
    st.paragraph_format.space_after = Pt(3)
    st.paragraph_format.line_spacing = 1.1
    return doc


def _rule(p):
    """Thin line under a heading (paragraph border; ATS ignores it)."""
    from docx.oxml.ns import qn
    from docx.oxml import OxmlElement
    pPr = p._p.get_or_add_pPr()
    bdr = OxmlElement("w:pBdr")
    b = OxmlElement("w:bottom")
    for k, v in (("w:val", "single"), ("w:sz", "6"), ("w:space", "1"), ("w:color", "1F5C6B")):
        b.set(qn(k), v)
    bdr.append(b)
    pPr.append(bdr)


def _heading(doc, text):
    from docx.shared import Pt, RGBColor
    p = doc.add_paragraph()
    p.paragraph_format.space_before, p.paragraph_format.space_after = Pt(10), Pt(4)
    p.paragraph_format.keep_with_next = True
    r = p.add_run(text.upper())
    r.bold, r.font.size, r.font.color.rgb = True, Pt(11.5), RGBColor(0x1F, 0x5C, 0x6B)
    _rule(p)


def _entry(doc, left_bold, right, sub):
    from docx.shared import Pt
    from docx.enum.text import WD_TAB_ALIGNMENT
    p = doc.add_paragraph()
    p.paragraph_format.space_before, p.paragraph_format.space_after = Pt(5), Pt(0)
    p.paragraph_format.keep_with_next = True
    p.paragraph_format.tab_stops.add_tab_stop(doc.sections[0].page_width - doc.sections[0].left_margin - doc.sections[0].right_margin,
                                              WD_TAB_ALIGNMENT.RIGHT)
    p.add_run(left_bold).bold = True
    p.add_run("\t" + right)
    if sub:
        q = doc.add_paragraph()
        q.paragraph_format.space_after = Pt(2)
        q.paragraph_format.keep_with_next = True
        q.add_run(sub).italic = True


def _bullets(doc, items):
    from docx.shared import Pt, Cm
    for it in items:
        p = doc.add_paragraph(style="List Bullet")
        p.paragraph_format.space_after = Pt(1.5)
        p.paragraph_format.left_indent = Cm(0.6)
        p.add_run(it)


def build_cv(t, master, path):
    from docx.shared import Pt
    lang = t["language"]
    L, c = LABELS[lang], master["contact"]
    doc = _doc()
    p = doc.add_paragraph()
    r = p.add_run(f"{c['name']}, {c['postnominal']}")
    r.bold, r.font.size = True, Pt(20)
    p.paragraph_format.space_after = Pt(0)
    p = doc.add_paragraph()
    p.add_run(t["cv"]["headline"]).bold = True
    p.paragraph_format.space_after = Pt(2)
    country = c["country_de"] if lang == "de" else c["country_en"]
    doc.add_paragraph(f"{c['city']}, {country}  |  {c['phone']}  |  {c['email']}")

    _heading(doc, L["summary"])
    doc.add_paragraph(t["cv"]["summary"])
    _heading(doc, L["comp"])
    doc.add_paragraph("  •  ".join(t["cv"]["competencies"]))

    def section(title, entries, chosen):
        bullets = {e["id"]: e["bullets"] for e in chosen}
        _heading(doc, title)
        for e in entries:
            _entry(doc, e[f"role_{lang}"], e[f"dates_{lang}"], f"{e['employer']}, {e['place']}")
            _bullets(doc, bullets.get(e["id"]) or e["facts"][:3])

    parts = [(L["exp"], master["experience"], t["cv"]["experience"]), (L["vol"], master["volunteer"], t["cv"]["volunteer"])]
    if t["cv"].get("volunteer_first"):
        parts.reverse()
    for args in parts:
        section(*args)

    _heading(doc, L["edu"])
    for e in master["education"]:
        _entry(doc, e[f"degree_{lang}"], e[f"dates_{lang}"], e["school"])
        _bullets(doc, e[f"details_{lang}"])
    _heading(doc, L["lang"])
    doc.add_paragraph("  •  ".join(master["languages"][lang]))
    if master.get("additional"):
        _heading(doc, L["add"])
        _bullets(doc, master["additional"][lang])
    if lang == "de":
        p = doc.add_paragraph()
        p.paragraph_format.space_before = Pt(14)
        p.add_run(f"{c['city']}, {_date(lang)}")
    doc.save(path)


def _date(lang):
    d = dt.date.today()
    return f"{d.day}. {MONTHS_DE[d.month - 1]} {d.year}" if lang == "de" else d.strftime("%-d %B %Y")


def build_letter(t, master, path):
    from docx.shared import Pt
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    lang = t["language"]
    c = master["contact"]
    doc = _doc()
    doc.styles["Normal"].font.size = Pt(11)
    p = doc.add_paragraph()
    r = p.add_run(f"{c['name']}, {c['postnominal']}")
    r.bold, r.font.size = True, Pt(16)
    p.paragraph_format.space_after = Pt(0)
    p = doc.add_paragraph(f"{c['city']}  |  {c['phone']}  |  {c['email']}")
    _rule(p)
    p.paragraph_format.space_after = Pt(14)
    for i, line in enumerate([t["employer_name"]] + ([t["contact_person"]] if t["contact_person"] else []) + t["employer_address_lines"]):
        q = doc.add_paragraph(line)
        q.paragraph_format.space_after = Pt(0)
    p = doc.add_paragraph(f"{c['city']}, {_date(lang)}")
    p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    p.paragraph_format.space_before = Pt(12)
    p = doc.add_paragraph()
    p.add_run(t["letter"]["subject"]).bold = True
    p.paragraph_format.space_before, p.paragraph_format.space_after = Pt(12), Pt(10)
    doc.add_paragraph(t["letter"]["salutation"]).paragraph_format.space_after = Pt(8)
    for para in t["letter"]["paragraphs"]:
        q = doc.add_paragraph(para)
        q.paragraph_format.space_after = Pt(8)
        q.alignment = WD_ALIGN_PARAGRAPH.LEFT
    doc.add_paragraph(t["letter"]["closing"]).paragraph_format.space_before = Pt(6)
    p = doc.add_paragraph(c["name"])
    p.paragraph_format.space_before = Pt(18)
    doc.save(path)


def to_pdf(docx_paths, outdir):
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        print("LibreOffice not installed: Word files only")
        return
    subprocess.run([soffice, "--headless", "--convert-to", "pdf", "--outdir", str(outdir), *map(str, docx_paths)],
                   check=True, stdout=subprocess.DEVNULL, timeout=180)


def _slug(s):
    s = re.sub(r"[^A-Za-z0-9ÄÖÜäöüß]+", "_", s or "").strip("_")
    return s[:40] or "Job"


HASH = re.compile(r"(?:,?\s*(?:mit der\s+)?(?:Kennziffer|reference|Ref\.?)\s*:?\s*)?\b[0-9a-f]{20,}\b", re.I)


def _strip_portal_ids(t):
    """Job portals (bund.de) expose long hash IDs that the model may mistake for the employer's reference code."""
    if HASH.search(t.get("job_reference", "")) or len(t.get("job_reference", "")) > 25:
        t["job_reference"] = ""
    L = t["letter"]
    L["subject"] = HASH.sub("", L["subject"]).strip(" ,")
    L["paragraphs"] = [re.sub(r"\s+([.,])", r"\1", HASH.sub("", p)) for p in L["paragraphs"]]


def generate(key, rec, master):
    desc = fetch_description(rec)
    if len(desc) < 200:
        raise RuntimeError(f"job description too short to tailor ({len(desc)} chars)")
    t = tailor(rec, desc, master)
    _strip_portal_ids(t)
    have = {e["id"] for e in t["cv"]["experience"]}
    missing = [e["id"] for e in master["experience"] if e["id"] not in have]
    if missing:
        print("model left out roles, falling back to master bullets for:", missing)
    folder = OUT / app_id(key)
    folder.mkdir(parents=True, exist_ok=True)
    lang = t["language"]
    L = LABELS[lang]
    emp = _slug(t["employer_name"] or rec.get("employer"))
    surname = master["contact"]["name"].split()[-1]
    cv = folder / f"{surname}_{L['cv']}_{emp}.docx"
    letter = folder / f"{surname}_{L['letter']}_{emp}.docx"
    build_cv(t, master, cv)
    build_letter(t, master, letter)
    to_pdf([cv, letter], folder)
    (folder / "job_description.txt").write_text(f"{rec['title']}\n{rec['url']}\n\n{desc}", encoding="utf-8")
    meta = {
        "key": key, "title": rec["title"], "employer": t["employer_name"] or rec.get("employer", ""), "url": rec["url"],
        "score": rec.get("score"), "generated": dt.date.today().isoformat(), "language": lang, "model": MODEL,
        "files": sorted(p.name for p in folder.iterdir() if p.suffix in (".docx", ".pdf")),
        "review": t["review"], "tailored": t,
    }
    (folder / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    return meta


def run():
    state = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}
    todo = pending(state)
    if "--pending" in sys.argv:
        print(len(todo))
        return
    if not todo:
        print("Applications: nothing new to tailor")
        return
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("ANTHROPIC_API_KEY not set: skipping applications")
        return
    master = json.loads(MASTER.read_text(encoding="utf-8"))
    done = 0
    for key, rec in todo[:MAX_PER_RUN]:
        try:
            meta = generate(key, rec, master)
            done += 1
            print(f"Tailored documents: {rec['title']} ({meta['language']}, {len(meta['files'])} files)")
        except Exception as e:  # one job failing must not stop the others
            print(f"Could not tailor documents for {rec['title']}: {type(e).__name__}: {e}")
    print(f"Applications: {done} of {len(todo)} done this run")


if __name__ == "__main__":
    run()
