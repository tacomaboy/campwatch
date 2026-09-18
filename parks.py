"""
Texas State Parks directory: park name <-> parkId.

The list is cached in parks.json next to this file. Refresh it with:

    python parks.py --refresh
"""

from __future__ import annotations

import gzip
import html as _html
import json
import re
import urllib.request
from pathlib import Path

from reserveamerica import BASE, CONTRACT, UA

CACHE = Path(__file__).with_name("parks.json")

# Matches the "Retrieving campground details" link that wraps each park name.
_PARK_RE = re.compile(
    r"parkId=(\d+)'[^>]*onclick='showProgressBar\(\"contentProgressBar\","
    r"\"Retrieving campground details[^>]*>([^<]+)<"
)


def fetch_parks() -> dict[str, str]:
    """Scrape the paginated park directory. Returns {parkId: name}."""
    parks: dict[str, str] = {}
    for start in range(0, 200, 25):
        url = (f"{BASE}/campgroundDirectoryList.do"
               f"?contractCode={CONTRACT}&startIdx={start}")
        req = urllib.request.Request(
            url, headers={"User-Agent": UA, "Accept-Encoding": "gzip"})
        with urllib.request.urlopen(req, timeout=45) as resp:
            raw = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
        page = raw.decode("utf-8", "replace")

        found = {pid: _html.unescape(name).strip()
                 for pid, name in _PARK_RE.findall(page)}
        if not found or found.keys() <= parks.keys():
            break  # directory wrapped around to an already-seen page
        parks.update(found)
    return parks


def load_parks(refresh: bool = False) -> dict[str, str]:
    """Return the cached park list, scraping it first if needed."""
    if not refresh and CACHE.exists():
        return json.loads(CACHE.read_text(encoding="utf-8"))
    parks = fetch_parks()
    CACHE.write_text(json.dumps(parks, indent=2, sort_keys=True), encoding="utf-8")
    return parks


def resolve(names_or_ids: list[str]) -> list[tuple[str, str]]:
    """Map config entries (park name, partial name, or numeric id) to (id, name)."""
    parks = load_parks()
    lower = {v.lower(): k for k, v in parks.items()}
    out: list[tuple[str, str]] = []
    for item in names_or_ids:
        item = str(item).strip()
        if item.isdigit():
            out.append((item, parks.get(item, item)))
            continue
        key = item.lower()
        if key in lower:
            out.append((lower[key], parks[lower[key]]))
            continue
        hits = [(k, v) for v, k in lower.items() if key in v]
        if len(hits) == 1:
            out.append((hits[0][0], parks[hits[0][0]]))
        elif not hits:
            raise SystemExit(f"No Texas park matches {item!r}. "
                             f"Run `python parks.py --list` to see them all.")
        else:
            names = ", ".join(sorted(parks[h[0]] for h in hits))
            raise SystemExit(f"{item!r} is ambiguous - matches: {names}")
    return out


if __name__ == "__main__":
    import sys
    if "--refresh" in sys.argv:
        p = load_parks(refresh=True)
        print(f"Refreshed {len(p)} parks -> {CACHE}")
    else:
        p = load_parks()
    for pid, name in sorted(p.items(), key=lambda kv: kv[1]):
        print(f"{pid}  {name}")
    print(f"\n{len(p)} parks")
