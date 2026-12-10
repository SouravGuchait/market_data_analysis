"""Portfolio ownership and non-overlapping synthetic files."""

from __future__ import annotations

import csv
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from django.contrib.auth.models import User
from django.core.management import call_command
from rest_framework_simplejwt.tokens import RefreshToken

from apps.accounts.access import NotAuthenticated, authenticate_access_token
from apps.exchanges.models import Exchange
from apps.instruments.models import Instrument
from apps.market_data.models import DailyOHLCV, Trade
from apps.portfolios.generation import (
    MissingExchange,
    OverlappingStart,
    PortfolioGenerationError,
    prepare_named_portfolio,
    prepare_portfolio_generation,
)
from apps.portfolios.models import Portfolio, PortfolioInstrument
from scripts.generate_market_data import EXCHANGES, TICK_COLUMNS, canonical_instruments
from scripts.generate_portfolio_market_data import (
    WriteOptions,
    count_weekdays,
    generation_start,
    resolve_window,
    shift_months,
    write_listings,
)


def _access(user: User) -> str:
    return str(RefreshToken.for_user(user).access_token)


def _owner(user: User) -> User:
    owner = authenticate_access_token(_access(user))
    if not isinstance(owner, User):
        raise TypeError("Access token did not resolve to a user.")
    return owner


@pytest.fixture
def generator_exchanges(db) -> None:
    for code, name, zone in EXCHANGES:
        Exchange.objects.create(code=code, name=name, timezone=zone)


def _listing() -> dict[str, str]:
    return {
        "exchange": "XNYS",
        "exchange_name": "New York Stock Exchange",
        "timezone": "America/New_York",
        "symbol": "ACME",
        "name": "Acme Industrial",
        "asset_class": "equity",
        "currency": "USD",
    }


def _options(output_dir: Path, start: date, seed: int) -> WriteOptions:
    return WriteOptions(
        output_dir=output_dir,
        start=start,
        days=2,
        exponent=None,
        base=10,
        ticks_per_day=0,
        seed=seed,
        formats=("csv",),
        include_dirty=False,
        include_unexpected=False,
    )


def _closes(path: Path) -> list[tuple[str, str]]:
    with path.open(newline="", encoding="utf-8") as handle:
        return [(row["date"], row["close"]) for row in csv.DictReader(handle)]


@pytest.mark.django_db
def test_prepare_attaches_instruments_only_to_the_token_user(
    user, other_user, generator_exchanges: None
) -> None:
    plan = prepare_portfolio_generation(_owner(user), "Core book", 2, None)

    portfolio = Portfolio.objects.get(owner=user)
    assert plan.username == "alice"
    assert plan.portfolio_name == "Core book"
    assert PortfolioInstrument.objects.filter(portfolio=portfolio).count() == 2
    assert Portfolio.objects.filter(owner=other_user).count() == 0
    assert plan.start_date == date(2024, 1, 2)
    assert len({item.symbol for item in plan.listings}) == 2


@pytest.mark.django_db
def test_second_prepare_reuses_memberships(user, generator_exchanges: None) -> None:
    owner = _owner(user)
    first = prepare_portfolio_generation(owner, "Core book", 1, None)
    second = prepare_portfolio_generation(owner, "core book", 2, None)

    assert first.listings[0].symbol == second.listings[0].symbol
    assert PortfolioInstrument.objects.filter(portfolio__owner=user).count() == 2


@pytest.mark.django_db
def test_smaller_count_keeps_existing_memberships(user, generator_exchanges: None) -> None:
    owner = _owner(user)
    prepare_portfolio_generation(owner, "Core book", 2, None)
    plan = prepare_portfolio_generation(owner, "Core book", 1, None)

    assert len(plan.listings) == 1
    assert PortfolioInstrument.objects.filter(portfolio__owner=user).count() == 2


@pytest.mark.django_db
def test_access_token_is_required(user) -> None:
    with pytest.raises(NotAuthenticated, match="not authenticated"):
        authenticate_access_token(None)
    with pytest.raises(NotAuthenticated, match="not authenticated"):
        authenticate_access_token("not-a-jwt")
    refresh = str(RefreshToken.for_user(user))
    with pytest.raises(NotAuthenticated, match="not authenticated"):
        authenticate_access_token(refresh)
    user.is_active = False
    user.save(update_fields=["is_active"])
    with pytest.raises(NotAuthenticated, match="not authenticated"):
        authenticate_access_token(_access(user))


@pytest.mark.django_db
def test_missing_exchange(user) -> None:
    with pytest.raises(MissingExchange):
        prepare_portfolio_generation(_owner(user), "Core book", 1, None)


@pytest.mark.django_db
def test_named_portfolio_uses_the_existing_row(user, generator_exchanges: None) -> None:
    Portfolio.objects.create(owner=user, name="Legal Asset", description="", status="active")

    plan = prepare_named_portfolio("legal asset", 1, None)

    assert plan.username == "alice"
    assert plan.portfolio_name == "Legal Asset"
    assert Portfolio.objects.filter(name="Legal Asset").count() == 1


@pytest.mark.django_db
def test_named_portfolio_rejects_a_missing_or_duplicate_name(user, other_user) -> None:
    with pytest.raises(PortfolioGenerationError, match="was not found"):
        prepare_named_portfolio("Legal Asset", 1, None)

    Portfolio.objects.create(owner=user, name="Legal Asset", description="", status="active")
    Portfolio.objects.create(owner=other_user, name="Legal Asset", description="", status="active")
    with pytest.raises(PortfolioGenerationError, match="more than one"):
        prepare_named_portfolio("Legal Asset", 1, None)


@pytest.mark.django_db
def test_start_moves_past_stored_candles_and_trades(user, generator_exchanges: None) -> None:
    owner = _owner(user)
    plan = prepare_portfolio_generation(owner, "Core book", 1, None)
    instrument = Instrument.objects.get(symbol=plan.listings[0].symbol)
    DailyOHLCV.objects.create(
        instrument=instrument,
        trading_date=date(2024, 1, 2),
        timestamp=datetime(2024, 1, 2, 21, 0, tzinfo=UTC),
        open=Decimal(10),
        high=Decimal(11),
        low=Decimal(9),
        close=Decimal(10),
        volume=1000,
    )
    with pytest.raises(OverlappingStart):
        prepare_portfolio_generation(owner, "Core book", 1, date(2024, 1, 2))

    moved = prepare_portfolio_generation(owner, "Core book", 1, None)
    assert moved.start_date == date(2024, 1, 3)

    Trade.objects.create(
        instrument=instrument,
        exchange=instrument.exchange,
        event_timestamp=datetime(2024, 6, 3, 15, 0, tzinfo=UTC),
        price=Decimal(12),
        quantity=Decimal(1),
        deduplication_key="trade-1",
        ingestion_timestamp=datetime(2024, 6, 3, 15, 0, tzinfo=UTC),
    )
    after_trade = prepare_portfolio_generation(owner, "Core book", 1, None)
    assert after_trade.start_date == date(2024, 6, 4)


def test_writes_tick_files_for_each_candle(tmp_path: Path) -> None:
    options = WriteOptions(
        output_dir=tmp_path,
        start=date(2024, 1, 2),
        days=2,
        exponent=None,
        base=10,
        ticks_per_day=20,
        seed=7,
        formats=("csv",),
        include_dirty=True,
        include_unexpected=False,
    )
    counts = write_listings([_listing()], options)

    clean = tmp_path / next(name for name in counts if name.startswith("synthetic_ticks_"))
    dirty = tmp_path / next(name for name in counts if name.startswith("synthetic_dirty_ticks_"))
    with clean.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    assert clean.name.startswith("synthetic_ticks_")
    assert "dirty" not in clean.name
    assert len(rows) == 2 * 20
    assert list(rows[0]) == TICK_COLUMNS
    assert rows[0]["symbol"] == "ACME"
    assert rows[0]["trade_id"] == "ACME-2024-01-02-0000"
    assert int(rows[0]["size"]) >= 1
    assert {row["side"] for row in rows} == {"buy", "sell"}
    assert dirty.exists()
    assert counts[dirty.name] == len(rows) + 2


def test_clean_run_writes_only_ohlcv_and_tick_csvs(tmp_path: Path) -> None:
    options = WriteOptions(
        output_dir=tmp_path,
        start=date(2024, 1, 2),
        days=1,
        exponent=None,
        base=10,
        ticks_per_day=4,
        seed=3,
        formats=("csv",),
        include_dirty=False,
        include_unexpected=False,
    )
    counts = write_listings([_listing()], options)

    assert sorted(counts) == sorted(
        (
            next(name for name in counts if name.startswith("synthetic_market_clean_")),
            next(name for name in counts if name.startswith("synthetic_ticks_")),
        )
    )
    assert all(name.endswith(".csv") for name in counts)
    assert not list(tmp_path.glob("synthetic_market_dirty_*"))
    assert not list(tmp_path.glob("synthetic_dirty_ticks_*"))
    assert not list(tmp_path.glob("synthetic_market_unexpected_columns_*"))


def test_each_seed_writes_different_prices(tmp_path: Path) -> None:
    listing = _listing()
    write_listings([listing], _options(tmp_path, date(2024, 1, 2), seed=1))
    write_listings([listing], _options(tmp_path, date(2024, 1, 2), seed=2))
    files = sorted(tmp_path.glob("synthetic_market_clean_*.csv"))

    assert len(files) == 2
    first = _closes(files[0])
    second = _closes(files[1])
    assert first[0][0] == second[0][0]
    assert first[0][1] != second[0][1]


@pytest.mark.django_db
def test_prepare_attaches_seeded_catalog_instruments(user, generator_exchanges: None) -> None:
    call_command("seed_instruments", count=2)
    plan = prepare_portfolio_generation(_owner(user), "Core book", 2, None)

    expected = [(row["exchange"], row["symbol"]) for row in canonical_instruments(2)]
    assert [(item.exchange, item.symbol) for item in plan.listings] == expected
    assert PortfolioInstrument.objects.filter(portfolio__owner=user).count() == 2


def test_omitted_range_is_one_quarter() -> None:
    start = date(2024, 1, 2)
    resolved, days = resolve_window(start, None, None, None)

    assert resolved == start
    assert days == count_weekdays(start, shift_months(start, 3))
    assert shift_months(start, 3) == date(2024, 4, 2)


def test_explicit_range_counts_weekdays_inclusive() -> None:
    start, days = resolve_window(date(2024, 1, 2), date(2024, 1, 2), date(2024, 1, 8), None)

    assert start == date(2024, 1, 2)
    assert days == 5


def test_end_only_range_opens_one_quarter_earlier() -> None:
    start, days = resolve_window(date(2024, 1, 2), None, date(2024, 6, 28), None)

    assert start == date(2024, 3, 28)
    assert days == count_weekdays(date(2024, 3, 28), date(2024, 6, 28))


def test_range_does_not_move_before_stored_floor() -> None:
    start, _days = resolve_window(date(2024, 5, 1), None, date(2024, 6, 2), None)

    assert start == date(2024, 5, 1)


def test_end_before_start_is_rejected() -> None:
    with pytest.raises(ValueError, match="before start"):
        resolve_window(date(2024, 1, 2), date(2024, 4, 2), date(2024, 1, 2), None)


def test_days_and_end_date_cannot_both_be_set() -> None:
    with pytest.raises(ValueError, match="either --days or --end-date"):
        resolve_window(date(2024, 1, 2), date(2024, 1, 2), date(2024, 1, 31), 10)


def test_next_run_starts_after_generated_files(tmp_path: Path) -> None:
    write_listings([_listing()], _options(tmp_path, date(2024, 1, 2), seed=7))

    assert generation_start(date(2024, 1, 2), None, tmp_path, {"ACME"}) == date(2024, 1, 4)
    with pytest.raises(ValueError, match="overlaps"):
        generation_start(date(2024, 1, 2), date(2024, 1, 3), tmp_path, {"ACME"})
