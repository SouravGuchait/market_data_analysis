"""Stepwise import, interpretation, approval, and apply workflow."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from http import HTTPStatus

from streamlit_app.import_assistant.models import (
    ASSET_ORDER,
    AUTOMATIC_PHASES,
    BLOCKING_STATUSES,
    DATA_TYPE_ASSET,
    FETCHING_TEXT,
    IMPORTING_TEXT,
    IN_PROGRESS,
    MAX_POLLS,
    REUSE_TEXT,
    SAVING_TEXT,
    AiPort,
    AssistantState,
    ChatLine,
    CompiledDocument,
    DjangoPort,
    EditTarget,
    GatewayError,
    ImportRequest,
    IngestionSnapshot,
    InterpretOutcome,
    OwnedConfiguration,
    PendingReview,
    ReadyApply,
    asset_label,
    new_rule_prompt,
)

Step = Callable[[AssistantState, DjangoPort, AiPort], AssistantState]


def begin(request: ImportRequest) -> AssistantState:
    return AssistantState(
        phase="importing",
        request=request,
        messages=(ChatLine("loading", IMPORTING_TEXT),),
    )


def resume_awaiting_rules(ingestion_ids: tuple[str, ...]) -> AssistantState:
    """Reopen rule review for files already staged as awaiting validation."""

    return AssistantState(
        phase="polling_ingestion",
        request=ImportRequest((), ""),
        tracked_ids=ingestion_ids,
        messages=(ChatLine("loading", FETCHING_TEXT),),
    )


def advance(state: AssistantState, django: DjangoPort, ai: AiPort) -> AssistantState:
    step = _STEPS.get(state.phase)
    if step is None:
        return state
    return step(state, django, ai)


def approve_current(state: AssistantState, django: DjangoPort) -> AssistantState:
    if not state.reviews:
        return state
    return _after_approval(_store_approval(state, django))


def reject_current(state: AssistantState, django: DjangoPort) -> AssistantState:
    target = _active_configuration(state)
    if target is None:
        return state
    try:
        django.reject(target)
    except GatewayError as exc:
        return _with_error(state, exc.message)
    return _rejected(state)


def submit_revision(
    state: AssistantState,
    django: DjangoPort,
    ai: AiPort,
    description: str,
) -> AssistantState:
    target = _active_configuration(state)
    text = description.strip()
    if target is None or not text:
        return _revision_guard(state, target, text)
    try:
        django.modify(target, text)
        outcome = ai.interpret(target)
    except GatewayError as exc:
        return _with_error(state, exc.message)
    return _absorb_revision(state, target, outcome)


def _revision_guard(state: AssistantState, target: str | None, text: str) -> AssistantState:
    if target is None or text:
        return state
    return _with_error(state, "Enter a revised rule instruction.")


def _start_import(state: AssistantState, django: DjangoPort, ai: AiPort) -> AssistantState:
    del ai
    try:
        tracked = django.import_files(state.request)
    except GatewayError as exc:
        return _blocked(state, exc.message)
    return replace(state, phase="polling_ingestion", tracked_ids=tracked, poll_ticks=0)


def _poll_ingestion(state: AssistantState, django: DjangoPort, ai: AiPort) -> AssistantState:
    del ai
    if not state.tracked_ids:
        return _empty_queue(state)
    if state.poll_ticks >= MAX_POLLS:
        return _blocked(state, "Import is still running. Check the ingestion monitor in a moment.")
    return _settle_ingestion(state, django)


def _fetch_rules(state: AssistantState, django: DjangoPort, ai: AiPort) -> AssistantState:
    if not state.pending_types:
        return _finish_discovery(state)
    return _interpret_head(state, django, ai)


def _save_rules(state: AssistantState, django: DjangoPort, ai: AiPort) -> AssistantState:
    current = _ensure_saving(state)
    while current.ready and current.phase != "blocked":
        current = _apply_head(current, django, ai)
    if current.phase == "blocked":
        return current
    return replace(current, phase="polling_apply", poll_ticks=0)


def _poll_apply(state: AssistantState, django: DjangoPort, ai: AiPort) -> AssistantState:
    del ai
    if state.poll_ticks >= MAX_POLLS:
        return _blocked(state, "Saving is still running. Staged files were not discarded.")
    return _read_applied(state, django)


def _read_applied(state: AssistantState, django: DjangoPort) -> AssistantState:
    try:
        files = _tracked(django.list_ingestions(), state.tracked_ids)
    except GatewayError as exc:
        return _blocked(state, exc.message)
    if _still_open(files):
        return replace(state, files=files, poll_ticks=state.poll_ticks + 1)
    return _enter_results(replace(state, files=files))


def _settle_ingestion(state: AssistantState, django: DjangoPort) -> AssistantState:
    try:
        files = _tracked(django.list_ingestions(), state.tracked_ids)
    except GatewayError as exc:
        return _blocked(state, exc.message)
    if _still_staging(files, state.tracked_ids):
        return replace(state, files=files, poll_ticks=state.poll_ticks + 1)
    return _to_fetching(state, files)


def _to_fetching(state: AssistantState, files: tuple[IngestionSnapshot, ...]) -> AssistantState:
    pending = _staged_types(files)
    updated = replace(
        state,
        phase="fetching_rules",
        files=files,
        pending_types=pending,
        poll_ticks=0,
        messages=_with_loading(state.messages, FETCHING_TEXT),
    )
    if pending:
        return updated
    return _enter_results(updated)


def _interpret_head(state: AssistantState, django: DjangoPort, ai: AiPort) -> AssistantState:
    asset_type = state.pending_types[0]
    rest = state.pending_types[1:]
    configuration = _lookup_configuration(state, django, asset_type, rest)
    if isinstance(configuration, AssistantState):
        return configuration
    if configuration is None:
        return _missing_configuration(state, asset_type, rest)
    return _interpret_configuration(state, ai, configuration, rest)


def _lookup_configuration(
    state: AssistantState,
    django: DjangoPort,
    asset_type: str,
    rest: tuple[str, ...],
) -> OwnedConfiguration | AssistantState | None:
    configurations = _listed_configurations(state, django)
    if isinstance(configurations, AssistantState):
        return configurations
    return _selected_configuration(state, configurations, asset_type, rest)


def _listed_configurations(
    state: AssistantState,
    django: DjangoPort,
) -> tuple[OwnedConfiguration, ...] | AssistantState:
    try:
        return django.list_configurations()
    except GatewayError as exc:
        return _blocked(state, exc.message)


def _selected_configuration(
    state: AssistantState,
    configurations: tuple[OwnedConfiguration, ...],
    asset_type: str,
    rest: tuple[str, ...],
) -> OwnedConfiguration | AssistantState | None:
    matches = _matches(configurations, asset_type)
    if not matches:
        return None
    chosen = _choose(matches)
    if chosen is None:
        return _ambiguous_configuration(state, asset_type, matches, rest)
    return chosen


def _interpret_configuration(
    state: AssistantState,
    ai: AiPort,
    configuration: OwnedConfiguration,
    rest: tuple[str, ...],
) -> AssistantState:
    try:
        outcome = ai.interpret(configuration.configuration_id)
    except GatewayError as exc:
        return _needs_edit(state, configuration, rest, (exc.message,))
    return _absorb(replace(state, pending_types=rest), outcome)


def _absorb(state: AssistantState, outcome: InterpretOutcome) -> AssistantState:
    if _needs_user_edit(outcome):
        return _needs_edit(
            state,
            OwnedConfiguration(outcome.configuration_id, outcome.asset_type),
            state.pending_types,
            outcome.issues or ("The rule could not be interpreted.",),
        )
    if outcome.is_new_rule and outcome.compiled_config is not None:
        return _queue_review(state, outcome, outcome.compiled_config)
    return _queue_reuse(state, outcome)


def _save_head_error(state: AssistantState, exc: GatewayError) -> AssistantState:
    if exc.status_code == HTTPStatus.CONFLICT:
        return _blocked(
            state, exc.message or "Approved rules are not stored for this asset type yet."
        )
    return _blocked(state, exc.message)


def _apply_head(state: AssistantState, django: DjangoPort, ai: AiPort) -> AssistantState:
    item = state.ready[0]
    try:
        django.apply(item.configuration_id)
        ai.sync_context(item.configuration_id)
    except GatewayError as exc:
        return _save_head_error(state, exc)
    return replace(state, ready=state.ready[1:])


def _store_approval(state: AssistantState, django: DjangoPort) -> AssistantState:
    review = state.reviews[0]
    try:
        django.save_compiled(review.configuration_id, review.document)
        django.approve(review.configuration_id)
    except GatewayError as exc:
        return _with_error(state, exc.message)
    return _accepted(state, review)


def _after_approval(state: AssistantState) -> AssistantState:
    if state.phase != "review" or state.reviews:
        return state
    if state.pending_types:
        return replace(
            state,
            phase="fetching_rules",
            messages=_with_loading(state.messages, FETCHING_TEXT),
        )
    return _enter_saving(state)


def _absorb_revision(
    state: AssistantState,
    configuration_id: str,
    outcome: InterpretOutcome,
) -> AssistantState:
    reviews = tuple(item for item in state.reviews if item.configuration_id != configuration_id)
    cleaned = replace(
        state,
        reviews=reviews,
        edit=None,
        messages=state.messages + (ChatLine("text", "Updated rule instruction submitted."),),
    )
    return _continue_after_outcome(_absorb(cleaned, outcome))


def _continue_after_outcome(state: AssistantState) -> AssistantState:
    if state.phase == "needs_edit":
        return state
    if state.reviews or not state.pending_types:
        return _finish_discovery(state)
    return replace(
        state,
        phase="fetching_rules",
        messages=_keep_fetching(state.messages, state.pending_types),
    )


def _finish_discovery(state: AssistantState) -> AssistantState:
    quiet = replace(state, messages=_without_loading(state.messages))
    if quiet.reviews:
        return replace(quiet, phase="review")
    if quiet.ready:
        return _enter_saving(quiet)
    return _enter_results(quiet)


def _queue_review(
    state: AssistantState,
    outcome: InterpretOutcome,
    document: CompiledDocument,
) -> AssistantState:
    prompt = outcome.prompt_message or new_rule_prompt(asset_label(outcome.asset_type))
    review = PendingReview(outcome.configuration_id, outcome.asset_type, prompt, document)
    messages = _without_loading(state.messages) + (
        ChatLine("text", prompt),
        ChatLine("schema", "Rule schema", document.rules),
    )
    return replace(
        state,
        phase="review",
        reviews=state.reviews + (review,),
        messages=messages,
    )


def _queue_reuse(state: AssistantState, outcome: InterpretOutcome) -> AssistantState:
    ready = state.ready + (ReadyApply(outcome.configuration_id, outcome.asset_type),)
    messages = _without_loading(state.messages) + (ChatLine("text", REUSE_TEXT),)
    return replace(
        state,
        phase="fetching_rules",
        ready=ready,
        messages=_keep_fetching(messages, state.pending_types),
    )


def _missing_configuration(
    state: AssistantState,
    asset_type: str,
    rest: tuple[str, ...],
) -> AssistantState:
    label = asset_label(asset_type)
    note = (
        f"No {label} validation configuration exists for this import. "
        "Those files stay staged until you create one."
    )
    messages = _without_loading(state.messages) + (ChatLine("text", note),)
    return replace(
        state,
        pending_types=rest,
        messages=_keep_fetching(messages, rest),
    )


def _needs_edit(
    state: AssistantState,
    configuration: OwnedConfiguration,
    pending: tuple[str, ...],
    issues: tuple[str, ...],
) -> AssistantState:
    text = " ".join(issues)
    return replace(
        state,
        phase="needs_edit",
        pending_types=pending,
        edit=EditTarget(configuration.configuration_id, configuration.asset_type, issues),
        messages=_without_loading(state.messages) + (ChatLine("error", text),),
    )


def _accepted(state: AssistantState, review: PendingReview) -> AssistantState:
    note = ChatLine("text", f"Approved {asset_label(review.asset_type)} rules.")
    return replace(
        state,
        phase="review",
        reviews=state.reviews[1:],
        ready=state.ready + (ReadyApply(review.configuration_id, review.asset_type),),
        messages=state.messages + (note,),
    )


def _rejected(state: AssistantState) -> AssistantState:
    note = ChatLine("text", "Rule rejected. Staged rows were not inserted.")
    return replace(
        state,
        phase="rejected",
        reviews=(),
        ready=(),
        edit=None,
        messages=_without_loading(state.messages) + (note,),
    )


def _enter_saving(state: AssistantState) -> AssistantState:
    return replace(state, phase="saving", messages=_with_loading(state.messages, SAVING_TEXT))


def _ensure_saving(state: AssistantState) -> AssistantState:
    if any(line.kind == "loading" and line.text == SAVING_TEXT for line in state.messages):
        return state
    return _enter_saving(state)


def _enter_results(state: AssistantState) -> AssistantState:
    return replace(state, phase="results", messages=_without_loading(state.messages))


def _empty_queue(state: AssistantState) -> AssistantState:
    note = ChatLine("text", "No files were queued. Nothing was staged for validation.")
    return _enter_results(replace(state, messages=_without_loading(state.messages) + (note,)))


def _blocked(state: AssistantState, message: str) -> AssistantState:
    return replace(
        state,
        phase="blocked",
        messages=_without_loading(state.messages) + (ChatLine("error", message),),
    )


def _with_error(state: AssistantState, message: str) -> AssistantState:
    return replace(state, messages=state.messages + (ChatLine("error", message),))


def _active_configuration(state: AssistantState) -> str | None:
    if state.reviews:
        return state.reviews[0].configuration_id
    if state.edit is not None:
        return state.edit.configuration_id
    return None


_OPEN_STATUSES = frozenset({"draft", "needs_review", "rejected", "failed"})


def _matches(
    configurations: tuple[OwnedConfiguration, ...],
    asset_type: str,
) -> tuple[OwnedConfiguration, ...]:
    return tuple(item for item in configurations if item.asset_type == asset_type)


def _choose(matches: tuple[OwnedConfiguration, ...]) -> OwnedConfiguration | None:
    if len(matches) == 1:
        return matches[0]
    opened = tuple(item for item in matches if item.status in _OPEN_STATUSES)
    if opened:
        return opened[-1]
    return None


def _ambiguous_configuration(
    state: AssistantState,
    asset_type: str,
    matches: tuple[OwnedConfiguration, ...],
    rest: tuple[str, ...],
) -> AssistantState:
    names = ", ".join(item.name or item.configuration_id for item in matches)
    label = asset_label(asset_type)
    note = (
        f"More than one {label} validation configuration exists ({names}). "
        "These files stay staged until you apply one configuration by name."
    )
    messages = _without_loading(state.messages) + (ChatLine("text", note),)
    return replace(state, pending_types=rest, messages=_keep_fetching(messages, rest))


def _staged_types(files: tuple[IngestionSnapshot, ...]) -> tuple[str, ...]:
    found: list[str] = []
    for asset_type in ASSET_ORDER:
        if any(_waiting(item, asset_type) for item in files):
            found.append(asset_type)
    return tuple(found)


def _waiting(item: IngestionSnapshot, asset_type: str) -> bool:
    return (
        item.status == "awaiting_validation" and DATA_TYPE_ASSET.get(item.data_type) == asset_type
    )


def _tracked(
    files: tuple[IngestionSnapshot, ...],
    tracked_ids: tuple[str, ...],
) -> tuple[IngestionSnapshot, ...]:
    by_id = {item.ingestion_id: item for item in files}
    return tuple(by_id[item_id] for item_id in tracked_ids if item_id in by_id)


def _still_staging(files: tuple[IngestionSnapshot, ...], tracked_ids: tuple[str, ...]) -> bool:
    if len(files) < len(tracked_ids):
        return True
    return any(item.status in IN_PROGRESS for item in files)


def _still_open(files: tuple[IngestionSnapshot, ...]) -> bool:
    return any(item.status in IN_PROGRESS or item.status == "awaiting_validation" for item in files)


def _needs_user_edit(outcome: InterpretOutcome) -> bool:
    if outcome.status in BLOCKING_STATUSES:
        return True
    return outcome.is_new_rule and outcome.compiled_config is None


def _with_loading(messages: tuple[ChatLine, ...], text: str) -> tuple[ChatLine, ...]:
    return _without_loading(messages) + (ChatLine("loading", text),)


def _without_loading(messages: tuple[ChatLine, ...]) -> tuple[ChatLine, ...]:
    return tuple(line for line in messages if line.kind != "loading")


def _keep_fetching(
    messages: tuple[ChatLine, ...], pending: tuple[str, ...]
) -> tuple[ChatLine, ...]:
    if not pending:
        return messages
    return _with_loading(messages, FETCHING_TEXT)


def _steps() -> dict[str, Step]:
    return {
        "importing": _start_import,
        "polling_ingestion": _poll_ingestion,
        "fetching_rules": _fetch_rules,
        "saving": _save_rules,
        "polling_apply": _poll_apply,
    }


_STEPS = _steps()


def is_automatic(state: AssistantState) -> bool:
    return state.phase in AUTOMATIC_PHASES
