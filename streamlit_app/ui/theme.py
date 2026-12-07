"""Dark trading-terminal theme (references: dense chart + KPI strip)."""

from __future__ import annotations

from html import escape

import streamlit as st

DARK_CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=IBM+Plex+Sans:wght@400;500;600;700&family=IBM+Plex+Mono:wght@400;500&display=swap');
:root {
  --mda-bg: #070b14;
  --mda-panel: #0e1524;
  --mda-panel-2: #121a2b;
  --mda-border: #1c2740;
  --mda-text: #e8eefc;
  --mda-muted: #8b9bb8;
  --mda-up: #22c55e;
  --mda-down: #ef4444;
  --mda-accent: #2dd4bf;
  --mda-pill: #182338;
}
html, body, [class*="css"]  {
  font-family: "IBM Plex Sans", sans-serif;
}
.stApp {
  background:
    radial-gradient(900px 420px at 8% -8%, #142038 0%, transparent 55%),
    linear-gradient(180deg, #0a101c 0%, var(--mda-bg) 45%);
  color: var(--mda-text);
}
[data-testid="stSidebar"] { display: none; }
header[data-testid="stHeader"] { background: transparent; }
h1, h2, h3, h4 { color: var(--mda-text) !important; letter-spacing: 0.01em; }
.mda-top {
  display: flex; align-items: center; justify-content: space-between;
  margin: 0.2rem 0 0.8rem 0;
}
.mda-brand {
  font-size: 1.55rem; font-weight: 700; letter-spacing: 0.02em;
}
.mda-badge {
  background: rgba(34,197,94,0.12); color: var(--mda-up);
  border: 1px solid rgba(34,197,94,0.35);
  border-radius: 999px; padding: 0.28rem 0.75rem;
  font-size: 0.78rem; font-weight: 600;
}
.mda-panel {
  background: rgba(14, 21, 36, 0.94);
  border: 1px solid var(--mda-border);
  border-radius: 12px;
  padding: 0.85rem 1rem;
  margin-bottom: 0.75rem;
}
.mda-kpi-label {
  color: var(--mda-muted); font-size: 0.78rem; margin-bottom: 0.2rem;
}
.mda-kpi-value {
  font-family: "IBM Plex Mono", monospace;
  font-size: 1.35rem; font-weight: 600; color: var(--mda-text);
}
.mda-kpi-up { color: var(--mda-up); }
.mda-kpi-down { color: var(--mda-down); }
.mda-sub {
  color: var(--mda-muted); font-size: 0.8rem; margin-top: 0.15rem;
}
.mda-section-title {
  font-size: 0.95rem; font-weight: 600; margin: 0.2rem 0 0.55rem;
}
div[data-testid="stMetricValue"] {
  font-family: "IBM Plex Mono", monospace;
  font-variant-numeric: tabular-nums;
}
div[data-testid="stDataFrame"] { border: 1px solid var(--mda-border); border-radius: 8px; }
.mda-chat { display: flex; flex-direction: column; gap: 0.65rem; margin-bottom: 0.8rem; }
.mda-frontier {
  display: inline-flex; align-items: center; gap: 0.65rem;
  background: rgba(18, 26, 43, 0.95);
  border: 1px solid rgba(45, 212, 191, 0.35);
  border-radius: 999px; padding: 0.4rem 0.85rem 0.4rem 0.45rem;
}
.mda-frontier-mark {
  flex: 0 0 1.35rem;
  width: 1.35rem; height: 1.35rem; min-width: 1.35rem; min-height: 1.35rem;
  border-radius: 50%;
  background: conic-gradient(from 0deg, #2dd4bf, #38bdf8, #a78bfa, #2dd4bf);
  animation: mda-frontier-spin 1.1s linear infinite;
  box-shadow: 0 0 12px rgba(45, 212, 191, 0.45);
}
[data-testid="stDialog"] .mda-frontier,
[data-testid="stDialog"] .mda-frontier-mark {
  opacity: 1;
  visibility: visible;
}
.mda-frontier-text { color: var(--mda-text); font-size: 0.92rem; font-weight: 600; }
@keyframes mda-frontier-spin { to { transform: rotate(360deg); } }
[data-testid="stDialog"] [data-testid="stChatMessage"] {
  background: linear-gradient(180deg, rgba(18, 26, 43, 0.96), rgba(10, 16, 28, 0.92));
  border: 1px solid rgba(45, 212, 191, 0.28);
  border-radius: 16px;
  padding: 0.15rem 0.35rem 0.45rem;
  margin-bottom: 0.55rem;
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.22);
}
[data-testid="stDialog"] [data-testid="stChatMessage"]:has([data-testid="stChatMessageAvatarUser"]) {
  border-color: rgba(56, 189, 248, 0.35);
}
</style>
"""


def frontier_badge(text: str) -> str:
    """Animated assistant badge. The label is escaped and contains no tokens."""

    safe = escape(text)
    return (
        '<div class="mda-frontier" role="status">'
        '<span class="mda-frontier-mark" aria-hidden="true"></span>'
        f'<span class="mda-frontier-text">{safe}</span></div>'
    )


def apply_theme() -> None:
    st.markdown(DARK_CSS, unsafe_allow_html=True)


def brand_header(*, authenticated: bool, username: str = "") -> None:
    badge = escape(_badge_text(authenticated, username))
    st.markdown(
        f"""
        <div class="mda-top">
          <div class="mda-brand">MDA Trading Dashboard</div>
          <div class="mda-badge">{badge}</div>
        </div>
        """,
        unsafe_allow_html=True,
    )


def _badge_text(authenticated: bool, username: str) -> str:
    if authenticated and username:
        return username
    if authenticated:
        return "Authenticated"
    return "Signed out"


def kpi_card(label: str, value: str, *, tone: str = "", sub: str = "") -> None:
    tone_class = f" mda-kpi-{tone}" if tone in {"up", "down"} else ""
    sub_html = f'<div class="mda-sub">{sub}</div>' if sub else ""
    st.markdown(
        f"""
        <div class="mda-panel">
          <div class="mda-kpi-label">{label}</div>
          <div class="mda-kpi-value{tone_class}">{value}</div>
          {sub_html}
        </div>
        """,
        unsafe_allow_html=True,
    )
