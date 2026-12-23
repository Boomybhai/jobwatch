"""Load settings (config.yaml) and the company list (companies.csv)."""
from __future__ import annotations

import csv
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .models import Company

TRUE = {"yes", "y", "true", "1"}
# enabled=laptop: check on the PC/laptop, skip on GitHub Actions (sites such as Workday block the runners)
LAPTOP_ONLY = {"laptop", "pc", "local"}


def _enabled(value: str) -> bool:
    import os
    v = (value or "yes").strip().lower()
    if v in LAPTOP_ONLY:
        return os.environ.get("GITHUB_ACTIONS", "").lower() != "true"
    return v in TRUE


@dataclass
class Settings:
    include_keywords: list[str] = field(default_factory=list)
    exclude_keywords: list[str] = field(default_factory=list)
    favourite_keywords: list[str] = field(default_factory=list)
    only_favourites: bool = False
    check_description: bool = True      # with only_favourites: read generic-title jobs' descriptions
    description_keywords: list[str] = field(default_factory=list)  # ...and keep them if one of these appears
    skip_if_fluent_dutch_required: bool = False  # drop jobs whose description clearly demands fluent Dutch
    check_experience: bool = True
    max_years_experience: int = 5
    keep_if_experience_unknown: bool = True
    location_keywords: list[str] = field(default_factory=list)
    foreign_location_keywords: list[str] = field(default_factory=list)
    keep_unmatched_locations: bool = True  # False = only alert when the job is placed in a wanted country
    request_delay_seconds: float = 2.0
    timeout_seconds: float = 25.0
    user_agent: str = "jobwatch/1.0 (personal job alert script)"
    respect_robots_txt: bool = True
    max_jobs_per_api: int = 200
    min_priority: str = "Low"           # Low | Medium | High
    notify_errors_every_runs: int = 0   # 0 = never include error list in emails
    label: str = ""                     # e.g. "Belgium": shown in notification titles
    workday_countries: list[str] = field(default_factory=list)  # Workday sites: read only these countries
    workday_every_hours: float = 0      # read Workday sites at most this often (0 = every run)
    experience_implied_counts: bool = True  # "relevant experience in ..." without a number counts as 3 years
    repeat_hours: int = 24              # repeat jobs already shown this many hours back (0 = off)
    esg_title_keywords: list[str] = field(default_factory=list)        # ESG titles: wanted only when...
    esg_description_keywords: list[str] = field(default_factory=list)  # ...the description names one of these
    academic_groups: list[str] = field(default_factory=list)   # companies.csv groups read as universities:
    academic_generic_keywords: list[str] = field(default_factory=list)  # ...these favourites need a description fit there
    academic_ignore_phrases: list[str] = field(default_factory=list)  # ...and sentences with these (faculty blurbs) don't count
    early_career_title_keywords: list[str] = field(default_factory=list)  # graduate programmes etc.: starred
    no_experience_phrases: list[str] = field(default_factory=list)  # "no prior experience required": starred


def load_settings(path: str | Path) -> Settings:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    s = Settings()
    for key, value in data.items():
        if hasattr(s, key):
            setattr(s, key, value)
    s.include_keywords = [k.lower() for k in s.include_keywords]
    s.exclude_keywords = [k.lower() for k in s.exclude_keywords]
    s.favourite_keywords = [k.lower() for k in s.favourite_keywords]
    s.description_keywords = [k.lower() for k in (s.description_keywords or [])]
    s.esg_title_keywords = [k.lower() for k in (s.esg_title_keywords or [])]
    s.esg_description_keywords = [k.lower() for k in (s.esg_description_keywords or [])]
    s.academic_groups = [str(k).strip().lower() for k in (s.academic_groups or [])]
    s.academic_generic_keywords = [k.lower() for k in (s.academic_generic_keywords or [])]
    s.academic_ignore_phrases = [k.lower() for k in (s.academic_ignore_phrases or [])]
    s.early_career_title_keywords = [k.lower() for k in (s.early_career_title_keywords or [])]
    s.no_experience_phrases = [k.lower() for k in (s.no_experience_phrases or [])]
    s.location_keywords = [k.lower() for k in s.location_keywords]
    s.foreign_location_keywords = [k.lower() for k in s.foreign_location_keywords]
    import os
    os.environ["JOBWATCH_LABEL"] = str(s.label or "")
    return s


def load_companies(path: str | Path) -> list[Company]:
    companies: list[Company] = []
    with open(path, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            url = (row.get("url") or "").strip()
            companies.append(
                Company(
                    name=row["name"].strip(),
                    url=url,
                    priority=(row.get("priority") or "").strip(),
                    group=(row.get("group") or "").strip(),
                    link_type=(row.get("link_type") or "").strip(),
                    enabled=_enabled(row.get("enabled") or "yes") and bool(url),
                    adapter=(row.get("adapter") or "auto").strip().lower() or "auto",
                    render=(row.get("render") or "auto").strip().lower() or "auto",
                    note=(row.get("note") or "").strip(),
                )
            )
    return companies


PRIORITY_RANK = {"low": 0, "medium": 1, "high": 2}


def passes_priority(company: Company, min_priority: str) -> bool:
    want = PRIORITY_RANK.get(min_priority.lower(), 0)
    have = PRIORITY_RANK.get(company.priority.lower(), 0)
    return have >= want
