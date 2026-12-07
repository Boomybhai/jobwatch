"""HTTP fetching: polite delays, robots.txt, optional JavaScript rendering."""
from __future__ import annotations

import logging
import re
import time
from urllib.parse import unquote, urlsplit

import requests

from .config import Settings

log = logging.getLogger(__name__)


class RobotsDisallowed(Exception):
    pass


class RobotsRules:
    """robots.txt read the standard way (RFC 9309, as Google does): `*` and `$` wildcards,
    the longest matching rule wins, Allow wins a tie, `?` is an ordinary character.

    Python's urllib.robotparser (3.12, as on the GitHub runners) has no wildcards and takes
    the first rule that matches, and it turns "Disallow: /jobs/?" into "Disallow: /jobs/".
    So it refused pages a site allows (koch.avature.net: "Allow: /*/careers" before
    "Disallow: /"; chane.eu: "Disallow: /nl/vacatures/?"), and it let through URLs a
    site disallows with a wildcard ("Disallow: /*?").
    """

    def __init__(self, text: str, user_agent: str):
        groups: list[tuple[list[str], list[tuple[bool, str]]]] = []
        agents: list[str] = []
        rules: list[tuple[bool, str]] | None = None
        for raw in text.splitlines():
            line = raw.split("#", 1)[0].strip()
            if ":" not in line:
                continue
            key, value = (p.strip() for p in line.split(":", 1))
            key = key.lower()
            if key == "user-agent":
                if rules is not None:  # a new group starts
                    agents, rules = [], None
                agents.append(value.lower())
            elif key in ("allow", "disallow") and agents:
                if rules is None:
                    rules = []
                    groups.append((agents, rules))
                if value:  # an empty Disallow allows everything
                    rules.append((key == "allow", value))
        token = user_agent.split("/", 1)[0].strip().lower()
        own = [r for a, r in groups if token in a]
        chosen = own or [r for a, r in groups if "*" in a]
        self.rules = [(allow, _robots_regex(p), len(p)) for r in chosen for allow, p in r]

    def can_fetch(self, url: str) -> bool:
        parts = urlsplit(url)
        path = unquote(parts.path or "/") + (f"?{unquote(parts.query)}" if parts.query else "")
        if path == "/robots.txt":
            return True
        best_len, allowed = -1, True
        for allow, rx, length in self.rules:
            if rx.match(path) and (length > best_len or (length == best_len and allow)):
                best_len, allowed = length, allow
        return allowed


def _robots_regex(pattern: str) -> re.Pattern:
    end = pattern.endswith("$")
    body = unquote(pattern[:-1] if end else pattern)
    return re.compile(".*".join(re.escape(part) for part in body.split("*")) + ("$" if end else ""))


# Some sites (Akamai/Cloudflare bot rules) refuse non-browser identities with 403/406.
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
RETRY_STATUSES = (403, 406)
# Workday & co. sometimes answer a burst of requests with a 5xx or an HTML error page
# (JSONDecodeError); one calm retry a few seconds later usually gets the real answer.
TRANSIENT_RETRY_SECONDS = 5.0
# A burst of Workday tenants from one runner gets "429 Too Many Requests" (60 sites in one
# run). Wait as long as the server asks (Retry-After), within limits, and try once more.
THROTTLE_RETRY_SECONDS = 20.0
THROTTLE_MAX_SECONDS = 60.0
# Since mid-Nov 2026 Workday answers most requests from GitHub's runners with a 429 page for
# the whole run, so the wait rarely helps. After this many 429s that persist through the wait
# on one site family (e.g. *.myworkdayjobs.com), stop waiting and retrying there for the rest
# of the run: one plain attempt per company - fewer requests to a busy server, ~20 min saved.
THROTTLE_GIVE_UP_AFTER = 3


class Fetcher:
    def __init__(self, settings: Settings, allow_render: bool = True):
        self.settings = settings
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": settings.user_agent,
                "Accept-Language": "en-GB,en;q=0.9,nl;q=0.8",
            }
        )
        self._robots: dict[str, RobotsRules | None] = {}
        self._last_request = 0.0
        self.allow_render = allow_render
        self._pw = None
        self._browser = None
        self._throttled: dict[str, int] = {}  # site family -> 429s that outlasted the wait

    # ---------------------------------------------------------------- helpers
    def _wait(self) -> None:
        gap = time.monotonic() - self._last_request
        if gap < self.settings.request_delay_seconds:
            time.sleep(self.settings.request_delay_seconds - gap)
        self._last_request = time.monotonic()

    def _check_robots(self, url: str) -> None:
        if not self.settings.respect_robots_txt:
            return
        parts = urlsplit(url)
        base = f"{parts.scheme}://{parts.netloc}"
        if base not in self._robots:
            try:
                resp = self.session.get(base + "/robots.txt", timeout=10)
                if resp.status_code == 200:
                    self._robots[base] = RobotsRules(resp.text, self.settings.user_agent)
                else:
                    self._robots[base] = None  # no robots.txt -> allowed
            except requests.RequestException:
                self._robots[base] = None
        rp = self._robots[base]
        if rp is not None and not rp.can_fetch(url):
            raise RobotsDisallowed(f"robots.txt disallows {url}")

    # ------------------------------------------------------------------- API
    def get(self, url: str, **kw) -> requests.Response:
        self._check_robots(url)
        self._wait()
        resp = self.session.get(url, timeout=self.settings.timeout_seconds, **kw)
        if resp.status_code in RETRY_STATUSES:
            headers = {**kw.pop("headers", {}), "User-Agent": BROWSER_UA}
            self._wait()
            resp = self.session.get(url, timeout=self.settings.timeout_seconds, headers=headers, **kw)
        if resp.status_code >= 500:  # brief server hiccup -> one more try
            time.sleep(TRANSIENT_RETRY_SECONDS)
            self._wait()
            resp = self.session.get(url, timeout=self.settings.timeout_seconds, **kw)
        resp.raise_for_status()
        _fix_encoding(resp)
        return resp

    def post_json(self, url: str, payload: dict) -> dict:
        # JSON APIs (Workday etc.) are what the careers page itself calls.
        self._wait()
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        resp = self.session.post(url, json=payload, timeout=self.settings.timeout_seconds, headers=headers)
        if resp.status_code in RETRY_STATUSES:
            self._wait()
            resp = self.session.post(url, json=payload, timeout=self.settings.timeout_seconds,
                                     headers={**headers, "User-Agent": BROWSER_UA})
        if resp.status_code == 429 and self._may_retry_429(url):
            _throttle_pause(resp, url)
            self._wait()
            resp = self.session.post(url, json=payload, timeout=self.settings.timeout_seconds,
                                     headers=headers)
            self._note_429(url, resp)
        if _transient(resp):
            time.sleep(TRANSIENT_RETRY_SECONDS)
            self._wait()
            resp = self.session.post(url, json=payload, timeout=self.settings.timeout_seconds,
                                     headers=headers)
        _raise_with_body(resp)
        return resp.json()

    def get_json(self, url: str, **kw) -> dict:
        # extra headers (HiBob boards want a companyidentifier header) go on every attempt
        extra = kw.pop("headers", None) or {}
        self._wait()
        resp = self.session.get(
            url, timeout=self.settings.timeout_seconds, headers={"Accept": "application/json", **extra}, **kw
        )
        if resp.status_code in RETRY_STATUSES:
            self._wait()
            resp = self.session.get(url, timeout=self.settings.timeout_seconds,
                                    headers={"Accept": "application/json", "User-Agent": BROWSER_UA, **extra}, **kw)
        if resp.status_code == 429 and self._may_retry_429(url):
            _throttle_pause(resp, url)
            self._wait()
            resp = self.session.get(url, timeout=self.settings.timeout_seconds,
                                    headers={"Accept": "application/json", **extra}, **kw)
            self._note_429(url, resp)
        if _transient(resp):
            time.sleep(TRANSIENT_RETRY_SECONDS)
            self._wait()
            resp = self.session.get(url, timeout=self.settings.timeout_seconds,
                                    headers={"Accept": "application/json", **extra}, **kw)
        _raise_with_body(resp)
        return resp.json()

    def _may_retry_429(self, url: str) -> bool:
        return not self.throttled(url)

    def throttled(self, url: str) -> bool:
        """True once this site family (e.g. *.myworkdayjobs.com) kept answering 429 this run."""
        return self._throttled.get(_site_family(url), 0) >= THROTTLE_GIVE_UP_AFTER

    def _note_429(self, url: str, resp: requests.Response) -> None:
        if resp.status_code != 429:
            return
        fam = _site_family(url)
        self._throttled[fam] = self._throttled.get(fam, 0) + 1
        if self._throttled[fam] == THROTTLE_GIVE_UP_AFTER:
            log.info("%s keeps answering 429 even after waiting - no more waits/retries there this run", fam)

    def render(self, url: str) -> str:
        """Return the HTML after JavaScript has run (needs Playwright)."""
        if not self.allow_render:
            raise RuntimeError("rendering disabled")
        self._check_robots(url)
        if self._browser is None:
            from playwright.sync_api import sync_playwright  # optional dependency

            self._pw = sync_playwright().start()
            self._browser = self._launch_browser()
        self._wait()
        page = self._browser.new_page(user_agent=self.settings.user_agent)
        try:
            # "networkidle" never happens on sites with chat widgets/trackers -> timeouts.
            page.goto(url, timeout=self.settings.timeout_seconds * 1000 * 2, wait_until="domcontentloaded")
            try:
                page.wait_for_load_state("networkidle", timeout=8000)
            except Exception:
                pass  # good enough - the job list is usually there by now
            page.wait_for_timeout(1500)
            self.last_render_url = page.url  # after redirects, for resolving relative links
            return page.content()
        finally:
            page.close()

    def _launch_browser(self):
        """Use Playwright's own Chromium if installed, else Edge/Chrome already on the PC."""
        errors = []
        for channel in (None, "msedge", "chrome"):
            try:
                if channel:
                    return self._pw.chromium.launch(channel=channel)
                return self._pw.chromium.launch()
            except Exception as exc:  # browser not installed -> try the next one
                errors.append(f"{channel or 'chromium'}: {str(exc).splitlines()[0]}")
        self.allow_render = False
        raise RuntimeError("no browser for JavaScript pages (" + "; ".join(errors) + ")")

    def close(self) -> None:
        if self._browser is not None:
            self._browser.close()
            self._browser = None
        if self._pw is not None:
            self._pw.stop()
            self._pw = None


def _raise_with_body(resp: requests.Response) -> None:
    """raise_for_status, but a 4xx from a JSON API also says what the server objected to
    (NXP's Workday answers 422 and the bare status line doesn't tell why)."""
    try:
        resp.raise_for_status()
    except requests.HTTPError as exc:
        body = " ".join((resp.text or "").split())[:200] if 400 <= resp.status_code < 500 else ""
        if not body:
            raise
        raise requests.HTTPError(f"{exc} - server said: {body}", response=resp) from exc


def _site_family(url: str) -> str:
    """'airliquidehr.wd3.myworkdayjobs.com' -> 'myworkdayjobs.com' (one throttle for all tenants)."""
    host = urlsplit(url).netloc.split(":")[0].lower()
    return ".".join(host.split(".")[-2:])


def _throttle_pause(resp: requests.Response, url: str) -> None:
    """Sleep after a 429: the server's Retry-After (seconds) if it gives one, else a default."""
    wait = THROTTLE_RETRY_SECONDS
    try:
        wait = float(resp.headers.get("Retry-After", wait))
    except (TypeError, ValueError):
        pass  # an HTTP date or junk -> the default
    wait = max(0.0, min(wait, THROTTLE_MAX_SECONDS))
    log.info("429 from %s - waiting %.0fs before one retry", urlsplit(url).netloc, wait)
    time.sleep(wait)


def _transient(resp: requests.Response) -> bool:
    """A server error, or a 200 whose body is not JSON (an HTML error/maintenance page)."""
    if resp.status_code >= 500:
        return True
    if resp.status_code != 200:
        return False
    try:
        resp.json()
    except ValueError:
        return True
    return False


def _fix_encoding(resp: requests.Response) -> None:
    """Decode pages that don't name their charset as UTF-8 when they are UTF-8.

    Without a charset in Content-Type, requests falls back to ISO-8859-1 for text/*.
    That turns a UTF-8 byte-order mark into 'ï»¿' (so XML sitemaps parse as empty -
    Radancy/TalentBrew job sitemaps all start with one) and mangles é, ë, ü in titles.
    """
    ctype = resp.headers.get("Content-Type", "").lower()
    if "charset=" in ctype:
        return
    body = resp.content[:200000]
    if body.startswith(b"\xef\xbb\xbf"):
        resp.encoding = "utf-8-sig"
        return
    try:
        body.decode("utf-8")
    except UnicodeDecodeError as exc:
        cut_off = len(body) == 200000 and exc.start >= len(body) - 4  # a character split at the 200 kB cut
        if not cut_off:
            return  # really not UTF-8 (e.g. Latin-1): leave it as it is
    resp.encoding = "utf-8"
