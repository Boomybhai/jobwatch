"""Decide which postings are relevant."""
from __future__ import annotations

import re
import unicodedata
from urllib.parse import unquote, urlsplit

from .config import Settings
from .models import Job

# "Houston, TX" / "Midland, MI, USA" style locations
US_STATE_RE = re.compile(r",\s*([A-Z]{2})\b")
# Dutch province codes some careers sites use ("Bergen op Zoom, NB") — never treat as US states.
NL_CODES = {"NL", "ZH", "NH", "NB", "GE", "GLD", "UT", "OV", "LI", "FR", "GR", "DR", "FL", "ZE"}
US_STATES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "GA", "HI", "ID", "IL", "IA", "KS", "KY",
    "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NJ", "NM", "NY", "NC", "ND",
    "OH", "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "VT", "VA", "WA", "WV", "WI", "WY",
}
# "St Louis Digital ... Engineer MO" - a US state code as the last word of a title
TITLE_STATE_RE = re.compile(r"(?:\s|,|-)\(?([A-Z]{2})\)?\s*$")
# locale codes in URLs ("en_US", "en-GB") say which language, not where the job is
LOCALE_RE = re.compile(r"(?<![A-Za-z])[a-z]{2}[-_][A-Z]{2}(?![A-Za-z])")

# Country names checked in the job DESCRIPTION when nothing else tells us where a job is.
# Only unambiguous names here (no "us", "ham", "ede": those would match ordinary words).
WANTED_COUNTRIES = [
    "netherlands", "nederland", "the netherlands", "pays-bas", "niederlande", "paesi bassi",
    "belgium", "belgië", "belgie", "belgique", "belgien",
]  # India was dropped from the wanted places on 2026-11-03 (config.yaml)
# Belgian places, only used to label a job "Belgium" or "Netherlands" in alerts
BELGIAN_PLACES = [
    "belgium", "belgië", "belgie", "belgique", "belgien", "antwerp", "antwerpen", "anvers",
    "brussels", "bruxelles", "brussel", "ghent", "gent", "liège", "liege", "luik", "zwijnaarde",
    "geel", "kallo", "zandvliet", "tessenderlo", "mechelen", "leuven", "hasselt", "genk", "lommel",
    "kortrijk", "brugge", "bruges", "oostende", "ostend", "aalst", "namur", "charleroi", "mons",
    "wavre", "louvain-la-neuve", "feluy", "seneffe", "beveren", "zelzate", "evergem", "lillo",
    "bornem", "willebroek", "puurs", "beerse", "zaventem", "diegem", "vilvoorde", "nivelles",
    "wetteren", "zedelgem", "oudenaarde", "ninove", "dendermonde", "sint-niklaas", "turnhout",
    "herentals", "wommelgem", "machelen", "wilrijk", "hoboken", "ieper", "roeselare", "waregem",
    # Brussels-region municipalities (VUB/ULB campuses): "/job/Jette-Doctoral-Candidate-.../"
    "jette", "etterbeek", "ixelles", "elsene", "anderlecht", "uccle", "ukkel", "schaerbeek",
    "schaarbeek", "woluwe", "laeken", "molenbeek",
]
# language switches on job sites ("Nederlands (Nederland)" on every SuccessFactors page) - not a place
LANGUAGE_SWITCH_RE = re.compile(r"nederlands\s*\((?:nederland|belgi[eë])\)", re.I)
FOREIGN_COUNTRIES = [
    "united states", "usa", "u.s.a.", "united kingdom", "germany", "deutschland", "duitsland", "france",
    "frankrijk", "spain", "españa", "italy", "italia", "switzerland", "schweiz", "austria", "sweden",
    "denmark", "norway", "finland", "poland", "czech republic", "czechia", "hungary", "romania",
    "ireland", "portugal", "greece", "canada", "mexico", "méxico", "brazil", "brasil", "brésil", "brasilien", "argentina", "chile", "colombia",
    "china", "japan", "singapore", "malaysia", "indonesia", "thailand", "vietnam", "philippines",
    "australia", "new zealand", "saudi arabia", "united arab emirates", "qatar", "south africa",
    "egypt", "israel", "turkey", "türkiye", "south korea", "taiwan", "lithuania", "latvia", "estonia",
    "slovakia", "slovenia", "croatia", "bulgaria", "serbia", "luxembourg", "india",
    "pakistan", "bangladesh", "sri lanka", "hong kong", "iraq", "nigeria", "morocco", "peru",
]
# Country codes in location fields ("CH - Visp", "Cardiff, gb", "Dammam, SAU", "GBR-Norfolk").
WANTED_CODES = {"nl", "nld", "be", "bel"}
FOREIGN_CODES = {
    "us", "usa", "gb", "gbr", "uk", "de", "deu", "fra", "es", "esp", "it", "ita", "ch", "che", "at", "aut",
    "se", "swe", "dk", "dnk", "no", "nor", "fi", "fin", "pl", "pol", "cz", "cze", "hu", "hun", "ro", "rou",
    "ie", "irl", "pt", "prt", "grc", "bg", "bgr", "hr", "hrv", "si", "svn", "sk", "svk", "lt", "ltu", "lv",
    "lva", "ee", "est", "lu", "lux", "ca", "can", "mx", "mex", "br", "bra", "ar", "arg", "cl", "chl", "co",
    "col", "pe", "per", "cn", "chn", "jp", "jpn", "kr", "kor", "tw", "twn", "sg", "sgp", "my", "mys", "id",
    "idn", "th", "tha", "vn", "vnm", "ph", "phl", "au", "aus", "nz", "nzl", "sa", "sau", "ae", "are", "qa",
    "qat", "za", "zaf", "eg", "egy", "il", "isr", "tr", "tur", "ru", "rus", "ua", "ukr", "pk", "pak", "bd",
    "bgd", "lk", "lka", "hk", "hkg", "iq", "irq", "ng", "nga", "ma", "mar", "in", "ind",
}
# Dutch province codes double as country codes (FR = Friesland/France) - never decide on those.
_AMBIGUOUS_CODES = {c.lower() for c in NL_CODES}

# Common Dutch words: a description full of these is a job in the Netherlands or Flanders.
DUTCH_WORDS = [
    "je", "jij", "jouw", "wij", "we", "ons", "onze", "het", "een", "van", "voor", "met", "bij",
    "naar", "zijn", "wordt", "heb", "werkervaring", "vacature", "solliciteer", "functie",
    "werkzaamheden", "opleiding", "salaris",
]
_DUTCH_RE = re.compile(r"(?<![a-zà-ÿ])(" + "|".join(DUTCH_WORDS) + r")(?![a-zà-ÿ])")


def _contains_any(text: str, words: list[str]) -> bool:
    for w in words:
        # whole-word-ish match so "intern" doesn't hit "international"
        if re.search(r"(?<![a-z])" + re.escape(w) + r"(?![a-z])", text):
            return True
    return False


def _fold(text: str) -> str:
    """Lower-case, and also add an accent-free copy ("Liège" -> "liege")."""
    low = text.lower()
    plain = "".join(c for c in unicodedata.normalize("NFKD", low) if not unicodedata.combining(c))
    return low if plain == low else f"{low} | {plain}"


def _url_words(url: str) -> str:
    """The path/query of a job link as words: /job/Veldhoven-Netherlands/X -> 'job veldhoven netherlands x'."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    text = LOCALE_RE.sub(" ", unquote(parts.path + " " + parts.query))
    return re.sub(r"[-_/+=&?.%]+", " ", text).lower()


def _domain_country(url: str) -> bool:
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        return False
    return host.endswith((".nl", ".be"))


def title_ok(job: Job, settings: Settings) -> bool:
    title = job.title.lower()
    if settings.exclude_keywords and _contains_any(title, settings.exclude_keywords):
        # a longer include phrase that contains the excluded word wins:
        # "product developer" is wanted although "developer" (software) is excluded
        hits = [w for w in settings.exclude_keywords if _contains_any(title, [w])]
        if not all(_contains_any(title, [i for i in settings.include_keywords if i != w and _contains_any(i, [w])])
                   for w in hits):
            return False
    if settings.include_keywords and not _contains_any(title, settings.include_keywords) and not is_esg(job, settings):
        return False
    return True


def is_esg(job: Job, settings: Settings) -> bool:
    """An ESG / sustainability-reporting title: kept only if its description asks for a chemical or
    process engineer (esg_description_keywords), whatever the rest of the title says."""
    return bool(settings.esg_title_keywords) and _contains_any(job.title.lower(), settings.esg_title_keywords)


def _place_verdict(text: str, settings: Settings, min_len: int = 1) -> str:
    if not text:
        return "unknown"
    t = _fold(text)
    wanted = [w for w in settings.location_keywords if len(w) >= min_len]
    foreign = [w for w in settings.foreign_location_keywords if len(w) >= min_len]
    if wanted and _contains_any(t, wanted):
        return "keep"
    if foreign and _contains_any(t, foreign):
        return "drop"
    return "unknown"


def _code_verdict(location: str) -> str:
    """'keep' / 'drop' from country codes written as their own part of the location."""
    parts = {p.strip().lower() for p in re.split(r"[,;()/|]|\s[-–]\s|-(?=[A-Za-z])|^([A-Za-z]{2,3})\s", location) if p}
    codes = {p for p in parts if re.fullmatch(r"[a-z]{2,3}", p)} - _AMBIGUOUS_CODES
    if codes & WANTED_CODES:
        return "keep"
    if codes & FOREIGN_CODES:
        return "drop"
    return "unknown"


_LOC_SPLIT_RE = re.compile(r"\s*(?:;|\||\n|\s/\s)\s*")
_COUNTRY_WORD_RE = re.compile(r"netherlands|belgi", re.I)


def _without_us_places(location: str) -> tuple[str, bool]:
    """Drop the 'City, ST' parts of a location that are US places (US state code after a comma).

    US towns share names with Dutch places ("Nederland, TX", "Holland, MI", "Amsterdam, NY"),
    so the place word alone must not keep them. Returns (what's left, whether anything was dropped).
    """
    kept, dropped = [], False
    for part in _LOC_SPLIT_RE.split(location or ""):
        codes = set(US_STATE_RE.findall(part))
        if codes and codes <= (US_STATES - NL_CODES) and not _COUNTRY_WORD_RE.search(part):
            dropped = True
        elif part.strip():
            kept.append(part)
    return "; ".join(kept), dropped


def location_verdict(job: Job, settings: Settings, use_page: bool = False) -> str:
    """'keep' (in a wanted country), 'drop' (elsewhere) or 'unknown'.

    Looks at, in order: the location the site gives, the title, the link, and -
    with use_page=True, after the job page was read - the description text.
    A wanted place anywhere wins over a foreign one ("Rotterdam; Houston" is kept).
    """
    if not (settings.location_keywords or settings.foreign_location_keywords):
        return "keep"  # location filter switched off
    # 1. the location field
    rest, us_place = _without_us_places(job.location)
    if us_place and not rest:
        return "drop"  # only US places ("Nederland, TX - ASU")
    v = _place_verdict(rest if us_place else job.location, settings)
    if v != "unknown":
        return v
    if job.location:
        v = _code_verdict(job.location)
        if v != "unknown":
            return v
        codes = set(US_STATE_RE.findall(job.location))
        if codes and not codes & NL_CODES:
            return "drop"
    # 2. the title ("... Engineer in San Diego, California"), 3. the link (Workday: /job/Veldhoven-Netherlands/)
    title_v = _place_verdict(job.title, settings)
    url_v = _place_verdict(_url_words(job.url), settings, min_len=3)  # "/nl/" in a link is a language
    if "keep" in (title_v, url_v):
        return "keep"
    if "drop" in (title_v, url_v):
        return "drop"
    m = TITLE_STATE_RE.search(job.title)
    if m and m.group(1) in US_STATES:
        return "drop"
    if not use_page:
        return "unknown"
    # 4. the job description
    text = _fold(job.description or "")
    if text:
        wanted, foreign = _contains_any(text, WANTED_COUNTRIES), _contains_any(text, FOREIGN_COUNTRIES)
        if job.location:
            # the site named a place we don't know ("Seremban"): a company blurb like
            # "headquartered in the Netherlands" must not outweigh the job's own country
            if foreign:
                return "drop"
            if wanted:
                return "keep"
        elif wanted:
            return "keep"
        elif foreign:
            return "drop"
        if len(set(_DUTCH_RE.findall(text[:6000]))) >= 8:
            return "keep"  # written in Dutch -> Netherlands / Flanders
    # 5. a .nl / .be / .in careers site
    if _domain_country(job.url):
        return "keep"
    return "unknown"


def resolve_location(job: Job, settings: Settings) -> bool:
    """Final yes/no after the job page was read. Fills job.location when we worked it out."""
    v = location_verdict(job, settings, use_page=True)
    if v == "unknown":
        return bool(settings.keep_unmatched_locations)
    if v == "keep" and not job.location:
        job.location = _country_label(job)
    return v == "keep"


def _country_label(job: Job) -> str:
    """Short location to show in alerts for a job placed via its page: 'Netherlands' or 'Belgium'."""
    # the title and link name the job's own place ("/job/Wetteren-Research-Chemist/"); check them
    # first, so a description that mentions the Netherlands or "Benelux" doesn't relabel it
    own = _fold(" ".join([job.title, _url_words(job.url)]))
    if _contains_any(own, BELGIAN_PLACES):
        return "Belgium"
    if _contains_any(own, ["netherlands", "nederland", "holland"]):
        return "Netherlands"
    text = _fold(LANGUAGE_SWITCH_RE.sub(" ", " ".join([job.title, _url_words(job.url), job.description[:6000]])))
    host = urlsplit(job.url).hostname or ""
    site = {"nl": "Netherlands", "be": "Belgium"}.get(host.rsplit(".", 1)[-1], "")
    named = [label for label, words in (("Netherlands", ["netherlands", "nederland", "holland"]),
                                        ("Belgium", ["belgium", "belgië", "belgie", "belgique"]))
             if _contains_any(text, words)]
    if len(named) == 2 and site:
        return site  # both countries named (a partner lab abroad): the .nl / .be site decides
    if named:
        return named[0]
    return site or "Netherlands"


def is_relevant(job: Job, settings: Settings) -> bool:
    """Title passes and the location isn't known to be elsewhere.

    An unknown location still passes here; run() then reads the job page and
    calls resolve_location() to decide.
    """
    if not title_ok(job, settings):
        return False
    return location_verdict(job, settings) != "drop"


# ------------------------------------------------------------- Dutch language
_DUTCH = re.compile(r"(?<![a-z])(dutch|nederlands|nederlandse|neerlandais|niederlandisch)(?![a-z])")
# softer wording near the mention -> basic / intermediate / learning is fine
_LENIENT = re.compile(
    r"(?<![a-z])(a plus|plus|advantage|asset|bonus|nice to have|nice-to-have|preferred|preferably|desirable|"
    r"beneficial|not required|not necessary|not mandatory|not a must|no requirement|optional|basic|elementary|"
    r"beginner|intermediate|conversational|a1|a2|b1|b2|willing to learn|willingness to learn|eager to learn|"
    r"open to learning|learn dutch|learning dutch|pre|pluspunt|voordeel|geen vereiste|niet vereist|"
    r"niet noodzakelijk|geen must|geen eis|basiskennis|basisniveau|enige kennis|bereid|wil leren|te leren)(?![a-z])")
_BEHEERSING = re.compile(
    r"(?<![a-z])beheersing (?:van|in|der) (?:de |het )?(?:[a-z]+e? (?:en|of|en/of|&) (?:de |het )?)?nederlands[a-z]*"
    r"|(?<![a-z])nederlands[a-z]* (?:en [a-z]+ )?taal (?:goed |uitstekend |prima )?(?:te )?beheers")
_TRAILING_ONLY = re.compile(
    r"(?<![a-z])(is (?:a |an |een )?|een |a |an )?(a plus|plus|advantage|asset|bonus|nice to have|nice-to-have|desirable|"
    r"beneficial|pre|pluspunt|voordeel)(?![a-z])")
# clear "you must be fluent" wording near the mention
_STRICT = re.compile(
    r"(?<![a-z])(fluent|fluently|fluency|native|mother tongue|excellent|perfect|proficient|proficiency|"
    r"full professional|strong command|excellent command|c1|c2|must|required|requirement|mandatory|essential|"
    r"necessary|vloeiend|uitstekend|uitstekende|perfecte|moedertaal|moedertaalniveau|vereist|verplicht|"
    r"noodzakelijk|een must|in woord en geschrift|in woord als geschrift|woord en geschrift|speak|spreek|spreekt|beheerst)(?![a-z])")
# "good written Dutch" / "goede mondelinge en schriftelijke vaardigheden in het Nederlands en Engels" is a
# requirement too - but only when the sentence is about language ("a strong Dutch brand" is not)
_GOOD = re.compile(
    r"(?<![a-z])(good|very good|strong|goede|sterke|written|spoken|verbal|oral|writing|command|communication|"
    r"mondelinge|mondeling|schriftelijke|schriftelijk|beheersing|taalvaardigheid|communicatieve|communicatief)(?![a-z])")
_LANGUAGE = re.compile(
    r"(?<![a-z])(english|engels|engelse|language|languages|taal|talen|skills|vaardigheden|vaardigheid|vaardig|"
    r"command|beheersing|taalvaardigheid|written|spoken|writing|schriftelijk|schriftelijke|mondeling|mondelinge)(?![a-z])")


def dutch_requirement(text: str) -> str:
    """'lenient'  - the job accepts basic/intermediate Dutch or only prefers it
    'required' - the job clearly demands fluent / native Dutch
    ''         - no clear statement about Dutch"""
    if not text:
        return ""
    t = _fold(text.lower())
    # "goede beheersing van de Nederlandse (en Engelse) taal" always means required, whatever the rest
    # of the posting says - unless that very sentence calls it a plus
    for m in _BEHEERSING.finditer(t):
        rest = re.split(r"[.;!?]", t[m.end(): m.end() + 60])[0]
        if not _LENIENT.search(rest.replace("é", "e")):
            return "required"
    lenient = strict = False
    for m in _DUTCH.finditer(t):
        before = t[max(0, m.start() - 45): m.start()]
        before = re.split(r"[.;!?]", before)[-1]          # stay inside the sentence
        after_short = re.split(r"[.;!?]", t[m.end(): m.end() + 35])[0]
        after_long = re.split(r"[.;!?]", t[m.end(): m.end() + 60])[0]   # "... en Engelse taal in woord en geschrift"
        # "... is a plus / een pré" belongs to what comes BEFORE it: in a bullet list without full stops
        # ("Lean Six Sigma is een pré  Goede beheersing van de Nederlandse taal") it is about the previous bullet
        if _LENIENT.search(_TRAILING_ONLY.sub(" ", before) + " " + after_short):
            lenient = True
        elif _STRICT.search(before + " " + after_long):
            strict = True
        elif _GOOD.search(before + " " + after_long) and _LANGUAGE.search(before + " " + after_long):
            strict = True
    return "lenient" if lenient else ("required" if strict else "")


def description_fit(text: str, settings: Settings, keywords: list[str] | None = None) -> str:
    """The first description keyword found in a job text ('' if none) - i.e. the
    reason a posting with a generic title ("Engineer", "Junior ...") is still for us."""
    keywords = settings.description_keywords if keywords is None else keywords
    if not text or not keywords:
        return ""
    t = _fold(text.lower())
    for w in keywords:
        if _contains_any(t, _variants([w])):
            return w
    return ""


def drop_boilerplate(text: str, phrases: list[str]) -> str:
    """The text without the sentences that contain one of the phrases - e.g. a faculty's
    standard "about us" paragraph, which names every field the faculty works in."""
    if not text or not phrases:
        return text
    phrases = _variants(phrases)
    sentences = re.split(r"(?<=[.!?])\s+", text)
    return " ".join(x for x in sentences if not _contains_any(_fold(x.lower()), phrases))


def is_favourite(job: Job, settings: Settings, academic: bool = False) -> bool:
    """At a university (academic=True) a generic research title - "PhD candidate", "Postdoc",
    "Researcher" - is not enough on its own: every faculty posts those. It then needs a field
    favourite in the title ("chemical", "catalysis") or a description fit, like a generic title."""
    words = settings.favourite_keywords
    if academic and settings.academic_generic_keywords:
        words = [w for w in words if w not in settings.academic_generic_keywords]
    return bool(words) and _contains_any(job.title.lower(), words)


def _variants(words: list[str]) -> list[str]:
    """Each keyword as written and without accents ("expérience" -> also "experience"),
    to match against _fold() text, which holds both forms."""
    out = []
    for w in words:
        for v in _fold(w).split(" | "):
            if v not in out:
                out.append(v)
    return out


def early_career(job: Job, settings: Settings) -> str:
    """Why a job that already passed every filter is starred as a starter job ('' if not):
    an early-career / graduate-programme title, or a description that says outright
    that no prior experience is needed. It never lets a job through on its own."""
    if settings.early_career_title_keywords and _contains_any(
            _fold(job.title), _variants(settings.early_career_title_keywords)):
        return "early career"
    if job.description and settings.no_experience_phrases and _contains_any(
            _fold(re.sub(r"\s+", " ", job.description)), _variants(settings.no_experience_phrases)):
        return "no experience needed"
    return ""


def is_academic(group: str, settings: Settings) -> bool:
    return bool(group) and group.strip().lower() in settings.academic_groups


def experience_ok(job: Job, settings: Settings) -> bool:
    if job.years is None:
        return settings.keep_if_experience_unknown
    return job.years <= settings.max_years_experience
