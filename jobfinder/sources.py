"""Collectors for each job source. Each returns a list of dicts:
{title, employer, location, url, source, posted, hint}
hint is 'ph' or 'ub' (which search found it) and only guides scoring.
Every collector is wrapped so one broken source never stops the run.
"""
import hashlib
import re
import time
from urllib.parse import urljoin, quote

import requests
from bs4 import BeautifulSoup

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
      "Accept-Language": "en-US,en;q=0.9,de;q=0.8"}
TIMEOUT = 30


def _request(method, url, tries=4, **kw):
    """HTTP with retry and backoff on 429/5xx (Workday and BA rate-limit cloud IPs)."""
    headers = {**UA, **kw.pop("headers", {})}
    for i in range(tries):
        r = requests.request(method, url, headers=headers, timeout=TIMEOUT, **kw)
        if r.status_code in (429, 500, 502, 503, 504) and i < tries - 1:
            wait = int(r.headers.get("Retry-After", "0") or 0) or 5 * 2 ** i
            time.sleep(min(wait, 60))
            continue
        if r.status_code >= 400:
            raise requests.HTTPError(f"{r.status_code} for {url}: {r.text[:200]}", response=r)
        return r


def _get(url, **kw):
    return _request("GET", url, **kw)


def _clean(s):
    return re.sub(r"\s+", " ", (s or "").replace("­", "")).strip()


# ---------------------------------------------------------------- Arbeitsagentur
# Path taken from https://www.arbeitsagentur.de/jobsuche/config/config.js (endpoints__stellenangebote)
BA_API = "https://rest.arbeitsagentur.de/jobboerse/jobsuche-service/pc/v6/jobs"
BA_HOME = "Frankfurt am Main"
BA_QUERIES = [
    # (search term, place or None for nationwide, radius km, track)
    ("Public Health", BA_HOME, 50, "ph"),
    ("Public Health", None, 0, "ph"),
    ("Gesundheitsmanager/in", BA_HOME, 50, "ph"),
    ("Gesundheitsförderung", BA_HOME, 50, "ph"),
    ("Gesundheitskoordination", BA_HOME, 50, "ph"),
    ("Gesundheitswissenschaften", BA_HOME, 50, "ph"),
    ("Prävention", BA_HOME, 50, "ph"),
    ("Englischlehrer", BA_HOME, 50, "ub"),
    ("Englisch Dozent", BA_HOME, 50, "ub"),
    ("Erzieher englisch", BA_HOME, 30, "ub"),
    ("englischsprachig pädagogische Fachkraft", BA_HOME, 40, "ub"),
    ("Schwangerschaftskonfliktberatung", BA_HOME, 50, "ub"),
    ("Beratung englisch", BA_HOME, 30, "ub"),
]


def arbeitsagentur():
    out = []
    for was, wo, radius, track in BA_QUERIES:
        params = {"was": was, "size": 100, "page": 1, "angebotsart": 1, "veroeffentlichtseit": 30}
        if wo:
            params.update({"wo": wo, "umkreis": radius})
        r = _get(BA_API, params=params, headers={"X-API-Key": "jobboerse-jobsuche", "Accept": "application/json",
                                                 "Origin": "https://www.arbeitsagentur.de",
                                                 "Referer": "https://www.arbeitsagentur.de/"})
        data = r.json()
        items = data.get("stellenangebote") or data.get("ergebnisliste") or data.get("jobs") or []
        if not items and data and not out:
            print("BA: unexpected response keys", list(data)[:10])
        for j in items:
            locs = j.get("stellenlokationen") or []
            ort = (locs[0].get("adresse") if locs else None) or j.get("arbeitsort") or {}
            ref = j.get("referenznummer") or j.get("refnr")
            if not ref:
                continue
            out.append({
                "title": _clean(j.get("stellenangebotsTitel") or j.get("titel") or j.get("hauptberuf")),
                "employer": _clean(j.get("firma") or j.get("arbeitgeber") or ""),
                "location": _clean(ort.get("ort") or ""),
                "url": "https://www.arbeitsagentur.de/jobsuche/jobdetail/" + ref,
                "source": "Arbeitsagentur",
                "posted": j.get("datumErsteVeroeffentlichung") or j.get("aktuelleVeroeffentlichungsdatum", ""),
                "hint": track,
            })
        time.sleep(1)
    return out


# ---------------------------------------------------------------- bund.de (incl. interamt)
BUND_QUERIES = ["Public Health", "Gesundheitskoordination", "Gesundheitsberichterstattung", "Paul-Ehrlich-Institut"]


def bund_de():
    out = []
    base = "https://www.service.bund.de/Content/DE/Stellen/Suche/Formular.html"
    for q in BUND_QUERIES:
        r = _get(base, params={"nn": "4642046", "type": "0", "templateQueryString": q, "resultsPerPage": "100"})
        soup = BeautifulSoup(r.text, "html.parser")
        links = soup.select('a[href*="IMPORTE/Stellenangebote/"]')
        if not links:
            print(f"bund.de: no result links for {q!r} (page title: {soup.title.string if soup.title else '-'})")
        for a in links:
            text = _clean(a.get_text(" "))
            m = re.search(r"Stellenbezeichnung:? (.*?) Arbeitgeber:? (.*?) Veröffentlicht:? ([\d.]+)(?: Bewerbungsfrist:? ([\d.]+))?", text)
            if not m:
                continue
            out.append({
                "title": m.group(1), "employer": m.group(2), "location": "",
                "url": urljoin("https://www.service.bund.de", a["href"].split(";")[0].split("?")[0]),
                "source": "bund.de", "posted": m.group(3),
                "deadline": m.group(4) or "", "hint": "ph",
            })
        time.sleep(1)
    return out


# ---------------------------------------------------------------- Workday (EMBL, J&J, Bayer)
WORKDAY = [
    # name, host, tenant, site, search text, keep-location regex
    ("EMBL", "embl.wd103.myworkdayjobs.com", "embl", "EMBL", "", r"Heidelberg|Hamburg|Standort|Locations"),
    ("J&J", "jj.wd5.myworkdayjobs.com", "jj", "JJ", "Germany", r"Germany|Locations"),
    ("Bayer", "bayer.wd103.myworkdayjobs.com", "bayer", "Bayer_External_Career_Site", "Germany", r"Berlin|Leverkusen|Wuppertal|Monheim|Frankfurt|Standort|Locations|Germany"),
]


def workday():
    out, errors = [], []
    for name, host, tenant, site, text, keep in WORKDAY:
        try:
            out += _workday_one(name, host, tenant, site, text, keep)
        except Exception as e:  # one tenant failing must not drop the others
            errors.append(f"{name}: {e}")
        time.sleep(3)
    if errors and not out:
        raise RuntimeError("; ".join(errors))
    for e in errors:
        print("Workday partial failure:", e)
    return out


def _workday_one(name, host, tenant, site, text, keep):
    out = []
    if True:
        url = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
        offset, total = 0, 1
        while offset < total and offset < 400:
            r = _request("POST", url, json={"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": text},
                         headers={"Accept": "application/json", "Content-Type": "application/json",
                                  "Origin": f"https://{host}", "Referer": f"https://{host}/en-US/{site}"})
            data = r.json()
            if offset == 0:  # Workday only reports the total on the first page
                total = data.get("total", 0) or 0
            posts = data.get("jobPostings", [])
            if not posts:
                break
            for p in posts:
                loc = p.get("locationsText", "")
                if not re.search(keep, loc or ""):
                    continue
                out.append({
                    "title": _clean(p.get("title")), "employer": name, "location": loc,
                    "url": f"https://{host}/en-US/{site}{p.get('externalPath', '')}",
                    "source": name, "posted": p.get("postedOn", ""), "hint": "ph",
                })
            offset += 20
            time.sleep(1.5)
    return out


# ---------------------------------------------------------------- BioNTech (SuccessFactors)
def biontech():
    out = []
    for start in range(0, 200, 25):
        r = _get("https://jobs.biontech.com/search/", params={"q": "", "locationsearch": "Germany", "startrow": start})
        soup = BeautifulSoup(r.text, "html.parser")
        rows = soup.select("tr.data-row")
        if not rows:
            break
        for row in rows:
            a = row.select_one("a.jobTitle-link")
            loc = row.select_one(".jobLocation")
            if a:
                out.append({"title": _clean(a.get_text()), "employer": "BioNTech",
                            "location": _clean(loc.get_text() if loc else ""),
                            "url": urljoin("https://jobs.biontech.com", a["href"]),
                            "source": "BioNTech", "posted": "", "hint": "ph"})
        if len(rows) < 25:
            break
    return out


# ---------------------------------------------------------------- Sanofi (Radancy)
def sanofi():
    url = ("https://jobs.sanofi.com/en/search-jobs/Frankfurt%20am%20Main%2C%20Hesse/2649/4/"
           "2921044-2905330-2938912-3220968-6553153-2925533/50x11552/8x68417/50/1")
    soup = BeautifulSoup(_get(url).text, "html.parser")
    out = []
    for a in soup.select('a[href*="/en/job/"]'):
        h2 = a.find(["h2", "h3"])
        title = _clean(h2.get_text() if h2 else a.get_text())
        loc = a.select_one(".job-location")
        out.append({"title": title, "employer": "Sanofi", "location": _clean(loc.get_text() if loc else ""),
                    "url": urljoin("https://jobs.sanofi.com", a["href"]), "source": "Sanofi",
                    "posted": "", "hint": "ph"})
    return out


# ---------------------------------------------------------------- Phorms
def phorms():
    soup = BeautifulSoup(_get("https://www.phorms.de/karriere/frankfurt-umgebung/").text, "html.parser")
    out = []
    for a in soup.select('a[href*="/karriere/jobs/job/"]'):
        text = _clean(a.get_text(" "))
        if len(text) < 8:
            continue
        out.append({"title": text, "employer": "Phorms", "location": "Frankfurt area",
                    "url": a["href"], "source": "Phorms", "posted": "", "hint": "ub"})
    return out


# ---------------------------------------------------------------- pages without a job list: watch for changes
WATCH_PAGES = [
    ("Fintosch", "https://www.fintosch.com/fintosch-2/karriere/", "Fintosch International Kindergarten – careers page"),
    ("Erasmus", "https://www.erasmus-schule.eu/de/stellenangebote", "Erasmus Frankfurter Stadtschule – vacancies page"),
]


def watched_pages():
    """Returns one pseudo-job per page carrying a hash of its text; main.py flags it when the hash changes."""
    out = []
    for name, url, title in WATCH_PAGES:
        soup = BeautifulSoup(_get(url).text, "html.parser")
        for t in soup(["script", "style", "nav", "footer", "header"]):
            t.decompose()
        text = _clean(soup.get_text(" "))
        out.append({"title": title, "employer": name, "location": "Frankfurt am Main", "url": url,
                    "source": name, "posted": "", "hint": "ub", "page_text": text[:4000],
                    "page_hash": hashlib.sha1(text.encode()).hexdigest()})
    return out


ALL = {
    "Arbeitsagentur": arbeitsagentur,
    "bund.de": bund_de,
    "Workday (EMBL, J&J, Bayer)": workday,
    "BioNTech": biontech,
    "Sanofi": sanofi,
    "Phorms": phorms,
    "Watched pages (Fintosch, Erasmus)": watched_pages,
}
