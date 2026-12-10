"""Streamlit dialog for import tracking, rule review, and results."""

from __future__ import annotations

from datetime import timedelta

import streamlit as st
from streamlit.errors import StreamlitAPIException

from streamlit_app.api.ai_client import RulesAiClient
from streamlit_app.import_assistant.gateway import HttpDjangoGateway
from streamlit_app.import_assistant.models import (
    AssistantState,
    ChatLine,
    ImportRequest,
    ResultRow,
    asset_label,
)
from streamlit_app.import_assistant.view_model import (
    close_visible,
    dialog_dismissible,
    result_table,
    schema_rows,
)
from streamlit_app.import_assistant.workflow import (
    advance,
    approve_current,
    begin,
    is_automatic,
    reject_current,
    resume_awaiting_rules,
    submit_revision,
)
from streamlit_app.session import api_client
from streamlit_app.ui.theme import frontier_badge

OPEN_KEY = "import_assistant_open"
STATE_KEY = "import_assistant_state"
EDIT_KEY = "import_assistant_editing"
RUN_KEY = "import_assistant_running"


def queue_import_dialog(backends: tuple[str, ...], storage_prefix: str) -> None:
    st.session_state[OPEN_KEY] = True
    st.session_state[EDIT_KEY] = False
    st.session_state[STATE_KEY] = begin(ImportRequest(backends, storage_prefix))


def queue_awaiting_rules_dialog(ingestion_ids: tuple[str, ...]) -> None:
    st.session_state[OPEN_KEY] = True
    st.session_state[EDIT_KEY] = False
    st.session_state[STATE_KEY] = resume_awaiting_rules(ingestion_ids)


def render_import_assistant_if_open() -> None:
    if st.session_state.get(OPEN_KEY) is True:
        import_assistant_dialog()


@st.dialog("AI Import & Rule Assistant", width="large", dismissible=dialog_dismissible())
def import_assistant_dialog() -> None:
    _live_panel()


@st.fragment(run_every=timedelta(seconds=1))
def _live_panel() -> None:
    state = _load_state()
    if state is None:
        return
    _run_panel(state)


def _run_panel(state: AssistantState) -> None:
    client = api_client()
    token = client.access_token if isinstance(client.access_token, str) else ""
    ai = RulesAiClient(token)
    gateway = HttpDjangoGateway(client)
    try:
        _paint(_advanced(state, gateway, ai), gateway, ai)
    finally:
        ai.close()
        client.close()


def _advanced(
    state: AssistantState, gateway: HttpDjangoGateway, ai: RulesAiClient
) -> AssistantState:
    if not is_automatic(state):
        return state
    if st.session_state.get(RUN_KEY) is True:
        return state
    st.session_state[RUN_KEY] = True
    try:
        updated = advance(state, gateway, ai)
        _save_state(updated)
        return updated
    finally:
        st.session_state[RUN_KEY] = False


def _paint(state: AssistantState, gateway: HttpDjangoGateway, ai: RulesAiClient) -> None:
    _render_messages(state)
    _render_phase(state, gateway, ai)
    _render_close(state)


def _render_phase(state: AssistantState, gateway: HttpDjangoGateway, ai: RulesAiClient) -> None:
    if state.phase == "review":
        _render_review(state, gateway, ai)
        return
    if state.phase == "needs_edit":
        _render_edit(state, gateway, ai)
        return
    if state.phase == "results":
        _render_results(state)


def _render_messages(state: AssistantState) -> None:
    for index, line in enumerate(state.messages):
        _render_line(index, line)


def _render_line(index: int, line: ChatLine) -> None:
    del index
    if line.kind == "loading":
        st.markdown(frontier_badge(line.text), unsafe_allow_html=True)
        return
    if line.kind == "error":
        st.error(line.text)
        return
    _render_content(line)


def _render_content(line: ChatLine) -> None:
    if line.kind == "schema":
        st.dataframe(list(schema_rows(line.rules)), hide_index=True, use_container_width=True)
        return
    st.markdown(line.text)


def _render_review(state: AssistantState, gateway: HttpDjangoGateway, ai: RulesAiClient) -> None:
    if not state.reviews:
        return
    review = state.reviews[0]
    st.caption(f"Pending {asset_label(review.asset_type)} schema")
    if st.button("Approve & Apply", type="primary", key="import_assistant_approve"):
        _commit(approve_current(state, gateway))
    if st.button("Modify / Clarify", key="import_assistant_modify"):
        st.session_state[EDIT_KEY] = True
        _rerun_fragment()
    if st.session_state.get(EDIT_KEY) is True:
        _render_revision(state, gateway, ai)
    if st.button("Reject / Cancel", key="import_assistant_reject"):
        _commit(reject_current(state, gateway))


def _render_edit(state: AssistantState, gateway: HttpDjangoGateway, ai: RulesAiClient) -> None:
    st.caption("Edit the rule sentence and retry. Staged files stay in place.")
    _render_revision(state, gateway, ai)
    if st.button("Reject / Cancel", key="import_assistant_reject"):
        _commit(reject_current(state, gateway))


def _render_revision(state: AssistantState, gateway: HttpDjangoGateway, ai: RulesAiClient) -> None:
    text = st.text_input("Revised instruction", key="import_assistant_revision")
    if not st.button("Send revision", key="import_assistant_send"):
        return
    revision = text if isinstance(text, str) else ""
    _commit(submit_revision(state, gateway, ai, revision))


def _render_results(state: AssistantState) -> None:
    st.dataframe(
        list(_result_frame(result_table(state))), hide_index=True, use_container_width=True
    )


def _render_close(state: AssistantState) -> None:
    if not close_visible(state):
        return
    _left, middle, _right = st.columns((2, 1, 2))
    with middle:
        if st.button("Close", key="import_assistant_close", use_container_width=True):
            _dismiss()


def _result_frame(rows: tuple[ResultRow, ...]) -> list[dict[str, str | int]]:
    return [
        {
            "File": row.file,
            "Status": row.status,
            "Validation rules": row.validation_rules,
            "Inserted rows": row.inserted_rows,
            "Rejected rows": row.rejected_rows,
        }
        for row in rows
    ]


def _commit(state: AssistantState) -> None:
    _save_state(state)
    _rerun_fragment()


def _dismiss() -> None:
    st.session_state[OPEN_KEY] = False
    st.session_state[EDIT_KEY] = False
    st.session_state.pop(STATE_KEY, None)
    st.rerun()


def _rerun_fragment() -> None:
    try:
        st.rerun(scope="fragment")
    except StreamlitAPIException:
        return


def _load_state() -> AssistantState | None:
    value = st.session_state.get(STATE_KEY)
    if isinstance(value, AssistantState):
        return value
    return None


def _save_state(state: AssistantState) -> None:
    st.session_state[STATE_KEY] = state
