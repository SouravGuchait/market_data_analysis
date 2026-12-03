# pyright: reportAny=false, reportExplicitAny=false
"""Generate market-data files for one user's portfolio.

The current user is taken from a JWT access token. A missing or invalid token
stops the script as not authenticated. The same catalog load as
``scripts/seed_dashboard_demo.sh`` runs first (exchanges, then instruments).
Those seeded listings are attached to that user's portfolio. Missing listings
are created only when the catalog is shorter than ``--instruments``.

Each run uses a fresh random seed unless --seed is set. The first trading day
is the next weekday after stored candles, stored trades, and files already
written for those symbols. With no ``--start-date``, ``--end-date``, or
``--days``, the files cover one quarter: three calendar months of weekdays,
ending on the same day of the month as the start. Files land in ``--output-dir``
(default ``sample_data``).

Each run writes the clean files plus the dirty and extra-column fixtures.
Import rules should stay on the clean names only:

- ``synthetic_market_clean_*.csv`` — daily OHLCV
- ``synthetic_ticks_*.csv`` — tick rows

Dirty fixtures use ``synthetic_market_dirty_*.csv`` and
``synthetic_dirty_ticks_*.csv``, so they do not match those two patterns.
``--no-dirty`` and ``--no-unexpected`` skip them. The default ``--formats`` value
writes each of those files as csv, json, jsonl, and xlsx. Tick rows come from
``generate_ticks``: ``--ticks-per-day`` trades inside each candle (default 20).
``--ticks-per-day 0`` skips tick files.

Examples:
    python3 scripts/generate_portfolio_market_data.py \\
        --access-token "$MDA_ACCESS_TOKEN" --portfolio "Core book" --instruments 5 \\
        --ticks-per-day 20 --formats csv --output-dir sample_data

    python3 scripts/generate_portfolio_market_data.py \\
        --access-token "$MDA_ACCESS_TOKEN" --portfolio "Core book" --instruments 5 \\
        --start-date 2024-01-02 --end-date 2024-03-29 --output-dir sample_data
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import secrets
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.generate_market_data import (  # noqa: E402
    COLUMNS,
    MAX_TICKS_PER_DAY,
    TICK_COLUMNS,
    Row,
    build_dates,
    generate_rows,
    generate_ticks,
    log_catalog,
    make_dirty_rows,
    make_dirty_ticks,
    next_weekday_after,
    resolve_row_target,
    volume_ceiling,
    write_csv,
    write_payload,
)

logger = logging.getLogger("scripts.generate_portfolio_market_data")

WATERMARK_NAME = ".portfolio_generation.json"
QUARTER_MONTHS = 3
DEFAULT_TICKS_PER_DAY = 20
_DATE_KEY = "date"
_SYMBOL_KEY = "symbol"


@dataclass(frozen=True)
class _Ready:
    """Authenticated portfolio and the listings that will be written."""

    username: str
    portfolio_id: str
    portfolio_name: str
    start_date: date
    listings: list[dict[str, str]]


@dataclass(frozen=True)
class WriteOptions:
    """File-generation settings for one portfolio run."""

    output_dir: Path
    start: date
    days: int
    exponent: int | None
    base: int
    ticks_per_day: int
    seed: int
    formats: tuple[str, ...]
    include_dirty: bool
    include_unexpected: bool


class Args(argparse.Namespace):
    """Typed view of the CLI arguments."""

    access_token: str | None = None
    portfolio: str = ""
    instruments: int = 1
    days: int | None = None
    exponent: int | None = None
    base: int = 10
    ticks_per_day: int = DEFAULT_TICKS_PER_DAY
    seed: int | None = None
    output_dir: Path = Path("sample_data")
    start_date: str | None = None
    end_date: str | None = None
    formats: list[str] = ["csv", "json", "jsonl", "xlsx"]
    no_dirty: bool = False
    no_unexpected: bool = False


def parse_args(argv: list[str] | None = None) -> Args:
    parser = argparse.ArgumentParser(
        description=(
            "Attach instruments to one user's portfolio and write synthetic "
            "OHLCV and tick files that do not repeat stored dates."
        )
    )
    _ = parser.add_argument(
        "--access-token",
        default=os.environ.get("MDA_ACCESS_TOKEN"),
        help="JWT access token for the current user (default: MDA_ACCESS_TOKEN).",
    )
    _ = parser.add_argument("--portfolio", required=True, help="portfolio name for that user")
    _ = parser.add_argument(
        "--instruments",
        type=int,
        required=True,
        help="how many of that user's portfolio instruments to generate",
    )
    _ = parser.add_argument(
        "--days",
        type=int,
        default=None,
        help="trading days. Default: one quarter (3 months) when --end-date is omitted.",
    )
    _ = parser.add_argument(
        "--exponent",
        type=int,
        default=None,
        help="generate base**exponent clean rows (overrides --days)",
    )
    _ = parser.add_argument("--base", type=int, default=10, help="base used with --exponent")
    _ = parser.add_argument(
        "--ticks-per-day",
        type=int,
        default=DEFAULT_TICKS_PER_DAY,
        help=(
            "trades per daily candle, written with generate_ticks "
            f"(4-{MAX_TICKS_PER_DAY}; default: {DEFAULT_TICKS_PER_DAY}; 0 skips tick files)"
        ),
    )
    _ = parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help="optional fixed seed. Default is a new random seed on every run.",
    )
    _ = parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("sample_data"),
        help="directory for generated files (default: sample_data)",
    )
    _ = parser.add_argument(
        "--start-date",
        default=None,
        help="first trading date, YYYY-MM-DD. Default: the next free weekday.",
    )
    _ = parser.add_argument(
        "--end-date",
        default=None,
        help=(
            "last trading date, YYYY-MM-DD, inclusive. "
            "Default: the same calendar day three months after the start (one quarter)."
        ),
    )
    _ = parser.add_argument(
        "--formats",
        nargs="+",
        choices=("csv", "json", "jsonl", "xlsx"),
        default=["csv", "json", "jsonl", "xlsx"],
        help="file formats (default: csv json jsonl xlsx)",
    )
    _ = parser.add_argument("--no-dirty", action="store_true", help="skip dirty OHLCV and tick files")
    _ = parser.add_argument(
        "--no-unexpected",
        action="store_true",
        help="skip the CSV that adds an extra column",
    )
    return parser.parse_args(argv, namespace=Args())


def resolve_window(
    floor: date,
    requested_start: date | None,
    requested_end: date | None,
    days: int | None,
) -> tuple[date, int]:
    """Return the first trading day and how many weekdays to write.

    ``floor`` is already past stored rows and previously generated files.
    No start, end, or ``--days`` means one quarter (three calendar months).
    """

    start = _bounded_start(floor, requested_start, requested_end)
    return start, trading_day_count(start, requested_end, days)


def trading_day_count(start: date, end: date | None, days: int | None) -> int:
    """Weekdays in the requested window. The default window is one quarter."""

    if end is not None and days is not None:
        raise ValueError("Pass either --days or --end-date.")
    if days is not None:
        return _explicit_days(days)
    close = shift_months(start, QUARTER_MONTHS) if end is None else end
    return count_weekdays(start, close)


def count_weekdays(start: date, end: date) -> int:
    """Count Monday–Friday dates from ``start`` through ``end``, inclusive."""

    if end < start:
        raise ValueError(f"End date {end.isoformat()} is before start date {start.isoformat()}.")
    total = 0
    current = start
    while current <= end:
        total += int(current.weekday() < 5)
        current += timedelta(days=1)
    if total < 1:
        raise ValueError(f"Date range {start.isoformat()}..{end.isoformat()} has no trading days.")
    return total


def shift_months(value: date, months: int) -> date:
    """Return the same day ``months`` later, clamped to the target month's length."""

    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    return date(year, month, min(value.day, _days_in_month(year, month)))


def _bounded_start(floor: date, requested_start: date | None, requested_end: date | None) -> date:
    if requested_start is not None:
        return requested_start
    if requested_end is None:
        return floor
    quarter_start = shift_months(requested_end, -QUARTER_MONTHS)
    if quarter_start > floor:
        return quarter_start
    return floor


def _explicit_days(days: int) -> int:
    if days < 1:
        raise ValueError("--days must be at least 1.")
    return days


def _days_in_month(year: int, month: int) -> int:
    following = date(year + (month // 12), (month % 12) + 1, 1)
    return (following - timedelta(days=1)).day


def generation_start(
    stored_start: date,
    requested: date | None,
    output_dir: Path,
    symbols: set[str],
) -> date:
    """Move the start date past files already generated for these symbols."""

    floor = stored_start
    file_latest = latest_symbol_date(output_dir, symbols)
    if file_latest is not None:
        after_files = next_weekday_after(file_latest)
        if after_files > floor:
            floor = after_files
    if requested is not None and requested < floor:
        raise ValueError(
            f"Start date {requested.isoformat()} overlaps generated files or stored data. "
            f"Use {floor.isoformat()} or omit --start-date."
        )
    if requested is None:
        return floor
    return requested


def latest_symbol_date(output_dir: Path, symbols: set[str]) -> date | None:
    """Latest clean trading date already written for any of `symbols`."""

    latest = _watermark_latest(output_dir, symbols)
    if not output_dir.exists():
        return latest
    for path in _clean_csv_paths(output_dir):
        latest = _later(latest, _csv_latest(path, symbols))
    return latest


def write_listings(listings: Sequence[Mapping[str, str]], options: WriteOptions) -> dict[str, int]:
    """Write one seeded fixture set for the supplied instrument descriptors."""

    logger.info("Using synthetic-data seed=%d", options.seed)
    rows = _source_rows(listings, options)
    output_dir = options.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    counts: dict[str, int] = {}
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    _emit(output_dir, stamp, rows, options, counts)
    if rows:
        end = date.fromisoformat(str(rows[-1]["date"]))
        record_watermark(output_dir, _listing_symbols(listings), end)
        log_catalog([_row(item) for item in listings], _dates_in(rows))
    return counts


def record_watermark(output_dir: Path, symbols: set[str], end: date) -> None:
    """Remember the last generated trading day so the next run starts after it."""

    current = _load_watermark(output_dir)
    for symbol in symbols:
        current[symbol.upper()] = end.isoformat()
    payload = {"symbols": current}
    _ = (output_dir / WATERMARK_NAME).write_text(json.dumps(payload), encoding="utf-8")


def _source_rows(listings: Sequence[Mapping[str, str]], options: WriteOptions) -> list[Row]:
    target_rows, days_needed = resolve_row_target(
        len(listings), options.days, options.exponent, options.base
    )
    dates = build_dates(options.start, days_needed)
    rows = generate_rows(
        [_row(item) for item in listings],
        dates,
        np.random.default_rng(options.seed),
        volume_ceiling(target_rows, options.ticks_per_day),
    )
    return rows[:target_rows]


def _emit(
    output_dir: Path,
    stamp: str,
    rows: list[Row],
    options: WriteOptions,
    counts: dict[str, int],
) -> None:
    formats = options.formats
    write_payload(
        output_dir,
        _stem("synthetic_market_clean", stamp, options.seed),
        rows,
        COLUMNS,
        counts,
        formats,
    )
    if options.include_dirty:
        write_payload(
            output_dir,
            _stem("synthetic_market_dirty", stamp, options.seed),
            make_dirty_rows(rows, np.random.default_rng(options.seed + 1)),
            COLUMNS,
            counts,
            formats,
        )
    if options.ticks_per_day <= 0:
        _write_unexpected(output_dir, stamp, rows, options, counts)
        return
    ticks = generate_ticks(rows, options.ticks_per_day, np.random.default_rng(options.seed + 2))
    write_payload(
        output_dir,
        _stem("synthetic_ticks", stamp, options.seed),
        ticks,
        TICK_COLUMNS,
        counts,
        formats,
    )
    if options.include_dirty:
        write_payload(
            output_dir,
            _stem("synthetic_dirty_ticks", stamp, options.seed),
            make_dirty_ticks(ticks, np.random.default_rng(options.seed + 3)),
            TICK_COLUMNS,
            counts,
            formats,
        )
    _write_unexpected(output_dir, stamp, rows, options, counts)


def _write_unexpected(
    output_dir: Path,
    stamp: str,
    rows: list[Row],
    options: WriteOptions,
    counts: dict[str, int],
) -> None:
    if not options.include_unexpected or not rows:
        return
    unexpected = [dict(row, unexpected_extra="ignore-me") for row in rows[: max(len(rows) // 4, 1)]]
    name = f"synthetic_market_unexpected_columns_{stamp}.csv"
    write_csv(unexpected, output_dir / name, columns=COLUMNS + ["unexpected_extra"])
    counts[name] = len(unexpected)


def _row(item: Mapping[str, str]) -> Row:
    return {
        "exchange": item["exchange"],
        "exchange_name": item["exchange_name"],
        "timezone": item["timezone"],
        "symbol": item["symbol"],
        "name": item["name"],
        "asset_class": item["asset_class"],
        "currency": item["currency"],
    }


def _listing_symbols(listings: Sequence[Mapping[str, str]]) -> set[str]:
    return {item["symbol"] for item in listings}


def _stem(kind: str, stamp: str, seed: int) -> str:
    return f"{kind}_{stamp}_s{seed}"


def _dates_in(rows: Sequence[Row]) -> list[date]:
    seen: list[date] = []
    for row in rows:
        current = date.fromisoformat(str(row["date"]))
        if not seen or seen[-1] != current:
            seen.append(current)
    return seen


def _clean_csv_paths(output_dir: Path) -> list[Path]:
    paths = list(output_dir.glob("synthetic_market_clean_*.csv"))
    paths.extend(
        path for path in output_dir.glob("synthetic_ticks_*.csv") if "dirty" not in path.name
    )
    return paths


def _csv_latest(path: Path, symbols: set[str]) -> date | None:
    latest: date | None = None
    with path.open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            if row.get(_SYMBOL_KEY) not in symbols:
                continue
            raw = row.get(_DATE_KEY)
            if not raw:
                continue
            current = date.fromisoformat(raw[:10])
            latest = current if latest is None or current > latest else latest
    return latest


def _watermark_latest(output_dir: Path, symbols: set[str]) -> date | None:
    saved = _load_watermark(output_dir)
    latest: date | None = None
    for symbol in symbols:
        raw = saved.get(symbol.upper())
        if raw is None:
            continue
        current = date.fromisoformat(raw)
        latest = current if latest is None or current > latest else latest
    return latest


def _load_watermark(output_dir: Path) -> dict[str, str]:
    path = output_dir / WATERMARK_NAME
    if not path.exists():
        return {}
    loaded: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        return {}
    symbols = loaded.get("symbols")
    if not isinstance(symbols, dict):
        return {}
    return {str(key).upper(): str(value) for key, value in symbols.items() if isinstance(value, str)}


def _later(left: date | None, right: date | None) -> date | None:
    if left is None:
        return right
    if right is None or left >= right:
        return left
    return right


def _configure_django() -> None:
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.development")
    import django

    django.setup()


def run(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    _configure_django()
    requested = _parse_date(args.start_date, "--start-date")
    end = _parse_date(args.end_date, "--end-date")
    plan = _load_plan(args, requested)
    symbols = {item["symbol"] for item in plan.listings}
    floor = generation_start(plan.start_date, requested, args.output_dir, symbols)
    start, days = resolve_window(floor, requested, end, args.days)
    seed = secrets.randbits(32) if args.seed is None else args.seed
    counts = write_listings(plan.listings, _write_options(args, start, days, seed))
    logger.info(
        "Portfolio %s (%s) for %s: %d instruments, %s .. %d weekdays, seed %d, %d files in %s",
        plan.portfolio_name,
        plan.portfolio_id,
        plan.username,
        len(plan.listings),
        start.isoformat(),
        days,
        seed,
        len(counts),
        args.output_dir,
    )
    return 0


def _load_plan(args: Args, requested: date | None) -> _Ready:
    from apps.accounts.access import NotAuthenticated, authenticate_access_token
    from apps.portfolios.generation import (
        PortfolioGenerationError,
        listing_record,
        prepare_portfolio_generation,
    )

    try:
        owner = authenticate_access_token(args.access_token)
        _seed_catalog()
        plan = prepare_portfolio_generation(owner, args.portfolio, args.instruments, requested)
    except (NotAuthenticated, PortfolioGenerationError) as exc:
        raise ValueError(str(exc)) from exc
    return _Ready(
        username=plan.username,
        portfolio_id=plan.portfolio_id,
        portfolio_name=plan.portfolio_name,
        start_date=plan.start_date,
        listings=[listing_record(item) for item in plan.listings],
    )


def _seed_catalog() -> None:
    """Load exchanges, then the full instrument catalog, matching seed_dashboard_demo.sh."""

    from django.core.management import call_command
    from django.core.management.base import CommandError

    logger.info("Seeding exchanges and instruments before portfolio file generation.")
    try:
        call_command("seed_exchanges")
        call_command("seed_instruments")
    except CommandError as exc:
        raise ValueError(str(exc)) from exc


def _write_options(args: Args, start: date, days: int, seed: int) -> WriteOptions:
    return WriteOptions(
        output_dir=args.output_dir,
        start=start,
        days=days,
        exponent=args.exponent,
        base=args.base,
        ticks_per_day=args.ticks_per_day,
        seed=seed,
        formats=tuple(args.formats),
        include_dirty=not args.no_dirty,
        include_unexpected=not args.no_unexpected,
    )


def _parse_date(raw: str | None, flag: str) -> date | None:
    if raw is None:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"{flag} must be YYYY-MM-DD.") from exc


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    try:
        return run(argv)
    except (ValueError, OSError) as exc:
        logger.error("%s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
