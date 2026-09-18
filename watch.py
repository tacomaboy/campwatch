"""
Texas State Parks weekend campsite watcher.

Scans every Friday->Sunday window in the configured months across the parks you
care about, keeps only sites that match your RV requirements, and notifies you
when something new opens up.

    python watch.py --once            # one pass, notify on new finds
    python watch.py --loop            # keep running, re-check on an interval
    python watch.py --once --dry-run  # scan and print, never notify
    python watch.py --test-notify     # prove the notification channels work
    python watch.py --show-config     # print the resolved settings and exit
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
import traceback
from datetime import date, datetime, timedelta
from pathlib import Path

import notify
import parks as parks_mod
from reserveamerica import DEFAULT_WORKERS, Site, scan_grid

HERE = Path(__file__).parent
CONFIG_PATH = HERE / "config.json"
STATE_PATH = HERE / "state.json"
LOG_PATH = HERE / "campwatch.log"

# Texas lets you book 5 months ahead; anything past that returns nothing.
BOOKING_WINDOW_MONTHS = 5

DEFAULT_CONFIG = {
    "year": 2026,
    "months": [11, 12],
    "arrive_weekday": 4,          # 0=Mon .. 4=Fri
    "nights": 2,                  # Fri + Sat, leave Sunday
    "category": "rv",
    "min_length": 30,             # feet of RV you need to fit
    "min_amps": 30,               # 15 / 20 / 30 / 50, or null
    "need_water": False,
    "need_sewer": False,
    "pull_through": False,
    "pets": False,
    "parks": [
        "Tyler State Park",
        "Bastrop State Park",
        "Pedernales Falls State Park",
        "Inks Lake State Park",
        "Garner State Park",
        "Palo Duro Canyon State Park",
        "Mustang Island State Park",
        "Brazos Bend State Park",
        "Cedar Hill State Park",
        "Lake Livingston State Park",
    ],
    # Searches run in parallel across parks. Measured on the live site, five
    # workers is the saturation point - ten was no faster - and a full
    # 10-park x 8-weekend pass (80 searches) completes in about 3 minutes.
    "workers": 5,
    "loop_minutes": 15,
    "jitter_minutes": 3,
    "request_min_delay": 0.4,
    "request_max_delay": 1.0,
    "notify": {
        "console": True,
        "toast": True,
        "ntfy_topic": "",
        "discord_webhook": "",
        "email": {
            "smtp_host": "smtp.gmail.com",
            "smtp_port": 587,
            "username": "",
            "password": "",
            "from": "",
            "to": "",
            "use_tls": True,
        },
    },
}


# ---------------------------------------------------------------- config/state

def load_config(path: Path) -> dict:
    """Load config.json, creating it from defaults on first run."""
    if not path.exists():
        path.write_text(json.dumps(DEFAULT_CONFIG, indent=2), encoding="utf-8")
        print(f"Created a starter config at {path}\n"
              f"Edit it to pick your parks and notification channels.\n")
        return json.loads(json.dumps(DEFAULT_CONFIG))

    cfg = json.loads(path.read_text(encoding="utf-8"))
    merged = json.loads(json.dumps(DEFAULT_CONFIG))
    merged.update(cfg)
    # merge the nested notify block so new keys pick up defaults
    n = json.loads(json.dumps(DEFAULT_CONFIG["notify"]))
    n.update(cfg.get("notify", {}))
    e = json.loads(json.dumps(DEFAULT_CONFIG["notify"]["email"]))
    e.update(cfg.get("notify", {}).get("email", {}))
    n["email"] = e
    merged["notify"] = n
    return merged


def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pass
    return {"seen": {}}


def save_state(state: dict) -> None:
    # Forget entries for weekends that have already passed.
    today = date.today().isoformat()
    state["seen"] = {k: v for k, v in state.get("seen", {}).items()
                     if v.get("arrive", "9999") >= today}
    STATE_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")


def log(msg: str) -> None:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{stamp}] {msg}"
    print(line, flush=True)
    try:
        with LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


# ------------------------------------------------------------------- planning

def weekend_dates(year: int, months: list[int], weekday: int) -> list[date]:
    """Every `weekday` (default Friday) in the given months, still in the future."""
    out: list[date] = []
    today = date.today()
    horizon = today + timedelta(days=BOOKING_WINDOW_MONTHS * 30)
    for month in months:
        d = date(year, month, 1)
        while d.month == month:
            if d.weekday() == weekday and d > today:
                out.append(d)
            d += timedelta(days=1)
    bookable = [d for d in out if d <= horizon]
    skipped = [d for d in out if d > horizon]
    if skipped:
        log(f"Note: {len(skipped)} date(s) are beyond the {BOOKING_WINDOW_MONTHS}-month "
            f"Texas booking window and cannot be reserved yet "
            f"(first: {skipped[0]:%a %b %d %Y}). They will be skipped until they open.")
    return bookable


# -------------------------------------------------------------------- scanning

def describe(site: Site, arrive: date, nights: int) -> str:
    depart = arrive + timedelta(days=nights)
    bits = [f"{site.site} ({site.loop})", site.site_type]
    if site.length:
        bits.append(f"{site.length}ft {site.driveway.split(' ', 1)[-1] or 'site'}".strip())
    if site.electric:
        bits.append(site.electric)
    if site.full_hookup:
        bits.append("full hookup")
    if site.price:
        bits.append(f"${site.price}/night")
    return (f"{site.park_name} - {arrive:%a %b %d} to {depart:%a %b %d}\n"
            f"    {' | '.join(b for b in bits if b)}\n"
            f"    {site.url}")


def scan(cfg: dict) -> list[tuple[Site, date]]:
    """Run one full pass. Returns [(site, arrive_date), ...] for every match."""
    targets = parks_mod.resolve(cfg["parks"])
    dates = weekend_dates(cfg["year"], cfg["months"], cfg["arrive_weekday"])
    if not dates:
        log("No bookable weekend dates in range - nothing to do.")
        return []

    workers = int(cfg.get("workers", DEFAULT_WORKERS))
    log(f"Scanning {len(targets)} park(s) x {len(dates)} weekend(s) "
        f"= {len(targets) * len(dates)} searches across {workers} worker(s) "
        f"({cfg['nights']} nights, category={cfg['category']}, "
        f"min_length={cfg['min_length']}ft, min_amps={cfg['min_amps']})")

    hits: list[tuple[Site, date]] = []
    started = time.time()

    def on_cell(pid, park_name, arrive, found, error):
        if error:
            log(f"  ! {park_name} {arrive:%m/%d}: {error}")
            return
        log(f"  {park_name:38} {arrive:%a %m/%d}  "
            f"{f'{len(found)} site(s)' if found else 'none'}")
        hits.extend((s, arrive) for s in found)

    scan_grid(
        targets, dates,
        dict(nights=cfg["nights"], category=cfg["category"],
             min_length=cfg["min_length"] or None,
             min_amps=cfg["min_amps"] or None,
             need_water=cfg["need_water"], need_sewer=cfg["need_sewer"],
             pull_through=cfg["pull_through"], pets=cfg["pets"]),
        workers=workers,
        min_delay=cfg["request_min_delay"],
        max_delay=cfg["request_max_delay"],
        on_cell=on_cell,
    )
    log(f"Scanned in {time.time() - started:.0f}s.")
    return hits


def run_once(cfg: dict, dry_run: bool) -> int:
    state = load_state()
    seen = state.setdefault("seen", {})

    hits = scan(cfg)
    fresh = []
    for site, arrive in hits:
        key = f"{site.key()}@{arrive.isoformat()}"
        if key not in seen:
            fresh.append((site, arrive))
        seen[key] = {"arrive": arrive.isoformat(),
                     "park": site.park_name,
                     "site": site.site,
                     "found": datetime.now().isoformat(timespec="seconds")}

    log(f"Pass complete: {len(hits)} matching site(s), {len(fresh)} new since last check.")

    if fresh and not dry_run:
        by_weekend: dict[date, list[Site]] = {}
        for site, arrive in fresh:
            by_weekend.setdefault(arrive, []).append(site)

        lines = []
        for arrive in sorted(by_weekend):
            for site in by_weekend[arrive]:
                lines.append(describe(site, arrive, cfg["nights"]))
        body = "\n\n".join(lines)
        subject = (f"{len(fresh)} RV site(s) open - "
                   + ", ".join(f"{d:%b %d}" for d in sorted(by_weekend)[:3]))
        link = fresh[0][0].url
        for status in notify.send(subject, body, link, cfg["notify"]):
            log(f"  notify {status}")
    elif fresh and dry_run:
        log("(dry run - not notifying)")
        for site, arrive in fresh:
            print("\n" + describe(site, arrive, cfg["nights"]))

    if not dry_run:
        save_state(state)
    return len(fresh)


# ------------------------------------------------------------------------ main

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Watch Texas State Parks for open RV weekends.")
    ap.add_argument("--config", type=Path, default=CONFIG_PATH)
    ap.add_argument("--once", action="store_true", help="run a single pass (default)")
    ap.add_argument("--loop", action="store_true", help="keep polling on an interval")
    ap.add_argument("--dry-run", action="store_true", help="never send notifications")
    ap.add_argument("--test-notify", action="store_true",
                    help="send a sample notification and exit")
    ap.add_argument("--show-config", action="store_true",
                    help="print resolved config and exit")
    ap.add_argument("--reset-state", action="store_true",
                    help="forget what has already been reported")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)

    cfg = load_config(args.config)

    if args.show_config:
        print(json.dumps(cfg, indent=2))
        try:
            resolved = parks_mod.resolve(cfg["parks"])
        except SystemExit as exc:
            print(exc)
            return 1
        print("\nResolved parks:")
        for pid, name in resolved:
            print(f"  {pid}  {name}")
        print("\nWeekends to check:")
        for d in weekend_dates(cfg["year"], cfg["months"], cfg["arrive_weekday"]):
            print(f"  {d:%a %b %d %Y} -> {d + timedelta(days=cfg['nights']):%a %b %d}")
        return 0

    if args.test_notify:
        for status in notify.send(
                "Campwatch test",
                "If you can read this, notifications are wired up correctly.",
                "https://texasstateparks.reserveamerica.com/", cfg["notify"]):
            print(f"  {status}")
        return 0

    if args.reset_state and STATE_PATH.exists():
        STATE_PATH.unlink()
        log("State cleared - everything currently open will be reported as new.")

    if not args.loop:
        run_once(cfg, args.dry_run)
        return 0

    log(f"Looping every ~{cfg['loop_minutes']} min. Ctrl-C to stop.")
    while True:
        try:
            run_once(cfg, args.dry_run)
        except KeyboardInterrupt:
            log("Stopped.")
            return 0
        except Exception:
            log(f"Pass failed:\n{traceback.format_exc()}")
        nap = cfg["loop_minutes"] * 60 + random.uniform(0, cfg["jitter_minutes"] * 60)
        log(f"Sleeping {nap / 60:.1f} min until the next pass.")
        try:
            time.sleep(nap)
        except KeyboardInterrupt:
            log("Stopped.")
            return 0


if __name__ == "__main__":
    sys.exit(main())
