"""Ask / Help client, reply parsing, and the single dashboard dialog."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterator

import httpx
import pytest
from streamlit.testing.v1 import AppTest

from streamlit_app.help_assistant.client import HelpAssistantClient
from streamlit_app.help_assistant.models import (
    AnalyticsSnapshot,
    AssistantError,
    AssistantReply,
    Presentation,
)
from streamlit_app.help_assistant.parse import reply_from_payload
from streamlit_app.help_assistant.sse import (
    ReplyUpdate,
    TokenUpdate,
    iter_frames,
    updates_from_frames,
)
from streamlit_app.help_assistant.transcript import ConversationBook, MemoryStore, turn_from_reply
from streamlit_app.help_assistant.view_model import chart_records, shows_series
from streamlit_app.session import ACCESS_KEY

TOKEN = "access-token-should-not-leak"
CONV = "550e8400-e29b-41d4-a716-446655440000"


def test_client_posts_chat_with_bearer_and_hides_the_token(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="streamlit_app.help_assistant.client")
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["auth"] = request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"success": True, "data": _docs_inner()})

    client = _client(handler)
    reply = client.ask("How is RSI calculated?", CONV)
    client.close()

    assert seen["path"] == "/api/v1/assistant/chat/"
    assert seen["auth"] == f"Bearer {TOKEN}"
    assert seen["body"] == {"message": "How is RSI calculated?", "conversation_id": CONV}
    assert reply.intent == "documentation"
    assert reply.answer == "RSI compares average gains and losses."
    assert reply.presentation.sources == ()
    assert TOKEN not in caplog.text
    assert TOKEN not in reply.answer


def test_flat_analytics_reply_keeps_null_warmup_and_real_zero() -> None:
    reply = reply_from_payload(_analytics_flat())
    records = chart_records(reply.presentation.snapshot.observations)

    assert reply.intent == "analytics"
    assert reply.presentation.sources == ()
    assert reply.presentation.snapshot.identity.window == 20
    assert records[0]["value"] is None
    assert records[1]["value"] == 0
    assert records[2]["value"] == 2
    assert shows_series(turn_from_reply(reply)) is True


def test_empty_analytics_results_keep_the_explanation() -> None:
    payload = _analytics_flat()
    data = payload["data"]
    assert isinstance(data, dict)
    data["results"] = []
    reply = reply_from_payload(payload)
    turn = turn_from_reply(reply)

    assert reply.answer.startswith("Import daily")
    assert reply.presentation.snapshot.observations == ()
    assert shows_series(turn) is False


def test_plain_chat_envelope_is_documentation() -> None:
    reply = reply_from_payload(
        {
            "success": True,
            "data": {
                "conversation_id": CONV,
                "response": "RSI is a momentum oscillator.",
                "provider": "hidden",
                "model": "hidden",
            },
        }
    )

    assert reply.intent == "documentation"
    assert reply.answer == "RSI is a momentum oscillator."
    assert reply.presentation.snapshot.observations == ()
    assert "hidden" not in reply.answer


def test_unauthorized_prompts_relogin_without_echoing_the_token() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"success": False, "errors": [f"bad {TOKEN}"]})

    with pytest.raises(AssistantError) as caught:
        _client(handler).ask("hello", CONV)

    assert caught.value.status_code == 401
    assert "sign in" in caught.value.message.lower()
    assert TOKEN not in caught.value.message


def test_validation_error_shows_the_guardrail_message() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422,
            json={"success": False, "errors": ["Message was blocked by the guardrail."]},
        )

    with pytest.raises(AssistantError) as caught:
        _client(handler).ask("hello", CONV)

    assert caught.value.status_code == 422
    assert caught.value.message == "Message was blocked by the guardrail."


def test_unavailable_and_timeout_stay_inside_the_chat() -> None:
    def unavailable(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"success": False, "errors": ["down"]})

    def timed_out(_request: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException("timed out")

    with pytest.raises(AssistantError) as down:
        _client(unavailable).ask("hello", CONV)
    with pytest.raises(AssistantError) as slow:
        _client(timed_out).ask("hello", CONV)

    assert down.value.status_code == 503
    assert "unavailable" in down.value.message.lower()
    assert slow.value.status_code == 504
    assert "did not respond" in slow.value.message.lower()


def test_conversation_id_survives_turns_and_resets() -> None:
    state = MemoryStore()
    book = ConversationBook(state)
    first = book.ensure()
    book.add_user("How is RSI calculated?")
    book.add_reply(_docs_reply(first))
    assert book.conversation_id() == first
    assert len(book.turns()) == 2

    fresh = book.reset()
    assert fresh != first
    assert book.turns() == ()
    assert state.items["assistant_conversation_id"] == fresh


def test_sse_frames_keep_token_order_and_the_final_reply() -> None:
    lines = [
        "event: status",
        'data: {"text": "Thinking"}',
        "",
        "event: token",
        'data: {"text": "RSI "}',
        "",
        "event: token",
        'data: {"text": "compares gains."}',
        "",
        "event: done",
        "data: " + json.dumps({"success": True, "data": _docs_inner()}),
        "",
    ]
    updates = list(updates_from_frames(lines))

    assert [type(item).__name__ for item in updates] == [
        "StatusUpdate",
        "TokenUpdate",
        "TokenUpdate",
        "ReplyUpdate",
    ]
    assert isinstance(updates[1], TokenUpdate)
    assert isinstance(updates[2], TokenUpdate)
    assert updates[1].text + updates[2].text == "RSI compares gains."
    assert isinstance(updates[3], ReplyUpdate)
    assert updates[3].reply.intent == "documentation"
    assert list(iter_frames(["event: token", 'data: {"text": "A"}', ""])) == [
        ("token", '{"text": "A"}')
    ]


def test_stream_client_reads_sse_and_hides_the_token(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="streamlit_app.help_assistant.client")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        assert request.url.path == "/api/v1/assistant/chat/stream/"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=_sse_body())

    updates = list(_client(handler).iter_updates("How is RSI calculated?", CONV))
    texts = [item.text for item in updates if isinstance(item, TokenUpdate)]
    replies = [item.reply for item in updates if isinstance(item, ReplyUpdate)]

    assert "".join(texts) == "RSI compares gains."
    assert replies[0].answer == "RSI compares average gains and losses."
    assert TOKEN not in caplog.text
    assert TOKEN not in "".join(texts)


def test_missing_stream_route_replays_the_json_answer() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/stream/"):
            return httpx.Response(404, json={"detail": "missing"})
        assert request.url.path == "/api/v1/assistant/chat/"
        return httpx.Response(200, json={"success": True, "data": _docs_inner()})

    updates = list(_client(handler).iter_updates("How is RSI calculated?", CONV))
    tokens = [item.text for item in updates if isinstance(item, TokenUpdate)]
    reply = next(item.reply for item in updates if isinstance(item, ReplyUpdate))

    assert "".join(tokens) == reply.answer
    assert reply.intent == "documentation"


def test_one_ask_help_button_opens_one_dialog_and_resets() -> None:
    app = AppTest.from_function(_screen).run()
    assert not app.exception
    assert _labels(app).count("Ask / Help") == 1

    _click(app, "Ask / Help")
    assert _labels(app).count("Ask / Help") == 1
    assert "New Conversation" in _labels(app)
    assert "Close" in _labels(app)
    first = app.session_state["assistant_conversation_id"]
    assert isinstance(first, str) and first

    app.run()
    assert app.session_state["assistant_conversation_id"] == first
    _click(app, "New Conversation")
    assert app.session_state["assistant_conversation_id"] != first
    assert app.session_state["help_assistant_turns"] == []

    _click(app, "Close")
    assert app.session_state["help_assistant_open"] is False
    assert "New Conversation" not in _labels(app)


def test_follow_ups_reuse_one_conversation_and_render_both_intents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "streamlit_app.help_assistant.dialog.HelpAssistantClient",
        _ScriptedClient,
    )
    _ScriptedClient.calls = []
    app = AppTest.from_function(_screen)
    app.session_state[ACCESS_KEY] = TOKEN
    app.run()
    _click(app, "Ask / Help")
    app.chat_input[0].set_value("How is RSI calculated?").run()
    app.chat_input[0].set_value("What is ACME's 20-day SMA?").run()

    assert len(_ScriptedClient.calls) == 2
    assert _ScriptedClient.calls[0][1] == _ScriptedClient.calls[1][1]
    assert TOKEN not in " ".join(item.value for item in app.markdown)
    assert not app.exception
    assert len(app.dataframe) == 1


class _ScriptedClient:
    calls: list[tuple[str, str]] = []

    def __init__(self, access_token: str, *, base_url: str | None = None) -> None:
        del access_token, base_url

    def close(self) -> None:
        return None

    def ask(self, message: str, conversation_id: str) -> AssistantReply:
        _ScriptedClient.calls.append((message, conversation_id))
        if "SMA" in message:
            return reply_from_payload(_analytics_flat())
        return _docs_reply(conversation_id)

    def iter_updates(
        self, message: str, conversation_id: str
    ) -> Iterator[TokenUpdate | ReplyUpdate]:
        reply = self.ask(message, conversation_id)
        yield TokenUpdate(reply.answer)
        yield ReplyUpdate(reply)


def _screen() -> None:
    from streamlit_app.help_assistant.dialog import HelpAssistant, ask_help_button

    if ask_help_button():
        HelpAssistant().request_open()
    HelpAssistant().render_if_open()


def _click(app: AppTest, label: str) -> None:
    next(button for button in app.button if button.label == label).click().run()


def _labels(app: AppTest) -> list[str]:
    return [button.label for button in app.button]


def _client(handler: Callable[[httpx.Request], httpx.Response]) -> HelpAssistantClient:
    client = HelpAssistantClient(TOKEN, base_url="http://ai.test")
    client._client.close()
    client._client = httpx.Client(transport=httpx.MockTransport(handler))
    return client


def _sse_body() -> str:
    done = json.dumps({"success": True, "data": _docs_inner()})
    return (
        'event: status\ndata: {"text": "Thinking"}\n\n'
        'event: token\ndata: {"text": "RSI "}\n\n'
        'event: token\ndata: {"text": "compares gains."}\n\n'
        f"event: done\ndata: {done}\n\n"
    )


def _docs_reply(conversation_id: str) -> AssistantReply:
    return AssistantReply(
        conversation_id,
        "RSI compares average gains and losses.",
        "documentation",
        "completed",
        Presentation(
            (),
            AnalyticsSnapshot.empty(),
        ),
    )


def _docs_inner() -> dict[str, object]:
    return {
        "conversation_id": CONV,
        "answer": "RSI compares average gains and losses.",
        "intent": "documentation",
        "data": {},
        "sources": [],
        "status": "completed",
    }


def _analytics_flat() -> dict[str, object]:
    return {
        "conversation_id": CONV,
        "answer": "Import daily OHLCV or aggregate tick candles before this SMA can be calculated.",
        "intent": "analytics",
        "data": {
            "metric": "sma",
            "instrument_symbol": "ACME",
            "exchange_code": "XNAS",
            "timeframe": "1d",
            "window": 20,
            "results": [
                {"timestamp": "2024-01-01T00:00:00Z", "value": None},
                {"timestamp": "2024-01-02T00:00:00Z", "value": 0},
                {"timestamp": "2024-01-03T00:00:00Z", "value": 2},
            ],
        },
        "sources": [],
        "status": "completed",
    }
