"""Dashboard instrument lists stay inside the signed-in user's portfolios."""

from __future__ import annotations

from pytest import MonkeyPatch

from streamlit_app.views.helpers import owned_portfolio_instruments
from streamlit_app.views.home import _instruments_for_portfolio

CATALOG = {
    "instruments": [{"symbol": "DLTA", "exchange": {"code": "XCME"}}],
    "portfolios": [],
}


def test_home_without_portfolio_ignores_shared_catalog() -> None:
    assert _instruments_for_portfolio("access", "refresh", None) == []


def test_owned_instruments_skip_catalog_when_user_has_no_portfolio(
    monkeypatch: MonkeyPatch,
) -> None:
    def fail(*_args: object, **_kwargs: object) -> dict[str, object]:
        raise AssertionError("shared catalog must not be loaded")

    monkeypatch.setattr("streamlit_app.views.helpers.cached_bootstrap", fail)
    assert owned_portfolio_instruments("access", "refresh", CATALOG) == []


def test_owned_instruments_follow_portfolio_membership(monkeypatch: MonkeyPatch) -> None:
    def scoped(_access: str, _refresh: str, portfolio_id: str | None = None) -> dict[str, object]:
        assert portfolio_id == "portfolio-1"
        return {"instruments": [{"symbol": "ACME", "exchange": {"code": "XNYS"}}]}

    monkeypatch.setattr("streamlit_app.views.helpers.cached_bootstrap", scoped)
    boot = {
        "portfolios": [{"id": "portfolio-1", "name": "Core book"}],
        "instruments": CATALOG["instruments"],
    }
    rows = owned_portfolio_instruments("access", "refresh", boot)
    assert rows == [{"symbol": "ACME", "exchange": {"code": "XNYS"}}]
