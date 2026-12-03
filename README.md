# CampWatch — Texas State Parks RV weekend finder

Watches `texasstateparks.reserveamerica.com` for **Friday → Sunday** campsites with
RV hookups across the parks you care about, and notifies you the moment one frees
up. Cancellations are common; the site just never tells you about them.

Pure Python 3.11+, **standard library only** — nothing to `pip install`.

---

## The dashboard

The part you'll actually use day to day:

```bash
python server.py
```

Opens `http://localhost:8765` with a **park × weekend grid** — every park you
picked down the side, every Friday→Sunday window across the top, and the number
of matching sites in each cell. Click any cell with a number to see the actual
sites and jump straight to the booking page.

- Results stream in live as the scan runs; cells fill from grey to a count.
- Each site shows a **photo**; click it for a full-size gallery (arrow keys to
  cycle, Escape to close).
- Booking links are **deep links** — they open the site page with your dates
  already selected and a "Book these Dates" button waiting.
- Filters (parks, months, site type, length, amps, hookups) are right on the page
  and remembered in your browser between visits.
- "Only show parks with openings" collapses the grid to what's actually bookable.
- The last scan is cached, so reopening the page is instant.
- Everything runs locally. Nothing leaves your machine except the searches.

Run it on a different port, or stop it from stealing focus:

```bash
python server.py --port 9000 --no-open
```

---

## Quick start (watcher / notifications)

```bash
python watch.py --show-config
```

That writes a starter `config.json`, then prints the parks and the exact weekends
it will check. Edit `config.json`, then:

```bash
python watch.py --once --dry-run
```

One full pass, printing everything it finds and notifying nobody. When you like
the results, drop `--dry-run`:

```bash
python watch.py --once
```

To keep it running:

```bash
python watch.py --loop
```

---

## Configuration

`config.json`, created on first run:

| Key | Meaning |
| --- | --- |
| `year`, `months` | What to scan. Default `2026`, `[11, 12]`. |
| `arrive_weekday` | `4` = Friday (0 = Monday). |
| `nights` | `2` → arrive Friday, leave Sunday. |
| `category` | `rv`, `tent`, `cabin`, `shelter`, `group`, `equestrian`, `any`. |
| `min_length` | Feet of rig you need to fit. Filtered server-side *and* re-checked locally. RV only. |
| `min_amps` | `15`, `20`, `30`, `50`, or `null`. RV only. |
| `need_water`, `need_sewer`, `pull_through` | Hookup / driveway filters. RV only. |
| `pets` | Pet-friendly sites. Applies to every site type. |

The RV-only filters are ignored for cabins, tents and every other site type. They
describe the rig you're bringing, and sending them anyway silently empties the
results: a cabin search with a 30 ft minimum length returns nothing, because
cabins have no driveway length.
| `parks` | Park names (partial names work) or numeric ids. |
| `workers` | Parks searched at once. `5` is the measured sweet spot; drop to `2` to be gentler. |
| `loop_minutes` | Gap between passes in `--loop` mode. |
| `request_min_delay`, `request_max_delay` | Randomised pause between HTTP requests. |

List every park and its id:

```bash
python parks.py
```

Re-scrape the directory if Texas adds a park:

```bash
python parks.py --refresh
```

---

## Notifications

Configured under `notify` in `config.json`. Every enabled channel is attempted and
failures are logged rather than raised.

- **console** — always useful, on by default.
- **toast** — native Windows notification, no extra packages.
- **ntfy** — set `ntfy_topic` to any string, install the *ntfy* app, subscribe to
  that topic. Easiest way to get alerts on your phone.
- **discord** — paste a channel webhook URL into `discord_webhook`.
- **email** — SMTP. For Gmail you must use an **App Password**, not your normal
  password.

Verify your setup without waiting for a cancellation:

```bash
python watch.py --test-notify
```

You are only notified about a *newly seen* site/weekend combination. Already
reported openings are remembered in `state.json`, so a site that stays open does
not nag you every pass. Start over with `--reset-state`.

---

## Running it automatically (Windows)

```powershell
powershell -ExecutionPolicy Bypass -File .\install_task.ps1 -IntervalMinutes 15
```

Registers a Scheduled Task that runs `watch.py --once` on that interval, using
`pythonw.exe` so no console window appears. Remove it with:

```powershell
powershell -ExecutionPolicy Bypass -File .\install_task.ps1 -Uninstall
```

---

## How it actually works

ReserveAmerica is a session-stateful Struts app, which is why naive scraping of it
usually fails. A working availability query is three steps:

1. `GET /campgroundDetails.do?contractCode=TX&parkId=<id>` — establishes the
   session and resolves the park's SEO URL.
2. `POST` that URL with the search form. The fields that matter:
   `campingDate` (MM/DD/YYYY), `lengthOfStay`, `lookingFor`, `submitSiteForm=true`,
   `search=site`.
3. `GET /campsiteSort.do?col=ByAvailability&dir=asc&...` — re-renders the stored
   search with available sites first. Skipped when the POST already returned
   fewer than 25 rows, since then we have already seen every site in the park.

Details worth knowing, all confirmed against the live site:

- **`lengthOfStay` and `startIdx` are ignored on plain GETs.** They only take
  effect through the POSTed form, which is why step 2 cannot be skipped. Passing
  `lengthOfStay` on a URL silently gives you a 1-night search.
- **Results are capped at 25 rows per page** and `startIdx` does not page them
  reliably. Step 3 is the workaround: sorting by availability guarantees anything
  bookable lands on the page actually parsed.
- **`lookingFor=2001` is RV Sites** (2003 tent, 9002 group, 3001 equestrian,
  10001 cabins, 10004 screened shelters).
- Equipment filters are namespaced per category — `camping_2001_3013` is RV
  length in feet, `camping_2001_218` is amp service
  (`3002`=15A, `3003`=20A, `3004`=30A, `3005`=50A), `..._3006` water,
  `..._3007` sewer, `..._3008` pull-through, `camping_common_3010` pets.
- **Texas allows booking 5 months ahead** (`stateDefaultMaxWindow=TX:5`). Dates
  past that window return nothing; the watcher detects and skips them rather than
  reporting a false "no availability".
- `getGISMapData.do?olAction=getCampgroundMap` returns clean JSON for a park, but
  it is a **static site catalog** — every site reads `available` regardless of
  date, so it is useless for availability. It is good for coordinates, site
  attributes and photo paths. It needs a session cookie or it returns `{}`.
- **Deep links with dates work.** `campsiteDetails.do` honours `arvdate` and
  `lengthOfStay` on a plain GET: it fills the visible arrival/length fields, sets
  its internal `dateChosen` / `dlarvdate` / `dldepdate` state (the `dl` prefix is
  ReserveAmerica's own "deep link"), and renders a **Book these Dates** button.
  So every link this tool produces — in the dashboard *and* in notifications —
  lands ready to reserve instead of on an empty form.
- **Site photos** are at `/webphotos/TX/pid<parkId>/sid<siteId>/<index>/<size>.jpg`.
  Only `139x90`, `180x120` and `540x360` exist; anything else 404s. Index 0 is
  always present but the total count varies per site (3 or 4), so the dashboard
  treats them as candidates and prunes the ones that 404 rather than burning a
  request per photo during a scan.

### Speed, and why it's set where it is

Searches run in parallel across parks. All of the following was measured against
the live site rather than guessed:

| | Result |
| --- | --- |
| Server response time | ~0.64 s median, with occasional 5–6 s outliers |
| 10 parks, sequential | 58.3 s |
| 10 parks, 5 workers | 9.1 s (**6.4×**) |
| 10 parks, 10 workers | 8.9 s — no better |
| Rate-limit responses seen | none (no 429 / 403 / 503 across several hundred requests) |

Two things worth knowing:

- **Different parks parallelise; the same park does not.** Six concurrent
  searches against one park gained only 2.1×, because they contend on their
  backend. So `scan_grid` orders work date-major, which keeps the requests in
  flight spread across parks. That ordering is where most of the speedup lives.
- **Five workers is the saturation point.** Ten was no faster, and pushing
  concurrency did start producing occasional TCP connection resets (absorbed by
  the retry logic). There is no reason to go higher.

The per-request delay is now 0.4–1.0 s rather than the 2.5–5 s it started at —
that original figure was a conservative guess, and it turned out to be ~85% of
the wall time. A full 10-park × 8-weekend pass (80 searches) now takes **184 s** instead of
~17 minutes, with zero errors and zero throttle responses.

A small delay is deliberately kept rather than removed. No rate limiter was
observed, but a short test cannot prove that no long-window limit exists, and the
delay costs very little now that work runs in parallel. If the site ever does
answer 429/403/503, the client raises `Throttled`, backs off for up to a minute,
and records it — dial `workers` down to 2 and raise the delays if you see that.

This tool only *finds* openings — it never books anything, and you still reserve
through the normal site.

---

## Files

| File | Role |
| --- | --- |
| `server.py` | Local dashboard web server |
| `dashboard.html` | The grid UI |
| `watch.py` | CLI, scheduling, state, notification dispatch |
| `reserveamerica.py` | Session handling, search POST, HTML parsing |
| `parks.py` | Park directory scrape + name/id resolution |
| `notify.py` | Console / toast / ntfy / Discord / email channels |
| `parks.json` | Cached park list (85 parks) |
| `state.json` | Already-reported openings |
| `dashboard_cache.json` | Last dashboard scan |
| `campwatch.log` | Append-only run log |

`server.py` (browse on demand) and `watch.py` (run in the background, notify me)
share the same scraper and config — use either or both.
