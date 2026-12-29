"""Plain data classes shared across the package."""
from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# query parameters that change on every visit (session stamps); dropped from job ids
# so the same link isn't counted as a new job each run. eArcu portals add "pagestamp".
VOLATILE_PARAMS = {"pagestamp"}


def stable_id(url: str) -> str:
    """The URL without session-stamp query parameters."""
    if "?" not in url:
        return url
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if k.lower() not in VOLATILE_PARAMS]
    if len(query) == len(parse_qsl(parts.query, keep_blank_values=True)):
        return url
    return urlunsplit(parts._replace(query=urlencode(query)))


@dataclass
class Company:
    name: str
    url: str
    priority: str = ""
    group: str = ""
    link_type: str = ""
    enabled: bool = True
    adapter: str = "auto"      # auto | workday | greenhouse | lever | recruitee | smartrecruiters | workable | personio | oracle | successfactors | eightfold | ashby | pinpoint | hibob | sitemap | vacancyapi | html
    render: str = "auto"       # auto | never | always  (Playwright for JS-heavy pages)
    note: str = ""


@dataclass
class Job:
    company: str
    title: str
    url: str
    location: str = ""
    posted: str = ""
    id: str = ""
    years: int | None = None      # min. years of experience asked (None = not stated)
    favourite: bool = False       # title matches a favourite keyword
    description: str = ""         # job text, when already read from the job page
    repeat: bool = False          # already shown in an earlier alert (within repeat_hours)
    found: str = ""               # when jobwatch first showed it ("2026-10-13 15:05")
    fit: str = ""                 # description phrase that made a generic title count ("chemical engineering")
    dutch: str = ""               # "" | "basic Dutch OK" (description accepts basic/intermediate Dutch)
    early: str = ""               # "" | "early career" | "no experience needed" - starred for that reason

    def __post_init__(self) -> None:
        self.id = stable_id(self.id or self.url) or self.title


@dataclass
class CheckResult:
    company: Company
    jobs: list[Job] = field(default_factory=list)
    error: str = ""
    method: str = ""
