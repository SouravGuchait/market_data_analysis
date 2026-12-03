"""Import assistant lifecycle and mocked Django/FastAPI clients."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass, replace

import httpx
import pytest

from streamlit_app.api.ai_client import RulesAiClient
from streamlit_app.api.client import ApiClient
from streamlit_app.import_assistant.gateway import HttpDjangoGateway
from streamlit_app.import_assistant.models import (
    REUSE_TEXT,
    SAVING_TEXT,
    AiPort,
    AssistantState,
    CompiledDocument,
    ContextOutcome,
    DjangoPort,
    GatewayError,
    ImportRequest,
    IngestionSnapshot,
    InterpretOutcome,
    OwnedConfiguration,
    ValidationRulesSummary,
    new_rule_prompt,
)
from streamlit_app.import_assistant.view_model import (
    close_visible,
    dialog_dismissible,
    result_table,
    saving_active,
)
from streamlit_app.import_assistant.workflow import (
    advance,
    approve_current,
    begin,
    resume_awaiting_rules,
    submit_revision,
)
from streamlit_app.ui.theme import frontier_badge

PROMPT = new_rule_prompt("OHLCV")
TOKEN = "access-token-should-not-leak"


@dataclass
class FakeDjango:
    files: tuple[IngestionSnapshot, ...]
    configurations: tuple[OwnedConfiguration, ...] = ()
    calls: list[tuple[str, str]] | None = None
    applied: bool = False
    fail_apply: bool = False

    def __post_init__(self) -> None:
        if self.calls is None:
            self.calls = []

    def import_files(self, request: ImportRequest) -> tuple[str, ...]:
        self._call("import", request.storage_prefix)
        return tuple(item.ingestion_id for item in self.files)

    def list_ingestions(self) -> tuple[IngestionSnapshot, ...]:
        self._call("list_ingestions", "")
        status = "success" if self.applied else "awaiting_validation"
        return tuple(_with_status(item, status) for item in self.files)

    def list_configurations(self) -> tuple[OwnedConfiguration, ...]:
        self._call("list_rules", "")
        return self.configurations

    def save_compiled(self, configuration_id: str, document: CompiledDocument) -> None:
        del document
        self._call("compiled-config", configuration_id)

    def approve(self, configuration_id: str) -> None:
        self._call("approve", configuration_id)

    def reject(self, configuration_id: str) -> None:
        self._call("reject", configuration_id)

    def modify(self, configuration_id: str, description: str) -> None:
        del configuration_id
        self._call("modify", description)

    def apply(self, configuration_id: str) -> None:
        self._call("apply", configuration_id)
        if self.fail_apply:
            raise GatewayError("No approved compiled configuration", status_code=409)
        self.applied = True

    def _call(self, name: str, detail: str) -> None:
        if self.calls is None:
            self.calls = []
        self.calls.append((name, detail))


@dataclass
class FakeAi:
    outcome: InterpretOutcome
    outcomes: list[InterpretOutcome] | None = None
    calls: list[str] | None = None

    def __post_init__(self) -> None:
        if self.calls is None:
            self.calls = []

    def interpret(self, configuration_id: str) -> InterpretOutcome:
        self._record(f"interpret:{configuration_id}")
        if self.outcomes:
            return self.outcomes.pop(0)
        return self.outcome

    def sync_context(self, configuration_id: str) -> ContextOutcome:
        self._record(f"context:{configuration_id}")
        return ContextOutcome("indexed")

    def _record(self, name: str) -> None:
        if self.calls is None:
            self.calls = []
        self.calls.append(name)


def test_new_rule_prompt_uses_the_asset_label() -> None:
    assert new_rule_prompt("OHLCV") == (
        "Found new rules — I have interpreted them for your OHLCV files. "
        "Is this the rule schema you intended?"
    )
    assert new_rule_prompt("Tick") == (
        "Found new rules — I have interpreted them for your Tick files. "
        "Is this the rule schema you intended?"
    )


def test_brand_new_rule_approves_applies_and_indexes() -> None:
    django = FakeDjango(
        files=(_snapshot("ing-1", "prices.csv", "DAILY_OHLCV"),),
        configurations=(OwnedConfiguration("cfg-1", "ohlcv"),),
    )
    ai = FakeAi(_candidate(True, PROMPT))
    state = _until(begin(ImportRequest(("local",), "files")), django, ai, "review")

    assert _texts(state) == [PROMPT]
    assert state.messages[1].kind == "schema"
    assert state.messages[1].rules[0].rule_id == "positive_volume"
    assert ("compiled-config", "cfg-1") not in _calls(django)
    assert not saving_active(state)

    state = approve_current(state, django)
    assert state.phase == "saving"
    assert saving_active(state)
    assert not close_visible(state)
    assert ("compiled-config", "cfg-1") in _calls(django)
    assert ("approve", "cfg-1") in _calls(django)

    state = _until(state, django, ai, "results")
    assert ("apply", "cfg-1") in _calls(django)
    assert ai.calls == ["interpret:cfg-1", "context:cfg-1"]
    assert not saving_active(state)
    assert close_visible(state)
    assert dialog_dismissible() is False
    assert result_table(state)[0].file == "prices.csv"
    assert result_table(state)[0].status == "success"
    assert result_table(state)[0].inserted_rows == 4
    assert "ohlcv v1 approved (1)" in result_table(state)[0].validation_rules


def test_two_approved_configurations_are_not_guessed() -> None:
    django = FakeDjango(
        files=(_snapshot("ing-1", "trades.csv", "TICK_DATA"),),
        configurations=(
            OwnedConfiguration("cfg-a", "tick", "Loose ticks", "approved"),
            OwnedConfiguration("cfg-b", "tick", "Side ticks", "approved"),
        ),
    )
    state = _until(
        begin(ImportRequest(("local",), "files")), django, FakeAi(_candidate(False, "")), "results"
    )

    assert "More than one Tick validation configuration exists" in " ".join(_texts(state))
    assert ("apply", "cfg-a") not in _calls(django)
    assert ("apply", "cfg-b") not in _calls(django)


def test_reused_rule_skips_approval_and_still_saves() -> None:
    django = FakeDjango(
        files=(_snapshot("ing-1", "prices.csv", "DAILY_OHLCV"),),
        configurations=(OwnedConfiguration("cfg-1", "ohlcv"),),
    )
    ai = FakeAi(_candidate(False, ""))
    state = _until(begin(ImportRequest(("local",), "files")), django, ai, "saving")

    assert REUSE_TEXT in _texts(state)
    assert PROMPT not in _texts(state)
    assert ("approve", "cfg-1") not in _calls(django)
    assert saving_active(state)
    assert not close_visible(state)

    state = _until(state, django, ai, "results")
    assert ("apply", "cfg-1") in _calls(django)
    assert "context:cfg-1" in _ai_calls(ai)
    assert close_visible(state)
    assert result_table(state)[0].rejected_rows == 1
    assert all(line.text != SAVING_TEXT for line in state.messages)


def test_new_ohlcv_rule_waits_before_interpreting_tick() -> None:
    django, ai = _both_files()
    state = _until(begin(ImportRequest(("local",), "files")), django, ai, "review")

    assert state.phase == "review"
    assert state.pending_types == ("tick",)
    assert _ai_calls(ai) == ["interpret:cfg-ohlcv"]
    assert _texts(state) == [PROMPT]
    assert all(line.kind != "loading" for line in state.messages)

    state = approve_current(state, django)
    state = _until(state, django, ai, "review")
    assert state.pending_types == ()
    assert _ai_calls(ai) == ["interpret:cfg-ohlcv", "interpret:cfg-tick"]
    assert new_rule_prompt("Tick") in _texts(state)

    state = approve_current(state, django)
    state = _until(state, django, ai, "results")
    assert ("apply", "cfg-ohlcv") in _calls(django)
    assert ("apply", "cfg-tick") in _calls(django)
    assert state.phase == "results"


def test_revision_keeps_the_other_asset_type_waiting() -> None:
    fresh, revised, tick = _both_outcomes()
    django, ai = _paired_assistant([fresh, revised, tick])
    state = _until(begin(ImportRequest(("local",), "files")), django, ai, "review")
    state = submit_revision(state, django, ai, "close must stay positive")
    state = advance(state, django, ai)

    assert state.phase == "review"
    assert state.pending_types == ("tick",)
    assert _ai_calls(ai) == ["interpret:cfg-ohlcv", "interpret:cfg-ohlcv"]
    assert new_rule_prompt("Tick") not in _texts(state)


def test_both_staged_types_share_one_results_table() -> None:
    files = (
        _snapshot("ing-ohlcv", "prices.csv", "DAILY_OHLCV"),
        _snapshot("ing-tick", "trades.csv", "TICK_DATA"),
    )
    django = FakeDjango(
        files=files,
        configurations=(
            OwnedConfiguration("cfg-ohlcv", "ohlcv"),
            OwnedConfiguration("cfg-tick", "tick"),
        ),
    )
    fresh = _candidate(True, PROMPT)
    reused = replace(_candidate(False, ""), configuration_id="cfg-tick", asset_type="tick")
    ai = FakeAi(fresh, outcomes=[fresh, reused])
    state = _until(begin(ImportRequest(("local",), "files")), django, ai, "review")
    state = approve_current(state, django)
    state = _until(state, django, ai, "results")

    assert ("apply", "cfg-tick") in _calls(django)
    assert ("apply", "cfg-1") in _calls(django)
    assert [row.file for row in result_table(state)] == ["prices.csv", "trades.csv"]
    assert close_visible(state)


def test_modify_reinterprets_the_revised_sentence() -> None:
    first = _candidate(True, PROMPT)
    revised = _candidate(True, new_rule_prompt("Tick"))
    django = FakeDjango(
        files=(_snapshot("ing-1", "prices.csv", "DAILY_OHLCV"),),
        configurations=(OwnedConfiguration("cfg-1", "ohlcv"),),
    )
    ai = FakeAi(first, outcomes=[first, revised])
    state = _until(begin(ImportRequest(("local",), "files")), django, ai, "review")
    state = submit_revision(state, django, ai, "Volume must be positive.")

    assert ("modify", "Volume must be positive.") in _calls(django)
    assert _ai_calls(ai).count("interpret:cfg-1") == 2
    assert new_rule_prompt("Tick") in _texts(state)
    assert state.phase == "review"


def test_ambiguous_interpretation_stays_in_chat_for_retry() -> None:
    django = FakeDjango(
        files=(_snapshot("ing-1", "prices.csv", "DAILY_OHLCV"),),
        configurations=(OwnedConfiguration("cfg-1", "ohlcv"),),
    )
    outcome = _candidate(False, "")
    outcome = replace(outcome, status="ambiguous", issues=("Provide the minimum close.",))
    state = _until(begin(ImportRequest(("local",), "files")), django, FakeAi(outcome), "needs_edit")

    assert "Provide the minimum close." in _texts(state)
    assert ("apply", "cfg-1") not in _calls(django)
    assert close_visible(state)


def test_apply_conflict_leaves_staged_files_and_shows_the_error() -> None:
    django = FakeDjango(
        files=(_snapshot("ing-1", "prices.csv", "DAILY_OHLCV"),),
        configurations=(OwnedConfiguration("cfg-1", "ohlcv"),),
        fail_apply=True,
    )
    ai = FakeAi(_candidate(False, ""))
    state = _until(begin(ImportRequest(("local",), "files")), django, ai, "blocked")

    assert "No approved compiled configuration" in _texts(state)
    assert "context:cfg-1" not in _ai_calls(ai)
    assert close_visible(state)
    assert state.files[0].status == "awaiting_validation"


def test_resume_awaiting_rules_reopens_review_without_importing_again() -> None:
    django = FakeDjango(
        files=(_snapshot("ing-1", "prices.csv", "DAILY_OHLCV"),),
        configurations=(OwnedConfiguration("cfg-1", "ohlcv"),),
    )
    state = _until(
        resume_awaiting_rules(("ing-1",)),
        django,
        FakeAi(_candidate(True, PROMPT)),
        "review",
    )

    assert state.phase == "review"
    assert ("import", "files") not in _calls(django)
    assert ("import", "") not in _calls(django)
    assert ("list_ingestions", "") in _calls(django)


def test_missing_configuration_leaves_chunks_staged() -> None:
    django = FakeDjango(files=(_snapshot("ing-1", "prices.csv", "DAILY_OHLCV"),))
    state = _until(
        begin(ImportRequest(("local",), "files")),
        django,
        FakeAi(_candidate(True, PROMPT)),
        "results",
    )

    assert any("No OHLCV validation configuration" in text for text in _texts(state))
    assert ("apply", "cfg-1") not in _calls(django)
    assert close_visible(state)


def test_saving_badge_is_chat_text_and_dialog_stays_closed_only_by_button() -> None:
    assert dialog_dismissible() is False
    html = frontier_badge(SAVING_TEXT)
    assert "mda-frontier" in html
    assert SAVING_TEXT in html
    assert "&lt;script&gt;" in frontier_badge("<script>")


def test_http_clients_call_django_and_fastapi_without_logging_the_jwt(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="streamlit_app.api.ai_client")
    world = _HttpWorld()
    django, ai = _clients(world)
    state = _run_http(django, ai)

    assert state.phase == "results"
    _assert_http_trace(world, caplog.text)


class _HttpWorld:
    def __init__(self) -> None:
        self.applied = False
        self.paths: list[str] = []
        self.ai_bodies: list[bytes] = []
        self.compiled_body = b""

    def django(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        if request.url.path.endswith("/compiled-config/"):
            self.compiled_body = request.content
        return _django_response(self, request)

    def ai(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        self.ai_bodies.append(request.content)
        return _ai_response(request)


def _django_response(world: _HttpWorld, request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path.endswith(("/files/import/", "/ingestion/")):
        return _django_read(world, path)
    if request.method == "GET":
        return _ok({"count": 1, "results": [{"id": "cfg-1", "asset_type": "ohlcv"}]})
    return _django_write(world, path)


def _django_read(world: _HttpWorld, path: str) -> httpx.Response:
    if path.endswith("/files/import/"):
        return _ok({"queued": [{"id": "ing-1", "name": "prices.csv"}]})
    return _ok({"count": 1, "results": [_http_file(world.applied)]})


def _django_write(world: _HttpWorld, path: str) -> httpx.Response:
    if path.endswith("/apply/"):
        world.applied = True
    if path.endswith(("/compiled-config/", "/approve/", "/apply/", "/modify/")):
        return _ok({})
    return httpx.Response(404, json={"success": False, "message": "missing"})


def _ai_response(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("/interpret/"):
        return httpx.Response(200, json=_interpret_body())
    if request.url.path.endswith("/context/"):
        return httpx.Response(
            200,
            json={
                "configuration_id": "cfg-1",
                "version": 1,
                "asset_type": "ohlcv",
                "index_name": "rules",
                "status": "indexed",
            },
        )
    return httpx.Response(404, json={"success": False, "errors": ["missing"]})


def _clients(world: _HttpWorld) -> tuple[HttpDjangoGateway, RulesAiClient]:
    api = ApiClient(access_token=TOKEN, base_url="http://django.test")
    api._client.close()
    api._client = httpx.Client(transport=httpx.MockTransport(world.django))
    ai = RulesAiClient(TOKEN, base_url="http://ai.test")
    ai._client.close()
    ai._client = httpx.Client(transport=httpx.MockTransport(world.ai))
    return HttpDjangoGateway(api), ai


def _run_http(django: HttpDjangoGateway, ai: RulesAiClient) -> AssistantState:
    reviewed = _until(begin(ImportRequest(("local",), "files")), django, ai, "review")
    approved = approve_current(reviewed, django)
    return _until(approved, django, ai, "results")


def _assert_http_trace(world: _HttpWorld, logs: str) -> None:
    assert "/api/v1/ingestion/files/import/" in world.paths
    assert "/api/v1/rules/cfg-1/interpret/" in world.paths
    assert "/api/v1/rules/cfg-1/context/" in world.paths
    assert "/api/v1/rules/cfg-1/compiled-config/" in world.paths
    assert "/api/v1/ingestion/apply/" in world.paths
    assert world.ai_bodies == [b"{}", b"{}"]
    assert TOKEN not in logs
    _assert_compiled(world.compiled_body)


def _assert_compiled(raw: bytes) -> None:
    compiled = json.loads(raw)
    rules = compiled["rules"]
    assert isinstance(rules, list)
    rule = rules[0]
    assert isinstance(rule, dict)
    assert rule["rule_id"] == "positive_volume"
    assert "compare_column" not in rule


def _until(state: AssistantState, django: DjangoPort, ai: AiPort, phase: str) -> AssistantState:
    current = state
    for _ in range(8):
        if current.phase == phase:
            return current
        current = advance(current, django, ai)
    return current


def _both_outcomes() -> tuple[InterpretOutcome, InterpretOutcome, InterpretOutcome]:
    fresh = replace(_candidate(True, PROMPT), configuration_id="cfg-ohlcv")
    revised = replace(
        fresh, prompt_message="Updated close rule. Is this the rule schema you intended?"
    )
    tick = replace(
        _candidate(True, new_rule_prompt("Tick")),
        configuration_id="cfg-tick",
        asset_type="tick",
    )
    return fresh, revised, tick


def _both_files() -> tuple[FakeDjango, FakeAi]:
    fresh, _revised, tick = _both_outcomes()
    return _paired_assistant([fresh, tick])


def _paired_assistant(outcomes: list[InterpretOutcome]) -> tuple[FakeDjango, FakeAi]:
    files = (
        _snapshot("ing-ohlcv", "prices.csv", "DAILY_OHLCV"),
        _snapshot("ing-tick", "trades.csv", "TICK_DATA"),
    )
    django = FakeDjango(
        files=files,
        configurations=(
            OwnedConfiguration("cfg-ohlcv", "ohlcv"),
            OwnedConfiguration("cfg-tick", "tick"),
        ),
    )
    return django, FakeAi(outcomes[0], outcomes=outcomes)


def _calls(django: FakeDjango) -> list[tuple[str, str]]:
    return list(django.calls or [])


def _ai_calls(ai: FakeAi) -> list[str]:
    return list(ai.calls or [])


def _texts(state: AssistantState) -> list[str]:
    return [line.text for line in state.messages if line.kind in {"text", "error"}]


def _snapshot(ingestion_id: str, filename: str, data_type: str) -> IngestionSnapshot:
    return IngestionSnapshot(ingestion_id, filename, data_type, "awaiting_validation", 0, 0, None)


def _with_status(item: IngestionSnapshot, status: str) -> IngestionSnapshot:
    if status != "success":
        return replace(item, status=status)
    summary = ValidationRulesSummary("cfg-1", "ohlcv", 1, "approved", 1)
    return replace(item, status=status, accepted_rows=4, rejected_rows=1, validation_rules=summary)


def _candidate(is_new_rule: bool, prompt: str) -> InterpretOutcome:
    return InterpretOutcome(
        configuration_id="cfg-1",
        asset_type="ohlcv",
        status="candidate",
        is_new_rule=is_new_rule,
        prompt_message=prompt,
        compiled_config=_document(),
        issues=(),
    )


def _document() -> CompiledDocument:
    from streamlit_app.import_assistant.models import CompiledRuleRow

    return CompiledDocument(
        1,
        "ohlcv",
        (
            CompiledRuleRow(
                rule_id="positive_volume",
                column="volume",
                operator="greater_than",
                severity="error",
                message="Volume must be positive.",
                value=0,
            ),
        ),
    )


def _ok(data: Mapping[str, object]) -> httpx.Response:
    return httpx.Response(
        200,
        json={"success": True, "message": "ok", "data": data, "errors": None},
    )


def _http_file(applied: bool) -> dict[str, object]:
    status = "success" if applied else "awaiting_validation"
    rules: dict[str, object] | None = None
    if applied:
        rules = {
            "configuration_id": "cfg-1",
            "asset_type": "ohlcv",
            "version": 1,
            "status": "approved",
            "rules_count": 1,
        }
    return {
        "id": "ing-1",
        "filename": "prices.csv",
        "data_type": "DAILY_OHLCV",
        "status": status,
        "accepted_rows": 4 if applied else 0,
        "rejected_rows": 1 if applied else 0,
        "rule": {"id": "rule-1", "name": "Daily bars", "data_type": "DAILY_OHLCV"},
        "validation_rules": rules,
    }


def _interpret_body() -> dict[str, object]:
    return {
        "configuration_id": "cfg-1",
        "asset_type": "ohlcv",
        "version": 1,
        "status": "candidate",
        "is_new_rule": True,
        "resolution_source": "llm_generated",
        "prompt_message": PROMPT,
        "compiled_config": {
            "schema_version": 1,
            "asset_type": "ohlcv",
            "rules": [
                {
                    "rule_id": "positive_volume",
                    "column": "volume",
                    "operator": "greater_than",
                    "severity": "error",
                    "message": "Volume must be positive.",
                    "value": 0,
                    "compare_column": "",
                    "values": [],
                }
            ],
        },
        "issues": [],
    }
