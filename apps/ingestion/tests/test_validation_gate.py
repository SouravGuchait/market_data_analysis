"""Authenticated ingestion waits for approved validation rules stored in MySQL."""

from __future__ import annotations

from pathlib import Path

import pytest
from django.contrib.auth.models import User
from django.urls import reverse
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.test import APIClient

from apps.exchanges.models import Exchange
from apps.ingestion.models import DataType, Ingestion, IngestionState, RejectedRow, StorageBackend
from apps.ingestion.staging import list_chunk_paths, staging_dir_for
from apps.ingestion.tests.conftest import store_approved_rules
from apps.ingestion.worker import run_ingestion_worker
from apps.instruments.models import Instrument
from apps.market_data.models import DailyOHLCV, Trade
from apps.validation_rules.models import ValidationConfigurationStatus

pytestmark = pytest.mark.django_db

DAILY_HEADER = (
    "exchange,symbol,name,asset_class,currency,date,timestamp,"
    "open,high,low,close,adjusted_close,volume\n"
)
TICK_HEADER = "exchange,symbol,timestamp,price,size,trade_id,side\n"
_VOLUME_RULE = {
    "rule_id": "positive_volume",
    "column": "volume",
    "operator": "greater_than",
    "value": 0,
    "severity": "error",
    "message": "Volume must be positive.",
}
_PRICE_RULE = {
    "rule_id": "positive_price",
    "column": "price",
    "operator": "greater_than",
    "value": 0,
    "severity": "error",
    "message": "Price must be positive.",
}


@pytest.fixture
def instrument(db) -> Instrument:
    exchange = Exchange.objects.create(
        code="XNYS",
        name="NYSE",
        timezone="America/New_York",
        is_active=True,
    )
    return Instrument.objects.create(
        exchange=exchange,
        symbol="ACME",
        name="Acme Industrial",
        asset_class="equity",
        currency="USD",
        is_active=True,
    )


def _owner(name: str) -> User:
    return User.objects.create_user(username=name, password="pass-word-123")


def _queued(rule, path: Path, owner: User, data_type: str) -> Ingestion:
    rule.data_type = data_type
    rule.save(update_fields=["data_type", "updated_at"])
    return Ingestion.objects.create(
        rule=rule,
        owner=owner,
        storage_backend=StorageBackend.LOCAL,
        object_key=path.name,
        file_name=path.name,
        file_size_bytes=path.stat().st_size,
        file_modified_at=timezone.now(),
        content_hash="b" * 64,
        data_type=data_type,
        chunk_size=10,
        state=IngestionState.QUEUED,
    )


def _daily(inbox: Path, write_file, name: str, rows: str) -> Path:
    return write_file(inbox, name, DAILY_HEADER + rows)


def _api(response: object) -> Response:
    if not isinstance(response, Response):
        raise AssertionError("Expected a DRF response.")
    return response


def _data(response: Response) -> dict[str, object]:
    body = response.data
    if not isinstance(body, dict):
        raise AssertionError("Expected a JSON object.")
    data = body.get("data")
    if not isinstance(data, dict):
        raise AssertionError("Expected response data.")
    return {str(key): value for key, value in data.items()}


def _good_daily_row(volume: int) -> str:
    return (
        f"XNYS,ACME,Acme,equity,USD,2024-01-02,2024-01-02T16:00:00-05:00,10,12,9,11,11,{volume}\n"
    )


def _finish_queued_worker(ingestion_id: object) -> None:
    """Process a row that a real broker only queued.

    Eager Celery runs the task inside ``on_commit``. Integration tests publish
    to RabbitMQ and leave the row queued until a worker claims it.
    """

    if not Ingestion.objects.filter(pk=ingestion_id, state=IngestionState.QUEUED).exists():
        return
    run_ingestion_worker(str(ingestion_id), task_id="apply-worker")


def test_owned_file_stays_staged_until_rules_are_approved(
    rule,
    inbox: Path,
    write_file,
    instrument: Instrument,
) -> None:
    _ = instrument
    owner = _owner("waiting-user")
    path = _daily(inbox, write_file, "waiting.csv", _good_daily_row(1000))
    ingestion = _queued(rule, path, owner, DataType.DAILY_OHLCV)

    state = run_ingestion_worker(str(ingestion.pk), task_id="task-hold")

    ingestion.refresh_from_db()
    assert state == IngestionState.AWAITING_VALIDATION
    assert ingestion.applied_validation_version is None
    assert ingestion.chunks_processed == 1
    assert DailyOHLCV.objects.count() == 0
    assert list_chunk_paths(staging_dir_for(ingestion))


def test_draft_rules_do_not_release_staged_rows(
    rule,
    inbox: Path,
    write_file,
    instrument: Instrument,
) -> None:
    _ = instrument
    owner = _owner("draft-user")
    store_approved_rules(
        owner,
        "ohlcv",
        [_VOLUME_RULE],
        status=ValidationConfigurationStatus.DRAFT,
    )
    path = _daily(inbox, write_file, "draft.csv", _good_daily_row(1000))
    ingestion = _queued(rule, path, owner, DataType.DAILY_OHLCV)

    state = run_ingestion_worker(str(ingestion.pk), task_id="task-draft")

    assert state == IngestionState.AWAITING_VALIDATION
    assert DailyOHLCV.objects.count() == 0


def test_approved_rules_insert_surviving_rows_and_delete_staging(
    rule,
    inbox: Path,
    write_file,
    instrument: Instrument,
) -> None:
    owner = _owner("ready-user")
    store_approved_rules(owner, "ohlcv", [_VOLUME_RULE])
    path = _daily(
        inbox,
        write_file,
        "ready.csv",
        _good_daily_row(1000) + _good_daily_row(0).replace("2024-01-02", "2024-01-03"),
    )
    ingestion = _queued(rule, path, owner, DataType.DAILY_OHLCV)

    state = run_ingestion_worker(str(ingestion.pk), task_id="task-ready")

    ingestion.refresh_from_db()
    assert state == IngestionState.PARTIAL_SUCCESS
    assert ingestion.applied_validation_version is not None
    assert DailyOHLCV.objects.filter(instrument=instrument).count() == 1
    assert RejectedRow.objects.filter(ingestion=ingestion, reason_code="positive_volume").exists()
    assert not staging_dir_for(ingestion).exists()


def test_apply_commits_only_the_asset_type_with_stored_rules(
    rule,
    inbox: Path,
    write_file,
    instrument: Instrument,
    django_capture_on_commit_callbacks,
) -> None:
    _ = instrument
    owner = _owner("both-user")
    other = _owner("other-user")
    daily = _queued(
        rule,
        _daily(inbox, write_file, "both_daily.csv", _good_daily_row(1000)),
        owner,
        DataType.DAILY_OHLCV,
    )
    tick_path = write_file(
        inbox,
        "both_ticks.csv",
        TICK_HEADER + "XNYS,ACME,2024-01-02T15:30:00-05:00,10.5,100,T1,buy\n",
    )
    tick = _queued(rule, tick_path, owner, DataType.TICK_DATA)
    run_ingestion_worker(str(daily.pk), task_id="hold-daily")
    run_ingestion_worker(str(tick.pk), task_id="hold-tick")
    client = APIClient()
    client.force_authenticate(user=owner)
    other_client = APIClient()
    other_client.force_authenticate(user=other)

    blocked = _api(
        other_client.post(reverse("ingestion-apply"), {"asset_type": "ohlcv"}, format="json")
    )
    assert blocked.status_code == 409
    assert DailyOHLCV.objects.count() == 0

    store_approved_rules(other, "ohlcv", [_VOLUME_RULE])
    foreign = _api(
        other_client.post(reverse("ingestion-apply"), {"asset_type": "ohlcv"}, format="json")
    )
    assert foreign.status_code == 200
    assert _data(foreign)["queued"] == []
    daily.refresh_from_db()
    assert daily.state == IngestionState.AWAITING_VALIDATION

    missing = _api(client.post(reverse("ingestion-apply"), {}, format="json"))
    assert missing.status_code == 409

    store_approved_rules(owner, "ohlcv", [_VOLUME_RULE])
    with django_capture_on_commit_callbacks(execute=True):
        applied = _api(client.post(reverse("ingestion-apply"), {}, format="json"))
    _finish_queued_worker(daily.pk)

    assert applied.status_code == 200
    body = _data(applied)
    queued = body["queued"]
    assert isinstance(queued, list) and queued
    first = queued[0]
    assert isinstance(first, dict)
    rules = first["validation_rules"]
    assert isinstance(rules, dict)
    assert body["waiting_asset_types"] == ["tick"]
    assert rules["asset_type"] == "ohlcv"
    assert rules["rules_count"] == 1
    daily.refresh_from_db()
    tick.refresh_from_db()
    assert daily.state == IngestionState.SUCCESS
    assert tick.state == IngestionState.AWAITING_VALIDATION
    assert DailyOHLCV.objects.filter(instrument=instrument).count() == 1
    assert Trade.objects.count() == 0
    assert not staging_dir_for(daily).exists()
    assert list_chunk_paths(staging_dir_for(tick))

    store_approved_rules(owner, "tick", [_PRICE_RULE])
    with django_capture_on_commit_callbacks(execute=True):
        tick_apply = _api(
            client.post(
                reverse("ingestion-apply"),
                {"asset_type": "tick"},
                format="json",
            )
        )
    _finish_queued_worker(tick.pk)

    assert tick_apply.status_code == 200
    tick.refresh_from_db()
    assert tick.state == IngestionState.SUCCESS
    assert Trade.objects.filter(instrument=instrument).count() == 1
    assert not staging_dir_for(tick).exists()


def test_two_approved_tick_sets_insert_only_the_chosen_one(
    rule,
    inbox: Path,
    write_file,
    instrument: Instrument,
    django_capture_on_commit_callbacks,
) -> None:
    owner = _owner("chooser")
    path = write_file(
        inbox,
        "choice_ticks.csv",
        TICK_HEADER + "XNYS,ACME,2024-01-02T15:30:00-05:00,10.5,100,T1,buy\n",
    )
    ingestion = _queued(rule, path, owner, DataType.TICK_DATA)
    loose = store_approved_rules(owner, "tick", [_PRICE_RULE], name="Loose ticks")
    store_approved_rules(
        owner,
        "tick",
        [
            {
                "rule_id": "side_buy_or_sell",
                "column": "side",
                "operator": "in_set",
                "values": ["buy", "sell"],
                "severity": "error",
                "message": "side must be buy or sell",
            }
        ],
        name="Side ticks",
    )
    held = run_ingestion_worker(str(ingestion.pk), task_id="hold-choice")
    assert held == IngestionState.AWAITING_VALIDATION
    assert Trade.objects.count() == 0

    client = APIClient()
    client.force_authenticate(user=owner)
    ambiguous = _api(client.post(reverse("ingestion-apply"), {"asset_type": "tick"}, format="json"))
    assert ambiguous.status_code == 409

    with django_capture_on_commit_callbacks(execute=True):
        chosen = _api(
            client.post(
                reverse("ingestion-apply"),
                {"configuration_id": str(loose.configuration.pk)},
                format="json",
            )
        )
    _finish_queued_worker(ingestion.pk)

    assert chosen.status_code == 200
    ingestion.refresh_from_db()
    assert ingestion.state == IngestionState.SUCCESS
    applied = ingestion.applied_validation_version
    assert applied is not None
    assert applied.pk == loose.pk
    assert Trade.objects.filter(instrument=instrument).count() == 1
