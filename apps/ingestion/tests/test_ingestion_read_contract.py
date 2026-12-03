"""Ingestion read contract used by the import assistant."""

from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.urls import reverse
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.test import APIClient

from apps.ingestion.models import DataType, Ingestion, IngestionRule, IngestionState, StorageBackend
from apps.ingestion.tests.conftest import store_approved_rules
from apps.validation_rules.models import ValidationConfigurationVersion

pytestmark = pytest.mark.django_db

_VOLUME_RULE = {
    "rule_id": "positive_volume",
    "column": "volume",
    "operator": "greater_than",
    "value": 0,
    "severity": "error",
    "message": "Volume must be positive.",
}


@pytest.fixture
def user() -> User:
    return User.objects.create_user(username="alice", email="alice@example.com", password="pass")


@pytest.fixture
def auth_client(user: User) -> APIClient:
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def test_ingestion_list_returns_filename_status_rule_name_and_validation_rules(
    auth_client: APIClient,
    user: User,
    rule: IngestionRule,
) -> None:
    rule.name = "Daily bars"
    rule.data_type = DataType.DAILY_OHLCV
    rule.save(update_fields=["name", "data_type", "updated_at"])
    version = store_approved_rules(user, "ohlcv", [_VOLUME_RULE])
    _ingestion(rule, user, "prices.csv", version)
    _ingestion(rule, user, "raw.csv", None)

    response = _response(auth_client.get(reverse("ingestion-list")))

    assert response.status_code == 200
    rows = _rows(response.data)
    priced = _by_filename(rows, "prices.csv")
    raw = _by_filename(rows, "raw.csv")
    rule_body = priced["rule"]
    validation = priced["validation_rules"]
    assert isinstance(rule_body, dict)
    assert isinstance(validation, dict)
    assert priced["filename"] == "prices.csv"
    assert priced["status"] == "awaiting_validation"
    assert rule_body["name"] == "Daily bars"
    assert validation["asset_type"] == "ohlcv"
    assert validation["version"] == 1
    assert validation["status"] == "approved"
    assert validation["rules_count"] == 1
    assert raw["validation_rules"] is None


def _ingestion(
    rule: IngestionRule,
    owner: User,
    filename: str,
    version: ValidationConfigurationVersion | None,
) -> None:
    Ingestion.objects.create(
        rule=rule,
        owner=owner,
        storage_backend=StorageBackend.LOCAL,
        object_key=filename,
        file_name=filename,
        file_size_bytes=32,
        file_modified_at=timezone.now(),
        content_hash=f"{filename}-hash".ljust(64, "a")[:64],
        data_type=DataType.DAILY_OHLCV,
        state=IngestionState.AWAITING_VALIDATION,
        applied_validation_version=version,
    )


def _response(response: object) -> Response:
    if not isinstance(response, Response):
        raise AssertionError("Expected a DRF response.")
    return response


def _rows(payload: object) -> list[dict[str, object]]:
    assert isinstance(payload, dict)
    data = payload.get("data")
    assert isinstance(data, dict)
    results = data.get("results")
    assert isinstance(results, list)
    rows: list[dict[str, object]] = []
    for item in results:
        assert isinstance(item, dict)
        rows.append({str(key): value for key, value in item.items()})
    return rows


def _by_filename(rows: list[dict[str, object]], filename: str) -> dict[str, object]:
    for row in rows:
        if row.get("filename") == filename:
            return row
    raise AssertionError(f"missing {filename}")
