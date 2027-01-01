"""Offline tests: no network needed."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from jobwatch import notify
from jobwatch.adapters import (
    check_company,
    detect_adapter,
    parse_html_jobs,
    workday_endpoint,
    workday_facets,
)
from jobwatch.cli import main
from jobwatch.config import Settings, load_companies, load_settings
from jobwatch.filters import is_relevant
from jobwatch.models import Company, Job
from jobwatch.state import State

ROOT = Path(__file__).resolve().parent.parent


# ------------------------------------------------------------------ config
def test_shipped_config_and_companies_load():
    s = load_settings(ROOT / "config.yaml")
    assert "engineer" in s.include_keywords and "senior" in s.exclude_keywords
    companies = load_companies(ROOT / "companies.csv")
    assert len(companies) >= 150
    assert all(c.url for c in companies if c.enabled)
    # job boards must be switched off
    assert not any("linkedin.com" in c.url for c in companies if c.enabled)


# --------------------------------------------------------------- detection
@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://huntsman.wd1.myworkdayjobs.com/Huntsman", "workday"),
        ("https://job-boards.greenhouse.io/avantium", "greenhouse"),
        ("https://resatohydrogentechnology.recruitee.com/", "recruitee"),
        ("https://careers.smartrecruiters.com/aviko", "smartrecruiters"),
        ("https://apply.workable.com/circularise/", "workable"),
        ("https://www.werkenbijtauw.nl/vacatures/", "html"),
    ],
)
def test_detect_adapter(url, expected):
    assert detect_adapter(url) == expected


def test_workday_endpoint_skips_locale():
    api, public, site = workday_endpoint("https://iff.wd5.myworkdayjobs.com/en-US/IFF_Careers")
    assert api == "https://iff.wd5.myworkdayjobs.com/wday/cxs/iff/IFF_Careers/jobs"
    assert public == "https://iff.wd5.myworkdayjobs.com/IFF_Careers"
    assert site == "IFF_Careers"


def test_workday_endpoint_reads_myworkdaysite_links():
    url = "https://wd1.myworkdaysite.com/en-US/recruiting/abinbev/EUR"
    assert detect_adapter(url) == "workday"
    api, public, site = workday_endpoint(url)
    assert api == "https://wd1.myworkdaysite.com/wday/cxs/abinbev/EUR/jobs"
    assert public == "https://wd1.myworkdaysite.com/recruiting/abinbev/EUR"
    assert site == "EUR"


# -------------------------------------------------------------------- HTML
HTML = """
<html><body>
<nav><a href="/vacatures">Vacatures</a></nav>
<h1>Onze vacatures</h1>
<ul>
 <li><a href="/vacatures/graduate-process-engineer-123">Graduate Process Engineer</a></li>
 <li><a href="https://example.com/job/senior-hse-manager">Senior HSE Manager</a></li>
 <li><a href="/vacatures/operator-5-ploegen">Operator 5-ploegen</a></li>
 <li><a href="/over-ons">Over ons en onze geschiedenis</a></li>
 <li><a href="/vacatures/graduate-process-engineer-123#apply">Apply</a></li>
 <li><a href="mailto:hr@example.com">Mail HR about jobs</a></li>
</ul>
<footer><a href="/jobs/privacy-statement">Privacy statement jobs</a></footer>
</body></html>
"""


def test_parse_html_jobs_finds_postings_only():
    jobs = parse_html_jobs(HTML, "https://example.com/vacatures", "Example")
    titles = sorted(j.title for j in jobs)
    assert titles == ["Graduate Process Engineer", "Operator 5-ploegen", "Senior HSE Manager"]
    assert all(j.url.startswith("https://example.com/") for j in jobs)


# ------------------------------------------------------------------ filter
@pytest.fixture
def settings():
    return load_settings(ROOT / "config.yaml")


@pytest.mark.parametrize(
    "title,location,ok",
    [
        ("Graduate Process Engineer", "", True),
        ("Junior Procestechnoloog", "Gorinchem", True),
        ("Process Safety Engineer", "Koog aan de Zaan, Netherlands", True),
        ("Senior Process Engineer", "", False),
        ("Operator 5-ploegen", "", False),
        ("Internship Chemical Engineering", "", False),
        ("Chemical Engineer", "Houston, TX", False),            # US state
            ("Chemical Engineer", "Ludwigshafen, Germany", False),  # foreign country
            ("Chemical Engineer", "Lyon, France", False),           # foreign country
            ("Chemical Engineer", "Kalundborg, Denmark", False),    # foreign country
            ("Chemical Engineer", "Tilburg Plant", True),           # unknown town -> keep
            ("Chemical Engineer", "Bergen op Zoom, NB", True),      # Dutch province code
        ("Chemical Engineer", "", True),                       # unknown location -> keep
        ("International Sales Manager", "", False),
        ("Finance Business Partner", "", False),               # no include keyword
        ("Reachtruckchauffeur in weert hvk", "", False),       # driver compound, despite "hvk"
        ("HVK Adviseur", "", True),                            # safety title still kept
        ("MAGAZIJNIER CHEMIE - VAST CONTRACT", "Beveren, Belgium", False),  # warehouse job
    ],
)
def test_is_relevant(settings, title, location, ok):
    assert is_relevant(Job("X", title, "u", location=location), settings) is ok


# ------------------------------------------------------------------- state
def test_state_baseline_then_detects_new(tmp_path):
    st = State(tmp_path / "s.json")
    a, b = Job("Co", "A", "u/a"), Job("Co", "B", "u/b")
    assert st.new_jobs("Co", [a]) == []          # first check = baseline, no alerts
    assert st.new_jobs("Co", [a, b]) == [b]      # B is new
    assert st.new_jobs("Co", [a, b]) == []       # nothing new
    st.save()
    st2 = State(tmp_path / "s.json")
    assert st2.new_jobs("Co", [a, b]) == []      # survives reload


def test_state_error_streak(tmp_path):
    st = State(tmp_path / "s.json")
    assert st.record_error("Co", "boom") == 1
    assert st.record_error("Co", "boom") == 2
    st.new_jobs("Co", [])
    assert st.data["companies"]["Co"]["consecutive_errors"] == 0


# ---------------------------------------------------------------- adapters
class FakeFetcher:
    allow_render = False

    def __init__(self, html=None, json_by_url=None, post=None):
        self.html, self.json_by_url, self.post = html, json_by_url or {}, post
        self.calls = []

    def get(self, url, **kw):
        self.calls.append(url)
        return type("R", (), {"text": self.html, "url": url})()

    def get_json(self, url, **kw):
        self.calls.append(url)
        return self.json_by_url[url]

    def post_json(self, url, payload):
        self.calls.append((url, payload["offset"]))
        return self.post(payload["offset"])

    def render(self, url):
        raise RuntimeError("no browser")

    def close(self):
        pass


def test_workday_paging_and_locations():
    pages = {
        0: {"total": 25, "jobPostings": [
            {"title": f"Engineer {i}", "externalPath": f"/job/NL/E{i}", "locationsText": "Tilburg, Netherlands"}
            for i in range(20)]},
        20: {"total": 25, "jobPostings": [
            {"title": "Chemical Engineer", "externalPath": "/job/x/1", "locationsText": "3 Locations"}]},
    }
    f = FakeFetcher(post=lambda off: pages[off])
    res = check_company(f, Company("IFF", "https://iff.wd5.myworkdayjobs.com/en-US/IFF_Careers"))
    assert not res.error and res.method == "workday"
    assert len(res.jobs) == 21
    assert res.jobs[-1].location == ""            # "3 Locations" blanked
    assert res.jobs[0].url == "https://iff.wd5.myworkdayjobs.com/IFF_Careers/job/NL/E0"


def test_workday_filters_from_link():
    assert workday_facets("https://nxp.wd3.myworkdayjobs.com/careers") == ({}, "")
    assert workday_facets("https://nxp.wd3.myworkdayjobs.com/careers?Location_Country=abc&Location_Country=def&q=process+engineer") == (
        {"Location_Country": ["abc", "def"]}, "process engineer")
    sent = []

    class F(FakeFetcher):
        def post_json(self, url, payload):
            sent.append((url, payload))
            return {"total": 1, "jobPostings": [{"title": "Process Engineer", "externalPath": "/job/Nijmegen/P_R1"}]}

    res = check_company(F(), Company("NXP", "https://nxp.wd3.myworkdayjobs.com/careers?Location_Country=abc"))
    assert not res.error and len(res.jobs) == 1
    assert sent[0][0] == "https://nxp.wd3.myworkdayjobs.com/wday/cxs/nxp/careers/jobs"
    assert sent[0][1]["appliedFacets"] == {"Location_Country": ["abc"]} and sent[0][1]["searchText"] == ""
    assert res.jobs[0].url == "https://nxp.wd3.myworkdayjobs.com/careers/job/Nijmegen/P_R1"


def test_workday_reads_only_wanted_countries():
    from jobwatch.adapters import workday_country_facet
    answer = {"total": 900, "jobPostings": [{"title": "Engineer US", "externalPath": "/job/US/1"}], "facets": [
        {"facetParameter": "jobFamilyGroup", "values": [{"descriptor": "Engineering", "id": "fam"}]},
        {"facetParameter": "locationMainGroup", "values": [
            {"facetParameter": "locationCountry", "descriptor": "Country", "values": [
                {"descriptor": "Netherlands", "id": "nl-id", "count": 40},
                {"descriptor": "Belgium", "id": "be-id", "count": 5},
                {"descriptor": "United States of America", "id": "us-id", "count": 800}]},
            {"facetParameter": "locations", "values": [{"descriptor": "Netherlands", "id": "city-ish"}]}]}]}
    assert workday_country_facet(answer, ["Netherlands", "Belgium"]) == {"locationCountry": ["nl-id", "be-id"]}
    assert workday_country_facet(answer, []) == {}
    assert workday_country_facet({"facets": []}, ["Netherlands"]) == {}

    sent = []

    class F(FakeFetcher):
        settings = Settings(workday_countries=["Netherlands", "Belgium"])

        def post_json(self, url, payload):
            sent.append(payload["appliedFacets"])
            if not payload["appliedFacets"]:
                return answer
            return {"total": 1, "jobPostings": [{"title": "Process Engineer", "externalPath": "/job/Delft/P_1"}]}

    res = check_company(F(), Company("Acme", "https://acme.wd3.myworkdayjobs.com/Ext"), 300)
    assert [j.title for j in res.jobs] == ["Process Engineer"]
    assert sent == [{}, {"locationCountry": ["nl-id", "be-id"]}]

    # no country filter on the site -> everything, as before; a filter in the link wins
    sent.clear()
    plain = {"total": 1, "jobPostings": [{"title": "Chemist", "externalPath": "/job/NL/C_1"}]}
    F.post_json = lambda self, url, payload: sent.append(payload["appliedFacets"]) or plain
    assert [j.title for j in check_company(F(), Company("Acme", "https://acme.wd3.myworkdayjobs.com/Ext")).jobs] == ["Chemist"]
    assert sent == [{}]
    sent.clear()
    check_company(F(), Company("Acme", "https://acme.wd3.myworkdayjobs.com/Ext?Location_Country=x"))
    assert sent == [{"Location_Country": ["x"]}]


DANONE_LIKE = """<html><head><meta property="og:title" content="Project Engineer"></head><body>
<select name="countryISO2C"><option>Select a location</option><option>Brazil</option><option>Netherlands</option></select>
<ul role="listbox"><li role="option">India</li><li role="option">Netherlands</li></ul>
<h1>Manufacturing</h1><h1>Project Engineer</h1>
<ul><li><span class="dn-jobdetails__countries"><img src="x.svg"> {country} </span></li>
<li><span class="dn-jobdetails__procedure-icon--city"> {city} </span></li></ul>
<p>{body}</p><p>No Brasil, recentemente unificamos nossas unidades.</p></body></html>"""


def test_job_page_location_from_detail_markup_not_country_picker():
    from jobwatch.enrich import parse_job_page
    from jobwatch.filters import location_verdict
    body = "We are looking for a Project Engineer to lead improvement projects in the factory. " * 8
    s = Settings(location_keywords=["netherlands", "haps"], foreign_location_keywords=["brazil", "south africa"])
    abroad = parse_job_page(DANONE_LIKE.format(country="South Africa", city="Boksburg", body=body))
    assert abroad["title"] == "Project Engineer"            # the h1 that og:title names, not the job family
    assert abroad["location"] == "Boksburg, South Africa"
    assert "Netherlands" not in abroad["description"]       # the country picker is not job text
    url = "https://careers.danone.com/br/pt/jobs/project-engineer-29198-en-us.html"
    job = Job("Danone", abroad["title"], url, location=abroad["location"], description=abroad["description"])
    assert location_verdict(job, s, use_page=True) == "drop"
    haps = parse_job_page(DANONE_LIKE.format(country="Netherlands", city="HAPS", body=body))
    assert haps["location"] == "HAPS, Netherlands"
    assert location_verdict(Job("Danone", "Project Engineer", url, location=haps["location"]), s) == "keep"
    # a page whose "location" element holds no place keeps location unknown
    plain = parse_job_page('<h1>Engineer</h1><button class="job-location-filter">Location</button>')
    assert plain["location"] == ""
    # Danone lists each job once per country site: keep one link
    from jobwatch.adapters import dedupe_translations
    assert dedupe_translations([url, "https://careers.danone.com/en-global/jobs/project-engineer-29198-en-us.html"]) == [
        "https://careers.danone.com/en-global/jobs/project-engineer-29198-en-us.html"]


def test_sitemap_keeps_one_link_per_translated_job():
    from jobwatch.adapters import dedupe_translations
    urls = [
        "https://www.themembercompany.com/nl/vacatures/supply-chain-engineer-cTEAV",
        "https://www.themembercompany.com/careers/supply-chain-engineer-cTEAV",
        "https://www.themembercompany.com/fr/carrieres/ingenieur-supply-chain-cTEAV",
        "https://www.processionals.nl/vacatures/energie-en-afval/qa-medewerker-a0wqd00000fqaazyah",
        "https://www.processionals.nl/vacatures/qa-medewerker-a0wqd00000fqaazyah",
        "https://x.nl/jobs/Process-Engineer", "https://x.nl/jobs/Chemical-Engineer",  # words, not codes
        "https://x.nl/jobs/operator-2026", "https://x.nl/jobs/engineer-2026",
        "https://y.nl/jobs/engineer-r12345", "https://z.nl/jobs/engineer-r12345",  # other site: own job
    ]
    assert dedupe_translations(urls) == [
        "https://www.themembercompany.com/careers/supply-chain-engineer-cTEAV",
        "https://www.processionals.nl/vacatures/qa-medewerker-a0wqd00000fqaazyah",
        "https://x.nl/jobs/Process-Engineer", "https://x.nl/jobs/Chemical-Engineer",
        "https://x.nl/jobs/operator-2026", "https://x.nl/jobs/engineer-2026",
        "https://y.nl/jobs/engineer-r12345", "https://z.nl/jobs/engineer-r12345",
    ]
    # the same link wins whatever order the sitemap lists them in
    assert dedupe_translations(list(reversed(urls[:3]))) == [urls[1]]


def test_sitemap_dedupes_capital_codes_with_a_number():
    # TMC links end in an all-capitals code plus a number; the Italian copy is the same job
    from jobwatch.adapters import dedupe_translations
    urls = [
        "https://www.themembercompany.com/it/carriere/ingegnere-di-supply-chain-ZFEAZ-3",
        "https://www.themembercompany.com/careers/supply-chain-engineer-ZFEAZ-3",
        "https://www.themembercompany.com/careers/traineeship-supply-chain-management-ZGEAZ-3",
        "https://x.nl/jobs/PROCESS-ENGINEER", "https://x.nl/jobs/SAFETY-ENGINEER",  # words, no number
        "https://x.nl/jobs/operator-12", "https://x.nl/jobs/engineer-12",
    ]
    assert dedupe_translations(urls) == urls[1:]


def test_sitemap_dedupes_foreign_copy_of_capital_code_without_number():
    # TMC also uses bare all-capitals codes: the French/Italian copies are the same job,
    # but two English jobs ending in the same capitals word stay separate
    from jobwatch.adapters import dedupe_translations
    urls = [
        "https://www.themembercompany.com/it/carriere/ingegnere-della-supply-chain-ZFEAZ",
        "https://www.themembercompany.com/fr/carrieres/ingenieur-supply-chain-ZFEAZ",
        "https://www.themembercompany.com/careers/supply-chain-engineer-ZFEAZ",
        "https://www.themembercompany.com/fr/carrieres/ingenieur-process-ZHEAB",  # only in French
        "https://x.nl/jobs/process-engineer-SCADA", "https://x.nl/jobs/maintenance-engineer-SCADA",
    ]
    assert dedupe_translations(urls) == urls[2:]


def test_greenhouse_recruitee_smartrecruiters():
    f = FakeFetcher(json_by_url={
        "https://boards-api.greenhouse.io/v1/boards/avantium/jobs":
            {"jobs": [{"id": 1, "title": "Process Engineer", "absolute_url": "https://g/1",
                       "location": {"name": "Amsterdam"}}]},
        "https://x.recruitee.com/api/offers/":
            {"offers": [{"id": 2, "title": "Junior Engineer", "careers_url": "https://r/2",
                         "city": "Assen", "country": "Netherlands"}]},
        "https://api.smartrecruiters.com/v1/companies/aviko/postings?limit=100":
            {"content": [{"id": "3", "name": "Graduate Engineer",
                          "location": {"city": "Steenderen", "country": "nl"}}]},
    })
    g = check_company(f, Company("Avantium", "https://job-boards.greenhouse.io/avantium"))
    r = check_company(f, Company("Resato", "https://x.recruitee.com/"))
    s = check_company(f, Company("Aviko", "https://careers.smartrecruiters.com/aviko"))
    assert [j.title for j in g.jobs + r.jobs + s.jobs] == ["Process Engineer", "Junior Engineer", "Graduate Engineer"]
    assert s.jobs[0].url == "https://jobs.smartrecruiters.com/aviko/3"


def test_one_broken_site_returns_error_not_exception():
    f = FakeFetcher(json_by_url={})
    res = check_company(f, Company("Avantium", "https://job-boards.greenhouse.io/avantium"))
    assert res.error.startswith("KeyError")


# ------------------------------------------------------------------- email
def test_build_email():
    jobs = [Job("B Co", "Process Engineer", "https://b/1", "Delft"), Job("A Co", "Trainee <R&D>", "https://a/1")]
    subject, text, html = notify.build_email(jobs, [("C Co", "HTTPError 404")])
    assert subject == "jobwatch: 2 new postings at 2 companies"
    assert text.index("A Co") < text.index("B Co")
    assert "Trainee &lt;R&amp;D&gt;" in html and "C Co" in html


def test_send_email_without_credentials_is_noop(monkeypatch):
    for k in ["SMTP_USER", "SMTP_PASSWORD", "EMAIL_TO"]:
        monkeypatch.delenv(k, raising=False)
    assert notify.send_email("s", "t", "h") is False


def test_send_email_uses_smtp(monkeypatch):
    sent = {}

    class FakeSMTP:
        def __init__(self, host, port, **kw):
            sent["host"], sent["port"] = host, port
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def login(self, u, p): sent["user"] = u
        def send_message(self, m): sent["to"] = m["To"]; sent["subject"] = m["Subject"]

    monkeypatch.setattr(notify.smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.setenv("SMTP_USER", "me@gmail.com")
    monkeypatch.setenv("SMTP_PASSWORD", "app-password")
    monkeypatch.setenv("SMTP_PORT", "")            # empty GitHub secret -> default
    monkeypatch.delenv("EMAIL_TO", raising=False)
    assert notify.send_email("Hello", "t", "<b>h</b>") is True
    assert sent == {"host": "smtp.gmail.com", "port": 465, "user": "me@gmail.com",
                    "to": "me@gmail.com", "subject": "Hello"}


# --------------------------------------------------------------- end to end
def test_full_run_with_mocked_sites(tmp_path, monkeypatch, capsys):
    companies = tmp_path / "companies.csv"
    companies.write_text(
        "name,priority,group,url,enabled,adapter,render,link_type,note\n"
        "Example,High,Chemicals,https://example.com/vacatures,yes,auto,never,Careers page,\n"
        "Broken,High,Chemicals,https://broken.example/jobs,yes,auto,never,Careers page,\n"
        "Off,High,Chemicals,https://www.linkedin.com/jobs/x,no,auto,auto,,job board\n",
        encoding="utf-8",
    )
    pages = {"https://example.com/vacatures": HTML,
             "https://example.com/vacatures/junior-chemical-engineer-9": "<p>Location: Rotterdam, Netherlands.</p>"}

    def fake_get(self, url, **kw):
        if url not in pages:
            raise ConnectionError("unreachable")
        return type("R", (), {"text": pages[url], "url": url})()

    monkeypatch.setattr("jobwatch.fetch.Fetcher.get", fake_get)
    emails = []
    monkeypatch.setattr(notify, "send_email", lambda *a: emails.append(a) or True)
    args = ["--companies", str(companies), "--state", str(tmp_path / "state.json"), "--no-render"]

    assert main(["run", *args]) == 0                 # run 1: baseline, silent
    assert emails == []
    pages["https://example.com/vacatures"] = HTML.replace(
        "</ul>", '<li><a href="/vacatures/junior-chemical-engineer-9">Junior Chemical Engineer</a></li>'
                 '<li><a href="/vacatures/senior-chemist-8">Senior Chemist</a></li></ul>')
    assert main(["run", *args]) == 0                 # run 2: one relevant new job
    assert len(emails) == 1
    subject, text, _ = emails[0]
    assert subject == "⭐ jobwatch: 1 new posting at 1 company (1 favourite)"
    assert "Junior Chemical Engineer" in text and "Senior Chemist" not in text
    state = json.loads((tmp_path / "state.json").read_text())
    assert state["companies"]["Broken"]["consecutive_errors"] == 2
    assert "Off" not in state["companies"]


# ------------------------------------------------------------- .exe helpers
def test_load_env_file(tmp_path, monkeypatch):
    from jobwatch.app_paths import load_env_file

    env = tmp_path / "email.env"
    env.write_text("# comment\nSMTP_USER = me@gmail.com\nSMTP_PASSWORD='abcd efgh'\nEMAIL_TO=\n", encoding="utf-8")
    monkeypatch.delenv("SMTP_USER", raising=False)
    monkeypatch.delenv("SMTP_PASSWORD", raising=False)
    monkeypatch.setenv("EMAIL_TO", "keep@me.nl")
    assert sorted(load_env_file(env)) == ["SMTP_PASSWORD", "SMTP_USER"]
    assert os.environ["SMTP_PASSWORD"] == "abcd efgh"
    assert os.environ["EMAIL_TO"] == "keep@me.nl"          # real env var wins
    assert load_env_file(tmp_path / "missing.env") == []


def test_app_dir_is_exe_folder_when_frozen(monkeypatch, tmp_path):
    import sys

    from jobwatch import app_paths

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "jobwatch.exe"))
    assert app_paths.app_dir() == tmp_path


def test_phone_notify(monkeypatch):
    sent = []

    class R:
        def raise_for_status(self): pass

    import requests
    monkeypatch.setattr(requests, "post", lambda url, json, timeout: sent.append((url, json)) or R())
    monkeypatch.delenv("NTFY_TOPIC", raising=False)
    assert notify.phone_notify([Job("Coöperatie X", "Junior Engineer", "https://x/1")]) is False
    monkeypatch.setenv("NTFY_TOPIC", "manan-test")
    jobs = [Job("Coöperatie X", "Junior Engineer", "https://x/1", "Veendam"), Job("ASML", "Graduate", "https://a/1")]
    assert notify.phone_notify(jobs) is True
    assert [p["title"] for _, p in sent] == ["ASML", "Coöperatie X"]   # one push per job
    assert sent[1][0] == "https://ntfy.sh" and sent[1][1]["topic"] == "manan-test"
    assert sent[1][1]["click"] == "https://x/1" and "Junior Engineer (Veendam)" in sent[1][1]["message"]


# -------------------------------------------------------------- experience
from jobwatch.experience import min_years_required  # noqa: E402


@pytest.mark.parametrize(
    "text,years",
    [
        ("You have 2-4 years of experience in process engineering.", 2),
        ("Requirements: 0-2 years experience; MSc Chemical Engineering", 0),
        ("At least 5 years of relevant experience in a chemical plant.", 5),
        ("Minimum of 3 years’ experience in the process industry", 3),
        ("You bring 7+ years of hands-on experience with distillation.", 7),
        ("3 years' experience in GMP manufacturing is a plus", 3),
        ("two to three years of professional experience", 2),
        ("Je hebt minimaal 3 jaar werkervaring als procestechnoloog.", 3),
        ("Je hebt 2 tot 5 jaar relevante ervaring.", 2),
        ("Experience: 4+ years in project engineering", 4),
        ("We are looking for a recent graduate (MSc).", 0),
        ("No prior experience required — full training provided.", 0),
        ("Our company has 150 years of history in Rotterdam.", None),
        ("You enjoy working in a team.", None),
        ("5+ years experience required; 2 years experience with Aspen is a plus", 2),
    ],
)
def test_min_years_required(text, years):
    assert min_years_required(text) == years


def test_experience_filter_and_favourites(settings):
    from jobwatch.filters import experience_ok, is_favourite

    settings.favourite_keywords = ["chemical engineer", "process engineer"]
    settings.max_years_experience = 5
    assert is_favourite(Job("X", "Junior Process Engineer", "u"), settings)
    assert not is_favourite(Job("X", "Project Engineer", "u"), settings)
    assert experience_ok(Job("X", "a", "u", years=5), settings)
    assert not experience_ok(Job("X", "a", "u", years=6), settings)
    assert experience_ok(Job("X", "a", "u", years=None), settings)
    settings.keep_if_experience_unknown = False
    assert not experience_ok(Job("X", "a", "u", years=None), settings)


def test_email_puts_favourites_first():
    jobs = [Job("A Co", "Project Engineer", "https://a/1", years=None),
            Job("Z Co", "Process Engineer", "https://z/1", years=2, favourite=True)]
    subject, text, _ = notify.build_email(jobs)
    assert subject.startswith("⭐") and "1 favourite" in subject
    assert text.index("Z Co") < text.index("A Co")
    assert "⭐ Process Engineer (asks 2+ yrs)" in text


def test_workday_description_endpoint():
    from jobwatch.experience import job_description

    calls = []

    class F:
        allow_render = False
        def get_json(self, url):
            calls.append(url)
            return {"jobPostingInfo": {"jobDescription": "<p>You have <b>3-5 years</b> of experience.</p>"}}

    text = job_description(F(), Job("IFF", "Engineer", "https://iff.wd5.myworkdayjobs.com/IFF_Careers/job/NL/E0"))
    assert calls == ["https://iff.wd5.myworkdayjobs.com/wday/cxs/iff/IFF_Careers/job/NL/E0"]
    assert min_years_required(text) == 3


def test_run_drops_postings_asking_too_much_experience(tmp_path, monkeypatch):
    companies = tmp_path / "companies.csv"
    companies.write_text(
        "name,priority,group,url,enabled,adapter,render,link_type,note\n"
        "Example,High,Chemicals,https://example.com/vacatures,yes,auto,never,Careers page,\n",
        encoding="utf-8",
    )
    pages = {
        "https://example.com/vacatures": HTML,
        "https://example.com/vacatures/junior-chemical-engineer-9": "<p>0-2 years of experience. Starter welcome. Rotterdam, Netherlands.</p>",
        "https://example.com/vacatures/process-engineer-7": "<p>You have at least 8 years of experience. Rotterdam, Netherlands.</p>",
        "https://example.com/vacatures/project-engineer-6": "<p>Nothing about experience here. Rotterdam, Netherlands.</p>",
    }

    def fake_get(self, url, **kw):
        if url not in pages:
            raise ConnectionError("unreachable")
        return type("R", (), {"text": pages[url], "url": url})()

    monkeypatch.setattr("jobwatch.fetch.Fetcher.get", fake_get)
    emails = []
    monkeypatch.setattr(notify, "send_email", lambda *a: emails.append(a) or True)
    # this test is about the experience filter, so let generic titles through
    # (the real config may require a field word via only_favourites)
    cfg = tmp_path / "config.yaml"
    cfg.write_text((ROOT / "config.yaml").read_text(encoding="utf-8")
                   .replace("only_favourites: true", "only_favourites: false"), encoding="utf-8")
    args = ["--config", str(cfg), "--companies", str(companies), "--state", str(tmp_path / "state.json"),
            "--no-render"]
    assert main(["run", *args]) == 0
    pages["https://example.com/vacatures"] = HTML.replace(
        "</ul>",
        '<li><a href="/vacatures/junior-chemical-engineer-9">Junior Chemical Engineer</a></li>'
        '<li><a href="/vacatures/process-engineer-7">Process Engineer</a></li>'
        '<li><a href="/vacatures/project-engineer-6">Project Engineer</a></li></ul>')
    assert main(["run", *args]) == 0
    subject, text, _ = emails[0]
    assert "⭐ Junior Chemical Engineer (Netherlands · starter / 0 yrs)" in text      # favourite, shown first
    assert "Project Engineer" in text                                   # experience not stated -> kept
    assert "\n  - Process Engineer" not in text and "⭐ Process Engineer" not in text  # 8 yrs -> dropped
    assert text.index("Junior Chemical Engineer") < text.index("Project Engineer")


# ------------------------------------------------------------- Belgium additions
def test_french_experience_parsing():
    from jobwatch.experience import min_years_required as m
    assert m("Vous avez au moins 3 ans d’expérience") == 3
    assert m("3 à 5 ans d'expérience en procédés") == 3
    assert m("Profil: jeune diplômé ingénieur") == 0
    assert m("une expérience de 2 ans") == 2


def test_label_in_notification_name(tmp_path, monkeypatch):
    from jobwatch.config import load_settings
    from jobwatch.notify import app_name
    cfg = tmp_path / "config.yaml"
    cfg.write_text("label: Belgium\n", encoding="utf-8")
    load_settings(cfg)
    assert app_name() == "jobwatch Belgium"
    cfg.write_text("min_priority: Low\n", encoding="utf-8")
    load_settings(cfg)
    assert app_name() == "jobwatch"


def test_task_name_follows_folder(monkeypatch, tmp_path):
    from jobwatch import wintask
    monkeypatch.setattr(wintask, "app_dir", lambda: tmp_path / "jobwatch-belgium")
    assert wintask.task_name() == "jobwatch-belgium"
    monkeypatch.setattr(wintask, "app_dir", lambda: tmp_path / "jobwatch")
    assert wintask.task_name() == "jobwatch"
    monkeypatch.setattr(wintask, "app_dir", lambda: tmp_path / "Desktop stuff")
    assert wintask.task_name() == "jobwatch"


def test_phone_notify_each_job_opens_its_own_link(monkeypatch):
    sent = []

    class R:
        def raise_for_status(self): pass

    import requests
    monkeypatch.setattr(requests, "post", lambda url, json, timeout: sent.append(json) or R())
    monkeypatch.setenv("NTFY_TOPIC", "t")
    jobs = [Job("Dow", "Process Engineer A", "https://d/a"), Job("Dow", "Process Engineer B", "https://d/b")]
    assert notify.phone_notify(jobs) is True
    assert [p["click"] for p in sent] == ["https://d/a", "https://d/b"]


def test_relative_links_use_base_tag():
    from jobwatch.adapters import parse_html_jobs
    html = '<html><head><base href="https://x.com/careers/"></head><body>' \
           '<a href="vacature/123-process-engineer">Process Engineer Junior</a></body></html>'
    assert [j.url for j in parse_html_jobs(html, "https://x.com/nl/", "X")] == \
        ["https://x.com/careers/vacature/123-process-engineer"]


def test_changed_careers_url_rebaselines(tmp_path):
    st = State(tmp_path / "s.json")
    old = [Job("ASML", "Old", "u/1")]
    assert st.new_jobs("ASML", old, source="https://www.asml.com/find") == []
    new = [Job("ASML", "A", "w/1"), Job("ASML", "B", "w/2")]
    assert st.new_jobs("ASML", new, source="https://asml.wd3.myworkdayjobs.com/ASMLEXT1") == []  # silent switch
    assert st.new_jobs("ASML", new + [Job("ASML", "C", "w/3")],
                       source="https://asml.wd3.myworkdayjobs.com/ASMLEXT1")[0].title == "C"


def test_html_follows_next_page(monkeypatch):
    from jobwatch import adapters
    pages = {
        "https://c.com/jobs": '<a href="/jobs/vacature/1-process-engineer">Process Engineer One</a>'
                              '<a rel="next" href="/jobs?page=2">2</a>',
        "https://c.com/jobs?page=2": '<a href="/jobs/vacature/2-chemical-engineer">Chemical Engineer Two</a>'
                                     '<a href="/jobs?page=3">Volgende</a>',
        "https://c.com/jobs?page=3": '<a href="/jobs/vacature/2-chemical-engineer">Chemical Engineer Two</a>',
    }

    class Resp:
        def __init__(self, url): self.url, self.text = url, pages[url]

    class F:
        allow_render = False
        def get(self, url): return Resp(url)

    jobs, method = adapters.fetch_html(F(), Company(name="C", url="https://c.com/jobs"))
    assert sorted(j.title for j in jobs) == ["Chemical Engineer Two", "Process Engineer One"]
    assert method.startswith("html (")


# ------------------------------------------------------ feed auto-discovery
class SiteFetcher:
    """Fake fetcher serving a dict of url -> text."""
    allow_render = False

    def __init__(self, pages, json_by_url=None):
        self.pages, self.json_by_url, self.calls = pages, json_by_url or {}, []

    def get(self, url, **kw):
        self.calls.append(url)
        if url not in self.pages:
            raise ConnectionError(url)
        return type("R", (), {"text": self.pages[url], "url": url})()

    def get_json(self, url, **kw):
        self.calls.append(url)
        return self.json_by_url[url]

    def render(self, url):
        raise RuntimeError("no browser")


def test_find_ats_links_picks_most_referenced_feed():
    from jobwatch.discover import find_ats_links
    html = ('<a href="https://acme.wd3.myworkdayjobs.com/en-US/AcmeCareers/job/Delft/Engineer_R1">x</a>'
            '<a href="https://acme.wd3.myworkdayjobs.com/AcmeCareers/job/Geleen/Chemist_R2">y</a>'
            '<script src="https://boards.greenhouse.io/embed/job_board/js?for=other"></script>')
    assert find_ats_links(html) == ("workday", "https://acme.wd3.myworkdayjobs.com/en-US/AcmeCareers")
    assert find_ats_links('<iframe src="https://boards.greenhouse.io/embed/job_board?for=acme">') == (
        "greenhouse", "https://boards.greenhouse.io/acme")
    assert find_ats_links('<a href="https://jobs.lever.co/acme/123-abc">') == ("lever", "https://jobs.lever.co/acme")
    assert find_ats_links('<a href="https://acme.jobs.personio.de/job/42">') == ("personio", "https://acme.jobs.personio.de")
    assert find_ats_links("<p>nothing here</p>") is None


def test_discover_falls_back_to_job_sitemap():
    from jobwatch.discover import discover
    from jobwatch.adapters import check_company
    pages = {
        "https://acme.com/careers": '<a href="/careers/jobs/process-engineer-123">Process engineer</a>',
        "https://acme.com/robots.txt": "User-agent: *\nSitemap: https://acme.com/sitemap_index.xml",
        "https://acme.com/sitemap_index.xml":
            '<sitemapindex><sitemap><loc>https://acme.com/sitemap-pages.xml</loc></sitemap>'
            '<sitemap><loc>https://acme.com/sitemap-jobs.xml</loc></sitemap></sitemapindex>',
        "https://acme.com/sitemap-pages.xml": "<urlset><url><loc>https://acme.com/about</loc></url></urlset>",
        "https://acme.com/sitemap-jobs.xml": "<urlset>" + "".join(
            f"<url><loc>https://acme.com/careers/jobs/{t}-{n}</loc></url>"
            for n, t in [(1, "process-engineer"), (2, "junior-chemical-engineer"), (3, "lab-technician"),
                         (4, "plant-operator")]) + "<url><loc>https://acme.com/careers/jobs/</loc></url></urlset>",
    }
    f = SiteFetcher(pages)
    adapter, url = discover(f, Company("Acme", "https://acme.com/careers"))
    assert (adapter, url) == ("sitemap", "https://acme.com/sitemap_index.xml")
    res = check_company(f, Company("Acme", url, adapter=adapter))
    assert res.method == "sitemap" and len(res.jobs) == 4
    assert res.jobs[1].title == "Junior chemical engineer"


def test_title_from_url_strips_ids():
    from jobwatch.adapters import title_from_url
    assert title_from_url("https://x.com/jobs/12345/process-engineer-rotterdam-r0123") == "Process engineer rotterdam"
    assert title_from_url("https://x.com/vacatures/procestechnoloog-geleen.html") == "Procestechnoloog geleen"


def test_title_from_url_decodes_percent_escapes():
    # SuccessFactors sitemaps (Caldic) put accented letters and brackets in the slug, percent-encoded
    from jobwatch.adapters import title_from_url
    url = "https://careers.caldic.com/job/S%C3%A3o-Paulo-Application-Specialist-%28Food%29/137694725/"
    assert title_from_url(url) == "São Paulo Application Specialist (Food)"


def test_lever_and_personio_adapters():
    from jobwatch.adapters import check_company
    f = SiteFetcher({"https://acme.jobs.personio.de/xml?language=en":
                     "<workzag-jobs><position><id>7</id><office>Delft</office><name>Process Engineer</name>"
                     "</position></workzag-jobs>"},
                    {"https://api.lever.co/v0/postings/acme?mode=json":
                     [{"id": "a1", "text": "Chemical Engineer", "hostedUrl": "https://jobs.lever.co/acme/a1",
                       "categories": {"location": "Rotterdam"}, "country": "NL"}]})
    lev = check_company(f, Company("Acme", "https://jobs.lever.co/acme"))
    assert lev.method == "lever" and lev.jobs[0].location == "Rotterdam, NL"
    per = check_company(f, Company("Acme", "https://acme.jobs.personio.de/"))
    assert per.method == "personio" and per.jobs[0].url == "https://acme.jobs.personio.de/job/7?language=en"
    assert per.jobs[0].location == "Delft"


def test_resolve_caches_and_rediscovers():
    from jobwatch import discover as d
    calls = []
    orig = d.discover
    d.discover = lambda f, c: calls.append(c.url) or ("workday", "https://a.wd3.myworkdayjobs.com/Ext")
    try:
        cache = {}
        c = Company("A", "https://a.com/careers")
        assert d.resolve(None, c, cache).adapter == "workday"
        assert d.resolve(None, c, cache).url == "https://a.wd3.myworkdayjobs.com/Ext"
        assert len(calls) == 1                       # cached
        d.invalidate(cache)
        d.resolve(None, c, cache)
        assert len(calls) == 2                       # looked again after invalidate
        d.resolve(None, Company("A", "https://a.com/new-careers"), cache)
        assert len(calls) == 3                       # careers URL changed in companies.csv
    finally:
        d.discover = orig


def test_enrich_reads_jobposting_location():
    from jobwatch.enrich import enrich
    page = ('<html><script type="application/ld+json">{"@context":"https://schema.org","@graph":[{"@type":'
            '"JobPosting","title":"Graduate Process Engineer","description":"<p>' + "Starter role. " * 40 +
            '</p>","jobLocation":{"@type":"Place","address":{"addressLocality":"Kallo","addressCountry":"BE"}}}]}'
            '</script><h1>ignored</h1></html>')
    j = Job("Acme", "Graduate process engineer 123", "https://acme.com/jobs/graduate-process-engineer-123")
    enrich(SiteFetcher({j.url: page}), j)
    assert j.title == "Graduate Process Engineer"
    assert j.location == "Kallo, Belgium"
    assert j.description.startswith("Starter role.")


def test_enrich_dutch_successfactors_page_abroad_is_dropped(settings):
    # FrieslandCampina's plain sitemap -> job page redirected to nl_NL: the heading carries
    # "Functietitel:" and the Dutch page template must not make a job in Pakistan look Dutch
    from jobwatch.enrich import enrich
    body = ("Drive the deployment of Continuous Improvement initiatives. " * 8 +
            "The position reports to Performance Excellence Manager Pakistan. "
            "Solliciteer direct voor deze vacature van de functie bij ons en met een contract voor het werk "
            "op de locatie als je wilt, wij zijn een organisatie die werkt aan een betere wereld. ")
    page = f"<html><h1>Functietitel: Continuous Improvement Specialist</h1><p>{body}</p></html>"
    url = "https://mycareers.frieslandcampina.com/job/Sahiwal-Continuous-Improvement-Specialist-57400/1381109557/"
    j = Job("FrieslandCampina", "Sahiwal Continuous Improvement Specialist 57400", url)
    enrich(SiteFetcher({url: page}), j)
    assert j.title == "Continuous Improvement Specialist"
    assert location_verdict(j, settings, use_page=True) == "drop"


def test_phone_notify_sends_every_posting_and_saves_list(monkeypatch, tmp_path):
    sent = []

    class R:
        status_code = 200
        def raise_for_status(self): pass

    import requests
    monkeypatch.setattr(requests, "post", lambda url, json, timeout: sent.append(json) or R())
    monkeypatch.setattr(notify, "PUSH_GAP", 0)
    monkeypatch.setenv("NTFY_TOPIC", "t")
    jobs = [Job(f"Co{i % 4}", f"Process Engineer {i}", f"https://c/{i}") for i in range(89)]
    assert notify.phone_notify(jobs) is True
    assert len(sent) == 89 and len({p["click"] for p in sent}) == 89
    notify.save_list(jobs, tmp_path)
    page = (tmp_path / "new-jobs.html").read_text(encoding="utf-8")
    assert page.count("<a href=") == 89 and "https://c/88" in page


# ------------------------------------------------------------ Oracle Cloud
ORACLE_SITE = "https://edsv.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/jobs"


def test_detect_oracle():
    assert detect_adapter(ORACLE_SITE) == "oracle"


def test_oracle_paging_locations_and_links():
    from jobwatch.adapters import ORACLE_PAGE

    def req(i, loc="The Hague, South Holland, Netherlands"):
        return {"Id": str(26000000 + i), "Title": f"Engineer {i}", "PostedDate": "2026-10-12",
                "PrimaryLocation": loc, "secondaryLocations": []}

    class F(FakeFetcher):
        def get_json(self, url, **kw):
            self.calls.append(url)
            off = int(url.split("offset=")[1].split(",")[0])
            reqs = [req(i) for i in range(off, min(off + ORACLE_PAGE, 30))]
            if off == 25:
                reqs[-1] = req(29, "Houston, TX, United States") | {
                    "Title": "Associate Process Engineer",
                    "secondaryLocations": [{"Name": "London, United Kingdom"}]}
            return {"items": [{"TotalJobsCount": 30, "requisitionList": reqs}]}

    f = F()
    res = check_company(f, Company("McDermott", ORACLE_SITE))
    assert not res.error and res.method == "oracle"
    assert len(res.jobs) == 30 and len(f.calls) == 2
    assert "siteNumber=CX_1" in f.calls[0] and "offset=0" in f.calls[0]
    assert res.jobs[0].url == "https://edsv.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/26000000"
    assert res.jobs[0].id == "26000000"
    assert res.jobs[-1].location == "Houston, TX, United States; London, United Kingdom"


def test_oracle_found_from_company_careers_page():
    from jobwatch.discover import discover

    html = ('<a href="https://edsv.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/26003008">'
            'Project Engineer</a>')
    adapter, url = discover(FakeFetcher(html=html), Company("McDermott", "https://www.mcdermott.com/careers/search-apply"))
    assert adapter == "oracle"
    assert url == "https://edsv.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1"


def test_oracle_description_endpoint():
    from jobwatch.experience import job_description

    calls = []

    class F:
        allow_render = False
        def get_json(self, url):
            calls.append(url)
            return {"items": [{"ExternalDescriptionStr": "<p>Entry level.</p>",
                               "ExternalQualificationsStr": "<ul><li>0-3 years of experience</li></ul>"}]}

    url = "https://edsv.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/26004840"
    text = job_description(F(), Job("McDermott", "Associate Process Engineer", url))
    assert "finder=ById;Id=%2226004840%22,siteNumber=CX_1" in calls[0]
    assert min_years_required(text) == 0


# ------------------------------------------------------- SuccessFactors / Eightfold
SF_RSS = """<?xml version="1.0" encoding="UTF-8" ?><rss version="2.0" xmlns:g="http://base.google.com/ns/1.0"><channel>
<title>Tetra Pak</title>
<item><title>Process Engineer Evaporator (Heerenveen, NL)</title>
<description><![CDATA[&lt;p&gt;You have &lt;b&gt;0-2 years&lt;/b&gt; of experience.&lt;/p&gt;]]></description>
<link>https://jobs.tetrapak.com/job/Heerenveen-Process-Engineer-Evaporator/1445/?feedId=1</link>
<guid isPermaLink="false">1445</guid><g:id>1445</g:id><g:location>Heerenveen, NL</g:location></item>
<item><title>Sales Manager (Jakarta, ID)</title><description>x</description>
<link>https://jobs.tetrapak.com/job/Jakarta-Sales-Manager/1446/</link><g:id>1446</g:id><g:location>Jakarta, ID</g:location></item>
<item><title>Talent community</title><link>https://jobs.tetrapak.com/talentcommunity/</link></item>
</channel></rss>"""


def test_successfactors_rss_feed(settings):
    f = FakeFetcher(html=SF_RSS)
    res = check_company(f, Company("Tetra Pak", "https://jobs.tetrapak.com/", adapter="successfactors"))
    assert not res.error and res.method == "successfactors"
    assert f.calls == ["https://jobs.tetrapak.com/sitemap.xml"]
    nl, idn = res.jobs
    assert nl.title == "Process Engineer Evaporator"
    assert nl.url == "https://jobs.tetrapak.com/job/Heerenveen-Process-Engineer-Evaporator/1445/"
    assert nl.id == "1445" and nl.location == "Heerenveen, NL, Netherlands"
    assert idn.location == "Jakarta, ID"
    assert is_relevant(nl, settings)


def test_sitemap_parser_reads_rss_links():
    from jobwatch.discover import _sitemap_urls
    _, pages = _sitemap_urls(SF_RSS)
    assert "https://jobs.tetrapak.com/job/Jakarta-Sales-Manager/1446/" in pages


def test_discover_recognises_platform_from_page():
    from jobwatch.discover import discover
    sf = '<link rel="icon" href="https://rmkcdn.successfactors.com/0e86/x.png">'
    rad = '<img src="https://tbcdn.talentbrew.com/company/543/logo.png">'
    assert discover(FakeFetcher(html=sf), Company("X", "https://jobs.tetrapak.com/")) == \
        ("successfactors", "https://jobs.tetrapak.com")
    assert discover(FakeFetcher(html=rad), Company("H", "https://careers.halliburton.com/location/nl/543/2")) == \
        ("sitemap", "https://careers.halliburton.com/sitemap.xml")


def test_discover_ignores_recruitee_analytics_script():
    from jobwatch.discover import find_ats_links
    html = ('<script src="https://careers-analytics.recruitee.com/tracker.js"></script>'
            '<a href="https://smartphotonics.recruitee.com/o/engineer">Engineer</a>')
    assert find_ats_links(html) == ("recruitee", "https://smartphotonics.recruitee.com")


def test_discover_follows_vacancies_link_from_homepage():
    from jobwatch.discover import discover

    class F(FakeFetcher):
        def get(self, url, **kw):
            self.calls.append(url)
            if url.endswith("robots.txt") or "sitemap" in url:
                raise RuntimeError("none")
            pages = {
                "https://www.bbio.nl/": '<a href="/products">Products</a><a href="/careers">Careers</a>',
                "https://www.bbio.nl/careers": '<a href="https://bbio.recruitee.com/o/qa-officer">QA Officer</a>',
            }
            return type("R", (), {"text": pages.get(url, ""), "url": url})()

    assert discover(F(), Company("BBio", "https://www.bbio.nl/")) == ("recruitee", "https://bbio.recruitee.com")


def test_eightfold_pcsx_paging_and_location():
    calls = []

    class F(FakeFetcher):
        def get_json(self, url, **kw):
            calls.append(url)
            start = int(url.split("start=")[1].split("&")[0])
            n = 10 if start == 0 else 2
            return {"data": {"count": 12, "positions": [
                {"id": start + i, "name": f"Engineer {start + i}", "locations": ["Delft, Netherlands"],
                 "positionUrl": f"/careers/job/{start + i}", "postedTs": 1791471702} for i in range(n)]}}

    res = check_company(F(), Company("DSM", "https://dsm.eightfold.ai/careers?domain=dsm.com&location=Netherlands"))
    assert not res.error and res.method == "eightfold" and len(res.jobs) == 12 and len(calls) == 2
    assert "api/pcsx/search?domain=dsm.com&start=0" in calls[0] and "location=Netherlands" in calls[0]
    assert res.jobs[0].url == "https://dsm.eightfold.ai/careers/job/0?domain=dsm.com"
    assert res.jobs[0].location == "Delft, Netherlands"


def test_html_falls_back_to_browser_when_blocked():
    import requests as rq

    class F(FakeFetcher):
        allow_render = True
        def get(self, url, **kw):
            resp = rq.Response(); resp.status_code = 403
            raise rq.HTTPError("403 Forbidden", response=resp)
        def render(self, url):
            return '<a href="/vacatures/process-engineer-123">Process Engineer</a>'

    res = check_company(F(), Company("Stamicarbon", "https://www.stamicarbon.com/vacancies"))
    assert not res.error and res.method == "rendered"
    assert res.jobs[0].title == "Process Engineer"


# ------------------------------------------------- second-round fixes (Oct 2026)
def test_workday_reads_past_second_page_when_later_pages_report_total_zero():
    def page(off):
        n = 20 if off < 60 else 5
        return {"total": 65 if off == 0 else 0,
                "jobPostings": [{"title": f"E{off + i}", "externalPath": f"/job/{off + i}"} for i in range(n)]}
    res = check_company(FakeFetcher(post=page), Company("BP", "https://bpinternational.wd3.myworkdayjobs.com/bpCareers"))
    assert len(res.jobs) == 65


def test_explicit_adapter_beats_cached_discovery():
    from jobwatch.discover import resolve
    cache = {"discovered": {"from": "https://jobs.tetrapak.com/", "adapter": "html",
                            "url": "https://jobs.tetrapak.com/", "at": "2099-01-01T00:00:00+00:00"}}
    c = resolve(FakeFetcher(), Company("TP", "https://jobs.tetrapak.com/", adapter="successfactors"), cache)
    assert c.adapter == "successfactors"


def test_old_cache_entries_are_rediscovered():
    from jobwatch.discover import resolve
    sf = '<link rel="icon" href="https://rmkcdn.successfactors.com/x.png">'
    cache = {"discovered": {"from": "https://jobs.eastman.com/", "adapter": "html",
                            "url": "https://jobs.eastman.com/", "at": "2099-01-01T00:00:00+00:00"}}
    c = resolve(FakeFetcher(html=sf), Company("Eastman", "https://jobs.eastman.com/"), cache)
    assert c.adapter == "successfactors" and cache["discovered"]["v"] >= 2


def test_successfactors_falls_back_to_sitemal():
    class F(FakeFetcher):
        def get(self, url, **kw):
            self.calls.append(url)
            text = SF_RSS if url.endswith("/sitemal.xml") else "<urlset><url><loc>https://x/about</loc></url></urlset>"
            return type("R", (), {"text": text, "url": url})()
    f = F()
    res = check_company(f, Company("FC", "https://mycareers.frieslandcampina.com/", adapter="successfactors"))
    assert not res.error and len(res.jobs) == 2
    assert f.calls[-1].endswith("/sitemal.xml")


def test_sitemap_adapter_reports_errors_instead_of_zero_jobs():
    class F(FakeFetcher):
        def get(self, url, **kw):
            raise RuntimeError("403 Forbidden")
    res = check_company(F(), Company("Hal", "https://careers.halliburton.com/sitemap.xml"))
    assert res.error


def test_posted_age_formats():
    from datetime import datetime, timezone
    from jobwatch.state import posted_age_days
    now = datetime(2026, 10, 13, 12, tzinfo=timezone.utc)
    assert posted_age_days("2026-10-12", now) == 1.5
    assert posted_age_days("Posted Today", now) == 0
    assert posted_age_days("Posted 30+ Days Ago", now) > 3
    assert round(posted_age_days("1791720000", now)) == round((now.timestamp() - 1791720000) / 86400)
    assert posted_age_days("Mon, 12 Oct 2026 12:00:00 GMT", now) == 1
    assert posted_age_days("", now) is None and posted_age_days("soon", now) is None


def test_rebaseline_still_reports_recent_postings(tmp_path):
    from datetime import date
    st = State(tmp_path / "s.json")
    today = date.today().isoformat()
    jobs = [Job("McD", "Associate Process Engineer", "u1", posted=today, id="1"),
            Job("McD", "Old job", "u2", posted="2026-01-01", id="2"),
            Job("McD", "No date", "u3", id="3")]
    assert [j.id for j in st.new_jobs("McD", jobs, source="feed-a")] == ["1"]
    assert st.new_jobs("McD", jobs, source="feed-a") == []          # seen now
    assert [j.id for j in st.new_jobs("McD", jobs, source="feed-b")] == ["1"]  # feed switch


# ------------------------------------------------------ repeat recent alerts
def test_alerts_repeat_jobs_shown_in_last_24h(tmp_path):
    from datetime import datetime, timedelta, timezone
    st = State(tmp_path / "s.json")
    a = Job("McD", "Associate Process Engineer", "u1", "The Hague, Netherlands", id="1")
    st.remember_shown([a])
    assert st.shown_within(24) and st.shown_within(24)[0].repeat
    assert st.shown_within(24, exclude={("McD", "1")}) == []
    assert st.shown_within(0) == []
    # older than 24h -> no longer repeated
    st.data["shown"][0]["found"] = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat(timespec="seconds")
    assert st.shown_within(24) == []
    st.save()
    assert State(tmp_path / "s.json").data["shown"]  # kept on disk (48h) until pruned


def test_email_lists_repeats_after_new_jobs():
    new = [Job("Tetra Pak", "Service Engineer Trainee", "https://t/1", "Utrecht")]
    rep = [Job("McD", "Associate Process Engineer", "https://m/1", "The Hague", repeat=True, found="Tue 13:05")]
    subject, text, html_body = notify.build_email(new, repeats=rep)
    assert "1 new posting" in subject and "+1 from the last 24h" in subject
    assert text.index("Service Engineer Trainee") < text.index("Already shown in the last 24 hours")
    assert "first shown Tue 13:05" in text and "Already shown" in html_body


# ------------------------------------------------- location: NL / BE only
from jobwatch.filters import location_verdict, resolve_location  # noqa: E402


@pytest.mark.parametrize(
    "title,location,url,expected",
    [
        # location field, incl. other languages
        ("Production Engineer", "Tilburg, Paesi Bassi", "u", "keep"),
        ("Data Analysis Scientist", "Uppsala, Svezia", "u", "drop"),
        ("Field Service Engineer", "Hemel Hempstead, Regno Unito", "u", "drop"),
        ("Chemist I", "Gdynia, Poland", "u", "drop"),
        ("Engineer II, Hardware", "Hyderabad, India", "u", "drop"),  # India no longer wanted (2026-11-03)
        ("Process Engineer - Projects", "Moga, PB, IN", "u", "drop"),     # ...nor its country code
        ("Process Engineer", "Rotterdam; Houston, TX", "u", "keep"),       # a wanted place wins
        ("Process Engineer", "Liège", "u", "keep"),
        # only the title says where
        ("Scientist - Cell Culture in San Diego, California, Stati Uniti d'America", "", "u", "drop"),
        ("St Louis Digital and Automation Project Engineer MO", "", "u", "drop"),
        ("Shanghai Mechanical Engineer", "", "u", "drop"),
        ("Esenyurt R&D Specialist", "", "https://careers.nitto.com/EMEA/job/Esenyurt-R&D-Specialist/1/", "drop"),
        # only the link says where (Workday)
        ("Chemical Engineer", "", "https://x.wd3.myworkdayjobs.com/C/job/Veldhoven-Netherlands/CE_1", "keep"),
        ("Chemical Engineer", "", "https://x.wd3.myworkdayjobs.com/C/job/Houston-Texas/CE_1", "drop"),
        # locale codes in a link are not a location
        ("Manufacturing Engineer", "", "https://careers.slb.com/jobdescription.aspx?id=EF21350-en_US", "unknown"),
        ("Manufacturing Engineer", "", "u", "unknown"),
    ],
)
def test_location_verdict(settings, title, location, url, expected):
    assert location_verdict(Job("X", title, url, location=location), settings) == expected


def test_unknown_location_resolved_from_job_page(settings):
    assert settings.keep_unmatched_locations is False
    us = Job("SLB", "Manufacturing Engineer", "https://careers.slb.com/job?id=1",
             description="Join our team in Houston. Location: United States. " * 20)
    assert not resolve_location(us, settings)
    nl = Job("SLB", "Manufacturing Engineer", "https://careers.slb.com/job?id=2",
             description="Based at our site in the Netherlands. " * 20)
    assert resolve_location(nl, settings) and nl.location
    dutch = Job("Tata", "Procestechnoloog", "https://careers.example.com/job/3",
                description=("Als procestechnoloog ben jij verantwoordelijk voor het verbeteren van onze installaties. "
                             "Wij bieden een goed salaris en je werkt met een team van specialisten bij ons. "
                             "Je hebt een afgeronde opleiding en werkervaring is een pluspunt voor deze functie. ") * 3)
    assert resolve_location(dutch, settings)
    nothing = Job("SLB", "Manufacturing Engineer", "https://careers.slb.com/job?id=4", description="Great job. " * 50)
    assert not resolve_location(nothing, settings)               # strict: unknown -> dropped
    assert resolve_location(Job("VDL", "Engineer", "https://www.werkenbijvdl.nl/vacature/1"), settings)  # .nl site
    # India is no longer wanted: its name in the description or a .in site doesn't keep a job
    assert not resolve_location(Job("Nestle", "Process Engineer", "https://jobs.example.com/job/5",
                                    description="Location: Moga, Punjab, India. " * 20), settings)
    assert not resolve_location(Job("X", "Process Engineer", "https://careers.example.in/job/6"), settings)


def test_country_label_prefers_place_in_link_over_description(settings):
    """A Belgian place in the job link wins over 'Netherlands' / 'Benelux' in the description."""
    j = Job("Ajinomoto", "Research Chemist", "https://jobs.ajinomoto-be.com/job/Wetteren-Research-Chemist/1375051357/",
            description="We serve customers in Belgium and the Netherlands. Dutch or English. " * 10)
    assert resolve_location(j, settings) and j.location == "Belgium"
    a = Job("Atlas Copco", "Antwerp R&D Engineer", "https://www.jobs.atlascopcogroup.com/job/Antwerp-R&D-Engineer/1/",
            description="Customers across the Netherlands and Germany. " * 10)
    assert resolve_location(a, settings) and a.location == "Belgium"
    n = Job("X", "Process Engineer", "https://careers.example.com/job/Rotterdam-Netherlands/2",
            description="Our plant in Belgium works with the Rotterdam team. " * 10)
    assert resolve_location(n, settings) and n.location == "Netherlands"


def test_country_label_brussels_campus_and_language_switch(settings):
    """VUB: a Brussels municipality in the link, a partner lab in the Netherlands and the
    'Nederlands (Nederland)' language switch in the page text still label the job Belgium."""
    desc = ("Taal English (United Kingdom) Nederlands (Nederland) View profile. "
            "Part of the PhD takes place at a primate research centre in Rijswijk (The Netherlands). "
            "Molecular Imaging group, Vrije Universiteit Brussel, Belgium. ") * 5
    j = Job("VUB", "Doctoral Candidate in nuclear imaging",
            "https://jobs.vub.be/job/Jette-Doctoral-Candidate-in-nuclear-imaging/1466808433/", description=desc)
    assert resolve_location(j, settings) and j.location == "Belgium"
    # no place in the link: both countries named -> the .be site decides
    k = Job("VUB", "Doctoral Candidate", "https://jobs.vub.be/job/Doctoral-Candidate/1/", description=desc)
    assert resolve_location(k, settings) and k.location == "Belgium"
    # the language switch alone doesn't make a Belgian job Dutch
    b = Job("X", "Process Engineer", "https://careers.example.com/job/2",
            description="Nederlands (Nederland) English. Our plant in Belgium is growing. " * 10)
    assert resolve_location(b, settings) and b.location == "Belgium"


def test_run_drops_foreign_and_keeps_dutch(tmp_path, monkeypatch):
    """End to end: a sitemap company with one Dutch and one US posting, location only on the job page."""
    import jobwatch.cli as cli
    pages = {
        "https://acme.com/job/1": '<html><h1>Process Engineer</h1><p>' + "Location: Geleen, Netherlands. " * 20 + '</p></html>',
        "https://acme.com/job/2": '<html><h1>Process Engineer</h1><p>' + "Location: Baton Rouge, United States. " * 20 + '</p></html>',
    }
    from jobwatch.models import CheckResult
    jobs = [Job("Acme", "Process Engineer", u) for u in pages]

    class F:
        allow_render = False
        def __init__(self, *a, **k): pass
        def get(self, url):
            class R: text = pages[url]
            return R()
        def close(self): pass

    calls = {"n": 0}
    def fake_check(f, src, n):
        calls["n"] += 1
        return CheckResult(Company("Acme", "https://acme.com"), jobs=jobs if calls["n"] > 1 else jobs[:0], method="sitemap")
    monkeypatch.setattr(cli, "Fetcher", F)
    monkeypatch.setattr(cli, "check_company", fake_check)
    monkeypatch.setattr(cli, "resolve", lambda f, c, cache, force=False: type("S", (), {"adapter": "sitemap", "url": c.url})())
    csv = tmp_path / "c.csv"
    csv.write_text("name,priority,group,url,enabled\nAcme,High,x,https://acme.com,yes\n", encoding="utf-8")
    args = ["run", "--config", str(ROOT / "config.yaml"), "--companies", str(csv),
            "--state", str(tmp_path / "s.json"), "--notify", "none"]
    assert main(args) == 0                     # baseline
    out = []
    monkeypatch.setattr(cli.notify, "build_email", lambda new, errors, repeats=None: out.append(new) or ("s", "t", "h"))
    assert main(args) == 0
    assert [j.url for j in out[0]] == ["https://acme.com/job/1"]


def test_dedupe_same_job_listed_twice():
    from jobwatch.cli import _dedupe
    jobs = [Job("Tata Steel IJmuiden", "Technologist", "https://www.tatasteeljobs.nl/vacature/768/t", "Nederland"),
            Job("Tata Steel Technology", "Technologist", "https://www.tatasteeljobs.nl/vacature/768/t", "Nederland"),
            Job("Lamb Weston", "QA Engineer", "https://lambweston.eu/nl/careers/vacancies/Kruiningen/QA/1"),
            Job("Lamb Weston", "QA Engineer", "https://lambweston.eu/de/careers/vacancies/Kruiningen/QA/1"),
            Job("Lamb Weston", "QA Engineer", "https://lambweston.eu/careers/vacancies/Bergen-op-Zoom/QA/2", "Bergen op Zoom")]
    assert [j.url.rsplit("/", 2)[-2:] for j in _dedupe(jobs)] == [["768", "t"], ["QA", "1"], ["QA", "2"]]


def test_werken_bij_and_careers_company_links():
    # Colsen: /werken-bij-colsen/<slug> (NL) and /en/careers-colsen/<slug> (EN)
    from jobwatch.adapters import parse_html_jobs
    html = '<html><body>' \
           '<a href="/werken-bij-colsen/process-engineer">Process Engineer</a>' \
           '<a href="/en/careers-colsen/project-engineer">Project Engineer</a>' \
           '<a href="/werken-bij-colsen">Werken bij</a>' \
           '<a href="/over-ons/team">Ons team en cultuur</a></body></html>'
    urls = [j.url for j in parse_html_jobs(html, "https://www.colsen.nl/werken-bij-colsen", "Colsen")]
    assert urls == ["https://www.colsen.nl/werken-bij-colsen/process-engineer",
                    "https://www.colsen.nl/en/careers-colsen/project-engineer"]


# ------------------------------------------------- generic titles: read the description
def test_generic_titles_kept_only_if_description_asks_for_chemical_background(tmp_path, monkeypatch):
    companies = tmp_path / "companies.csv"
    companies.write_text(
        "name,priority,group,url,enabled,adapter,render,link_type,note\n"
        "Example,High,Chemicals,https://example.com/vacatures,yes,auto,never,Careers page,\n",
        encoding="utf-8",
    )
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "include_keywords: [engineer, junior, process engineer]\n"
        "exclude_keywords: [senior]\n"
        "favourite_keywords: [process engineer]\n"
        "only_favourites: true\n"
        "check_description: true\n"
        "description_keywords: [chemical engineering, chemische technologie]\n"
        "check_experience: false\n"
        "location_keywords: [netherlands, rotterdam]\n"
        "keep_unmatched_locations: false\n",
        encoding="utf-8",
    )
    pages = {
        "https://example.com/vacatures": HTML,
        "https://example.com/vacatures/engineer-1": "<p>Your profile: MSc in Chemical Engineering or similar. Rotterdam, Netherlands.</p>",
        "https://example.com/vacatures/junior-engineer-2": "<p>Je hebt een wo-opleiding Chemische Technologie. Rotterdam, Netherlands.</p>",
        "https://example.com/vacatures/engineer-3": "<p>We are a chemical company. You have a BSc in Electrical Engineering. Rotterdam, Netherlands.</p>",
        "https://example.com/vacatures/process-engineer-4": "<p>Rotterdam, Netherlands.</p>",
    }

    def fake_get(self, url, **kw):
        if url not in pages:
            raise ConnectionError("unreachable")
        return type("R", (), {"text": pages[url], "url": url})()

    monkeypatch.setattr("jobwatch.fetch.Fetcher.get", fake_get)
    emails = []
    monkeypatch.setattr(notify, "send_email", lambda *a: emails.append(a) or True)
    args = ["--config", str(cfg), "--companies", str(companies), "--state", str(tmp_path / "state.json"),
            "--no-render"]
    assert main(["run", *args]) == 0                      # baseline
    pages["https://example.com/vacatures"] = HTML.replace(
        "</ul>",
        '<li><a href="/vacatures/engineer-1">Engineer</a></li>'
        '<li><a href="/vacatures/junior-engineer-2">Junior Engineer</a></li>'
        '<li><a href="/vacatures/engineer-3">Electrical Engineer</a></li>'
        '<li><a href="/vacatures/process-engineer-4">Process Engineer</a></li></ul>')
    assert main(["run", *args]) == 0
    _, text, _ = emails[0]
    assert "⭐ Process Engineer" in text                                  # field word in title
    assert "Engineer (" in text and "description: chemical engineering" in text  # generic title, ChemE asked
    assert "Junior Engineer" in text and "description: chemische technologie" in text
    assert "Electrical Engineer" not in text                             # 'chemical company' isn't enough


# ------------------------------------------------------------- Dutch language check
@pytest.mark.parametrize("text,expected", [
    ("Fluent in Dutch and English is required.", "required"),
    ("You speak Dutch fluently and have good English.", "required"),
    ("Dutch at C1 level is mandatory.", "required"),
    ("Je spreekt vloeiend Nederlands en Engels.", "required"),
    ("Goede beheersing van de Nederlandse en Engelse taal in woord en geschrift.", "required"),
    ("Fluent Dutch required; German is a plus.", "required"),
    ("Fluent English is required. Dutch is a plus.", "lenient"),
    ("Fluent Dutch is a plus but not required.", "lenient"),
    ("Basic knowledge of Dutch (A2) is sufficient.", "lenient"),
    ("Intermediate Dutch (B1/B2) is fine.", "lenient"),
    ("You are willing to learn Dutch.", "lenient"),
    ("Kennis van de Nederlandse taal is een pré.", "lenient"),
    ("Join a leading Dutch company in the port of Rotterdam.", ""),
    ("", ""),
])
def test_dutch_requirement(text, expected):
    from jobwatch.filters import dutch_requirement
    assert dutch_requirement(text) == expected


def test_run_skips_jobs_asking_fluent_dutch(tmp_path, monkeypatch):
    companies = tmp_path / "companies.csv"
    companies.write_text(
        "name,priority,group,url,enabled,adapter,render,link_type,note\n"
        "Example,High,Chemicals,https://example.com/vacatures,yes,auto,never,Careers page,\n",
        encoding="utf-8",
    )
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "include_keywords: [process engineer]\nfavourite_keywords: [process engineer]\n"
        "skip_if_fluent_dutch_required: true\ncheck_experience: false\n"
        "location_keywords: [netherlands]\nkeep_unmatched_locations: false\n",
        encoding="utf-8",
    )
    pages = {
        "https://example.com/vacatures": HTML,
        "https://example.com/vacatures/pe-1": "<p>Je spreekt vloeiend Nederlands. Rotterdam, Netherlands.</p>",
        "https://example.com/vacatures/pe-2": "<p>Fluent English required. Basic Dutch is a plus. Rotterdam, Netherlands.</p>",
        "https://example.com/vacatures/pe-3": "<p>English speaking team. Rotterdam, Netherlands.</p>",
    }

    def fake_get(self, url, **kw):
        if url not in pages:
            raise ConnectionError("unreachable")
        return type("R", (), {"text": pages[url], "url": url})()

    monkeypatch.setattr("jobwatch.fetch.Fetcher.get", fake_get)
    emails = []
    monkeypatch.setattr(notify, "send_email", lambda *a: emails.append(a) or True)
    args = ["--config", str(cfg), "--companies", str(companies), "--state", str(tmp_path / "s.json"), "--no-render"]
    assert main(["run", *args]) == 0
    pages["https://example.com/vacatures"] = HTML.replace(
        "</ul>",
        '<li><a href="/vacatures/pe-1">Process Engineer Dutch</a></li>'
        '<li><a href="/vacatures/pe-2">Process Engineer Basic</a></li>'
        '<li><a href="/vacatures/pe-3">Process Engineer English</a></li></ul>')
    assert main(["run", *args]) == 0
    _, text, _ = emails[0]
    assert "Process Engineer Dutch" not in text
    assert "Process Engineer Basic" in text and "basic Dutch OK" in text
    assert "Process Engineer English" in text


# ------------------------------------------- live page next to a stale sitemap
SITEMAP_JOBS = "<urlset>" + "".join(
    f"<url><loc>https://acme.nl/vacature/{n}/{t}</loc></url>"
    for n, t in [(770, "operator-rd"), (771, "prototypebouwer"), (772, "teamleider-productie"),
                 (773, "hogere-veiligheidskundige")]) + "</urlset>"
LIVE_PAGE = ('<ul><li><a href="/vacature/786/young-professional-process-innovation-technologist">'
             'Young Professional Process Innovation Technologist</a></li>'
             '<li><a href="/vacature/773/hogere-veiligheidskundige">Hogere Veiligheidskundige</a></li>'
             '<li><a href="/vacatures/vakgebieden/research-development">Research &amp; Development jobs</a></li>'
             '<li><a href="/nieuws/2026/open-dag-ijmuiden">Open dag IJmuiden vacature-event</a></li></ul>')


def test_job_path_prefix():
    from jobwatch.adapters import _job_path_prefix
    assert _job_path_prefix("https://www.acme.nl/vacature/786/young-pro") == ("acme.nl", "/vacature")
    assert _job_path_prefix("https://acme.nl/nl/vacatures/process-engineer") == ("acme.nl", "/nl/vacatures")


def test_live_page_extras_finds_jobs_missing_from_sitemap():
    from jobwatch.adapters import fetch_sitemap, live_page_extras
    f = SiteFetcher({"https://acme.nl/sitemap.xml": SITEMAP_JOBS, "https://acme.nl/vacatures": LIVE_PAGE})
    sm = fetch_sitemap(f, Company("Acme", "https://acme.nl/sitemap.xml", adapter="sitemap"))
    extras = live_page_extras(f, Company("Acme", "https://acme.nl/vacatures"), sm)
    assert [j.url for j in extras] == ["https://acme.nl/vacature/786/young-professional-process-innovation-technologist"]
    assert extras[0].title == "Young Professional Process Innovation Technologist"
    # an .xml careers URL, or an unreachable page, adds nothing (and never raises out of the run)
    assert live_page_extras(f, Company("Acme", "https://acme.nl/sitemap.xml"), sm) == []


def test_run_alerts_job_on_live_page_before_sitemap_has_it(tmp_path, monkeypatch):
    import dataclasses
    import jobwatch.cli as cli
    companies = tmp_path / "companies.csv"
    companies.write_text("name,priority,group,url,enabled,adapter,render,link_type,note\n"
                         "Acme,High,Metals,https://acme.nl/vacatures,yes,auto,never,Careers page,\n", encoding="utf-8")
    cfg = tmp_path / "config.yaml"
    cfg.write_text(Path("config.yaml").read_text(encoding="utf-8").replace(
        "check_description: true", "check_description: false"), encoding="utf-8")
    pages = {"https://acme.nl/sitemap.xml": SITEMAP_JOBS,
             "https://acme.nl/vacatures": LIVE_PAGE.replace(
                 '<li><a href="/vacature/786/young-professional-process-innovation-technologist">'
                 'Young Professional Process Innovation Technologist</a></li>', ""),
             "https://acme.nl/vacature/786/young-professional-process-innovation-technologist":
                 "<p>Locatie: IJmuiden, Nederland. Opleiding: chemical engineering.</p>"}

    def fake_get(self, url, **kw):
        if url not in pages:
            raise ConnectionError("unreachable")
        return type("R", (), {"text": pages[url], "url": url})()

    monkeypatch.setattr("jobwatch.fetch.Fetcher.get", fake_get)
    monkeypatch.setattr(cli, "resolve", lambda f, c, cache, force=False:
                        dataclasses.replace(c, adapter="sitemap", url="https://acme.nl/sitemap.xml"))
    emails = []
    monkeypatch.setattr(notify, "send_email", lambda *a: emails.append(a) or True)
    args = ["--companies", str(companies), "--state", str(tmp_path / "state.json"),
            "--config", str(cfg), "--no-render"]
    assert main(["run", *args]) == 0                     # baseline
    assert emails == []
    pages["https://acme.nl/vacatures"] = LIVE_PAGE       # posted this morning; sitemap still old
    assert main(["run", *args]) == 0
    assert len(emails) == 1 and "Young Professional Process Innovation Technologist" in emails[0][1]


# ------------------------------------------------ discovery: don't get stuck on a wrong page
def test_vacancy_link_skips_other_language_versions():
    from jobwatch.discover import vacancy_link
    html = ('<a href="/fr/carrieres">Carrières</a><a href="/de/karriere">Karriere</a>'
            '<a href="/en/careers/vacancies">Vacancies</a>')
    assert vacancy_link(html, "https://acme.com/en/careers") == "https://acme.com/en/careers/vacancies"


def test_vacancy_link_skips_translation_of_page_without_language_prefix():
    from jobwatch.discover import vacancy_link
    html = '<a href="/ar/get-involved/careers/">Careers</a><a href="/nl/careers/">Careers</a>'
    url = "https://acme.org/get-involved/careers/"
    assert vacancy_link(html, url) == "https://acme.org/nl/careers/"  # a different page is still followed
    assert vacancy_link('<a href="/ar/get-involved/careers/">Careers</a>', url) is None


def test_discover_stays_on_page_when_followed_link_has_no_jobs_either():
    from jobwatch.discover import discover
    pages = {"https://acme.com/careers": '<p>We are hiring!</p><a href="/careers/our-culture">Working at Acme: careers</a>',
             "https://acme.com/careers/our-culture": "<p>Great people, nice coffee.</p>"}
    f = SiteFetcher(pages)
    assert discover(f, Company("Acme", "https://acme.com/careers")) == ("html", "https://acme.com/careers")


def test_discover_keeps_empty_careers_page_found_from_homepage():
    # a homepage linking to /careers that has no openings today: watch /careers, not the homepage
    from jobwatch.discover import discover
    pages = {"https://acme.com/": '<a href="/products">Products</a><a href="/careers">Careers</a>',
             "https://acme.com/careers": "<p>No openings right now - send an open application.</p>"}
    assert discover(SiteFetcher(pages), Company("Acme", "https://acme.com/")) == ("html", "https://acme.com/careers")


def test_resolve_rediscovers_only_companies_without_jobs():
    from jobwatch.discover import resolve
    old = {"from": "https://acme.com/careers", "adapter": "html", "url": "https://acme.com/careers/x",
           "at": "2099-01-01T00:00:00+00:00", "v": 2}
    working = {"seen": {"https://acme.com/job/1": "t"}, "discovered": dict(old)}
    c = Company("Acme", "https://acme.com/careers")
    assert resolve(SiteFetcher({}), c, working).url == "https://acme.com/careers/x"   # untouched
    empty = {"seen": {}, "discovered": dict(old)}
    f = SiteFetcher({"https://acme.com/careers": '<a href="/vacature/12/process-engineer">Process engineer</a>'})
    assert resolve(f, c, empty).url == "https://acme.com/careers"                       # looked again


def test_fix_encoding_reads_utf8_sitemap_without_charset():
    import requests
    from jobwatch.fetch import _fix_encoding
    from jobwatch.discover import _sitemap_urls
    r = requests.Response()
    r._content = ("﻿<?xml version='1.0' encoding='utf-8'?><urlset><url><loc>https://x.com/job/a/1</loc></url>"
                  "</urlset>").encode("utf-8")
    r.headers["Content-Type"] = "text/xml"
    r.encoding = "ISO-8859-1"          # what requests guesses for text/* without a charset
    assert _sitemap_urls(r.text)[1] == []
    _fix_encoding(r)
    assert _sitemap_urls(r.text)[1] == ["https://x.com/job/a/1"]
    r2 = requests.Response()
    r2._content = "Procesoperator Zeeländ".encode("utf-8")
    r2.headers["Content-Type"] = "text/html"
    _fix_encoding(r2)
    assert r2.text == "Procesoperator Zeeländ"
    r3 = requests.Response()
    r3._content = "café".encode("latin-1")
    r3.headers["Content-Type"] = "text/html"
    r3.encoding = "ISO-8859-1"
    _fix_encoding(r3)
    assert r3.text == "café"           # real Latin-1 pages are left alone


def test_companies_that_never_had_jobs_are_rebaselined_once(tmp_path, monkeypatch):
    companies = tmp_path / "companies.csv"
    companies.write_text("name,priority,group,url,enabled,adapter,render,link_type,note\n"
                         "Acme,High,Chemicals,https://acme.nl/vacatures,yes,html,never,Careers page,\n", encoding="utf-8")
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"companies": {"Acme": {"seen": {}, "baselined": True}}, "runs": 5}), encoding="utf-8")
    page = '<a href="/vacatures/junior-chemical-engineer-9">Junior Chemical Engineer</a>'
    monkeypatch.setattr("jobwatch.fetch.Fetcher.get",
                        lambda self, url, **kw: type("R", (), {"text": page, "url": url})())
    emails = []
    monkeypatch.setattr(notify, "send_email", lambda *a: emails.append(a) or True)
    assert main(["run", "--companies", str(companies), "--state", str(state), "--no-render"]) == 0
    assert emails == []                               # old job found by the fix: recorded quietly
    data = json.loads(state.read_text())
    assert data["migrations"]["rebaseline_empty_2026_11"] and data["companies"]["Acme"]["seen"]


def test_join_us_job_links_are_recognised():
    from jobwatch.adapters import parse_html_jobs
    html = ('<a href="/join-us/energy-portfolio-specialist/">Energy Portfolio Specialist</a>'
            '<a href="/join-us/?page=2">Next page</a><a href="/join-us/apply-spontaneous/">Spontaneous application</a>')
    urls = [j.url for j in parse_html_jobs(html, "https://www.huvepharma.com/join-us/", "Huvepharma")]
    assert "https://www.huvepharma.com/join-us/energy-portfolio-specialist/" in urls
    assert not any("page=2" in u for u in urls)


def test_job_links_with_trailing_slash_are_recognised():
    from jobwatch.adapters import parse_html_jobs
    html = '<a href="/careers/senior-ehs-specialist/">Senior EHS Specialist</a>'
    assert [j.url for j in parse_html_jobs(html, "https://www.iqatalyst.com/careers/", "IQatalyst")] == \
        ["https://www.iqatalyst.com/careers/senior-ehs-specialist/"]


def test_ashby_board_is_read_from_posting_api():
    from jobwatch.adapters import check_company, detect_adapter
    from jobwatch.discover import find_ats_links
    assert detect_adapter("https://jobs.ashbyhq.com/skynrg") == "ashby"
    assert find_ats_links('<a href="https://jobs.ashbyhq.com/skynrg/?ashby_jid=9e6f">HSE</a>') == \
        ("ashby", "https://jobs.ashbyhq.com/skynrg")
    api = {"https://api.ashbyhq.com/posting-api/job-board/skynrg?includeCompensation=false": {"jobs": [
        {"id": "9e6f", "title": "HSE Specialist | DSL-01", "location": "Delfzijl", "isListed": True,
         "jobUrl": "https://jobs.ashbyhq.com/skynrg/9e6f", "publishedAt": "2026-11-01T10:00:00Z",
         "address": {"postalAddress": {"addressCountry": "Netherlands"}}},
        {"id": "x", "title": "Hidden", "isListed": False}]}}
    res = check_company(SiteFetcher({}, api), Company("SkyNRG", "https://jobs.ashbyhq.com/skynrg"))
    assert res.method == "ashby" and [j.title for j in res.jobs] == ["HSE Specialist | DSL-01"]
    assert res.jobs[0].location == "Delfzijl; Netherlands"


def test_pinpoint_board_is_read_from_postings_json():
    from jobwatch.adapters import check_company, detect_adapter
    from jobwatch.discover import find_ats_links
    assert detect_adapter("https://anthesisgroup.pinpointhq.com/") == "pinpoint"
    assert find_ats_links('<a href="https://anthesisgroup.pinpointhq.com/en/postings/1cdd">Jobs</a>') == \
        ("pinpoint", "https://anthesisgroup.pinpointhq.com")
    api = {"https://anthesisgroup.pinpointhq.com/postings.json": {"data": [
        {"id": "556950", "title": "Regulation Expert, Packaging ",
         "url": "https://anthesisgroup.pinpointhq.com/en/postings/1cdd",
         "location": {"city": "Utrecht", "name": "Netherlands"}},
        {"id": "7", "title": "Consultant", "path": "/en/postings/abc", "location": {"city": "", "name": "Spain"}}]}}
    res = check_company(SiteFetcher({}, api), Company("Anthesis", "https://anthesisgroup.pinpointhq.com/"))
    assert res.method == "pinpoint" and [j.title for j in res.jobs] == ["Regulation Expert, Packaging", "Consultant"]
    assert res.jobs[0].location == "Utrecht, Netherlands" and res.jobs[1].location == "Spain"
    assert res.jobs[1].url == "https://anthesisgroup.pinpointhq.com/en/postings/abc"


def test_hibob_board_is_read_from_job_ad_api():
    from jobwatch.adapters import check_company, detect_adapter
    from jobwatch.discover import find_ats_links
    assert detect_adapter("https://wbcsd.careers.hibob.com/jobs") == "hibob"
    assert find_ats_links('<a href="https://wbcsd.careers.hibob.com/jobs">Vacancies</a>') == \
        ("hibob", "https://wbcsd.careers.hibob.com")
    seen = {}

    class F(SiteFetcher):
        def get_json(self, url, **kw):
            seen.update(kw.get("headers") or {})
            return super().get_json(url)

    api = {"https://wbcsd.careers.hibob.com/api/job-ad": {"jobAdDetails": [
        {"id": "2632ed58", "title": "Methodology Manager, PACT", "site": "Amsterdam", "country": "Netherlands",
         "publishedAt": "2026-11-03T16:36:35Z", "description": "<p>Short</p>"}]}}
    res = check_company(F({}, api), Company("WBCSD", "https://wbcsd.careers.hibob.com/jobs"))
    assert res.method == "hibob" and seen == {"companyidentifier": "wbcsd"}
    j = res.jobs[0]
    assert (j.title, j.location, j.url) == ("Methodology Manager, PACT", "Amsterdam, Netherlands",
                                            "https://wbcsd.careers.hibob.com/jobs/2632ed58")


def test_homerun_board_jobs_are_read():
    from jobwatch.adapters import parse_html_jobs
    html = ('<meta name="homerun:company_id" content="com_x">'
            '<a href="/operator/en">Operator</a><a href="/operator">Operator</a>'
            '<a href="https://jobs.myne.eco/commissioning-engineer/en">Commissioning Engineer</a>'
            '<a href="/?lang=en">English</a><a href="https://myne.eco/">Our website</a>')
    jobs = parse_html_jobs(html, "https://jobs.myne.eco/", "Myne")
    assert sorted(j.url for j in jobs) == ["https://jobs.myne.eco/commissioning-engineer", "https://jobs.myne.eco/operator"]


# ------------------------------------------------- transient API errors (Nov 2026)
def _resp(status, body):
    import requests as rq
    r = rq.Response()
    r.status_code = status
    r._content = body.encode()
    return r


@pytest.mark.parametrize("first", [(500, "oops"), (200, "<html>maintenance</html>")])
def test_json_api_retries_once_after_server_error_or_html(monkeypatch, first):
    from jobwatch import fetch as fetch_mod
    monkeypatch.setattr(fetch_mod, "TRANSIENT_RETRY_SECONDS", 0)
    f = fetch_mod.Fetcher(Settings(request_delay_seconds=0))
    answers = [_resp(*first), _resp(200, '{"total": 1}')]
    monkeypatch.setattr(f.session, "post", lambda *a, **k: answers.pop(0))
    assert f.post_json("https://x.wd3.myworkdayjobs.com/wday/cxs/x/s/jobs", {}) == {"total": 1}
    answers[:] = [_resp(*first), _resp(200, '{"ok": true}')]
    monkeypatch.setattr(f.session, "get", lambda *a, **k: answers.pop(0))
    assert f.get_json("https://api.example.com/jobs") == {"ok": True}


def test_json_api_gives_up_after_one_retry(monkeypatch):
    import requests as rq
    from jobwatch import fetch as fetch_mod
    monkeypatch.setattr(fetch_mod, "TRANSIENT_RETRY_SECONDS", 0)
    f = fetch_mod.Fetcher(Settings(request_delay_seconds=0))
    calls = []
    monkeypatch.setattr(f.session, "post", lambda *a, **k: calls.append(1) or _resp(500, "down"))
    with pytest.raises(rq.HTTPError):
        f.post_json("https://x.wd3.myworkdayjobs.com/wday/cxs/x/s/jobs", {})
    assert len(calls) == 2


def test_json_api_waits_and_retries_once_after_429(monkeypatch):
    import requests as rq
    from jobwatch import fetch as fetch_mod
    slept = []
    monkeypatch.setattr(fetch_mod.time, "sleep", slept.append)
    f = fetch_mod.Fetcher(Settings(request_delay_seconds=0))
    busy = _resp(429, "Too Many Requests")
    busy.headers["Retry-After"] = "600"  # capped
    answers = [busy, _resp(200, '{"total": 3}')]
    monkeypatch.setattr(f.session, "post", lambda *a, **k: answers.pop(0))
    assert f.post_json("https://x.wd3.myworkdayjobs.com/wday/cxs/x/s/jobs", {}) == {"total": 3}
    assert slept == [fetch_mod.THROTTLE_MAX_SECONDS]
    calls = []
    monkeypatch.setattr(f.session, "post", lambda *a, **k: calls.append(1) or _resp(429, "slow down"))
    with pytest.raises(rq.HTTPError):
        f.post_json("https://x.wd3.myworkdayjobs.com/wday/cxs/x/s/jobs", {})
    assert len(calls) == 2 and slept[-1] == fetch_mod.THROTTLE_RETRY_SECONDS


def test_stops_waiting_on_429_once_a_site_family_keeps_throttling(monkeypatch):
    import requests as rq
    from jobwatch import fetch as fetch_mod
    slept = []
    monkeypatch.setattr(fetch_mod.time, "sleep", slept.append)
    f = fetch_mod.Fetcher(Settings(request_delay_seconds=0))
    calls = []
    monkeypatch.setattr(f.session, "post", lambda *a, **k: calls.append(1) or _resp(429, "slow down"))
    n = fetch_mod.THROTTLE_GIVE_UP_AFTER
    for i in range(n + 2):  # different tenants, same Workday family
        with pytest.raises(rq.HTTPError):
            f.post_json(f"https://t{i}.wd{i}.myworkdayjobs.com/wday/cxs/t/s/jobs", {})
    assert len(slept) == n and len(calls) == 2 * n + 2  # later tenants: one attempt, no wait
    answers = [_resp(429, "busy"), _resp(200, '{"ok": true}')]  # other sites still get the retry
    monkeypatch.setattr(f.session, "get", lambda *a, **k: answers.pop(0))
    assert f.get_json("https://api.smartrecruiters.com/v1/companies/x/postings") == {"ok": True}
    assert len(slept) == n + 1


def test_plain_get_retries_once_after_server_error(monkeypatch):
    from jobwatch import fetch as fetch_mod
    monkeypatch.setattr(fetch_mod, "TRANSIENT_RETRY_SECONDS", 0)
    f = fetch_mod.Fetcher(Settings(request_delay_seconds=0))
    monkeypatch.setattr(f, "_check_robots", lambda url: None)
    answers = [_resp(503, "busy"), _resp(200, "<rss></rss>")]
    monkeypatch.setattr(f.session, "get", lambda *a, **k: answers.pop(0))
    assert f.get("https://jobs.example.com/sitemap.xml").text == "<rss></rss>"


def test_successfactors_reports_the_sitemap_error_not_the_sitemal_404():
    class F(FakeFetcher):
        def get(self, url, **kw):
            self.calls.append(url)
            raise RuntimeError(("503 for " if url.endswith("/sitemap.xml") else "404 for ") + url)
    res = check_company(F(), Company("SBM", "https://careers.sbmoffshore.com/", adapter="successfactors"))
    assert res.error and "503" in res.error and "sitemap.xml" in res.error


def test_successfactors_not_a_feed_says_so_instead_of_the_sitemal_error():
    # careers.allianz.com: /sitemap.xml is an ordinary sitemap, /sitemal.xml answers 500
    class F(FakeFetcher):
        def get(self, url, **kw):
            self.calls.append(url)
            if url.endswith("/sitemal.xml"):
                raise RuntimeError("500 Server Error for " + url)
            return type("R", (), {"text": "<urlset><url><loc>https://x/about</loc></url></urlset>", "url": url})()
    res = check_company(F(), Company("AZ", "https://careers.allianz.com/", adapter="successfactors"))
    assert res.error and "no SuccessFactors job feed" in res.error and "500" not in res.error

def test_successfactors_empty_feed_is_zero_jobs_not_an_error():
    # careers.mbholdingco.com: /sitemap.xml is a valid but empty <urlset> while no jobs are open
    class F(FakeFetcher):
        def get(self, url, **kw):
            self.calls.append(url)
            if url.endswith("/sitemal.xml"):
                raise RuntimeError("404 Not Found for " + url)
            return type("R", (), {"text": '<?xml version="1.0"?><urlset xmlns="http://www.google.com/schemas/sitemap/0.9"></urlset>', "url": url})()
    res = check_company(F(), Company("MB", "https://careers.mbholdingco.com/", adapter="successfactors"))
    assert not res.error and res.method == "successfactors"


def test_workday_keeps_earlier_pages_when_a_later_page_fails():
    class F(FakeFetcher):
        def post_json(self, url, payload):
            if payload["offset"] > 0:
                raise RuntimeError("422 Client Error: Unprocessable Entity")
            return {"total": 40, "jobPostings": [
                {"title": f"Engineer {i}", "externalPath": f"/job/Nijmegen/E_{i}", "locationsText": "Nijmegen"}
                for i in range(20)]}
    res = check_company(F(), Company("NXP", "https://nxp.wd3.myworkdayjobs.com/careers", adapter="workday"), 300)
    assert not res.error and len(res.jobs) == 20


def test_json_api_4xx_error_includes_what_the_server_said(monkeypatch):
    import requests as rq
    from jobwatch import fetch as fetch_mod
    f = fetch_mod.Fetcher(Settings(request_delay_seconds=0))
    r = _resp(422, '{"errorCode": "S22", "message": "Invalid offset"}')
    r.url = "https://nxp.wd3.myworkdayjobs.com/wday/cxs/nxp/careers/jobs"
    monkeypatch.setattr(f.session, "post", lambda *a, **k: r)
    with pytest.raises(rq.HTTPError) as exc:
        f.post_json(r.url, {})
    assert "422" in str(exc.value) and "Invalid offset" in str(exc.value)
    assert exc.value.response.status_code == 422


def test_thank_you_pages_in_sitemaps_are_not_jobs():
    from jobwatch.discover import is_job_url
    base = "https://www.brunel.net/nl-nl/carriere/"
    assert not is_job_url(base + "it-en-telecom/it-traineeships/dutch-ai-traineeship/thank-you")
    assert not is_job_url(base + "it-en-telecom/it-traineeships/bedank-pagina-it-traineeship")
    assert not is_job_url("https://example.nl/vacatures/bedankt-voor-je-sollicitatie")
    assert is_job_url(base + "engineering/traineeships/instrumentation-process-automation-shell")
    assert is_job_url("https://www.brunel.net/en-nl/jobs/middelbaar-veiligheidskundige-tr-308399")


def test_talentbrew_category_pages_in_sitemaps_are_not_jobs():
    from jobwatch.discover import is_job_url
    base = "https://jobs.veolia.com/fr/"
    assert not is_job_url(base + "emplois/neuquen-operations-expertise-technique-r-and-d-laboratoire-jobs/2702/32139200/3865483-3843122/3")
    assert not is_job_url(base + "emplois/belgium-jobs/2702/2802361/2")
    assert is_job_url(base + "emploi/guerville/cadre-d-exploitation/3091/47779748864")
    assert is_job_url("https://jobs.thermofisher.com/global/en/job/R-01377063/Supply-Chain-Buyer")


def test_search_filter_links_with_hit_counts_are_not_jobs():
    # aecom.jobs lists title filters ("Environmental Consultant (1)") next to the jobs themselves
    from jobwatch.adapters import parse_html_jobs
    html = ('<main><a href="/locations/nld/job-titles/environmental-consultant/jobs/">Environmental Consultant (1)</a>'
            '<a href="/den-haag-nld/environmental-consultant/ABC123/job/">Environmental Consultant</a>'
            '<a href="/vacatures/process-engineer-12">Process Engineer (2)</a></main>')
    urls = {j.url for j in parse_html_jobs(html, "https://aecom.jobs/locations/nld/jobs/", "AECOM")}
    assert urls == {"https://aecom.jobs/den-haag-nld/environmental-consultant/ABC123/job/",
                    "https://aecom.jobs/vacatures/process-engineer-12"}


def test_sitemap_candidates_try_own_host_before_foreign_robots_sitemap():
    from jobwatch.discover import sitemap_candidates
    robots = "User-agent: *\r\nAllow: /\r\n\r\nSitemap: https://werk.ah.nl/sitemap.xml"
    cands = sitemap_candidates(FakeFetcher(html=robots), "https://www.werkenbijsmurfitwestrock.nl/")
    assert cands[0] == "https://www.werkenbijsmurfitwestrock.nl/sitemap.xml"
    assert cands[-1] == "https://werk.ah.nl/sitemap.xml"
    own = "Sitemap: https://www.example.nl/job-sitemap.xml"
    assert sitemap_candidates(FakeFetcher(html=own), "https://www.example.nl/x")[0] == \
        "https://www.example.nl/job-sitemap.xml"


def test_sitemap_candidates_prefer_careers_page_locale_over_foreign_language():
    from jobwatch.discover import sitemap_candidates
    robots = ("Sitemap: https://jobs.thermofisher.com/it/it/sitemap_index.xml\n"
              "Sitemap: https://jobs.thermofisher.com/global/en/sitemap_index.xml\n"
              "Sitemap: https://jobs.thermofisher.com/nl/nl/sitemap_index.xml\n")
    cands = sitemap_candidates(FakeFetcher(html=robots), "https://jobs.thermofisher.com/global/en/netherlands")
    assert cands[0] == "https://jobs.thermofisher.com/global/en/sitemap_index.xml"
    assert cands.index("https://jobs.thermofisher.com/nl/nl/sitemap_index.xml") < \
        cands.index("https://jobs.thermofisher.com/it/it/sitemap_index.xml")
    # a site-root careers page: Dutch/English before Italian, root sitemaps unaffected
    cands = sitemap_candidates(FakeFetcher(html=robots), "https://jobs.thermofisher.com/")
    assert cands.index("https://jobs.thermofisher.com/nl/nl/sitemap_index.xml") < \
        cands.index("https://jobs.thermofisher.com/it/it/sitemap_index.xml")


def test_sitemap_candidates_upgrade_http_robots_sitemap_on_https_site():
    from jobwatch.discover import sitemap_candidates
    robots = "Sitemap: http://www.pepsicojobs.com/sitemap.xml\n"
    cands = sitemap_candidates(FakeFetcher(html=robots), "https://www.pepsicojobs.com/main/")
    assert cands[0] == "https://www.pepsicojobs.com/sitemap.xml"
    assert not any(c.startswith("http://") for c in cands)
    # a plain-http careers page keeps http
    assert sitemap_candidates(FakeFetcher(html=robots), "http://www.pepsicojobs.com/")[0] == \
        "http://www.pepsicojobs.com/sitemap.xml"




def test_workday_location_facet_with_city_names():
    from jobwatch.adapters import workday_country_facet
    answer = {"facets": [
        {"facetParameter": "jobFamilyGroup", "values": [{"descriptor": "Netherlands Desk", "id": "fam"}]},
        {"facetParameter": "locations", "values": [
            {"descriptor": "Leiden, Netherlands", "id": "leiden"},
            {"descriptor": "Netherlands - Veldhoven", "id": "veldhoven"},
            {"descriptor": "Beerse, Belgium", "id": "beerse"},
            {"descriptor": "Raritan, NJ, United States", "id": "us"}]}]}
    assert workday_country_facet(answer, ["Netherlands", "Belgium"]) == {"locations": ["leiden", "veldhoven", "beerse"]}
    # an exact country facet still wins over city names
    answer["facets"].append({"facetParameter": "Location_Country", "values": [{"descriptor": "Netherlands", "id": "nl"}]})
    assert workday_country_facet(answer, ["Netherlands"]) == {"Location_Country": ["nl"]}
    # short codes like "NL"/"BE" are not matched loosely
    assert workday_country_facet({"facets": [{"facetParameter": "locations", "values": [
        {"descriptor": "BE Remote", "id": "x"}]}]}, ["Belgium"]) == {}


def test_workday_city_filter_also_reads_newest_unfiltered_jobs():
    from jobwatch.adapters import workday_country_facet
    answer = {"total": 900, "jobPostings": [{"title": "Process Engineer Veghel", "externalPath": "/job/NLD-Veghel/1"},
                                            {"title": "Buyer", "externalPath": "/job/US/2"}],
              "facets": [{"facetParameter": "locationMainGroup", "values": [
                  {"facetParameter": "locations", "descriptor": "Locations", "values": [
                      {"descriptor": "Netherlands - Remote", "id": "nl-remote"},
                      {"descriptor": "NLD - North Holland - Haarlem", "id": "haarlem"},
                      {"descriptor": "BELARUS - Minsk", "id": "minsk"},
                      {"descriptor": "USA - New Jersey", "id": "us"}]}]}]}
    assert workday_country_facet(answer, ["Netherlands", "Belgium"]) == {"locations": ["nl-remote", "haarlem"]}
    assert workday_country_facet(answer, ["Netherlands", "Belgium"], loose=False) == {}

    sent = []

    class F(FakeFetcher):
        settings = Settings(workday_countries=["Netherlands", "Belgium"])

        def post_json(self, url, payload):
            sent.append((payload["appliedFacets"], payload["offset"]))
            if payload["appliedFacets"]:
                return {"total": 1, "jobPostings": [{"title": "Chemist Haarlem", "externalPath": "/job/Haarlem/3"}]}
            return answer if payload["offset"] == 0 else {"total": 0, "jobPostings": []}

    res = check_company(F(), Company("Acme", "https://acme.wd3.myworkdayjobs.com/Ext"), 40)
    # the filtered job first, then the newest unfiltered ones (a Dutch site the city filter didn't cover)
    assert [j.title for j in res.jobs] == ["Chemist Haarlem", "Process Engineer Veghel", "Buyer"]
    assert sent[0] == ({}, 0) and sent[1] == ({"locations": ["nl-remote", "haarlem"]}, 0)


def test_html_job_card_link_uses_its_heading_as_title():
    from jobwatch.adapters import parse_html_jobs
    teaser = "Wil jij bijdragen aan een veilig en klimaatbestendig gebied? " * 5
    html = f"""<main>
      <a href="/werken-bij/alle-vacatures/1353298-adviseur-waterveiligheid/"><h3>Adviseur Waterveiligheid</h3>
         <p>{teaser}</p><span>Uren per week: 36</span></a>
      <a href="/werken-bij/alle-vacatures/1-procestechnoloog/">Procestechnoloog <b>Leiden</b></a>
      <a href="/werken-bij/alle-vacatures/4-chemist/"><strong>Junior Chemist</strong> {teaser}</a>
      <a href="/werken-bij/alle-vacatures/2-archivist/">Archivist</a>
      <a href="/werken-bij/alle-vacatures/3-lang/">{teaser}</a></main>"""
    jobs = parse_html_jobs(html, "https://www.example.nl/werken-bij/alle-vacatures/", "Acme")
    assert [j.title for j in jobs] == ["Adviseur Waterveiligheid", "Procestechnoloog Leiden", "Junior Chemist", "Archivist"]


@pytest.mark.parametrize("text,years", [
    # "N jaar ervaring" with nothing in between was not read at all (LyondellBasell, 2026-11-12)
    ("Master’s degree Chemische Technologie; 3-5 jaar ervaring in vergelijkbare chemische productieomgeving; "
     "Als energieke zelfstarter, hou je van uitdagingen", 3),
    ("Je hebt 3 jaar ervaring.", 3),
    ("5 yrs experience", 5),
    ("Als energieke zelfstarter hou je van uitdagingen.", None),     # not a "starter"
    ("Ideal for a starter.", 0),
    # no number, but clearly not a starter job (Envalior HSEQ Coördinator, 2026-11-12)
    ("Relevante ervaring met HSEQ in een productie- of procesindustrie, bij voorkeur in een chemische omgeving.", 3),
    ("You have relevant experience in a chemical plant.", 3),
    ("Several years of experience in process safety.", 3),
    ("Relevant experience is a plus.", None),
    ("Preferably some relevant experience in a plant.", None),
    ("Relevant experience through internships counts.", None),
    ("Ervaring met GIS-toepassingen is een pré.", None),
    ("You are a recent graduate with some relevant experience.", 0),
    ("You enjoy working in a team.", None),
])
def test_min_years_dutch_and_implied(text, years):
    assert min_years_required(text, implied=True) == years
    if years == 3 and not any(c.isdigit() for c in text):
        assert min_years_required(text) is None                      # the implied rule can be switched off


@pytest.mark.parametrize("text,expected", [
    # "good" Dutch is a requirement too (Haskoning / LyondellBasell, 2026-11-12)
    ("Goede mondelinge en schriftelijke vaardigheden in het Nederlands en Engels; Duits is een pré.", "required"),
    ("Goede communicatieve vaardigheden, zowel in het Nederlands als in het Engels.", "required"),
    ("Good written and spoken Dutch and English.", "required"),
    ("Strong communication skills in English and Dutch.", "required"),
    ("Join a strong Dutch brand with good benefits.", ""),
    ("We are a good Dutch employer.", ""),
    ("Good English skills; Dutch is a plus.", "lenient"),
    ("Excellent English. Good knowledge of Dutch is an advantage.", "lenient"),
    # bullets without full stops: the "pré" belongs to the bullet before (Eurofins, 2026-11-12)
    ("Bekend met LEAN Six Sigma of DOE technieken is een pré Een goede beheersing van de Nederlandse en Engelse "
     "taal, zowel in woord als geschrift Je bent zelfstandig", "required"),
    ("Experience with Aspen is a plus Fluent Dutch and English", "required"),
    ("Dutch is a plus", "lenient"),
    ("Basic Dutch is enough", "lenient"),
    # "goede beheersing van de Nederlandse taal" is always a no, even if Dutch is called a plus elsewhere
    ("Kennis van Nederlands is een pré. Verder vragen wij een goede beheersing van de Nederlandse taal.", "required"),
    ("Goede beheersing van de Engelse en Nederlandse taal.", "required"),
    ("Je hebt een uitstekende beheersing van het Nederlands", "required"),
    ("Je beheerst de Engelse taal; beheersing van de Nederlandse taal is een pré.", "lenient"),
])
def test_dutch_requirement_good_dutch(text, expected):
    from jobwatch.filters import dutch_requirement
    assert dutch_requirement(text) == expected


def test_implied_experience_is_ignored_for_junior_titles(settings):
    from jobwatch.experience import annotate_experience
    text = "You have relevant experience in a chemical plant. " * 10

    class F(FakeFetcher):
        pass
    f = F()
    f.settings = settings
    senior = Job(company="A", title="HSEQ Coördinator", url="https://a.nl/job/1", description=text)
    junior = Job(company="A", title="Junior Process Engineer", url="https://a.nl/job/2", description=text)
    annotate_experience(f, senior)
    annotate_experience(f, junior)
    assert senior.years == 3 and junior.years is None


def test_phd_project_links_count_as_jobs():
    # Wetsus PhD site: each position is /<year>-<nr>-phd-project/ with no 'job' or 'vacancy' in the path
    from jobwatch.adapters import parse_html_jobs
    html = '<html><body>' \
           '<a href="/2026-16-phd-project/">2026.16: Designing Next-Generation Water Treatment Trains</a>' \
           '<a href="/how-to-apply-2/">How to apply</a></body></html>'
    urls = [j.url for j in parse_html_jobs(html, "https://www.phdpositionswetsus.eu/available-research-position/", "Wetsus")]
    assert urls == ["https://www.phdpositionswetsus.eu/2026-16-phd-project/"]


def test_closed_postings_are_excluded():
    from jobwatch.config import load_settings
    from jobwatch.filters import title_ok
    from jobwatch.models import Job
    s = load_settings("config.yaml")
    t = "2026.16: Designing Water Treatment Trains for PFAS Removal"
    assert not title_ok(Job(company="Wetsus", title=t + " (Closed)", url="u", id="u"), s)
    assert title_ok(Job(company="Wetsus", title=t, url="u", id="u"), s)


def test_prefer_detail_pages_drops_agency_category_pages():
    from jobwatch.adapters import prefer_detail_pages
    base = "https://www.michaelpage.nl"
    jobs = [base + f"/job-detail/process-engineer-{i}/ref/jn-112026-68{i}" for i in range(3)]
    listings = [base + "/jobs/procurement-supply-chain/netherlands",
                base + "/jobs/procurement-supply-chain/sector-procurement-supply-chain"]
    assert prefer_detail_pages(listings + jobs) == jobs
    # too few detail pages: nothing is dropped
    assert prefer_detail_pages(listings + jobs[:1]) == listings + jobs[:1]
    # sites without detail pages are untouched
    plain = ["https://example.nl/vacatures/process-engineer-rotterdam", "https://example.nl/vacatures/123"]
    assert prefer_detail_pages(plain) == plain


@pytest.mark.parametrize("loc,expected", [
    ("Nederland, TX - ASU", False),          # Air Liquide's Texas plant, not the Netherlands
    ("Holland, MI", False),
    ("Amsterdam, NY; Houston, TX", False),
    ("Rotterdam; Houston, TX", True),        # a wanted place next to a US one still wins
    ("Bergen op Zoom, NB", True),            # Dutch province code, not a US state
])
def test_us_towns_named_like_dutch_places_are_not_kept(loc, expected):
    from jobwatch.filters import location_verdict
    s = Settings(location_keywords=["nederland", "netherlands", "holland", "amsterdam", "rotterdam",
                                    "bergen op zoom"],
                 foreign_location_keywords=["houston"])
    job = Job(company="Air Liquide B.V.", title="Plant Engineer", url="https://x.wd3.myworkdayjobs.com/s/job/a",
              location=loc)
    assert (location_verdict(job, s) == "keep") is expected


# ------------------------------------------------------------------ Workday once a day
def test_state_due_waits_between_reads(tmp_path):
    from datetime import datetime, timedelta, timezone
    st = State(tmp_path / "s.json")
    t0 = datetime(2026, 11, 18, 10, 0, tzinfo=timezone.utc)
    assert st.due("Shell", "workday_last_try", 21, now=t0)          # never tried -> due
    assert not st.due("Shell", "workday_last_try", 21, now=t0 + timedelta(hours=3))
    assert not st.due("Shell", "workday_last_try", 21, now=t0 + timedelta(hours=20))
    assert st.due("Shell", "workday_last_try", 21, now=t0 + timedelta(hours=21))
    assert st.due("Dow", "workday_last_try", 21, now=t0 + timedelta(hours=1))  # per company
    assert st.due("Shell", "workday_last_try", 0, now=t0)            # 0 = every run
    st.save()
    assert not State(tmp_path / "s.json").due("Shell", "workday_last_try", 21, now=t0 + timedelta(hours=22))


def test_shipped_config_reads_workday_every_36_hours():
    assert load_settings(ROOT / "config.yaml").workday_every_hours == 36


def test_run_reads_workday_sites_once_a_day(tmp_path, monkeypatch):
    from jobwatch import cli
    from jobwatch.models import CheckResult

    class F:
        allow_render = False
        def __init__(self, *a, **k): pass
        def close(self): pass

    read = []
    def fake_check(f, src, n):
        read.append(src.name)
        return CheckResult(src, jobs=[], method=src.adapter)
    adapters = {"WD Corp": "workday", "Site Corp": "sitemap"}
    monkeypatch.setattr(cli, "Fetcher", F)
    monkeypatch.setattr(cli, "check_company", fake_check)
    monkeypatch.setattr(cli, "resolve", lambda f, c, cache, force=False: Company(c.name, c.url, adapter=adapters[c.name]))
    csv = tmp_path / "c.csv"
    csv.write_text("name,priority,group,url,enabled\nWD Corp,High,x,https://wd.com,yes\n"
                   "Site Corp,High,x,https://site.com,yes\n", encoding="utf-8")
    args = ["run", "--config", str(ROOT / "config.yaml"), "--companies", str(csv),
            "--state", str(tmp_path / "s.json"), "--notify", "none"]
    assert main(args) == 0 and main(args) == 0
    assert read == ["WD Corp", "Site Corp", "Site Corp"]   # 2nd run: Workday waits, others read


def test_throttled_workday_sites_are_read_on_the_next_run(tmp_path, monkeypatch):
    # 20 Nov 2026: Workday answered 429 to the whole run and 72 sites then waited 21 h.
    # Once Workday keeps throttling, the rest are skipped unmarked and the 429 ones retried.
    from jobwatch import cli
    from jobwatch.models import CheckResult

    run = {"n": 0}
    class F:
        allow_render = False
        def __init__(self, *a, **k): self.hits = 0
        def close(self): pass
        def throttled(self, url): return run["n"] == 1 and self.hits >= 1

    read = []
    def fake_check(f, src, n):
        read.append((run["n"], src.name))
        if src.adapter == "workday" and run["n"] == 1:
            f.hits += 1
            return CheckResult(src, error="HTTPError: 429 Client Error: Too Many Requests", method="workday")
        return CheckResult(src, jobs=[], method=src.adapter)
    adapters = {"WD A": "workday", "WD B": "workday", "Site Corp": "sitemap"}
    monkeypatch.setattr(cli, "Fetcher", F)
    monkeypatch.setattr(cli, "check_company", fake_check)
    monkeypatch.setattr(cli, "resolve", lambda f, c, cache, force=False: Company(c.name, c.url, adapter=adapters[c.name]))
    csv = tmp_path / "c.csv"
    csv.write_text("name,priority,group,url,enabled\nWD A,High,x,https://a.com,yes\n"
                   "WD B,High,x,https://b.com,yes\nSite Corp,High,x,https://site.com,yes\n", encoding="utf-8")
    args = ["run", "--config", str(ROOT / "config.yaml"), "--companies", str(csv),
            "--state", str(tmp_path / "s.json"), "--notify", "none"]
    for n in (1, 2, 3):
        run["n"] = n
        assert main(args) == 0
    assert read == [(1, "WD A"), (1, "Site Corp"),                    # B skipped while throttled
                    (2, "WD A"), (2, "WD B"), (2, "Site Corp"),       # both read next run
                    (3, "Site Corp")]                                 # then once a day again


def test_jobtoolz_boards_list_their_jobs():
    # TÜV Austria Belgium, Vanheede, IVBO, DEKRA: Jobtoolz boards put jobs at /<lang>/<slug>,
    # which the plain link rules didn't see (0 listed while "Process Safety Engineer" was open)
    from jobwatch.adapters import parse_html_jobs
    html = ('<html><head><meta property="og:image" content="https://images.jobtoolz.com/assets/companies/1/x.jpg">'
            '</head><body><a href="/nl">NL version</a>'
            '<a href="https://jobs.vanheede.com/en/maintenance-supervisor"><h3>Maintenance supervisor</h3></a>'
            '<a href="/en/process-safety-engineer">Process Safety Engineer</a>'
            '<a href="/en/apply-spontaneously">Apply spontaneously</a>'
            '<a href="https://www.vanheede.com/en/about-our-group">About our group</a>'
            '<a href="https://jobtoolz.com/en/privacy-policy">Privacy policy</a></body></html>')
    jobs = parse_html_jobs(html, "https://jobs.vanheede.com/en", "Vanheede")
    assert sorted(j.title for j in jobs) == ["Maintenance supervisor", "Process Safety Engineer"]
    plain = html.replace("images.jobtoolz.com", "cdn.example.com")  # other sites: unchanged
    assert parse_html_jobs(plain, "https://www.example.com/en", "X") == []


def test_successfactors_job_page_in_mexico_is_dropped():
    # LyondellBasell's Rincon de Guadalupe (Mexico) job was once alerted as "Netherlands"
    # because its page location wasn't read; the schema.org address must decide.
    from jobwatch.enrich import parse_job_page
    from jobwatch.filters import resolve_location
    html = ('<html><body><div class="jobDisplayShell" itemscope="itemscope" itemtype="http://schema.org/JobPosting">'
            '<span itemprop="jobLocation" itemscope="" itemtype="http://schema.org/Place">'
            '<span itemprop="address" itemscope="" itemtype="http://schema.org/PostalAddress">'
            '<meta itemprop="addressLocality" content="Rincon de Guadalupe"><meta itemprop="addressRegion" content="SLP">'
            '<meta itemprop="postalCode" content="78395"><meta itemprop="addressCountry" content="MX"></span></span>'
            '<h1><span itemprop="title">Production Supervisor </span></h1>'
            '<p id="job-location" class="jobLocation"><span class="jobGeoLocation">SLP, MX, 78395</span></p>'
            '<span itemprop="description">' + "Lead the production shift team at our compounding plant. " * 12 +
            '</span></div></body></html>')
    info = parse_job_page(html)
    assert "mexico" in info["location"].lower()
    s = load_settings(ROOT / "config.yaml")
    j = Job("Lyondell Chemie Nederland B.V.", info["title"],
            "https://careers.lyondellbasell.com/job/Rincon-de-Guadalupe-Production-Supervisor-SLP-78395/1449223600/",
            info["location"], description=info["description"])
    assert not resolve_location(j, s)


def test_dutch_town_wins_over_wrong_country_on_agency_site():
    # TMC lists an MSD Animal Health job in Boxmeer (NL) with country "Mexico"
    from jobwatch.filters import resolve_location
    s = load_settings(ROOT / "config.yaml")
    j = Job("TMC", "Reliability Engineer", "https://www.themembercompany.com/careers/reliability-engineer-FmEAN",
            "Boxmeer, Mexico")
    assert resolve_location(j, s)


SF_RSS_TRANSLATED = """<?xml version="1.0" encoding="UTF-8"?>
<rss xmlns:g="http://base.google.com/ns/1.0"><channel>
<item><title>Functietitel: HSE Officer (all genders) (Lochem, NL)</title><description>x</description>
<link>https://mycareers.frieslandcampina.com/job/Lochem-HSE-Officer/1377776757/</link><g:id>1377776757</g:id><g:location>Lochem, NL</g:location></item>
<item><title>职位名称: HSE Officer (all genders) (Lochem, NL)</title><description>x</description>
<link>https://mycareers.frieslandcampina.com/job/Lochem-HSE-Officer/1377776257/</link><g:id>1377776257</g:id><g:location>Lochem, NL</g:location></item>
<item><title>Titre: HSE Officer (all genders) (Lochem, NL)</title><description>x</description>
<link>https://mycareers.frieslandcampina.com/job/Lochem-HSE-Officer/1377776557/</link><g:id>1377776557</g:id><g:location>Lochem, NL</g:location></item>
<item><title>Process Engineer (Leeuwarden, NL)</title><description>x</description>
<link>https://mycareers.frieslandcampina.com/job/Leeuwarden-Process-Engineer/1400/</link><g:id>1400</g:id><g:location>Leeuwarden, NL</g:location></item>
<item><title>Process Engineer (Leeuwarden, NL)</title><description>x</description>
<link>https://mycareers.frieslandcampina.com/job/Leeuwarden-Process-Engineer/1401/</link><g:id>1401</g:id><g:location>Leeuwarden, NL</g:location></item>
</channel></rss>"""


def test_successfactors_translated_copies_are_one_job():
    f = FakeFetcher(html=SF_RSS_TRANSLATED)
    res = check_company(f, Company("FrieslandCampina", "https://mycareers.frieslandcampina.com/", adapter="successfactors"))
    titles = [j.title for j in res.jobs]
    # the label is stripped and the translated copies collapse to the first one
    assert titles.count("HSE Officer (all genders)") == 1
    assert res.jobs[0].id == "1377776757"
    # two unlabelled postings with the same title are separate openings: both kept
    assert titles.count("Process Engineer") == 2


def test_successfactors_title_label_regex_leaves_normal_titles():
    from jobwatch.adapters import SF_TITLE_LABEL_RE
    assert SF_TITLE_LABEL_RE.sub("", "Stellenbezeichnung: Chemist") == "Chemist"
    assert SF_TITLE_LABEL_RE.sub("", "Munkakör megnevezése: Chemist") == "Chemist"
    assert SF_TITLE_LABEL_RE.sub("", "Chức vụ: Chemist") == "Chemist"
    for t in ("Scientist: Process Development", "Cargo Handler", "Titration Analyst"):
        assert SF_TITLE_LABEL_RE.sub("", t) == t


def test_smartrecruiters_country_filter_and_paging():
    base = "https://api.smartrecruiters.com/v1/companies/SGS/postings?limit=100&country=nl"
    page1 = [{"id": str(i), "name": f"Job {i}", "location": {"city": "Spijkenisse", "country": "nl"}}
             for i in range(100)]
    page2 = [{"id": "100", "name": "Junior Projectleider Bodem",
              "location": {"city": "Heeswijk Dinther", "country": "nl"}}]
    f = FakeFetcher(json_by_url={
        base: {"totalFound": 101, "content": page1},
        base + "&offset=100": {"totalFound": 101, "content": page2},
    })
    res = check_company(f, Company("SGS Nederland", "https://careers.smartrecruiters.com/SGS?country=nl"))
    assert not res.error and len(res.jobs) == 101
    assert res.jobs[-1].title == "Junior Projectleider Bodem"
    assert res.jobs[-1].url == "https://jobs.smartrecruiters.com/SGS/100"


def test_smartrecruiters_city_filter_keeps_only_that_site():
    base = "https://api.smartrecruiters.com/v1/companies/BoschGroup/postings?limit=100&country=nl"
    f = FakeFetcher(json_by_url={base: {"totalFound": 3, "content": [
        {"id": "1", "name": "Process Engineer", "location": {"city": "Tilburg", "country": "nl"}},
        {"id": "2", "name": "Service Technician", "location": {"city": "Nieuwegein", "country": "nl"}},
        {"id": "3", "name": "Quality Engineer", "location": {"city": " tilburg", "country": "nl"}},
    ]}})
    res = check_company(f, Company("Bosch Tilburg",
                                   "https://careers.smartrecruiters.com/BoschGroup?country=nl&city=Tilburg"))
    assert not res.error and [j.title for j in res.jobs] == ["Process Engineer", "Quality Engineer"]


def test_french_offres_emploi_job_links_are_recognised():
    from jobwatch.adapters import parse_html_jobs
    html = ('<a href="https://www.aperamchatelet.be/fr/offres-emploi/">Nous rejoindre</a>'
            '<a href="https://www.aperamchatelet.be/offres-emploi/ingenieur-fiabilite/">'
            '<p>Ingénieur fiabilité</p><span>Voir l\'offre</span></a>')
    jobs = parse_html_jobs(html, "https://www.aperamchatelet.be/fr/offres-emploi/", "Aperam")
    assert [(j.title, j.url) for j in jobs] == \
        [("Ingénieur fiabilité", "https://www.aperamchatelet.be/offres-emploi/ingenieur-fiabilite/")]


def test_talentsoft_offre_de_emploi_links_are_recognised():
    # ORES (Talentsoft) lists jobs at /offre-de-emploi/emploi-<slug>_<id>.aspx; the RSS page is no job
    from jobwatch.adapters import parse_html_jobs
    base = "https://jobs.ores.be/offre-de-emploi/liste-toutes-offres.aspx"
    html = ('<a href="/offre-de-emploi/tous-les-flux-rss.aspx">Tous les flux RSS</a>'
            '<a href="/offre-de-emploi/liste-toutes-offres.aspx?page=2&LCID=1036">2</a>'
            '<a href="/offre-de-emploi/emploi-technicien-electricien-namur-gedinne-h-f-x_3115.aspx">'
            'Technicien électricien Namur-Gedinne (H/F/X)</a>')
    jobs = parse_html_jobs(html, base, "ORES")
    assert [(j.title, j.url) for j in jobs] == [(
        "Technicien électricien Namur-Gedinne (H/F/X)",
        "https://jobs.ores.be/offre-de-emploi/emploi-technicien-electricien-namur-gedinne-h-f-x_3115.aspx")]


def test_talentsoft_english_board_skips_rss_and_basket_links():
    # Cerba Healthcare (Talentsoft /job/ board) shows "RSS and other feeds" and a saved-jobs basket
    from jobwatch.adapters import parse_html_jobs
    base = "https://cerbahealthcare-career.talent-soft.com/job/list-of-all-jobs.aspx?LCID=2057"
    html = ('<a href="/job/my-basket-of-jobs.aspx">Selection: 0 vacancy(s)</a>'
            '<a href="/job/all-rss-feeds.aspx">RSS and other feeds</a>'
            '<a href="/job/job-business-controller-rotterdam_23646.aspx">Business Controller - Rotterdam</a>')
    jobs = parse_html_jobs(html, base, "Cerba")
    assert [j.title for j in jobs] == ["Business Controller - Rotterdam"]


def test_html_reads_werkenbij_links_without_hyphen():
    # Euroma lists vacancies at /nl/werkenbij/<slug> (no hyphen, no "vacature" in the link)
    from jobwatch.adapters import parse_html_jobs
    html = """<html><body>
      <a href="/nl/werkenbij/qa-officer"><h3>QA Officer</h3></a>
      <a href="/nl/werkenbij/continuous-improvement-specialist">Continuous Improvement Specialist</a>
      <a href="/nl/over-ons">Over Euroma en onze fabrieken</a>
    </body></html>"""
    urls = [j.url for j in parse_html_jobs(html, "https://www.euroma.com/nl/werkenbij", "Euroma")]
    assert urls == ["https://www.euroma.com/nl/werkenbij/qa-officer",
                    "https://www.euroma.com/nl/werkenbij/continuous-improvement-specialist"]


def test_html_reads_offer_links():
    # Delpharm's job site lists vacancies at /en/offer/<id>; "what we offer" pages are not jobs
    from jobwatch.adapters import parse_html_jobs
    html = """<html><body>
      <a href="/en/offer/10649-NzY5MjMtdEppU0pF"><strong>Process Engineer H/F</strong></a>
      <a href="/en/what-we-offer">What we offer our employees</a>
    </body></html>"""
    urls = [j.url for j in parse_html_jobs(html, "https://job.delpharm.com/", "Delpharm")]
    assert urls == ["https://job.delpharm.com/en/offer/10649-NzY5MjMtdEppU0pF"]


def test_html_reads_banen_links():
    # Stedin lists vacancies at /banen/<city>/<title>/<id>/<id> ("banen" = jobs)
    from jobwatch.adapters import parse_html_jobs
    html = """<html><body>
      <a href="/banen/rotterdam/senior-python-developer/3297/38397721216">Senior Python Developer</a>
      <a href="/over-stedin/ons-net">Over Stedin en ons net</a>
    </body></html>"""
    urls = [j.url for j in parse_html_jobs(html, "https://werkenbij.stedin.net/", "Stedin")]
    assert urls == ["https://werkenbij.stedin.net/banen/rotterdam/senior-python-developer/3297/38397721216"]


def test_rediscover_when_a_discovered_page_breaks():
    """A page discovery picked (here a single job that has since gone: 404) is looked for again;
    errors on the page from companies.csv and empty feeds behave as before."""
    import dataclasses

    from jobwatch.cli import _should_rediscover
    from jobwatch.models import CheckResult

    c = Company("Bio Base", "https://jobs.example.be/en")
    moved = dataclasses.replace(c, adapter="html", url="https://jobs.example.be/en/environmental-engineer")
    same = dataclasses.replace(c, adapter="html", url="https://jobs.example.be/en/")
    feed = dataclasses.replace(c, adapter="recruitee", url="https://x.recruitee.com/")
    err = lambda src: CheckResult(src, error="HTTPError: 404 Client Error", method="html")  # noqa: E731
    assert _should_rediscover(c, moved, err(moved))
    assert not _should_rediscover(c, same, err(same))           # the hand-picked page: keep it
    assert not _should_rediscover(c, moved, CheckResult(moved))  # empty html page: no re-discovery each run
    assert _should_rediscover(c, feed, CheckResult(feed))        # empty job-system feed: look again
    assert not _should_rediscover(c, feed, CheckResult(feed, jobs=[Job(company="x", title="t", url="u", id="u")]))


def test_html_skips_filter_and_alert_links_on_the_listing_page():
    # Ennatuurlijk: field/region filter links point back to the vacancies page itself
    html = """<main>
      <a href="/werken-bij/vacatures-ennatuurlijk?f%5B0%5D=field%3A254">Techniek</a>
      <a href="/werken-bij/vacatures-ennatuurlijk?f%5B0%5D=region%3A227">Middenmeer</a>
      <a href="/werken-bij/vacatures-ennatuurlijk/vacature-alert">Vacature-alert aanmaken</a>
      <a href="/werken-bij/strategisch-assetmanager">Strategisch Assetmanager</a>
      <a href="/werken-bij/vacatures-ennatuurlijk?id=123">Procesingenieur Warmte</a>
    </main>"""
    jobs = parse_html_jobs(html, "https://ennatuurlijk.nl/werken-bij/vacatures-ennatuurlijk", "Ennatuurlijk")
    assert [j.title for j in jobs] == ["Strategisch Assetmanager", "Procesingenieur Warmte"]


def test_html_job_link_with_only_a_button_text_takes_its_title_from_the_link():
    # Hobré: the only link to each job is an "Apply Now" button (letters animated one by one)
    html = """<main>
      <div><div>Engineer</div><a href="/vacancies/engineer"><div>A p p l y N o w</div></a></div>
      <div><div>International Service Engineer</div>
           <a href="/vacancies/international-service-engineer">Apply Now</a></div>
      <a href="/vacancies/">Apply now</a>
      <a href="/vacancies/process-engineer">Read more</a>
      <a href="/vacancies/process-engineer">Process Engineer Analysers</a>
    </main>"""
    jobs = parse_html_jobs(html, "https://www.hobre.com/career", "Hobré")
    assert [(j.title, j.url) for j in jobs] == [
        ("Engineer", "https://www.hobre.com/vacancies/engineer"),
        ("International service engineer", "https://www.hobre.com/vacancies/international-service-engineer"),
        ("Process Engineer Analysers", "https://www.hobre.com/vacancies/process-engineer"),
    ]


from jobwatch.fetch import RobotsRules  # noqa: E402


def test_robots_rules_follow_the_standard_not_urllib_robotparser():
    ua = "jobwatch/1.0 (personal job alert script)"
    # Avature (koch.avature.net): the longest match wins, so "Allow: /*/careers" beats "Disallow: /"
    avature = RobotsRules("User-agent: *\nAllow: /$\nAllow: /careers\nDisallow: /careers/*qtvc=\n"
                          "Allow: /*/careers\nDisallow: /*/careers/*qtvc=\nDisallow: /\n", ua)
    assert avature.can_fetch("https://koch.avature.net/en_US/careers/SearchJobs")
    assert avature.can_fetch("https://koch.avature.net/")
    assert not avature.can_fetch("https://koch.avature.net/en_US/careers/SearchJobs?a=1&qtvc=x")
    assert not avature.can_fetch("https://koch.avature.net/other")
    # chane.eu: "?" is a literal character - only the page with a query is disallowed
    chane = RobotsRules("User-agent: *\nDisallow: /wp-json/\nDisallow: /nl/vacatures/?\n\n"
                        "User-agent: GPTBot\nDisallow: /\n", ua)
    assert chane.can_fetch("https://chane.eu/nl/vacatures/")
    assert not chane.can_fetch("https://chane.eu/nl/vacatures/?page=2")
    assert not chane.can_fetch("https://chane.eu/wp-json/x")
    # wildcards that urllib.robotparser ignored are honoured; a group for our own name wins
    assert not RobotsRules("User-agent: *\nDisallow: /*?\n", ua).can_fetch("https://x.com/jobs?country=BE")
    assert not RobotsRules("User-agent: *\nDisallow: /*$\n", ua).can_fetch("https://www.tprc.nl/")
    own = RobotsRules("User-agent: *\nAllow: /\n\nUser-agent: jobwatch\nDisallow: /jobs\n", ua)
    assert not own.can_fetch("https://x.com/jobs/1") and own.can_fetch("https://x.com/about")
    assert RobotsRules("User-agent: *\nDisallow:\n", ua).can_fetch("https://x.com/a")


def test_html_skips_avature_apply_step_and_back_links():
    html = """<main>
      <a href="https://jobs.totalenergies.com/en_US/careers/Home">&lt; Back</a>
      <a href="https://jobs.totalenergies.com/en_US/careers/JobDetail/Laborant/84744">Laborant</a>
      <a href="https://jobs.totalenergies.com/en_US/careers/ApplicationMethods?jobId=84744">En US</a>
    </main>"""
    jobs = parse_html_jobs(html, "https://jobs.totalenergies.com/en_US/careers/SearchJobs", "TotalEnergies")
    assert [j.title for j in jobs] == ["Laborant"]


def test_html_bekijk_vacature_button_counts_even_on_a_plain_link():
    # HKB Boiler Solutions: jobs live at /nl/<slug>, next to product pages at /nl/<slug>
    html = """<main>
      <a href="/nl/e-boiler">E-Boiler</a>
      <div><h3>Projectmanager</h3><a href="/nl/projectmanager-1">Bekijk vacature</a></div>
      <div><h3>Sales medewerker</h3><a href="/nl/sales-medewerker">Bekijk vacature</a></div>
      <a href="/nl/hybride-ketel">Read more</a>
      <a href="https://other.example/nl/x">Bekijk vacature</a>
    </main>"""
    jobs = parse_html_jobs(html, "https://hkbboiler.com/nl/vacatures", "HKB")
    assert [(j.title, j.url) for j in jobs] == [
        ("Projectmanager", "https://hkbboiler.com/nl/projectmanager-1"),
        ("Sales medewerker", "https://hkbboiler.com/nl/sales-medewerker"),
    ]


def test_enabled_laptop_is_skipped_only_on_github_actions(tmp_path, monkeypatch):
    from jobwatch.config import load_companies
    p = tmp_path / "companies.csv"
    p.write_text("name,url,enabled\nA,https://a.example/jobs,laptop\nB,https://b.example/jobs,yes\n"
                 "C,https://c.example/jobs,no\n", encoding="utf-8")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert [c.name for c in load_companies(p) if c.enabled] == ["B"]
    monkeypatch.delenv("GITHUB_ACTIONS")
    assert [c.name for c in load_companies(p) if c.enabled] == ["A", "B"]


def test_longer_include_phrase_beats_excluded_word():
    from jobwatch.config import Settings
    from jobwatch.filters import title_ok
    from jobwatch.models import Job
    s = Settings(include_keywords=["product developer", "engineer"], exclude_keywords=["developer", "senior"])
    ok = lambda t: title_ok(Job(company="x", title=t, url="u"), s)  # noqa: E731
    assert ok("Junior Product Developer Food")
    assert not ok("Software Developer")
    assert not ok("Senior Product Developer")  # "senior" has no include phrase that wins over it


def test_parse_html_jobs_reads_emply_job_links():
    # NEO NL: werken-bij page links to Emply ads whose paths carry no job word
    html = ('<a href="https://neonl.career.emply.com/ad/manager-engineering/90l1in/en">Manager Engineering</a>'
            '<a href="https://neonl.career.emply.com/ad/project-manager/d5203c/nl">Project Manager</a>'
            '<a href="https://www.neonl.com/nieuws/">Nieuws en updates</a>')
    jobs = parse_html_jobs(html, "https://www.neonl.com/werken-bij/", "NEO NL")
    assert [j.title for j in jobs] == ["Manager Engineering", "Project Manager"]


def test_link_already_shown_under_other_company_is_not_new_again():
    from jobwatch.cli import _drop_already_shown
    from jobwatch.models import Job
    url = "https://careers.cargill.com/en/job/mechelen/manufacturing-and-supply-chain-trainee/23251/94772630992"
    shown = [{"company": "Cargill (Belgium)", "id": url, "url": url}]
    again = Job(company="Cargill B.V.", title="Manufacturing and supply chain trainee", url=url + "/", id=url)
    other = Job(company="Cargill B.V.", title="Process Engineer", url="https://careers.cargill.com/en/job/x/1", id="1")
    assert _drop_already_shown([again, other], shown) == [other]


# 2026-12-05: postings that asked for experience still reached the alerts
def test_teaser_jsonld_description_gets_page_text():
    from jobwatch.enrich import parse_job_page

    ld = {"@context": "https://schema.org", "@type": "JobPosting", "title": "Environmental Specialist",
          "description": "<p>About this vacancy. " + "We are looking for an Environmental Specialist. " * 10 + "</p>"}
    page = ('<html><head><script type="application/ld+json">' + json.dumps(ld) + "</script></head><body>"
            "<h1>Environmental Specialist</h1><main>" + "<p>Independently manage environmental files.</p>" * 30
            + "<ul><li>At least 5 years of relevant work experience in an industrial environment.</li></ul>"
            "</main></body></html>")
    assert min_years_required(parse_job_page(page)["description"], implied=True) == 5


def test_double_escaped_jsonld_description_is_plain_text():
    from jobwatch.enrich import parse_job_page

    ld = {"@type": "JobPosting", "title": "HSE Specialist",
          "description": "&lt;ul&gt;&lt;li&gt;Ervaring in een HSE-functie binnen een productieomgeving&lt;/li&gt;&lt;/ul&gt;"}
    desc = parse_job_page('<script type="application/ld+json">' + json.dumps(ld) + "</script>")["description"]
    assert "<li>" not in desc


@pytest.mark.parametrize("text", [
    "Minimaal een MVK-diploma met jaren aanvullende werkervaring, HVK-diploma heeft de voorkeur.",
    "Ben jij een ervaren onderhoudstechnieker die graag sleutelt aan installaties?",
    "Ervaring in een HSE-functie binnen een technische of productieomgeving.",
    "You have experience in a similar role within manufacturing.",
])
def test_implied_experience_phrases(text):
    assert min_years_required(text, implied=True) == 3


def test_minimum_two_years_is_not_a_starter_job(settings):
    from jobwatch.filters import experience_ok

    years = min_years_required("Minimum of two years’ relevant experience in supply chain")
    assert years == 2 and not experience_ok(Job("X", "a", "u", years=years), settings)
    years = min_years_required("1-2 years’ experience in food science, could be a great starters function")
    assert years == 1 and experience_ok(Job("X", "a", "u", years=years), settings)


def test_flemish_technician_title_is_skipped(settings):
    assert not is_relevant(Job("X", "Onderhoudstechnieker chemie - vast contract", "u"), settings)


# 2026-12-05: ESG titles count only when the description asks for a chemical / process engineer
def test_run_keeps_esg_roles_only_for_chemical_or_process_engineers(tmp_path, monkeypatch):
    companies = tmp_path / "companies.csv"
    companies.write_text(
        "name,priority,group,url,enabled,adapter,render,link_type,note\n"
        "Example,High,Chemicals,https://example.com/vacatures,yes,auto,never,Careers page,\n",
        encoding="utf-8",
    )
    pages = {
        "https://example.com/vacatures": HTML,
        "https://example.com/vacatures/esg-analyst-1": "<p>Rotterdam, Netherlands. You are a chemical engineer "
                                                       "or process engineer by training. Starters welcome.</p>",
        "https://example.com/vacatures/esg-specialist-2": "<p>Rotterdam, Netherlands. You have a technical "
                                                          "background or a degree in finance. Starters welcome.</p>",
    }

    def fake_get(self, url, **kw):
        if url not in pages:
            raise ConnectionError("unreachable")
        return type("R", (), {"text": pages[url], "url": url})()

    monkeypatch.setattr("jobwatch.fetch.Fetcher.get", fake_get)
    emails = []
    monkeypatch.setattr(notify, "send_email", lambda *a: emails.append(a) or True)
    args = ["--companies", str(companies), "--state", str(tmp_path / "state.json"), "--no-render",
            "--config", str(ROOT / "config.yaml")]
    assert main(["run", *args]) == 0
    pages["https://example.com/vacatures"] = HTML.replace(
        "</ul>",
        '<li><a href="/vacatures/esg-analyst-1">ESG Analyst</a></li>'
        '<li><a href="/vacatures/esg-specialist-2">ESG Specialist</a></li></ul>')
    assert main(["run", *args]) == 0
    _, text, _ = emails[0]
    assert "ESG Analyst" in text and "description: chemical engineer" in text
    assert "ESG Specialist" not in text      # "technical background" is not enough for an ESG title


def test_job_page_title_skips_menu_h1s_when_og_title_has_site_suffix():
    # WTS Energy: the menu has <h1>s before the page's own heading; og:title is "<heading> | <site>"
    from jobwatch.enrich import parse_job_page
    html = ('<html><head><meta property="og:title" content="Pipeline Engineer | WTS Energy"></head><body>'
            '<nav><h1>Find Jobs at energy companies.</h1><h1>Learn more about us.</h1></nav>'
            '<main><h1>Pipeline Engineer</h1><p>Rotterdam</p></main></body></html>')
    assert parse_job_page(html)["title"] == "Pipeline Engineer"


def test_all_rd_titles_are_favourites():
    """2026-12-07: every R&D title alerts directly; seniority, software and market research stay out."""
    from jobwatch.filters import is_favourite, title_ok
    s = load_settings(ROOT / "config.yaml")
    for t in ["R&D Scientist", "R & D Engineer", "Research Engineer", "Junior Scientist", "Development Engineer",
              "Innovation Engineer", "R&I Engineer", "Promovendus", "PhD candidate", "Ontwikkelingsingenieur"]:
        j = Job("x", t, "u")
        assert title_ok(j, s) and is_favourite(j, s), t
    for t in ["Senior Scientist", "R&D Manager", "R&D Intern", "Software Developer R&D", "Market Research Analyst",
              "UX Researcher"]:
        assert not title_ok(Job("x", t, "u"), s), t


def test_empty_overlay_link_takes_the_card_heading():
    """AcademicTransfer: an empty <a> laid over the card; the title is the card's <h3>."""
    from jobwatch.adapters import parse_html_jobs
    html = ('<div class="card"><a href="/en/jobs/366094/phd-in-chemistry-lego/" class="absolute inset-0"></a>'
            '<div><h3>PhD in Chemistry on Luminescent Objects</h3><p>TU/e</p></div></div>')
    jobs = parse_html_jobs(html, "https://www.academictransfer.com/en/jobs/?organisation=636", "TU/e")
    assert [(j.title, j.url) for j in jobs] == [
        ("PhD in Chemistry on Luminescent Objects", "https://www.academictransfer.com/en/jobs/366094/phd-in-chemistry-lego/")]


def test_university_phd_needs_a_field_fit():
    """2026-12-07: at a university a bare PhD/postdoc title is not a favourite; a field word is."""
    from jobwatch.filters import is_academic, is_favourite
    s = load_settings(ROOT / "config.yaml")
    assert is_academic("Universities", s) and not is_academic("Chemicals & process", s)
    assert is_favourite(Job("TU", "PhD candidate in Constitutional Law", "u"), s)
    assert not is_favourite(Job("TU", "PhD candidate in Constitutional Law", "u"), s, academic=True)
    assert is_favourite(Job("TU", "Postdoc in catalysis", "u"), s, academic=True)
    assert is_favourite(Job("TU", "PhD chemical engineering", "u"), s, academic=True)


def test_empty_discovered_page_is_rechecked_within_a_day():
    """Discovery once followed a 'working here' link to a page with no jobs, while the careers
    page in companies.csv lists them (NEO NL). That choice must not stick for two weeks."""
    import dataclasses
    from datetime import datetime, timedelta, timezone

    from jobwatch import discover as d
    from jobwatch.cli import _discovered_page_empty
    from jobwatch.models import CheckResult

    c = Company("NEO", "https://www.example.com/werken-bij/")
    picked = dataclasses.replace(c, adapter="html", url="https://www.example.com/contact/werken-bij-neo/")
    same = dataclasses.replace(c, adapter="html")
    job = Job(company="NEO", title="Engineer", url="u", id="u")
    assert _discovered_page_empty(c, picked, CheckResult(picked))
    assert not _discovered_page_empty(c, same, CheckResult(same))                     # csv page: keep
    assert not _discovered_page_empty(c, picked, CheckResult(picked, jobs=[job]))     # has jobs
    assert not _discovered_page_empty(c, picked, CheckResult(picked, error="x"))      # errors: invalidate

    now = datetime.now(timezone.utc)
    cache = {"discovered": {"from": c.url, "adapter": "html", "url": picked.url,
                            "at": now.isoformat(timespec="seconds"), "v": d.DISCOVER_VERSION}}
    d.expire_soon(cache)
    age = now - datetime.fromisoformat(cache["discovered"]["at"])
    assert timedelta(days=d.REDISCOVER_DAYS - 1) - timedelta(minutes=1) <= age <= timedelta(days=d.REDISCOVER_DAYS - 1, minutes=1)
    old = (now - timedelta(days=d.REDISCOVER_DAYS - 0.5)).isoformat(timespec="seconds")
    cache["discovered"]["at"] = old
    d.expire_soon(cache)
    assert cache["discovered"]["at"] == old                     # already due sooner: unchanged
    d.expire_soon({})                                           # no cache entry: no error


def test_html_read_more_button_counts_when_its_link_ends_in_a_job_title():
    # PureBlue: each job card's only link is "Lees meer" -> /nl/<job-title>, next to product pages
    html = """<main>
      <div class="item"><h3>Process Engineer</h3><a href="/nl/process-engineer">Lees meer</a></div>
      <div class="item"><h3>Electrical Engineer</h3><a href="/nl/electrical-engineer">Lees meer</a></div>
      <a href="/nl/contact">Solliciteer nu!</a>
      <a href="/nl/hybride-ketel">Lees meer</a>
      <a href="/nl/engineering">Read more</a>
      <a href="https://other.example/nl/process-engineer">Read more</a>
    </main>"""
    jobs = parse_html_jobs(html, "https://pureblue.nl/nl/werken-bij", "PureBlue")
    assert [j.url for j in jobs] == ["https://pureblue.nl/nl/process-engineer",
                                     "https://pureblue.nl/nl/electrical-engineer"]
    assert jobs[0].title.lower() == "process engineer"


def test_technical_university_boilerplate_is_not_a_description_fit(settings):
    from jobwatch.filters import description_fit
    # University of Twente's footer is on every posting, so it says nothing about the job
    boiler = ("PhD position on data-driven support at work. The University of Twente is a technical "
              "university with a people-first approach. De Universiteit Twente is een technische universiteit.")
    assert description_fit(boiler, settings) == ""
    assert description_fit("You hold an MSc degree from a technical university.", settings)
    assert description_fit("Je hebt een master aan een technische universiteit afgerond.", settings)


# 2026-12-12: Cornerstone cards rendered before the page filled them in
def test_parse_html_jobs_skips_placeholder_titles():
    base = "https://nippongases.csod.com/ux/ats/careersite/4/home?c=nippongases&lang=en-GB"
    req = "https://nippongases.csod.com/ux/ats/careersite/4/home/requisition/{}?c=nippongases&lang=en-GB"
    html = (f'<a href="{req.format(2270)}">Storingstechnieker</a>'
            f'<a href="{req.format(2232)}">***JOB TITLE***</a>'
            f'<a href="{req.format(2233)}">{{{{jobTitle}}}}</a>')
    jobs = parse_html_jobs(html, base, "Nippon Gases")
    assert [j.title for j in jobs] == ["Storingstechnieker"]


def test_title_from_url_drops_trailing_locale_tag():
    from jobwatch.adapters import title_from_url
    url = "https://jobs.unilin.com/en/jobs/young-graduate-process-engineer_96991_nl-nl"
    assert title_from_url(url) == "Young graduate process engineer"
    # a slug without a locale tag keeps all its words
    assert title_from_url("https://x.nl/vacatures/process-engineer-den-bosch") == "Process engineer den bosch"


def test_parse_html_jobs_reads_hiring_links_and_drops_more_information():
    html = """<section><h2>CelSian has the following open positions</h2>
      <a href="https://www.celsian.com/hiring/glass-technologist"><span><strong>Glass technologist</strong>
      <ul><li>Eindhoven</li></ul></span><span>More information</span></a>
      <a href="https://www.celsian.com/hiring/">Hiring</a></section>"""
    jobs = parse_html_jobs(html, "https://www.celsian.com/career", "CelSian")
    assert [j.url for j in jobs] == ["https://www.celsian.com/hiring/glass-technologist"]
    assert jobs[0].title == "Glass technologist Eindhoven"


def test_html_card_title_is_the_main_heading_not_a_category_label():
    from jobwatch.adapters import parse_html_jobs
    html = """<main>
      <a href="/join-us/compliance-officer/" class="jobs__item">
        <h6>Compliance</h6><h3>Compliance Officer</h3><div class="country">Bulgaria, Sofia</div></a>
      <a href="/join-us/process-engineer/" class="jobs__item">
        <h6>Production</h6><h3>Process Engineer</h3><div class="country">Belgium, Antwerp</div></a>
    </main>"""
    jobs = parse_html_jobs(html, "https://www.huvepharma.com/join-us/", "Huvepharma")
    assert sorted(j.title for j in jobs) == ["Compliance Officer", "Process Engineer"]


def test_job_page_title_from_json_ld_is_unescaped():
    from jobwatch.enrich import parse_job_page
    page = ('<html><head><script type="application/ld+json">{"@type": "JobPosting", '
            '"title": "Superviseur HSE \\u2013 Pr&#233;paration d&#39;Arr&#234;t (H/F)"}</script></head>'
            '<body><h1>x</h1></body></html>')
    assert parse_job_page(page)["title"] == "Superviseur HSE \u2013 Pr\u00e9paration d'Arr\u00eat (H/F)"


@pytest.mark.parametrize(
    "title,description,reason",
    [
        ("ASM Global Early Careers | Engineering & Technology", "", "early career"),
        ("Engineer, Field Process (New Graduate /Early-Career)", "", "early career"),
        ("Graduate Programme Process Engineering 2027", "", "early career"),
        ("Traineeship Procestechnologie", "", "early career"),
        ("Process Engineer", "We train you on the job. No prior experience required.", "no experience needed"),
        ("Procesoperator", "Werkervaring is niet\n vereist, wel een diploma.", "no experience needed"),
        ("Ingénieur procédés", "Aucune expérience requise.", "no experience needed"),
        ("Process Engineer", "You have 3+ years of experience in a chemical plant.", ""),
        ("Junior Process Engineer", "", ""),           # 'junior' alone is not a programme
        ("Graduate Process Engineer", "", ""),         # nor is 'graduate' alone
    ],
)
def test_early_career(settings, title, description, reason):
    from jobwatch.filters import early_career
    assert early_career(Job("X", title, "u", description=description), settings) == reason


def test_early_career_label_shown_and_kept_for_repeats(tmp_path):
    from jobwatch.notify import meta
    from jobwatch.state import State
    j = Job("ASM", "ASM Global Early Careers", "https://x/1", location="Almere", favourite=True, early="early career")
    assert meta(j).startswith("early career · Almere")
    st = State(tmp_path / "s.json")
    st.remember_shown([j])
    (r,) = st.shown_within(24)
    assert r.early == "early career" and r.favourite


def test_description_fit_accented_keyword(settings):
    """'bèta' used to be compared as 'bèta | beta' and never matched."""
    from jobwatch.filters import description_fit
    assert description_fit("Je hebt een bèta-opleiding afgerond.", settings, ["bèta"]) == "bèta"
    assert description_fit("Je hebt een beta opleiding afgerond.", settings, ["bèta"]) == "bèta"
    assert description_fit("Je hebt een alpha opleiding.", settings, ["bèta"]) == ""


def test_resolve_upgrades_cached_http_feed_when_discovery_fails(monkeypatch):
    # discovery failing must not keep an old http:// sitemap (port 80 times out from the runner)
    from jobwatch import discover as d
    from jobwatch.models import Company

    def boom(f, company):
        raise ConnectionError("timeout")

    monkeypatch.setattr(d, "discover", boom)
    company = Company(name="Example", url="https://www.example.com/main/")
    cache = {"discovered": {"from": company.url, "adapter": "sitemap", "url": "http://www.example.com/sitemap.xml",
                            "at": "2000-01-01T00:00:00+00:00", "v": d.DISCOVER_VERSION}}
    got = d.resolve(None, company, cache)
    assert (got.adapter, got.url) == ("sitemap", "https://www.example.com/sitemap.xml")


def test_job_page_location_us_state_header_is_abroad():
    # jobs.scjohnson.com (Radancy): the header says "Racine, Wisconsin" and the page's related
    # jobs mention the Netherlands - the job must not be kept as a Dutch one
    from jobwatch.enrich import parse_job_page
    from jobwatch.filters import location_verdict
    html = ("<html><body><h1>Material and Waste Management Coordinator</h1>"
            '<p class="ajd_header__location ajd_header__job-info">Racine, Wisconsin</p>'
            "<p>" + "Coordinate material handling and waste streams at the plant. " * 10 + "</p>"
            "<p>Other jobs: Mijdrecht, Netherlands</p></body></html>")
    info = parse_job_page(html)
    assert info["location"] == "Racine, Wisconsin, United States"
    s = Settings(location_keywords=["netherlands"], foreign_location_keywords=["united states"])
    url = "https://jobs.scjohnson.com/en/job/racine/material-and-waste-management-coordinator/5362/1"
    job = Job("S.C. Johnson", info["title"], url, location=info["location"], description=info["description"])
    assert location_verdict(job, s, use_page=True) == "drop"
    # plain Dutch places are unaffected
    nl = parse_job_page(html.replace("Racine, Wisconsin", "Mijdrecht, Netherlands"))
    assert nl["location"] == "Mijdrecht, Netherlands"


def test_job_page_json_ld_with_raw_tab_is_read():
    # careers.unilever.com (TalentBrew): the JSON-LD description holds a raw tab, which strict
    # JSON rejects; the Englewood Cliffs (US) job was then alerted as "Netherlands"
    from jobwatch.enrich import parse_job_page
    ld = ('{"@context":"http://schema.org","@type":"JobPosting","title":"Associate Scientist",'
          '"description":"What you will do:\t- Execute R&D activities",'
          '"jobLocation":[{"@type":"Place","address":{"@type":"PostalAddress",'
          '"addressLocality":"Englewood Cliffs","addressCountry":"United States of America"}}]}')
    html = f'<html><head><script type="application/ld+json">{ld}</script></head><body><h1>x</h1></body></html>'
    info = parse_job_page(html)
    assert info["title"] == "Associate Scientist"
    assert info["location"] == "Englewood Cliffs, United States of America"


def test_academic_faculty_blurb_is_not_a_description_fit(settings):
    """TU Delft's civil-engineering faculty paragraph ("... traffic and transport, water
    technology, and delta technology") made two concrete PhD/postdoc jobs alert."""
    from jobwatch.filters import description_fit, drop_boilerplate
    text = ("You will model eigenstresses in reinforced concrete. Faculty of Civil Engineering and "
            "Geosciences The Faculty (CEG) is committed to research in civil engineering, applied earth "
            "sciences, traffic and transport, water technology, and delta technology. Conditions apply.")
    s = load_settings(Path(__file__).resolve().parents[1] / "config.yaml")
    assert description_fit(text, s) == "water technology"
    assert description_fit(drop_boilerplate(text, s.academic_ignore_phrases), s) == ""
    kept = "You hold an MSc in chemical engineering. " + text
    assert description_fit(drop_boilerplate(kept, s.academic_ignore_phrases), s) != ""


def test_job_id_ignores_session_pagestamp():
    from jobwatch.models import Job
    base = "https://jobs-eu.example.com/mce/vacancy/find/results/action/posbrowser_resetto/"
    a = Job("X", "Engineering", base + "?filter_poscodelist2=444&pagestamp=3949640e-bfa1")
    b = Job("X", "Engineering", base + "?filter_poscodelist2=444&pagestamp=5ca98b14-2e35")
    assert a.id == b.id == base + "?filter_poscodelist2=444"
    assert a.url.endswith("3949640e-bfa1")  # the link itself is kept
    plain = "https://example.com/jobs/12?ref=abc"
    assert Job("X", "t", plain).id == plain
    explicit = Job("X", "t", base + "?pagestamp=1", id=base + "?pagestamp=1")
    assert explicit.id == base
    assert Job("X", "t", "", id="REQ-42").id == "REQ-42"


def test_vacancyapi_reads_all_pages():
    base = "https://www.tatasteeljobs.nl"
    pages = {
        1: {"vacancies": [{"id": 898, "slug": "young-professional-proces-innovatietechnoloog",
                           "title": "Young professional Proces & Innovatietechnoloog", "city": "IJmuiden",
                           "created": "2026-12-28T14:30:37+01:00", "internal_vacancy": False},
                          {"id": 5, "slug": "intern", "title": "Internal only", "internal_vacancy": True}],
            "meta": {"totalPageCount": 2}},
        2: {"vacancies": [{"id": 170, "slug": "operator", "title": "Operator", "city": "IJmuiden"}],
            "meta": {"totalPageCount": 2}},
    }

    class F(FakeFetcher):
        def get_json(self, url, **kw):
            assert kw["headers"]["X-Requested-With"] == "XMLHttpRequest"
            self.calls.append(url)
            return pages[int(url.rsplit("pageNumber=", 1)[1])]

    r = check_company(F(), Company("Tata Steel", f"{base}/vacatures", adapter="vacancyapi"), max_jobs=200)
    assert [j.title for j in r.jobs] == ["Young professional Proces & Innovatietechnoloog", "Operator"]
    assert r.jobs[0].url == f"{base}/vacature/898/young-professional-proces-innovatietechnoloog"
    assert r.jobs[0].location == "IJmuiden, Netherlands"
