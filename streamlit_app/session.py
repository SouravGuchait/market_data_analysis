"""Streamlit session helpers for auth tokens and shared UI state."""

from __future__ import annotations

from collections.abc import Mapping

import streamlit as st
from streamlit.errors import StreamlitAPIException

from streamlit_app.api.client import ApiClient

ACCESS_KEY = "access_token"
REFRESH_KEY = "refresh_token"
USER_KEY = "user"
PAGE_KEY = "nav_page"
USER_SCOPE_KEY = "session_user_id"
_PRESERVED_KEYS = frozenset({ACCESS_KEY, REFRESH_KEY, USER_KEY, USER_SCOPE_KEY})


def is_authenticated() -> bool:
    return bool(st.session_state.get(ACCESS_KEY) and st.session_state.get(REFRESH_KEY))


def store_session(access: str, refresh: str, user: Mapping[str, object]) -> None:
    st.session_state[ACCESS_KEY] = access
    st.session_state[REFRESH_KEY] = refresh
    st.session_state[USER_KEY] = dict(user)


def clear_session() -> None:
    """Drop auth tokens. UI keys stay until ``bind_user_scope`` on the next run."""

    for key in (ACCESS_KEY, REFRESH_KEY, USER_KEY):
        st.session_state.pop(key, None)


def bind_user_scope() -> None:
    """Drop the previous account's widgets when the signed-in user changes.

    Call this before any widget is created. ``USER_SCOPE_KEY`` is left in place
    by ``clear_session`` so the next run can tell a logout from a first visit.
    """

    user_id = _user_scope_id(current_user())
    previous = st.session_state.get(USER_SCOPE_KEY)
    if previous == user_id:
        return
    _clear_ui_state()
    st.session_state[USER_SCOPE_KEY] = user_id
    if previous is None:
        return
    from streamlit_app.api.cache import clear_read_caches

    clear_read_caches()


def current_user() -> Mapping[str, object] | None:
    user = st.session_state.get(USER_KEY)
    return user if isinstance(user, Mapping) else None


def api_client() -> ApiClient:
    access = st.session_state.get(ACCESS_KEY)
    refresh = st.session_state.get(REFRESH_KEY)
    return ApiClient(
        access_token=access if isinstance(access, str) else None,
        refresh_token=refresh if isinstance(refresh, str) else None,
    )


def sync_client_tokens(client: ApiClient) -> None:
    if client.access_token and client.refresh_token:
        st.session_state[ACCESS_KEY] = client.access_token
        st.session_state[REFRESH_KEY] = client.refresh_token
    else:
        clear_session()


def _user_scope_id(user: Mapping[str, object] | None) -> str:
    if user is None:
        return ""
    raw = user.get("id")
    if raw is None:
        return ""
    return str(raw)


def _clear_ui_state() -> None:
    for key in list(st.session_state.keys()):
        if str(key) not in _PRESERVED_KEYS:
            _drop_state_key(str(key))


def _drop_state_key(key: str) -> None:
    try:
        del st.session_state[key]
    except StreamlitAPIException:
        return
