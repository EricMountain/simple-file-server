#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Estimate whether S3 Intelligent-Tiering would pay off for a local tree.

Walks the tree the way sync.py does, sorts files into "hot" (accessed recently)
and "cold" (untouched for cold_after_days), and compares, for the site's region:

  * S3 Standard, which is what sync.py uploads today, and
  * Intelligent-Tiering, which adds a per-object monitoring fee and, once the
    objects are switched, moves cold ones down a tier after 30 and 90 days.

  tiering.py [SOURCE] [--config FILE] [--depth N] [--top N]

Settings come from private/tiering.toml when it exists (see
private.example/tiering.toml), else from the built-in defaults. SOURCE and the
region default to SRC and AWS_REGION, which `make tiering` takes from
private/config.mk.

The model, kept simple on purpose:
  * Objects under 128 KiB are never auto-tiered and pay no monitoring fee, so
    they cost the same either way; they are counted but otherwise ignored.
  * A cold file is assumed to stay unread after the switch. Its tier clock
    starts at the switch: Frequent for 30 days, Infrequent until day 90,
    then Archive Instant (or the opt-in archive tiers, if enabled).
  * A hot file is assumed to be read at least monthly: it stays in Frequent
    Access, the same price as Standard, and only adds the monitoring fee.
  * Switching existing objects is a lifecycle transition, billed per object.
    Files created in the last year give the rate of new objects, which a
    lifecycle rule would transition too.

Local timestamps are a stand-in for downloads through CloudFront, which they
don't see. Use the hot/cold globs in the config to state what you know.
"""

from __future__ import annotations

import argparse
import fnmatch
import math
import os
import sys
import time
import tomllib
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = ROOT / "private" / "tiering.toml"

# Same as sync.py, so the scan sees what would be uploaded. (Not imported:
# sync.py needs boto3 at import time, and this script needs nothing.)
SYNC_EXCLUDES = [
    ".DS_Store", "._*", ".localized", "Icon\r", ".Trash*", ".Spotlight-V100",
    ".fseventsd", ".TemporaryItems", "*.tmp", "*.swp", "~$*", ".~lock.*",
]

GIB = 2**30
DAY = 86400
MIN_ELIGIBLE = 128 * 1024  # smaller objects are never auto-tiered

# USD, first-50-TB storage tier. Storage per GB-month; requests and the
# monitoring fee per 1,000 objects. Check against https://aws.amazon.com/s3/pricing/
# and override in [prices] for your region if they've moved.
PRICES = {
    "us-east-1": {
        "standard": 0.023, "frequent": 0.023, "infrequent": 0.0125, "archive_instant": 0.004,
        "archive": 0.0036, "deep_archive": 0.00099,
        "monitoring": 0.0025, "transition": 0.01, "put": 0.005,
    },
    "eu-west-3": {
        "standard": 0.024, "frequent": 0.024, "infrequent": 0.0131, "archive_instant": 0.005,
        "archive": 0.0045, "deep_archive": 0.002,
        "monitoring": 0.0025, "transition": 0.01, "put": 0.0053,
    },
}

DEFAULTS = {
    "source": None,
    "region": None,
    "exclude": [],
    "last_access": "newest",  # atime | mtime | newest
    "cold_after_days": 90,
    "hot": [],
    "cold": [],
    "archive_access": False,
    "archive_access_days": 90,
    "deep_archive_access": False,
    "deep_archive_access_days": 180,
    "horizon_months": 12,
    "min_monthly_saving": 1.0,
    "prices": {},
}


@dataclass
class Bucket:
    """Totals for the whole tree or one directory of it."""
    files: int = 0
    bytes: int = 0
    small_files: int = 0
    small_bytes: int = 0
    hot_files: int = 0
    hot_bytes: int = 0
    cold_files: int = 0
    cold_bytes: int = 0
    new_last_year: int = 0  # eligible files created/modified in the last 365 days
    idle_hist: dict[str, int] = field(default_factory=lambda: defaultdict(int))  # eligible bytes by idle age

    @property
    def eligible_files(self) -> int:
        return self.hot_files + self.cold_files


AGE_BANDS = [(30, "< 30 d"), (90, "30–90 d"), (180, "90–180 d"), (365, "180 d–1 y"), (730, "1–2 y"), (math.inf, "> 2 y")]


def band(days: float) -> str:
    return next(label for limit, label in AGE_BANDS if days < limit)


def human(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    raise AssertionError


def money(x: float) -> str:
    # Small sites deal in cents: show sub-dollar amounts to a hundredth of a cent.
    return f"{'-' if x < 0 else ''}${abs(x):,.2f}" if abs(x) >= 1 else f"{'-' if x < 0 else ''}${abs(x):.4f}"


def load_config(path: Path | None) -> dict:
    cfg = dict(DEFAULTS)
    p = path or (DEFAULT_CONFIG if DEFAULT_CONFIG.exists() else None)
    if p:
        with open(p, "rb") as f:
            user = tomllib.load(f)
        unknown = set(user) - set(DEFAULTS)
        if unknown:
            sys.exit(f"{p}: unknown setting(s): {', '.join(sorted(unknown))}")
        cfg.update(user)
    cfg["_path"] = p
    if cfg["last_access"] not in ("atime", "mtime", "newest"):
        sys.exit("last_access must be atime, mtime or newest")
    return cfg


def prices_for(cfg: dict) -> dict:
    region = cfg["region"] or os.environ.get("AWS_REGION") or "us-east-1"
    base = PRICES.get(region)
    if base is None:
        missing = set(PRICES["us-east-1"]) - set(cfg["prices"])
        if missing:
            sys.exit(f"no built-in prices for {region}: set all of [prices] in the config "
                     f"(missing {', '.join(sorted(missing))})")
        base = {}
    unknown = set(cfg["prices"]) - set(PRICES["us-east-1"])
    if unknown:
        sys.exit(f"unknown price(s): {', '.join(sorted(unknown))}")
    return {**base, **cfg["prices"], "_region": region}


def scan(source: Path, cfg: dict, depth: int) -> tuple[Bucket, dict[str, Bucket], dict]:
    excludes = SYNC_EXCLUDES + list(cfg["exclude"])
    now = time.time()
    total = Bucket()
    by_dir: dict[str, Bucket] = defaultdict(Bucket)
    diag = {"skipped": 0, "atime_recent": 0, "mtime_recent": 0}

    def matches(rel: str, globs: list[str]) -> bool:
        return any(fnmatch.fnmatchcase(rel, g) for g in globs)

    def rec(d: Path, rel: str) -> None:
        try:
            entries = list(os.scandir(d))
        except PermissionError as e:
            print(f"! skipped {d}: {e}", file=sys.stderr)
            diag["skipped"] += 1
            return
        for e in entries:
            if any(fnmatch.fnmatchcase(e.name, pat) for pat in excludes):
                continue
            r = unicodedata.normalize("NFC", f"{rel}{e.name}")
            if e.is_symlink():
                continue  # sync.py doesn't upload symlinks either
            if e.is_dir(follow_symlinks=False):
                rec(Path(e.path), r + "/")
            elif e.is_file(follow_symlinks=False):
                add(r, e.stat(follow_symlinks=False))

    def add(rel: str, st: os.stat_result) -> None:
        group = "/".join(rel.split("/")[:-1][:depth]) or "(top level)"
        for b in (total, by_dir[group]):
            b.files += 1
            b.bytes += st.st_size
        if st.st_size < MIN_ELIGIBLE:
            for b in (total, by_dir[group]):
                b.small_files += 1
                b.small_bytes += st.st_size
            return

        last = {"atime": st.st_atime, "mtime": st.st_mtime, "newest": max(st.st_atime, st.st_mtime)}[cfg["last_access"]]
        idle = max(0.0, (now - last) / DAY)
        if matches(rel, cfg["cold"]):
            cold = True
        elif matches(rel, cfg["hot"]):
            cold = False
        else:
            cold = idle >= cfg["cold_after_days"]

        diag["atime_recent"] += (now - st.st_atime) < 7 * DAY
        diag["mtime_recent"] += (now - st.st_mtime) < 7 * DAY
        for b in (total, by_dir[group]):
            b.idle_hist[band(idle)] += st.st_size
            b.new_last_year += (now - st.st_mtime) < 365 * DAY
            if cold:
                b.cold_files += 1
                b.cold_bytes += st.st_size
            else:
                b.hot_files += 1
                b.hot_bytes += st.st_size

    rec(source, "")
    return total, by_dir, diag


def tier_rate(day: float, p: dict, cfg: dict) -> float:
    """Price per GB-month of an object that has gone `day` days unread under Intelligent-Tiering."""
    if cfg["deep_archive_access"] and day >= cfg["deep_archive_access_days"]:
        return p["deep_archive"]
    if cfg["archive_access"] and day >= cfg["archive_access_days"]:
        return p["archive"]
    if day >= 90:
        return p["archive_instant"]
    if day >= 30:
        return p["infrequent"]
    return p["frequent"]


@dataclass
class Estimate:
    standard: float          # per month, eligible objects in Standard
    it_steady: float         # per month once every cold object has settled
    switch_cost: float       # one-off lifecycle transition of existing eligible objects
    ongoing_transitions: float  # per month, transitioning new objects
    monthly_savings: list[float]  # month 1..horizon, after ongoing costs
    break_even_month: int | None


def estimate(b: Bucket, p: dict, cfg: dict) -> Estimate:
    gb_hot, gb_cold = b.hot_bytes / GIB, b.cold_bytes / GIB
    monitoring = b.eligible_files / 1000 * p["monitoring"]
    ongoing = b.new_last_year / 12 / 1000 * p["transition"]
    standard = (gb_hot + gb_cold) * p["standard"]
    hot_it = gb_hot * p["frequent"]

    settled_day = max([90] + [cfg[k + "_days"] for k in ("archive_access", "deep_archive_access") if cfg[k]])
    it_steady = hot_it + gb_cold * tier_rate(settled_day, p, cfg) + monitoring

    savings = []
    for m in range(cfg["horizon_months"]):
        # Average the cold objects' rate over the month's 30 days.
        cold_rate = sum(tier_rate(m * 30 + d + 0.5, p, cfg) for d in range(30)) / 30
        it = hot_it + gb_cold * cold_rate + monitoring + ongoing
        savings.append(standard - it)

    switch = b.eligible_files / 1000 * p["transition"]
    cum, be = -switch, None
    for i, s in enumerate(savings, 1):
        cum += s
        if cum >= 0 and be is None:
            be = i
    return Estimate(standard, it_steady, switch, ongoing, savings, be)


def report(source: Path, total: Bucket, by_dir: dict[str, Bucket], diag: dict, p: dict, cfg: dict, top: int) -> None:
    e = estimate(total, p, cfg)
    H = cfg["horizon_months"]
    net_horizon = sum(e.monthly_savings) - e.switch_cost
    steady_saving = e.standard - e.it_steady - e.ongoing_transitions

    print(f"Source:   {source}")
    print(f"Region:   {p['_region']}   Config: {cfg['_path'] or 'built-in defaults'}")
    print(f"Model:    cold = idle ≥ {cfg['cold_after_days']} d by {cfg['last_access']}"
          f"{', hot/cold globs set' if cfg['hot'] or cfg['cold'] else ''}"
          f"{', + Archive Access' if cfg['archive_access'] else ''}"
          f"{', + Deep Archive Access' if cfg['deep_archive_access'] else ''}")
    print()
    print(f"Files:    {total.files:,} ({human(total.bytes)})")
    print(f"  < 128 KiB, not tiered:  {total.small_files:,} ({human(total.small_bytes)})")
    print(f"  eligible, hot:          {total.hot_files:,} ({human(total.hot_bytes)})")
    print(f"  eligible, cold:         {total.cold_files:,} ({human(total.cold_bytes)})")
    print()
    eligible_bytes = total.hot_bytes + total.cold_bytes
    if eligible_bytes:
        print("Eligible bytes by time since last access:")
        for _, label in AGE_BANDS:
            n = total.idle_hist.get(label, 0)
            bar = "█" * round(40 * n / eligible_bytes)
            print(f"  {label:>10}  {human(n):>10}  {100 * n / eligible_bytes:5.1f}%  {bar}")
        print()

    print("Monthly cost of eligible objects:")
    print(f"  S3 Standard (today):               {money(e.standard):>10}")
    print(f"  Intelligent-Tiering, settled:      {money(e.it_steady):>10}"
          f"   (incl. monitoring {money(total.eligible_files / 1000 * p['monitoring'])})")
    print(f"  Lifecycle transitions, new files:  {money(e.ongoing_transitions):>10}"
          f"   (~{total.new_last_year / 12:,.0f} files/month)")
    print(f"  Saving once settled:               {money(steady_saving):>10} / month")
    print()
    print(f"One-off switch of existing objects:  {money(e.switch_cost):>10}   (lifecycle transition;"
          f" in-place copy would be {money(total.eligible_files / 1000 * p['put'])})")
    print(f"Net over {H} months:                  {money(net_horizon):>10}")
    print(f"Break-even:                          "
          f"{f'month {e.break_even_month}' if e.break_even_month else f'not within {H} months'}")
    print()

    if len(by_dir) > 1 and top > 0:
        rows = []
        for name, b in by_dir.items():
            d = estimate(b, p, cfg)
            rows.append((d.standard - d.it_steady - d.ongoing_transitions, name, b))
        rows.sort(reverse=True)
        print(f"By directory (top {min(top, len(rows))} of {len(rows)} by settled saving):")
        print(f"  {'saving/mo':>10}  {'cold':>10}  {'eligible':>10}  {'files':>8}  directory")
        for s, name, b in rows[:top]:
            print(f"  {money(s):>10}  {human(b.cold_bytes):>10}  {human(b.hot_bytes + b.cold_bytes):>10}"
                  f"  {b.eligible_files:>8,}  {name}")
        print()

    # Warnings
    elig = total.eligible_files
    if elig and cfg["last_access"] != "mtime" and diag["atime_recent"] > 0.8 * elig and diag["mtime_recent"] < 0.5 * elig:
        print("! Most files were read in the last week, though few changed. Something may be reading the")
        print("  whole tree (a backup, an indexer, or sync.py hashing files after a touch). If so, set")
        print('  last_access = "mtime" in the config.')
    if cfg["archive_access"] or cfg["deep_archive_access"]:
        print("! Archive Access and Deep Archive Access objects must be restored before they can be read.")
        print("  CloudFront downloads of them fail until then, so the browser app can't open them.")

    verdict = (steady_saving >= cfg["min_monthly_saving"] and e.break_even_month is not None)
    print(f"Verdict: {'worth it' if verdict else 'not worth it'}"
          f" (threshold {money(cfg['min_monthly_saving'])}/month settled saving, break-even within {H} months)")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("source", nargs="?", type=Path, help="default: source in the config, else $SRC")
    ap.add_argument("--config", type=Path, help=f"default: {DEFAULT_CONFIG.relative_to(ROOT)} if present")
    ap.add_argument("--depth", type=int, default=1, help="directory levels to group by (default 1)")
    ap.add_argument("--top", type=int, default=15, help="directories to list; 0 to hide")
    args = ap.parse_args()

    cfg = load_config(args.config)
    p = prices_for(cfg)
    src = args.source or (Path(cfg["source"]) if cfg["source"] else None) or (Path(os.environ["SRC"]) if os.environ.get("SRC") else None)
    if not src:
        sys.exit("no source: pass SOURCE, set source in the config, or SRC in private/config.mk")
    source = src.expanduser().resolve()
    if not source.is_dir():
        sys.exit(f"{source} is not a directory")

    t0 = time.monotonic()
    total, by_dir, diag = scan(source, cfg, max(1, args.depth))
    print(f"(scanned in {time.monotonic() - t0:.1f}s)\n", file=sys.stderr)
    report(source, total, by_dir, diag, p, cfg, args.top)


if __name__ == "__main__":
    main()
