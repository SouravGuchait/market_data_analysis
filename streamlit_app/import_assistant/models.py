"""Typed state for the import and validation-rule assistant."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, Protocol

Phase = Literal[
    "importing",
    "polling_ingestion",
    "fetching_rules",
    "review",
    "needs_edit",
    "saving",
    "polling_apply",
    "results",
    "rejected",
    "blocked",
]

AUTOMATIC_PHASES = frozenset(
    {"importing", "polling_ingestion", "fetching_rules", "saving", "polling_apply"}
)
IN_PROGRESS = frozenset({"discovered", "queued", "processing", "retrying"})
BLOCKING_STATUSES = frozenset({"ambiguous", "unsupported", "invalid_schema", "failed"})
ASSET_ORDER = ("ohlcv", "tick")
DATA_TYPE_ASSET = {"DAILY_OHLCV": "ohlcv", "TICK_DATA": "tick"}
MAX_POLLS = 120

IMPORTING_TEXT = "Importing & staging your files..."
FETCHING_TEXT = "Fetching & checking validation rules..."
SAVING_TEXT = "Saving rules..."
REUSE_TEXT = "Reusing your approved validation rules..."


class GatewayError(Exception):
    """A Django or FastAPI call failed. The message is safe to show in chat."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True)
class ImportRequest:
    storage_backends: tuple[str, ...]
    storage_prefix: str


@dataclass(frozen=True)
class ValidationRulesSummary:
    configuration_id: str
    asset_type: str
    version: int
    status: str
    rules_count: int


@dataclass(frozen=True)
class IngestionSnapshot:
    ingestion_id: str
    filename: str
    data_type: str
    status: str
    accepted_rows: int
    rejected_rows: int
    validation_rules: ValidationRulesSummary | None


@dataclass(frozen=True)
class OwnedConfiguration:
    configuration_id: str
    asset_type: str
    name: str = ""
    status: str = ""


@dataclass(frozen=True)
class CompiledRuleRow:
    rule_id: str
    column: str
    operator: str
    severity: str
    message: str
    value: str | int | float | None = None
    compare_column: str = ""
    values: tuple[str | int | float, ...] = ()


@dataclass(frozen=True)
class CompiledDocument:
    schema_version: int
    asset_type: str
    rules: tuple[CompiledRuleRow, ...]


@dataclass(frozen=True)
class InterpretOutcome:
    configuration_id: str
    asset_type: str
    status: str
    is_new_rule: bool
    prompt_message: str
    compiled_config: CompiledDocument | None
    issues: tuple[str, ...]


@dataclass(frozen=True)
class ContextOutcome:
    status: str


@dataclass(frozen=True)
class ChatLine:
    kind: Literal["text", "loading", "error", "schema"]
    text: str
    rules: tuple[CompiledRuleRow, ...] = ()


@dataclass(frozen=True)
class PendingReview:
    configuration_id: str
    asset_type: str
    prompt_message: str
    document: CompiledDocument


@dataclass(frozen=True)
class ReadyApply:
    configuration_id: str
    asset_type: str


@dataclass(frozen=True)
class EditTarget:
    configuration_id: str
    asset_type: str
    issues: tuple[str, ...]


@dataclass(frozen=True)
class AssistantState:
    phase: Phase
    request: ImportRequest
    tracked_ids: tuple[str, ...] = ()
    messages: tuple[ChatLine, ...] = ()
    reviews: tuple[PendingReview, ...] = ()
    ready: tuple[ReadyApply, ...] = ()
    pending_types: tuple[str, ...] = ()
    files: tuple[IngestionSnapshot, ...] = ()
    edit: EditTarget | None = None
    poll_ticks: int = 0


@dataclass(frozen=True)
class ResultRow:
    file: str
    status: str
    validation_rules: str
    inserted_rows: int
    rejected_rows: int


class DjangoPort(Protocol):
    """Owner-scoped Django calls. Implementations must not log JWTs."""

    def import_files(self, request: ImportRequest) -> tuple[str, ...]: ...

    def list_ingestions(self) -> tuple[IngestionSnapshot, ...]: ...

    def list_configurations(self) -> tuple[OwnedConfiguration, ...]: ...

    def save_compiled(self, configuration_id: str, document: CompiledDocument) -> None: ...

    def approve(self, configuration_id: str) -> None: ...

    def reject(self, configuration_id: str) -> None: ...

    def modify(self, configuration_id: str, description: str) -> None: ...

    def apply(self, configuration_id: str) -> None: ...


class AiPort(Protocol):
    """FastAPI interpret and Pinecone context. Bodies stay free of market rows."""

    def interpret(self, configuration_id: str) -> InterpretOutcome: ...

    def sync_context(self, configuration_id: str) -> ContextOutcome: ...


def asset_label(asset_type: str) -> str:
    if asset_type == "ohlcv":
        return "OHLCV"
    if asset_type == "tick":
        return "Tick"
    return asset_type


def new_rule_prompt(label: str) -> str:
    return (
        "Found new rules — I have interpreted them for your "
        f"{label} files. Is this the rule schema you intended?"
    )


def document_payload(document: CompiledDocument) -> dict[str, object]:
    return {
        "schema_version": document.schema_version,
        "asset_type": document.asset_type,
        "rules": [_rule_payload(rule) for rule in document.rules],
    }


def _rule_payload(rule: CompiledRuleRow) -> Mapping[str, object]:
    payload: dict[str, object] = {
        "rule_id": rule.rule_id,
        "column": rule.column,
        "operator": rule.operator,
        "severity": rule.severity,
        "message": rule.message,
    }
    if rule.operator == "in_set":
        payload["values"] = list(rule.values)
        return payload
    if rule.compare_column:
        payload["compare_column"] = rule.compare_column
        return payload
    if rule.value is not None:
        payload["value"] = rule.value
    return payload
