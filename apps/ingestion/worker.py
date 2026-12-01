"""Celery worker orchestration for one ingestion UUID."""

from __future__ import annotations

import logging

from django.conf import settings
from django.db import OperationalError
from django.db.utils import InterfaceError

from apps.ingestion.claim import claim_ingestion
from apps.ingestion.compiled_rules import CompiledRule, apply_compiled_rules
from apps.ingestion.converters.types import (
    ConversionError,
    ConversionManifest,
    FormatMismatchError,
    UnsupportedFileFormatError,
)
from apps.ingestion.finalize import (
    audit_processing_started,
    finalize_ingestion,
    handle_ingestion_failure,
    handle_retries_exhausted,
    mark_retrying,
)
from apps.ingestion.manifest_load import load_completed_manifest
from apps.ingestion.models import Ingestion
from apps.ingestion.pipeline import iter_processed_chunks, stage_ingestion
from apps.ingestion.processing import (
    persist_conversion_rejections,
    persist_empty_file_batch,
    persist_processed_chunk,
)
from apps.ingestion.validation_gate import (
    hold_for_validation,
    load_compiled_rules,
    pin_approved_version,
    resolve_approved_version,
)
from apps.validation_rules.schema import asset_type_for_data_type

logger = logging.getLogger("apps.ingestion.worker")

_TRANSIENT = (OperationalError, InterfaceError, ConnectionError, TimeoutError, OSError)
_PERMANENT = (
    ConversionError,
    FormatMismatchError,
    UnsupportedFileFormatError,
    FileNotFoundError,
    ValueError,
)


def _reuse_or_stage(ingestion: Ingestion) -> ConversionManifest:
    existing = load_completed_manifest(ingestion)
    if existing is not None:
        return existing
    return stage_ingestion(ingestion)


def _process_chunks(ingestion: Ingestion, rules: tuple[CompiledRule, ...]) -> None:
    asset_type = asset_type_for_data_type(ingestion.data_type) or ""
    batch_number = 1
    for chunk in iter_processed_chunks(ingestion):
        prepared = apply_compiled_rules(chunk, rules, asset_type)
        persist_processed_chunk(ingestion, batch_number, prepared)
        batch_number += 1


def _persist_manifest(
    ingestion: Ingestion,
    manifest: ConversionManifest,
    rules: tuple[CompiledRule, ...],
) -> None:
    persist_conversion_rejections(ingestion, list(manifest.rejections))
    if manifest.total_chunks == 0:
        persist_empty_file_batch(ingestion, manifest)
        return
    _process_chunks(ingestion, rules)


def _execute_owned(ingestion: Ingestion, manifest: ConversionManifest) -> str:
    version = resolve_approved_version(ingestion)
    if version is None:
        return hold_for_validation(ingestion, manifest)
    pin_approved_version(ingestion, version)
    _persist_manifest(ingestion, manifest, load_compiled_rules(version))
    return finalize_ingestion(ingestion).state


def _execute_claimed(ingestion: Ingestion) -> str:
    manifest = _reuse_or_stage(ingestion)
    if ingestion.owner is None:
        _persist_manifest(ingestion, manifest, ())
        return finalize_ingestion(ingestion).state
    return _execute_owned(ingestion, manifest)


def _current_state(ingestion: Ingestion) -> str:
    return str(Ingestion.objects.values_list("state", flat=True).get(pk=ingestion.pk))


def _run_claimed(ingestion: Ingestion) -> str:
    audit_processing_started(ingestion)
    try:
        return _execute_claimed(ingestion)
    except _PERMANENT as exc:
        handle_ingestion_failure(ingestion, exc)
        return _current_state(ingestion)
    except _TRANSIENT as exc:
        mark_retrying(ingestion, exc)
        raise
    except Exception as exc:
        handle_ingestion_failure(ingestion, exc)
        return _current_state(ingestion)


def run_ingestion_worker(ingestion_id: str, *, task_id: str = "") -> str | None:
    """Claim, stage, and insert rows once required validation rules are stored."""

    ingestion = claim_ingestion(ingestion_id, task_id=task_id)
    if ingestion is None:
        return None
    return _run_claimed(ingestion)


def handle_worker_retry_exhausted(ingestion_id: str, exc: BaseException) -> None:
    ingestion = Ingestion.objects.filter(pk=ingestion_id).first()
    if ingestion is None:
        return
    handle_retries_exhausted(ingestion, exc)


def max_task_retries() -> int:
    return max(0, int(settings.INGESTION_TASK_MAX_RETRIES))
