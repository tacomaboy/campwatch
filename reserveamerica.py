"""
Client for the Texas State Parks ReserveAmerica booking site.

The site is a classic session-stateful Struts app. A working availability
query is three steps:

  1. GET  the park page      -> establishes a session + resolves the SEO URL
  2. POST the search form    -> stores the search (date/nights/filters) in session
  3. GET  campsiteSort.do    -> re-renders the stored search, available sites first

Step 3 matters: the result list is capped at 25 rows per page and `startIdx`
is ignored on plain GETs, so sorting by availability is what guarantees that
any bookable site shows up on the page we actually parse.

Stdlib only - no pip installs required.
"""

from __future__ import annotations

import gzip
import html as _html
import random
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, asdict
from datetime import date
from http.cookiejar import CookieJar
from typing import Callable, Iterable, Sequence

BASE = "https://texasstateparks.reserveamerica.com"
CONTRACT = "TX"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")

# "lookingFor" select on the park search form.
CATEGORIES = {
    "any": "",
    "rv": "2001",
    "tent": "2003",
    "group": "9002",
    "equestrian": "3001",
    "cabin": "10001",
    "shelter": "10004",
}

# Electrical service select (camping_<cat>_218).
AMP_CODES = {15: "3002", 20: "3003", 30: "3004", 50: "3005"}

# Length, amps, water, sewer and pull-through describe the rig you are bringing,
# so they only mean something for RV searches. Sent with any other site type
# they silently exclude everything - a cabin search with a 30ft minimum length
# returns zero rows, because cabins have no driveway length.
VEHICLE_CATEGORIES = {"rv"}

# Per-category equipment attribute ids (camping_<cat>_<attr>).
ATTR_OCCUPANTS = "3012"
ATTR_LENGTH = "3013"
ATTR_AMPS = "218"
ATTR_WATER = "3006"
ATTR_SEWER = "3007"
ATTR_PULL_THROUGH = "3008"

# Site photos live at a predictable path:
#   /webphotos/TX/pid<parkId>/sid<siteId>/<index>/<size>.jpg
# Confirmed sizes are 139x90, 180x120 and 540x360 - anything else 404s.
# Index 0 always exists; how many more a site has varies (some have 4, some 3),
# so these are *candidate* URLs and the dashboard prunes the ones that 404
# rather than us spending a HEAD request per photo per site during a scan.
PHOTO_COUNT = 4
PHOTO_THUMB = "180x120"
PHOTO_LARGE = "540x360"


# Result lists render 25 rows per page. Fewer than this means we already have
# every site for the park, so the availability-sort request can be skipped.
PAGE_SIZE = 25

# Statuses that mean "you are going too fast" rather than "this request failed".
THROTTLE_STATUSES = {429, 503, 403}


class SearchError(RuntimeError):
    """Raised when a park search could not be completed."""


class Throttled(SearchError):
    """The site answered with a rate-limit / blocked status."""


class Results(list):
    """The available sites from one search, plus how many sites it matched.

    `total` tells "this park has no sites of this type" (0) apart from "it has
    them but every one is booked" (> 0 with nothing available). It counts the
    rows on the first result page, so it is capped at PAGE_SIZE - which is fine,
    since only zero versus non-zero matters.
    """
    total: int = 0


@dataclass
class Site:
    """One campsite row from a search result."""
    park_id: str
    park_name: str
    site: str
    site_id: str
    loop: str
    site_type: str
    max_people: str
    driveway: str
    length: int | None
    price: str
    amenities: list[str] = field(default_factory=list)
    status: str = ""
    arrive: str = ""      # ISO date of the stay this row was found for
    nights: int = 0

    @property
    def available(self) -> bool:
        return self.status.strip().lower() == "available"

    @property
    def url(self) -> str:
        """Deep link to the site page with the dates already filled in.

        campsiteDetails.do honours `arvdate` + `lengthOfStay` on a plain GET:
        it pre-fills the visible arrival/length fields, sets its internal
        dateChosen/dlarvdate/dldepdate state and renders a "Book these Dates"
        button, so the link lands ready to reserve rather than on a blank form.
        """
        url = (f"{BASE}/campsiteDetails.do?contractCode={CONTRACT}"
               f"&siteId={self.site_id}&parkId={self.park_id}")
        if self.arrive and self.nights:
            try:
                d = date.fromisoformat(self.arrive)
            except ValueError:
                return url
            url += f"&arvdate={d.strftime('%m/%d/%Y')}&lengthOfStay={self.nights}"
        return url

    @property
    def photos(self) -> list[dict[str, str]]:
        """Thumbnail + full-size URLs for this site's photos."""
        stem = f"{BASE}/webphotos/{CONTRACT}/pid{self.park_id}/sid{self.site_id}"
        return [{"thumb": f"{stem}/{i}/{PHOTO_THUMB}.jpg",
                 "large": f"{stem}/{i}/{PHOTO_LARGE}.jpg"}
                for i in range(PHOTO_COUNT)]

    @property
    def electric(self) -> str:
        """e.g. '50 amp', or '' when the site has no hookup."""
        for a in self.amenities:
            m = re.search(r"Electric Hookup available:\s*(.+)", a)
            if m:
                return m.group(1).strip()
        return ""

    @property
    def full_hookup(self) -> bool:
        return any("Full Hookup available" in a for a in self.amenities)

    def key(self) -> str:
        return f"{self.park_id}:{self.site_id}"

    def to_dict(self) -> dict:
        d = asdict(self)
        d["url"] = self.url
        d["electric"] = self.electric
        d["photos"] = self.photos
        return d


def _strip(s: str) -> str:
    return _html.unescape(re.sub(r"<[^>]+>", "", s)).strip()


def parse_sites(html_text: str, park_id: str, park_name: str) -> list[Site]:
    """Extract campsite rows from a rendered search-results page."""
    rows: list[Site] = []
    for block in re.split(r"<div class='br'>", html_text)[1:]:
        block = block[:8000]
        sid = re.search(r"sitescompareselectorbtn(\d+)", block)
        name = re.search(r"siteListLabel'><a[^>]*>([^<]+)</a>", block)
        if not (sid and name):
            continue

        tds = [_strip(t) for t in
               re.findall(r"<div class='td(?: maxPeopleCell)?'>(.*?)</div>", block, re.S)]
        status = re.search(r"sitescompareselectorbtn\d+'>([^<]*)", block)
        price = re.search(r"pricingInSearch'>From\s*<span[^>]*>\s*\$([\d.]+)", block)

        # Driveway cell looks like "41 Pull-Through" / "35 Back-In".
        driveway = next((t for t in tds if re.match(r"^\d+\s", t)), "")
        lm = re.match(r"^(\d+)", driveway)

        amen = [a for a in re.findall(r"alt='([^']+)'", block)
                if any(k in a for k in ("Hookup", "Pets", "Water", "Accessible"))]

        rows.append(Site(
            park_id=park_id,
            park_name=park_name,
            site=name.group(1).strip(),
            site_id=sid.group(1),
            loop=tds[1] if len(tds) > 1 else "",
            site_type=tds[2] if len(tds) > 2 else "",
            max_people=tds[3] if len(tds) > 3 else "",
            driveway=driveway,
            length=int(lm.group(1)) if lm else None,
            price=price.group(1) if price else "",
            amenities=amen,
            status=status.group(1).strip() if status else "",
        ))
    return rows


class Client:
    """Polite, session-aware client for one or many park searches."""

    def __init__(self, timeout: int = 45, min_delay: float = 0.4,
                 max_delay: float = 1.0, retries: int = 3, verbose: bool = False):
        self.timeout = timeout
        self.min_delay = min_delay
        self.max_delay = max_delay
        self.retries = retries
        self.verbose = verbose
        self._last_request = 0.0
        self._ctx = ssl.create_default_context()
        self.throttled = False  # set if the site ever answered 429/503/403

    # -- plumbing ---------------------------------------------------------

    def _log(self, msg: str) -> None:
        if self.verbose:
            print(f"    [ra] {msg}")

    def _throttle(self) -> None:
        """Keep a randomised gap between requests so we stay a good citizen."""
        wait = random.uniform(self.min_delay, self.max_delay)
        elapsed = time.time() - self._last_request
        if elapsed < wait:
            time.sleep(wait - elapsed)
        self._last_request = time.time()

    def _new_session(self):
        jar = CookieJar()
        return urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(jar),
            urllib.request.HTTPSHandler(context=self._ctx),
        )

    def _fetch(self, opener, url: str, data: bytes | None = None,
               referer: str | None = None) -> tuple[str, str]:
        """Return (body_text, final_url). Retries with backoff on transient errors."""
        headers = {
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip",
            "Connection": "close",
        }
        if referer:
            headers["Referer"] = referer
        if data is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"

        last: Exception | None = None
        for attempt in range(1, self.retries + 1):
            self._throttle()
            try:
                req = urllib.request.Request(url, data=data, headers=headers,
                                             method="POST" if data else "GET")
                with opener.open(req, timeout=self.timeout) as resp:
                    raw = resp.read()
                    if resp.headers.get("Content-Encoding") == "gzip":
                        raw = gzip.decompress(raw)
                    return raw.decode("utf-8", "replace"), resp.geturl()
            except urllib.error.HTTPError as exc:
                last = exc
                if exc.code in THROTTLE_STATUSES:
                    # Back off hard and remember it, so the caller can slow down.
                    self.throttled = True
                    wait = min(15 * attempt, 60) + random.uniform(0, 5)
                    self._log(f"HTTP {exc.code} - throttled, backing off {wait:.0f}s")
                    if attempt < self.retries:
                        time.sleep(wait)
                        continue
                    raise Throttled(f"rate limited (HTTP {exc.code})") from exc
                self._log(f"attempt {attempt}/{self.retries} failed: {exc}")
                if attempt < self.retries:
                    time.sleep(min(2 ** attempt, 20) + random.uniform(0, 2))
            except (urllib.error.URLError, OSError) as exc:
                last = exc
                self._log(f"attempt {attempt}/{self.retries} failed: {exc}")
                if attempt < self.retries:
                    time.sleep(min(2 ** attempt, 20) + random.uniform(0, 2))
        raise SearchError(f"request failed after {self.retries} attempts: {last}")

    # -- public API -------------------------------------------------------

    def search(self, park_id: str, arrive: date, nights: int = 2,
               park_name: str = "", category: str = "rv",
               min_length: int | None = None, min_amps: int | None = None,
               need_water: bool = False, need_sewer: bool = False,
               pull_through: bool = False, pets: bool = False) -> Results:
        """Return the available sites at one park for `arrive` + `nights`.

        The vehicle filters (length, amps, water, sewer, pull-through) are
        ignored unless `category` is in VEHICLE_CATEGORIES.
        """
        if category not in CATEGORIES:
            raise ValueError(f"unknown category {category!r}; "
                             f"expected one of {sorted(CATEGORIES)}")
        if category not in VEHICLE_CATEGORIES:
            min_length = min_amps = None
            need_water = need_sewer = pull_through = False

        opener = self._new_session()
        park_url = f"{BASE}/campgroundDetails.do?contractCode={CONTRACT}&parkId={park_id}"

        # 1. establish session, follow the 301 to the park's SEO URL
        _, final_url = self._fetch(opener, park_url)
        self._log(f"session at {final_url}")

        # 2. submit the search form
        cat = CATEGORIES[category]
        form: list[tuple[str, str]] = [
            ("contractCode", CONTRACT),
            ("parkId", str(park_id)),
            ("siteTypeFilter", "ALL"),
            ("submitSiteForm", "true"),
            ("search", "site"),
            ("campingDate", arrive.strftime("%m/%d/%Y")),
            ("lengthOfStay", str(nights)),
            ("campingDateFlex", ""),
            ("currentMaximumWindow", "5"),
            ("defaultMaximumWindow", "5"),
            ("lookingFor", cat),
        ]
        if cat:  # equipment filters are namespaced per category
            if min_length:
                form.append((f"camping_{cat}_{ATTR_LENGTH}", str(min_length)))
            if min_amps:
                code = AMP_CODES.get(min_amps)
                if not code:
                    raise ValueError(f"min_amps must be one of {sorted(AMP_CODES)}")
                form.append((f"camping_{cat}_{ATTR_AMPS}", code))
            if need_water:
                form.append((f"camping_{cat}_{ATTR_WATER}", "true"))
            if need_sewer:
                form.append((f"camping_{cat}_{ATTR_SEWER}", "true"))
            if pull_through:
                form.append((f"camping_{cat}_{ATTR_PULL_THROUGH}", "true"))
        if pets:
            form.append(("camping_common_3010", "true"))

        body = urllib.parse.urlencode(form).encode()
        html_text, _ = self._fetch(opener, final_url, data=body, referer=final_url)
        sites = parse_sites(html_text, str(park_id), park_name or str(park_id))

        # 3. Only when the park overflows one page can an available site be
        #    hiding past row 25 - then re-render sorted by availability. Small
        #    parks skip this request entirely, saving a third of the traffic.
        if len(sites) >= PAGE_SIZE:
            sort_url = (f"{BASE}/campsiteSort.do?col=ByAvailability&dir=asc"
                        f"&contractCode={CONTRACT}&parkId={park_id}")
            try:
                sorted_html, _ = self._fetch(opener, sort_url, referer=final_url)
                if "sitescompareselectorbtn" in sorted_html:
                    sites = parse_sites(sorted_html, str(park_id),
                                        park_name or str(park_id))
            except SearchError as exc:
                self._log(f"availability sort failed, using unsorted page: {exc}")
        else:
            self._log(f"{len(sites)} rows < {PAGE_SIZE}, skipping availability sort")
        for s in sites:  # stamp the stay so each row can deep-link to its dates
            s.arrive = arrive.isoformat()
            s.nights = nights
        available = [s for s in sites if s.available]

        # Belt-and-braces: the server filter is occasionally loose, so re-check
        # the constraints we can verify from the parsed row.
        if min_length:
            available = [s for s in available if s.length is None or s.length >= min_length]
        self._log(f"{len(sites)} rows parsed, {len(available)} available")
        result = Results(available)
        result.total = len(sites)
        return result


# ---------------------------------------------------------------- parallel scan

# Measured against the live site: searches against *different* parks parallelise
# well (10 parks went 58.3s -> 9.1s at 5 workers), while several concurrent
# searches against the *same* park contend on their backend and gain far less.
# Ten workers was no faster than five, so five is the saturation point.
DEFAULT_WORKERS = 5


def scan_grid(
    targets: Sequence[tuple[str, str]],
    dates: Sequence[date],
    search_kwargs: dict,
    *,
    workers: int = DEFAULT_WORKERS,
    min_delay: float = 0.4,
    max_delay: float = 1.0,
    verbose: bool = False,
    on_cell: Callable[[str, str, date, list[Site] | None, str | None], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> list[tuple[str, str, date, list[Site] | None, str | None]]:
    """Search every (park, date) pair in parallel.

    `on_cell(park_id, park_name, day, sites, error)` fires as each result lands,
    so callers can stream progress. Exactly one of `sites` / `error` is set.

    Each worker thread keeps its own Client (and therefore its own pacing and
    cookie jar), so threads never share session state.
    """
    local = threading.local()

    def client() -> Client:
        if not hasattr(local, "client"):
            local.client = Client(min_delay=min_delay, max_delay=max_delay,
                                  verbose=verbose)
        return local.client

    # Date-major ordering: consecutive jobs are different parks, so the requests
    # actually in flight at any moment spread across parks rather than pile onto
    # one. That ordering is what makes the speedup hold up.
    jobs = [(pid, name, day) for day in dates for pid, name in targets]

    def run(job):
        pid, name, day = job
        if should_stop and should_stop():
            return pid, name, day, None, "cancelled"
        try:
            found = client().search(park_id=pid, arrive=day, park_name=name,
                                    **search_kwargs)
            return pid, name, day, found, None
        except SearchError as exc:
            return pid, name, day, None, str(exc)
        except Exception as exc:  # never let one bad park kill the pass
            return pid, name, day, None, repr(exc)

    out: list[tuple[str, str, date, list[Site] | None, str | None]] = []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = [pool.submit(run, j) for j in jobs]
        for fut in as_completed(futures):
            result = fut.result()
            out.append(result)
            if on_cell:
                on_cell(*result)
    return out
