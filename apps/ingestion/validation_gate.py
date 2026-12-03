"""Hold user-owned files until approved validation rules exist in MySQL."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass

from django.contrib.auth.models import User
from django.db import transaction
from django.utils import timezone

from apps.ingestion.compiled_rules import CompiledRule, rules_from_document
from apps.ingestion.converters.types import ConversionManifest
from apps.ingestion.models import Ingestion, IngestionBatch, IngestionState
from apps.ingestion.services import _record_transition, _schedule_dispatch
from apps.ingestion.user_services import IngestionRequestError
from apps.validation_rules.models import (
    UserValidationConfiguration,
    ValidationConfigurationStatus,
    ValidationConfigurationVersion,
)
from apps.validation_rules.schema import ASSET_TYPE_DATA_TYPES, asset_type_for_data_type
from apps.validation_rules.selectors import (
    approved_configuration_ids,
    latest_approved_for_configuration,
    sole_approved_version,
)
from apps.validation_rules.validators import validate_compiled_config

logger = logging.getLogger("apps.ingestion.validation_gate")

_APPROVED_REQUIRED = (
    "Approve a validation configuration and store its compiled rules before inserting rows."
)


@dataclass(frozen=True)
class CommitQueueResult:
    """Staged ingestions queued for insert, and asset types still waiting."""

    queued: tuple[Ingestion, ...]
    waiting_asset_types: tuple[str, ...]


def resolve_approved_version(ingestion: Ingestion) -> ValidationConfigurationVersion | None:
    """Return the pinned approved version, or the user's latest stored context."""

    pinned = ingestion.applied_validation_version
    if _is_stored_context(pinned):
        return pinned
    owner = ingestion.owner
    asset_type = asset_type_for_data_type(ingestion.data_type)
    if owner is None or asset_type is None:
        return None
    return sole_approved_version(owner, asset_type)


def load_compiled_rules(version: ValidationConfigurationVersion) -> tuple[CompiledRule, ...]:
    """Validate the stored MySQL document and return its executable rules."""

    document = validate_compiled_config(version.compiled_config, version.configuration.asset_type)
    return rules_from_document(document)


def pin_approved_version(ingestion: Ingestion, version: ValidationConfigurationVersion) -> None:
    """Remember which stored rule document a later insert must use."""

    current = ingestion.applied_validation_version
    if current is not None and current.pk == version.pk:
        return
    Ingestion.objects.filter(pk=ingestion.pk).update(
        applied_validation_version=version,
        updated_at=timezone.now(),
    )
    ingestion.applied_validation_version = version


def hold_for_validation(ingestion: Ingestion, manifest: ConversionManifest) -> str:
    """Keep staged chunks and skip market-data inserts until rules are approved."""

    with transaction.atomic():
        locked = Ingestion.objects.select_for_update().get(pk=ingestion.pk)
        previous = locked.state
        locked.state = IngestionState.AWAITING_VALIDATION
        locked.finished_at = None
        locked.error_summary = ""
        fields = ["state", "finished_at", "error_summary", "updated_at"]
        if not IngestionBatch.objects.filter(ingestion=locked).exists():
            locked.rows_read = manifest.total_rows
            locked.chunks_processed = manifest.total_chunks
            fields.extend(["rows_read", "chunks_processed"])
        locked.save(update_fields=fields)
        _record_transition(
            locked,
            from_state=previous,
            to_state=IngestionState.AWAITING_VALIDATION,
            reason="awaiting_approved_validation_rules",
            metadata={"total_chunks": manifest.total_chunks, "total_rows": manifest.total_rows},
        )
    logger.info(
        "Ingestion staged until approved validation rules are stored.",
        extra={"ingestion_id": str(ingestion.pk), "data_type": ingestion.data_type},
    )
    return IngestionState.AWAITING_VALIDATION


def queue_validation_commits(user: User, asset_type: str) -> CommitQueueResult:
    """Queue one asset type when that user has exactly one approved configuration."""

    if len(approved_configuration_ids(user, asset_type)) > 1:
        raise _choice_required()
    version = _required_version(user, asset_type)
    queued = _queue_waiting(user, asset_type, version)
    return CommitQueueResult(queued, ())


def queue_configuration_commits(user: User, configuration_id: uuid.UUID) -> CommitQueueResult:
    """Queue staged files with one chosen approved configuration."""

    configuration = UserValidationConfiguration.objects.filter(
        user=user, pk=configuration_id
    ).first()
    if configuration is None:
        raise _configuration_missing()
    version = latest_approved_for_configuration(user, configuration_id)
    if version is None:
        raise _rules_required()
    queued = _queue_waiting(user, configuration.asset_type, version)
    return CommitQueueResult(queued, ())


def queue_ready_asset_types(user: User) -> CommitQueueResult:
    """Queue staged asset types that have exactly one approved configuration."""

    queued: list[Ingestion] = []
    waiting: list[str] = []
    for asset_type in ("ohlcv", "tick"):
        if not _owner_is_waiting(user, asset_type):
            continue
        if len(approved_configuration_ids(user, asset_type)) > 1:
            waiting.append(asset_type)
            continue
        version = sole_approved_version(user, asset_type)
        if version is None:
            waiting.append(asset_type)
            continue
        queued.extend(_queue_waiting(user, asset_type, version))
    if not queued and waiting:
        raise _unresolved(user, waiting)
    return CommitQueueResult(tuple(queued), tuple(waiting))


def applied_rules_summary(version: ValidationConfigurationVersion) -> dict[str, object]:
    """Shape the stored rule context for an ingestion read response."""

    document = version.compiled_config
    asset_type = ""
    rules_count = 0
    if isinstance(document, dict):
        raw_asset = document.get("asset_type")
        raw_rules = document.get("rules")
        if isinstance(raw_asset, str):
            asset_type = raw_asset
        if isinstance(raw_rules, list):
            rules_count = len(raw_rules)
    return {
        "configuration_id": version.configuration.pk,
        "asset_type": asset_type,
        "version": version.version,
        "status": version.status,
        "rules_count": rules_count,
    }


def _is_stored_context(version: ValidationConfigurationVersion | None) -> bool:
    if version is None or not isinstance(version.compiled_config, dict):
        return False
    approved = version.status == ValidationConfigurationStatus.APPROVED
    return approved and bool(version.compiled_config)


def _required_version(user: User, asset_type: str) -> ValidationConfigurationVersion:
    version = sole_approved_version(user, asset_type)
    if version is None:
        raise _rules_required()
    return version


def _rules_required() -> IngestionRequestError:
    return IngestionRequestError(
        "Approved validation rules are required",
        {"asset_type": [_APPROVED_REQUIRED]},
        status_code=409,
    )


def _choice_required() -> IngestionRequestError:
    return IngestionRequestError(
        "Choose one validation configuration",
        {"configuration_id": ["More than one approved configuration exists for this asset type."]},
        status_code=409,
    )


def _configuration_missing() -> IngestionRequestError:
    return IngestionRequestError(
        "Validation configuration not found",
        {"configuration_id": ["Not found."]},
        status_code=404,
    )


def _unresolved(user: User, waiting: list[str]) -> IngestionRequestError:
    for asset_type in waiting:
        if len(approved_configuration_ids(user, asset_type)) > 1:
            return _choice_required()
    return _rules_required()


def _owner_is_waiting(user: User, asset_type: str) -> bool:
    return Ingestion.objects.filter(
        owner=user,
        state=IngestionState.AWAITING_VALIDATION,
        data_type=ASSET_TYPE_DATA_TYPES[asset_type],
    ).exists()


def _queue_waiting(
    user: User,
    asset_type: str,
    version: ValidationConfigurationVersion,
) -> tuple[Ingestion, ...]:
    data_type = ASSET_TYPE_DATA_TYPES[asset_type]
    with transaction.atomic():
        waiting = list(
            Ingestion.objects.select_for_update()
            .filter(owner=user, state=IngestionState.AWAITING_VALIDATION, data_type=data_type)
            .order_by("created_at", "id")
        )
        queued_ids = [str(ingestion.pk) for ingestion in waiting]
        for ingestion in waiting:
            _mark_queued(ingestion, version)
    if not queued_ids:
        return ()
    refreshed = Ingestion.objects.filter(pk__in=queued_ids).select_related(
        "rule",
        "applied_validation_version",
        "applied_validation_version__configuration",
    )
    return tuple(refreshed.order_by("created_at", "id"))


def _mark_queued(ingestion: Ingestion, version: ValidationConfigurationVersion) -> Ingestion:
    previous = ingestion.state
    ingestion.state = IngestionState.QUEUED
    ingestion.applied_validation_version = version
    ingestion.celery_task_id = ""
    ingestion.finished_at = None
    ingestion.error_summary = ""
    ingestion.save(
        update_fields=[
            "state",
            "applied_validation_version",
            "celery_task_id",
            "finished_at",
            "error_summary",
            "updated_at",
        ]
    )
    _record_transition(
        ingestion,
        from_state=previous,
        to_state=IngestionState.QUEUED,
        reason="approved_validation_context",
        metadata={"validation_version_id": str(version.pk), "version": version.version},
    )
    _schedule_dispatch(ingestion, enabled=True)
    return ingestion
