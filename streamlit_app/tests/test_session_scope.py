"""Session UI state must not survive an account switch."""

from __future__ import annotations

from streamlit.testing.v1 import AppTest

from streamlit_app.session import ACCESS_KEY, REFRESH_KEY, USER_KEY, USER_SCOPE_KEY


def test_same_user_keeps_widget_state() -> None:
    app = AppTest.from_function(_bind_screen)
    _seed_alice(app)
    app.run()
    assert not app.exception
    assert app.session_state["home_portfolio"] == "Alice book"
    assert app.session_state[USER_SCOPE_KEY] == "1"


def test_user_switch_drops_previous_widget_state() -> None:
    app = AppTest.from_function(_bind_screen)
    _seed_alice(app)
    app.run()
    app.session_state[ACCESS_KEY] = "bob-access"
    app.session_state[REFRESH_KEY] = "bob-refresh"
    app.session_state[USER_KEY] = {"id": 2, "username": "bob"}
    app.run()
    assert not app.exception
    assert "home_portfolio" not in app.session_state
    assert "import_assistant_state" not in app.session_state
    assert "assistant_conversation_id" not in app.session_state
    assert "help_assistant_turns" not in app.session_state
    assert "ing_rule_name" not in app.session_state
    assert app.session_state[USER_SCOPE_KEY] == "2"
    assert app.session_state[ACCESS_KEY] == "bob-access"
    assert app.session_state[USER_KEY]["username"] == "bob"


def test_logout_drops_widget_state_on_next_run() -> None:
    app = AppTest.from_function(_bind_screen)
    _seed_alice(app)
    app.run()
    del app.session_state[ACCESS_KEY]
    del app.session_state[REFRESH_KEY]
    del app.session_state[USER_KEY]
    app.run()
    assert not app.exception
    assert "home_portfolio" not in app.session_state
    assert "ing_rule_name" not in app.session_state
    assert "assistant_conversation_id" not in app.session_state
    assert "help_assistant_turns" not in app.session_state
    assert app.session_state[USER_SCOPE_KEY] == ""


def _bind_screen() -> None:
    from streamlit_app.session import bind_user_scope

    bind_user_scope()


def _seed_alice(app: AppTest) -> None:
    app.session_state[ACCESS_KEY] = "alice-access"
    app.session_state[REFRESH_KEY] = "alice-refresh"
    app.session_state[USER_KEY] = {"id": 1, "username": "alice"}
    app.session_state[USER_SCOPE_KEY] = "1"
    app.session_state["home_portfolio"] = "Alice book"
    app.session_state["ing_rule_name"] = "alice-rule"
    app.session_state["import_assistant_state"] = {"owner": "alice"}
    app.session_state["assistant_conversation_id"] = "conv-alice"
    app.session_state["help_assistant_turns"] = [{"owner": "alice"}]
