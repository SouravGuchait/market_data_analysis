"""Prepare portfolio instruments for a named portfolio.

Instruments are shared master data. Ownership stays on the portfolio row.
The file generator selects that row by name and does not authenticate.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from django.contrib.auth.base_user import AbstractBaseUser
from django.db.models import Max

from apps.exchanges.models import Exchange
from apps.instruments.models import Instrument
from apps.market_data.models import DailyOHLCV, Trade
from apps.portfolios.models import Portfolio, PortfolioInstrument
from apps.portfolios.services import add_portfolio_instrument, create_portfolio
from scripts.generate_market_data import (
    ASSET_CLASSES,
    CURRENCIES,
    EXCHANGES,
    SYMBOL_POOL,
    canonical_instruments,
    next_weekday_after,
)

DEFAULT_START = date(2024, 1, 2)
_MAX_SYMBOL_ATTEMPTS = 10_000


class PortfolioGenerationError(Exception):
    """The portfolio fixture could not be prepared."""


class MissingExchange(PortfolioGenerationError):
    """An exchange required by the generator catalog is not in the database."""

    def __init__(self, code: str) -> None:
        super().__init__(f"Exchange {code} is not seeded. Run seed_exchanges first.")


class OverlappingStart(PortfolioGenerationError):
    """The requested start date still collides with stored market data."""

    def __init__(self, requested: date, earliest: date) -> None:
        super().__init__(
            f"Start date {requested.isoformat()} overlaps stored market data. "
            f"Use {earliest.isoformat()} or omit --start-date."
        )


@dataclass(frozen=True)
class OwnedListing:
    """Generator descriptor for one instrument on the user's portfolio."""

    exchange: str
    exchange_name: str
    timezone: str
    symbol: str
    name: str
    asset_class: str
    currency: str


@dataclass(frozen=True)
class PortfolioGenerationPlan:
    """Instruments to generate, and the first date that does not overlap storage."""

    username: str
    portfolio_id: str
    portfolio_name: str
    listings: list[OwnedListing]
    start_date: date


@dataclass(frozen=True)
class _Spec:
    exchange_code: str
    symbol: str
    name: str
    asset_class: str
    currency: str


def listing_record(item: OwnedListing) -> dict[str, str]:
    """Return the generator columns for one owned listing."""

    return {
        "exchange": item.exchange,
        "exchange_name": item.exchange_name,
        "timezone": item.timezone,
        "symbol": item.symbol,
        "name": item.name,
        "asset_class": item.asset_class,
        "currency": item.currency,
    }


def prepare_named_portfolio(
    portfolio_name: str,
    instrument_count: int,
    requested_start: date | None,
) -> PortfolioGenerationPlan:
    """Load one portfolio by name and return its generation plan.

    The name match is case-insensitive. A missing name or two rows with the
    same name stops the run. Listings are still stored on that portfolio.
    """

    portfolio = _portfolio_by_name(portfolio_name)
    return prepare_portfolio_generation(
        portfolio.owner, portfolio.name, instrument_count, requested_start
    )


def prepare_portfolio_generation(
    owner: AbstractBaseUser,
    portfolio_name: str,
    instrument_count: int,
    requested_start: date | None,
) -> PortfolioGenerationPlan:
    """Create the portfolio if needed and return exactly `instrument_count` listings.

    `owner` is the user this run is writing for. Existing
    active memberships are reused. Missing memberships are filled with new
    listings that do not repeat an exchange and symbol pair. A smaller count
    uses the earliest memberships and leaves the extra rows in place.
    """

    if instrument_count < 1:
        raise ValueError("--instruments must be at least 1.")
    portfolio = _portfolio(owner, portfolio_name)
    instruments = _ensure_instruments(portfolio, instrument_count)
    return PortfolioGenerationPlan(
        username=owner.get_username(),
        portfolio_id=str(portfolio.pk),
        portfolio_name=portfolio.name,
        listings=[_listing(item) for item in instruments],
        start_date=_start_date(instruments, requested_start),
    )


def _portfolio_by_name(name: str) -> Portfolio:
    cleaned = name.strip()
    if not cleaned:
        raise ValueError("--portfolio name is required.")
    matches = list(Portfolio.objects.filter(name__iexact=cleaned).order_by("created_at")[:2])
    if not matches:
        raise PortfolioGenerationError(f"Portfolio {cleaned} was not found.")
    if len(matches) > 1:
        raise PortfolioGenerationError(f"Portfolio name {cleaned} matches more than one row.")
    return matches[0]


def _portfolio(owner: AbstractBaseUser, name: str) -> Portfolio:
    cleaned = name.strip()
    if not cleaned:
        raise ValueError("--portfolio name is required.")
    existing = (
        Portfolio.objects.filter(owner=owner, name__iexact=cleaned).order_by("created_at").first()
    )
    if existing is not None:
        return existing
    return create_portfolio(
        owner=owner,
        data={"name": cleaned, "description": "Synthetic holdings", "status": "active"},
    )


def _ensure_instruments(portfolio: Portfolio, count: int) -> list[Instrument]:
    current = _attached(portfolio)
    if len(current) >= count:
        return current[:count]
    seeded = _attach_seeded(portfolio, count, current)
    if len(seeded) >= count:
        return seeded
    return _fill(portfolio, count, seeded, _taken_pairs())


def _attach_seeded(portfolio: Portfolio, count: int, current: list[Instrument]) -> list[Instrument]:
    """Attach catalog instruments already loaded by seed_instruments."""

    attached = list(current)
    owned = {(item.exchange.code.upper(), item.symbol.upper()) for item in attached}
    for row in canonical_instruments(count):
        if len(attached) >= count:
            return attached
        _attach_catalog_row(portfolio, attached, owned, str(row["exchange"]), str(row["symbol"]))
    return attached


def _attach_catalog_row(
    portfolio: Portfolio,
    attached: list[Instrument],
    owned: set[tuple[str, str]],
    exchange_code: str,
    symbol: str,
) -> None:
    key = (exchange_code.upper(), symbol.upper())
    if key in owned:
        return
    instrument = _catalog_instrument(key)
    if instrument is None:
        return
    add_portfolio_instrument(portfolio, instrument=instrument, exchange=instrument.exchange)
    attached.append(instrument)
    owned.add(key)


def _catalog_instrument(key: tuple[str, str]) -> Instrument | None:
    return (
        Instrument.objects.filter(exchange__code__iexact=key[0], symbol__iexact=key[1])
        .select_related("exchange")
        .first()
    )


def _attached(portfolio: Portfolio) -> list[Instrument]:
    links = (
        PortfolioInstrument.objects.filter(portfolio=portfolio, is_active=True)
        .select_related("instrument__exchange")
        .order_by("created_at")
    )
    return [link.instrument for link in links]


def _taken_pairs() -> set[tuple[str, str]]:
    pairs = Instrument.objects.values_list("exchange__code", "symbol")
    return {(code.upper(), symbol.upper()) for code, symbol in pairs}


def _fill(
    portfolio: Portfolio,
    count: int,
    current: list[Instrument],
    taken: set[tuple[str, str]],
) -> list[Instrument]:
    created: list[Instrument] = []
    serial = len(taken)
    while len(current) + len(created) < count:
        created.append(_create_and_attach(portfolio, serial, taken))
        serial += 1
    return current + created


def _create_and_attach(
    portfolio: Portfolio, serial: int, taken: set[tuple[str, str]]
) -> Instrument:
    spec = _spec_for(serial, taken)
    exchange = _exchange(spec.exchange_code)
    instrument = Instrument.objects.create(
        exchange=exchange,
        symbol=spec.symbol,
        name=spec.name,
        asset_class=spec.asset_class,
        currency=spec.currency,
    )
    add_portfolio_instrument(portfolio, instrument=instrument, exchange=exchange)
    return instrument


def _spec_for(serial: int, taken: set[tuple[str, str]]) -> _Spec:
    base_symbol, base_name = SYMBOL_POOL[serial % len(SYMBOL_POOL)]
    code = EXCHANGES[serial % len(EXCHANGES)][0]
    symbol = _free_symbol(base_symbol, code, taken, serial // len(SYMBOL_POOL))
    taken.add((code.upper(), symbol.upper()))
    suffix = symbol.removeprefix(base_symbol)
    name = base_name if suffix == "" else f"{base_name} {suffix}"
    return _Spec(
        exchange_code=code,
        symbol=symbol,
        name=name,
        asset_class=ASSET_CLASSES[serial % len(ASSET_CLASSES)],
        currency=CURRENCIES[serial % len(CURRENCIES)],
    )


def _free_symbol(base: str, exchange: str, taken: set[tuple[str, str]], generation: int) -> str:
    suffix = generation
    for _attempt in range(_MAX_SYMBOL_ATTEMPTS):
        symbol = base if suffix == 0 else f"{base}{suffix}"
        if (exchange.upper(), symbol.upper()) not in taken:
            return symbol
        suffix += 1
    raise PortfolioGenerationError(f"No free symbol left for {base} on {exchange}.")


def _exchange(code: str) -> Exchange:
    exchange = Exchange.objects.filter(code=code).first()
    if exchange is None:
        raise MissingExchange(code)
    return exchange


def _listing(instrument: Instrument) -> OwnedListing:
    exchange = instrument.exchange
    return OwnedListing(
        exchange=exchange.code,
        exchange_name=exchange.name,
        timezone=exchange.timezone,
        symbol=instrument.symbol,
        name=instrument.name,
        asset_class=instrument.asset_class,
        currency=instrument.currency,
    )


def _start_date(instruments: list[Instrument], requested: date | None) -> date:
    earliest = _earliest_open(instruments)
    if requested is None or requested >= earliest:
        return earliest if requested is None else requested
    raise OverlappingStart(requested, earliest)


def _earliest_open(instruments: list[Instrument]) -> date:
    latest = _latest_stored(instruments)
    if latest is None:
        return DEFAULT_START
    return next_weekday_after(latest)


def _latest_stored(instruments: list[Instrument]) -> date | None:
    candle = _as_date(
        DailyOHLCV.objects.filter(instrument__in=instruments).aggregate(latest=Max("trading_date"))[
            "latest"
        ]
    )
    traded = _as_date(
        Trade.objects.filter(instrument__in=instruments).aggregate(latest=Max("event_timestamp"))[
            "latest"
        ]
    )
    return _later_date(candle, traded)


def _as_date(value: object) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return None


def _later_date(left: date | None, right: date | None) -> date | None:
    if left is None:
        return right
    if right is None or left >= right:
        return left
    return right
