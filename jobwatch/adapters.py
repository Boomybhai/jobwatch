"""Turn a careers page into a list of Job objects.

Specialised adapters talk to the JSON feeds that common applicant-tracking
systems expose (these are the same requests the careers page makes in your
browser). Everything else falls back to reading links out of the HTML.
"""
from __future__ import annotations

import logging
import re
from urllib.parse import parse_qs, parse_qsl, unquote, urlencode, urljoin, urlsplit

import requests

from bs4 import BeautifulSoup

from .fetch import Fetcher
from .models import CheckResult, Company, Job

log = logging.getLogger(__name__)

LOCALE_RE = re.compile(r"^[a-z]{2}-[A-Z]{2}$")
MULTI_LOC_RE = re.compile(r"^\d+\s+locations?$", re.I)


# --------------------------------------------------------------- detection
def detect_adapter(url: str) -> str:
    host = urlsplit(url).netloc.lower()
    if "myworkdayjobs.com" in host or host.endswith(".myworkdaysite.com"):
        return "workday"
    if "greenhouse.io" in host:
        return "greenhouse"
    if host.endswith(".recruitee.com"):
        return "recruitee"
    if "smartrecruiters.com" in host:
        return "smartrecruiters"
    if host == "apply.workable.com":
        return "workable"
    if host in ("jobs.lever.co", "jobs.eu.lever.co"):
        return "lever"
    if ".jobs.personio." in host:
        return "personio"
    if host.endswith(".oraclecloud.com") and "/candidateexperience/" in urlsplit(url).path.lower():
        return "oracle"
    if host.endswith(".eightfold.ai"):
        return "eightfold"
    if host == "jobs.ashbyhq.com":
        return "ashby"
    if host.endswith(".pinpointhq.com"):
        return "pinpoint"
    if host.endswith(".careers.hibob.com"):
        return "hibob"
    if urlsplit(url).path.lower().endswith(".xml") and "sitemap" in url.lower():
        return "sitemap"
    return "html"


# ------------------------------------------------- Symfony "/api/vacancy/" sites
def fetch_vacancyapi(f: Fetcher, company: Company, max_jobs: int) -> list[Job]:
    """Recruitment sites (tatasteeljobs.nl) that load their vacancy list from /api/vacancy/
    with JavaScript: the page's HTML has no job links and the sitemap lags behind.
    The feed answers JSON only to XHR requests; pageSize lifts its 14-per-page default."""
    parts = urlsplit(company.url)
    base = f"{parts.scheme}://{parts.netloc}"
    size = max(max_jobs, 50)
    jobs: list[Job] = []
    page = 1
    while True:
        data = f.get_json(f"{base}/api/vacancy/?pageSize={size}&pageNumber={page}",
                          headers={"X-Requested-With": "XMLHttpRequest"})
        rows = data.get("vacancies") or []
        for v in rows:
            if v.get("internal_vacancy"):
                continue
            vid, slug = v.get("id"), v.get("slug") or ""
            jobs.append(Job(
                company=company.name,
                title=(v.get("title") or "").strip(),
                url=f"{base}/vacature/{vid}/{slug}".rstrip("/"),
                location=", ".join(x for x in [v.get("city"), "Netherlands" if parts.netloc.endswith(".nl") else ""] if x),
                posted=v.get("created", ""),
                id=f"{base}/vacature/{vid}",
            ))
        meta = data.get("meta") or {}
        if not rows or page >= int(meta.get("totalPageCount") or 1) or len(jobs) >= max_jobs * 3:
            break
        page += 1
    return jobs


# ----------------------------------------------------------------- Workday
def workday_endpoint(url: str) -> tuple[str, str, str]:
    """Return (api_url, public_base, site) for a Workday careers URL."""
    parts = urlsplit(url)
    host = parts.netloc
    tenant = host.split(".")[0]
    segs = [s for s in parts.path.split("/") if s and not LOCALE_RE.match(s)]
    if host.lower().endswith(".myworkdaysite.com") and len(segs) >= 3 and segs[0] == "recruiting":
        # https://wd1.myworkdaysite.com/recruiting/<tenant>/<site> (AB InBev's job links)
        tenant, site = segs[1], segs[2]
        return (f"https://{host}/wday/cxs/{tenant}/{site}/jobs",
                f"https://{host}/recruiting/{tenant}/{site}", site)
    if not segs:
        raise ValueError(f"can't find Workday site name in {url}")
    site = segs[0]
    api = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
    return api, f"https://{host}/{site}", site


def workday_facets(url: str) -> tuple[dict, str]:
    """Filters in a Workday careers link (?Location_Country=<id>&q=engineer) -> (appliedFacets, searchText).

    Workday links carry the site's own filters as query parameters, so a URL copied
    from the careers page with the Netherlands filter on reads only those jobs.
    """
    qs = parse_qs(urlsplit(url).query)
    search = " ".join(qs.pop("q", []))
    return {k: v for k, v in qs.items() if v}, search


COUNTRY_ALIASES = {
    "netherlands": {"netherlands", "the netherlands", "nederland", "pays-bas", "niederlande", "nl", "nld"},
    "belgium": {"belgium", "belgië", "belgie", "belgique", "belgien", "be", "bel"},
}


def workday_country_facet(data: dict, countries, loose: bool = True) -> dict:
    """The site's own country filter for these countries, from a Workday search answer's facet list.

    Tenants name the facet differently (Location_Country, locationCountry, ...) and sometimes
    nest it in a group, so look for values called 'Netherlands' / 'Belgium' and prefer a facet
    whose name says country. Returns {} when the site has no such filter.
    """
    wanted = set()
    for c in countries or ():
        c = str(c).strip().lower()
        wanted |= COUNTRY_ALIASES.get(c, {c})
    found: list[tuple[str, list[str]]] = []

    def walk(nodes):
        for node in nodes or []:
            if not isinstance(node, dict):
                continue
            param, values = node.get("facetParameter") or "", node.get("values") or []
            ids = [v.get("id") for v in values if isinstance(v, dict) and v.get("id")
                   and str(v.get("descriptor") or "").strip().lower() in wanted]
            if param and ids:
                found.append((param, ids))
            walk([v for v in values if isinstance(v, dict) and v.get("values")])

    if wanted:
        walk(data.get("facets"))
    if not found and wanted and loose:
        # no value is just "Netherlands": some tenants only offer a location facet whose values
        # name the country with a city ("Leiden, Netherlands", "Netherlands - Veldhoven")
        word = re.compile(r"\b(?:%s)\b" % "|".join(re.escape(w) for w in sorted(wanted, key=len, reverse=True)
                                                    if len(w) > 3), re.I)
        # ...or with its three-letter code in front ("NLD - North Holland - Haarlem")
        code = re.compile(r"(?:%s)\b" % "|".join(re.escape(w.upper()) for w in wanted if len(w) == 3))

        def walk_loose(nodes):
            for node in nodes or []:
                if not isinstance(node, dict):
                    continue
                param, values = node.get("facetParameter") or "", node.get("values") or []
                if param and re.search("country|location", param, re.I):
                    ids = [v.get("id") for v in values if isinstance(v, dict) and v.get("id")
                           and not v.get("values") and (word.search(str(v.get("descriptor") or ""))
                                                        or code.match(str(v.get("descriptor") or "")))]
                    if ids:
                        found.append((param, ids))
                walk_loose([v for v in values if isinstance(v, dict) and v.get("values")])

        walk_loose(data.get("facets"))
    if not found:
        return {}
    found.sort(key=lambda pi: "country" not in pi[0].lower())
    param, ids = found[0]
    return {param: list(dict.fromkeys(ids))}


def fetch_workday(f: Fetcher, company: Company, max_jobs: int) -> list[Job]:
    api, public, _ = workday_endpoint(company.url)
    facets, search = workday_facets(company.url)

    def page(offset: int, applied: dict) -> dict:
        return f.post_json(api, {"appliedFacets": applied, "limit": 20, "offset": offset, "searchText": search})

    first = also_all = None
    countries = getattr(getattr(f, "settings", None), "workday_countries", None) or []
    if not facets and countries:
        # read only the wanted countries' jobs, so big employers' Dutch jobs aren't cut off at max_jobs
        first = page(0, {})
        cf = workday_country_facet(first, countries, loose=False)
        if not cf:
            # only city-style location values match: they may not cover every Dutch site, so the
            # newest unfiltered jobs are read as well (below) - never fewer jobs than without a filter
            cf = workday_country_facet(first, countries)
            also_all = first if cf else None
        if cf:
            try:
                filtered = page(0, cf)
                facets, first = cf, filtered
                log.info("    %s: Workday country filter %s -> %s job(s)",
                         company.name, ", ".join(countries), filtered.get("total"))
            except Exception as exc:
                also_all = None
                log.info("    %s: Workday country filter failed (%s) - reading all jobs", company.name, exc)
        elif (first.get("total") or 0) > max_jobs:
            # big site, no filter found: name its facets so the next tune-up can see why
            names = [str(n.get("facetParameter")) for n in first.get("facets") or [] if isinstance(n, dict)]
            log.info("    %s: no Workday country filter among facets [%s] (location values like %s) - "
                     "reading the newest %d of %s job(s)", company.name, ", ".join(names),
                     _workday_location_samples(first), max_jobs, first.get("total"))
    jobs = _workday_read(company, public, page, first, facets, max_jobs)
    if also_all is not None:
        seen = {j.id for j in jobs}
        jobs += [j for j in _workday_read(company, public, page, also_all, {}, max_jobs, keep_on_error=True)
                 if j.id not in seen]
    return jobs


def _workday_location_samples(data: dict, limit: int = 6) -> list[str]:
    """A few value names from a Workday answer's location facets (for the log)."""
    out: list[str] = []

    def walk(nodes):
        for node in nodes or []:
            if not isinstance(node, dict):
                continue
            values = [v for v in node.get("values") or [] if isinstance(v, dict)]
            if re.search("country|location", str(node.get("facetParameter") or ""), re.I):
                out.extend(str(v.get("descriptor")) for v in values if not v.get("values"))
            walk([v for v in values if v.get("values")])

    walk(data.get("facets"))
    return out[:limit]


def _workday_read(company: Company, public: str, page, first, facets: dict, max_jobs: int,
                  keep_on_error: bool = False) -> list[Job]:
    jobs: list[Job] = []
    offset = 0
    total = None
    while offset < max_jobs:
        try:
            if offset == 0 and first is not None:
                data = first
            else:
                data = page(offset, facets)
        except Exception as exc:
            if not jobs and not keep_on_error:
                raise
            # a later page failed (NXP answered 422 mid-way): keep the newest jobs already read
            log.info("    %s: Workday page at offset %d failed (%s) - keeping %d job(s)",
                     company.name, offset, exc, len(jobs))
            break
        postings = data.get("jobPostings") or []
        if total is None:  # Workday only sends the total on the first page (later pages say 0)
            total = data.get("total") or 0
        for p in postings:
            loc = p.get("locationsText") or ""
            if MULTI_LOC_RE.match(loc.strip()):
                loc = ""  # "3 Locations" tells us nothing -> don't filter on it
            path = p.get("externalPath") or ""
            jobs.append(
                Job(
                    company=company.name,
                    title=(p.get("title") or "").strip(),
                    url=public + path,
                    location=loc,
                    posted=p.get("postedOn") or "",
                    id=path or p.get("title", ""),
                )
            )
        offset += 20
        if not postings or (total and offset >= total):
            break
    return jobs


# -------------------------------------------------------------- Greenhouse
def fetch_greenhouse(f: Fetcher, company: Company) -> list[Job]:
    segs = [s for s in urlsplit(company.url).path.split("/") if s]
    board = segs[0]
    data = f.get_json(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs")
    return [
        Job(
            company=company.name,
            title=j.get("title", ""),
            url=j.get("absolute_url", ""),
            location=(j.get("location") or {}).get("name", ""),
            posted=j.get("updated_at", ""),
            id=str(j.get("id")),
        )
        for j in data.get("jobs", [])
    ]


# --------------------------------------------------------------- Recruitee
def fetch_recruitee(f: Fetcher, company: Company) -> list[Job]:
    host = urlsplit(company.url).netloc
    data = f.get_json(f"https://{host}/api/offers/")
    return [
        Job(
            company=company.name,
            title=o.get("title", ""),
            url=o.get("careers_url") or o.get("url", ""),
            location=", ".join(x for x in [o.get("city"), o.get("country")] if x),
            posted=o.get("published_at", ""),
            id=str(o.get("id")),
        )
        for o in data.get("offers", [])
    ]


# -------------------------------------------------------------------- Ashby
def fetch_ashby(f: Fetcher, company: Company) -> list[Job]:
    """jobs.ashbyhq.com/<board> - the page is built with JavaScript, the public posting API isn't."""
    segs = [s for s in urlsplit(company.url).path.split("/") if s]
    if not segs:
        raise ValueError(f"Ashby URL needs the board name: {company.url}")
    data = f.get_json(f"https://api.ashbyhq.com/posting-api/job-board/{segs[0]}?includeCompensation=false")
    jobs = []
    for p in data.get("jobs", []):
        if p.get("isListed") is False:
            continue
        locs = [p.get("location") or ""] + [(x.get("location") or "") for x in p.get("secondaryLocations") or []]
        addr = ((p.get("address") or {}).get("postalAddress") or {})
        country = addr.get("addressCountry") or ""
        jobs.append(Job(
            company=company.name,
            title=(p.get("title") or "").strip(),
            url=p.get("jobUrl") or f"https://jobs.ashbyhq.com/{segs[0]}/{p.get('id')}",
            location="; ".join(x for x in locs + [country] if x),
            posted=p.get("publishedAt") or "",
            id=str(p.get("id") or p.get("jobUrl")),
        ))
    return jobs


# ----------------------------------------------------------------- Pinpoint
def fetch_pinpoint(f: Fetcher, company: Company) -> list[Job]:
    """<board>.pinpointhq.com - the board page loads its postings from /postings.json."""
    host = urlsplit(company.url).netloc
    data = f.get_json(f"https://{host}/postings.json")
    jobs = []
    for p in data.get("data", []) if isinstance(data, dict) else []:
        loc = p.get("location") or {}
        url = p.get("url") or (f"https://{host}{p['path']}" if p.get("path") else "")
        jobs.append(Job(
            company=company.name,
            title=(p.get("title") or "").strip(),
            url=url,
            location=", ".join(x.strip() for x in [loc.get("city") or "", loc.get("name") or ""] if x.strip()),
            id=str(p.get("id") or url),
        ))
    return jobs


# ------------------------------------------------------------------- HiBob
def fetch_hibob(f: Fetcher, company: Company) -> list[Job]:
    """<company>.careers.hibob.com - the job cards aren't links; the page reads /api/job-ad."""
    host = urlsplit(company.url).netloc
    ident = host.split(".")[0]
    data = f.get_json(f"https://{host}/api/job-ad", headers={"companyidentifier": ident})
    jobs = []
    for p in (data.get("jobAdDetails") or []) if isinstance(data, dict) else []:
        desc = BeautifulSoup(p.get("description") or "", "html.parser").get_text(" ", strip=True)
        jobs.append(Job(
            company=company.name,
            title=(p.get("title") or "").strip(),
            url=f"https://{host}/jobs/{p.get('id')}",
            location=", ".join(x for x in [p.get("site") or "", p.get("country") or ""] if x),
            posted=p.get("publishedAt") or "",
            id=str(p.get("id")),
            description=desc if len(desc) >= 400 else "",
        ))
    return jobs


# ---------------------------------------------------------- SmartRecruiters
def fetch_smartrecruiters(f: Fetcher, company: Company) -> list[Job]:
    """SmartRecruiters postings API. Big global boards (SGS: thousands of jobs) need a
    country filter in the link (careers.smartrecruiters.com/SGS?country=nl) and paging:
    the API gives at most 100 postings per request. A city in the link
    (careers.smartrecruiters.com/BoschGroup?country=nl&city=Tilburg) keeps only that site's jobs."""
    parts = urlsplit(company.url)
    segs = [s for s in parts.path.split("/") if s]
    slug = segs[0]
    query = parse_qs(parts.query)
    country = ((query.get("country") or [""])[0]).strip().lower()
    cities = {c.strip().lower() for c in ((query.get("city") or [""])[0]).split(",") if c.strip()}
    base = f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=100"
    if country:
        base += f"&country={country}"
    jobs = []
    seen = 0
    for page in range(SMARTRECRUITERS_MAX_PAGES):
        data = f.get_json(base + (f"&offset={page * 100}" if page else ""))
        content = data.get("content", [])
        seen += len(content)
        for p in content:
            loc = p.get("location") or {}
            if cities and (loc.get("city") or "").strip().lower() not in cities:
                continue
            jobs.append(
                Job(
                    company=company.name,
                    title=p.get("name", ""),
                    url=f"https://jobs.smartrecruiters.com/{slug}/{p.get('id')}",
                    location=", ".join(x for x in [loc.get("city"), loc.get("country")] if x),
                    posted=p.get("releasedDate", ""),
                    id=str(p.get("id")),
                )
            )
        total = data.get("totalFound") or 0
        if len(content) < 100 or seen >= total:
            break
    return jobs


SMARTRECRUITERS_MAX_PAGES = 10


# ---------------------------------------------------------------- Workable
def fetch_workable(f: Fetcher, company: Company) -> list[Job]:
    segs = [s for s in urlsplit(company.url).path.split("/") if s]
    account = segs[0]
    data = f.get_json(f"https://apply.workable.com/api/v1/widget/accounts/{account}")
    return [
        Job(
            company=company.name,
            title=j.get("title", ""),
            url=j.get("url") or j.get("application_url", ""),
            location=", ".join(x for x in [j.get("city"), j.get("country")] if x),
            id=str(j.get("shortcode") or j.get("url")),
        )
        for j in data.get("jobs", [])
    ]


# ------------------------------------------------------------------- Lever
def fetch_lever(f: Fetcher, company: Company) -> list[Job]:
    parts = urlsplit(company.url)
    slug = [s for s in parts.path.split("/") if s][0]
    api_host = "api.eu.lever.co" if ".eu." in parts.netloc else "api.lever.co"
    data = f.get_json(f"https://{api_host}/v0/postings/{slug}?mode=json")
    jobs = []
    for p in data if isinstance(data, list) else []:
        cat = p.get("categories") or {}
        locs = cat.get("allLocations") or [cat.get("location") or ""]
        jobs.append(Job(
            company=company.name,
            title=(p.get("text") or "").strip(),
            url=p.get("hostedUrl") or "",
            location=", ".join(x for x in locs if x) + (f", {p['country']}" if p.get("country") else ""),
            id=str(p.get("id") or p.get("hostedUrl")),
        ))
    return jobs


# ---------------------------------------------------------------- Personio
def fetch_personio(f: Fetcher, company: Company) -> list[Job]:
    parts = urlsplit(company.url)
    base = f"{parts.scheme or 'https'}://{parts.netloc}"
    soup = BeautifulSoup(f.get(base + "/xml?language=en").text, "xml")
    jobs = []
    for pos in soup.find_all("position"):
        pid = pos.find("id").get_text(strip=True) if pos.find("id") else ""
        title = pos.find("name").get_text(strip=True) if pos.find("name") else ""
        office = pos.find("office").get_text(strip=True) if pos.find("office") else ""
        jobs.append(Job(company=company.name, title=title, url=f"{base}/job/{pid}?language=en",
                        location=office, posted=(pos.find("createdAt").get_text(strip=True) if pos.find("createdAt") else ""),
                        id=pid or title))
    return jobs


# ------------------------------------------------------------ Oracle Cloud
ORACLE_SITE_RE = re.compile(r"/hcmUI/CandidateExperience/([A-Za-z_-]+)/sites/([A-Za-z0-9_]+)", re.I)
ORACLE_PAGE = 25  # Oracle returns at most 25 postings per request


def oracle_site(url: str) -> tuple[str, str, str]:
    """Return (host, language, site number) for an Oracle Cloud careers URL."""
    parts = urlsplit(url)
    m = ORACLE_SITE_RE.search(parts.path)
    if not m:
        raise ValueError(f"can't find Oracle site number in {url}")
    return parts.netloc, m.group(1), m.group(2)


def oracle_job_url(host: str, lang: str, site: str, req_id: str) -> str:
    return f"https://{host}/hcmUI/CandidateExperience/{lang}/sites/{site}/job/{req_id}"


def fetch_oracle(f: Fetcher, company: Company, max_jobs: int) -> list[Job]:
    """Oracle Cloud HCM careers sites (McDermott and others) - built by JavaScript,
    so read the same JSON feed the page itself loads."""
    host, lang, site = oracle_site(company.url)
    jobs: list[Job] = []
    offset = 0
    while offset < max_jobs:
        api = (f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
               f"?onlyData=true&expand=requisitionList.secondaryLocations"
               f"&finder=findReqs;siteNumber={site},limit={ORACLE_PAGE},offset={offset},sortBy=POSTING_DATES_DESC")
        data = f.get_json(api)
        block = (data.get("items") or [{}])[0]
        reqs = block.get("requisitionList") or []
        for r in reqs:
            rid = str(r.get("Id") or "")
            locs = [r.get("PrimaryLocation") or ""]
            locs += [(x or {}).get("Name", "") for x in r.get("secondaryLocations") or []]
            jobs.append(Job(
                company=company.name,
                title=(r.get("Title") or "").strip(),
                url=oracle_job_url(host, lang, site, rid),
                location="; ".join(x for x in locs if x),
                posted=r.get("PostedDate") or "",
                id=rid or (r.get("Title") or ""),
            ))
        offset += ORACLE_PAGE
        if len(reqs) < ORACLE_PAGE or offset >= (block.get("TotalJobsCount") or 0):
            break
    return jobs


# ------------------------------------------------------- SAP SuccessFactors
SF_LOC_TAIL_RE = re.compile(r"\s*\(([^()]*)\)\s*$")
# Translated copies of one SuccessFactors posting put a "Job title:" label in front of the
# title (FrieslandCampina: "Functietitel: HSE Officer", "Titre: HSE Officer", "职位名称: ...").
SF_TITLE_LABEL_RE = re.compile(
    r"^\s*(?:job\s*title|position\s*title|functietitel|functienaam|titre(?:\s+du\s+poste)?|"
    r"intitul[ée]\s+du\s+poste|stellenbezeichnung|stellentitel|jobtitel|titolo(?:\s+della\s+posizione)?|"
    r"t[íi]tulo(?:\s+del?\s+(?:puesto|cargo|vaga))?|cargo|nazwa\s+stanowiska|munkak[öo]r\s+megnevez[ée]se|"
    r"ch[ứu]c\s+v[ụu]|职位名称|職位名稱|職種名|직무명|n[áa]zev\s+pozice|denumirea\s+postului|"
    r"[čc]asovni\s+naziv|befattning|stillingstitel|jobbtittel|ty[öo]nimike|pozisyon)\s*[:：]\s*",
    re.I,
)


def _country_names(loc: str) -> str:
    """'Utrecht, NL' -> 'Utrecht, NL, Netherlands' so the country filters can match."""
    from .enrich import COUNTRIES  # local import keeps module load order simple
    parts = [p.strip() for p in loc.split(",") if p.strip()]
    if parts and parts[-1].upper() in COUNTRIES:
        return ", ".join(parts + [COUNTRIES[parts[-1].upper()]])
    return loc


def fetch_successfactors(f: Fetcher, company: Company, max_jobs: int) -> list[Job]:
    """SAP SuccessFactors career sites (jobs.<company>.com with rmkcdn.successfactors.com).

    Their /sitemap.xml is really an RSS feed with every open job: title, link,
    location and the full description - so one request covers the whole site.
    """
    parts = urlsplit(company.url)
    base = f"{parts.scheme or 'https'}://{parts.netloc}"
    # ?employer=DFE keeps only that employer's jobs on a site shared by a group of companies
    employer = ((parse_qs(parts.query).get("employer") or [""])[0]).lower()
    soup, first_exc, empty_feed = None, None, False
    for path in ("/sitemap.xml", "/sitemal.xml"):
        try:
            cand = BeautifulSoup(f.get(base + path).text, "xml")
        except Exception as exc:
            # report the /sitemap.xml error: /sitemal.xml is only a fallback and 404s/500s on most
            # sites - if /sitemap.xml answered (just not with jobs), say "no feed" instead
            if path == "/sitemap.xml":
                first_exc = exc
            continue
        if cand.find("item") or any("/job/" in (l.get_text() or "") for l in cand.find_all("loc")[:2000]):
            soup = cand
            break
        # an empty <urlset/> or an <rss> without items is a feed with no open jobs right now
        # (careers.mbholdingco.com in Dec 2026), not a missing feed
        if path == "/sitemap.xml" and ((cand.find("urlset") and not cand.find("url"))
                                       or (cand.find("rss") and not cand.find("item"))):
            empty_feed = True
    if soup is None:
        if empty_feed:
            return []
        if first_exc:
            raise first_exc
        raise ValueError(f"no SuccessFactors job feed at {base}/sitemap.xml or /sitemal.xml")
    jobs: list[Job] = []
    flags: list[bool] = []  # title had a translated "Job title:" label
    if not soup.find("item"):  # plain sitemap: job URLs only
        for loc in soup.find_all("loc"):
            u = loc.get_text(strip=True)
            if "/job/" in u:
                jobs.append(Job(company=company.name, title=title_from_url(u), url=u.split("?")[0], id=u.split("?")[0]))
        return jobs
    for item in soup.find_all("item"):
        link = (item.find("link").get_text(strip=True) if item.find("link") else "")
        if "/job/" not in link:
            continue
        emp = item.find("g:employer") or item.find("employer")
        if employer and employer not in (emp.get_text(" ", strip=True).lower() if emp else ""):
            continue
        title = item.find("title").get_text(" ", strip=True) if item.find("title") else ""
        labelled = bool(SF_TITLE_LABEL_RE.match(title))
        title = SF_TITLE_LABEL_RE.sub("", title, count=1)
        loc_tag = item.find("g:location") or item.find("location")
        loc = loc_tag.get_text(" ", strip=True) if loc_tag else ""
        m = SF_LOC_TAIL_RE.search(title)
        if m and (not loc or m.group(1).strip() == loc):
            loc = loc or m.group(1).strip()
            title = title[: m.start()].strip()
        desc_tag = item.find("description")
        desc = ""
        if desc_tag:
            desc = BeautifulSoup(BeautifulSoup(desc_tag.get_text(), "lxml").get_text(" "), "lxml").get_text(" ", strip=True)
        gid = item.find("g:id") or item.find("guid")
        pub = item.find("pubDate")
        jobs.append(Job(
            company=company.name,
            title=title,
            url=link.split("?")[0],
            location=_country_names(loc),
            posted=pub.get_text(strip=True) if pub else "",
            id=(gid.get_text(strip=True) if gid else "") or link.split("?")[0],
            description=desc if len(desc) >= 400 else "",
        ))
        flags.append(labelled)
    return _drop_sf_translations(jobs, flags)


def _drop_sf_translations(jobs: list[Job], labelled: list[bool]) -> list[Job]:
    """One job per translated set: copies whose title had a "Job title:" label are dropped
    when an unlabelled posting (or an earlier copy) has the same title and location."""
    key = lambda j: (j.title.lower(), j.location.lower())  # noqa: E731
    plain = {key(j) for j, lab in zip(jobs, labelled) if not lab}
    out, seen = [], set()
    for j, lab in zip(jobs, labelled):
        if lab and (key(j) in plain or key(j) in seen):
            continue
        seen.add(key(j))
        out.append(j)
    return out


# ---------------------------------------------------------------- Eightfold
EIGHTFOLD_PAGE = 10  # the search API returns 10 positions per request


def fetch_eightfold(f: Fetcher, company: Company, max_jobs: int) -> list[Job]:
    """Eightfold career sites (<x>.eightfold.ai or a custom domain like careers.teva).

    The careers URL must carry ?domain=<company domain>; add &location=Netherlands
    to only read jobs in one country (much faster for big companies).
    """
    parts = urlsplit(company.url)
    q = parse_qs(parts.query)
    domain = (q.get("domain") or [""])[0]
    if not domain:
        raise ValueError(f"Eightfold URL needs ?domain=...: {company.url}")
    location = (q.get("location") or [""])[0]
    host = f"{parts.scheme or 'https'}://{parts.netloc}"
    jobs: list[Job] = []
    start = 0
    legacy = False
    while start < max_jobs:
        params = {"domain": domain, "start": start, "num": EIGHTFOLD_PAGE, "query": "",
                  "location": location, "sort_by": "timestamp"}
        if not legacy:
            try:
                data = f.get_json(f"{host}/api/pcsx/search?" + urlencode(params))
                block = data.get("data") or {}
            except requests.HTTPError:
                legacy = True  # tenant not migrated yet -> older API
        if legacy:
            block = f.get_json(f"{host}/api/apply/v2/jobs?" + urlencode(params))
        positions = block.get("positions") or []
        for p in positions:
            path = p.get("positionUrl") or p.get("canonicalPositionUrl") or f"/careers/job/{p.get('id')}"
            url = path if path.startswith("http") else f"{host}{path}"
            if "domain=" not in url:
                url += ("&" if "?" in url else "?") + f"domain={domain}"
            locs = p.get("locations") or [p.get("location") or ""]
            jobs.append(Job(
                company=company.name,
                title=(p.get("name") or "").strip(),
                url=url,
                location="; ".join(x for x in locs if x),
                posted=str(p.get("postedTs") or p.get("t_create") or ""),
                id=str(p.get("id") or url),
            ))
        start += len(positions) or EIGHTFOLD_PAGE
        if not positions or start >= (block.get("count") or 0):
            break
    return jobs


# ----------------------------------------------------------------- sitemap
ID_TOKEN_RE = re.compile(r"^(?:[a-z]{0,4}\d[\w]*|[0-9a-f]{8,}|[0-9a-f-]{20,})$", re.I)


# a language-country tag at the end of a slug: '…/young-graduate-process-engineer_96991_nl-nl'
_SLUG_LOCALE_TAIL_RE = re.compile(
    r"[-_](?:nl|en|fr|de|es|it|pt|pl|cs|da|sv|fi|hu|ro)[-_](?:nl|be|gb|uk|us|fr|de|lu|ch|at|es|it|pt|pl|cz|dk|se|fi|hu|ro|ie)$",
    re.I,
)


def title_from_url(url: str) -> str:
    """'…/jobs/12345/process-engineer-rotterdam-r0123' -> 'Process Engineer Rotterdam'."""
    segs = [s for s in urlsplit(url).path.split("/") if s]
    best = ""
    for seg in segs:
        seg = re.sub(r"\.(html?|aspx|php)$", "", seg, flags=re.I)
        seg = _SLUG_LOCALE_TAIL_RE.sub("", seg)  # '…_96991_nl-nl' (UNILIN) -> no 'nl nl' in the title
        words = [w for w in re.split(r"[-_+]|%20", seg) if w and not ID_TOKEN_RE.match(w)]
        cand = " ".join(words)
        if len(cand) > len(best) and len(words) >= 2:
            best = cand
    if not best and segs:  # one-word slug: "projectmanager-1" -> "Projectmanager"
        last = re.sub(r"\.(html?|aspx|php)$", "", segs[-1], flags=re.I)
        best = " ".join(w for w in re.split(r"[-_+]|%20", last) if w and not ID_TOKEN_RE.match(w)) or segs[-1]
    best = unquote(best)  # "S%C3%A3o-Paulo-%28SP%29" -> "São Paulo (SP)"
    return best[:1].upper() + best[1:]


# the code may be followed by a short number ("…-ZFEAZ-3", TMC), a language tag and .html
# ("…-29198-en-us.html", Danone)
_SLUG_ID_RE = re.compile(r"[-_]([A-Za-z0-9]{5,})(?:-(\d{1,2}))?(?:[-_][a-z]{2}[-_][a-z]{2})?(?:\.html?)?/?$")
_LANG_SEG_RE = re.compile(r"^([a-z]{2})(?:[-_][a-zA-Z]{2})?$")


def _slug_id(url: str) -> str:
    """The job's own code at the end of its link ('…/supply-chain-engineer-cTEAV' -> 'cTEAV'), or ''."""
    m = _SLUG_ID_RE.search(urlsplit(url).path)
    if not m:
        return ""
    tok, num = m.group(1), m.group(2)
    full = f"{tok}-{num}" if num else tok
    if re.search(r"\d", tok) or re.search(r"[a-z][A-Z]", tok):
        return full
    if num and tok.isupper():
        return full  # an all-capitals code with a number after it: '…-ZFEAZ-3'
    return ""


def _caps_code(url: str) -> str:
    """A 5-letter all-capitals code after lower-case words ('…/ingegnere-della-supply-chain-ZFEAZ').

    Weaker than _slug_id (it could be a word like 'SCADA'), so it is only used to drop a copy
    of a job under a foreign-language section when the same code is also listed without one.
    """
    seg = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
    m = re.fullmatch(r"([a-z0-9à-ÿ]+(?:-[a-z0-9à-ÿ]+)*)-([A-Z]{5})", seg)
    return m.group(2) if m else ""


def dedupe_translations(urls: list[str]) -> list[str]:
    """One link per job when a sitemap lists the same vacancy in several languages or sections.

    '/careers/x-cTEAV', '/nl/vacatures/x-cTEAV' and '/fr/carrieres/y-cTEAV' are one job. The
    link kept is always the same one (no foreign-language prefix, then shortest), so it
    doesn't flip between runs and look new.
    """
    def rank(u: str) -> tuple:
        segs = [s for s in urlsplit(u).path.split("/") if s]
        m = _LANG_SEG_RE.match(segs[0]) if len(segs) > 1 else None
        foreign = bool(m and m.group(1) not in ("en", "nl"))
        return (foreign, len(u), u)

    best: dict[tuple, str] = {}
    for u in urls:
        tok = _slug_id(u)
        if tok:
            key = (urlsplit(u).netloc.lower(), tok)
            if key not in best or rank(u) < rank(best[key]):
                best[key] = u
    keep = set(best.values())
    out = [u for u in urls if not _slug_id(u) or u in keep]
    # '/it/carriere/x-ZFEAZ' is the Italian copy of '/careers/y-ZFEAZ' (TMC)
    plain = {(urlsplit(u).netloc.lower(), _caps_code(u)) for u in out if _caps_code(u) and not rank(u)[0]}
    return [u for u in out if not (rank(u)[0] and (urlsplit(u).netloc.lower(), _caps_code(u)) in plain)]


_DETAIL_SEG_RE = re.compile(r"^(?:job|jobs|vacancy|vacature|position|offre)[-_]?details?$", re.I)


def prefer_detail_pages(urls: list[str], min_detail: int = 3) -> list[str]:
    """Keep only the /job-detail/ pages when a sitemap has them.

    Agency sitemaps (Michael Page: /job-detail/<title>/ref/jn-...) also list search
    pages per category and region (/jobs/procurement-supply-chain/netherlands) that look
    like job slugs. When enough explicit detail pages exist, the others are listings.
    """
    def is_detail(u: str) -> bool:
        return any(_DETAIL_SEG_RE.match(seg) for seg in urlsplit(u).path.split("/") if seg)
    detail = [u for u in urls if is_detail(u)]
    return detail if len(detail) >= min_detail else urls


def fetch_sitemap(f: Fetcher, company: Company) -> list[Job]:
    from .discover import collect_sitemap_jobs  # avoid import cycle
    urls = dedupe_translations(prefer_detail_pages(collect_sitemap_jobs(f, company.url, strict=True)))[:5000]
    return [Job(company=company.name, title=title_from_url(u), url=u, id=u) for u in urls]


# -------------------------------------------------------------- plain HTML
JOBLINK_RE = re.compile(
    r"(job|jobs|vacat|vacanc|position|opening|requisition|stelle|phd-project|/o/|/vacature|careers?[^/]*/[^/?]+/?(?:\?|$)|/hiring/[^/?]+/?(?:\?|$)|werken-?bij[^/]*/[^/?]+/?(?:\?|$)|join-?us/[^/?]+/?(?:\?|$)|offres?-(?:d-?|de-)?emplois?/[^/?]+/?(?:\?|$)|/offers?/[^/?]+/?(?:\?|$)|/banen/[^/?]+)",
    re.I,
)
# job pages on an ATS host whose path has no job word (Emply: neonl.career.emply.com/ad/<title>/<code>/nl)
ATS_JOBLINK_RE = re.compile(r"\.emply\.com/ad/[^/?]+", re.I)
# a link back to the listing page itself that only sets filters or paging
# ("…/vacatures?f[0]=field:254", "?region=…&page=2") is not a job; "?id=123" can be
_ID_PARAM_RE = re.compile(r"(^|_)(id|job|jobid|vacancy|vacature|vacatureid|req|reqid|position|positionid|ref)$", re.I)
# job-alert sign-ups, RSS feed pages and saved-jobs baskets are not jobs (Talentsoft:
# /offre-de-emploi/tous-les-flux-rss.aspx, /job/all-rss-feeds.aspx, /job/my-basket-of-jobs.aspx)
_ALERT_PATH_RE = re.compile(r"(?:job|vacature|vacancy)[-_]?alerts?/?$|[/-]rss(?:[-_]feeds?)?(?:\.\w+)?/?$|"
                            r"basket-of-jobs(?:\.\w+)?/?$", re.I)


def _is_filter_link(parts, base_url: str) -> bool:
    base = urlsplit(base_url)
    if parts.netloc != base.netloc or parts.path.rstrip("/") != base.path.rstrip("/") or not parts.query:
        return False
    keys = [k for k, _ in parse_qsl(parts.query, keep_blank_values=True)]
    return not any(_ID_PARAM_RE.search(k) for k in keys)


# "Read more" button text inside a job card link: "Ingénieur fiabilité Voir l'offre" -> the title
CTA_TAIL_RE = re.compile(r"\s+(?:voir l['’]offre|read more|view job|view vacancy|lees meer|bekijk vacature|meer info|more information)\s*$", re.I)
NAV_WORDS = {
    "jobs", "vacancies", "vacatures", "careers", "carrière", "all jobs", "alle vacatures",
    "search jobs", "view all jobs", "job search", "apply", "apply now", "solliciteer",
    "solliciteren", "read more", "lees meer", "meer info", "more", "home", "next", "previous",
    "volgende", "vorige", "login", "sign in", "inloggen", "job alert", "job alerts",
    "open sollicitatie", "open application", "students", "graduates", "werken bij",
    "back", "< back", "« back",
}
# Avature job searches (koch.avature.net, jobs.totalenergies.com) put a language-named
# "En US" link to each job's apply step next to the job: the job is its JobDetail link
_APPLY_STEP_RE = re.compile(r"/ApplicationMethods/?$", re.I)


HOMERUN_JOB_RE = re.compile(r"^/[a-z0-9][a-z0-9-]*[a-z0-9](?:/[a-z]{2})?/?$", re.I)


def _is_homerun(soup, base_url: str) -> bool:
    """Homerun job boards (x.homerun.co or a custom jobs.company.com domain): jobs live at /<slug>[/en]."""
    return urlsplit(base_url).netloc.endswith("homerun.co") or bool(
        soup.find("meta", attrs={"name": "homerun:company_id"}) or soup.find("meta", attrs={"property": "homerun:company_id"}))


JOBTOOLZ_JOB_RE = re.compile(r"^/[a-z]{2}/[a-z0-9][a-z0-9-]*[a-z0-9]/?$", re.I)
JOBTOOLZ_NOT_JOBS = re.compile(r"spontan|spontaneous|spontanee|spontanée|cookie|privacy|disclaimer", re.I)


def _is_jobtoolz(soup, base_url: str) -> bool:
    """Jobtoolz boards (x.jobtoolz.com or a custom jobs.company.be domain): jobs live at /<lang>/<slug>."""
    if urlsplit(base_url).netloc.endswith("jobtoolz.com"):
        return True
    for tag in soup.find_all(["meta", "link"]):
        ref = tag.get("content") or tag.get("href") or ""
        if isinstance(ref, str) and ("images.jobtoolz.com" in ref or "jobtoolz-assets" in ref):
            return True
    return False


# link text that is only a button: the job's title then comes from its link
CTA_ONLY = {"apply", "apply now", "apply here", "solliciteer", "solliciteer nu", "solliciteren", "read more",
            "lees meer", "bekijk vacature", "bekijk deze vacature", "view job", "view vacancy", "voir l'offre"}
_CTA_SQUASHED = {re.sub(r"\s+", "", c) for c in CTA_ONLY}
_JOB_CTA_SQUASHED = {re.sub(r"\s+", "", c) for c in
                     ("bekijk vacature", "bekijk deze vacature", "view job", "view vacancy", "voir l'offre")}
# a plain "Read more" button counts as a job link when its link ends in a job title
# (PureBlue: "Lees meer" -> /nl/process-engineer, next to product pages at /nl/<slug>)
_READ_MORE_SQUASHED = {re.sub(r"\s+", "", c) for c in ("read more", "lees meer", "meer info")}
ROLE_SLUG_RE = re.compile(
    r"(?:^|-)(?:engineer|ingenieur|manager|operator|technician|technicus|monteur|analyst|specialist|"
    r"scientist|chemist|chemicus|coordinator|co[oö]rdinator|adviseur|advisor|planner|inspector|"
    r"internship|intern|stage|stagiair|trainee|werkvoorbereider|projectleider|laborant|"
    r"medewerker)(?:-\d{1,3})?$", re.I)
_LETTER_SPACED_RE = re.compile(r"^(?:\S ){3,}\S$")  # "A p p l y N o w" (one element per letter)
# a filter link's text ends in its number of hits: 'Environmental Consultant (1)'
_FACET_COUNT_RE = re.compile(r"\(\d+\)\s*$")
_LISTING_SEG_RE = re.compile(r"^(jobs?|vacatures?|vacanc(y|ies)|careers?|carriere|werken-bij|positions?|openings?)$", re.I)


# template text in a job card that the page had not filled in yet (Cornerstone: "***JOB TITLE***")
PLACEHOLDER_TITLE_RE = re.compile(r"^[\W_]*job[\W_]*title[\W_]*$|\{\{.*\}\}", re.I)


def parse_html_jobs(html: str, base_url: str, company: str) -> list[Job]:
    soup = BeautifulSoup(html, "lxml")
    homerun = _is_homerun(soup, base_url)
    jobtoolz = _is_jobtoolz(soup, base_url)
    base_tag = soup.find("base", href=True)
    if base_tag:  # <base href> changes how relative links resolve
        base_url = urljoin(base_url, base_tag["href"].strip())
    for tag in soup(["script", "style", "noscript", "header", "footer", "nav"]):
        tag.decompose()
    jobs: dict[str, Job] = {}
    from_cta: set[str] = set()
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        text = " ".join(a.get_text(" ", strip=True).split())
        if _LETTER_SPACED_RE.match(text):
            text = " ".join(a.get_text("").split()) or text
        if not text:
            text = (a.get("title") or a.get("aria-label") or "").strip()
        if not text and a.parent is not None:
            # an empty link laid over a whole card (AcademicTransfer: <a class="absolute inset-0">
            # next to the card's <h3>): the card's own heading is the title
            card = a.parent
            if card is not None and len(card.find_all("a", href=True)) <= 3:
                h = card.find(["h2", "h3", "h4"])
                text = " ".join(h.get_text(" ", strip=True).split()) if h else ""
        # a whole card inside the link (title + teaser text): the heading in it is the job title
        # (bold text only counts when the link text is too long to be a title itself)
        # the most prominent heading, not the first: Huvepharma cards put a small <h6> category
        # ('Finance') above the <h3> job title
        heads = [h for h in a.find_all(["h1", "h2", "h3", "h4", "h5", "h6"])
                 if 6 <= len(h.get_text(" ", strip=True)) <= 140]
        head = (min(heads, key=lambda h: h.name) if heads else a.find(["h1", "h2", "h3", "h4", "h5", "h6"])) \
            or (a.find(["strong", "b"]) if len(text) > 140 else None)
        head_text = " ".join(head.get_text(" ", strip=True).split()) if head else ""
        if head_text != text and 6 <= len(head_text) <= 140 and head_text.lower() not in NAV_WORDS:
            text = head_text
        text = CTA_TAIL_RE.sub("", text)
        squashed = re.sub(r"[\s.!>»→]+", "", text.lower())
        cta = squashed in _CTA_SQUASHED
        if not cta and (not (6 <= len(text) <= 140) or text.lower() in NAV_WORDS):
            continue
        if PLACEHOLDER_TITLE_RE.search(text):
            continue  # a card not filled in yet; read it next run, or its real title never alerts
        if _FACET_COUNT_RE.search(text) and _LISTING_SEG_RE.match(urlsplit(href).path.rstrip("/").rsplit("/", 1)[-1]):
            continue  # a search filter with its hit count (aecom.jobs: 'Environmental Consultant (1)' -> /job-titles/<x>/jobs/)
        absolute = urljoin(base_url, href).split("#")[0]
        if absolute.rstrip("/") == base_url.rstrip("/"):
            continue
        parts = urlsplit(absolute)
        if (_is_filter_link(parts, base_url) or _ALERT_PATH_RE.search(parts.path)
                or _APPLY_STEP_RE.search(parts.path)):
            continue
        homerun_job = homerun and parts.netloc == urlsplit(base_url).netloc and HOMERUN_JOB_RE.match(parts.path)
        jobtoolz_job = (jobtoolz and parts.netloc == urlsplit(base_url).netloc and
                        JOBTOOLZ_JOB_RE.match(parts.path) and not JOBTOOLZ_NOT_JOBS.search(parts.path))
        # a "Bekijk vacature" / "View job" button names a job whatever its link looks like
        # (HKB: /nl/projectmanager-1); "Read more" alone does not
        same_host = parts.netloc == urlsplit(base_url).netloc
        last_seg = ([x for x in parts.path.split("/") if x][-1:] or [""])[0]
        job_button = cta and same_host and (squashed in _JOB_CTA_SQUASHED or (
            squashed in _READ_MORE_SQUASHED and bool(ROLE_SLUG_RE.search(last_seg))))
        if (not homerun_job and not jobtoolz_job and not job_button
                and not JOBLINK_RE.search(parts.path + "?" + parts.query)
                and not ATS_JOBLINK_RE.search(parts.netloc + parts.path)):
            continue
        if homerun_job:  # /operator/en and /operator are the same job
            absolute = f"{parts.scheme}://{parts.netloc}" + re.sub(r"/[a-z]{2}/?$", "", parts.path.rstrip("/"))
        if cta:
            last = [x for x in parts.path.split("/") if x][-1:] or [""]
            if not last[0] or _LISTING_SEG_RE.match(last[0]):
                continue
            if absolute in jobs:
                continue  # a real title for this link was already found
            jobs[absolute] = Job(company=company, title=title_from_url(absolute), url=absolute, id=absolute)
            from_cta.add(absolute)
            continue
        if absolute in from_cta:  # the button came first; the card's own title link is better
            from_cta.discard(absolute)
            jobs[absolute] = Job(company=company, title=text, url=absolute, id=absolute)
            continue
        jobs.setdefault(absolute, Job(company=company, title=text, url=absolute, id=absolute))
    return list(jobs.values())


NEXT_WORDS = {"next", "next page", "volgende", "volgende pagina", "suivant", "page suivante",
              "weiter", "nächste", "›", "»", ">", "→"}
MAX_PAGES = 6


def find_next_page(html: str, base_url: str) -> str | None:
    """URL of the next results page on a paginated careers page, if any."""
    soup = BeautifulSoup(html, "lxml")
    base_tag = soup.find("base", href=True)
    if base_tag:
        base_url = urljoin(base_url, base_tag["href"].strip())
    cand = soup.find(["a", "link"], rel=lambda r: r and "next" in (r if isinstance(r, list) else [r]))
    if not cand:
        for a in soup.find_all("a", href=True):
            label = " ".join(a.get_text(" ", strip=True).split()).lower()
            aria = (a.get("aria-label") or a.get("title") or "").lower()
            if label in NEXT_WORDS or aria.startswith(("next", "volgende", "suivant", "go to next")):
                cand = a
                break
    if not cand or not cand.get("href") or cand["href"].startswith(("#", "javascript:")):
        return None
    nxt = urljoin(base_url, cand["href"].strip()).split("#")[0]
    if urlsplit(nxt).netloc != urlsplit(base_url).netloc or nxt.rstrip("/") == base_url.rstrip("/"):
        return None
    return nxt


def fetch_html(f: Fetcher, company: Company) -> tuple[list[Job], str]:
    method = "html"
    jobs: list[Job] = []
    if company.render != "always":
        try:
            resp = f.get(company.url)
        except (requests.HTTPError, requests.exceptions.SSLError, requests.ConnectionError) as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            blocked = status in (401, 403, 429, 503) or not isinstance(exc, requests.HTTPError)
            if not (blocked and company.render != "never" and f.allow_render):
                raise
            log.info("    %s: plain request failed (%s) - using the browser", company.name, status or type(exc).__name__)
            html = f.render(company.url)
            jobs = parse_html_jobs(html, getattr(f, "last_render_url", None) or company.url, company.name)
            return jobs, "rendered"
        found = {j.url: j for j in parse_html_jobs(resp.text, resp.url, company.name)}
        # follow "next page" links so jobs beyond page 1 aren't missed
        url, html, seen_pages = resp.url, resp.text, {resp.url}
        for _ in range(MAX_PAGES - 1):
            nxt = find_next_page(html, url)
            if not nxt or nxt in seen_pages:
                break
            seen_pages.add(nxt)
            try:
                r = f.get(nxt)
            except Exception as exc:
                log.debug("%s: next page failed: %s", company.name, exc)
                break
            url, html = r.url, r.text
            page_jobs = parse_html_jobs(html, url, company.name)
            if not any(j.url not in found for j in page_jobs):
                break  # same jobs again -> pagination isn't really advancing
            for j in page_jobs:
                found.setdefault(j.url, j)
        jobs = list(found.values())
        if len(seen_pages) > 1:
            method = f"html ({len(seen_pages)} pages)"
    if company.render == "always" or (company.render == "auto" and not jobs and f.allow_render):
        html = f.render(company.url)
        jobs = parse_html_jobs(html, getattr(f, "last_render_url", None) or company.url, company.name)
        method = "rendered"
    return jobs, method


# ------------------------------------------------- live page next to a sitemap
def _job_path_prefix(url: str) -> tuple[str, str]:
    """(host, path up to the first segment with a digit / the last one):
    '/vacature/786/young-professional' -> '/vacature', '/nl/vacatures/process-engineer' -> '/nl/vacatures'."""
    parts = urlsplit(url)
    segs = [s for s in parts.path.split("/") if s]
    keep = []
    for i, seg in enumerate(segs):
        if i == len(segs) - 1 or re.search(r"\d", seg):
            break
        keep.append(seg.lower())
    return parts.netloc.lower().removeprefix("www."), "/" + "/".join(keep)


def live_page_extras(f: Fetcher, company: Company, sitemap_jobs: list[Job]) -> list[Job]:
    """Jobs on the company's own careers page that its sitemap doesn't list (yet).

    Many sites rebuild their sitemap only once a day, so a job posted this morning
    is on the vacancy page but not in the sitemap until tonight. Only links that
    look like the sitemap's job pages (same host + path prefix) are taken, so menu
    and news links on the page don't turn into fake jobs. Plain HTTP only - no browser.
    """
    import dataclasses
    from collections import Counter

    if not sitemap_jobs or not company.url or company.url.lower().endswith(".xml"):
        return []
    counts = Counter(_job_path_prefix(j.url) for j in sitemap_jobs)
    floor = max(2, len(sitemap_jobs) // 5)
    patterns = {p for p, n in counts.items() if n >= floor} or {counts.most_common(1)[0][0]}
    known = {j.url.rstrip("/") for j in sitemap_jobs}
    page_jobs, _ = fetch_html(f, dataclasses.replace(company, render="never"))
    extras = []
    for j in page_jobs:
        if j.url.rstrip("/") in known:
            continue
        if _job_path_prefix(j.url) in patterns:
            extras.append(j)
    return extras


# ---------------------------------------------------------------- dispatch
def check_company(f: Fetcher, company: Company, max_jobs: int = 200) -> CheckResult:
    adapter = company.adapter if company.adapter != "auto" else detect_adapter(company.url)
    try:
        if adapter == "workday":
            return CheckResult(company, fetch_workday(f, company, max_jobs), method=adapter)
        if adapter == "greenhouse":
            return CheckResult(company, fetch_greenhouse(f, company), method=adapter)
        if adapter == "recruitee":
            return CheckResult(company, fetch_recruitee(f, company), method=adapter)
        if adapter == "smartrecruiters":
            return CheckResult(company, fetch_smartrecruiters(f, company), method=adapter)
        if adapter == "workable":
            return CheckResult(company, fetch_workable(f, company), method=adapter)
        if adapter == "lever":
            return CheckResult(company, fetch_lever(f, company), method=adapter)
        if adapter == "personio":
            return CheckResult(company, fetch_personio(f, company), method=adapter)
        if adapter == "oracle":
            return CheckResult(company, fetch_oracle(f, company, max_jobs), method=adapter)
        if adapter == "successfactors":
            return CheckResult(company, fetch_successfactors(f, company, max_jobs), method=adapter)
        if adapter == "eightfold":
            return CheckResult(company, fetch_eightfold(f, company, max_jobs), method=adapter)
        if adapter == "ashby":
            return CheckResult(company, fetch_ashby(f, company), method=adapter)
        if adapter == "pinpoint":
            return CheckResult(company, fetch_pinpoint(f, company), method=adapter)
        if adapter == "hibob":
            return CheckResult(company, fetch_hibob(f, company), method=adapter)
        if adapter == "sitemap":
            return CheckResult(company, fetch_sitemap(f, company), method=adapter)
        if adapter == "vacancyapi":
            return CheckResult(company, fetch_vacancyapi(f, company, max_jobs), method=adapter)
        jobs, method = fetch_html(f, company)
        return CheckResult(company, jobs, method=method)
    except Exception as exc:  # one broken site must never stop the run
        log.warning("%s: %s", company.name, exc)
        return CheckResult(company, error=f"{type(exc).__name__}: {exc}", method=adapter)
