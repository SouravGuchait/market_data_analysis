"""Single Ask / Help dialog. Import assistance stays on the ingestion page."""

from __future__ import annotations

from collections.abc import Iterator
from http import HTTPStatus

import streamlit as st

from streamlit_app.help_assistant.client import HelpAssistantClient
from streamlit_app.help_assistant.models import (
    OPEN_KEY,
    PENDING_KEY,
    PHASE_FETCH,
    PHASE_KEY,
    PHASE_LOGO,
    WORKING_TEXT,
    AssistantError,
    AssistantReply,
    QueryTable,
    SqlApproval,
    Turn,
)
from streamlit_app.help_assistant.sse import ReplyUpdate, StatusUpdate, TokenUpdate
from streamlit_app.help_assistant.transcript import ConversationBook, turn_from_reply
from streamlit_app.help_assistant.view_model import (
    chart_columns,
    chart_records,
    result_records,
    shows_series,
)
from streamlit_app.session import ACCESS_KEY
from streamlit_app.ui.theme import frontier_badge

_STARTERS = (
    "Explain how RSI is calculated",
    "What is the latest 20-day SMA for ACME on XNAS?",
)


class SessionStateStore:
    """Adapts ``st.session_state`` to the conversation book."""

    def get(self, key: str, default: object = None) -> object:
        return st.session_state.get(key, default)

    def __setitem__(self, key: str, value: object) -> None:
        st.session_state[key] = value


class HelpAssistant:
    """Opens one modal and keeps a single conversation id for the session."""

    def request_open(self) -> None:
        st.session_state[OPEN_KEY] = True
        ConversationBook(SessionStateStore()).ensure()

    def render_if_open(self) -> None:
        if st.session_state.get(OPEN_KEY) is True:
            help_assistant_dialog()

    def paint(self) -> None:
        book = ConversationBook(SessionStateStore())
        book.ensure()
        st.markdown("**Ask / Help**")
        st.caption("Platform docs and live portfolio analytics, in one chat.")
        self._controls(book)
        self._starters(book)
        self._history(book)
        if self._resume(book):
            return
        self._composer(book)
        self._close()

    def _controls(self, book: ConversationBook) -> None:
        left, right = st.columns([3, 1])
        left.caption("Ask a documentation or portfolio analytics question.")
        if right.button("New Conversation", use_container_width=True):
            book.reset()
            _clear_pending()
            st.rerun()

    def _starters(self, book: ConversationBook) -> None:
        if book.turns():
            return
        columns = st.columns(len(_STARTERS))
        for index, prompt in enumerate(_STARTERS):
            if columns[index].button(prompt, key=f"help_prompt_{index}", use_container_width=True):
                self._queue(book, prompt)

    def _history(self, book: ConversationBook) -> None:
        for turn in book.turns():
            self._turn(book, turn)

    def _turn(self, book: ConversationBook, turn: Turn) -> None:
        with st.chat_message(turn.role):
            _thoughts(turn.detail.thoughts)
            if turn.detail.caption:
                st.caption(turn.detail.caption)
            st.markdown(turn.text)
            if shows_series(turn):
                _series(turn)
            _review(book, turn)

    def _composer(self, book: ConversationBook) -> None:
        message = st.chat_input("Ask about the platform or your data")
        if not isinstance(message, str) or not message.strip():
            return
        self._queue(book, message.strip())

    def _queue(self, book: ConversationBook, message: str) -> None:
        book.add_user(message)
        st.session_state[PENDING_KEY] = message
        st.session_state[PHASE_KEY] = PHASE_LOGO
        st.rerun()

    def _resume(self, book: ConversationBook) -> bool:
        pending = _pending_text()
        if pending == "":
            return False
        if st.session_state.get(PHASE_KEY) == PHASE_LOGO:
            _show_working()
            st.session_state[PHASE_KEY] = PHASE_FETCH
            st.rerun()
        self._finish_pending(book, pending)
        return True

    def _finish_pending(self, book: ConversationBook, pending: str) -> None:
        try:
            self._stream_reply(book, pending)
        finally:
            _clear_pending()
        st.rerun()

    def _stream_reply(self, book: ConversationBook, message: str) -> None:
        client = HelpAssistantClient(_access_token())
        try:
            _store_stream(book, client, message)
        finally:
            client.close()

    def _close(self) -> None:
        if st.button("Close", key="help_assistant_close", use_container_width=True):
            st.session_state[OPEN_KEY] = False
            st.rerun()


def ask_help_button() -> bool:
    clicked = st.button("Ask / Help", use_container_width=True)
    return clicked is True


@st.dialog("Ask / Help Assistant", width="large", dismissible=False)
def help_assistant_dialog() -> None:
    HelpAssistant().paint()


def _store_stream(book: ConversationBook, client: HelpAssistantClient, message: str) -> None:
    try:
        reply, thoughts = _stream_bubble(client, book.conversation_id(), message)
    except AssistantError as exc:
        book.add_notice(exc.message)
        return
    book.add_reply(reply, thoughts)


def _stream_bubble(
    client: HelpAssistantClient,
    conversation_id: str,
    message: str,
) -> tuple[AssistantReply, tuple[str, ...]]:
    found: list[AssistantReply] = []
    thoughts: list[str] = []
    with st.chat_message("assistant"):
        _show_working()
        st.write_stream(_pieces(client, conversation_id, message, found, thoughts))
        reply = _finished(found)
        _maybe_series(turn_from_reply(reply))
    return reply, tuple(thoughts)


def _pieces(
    client: HelpAssistantClient,
    conversation_id: str,
    message: str,
    found: list[AssistantReply],
    thoughts: list[str],
) -> Iterator[str]:
    answer_started = False
    for update in client.iter_updates(message, conversation_id):
        if isinstance(update, StatusUpdate) and update.text:
            thoughts.append(update.text)
            yield f"- {update.text}\n"
        elif isinstance(update, TokenUpdate) and update.text:
            if not answer_started:
                answer_started = True
                yield "\n"
            yield update.text
        elif isinstance(update, ReplyUpdate):
            found.append(update.reply)


def _show_working() -> None:
    st.markdown(frontier_badge(WORKING_TEXT), unsafe_allow_html=True)


def _pending_text() -> str:
    phase = st.session_state.get(PHASE_KEY, "")
    pending = st.session_state.get(PENDING_KEY, "")
    if phase not in {PHASE_LOGO, PHASE_FETCH} or not isinstance(pending, str):
        return ""
    return pending


def _clear_pending() -> None:
    st.session_state[PHASE_KEY] = ""
    st.session_state[PENDING_KEY] = ""


def _thoughts(lines: tuple[str, ...]) -> None:
    if not lines:
        return
    with st.status("Thoughts", state="complete", expanded=False):
        for line in lines:
            st.write(line)


def _finished(found: list[AssistantReply]) -> AssistantReply:
    if found:
        return found[-1]
    raise AssistantError("The assistant ended without an answer.", int(HTTPStatus.BAD_GATEWAY))


def _review(book: ConversationBook, turn: Turn) -> None:
    review = turn.detail.review
    if review is None:
        return
    if review.table is not None:
        _result_table(review.table)
        return
    if review.approval.status == "pending":
        _pending_sql(book, review.approval)


def _pending_sql(book: ConversationBook, approval: SqlApproval) -> None:
    if approval.django_gap:
        st.caption(approval.django_gap)
    st.code(approval.sql, language="sql")
    approve, reject = st.columns(2)
    if approve.button("Approve query", key=f"approve_{approval.approval_id}"):
        _decide(book, approval.approval_id, approved=True)
    if reject.button("Reject query", key=f"reject_{approval.approval_id}"):
        _decide(book, approval.approval_id, approved=False)


def _decide(book: ConversationBook, approval_id: str, *, approved: bool) -> None:
    client = HelpAssistantClient(_access_token())
    try:
        outcome = client.decide(approval_id, approve=approved)
    except AssistantError as exc:
        st.error(exc.message)
        return
    finally:
        client.close()
    book.apply_decision(approval_id, outcome.text, outcome.table)
    st.rerun()


def _result_table(table: QueryTable) -> None:
    st.dataframe(result_records(table), use_container_width=True, hide_index=True)
    if table.limited:
        st.caption("The returned rows were limited and are not the complete dataset.")


def _maybe_series(turn: Turn) -> None:
    if shows_series(turn):
        _series(turn)


def _series(turn: Turn) -> None:
    observations = turn.detail.observations
    records = chart_records(observations)
    columns = chart_columns(observations)
    with st.expander("Data", expanded=False):
        st.dataframe(records, use_container_width=True, hide_index=True)
        if columns:
            st.line_chart(records, x="time", y=list(columns))


def _access_token() -> str:
    token = st.session_state.get(ACCESS_KEY)
    if isinstance(token, str):
        return token
    return ""
